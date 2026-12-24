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

@pytest.mark.parametrize("status_code", [429, 503])
def test_get_with_retry_raises_http_error_when_retry_status_continues(mock_get, mock_sleep, status_code):
    """429·5xx 가 최대 시도 횟수만큼 이어지면 HTTPError 를 올린다. 그 예외는 재시도 대상 실패로 판별된다."""
    mock_get.side_effect = [make_response(status_code) for _ in range(3)]

    with pytest.raises(requests.exceptions.HTTPError) as exc_info:
        common.get_with_retry(URL, HEADERS)

    assert mock_get.call_count == 3
    assert mock_sleep.call_args_list == [call(2), call(4)]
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
    ("편집부", "편집부"),
    ("", ""),
])
def test_strip_reporter_suffix(text, expected):
    """앞뒤 공백과 끝의 "기자" 를 뗀다."""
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
    user_agents = sent_user_agents(mock_get)
    assert len(user_agents) == 2
    assert user_agents[0] != user_agents[1]

def test_zdnet_draws_user_agent_per_request_but_not_per_retry(mocker, mock_get):
    """ZDNet 은 목록·기사 요청마다 User-Agent 를 새로 뽑고, 한 요청의 재시도는 같은 값으로 한다."""
    patch_user_agent(mocker, 'news_crawler_zdnet')
    empty_page = MagicMock(text="<html><body></body></html>")
    mock_get.side_effect = [empty_page, requests.exceptions.ReadTimeout("read timed out"), empty_page]
    crawler = NewsCrawler_ZDNet("https://zdnet.co.kr/news/?lstcode=0050")   # UA-1

    crawler.fetch_articles()                                    # UA-2
    crawler.fetch_article_content("http://fake.url/article")    # UA-3 (재시도 포함)

    assert sent_user_agents(mock_get) == ["UA-2", "UA-3", "UA-3"]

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
    (make_http_error(404), False),
    (make_http_error(403), False),
    (requests.exceptions.HTTPError("응답이 없는 HTTPError"), False),
    (ValueError("요청과 무관한 예외"), False),
], ids=["read_timeout", "connect_timeout", "connection_error", "http_503", "http_429",
        "http_404", "http_403", "http_error_without_response", "value_error"])
def test_is_retryable_failure(exc, expected):
    """재시도 대상(타임아웃·연결 오류·429·5xx)만 True 다."""
    assert common.is_retryable_failure(exc) is expected
