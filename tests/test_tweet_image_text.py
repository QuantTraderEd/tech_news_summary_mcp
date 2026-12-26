"""
tweet_image_text (트윗 첨부 사진의 내용을 글로 바꾸는 모듈) 테스트

테스트 이름의 d1·a1·v1·r1 은 개발 계획서(F2-3) 5.1 의 항목 번호 D-1·A-1·V-1·R-1 이다.
실제 외부 요청과 Gemini 호출은 없다. 내려받기의 읽기 동작 몇 가지만 루프백 HTTP 서버로 확인한다.
스레드 테스트는 시간을 재거나 잠들지 않고, 가짜 read_image 를 Barrier·Event(모두 시간 한도 있음)로 붙잡아 순서를 정한다.
"""
import ast
import copy
import http.server
import json
import logging
import os
import random
import site
import threading
import time
from collections import Counter

import pytest
import requests
import urllib3

src_path = os.path.dirname(__file__)
pjt_home_path = os.path.abspath(os.path.join(src_path, os.pardir))
site.addsitedir(pjt_home_path)

from src.services import tweet_image_text as it
from src.services import tweet_scrapper_post
from src.services import tweet_term_fix
from src.services.gemini_config import GeminiConfigError

WAIT_LIMIT = 10     # 스레드가 서로 기다리는 시간 한도(초). 구현이 틀렸을 때 pytest 가 멈추지 않게 한다


def photo(name: str) -> str:
    return f"https://pbs.twimg.com/media/{name}?format=jpg&name=large"


def make_post(number, names, **extra) -> dict:
    return {"url": f"https://x.com/user/status/{number}", "id": str(number), "text": f"원문 {number}",
            "image_urls": [photo(name) for name in names], **extra}


def item(name, description="설명", text="글") -> dict:
    return {"url": photo(name), "description": description, "text": text}


def answer_of(description="설명", text="글") -> str:
    return f"{it.SUMMARY_MARKER}\n{description}\n\n{it.TEXT_MARKER}\n{text}"


def logs(caplog, level=None) -> list:
    return [record.getMessage() for record in caplog.records if level in (None, record.levelname)]


class FakeClock:
    def __init__(self, now=1000.0):
        self.now = now

    def __call__(self):
        return self.now


# ============================================================
# 모듈 계약
# ============================================================

def test_module_imports_only_two_project_modules():
    """tweet_summarizer·GCS 모듈을 import 하면 순환 import 가 되거나 GCS 에 접속할 수 있다"""
    with open(it.__file__, encoding="utf-8") as f:
        tree = ast.parse(f.read())
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            names.update(f"{node.module}.{alias.name}" for alias in node.names)
    assert {name for name in names if name.startswith("src")} == {
        "src.services.tweet_term_fix", "src.services.gemini_config.GeminiConfigError"}


def test_url_prefix_matches_scrapper():
    assert it.IMAGE_URL_PREFIX == tweet_scrapper_post.TWEET_IMAGE_URL_PREFIX


def test_contract_constants():
    """요약기·README·계획서가 이 값을 전제로 한다"""
    assert it.IMAGE_TEXTS_FIELD == "image_texts"
    assert it.IMAGE_TEXT_ENV == "TWEET_IMAGE_TEXT"
    assert (it.IMAGE_TEXT_MAX_IMAGES_PER_POST, it.IMAGE_TEXT_MAX_WORKERS, it.IMAGE_TEXT_TIME_BUDGET,
            it.IMAGE_TEXT_MAX_IMAGES_PER_RUN, it.IMAGE_TEXT_MAX_CONSECUTIVE_FAILURES) == (4, 6, 90.0, 150, 6)
    assert it.IMAGE_MAX_BYTES == 5 * 1024 * 1024
    assert it.IMAGE_DOWNLOAD_TIMEOUT == (5.0, 10.0)
    assert it.IMAGE_MIME_TYPES == ("image/jpeg", "image/png", "image/webp")
    assert (it.IMAGE_TEXT_MAX_CHARS, it.IMAGE_DESCRIPTION_MAX_CHARS) == (4000, 800)


def test_prompt_asks_for_the_format_the_parser_reads():
    lines = it.IMAGE_TEXT_PROMPT.split("\n")
    assert lines.count(it.SUMMARY_MARKER) == 1 and lines.count(it.TEXT_MARKER) == 1
    assert lines.index(it.SUMMARY_MARKER) < lines.index(it.TEXT_MARKER)
    assert lines[-1].endswith(f"answer with exactly: {it.NO_TEXT_ANSWER}")
    assert it.IMAGE_TEXT_PROMPT == it.IMAGE_TEXT_PROMPT.strip()


def test_prompt_asks_for_korean_summary_with_original_names_in_parentheses():
    """일본어·중국어 사진의 설명에 원문 낱말이 남지 않게 한 규칙. 옛 이름 규칙(사진에 적힌 글자 그대로)은 없어야 한다"""
    for phrase in ("Write the summary in Korean, whatever language the image is in.",
                   "followed once by the printed form in parentheses",
                   "do not convert a value into another unit"):
        assert phrase in it.IMAGE_TEXT_PROMPT
    for phrase in ("in the same letters as in the image", "do not spell a name in Hangul"):
        assert phrase not in it.IMAGE_TEXT_PROMPT


# ============================================================
# 내려받기 (D)
# ============================================================

class FakeRaw:
    """urllib3 응답의 read1 만 흉내 낸다. chunks 의 값이 예외면 올리고, 다 쓰면 b\"\" (본문 끝)"""

    def __init__(self, chunks, on_read=None):
        self.chunks = list(chunks)
        self.on_read = on_read
        self.read_bytes = 0
        self.reads = 0

    def read1(self, amt, decode_content=None):
        assert amt > 0 and decode_content is True
        self.reads += 1
        if self.on_read:
            self.on_read()
        if not self.chunks:
            return b""
        chunk = self.chunks.pop(0)
        if isinstance(chunk, Exception):
            raise chunk
        if len(chunk) > amt:
            self.chunks.insert(0, chunk[amt:])
            chunk = chunk[:amt]
        self.read_bytes += len(chunk)
        return chunk


class FakeResponse:
    def __init__(self, status=200, content_type="image/jpeg", chunks=(b"abc",), on_read=None):
        self.status_code = status
        self.headers = {} if content_type is None else {"Content-Type": content_type}
        self.raw = FakeRaw(chunks, on_read)
        self.closed = 0

    def close(self):
        self.closed += 1


class FakeGet:
    """requests.get 대신 넣는 가짜. 부른 인자를 남긴다"""

    def __init__(self, result):
        self.result = result
        self.calls = []

    def __call__(self, url, **kwargs):
        self.calls.append((url, kwargs))
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


def download_error(url=photo("A"), **kwargs) -> it.ImageDownloadError:
    with pytest.raises(it.ImageDownloadError) as caught:
        it.download_image(url, **kwargs)
    return caught.value


def test_d1_downloads_image_without_credentials():
    response = FakeResponse(chunks=[b"abc", b"def"])
    get = FakeGet(response)
    assert it.download_image(photo("A"), get=get) == it.DownloadedImage(b"abcdef", "image/jpeg")
    # URL 은 저장된 그대로, 헤더·쿠키·인증은 넘기지 않는다
    assert get.calls == [(photo("A"), {"timeout": (5.0, 10.0), "allow_redirects": False, "stream": True})]
    assert response.closed == 1


@pytest.mark.parametrize("header, mime_type", [
    ("image/png", "image/png"), ("IMAGE/WebP", "image/webp"), ("image/jpeg; charset=binary", "image/jpeg"),
    (" image/jpeg ;", "image/jpeg")])
def test_d1_mime_type_is_normalized(header, mime_type):
    assert it.download_image(photo("A"), get=FakeGet(FakeResponse(content_type=header))).mime_type == mime_type


@pytest.mark.parametrize("url", [
    "https://example.com/media/A.jpg", "http://pbs.twimg.com/media/A?format=jpg", "https://pbs.twimg.com.evil.example/media/A",
    "https://pbs.twimg.com@evil.example/media/A", "https://pbs.twimg.com/profile_images/A.jpg", " " + photo("A"), ""])
def test_d2_other_urls_are_not_requested(url):
    get = FakeGet(FakeResponse())
    assert download_error(url, get=get).reason == "not_allowed_url"
    assert get.calls == []


@pytest.mark.parametrize("status", [404, 403, 500, 204, 206])
def test_d3_not_200_is_http_error(status):
    response = FakeResponse(status=status)
    assert download_error(get=FakeGet(response)).reason == f"http_{status}"
    assert (response.raw.reads, response.closed) == (0, 1)


def test_d4_body_at_the_limit_is_accepted(monkeypatch):
    monkeypatch.setattr(it, "IMAGE_MAX_BYTES", 1000)
    response = FakeResponse(chunks=[b"x" * 600, b"x" * 400])
    assert len(it.download_image(photo("A"), get=FakeGet(response)).data) == 1000


@pytest.mark.parametrize("chunks", [[b"x" * 600, b"x" * 401], [b"x" * 100_000], [b"x" * 600] * 1000])
def test_d4_body_over_the_limit_is_not_read_further(monkeypatch, chunks):
    monkeypatch.setattr(it, "IMAGE_MAX_BYTES", 1000)
    response = FakeResponse(chunks=chunks)
    assert download_error(get=FakeGet(response)).reason == "too_large"
    assert (response.raw.read_bytes, response.closed) == (1001, 1)     # 넘었는지 알 수 있는 만큼만


@pytest.mark.parametrize("content_type", ["text/html", "text/html; charset=utf-8", "image/gif", "image/svg+xml", "", None])
def test_d5_other_content_types_are_not_read(content_type):
    response = FakeResponse(content_type=content_type, chunks=[b"<html>blocked</html>"])
    assert download_error(get=FakeGet(response)).reason == "unsupported_type"
    assert (response.raw.reads, response.closed) == (0, 1)


@pytest.mark.parametrize("error, reason", [
    (requests.ConnectTimeout("x"), "timeout"), (requests.ReadTimeout("x"), "timeout"),
    (requests.ConnectionError("x"), "connection"), (requests.exceptions.SSLError("x"), "connection"),
    (requests.exceptions.InvalidURL("x"), "connection")])
def test_d6_request_errors(error, reason):
    caught = download_error(get=FakeGet(error))
    assert caught.reason == reason and caught.__cause__ is error


@pytest.mark.parametrize("error, reason", [
    (urllib3.exceptions.ReadTimeoutError(None, None, "x"), "timeout"),
    (urllib3.exceptions.ProtocolError("Connection broken"), "connection"),
    (urllib3.exceptions.SSLError("x"), "connection"), (urllib3.exceptions.DecodeError("x"), "connection")])
def test_d6_errors_while_reading_the_body(error, reason):
    response = FakeResponse(chunks=[b"abc", error])
    assert download_error(get=FakeGet(response)).reason == reason
    assert response.closed == 1


def test_d6_slow_body_ends_at_the_total_time():
    """한 바이트씩 계속 오는 응답도 연결 5초 + 응답 10초를 넘기지 않는다"""
    clock = FakeClock()

    def one_second():
        clock.now += 1

    response = FakeResponse(chunks=[b"x"] * 1000, on_read=one_second)
    assert download_error(get=FakeGet(response), clock=clock).reason == "timeout"
    assert (response.raw.reads, response.closed) == (15, 1)


def test_d6_time_before_the_body_counts_too():
    clock = FakeClock()
    response = FakeResponse()

    def slow_get(url, **kwargs):
        clock.now += 15
        return response

    assert download_error(get=slow_get, clock=clock).reason == "timeout"
    assert (response.raw.reads, response.closed) == (0, 1)


def test_d6_empty_body_is_an_error():
    assert download_error(get=FakeGet(FakeResponse(chunks=[]))).reason == "empty_body"


def test_d7_redirect_is_not_followed():
    get = FakeGet(FakeResponse(status=302))
    assert download_error(get=get).reason == "http_302"
    assert len(get.calls) == 1 and get.calls[0][1]["allow_redirects"] is False


def test_d8_url_without_format_query():
    url = "https://pbs.twimg.com/media/AbC.jpg?name=large"
    get = FakeGet(FakeResponse())
    assert it.download_image(url, get=get).data == b"abc"
    assert get.calls[0][0] == url


class LoopbackServer:
    """루프백 HTTP 서버. respond(handler) 가 응답을 쓰고, get 은 사진 URL 대신 이 서버에 진짜 requests 로 요청한다"""

    def __init__(self, respond):
        self.requests = []
        self.release = threading.Event()     # 응답을 붙잡아 둔 핸들러를 놓아준다
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_GET(self):
                outer.requests.append((self.path, dict(self.headers)))
                respond(outer, self)

            def log_message(self, *args):
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
        self.session = requests.Session()
        self.session.trust_env = False

    def get(self, url, **kwargs):
        return self.session.get(f"http://127.0.0.1:{self.server.server_address[1]}/photo", **kwargs)

    def close(self):
        self.release.set()
        self.session.close()
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def loopback():
    servers = []

    def start(respond):
        servers.append(LoopbackServer(respond))
        return servers[-1]

    yield start
    for server in servers:
        server.close()


def send_headers(handler, length, status=200, **headers):
    handler.send_response(status)
    handler.send_header("Content-Type", "image/png")
    handler.send_header("Content-Length", str(length))
    for name, value in headers.items():
        handler.send_header(name, value)
    handler.end_headers()


def test_d1_reads_a_real_response(loopback):
    body = os.urandom(300_000)

    def respond(server, handler):
        send_headers(handler, len(body))
        handler.wfile.write(body)

    server = loopback(respond)
    assert it.download_image(photo("A"), get=server.get) == it.DownloadedImage(body, "image/png")
    assert not {"Cookie", "Authorization"} & set(server.requests[0][1])


def test_d6_real_response_cut_short_is_an_error(loopback):
    """Content-Length 보다 적게 오고 끊긴 사진을 온전한 사진으로 보지 않는다"""
    def respond(server, handler):
        send_headers(handler, 1000)
        handler.wfile.write(b"x" * 500)
        handler.close_connection = True

    assert download_error(get=loopback(respond).get).reason == "connection"


def test_d6_real_trickling_response_returns_before_the_buffer_fills(loopback):
    """한 바이트만 오고 멈춰도 그 바이트를 받은 뒤 시간을 본다 (읽을 크기가 찰 때까지 붙잡히지 않는다)"""
    def respond(server, handler):
        send_headers(handler, 1000)
        handler.wfile.write(b"x")
        handler.wfile.flush()
        server.release.wait(WAIT_LIMIT)

    times = iter([0.0, 0.0])     # 시작, 첫 바이트를 읽기 전. 그 뒤는 상한을 넘긴 시각
    caught = download_error(get=loopback(respond).get, clock=lambda: next(times, 15.0))
    assert caught.reason == "timeout"
    assert caught.__cause__ is None      # 소켓의 응답 대기 시간을 다 쓴 것이 아니라 전체 시간을 보고 끝냈다


def test_d6_real_stalled_response_waits_only_the_remaining_time(loopback):
    def respond(server, handler):
        send_headers(handler, 1000)
        server.release.wait(WAIT_LIMIT)

    times = iter([0.0])          # 시작. 그 뒤로는 상한까지 0.05초 남은 시각
    started_at = time.monotonic()
    caught = download_error(get=loopback(respond).get, clock=lambda: next(times, 14.95))
    assert caught.reason == "timeout"
    assert isinstance(caught.__cause__, urllib3.exceptions.ReadTimeoutError)
    assert time.monotonic() - started_at < 5     # 응답 대기 10초를 다 기다리지 않았다


def test_d7_real_redirect_is_not_followed(loopback):
    server = loopback(lambda server, handler: send_headers(handler, 0, status=302, Location="/other"))
    assert download_error(get=server.get).reason == "http_302"
    assert [path for path, _ in server.requests] == ["/photo"]


# ============================================================
# 답 정리 (A)
# ============================================================

def test_a1_two_parts():
    answer = f"{it.SUMMARY_MARKER}\n\n 분기 실적 표다.\n둘째 문장이다. \n\n{it.TEXT_MARKER}\n\nRevenue | $57.0B\n\nEPS | $1.30\n"
    assert it.clean_image_answer(answer) == {"description": "분기 실적 표다.\n둘째 문장이다.", "text": "Revenue | $57.0B\n\nEPS | $1.30"}


def test_a1_marker_lines_may_have_spaces():
    answer = f"  {it.SUMMARY_MARKER}  \n설명\n {it.TEXT_MARKER}\t\n글"
    assert it.clean_image_answer(answer) == {"description": "설명", "text": "글"}


@pytest.mark.parametrize("answer", ["NONE", "none.", " None ", "NONE\n", "```\nNONE\n```", "```NONE```"])
@pytest.mark.parametrize("truncated", [False, True])
def test_a2_none_has_nothing_to_store(answer, truncated):
    assert it.clean_image_answer(answer, truncated) == {"description": "", "text": ""}


@pytest.mark.parametrize("answer", [
    "I cannot help with this image.", "Sorry, I can't identify people.", "죄송합니다. 이 사진은 설명할 수 없습니다.", "Error during API call.",
    "분기 실적 표다.", f"{it.TEXT_MARKER}\nRevenue", f"Here is the answer:\n{answer_of()}", f"NONE\n{answer_of()}",
    "NONE\n(회사 로고뿐인 사진)", "NONE of the text is readable.", "===SUMM"])
@pytest.mark.parametrize("truncated", [False, True])
def test_a3_answers_without_the_format_are_not_stored(answer, truncated):
    assert it.clean_image_answer(answer, truncated) is None


def test_a4_twenty_repeated_lines_are_rejected():
    """차트 눈금이나 표의 빈 행처럼 정상인 답에서도 같은 줄이 몇 번은 이어진다"""
    assert it.clean_image_answer(answer_of(text="제목\n" + "0%\n" * 20 + "끝")) is None
    assert it.clean_image_answer(answer_of(text="제목\n" + " 0% \n0%\n" * 10)) is None       # 앞뒤 공백만 다른 줄
    nineteen = "제목\n" + "0%\n" * 19 + "끝\n" + "- | - | -\n" * 19 + "끝"
    assert it.clean_image_answer(answer_of(text=nineteen)) == {"description": "설명", "text": nineteen}


def test_a4_blank_lines_are_not_repeated_lines():
    text = "제목" + "\n" * 8 + "본문"
    assert it.clean_image_answer(answer_of(text=text))["text"] == text


def test_a4_repetition_is_checked_before_cutting():
    """되풀이된 줄이 상한 밖에 있어도 버린다"""
    text = "\n".join(f"{number:04d}" for number in range(1000)) + "\nx" * 20
    assert it.clean_image_answer(answer_of(text=text)) is None


def test_a5_truncated_text_keeps_whole_lines():
    answer = answer_of("첫 문장이다. 끝이 없는 설명", "A | 1\nB | 2\n\nC | 3.")
    assert it.clean_image_answer(answer, truncated=True) == {"description": "첫 문장이다. 끝이 없는 설명", "text": "A | 1\nB | 2"}
    assert it.clean_image_answer(answer)["text"] == "A | 1\nB | 2\n\nC | 3."


@pytest.mark.parametrize("tail", ["\nA | 1", "\n", ""])
def test_a5_truncated_text_with_one_line_is_empty(tail):
    answer = f"{it.SUMMARY_MARKER}\n설명이다\n{it.TEXT_MARKER}{tail}"
    assert it.clean_image_answer(answer, truncated=True) == {"description": "설명이다", "text": ""}


@pytest.mark.parametrize("body, expected", [
    ("첫 문장이다. 둘째 문장이다. 셋째 문", "첫 문장이다. 둘째 문장이다."),
    ("첫 문장이다.", "첫 문장이다."),
    ("これは表です。数値は", "これは表です。"),
    ("표다. 매출은 $57.0B 이고", "표다."),            # 소수점은 문장 끝이 아니다
    ("표다. 매출은 $57.", "표다."),                   # 소수점에서 잘린 것일 수 있다
    ("표다. x.com 의", "표다."),
    ("매출은 57. 그리고", "매출은 57.")])
def test_a5_answer_cut_in_the_description(body, expected):
    answer = f"{it.SUMMARY_MARKER}\n{body}"
    assert it.clean_image_answer(answer, truncated=True) == {"description": expected, "text": ""}


@pytest.mark.parametrize("body", ["첫 줄\n둘째 줄", "표다.\n둘째 문장이다. 셋째 문", "표다.\n\n===TE"])      # 마지막은 표시 줄의 가운데에서 잘림
def test_a5_answer_cut_in_a_description_of_several_lines_is_not_stored(body):
    """글 표시 줄을 다르게 적은 답과 구별되지 않는다. 글 표시 줄이 있으면 여러 줄인 설명도 상한 안의 마지막 문장·줄까지 남긴다"""
    assert it.clean_image_answer(f"{it.SUMMARY_MARKER}\n{body}", truncated=True) is None
    assert it.clean_image_answer(answer_of(body, "A | 1\nB"), truncated=True) == {"description": body, "text": "A | 1"}
    assert it.clean_image_answer(answer_of("첫 줄\n" + "가" * 800)) == {"description": "첫 줄", "text": "글"}


def test_a6_long_text_is_cut_at_a_line_end():
    line = "x" * 99
    text = "\n".join(f"{number:03d}{line[3:]}" for number in range(41))      # 줄마다 줄바꿈까지 100자, 모두 4,099자
    stored = it.clean_image_answer(answer_of(text=text))["text"]
    assert stored == text[:3999]                                              # 40줄 (4,000번째 글자가 줄바꿈)
    exact = "\n".join([line] + [f"{number:03d}{line[3:]}" for number in range(38)] + ["y" * 100])
    assert len(exact) == 4000
    assert it.clean_image_answer(answer_of(text=exact))["text"] == exact
    assert it.clean_image_answer(answer_of(text="z" * 4001))["text"] == ""    # 줄바꿈이 없으면 남길 수 있는 줄이 없다


def test_a6_long_description_is_cut_at_a_sentence_end():
    sentence = "가" * 98 + ". "
    description = (sentence * 9).strip()
    stored = it.clean_image_answer(answer_of(description))
    assert stored == {"description": (sentence * 8).strip(), "text": "글"}
    exact = "나" * 800                                                         # 상한과 같으면 문장 끝이 없어도 그대로
    assert it.clean_image_answer(answer_of(exact))["description"] == exact
    fits = "나" * 799 + "."                                                   # 문장 끝이 상한의 마지막 글자
    assert it.clean_image_answer(answer_of(fits + " 다음 문장이다."))["description"] == fits
    assert it.clean_image_answer(answer_of("다" * 801))["description"] == ""


def test_a6_decimal_point_at_the_limit_is_not_a_sentence_end():
    description = "표다. " + "가" * (it.IMAGE_DESCRIPTION_MAX_CHARS - 6) + "7.5배 늘었다."
    assert description[it.IMAGE_DESCRIPTION_MAX_CHARS - 1:][:2] == ".5"
    assert it.clean_image_answer(answer_of(description))["description"] == "표다."


@pytest.mark.parametrize("answer", [f"```\n{answer_of()}\n```", f"```text\n{answer_of()}\n```\n", f"\n``` markdown \n{answer_of()}```"])
def test_a7_code_fence_is_removed(answer):
    assert it.clean_image_answer(answer) == {"description": "설명", "text": "글"}


def test_a7_fence_inside_the_text_is_kept():
    text = "예제\n```\nprint(1)\n```"
    assert it.clean_image_answer(answer_of(text=text))["text"] == text


def test_a8_newlines_are_unified_and_inner_spaces_are_kept():
    answer = answer_of("설명", "A  |  1\nB | 2\n\tC").replace("\n", "\r\n")
    assert it.clean_image_answer(answer)["text"] == "A  |  1\nB | 2\n\tC"
    assert it.clean_image_answer(answer_of(text="A\nB").replace("\n", "\r"))["text"] == "A\nB"


@pytest.mark.parametrize("answer", ["", "  \n ", "```\n```", "```"])
@pytest.mark.parametrize("truncated", [False, True])
def test_a9_blank_answer_is_not_stored(answer, truncated):
    assert it.clean_image_answer(answer, truncated) is None


def test_a9_markers_only():
    assert it.clean_image_answer(f"{it.SUMMARY_MARKER}\n{it.TEXT_MARKER}") == {"description": "", "text": ""}


@pytest.mark.parametrize("second", [it.TEXT_MARKER, f"**{it.TEXT_MARKER}** 붙은 글"])
def test_a10_first_text_marker_splits_and_later_ones_are_kept(second):
    """뒤에 또 나온 글 표시 줄은 사진에 찍힌 글일 수 있어 옮긴 글의 한 줄로 그대로 둔다"""
    answer = f"{answer_of()}\n{second}\n끝"
    assert it.clean_image_answer(answer) == {"description": "설명", "text": f"글\n{second}\n끝"}
    assert it.clean_image_answer(answer, truncated=True) == {"description": "설명", "text": f"글\n{second}"}


def test_a10_markers_inside_the_text():
    text = f"{it.SUMMARY_MARKER}\n본문 {it.TEXT_MARKER} 뒤"      # 옮긴 글 안의 설명 표시 줄, 줄의 일부인 글 표시
    assert it.clean_image_answer(answer_of(text=text)) == {"description": "설명", "text": text}


def test_a11_one_part_may_be_empty():
    assert it.clean_image_answer(answer_of("서버 랙 사진이다.", "")) == {"description": "서버 랙 사진이다.", "text": ""}
    assert it.clean_image_answer(answer_of("", "Revenue")) == {"description": "", "text": "Revenue"}


RAPIDUS_TERMS = tweet_term_fix.parse_terms({"terms": [{"ja": ["ラピダス"], "ko": "라피더스", "unify": ["라피다스"]}]})


@pytest.mark.parametrize("terms", [RAPIDUS_TERMS, tweet_term_fix.load_terms()], ids=["small", "file"])
def test_a12_terms_fix_only_the_description(terms):
    answer = answer_of("라피다스(ラピダス)가 공장을 짓는다.", "ラピダス\n라피다스")
    assert it.clean_image_answer(answer, terms=terms) == {"description": "라피더스(ラピダス)가 공장을 짓는다.", "text": "ラピダス\n라피다스"}
    assert it.clean_image_answer(answer)["description"] == "라피다스(ラピダス)가 공장을 짓는다."      # terms=None


def test_a12_terms_need_the_word_in_the_text():
    answer = answer_of("라피다스(ラピダス)가 공장을 짓는다.", "工場")       # 설명에만 있는 용어는 사진에 있는지 알 수 없다
    assert it.clean_image_answer(answer, terms=RAPIDUS_TERMS) == {"description": "라피다스(ラピダス)가 공장을 짓는다.", "text": "工場"}


@pytest.mark.parametrize("answer", [
    f"{it.SUMMARY_MARKER}\n끝나지 않은 문장", f"{it.SUMMARY_MARKER}", f"{it.SUMMARY_MARKER}\n매출은 $57.",
    f"{it.SUMMARY_MARKER}\n{it.TEXT_MARKER}", f"{it.SUMMARY_MARKER}\n\n{it.TEXT_MARKER}\nA | 1",
    f"{it.SUMMARY_MARKER}\nNONE\n{it.TEXT_MARKER}\nNONE", f"{it.SUMMARY_MARKER}\nNONE\n{it.TEXT_MARKER}\nA | 1"])
def test_a13_truncated_answer_with_nothing_left_is_not_stored(answer):
    """빈 항목으로 저장하면 로고로 굳어 다시 읽지 않는다"""
    assert it.clean_image_answer(answer, truncated=True) is None


def test_a13_what_is_left_is_stored():
    markers = f"{it.SUMMARY_MARKER}\n{it.TEXT_MARKER}"
    assert it.clean_image_answer(markers) == {"description": "", "text": ""}       # 잘리지 않았으면 저장할 것이 없는 사진
    assert it.clean_image_answer(f"{markers}\nA | 1") == {"description": "", "text": "A | 1"}
    # 잘렸어도 설명 한 문장이나 옮긴 글 한 줄이 남으면 저장한다
    assert it.clean_image_answer(f"{it.SUMMARY_MARKER}\n표다. 매출", truncated=True) == {"description": "표다.", "text": ""}
    assert it.clean_image_answer(f"{markers}\nA | 1\nB", truncated=True) == {"description": "", "text": "A | 1"}


@pytest.mark.parametrize("none", ["NONE", "none.", " None ", "\nNONE\n"])
def test_a14_none_under_a_marker_is_an_empty_part(none):
    assert it.clean_image_answer(answer_of("서버 랙 사진이다.", none)) == {"description": "서버 랙 사진이다.", "text": ""}
    assert it.clean_image_answer(answer_of(none, "Revenue")) == {"description": "", "text": "Revenue"}
    assert it.clean_image_answer(answer_of(none, none)) == {"description": "", "text": ""}
    assert it.clean_image_answer(answer_of("서버 랙 사진이다.", none), truncated=True) == {"description": "서버 랙 사진이다.", "text": ""}


@pytest.mark.parametrize("text", ["NONE | 3", "Discount\nNONE", "NONE\nDiscount", "NONE of the above", "NONE\nNONE"])
def test_a14_none_with_other_text_is_kept(text):
    assert it.clean_image_answer(answer_of(text, text)) == {"description": text, "text": text}


@pytest.mark.parametrize("summary_line, text_line", [
    (f"**{it.SUMMARY_MARKER}**", f"**{it.TEXT_MARKER}**"), (f"***{it.SUMMARY_MARKER}***", f"__{it.TEXT_MARKER}__"),
    (f"## {it.SUMMARY_MARKER}", f"### {it.TEXT_MARKER}"), (f"# {it.SUMMARY_MARKER} #", f"## **{it.TEXT_MARKER}** ##"),
    (f"`{it.SUMMARY_MARKER}`", f"`{it.TEXT_MARKER}`"),
    (f"\u200b{it.SUMMARY_MARKER}", f"\u200b{it.TEXT_MARKER}\u200b"), (f"\ufeff{it.SUMMARY_MARKER}", f" \ufeff**{it.TEXT_MARKER}**"),
    ("===summary===", "===text==="), ("===Summary===", "===Text==="), ("=== SUMMARY ===", "=== TEXT ==="),
    ("** === Summary === **", "===TEXT ===")])
def test_a15_decorated_marker_lines(summary_line, text_line):
    """꾸밈에 싸였거나 폭 없는 공백이 붙었거나 대소문자·띄어쓰기가 다른 표시 줄도 표시 줄이다. 꾸밈은 저장하지 않는다"""
    answer = f"{summary_line}\n막대 차트다.\n\n{text_line}\nRevenue | $57.0B\nEPS | $1.30"
    assert it.clean_image_answer(answer) == {"description": "막대 차트다.", "text": "Revenue | $57.0B\nEPS | $1.30"}
    assert it.clean_image_answer(answer, truncated=True) == {"description": "막대 차트다.", "text": "Revenue | $57.0B"}


@pytest.mark.parametrize("answer, description, text", [
    (f"{it.SUMMARY_MARKER} 막대 차트다.\n둘째 문장이다.\n\n{it.TEXT_MARKER} Revenue\nEPS", "막대 차트다.\n둘째 문장이다.", "Revenue\nEPS"),
    (f"{it.SUMMARY_MARKER}막대 차트다.\n{it.TEXT_MARKER}Revenue", "막대 차트다.", "Revenue"),
    (f"{it.SUMMARY_MARKER} 막대 차트다.", "막대 차트다.", ""),
    # 표시를 싼 꾸밈만 떼고, 붙은 글의 꾸밈과 # 은 글자 그대로 둔다
    (f"**{it.SUMMARY_MARKER}** **막대** 차트다.\n## {it.TEXT_MARKER} #1 Revenue", "**막대** 차트다.", "#1 Revenue"),
    (f"{it.SUMMARY_MARKER}**막대** 차트다.\n## {it.TEXT_MARKER}#1 Revenue", "**막대** 차트다.", "#1 Revenue"),
    (f"{it.SUMMARY_MARKER} NONE\n{it.TEXT_MARKER} Revenue", "", "Revenue"),
    (f"{it.SUMMARY_MARKER} NONE\n{it.TEXT_MARKER} NONE", "", "")])
def test_a15_text_on_the_marker_line_is_the_first_line_of_the_part(answer, description, text):
    assert it.clean_image_answer(answer) == {"description": description, "text": text}


@pytest.mark.parametrize("form", [
    "본문 ==={}=== 뒤", "본문 ==={}===", "- ==={}===", "1. ==={}===", "'==={}==='", "===={}====", "==={}====", "=={}==", "==={}S===", "==={} PART===",
    "=== ==={}===", "{}", "==={}"])
def test_a15_lines_that_are_not_markers(form):
    """표시가 줄의 앞쪽에 없거나 글자가 다르면 표시 줄이 아니다. 그런 줄은 그 부분의 글로 남는다"""
    line = form.format("TEXT")
    assert it.clean_image_answer(answer_of(f"설명\n{line}", f"글\n{line}")) == {"description": f"설명\n{line}", "text": f"글\n{line}"}
    assert it.clean_image_answer(f"{form.format('SUMMARY')}\n설명\n\n{it.TEXT_MARKER}\n글") is None


def test_a15_second_summary_marker_is_kept_as_it_is():
    answer = f"{it.SUMMARY_MARKER}\n설명\n**{it.SUMMARY_MARKER}**\n둘째\n{it.TEXT_MARKER}\n글"
    assert it.clean_image_answer(answer) == {"description": f"설명\n**{it.SUMMARY_MARKER}**\n둘째", "text": "글"}


def test_a16_answer_without_the_text_marker_is_a_description():
    """잘리지 않았으면 설명을 문장 끝에서 자르지 않는다. 글자 수 상한만 건다"""
    assert it.clean_image_answer(f"{it.SUMMARY_MARKER}\n서버 랙 사진이다. 끝이 없는 문장") == {"description": "서버 랙 사진이다. 끝이 없는 문장", "text": ""}
    assert it.clean_image_answer(f"{it.SUMMARY_MARKER}\n표다. " + "가" * 800) == {"description": "표다.", "text": ""}


@pytest.mark.parametrize("truncated", [False, True])
@pytest.mark.parametrize("answer", [
    f"{it.SUMMARY_MARKER}\n서버 랙 사진이다.", f"{it.SUMMARY_MARKER}\n\n 서버 랙 사진이다. \n\n", f"**{it.SUMMARY_MARKER}** 서버 랙 사진이다.\n",
    f"{it.SUMMARY_MARKER}\n\u200b\n서버 랙 사진이다.\n\ufeff"])
def test_a16_one_line_description_without_the_text_marker_is_stored(answer, truncated):
    """일반 사진에서 모델이 글 표시 줄을 빠뜨린 답"""
    assert it.clean_image_answer(answer, truncated) == {"description": "서버 랙 사진이다.", "text": ""}


@pytest.mark.parametrize("truncated", [False, True])
@pytest.mark.parametrize("marker", [
    "===TEXT", "TEXT===", "TEXT:", "TEXT part:", "===TEXT PART===", "===TEXT:===", "## TEXT", "**TEXT**", "===TRANSCRIPTION===", "===텍스트===", ""])
def test_a16_text_under_an_unknown_marker_is_not_swallowed_by_the_description(marker, truncated):
    """글 표시 줄을 다르게 적거나 빠뜨린 답은 저장하지 않는다. 저장하면 옮긴 글까지 설명으로 굳는다"""
    description, text = "막대 차트다. 매출이 늘었다.", "Revenue | $57.0B\nEPS | $1.30"
    assert it.clean_image_answer(f"{it.SUMMARY_MARKER}\n{description}\n\n{marker}\n{text}", truncated) is None
    assert it.clean_image_answer(f"{it.SUMMARY_MARKER} {description}\n{marker} Revenue", truncated) is None
    # 여러 줄인 설명은 글 표시 줄이 있을 때만 받는다
    assert it.clean_image_answer(answer_of(f"{description}\n{marker}끝", text + "\n끝"))["description"] == f"{description}\n{marker}끝"


@pytest.mark.parametrize("truncated", [False, True])
@pytest.mark.parametrize("line", ["**", "`", "# *", "\u200b", "\u200b**\ufeff", it.SUMMARY_MARKER, f"**{it.SUMMARY_MARKER}**", f"{it.SUMMARY_MARKER} 표다."])
def test_a16_line_that_is_not_a_sentence_is_not_stored_as_the_description(line, truncated):
    """글 표시 줄이 없고 설명이 꾸밈뿐이거나 설명 표시 줄을 또 적은 답"""
    assert it.clean_image_answer(f"{it.SUMMARY_MARKER}\n{line}", truncated) is None


@pytest.mark.parametrize("truncated", [False, True])
@pytest.mark.parametrize("line", [
    "====TEXT====", "- ===TEXT===", "1. ===TEXT===", "==text==", "== Text ==", "===TEXT====", "본문 ===TEXT=== 뒤", "==\u200bTEXT\ufeff=="])
def test_a16_unrecognized_text_marker_is_not_stored_as_the_description(line, truncated):
    """나눌 곳을 알아보지 못한 답을 저장하면 옮긴 글까지 설명으로 굳는다"""
    assert it.clean_image_answer(f"{it.SUMMARY_MARKER}\n표다.\n\n{line}\nRevenue | 57\nEPS", truncated) is None
    assert it.clean_image_answer(f"{it.SUMMARY_MARKER} 표다. {line} Revenue", truncated) is None                 # 한 줄에 다 쓴 답
    # 글 표시 줄을 찾은 답에는 걸지 않는다
    assert it.clean_image_answer(answer_of(f"표다. {line} 뒤", "글\n끝"), truncated)["description"] == f"표다. {line} 뒤"


def test_a16_marker_like_letters_are_looked_for_before_cutting():
    assert it.clean_image_answer(f"{it.SUMMARY_MARKER}\n표다. " + "가" * 800 + " ====TEXT==== Revenue") is None


@pytest.mark.parametrize("letters", ["=TEXT=", "==TEXTS==", "== TEXT", "TEXT ==", "TEXT:"])
def test_a16_other_letters_stay_in_the_description(letters):
    """한 줄인 설명 안의 비슷한 글자는 가려내지 않는다"""
    assert it.clean_image_answer(f"{it.SUMMARY_MARKER}\n표다. {letters} 끝") == {"description": f"표다. {letters} 끝", "text": ""}


@pytest.mark.parametrize("truncated", [False, True])
@pytest.mark.parametrize("body", ["", "\n", "\n \n\t", "\nNONE", "\n**NONE**", " NONE"])
def test_a16_summary_marker_alone_is_not_stored(body, truncated):
    """형식을 다 쓰지 않은 답은 로고로 볼 근거가 없다. 두 표시 줄이 모두 있으면 빈 항목이다 (test_a13_what_is_left_is_stored)"""
    assert it.clean_image_answer(f"{it.SUMMARY_MARKER}{body}", truncated) is None
    assert it.clean_image_answer(f"{it.SUMMARY_MARKER}{body}\n{it.TEXT_MARKER}") == {"description": "", "text": ""}


@pytest.mark.parametrize("unit", ["#", "*", "_", "`", " ", "=", "\u200b", ":", "# ", "*_", "= ", "=*", "=="])
def test_a19_long_decoration_lines_are_plain_text(unit):
    """긴 꾸밈 줄은 표시 줄도 NONE 도 아니고, 그 부분의 글로 정상 처리된다"""
    line = (unit * 20_000)[:20_000] + "x"
    assert it.clean_image_answer(line) is None
    assert it.clean_image_answer(f"{it.SUMMARY_MARKER}\n표다.\n{line}\n{it.TEXT_MARKER}\n글") == {"description": "표다.", "text": "글"}
    assert it.clean_image_answer(answer_of("설명", f"글\n{line}\n끝")) == {"description": "설명", "text": "글"}
    short = line[-1000:]
    assert it.clean_image_answer(answer_of("설명", f"글\n{short}\n끝"))["text"] == f"글\n{short}\n끝"


@pytest.mark.parametrize("none", ["**NONE**", "`NONE`", "NONE.", "**None.**", "**NONE**.", "__none__", "# NONE", "\u200bNONE", "\ufeff**NONE**"])
def test_a17_decorated_none(none):
    """답 전체든 한 부분 전체든 꾸밈에 싸인 NONE 은 NONE 이다"""
    assert it.clean_image_answer(none) == it.clean_image_answer(none, truncated=True) == {"description": "", "text": ""}
    assert it.clean_image_answer(answer_of("서버 랙 사진이다.", none)) == {"description": "서버 랙 사진이다.", "text": ""}
    assert it.clean_image_answer(answer_of(none, "Revenue")) == {"description": "", "text": "Revenue"}
    text = f"Discount\n{none}\nRevenue"
    assert it.clean_image_answer(answer_of("설명", text))["text"] == text      # 다른 글이 있으면 그대로


@pytest.mark.parametrize("answer", [
    answer_of("", "가" * 4001), answer_of("NONE", "가" * 4001), answer_of("가" * 801, ""), answer_of("가" * 801, "가" * 4001),
    f"{it.SUMMARY_MARKER}\n{'가' * 801}"])
def test_a18_nothing_left_after_the_length_limits_is_not_stored(answer):
    """잘리지 않은 답도 글자 수 상한 때문에 남는 것이 없으면, 빈 항목(로고)으로 굳지 않게 저장하지 않는다"""
    assert it.clean_image_answer(answer) is None


def test_a18_one_part_left_after_the_length_limits_is_stored():
    assert it.clean_image_answer(answer_of("가" * 801, "Revenue")) == {"description": "", "text": "Revenue"}
    assert it.clean_image_answer(answer_of("표다.", "가" * 4001)) == {"description": "표다.", "text": ""}


@pytest.mark.parametrize("truncated", [False, True])
@pytest.mark.parametrize("again", [answer_of("설명", "글\n끝"), f"**===Summary===** 설명\n## {it.TEXT_MARKER}: 글\n끝"])
def test_a20_repeated_answer_is_not_stored(again, truncated):
    """옮긴 글 안에 설명 표시 줄과 그 뒤의 글 표시 줄이 또 있으면 답을 되풀이한 것이다"""
    assert it.clean_image_answer(f"{answer_of()}\n{again}", truncated) is None
    assert it.clean_image_answer(f"{it.SUMMARY_MARKER}\n{it.TEXT_MARKER}\n\n{again}", truncated) is None      # 빈 표시 줄 두 개 뒤에 진짜 답
    assert it.clean_image_answer(f"{it.SUMMARY_MARKER}\n설명\n{it.TEXT_MARKER} {again}", truncated) is None    # 표시 줄에 붙은 줄부터 본다


@pytest.mark.parametrize("text", [
    "## ===SUMMARY===\n본문", "=== TEXT ===\nline 1", "=== TEXT ===\n로그\n=== SUMMARY ===\n3 passed", "=== SUMMARY ===\n본문 === TEXT === 뒤"])
def test_a20_markers_printed_in_the_photo_are_kept(text):
    """둘 중 하나만 있거나 순서가 반대면 사진에 찍힌 글일 수 있다"""
    assert it.clean_image_answer(answer_of("터미널 화면이다.", text)) == {"description": "터미널 화면이다.", "text": text}


@pytest.mark.parametrize("summary_line, text_line", [
    (f"{it.SUMMARY_MARKER}: 표다.", f"{it.TEXT_MARKER}: Revenue"), (f"{it.SUMMARY_MARKER}:표다.", f"{it.TEXT_MARKER}：Revenue"),
    (f"{it.SUMMARY_MARKER}:\n표다.", f"{it.TEXT_MARKER}：\nRevenue"), (f"**{it.SUMMARY_MARKER}:** 표다.", f"**{it.TEXT_MARKER}**: Revenue"),
    (f"**{it.SUMMARY_MARKER}：**\n표다.", f"## `{it.TEXT_MARKER}`：\nRevenue"), (f"## {it.SUMMARY_MARKER}: ##\n표다.", f"=== text ===:\u200b\nRevenue")])
def test_a21_colon_right_after_the_marker_belongs_to_it(summary_line, text_line):
    assert it.clean_image_answer(f"{summary_line}\n\n{text_line}") == {"description": "표다.", "text": "Revenue"}


def test_a21_only_one_colon_is_removed():
    assert it.clean_image_answer(f"{it.SUMMARY_MARKER}:: 표다.\n{it.TEXT_MARKER} : Revenue") == {"description": ": 표다.", "text": ": Revenue"}
    assert it.clean_image_answer(f"{it.SUMMARY_MARKER}:\n:표다.\n{it.TEXT_MARKER}:\n: Revenue") == {"description": ":표다.", "text": ": Revenue"}
    # 쌍점만 있는 줄에는 붙은 글이 없다
    assert it.clean_image_answer(f"{it.SUMMARY_MARKER}:\n{it.TEXT_MARKER}:") == {"description": "", "text": ""}
    assert it.clean_image_answer(f"{it.SUMMARY_MARKER}:") is None


def test_a22_zero_width_blanks_around_a_part_are_removed():
    """폭 없는 공백(U+200B)과 BOM(U+FEFF)도 앞뒤에서는 공백이다. 글 가운데의 것은 그대로 둔다"""
    answer = answer_of("\u200b 표\u200b다.\ufeff\n \u200b", "\ufeff\u3000\u200bA\u200b | 1\n\ufeff\nB\n\u200b\n ")
    assert it.clean_image_answer(answer) == {"description": "표\u200b다.", "text": "A\u200b | 1\n\ufeff\nB"}
    # 잘라 낸 뒤의 끝에서도 뗀다
    assert it.clean_image_answer(answer_of("표다.", "A | 1\n\u200b\nB"), truncated=True) == {"description": "표다.", "text": "A | 1"}
    assert it.clean_image_answer(answer_of("첫 줄\u200b\n" + "가" * 800))["description"] == "첫 줄"


@pytest.mark.parametrize("blank", ["\u200b", "\ufeff", " \u200b\n\ufeff "])
def test_a22_parts_of_zero_width_blanks_are_empty(blank):
    answer = f"{it.SUMMARY_MARKER}\n{blank}\n{it.TEXT_MARKER}\n{blank}"
    assert it.clean_image_answer(answer) == {"description": "", "text": ""}
    assert it.clean_image_answer(answer, truncated=True) is None
    assert it.clean_image_answer(f"{it.SUMMARY_MARKER}\n{blank}") is None
    assert it.clean_image_answer(answer_of(blank, "Revenue")) == {"description": "", "text": "Revenue"}


# ============================================================
# 저장 형식 (V)
# ============================================================

URLS = [photo("A"), photo("B"), photo("C")]


def test_v1_items_follow_the_order_of_image_urls():
    stored = [item("C"), item("A", "", "")]
    result = it.valid_image_texts(stored, URLS)
    assert result == [item("A", "", ""), item("C")]
    assert [list(entry) for entry in result] == [["url", "description", "text"]] * 2
    assert all(entry is not original for entry in result for original in stored)      # 복사본이다


@pytest.mark.parametrize("value", [None, "글", 3, {}, {"url": photo("A")}, [], [None, "글", ["url"]]])
def test_v2_values_that_are_not_item_lists(value):
    assert it.valid_image_texts(value, URLS) == []


@pytest.mark.parametrize("broken", [
    {"url": photo("A"), "text": "예전 형식"}, {"url": photo("A"), "description": "설명"}, {"description": "설명", "text": "글"},
    item("A", None), item("A", "설명", None), item("A", "설명", ["글"]), {**item("A"), "url": None}, {**item("A"), "url": ["x"]},
    item("Z")])
def test_v2_only_the_broken_item_is_dropped(broken):
    assert it.valid_image_texts([broken, item("B")], URLS) == [item("B")]


def test_v2_extra_keys_are_dropped():
    assert it.valid_image_texts([{"text": "글", "extra": 1, "url": photo("A"), "description": "설명"}], URLS) == [item("A")]


@pytest.mark.parametrize("image_urls", [None, "x", {}, [], [None, 3, ["x"], {}]])
def test_v2_unusable_image_urls(image_urls):
    assert it.valid_image_texts([item("A")], image_urls) == []


def test_v3_first_of_duplicate_items_wins():
    assert it.valid_image_texts([item("A", "앞"), item("A", "뒤")], URLS + [photo("A")]) == [item("A", "앞")]
    # 앞의 것이 형식에 맞지 않으면 쓸 수 있는 것 중 앞의 것
    assert it.valid_image_texts([item("A", None), item("A", "뒤")], URLS) == [item("A", "뒤")]


def test_v4_carry_over_copies_valid_items():
    post, candidate = make_post(1, "AB"), make_post(1, "AB", image_texts=[item("B"), "깨진 항목", item("A", "", "")])
    it.carry_over_image_texts(post, candidate)
    assert post["image_texts"] == [item("A", "", ""), item("B")] and list(post)[-1] == "image_texts"
    post["image_texts"][0]["text"] = "바꿈"
    assert candidate["image_texts"][2] == item("A", "", "")


@pytest.mark.parametrize("candidate", [None, {}, make_post(1, "A"), make_post(1, "A", image_texts=None),
                                       make_post(1, "A", image_texts=[]), make_post(1, "Z", image_texts=[item("Z")])])
def test_v4_no_key_without_items(candidate):
    post = make_post(1, "A")
    it.carry_over_image_texts(post, candidate)
    assert post == make_post(1, "A")


@pytest.mark.parametrize("value", [[item("A", "지금 값")], None, "글", []])
def test_v5_existing_key_is_left_alone(value):
    post = {"image_texts": value, **make_post(1, "A")}
    it.carry_over_image_texts(post, make_post(1, "A", image_texts=[item("A", "누적 값")]))
    assert post["image_texts"] is value and list(post)[0] == "image_texts"
    it.carry_over_image_texts(post, post)       # 저장된 글 자신을 후보로 넘기는 경로 (과거 글 보완)
    assert post["image_texts"] is value and list(post)[0] == "image_texts"


def test_v6_carry_over_ignores_the_text_and_keeps_shared_photos():
    post = make_post(1, "BC")
    it.carry_over_image_texts(post, {**make_post(1, "AB", image_texts=[item("A"), item("B")]), "text": "고치기 전 원문"})
    assert post == make_post(1, "BC", image_texts=[item("B")])


# ============================================================
# 판독기 (R)
# ============================================================

class FakeModel:
    """
    가짜 내려받기와 read_image. 사진 데이터에 URL 을 넣어 두어 read_image 가 어느 사진인지 안다.
    answers: 사진 이름 -> 답 (None 은 실패, 예외면 올린다, 함수면 불러서 쓴다). 없으면 "{이름} 설명" / "{이름} 글"
    downloads: 사진 이름 -> 예외
    """

    def __init__(self, answers=None, downloads=None):
        self.answers = answers or {}
        self.downloads = downloads or {}
        self.lock = threading.Lock()
        self.downloaded, self.read, self.usages, self.clients, self.mime_types = [], [], [], [], []

    @staticmethod
    def name_of(url):
        return url.removeprefix(it.IMAGE_URL_PREFIX).partition("?")[0]

    def download(self, url):
        name = self.name_of(url)
        with self.lock:
            self.downloaded.append(name)
        error = self.downloads.get(name)
        if error is not None:
            raise error
        return it.DownloadedImage(url.encode(), "image/png")

    def read_image(self, image_bytes, mime_type, usage, client):
        name = self.name_of(image_bytes.decode())
        with self.lock:
            self.read.append(name)
            self.usages.append(usage)
            self.clients.append(client)
            self.mime_types.append(mime_type)
        assert type(usage) is Counter and not usage     # 사진마다 새 Counter
        usage.update(calls=1, requests=1)
        answer = self.answers.get(name, answer_of(f"{name} 설명", f"{name} 글"))
        if callable(answer):
            answer = answer(name, usage)
        if isinstance(answer, Exception):
            raise answer
        if answer is not None:
            usage["succeeded"] += 1
        return answer

    def reader(self, **options) -> it.ImageTextReader:
        return it.ImageTextReader(self.read_image, download=self.download, **options)


def read_item(name) -> dict:
    return item(name, f"{name} 설명", f"{name} 글")


class LogWatch(logging.Handler):
    """모듈의 로그를 받아, 어떤 글자가 든 줄이 나올 때까지 다른 스레드가 기다릴 수 있게 한다"""

    def __init__(self):
        super().__init__()
        self.changed = threading.Condition()
        self.lines = []

    def emit(self, record):
        with self.changed:
            self.lines.append(record.getMessage())
            self.changed.notify_all()

    def wait_for(self, text):
        with self.changed:
            assert self.changed.wait_for(lambda: any(text in line for line in self.lines), WAIT_LIMIT), f"로그가 나오지 않음: {text}"


@pytest.fixture
def log_watch():
    watch = LogWatch()
    it.logger.addHandler(watch)
    yield watch
    it.logger.removeHandler(watch)


@pytest.fixture(autouse=True)
def _no_worker_left_behind():
    """fill_posts 가 돌아온 뒤 작업 스레드가 남지 않는다 (모든 판독기 테스트에서 본다)"""
    yield
    assert [thread.name for thread in threading.enumerate() if thread.name.startswith("tweet_image_text")] == []


def test_r1_one_photo():
    model, post = FakeModel(), make_post(1, "A", translated_text="번역")
    client = object()
    assert model.reader().fill_posts([post], client) == 1
    assert post == make_post(1, "A", translated_text="번역", image_texts=[read_item("A")])
    assert list(post) == ["url", "id", "text", "image_urls", "translated_text", "image_texts"]
    assert (model.downloaded, model.read, model.mime_types) == (["A"], ["A"], ["image/png"])
    assert model.clients == [client]


def test_r2_items_follow_image_urls_even_if_finished_in_reverse(log_watch):
    def after(name):
        def answer(own_name, usage):
            log_watch.wait_for(photo(name))      # 부른 스레드가 그 사진의 결과를 받은 뒤에 답한다
            return answer_of(f"{own_name} 설명", f"{own_name} 글")
        return answer

    model, post = FakeModel({"A": after("B"), "B": after("C")}), make_post(1, "ABC")
    assert model.reader(max_workers=3).fill_posts([post]) == 1
    assert [line.partition(photo(name))[1] != "" for line, name in zip(log_watch.lines, "CBA")] == [True] * 3
    assert post["image_texts"] == [read_item(name) for name in "ABC"]


def test_r3_none_is_stored_as_an_empty_item():
    post = make_post(1, "A")
    assert FakeModel({"A": "NONE"}).reader().fill_posts([post]) == 1
    assert post["image_texts"] == [item("A", "", "")]
    assert list(post["image_texts"][0]) == ["url", "description", "text"]


def test_r4_only_the_first_four_photos():
    model, post = FakeModel(), make_post(1, "ABCDEF")
    reader = model.reader()
    assert reader.fill_posts([post]) == 1
    assert sorted(model.read) == list("ABCD")
    assert post["image_texts"] == [read_item(name) for name in "ABCD"]
    assert reader.counts[it.DEFER_POST] == 2
    # 앞의 4장을 읽은 글은 다음 실행에서 더 읽지 않는다
    assert model.reader().fill_posts([post]) == 0 and len(model.read) == 4


def test_r4_photo_over_the_limit_that_another_post_reads():
    """글당 상한을 넘은 사진도 다른 글에서 읽었으면 함께 넣고, 미룬 것으로 세지 않는다"""
    posts = [make_post(1, "ABCDEF"), make_post(2, "E")]
    model = FakeModel()
    reader = model.reader()
    assert reader.fill_posts(posts) == 2
    assert sorted(model.read) == list("ABCDE")
    assert posts[0]["image_texts"] == [read_item(name) for name in "ABCDE"]
    assert reader.counts[it.DEFER_POST] == 1


@pytest.mark.parametrize("image_urls", [[], None, photo("A"), {"url": photo("A")}, [None, 3, [photo("A")], {}]])
def test_r5_posts_without_usable_photos(image_urls):
    model, post = FakeModel(), {**make_post(1, ""), "image_urls": image_urls}
    reader = model.reader()
    assert reader.fill_posts([post, {"url": "사진 키가 없는 글"}]) == 0
    assert model.downloaded == [] and "image_texts" not in post
    assert reader.post_count == 0


def test_r5_only_the_broken_values_are_skipped():
    model, post = FakeModel(), {**make_post(1, ""), "image_urls": [None, photo("A"), 3, photo("B"), {}, photo("C"), photo("D")]}
    assert model.reader().fill_posts([post]) == 1
    assert post["image_texts"] == [read_item(name) for name in "ABCD"]     # 건너뛴 값은 4장에 세지 않는다


def test_r6_same_photo_is_read_once():
    posts = [make_post(1, "AAB"), make_post(2, "BC"), make_post(1, "AAB")]     # 마지막은 같은 실행에 다시 나온 글
    model = FakeModel()
    assert model.reader().fill_posts(posts) == 3
    assert sorted(model.downloaded) == sorted(model.read) == list("ABC")
    assert posts[0]["image_texts"] == posts[2]["image_texts"] == [read_item("A"), read_item("B")]
    assert posts[1]["image_texts"] == [read_item("B"), read_item("C")]
    posts[0]["image_texts"][1]["text"] = "바꿈"
    assert posts[1]["image_texts"][0] == posts[2]["image_texts"][1] == read_item("B")      # 글끼리 같은 dict 를 나눠 쓰지 않는다


def test_r6_post_that_already_has_the_photo_is_untouched():
    """다른 글 때문에 다시 읽은 사진이라도 이미 항목이 있는 글은 바꾸지 않고, 늘어난 글로 세지 않는다"""
    stored = {"image_texts": [item("A", "이미", "있음")], **make_post(1, "A")}
    posts = [copy.deepcopy(stored), make_post(2, "A")]
    assert FakeModel().reader().fill_posts(posts) == 1
    assert posts == [stored, make_post(2, "A", image_texts=[read_item("A")])] and list(posts[0]) == list(stored)


def test_r7_nothing_to_read_starts_no_thread(monkeypatch):
    def no_pool(*args, **kwargs):
        raise AssertionError("스레드 풀을 만들었다")

    monkeypatch.setattr(it, "ThreadPoolExecutor", no_pool)
    posts = [make_post(1, "AB", image_texts=[item("B"), item("A")]), make_post(2, "")]
    before = copy.deepcopy(posts)
    model = FakeModel()
    assert model.reader().fill_posts(posts) == 0
    assert model.downloaded == [] and posts == before


def test_r8_only_missing_photos_are_read():
    post = {"image_texts": [item("B", "이미", "있음")], **make_post(1, "ABC")}
    model = FakeModel()
    assert model.reader().fill_posts([post]) == 1
    assert sorted(model.read) == ["A", "C"]
    assert post["image_texts"] == [read_item("A"), item("B", "이미", "있음"), read_item("C")]
    assert list(post)[-1] == "image_texts"


def test_r9_stored_empty_items_are_not_read_again():
    model = FakeModel()
    assert model.reader().fill_posts([make_post(1, "AB", image_texts=[item("A", "", ""), item("B", "설명", "")])]) == 0
    assert model.downloaded == []


@pytest.mark.parametrize("answer, kind", [
    (None, it.FAIL_GEMINI), ("I cannot help with this.", it.FAIL_FORMAT), ("  ", it.FAIL_FORMAT),
    (answer_of("", "가" * 4001), it.FAIL_FORMAT), (answer_of(text="같은 줄\n" * 20), it.FAIL_REJECTED)])
def test_r10_unreadable_answers_leave_no_item(caplog, answer, kind):
    model, post = FakeModel({"A": answer}), make_post(1, "AB")
    reader = model.reader()
    assert reader.fill_posts([post]) == 1
    assert post["image_texts"] == [read_item("B")]
    assert {name: count for name, count in reader.counts.items() if count} == {kind: 1, it.READ_BOTH: 1}
    [warning] = logs(caplog, "WARNING")
    assert warning.startswith(f"[사진 읽기 실패] {kind}") and warning.endswith(f": {photo('A')} (https://x.com/user/status/1)")


def test_r10_truncated_answer_is_cut_per_photo():
    """답이 잘렸는지는 그 사진의 usage 로 안다. 다른 사진에 번지지 않는다"""
    def truncated(name, usage):
        usage["cut"] += 1
        return answer_of("설명", "첫 줄\n끊긴 줄")

    model, posts = FakeModel({"A": truncated, "B": answer_of("설명", "첫 줄\n둘째 줄")}), [make_post(1, "AB")]
    reader = model.reader()
    assert reader.fill_posts(posts) == 1
    assert posts[0]["image_texts"] == [item("A", "설명", "첫 줄"), item("B", "설명", "첫 줄\n둘째 줄")]
    assert reader.usage == Counter(calls=2, requests=2, succeeded=2, cut=1)


def test_r10_truncated_answer_with_nothing_left_is_read_again(caplog):
    def cut_early(name, usage):
        usage["cut"] += 1
        return f"{it.SUMMARY_MARKER}\n끝나지 않은 문장"

    model, post = FakeModel({"A": cut_early}), make_post(1, "A")
    reader = model.reader()
    assert reader.fill_posts([post]) == 0
    assert post == make_post(1, "A")
    assert {name: count for name, count in reader.counts.items() if count} == {it.FAIL_FORMAT: 1}
    assert reader.usage["cut"] == 1
    assert logs(caplog, "WARNING") == [
        f"[사진 읽기 실패] 형식 어긋남(잘려서 남는 것이 없음): {photo('A')} (https://x.com/user/status/1)"]
    # 다음 배치가 다시 읽는다
    model.answers.clear()
    assert model.reader().fill_posts([post]) == 1
    assert model.read == ["A", "A"] and post["image_texts"] == [read_item("A")]


def test_r11_failed_download_is_not_sent_to_the_model(caplog):
    model, post = FakeModel(downloads={"A": it.ImageDownloadError("http_404")}), make_post(1, "AB")
    reader = model.reader()
    assert reader.fill_posts([post]) == 1
    assert model.read == ["B"] and post["image_texts"] == [read_item("B")]
    assert reader.counts[it.FAIL_DOWNLOAD] == 1
    assert logs(caplog, "WARNING") == [f"[사진 읽기 실패] 내려받기(http_404): {photo('A')} (https://x.com/user/status/1)"]


@pytest.mark.parametrize("old_value", ["없음", None, "예전 글", [{"url": photo("A"), "text": "예전 형식"}]])
def test_r12_post_without_any_read_photo_is_untouched(old_value):
    post = make_post(1, "AB")
    if old_value != "없음":
        post = {"image_texts": old_value, **post}
    before = copy.deepcopy(post)
    assert FakeModel({"A": None, "B": None}).reader().fill_posts([post]) == 0
    assert post == before and list(post) == list(before)


@pytest.mark.parametrize("old_value", [None, "예전 글", [{"url": photo("A"), "text": "예전 형식"}]])
def test_r12_broken_stored_value_is_replaced_when_a_photo_is_read(old_value):
    post = {"image_texts": old_value, **make_post(1, "AB")}
    assert FakeModel({"B": None}).reader().fill_posts([post]) == 1
    assert post["image_texts"] == [read_item("A")] and list(post)[-1] == "image_texts"


def test_r13_time_limit_stops_new_photos_but_keeps_started_ones(caplog):
    clock = FakeClock()

    def pass_the_limit():
        clock.now += 90

    # 두 장이 모두 시작한 뒤에 상한이 지난다
    both_started = threading.Barrier(2, action=pass_the_limit, timeout=WAIT_LIMIT)

    def held(name, usage):
        both_started.wait()
        return answer_of(f"{name} 설명", f"{name} 글")

    model, posts = FakeModel({name: held for name in "ABCDE"}), [make_post(1, "ABC"), make_post(2, "DE")]
    reader = model.reader(max_workers=2, clock=clock)
    assert reader.fill_posts(posts) == 1
    assert sorted(model.downloaded) == ["A", "B"]
    assert posts == [make_post(1, "ABC", image_texts=[read_item("A"), read_item("B")]), make_post(2, "DE")]
    assert reader.counts[it.DEFER_TIME] == 3 and reader.elapsed_seconds == 90
    assert logs(caplog, "WARNING") == ["[사진 읽기] 시간 상한(90초)이 지나 남은 사진 3장은 이번에 읽지 않습니다."]


def test_r13_photos_start_until_just_before_the_limit():
    clock = FakeClock()

    def spend(seconds):
        def answer(name, usage):
            clock.now += seconds
            return answer_of()
        return answer

    model = FakeModel({"A": spend(89.9), "B": spend(0.1)})
    reader = model.reader(max_workers=1, clock=clock)
    reader.fill_posts([make_post(1, "ABC")])
    assert model.read == ["A", "B"] and reader.counts[it.DEFER_TIME] == 1


def test_r14_photos_over_the_run_limit_are_deferred(caplog):
    posts = [make_post(number, [f"{number}-{index}" for index in range(4)]) for number in range(38)]      # 152장
    model = FakeModel()
    reader = model.reader()
    assert reader.fill_posts(posts) == 38
    assert len(model.downloaded) == len(set(model.downloaded)) == 150
    assert len(posts[-1]["image_texts"]) == 2                                   # 뒤의 글부터 밀린다
    assert reader.counts[it.DEFER_RUN] == 2 and reader.counts[it.READ_BOTH] == 150
    assert logs(caplog, "WARNING") == ["[사진 읽기] 실행 한 번의 장수 상한(150장)을 넘은 사진 2장은 이번에 읽지 않습니다."]
    # 다음 실행이 밀린 사진만 읽는다
    assert model.reader().fill_posts(posts) == 1
    assert model.downloaded[150:] == ["37-2", "37-3"] or model.downloaded[150:] == ["37-3", "37-2"]


def test_r14_run_limit_boundary(caplog):
    posts = [make_post(number, [f"{number}-{index}" for index in range(3)]) for number in range(50)]      # 150장
    reader = FakeModel().reader()
    assert reader.fill_posts(posts) == 50
    assert reader.counts[it.DEFER_RUN] == 0 and logs(caplog, "WARNING") == []


FAILURES = {"download": {"downloads": it.ImageDownloadError("timeout")}, "gemini": {"answers": None},
            "format": {"answers": "Sorry"}, "rejected": {"answers": answer_of(text="x\n" * 20)}}


def make_model(kinds) -> FakeModel:
    """사진 순번(0부터)마다의 결과. "ok" 와 "none" 은 성공"""
    model = FakeModel()
    for index, kind in enumerate(kinds):
        for target, value in FAILURES.get(kind, {"answers": "NONE"} if kind == "none" else {}).items():
            getattr(model, target)[f"P{index}"] = value
    return model


def posts_for(count) -> list:
    return [make_post(index, [f"P{index}"]) for index in range(count)]


@pytest.mark.parametrize("kinds", [["download"] * 10, ["gemini"] * 10, ["format"] * 10, ["rejected"] * 10,
                                   ["ok"] + ["download", "gemini", "format"] * 3])
def test_r15_six_failures_in_a_row_stop_the_rest(caplog, kinds):
    model = make_model(kinds)
    reader = model.reader(max_workers=1)
    reader.fill_posts(posts_for(10))
    started = 6 + kinds.count("ok")
    assert model.downloaded == [f"P{index}" for index in range(started)]
    assert reader.counts[it.DEFER_FAILURES] == 10 - started
    stops = [line for line in logs(caplog, "WARNING") if not line.startswith("[사진 읽기 실패]")]
    assert stops == [f"[사진 읽기] 6번 잇달아 실패해 남은 사진 {10 - started}장은 이번에 읽지 않습니다."]


@pytest.mark.parametrize("success", ["ok", "none"])
def test_r15_a_success_in_between_starts_the_count_again(success):
    kinds = ["download"] * 5 + [success] + ["gemini"] * 5 + [success] + ["ok"]
    model = make_model(kinds)
    reader = model.reader(max_workers=1)
    reader.fill_posts(posts_for(len(kinds)))
    assert len(model.downloaded) == len(kinds) and reader.counts[it.DEFER_FAILURES] == 0


def model_with_downloads(reasons) -> FakeModel:
    """사진 순번마다의 내려받기 실패 사유. None 은 읽히는 사진"""
    return FakeModel(downloads={f"P{index}": it.ImageDownloadError(reason) for index, reason in enumerate(reasons) if reason})


@pytest.mark.parametrize("max_workers", [1, 6])
@pytest.mark.parametrize("reason", ["http_404", "http_410", "too_large", "not_allowed_url"])
def test_r15_failures_of_the_photo_itself_do_not_stop_the_rest(caplog, reason, max_workers):
    """앞쪽의 여섯 장이 지워진 사진이어도 뒤의 사진을 모두 읽는다. 집계와 로그에는 그대로 남는다"""
    model, posts = model_with_downloads([reason] * 6 + [None] * 10), posts_for(16)
    reader = model.reader(max_workers=max_workers)
    assert reader.fill_posts(posts) == 10
    assert [post.get("image_texts") for post in posts] == [None] * 6 + [[read_item(f"P{index}")] for index in range(6, 16)]
    assert (reader.counts[it.FAIL_DOWNLOAD], reader.counts[it.DEFER_FAILURES]) == (6, 0)
    assert sorted(logs(caplog, "WARNING")) == [
        f"[사진 읽기 실패] 내려받기({reason}): {photo(f'P{index}')} (https://x.com/user/status/{index})" for index in range(6)]


@pytest.mark.parametrize("reason", ["timeout", "connection", "http_403", "http_429", "http_500", "http_302", "unsupported_type", "empty_body"])
def test_r15_other_download_failures_still_stop_the_rest(reason):
    model = model_with_downloads([reason] * 6 + [None] * 4)
    reader = model.reader(max_workers=1)
    assert reader.fill_posts(posts_for(10)) == 0
    assert len(model.downloaded) == 6 and reader.counts[it.DEFER_FAILURES] == 4


def test_r15_failures_of_the_photo_itself_do_not_restart_the_count():
    """세던 수를 늘리지도, 0 으로 되돌리지도 않는다"""
    model = model_with_downloads(["timeout"] * 5 + ["http_404", "timeout"] + [None] * 3)
    reader = model.reader(max_workers=1)
    assert reader.fill_posts(posts_for(10)) == 0
    assert len(model.downloaded) == 7 and reader.counts[it.DEFER_FAILURES] == 3
    model = model_with_downloads(["timeout"] * 5 + ["http_404"] * 3 + [None] * 2)
    reader = model.reader(max_workers=1)
    assert reader.fill_posts(posts_for(10)) == 2 and reader.counts[it.DEFER_FAILURES] == 0


def test_r15_started_photos_are_finished_after_the_stop(log_watch):
    """여섯 번 실패해 멈춘 때에 이미 시작한 사진은 끝까지 읽어 넣는다. 미룬 사진은 읽지 않는다"""
    def held(name, usage):
        log_watch.wait_for("잇달아 실패해")
        return answer_of("늦은 설명", "늦은 글")

    model = make_model(["ok"] + ["gemini"] * 10)
    model.answers["P0"] = held
    posts = posts_for(11)
    reader = model.reader(max_workers=2)
    assert reader.fill_posts(posts) == 1
    assert sorted(model.read) == [f"P{index}" for index in range(7)]
    assert posts[0]["image_texts"] == [item("P0", "늦은 설명", "늦은 글")]
    assert reader.counts[it.DEFER_FAILURES] == 4


def test_r15_no_stop_warning_when_nothing_is_left(caplog):
    model = make_model(["gemini"] * 6)
    reader = model.reader(max_workers=1)
    assert reader.fill_posts(posts_for(6)) == 0
    assert all(line.startswith("[사진 읽기 실패]") for line in logs(caplog, "WARNING"))
    assert reader.counts[it.FAIL_GEMINI] == 6 and reader.counts[it.DEFER_FAILURES] == 0


def test_r16_unexpected_errors_drop_only_that_photo(caplog, monkeypatch):
    real_fix = tweet_term_fix.fix_text

    def broken_fix(value, source, terms):
        if value == "C 설명":
            raise ZeroDivisionError("정리 오류")
        return real_fix(value, source, terms)

    monkeypatch.setattr(tweet_term_fix, "fix_text", broken_fix)
    model = FakeModel({"B": KeyError("모델 오류")}, {"A": ValueError("받기 오류")})
    post = make_post(1, "ABCD")
    reader = model.reader(terms=RAPIDUS_TERMS)
    assert reader.fill_posts([post]) == 1
    assert post["image_texts"] == [read_item("D")]
    # 난 단계의 실패로 센다. 모델에 요청한 사용량은 그대로 더한다
    assert [reader.counts[kind] for kind in (it.FAIL_DOWNLOAD, it.FAIL_GEMINI, it.FAIL_FORMAT, it.READ_BOTH)] == [1, 1, 1, 1]
    assert reader.usage["calls"] == 3
    errors = sorted(logs(caplog, "ERROR"))
    assert len(errors) == 3 and all(line.startswith("[사진 읽기 실패] ") for line in errors)
    assert any("내려받기" in line and photo("A") in line and "ValueError: 받기 오류" in line for line in errors)
    assert all(record.exc_info for record in caplog.records if record.levelname == "ERROR")


def test_r16_config_error_is_raised_after_the_others_are_stored(log_watch):
    config_error = GeminiConfigError("설정 오류")

    def held(name, usage):
        log_watch.wait_for("설정 오류")
        return answer_of(f"{name} 설명", f"{name} 글")

    model, posts = FakeModel({"A": config_error, "B": held}), [make_post(1, "ABCD"), make_post(2, "E")]
    reader = model.reader(max_workers=2)
    with pytest.raises(GeminiConfigError) as caught:
        reader.fill_posts(posts)
    assert caught.value is config_error
    assert sorted(model.downloaded) == ["A", "B"]                    # 그 뒤에 시작한 사진은 없다
    assert posts == [make_post(1, "ABCD", image_texts=[read_item("B")]), make_post(2, "E")]


def test_r17_exactly_max_workers_run_at_once():
    lock, running, most = threading.Lock(), [0], [0]
    all_running = threading.Barrier(6, timeout=WAIT_LIMIT)            # 여섯 장이 함께 돌지 않으면 깨진다

    def held(name, usage):
        with lock:
            running[0] += 1
            most[0] = max(most[0], running[0])
        all_running.wait()
        with lock:
            running[0] -= 1
        return answer_of()

    names = [f"P{index}" for index in range(18)]
    model = FakeModel({name: held for name in names})
    reader = model.reader()
    assert reader.fill_posts(posts_for(18)) == 18
    assert most == [6] and reader.counts[it.READ_BOTH] == 18


def test_r18_posts_change_only_after_all_work_in_the_calling_thread():
    writers = set()

    class WatchedPost(dict):
        def __setitem__(self, key, value):
            writers.add(threading.get_ident())
            super().__setitem__(key, value)

        def pop(self, *args):
            writers.add(threading.get_ident())
            return super().pop(*args)

    posts = [WatchedPost(make_post(1, "AB", image_texts=[item("B")])), WatchedPost(make_post(2, "CD"))]
    before = json.dumps(posts)
    seen = []

    def look(name, usage):
        seen.append(json.dumps(posts))
        return answer_of()

    model = FakeModel({name: look for name in "ABCD"})
    assert model.reader(max_workers=1).fill_posts(posts) == 2         # 한 장씩: 뒤의 작업은 앞의 결과가 나온 뒤에 돈다
    assert seen == [before] * 3
    assert writers == {threading.get_ident()}


def test_r19_summary_counts_every_photo_once(caplog, monkeypatch):
    monkeypatch.setattr(it, "IMAGE_TEXT_MAX_IMAGES_PER_RUN", 10)
    caplog.set_level("INFO")
    clock = FakeClock()

    def truncated(name, usage):
        usage.update(requests=2, cut=1)      # 다시 시도한 요청 포함 3회, 잘림
        clock.now += 12.34
        return answer_of("설명", "첫 줄\n끊긴 줄")

    def last_in_time(name, usage):
        clock.now += 80
        return answer_of()

    model = FakeModel(
        {"A": truncated, "B": "NONE", "C": answer_of("설명", ""), "D": answer_of("", "글"), "F": None, "G": "Sorry",
         "H": answer_of(text="x\n" * 20), "I": last_in_time}, {"E": it.ImageDownloadError("http_403")})
    posts = [make_post(1, "ABCDXY"),                                  # X, Y: 글당 상한
             make_post(2, "EFGH"), make_post(3, "IJ"),                # J: 시간 상한
             make_post(4, "KLM"),                                     # 장수 상한
             make_post(5, "Z", image_texts=[item("Z")]), make_post(6, "")]
    reader = model.reader(model_name="fake-model", max_workers=1, clock=clock)
    assert reader.fill_posts(posts) == 2
    caplog.clear()
    reader.log_summary()
    assert [(record.levelname, record.getMessage()) for record in caplog.records] == [("INFO", line) for line in (
        "Tweet 사진 읽기 집계 - 사진 있는 글: 5건 (읽을 사진이 없던 글 1건)",
        "Tweet 사진 읽기 집계 - 읽은 사진: 5장 (설명·글 2 · 설명만 1 · 글만 1 · 저장할 것 없음 1)",
        "Tweet 사진 읽기 집계 - 읽지 못한 사진: 4장 (내려받기 1 · Gemini 1 · 형식 어긋남 1 · 답 버림 1)",
        "Tweet 사진 읽기 집계 - 미룬 사진: 6장 (시간 상한 1 · 장수 상한 3 · 잇단 실패 0 · 글당 상한 2)",
        "[사진 읽기 사용] fake-model - 8건 · 성공 7건 · 잘림 1건 · API 요청 10회 · 내려받기 0.0MB · 걸린 시간 92.3초 (동시 1장)")]


def test_r19_summary_download_size_and_failure_stop(caplog):
    caplog.set_level("INFO")
    reader = it.ImageTextReader(lambda *args: None, download=lambda url: it.DownloadedImage(b"x" * 262_144, "image/png"), max_workers=1)
    assert reader.fill_posts(posts_for(8)) == 0
    caplog.clear()
    reader.log_summary()
    lines = logs(caplog)
    assert lines[2].endswith("6장 (내려받기 0 · Gemini 6 · 형식 어긋남 0 · 답 버림 0)")
    assert lines[3].endswith("2장 (시간 상한 0 · 장수 상한 0 · 잇단 실패 2 · 글당 상한 0)")
    assert "내려받기 1.5MB" in lines[4]


def test_r19_summary_is_logged_even_if_nothing_was_read(caplog):
    caplog.set_level("INFO")
    reader = FakeModel().reader(model_name="m")
    assert reader.fill_posts([]) == 0
    reader.log_summary()
    assert len(logs(caplog)) == 5
    assert logs(caplog)[4] == "[사진 읽기 사용] m - 0건 · 성공 0건 · 잘림 0건 · API 요청 0회 · 내려받기 0.0MB · 걸린 시간 0.0초 (동시 6장)"


def test_r19_photo_logs(caplog):
    caplog.set_level("INFO")
    model = FakeModel({"A": answer_of("라피다스(ラピダス)다.", "ラピダス"), "B": "NONE", "C": answer_of("설명", "")})
    model.reader(terms=RAPIDUS_TERMS, max_workers=1).fill_posts([make_post(1, "ABC")])
    where = "(https://x.com/user/status/1)"
    assert logs(caplog) == [
        f"[사진 읽기] 저장 (설명 12자 · 글 4자 · 용어 교정: 라피다스(ラピダス)다. → 라피더스(ラピダス)다.): {photo('A')} {where}",
        f"[사진 읽기] 저장 (저장할 것 없음): {photo('B')} {where}",
        f"[사진 읽기] 저장 (설명 2자 · 글 0자): {photo('C')} {where}"]


@pytest.fixture
def reader_env(monkeypatch):
    def set_value(value):
        if value is None:
            monkeypatch.delenv("TWEET_IMAGE_TEXT", raising=False)
        else:
            monkeypatch.setenv("TWEET_IMAGE_TEXT", value)
    return set_value


@pytest.mark.parametrize("value", [None, "", "  ", "on", " ON "])
def test_r20_reader_is_built_by_default(reader_env, caplog, value):
    reader_env(value)
    model = FakeModel({"A": answer_of("라피다스(ラピダス)다.", "ラピダス")})
    reader = it.build_image_reader(model.read_image, "fake-model")
    assert isinstance(reader, it.ImageTextReader) and logs(caplog, "WARNING") == []
    assert (reader.model_name, reader.max_workers, reader.time_budget) == ("fake-model", 6, 90.0)
    assert reader._download is it.download_image and reader._read_image == model.read_image
    # 용어 목록을 읽어 넘겼다
    reader._download = model.download
    post = make_post(1, "A")
    reader.fill_posts([post])
    assert post["image_texts"] == [item("A", "라피더스(ラピダス)다.", "ラピダス")]


@pytest.mark.parametrize("value", ["off", " OFF "])
def test_r20_off(reader_env, caplog, value):
    reader_env(value)
    assert it.build_image_reader(lambda *args: None) is None
    assert logs(caplog, "WARNING") == []


@pytest.mark.parametrize("value", ["of", "check", "0", "false"])
def test_r20_unknown_value_turns_it_off_with_a_warning(reader_env, caplog, value):
    reader_env(value)
    assert it.build_image_reader(lambda *args: None) is None
    [warning] = logs(caplog, "WARNING")
    assert "TWEET_IMAGE_TEXT" in warning and repr(value) in warning


@pytest.mark.parametrize("error", [FileNotFoundError("없음"), ValueError("형식 오류"), json.JSONDecodeError("깨짐", "", 0)])
def test_r20_reader_works_without_the_term_list(reader_env, caplog, monkeypatch, error):
    def fail():
        raise error

    reader_env("on")
    monkeypatch.setattr(tweet_term_fix, "load_terms", fail)
    model = FakeModel({"A": answer_of("라피다스(ラピダス)다.", "ラピダス")})
    reader = it.build_image_reader(model.read_image)
    [warning] = logs(caplog, "WARNING")
    assert "용어 목록을 읽지 못해" in warning and type(error).__name__ in warning
    reader._download = model.download
    post = make_post(1, "A")
    reader.fill_posts([post])
    assert post["image_texts"] == [item("A", "라피다스(ラピダス)다.", "ラピダス")]


# ============================================================
# 독립 검증(단계 4)에서 더한 테스트 — 이름의 v52_N 은 개발 계획서(F2-3) 5.2 의 항목 번호
# ============================================================

def run_with_limit(function):
    """function 을 다른 스레드에서 돌린다. 교착이면 pytest 가 멈추는 대신 실패한다. :return: (스레드, 결과 dict)"""
    outcome = {}

    def run():
        try:
            outcome["value"] = function()
        except BaseException as e:
            outcome["error"] = e

    thread = threading.Thread(target=run, name="caller", daemon=True)
    thread.start()
    return thread, outcome


def finished(thread, outcome) -> dict:
    thread.join(WAIT_LIMIT)
    assert not thread.is_alive(), "fill_posts 가 돌아오지 않는다"
    return outcome


def test_v52_3_html_page_with_status_200_is_not_sent_to_the_model(caplog):
    """차단 안내 화면(200, text/html)은 실제 download_image 에서 걸러지고 모델에 보내지 않는다. 그 글에는 키가 없다"""
    pages = {photo("A"): FakeResponse(content_type="text/html; charset=utf-8", chunks=[b"<html>blocked</html>"]), photo("B"): FakeResponse()}
    sent = []
    reader = it.ImageTextReader(lambda data, *rest: sent.append(data) or answer_of(), max_workers=1,
                                download=lambda url: it.download_image(url, get=lambda url, **options: pages[url]))
    posts = [make_post(1, "A"), make_post(2, "B")]
    assert reader.fill_posts(posts) == 1
    assert sent == [b"abc"] and posts == [make_post(1, "A"), make_post(2, "B", image_texts=[item("B")])]
    assert logs(caplog, "WARNING") == [f"[사진 읽기 실패] 내려받기(unsupported_type): {photo('A')} (https://x.com/user/status/1)"]


def test_v52_4_fill_posts_waits_for_the_slow_photo(log_watch):
    """작업 하나가 오래 걸리면 나머지가 모두 끝난 뒤에도 돌아오지 않고, 글도 그때까지 바뀌지 않는다"""
    release = threading.Event()

    def slow(name, usage):
        assert release.wait(WAIT_LIMIT)
        return answer_of(f"{name} 설명", f"{name} 글")

    names = [f"P{index}" for index in range(10)]
    posts, model = [make_post(index, [name]) for index, name in enumerate(names)], FakeModel({"P0": slow})
    before = copy.deepcopy(posts)
    thread, outcome = run_with_limit(lambda: model.reader(max_workers=3).fill_posts(posts))
    for name in names[1:]:
        log_watch.wait_for(photo(name))        # 나머지 아홉 장의 결과는 부른 스레드가 이미 받았다
    assert thread.is_alive() and posts == before
    release.set()
    assert finished(thread, outcome) == {"value": 10}
    assert [post["image_texts"] for post in posts] == [[read_item(name)] for name in names]


def test_v52_4_worst_case_time_is_within_150_seconds():
    """상한 직전에 시작한 사진이 내려받기 15초와 모델 호출 45초를 다 써도 150초 안에 돌아온다"""
    clock = FakeClock()

    def spend(seconds):
        clock.now += seconds

    def slow_get(url, **options):
        spend(5)                                                     # 연결 5초, 그 뒤 1초에 한 바이트씩 오다가 9초째에 끝난다
        return FakeResponse(chunks=[b"x"] * 8, on_read=lambda: spend(1))

    def read_image(data, mime_type, usage, client):
        spend(89.9 if data == b"first" else 45)
        return answer_of()

    def download(url):
        return it.DownloadedImage(b"first", "image/jpeg") if url == photo("A") else it.download_image(url, get=slow_get, clock=clock)

    post = make_post(1, "ABC")
    reader = it.ImageTextReader(read_image, download=download, max_workers=1, clock=clock)
    assert reader.fill_posts([post]) == 1
    assert [entry["url"] for entry in post["image_texts"]] == [photo("A"), photo("B")]
    assert reader.counts[it.DEFER_TIME] == 1
    assert reader.elapsed_seconds == pytest.approx(89.9 + 5 + 9 + 45) and reader.elapsed_seconds <= 150


def test_threads_never_touch_posts_or_counts():
    """집계(counts·usage)와 글은 fill_posts 를 부른 스레드만 고친다"""
    writers = set()

    class WatchedCounter(Counter):
        def __setitem__(self, key, value):
            writers.add(threading.current_thread().name)
            super().__setitem__(key, value)

    model = FakeModel({"B": None, "D": "Sorry"}, {"C": it.ImageDownloadError("timeout")})
    reader = model.reader(max_workers=3)
    reader.counts, reader.usage = WatchedCounter(), WatchedCounter()
    thread, outcome = run_with_limit(lambda: reader.fill_posts([make_post(1, "ABCD"), make_post(2, "EF")]))
    assert finished(thread, outcome) == {"value": 2}
    assert writers == {"caller"}
    assert {kind: count for kind, count in reader.counts.items() if count} == {
        it.READ_BOTH: 3, it.FAIL_GEMINI: 1, it.FAIL_FORMAT: 1, it.FAIL_DOWNLOAD: 1}


def test_every_photo_is_counted_exactly_once_under_load(monkeypatch):
    """성공·실패 다섯 가지가 섞인 150장을 여섯 스레드로 읽어도 빠지거나 두 번 센 사진, 뒤바뀐 답이 없다"""
    monkeypatch.setattr(it, "IMAGE_TEXT_MAX_CONSECUTIVE_FAILURES", 1000)       # 끝나는 순서에 따라 멈추지 않게
    kinds = ["ok", "download", "none", "gemini", "ok", "format", "rejected"]
    kinds = [kinds[index % 7] for index in range(150)]
    model = make_model(kinds)
    posts = [make_post(number, [f"P{index}" for index in range(number * 3, number * 3 + 3)]) for number in range(50)]
    reader = model.reader()
    thread, outcome = run_with_limit(lambda: reader.fill_posts(posts))
    changed = finished(thread, outcome)["value"]
    expected = [[read_item(f"P{index}") if kinds[index] == "ok" else item(f"P{index}", "", "")
                 for index in range(number * 3, number * 3 + 3) if kinds[index] in ("ok", "none")] for number in range(50)]
    assert [post.get("image_texts", []) for post in posts] == expected and changed == sum(bool(items) for items in expected)
    assert sorted(model.downloaded) == sorted(f"P{index}" for index in range(150))
    assert {kind: count for kind, count in reader.counts.items() if count} == {
        it.READ_BOTH: kinds.count("ok"), it.READ_NOTHING: kinds.count("none"), it.FAIL_DOWNLOAD: kinds.count("download"),
        it.FAIL_GEMINI: kinds.count("gemini"), it.FAIL_FORMAT: kinds.count("format"), it.FAIL_REJECTED: kinds.count("rejected")}


@pytest.mark.parametrize("order", ["config_first", "unexpected_first"])
def test_config_error_with_other_errors_does_not_hang(log_watch, order):
    """설정 오류가 여러 장에서 나고 다른 예외가 섞여도 멈추지 않고, 먼저 끝난 설정 오류가 올라온다"""
    first, second = GeminiConfigError("첫째"), GeminiConfigError("둘째")
    errors = {"config_first": [first, second, KeyError("x")], "unexpected_first": [KeyError("x"), first, second]}[order]
    started = threading.Barrier(3, timeout=WAIT_LIMIT)

    def fail_after(previous, error):
        def answer(name, usage):
            started.wait()                              # 세 장이 모두 시작한 뒤에 A, B, C 차례로 실패한다
            if previous:
                log_watch.wait_for(photo(previous))
            return error
        return answer

    def after_all_failures(name, usage):                # D 가 먼저 끝나면 E 도 시작하므로 붙잡아 둔다
        log_watch.wait_for(photo("C"))
        return answer_of()

    model = FakeModel({name: fail_after(previous, error) for name, previous, error in zip("ABC", [None, "A", "B"], errors)})
    model.answers["D"] = after_all_failures
    reader = model.reader(max_workers=3)
    outcome = finished(*run_with_limit(lambda: reader.fill_posts([make_post(1, "ABC"), make_post(2, "DE")])))
    assert outcome == {"error": first}
    started_after_unexpected = ["D"] if order == "unexpected_first" else []       # 설정 오류가 나기 전에 난 자리에는 다음 사진이 들어간다
    assert sorted(model.downloaded) == ["A", "B", "C", *started_after_unexpected]
    assert reader.counts[it.FAIL_GEMINI] == 3 and reader.counts[it.DEFER_FAILURES] == 2 - len(started_after_unexpected)


def test_failure_to_start_a_thread_does_not_hang(monkeypatch):
    """스레드를 더 만들 수 없는 장비에서도 멈추지 않고 예외로 끝난다 (main 이 받아 ERROR 를 남기고 계속한다)"""
    real_start, started, release = threading.Thread.start, [], threading.Event()

    def start(thread):
        if thread.name.startswith("tweet_image_text"):
            if started:
                release.set()
                raise RuntimeError("can't start new thread")
            started.append(thread.name)
        real_start(thread)

    monkeypatch.setattr(threading.Thread, "start", start)

    def held(name, usage):
        assert release.wait(WAIT_LIMIT)       # 첫 스레드가 쉬고 있으면 둘째 스레드를 만들지 않으므로 붙잡아 둔다
        return answer_of()

    posts = [make_post(1, "AB")]
    thread, outcome = run_with_limit(lambda: FakeModel({"A": held}).reader().fill_posts(posts))
    assert isinstance(finished(thread, outcome).get("error"), RuntimeError)
    assert posts == [make_post(1, "AB")]


def test_stored_shapes_seen_in_production_twenty_photos_and_jpg_urls():
    """운영 저장분에 있는 모양: 한 글에 사진 20장, 확장자 꼴 URL. 앞의 4장만 읽고 이튿날 다시 나온 글은 읽지 않는다"""
    urls = [f"https://pbs.twimg.com/media/G{index}.jpg?name=large" if index % 2 else photo(f"G{index}") for index in range(20)]
    first_day = {"url": "https://x.com/u/status/1", "text": "원문", "image_urls": list(urls), "translated_text": "번역"}
    model = FakeModel()
    reader = model.reader()
    assert reader.fill_posts([first_day]) == 1
    assert [entry["url"] for entry in first_day["image_texts"]] == urls[:4]
    assert (len(model.read), reader.counts[it.DEFER_POST]) == (4, 16)

    next_day = {"url": "https://x.com/u/status/1", "text": "고친 원문", "image_urls": list(urls)}
    it.carry_over_image_texts(next_day, json.loads(json.dumps(first_day)))
    assert next_day["image_texts"] == first_day["image_texts"]
    reader = model.reader()
    assert reader.fill_posts([next_day]) == 0 and len(model.read) == 4
    assert (reader.post_count, reader.settled_post_count) == (1, 1)


# --- 지적 5건을 고친 뒤(3e3d21f)의 재검증에서 더한 테스트 ---

@pytest.mark.parametrize("max_workers", [1, 6])
def test_only_photos_of_their_own_fault_never_stop_the_run(max_workers):
    """세지 않는 실패만 150장이면 끝까지 시도하고 모두 내려받기 실패로 센다. 모델은 부르지 않는다"""
    model = model_with_downloads([["http_404", "http_410", "too_large", "not_allowed_url"][index % 4] for index in range(150)])
    posts = posts_for(150)
    reader = model.reader(max_workers=max_workers)
    assert reader.fill_posts(posts) == 0 and posts == posts_for(150)
    assert (len(model.downloaded), model.read) == (150, [])
    assert {kind: count for kind, count in reader.counts.items() if count} == {it.FAIL_DOWNLOAD: 150}


@pytest.mark.parametrize("seed", range(20))
def test_stop_follows_the_order_of_finishing(log_watch, seed):
    """동시 6장에서 끝나는 순서가 섞여도, 끝난 순서대로 센 잇단 실패(그 사진만의 실패는 건너뜀)가 6이 된 때에만 멈춘다"""
    choose = random.Random(seed)
    kinds = choose.choices(["ok", "http_404", "timeout", "gemini"], [seed % 3, 2, 3, 2], k=60)
    model = FakeModel({f"P{index}": None for index, kind in enumerate(kinds) if kind == "gemini"},
                      {f"P{index}": it.ImageDownloadError(kind) for index, kind in enumerate(kinds) if kind in ("http_404", "timeout")})
    reader = model.reader()
    outcome = finished(*run_with_limit(lambda: reader.fill_posts(posts_for(60))))
    assert "error" not in outcome

    order = [int(line.partition("/media/P")[2].partition("?")[0]) for line in log_watch.lines if "/media/P" in line]
    in_row, stopped_after = 0, None
    for position, index in enumerate(order, 1):
        in_row = 0 if kinds[index] == "ok" else in_row + (kinds[index] != "http_404")
        if in_row == 6:
            stopped_after = position
            break
    if stopped_after is None:
        assert len(order) == 60 and reader.counts[it.DEFER_FAILURES] == 0
    else:
        # 멈춘 때에 이미 시작한 사진(많아야 5장)만 더 끝난다
        assert len(order) == min(stopped_after + 5, 60) and reader.counts[it.DEFER_FAILURES] == 60 - len(order)


@pytest.mark.parametrize("truncated", [False, True])
def test_only_two_shapes_become_an_empty_item(truncated):
    """빈 항목이 되는 것은 답 전체가 NONE 이거나, 끊기지 않은 답에 두 표시 줄이 모두 있고 두 부분이 다 빈 경우뿐이다"""
    empty = {"description": "", "text": ""}
    nothing = ["", "\n", "\n \t\n", " NONE", "\nNONE", "\n**NONE.**", " ##", "\n\n`none`\n"]
    for summary in (it.SUMMARY_MARKER, f"**{it.SUMMARY_MARKER}**", "=== summary ==="):
        for first in nothing:
            assert it.clean_image_answer(f"{summary}{first}", truncated) is None
            for text in (it.TEXT_MARKER, f"## {it.TEXT_MARKER}"):
                for second in nothing:
                    assert it.clean_image_answer(f"{summary}{first}\n{text}{second}", truncated) == (None if truncated else empty)
    assert it.clean_image_answer("**NONE**", truncated) == empty
    assert it.clean_image_answer("NONE NONE", truncated) is None


# --- 보완분(4278ece)의 재검증에서 더한 테스트 ---

LOOKALIKE_LINES = [
    ": 57", "：57", ":", "=== RESULTS ===", "===END===", "====TEXT====", "==TEXT==", "=== SUMMARY ===", "- ===TEXT===", "본문 ===TEXT===", "=== TEXT", "TEXT:",
    "TEXT part:", "** bold **", "# 제목", "| a | b |", "a\u200bb", "", " ", "\u200b", "NONE | 3", "$57.0B", "===", "```", "> quote", "*"]


@pytest.mark.parametrize("summary_line, text_line", [
    (it.SUMMARY_MARKER, it.TEXT_MARKER), (f"**{it.SUMMARY_MARKER}:**", f"## {it.TEXT_MARKER}："), ("=== Summary ===:", "**=== text ===**")])
def test_answers_with_both_markers_keep_every_character(summary_line, text_line):
    """두 표시 줄이 있는 답은 여러 줄인 설명, 표시와 비슷한 줄, 쌍점으로 시작하는 줄이 있어도 버리거나 바꾸지 않는다"""
    choose = random.Random(3)
    outer = " \n\u200b"        # 이 줄들의 앞뒤에 올 수 있는 공백
    for _ in range(500):
        description = ["표다."] + [choose.choice(LOOKALIKE_LINES) for _ in range(choose.randint(0, 3))]
        text = [choose.choice(LOOKALIKE_LINES) for _ in range(choose.randint(0, 8))] + ["끝"]
        answer = "\n".join([summary_line, *description, "", text_line, *text])
        assert it.clean_image_answer(answer) == {"description": "\n".join(description).strip(outer), "text": "\n".join(text).strip(outer)}, answer


def test_only_one_colon_after_the_closing_decoration_belongs_to_the_marker():
    """닫는 꾸밈 뒤의 쌍점은 하나만 표시 줄의 것이고, 둘째부터는 답의 글자다"""
    assert it.clean_image_answer("**===SUMMARY===**:: 표다.\n**===TEXT===**:: Revenue") == {"description": ": 표다.", "text": ": Revenue"}
