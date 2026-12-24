import io
import os
import site
import subprocess
import sys
import json
import logging
import threading
import time
from pathlib import Path
from unittest.mock import MagicMock

import httpx2
import pytest
import requests
import tenacity
from google import genai
from google.api_core import exceptions as api_exceptions
from google.auth import exceptions as auth_exceptions
from google.genai import errors, types

# Add project root to the Python path
src_path = os.path.dirname(__file__)
pjt_home_path = os.path.join(src_path, os.pardir)
pjt_home_path = os.path.abspath(pjt_home_path)
site.addsitedir(pjt_home_path)

from src.services import news_summarizer
from src.services.gemini_config import GeminiConfigError
from src.services.news_crawler_etnews import NewsCrawlerEtnews
from src.services.news_crawler_thelec import ThelecNewsCrawler
from src.services.news_crawler_zdnet import NewsCrawler_ZDNet

DUMMY_API_KEY = "dummy-api-key-for-unit-test-0123456789"

NEWS_ITEM = {"id": "news-1", "title": "삼성전자, 2나노 공정 양산 시작", "content": "삼성전자가 2나노 공정의 양산을 시작했다."}

OVERLOADED_MESSAGE = "The model is overloaded. Please try again later."


# --- 안전장치: 실제 API 호출 차단 ---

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
    httpx2 / httpx 의 실제 네트워크 전송도 막는다. summarize_news 는 일반 예외를 삼키므로,
    대역이 호출됐는지는 테스트가 끝난 뒤 따로 확인한다.
    """
    forbidden = _ForbiddenClient()
    monkeypatch.setattr(news_summarizer, "client", forbidden)
    monkeypatch.setattr(news_summarizer, "_managed_client", None)
    monkeypatch.setattr(news_summarizer, "_managed_client_pid", None)
    monkeypatch.setattr(news_summarizer, "_client_lock", threading.Lock())

    def _no_network(self, request):
        raise RuntimeError(f"테스트에서 실제 네트워크 요청을 보냈습니다: {request.method} {request.url.host}")

    monkeypatch.setattr(httpx2.HTTPTransport, "handle_request", _no_network)
    try:
        import httpx
        monkeypatch.setattr(httpx.HTTPTransport, "handle_request", _no_network)
    except ImportError:
        pass

    yield
    assert forbidden.models.calls == [], "대역 없이 news_summarizer.client 를 호출한 테스트가 있습니다."
    assert not news_summarizer._client_lock.locked(), "테스트 종료 후 news_summarizer._client_lock 이 잠긴 상태입니다."


# --- 클라이언트 대역 테스트: 요청 설정 확인 ---

def _ok_response(text):
    return types.GenerateContentResponse(candidates=[types.Candidate(
        content=types.Content(role="model", parts=[types.Part(text=text)]),
        finish_reason=types.FinishReason.STOP)])


@pytest.fixture
def mock_models(mocker):
    """news_summarizer.client 를 MagicMock 으로 바꾼다."""
    return mocker.patch.object(news_summarizer, 'client').models


def test_summarize_news_request_arguments(mock_models):
    """모델명, 프롬프트(제목·내용·문장 수), 요청 설정을 넘기고, 응답의 앞뒤 공백을 지운 요약을 돌려준다."""
    mock_models.generate_content.return_value = _ok_response("\n  * 요약 1\n* 요약 2  \n")

    assert news_summarizer.summarize_news(NEWS_ITEM, num_sentences=5) == "* 요약 1\n* 요약 2"

    mock_models.generate_content.assert_called_once()
    kwargs = mock_models.generate_content.call_args.kwargs
    assert kwargs["model"] == "gemini-3.5-flash-lite"
    assert NEWS_ITEM["title"] in kwargs["contents"]
    assert NEWS_ITEM["content"] in kwargs["contents"]
    assert "5문장으로" in kwargs["contents"]
    assert kwargs["config"] is news_summarizer.GEMINI_REQUEST_CONFIG


def test_summarize_news_default_num_sentences_and_missing_fields(mock_models):
    """문장 수 기본값은 3, 제목·내용이 없으면 '제목 없음'·'내용 없음' 으로 채운다."""
    mock_models.generate_content.return_value = _ok_response("요약")

    assert news_summarizer.summarize_news({}) == "요약"
    contents = mock_models.generate_content.call_args.kwargs["contents"]
    assert "3문장으로" in contents
    assert "뉴스 제목: 제목 없음" in contents
    assert "뉴스 내용: 내용 없음" in contents


def test_request_config_values():
    """시도당 120초(120000ms), 503 만 최대 4회 시도(1초 시작, 1.3배, 최대 10초, jitter 1), 자동 이어받기·캐시 쓰기 끔"""
    config = news_summarizer.GEMINI_REQUEST_CONFIG
    assert config.http_options.timeout == 120_000
    retry = config.http_options.retry_options
    assert retry.attempts == 4
    assert retry.initial_delay == 1.0
    assert retry.exp_base == 1.3
    assert retry.max_delay == 10.0
    assert retry.jitter == 1.0
    assert retry.http_status_codes == [503]
    assert config.automatic_continuation is False
    assert config.cache_control == types.RequestCacheControl(mode=types.RequestCacheControlMode.OFF)


@pytest.mark.parametrize("error, expected", [
    (errors.ServerError(503, {"error": {"code": 503, "message": OVERLOADED_MESSAGE, "status": "UNAVAILABLE"}}),
     f"요약 실패: 503 {OVERLOADED_MESSAGE}"),
    (errors.ClientError(429, {"error": {"code": 429, "message": "quota", "status": "RESOURCE_EXHAUSTED",
                                        "details": [{"@type": "type.googleapis.com/google.rpc.RetryInfo",
                                                     "retryDelay": "28s"}]}}),
     "요약 실패: 429 quota"),
    (RuntimeError("boom"), "요약 실패: boom"),
    (httpx2.ReadTimeout("The read operation timed out"), "요약 실패: The read operation timed out"),
], ids=["503", "429", "other_exception", "read_timeout"])
def test_summarize_news_failure_text(mock_models, error, expected):
    """예외를 밖으로 내지 않고 '요약 실패: <설명>' 을 돌려준다. API 오류는 '<코드> <메시지>' 형태."""
    mock_models.generate_content.side_effect = error

    assert news_summarizer.summarize_news(NEWS_ITEM) == expected


@pytest.mark.parametrize("response", [
    types.GenerateContentResponse(
        prompt_feedback=types.GenerateContentResponsePromptFeedback(block_reason=types.BlockedReason.SAFETY)),
    types.GenerateContentResponse(candidates=[types.Candidate(finish_reason=types.FinishReason.SAFETY)]),
], ids=["prompt_blocked", "candidate_without_content"])
def test_summarize_news_response_without_text(mock_models, response):
    """응답에 텍스트가 없으면 '요약 실패: Gemini API 응답에 텍스트가 없습니다 (...)' 를 돌려준다."""
    mock_models.generate_content.return_value = response

    result = news_summarizer.summarize_news(NEWS_ITEM)

    assert result.startswith("요약 실패: Gemini API 응답에 텍스트가 없습니다 (")
    assert "SAFETY" in result


# --- 실제 SDK 경로 테스트 (가짜 HTTP 전송 계층) ---
#
# 더미 API 키와 httpx2.MockTransport 를 쓰는 실제 genai.Client 로 SDK 코드(요청 설정 적용, 예외 변환,
# tenacity 재시도)를 그대로 거친다.
#   - 전송 계층 주입: HttpOptions(client_args={'transport': ...}) 는 그대로 httpx2.Client(**client_args) 에 전달된다
#     (google/genai/_api_client.py 의 BaseApiClient.__init__).
#   - SDK 의 재시도 대기(tenacity)는 tenacity.nap.sleep -> time.sleep 을 부르므로 tenacity.nap.time 을 대역으로 바꿔
#     실제로 기다리지 않고 대기 시간만 기록한다.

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


OVERLOADED_BODY = _error_body(503, "UNAVAILABLE", OVERLOADED_MESSAGE)
QUOTA_BODY = _error_body(429, "RESOURCE_EXHAUSTED", "You exceeded your current quota.", [
    {"@type": "type.googleapis.com/google.rpc.QuotaFailure",
     "violations": [{"quotaId": "GenerateRequestsPerMinutePerProjectPerModel-FreeTier"}]},
    {"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": "28s"},
])


class FakeGeminiServer:
    """
    httpx2.MockTransport 의 핸들러. 받은 요청을 기록하고, 정해 둔 응답이나 예외를 차례로 돌려준다.
    목록을 다 쓰면 마지막 항목을 계속 돌려준다(예: '계속 503').
    """

    def __init__(self):
        self.items = []
        self.requests = []

    def respond(self, *items):
        """items: 예외 인스턴스(전송 계층에서 던짐) 또는 _http(...) 로 만든 응답 함수"""
        self.items = list(items)

    def handler(self, request):
        self.requests.append(request)
        item = self.items.pop(0) if len(self.items) > 1 else self.items[0]
        if isinstance(item, BaseException):
            raise item
        return item()


class FakeSleep:
    """tenacity.nap 이 쓰는 time 모듈 대역. SDK 재시도 대기를 기록만 한다."""

    def __init__(self):
        self.sleeps = []

    def sleep(self, seconds):
        self.sleeps.append(seconds)


@pytest.fixture
def sdk_news(mocker, monkeypatch):
    """news_summarizer.client 를 가짜 전송 계층을 쓰는 실제 genai.Client 로 바꾸고, SDK 재시도 대기를 기록만 하게 한다."""
    for name in ("GOOGLE_GENAI_HTTP_CLIENT", "GOOGLE_GENAI_USE_VERTEXAI", "GOOGLE_GENAI_CLIENT_MODE",
                 "GOOGLE_GEMINI_BASE_URL", "GOOGLE_GENAI_API_VERSION"):
        monkeypatch.delenv(name, raising=False)

    sdk_sleep = FakeSleep()
    mocker.patch.object(tenacity.nap, 'time', sdk_sleep)
    server = FakeGeminiServer()
    sdk_client = genai.Client(
        api_key=DUMMY_API_KEY,
        vertexai=False,
        http_options=types.HttpOptions(client_args={"transport": httpx2.MockTransport(server.handler)}),
    )
    mocker.patch.object(news_summarizer, 'client', sdk_client)
    return server, sdk_sleep


def _assert_backoff(sleeps):
    """SDK 재시도 대기: n 번째 대기는 1.3**(n-1) 초 + 0~1초 무작위 (최대 10초)"""
    for n, seconds in enumerate(sleeps, start=1):
        base = 1.0 * 1.3 ** (n - 1)
        assert base <= seconds <= min(base + 1.0, 10.0)


def test_sdk_success_strips_and_sends_prompt(sdk_news):
    """정상 응답: 앞뒤 공백을 지운 요약을 돌려주고, 요청에 모델·프롬프트·캐시 제어·시간 제한이 실린다."""
    server, sdk_sleep = sdk_news
    server.respond(_http(200, _ok_body("\n\n* 요약 1\n* 요약 2\n  ")))

    assert news_summarizer.summarize_news(NEWS_ITEM, num_sentences=4) == "* 요약 1\n* 요약 2"
    assert len(server.requests) == 1
    request = server.requests[0]
    assert request.url.path.endswith("/models/gemini-3.5-flash-lite:generateContent")
    body = json.loads(request.content)
    assert body["cacheControl"] == {"mode": "OFF"}
    prompt = body["contents"][0]["parts"][0]["text"]
    assert "4문장으로" in prompt
    assert NEWS_ITEM["title"] in prompt and NEWS_ITEM["content"] in prompt
    assert request.extensions["timeout"]["read"] == 120.0
    assert request.headers["x-server-timeout"] == "120"
    assert sdk_sleep.sleeps == []


def test_sdk_503_retried_up_to_four_requests(sdk_news):
    """503 이 계속되면 SDK 가 HTTP 요청 4회(시도마다 120초 제한) 후 '요약 실패: 503 <메시지>' 를 돌려준다."""
    server, sdk_sleep = sdk_news
    server.respond(_http(503, OVERLOADED_BODY))

    result = news_summarizer.summarize_news(NEWS_ITEM)

    assert result == f"요약 실패: 503 {OVERLOADED_MESSAGE}"
    assert len(server.requests) == 4
    assert [request.extensions["timeout"]["read"] for request in server.requests] == [120.0] * 4
    assert [request.headers["x-server-timeout"] for request in server.requests] == ["120"] * 4
    assert len(sdk_sleep.sleeps) == 3
    _assert_backoff(sdk_sleep.sleeps)


def test_sdk_503_then_success(sdk_news):
    """503 두 번 뒤 성공하면 요약을 돌려준다."""
    server, sdk_sleep = sdk_news
    server.respond(_http(503, OVERLOADED_BODY), _http(503, OVERLOADED_BODY), _http(200, _ok_body(" 요약 ")))

    assert news_summarizer.summarize_news(NEWS_ITEM) == "요약"
    assert len(server.requests) == 3
    assert len(sdk_sleep.sleeps) == 2
    _assert_backoff(sdk_sleep.sleeps)


@pytest.mark.parametrize("code, body, expected_message", [
    (429, QUOTA_BODY, "You exceeded your current quota."),
    (400, _error_body(400, "INVALID_ARGUMENT", "Request contains an invalid argument."),
     "Request contains an invalid argument."),
    (500, _error_body(500, "INTERNAL", "An internal error has occurred."), "An internal error has occurred."),
    (504, _error_body(504, "DEADLINE_EXCEEDED", "Deadline expired before operation could complete."),
     "Deadline expired before operation could complete."),
], ids=["429", "400", "500", "504"])
def test_sdk_non_503_errors_not_retried(sdk_news, code, body, expected_message):
    """503 이 아닌 API 오류는 요청 1회 후 '요약 실패: <코드> <메시지>'. 응답 본문 dict 는 문구에 넣지 않는다."""
    server, sdk_sleep = sdk_news
    server.respond(_http(code, body))

    result = news_summarizer.summarize_news(NEWS_ITEM)

    assert result == f"요약 실패: {code} {expected_message}"
    assert len(server.requests) == 1
    assert sdk_sleep.sleeps == []
    assert "{" not in result and "'error'" not in result and "details" not in result


@pytest.mark.parametrize("transport_error, expected_requests", [
    (httpx2.ReadTimeout("The read operation timed out"), 4),           # SDK 재시도 대상(TimeoutException)
    (httpx2.ConnectTimeout("timed out"), 4),                           # SDK 재시도 대상(TimeoutException)
    (httpx2.ConnectError("[Errno 111] Connection refused"), 4),        # SDK 재시도 대상(ConnectError)
    (httpx2.ReadError("[Errno 104] Connection reset by peer"), 1),     # SDK 재시도 대상 아님
    (httpx2.RemoteProtocolError("Server disconnected without sending a response."), 1),  # SDK 재시도 대상 아님
], ids=["read_timeout", "connect_timeout", "connect_error", "read_error", "remote_protocol_error"])
def test_sdk_transport_errors(sdk_news, transport_error, expected_requests):
    """
    retry_options 가 있으면 SDK 는 상태 코드와 상관없이 시간 초과·ConnectError 도 같은 횟수 안에서 재시도한다.
    그 밖의 전송 계층 오류는 재시도하지 않는다. 어느 쪽이든 예외 대신 '요약 실패: <예외 메시지>' 를 돌려준다.
    """
    server, sdk_sleep = sdk_news
    server.respond(transport_error)

    result = news_summarizer.summarize_news(NEWS_ITEM)

    assert result == f"요약 실패: {transport_error}"
    assert len(server.requests) == expected_requests
    assert len(sdk_sleep.sleeps) == expected_requests - 1
    _assert_backoff(sdk_sleep.sleeps)


@pytest.mark.parametrize("body", [
    {"promptFeedback": {"blockReason": "SAFETY"}},
    {"candidates": [{"finishReason": "SAFETY"}]},
    {"candidates": [{"content": {"role": "model", "parts": [{"functionCall": {"name": "f", "args": {}}}]},
                     "finishReason": "STOP"}]},
], ids=["prompt_blocked", "candidate_without_content", "no_text_part"])
def test_sdk_response_without_text(sdk_news, body):
    """텍스트 없는 응답은 재시도 없이 '요약 실패: Gemini API 응답에 텍스트가 없습니다 (...)'."""
    server, sdk_sleep = sdk_news
    server.respond(_http(200, body))

    result = news_summarizer.summarize_news(NEWS_ITEM)

    assert result.startswith("요약 실패: Gemini API 응답에 텍스트가 없습니다 (")
    assert len(server.requests) == 1
    assert sdk_sleep.sleeps == []


def test_sdk_does_not_follow_continuation(sdk_news):
    """응답이 CONTINUATION 으로 끝나도 후속 요청을 보내지 않는다(automatic_continuation=False)."""
    server, sdk_sleep = sdk_news
    server.respond(_http(200, _ok_body("앞부분", finish_reason="CONTINUATION", continuationToken="YWJj")),
                   _http(200, _ok_body("뒷부분")))

    assert news_summarizer.summarize_news(NEWS_ITEM) == "앞부분"
    assert len(server.requests) == 1


@pytest.mark.parametrize("failure", [
    _http(503, OVERLOADED_BODY),
    _http(400, _error_body(400, "INVALID_ARGUMENT", "API key not valid. Please pass a valid API key.")),
    httpx2.ConnectError("[Errno 111] Connection refused"),
], ids=["503", "400", "connect_error"])
def test_sdk_api_key_not_in_logs_or_result(sdk_news, caplog, failure):
    """오류 로그와 반환값에 API 키가 섞여 나오지 않는다."""
    server, sdk_sleep = sdk_news
    server.respond(failure)
    caplog.set_level("DEBUG")

    result = news_summarizer.summarize_news(NEWS_ITEM)

    assert server.requests[0].headers["x-goog-api-key"] == DUMMY_API_KEY
    assert result.startswith("요약 실패: ")
    assert DUMMY_API_KEY not in result
    assert caplog.records
    assert DUMMY_API_KEY not in caplog.text
    for record in caplog.records:
        assert DUMMY_API_KEY not in record.getMessage()
        assert DUMMY_API_KEY not in (record.exc_text or "")


def test_sdk_retries_do_not_really_sleep(sdk_news):
    """SDK 재시도 대기를 대역으로 바꿨으므로 503 4회도 실제로는 거의 시간이 걸리지 않는다."""
    server, sdk_sleep = sdk_news
    server.respond(_http(503, OVERLOADED_BODY))

    started = time.monotonic()
    news_summarizer.summarize_news(NEWS_ITEM)

    assert len(sdk_sleep.sleeps) == 3
    assert time.monotonic() - started < 1.0


# --- 실패 문구의 오류 설명(_describe_error): 본문 dict 제외, 상태 대체, 공백 정리, 길이 제한 ---

MAX_DESCRIPTION = 500  # news_summarizer.API_ERROR_DESCRIPTION_MAX_LENGTH 와 같아야 한다


def _bad_gateway_html():
    """프록시/로드밸런서가 돌려주는 수 KB 짜리 여러 줄 HTML 오류 페이지"""
    rows = "\n".join(f"      <li>upstream node {i:04d} did not respond in time</li>" for i in range(120))
    return ("<!DOCTYPE html>\n<html>\n  <head>\n    <title>502 Bad Gateway</title>\n  </head>\n  <body>\n"
            "    <h1>Bad Gateway</h1>\n    <ul>\n" + rows + "\n    </ul>\n  </body>\n</html>\n")


QUOTA_MULTILINE_MESSAGE = (
    "You exceeded your current quota, please check your plan and billing details. "
    "For more information on this error, head to: https://ai.google.dev/gemini-api/docs/rate-limits.\n"
    "* Quota exceeded for metric: generativelanguage.googleapis.com/generate_content_free_tier_requests, "
    "limit: 15, model: gemini-3.5-flash-lite\n"
    "* Quota exceeded for metric: generativelanguage.googleapis.com/generate_content_free_tier_input_token_count, "
    "limit: 250000, model: gemini-3.5-flash-lite\n"
    "Please retry in 28.123456789s."
)


def test_description_max_length_constant():
    assert news_summarizer.API_ERROR_DESCRIPTION_MAX_LENGTH == MAX_DESCRIPTION


def test_sdk_empty_body_504_uses_status_without_dict(sdk_news):
    """본문 없는 504: SDK 는 message='' 와 status='Gateway Timeout' 을 만든다 -> 상태로 대체하고 dict 는 넣지 않는다."""
    server, sdk_sleep = sdk_news
    server.respond(lambda: httpx2.Response(504, text=""))

    assert news_summarizer.summarize_news(NEWS_ITEM) == "요약 실패: 504 Gateway Timeout"
    assert len(server.requests) == 1


def test_sdk_html_502_is_single_line_and_truncated(sdk_news):
    """수 KB 짜리 여러 줄 HTML 502: 한 줄로 합치고, 설명은 500자에서 잘라 '...' 를 붙인다."""
    html = _bad_gateway_html()
    collapsed = " ".join(html.split())
    assert len(html) > 4000 and "\n" in html
    assert not collapsed[MAX_DESCRIPTION - 1].isspace()  # 잘리는 자리가 공백이 아니어야 기대값이 명확하다
    server, sdk_sleep = sdk_news
    server.respond(lambda: httpx2.Response(502, text=html, headers={"content-type": "text/html"}))

    result = news_summarizer.summarize_news(NEWS_ITEM)

    assert "\n" not in result and "\r" not in result and "  " not in result
    assert result.startswith("요약 실패: 502 ")
    description = result[len("요약 실패: 502 "):]
    assert description == collapsed[:MAX_DESCRIPTION] + "..."
    assert len(description) == MAX_DESCRIPTION + 3
    assert "{" not in result
    assert len(server.requests) == 1


def test_sdk_multiline_quota_message_joined_without_truncation(sdk_news):
    """여러 줄로 된 400자 안팎의 429 메시지는 자르지 않고 한 줄로 합친다."""
    assert 350 <= len(QUOTA_MULTILINE_MESSAGE) <= MAX_DESCRIPTION and "\n" in QUOTA_MULTILINE_MESSAGE
    server, sdk_sleep = sdk_news
    server.respond(_http(429, {"error": {"code": 429, "message": QUOTA_MULTILINE_MESSAGE,
                                         "status": "RESOURCE_EXHAUSTED", "details": QUOTA_BODY["error"]["details"]}}))

    result = news_summarizer.summarize_news(NEWS_ITEM)

    assert result == "요약 실패: 429 " + " ".join(QUOTA_MULTILINE_MESSAGE.split())
    assert "\n" not in result and not result.endswith("...")
    assert "Please retry in 28.123456789s." in result
    assert len(server.requests) == 1


@pytest.mark.parametrize("message, expected_description", [
    ("a" * MAX_DESCRIPTION, "a" * MAX_DESCRIPTION),                                  # 정확히 500자: 그대로
    ("a" * (MAX_DESCRIPTION + 1), "a" * MAX_DESCRIPTION + "..."),                    # 501자: 잘림
    ("a" * (MAX_DESCRIPTION - 1), "a" * (MAX_DESCRIPTION - 1)),                      # 499자: 그대로
    ("a " * 250 + "\n\n\t", ("a " * 250).strip()),                                   # 공백 정리 후 499자: 그대로
    (" \n ".join(["b" * 99] * 5) + "    \n", " ".join(["b" * 99] * 5)),             # 원문 512자, 정리 후 499자: 그대로
    ("  ".join(["c" * 100] * 5), " ".join(["c" * 100] * 5)[:MAX_DESCRIPTION] + "..."),  # 정리 후 504자: 잘림
], ids=["exactly_500", "501", "499", "spaces_collapsed_499", "long_raw_but_499_after_collapse", "504_after_collapse"])
def test_sdk_description_length_boundary(sdk_news, message, expected_description):
    """설명 길이는 공백을 정리한 뒤의 글자 수로 판단한다: 500자까지는 그대로, 넘으면 500자 + '...'."""
    server, sdk_sleep = sdk_news
    server.respond(_http(400, _error_body(400, "INVALID_ARGUMENT", message)))

    assert news_summarizer.summarize_news(NEWS_ITEM) == f"요약 실패: 400 {expected_description}"


@pytest.mark.parametrize("respond, expected", [
    (_http(503, {"error": {"code": 503, "status": "UNAVAILABLE"}}), "요약 실패: 503 UNAVAILABLE"),         # message 없음
    (_http(400, {"error": {"code": 400}}), "요약 실패: 400"),                                              # 둘 다 없음
    (_http(429, {"error": {"code": 429, "message": "  \n\t ", "status": "RESOURCE_EXHAUSTED"}}),
     "요약 실패: 429 RESOURCE_EXHAUSTED"),                                                                 # 공백뿐인 message
    (_http(400, {"error": {"code": 400, "message": "", "status": " \n "}}), "요약 실패: 400"),             # 둘 다 공백뿐
    (_http(500, {"error": {"code": 500, "message": None, "status": None}}), "요약 실패: 500"),            # 둘 다 null
    (_http(400, ["not", "an", "object"]), "요약 실패: 400"),                                               # 본문이 dict 아님
    (lambda: httpx2.Response(503, text=""), "요약 실패: 503 Service Unavailable"),                         # 본문 없는 503(재시도 후)
], ids=["status_only", "neither", "blank_message", "both_blank", "both_null", "non_object_body", "empty_body_503"])
def test_sdk_description_fallbacks(sdk_news, respond, expected):
    """message 가 비면 status, 둘 다 없으면 코드만 쓴다. 어느 경우에도 본문 dict 는 넣지 않는다."""
    server, sdk_sleep = sdk_news
    server.respond(respond)

    result = news_summarizer.summarize_news(NEWS_ITEM)

    assert result == expected
    assert "{" not in result and "[" not in result


@pytest.mark.parametrize("error", [
    RuntimeError("첫 줄\n  둘째 줄\t\t탭"),
    ValueError("x" * 2000),
    httpx2.RemoteProtocolError("Server disconnected\nwithout sending a response."),
], ids=["multiline", "very_long", "transport_multiline"])
def test_non_api_error_description_is_str_unchanged(mock_models, error):
    """errors.APIError 가 아닌 예외는 공백 정리·자르기 없이 str(exc) 를 그대로 쓴다."""
    mock_models.generate_content.side_effect = error

    assert news_summarizer.summarize_news(NEWS_ITEM) == f"요약 실패: {error}"


def test_describe_error_directly():
    """_describe_error 단위 확인: APIError 는 '<코드> <설명>' 한 줄, 그 밖은 str(exc)"""
    describe = news_summarizer._describe_error
    assert describe(errors.ServerError(504, {"message": "", "status": "Gateway Timeout"})) == "504 Gateway Timeout"
    assert describe(errors.ClientError(400, {"error": {"code": 400, "message": "bad\n\nrequest"}})) == "400 bad request"
    assert describe(errors.ClientError(404, {})) == "404"
    assert describe(KeyError("k")) == str(KeyError("k"))


@pytest.mark.parametrize("respond", [
    lambda: httpx2.Response(504, text=""),
    lambda: httpx2.Response(502, text=_bad_gateway_html()),
    _http(429, {"error": {"code": 429, "message": QUOTA_MULTILINE_MESSAGE, "status": "RESOURCE_EXHAUSTED"}}),
    httpx2.RemoteProtocolError("Server disconnected\nwithout sending a response."),
], ids=["empty_504", "html_502", "multiline_429", "transport_error"])
def test_log_and_result_use_same_description(sdk_news, caplog, respond):
    """오류 로그와 반환 문구에 같은 설명이 들어간다."""
    server, sdk_sleep = sdk_news
    server.respond(respond)
    caplog.set_level("ERROR")

    result = news_summarizer.summarize_news(NEWS_ITEM)

    assert result.startswith("요약 실패: ")
    description = result[len("요약 실패: "):]
    logged = [record.getMessage() for record in caplog.records if record.name == news_summarizer.logger.name]
    assert logged == [f"뉴스 ID {NEWS_ITEM['id']} 요약 중 오류 발생: {description}"]


# --- main(): 요약 완료 로그, 요약 전문 로그 레벨, 저장 JSON ---
#
# main() 은 {pjt_home_path}/data/<뉴스소스>_articles.json 10개를 읽고 {pjt_home_path}/data/summarized_news.json 을 쓴다.
# 저장소의 data/ 를 건드리지 않도록 news_summarizer.pjt_home_path 를 tmp_path 로 바꾸고, GCS 내려받기·업로드는 대역으로 바꾼다.

NEWS_SOURCES = ['zdnet_semiconductor', 'zdnet_automotive', 'zdnet_battery', 'zdnet_computing',
                'thelec_semiconductor', 'thelec_battery', 'thelec_defense_energy',
                'etnews_electronics', 'etnews_software', 'etnews_it']
SUMMARY_FAILURE_PREFIX = "요약 실패:"  # news_summarizer.SUMMARY_FAILURE_PREFIX 를 쓰지 않고 따로 적어, 한쪽만 바뀌면 잡는다


def _article(title, url, content="본문", published_date="2025-06-28"):
    return {"id": url, "title": title, "url": url, "content": content, "published_date": published_date}


class FakeReuseSource:
    """
    gcs_download_json.download_gcs_to_local 대역. 운영 코드가 부르는 형태(키워드 인자 4개)로만 받고, 받은 인자를 calls 에 남긴다.
    sources[일자] 에 넣은 값에 따라 동작한다. 넣지 않은 일자는 1(GCS 에 파일 없음)을 돌려준다.
      - 목록·dict: local_file_path/file_name 에 JSON 으로 쓰고 0 / bytes: 그대로 쓰고 0
      - int: 파일을 쓰지 않고 그 값을 돌려준다 / 예외: 그 예외를 던진다
    """

    def __init__(self):
        self.sources = {}
        self.calls = []

    def download(self, *, file_name, date_str, local_file_path, missing_ok):
        self.calls.append({"file_name": file_name, "date_str": date_str, "local_file_path": local_file_path,
                           "missing_ok": missing_ok})
        value = self.sources.get(date_str, 1)
        if isinstance(value, Exception):
            raise value
        if isinstance(value, int):
            return value
        if not isinstance(value, bytes):
            value = json.dumps(value, ensure_ascii=False).encode("utf-8")
        with open(os.path.join(local_file_path, file_name), "wb") as f:
            f.write(value)
        return 0


@pytest.fixture
def reuse_source(mocker):
    """재사용 원본(GCS 일자별 summarized_news.json) 내려받기 대역. main_env 와 함께 받으면 같은 대역이다."""
    source = FakeReuseSource()
    mocker.patch.object(news_summarizer.gcs_download_json, "download_gcs_to_local", side_effect=source.download)
    return source


@pytest.fixture
def main_env(tmp_path, monkeypatch, mocker, reuse_source):
    """
    main() 실행 환경: pjt_home_path 를 tmp_path 로 바꾸고 data/ 에 빈 기사 파일 10개를 만든다.
    GCS 내려받기는 reuse_source 대역이 받는다(기본은 재사용 원본 없음). 원본을 넣을 테스트는 reuse_source 도 함께 받는다.
    반환값: (기사 파일 채우는 함수 set_articles(소스명, 기사 목록), 요약 JSON 경로, GCS 업로드 대역)
    """
    monkeypatch.setattr(news_summarizer, "pjt_home_path", str(tmp_path))
    data_dir = tmp_path / "data"
    data_dir.mkdir()

    def set_articles(source, articles):
        (data_dir / f"{source}_articles.json").write_text(json.dumps(articles, ensure_ascii=False), encoding="utf-8")

    for source in NEWS_SOURCES:
        set_articles(source, [])
    upload = mocker.patch.object(news_summarizer.gcs_upload_json, "upload_local_file_to_gcs")
    return set_articles, data_dir / "summarized_news.json", upload


def _logged(caplog, level=None):
    """news_summarizer 로거가 남긴 (레벨, 메시지) 목록. level 을 주면 그 레벨 이상만."""
    return [(r.levelno, r.getMessage()) for r in caplog.records
            if r.name == news_summarizer.logger.name and (level is None or r.levelno >= level)]


def _done_messages(caplog):
    return [message for _, message in _logged(caplog) if message.endswith("요약 되었습니다.")]


def test_main_logs_summary_done_with_title_and_url(main_env, mock_models, caplog):
    """요약에 성공하면 '<타이틀> (<url>) 요약 되었습니다.' 를 INFO 로 남긴다."""
    set_articles, output_path, upload = main_env
    set_articles("zdnet_semiconductor", [_article("삼성전자 2나노 양산", "https://zdnet.co.kr/a")])
    mock_models.generate_content.return_value = _ok_response("* 요약")
    caplog.set_level(logging.INFO, logger=news_summarizer.logger.name)

    news_summarizer.main("20250628")

    done = [(level, message) for level, message in _logged(caplog) if message.endswith("요약 되었습니다.")]
    assert done == [(logging.INFO, "삼성전자 2나노 양산 (https://zdnet.co.kr/a) 요약 되었습니다.")]


@pytest.mark.parametrize("length, shortened", [(1, False), (29, False), (30, False), (31, True), (60, True)],
                         ids=["1", "29", "30", "31", "60"])
def test_main_log_title_30_char_boundary(main_env, mock_models, caplog, length, shortened):
    """타이틀이 30자 이하면 그대로, 31자부터는 앞 30자 + '...' 로 로그에 남기고, 저장 JSON 의 title 은 원본 전체다."""
    set_articles, output_path, upload = main_env
    title = "".join(chr(0xAC00 + i) for i in range(length))  # 글자마다 달라서 잘린 위치가 드러난다
    set_articles("zdnet_semiconductor", [_article(title, "https://zdnet.co.kr/a")])
    mock_models.generate_content.return_value = _ok_response("* 요약")
    caplog.set_level(logging.INFO, logger=news_summarizer.logger.name)

    news_summarizer.main("20250628")

    expected_title = title[:30] + "..." if shortened else title
    assert _done_messages(caplog) == [f"{expected_title} (https://zdnet.co.kr/a) 요약 되었습니다."]
    assert json.loads(output_path.read_text(encoding="utf-8"))[0]["title"] == title


def test_main_no_done_log_when_summary_fails(main_env, mock_models, caplog):
    """
    실제 summarize_news 의 실패 경로(generate_content 예외)를 타면 '요약 실패: <설명>' 이 저장되고,
    요약 완료 로그는 남기지 않는다. 성공한 기사에만 남는다. main() 은 종료하지 않는다.
    """
    set_articles, output_path, upload = main_env
    set_articles("zdnet_semiconductor", [_article("실패 기사", "https://zdnet.co.kr/fail"),
                                         _article("성공 기사", "https://zdnet.co.kr/ok")])
    mock_models.generate_content.side_effect = [RuntimeError("boom"), _ok_response("* 요약")]
    caplog.set_level(logging.INFO, logger=news_summarizer.logger.name)

    news_summarizer.main("20250628")  # SystemExit 이 나면 테스트 실패

    assert _done_messages(caplog) == ["성공 기사 (https://zdnet.co.kr/ok) 요약 되었습니다."]
    assert not any("실패 기사" in message and message.endswith("요약 되었습니다.") for _, message in _logged(caplog))
    saved = {item["url"]: item["summary"] for item in json.loads(output_path.read_text(encoding="utf-8"))}
    assert saved == {"https://zdnet.co.kr/fail": "요약 실패: boom", "https://zdnet.co.kr/ok": "* 요약"}


@pytest.mark.parametrize("error, expected_summary", [
    (RuntimeError("boom"), "요약 실패: boom"),
    (errors.ServerError(503, {"error": {"code": 503, "message": OVERLOADED_MESSAGE, "status": "UNAVAILABLE"}}),
     f"요약 실패: 503 {OVERLOADED_MESSAGE}"),
], ids=["runtime_error", "api_503"])
def test_main_no_done_log_for_each_real_failure(main_env, mock_models, caplog, error, expected_summary):
    """오류 종류와 상관없이 실제 실패 문구는 SUMMARY_FAILURE_PREFIX 로 판별되어 완료 로그가 남지 않는다."""
    set_articles, output_path, upload = main_env
    set_articles("zdnet_semiconductor", [_article("실패 기사", "https://zdnet.co.kr/fail")])
    mock_models.generate_content.side_effect = error
    caplog.set_level(logging.INFO, logger=news_summarizer.logger.name)

    news_summarizer.main("20250628")

    assert _done_messages(caplog) == []
    assert json.loads(output_path.read_text(encoding="utf-8"))[0]["summary"] == expected_summary


def test_main_no_done_log_when_response_has_no_text(main_env, mock_models, caplog):
    """응답에 텍스트가 없는 실패(안전 필터 등)도 실제 summarize_news 가 만든 문구로 판별되어 완료 로그가 없다."""
    set_articles, output_path, upload = main_env
    set_articles("zdnet_semiconductor", [_article("차단 기사", "https://zdnet.co.kr/blocked")])
    mock_models.generate_content.return_value = types.GenerateContentResponse(
        prompt_feedback=types.GenerateContentResponsePromptFeedback(block_reason=types.BlockedReason.SAFETY))
    caplog.set_level(logging.INFO, logger=news_summarizer.logger.name)

    news_summarizer.main("20250628")

    assert _done_messages(caplog) == []
    assert json.loads(output_path.read_text(encoding="utf-8"))[0]["summary"].startswith(
        "요약 실패: Gemini API 응답에 텍스트가 없습니다 (")


def test_summary_failure_prefix_matches_summarize_news_failure_text(mock_models):
    """SUMMARY_FAILURE_PREFIX 와 summarize_news 의 실패 문구가 따로 적혀 있으므로, 실제 실패 문구가 접두어로 시작하는지 확인한다."""
    mock_models.generate_content.side_effect = RuntimeError("boom")

    failure = news_summarizer.summarize_news(NEWS_ITEM)

    assert news_summarizer.SUMMARY_FAILURE_PREFIX == SUMMARY_FAILURE_PREFIX
    assert failure.startswith(news_summarizer.SUMMARY_FAILURE_PREFIX)


def test_main_summary_text_is_debug_only(main_env, mock_models, caplog):
    """요약 전문은 DEBUG 로만 남는다. 로거 레벨이 INFO 이므로 콘솔(INFO 이상)에는 나오지 않는다."""
    set_articles, output_path, upload = main_env
    set_articles("zdnet_semiconductor", [_article("기사", "https://zdnet.co.kr/a")])
    summary = "* 첫째 요약 문장\n* 둘째 요약 문장"
    mock_models.generate_content.return_value = _ok_response(summary)
    assert news_summarizer.logger.level == logging.INFO

    # 기본 설정(INFO): 요약 전문이 어떤 로그에도 없다
    caplog.set_level(logging.INFO, logger=news_summarizer.logger.name)
    news_summarizer.main("20250628")
    assert "첫째 요약 문장" not in caplog.text
    assert all(level == logging.INFO for level, _ in _logged(caplog))

    # DEBUG 로 낮추면 요약 전문이 DEBUG 레벨 로그로만 나온다
    caplog.clear()
    caplog.set_level(logging.DEBUG, logger=news_summarizer.logger.name)
    news_summarizer.main("20250628")
    with_summary = [(level, message) for level, message in _logged(caplog) if "첫째 요약 문장" in message]
    assert with_summary == [(logging.DEBUG, f"요약:\n{summary}\n")]


def test_main_summary_text_not_written_to_console(main_env, mock_models):
    """모듈 로거에 붙은 실제 콘솔 핸들러(INFO 로거)로 보내도 요약 전문은 출력되지 않고 완료 로그는 출력된다."""
    set_articles, output_path, upload = main_env
    set_articles("zdnet_semiconductor", [_article("기사", "https://zdnet.co.kr/a")])
    mock_models.generate_content.return_value = _ok_response("* 비밀스러운 요약 전문")
    stream = io.StringIO()
    console = logging.StreamHandler(stream)
    console.setFormatter(news_summarizer.stream_log.formatter)
    news_summarizer.logger.addHandler(console)
    try:
        news_summarizer.main("20250628")
    finally:
        news_summarizer.logger.removeHandler(console)

    assert "비밀스러운 요약 전문" not in stream.getvalue()
    assert "기사 (https://zdnet.co.kr/a) 요약 되었습니다." in stream.getvalue()


def test_main_title_none_does_not_exit(main_env, mock_models, caplog):
    """title 이 null(None) 이어도 main() 은 sys.exit 없이 끝까지 돌고, 저장 JSON 의 title 은 null 그대로다."""
    set_articles, output_path, upload = main_env
    set_articles("zdnet_semiconductor", [_article(None, "https://zdnet.co.kr/none"),
                                         _article("다음 기사", "https://zdnet.co.kr/next")])
    mock_models.generate_content.return_value = _ok_response("* 요약")
    caplog.set_level(logging.INFO, logger=news_summarizer.logger.name)

    news_summarizer.main("20250628")  # SystemExit 이 나면 테스트 실패

    assert not any(level >= logging.ERROR for level, _ in _logged(caplog))
    done = _done_messages(caplog)
    assert len(done) == 2
    assert done[0].endswith("(https://zdnet.co.kr/none) 요약 되었습니다.") or \
        done[1].endswith("(https://zdnet.co.kr/none) 요약 되었습니다.")
    saved = {item["url"]: item["title"] for item in json.loads(output_path.read_text(encoding="utf-8"))}
    assert saved == {"https://zdnet.co.kr/none": None, "https://zdnet.co.kr/next": "다음 기사"}
    upload.assert_called_once()


def test_main_saved_json_unchanged_by_log_changes(main_env, mock_models):
    """저장 JSON 은 원본 title 전체, summary 전문, 실패 문구를 그대로 담고 date/url 역순으로 정렬되며, GCS 업로드가 호출된다."""
    set_articles, output_path, upload = main_env
    long_title = "아주 긴 제목 " * 10
    set_articles("zdnet_semiconductor", [_article(long_title, "https://zdnet.co.kr/long", published_date="2025-06-27")])
    set_articles("etnews_it", [_article("실패할 기사", "https://etnews.com/fail", published_date="2025-06-28")])
    summaries = {"long": _ok_response("* 줄1\n* 줄2\n"), "fail": RuntimeError("boom")}
    mock_models.generate_content.side_effect = [summaries["long"], summaries["fail"]]

    news_summarizer.main("20250628")

    assert json.loads(output_path.read_text(encoding="utf-8")) == [
        {"title": "실패할 기사", "date": "2025-06-28", "url": "https://etnews.com/fail", "summary": "요약 실패: boom"},
        {"title": long_title, "date": "2025-06-27", "url": "https://zdnet.co.kr/long", "summary": "* 줄1\n* 줄2"},
    ]
    assert "..." not in json.loads(output_path.read_text(encoding="utf-8"))[1]["title"]
    upload.assert_called_once_with(local_file_path=str(output_path), date_str="20250628")


# --- 지연 초기화 · fork/스레드 안전성 · 의존성 주입 · 설정 오류 전파 ---

def test_import_has_no_config_or_client_side_effects():
    """새 프로세스에서 config.json 열기와 genai.Client 생성을 막아도 news_summarizer import 가 성공한다."""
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

from src.services import news_summarizer
assert news_summarizer.client is None
assert not hasattr(news_summarizer, "API_KEY")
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
    (tmp_path / "config.json").write_text(json.dumps({"GEMINI_API_KEY": "  lazy-news-key \n"}), encoding="utf-8")
    monkeypatch.setattr(news_summarizer, "pjt_home_path", str(tmp_path))
    monkeypatch.setattr(news_summarizer, "client", None)

    created_keys = []

    def fake_client(api_key):
        created_keys.append(api_key)
        return object()

    monkeypatch.setattr(news_summarizer.genai, "Client", fake_client)

    first = news_summarizer.get_gemini_client()
    second = news_summarizer.get_gemini_client()
    assert first is second
    assert created_keys == ["lazy-news-key"]

    news_summarizer.reset_gemini_client()
    assert news_summarizer.client is None

    third = news_summarizer.get_gemini_client()
    assert third is not first
    assert created_keys == ["lazy-news-key", "lazy-news-key"]


def test_get_gemini_client_is_thread_safe(tmp_path, monkeypatch):
    """여러 스레드가 동시에 get_gemini_client() 를 처음 호출해도 genai.Client 생성은 1회뿐이고 같은 인스턴스를 받는다."""
    (tmp_path / "config.json").write_text(json.dumps({"GEMINI_API_KEY": "thread-safe-key"}), encoding="utf-8")
    monkeypatch.setattr(news_summarizer, "pjt_home_path", str(tmp_path))
    monkeypatch.setattr(news_summarizer, "client", None)

    created = []

    def slow_client(api_key):
        time.sleep(0.02)
        inst = object()
        created.append(inst)
        return inst

    monkeypatch.setattr(news_summarizer.genai, "Client", slow_client)

    num_threads = 6
    barrier = threading.Barrier(num_threads)
    results = []
    errors_caught = []

    def worker():
        try:
            barrier.wait(timeout=5)
            results.append(news_summarizer.get_gemini_client())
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
    monkeypatch.setattr(news_summarizer, "pjt_home_path", str(tmp_path))
    monkeypatch.setattr(news_summarizer, "client", None)

    created = []

    def fake_client(api_key):
        inst = object()
        created.append(inst)
        return inst

    monkeypatch.setattr(news_summarizer.genai, "Client", fake_client)

    pid = {"value": 1001}
    monkeypatch.setattr(news_summarizer.os, "getpid", lambda: pid["value"])

    parent_client = news_summarizer.get_gemini_client()
    assert news_summarizer.get_gemini_client() is parent_client
    assert len(created) == 1

    # fork 후 자식 프로세스(PID 변경)에서는 부모 클라이언트를 재사용하지 않고 새로 생성한다
    pid["value"] = 1002
    child_client = news_summarizer.get_gemini_client()
    assert child_client is not parent_client
    assert news_summarizer.get_gemini_client() is child_client
    assert len(created) == 2

    # 반대로 테스트가 module.client 에 직접 대역을 주입한 경우 PID 가 바뀌어도 대역을 그대로 반환한다
    injected = object()
    monkeypatch.setattr(news_summarizer, "client", injected)
    pid["value"] = 2001
    assert news_summarizer.get_gemini_client() is injected
    pid["value"] = 2002
    assert news_summarizer.get_gemini_client() is injected
    assert len(created) == 2


def test_reset_client_state_after_fork_child(tmp_path, monkeypatch):
    """fork 자식 훅 호출 시 관리 클라이언트는 초기화되고 새 unlocked Lock 으로 교체되며, 외부 주입 대역은 유지된다."""
    (tmp_path / "config.json").write_text(json.dumps({"GEMINI_API_KEY": "at-fork-key"}), encoding="utf-8")
    monkeypatch.setattr(news_summarizer, "pjt_home_path", str(tmp_path))
    monkeypatch.setattr(news_summarizer, "client", None)

    created = []
    monkeypatch.setattr(news_summarizer.genai, "Client", lambda api_key: created.append(object()) or created[-1])

    managed = news_summarizer.get_gemini_client()
    assert news_summarizer.client is managed
    assert news_summarizer._managed_client is managed
    assert news_summarizer._managed_client_pid is not None

    # before-fork 훅으로 락이 잡힌 상태에서 자식 훅이 실행되는 상황을 모의한다
    old_lock = news_summarizer._client_lock
    old_lock.acquire()
    try:
        news_summarizer._reset_client_state_after_fork_child()
    finally:
        old_lock.release()

    assert news_summarizer.client is None
    assert news_summarizer._managed_client is None
    assert news_summarizer._managed_client_pid is None
    assert news_summarizer._client_lock is not old_lock
    assert not news_summarizer._client_lock.locked()

    recreated = news_summarizer.get_gemini_client()
    assert recreated is not managed
    assert len(created) == 2

    # 외부에서 직접 주입한 client 대역은 자식 훅 호출 후에도 유지된다
    injected = object()
    monkeypatch.setattr(news_summarizer, "client", injected)
    prev_lock = news_summarizer._client_lock
    news_summarizer._reset_client_state_after_fork_child()

    assert news_summarizer.client is injected
    assert news_summarizer._managed_client is None
    assert news_summarizer._managed_client_pid is None
    assert news_summarizer._client_lock is not prev_lock
    assert not news_summarizer._client_lock.locked()
    assert news_summarizer.get_gemini_client() is injected


def test_client_dependency_injection_without_config_json(main_env, monkeypatch):
    """news_summarizer.client 가 None 이고 config.json 이 없어도 client= 주입으로 summarize_news/main 이 동작한다."""
    set_articles, output_path, upload = main_env
    monkeypatch.setattr(news_summarizer, "client", None)
    monkeypatch.setattr(
        news_summarizer,
        "load_api_key_from_config",
        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("config.json 을 읽으면 안 됩니다")),
    )

    fake_client = MagicMock()
    fake_client.models.generate_content.return_value = _ok_response("* 주입된 요약")

    assert news_summarizer.summarize_news(NEWS_ITEM, client=fake_client) == "* 주입된 요약"

    set_articles("zdnet_semiconductor", [_article("주입 기사", "https://zdnet.co.kr/di")])
    news_summarizer.main("20250628", client=fake_client)

    saved = json.loads(output_path.read_text(encoding="utf-8"))
    assert saved == [{
        "title": "주입 기사",
        "date": "2025-06-28",
        "url": "https://zdnet.co.kr/di",
        "summary": "* 주입된 요약",
    }]
    upload.assert_called_once_with(local_file_path=str(output_path), date_str="20250628")


@pytest.mark.parametrize("config_content", [None, json.dumps({"GEMINI_API_KEY": "   "})],
                         ids=["missing_config", "blank_key"])
def test_summarize_news_propagates_gemini_config_error(tmp_path, monkeypatch, config_content):
    """client 가 None 이고 config.json 이 없거나 키가 비면 '요약 실패' 로 삼키지 않고 GeminiConfigError 를 올린다."""
    if config_content is not None:
        (tmp_path / "config.json").write_text(config_content, encoding="utf-8")
    monkeypatch.setattr(news_summarizer, "pjt_home_path", str(tmp_path))
    monkeypatch.setattr(news_summarizer, "client", None)

    with pytest.raises(GeminiConfigError):
        news_summarizer.summarize_news(NEWS_ITEM)


def test_main_aborts_safely_on_config_error_without_saving_or_uploading(main_env, monkeypatch):
    """기사가 1건 이상 있고 config.json 이 없으면 main() 이 SystemExit(1) 로 종료하며 저장·업로드를 하지 않는다."""
    set_articles, output_path, upload = main_env
    monkeypatch.setattr(news_summarizer, "client", None)
    set_articles("zdnet_semiconductor", [_article("기사", "https://zdnet.co.kr/a")])

    with pytest.raises(SystemExit) as exc_info:
        news_summarizer.main("20250628")

    assert exc_info.value.code == 1
    assert not output_path.exists()
    upload.assert_not_called()


def test_main_succeeds_without_config_json_when_no_articles(main_env, monkeypatch, mocker):
    """모든 기사 파일이 비어 있으면 config.json 이 없어도 get_gemini_client() 를 부르지 않고 정상 종료한다."""
    set_articles, output_path, upload = main_env
    monkeypatch.setattr(news_summarizer, "client", None)
    spy_get_client = mocker.spy(news_summarizer, "get_gemini_client")

    news_summarizer.main("20250628")

    spy_get_client.assert_not_called()
    assert json.loads(output_path.read_text(encoding="utf-8")) == []
    upload.assert_called_once_with(local_file_path=str(output_path), date_str="20250628")


# --- 본문 판정(has_usable_content) · 재사용 판정(is_reusable_summary) · 재사용 맵(build_reuse_summaries) ---

# news_summarizer.CONTENT_FAILURE_TEXTS 를 쓰지 않고 따로 적어, 한쪽만 바뀌면 잡는다
CONTENT_FAILURE_TEXTS = [
    "타임아웃으로 기사 내용을 찾을 수 없습니다.",
    "요청 오류로 기사 내용을 찾을 수 없습니다.",
    "기사 내용을 찾을 수 없습니다.",
    "Content not found.",
    "Content not found. (request fail!!)",
]
BULLET_SUMMARY = "* 줄1\n* 줄2\n* 줄3"
REFUSAL_SUMMARY = "요약할 뉴스 기사의 내용이 입력되지 않았습니다. 기사 내용을 입력해주시면 요약해 드리겠습니다."
# 옛 코드가 본문 없이 요청해 저장한 실제 요약. 거절 안내인데 불렛으로 시작한다
BULLET_REFUSAL_SUMMARIES = [
    "- 뉴스 기사의 본문 내용이 제공되지 않아 구체적인 요약을 작성할 수 없습니다.\n- 기사 원문을 제공해 주시면 세무사 시험 부정행위와 관련된 핵심 내용을 불렛 목록으로 요약해 드리겠습니다.",
    "* 요청하신 뉴스 기사의 내용(Content not found)을 찾을 수 없어 요약을 진행할 수 없습니다.\n* 기사 원문을 다시 제공해 주시면 핵심 내용에 맞춰 요약해 드리겠습니다.",
    "- 영화국제관광고등학교는 취업 걱정이 없는 명품 학교로 주목받고 있습니다.\n- 제공된 기사 원문 내용이 누락되어 상세한 교육 프로그램과 취업 성과를 확인할 수 없습니다.\n- 추후 정확한 기사 내용이",
]


@pytest.mark.parametrize("content", [
    "본문",
    "  본문\n",
    "기사 내용을 찾을 수 없습니다. 라고 회사는 밝혔다",
    "네트워크 오류가 발생했다",
])
def test_has_usable_content_true(content):
    """본문이 있으면 True. 실패 문구가 본문의 일부이거나 콜론 없는 '네트워크 오류' 로 시작하는 기사는 정상이다."""
    assert news_summarizer.has_usable_content(content) is True


@pytest.mark.parametrize("content", [
    "", "   ", "\n", None, 123, [],
    *CONTENT_FAILURE_TEXTS,
    *[f" \n{text}\t " for text in CONTENT_FAILURE_TEXTS],
    "네트워크 오류: HTTPSConnectionPool(host='www.thelec.kr')",
    "파싱 오류: 'NoneType' object",
])
def test_has_usable_content_false(content):
    """빈 값, 문자열이 아닌 값, 크롤러의 수집 실패 문구(앞뒤 공백 포함)는 False."""
    assert news_summarizer.has_usable_content(content) is False


@pytest.mark.parametrize("summary", [
    "* a\n* b\n* c", "- a\n- b", "• a", "  * a", "*   a", "-\ta",
    # 거절 안내와 비슷한 표현이 있는 정상 기사 요약
    "* 해당 서비스는 국내에 제공되지 않습니다.",
    "* 삼성전자는 구체적인 일정은 제공되지 않았다고 밝혔습니다.",
    "* 기사에 따르면 가격 정보는 제공되지 않았습니다.",
    "* 부품이 누락되어 리콜을 실시합니다.",
    "* 고객이 요청해 주시면 지원한다는 방침입니다.",
    "* 회사는 세부 내용을 공개하지 않았습니다.",
    "* 금리를 올려주면 좋겠다고 밝혔습니다.",
    "* 신제품을 무대에 올려 주목받았습니다.",
    # 짝이 맞는 서로게이트 쌍으로 저장되는 이모지는 정상 글자다
    "* 출시 🎉 예정",
])
def test_is_reusable_summary_true(summary):
    """불렛 기호 + 공백 + 글자로 시작하는 요약은 재사용할 수 있다."""
    assert news_summarizer.is_reusable_summary(summary) is True


@pytest.mark.parametrize("summary", [
    "", "  ", None, 3,
    "요약 실패: 503 The model is overloaded.",
    REFUSAL_SUMMARY,
    "뉴스 내용이 입력되지 않아 가상의 요약을 작성합니다.\n\n* a\n* b\n* c",
    "**제목**\n* a",
    "*a",
    "1. a",
    *BULLET_REFUSAL_SUMMARIES,
    # 짝 없는 서로게이트는 UTF-8 로 저장할 수 없다
    "* 요약 \ud83d",
    # REFUSAL_SUMMARY_PATTERN 의 갈래마다 하나씩 (그 갈래에만 걸리는 문장)
    "* 기사 본문이 입력되지 않았습니다.",
    "* Content not found",
    "* 해당 뉴스는 요약할 수 없습니다.",
    "* 원문 내용이 누락되었습니다.",
    "* 기사 전문을 첨부해 주시면 정리해 드리겠습니다.",
])
def test_is_reusable_summary_false(summary):
    """
    빈 값, 실패 문구, 거절 문구, '가상의 요약', 불렛으로 시작하지 않는 요약은 재사용하지 않는다.
    불렛으로 시작해도 원문이 없다는 안내 문구가 있거나 UTF-8 로 저장할 수 없으면 재사용하지 않는다.
    """
    assert news_summarizer.is_reusable_summary(summary) is False


# REFUSAL_SUMMARY_PATTERN 의 괄호 안 선택지마다 하나씩. 각 문장은 그 선택지가 빠지면 어느 갈래에도 걸리지 않는다
@pytest.mark.parametrize("summary", [
    "* 뉴스 내용이 입력되지 않았습니다.",
    "* 뉴스 본문이 제공되지 않았습니다.",
    "* 뉴스 원문이 제공되지 않았습니다.",
    "* 해당 기사가 제공되지 않았습니다.",
    "* 요약을 진행할 수 없습니다.",
    "* 요약 작성할 수 없습니다.",
    "* 요약을 제공할 수 없습니다.",
    "* 요약 수행할 수 없습니다.",
    "* 요약이 수행할 수 없는 상태입니다.",
    "* 본문이 누락되었습니다.",
    "* 원문이 누락되었습니다.",
    "* 텍스트를 입력해 주시면 정리하겠습니다.",
    "* 전문을 제공해주시면 정리하겠습니다.",
    "* 전문을 공유해 주시면 정리하겠습니다.",
    "* 원문을 올려주시면 정리하겠습니다.",
    "* 원문을 올려 주시면 정리하겠습니다.",
], ids=["content_input", "body_provided", "original_provided", "article_provided",
        "summary_proceed", "summary_write", "summary_offer", "summary_perform", "summary_subject_particle",
        "body_missing", "original_missing", "please_input", "please_provide", "please_share",
        "please_upload", "please_upload_spaced"])
def test_is_reusable_summary_false_for_each_refusal_alternative(summary):
    """안내 문구 정규식의 선택지 하나가 빠지면 실패한다."""
    assert news_summarizer.is_reusable_summary(summary) is False


@pytest.mark.parametrize("summary", [
    "* 요약 \udc00",
    "* 첫 줄\n* 둘째 줄 \udfff 끝",
    "* \ud800 요약",
], ids=["lone_low_surrogate", "surrogate_on_second_line", "surrogate_after_bullet"])
def test_is_reusable_summary_false_for_any_lone_surrogate(summary):
    """상위·하위 서로게이트 어느 쪽이든, 요약 어느 위치에 있든 UTF-8 로 저장할 수 없어 재사용하지 않는다."""
    assert news_summarizer.is_reusable_summary(summary) is False


def test_build_reuse_summaries_prefers_earlier_list():
    """당일과 전일에 같은 URL 이 있으면 앞 목록(당일)의 요약을 쓰고, 한쪽에만 있는 URL 은 그대로 들어간다."""
    today = [{"url": "u1", "summary": "* 당일"}, {"url": "u2", "summary": "* 당일만"}]
    yesterday = [{"url": "u1", "summary": "* 전일"}, {"url": "u3", "summary": "* 전일만"}]

    assert news_summarizer.build_reuse_summaries(today, yesterday) == {
        "u1": "* 당일", "u2": "* 당일만", "u3": "* 전일만"}


def test_build_reuse_summaries_falls_back_when_today_failed():
    """당일 항목이 '요약 실패: …' 이면 전일의 정상 요약을 쓴다."""
    assert news_summarizer.build_reuse_summaries(
        [{"url": "u1", "summary": "요약 실패: x"}], [{"url": "u1", "summary": "* 전일"}]) == {"u1": "* 전일"}


def test_build_reuse_summaries_prefers_earlier_entry_in_same_list():
    """한 목록에 같은 URL 이 두 번 있으면 앞 항목을 쓴다."""
    assert news_summarizer.build_reuse_summaries(
        [{"url": "u1", "summary": "* 앞"}, {"url": "u1", "summary": "* 뒤"}]) == {"u1": "* 앞"}


@pytest.mark.parametrize("unusable", ["요약 실패: x", REFUSAL_SUMMARY, "", None])
def test_build_reuse_summaries_skips_unusable_duplicate_in_same_list(unusable):
    """옛 코드가 만든 전일 파일처럼 한 목록에 같은 URL 이 두 번 있고 앞 항목을 쓸 수 없으면 뒤의 정상 요약을 쓴다."""
    assert news_summarizer.build_reuse_summaries(
        [{"url": "u1", "summary": unusable}, {"url": "u1", "summary": "* 뒤"}]) == {"u1": "* 뒤"}


def test_build_reuse_summaries_ignores_invalid_entries():
    """url 이 없거나 비었거나 문자열이 아닌 항목, dict 가 아닌 원소는 예외 없이 무시한다."""
    entries = [
        {"summary": "* a"}, {"url": None, "summary": "* a"}, {"url": "", "summary": "* a"},
        {"url": 123, "summary": "* a"}, "문자열", None, [1],
        {"url": "u1", "summary": "* 정상"},
    ]

    assert news_summarizer.build_reuse_summaries(entries) == {"u1": "* 정상"}


def test_build_reuse_summaries_keeps_original_text():
    """맵의 값은 원본 요약 그대로다(앞뒤 공백·줄바꿈을 지우지 않는다)."""
    summary = "\n  * a\n* b  \n\n"

    assert news_summarizer.build_reuse_summaries([{"url": "u1", "summary": summary}]) == {"u1": summary}


def test_build_reuse_summaries_without_arguments():
    assert news_summarizer.build_reuse_summaries() == {}


# --- summarize_articles(): URL 중복 제거, 요약 재사용, 본문 없는 기사 건너뛰기, 집계 ---

ARTICLE_URL = "https://zdnet.co.kr/a"


def _result(title, url, summary=BULLET_SUMMARY, date="2025-06-28"):
    return {"title": title, "date": date, "url": url, "summary": summary}


def _assert_counts(counts, **expected):
    """집계가 정확히 expected 와 같은지 확인한다. 적지 않은 키는 0 이어야 한다."""
    keys = ("read", "duplicates", "reused", "no_content", "summarized", "failed")
    assert {key: counts[key] for key in keys} == {key: expected.get(key, 0) for key in keys}
    assert set(counts) <= set(keys)


@pytest.mark.parametrize("content", ["본문", ""], ids=["with_content", "empty_content"])
def test_summarize_articles_reuses_summary(mock_models, caplog, content):
    """재사용 맵에 있는 URL 은 본문이 비었어도 Gemini 를 부르지 않고 그 요약을 쓴다. title·date 는 이번 기사 값이다."""
    reused_summary = "  * 전일 줄1\n* 전일 줄2\n"
    caplog.set_level(logging.INFO, logger=news_summarizer.logger.name)

    results, counts = news_summarizer.summarize_articles(
        [_article("이번 제목", ARTICLE_URL, content=content, published_date="2025-06-29")],
        {ARTICLE_URL: reused_summary})

    mock_models.generate_content.assert_not_called()
    assert results == [_result("이번 제목", ARTICLE_URL, reused_summary, date="2025-06-29")]
    _assert_counts(counts, read=1, reused=1)
    assert _logged(caplog) == [(logging.INFO, f"이번 제목 ({ARTICLE_URL}) 기존 요약을 재사용합니다.")]


@pytest.mark.parametrize("content", ["", *CONTENT_FAILURE_TEXTS, "네트워크 오류: x"])
def test_summarize_articles_skips_article_without_content(mock_models, caplog, content):
    """본문이 없고 재사용할 요약도 없는 기사는 Gemini 에 보내지 않고 결과에서 뺀다. WARNING 로그를 남긴다."""
    caplog.set_level(logging.INFO, logger=news_summarizer.logger.name)

    results, counts = news_summarizer.summarize_articles([_article("기사", ARTICLE_URL, content=content)], {})

    mock_models.generate_content.assert_not_called()
    assert results == []
    _assert_counts(counts, read=1, no_content=1)
    assert _logged(caplog) == [(logging.WARNING, f"기사 ({ARTICLE_URL}) 본문이 없어 요약을 건너뜁니다.")]


def test_summarize_articles_removes_duplicate_url(mock_models, caplog):
    """같은 URL 이 두 번 나오면 첫 항목만 요약해 남긴다. 중복 로그는 DEBUG 로만 남는다."""
    mock_models.generate_content.return_value = _ok_response(BULLET_SUMMARY)
    caplog.set_level(logging.DEBUG, logger=news_summarizer.logger.name)

    results, counts = news_summarizer.summarize_articles(
        [_article("첫 제목", ARTICLE_URL), _article("둘째 제목", ARTICLE_URL)], {})

    assert mock_models.generate_content.call_count == 1
    assert results == [_result("첫 제목", ARTICLE_URL)]
    _assert_counts(counts, read=2, summarized=1, duplicates=1)
    second_logs = [level for level, message in _logged(caplog) if "둘째 제목" in message]
    assert second_logs and set(second_logs) == {logging.DEBUG}


def test_summarize_articles_uses_later_item_when_first_has_no_content(mock_models):
    """본문이 없어 건너뛴 URL 은 '넣은 URL' 이 아니므로, 뒤에 본문과 함께 다시 나오면 그 항목으로 요약한다."""
    mock_models.generate_content.return_value = _ok_response(BULLET_SUMMARY)

    results, counts = news_summarizer.summarize_articles(
        [_article("첫 제목", ARTICLE_URL, content=""), _article("둘째 제목", ARTICLE_URL)], {})

    assert mock_models.generate_content.call_count == 1
    assert results == [_result("둘째 제목", ARTICLE_URL)]
    _assert_counts(counts, read=2, no_content=1, summarized=1)


def test_summarize_articles_counts_empty_repeat_as_duplicate(mock_models):
    """이미 결과에 넣은 URL 은 본문이 비었어도 본문 없음이 아니라 중복으로 센다."""
    mock_models.generate_content.return_value = _ok_response(BULLET_SUMMARY)

    results, counts = news_summarizer.summarize_articles(
        [_article("첫 제목", ARTICLE_URL), _article("둘째 제목", ARTICLE_URL),
         _article("셋째 제목", ARTICLE_URL, content="")], {})

    assert mock_models.generate_content.call_count == 1
    assert results == [_result("첫 제목", ARTICLE_URL)]
    _assert_counts(counts, read=3, summarized=1, duplicates=2)


def test_summarize_articles_keeps_failure_and_does_not_retry_same_url(mock_models):
    """요약에 실패하면 '요약 실패: …' 를 결과에 넣고, 같은 URL 이 뒤에 또 나와도 같은 실행에서 다시 부르지 않는다."""
    mock_models.generate_content.side_effect = RuntimeError("boom")

    results, counts = news_summarizer.summarize_articles(
        [_article("첫 제목", ARTICLE_URL), _article("둘째 제목", ARTICLE_URL)], {})

    assert mock_models.generate_content.call_count == 1
    assert results == [_result("첫 제목", ARTICLE_URL, "요약 실패: boom")]
    _assert_counts(counts, read=2, failed=1, duplicates=1)


def test_summarize_articles_processes_every_item_without_url(mock_models):
    """url 키가 없는 항목은 중복·재사용 판단에서 빠지고 항목마다 요약된다. 결과의 url 은 'N/A' 다."""
    mock_models.generate_content.return_value = _ok_response(BULLET_SUMMARY)
    items = [_article("첫 제목", None), _article("둘째 제목", None)]
    for item in items:
        del item["url"]

    # 재사용 맵에 'N/A' 가 있어도 url 이 없는 항목에 쓰면 안 된다
    results, counts = news_summarizer.summarize_articles(items, {"N/A": "* 다른 기사 요약"})

    assert mock_models.generate_content.call_count == 2
    assert results == [_result("첫 제목", "N/A"), _result("둘째 제목", "N/A")]
    _assert_counts(counts, read=2, summarized=2)


def test_summarize_articles_mixed_counts_add_up(mock_models):
    """여러 경우를 섞어도 read 는 나머지 집계의 합이고, 결과 건수는 reused + summarized + failed 다."""
    mock_models.generate_content.side_effect = [_ok_response(BULLET_SUMMARY), RuntimeError("boom"),
                                                _ok_response("* 뒤늦은 본문")]
    items = [
        _article("새 기사", "u-new"),
        _article("재사용", "u-reuse", content=""),
        _article("재사용 중복", "u-reuse"),
        _article("본문 없음", "u-empty", content=""),
        _article("실패", "u-fail"),
        _article("새 기사 중복", "u-new"),
        _article("실패 중복", "u-fail"),
        _article("늦은 본문 1", "u-late", content="Content not found."),
        _article("늦은 본문 2", "u-late"),
    ]

    results, counts = news_summarizer.summarize_articles(items, {"u-reuse": "* 전일", "u-unused": "* 안 씀"})

    assert results == [
        _result("새 기사", "u-new"),
        _result("재사용", "u-reuse", "* 전일"),
        _result("실패", "u-fail", "요약 실패: boom"),
        _result("늦은 본문 2", "u-late", "* 뒤늦은 본문"),
    ]
    _assert_counts(counts, read=9, duplicates=3, reused=1, no_content=2, summarized=2, failed=1)
    assert counts["read"] == (counts["duplicates"] + counts["reused"] + counts["no_content"]
                              + counts["summarized"] + counts["failed"])
    assert len(results) == counts["reused"] + counts["summarized"] + counts["failed"]
    assert mock_models.generate_content.call_count == counts["summarized"] + counts["failed"]


@pytest.mark.parametrize("injected", [None, object()], ids=["client_none", "client_injected"])
def test_summarize_articles_calls_summarize_news(mocker, injected):
    """summarize_news 를 지금과 같은 형태로 부른다: client 가 None 이면 넘기지 않고, 있으면 client= 로 넘긴다."""
    summarize = mocker.patch.object(news_summarizer, "summarize_news", return_value=BULLET_SUMMARY)
    item = _article("기사", ARTICLE_URL)

    results, _ = news_summarizer.summarize_articles([item], client=injected)

    if injected is None:
        summarize.assert_called_once_with(item, num_sentences=3)
    else:
        summarize.assert_called_once_with(item, num_sentences=3, client=injected)
    assert results == [_result("기사", ARTICLE_URL)]


# --- main(): 요약 대상 10개 섹션, 섹션 간 중복 제거, 집계 로그 ---

def test_news_source_list_is_ten_sections_in_collection_order():
    assert news_summarizer.NEWS_SOURCE_LIST == NEWS_SOURCES


def test_main_summarizes_automotive_and_battery_sections(main_env, mock_models):
    """자동차·배터리·방산에너지 4개 섹션 파일에만 있는 기사도 요약되어 결과 파일에 들어간다."""
    set_articles, output_path, upload = main_env
    new_sources = ["zdnet_automotive", "zdnet_battery", "thelec_defense_energy", "thelec_battery"]
    for source in new_sources:
        set_articles(source, [_article(f"{source} 기사", f"https://example.com/{source}")])
    mock_models.generate_content.return_value = _ok_response(BULLET_SUMMARY)

    news_summarizer.main("20250628")

    assert mock_models.generate_content.call_count == 4
    assert json.loads(output_path.read_text(encoding="utf-8")) == [
        _result(f"{source} 기사", f"https://example.com/{source}") for source in sorted(new_sources, reverse=True)]
    upload.assert_called_once_with(local_file_path=str(output_path), date_str="20250628")


@pytest.mark.parametrize("leftover", [False, True], ids=["no_file", "leftover_file"])
def test_main_does_not_read_removed_thelec_automotive_file(main_env, mock_models, leftover):
    """디일렉 자동차는 수집하지 않는 섹션이라 파일이 없어도 끝까지 돌고, 예전 파일이 남아 있어도 읽지 않는다."""
    set_articles, output_path, upload = main_env
    set_articles("thelec_defense_energy", [_article("기사", ARTICLE_URL)])
    if leftover:
        set_articles("thelec_automotive", [_article("예전 기사", "https://example.com/old")])
    mock_models.generate_content.return_value = _ok_response(BULLET_SUMMARY)

    news_summarizer.main("20250628")

    assert json.loads(output_path.read_text(encoding="utf-8")) == [_result("기사", ARTICLE_URL)]
    upload.assert_called_once_with(local_file_path=str(output_path), date_str="20250628")


@pytest.mark.parametrize("missing", ["zdnet_semiconductor", "thelec_battery", "thelec_defense_energy"])
def test_main_exits_when_article_file_is_missing(main_env, mock_models, missing):
    """기사 파일이 하나라도 없으면 SystemExit(1) 로 끝나고 저장·업로드를 하지 않는다."""
    set_articles, output_path, upload = main_env
    set_articles("zdnet_computing", [_article("기사", ARTICLE_URL)])
    mock_models.generate_content.return_value = _ok_response(BULLET_SUMMARY)
    (output_path.parent / f"{missing}_articles.json").unlink()

    with pytest.raises(SystemExit) as exc_info:
        news_summarizer.main("20250628")

    assert exc_info.value.code == 1
    assert not output_path.exists()
    upload.assert_not_called()


def test_main_removes_duplicate_url_across_sections(main_env, mock_models):
    """두 섹션 파일에 같은 URL 이 있으면 한 번만 요약하고, 먼저 읽은 섹션의 항목 하나만 저장한다."""
    set_articles, output_path, upload = main_env
    set_articles("etnews_electronics", [_article("전자 섹션 제목", "https://etnews.com/same")])
    set_articles("etnews_it", [_article("IT 섹션 제목", "https://etnews.com/same")])
    mock_models.generate_content.return_value = _ok_response(BULLET_SUMMARY)

    news_summarizer.main("20250628")

    assert mock_models.generate_content.call_count == 1
    assert json.loads(output_path.read_text(encoding="utf-8")) == [
        _result("전자 섹션 제목", "https://etnews.com/same")]


def test_main_logs_section_counts_and_totals(main_env, mock_models, caplog):
    """섹션마다 기사 수를, 업로드가 끝난 뒤 집계 한 줄을 INFO 로 남긴다."""
    set_articles, output_path, upload = main_env
    set_articles("zdnet_semiconductor", [_article("새 기사 1", "u-1"), _article("새 기사 1 중복", "u-1"),
                                         _article("새 기사 2", "u-2")])
    set_articles("thelec_battery", [_article("본문 없음", "u-3", content="")])
    set_articles("etnews_it", [_article("실패 기사", "u-4"), _article("새 기사 2 중복", "u-2"),
                               _article("실패 기사 중복", "u-4")])
    mock_models.generate_content.side_effect = [_ok_response(BULLET_SUMMARY), _ok_response(BULLET_SUMMARY),
                                                RuntimeError("boom")]
    caplog.set_level(logging.INFO, logger=news_summarizer.logger.name)

    def totals():
        return [entry for entry in _logged(caplog) if entry[1].startswith("뉴스 요약 집계")]

    totals_at_upload = []
    upload.side_effect = lambda **kwargs: totals_at_upload.append(totals())

    news_summarizer.main("20250628")

    assert totals_at_upload == [[]]
    assert totals() == [(logging.INFO,
                         "뉴스 요약 집계 - 읽은 기사: 7건, 중복 URL 제외: 3건, 기존 요약 재사용: 0건, 새로 요약: 2건, "
                         "요약 실패: 1건, 본문 없어 건너뜀: 1건, Gemini 호출: 3회")]
    assert mock_models.generate_content.call_count == 3
    sizes = {"zdnet_semiconductor": 3, "thelec_battery": 1, "etnews_it": 3}
    assert [entry for entry in _logged(caplog) if entry[1].startswith("뉴스사이트:")] == [
        (logging.INFO, f"뉴스사이트: {source} ({sizes.get(source, 0)}건)") for source in NEWS_SOURCES]


# --- 재사용 원본 읽기: load_summarized_news() · load_reuse_summaries() ---

def _entry(url, summary, title="지난 제목", date="2026-12-22"):
    """GCS summarized_news.json 의 항목"""
    return {"title": title, "date": date, "url": url, "summary": summary}


def _warnings(caplog):
    return [message for _, message in _logged(caplog, logging.WARNING)]


# 재사용 원본을 읽지 못하는 경우 (FakeReuseSource.sources 에 넣을 값). 파일 없음(1)은 정상 상황이라 넣지 않는다
UNREADABLE_SOURCES = [
    pytest.param(2, id="access_error"),
    pytest.param(3, id="unknown_return_value"),
    pytest.param(RuntimeError("download fail"), id="download_exception"),
    pytest.param(0, id="success_without_file"),
    pytest.param(b'[{"url": "u-1", "summary": "* a"}', id="broken_json"),
    pytest.param(b"", id="empty_file"),
    pytest.param('[{"url": "u-1", "summary": "* 요약"}]'.encode("cp949"), id="not_utf8"),
    pytest.param({"url": "u-1", "summary": "* a"}, id="top_level_dict"),
    pytest.param(b"null", id="top_level_null"),
]


def test_load_reuse_summaries_downloads_today_then_yesterday_to_temp_dir(reuse_source, caplog):
    """당일 → 전일 순서로 내려받고, 받는 곳은 결과 파일 폴더(data/)가 아닌 임시 폴더다. 임시 폴더는 남지 않는다."""
    reuse_source.sources["20261224"] = [_entry("u-1", "* 당일"), _entry("u-2", "요약 실패: x")]
    reuse_source.sources["20261223"] = [_entry("u-1", "* 전일"), _entry("u-2", " * 전일만\n"), _entry("u-3", REFUSAL_SUMMARY)]
    caplog.set_level(logging.INFO, logger=news_summarizer.logger.name)

    assert news_summarizer.load_reuse_summaries("20261224") == {"u-1": "* 당일", "u-2": " * 전일만\n"}

    assert [(call["file_name"], call["date_str"]) for call in reuse_source.calls] == [
        ("summarized_news.json", "20261224"), ("summarized_news.json", "20261223")]
    # 파일이 없는 것이 정상이므로(당일 첫 실행) 내려받기 쪽에서 ERROR 를 남기지 않게 부른다
    assert all(call["missing_ok"] is True for call in reuse_source.calls)
    data_dir = os.path.join(news_summarizer.pjt_home_path, "data")
    for call in reuse_source.calls:
        assert os.path.realpath(call["local_file_path"]) != os.path.realpath(data_dir)
        assert not os.path.exists(call["local_file_path"])
    assert _logged(caplog) == [
        (logging.INFO, "재사용 원본 - 당일(20261224): 2건, 전일(20261223): 3건, 재사용할 수 있는 요약: 2건")]


@pytest.mark.parametrize("base_ymd, prev_ymd", [("20270101", "20261231"), ("20260301", "20260228")])
def test_load_reuse_summaries_previous_day_across_month_and_year(reuse_source, base_ymd, prev_ymd):
    news_summarizer.load_reuse_summaries(base_ymd)

    assert [call["date_str"] for call in reuse_source.calls] == [base_ymd, prev_ymd]


def test_load_reuse_summaries_empty_when_no_files(reuse_source, caplog):
    """두 일자 모두 파일이 없으면 빈 dict 다. 당일 파일은 하루 첫 실행에 늘 없으므로 WARNING 을 남기지 않는다."""
    caplog.set_level(logging.INFO, logger=news_summarizer.logger.name)

    assert news_summarizer.load_reuse_summaries("20261224") == {}

    assert len(reuse_source.calls) == 2
    assert _warnings(caplog) == []
    logs = [message for _, message in _logged(caplog)]
    assert sum("20261224/summarized_news.json 이 없습니다." in message for message in logs) == 1
    assert sum("20261223/summarized_news.json 이 없습니다." in message for message in logs) == 1


@pytest.mark.parametrize("unreadable", UNREADABLE_SOURCES)
def test_load_reuse_summaries_uses_yesterday_when_today_is_unreadable(reuse_source, caplog, unreadable):
    """당일 원본을 읽지 못하면 예외 없이 WARNING 하나를 남기고, 전일 원본의 요약을 쓴다."""
    reuse_source.sources["20261224"] = unreadable
    reuse_source.sources["20261223"] = [_entry("u-1", "* 전일")]
    caplog.set_level(logging.INFO, logger=news_summarizer.logger.name)

    assert news_summarizer.load_reuse_summaries("20261224") == {"u-1": "* 전일"}

    assert len(_warnings(caplog)) == 1
    assert "20261224/summarized_news.json" in _warnings(caplog)[0]
    assert not any(os.path.exists(call["local_file_path"]) for call in reuse_source.calls)


@pytest.mark.parametrize("unreadable", UNREADABLE_SOURCES)
def test_load_reuse_summaries_uses_today_when_yesterday_is_unreadable(reuse_source, caplog, unreadable):
    """전일 원본을 읽지 못해도 당일 원본의 요약은 그대로 쓴다."""
    reuse_source.sources["20261224"] = [_entry("u-1", "* 당일")]
    reuse_source.sources["20261223"] = unreadable
    caplog.set_level(logging.INFO, logger=news_summarizer.logger.name)

    assert news_summarizer.load_reuse_summaries("20261224") == {"u-1": "* 당일"}

    assert len(_warnings(caplog)) == 1
    assert "20261223/summarized_news.json" in _warnings(caplog)[0]


def test_load_reuse_summaries_ignores_invalid_elements(reuse_source, caplog):
    """목록에 dict 가 아닌 원소나 재사용할 수 없는 summary 가 섞여 있으면 그 원소만 빠진다."""
    reuse_source.sources["20261223"] = [
        "문자열", None, 3, ["u-0", "* a"], _entry("u-1", "* 정상 1"), _entry("u-2", None), _entry("u-3", ["* a"]),
        {"url": "u-4"}, _entry(None, "* a"), _entry("u-5", "* 정상 2")]
    caplog.set_level(logging.INFO, logger=news_summarizer.logger.name)

    assert news_summarizer.load_reuse_summaries("20261224") == {"u-1": "* 정상 1", "u-5": "* 정상 2"}
    assert _warnings(caplog) == []


# --- main(): 당일·전일 요약 재사용 ---

BASE_YMD = "20261223"
PREV_YMD = "20261222"
REAL_DOWNLOAD_GCS_TO_LOCAL = news_summarizer.gcs_download_json.download_gcs_to_local  # 대역으로 바꾸기 전의 함수


def _saved(output_path):
    return json.loads(output_path.read_text(encoding="utf-8"))


def _set_mixed_run(set_articles, reuse_source, mock_models):
    """재사용·새 요약·요약 실패·본문 없음·중복이 섞인 실행을 준비하고, 저장되어야 할 결과를 돌려준다."""
    set_articles("zdnet_semiconductor", [_article("새 기사", "u-new", published_date="2026-12-23"),
                                         _article("새 기사 중복", "u-new", published_date="2026-12-23")])
    set_articles("thelec_battery", [_article("재사용 본문 없음", "u-reuse-1", content="", published_date="2026-12-22"),
                                    _article("본문 없음", "u-empty", content="", published_date="2026-12-23")])
    set_articles("etnews_it", [_article("재사용", "u-reuse-2", published_date="2026-12-23"),
                               _article("재사용 중복", "u-reuse-2", published_date="2026-12-23"),
                               _article("실패", "u-fail", published_date="2026-12-21")])
    reuse_source.sources[PREV_YMD] = [_entry("u-reuse-1", "* 전일 1\n"), _entry("u-reuse-2", "- 전일 2"),
                                      _entry("u-gone", "* 이번에 수집되지 않은 기사")]
    mock_models.generate_content.side_effect = [_ok_response(BULLET_SUMMARY), RuntimeError("boom")]
    return [
        _result("재사용", "u-reuse-2", "- 전일 2", date="2026-12-23"),
        _result("새 기사", "u-new", date="2026-12-23"),
        _result("재사용 본문 없음", "u-reuse-1", "* 전일 1\n", date="2026-12-22"),
        _result("실패", "u-fail", "요약 실패: boom", date="2026-12-21"),
    ]


def test_main_summarizes_all_when_no_reuse_source(main_env, reuse_source, mock_models, caplog):
    """재사용 원본이 두 일자 모두 없으면 전부 새로 요약하고 정상 종료한다."""
    set_articles, output_path, upload = main_env
    set_articles("zdnet_semiconductor", [_article("기사 1", "u-1"), _article("기사 2", "u-2")])
    mock_models.generate_content.return_value = _ok_response(BULLET_SUMMARY)
    caplog.set_level(logging.INFO, logger=news_summarizer.logger.name)

    news_summarizer.main(BASE_YMD)

    assert [call["date_str"] for call in reuse_source.calls] == [BASE_YMD, PREV_YMD]
    assert mock_models.generate_content.call_count == 2
    assert _saved(output_path) == [_result("기사 2", "u-2"), _result("기사 1", "u-1")]
    assert _warnings(caplog) == []
    upload.assert_called_once_with(local_file_path=str(output_path), date_str=BASE_YMD)


@pytest.mark.parametrize("unreadable", UNREADABLE_SOURCES)
def test_main_finishes_when_reuse_sources_are_unreadable(main_env, reuse_source, mock_models, unreadable):
    """두 일자의 재사용 원본을 모두 읽지 못해도 배치는 멈추지 않고, 전부 새로 요약해 저장·업로드한다."""
    set_articles, output_path, upload = main_env
    set_articles("zdnet_semiconductor", [_article("기사 1", "u-1")])
    reuse_source.sources = {BASE_YMD: unreadable, PREV_YMD: unreadable}
    mock_models.generate_content.return_value = _ok_response(BULLET_SUMMARY)

    news_summarizer.main(BASE_YMD)  # SystemExit 이 나면 테스트 실패

    assert mock_models.generate_content.call_count == 1
    assert _saved(output_path) == [_result("기사 1", "u-1")]
    upload.assert_called_once_with(local_file_path=str(output_path), date_str=BASE_YMD)


def test_main_reuses_yesterday_summary(main_env, reuse_source, mock_models):
    """전일 파일에 같은 URL 의 정상 요약이 있으면 Gemini 를 부르지 않고, 요약을 글자 그대로 저장한다."""
    set_articles, output_path, upload = main_env
    summary = " * 전일 줄1\n* 전일 “줄2” \n"
    set_articles("zdnet_semiconductor", [_article("이번 제목", "u-1", published_date="2026-12-23")])
    reuse_source.sources[PREV_YMD] = [_entry("u-1", summary)]

    news_summarizer.main(BASE_YMD)

    mock_models.generate_content.assert_not_called()
    assert _saved(output_path) == [_result("이번 제목", "u-1", summary, date="2026-12-23")]


@pytest.mark.parametrize("old_summary", ["요약 실패: x", REFUSAL_SUMMARY, *BULLET_REFUSAL_SUMMARIES],
                         ids=["failure", "refusal", "bullet_not_provided", "bullet_content_not_found", "bullet_missing"])
def test_main_summarizes_again_when_yesterday_summary_is_not_reusable(main_env, reuse_source, mock_models, old_summary):
    """전일 요약이 실패 문구나 거절 문구(불렛으로 시작하는 것 포함)이면 다시 요약한다."""
    set_articles, output_path, upload = main_env
    set_articles("thelec_semiconductor", [_article("기사", "u-1")])
    reuse_source.sources[PREV_YMD] = [_entry("u-1", old_summary)]
    mock_models.generate_content.return_value = _ok_response(BULLET_SUMMARY)

    news_summarizer.main(BASE_YMD)

    assert mock_models.generate_content.call_count == 1
    assert _saved(output_path) == [_result("기사", "u-1")]


def test_main_summarizes_again_when_yesterday_summary_has_lone_surrogate(main_env, reuse_source, mock_models):
    """
    전일 요약에 짝 없는 서로게이트 이스케이프가 있으면 json.load 는 읽지만 UTF-8 로 저장할 수 없다.
    재사용하지 않고 다시 요약해, 배치가 멈추지 않고 저장·업로드한다.
    """
    set_articles, output_path, upload = main_env
    set_articles("thelec_semiconductor", [_article("기사", "u-1")])
    reuse_source.sources[PREV_YMD] = b'[{"url": "u-1", "summary": "* \\ud83d \\uc694\\uc57d"}]'
    mock_models.generate_content.return_value = _ok_response(BULLET_SUMMARY)

    news_summarizer.main(BASE_YMD)  # SystemExit 이 나면 테스트 실패

    assert mock_models.generate_content.call_count == 1
    assert _saved(output_path) == [_result("기사", "u-1")]
    upload.assert_called_once_with(local_file_path=str(output_path), date_str=BASE_YMD)


def test_main_rerun_on_same_day_keeps_result(main_env, reuse_source, mock_models):
    """같은 날 다시 실행하면 첫 실행의 결과를 당일 원본으로 읽어, Gemini 를 부르지 않고 같은 파일을 만든다."""
    set_articles, output_path, upload = main_env
    set_articles("zdnet_semiconductor", [_article("기사 1", "u-1"), _article("기사 1 중복", "u-1"),
                                         _article("기사 2", "u-2", published_date="2025-06-27")])
    set_articles("thelec_semiconductor", [_article("본문 없음", "u-3", content="")])
    mock_models.generate_content.side_effect = [_ok_response("* 요약 1"), _ok_response("* 요약 2")]
    news_summarizer.main(BASE_YMD)
    first_result = output_path.read_bytes()
    assert mock_models.generate_content.call_count == 2

    reuse_source.sources = {BASE_YMD: first_result, PREV_YMD: [_entry("u-1", "* 전일의 다른 요약")]}
    output_path.unlink()
    mock_models.generate_content.reset_mock(side_effect=True)
    news_summarizer.main(BASE_YMD)

    mock_models.generate_content.assert_not_called()
    assert output_path.read_bytes() == first_result


def test_main_rerun_on_same_day_retries_only_failed_article(main_env, reuse_source, mock_models):
    """첫 실행에서 요약에 실패한 기사는 같은 날 다시 실행하면 그 기사만 다시 요약하고, 나머지 요약은 그대로 둔다."""
    set_articles, output_path, upload = main_env
    set_articles("zdnet_semiconductor", [_article("기사 1", "u-1"), _article("기사 2", "u-2")])
    mock_models.generate_content.side_effect = [RuntimeError("boom"), _ok_response("* 요약 2")]
    news_summarizer.main(BASE_YMD)
    first_result = output_path.read_bytes()
    assert _saved(output_path) == [_result("기사 2", "u-2", "* 요약 2"), _result("기사 1", "u-1", "요약 실패: boom")]

    reuse_source.sources = {BASE_YMD: first_result}
    mock_models.generate_content.reset_mock(side_effect=True)
    mock_models.generate_content.return_value = _ok_response("* 다시 요약 1")
    news_summarizer.main(BASE_YMD)

    assert mock_models.generate_content.call_count == 1
    assert _saved(output_path) == [_result("기사 2", "u-2", "* 요약 2"), _result("기사 1", "u-1", "* 다시 요약 1")]


def test_main_finishes_when_temp_dir_cannot_be_created(main_env, reuse_source, mock_models, mocker, caplog):
    """임시 폴더를 만들지 못해도(디스크 부족 등) 배치는 재사용 없이 끝까지 간다."""
    set_articles, output_path, upload = main_env
    set_articles("zdnet_semiconductor", [_article("기사 1", "u-1")])
    mocker.patch.object(news_summarizer.tempfile, "TemporaryDirectory",
                        side_effect=OSError(28, "No space left on device"))
    mock_models.generate_content.return_value = _ok_response(BULLET_SUMMARY)

    news_summarizer.main(BASE_YMD)

    assert reuse_source.calls == []
    assert len(_warnings(caplog)) == 2
    assert _saved(output_path) == [_result("기사 1", "u-1")]
    upload.assert_called_once_with(local_file_path=str(output_path), date_str=BASE_YMD)


# 위 테스트들은 download_gcs_to_local 을 통째로 대역으로 바꾼다. 아래는 진짜 download_gcs_to_local 을 쓰고 그 아래의
# storage.Client 만 대역으로 바꿔, 두 모듈이 실제로 맞물리는지(인자 이름, 버킷·경로, try 밖에서 나는 예외)를 본다.

@pytest.fixture
def gcs_client(main_env, mocker):
    """진짜 download_gcs_to_local 을 되돌리고 storage.Client 생성자를 대역으로 바꾼다. 반환값은 생성자 대역"""
    mocker.patch.object(news_summarizer.gcs_download_json, "download_gcs_to_local", REAL_DOWNLOAD_GCS_TO_LOCAL)
    return mocker.patch.object(news_summarizer.gcs_download_json.storage, "Client")


def test_main_reuses_summary_through_real_download_function(main_env, gcs_client, mock_models):
    """당일 파일은 없고 전일 파일만 있을 때, 운영 버킷의 news_data/{일자}/summarized_news.json 을 읽어 재사용한다."""
    set_articles, output_path, upload = main_env
    set_articles("zdnet_semiconductor", [_article("기사 1", "u-1")])
    stored = {f"news_data/{PREV_YMD}/summarized_news.json": [_entry("u-1", "* 전일")]}
    requested = []

    def blob(path):
        requested.append(path)
        fake = MagicMock()
        fake.exists.return_value = path in stored
        fake.download_to_filename.side_effect = lambda file_path: Path(file_path).write_text(
            json.dumps(stored[path], ensure_ascii=False), encoding="utf-8")
        return fake

    gcs_client.return_value.bucket.return_value.blob.side_effect = blob

    news_summarizer.main(BASE_YMD)

    mock_models.generate_content.assert_not_called()
    assert _saved(output_path) == [_result("기사 1", "u-1", "* 전일")]
    assert requested == [f"news_data/{ymd}/summarized_news.json" for ymd in (BASE_YMD, PREV_YMD)]
    assert {call.args for call in gcs_client.return_value.bucket.call_args_list} == {("gcs-private-pjt-data",)}


@pytest.mark.parametrize("stage", ["client", "bucket", "exists", "partial_download"])
def test_main_finishes_when_gcs_fails_inside_real_download_function(main_env, gcs_client, mock_models, stage):
    """
    GCS 의 어느 단계에서 실패해도(인증 없음, 버킷, 조회, 일부만 받다 끊김) 배치는 재사용 없이 저장·업로드까지 간다.
    인증·API 예외는 OSError·RuntimeError 의 하위 클래스가 아니므로 실제 라이브러리의 예외 종류로 확인한다.
    """
    set_articles, output_path, upload = main_env
    set_articles("zdnet_semiconductor", [_article("기사 1", "u-1")])
    mock_models.generate_content.return_value = _ok_response(BULLET_SUMMARY)
    fake_blob = gcs_client.return_value.bucket.return_value.blob.return_value

    def partial_download(file_path):
        Path(file_path).write_text(json.dumps([_entry("u-1", "* 받다 만 파일")]), encoding="utf-8")
        raise requests.exceptions.ChunkedEncodingError("connection broken")

    if stage == "client":
        gcs_client.side_effect = auth_exceptions.DefaultCredentialsError("no credentials")
    elif stage == "bucket":
        gcs_client.return_value.bucket.side_effect = ValueError("bad bucket")
    elif stage == "exists":
        fake_blob.exists.side_effect = api_exceptions.Forbidden("no permission")
    else:
        fake_blob.download_to_filename.side_effect = partial_download

    news_summarizer.main(BASE_YMD)

    assert gcs_client.call_count == 2  # 당일이 실패해도 전일을 시도한다
    assert mock_models.generate_content.call_count == 1
    assert _saved(output_path) == [_result("기사 1", "u-1")]
    upload.assert_called_once_with(local_file_path=str(output_path), date_str=BASE_YMD)


def test_main_does_not_need_gemini_client_when_all_reused(main_env, reuse_source, monkeypatch, mocker):
    """모든 기사가 재사용이면 client 가 None 이고 config.json 이 없어도 클라이언트를 만들지 않고 업로드까지 끝난다."""
    set_articles, output_path, upload = main_env
    set_articles("zdnet_semiconductor", [_article("기사 1", "u-1")])
    set_articles("etnews_it", [_article("기사 2", "u-2")])
    reuse_source.sources = {BASE_YMD: [_entry("u-1", "* 당일")], PREV_YMD: [_entry("u-2", "* 전일")]}
    monkeypatch.setattr(news_summarizer, "client", None)
    spy_get_client = mocker.spy(news_summarizer, "get_gemini_client")
    assert not (output_path.parent.parent / "config.json").exists()

    news_summarizer.main(BASE_YMD)

    spy_get_client.assert_not_called()
    assert _saved(output_path) == [_result("기사 2", "u-2", "* 전일"), _result("기사 1", "u-1", "* 당일")]
    upload.assert_called_once_with(local_file_path=str(output_path), date_str=BASE_YMD)


def test_main_mixed_run_keeps_result_contract(main_env, reuse_source, mock_models):
    """여러 경우가 섞여도 항목 키는 4개, 정렬은 (date, url) 역순이고 결과 파일을 한 번 업로드한다."""
    set_articles, output_path, upload = main_env
    expected = _set_mixed_run(set_articles, reuse_source, mock_models)

    news_summarizer.main(BASE_YMD)

    saved = _saved(output_path)
    assert saved == expected
    assert all(set(item) == {"title", "date", "url", "summary"} for item in saved)
    sort_keys = [(item["date"], item["url"]) for item in saved]
    assert sort_keys == sorted(sort_keys, reverse=True)
    upload.assert_called_once_with(local_file_path=str(output_path), date_str=BASE_YMD)


def test_main_logs_reused_count_in_totals(main_env, reuse_source, mock_models, caplog):
    """집계 로그에 재사용 건수가 들어가고, 재사용한 기사의 로그는 '요약 되었습니다.' 로 끝나지 않는다."""
    set_articles, output_path, upload = main_env
    _set_mixed_run(set_articles, reuse_source, mock_models)
    caplog.set_level(logging.INFO, logger=news_summarizer.logger.name)

    news_summarizer.main(BASE_YMD)

    assert [entry for entry in _logged(caplog) if entry[1].startswith("뉴스 요약 집계")] == [
        (logging.INFO,
         "뉴스 요약 집계 - 읽은 기사: 7건, 중복 URL 제외: 2건, 기존 요약 재사용: 2건, 새로 요약: 1건, "
         "요약 실패: 1건, 본문 없어 건너뜀: 1건, Gemini 호출: 2회")]
    assert mock_models.generate_content.call_count == 2
    assert _done_messages(caplog) == ["새 기사 (u-new) 요약 되었습니다."]
    assert [message for _, message in _logged(caplog) if "(u-reuse-" in message] == [
        "재사용 본문 없음 (u-reuse-1) 기존 요약을 재사용합니다.", "재사용 (u-reuse-2) 기존 요약을 재사용합니다."]


def test_main_does_not_write_reuse_source_to_result_path(main_env, reuse_source, mock_models):
    """재사용 원본은 결과 파일 폴더에 받지 않는다. 결과 파일은 요약이 끝날 때까지 그대로이고 마지막에 최종 결과만 쓰인다."""
    set_articles, output_path, upload = main_env
    set_articles("zdnet_semiconductor", [_article("새 기사", "u-1"), _article("재사용", "u-2")])
    reuse_source.sources = {BASE_YMD: [_entry("u-9", "* 당일")], PREV_YMD: [_entry("u-2", "* 전일")]}
    output_path.write_text("이전 실행의 결과", encoding="utf-8")
    during_run = []

    def generate_content(**kwargs):
        during_run.append(output_path.read_text(encoding="utf-8"))
        return _ok_response(BULLET_SUMMARY)

    mock_models.generate_content.side_effect = generate_content

    news_summarizer.main(BASE_YMD)

    assert len(reuse_source.calls) == 2
    for call in reuse_source.calls:
        assert os.path.realpath(call["local_file_path"]) != os.path.realpath(output_path.parent)
    assert during_run == ["이전 실행의 결과"]
    assert _saved(output_path) == [_result("재사용", "u-2", "* 전일"), _result("새 기사", "u-1")]
    assert sorted(path.name for path in output_path.parent.iterdir()) == sorted(
        [f"{source}_articles.json" for source in NEWS_SOURCES] + ["summarized_news.json"])


# --- 계약: 크롤러가 본문을 받지 못했을 때의 반환값은 has_usable_content() 가 False 여야 한다 ---

NO_BODY_HTML = "<html><body><p>No article body here.</p></body></html>"
EMPTY_THELEC_BODY_HTML = ('<html><body><article id="article-view-content-div"><figure><img src="photo.jpg"/></figure>'
                          '</article></body></html>')
MEMBERS_ONLY_THELEC_HTML = ('<html><body><article id="article-view-content-div"><h5>회원전용기사</h5>'
                            '<p>로그인 또는 회원가입을 해주세요.</p><a href="/member/login.html">로그인</a></article></body></html>')


@pytest.fixture(autouse=True)
def session_get_to_requests_get(mocker):
    """ZDNet 크롤러의 세션 요청을 requests.get 으로 넘겨, 테스트가 건 requests.get 대역이 같은 인자로 불리게 한다."""
    mocker.patch('requests.Session.get', lambda self, url, **kwargs: requests.get(url, **kwargs))


def _http_page(html):
    """requests.get 대역이 정상 응답(HTML)을 돌려주게 하는 mocker.patch 인자"""
    response = MagicMock()
    response.text = html
    response.raise_for_status.return_value = None
    return {"return_value": response}


def _http_error(error):
    """requests.get 대역이 예외를 던지게 하는 mocker.patch 인자"""
    return {"side_effect": error}


@pytest.mark.parametrize("crawler_class, http, expected", [
    (NewsCrawler_ZDNet, _http_error(requests.exceptions.ReadTimeout("read timed out")),
     "타임아웃으로 기사 내용을 찾을 수 없습니다."),
    (NewsCrawler_ZDNet, _http_error(requests.exceptions.ConnectionError("connection refused")),
     "요청 오류로 기사 내용을 찾을 수 없습니다."),
    (NewsCrawler_ZDNet, _http_page(NO_BODY_HTML), "기사 내용을 찾을 수 없습니다."),
    (ThelecNewsCrawler, _http_page(NO_BODY_HTML), "기사 내용을 찾을 수 없습니다."),
    (ThelecNewsCrawler, _http_error(requests.exceptions.ConnectionError("HTTPSConnectionPool(host='www.thelec.kr')")),
     "네트워크 오류: HTTPSConnectionPool(host='www.thelec.kr')"),
    (ThelecNewsCrawler, _http_error(AttributeError("'NoneType' object has no attribute 'text'")),
     "파싱 오류: 'NoneType' object has no attribute 'text'"),
    (ThelecNewsCrawler, _http_page(EMPTY_THELEC_BODY_HTML), ""),
    (ThelecNewsCrawler, _http_page(MEMBERS_ONLY_THELEC_HTML), ""),
    (NewsCrawlerEtnews, _http_error(requests.exceptions.ConnectionError("connection refused")),
     "Content not found. (request fail!!)"),
    (NewsCrawlerEtnews, _http_page(NO_BODY_HTML), "Content not found."),
], ids=["zdnet_timeout", "zdnet_request_error", "zdnet_no_body_area",
        "thelec_no_body_area", "thelec_request_exception", "thelec_other_exception", "thelec_empty_body",
        "thelec_members_only",
        "etnews_request_fail", "etnews_no_body_area"])
def test_crawler_failure_content_is_not_usable(mocker, crawler_class, http, expected):
    """크롤러의 실패 문구를 고치면서 CONTENT_FAILURE_TEXTS / CONTENT_FAILURE_PREFIXES 를 맞추지 않으면 여기서 드러난다."""
    module = crawler_class.__module__
    mocker.patch(f"{module}.UserAgent").return_value.random = "test-user-agent"
    mocker.patch(f"{module}.requests.get", **http)
    mocker.patch("time.sleep")  # ZDNet 재시도 대기

    content = crawler_class(base_url="https://example.com/news/").fetch_article_content("http://fake.url/article")

    assert content == expected  # 의도한 실패 경로를 탔는지 확인
    assert news_summarizer.has_usable_content(content) is False
