import os
import sys
import site
import logging
import traceback
import json
import math
import threading
import time
import datetime as dt
from collections import Counter
from dataclasses import dataclass, field

import httpx2
from google import genai
from google.genai import errors, types

try:
    # google-genai 는 기본으로 httpx2 로 요청하고, GOOGLE_GENAI_HTTP_CLIENT=httpx 일 때만 httpx 를 쓴다 (httpx 는 선택 설치)
    import httpx
except ImportError:
    httpx = None

src_path = os.path.dirname(__file__)
pjt_home_path = os.path.join(src_path, os.pardir, os.pardir)
pjt_home_path = os.path.abspath(pjt_home_path)

site.addsitedir(pjt_home_path)

from src.services import gcs_upload_json
from src.services import gcs_download_json
from src.services import gemini_config
from src.services import tweet_image_text
from src.services import tweet_quality_check
from src.services import tweet_scrapper_post
from src.services import tweet_term_fix

# 로깅 설정
logger = logging.getLogger(__file__)
formatter = logging.Formatter('%(asctime)s [%(levelname)s] %(filename)s %(lineno)d: %(message)s', datefmt='%Y-%m-%d %H:%M:%S')
logger.setLevel(logging.INFO)
stream_log = logging.StreamHandler(sys.stdout)
stream_log.setFormatter(formatter)
logger.addHandler(stream_log)

# --- 1. 설정 ---

# Gemini API 클라이언트 (지연 초기화). import 시점에는 config.json 을 읽지 않고 클라이언트를 만들지 않는다.
# 테스트에서 tweet_summarizer.client 를 직접 교체(monkeypatch / patch.object)하면 get_gemini_client() 가 그 대역을 반환한다.
client = None
_client_lock = threading.Lock()
_managed_client = None      # get_gemini_client() 가 직접 생성해 캐싱한 인스턴스
_managed_client_pid = None  # _managed_client 를 생성한 프로세스 PID (fork 뒤 워커에서 재초기화용)


def load_api_key_from_config(config_path: str = None) -> str:
    """config.json 에서 GEMINI_API_KEY 를 읽습니다. 없거나 잘못되면 GeminiConfigError 를 올립니다."""
    path = config_path if config_path is not None else os.path.join(
        pjt_home_path, gemini_config.DEFAULT_CONFIG_FILENAME
    )
    return gemini_config.load_gemini_api_key(path, log=logger)


def get_gemini_client():
    """
    Gemini API 클라이언트를 반환합니다. 최초 호출 시 config.json 을 읽어 생성하고 프로세스 내에서 재사용합니다.
      - 외부(테스트 등)에서 module.client 를 직접 주입한 경우(client is not _managed_client)에는 PID 와 무관하게 그대로 반환합니다.
      - gunicorn --preload 등 fork 이후 자식 프로세스에서는 at-fork 훅과 PID 변경 감지로 부모 클라이언트를 재사용하지 않고 새로 만듭니다.
      - 다중 스레드(FastAPI BackgroundTasks 등) 동시 접근에서도 전체 조회·초기화를 Lock 안에서 수행해 torn-read 없이 한 번만 생성합니다.
    """
    global client, _managed_client, _managed_client_pid
    with _client_lock:
        current_pid = os.getpid()
        if client is not None and (client is not _managed_client or _managed_client_pid == current_pid):
            return client
        api_key = load_api_key_from_config()
        new_client = genai.Client(api_key=api_key)
        client = new_client
        _managed_client = new_client
        _managed_client_pid = current_pid
        return new_client


def reset_gemini_client() -> None:
    """캐싱된 Gemini 클라이언트를 초기화합니다 (테스트·재초기화용)."""
    global client, _managed_client, _managed_client_pid
    with _client_lock:
        client = None
        _managed_client = None
        _managed_client_pid = None


def _acquire_client_lock_before_fork() -> None:
    _client_lock.acquire()


def _release_client_lock_after_fork_parent() -> None:
    _client_lock.release()


def _reset_client_state_after_fork_child() -> None:
    global client, _client_lock, _managed_client, _managed_client_pid
    if client is _managed_client:
        client = None
    _managed_client = None
    _managed_client_pid = None
    _client_lock = threading.Lock()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(
        before=_acquire_client_lock_before_fork,
        after_in_parent=_release_client_lock_after_fork_parent,
        after_in_child=_reset_client_state_after_fork_child,
    )

# 사용할 모델: Gemini 3.5 Flash Lite
GEMINI_MODEL = 'gemini-3.5-flash-lite'

# --- 2. 헬퍼 함수: Gemini API 호출 ---

# Gemini API 호출 시간/재시도 설정
# Cloud Run 에서 대기가 길어지면 비용이 늘고 작업이 끝나기 전에 인스턴스가 종료될 수 있으므로,
# call_gemini_api 한 번은 (API 응답 대기 + 재시도 대기를 모두 합쳐) 3분 안에 끝나도록 한다.
GEMINI_CALL_TIME_LIMIT = 170.0   # 호출 한 번에 쓸 수 있는 총 시간(초). 이 시간을 넘겨서 기다리지 않는다
GEMINI_MAX_ATTEMPTS = 4          # 최초 호출을 포함한 최대 시도 횟수
GEMINI_RETRY_BASE_DELAY = 10.0   # 서버가 대기 시간을 알려주지 않을 때의 첫 대기 시간(초). 이후 2배씩 증가 (10, 20, 40)
GEMINI_RETRY_MAX_DELAY = 60.0    # 한 번에 기다리는 최대 시간(초). 분당 한도가 풀리는 데 필요한 시간
GEMINI_RETRY_DELAY_MARGIN = 1.0  # 서버가 알려준 대기 시간에 더하는 여유(초)
GEMINI_MIN_ATTEMPT_TIME = 10.0   # 재시도한 호출이 응답을 받을 수 있도록 남겨두는 최소 시간(초)
GEMINI_COOLDOWN = 600.0          # 재시도로도 해결되지 않았을 때 API 호출을 건너뛰는 시간(초)

# 잠시 기다린 뒤 다시 시도할 오류의 HTTP 상태 코드: 429(할당량/요청 한도 초과), 503(서버 과부하)
GEMINI_RETRYABLE_STATUS_CODES = (429, 503)

# 서버가 시간 한도(요청에 실어 보내는 X-Server-Timeout) 안에 처리하지 못했을 때의 HTTP 상태 코드(DEADLINE_EXCEEDED)
GEMINI_SERVER_TIMEOUT_STATUS_CODE = 504

# google-genai 는 전송 계층 예외를 SDK 예외(errors.APIError)로 감싸지 않고 httpx2(기본) / httpx 의 예외 그대로 올린다.
# 아래 두 묶음은 TransportError 아래의 서로 다른 갈래라 겹치지 않는다.

# 클라이언트 쪽에서 응답 대기 시간(timeout)을 넘겼을 때의 예외 (ConnectTimeout, ReadTimeout, WriteTimeout, PoolTimeout)
GEMINI_TIMEOUT_ERRORS = tuple(module.TimeoutException for module in (httpx2, httpx) if module is not None)

# 연결이 실패하거나 끊겨 응답을 받지 못했을 때의 예외. 503 처럼 잠시 기다린 뒤 다시 시도한다.
# (구 SDK(gRPC)에서는 이런 오류가 UNAVAILABLE 로 올라와 503 과 같이 재시도됐다)
#   - NetworkError: ConnectError(연결 실패), ReadError / WriteError(주고받는 중 끊김), CloseError
#   - RemoteProtocolError: 서버가 응답 없이 연결을 닫는 등 서버 쪽에서 HTTP 규약이 깨진 경우
GEMINI_CONNECTION_ERRORS = tuple(
    error_cls
    for module in (httpx2, httpx) if module is not None
    for error_cls in (module.NetworkError, module.RemoteProtocolError)
)

# 429 응답 본문의 error.details 중 서버 권장 대기 시간을 담은 항목의 @type
_RETRY_INFO_TYPE = "type.googleapis.com/google.rpc.RetryInfo"

# API 호출에 실패했을 때 결과 대신 반환하는 문자열
API_ERROR_TEXT = "Error during API call."

# 이 시각(time.monotonic 기준) 전까지는 API 를 호출하지 않고 바로 실패 처리한다.
_gemini_blocked_until = 0.0

# call_gemini_api 에 cooldown_key 를 준 호출의 쿨다운: 이름 -> 이 시각(time.monotonic 기준) 전까지 그 이름의 호출만 건너뛴다.
_gemini_blocked_until_by_key = {}

def _get_server_retry_delay(exc):
    """
    429 응답 본문(JSON)에 포함된 서버 권장 대기 시간(google.rpc.RetryInfo 의 retryDelay)을 초 단위로 반환합니다.
    정보가 없거나 형식이 예상과 다르면 None 을 반환합니다.

    errors.APIError 의 details 는 응답 본문 전체이며, 보통 아래 모양입니다.
      {"error": {"code": 429, "status": "RESOURCE_EXHAUSTED", "message": "...",
                 "details": [{"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": "28s"}, ...]}}
    """
    body = getattr(exc, "details", None)
    if not isinstance(body, dict):
        return None
    error = body.get("error", body)
    error_details = error.get("details") if isinstance(error, dict) else None
    if not isinstance(error_details, list):
        return None

    for detail in error_details:
        if not isinstance(detail, dict) or detail.get("@type") != _RETRY_INFO_TYPE:
            continue
        # retryDelay 는 "28s", "0.500s" 처럼 초 단위 숫자 뒤에 s 가 붙은 문자열이다 (protobuf Duration 의 JSON 표현)
        retry_delay = detail.get("retryDelay")
        if not isinstance(retry_delay, str) or not retry_delay.endswith("s"):
            continue
        try:
            delay = float(retry_delay[:-1])
        except ValueError:
            continue
        if math.isfinite(delay) and delay > 0:
            return delay
    return None

def _remaining_timeout_ms(deadline: float) -> int:
    """
    호출당 시간 한도(deadline)까지 남은 시간을 SDK 의 응답 대기 시간 단위(밀리초 정수)로 반환합니다.
    내림하므로 응답 대기가 시간 한도를 넘지 않습니다. 남은 시간이 1밀리초 미만이면 0 을 반환합니다.
    """
    return max(int((deadline - time.monotonic()) * 1000), 0)

def _gemini_request_config(timeout_ms: int, thinking_level: str = None, max_output_tokens: int = None):
    """
    generate_content 한 번에 쓸 요청 설정을 만듭니다.
      - timeout: 응답 대기 시간(밀리초). SDK 는 이 값이 0 이나 None 이면 시간 제한 없이 기다리므로 1 이상만 넘긴다.
      - retry_options(attempts=1): SDK 자체 재시도를 끈다. 요청별 설정이 클라이언트 설정보다 우선한다.
      - automatic_continuation=False: 응답이 CONTINUATION 으로 끝나도 SDK 가 후속 요청을 보내지 않게 한다.
        (후속 요청마다 timeout 이 새로 적용되어 호출당 시간 한도를 넘길 수 있으므로)
      - cache_control(mode=OFF): 게시물마다 프롬프트가 달라 프리픽스 캐시 쓰기가 불필요하므로 요청 단위 캐시 쓰기를 끈다.
      - thinking_config: thinking_level(생각 수준)을 줄 때만 넣는다.
      - max_output_tokens: 답의 토큰 수 상한. 값을 줄 때만 넣는다.
    """
    optional = {}
    if thinking_level is not None:
        optional["thinking_config"] = types.ThinkingConfig(thinking_level=thinking_level)
    if max_output_tokens is not None:
        optional["max_output_tokens"] = max_output_tokens
    return types.GenerateContentConfig(
        http_options=types.HttpOptions(
            timeout=timeout_ms,
            retry_options=types.HttpRetryOptions(attempts=1),
        ),
        automatic_continuation=False,
        cache_control=types.RequestCacheControl(mode=types.RequestCacheControlMode.OFF),
        **optional,
    )

def _describe_empty_response(response) -> str:
    """텍스트가 없는 응답의 원인(프롬프트 차단 사유, 첫 번째 후보의 종료 사유)을 로그용 문자열로 만듭니다."""
    prompt_feedback = getattr(response, "prompt_feedback", None)
    candidates = getattr(response, "candidates", None) or []
    block_reason = getattr(prompt_feedback, "block_reason", None)
    finish_reason = getattr(candidates[0], "finish_reason", None) if candidates else None
    return f"block_reason={block_reason}, finish_reason={finish_reason}"

# 답이 도중에 끊긴 것으로 보지 않는 종료 사유: 정상 종료, 미지정
_NOT_CUT_FINISH_REASONS = (types.FinishReason.STOP, types.FinishReason.FINISH_REASON_UNSPECIFIED)

def _is_cut_answer(response) -> bool:
    """
    첫 번째 후보의 답이 도중에 끊겼는지. SDK 가 아는 종료 사유 가운데 정상 종료·미지정이 아닌 것(출력 토큰 상한 MAX_TOKENS,
    안전 필터 SAFETY, 저작물 인용 RECITATION 등)이면 True. 종료 사유를 읽을 수 없는 응답이면 False
    """
    try:
        finish_reason = response.candidates[0].finish_reason
    except (AttributeError, IndexError, KeyError, TypeError):
        return False
    # SDK 의 FinishReason 은 문자열 enum 이라 이름 문자열("MAX_TOKENS")도 같은 값으로 찾는다. 모르는 이름도 enum 값으로 만들어 오므로
    # 자료형이 아니라 이름 목록으로 확인한다
    return (isinstance(finish_reason, str) and finish_reason in types.FinishReason.__members__
            and finish_reason not in _NOT_CUT_FINISH_REASONS)

def _gemini_error_name(exc) -> str:
    """로그에서 오류 종류를 알아볼 이름: API 오류는 HTTP 상태 코드(예: 429), 전송 계층 오류는 예외 클래스 이름(예: ConnectError)"""
    if isinstance(exc, errors.APIError):
        return str(exc.code)
    return type(exc).__name__

def _describe_gemini_error(exc) -> str:
    """로그용 오류 설명: API 오류는 그대로(코드와 응답 본문 포함), 전송 계층 오류는 예외 클래스 이름을 앞에 붙인다."""
    if isinstance(exc, errors.APIError):
        return str(exc)
    return f"{type(exc).__name__}: {exc}"

def _plan_retry(exc, attempt: int, deadline: float, time_limit: float):
    """
    재시도 여부와 대기 시간을 정합니다.
    :param float time_limit: 호출당 시간 한도(초). 포기 사유에 적는다 (deadline 은 이 한도로 정한 시각)
    :return: (대기 시간(초), None) 또는 재시도하지 않을 때 (None, 포기 사유)
    """
    if attempt >= GEMINI_MAX_ATTEMPTS:
        return None, f"{GEMINI_MAX_ATTEMPTS}회 시도 후에도 해결되지 않음"

    server_delay = _get_server_retry_delay(exc)
    if server_delay is None:
        delay = min(GEMINI_RETRY_BASE_DELAY * (2 ** (attempt - 1)), GEMINI_RETRY_MAX_DELAY)
    elif server_delay > GEMINI_RETRY_MAX_DELAY:
        return None, f"서버 권장 대기 시간({server_delay:.0f}초)이 너무 김"
    else:
        delay = server_delay + GEMINI_RETRY_DELAY_MARGIN

    if time.monotonic() + delay + GEMINI_MIN_ATTEMPT_TIME > deadline:
        return None, f"호출당 시간 한도({time_limit:.0f}초) 안에 재시도할 수 없음"

    return delay, None

def _is_gemini_blocked(cooldown_key: str = None) -> bool:
    """지금 쿨다운 중이라 호출을 건너뛰는지. 전역 쿨다운을 보고, cooldown_key 를 주면 그 키의 쿨다운도 봅니다."""
    blocked_until = _gemini_blocked_until
    if cooldown_key is not None:
        blocked_until = max(blocked_until, _gemini_blocked_until_by_key.get(cooldown_key, 0.0))
    return time.monotonic() < blocked_until

def _block_gemini_calls(reason: str, cooldown_key: str = None):
    """
    Gemini API 를 당분간 쓸 수 없는 것으로 보고 GEMINI_COOLDOWN 동안 호출을 건너뛰도록 표시합니다.
    cooldown_key 를 주면 같은 키의 호출만 건너뛰고, 전역 쿨다운(_gemini_blocked_until)은 건드리지 않습니다.
    """
    global _gemini_blocked_until
    blocked_until = time.monotonic() + GEMINI_COOLDOWN
    if cooldown_key is None:
        _gemini_blocked_until = blocked_until
        logger.error(f"{reason} -> 이후 {GEMINI_COOLDOWN:.0f}초 동안 Gemini API 호출을 건너뜁니다.")
    else:
        _gemini_blocked_until_by_key[cooldown_key] = blocked_until
        logger.error(f"{reason} -> 이후 {GEMINI_COOLDOWN:.0f}초 동안 '{cooldown_key}' 용 Gemini API 호출만 건너뜁니다.")

def call_gemini_api(prompt_text, client=None, model: str = None, thinking_level: str = None,
                    time_limit: float = None, cooldown_key: str = None, usage: Counter = None,
                    max_output_tokens: int = None):
    """
    주어진 프롬프트로 Gemini API를 호출하고 결과를 반환합니다. 실패하면 API_ERROR_TEXT 를 반환합니다.

    호출 한 번은 GEMINI_CALL_TIME_LIMIT(170초, time_limit 을 주면 그 시간) 안에 끝납니다.
      - 429(할당량/요청 한도 초과), 503(서버 과부하), 연결 오류(연결 실패·끊김, GEMINI_CONNECTION_ERRORS)는
        기다렸다가 최대 GEMINI_MAX_ATTEMPTS 회까지 시도합니다.
        서버가 대기 시간(RetryInfo)을 알려주면 그 시간만큼, 아니면 10초부터 2배씩 늘려가며 기다립니다.
      - 시간 한도 안에 재시도할 수 없거나, 서버 권장 대기 시간이 GEMINI_RETRY_MAX_DELAY 보다 길거나
        (일일 할당량 소진 등), 모든 시도가 실패하면 더 기다리지 않고 포기합니다.
      - 포기한 뒤 GEMINI_COOLDOWN 동안의 호출은 API 를 부르지 않고 바로 실패 처리해,
        남은 게시물마다 대기 시간이 반복되지 않게 합니다.
      - 응답 대기 시간을 넘기면(클라이언트 쪽 시간 초과 또는 서버의 504) 재시도하지 않고 포기하며,
        위와 같이 GEMINI_COOLDOWN 동안의 호출을 건너뜁니다.
      - 응답에 텍스트가 없거나(안전 필터 차단 등) 그 밖의 오류는 재시도하지 않고 API_ERROR_TEXT 를 반환합니다.

    google-genai SDK 는 응답 대기 시간(timeout)을 지정하지 않으면 시간 제한 없이 기다리고, 재시도 설정
    (HttpRetryOptions)이 있으면 SDK 안에서 재시도합니다. 그래서 요청마다 남은 시간을 응답 대기 시간(밀리초)으로
    넘기고 SDK 자체 재시도는 꺼서(_gemini_request_config), 대기와 재시도를 모두 이 함수 안에서만 관리합니다.

    :param prompt_text: Gemini API 에 전달할 프롬프트 텍스트. SDK 의 contents 로 그대로 넘기므로 [사진 조각(types.Part), 프롬프트]
                        목록도 된다 (read_image_text)
    :param client: 선택적 Gemini 클라이언트 주입 객체. None 이면 get_gemini_client() 로 지연 초기화합니다.
    :param str model: 사용할 모델. None 이면(일일 배치의 첫 요청) GEMINI_MODEL
    :param str thinking_level: 생각 수준 (예: "MINIMAL"). None 이면(일일 배치의 첫 요청) 요청에 넣지 않는다
    :param float time_limit: 호출 한 번의 시간 한도(초). None 이면 GEMINI_CALL_TIME_LIMIT
    :param str cooldown_key: 쿨다운을 따로 둘 이름. None 이면 전역 쿨다운(_gemini_blocked_until)을 쓴다.
                             이름을 주면 포기·시간 초과가 같은 이름의 호출만 막고 다른 호출은 막지 않는다.
                             전역 쿨다운 중에는 이름을 준 호출도 건너뛴다.
    :param Counter usage: 주면 이 호출이 실제로 쓴 양을 더한다. API 요청을 보내지 않은 호출은 세지 않는다.
                          calls(요청을 한 번이라도 보냈으면 1), requests(보낸 요청 수, 재시도 포함),
                          succeeded(공백이 아닌 글자가 있는 글이 돌아왔으면 1),
                          cut(답이 도중에 끊겼으면 1, _is_cut_answer. 글이 없는 응답이어도 센다)
    :param int max_output_tokens: 답의 토큰 수 상한 (생각 토큰 포함). None 이면(번역·요약) 요청에 넣지 않는다
    :raises gemini_config.GeminiConfigError: client 가 None 이고 config.json 또는 API 키가 유효하지 않을 때
                                             API_ERROR_TEXT 로 삼키거나 쿨다운을 걸지 않고 그대로 전파합니다.
    """
    if _is_gemini_blocked():
        logger.warning("Gemini API 를 당분간 쓸 수 없는 상태라 호출을 건너뜁니다.")
        return API_ERROR_TEXT
    if _is_gemini_blocked(cooldown_key):
        logger.warning(f"Gemini API 를 당분간 쓸 수 없는 상태라 '{cooldown_key}' 용 호출을 건너뜁니다.")
        return API_ERROR_TEXT

    # 설정 오류(GeminiConfigError)는 API_ERROR_TEXT 로 삼키거나 쿨다운을 걸지 않고 그대로 올려
    # 오류 문구가 누적 파일·GCS 에 저장되지 않게 한다.
    active_client = client if client is not None else get_gemini_client()

    if time_limit is None:
        time_limit = GEMINI_CALL_TIME_LIMIT
    deadline = time.monotonic() + time_limit

    for attempt in range(1, GEMINI_MAX_ATTEMPTS + 1):
        timeout_ms = _remaining_timeout_ms(deadline)
        if timeout_ms <= 0:
            # SDK 는 응답 대기 시간이 0 이면 시간 제한 없이 기다리므로, 남은 시간이 없으면 호출하지 않는다.
            _block_gemini_calls(f"Gemini API 호출당 시간 한도({time_limit:.0f}초)를 모두 썼습니다", cooldown_key)
            return API_ERROR_TEXT

        if usage is not None:
            if attempt == 1:
                usage["calls"] += 1
            usage["requests"] += 1
        try:
            response = active_client.models.generate_content(
                model=model or GEMINI_MODEL,
                contents=prompt_text,
                config=_gemini_request_config(timeout_ms, thinking_level, max_output_tokens),
            )
            if usage is not None and _is_cut_answer(response):
                usage["cut"] += 1
            text = response.text
            if text is None:
                # 안전 필터 차단 등으로 응답에 텍스트가 없음 (구 SDK 는 이때 response.text 에서 ValueError 를 냈다)
                logger.error(f"Gemini API 응답에 텍스트가 없습니다: {_describe_empty_response(response)}")
                return API_ERROR_TEXT
            if usage is not None and text.strip():
                usage["succeeded"] += 1
            return text
        except errors.APIError as e:
            if e.code == GEMINI_SERVER_TIMEOUT_STATUS_CODE:
                _block_gemini_calls(f"Gemini API 가 시간 한도 안에 응답하지 않았습니다: {e}", cooldown_key)
                return API_ERROR_TEXT
            if e.code not in GEMINI_RETRYABLE_STATUS_CODES:
                logger.error(f"Gemini API 호출 중 예기치 않은 오류 발생: {e}", exc_info=True)
                return API_ERROR_TEXT
            retry_error = e
        except GEMINI_TIMEOUT_ERRORS as e:
            _block_gemini_calls(f"Gemini API 가 시간 한도 안에 응답하지 않았습니다: {e}", cooldown_key)
            return API_ERROR_TEXT
        except GEMINI_CONNECTION_ERRORS as e:
            retry_error = e
        except Exception as e:
            logger.error(f"Gemini API 호출 중 예기치 않은 오류 발생: {e}", exc_info=True)
            return API_ERROR_TEXT

        # 여기까지 오면 다시 시도할 오류(429, 503, 연결 오류)다.
        delay, give_up_reason = _plan_retry(retry_error, attempt, deadline, time_limit)
        if give_up_reason:
            _block_gemini_calls(f"Gemini API 오류로 포기합니다 ({give_up_reason}): {_describe_gemini_error(retry_error)}",
                                cooldown_key)
            return API_ERROR_TEXT

        logger.warning(f"Gemini API {_gemini_error_name(retry_error)}. {delay:.1f}초 대기 후 재시도합니다. "
                       f"(시도 {attempt}/{GEMINI_MAX_ATTEMPTS})")
        time.sleep(delay)

def remove_duplicate_posts(posts_list: list) -> list:
    """
    주어진 게시물 리스트에서 'url'을 기준으로 중복된 게시물을 제거합니다.
    가장 최근에 추가된(또는 리스트의 앞쪽에 있는) 항목을 유지합니다.
    """
    seen_urls = set()
    unique_posts = []

    for item in posts_list:
        if 'url' in item and item['url'] not in seen_urls:
            unique_posts.append(item)
            seen_urls.add(item['url'])
        elif 'url' not in item: # URL이 없는 항목은 중복 검사 없이 추가
            unique_posts.append(item)
    return unique_posts

def _has_readable_text(post: dict) -> bool:
    """게시물의 본문이 정상인지: 비어 있지 않은 문자열이고 긴 글 실패 표지('ft timeout')가 아님"""
    text = post.get('text')
    return isinstance(text, str) and bool(text.strip()) and not tweet_scrapper_post.is_long_text_failed_text(text)

def build_reuse_posts(today_posts_agg: list, prev_posts_agg: list) -> dict:
    """
    당일·전일 누적 게시물로 이미 요약한 게시물의 재사용 맵(url -> 게시물)을 만듭니다.
    같은 url 이 양쪽에 있으면 당일 것이, 한 목록 안에 여러 번 있으면 앞쪽 것이 우선입니다.
    다만 본문이 긴 글 실패 표지인 게시물은 같은 url 의 정상 게시물보다 뒤로 갑니다. (process_posts 가 정상 게시물을 찾을 수 있게)
    url 이 없는 항목은 넣지 않습니다.
    """
    reuse_posts = {}
    for posts_agg in (today_posts_agg, prev_posts_agg):
        for post in posts_agg:
            post_url = post.get('url')
            if not post_url:
                continue
            if post_url not in reuse_posts:
                reuse_posts[post_url] = post
            elif (tweet_scrapper_post.is_long_text_failed_text(reuse_posts[post_url].get('text'))
                  and _has_readable_text(post)):
                reuse_posts[post_url] = post
    return reuse_posts

def _get_reusable_value(reuse_candidate, field: str):
    """
    재사용 후보 게시물에서 field 값을 꺼냅니다.
    값이 비어 있지 않은 문자열이고 API 실패 문구(API_ERROR_TEXT)가 아닐 때만 그 값을, 아니면 None 을 반환합니다.
    """
    if not reuse_candidate:
        return None
    value = reuse_candidate.get(field)
    if isinstance(value, str) and value.strip() and value != API_ERROR_TEXT:
        return value
    return None

# 원문을 한국어로 보는 한글 비율 기준 (URL·@계정·#태그·$티커를 뺀 글자 중 한글의 비율)
KOREAN_TEXT_MIN_RATIO = 0.3

# 한글 비율을 셀 때 원문에서 지우는 부분: URL, @계정, #태그, $티커
_KOREAN_RATIO_EXCLUDE_PATTERN = tweet_quality_check._KOREAN_RATIO_EXCLUDE_PATTERN

def is_korean_text(text: str) -> bool:
    """
    원문이 한국어인지 판별합니다.
    URL, @계정, #태그, $티커를 지운 나머지에서 글자(str.isalpha() 가 참인 문자) 중 한글(가~힣)의 비율이
    KOREAN_TEXT_MIN_RATIO 이상이면 한국어로 봅니다. 숫자와 기호는 글자로 세지 않으며, 남는 글자가 없으면 False 입니다.
    """
    if not text:
        return False
    letters = [ch for ch in _KOREAN_RATIO_EXCLUDE_PATTERN.sub("", text) if ch.isalpha()]
    if not letters:
        return False
    korean_cnt = sum(1 for ch in letters if '가' <= ch <= '힣')
    return korean_cnt / len(letters) >= KOREAN_TEXT_MIN_RATIO

# 번역·제목·요약 프롬프트에 공통으로 넣는 언어 지시.
# 원문은 영어만이 아니라 일본어 등일 수 있어, 원문을 "English text" 라고 부르지 않고 결과를 한국어로만 쓰게 한다.
# 원문 앞의 지시문 안(KOREAN_ONLY_INSTRUCTION)과 원문 뒤(KOREAN_ONLY_REMINDER)에 함께 넣는다.
# 시험(2026-12)에서 지시문 안에만 넣으면 일본어 원문의 제목이 여전히 일본어로 나오는 경우가 많았고(6건 중 3~4건),
# 원문 뒤에도 넣었을 때 일본어 원문의 제목·요약이 모두 한국어로 나왔다.
KOREAN_ONLY_INSTRUCTION = "Write only in Korean (Hangul), never in the original language of the text."
KOREAN_ONLY_REMINDER = "Answer only in Korean, never in the original language of the text."
# 원문이 한국어일 때(제목·요약만 요청)의 언어 지시. 위 문장의 "원문의 언어로 쓰지 말라"는
# "한국어로 쓰라"와 모순되므로 뺀다. 비한국어 원문의 프롬프트는 시험한 문안 그대로 위 문장을 쓴다.
KOREAN_SOURCE_INSTRUCTION = "Write only in Korean (Hangul)."
KOREAN_SOURCE_REMINDER = "Answer only in Korean."

def _wrap_original_text(original_text: str, reminder: str = KOREAN_ONLY_REMINDER) -> str:
    """프롬프트 끝에 붙는 원문 부분: --- 로 감싼 원문과 그 뒤의 언어 지시"""
    return f"\n\n---\n{original_text}\n---\n{reminder}"

# --- 일일 요약의 품질 게이트 ---
#
# main 이 새로 만든 번역·제목·요약을 저장하기 전에 교정·검사하고(tweet_quality_check), 걸린 필드만 상위 모델로 다시 요청한다.
# 일본어 원문 글은 검사가 잡지 못하는 오류(이름 표기, 뜻)가 많아 첫 요청부터 상위 모델로 한다.
# 일본어가 아닌 원문 글은 기본 모델이 금액의 자릿수를 틀리는 일이 있어($400 Billion -> 400억 달러) 그 검사를 더한다.
# 과거 글 보완 도구(tweet_summary_backfill)와 단건 URL CLI 는 게이트를 주지 않으므로 해당하지 않는다.

# 게이트를 켜고 끄는 환경 변수. main 이 불릴 때 읽는다 (build_quality_gate)
QUALITY_GATE_ENV = "TWEET_QUALITY_GATE"
QUALITY_GATE_ON = "on"          # 교정·검사·다시 요청 (변수가 없거나 비어 있을 때의 기본값)
QUALITY_GATE_CHECK = "check"    # 검사하고 로그·집계만 남긴다. 값은 Gemini 가 돌려준 그대로 두고 다시 요청하지 않는다
QUALITY_GATE_OFF = "off"

# 게이트의 검사 가운데 일본어가 아닌 원문의 금액 자릿수 검사만 켜고 끄는 환경 변수. 게이트가 켜져 있을 때(on·check)만 읽는다 (build_quality_gate)
EN_AMOUNT_CHECK_ENV = "TWEET_EN_AMOUNT_CHECK"
EN_AMOUNT_CHECK_ON = "on"       # 변수가 없거나 비어 있을 때의 기본값
EN_AMOUNT_CHECK_OFF = "off"

# 상위 모델: 걸린 필드의 재요청과 일본어 원문 글의 첫 요청에 쓴다.
# 과거 글 보완의 SUMMARIZE_MODEL·SUMMARIZE_THINKING_LEVEL 과 같은 값이어야 한다
QUALITY_RETRY_MODEL = "gemini-helium"
QUALITY_RETRY_THINKING_LEVEL = "MINIMAL"
QUALITY_RETRY_COOLDOWN_KEY = "quality_retry"    # 상위 모델의 장애가 기본 모델 호출을 막지 않도록 쿨다운을 따로 둔다
QUALITY_RETRY_CALL_TIME_LIMIT = 60.0            # 상위 모델 호출 한 번의 시간 한도(초)
QUALITY_RETRY_MAX_PER_FIELD = 2                 # 필드 하나를 다시 요청하는 최대 횟수 (처음 포함 3번. 과거 글 보완과 같다)
# 실행 한 번(main 한 번)의 한도. 모델 이상이나 오탐 폭증으로 배치가 길어지지 않게 한다 (평소에는 실행당 2회 미만으로 예상)
# 이름은 RETRY 지만 어느 한도든 다 쓰면 재요청과 일본어 원문 글의 첫 요청을 모두 멈춘다
QUALITY_RETRY_MAX_CALLS_PER_RUN = 40            # 다시 요청하는 횟수 (일본어 원문 글의 첫 요청은 세지 않는다)
QUALITY_RETRY_TIME_BUDGET = 180.0               # 상위 모델에 쓴 시간(재요청 + 일본어 원문 글의 첫 요청)의 합계(초)

def _is_usable_answer(answer: str) -> bool:
    """Gemini 의 답이 쓸 수 있는 글인지 (실패 문구와 공백뿐인 답은 아님)"""
    return answer != API_ERROR_TEXT and bool(answer.strip())

@dataclass
class QualityGate:
    """
    실행 한 번(main 한 번)의 품질 게이트. process_posts 가 새로 만들 필드마다 request_first_answer 를, 글마다 check_post 를 부르고,
    main 이 끝에 log_summary 를 부른다.
    상위 모델을 쓴 횟수·시간의 한도와 집계는 여러 사용자에 걸쳐 이 객체 하나에 쌓인다.
    """
    mode: str                              # QUALITY_GATE_ON 또는 QUALITY_GATE_CHECK
    terms: tweet_term_fix.TermList         # 깨진 용어를 고칠 때 쓰는 용어 목록
    english_amounts: bool = False          # 일본어가 아닌 원문의 금액 자릿수도 검사할지 (TWEET_EN_AMOUNT_CHECK)
    retry_calls: int = 0                   # 다시 요청한 횟수
    first_request_calls: int = 0           # 일본어 원문 글의 첫 요청을 상위 모델로 한 횟수 (횟수 한도에는 넣지 않는다)
    retry_seconds: float = 0.0             # 상위 모델에 쓴 시간(재요청 + 일본어 원문 글의 첫 요청)의 합계(초)
    limit_warned: bool = False             # 한도를 다 썼다는 로그를 남겼는지 (실행당 한 번)
    # 상위 모델이 실제로 쓴 양 (call_gemini_api 의 usage)
    retry_usage: Counter = field(default_factory=Counter)          # 걸린 필드의 재요청
    first_request_usage: Counter = field(default_factory=Counter)  # 일본어 원문 글의 첫 요청
    # 필드 수: checked, fixed, flagged, retry_passed, unresolved, retry_blocked
    stats: Counter = field(default_factory=Counter)

    def request_first_answer(self, post: dict, name: str, prompt_text: str, stats: Counter, client=None):
        """
        일본어 원문 글(가나가 있음)이면 필드의 첫 요청을 상위 모델로 합니다. 프롬프트 끝에 first_request_instructions 를 덧붙입니다.
        (과거 글 보완의 첫 요청과 같다) 게이트 안에서 난 예외는 ERROR 로그를 남기고 기본 모델에 맡깁니다.
        :param Counter stats: process_posts 의 통계. 상위 모델로 요청하면 gemini_calls 를 1 더한다
        :return: 상위 모델의 답. 기본 모델로 요청해야 하면 None (check 모드, 일본어 원문이 아님, 쿨다운 중, 한도를 다 씀,
                 상위 모델의 답이 실패 문구이거나 공백뿐임)
        :raises gemini_config.GeminiConfigError: 설정 오류는 그대로 올립니다.
        """
        try:
            source = post["text"]
            if self.mode != QUALITY_GATE_ON or not tweet_quality_check.has_kana(source) or not self._can_retry():
                return None
            instruction = tweet_quality_check.first_request_instructions(source)[name]
            stats['gemini_calls'] += 1
            self.first_request_calls += 1
            logger.info(f"[품질 검사] 일본어 원문이라 첫 요청부터 상위 모델로 요청 ({name}, 이번 실행 첫 요청 {self.first_request_calls}건째): "
                        f"{post.get('url')}")
            answer = self._call_retry_model(f"{prompt_text}\n{instruction}", self.first_request_usage, client)
            if _is_usable_answer(answer):
                return answer
            logger.warning(f"[품질 검사] 상위 모델의 첫 요청에서 쓸 수 있는 답을 받지 못해 기본 모델로 요청합니다 ({name}): {post.get('url')}")
        except gemini_config.GeminiConfigError:
            raise
        except Exception as e:
            logger.error(f"[품질 검사] 오류가 나 기본 모델로 첫 요청을 합니다 ({name}): {post.get('url')} => {type(e).__name__}: {e}",
                         exc_info=True)
        return None

    def check_post(self, post: dict, prompts: dict, client=None):
        """
        글 한 건에서 이번에 Gemini 로 새로 만든 필드를 교정·검사하고, 걸린 필드만 다시 요청해 post 의 값을 최종 값으로 바꿉니다.
        실패 문구와 빈 답은 보지 않습니다. (지금 값 그대로 저장되고 다음 배치가 다시 요청한다)
        게이트 안에서 난 예외는 배치를 멈추지 않습니다. 그 필드는 Gemini 가 처음 돌려준 값 그대로 두고 ERROR 로그를 남깁니다.
        :param dict prompts: 이번에 새로 만든 필드 이름 -> 첫 요청의 프롬프트 (first_request_instructions 를 붙이기 전의 것)
        :raises gemini_config.GeminiConfigError: 다시 요청할 때 난 설정 오류는 그대로 올립니다.
        """
        for name, prompt_text in prompts.items():
            if not _is_usable_answer(post[name]):
                continue
            try:
                value = self._check_field(post, name, prompt_text, client)
            except gemini_config.GeminiConfigError:
                raise
            except Exception as e:
                logger.error(f"[품질 검사] 오류가 나 Gemini 가 처음 돌려준 값을 그대로 둡니다 ({name}): {post.get('url')} "
                             f"=> {type(e).__name__}: {e}", exc_info=True)
            else:
                if self.mode == QUALITY_GATE_ON:
                    post[name] = value

    def _check_field(self, post: dict, name: str, prompt_text: str, client) -> str:
        """필드 하나를 교정·검사하고, 걸리면 다시 요청합니다. :return: 저장할 값 (check 모드에서는 쓰지 않는다)"""
        self.stats["checked"] += 1
        value, problem, fixed = self._fix_and_check(post, name, post[name])
        if problem:
            self.stats["flagged"] += 1
            if self.mode == QUALITY_GATE_ON:
                value, problem, retry_fixed = self._retry_field(post, name, prompt_text, value, problem, client)
                fixed = fixed or retry_fixed
                if problem:
                    self.stats["unresolved"] += 1
                    logger.warning(f"[품질 검사 미해결] {post.get('url')} {name} {problem['reason']}: {'; '.join(problem['findings'])}")
                else:
                    self.stats["retry_passed"] += 1
            else:
                logger.info(f"[품질 검사] 걸림 ({tweet_quality_check.describe_problems({name: problem})}) "
                            f"→ 관찰만 함: {post.get('url')}")
        self.stats["fixed"] += fixed
        return value

    def _fix_and_check(self, post: dict, name: str, answer: str) -> tuple:
        """
        Gemini 의 답을 교정하고 검사합니다. 고칠 것이 없으면 답을 글자 그대로 돌려줍니다.
        :return: (교정한 값, find_value_problem 결과(통과했으면 None), 교정했는지)
        """
        source, value, fixes = post["text"], answer, []
        if name == "translated_text":
            value, stripped = tweet_quality_check.strip_translation_preface(answer)
            if stripped:
                fixes.append({"before": answer.strip().partition("\n")[0], "after": "(번역 머리말 지움)"})
        value, value_fixes = tweet_quality_check.fix_summary_value(value, source, self.terms, name)
        for fix in fixes + value_fixes:
            before, after = (tweet_quality_check._show_text(fix[key]) for key in ("before", "after"))
            observed = "" if self.mode == QUALITY_GATE_ON else " (관찰만 함)"
            logger.info(f"[품질 검사] 자동 교정{observed} ({name}: {before} → {after}): {post.get('url')}")
        problem = tweet_quality_check.find_value_problem(value, source, name, english_amounts=self.english_amounts)
        return value, problem, value != answer

    def _retry_field(self, post: dict, name: str, prompt_text: str, value: str, problem: dict, client) -> tuple:
        """
        걸린 필드를 상위 모델에 다시 요청합니다. 답마다 교정·검사하고, 통과한 답이 나오면 멈춥니다.
        끝까지 걸리거나 한도·쿨다운·실패(실패 문구, 빈 답)로 멈추면 그때까지 나온 값 중 가장 적게 걸린 것(같으면 먼저 나온 것)을 씁니다.
        프롬프트 끝에는 first_request_instructions, RETRY_KEEP_IDENTIFIERS, retry_instruction 의 지시를 차례로 덧붙입니다.
        :param value: 교정한 첫 값
        :param problem: 그 값의 find_value_problem 결과
        :return: (쓸 값, 그 값의 문제 또는 None, 재요청한 답을 교정했는지)
        """
        source, best, any_fixed = post["text"], (value, problem), False
        first_instruction = tweet_quality_check.first_request_instructions(source)[name]
        for attempt in range(1, QUALITY_RETRY_MAX_PER_FIELD + 1):
            if not self._can_retry():
                self.stats["retry_blocked"] += 1
                break
            self.retry_calls += 1
            logger.info(f"[품질 검사] 걸림 ({tweet_quality_check.describe_problems({name: problem})}) → 상위 모델로 다시 요청 "
                        f"({attempt}/{QUALITY_RETRY_MAX_PER_FIELD}, 이번 실행 {self.retry_calls}건째): {post.get('url')}")
            retry_instruction = tweet_quality_check.retry_instruction(value, source, problem, name,
                                                                      english_amounts=self.english_amounts)
            retry_prompt = "\n".join([prompt_text, first_instruction, tweet_quality_check.RETRY_KEEP_IDENTIFIERS, retry_instruction])
            answer = self._call_retry_model(retry_prompt, self.retry_usage, client)
            if not _is_usable_answer(answer):
                break
            value, problem, fixed = self._fix_and_check(post, name, answer)
            any_fixed = any_fixed or fixed
            if problem is None:
                return value, None, any_fixed
            if tweet_quality_check._problem_score(problem) < tweet_quality_check._problem_score(best[1]):
                best = (value, problem)
        return *best, any_fixed

    def _can_retry(self) -> bool:
        """
        지금 상위 모델을 부를 수 있는지. 쿨다운 중이거나 이번 실행의 한도를 다 썼으면 False (한도를 처음 다 썼을 때 WARNING)
        이름과 달리 재요청뿐 아니라 일본어 원문 글의 첫 요청도 이 판정을 따른다. (request_first_answer)
        """
        if _is_gemini_blocked(QUALITY_RETRY_COOLDOWN_KEY):
            return False
        if self.retry_calls >= QUALITY_RETRY_MAX_CALLS_PER_RUN:
            limit = f"횟수 {QUALITY_RETRY_MAX_CALLS_PER_RUN}회"
        elif self.retry_seconds >= QUALITY_RETRY_TIME_BUDGET:
            limit = f"시간 {QUALITY_RETRY_TIME_BUDGET:.0f}초"
        else:
            return True
        if not self.limit_warned:
            self.limit_warned = True
            logger.warning(f"[품질 검사] 상위 모델 한도({limit})를 다 써 이번 실행의 남은 필드는 상위 모델로 요청하지 않습니다.")
        return False

    def _call_retry_model(self, prompt_text: str, usage: Counter, client) -> str:
        """상위 모델 호출 한 번. 쓴 시간을 더합니다. 실패해도 기본 모델의 쿨다운(_gemini_blocked_until)은 건드리지 않습니다."""
        options = {} if client is None else {"client": client}
        started_at = time.monotonic()
        answer = call_gemini_api(prompt_text, model=QUALITY_RETRY_MODEL, thinking_level=QUALITY_RETRY_THINKING_LEVEL,
                                 time_limit=QUALITY_RETRY_CALL_TIME_LIMIT, cooldown_key=QUALITY_RETRY_COOLDOWN_KEY,
                                 usage=usage, **options)
        self.retry_seconds += time.monotonic() - started_at
        return answer

    def log_summary(self):
        """실행 끝의 집계 로그: 필드 수 여섯 줄과 상위 모델 사용 건수 한 줄 (한 건도 쓰지 않았어도 남긴다)"""
        for label, key in (("검사한 필드", "checked"), ("자동 교정한 필드", "fixed"), ("걸린 필드", "flagged"),
                           ("재요청으로 통과한 필드", "retry_passed"), ("끝까지 걸린 필드", "unresolved"),
                           ("한도·쿨다운으로 재요청하지 못한 필드", "retry_blocked")):
            logger.info(f"Tweet 품질 검사 집계 - {label}: {self.stats[key]}개")
        usage = self.retry_usage + self.first_request_usage
        logger.info(f"[상위 모델 사용] {QUALITY_RETRY_MODEL}/{QUALITY_RETRY_THINKING_LEVEL} - {usage['calls']}건 "
                    f"(재요청 {self.retry_usage['calls']}건, 일본어 원문 첫 요청 {self.first_request_usage['calls']}건) "
                    f"· 성공 {usage['succeeded']}건 · 실패 {usage['calls'] - usage['succeeded']}건 · API 요청 {usage['requests']}회")

def build_quality_gate():
    """
    환경 변수 TWEET_QUALITY_GATE 를 읽어 이번 실행에 쓸 QualityGate 를 만듭니다. (앞뒤 공백과 대소문자는 무시)
    없거나 비어 있으면 on 입니다. 모르는 값은 끄려다 오타를 낸 것일 수 있어 끄고 WARNING 을 남깁니다.
    게이트를 켜면 TWEET_EN_AMOUNT_CHECK 를 같은 규칙으로 읽어 일본어가 아닌 원문의 금액 자릿수 검사를 켜거나 끕니다.
    용어 목록을 읽지 못하면 ERROR 를 남기고 이번 실행은 게이트 없이 돕니다.
    :return: QualityGate. 끄면 None
    """
    mode = os.environ.get(QUALITY_GATE_ENV, "").strip().lower() or QUALITY_GATE_ON
    if mode == QUALITY_GATE_OFF:
        return None
    if mode not in (QUALITY_GATE_ON, QUALITY_GATE_CHECK):
        logger.warning(f"[품질 검사] {QUALITY_GATE_ENV} 의 값을 알 수 없어 품질 검사를 끕니다: {mode!r} "
                       f"({QUALITY_GATE_ON}·{QUALITY_GATE_CHECK}·{QUALITY_GATE_OFF} 중 하나)")
        return None
    try:
        terms = tweet_term_fix.load_terms()
    except Exception as e:
        logger.error(f"[품질 검사] 용어 목록을 읽지 못해 이번 실행은 품질 검사 없이 진행합니다. => {type(e).__name__}: {e}")
        return None
    amount_check = os.environ.get(EN_AMOUNT_CHECK_ENV, "").strip().lower() or EN_AMOUNT_CHECK_ON
    if amount_check not in (EN_AMOUNT_CHECK_ON, EN_AMOUNT_CHECK_OFF):
        logger.warning(f"[품질 검사] {EN_AMOUNT_CHECK_ENV} 의 값을 알 수 없어 영어 원문의 금액 검사를 끕니다: {amount_check!r} "
                       f"({EN_AMOUNT_CHECK_ON}·{EN_AMOUNT_CHECK_OFF} 중 하나)")
    return QualityGate(mode, terms, english_amounts=amount_check == EN_AMOUNT_CHECK_ON)

# --- 첨부 사진 읽기 ---
#
# main 이 모든 사용자의 번역·요약을 저장한 뒤, 이번 실행에서 처리한 글의 첨부 사진을 읽어 image_texts 필드에 넣는다.
# 내려받기, 답 정리, 여러 장을 동시에 읽는 판독기는 tweet_image_text 에 있고, 여기에는 판독기에 넘길 Gemini 호출만 둔다.

IMAGE_TEXT_MODEL = "gemini-helium"
IMAGE_TEXT_THINKING_LEVEL = "MINIMAL"
IMAGE_TEXT_COOLDOWN_KEY = "image_text"  # 사진 읽기의 포기·시간 초과가 번역·요약 호출을 막지 않도록 쿨다운을 따로 둔다
IMAGE_TEXT_CALL_TIME_LIMIT = 45.0       # 사진 한 장의 Gemini 호출 시간 한도(초)
IMAGE_TEXT_MAX_OUTPUT_TOKENS = 8192     # 답의 토큰 수 상한. 생각 토큰도 여기에 들어가 2,048 에서는 표 한 장이 잘렸다

def read_image_text(image_bytes: bytes, mime_type: str, usage: Counter, client=None) -> str | None:
    """
    사진 한 장을 Gemini 에 보내 내용을 글로 받습니다. (tweet_image_text.ImageTextReader 의 read_image)
    여러 스레드에서 동시에 불립니다. 스레드끼리 함께 쓰는 것은 Gemini 클라이언트와 쿨다운 시각뿐이고 usage 는 사진마다 따로 받습니다.
    :param Counter usage: call_gemini_api 의 usage
    :param client: 선택적 Gemini 클라이언트 주입 객체. None 이면 get_gemini_client() 로 지연 초기화합니다.
    :return: 모델의 답 그대로. 실패했거나 공백뿐이면 None
    :raises gemini_config.GeminiConfigError: 설정 오류는 그대로 올립니다.
    """
    image_part = types.Part.from_bytes(data=image_bytes, mime_type=mime_type)
    answer = call_gemini_api([image_part, tweet_image_text.IMAGE_TEXT_PROMPT], client=client, model=IMAGE_TEXT_MODEL,
                             thinking_level=IMAGE_TEXT_THINKING_LEVEL, time_limit=IMAGE_TEXT_CALL_TIME_LIMIT,
                             cooldown_key=IMAGE_TEXT_COOLDOWN_KEY, usage=usage, max_output_tokens=IMAGE_TEXT_MAX_OUTPUT_TOKENS)
    return answer if _is_usable_answer(answer) else None

def process_posts(input_filename: str, summarized_posts: list, reuse_posts: dict = None, stats: Counter = None, client=None,
                  extra_instructions: dict = None, gemini_options: dict = None, quality_gate: QualityGate = None):
    """
    JSON 파일을 읽고, 각 게시물을 처리한 후, summarized_posts 리스트에 추가

    이미 요약한 게시물은 Gemini API 를 다시 호출하지 않고 기존 결과를 재사용합니다.
      - reuse_posts 에서 url 로 찾은 게시물의 원문(text)이 지금 원문과 같을 때만 재사용 후보로 쓴다.
        원문이 다르면(수정된 글, 수집 실패 후 다시 수집된 글) 전부 다시 요약한다.
      - 재사용은 필드 단위다. 필요한 필드(translated_text / title / summary)마다 후보의 값이 비어 있지 않고
        API 실패 문구가 아니면 그 값을 쓰고, 아니면 그 필드만 Gemini API 를 호출한다.
      - 15자 이상인 한국어 원문(is_korean_text)은 번역을 요청하지 않고 translated_text 를 빈 문자열로 둔다.
        이 값은 재사용 후보를 보지 않고 항상 비운다. (누적 파일에 남은 번역 거절 문구를 이어 쓰지 않도록)
        250자 이상이면 title / summary 는 위 규칙대로 재사용하거나 생성한다.
      - 처리한 게시물은 reuse_posts 에 반영해, 같은 실행에서 같은 url 이 다시 나오면 재사용되게 한다.

    본문이 긴 글 실패 표지('ft timeout')인 게시물은 같은 url 의 정상 게시물을 대신하지 못합니다. (수집기는 이제 이 값을 만들지
    않지만 예전 수집 파일에 남아 있다) reuse_posts 의 같은 url 게시물이 정상이면 표지 게시물을 버리고 그 게시물을 그대로 넣으며
    (Gemini API 호출 없음), 없거나 그것도 읽지 못한 게시물이면 표지 게시물을 다른 글처럼 처리한다. (15자 미만이라 그대로 들어간다)

    첨부 사진의 글(image_texts)은 reuse_posts 의 같은 url 게시물에서 이어받기만 하고, 사진을 내려받거나 읽지 않습니다. (읽는 것은 main)
      - 사진의 글은 본문에 달려 있지 않으므로 원문이 다르거나 비어 있어도 이어받는다. 지금 image_urls 에 있는 사진의 것만 복사한다.
      - 사진 읽기를 꺼도(TWEET_IMAGE_TEXT=off) 이어받는다. 이미 읽은 값이 누적 파일에서 사라지지 않게 하려는 것이다.
      - 게시물에 이미 키가 있으면 그대로 둔다.

    :param str input_filename: 수집 결과 파일 경로 ({user}_posts.json)
    :param list summarized_posts: 처리한 게시물을 추가할 리스트
    :param dict reuse_posts: 이미 요약한 게시물 맵 (url -> 게시물). 처리한 게시물이 이 맵에 반영된다.
                             None 이면 빈 맵으로 시작하므로 이전 누적에서 재사용하는 것은 없지만,
                             같은 호출 안에서 같은 url(같은 원문)이 다시 나오면 앞서 처리한 결과를 재사용한다
    :param Counter stats: 실행 통계를 누적할 Counter
                          (gemini_calls: Gemini API 호출 횟수. quality_gate 의 재요청은 세지 않는다,
                           reused_posts: 필요한 필드를 모두 재사용한 게시물 수,
                           partially_reused_posts: 일부 필드만 재사용하고 나머지는 다시 요약한 게시물 수,
                           korean_posts: 한국어 원문이라 번역을 생략한 게시물 수,
                           kept_stored_posts: 본문이 긴 글 실패 표지라 저장된 정상 게시물을 대신 넣은 수)
    :param client: 선택적 Gemini 클라이언트 주입 객체. None 이면 실제 Gemini 호출 시점에 get_gemini_client() 로 지연 초기화합니다.
    :param dict extra_instructions: 필드 이름 -> 그 필드의 프롬프트 맨 끝(원문 뒤의 언어 지시 다음 줄)에 덧붙일 지시. 과거 트윗 요약
                                    보완 배치(summarize·resummarize)만 쓴다. None 이면(일일 배치) 프롬프트는 그대로다
    :param dict gemini_options: call_gemini_api 에 그대로 넘길 선택 인자 (model, thinking_level). 위와 같은 배치만 쓴다.
                                None 이면(일일 배치) 기본 모델과 기본 요청 설정을 쓴다
    :param QualityGate quality_gate: 이번에 Gemini 로 새로 만든 필드를 교정·검사하고 걸린 필드만 다시 요청할 게이트. 일일 배치(main)만
                                     준다. 일본어 원문 글은 첫 요청부터 상위 모델로 한다. 재사용한 필드는 보지 않는다.
                                     None 이면 기본 모델이 돌려준 값을 그대로 쓴다
    :raises ValueError: quality_gate 를 extra_instructions 나 gemini_options 와 함께 줬을 때 (과거 글 보완의 재요청과 겹치지 않도록)
    :raises gemini_config.GeminiConfigError: Gemini 호출이 필요한 게시물 처리 중 client 가 None 이고 설정이 유효하지 않을 때 전파됩니다.
    """
    if quality_gate is not None and (extra_instructions is not None or gemini_options is not None):
        raise ValueError("quality_gate 는 extra_instructions·gemini_options 와 함께 쓸 수 없습니다.")
    if reuse_posts is None:
        reuse_posts = {}
    if stats is None:
        stats = Counter()

    try:
        logger.info(f"load data from {input_filename} ...")
        with open(input_filename, 'r', encoding='utf-8') as f:
            posts = json.load(f).get('data', [])
    except FileNotFoundError:
        logger.warning(f"입력 파일 '{input_filename}'을(를) 찾을 수 없습니다.")
        return
    except json.JSONDecodeError:
        logger.warning(f"'{input_filename}' 파일이 올바른 JSON 형식이 아닙니다.", exc_info=True)
        return    

    for i, post in enumerate(posts):
        original_text = post.get("text", "")
        post_identifier = post.get('id', f"index_{i}")
        logger.info(f"Tweet 처리 시작: {post_identifier}")

        if not original_text:
            logger.info("  - 내용이 비어있어 API 호출을 건너뜁니다.")
            tweet_image_text.carry_over_image_texts(post, reuse_posts.get(post.get('url')))
            summarized_posts.append(post)
            continue

        # 본문을 읽지 못한 글(실패 표지)은 저장된 정상 글을 대신하지 못한다. 저장된 글이 정상이면 그 글을 그대로 결과에 넣는다.
        if tweet_scrapper_post.is_long_text_failed_text(original_text):
            stored_post = reuse_posts.get(post.get('url')) if post.get('url') else None
            if stored_post is not None and _has_readable_text(stored_post):
                logger.info(f"  - 본문을 읽지 못한 글이라 저장된 정상 글을 유지합니다: {post['url']}")
                # main 이 결과의 글에 사진의 글과 [중복] 태그를 붙이므로, 맵과 결과가 같은 객체를 쓰지 않게 사본을 넣는다.
                summarized_posts.append(dict(stored_post))
                stats['kept_stored_posts'] += 1
                continue

        text_len = len(original_text)

        # 원문이 한국어이면 번역을 요청하지 않는다. (15자 미만은 어차피 처리하지 않으므로 판별하지 않는다)
        is_korean = text_len >= 15 and is_korean_text(original_text)

        # 생성할 필드와 프롬프트 (Gemini API 는 이 순서대로 호출한다)
        field_prompts = []
        # 제목·요약 프롬프트의 언어 지시 (한국어 원문에는 "원문의 언어로 쓰지 말라"를 넣지 않는다)
        language_instruction = KOREAN_SOURCE_INSTRUCTION if is_korean else KOREAN_ONLY_INSTRUCTION
        language_reminder = KOREAN_SOURCE_REMINDER if is_korean else KOREAN_ONLY_REMINDER

        if text_len >= 250:
            if is_korean:
                logger.info(f"  - 내용 길이({text_len}) >= 250. 한국어 원문이라 번역은 생략하고 타이틀 & 요약을 생성 진행합니다.")
            else:
                logger.info(f"  - 내용 길이({text_len}) >= 250. 번역 및 타이틀 & 요약을 생성 진행합니다.")
                translation_prompt = (
                    f"Translate the following text into Korean. {KOREAN_ONLY_INSTRUCTION} "
                    f"Provide only the Korean translation itself, "
                    f"without any introductory sentence, notes, explanations, or separator lines."
                    f"{_wrap_original_text(original_text)}")
                field_prompts.append(('translated_text', translation_prompt))

            title_prompt = (
                f"Create a concise and representative title in Korean for the following text. {language_instruction} "
                f"Provide only the title text without any quotation marks or extra words."
                f"{_wrap_original_text(original_text, language_reminder)}")
            field_prompts.append(('title', title_prompt))

            summary_prompt = (
                f"Summarize the following text into a 3-point bullet list in most natural and modern Korean. "
                f"{language_instruction} "
                f"Do not provide any other explanations or the original text.:"
                f"{_wrap_original_text(original_text, language_reminder)}")
            field_prompts.append(('summary', summary_prompt))

        elif 15 <= text_len < 250:
            if is_korean:
                logger.info(f"  - 내용 길이({text_len}) < 250. 한국어 원문이라 번역을 생략합니다.")
            else:
                logger.info(f"  - 내용 길이({text_len}) < 250. 번역만 진행합니다.")
                # 한 문장으로 만들라고 하면 여러 문장·링크 안내가 빠지므로 모든 문장을 옮기게 하고,
                # 번역 후보를 여러 개 나열하지 않도록 번역문 하나만 요청한다.
                translation_prompt = (
                    f"Translate the following text into most natural and modern Korean. {KOREAN_ONLY_INSTRUCTION} "
                    f"Translate every sentence without omitting any, and provide only one translation "
                    f"without any other options or labels.:"
                    f"{_wrap_original_text(original_text)}")
                field_prompts.append(('translated_text', translation_prompt))

        else:
            logger.info(f"  - 내용 길이({text_len}) < 15. 처리를 건너뜁니다.")

        if is_korean:
            # 번역 생략 로그는 위의 길이 안내 로그에 함께 남긴다.
            # 키는 두고 값만 비워, 처리하지 않은 게시물(키 없음)과 구분한다.
            # 재사용 후보는 보지 않는다. (누적 파일에 남은 번역 거절 문구를 이어 쓰지 않도록)
            # title / summary 앞에 오도록 field_prompts 처리 전에 넣는다. (키 순서: translated_text -> title -> summary)
            post['translated_text'] = ""
            stats['korean_posts'] += 1

        # 같은 url 로 이미 요약한 게시물이 있고 원문이 같으면 재사용 후보로 쓴다.
        post_url = post.get('url')
        reuse_candidate = reuse_posts.get(post_url) if post_url else None
        if reuse_candidate is not None and reuse_candidate.get('text') != original_text:
            reuse_candidate = None

        reused_fields = []
        requested_prompts = {}  # 이번에 Gemini 로 새로 만든 필드 -> 첫 요청의 프롬프트
        for field, prompt_text in field_prompts:
            reusable_value = _get_reusable_value(reuse_candidate, field)
            if reusable_value is not None:
                post[field] = reusable_value
                reused_fields.append(field)
            else:
                answer = None
                if quality_gate is not None:
                    answer = quality_gate.request_first_answer(post, field, prompt_text, stats, client)
                if answer is None:
                    stats['gemini_calls'] += 1
                    if extra_instructions and field in extra_instructions:
                        prompt_text = f"{prompt_text}\n{extra_instructions[field]}"
                    options = dict(gemini_options or {})
                    if client is not None:
                        options['client'] = client
                    answer = call_gemini_api(prompt_text, **options)
                post[field] = answer
                requested_prompts[field] = prompt_text

        if quality_gate is not None:
            quality_gate.check_post(post, requested_prompts, client)

        if reused_fields:
            if len(reused_fields) == len(field_prompts):
                stats['reused_posts'] += 1
                logger.info("  - 이미 요약한 게시물이라 기존 결과를 재사용합니다.")
            else:
                stats['partially_reused_posts'] += 1
                resummarized_fields = [field for field, _ in field_prompts if field not in reused_fields]
                logger.info(f"  - 기존 결과 일부를 재사용합니다. 재사용: {', '.join(reused_fields)}, "
                            f"다시 요약: {', '.join(resummarized_fields)}")

        # 원문이 달라도 이어받으므로 reuse_candidate(원문이 다르면 None)가 아니라 재사용 맵의 게시물을 넘긴다.
        tweet_image_text.carry_over_image_texts(post, reuse_posts.get(post_url))
        summarized_posts.append(post)

        # 방금 처리한 게시물을 재사용 맵에 반영 (같은 실행에서 같은 url 이 다시 나오면 재사용)
        if post_url:
            reuse_posts[post_url] = post

def _resolve_data_dir(data_dir: str = None) -> str:
    """작업 폴더. data_dir 를 받지 않았으면 (import 할 때가 아니라) 부르는 시점의 {프로젝트}/data 입니다."""
    return data_dir or os.path.join(pjt_home_path, 'data')

# GCS 일자 폴더의 누적 파일 이름 (로컬 작업 폴더에도 같은 이름으로 쓴다)
AGG_FILE_NAME = 'summarized_posts_agg.json'

# 누적 파일 저장이 다른 실행의 쓰기와 충돌했을 때 다시 읽어 합쳐 올리는 것까지 포함한 최대 시도 횟수
AGG_SAVE_MAX_ATTEMPTS = 3

@dataclass
class AggSnapshot:
    """마지막으로 읽거나 쓴 GCS 누적 파일의 게시물과 그 generation. 파일이 없으면 AggSnapshot([], 0)"""
    posts: list
    generation: int

def load_summarized_posts_agg(date_str: str) -> AggSnapshot:
    """
    GCS {date_str}/summarized_posts_agg.json 을 로컬 파일을 거치지 않고 메모리로 읽습니다.

    JSON 파싱 오류(UTF-8 로 읽을 수 없는 것 포함)와 형식 오류(게시물(dict) 목록이 아님)는 ValueError 계열로,
    GCS 예외는 그대로 올립니다. (깨졌거나 읽지 못한 누적 파일을 빈 것으로 보고 덮어쓰지 않도록)

    :param str date_str: 누적 파일 일자 (yyyymmdd)
    :return: 게시물 list 와 generation (AggSnapshot). 파일이 없으면 AggSnapshot([], 0)
    """
    content, generation = gcs_download_json.download_bytes_with_generation(file_name=AGG_FILE_NAME, date_str=date_str)
    if content is None:
        return AggSnapshot([], 0)

    posts_agg = json.loads(content.decode('utf-8'))
    if not isinstance(posts_agg, list) or not all(isinstance(post, dict) for post in posts_agg):
        raise ValueError(f"{date_str}/{AGG_FILE_NAME} 이 게시물(dict) 목록 형식이 아닙니다.")

    return AggSnapshot(posts_agg, generation)

def serialize_posts(posts: list) -> bytes:
    """
    누적 파일의 바이트를 만듭니다: json.dump(posts, f, ensure_ascii=False, indent=4) 로 쓴 UTF-8 파일과 같고 끝에 줄바꿈이 없습니다.
    하류(tech_news_search)가 파일 MD5 로 변경을 판단하므로 형식을 바꾸지 않습니다.
    """
    return json.dumps(posts, ensure_ascii=False, indent=4).encode('utf-8')

def save_summarized_posts_agg(summarized_posts: list, snapshot: AggSnapshot, base_ymd: str, data_dir: str = None) -> AggSnapshot:
    """
    이번 실행에서 처리한 게시물과 GCS 당일 누적(snapshot)을 합쳐 url 기준으로 중복을 제거한 뒤, 누적 파일이 snapshot 을
    읽거나 쓴 때와 같을 때만(generation 조건) GCS {base_ymd}/ 에 올리고 작업 폴더의 summarized_posts_agg.json 에 같은 내용을 씁니다.
    이번 실행에서 처리한 게시물이 앞에 오므로, 같은 url 이면 이번 실행의 결과가 남습니다.

    그 사이 다른 실행이 누적 파일을 바꿨으면(충돌) 다시 읽어 합친 뒤 다시 올립니다. (모두 AGG_SAVE_MAX_ATTEMPTS 번까지)
    다시 읽은 파일이 깨졌거나 읽지 못하면 load_summarized_posts_agg 의 예외가 그대로 올라가고 GCS 파일은 덮지 않습니다.

    :param list summarized_posts: 지금까지 이번 실행에서 처리한 게시물 전체 (사용자 순서대로)
    :param AggSnapshot snapshot: 시작할 때 읽은 당일 누적, 또는 직전 저장이 돌려준 값
    :param str base_ymd: 누적 파일 일자 (yyyymmdd)
    :param str data_dir: 로컬 누적 파일을 쓸 폴더. None 이면 {프로젝트}/data
    :return: 저장한 누적 게시물 list 와 새 generation (AggSnapshot). 다음 저장에 그대로 넘긴다
    :raise gcs_upload_json.GcsGenerationConflict: 모든 시도가 충돌로 끝났을 때
    """
    for attempt in range(1, AGG_SAVE_MAX_ATTEMPTS + 1):
        logger.info(f"summarized_posts cnt => {len(summarized_posts)}")
        # snapshot 에는 앞선 저장에서 넣은 이번 처리분도 들어 있다. url 있는 글은 아래 중복 제거로 걸러지지만
        # url 없는 글은 걸러지지 않아 저장할 때마다 늘어나므로 여기서 뺀다.
        agg_posts = [post for post in snapshot.posts if 'url' in post or post not in summarized_posts]
        summarized_posts_agg = summarized_posts + agg_posts
        logger.info(f"summarized_posts (agg) cnt => {len(summarized_posts_agg)}")

        # 중복 제거 함수 호출
        summarized_posts_agg = remove_duplicate_posts(summarized_posts_agg)
        logger.info(f"summarized_posts (agg-non-dup) cnt => {len(summarized_posts_agg)}")

        content = serialize_posts(summarized_posts_agg)
        try:
            new_generation = gcs_upload_json.upload_bytes_if_generation_match(content, AGG_FILE_NAME, snapshot.generation,
                                                                              date_str=base_ymd)
        except gcs_upload_json.GcsGenerationConflict as e:
            if attempt == AGG_SAVE_MAX_ATTEMPTS:
                logger.error(f"[누적 파일 충돌] {base_ymd}/{AGG_FILE_NAME} 저장이 {attempt}번 모두 다른 실행의 쓰기와 충돌해 "
                             f"중단합니다. => {e}")
                raise
            logger.warning(f"[누적 파일 충돌] {base_ymd}/{AGG_FILE_NAME} 을 다른 실행이 먼저 바꿨습니다. "
                           f"다시 읽어 합칩니다 (시도 {attempt}/{AGG_SAVE_MAX_ATTEMPTS}) => {e}")
            snapshot = load_summarized_posts_agg(base_ymd)
            continue

        with open(os.path.join(_resolve_data_dir(data_dir), AGG_FILE_NAME), 'wb') as f:
            f.write(content)

        return AggSnapshot(summarized_posts_agg, new_generation)

# --- 3. 메인 로직 ---
def main(base_ymd: str, gcs_mode: bool = True, tweet_usernames: list = None, client=None, data_dir: str = None):
    """
    번역&요약 스크립트 메인 실행 함수

    gcs_mode=True 이면 요약을 이어서 할 수 있게 다음과 같이 처리합니다.
      1. 요약을 시작하기 전에 당일(base_ymd)·전일(base_ymd - 1) 누적 파일(summarized_posts_agg.json)을 GCS 에서 메모리로 읽어,
         이미 요약한 게시물(같은 url, 같은 원문)은 Gemini API 를 다시 호출하지 않고 재사용한다. (같은 url 이면 당일 것이 우선)
         파일이 없으면 빈 누적으로 본다. 당일 누적 파일은 파싱·형식 오류이거나 GCS 예외가 나면 요약을 시작하기 전에 중단하고,
         전일 누적 파일은 파싱·형식 오류이면 없는 것으로 보고 계속 진행한다. (GCS 예외이면 중단)
      2. 사용자 한 명의 처리가 끝날 때마다 당일 누적 파일을 GCS 에 저장해, 중간에 인스턴스가 종료돼도
         그때까지의 요약이 남게 한다. (처리한 게시물이 없는 사용자는 건너뜀)
         마지막으로 읽거나 쓴 뒤 다른 실행이 파일을 바꿨으면 다시 읽어 합쳐 올린다. (save_summarized_posts_agg)
      3. 모든 사용자를 처리한 뒤 첨부 사진을 읽고(아래), 글이 늘었으면 당일 누적 파일을 한 번 더 저장한다.
      4. summarized_posts.json 에서 전일 누적 파일에 url 이 있는 게시물에 [중복] 태그를 붙인다.
    gcs_mode=False 이면 GCS 에 접근하지 않고 summarized_posts.json 만 로컬에 씁니다.

    새로 만든 번역·제목·요약은 저장하기 전에 품질 검사를 하고 걸린 필드만 상위 모델로 다시 요청합니다. (QualityGate)
    일본어 원문 글은 첫 요청부터 상위 모델로 합니다.
    환경 변수 TWEET_QUALITY_GATE 로 끄거나(off) 관찰만(check) 할 수 있고, 이 함수가 불릴 때마다 읽습니다.
    일본어가 아닌 원문의 금액 자릿수 검사만 끄려면 환경 변수 TWEET_EN_AMOUNT_CHECK 를 off 로 합니다. (읽는 때는 같다)

    모든 사용자의 번역·요약을 저장한 뒤, 이번 실행에서 처리한 게시물의 첨부 사진을 여러 장씩 동시에 읽어 게시물의 image_texts 에
    넣습니다. (tweet_image_text.ImageTextReader) 이미 읽은 사진은 process_posts 가 이어받으므로 다시 읽지 않습니다.
    사진을 읽지 못하거나 이 단계에서 예외가 나도(설정 오류 제외) 배치는 계속하고, 읽지 못한 사진은 다음 실행이 다시 읽습니다.
    환경 변수 TWEET_IMAGE_TEXT 로 끌(off) 수 있고, 이 함수가 불릴 때마다 읽습니다.

    summarized_posts.json 은 이번 실행에서 처리한 게시물만 담는 메일용 산출물이라 gcs_mode 와 관계없이 작업 폴더(data_dir)에만
    쓰고 GCS 에는 올리지 않습니다. 이 함수가 GCS 에 쓰는 것은 당일 누적 파일뿐입니다.

    :param str base_ymd: post 수집 기준 일자 (yyyymmdd)
    :param bool gcs_mode: GCS 사용 여부
    :param list tweet_usernames: 변역&요약 할 tweet 유저이름 list (default: None)
    :param client: 선택적 Gemini 클라이언트 주입 객체. None 이면 실제 Gemini 호출 시점에 지연 초기화합니다.
                   설정 오류(GeminiConfigError) 등 예외 발생 시 저장·업로드 없이 sys.exit(1) 로 종료합니다.
    :param str data_dir: 수집 파일({user}_posts.json)을 읽고 결과 파일을 쓸 폴더. None 이면 {프로젝트}/data
    """
    logger.info("="*50)
    logger.info("Tweet 번역&요약 스크립트를 시작합니다.")

    summarized_posts = []
    summary_stats = Counter()

    if tweet_usernames is None:
        tweet_source_list = tweet_scrapper_post.TARGET_USERNAMES
    else:
        tweet_source_list = tweet_usernames

    # tweet_source_list = ['tweet_agg_one']

    try:
        quality_gate = build_quality_gate()
        image_reader = tweet_image_text.build_image_reader(read_image_text, IMAGE_TEXT_MODEL)

        data_dir = _resolve_data_dir(data_dir)
        base_ymd_prev = (dt.datetime.strptime(base_ymd, "%Y%m%d") - dt.timedelta(days=1)).strftime("%Y%m%d")

        agg_snapshot = AggSnapshot([], 0)       # 당일 누적 (시작할 때 읽은 것. 저장할 때마다 저장한 것으로 바뀐다)
        prev_agg_snapshot = AggSnapshot([], 0)  # 전일 누적

        if gcs_mode:
            # (base_ymd)/summarized_posts_agg.json 읽기
            # 파싱·형식 오류와 GCS 예외는 그대로 올려 중단한다. (깨졌거나 읽지 못한 파일을 빈 것으로 보고 덮어쓰면 안 됨)
            agg_snapshot = load_summarized_posts_agg(base_ymd)
            logger.info(f"summarized_posts (old-agg) cnt => {len(agg_snapshot.posts)} (generation {agg_snapshot.generation})")

            # (base_ymd - 1)/summarized_posts_agg.json 읽기
            # 전일 누적 파일은 덮어쓰지 않으므로, 파싱·형식 오류(ValueError 계열)이면 없는 것으로 보고 계속 진행한다.
            # (GCS 예외는 그대로 올라가 중단된다)
            try:
                prev_agg_snapshot = load_summarized_posts_agg(base_ymd_prev)
            except ValueError as e:
                logger.error(f"{base_ymd_prev}/summarized_posts_agg.json 을 읽지 못해(파싱·형식 오류) "
                             f"전일 누적이 없는 것으로 보고 계속 진행합니다. => {type(e).__name__}: {e}")
            else:
                logger.info(f"summarized_prev_posts_agg cnt => {len(prev_agg_snapshot.posts)} "
                            f"(generation {prev_agg_snapshot.generation})")

        # 이미 요약한 게시물 재사용 맵 (url -> 게시물, 같은 url 이면 당일 것이 우선. 본문이 실패 표지인 것은 정상 글보다 뒤)
        # 저장이 충돌해 당일 누적을 다시 읽어도 이 맵은 다시 만들지 않는다.
        reuse_posts = build_reuse_posts(agg_snapshot.posts, prev_agg_snapshot.posts)
        logger.info(f"reuse_posts cnt => {len(reuse_posts)}")

        process_options = {}
        if client is not None:
            process_options['client'] = client
        if quality_gate is not None:
            process_options['quality_gate'] = quality_gate

        agg_saved = False
        for tweet_user in tweet_source_list:
            input_filename = os.path.join(data_dir, f'{tweet_user}_posts.json')
            processed_cnt_before = len(summarized_posts)

            process_posts(input_filename, summarized_posts, reuse_posts, summary_stats, **process_options)

            # 사용자 한 명의 처리가 끝날 때마다 당일 누적 파일을 저장한다. (처리한 게시물이 없으면 건너뜀)
            if gcs_mode and len(summarized_posts) > processed_cnt_before:
                agg_snapshot = save_summarized_posts_agg(summarized_posts, agg_snapshot, base_ymd, data_dir=data_dir)
                agg_saved = True

        logger.info(f"Tweet 요약 집계 - 처리 게시물: {len(summarized_posts)}건")
        logger.info(f"Tweet 요약 집계 - Gemini 호출: {summary_stats['gemini_calls']}회")
        logger.info(f"Tweet 요약 집계 - 재사용 게시물: {summary_stats['reused_posts']}건")
        logger.info(f"Tweet 요약 집계 - 일부 필드만 재사용: {summary_stats['partially_reused_posts']}건")
        logger.info(f"Tweet 요약 집계 - 한국어 원문(번역 생략): {summary_stats['korean_posts']}건")
        if summary_stats['kept_stored_posts'] > 0:
            logger.info(f"Tweet 요약 집계 - 저장된 글 유지: {summary_stats['kept_stored_posts']}건")
        if quality_gate is not None:
            quality_gate.log_summary()

        # 첨부 사진 읽기. 늦거나 실패해도 번역·요약은 이미 GCS 에 있다.
        if image_reader is not None:
            image_post_cnt = 0      # image_texts 가 늘어난 게시물 수
            try:
                image_post_cnt = image_reader.fill_posts(summarized_posts, client)
            except gemini_config.GeminiConfigError:
                raise
            except Exception as e:
                logger.error(f"[사진 읽기] 오류가 나 사진의 글을 저장하지 않고 계속 진행합니다. => {type(e).__name__}: {e}", exc_info=True)
            finally:
                image_reader.log_summary()

            # 아래의 [중복] 태그보다 먼저 저장해야 태그가 누적 파일에 들어가지 않는다.
            if gcs_mode and image_post_cnt > 0:
                agg_snapshot = save_summarized_posts_agg(summarized_posts, agg_snapshot, base_ymd, data_dir=data_dir)
                agg_saved = True

        output_filename = os.path.join(data_dir, 'summarized_posts.json')

        # 메일용 산출물이라 작업 폴더에만 쓰고 GCS 에는 올리지 않는다. (GCS 의 글은 당일 누적 파일에 있다)
        with open(output_filename, 'w', encoding='utf-8') as f:
            json.dump(summarized_posts, f, ensure_ascii=False, indent=4)

        logger.info(f"✅ 신규 Tweet 처리가 완료되었습니다. 결과가 '{output_filename}' 파일에 저장되었습니다.")
        
        # 임시 테스트 코드
        # with open(output_filename, 'r', encoding='utf-8') as f:
        #     summarized_posts = json.load(f)
        

        if gcs_mode:
            # 당일 누적 파일은 사용자마다, 그리고 사진을 읽은 뒤에 이미 저장했다 (save_summarized_posts_agg)
            output_filename = os.path.join(data_dir, AGG_FILE_NAME)
            if agg_saved:
                logger.info(f"✅ 통합 처리가 완료되었습니다. 결과가 '{output_filename}' 파일에 저장되었습니다.")
            else:
                logger.info("이번 실행에서 처리한 게시물이 없어 누적 파일을 저장하지 않았습니다.")
            logger.info("="*50)

            # 전일자 누적 파일(시작할 때 읽어 둔 것)의 url 로 [중복] 태그를 붙인다.
            # 태그는 누적 파일 저장이 모두 끝난 뒤에 붙여야 누적 파일에 들어가지 않는다.
            if prev_agg_snapshot.generation == 0:
                logger.warning(f"{base_ymd_prev}/summarized_posts_agg.json 이 없어 전일자 중복 체크를 건너뜁니다.")

            summarized_union_posts_agg = prev_agg_snapshot.posts  # 우선 prev_post_agg 파일만 적용 (당일 누적은 쓰지 않음)
            
            union_urls = {post.get('url') for post in summarized_union_posts_agg if post.get('url')}
            logger.info(f"union_urls cnt => {len(union_urls)}")
                
            # 합체한 agg.json의 url과 비교하여 summarized_posts의 중복 url에 태그 처리
            dup_url_cnt = 0
            for post in summarized_posts:
                if post.get('url') in union_urls:
                    dup_url_cnt += 1
                    if post.get('title'):
                        post['title'] = f"[중복] {post['title']}"                        
                    elif post.get('translated_text'):
                        post['translated_text'] = f"[중복] {post['translated_text']}"
                        
            logger.info(f"summarized_posts dup_url_cnt => {dup_url_cnt}")
            
            # 중복 url에 태그 처리된 summarized_posts 를 작업 폴더에 저장 (메일 발송이 이 파일을 읽는다)
            output_filename = os.path.join(data_dir, 'summarized_posts.json')

            with open(output_filename, 'w', encoding='utf-8') as f:
                json.dump(summarized_posts, f, ensure_ascii=False, indent=4)

            logger.info(f"✅ 중복 처리가 완료되었습니다. 결과가 '{output_filename}' 파일에 저장되었습니다.")
            logger.info("="*50)
            
        
    except Exception:
        msg = traceback.format_exc()
        logger.error(msg)
        sys.exit(1)

if __name__ == "__main__":
    import argparse
    
    parser = argparse.ArgumentParser()
    
    # base_ymd 인자 추가
    parser.add_argument(
        "base_ymd",
        type=str,
        default=dt.datetime.now(dt.timezone.utc).strftime("%Y%m%d"),  # 기본값은 현재 날짜 (UTC 기준)
        help="post 수집 기준 일자 (yyyymmdd), 미입력 시 현재 날짜(UTC)가 기본값",
        nargs='?'
    )
    
    args = parser.parse_args()
    
    # base_ymd 유효성 검증
    try:
        dt.datetime.strptime(args.base_ymd, "%Y%m%d")
    except ValueError:
        parser.error(f"잘못된 날짜 형식입니다: {args.base_ymd}. yyyymmdd 형식으로 입력해주세요.")
    
    main(base_ymd=args.base_ymd, gcs_mode=True)
