import os
import re
import sys
import site
import logging
import traceback
import json
import tempfile
import threading
import datetime as dt
from collections import Counter

import pytz
from google import genai
from google.genai import errors, types

src_path = os.path.dirname(__file__)
pjt_home_path = os.path.join(src_path, os.pardir, os.pardir)
pjt_home_path = os.path.abspath(pjt_home_path)

site.addsitedir(pjt_home_path)
from src.services import gcs_download_json
from src.services import gcs_upload_json
from src.services import gemini_config

# 로깅 설정
logger = logging.getLogger(__file__)
formatter = logging.Formatter('%(asctime)s [%(levelname)s] %(filename)s %(lineno)d: %(message)s', datefmt='%Y-%m-%d %H:%M:%S')
logger.setLevel(logging.INFO)
stream_log = logging.StreamHandler(sys.stdout)
stream_log.setFormatter(formatter)
logger.addHandler(stream_log)

kst_timezone = pytz.timezone('Asia/Seoul')

# Gemini API 클라이언트 (지연 초기화). import 시점에는 config.json 을 읽지 않고 클라이언트를 만들지 않는다.
# 테스트에서 news_summarizer.client 를 직접 교체(monkeypatch / patch.object)하면 get_gemini_client() 가 그 대역을 반환한다.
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

# Gemini API 응답 대기/재시도 설정
# 구 SDK 는 기본으로 응답을 최대 600초 기다리고 503 을 600초 한도 안에서 재시도했지만,
# google-genai SDK 는 기본으로 응답 대기 시간 제한이 없고(무한 대기) 재시도도 하지 않으므로 직접 정한다.
#   - 응답 대기 시간은 시도마다 따로 적용된다.
#   - SDK 는 상태 코드와 상관없이 응답 대기 시간 초과(TimeoutException)와 연결 실패(ConnectError)도 같은 횟수
#     안에서 재시도한다. 응답을 주고받는 중 연결이 끊긴 경우(ReadError, RemoteProtocolError 등)는 재시도하지 않는다.
#   - 재시도 전 대기: 1초부터 1.3배씩 (최대 10초) + 0~1초 무작위 -> 3번 기다려도 최대 약 7초
#   - 기사 한 건의 최악 소요 시간: 120초 x 4회 + 약 7초 = 약 487초 (구 SDK 의 한도 600초 이내)
GEMINI_TIMEOUT_MS = 120_000   # 시도 한 번의 응답 대기 시간(밀리초). 0 이나 None 이면 시간 제한 없이 기다린다
GEMINI_MAX_ATTEMPTS = 4       # 최초 호출을 포함한 최대 시도 횟수

GEMINI_REQUEST_CONFIG = types.GenerateContentConfig(
    http_options=types.HttpOptions(
        timeout=GEMINI_TIMEOUT_MS,
        retry_options=types.HttpRetryOptions(
            attempts=GEMINI_MAX_ATTEMPTS,
            initial_delay=1.0,
            exp_base=1.3,
            max_delay=10.0,
            jitter=1.0,
            http_status_codes=[503],  # 상태 코드는 503(서버 과부하)만 재시도 (구 SDK 와 같은 대상)
        ),
    ),
    # 응답이 CONTINUATION 으로 끝나도 SDK 가 후속 요청을 보내지 않게 한다.
    # (후속 요청마다 위 대기/재시도가 새로 적용되어 최악 소요 시간을 넘길 수 있으므로)
    automatic_continuation=False,
    # 기사마다 프롬프트가 달라 프리픽스 캐시 쓰기가 불필요하므로 요청 단위 캐시 쓰기를 끈다.
    cache_control=types.RequestCacheControl(mode=types.RequestCacheControlMode.OFF),
)

# 요약 실패 문구에 넣는 Gemini API 오류 설명의 최대 길이(글자 수). 이 문구는 요약 JSON 과 메일 본문에 들어간다.
# Gemini 오류 메시지는 보통 한두 문장(100자 안팎)이고 여러 줄짜리 할당량 초과(429) 메시지도 400자 남짓이라 자르지 않고,
# 프록시/로드밸런서가 돌려주는 HTML 오류 페이지(수 KB) 같은 긴 본문만 잘라 낸다.
API_ERROR_DESCRIPTION_MAX_LENGTH = 500

# 요약 완료 로그에 넣는 뉴스 타이틀의 최대 길이(글자 수). 이보다 길면 앞부분만 남기고 "..." 를 붙인다.
LOG_TITLE_MAX_LENGTH = 30

# summarize_news() 가 실패 시 돌려주는 문구의 접두어. 요약이 성공했는지 판별할 때 쓰므로 summarize_news() 의 실패 문구와 같아야 한다.
SUMMARY_FAILURE_PREFIX = "요약 실패:"

# 요약 대상 섹션({섹션}_articles.json). run_news_batch() 가 수집하는 10개 섹션이고 순서도 수집 순서와 같다.
# 순서는 섹션끼리 URL 이 겹칠 때 어느 항목을 남길지(먼저 나온 것)만 정한다. 결과 파일은 정렬해서 저장한다.
NEWS_SOURCE_LIST = [
    'zdnet_semiconductor', 'zdnet_automotive', 'zdnet_battery', 'zdnet_computing',
    'thelec_semiconductor', 'thelec_battery', 'thelec_defense_energy',
    'etnews_electronics', 'etnews_software', 'etnews_it',
]

# 크롤러(news_crawler_*.py)의 fetch_article_content() 가 본문을 받지 못했을 때 본문 대신 돌려주는 문구.
# 크롤러의 반환값과 같아야 한다. 접두어 뒤에는 예외 메시지가 붙는다.
CONTENT_FAILURE_TEXTS = (
    "타임아웃으로 기사 내용을 찾을 수 없습니다.",
    "요청 오류로 기사 내용을 찾을 수 없습니다.",
    "기사 내용을 찾을 수 없습니다.",
    "Content not found.",
    "Content not found. (request fail!!)",
)
CONTENT_FAILURE_PREFIXES = ("네트워크 오류:", "파싱 오류:")

# 재사용할 수 있는 요약의 시작 형식(불렛 기호 + 공백 + 글자). 본문 없이 요청했을 때 Gemini 가 돌려주는
# 거절 문구나 "가상의 요약" 은 대부분 이 형식으로 시작하지 않으므로 다음 날까지 재사용되지 않는다.
REUSABLE_SUMMARY_PATTERN = re.compile(r'[-*•]\s+\S')

# 원문이 없어 요약할 수 없다는 안내 문구. 불렛으로 시작하는 것도 있어 요약 어디에든 있으면 재사용하지 않는다.
# 정상 요약이 걸려도 그 기사를 다시 요약할 뿐(Gemini 호출만 늚)이므로 넓게 잡는다.
REFUSAL_SUMMARY_PATTERN = re.compile(
    r'(?:내용|본문|원문|기사)\S{0,10}\s?(?:입력|제공)되지 않'
    r'|Content not found'
    r'|요약[을이]?\s?(?:진행|작성|제공|수행)?\s?할 수 없'
    r'|(?:내용|본문|원문)\S{0,5}\s?누락'
    r'|(?:(?:입력|제공|첨부|공유)해|올려)\s?주시면')

def _shorten_title_for_log(title) -> str:
    """
    로그에 쓸 뉴스 타이틀을 LOG_TITLE_MAX_LENGTH 글자로 줄입니다. 더 길면 앞부분 뒤에 "..." 를 붙입니다.
    JSON 의 title 이 null(None) 이어도 로그 때문에 예외가 나지 않도록 문자열로 바꿔서 처리합니다.
    """
    title_text = str(title)
    if len(title_text) > LOG_TITLE_MAX_LENGTH:
        return title_text[:LOG_TITLE_MAX_LENGTH] + "..."
    return title_text

def _describe_empty_response(response) -> str:
    """텍스트가 없는 응답의 원인(프롬프트 차단 사유, 첫 번째 후보의 종료 사유)을 로그용 문자열로 만듭니다."""
    prompt_feedback = getattr(response, "prompt_feedback", None)
    candidates = getattr(response, "candidates", None) or []
    block_reason = getattr(prompt_feedback, "block_reason", None)
    finish_reason = getattr(candidates[0], "finish_reason", None) if candidates else None
    return f"block_reason={block_reason}, finish_reason={finish_reason}"

def _describe_error(exc) -> str:
    """
    요약 실패 문구와 오류 로그에 쓸 오류 설명을 만듭니다.

    str(errors.APIError) 에는 응답 본문 전체가 들어가므로, Gemini API 오류는 구 SDK 와 같은
    "<코드> <설명>" 한 줄(예: "503 The model is overloaded.")로 만듭니다.
      - 설명은 message, message 가 비어 있으면 status(예: 본문 없는 504 의 "Gateway Timeout"), 둘 다 없으면 코드만 씁니다.
      - 연속된 공백·줄바꿈은 공백 하나로 줄이고, API_ERROR_DESCRIPTION_MAX_LENGTH 보다 길면 잘라서 끝에 "..." 를 붙입니다.
        (본문이 HTML 이면 SDK 가 본문 전체를 message 로 넣는다)
    그 밖의 오류는 str(exc) 를 그대로 씁니다.
    """
    if not isinstance(exc, errors.APIError):
        return str(exc)

    description = ""
    for text in (exc.message, exc.status):
        description = " ".join(str(text or "").split())
        if description:
            break

    if len(description) > API_ERROR_DESCRIPTION_MAX_LENGTH:
        description = description[:API_ERROR_DESCRIPTION_MAX_LENGTH].rstrip() + "..."

    return f"{exc.code} {description}" if description else f"{exc.code}"

def summarize_news(news_item, num_sentences=3, client=None):
    """
    단일 뉴스 아이템(딕셔너리)을 입력받아 지정된 문장 수로 요약합니다.

    :param dict news_item: 뉴스 아이템 딕셔너리
    :param int num_sentences: 요약 문장 수 (기본 3)
    :param client: 선택적 Gemini 클라이언트 주입 객체. None 이면 get_gemini_client() 로 지연 초기화합니다.
    :raises gemini_config.GeminiConfigError: client 가 None 이고 config.json 또는 API 키가 유효하지 않을 때 전파됩니다.
    """
    title = news_item.get('title', '제목 없음')
    content = news_item.get('content', '내용 없음')

    prompt = f"""
    다음 뉴스 기사를 {num_sentences}문장으로 간결하고 불렛 목록으로 요약해 주세요.
    불렛 목록은 줄바꿈 한번만 넣어서 작성해 주세요.
    핵심 내용을 중심으로 작성해 주세요.

    뉴스 제목: {title}
    뉴스 내용: {content}
    """

    # 설정 오류(GeminiConfigError)는 기사별 "요약 실패" 문자열로 삼키지 않고 그대로 올려
    # 깨진 요약 JSON 이 GCS 에 업로드되지 않게 한다.
    active_client = client if client is not None else get_gemini_client()

    try:
        response = active_client.models.generate_content(
            model=GEMINI_MODEL,
            contents=prompt,
            config=GEMINI_REQUEST_CONFIG,
        )
        # 응답에서 요약 텍스트 추출. 첫 번째 후보의 텍스트 파트를 이어 붙인 값입니다.
        text = response.text
        if text is None:
            # 안전 필터 차단 등으로 응답에 텍스트가 없음 (구 SDK 는 이때 response.text 에서 ValueError 를 냈다)
            raise ValueError(f"Gemini API 응답에 텍스트가 없습니다 ({_describe_empty_response(response)})")
        summary = text.strip()
        return summary
    except Exception as e:
        error_text = _describe_error(e)
        logger.error(f"뉴스 ID {news_item.get('id', 'N/A')} 요약 중 오류 발생: {error_text}")
        return f"요약 실패: {error_text}"

def has_usable_content(content) -> bool:
    """
    기사 본문을 요약할 수 있으면 True 를 돌려줍니다.
    문자열이 아니거나, 비어 있거나, 크롤러의 수집 실패 문구이면 False 입니다.
    CONTENT_FAILURE_TEXTS 는 전체가 같을 때만 실패로 봅니다(본문 중간에 같은 문장이 있는 기사는 정상).
    """
    if not isinstance(content, str):
        return False
    text = content.strip()
    if not text or text in CONTENT_FAILURE_TEXTS:
        return False
    return not text.startswith(CONTENT_FAILURE_PREFIXES)

def is_reusable_summary(summary) -> bool:
    """
    저장된 요약을 다시 써도 되면 True 를 돌려줍니다.
    실패 문구이거나, 불렛으로 시작하지 않거나, 원문이 없다는 안내 문구(REFUSAL_SUMMARY_PATTERN)가 들어 있거나,
    UTF-8 로 저장할 수 없으면(짝 없는 서로게이트) False 입니다.
    """
    if not isinstance(summary, str):
        return False
    text = summary.strip()
    if not text or text.startswith(SUMMARY_FAILURE_PREFIX):
        return False
    if REFUSAL_SUMMARY_PATTERN.search(text):
        return False
    try:
        # json.load 는 "\ud83d" 같은 짝 없는 서로게이트를 읽지만, 그대로 쓰면 결과 파일 저장이 실패해 배치가 멈춘다.
        text.encode('utf-8')
    except UnicodeEncodeError:
        return False
    return REUSABLE_SUMMARY_PATTERN.match(text) is not None

def build_reuse_summaries(*entry_lists) -> dict:
    """
    요약 항목 목록 여러 개에서 재사용할 요약을 골라 {url: summary} 로 만듭니다.
    앞 목록이 우선이고, 한 목록 안에서는 앞 항목이 우선입니다. 재사용할 수 없는 요약은 건너뛰므로
    앞 목록의 요약이 실패 문구이면 뒤 목록의 정상 요약이 들어갑니다. 요약은 원본 글자 그대로 넣습니다.
    """
    reuse_summaries = {}
    for entries in entry_lists:
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            url = entry.get('url')
            if not isinstance(url, str) or not url or url in reuse_summaries:
                continue
            summary = entry.get('summary')
            if is_reusable_summary(summary):
                reuse_summaries[url] = summary
    return reuse_summaries

def load_summarized_news(date_str: str) -> list:
    """
    GCS news_data/{date_str}/summarized_news.json 을 읽어 요약 항목 목록을 돌려줍니다.
    파일이 없거나 읽지 못하면 로그를 남기고 빈 목록을 돌려줍니다. 예외를 올리지 않습니다.
    (재사용 원본이 없으면 Gemini 호출이 늘 뿐이지만, 여기서 멈추면 그날 뉴스 요약이 통째로 빠진다)

    :param str date_str: 읽을 일자 (yyyymmdd)
    """
    file_name = 'summarized_news.json'
    try:
        # 로컬 결과 파일(data/summarized_news.json)에 다른 날의 내용이 남지 않도록 임시 폴더에 받는다.
        with tempfile.TemporaryDirectory() as temp_dir:
            ret = gcs_download_json.download_gcs_to_local(file_name=file_name,
                                                          date_str=date_str,
                                                          local_file_path=temp_dir,
                                                          missing_ok=True)
            if ret == 1:
                logger.info(f"재사용 원본 {date_str}/{file_name} 이 없습니다.")
                return []
            if ret != 0:
                logger.warning(f"재사용 원본 {date_str}/{file_name} 을 내려받지 못해 재사용하지 않습니다. "
                               f"(download_gcs_to_local ret => {ret})")
                return []
            with open(os.path.join(temp_dir, file_name), 'r', encoding='utf-8') as f:
                entries = json.load(f)
    except Exception as e:
        logger.warning(f"재사용 원본 {date_str}/{file_name} 을 읽지 못해 재사용하지 않습니다. ({type(e).__name__}: {e})")
        return []

    if not isinstance(entries, list):
        logger.warning(f"재사용 원본 {date_str}/{file_name} 의 최상위 값이 목록이 아니라 재사용하지 않습니다. "
                       f"({type(entries).__name__})")
        return []
    return entries

def load_reuse_summaries(base_ymd: str) -> dict:
    """
    당일과 전일의 summarized_news.json 에서 재사용할 요약을 골라 {url: summary} 로 돌려줍니다.
    같은 URL 이 양쪽에 있으면 당일 요약이 우선입니다. 읽지 못한 일자는 비어 있는 것으로 봅니다.

    :param str base_ymd: 뉴스 기준 일자 (yyyymmdd)
    """
    base_ymd_prev = (dt.datetime.strptime(base_ymd, "%Y%m%d") - dt.timedelta(days=1)).strftime("%Y%m%d")
    today_entries = load_summarized_news(base_ymd)
    prev_entries = load_summarized_news(base_ymd_prev)
    reuse_summaries = build_reuse_summaries(today_entries, prev_entries)
    logger.info(f"재사용 원본 - 당일({base_ymd}): {len(today_entries)}건, 전일({base_ymd_prev}): {len(prev_entries)}건, "
                f"재사용할 수 있는 요약: {len(reuse_summaries)}건")
    return reuse_summaries

def summarize_articles(news_items, reuse_summaries=None, client=None):
    """
    기사 목록을 순서대로 처리해 요약 결과 목록(정렬 전)과 집계를 돌려줍니다. 파일과 GCS 는 다루지 않습니다.

    기사마다 아래 순서로 판단하고 처음 맞는 규칙 하나만 적용합니다. (괄호 안은 집계 키)
      1. 이번 결과에 이미 넣은 URL 이면 건너뜁니다 (duplicates)
      2. reuse_summaries 에 있는 URL 이면 그 요약을 씁니다. 본문이 비어 있어도 씁니다 (reused)
      3. 본문이 없으면 결과에 넣지 않고 건너뜁니다. 같은 URL 이 뒤에 본문과 함께 나오면 그 항목을 요약합니다 (no_content)
      4. 그 밖에는 summarize_news() 로 요약합니다. 실패 문구도 결과에 넣습니다 (summarized 또는 failed)
    URL 이 없는 기사에는 1, 2 를 적용하지 않습니다.

    :param list news_items: 뉴스 아이템 딕셔너리 목록
    :param dict reuse_summaries: 재사용할 요약 {url: summary}
    :param client: 선택적 Gemini 클라이언트 주입 객체. None 이면 요약 시점에 지연 초기화합니다.
    :return: (결과 항목 목록, 집계 Counter). 집계의 read 는 처리한 기사 수로, 나머지 키의 합과 같습니다.
    """
    if reuse_summaries is None:
        reuse_summaries = {}
    results = []
    counts = Counter()
    added_urls = set()

    for news_item in news_items:
        counts['read'] += 1
        news_title = news_item.get('title', 'N/A')
        news_url = news_item.get('url', 'N/A')
        # url 키가 없을 때의 표시값 'N/A' 를 실제 URL 로 다루지 않도록 원래 값으로 판단한다.
        has_url = isinstance(news_item.get('url'), str) and news_item['url'] != ''
        log_label = f"{_shorten_title_for_log(news_title)} ({news_url})"
        logger.debug(f"--- 뉴스 타이틀: {news_title} ---")

        if has_url and news_url in added_urls:
            counts['duplicates'] += 1
            logger.debug(f"{log_label} 이미 처리한 URL 이라 건너뜁니다.")
            continue

        if has_url and news_url in reuse_summaries:
            summary = reuse_summaries[news_url]
            counts['reused'] += 1
            logger.info(f"{log_label} 기존 요약을 재사용합니다.")
        elif not has_usable_content(news_item.get('content')):
            counts['no_content'] += 1
            logger.warning(f"{log_label} 본문이 없어 요약을 건너뜁니다.")
            continue
        else:
            if client is not None:
                summary = summarize_news(news_item, num_sentences=3, client=client)
            else:
                summary = summarize_news(news_item, num_sentences=3)
            logger.debug(f"요약:\n{summary}\n")
            # 요약에 실패하면 summarize_news() 안에서 이미 오류 로그를 남기므로 성공했을 때만 요약 완료 로그를 남긴다.
            if str(summary).startswith(SUMMARY_FAILURE_PREFIX):
                counts['failed'] += 1
            else:
                counts['summarized'] += 1
                logger.info(f"{log_label} 요약 되었습니다.")

        if has_url:
            added_urls.add(news_url)
        results.append({
            "title": news_title,
            "date": news_item.get('published_date', 'N/A'),
            "url":  news_url,
            "summary": summary
        })

    return results, counts

def main(base_ymd: str, client=None):
    """
    수집된 뉴스 기사 JSON 파일들을 요약해 로컬 저장 및 GCS 업로드를 수행합니다.
    GCS 의 당일·전일 summarized_news.json 에 같은 URL 의 요약이 있으면 Gemini 를 부르지 않고 그 요약을 다시 씁니다.

    :param str base_ymd: 뉴스 기준 일자 (yyyymmdd)
    :param client: 선택적 Gemini 클라이언트 주입 객체. None 이면 기사 요약 시점에 지연 초기화합니다.
                   config.json 설정 오류(GeminiConfigError) 등 예외 발생 시 저장·업로드 없이 sys.exit(1) 로 종료합니다.
    """
    
    try:
        reuse_summaries = load_reuse_summaries(base_ymd)

        news_items = []
        for news_source in NEWS_SOURCE_LIST:
            json_file_path = f'{pjt_home_path}/data/{news_source}_articles.json' # 뉴스 데이터 JSON 파일 경로
            
            with open(json_file_path, 'r', encoding='utf-8') as f:
                news_data_list = json.load(f)

            logger.info(f"뉴스사이트: {news_source} ({len(news_data_list)}건)")
            news_items.extend(news_data_list)

        summarized_results, counts = summarize_articles(news_items, reuse_summaries, client)

        # 요약 결과를 'date'를 1차 기준으로, 'url'을 2차 기준으로 정렬
        sorted_results = sorted(summarized_results, key=lambda x: (x['date'], x['url']), reverse=True)
        
        # 요약된 결과를 새로운 JSON 파일로 저장
        output_json_path = f'{pjt_home_path}/data/summarized_news.json'
        with open(output_json_path, 'w', encoding='utf-8') as f:
            json.dump(sorted_results, f, ensure_ascii=False, indent=2)
        logger.info(f"\n모든 요약이 완료되었습니다. 결과는 '{output_json_path}'에 저장되었습니다.")
        
        # json 파일 GCS 에 업로드
        gcs_upload_json.upload_local_file_to_gcs(local_file_path=output_json_path,
                                                date_str=base_ymd)

        logger.info(f"뉴스 요약 집계 - 읽은 기사: {counts['read']}건, 중복 URL 제외: {counts['duplicates']}건, "
                    f"기존 요약 재사용: {counts['reused']}건, 새로 요약: {counts['summarized']}건, "
                    f"요약 실패: {counts['failed']}건, 본문 없어 건너뜀: {counts['no_content']}건, "
                    f"Gemini 호출: {counts['summarized'] + counts['failed']}회")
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
        default=dt.datetime.now(kst_timezone).strftime("%Y%m%d"), # 기본값은 현재 날짜
        help="뉴스 기준 일자 (yyyymmdd), 미입력 시 현재 날짜가 기본값",
        nargs='?'
    )
    
    args = parser.parse_args()
    
    # base_ymd 유효성 검증
    try:
        dt.datetime.strptime(args.base_ymd, "%Y%m%d")
    except ValueError:
        parser.error(f"잘못된 날짜 형식입니다: {args.base_ymd}. yyyymmdd 형식으로 입력해주세요.")
    
    main(base_ymd=args.base_ymd)