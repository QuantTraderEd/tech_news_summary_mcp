import os
import site
import pytest
import requests
import datetime as dt

from unittest.mock import call, patch, MagicMock, mock_open

import pytz

# Add project root to the Python path
src_path = os.path.dirname(__file__)
pjt_home_path = os.path.join(src_path, os.pardir)
pjt_home_path = os.path.abspath(pjt_home_path)
site.addsitedir(pjt_home_path)

from src.services import news_crawler_common, news_crawler_zdnet
from src.services.news_crawler_zdnet import (
    NewsCrawler_ZDNet, PARSE_FAILED_DATETIME, MAX_REQUEST_ATTEMPTS, ZDNET_MAX_PAGES, main as zdnet_main,
)

# Constants
BASE_URL = "https://zdnet.co.kr/news/?lstcode=0050"
KST = pytz.timezone('Asia/Seoul')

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

    assert [a['title'] for a in ranged_crawler.fetch_articles(max_pages=8)] == ["1쪽 기사"]
    assert mock_get.call_count == 2

# --- Z-3 ~ Z-5: 쪽 넘김과 URL 중복 제거 ---

def test_paging_stops_at_page_without_article_in_range(mock_get, ranged_crawler, crawler_log):
    """기간 내 기사가 없는 쪽을 읽으면 멈춘다. 쪽마다 있는 옆 칸 항목은 WARNING 을 남기지 않는다."""
    mock_get.side_effect = list_responses([news_post(101)], [news_post(102, OUT_OF_RANGE)])

    assert article_nos(ranged_crawler.fetch_articles(max_pages=8)) == [101]

    assert requested_urls(mock_get) == [BASE_URL, BASE_URL + "&page=2"]
    assert messages(crawler_log, "WARNING") == []
    assert messages(crawler_log, "INFO").count("skip article post...") == 2

def test_paging_stops_quietly_at_page_without_items(mock_get, ranged_crawler, crawler_log):
    """항목이 없는 화면은 1쪽에서만 WARNING 을 남기고, 2쪽부터는 조용히 멈춘다."""
    empty_page = make_response("<html><body></body></html>")
    mock_get.side_effect = [*list_responses([news_post(101)]), empty_page]
    assert article_nos(ranged_crawler.fetch_articles(max_pages=8)) == [101]
    assert mock_get.call_count == 2
    assert "Not Found both news_posts and sub_news" not in messages(crawler_log, "WARNING")

    mock_get.side_effect = [empty_page]
    assert ranged_crawler.fetch_articles(max_pages=8) == []
    assert "Not Found both news_posts and sub_news" in messages(crawler_log, "WARNING")

def test_paging_stops_at_given_limit_with_log(mock_get, ranged_crawler, crawler_log):
    """기간 내 기사가 계속 나오면 상한에서 멈추고 INFO 로그를 남긴다."""
    mock_get.side_effect = list_responses(*[[news_post(100 + page)] for page in range(1, 6)])

    assert article_nos(ranged_crawler.fetch_articles(max_pages=3)) == [101, 102, 103]

    assert mock_get.call_count == 3
    assert (f"쪽수 상한(3쪽)에 닿았습니다. 수집 기간의 기사가 더 있을 수 있습니다: {BASE_URL}&page=3"
            in messages(crawler_log, "INFO"))

def test_paging_default_limit(mock_get, ranged_crawler):
    """인자 없이 부르면 ZDNET_MAX_PAGES 쪽까지 읽는다."""
    assert ZDNET_MAX_PAGES == 2
    mock_get.side_effect = list_responses(*[[news_post(100 + page)] for page in range(1, 11)])

    assert article_nos(ranged_crawler.fetch_articles()) == [101, 102]

    assert requested_urls(mock_get) == [BASE_URL, BASE_URL + "&page=2"]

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

    assert article_nos(ranged_crawler.fetch_articles(max_pages=8)) == [101, 102]
    assert mock_get.call_count == 2

def test_failed_page_is_skipped(mock_get, ranged_crawler):
    """2쪽 요청만 실패하면 건너뛰고 3쪽을 읽는다."""
    page1, page3, page4 = list_responses([news_post(101)], [news_post(103)], [news_post(104, OUT_OF_RANGE)])
    mock_get.side_effect = [page1, *connection_errors(), page3, page4]

    assert article_nos(ranged_crawler.fetch_articles(max_pages=8)) == [101, 103]

def test_paging_stops_after_two_failed_pages(mock_get, ranged_crawler):
    """실패가 두 쪽 이어지면 상한이 남아 있어도 멈춘다."""
    page1, page4 = list_responses([news_post(101)], [news_post(104)])
    mock_get.side_effect = [page1, *connection_errors(), *connection_errors(), page4]

    assert article_nos(ranged_crawler.fetch_articles(max_pages=8)) == [101]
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

    assert article_nos(ranged_crawler.fetch_articles(max_pages=8)) == list(range(101, 121))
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

LIMIT_MESSAGE = "쪽수 상한"

def limit_logs(crawler_log):
    """레벨과 관계없이 쪽수 상한 로그를 (레벨, 문구) 로 돌려준다."""
    return [(r.levelname, r.getMessage()) for r in crawler_log.records if r.getMessage().startswith(LIMIT_MESSAGE)]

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

def test_paging_default_limit_logs_last_page_url(mock_get, ranged_crawler, crawler_log):
    """목록이 계속 새 기간 내 기사를 줘도 기본 상한 2쪽에서 멈추고 INFO 로그를 한 번 남긴다."""
    mock_get.side_effect = list_responses(*[[news_post(100 + page)] for page in range(1, 11)])

    ranged_crawler.fetch_articles()

    assert mock_get.call_count == ZDNET_MAX_PAGES
    assert limit_logs(crawler_log) == [
        ("INFO", f"쪽수 상한(2쪽)에 닿았습니다. 수집 기간의 기사가 더 있을 수 있습니다: {BASE_URL}&page=2")]

@pytest.mark.parametrize("last_page", [
    [list_page(news_post(103, OUT_OF_RANGE))],
    [list_page(news_post(102))],
    [list_page()],
    connection_errors(),
], ids=["out_of_range", "repeated", "empty", "request_failed"])
def test_no_limit_log_when_last_page_adds_nothing(mock_get, ranged_crawler, crawler_log, last_page):
    """상한 쪽에서 새 기간 내 기사를 얻지 못했으면(요청 실패 포함) 상한 로그를 남기지 않는다."""
    last = [make_response(item) if isinstance(item, str) else item for item in last_page]
    mock_get.side_effect = list_responses([news_post(101)], [news_post(102)]) + last

    assert article_nos(ranged_crawler.fetch_articles(max_pages=3)) == [101, 102]
    assert requested_urls(mock_get)[-1] == BASE_URL + "&page=3"
    assert limit_logs(crawler_log) == []

def test_paging_continues_when_failed_pages_are_not_consecutive(mock_get, ranged_crawler):
    """성공한 쪽이 사이에 있으면 실패 횟수가 0이 된다. 2·4쪽이 실패해도 5쪽까지 읽는다."""
    page1, page3, page5, page6 = list_responses(
        [news_post(101)], [news_post(103)], [news_post(105)], [news_post(106, OUT_OF_RANGE)])
    mock_get.side_effect = [page1, *connection_errors(), page3, *connection_errors(), page5, page6]

    assert article_nos(ranged_crawler.fetch_articles(max_pages=8)) == [101, 103, 105]

def test_paging_with_pinned_post_on_every_page(mock_get, ranged_crawler, crawler_log):
    """쪽마다 되풀이되는 기간 내 고정 글은 한 번만 남고, 새 기사가 없는 쪽에서 상한 로그 없이 멈춘다."""
    pinned = news_post(901)
    mock_get.side_effect = list_responses(
        [pinned, news_post(101)],
        [pinned, news_post(101), news_post(102)],
        [pinned, news_post(103, OUT_OF_RANGE)],
        [news_post(104)],
    )

    assert article_nos(ranged_crawler.fetch_articles(max_pages=8)) == [901, 101, 102]
    assert mock_get.call_count == 3
    assert limit_logs(crawler_log) == []

# 제목 칸(div.assetText)이 없어 읽다가 예외가 나는 항목
BROKEN_POST = '<div class="newsPost"><a href="/view/?no=1"></a></div>'

def test_page_that_cannot_be_parsed_counts_as_failed_page(mock_get, ranged_crawler):
    """2쪽을 읽다가 예외가 나면 그 쪽만 건너뛰고 3쪽을 읽는다."""
    mock_get.side_effect = list_responses(
        [news_post(101)], [BROKEN_POST], [news_post(103)], [news_post(104, OUT_OF_RANGE)])

    assert article_nos(ranged_crawler.fetch_articles(max_pages=8)) == [101, 103]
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
    """1쪽만 받고 그 뒤로 모두 실패하는 날: 목록 실패 1쪽(상한 2쪽) + 기사 3건에서 요청이 끝나고 대기 합은 24초다."""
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
        [BASE_URL] + [f"{BASE_URL}&page=2"] * 3
        + [VIEW_URL + str(no) for no in (101, 102, 103) for _ in range(3)])
    waits = [c.args[0] for c in mock_sleep.call_args_list]
    assert waits == [2, 4] * 4
    assert sum(waits) == 24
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

    assert article_nos(ranged_crawler.fetch_articles(max_pages=8)) == [101, 102]
    assert mock_get.call_count == 3

def test_carousel_is_not_read_without_list_items(mock_get, ranged_crawler, crawler_log):
    """1쪽에 newsPost·sub_news 가 없으면 회전 목록도 읽지 않고 WARNING 을 남긴다."""
    mock_get.return_value = make_response(carousel(carousel_item("20261224085155")))

    assert ranged_crawler.fetch_articles(max_pages=8) == []
    assert mock_get.call_count == 1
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

    assert article_nos(ranged_crawler.fetch_articles(max_pages=8)) == [20261224085155, 102]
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

    assert article_nos(ranged_crawler.fetch_articles(max_pages=8)) == [20261224085155]
    assert mock_get.call_count == 2

def test_paging_stops_when_page_with_carousel_repeats(mock_get, ranged_crawler, crawler_log):
    """회전 목록이 있어도 같은 화면이 되풀이되면 2쪽에서 멈추고, 상한 로그는 남기지 않는다."""
    page = carousel(carousel_item("20261224085155")) + list_page(news_post(101))
    mock_get.side_effect = [make_response(page) for _ in range(3)]

    assert article_nos(ranged_crawler.fetch_articles(max_pages=2)) == [101, 20261224085155]
    assert mock_get.call_count == 2
    # 2쪽에서 새 기사가 없어 멈춘 것이므로 상한에 닿았다는 로그가 없어야 한다.
    assert limit_logs(crawler_log) == []
    assert messages(crawler_log, "WARNING") == []

@pytest.mark.parametrize("no, logged", [
    ("20261224085155", True),
    ("20261221235959", False),
], ids=["in_range", "out_of_range"])
def test_limit_log_with_carousel_only_page(mock_get, ranged_crawler, crawler_log, no, logged):
    """상한 로그(INFO)의 조건은 그대로다. 상한 쪽에 새로 얻은 기간 안 기사(회전 목록 포함)가 있을 때만 남긴다."""
    mock_get.return_value = make_response(carousel(carousel_item(no)) + list_page(news_post(101, OUT_OF_RANGE)))

    ranged_crawler.fetch_articles(max_pages=1)

    assert [level for level, _ in limit_logs(crawler_log)] == (["INFO"] if logged else [])

# --- I3-2 단계 4 보완: 기본 상한 2쪽과 상한 로그 레벨 ---
# 멈추는 기준(새 기간 안 기사가 없는 쪽)을 확인하는 위의 테스트는 max_pages=8 을 넘긴다.
# 기본 상한 2쪽으로 부르면 멈추는 기준이 없어져도 2쪽에서 끝나 결함이 드러나지 않는다.

def endless_pages(count=10):
    """쪽마다 새 기간 안 기사가 하나씩 있는 목록 응답"""
    return list_responses(*[[news_post(100 + page)] for page in range(1, count + 1)])

def test_default_limit_does_not_request_third_page(mock_get, ranged_crawler):
    """목록이 계속 새 기사를 줘도 인자 없이 부르면 3쪽을 요청하지 않는다."""
    mock_get.side_effect = endless_pages()

    ranged_crawler.fetch_articles()

    assert requested_urls(mock_get) == [BASE_URL, BASE_URL + "&page=2"]

def test_main_reads_only_two_pages(mock_get, run_main):
    """main 도 목록을 2쪽까지만 읽는다."""
    pages = {
        BASE_URL: list_page(news_post(101)),
        BASE_URL + "&page=2": list_page(news_post(102)),
        BASE_URL + "&page=3": list_page(news_post(103)),
        VIEW_URL + "101": DESKTOP_ARTICLE_HTML,
        VIEW_URL + "102": DESKTOP_ARTICLE_HTML,
    }
    mock_get.side_effect = lambda url, **kwargs: make_response(pages[url])

    assert article_nos(run_main()) == [101, 102]
    assert requested_urls(mock_get) == [BASE_URL, BASE_URL + "&page=2", VIEW_URL + "101", VIEW_URL + "102"]

def test_reaching_limit_is_logged_once_as_info(mock_get, ranged_crawler, crawler_log):
    """상한에 닿으면 그 문구가 INFO 로 한 번 남고 WARNING·ERROR 는 없다."""
    mock_get.side_effect = endless_pages()

    ranged_crawler.fetch_articles()

    assert limit_logs(crawler_log) == [
        ("INFO", f"쪽수 상한(2쪽)에 닿았습니다. 수집 기간의 기사가 더 있을 수 있습니다: {BASE_URL}&page=2")]
    assert messages(crawler_log, "WARNING") == []
    assert messages(crawler_log, "ERROR") == []

@pytest.mark.parametrize("second_page", [
    [list_page(news_post(102, OUT_OF_RANGE))],
    [list_page(news_post(101))],
    [list_page()],
    connection_errors(),
], ids=["out_of_range", "repeated", "empty", "request_failed"])
def test_no_limit_log_when_second_page_adds_nothing(mock_get, ranged_crawler, crawler_log, second_page):
    """기본 상한 쪽에서 새 기간 안 기사를 얻지 못하면 상한 로그가 없다."""
    last = [make_response(item) if isinstance(item, str) else item for item in second_page]
    mock_get.side_effect = list_responses([news_post(101)]) + last

    assert article_nos(ranged_crawler.fetch_articles()) == [101]
    assert requested_urls(mock_get)[-1] == BASE_URL + "&page=2"
    assert limit_logs(crawler_log) == []

def test_explicit_max_pages_reads_beyond_default(mock_get, ranged_crawler, crawler_log):
    """max_pages 를 직접 넘기면 그 쪽수까지 읽고 로그 문구의 숫자도 그 값이다."""
    mock_get.side_effect = endless_pages()

    assert article_nos(ranged_crawler.fetch_articles(max_pages=5)) == [101, 102, 103, 104, 105]

    assert requested_urls(mock_get) == [BASE_URL] + [f"{BASE_URL}&page={page}" for page in range(2, 6)]
    assert limit_logs(crawler_log) == [
        ("INFO", f"쪽수 상한(5쪽)에 닿았습니다. 수집 기간의 기사가 더 있을 수 있습니다: {BASE_URL}&page=5")]

# --- I3-2 단계 4 보완: 상한 2쪽 독립 검증 (기본 상한에서의 실패 경로) ---

@pytest.mark.parametrize("second_page", [
    connection_errors(),
    [make_response(list_page(BROKEN_POST))],
], ids=["request_failed", "parse_failed"])
def test_default_limit_keeps_first_page_when_second_page_fails(mock_get, ranged_crawler, crawler_log, second_page):
    """기본 상한에서 2쪽이 실패하면 1쪽 기사만 남고, 3쪽은 요청하지 않는다. 그 쪽의 ERROR 만 남고 상한 로그는 없다."""
    mock_get.side_effect = list_responses([news_post(101)]) + second_page + list_responses([news_post(103)])

    assert article_nos(ranged_crawler.fetch_articles()) == [101]

    assert requested_urls(mock_get) == [BASE_URL] + [BASE_URL + "&page=2"] * len(second_page)
    errors = messages(crawler_log, "ERROR")
    assert len([m for m in errors if m.startswith("Error fetching page 2:")]) == 1
    assert not [m for m in errors if m.startswith("Error fetching page 1:")]
    # WARNING 은 공통 모듈의 재시도 알림뿐이다 (요청 실패 2줄, 읽기 실패 0줄).
    warnings = messages(crawler_log, "WARNING")
    assert len(warnings) == len(second_page) - 1
    assert all(m.startswith("Request attempt ") for m in warnings)
    assert limit_logs(crawler_log) == []

def test_default_limit_with_pinned_post_and_new_article(mock_get, ranged_crawler, crawler_log):
    """기본 상한에서 2쪽에 고정 글과 새 기사가 함께 있으면 고정 글은 한 번만 남고 상한 로그가 한 번 남는다."""
    pinned = news_post(901)
    mock_get.side_effect = list_responses(
        [pinned, news_post(101)], [pinned, news_post(102)], [pinned, news_post(103)])

    assert article_nos(ranged_crawler.fetch_articles()) == [901, 101, 102]

    assert mock_get.call_count == 2
    assert [level for level, _ in limit_logs(crawler_log)] == ["INFO"]

def test_default_limit_reads_second_page_after_carousel_only_first_page(mock_get, ranged_crawler, crawler_log):
    """1쪽의 기간 안 항목이 회전 목록뿐이어도 기본 상한에서 2쪽까지 읽고 3쪽은 읽지 않는다."""
    mock_get.side_effect = [
        make_response(carousel(carousel_item("20261224085155")) + list_page(news_post(101, OUT_OF_RANGE))),
        make_response(list_page(news_post(102))),
        make_response(list_page(news_post(103))),
    ]

    assert article_nos(ranged_crawler.fetch_articles()) == [20261224085155, 102]

    assert requested_urls(mock_get) == [BASE_URL, BASE_URL + "&page=2"]
    assert [level for level, _ in limit_logs(crawler_log)] == ["INFO"]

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
def delays(mocker):
    """무작위 대기 시간 대역. 뽑을 때마다 3.01, 3.02, ... 로 달라진다."""
    values = [round(3 + i / 100, 2) for i in range(1, 21)]
    mocker.patch('src.services.news_crawler_common.random.uniform', side_effect=values)
    return values

def test_each_request_waits_just_before_it_on_dev_vm(mock_get, mock_sleep, ranged_crawler, dev_vm, delays):
    """목록 쪽 요청과 기사 요청마다 요청 직전에 새로 뽑은 시간만큼 한 번 쉰다."""
    pages = {
        BASE_URL: list_page(news_post(101)),
        BASE_URL + "&page=2": list_page(news_post(102, OUT_OF_RANGE)),
        ARTICLE_URL: DESKTOP_ARTICLE_HTML,
    }
    events = []
    mock_sleep.side_effect = lambda seconds: events.append(("sleep", seconds))

    def fake_get(url, **kwargs):
        events.append(("get", url))
        return make_response(pages[url])

    mock_get.side_effect = fake_get

    ranged_crawler.fetch_articles()
    ranged_crawler.fetch_article_content(ARTICLE_URL)
    ranged_crawler.fetch_article_content(ARTICLE_URL)

    urls = [BASE_URL, BASE_URL + "&page=2", ARTICLE_URL, ARTICLE_URL]
    assert events == [event for delay, url in zip(delays, urls) for event in (("sleep", delay), ("get", url))]

@pytest.mark.parametrize("fetch", [
    lambda crawler: crawler.fetch_articles(max_pages=1),
    lambda crawler: crawler.fetch_article_content(ARTICLE_URL),
], ids=["list", "article"])
def test_retry_adds_no_request_delay_on_dev_vm(mock_get, mock_sleep, ranged_crawler, dev_vm, delays, fetch):
    """재시도에는 요청 대기를 더하지 않는다. 첫 요청 전에 한 번 쉰 뒤에는 재시도의 2초·4초만 쉰다."""
    mock_get.side_effect = connection_errors(2) + [make_response(list_page(news_post(101)))]

    fetch(ranged_crawler)

    assert mock_get.call_count == 3
    assert mock_sleep.call_args_list == [call(delays[0]), call(2), call(4)]

def test_blocked_article_does_not_wait_on_dev_vm(mock_get, mock_sleep, crawler, dev_vm, delays):
    """연속 실패로 차단된 뒤의 기사는 요청도 대기도 없이 실패 문구를 돌려준다."""
    mock_get.side_effect = connection_errors(9)
    for _ in range(3):
        crawler.fetch_article_content(ARTICLE_URL)
    assert mock_sleep.call_count == 9   # 기사마다 요청 대기 1번 + 재시도 대기 2번
    mock_sleep.reset_mock()

    assert crawler.fetch_article_content(ARTICLE_URL) == REQUEST_ERROR_MESSAGE

    mock_sleep.assert_not_called()
    assert mock_get.call_count == 9

def test_main_logs_request_delay_once_on_dev_vm(mock_get, mock_sleep, run_main, crawler_log, dev_vm, delays):
    """main 한 번(섹션 하나)에 대기 안내는 INFO 로 한 번 남고, 대기 횟수는 요청 수와 같다."""
    pages = {
        BASE_URL: list_page(news_post(101), news_post(102)),
        BASE_URL + "&page=2": list_page(news_post(103, OUT_OF_RANGE)),
        VIEW_URL + "101": DESKTOP_ARTICLE_HTML,
        VIEW_URL + "102": DESKTOP_ARTICLE_HTML,
    }
    mock_get.side_effect = lambda url, **kwargs: make_response(pages[url])

    assert article_nos(run_main()) == [101, 102]

    assert mock_get.call_count == 4
    assert mock_sleep.call_args_list == [call(delay) for delay in delays[:4]]
    assert [(r.levelname, r.getMessage()) for r in crawler_log.records if "요청 대기" in r.getMessage()] == [
        ("INFO", DELAY_LOG)]

@pytest.mark.parametrize("env", [
    {"NEWS_CRAWLER_REQUEST_DELAY": "off"},
    {"K_SERVICE": "tech-news"},
    {"CLOUD_RUN_JOB": "tech-news-job"},
], ids=["off", "cloud_run_service", "cloud_run_job"])
def test_main_without_delay_keeps_sleeps_and_logs(mock_get, mock_sleep, run_main, crawler_log, dev_vm, monkeypatch, env):
    """대기가 꺼진 장비(운영)에서는 쉬는 시간이 재시도 2초뿐이고, 로그가 대기를 넣기 전과 한 줄도 다르지 않다."""
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    article_url = VIEW_URL + "101"
    mock_get.side_effect = [
        make_response(news_post(101)),
        make_response(news_post(102, OUT_OF_RANGE)),
        make_response(status_code=503),
        make_response(DESKTOP_ARTICLE_HTML),
    ]

    assert article_nos(run_main()) == [101]

    assert requested_urls(mock_get) == [BASE_URL, BASE_URL + "&page=2", article_url, article_url]
    assert mock_sleep.call_args_list == [call(2)]
    content = "\n".join(ARTICLE_LINES)
    assert [(r.levelname, r.getMessage()) for r in crawler_log.records] == [
        ("INFO", f"ZDNet NewsCrawler initialized for base URL: {BASE_URL}"),
        ("INFO", "start_date=> 2026-12-22 00:00:00+09:00"),
        ("INFO", "end_date=> 2026-12-25 00:00:00+09:00"),
        ("INFO", f"--- Fetching recent articles from {BASE_URL} ---"),
        ("INFO", f"Fetching articles from {BASE_URL} published from 2026-12-22 to 2026-12-25"),
        ("INFO", f"Fetching page 1: {BASE_URL}"),
        ("INFO", "========================="),
        ("INFO", "title: 지어낸 기사 제목 101"),
        ("INFO", "link: /view/?no=101"),
        ("INFO", "article_datetime: 2026.12.24 AM 09:46"),
        ("INFO", f"Fetching page 2: {BASE_URL}&page=2"),
        ("INFO", "========================="),
        ("INFO", "title: 지어낸 기사 제목 102"),
        ("INFO", "link: /view/?no=102"),
        ("INFO", f"article_datetime: {OUT_OF_RANGE}"),
        ("INFO", "Found 1 recent articles."),
        ("INFO", "\n--- Article 1 ---"),
        ("INFO", "Title: 지어낸 기사 제목 101"),
        ("INFO", f"URL: {article_url}"),
        ("INFO", "Published Date: 2026-12-24"),
        ("INFO", f"Fetching content for article: {article_url}"),
        ("WARNING", f"Request attempt 1/3 failed for {article_url}: HTTP 503. Retrying in 2s..."),
        ("INFO", f"Successfully fetched content for {article_url}"),
        ("INFO", f"Content Snippet (first 100 chars): {content[:100]}..."),
        ("INFO", "Articles saved to zdnet_semiconductor_articles.json"),
        ("INFO", "[수집 집계] zdnet_semiconductor_articles.json: 기간 내 기사 1건, 본문 빈 기사 0건"),
    ]
