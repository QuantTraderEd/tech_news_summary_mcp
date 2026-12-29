import os
import site
import datetime as dt

from unittest.mock import call, patch, mock_open

import pytest
import pytz
import requests

# Add project root to the Python path
src_path = os.path.dirname(__file__)
pjt_home_path = os.path.join(src_path, os.pardir)
pjt_home_path = os.path.abspath(pjt_home_path)
site.addsitedir(pjt_home_path)

from src.services import news_crawler_common, news_crawler_etnews
from src.services.news_crawler_etnews import ETNEWS_MAX_PAGES, NewsCrawlerEtnews, PARSE_FAILED_DATETIME

# Constants
BASE_URL = "https://etnews.com/news/section.html?id1=06"
KST = pytz.timezone('Asia/Seoul')

LIST_PAGE_HTML = """
<html><body>
    <ul class="news_list">
        <li>
            <a href="/20250628000001"></a>
            <div class="text"><strong>Article In Range</strong><span class="date">2025-06-28 10:00</span></div>
        </li>
        <li>
            <a href="/20230101000001"></a>
            <div class="text"><strong>Article Out of Range</strong><span class="date">2023-01-01 12:00</span></div>
        </li>
        <li>
            <a href="/20250628000002"></a>
            <div class="text"><strong>[포토] Photo Article</strong><span class="date">2025-06-28 11:00</span></div>
        </li>
        <li>
            <a href="/20250628000003"></a>
            <div class="text"><strong>Broken Date Article</strong><span class="date">날짜아님</span></div>
        </li>
    </ul>
</body></html>
"""

# --- Fixtures ---

@pytest.fixture
def crawler(mocker):
    """Fixture to create a NewsCrawlerEtnews instance with a mocked UserAgent."""
    mock_ua = mocker.patch('src.services.news_crawler_etnews.UserAgent')
    mock_ua.return_value.random = 'test-user-agent'
    instance = NewsCrawlerEtnews(base_url=BASE_URL)
    instance.set_target_date_range(KST.localize(dt.datetime(2025, 6, 27)),
                                   KST.localize(dt.datetime(2025, 6, 29)))
    return instance

@pytest.fixture(autouse=True)
def mock_sleep(mocker):
    """재시도와 기사 사이의 대기로 테스트가 느려지지 않도록 time.sleep 을 막는다."""
    return mocker.patch('src.services.news_crawler_etnews.time.sleep')

# --- Test Cases ---

def test_parse_date(crawler):
    """Test parsing of ETNews's date format."""
    assert crawler._parse_date("2025-05-23 19:22") == dt.datetime(2025, 5, 23, 19, 22)
    assert crawler._parse_date("invalid-date") == PARSE_FAILED_DATETIME

def test_fetch_articles_filters_by_date_and_title(crawler):
    """기간 내 기사만 수집하고, [포토] 기사와 날짜 파싱 불가 기사는 제외한다."""
    with patch.object(crawler, '_fetch_html', return_value=LIST_PAGE_HTML):
        articles = crawler.fetch_articles(target_page_num=1)

    assert [a['title'] for a in articles] == ["Article In Range"]
    assert articles[0]['url'] == "https://etnews.com/20250628000001"
    assert articles[0]['published_date'] == "2025-06-28"

def test_fetch_articles_skips_failed_page(crawler):
    """목록 페이지 요청이 실패(None)해도 예외 없이 나머지 페이지의 기사를 수집한다."""
    with patch.object(crawler, '_fetch_html', side_effect=[None, LIST_PAGE_HTML]):
        articles = crawler.fetch_articles(target_page_num=2)

    assert [a['title'] for a in articles] == ["Article In Range"]

def test_fetch_articles_keeps_previous_pages_when_list_missing(crawler):
    """뒤 페이지에 기사 목록이 없어도 앞 페이지에서 수집한 기사를 버리지 않는다."""
    empty_page_html = "<html><body><p>no list here</p></body></html>"
    with patch.object(crawler, '_fetch_html', side_effect=[LIST_PAGE_HTML, empty_page_html]):
        articles = crawler.fetch_articles(target_page_num=2)

    assert [a['title'] for a in articles] == ["Article In Range"]

# --- Test Cases for main Function ---

def test_main_content_snippet_log_is_first_100_chars(mocker, caplog):
    """100자를 넘는 본문은 로그에 앞 100자까지만 찍고, 저장되는 content 는 전체 본문이다. time.sleep 은 대역으로 바꾼다."""
    from src.services import news_crawler_etnews
    content = "A" * 100 + "B" * 150
    MockCrawler = mocker.patch('src.services.news_crawler_etnews.NewsCrawlerEtnews')
    MockCrawler.return_value.fetch_articles.return_value = [
        {'title': 'Test Article', 'url': 'http://fake.url', 'published_date': '2024-01-01', 'content': ''}
    ]
    MockCrawler.return_value.fetch_article_content.return_value = content
    mocker.patch('src.services.news_crawler_etnews.open', mock_open())
    mock_json_dump = mocker.patch('src.services.news_crawler_etnews.json.dump')
    mock_sleep = mocker.patch('src.services.news_crawler_etnews.time.sleep')
    caplog.set_level("INFO", logger=news_crawler_etnews.logger.name)

    news_crawler_etnews.main(target_section="전자", base_ymd="20240101")

    snippets = [r.getMessage() for r in caplog.records if r.getMessage().startswith("Content Snippet")]
    assert snippets == ["Content Snippet (first 100 chars): " + "A" * 100 + "..."]
    assert mock_json_dump.call_args.args[0][0]['content'] == content
    mock_sleep.assert_called_once()

# --- I3-2 단계 6: 공통 도우미 ---
# 화면은 ETNews 실제 화면의 태그·id·class 구조만 옮기고 글은 지어낸 것이다.
# crawler 픽스처의 수집 기간은 2025-06-27 00:00 ~ 06-29 00:00 이다.

SITE_URL = "https://etnews.com/"
ARTICLE_URL = SITE_URL + "20250628000101"
REQUEST_FAIL_TEXT = "Content not found. (request fail!!)"
OUT_OF_RANGE = "2025-06-26 23:59"
MISSING_LIST_HTML = "<html><body><p>목록이 없는 화면</p></body></html>"
ARTICLE_HTML = """
<html><body>
  <div class="article_body" id="articleBody">
    <figure><img src="photo.jpg" alt=""><figcaption>지어낸 사진 설명</figcaption></figure>
    <p>첫째 문단이다.</p>
    <p>둘째 문단이다.</p>
    <div class="ad">광고 글</div>
  </div>
</body></html>
"""
ARTICLE_TEXT = "첫째 문단이다.\n둘째 문단이다."

@pytest.fixture
def mock_get(mocker):
    """requests.get 대역"""
    return mocker.patch('src.services.news_crawler_etnews.requests.get')

@pytest.fixture
def crawler_log(caplog):
    """크롤러 로그를 INFO 부터 받는 caplog"""
    caplog.set_level("INFO", logger=news_crawler_etnews.logger.name)
    return caplog

def list_item(no, date="2025-06-28 10:00", title=None):
    """목록 항목 하나. 주소는 사이트 주소 뒤에 번호가 붙는다."""
    return f"""
    <li>
      <figure><a href="/{no}"><img src="thumb.jpg" alt="기사 썸네일"></a></figure>
      <div class="text">
        <strong><a href="/{no}">{title or f"지어낸 기사 제목 {no}"}</a></strong>
        <p class="summary">지어낸 요약 문장이다.</p>
        <div class="flex"><span class="date">{date}</span></div>
      </div>
    </li>
    """

def list_page(*items):
    """목록 화면"""
    return f'<html><body><ul class="news_list ">{"".join(items)}</ul></body></html>'

def make_response(html="", status_code=200):
    """본문과 상태 코드를 채운 진짜 Response. 인코딩은 크롤러가 정한다."""
    response = requests.Response()
    response.status_code = status_code
    response._content = html.encode('utf-8')
    return response

def page_url(page):
    return f"{BASE_URL}&page={page}"

def fetch_pages(crawler, pages, target_page_num=5):
    """_fetch_html 이 pages 를 차례로 돌려주게 하고 목록을 읽는다. (결과의 기사 번호, 요청한 주소) 를 돌려준다."""
    with patch.object(crawler, '_fetch_html', side_effect=pages) as mock_fetch:
        articles = crawler.fetch_articles(target_page_num=target_page_num)
    return ([int(a['url'].removeprefix(SITE_URL)) for a in articles],
            [c.args[0] for c in mock_fetch.call_args_list])

def requested_urls(mock_get):
    return [c.args[0] for c in mock_get.call_args_list]

def messages(crawler_log, level):
    return [r.getMessage() for r in crawler_log.records if r.levelname == level]

def limit_warnings(crawler_log):
    return [m for m in messages(crawler_log, "WARNING") if m.startswith("쪽수 상한")]

def block_errors(crawler_log):
    return [m for m in messages(crawler_log, "ERROR") if "남은 기사는 요청하지 않습니다" in m]

# --- E-1 ~ E-3: 쪽 넘김을 멈추는 자리 ---

@pytest.mark.parametrize("first_page", [
    list_page(list_item(101, OUT_OF_RANGE), list_item(102, "2025-06-29 00:01")),
    list_page(list_item(101, OUT_OF_RANGE, title="[포토] 기간 밖 사진")),
    list_page(),
], ids=["out_of_range", "photo_out_of_range", "no_item"])
def test_paging_stops_at_first_page_without_article_in_range(crawler, crawler_log, first_page):
    """1쪽에 기간 안 항목이 없으면 한 번만 요청하고 상한 WARNING 도 없다."""
    assert fetch_pages(crawler, [first_page]) == ([], [page_url(1)])
    assert limit_warnings(crawler_log) == []

def test_paging_stops_at_page_without_article_in_range(crawler, crawler_log):
    """기간 밖 항목만 있는 쪽을 만나면 멈춘다."""
    pages = [list_page(list_item(101), list_item(102, "2025-06-27 00:00")), list_page(list_item(103, OUT_OF_RANGE))]

    assert fetch_pages(crawler, pages) == ([101, 102], [page_url(1), page_url(2)])
    assert limit_warnings(crawler_log) == []

def test_photo_in_range_continues_paging(crawler):
    """기간 안 항목이 포토뿐인 쪽에서도 다음 쪽을 읽는다. 포토는 결과에 넣지 않는다."""
    pages = [
        list_page(list_item(101, title="[포토] 지어낸 사진 제목")),
        list_page(list_item(102)),
        list_page(list_item(103, OUT_OF_RANGE)),
    ]

    assert fetch_pages(crawler, pages) == ([102], [page_url(1), page_url(2), page_url(3)])

@pytest.mark.parametrize("title", [None, "[포토] 지어낸 사진 제목"], ids=["article", "photo"])
def test_paging_stops_when_page_repeats(crawler, title):
    """쪽 번호를 무시하고 같은 화면을 주는 목록은 2쪽에서 멈춘다."""
    numbers, urls = fetch_pages(crawler, [list_page(list_item(101, title=title))] * 5)

    assert numbers == ([101] if title is None else [])
    assert urls == [page_url(1), page_url(2)]

# --- E-4: 읽지 못한 쪽과 쪽수 상한 ---

@pytest.mark.parametrize("failed_pages", [
    [None, None],
    [MISSING_LIST_HTML, MISSING_LIST_HTML],
    [None, MISSING_LIST_HTML],
], ids=["request_failure", "missing_list", "mixed"])
def test_paging_stops_after_two_failed_pages(crawler, failed_pages):
    """요청 실패나 목록 없음이 두 쪽 이어지면 멈춘다."""
    assert fetch_pages(crawler, [*failed_pages, list_page(list_item(101))]) == ([], [page_url(1), page_url(2)])

def test_paging_continues_when_failed_pages_are_not_consecutive(crawler):
    """실패가 이어지지 않으면 그 쪽만 건너뛴다. 1쪽이 실패해도 2쪽을 읽는다."""
    pages = [None, list_page(list_item(101)), MISSING_LIST_HTML, list_page(list_item(102)),
             list_page(list_item(103, OUT_OF_RANGE))]

    assert fetch_pages(crawler, pages) == ([101, 102], [page_url(page) for page in range(1, 6)])

def test_paging_warns_at_limit(crawler, crawler_log):
    """마지막 쪽에서도 새 기간 안 항목을 얻었으면 상한 WARNING 을 남긴다."""
    pages = [list_page(list_item(101)), list_page(list_item(102))]

    assert fetch_pages(crawler, pages, target_page_num=2) == ([101, 102], [page_url(1), page_url(2)])
    assert limit_warnings(crawler_log) == [
        f"쪽수 상한(2쪽)에 닿았습니다. 수집 기간의 기사가 더 있을 수 있습니다: {page_url(2)}"]

@pytest.mark.parametrize("last_page", [
    None, MISSING_LIST_HTML, list_page(list_item(101)), list_page(list_item(102, OUT_OF_RANGE)),
], ids=["request_failure", "missing_list", "same_as_first_page", "out_of_range"])
def test_no_limit_warning_when_last_page_adds_nothing(crawler, crawler_log, last_page):
    """마지막 쪽을 읽지 못했거나 새 기간 안 항목이 없으면 상한 WARNING 을 남기지 않는다."""
    assert fetch_pages(crawler, [list_page(list_item(101)), last_page], target_page_num=2)[0] == [101]
    assert limit_warnings(crawler_log) == []

# --- 목록 파싱 예외: 읽지 못한 쪽으로 센다 ---

BROKEN_ITEM = list_item(199).replace('href="/199"', '')   # 링크에 href 가 없어 파싱하다 KeyError 가 난다
BROKEN_PAGE = list_page(BROKEN_ITEM)
LAST_PAGE = list_page(list_item(109, OUT_OF_RANGE))

def parse_errors(crawler_log):
    return [m for m in messages(crawler_log, "ERROR") if m.startswith("Error parsing page")]

def test_first_page_that_cannot_be_parsed_is_skipped(crawler, crawler_log):
    """1쪽을 파싱하다 예외가 나도 2쪽을 읽는다. 스택 추적과 어느 쪽인지를 ERROR 로 남긴다."""
    pages = [BROKEN_PAGE, list_page(list_item(101)), LAST_PAGE]

    assert fetch_pages(crawler, pages) == ([101], [page_url(1), page_url(2), page_url(3)])
    trace, summary = messages(crawler_log, "ERROR")
    assert trace.startswith("Traceback") and "KeyError" in trace
    assert summary == "Error parsing page 1: 'href'"

@pytest.mark.parametrize("failed_pages", [
    [BROKEN_PAGE, BROKEN_PAGE],
    [None, BROKEN_PAGE],
    [BROKEN_PAGE, None],
    [MISSING_LIST_HTML, BROKEN_PAGE],
], ids=["parse_error_twice", "request_failure_first", "parse_error_first", "missing_list_first"])
def test_parse_error_counts_with_other_page_failures(crawler, failed_pages):
    """파싱 예외도 요청 실패·목록 없음과 같은 횟수로 세어, 두 쪽 이어지면 3쪽을 요청하지 않는다."""
    assert fetch_pages(crawler, [*failed_pages, list_page(list_item(101))]) == ([], [page_url(1), page_url(2)])

def test_page_with_parse_error_adds_nothing(crawler, crawler_log):
    """뒤 항목에서 예외가 나면 같은 쪽의 앞 항목도 결과에 없다. 앞서 읽은 쪽의 기사는 남는다."""
    pages = [list_page(list_item(101)), list_page(list_item(102), list_item(103), BROKEN_ITEM), LAST_PAGE]

    assert fetch_pages(crawler, pages) == ([101], [page_url(1), page_url(2), page_url(3)])
    assert parse_errors(crawler_log) == ["Error parsing page 2: 'href'"]

def test_urls_of_page_with_parse_error_are_not_seen(crawler):
    """파싱하지 못한 쪽의 주소는 본 것으로 치지 않는다. 다음 쪽에 같은 기사가 나오면 새 기사로 받고 계속 읽는다."""
    pages = [list_page(list_item(101), BROKEN_ITEM), list_page(list_item(101)), list_page(list_item(102)), LAST_PAGE]

    assert fetch_pages(crawler, pages) == ([101, 102], [page_url(page) for page in range(1, 5)])

def test_parsed_page_resets_failure_count(crawler, crawler_log):
    """파싱 예외 사이에 정상 쪽이 있으면 연속 횟수가 0으로 돌아가 계속 읽는다."""
    pages = [BROKEN_PAGE, list_page(list_item(101)), BROKEN_PAGE, list_page(list_item(102)), LAST_PAGE]

    assert fetch_pages(crawler, pages) == ([101, 102], [page_url(page) for page in range(1, 6)])
    assert parse_errors(crawler_log) == ["Error parsing page 1: 'href'", "Error parsing page 3: 'href'"]

def test_no_limit_warning_when_last_page_cannot_be_parsed(crawler, crawler_log):
    """마지막 쪽을 파싱하지 못했으면 상한 WARNING 을 남기지 않는다."""
    pages = [list_page(list_item(101)), list_page(list_item(102), BROKEN_ITEM)]

    assert fetch_pages(crawler, pages, target_page_num=2)[0] == [101]
    assert limit_warnings(crawler_log) == []

# --- E-5: URL 중복 제거 ---

def test_same_url_keeps_first_item(crawler):
    """같은 URL 은 한 화면 안에서도, 쪽이 달라도 먼저 나온 항목만 남긴다."""
    pages = [
        list_page(list_item(101, title="먼저 나온 제목"), list_item(101, title="같은 쪽의 뒤 제목"), list_item(102)),
        list_page(list_item(101, title="다음 쪽의 제목"), list_item(103)),
        list_page(),
    ]
    with patch.object(crawler, '_fetch_html', side_effect=pages):
        articles = crawler.fetch_articles(target_page_num=5)

    assert [a['title'] for a in articles] == ["먼저 나온 제목", "지어낸 기사 제목 102", "지어낸 기사 제목 103"]

# --- E-6: 요청 재시도 ---

def test_fetch_html_retries_after_timeout(mock_get, crawler, mock_sleep):
    """타임아웃 뒤에 다시 요청해 글을 돌려준다. 응답은 utf-8 로 읽는다."""
    mock_get.side_effect = [requests.exceptions.ReadTimeout("read timed out"), make_response("<p>한글 본문</p>")]

    assert crawler._fetch_html(ARTICLE_URL) == "<p>한글 본문</p>"

    assert mock_get.call_args_list == [call(ARTICLE_URL, headers=crawler.headers, timeout=10)] * 2
    assert mock_sleep.call_args_list == [call(2)]

def test_fetch_html_returns_none_after_all_retries_fail(mock_get, crawler, mock_sleep):
    """연결 오류가 3번 이어지면 None 을 돌려준다."""
    mock_get.side_effect = requests.exceptions.ConnectionError("connection refused")

    assert crawler._fetch_html(ARTICLE_URL) is None

    assert mock_get.call_count == 3
    assert mock_sleep.call_args_list == [call(2), call(4)]

def test_list_request_draws_new_user_agent(mocker, mock_get):
    """목록 쪽을 요청할 때마다 User-Agent 를 새로 뽑는다."""
    ua = mocker.patch('src.services.news_crawler_etnews.UserAgent').return_value
    type(ua).random = mocker.PropertyMock(side_effect=["UA-1", "UA-2", "UA-3"])
    mock_get.side_effect = [make_response(status_code=404)] * 2

    NewsCrawlerEtnews(BASE_URL).fetch_articles(target_page_num=5)   # 생성자가 UA-1 을 쓴다

    assert [c.kwargs['headers']['User-Agent'] for c in mock_get.call_args_list] == ["UA-2", "UA-3"]

# --- E-7: main ---

@pytest.fixture
def run_main(mocker, crawler):
    """파일 쓰기를 대역으로 바꾸고 main("전자", "20250628") 을 부른 뒤 (쓴 파일 이름, 저장하려던 항목) 을 돌려준다."""
    mock_file_open = mocker.patch('src.services.news_crawler_etnews.open', mock_open())
    mock_json_dump = mocker.patch('src.services.news_crawler_etnews.json.dump')

    def run():
        news_crawler_etnews.main(target_section="전자", base_ymd="20250628")
        return os.path.basename(mock_file_open.call_args.args[0]), mock_json_dump.call_args.args[0]
    return run

def test_main_reads_up_to_max_pages(mocker, run_main):
    """쪽수 상한(12)을 넘겨 부르고, 수집 기간은 전일 00:00 ~ 당일 24:00 이다."""
    MockCrawler = mocker.patch('src.services.news_crawler_etnews.NewsCrawlerEtnews')
    MockCrawler.return_value.fetch_articles.return_value = []

    run_main()

    assert ETNEWS_MAX_PAGES == 12
    MockCrawler.return_value.fetch_articles.assert_called_once_with(target_page_num=ETNEWS_MAX_PAGES)
    MockCrawler.return_value.set_target_date_range.assert_called_once_with(
        KST.localize(dt.datetime(2025, 6, 27)), KST.localize(dt.datetime(2025, 6, 29)))

def test_main_saves_articles_and_logs_summary(mocker, mock_get, run_main, crawler_log, mock_sleep):
    """목록부터 본문까지 채운 항목을 저장하고 집계 로그를 남긴다. 기사마다 1~3초를 쉰다."""
    pages = {
        page_url(1): list_page(list_item(101), list_item(102, "2025-06-27 00:00")),
        page_url(2): list_page(list_item(103, OUT_OF_RANGE)),
        SITE_URL + "101": ARTICLE_HTML,
        SITE_URL + "102": '<html><body><div class="article_body"></div></body></html>',
    }
    mock_get.side_effect = lambda url, **kwargs: make_response(pages[url])
    mock_randint = mocker.patch('src.services.news_crawler_etnews.random.randint', side_effect=[1, 3])

    assert run_main() == ("etnews_electronics_articles.json", [
        {"title": "지어낸 기사 제목 101", "url": SITE_URL + "101", "published_date": "2025-06-28", "content": ARTICLE_TEXT},
        {"title": "지어낸 기사 제목 102", "url": SITE_URL + "102", "published_date": "2025-06-27", "content": ""},
    ])
    assert mock_randint.call_args_list == [call(1, 3)] * 2
    assert mock_sleep.call_args_list == [call(1), call(3)]
    summaries = [(r.levelname, r.getMessage()) for r in crawler_log.records if r.getMessage().startswith("[수집 집계]")]
    assert summaries == [
        ("INFO", "[수집 집계] etnews_electronics_articles.json: 기간 내 기사 2건, 본문 빈 기사 1건")]

def test_main_warns_when_no_article(mock_get, run_main, crawler_log):
    """기간 내 기사가 없으면 빈 목록을 저장하고 집계 로그를 WARNING 으로 남긴다. 파일 이름이 없던 예전 문구는 쓰지 않는다."""
    mock_get.return_value = make_response(list_page(list_item(101, OUT_OF_RANGE)))

    assert run_main() == ("etnews_electronics_articles.json", [])

    assert messages(crawler_log, "WARNING") == [
        "[수집 집계] etnews_electronics_articles.json: 기간 내 기사 0건, 본문 빈 기사 0건"]

def test_main_continues_when_list_page_cannot_be_parsed(mock_get, run_main, crawler_log):
    """목록 한 쪽에서 파싱 예외가 나도 SystemExit 없이 나머지 기사를 저장하고 집계 로그를 남긴다."""
    pages = {
        page_url(1): list_page(list_item(101), BROKEN_ITEM),
        page_url(2): list_page(list_item(102)),
        page_url(3): LAST_PAGE,
        SITE_URL + "102": ARTICLE_HTML,
    }
    mock_get.side_effect = lambda url, **kwargs: make_response(pages[url])

    assert run_main() == ("etnews_electronics_articles.json", [
        {"title": "지어낸 기사 제목 102", "url": SITE_URL + "102", "published_date": "2025-06-28", "content": ARTICLE_TEXT}])
    assert parse_errors(crawler_log) == ["Error parsing page 1: 'href'"]
    assert "[수집 집계] etnews_electronics_articles.json: 기간 내 기사 1건, 본문 빈 기사 0건" in messages(crawler_log, "INFO")

# --- E-8: 연속 실패 차단 ---

@pytest.mark.parametrize("outcome", [
    requests.exceptions.ConnectionError("connection refused"),
    make_response(status_code=503),
], ids=["connection_error", "http_503"])
def test_article_requests_stop_after_three_failures(mock_get, crawler, crawler_log, outcome):
    """재시도까지 실패한 기사가 3건 이어지면 그 뒤로는 요청하지 않고, 차단했다는 ERROR 는 한 번만 남긴다."""
    mock_get.side_effect = [outcome] * 9

    assert [crawler.fetch_article_content(ARTICLE_URL) for _ in range(3)] == [REQUEST_FAIL_TEXT] * 3
    assert mock_get.call_count == 9   # 기사마다 3번 시도

    assert [crawler.fetch_article_content(ARTICLE_URL) for _ in range(2)] == [REQUEST_FAIL_TEXT] * 2
    assert mock_get.call_count == 9
    assert block_errors(crawler_log) == [
        f"기사 요청이 3번 이어서 실패해 이 섹션의 남은 기사는 요청하지 않습니다: {BASE_URL}"]

def test_article_success_resets_failure_count(mock_get, crawler):
    """실패 2건 뒤에 성공하면 다시 3건이 이어져야 차단한다."""
    failures = [requests.exceptions.ConnectionError("connection refused")] * 6
    mock_get.side_effect = [*failures, make_response(ARTICLE_HTML), *failures, make_response(ARTICLE_HTML)]

    contents = [crawler.fetch_article_content(ARTICLE_URL) for _ in range(6)]

    assert contents == [REQUEST_FAIL_TEXT, REQUEST_FAIL_TEXT, ARTICLE_TEXT] * 2

def test_http_404_does_not_block_article_requests(mock_get, crawler, crawler_log):
    """재시도하지 않는 오류(404)는 3건이 이어져도 다음 기사를 요청한다."""
    mock_get.side_effect = [make_response(status_code=404)] * 3 + [make_response(ARTICLE_HTML)]

    contents = [crawler.fetch_article_content(ARTICLE_URL) for _ in range(4)]

    assert contents == [REQUEST_FAIL_TEXT] * 3 + [ARTICLE_TEXT]
    assert block_errors(crawler_log) == []

def test_list_failures_count_toward_block(mock_get, run_main, crawler_log):
    """목록 요청의 실패도 함께 센다. 2·3쪽에 이어 첫 기사까지 실패하면 나머지 기사는 요청하지 않는다."""
    first_page = list_page(*[list_item(no) for no in range(101, 106)])

    def fake_get(url, **kwargs):
        if url == page_url(1):
            return make_response(first_page)
        raise requests.exceptions.ConnectionError("connection refused")

    mock_get.side_effect = fake_get

    _, saved = run_main()

    assert requested_urls(mock_get) == [
        page_url(1), *[page_url(2)] * 3, *[page_url(3)] * 3, *[SITE_URL + "101"] * 3]
    assert [a['content'] for a in saved] == [REQUEST_FAIL_TEXT] * 5
    assert len(block_errors(crawler_log)) == 1

def test_list_requests_are_not_blocked(mock_get, crawler, crawler_log):
    """차단은 기사 요청에만 건다. 차단된 뒤에도 목록은 요청하고, 거기서 또 실패해도 ERROR 를 되풀이하지 않는다."""
    mock_get.side_effect = requests.exceptions.ConnectionError("connection refused")
    for _ in range(3):
        crawler.fetch_article_content(ARTICLE_URL)
    mock_get.reset_mock()

    assert crawler.fetch_articles(target_page_num=5) == []

    assert requested_urls(mock_get) == [page_url(1)] * 3 + [page_url(2)] * 3
    assert len(block_errors(crawler_log)) == 1

# --- 독립 검증 보강: 쪽 넘김의 경계 ---

def test_default_reads_only_first_page(crawler):
    """인자 없이 부르면 1쪽만 읽는다(target_page_num 의 기본값 1)."""
    with patch.object(crawler, '_fetch_html', side_effect=[list_page(list_item(101)), LAST_PAGE]) as mock_fetch:
        articles = crawler.fetch_articles()

    assert [a['url'] for a in articles] == [SITE_URL + "101"]
    assert mock_fetch.call_args_list == [call(page_url(1))]

def test_range_includes_both_ends(crawler):
    """수집 기간의 시작 시각과 끝 시각에 게시한 기사도 받는다."""
    pages = [list_page(list_item(101, "2025-06-29 00:00"), list_item(102, "2025-06-27 00:00")), list_page()]

    assert fetch_pages(crawler, pages)[0] == [101, 102]

def test_paging_stops_when_articles_were_seen_on_any_earlier_page(crawler):
    """바로 앞 쪽이 아니라 그보다 앞 쪽에서 본 기사만 있는 쪽에서도 멈춘다."""
    pages = [list_page(list_item(101)), list_page(list_item(102)), list_page(list_item(101)),
             list_page(list_item(103)), list_page()]

    assert fetch_pages(crawler, pages) == ([101, 102], [page_url(page) for page in range(1, 4)])

def test_paging_warns_when_last_page_has_only_new_photo(crawler, crawler_log):
    """마지막 쪽의 새 기간 안 항목이 포토뿐이어도 더 있을 수 있으므로 상한 WARNING 을 남긴다."""
    pages = [list_page(list_item(101)), list_page(list_item(102, title="[포토] 지어낸 사진 제목"))]

    assert fetch_pages(crawler, pages, target_page_num=2)[0] == [101]
    assert limit_warnings(crawler_log) == [
        f"쪽수 상한(2쪽)에 닿았습니다. 수집 기간의 기사가 더 있을 수 있습니다: {page_url(2)}"]

def test_main_stops_at_page_limit_on_endless_list(mock_get, run_main, crawler_log):
    """목록이 쪽마다 새 기간 안 기사를 주어도 main 은 12쪽에서 멈추고 상한 WARNING 을 한 번 남긴다."""
    def fake_get(url, **kwargs):
        if url.startswith(page_url("")):
            return make_response(list_page(list_item(100 + int(url.removeprefix(page_url(""))))))
        return make_response(ARTICLE_HTML)

    mock_get.side_effect = fake_get

    _, saved = run_main()

    assert requested_urls(mock_get)[:12] == [page_url(page) for page in range(1, 13)]
    assert requested_urls(mock_get)[12:] == [SITE_URL + str(100 + page) for page in range(1, 13)]
    assert [a['url'] for a in saved] == [SITE_URL + str(100 + page) for page in range(1, 13)]
    assert limit_warnings(crawler_log) == [
        f"쪽수 상한(12쪽)에 닿았습니다. 수집 기간의 기사가 더 있을 수 있습니다: {page_url(12)}"]

# --- 독립 검증 보강: 요청 직전의 헤더와 인코딩 ---

def test_each_request_draws_user_agent_exactly_once(mocker, mock_get):
    """목록·기사 요청마다 User-Agent 를 한 번만 뽑고, 한 요청의 재시도는 같은 헤더를 쓴다."""
    ua = mocker.patch('src.services.news_crawler_etnews.UserAgent').return_value
    drawn = mocker.PropertyMock(side_effect=[f"UA-{n}" for n in range(1, 10)])
    type(ua).random = drawn
    mock_get.side_effect = [requests.exceptions.ReadTimeout("read timed out"), make_response(list_page()),
                            make_response(ARTICLE_HTML), make_response(ARTICLE_HTML)]
    instance = NewsCrawlerEtnews(BASE_URL)   # UA-1

    instance.fetch_articles()                  # UA-2 (두 번 시도)
    instance.fetch_article_content(ARTICLE_URL)   # UA-3
    instance.fetch_article_content(ARTICLE_URL)   # UA-4

    assert drawn.call_count == 4
    assert [c.kwargs['headers']['User-Agent'] for c in mock_get.call_args_list] == ["UA-2", "UA-2", "UA-3", "UA-4"]

def test_fetch_html_reads_response_as_utf8(mock_get, crawler):
    """응답 헤더에 charset 이 없어 requests 가 ISO-8859-1 로 잡아도 utf-8 로 읽는다."""
    response = make_response("<p>한글 본문</p>")
    response.encoding = 'ISO-8859-1'
    mock_get.return_value = response

    assert crawler._fetch_html(ARTICLE_URL) == "<p>한글 본문</p>"

# --- 독립 검증 보강: 재시도·차단을 합친 대기와 걸리는 시간 ---

@pytest.fixture
def fake_clock(mock_get, mock_sleep):
    """time.sleep 과 타임아웃까지 기다리는 요청이 가짜 시계를 흘리게 한다. 현재 시각은 [초] 로 읽는다."""
    elapsed = [0]

    def sleep(seconds):
        elapsed[0] += seconds

    def time_out(url, **kwargs):
        elapsed[0] += kwargs['timeout']
        raise requests.exceptions.ReadTimeout("read timed out")

    mock_sleep.side_effect = sleep
    mock_get.side_effect = time_out
    return elapsed

def test_main_ends_after_two_list_pages_when_site_never_answers(mock_get, run_main, crawler_log, mock_sleep, fake_clock):
    """사이트가 계속 응답하지 않으면 목록 2쪽(6번 요청)에서 끝나고, 한 섹션이 72초(10초 6번 + 2·4초 두 번)를 쓴다."""
    assert run_main() == ("etnews_electronics_articles.json", [])

    assert requested_urls(mock_get) == [page_url(1)] * 3 + [page_url(2)] * 3
    assert mock_sleep.call_args_list == [call(2), call(4), call(2), call(4)]
    assert fake_clock == [72]
    assert block_errors(crawler_log) == []
    assert "[수집 집계] etnews_electronics_articles.json: 기간 내 기사 0건, 본문 빈 기사 0건" in messages(
        crawler_log, "WARNING")

@pytest.mark.parametrize("status_code, sleeps", [(503, [2, 4, 2, 4]), (404, [])], ids=["http_503", "http_404"])
def test_main_ends_after_two_list_pages_on_http_error(mock_get, run_main, mock_sleep, status_code, sleeps):
    """목록이 계속 오류 상태를 주면 2쪽에서 끝난다. 503 은 재시도하며 쉬고 404 는 바로 넘어간다."""
    mock_get.side_effect = lambda url, **kwargs: make_response(status_code=status_code)

    assert run_main()[1] == []
    assert mock_get.call_count == 2 * (len(sleeps) // 2 + 1)
    assert mock_sleep.call_args_list == [call(seconds) for seconds in sleeps]

def test_main_sleeps_of_retry_and_article_interval_when_articles_fail(mocker, mock_get, run_main, mock_sleep, fake_clock):
    """
    목록 1쪽이 한 번 실패하고 기사 요청이 모두 타임아웃일 때의 대기 순서. 기사 3건 뒤에는 요청과 재시도 대기가 없고
    기사 사이 대기(1~3초)만 남는다. 2쪽을 읽는 데 성공하므로 1쪽의 실패는 연속 횟수에 남지 않는다.
    """
    time_out = mock_get.side_effect
    list_pages = {page_url(2): list_page(*[list_item(no) for no in range(101, 106)]), page_url(3): LAST_PAGE}
    mock_get.side_effect = lambda url, **kwargs: (
        make_response(list_pages[url]) if url in list_pages else time_out(url, **kwargs))
    mocker.patch('src.services.news_crawler_etnews.random.randint', side_effect=[1, 2, 3, 1, 2])

    _, saved = run_main()

    assert requested_urls(mock_get) == [
        *[page_url(1)] * 3, page_url(2), page_url(3),
        *[SITE_URL + "101"] * 3, *[SITE_URL + "102"] * 3, *[SITE_URL + "103"] * 3]
    assert [c.args[0] for c in mock_sleep.call_args_list] == [2, 4, 2, 4, 1, 2, 4, 2, 2, 4, 3, 1, 2]
    assert [a['content'] for a in saved] == [REQUEST_FAIL_TEXT] * 5
    # 1쪽 36초 + 기사 3건 × 36초 + 기사 사이 대기 9초 (정상 응답은 시계를 흘리지 않는다)
    assert fake_clock == [36 + 3 * 36 + 9]

def test_article_success_after_list_failures_resets_failure_count(mock_get, run_main, crawler_log):
    """목록 2·3쪽이 실패한 뒤라도 첫 기사가 성공하면 연속 횟수가 0이 되어, 다시 3건이 실패해야 차단한다."""
    first_page = list_page(*[list_item(no) for no in range(101, 107)])
    pages = {page_url(1): first_page, SITE_URL + "101": ARTICLE_HTML}

    def fake_get(url, **kwargs):
        if url in pages:
            return make_response(pages[url])
        raise requests.exceptions.ConnectionError("connection refused")

    mock_get.side_effect = fake_get

    _, saved = run_main()

    assert requested_urls(mock_get) == [
        page_url(1), *[page_url(2)] * 3, *[page_url(3)] * 3, SITE_URL + "101",
        *[SITE_URL + "102"] * 3, *[SITE_URL + "103"] * 3, *[SITE_URL + "104"] * 3]
    assert [a['content'] for a in saved] == [ARTICLE_TEXT] + [REQUEST_FAIL_TEXT] * 5
    assert len(block_errors(crawler_log)) == 1

# --- 개발 VM 요청 대기 ---

DELAY_LOG = "개발 VM 요청 대기: 요청마다 3~5초를 쉽니다 (NEWS_CRAWLER_REQUEST_DELAY 로 끌 수 있음)"

@pytest.fixture
def dev_vm(tmp_path, monkeypatch):
    """제품 이름이 GCE 이고 Cloud Run 표지와 대기 설정이 없는 장비(자동 판정으로 대기가 켜지는 개발 VM)"""
    path = tmp_path / "product_name"
    path.write_text("Google Compute Engine\n", encoding="utf-8")
    monkeypatch.setattr(news_crawler_common, "GCE_PRODUCT_NAME_FILE", str(path))
    for name in ("K_SERVICE", "CLOUD_RUN_JOB", "NEWS_CRAWLER_REQUEST_DELAY"):
        monkeypatch.delenv(name, raising=False)

@pytest.fixture
def mock_uniform(mocker):
    """요청 대기 시간을 뽑는 random.uniform 대역. 뽑을 때마다 3.01, 3.02, ... 로 달라진다."""
    return mocker.patch('src.services.news_crawler_common.random.uniform',
                        side_effect=[round(3 + i / 100, 2) for i in range(1, 21)])

@pytest.fixture
def events(mock_get, mock_sleep):
    """쉰 시간과 요청한 주소를 일어난 순서대로 담는 목록. 응답은 serve(pages) 로 정한다."""
    class Events(list):
        def serve(self, pages):
            def fake_get(url, **kwargs):
                self.append(url)
                return make_response(pages[url])
            mock_get.side_effect = fake_get

    recorded = Events()
    mock_sleep.side_effect = recorded.append
    return recorded

def test_each_request_waits_just_before_it_on_dev_vm(crawler, dev_vm, mock_uniform, events):
    """목록 쪽 요청과 기사 요청마다 요청 직전에 3~5초에서 새로 뽑은 시간만큼 한 번 쉰다."""
    events.serve({page_url(1): list_page(list_item(101)), page_url(2): LAST_PAGE, ARTICLE_URL: ARTICLE_HTML})

    crawler.fetch_articles(target_page_num=5)
    crawler.fetch_article_content(ARTICLE_URL)
    crawler.fetch_article_content(ARTICLE_URL)

    assert events == [3.01, page_url(1), 3.02, page_url(2), 3.03, ARTICLE_URL, 3.04, ARTICLE_URL]
    assert mock_uniform.call_args_list == [call(3.0, 5.0)] * 4

@pytest.mark.parametrize("fetch", [
    lambda crawler: crawler.fetch_articles(target_page_num=1),
    lambda crawler: crawler.fetch_article_content(ARTICLE_URL),
], ids=["list", "article"])
def test_retry_adds_no_request_delay_on_dev_vm(mock_get, mock_sleep, crawler, dev_vm, mock_uniform, fetch):
    """재시도에는 요청 대기를 더하지 않는다. 첫 요청 전에 한 번 쉰 뒤에는 재시도의 2초·4초만 쉰다."""
    mock_get.side_effect = [requests.exceptions.ConnectionError("connection refused")] * 2 + [make_response(LAST_PAGE)]

    fetch(crawler)

    assert mock_get.call_count == 3
    assert mock_sleep.call_args_list == [call(3.01), call(2), call(4)]

def test_blocked_article_does_not_wait_on_dev_vm(mock_get, mock_sleep, crawler, dev_vm, mock_uniform):
    """연속 실패로 차단된 뒤의 기사는 요청도 대기도 없이 실패 문구를 돌려준다."""
    mock_get.side_effect = requests.exceptions.ConnectionError("connection refused")
    for _ in range(3):
        crawler.fetch_article_content(ARTICLE_URL)
    assert mock_sleep.call_count == 9   # 기사마다 요청 대기 1번 + 재시도 대기 2번
    mock_get.reset_mock()
    mock_sleep.reset_mock()

    assert crawler.fetch_article_content(ARTICLE_URL) == REQUEST_FAIL_TEXT

    mock_get.assert_not_called()
    mock_sleep.assert_not_called()

def test_list_page_not_requested_does_not_wait_on_dev_vm(mock_get, mock_sleep, crawler, dev_vm, mock_uniform):
    """목록 2쪽이 이어서 실패해 읽기를 멈추면, 요청하지 않는 3쪽부터는 대기도 없다."""
    mock_get.side_effect = requests.exceptions.ConnectionError("connection refused")

    assert crawler.fetch_articles(target_page_num=5) == []

    assert requested_urls(mock_get) == [page_url(1)] * 3 + [page_url(2)] * 3
    assert mock_sleep.call_args_list == [call(3.01), call(2), call(4), call(3.02), call(2), call(4)]

def test_main_adds_request_delay_to_article_interval_on_dev_vm(mocker, run_main, crawler_log, dev_vm, mock_uniform, events):
    """개발 VM 의 main 은 요청 직전 대기와 기사 뒤 1~3초를 모두 쉰다. 대기 안내는 INFO 로 한 번 남는다."""
    events.serve({
        page_url(1): list_page(list_item(101), list_item(102)),
        page_url(2): LAST_PAGE,
        SITE_URL + "101": ARTICLE_HTML,
        SITE_URL + "102": ARTICLE_HTML,
    })
    mocker.patch('src.services.news_crawler_etnews.random.randint', side_effect=[1, 3])

    _, saved = run_main()

    assert [a['content'] for a in saved] == [ARTICLE_TEXT] * 2
    assert events == [3.01, page_url(1), 3.02, page_url(2), 3.03, SITE_URL + "101", 1, 3.04, SITE_URL + "102", 3]
    assert [(r.levelname, r.getMessage()) for r in crawler_log.records if "요청 대기" in r.getMessage()] == [
        ("INFO", DELAY_LOG)]

@pytest.mark.parametrize("env", [
    {"NEWS_CRAWLER_REQUEST_DELAY": "off"},
    {"NEWS_CRAWLER_REQUEST_DELAY": "auto", "K_SERVICE": "tech-news"},
    {"NEWS_CRAWLER_REQUEST_DELAY": "auto", "CLOUD_RUN_JOB": "tech-news-job"},
], ids=["off", "cloud_run_service", "cloud_run_job"])
def test_main_without_delay_keeps_sleeps_and_logs(
        mocker, mock_get, mock_sleep, run_main, crawler_log, dev_vm, monkeypatch, env):
    """대기가 꺼진 장비(운영)에서는 재시도 2초와 기사 뒤 1~3초만 쉬고, 로그가 대기를 넣기 전과 한 줄도 다르지 않다."""
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    article_url = SITE_URL + "101"
    mock_get.side_effect = [
        make_response(list_page(list_item(101))),
        make_response(list_page(list_item(102, OUT_OF_RANGE))),
        make_response(status_code=503),
        make_response(ARTICLE_HTML),
    ]
    mocker.patch('src.services.news_crawler_etnews.random.randint', side_effect=[3])

    assert run_main() == ("etnews_electronics_articles.json", [
        {"title": "지어낸 기사 제목 101", "url": article_url, "published_date": "2025-06-28", "content": ARTICLE_TEXT}])

    assert requested_urls(mock_get) == [page_url(1), page_url(2), article_url, article_url]
    assert mock_sleep.call_args_list == [call(2), call(3)]
    start, end = "2025-06-27 00:00:00+09:00", "2025-06-29 00:00:00+09:00"
    assert [(r.levelname, r.getMessage()) for r in crawler_log.records] == [
        ("INFO", f"ETNews NewsCrawler initialized for base URL: {BASE_URL}"),
        ("INFO", f"start_date=> {start}"),
        ("INFO", f"end_date=> {end}"),
        ("INFO", f"--- Fetching recent articles from {BASE_URL} ---"),
        ("INFO", f"Fetching articles from {page_url(1)} published from {start} to {end}"),
        ("INFO", "========================="),
        ("INFO", "title: 지어낸 기사 제목 101"),
        ("INFO", "link: /101"),
        ("INFO", "article_datetime: 2025-06-28 10:00"),
        ("INFO", f"Fetching articles from {page_url(2)} published from {start} to {end}"),
        ("INFO", "========================="),
        ("INFO", "title: 지어낸 기사 제목 102"),
        ("INFO", "link: /102"),
        ("INFO", f"article_datetime: {OUT_OF_RANGE}"),
        ("INFO", "Found 1 recent articles."),
        ("INFO", "\n--- Article 1 ---"),
        ("INFO", "Title: 지어낸 기사 제목 101"),
        ("INFO", f"URL: {article_url}"),
        ("INFO", "Published Date: 2025-06-28"),
        ("INFO", f"Fetching content for article: {article_url}"),
        ("WARNING", f"Request attempt 1/3 failed for {article_url}: HTTP 503. Retrying in 2s..."),
        ("INFO", f"Content Snippet (first 100 chars): {ARTICLE_TEXT}..."),
        ("INFO", "Articles saved to etnews_electronics_articles.json"),
        ("INFO", "[수집 집계] etnews_electronics_articles.json: 기간 내 기사 1건, 본문 빈 기사 0건"),
    ]

# --- 개발 VM 요청 대기: 독립 검증 보강 ---

def test_delay_log_precedes_first_request_even_without_article(
        mock_get, run_main, crawler_log, dev_vm, mock_uniform):
    """기간 내 기사가 0건인 섹션에서도 대기 안내는 첫 요청을 보내기 전에 한 번 남는다."""
    logged_at_request = []

    def fake_get(url, **kwargs):
        logged_at_request.append(messages(crawler_log, "INFO").count(DELAY_LOG))
        return make_response(list_page(list_item(101, OUT_OF_RANGE)))

    mock_get.side_effect = fake_get

    assert run_main()[1] == []

    assert logged_at_request == [1]
    assert messages(crawler_log, "INFO").count(DELAY_LOG) == 1

def test_list_request_after_block_still_waits_on_dev_vm(mock_get, mock_sleep, crawler, dev_vm, mock_uniform):
    """기사 요청이 차단된 뒤에도 목록 요청은 나가므로, 그 요청 앞에서는 쉰다."""
    mock_get.side_effect = requests.exceptions.ConnectionError("connection refused")
    for _ in range(3):
        crawler.fetch_article_content(ARTICLE_URL)
    mock_get.side_effect = None
    mock_get.return_value = make_response(LAST_PAGE)
    mock_get.reset_mock()
    mock_sleep.reset_mock()

    crawler.fetch_articles(target_page_num=1)

    assert requested_urls(mock_get) == [page_url(1)]
    assert mock_sleep.call_args_list == [call(3.04)]

# --- 부제: 본문 상자 앞의 형제 h3 ---

ARTICLE_HEADER = '<div class="article_header"><h2>지어낸 기사 제목</h2></div>'
SUBTITLE_H3 = "<h3>지어낸 부제 첫 줄<br/>지어낸 부제 둘째 줄</h3>"
SUBTITLE_TEXT = "지어낸 부제 첫 줄\n지어낸 부제 둘째 줄"
BODY_HTML = "<p>첫째 문단이다.</p>\n<p>둘째 문단이다.</p>"

def article_body(inner=BODY_HTML):
    """본문 상자. 본문에서 지우는 사진과 광고도 넣는다."""
    return f"""
    <div class="article_body" id="articleBody">
      <figure><img src="photo.jpg" alt=""><figcaption>지어낸 사진 설명</figcaption></figure>
      {inner}
      <div class="ad">광고 글</div>
    </div>
    """

def article_page(*parts):
    """데스크톱 기사 화면. parts 는 article 바로 아래에 차례로 들어간다."""
    return f"<html><body><article>{''.join(parts)}</article></body></html>"

@pytest.mark.parametrize("html", [
    article_page(ARTICLE_HEADER, SUBTITLE_H3, article_body()),
    article_page(ARTICLE_HEADER, SUBTITLE_H3, '<div class="bnr_view">배너 글</div>', article_body()),
], ids=["just_before_body", "banner_between"])
def test_subtitle_is_put_before_body(mock_get, crawler, html):
    """본문 상자 앞의 형제 h3 를 부제로 붙인다. <br/> 는 줄바꿈이 되고, 사이에 낀 다른 형제의 글은 넣지 않는다."""
    mock_get.return_value = make_response(html)

    assert crawler.fetch_article_content(ARTICLE_URL) == SUBTITLE_TEXT + "\n" + ARTICLE_TEXT

@pytest.mark.parametrize("html", [
    article_page(ARTICLE_HEADER, article_body()),
    article_page(ARTICLE_HEADER, "<h3> <br/> </h3>", article_body()),
    article_page(ARTICLE_HEADER, article_body(), SUBTITLE_H3),
    article_page(f'<div class="article_header"><h2>지어낸 기사 제목</h2>{SUBTITLE_H3}</div>', article_body()),
    SUBTITLE_H3 + article_page(ARTICLE_HEADER, article_body()),
], ids=["no_h3", "empty_h3", "h3_after_body", "h3_in_header", "h3_outside_article"])
def test_content_is_body_only_without_subtitle(mock_get, crawler, html):
    """부제가 없거나 비어 있으면 본문만 돌려준다. 본문 뒤의 h3 와 본문의 형제가 아닌 h3 는 부제로 보지 않는다."""
    mock_get.return_value = make_response(html)

    assert crawler.fetch_article_content(ARTICLE_URL) == ARTICLE_TEXT

def test_h3_inside_body_stays_in_place(mock_get, crawler):
    """본문 상자 안의 h3 는 소제목이므로 본문의 제자리에 그대로 둔다."""
    mock_get.return_value = make_response(article_page(
        ARTICLE_HEADER, article_body("<p>첫째 문단이다.</p><h3>지어낸 소제목</h3><p>둘째 문단이다.</p>")))

    assert crawler.fetch_article_content(ARTICLE_URL) == "첫째 문단이다.\n지어낸 소제목\n둘째 문단이다."

@pytest.mark.parametrize("subtitle, expected", [(SUBTITLE_H3, SUBTITLE_TEXT), ("<h3></h3>", ""), ("", "")],
                         ids=["subtitle_only", "empty_h3", "no_h3"])
def test_empty_body_adds_no_blank_line(mock_get, crawler, subtitle, expected):
    """본문이 비어 있으면 부제만 돌려주고 빈 줄을 덧붙이지 않는다. 부제도 없으면 빈 글이다."""
    mock_get.return_value = make_response(article_page(ARTICLE_HEADER, subtitle, article_body(inner="")))

    assert crawler.fetch_article_content(ARTICLE_URL) == expected

def test_subtitle_without_body_box_is_not_found(mock_get, crawler):
    """본문 상자가 없으면 부제가 있어도 본문을 찾지 못한 것으로 본다."""
    mock_get.return_value = make_response(article_page(ARTICLE_HEADER, SUBTITLE_H3))

    assert crawler.fetch_article_content(ARTICLE_URL) == "Content not found."

def test_main_saves_subtitle_with_body(mock_get, run_main, crawler_log):
    """저장하는 content 에 부제가 들어간다. 부제만 있는 기사는 본문 빈 기사로 세지 않는다."""
    pages = {
        page_url(1): list_page(list_item(101), list_item(102), list_item(103)),
        page_url(2): LAST_PAGE,
        SITE_URL + "101": article_page(ARTICLE_HEADER, SUBTITLE_H3, article_body()),
        SITE_URL + "102": article_page(ARTICLE_HEADER, SUBTITLE_H3, article_body(inner="")),
        SITE_URL + "103": article_page(ARTICLE_HEADER, article_body(inner="")),
    }
    mock_get.side_effect = lambda url, **kwargs: make_response(pages[url])

    _, saved = run_main()

    assert [a['content'] for a in saved] == [SUBTITLE_TEXT + "\n" + ARTICLE_TEXT, SUBTITLE_TEXT, ""]
    assert "[수집 집계] etnews_electronics_articles.json: 기간 내 기사 3건, 본문 빈 기사 1건" in messages(crawler_log, "INFO")

@pytest.mark.parametrize("sibling", ["<h2>지어낸 다른 제목</h2>", "<h4>지어낸 머리글</h4>"], ids=["h2", "h4"])
def test_other_heading_siblings_are_not_subtitle(mock_get, crawler, sibling):
    """본문 상자의 앞 형제라도 h3 가 아닌 제목 태그는 부제로 보지 않는다."""
    mock_get.return_value = make_response(article_page(ARTICLE_HEADER, sibling, article_body()))

    assert crawler.fetch_article_content(ARTICLE_URL) == ARTICLE_TEXT

def test_subtitle_lines_are_each_stripped(mock_get, crawler):
    """부제의 줄마다 앞뒤 공백을 떼고, <br/> 가 겹쳐도 빈 줄을 만들지 않는다."""
    subtitle = "<h3>\n\t지어낸 부제 첫 줄 <br/>\n <br/>\n\t  지어낸 부제 둘째 줄 \n</h3>"
    mock_get.return_value = make_response(article_page(ARTICLE_HEADER, subtitle, article_body()))

    assert crawler.fetch_article_content(ARTICLE_URL) == SUBTITLE_TEXT + "\n" + ARTICLE_TEXT

def test_only_nearest_sibling_h3_is_subtitle(mock_get, crawler):
    """앞 형제 h3 가 둘 이상이면 본문 상자에 가장 가까운 것 하나만 부제로 붙인다 (지금 동작을 고정)."""
    mock_get.return_value = make_response(article_page(
        ARTICLE_HEADER, "<h3>지어낸 먼 머리글</h3>", SUBTITLE_H3, article_body()))

    assert crawler.fetch_article_content(ARTICLE_URL) == SUBTITLE_TEXT + "\n" + ARTICLE_TEXT

def test_table_and_script_in_body_are_removed_with_subtitle(mock_get, crawler):
    """부제를 붙여도 본문 상자 안의 표와 스크립트의 글은 들어가지 않는다."""
    inner = BODY_HTML + "<table><tr><td>지어낸 표 칸</td></tr></table><script>var hidden = 1;</script>"
    mock_get.return_value = make_response(article_page(ARTICLE_HEADER, SUBTITLE_H3, article_body(inner)))

    assert crawler.fetch_article_content(ARTICLE_URL) == SUBTITLE_TEXT + "\n" + ARTICLE_TEXT
