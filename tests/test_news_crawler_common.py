"""
뉴스 크롤러 공통 모듈(news_crawler_common) 테스트.
네트워크에 닿지 않는다: requests.get 과 time.sleep 은 대역이고, 실제 UserAgent 는 설치된 패키지 안의 자료만 읽는다.
"""
import os
import site

from unittest.mock import MagicMock, PropertyMock, call

import pytest
import requests
from bs4 import BeautifulSoup
from fake_useragent import UserAgent

# Add project root to the Python path
src_path = os.path.dirname(__file__)
pjt_home_path = os.path.join(src_path, os.pardir)
pjt_home_path = os.path.abspath(pjt_home_path)
site.addsitedir(pjt_home_path)

from src.services import news_crawler_common as common
from src.services import news_crawler_zdnet
from src.services.news_crawler_etnews import NewsCrawlerEtnews
from src.services.news_crawler_thelec import ThelecNewsCrawler
from src.services.news_crawler_zdnet import NewsCrawler_ZDNet

# Constants
URL = "http://fake.url/page"
HEADERS = {'User-Agent': 'test-user-agent'}
DESKTOP_UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.3 Safari/605.1.15"
# 플랫폼은 데스크톱(Macintosh)인데 모바일 화면을 받는 값
MOBILE_UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) CriOS/135 Mobile/15E148 Safari/604.1"

# --- Fixtures / Helpers ---

@pytest.fixture(autouse=True)
def mock_sleep(mocker):
    """재시도 대기(time.sleep)로 테스트가 느려지지 않도록 목 처리한다."""
    return mocker.patch('src.services.news_crawler_common.time.sleep')

@pytest.fixture(autouse=True)
def session_get_to_requests_get(mocker):
    """ZDNet 크롤러의 세션 요청을 requests.get 으로 넘겨, 테스트가 건 requests.get 대역이 같은 인자로 불리게 한다."""
    mocker.patch('requests.Session.get', lambda self, url, **kwargs: requests.get(url, **kwargs))

@pytest.fixture
def mock_get(mocker):
    """requests.get 대역"""
    return mocker.patch('src.services.news_crawler_common.requests.get')

def make_response(status_code: int) -> requests.Response:
    """상태 코드만 채운 진짜 Response. raise_for_status() 가 실제 규칙대로 HTTPError 를 낸다."""
    response = requests.Response()
    response.status_code = status_code
    response.url = URL
    return response

def make_http_error(status_code: int) -> requests.exceptions.HTTPError:
    """상태 코드 응답이 붙은 HTTPError"""
    return requests.exceptions.HTTPError(f"{status_code} Error", response=make_response(status_code))

def make_user_agent(*values):
    """random 을 읽을 때마다 values 를 차례로 돌려주는 UserAgent 대역과, 읽은 횟수를 세는 PropertyMock"""
    ua = MagicMock()
    random_property = PropertyMock(side_effect=list(values))
    type(ua).random = random_property
    return ua, random_property

# --- 상수 값 ---

def test_common_constants_match_plan():
    """요청·User-Agent 설정 값은 계획서 3.1 의 값이다 (다른 테스트가 상수를 상수 자신과 견주는 것을 보완)."""
    assert common.UA_PLATFORMS == ("desktop",)
    assert common.MOBILE_UA_PATTERN.pattern == r"Mobile|Android|iPhone|iPad|iPod|Tablet"
    assert common.MAX_UA_DRAWS == 5
    assert common.FALLBACK_USER_AGENT == ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                                          "(KHTML, like Gecko) Chrome/135.0.0.0 Safari/537.36")
    assert common.REQUEST_TIMEOUT_SEC == 10
    assert common.MAX_REQUEST_ATTEMPTS == 3
    assert common.RETRY_BACKOFF_SEC == 2
    assert common.RETRY_STATUS_CODES == (429, 500, 502, 503, 504)
    assert common.MAX_CONSECUTIVE_FAILURES == 3
    assert common.BLOCK_TAGS == {'p', 'div', 'blockquote', 'h1', 'h2', 'h3', 'h4', 'h5', 'h6', 'li', 'ul', 'ol',
                                 'table', 'tr', 'td', 'th', 'section', 'article', 'dl', 'dt', 'dd', 'pre', 'br', 'hr'}

# --- K-1: build_headers ---

def test_build_headers():
    """User-Agent 는 받은 값이고 Accept-Encoding 은 없으며 나머지 키는 그대로다."""
    headers = common.build_headers("UA-X")

    assert 'Accept-Encoding' not in headers
    assert headers == {
        'User-Agent': 'UA-X',
        'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,*/*;q=0.8',
        'Accept-Language': 'ko-KR,ko;q=0.8,en-US;q=0.5,en;q=0.3',
        'Connection': 'keep-alive',
        'Upgrade-Insecure-Requests': '1',
        'Cache-Control': 'no-cache',
        'Pragma': 'no-cache',
    }

# --- K-2: get_with_retry ---

def test_get_with_retry_success_on_first_attempt(mock_get, mock_sleep):
    """첫 시도가 성공하면 한 번만 요청하고 쉬지 않는다."""
    response = make_response(200)
    mock_get.return_value = response

    assert common.get_with_retry(URL, HEADERS) is response

    mock_get.assert_called_once_with(URL, headers=HEADERS, timeout=10)
    mock_sleep.assert_not_called()

def test_get_with_retry_retries_after_timeout(mock_get, mock_sleep):
    """타임아웃 뒤 재시도가 성공하면 그 응답을 돌려준다. 재시도도 같은 헤더로 한다."""
    response = make_response(200)
    mock_get.side_effect = [requests.exceptions.ReadTimeout("read timed out"), response]

    assert common.get_with_retry(URL, HEADERS) is response

    assert mock_get.call_args_list == [call(URL, headers=HEADERS, timeout=10)] * 2
    mock_sleep.assert_called_once_with(2)

def test_get_with_retry_raises_last_connection_error(mock_get, mock_sleep):
    """연결 오류가 최대 시도 횟수만큼 이어지면 마지막 예외를 그대로 올린다."""
    errors = [requests.exceptions.ConnectionError(f"refused {i}") for i in range(3)]
    mock_get.side_effect = errors

    with pytest.raises(requests.exceptions.ConnectionError) as exc_info:
        common.get_with_retry(URL, HEADERS)

    assert exc_info.value is errors[-1]
    assert mock_get.call_count == 3
    assert mock_sleep.call_args_list == [call(2), call(4)]

@pytest.mark.parametrize("status_code", [403, 404])
def test_get_with_retry_does_not_retry_other_http_error(mock_get, mock_sleep, status_code):
    """재시도 대상이 아닌 HTTP 오류는 바로 올린다."""
    mock_get.return_value = make_response(status_code)

    with pytest.raises(requests.exceptions.HTTPError) as exc_info:
        common.get_with_retry(URL, HEADERS)

    assert exc_info.value.response.status_code == status_code
    mock_get.assert_called_once()
    mock_sleep.assert_not_called()

def test_get_with_retry_uses_given_timeout(mock_get):
    """timeout 을 주면 그 값으로 요청한다."""
    mock_get.return_value = make_response(200)

    common.get_with_retry(URL, HEADERS, timeout=15)

    mock_get.assert_called_once_with(URL, headers=HEADERS, timeout=15)

@pytest.mark.parametrize("status_code", [429, 500, 502, 503, 504])
def test_get_with_retry_retries_after_retry_status(mock_get, mock_sleep, status_code):
    """429·5xx 응답 뒤 200 이 오면 200 응답을 돌려준다."""
    ok_response = make_response(200)
    mock_get.side_effect = [make_response(status_code), ok_response]

    assert common.get_with_retry(URL, HEADERS) is ok_response

    assert mock_get.call_count == 2
    mock_sleep.assert_called_once_with(2)

@pytest.mark.parametrize("status_code", [429, 500, 502, 503, 504])
def test_get_with_retry_raises_http_error_when_retry_status_continues(mock_get, mock_sleep, status_code):
    """429·5xx 가 최대 시도 횟수만큼 이어지면 HTTPError 를 올린다. 그 예외는 재시도 대상 실패로 판별된다."""
    responses = [make_response(status_code) for _ in range(3)]
    mock_get.side_effect = responses

    with pytest.raises(requests.exceptions.HTTPError) as exc_info:
        common.get_with_retry(URL, HEADERS)

    assert mock_get.call_count == 3
    assert mock_sleep.call_args_list == [call(2), call(4)]
    assert exc_info.value.response is responses[-1]
    assert common.is_retryable_failure(exc_info.value) is True

def test_get_with_retry_does_not_retry_when_status_code_is_not_int(mock_get, mock_sleep):
    """status_code 가 정수가 아닌 대역 응답(기존 ZDNet 테스트의 형태)의 HTTPError 는 재시도하지 않는다."""
    response = MagicMock()
    response.raise_for_status.side_effect = requests.exceptions.HTTPError("404 Client Error")
    mock_get.return_value = response

    with pytest.raises(requests.exceptions.HTTPError):
        common.get_with_retry(URL, HEADERS)

    mock_get.assert_called_once()
    mock_sleep.assert_not_called()

def test_get_with_retry_succeeds_on_last_attempt(mock_get, mock_sleep):
    """마지막(세 번째) 시도에서 성공해도 응답을 돌려준다. 예외 실패와 상태 코드 실패가 섞여도 횟수를 함께 센다."""
    ok_response = make_response(200)
    mock_get.side_effect = [requests.exceptions.ReadTimeout("read timed out"), make_response(503), ok_response]

    assert common.get_with_retry(URL, HEADERS) is ok_response

    assert mock_get.call_count == 3
    assert mock_sleep.call_args_list == [call(2), call(4)]

@pytest.mark.parametrize("outcomes, expected_exc", [
    ((requests.exceptions.ReadTimeout("t"), requests.exceptions.ConnectionError("c"), 503),
     requests.exceptions.HTTPError),
    ((503, 503, requests.exceptions.ReadTimeout("t")), requests.exceptions.ReadTimeout),
    ((503, requests.exceptions.ReadTimeout("t"), requests.exceptions.ConnectionError("c")),
     requests.exceptions.ConnectionError),
    ((requests.exceptions.ConnectionError("c"), 429, 404), requests.exceptions.HTTPError),
], ids=["ends_with_status", "ends_with_timeout", "ends_with_connection_error", "ends_with_404"])
def test_get_with_retry_raises_exception_of_last_attempt(mock_get, mock_sleep, outcomes, expected_exc):
    """실패 종류가 섞이면 마지막 시도의 예외가 올라온다."""
    mock_get.side_effect = [make_response(o) if isinstance(o, int) else o for o in outcomes]

    with pytest.raises(expected_exc) as exc_info:
        common.get_with_retry(URL, HEADERS)

    assert type(exc_info.value) is expected_exc
    if isinstance(outcomes[-1], int):
        assert exc_info.value.response.status_code == outcomes[-1]
    else:
        assert exc_info.value is outcomes[-1]
    assert mock_get.call_count == 3
    assert mock_sleep.call_args_list == [call(2), call(4)]

@pytest.mark.parametrize("status_code", [400, 401, 408, 410, 501, 505])
def test_get_with_retry_does_not_retry_status_outside_list(mock_get, mock_sleep, status_code):
    """RETRY_STATUS_CODES 에 없는 4xx·5xx 는 한 번만 요청한다."""
    mock_get.return_value = make_response(status_code)

    with pytest.raises(requests.exceptions.HTTPError):
        common.get_with_retry(URL, HEADERS)

    mock_get.assert_called_once()
    mock_sleep.assert_not_called()

@pytest.mark.parametrize("error", [
    requests.exceptions.TooManyRedirects("too many redirects"),
    requests.exceptions.InvalidURL("invalid url"),
    ValueError("unexpected"),
], ids=["too_many_redirects", "invalid_url", "value_error"])
def test_get_with_retry_does_not_retry_other_exceptions(mock_get, mock_sleep, error):
    """타임아웃·연결 오류가 아닌 예외는 재시도 없이 그대로 올라온다."""
    mock_get.side_effect = error

    with pytest.raises(type(error)) as exc_info:
        common.get_with_retry(URL, HEADERS)

    assert exc_info.value is error
    mock_get.assert_called_once()
    mock_sleep.assert_not_called()

def test_get_with_retry_ignores_retry_after_header(mock_get, mock_sleep):
    """Retry-After 헤더는 보지 않고 정해진 시간만 쉰다."""
    limited = make_response(429)
    limited.headers['Retry-After'] = '120'
    mock_get.side_effect = [limited, make_response(200)]

    common.get_with_retry(URL, HEADERS)

    mock_sleep.assert_called_once_with(2)

def test_get_with_retry_sends_same_header_values_on_every_attempt(mock_get):
    """재시도 사이에 헤더 dict 의 내용이 바뀌지 않는다 (보낼 때의 값을 복사해 견준다)."""
    headers = common.build_headers("UA-X")
    sent = []
    outcomes = iter([make_response(503), requests.exceptions.ConnectionError("c"), make_response(200)])

    def fake_get(url, headers, timeout):
        sent.append(dict(headers))
        outcome = next(outcomes)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    mock_get.side_effect = fake_get

    common.get_with_retry(URL, headers)

    assert sent == [common.build_headers("UA-X")] * 3
    assert headers == common.build_headers("UA-X")

# get_with_retry 의 session 인자: 보내는 곳만 다르고 재시도 방식은 같다

@pytest.fixture(params=["requests.get", "session.get"])
def sender(request, mock_get):
    """(응답을 정할 대역, 불리면 안 되는 대역, get_with_retry 에 더할 인자). 같은 테스트를 두 경로로 돌린다."""
    session = MagicMock(spec=requests.Session)
    if request.param == "session.get":
        return session.get, mock_get, {"session": session}
    return mock_get, session.get, {}

@pytest.mark.parametrize("timeout_args, expected_timeout", [({}, 10), ({"timeout": 15}, 15)], ids=["default", "given"])
def test_sender_receives_same_arguments(sender, mock_sleep, timeout_args, expected_timeout):
    """session 이 있으면 session.get, 없으면 requests.get 만 같은 인자로 한 번 부른다."""
    send, unused, session_args = sender
    response = make_response(200)
    send.return_value = response

    assert common.get_with_retry(URL, HEADERS, **timeout_args, **session_args) is response

    send.assert_called_once_with(URL, headers=HEADERS, timeout=expected_timeout)
    unused.assert_not_called()
    mock_sleep.assert_not_called()

@pytest.mark.parametrize("failure", [
    requests.exceptions.ReadTimeout("read timed out"), requests.exceptions.ConnectTimeout("connect timed out"),
    requests.exceptions.ConnectionError("connection refused"), 429, 500, 502, 503, 504,
], ids=["read_timeout", "connect_timeout", "connection_error", "429", "500", "502", "503", "504"])
def test_sender_retries_and_raises_last_failure(sender, mock_sleep, failure):
    """재시도 대상이 이어지면 같은 곳으로 3번 보내고(대기 2초, 4초) 마지막 예외를 그대로 던진다."""
    send, unused, session_args = sender
    is_status = isinstance(failure, int)
    outcomes = [make_response(failure) if is_status else type(failure)(f"{failure} {i}") for i in range(3)]
    send.side_effect = outcomes

    with pytest.raises(requests.exceptions.HTTPError if is_status else type(failure)) as exc_info:
        common.get_with_retry(URL, HEADERS, **session_args)

    assert (exc_info.value.response if is_status else exc_info.value) is outcomes[-1]
    assert send.call_args_list == [call(URL, headers=HEADERS, timeout=10)] * 3
    assert mock_sleep.call_args_list == [call(2), call(4)]
    unused.assert_not_called()

def test_sender_succeeds_on_last_attempt(sender, mock_sleep):
    """앞의 두 번이 실패해도 세 번째 응답을 돌려준다."""
    send, unused, session_args = sender
    response = make_response(200)
    send.side_effect = [requests.exceptions.ConnectTimeout("connect timed out"), make_response(503), response]

    assert common.get_with_retry(URL, HEADERS, **session_args) is response

    assert mock_sleep.call_args_list == [call(2), call(4)]
    unused.assert_not_called()

@pytest.mark.parametrize("outcome", [404, requests.exceptions.TooManyRedirects("too many redirects")],
                         ids=["404", "too_many_redirects"])
def test_sender_does_not_retry_other_failures(sender, mock_sleep, outcome):
    """재시도 대상이 아닌 실패는 한 번만 보내고 바로 던진다."""
    send, unused, session_args = sender
    is_status = isinstance(outcome, int)
    send.side_effect = [make_response(outcome) if is_status else outcome]

    with pytest.raises(requests.exceptions.HTTPError if is_status else type(outcome)):
        common.get_with_retry(URL, HEADERS, **session_args)

    send.assert_called_once()
    mock_sleep.assert_not_called()
    unused.assert_not_called()

# --- K-3: extract_block_texts ---

@pytest.mark.parametrize("html, expected", [
    ("<div><div><p>가</p><p>나</p></div></div>", ['가', '나']),
    ("<div><p>가<br>나</p></div>", ['가', '나']),
    ("<div>앞<p>가 <b>굵게</b> 나</p>뒤</div>", ['앞', '가 굵게 나', '뒤']),
    ("<p>가\xa0  나\n다</p>", ['가 나 다']),
    ("<div><p> </p><!-- 주석 --><p>가</p></div>", ['가']),
    ("<ul><li>가</li><li>나</li></ul>", ['가', '나']),
    ("<div></div>", []),
], ids=["nested_div", "br", "inline_tag", "whitespace", "blank_and_comment", "list", "empty"])
def test_extract_block_texts(html, expected):
    """블록 경계와 <br> 에서 줄을 나누고 같은 글을 두 번 내지 않는다."""
    container = BeautifulSoup(html, 'html.parser').find()
    assert common.extract_block_texts(container) == expected

@pytest.mark.parametrize("tag", ['p', 'div', 'blockquote', 'h1', 'h2', 'h3', 'h4', 'h5', 'h6', 'li', 'ul', 'ol',
                                 'table', 'tr', 'td', 'th', 'section', 'article', 'dl', 'dt', 'dd', 'pre'])
def test_extract_block_texts_breaks_at_every_block_tag(tag):
    """블록 태그의 앞뒤에서 줄이 나뉜다."""
    container = BeautifulSoup(f"<div>앞<{tag}>가</{tag}>뒤</div>", 'html.parser').find()
    assert common.extract_block_texts(container) == ['앞', '가', '뒤']

@pytest.mark.parametrize("html, expected", [
    ("<div>가<br/>나<hr/>다</div>", ['가', '나', '다']),
    ("<div><!-- 주석만 --></div>", []),
    ("<div>가<!-- 주석 -->나</div>", ['가나']),
    ("<div><div><p> </p><br/></div><p>\xa0</p></div>", []),
    ("<div><span>앞<p>가</p>뒤</span></div>", ['앞', '가', '뒤']),
    ("<div><div>가<p>나</p><div><p>다</p></div>라</div></div>", ['가', '나', '다', '라']),
    ("<div><a href='#'>링크</a>와 <em>강조</em></div>", ['링크와 강조']),
], ids=["br_hr", "comment_only", "comment_inside_text", "empty_nested", "block_inside_inline",
        "nested_with_direct_text", "inline_only"])
def test_extract_block_texts_boundaries(html, expected):
    """중첩·빈 요소·주석·인라인 태그에서도 글이 한 번씩만 나온다."""
    container = BeautifulSoup(html, 'html.parser').find()
    assert common.extract_block_texts(container) == expected

# --- K-4: dedupe_by_url, strip_reporter_suffix ---

def test_dedupe_by_url():
    """같은 URL 은 먼저 나온 항목만 남기고 순서를 지킨다. url 이 없거나 빈 항목은 모두 남긴다."""
    first = {'title': '첫째', 'url': 'http://fake.url/1'}
    second = {'title': '둘째', 'url': 'http://fake.url/2'}
    duplicated = {'title': '첫째 다시', 'url': 'http://fake.url/1'}
    no_url_1 = {'title': '주소 없음 1'}
    no_url_2 = {'title': '주소 없음 2'}
    empty_url_1 = {'title': '빈 주소 1', 'url': ''}
    empty_url_2 = {'title': '빈 주소 2', 'url': ''}

    result = common.dedupe_by_url([first, no_url_1, second, duplicated, empty_url_1, no_url_2, empty_url_2])

    assert result == [first, no_url_1, second, empty_url_1, no_url_2, empty_url_2]

@pytest.mark.parametrize("text, expected", [
    ("문슬예 기자", "문슬예"),
    (" 김윤희기자 ", "김윤희"),
    ("이수환 전문기자", "이수환"),
    ("김동원 기자 외 1명", "김동원"),
    ("김동원 기자 외 12명", "김동원"),
    ("김동원 외 1명", "김동원"),
    ("김동원 기자 외1명", "김동원"),
    ("김외 기자", "김외"),
    ("편집부", "편집부"),
    ("", ""),
])
def test_strip_reporter_suffix(text, expected):
    """앞뒤 공백과 끝의 기자 직함을 뗀다."""
    assert common.strip_reporter_suffix(text) == expected

def test_dedupe_by_url_handles_empty_list_and_none_url():
    """빈 목록은 빈 목록이고, url 이 None 인 항목도 남긴다. 받은 목록은 바꾸지 않는다."""
    assert common.dedupe_by_url([]) == []

    articles = [{'url': None, 'n': 1}, {'url': None, 'n': 2}, {'url': 'u', 'n': 3}, {'url': 'u', 'n': 4}]
    original = list(articles)

    assert common.dedupe_by_url(articles) == original[:3]
    assert articles == original

@pytest.mark.parametrize("text, expected", [
    ("기자", ""),
    ("   ", ""),
    (None, ""),
    ("기자협회 홍길동", "기자협회 홍길동"),
    ("홍기자 기자", "홍기자"),
    ("문슬예 기자\n", "문슬예"),
    ("Jane  Doe 전문기자", "Jane  Doe"),
], ids=["only_suffix", "blank", "none", "suffix_word_in_middle", "strips_once", "trailing_newline",
        "keeps_inner_spaces"])
def test_strip_reporter_suffix_boundaries(text, expected):
    """끝의 "기자" 만 한 번 떼고, 값이 없으면 빈 문자열이다."""
    assert common.strip_reporter_suffix(text) == expected

# --- K-5: FailureGuard ---

def test_failure_guard_blocks_at_third_consecutive_failure():
    """실패가 3번 이어지면 차단되고, 그 뒤에 성공이 들어와도 풀리지 않는다."""
    guard = common.FailureGuard()
    guard.record(False)
    guard.record(False)
    assert guard.blocked is False

    guard.record(False)
    assert guard.blocked is True

    guard.record(True)
    assert guard.blocked is True

def test_failure_guard_success_resets_count():
    """중간에 성공이 들어오면 연속 실패 횟수를 다시 센다."""
    guard = common.FailureGuard()
    for ok in (False, False, True, False, False):
        guard.record(ok)
    assert guard.blocked is False

def test_failure_guard_needs_three_failures_again_after_success():
    """실패 2건 뒤 성공하면 다시 3건이 이어져야 차단된다."""
    guard = common.FailureGuard()
    for ok in (False, False, True, False, False):
        guard.record(ok)
    assert guard.blocked is False

    guard.record(False)
    assert guard.blocked is True

def test_failure_guard_stays_blocked_whatever_follows():
    """한 번 차단되면 성공과 실패가 어떤 순서로 들어와도 풀리지 않는다."""
    guard = common.FailureGuard()
    for _ in range(3):
        guard.record(False)

    for ok in (True, True, False, True, False, False, True):
        guard.record(ok)
        assert guard.blocked is True

@pytest.mark.parametrize("limit", [1, 5])
def test_failure_guard_uses_given_limit(limit):
    """limit 를 주면 그 횟수에서 차단된다."""
    guard = common.FailureGuard(limit=limit)
    for _ in range(limit - 1):
        guard.record(False)
    assert guard.blocked is False

    guard.record(False)
    assert guard.blocked is True

def test_failure_guard_instances_are_independent():
    """크롤러마다 따로 갖는 장치라서 하나가 막혀도 다른 것은 막히지 않는다."""
    blocked, fresh = common.FailureGuard(), common.FailureGuard()
    for _ in range(3):
        blocked.record(False)

    assert blocked.blocked is True
    assert fresh.blocked is False

# --- K-6: pick_desktop_user_agent ---

def test_pick_desktop_user_agent_returns_desktop_value():
    """데스크톱 값이 나오면 그대로 쓴다."""
    ua, random_property = make_user_agent(DESKTOP_UA)
    assert common.pick_desktop_user_agent(ua) == DESKTOP_UA
    assert random_property.call_count == 1

def test_pick_desktop_user_agent_draws_again_on_mobile_value():
    """모바일 표지가 든 값이 나오면 다시 뽑는다."""
    ua, random_property = make_user_agent(MOBILE_UA, DESKTOP_UA)
    assert common.pick_desktop_user_agent(ua) == DESKTOP_UA
    assert random_property.call_count == 2

def test_pick_desktop_user_agent_falls_back_after_max_draws():
    """계속 모바일 표지가 든 값이면 정해진 횟수만 뽑고 고정 값을 쓴다."""
    ua, random_property = make_user_agent(*[MOBILE_UA] * (common.MAX_UA_DRAWS + 1))
    assert common.pick_desktop_user_agent(ua) == common.FALLBACK_USER_AGENT
    assert random_property.call_count == common.MAX_UA_DRAWS
    assert not common.MOBILE_UA_PATTERN.search(common.FALLBACK_USER_AGENT)

def test_pick_desktop_user_agent_with_real_user_agent():
    """실제 fake_useragent 자료에서 500번 골라도 모바일 표지가 든 값이 나오지 않는다."""
    ua = UserAgent(platforms=common.UA_PLATFORMS)
    picked = [common.pick_desktop_user_agent(ua) for _ in range(500)]
    assert [value for value in picked if common.MOBILE_UA_PATTERN.search(value)] == []

@pytest.mark.parametrize("marker", ["Mobile", "Android", "iPhone", "iPad", "iPod", "Tablet"])
def test_pick_desktop_user_agent_rejects_each_mobile_marker(marker):
    """모바일 표지 여섯 가지를 각각 거른다."""
    ua, random_property = make_user_agent(f"Mozilla/5.0 ({marker}) AppleWebKit/605.1.15", DESKTOP_UA)
    assert common.pick_desktop_user_agent(ua) == DESKTOP_UA
    assert random_property.call_count == 2

def test_pick_desktop_user_agent_uses_value_from_last_draw():
    """마지막 뽑기에서 데스크톱 값이 나오면 고정 값이 아니라 그 값을 쓴다."""
    ua, random_property = make_user_agent(*[MOBILE_UA] * (common.MAX_UA_DRAWS - 1), DESKTOP_UA)
    assert common.pick_desktop_user_agent(ua) == DESKTOP_UA
    assert random_property.call_count == common.MAX_UA_DRAWS

def test_pick_desktop_user_agent_with_real_user_agent_draws_from_desktop_data():
    """
    설치된 fake_useragent 에서 platforms 한정이 실제로 듣는지 확인한다.
    걸러진 목록이 비면 라이브러리의 fallback 값 하나만, 모두 모바일 표지면 FALLBACK_USER_AGENT 만 나와
    "모바일 표지가 없다"는 확인만으로는 드러나지 않는다.
    """
    ua = UserAgent(platforms=common.UA_PLATFORMS)
    desktop_values = {entry["useragent"] for entry in ua.data_browsers if entry["type"] == "desktop"}

    picked = {common.pick_desktop_user_agent(ua) for _ in range(500)}

    assert len(picked) > 1
    assert picked - {common.FALLBACK_USER_AGENT} <= desktop_values

# --- K-7: 세 크롤러의 생성자와 _update_headers ---

CRAWLER_CASES = [
    pytest.param('news_crawler_zdnet', NewsCrawler_ZDNet, "https://zdnet.co.kr/news/?lstcode=0050", id="zdnet"),
    pytest.param('news_crawler_thelec', ThelecNewsCrawler,
                 "https://www.thelec.kr/news/articleList.html?sc_section_code=S1N2", id="thelec"),
    pytest.param('news_crawler_etnews', NewsCrawlerEtnews, "https://etnews.com/news/section.html?id1=06", id="etnews"),
]

def patch_user_agent(mocker, module_name: str):
    """<크롤러 모듈>.UserAgent 를 대역으로 바꾼다. random 은 읽을 때마다 UA-1, UA-2, ... 로 달라진다."""
    mock_class = mocker.patch(f'src.services.{module_name}.UserAgent')
    ua, random_property = make_user_agent(*[f"UA-{i}" for i in range(1, 21)])
    mock_class.return_value = ua
    return mock_class, random_property

def sent_user_agents(mock_get) -> list:
    """requests.get 대역에 넘어간 User-Agent 를 요청 순서대로 돌려준다."""
    return [c.kwargs['headers']['User-Agent'] for c in mock_get.call_args_list]

@pytest.mark.parametrize("module_name, crawler_class, base_url", CRAWLER_CASES)
def test_crawler_uses_desktop_user_agent(mocker, module_name, crawler_class, base_url):
    """세 크롤러 모두 데스크톱으로 한정한 UserAgent 를 만들고 공통 헤더를 쓴다."""
    mock_class, _ = patch_user_agent(mocker, module_name)

    crawler = crawler_class(base_url)

    mock_class.assert_called_once_with(platforms=common.UA_PLATFORMS)
    assert crawler.headers == common.build_headers("UA-1")

@pytest.mark.parametrize("module_name, crawler_class, base_url", CRAWLER_CASES)
def test_crawler_skips_mobile_user_agent(mocker, module_name, crawler_class, base_url):
    """뽑은 값에 모바일 표지가 있으면 헤더에 넣지 않는다."""
    ua, _ = make_user_agent(MOBILE_UA, DESKTOP_UA)
    mocker.patch(f'src.services.{module_name}.UserAgent', return_value=ua)

    crawler = crawler_class(base_url)

    assert crawler.headers['User-Agent'] == DESKTOP_UA

@pytest.mark.parametrize("module_name, crawler_class, base_url", CRAWLER_CASES)
def test_crawler_draws_user_agent_for_each_article_request(mocker, mock_get, module_name, crawler_class, base_url):
    """기사 요청을 두 번 보내면 요청마다 User-Agent 를 새로 뽑는다."""
    _, random_property = patch_user_agent(mocker, module_name)
    mock_get.return_value = MagicMock(text="<html><body></body></html>")
    crawler = crawler_class(base_url)

    crawler.fetch_article_content("http://fake.url/article/1")
    crawler.fetch_article_content("http://fake.url/article/2")

    assert random_property.call_count >= 2
    # UA-1 은 생성자에서 뽑은 값이다. 요청을 보낸 뒤에 바꾸면 UA-1, UA-2 가 나간다.
    assert sent_user_agents(mock_get) == ["UA-2", "UA-3"]

def test_zdnet_draws_user_agent_per_request_but_not_per_retry(mocker, mock_get):
    """ZDNet 은 목록·기사 요청마다 User-Agent 를 새로 뽑고, 한 요청의 재시도는 같은 값으로 한다."""
    patch_user_agent(mocker, 'news_crawler_zdnet')
    empty_page = MagicMock(text="<html><body></body></html>")
    mock_get.side_effect = [empty_page, requests.exceptions.ReadTimeout("read timed out"), empty_page]
    crawler = NewsCrawler_ZDNet("https://zdnet.co.kr/news/?lstcode=0050")   # UA-1

    crawler.fetch_articles()                                    # UA-2
    crawler.fetch_article_content("http://fake.url/article")    # UA-3 (재시도 포함)

    assert sent_user_agents(mock_get) == ["UA-2", "UA-3", "UA-3"]

def test_thelec_draws_user_agent_for_each_list_page_request(mocker, mock_get):
    """디일렉은 목록 쪽 요청 직전에도 User-Agent 를 새로 뽑는다."""
    patch_user_agent(mocker, 'news_crawler_thelec')
    mock_get.return_value = MagicMock(text="<html><body></body></html>")
    crawler = ThelecNewsCrawler("https://www.thelec.kr/news/articleList.html?sc_section_code=S1N2")   # UA-1

    crawler.fetch_articles()

    user_agents = sent_user_agents(mock_get)
    assert user_agents == [f"UA-{i}" for i in range(2, 2 + len(user_agents))]
    assert len(user_agents) >= 1

@pytest.mark.parametrize("failure, expected_content", [
    (requests.exceptions.ReadTimeout("read timed out"), "타임아웃으로 기사 내용을 찾을 수 없습니다."),
    (requests.exceptions.ConnectionError("connection refused"), "요청 오류로 기사 내용을 찾을 수 없습니다."),
    (503, "요청 오류로 기사 내용을 찾을 수 없습니다."),
    (429, "요청 오류로 기사 내용을 찾을 수 없습니다."),
], ids=["timeout", "connection_error", "http_503", "http_429"])
def test_zdnet_article_returns_same_failure_text_after_retries(mocker, mock_get, mock_sleep,
                                                               failure, expected_content):
    """ZDNet 기사 요청이 재시도까지 실패하면 같은 User-Agent 로 3번 보내고 지금의 실패 문구를 돌려준다."""
    patch_user_agent(mocker, 'news_crawler_zdnet')
    if isinstance(failure, int):
        mock_get.side_effect = [make_response(failure) for _ in range(3)]
    else:
        mock_get.side_effect = failure
    crawler = NewsCrawler_ZDNet("https://zdnet.co.kr/news/?lstcode=0050")   # UA-1

    assert crawler.fetch_article_content("http://fake.url/article") == expected_content

    assert sent_user_agents(mock_get) == ["UA-2"] * 3
    assert mock_sleep.call_args_list == [call(2), call(4)]

def test_zdnet_list_returns_empty_after_retry_status_continues(mocker, mock_get, mock_sleep):
    """ZDNet 목록이 503 만 주면 3번 시도한 뒤 예외 없이 빈 목록을 돌려준다."""
    patch_user_agent(mocker, 'news_crawler_zdnet')
    mock_get.side_effect = [make_response(503) for _ in range(3)]
    crawler = NewsCrawler_ZDNet("https://zdnet.co.kr/news/?lstcode=0050")

    assert crawler.fetch_articles() == []

    assert sent_user_agents(mock_get) == ["UA-2"] * 3
    assert mock_sleep.call_args_list == [call(2), call(4)]

def test_zdnet_exports_common_request_settings():
    """ZDNet 모듈 이름으로 내보내는 요청 설정은 공통 모듈의 값이다."""
    for name in ("REQUEST_TIMEOUT_SEC", "MAX_REQUEST_ATTEMPTS", "RETRY_BACKOFF_SEC"):
        assert getattr(news_crawler_zdnet, name) == getattr(common, name)

# --- K-8: is_retryable_failure ---

@pytest.mark.parametrize("exc, expected", [
    (requests.exceptions.ReadTimeout("read timed out"), True),
    (requests.exceptions.ConnectTimeout("connect timed out"), True),
    (requests.exceptions.ConnectionError("connection refused"), True),
    (make_http_error(503), True),
    (make_http_error(429), True),
    (make_http_error(500), True),
    (make_http_error(502), True),
    (make_http_error(504), True),
    (make_http_error(501), False),
    (make_http_error(404), False),
    (make_http_error(403), False),
    (requests.exceptions.HTTPError("응답이 없는 HTTPError"), False),
    (ValueError("요청과 무관한 예외"), False),
], ids=["read_timeout", "connect_timeout", "connection_error", "http_503", "http_429",
        "http_500", "http_502", "http_504", "http_501",
        "http_404", "http_403", "http_error_without_response", "value_error"])
def test_is_retryable_failure(exc, expected):
    """재시도 대상(타임아웃·연결 오류·429·5xx)만 True 다."""
    assert common.is_retryable_failure(exc) is expected

# --- log_collect_summary ---

@pytest.mark.parametrize("contents, expected_level, expected_counts", [
    (["본문", "", " \n", None, "네트워크 오류: x"], "INFO", "기간 내 기사 5건, 본문 빈 기사 3건"),
    (["본문"], "INFO", "기간 내 기사 1건, 본문 빈 기사 0건"),
    ([], "WARNING", "기간 내 기사 0건, 본문 빈 기사 0건"),
], ids=["with_empty_content", "no_empty_content", "no_article"])
def test_log_collect_summary(caplog, contents, expected_level, expected_counts):
    """받은 로거로 한 줄을 남긴다. 기사가 없을 때만 WARNING 이다."""
    crawler_logger = news_crawler_zdnet.logger
    caplog.set_level("INFO", logger=crawler_logger.name)

    common.log_collect_summary(crawler_logger, "zdnet_battery_articles.json", [{"content": c} for c in contents])

    assert [(r.name, r.levelname, r.getMessage()) for r in caplog.records] == [
        (crawler_logger.name, expected_level, f"[수집 집계] zdnet_battery_articles.json: {expected_counts}")]

def test_log_collect_summary_counts_article_without_content_key(caplog):
    """content 키가 없는 항목은 본문이 빈 것으로 센다 (집계 로그 때문에 배치가 멈추지 않는다)."""
    caplog.set_level("INFO", logger=news_crawler_zdnet.logger.name)
    common.log_collect_summary(news_crawler_zdnet.logger, "a.json", [{"title": "제목"}])
    assert caplog.records[-1].getMessage() == "[수집 집계] a.json: 기간 내 기사 1건, 본문 빈 기사 1건"
