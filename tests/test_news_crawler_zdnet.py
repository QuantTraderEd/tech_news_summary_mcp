import gc
import http.server
import os
import site
import threading
import pytest
import requests
import datetime as dt

from unittest.mock import patch, MagicMock, PropertyMock, mock_open

import pytz

# Add project root to the Python path
src_path = os.path.dirname(__file__)
pjt_home_path = os.path.join(src_path, os.pardir)
pjt_home_path = os.path.abspath(pjt_home_path)
site.addsitedir(pjt_home_path)

from src.services import news_crawler_common
from src.services import news_crawler_zdnet
from src.services.news_crawler_zdnet import (
    NewsCrawler_ZDNet, PARSE_FAILED_DATETIME, MAX_REQUEST_ATTEMPTS, ZDNET_MAX_PAGES, main as zdnet_main,
)

# Constants
BASE_URL = "https://zdnet.co.kr/news/?lstcode=0050"
KST = pytz.timezone('Asia/Seoul')
REAL_SESSION_GET = requests.Session.get   # 아래 자동 적용 픽스처가 바꾸기 전의 것

# --- Fixtures ---

@pytest.fixture
def mock_user_agent(mocker):
    """Fixture to mock UserAgent."""
    mock = mocker.patch('src.services.news_crawler_zdnet.UserAgent')
    mock.return_value.random = 'test-user-agent'
    return mock

@pytest.fixture(autouse=True)
def mock_sleep(mocker):
    """재시도 대기(time.sleep)로 테스트가 느려지지 않도록 목 처리한다."""
    return mocker.patch('src.services.news_crawler_zdnet.time.sleep')

@pytest.fixture(autouse=True)
def session_get_to_requests_get(mocker):
    """ZDNet 크롤러의 세션 요청을 requests.get 으로 넘겨, 테스트가 건 requests.get 대역이 같은 인자로 불리게 한다."""
    mocker.patch('requests.Session.get', lambda self, url, **kwargs: requests.get(url, **kwargs))

@pytest.fixture
def crawler(mock_user_agent):
    """Fixture to create a NewsCrawler_ZDNet instance."""
    return NewsCrawler_ZDNet(base_url=BASE_URL)

# --- Test Cases for NewsCrawler_ZDNet Class ---

def test_init(crawler):
    """Test crawler initialization."""
    assert crawler.base_url == BASE_URL
    assert "User-Agent" in crawler.headers
    assert crawler.headers['User-Agent'] == 'test-user-agent'
    assert isinstance(crawler.start_date, dt.datetime)
    assert isinstance(crawler.end_date, dt.datetime)

def test_set_target_date_range(crawler):
    """Test setting the target date range."""
    start = KST.localize(dt.datetime(2024, 1, 1))
    end = KST.localize(dt.datetime(2024, 1, 31))
    crawler.set_target_date_range(start, end)
    assert crawler.start_date == start
    assert crawler.end_date == end

def test_parse_date(crawler):
    """Test parsing of ZDNet's specific date format."""
    valid_date_str = "2025.05.23 AM 11:22"
    expected_dt = dt.datetime(2025, 5, 23, 11, 22)
    assert crawler._parse_date(valid_date_str) == expected_dt

    invalid_date_str = "invalid-date"
    assert crawler._parse_date(invalid_date_str) == PARSE_FAILED_DATETIME

def test_parse_date_from_link(crawler):
    """Test parsing date from an article link."""
    valid_link = "/news/article.html?no=20250628100000"
    expected_dt = dt.datetime(2025, 6, 28, 10, 0, 0)
    assert crawler._parse_date_from_link(valid_link) == expected_dt

    invalid_link = "/news/article.html?id=123"
    assert crawler._parse_date_from_link(invalid_link) == PARSE_FAILED_DATETIME

    # no= 값이 14자리 타임스탬프가 아닌 경우에도 예외 없이 실패 값을 반환해야 한다.
    malformed_link = "/news/article.html?no=12345"
    assert crawler._parse_date_from_link(malformed_link) == PARSE_FAILED_DATETIME

@patch('src.services.news_crawler_zdnet.requests.get')
def test_fetch_articles(mock_get, crawler):
    """Test fetching and filtering articles from a list page."""
    # Mock HTML for the article list page
    mock_html = """
    <html><body>
        <div class="newsPost">
            <a href="/news/article.html?no=20250628100000"></a>
            <div class="assetText"><h3>Article In Range</h3></div>
            <p class="byline"><span>2025.06.28 AM 10:00</span></p>
        </div>
        <div class="newsPost">
            <a href="/news/article.html?no=20230101120000"></a>
            <div class="assetText"><h3>Article Out of Range</h3></div>
            <p class="byline"><span>2023.01.01 PM 12:00</span></p>
        </div>
        <div class="sub_news">
            <a href="/news/article.html?no=20250628110000">Sub News In Range</a>
        </div>
        <div class="top_news">
            <a href="/news/article.html?no=20250628120000">Top News In Range</a>
        </div>
    </body></html>
    """
    mock_response = MagicMock()
    mock_response.text = mock_html
    mock_response.raise_for_status.return_value = None
    mock_get.return_value = mock_response

    # Set a date range that includes the test articles
    start_date = KST.localize(dt.datetime(2025, 6, 27))
    end_date = KST.localize(dt.datetime(2025, 6, 29))
    crawler.set_target_date_range(start_date, end_date)

    articles = crawler.fetch_articles(max_pages=1)

    mock_get.assert_called_once_with(BASE_URL, headers=crawler.headers, timeout=10)
    assert len(articles) == 3
    assert articles[0]['title'] == "Article In Range"
    assert articles[0]['published_date'] == "2025-06-28"
    assert articles[1]['title'] == "Sub News In Range"
    assert articles[2]['title'] == "Top News In Range"
    assert all('https://zdnet.co.kr' in a['url'] for a in articles)

@patch('src.services.news_crawler_zdnet.requests.get')
def test_fetch_articles_skips_unparsable_dates(mock_get, crawler):
    """날짜를 파싱할 수 없는 기사는 예외 없이 건너뛰고 나머지 기사는 수집되어야 한다."""
    mock_html = """
    <html><body>
        <div class="newsPost">
            <a href="/news/article.html?no=20250628100000"></a>
            <div class="assetText"><h3>Broken Date Article</h3></div>
            <p class="byline"><span>날짜아님</span></p>
        </div>
        <div class="newsPost">
            <a href="/news/article.html?no=20250628100000"></a>
            <div class="assetText"><h3>Article In Range</h3></div>
            <p class="byline"><span>2025.06.28 AM 10:00</span></p>
        </div>
        <div class="sub_news">
            <a href="/news/article.html?id=123">Sub News Without Timestamp</a>
        </div>
    </body></html>
    """
    mock_response = MagicMock()
    mock_response.text = mock_html
    mock_response.raise_for_status.return_value = None
    mock_get.return_value = mock_response

    crawler.set_target_date_range(KST.localize(dt.datetime(2025, 6, 27)),
                                  KST.localize(dt.datetime(2025, 6, 29)))

    articles = crawler.fetch_articles()

    assert [a['title'] for a in articles] == ["Article In Range"]

@patch('src.services.news_crawler_zdnet.requests.get')
def test_fetch_article_content(mock_get, crawler):
    """Test fetching and cleaning individual article content."""
    mock_html = """
    <html><body>
        <div id="articleBody">
            <h1>Main Title</h1>
            <p>This is the first paragraph.</p>
            <script>console.log("removed");</script>
            <p>This is the second paragraph.</p>
            <h2>관련기사</h2>
            <p>This paragraph after the related heading should stay.</p>
        </div>
    </body></html>
    """
    mock_response = MagicMock()
    mock_response.text = mock_html
    mock_response.raise_for_status.return_value = None
    mock_get.return_value = mock_response

    content = crawler.fetch_article_content("http://fake.url/article")

    mock_get.assert_called_once_with("http://fake.url/article", headers=crawler.headers, timeout=10)
    assert "Main Title" in content
    assert "This is the first paragraph." in content
    assert "This is the second paragraph." in content
    assert "This paragraph after the related heading should stay." in content
    assert "removed" not in content   # script 글
    assert "관련기사" not in content

@patch('src.services.news_crawler_zdnet.requests.get')
def test_fetch_article_content_not_found(mock_get, crawler):
    """Test handling for when article content container is not found."""
    mock_html = "<html><body><p>No article body here.</p></body></html>"
    mock_response = MagicMock()
    mock_response.text = mock_html
    mock_response.raise_for_status.return_value = None
    mock_get.return_value = mock_response

    content = crawler.fetch_article_content("http://fake.url/article")
    assert content == "기사 내용을 찾을 수 없습니다."

REQUEST_ERROR_MESSAGE = "요청 오류로 기사 내용을 찾을 수 없습니다."
TIMEOUT_MESSAGE = "타임아웃으로 기사 내용을 찾을 수 없습니다."

@patch('src.services.news_crawler_zdnet.requests.get')
def test_fetch_article_content_http_error(mock_get, crawler):
    """HTTPError(404/5xx)가 나도 예외 없이 고정 문구를 반환하고, 예외 메시지는 반환값에 섞이지 않아야 한다."""
    url = "http://fake.url/article"
    mock_response = MagicMock()
    mock_response.raise_for_status.side_effect = requests.exceptions.HTTPError(
        f"404 Client Error: Not Found for url: {url}")
    mock_get.return_value = mock_response

    content = crawler.fetch_article_content(url)

    mock_get.assert_called_once_with(url, headers=crawler.headers, timeout=10)
    assert content == REQUEST_ERROR_MESSAGE

@patch('src.services.news_crawler_zdnet.requests.get')
def test_fetch_article_content_connection_error(mock_get, crawler):
    """ConnectionError 가 나도 예외 없이 고정 문구를 반환하고, 예외 메시지는 반환값에 섞이지 않아야 한다."""
    url = "http://fake.url/article"
    mock_get.side_effect = requests.exceptions.ConnectionError(
        f"HTTPSConnectionPool(host='fake.url'): Max retries exceeded with url: {url}")

    content = crawler.fetch_article_content(url)

    assert content == REQUEST_ERROR_MESSAGE

@patch('src.services.news_crawler_zdnet.requests.get')
def test_fetch_article_content_timeout_keeps_timeout_message(mock_get, crawler):
    """ReadTimeout 은 새 RequestException 분기에 가려지지 않고 기존 타임아웃 문구를 반환해야 한다."""
    mock_get.side_effect = requests.exceptions.ReadTimeout("read timed out")

    content = crawler.fetch_article_content("http://fake.url/article")

    assert content == TIMEOUT_MESSAGE
    assert content != REQUEST_ERROR_MESSAGE

# --- Test Cases for retry on timeout ---

@patch('src.services.news_crawler_zdnet.requests.get')
def test_fetch_articles_retries_after_timeout(mock_get, crawler, mock_sleep):
    """목록 페이지 요청이 타임아웃 나면 재시도하고, 재시도가 성공하면 정상적으로 기사를 수집해야 한다."""
    mock_response = MagicMock()
    mock_response.text = """
    <html><body>
        <div class="newsPost">
            <a href="/news/view.html?no=20250628100000"></a>
            <div class="assetText"><h3>Article In Range</h3></div>
            <p class="byline"><span>2025.06.28 AM 10:00</span></p>
        </div>
    </body></html>
    """
    mock_get.side_effect = [requests.exceptions.ReadTimeout("read timed out"), mock_response]
    crawler.set_target_date_range(KST.localize(dt.datetime(2025, 6, 27)),
                                  KST.localize(dt.datetime(2025, 6, 29)))

    articles = crawler.fetch_articles(max_pages=1)

    assert mock_get.call_count == 2
    mock_sleep.assert_called_once()
    assert [a['title'] for a in articles] == ["Article In Range"]

@patch('src.services.news_crawler_zdnet.requests.get')
def test_fetch_articles_skips_when_all_retries_time_out(mock_get, crawler):
    """재시도까지 모두 타임아웃이면 예외 없이 빈 목록을 반환해 해당 섹션을 건너뛰어야 한다."""
    mock_get.side_effect = requests.exceptions.ReadTimeout("read timed out")

    articles = crawler.fetch_articles()

    assert articles == []
    assert mock_get.call_count == MAX_REQUEST_ATTEMPTS

@patch('src.services.news_crawler_zdnet.requests.get')
def test_fetch_articles_does_not_retry_http_error(mock_get, crawler):
    """HTTP 오류(4xx/5xx)는 재시도하지 않고 바로 건너뛰어야 한다."""
    mock_response = MagicMock()
    mock_response.raise_for_status.side_effect = requests.exceptions.HTTPError("404 Client Error")
    mock_get.return_value = mock_response

    articles = crawler.fetch_articles()

    assert articles == []
    mock_get.assert_called_once()

@patch('src.services.news_crawler_zdnet.requests.get')
def test_fetch_article_content_retries_after_timeout(mock_get, crawler):
    """본문 요청이 타임아웃 나도 재시도가 성공하면 본문을 반환해야 한다."""
    mock_response = MagicMock()
    mock_response.text = '<html><body><div id="articleBody"><p>Body text.</p></div></body></html>'
    mock_get.side_effect = [requests.exceptions.ConnectTimeout("connect timed out"), mock_response]

    content = crawler.fetch_article_content("http://fake.url/article")

    assert mock_get.call_count == 2
    assert content == "Body text."

@patch('src.services.news_crawler_zdnet.json.dump')
@patch('src.services.news_crawler_zdnet.open', new_callable=mock_open)
@patch('src.services.news_crawler_zdnet.requests.get')
def test_main_does_not_exit_when_list_page_times_out(mock_get, mock_file_open, mock_json_dump, mock_user_agent):
    """목록 페이지가 계속 타임아웃 나도 main 은 sys.exit 하지 않고 빈 목록을 저장해야 한다."""
    mock_get.side_effect = requests.exceptions.ReadTimeout("read timed out")

    zdnet_main(target_section="반도체", base_ymd="20250628")  # SystemExit 이 나면 테스트 실패

    mock_json_dump.assert_called_once()
    assert mock_json_dump.call_args.args[0] == []

# --- Test Cases for main Function ---

@patch('src.services.news_crawler_zdnet.NewsCrawler_ZDNet')
@patch('src.services.news_crawler_zdnet.open', new_callable=mock_open)
@patch('src.services.news_crawler_zdnet.json.dump')
def test_main_success(mock_json_dump, mock_file_open, MockCrawler, mock_user_agent):
    """Test the main function's success path."""
    # Mock crawler instance and its methods
    mock_crawler_instance = MagicMock()
    mock_crawler_instance.fetch_articles.return_value = [
        {'title': 'Test Article', 'url': 'http://fake.url', 'published_date': '2024-01-01', 'content': ''}
    ]
    mock_crawler_instance.fetch_article_content.return_value = "Full article content."
    MockCrawler.return_value = mock_crawler_instance

    # Run the main function
    zdnet_main(target_section="반도체", base_ymd="20240101")

    # Assertions
    MockCrawler.assert_called_once_with("https://zdnet.co.kr/news/?lstcode=0050")
    mock_crawler_instance.set_target_date_range.assert_called_once()
    mock_crawler_instance.fetch_articles.assert_called_once()
    mock_crawler_instance.fetch_article_content.assert_called_once_with('http://fake.url')

    # Check file writing
    expected_filepath = os.path.join(pjt_home_path, 'data/zdnet_semiconductor_articles.json')
    mock_file_open.assert_called_once_with(expected_filepath, 'w', encoding='utf-8')
    
    # Check that json.dump was called with the updated content
    expected_data = [{'title': 'Test Article', 'url': 'http://fake.url', 'published_date': '2024-01-01', 'content': 'Full article content.'}]
    mock_json_dump.assert_called_once_with(expected_data, mock_file_open(), ensure_ascii=False, indent=2)

@patch('src.services.news_crawler_zdnet.NewsCrawler_ZDNet')
@patch('sys.exit')
def test_main_exception(mock_exit, MockCrawler, mock_user_agent):
    """Test the main function's exception handling."""
    # Configure the mock crawler's method to raise an exception
    mock_crawler_instance = MagicMock()
    mock_crawler_instance.fetch_articles.side_effect = Exception("Test exception")
    MockCrawler.return_value = mock_crawler_instance

    # Run main and assert that sys.exit(1) is called
    zdnet_main(target_section="반도체", base_ymd="20240101")
    mock_exit.assert_called_once_with(1)

@patch('src.services.news_crawler_zdnet.json.dump')
@patch('src.services.news_crawler_zdnet.open', new_callable=mock_open)
@patch('src.services.news_crawler_zdnet.requests.get')
def test_main_continues_when_one_article_fetch_fails(mock_get, mock_file_open, mock_json_dump, mock_user_agent):
    """기사 한 건의 본문 요청이 HTTPError 여도 main 은 종료하지 않고 두 기사를 모두 저장해야 한다.

    크롤러 클래스는 목 처리하지 않아 fetch_article_content 가 실제로 실행된다.
    requests.get 과 파일 쓰기(open, json.dump)만 목 처리한다.
    """
    list_html = """
    <html><body>
        <div class="newsPost">
            <a href="/news/view.html?no=20250628100000"></a>
            <div class="assetText"><h3>Failing Article</h3></div>
            <p class="byline"><span>2025.06.28 AM 10:00</span></p>
        </div>
        <div class="newsPost">
            <a href="/news/view.html?no=20250628110000"></a>
            <div class="assetText"><h3>Good Article</h3></div>
            <p class="byline"><span>2025.06.28 AM 11:00</span></p>
        </div>
    </body></html>
    """
    failing_url = "https://zdnet.co.kr/news/view.html?no=20250628100000"
    good_url = "https://zdnet.co.kr/news/view.html?no=20250628110000"

    def fake_get(url, **kwargs):
        response = MagicMock()
        if url == BASE_URL:
            response.text = list_html
        elif url == BASE_URL + "&page=2":
            response.text = "<html><body></body></html>"
        elif url == failing_url:
            response.raise_for_status.side_effect = requests.exceptions.HTTPError(
                f"500 Server Error: Internal Server Error for url: {url}")
        elif url == good_url:
            response.text = '<html><body><div id="articleBody"><p>Good body text.</p></div></body></html>'
        else:
            raise AssertionError(f"unexpected url: {url}")
        return response

    mock_get.side_effect = fake_get

    zdnet_main(target_section="반도체", base_ymd="20250628")  # SystemExit 이 나면 테스트 실패

    expected_filepath = os.path.join(pjt_home_path, 'data/zdnet_semiconductor_articles.json')
    mock_file_open.assert_called_once_with(expected_filepath, 'w', encoding='utf-8')
    mock_json_dump.assert_called_once()
    saved_articles = mock_json_dump.call_args.args[0]
    assert [a['url'] for a in saved_articles] == [failing_url, good_url]
    assert saved_articles[0]['content'] == REQUEST_ERROR_MESSAGE
    assert saved_articles[1]['content'] == "Good body text."

def test_main_content_snippet_log_is_first_100_chars(mocker, caplog, mock_user_agent):
    """100자를 넘는 본문은 로그에 앞 100자까지만 찍고, 저장되는 content 는 전체 본문이다."""
    from src.services import news_crawler_zdnet
    content = "A" * 100 + "B" * 150
    MockCrawler = mocker.patch('src.services.news_crawler_zdnet.NewsCrawler_ZDNet')
    MockCrawler.return_value.fetch_articles.return_value = [
        {'title': 'Test Article', 'url': 'http://fake.url', 'published_date': '2024-01-01', 'content': ''}
    ]
    MockCrawler.return_value.fetch_article_content.return_value = content
    mocker.patch('src.services.news_crawler_zdnet.open', mock_open())
    mock_json_dump = mocker.patch('src.services.news_crawler_zdnet.json.dump')
    caplog.set_level("INFO", logger=news_crawler_zdnet.logger.name)

    zdnet_main(target_section="반도체", base_ymd="20240101")

    snippets = [r.getMessage() for r in caplog.records if r.getMessage().startswith("Content Snippet")]
    assert snippets == ["Content Snippet (first 100 chars): " + "A" * 100 + "..."]
    assert mock_json_dump.call_args.args[0][0]['content'] == content

# --- I3-2 단계 3: 공통 도우미 ---
# 화면은 ZDNet 실제 화면의 태그·id·class 구조만 옮기고 글은 지어낸 것이다.

VIEW_URL = "https://zdnet.co.kr/view/?no="
ARTICLE_URL = VIEW_URL + "20261224094010"
OUT_OF_RANGE = "2026.12.21 PM 11:59"

@pytest.fixture
def ranged_crawler(crawler):
    """수집 기간이 2026-12-22 00:00 ~ 12-25 00:00 (기준 일자 20261224) 인 크롤러"""
    crawler.set_target_date_range(KST.localize(dt.datetime(2026, 12, 22)), KST.localize(dt.datetime(2026, 12, 25)))
    return crawler

@pytest.fixture
def mock_get(mocker):
    """requests.get 대역"""
    return mocker.patch('src.services.news_crawler_zdnet.requests.get')

@pytest.fixture
def crawler_log(caplog):
    """크롤러 로그를 INFO 부터 받는 caplog"""
    caplog.set_level("INFO", logger=news_crawler_zdnet.logger.name)
    return caplog

def news_post(no, date="2026.12.24 AM 09:46", title=None, reporter="홍길동 기자"):
    """데스크톱 목록 항목 하나. date 가 None 이면 p.byline 이 없다."""
    byline = "" if date is None else f'<p class="byline"><span>{date}</span>{reporter}</p>'
    return f"""
    <div class="newsPost">
      <div class="assetThumb"><a href="/view/?no={no}" title=""><figure class="img"><img src="thumb.jpg" alt=""></figure></a></div>
      <div class="assetText">
        <a href="/view/?no={no}"><h3>{title or f"지어낸 기사 제목 {no}"}</h3><p>지어낸 요약 문장이다.</p></a>
        {byline}
      </div>
    </div>
    """

def mobile_item(class_name, no, title, reporter="전화평 기자", time_text="3시간 전"):
    """모바일 목록 항목 하나. 제목이 링크와 div.txt 에 두 번 있고 기자·시간이 이어진다."""
    return f"""
    <div class="{class_name}">
      <a href="/view/?no={no}" class="itemLink" title="">{title}</a>
      <div class="img"><img src="thumb.jpg" alt=""></div>
      <div class="txt"><h2>{title}</h2><p><span>{reporter}</span><i class="icon-time"></i> {time_text}</p></div>
    </div>
    """

def list_page(*items):
    """목록 화면. 옆 칸(right_news_box)의 제목이 h4 이고 날짜가 없는 항목은 늘 있다."""
    return f"""
    <html><body>
      <div class="news_box">{''.join(items)}</div>
      <div class="right_news_box"><div class="newsPost">
        <div class="assetThumb"><a href="/view/?no=20261224101436" title=""><img src="thumb.jpg" alt=""></a></div>
        <div class="assetText"><a href="/view/?no=20261224101436"><h4>옆 칸 기사</h4></a></div>
      </div></div>
    </body></html>
    """

def make_response(html="", status_code=200):
    """본문과 상태 코드를 채운 진짜 Response"""
    response = requests.Response()
    response.status_code = status_code
    response.encoding = 'utf-8'
    response._content = html.encode('utf-8')
    return response

def list_responses(*pages):
    """쪽마다 항목 목록을 받아 목록 화면 응답을 차례로 만든다."""
    return [make_response(list_page(*items)) for items in pages]

def connection_errors(count=MAX_REQUEST_ATTEMPTS):
    """ConnectionError 를 count 개 만든다. 3개면 재시도까지 모두 실패하는 요청 하나다."""
    return [requests.exceptions.ConnectionError("connection refused")] * count

def requested_urls(mock_get):
    return [c.args[0] for c in mock_get.call_args_list]

def article_nos(articles):
    return [int(article['url'].removeprefix(VIEW_URL)) for article in articles]

def messages(crawler_log, level):
    return [r.getMessage() for r in crawler_log.records if r.levelname == level]

# --- Z-1, Z-2: 목록 항목의 제목과 기자 이름 ---

def test_news_post_author(mock_get, ranged_crawler):
    """기자 이름은 byline 에서 날짜를 뺀 글이다. byline 이 없는 항목은 날짜가 없어 건너뛴다."""
    mock_get.return_value = make_response(list_page(
        news_post(101, reporter="이기종 기자"),
        news_post(102, reporter='<a href="/reporter/?lstcode=abc">김윤희 기자</a>'),
        news_post(103, date=None),
        news_post(104, reporter=""),
        news_post(105, reporter="김동원 기자 외 1명"),
    ))

    articles = ranged_crawler.fetch_articles(max_pages=1)

    assert [(a['url'], a['author']) for a in articles] == [
        (VIEW_URL + "101", "이기종"), (VIEW_URL + "102", "김윤희"), (VIEW_URL + "104", ""),
        (VIEW_URL + "105", "김동원")]
    assert all(list(a) == ['title', 'url', 'published_date', 'author', 'content'] for a in articles)

def test_mobile_item_title_is_not_repeated(mock_get, ranged_crawler):
    """모바일 형태 항목의 제목은 h2 글만 쓰고(제목 반복·기자·시간 없음), 두 영역에 같은 기사가 있으면 한 번만 남긴다."""
    title = "지어낸 모바일 기사 제목"
    no = "20261224094010"
    mock_get.return_value = make_response("<html><body>" + mobile_item("top_news", no, title, time_text="2026.12.24")
                                          + mobile_item("sub_news top_line", no, title) + "</body></html>")

    assert ranged_crawler.fetch_articles(max_pages=1) == [
        {"title": title, "url": VIEW_URL + no, "published_date": "2026-12-24", "author": "전화평", "content": ""}]

def test_mobile_items_are_read_only_on_first_page(mock_get, ranged_crawler):
    """sub_news·top_news 는 1쪽에서만 읽는다."""
    mock_get.side_effect = [
        make_response(mobile_item("sub_news", "20261224094010", "1쪽 기사")),
        make_response(mobile_item("sub_news", "20261224085710", "2쪽 기사")
                      + mobile_item("top_news", "20261223175158", "2쪽 기사 둘")),
    ]

    assert [a['title'] for a in ranged_crawler.fetch_articles()] == ["1쪽 기사"]
    assert mock_get.call_count == 2

# --- Z-3 ~ Z-5: 쪽 넘김과 URL 중복 제거 ---

def test_paging_stops_at_page_without_article_in_range(mock_get, ranged_crawler, crawler_log):
    """기간 내 기사가 없는 쪽을 읽으면 멈춘다. 쪽마다 있는 옆 칸 항목은 WARNING 을 남기지 않는다."""
    mock_get.side_effect = list_responses([news_post(101)], [news_post(102, OUT_OF_RANGE)])

    assert article_nos(ranged_crawler.fetch_articles()) == [101]

    assert requested_urls(mock_get) == [BASE_URL, BASE_URL + "&page=2"]
    assert messages(crawler_log, "WARNING") == []
    assert messages(crawler_log, "INFO").count("skip article post...") == 2

def test_paging_stops_quietly_at_page_without_items(mock_get, ranged_crawler, crawler_log):
    """항목이 없는 화면은 1쪽에서만 WARNING 을 남기고, 2쪽부터는 조용히 멈춘다."""
    empty_page = make_response("<html><body></body></html>")
    mock_get.side_effect = [*list_responses([news_post(101)]), empty_page]
    assert article_nos(ranged_crawler.fetch_articles()) == [101]
    assert mock_get.call_count == 2
    assert "Not Found both news_posts and sub_news" not in messages(crawler_log, "WARNING")

    mock_get.side_effect = [empty_page]
    assert ranged_crawler.fetch_articles() == []
    assert "Not Found both news_posts and sub_news" in messages(crawler_log, "WARNING")

def test_paging_stops_at_given_limit_with_warning(mock_get, ranged_crawler, crawler_log):
    """기간 내 기사가 계속 나오면 상한에서 멈추고 WARNING 을 남긴다."""
    mock_get.side_effect = list_responses(*[[news_post(100 + page)] for page in range(1, 6)])

    assert article_nos(ranged_crawler.fetch_articles(max_pages=3)) == [101, 102, 103]

    assert mock_get.call_count == 3
    assert (f"쪽수 상한(3쪽)에 닿았습니다. 수집 기간의 기사가 더 있을 수 있습니다: {BASE_URL}&page=3"
            in messages(crawler_log, "WARNING"))

def test_paging_default_limit(mock_get, ranged_crawler):
    """인자 없이 부르면 ZDNET_MAX_PAGES 쪽까지 읽는다."""
    assert ZDNET_MAX_PAGES == 8
    mock_get.side_effect = list_responses(*[[news_post(100 + page)] for page in range(1, 11)])

    assert article_nos(ranged_crawler.fetch_articles()) == list(range(101, 109))

    assert requested_urls(mock_get) == [BASE_URL] + [f"{BASE_URL}&page={page}" for page in range(2, 9)]

@pytest.mark.parametrize("base_url, expected", [
    ("https://zdnet.co.kr/news/?lstcode=0057&page=1", "https://zdnet.co.kr/news/?lstcode=0057&page=2"),
    ("https://zdnet.co.kr/news/?lstcode=0050", "https://zdnet.co.kr/news/?lstcode=0050&page=2"),
    ("https://zdnet.co.kr/newskey/?lstcode=%EB%B0%B0%ED%84%B0%EB%A6%AC",
     "https://zdnet.co.kr/newskey/?lstcode=%EB%B0%B0%ED%84%B0%EB%A6%AC&page=2"),
], ids=["replace", "append", "newskey"])
def test_page_url(mock_user_agent, base_url, expected):
    """1쪽은 받은 주소 그대로이고, 2쪽부터 page 값을 바꾸거나 붙인다."""
    crawler = NewsCrawler_ZDNet(base_url)
    assert crawler._page_url(1) == base_url
    assert crawler._page_url(2) == expected

def test_paging_stops_when_page_repeats(mock_get, ranged_crawler):
    """쪽 번호를 무시하고 같은 화면을 주는 목록에서도 멈추고, 같은 URL 은 한 번만 남긴다."""
    mock_get.side_effect = list_responses(*[[news_post(101), news_post(102)]] * 3)

    assert article_nos(ranged_crawler.fetch_articles()) == [101, 102]
    assert mock_get.call_count == 2

def test_failed_page_is_skipped(mock_get, ranged_crawler):
    """2쪽 요청만 실패하면 건너뛰고 3쪽을 읽는다."""
    page1, page3, page4 = list_responses([news_post(101)], [news_post(103)], [news_post(104, OUT_OF_RANGE)])
    mock_get.side_effect = [page1, *connection_errors(), page3, page4]

    assert article_nos(ranged_crawler.fetch_articles()) == [101, 103]

def test_paging_stops_after_two_failed_pages(mock_get, ranged_crawler):
    """실패가 두 쪽 이어지면 상한이 남아 있어도 멈춘다."""
    page1, page4 = list_responses([news_post(101)], [news_post(104)])
    mock_get.side_effect = [page1, *connection_errors(), *connection_errors(), page4]

    assert article_nos(ranged_crawler.fetch_articles()) == [101]
    assert requested_urls(mock_get)[-1] == BASE_URL + "&page=3"

def test_first_page_failure_returns_empty_list(mock_get, ranged_crawler):
    """1쪽 요청이 재시도까지 실패하면 2쪽을 요청하지 않고 빈 목록을 돌려준다."""
    mock_get.side_effect = connection_errors() + list_responses([news_post(102)])

    assert ranged_crawler.fetch_articles() == []
    assert requested_urls(mock_get) == [BASE_URL] * MAX_REQUEST_ATTEMPTS

def test_paging_stops_at_first_page_without_article_in_range(mock_get, ranged_crawler):
    """1쪽에 기간 내 기사가 없으면 2쪽을 요청하지 않는다."""
    mock_get.side_effect = list_responses([news_post(101, OUT_OF_RANGE)], [news_post(102)])

    assert ranged_crawler.fetch_articles() == []
    assert mock_get.call_count == 1

def test_old_featured_posts_do_not_stop_paging(mock_get, ranged_crawler):
    """1쪽 앞의 오래된 주요 기사 6건은 결과에서 빠질 뿐, 뒤의 기간 내 기사와 쪽 넘김에 영향을 주지 않는다."""
    featured = [news_post(no, "2026.11.24 AM 09:07") for no in range(1, 7)]
    mock_get.side_effect = list_responses(
        featured + [news_post(no) for no in range(101, 121)],
        [news_post(no, OUT_OF_RANGE) for no in range(201, 221)],
    )

    assert article_nos(ranged_crawler.fetch_articles()) == list(range(101, 121))
    assert mock_get.call_count == 2

def test_same_url_keeps_first_item(mock_get, ranged_crawler):
    """한 화면에 같은 URL 이 두 번 있으면 먼저 나온 항목만 남긴다."""
    mock_get.return_value = make_response(list_page(
        news_post(101, title="먼저 나온 제목"), news_post(101, title="나중에 나온 제목")))

    assert [a['title'] for a in ranged_crawler.fetch_articles()] == ["먼저 나온 제목"]

# --- Z-6 ~ Z-8: 기사 본문 ---

ARTICLE_LINES = ["첫 문단이다.", "둘째 문단이다.", "지어낸 소제목", "셋째 문단이다.", "넷째 문단이다.", "다섯째 문단이다."]

DESKTOP_ARTICLE_HTML = """
<html><body><nav>메뉴 글</nav><div class="view_cont" id="articleBody"><div id="content-1">
  <div class="view_ad"><iframe src="https://ad.example"></iframe>광고 글</div>
  <p>첫 문단이다.</p><p>둘째&nbsp;문단이다.</p>
  <figure class="view_cont_img_jpg"><span class="img"><img src="p.jpg"></span><figcaption>지어낸 사진 설명</figcaption></figure>
  <blockquote class="style4"><p><b>지어낸 소제목</b></p></blockquote>
  <p>셋째 문단이다.</p>
  <h2><span>관련기사</span></h2>
  <div class="news_box connect"><ul>
    <li><a href="/view/?no=1">관련 글 하나</a></li><li><a href="/view/?no=2">관련 글 둘</a></li>
    <li><a href="/view/?no=3">관련 글 셋</a></li><li><a href="/view/?no=4">관련 글 넷</a></li>
  </ul></div>
  <figure class="view_cont_img_jpg"><img src="q.jpg"><figcaption>지어낸 사진 설명 둘</figcaption></figure>
  <p>넷째 문단이다.</p><p>다섯째 문단이다.</p>
  <div class="mt_bn_box"><script>var adScript = 1;</script></div>
</div></div></body></html>
"""
MOBILE_ARTICLE_HTML = """
<html><body><nav>메뉴 글</nav><div class="sub_view_cont"><div id="content">
  <p>첫 문단이다.</p><p>둘째&nbsp;문단이다.</p>
  <script>var adScript = 1;</script>
  <div class="img"><img src="p.jpg"><span>지어낸 사진 설명</span></div>
  <div><iframe src="https://ad.example"></iframe></div>
  <blockquote class="style4"><p><b>지어낸 소제목</b></p></blockquote>
  <p>셋째 문단이다.</p>
  <div class="img"><img src="q.jpg"><span>지어낸 사진 설명 둘</span></div>
  <p>넷째 문단이다.</p><p>다섯째 문단이다.</p>
  <div class="reporter_list"><div class="reporter_info"><strong>권봉석 기자</strong><a href="#"></a><a href="#">기자 페이지 구독</a></div></div>
  <div class="like_box"><iframe class="like_l" src="https://like.example"></iframe>좋아요</div>
</div></div></body></html>
"""

@pytest.mark.parametrize("html", [DESKTOP_ARTICLE_HTML, MOBILE_ARTICLE_HTML], ids=["desktop", "mobile"])
def test_article_paragraphs_appear_once(mock_get, crawler, html):
    """두 화면 모두 본문 문단만 한 줄씩 한 번 나온다. "관련기사" 제목 뒤의 문단도 남고, 광고·사진 설명·기자 소개는 없다."""
    mock_get.return_value = make_response(html)

    assert crawler.fetch_article_content(ARTICLE_URL).split("\n") == ARTICLE_LINES

def test_paragraph_with_more_word_and_links_is_kept(mock_get, crawler):
    """본문 문단에 "더보기" 같은 낱말과 링크 3개가 있어도 문단이 남는다."""
    mock_get.return_value = make_response("""
        <html><body><div id="articleBody"><div>
          <p>앱의 더보기 메뉴에서 <a href="#">하나</a>, <a href="#">둘</a>, <a href="#">셋</a>을 고른다.</p>
          <h3>관련기사 제도가 바뀐다</h3>
        </div></div></body></html>""")

    assert crawler.fetch_article_content(ARTICLE_URL) == "앱의 더보기 메뉴에서 하나, 둘, 셋을 고른다.\n관련기사 제도가 바뀐다"

# --- Z-9: 연속 실패 차단 ---

@pytest.mark.parametrize("outcome, expected", [
    (requests.exceptions.ReadTimeout("read timed out"), TIMEOUT_MESSAGE),
    (make_response(status_code=503), REQUEST_ERROR_MESSAGE),
], ids=["read_timeout", "http_503"])
def test_article_requests_stop_after_three_failures(mock_get, crawler, crawler_log, outcome, expected):
    """재시도까지 실패한 기사가 3건 이어지면 그 뒤로는 요청하지 않고, 차단했다는 ERROR 는 한 번만 남긴다."""
    mock_get.side_effect = [outcome] * 9

    assert [crawler.fetch_article_content(ARTICLE_URL) for _ in range(3)] == [expected] * 3
    assert mock_get.call_count == 9   # 기사마다 3번 시도

    assert [crawler.fetch_article_content(ARTICLE_URL) for _ in range(2)] == [REQUEST_ERROR_MESSAGE] * 2
    assert mock_get.call_count == 9
    assert [m for m in messages(crawler_log, "ERROR") if "남은 기사는 요청하지 않습니다" in m] == [
        f"기사 요청이 3번 이어서 실패해 이 섹션의 남은 기사는 요청하지 않습니다: {BASE_URL}"]

def test_article_success_resets_failure_count(mock_get, crawler):
    """실패 2건 뒤에 성공하면 다시 3건이 이어져야 차단한다."""
    ok = make_response(DESKTOP_ARTICLE_HTML)
    mock_get.side_effect = [*connection_errors(6), ok, *connection_errors(6), ok]

    contents = [crawler.fetch_article_content(ARTICLE_URL) for _ in range(6)]

    failed, text = REQUEST_ERROR_MESSAGE, "\n".join(ARTICLE_LINES)
    assert contents == [failed, failed, text, failed, failed, text]

def test_http_404_does_not_block_article_requests(mock_get, crawler):
    """재시도하지 않는 오류(404)는 3건이 이어져도 다음 기사를 요청한다."""
    mock_get.side_effect = [make_response(status_code=404)] * 3 + [make_response(DESKTOP_ARTICLE_HTML)]

    contents = [crawler.fetch_article_content(ARTICLE_URL) for _ in range(4)]

    assert contents == [REQUEST_ERROR_MESSAGE] * 3 + ["\n".join(ARTICLE_LINES)]

# --- Z-10: main 의 저장 항목과 수집 집계 로그 ---

@pytest.fixture
def run_main(mocker, mock_user_agent):
    """파일 쓰기를 대역으로 바꾸고 main("반도체", "20261224") 를 부른 뒤 저장하려던 항목을 돌려준다."""
    mocker.patch('src.services.news_crawler_zdnet.open', mock_open())
    mock_json_dump = mocker.patch('src.services.news_crawler_zdnet.json.dump')

    def run():
        zdnet_main(target_section="반도체", base_ymd="20261224")
        return mock_json_dump.call_args.args[0]
    return run

def test_main_saves_author_and_logs_summary(mock_get, run_main, crawler_log):
    """목록부터 본문까지 채운 항목을 저장하고, 본문이 빈 기사 수를 집계 로그에 남긴다."""
    pages = {
        BASE_URL: list_page(news_post(101), news_post(102, "2026.12.22 AM 08:00", reporter="")),
        BASE_URL + "&page=2": list_page(news_post(103, OUT_OF_RANGE)),
        VIEW_URL + "101": DESKTOP_ARTICLE_HTML,
        VIEW_URL + "102": '<html><body><div id="articleBody"></div></body></html>',
    }
    mock_get.side_effect = lambda url, **kwargs: make_response(pages[url])

    assert run_main() == [
        {"title": "지어낸 기사 제목 101", "url": VIEW_URL + "101", "published_date": "2026-12-24",
         "author": "홍길동", "content": "\n".join(ARTICLE_LINES)},
        {"title": "지어낸 기사 제목 102", "url": VIEW_URL + "102", "published_date": "2026-12-22",
         "author": "", "content": ""},
    ]
    summaries = [(r.levelname, r.getMessage()) for r in crawler_log.records if r.getMessage().startswith("[수집 집계]")]
    assert summaries == [
        ("INFO", "[수집 집계] zdnet_semiconductor_articles.json: 기간 내 기사 2건, 본문 빈 기사 1건")]

def test_main_warns_when_no_article(mock_get, run_main, crawler_log):
    """기간 내 기사가 없으면 빈 목록을 저장하고 집계 로그를 WARNING 으로 남긴다. 파일 이름이 없던 예전 문구는 쓰지 않는다."""
    mock_get.return_value = make_response(list_page(news_post(101, OUT_OF_RANGE)))

    assert run_main() == []

    warnings = messages(crawler_log, "WARNING")
    assert "[수집 집계] zdnet_semiconductor_articles.json: 기간 내 기사 0건, 본문 빈 기사 0건" in warnings
    assert not [m for m in warnings if m.startswith("No recent")]

# --- I3-2 단계 3 독립 검증: 검토 중점(5.2)의 경계·실패 경로 ---

LIMIT_WARNING = "쪽수 상한"

def limit_warnings(crawler_log):
    return [m for m in messages(crawler_log, "WARNING") if m.startswith(LIMIT_WARNING)]

def article_page(inner):
    return make_response(f'<html><body><div id="articleBody"><div>{inner}</div></div></body></html>')

# 본문에서 지우는 태그 5종과 선택자 6종을 하나씩 확인한다(한 화면에 섞으면 빠진 것이 가려진다).

@pytest.mark.parametrize("tag", ["script", "style", "iframe", "figure", "figcaption"])
def test_article_removes_unwanted_tag(mock_get, crawler, tag):
    mock_get.return_value = article_page(f"<p>앞 문단</p><{tag}>지울 글</{tag}><p>뒤 문단</p>")

    assert crawler.fetch_article_content(ARTICLE_URL) == "앞 문단\n뒤 문단"

@pytest.mark.parametrize("class_name", [
    "view_ad", "mt_bn_box", "news_box connect", "news_box", "reporter_list", "like_box", "img",
])
def test_article_removes_unwanted_block(mock_get, crawler, class_name):
    mock_get.return_value = article_page(f'<p>앞 문단</p><div class="{class_name}"><p>지울 글</p></div><p>뒤 문단</p>')

    assert crawler.fetch_article_content(ARTICLE_URL) == "앞 문단\n뒤 문단"

def test_article_keeps_block_whose_class_only_resembles_unwanted_one(mock_get, crawler):
    """선택자는 class 이름 전체로 고른다. 이름이 비슷하기만 한 칸의 글은 남는다."""
    mock_get.return_value = article_page('<div class="image_text"><p>남는 문단</p></div>')

    assert crawler.fetch_article_content(ARTICLE_URL) == "남는 문단"

@pytest.mark.parametrize("heading", [
    "<h2>관련기사</h2>", "<h3>관련기사</h3>", "<h2>관련 기사</h2>", "<h3>관련&nbsp;기사</h3>",
    "<h2>\n  <span>관련</span> <span>기사</span>\n</h2>",
], ids=["h2", "h3", "space", "nbsp", "nested"])
def test_article_removes_only_related_heading(mock_get, crawler, heading):
    """공백을 뺀 글이 "관련기사" 인 h2·h3 만 지우고, 뒤에 이어지는 형제 문단은 모두 남긴다."""
    mock_get.return_value = article_page(f"<p>앞 문단</p>{heading}<p>뒤 문단</p><p>끝 문단</p>")

    assert crawler.fetch_article_content(ARTICLE_URL) == "앞 문단\n뒤 문단\n끝 문단"

@pytest.mark.parametrize("word", ["관련기사", "관련 기사", "추천기사", "인기기사", "더보기"])
def test_article_keeps_short_block_with_former_keyword(mock_get, crawler, word):
    """낱말로 div·p 를 지우던 규칙은 없다. 짧거나 링크가 많은 칸이어도 남는다."""
    links = '<a href="#">하나</a><a href="#">둘</a><a href="#">셋</a>'
    mock_get.return_value = article_page(f"<div><p>{word}</p></div><div>{word} {links}</div>")

    assert crawler.fetch_article_content(ARTICLE_URL) == f"{word}\n{word} 하나둘셋"

# 쪽 넘김

def test_paging_default_limit_warns_with_last_page_url(mock_get, ranged_crawler, crawler_log):
    """목록이 계속 새 기간 내 기사를 줘도 기본 상한 8쪽에서 멈추고 WARNING 을 한 번 남긴다."""
    mock_get.side_effect = list_responses(*[[news_post(100 + page)] for page in range(1, 11)])

    ranged_crawler.fetch_articles()

    assert mock_get.call_count == ZDNET_MAX_PAGES
    assert limit_warnings(crawler_log) == [
        f"쪽수 상한(8쪽)에 닿았습니다. 수집 기간의 기사가 더 있을 수 있습니다: {BASE_URL}&page=8"]

@pytest.mark.parametrize("last_page", [
    [list_page(news_post(103, OUT_OF_RANGE))],
    [list_page(news_post(102))],
    [list_page()],
    connection_errors(),
], ids=["out_of_range", "repeated", "empty", "request_failed"])
def test_no_limit_warning_when_last_page_adds_nothing(mock_get, ranged_crawler, crawler_log, last_page):
    """상한 쪽에서 새 기간 내 기사를 얻지 못했으면(요청 실패 포함) 상한 WARNING 을 남기지 않는다."""
    last = [make_response(item) if isinstance(item, str) else item for item in last_page]
    mock_get.side_effect = list_responses([news_post(101)], [news_post(102)]) + last

    assert article_nos(ranged_crawler.fetch_articles(max_pages=3)) == [101, 102]
    assert requested_urls(mock_get)[-1] == BASE_URL + "&page=3"
    assert limit_warnings(crawler_log) == []

def test_paging_continues_when_failed_pages_are_not_consecutive(mock_get, ranged_crawler):
    """성공한 쪽이 사이에 있으면 실패 횟수가 0이 된다. 2·4쪽이 실패해도 5쪽까지 읽는다."""
    page1, page3, page5, page6 = list_responses(
        [news_post(101)], [news_post(103)], [news_post(105)], [news_post(106, OUT_OF_RANGE)])
    mock_get.side_effect = [page1, *connection_errors(), page3, *connection_errors(), page5, page6]

    assert article_nos(ranged_crawler.fetch_articles()) == [101, 103, 105]

def test_paging_with_pinned_post_on_every_page(mock_get, ranged_crawler, crawler_log):
    """쪽마다 되풀이되는 기간 내 고정 글은 한 번만 남고, 새 기사가 없는 쪽에서 WARNING 없이 멈춘다."""
    pinned = news_post(901)
    mock_get.side_effect = list_responses(
        [pinned, news_post(101)],
        [pinned, news_post(101), news_post(102)],
        [pinned, news_post(103, OUT_OF_RANGE)],
        [news_post(104)],
    )

    assert article_nos(ranged_crawler.fetch_articles()) == [901, 101, 102]
    assert mock_get.call_count == 3
    assert limit_warnings(crawler_log) == []

# 제목 칸(div.assetText)이 없어 읽다가 예외가 나는 항목
BROKEN_POST = '<div class="newsPost"><a href="/view/?no=1"></a></div>'

def test_page_that_cannot_be_parsed_counts_as_failed_page(mock_get, ranged_crawler):
    """2쪽을 읽다가 예외가 나면 그 쪽만 건너뛰고 3쪽을 읽는다."""
    mock_get.side_effect = list_responses(
        [news_post(101)], [BROKEN_POST], [news_post(103)], [news_post(104, OUT_OF_RANGE)])

    assert article_nos(ranged_crawler.fetch_articles()) == [101, 103]
    assert mock_get.call_count == 4

def test_first_page_that_cannot_be_parsed_ends_section(mock_get, ranged_crawler, crawler_log):
    mock_get.side_effect = list_responses([BROKEN_POST], [news_post(102)])

    assert ranged_crawler.fetch_articles() == []
    assert mock_get.call_count == 1
    assert any(m.startswith("Error fetching page 1:") for m in messages(crawler_log, "ERROR"))

@pytest.mark.parametrize("base_url, expected", [
    ("https://zdnet.co.kr/news/?lstcode=0020&page=1", "https://zdnet.co.kr/news/?lstcode=0020&page=8"),
    ("https://zdnet.co.kr/news/?page=1&lstcode=0020", "https://zdnet.co.kr/news/?page=8&lstcode=0020"),
    ("https://zdnet.co.kr/news/?lstcode=0050", "https://zdnet.co.kr/news/?lstcode=0050&page=8"),
], ids=["replace_last", "replace_first", "append"])
def test_page_url_for_later_page(mock_user_agent, base_url, expected):
    assert NewsCrawler_ZDNet(base_url)._page_url(8) == expected

# 모바일 형태 항목

def test_news_post_and_mobile_areas_share_url_dedupe(mock_get, ranged_crawler):
    """newsPost 와 sub_news 에 같은 URL 이 있으면 먼저 읽는 newsPost 만 남는다. 기자 칸이 없는 모바일 항목의 author 는 "" 다."""
    mock_get.return_value = make_response(
        list_page(news_post(20261224094010, title="데스크톱 항목 제목"))
        + mobile_item("sub_news", "20261224094010", "모바일 항목 제목")
        + '<div class="sub_news"><a href="/view/?no=20261224085710">기자 칸 없는 제목</a></div>')

    assert [(a['title'], a['author']) for a in ranged_crawler.fetch_articles(max_pages=1)] == [
        ("데스크톱 항목 제목", "홍길동"), ("기자 칸 없는 제목", "")]

# 재시도 + 연속 실패 차단

@pytest.mark.parametrize("outcome", [
    requests.exceptions.ReadTimeout("read timed out"),
    requests.exceptions.ConnectionError("connection refused"),
    503,
    429,
], ids=["read_timeout", "connection_error", "http_503", "http_429"])
def test_section_wait_is_bounded_when_site_stops_answering(mock_get, run_main, mock_sleep, outcome):
    """1쪽만 받고 그 뒤로 모두 실패하는 날: 목록 실패 2쪽 + 기사 3건에서 요청이 끝나고 대기 합은 30초다."""
    first_page = list_page(*[news_post(no) for no in range(101, 111)])

    def fake_get(url, **kwargs):
        if url == BASE_URL:
            return make_response(first_page)
        if isinstance(outcome, int):
            return make_response(status_code=outcome)
        raise outcome

    mock_get.side_effect = fake_get

    saved = run_main()

    assert requested_urls(mock_get) == (
        [BASE_URL] + [f"{BASE_URL}&page=2"] * 3 + [f"{BASE_URL}&page=3"] * 3
        + [VIEW_URL + str(no) for no in (101, 102, 103) for _ in range(3)])
    waits = [c.args[0] for c in mock_sleep.call_args_list]
    assert waits == [2, 4] * 5
    assert sum(waits) == 30
    assert len(saved) == 10
    failure_texts = {REQUEST_ERROR_MESSAGE, TIMEOUT_MESSAGE}
    assert all(a['content'] in failure_texts for a in saved[:3])
    assert [a['content'] for a in saved[3:]] == [REQUEST_ERROR_MESSAGE] * 7

def test_http_404_resets_failure_count(mock_get, crawler):
    """404 는 성공처럼 센다. 실패 2건, 404, 실패 2건 뒤에도 다음 기사를 요청한다."""
    mock_get.side_effect = [
        *connection_errors(6), make_response(status_code=404), *connection_errors(6),
        make_response(DESKTOP_ARTICLE_HTML),
    ]

    contents = [crawler.fetch_article_content(ARTICLE_URL) for _ in range(6)]

    assert contents[-1] == "\n".join(ARTICLE_LINES)
    assert mock_get.call_count == 14

def test_new_crawler_requests_again_after_another_was_blocked(mock_get, crawler):
    """차단은 크롤러 인스턴스마다다. 다음 섹션의 크롤러는 다시 요청한다."""
    mock_get.side_effect = [*connection_errors(9), make_response(DESKTOP_ARTICLE_HTML)]
    for _ in range(4):
        crawler.fetch_article_content(ARTICLE_URL)
    assert mock_get.call_count == 9

    assert NewsCrawler_ZDNet(BASE_URL).fetch_article_content(ARTICLE_URL) == "\n".join(ARTICLE_LINES)
    assert mock_get.call_count == 10

# --- I3-2 단계 4 보완: 1쪽 맨 위의 회전 목록 ---
# newskey 화면은 가장 새 기사를 회전 목록에만 싣고, /news/ 화면은 회전 목록의 기사를 newsPost 에도 싣는다.

NEWSKEY_URL = "https://zdnet.co.kr/newskey/?lstcode=%EB%B0%B0%ED%84%B0%EB%A6%AC"

def carousel_item(no, title="지어낸 회전 목록 제목", reporter="김윤희 기자", href=None, story_link=True):
    """
    회전 목록 항목 하나. 날짜 글은 없고 a.story-link 와 내용 칸의 a 가 같은 곳을 가리킨다.
    href 는 링크를 바꿀 때 쓰고 "" 이면 href 없는 a 만 둔다. title·reporter 가 None 이면 그 요소가 없다.
    """
    href = f"/view/?no={no}" if href is None else href
    attr = f'href="{href}"' if href else ""
    title_link = f'<a class="story-link hide-text" {attr}>{title or ""}</a>' if story_link else ""
    heading = "" if title is None else f"<h3>{title}</h3>"
    reporter_line = "" if reporter is None else f'<p class="top_reporter">{reporter}</p>'
    return f"""
    <div class="item item-size-medium">
      {title_link}
      <div class="bg-image"><figure class="img"><span class="img"><img alt="" src="thumb.jpg"></span></figure></div>
      <div class="content-overlay"><div class="overlay-bg"></div>
        <div class="content">
          <a {attr}><span class="tab_box">배터리</span>{heading}<p class="top_summary">지어낸 요약 한 줄.</p>{reporter_line}</a>
        </div>
      </div>
    </div>
    """

def carousel(*items):
    """목록 화면 맨 위의 회전 목록"""
    return f"""
    <div class="flexslider featured-carousel hero-carousel" id="top_slider">
      <ul class="slides"><li><div class="page">{''.join(items)}</div></li></ul>
    </div>
    """

def test_newskey_carousel_only_articles_are_collected(mock_user_agent, mock_get):
    """newskey 화면에서 회전 목록에만 있는 기간 안의 기사가 newsPost 기사 뒤에 담긴다."""
    crawler = NewsCrawler_ZDNet(NEWSKEY_URL)
    crawler.set_target_date_range(KST.localize(dt.datetime(2026, 12, 22)), KST.localize(dt.datetime(2026, 12, 25)))
    mock_get.side_effect = [
        make_response(carousel(carousel_item("20261224085155", title="지어낸 새 기사 하나"),
                               carousel_item("20261222182806", title="지어낸 새 기사 둘", reporter="이기종 기자"))
                      + list_page(news_post("20261222100000", "2026.12.22 AM 10:00"))),
        make_response(list_page(news_post(101, OUT_OF_RANGE))),
    ]

    articles = crawler.fetch_articles()

    assert article_nos(articles) == [20261222100000, 20261224085155, 20261222182806]
    assert articles[1:] == [
        {"title": "지어낸 새 기사 하나", "url": VIEW_URL + "20261224085155", "published_date": "2026-12-24",
         "author": "김윤희", "content": ""},
        {"title": "지어낸 새 기사 둘", "url": VIEW_URL + "20261222182806", "published_date": "2026-12-22",
         "author": "이기종", "content": ""},
    ]

def test_carousel_duplicate_keeps_news_post_with_byline_date(mock_get, ranged_crawler):
    """회전 목록과 newsPost 의 URL 이 같으면 한 번만 남고, 날짜는 주소 번호가 아니라 newsPost 의 바이라인 날짜다."""
    no = "20261223235500"
    mock_get.side_effect = [
        make_response(carousel(carousel_item(no))
                      + list_page(news_post(no, "2026.12.24 AM 12:05", title="지어낸 목록 제목"))),
        make_response(list_page(news_post(101, OUT_OF_RANGE))),
    ]

    assert ranged_crawler.fetch_articles() == [
        {"title": "지어낸 목록 제목", "url": VIEW_URL + no, "published_date": "2026-12-24",
         "author": "홍길동", "content": ""}]

def test_out_of_range_carousel_items_are_skipped(mock_get, ranged_crawler):
    """주소 번호의 날짜가 수집 기간 앞뒤로 벗어난 회전 목록 항목은 빠진다."""
    # 회전 목록만 있는 화면은 읽지 않으므로 기간 밖 newsPost 하나를 둔다.
    mock_get.return_value = make_response(
        carousel(carousel_item("20261225000001"), carousel_item("20261224085155"), carousel_item("20261221235959"))
        + list_page(news_post(101, OUT_OF_RANGE)))

    assert article_nos(ranged_crawler.fetch_articles(max_pages=1)) == [20261224085155]

def test_carousel_is_read_only_on_first_page(mock_get, ranged_crawler):
    """2쪽 화면에 회전 목록이 있어도 읽지 않는다."""
    mock_get.side_effect = [
        make_response(list_page(news_post(101))),
        make_response(carousel(carousel_item("20261224085155")) + list_page(news_post(102))),
        make_response(list_page(news_post(103, OUT_OF_RANGE))),
    ]

    assert article_nos(ranged_crawler.fetch_articles()) == [101, 102]
    assert mock_get.call_count == 3

def test_carousel_is_not_read_without_list_items(mock_get, ranged_crawler, crawler_log):
    """1쪽에 newsPost·sub_news 가 없으면 회전 목록도 읽지 않고 WARNING 을 남긴다."""
    mock_get.return_value = make_response(carousel(carousel_item("20261224085155")))

    assert ranged_crawler.fetch_articles() == []
    assert messages(crawler_log, "WARNING") == [
        "Not Found both news_posts and sub_news", f"No news items found on {BASE_URL}"]

def test_broken_carousel_items_are_skipped(mock_get, ranged_crawler, crawler_log):
    """링크·제목이 없거나 no= 를 읽지 못하는 항목은 예외 없이 건너뛰고 나머지를 돌려준다."""
    mock_get.return_value = make_response(
        carousel(carousel_item("20261224000001", href=""),
                 carousel_item("20261224000002", href="/view/?id=20261224000002"),
                 carousel_item("20261224000003", title=None),
                 carousel_item("20261224000004", title=""),
                 carousel_item("20261224000005"))
        + list_page(news_post(101)))

    assert article_nos(ranged_crawler.fetch_articles(max_pages=1)) == [101, 20261224000005]
    assert not [m for m in messages(crawler_log, "ERROR") if m.startswith("Error fetching page")]

def test_carousel_item_without_story_link_uses_first_link(mock_get, ranged_crawler):
    """a.story-link 가 없으면 항목 안의 첫 a[href] 를 링크로 쓴다."""
    mock_get.return_value = make_response(
        carousel(carousel_item("20261224085155", story_link=False)) + list_page(news_post(101, OUT_OF_RANGE)))

    assert article_nos(ranged_crawler.fetch_articles(max_pages=1)) == [20261224085155]

@pytest.mark.parametrize("reporter, expected", [
    ("김동원 기자 외 1명", "김동원"),
    (None, ""),
], ids=["co_reporters", "no_reporter"])
def test_carousel_author(mock_get, ranged_crawler, reporter, expected):
    """기자 이름은 p.top_reporter 글에서 직함과 "외 N명" 을 뗀 것이고, 칸이 없으면 "" 다."""
    mock_get.return_value = make_response(
        carousel(carousel_item("20261224085155", reporter=reporter)) + list_page(news_post(101, OUT_OF_RANGE)))

    assert [a['author'] for a in ranged_crawler.fetch_articles(max_pages=1)] == [expected]

# --- I3-2 단계 4 보완: 회전 목록 독립 검증 ---

def test_carousel_follows_sub_news_and_top_news(mock_get, ranged_crawler):
    """회전 목록 항목은 newsPost 뿐 아니라 sub_news·top_news 항목보다도 뒤에 담긴다."""
    mock_get.return_value = make_response(
        carousel(carousel_item("20261224000004"))
        + mobile_item("top_news", "20261224000003", "지어낸 상단 기사")
        + mobile_item("sub_news", "20261224000002", "지어낸 하단 기사")
        + list_page(news_post("20261224000001")))

    assert article_nos(ranged_crawler.fetch_articles(max_pages=1)) == [
        20261224000001, 20261224000002, 20261224000003, 20261224000004]

def test_carousel_story_link_wins_over_earlier_link(mock_get, ranged_crawler):
    """항목 안에서 다른 a[href] 가 앞에 있어도 a.story-link 의 href 를 쓴다."""
    item = carousel_item("20261224085155").replace(
        '<a class="story-link', '<a href="/news/?lstcode=0050">지어낸 분류</a><a class="story-link', 1)
    mock_get.return_value = make_response(carousel(item) + list_page(news_post(101, OUT_OF_RANGE)))

    assert article_nos(ranged_crawler.fetch_articles(max_pages=1)) == [20261224085155]

def test_carousel_fallback_skips_anchor_without_href(mock_get, ranged_crawler):
    """a.story-link 가 없을 때 href 없는 a 는 지나치고 첫 a[href] 를 쓴다."""
    item = carousel_item("20261224085155", story_link=False).replace(
        '<div class="bg-image">', '<a name="anchor"></a><div class="bg-image">', 1)
    mock_get.return_value = make_response(carousel(item) + list_page(news_post(101, OUT_OF_RANGE)))

    assert article_nos(ranged_crawler.fetch_articles(max_pages=1)) == [20261224085155]

def test_carousel_title_is_stripped_h3_text(mock_get, ranged_crawler):
    """제목은 a.story-link 의 글이 아니라 h3 의 글이고 앞뒤 공백을 뗀다."""
    item = carousel_item("20261224085155", title="지어낸 h3 제목")
    item = item.replace('hide-text" href="/view/?no=20261224085155">지어낸 h3 제목</a>',
                        'hide-text" href="/view/?no=20261224085155">지어낸 링크 글</a>')
    item = item.replace("<h3>지어낸 h3 제목</h3>", "<h3>\n   지어낸 h3 제목  \n</h3>")
    assert "지어낸 링크 글" in item and "<h3>\n" in item
    mock_get.return_value = make_response(carousel(item) + list_page(news_post(101, OUT_OF_RANGE)))

    assert [a['title'] for a in ranged_crawler.fetch_articles(max_pages=1)] == ["지어낸 h3 제목"]

def test_items_outside_carousel_are_not_read(mock_get, ranged_crawler):
    """회전 목록 밖의 div.item 은 읽지 않는다."""
    mock_get.return_value = make_response(
        f'<div class="other_slider">{carousel_item("20261224000009")}</div>'
        + carousel(carousel_item("20261224000005")) + list_page(news_post(101, OUT_OF_RANGE)))

    assert article_nos(ranged_crawler.fetch_articles(max_pages=1)) == [20261224000005]

def test_carousel_date_range_is_inclusive(mock_get, ranged_crawler):
    """수집 기간의 시작·끝 시각과 같은 항목은 다른 영역처럼 담는다."""
    mock_get.return_value = make_response(
        carousel(carousel_item("20261225000000"), carousel_item("20261222000000"))
        + list_page(news_post(101, OUT_OF_RANGE)))

    assert article_nos(ranged_crawler.fetch_articles(max_pages=1)) == [20261225000000, 20261222000000]

def test_paging_continues_when_only_carousel_is_in_range(mock_get, ranged_crawler, crawler_log):
    """1쪽의 기간 안 항목이 회전 목록뿐이어도 2쪽을 읽고, 2쪽의 기사가 뒤에 붙는다."""
    mock_get.side_effect = [
        make_response(carousel(carousel_item("20261224085155")) + list_page(news_post(101, OUT_OF_RANGE))),
        make_response(list_page(news_post(102))),
        make_response(list_page(news_post(103, OUT_OF_RANGE))),
    ]

    assert article_nos(ranged_crawler.fetch_articles()) == [20261224085155, 102]
    assert requested_urls(mock_get) == [BASE_URL, BASE_URL + "&page=2", BASE_URL + "&page=3"]
    assert messages(crawler_log, "WARNING") == []

def test_carousel_url_repeated_on_second_page_appears_once(mock_get, ranged_crawler):
    """회전 목록의 기사가 2쪽 newsPost 에 다시 나와도 한 번만 남고, 새 기사가 없는 그 쪽에서 멈춘다."""
    no = "20261224085155"
    mock_get.side_effect = [
        make_response(carousel(carousel_item(no)) + list_page(news_post(101, OUT_OF_RANGE))),
        make_response(list_page(news_post(no))),
        make_response(list_page(news_post(102))),
    ]

    assert article_nos(ranged_crawler.fetch_articles()) == [20261224085155]
    assert mock_get.call_count == 2

def test_paging_stops_when_page_with_carousel_repeats(mock_get, ranged_crawler, crawler_log):
    """회전 목록이 있어도 같은 화면이 되풀이되면 2쪽에서 멈추고, 상한 WARNING 은 남기지 않는다."""
    page = carousel(carousel_item("20261224085155")) + list_page(news_post(101))
    mock_get.side_effect = [make_response(page) for _ in range(3)]

    assert article_nos(ranged_crawler.fetch_articles(max_pages=2)) == [101, 20261224085155]
    assert mock_get.call_count == 2
    # 2쪽에서 새 기사가 없어 멈춘 것이므로 상한에 닿았다는 WARNING 이 없어야 한다.
    assert messages(crawler_log, "WARNING") == []

@pytest.mark.parametrize("no, warned", [
    ("20261224085155", True),
    ("20261221235959", False),
], ids=["in_range", "out_of_range"])
def test_limit_warning_with_carousel_only_page(mock_get, ranged_crawler, crawler_log, no, warned):
    """상한 WARNING 조건은 그대로다. 상한 쪽에 새로 얻은 기간 안 기사(회전 목록 포함)가 있을 때만 남긴다."""
    mock_get.return_value = make_response(carousel(carousel_item(no)) + list_page(news_post(101, OUT_OF_RANGE)))

    ranged_crawler.fetch_articles(max_pages=1)

    assert any(LIMIT_WARNING in m for m in messages(crawler_log, "WARNING")) is warned

# --- 접속 다시 쓰기: 크롤러마다 세션 하나 ---

@pytest.fixture
def session_get(mocker):
    """requests.Session.get 대역. requests.get 으로 넘기는 자동 적용 픽스처를 덮는다. 첫 인자가 요청을 보낸 세션이다."""
    return mocker.patch('requests.Session.get', autospec=True)

@pytest.fixture
def numbered_user_agent(mock_user_agent):
    """읽을 때마다 UA-1, UA-2, ... 로 달라지는 UserAgent 대역"""
    type(mock_user_agent.return_value).random = PropertyMock(side_effect=[f"UA-{i}" for i in range(1, 21)])

def test_all_requests_use_one_session(mocker, mock_get, session_get, mock_user_agent):
    """목록·기사 요청과 그 재시도가 모두 크롤러의 세션 하나로 나가고 requests.get 은 불리지 않는다."""
    new_session = mocker.patch('src.services.news_crawler_zdnet.requests.Session', wraps=requests.Session)
    session_get.side_effect = [
        requests.exceptions.ConnectTimeout("connect timed out"), make_response(list_page(news_post(101))),
        make_response(list_page(news_post(102, OUT_OF_RANGE))),
        make_response(status_code=503), make_response(DESKTOP_ARTICLE_HTML), make_response(MOBILE_ARTICLE_HTML),
    ]
    crawler = NewsCrawler_ZDNet(BASE_URL)
    crawler.set_target_date_range(KST.localize(dt.datetime(2026, 12, 22)), KST.localize(dt.datetime(2026, 12, 25)))

    assert article_nos(crawler.fetch_articles()) == [101]
    assert crawler.fetch_article_content(VIEW_URL + "101") == "\n".join(ARTICLE_LINES)
    assert crawler.fetch_article_content(VIEW_URL + "102") == "\n".join(ARTICLE_LINES)

    new_session.assert_called_once_with()
    assert [c.args[1] for c in session_get.call_args_list] == [
        BASE_URL, BASE_URL, BASE_URL + "&page=2", VIEW_URL + "101", VIEW_URL + "101", VIEW_URL + "102"]
    assert all(c.args[0] is crawler.session for c in session_get.call_args_list)
    mock_get.assert_not_called()

def test_headers_are_passed_per_request_not_fixed_on_session(session_get, numbered_user_agent):
    """요청마다 새로 뽑은 User-Agent 를 넘기고(재시도는 같은 값), 세션의 기본 헤더는 건드리지 않는다."""
    session_get.side_effect = [
        make_response(list_page(news_post(101, OUT_OF_RANGE))),
        requests.exceptions.ReadTimeout("read timed out"), make_response(DESKTOP_ARTICLE_HTML),
        make_response(DESKTOP_ARTICLE_HTML),
    ]
    crawler = NewsCrawler_ZDNet(BASE_URL)                   # UA-1

    crawler.fetch_articles(max_pages=1)                     # UA-2
    crawler.fetch_article_content(VIEW_URL + "101")         # UA-3 (재시도 포함)
    crawler.fetch_article_content(VIEW_URL + "102")         # UA-4

    assert [c.kwargs for c in session_get.call_args_list] == [
        {"headers": news_crawler_common.build_headers(user_agent), "timeout": 10}
        for user_agent in ("UA-2", "UA-3", "UA-3", "UA-4")]
    assert crawler.session.headers == requests.Session().headers

def test_each_crawler_has_its_own_session(mock_user_agent):
    """크롤러(섹션)마다 세션을 새로 만든다."""
    assert NewsCrawler_ZDNet(BASE_URL).session is not NewsCrawler_ZDNet(BASE_URL).session

@pytest.fixture
def local_site(mocker):
    """
    루프백에 띄운 HTTP 서버. 응답마다 쿠키를 주고, 받은 접속(connections)과 요청 헤더(requests)를 기록한다.
    세션이 실제로 접속을 다시 쓰는지 보려고 Session.get 을 원래 구현으로 되돌린다.
    /redirect 는 쿠키를 주며 기사 화면으로 넘기고, drop_reused 를 켜면 이미 한 번 쓴 접속의 요청에는 답하지 않고 끊는다.
    """
    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"   # 응답 뒤에도 접속을 열어 둔다

        def setup(self):
            super().setup()
            self.server.connections.append(self.client_address)
            self.served = 0

        def do_GET(self):
            self.server.requests.append((self.path, dict(self.headers)))
            self.served += 1
            if self.server.drop_reused and self.served > 1:
                self.close_connection = True
                return
            if self.path == "/redirect":
                self.send_response(302)
                self.send_header("Location", "/view/?no=101")
                self.send_header("Content-Length", "0")
                self.send_header("Set-Cookie", "hop=1; Path=/")
                self.end_headers()
                return
            html = list_page(news_post(101), news_post(102)) if self.path == "/news/?lstcode=0050" else DESKTOP_ARTICLE_HTML
            body = html.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=UTF-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Set-Cookie", f"visit{len(self.server.requests)}=1; Path=/")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    mocker.patch('requests.Session.get', REAL_SESSION_GET)
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    server.connections, server.requests = [], []
    server.drop_reused = False
    server.url = f"http://127.0.0.1:{server.server_address[1]}"
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server
    # 연결 오류가 났던 세션은 close() 만으로 소켓이 바로 닫히지 않을 수 있어(urllib3 는 접속 풀을 수거할 때 닫는다) 수거해 둔다.
    gc.collect()
    server.shutdown()
    server.server_close()

def test_connection_is_reused_without_keeping_cookies(local_site, numbered_user_agent):
    """실제 접속으로 확인한다. 요청 4번이 접속 하나로 나가고, 받은 쿠키는 세션에 남거나 다음 요청에 실리지 않는다."""
    crawler = NewsCrawler_ZDNet(local_site.url + "/news/?lstcode=0050")
    crawler.set_target_date_range(KST.localize(dt.datetime(2026, 12, 22)), KST.localize(dt.datetime(2026, 12, 25)))
    try:
        articles = crawler.fetch_articles()
        contents = [crawler.fetch_article_content(article['url']) for article in articles]
    finally:
        crawler.close()

    assert contents == ["\n".join(ARTICLE_LINES)] * 2
    assert [path for path, _ in local_site.requests] == [
        "/news/?lstcode=0050", "/news/?lstcode=0050&page=2", "/view/?no=101", "/view/?no=102"]
    assert len(local_site.connections) == 1
    assert [headers["User-Agent"] for _, headers in local_site.requests] == ["UA-2", "UA-3", "UA-4", "UA-5"]
    assert [headers for _, headers in local_site.requests if "Cookie" in headers] == []
    assert len(crawler.session.cookies) == 0

@pytest.fixture
def session_events(mocker, mock_get):
    """요청("get")과 세션 닫기(닫은 세션)를 일어난 순서대로 기록한다. 목록·기사 요청에는 기간 내 기사가 없는 화면을 준다."""
    events = []

    def fake_get(url, **kwargs):
        events.append("get")
        return make_response(list_page(news_post(101)) if url == BASE_URL else DESKTOP_ARTICLE_HTML)

    mock_get.side_effect = fake_get
    mocker.patch('requests.Session.close', autospec=True, side_effect=events.append)
    return events

def test_main_closes_session_after_last_request(session_events, run_main):
    """정상으로 끝나면 마지막 요청 뒤에 세션을 한 번 닫는다."""
    assert [article['content'] for article in run_main()] == ["\n".join(ARTICLE_LINES)]

    *requests_sent, closed = session_events
    assert requests_sent == ["get"] * 3   # 목록 2쪽, 기사 1건
    assert isinstance(closed, requests.Session)

@pytest.mark.parametrize("target", ["NewsCrawler_ZDNet.fetch_articles", "NewsCrawler_ZDNet.fetch_article_content", "json.dump"],
                         ids=["list", "article", "write"])
def test_main_closes_session_when_it_exits_with_error(mocker, session_events, run_main, target):
    """목록·본문·파일 쓰기 어디서 예외가 나도 종료 코드는 1 이고 세션을 한 번 닫는다."""
    mocker.patch(f'src.services.news_crawler_zdnet.{target}', side_effect=RuntimeError("지어낸 오류"))

    with pytest.raises(SystemExit) as exc_info:
        run_main()

    assert exc_info.value.code == 1
    assert [type(event) for event in session_events if event != "get"] == [requests.Session]

# --- 접속 다시 쓰기: 바뀐 것은 접속 재사용뿐인지, 끊긴 접속과 실패 경로 ---

def test_session_differs_from_default_only_in_cookie_policy(crawler):
    """접속 확인·프록시 환경 변수·리디렉트·자동 재시도 같은 세션 설정은 requests.get 이 쓰는 기본값 그대로다."""
    default = requests.Session()

    for name in ("headers", "auth", "proxies", "params", "hooks", "verify", "cert", "stream", "trust_env", "max_redirects"):
        assert getattr(crawler.session, name) == getattr(default, name), name
    assert list(crawler.session.adapters) == list(default.adapters)
    for prefix, adapter in crawler.session.adapters.items():
        assert repr(adapter.max_retries) == repr(default.adapters[prefix].max_retries), prefix

@pytest.mark.parametrize("failure", [requests.exceptions.ConnectionError("connection aborted"),
                                     requests.exceptions.ConnectTimeout("connect timed out"), 503, 404],
                         ids=["connection_error", "connect_timeout", "503", "404"])
def test_session_is_kept_after_failed_request(session_get, crawler, failure):
    """기사 요청이 실패해도 세션을 바꾸지 않고, 그 뒤의 요청도 같은 세션으로 나간다."""
    original = crawler.session
    failed = make_response(status_code=failure) if isinstance(failure, int) else failure
    attempts = 1 if failure == 404 else MAX_REQUEST_ATTEMPTS
    session_get.side_effect = [failed] * attempts + [make_response(DESKTOP_ARTICLE_HTML)]

    crawler.fetch_article_content(VIEW_URL + "101")
    assert crawler.fetch_article_content(VIEW_URL + "102") == "\n".join(ARTICLE_LINES)

    assert crawler.session is original
    assert [c.args[0] is original for c in session_get.call_args_list] == [True] * (attempts + 1)

def test_dropped_reused_connection_is_retried_on_new_connection(local_site, mock_user_agent, mock_sleep):
    """
    서버가 열어 둔 접속을 응답 없이 끊으면 연결 오류로 보고 2초 뒤 새 접속으로 다시 보낸다.
    재시도에서 성공한 요청은 연속 실패로 세지 않아, 차단 기준(3번)보다 많이 끊겨도 본문을 모두 받는다.
    """
    local_site.drop_reused = True
    crawler = NewsCrawler_ZDNet(local_site.url + "/news/?lstcode=0050")
    try:
        contents = [crawler.fetch_article_content(f"{local_site.url}/view/?no={no}") for no in range(101, 106)]
    finally:
        crawler.close()

    assert contents == ["\n".join(ARTICLE_LINES)] * 5
    assert [path for path, _ in local_site.requests] == (
        ["/view/?no=101"] + [f"/view/?no={no}" for no in range(102, 106) for _ in range(2)])
    assert len(local_site.connections) == 5
    assert [c.args for c in mock_sleep.call_args_list] == [(2,)] * 4
    assert not crawler._guard.blocked

def test_cookie_from_redirect_is_not_kept_for_next_request(local_site, mock_user_agent):
    """리디렉트 도중에 받은 쿠키는 requests.get 처럼 그 요청 안에서만 쓰고 다음 요청에는 싣지 않는다."""
    crawler = NewsCrawler_ZDNet(local_site.url + "/news/?lstcode=0050")
    try:
        assert crawler.fetch_article_content(local_site.url + "/redirect") == "\n".join(ARTICLE_LINES)
        assert crawler.fetch_article_content(local_site.url + "/view/?no=102") == "\n".join(ARTICLE_LINES)
    finally:
        crawler.close()

    assert [(path, headers.get("Cookie")) for path, headers in local_site.requests] == [
        ("/redirect", None), ("/view/?no=101", "hop=1"), ("/view/?no=102", None)]
    assert len(crawler.session.cookies) == 0
    assert len(local_site.connections) == 1

def test_main_closes_the_session_that_sent_the_requests(mocker, run_main):
    """main 이 닫는 것은 요청을 보낸 바로 그 세션이다."""
    session_get = mocker.patch('requests.Session.get', autospec=True, side_effect=lambda self, url, **kwargs:
                               make_response(list_page(news_post(101)) if url == BASE_URL else DESKTOP_ARTICLE_HTML))
    session_close = mocker.patch('requests.Session.close', autospec=True)

    run_main()

    used = session_get.call_args.args[0]
    assert all(c.args[0] is used for c in session_get.call_args_list)
    session_close.assert_called_once_with(used)

def test_main_raises_original_error_when_crawler_cannot_be_created(mocker, run_main):
    """크롤러를 만들다 난 예외는 정리 단계의 NameError 나 SystemExit 로 바뀌지 않고 그대로 나온다."""
    mocker.patch.object(NewsCrawler_ZDNet, "__init__", side_effect=RuntimeError("지어낸 오류"))

    with pytest.raises(RuntimeError, match="지어낸 오류"):
        run_main()
