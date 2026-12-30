import inspect
import itertools
import os
import site
import subprocess
import sys
import json
import random
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import httpx2
import pytest
from google.api_core.exceptions import Forbidden, NotFound, PreconditionFailed, ServiceUnavailable
from google.genai import errors, types

# Add project root to the Python path
src_path = os.path.dirname(__file__)
pjt_home_path = os.path.join(src_path, os.pardir)
pjt_home_path = os.path.abspath(pjt_home_path)
site.addsitedir(pjt_home_path)

from src.services import tweet_amount_check_en
from src.services import tweet_image_text
from src.services import tweet_quality_check
from src.services import tweet_summarizer
from src.services import tweet_summary_backfill
from src.services import tweet_term_fix
from src.services.gemini_config import GeminiConfigError

BASE_YMD = "20250628"
PREV_YMD = "20250627"
URL_A = "https://x.com/user1/status/1"
URL_B = "https://x.com/user1/status/2"


@pytest.fixture
def summarizer_env(tmp_path, mocker):
    """
    tweet_summarizer.main 이 임시 디렉토리에서만 파일을 읽고 쓰도록 하고,
    Gemini / GCS 호출을 모두 목(mock) 처리한다.
    """
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    mocker.patch.object(tweet_summarizer, 'pjt_home_path', str(tmp_path))
    mocker.patch.object(tweet_summarizer.gcs_upload_json, 'upload_local_file_to_gcs', return_value=0)
    mocker.patch.object(tweet_summarizer.gcs_upload_json, 'upload_bytes_if_generation_match', return_value=1)

    def fake_process_posts(input_filename, summarized_posts, reuse_posts=None, stats=None):
        summarized_posts.append({"url": URL_A, "id": "1", "created_at": "2025-06-28T01:00:00.000Z",
                                 "text": "long post", "title": "제목 A", "summary": "* 요약"})
        summarized_posts.append({"url": URL_B, "id": "2", "created_at": "2025-06-28T02:00:00.000Z",
                                 "text": "short post", "translated_text": "번역 B"})

    mocker.patch.object(tweet_summarizer, 'process_posts', side_effect=fake_process_posts)
    return data_dir


def _load_summarized_posts(data_dir):
    with open(data_dir / "summarized_posts.json", 'r', encoding='utf-8') as f:
        return {post['url']: post for post in json.load(f)}


def test_no_dup_tag_when_prev_agg_missing(summarizer_env, mocker):
    """전일자 agg 파일이 GCS 에 없으면 어떤 게시물에도 [중복] 태그가 붙지 않아야 한다."""
    mocker.patch.object(tweet_summarizer.gcs_download_json, 'download_bytes_with_generation', return_value=(None, 0))

    tweet_summarizer.main(BASE_YMD, gcs_mode=True, tweet_usernames=['user1'])

    posts = _load_summarized_posts(summarizer_env)
    assert posts[URL_A]['title'] == "제목 A"
    assert posts[URL_B]['translated_text'] == "번역 B"


def test_dup_tag_only_for_posts_in_prev_agg(summarizer_env, mocker):
    """전일자 agg 파일에 있는 url 의 게시물에만 [중복] 태그가 붙어야 한다."""
    def fake_download(file_name, date_str=None, **kwargs):
        if date_str == PREV_YMD:
            return json.dumps([{"url": URL_A, "title": "어제 수집된 A"}], ensure_ascii=False).encode('utf-8'), 1
        return None, 0  # 당일자 agg 는 아직 없음

    mocker.patch.object(tweet_summarizer.gcs_download_json, 'download_bytes_with_generation', side_effect=fake_download)

    tweet_summarizer.main(BASE_YMD, gcs_mode=True, tweet_usernames=['user1'])

    posts = _load_summarized_posts(summarizer_env)
    assert posts[URL_A]['title'] == "[중복] 제목 A"
    assert posts[URL_B]['translated_text'] == "번역 B"


# --- call_gemini_api: 시간 한도 / 재시도 테스트 ---

class FakeTime:
    """tweet_summarizer 가 쓰는 time 모듈 대역. sleep 하면 실제로 기다리지 않고 시계만 앞으로 간다."""

    def __init__(self):
        self.now = 1000.0
        self.sleeps = []

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds


def _api_error(code, status, message, details=None):
    """Gemini API 오류 응답 본문(JSON)으로 google-genai 가 올리는 실제 예외(4xx: ClientError, 5xx: ServerError)를 만든다."""
    body = {"error": {"code": code, "message": message, "status": status}}
    if details is not None:
        body["error"]["details"] = details
    error_cls = errors.ClientError if code < 500 else errors.ServerError
    return error_cls(code, body)


def _quota_error(retry_delay_seconds=None):
    """Gemini API 가 돌려주는 429(RESOURCE_EXHAUSTED) 예외를 만든다. 대기 시간을 주면 RetryInfo 를 본문에 넣는다."""
    details = [
        {"@type": "type.googleapis.com/google.rpc.QuotaFailure",
         "violations": [{"quotaMetric": "generativelanguage.googleapis.com/generate_content_free_tier_requests",
                         "quotaId": "GenerateRequestsPerMinutePerProjectPerModel-FreeTier"}]},
        {"@type": "type.googleapis.com/google.rpc.Help",
         "links": [{"description": "Learn more about Gemini API quotas",
                    "url": "https://ai.google.dev/gemini-api/docs/rate-limits"}]},
    ]
    if retry_delay_seconds is not None:
        details.append({"@type": "type.googleapis.com/google.rpc.RetryInfo",
                        "retryDelay": f"{retry_delay_seconds}s"})
    return _api_error(429, "RESOURCE_EXHAUSTED", "You exceeded your current quota", details)


def _overloaded_error():
    """503(UNAVAILABLE): 서버 과부하"""
    return _api_error(503, "UNAVAILABLE", "The model is overloaded. Please try again later.")


def _ok_response(text):
    return types.GenerateContentResponse(candidates=[types.Candidate(
        content=types.Content(role="model", parts=[types.Part(text=text)]),
        finish_reason=types.FinishReason.STOP)])


@pytest.fixture(autouse=True)
def _reset_keyed_cooldowns(mocker):
    """cooldown_key 별 쿨다운을 비우고 시작해, 테스트가 끝나면 되돌린다 (모듈 전역이라 다음 테스트로 새지 않게)."""
    mocker.patch.dict(tweet_summarizer._gemini_blocked_until_by_key, clear=True)


@pytest.fixture
def gemini(mocker):
    """Gemini 클라이언트와 time 을 대역으로 바꾸고, API 차단 상태를 초기화한다."""
    fake_time = FakeTime()
    mocker.patch.object(tweet_summarizer, 'time', fake_time)
    mocker.patch.object(tweet_summarizer, '_gemini_blocked_until', 0.0)
    mock_client = mocker.patch.object(tweet_summarizer, 'client')
    return mock_client.models, fake_time


def _timeouts(mock_models):
    """각 API 호출에 넘긴 응답 대기 시간(timeout) 목록. SDK 에는 밀리초로 넘기므로 초로 바꿔서 돌려준다."""
    return [call.kwargs["config"].http_options.timeout / 1000 for call in mock_models.generate_content.call_args_list]


def test_call_gemini_api_success_without_retry(gemini):
    mock_models, fake_time = gemini
    mock_models.generate_content.return_value = _ok_response("번역 결과")

    assert tweet_summarizer.call_gemini_api("prompt") == "번역 결과"
    mock_models.generate_content.assert_called_once()
    kwargs = mock_models.generate_content.call_args.kwargs
    assert kwargs["model"] == "gemini-3.5-flash-lite"
    assert kwargs["contents"] == "prompt"
    # 응답 대기 시간은 호출당 시간 한도(밀리초)로 제한하고, SDK 자체 재시도와 자동 이어받기(continuation)·캐시 쓰기는 끈다.
    config = kwargs["config"]
    assert config.http_options.timeout == int(tweet_summarizer.GEMINI_CALL_TIME_LIMIT * 1000)
    assert config.http_options.retry_options.attempts == 1
    assert config.automatic_continuation is False
    assert config.cache_control == types.RequestCacheControl(mode=types.RequestCacheControlMode.OFF)
    assert fake_time.sleeps == []


def test_call_gemini_api_model_and_thinking_level_are_optional(gemini):
    """인자를 주지 않으면(일일 배치) 모델과 요청 설정이 고정값 그대로이고, 주면 모델과 thinking_config 만 달라진다."""
    mock_models, _ = gemini
    mock_models.generate_content.return_value = _ok_response("번역 결과")
    daily_config = {
        "http_options": {"timeout": 170_000, "retry_options": {"attempts": 1}},
        "automatic_continuation": False,
        "cache_control": {"mode": types.RequestCacheControlMode.OFF},
    }

    tweet_summarizer.call_gemini_api("prompt")
    tweet_summarizer.call_gemini_api("prompt", model="gemini-helium", thinking_level="MINIMAL")

    daily, chosen = [call.kwargs for call in mock_models.generate_content.call_args_list]
    assert (daily["model"], daily["contents"]) == ("gemini-3.5-flash-lite", "prompt")
    assert daily["config"].model_dump(exclude_unset=True) == daily_config
    assert (chosen["model"], chosen["contents"]) == ("gemini-helium", "prompt")
    assert chosen["config"].model_dump(exclude_unset=True) == {
        **daily_config, "thinking_config": {"thinking_level": types.ThinkingLevel.MINIMAL}}


def test_call_gemini_api_retries_429_with_backoff(gemini):
    """서버가 대기 시간을 알려주지 않으면 10초, 20초... 로 늘려가며 재시도한다."""
    mock_models, fake_time = gemini
    mock_models.generate_content.side_effect = [_quota_error(), _quota_error(), _ok_response("번역 결과")]

    assert tweet_summarizer.call_gemini_api("prompt") == "번역 결과"
    assert mock_models.generate_content.call_count == 3
    assert fake_time.sleeps == [10.0, 20.0]
    # 재시도할수록 남은 시간만큼만 응답을 기다린다.
    assert _timeouts(mock_models) == [170.0, 160.0, 140.0]


def test_call_gemini_api_uses_server_retry_delay(gemini):
    """429 응답에 RetryInfo 가 있으면 그 시간(+여유)만큼 기다린다."""
    mock_models, fake_time = gemini
    mock_models.generate_content.side_effect = [_quota_error(retry_delay_seconds=28), _ok_response("번역 결과")]

    assert tweet_summarizer.call_gemini_api("prompt") == "번역 결과"
    assert fake_time.sleeps == [28 + tweet_summarizer.GEMINI_RETRY_DELAY_MARGIN]


@pytest.mark.parametrize("retry_delay, expected", [
    ("28s", 28.0),
    ("28.5s", 28.5),
    ("0.500s", 0.5),
])
def test_get_server_retry_delay_parses_retry_info(retry_delay, expected):
    """RetryInfo 의 retryDelay("28s", "0.500s" 같은 문자열)를 초 단위 숫자로 읽는다."""
    exc = _api_error(429, "RESOURCE_EXHAUSTED", "quota", [
        {"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": retry_delay}])

    assert tweet_summarizer._get_server_retry_delay(exc) == expected


@pytest.mark.parametrize("body", [
    {"error": {"code": 429, "status": "RESOURCE_EXHAUSTED", "message": "quota"}},                   # details 없음
    {"error": {"code": 429, "details": {"@type": "type.googleapis.com/google.rpc.RetryInfo",
                                        "retryDelay": "28s"}}},                                      # 목록이 아님
    {"error": {"code": 429, "details": ["RetryInfo", 28]}},                                          # 항목이 dict 가 아님
    {"error": {"code": 429, "details": [{"@type": "type.googleapis.com/google.rpc.RetryInfo"}]}},    # retryDelay 없음
    {"error": {"code": 429, "details": [{"@type": "type.googleapis.com/google.rpc.RetryInfo",
                                         "retryDelay": 28}]}},                                       # 문자열이 아님
    {"error": {"code": 429, "details": [{"@type": "type.googleapis.com/google.rpc.RetryInfo",
                                         "retryDelay": "28"}]}},                                     # 단위(s) 없음
    {"error": {"code": 429, "details": [{"@type": "type.googleapis.com/google.rpc.RetryInfo",
                                         "retryDelay": "abcs"}]}},                                   # 숫자 아님
    {"error": {"code": 429, "details": [{"@type": "type.googleapis.com/google.rpc.RetryInfo",
                                         "retryDelay": "0s"}]}},                                     # 0 이하
    {"error": "Too Many Requests"},                                                                  # error 가 dict 아님
    {"message": "Too Many Requests", "status": "Too Many Requests"},                                 # 본문이 JSON 아님
])
def test_call_gemini_api_uses_default_backoff_when_retry_info_is_missing_or_malformed(gemini, body):
    """429 응답에서 대기 시간을 읽을 수 없으면 예외 없이 기본 대기(10초부터 2배)로 재시도한다."""
    mock_models, fake_time = gemini
    mock_models.generate_content.side_effect = [errors.ClientError(429, body), _ok_response("번역 결과")]

    assert tweet_summarizer.call_gemini_api("prompt") == "번역 결과"
    assert fake_time.sleeps == [tweet_summarizer.GEMINI_RETRY_BASE_DELAY]


def test_call_gemini_api_retries_503(gemini):
    """503(서버 과부하)도 SDK 대신 이 함수가 시간 한도 안에서 재시도한다."""
    mock_models, fake_time = gemini
    mock_models.generate_content.side_effect = [_overloaded_error(), _ok_response("번역 결과")]

    assert tweet_summarizer.call_gemini_api("prompt") == "번역 결과"
    assert fake_time.sleeps == [10.0]


def test_call_gemini_api_gives_up_after_max_attempts_and_skips_later_calls(gemini):
    """끝까지 429 면 정해진 횟수만 시도하고, 이후 호출은 API 를 부르지 않고 바로 실패 처리한다."""
    mock_models, fake_time = gemini
    mock_models.generate_content.side_effect = _quota_error()
    started_at = fake_time.now

    assert tweet_summarizer.call_gemini_api("prompt") == tweet_summarizer.API_ERROR_TEXT
    assert mock_models.generate_content.call_count == tweet_summarizer.GEMINI_MAX_ATTEMPTS
    assert fake_time.sleeps == [10.0, 20.0, 40.0]
    assert fake_time.now - started_at <= tweet_summarizer.GEMINI_CALL_TIME_LIMIT

    # 차단 시간 동안: API 호출도, 대기도 없이 바로 실패
    mock_models.generate_content.reset_mock()
    fake_time.sleeps.clear()
    assert tweet_summarizer.call_gemini_api("next prompt") == tweet_summarizer.API_ERROR_TEXT
    mock_models.generate_content.assert_not_called()
    assert fake_time.sleeps == []

    # 차단 시간이 지나면 다시 호출한다
    fake_time.now += tweet_summarizer.GEMINI_COOLDOWN
    mock_models.generate_content.side_effect = None
    mock_models.generate_content.return_value = _ok_response("번역 결과")
    assert tweet_summarizer.call_gemini_api("later prompt") == "번역 결과"


def test_call_gemini_api_stops_retrying_when_time_limit_would_be_exceeded(gemini):
    """서버가 매번 60초씩 기다리라고 하면, 시간 한도를 넘기는 세 번째 대기는 하지 않고 포기한다."""
    mock_models, fake_time = gemini
    mock_models.generate_content.side_effect = _quota_error(retry_delay_seconds=60)
    started_at = fake_time.now

    assert tweet_summarizer.call_gemini_api("prompt") == tweet_summarizer.API_ERROR_TEXT
    assert fake_time.sleeps == [61.0, 61.0]
    assert mock_models.generate_content.call_count == 3
    assert fake_time.now - started_at <= tweet_summarizer.GEMINI_CALL_TIME_LIMIT
    assert tweet_summarizer._gemini_blocked_until > fake_time.now


def test_call_gemini_api_finishes_within_time_limit_even_when_api_is_slow(gemini):
    """API 응답이 느려도(매번 50초 뒤 429) 응답 대기 + 재시도 대기 합계가 시간 한도를 넘지 않는다."""
    mock_models, fake_time = gemini

    def slow_quota_error(model, contents, config):
        timeout = config.http_options.timeout / 1000
        if timeout <= 50:
            fake_time.now += timeout
            raise httpx2.ReadTimeout("timed out")
        fake_time.now += 50
        raise _quota_error()

    mock_models.generate_content.side_effect = slow_quota_error
    started_at = fake_time.now

    assert tweet_summarizer.call_gemini_api("prompt") == tweet_summarizer.API_ERROR_TEXT
    assert _timeouts(mock_models) == [170.0, 110.0, 40.0]
    assert fake_time.now - started_at <= tweet_summarizer.GEMINI_CALL_TIME_LIMIT
    assert tweet_summarizer.GEMINI_CALL_TIME_LIMIT < 180


def test_call_gemini_api_gives_up_when_server_delay_is_too_long(gemini):
    """서버 권장 대기 시간이 한도보다 길면 기다리지 않고 바로 포기한다."""
    mock_models, fake_time = gemini
    mock_models.generate_content.side_effect = _quota_error(retry_delay_seconds=3600)

    assert tweet_summarizer.call_gemini_api("prompt") == tweet_summarizer.API_ERROR_TEXT
    assert mock_models.generate_content.call_count == 1
    assert fake_time.sleeps == []
    assert tweet_summarizer._gemini_blocked_until > fake_time.now


@pytest.mark.parametrize("timeout_error", [
    httpx2.ReadTimeout("timed out"),                                                          # 클라이언트 쪽 응답 대기 시간 초과
    httpx2.ConnectTimeout("timed out"),                                                       # 연결 중 시간 초과 (연결 오류가 아님)
    _api_error(504, "DEADLINE_EXCEEDED", "Deadline expired before operation could complete."),  # 서버 쪽 시간 초과
], ids=["client_timeout", "connect_timeout", "server_504"])
def test_call_gemini_api_blocks_later_calls_after_timeout(gemini, timeout_error):
    """API 가 시간 한도 안에 응답하지 않으면 재시도하지 않고, 이후 호출도 건너뛴다."""
    mock_models, fake_time = gemini
    mock_models.generate_content.side_effect = timeout_error

    assert tweet_summarizer.call_gemini_api("prompt") == tweet_summarizer.API_ERROR_TEXT
    assert mock_models.generate_content.call_count == 1
    assert fake_time.sleeps == []
    assert tweet_summarizer.call_gemini_api("next prompt") == tweet_summarizer.API_ERROR_TEXT
    assert mock_models.generate_content.call_count == 1


@pytest.mark.parametrize("connection_error", [
    httpx2.ConnectError("[Errno 111] Connection refused"),                       # 연결 실패
    httpx2.ReadError("[Errno 104] Connection reset by peer"),                    # 응답을 받는 중 끊김
    httpx2.RemoteProtocolError("Server disconnected without sending a response."),  # 서버가 응답 없이 연결을 닫음
], ids=["connect_error", "read_error", "remote_protocol_error"])
def test_call_gemini_api_retries_connection_errors_like_503(gemini, connection_error):
    """연결 오류는 503 처럼 10초, 20초... 로 늘려가며 시간 한도 안에서 재시도한다."""
    mock_models, fake_time = gemini
    mock_models.generate_content.side_effect = [connection_error, connection_error, _ok_response("번역 결과")]

    assert tweet_summarizer.call_gemini_api("prompt") == "번역 결과"
    assert mock_models.generate_content.call_count == 3
    assert fake_time.sleeps == [10.0, 20.0]
    assert _timeouts(mock_models) == [170.0, 160.0, 140.0]
    assert tweet_summarizer._gemini_blocked_until == 0.0


def test_call_gemini_api_gives_up_after_max_attempts_on_connection_errors(gemini):
    """끝까지 연결되지 않으면 정해진 횟수만 시도하고 포기하며, 이후 호출은 API 를 부르지 않는다."""
    mock_models, fake_time = gemini
    mock_models.generate_content.side_effect = httpx2.ConnectError("[Errno 111] Connection refused")
    started_at = fake_time.now

    assert tweet_summarizer.call_gemini_api("prompt") == tweet_summarizer.API_ERROR_TEXT
    assert mock_models.generate_content.call_count == tweet_summarizer.GEMINI_MAX_ATTEMPTS
    assert fake_time.sleeps == [10.0, 20.0, 40.0]
    assert fake_time.now - started_at <= tweet_summarizer.GEMINI_CALL_TIME_LIMIT
    assert tweet_summarizer._gemini_blocked_until > fake_time.now

    mock_models.generate_content.reset_mock()
    assert tweet_summarizer.call_gemini_api("next prompt") == tweet_summarizer.API_ERROR_TEXT
    mock_models.generate_content.assert_not_called()


def test_gemini_timeout_and_connection_errors_do_not_overlap():
    """시간 초과 예외와 연결 오류 예외가 겹치면 except 순서에 따라 잘못 분류되므로, 두 묶음은 서로 하위 클래스가 아니어야 한다."""
    assert httpx2.TimeoutException in tweet_summarizer.GEMINI_TIMEOUT_ERRORS
    assert httpx2.NetworkError in tweet_summarizer.GEMINI_CONNECTION_ERRORS
    for timeout_cls in tweet_summarizer.GEMINI_TIMEOUT_ERRORS:
        for connection_cls in tweet_summarizer.GEMINI_CONNECTION_ERRORS:
            assert not issubclass(timeout_cls, connection_cls)
            assert not issubclass(connection_cls, timeout_cls)


@pytest.mark.parametrize("error", [
    _api_error(400, "INVALID_ARGUMENT", "bad request"),
    errors.UnknownApiResponseError("Failed to parse response as JSON."),
], ids=["bad_request_400", "unparsable_response"])
def test_call_gemini_api_does_not_retry_other_errors(gemini, error):
    """재시도 대상이 아닌 오류는 재시도하지 않고, 이후 호출도 막지 않는다."""
    mock_models, fake_time = gemini
    mock_models.generate_content.side_effect = error

    assert tweet_summarizer.call_gemini_api("prompt") == tweet_summarizer.API_ERROR_TEXT
    assert mock_models.generate_content.call_count == 1
    assert fake_time.sleeps == []
    assert tweet_summarizer._gemini_blocked_until == 0.0


@pytest.mark.parametrize("response", [
    types.GenerateContentResponse(                                    # 프롬프트가 차단되어 후보가 없음
        prompt_feedback=types.GenerateContentResponsePromptFeedback(block_reason=types.BlockedReason.SAFETY)),
    types.GenerateContentResponse(                                    # 후보는 있지만 안전 필터로 내용이 비어 있음
        candidates=[types.Candidate(finish_reason=types.FinishReason.SAFETY)]),
], ids=["prompt_blocked", "candidate_without_content"])
def test_call_gemini_api_returns_error_text_when_response_has_no_text(gemini, response):
    """응답에 텍스트가 없으면(response.text 가 None) None 대신 API_ERROR_TEXT 를 돌려주고, 재시도·차단은 하지 않는다."""
    mock_models, fake_time = gemini
    mock_models.generate_content.return_value = response
    assert response.text is None

    assert tweet_summarizer.call_gemini_api("prompt") == tweet_summarizer.API_ERROR_TEXT
    assert mock_models.generate_content.call_count == 1
    assert fake_time.sleeps == []
    assert tweet_summarizer._gemini_blocked_until == 0.0


@pytest.mark.parametrize("time_limit, expected_timeout_ms", [
    (1.9999, 1999),  # 밀리초로 바꿀 때 내림해서 시간 한도를 넘겨 기다리지 않는다
    (0.0005, None),  # 1밀리초도 남지 않으면 timeout=0(무한 대기)으로 호출하지 않는다
])
def test_call_gemini_api_converts_remaining_time_to_positive_milliseconds(gemini, mocker, time_limit, expected_timeout_ms):
    """남은 시간을 SDK 의 응답 대기 시간(밀리초 정수)으로 넘길 때 내림하고, 0 이하는 넘기지 않는다."""
    mock_models, fake_time = gemini
    mocker.patch.object(tweet_summarizer, 'GEMINI_CALL_TIME_LIMIT', time_limit)
    mock_models.generate_content.return_value = _ok_response("번역 결과")

    result = tweet_summarizer.call_gemini_api("prompt")

    if expected_timeout_ms is None:
        assert result == tweet_summarizer.API_ERROR_TEXT
        mock_models.generate_content.assert_not_called()
    else:
        assert result == "번역 결과"
        assert mock_models.generate_content.call_args.kwargs["config"].http_options.timeout == expected_timeout_ms


# --- call_gemini_api: 경계 조건 (클라이언트 대역) ---

def test_call_gemini_api_retries_when_server_delay_is_exactly_max_delay(gemini):
    """서버 권장 대기 시간이 한도(60초)와 같으면 포기하지 않고 61초 기다린 뒤 재시도한다."""
    mock_models, fake_time = gemini
    mock_models.generate_content.side_effect = [_quota_error(retry_delay_seconds=60), _ok_response("번역 결과")]

    assert tweet_summarizer.call_gemini_api("prompt") == "번역 결과"
    assert fake_time.sleeps == [60 + tweet_summarizer.GEMINI_RETRY_DELAY_MARGIN]


def test_call_gemini_api_gives_up_when_server_delay_is_just_over_max_delay(gemini):
    """서버 권장 대기 시간이 한도(60초)를 조금이라도 넘으면 기다리지 않고 포기하고 쿨다운에 들어간다."""
    mock_models, fake_time = gemini
    mock_models.generate_content.side_effect = _quota_error(retry_delay_seconds="60.001")

    assert tweet_summarizer.call_gemini_api("prompt") == tweet_summarizer.API_ERROR_TEXT
    assert mock_models.generate_content.call_count == 1
    assert fake_time.sleeps == []
    assert tweet_summarizer._gemini_blocked_until == fake_time.now + tweet_summarizer.GEMINI_COOLDOWN


@pytest.mark.parametrize("elapsed, expect_retry", [
    (150.0, True),     # 150 + 대기 10 + 최소 시도 시간 10 == 170: 한도 안이므로 재시도
    (150.001, False),  # 한도를 넘으므로 포기
])
def test_call_gemini_api_retry_boundary_against_time_limit(gemini, elapsed, expect_retry):
    """남은 시간이 '대기 + 재시도 최소 시간' 보다 적으면 재시도하지 않고 포기한다(같으면 재시도)."""
    mock_models, fake_time = gemini
    started_at = fake_time.now

    def slow_then_ok(model, contents, config):
        if mock_models.generate_content.call_count == 1:
            fake_time.now = started_at + elapsed
            raise _overloaded_error()
        return _ok_response("번역 결과")

    mock_models.generate_content.side_effect = slow_then_ok

    result = tweet_summarizer.call_gemini_api("prompt")

    if expect_retry:
        assert result == "번역 결과"
        assert fake_time.sleeps == [10.0]
        # 두 번째 시도의 응답 대기 시간은 남은 10초(10000ms)
        assert mock_models.generate_content.call_args.kwargs["config"].http_options.timeout == 10_000
        assert tweet_summarizer._gemini_blocked_until == 0.0
    else:
        assert result == tweet_summarizer.API_ERROR_TEXT
        assert mock_models.generate_content.call_count == 1
        assert fake_time.sleeps == []
        assert tweet_summarizer._gemini_blocked_until == fake_time.now + tweet_summarizer.GEMINI_COOLDOWN


def test_call_gemini_api_cooldown_lasts_exactly_cooldown_seconds(gemini):
    """포기한 뒤 GEMINI_COOLDOWN(600초) 직전까지는 호출을 건너뛰고, 600초가 지나면 다시 호출한다."""
    mock_models, fake_time = gemini
    mock_models.generate_content.side_effect = httpx2.ReadTimeout("timed out")

    assert tweet_summarizer.call_gemini_api("prompt") == tweet_summarizer.API_ERROR_TEXT
    gave_up_at = fake_time.now
    assert tweet_summarizer.GEMINI_COOLDOWN == 600.0

    mock_models.generate_content.reset_mock()
    mock_models.generate_content.side_effect = None
    mock_models.generate_content.return_value = _ok_response("번역 결과")

    fake_time.now = gave_up_at + tweet_summarizer.GEMINI_COOLDOWN - 0.001
    assert tweet_summarizer.call_gemini_api("prompt") == tweet_summarizer.API_ERROR_TEXT
    mock_models.generate_content.assert_not_called()

    fake_time.now = gave_up_at + tweet_summarizer.GEMINI_COOLDOWN
    assert tweet_summarizer.call_gemini_api("prompt") == "번역 결과"
    mock_models.generate_content.assert_called_once()


@pytest.mark.parametrize("code, status", [
    (408, "REQUEST_TIMEOUT"),
    (500, "INTERNAL"),
    (502, "BAD_GATEWAY"),
    (403, "PERMISSION_DENIED"),
])
def test_call_gemini_api_does_not_retry_other_status_codes(gemini, code, status):
    """429·503 이 아닌 상태 코드(SDK 기본 재시도 대상인 408·500·502 포함)는 재시도·쿨다운 없이 실패한다."""
    mock_models, fake_time = gemini
    mock_models.generate_content.side_effect = _api_error(code, status, "error")

    assert tweet_summarizer.call_gemini_api("prompt") == tweet_summarizer.API_ERROR_TEXT
    assert mock_models.generate_content.call_count == 1
    assert fake_time.sleeps == []
    assert tweet_summarizer._gemini_blocked_until == 0.0


def test_call_gemini_api_handles_httpx_backend_errors(gemini):
    """GOOGLE_GENAI_HTTP_CLIENT=httpx 로 httpx 백엔드를 쓸 때의 예외도 같은 분류로 처리한다."""
    httpx = pytest.importorskip("httpx")
    mock_models, fake_time = gemini
    mock_models.generate_content.side_effect = [httpx.ConnectError("refused"), httpx.RemoteProtocolError("closed"),
                                                _ok_response("번역 결과")]

    assert tweet_summarizer.call_gemini_api("prompt") == "번역 결과"
    assert fake_time.sleeps == [10.0, 20.0]

    mock_models.generate_content.side_effect = httpx.ReadTimeout("timed out")
    assert tweet_summarizer.call_gemini_api("prompt") == tweet_summarizer.API_ERROR_TEXT
    assert tweet_summarizer._gemini_blocked_until == fake_time.now + tweet_summarizer.GEMINI_COOLDOWN


# --- call_gemini_api: 호출별 시간 한도(time_limit) / 쿨다운 구분(cooldown_key) / 사용 건수(usage) ---

KEY = "quality_retry"
SKIP_LOG = ("WARNING", "Gemini API 를 당분간 쓸 수 없는 상태라 호출을 건너뜁니다.")
KEY_SKIP_LOG = ("WARNING", f"Gemini API 를 당분간 쓸 수 없는 상태라 '{KEY}' 용 호출을 건너뜁니다.")
BLOCK_LOG_TAIL = " -> 이후 600초 동안 Gemini API 호출을 건너뜁니다."
KEY_BLOCK_LOG_TAIL = f" -> 이후 600초 동안 '{KEY}' 용 Gemini API 호출만 건너뜁니다."


def _empty_response():
    """안전 필터로 내용이 빈 응답 (response.text 가 None)"""
    return types.GenerateContentResponse(candidates=[types.Candidate(finish_reason=types.FinishReason.SAFETY)])


def _logs(caplog):
    return [(record.levelname, record.getMessage()) for record in caplog.records]


def _retry_log(name, delay, attempt):
    return "WARNING", f"Gemini API {name}. {delay:.1f}초 대기 후 재시도합니다. (시도 {attempt}/4)"


@pytest.mark.parametrize("with_usage", [False, True], ids=["no_new_args", "usage_only"])
@pytest.mark.parametrize("side_effect, expected_text, expected_timeouts, expected_logs, expect_cooldown", [
    ([_ok_response("번역 결과")], "번역 결과", [170.0], [], False),
    ([_quota_error(), _overloaded_error(), _ok_response("번역 결과")], "번역 결과", [170.0, 160.0, 140.0],
     [_retry_log("429", 10, 1), _retry_log("503", 20, 2)], False),
    ([httpx2.ConnectError("refused")] * 4, tweet_summarizer.API_ERROR_TEXT, [170.0, 160.0, 140.0, 100.0],
     [_retry_log("ConnectError", 10, 1), _retry_log("ConnectError", 20, 2), _retry_log("ConnectError", 40, 3),
      ("ERROR", "Gemini API 오류로 포기합니다 (4회 시도 후에도 해결되지 않음): ConnectError: refused" + BLOCK_LOG_TAIL)], True),
    ([_quota_error(retry_delay_seconds=60)] * 3, tweet_summarizer.API_ERROR_TEXT, [170.0, 109.0, 48.0],
     [_retry_log("429", 61, 1), _retry_log("429", 61, 2),
      ("ERROR", f"Gemini API 오류로 포기합니다 (호출당 시간 한도(170초) 안에 재시도할 수 없음): "
                f"{_quota_error(retry_delay_seconds=60)}" + BLOCK_LOG_TAIL)], True),
    ([httpx2.ReadTimeout("timed out")], tweet_summarizer.API_ERROR_TEXT, [170.0],
     [("ERROR", "Gemini API 가 시간 한도 안에 응답하지 않았습니다: timed out" + BLOCK_LOG_TAIL)], True),
    ([_empty_response()], tweet_summarizer.API_ERROR_TEXT, [170.0],
     [("ERROR", f"Gemini API 응답에 텍스트가 없습니다: block_reason=None, finish_reason={types.FinishReason.SAFETY}")], False),
    ([_api_error(400, "INVALID_ARGUMENT", "bad request")], tweet_summarizer.API_ERROR_TEXT, [170.0],
     [("ERROR", f"Gemini API 호출 중 예기치 않은 오류 발생: {_api_error(400, 'INVALID_ARGUMENT', 'bad request')}")], False),
], ids=["success", "retry_then_success", "max_attempts", "over_time_limit", "timeout", "no_text", "bad_request"])
def test_call_gemini_api_without_new_arguments_is_unchanged(gemini, caplog, side_effect, expected_text, expected_timeouts,
                                                            expected_logs, expect_cooldown, with_usage):
    """C-1: 새 인자를 주지 않으면 결과·로그·시간 한도(170초)·전역 쿨다운이 그대로다. usage 만 줄 때도 같다(C-5)."""
    mock_models, fake_time = gemini
    caplog.set_level("INFO")
    mock_models.generate_content.side_effect = side_effect
    options = {"usage": Counter()} if with_usage else {}

    assert tweet_summarizer.call_gemini_api("prompt", **options) == expected_text
    assert _timeouts(mock_models) == expected_timeouts
    assert _logs(caplog) == expected_logs
    assert tweet_summarizer._gemini_blocked_until == (
        fake_time.now + tweet_summarizer.GEMINI_COOLDOWN if expect_cooldown else 0.0)
    assert tweet_summarizer._gemini_blocked_until_by_key == {}

    # 쿨다운이 걸렸으면 다음 호출은 요청 없이 건너뛴다
    if expect_cooldown:
        caplog.clear()
        assert tweet_summarizer.call_gemini_api("next prompt", **options) == tweet_summarizer.API_ERROR_TEXT
        assert mock_models.generate_content.call_count == len(expected_timeouts)
        assert _logs(caplog) == [SKIP_LOG]


def test_call_gemini_api_time_limit_sets_timeout_and_retry_plan(gemini, caplog):
    """C-2: time_limit=60 이면 응답 대기 시간도 재시도 계획도 60초 기준이다. 170초라면 할 세 번째 대기(40초)를 하지 않는다."""
    mock_models, fake_time = gemini
    mock_models.generate_content.side_effect = _overloaded_error()
    started_at = fake_time.now

    assert tweet_summarizer.call_gemini_api("prompt", time_limit=60) == tweet_summarizer.API_ERROR_TEXT
    assert _timeouts(mock_models) == [60.0, 50.0, 30.0]
    assert fake_time.sleeps == [10.0, 20.0]
    assert fake_time.now - started_at <= 60
    assert _logs(caplog)[-1] == (
        "ERROR", f"Gemini API 오류로 포기합니다 (호출당 시간 한도(60초) 안에 재시도할 수 없음): {_overloaded_error()}" + BLOCK_LOG_TAIL)
    # 이름(cooldown_key)을 주지 않았으므로 전역 쿨다운이 걸린다
    assert tweet_summarizer._gemini_blocked_until == fake_time.now + tweet_summarizer.GEMINI_COOLDOWN

    # 한도는 그 호출에만 적용된다
    fake_time.now += tweet_summarizer.GEMINI_COOLDOWN
    mock_models.generate_content.reset_mock()
    mock_models.generate_content.side_effect = [_ok_response("번역 결과")]
    assert tweet_summarizer.call_gemini_api("prompt") == "번역 결과"
    assert _timeouts(mock_models) == [170.0]


@pytest.mark.parametrize("elapsed, expect_retry", [
    (40.0, True),     # 40 + 대기 10 + 최소 시도 시간 10 == 60: 한도 안이므로 재시도
    (40.001, False),  # 한도를 넘으므로 포기
])
def test_call_gemini_api_retry_boundary_against_given_time_limit(gemini, elapsed, expect_retry):
    """C-2: 재시도할지 정하는 경계도 time_limit 기준이다."""
    mock_models, fake_time = gemini
    started_at = fake_time.now

    def slow_then_ok(model, contents, config):
        if mock_models.generate_content.call_count == 1:
            fake_time.now = started_at + elapsed
            raise _overloaded_error()
        return _ok_response("번역 결과")

    mock_models.generate_content.side_effect = slow_then_ok

    result = tweet_summarizer.call_gemini_api("prompt", time_limit=60)

    if expect_retry:
        assert result == "번역 결과"
        assert _timeouts(mock_models) == [60.0, 10.0]
    else:
        assert result == tweet_summarizer.API_ERROR_TEXT
        assert _timeouts(mock_models) == [60.0]


@pytest.mark.parametrize("failure, options, expected_requests, reason", [
    (_quota_error(), {}, 4, f"Gemini API 오류로 포기합니다 (4회 시도 후에도 해결되지 않음): {_quota_error()}"),
    (_quota_error(retry_delay_seconds=3600), {}, 1,
     f"Gemini API 오류로 포기합니다 (서버 권장 대기 시간(3600초)이 너무 김): {_quota_error(retry_delay_seconds=3600)}"),
    (httpx2.ConnectError("refused"), {"time_limit": 60}, 3,
     "Gemini API 오류로 포기합니다 (호출당 시간 한도(60초) 안에 재시도할 수 없음): ConnectError: refused"),
    (httpx2.ReadTimeout("timed out"), {}, 1, "Gemini API 가 시간 한도 안에 응답하지 않았습니다: timed out"),
    (_api_error(504, "DEADLINE_EXCEEDED", "Deadline expired"), {}, 1,
     f"Gemini API 가 시간 한도 안에 응답하지 않았습니다: {_api_error(504, 'DEADLINE_EXCEEDED', 'Deadline expired')}"),
    (_quota_error(), {"time_limit": 0.0005}, 0, "Gemini API 호출당 시간 한도(0초)를 모두 썼습니다"),
], ids=["max_attempts", "server_delay_too_long", "over_time_limit", "client_timeout", "server_504", "no_time_left"])
def test_call_gemini_api_keyed_failure_does_not_block_default_calls(gemini, caplog, failure, options, expected_requests,
                                                                    reason):
    """C-3: cooldown_key 를 준 호출이 포기하거나 시간을 넘겨도 전역 쿨다운은 그대로이고, 다음 기본 호출은 API 를 부른다."""
    mock_models, fake_time = gemini
    tweet_summarizer._gemini_blocked_until = 500.0  # 이미 지난 쿨다운 (지금은 1000.0). 값이 바뀌지 않는지 본다
    mock_models.generate_content.side_effect = failure

    assert tweet_summarizer.call_gemini_api("prompt", cooldown_key=KEY, **options) == tweet_summarizer.API_ERROR_TEXT
    assert mock_models.generate_content.call_count == expected_requests
    assert tweet_summarizer._gemini_blocked_until == 500.0
    assert tweet_summarizer._gemini_blocked_until_by_key == {KEY: fake_time.now + tweet_summarizer.GEMINI_COOLDOWN}
    assert _logs(caplog)[-1] == ("ERROR", reason + KEY_BLOCK_LOG_TAIL)

    mock_models.generate_content.reset_mock()
    mock_models.generate_content.side_effect = [_ok_response("번역 결과")]
    assert tweet_summarizer.call_gemini_api("next prompt") == "번역 결과"
    mock_models.generate_content.assert_called_once()


@pytest.mark.parametrize("failure", [_empty_response(), _api_error(400, "INVALID_ARGUMENT", "bad request")],
                         ids=["no_text", "bad_request"])
def test_call_gemini_api_keyed_failure_without_giving_up_sets_no_cooldown(gemini, failure):
    """C-3: 지금도 쿨다운을 걸지 않는 실패(글이 없는 응답, 그 밖의 오류)는 cooldown_key 를 줘도 쿨다운을 걸지 않는다."""
    mock_models, _ = gemini
    mock_models.generate_content.side_effect = [failure]

    assert tweet_summarizer.call_gemini_api("prompt", cooldown_key=KEY) == tweet_summarizer.API_ERROR_TEXT
    assert tweet_summarizer._gemini_blocked_until == 0.0
    assert tweet_summarizer._gemini_blocked_until_by_key == {}


def test_call_gemini_api_global_cooldown_also_skips_keyed_calls(gemini, caplog):
    """C-4: 전역 쿨다운 중에는 cooldown_key 를 준 호출도 API 를 부르지 않는다. 전역 쿨다운이 끝나면 다시 부른다."""
    mock_models, fake_time = gemini
    mock_models.generate_content.side_effect = httpx2.ReadTimeout("timed out")
    assert tweet_summarizer.call_gemini_api("prompt") == tweet_summarizer.API_ERROR_TEXT
    blocked_until = tweet_summarizer._gemini_blocked_until
    mock_models.generate_content.reset_mock()
    mock_models.generate_content.side_effect = [_ok_response("번역 결과")]
    caplog.clear()

    fake_time.now = blocked_until - 0.001
    assert tweet_summarizer.call_gemini_api("prompt", cooldown_key=KEY) == tweet_summarizer.API_ERROR_TEXT
    mock_models.generate_content.assert_not_called()
    assert _logs(caplog) == [SKIP_LOG]
    assert tweet_summarizer._gemini_blocked_until == blocked_until
    assert tweet_summarizer._gemini_blocked_until_by_key == {}

    fake_time.now = blocked_until
    assert tweet_summarizer.call_gemini_api("prompt", cooldown_key=KEY) == "번역 결과"


def test_call_gemini_api_keyed_cooldown_skips_only_the_same_key(gemini, caplog):
    """C-4: 키 쿨다운(600초) 중에는 같은 키의 호출만 건너뛴다. 기본 호출과 다른 키의 호출은 API 를 부른다."""
    mock_models, fake_time = gemini
    mock_models.generate_content.side_effect = httpx2.ReadTimeout("timed out")
    assert tweet_summarizer.call_gemini_api("prompt", cooldown_key=KEY) == tweet_summarizer.API_ERROR_TEXT
    blocked_until = fake_time.now + tweet_summarizer.GEMINI_COOLDOWN
    mock_models.generate_content.reset_mock()
    mock_models.generate_content.side_effect = lambda model, contents, config: _ok_response(f"{contents} 결과")
    caplog.clear()

    fake_time.now = blocked_until - 0.001
    assert tweet_summarizer.call_gemini_api("같은 키", cooldown_key=KEY) == tweet_summarizer.API_ERROR_TEXT
    mock_models.generate_content.assert_not_called()
    assert _logs(caplog) == [KEY_SKIP_LOG]
    assert tweet_summarizer.call_gemini_api("기본") == "기본 결과"
    assert tweet_summarizer.call_gemini_api("다른 키", cooldown_key="other") == "다른 키 결과"
    # 건너뛴 호출이 쿨다운을 늘리지 않는다
    assert tweet_summarizer._gemini_blocked_until_by_key == {KEY: blocked_until}

    fake_time.now = blocked_until
    assert tweet_summarizer.call_gemini_api("같은 키", cooldown_key=KEY) == "같은 키 결과"


@pytest.mark.parametrize("side_effect, options, expected", [
    ([_ok_response("번역 결과")], {}, Counter(calls=1, requests=1, succeeded=1)),
    ([_quota_error(), _ok_response("번역 결과")], {}, Counter(calls=1, requests=2, succeeded=1)),
    ([_overloaded_error(), httpx2.ConnectError("refused"), _ok_response("번역 결과")], {},
     Counter(calls=1, requests=3, succeeded=1)),
    ([_quota_error()] * 4, {}, Counter(calls=1, requests=4)),
    ([httpx2.ReadTimeout("timed out")], {}, Counter(calls=1, requests=1)),
    ([_empty_response()], {}, Counter(calls=1, requests=1, cut=1)),      # 종료 사유가 SAFETY 라 끊긴 답으로도 센다
    ([_api_error(400, "INVALID_ARGUMENT", "bad request")], {}, Counter(calls=1, requests=1)),
    ([], {"time_limit": 0.0005}, Counter()),
], ids=["success", "429_then_success", "503_connect_error_then_success", "max_attempts", "timeout", "no_text",
        "bad_request", "no_time_left"])
def test_call_gemini_api_usage_counts_what_was_sent(gemini, side_effect, options, expected):
    """C-5: usage 에 호출 1건·보낸 요청 수·글이 돌아왔는지를 더한다. 시간이 없어 요청을 보내지 않은 호출은 세지 않는다."""
    mock_models, _ = gemini
    mock_models.generate_content.side_effect = side_effect
    usage = Counter()

    result = tweet_summarizer.call_gemini_api("prompt", usage=usage, **options)

    assert usage == expected
    assert usage["requests"] == mock_models.generate_content.call_count
    assert usage["succeeded"] == (result != tweet_summarizer.API_ERROR_TEXT)


@pytest.mark.parametrize("answer", ["", " \n\t", "\u3000"], ids=["empty", "blank", "full_width_space"])
def test_call_gemini_api_usage_does_not_count_blank_answer_as_success(gemini, caplog, answer):
    """C-5: 빈 답이나 공백뿐인 답은 성공으로 세지 않는다. 답은 그대로 돌려주고 쿨다운도 로그도 없다."""
    mock_models, fake_time = gemini
    mock_models.generate_content.side_effect = [_ok_response(answer)]
    usage = Counter()

    assert tweet_summarizer.call_gemini_api("prompt", cooldown_key=KEY, usage=usage) == answer
    assert usage == Counter(calls=1, requests=1)
    assert mock_models.generate_content.call_count == 1 and fake_time.sleeps == []
    assert tweet_summarizer._gemini_blocked_until == 0.0 and tweet_summarizer._gemini_blocked_until_by_key == {}
    assert _logs(caplog) == []


def test_call_gemini_api_usage_adds_up_and_skips_calls_without_request(gemini):
    """C-5: 같은 usage 를 여러 호출에 주면 더해지고, 쿨다운(전역·키)으로 건너뛴 호출은 더하지 않는다."""
    mock_models, fake_time = gemini
    usage = Counter()

    def call(*side_effect, **options):
        mock_models.generate_content.side_effect = side_effect
        return tweet_summarizer.call_gemini_api("prompt", usage=usage, **options)

    call(_quota_error(), _ok_response("번역 결과"))
    call(httpx2.ReadTimeout("timed out"), cooldown_key=KEY)
    assert usage == Counter(calls=2, requests=3, succeeded=1)

    assert call(_ok_response("번역 결과"), cooldown_key=KEY) == tweet_summarizer.API_ERROR_TEXT  # 키 쿨다운
    assert usage == Counter(calls=2, requests=3, succeeded=1)

    call(httpx2.ReadTimeout("timed out"))
    assert usage == Counter(calls=3, requests=4, succeeded=1)
    assert call(_ok_response("번역 결과")) == tweet_summarizer.API_ERROR_TEXT                    # 전역 쿨다운
    assert call(_ok_response("번역 결과"), cooldown_key="other") == tweet_summarizer.API_ERROR_TEXT
    assert usage == Counter(calls=3, requests=4, succeeded=1)


def test_call_gemini_api_config_error_is_not_counted_or_blocked(gemini, mocker):
    """C-5: 설정 오류(GeminiConfigError)는 새 인자를 줘도 그대로 올라가고, 세지도 쿨다운을 걸지도 않는다."""
    mocker.patch.object(tweet_summarizer, 'get_gemini_client', side_effect=GeminiConfigError("키 없음"))
    usage = Counter()

    with pytest.raises(GeminiConfigError):
        tweet_summarizer.call_gemini_api("prompt", time_limit=60, cooldown_key=KEY, usage=usage)

    assert usage == Counter() and not usage
    assert tweet_summarizer._gemini_blocked_until == 0.0
    assert tweet_summarizer._gemini_blocked_until_by_key == {}


# --- call_gemini_api: 실제 SDK 경로 테스트 (가짜 HTTP 전송 계층) ---
#
# 위 테스트들은 tweet_summarizer.client 를 통째로 대역으로 바꾸므로, SDK 가 실제로 어떤 예외를 올리고
# 요청 설정(timeout, retry_options, automatic_continuation)을 어떻게 적용하는지는 확인하지 못한다.
# 아래 테스트는 더미 API 키와 httpx2.MockTransport 를 쓰는 실제 genai.Client 로 SDK 코드를 그대로 거친다.
#   - 전송 계층 주입: HttpOptions(client_args={'transport': ...}) 는 그대로 httpx2.Client(**client_args) 에
#     전달된다 (google/genai/_api_client.py 의 BaseApiClient.__init__: client_args -> sync_client_cls(**client_args)).
#     MockTransport 가 httpx2 객체라 백엔드도 httpx2 로 정해진다 (_detect_http_backend).
#   - SDK 의 재시도 대기(tenacity)는 tenacity.nap.sleep -> time.sleep 을 부르므로 tenacity.nap.time 을 대역으로 바꾼다.

import tenacity  # noqa: E402
from google import genai  # noqa: E402

DUMMY_API_KEY = "dummy-api-key-for-unit-test-0123456789"


class _ForbiddenModels:
    """대역을 깜빡한 테스트가 실제 Gemini API 를 부르지 않게 막는 대역. 호출되면 기록하고 예외를 던진다."""

    def __init__(self):
        self.calls = []

    def generate_content(self, *args, **kwargs):
        self.calls.append(kwargs)
        raise RuntimeError("테스트에서 실제 Gemini 클라이언트를 호출했습니다.")


class _ForbiddenClient:
    def __init__(self):
        self.models = _ForbiddenModels()


@pytest.fixture(autouse=True)
def _forbid_real_gemini_calls(monkeypatch):
    """
    모든 테스트에 자동 적용: 지연 초기화되는 client 슬롯을 '호출되면 실패하는' 대역으로 바꾸고
    관리 캐시 상태(_managed_client, _managed_client_pid)도 함께 초기화하며,
    httpx2 / httpx 의 실제 네트워크 전송도 막는다. call_gemini_api 는 일반 예외를 삼키므로,
    대역이 호출됐는지는 테스트가 끝난 뒤 따로 확인한다.
    """
    forbidden = _ForbiddenClient()
    monkeypatch.setattr(tweet_summarizer, "client", forbidden)
    monkeypatch.setattr(tweet_summarizer, "_managed_client", None)
    monkeypatch.setattr(tweet_summarizer, "_managed_client_pid", None)
    monkeypatch.setattr(tweet_summarizer, "_client_lock", threading.Lock())

    def _no_network(self, request):
        raise RuntimeError(f"테스트에서 실제 네트워크 요청을 보냈습니다: {request.method} {request.url.host}")

    monkeypatch.setattr(httpx2.HTTPTransport, "handle_request", _no_network)
    try:
        import httpx
        monkeypatch.setattr(httpx.HTTPTransport, "handle_request", _no_network)
    except ImportError:
        pass

    yield
    assert forbidden.models.calls == [], "대역 없이 tweet_summarizer.client 를 호출한 테스트가 있습니다."
    assert not tweet_summarizer._client_lock.locked(), "테스트 종료 후 tweet_summarizer._client_lock 이 잠긴 상태입니다."


def _http(status, body):
    """가짜 서버가 돌려줄 응답(상태 코드 + JSON 본문). 요청마다 새 Response 를 만든다."""
    return lambda: httpx2.Response(status, json=body)


def _ok_body(text, finish_reason="STOP", **candidate_fields):
    candidate = {"content": {"role": "model", "parts": [{"text": text}]}, "finishReason": finish_reason}
    candidate.update(candidate_fields)
    return {"candidates": [candidate]}


def _error_body(code, status, message, details=None):
    body = {"error": {"code": code, "message": message, "status": status}}
    if details is not None:
        body["error"]["details"] = details
    return body


def _quota_body(retry_delay=None):
    """현실적인 429 응답 본문: QuotaFailure, Help, (선택) RetryInfo 를 담는다."""
    details = [
        {"@type": "type.googleapis.com/google.rpc.QuotaFailure",
         "violations": [{"quotaMetric": "generativelanguage.googleapis.com/generate_content_free_tier_requests",
                         "quotaId": "GenerateRequestsPerMinutePerProjectPerModel-FreeTier",
                         "quotaDimensions": {"location": "global", "model": "gemini-3.5-flash-lite"},
                         "quotaValue": "15"}]},
        {"@type": "type.googleapis.com/google.rpc.Help",
         "links": [{"description": "Learn more about Gemini API quotas",
                    "url": "https://ai.google.dev/gemini-api/docs/rate-limits"}]},
    ]
    if retry_delay is not None:
        details.append({"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": retry_delay})
    return _error_body(429, "RESOURCE_EXHAUSTED",
                       "You exceeded your current quota, please check your plan and billing details.", details)


OVERLOADED_BODY = _error_body(503, "UNAVAILABLE", "The model is overloaded. Please try again later.")


class FakeGeminiServer:
    """
    httpx2.MockTransport 의 핸들러. 받은 요청을 기록하고, 정해 둔 응답이나 예외를 차례로 돌려준다.
    목록을 다 쓰면 마지막 항목을 계속 돌려준다(예: '계속 429').
    """

    def __init__(self, fake_time=None, seconds_per_request=0.0):
        self.items = []
        self.requests = []
        self.fake_time = fake_time
        self.seconds_per_request = seconds_per_request

    def respond(self, *items):
        """items: 예외 인스턴스(전송 계층에서 던짐) 또는 _http(...) 로 만든 응답 함수"""
        self.items = list(items)

    def handler(self, request):
        self.requests.append(request)
        if self.fake_time is not None and self.seconds_per_request:
            # 서버가 요청마다 seconds_per_request 초를 쓴다. 응답 대기 시간(timeout)을 넘기면 실제 전송 계층처럼
            # timeout 만큼 지난 뒤 ReadTimeout 을 던진다.
            timeout = request.extensions["timeout"]["read"]
            if timeout is not None and self.seconds_per_request >= timeout:
                self.fake_time.now += timeout
                raise httpx2.ReadTimeout("The read operation timed out")
            self.fake_time.now += self.seconds_per_request
        item = self.items.pop(0) if len(self.items) > 1 else self.items[0]
        if isinstance(item, BaseException):
            raise item
        return item()

    @property
    def read_timeouts(self):
        """각 요청에 실제로 적용된 응답 대기 시간(초)"""
        return [request.extensions["timeout"]["read"] for request in self.requests]

    @property
    def server_timeout_headers(self):
        return [request.headers.get("x-server-timeout") for request in self.requests]


class FakeSleep:
    """tenacity.nap 이 쓰는 time 모듈 대역. SDK 자체 재시도 대기를 기록만 한다."""

    def __init__(self):
        self.sleeps = []

    def sleep(self, seconds):
        self.sleeps.append(seconds)


def _make_sdk_client(server, client_retry_options=None):
    """가짜 전송 계층으로만 요청하는 실제 genai.Client"""
    return genai.Client(
        api_key=DUMMY_API_KEY,
        vertexai=False,
        http_options=types.HttpOptions(
            client_args={"transport": httpx2.MockTransport(server.handler)},
            retry_options=client_retry_options,
        ),
    )


@pytest.fixture
def sdk_gemini(mocker, monkeypatch):
    """
    tweet_summarizer.client 를 가짜 전송 계층을 쓰는 실제 genai.Client 로 바꾼다.
    클라이언트에는 일부러 SDK 재시도(5회, SDK 기본 재시도 상태 코드 전체)를 켜 두어,
    요청별 설정(retry_options attempts=1)이 클라이언트 설정을 이기는지도 함께 확인한다.
    """
    for name in ("GOOGLE_GENAI_HTTP_CLIENT", "GOOGLE_GENAI_USE_VERTEXAI", "GOOGLE_GENAI_CLIENT_MODE",
                 "GOOGLE_GEMINI_BASE_URL", "GOOGLE_GENAI_API_VERSION"):
        monkeypatch.delenv(name, raising=False)

    fake_time = FakeTime()
    mocker.patch.object(tweet_summarizer, 'time', fake_time)
    mocker.patch.object(tweet_summarizer, '_gemini_blocked_until', 0.0)
    sdk_sleep = FakeSleep()
    mocker.patch.object(tenacity.nap, 'time', sdk_sleep)

    server = FakeGeminiServer(fake_time=fake_time)
    sdk_client = _make_sdk_client(server, client_retry_options=types.HttpRetryOptions(
        attempts=5, initial_delay=1.0, max_delay=2.0))
    mocker.patch.object(tweet_summarizer, 'client', sdk_client)
    return server, fake_time, sdk_sleep


def test_sdk_request_shape_and_success(sdk_gemini):
    """정상 응답: 모델·프롬프트·API 키가 요청에 실리고, 응답 텍스트를 그대로 돌려준다."""
    server, fake_time, sdk_sleep = sdk_gemini
    server.respond(_http(200, _ok_body("번역 결과")))

    assert tweet_summarizer.call_gemini_api("트윗 프롬프트") == "번역 결과"
    assert len(server.requests) == 1
    request = server.requests[0]
    assert request.url.path.endswith("/models/gemini-3.5-flash-lite:generateContent")
    assert request.headers["x-goog-api-key"] == DUMMY_API_KEY
    body = json.loads(request.content)
    assert body["contents"] == [{"parts": [{"text": "트윗 프롬프트"}], "role": "user"}]
    assert body["cacheControl"] == {"mode": "OFF"}
    assert server.read_timeouts == [170.0]
    assert server.server_timeout_headers == ["170"]
    assert fake_time.sleeps == [] and sdk_sleep.sleeps == []


def test_sdk_429_retry_info_from_real_exception_waits_server_delay(sdk_gemini):
    """현실적인 429 본문의 RetryInfo(28s) 를 SDK 가 올린 예외에서 읽어 28 + 1 초 기다린 뒤 재시도한다."""
    server, fake_time, sdk_sleep = sdk_gemini
    server.respond(_http(429, _quota_body("28s")), _http(200, _ok_body("번역 결과")))

    assert tweet_summarizer.call_gemini_api("prompt") == "번역 결과"
    assert fake_time.sleeps == [28 + tweet_summarizer.GEMINI_RETRY_DELAY_MARGIN]
    assert len(server.requests) == 2
    assert sdk_sleep.sleeps == []
    # 두 번째 요청은 29초를 기다린 뒤라 남은 141초만 기다린다
    assert server.read_timeouts == [170.0, 141.0]
    assert server.server_timeout_headers == ["170", "141"]


def test_sdk_429_fractional_retry_info(sdk_gemini):
    """retryDelay 가 소수("0.500s")여도 읽는다."""
    server, fake_time, sdk_sleep = sdk_gemini
    server.respond(_http(429, _quota_body("0.500s")), _http(200, _ok_body("번역 결과")))

    assert tweet_summarizer.call_gemini_api("prompt") == "번역 결과"
    assert fake_time.sleeps == [1.5]


def test_sdk_429_retry_info_too_long_gives_up(sdk_gemini):
    """일일 할당량 소진처럼 서버 권장 대기 시간이 60초를 넘으면 요청 1회 후 포기하고 쿨다운한다."""
    server, fake_time, sdk_sleep = sdk_gemini
    server.respond(_http(429, _quota_body("3600s")))

    assert tweet_summarizer.call_gemini_api("prompt") == tweet_summarizer.API_ERROR_TEXT
    assert len(server.requests) == 1
    assert fake_time.sleeps == [] and sdk_sleep.sleeps == []
    assert tweet_summarizer._gemini_blocked_until == fake_time.now + tweet_summarizer.GEMINI_COOLDOWN


@pytest.mark.parametrize("failure, expected_requests, expected_sleeps", [
    (_http(429, _quota_body()), 4, [10.0, 20.0, 40.0]),
    (_http(503, OVERLOADED_BODY), 4, [10.0, 20.0, 40.0]),
    (httpx2.ConnectError("[Errno 111] Connection refused"), 4, [10.0, 20.0, 40.0]),
    (httpx2.ReadError("[Errno 104] Connection reset by peer"), 4, [10.0, 20.0, 40.0]),
    (httpx2.RemoteProtocolError("Server disconnected without sending a response."), 4, [10.0, 20.0, 40.0]),
    (httpx2.ReadTimeout("The read operation timed out"), 1, []),
    (httpx2.ConnectTimeout("timed out"), 1, []),
    (_http(504, _error_body(504, "DEADLINE_EXCEEDED", "Deadline expired before operation could complete.")), 1, []),
], ids=["429", "503", "connect_error", "read_error", "remote_protocol_error", "read_timeout", "connect_timeout",
        "504"])
def test_sdk_sends_exactly_one_http_request_per_attempt(sdk_gemini, failure, expected_requests, expected_sleeps):
    """
    실패가 계속될 때 시도 한 번에 HTTP 요청은 정확히 1회다(SDK 자체 재시도가 꺼져 있음).
    클라이언트에 SDK 재시도(5회)를 켜 두었으므로, 요청별 설정이 이기지 않으면 요청 수가 늘어난다.
    재시도 대상은 4회 시도 후, 시간 초과·504 는 1회 후 포기하며 둘 다 쿨다운한다.
    """
    server, fake_time, sdk_sleep = sdk_gemini
    server.respond(failure)
    started_at = fake_time.now

    result = tweet_summarizer.call_gemini_api("prompt")

    assert result == tweet_summarizer.API_ERROR_TEXT
    assert len(server.requests) == expected_requests
    assert fake_time.sleeps == expected_sleeps
    assert sdk_sleep.sleeps == []
    assert fake_time.now - started_at <= tweet_summarizer.GEMINI_CALL_TIME_LIMIT
    assert tweet_summarizer._gemini_blocked_until == fake_time.now + tweet_summarizer.GEMINI_COOLDOWN

    # 쿨다운 동안에는 HTTP 요청을 보내지 않는다
    assert tweet_summarizer.call_gemini_api("next prompt") == tweet_summarizer.API_ERROR_TEXT
    assert len(server.requests) == expected_requests


@pytest.mark.parametrize("failure", [
    _http(429, _quota_body()),
    _http(503, OVERLOADED_BODY),
    httpx2.ConnectError("[Errno 111] Connection refused"),
    httpx2.RemoteProtocolError("Server disconnected without sending a response."),
], ids=["429", "503", "connect_error", "remote_protocol_error"])
def test_sdk_retryable_failure_then_success(sdk_gemini, failure):
    """재시도 대상 오류 두 번 뒤 성공하면 결과를 돌려주고 쿨다운하지 않는다. 대기는 이 함수만 한다."""
    server, fake_time, sdk_sleep = sdk_gemini
    server.respond(failure, failure, _http(200, _ok_body("번역 결과")))

    assert tweet_summarizer.call_gemini_api("prompt") == "번역 결과"
    assert len(server.requests) == 3
    assert fake_time.sleeps == [10.0, 20.0]
    assert sdk_sleep.sleeps == []
    assert server.read_timeouts == [170.0, 160.0, 140.0]
    assert tweet_summarizer._gemini_blocked_until == 0.0


@pytest.mark.parametrize("failure", [
    _http(400, _error_body(400, "INVALID_ARGUMENT", "Request contains an invalid argument.")),
    _http(500, _error_body(500, "INTERNAL", "An internal error has occurred.")),
    _http(408, _error_body(408, "REQUEST_TIMEOUT", "Request timeout.")),
    lambda: httpx2.Response(200, text="<html>not json</html>"),
], ids=["400", "500", "408", "unparsable_200"])
def test_sdk_other_errors_fail_without_retry_or_cooldown(sdk_gemini, failure):
    """그 밖의 오류는 요청 1회 후 재시도·쿨다운 없이 API_ERROR_TEXT. (408·500 은 SDK 기본 재시도 대상이다)"""
    server, fake_time, sdk_sleep = sdk_gemini
    server.respond(failure)

    assert tweet_summarizer.call_gemini_api("prompt") == tweet_summarizer.API_ERROR_TEXT
    assert len(server.requests) == 1
    assert fake_time.sleeps == [] and sdk_sleep.sleeps == []
    assert tweet_summarizer._gemini_blocked_until == 0.0


def test_sdk_timeout_header_and_transport_timeout_follow_remaining_time(sdk_gemini):
    """
    시도마다 SDK 에 넘긴 남은 시간(밀리초)이 실제 전송 계층의 timeout(초)과 X-Server-Timeout 헤더(초, 올림)로
    전달되고, 재시도할수록 줄어든다. 요청마다 서버가 5.5초씩 쓰는 경우.
    """
    server, fake_time, sdk_sleep = sdk_gemini
    server.seconds_per_request = 5.5
    server.respond(_http(503, OVERLOADED_BODY), _http(503, OVERLOADED_BODY), _http(200, _ok_body("번역 결과")))

    assert tweet_summarizer.call_gemini_api("prompt") == "번역 결과"
    # 170 -> 170 - 5.5 - 10 = 154.5 -> 154.5 - 5.5 - 20 = 129
    assert server.read_timeouts == [170.0, 154.5, 129.0]
    assert server.server_timeout_headers == ["170", "155", "129"]
    for request in server.requests:
        assert set(request.extensions["timeout"].values()) == {request.extensions["timeout"]["read"]}


def test_sdk_time_limit_reaches_transport_and_usage_matches_http_requests(sdk_gemini):
    """C-2·C-5: time_limit 이 전송 계층의 timeout 과 X-Server-Timeout 헤더까지 전달되고, usage 의 요청 수가 HTTP 요청 수와 같다."""
    server, fake_time, sdk_sleep = sdk_gemini
    server.respond(_http(503, OVERLOADED_BODY), _http(200, _ok_body("번역 결과")))
    usage = Counter()

    assert tweet_summarizer.call_gemini_api("prompt", time_limit=60, usage=usage) == "번역 결과"
    assert server.read_timeouts == [60.0, 50.0]
    assert server.server_timeout_headers == ["60", "50"]
    assert usage == Counter(calls=1, requests=len(server.requests), succeeded=1)


def test_sdk_timeout_is_rounded_down_to_milliseconds(sdk_gemini, mocker):
    """남은 시간을 밀리초로 내림해 넘긴다: 1.9999초 -> 1999ms -> 전송 계층 1.999초, 헤더 2초"""
    server, fake_time, sdk_sleep = sdk_gemini
    mocker.patch.object(tweet_summarizer, 'GEMINI_CALL_TIME_LIMIT', 1.9999)
    server.respond(_http(200, _ok_body("번역 결과")))

    assert tweet_summarizer.call_gemini_api("prompt") == "번역 결과"
    assert server.read_timeouts == [1.999]
    assert server.server_timeout_headers == ["2"]


def test_sdk_never_sends_request_without_timeout(sdk_gemini, mocker):
    """남은 시간이 1밀리초 미만이면 timeout 없이(무한 대기) 요청하지 않고 포기한다."""
    server, fake_time, sdk_sleep = sdk_gemini
    mocker.patch.object(tweet_summarizer, 'GEMINI_CALL_TIME_LIMIT', 0.0009)
    server.respond(_http(200, _ok_body("번역 결과")))

    assert tweet_summarizer.call_gemini_api("prompt") == tweet_summarizer.API_ERROR_TEXT
    assert server.requests == []


def test_sdk_slow_server_never_gets_unbounded_timeout(sdk_gemini):
    """
    서버가 매번 100초를 쓰고 연결을 끊으면: 모든 요청에 양수 timeout 이 붙고, 두 번째 요청은 남은 60초에서
    시간 초과로 끝나며, 전체 소요 시간이 호출당 한도(170초)를 넘지 않는다.
    """
    server, fake_time, sdk_sleep = sdk_gemini
    server.seconds_per_request = 100.0
    server.respond(httpx2.RemoteProtocolError("Server disconnected without sending a response."))
    started_at = fake_time.now

    assert tweet_summarizer.call_gemini_api("prompt") == tweet_summarizer.API_ERROR_TEXT
    assert all(timeout is not None and timeout > 0 for timeout in server.read_timeouts)
    assert all(header is not None for header in server.server_timeout_headers)
    # 170 -> 100초 사용 + 10초 대기 -> 남은 60초로 재시도 -> 60초 뒤 시간 초과 -> 포기
    assert server.read_timeouts == [170.0, 60.0]
    assert fake_time.sleeps == [10.0]
    assert fake_time.now - started_at == pytest.approx(tweet_summarizer.GEMINI_CALL_TIME_LIMIT)
    assert tweet_summarizer._gemini_blocked_until == fake_time.now + tweet_summarizer.GEMINI_COOLDOWN


@pytest.mark.parametrize("body", [
    {"promptFeedback": {"blockReason": "SAFETY"}},                                         # 프롬프트 차단: 후보 없음
    {"candidates": [{"finishReason": "SAFETY"}]},                                          # 후보에 내용 없음
    {"candidates": [{"content": {"role": "model", "parts": [{"functionCall": {"name": "f", "args": {}}}]},
                     "finishReason": "STOP"}]},                                             # 텍스트 파트 없음
    {"candidates": [{"content": {"role": "model", "parts": [{"text": "생각", "thought": True}]},
                     "finishReason": "STOP"}]},                                             # 생각(thought) 파트만 있음
], ids=["prompt_blocked", "candidate_without_content", "no_text_part", "thought_only"])
def test_sdk_response_without_text_returns_error_text(sdk_gemini, body, caplog):
    """SDK 가 response.text 로 None 을 돌려주는 응답이면 None 대신 API_ERROR_TEXT. 재시도·쿨다운 없음."""
    server, fake_time, sdk_sleep = sdk_gemini
    server.respond(_http(200, body))

    result = tweet_summarizer.call_gemini_api("prompt")

    assert result == tweet_summarizer.API_ERROR_TEXT
    assert len(server.requests) == 1
    assert fake_time.sleeps == []
    assert tweet_summarizer._gemini_blocked_until == 0.0
    assert "텍스트가 없습니다" in caplog.text


def test_sdk_does_not_follow_continuation(sdk_gemini):
    """응답이 CONTINUATION 으로 끝나도 SDK 가 후속 요청을 보내지 않는다(automatic_continuation=False)."""
    server, fake_time, sdk_sleep = sdk_gemini
    server.respond(_http(200, _ok_body("앞부분", finish_reason="CONTINUATION", continuationToken="YWJj")),
                   _http(200, _ok_body("뒷부분")))

    assert tweet_summarizer.call_gemini_api("prompt") == "앞부분"
    assert len(server.requests) == 1


@pytest.mark.parametrize("transport_error, expected_cls", [
    (httpx2.ReadTimeout("timed out"), httpx2.ReadTimeout),
    (httpx2.ConnectError("refused"), httpx2.ConnectError),
    (httpx2.RemoteProtocolError("closed"), httpx2.RemoteProtocolError),
])
def test_sdk_raises_transport_errors_unwrapped(monkeypatch, transport_error, expected_cls):
    """
    구현의 전제 확인: SDK 는 전송 계층 예외를 errors.APIError 등으로 감싸지 않고 그대로 올리며,
    구현의 분류(시간 초과 / 연결 오류)에 정확히 하나로 들어간다.
    """
    for name in ("GOOGLE_GENAI_HTTP_CLIENT", "GOOGLE_GENAI_USE_VERTEXAI", "GOOGLE_GENAI_CLIENT_MODE"):
        monkeypatch.delenv(name, raising=False)
    server = FakeGeminiServer()
    server.respond(transport_error)
    sdk_client = _make_sdk_client(server)

    with pytest.raises(expected_cls) as exc_info:
        sdk_client.models.generate_content(model=tweet_summarizer.GEMINI_MODEL, contents="prompt",
                                           config=tweet_summarizer._gemini_request_config(1000))
    assert type(exc_info.value) is expected_cls
    is_timeout = isinstance(exc_info.value, tweet_summarizer.GEMINI_TIMEOUT_ERRORS)
    is_connection = isinstance(exc_info.value, tweet_summarizer.GEMINI_CONNECTION_ERRORS)
    assert is_timeout != is_connection
    assert is_timeout == (expected_cls is httpx2.ReadTimeout)
    assert len(server.requests) == 1


def test_sdk_api_error_exposes_retry_info_in_details(monkeypatch):
    """구현의 전제 확인: SDK 가 429 응답에 올리는 예외는 ClientError 이고, details 에 응답 본문 JSON 전체가 들어 있다."""
    for name in ("GOOGLE_GENAI_HTTP_CLIENT", "GOOGLE_GENAI_USE_VERTEXAI", "GOOGLE_GENAI_CLIENT_MODE"):
        monkeypatch.delenv(name, raising=False)
    server = FakeGeminiServer()
    server.respond(_http(429, _quota_body("28s")))
    sdk_client = _make_sdk_client(server)

    with pytest.raises(errors.ClientError) as exc_info:
        sdk_client.models.generate_content(model=tweet_summarizer.GEMINI_MODEL, contents="prompt",
                                           config=tweet_summarizer._gemini_request_config(1000))
    assert exc_info.value.code == 429
    assert exc_info.value.details == _quota_body("28s")
    assert tweet_summarizer._get_server_retry_delay(exc_info.value) == 28.0


@pytest.mark.parametrize("failure", [
    _http(429, _quota_body("28s")),
    _http(400, _error_body(400, "INVALID_ARGUMENT", "API key not valid. Please pass a valid API key.")),
    _http(504, _error_body(504, "DEADLINE_EXCEEDED", "Deadline expired.")),
    httpx2.ConnectError("[Errno 111] Connection refused"),
    httpx2.ReadTimeout("The read operation timed out"),
], ids=["429", "400", "504", "connect_error", "read_timeout"])
def test_sdk_api_key_not_in_logs_or_result(sdk_gemini, caplog, failure):
    """오류 로그(예외 traceback 포함)와 반환값에 API 키가 섞여 나오지 않는다."""
    server, fake_time, sdk_sleep = sdk_gemini
    server.respond(failure)
    caplog.set_level("DEBUG")

    result = tweet_summarizer.call_gemini_api("prompt")

    # 키가 실제로 요청에 쓰였는지 먼저 확인 (검사가 의미 있도록)
    assert server.requests[0].headers["x-goog-api-key"] == DUMMY_API_KEY
    assert DUMMY_API_KEY not in result
    assert caplog.records, "오류 로그가 남아야 한다"
    assert DUMMY_API_KEY not in caplog.text
    for record in caplog.records:
        assert DUMMY_API_KEY not in record.getMessage()
        assert DUMMY_API_KEY not in (record.exc_text or "")


# ---------------------------------------------------------------------------
# 이어하기(재사용 + 사용자마다 저장) 회귀 테스트
#   - 실제 process_posts 를 쓰고 call_gemini_api 만 목 처리한다.
#   - GCS 는 업로드 시점의 로컬 파일 내용을 (날짜, 파일명) 키로 보관하는 메모리 기반 가짜로 대체한다.
#     (로컬 data/summarized_posts_agg.json 은 계속 덮어써지므로 업로드 시점의 내용을 잡아야 한다)
# ---------------------------------------------------------------------------

API_ERR = tweet_summarizer.API_ERROR_TEXT


def _long_text(tag):
    """250자 이상 원문 (번역 + 제목 + 요약 대상)"""
    return f"{tag} " + "word " * 60


def _mid_text(tag):
    """15자 이상 250자 미만 원문 (번역만 대상)"""
    return f"{tag} medium length post text"


def _make_post(tag, text, **extra):
    post = {"url": f"https://x.com/u/status/{tag}", "id": tag, "created_at": "2025-06-28T01:00:00.000Z", "text": text}
    post.update(extra)
    return post


def _kind_and_text(prompt):
    """프롬프트에서 (생성 필드, 원문) 을 구한다."""
    if prompt.startswith("Create a concise"):
        kind = 'title'
    elif prompt.startswith("Summarize"):
        kind = 'summary'
    else:
        assert prompt.startswith("Translate"), prompt[:40]
        kind = 'translated_text'
    text = prompt.split("\n---\n", 1)[1].rsplit("\n---", 1)[0]
    return kind, text


def _gen(kind, text):
    """가짜 Gemini 가 만드는 값 (필드·원문마다 고유)"""
    return f"{kind}<{text[:12]}>"


AGG_FILE = 'summarized_posts_agg.json'


class FakeGcs:
    """
    (날짜, 파일명) -> JSON 문자열(읽을 수 없는 내용을 흉내 낼 때만 bytes)을 보관하는 메모리 기반 가짜 GCS.
    파일마다 쓸 때 1씩 오르는 generation 을 세고, 파일이 없으면 generation 은 0 이다.
    - upload: upload_local_file_to_gcs 대역. 업로드 시점의 로컬 파일 내용을 조건 없이 보관한다.
    - download_bytes: download_bytes_with_generation 대역
    - upload_bytes: upload_bytes_if_generation_match 대역. 지금 generation 이 조건과 다르면 GcsGenerationConflict 를 올린다.
    before_save[n] 에 함수를 넣으면 n 번째(1부터) 조건부 저장 직전에 부른다. put·put_raw 로 "다른 실행의 쓰기"를 끼워 넣는다.
    """

    def __init__(self):
        self.store = {}
        self.generations = {}
        self.uploads = []      # (날짜, 파일명, 내용) 업로드 순서 (충돌로 올라가지 않은 것은 빠짐)
        self.downloads = []    # (날짜, 파일명)
        self.saves = []        # 조건부 저장 시도: (조건 generation, 새 generation 또는 충돌이면 None)
        self.before_save = {}

    def patch(self, mocker):
        """
        요약기가 쓰는 GCS 함수를 이 가짜로 바꾼다. 누적 파일을 로컬에 내려받던 download_gcs_to_local 은 바꾸지 않으므로,
        요약기가 부르면 안전장치(tests/conftest.py)가 막아 그 테스트가 실패한다.
        """
        mocker.patch.object(tweet_summarizer.gcs_download_json, 'download_bytes_with_generation',
                            side_effect=self.download_bytes)
        mocker.patch.object(tweet_summarizer.gcs_upload_json, 'upload_bytes_if_generation_match',
                            side_effect=self.upload_bytes)
        mocker.patch.object(tweet_summarizer.gcs_upload_json, 'upload_local_file_to_gcs', side_effect=self.upload)

    def put(self, date_str, file_name, content):
        self.put_raw(date_str, file_name, json.dumps(content, ensure_ascii=False))

    def put_raw(self, date_str, file_name, raw):
        self.store[(date_str, file_name)] = raw
        self.generations[(date_str, file_name)] = self.generations.get((date_str, file_name), 0) + 1

    def get(self, date_str, file_name):
        return json.loads(self.store[(date_str, file_name)])

    def generation(self, date_str, file_name):
        return self.generations[(date_str, file_name)] if (date_str, file_name) in self.store else 0

    def download_bytes(self, file_name, date_str=None, **kwargs):
        self.downloads.append((date_str, file_name))
        if (date_str, file_name) not in self.store:
            return None, 0
        raw = self.store[(date_str, file_name)]
        return raw if isinstance(raw, bytes) else raw.encode('utf-8'), self.generation(date_str, file_name)

    def upload(self, local_file_path, date_str=None, **kwargs):
        file_name = os.path.basename(local_file_path)
        with open(local_file_path, 'r', encoding='utf-8') as f:
            raw = f.read()
        self.put_raw(date_str, file_name, raw)
        self.uploads.append((date_str, file_name, json.loads(raw)))
        return 0

    def upload_bytes(self, content, file_name, generation, date_str=None, **kwargs):
        interfere = self.before_save.get(len(self.saves) + 1)
        if interfere is not None:
            interfere()
        if generation != self.generation(date_str, file_name):
            self.saves.append((generation, None))
            raise tweet_summarizer.gcs_upload_json.GcsGenerationConflict(f"{date_str}/{file_name}")
        raw = content.decode('utf-8')
        self.put_raw(date_str, file_name, raw)
        self.uploads.append((date_str, file_name, json.loads(raw)))
        self.saves.append((generation, self.generation(date_str, file_name)))
        return self.generation(date_str, file_name)

    def agg_uploads(self):
        return [content for _, name, content in self.uploads if name == AGG_FILE]


class FakeGemini:
    """
    call_gemini_api 대역. 호출을 (필드, 원문) 으로 기록하고, 받은 프롬프트 원문은 prompts 에 같은 순서로 기록한다.
    interrupt_on 원문을 만나면 KeyboardInterrupt 를 던진다.
    """

    def __init__(self):
        self.calls = []
        self.prompts = []
        self.interrupt_on = None

    def __call__(self, prompt):
        kind, text = _kind_and_text(prompt)
        if self.interrupt_on is not None and text == self.interrupt_on:
            raise KeyboardInterrupt()
        self.calls.append((kind, text))
        self.prompts.append(prompt)
        return _gen(kind, text)


class ResumeEnv:
    def __init__(self, data_dir, gcs, gemini):
        self.data_dir = data_dir
        self.gcs = gcs
        self.gemini = gemini

    def write_user(self, user, posts):
        (self.data_dir / f"{user}_posts.json").write_text(json.dumps({"data": posts}, ensure_ascii=False),
                                                          encoding='utf-8')

    def local_json(self, file_name):
        return json.loads((self.data_dir / file_name).read_text(encoding='utf-8'))


@pytest.fixture
def resume_env(tmp_path, mocker):
    """임시 디렉토리 + 메모리 기반 가짜 GCS + 가짜 Gemini. 실제 process_posts 를 쓴다."""
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    mocker.patch.object(tweet_summarizer, 'pjt_home_path', str(tmp_path))
    gcs = FakeGcs()
    gemini = FakeGemini()
    gcs.patch(mocker)
    mocker.patch.object(tweet_summarizer, 'call_gemini_api', side_effect=gemini)
    return ResumeEnv(data_dir, gcs, gemini)


def _expected_long(post):
    """250자 이상 게시물이 요약된 모습"""
    expected = dict(post)
    expected['translated_text'] = _gen('translated_text', post['text'])
    expected['title'] = _gen('title', post['text'])
    expected['summary'] = _gen('summary', post['text'])
    return expected


def _expected_mid(post):
    expected = dict(post)
    expected['translated_text'] = _gen('translated_text', post['text'])
    return expected


def _summarized_long(tag, **override):
    """이미 요약된 250자 이상 게시물 (누적 파일에 들어 있는 모습)"""
    post = _expected_long(_make_post(tag, _long_text(tag)))
    post.update(override)
    return post


def _urls(posts):
    return [p['url'] for p in posts]


# --- 중단 후 이어하기 ---

def _setup_two_users(env):
    users = {
        'u1': [_make_post('1a', _long_text('1a')), _make_post('1b', _mid_text('1b'))],
        'u2': [_make_post('2a', _long_text('2a')), _make_post('2b', _mid_text('2b'))],
    }
    for user, posts in users.items():
        env.write_user(user, posts)
    return users


def test_interrupt_in_second_user_keeps_first_user_in_gcs_and_resume_calls_only_remaining(resume_env):
    """
    두 번째 사용자 처리 중 BaseException(KeyboardInterrupt)으로 끊겨도 GCS 누적에 첫 번째 사용자의 결과가 남고,
    다시 실행하면 남은 게시물에 대해서만 Gemini 를 부르며, 같은 입력으로 한 번 더 실행하면 호출이 0회이다.
    """
    env = resume_env
    users = _setup_two_users(env)
    env.gemini.interrupt_on = users['u2'][1]['text']  # u2 의 두 번째 게시물을 처리하는 도중 끊김

    with pytest.raises(KeyboardInterrupt):
        tweet_summarizer.main(BASE_YMD, gcs_mode=True, tweet_usernames=['u1', 'u2'])

    # 끊긴 시점의 GCS 누적 = 첫 번째 사용자의 결과 (업로드 시점 내용 기준)
    agg_in_gcs = env.gcs.get(BASE_YMD, 'summarized_posts_agg.json')
    assert agg_in_gcs == [_expected_long(users['u1'][0]), _expected_mid(users['u1'][1])]
    assert not (env.data_dir / 'summarized_posts.json').exists(), "끊겼으므로 최종 파일은 만들어지면 안 된다"

    # 다시 실행 -> 끊기기 전 완료한 사용자(u1)는 호출하지 않는다.
    # (처리 도중 끊긴 u2 는 저장 단위가 사용자이므로 u2 의 게시물을 처음부터 다시 처리한다)
    env.gemini.interrupt_on = None
    env.gemini.calls.clear()
    tweet_summarizer.main(BASE_YMD, gcs_mode=True, tweet_usernames=['u1', 'u2'])

    assert env.gemini.calls == [
        ('translated_text', users['u2'][0]['text']), ('title', users['u2'][0]['text']),
        ('summary', users['u2'][0]['text']), ('translated_text', users['u2'][1]['text'])]
    resumed_agg = env.gcs.get(BASE_YMD, 'summarized_posts_agg.json')
    assert resumed_agg == [_expected_long(users['u1'][0]), _expected_mid(users['u1'][1]),
                           _expected_long(users['u2'][0]), _expected_mid(users['u2'][1])]
    assert _urls(env.local_json('summarized_posts.json')) == _urls(resumed_agg)

    # 같은 입력으로 한 번 더 -> Gemini 호출 0회, 결과 동일
    env.gemini.calls.clear()
    tweet_summarizer.main(BASE_YMD, gcs_mode=True, tweet_usernames=['u1', 'u2'])
    assert env.gemini.calls == []
    assert env.gcs.get(BASE_YMD, 'summarized_posts_agg.json') == resumed_agg


def test_resumed_result_equals_uninterrupted_result(resume_env):
    """중단했다가 이어서 한 최종 누적 파일은 한 번에 끝까지 한 결과와 구성·순서가 같다."""
    env = resume_env
    users = _setup_two_users(env)

    tweet_summarizer.main(BASE_YMD, gcs_mode=True, tweet_usernames=['u1', 'u2'])
    uninterrupted_agg = env.gcs.get(BASE_YMD, 'summarized_posts_agg.json')
    uninterrupted_posts = env.local_json('summarized_posts.json')

    env.gcs.store.clear()
    (env.data_dir / 'summarized_posts.json').unlink()   # 첫 실행의 파일로 통과하지 않게 지운다
    env.gemini.interrupt_on = users['u2'][0]['text']
    with pytest.raises(KeyboardInterrupt):
        tweet_summarizer.main(BASE_YMD, gcs_mode=True, tweet_usernames=['u1', 'u2'])
    env.gemini.interrupt_on = None
    tweet_summarizer.main(BASE_YMD, gcs_mode=True, tweet_usernames=['u1', 'u2'])

    assert env.gcs.get(BASE_YMD, 'summarized_posts_agg.json') == uninterrupted_agg
    assert env.local_json('summarized_posts.json') == uninterrupted_posts


def test_agg_saved_after_each_user_with_processed_posts_only(resume_env):
    """
    누적 파일은 처리한 게시물이 1건 이상인 사용자마다 올라간다. 수집 파일이 없거나 게시물이 0건인 사용자는 올리지 않고,
    각 업로드 내용은 (지금까지 처리한 게시물 + 시작할 때 받은 당일 누적) 이며 summarized_posts.json 을 쓰기 전에 올라간다.
    """
    env = resume_env
    old_post = _summarized_long('old')
    env.gcs.put(BASE_YMD, 'summarized_posts_agg.json', [old_post])
    p1 = _make_post('1a', _long_text('1a'))
    p3 = _make_post('3a', _mid_text('3a'))
    env.write_user('u1', [p1])
    env.write_user('u_empty', [])
    # u_missing 은 수집 파일 없음
    env.write_user('u3', [p3])
    mail_file_at_save = []   # 누적 파일을 저장할 때마다 메일용 파일이 이미 있었는지
    env.gcs.before_save = {n: lambda: mail_file_at_save.append((env.data_dir / 'summarized_posts.json').exists())
                           for n in (1, 2)}

    tweet_summarizer.main(BASE_YMD, gcs_mode=True, tweet_usernames=['u1', 'u_empty', 'u_missing', 'u3'])

    aggs = env.gcs.agg_uploads()
    assert aggs == [[_expected_long(p1), old_post],
                    [_expected_long(p1), _expected_mid(p3), old_post]]
    names = [(date_str, name) for date_str, name, _ in env.gcs.uploads]
    # 올라가는 것은 누적 파일뿐이고(summarized_posts.json 은 올리지 않는다), 모두 메일용 파일을 쓰기 전이다.
    assert names == [(BASE_YMD, 'summarized_posts_agg.json')] * 2
    assert mail_file_at_save == [False, False]


def test_no_agg_upload_when_no_user_has_posts(resume_env):
    """처리한 게시물이 하나도 없으면 누적 파일을 올리지 않는다 (기존 누적을 빈 목록으로 덮어쓰지 않는다)."""
    env = resume_env
    env.gcs.put(BASE_YMD, 'summarized_posts_agg.json', [_summarized_long('old')])
    env.write_user('u_empty', [])

    tweet_summarizer.main(BASE_YMD, gcs_mode=True, tweet_usernames=['u_empty', 'u_missing'])

    assert env.gcs.agg_uploads() == []
    assert env.gcs.get(BASE_YMD, 'summarized_posts_agg.json') == [_summarized_long('old')]


def test_prev_agg_read_does_not_write_local_agg_file(resume_env):
    """
    당일·전일 누적은 메모리로만 읽는다: 처리한 게시물이 없으면 로컬 누적 파일이 생기지 않고, 있으면 로컬 파일과 당일 경로로
    올라가는 누적이 모두 전일 내용이 아니라 당일 누적(+이번 처리분)이다.
    """
    env = resume_env
    today_old = _summarized_long('today_old')
    prev_only = _summarized_long('prev_only')
    env.gcs.put(BASE_YMD, 'summarized_posts_agg.json', [today_old])
    env.gcs.put(PREV_YMD, 'summarized_posts_agg.json', [prev_only])

    tweet_summarizer.main(BASE_YMD, gcs_mode=True, tweet_usernames=['u_missing'])

    assert env.gcs.downloads == [(BASE_YMD, AGG_FILE), (PREV_YMD, AGG_FILE)]
    assert not (env.data_dir / 'summarized_posts_agg.json').exists()

    p1 = _make_post('1a', _mid_text('1a'))
    env.write_user('u1', [p1])

    tweet_summarizer.main(BASE_YMD, gcs_mode=True, tweet_usernames=['u1'])

    assert env.gcs.get(BASE_YMD, 'summarized_posts_agg.json') == [_expected_mid(p1), today_old]
    assert env.local_json('summarized_posts_agg.json') == [_expected_mid(p1), today_old]
    assert env.gcs.get(PREV_YMD, 'summarized_posts_agg.json') == [prev_only], "전일 파일은 건드리지 않는다"
    assert all(date_str == BASE_YMD for date_str, _, _ in env.gcs.uploads)


def test_final_agg_order_and_dedup_matches_old_logic(resume_env):
    """최종 누적 = 이번 처리분(사용자 순서) + 기존 당일 누적, url 중복은 앞쪽(이번 처리분) 유지, url 없는 항목은 그대로 유지."""
    env = resume_env
    old_same_url = _summarized_long('1a', title="옛 제목")
    old_other = _summarized_long('old')
    no_url_old = {"id": "nourl", "text": "x"}
    env.gcs.put(BASE_YMD, 'summarized_posts_agg.json', [old_same_url, no_url_old, old_other])
    # 원문이 달라진 같은 url -> 재요약되어 이번 결과가 남는다
    p1 = _make_post('1a', _long_text('1a') + " edited")
    p2 = _make_post('2a', _mid_text('2a'))
    env.write_user('u1', [p1])
    env.write_user('u2', [p2])

    tweet_summarizer.main(BASE_YMD, gcs_mode=True, tweet_usernames=['u1', 'u2'])

    assert env.gcs.get(BASE_YMD, 'summarized_posts_agg.json') == [
        _expected_long(p1), _expected_mid(p2), no_url_old, old_other]


@pytest.mark.parametrize("raw", ["{not json", '{"a": 1}', '[1, 2]', '"text"'],
                         ids=["json_error", "dict", "list_of_non_dict", "str"])
def test_broken_today_agg_aborts_without_overwriting(resume_env, raw):
    """당일 누적 파일이 깨졌으면(JSON 오류, dict 의 list 가 아님) 아무것도 올리지 않고 SystemExit 한다."""
    env = resume_env
    env.gcs.put_raw(BASE_YMD, 'summarized_posts_agg.json', raw)
    env.write_user('u1', [_make_post('1a', _long_text('1a'))])

    with pytest.raises(SystemExit) as exc_info:
        tweet_summarizer.main(BASE_YMD, gcs_mode=True, tweet_usernames=['u1'])

    assert exc_info.value.code == 1
    assert env.gcs.uploads == []
    assert env.gcs.store[(BASE_YMD, 'summarized_posts_agg.json')] == raw
    assert env.gemini.calls == [], "누적 파일 확인 전에는 요약을 시작하면 안 된다"


def test_gcs_mode_false_uses_no_gcs_and_writes_only_summarized_posts(resume_env):
    """gcs_mode=False 이면 GCS 다운로드·업로드를 하지 않고 summarized_posts.json 만 쓴다 (재사용도 없다)."""
    env = resume_env
    env.gcs.put(BASE_YMD, 'summarized_posts_agg.json', [_summarized_long('1a')])  # 있어도 쓰지 않는다
    p1 = _make_post('1a', _long_text('1a'))
    env.write_user('u1', [p1])

    tweet_summarizer.main(BASE_YMD, gcs_mode=False, tweet_usernames=['u1'])

    assert env.gcs.downloads == []
    assert env.gcs.uploads == []
    assert env.local_json('summarized_posts.json') == [_expected_long(p1)]
    assert not (env.data_dir / 'summarized_posts_agg.json').exists()
    assert len(env.gemini.calls) == 3


# --- [중복] 태그 ---

def test_dup_tag_only_in_summarized_posts_not_in_agg_and_not_nested_on_reruns(resume_env, caplog):
    """
    전일 누적에만 있던 게시물을 재사용하면 summarized_posts.json 에는 [중복] 태그가 붙고(title 이 있으면 title,
    없으면 translated_text) 누적 파일에는 붙지 않는다. 여러 번 실행해도 태그가 중첩되지 않는다.
    """
    env = resume_env
    prev_long = _summarized_long('1a')
    prev_mid = _expected_mid(_make_post('1b', _mid_text('1b')))
    env.gcs.put(PREV_YMD, 'summarized_posts_agg.json', [prev_long, prev_mid])
    new_post = _make_post('1c', _mid_text('1c'))
    env.write_user('u1', [_make_post('1a', _long_text('1a')), _make_post('1b', _mid_text('1b')), new_post])

    for run in range(3):
        env.gemini.calls.clear()
        (env.data_dir / 'summarized_posts.json').unlink(missing_ok=True)   # 앞 실행의 파일로 통과하지 않게
        tweet_summarizer.main(BASE_YMD, gcs_mode=True, tweet_usernames=['u1'])

        # 재사용한 게시물은 Gemini 를 부르지 않고, 새 게시물 1건(번역 1회)만 첫 실행에서 처리한다 (이후엔 당일 누적에서 재사용)
        assert env.gemini.calls == ([('translated_text', new_post['text'])] if run == 0 else [])

        posts = {p['url']: p for p in env.local_json('summarized_posts.json')}
        assert posts[prev_long['url']]['title'] == f"[중복] {prev_long['title']}"
        assert posts[prev_long['url']]['translated_text'] == prev_long['translated_text']
        assert posts[prev_mid['url']]['translated_text'] == f"[중복] {prev_mid['translated_text']}"
        # 전일 누적에 없는 게시물에는 태그가 없다 (당일 누적에서 재사용한 두 번째 실행 이후에도)
        assert posts[new_post['url']]['translated_text'] == _gen('translated_text', new_post['text'])
        # 메일용 파일은 GCS 에 올리지 않는다
        assert (BASE_YMD, 'summarized_posts.json') not in env.gcs.store

        agg_text = env.gcs.store[(BASE_YMD, 'summarized_posts_agg.json')]
        assert "[중복]" not in agg_text, f"누적 파일에 태그가 들어갔다 (실행 {run + 1}회차)"
        assert "[중복] [중복]" not in (env.data_dir / 'summarized_posts.json').read_text(encoding='utf-8')

    assert env.gcs.get(PREV_YMD, 'summarized_posts_agg.json') == [prev_long, prev_mid], "전일 파일은 건드리지 않는다"


def test_no_dup_tag_and_warning_when_prev_agg_missing_even_if_today_agg_exists(resume_env, caplog):
    """전일 누적이 없으면 당일 누적에 있는 게시물이라도 태그를 붙이지 않고, 경고 로그만 남긴다."""
    env = resume_env
    today_post = _summarized_long('1a')
    env.gcs.put(BASE_YMD, 'summarized_posts_agg.json', [today_post])
    env.write_user('u1', [_make_post('1a', _long_text('1a'))])
    caplog.set_level("INFO")

    tweet_summarizer.main(BASE_YMD, gcs_mode=True, tweet_usernames=['u1'])

    assert env.gemini.calls == []
    posts = env.local_json('summarized_posts.json')
    assert posts[0]['title'] == today_post['title']
    assert any(r.levelname == "WARNING" and "전일자 중복 체크를 건너뜁니다" in r.getMessage() for r in caplog.records)


# --- 메일용 파일(summarized_posts.json)은 작업 폴더에만 쓴다 ---

def test_gcs_mode_does_not_upload_mail_file(resume_env):
    """
    summarized_posts.json 은 작업 폴더에만 쓰는 메일용 산출물이라 GCS 에 올리지 않는다. 올라가는 것은 당일 누적뿐이고,
    GCS 에 이미 있는 당일 summarized_posts.json 은 그대로다. 작업 폴더의 파일에는 [중복] 태그가 붙어 있다.
    """
    env = resume_env
    prev_post = _summarized_long('1a')
    env.gcs.put(PREV_YMD, AGG_FILE, [prev_post])
    old_mail = '[{"url": "old mail file in gcs"}]'
    env.gcs.put_raw(BASE_YMD, 'summarized_posts.json', old_mail)
    new_post = _make_post('1b', _mid_text('1b'))
    env.write_user('u1', [_make_post('1a', _long_text('1a')), new_post])

    tweet_summarizer.main(BASE_YMD, gcs_mode=True, tweet_usernames=['u1'])

    assert [(date_str, name) for date_str, name, _ in env.gcs.uploads] == [(BASE_YMD, AGG_FILE)]
    assert env.gcs.store[(BASE_YMD, 'summarized_posts.json')] == old_mail
    assert env.local_json('summarized_posts.json') == [
        dict(prev_post, title=f"[중복] {prev_post['title']}"), _expected_mid(new_post)]


@pytest.mark.parametrize("has_posts", [True, False], ids=["posts", "no_posts"])
@pytest.mark.parametrize("has_prev_agg", [True, False], ids=["prev_agg", "no_prev_agg"])
def test_mail_file_is_written_before_and_after_tagging_and_never_uploaded(resume_env, monkeypatch, has_posts, has_prev_agg):
    """
    메일용 파일은 태그를 붙이기 전과 뒤에 한 번씩 작업 폴더에 쓴다. 처리한 글이 0건이거나 전일 누적이 없어도 마찬가지이고,
    어느 경우에도 GCS 업로드 함수로 넘어가지 않는다 (파일 업로드·내용 업로드 모두).
    """
    env = resume_env
    prev_post = _summarized_long('1a')
    if has_prev_agg:
        env.gcs.put(PREV_YMD, AGG_FILE, [prev_post])
    env.write_user('u1', [_make_post('1a', _long_text('1a'))] if has_posts else [])
    written = []   # 메일용 파일에 쓴 내용 (쓴 순서대로)
    real_dump = json.dump

    def spy_dump(obj, f, **kwargs):
        if f.name == str(env.data_dir / 'summarized_posts.json'):
            written.append(json.loads(json.dumps(obj)))
        return real_dump(obj, f, **kwargs)

    monkeypatch.setattr(tweet_summarizer.json, 'dump', spy_dump)

    tweet_summarizer.main(BASE_YMD, gcs_mode=True, tweet_usernames=['u1'])

    before_tag = [prev_post] if has_posts else []
    tagged = [dict(prev_post, title=f"[중복] {prev_post['title']}")] if has_posts and has_prev_agg else before_tag
    assert written == [before_tag, tagged]
    assert env.local_json('summarized_posts.json') == tagged
    assert [name for _, name, _ in env.gcs.uploads] == ([AGG_FILE] if has_posts else [])


def test_gcs_mode_false_still_writes_mail_file_locally(resume_env):
    """gcs_mode=False 에서도 메일용 파일은 작업 폴더에 쓴다. 누적을 읽지 않으므로 [중복] 태그는 없고 GCS 에 닿지 않는다."""
    env = resume_env
    env.gcs.put(PREV_YMD, AGG_FILE, [_summarized_long('1a')])
    p1 = _make_post('1a', _long_text('1a'))
    env.write_user('u1', [p1])

    tweet_summarizer.main(BASE_YMD, gcs_mode=False, tweet_usernames=['u1'])

    assert env.local_json('summarized_posts.json') == [_expected_long(p1)]
    assert env.gcs.downloads == [] and env.gcs.saves == [] and env.gcs.uploads == []


# --- 재사용 조건 (main 경유) ---

def test_today_agg_takes_priority_over_prev_agg_for_same_url(resume_env):
    """같은 URL 이 당일·전일 누적에 모두 있으면 당일 것을 재사용한다."""
    env = resume_env
    env.gcs.put(BASE_YMD, 'summarized_posts_agg.json', [_summarized_long('1a', title="당일 제목")])
    env.gcs.put(PREV_YMD, 'summarized_posts_agg.json', [_summarized_long('1a', title="전일 제목")])
    env.write_user('u1', [_make_post('1a', _long_text('1a'))])

    tweet_summarizer.main(BASE_YMD, gcs_mode=True, tweet_usernames=['u1'])

    assert env.gemini.calls == []
    assert env.gcs.get(BASE_YMD, 'summarized_posts_agg.json')[0]['title'] == "당일 제목"


def test_prev_agg_used_when_today_agg_has_no_such_url(resume_env):
    env = resume_env
    env.gcs.put(BASE_YMD, 'summarized_posts_agg.json', [_summarized_long('other')])
    env.gcs.put(PREV_YMD, 'summarized_posts_agg.json', [_summarized_long('1a', title="전일 제목")])
    env.write_user('u1', [_make_post('1a', _long_text('1a'))])

    tweet_summarizer.main(BASE_YMD, gcs_mode=True, tweet_usernames=['u1'])

    assert env.gemini.calls == []
    assert env.gcs.get(BASE_YMD, 'summarized_posts_agg.json')[0]['title'] == "전일 제목"


def test_same_url_in_later_user_reuses_result_within_same_run(resume_env):
    """같은 실행 안에서 같은 URL 이 다른 사용자 파일에 다시 나오면 앞에서 처리한 결과를 재사용한다."""
    env = resume_env
    shared = _make_post('9a', _long_text('9a'))
    env.write_user('u1', [shared])
    env.write_user('u2', [dict(shared)])

    tweet_summarizer.main(BASE_YMD, gcs_mode=True, tweet_usernames=['u1', 'u2'])

    assert len(env.gemini.calls) == 3  # u1 에서만 호출
    agg = env.gcs.get(BASE_YMD, 'summarized_posts_agg.json')
    assert agg == [_expected_long(shared)], "누적에는 url 당 1건"
    assert env.local_json('summarized_posts.json') == [_expected_long(shared), _expected_long(shared)]


def test_summary_stats_log(resume_env, caplog):
    """실행 끝에 처리 게시물·Gemini 호출·재사용 게시물·일부 필드만 재사용·한국어 원문(번역 생략) 집계를 항목별 INFO 로그 5개로 남긴다."""
    env = resume_env
    # 1a: 전부 재사용, 1b: title 만 API 오류 -> 일부 재사용(호출 1회), 1c: 신규 짧은 글(호출 1회), 1d: 15자 미만(호출 0회),
    # 1e: 한국어 짧은 글(번역 생략, 호출 0회)
    env.gcs.put(BASE_YMD, 'summarized_posts_agg.json',
                [_summarized_long('1a'), _summarized_long('1b', title=API_ERR)])
    env.write_user('u1', [_make_post('1a', _long_text('1a')), _make_post('1b', _long_text('1b')),
                          _make_post('1c', _mid_text('1c')), _make_post('1d', "tiny"), _make_post('1e', KO_MID)])
    caplog.set_level("INFO")

    tweet_summarizer.main(BASE_YMD, gcs_mode=True, tweet_usernames=['u1'])

    records = [r for r in caplog.records if "Tweet 요약 집계" in r.getMessage()]
    assert [r.getMessage() for r in records] == [
        "Tweet 요약 집계 - 처리 게시물: 5건",
        "Tweet 요약 집계 - Gemini 호출: 2회",
        "Tweet 요약 집계 - 재사용 게시물: 1건",
        "Tweet 요약 집계 - 일부 필드만 재사용: 1건",
        "Tweet 요약 집계 - 한국어 원문(번역 생략): 1건",
    ]
    assert all(r.levelname == "INFO" for r in records)


# --- 재사용 조건 경계 (process_posts 직접 호출) ---

@pytest.fixture
def pp_env(tmp_path, mocker):
    """process_posts 를 직접 부르기 위한 환경: 가짜 Gemini + 수집 파일 작성 도우미"""
    gemini = FakeGemini()
    mocker.patch.object(tweet_summarizer, 'call_gemini_api', side_effect=gemini)

    def run(posts, reuse_posts):
        input_filename = tmp_path / "x_posts.json"
        input_filename.write_text(json.dumps({"data": posts}, ensure_ascii=False), encoding='utf-8')
        out, stats = [], Counter()
        tweet_summarizer.process_posts(str(input_filename), out, reuse_posts, stats)
        return out, stats

    return gemini, run


def test_process_posts_reuses_all_fields_and_keeps_new_metadata(pp_env):
    """원문이 같으면 필요한 필드를 모두 재사용한다. 수집 파일의 다른 값(좋아요 수 등)은 이번 수집 값을 쓴다."""
    gemini, run = pp_env
    cached = _summarized_long('1a', likes=1)
    new_post = _make_post('1a', _long_text('1a'), likes=99)

    out, stats = run([new_post], {cached['url']: cached})

    assert gemini.calls == []
    assert out == [dict(new_post, translated_text=cached['translated_text'], title=cached['title'],
                        summary=cached['summary'])]
    assert out[0]['likes'] == 99
    assert stats['reused_posts'] == 1 and stats['partially_reused_posts'] == 0 and stats['gemini_calls'] == 0


IMG_A = "https://pbs.twimg.com/media/AbC?format=jpg&name=large"
IMG_B = "https://pbs.twimg.com/media/XyZ?format=png&name=large"


def test_process_posts_new_post_keeps_image_urls(pp_env):
    """재사용 후보가 없는 새 게시물은 요약 후에도 수집한 image_urls 를 그대로 가진다."""
    gemini, run = pp_env
    new_post = _make_post('1a', _long_text('1a'), image_urls=[IMG_A, IMG_B])

    out, stats = run([new_post], {})

    assert [kind for kind, _ in gemini.calls] == ['translated_text', 'title', 'summary']
    assert out == [_expected_long(new_post)]
    assert out[0]['image_urls'] == [IMG_A, IMG_B]


@pytest.mark.parametrize("cached_extra", [{}, {'image_urls': []}, {'image_urls': ["https://pbs.twimg.com/media/Old?name=large"]}],
                         ids=["candidate_without_key", "candidate_empty", "candidate_other_value"])
def test_process_posts_reused_post_uses_new_image_urls(pp_env, cached_extra):
    """기존 결과를 재사용해도 image_urls 는 후보 값이 아니라 이번에 수집한 값이다. Gemini 호출은 0 이다."""
    gemini, run = pp_env
    cached = _summarized_long('1a', **cached_extra)
    new_post = _make_post('1a', _long_text('1a'), image_urls=[IMG_A, IMG_B])

    out, stats = run([new_post], {cached['url']: cached})

    assert gemini.calls == []
    assert out == [dict(new_post, translated_text=cached['translated_text'], title=cached['title'],
                        summary=cached['summary'])]
    assert out[0]['image_urls'] == [IMG_A, IMG_B]
    assert stats['reused_posts'] == 1 and stats['gemini_calls'] == 0


def test_process_posts_reused_post_with_empty_new_image_urls_overrides_cached(pp_env):
    """이번에 수집한 image_urls 가 [] 이면 후보에 사진이 있었어도 [] 가 남는다."""
    gemini, run = pp_env
    cached = _summarized_long('1a', image_urls=[IMG_A])
    new_post = _make_post('1a', _long_text('1a'), image_urls=[])

    out, stats = run([new_post], {cached['url']: cached})

    assert gemini.calls == []
    assert out[0]['image_urls'] == []


def test_process_posts_post_without_image_urls_key_is_processed_and_key_not_created(pp_env):
    """image_urls 키가 없는 과거 수집 결과도 오류 없이 처리하고, 요약기가 키를 새로 만들지 않는다."""
    gemini, run = pp_env
    long_post = _make_post('1a', _long_text('1a'))
    mid_post = _make_post('1b', _mid_text('1b'))
    tiny_post = _make_post('1c', "tiny")
    cached = _summarized_long('1d', image_urls=[IMG_A])
    reused_post = _make_post('1d', _long_text('1d'))

    out, stats = run([long_post, mid_post, tiny_post, reused_post], {cached['url']: cached})

    assert len(out) == 4
    assert all('image_urls' not in post for post in out)
    assert out[0] == _expected_long(long_post)
    assert out[1] == _expected_mid(mid_post)
    assert out[2] == tiny_post
    assert [kind for kind, _ in gemini.calls] == ['translated_text', 'title', 'summary', 'translated_text']


def test_process_posts_reuses_when_only_image_urls_differ(pp_env):
    """image_urls 가 달라도 text 가 같으면 재사용한다. 재사용 판정은 url 과 text 만 본다."""
    gemini, run = pp_env
    cached = _summarized_long('1a', image_urls=[IMG_A])
    new_post = _make_post('1a', _long_text('1a'), image_urls=[IMG_B])

    out, stats = run([new_post], {cached['url']: cached})

    assert gemini.calls == []
    assert stats['reused_posts'] == 1 and stats['partially_reused_posts'] == 0
    assert out[0]['image_urls'] == [IMG_B]
    assert out[0]['title'] == cached['title'] and out[0]['summary'] == cached['summary']


def test_process_posts_text_changed_resummarizes_everything(pp_env):
    """같은 URL 이라도 원문이 다르면 모든 필드를 다시 요약한다."""
    gemini, run = pp_env
    cached = _summarized_long('1a')
    new_post = _make_post('1a', _long_text('1a') + " edited")

    out, stats = run([new_post], {cached['url']: cached})

    assert [kind for kind, _ in gemini.calls] == ['translated_text', 'title', 'summary']
    assert out == [_expected_long(new_post)]
    assert stats['gemini_calls'] == 3 and stats['reused_posts'] == 0 and stats['partially_reused_posts'] == 0


@pytest.mark.parametrize("bad_field", ['translated_text', 'title', 'summary'])
@pytest.mark.parametrize("bad_value", [API_ERR, "", "   ", None, 123, ['x']],
                         ids=["api_error", "empty", "blank", "none", "int", "list"])
def test_process_posts_resummarizes_only_the_unusable_field(pp_env, bad_field, bad_value):
    """필드 하나가 API_ERROR_TEXT/빈 문자열/문자열 아님이면 그 필드만 다시 호출하고 나머지는 재사용한다."""
    gemini, run = pp_env
    cached = _summarized_long('1a')
    cached[bad_field] = bad_value
    new_post = _make_post('1a', _long_text('1a'))

    out, stats = run([new_post], {cached['url']: cached})

    assert gemini.calls == [(bad_field, new_post['text'])]
    assert out == [_expected_long(new_post) | {k: cached[k] for k in ('translated_text', 'title', 'summary')
                                               if k != bad_field}]
    assert out[0][bad_field] == _gen(bad_field, new_post['text'])
    assert stats['gemini_calls'] == 1 and stats['partially_reused_posts'] == 1 and stats['reused_posts'] == 0


@pytest.mark.parametrize("missing", [['title'], ['summary'], ['title', 'summary'], ['translated_text', 'title', 'summary']])
def test_process_posts_missing_fields_are_generated(pp_env, missing):
    """후보에 필드가 아예 없으면 그 필드만 호출한다 (예: 이전 규칙으로 번역만 만든 같은 원문)."""
    gemini, run = pp_env
    cached = _summarized_long('1a')
    for field in missing:
        del cached[field]
    new_post = _make_post('1a', _long_text('1a'))

    out, stats = run([new_post], {cached['url']: cached})

    assert [kind for kind, _ in gemini.calls] == missing
    assert out == [_expected_long(new_post) | {k: cached[k] for k in ('translated_text', 'title', 'summary')
                                               if k in cached}]
    if len(missing) == 3:
        assert stats['reused_posts'] == 0 and stats['partially_reused_posts'] == 0
    else:
        assert stats['partially_reused_posts'] == 1


def test_process_posts_length_class_change_resummarizes(pp_env):
    """이전에는 15자 미만이라 번역이 없었는데 지금은 긴 글이면(원문이 다르므로) 전부 새로 요약한다."""
    gemini, run = pp_env
    cached = _make_post('1a', "tiny")  # 15자 미만: 번역 없음
    new_post = _make_post('1a', _long_text('1a'))

    out, stats = run([new_post], {cached['url']: cached})

    assert [kind for kind, _ in gemini.calls] == ['translated_text', 'title', 'summary']
    assert out == [_expected_long(new_post)]


def test_process_posts_short_post_needs_only_translated_text(pp_env):
    """15자 이상 250자 미만 글은 translated_text 만 필요하다. 후보에 title/summary 가 있어도 쓰지 않는다."""
    gemini, run = pp_env
    cached = _expected_mid(_make_post('1a', _mid_text('1a')))
    cached['title'] = "필요 없는 제목"
    new_post = _make_post('1a', _mid_text('1a'))

    out, stats = run([new_post], {cached['url']: cached})

    assert gemini.calls == []
    assert out == [dict(new_post, translated_text=cached['translated_text'])]
    assert 'title' not in out[0] and 'summary' not in out[0]
    assert stats['reused_posts'] == 1


@pytest.mark.parametrize("text, expected_calls", [("a" * 14, 0), ("a" * 15, 1), ("a" * 249, 1), ("a" * 250, 3)])
def test_process_posts_length_thresholds_without_candidate(pp_env, text, expected_calls):
    """길이 구간 경계: 15자 미만 호출 없음, 15~249자 번역 1회, 250자 이상 3회."""
    gemini, run = pp_env

    out, stats = run([_make_post('1a', text)], {})

    assert len(gemini.calls) == expected_calls
    assert len(out) == 1
    assert stats['gemini_calls'] == expected_calls


# 프롬프트 4개에 공통으로 들어가는 언어 지시 (원문 앞의 지시문 안, 원문 뒤)
_KOREAN_ONLY = "Write only in Korean (Hangul), never in the original language of the text."
_KOREAN_ONLY_REMINDER = "Answer only in Korean, never in the original language of the text."

# 250자 이상 일본어 원문 (번역 + 제목 + 요약 대상)
_JA_LONG_TEXT = "ジャパンディスプレイの前身は日立製作所・茂原工場です。" * 10
# 15자 이상 250자 미만 일본어 원문 (번역만 대상)
_JA_MID_TEXT = "ジャパンディスプレイの前身は日立製作所・茂原工場です。ブラウン管が源流です。"


def _expected_long_prompts(text):
    """250자 이상 비한국어 글의 프롬프트 (번역, 제목, 요약 순서)"""
    return [
        ("Translate the following text into Korean. "
         "Write only in Korean (Hangul), never in the original language of the text. "
         "Provide only the Korean translation itself, "
         "without any introductory sentence, notes, explanations, or separator lines."
         f"\n\n---\n{text}\n---\n"
         "Answer only in Korean, never in the original language of the text."),
        ("Create a concise and representative title in Korean for the following text. "
         "Write only in Korean (Hangul), never in the original language of the text. "
         "Provide only the title text without any quotation marks or extra words."
         f"\n\n---\n{text}\n---\n"
         "Answer only in Korean, never in the original language of the text."),
        ("Summarize the following text into a 3-point bullet list in most natural and modern Korean. "
         "Write only in Korean (Hangul), never in the original language of the text. "
         "Do not provide any other explanations or the original text.:"
         f"\n\n---\n{text}\n---\n"
         "Answer only in Korean, never in the original language of the text."),
    ]


def _expected_mid_translation_prompt(text):
    """15자 이상 250자 미만 비한국어 글의 번역 프롬프트"""
    return ("Translate the following text into most natural and modern Korean. "
            "Write only in Korean (Hangul), never in the original language of the text. "
            "Translate every sentence without omitting any, and provide only one translation "
            "without any other options or labels.:"
            f"\n\n---\n{text}\n---\n"
            "Answer only in Korean, never in the original language of the text.")


@pytest.mark.parametrize("text", [_long_text('1a'), _JA_LONG_TEXT], ids=["english", "japanese"])
def test_process_posts_long_translation_prompt_asks_for_translation_only(pp_env, text):
    """
    250자 이상 비한국어 글의 번역 프롬프트는 안내 문구·설명·구분선 없이 번역문만 달라고 요청한다.
    원문을 영어로 단정하지 않고, 원문 앞뒤에서 한국어로만 쓰라고 요청한다. (일본어 원문도 같은 프롬프트)
    """
    gemini, run = pp_env

    run([_make_post('1a', text)], {})

    assert gemini.calls[0] == ('translated_text', text)
    assert gemini.prompts[0] == _expected_long_prompts(text)[0]


@pytest.mark.parametrize("text", [_long_text('1a'), _JA_LONG_TEXT], ids=["english", "japanese"])
def test_process_posts_long_title_and_summary_prompts_ask_for_korean(pp_env, text):
    """250자 이상 비한국어 글의 제목·요약 프롬프트는 원문을 영어로 단정하지 않고, 원문 앞뒤에서 한국어로만 쓰라고 요청한다."""
    gemini, run = pp_env

    run([_make_post('1a', text)], {})

    assert [kind for kind, _ in gemini.calls] == ['translated_text', 'title', 'summary']
    assert gemini.prompts == _expected_long_prompts(text)


def _expected_korean_long_prompts(text):
    """250자 이상 한국어 글의 프롬프트 (제목, 요약 순서). 원문이 한국어이므로 '원문의 언어로 쓰지 말라'는 지시를 넣지 않는다."""
    return [
        ("Create a concise and representative title in Korean for the following text. "
         "Write only in Korean (Hangul). "
         "Provide only the title text without any quotation marks or extra words."
         f"\n\n---\n{text}\n---\n"
         "Answer only in Korean."),
        ("Summarize the following text into a 3-point bullet list in most natural and modern Korean. "
         "Write only in Korean (Hangul). "
         "Do not provide any other explanations or the original text.:"
         f"\n\n---\n{text}\n---\n"
         "Answer only in Korean."),
    ]


def test_process_posts_long_korean_post_prompts_do_not_forbid_original_language(pp_env):
    """
    250자 이상 한국어 글은 번역 없이 제목·요약만 요청하고, 한국어로 쓰라는 지시와 모순되는
    'never in the original language of the text' 를 지시문 안에도 원문 뒤에도 넣지 않는다.
    """
    gemini, run = pp_env
    text = "메모리 가격이 내년에도 계속 오른다고 합니다. " * 12

    run([_make_post('1a', text)], {})

    assert gemini.calls == [('title', text), ('summary', text)]
    assert gemini.prompts == _expected_korean_long_prompts(text)
    for prompt in gemini.prompts:
        assert "original language" not in prompt


def test_process_posts_korean_and_non_korean_prompts_in_same_run(pp_env):
    """같은 실행에서 한국어 글 다음에 오는 비한국어 글은 기존(v5) 프롬프트를 그대로 쓴다."""
    gemini, run = pp_env
    ko_text = "메모리 가격이 내년에도 계속 오른다고 합니다. " * 12
    en_text = _long_text('1b')

    run([_make_post('1a', ko_text), _make_post('1b', en_text)], {})

    assert gemini.prompts == _expected_korean_long_prompts(ko_text) + _expected_long_prompts(en_text)


@pytest.mark.parametrize("text", [_mid_text('1a'), _JA_MID_TEXT,
                                  "First sentence.\n\nSecond sentence $NVDA.\nRead more:\nexample.com/p/x\n…"],
                         ids=["english", "japanese", "multi_sentence"])
def test_process_posts_mid_translation_prompt_asks_for_every_sentence_in_one_translation(pp_env, text):
    """
    15자 이상 250자 미만 비한국어 글의 번역 프롬프트는 한 문장으로 줄이라고 하지 않고 모든 문장을 옮기게 하되,
    번역 후보를 여러 개 내지 않도록 번역문 하나만 요청한다. 원문 앞뒤에서 한국어로만 쓰라고 요청한다.
    """
    gemini, run = pp_env

    run([_make_post('1a', text)], {})

    assert gemini.calls == [('translated_text', text)]
    assert gemini.prompts == [_expected_mid_translation_prompt(text)]


def test_process_posts_prompts_do_not_call_original_english(pp_env):
    """원문 언어를 단정하는 'English text' 표현과 한 문장으로 줄이라는 지시가 프롬프트에 남아 있지 않다."""
    gemini, run = pp_env

    run([_make_post('1a', _long_text('1a')), _make_post('1b', _mid_text('1b'))], {})

    assert len(gemini.prompts) == 4
    for prompt in gemini.prompts:
        instruction = prompt.split("\n\n---\n", 1)[0]
        assert "English" not in instruction
        assert "single" not in instruction and "sentence." not in instruction
        assert _KOREAN_ONLY in instruction
        assert prompt.endswith("\n---\n" + _KOREAN_ONLY_REMINDER)


def test_process_posts_extra_instructions_are_appended_only_to_given_field(pp_env, tmp_path):
    """extra_instructions 는 준 필드의 프롬프트 끝에만 붙는다. 없거나 비었거나 만들지 않는 필드의 것이면 프롬프트는 그대로다."""
    gemini, run = pp_env
    text = _long_text('1a')
    run([_make_post('1a', text)], {})                       # 입력 파일을 만든다
    path = str(tmp_path / "x_posts.json")
    expected = _expected_long_prompts(text)

    for extra in (None, {}, {"other": "x"}, {"title": "한 줄\n두 줄"}):
        gemini.prompts.clear()
        tweet_summarizer.process_posts(path, [], {}, Counter(), extra_instructions=extra)
        assert gemini.prompts[0] == expected[0] and gemini.prompts[2] == expected[2]
        assert gemini.prompts[1] == expected[1] + ("\n한 줄\n두 줄" if extra and "title" in extra else "")


def test_process_posts_passes_gemini_options_only_when_given(tmp_path, mocker):
    """gemini_options 를 주지 않으면(일일 배치) call_gemini_api 를 프롬프트만으로 부르고, 주면 그대로 넘긴다."""
    call = mocker.patch.object(tweet_summarizer, 'call_gemini_api', return_value="결과")
    text = _long_text('1a')
    path = tmp_path / "x_posts.json"
    path.write_text(json.dumps({"data": [_make_post('1a', text)]}), encoding='utf-8')
    options = {"model": "m", "thinking_level": "MINIMAL"}
    client = object()

    for kwargs, expected in (({}, {}), ({"gemini_options": None}, {}), ({"client": client}, {"client": client}),
                             ({"gemini_options": options}, options),
                             ({"gemini_options": options, "client": client}, {**options, "client": client})):
        call.reset_mock()
        tweet_summarizer.process_posts(str(path), [], **kwargs)
        assert call.call_args_list == [mocker.call(prompt, **expected) for prompt in _expected_long_prompts(text)]
    assert options == {"model": "m", "thinking_level": "MINIMAL"}


def test_process_posts_tiny_post_with_candidate_is_not_counted_as_reused(pp_env):
    """15자 미만 글은 만들 필드가 없으므로 호출도 재사용도 없다."""
    gemini, run = pp_env
    cached = _make_post('1a', "tiny", translated_text="번역")
    new_post = _make_post('1a', "tiny")

    out, stats = run([new_post], {cached['url']: cached})

    assert gemini.calls == []
    assert out == [new_post]
    assert stats['reused_posts'] == 0 and stats['partially_reused_posts'] == 0


def test_process_posts_empty_text_is_appended_without_calls(pp_env):
    """원문이 빈 게시물은 호출 없이 그대로 추가하고, 후보가 있어도 값을 채우지 않는다."""
    gemini, run = pp_env
    cached = _summarized_long('1a')
    empty_post = _make_post('1a', "")

    out, stats = run([empty_post], {cached['url']: cached})

    assert gemini.calls == []
    assert out == [empty_post]
    assert stats == Counter()


def test_process_posts_post_without_url_is_never_reused(pp_env):
    """URL 이 없는 게시물은 재사용 후보가 되지 않고 재사용 맵에도 들어가지 않는다 (url 없는 같은 원문 2건 모두 호출)."""
    gemini, run = pp_env
    reuse = {"": _summarized_long('x'), None: _summarized_long('y')}  # 잘못된 키가 있어도 url 없는 게시물이 끌려오지 않는다
    no_url_a = {"id": "n1", "text": _mid_text('n')}
    no_url_b = {"id": "n2", "text": _mid_text('n')}
    empty_url = {"id": "n3", "url": "", "text": _mid_text('n')}
    size_before = len(reuse)

    out, stats = run([no_url_a, no_url_b, empty_url], reuse)

    assert len(gemini.calls) == 3
    assert len(reuse) == size_before
    assert stats['reused_posts'] == 0


def test_process_posts_registers_processed_post_for_later_reuse(pp_env):
    """처리한 게시물은 재사용 맵에 들어가, 같은 파일·다음 파일에서 같은 URL 이 나오면 호출하지 않는다."""
    gemini, run = pp_env
    reuse = {}
    first = _make_post('1a', _long_text('1a'))

    out1, _ = run([first, dict(first)], reuse)
    assert len(gemini.calls) == 3
    assert out1[0] == out1[1] == _expected_long(first)
    assert reuse[first['url']]['title'] == _gen('title', first['text'])

    gemini.calls.clear()
    out2, stats2 = run([dict(first)], reuse)
    assert gemini.calls == []
    assert stats2['reused_posts'] == 1


def test_process_posts_without_reuse_map_always_calls(pp_env):
    """reuse_posts 를 주지 않으면(None) 재사용할 후보가 없으므로 서로 다른 URL 게시물은 모두 호출한다."""
    gemini, run = pp_env
    posts = [_make_post('1a', _mid_text('1a')), _make_post('1b', _mid_text('1b'))]

    out, stats = run(posts, None)

    assert len(gemini.calls) == 2
    assert out == [_expected_mid(p) for p in posts]
    assert stats['reused_posts'] == 0


def test_build_reuse_posts_priority_and_missing_urls():
    """당일이 전일보다, 한 목록 안에서는 앞쪽이 우선하며 url 이 없는(빈) 항목은 넣지 않는다."""
    today = [{"url": "u1", "v": "today-first"}, {"url": "u1", "v": "today-second"}, {"v": "no-url"}, {"url": "", "v": "empty"}]
    prev = [{"url": "u1", "v": "prev"}, {"url": "u2", "v": "prev2"}]

    reuse = tweet_summarizer.build_reuse_posts(today, prev)

    assert reuse == {"u1": {"url": "u1", "v": "today-first"}, "u2": {"url": "u2", "v": "prev2"}}
    assert tweet_summarizer.build_reuse_posts([], []) == {}


# --- 본문을 읽지 못한 글(예전 수집기의 실패 표지 'ft timeout')과 저장된 정상 글 (I3-5) ---

FAILED_TEXT = "ft timeout"
KEPT_STAT = 'kept_stored_posts'
KEPT_SUMMARY_LOG = "Tweet 요약 집계 - 저장된 글 유지"


def _failed_post(tag, text=FAILED_TEXT):
    """예전 수집기가 본문을 읽지 못하고 저장한 글"""
    return _make_post(tag, text, image_urls=[IMG_A])


def _stored_post(tag, title="저장된 제목"):
    """누적 파일의 정상 글. 요약기가 만드는 것과 키 순서가 다르고, 사진의 글과 요약기가 모르는 키도 들어 있다."""
    text = _long_text(tag)
    return {"summary": "* 저장된 요약", "id": tag, "text": text, "url": f"https://x.com/u/status/{tag}",
            "image_urls": [IMG_A], "created_at": "2025-06-27T23:00:00.000Z", "title": title,
            "translated_text": "저장된 번역", "likes": 3,
            "image_texts": [{"url": IMG_A, "description": "사진 설명", "text": "사진 글"}]}


def _kept_log(post):
    return f"  - 본문을 읽지 못한 글이라 저장된 정상 글을 유지합니다: {post['url']}"


def _same_json(actual, expected):
    """값과 키 순서가 모두 같은지"""
    return json.dumps(actual, ensure_ascii=False) == json.dumps(expected, ensure_ascii=False)


@pytest.mark.parametrize("today, prev", [
    (lambda: [_make_post('x', "tiny"), _stored_post('1a')], lambda: []),
    (lambda: [_make_post('x', "tiny")], lambda: [_stored_post('1a')]),
    (lambda: [_make_post('x', "tiny"), _failed_post('1a')], lambda: [_stored_post('1a')]),
    (lambda: [_make_post('x', "tiny"), _stored_post('1a')], lambda: [_failed_post('1a')]),
    (lambda: [_make_post('x', "tiny"), _stored_post('1a')], lambda: [_stored_post('1a', title="전일 제목")]),
], ids=["today", "prev", "today_failed_prev_ok", "today_ok_prev_failed", "both_ok"])
def test_failed_text_post_does_not_replace_stored_post(resume_env, caplog, today, prev):
    """본문을 읽지 못한 글이 들어와도 누적 파일의 그 url 은 저장된 정상 글(번역·제목·요약·사진의 글) 그대로다. Gemini 는 부르지 않는다."""
    env = resume_env
    env.gcs.put(BASE_YMD, AGG_FILE, today())
    env.gcs.put(PREV_YMD, AGG_FILE, prev())
    env.write_user('u1', [_failed_post('1a')])
    caplog.set_level("INFO")

    tweet_summarizer.main(BASE_YMD, gcs_mode=True, tweet_usernames=['u1'])

    assert env.gemini.calls == []
    assert _same_json(env.gcs.get(BASE_YMD, AGG_FILE), [_stored_post('1a'), _make_post('x', "tiny")])
    # 메일용 파일에는 다른 글과 같은 규칙으로 [중복] 태그가 붙는다 (전일 누적에 url 이 있을 때만)
    title = "[중복] 저장된 제목" if prev() else "저장된 제목"
    assert _same_json(env.local_json('summarized_posts.json'), [_stored_post('1a', title=title)])
    records = [(r.levelname, r.getMessage()) for r in caplog.records]
    assert records.count(("INFO", _kept_log(_failed_post('1a')))) == 1
    assert [record for record in records if KEPT_SUMMARY_LOG in record[1]] == [("INFO", f"{KEPT_SUMMARY_LOG}: 1건")]


@pytest.mark.parametrize("text", ["ft timeout", "FT Timeout", "  ft timeout\n"])
def test_process_posts_failed_text_keeps_stored_post_as_is(pp_env, caplog, text):
    """대소문자와 앞뒤 공백이 달라도 실패 표지로 본다. 결과는 키 순서까지 저장된 글과 같고 재사용 맵도 그대로다."""
    gemini, run = pp_env
    stored = _stored_post('1a')
    reuse = {stored['url']: stored}
    caplog.set_level("INFO")

    out, stats = run([_failed_post('1a', text)], reuse)

    assert gemini.calls == []
    assert _same_json(out, [_stored_post('1a')])
    assert reuse[stored['url']] is stored and _same_json(stored, _stored_post('1a'))
    assert stats == Counter({KEPT_STAT: 1})
    assert _kept_log(stored) in [r.getMessage() for r in caplog.records]


@pytest.mark.parametrize("stored", [
    None,
    _make_post('1a', "ft timeout", translated_text="번역"),
    _make_post('1a', " FT Timeout "),
    _make_post('1a', "", title="제목"),
    _make_post('1a', "  \n", title="제목"),
    _make_post('1a', None, title="제목"),
    {"url": "https://x.com/u/status/1a", "title": "제목"},
    _make_post('1a', 12345, title="제목"),
], ids=["none", "failed", "failed_variant", "empty", "blank", "null", "no_text_key", "number"])
def test_process_posts_failed_text_without_readable_stored_post_is_unchanged(pp_env, caplog, stored):
    """저장된 글이 없거나 저장된 글의 본문도 쓸 수 없으면 본문을 읽지 못한 글이 그대로 결과에 들어간다."""
    gemini, run = pp_env
    reuse = {stored['url']: stored} if stored else {}
    caplog.set_level("INFO")

    out, stats = run([_failed_post('1a')], reuse)

    assert gemini.calls == []
    assert _same_json(out, [_failed_post('1a')])
    assert reuse == {_failed_post('1a')['url']: _failed_post('1a')}
    assert KEPT_STAT not in stats
    messages = [r.getMessage() for r in caplog.records]
    assert "  - 내용 길이(10) < 15. 처리를 건너뜁니다." in messages
    assert not any("저장된 정상 글을 유지합니다" in message for message in messages)


def test_process_posts_failed_text_does_not_mix_its_photos_into_stored_post(pp_env):
    """읽지 못한 글의 사진(image_urls·image_texts)과 작성 시각이 저장된 글과 달라도, 섞지 않고 저장된 글 그대로 넣는다."""
    _, run = pp_env
    failed = dict(_failed_post('1a'), created_at="2025-06-28T01:00:00.000Z", image_urls=[IMG_B, IMG_A], likes=99,
                  image_texts=[{"url": IMG_B, "description": "다른 사진", "text": ""}])
    stored = _stored_post('1a')

    out, _ = run([failed], {stored['url']: stored})

    assert _same_json(out, [_stored_post('1a')])


def test_photo_reading_fills_kept_stored_post_in_agg(resume_env, mocker):
    """저장된 글로 바꿔 넣은 글도 사진 읽기 대상이다. 읽은 값은 그 글에 더해져 당일 누적에 저장되고 본문·번역·제목·요약은 그대로다."""
    env = resume_env
    stored = _stored_post('1a')
    del stored['image_texts']
    env.gcs.put(PREV_YMD, AGG_FILE, [stored])
    env.write_user('u1', [_failed_post('1a')])
    item = {"url": IMG_A, "description": "새로 읽은 설명", "text": ""}
    seen = []

    class Reader:
        def fill_posts(self, posts, client):
            seen.extend(json.loads(json.dumps(posts)))
            for post in posts:
                post['image_texts'] = [dict(item)]
            return len(posts)

        def log_summary(self):
            pass
    mocker.patch.object(tweet_image_text, 'build_image_reader', return_value=Reader())

    tweet_summarizer.main(BASE_YMD, gcs_mode=True, tweet_usernames=['u1'])

    assert env.gemini.calls == []
    assert _same_json(seen, [stored])
    assert _same_json(env.gcs.get(BASE_YMD, AGG_FILE), [dict(stored, image_texts=[item])])
    assert _same_json(env.gcs.get(PREV_YMD, AGG_FILE), [stored])


def test_process_posts_failed_text_without_url_is_unchanged(pp_env):
    """url 이 없는 글은 저장된 글을 찾지 않는다. (맵에 잘못된 키가 있어도 끌려오지 않는다)"""
    gemini, run = pp_env
    posts = [{"id": "n1", "text": FAILED_TEXT}, {"id": "n2", "url": "", "text": FAILED_TEXT}]

    out, stats = run(posts, {None: _stored_post('x'), "": _stored_post('y')})

    assert gemini.calls == []
    assert out == posts and KEPT_STAT not in stats


@pytest.mark.parametrize("text, kinds", [
    ("The request hit an ft timeout yesterday", ['translated_text']),
    ("ft timeout " * 30, ['translated_text', 'title', 'summary']),
    ("ft timeout.", []),
], ids=["mid", "long", "tiny"])
def test_process_posts_text_containing_failed_text_is_processed_as_usual(pp_env, text, kinds):
    """실패 표지가 본문의 일부일 뿐인 글은 저장된 글이 있어도 전과 같이 처리한다."""
    gemini, run = pp_env
    post = _make_post('1a', text)

    out, stats = run([post], {post['url']: _stored_post('1a')})

    assert gemini.calls == [(kind, text) for kind in kinds]
    assert out == [dict(post, **{kind: _gen(kind, text) for kind in kinds})]
    assert KEPT_STAT not in stats


def test_failed_text_post_repeated_in_one_run_keeps_stored_post_each_time(resume_env, caplog):
    """같은 url 의 읽지 못한 글이 한 실행에 두 번 나오면 두 번 모두 저장된 글을 쓴다. [중복] 태그는 한 번씩만 붙는다."""
    env = resume_env
    env.gcs.put(PREV_YMD, AGG_FILE, [_stored_post('1a')])
    env.write_user('u1', [_failed_post('1a')])
    env.write_user('u2', [_failed_post('1a')])
    caplog.set_level("INFO")

    tweet_summarizer.main(BASE_YMD, gcs_mode=True, tweet_usernames=['u1', 'u2'])

    assert env.gemini.calls == []
    assert _same_json(env.gcs.get(BASE_YMD, AGG_FILE), [_stored_post('1a')])
    assert _same_json(env.local_json('summarized_posts.json'), [_stored_post('1a', title="[중복] 저장된 제목")] * 2)
    assert f"{KEPT_SUMMARY_LOG}: 2건" in [r.getMessage() for r in caplog.records]


def test_process_posts_failed_text_after_normal_post_in_same_run(pp_env):
    """같은 실행에서 먼저 처리한 정상 글도 뒤에 나온 읽지 못한 글이 대신하지 못하고, 그 뒤의 정상 글은 재사용된다."""
    gemini, run = pp_env
    normal = _make_post('1a', _long_text('1a'), image_urls=[])

    out, stats = run([normal, _failed_post('1a'), dict(normal)], {})

    assert len(gemini.calls) == 3   # 첫 글에서만 호출
    assert _same_json(out, [_expected_long(normal)] * 3)
    assert stats[KEPT_STAT] == 1 and stats['reused_posts'] == 1


def test_no_failed_text_post_leaves_result_and_logs_unchanged(resume_env, caplog):
    """본문을 읽지 못한 글이 없으면(누적 파일에만 있어도) 집계 줄과 안내 로그가 늘지 않는다."""
    env = resume_env
    env.gcs.put(BASE_YMD, AGG_FILE, [_failed_post('1a'), _summarized_long('1b')])
    posts = [_make_post('1a', _long_text('1a'), image_urls=[]), _make_post('1b', _long_text('1b')), _make_post('1c', "tiny")]
    env.write_user('u1', posts)
    caplog.set_level("INFO")

    tweet_summarizer.main(BASE_YMD, gcs_mode=True, tweet_usernames=['u1'])

    assert [kind for kind, _ in env.gemini.calls] == ['translated_text', 'title', 'summary']   # 1a 만 새로 요약
    assert env.gcs.get(BASE_YMD, AGG_FILE) == [_expected_long(posts[0]), _expected_long(posts[1]), posts[2]]
    messages = [r.getMessage() for r in caplog.records]
    assert len([message for message in messages if "Tweet 요약 집계" in message]) == 5
    assert not any("저장된 정상 글을 유지합니다" in message or KEPT_SUMMARY_LOG in message for message in messages)


def test_build_reuse_posts_puts_failed_text_behind_readable_post():
    """읽지 못한 글은 같은 url 의 정상 글보다 뒤로 간다. 둘 다 정상이거나 정상 글이 없으면 당일·앞쪽 우선 그대로다."""
    def post(url, text, v):
        return {"url": url, "text": text, "v": v}

    today = [post("failed-ok", FAILED_TEXT, "today"), post("ok-failed", "본문", "today"), post("ok-ok", "본문", "today"),
             post("failed-failed", FAILED_TEXT, "today"), post("failed-empty", FAILED_TEXT, "today"),
             post("empty-ok", "", "today"), post("same-list", " FT Timeout ", "today-1"), post("same-list", "본문", "today-2"),
             post("same-list", "본문", "today-3"), post("failed-only", FAILED_TEXT, "today")]
    prev = [post("failed-ok", "본문", "prev"), post("failed-ok", "본문", "prev-2"), post("ok-failed", FAILED_TEXT, "prev"),
            post("ok-ok", "다른 본문", "prev"), post("failed-failed", FAILED_TEXT, "prev"), post("failed-empty", "", "prev"),
            post("empty-ok", "본문", "prev"), post("same-list", "본문", "prev")]

    reuse = tweet_summarizer.build_reuse_posts(today, prev)

    assert {url: kept["v"] for url, kept in reuse.items()} == {
        "failed-ok": "prev", "ok-failed": "today", "ok-ok": "today", "failed-failed": "today", "failed-empty": "today",
        "empty-ok": "today", "same-list": "today-2", "failed-only": "today"}


def test_post_read_again_reuses_prev_summary_behind_failed_today_post(resume_env):
    """당일 누적에 읽지 못한 글이 남아 있어도, 다시 읽은 글의 원문이 전일의 정상 글과 같으면 그 요약을 재사용한다."""
    env = resume_env
    stored = _stored_post('1a')
    env.gcs.put(BASE_YMD, AGG_FILE, [_failed_post('1a')])
    env.gcs.put(PREV_YMD, AGG_FILE, [stored])
    env.write_user('u1', [_make_post('1a', stored['text'], image_urls=[IMG_A])])

    tweet_summarizer.main(BASE_YMD, gcs_mode=True, tweet_usernames=['u1'])

    assert env.gemini.calls == []
    saved = env.gcs.get(BASE_YMD, AGG_FILE)
    assert len(saved) == 1
    assert {key: saved[0][key] for key in ('text', 'translated_text', 'title', 'summary', 'image_texts')} == {
        key: stored[key] for key in ('text', 'translated_text', 'title', 'summary', 'image_texts')}


@pytest.mark.parametrize("candidate, field, expected", [
    (None, 'title', None),
    ({}, 'title', None),
    ({"title": "제목"}, 'title', "제목"),
    ({"title": API_ERR}, 'title', None),
    ({"title": ""}, 'title', None),
    ({"title": " \n"}, 'title', None),
    ({"title": None}, 'title', None),
    ({"title": 5}, 'title', None),
    ({"title": "제목"}, 'summary', None),
])
def test_get_reusable_value(candidate, field, expected):
    assert tweet_summarizer._get_reusable_value(candidate, field) == expected


# --- 한국어 원문 판별·번역 생략 ---

@pytest.mark.parametrize("text, expected", [
    ("메모리 가격이 내년에도 오른다", True),
    ("가나다abcdefg", True),    # 정확히 30%
    ("가나abcde", False),       # 28.6%
    ("삼성전자 실적 https://www.example.com/very/long/path @samsung $SKHY", True),  # URL·계정·티커 제외
    ("Samsung (삼성전자) raised its HBM4 capacity guidance for next year", False),
    ("미국 7월 CPI\n\nCPI 3.4% YoY (Est. 3.4%)\nCore CPI 2.5% YoY (Est. 2.5%)", False),
    ("半導体メモリの価格が上昇した", False),
    ("https://x.com/a $MU +3.2%", False),  # 글자가 남지 않음
    ("", False),
])
def test_is_korean_text(text, expected):
    assert tweet_summarizer.is_korean_text(text) is expected


KO_LONG = "메모리 가격이 내년에도 오른다 " * 20   # 340자
KO_MID = "한국어 중간 길이 게시글 본문입니다"       # 19자
REFUSAL = "제공해주신 텍스트는 이미 한국어로 작성되어 있습니다."


def test_process_posts_korean_long_post_skips_only_translation(pp_env):
    gemini, run = pp_env
    out, stats = run([_make_post('1a', KO_LONG)], {})
    assert [kind for kind, _ in gemini.calls] == ['title', 'summary']
    assert out[0]['translated_text'] == ""
    assert list(out[0])[-3:] == ['translated_text', 'title', 'summary']
    assert stats['korean_posts'] == 1 and stats['gemini_calls'] == 2


def test_process_posts_korean_mid_post_makes_no_calls(pp_env):
    gemini, run = pp_env
    out, stats = run([_make_post('1a', KO_MID)], {})
    assert gemini.calls == []
    assert out == [_make_post('1a', KO_MID, translated_text="")]
    assert stats['korean_posts'] == 1 and stats['reused_posts'] == 0


def test_process_posts_korean_tiny_post_is_untouched(pp_env):
    gemini, run = pp_env
    out, stats = run([_make_post('1a', "링크 참고")], {})
    assert gemini.calls == [] and 'translated_text' not in out[0]
    assert stats['korean_posts'] == 0


def test_process_posts_korean_post_does_not_reuse_refusal_text(pp_env):
    """누적 파일에 거절 문구가 남아 있어도 비우고, title/summary 는 재사용한다."""
    gemini, run = pp_env
    cached = _make_post('1a', KO_LONG, translated_text=REFUSAL, title="제목", summary="* 요약")
    out, stats = run([_make_post('1a', KO_LONG)], {cached['url']: cached})
    assert gemini.calls == []
    assert (out[0]['translated_text'], out[0]['title'], out[0]['summary']) == ("", "제목", "* 요약")
    assert stats['reused_posts'] == 1


def test_korean_mid_post_in_prev_agg_keeps_empty_translation_without_dup_tag(resume_env):
    env = resume_env
    post = _make_post('1a', KO_MID)
    env.gcs.put(PREV_YMD, 'summarized_posts_agg.json', [dict(post, translated_text=REFUSAL)])
    env.write_user('u1', [post])
    tweet_summarizer.main(BASE_YMD, gcs_mode=True, tweet_usernames=['u1'])
    assert env.local_json('summarized_posts.json') == [dict(post, translated_text="")]
    assert env.gcs.get(BASE_YMD, 'summarized_posts_agg.json') == [dict(post, translated_text="")]


# --- 전일·당일 누적 파일 다운로드 실패·오류 처리 ---

def _override_download(env, mocker, overrides):
    """
    FakeGcs.download_bytes 를 감싼다. overrides[date_str] 가 None 이면 파일이 없는 것((None, 0))으로 돌려주고,
    예외 인스턴스이면 그 예외를 던진다. overrides 에 없는 날짜는 FakeGcs 가 처리한다.
    """
    def download(file_name, date_str=None, **kwargs):
        if date_str in overrides:
            env.gcs.downloads.append((date_str, file_name))
            action = overrides[date_str]
            if isinstance(action, BaseException):
                raise action
            return None, 0
        return env.gcs.download_bytes(file_name, date_str=date_str, **kwargs)

    mocker.patch.object(tweet_summarizer.gcs_download_json, 'download_bytes_with_generation', side_effect=download)


def _prev_skip_warning(caplog):
    return [r for r in caplog.records
            if r.levelname == "WARNING" and "전일자 중복 체크를 건너뜁니다" in r.getMessage()]


def _prev_error_logs(caplog):
    return [r for r in caplog.records if r.levelname == "ERROR" and PREV_YMD in r.getMessage()]


_BROKEN_PREV_RAWS = [
    ("{not json", "json_error"),
    ('{"a": 1}', "dict"),
    ('[1, 2]', "list_of_non_dict"),
    ('"text"', "str"),
    (json.dumps([_summarized_long('1a'), 5]), "list_with_valid_dict_and_non_dict"),
]


@pytest.mark.parametrize("raw", [r for r, _ in _BROKEN_PREV_RAWS], ids=[i for _, i in _BROKEN_PREV_RAWS])
def test_broken_prev_agg_is_treated_as_missing_and_run_continues(resume_env, caplog, raw):
    """
    전일 누적 파일이 깨졌으면(JSON 오류, dict, dict 가 아닌 항목의 list, 문자열) 중단하지 않고 없는 것으로 본다.
    ERROR 로그(전일 날짜 포함)가 남고, 전일 것은 재사용·[중복] 태그에 쓰이지 않으며(일부만 유효한 목록도 마찬가지),
    당일 누적 재사용·저장과 summarized_posts.json 쓰기는 정상이고 GCS 의 전일 파일은 그대로다.
    """
    env = resume_env
    today_old = _summarized_long('1a', title="당일 제목")
    env.gcs.put(BASE_YMD, 'summarized_posts_agg.json', [today_old])
    env.gcs.put_raw(PREV_YMD, 'summarized_posts_agg.json', raw)
    # 1a: 당일 누적에서 재사용 (전일 raw 의 일부 유효 항목이 있어도 [중복] 태그가 붙으면 안 됨), 1b: 신규 (번역 1회)
    p1a = _make_post('1a', _long_text('1a'))
    p1b = _make_post('1b', _mid_text('1b'))
    env.write_user('u1', [p1a, p1b])
    caplog.set_level("INFO")

    tweet_summarizer.main(BASE_YMD, gcs_mode=True, tweet_usernames=['u1'])

    assert env.gemini.calls == [('translated_text', p1b['text'])]
    errors_ = _prev_error_logs(caplog)
    assert len(errors_) == 1
    assert len(_prev_skip_warning(caplog)) == 1

    expected_posts = [today_old, _expected_mid(p1b)]
    assert env.gcs.get(BASE_YMD, 'summarized_posts_agg.json') == expected_posts
    assert env.local_json('summarized_posts.json') == expected_posts
    assert "[중복]" not in (env.data_dir / 'summarized_posts.json').read_text(encoding='utf-8')
    assert (BASE_YMD, 'summarized_posts.json') not in env.gcs.store
    # 업로드는 모두 당일 경로이고, 깨진 전일 내용이 당일 누적으로 올라가지 않았다
    assert env.gcs.uploads and all(date_str == BASE_YMD for date_str, _, _ in env.gcs.uploads)
    assert all(content == expected_posts for content in env.gcs.agg_uploads())
    assert env.gcs.store[(PREV_YMD, 'summarized_posts_agg.json')] == raw
    # 로컬 누적 파일도 전일 내용이 아니라 당일 누적이다
    assert env.local_json('summarized_posts_agg.json') == env.gcs.get(BASE_YMD, 'summarized_posts_agg.json')


@pytest.mark.parametrize("raw", [r for r, _ in _BROKEN_PREV_RAWS], ids=[i for _, i in _BROKEN_PREV_RAWS])
def test_broken_prev_agg_result_equals_missing_prev_agg_result(resume_env, raw):
    """전일 누적이 깨졌을 때의 결과(GCS 누적·작업 폴더의 summarized_posts.json)와 Gemini 호출은 전일 누적이 없을 때와 같다."""
    env = resume_env
    today_old = _summarized_long('old')
    p1a = _make_post('1a', _long_text('1a'))
    p1b = _make_post('1b', _mid_text('1b'))

    def run(prev_raw):
        env.gcs.store.clear()
        env.gcs.uploads.clear()
        env.gemini.calls.clear()
        (env.data_dir / 'summarized_posts.json').unlink(missing_ok=True)   # 앞 실행의 파일로 통과하지 않게
        env.gcs.put(BASE_YMD, 'summarized_posts_agg.json', [today_old])
        if prev_raw is not None:
            env.gcs.put_raw(PREV_YMD, 'summarized_posts_agg.json', prev_raw)
        env.write_user('u1', [p1a, p1b])
        tweet_summarizer.main(BASE_YMD, gcs_mode=True, tweet_usernames=['u1'])
        return (list(env.gemini.calls), env.gcs.get(BASE_YMD, 'summarized_posts_agg.json'),
                env.local_json('summarized_posts.json'), [(d, n) for d, n, _ in env.gcs.uploads])

    missing_result = run(None)
    broken_result = run(raw)

    assert broken_result == missing_result


def test_broken_prev_agg_with_today_agg_missing_still_runs(resume_env, caplog):
    """당일 누적이 없고 전일 누적이 깨져 있어도 빈 누적으로 시작해 모든 게시물을 요약하고 올린다."""
    env = resume_env
    env.gcs.put_raw(PREV_YMD, 'summarized_posts_agg.json', "{not json")
    p1a = _make_post('1a', _long_text('1a'))
    env.write_user('u1', [p1a])
    caplog.set_level("INFO")

    tweet_summarizer.main(BASE_YMD, gcs_mode=True, tweet_usernames=['u1'])

    assert len(env.gemini.calls) == 3
    assert env.gcs.get(BASE_YMD, 'summarized_posts_agg.json') == [_expected_long(p1a)]
    assert env.local_json('summarized_posts.json') == [_expected_long(p1a)]
    assert len(_prev_error_logs(caplog)) == 1
    assert len(_prev_skip_warning(caplog)) == 1


def test_broken_prev_agg_not_uploaded_when_no_user_has_posts(resume_env):
    """전일 누적이 깨졌고 처리한 게시물도 없으면 누적 파일은 올라가지 않고 GCS 의 당일 누적은 그대로다 (summarized_posts.json 은 빈 목록)."""
    env = resume_env
    today_old = _summarized_long('old')
    env.gcs.put(BASE_YMD, 'summarized_posts_agg.json', [today_old])
    env.gcs.put_raw(PREV_YMD, 'summarized_posts_agg.json', "{not json")
    env.write_user('u_empty', [])

    tweet_summarizer.main(BASE_YMD, gcs_mode=True, tweet_usernames=['u_empty'])

    assert env.gcs.agg_uploads() == []
    assert env.gcs.get(BASE_YMD, 'summarized_posts_agg.json') == [today_old]
    assert env.local_json('summarized_posts.json') == []
    assert env.gcs.store[(PREV_YMD, 'summarized_posts_agg.json')] == "{not json"


def test_prev_agg_with_undecodable_bytes_is_treated_as_missing(resume_env, caplog):
    """UTF-8 로 읽을 수 없는 전일 누적(UnicodeDecodeError, ValueError 계열)도 없는 것으로 보고 계속 진행한다."""
    env = resume_env
    env.gcs.put_raw(PREV_YMD, 'summarized_posts_agg.json', b'\xff\xfe\x00bad')
    p1a = _make_post('1a', _mid_text('1a'))
    env.write_user('u1', [p1a])
    caplog.set_level("INFO")

    tweet_summarizer.main(BASE_YMD, gcs_mode=True, tweet_usernames=['u1'])

    assert env.local_json('summarized_posts.json') == [_expected_mid(p1a)]
    assert env.gcs.get(BASE_YMD, 'summarized_posts_agg.json') == [_expected_mid(p1a)]
    assert len(_prev_error_logs(caplog)) == 1


@pytest.mark.parametrize("prev_read", [pytest.param(None, id="1")])
def test_prev_agg_download_nonzero_ret_is_treated_as_missing(resume_env, mocker, caplog, prev_read):
    """
    전일 누적이 없으면(테스트 ID 1 은 "파일 없음"을 뜻하던 예전 download_gcs_to_local 반환값) 없는 것으로 보고
    태그 없이 계속 진행하며 경고를 남긴다. 접근 오류는 test_prev_agg_gcs_access_error_aborts_before_summarizing 이 본다.
    """
    env = resume_env
    today_old = _summarized_long('1a')
    # 전일 파일이 GCS 에 있어도 받지 못했다면 쓰지 않는다
    env.gcs.put(PREV_YMD, 'summarized_posts_agg.json', [_summarized_long('1a', title="전일 제목")])
    env.gcs.put(BASE_YMD, 'summarized_posts_agg.json', [today_old])
    _override_download(env, mocker, {PREV_YMD: prev_read})
    p1a = _make_post('1a', _long_text('1a'))
    env.write_user('u1', [p1a])
    caplog.set_level("INFO")

    tweet_summarizer.main(BASE_YMD, gcs_mode=True, tweet_usernames=['u1'])

    assert env.gemini.calls == []
    assert env.local_json('summarized_posts.json') == [today_old]
    assert "[중복]" not in (env.data_dir / 'summarized_posts.json').read_text(encoding='utf-8')
    assert len(_prev_skip_warning(caplog)) == 1
    assert _prev_error_logs(caplog) == []


def test_prev_agg_gcs_access_error_aborts_before_summarizing(resume_env, mocker):
    """전일 누적을 GCS 접근 오류로 읽지 못하면(파일 없음이 아님) 다른 GCS 예외와 같이 요약 전에 SystemExit(1) 로 중단한다."""
    env = resume_env
    today_old = _summarized_long('1a')
    env.gcs.put(PREV_YMD, 'summarized_posts_agg.json', [_summarized_long('1a', title="전일 제목")])
    env.gcs.put(BASE_YMD, 'summarized_posts_agg.json', [today_old])
    _override_download(env, mocker, {PREV_YMD: Forbidden("no access")})
    env.write_user('u1', [_make_post('1a', _long_text('1a'))])

    with pytest.raises(SystemExit) as exc_info:
        tweet_summarizer.main(BASE_YMD, gcs_mode=True, tweet_usernames=['u1'])

    assert exc_info.value.code == 1
    assert env.gemini.calls == []
    assert env.gcs.uploads == []
    assert env.gcs.get(BASE_YMD, 'summarized_posts_agg.json') == [today_old]


@pytest.mark.parametrize("exc", [ConnectionError("network down"), OSError("disk"), RuntimeError("boom")],
                         ids=["ConnectionError", "OSError", "RuntimeError"])
def test_prev_agg_download_exception_aborts(resume_env, mocker, exc):
    """전일 누적 다운로드 중 ValueError 가 아닌 예외가 나면 SystemExit(1) 로 중단한다 (업로드 없음, 당일 누적 그대로)."""
    env = resume_env
    today_old = _summarized_long('old')
    env.gcs.put(BASE_YMD, 'summarized_posts_agg.json', [today_old])
    _override_download(env, mocker, {PREV_YMD: exc})
    env.write_user('u1', [_make_post('1a', _long_text('1a'))])

    with pytest.raises(SystemExit) as exc_info:
        tweet_summarizer.main(BASE_YMD, gcs_mode=True, tweet_usernames=['u1'])

    assert exc_info.value.code == 1
    assert env.gcs.uploads == []
    assert env.gemini.calls == []
    assert env.gcs.get(BASE_YMD, 'summarized_posts_agg.json') == [today_old]


@pytest.mark.parametrize("error", [
    pytest.param(Forbidden("no access"), id="2"),
    pytest.param(ServiceUnavailable("backend error"), id="3"),
    pytest.param(PreconditionFailed("changed while reading"), id="-1"),   # 조회와 내려받기 사이에 파일이 바뀜
])
def test_today_agg_download_ret_not_0_or_1_aborts_before_summarizing(resume_env, mocker, error):
    """
    당일 누적을 읽지 못하면(성공도 파일 없음도 아님. 예전에는 0·1 이 아닌 반환값(테스트 ID), 이제는 GCS 예외)
    요약을 시작하기 전에 SystemExit(1) 로 중단한다.
    Gemini 호출·업로드 0회이고 GCS 의 기존 당일 누적은 그대로다.
    """
    env = resume_env
    today_old = _summarized_long('old')
    env.gcs.put(BASE_YMD, 'summarized_posts_agg.json', [today_old])
    env.gcs.put(PREV_YMD, 'summarized_posts_agg.json', [_summarized_long('prev')])
    _override_download(env, mocker, {BASE_YMD: error})
    env.write_user('u1', [_make_post('1a', _long_text('1a')), _make_post('1b', _mid_text('1b'))])

    with pytest.raises(SystemExit) as exc_info:
        tweet_summarizer.main(BASE_YMD, gcs_mode=True, tweet_usernames=['u1'])

    assert exc_info.value.code == 1
    assert env.gemini.calls == []
    assert env.gcs.uploads == []
    assert env.gcs.get(BASE_YMD, 'summarized_posts_agg.json') == [today_old]
    assert not (env.data_dir / 'summarized_posts.json').exists()


def test_today_agg_download_exception_aborts(resume_env, mocker):
    """당일 누적 다운로드 자체가 예외로 실패해도 SystemExit(1) 로 중단하고 아무것도 올리지 않는다."""
    env = resume_env
    today_old = _summarized_long('old')
    env.gcs.put(BASE_YMD, 'summarized_posts_agg.json', [today_old])
    _override_download(env, mocker, {BASE_YMD: ConnectionError("network down")})
    env.write_user('u1', [_make_post('1a', _long_text('1a'))])

    with pytest.raises(SystemExit) as exc_info:
        tweet_summarizer.main(BASE_YMD, gcs_mode=True, tweet_usernames=['u1'])

    assert exc_info.value.code == 1
    assert env.gcs.uploads == []
    assert env.gemini.calls == []
    assert env.gcs.get(BASE_YMD, 'summarized_posts_agg.json') == [today_old]


def test_today_agg_ret_1_starts_empty_and_runs_normally(resume_env):
    """당일 누적 파일이 없으면(generation 0) 빈 누적으로 시작해 정상 진행한다. 전일 누적은 재사용·태그에 쓰인다."""
    env = resume_env
    prev_post = _summarized_long('1a')
    env.gcs.put(PREV_YMD, 'summarized_posts_agg.json', [prev_post])
    p1a = _make_post('1a', _long_text('1a'))
    p1b = _make_post('1b', _mid_text('1b'))
    env.write_user('u1', [p1a, p1b])
    assert (BASE_YMD, 'summarized_posts_agg.json') not in env.gcs.store

    tweet_summarizer.main(BASE_YMD, gcs_mode=True, tweet_usernames=['u1'])

    assert env.gemini.calls == [('translated_text', p1b['text'])]
    assert env.gcs.get(BASE_YMD, 'summarized_posts_agg.json') == [prev_post, _expected_mid(p1b)]
    final_posts = env.local_json('summarized_posts.json')
    assert final_posts[0]['title'] == f"[중복] {prev_post['title']}"
    assert final_posts[1] == _expected_mid(p1b)


# --- 누적 파일 조건부 쓰기 (generation) ---

def _legacy_file_bytes(path, posts):
    """예전 요약기가 누적 파일을 쓰던 방식 (로컬 파일에 json.dump) 의 바이트"""
    with open(path, 'w', encoding='utf-8') as f:
        json.dump(posts, f, ensure_ascii=False, indent=4)
    return path.read_bytes()


def _conflict_warnings(caplog):
    return [r.getMessage() for r in caplog.records
            if r.levelname == "WARNING" and "[누적 파일 충돌]" in r.getMessage()]


def test_agg_bytes_identical_to_legacy_file_serialization(resume_env, tmp_path):
    """
    누적 파일의 바이트는 예전 쓰기(json.dump(ensure_ascii=False, indent=4), 끝 줄바꿈 없음)와 같다. 하류는 MD5 로 변경을 판단한다.
    GCS 에 올라간 것과 로컬에 쓴 것도 같은 바이트다.
    """
    env = resume_env
    posts = [
        _make_post('1a', "메모리 가격이 오른다 🚀👨‍👩‍👧\n\n둘째 줄\t탭 \"따옴표\" \\ 역슬래시", translated_text="", image_urls=[]),
        _make_post('1b', "半導体メモリの価格が上昇した\u2028次の行\r\n<b>&amp;</b>", image_urls=[IMG_A, IMG_B], likes=3, ratio=0.1,
                   quoted=None, nested={"나": [1, True]}),
        {"id": "nourl", "text": ""},
    ]

    assert tweet_summarizer.serialize_posts(posts) == _legacy_file_bytes(tmp_path / "legacy.json", posts)
    assert tweet_summarizer.serialize_posts([]) == _legacy_file_bytes(tmp_path / "legacy_empty.json", [])

    env.gcs.put(BASE_YMD, AGG_FILE, posts)
    p_new = _make_post('2a', _mid_text('2a') + " 日本語 🚀")
    env.write_user('u1', [p_new])
    tweet_summarizer.main(BASE_YMD, gcs_mode=True, tweet_usernames=['u1'])

    expected = _legacy_file_bytes(tmp_path / "legacy_agg.json", [_expected_mid(p_new)] + posts)
    assert env.gcs.store[(BASE_YMD, AGG_FILE)].encode('utf-8') == expected
    assert (env.data_dir / AGG_FILE).read_bytes() == expected


def test_agg_first_save_uses_generation_zero_when_file_missing(resume_env):
    """당일 누적이 없으면 첫 저장은 generation 0(파일이 없을 때만 만들기) 조건으로 올린다."""
    env = resume_env
    env.gcs.put(PREV_YMD, AGG_FILE, [_summarized_long('prev')])   # 전일 파일의 generation 을 쓰면 안 된다
    p1 = _make_post('1a', _mid_text('1a'))
    env.write_user('u1', [p1])

    tweet_summarizer.main(BASE_YMD, gcs_mode=True, tweet_usernames=['u1'])

    assert env.gcs.saves == [(0, 1)]
    assert env.gcs.get(BASE_YMD, AGG_FILE) == [_expected_mid(p1)]


def test_agg_each_save_uses_generation_returned_by_previous_save(resume_env, caplog):
    """첫 저장은 시작할 때 읽은 generation, 그다음부터는 직전 저장이 돌려준 generation 을 조건으로 쓴다 (다시 읽지 않음)."""
    env = resume_env
    old_post = _summarized_long('old')
    for _ in range(4):
        env.gcs.put(BASE_YMD, AGG_FILE, [old_post])   # 시작할 때의 generation 은 4
    posts = {user: _make_post(tag, _mid_text(tag)) for user, tag in (('u1', '1a'), ('u2', '2a'), ('u3', '3a'))}
    for user, post in posts.items():
        env.write_user(user, [post])

    tweet_summarizer.main(BASE_YMD, gcs_mode=True, tweet_usernames=['u1', 'u2', 'u3'])

    assert env.gcs.saves == [(4, 5), (5, 6), (6, 7)]
    assert env.gcs.downloads == [(BASE_YMD, AGG_FILE), (PREV_YMD, AGG_FILE)]
    assert env.gcs.get(BASE_YMD, AGG_FILE) == [_expected_mid(p) for p in posts.values()] + [old_post]
    assert _conflict_warnings(caplog) == []


def test_agg_conflict_rereads_and_keeps_concurrent_posts(resume_env, caplog):
    """
    두 번째 계정을 저장하기 직전에 다른 실행이 글을 넣으면, 다시 읽어 합친 뒤 올려 그 글과 이번 처리분이 모두 남는다.
    이미 요약한 글을 다시 요약하지 않고, 그다음 저장은 새 generation 으로 이어진다.
    """
    env = resume_env
    old_post = _summarized_long('old')
    other_post = _summarized_long('other')
    env.gcs.put(BASE_YMD, AGG_FILE, [old_post])
    posts = {user: _make_post(tag, _mid_text(tag)) for user, tag in (('u1', '1a'), ('u2', '2a'), ('u3', '3a'))}
    for user, post in posts.items():
        env.write_user(user, [post])
    env.gcs.before_save[2] = lambda: env.gcs.put(BASE_YMD, AGG_FILE, [other_post] + env.gcs.get(BASE_YMD, AGG_FILE))

    tweet_summarizer.main(BASE_YMD, gcs_mode=True, tweet_usernames=['u1', 'u2', 'u3'])

    agg = env.gcs.get(BASE_YMD, AGG_FILE)
    assert agg == [_expected_mid(p) for p in posts.values()] + [other_post, old_post]
    assert len(_urls(agg)) == len(set(_urls(agg)))
    assert env.gcs.saves == [(1, 2), (2, None), (3, 4), (4, 5)]
    assert env.local_json(AGG_FILE) == agg
    assert len(env.gemini.calls) == 3
    warnings_ = _conflict_warnings(caplog)
    assert len(warnings_) == 1 and BASE_YMD in warnings_[0] and "(시도 1/3)" in warnings_[0]


def test_agg_conflict_same_url_keeps_this_run_result(resume_env):
    """다른 실행이 같은 url 을 먼저 요약해 넣었으면, 합칠 때 이번 실행의 결과를 남긴다 (url 하나에 한 건)."""
    env = resume_env
    p1 = _make_post('1a', _long_text('1a'))
    env.write_user('u1', [p1])
    other_post = _summarized_long('other')
    env.gcs.put(BASE_YMD, AGG_FILE, [])
    env.gcs.before_save[1] = lambda: env.gcs.put(
        BASE_YMD, AGG_FILE, [_summarized_long('1a', title="다른 실행의 제목"), other_post])

    tweet_summarizer.main(BASE_YMD, gcs_mode=True, tweet_usernames=['u1'])

    assert env.gcs.saves == [(1, None), (2, 3)]
    assert env.gcs.get(BASE_YMD, AGG_FILE) == [_expected_long(p1), other_post]


def test_agg_conflict_on_create_when_other_run_created_file_first(resume_env, caplog):
    """시작할 때는 파일이 없었는데 첫 저장 직전에 다른 실행이 먼저 만들었으면, 덮지 않고 충돌로 보아 합친다."""
    env = resume_env
    p1 = _make_post('1a', _mid_text('1a'))
    env.write_user('u1', [p1])
    other_post = _summarized_long('other')
    env.gcs.before_save[1] = lambda: env.gcs.put(BASE_YMD, AGG_FILE, [other_post])

    tweet_summarizer.main(BASE_YMD, gcs_mode=True, tweet_usernames=['u1'])

    assert env.gcs.saves == [(0, None), (1, 2)]
    assert env.gcs.get(BASE_YMD, AGG_FILE) == [_expected_mid(p1), other_post]
    assert len(_conflict_warnings(caplog)) == 1


def test_agg_conflict_gives_up_after_max_attempts_and_exits_1(resume_env, caplog):
    """시도마다 다른 실행이 먼저 쓰면 정해진 횟수(3회)만 시도하고 SystemExit(1) 로 끝난다. GCS 에는 다른 실행의 내용이 남는다."""
    env = resume_env
    env.write_user('u1', [_make_post('1a', _mid_text('1a'))])
    env.write_user('u2', [_make_post('2a', _mid_text('2a'))])
    others = [_summarized_long(f'other{n}') for n in range(1, 6)]
    for n in range(1, 6):
        env.gcs.before_save[n] = lambda n=n: env.gcs.put(BASE_YMD, AGG_FILE, others[:n])

    with pytest.raises(SystemExit) as exc_info:
        tweet_summarizer.main(BASE_YMD, gcs_mode=True, tweet_usernames=['u1', 'u2'])

    assert exc_info.value.code == 1
    assert tweet_summarizer.AGG_SAVE_MAX_ATTEMPTS == 3
    assert env.gcs.saves == [(0, None), (1, None), (2, None)]
    assert env.gcs.get(BASE_YMD, AGG_FILE) == others[:3]
    assert env.gcs.uploads == []
    assert not (env.data_dir / AGG_FILE).exists(), "올리지 못한 내용을 로컬에 남기지 않는다"
    assert len(env.gemini.calls) == 1, "저장하지 못한 뒤에 다음 계정을 요약하지 않는다"
    assert any(r.levelname == "ERROR" and "GcsGenerationConflict" in r.getMessage() for r in caplog.records)


@pytest.mark.parametrize("raw", ["{not json", '{"a": 1}', '[1, 2]', b'\xff\xfe\x00bad'],
                         ids=["json_error", "dict", "list_of_non_dict", "undecodable"])
def test_agg_conflict_reread_broken_file_aborts_without_overwrite(resume_env, raw):
    """충돌 뒤 다시 읽은 당일 누적이 깨져 있으면 빈 것으로 보고 덮지 않고 SystemExit(1) 로 중단한다."""
    env = resume_env
    env.gcs.put(BASE_YMD, AGG_FILE, [_summarized_long('old')])
    env.write_user('u1', [_make_post('1a', _mid_text('1a'))])
    env.gcs.before_save[1] = lambda: env.gcs.put_raw(BASE_YMD, AGG_FILE, raw)

    with pytest.raises(SystemExit) as exc_info:
        tweet_summarizer.main(BASE_YMD, gcs_mode=True, tweet_usernames=['u1'])

    assert exc_info.value.code == 1
    assert env.gcs.saves == [(1, None)]
    assert env.gcs.store[(BASE_YMD, AGG_FILE)] == raw
    assert env.gcs.uploads == []


def test_agg_post_without_url_is_not_duplicated_by_later_saves(resume_env):
    """
    url 없는 게시물은 url 중복 제거 대상이 아니지만, 직전에 저장한(또는 충돌 뒤 다시 읽은) 누적과 합칠 때
    이번 실행의 같은 글이 저장할 때마다 한 건씩 늘어나면 안 된다. 기존 누적의 url 없는 글은 그대로 남는다.
    """
    env = resume_env
    old_no_url = {"id": "old_nourl", "text": "x"}
    env.gcs.put(BASE_YMD, AGG_FILE, [old_no_url])
    new_no_url = {"id": "nourl", "text": "tiny"}
    env.write_user('u1', [new_no_url])
    posts = {user: _make_post(tag, _mid_text(tag)) for user, tag in (('u2', '2a'), ('u3', '3a'))}
    for user, post in posts.items():
        env.write_user(user, [post])
    env.gcs.before_save[3] = lambda: env.gcs.put(BASE_YMD, AGG_FILE, env.gcs.get(BASE_YMD, AGG_FILE))

    tweet_summarizer.main(BASE_YMD, gcs_mode=True, tweet_usernames=['u1', 'u2', 'u3'])

    assert env.gcs.saves == [(1, 2), (2, 3), (3, None), (4, 5)]
    assert env.gcs.agg_uploads() == [
        [new_no_url, old_no_url],
        [new_no_url, _expected_mid(posts['u2']), old_no_url],
        [new_no_url, _expected_mid(posts['u2']), _expected_mid(posts['u3']), old_no_url]]


# --- 실제 GCS 함수까지 이어서 본 끼어들기 (google.cloud.storage 대역) ---
#   위의 FakeGcs 는 GCS 함수를 통째로 대체한다. 여기서는 gcs_download_json·gcs_upload_json 의 실제 함수를 쓰고 그 아래의
#   storage 모듈만 대체해, 조건을 빠뜨린 쓰기가 실제 GCS 처럼 다른 실행의 글을 지우게 한다.

AGG_PATH = f"news_data/{BASE_YMD}/{AGG_FILE}"
PREV_AGG_PATH = f"news_data/{PREV_YMD}/{AGG_FILE}"


class FakeStorage:
    """
    google.cloud.storage 모듈 대역. 객체마다 (바이트, generation) 을 보관하고 쓸 때마다 generation 이 (1씩이 아니라) 크게 오른다.
    if_generation_match 가 지금 generation 과 다르면 PreconditionFailed 이고, 조건이 없는 쓰기는 그냥 덮는다.
    get_blob 이 돌려준 blob 은 그 generation 에 묶여, 그 사이 파일이 바뀌면 download 는 NotFound 다 (실제 라이브러리도 URL 에
    generation 을 넣으므로 버전 관리를 하지 않는 버킷에서는 404).
    before[(동작, n)] 의 함수를 당일 누적 파일의 n 번째(1부터) 'lookup'·'download'·'upload' 직전에, after 는 'upload' 직후에 부른다.
    """

    def __init__(self):
        self.objects = {}
        self.last_generation = 1_750_000_000_000_000
        self.clients = 0
        self.ops = []          # 당일 누적 파일에 한 동작
        self.before = {}
        self.after = {}
        self.stale_reads = 0   # 조회한 뒤 바뀌어 NotFound 가 된 내려받기 수
        self.saved = []        # 당일 누적 파일에 조건부 저장으로 올라간 내용
        self.gate = None       # 당일 누적 파일의 동작마다 부른다 (두 실행의 순서를 정할 때)

    # storage.Client().bucket(이름) 까지는 모두 자신을 돌려준다
    def Client(self):
        self.clients += 1
        return self

    def bucket(self, name):
        assert name == 'gcs-private-pjt-data'
        return self

    def blob(self, path):
        return _FakeStorageBlob(self, path, None)

    def get_blob(self, path):
        self.step('lookup', path)
        return _FakeStorageBlob(self, path, self.generation(path)) if path in self.objects else None

    def step(self, op, path):
        if path != AGG_PATH:
            return None
        if self.gate is not None:
            self.gate()
        self.ops.append(op)
        key = (op, self.ops.count(op))
        if key in self.before:
            self.before[key]()
        return key

    def generation(self, path):
        return self.objects[path][1] if path in self.objects else 0

    def write(self, path, content):
        self.last_generation += 1_234_567
        self.objects[path] = (content, self.last_generation)
        return self.last_generation

    def put_posts(self, path, posts):
        return self.write(path, json.dumps(posts, ensure_ascii=False, indent=4).encode('utf-8'))

    def raw(self, path=AGG_PATH):
        return self.objects[path][0]

    def posts(self, path=AGG_PATH):
        return json.loads(self.raw(path).decode('utf-8')) if path in self.objects else []

    def other_run_writes(self, *posts):
        """다른 실행의 정상적인 쓰기: 지금 내용에 자기 글을 합쳐(자기 글이 앞, url 중복 없음) 올린다."""
        urls = {post['url'] for post in posts if 'url' in post}
        self.put_posts(AGG_PATH, list(posts) + [post for post in self.posts() if post.get('url') not in urls])


class _FakeStorageBlob:
    def __init__(self, storage, path, generation):
        self.storage, self.path, self.generation = storage, path, generation

    def exists(self):
        return self.path in self.storage.objects

    def download_as_bytes(self, if_generation_match=None):
        self.storage.step('download', self.path)
        current = self.storage.generation(self.path)
        if current == 0 or (self.generation is not None and self.generation != current):
            self.storage.stale_reads += 1
            raise NotFound(self.path)
        if if_generation_match is not None and if_generation_match != current:
            raise PreconditionFailed(self.path)
        return self.storage.raw(self.path)

    def upload_from_string(self, data, content_type='text/plain', if_generation_match=None):
        assert isinstance(data, bytes) and content_type == 'application/json'
        key = self.storage.step('upload', self.path)
        if if_generation_match is not None and if_generation_match != self.storage.generation(self.path):
            raise PreconditionFailed(self.path)
        self.generation = self.storage.write(self.path, data)
        self.storage.saved.append(json.loads(data.decode('utf-8')))
        if key in self.storage.after:
            self.storage.after[key]()

    def upload_from_filename(self, filename):
        with open(filename, 'rb') as f:
            self.generation = self.storage.write(self.path, f.read())


@pytest.fixture
def storage_env(tmp_path, mocker):
    """resume_env 와 같은 환경이지만 GCS 함수는 실제 코드이고 그 아래 storage 모듈만 FakeStorage 다."""
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    storage = FakeStorage()
    gemini = FakeGemini()
    mocker.patch.object(tweet_summarizer, 'pjt_home_path', str(tmp_path))
    mocker.patch.object(tweet_summarizer.gcs_download_json, 'storage', storage)
    mocker.patch.object(tweet_summarizer.gcs_upload_json, 'storage', storage)
    mocker.patch.object(tweet_summarizer, 'call_gemini_api', side_effect=gemini)
    return ResumeEnv(data_dir, storage, gemini)


_THREE_USERS = ['u1', 'u2', 'u3']
_OLD_NO_URL = {"id": "old_nourl", "text": "tiny"}
_RUN_NO_URL = {"id": "run_nourl", "text": "tiny"}


def _write_three_users(env):
    """u1(긴 글 + url 없는 글), u2, u3. 요약된 모습의 목록을 돌려준다."""
    p1, p2, p3 = _make_post('1a', _long_text('1a')), _make_post('2a', _mid_text('2a')), _make_post('3a', _mid_text('3a'))
    env.write_user('u1', [p1, _RUN_NO_URL])
    env.write_user('u2', [p2])
    env.write_user('u3', [p3])
    return [_expected_long(p1), _RUN_NO_URL, _expected_mid(p2), _expected_mid(p3)]


def _run_expecting_exit_1(**kwargs):
    with pytest.raises(SystemExit) as exc_info:
        tweet_summarizer.main(BASE_YMD, gcs_mode=True, **kwargs)
    assert exc_info.value.code == 1


def _by_json(posts):
    return sorted(json.dumps(post, ensure_ascii=False, sort_keys=True) for post in posts)


@pytest.mark.parametrize("today_exists", [True, False], ids=["today_exists", "today_missing"])
@pytest.mark.parametrize("points", [(1,), (2,), (3,), (1, 2), (2, 3), (3, 4), (1, 3, 5), (1, 2, 4, 5, 7, 8)],
                         ids=lambda points: "-".join(map(str, points)))
def test_other_run_writes_before_any_save_are_all_kept(storage_env, points, today_exists):
    """
    n 번째 올리기 직전마다 다른 실행이 새 글·이번 실행과 같은 url 의 글·url 없는 글을 써도(한 저장에 연속 2번까지),
    최종 누적에 다른 실행의 글·이번 처리분·원래 글이 정확히 한 건씩 남고 같은 url 은 이번 결과다.
    """
    env = storage_env
    mine = _write_three_users(env)
    old_posts = [_summarized_long('old'), _OLD_NO_URL] if today_exists else []
    if today_exists:
        env.gcs.put_posts(AGG_PATH, old_posts)
    env.gcs.put_posts(PREV_AGG_PATH, [_summarized_long('prev')])
    others = []
    for n in points:
        written = [_summarized_long(f'other{n}'), {"id": f"other_nourl{n}", "text": "tiny"}]
        others += written
        env.gcs.before[('upload', n)] = lambda written=written: env.gcs.other_run_writes(
            *written, _summarized_long('1a', title="다른 실행의 제목"))

    tweet_summarizer.main(BASE_YMD, gcs_mode=True, tweet_usernames=_THREE_USERS)

    agg = env.gcs.posts()
    assert _by_json(agg) == _by_json(mine + others + old_posts)
    assert agg[:len(mine)] == mine
    assert env.gcs.ops.count('upload') == len(_THREE_USERS) + len(points), "충돌한 만큼만 다시 올린다"
    assert (env.data_dir / AGG_FILE).read_bytes() == env.gcs.raw() == tweet_summarizer.serialize_posts(agg)
    assert len(env.gemini.calls) == 5, "충돌해도 다시 요약하지 않는다"
    assert env.gcs.posts(PREV_AGG_PATH) == [_summarized_long('prev')]


def test_three_conflicts_in_later_save_exit_1_and_keep_all_saved_posts(storage_env):
    """두 번째 계정의 저장이 세 번 모두 충돌하면 exit 1 이고, GCS 는 다른 실행이 마지막에 쓴 바이트 그대로(앞서 저장한 u1 포함)다."""
    env = storage_env
    mine = _write_three_users(env)
    env.gcs.put_posts(AGG_PATH, [_OLD_NO_URL])
    last_written = []

    def interfere(n):
        env.gcs.other_run_writes(_summarized_long(f'other{n}'))
        last_written.append(env.gcs.raw())

    for n in (2, 3, 4, 5):
        env.gcs.before[('upload', n)] = lambda n=n: interfere(n)

    _run_expecting_exit_1(tweet_usernames=_THREE_USERS)

    assert env.gcs.ops == ['lookup', 'download', 'upload', 'upload', 'lookup', 'download', 'upload', 'lookup', 'download', 'upload']
    assert len(last_written) == 3 and env.gcs.raw() == last_written[-1]
    assert env.gcs.posts() == [_summarized_long(f'other{n}') for n in (4, 3, 2)] + mine[:2] + [_OLD_NO_URL]
    assert env.local_json(AGG_FILE) == mine[:2] + [_OLD_NO_URL], "로컬 파일은 마지막으로 저장에 성공한 내용이다"
    assert env.gemini.calls[-1][1] == _mid_text('2a'), "u3 는 요약하지 않는다"

    # 다음 배치가 이어 받는다: 저장된 u1 은 재사용하고 모든 글이 남는다
    env.gcs.before.clear()
    env.gemini.calls.clear()
    tweet_summarizer.main(BASE_YMD, gcs_mode=True, tweet_usernames=_THREE_USERS)
    assert [text for _, text in env.gemini.calls] == [_mid_text('2a'), _mid_text('3a')]
    assert _by_json(env.gcs.posts()) == _by_json(mine + [_summarized_long(f'other{n}') for n in (2, 3, 4)] + [_OLD_NO_URL])


@pytest.mark.parametrize("failure", ["lookup_forbidden", "lookup_unavailable", "changed_between_lookup_and_download", "broken"])
def test_conflict_reread_failure_exits_1_and_leaves_other_run_content(storage_env, failure):
    """충돌 뒤 다시 읽기가 GCS 예외이거나 깨진 파일이면 더 올리지 않고 exit 1. GCS 는 다른 실행이 쓴 바이트 그대로다."""
    env = storage_env
    mine = _write_three_users(env)
    env.gcs.put_posts(AGG_PATH, [_summarized_long('old')])
    expected_raw = []

    def interfere(tag, raw=None):
        if raw is None:
            env.gcs.other_run_writes(_summarized_long(tag))
        else:
            env.gcs.write(AGG_PATH, raw)
        expected_raw.append(env.gcs.raw())

    def fail(error):
        raise error

    env.gcs.before[('upload', 2)] = lambda: interfere('other1', b'[{"url": "cut' if failure == "broken" else None)
    if failure == "lookup_forbidden":
        env.gcs.before[('lookup', 2)] = lambda: fail(Forbidden("no access"))
    elif failure == "lookup_unavailable":
        env.gcs.before[('lookup', 2)] = lambda: fail(ServiceUnavailable("backend error"))
    elif failure == "changed_between_lookup_and_download":
        env.gcs.before[('download', 2)] = lambda: interfere('other2')

    _run_expecting_exit_1(tweet_usernames=_THREE_USERS)

    assert env.gcs.raw() == expected_raw[-1]
    assert env.gcs.ops.count('upload') == 2
    assert not (env.data_dir / 'summarized_posts.json').exists()
    if failure != "broken":
        saved = env.gcs.posts()
        assert all(post in saved for post in mine[:2] + [_summarized_long('old'), _summarized_long('other1')])


@pytest.mark.parametrize("failure", ["forbidden", "changed_between_lookup_and_download"])
def test_today_agg_start_read_failure_exits_1_before_gemini(storage_env, failure):
    """시작할 때 당일 누적을 읽지 못하면(조회와 내려받기 사이에 바뀐 것 포함) Gemini 호출·쓰기 0회로 중단한다."""
    env = storage_env
    _write_three_users(env)
    env.gcs.put_posts(AGG_PATH, [_summarized_long('old')])

    def interfere():
        if failure == "forbidden":
            raise Forbidden("no access")
        env.gcs.other_run_writes(_summarized_long('other'))

    env.gcs.before[('download', 1)] = interfere

    _run_expecting_exit_1(tweet_usernames=_THREE_USERS)

    assert env.gemini.calls == []
    assert env.gcs.ops == ['lookup', 'download']
    assert env.gcs.posts() == ([] if failure == "forbidden" else [_summarized_long('other')]) + [_summarized_long('old')]
    assert list(env.gcs.objects) == [AGG_PATH]


def test_upload_error_other_than_conflict_is_not_retried(storage_env):
    """올리기가 412 가 아닌 GCS 예외로 실패하면 다시 읽거나 올리지 않고 exit 1. 앞서 저장한 내용은 그대로다."""
    env = storage_env
    mine = _write_three_users(env)

    def fail():
        raise ServiceUnavailable("backend error")

    env.gcs.before[('upload', 2)] = fail

    _run_expecting_exit_1(tweet_usernames=_THREE_USERS)

    assert env.gcs.ops == ['lookup', 'upload', 'upload']
    assert env.gcs.posts() == mine[:2]
    assert env.local_json(AGG_FILE) == mine[:2]


@pytest.mark.parametrize("n", [1, 2, 3])
def test_save_committed_but_reported_as_conflict_is_harmless(storage_env, n):
    """서버에는 저장됐는데 응답을 잃어 라이브러리 재시도가 412 를 받은 경우: 자기 글과 합쳐 다시 올리고 글이 늘거나 줄지 않는다."""
    env = storage_env
    mine = _write_three_users(env)
    env.gcs.put_posts(AGG_PATH, [_summarized_long('old'), _OLD_NO_URL])

    def lose_response():
        raise PreconditionFailed("retried after lost response")

    env.gcs.after[('upload', n)] = lose_response

    tweet_summarizer.main(BASE_YMD, gcs_mode=True, tweet_usernames=_THREE_USERS)

    assert env.gcs.ops.count('upload') == 4
    assert env.gcs.posts() == mine + [_summarized_long('old'), _OLD_NO_URL]


class _TwoRuns:
    """
    요약기 실행 A·B 를 스레드 두 개로 돌리되 한 번에 하나만 움직이게 한다. 당일 누적 파일의 GCS 동작 직전마다 order 에서
    한 글자를 꺼내 그 실행에 차례를 넘긴다 (다 쓰면 하던 실행이 끝까지 간다). exits 에 종료 코드를 남긴다.
    """

    def __init__(self, order, run_main):
        self.order, self.run_main = list(order), run_main
        self.exits = {}
        self.turn = 'A'
        self.changed = threading.Condition()

    def _hand_over(self, me, to):
        with self.changed:
            self.turn = me if to in self.exits else to
            self.changed.notify_all()
            if me not in self.exits:
                assert self.changed.wait_for(lambda: self.turn == me, timeout=30)

    def gate(self):
        me = threading.current_thread().name
        self._hand_over(me, self.order.pop(0) if self.order else me)

    def _run(self):
        me = threading.current_thread().name
        with self.changed:
            assert self.changed.wait_for(lambda: self.turn == me, timeout=30)
        code = 'crashed'
        try:
            self.run_main(me)
            code = 0
        except SystemExit as e:
            code = e.code
        finally:
            self.exits[me] = code
            self._hand_over(me, 'B' if me == 'A' else 'A')

    def run(self):
        threads = [threading.Thread(target=self._run, name=name, daemon=True) for name in 'AB']
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=60)
        assert not any(thread.is_alive() for thread in threads)
        return self.exits


@pytest.mark.parametrize("today_exists", [True, False], ids=["today_exists", "today_missing"])
def test_two_real_runs_in_every_order_never_lose_saved_posts(storage_env, tmp_path, today_exists):
    """
    요약기 실행 두 개(각자 작업 폴더·계정 2개, 같은 url 1건과 url 없는 글 포함)를 GCS 동작 단위로 번갈아 돌린다.
    차례 7번의 모든 조합(2^7)에서: 한 번이라도 저장된 글은 최종 누적에 정확히 한 건 남고, 정상 종료한 실행의 글은 모두 있으며,
    실행이 exit 1 로 끝나는 것은 조회와 내려받기 사이에 파일이 바뀐 경우뿐이다.
    """
    env = storage_env
    shared = _make_post('shared', _mid_text('shared'))
    old_posts = [_summarized_long('old'), _OLD_NO_URL] if today_exists else []
    run_posts = {}
    for run in 'AB':
        work_dir = tmp_path / run
        work_dir.mkdir()
        no_url, own1, own2 = {"id": f"{run}_nourl", "text": "tiny"}, *(_make_post(f'{run}{n}', _mid_text(f'{run}{n}')) for n in '12')
        for user, posts in (('u1', [own1, no_url]), ('u2', [shared, own2])):
            (work_dir / f"{user}_posts.json").write_text(json.dumps({"data": posts}), encoding='utf-8')
        run_posts[run] = [_expected_mid(own1), no_url, _expected_mid(shared), _expected_mid(own2)]

    def run_main(run):
        tweet_summarizer.main(BASE_YMD, gcs_mode=True, tweet_usernames=['u1', 'u2'], data_dir=str(tmp_path / run))

    outcomes, conflicts = Counter(), 0
    for order in itertools.product('AB', repeat=7):
        storage = env.gcs
        storage.objects.clear()
        storage.ops.clear()
        storage.saved.clear()
        storage.stale_reads = 0
        if today_exists:
            storage.put_posts(AGG_PATH, old_posts)
        two_runs = _TwoRuns(order, run_main)
        storage.gate = two_runs.gate

        exits = two_runs.run()

        final = _by_json(storage.posts())
        assert len(final) == len(set(final)) and len({p['url'] for p in storage.posts() if 'url' in p}) == sum(
            'url' in p for p in storage.posts()), order
        must_remain = old_posts + [post for content in storage.saved for post in content]
        must_remain += [post for run in 'AB' if exits[run] == 0 for post in run_posts[run]]
        assert set(_by_json(must_remain)) == set(final), order
        assert sorted(exits) == ['A', 'B'] and list(exits.values()).count(1) == storage.stale_reads, (order, exits)
        assert set(exits.values()) <= {0, 1}, (order, exits)
        outcomes[tuple(sorted(exits.items()))] += 1
        conflicts += storage.ops.count('upload') - len(storage.saved)

    assert outcomes[(('A', 0), ('B', 0))] > 0 and conflicts > 0, "충돌이 실제로 일어나는 순서가 들어 있어야 한다"


def test_gcs_mode_false_creates_no_storage_client(storage_env):
    """gcs_mode=False 이면 기존·새 GCS 함수를 하나도 부르지 않는다 (storage 클라이언트 생성 0회)."""
    env = storage_env
    mine = _write_three_users(env)
    env.gcs.put_posts(AGG_PATH, [_summarized_long('old')])

    tweet_summarizer.main(BASE_YMD, gcs_mode=False, tweet_usernames=_THREE_USERS)

    assert env.gcs.clients == 0 and env.gcs.ops == []
    assert env.gcs.posts() == [_summarized_long('old')]
    assert env.local_json('summarized_posts.json') == mine
    assert not (env.data_dir / AGG_FILE).exists()


def test_save_agg_default_data_dir_is_resolved_at_call_time(storage_env, tmp_path, monkeypatch):
    """data_dir 를 주지 않은 저장은 부르는 시점의 {pjt_home_path}/data 에 쓴다 (정의 시점에 굳히지 않음)."""
    env = storage_env
    moved_home = tmp_path / "moved"
    (moved_home / "data").mkdir(parents=True)
    monkeypatch.setattr(tweet_summarizer, 'pjt_home_path', str(moved_home))
    posts = [_summarized_long('1a')]

    saved = tweet_summarizer.save_summarized_posts_agg(posts, tweet_summarizer.AggSnapshot([], 0), BASE_YMD)

    assert saved == tweet_summarizer.AggSnapshot(posts, env.gcs.generation(AGG_PATH))
    assert (moved_home / "data" / AGG_FILE).read_bytes() == env.gcs.raw()
    assert not (env.data_dir / AGG_FILE).exists()


# --- 작업 폴더 (data_dir) ---

@pytest.mark.parametrize("gcs_mode", [True, False])
def test_summarizer_reads_inputs_and_writes_outputs_in_given_data_dir(resume_env, tmp_path, gcs_mode):
    """data_dir 를 주면 수집 파일을 그 폴더에서 읽고 결과도 그 폴더에만 쓴다. 기본 폴더의 예전 파일은 읽지도 바꾸지도 않는다."""
    env = resume_env
    stale = _make_post('stale', _mid_text('stale'))
    env.write_user('u1', [stale])
    env.write_user('u2', [stale])
    default_files = {path.name: path.read_bytes() for path in env.data_dir.iterdir()}
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    p1 = _make_post('1a', _long_text('1a'))
    (work_dir / "u1_posts.json").write_text(json.dumps({"data": [p1]}, ensure_ascii=False), encoding='utf-8')

    tweet_summarizer.main(BASE_YMD, gcs_mode=gcs_mode, tweet_usernames=['u1', 'u2'], data_dir=str(work_dir))

    expected = [_expected_long(p1)]
    outputs = ['summarized_posts.json'] + ([AGG_FILE] if gcs_mode else [])
    assert sorted(path.name for path in work_dir.iterdir()) == sorted(outputs + ['u1_posts.json'])
    for file_name in outputs:
        assert json.loads((work_dir / file_name).read_text(encoding='utf-8')) == expected
    assert {path.name: path.read_bytes() for path in env.data_dir.iterdir()} == default_files
    if gcs_mode:
        assert env.gcs.get(BASE_YMD, AGG_FILE) == expected
        assert (BASE_YMD, 'summarized_posts.json') not in env.gcs.store
    else:
        assert env.gcs.uploads == [] and env.gcs.downloads == []


# --- 지연 초기화 · fork/스레드 안전성 · 의존성 주입 · 설정 오류 전파 ---

def test_import_has_no_config_or_client_side_effects():
    """새 프로세스에서 config.json 열기와 genai.Client 생성을 막아도 tweet_summarizer import 가 성공한다."""
    script = """
import builtins
import io
import os
import pathlib
from google import genai

_real_open = builtins.open
_real_io_open = io.open
_real_path_open = pathlib.Path.open

def _check_not_config_json(file):
    try:
        path = os.fsdecode(file)
    except TypeError:
        path = str(file)
    if "config.json" in path:
        raise AssertionError(f"import 시점에 config.json 을 열었습니다: {path}")

def _guard_open(file, *args, **kwargs):
    _check_not_config_json(file)
    return _real_open(file, *args, **kwargs)

def _guard_io_open(file, *args, **kwargs):
    _check_not_config_json(file)
    return _real_io_open(file, *args, **kwargs)

def _guard_path_open(self, *args, **kwargs):
    _check_not_config_json(self)
    return _real_path_open(self, *args, **kwargs)

def _guard_client(*args, **kwargs):
    raise AssertionError("import 시점에 genai.Client 를 생성했습니다.")

builtins.open = _guard_open
io.open = _guard_io_open
pathlib.Path.open = _guard_path_open
genai.Client = _guard_client

from src.services import tweet_summarizer
assert tweet_summarizer.client is None
assert not hasattr(tweet_summarizer, "api_key")
"""
    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=pjt_home_path,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"


def test_get_gemini_client_lazy_creation_caching_and_reset(tmp_path, monkeypatch):
    """get_gemini_client() 는 최초 호출 시 1회만 생성·캐싱하고, reset_gemini_client() 후 다시 생성한다."""
    (tmp_path / "config.json").write_text(json.dumps({"GEMINI_API_KEY": "  lazy-tweet-key \n"}), encoding="utf-8")
    monkeypatch.setattr(tweet_summarizer, "pjt_home_path", str(tmp_path))
    monkeypatch.setattr(tweet_summarizer, "client", None)

    created_keys = []

    def fake_client(api_key):
        created_keys.append(api_key)
        return object()

    monkeypatch.setattr(tweet_summarizer.genai, "Client", fake_client)

    first = tweet_summarizer.get_gemini_client()
    second = tweet_summarizer.get_gemini_client()
    assert first is second
    assert created_keys == ["lazy-tweet-key"]

    tweet_summarizer.reset_gemini_client()
    assert tweet_summarizer.client is None

    third = tweet_summarizer.get_gemini_client()
    assert third is not first
    assert created_keys == ["lazy-tweet-key", "lazy-tweet-key"]


def test_get_gemini_client_is_thread_safe(tmp_path, monkeypatch):
    """여러 스레드가 동시에 get_gemini_client() 를 처음 호출해도 genai.Client 생성은 1회뿐이고 같은 인스턴스를 받는다."""
    (tmp_path / "config.json").write_text(json.dumps({"GEMINI_API_KEY": "thread-safe-key"}), encoding="utf-8")
    monkeypatch.setattr(tweet_summarizer, "pjt_home_path", str(tmp_path))
    monkeypatch.setattr(tweet_summarizer, "client", None)

    created = []

    def slow_client(api_key):
        time.sleep(0.02)
        inst = object()
        created.append(inst)
        return inst

    monkeypatch.setattr(tweet_summarizer.genai, "Client", slow_client)

    num_threads = 6
    barrier = threading.Barrier(num_threads)
    results = []
    errors_caught = []

    def worker():
        try:
            barrier.wait(timeout=5)
            results.append(tweet_summarizer.get_gemini_client())
        except Exception as exc:
            errors_caught.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(num_threads)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5)

    assert errors_caught == []
    assert len(created) == 1
    assert len(results) == num_threads
    assert all(r is created[0] for r in results)


def test_get_gemini_client_fork_safety_and_preserves_injected_fake(tmp_path, monkeypatch):
    """PID 가 바뀌면 관리 클라이언트는 새로 생성하되, 테스트가 직접 주입한 대역은 PID 와 무관하게 유지한다."""
    (tmp_path / "config.json").write_text(json.dumps({"GEMINI_API_KEY": "fork-key"}), encoding="utf-8")
    monkeypatch.setattr(tweet_summarizer, "pjt_home_path", str(tmp_path))
    monkeypatch.setattr(tweet_summarizer, "client", None)

    created = []

    def fake_client(api_key):
        inst = object()
        created.append(inst)
        return inst

    monkeypatch.setattr(tweet_summarizer.genai, "Client", fake_client)

    pid = {"value": 3001}
    monkeypatch.setattr(tweet_summarizer.os, "getpid", lambda: pid["value"])

    parent_client = tweet_summarizer.get_gemini_client()
    assert tweet_summarizer.get_gemini_client() is parent_client
    assert len(created) == 1

    # fork 후 자식 프로세스(PID 변경)에서는 부모 클라이언트를 재사용하지 않고 새로 생성한다
    pid["value"] = 3002
    child_client = tweet_summarizer.get_gemini_client()
    assert child_client is not parent_client
    assert tweet_summarizer.get_gemini_client() is child_client
    assert len(created) == 2

    # 테스트가 module.client 에 직접 대역을 주입한 경우 PID 가 바뀌어도 대역을 그대로 반환한다
    injected = object()
    monkeypatch.setattr(tweet_summarizer, "client", injected)
    pid["value"] = 4001
    assert tweet_summarizer.get_gemini_client() is injected
    pid["value"] = 4002
    assert tweet_summarizer.get_gemini_client() is injected
    assert len(created) == 2


def test_reset_client_state_after_fork_child(tmp_path, monkeypatch):
    """fork 자식 훅 호출 시 관리 클라이언트는 초기화되고 새 unlocked Lock 으로 교체되며, 외부 주입 대역은 유지된다."""
    (tmp_path / "config.json").write_text(json.dumps({"GEMINI_API_KEY": "at-fork-key"}), encoding="utf-8")
    monkeypatch.setattr(tweet_summarizer, "pjt_home_path", str(tmp_path))
    monkeypatch.setattr(tweet_summarizer, "client", None)

    created = []
    monkeypatch.setattr(tweet_summarizer.genai, "Client", lambda api_key: created.append(object()) or created[-1])

    managed = tweet_summarizer.get_gemini_client()
    assert tweet_summarizer.client is managed
    assert tweet_summarizer._managed_client is managed
    assert tweet_summarizer._managed_client_pid is not None

    # before-fork 훅으로 락이 잡힌 상태에서 자식 훅이 실행되는 상황을 모의한다
    old_lock = tweet_summarizer._client_lock
    old_lock.acquire()
    try:
        tweet_summarizer._reset_client_state_after_fork_child()
    finally:
        old_lock.release()

    assert tweet_summarizer.client is None
    assert tweet_summarizer._managed_client is None
    assert tweet_summarizer._managed_client_pid is None
    assert tweet_summarizer._client_lock is not old_lock
    assert not tweet_summarizer._client_lock.locked()

    recreated = tweet_summarizer.get_gemini_client()
    assert recreated is not managed
    assert len(created) == 2

    # 외부에서 직접 주입한 client 대역은 자식 훅 호출 후에도 유지된다
    injected = object()
    monkeypatch.setattr(tweet_summarizer, "client", injected)
    prev_lock = tweet_summarizer._client_lock
    tweet_summarizer._reset_client_state_after_fork_child()

    assert tweet_summarizer.client is injected
    assert tweet_summarizer._managed_client is None
    assert tweet_summarizer._managed_client_pid is None
    assert tweet_summarizer._client_lock is not prev_lock
    assert not tweet_summarizer._client_lock.locked()
    assert tweet_summarizer.get_gemini_client() is injected


def test_client_dependency_injection_without_config_json(tmp_path, monkeypatch, mocker):
    """tweet_summarizer.client 가 None 이고 config.json 이 없어도 client= 주입으로 call_gemini_api/process_posts/main 이 동작한다."""
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    monkeypatch.setattr(tweet_summarizer, "pjt_home_path", str(tmp_path))
    monkeypatch.setattr(tweet_summarizer, "client", None)
    monkeypatch.setattr(tweet_summarizer, "_gemini_blocked_until", 0.0)
    monkeypatch.setattr(
        tweet_summarizer,
        "load_api_key_from_config",
        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("config.json 을 읽으면 안 됩니다")),
    )

    fake_client = MagicMock()
    fake_client.models.generate_content.return_value = _ok_response("주입 번역 결과")

    # 1) call_gemini_api
    assert tweet_summarizer.call_gemini_api("p", client=fake_client) == "주입 번역 결과"

    # 2) process_posts
    post = _make_post("di1", _mid_text("di1"))
    user_file = data_dir / "u1_posts.json"
    user_file.write_text(json.dumps({"data": [post]}, ensure_ascii=False), encoding="utf-8")
    out_posts = []
    tweet_summarizer.process_posts(str(user_file), out_posts, client=fake_client)
    assert len(out_posts) == 1
    assert out_posts[0]["translated_text"] == "주입 번역 결과"

    # 3) main
    gcs = FakeGcs()
    gcs.patch(mocker)

    tweet_summarizer.main(BASE_YMD, gcs_mode=True, tweet_usernames=["u1"], client=fake_client)
    mail_posts = json.loads((data_dir / "summarized_posts.json").read_text(encoding="utf-8"))
    assert mail_posts[0]["translated_text"] == "주입 번역 결과"
    assert gcs.get(BASE_YMD, "summarized_posts_agg.json")[0]["translated_text"] == "주입 번역 결과"


def test_call_gemini_api_propagates_config_error_without_blocking(tmp_path, monkeypatch):
    """client 가 None 이고 config.json 이 없으면 API_ERROR_TEXT 로 삼키거나 쿨다운을 걸지 않고 GeminiConfigError 를 올린다."""
    monkeypatch.setattr(tweet_summarizer, "pjt_home_path", str(tmp_path))
    monkeypatch.setattr(tweet_summarizer, "client", None)
    monkeypatch.setattr(tweet_summarizer, "_gemini_blocked_until", 0.0)

    with pytest.raises(GeminiConfigError):
        tweet_summarizer.call_gemini_api("p")

    assert tweet_summarizer._gemini_blocked_until == 0.0


def test_main_aborts_safely_on_config_error_without_saving_or_uploading(tmp_path, monkeypatch, mocker):
    """번역이 필요한 게시물이 있고 config.json 이 없으면 main() 이 SystemExit(1) 로 종료하며 저장·업로드를 하지 않는다."""
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    monkeypatch.setattr(tweet_summarizer, "pjt_home_path", str(tmp_path))
    monkeypatch.setattr(tweet_summarizer, "client", None)
    monkeypatch.setattr(tweet_summarizer, "_gemini_blocked_until", 0.0)

    gcs = FakeGcs()
    gcs.patch(mocker)

    post = _make_post("err1", _mid_text("err1"))
    (data_dir / "u1_posts.json").write_text(json.dumps({"data": [post]}, ensure_ascii=False), encoding="utf-8")

    with pytest.raises(SystemExit) as exc_info:
        tweet_summarizer.main(BASE_YMD, gcs_mode=True, tweet_usernames=["u1"])

    assert exc_info.value.code == 1
    assert not (data_dir / "summarized_posts.json").exists()
    assert not (data_dir / "summarized_posts_agg.json").exists()
    assert gcs.uploads == []


def test_main_succeeds_without_config_json_when_zero_gemini_calls_needed(tmp_path, monkeypatch, mocker):
    """전량 재사용 또는 한국어 짧은 글만 있어 Gemini 호출이 0건이면 config.json 이 없어도 main() 이 정상 완료된다."""
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    monkeypatch.setattr(tweet_summarizer, "pjt_home_path", str(tmp_path))
    monkeypatch.setattr(tweet_summarizer, "client", None)
    monkeypatch.setattr(tweet_summarizer, "_gemini_blocked_until", 0.0)
    spy_get_client = mocker.spy(tweet_summarizer, "get_gemini_client")

    gcs = FakeGcs()
    reused_post = _summarized_long("reused1")
    gcs.put(BASE_YMD, "summarized_posts_agg.json", [reused_post])
    gcs.patch(mocker)

    raw_reused = _make_post("reused1", _long_text("reused1"))
    korean_short = _make_post("ko1", "한국어로 작성된 짧은 기술 뉴스 트윗입니다.")
    (data_dir / "u1_posts.json").write_text(
        json.dumps({"data": [raw_reused, korean_short]}, ensure_ascii=False),
        encoding="utf-8",
    )

    tweet_summarizer.main(BASE_YMD, gcs_mode=True, tweet_usernames=["u1"])

    spy_get_client.assert_not_called()
    saved_posts = json.loads((data_dir / "summarized_posts.json").read_text(encoding="utf-8"))
    assert len(saved_posts) == 2
    assert saved_posts[0] == reused_post
    assert saved_posts[1]["translated_text"] == ""


@pytest.mark.parametrize(
    "content",
    [None, "{invalid json", json.dumps({"GEMINI_API_KEY": ""})],
    ids=["missing", "invalid_json", "empty_key"],
)
def test_load_api_key_from_config_raises_gemini_config_error(tmp_path, monkeypatch, content):
    """load_api_key_from_config() 가 파일 누락·JSON 파손·빈 키 시 GeminiConfigError 를 올린다."""
    if content is not None:
        (tmp_path / "config.json").write_text(content, encoding="utf-8")
    monkeypatch.setattr(tweet_summarizer, "pjt_home_path", str(tmp_path))

    with pytest.raises(GeminiConfigError):
        tweet_summarizer.load_api_key_from_config()


# ---------------------------------------------------------------------------
# 일일 품질 게이트 (QualityGate, build_quality_gate)
#   - 실제 process_posts·call_gemini_api·검사 함수를 쓰고 Gemini 클라이언트와 시계만 가짜로 바꾼다.
#   - 원문과 값은 2026-12-11 ~ 12-22 에 저장된 글에서 가져왔다. (걸린 낱말은 실제로 저장된 것이고, 다시 요청한 답은 지어낸 것)
#   - tests/conftest.py 가 TWEET_QUALITY_GATE=off 를 기본으로 걸므로, main 을 부르는 테스트는 값을 따로 정한다.
# ---------------------------------------------------------------------------

BASE_MODEL, UPPER_MODEL = "gemini-3.5-flash-lite", "gemini-helium"
MODEL_USAGE_LOG = "[상위 모델 사용] gemini-helium/MINIMAL - "

# 짧은 글(번역만). 번역에 다른 문자가 섞임
GOLD = "TEXAS  NOW OWNS GOLD IN ITS OWN NAME FOR THE FIRST TIME IN MODERN HISTORY: 334 BARS, ~$500 MILLION, PAID FOR WITH ITS RAINY DAY FUND"
GOLD_BAD = "텍sa스주는 현대 역사상 처음으로 자국 명의의 금을 보유하게 되었습니다. 비상금으로 매입한 334개의 금괴는 약 5억 달러어치에 달합니다."
GOLD_GOOD = "텍사스주가 현대 역사상 처음으로 주 명의의 금을 보유하게 되었습니다. 비상금으로 산 334개의 금괴는 약 5억 달러어치입니다."
# 짧은 글. 같은 곳이 두 검사(섞인 문자, 인용 안의 일본어)에 걸려 걸린 곳이 2개
IBM = '$IBM\n CEO: "IT IS TIME TO BE WORRIED ABOUT CYBERSECURITY"'
IBM_BAD_2 = 'IBM CEO: "이제 사이バー 보안을 걱정해야 할 때입니다"'
IBM_BAD_1 = 'IBM CEO: "이제 사이버 보안을 걱정해야 할 때입니da"'
IBM_ENGLISH = "IT IS TIME TO BE WORRIED ABOUT CYBERSECURITY"
# 짧은 글. 번역에서 끝 줄의 링크가 빠짐 (자동 교정으로 되살아난다)
MRAM = ("Avalanche Technology shows off a 2Gb MRAM built with 22nm CMOS from UMC. Reliability is excellent, but the chip is really big! \n"
        "iedm26.mapyourshow.com/8_0/sessions/s\n…")
MRAM_NO_LINK = "어벌란치 테크놀로지가 UMC의 22나노 CMOS로 제작한 2Gb MRAM을 공개했는데, 신뢰성은 뛰어나지만 칩 크기가 정말 크네요!"
MRAM_FIXED = f"{MRAM_NO_LINK}\niedm26.mapyourshow.com/8_0/sessions/s\n…"
# 긴 글(번역·제목·요약). 번역에만 다른 문자가 섞임
GTE = ("GTE has launched Edge, an AI agent for financial research and trading.\n\nIt can analyze market data, track trader positioning, "
       "send market alerts and build custom dashboards from a single prompt.\n\nIt can also execute trades when user-approved conditions are met.")
GTE_BAD = ("GTE는 금융 리서치 및 트레이딩을 위한 인공지능(AI) 에이전트인 '엣지(Edge)'를 출시했습니다.\n\n이 에이전트는 단 하나의 프롬프트로 "
           "시장 데이터를 분석하고, 트레이ダー의 포지션을 추적할 수 있습니다.")
GTE_GOOD = GTE_BAD.replace("트레이ダー의", "트레이더의")
GTE_TITLE = "GTE, 금융 연구 및 거래를 위한 AI 에이전트 '엣지' 출시"
GTE_SUMMARY = "* GTE가 금융 조사와 트레이딩을 위한 AI 에이전트 '엣지(Edge)'를 출시했습니다.\n* 직접 거래를 실행할 수도 있습니다."
# 긴 글. 번역에 머리말과 끝의 구분선이 붙고 제목에 다른 문자가 섞임
RAMP = ("Ramp has RAISED $3 Billion at a $78 Billion valuation in a Coatue-led round.\n\nThat’s up 30% from $60B in October & 77% from "
        "$44B in June.\n\nThe corporate card startup’s annualized revenue topped $2.5B, up from $2B in October. It expects to serve 100,000 "
        "businesses by year-end.")
RAMP_BODY = "램프(Ramp)가 코투(Coatue)가 주도한 투자 유치를 통해 780억 달러의 기업 가치로 30억 달러를 조달했습니다."
RAMP_PREFACED = f"다음은 번역본입니다:\n\n---\n{RAMP_BODY}\n---"
RAMP_TITLE_BAD = "램p, 780억 달러 가치로 30억 달러 투자 유치"
RAMP_TITLE_GOOD = "램프, 780억 달러 가치로 30억 달러 투자 유치"
RAMP_SUMMARY = "* 램프가 780억 달러의 기업 가치로 30억 달러를 조달했습니다."
# 일본어 원문의 긴 글. 제목은 통화만 틀려 교정으로 통과하고, 요약은 통화를 고쳐도 한자가 남아 걸린다
SIA = ("【10月の世界半導体販売、2.5倍の29兆円　AI需要で36カ月連続プラス】\n\n米国半導体工業会（SIA）が発表した10月の世界半導体販売額は、"
       "前年同月比2.5倍の1826億9千万ドル（約29兆5000億円）だった。36カ月連続のプラスで、2倍以上の増加は6カ月連続。米国を中心に人工知能（AI）"
       "向けの需要が高水準で推移している。\n\n主要な半導体メーカーで構成する世界半導体市場統計（WSTS）がとりまとめ、SIAが発表した。"
       "前月比でも5.9%増と、20カ月連続のプラスだった。\n\n「米州」の販売額が724億1千万ドルと前年同月比で3.1倍となった。")
SIA_TITLE_WON = "AI 수요에 힘입어 10월 세계 반도체 판매액 29조 원 기록, 36개월 연속 증가"
SIA_TITLE_YEN = "AI 수요에 힘입어 10월 세계 반도체 판매액 29조 엔 기록, 36개월 연속 증가"
SIA_SUMMARY_WON = "* 10월 전 세계 반도체 매출이 29조 5천억 원을 기록했습니다.\n* 미州 지역의 판매액이 3.1배 급증했습니다."
SIA_SUMMARY_YEN = "* 10월 전 세계 반도체 매출이 29조 5천억 엔을 기록했습니다.\n* 미州 지역의 판매액이 3.1배 급증했습니다."
# 한국어 원문의 긴 글 (번역은 비워 두고 제목·요약만 만든다)
ALPHABET_KO = ("JP모건, 알파벳(\n$GOOGL\n) 2027년 탑픽, 투자의견 비중확대(Overweight), 목표주가 375달러\n\n투자자들에게 보낸 리서치 노트에서 "
               "제미나이 에이전트(Gemini Agent) 출시를 계기로 구글이 2027년을 앞두고 강력한 제품 모멘텀을 확보하고 있다고 평가했습니다.\n\n"
               "JP모건은 이번 출시가 “제미나이를 단순한 챗봇에서 지속적으로 작동하며 업무를 수행하는 AI 에이전트로 전환하는, 시장이 오랫동안 "
               "기다려온 업데이트”라고 평가했습니다.")

T, TITLE, SUMMARY = "translated_text", "title", "summary"
PASSING = {T: "검사를 통과하는 번역입니다.", TITLE: "검사를 통과하는 제목", SUMMARY: "* 검사를 통과하는 요약입니다."}


class GateGemini:
    """
    가짜 Gemini 클라이언트 (client.models.generate_content). 받은 요청을 기록하고 정해 둔 답을 돌려준다.
      - base[(원문, 필드)]: 기본 모델의 답 / upper[(원문, 필드)]: 상위 모델의 답 목록 (차례로). 없으면 PASSING
      - 답이 예외면 올리고, None 이면 글이 없는 응답을 돌려준다.
      - seconds[모델]: 요청 한 번에 흐르는 시간(초)
    """

    def __init__(self, fake_time):
        self.models = self
        self.fake_time = fake_time
        self.base, self.upper, self.seconds = {}, {}, {}
        self.requests = []      # {"model", "field", "source", "prompt", "config"}

    def generate_content(self, model, contents, config):
        name, source = _kind_and_text(contents)
        self.requests.append({"model": model, "field": name, "source": source, "prompt": contents, "config": config})
        self.fake_time.now += self.seconds.get(model, 0)
        if model == BASE_MODEL:
            answer = self.base.get((source, name), PASSING[name])
        else:
            assert model == UPPER_MODEL
            answers = self.upper.get((source, name))
            answer = answers.pop(0) if answers else PASSING[name]
        if isinstance(answer, Exception):
            raise answer
        return _empty_response() if answer is None else _ok_response(answer)

    def sent(self, model):
        """그 모델이 받은 요청의 (원문, 필드) 목록"""
        return [(request["source"], request["field"]) for request in self.requests if request["model"] == model]


class GateEnv:
    def __init__(self, data_dir, gcs, gemini, fake_time, caplog):
        self.data_dir, self.gcs, self.gemini, self.time, self.caplog = data_dir, gcs, gemini, fake_time, caplog
        self.reuse, self.stats = {}, Counter()

    def write_user(self, user, *posts):
        (self.data_dir / f"{user}_posts.json").write_text(json.dumps({"data": list(posts)}, ensure_ascii=False), encoding='utf-8')

    def process(self, gate, *posts):
        """process_posts 를 직접 부른다. gate 가 None 이면 인자를 주지 않는다"""
        self.write_user("x", *posts)
        out, options = [], {} if gate is None else {"quality_gate": gate}
        tweet_summarizer.process_posts(str(self.data_dir / "x_posts.json"), out, self.reuse, self.stats, **options)
        return out

    def main(self, *users, **options):
        tweet_summarizer.main(BASE_YMD, tweet_usernames=list(users), **options)
        return json.loads((self.data_dir / "summarized_posts.json").read_text(encoding="utf-8"))

    def logs(self, text):
        return [log for log in _logs(self.caplog) if text in log[1]]


@pytest.fixture
def gate_env(tmp_path, mocker, caplog):
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    fake_time = FakeTime()
    gemini, gcs = GateGemini(fake_time), FakeGcs()
    gcs.patch(mocker)
    mocker.patch.object(tweet_summarizer, 'pjt_home_path', str(tmp_path))
    mocker.patch.object(tweet_summarizer, 'time', fake_time)
    mocker.patch.object(tweet_summarizer, '_gemini_blocked_until', 0.0)
    mocker.patch.object(tweet_summarizer, 'client', gemini)
    caplog.set_level("INFO")
    return GateEnv(data_dir, gcs, gemini, fake_time, caplog)


def _gate(mode="on"):
    return tweet_summarizer.QualityGate(mode, tweet_term_fix.load_terms())


def _problem(value, source, name):
    problem = tweet_quality_check.find_value_problem(value, source, name)
    assert problem is not None
    return problem


def _flagged_log(url, name, finding, attempt, count):
    return "INFO", f"[품질 검사] 걸림 ({name}: {finding}) → 상위 모델로 다시 요청 ({attempt}/2, 이번 실행 {count}건째): {url}"


def _limit_log(limit):
    return "WARNING", f"[품질 검사] 상위 모델 한도({limit})를 다 써 이번 실행의 남은 필드는 상위 모델로 요청하지 않습니다."


GOLD_FINDING = "'sa' (텍sa스주는): 한글 바로 뒤의 로마자 소문자"


def test_gate_retry_model_matches_backfill_model():
    """상위 모델·생각 수준·필드당 횟수가 과거 글 보완 도구와 같고, 실행 한도는 40회·180초, 호출 한 번은 60초다."""
    assert tweet_summarizer.QUALITY_RETRY_MODEL == tweet_summary_backfill.SUMMARIZE_MODEL == UPPER_MODEL
    assert tweet_summarizer.QUALITY_RETRY_THINKING_LEVEL == tweet_summary_backfill.SUMMARIZE_THINKING_LEVEL == "MINIMAL"
    assert tweet_summarizer.QUALITY_RETRY_MAX_PER_FIELD + 1 == tweet_summary_backfill.RESUMMARIZE_MAX_ATTEMPTS == 3
    assert (tweet_summarizer.QUALITY_RETRY_MAX_CALLS_PER_RUN, tweet_summarizer.QUALITY_RETRY_TIME_BUDGET,
            tweet_summarizer.QUALITY_RETRY_CALL_TIME_LIMIT) == (40, 180, 60)


def test_gate_none_keeps_answers_as_they_are(gate_env):
    """G-1: 게이트를 주지 않으면 걸릴 값도 그대로 저장하고, 다시 요청하지도 로그를 남기지도 않는다."""
    env = gate_env
    env.gemini.base = {(GOLD, T): GOLD_BAD, (RAMP, T): RAMP_PREFACED}

    gold, ramp = env.process(None, _make_post("1", GOLD), _make_post("2", RAMP))

    assert (gold[T], ramp[T]) == (GOLD_BAD, RAMP_PREFACED)
    assert env.gemini.sent(UPPER_MODEL) == []
    assert env.stats["gemini_calls"] == len(env.gemini.requests) == 4
    assert env.logs("품질 검사") == [] and env.logs("상위 모델") == []


def test_gate_keeps_passing_answers_byte_for_byte(gate_env):
    """G-2: 모든 필드가 통과하면 추가 호출이 없고 값이 Gemini 응답과 글자까지 같다. (앞뒤 공백·빈 줄도 정리하지 않는다)"""
    env, gate = gate_env, _gate()
    answers = {T: f" {GTE_GOOD}  \n", TITLE: f"{GTE_TITLE}\n", SUMMARY: f"\n{GTE_SUMMARY}\n\n---\n"}
    env.gemini.base = {(GTE, name): answer for name, answer in answers.items()}

    [post] = env.process(gate, _make_post("1", GTE))

    assert {name: post[name] for name in answers} == answers
    assert env.gemini.sent(BASE_MODEL) == [(GTE, T), (GTE, TITLE), (GTE, SUMMARY)]
    assert env.gemini.sent(UPPER_MODEL) == []
    assert gate.stats == Counter(checked=3)
    assert env.logs("품질 검사") == []


@pytest.mark.parametrize("source, name, bad, good", [
    (GTE, T, GTE_BAD, GTE_GOOD),
    (RAMP, TITLE, RAMP_TITLE_BAD, RAMP_TITLE_GOOD),
    (GTE, SUMMARY, GTE_SUMMARY.replace("트레이딩", "트레이ding"), GTE_SUMMARY),
], ids=["en_translation", "en_title", "en_summary"])
def test_gate_retries_only_the_flagged_field_with_upper_model(gate_env, source, name, bad, good):
    """G-3: 걸린 필드만 상위 모델로 다시 요청하고 통과한 답을 저장한다. 프롬프트는 첫 요청 + 공통 지시 + 식별자 지시 + 걸린 사유의 지시다."""
    env, gate = gate_env, _gate()
    env.gemini.base[(source, name)] = bad
    env.gemini.upper[(source, name)] = [good]
    problem = _problem(bad, source, name)

    [post] = env.process(gate, _make_post("1", source))

    assert post == {**_make_post("1", source), **PASSING, name: good}
    assert list(post)[-3:] == [T, TITLE, SUMMARY]
    assert env.gemini.sent(BASE_MODEL) == [(source, T), (source, TITLE), (source, SUMMARY)]
    assert env.gemini.sent(UPPER_MODEL) == [(source, name)]
    first = next(request for request in env.gemini.requests if request["field"] == name)
    retry = env.gemini.requests[-1]
    assert retry["prompt"] == "\n".join([first["prompt"], tweet_quality_check.first_request_instructions(source)[name],
                                         tweet_quality_check.RETRY_KEEP_IDENTIFIERS,
                                         tweet_quality_check.retry_instruction(bad, source, problem, name)])
    assert retry["config"].thinking_config.thinking_level == types.ThinkingLevel.MINIMAL
    assert retry["config"].http_options.timeout == 60_000
    assert first["config"].thinking_config is None and first["config"].http_options.timeout == 170_000
    assert gate.stats == Counter(checked=3, flagged=1, retry_passed=1)
    assert env.logs("미해결") == []


@pytest.mark.parametrize("answers, expected", [
    ([IBM_BAD_2, IBM_BAD_1, IBM_BAD_2], IBM_BAD_1),                                         # 두 번째 답이 가장 적게 걸림
    ([IBM_BAD_1, IBM_BAD_1.replace("때입니da", "때이ry니다"), IBM_BAD_2], IBM_BAD_1),           # 같으면 먼저 나온 것
    ([IBM_ENGLISH, IBM_ENGLISH.lower(), IBM_BAD_2], IBM_BAD_2),                             # 한국어가 아닌 값이 가장 나쁨
    ([IBM_BAD_1, IBM_ENGLISH, IBM_BAD_2], IBM_BAD_1),                                       # 직전 답이 첫 답보다 나쁨
], ids=["second_is_best", "tie_keeps_first", "non_korean_is_worst", "first_is_best"])
def test_gate_saves_least_flagged_answer_after_two_retries(gate_env, answers, expected):
    """G-4: 2번 다시 요청해도 걸리면 가장 적게 걸린 값을 저장하고 WARNING 을 남긴다. 세 번째 재요청은 없다."""
    env, gate = gate_env, _gate()
    env.gemini.base[(IBM, T)] = answers[0]
    env.gemini.upper[(IBM, T)] = answers[1:] + ["세 번째 답"]
    post = _make_post("1", IBM)

    [result] = env.process(gate, post)

    assert result[T] == expected
    assert env.gemini.sent(UPPER_MODEL) == [(IBM, T)] * 2
    # 두 번째 재요청의 지시는 첫 답이나 가장 나은 답이 아니라 직전 답이 걸린 사유로 만든다
    assert env.gemini.requests[-1]["prompt"].endswith(
        "\n" + tweet_quality_check.retry_instruction(answers[1], IBM, _problem(answers[1], IBM, T), T))
    problem = _problem(expected, IBM, T)
    assert env.logs("미해결") == [
        ("WARNING", f"[품질 검사 미해결] {post['url']} {T} {problem['reason']}: {'; '.join(problem['findings'])}")]
    assert gate.stats == Counter(checked=1, flagged=1, unresolved=1)


@pytest.mark.parametrize("answer", [_api_error(400, "INVALID_ARGUMENT", "bad request"), None, "", " \n"],
                         ids=["api_error", "no_text", "empty", "blank"])
def test_gate_failed_or_blank_retry_keeps_corrected_first_answer(gate_env, answer):
    """G-5: 재요청이 실패 문구나 공백뿐인 답이면 그 필드의 재요청을 멈추고 교정한 첫 값을 저장한다."""
    env, gate = gate_env, _gate()
    # 일본어 원문이라 첫 요청 셋도 상위 모델로 간다
    env.gemini.upper[(SIA, SUMMARY)] = [SIA_SUMMARY_WON, answer, "* 통과할 두 번째 답입니다."]

    [post] = env.process(gate, _make_post("1", SIA))

    assert post[SUMMARY] == SIA_SUMMARY_YEN
    assert env.gemini.sent(UPPER_MODEL) == [(SIA, T), (SIA, TITLE), (SIA, SUMMARY), (SIA, SUMMARY)]
    assert gate.stats == Counter(checked=3, fixed=1, flagged=1, unresolved=1)
    assert len(env.logs("미해결")) == 1


@pytest.mark.parametrize("last_answer", [_api_error(400, "INVALID_ARGUMENT", "bad request"), ""], ids=["api_error", "empty"])
def test_gate_failed_second_retry_keeps_best_answer_so_far(gate_env, last_answer):
    """G-5: 두 번째 재요청이 실패하면 첫 값이 아니라 그때까지 가장 적게 걸린 값을 저장한다."""
    env = gate_env
    env.gemini.base[(IBM, T)] = IBM_BAD_2
    env.gemini.upper[(IBM, T)] = [IBM_BAD_1, last_answer]

    [post] = env.process(_gate(), _make_post("1", IBM))

    assert post[T] == IBM_BAD_1


def test_gate_corrects_without_calling_upper_model(gate_env):
    """G-6: 교정만으로 통과하면 다시 요청하지 않는다. (영어 번역의 끝 줄 링크, 일본어 원문의 통화)"""
    env, gate = gate_env, _gate()
    env.gemini.base[(MRAM, T)] = MRAM_NO_LINK
    env.gemini.upper[(SIA, TITLE)] = [SIA_TITLE_WON]      # 일본어 원문은 첫 요청부터 상위 모델
    mram_post, sia_post = _make_post("1", MRAM), _make_post("2", SIA)

    mram, sia = env.process(gate, mram_post, sia_post)

    assert (mram[T], sia[TITLE]) == (MRAM_FIXED, SIA_TITLE_YEN)
    assert env.gemini.sent(UPPER_MODEL) == [(SIA, T), (SIA, TITLE), (SIA, SUMMARY)] and gate.retry_calls == 0
    assert gate.stats == Counter(checked=4, fixed=2)
    shown = MRAM_FIXED.replace("\n", "\\n")
    assert env.logs("자동 교정 (") == [
        ("INFO", f"[품질 검사] 자동 교정 ({T}: {MRAM_NO_LINK} → {shown}): {mram_post['url']}"),
        ("INFO", f"[품질 검사] 자동 교정 ({TITLE}: 29조 원 → 29조 엔): {sia_post['url']}")]


def test_gate_corrects_retried_answers_too(gate_env):
    """G-6: 재요청한 답도 교정한 뒤 검사한다. 여러 번 교정해도 필드 하나로 센다."""
    env, gate = gate_env, _gate()
    env.gemini.upper[(SIA, SUMMARY)] = [SIA_SUMMARY_WON, "* 10월 전 세계 반도체 매출이 29조 5천억 원을 기록했습니다."]

    [post] = env.process(gate, _make_post("1", SIA))

    assert post[SUMMARY] == "* 10월 전 세계 반도체 매출이 29조 5천억 엔을 기록했습니다."
    assert gate.stats == Counter(checked=3, fixed=1, flagged=1, retry_passed=1)


# 영어 원문의 긴 글 (250자 이상이라 번역·제목·요약을 모두 만든다)
CYBERCAB = ("Tesla has registered 99 more Cybercabs in Texas for its Robotaxi fleet, according to the Texas DMV.\n\n"
            "The Cybercab has no steering wheel or pedals and is built at Giga Texas. Public rides in Miami start this week, "
            "and the company expects to add more cities to the service next month.")


@pytest.mark.parametrize("mode", ["on", "check"])
def test_gate_unifies_cybercab_in_english_post(gate_env, mode):
    """I3-6: 영어 원문 글도 용어 목록으로 표기와 조사를 고친다. 다시 요청하지 않으며, check 모드는 값을 그대로 둔다."""
    env, gate = gate_env, _gate(mode)
    answers = {T: "테슬라가 사이버캐브를 99대 더 등록했습니다.", TITLE: "테슬라, 사이버캐브 99대 추가 등록",
               SUMMARY: "* 사이버캐브가 텍사스에 99대 더 등록되었습니다."}
    fixed = {T: "테슬라가 사이버캡을 99대 더 등록했습니다.", TITLE: "테슬라, 사이버캡 99대 추가 등록",
             SUMMARY: "* 사이버캡이 텍사스에 99대 더 등록되었습니다."}
    env.gemini.base.update({(CYBERCAB, name): answer for name, answer in answers.items()})

    [post] = env.process(gate, _make_post("1", CYBERCAB))

    assert {name: post[name] for name in answers} == (fixed if mode == "on" else answers)
    assert env.gemini.sent(UPPER_MODEL) == [] and gate.stats == Counter(checked=3, fixed=3)


def test_gate_does_not_check_reused_values(gate_env):
    """G-7: 재사용한 필드는 걸릴 값이어도 검사하지 않는다. 일부만 재사용한 글은 새로 만든 필드만 본다."""
    env, gate = gate_env, _gate()
    gold, ramp = _make_post("1", GOLD), _make_post("2", RAMP)
    env.reuse = {gold["url"]: {**gold, T: GOLD_BAD},
                 ramp["url"]: {**ramp, T: RAMP_PREFACED, SUMMARY: "* 램p 요약입니다."}}
    env.gemini.base[(RAMP, TITLE)] = RAMP_TITLE_BAD
    env.gemini.upper[(RAMP, TITLE)] = [RAMP_TITLE_GOOD]

    gold_result, ramp_result = env.process(gate, gold, ramp)

    assert gold_result[T] == GOLD_BAD
    assert (ramp_result[T], ramp_result[TITLE], ramp_result[SUMMARY]) == (RAMP_PREFACED, RAMP_TITLE_GOOD, "* 램p 요약입니다.")
    assert [(request["model"], request["field"]) for request in env.gemini.requests] == [(BASE_MODEL, TITLE), (UPPER_MODEL, TITLE)]
    assert gate.stats == Counter(checked=1, flagged=1, retry_passed=1)


def test_gate_leaves_empty_translation_of_korean_source(gate_env):
    """G-8: 한국어 원문의 translated_text 는 "" 로 남고 제목·요약만 본다."""
    env, gate = gate_env, _gate()
    env.gemini.base[(ALPHABET_KO, TITLE)] = "JP모건, 알파벳을 2027년 탑픽으로 선ding"
    env.gemini.upper[(ALPHABET_KO, TITLE)] = ["JP모건, 알파벳을 2027년 탑픽으로 선정"]

    [post] = env.process(gate, _make_post("1", ALPHABET_KO))

    assert (post[T], post[TITLE], post[SUMMARY]) == ("", "JP모건, 알파벳을 2027년 탑픽으로 선정", PASSING[SUMMARY])
    assert env.gemini.sent(UPPER_MODEL) == [(ALPHABET_KO, TITLE)]
    assert gate.stats == Counter(checked=2, flagged=1, retry_passed=1)


@pytest.mark.parametrize("answer, saved", [
    (_api_error(400, "INVALID_ARGUMENT", "bad request"), tweet_summarizer.API_ERROR_TEXT),
    (None, tweet_summarizer.API_ERROR_TEXT), ("", ""), (" \n", " \n"),
], ids=["api_error", "no_text", "empty", "blank"])
def test_gate_ignores_failed_or_blank_first_answer(gate_env, answer, saved):
    """G-9: 첫 값이 실패 문구이거나 공백뿐이면 지금처럼 그대로 저장하고 게이트가 다시 요청하지 않는다. (다음 배치가 다시 요청한다)"""
    env, gate = gate_env, _gate()
    env.gemini.base[(GOLD, T)] = answer

    [post] = env.process(gate, _make_post("1", GOLD))

    assert post[T] == saved
    assert env.gemini.sent(UPPER_MODEL) == []
    assert gate.stats == Counter()
    assert env.logs("품질 검사") == []


def _gold_posts(count):
    return [_make_post(str(i), GOLD) for i in range(count)]


def test_gate_stops_retrying_after_40_calls_per_run(gate_env):
    """G-10: 다시 요청한 횟수가 40회가 되면 남은 걸린 필드는 교정한 첫 값을 쓴다. 한도 WARNING 은 한 번이고 기본 모델 요청은 계속된다."""
    env, gate = gate_env, _gate()
    env.gemini.base[(GOLD, T)] = GOLD_BAD
    env.gemini.upper[(GOLD, T)] = [GOLD_BAD] * 100
    posts = _gold_posts(23)

    results = env.process(gate, *posts)

    assert [post[T] for post in results] == [GOLD_BAD] * 23
    assert len(env.gemini.sent(UPPER_MODEL)) == 40
    assert len(env.gemini.sent(BASE_MODEL)) == 23
    assert env.logs("상위 모델 한도") == [_limit_log("횟수 40회")]
    assert gate.stats == Counter(checked=23, flagged=23, unresolved=23, retry_blocked=3)
    # 한도로 다시 요청하지 못한 값도 걸린 채 저장되므로 미해결 로그는 모두 남는다
    assert len(env.logs("미해결")) == 23
    assert env.logs("이번 실행 40건째") == [_flagged_log(posts[19]["url"], T, GOLD_FINDING, 2, 40)]


def test_gate_stops_retrying_after_180_seconds_per_run(gate_env):
    """G-10: 다시 요청하는 데 쓴 시간의 합계가 180초가 되면 멈춘다. 기본 모델에 쓴 시간은 세지 않는다."""
    env, gate = gate_env, _gate()
    env.gemini.seconds = {BASE_MODEL: 100, UPPER_MODEL: 45}
    env.gemini.base[(GOLD, T)] = GOLD_BAD
    env.gemini.upper[(GOLD, T)] = [GOLD_BAD] * 100

    env.process(gate, *_gold_posts(4))

    assert len(env.gemini.sent(UPPER_MODEL)) == 4      # 45초씩 네 번이면 180초
    assert gate.retry_seconds == 180
    assert env.logs("상위 모델 한도") == [_limit_log("시간 180초")]
    assert gate.stats == Counter(checked=4, flagged=4, unresolved=4, retry_blocked=2)


def test_gate_retry_cooldown_stops_only_retries(gate_env):
    """G-11: 상위 모델이 시간을 넘기면 재요청만 쿨다운(600초)에 들어가고 기본 모델 요청은 계속된다. 쿨다운이 끝나면 다시 요청한다."""
    env, gate = gate_env, _gate()
    env.gemini.base[(GOLD, T)] = GOLD_BAD
    env.gemini.upper[(GOLD, T)] = [httpx2.ReadTimeout("timed out"), GOLD_GOOD]
    first, second, third = _gold_posts(3)

    results = env.process(gate, first, second)

    assert [post[T] for post in results] == [GOLD_BAD, GOLD_BAD]
    assert env.gemini.sent(BASE_MODEL) == [(GOLD, T)] * 2
    assert env.gemini.sent(UPPER_MODEL) == [(GOLD, T)]
    assert tweet_summarizer._gemini_blocked_until == 0.0
    assert gate.stats == Counter(checked=2, flagged=2, unresolved=2, retry_blocked=1)
    # 요청하지 않은 필드에는 "다시 요청" 로그를 남기지 않는다. 쿨다운은 횟수·시간 한도가 아니므로 한도 WARNING 도 없다
    assert env.logs("다시 요청") == [_flagged_log(first["url"], T, GOLD_FINDING, 1, 1)]
    assert env.logs("상위 모델 한도") == []

    env.time.now += tweet_summarizer.GEMINI_COOLDOWN
    assert env.process(gate, third)[0][T] == GOLD_GOOD


def test_gate_does_not_retry_during_global_cooldown(gate_env):
    """G-11: 기본 모델이 막혀 전역 쿨다운이 걸리면 재요청도 하지 않고 교정한 첫 값을 쓴다."""
    env, gate = gate_env, _gate()
    env.gemini.base = {(GTE, T): GTE_BAD, (GTE, TITLE): httpx2.ReadTimeout("timed out")}

    [post] = env.process(gate, _make_post("1", GTE))

    assert (post[T], post[TITLE], post[SUMMARY]) == (GTE_BAD, tweet_summarizer.API_ERROR_TEXT, tweet_summarizer.API_ERROR_TEXT)
    assert env.gemini.sent(UPPER_MODEL) == []
    assert gate.stats == Counter(checked=1, flagged=1, unresolved=1, retry_blocked=1)
    assert gate.retry_usage == Counter() and gate.retry_calls == 0


@pytest.mark.parametrize("broken", ["strip_translation_preface", "fix_summary_value", "find_value_problem", "retry_instruction"])
def test_gate_error_keeps_first_answer_and_batch_goes_on(gate_env, monkeypatch, broken):
    """G-12: 게이트 안에서 예외가 나면 그 필드는 Gemini 가 처음 돌려준 값 그대로 두고 ERROR 를 남긴 뒤 다음 글을 처리한다."""
    env, gate = gate_env, _gate()
    env.gemini.base = {(RAMP, T): f"다음은 번역본입니다:\n\n---\n{GOLD_BAD}", (GOLD, T): GOLD_BAD}
    env.gemini.upper[(GOLD, T)] = [GOLD_GOOD]
    original, calls = getattr(tweet_quality_check, broken), []

    def fail_first(*args, **kwargs):
        calls.append(args)
        if len(calls) == 1:
            raise RuntimeError("검사 고장")
        return original(*args, **kwargs)

    monkeypatch.setattr(tweet_quality_check, broken, fail_first)
    ramp_post = _make_post("1", RAMP)

    ramp, gold = env.process(gate, ramp_post, _make_post("2", GOLD))

    assert ramp[T] == f"다음은 번역본입니다:\n\n---\n{GOLD_BAD}"
    assert (ramp[TITLE], ramp[SUMMARY]) == (PASSING[TITLE], PASSING[SUMMARY])
    assert gold[T] == GOLD_GOOD
    [record] = [record for record in env.caplog.records if record.levelname == "ERROR"]
    assert record.getMessage() == (f"[품질 검사] 오류가 나 Gemini 가 처음 돌려준 값을 그대로 둡니다 ({T}): {ramp_post['url']} "
                                   f"=> RuntimeError: 검사 고장")
    assert record.exc_info


def test_gate_propagates_config_error(gate_env, mocker):
    """G-12: 다시 요청할 때 난 설정 오류(GeminiConfigError)는 삼키지 않고 그대로 올린다."""
    env = gate_env
    env.gemini.base[(GOLD, T)] = GOLD_BAD
    mocker.patch.object(tweet_summarizer, 'get_gemini_client', side_effect=[env.gemini, GeminiConfigError("키 없음")])

    with pytest.raises(GeminiConfigError):
        env.process(_gate(), _make_post("1", GOLD))


@pytest.mark.parametrize("value, mode, warned", [
    (None, "on", False), ("", "on", False), ("  ", "on", False), ("on", "on", False), (" ON\n", "on", False),
    ("check", "check", False), ("Check ", "check", False), ("off", None, False), (" OFF", None, False),
    ("offf", None, True), ("0", None, True), ("true", None, True),
])
def test_build_quality_gate_reads_environment(monkeypatch, caplog, value, mode, warned):
    """G-13: 변수가 없거나 비어 있으면 on, 모르는 값이면 끄고 WARNING. 앞뒤 공백과 대소문자는 무시한다."""
    if value is None:
        monkeypatch.delenv("TWEET_QUALITY_GATE")
    else:
        monkeypatch.setenv("TWEET_QUALITY_GATE", value)

    gate = tweet_summarizer.build_quality_gate()

    assert (gate and gate.mode) == mode
    assert [record.levelname for record in caplog.records] == (["WARNING"] if warned else [])
    if gate:
        assert gate.terms is tweet_term_fix.load_terms()


def test_main_applies_gate_by_default_and_reads_environment_on_each_call(gate_env, monkeypatch):
    """G-13: 환경 변수가 없는 운영 기본값에서 main 이 게이트를 켠다. main 을 부를 때마다 읽으므로 그 사이 끄면 꺼진다."""
    env = gate_env
    env.gemini.base[(GOLD, T)] = GOLD_BAD
    env.gemini.upper[(GOLD, T)] = [GOLD_GOOD]
    env.write_user("u1", _make_post("1", GOLD))

    monkeypatch.delenv("TWEET_QUALITY_GATE")
    assert env.main("u1", gcs_mode=False)[0][T] == GOLD_GOOD

    monkeypatch.setenv("TWEET_QUALITY_GATE", "off")
    assert env.main("u1", gcs_mode=False)[0][T] == GOLD_BAD
    assert len(env.gemini.sent(UPPER_MODEL)) == 1


def _mixed_batch(env):
    """걸림·교정·머리말·통과가 섞인 두 사용자의 글"""
    env.gemini.base = {(GOLD, T): GOLD_BAD, (MRAM, T): MRAM_NO_LINK, (RAMP, T): RAMP_PREFACED, (RAMP, TITLE): RAMP_TITLE_BAD,
                       (RAMP, SUMMARY): RAMP_SUMMARY}
    env.gemini.upper = {(GOLD, T): [GOLD_GOOD], (RAMP, TITLE): [RAMP_TITLE_GOOD]}
    env.write_user("u1", _make_post("1", GOLD), _make_post("2", MRAM))
    env.write_user("u2", _make_post("3", RAMP), _make_post("4", ALPHABET_KO))


def test_gate_check_mode_saves_the_same_bytes_as_off(gate_env, monkeypatch):
    """G-14: check 는 상위 모델을 부르지 않고 저장 값이 off 와 바이트까지 같으며, 로그와 집계만 남긴다."""
    env = gate_env
    _mixed_batch(env)
    saved = {}
    for mode in ("off", "check"):
        monkeypatch.setenv("TWEET_QUALITY_GATE", mode)
        env.gcs.store.clear()
        env.gemini.requests.clear()
        env.caplog.clear()
        env.main("u1", "u2")
        saved[mode] = (env.gcs.store[(BASE_YMD, AGG_FILE)], (env.data_dir / "summarized_posts.json").read_bytes())
        assert len(env.gemini.sent(BASE_MODEL)) == 7 and env.gemini.sent(UPPER_MODEL) == []

    assert saved["check"] == saved["off"]
    gold_url, mram_url, ramp_url = (_make_post(tag, "")["url"] for tag in "123")
    shown = MRAM_FIXED.replace("\n", "\\n")
    assert env.logs("품질 검사") == [
        ("INFO", f"[품질 검사] 걸림 ({T}: {GOLD_FINDING}) → 관찰만 함: {gold_url}"),
        ("INFO", f"[품질 검사] 자동 교정 (관찰만 함) ({T}: {MRAM_NO_LINK} → {shown}): {mram_url}"),
        ("INFO", f"[품질 검사] 자동 교정 (관찰만 함) ({T}: 다음은 번역본입니다: → (번역 머리말 지움)): {ramp_url}"),
        ("INFO", f"[품질 검사] 걸림 ({TITLE}: 'p' (램p,): 한글 바로 뒤의 로마자 소문자) → 관찰만 함: {ramp_url}"),
        *_summary_logs(checked=7, fixed=2, flagged=2)]


def _summary_logs(checked=0, fixed=0, flagged=0, retry_passed=0, unresolved=0, retry_blocked=0):
    return [("INFO", f"Tweet 품질 검사 집계 - {label}: {count}개") for label, count in (
        ("검사한 필드", checked), ("자동 교정한 필드", fixed), ("걸린 필드", flagged), ("재요청으로 통과한 필드", retry_passed),
        ("끝까지 걸린 필드", unresolved), ("한도·쿨다운으로 재요청하지 못한 필드", retry_blocked))]


@pytest.mark.parametrize("error", [FileNotFoundError("목록 없음"), ValueError("형식 오류")])
def test_main_runs_without_gate_when_terms_cannot_be_read(gate_env, monkeypatch, error):
    """G-15: 용어 목록을 읽지 못하면 ERROR 를 남기고 그 실행은 게이트 없이 끝까지 돈다."""
    env = gate_env
    env.gemini.base[(GOLD, T)] = GOLD_BAD
    env.write_user("u1", _make_post("1", GOLD))
    monkeypatch.setenv("TWEET_QUALITY_GATE", "on")
    monkeypatch.setattr(tweet_term_fix, "load_terms", MagicMock(side_effect=error))

    [post] = env.main("u1")

    assert post[T] == GOLD_BAD
    assert env.gemini.sent(UPPER_MODEL) == []
    assert env.logs("품질 검사") == [
        ("ERROR", f"[품질 검사] 용어 목록을 읽지 못해 이번 실행은 품질 검사 없이 진행합니다. => {type(error).__name__}: {error}")]
    assert env.logs("상위 모델") == []


def test_gate_logs_and_summary(gate_env, monkeypatch):
    """G-16: 필드마다의 로그와 끝의 집계 여섯 줄. 기존 "Gemini 호출" 집계는 첫 요청 수 그대로다."""
    env = gate_env
    _mixed_batch(env)
    monkeypatch.setenv("TWEET_QUALITY_GATE", "on")

    env.main("u1", "u2")

    gold_url, mram_url, ramp_url = (_make_post(tag, "")["url"] for tag in "123")
    shown = MRAM_FIXED.replace("\n", "\\n")
    summary = _summary_logs(checked=7, fixed=2, flagged=2, retry_passed=2)
    assert env.logs("품질 검사") == [
        _flagged_log(gold_url, T, GOLD_FINDING, 1, 1),
        ("INFO", f"[품질 검사] 자동 교정 ({T}: {MRAM_NO_LINK} → {shown}): {mram_url}"),
        ("INFO", f"[품질 검사] 자동 교정 ({T}: 다음은 번역본입니다: → (번역 머리말 지움)): {ramp_url}"),
        _flagged_log(ramp_url, TITLE, "'p' (램p,): 한글 바로 뒤의 로마자 소문자", 1, 2),
        *summary]
    assert env.logs("Gemini 호출") == [("INFO", "Tweet 요약 집계 - Gemini 호출: 7회")]
    # 순서: 기존 집계 다섯 줄 -> 품질 검사 집계 여섯 줄 -> 상위 모델 사용 한 줄
    logs = _logs(env.caplog)
    start = logs.index(summary[0])
    assert all("Tweet 요약 집계 - " in message for _, message in logs[start - 5:start])
    assert logs[start:start + 6] == summary and logs[start + 6][1].startswith(MODEL_USAGE_LOG)


@pytest.mark.parametrize("options", [{"extra_instructions": {T: "지시"}}, {"extra_instructions": {}},
                                     {"gemini_options": {"model": "gemini-helium"}}])
def test_process_posts_rejects_gate_with_backfill_options(gate_env, options):
    """G-17: 과거 글 보완용 인자와 게이트를 함께 주면 재요청이 겹치므로 ValueError. 요청하기 전에 막는다."""
    env = gate_env
    env.write_user("x", _make_post("1", GOLD))

    with pytest.raises(ValueError, match="quality_gate"):
        tweet_summarizer.process_posts(str(env.data_dir / "x_posts.json"), [], quality_gate=_gate(), **options)

    assert env.gemini.requests == []


def test_backfill_summarize_does_not_go_through_gate(gate_env, mocker, monkeypatch):
    """과거 글 보완 도구는 환경 변수가 on 이어도 게이트를 거치지 않는다. (재요청이 두 겹이 되지 않는다)"""
    monkeypatch.setenv("TWEET_QUALITY_GATE", "on")
    gate_env.gemini.upper[(GOLD, T)] = [GOLD_BAD, GOLD_GOOD]
    process_posts = mocker.spy(tweet_summarizer, "process_posts")

    checked = tweet_summary_backfill.summarize_with_checks(_make_post("1", GOLD), Counter(), tweet_term_fix.load_terms())

    assert checked.post[T] == GOLD_GOOD
    assert process_posts.call_count == 2 and len(gate_env.gemini.requests) == 2
    assert all("quality_gate" not in call.kwargs for call in process_posts.call_args_list)
    assert gate_env.logs("[품질 검사]") == []


@pytest.mark.parametrize("users", [None, ["u1", "u2"]], ids=["default_list", "given_list"])
def test_main_passes_one_gate_and_saves_final_values(gate_env, mocker, monkeypatch, users):
    """
    G-18: 사용자 목록을 어떻게 주든(배치 종류) 게이트 하나가 모든 사용자에 전달되고, 최종 값이 누적 파일과
    summarized_posts.json 에 들어간다. 저장이 다른 실행과 충돌해 다시 합쳐도 같고, 글의 키는 늘지 않는다.
    """
    env = gate_env
    _mixed_batch(env)
    monkeypatch.setenv("TWEET_QUALITY_GATE", "on")
    mocker.patch.object(tweet_summarizer.tweet_scrapper_post, 'TARGET_USERNAMES', ["u1", "u2"])
    process_posts = mocker.spy(tweet_summarizer, "process_posts")
    other = _make_post("9", "another run", **{T: "다른 실행의 글"})
    env.gcs.before_save[2] = lambda: env.gcs.put(BASE_YMD, AGG_FILE, [other, *env.gcs.get(BASE_YMD, AGG_FILE)])

    tweet_summarizer.main(BASE_YMD, tweet_usernames=users)

    gates = [call.kwargs["quality_gate"] for call in process_posts.call_args_list]
    assert len(gates) == 2 and gates[0] is gates[1] and gates[0].mode == "on"
    expected = [{**_make_post("1", GOLD), T: GOLD_GOOD}, {**_make_post("2", MRAM), T: MRAM_FIXED},
                {**_make_post("3", RAMP), T: RAMP_BODY, TITLE: RAMP_TITLE_GOOD, SUMMARY: RAMP_SUMMARY},
                {**_make_post("4", ALPHABET_KO), T: "", TITLE: PASSING[TITLE], SUMMARY: PASSING[SUMMARY]}]
    assert json.loads((env.data_dir / "summarized_posts.json").read_text(encoding="utf-8")) == expected
    assert env.gcs.agg_uploads()[0] == expected[:2]
    assert (1, None) in env.gcs.saves      # 충돌이 한 번 났다
    saved = env.gcs.get(BASE_YMD, AGG_FILE)
    assert saved == expected + [other]
    assert [list(post) for post in saved[:4]] == [list(post) for post in expected]


def test_gate_retries_with_injected_client(gate_env, mocker, monkeypatch):
    """main 에 client 를 주면 재요청도 그 클라이언트로 한다. (config.json 을 읽어 새 클라이언트를 만들지 않는다)"""
    env = gate_env
    env.gemini.base[(GOLD, T)] = GOLD_BAD
    env.gemini.upper[(GOLD, T)] = [GOLD_GOOD]
    env.write_user("u1", _make_post("1", GOLD))
    monkeypatch.setenv("TWEET_QUALITY_GATE", "on")
    get_client = mocker.patch.object(tweet_summarizer, 'get_gemini_client', side_effect=GeminiConfigError("키 없음"))

    assert env.main("u1", client=env.gemini)[0][T] == GOLD_GOOD
    get_client.assert_not_called()


def test_gate_final_value_is_reused_in_the_same_run(gate_env, monkeypatch):
    """G-19: 같은 실행에서 같은 글이 다시 나오면 다시 요청한 최종 값을 재사용한다."""
    env = gate_env
    env.gemini.base[(GOLD, T)] = GOLD_BAD
    env.gemini.upper[(GOLD, T)] = [GOLD_GOOD]
    env.write_user("u1", _make_post("1", GOLD))
    env.write_user("u2", _make_post("1", GOLD))
    monkeypatch.setenv("TWEET_QUALITY_GATE", "on")

    assert [post[T] for post in env.main("u1", "u2")] == [GOLD_GOOD, GOLD_GOOD]
    assert len(env.gemini.requests) == 2


def test_upper_model_usage_log_counts_the_whole_run(gate_env, monkeypatch):
    """G-20: 여러 계정의 재요청이 실행 한 번의 합계로 한 줄만 남고, 가짜 클라이언트가 받은 요청 수와 같다. 다음 main 은 0 부터 센다."""
    env = gate_env
    monkeypatch.setenv("TWEET_QUALITY_GATE", "on")
    env.gemini.base = {(GOLD, T): GOLD_BAD, (IBM, T): IBM_BAD_2, (RAMP, TITLE): RAMP_TITLE_BAD}
    env.gemini.upper = {(GOLD, T): [_overloaded_error(), GOLD_GOOD],        # 503 뒤 성공: 1건, 요청 2회
                        (IBM, T): [IBM_BAD_1, IBM_BAD_1],                   # 글은 왔지만 걸림: 성공 2건
                        (RAMP, TITLE): [_api_error(400, "INVALID_ARGUMENT", "bad request")]}     # 실패 1건
    env.write_user("u1", _make_post("1", GOLD), _make_post("2", IBM))
    env.write_user("u2", _make_post("3", RAMP))

    env.main("u1", "u2")

    assert len(env.gemini.sent(UPPER_MODEL)) == 5
    assert env.logs("상위 모델 사용") == [
        ("INFO", f"{MODEL_USAGE_LOG}4건 (재요청 4건, 일본어 원문 첫 요청 0건) · 성공 3건 · 실패 1건 · API 요청 5회")]
    assert env.logs("Gemini 호출") == [("INFO", "Tweet 요약 집계 - Gemini 호출: 5회")]

    env.caplog.clear()
    env.gcs.store.clear()
    env.gemini.base = {}
    env.main("u1", "u2")
    assert env.logs("상위 모델 사용") == [
        ("INFO", f"{MODEL_USAGE_LOG}0건 (재요청 0건, 일본어 원문 첫 요청 0건) · 성공 0건 · 실패 0건 · API 요청 0회")]


@pytest.mark.parametrize("mode, lines", [("check", 1), ("off", 0)])
def test_upper_model_usage_log_without_calls(gate_env, monkeypatch, mode, lines):
    """G-20: check 는 0건으로 한 줄 남기고, off 는 지금과 로그가 같아야 하므로 남기지 않는다."""
    env = gate_env
    env.gemini.base[(GOLD, T)] = GOLD_BAD
    env.write_user("u1", _make_post("1", GOLD))
    monkeypatch.setenv("TWEET_QUALITY_GATE", mode)

    env.main("u1")

    assert [message.startswith(f"{MODEL_USAGE_LOG}0건 ") for _, message in env.logs("상위 모델 사용")] == [True] * lines
    assert len(env.logs("품질 검사 집계")) == 6 * lines


def test_gate_strips_preface_only_from_translation(gate_env):
    """P-4: 머리말은 번역에서만 지운다. 제목·요약은 같은 꼴이어도 그대로 둔다."""
    env, gate = gate_env, _gate()
    env.gemini.base = {(RAMP, name): RAMP_PREFACED for name in (T, TITLE, SUMMARY)}

    [post] = env.process(gate, _make_post("1", RAMP))

    assert (post[T], post[TITLE], post[SUMMARY]) == (RAMP_BODY, RAMP_PREFACED, RAMP_PREFACED)
    assert env.gemini.sent(UPPER_MODEL) == []
    assert gate.stats == Counter(checked=3, fixed=1)


# --- 일본어 원문 글의 첫 요청 (계획서 F2-4 3.6) ---

# 일본어 원문의 짧은 글(번역만). 원문은 저장된 글을 줄인 것이고 번역은 지어낸 것
IIT = ("IIT Bombayのキャンパスには夜になると豹が出る。東北大学の青葉山キャンパスには熊が出る。再来年、IIT BombayにSemiXのクリーンルーム棟が"
       "でき、先端パッケージング分野等への投資は30M米ドルにもなり、大半が成功者からの寄付らしい。")
IIT_BAD = "IIT 봄베이 캠パス에는 밤이 되면 표범이 나타난다. 내후년에는 이곳에 세미엑스의 클린룸 동이 세워진다고 한다."
IIT_GOOD = "IIT 봄베이 캠퍼스에는 밤이 되면 표범이 나타난다. 내후년에는 이곳에 세미엑스의 클린룸 동이 세워진다고 한다."
# 중국어 원문 (가나 없음)
DUV_ZH = "中国囤了多少台光刻机，能撑多久？美国智库CTS估算，截至2026年第一季度，中国大陆累计进口约396台浸没式DUV光刻机。"


def _first_log(url, name, count):
    return "INFO", f"[품질 검사] 일본어 원문이라 첫 요청부터 상위 모델로 요청 ({name}, 이번 실행 첫 요청 {count}건째): {url}"


def _fallback_log(url, name):
    return "WARNING", f"[품질 검사] 상위 모델의 첫 요청에서 쓸 수 있는 답을 받지 못해 기본 모델로 요청합니다 ({name}): {url}"


def _base_prompts(env, *sources):
    """게이트 없이(off) 기본 모델에 보내는 첫 요청의 프롬프트: (원문, 필드) -> 프롬프트. 기록은 비워 둔다"""
    env.process(None, *[_make_post(f"base{i}", source) for i, source in enumerate(sources)])
    prompts = {(request["source"], request["field"]): request["prompt"] for request in env.gemini.requests}
    env.gemini.requests.clear()
    env.stats.clear()
    env.caplog.clear()
    return prompts


@pytest.mark.parametrize("source, names", [(IIT, [T]), (SIA, [T, TITLE, SUMMARY])], ids=["short", "long"])
def test_japanese_source_uses_upper_model_from_first_request(gate_env, source, names):
    """일본어 원문 글은 새로 만드는 필드 전부를 첫 요청부터 상위 모델로 하고, 지금의 프롬프트 끝에 공통 지시를 붙인다."""
    env, gate = gate_env, _gate()
    prompts, post = _base_prompts(env, source), _make_post("1", source)
    answers = {name: f"{PASSING[name]} " for name in names}
    env.gemini.upper = {(source, name): [answer] for name, answer in answers.items()}

    [result] = env.process(gate, post)

    assert result == {**post, **answers}
    assert env.gemini.sent(BASE_MODEL) == []
    assert env.gemini.sent(UPPER_MODEL) == [(source, name) for name in names]
    instructions = tweet_quality_check.first_request_instructions(source)
    for name, request in zip(names, env.gemini.requests):
        assert request["prompt"] == f"{prompts[(source, name)]}\n{instructions[name]}"
        assert request["config"].thinking_config.thinking_level == types.ThinkingLevel.MINIMAL
        assert request["config"].http_options.timeout == 60_000
    assert env.logs("품질 검사") == [_first_log(post["url"], name, i) for i, name in enumerate(names, 1)]
    assert env.stats["gemini_calls"] == len(names)
    assert gate.first_request_usage == Counter(calls=len(names), requests=len(names), succeeded=len(names))
    assert gate.retry_usage == Counter() and gate.retry_calls == 0
    assert gate.stats == Counter(checked=len(names))


def test_japanese_first_request_is_the_same_as_backfill(gate_env):
    """첫 요청의 모델·프롬프트·생각 수준이 과거 글 보완(summarize_with_checks)의 첫 요청과 같다. (시간 한도만 60초로 짧다)"""
    env = gate_env
    env.process(_gate(), _make_post("1", SIA))
    daily = list(env.gemini.requests)
    env.gemini.requests.clear()

    tweet_summary_backfill.summarize_with_checks(_make_post("1", SIA), Counter(), tweet_term_fix.load_terms())

    def shown(requests):
        return [(request["model"], request["prompt"], request["config"].thinking_config) for request in requests]
    assert len(daily) == 3 and shown(daily) == shown(env.gemini.requests)


@pytest.mark.parametrize("source, mode", [
    (GTE, "on"), (GOLD, "on"), (ALPHABET_KO, "on"), (DUV_ZH, "on"), (SIA, "check"), (IIT, "check"), (SIA, None),
], ids=["en_long", "en_short", "ko", "zh", "ja_check", "ja_check_short", "ja_gate_off"])
def test_other_sources_and_modes_use_base_model(gate_env, source, mode):
    """영어·한국어·중국어 원문과 check·off 는 지금과 같은 프롬프트로 기본 모델에 첫 요청을 한다."""
    env = gate_env
    prompts = _base_prompts(env, source)

    env.process(_gate(mode) if mode else None, _make_post("1", source))

    assert env.gemini.sent(UPPER_MODEL) == []
    assert {(request["source"], request["field"]): request["prompt"] for request in env.gemini.requests} == prompts
    assert all(request["config"].thinking_config is None for request in env.gemini.requests)
    assert env.stats["gemini_calls"] == len(prompts)
    assert env.logs("첫 요청") == []


def test_japanese_check_mode_saves_the_same_bytes_as_off(gate_env, monkeypatch):
    """G-14: 일본어 원문 글도 check 의 저장 값이 off 와 바이트까지 같다."""
    env = gate_env
    env.gemini.base = {(SIA, TITLE): SIA_TITLE_WON, (SIA, SUMMARY): SIA_SUMMARY_WON, (IIT, T): IIT_BAD}
    env.write_user("u1", _make_post("1", SIA), _make_post("2", IIT))
    saved = {}
    for mode in ("off", "check"):
        monkeypatch.setenv("TWEET_QUALITY_GATE", mode)
        env.gcs.store.clear()
        env.main("u1")
        saved[mode] = env.gcs.store[(BASE_YMD, AGG_FILE)]

    assert saved["check"] == saved["off"]
    assert env.gemini.sent(UPPER_MODEL) == []


def test_reused_japanese_values_are_not_requested(gate_env):
    """재사용한 필드는 일본어 원문이어도 요청하지 않는다. 없는 필드만 상위 모델로 만든다."""
    env, post = gate_env, _make_post("1", SIA)
    env.reuse = {post["url"]: {**post, T: "저장된 번역", SUMMARY: SIA_SUMMARY_WON}}

    [result] = env.process(_gate(), post)

    assert (result[T], result[TITLE], result[SUMMARY]) == ("저장된 번역", PASSING[TITLE], SIA_SUMMARY_WON)
    assert [(request["model"], request["field"]) for request in env.gemini.requests] == [(UPPER_MODEL, TITLE)]


@pytest.mark.parametrize("blocked", ["cooldown", "calls", "seconds"])
def test_japanese_first_request_uses_base_model_when_upper_model_is_blocked(gate_env, blocked):
    """재요청 쿨다운 중이거나 실행 한도(횟수·시간)가 찼으면 기본 모델과 지금의 프롬프트로 첫 요청을 한다."""
    env, gate = gate_env, _gate()
    prompts = _base_prompts(env, SIA)
    if blocked == "cooldown":
        tweet_summarizer._gemini_blocked_until_by_key["quality_retry"] = env.time.now + 1
    elif blocked == "calls":
        gate.retry_calls = 40
    else:
        gate.retry_seconds = 180.0

    env.process(gate, _make_post("1", SIA))

    assert env.gemini.sent(UPPER_MODEL) == []
    assert {(request["source"], request["field"]): request["prompt"] for request in env.gemini.requests} == prompts
    assert env.stats["gemini_calls"] == 3
    assert gate.first_request_calls == 0 and gate.first_request_usage == Counter()
    assert gate.stats == Counter(checked=3)
    assert env.logs("첫 요청") == []
    assert env.logs("상위 모델 한도") == {"cooldown": [], "calls": [_limit_log("횟수 40회")],
                                         "seconds": [_limit_log("시간 180초")]}[blocked]


@pytest.mark.parametrize("answer", [_api_error(400, "INVALID_ARGUMENT", "bad request"), None, "", " \n"],
                         ids=["api_error", "no_text", "empty", "blank"])
def test_japanese_first_request_falls_back_to_base_model_once(gate_env, answer):
    """상위 모델의 첫 답이 실패 문구나 공백뿐이면 그 필드만 기본 모델과 지금의 프롬프트로 한 번 요청한다. 호출은 2회로 센다."""
    env, gate, post = gate_env, _gate(), _make_post("1", SIA)
    prompts = _base_prompts(env, SIA)
    env.gemini.upper[(SIA, TITLE)] = [answer]
    env.gemini.base[(SIA, TITLE)] = SIA_TITLE_WON

    [result] = env.process(gate, post)

    assert result[TITLE] == SIA_TITLE_YEN      # 기본 모델의 답도 교정·검사한다
    assert [(request["model"], request["field"]) for request in env.gemini.requests] == [
        (UPPER_MODEL, T), (UPPER_MODEL, TITLE), (BASE_MODEL, TITLE), (UPPER_MODEL, SUMMARY)]
    assert env.gemini.requests[2]["prompt"] == prompts[(SIA, TITLE)]
    assert env.gemini.requests[2]["config"].thinking_config is None
    assert env.stats["gemini_calls"] == 4
    assert gate.first_request_calls == 3 and gate.first_request_usage["calls"] == 3
    assert gate.stats == Counter(checked=3, fixed=1)
    assert env.logs("기본 모델로 요청") == [_fallback_log(post["url"], TITLE)]


def test_japanese_first_request_failure_of_both_models_saves_error_text(gate_env):
    """기본 모델도 실패하면 지금처럼 실패 문구를 저장하고 더 요청하지 않는다. (다음 배치가 다시 요청한다)"""
    env, gate = gate_env, _gate()
    error = _api_error(400, "INVALID_ARGUMENT", "bad request")
    env.gemini.upper[(IIT, T)], env.gemini.base[(IIT, T)] = [error], error

    [post] = env.process(gate, _make_post("1", IIT))

    assert post[T] == tweet_summarizer.API_ERROR_TEXT
    assert [request["model"] for request in env.gemini.requests] == [UPPER_MODEL, BASE_MODEL]
    assert env.stats["gemini_calls"] == 2
    assert gate.stats == Counter()


def test_japanese_first_request_timeout_blocks_only_upper_model(gate_env):
    """첫 요청이 시간을 넘기면 재요청과 같은 쿨다운에 들어간다. 남은 필드는 기본 모델로 만들고 전역 쿨다운은 걸리지 않는다."""
    env, gate, post = gate_env, _gate(), _make_post("1", SIA)
    env.gemini.upper[(SIA, T)] = [httpx2.ReadTimeout("timed out")]
    env.gemini.base[(SIA, SUMMARY)] = SIA_SUMMARY_WON

    [result] = env.process(gate, post)

    assert [(request["model"], request["field"]) for request in env.gemini.requests] == [
        (UPPER_MODEL, T), (BASE_MODEL, T), (BASE_MODEL, TITLE), (BASE_MODEL, SUMMARY)]
    assert (result[T], result[TITLE], result[SUMMARY]) == (PASSING[T], PASSING[TITLE], SIA_SUMMARY_YEN)
    assert tweet_summarizer._gemini_blocked_until == 0.0
    assert list(tweet_summarizer._gemini_blocked_until_by_key) == ["quality_retry"]
    assert gate.stats == Counter(checked=3, fixed=1, flagged=1, unresolved=1, retry_blocked=1)


@pytest.mark.parametrize("source, name, bad, good", [
    (IIT, T, IIT_BAD, IIT_GOOD),
    (SIA, SUMMARY, SIA_SUMMARY_YEN, SIA_SUMMARY_YEN.replace("미州", "미주")),
], ids=["translation", "summary"])
@pytest.mark.parametrize("first_model", [UPPER_MODEL, BASE_MODEL])
def test_flagged_japanese_first_answer_is_retried_with_instruction_once(gate_env, source, name, bad, good, first_model):
    """첫 답이 걸리면 재요청으로 이어지고, 재요청 프롬프트에 공통 지시는 한 번만 들어간다. 기본 모델로 돌아간 첫 답도 같다."""
    env, gate = gate_env, _gate()
    prompts = _base_prompts(env, source)
    env.gemini.base[(source, name)] = bad
    env.gemini.upper[(source, name)] = [bad if first_model == UPPER_MODEL else "", good]

    [post] = env.process(gate, _make_post("1", source))

    assert post[name] == good
    instruction = tweet_quality_check.first_request_instructions(source)[name]
    retry = env.gemini.requests[-1]
    assert (retry["model"], retry["field"]) == (UPPER_MODEL, name)
    assert retry["prompt"] == "\n".join([prompts[(source, name)], instruction, tweet_quality_check.RETRY_KEEP_IDENTIFIERS,
                                         tweet_quality_check.retry_instruction(bad, source, _problem(bad, source, name), name)])
    assert retry["prompt"].count(instruction) == 1
    assert gate.stats == Counter(checked=len(prompts), flagged=1, retry_passed=1)
    assert gate.retry_calls == gate.retry_usage["calls"] == 1 and gate.first_request_calls == len(prompts)


def test_japanese_first_requests_do_not_use_up_the_call_limit(gate_env):
    """첫 요청은 횟수 한도(40회)에 넣지 않는다. 40건을 넘겨도 첫 요청과 재요청을 계속한다."""
    env, gate = gate_env, _gate()
    env.gemini.base[(GOLD, T)] = GOLD_BAD
    env.gemini.upper[(GOLD, T)] = [GOLD_GOOD]

    results = env.process(gate, *[_make_post(f"ja{i}", IIT) for i in range(42)], _make_post("en", GOLD))

    assert env.gemini.sent(UPPER_MODEL) == [(IIT, T)] * 42 + [(GOLD, T)]
    assert results[-1][T] == GOLD_GOOD
    assert (gate.first_request_calls, gate.retry_calls) == (42, 1)
    assert env.logs("상위 모델 한도") == []


def test_japanese_first_request_time_counts_toward_the_time_budget(gate_env):
    """첫 요청에 쓴 시간도 실행당 180초에 넣는다. 다 쓰면 일본어 원문의 첫 요청은 기본 모델로 하고 재요청은 하지 않는다."""
    env, gate = gate_env, _gate()
    env.gemini.seconds = {UPPER_MODEL: 45, BASE_MODEL: 100}
    env.gemini.base[(GOLD, T)] = GOLD_BAD
    env.gemini.upper[(GOLD, T)] = [GOLD_GOOD, GOLD_GOOD]
    gold, late = _make_post("en1", GOLD), _make_post("ja5", IIT)

    results = env.process(gate, *[_make_post(f"ja{i}", IIT) for i in range(3)], gold, late, _make_post("en2", GOLD))

    # 첫 요청 45초 x 3 + 재요청 45초 = 180초
    assert env.gemini.sent(UPPER_MODEL) == [(IIT, T)] * 3 + [(GOLD, T)]
    assert env.gemini.sent(BASE_MODEL) == [(GOLD, T), (IIT, T), (GOLD, T)]
    assert gate.retry_seconds == 180
    assert (results[3][T], results[5][T]) == (GOLD_GOOD, GOLD_BAD)
    assert env.logs("상위 모델 한도") == [_limit_log("시간 180초")]


def test_upper_model_usage_log_counts_japanese_first_requests_separately(gate_env, monkeypatch):
    """G-20: 일본어 원문의 첫 요청은 재요청과 따로 세고(a + b = calls), 기본 모델 호출은 섞이지 않는다."""
    env = gate_env
    monkeypatch.setenv("TWEET_QUALITY_GATE", "on")
    env.gemini.base[(GOLD, T)] = GOLD_BAD
    env.gemini.upper = {(IIT, T): [_overloaded_error(), IIT_BAD, IIT_GOOD],                          # 503 뒤 걸린 답, 재요청 통과
                        (SIA, TITLE): [_api_error(400, "INVALID_ARGUMENT", "bad request")],         # 실패 -> 기본 모델
                        (GOLD, T): [GOLD_GOOD]}
    env.write_user("u1", _make_post("1", IIT), _make_post("2", GOLD))
    env.write_user("u2", _make_post("3", SIA), _make_post("4", GTE))

    env.main("u1", "u2")

    # 상위 모델 첫 요청 4건(IIT 1, SIA 3), 재요청 2건(IIT, GOLD)
    assert len(env.gemini.sent(UPPER_MODEL)) == 7
    assert env.logs("상위 모델 사용") == [
        ("INFO", f"{MODEL_USAGE_LOG}6건 (재요청 2건, 일본어 원문 첫 요청 4건) · 성공 5건 · 실패 1건 · API 요청 7회")]
    # 첫 요청 수: 일본어 4 + 기본 모델로 돌아간 1 + 영어 4
    assert len(env.gemini.sent(BASE_MODEL)) == 5
    assert env.logs("Gemini 호출") == [("INFO", "Tweet 요약 집계 - Gemini 호출: 9회")]


@pytest.mark.parametrize("blank", ["", " \n"], ids=["empty", "blank"])
def test_upper_model_usage_log_counts_blank_answers_as_failures(gate_env, monkeypatch, blank):
    """G-20: 게이트가 쓰지 못한 빈 답은 첫 요청이든 재요청이든 성공이 아니라 실패로 센다."""
    env = gate_env
    monkeypatch.setenv("TWEET_QUALITY_GATE", "on")
    env.gemini.base[(GOLD, T)] = GOLD_BAD
    env.gemini.upper = {(IIT, T): [blank, IIT_GOOD], (GOLD, T): [blank]}
    first = _make_post("1", IIT)
    env.write_user("u1", first, _make_post("2", IIT), _make_post("3", GOLD))

    results = env.main("u1")

    assert [post[T] for post in results] == [PASSING[T], IIT_GOOD, GOLD_BAD]
    assert env.logs("쓸 수 있는 답을 받지 못해") == [_fallback_log(first["url"], T)]
    assert env.logs("상위 모델 사용") == [
        ("INFO", f"{MODEL_USAGE_LOG}3건 (재요청 1건, 일본어 원문 첫 요청 2건) · 성공 1건 · 실패 2건 · API 요청 3회")]


def test_japanese_first_request_uses_injected_client(gate_env, mocker, monkeypatch):
    """main 에 준 client 로 첫 요청도 한다."""
    env = gate_env
    env.write_user("u1", _make_post("1", IIT))
    monkeypatch.setenv("TWEET_QUALITY_GATE", "on")
    get_client = mocker.patch.object(tweet_summarizer, 'get_gemini_client', side_effect=GeminiConfigError("키 없음"))

    assert env.main("u1", client=env.gemini)[0][T] == PASSING[T]
    assert env.gemini.sent(UPPER_MODEL) == [(IIT, T)]
    get_client.assert_not_called()


def test_japanese_first_request_error_falls_back_to_base_model(gate_env, monkeypatch):
    """G-12: 첫 요청을 준비하다 예외가 나면 ERROR 를 남기고 기본 모델로 요청한다. 보내지 않은 상위 모델 요청은 세지 않는다."""
    env, gate, post = gate_env, _gate(), _make_post("1", IIT)
    monkeypatch.setattr(tweet_quality_check, "first_request_instructions", MagicMock(side_effect=RuntimeError("지시 고장")))

    [result] = env.process(gate, post)

    assert result[T] == PASSING[T]
    assert env.gemini.sent(BASE_MODEL) == [(IIT, T)] and env.gemini.sent(UPPER_MODEL) == []
    assert env.stats["gemini_calls"] == 1 and gate.first_request_calls == 0
    assert [log for log in _logs(env.caplog) if log[0] == "ERROR"] == [
        ("ERROR", f"[품질 검사] 오류가 나 기본 모델로 첫 요청을 합니다 ({T}): {post['url']} => RuntimeError: 지시 고장")]


def test_japanese_first_request_propagates_config_error(gate_env, mocker):
    """G-12: 첫 요청에서 난 설정 오류(GeminiConfigError)는 그대로 올린다. 기본 모델로 다시 해 보지 않는다."""
    get_client = mocker.patch.object(tweet_summarizer, 'get_gemini_client', side_effect=GeminiConfigError("키 없음"))

    with pytest.raises(GeminiConfigError):
        gate_env.process(_gate(), _make_post("1", IIT))
    get_client.assert_called_once()
    assert gate_env.gemini.requests == []


# --- 독립 검증에서 더한 경우 (한도·쿨다운·실패가 겹칠 때) ---

def _usage_log(retries, firsts, succeeded, requests):
    calls = retries + firsts
    return "INFO", (f"{MODEL_USAGE_LOG}{calls}건 (재요청 {retries}건, 일본어 원문 첫 요청 {firsts}건) "
                    f"· 성공 {succeeded}건 · 실패 {calls - succeeded}건 · API 요청 {requests}회")


def test_time_budget_used_up_by_japanese_first_requests_blocks_retries(gate_env, monkeypatch):
    """일본어 원문의 첫 요청만으로 180초를 다 쓰면 뒤의 걸린 필드는 영어 글도 재요청하지 못한다. 교정한 값을 저장하고 미해결·한도로 센다."""
    env = gate_env
    monkeypatch.setenv("TWEET_QUALITY_GATE", "on")
    env.gemini.seconds = {UPPER_MODEL: 45, BASE_MODEL: 1}
    env.gemini.upper[(IIT, T)] = [IIT_GOOD, IIT_GOOD, IIT_GOOD, IIT_BAD]      # 한도를 다 쓴 마지막 첫 요청의 답이 걸린다
    env.gemini.base = {(GOLD, T): GOLD_BAD, (MRAM, T): MRAM_NO_LINK, (IIT, T): f"{IIT_GOOD} "}
    ja_posts, gold, mram, late = [_make_post(f"ja{i}", IIT) for i in range(4)], *(
        _make_post(tag, source) for tag, source in (("en1", GOLD), ("en2", MRAM), ("ja4", IIT)))
    env.write_user("u1", *ja_posts)
    env.write_user("u2", gold, mram, late)

    results = env.main("u1", "u2")

    assert [post[T] for post in results] == [IIT_GOOD] * 3 + [IIT_BAD, GOLD_BAD, MRAM_FIXED, f"{IIT_GOOD} "]
    assert env.gcs.get(BASE_YMD, AGG_FILE) == results
    assert env.gemini.sent(UPPER_MODEL) == [(IIT, T)] * 4
    assert env.gemini.sent(BASE_MODEL) == [(GOLD, T), (MRAM, T), (IIT, T)]
    assert env.logs("상위 모델 한도") == [_limit_log("시간 180초")]
    assert env.logs("상위 모델로 다시 요청") == []
    assert [message.split()[3:5] for _, message in env.logs("[품질 검사 미해결]")] == [[ja_posts[3]["url"], T], [gold["url"], T]]
    assert env.logs("품질 검사 집계") == _summary_logs(checked=7, fixed=1, flagged=2, unresolved=2, retry_blocked=2)
    assert env.logs("상위 모델 사용") == [_usage_log(retries=0, firsts=4, succeeded=4, requests=4)]
    assert env.logs("Gemini 호출") == [("INFO", "Tweet 요약 집계 - Gemini 호출: 7회")]


def test_time_of_failed_upper_model_calls_counts_toward_the_budget(gate_env):
    """답을 받지 못한 상위 모델 호출의 시간도 180초에 넣는다. (느린 장애가 배치를 끌지 않게)"""
    env, gate = gate_env, _gate()
    env.gemini.seconds = {UPPER_MODEL: 60}
    env.gemini.upper = {(IIT, T): [None, ""], (GOLD, T): [None, GOLD_GOOD]}
    env.gemini.base[(GOLD, T)] = GOLD_BAD

    results = env.process(gate, _make_post("1", IIT), _make_post("2", IIT), _make_post("3", GOLD), _make_post("4", GOLD))

    assert [post[T] for post in results] == [PASSING[T], PASSING[T], GOLD_BAD, GOLD_BAD]
    assert env.gemini.sent(UPPER_MODEL) == [(IIT, T), (IIT, T), (GOLD, T)] and gate.retry_seconds == 180
    # 세 번째 글은 재요청이 실패한 것이라 "한도·쿨다운으로 재요청하지 못한 필드"에 넣지 않는다
    assert gate.stats == Counter(checked=4, flagged=2, unresolved=2, retry_blocked=1)


def test_upper_model_timeout_in_japanese_post_lets_later_posts_use_base_model(gate_env, monkeypatch):
    """
    일본어 글의 번역이 상위 모델에서 시간 초과하면 그 글의 제목·요약과 뒤의 글은 기본 모델로 만들고, 걸려도 재요청하지 않는다.
    전역 쿨다운은 걸리지 않아 배치가 끝까지 가고, 쿨다운(600초)이 지난 다음 실행은 다시 상위 모델을 쓴다.
    """
    env = gate_env
    monkeypatch.setenv("TWEET_QUALITY_GATE", "on")
    env.gemini.upper[(SIA, T)] = [httpx2.ReadTimeout("timed out")]
    env.gemini.base = {(SIA, SUMMARY): SIA_SUMMARY_WON, (GOLD, T): GOLD_BAD}
    env.write_user("u1", _make_post("1", SIA), _make_post("2", GOLD))
    env.write_user("u2", _make_post("3", GTE), _make_post("4", IIT))

    sia, gold, gte, iit = env.main("u1", "u2")

    assert (sia[T], sia[TITLE], sia[SUMMARY]) == (PASSING[T], PASSING[TITLE], SIA_SUMMARY_YEN)
    assert gold[T] == GOLD_BAD and iit[T] == PASSING[T]
    assert {name: gte[name] for name in PASSING} == PASSING
    assert env.gemini.sent(UPPER_MODEL) == [(SIA, T)]
    assert len(env.gemini.sent(BASE_MODEL)) == 8
    assert tweet_summarizer._gemini_blocked_until == 0.0
    [error] = [message for level, message in _logs(env.caplog) if level == "ERROR"]
    assert error.endswith("이후 600초 동안 'quality_retry' 용 Gemini API 호출만 건너뜁니다.")
    assert env.logs("상위 모델 한도") == [] and env.logs("상위 모델로 다시 요청") == []
    assert env.logs("품질 검사 집계") == _summary_logs(checked=8, fixed=1, flagged=2, unresolved=2, retry_blocked=2)
    assert env.logs("상위 모델 사용") == [_usage_log(retries=0, firsts=1, succeeded=0, requests=1)]
    assert env.logs("Gemini 호출") == [("INFO", "Tweet 요약 집계 - Gemini 호출: 9회")]

    env.time.now += tweet_summarizer.GEMINI_COOLDOWN
    env.write_user("u3", _make_post("5", IIT))
    env.main("u3")
    assert env.gemini.sent(UPPER_MODEL) == [(SIA, T), (IIT, T)]


def test_japanese_first_request_during_global_cooldown_calls_nothing(gate_env):
    """기본 모델이 막힌 전역 쿨다운 중에는 상위 모델도 부르지 않는다. 지금처럼 실패 문구를 저장한다."""
    env, gate = gate_env, _gate()
    tweet_summarizer._gemini_blocked_until = env.time.now + 1

    [post] = env.process(gate, _make_post("1", IIT))

    assert post[T] == tweet_summarizer.API_ERROR_TEXT
    assert env.gemini.requests == []
    assert env.stats["gemini_calls"] == 1 and gate.first_request_calls == 0 and gate.stats == Counter()


def test_gate_keeps_best_answer_when_limit_is_reached_between_retries(gate_env):
    """G-10: 필드의 첫 재요청 뒤에 한도가 차면 두 번째는 하지 않고, 그때까지 가장 적게 걸린 값(재요청한 답)을 저장한다."""
    env, gate = gate_env, _gate()
    gate.retry_calls = 39
    env.gemini.base[(IBM, T)] = IBM_BAD_2
    env.gemini.upper[(IBM, T)] = [IBM_BAD_1, "통과할 답입니다."]

    [post] = env.process(gate, _make_post("1", IBM))

    assert post[T] == IBM_BAD_1
    assert env.gemini.sent(UPPER_MODEL) == [(IBM, T)]
    assert gate.stats == Counter(checked=1, flagged=1, unresolved=1, retry_blocked=1)
    assert env.logs("상위 모델 한도") == [_limit_log("횟수 40회")]


def test_retry_instruction_is_made_from_the_corrected_answer(gate_env):
    """재요청의 지시는 Gemini 가 돌려준 글자가 아니라 교정한 값으로 만든다. (이미 고친 통화를 틀렸다고 하지 않는다)"""
    env = gate_env
    # 첫 답과 재요청한 답 모두 통화(교정된다)와 한자(걸린다)가 틀렸다
    env.gemini.upper[(SIA, SUMMARY)] = [SIA_SUMMARY_WON, SIA_SUMMARY_WON, SIA_SUMMARY_YEN.replace("미州", "미주")]
    problem = _problem(SIA_SUMMARY_YEN, SIA, SUMMARY)
    corrected, raw = (tweet_quality_check.retry_instruction(value, SIA, problem, SUMMARY) for value in (SIA_SUMMARY_YEN, SIA_SUMMARY_WON))
    assert corrected != raw

    env.process(_gate(), _make_post("1", SIA))

    retries = env.gemini.requests[3:]
    assert len(retries) == 2
    for request in retries:
        assert request["prompt"].endswith(f"\n{corrected}")


def test_passing_retry_answer_is_saved_as_is_except_preface(gate_env):
    """재요청한 답도 첫 답과 같이 다룬다: 머리말만 지우고, 통과하면 앞뒤 공백까지 그대로 저장한다."""
    env, gate = gate_env, _gate()
    env.gemini.base = {(GOLD, T): GOLD_BAD, (GTE, T): GTE_BAD}
    env.gemini.upper = {(GOLD, T): [f"다음은 한국어 번역입니다:\n\n---\n{GOLD_GOOD}"], (GTE, T): [f" {GTE_GOOD}\n\n"]}

    gold, gte = env.process(gate, _make_post("1", GOLD), _make_post("2", GTE))

    assert (gold[T], gte[T]) == (GOLD_GOOD, f" {GTE_GOOD}\n\n")
    assert gate.stats == Counter(checked=4, fixed=1, flagged=2, retry_passed=2)


def test_error_while_checking_retry_answer_keeps_raw_first_answer(gate_env, monkeypatch):
    """G-12: 재요청한 답을 검사하다 예외가 나도 Gemini 가 처음 돌려준 값(교정하기 전)이 남는다. 쓴 상위 모델 호출은 그대로 센다."""
    env, gate = gate_env, _gate()
    first_answer = f"다음은 한국어 번역입니다:\n\n---\n{GOLD_BAD}"
    env.gemini.base[(GOLD, T)] = first_answer
    monkeypatch.setattr(tweet_quality_check, "find_value_problem",
                        MagicMock(side_effect=[_problem(GOLD_BAD, GOLD, T), RuntimeError("검사 고장")]))

    [post] = env.process(gate, _make_post("1", GOLD))

    assert post[T] == first_answer
    assert [level for level, _ in _logs(env.caplog) if level == "ERROR"] == ["ERROR"]
    assert gate.retry_usage == Counter(calls=1, requests=1, succeeded=1)


def test_main_aborts_when_retry_hits_config_error(gate_env, mocker, monkeypatch):
    """G-12: 재요청에서 난 설정 오류는 main 까지 올라가 중단한다. 앞 사용자까지 저장한 누적 파일은 남고 걸린 글은 저장되지 않는다."""
    env = gate_env
    monkeypatch.setenv("TWEET_QUALITY_GATE", "on")
    env.gemini.base[(GOLD, T)] = GOLD_BAD
    env.write_user("u1", _make_post("1", MRAM))
    env.write_user("u2", _make_post("2", GOLD))
    mocker.patch.object(tweet_summarizer, 'get_gemini_client', side_effect=[env.gemini, env.gemini, GeminiConfigError("키 없음")])

    with pytest.raises(SystemExit) as exit_info:
        env.main("u1", "u2")

    assert exit_info.value.code == 1
    assert [post["id"] for post in env.gcs.get(BASE_YMD, AGG_FILE)] == ["1"]
    assert not (env.data_dir / "summarized_posts.json").exists()


def test_backfill_summarize_post_does_not_go_through_gate(gate_env, monkeypatch):
    """단건 URL CLI 의 --mode daily 가 쓰는 summarize_post 는 환경 변수가 on 이어도 게이트를 거치지 않는다. 일본어 원문도 기본 모델이다."""
    monkeypatch.setenv("TWEET_QUALITY_GATE", "on")
    env = gate_env
    env.gemini.base[(IIT, T)] = IIT_BAD

    assert tweet_summary_backfill.summarize_post(_make_post("1", IIT), Counter())[T] == IIT_BAD
    assert env.gemini.sent(BASE_MODEL) == [(IIT, T)] and env.gemini.sent(UPPER_MODEL) == []
    assert env.logs("품질 검사") == []


# 끝 줄이 아닌 곳의 링크라 자동 교정으로 되살리지 못한다 (실제로 저장된 글)
APPLE = ("#Apple reportedly plans its most new iPhones in a single year in 2027, plus its first smart glasses; Bloomberg's Mark Gurman expects "
         "at least the glasses to be unveiled at WWDC in June—though plans could change.More: \ntrendforce.com/news/  \n$AAPL")
APPLE_NO_LINK = "애플이 2027년에 연간 기준 역대 최다 신형 아이폰과 첫 스마트 안경을 출시할 계획인 것으로 알려졌습니다."


def test_gate_retries_translation_without_link_and_names_the_link(gate_env):
    """G-3: 원문의 링크가 빠진 번역도 걸리고, 재요청의 지시에 빠진 링크를 적어 준다."""
    env, gate = gate_env, _gate()
    good = f"{APPLE_NO_LINK}\n자세히 보기:\ntrendforce.com/news/\n$AAPL"
    env.gemini.base[(APPLE, T)] = APPLE_NO_LINK
    env.gemini.upper[(APPLE, T)] = [good]

    [post] = env.process(gate, _make_post("1", APPLE))

    assert post[T] == good
    assert env.gemini.requests[-1]["prompt"].endswith(f"{tweet_quality_check.RETRY_CHANGED_LINKS}\ntrendforce.com/news/")
    assert gate.stats == Counter(checked=1, flagged=1, retry_passed=1)


def test_gate_checks_other_fields_when_one_field_failed(gate_env):
    """G-9: 앞 필드의 첫 값이 실패 문구여도 같은 글의 나머지 필드는 검사하고 다시 요청한다."""
    env, gate = gate_env, _gate()
    env.gemini.base = {(RAMP, T): _api_error(400, "INVALID_ARGUMENT", "bad request"), (RAMP, TITLE): RAMP_TITLE_BAD}
    env.gemini.upper[(RAMP, TITLE)] = [RAMP_TITLE_GOOD]

    [post] = env.process(gate, _make_post("1", RAMP))

    assert (post[T], post[TITLE]) == (tweet_summarizer.API_ERROR_TEXT, RAMP_TITLE_GOOD)
    assert env.gemini.sent(UPPER_MODEL) == [(RAMP, TITLE)]
    assert gate.stats == Counter(checked=2, flagged=1, retry_passed=1)


def test_field_corrected_only_in_a_middle_answer_is_counted_once(gate_env):
    """자동 교정 집계: 첫 답과 마지막 답은 고칠 것이 없고 가운데 답만 고쳤어도 교정한 필드 하나로 센다."""
    env, gate = gate_env, _gate()
    env.gemini.base[(GOLD, T)] = GOLD_BAD
    env.gemini.upper[(GOLD, T)] = [f"다음은 한국어 번역입니다:\n\n---\n{GOLD_BAD}", GOLD_GOOD]

    [post] = env.process(gate, _make_post("1", GOLD))

    assert post[T] == GOLD_GOOD
    assert gate.stats == Counter(checked=1, fixed=1, flagged=1, retry_passed=1)


def test_process_posts_rejects_gate_with_empty_gemini_options(gate_env):
    """G-17: gemini_options 가 빈 dict 여도 함께 주면 ValueError. (extra_instructions 의 빈 dict 와 같다)"""
    with pytest.raises(ValueError, match="quality_gate"):
        tweet_summarizer.process_posts("없는 파일", [], quality_gate=_gate(), gemini_options={})


@pytest.mark.parametrize("seed", range(24))
def test_logs_and_saved_values_match_actual_calls_when_failures_are_mixed(gate_env, mocker, monkeypatch, seed):
    """
    통과·걸림·빈 답·글 없는 응답·400·503·연결 오류·시간 초과를 마구 섞어, 실제 호출 기록에서 따로 센 수와 집계 로그를 맞춰 본다.
    한도와 쿨다운도 섞인다. 필드마다 쓸 수 있는 답이 하나라도 있었으면 실패 문구나 빈 값이 저장되지 않고, 걸린 채 저장된 필드는 모두 미해결로 남는다.
    """
    env, rng = gate_env, random.Random(seed)
    monkeypatch.setenv("TWEET_QUALITY_GATE", "on")
    monkeypatch.setattr(tweet_summarizer, "QUALITY_RETRY_MAX_CALLS_PER_RUN", rng.choice([2, 5, 40]))
    monkeypatch.setattr(tweet_summarizer, "GEMINI_COOLDOWN", rng.choice([5.0, 600.0]))
    # 원문이 겹치지 않아 (원문, 필드)로 어느 글의 필드인지 알 수 있다. (#숫자는 언어 판별에서 빠진다)
    posts = [_make_post(str(i), f"{rng.choice([GOLD, IBM, GTE, RAMP, SIA, IIT, IIT, ALPHABET_KO])}\n#{i}") for i in range(12)]
    env.write_user("u1", *posts[:6])
    env.write_user("u2", *posts[6:])
    kinds = ["pass"] * 9 + ["flagged"] * 6 + ["blank", None, 400, 503, 503, "connect"] + ["timeout"] * (seed % 2)

    def generate_content(model, contents, config):
        name, source = _kind_and_text(contents)
        env.time.now += rng.choice([1, 10, 40]) if model == UPPER_MODEL else 1
        kind = rng.choice(kinds)
        answer = {"pass": PASSING[name], "flagged": f"{PASSING[name]} 램p" + rng.choice(["", " 텍sa스"]), "blank": " \n", None: None,
                  400: _api_error(400, "INVALID_ARGUMENT", "bad request"), 503: _overloaded_error(),
                  "connect": httpx2.ConnectError("끊김"), "timeout": httpx2.ReadTimeout("timed out")}[kind]
        requests.append((model, answer))
        if isinstance(answer, Exception):
            raise answer
        return _empty_response() if answer is None else _ok_response(answer)

    requests, calls, call_gemini_api = [], [], tweet_summarizer.call_gemini_api

    def record_call(prompt_text, **options):
        before = len(requests)
        answer = call_gemini_api(prompt_text, **options)
        name, source = _kind_and_text(prompt_text)
        calls.append({"key": (source, name), "upper": options.get("model") == UPPER_MODEL, "answer": answer,
                      "retry": "Your previous answer" in prompt_text, "sent": requests[before:]})
        return answer

    env.gemini.generate_content = generate_content
    mocker.patch.object(tweet_summarizer, "call_gemini_api", record_call)

    results = env.main("u1", "u2")

    def usable(call):
        return call["answer"] != tweet_summarizer.API_ERROR_TEXT and call["answer"].strip() != ""

    def flagged(value, key):
        return tweet_quality_check.find_value_problem(value, *key) is not None

    # 상위 모델: 부르기로 한 호출은 모두 실제로 요청을 보냈고, 로그의 네 수가 그 기록과 같다
    upper = [call for call in calls if call["upper"]]
    assert all(call["sent"] and {model for model, _ in call["sent"]} == {UPPER_MODEL} for call in upper)
    assert {model for call in calls if not call["upper"] for model, _ in call["sent"]} <= {BASE_MODEL}
    assert env.logs("상위 모델 사용") == [_usage_log(
        retries=sum(call["retry"] for call in upper), firsts=sum(not call["retry"] for call in upper),
        succeeded=sum(isinstance(call["sent"][-1][1], str) and call["sent"][-1][1].strip() != "" for call in upper),
        requests=sum(len(call["sent"]) for call in upper))]
    assert env.logs("Gemini 호출") == [("INFO", f"Tweet 요약 집계 - Gemini 호출: {sum(not call['retry'] for call in calls)}회")]
    assert all(call["upper"] for call in calls if call["retry"])
    assert len(env.logs("상위 모델로 다시 요청")) == sum(call["retry"] for call in upper)
    assert len(env.logs("일본어 원문이라 첫 요청부터")) == sum(not call["retry"] for call in upper)

    # 필드마다: 저장한 값과 집계
    counts, unresolved_keys = Counter(), set()
    for post in results:
        assert set(post) - {T, TITLE, SUMMARY} == {"url", "id", "created_at", "text"}      # 다른 키를 더하지 않는다
        for name in (T, TITLE, SUMMARY):
            field_calls = [call for call in calls if call["key"] == (post["text"], name)]
            if not field_calls:
                continue
            key = (post["text"], name)
            firsts, retries = ([call for call in field_calls if call["retry"] is retry] for retry in (False, True))
            answers = [call["answer"] for call in field_calls if usable(call)]
            if not usable(firsts[-1]):
                assert post[name] == firsts[-1]["answer"] and not answers and not retries
                continue
            counts["checked"] += 1
            assert post[name] in answers
            if not flagged(firsts[-1]["answer"], key):
                assert not retries and post[name] == firsts[-1]["answer"]
                continue
            counts["flagged"] += 1
            scores = [len(tweet_quality_check.find_value_problem(answer, *key)["findings"]) if flagged(answer, key) else 0
                      for answer in answers]
            assert post[name] == answers[scores.index(min(scores))]
            if min(scores) == 0:
                counts["retry_passed"] += 1
                continue
            counts["unresolved"] += 1
            unresolved_keys.add((post["url"], name))
            counts["retry_blocked"] += len(retries) < 2 and (not retries or usable(retries[-1]))
    assert env.logs("품질 검사 집계") == _summary_logs(**counts)
    assert {tuple(message.split()[3:5]) for _, message in env.logs("[품질 검사 미해결]")} == unresolved_keys
    assert len(env.logs("상위 모델 한도")) <= 1
    assert env.gcs.get(BASE_YMD, AGG_FILE) == results


# --- 재요청에만 넣는 식별자 지시 (RETRY_KEEP_IDENTIFIERS) ---

# 자동 교정으로 되살리지 못하는 링크와 国内(DOMESTIC_WORDS_INSTRUCTION 이 붙는다)가 있는 일본어 원문의 긴 글
SIA_LINK = f"{SIA}\n\n国内の動向は semiconductors.org/news/ を参照。"
RETRY_PROMPT_CASES = [
    # 언어, 원문, 필드, 걸리는 값, 사유 (금액은 일본어 원문만, 링크는 번역만 본다)
    ("en", GTE, (T, TITLE, SUMMARY), "트레이ダー의 포지션을 추적합니다.", "mixed_script"),
    ("en", GTE, (T, TITLE, SUMMARY), "GTE has launched Edge.", "non_korean"),
    ("en", APPLE, (T,), APPLE_NO_LINK, "link_changed"),
    ("ja", SIA, (T, TITLE, SUMMARY), "블룸버グ에 따르면 반도체 판매가 늘었습니다.", "mixed_script"),
    ("ja", SIA, (T, TITLE, SUMMARY), "10月の世界半導体販売", "non_korean"),
    ("ja", SIA, (T, TITLE, SUMMARY), "10월 세계 반도체 판매액은 500억 달러였습니다.", "amount_mismatch"),
    ("ja", SIA_LINK, (T,), "10월 세계 반도체 판매액이 2.5배로 늘었습니다.", "link_changed"),
    ("ko", ALPHABET_KO, (TITLE, SUMMARY), "JP모건, 알파벳을 2027년 탑픽으로 선ding", "mixed_script"),
    ("zh", DUV_ZH, (T,), "중국이 확보한 노광기는 약 396台입니da.", "mixed_script"),
]


@pytest.mark.parametrize("source, name, bad, reason", [
    pytest.param(source, name, bad, reason, id=f"{lang}-{name}-{reason}")
    for lang, source, names, bad, reason in RETRY_PROMPT_CASES for name in names])
def test_every_retry_prompt_has_identifier_instruction_between_the_others(gate_env, source, name, bad, reason):
    """
    G-3: 원문 언어·필드·사유와 관계없이 모든 재요청(두 번째 포함)에 식별자 지시가 한 번 들어간다. 자리는 첫 요청 지시 뒤, 사유별 지시 앞이다.
    같은 글의 첫 요청에는 없다.
    """
    env, gate = gate_env, _gate()
    prompts, problem = _base_prompts(env, source), _problem(bad, source, name)
    assert problem["reason"] == reason
    japanese = tweet_quality_check.has_kana(source)
    env.gemini.base[(source, name)] = bad
    env.gemini.upper[(source, name)] = [bad] * (2 if japanese else 1) + ["통과하는 답입니다. semiconductors.org/news/ trendforce.com/news/"]

    env.process(gate, _make_post("1", source))

    first_instructions, keep = tweet_quality_check.first_request_instructions(source), tweet_quality_check.RETRY_KEEP_IDENTIFIERS
    firsts, retries = env.gemini.requests[:-2], env.gemini.requests[-2:]
    assert gate.retry_calls == 2 and [(retry["model"], retry["field"]) for retry in retries] == [(UPPER_MODEL, name)] * 2
    for retry in retries:
        assert retry["prompt"] == "\n".join([prompts[(source, name)], first_instructions[name], keep,
                                             tweet_quality_check.retry_instruction(bad, source, problem, name)])
        assert retry["prompt"].count(keep) == 1
    first_prompts = [request["prompt"] for request in firsts if request["field"] == name]
    assert first_prompts == [f"{prompts[(source, name)]}\n{first_instructions[name]}" if japanese else prompts[(source, name)]]


def test_first_requests_have_no_identifier_instruction(gate_env):
    """첫 요청(기본 모델, 일본어 원문의 상위 모델, 거기서 기본 모델로 돌아간 것)에는 원문에 티커·모델 이름이 있어도 식별자 지시가 없다."""
    env, gate = gate_env, _gate()
    env.gemini.upper[(IIT, T)] = [""]      # 기본 모델로 돌아간다
    sources = [GTE, IBM, ALPHABET_KO, DUV_ZH, SIA, IIT, "Kimi K3.1 Pro と gpt-oss-120b を比べた。$NVDA", "gpt-oss-120b vs Three.js, $NKE"]

    env.process(gate, *[_make_post(str(i), source) for i, source in enumerate(sources)])

    assert (len(env.gemini.sent(BASE_MODEL)), len(env.gemini.sent(UPPER_MODEL)), gate.retry_calls) == (9, 5, 0)
    for request in env.gemini.requests:
        assert tweet_quality_check.RETRY_KEEP_IDENTIFIERS not in request["prompt"] and "one more exception" not in request["prompt"]


# --- 일본어가 아닌 원문의 금액 자릿수 검사 (QualityGate.english_amounts, TWEET_EN_AMOUNT_CHECK. 계획서 I3-8 3.4 ~ 3.6) ---

# 원문과 틀린 값은 실제로 저장된 글이다. 짧은 글(번역만)
FAB = ("Samsung and TSMC alone committing more than $400 Billion to build chips in the USA. \n"
       "AI is the catalyst to re-industrialize America. ")
FAB_BAD = "삼성과 TSMC 두 회사만 해도 미국 내 반도체 생산에 400억 달러 이상을 투자하기로 한 가운데, AI는 미국의 재산업화를 이끌고 있습니다."
FAB_GOOD = FAB_BAD.replace("400억", "4,000억")
FAB_FINDING = "'400억 달러' (400억 달러): 원문의 $400 Billion 과 자릿수가 다른 금액"
# 긴 글. 번역에서 금액 셋 중 하나만 틀림
ANDURIL = ("Anduril has grown from a $1 billion startup in 2019 to one of America's most valuable defense companies.\n\n"
           "At $90 billion, it's worth more than Northrop Grumman, maker of the B-21 stealth bomber.\n\n"
           "It's now in talks at $105 billion, and it expects to IPO in the next few years.")
ANDURIL_BAD = ("앤두릴은 2019년 10억 달러 가치의 스타트업에서 미국의 가장 가치 있는 방위산업체 중 하나로 성장했습니다.\n\n"
               "900억 달러의 가치로, 이 기업은 노스롭 그루만보다 더 가치가 높습니다.\n\n현재 105억 달러 규모의 투자를 논의 중입니다.")
ANDURIL_GOOD = ANDURIL_BAD.replace("105억", "1,050억")
ANDURIL_GUIDE = "$105 billion = 1,050억 달러; $1 billion = 10억 달러; $90 billion = 900억 달러"
# 긴 글. 제목의 금액이 틀림
SHALUN = ("Taiwan President Lai Ching-te (賴清德) said public-private investments will top US$100 billion over the next decade to build at least "
          "2GW of advanced computing infrastructure and a sovereign AI model platform in Taiwan, during the groundbreaking ceremony for the "
          "Shalun Smart Innovation Computing Center, media report.")
SHALUN_BAD, SHALUN_GOOD = (f"대만, {amount} 달러 규모 AI 인프라 투자 발표" for amount in ("100억", "1,000억"))
# 긴 글. 요약에서 금액 셋 중 둘이 틀림
KALSHI = ("Kalshi now has pre-IPO perpetual futures on \n@liquidtrading\n, trading 24/7 at about a $47 billion valuation\n\n"
          "Kalshi's valuation is up 20x in 16 months:\n\n"
          "Jun‘25: $2 billion\nOct‘25: $5 billion\nDec‘25: $11 billion\nMay‘26: $22 billion\nOct‘26: $40 billion")
KALSHI_BAD_2 = "* 2025년 6월 20억 달러였던 가치는 2026년 10월 기준 40억 달러를 거쳐 현재 47억 달러 규모로 커졌습니다."
KALSHI_BAD_1 = KALSHI_BAD_2.replace("40억", "400억")
KALSHI_GOOD = KALSHI_BAD_1.replace("47억", "470억")
KALSHI_GUIDE = ("$40 billion = 400억 달러; $47 billion = 470억 달러; $2 billion = 20억 달러; $5 billion = 50억 달러; "
                "$11 billion = 110억 달러; $22 billion = 220억 달러")


def _english_gate(mode="on"):
    return tweet_summarizer.QualityGate(mode, tweet_term_fix.load_terms(), english_amounts=True)


@pytest.mark.parametrize("source, name, bad, good, guide", [
    (ANDURIL, T, ANDURIL_BAD, ANDURIL_GOOD, ANDURIL_GUIDE),
    (SHALUN, TITLE, SHALUN_BAD, SHALUN_GOOD, "US$100 billion = 1,000억 달러"),
    (KALSHI, SUMMARY, KALSHI_BAD_2, KALSHI_GOOD, KALSHI_GUIDE),
], ids=["translation", "title", "summary"])
def test_english_amount_retries_only_the_flagged_field(gate_env, source, name, bad, good, guide):
    """
    자릿수가 틀린 필드만 상위 모델로 다시 요청하고 통과한 답을 저장한다. 재요청 프롬프트의 끝은 자릿수 지시와 원문 금액의 한국어 표기다.
    기본 모델 첫 요청의 프롬프트는 게이트가 없을 때와 같다.
    """
    env, gate = gate_env, _english_gate()
    prompts = _base_prompts(env, source)
    env.gemini.base[(source, name)] = bad
    env.gemini.upper[(source, name)] = [good]

    [post] = env.process(gate, _make_post("1", source))

    assert post == {**_make_post("1", source), **PASSING, name: good}
    firsts, retry = env.gemini.requests[:-1], env.gemini.requests[-1]
    assert [(first["model"], first["prompt"]) for first in firsts] == [(BASE_MODEL, prompt) for prompt in prompts.values()]
    assert (retry["model"], retry["field"]) == (UPPER_MODEL, name)
    assert retry["prompt"] == "\n".join([
        prompts[(source, name)], tweet_quality_check.first_request_instructions(source)[name], tweet_quality_check.RETRY_KEEP_IDENTIFIERS,
        f"{tweet_quality_check.RETRY_WRONG_AMOUNT_DIGITS} In Korean, some of the amounts in the text are: {guide}"])
    assert gate.stats == Counter(checked=3, flagged=1, retry_passed=1)
    assert gate.retry_calls == 1 and gate.retry_usage == Counter(calls=1, requests=1, succeeded=1)


def test_gate_without_english_amounts_does_not_flag_them(gate_env):
    """english_amounts 의 기본값(False)에서는 같은 글이 걸리지 않고 상위 모델을 부르지 않는다."""
    env, gate = gate_env, _gate()
    assert gate.english_amounts is False
    env.gemini.base = {(FAB, T): FAB_BAD, (ANDURIL, T): ANDURIL_BAD, (SHALUN, TITLE): SHALUN_BAD, (KALSHI, SUMMARY): KALSHI_BAD_2}

    fab, anduril, shalun, kalshi = env.process(
        gate, *[_make_post(str(i), source) for i, source in enumerate((FAB, ANDURIL, SHALUN, KALSHI))])

    assert (fab[T], anduril[T], shalun[TITLE], kalshi[SUMMARY]) == (FAB_BAD, ANDURIL_BAD, SHALUN_BAD, KALSHI_BAD_2)
    assert env.gemini.sent(UPPER_MODEL) == [] and gate.stats == Counter(checked=10)
    assert env.logs("품질 검사") == []


def test_english_amounts_does_not_change_japanese_posts(gate_env):
    """일본어 원문 글은 english_amounts 와 관계없이 요청(모델·프롬프트)·저장 값·로그가 같다."""
    env, runs = gate_env, []
    for gate in (_gate(), _english_gate()):
        env.gemini.requests.clear()
        env.caplog.clear()
        env.reuse.clear()
        env.gemini.upper = {(SIA, TITLE): ["10월 세계 반도체 판매액 500억 달러", "10월 세계 반도체 판매액 29조 원"],
                            (SIA, SUMMARY): [SIA_SUMMARY_YEN] * 3, (IIT, T): [IIT_BAD, IIT_GOOD]}
        posts = env.process(gate, _make_post("1", SIA), _make_post("2", IIT))
        runs.append((posts, [(request["model"], request["prompt"]) for request in env.gemini.requests], _logs(env.caplog), gate.stats))

    assert runs[0] == runs[1]
    posts, requests, _, stats = runs[0]
    assert posts[0][TITLE] == "10월 세계 반도체 판매액 29조 엔" and posts[1][T] == IIT_GOOD
    assert len(requests) == 8 and stats == Counter(checked=4, fixed=1, flagged=3, retry_passed=2, unresolved=1)


def test_english_amount_unresolved_saves_least_flagged_answer(gate_env):
    """끝까지 걸리면 가장 적게 걸린 값을 저장하고 WARNING 을 남긴다. 두 번째 재요청의 지시는 직전 답이 틀린 금액을 먼저 적는다."""
    env, gate = gate_env, _english_gate()
    env.gemini.base[(KALSHI, SUMMARY)] = KALSHI_BAD_2
    env.gemini.upper[(KALSHI, SUMMARY)] = [KALSHI_BAD_1, KALSHI_BAD_2, KALSHI_GOOD]
    post = _make_post("1", KALSHI)

    [result] = env.process(gate, post)

    assert result[SUMMARY] == KALSHI_BAD_1
    assert env.gemini.sent(UPPER_MODEL) == [(KALSHI, SUMMARY)] * 2
    assert env.gemini.requests[-1]["prompt"].endswith(
        " In Korean, some of the amounts in the text are: $47 billion = 470억 달러; $2 billion = 20억 달러; $5 billion = 50억 달러; "
        "$11 billion = 110억 달러; $22 billion = 220억 달러; $40 billion = 400억 달러")
    forty, forty_seven = (f"'{amount} 달러' ({word}): 원문의 {original} billion 과 자릿수가 다른 금액" for amount, word, original in (
        ("40억", "40억 달러를", "$40"), ("47억", "47억 달러", "$47")))
    assert env.logs("[품질 검사") == [
        _flagged_log(post["url"], SUMMARY, f"{forty}; {forty_seven}", 1, 1),
        _flagged_log(post["url"], SUMMARY, forty_seven, 2, 2),
        ("WARNING", f"[품질 검사 미해결] {post['url']} {SUMMARY} amount_mismatch: {forty_seven}")]
    assert gate.stats == Counter(checked=3, flagged=1, unresolved=1)


@pytest.mark.parametrize("used, limit", [({"retry_calls": 39}, "횟수 40회"), ({"retry_seconds": 175.0}, "시간 180초")], ids=["calls", "seconds"])
def test_english_amount_retries_share_the_run_limit(gate_env, used, limit):
    """금액의 재요청도 실행당 횟수·시간 한도에 들어가고, 한도를 다 쓰면 멈춰 첫 값을 저장한다."""
    env, gate = gate_env, _english_gate()
    for name, value in used.items():
        setattr(gate, name, value)
    env.gemini.seconds[UPPER_MODEL] = 5
    env.gemini.base[(FAB, T)] = FAB_BAD
    env.gemini.upper[(FAB, T)] = [FAB_GOOD] * 2

    results = env.process(gate, _make_post("1", FAB), _make_post("2", FAB))

    assert [post[T] for post in results] == [FAB_GOOD, FAB_BAD]
    assert env.gemini.sent(UPPER_MODEL) == [(FAB, T)]
    assert env.logs("상위 모델 한도") == [_limit_log(limit)] and len(env.logs("미해결")) == 1
    assert gate.stats == Counter(checked=2, flagged=2, retry_passed=1, unresolved=1, retry_blocked=1)


def test_english_amount_in_check_mode_is_only_logged(gate_env, monkeypatch):
    """TWEET_QUALITY_GATE=check 에서는 금액이 걸려도 로그와 집계만 남고, 값은 그대로이며 다시 요청하지 않는다."""
    env = gate_env
    monkeypatch.setenv("TWEET_QUALITY_GATE", "check")
    monkeypatch.delenv("TWEET_EN_AMOUNT_CHECK", raising=False)
    env.gemini.base[(FAB, T)] = FAB_BAD
    post = _make_post("1", FAB)
    env.write_user("u1", post)

    assert env.main("u1", gcs_mode=False)[0][T] == FAB_BAD

    assert env.gemini.sent(UPPER_MODEL) == []
    assert env.logs("품질 검사") == [("INFO", f"[품질 검사] 걸림 ({T}: {FAB_FINDING}) → 관찰만 함: {post['url']}"),
                                 *_summary_logs(checked=1, flagged=1)]


@pytest.mark.parametrize("mode", ["on", "check"])
@pytest.mark.parametrize("value, checked, shown", [
    (None, True, None), ("", True, None), ("  ", True, None), ("on", True, None), (" ON ", True, None),
    ("off", False, None), (" OFF\n", False, None),
    ("offf", False, "offf"), (" No ", False, "no"), ("0", False, "0"), ("check", False, "check"),
    ("On", True, None), ("\t\n", True, None), (" OFF ", False, None), ("false", False, "false"), ("true", False, "true"),
])
def test_build_quality_gate_reads_english_amount_check(monkeypatch, caplog, mode, value, checked, shown):
    """변수가 없거나 비어 있으면 켜고, 모르는 값이면 끄고 WARNING. 앞뒤 공백과 대소문자는 무시한다. 게이트의 나머지는 그대로 돈다."""
    monkeypatch.setenv("TWEET_QUALITY_GATE", mode)
    if value is None:
        monkeypatch.delenv("TWEET_EN_AMOUNT_CHECK", raising=False)
    else:
        monkeypatch.setenv("TWEET_EN_AMOUNT_CHECK", value)

    gate = tweet_summarizer.build_quality_gate()

    assert (gate.mode, gate.english_amounts) == (mode, checked)
    assert _logs(caplog) == ([] if shown is None else [
        ("WARNING", f"[품질 검사] TWEET_EN_AMOUNT_CHECK 의 값을 알 수 없어 영어 원문의 금액 검사를 끕니다: '{shown}' (on·off 중 하나)")])


@pytest.mark.parametrize("mode, levels", [("off", []), ("offf", ["WARNING"])])
def test_english_amount_check_is_not_read_when_gate_is_off(monkeypatch, caplog, mode, levels):
    """게이트가 꺼지면 금액 검사 변수의 값이 이상해도 그 WARNING 은 남기지 않는다. (용어 목록을 읽지 못한 때도 같다)"""
    monkeypatch.setenv("TWEET_QUALITY_GATE", mode)
    monkeypatch.setenv("TWEET_EN_AMOUNT_CHECK", "offf")

    assert tweet_summarizer.build_quality_gate() is None
    assert [record.levelname for record in caplog.records] == levels

    caplog.clear()
    monkeypatch.setenv("TWEET_QUALITY_GATE", "on")
    monkeypatch.setattr(tweet_term_fix, "load_terms", MagicMock(side_effect=ValueError("형식 오류")))
    assert tweet_summarizer.build_quality_gate() is None
    assert "TWEET_EN_AMOUNT_CHECK" not in caplog.text and [record.levelname for record in caplog.records] == ["ERROR"]


def test_main_checks_english_amounts_by_default_and_reads_environment_on_each_call(gate_env, monkeypatch):
    """두 환경 변수가 없는 운영 기본값에서 금액을 검사한다. main 을 부를 때마다 읽으며, off 면 이 검사만 꺼지고 나머지 검사는 돈다."""
    env = gate_env
    monkeypatch.delenv("TWEET_QUALITY_GATE")
    env.gemini.base = {(FAB, T): FAB_BAD, (GOLD, T): GOLD_BAD}
    env.write_user("u1", _make_post("1", FAB), _make_post("2", GOLD))
    for value, expected in ((None, FAB_GOOD), ("off", FAB_BAD), ("on", FAB_GOOD), ("0", FAB_BAD)):
        env.gemini.upper = {(FAB, T): [FAB_GOOD], (GOLD, T): [GOLD_GOOD]}
        if value is None:
            monkeypatch.delenv("TWEET_EN_AMOUNT_CHECK", raising=False)
        else:
            monkeypatch.setenv("TWEET_EN_AMOUNT_CHECK", value)

        assert [post[T] for post in env.main("u1", gcs_mode=False)] == [expected, GOLD_GOOD], value


# 영어 원문 금액 검사의 연결부: 사유가 바뀌는 재요청, 다른 사유와 함께 걸린 경우, 예외, 실행 한도·쿨다운의 공유, 배치 로그

# 줄 가운데의 링크는 자동 교정으로 되살아나지 않는다
FAB_LINKED = f"{FAB}\nMore: trendforce.com/news/ for details"
FAB_LINKED_GOOD = f"{FAB_GOOD} trendforce.com/news/ 참고"
FAB_NON_KOREAN = "三星電子 台積電 米国 半導体 工場 投資 400억 달러"
FAB_GUIDE = "$400 Billion = 4,000억 달러"
MIXED_PREFIX = "블룸버グ에 따르면 "
MIXED_FINDING = "'グ' (블룸버グ에): 한글 바로 뒤의 가나"
# 일본어 원문인데 금액을 $ 로 쓴 글. 영어 원문의 검사였다면 "5억 달러" 가 걸린다
JA_DOLLAR = "東芝は$5 billionを投資すると発表した。"
JA_DOLLAR_BAD = "도시바는 5억 달러를 투자한다고 발표했다."


def _digits(guide=FAB_GUIDE):
    return f"{tweet_quality_check.RETRY_WRONG_AMOUNT_DIGITS} In Korean, some of the amounts in the text are: {guide}"


def _retry_tails(env, source, name):
    """그 필드의 재요청 프롬프트에서 RETRY_KEEP_IDENTIFIERS 뒤에 붙은 지시 (요청 순서대로)"""
    marker = f"\n{tweet_quality_check.RETRY_KEEP_IDENTIFIERS}\n"
    return [request["prompt"].partition(marker)[2] for request in env.gemini.requests
            if (request["source"], request["field"], request["model"]) == (source, name, UPPER_MODEL)]


def test_english_amount_retry_instruction_follows_the_new_reason(gate_env):
    """재요청 답에서 금액이 고쳐졌지만 다른 사유로 걸리면, 다음 지시는 그 사유의 것이고 금액 지시는 빠진다."""
    env, gate = gate_env, _english_gate()
    env.gemini.base[(FAB, T)] = FAB_BAD
    env.gemini.upper[(FAB, T)] = [MIXED_PREFIX + FAB_GOOD, FAB_GOOD]
    post = _make_post("1", FAB)

    [result] = env.process(gate, post)

    assert result[T] == FAB_GOOD
    assert _retry_tails(env, FAB, T) == [_digits(), tweet_quality_check.RETRY_BROKEN_WORDS]
    assert env.logs("다시 요청") == [_flagged_log(post["url"], T, FAB_FINDING, 1, 1),
                                 _flagged_log(post["url"], T, MIXED_FINDING, 2, 2)]
    assert gate.stats == Counter(checked=1, flagged=1, retry_passed=1)


def test_english_amount_with_mixed_script_through_gate(gate_env):
    """
    다른 문자 섞임과 금액이 함께 걸리면 로그에 둘 다 실리고, 재요청에 낱말 지시와 금액 지시를 차례로 넣는다.
    끝까지 걸리면 가장 적게 걸린 값(금액만 틀린 값)을 저장하고 사유는 amount_mismatch 다.
    """
    env, gate = gate_env, _english_gate()
    both = MIXED_PREFIX + FAB_BAD
    env.gemini.base[(FAB, T)] = both
    env.gemini.upper[(FAB, T)] = [FAB_BAD, both]
    post = _make_post("1", FAB)

    [result] = env.process(gate, post)

    assert result[T] == FAB_BAD
    assert _retry_tails(env, FAB, T) == [f"{tweet_quality_check.RETRY_BROKEN_WORDS}\n{_digits()}", _digits()]
    assert env.logs("[품질 검사") == [
        _flagged_log(post["url"], T, f"{MIXED_FINDING}; {FAB_FINDING}", 1, 1),
        _flagged_log(post["url"], T, FAB_FINDING, 2, 2),
        ("WARNING", f"[품질 검사 미해결] {post['url']} {T} amount_mismatch: {FAB_FINDING}")]


def test_english_amount_with_missing_link_through_gate(gate_env):
    """금액과 링크가 함께 걸리면 금액 지시 다음에 링크 지시를 넣는다. 금액만 고치고 링크를 뺀 답은 다시 요청한다."""
    env, gate = gate_env, _english_gate()
    env.gemini.base[(FAB_LINKED, T)] = FAB_BAD
    env.gemini.upper[(FAB_LINKED, T)] = [FAB_GOOD, FAB_LINKED_GOOD]

    [post] = env.process(gate, _make_post("1", FAB_LINKED))

    links = f"{tweet_quality_check.RETRY_CHANGED_LINKS}\ntrendforce.com/news/"
    assert post[T] == FAB_LINKED_GOOD
    assert _retry_tails(env, FAB_LINKED, T) == [f"{_digits()}\n{links}", links]
    assert gate.stats == Counter(checked=1, flagged=1, retry_passed=1)


def test_english_amount_is_not_checked_on_non_korean_answer(gate_env, mocker):
    """한국어가 아닌 답은 금액을 대조하지 않는다. 한국어로 다시 받은 답의 금액이 틀리면 그때 금액 지시를 넣는다."""
    env, gate = gate_env, _english_gate()
    spy = mocker.spy(tweet_amount_check_en, "find_wrong_amounts")
    env.gemini.base[(FAB, T)] = FAB_NON_KOREAN
    env.gemini.upper[(FAB, T)] = [FAB_BAD, FAB_GOOD]

    [post] = env.process(gate, _make_post("1", FAB))

    assert post[T] == FAB_GOOD
    assert _retry_tails(env, FAB, T) == [tweet_quality_check.RETRY_NON_KOREAN_ANSWER, _digits()]
    assert FAB_NON_KOREAN not in [call.args[0] for call in spy.call_args_list]
    assert "자릿수" not in env.logs("다시 요청")[0][1]


def test_english_amounts_keeps_japanese_dollar_amount_out_of_gate(gate_env):
    """일본어 원문 글의 $ 금액은 english_amounts 인 게이트에서도 영어 원문의 검사를 하지 않는다."""
    env, gate = gate_env, _english_gate()
    env.gemini.upper[(JA_DOLLAR, T)] = [JA_DOLLAR_BAD]

    [post] = env.process(gate, _make_post("1", JA_DOLLAR))

    assert post[T] == JA_DOLLAR_BAD
    assert env.gemini.sent(UPPER_MODEL) == [(JA_DOLLAR, T)] and env.gemini.sent(BASE_MODEL) == []
    assert gate.stats == Counter(checked=1) and gate.retry_calls == 0


@pytest.mark.parametrize("broken, value_index", [("find_wrong_amounts", 0), ("amount_guide", 0), ("find_wrong_amounts", 1)],
                         ids=["first_check", "guide", "retry_answer_check"])
def test_english_amount_check_error_keeps_first_answer_and_batch_goes_on(gate_env, monkeypatch, broken, value_index):
    """
    영어 금액 검사·안내에서 예외가 나면(첫 검사, 재요청 지시, 재요청 답의 검사) 그 필드는 Gemini 가 처음 돌려준 값 그대로 두고
    ERROR 를 남긴 뒤 다음 글을 처리한다.
    """
    env, gate = gate_env, _english_gate()
    first = f"다음은 번역본입니다:\n\n---\n{FAB_BAD}"         # 교정되는 값. 예외가 나면 교정 전의 값이 남아야 한다
    retried = f"{FAB_GOOD} 다시 받은 답"
    env.gemini.base = {(FAB, T): first, (SHALUN, TITLE): SHALUN_BAD}
    env.gemini.upper = {(FAB, T): [retried], (SHALUN, TITLE): [SHALUN_GOOD]}
    original, seen = getattr(tweet_amount_check_en, broken), []
    target = (FAB_BAD, retried)[value_index]

    def fail_on_target(value, source):
        if source == FAB and value == target:
            seen.append(value)
            raise RuntimeError("금액 검사 고장")
        return original(value, source)

    monkeypatch.setattr(tweet_amount_check_en, broken, fail_on_target)
    fab_post = _make_post("1", FAB)

    fab, shalun = env.process(gate, fab_post, _make_post("2", SHALUN))

    assert seen == [target]
    assert fab == {**fab_post, T: first}
    assert shalun[TITLE] == SHALUN_GOOD
    [record] = [record for record in env.caplog.records if record.levelname == "ERROR"]
    assert record.getMessage() == (f"[품질 검사] 오류가 나 Gemini 가 처음 돌려준 값을 그대로 둡니다 ({T}): {fab_post['url']} "
                                   f"=> RuntimeError: 금액 검사 고장")


@pytest.mark.parametrize("used, seconds, limit", [({"retry_calls": 39}, 0, "횟수 40회"), ({"retry_seconds": 175.0}, 5, "시간 180초")],
                         ids=["calls", "seconds"])
def test_english_amount_retry_uses_up_limit_of_japanese_first_request(gate_env, used, seconds, limit):
    """금액의 재요청이 한도를 다 쓰면 뒤의 일본어 원문 글은 첫 요청을 기본 모델로 한다."""
    env, gate = gate_env, _english_gate()
    for name, value in used.items():
        setattr(gate, name, value)
    env.gemini.seconds[UPPER_MODEL] = seconds
    env.gemini.base[(FAB, T)] = FAB_BAD
    env.gemini.upper[(FAB, T)] = [FAB_GOOD]

    env.process(gate, _make_post("1", FAB), _make_post("2", IIT))

    assert env.gemini.sent(UPPER_MODEL) == [(FAB, T)]
    assert env.gemini.sent(BASE_MODEL) == [(FAB, T), (IIT, T)]
    assert gate.first_request_calls == 0
    assert env.logs("상위 모델 한도") == [_limit_log(limit)]


def test_english_amount_retry_timeout_cools_down_upper_model_only(gate_env):
    """금액의 재요청이 시간을 넘기면 상위 모델만 쿨다운에 들어간다. 뒤의 금액 필드는 다시 요청하지 않고 첫 값을 저장한다."""
    env, gate = gate_env, _english_gate()
    env.gemini.base[(FAB, T)] = FAB_BAD
    env.gemini.upper[(FAB, T)] = [httpx2.ReadTimeout("timed out"), FAB_GOOD]

    results = env.process(gate, _make_post("1", FAB), _make_post("2", FAB), _make_post("3", IIT))

    assert [post[T] for post in results[:2]] == [FAB_BAD, FAB_BAD]
    assert env.gemini.sent(UPPER_MODEL) == [(FAB, T)]
    assert env.gemini.sent(BASE_MODEL) == [(FAB, T), (FAB, T), (IIT, T)]
    assert tweet_summarizer._gemini_blocked_until == 0.0
    assert gate.stats == Counter(checked=3, flagged=2, unresolved=2, retry_blocked=1)
    assert env.logs("상위 모델 한도") == []


def test_main_logs_english_amount_retry_in_the_usual_form(gate_env, monkeypatch):
    """main 의 걸림 로그에 "자릿수가 다른 금액" 이 실리고, 집계 여섯 줄과 상위 모델 사용 한 줄의 형식은 그대로다."""
    env = gate_env
    monkeypatch.delenv("TWEET_QUALITY_GATE")
    env.gemini.base[(FAB, T)] = FAB_BAD
    env.gemini.upper[(FAB, T)] = [FAB_GOOD]
    post = _make_post("1", FAB)
    env.write_user("u1", post)

    env.main("u1", gcs_mode=False)

    assert env.logs("품질 검사") == [_flagged_log(post["url"], T, FAB_FINDING, 1, 1),
                                 *_summary_logs(checked=1, flagged=1, retry_passed=1)]
    assert env.logs("상위 모델 사용") == [
        ("INFO", f"{MODEL_USAGE_LOG}1건 (재요청 1건, 일본어 원문 첫 요청 0건) · 성공 1건 · 실패 0건 · API 요청 1회")]


def test_english_amount_check_variable_of_the_shell_does_not_leak_into_tests(monkeypatch):
    """tests/conftest.py 가 TWEET_EN_AMOUNT_CHECK 를 지우므로, 게이트만 켠 테스트는 셸의 값과 관계없이 운영 기본값(검사함)이다."""
    assert "TWEET_EN_AMOUNT_CHECK" not in os.environ
    monkeypatch.setenv("TWEET_QUALITY_GATE", "on")

    assert tweet_summarizer.build_quality_gate().english_amounts is True


# ---------------------------------------------------------------------------
# 첨부 사진 읽기 (call_gemini_api 의 max_output_tokens, read_image_text, process_posts 의 이어받기, main 의 사진 단계)
#   - 테스트 이름의 c1·s1 은 개발 계획서(F2-3) 5.1 의 항목 번호 C-1·S-1 이다. (위 절들의 C-1·G-1 은 다른 계획서의 번호)
#   - 실제 process_posts·call_gemini_api·ImageTextReader 를 쓰고 Gemini 클라이언트·내려받기·GCS·시계만 가짜로 바꾼다.
#   - tests/conftest.py 가 TWEET_IMAGE_TEXT=off 를 기본으로 걸므로 photo_env 가 변수를 지워 운영 기본값(on)으로 돌린다.
#   - 스레드 테스트는 잠들지 않고 Barrier·Event(시간 한도 있음)로 순서를 정한다.
# ---------------------------------------------------------------------------

IMAGE_KEY = "image_text"
PHOTO_WAIT = 10     # 스레드가 서로 기다리는 시간 한도(초). 구현이 틀렸을 때 pytest 가 멈추지 않게 한다


def _photo(name):
    return f"https://pbs.twimg.com/media/{name}?format=jpg&name=large"


def _item(name):
    """PhotoGemini 의 기본 답이 저장된 모습"""
    return {"url": _photo(name), "description": f"{name} 사진의 설명이다.", "text": f"{name} 사진의 글"}


def _photo_answer(name):
    item = _item(name)
    return f"{tweet_image_text.SUMMARY_MARKER}\n{item['description']}\n\n{tweet_image_text.TEXT_MARKER}\n{item['text']}"


def _photo_post(tag, text, names, **extra):
    return _make_post(tag, text, image_urls=[_photo(name) for name in names], **extra)


def _without_image_texts(posts):
    return [{key: value for key, value in post.items() if key != "image_texts"} for post in posts]


def _cut_response(text, reason=types.FinishReason.MAX_TOKENS):
    """종료 사유가 reason 인 응답 (기본은 출력 토큰 상한에서 잘린 것). text 가 None 이면 글이 없는 응답"""
    content = None if text is None else types.Content(role="model", parts=[types.Part(text=text)])
    return types.GenerateContentResponse(candidates=[types.Candidate(content=content, finish_reason=reason)])


# --- C: call_gemini_api 의 max_output_tokens, read_image_text ---

@pytest.mark.parametrize("options", [{}, {"max_output_tokens": None}], ids=["not_given", "none"])
def test_c1_request_is_unchanged_without_max_output_tokens(sdk_gemini, options):
    """C-1: max_output_tokens 를 주지 않거나 None 이면 요청 설정도 실제로 나가는 본문도 지금과 같다."""
    server, _, _ = sdk_gemini
    server.respond(_http(200, _ok_body("번역 결과")))
    config = {"http_options": {"timeout": 60_000, "retry_options": {"attempts": 1}}, "automatic_continuation": False,
              "cache_control": {"mode": types.RequestCacheControlMode.OFF}}

    assert tweet_summarizer._gemini_request_config(60_000, **options).model_dump(exclude_unset=True) == config
    assert tweet_summarizer._gemini_request_config(60_000, "MINIMAL", **options).model_dump(exclude_unset=True) == {
        **config, "thinking_config": {"thinking_level": types.ThinkingLevel.MINIMAL}}

    assert tweet_summarizer.call_gemini_api("트윗 프롬프트", **options) == "번역 결과"
    assert json.loads(server.requests[0].content) == {
        "contents": [{"parts": [{"text": "트윗 프롬프트"}], "role": "user"}], "cacheControl": {"mode": "OFF"}, "generationConfig": {}}


def test_c2_max_output_tokens_is_sent_and_cut_answer_is_counted(sdk_gemini):
    """C-2: 값을 주면 요청에 실리고, 실제 SDK 응답의 종료 사유 MAX_TOKENS 를 usage 에 센다. 답은 받은 데까지 그대로 돌려준다."""
    server, _, _ = sdk_gemini
    server.respond(_http(429, _quota_body()), _http(200, _ok_body("잘린 답", finish_reason="MAX_TOKENS")), _http(200, _ok_body("답")))
    usage = Counter()

    assert tweet_summarizer.call_gemini_api("p", usage=usage, max_output_tokens=8192) == "잘린 답"
    assert usage == Counter(calls=1, requests=2, succeeded=1, cut=1)
    assert [json.loads(request.content)["generationConfig"] for request in server.requests] == [{"maxOutputTokens": 8192}] * 2

    assert tweet_summarizer.call_gemini_api("p", usage=usage, max_output_tokens=8192) == "답"
    assert usage == Counter(calls=2, requests=3, succeeded=2, cut=1)


@pytest.mark.parametrize("response, answer, succeeded, cut", [
    (_cut_response("잘린 답"), "잘린 답", 1, 1),
    (_cut_response(None), API_ERR, 0, 1),
    (SimpleNamespace(text="잘린 답", candidates=[SimpleNamespace(finish_reason="MAX_TOKENS")]), "잘린 답", 1, 1),
    (_ok_response("답"), "답", 1, 0),
    (_empty_response(), API_ERR, 0, 1),
    (_cut_response("끊긴 답", "RECITATION"), "끊긴 답", 1, 1),
    (_cut_response("끊긴 답", "SAFETY"), "끊긴 답", 1, 1),
    (_cut_response("끊긴 답", "OTHER"), "끊긴 답", 1, 1),
    (SimpleNamespace(text="끊긴 답", candidates=[SimpleNamespace(finish_reason="RECITATION")]), "끊긴 답", 1, 1),
    (_cut_response("답", "FINISH_REASON_UNSPECIFIED"), "답", 1, 0),
    (_cut_response("답", None), "답", 1, 0),
    (SimpleNamespace(text="답", candidates=[SimpleNamespace(finish_reason=MagicMock())]), "답", 1, 0),
    (SimpleNamespace(text="답", candidates=[SimpleNamespace(finish_reason={})]), "답", 1, 0),
    (SimpleNamespace(text="답", candidates=[SimpleNamespace(finish_reason="STOP")]), "답", 1, 0),
    (SimpleNamespace(text="답", candidates=[SimpleNamespace(finish_reason=None)]), "답", 1, 0),
    (SimpleNamespace(text="답", candidates=[object()]), "답", 1, 0),
    (SimpleNamespace(text="답", candidates=[]), "답", 1, 0),
    (SimpleNamespace(text="답", candidates=None), "답", 1, 0),
    (SimpleNamespace(text="답", candidates={}), "답", 1, 0),
    (SimpleNamespace(text="답"), "답", 1, 0),
    (Mock(text="답"), "답", 1, 0),
    (MagicMock(text="답"), "답", 1, 0),
], ids=["cut", "cut_without_text", "cut_by_name", "stop", "safety", "recitation", "safety_with_text", "other", "recitation_by_name",
        "unspecified", "sdk_no_reason", "mock_reason", "dict_reason", "stop_by_name", "no_reason", "candidate_without_reason",
        "no_candidate", "candidates_none", "candidates_dict", "no_candidates_attribute", "mock", "magic_mock"])
def test_c2_finish_reason_is_read_without_errors(gemini, response, answer, succeeded, cut):
    """
    C-2: 정상 종료·미지정이 아닌 종료 사유는 모두 끊긴 답(cut)으로 센다. SDK enum 이든 이름 문자열이든 받고, 글이 없는 응답이어도 센다.
    읽을 수 없는 응답이면 세지 않고 답은 그대로다.
    """
    mock_models, _ = gemini
    mock_models.generate_content.side_effect = [response, response]
    usage = Counter()

    assert tweet_summarizer.call_gemini_api("p", usage=usage, max_output_tokens=10) == answer
    assert usage == Counter(calls=1, requests=1, succeeded=succeeded, cut=cut)
    assert tweet_summarizer.call_gemini_api("p") == answer      # usage 를 주지 않아도 된다


@pytest.mark.filterwarnings("ignore:SOMETHING_NEW is not a valid FinishReason")
@pytest.mark.parametrize("reason, cut", [("RECITATION", 1), ("SOMETHING_NEW", 0)])
def test_c2_only_finish_reasons_known_to_the_sdk_are_cut(sdk_gemini, reason, cut):
    """C-2: SDK 는 모르는 종료 사유도 enum 값으로 만들어 준다. 끊긴 것인지 알 수 없으므로 세지 않는다."""
    server, _, _ = sdk_gemini
    server.respond(_http(200, _ok_body("답", finish_reason=reason)))
    usage = Counter()
    assert tweet_summarizer.call_gemini_api("p", usage=usage) == "답"
    assert usage == Counter(calls=1, requests=1, succeeded=1, cut=cut)


@pytest.mark.parametrize("reason", ["STOP", "MAX_TOKENS", "RECITATION"])
def test_c2_finish_reason_does_not_change_text_fields(gate_env, monkeypatch, reason):
    """C-2: 번역·제목·요약과 품질 게이트는 종료 사유를 보지 않는다. 저장하는 값·집계·로그가 정상 종료일 때와 같다."""
    env, gate = gate_env, _gate()
    monkeypatch.setitem(globals(), "_ok_response", lambda text: _cut_response(text, reason))      # GateGemini 의 모든 응답
    env.gemini.base[(GOLD, T)] = GOLD_BAD
    env.gemini.upper[(GOLD, T)] = [GOLD_GOOD]

    [post] = env.process(gate, _make_post("1", GOLD))
    gate.log_summary()

    assert post[T] == GOLD_GOOD and gate.stats == Counter(checked=1, flagged=1, retry_passed=1)
    assert env.logs("상위 모델 사용") == [_usage_log(retries=1, firsts=0, succeeded=1, requests=1)]
    assert gate.retry_usage["cut"] == (reason != "STOP")


def test_c3_constants():
    """C-3: 확정한 모델과 한도. 다른 모델 호출과 쿨다운 이름이 겹치지 않는다."""
    assert (tweet_summarizer.IMAGE_TEXT_MODEL, tweet_summarizer.IMAGE_TEXT_THINKING_LEVEL) == ("gemini-helium", "MINIMAL")
    assert (tweet_summarizer.IMAGE_TEXT_CALL_TIME_LIMIT, tweet_summarizer.IMAGE_TEXT_MAX_OUTPUT_TOKENS) == (45.0, 8192)
    assert tweet_summarizer.IMAGE_TEXT_COOLDOWN_KEY == IMAGE_KEY != tweet_summarizer.QUALITY_RETRY_COOLDOWN_KEY


def _sent_parts(request):
    """실제 SDK 가 보낸 본문의 [(사진의 base64, 형식), 프롬프트]. SDK 가 형식의 키를 어떻게 적는지는 보지 않는다"""
    [content] = json.loads(request.content)["contents"]
    photo, prompt = content["parts"]
    inline = photo["inlineData"]
    return [(inline["data"], inline.get("mimeType") or inline["mime_type"]), prompt["text"]]


def test_c3_read_image_text_request(sdk_gemini):
    """C-3: 사진 조각과 프롬프트가 한 요청에 차례로 실리고, 모델·생각 수준·출력 상한·시간 한도가 상수대로다."""
    server, _, _ = sdk_gemini
    server.respond(_http(200, _ok_body(" 답 \n")))
    usage = Counter()

    assert tweet_summarizer.read_image_text(b"\x89PNG", "image/png", usage) == " 답 \n"     # 답은 다듬지 않는다

    [request] = server.requests
    assert request.url.path.endswith("/models/gemini-helium:generateContent")
    assert _sent_parts(request) == [("iVBORw==", "image/png"), tweet_image_text.IMAGE_TEXT_PROMPT]
    generation_config = json.loads(request.content)["generationConfig"]
    assert generation_config.pop("maxOutputTokens") == 8192
    assert list(generation_config) == ["thinkingConfig"] and "MINIMAL" in generation_config["thinkingConfig"].values()
    assert (server.read_timeouts, server.server_timeout_headers) == ([45.0], ["45"])
    assert usage == Counter(calls=1, requests=1, succeeded=1)


def test_c3_read_image_text_uses_injected_client(gemini):
    """C-3: client 를 주면 모듈의 클라이언트가 아니라 그것으로 요청한다."""
    mock_models, _ = gemini
    injected = MagicMock()
    injected.models.generate_content.return_value = _ok_response("답")

    assert tweet_summarizer.read_image_text(b"x", "image/jpeg", Counter(), injected) == "답"
    injected.models.generate_content.assert_called_once()
    mock_models.generate_content.assert_not_called()


@pytest.mark.parametrize("result, usage, cooldown", [
    (_ok_response(""), Counter(calls=1, requests=1), False),
    (_ok_response(" \n\t"), Counter(calls=1, requests=1), False),
    (_empty_response(), Counter(calls=1, requests=1, cut=1), False),
    (_cut_response(None), Counter(calls=1, requests=1, cut=1), False),
    (_api_error(400, "INVALID_ARGUMENT", "bad request"), Counter(calls=1, requests=1), False),
    (httpx2.ReadTimeout("timed out"), Counter(calls=1, requests=1), True),
    (_overloaded_error(), Counter(calls=1, requests=3), True),
], ids=["empty", "blank", "no_text", "cut_without_text", "bad_request", "timeout", "overloaded"])
def test_c3_read_image_text_failure_is_none_and_does_not_block_other_calls(gemini, result, usage, cooldown):
    """C-3: 실패 문구·공백은 None 이다. 포기·시간 초과의 쿨다운은 사진 읽기에만 걸리고 번역·요약과 상위 모델 호출은 막지 않는다."""
    mock_models, fake_time = gemini
    mock_models.generate_content.side_effect = lambda **kwargs: result if not isinstance(result, Exception) else _raise(result)
    used, started_at = Counter(), fake_time.now

    assert tweet_summarizer.read_image_text(b"x", "image/jpeg", used) is None
    assert used == usage
    assert fake_time.now - started_at <= 45
    assert tweet_summarizer._gemini_blocked_until == 0.0
    assert tweet_summarizer._gemini_blocked_until_by_key == ({IMAGE_KEY: fake_time.now + 600} if cooldown else {})

    mock_models.generate_content.reset_mock()
    mock_models.generate_content.side_effect = lambda **kwargs: _ok_response("답")
    assert tweet_summarizer.call_gemini_api("번역") == "답"
    assert tweet_summarizer.call_gemini_api("재요청", cooldown_key=KEY) == "답"
    assert tweet_summarizer.read_image_text(b"x", "image/jpeg", Counter()) == (None if cooldown else "답")
    assert mock_models.generate_content.call_count == (2 if cooldown else 3)


def _raise(error):
    raise error


@pytest.mark.parametrize("reason, text", [("STOP", "첫 줄\n끊긴 줄"), ("MAX_TOKENS", "첫 줄"), ("RECITATION", "첫 줄"), ("SAFETY", "첫 줄"),
                                          ("OTHER", "첫 줄")])
def test_c3_photo_answer_ended_early_loses_the_broken_line(gemini, reason, text):
    """C-3: 출력 상한이 아닌 이유로 끊긴 답도 끊긴 줄을 온전한 줄로 저장하지 않는다."""
    answer = f"{tweet_image_text.SUMMARY_MARKER}\n표다.\n{tweet_image_text.TEXT_MARKER}\n첫 줄\n끊긴 줄"
    client, post = CallbackClient(lambda name: _cut_response(answer, reason)), _photo_post("1", "글", "A")
    reader = tweet_image_text.ImageTextReader(tweet_summarizer.read_image_text, max_workers=1,
                                              download=lambda url: tweet_image_text.DownloadedImage(b"A", "image/jpeg"))
    assert reader.fill_posts([post], client) == 1
    assert post["image_texts"] == [{"url": _photo("A"), "description": "표다.", "text": text}]
    assert reader.usage["cut"] == (reason != "STOP")


def test_c3_read_image_text_propagates_config_error(gemini, mocker):
    """C-3: 설정 오류는 None 으로 삼키지 않고 그대로 올린다."""
    mocker.patch.object(tweet_summarizer, 'get_gemini_client', side_effect=GeminiConfigError("키 없음"))
    with pytest.raises(GeminiConfigError):
        tweet_summarizer.read_image_text(b"x", "image/jpeg", Counter())
    assert tweet_summarizer._gemini_blocked_until_by_key == {}


class CallbackClient:
    """여러 스레드가 부르는 가짜 클라이언트. answer(사진 이름 또는 글 프롬프트) 가 응답을 돌려주거나 예외를 올린다. (사진의 바이트가 이름이다)"""

    def __init__(self, answer):
        self.models, self.answer, self.requests = self, answer, []

    def generate_content(self, model, contents, config):
        name = contents if isinstance(contents, str) else contents[0].inline_data.data.decode()
        self.requests.append(name)
        return self.answer(name)


def test_c4_usage_is_not_mixed_between_threads(gemini):
    """C-4: 여섯 스레드가 동시에 불러도 답과 usage 가 호출마다 맞다. (첫 요청은 여섯 개가 모두 온 뒤에 답한다)"""
    barrier = threading.Barrier(6)
    answers = {"ok": [_ok_response("ok 답")], "cut": [_cut_response("cut 답")], "retry": [_quota_error(), _ok_response("retry 답")],
               "empty": [_empty_response()], "bad": [_api_error(400, "INVALID_ARGUMENT", "bad")], "blank": [_ok_response(" ")]}
    full = {name: len(items) for name, items in answers.items()}

    def answer(name):
        if len(answers[name]) == full[name]:
            barrier.wait(PHOTO_WAIT)
        response = answers[name].pop(0)
        return _raise(response) if isinstance(response, Exception) else response

    client, usages = CallbackClient(answer), {name: Counter() for name in answers}
    with ThreadPoolExecutor(6) as pool:
        futures = {name: pool.submit(tweet_summarizer.read_image_text, name.encode(), "image/jpeg", usages[name], client)
                   for name in answers}
        results = {name: future.result(PHOTO_WAIT) for name, future in futures.items()}

    assert results == {"ok": "ok 답", "cut": "cut 답", "retry": "retry 답", "empty": None, "bad": None, "blank": None}
    assert usages == {"ok": Counter(calls=1, requests=1, succeeded=1), "cut": Counter(calls=1, requests=1, succeeded=1, cut=1),
                      "retry": Counter(calls=1, requests=2, succeeded=1), "empty": Counter(calls=1, requests=1, cut=1),
                      "bad": Counter(calls=1, requests=1), "blank": Counter(calls=1, requests=1)}
    assert tweet_summarizer._gemini_blocked_until == 0.0 and tweet_summarizer._gemini_blocked_until_by_key == {}


def test_c4_answers_are_not_mixed_in_one_sdk_client(sdk_gemini):
    """C-4: 실제 SDK 클라이언트 하나를 여섯 스레드가 같이 써도 요청(사진·시간 한도)과 답이 서로 섞이지 않는다."""
    barrier, headers = threading.Barrier(6), []

    def handler(request):
        (data, mime_type), _ = _sent_parts(request)
        headers.append(request.headers["x-server-timeout"])
        barrier.wait(PHOTO_WAIT)
        return httpx2.Response(200, json=_ok_body(f"답 {data} {mime_type}"))

    client = _make_sdk_client(SimpleNamespace(handler=handler))
    photos = [(bytes([n]) * 3, f"image/{kind}") for n, kind in enumerate(["jpeg", "png", "webp"] * 2)]
    with ThreadPoolExecutor(6) as pool:
        futures = [pool.submit(tweet_summarizer.read_image_text, data, mime_type, Counter(), client) for data, mime_type in photos]
        results = [future.result(PHOTO_WAIT) for future in futures]

    assert results == [f"답 {data} {mime_type}" for data, (_, mime_type) in zip(["AAAA", "AQEB", "AgIC", "AwMD", "BAQE", "BQUF"], photos)]
    assert headers == ["45"] * 6


def test_c4_cooldown_stops_only_photo_calls_started_later(gemini):
    """
    C-4: 동시에 나간 여섯 요청 중 하나가 시간을 넘겨 image_text 쿨다운이 걸리면, 그 뒤에 시작한 사진은 요청을 보내지 않는다.
    이미 요청을 보낸 다섯 장의 답은 저장되고, 번역·요약 호출은 막히지 않는다.
    """
    _, fake_time = gemini
    names = [f"P{n}" for n in range(9)]
    all_sent, cooldown_set = threading.Barrier(6), threading.Event()

    def download(url):
        name = url.split("/media/")[1].split("?")[0]
        if name == "P6":            # P0 의 실패를 집계한 뒤에야 자리가 나므로, 이때는 쿨다운이 이미 걸려 있다
            cooldown_set.set()
        return tweet_image_text.DownloadedImage(name.encode(), "image/jpeg")

    def answer(name):
        if name in names[:6]:
            all_sent.wait(PHOTO_WAIT)
            if name == "P0":
                raise httpx2.ReadTimeout("timed out")
            assert cooldown_set.wait(PHOTO_WAIT)
        return _ok_response(_photo_answer(name))

    client = CallbackClient(answer)
    posts = [_photo_post(str(n), "글", names[n:n + 3]) for n in (0, 3, 6)]
    reader = tweet_image_text.ImageTextReader(tweet_summarizer.read_image_text, download=download)

    assert reader.fill_posts(posts, client) == 2
    assert sorted(client.requests) == names[:6]
    assert [post.get("image_texts") for post in posts] == [[_item("P1"), _item("P2")], [_item("P3"), _item("P4"), _item("P5")], None]
    assert reader.usage == Counter(calls=6, requests=6, succeeded=5) and reader.counts[tweet_image_text.FAIL_GEMINI] == 4
    assert tweet_summarizer._gemini_blocked_until == 0.0
    assert tweet_summarizer._gemini_blocked_until_by_key == {IMAGE_KEY: fake_time.now + tweet_summarizer.GEMINI_COOLDOWN}
    assert tweet_summarizer.call_gemini_api("번역", client=client) == _photo_answer("번역")


# --- S: process_posts 의 이어받기 ---

@pytest.fixture
def no_photo_reading(monkeypatch):
    """사진 읽기를 켜 두고(운영 기본값), 사진을 내려받거나 읽으면 드러나게 한다."""
    monkeypatch.delenv("TWEET_IMAGE_TEXT", raising=False)
    fakes = MagicMock()
    monkeypatch.setattr(tweet_image_text, "download_image", fakes.download)
    monkeypatch.setattr(tweet_summarizer, "read_image_text", fakes.read)
    monkeypatch.setattr(tweet_image_text, "build_image_reader", fakes.build)
    yield
    assert fakes.mock_calls == []


@pytest.mark.parametrize("text_changed", [False, True], ids=["same_text", "text_changed"])
def test_s1_process_posts_carries_over_image_texts(pp_env, no_photo_reading, text_changed):
    """S-1: 누적 글의 image_texts 를 맨 뒤 키로 이어받는다. 원문이 바뀐 글은 번역·제목·요약만 다시 만들고 사진 글은 이어받는다."""
    gemini, run = pp_env
    cached = _summarized_long('1a', image_urls=[_photo("A"), _photo("B")], image_texts=[_item("A"), _item("B")])
    text = _long_text('1a') + (" edited" if text_changed else "")
    new_post = _photo_post('1a', text, "AB")

    out, stats = run([new_post], {cached['url']: cached})

    assert out == [dict(_expected_long(new_post), image_texts=[_item("A"), _item("B")])]
    assert list(out[0]) == [*new_post, 'translated_text', 'title', 'summary', 'image_texts']
    assert len(gemini.calls) == stats['gemini_calls'] == (3 if text_changed else 0)
    assert stats['reused_posts'] == (0 if text_changed else 1)
    # 복사한 것이라 뒤에서 고쳐도 누적 글은 바뀌지 않는다
    out[0]['image_texts'][0]['text'] = "바뀜"
    assert cached['image_texts'] == [_item("A"), _item("B")]


@pytest.mark.parametrize("cached_extra, expected", [
    ({"image_texts": [_item("Old"), _item("B")]}, [_item("B")]),
    ({"image_texts": [_item("A"), "문자열", {"url": _photo("B"), "text": "예전 형식"}]}, [_item("A")]),
    ({"image_texts": [_item("Old")]}, None), ({"image_texts": None}, None), ({"image_texts": "문자열"}, None), ({}, None),
], ids=["only_current_photos", "broken_items", "no_current_photo", "null", "string", "no_key"])
def test_s1_only_usable_items_are_carried_over(pp_env, no_photo_reading, cached_extra, expected):
    """S-1: 지금 image_urls 에 있는 사진의 올바른 항목만 이어받는다. 이어받을 것이 없으면 키를 만들지 않는다."""
    _, run = pp_env
    cached = _summarized_long('1a', **cached_extra)

    [post], _ = run([_photo_post('1a', _long_text('1a'), "AB")], {cached['url']: cached})

    assert post.get("image_texts", None) == expected and ("image_texts" in post) == (expected is not None)


def test_s1_same_url_later_in_the_run_carries_over_too(pp_env, no_photo_reading):
    """S-1: 같은 실행에서 같은 url 이 다시 나오면 앞에서 처리한 글(이어받은 항목이 들어 있음)에서 이어받는다."""
    _, run = pp_env
    cached = _summarized_long('1a', image_texts=[_item("A")])
    posts = [_photo_post('1a', _long_text('1a'), "A"), _photo_post('1a', _long_text('1a') + " edited", "A")]

    out, _ = run(posts, {cached['url']: cached})

    assert [post["image_texts"] for post in out] == [[_item("A")]] * 2


def test_s2_process_posts_reads_no_photo_and_calls_gemini_as_before(pp_env, no_photo_reading):
    """S-2: 사진이 있는 글도 내려받기·사진 호출이 없고, 호출 수·프롬프트·통계가 사진 없는 같은 글과 같다. 인자도 그대로다."""
    gemini, run = pp_env
    texts = [_long_text('1a'), _mid_text('1b'), "tiny", "", KO_LONG, KO_MID]
    plain = [_make_post(str(n), text) for n, text in enumerate(texts)]
    seen = []
    for posts in (plain, [dict(post, image_urls=[_photo("A")]) for post in plain]):
        gemini.calls.clear()
        gemini.prompts.clear()
        out, stats = run(posts, {})
        assert all("image_texts" not in post for post in out)
        seen.append((list(gemini.calls), list(gemini.prompts), stats))

    assert seen[0] == seen[1] and len(seen[0][0]) == 6
    assert list(inspect.signature(tweet_summarizer.process_posts).parameters) == [
        "input_filename", "summarized_posts", "reuse_posts", "stats", "client", "extra_instructions", "gemini_options", "quality_gate"]


@pytest.mark.parametrize("text", ["", "tiny"], ids=["empty", "short"])
@pytest.mark.parametrize("cached_text", ["same", "예전 원문"])
def test_s3_empty_and_short_posts_carry_over_image_texts(pp_env, no_photo_reading, text, cached_text):
    """S-3: 원문이 비었거나 15자 미만인 글도 이어받는다. 번역·요약 필드는 지금처럼 없다."""
    gemini, run = pp_env
    post = _photo_post('1a', text, "A")
    cached = dict(post, text=text if cached_text == "same" else cached_text, title="옛 제목", image_texts=[_item("A")])

    out, _ = run([dict(post)], {cached['url']: cached})

    assert out == [dict(post, image_texts=[_item("A")])] and gemini.calls == []


def test_s3_empty_post_without_url_is_untouched(pp_env, no_photo_reading):
    """S-3: url 이 없는 빈 글은 이어받을 곳이 없어 그대로다."""
    _, run = pp_env
    post = {"id": "1", "text": "", "image_urls": [_photo("A")]}
    cached = _summarized_long('1a', image_texts=[_item("A")])

    assert run([dict(post)], {cached['url']: cached})[0] == [post]


def test_s10_korean_post_keeps_empty_translation_before_image_texts(pp_env, no_photo_reading):
    """S-10: 한국어 원문의 빈 번역은 그대로이고 image_texts 가 그 뒤(긴 글이면 제목·요약 뒤)에 온다."""
    _, run = pp_env
    posts = [_photo_post('1a', KO_MID, "A"), _photo_post('1b', KO_LONG, "B")]
    reuse = {post["url"]: dict(post, image_texts=[_item(name)]) for post, name in zip(posts, "AB")}

    mid, long = run([dict(post) for post in posts], reuse)[0]

    assert mid["translated_text"] == long["translated_text"] == ""
    assert list(mid) == [*posts[0], "translated_text", "image_texts"]
    assert list(long) == [*posts[1], "translated_text", "title", "summary", "image_texts"]


@pytest.mark.parametrize("image_texts", [[_item("A")], [_item("Old")], [], None, "예전 형식"],
                         ids=["valid", "other_photo", "empty", "null", "string"])
def test_s12_backfill_keeps_stored_image_texts_as_is(pp_env, no_photo_reading, image_texts):
    """S-12: 저장된 글 자신을 후보로 넘기는 과거 글 보완은 실패한 필드만 바꾸고, image_texts 의 값(형식이 달라도)과 키 위치는 그대로다."""
    gemini, _ = pp_env
    stored = _photo_post('1a', _long_text('1a'), "A", image_texts=image_texts)     # 키가 맨 뒤가 아닌 글
    stored.update(translated_text="번역", title=API_ERR, summary="* 요약")
    before = json.dumps(stored)

    result = tweet_summary_backfill.summarize_post(stored, Counter(), reuse=stored)

    assert [kind for kind, _ in gemini.calls] == ["title"]
    assert result == dict(stored, title=_gen("title", stored["text"])) and list(result) == list(stored)
    assert tweet_summary_backfill.check_only_errors_filled([stored], [result], {0}) == (True, None)
    assert json.dumps(stored) == before


# --- S: main 의 사진 읽기 단계 ---

class PhotoGemini(GateGemini):
    """
    GateGemini 에 사진 읽기를 더한 가짜 클라이언트. 사진의 바이트가 사진 이름이고(PhotoEnv.download) 답은 _photo_answer(이름) 이다.
    photos[이름] 을 넣으면 그 답을 쓴다. 예외면 올리고, None 이면 글이 없는 응답을 돌려준다.
    """

    def __init__(self, fake_time, events):
        super().__init__(fake_time)
        self.events, self.photos = events, {}

    def generate_content(self, model, contents, config):
        if isinstance(contents, str):
            self.events.append(("요약", _kind_and_text(contents)[0]))
            return super().generate_content(model, contents, config)
        assert model == "gemini-helium" and contents[1] == tweet_image_text.IMAGE_TEXT_PROMPT
        name = contents[0].inline_data.data.decode()
        self.events.append(("사진", name))
        answer = self.photos.get(name, _photo_answer(name))
        if isinstance(answer, Exception):
            raise answer
        return _empty_response() if answer is None else _ok_response(answer)


class PhotoEnv(GateEnv):
    """
    events 에 일어난 순서를 남긴다: ("요약", 필드), ("내려받기", 이름), ("사진", 이름), ("저장", 시도 번호)
    saved 는 누적 파일로 올라간 바이트(충돌한 시도는 빠짐). broken 에 든 사진은 내려받지 못한다.
    """

    def __init__(self, data_dir, gcs, gemini, fake_time, caplog):
        super().__init__(data_dir, gcs, gemini, fake_time, caplog)
        self.events, self.saved, self.broken = gemini.events, [], set()

    def download(self, url):
        name = url.split("/media/")[1].split("?")[0]
        self.events.append(("내려받기", name))
        if name in self.broken:
            raise tweet_image_text.ImageDownloadError("http_404")
        return tweet_image_text.DownloadedImage(name.encode(), "image/jpeg")

    def upload(self, content, file_name, generation, **kwargs):
        self.events.append(("저장", len(self.gcs.saves) + 1))
        new_generation = self.gcs.upload_bytes(content, file_name, generation, **kwargs)
        self.saved.append(content)
        return new_generation

    def kinds(self):
        """events 의 종류만, 잇달아 나온 같은 종류는 하나로"""
        return [kind for kind, _ in itertools.groupby(kind for kind, _ in self.events)]

    def names(self, kind):
        return sorted(name for event, name in self.events if event == kind)

    def agg(self):
        return self.gcs.get(BASE_YMD, AGG_FILE)


@pytest.fixture
def photo_env(gate_env, mocker, monkeypatch):
    """gate_env 에 가짜 사진 내려받기와 사진을 읽는 가짜 Gemini 를 더하고, 사진 읽기를 운영 기본값(환경 변수 없음)으로 켠다."""
    monkeypatch.delenv("TWEET_IMAGE_TEXT")
    env = PhotoEnv(gate_env.data_dir, gate_env.gcs, PhotoGemini(gate_env.time, []), gate_env.time, gate_env.caplog)
    mocker.patch.object(tweet_summarizer, 'client', env.gemini)
    mocker.patch.object(tweet_summarizer.gcs_upload_json, 'upload_bytes_if_generation_match', side_effect=env.upload)
    build = tweet_image_text.build_image_reader

    def build_with_fake_download(*args):
        reader = build(*args)
        if reader is not None:
            reader._download = env.download
        return reader

    mocker.patch.object(tweet_image_text, 'build_image_reader', side_effect=build_with_fake_download)
    return env


PHOTO_SUMMARY = "Tweet 사진 읽기 집계 - "
PHOTO_USAGE = "[사진 읽기 사용] gemini-helium - "


def _two_photo_users(env):
    """두 사용자의 글. :return: 사진을 읽기 전의 모습 (image_texts 가 없는 처리 결과)"""
    posts = {"u1": [_photo_post("1", GOLD, "AB"), _make_post("2", GTE)], "u2": [_photo_post("3", GTE, "C")]}
    for user, items in posts.items():
        env.write_user(user, *items)
    return [{**posts["u1"][0], T: PASSING[T]}, {**posts["u1"][1], **PASSING}, {**posts["u2"][0], **PASSING}]


def test_s4_photos_are_read_after_all_summaries_are_saved(photo_env):
    """S-4: 사진 호출은 모든 사용자의 번역·요약과 사용자별 저장이 끝난 뒤에만 나가고, 그 뒤에 누적 파일을 한 번 더 저장한다."""
    env = photo_env
    expected = _two_photo_users(env)
    expected[0]["image_texts"], expected[2]["image_texts"] = [_item("A"), _item("B")], [_item("C")]

    posts = env.main("u1", "u2")

    split = env.events.index(("저장", 2)) + 1
    assert [kind for kind, _ in env.events[:split]] == ["요약"] * 4 + ["저장"] + ["요약"] * 3 + ["저장"]
    assert {kind for kind, _ in env.events[split:-1]} == {"내려받기", "사진"} and env.events[-1] == ("저장", 3)
    assert env.names("사진") == env.names("내려받기") == ["A", "B", "C"]
    assert posts == env.agg() == expected
    assert env.logs("Gemini 호출") == [("INFO", "Tweet 요약 집계 - Gemini 호출: 7회")]      # 사진 호출은 세지 않는다


def test_s5_agg_is_saved_once_more_and_next_run_reads_nothing(photo_env):
    """S-5: 사진 글이 붙으면 직전 저장의 generation 에서 이어 한 번 더 저장한다. 다음 실행은 이어받아 사진 호출도 추가 저장도 없다."""
    env = photo_env
    _two_photo_users(env)
    env.main("u1", "u2")
    assert env.gcs.saves == [(0, 1), (1, 2), (2, 3)]
    assert (env.data_dir / AGG_FILE).read_bytes() == env.saved[-1]

    first = env.agg()
    env.events.clear()
    env.main("u1", "u2")

    assert env.kinds() == ["저장"] and env.gcs.saves[3:] == [(3, 4), (4, 5)]
    assert env.agg() == first and env.saved[-1] == env.saved[2]


@pytest.mark.parametrize("case", ["no_photo", "all_failed", "already_read"])
def test_s5_agg_is_not_saved_again_when_nothing_was_added(photo_env, case):
    """S-5: 붙은 사진 글이 없으면(사진 없음, 모두 실패, 모두 이어받음) 저장 횟수가 지금과 같다."""
    env = photo_env
    env.broken = {"A"}
    env.write_user("u1", _make_post("1", GOLD) if case == "no_photo" else _photo_post("1", GOLD, "A"))
    env.write_user("u2", _make_post("2", GOLD))
    if case == "already_read":
        env.gcs.put(PREV_YMD, AGG_FILE, [_photo_post("1", "예전 원문", "A", image_texts=[_item("A")])])

    env.main("u1", "u2")

    assert env.gcs.saves == [(0, 1), (1, 2)]
    assert env.names("내려받기") == (["A"] if case == "all_failed" else []) and env.names("사진") == []
    assert [post.get("image_texts") for post in env.agg()] == [[_item("A")] if case == "already_read" else None, None]


def test_s5_conflict_in_the_photo_save_is_merged(photo_env):
    """S-5: 사진 단계의 저장이 다른 실행과 충돌하면 다시 읽어 합친다. 그 실행의 글도 이번 사진 글도 남고 [중복] 표시는 섞이지 않는다."""
    env = photo_env
    _two_photo_users(env)
    env.gcs.put(PREV_YMD, AGG_FILE, [_make_post("1", GOLD)])
    other = _make_post("9", "another run", **{T: "다른 실행의 글"})
    env.gcs.before_save[3] = lambda: env.gcs.put(BASE_YMD, AGG_FILE, [other, *env.agg()])

    posts = env.main("u1", "u2")

    assert env.gcs.saves == [(0, 1), (1, 2), (2, None), (3, 4)]
    assert env.agg()[3:] == [other] and env.agg()[1:3] == posts[1:]
    assert [post.get("image_texts") for post in env.agg()] == [[_item("A"), _item("B")], None, [_item("C")], None]
    assert posts[0][T].startswith("[중복]") and "[중복]" not in env.saved[-1].decode()


def test_s6_only_image_texts_differ_from_the_previous_save(photo_env):
    """S-6: 마지막 저장분에서 image_texts 를 빼면 직전 저장분과 바이트까지 같다. (다른 키의 값·순서, 이번에 처리하지 않은 글도 그대로)"""
    env = photo_env
    _two_photo_users(env)
    old = _photo_post("8", "이번에 처리하지 않은 글", "Old", image_texts=[_item("Old")], extra={"b": 1, "a": 2})
    env.gcs.put(BASE_YMD, AGG_FILE, [{"title": "키 순서가 다른 글", "url": "https://x.com/u/status/7"}, _make_post("6", "사진 없는 글")])
    env.main("u1", "u2")
    previous, last = env.saved[-2:]

    assert previous != last and b"image_texts" not in previous
    assert tweet_summarizer.serialize_posts(_without_image_texts(json.loads(last))) == previous
    assert [list(post)[-1] for post in json.loads(last) if "image_texts" in post] == ["image_texts"] * 2

    # 앞 배치의 사진 글이 있던 누적 파일이면 양쪽에서 빼고 견준다
    env.gcs.put(BASE_YMD, AGG_FILE, [old])
    env.main("u1", "u2")
    previous, last = env.saved[-2:]
    assert json.loads(previous)[-1] == json.loads(last)[-1] == old
    previous, last = (tweet_summarizer.serialize_posts(_without_image_texts(json.loads(content))) for content in (previous, last))
    assert previous == last


def test_s7_dup_tag_is_not_in_the_last_save(photo_env):
    """S-7: [중복] 표시는 사진 단계의 저장에도 들어가지 않는다. 메일용 파일에는 표시와 image_texts 가 함께 있다."""
    env = photo_env
    expected = _two_photo_users(env)
    env.gcs.put(PREV_YMD, AGG_FILE, [_make_post("1", "예전 원문"), _make_post("3", "예전 원문")])

    posts = env.main("u1", "u2")

    assert len(env.saved) == 3 and all("[중복]" not in content.decode() for content in env.saved)
    assert _without_image_texts(env.agg()) == expected
    assert posts[0][T] == f"[중복] {PASSING[T]}" and posts[2][TITLE] == f"[중복] {PASSING[TITLE]}"
    assert [post.get("image_texts") for post in posts] == [[_item("A"), _item("B")], None, [_item("C")]]


def test_s8_off_has_no_photo_stage_but_carries_over(photo_env, monkeypatch):
    """S-8: 끄면 내려받기·사진 호출·로그·추가 저장이 없고 저장 내용이 지금과 같다. 이미 읽은 사진 글은 이어받는다."""
    env = photo_env
    monkeypatch.setenv("TWEET_IMAGE_TEXT", "off")
    expected = _two_photo_users(env)

    assert env.main("u1", "u2") == expected
    assert env.saved == [tweet_summarizer.serialize_posts(expected[:2]), tweet_summarizer.serialize_posts(expected)]

    env.gcs.put(BASE_YMD, AGG_FILE, [_photo_post("3", "예전 원문", "C", image_texts=[_item("C")])])
    env.main("u1", "u2")
    expected[2]["image_texts"] = [_item("C")]
    assert env.agg() == expected and env.gcs.saves[2:] == [(3, 4), (4, 5)]
    assert env.names("내려받기") == env.names("사진") == [] and env.logs("사진 읽기") == []


def test_s9_batch_finishes_when_every_photo_fails(photo_env):
    """S-9: 사진 단계가 전부 실패해도(내려받기 실패, 모델 실패, 형식이 어긋난 답) 사용자별 저장분은 그대로이고 배치가 정상으로 끝난다."""
    env = photo_env
    expected = _two_photo_users(env)
    env.broken, env.gemini.photos = {"A"}, {"B": None, "C": "I cannot read this image."}

    assert env.main("u1", "u2") == env.agg() == expected
    assert env.gcs.saves == [(0, 1), (1, 2)]
    assert env.logs("읽지 못한 사진") == [("INFO", f"{PHOTO_SUMMARY}읽지 못한 사진: 3장 (내려받기 1 · Gemini 1 · 형식 어긋남 1 · 답 버림 0)")]


def test_s9_partly_read_post_is_completed_by_the_next_run(photo_env):
    """S-9: 한 장만 읽은 글은 그 항목만 저장하고, 다음 실행이 빠진 사진만 다시 읽어 image_urls 순서로 채운다."""
    env = photo_env
    env.write_user("u1", _photo_post("1", GOLD, "AB"))
    env.broken = {"A"}
    env.main("u1")
    assert env.agg()[0]["image_texts"] == [_item("B")]

    env.broken = set()
    env.events.clear()
    env.main("u1")
    assert env.events == [("저장", 3), ("내려받기", "A"), ("사진", "A"), ("저장", 4)]
    assert env.agg()[0]["image_texts"] == [_item("A"), _item("B")]


class FakeReader:
    """판독기 대역. fill_posts 는 result 를 돌려주거나(예외면 올리고) 받은 인자와 순서를 남긴다."""

    def __init__(self, env, result):
        self.events, self.result, self.calls = env.events, result, []

    def fill_posts(self, posts, client=None):
        self.events.append(("판독", len(posts)))
        self.calls.append((posts, client))
        if isinstance(self.result, BaseException):
            raise self.result
        return self.result

    def log_summary(self):
        self.events.append(("집계", len(self.calls)))


@pytest.mark.parametrize("gcs_mode", [True, False], ids=["gcs", "local"])
@pytest.mark.parametrize("result", [0, 1, 3])
def test_s5_reader_result_decides_the_extra_save(photo_env, mocker, gcs_mode, result):
    """S-5·S-11: 처리한 글 전체와 주입한 클라이언트를 판독기에 넘기고, 집계를 남긴 뒤, 늘어난 글이 있고 gcs_mode 일 때만 저장한다."""
    env, reader = photo_env, FakeReader(photo_env, result)
    build = mocker.patch.object(tweet_image_text, 'build_image_reader', return_value=reader)
    _two_photo_users(env)

    env.main("u1", "u2", gcs_mode=gcs_mode, client=env.gemini)

    build.assert_called_once_with(tweet_summarizer.read_image_text, "gemini-helium")
    [(posts, client)] = reader.calls
    assert [post["id"] for post in posts] == ["1", "2", "3"] and client is env.gemini
    saves = [("저장", 3)] if gcs_mode and result else []
    assert env.events[env.events.index(("판독", 3)):] == [("판독", 3), ("집계", 1), *saves]
    assert len(env.gcs.saves) == (2 + len(saves) if gcs_mode else 0)


def test_s9_error_in_the_photo_stage_does_not_stop_the_batch(photo_env, mocker):
    """S-9: fill_posts 가 예외를 던져도 ERROR(스택 포함)와 집계를 남기고, 저장분은 그대로인 채 메일용 파일까지 쓴다."""
    env = photo_env
    mocker.patch.object(tweet_image_text, 'build_image_reader', return_value=FakeReader(env, RuntimeError("뜻밖의 오류")))
    expected = _two_photo_users(env)

    assert env.main("u1", "u2") == env.agg() == expected
    assert env.events[-3:] == [("저장", 2), ("판독", 3), ("집계", 1)]
    [record] = [record for record in env.caplog.records if record.levelname == "ERROR"]
    assert "[사진 읽기]" in record.getMessage() and "RuntimeError: 뜻밖의 오류" in record.getMessage()
    assert record.exc_info[0] is RuntimeError


def test_s9_config_error_in_the_photo_stage_aborts_after_summary(photo_env, mocker):
    """S-9: 설정 오류는 지금처럼 배치를 끝낸다(종료 코드 1). 사용자별 저장분과 집계는 남고 추가 저장·메일용 파일은 없다."""
    env = photo_env
    expected = _two_photo_users(env)
    clients = [env.gemini] * 7 + [GeminiConfigError("키 없음")] * 3      # 번역·요약 7회 뒤 사진 호출부터 설정 오류
    mocker.patch.object(tweet_summarizer, 'get_gemini_client', side_effect=clients)

    with pytest.raises(SystemExit) as exit_info:
        env.main("u1", "u2")

    assert exit_info.value.code == 1
    assert env.agg() == expected and env.gcs.saves == [(0, 1), (1, 2)]
    assert not (env.data_dir / "summarized_posts.json").exists()
    assert len(env.logs(PHOTO_SUMMARY)) == 4 and len(env.logs(PHOTO_USAGE)) == 1


def test_s9_failed_photo_save_aborts_but_keeps_summary_and_saved_posts(photo_env):
    """S-9: 사진 단계의 저장이 실패하면(충돌 3번) 사용자별 저장과 같이 종료 코드 1 이다. 집계는 저장보다 먼저 남고 저장분은 그대로다."""
    env = photo_env
    expected = _two_photo_users(env)
    for n in (3, 4, 5):
        env.gcs.before_save[n] = lambda: env.gcs.put(BASE_YMD, AGG_FILE, env.agg())

    with pytest.raises(SystemExit) as exit_info:
        env.main("u1", "u2")

    assert exit_info.value.code == 1
    assert env.gcs.saves == [(0, 1), (1, 2), (2, None), (3, None), (4, None)] and env.agg() == expected
    messages = [message for _, message in _logs(env.caplog)]
    usage_at = next(index for index, message in enumerate(messages) if message.startswith(PHOTO_USAGE))
    conflict_at = next(index for index, message in enumerate(messages) if "[누적 파일 충돌]" in message)
    assert usage_at < conflict_at


def test_s3_photos_of_empty_and_short_posts_are_read(photo_env):
    """S-3·S-10: 원문이 비었거나 15자 미만인 글, 한국어 글의 사진도 읽는다. 번역·요약 필드는 지금과 같고 image_texts 가 맨 뒤다."""
    env = photo_env
    posts = [_photo_post("1", "", "A"), _photo_post("2", "Q3 results:", "B"), _photo_post("3", KO_MID, "C")]
    env.write_user("u1", *posts)

    saved = env.main("u1")

    assert saved == env.agg() == [{**posts[0], "image_texts": [_item("A")]}, {**posts[1], "image_texts": [_item("B")]},
                                  {**posts[2], T: "", "image_texts": [_item("C")]}]
    assert [list(post)[-1] for post in saved] == ["image_texts"] * 3 and list(saved[2])[-2] == T
    assert env.names("요약") == []


def test_s11_without_gcs_image_texts_are_only_in_the_mail_file(photo_env):
    """S-11: gcs_mode=False 면 GCS 를 읽지도 쓰지도 않고 작업 폴더의 summarized_posts.json 에만 들어간다."""
    env = photo_env
    _two_photo_users(env)

    posts = env.main("u1", "u2", gcs_mode=False)

    assert [post.get("image_texts") for post in posts] == [[_item("A"), _item("B")], None, [_item("C")]]
    assert env.gcs.downloads == [] and env.gcs.saves == [] and not (env.data_dir / AGG_FILE).exists()


def test_s13_reader_follows_environment_on_each_call(photo_env, monkeypatch):
    """S-13: main 을 부를 때마다 환경 변수를 읽는다. 켜면 끝에 집계 다섯 줄, 끄면 집계가 없고, 모르는 값이면 WARNING 만 남긴다."""
    env = photo_env
    env.write_user("u1", _photo_post("1", GOLD, "AB"), _make_post("2", GOLD))

    env.main("u1", gcs_mode=False)
    logs = _logs(env.caplog)
    start = next(index for index, (_, message) in enumerate(logs) if message.startswith(PHOTO_SUMMARY))
    assert [message for _, message in logs[start:start + 4]] == [
        f"{PHOTO_SUMMARY}사진 있는 글: 1건 (읽을 사진이 없던 글 0건)",
        f"{PHOTO_SUMMARY}읽은 사진: 2장 (설명·글 2 · 설명만 0 · 글만 0 · 저장할 것 없음 0)",
        f"{PHOTO_SUMMARY}읽지 못한 사진: 0장 (내려받기 0 · Gemini 0 · 형식 어긋남 0 · 답 버림 0)",
        f"{PHOTO_SUMMARY}미룬 사진: 0장 (시간 상한 0 · 장수 상한 0 · 잇단 실패 0 · 글당 상한 0)"]
    assert logs[start + 4][1].startswith(f"{PHOTO_USAGE}2건 · 성공 2건 · 잘림 0건 · API 요청 2회 · 내려받기 0.0MB")
    assert any("Tweet 요약 집계 - " in message for _, message in logs[:start])      # 요약 집계 다음이다

    for value, warnings in (("off", 0), ("of", 1)):
        env.caplog.clear()
        env.events.clear()
        monkeypatch.setenv("TWEET_IMAGE_TEXT", value)
        assert all("image_texts" not in post for post in env.main("u1", gcs_mode=False))
        assert env.names("내려받기") == env.names("사진") == [] and env.logs(PHOTO_SUMMARY) == env.logs(PHOTO_USAGE) == []
        assert [level for level, _ in env.logs("[사진 읽기]")] == ["WARNING"] * warnings

    env.caplog.clear()
    monkeypatch.setenv("TWEET_IMAGE_TEXT", "on")
    env.main("u1", gcs_mode=False)
    assert env.names("사진") == ["A", "B"] and len(env.logs(PHOTO_SUMMARY)) == 4 and len(env.logs(PHOTO_USAGE)) == 1


def test_s13_summary_is_logged_without_photos(photo_env):
    """S-13: 사진이 있는 글이 없어도 켜져 있으면 집계를 남긴다."""
    env = photo_env
    env.write_user("u1", _make_post("1", GOLD))

    env.main("u1")

    assert env.logs(PHOTO_SUMMARY)[0] == ("INFO", f"{PHOTO_SUMMARY}사진 있는 글: 0건 (읽을 사진이 없던 글 0건)")
    assert len(env.logs(PHOTO_SUMMARY)) == 4 and len(env.logs(PHOTO_USAGE)) == 1


# --- 독립 검증(단계 4)에서 더한 테스트. 이름의 v52_N 은 개발 계획서(F2-3) 5.2 의 항목 번호 ---

@pytest.mark.parametrize("broken", [
    None, "예전 글", 7, {}, {"url": _photo("A"), "text": "글"}, [None], ["예전 글"], [["url"]], [{"url": _photo("A"), "text": "예전 형식"}],
    [{"url": _photo("A"), "description": None, "text": None}], [{"url": None, "description": "", "text": ""}],
], ids=["null", "string", "number", "dict", "item_not_in_list", "list_of_null", "list_of_string", "list_of_list", "old_format", "null_parts",
        "null_url"])
def test_v52_1_broken_stored_image_texts_do_not_stop_the_batch(photo_env, broken):
    """5.2-1: 누적 파일의 image_texts 형식이 달라도 배치가 끝까지 돈다. 이번에 처리한 글은 새로 읽고, 처리하지 않은 글의 값은 건드리지 않는다."""
    env = photo_env
    untouched = _make_post("8", "이번에 처리하지 않은 글", image_urls=[_photo("Old")], image_texts=broken)
    env.gcs.put(BASE_YMD, AGG_FILE, [_photo_post("1", GOLD, "AB", **{T: "저장된 번역"}, image_texts=broken), untouched])
    env.write_user("u1", _photo_post("1", GOLD, "AB"))

    env.main("u1")

    assert env.agg() == [_photo_post("1", GOLD, "AB", **{T: "저장된 번역"}, image_texts=[_item("A"), _item("B")]), untouched]
    assert env.names("사진") == ["A", "B"] and env.names("요약") == []


def test_v52_2_repost_in_the_same_run_is_read_once(photo_env):
    """5.2-2: 같은 url 의 글이 두 계정에 나오면(원문이 달라도) 사진은 한 번만 읽고 두 글 모두에 항목이 붙는다. 누적 파일에는 한 번 들어간다."""
    env = photo_env
    env.write_user("u1", _photo_post("1", GOLD, "AB"), _photo_post("2", "", "C"))
    env.write_user("u2", _photo_post("1", GOLD + " (edited)", "AB"), _photo_post("2", "", "C"))

    posts = env.main("u1", "u2")

    assert env.names("내려받기") == env.names("사진") == ["A", "B", "C"]
    assert [post["image_texts"] for post in posts] == [[_item("A"), _item("B")], [_item("C")]] * 2
    assert [post["id"] for post in env.agg()] == ["1", "2"] and all("image_texts" in post for post in env.agg())


def test_v52_5_conflict_with_a_run_that_saved_the_same_post(photo_env):
    """
    5.2-5: 충돌한 실행이 같은 글을 사진 글 없이 저장했어도 다시 합친 파일에는 이번 실행의 사진 글이 남는다.
    두 번 잇달아 충돌해도 같고, 다른 실행의 새 글도 남으며 [중복] 표시는 어느 저장분에도 없다.
    """
    env = photo_env
    expected = _two_photo_users(env)
    env.gcs.put(PREV_YMD, AGG_FILE, [_make_post(tag, "예전 원문") for tag in "123"])
    other = _photo_post("9", "another run", "Z", **{T: "다른 실행의 글"}, image_texts=[_item("Z")])
    for n in (3, 4):
        env.gcs.before_save[n] = lambda n=n: env.gcs.put(BASE_YMD, AGG_FILE, [{**expected[0], T: f"다른 실행의 번역 {n}"}, other])

    posts = env.main("u1", "u2")

    expected[0]["image_texts"], expected[2]["image_texts"] = [_item("A"), _item("B")], [_item("C")]
    assert [saved for _, saved in env.gcs.saves[2:]] == [None, None, env.gcs.generation(BASE_YMD, AGG_FILE)]
    assert env.agg() == [*expected, other]
    assert all("[중복]" not in content.decode() for content in env.saved) and posts[0][T].startswith("[중복]")
    assert env.names("사진") == ["A", "B", "C"]             # 다시 합칠 때 사진을 다시 읽지 않는다


@pytest.mark.parametrize("photos", [False, True], ids=["no_photo", "photo"])
def test_on_and_off_make_the_same_summaries(photo_env, monkeypatch, photos):
    """켜고 끈 실행의 번역·요약 요청(프롬프트·모델·설정)과 사용자별 저장분이 바이트까지 같다. 사진 있는 글이 없으면 저장 횟수도 같다."""
    env, seen = photo_env, []
    env.write_user("u1", _make_post("1", GOLD, image_urls=[_photo("A")] if photos else []), _make_post("2", KO_LONG))
    env.write_user("u2", _make_post("3", GTE))
    for value in ("off", "on"):
        monkeypatch.setenv("TWEET_IMAGE_TEXT", value)
        env.gcs.store.clear()
        env.saved.clear()
        env.gemini.requests.clear()
        posts = env.main("u1", "u2")
        requests = [(request["model"], request["prompt"], repr(request["config"])) for request in env.gemini.requests]
        seen.append((requests, list(env.saved), posts))

    (off_requests, off_saved, off_posts), (on_requests, on_saved, on_posts) = seen
    # 요청 설정의 시간 한도는 가짜 시계라 같다
    assert on_requests == off_requests and len(off_requests) == 6
    assert len(off_saved) == 2 and on_saved[:2] == off_saved and len(on_saved) == (3 if photos else 2)
    assert _without_image_texts(on_posts) == off_posts


def test_photo_stage_with_model_outage_leaves_saved_files_as_they_were(photo_env):
    """모델 장애(시간 초과)로 사진 단계가 전부 실패해도 저장분·메일용 파일은 끈 실행과 같고, 요청은 동시 수를 넘지 않는다."""
    env = photo_env
    names = [f"P{n}" for n in range(24)]
    env.gemini.photos = {name: httpx2.ReadTimeout("timed out") for name in names}
    posts = [_photo_post(str(n), "", names[n * 4:n * 4 + 4]) for n in range(6)]
    env.write_user("u1", *posts)

    assert env.main("u1") == env.agg() == posts
    assert env.gcs.saves == [(0, 1)]
    assert 1 <= len(env.names("사진")) <= 6                     # 쿨다운이 걸린 뒤에는 요청을 보내지 않는다
    assert tweet_summarizer._gemini_blocked_until == 0.0


# --- 변이 검사: 영어 원문 금액 검사의 연결부 ---


def test_mutation_retry_instruction_has_no_amount_part_when_english_amounts_is_off(gate_env):
    """english_amounts 가 꺼진 게이트는 금액이 함께 틀린 값을 다른 사유로 다시 요청할 때에도 금액 지시를 넣지 않는다."""
    env, gate = gate_env, _gate()
    env.gemini.base[(FAB, T)] = MIXED_PREFIX + FAB_BAD
    env.gemini.upper[(FAB, T)] = [FAB_GOOD]

    [post] = env.process(gate, _make_post("1", FAB))

    assert post[T] == FAB_GOOD
    assert _retry_tails(env, FAB, T) == [tweet_quality_check.RETRY_BROKEN_WORDS]
