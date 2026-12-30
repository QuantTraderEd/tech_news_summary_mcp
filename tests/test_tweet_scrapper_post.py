import os
import re
import sys
import site
import json
import shutil
import logging
import subprocess
import pytest
import datetime as dt

from unittest.mock import MagicMock, PropertyMock, call, patch, mock_open
from selenium.webdriver.common.by import By
from selenium.common.exceptions import (TimeoutException, NoSuchElementException, StaleElementReferenceException,
                                        WebDriverException)

# Add project root to the Python path to allow importing from 'app'
src_path = os.path.dirname(__file__)
pjt_home_path = os.path.join(src_path, os.pardir)
pjt_home_path = os.path.abspath(pjt_home_path)
site.addsitedir(pjt_home_path)

from src.services import tweet_scrapper_post as tsp
from src.services.tweet_scrapper_post import TweetScraper
from src.services.tweet_collect_report import AccountFailure, CollectAbort, CollectAborted, CollectReport


@pytest.fixture
def scraper(tmp_path, monkeypatch):
    """
    Pytest fixture to create a TweetScraper instance with mocked dependencies.
    프로젝트 경로를 tmp_path 로 바꿔 기본 폴더({pjt_home_path}/data)가 실제 체크아웃의 data/ 를 가리키지 않게 한다
    (scrape_user_post 가 수집을 시작할 때 그 폴더의 예전 {user}_posts.json 을 지우기 때문).
    """
    monkeypatch.setattr(tsp, "pjt_home_path", str(tmp_path))
    with patch('src.services.tweet_scrapper_post.ChromeDriverManager'), \
         patch('src.services.tweet_scrapper_post.webdriver.Chrome'):
        
        scraper_instance = TweetScraper()
        # Assign mock driver and wait objects directly to the instance
        scraper_instance.driver = MagicMock()
        scraper_instance.wait = MagicMock()
        scraper_instance.actions = MagicMock()
        yield scraper_instance

def test_set_target_date_range(scraper):
    """Test if the date range is set correctly."""
    start_date = dt.datetime(2023, 1, 1, tzinfo=dt.timezone.utc)
    end_date = dt.datetime(2023, 1, 31, tzinfo=dt.timezone.utc)
    scraper.set_target_date_range(start_date, end_date)
    assert scraper.start_date == start_date
    assert scraper.end_date == end_date

def test_parse_tweet_datetime():
    """Test parsing of tweet datetime strings."""
    # Test valid datetime string
    valid_str = "2025-06-03T22:14:35.000Z"
    expected_dt = dt.datetime(2025, 6, 3, 22, 14, 35, tzinfo=dt.timezone.utc)
    assert TweetScraper().parse_tweet_datetime(valid_str) == expected_dt

    # Test invalid datetime string
    invalid_str = "not-a-valid-date"
    # The function is designed to return an (aware) dt.datetime.min on failure
    failed_dt = TweetScraper().parse_tweet_datetime(invalid_str)
    assert failed_dt == dt.datetime.min.replace(tzinfo=dt.timezone.utc)
    # aware datetime 인 start_date 와 예외 없이 비교 가능해야 한다.
    assert failed_dt < dt.datetime.now(dt.timezone.utc)

@patch('src.services.tweet_scrapper_post.time.sleep')
def test_login_to_twitter_success(mock_sleep, scraper):
    """Test successful login scenario."""
    mock_user_input = MagicMock()
    mock_next_button = MagicMock()
    mock_password_input = MagicMock()
    mock_password_input.get_attribute.return_value = 'password'
    mock_login_button = MagicMock()
    
    # Configure the wait.until to return the mock elements in sequence
    scraper.wait.until.side_effect = [
        mock_user_input,
        mock_next_button,
        mock_password_input,  # For the dynamic step check
        mock_login_button,    # For the login button
        True                  # For the final login confirmation
    ]

    result = scraper.login_to_twitter("testuser", "testpass", "verification_info")
    
    assert result is True
    scraper.driver.get.assert_called_once_with("https://x.com/login")
    # 사용자 이름은 human_like_typing 으로 한 글자씩 입력된다.
    typed_username = "".join(call.args[0] for call in mock_user_input.send_keys.call_args_list)
    assert typed_username == "testuser"
    # 입력창/Next 버튼 클릭은 ActionChains 를 통해 수행된다.
    scraper.actions.move_to_element.assert_any_call(mock_user_input)
    scraper.actions.move_to_element.assert_any_call(mock_next_button)
    mock_password_input.send_keys.assert_called_once_with("testpass")
    mock_login_button.click.assert_called_once()

@patch('src.services.tweet_scrapper_post.time.sleep')
@patch('src.services.tweet_scrapper_post.open', new_callable=mock_open)
def test_login_to_twitter_failure_on_timeout(mock_file_open, mock_sleep, scraper, tmp_path):
    """Test failed login due to a TimeoutException."""
    scraper.wait.until.side_effect = TimeoutException("Element not found.")
    scraper.driver.page_source = "<html>error page</html>"

    result = scraper.login_to_twitter("testuser", "testpass", "info")
    assert result is False

    # 오류 페이지 덤프는 목 처리된 open 으로만 기록되어야 한다 (실제 파일을 건드리지 않음).
    expected_filepath = f"{tmp_path}/login_error_page.html"
    mock_file_open.assert_called_once_with(expected_filepath, "w", encoding="utf-8")
    mock_file_open().write.assert_called_once_with("<html>error page</html>")

@patch('src.services.tweet_scrapper_post.time.sleep')
@patch('src.services.tweet_scrapper_post.open', new_callable=mock_open)
@patch('src.services.tweet_scrapper_post.json.dump')
def test_scrape_user_post_with_date_filtering(mock_json_dump, mock_file_open, mock_sleep, scraper, tmp_path):
    """Test successful scraping and that posts are filtered by date."""
    target_username = "testuser"
    
    # --- Mocking Selenium WebElements ---
    # Mock post 1 (in date range)
    mock_time1 = MagicMock()
    mock_time1.get_attribute.return_value = "2025-06-28T12:00:00.000Z"
    mock_link1 = MagicMock()
    mock_link1.get_attribute.return_value = f"https://x.com/{target_username}/status/1"
    mock_link1.find_element.return_value = mock_time1
    mock_text1 = MagicMock()
    mock_text1.text = "This is a recent tweet."
    
    mock_article1 = MagicMock()
    def find_element_side_effect_1(*args, **kwargs):
        if ".//a[time]" in args[1]: return mock_link1
        if ".//div[@data-testid='tweetText']" in args[1]: return mock_text1
        raise NoSuchElementException
    mock_article1.find_element.side_effect = find_element_side_effect_1

    # Mock post 2 (out of date range)
    mock_time2 = MagicMock()
    mock_time2.get_attribute.return_value = "2024-01-01T12:00:00.000Z"
    mock_link2 = MagicMock()
    mock_link2.get_attribute.return_value = f"https://x.com/{target_username}/status/2"
    mock_link2.find_element.return_value = mock_time2
    mock_text2 = MagicMock()
    mock_text2.text = "This is an old tweet."
    
    mock_article2 = MagicMock()
    def find_element_side_effect_2(*args, **kwargs):
        if ".//a[time]" in args[1]: return mock_link2
        if ".//div[@data-testid='tweetText']" in args[1]: return mock_text2
        raise NoSuchElementException
    mock_article2.find_element.side_effect = find_element_side_effect_2

    scraper.driver.find_elements.return_value = [mock_article1, mock_article2]
    
    # Set a date range that includes post 1 but not post 2
    start_date = dt.datetime(2025, 6, 27, tzinfo=dt.timezone.utc)
    end_date = dt.datetime(2025, 6, 29, tzinfo=dt.timezone.utc)
    scraper.set_target_date_range(start_date, end_date)
    
    post_count = scraper.scrape_user_post(target_username)

    # 기간 안의 게시글 1건만 수집되고, 그 수를 반환한다.
    assert post_count == 1

    # Assert that the profile page was loaded
    scraper.driver.get.assert_called_with(f"https://x.com/{target_username}")
    
    # Assert file was opened for writing
    expected_filepath = f"{tmp_path}/data/{target_username}_posts.json"
    mock_file_open.assert_called_once_with(expected_filepath, 'w', encoding='utf-8')

    # Assert json.dump was called with only the correctly filtered post data
    expected_post_data = {
        'data': [{
            'url': f"https://x.com/{target_username}/status/1",
            'id': '1',
            'created_at': "2025-06-28T12:00:00.000Z",
            'text': "This is a recent tweet.",
            'image_urls': []
        }]
    }
    mock_json_dump.assert_called_once_with(expected_post_data, mock_file_open(), ensure_ascii=False, indent=4)

@patch('src.services.tweet_scrapper_post.time.sleep')
@patch('src.services.tweet_scrapper_post.open', new_callable=mock_open)
@patch('src.services.tweet_scrapper_post.json.dump')
def test_scrape_user_post_skips_unparsable_timestamp(mock_json_dump, mock_file_open, mock_sleep, scraper):
    """작성 시간을 파싱할 수 없는 게시글은 예외 없이 건너뛰어야 한다."""
    target_username = "testuser"

    mock_time = MagicMock()
    mock_time.get_attribute.return_value = "not-a-valid-date"
    mock_link = MagicMock()
    mock_link.get_attribute.return_value = f"https://x.com/{target_username}/status/1"
    mock_link.find_element.return_value = mock_time
    mock_text = MagicMock()
    mock_text.text = "Tweet with broken timestamp."

    mock_article = MagicMock()
    def find_element_side_effect(*args, **kwargs):
        if ".//a[time]" in args[1]: return mock_link
        if ".//div[@data-testid='tweetText']" in args[1]: return mock_text
        raise NoSuchElementException
    mock_article.find_element.side_effect = find_element_side_effect

    scraper.driver.find_elements.return_value = [mock_article]
    scraper.set_target_date_range(dt.datetime(2025, 6, 27, tzinfo=dt.timezone.utc),
                                  dt.datetime(2025, 6, 29, tzinfo=dt.timezone.utc))

    scraper.scrape_user_post(target_username)

    mock_file_open.assert_not_called()
    mock_json_dump.assert_not_called()

@patch('src.services.tweet_scrapper_post.time.sleep')
@patch('src.services.tweet_scrapper_post.open', new_callable=mock_open)
@patch('src.services.tweet_scrapper_post.json.dump')
def test_scrape_user_post_no_posts_found(mock_json_dump, mock_file_open, mock_sleep, scraper):
    """Test scraping when no posts are found on the page."""
    target_username = "nopostuser"
    
    # Simulate find_elements returning an empty list
    scraper.driver.find_elements.return_value = []

    post_count = scraper.scrape_user_post(target_username)

    # 게시글이 없으면 예외 없이 0 을 반환한다.
    assert post_count == 0

    # Assert that no file was opened and no data was dumped because no posts were collected
    mock_file_open.assert_not_called()
    mock_json_dump.assert_not_called()


# ---------------------------------------------------------------------------
# 게시글 이미지 URL 수집 (normalize_image_url / extract_image_urls / scrape_user_post)
# (가짜 화면 요소만 사용하며, 실제 브라우저·x.com 에 접근하지 않는다)
# ---------------------------------------------------------------------------

MEDIA = "https://pbs.twimg.com/media/"


@pytest.mark.parametrize("src, expected", [
    # name=small -> large, 다른 쿼리 값(format)은 유지
    (f"{MEDIA}AbC123?format=jpg&name=small", f"{MEDIA}AbC123?format=jpg&name=large"),
    (f"{MEDIA}AbC123?format=jpg&name=360x360", f"{MEDIA}AbC123?format=jpg&name=large"),
    # name 이 없고 format 만 있으면 name=large 를 뒤에 추가
    (f"{MEDIA}AbC123?format=jpg", f"{MEDIA}AbC123?format=jpg&name=large"),
    # 쿼리가 아예 없으면 name=large 를 새로 붙임
    (f"{MEDIA}AbC123", f"{MEDIA}AbC123?name=large"),
    # 이미 large 이면 그대로
    (f"{MEDIA}AbC123?format=png&name=large", f"{MEDIA}AbC123?format=png&name=large"),
    # name 이 앞에 있으면 그 자리에서 바꾸고 순서를 유지
    (f"{MEDIA}AbC123?name=small&format=jpg", f"{MEDIA}AbC123?name=large&format=jpg"),
    # name 이 여러 개면 첫 위치에 하나만 남김
    (f"{MEDIA}AbC123?name=small&format=jpg&name=360x360", f"{MEDIA}AbC123?name=large&format=jpg"),
])
def test_normalize_image_url_photo(src, expected):
    """사진 URL 은 name 쿼리를 large 로 바꾸거나 추가하고 나머지 쿼리의 순서는 유지한다."""
    assert tsp.normalize_image_url(src) == expected


@pytest.mark.parametrize("src", [
    "https://pbs.twimg.com/profile_images/123/avatar_normal.jpg",
    "https://pbs.twimg.com/card_img/123/abc?format=jpg&name=small",
    "https://pbs.twimg.com/ext_tw_video_thumb/123/pu/img/abc.jpg",
    "https://pbs.twimg.com/amplify_video_thumb/123/img/abc.jpg",
    "https://pbs.twimg.com/tweet_video_thumb/abc.jpg",
    "https://abs-0.twimg.com/emoji/v2/svg/1f600.svg",
    "",
    None,
    123,
    ["https://pbs.twimg.com/media/AbC123"],
])
def test_normalize_image_url_returns_none_for_non_photo(src):
    """사진이 아닌 URL(프로필·링크 카드·동영상 썸네일·이모지)과 빈 값·문자열이 아닌 값은 None 이다."""
    assert tsp.normalize_image_url(src) is None


def make_img(src):
    """get_attribute('src') 가 src 를 돌려주는 가짜 img 요소."""
    img = MagicMock()
    img.get_attribute.side_effect = lambda name: src if name == 'src' else None
    return img


def make_article_with_imgs(srcs):
    """find_elements 가 명시적으로 img 목록을 돌려주는 가짜 article 요소."""
    article = MagicMock()
    article.find_elements.return_value = [make_img(s) for s in srcs]
    return article


def test_extract_image_urls_single_photo(scraper):
    """사진이 1장이면 정규화한 URL 1개를 돌려준다."""
    article = make_article_with_imgs([f"{MEDIA}AbC?format=jpg&name=small"])
    assert scraper.extract_image_urls(article) == [f"{MEDIA}AbC?format=jpg&name=large"]


def test_extract_image_urls_four_photos_keeps_order(scraper):
    """사진이 4장이면 화면에 나온 순서를 유지한다."""
    names = ["D", "A", "C", "B"]
    article = make_article_with_imgs([f"{MEDIA}{n}?format=jpg&name=small" for n in names])
    assert scraper.extract_image_urls(article) == [f"{MEDIA}{n}?format=jpg&name=large" for n in names]


def test_extract_image_urls_deduplicates_same_photo_with_different_size(scraper):
    """같은 사진이 크기만 달리 두 번 나오면 한 번만 담는다."""
    article = make_article_with_imgs([
        f"{MEDIA}AbC?format=jpg&name=small",
        f"{MEDIA}XyZ?format=jpg&name=small",
        f"{MEDIA}AbC?format=jpg&name=360x360",
    ])
    assert scraper.extract_image_urls(article) == [
        f"{MEDIA}AbC?format=jpg&name=large",
        f"{MEDIA}XyZ?format=jpg&name=large",
    ]


def test_extract_image_urls_no_images_returns_empty_list(scraper):
    """이미지가 없으면 빈 목록이다."""
    article = make_article_with_imgs([])
    assert scraper.extract_image_urls(article) == []


def test_extract_image_urls_skips_empty_src_and_non_photo(scraper):
    """src 가 None·빈 문자열인 img 와 사진이 아닌 img 는 건너뛰고 사진만 남긴다."""
    article = make_article_with_imgs([
        None,
        "",
        "https://pbs.twimg.com/profile_images/1/avatar.jpg",
        "https://abs-0.twimg.com/emoji/v2/svg/1f600.svg",
        f"{MEDIA}AbC?format=jpg&name=small",
        "https://pbs.twimg.com/card_img/1/x?format=jpg&name=small",
    ])
    assert scraper.extract_image_urls(article) == [f"{MEDIA}AbC?format=jpg&name=large"]


def test_extract_image_urls_only_non_photo_returns_empty_list(scraper):
    """사진이 아닌 img 만 있으면 빈 목록이다."""
    article = make_article_with_imgs([None, "", "https://pbs.twimg.com/profile_images/1/a.jpg"])
    assert scraper.extract_image_urls(article) == []


def test_extract_image_urls_uses_photo_xpath(scraper):
    """find_elements 는 By.XPATH 와 TWEET_PHOTO_IMG_XPATH 로 호출된다."""
    article = make_article_with_imgs([])
    scraper.extract_image_urls(article)
    article.find_elements.assert_called_once_with(By.XPATH, tsp.TWEET_PHOTO_IMG_XPATH)


def test_tweet_photo_img_xpath_excludes_quoted_tweet_photos():
    """XPath 상수가 tweetPhoto 아래 img 만 고르고 인용 게시글 영역(div[@role='link'])은 제외한다."""
    assert "tweetPhoto" in tsp.TWEET_PHOTO_IMG_XPATH
    assert tsp.TWEET_PHOTO_IMG_XPATH.endswith("//img")
    assert "not(ancestor::div[@role='link']" in tsp.TWEET_PHOTO_IMG_XPATH
    assert tsp.TWEET_PHOTO_IMG_XPATH.startswith(".//")


def test_extract_image_urls_returns_empty_and_warns_when_find_elements_fails(scraper, caplog):
    """find_elements 가 예외를 던지면 [] 를 돌려주고 WARNING 로그를 남긴다."""
    article = MagicMock()
    article.find_elements.side_effect = NoSuchElementException("no element")
    with caplog.at_level(logging.WARNING):
        result = scraper.extract_image_urls(article)
    assert result == []
    assert len(messages(caplog, logging.WARNING)) == 1


def test_extract_image_urls_returns_empty_and_warns_when_img_is_stale(scraper, caplog):
    """img.get_attribute 가 StaleElementReferenceException 을 던지면 [] 를 돌려주고 WARNING 로그를 남긴다."""
    article = MagicMock()
    stale_img = MagicMock()
    stale_img.get_attribute.side_effect = StaleElementReferenceException("stale")
    article.find_elements.return_value = [make_img(f"{MEDIA}AbC?name=small"), stale_img]
    with caplog.at_level(logging.WARNING):
        result = scraper.extract_image_urls(article)
    assert result == []
    assert len(messages(caplog, logging.WARNING)) == 1


def make_scrape_article(username, status_id, created_at, text, img_srcs=None, long_post=False, find_elements_error=None):
    """scrape_user_post 용 가짜 article. find_elements 는 항상 명시적으로 지정한다."""
    time_el = MagicMock()
    time_el.get_attribute.return_value = created_at
    link = MagicMock()
    link.get_attribute.return_value = f"https://x.com/{username}/status/{status_id}"
    link.find_element.return_value = time_el
    text_el = MagicMock()
    text_el.text = text

    article = MagicMock()

    def find_element_side_effect(*args, **kwargs):
        xpath = args[1]
        if ".//a[time]" in xpath:
            return link
        if ".//div[@data-testid='tweetText']" in xpath:
            return text_el
        if "Show more" in xpath and long_post:
            return MagicMock()
        raise NoSuchElementException
    article.find_element.side_effect = find_element_side_effect

    if find_elements_error is not None:
        article.find_elements.side_effect = find_elements_error
    else:
        article.find_elements.return_value = [make_img(s) for s in (img_srcs or [])]
    return article


IN_RANGE = dt.datetime(2025, 6, 27, tzinfo=dt.timezone.utc), dt.datetime(2025, 6, 29, tzinfo=dt.timezone.utc)


@patch('src.services.tweet_scrapper_post.time.sleep')
@patch('src.services.tweet_scrapper_post.open', new_callable=mock_open)
@patch('src.services.tweet_scrapper_post.json.dump')
def test_scrape_user_post_saves_image_urls(mock_json_dump, mock_file_open, mock_sleep, scraper):
    """이미지가 있는 게시글은 정규화한 image_urls 가 저장되고, 텍스트만 있는 게시글은 [] 이다. 키 순서는 text 다음이다."""
    user = "testuser"
    photo_article = make_scrape_article(user, 1, "2025-06-28T12:00:00.000Z", "with photos",
                                        [f"{MEDIA}A?format=jpg&name=small", f"{MEDIA}B?format=png&name=small"])
    text_article = make_scrape_article(user, 2, "2025-06-28T11:00:00.000Z", "text only", [])
    scraper.driver.find_elements.return_value = [photo_article, text_article]
    scraper.set_target_date_range(*IN_RANGE)

    assert scraper.scrape_user_post(user) == 2

    saved = mock_json_dump.call_args.args[0]["data"]
    assert saved[0]["image_urls"] == [f"{MEDIA}A?format=jpg&name=large", f"{MEDIA}B?format=png&name=large"]
    assert saved[1]["image_urls"] == []
    assert list(saved[0].keys()) == ['url', 'id', 'created_at', 'text', 'image_urls']
    photo_article.find_elements.assert_called_with(By.XPATH, tsp.TWEET_PHOTO_IMG_XPATH)


@patch('src.services.tweet_scrapper_post.time.sleep')
@patch('src.services.tweet_scrapper_post.open', new_callable=mock_open)
@patch('src.services.tweet_scrapper_post.json.dump')
def test_scrape_user_post_long_post_keeps_image_urls_and_extracts_before_new_tab(
        mock_json_dump, mock_file_open, mock_sleep, scraper):
    """긴 글(Show more)에서도 image_urls 가 유지되고, 이미지 추출은 새 탭 전환보다 먼저 일어난다."""
    user = "testuser"
    article = make_scrape_article(user, 1, "2025-06-28T12:00:00.000Z", "short preview",
                                  [f"{MEDIA}A?format=jpg&name=small"], long_post=True)

    events = []
    original_return = article.find_elements.return_value

    def tracking_find_elements(*args, **kwargs):
        events.append("extract_images")
        return original_return
    article.find_elements.side_effect = tracking_find_elements
    scraper.driver.switch_to.new_window.side_effect = lambda *a, **k: events.append("new_tab")

    full_text_el = MagicMock()
    full_text_el.text = "full long text"
    scraper.wait.until.return_value = full_text_el
    scraper.driver.find_elements.return_value = [article]
    scraper.set_target_date_range(*IN_RANGE)

    assert scraper.scrape_user_post(user) == 1

    assert events == ["extract_images", "new_tab"]
    saved = mock_json_dump.call_args.args[0]["data"]
    assert len(saved) == 1
    assert saved[0]["text"] == "full long text"
    assert saved[0]["image_urls"] == [f"{MEDIA}A?format=jpg&name=large"]


@patch('src.services.tweet_scrapper_post.time.sleep')
@patch('src.services.tweet_scrapper_post.open', new_callable=mock_open)
@patch('src.services.tweet_scrapper_post.json.dump')
def test_scrape_user_post_saves_post_when_image_extraction_fails(mock_json_dump, mock_file_open, mock_sleep, scraper):
    """이미지 추출(find_elements)이 실패해도 게시글은 텍스트와 image_urls: [] 로 저장된다."""
    user = "testuser"
    article = make_scrape_article(user, 1, "2025-06-28T12:00:00.000Z", "text survives",
                                  find_elements_error=NoSuchElementException("no photo"))
    scraper.driver.find_elements.return_value = [article]
    scraper.set_target_date_range(*IN_RANGE)

    assert scraper.scrape_user_post(user) == 1

    article.find_elements.assert_called_once()
    saved = mock_json_dump.call_args.args[0]["data"]
    assert saved == [{
        'url': f"https://x.com/{user}/status/1",
        'id': '1',
        'created_at': "2025-06-28T12:00:00.000Z",
        'text': "text survives",
        'image_urls': [],
    }]


@patch('src.services.tweet_scrapper_post.time.sleep')
@patch('src.services.tweet_scrapper_post.open', new_callable=mock_open)
@patch('src.services.tweet_scrapper_post.json.dump')
def test_scrape_user_post_does_not_extract_images_for_out_of_range_post(
        mock_json_dump, mock_file_open, mock_sleep, scraper):
    """날짜 범위 밖 게시글에는 extract_image_urls 가 호출되지 않는다."""
    user = "testuser"
    old_article = make_scrape_article(user, 1, "2024-01-01T12:00:00.000Z", "old", [f"{MEDIA}A?name=small"])
    new_article = make_scrape_article(user, 2, "2025-06-28T12:00:00.000Z", "new", [f"{MEDIA}B?name=small"])
    scraper.driver.find_elements.return_value = [old_article, new_article]
    scraper.set_target_date_range(*IN_RANGE)

    with patch.object(TweetScraper, 'extract_image_urls', autospec=True,
                      side_effect=lambda self, article: ["dummy"]) as mock_extract:
        assert scraper.scrape_user_post(user) == 1

    mock_extract.assert_called_once_with(scraper, new_article)
    old_article.find_elements.assert_not_called()
    saved = mock_json_dump.call_args.args[0]["data"]
    assert [p["id"] for p in saved] == ["2"]
    assert saved[0]["image_urls"] == ["dummy"]


# ---------------------------------------------------------------------------
# 작업 폴더(data_dir)와 예전 수집 파일 삭제
# (수집을 시작할 때 그 계정의 예전 파일을 지우므로, 폴더에 {user}_posts.json 이 있으면 이번 실행이 쓴 것이다)
# ---------------------------------------------------------------------------

STALE_TEXT = '{"data": [{"id": "old"}]}'


def put_stale_file(data_dir, user):
    """예전 실행이 남긴 {user}_posts.json 을 만든다"""
    data_dir.mkdir(parents=True, exist_ok=True)
    path = data_dir / f"{user}_posts.json"
    path.write_text(STALE_TEXT, encoding="utf-8")
    return path


def set_articles_by_user(scraper, articles_by_user):
    """driver.get 으로 연 프로필의 계정에 맞는 article 목록을 돌려주게 한다 (없는 계정은 0건)"""
    opened = []
    scraper.driver.get.side_effect = opened.append

    def find_elements(by, xpath):
        if xpath != "//article[@data-testid='tweet']":
            return []
        return articles_by_user.get(opened[-1].rsplit("/", 1)[-1], [])
    scraper.driver.find_elements.side_effect = find_elements
    scraper.set_target_date_range(*IN_RANGE)


def saved_ids(path) -> list:
    return [post["id"] for post in json.loads(path.read_text(encoding="utf-8"))["data"]]


def test_remove_stale_posts_file_deletes_only_that_user_file(tmp_path, caplog):
    """그 계정의 파일만 지우고 INFO 한 줄과 True, 파일이 없으면 로그 없이 False 다."""
    stale = put_stale_file(tmp_path, "testuser")
    others = [put_stale_file(tmp_path, "testuser2"), tmp_path / "summarized_posts.json"]
    others[1].write_text("[]", encoding="utf-8")

    assert tsp.remove_stale_posts_file(str(tmp_path), "testuser") is True

    assert not stale.exists()
    assert all(path.exists() for path in others)
    infos = messages(caplog, logging.INFO)
    assert len(infos) == 1 and str(stale) in infos[0]

    caplog.clear()
    assert tsp.remove_stale_posts_file(str(tmp_path), "testuser") is False
    assert tsp.remove_stale_posts_file(str(tmp_path / "no_such_dir"), "testuser") is False
    assert caplog.records == []


def test_remove_stale_posts_file_raises_when_file_cannot_be_deleted(tmp_path, monkeypatch):
    """지우지 못하면 OSError 를 그대로 올린다 (예전 파일이 남은 채로 수집을 계속하지 않게)."""
    stale = put_stale_file(tmp_path, "testuser")
    monkeypatch.setattr(tsp.os, "remove", MagicMock(side_effect=PermissionError("read-only")))

    with pytest.raises(PermissionError):
        tsp.remove_stale_posts_file(str(tmp_path), "testuser")
    assert stale.exists()


@patch('src.services.tweet_scrapper_post.time.sleep')
def test_scrape_user_post_removes_stale_file_when_zero_posts(mock_sleep, scraper, tmp_path):
    """글이 0건이면 예전 파일이 남지 않는다. 다른 계정의 파일은 그대로다."""
    stale = put_stale_file(tmp_path / "data", "testuser")
    other = put_stale_file(tmp_path / "data", "otheruser")
    scraper.driver.find_elements.return_value = []

    assert scraper.scrape_user_post("testuser") == 0

    assert not stale.exists()
    assert other.read_text(encoding="utf-8") == STALE_TEXT


def test_scrape_user_post_removes_stale_file_even_when_scrape_raises(scraper, tmp_path):
    """프로필 화면을 여는 첫 단계에서 예외가 나도 예전 파일은 이미 지워져 있고, 예외는 그대로 올라온다."""
    stale = put_stale_file(tmp_path / "data", "testuser")
    scraper.driver.get.side_effect = TimeoutException("profile timeout")

    with pytest.raises(TimeoutException):
        scraper.scrape_user_post("testuser")

    assert not stale.exists()


@patch('src.services.tweet_scrapper_post.time.sleep')
def test_zero_post_user_is_not_uploaded(mock_sleep, scraper, tmp_path, caplog):
    """목록 모드: 예전 파일이 있어도 이번에 0건인 계정은 올리지 않고, 글이 있는 계정만 이번 내용으로 올린다."""
    stale = put_stale_file(tmp_path / "data", "zerouser")
    replaced = put_stale_file(tmp_path / "data", "testuser")
    set_articles_by_user(scraper, {
        "testuser": [make_scrape_article("testuser", 1, "2025-06-28T12:00:00.000Z", "new post")]})
    uploaded = []

    def fake_upload(path, date_str):
        with open(path, "r", encoding="utf-8") as f:
            uploaded.append((path, date_str, [post["id"] for post in json.load(f)["data"]]))
        return 0

    with patch('src.services.tweet_scrapper_post.gcs_upload_json.upload_local_file_to_gcs', side_effect=fake_upload):
        total = scraper.scrape_target_users(["zerouser", "testuser"], "20250628", posts_json_upload=True)

    assert total == 1
    assert not stale.exists()
    assert uploaded == [(str(replaced), "20250628", ["1"])]
    assert "zerouser_posts.json 파일이 없습니다!" in messages(caplog, logging.WARNING)


@patch('src.services.tweet_scrapper_post.time.sleep')
def test_user_with_undeletable_stale_file_fails_without_upload(mock_sleep, scraper, tmp_path, monkeypatch, caplog):
    """예전 파일을 지우지 못한 계정은 실패로 세어 올리지 않고, 다음 계정은 계속 수집한다."""
    stale = put_stale_file(tmp_path / "data", "lockeduser")
    set_articles_by_user(scraper, {
        user: [make_scrape_article(user, 1, "2025-06-28T12:00:00.000Z", "new post")] for user in ("lockeduser", "testuser")})
    monkeypatch.setattr(tsp.os, "remove", MagicMock(side_effect=PermissionError("read-only")))

    with patch('src.services.tweet_scrapper_post.gcs_upload_json.upload_local_file_to_gcs') as mock_upload:
        assert scraper.scrape_target_users(["lockeduser", "testuser"], "20250628", posts_json_upload=True) == 1

    assert stale.read_text(encoding="utf-8") == STALE_TEXT
    mock_upload.assert_called_once_with(str(tmp_path / "data" / "testuser_posts.json"), date_str="20250628")
    assert any("[lockeduser]" in m and "건너뜁니다" in m for m in messages(caplog, logging.ERROR))


@patch('src.services.tweet_scrapper_post.time.sleep')
def test_scraper_uses_given_data_dir_for_write_upload_and_error_page(mock_sleep, scraper, tmp_path):
    """data_dir 를 주면 예전 파일 삭제·글 파일·업로드 경로·로그인 실패 화면이 모두 그 폴더를 쓰고 기본 폴더는 건드리지 않는다."""
    work_dir = tmp_path / "work"
    default_file = put_stale_file(tmp_path / "data", "testuser")   # 기본 폴더({pjt_home_path}/data)의 파일
    stale = put_stale_file(work_dir, "zerouser")
    given = TweetScraper(data_dir=str(work_dir))
    given.driver, given.wait = scraper.driver, scraper.wait
    given.driver.page_source = "<html>logged out</html>"
    set_articles_by_user(given, {
        "testuser": [make_scrape_article("testuser", 1, "2025-06-28T12:00:00.000Z", "new post")]})

    with patch('src.services.tweet_scrapper_post.gcs_upload_json.upload_local_file_to_gcs') as mock_upload:
        assert given.scrape_target_users(["zerouser", "testuser"], "20250628", posts_json_upload=True) == 1
    error_page = given.save_login_error_page()

    assert not stale.exists()
    assert saved_ids(work_dir / "testuser_posts.json") == ["1"]
    mock_upload.assert_called_once_with(str(work_dir / "testuser_posts.json"), date_str="20250628")
    assert os.path.dirname(error_page) == str(work_dir)
    assert re.fullmatch(r"login_error_page_\d{6}\.html", os.path.basename(error_page))
    assert os.listdir(tmp_path / "data") == [default_file.name]
    assert default_file.read_text(encoding="utf-8") == STALE_TEXT


@patch('src.services.tweet_scrapper_post.time.sleep')
def test_scraper_default_data_dir_follows_pjt_home_path_at_call_time(mock_sleep, scraper, tmp_path, monkeypatch):
    """data_dir 를 주지 않으면 객체를 만들 때가 아니라 부르는 시점의 {pjt_home_path}/data 를 쓴다."""
    before = put_stale_file(tmp_path / "data", "zerouser")         # 만들 때의 {pjt_home_path}/data
    new_home = tmp_path / "new_home"
    stale = put_stale_file(new_home / "data", "zerouser")
    monkeypatch.setattr(tsp, "pjt_home_path", str(new_home))       # scraper 를 만든 뒤에 바꾼다
    scraper.driver.page_source = "<html>logged out</html>"
    set_articles_by_user(scraper, {
        "testuser": [make_scrape_article("testuser", 1, "2025-06-28T12:00:00.000Z", "new post")]})

    with patch('src.services.tweet_scrapper_post.gcs_upload_json.upload_local_file_to_gcs') as mock_upload:
        assert scraper.scrape_target_users(["zerouser", "testuser"], "20250628", posts_json_upload=True) == 1
    error_page = scraper.save_login_error_page()

    assert not stale.exists()
    assert saved_ids(new_home / "data" / "testuser_posts.json") == ["1"]
    mock_upload.assert_called_once_with(str(new_home / "data" / "testuser_posts.json"), date_str="20250628")
    assert os.path.dirname(error_page) == str(new_home / "data")
    assert os.listdir(tmp_path / "data") == [before.name]


@pytest.mark.parametrize("target", [{"tweet_username": "u1"}, {"tweet_usernames": ["u1"]}])
@pytest.mark.parametrize("data_dir", [None, "/fake/work_dir"])
def test_main_passes_data_dir_to_scraper(main_env, target, data_dir):
    """main(data_dir=) 는 단일·목록 모드 모두 그 폴더로 TweetScraper 를 만들고, 주지 않으면 None(기본 폴더)이다."""
    seen = []

    def fake_scrape(self, user):
        seen.append((user, self.data_dir))
        return 1

    kwargs = {} if data_dir is None else {"data_dir": data_dir}
    with patch.object(tsp.TweetScraper, "login_with_cookies", return_value=True), \
         patch.object(tsp.TweetScraper, "scrape_user_post", autospec=True, side_effect=fake_scrape):
        tsp.main(TODAY_YMD, **target, **kwargs)

    assert seen == [("u1", data_dir)]


# ---------------------------------------------------------------------------
# 쿠키 로그인 / 로그인 확인 / 쿠키 만료 경고 / 사용자 목록 수집 방어
# (가짜 쿠키 데이터만 사용하며, 실제 브라우저·x.com·GCS 에 접근하지 않는다)
# ---------------------------------------------------------------------------

FAKE_AUTH_TOKEN_VALUE = "fake-auth-token-value-for-test"
FAKE_CT0_VALUE = "fake-ct0-value-for-test"
FAKE_COOKIE_VALUES = (FAKE_AUTH_TOKEN_VALUE, FAKE_CT0_VALUE)
FIXED_NOW = dt.datetime(2026, 11, 15, 0, 0, 0, tzinfo=dt.timezone.utc)


def make_fake_cookies(now: dt.datetime, auth_token_days: float = 30, ct0_days: float = 30) -> list:
    """브라우저 확장으로 내보낸 형식(expirationDate: epoch 초)의 가짜 쿠키 목록"""
    return [
        {"name": "auth_token", "value": FAKE_AUTH_TOKEN_VALUE, "domain": ".x.com", "path": "/",
         "sameSite": "no_restriction", "expirationDate": (now + dt.timedelta(days=auth_token_days)).timestamp()},
        {"name": "ct0", "value": FAKE_CT0_VALUE, "domain": ".x.com", "path": "/",
         "sameSite": "Lax", "expirationDate": (now + dt.timedelta(days=ct0_days)).timestamp()},
        {"name": "guest_id", "value": "fake-guest-id", "domain": ".x.com", "path": "/"},
    ]


def messages(caplog, level: int) -> list:
    return [r.getMessage() for r in caplog.records if r.levelno == level]


CRITICAL_PREFIX = "[쿠키 로그인 실패] 쿠키 로그인에 실패해 수집을 진행할 수 없습니다."


def assert_no_cookie_value_logged(caplog):
    """쿠키 값은 어떤 로그에도 남지 않아야 한다."""
    for record in caplog.records:
        text = record.getMessage()
        for value in FAKE_COOKIE_VALUES:
            assert value not in text


@pytest.fixture
def login_env(scraper, tmp_path, monkeypatch):
    """login_with_cookies 테스트용: 가짜 쿠키 파일과 임시 프로젝트 경로(data/ 저장 위치)를 준비한다."""
    cookie_path = tmp_path / "tweet_cookies.json"
    cookie_path.write_text(json.dumps(make_fake_cookies(dt.datetime.now(dt.timezone.utc))), encoding="utf-8")
    monkeypatch.setattr(tsp, "COOKIE_FILE", str(cookie_path))
    monkeypatch.setattr(tsp, "pjt_home_path", str(tmp_path))
    monkeypatch.setattr(tsp, "ENFORCE_LOGIN_CHECK", False)
    scraper.driver.page_source = "<html>logged out page</html>"
    with patch('src.services.tweet_scrapper_post.time.sleep'):
        yield tmp_path


# --- is_login_page_url ---

@pytest.mark.parametrize("url, expected", [
    ("https://x.com/login", True),
    ("https://x.com/i/flow/login", True),
    ("https://x.com/i/flow/login?redirect_after_login=%2Fhome", True),
    ("https://x.com/home", False),
    ("https://x.com/", False),
    ("https://x.com/someone_login", False),
    ("", False),
])
def test_is_login_page_url(url, expected):
    assert tsp.is_login_page_url(url) is expected


# --- is_logged_in ---

def test_is_logged_in_success(scraper, caplog):
    """로그인 상태 요소가 나타나고 로그인 화면이 아니면 로그인된 것으로 판정한다."""
    scraper.wait.until.return_value = MagicMock()
    scraper.driver.current_url = "https://x.com/home"

    with patch('src.services.tweet_scrapper_post.EC.presence_of_element_located') as mock_presence:
        assert scraper.is_logged_in() is True

    scraper.driver.get.assert_called_once_with("https://x.com/home")
    # 세 요소 중 하나라도 나타나기를 기다린다.
    mock_presence.assert_called_once_with((By.XPATH, tsp.LOGGED_IN_ELEMENT_XPATH))
    for testid in ("AppTabBar_Home_Link", "SideNav_AccountSwitcher_Button", "primaryColumn"):
        assert testid in tsp.LOGGED_IN_ELEMENT_XPATH
    assert any("로그인 상태 확인 성공" in m and "https://x.com/home" in m for m in messages(caplog, logging.INFO))
    assert not messages(caplog, logging.ERROR)


def test_is_logged_in_fails_when_element_not_found(scraper, caplog):
    """로그인 상태 요소를 찾지 못하면(TimeoutException) 로그인되지 않은 것으로 판정한다."""
    scraper.wait.until.side_effect = TimeoutException("not found")
    scraper.driver.current_url = "https://x.com/"

    assert scraper.is_logged_in() is False

    errors = messages(caplog, logging.ERROR)
    assert any("[쿠키 로그인 실패]" in m and "tweet_cookies.json" in m and "https://x.com/" in m for m in errors)


@pytest.mark.parametrize("login_url", [
    "https://x.com/login",
    "https://x.com/i/flow/login?redirect_after_login=%2Fhome",
])
def test_is_logged_in_fails_on_login_page(scraper, caplog, login_url):
    """요소를 찾았더라도 로그인 화면으로 이동했으면 로그인되지 않은 것으로 판정한다."""
    scraper.wait.until.return_value = MagicMock()
    scraper.driver.current_url = login_url

    assert scraper.is_logged_in() is False
    assert any("[쿠키 로그인 실패]" in m and login_url in m for m in messages(caplog, logging.ERROR))


# --- login_with_cookies ---

def test_login_with_cookies_success(scraper, login_env, caplog):
    with patch.object(scraper, "is_logged_in", return_value=True) as mock_check:
        assert scraper.login_with_cookies() is True

    mock_check.assert_called_once()
    scraper.driver.get.assert_called_once_with("https://x.com")
    scraper.driver.refresh.assert_called_once()

    # 쿠키는 expirationDate -> expiry(int) 로 바꿔 적용하고, 허용되지 않는 sameSite 값은 제거한다.
    added = [c.args[0] for c in scraper.driver.add_cookie.call_args_list]
    assert [c["name"] for c in added] == ["auth_token", "ct0", "guest_id"]
    assert all("expirationDate" not in c for c in added)
    assert isinstance(added[0]["expiry"], int)
    assert "sameSite" not in added[0]
    assert added[1]["sameSite"] == "Lax"

    # 성공 시에는 화면 소스를 저장하지 않는다.
    assert scraper.login_error_page_path is None
    assert not (login_env / "data").exists()
    assert not messages(caplog, logging.ERROR)
    assert not messages(caplog, logging.CRITICAL)
    assert_no_cookie_value_logged(caplog)


def test_login_with_cookies_observe_mode_continues_on_check_failure(scraper, login_env, caplog):
    """관찰 모드: 로그인 확인이 실패해도 화면 소스만 저장하고 True 를 반환한다."""
    assert tsp.ENFORCE_LOGIN_CHECK is False  # login_env 가 모드를 명시적으로 patch 한다.

    with patch.object(scraper, "is_logged_in", return_value=False):
        assert scraper.login_with_cookies() is True

    saved = list((login_env / "data").glob("login_error_page_*.html"))
    assert len(saved) == 1
    assert re.fullmatch(r"login_error_page_\d{6}\.html", saved[0].name)
    assert saved[0].read_text(encoding="utf-8") == "<html>logged out page</html>"
    assert scraper.login_error_page_path == str(saved[0])
    assert any("관찰 모드" in m for m in messages(caplog, logging.WARNING))
    assert not messages(caplog, logging.CRITICAL)
    assert_no_cookie_value_logged(caplog)


def test_login_with_cookies_enforce_mode_fails_on_check_failure(scraper, login_env, monkeypatch, caplog):
    """강제 모드: 로그인 확인이 실패하면 화면 소스를 저장하고 False 를 반환한다."""
    monkeypatch.setattr(tsp, "ENFORCE_LOGIN_CHECK", True)

    with patch.object(scraper, "is_logged_in", return_value=False):
        assert scraper.login_with_cookies() is False

    assert len(list((login_env / "data").glob("login_error_page_*.html"))) == 1
    assert scraper.login_error_page_path is not None
    crit = messages(caplog, logging.CRITICAL)
    assert len(crit) == 1
    assert crit[0].startswith(CRITICAL_PREFIX) and "강제 모드" in crit[0] and "로그인 상태 확인 실패" in crit[0]
    assert_no_cookie_value_logged(caplog)


def test_login_with_cookies_enforce_mode_succeeds_when_logged_in(scraper, login_env, monkeypatch):
    monkeypatch.setattr(tsp, "ENFORCE_LOGIN_CHECK", True)

    with patch.object(scraper, "is_logged_in", return_value=True):
        assert scraper.login_with_cookies() is True


@pytest.mark.parametrize("enforce", [False, True])
def test_login_with_cookies_page_save_failure_does_not_mask_result(scraper, login_env, monkeypatch, caplog, enforce):
    """화면 소스 저장이 실패해도 경고만 남기고, 원래의 로그인 실패 처리(모드별 반환값)는 그대로다."""
    monkeypatch.setattr(tsp, "ENFORCE_LOGIN_CHECK", enforce)
    # 프로젝트 경로를 일반 파일로 지정해 data/ 디렉토리를 만들 수 없게 한다.
    not_a_dir = login_env / "not_a_dir"
    not_a_dir.write_text("x")
    monkeypatch.setattr(tsp, "pjt_home_path", str(not_a_dir))

    with patch.object(scraper, "is_logged_in", return_value=False):
        assert scraper.login_with_cookies() is (not enforce)

    assert scraper.login_error_page_path is None
    assert any("화면 소스 저장 중 오류" in m for m in messages(caplog, logging.WARNING))


@pytest.mark.parametrize("enforce", [False, True])
def test_login_with_cookies_fails_when_cookie_file_missing(scraper, login_env, monkeypatch, caplog, enforce):
    """쿠키 파일이 없으면 모드와 무관하게 False 를 반환하고 브라우저 작업을 하지 않는다."""
    monkeypatch.setattr(tsp, "ENFORCE_LOGIN_CHECK", enforce)
    monkeypatch.setattr(tsp, "COOKIE_FILE", str(login_env / "no_such_cookies.json"))

    with patch.object(scraper, "is_logged_in") as mock_check:
        assert scraper.login_with_cookies() is False

    mock_check.assert_not_called()
    scraper.driver.get.assert_not_called()
    assert any("[쿠키 파일 오류]" in m for m in messages(caplog, logging.ERROR))
    crit = messages(caplog, logging.CRITICAL)
    assert len(crit) == 1 and crit[0].startswith(CRITICAL_PREFIX) and "쿠키 파일 오류" in crit[0]


@pytest.mark.parametrize("enforce", [False, True])
@pytest.mark.parametrize("content", [
    '[{"name": "auth_token", "value": ',  # JSON 이 깨짐
    '{"name": "auth_token"}',             # 리스트가 아님
    '[]',                                 # 쿠키가 없음
    '["auth_token"]',                     # 쿠키 dict 가 아님
])
def test_login_with_cookies_fails_when_cookie_file_invalid(scraper, login_env, monkeypatch, caplog, enforce, content):
    monkeypatch.setattr(tsp, "ENFORCE_LOGIN_CHECK", enforce)
    (login_env / "tweet_cookies.json").write_text(content, encoding="utf-8")

    with patch.object(scraper, "is_logged_in") as mock_check:
        assert scraper.login_with_cookies() is False

    mock_check.assert_not_called()
    scraper.driver.add_cookie.assert_not_called()
    assert any("[쿠키 파일 오류]" in m for m in messages(caplog, logging.ERROR))
    crit = messages(caplog, logging.CRITICAL)
    assert len(crit) == 1 and crit[0].startswith(CRITICAL_PREFIX) and "쿠키 파일 오류" in crit[0]


def test_login_with_cookies_fails_on_unexpected_browser_error(scraper, login_env, caplog):
    """쿠키 적용 중 예외가 나면 관찰 모드여도 False 를 반환한다(기존 동작 유지)."""
    scraper.driver.add_cookie.side_effect = Exception("invalid cookie domain")

    assert scraper.login_with_cookies() is False
    assert any("[쿠키 로그인 실패]" in m for m in messages(caplog, logging.ERROR))
    crit = messages(caplog, logging.CRITICAL)
    assert len(crit) == 1 and crit[0].startswith(CRITICAL_PREFIX) and "쿠키 적용 중 오류" in crit[0]
    assert_no_cookie_value_logged(caplog)


def test_login_with_cookies_expired_cookie_only_warns(scraper, login_env, caplog):
    """쿠키 만료 점검은 경고만 하고 로그인 진행 여부에는 영향을 주지 않는다."""
    expired = make_fake_cookies(dt.datetime.now(dt.timezone.utc), auth_token_days=-1, ct0_days=2)
    (login_env / "tweet_cookies.json").write_text(json.dumps(expired), encoding="utf-8")

    with patch.object(scraper, "is_logged_in", return_value=True) as mock_check:
        assert scraper.login_with_cookies() is True

    mock_check.assert_called_once()
    assert any("[쿠키 만료] auth_token" in m for m in messages(caplog, logging.ERROR))
    assert any("[쿠키 만료 임박] ct0" in m for m in messages(caplog, logging.WARNING))
    assert_no_cookie_value_logged(caplog)


# --- check_cookie_expiry ---

def test_check_cookie_expiry_expired_and_expiring_soon(scraper, caplog):
    cookies = make_fake_cookies(FIXED_NOW, auth_token_days=-2, ct0_days=3)

    scraper.check_cookie_expiry(cookies, now=FIXED_NOW)

    assert any("[쿠키 만료] auth_token 쿠키가 2.0일 전에 만료됐습니다" in m for m in messages(caplog, logging.ERROR))
    assert any("[쿠키 만료 임박] ct0 쿠키 만료까지 3.0일 남았습니다" in m for m in messages(caplog, logging.WARNING))
    assert_no_cookie_value_logged(caplog)


def test_check_cookie_expiry_far_future_is_info(scraper, caplog):
    cookies = make_fake_cookies(FIXED_NOW, auth_token_days=30, ct0_days=30)

    scraper.check_cookie_expiry(cookies, now=FIXED_NOW)

    infos = messages(caplog, logging.INFO)
    assert any("auth_token 쿠키 만료까지 30.0일 남았습니다" in m for m in infos)
    assert any("ct0 쿠키 만료까지 30.0일 남았습니다" in m for m in infos)
    assert not messages(caplog, logging.WARNING)
    assert not messages(caplog, logging.ERROR)
    assert_no_cookie_value_logged(caplog)


def test_check_cookie_expiry_warning_boundary(scraper, monkeypatch, caplog):
    """COOKIE_EXPIRY_WARNING_DAYS 이내(같은 값 포함)이면 WARNING, 넘으면 INFO 로 남긴다."""
    monkeypatch.setattr(tsp, "COOKIE_EXPIRY_WARNING_DAYS", 7)
    cookies = make_fake_cookies(FIXED_NOW, auth_token_days=7, ct0_days=7.5)

    scraper.check_cookie_expiry(cookies, now=FIXED_NOW)

    assert any("[쿠키 만료 임박] auth_token" in m for m in messages(caplog, logging.WARNING))
    assert not any("ct0" in m for m in messages(caplog, logging.WARNING))
    assert any("ct0 쿠키 만료까지 7.5일 남았습니다" in m for m in messages(caplog, logging.INFO))


def test_check_cookie_expiry_uses_expiry_key(scraper, caplog):
    """expirationDate 대신 expiry(int) 키만 있어도 만료 시각을 계산한다."""
    cookies = [
        {"name": "auth_token", "value": FAKE_AUTH_TOKEN_VALUE,
         "expiry": int((FIXED_NOW - dt.timedelta(days=1)).timestamp())},
        {"name": "ct0", "value": FAKE_CT0_VALUE,
         "expiry": int((FIXED_NOW + dt.timedelta(days=5)).timestamp())},
    ]

    scraper.check_cookie_expiry(cookies, now=FIXED_NOW)

    assert any("[쿠키 만료] auth_token 쿠키가 1.0일 전에 만료됐습니다" in m for m in messages(caplog, logging.ERROR))
    assert any("[쿠키 만료 임박] ct0 쿠키 만료까지 5.0일 남았습니다" in m for m in messages(caplog, logging.WARNING))


def test_check_cookie_expiry_missing_and_session_cookie(scraper, caplog):
    """쿠키가 없으면 ERROR, 만료 정보가 없는 세션 쿠키면 INFO 로 남긴다."""
    cookies = [{"name": "auth_token", "value": FAKE_AUTH_TOKEN_VALUE, "domain": ".x.com"}]

    scraper.check_cookie_expiry(cookies, now=FIXED_NOW)

    assert any("auth_token" in m and "세션 쿠키" in m for m in messages(caplog, logging.INFO))
    errors = messages(caplog, logging.ERROR)
    assert len(errors) == 1
    assert "[쿠키 누락]" in errors[0] and "ct0" in errors[0]
    assert_no_cookie_value_logged(caplog)


# --- upload_login_error_page_to_gcs ---

def test_upload_login_error_page_to_gcs(scraper):
    scraper.login_error_page_path = "/fake/data/login_error_page_010203.html"

    with patch('src.services.tweet_scrapper_post.gcs_upload_json.upload_local_file_to_gcs', return_value=0) as mock_upload:
        scraper.upload_login_error_page_to_gcs("20261115")

    mock_upload.assert_called_once_with("/fake/data/login_error_page_010203.html", date_str="20261115")


def test_upload_login_error_page_to_gcs_skips_without_saved_page(scraper):
    scraper.login_error_page_path = None

    with patch('src.services.tweet_scrapper_post.gcs_upload_json.upload_local_file_to_gcs') as mock_upload:
        scraper.upload_login_error_page_to_gcs("20261115")

    mock_upload.assert_not_called()


def test_upload_login_error_page_to_gcs_only_warns_on_error(scraper, caplog):
    scraper.login_error_page_path = "/fake/data/login_error_page_010203.html"

    with patch('src.services.tweet_scrapper_post.gcs_upload_json.upload_local_file_to_gcs',
               side_effect=Exception("gcs down")):
        scraper.upload_login_error_page_to_gcs("20261115")  # 예외가 올라오지 않아야 한다

    assert any("업로드 중 오류" in m for m in messages(caplog, logging.WARNING))


# --- scrape_target_users (사용자 목록 모드 방어) ---

def make_scrape_side_effect(results: dict):
    """사용자별 결과(게시글 수 또는 예외)를 돌려주는 scrape_user_post 대역"""
    def _scrape(user):
        result = results[user]
        if isinstance(result, Exception):
            raise result
        return result
    return _scrape


def test_scrape_target_users_skips_failed_user_and_continues(scraper, caplog):
    results = {"u1": 2, "u2": TimeoutException("profile timeout"), "u3": 0, "u4": 1}

    with patch.object(scraper, "scrape_user_post", side_effect=make_scrape_side_effect(results)) as mock_scrape, \
         patch.object(scraper, "upload_posts_json_to_gcs") as mock_upload, \
         patch.object(scraper, "is_logged_in") as mock_check:
        total = scraper.scrape_target_users(list(results), "20261115", posts_json_upload=True)

    assert total == 3
    assert mock_scrape.call_count == 4
    # 실패한 사용자는 GCS 업로드도 하지 않는다.
    assert [c.args[0] for c in mock_upload.call_args_list] == ["u1", "u3", "u4"]
    mock_check.assert_not_called()
    assert any("[u2]" in m and "건너뜁니다" in m for m in messages(caplog, logging.ERROR))
    # 루프 종료 후 결과 요약 한 줄
    summary = [r.getMessage() for r in caplog.records if r.getMessage().startswith("수집 결과:")]
    assert len(summary) == 1
    assert "대상 4명" in summary[0] and "성공 3명" in summary[0] and "실패 1명" in summary[0]
    assert "u2" in summary[0] and "게시글 합계 3건" in summary[0]


def test_scrape_target_users_no_upload_when_disabled(scraper):
    with patch.object(scraper, "scrape_user_post", return_value=1), \
         patch.object(scraper, "upload_posts_json_to_gcs") as mock_upload:
        assert scraper.scrape_target_users(["u1", "u2"], "20261115", posts_json_upload=False) == 2

    mock_upload.assert_not_called()


@pytest.mark.parametrize("login_state, expected_tag", [
    (False, "[쿠키 로그인 실패]"),
    (True, "[수집 연속 실패]"),
    (RuntimeError("browser is gone"), "[수집 연속 실패]"),
])
def test_scrape_target_users_aborts_after_consecutive_failures(scraper, monkeypatch, caplog, login_state, expected_tag):
    """연속 MAX_CONSECUTIVE_SCRAPE_FAILURES 명이 실패하면 로그인 상태를 재확인한 뒤 예외로 중단한다."""
    monkeypatch.setattr(tsp, "MAX_CONSECUTIVE_SCRAPE_FAILURES", 3)
    results = {"u1": 1, "u2": TimeoutException(), "u3": TimeoutException(), "u4": TimeoutException(), "u5": 1}
    check_kwargs = ({"side_effect": login_state} if isinstance(login_state, Exception)
                    else {"return_value": login_state})

    with patch.object(scraper, "scrape_user_post", side_effect=make_scrape_side_effect(results)) as mock_scrape, \
         patch.object(scraper, "is_logged_in", **check_kwargs) as mock_check:
        with pytest.raises(Exception) as exc_info:
            scraper.scrape_target_users(list(results), "20261115")

    assert expected_tag in str(exc_info.value)
    # 4번째 사용자에서 연속 3명 실패 -> 5번째 사용자는 시도하지 않는다.
    assert [c.args[0] for c in mock_scrape.call_args_list] == ["u1", "u2", "u3", "u4"]
    mock_check.assert_called_once()
    assert any(expected_tag in m for m in messages(caplog, logging.ERROR))
    assert any(m.startswith("수집 결과:") and "중단으로 미수집 1명" in m
               for m in messages(caplog, logging.WARNING))


def test_scrape_target_users_resets_failure_count_on_success(scraper, monkeypatch):
    """성공한 사용자(게시글 0건 포함)가 나오면 연속 실패 횟수는 0으로 돌아간다."""
    monkeypatch.setattr(tsp, "MAX_CONSECUTIVE_SCRAPE_FAILURES", 3)
    results = {"u1": TimeoutException(), "u2": TimeoutException(), "u3": 0,
               "u4": TimeoutException(), "u5": TimeoutException(), "u6": 5}

    with patch.object(scraper, "scrape_user_post", side_effect=make_scrape_side_effect(results)), \
         patch.object(scraper, "is_logged_in") as mock_check:
        total = scraper.scrape_target_users(list(results), "20261115")

    assert total == 5
    mock_check.assert_not_called()


@pytest.mark.parametrize("login_state, expected_tag", [
    (False, "[쿠키 로그인 실패]"),
    (True, "[수집 게시글 0건]"),
])
def test_scrape_target_users_fails_when_no_posts_collected(scraper, caplog, login_state, expected_tag):
    """대상이 2명 이상인데 게시글 합계가 0건이면 로그인 상태를 재확인해 실패로 처리한다."""
    with patch.object(scraper, "scrape_user_post", return_value=0), \
         patch.object(scraper, "is_logged_in", return_value=login_state) as mock_check:
        with pytest.raises(Exception) as exc_info:
            scraper.scrape_target_users(["u1", "u2"], "20261115")

    assert expected_tag in str(exc_info.value)
    mock_check.assert_called_once()


def test_scrape_target_users_single_target_with_zero_posts_is_ok(scraper):
    """대상 1명이 정상 수집됐는데 게시글이 0건이면 실패가 아니다."""
    with patch.object(scraper, "scrape_user_post", return_value=0), \
         patch.object(scraper, "is_logged_in") as mock_check:
        assert scraper.scrape_target_users(["u1"], "20261115") == 0

    mock_check.assert_not_called()


@pytest.mark.parametrize("login_state, expected_tag", [
    (False, "[쿠키 로그인 실패]"),
    (True, "[수집 전원 실패]"),
])
def test_scrape_target_users_fails_when_single_target_fails(scraper, monkeypatch, caplog, login_state, expected_tag):
    """대상 1명이 예외로 실패하면(성공한 사용자 0명) 로그인 상태를 재확인해 실패로 처리한다."""
    monkeypatch.setattr(tsp, "MAX_CONSECUTIVE_SCRAPE_FAILURES", 3)

    with patch.object(scraper, "scrape_user_post", side_effect=TimeoutException("profile timeout")), \
         patch.object(scraper, "upload_posts_json_to_gcs") as mock_upload, \
         patch.object(scraper, "is_logged_in", return_value=login_state) as mock_check:
        with pytest.raises(Exception) as exc_info:
            scraper.scrape_target_users(["u1"], "20261115", posts_json_upload=True)

    assert expected_tag in str(exc_info.value)
    mock_check.assert_called_once()
    mock_upload.assert_not_called()
    assert any(expected_tag in m for m in messages(caplog, logging.ERROR))


def test_scrape_target_users_all_failed_takes_precedence_over_zero_posts(scraper, monkeypatch, caplog):
    """대상 2명이 모두 예외로 실패하면(연속 실패 한도 미만) 전원 실패로 한 번만 중단한다."""
    monkeypatch.setattr(tsp, "MAX_CONSECUTIVE_SCRAPE_FAILURES", 3)

    with patch.object(scraper, "scrape_user_post", side_effect=TimeoutException("profile timeout")) as mock_scrape, \
         patch.object(scraper, "is_logged_in", return_value=True) as mock_check:
        with pytest.raises(Exception) as exc_info:
            scraper.scrape_target_users(["u1", "u2"], "20261115")

    assert "[수집 전원 실패]" in str(exc_info.value)
    assert mock_scrape.call_count == 2
    # 재확인(= _abort_scraping)은 한 번만 일어나고, 연속 실패·게시글 0건 태그는 쓰지 않는다.
    mock_check.assert_called_once()
    errors = messages(caplog, logging.ERROR)
    assert sum("[수집 전원 실패]" in m for m in errors) == 1
    assert not any("[수집 게시글 0건]" in m or "[수집 연속 실패]" in m for m in errors)


# --- main() 연동 ---

TODAY_YMD = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%d")


@pytest.fixture
def main_env(tmp_path, monkeypatch):
    """main() 테스트용: 가짜 설정 파일과 가짜 웹드라이버를 준비한다."""
    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps({"TWEET_USERNAME": "fake-user",
                                       "TWEET_PASSWORD": "fake-password",
                                       "VERIFICATION_INFO": "fake-info"}), encoding="utf-8")
    monkeypatch.setattr(tsp, "CONFIG_FILE", str(config_path))

    fake_driver = MagicMock()

    def fake_set_webdriver(self):
        self.driver = fake_driver
        self.wait = MagicMock()
        self.actions = MagicMock()

    monkeypatch.setattr(tsp.TweetScraper, "set_webdriver", fake_set_webdriver)
    return fake_driver


def test_main_exits_when_login_fails(main_env):
    """login_with_cookies() 가 False 면 수집 없이 sys.exit(1) 하고, 저장한 화면 소스 업로드를 시도한다."""
    with patch.object(tsp.TweetScraper, "login_with_cookies", return_value=False), \
         patch.object(tsp.TweetScraper, "upload_login_error_page_to_gcs") as mock_upload_page, \
         patch.object(tsp.TweetScraper, "scrape_user_post") as mock_scrape:
        with pytest.raises(SystemExit) as exc_info:
            tsp.main(TODAY_YMD, posts_json_upload=True, tweet_usernames=["u1", "u2"])

    assert exc_info.value.code == 1
    mock_upload_page.assert_called_once_with(TODAY_YMD)
    mock_scrape.assert_not_called()
    main_env.quit.assert_called_once()


def test_main_does_not_upload_error_page_when_upload_disabled(main_env):
    with patch.object(tsp.TweetScraper, "login_with_cookies", return_value=True), \
         patch.object(tsp.TweetScraper, "upload_login_error_page_to_gcs") as mock_upload_page, \
         patch.object(tsp.TweetScraper, "scrape_user_post", return_value=1):
        tsp.main(TODAY_YMD, posts_json_upload=False, tweet_usernames=["u1", "u2"])

    mock_upload_page.assert_not_called()


def test_main_list_mode_skips_failed_user(main_env):
    results = {"u1": TimeoutException("profile timeout"), "u2": 2, "u3": 0}

    with patch.object(tsp.TweetScraper, "login_with_cookies", return_value=True), \
         patch.object(tsp.TweetScraper, "upload_login_error_page_to_gcs"), \
         patch.object(tsp.TweetScraper, "scrape_user_post", side_effect=make_scrape_side_effect(results)), \
         patch.object(tsp.TweetScraper, "upload_posts_json_to_gcs") as mock_upload:
        tsp.main(TODAY_YMD, posts_json_upload=True, tweet_usernames=list(results))  # sys.exit 하지 않아야 한다

    assert [c.args[0] for c in mock_upload.call_args_list] == ["u2", "u3"]
    main_env.quit.assert_called_once()


def test_main_exits_after_consecutive_scrape_failures(main_env, monkeypatch):
    monkeypatch.setattr(tsp, "MAX_CONSECUTIVE_SCRAPE_FAILURES", 3)

    with patch.object(tsp.TweetScraper, "login_with_cookies", return_value=True), \
         patch.object(tsp.TweetScraper, "scrape_user_post", side_effect=TimeoutException("timeout")) as mock_scrape, \
         patch.object(tsp.TweetScraper, "is_logged_in", return_value=False) as mock_check:
        with pytest.raises(SystemExit) as exc_info:
            tsp.main(TODAY_YMD, posts_json_upload=False, tweet_usernames=["u1", "u2", "u3", "u4"])

    assert exc_info.value.code == 1
    assert mock_scrape.call_count == 3
    mock_check.assert_called_once()
    main_env.quit.assert_called_once()


def test_main_single_user_mode_fails_immediately(main_env):
    """단일 사용자 모드는 예외가 나면 재확인 없이 바로 실패한다."""
    with patch.object(tsp.TweetScraper, "login_with_cookies", return_value=True), \
         patch.object(tsp.TweetScraper, "scrape_user_post", side_effect=TimeoutException("timeout")), \
         patch.object(tsp.TweetScraper, "is_logged_in") as mock_check:
        with pytest.raises(SystemExit) as exc_info:
            tsp.main(TODAY_YMD, posts_json_upload=False, tweet_username="u1")

    assert exc_info.value.code == 1
    mock_check.assert_not_called()


def test_main_single_user_mode_zero_posts_is_ok(main_env):
    with patch.object(tsp.TweetScraper, "login_with_cookies", return_value=True), \
         patch.object(tsp.TweetScraper, "scrape_user_post", return_value=0), \
         patch.object(tsp.TweetScraper, "upload_posts_json_to_gcs") as mock_upload:
        tsp.main(TODAY_YMD, posts_json_upload=True, tweet_username="u1")  # sys.exit 하지 않아야 한다

    mock_upload.assert_called_once_with("u1", TODAY_YMD)


# --- 쿠키 로그인 실패 CRITICAL 로그 (경로별 구분 / main 연동) ---

def test_login_with_cookies_unexpected_error_logs_error_with_traceback_and_critical(scraper, login_env, caplog):
    """경로 2: traceback 포함 ERROR 와 CRITICAL 이 각각 1건 남고, CRITICAL 에는 예외 메시지(쿠키 값)가 없다."""
    scraper.driver.add_cookie.side_effect = Exception(f"bad cookie {FAKE_AUTH_TOKEN_VALUE} {FAKE_CT0_VALUE}")

    assert scraper.login_with_cookies() is False

    errors = [r for r in caplog.records if r.levelno == logging.ERROR and "예상치 못한 오류" in r.getMessage()]
    assert len(errors) == 1 and errors[0].exc_info is not None
    crit = [r for r in caplog.records if r.levelno == logging.CRITICAL]
    assert len(crit) == 1
    assert crit[0].exc_info is None
    text = crit[0].getMessage()
    assert text.startswith(CRITICAL_PREFIX)
    for value in FAKE_COOKIE_VALUES:
        assert value not in text
    assert "bad cookie" not in text


def test_login_with_cookies_critical_reasons_are_distinguishable(scraper, login_env, monkeypatch, caplog):
    """세 실패 경로의 CRITICAL 문구는 공통 접두어로 시작하지만 사유 부분이 서로 다르다."""
    collected = {}

    # 경로 1: 쿠키 파일 없음
    monkeypatch.setattr(tsp, "COOKIE_FILE", str(login_env / "no_such_cookies.json"))
    caplog.clear()
    assert scraper.login_with_cookies() is False
    collected["file"] = messages(caplog, logging.CRITICAL)

    # 경로 2: 쿠키 적용 중 예외
    monkeypatch.setattr(tsp, "COOKIE_FILE", str(login_env / "tweet_cookies.json"))
    scraper.driver.add_cookie.side_effect = Exception("boom")
    caplog.clear()
    assert scraper.login_with_cookies() is False
    collected["apply"] = messages(caplog, logging.CRITICAL)
    scraper.driver.add_cookie.side_effect = None

    # 경로 3: 강제 모드에서 로그인 확인 실패
    monkeypatch.setattr(tsp, "ENFORCE_LOGIN_CHECK", True)
    caplog.clear()
    with patch.object(scraper, "is_logged_in", return_value=False):
        assert scraper.login_with_cookies() is False
    collected["enforce"] = messages(caplog, logging.CRITICAL)

    assert all(len(v) == 1 and v[0].startswith(CRITICAL_PREFIX) for v in collected.values())
    texts = {k: v[0] for k, v in collected.items()}
    assert len(set(texts.values())) == 3
    assert "쿠키 파일 오류" in texts["file"]
    assert "쿠키 적용 중 오류" in texts["apply"]
    assert "로그인 상태 확인 실패" in texts["enforce"] and "강제 모드" in texts["enforce"]


def test_login_with_cookies_observe_mode_has_warning_but_no_critical(scraper, login_env, monkeypatch, caplog):
    """관찰 모드(True 반환): WARNING 은 남고 CRITICAL 은 없다."""
    monkeypatch.setattr(tsp, "ENFORCE_LOGIN_CHECK", False)
    with patch.object(scraper, "is_logged_in", return_value=False):
        assert scraper.login_with_cookies() is True
    assert any("관찰 모드" in m for m in messages(caplog, logging.WARNING))
    assert not messages(caplog, logging.CRITICAL)


@pytest.mark.parametrize("scenario", ["cookie_file_missing", "apply_error", "enforce_check_failed"])
def test_main_logs_critical_and_exits_when_cookie_login_fails(main_env, tmp_path, monkeypatch, caplog, scenario):
    """실제 login_with_cookies 를 거쳐 main() 을 호출해도 CRITICAL 1건이 남고 sys.exit(1) 로 끝난다."""
    cookie_path = tmp_path / "tweet_cookies.json"
    cookie_path.write_text(json.dumps(make_fake_cookies(dt.datetime.now(dt.timezone.utc))), encoding="utf-8")
    monkeypatch.setattr(tsp, "COOKIE_FILE", str(cookie_path))
    monkeypatch.setattr(tsp, "pjt_home_path", str(tmp_path))
    monkeypatch.setattr(tsp, "ENFORCE_LOGIN_CHECK", scenario == "enforce_check_failed")
    main_env.page_source = "<html>logged out</html>"
    if scenario == "cookie_file_missing":
        monkeypatch.setattr(tsp, "COOKIE_FILE", str(tmp_path / "no_such_cookies.json"))
    elif scenario == "apply_error":
        main_env.add_cookie.side_effect = Exception("boom")

    with patch('src.services.tweet_scrapper_post.time.sleep'), \
         patch.object(tsp.TweetScraper, "is_logged_in", return_value=False), \
         patch.object(tsp.TweetScraper, "upload_login_error_page_to_gcs"), \
         patch.object(tsp.TweetScraper, "scrape_user_post") as mock_scrape:
        with pytest.raises(SystemExit) as exc_info:
            tsp.main(TODAY_YMD, posts_json_upload=True, tweet_usernames=["u1"])

    assert exc_info.value.code == 1
    mock_scrape.assert_not_called()
    crit = messages(caplog, logging.CRITICAL)
    assert len(crit) == 1 and crit[0].startswith(CRITICAL_PREFIX)
    assert_no_cookie_value_logged(caplog)


# ---------------------------------------------------------------------------
# TweetScraper.extract_post_data (게시글 1건 읽기)
# ---------------------------------------------------------------------------

EPD_USER = "testuser"
EPD_URL = f"https://x.com/{EPD_USER}/status/123"
EPD_CREATED_AT = "2025-06-28T12:00:00.000Z"


def make_epd_article(created_at=EPD_CREATED_AT, text="hello", img_srcs=None, long_post=False, status_id=123):
    """extract_post_data 용 가짜 article. (article, link 요소) 를 돌려준다."""
    article = make_scrape_article(EPD_USER, status_id, created_at, text, img_srcs, long_post=long_post)
    link = article.find_element(By.XPATH, ".//a[time]")
    return article, link


def epd_scraper(scraper):
    # set_target_date_range 는 INFO 로그를 남기므로, 로그 줄 수를 세는 테스트를 위해 속성을 직접 지정한다.
    scraper.start_date, scraper.end_date = IN_RANGE
    return scraper


def test_extract_post_data_ok_returns_five_keys(scraper):
    """정상 게시글은 (ok, dict) 이고 dict 는 url/id/created_at/text/image_urls 다섯 키를 순서대로 가진다."""
    epd_scraper(scraper)
    article, _ = make_epd_article(text="hello world", img_srcs=[f"{MEDIA}A?format=jpg&name=small"])

    status, post_data = scraper.extract_post_data(article, set())

    assert status == tsp.POST_STATUS_OK == "ok"
    assert post_data == {
        'url': EPD_URL,
        'id': '123',
        'created_at': EPD_CREATED_AT,
        'text': "hello world",
        'image_urls': [f"{MEDIA}A?format=jpg&name=large"],
    }
    assert list(post_data.keys()) == ['url', 'id', 'created_at', 'text', 'image_urls']
    scraper.driver.switch_to.new_window.assert_not_called()


def test_extract_post_data_status_constants():
    """상태 상수 값이 계약과 같고 서로 다르다."""
    assert tsp.POST_STATUS_OK == "ok"
    assert tsp.POST_STATUS_DUPLICATE == "duplicate"
    assert tsp.POST_STATUS_OUT_OF_RANGE == "out_of_range"
    assert tsp.POST_STATUS_ERROR == "error"
    assert len({tsp.POST_STATUS_OK, tsp.POST_STATUS_DUPLICATE,
                tsp.POST_STATUS_OUT_OF_RANGE, tsp.POST_STATUS_ERROR}) == 4


def test_extract_post_data_default_processed_post_urls_is_none(scraper):
    """processed_post_urls 인자를 생략해도 동작한다 (중복 검사 안 함)."""
    epd_scraper(scraper)
    article, _ = make_epd_article()

    status, post_data = scraper.extract_post_data(article)

    assert status == tsp.POST_STATUS_OK
    assert post_data['url'] == EPD_URL


def test_extract_post_data_duplicate_when_url_in_set(scraper, caplog):
    """집합에 url 이 있으면 (duplicate, None). 시각 읽기·이미지 추출은 하지 않고 로그도 남기지 않는다."""
    epd_scraper(scraper)
    article, link = make_epd_article(img_srcs=[f"{MEDIA}A?name=small"])

    with caplog.at_level(logging.DEBUG):
        result = scraper.extract_post_data(article, {EPD_URL})

    assert result == (tsp.POST_STATUS_DUPLICATE, None)
    link.find_element.assert_not_called()  # 중복 검사가 time 요소 읽기보다 먼저
    article.find_elements.assert_not_called()
    assert [r for r in caplog.records if r.levelno >= logging.INFO] == []


def test_extract_post_data_duplicate_checked_before_date_range(scraper):
    """구간 밖 게시글이라도 이미 처리한 url 이면 duplicate 다 (out_of_range 가 아님)."""
    epd_scraper(scraper)
    article, _ = make_epd_article(created_at="2020-01-01T00:00:00.000Z")

    status, post_data = scraper.extract_post_data(article, {EPD_URL})

    assert (status, post_data) == (tsp.POST_STATUS_DUPLICATE, None)


def test_extract_post_data_other_url_in_set_is_not_duplicate(scraper):
    """집합에 다른 url 만 있으면 OK 다."""
    epd_scraper(scraper)
    article, _ = make_epd_article()

    status, post_data = scraper.extract_post_data(article, {f"https://x.com/{EPD_USER}/status/999"})

    assert status == tsp.POST_STATUS_OK
    assert post_data['id'] == '123'


def test_extract_post_data_none_processed_urls_skips_duplicate_check(scraper):
    """processed_post_urls=None 이면 같은 url 이어도 OK 이고, 빈 집합이어도 OK 다."""
    epd_scraper(scraper)
    article, _ = make_epd_article()

    assert scraper.extract_post_data(article, None)[0] == tsp.POST_STATUS_OK
    assert scraper.extract_post_data(article, set())[0] == tsp.POST_STATUS_OK


def test_extract_post_data_does_not_modify_processed_post_urls(scraper):
    """OK / duplicate / out_of_range / error 어느 경우에도 넘긴 집합은 호출 전과 같다."""
    epd_scraper(scraper)
    seen = {f"https://x.com/{EPD_USER}/status/1", f"https://x.com/{EPD_USER}/status/2"}
    snapshot = set(seen)

    ok_article, _ = make_epd_article()
    assert scraper.extract_post_data(ok_article, seen)[0] == tsp.POST_STATUS_OK
    assert seen == snapshot

    dup_article, _ = make_epd_article(status_id=1)
    assert scraper.extract_post_data(dup_article, seen)[0] == tsp.POST_STATUS_DUPLICATE
    assert seen == snapshot

    old_article, _ = make_epd_article(created_at="2020-01-01T00:00:00.000Z", status_id=3)
    assert scraper.extract_post_data(old_article, seen)[0] == tsp.POST_STATUS_OUT_OF_RANGE
    assert seen == snapshot

    err_article, _ = make_epd_article(status_id=4)
    err_article.find_element.side_effect = NoSuchElementException
    assert scraper.extract_post_data(err_article, seen)[0] == tsp.POST_STATUS_ERROR
    assert seen == snapshot


def test_extract_post_data_does_not_modify_frozenset(scraper):
    """frozenset 도 받을 수 있다 (add 를 호출하지 않는다는 증거)."""
    epd_scraper(scraper)
    article, _ = make_epd_article()

    status, _ = scraper.extract_post_data(article, frozenset({"https://x.com/other/status/1"}))

    assert status == tsp.POST_STATUS_OK


@pytest.mark.parametrize("created_at", [
    "2025-06-26T23:59:59.000Z",  # start_date 직전
    "2020-01-01T00:00:00.000Z",  # 한참 앞
    "2025-06-29T00:00:01.000Z",  # end_date 직후
    "2030-01-01T00:00:00.000Z",  # 한참 뒤
])
def test_extract_post_data_out_of_range(scraper, caplog, created_at):
    """구간 앞/뒤 게시글은 (out_of_range, None) 이고 INFO 로그 1줄(skip ...), 이미지 추출·새 탭 전환은 없다."""
    epd_scraper(scraper)
    article, _ = make_epd_article(created_at=created_at, img_srcs=[f"{MEDIA}A?name=small"])

    with caplog.at_level(logging.INFO):
        result = scraper.extract_post_data(article, set())

    assert result == (tsp.POST_STATUS_OUT_OF_RANGE, None)
    infos = messages(caplog, logging.INFO)
    assert len(infos) == 1
    assert infos[0].startswith(f"skip {EPD_URL}...")
    assert "is outside target date" in infos[0] and created_at in infos[0]
    assert messages(caplog, logging.WARNING) == []
    article.find_elements.assert_not_called()
    scraper.driver.switch_to.new_window.assert_not_called()


@pytest.mark.parametrize("created_at", [
    "2025-06-27T00:00:00.000Z",  # start_date 와 정확히 같음
    "2025-06-29T00:00:00.000Z",  # end_date 와 정확히 같음
])
def test_extract_post_data_boundary_times_are_inclusive(scraper, created_at):
    """작성 시각이 start_date / end_date 와 정확히 같으면 OK (양 끝 포함)."""
    epd_scraper(scraper)
    article, _ = make_epd_article(created_at=created_at)

    status, post_data = scraper.extract_post_data(article, set())

    assert status == tsp.POST_STATUS_OK
    assert post_data['created_at'] == created_at


def test_extract_post_data_error_when_link_element_missing(scraper, caplog):
    """링크 요소(a[time])가 없으면 (error, None), WARNING 1줄 (url/시각을 모르므로 'plz checkup' 줄은 없음)."""
    epd_scraper(scraper)
    article, _ = make_epd_article()
    article.find_element.side_effect = NoSuchElementException("no link")

    with caplog.at_level(logging.INFO):
        result = scraper.extract_post_data(article, set())

    assert result == (tsp.POST_STATUS_ERROR, None)
    warnings = messages(caplog, logging.WARNING)
    assert len(warnings) == 1
    assert "find_element" in warnings[0]


def test_extract_post_data_error_when_time_element_missing(scraper, caplog):
    """time 요소가 없으면 (error, None), WARNING 1줄 (시각이 None 이라 'plz checkup' 줄은 없음)."""
    epd_scraper(scraper)
    article, link = make_epd_article()
    link.find_element.side_effect = NoSuchElementException("no time")

    with caplog.at_level(logging.INFO):
        result = scraper.extract_post_data(article, set())

    assert result == (tsp.POST_STATUS_ERROR, None)
    warnings = messages(caplog, logging.WARNING)
    assert len(warnings) == 1
    assert not any("plz checkup" in w for w in warnings)


def test_extract_post_data_no_text_when_text_element_missing(scraper, caplog):
    """구간 안인데 본문 요소가 없으면(이미지·동영상만 있는 글, X Article 등) (no_text, None) 으로 건너뛰고 WARNING 1줄을 남긴다."""
    epd_scraper(scraper)
    article, link = make_epd_article()
    original = article.find_element.side_effect

    def no_text(*args, **kwargs):
        if "tweetText" in args[1]:
            raise NoSuchElementException("no text")
        return original(*args, **kwargs)
    article.find_element.side_effect = no_text

    with caplog.at_level(logging.INFO):
        result = scraper.extract_post_data(article, set())

    assert result == (tsp.POST_STATUS_NO_TEXT, None)
    warnings = messages(caplog, logging.WARNING)
    assert len(warnings) == 1
    assert "has no text" in warnings[0] and EPD_URL in warnings[0] and EPD_CREATED_AT in warnings[0]
    article.find_elements.assert_not_called()


def test_extract_post_data_out_of_range_is_judged_before_text(scraper, caplog):
    """구간 밖 게시글은 본문 요소가 없어도 (out_of_range, None) 이다. (본문을 찾기 전에 구간을 본다)"""
    epd_scraper(scraper)
    scraper.start_date = scraper.end_date = scraper.parse_tweet_datetime("2000-01-01T00:00:00.000Z")
    article, link = make_epd_article()
    original = article.find_element.side_effect

    def no_text(*args, **kwargs):
        if "tweetText" in args[1]:
            raise NoSuchElementException("no text")
        return original(*args, **kwargs)
    article.find_element.side_effect = no_text

    with caplog.at_level(logging.INFO):
        result = scraper.extract_post_data(article, set())

    assert result == (tsp.POST_STATUS_OUT_OF_RANGE, None)
    assert messages(caplog, logging.WARNING) == []


def test_extract_post_data_error_on_stale_element(scraper, caplog):
    """StaleElementReferenceException 도 (error, None) + WARNING 으로 처리한다."""
    epd_scraper(scraper)
    article, link = make_epd_article()
    link.find_element.side_effect = StaleElementReferenceException("stale")

    with caplog.at_level(logging.INFO):
        result = scraper.extract_post_data(article, set())

    assert result == (tsp.POST_STATUS_ERROR, None)
    assert len(messages(caplog, logging.WARNING)) == 1


def test_extract_post_data_long_post_success(scraper):
    """긴 글은 새 탭에서 전체 본문을 읽고, 탭을 닫은 뒤 원래 창으로 돌아온다. 이미지는 탭 전환 전에 읽는다."""
    epd_scraper(scraper)
    article, _ = make_epd_article(text="short preview", img_srcs=[f"{MEDIA}A?format=jpg&name=small"], long_post=True)
    scraper.driver.current_window_handle = "orig-window"
    events = []
    image_result = article.find_elements.return_value
    article.find_elements.side_effect = lambda *a, **k: (events.append("images"), image_result)[1]
    scraper.driver.switch_to.new_window.side_effect = lambda *a, **k: events.append("new_tab")
    scraper.driver.close.side_effect = lambda: events.append("close")
    scraper.driver.switch_to.window.side_effect = lambda h: events.append(f"window:{h}")
    full_text_el = MagicMock()
    full_text_el.text = "full long text"
    scraper.wait.until.return_value = full_text_el

    with patch('src.services.tweet_scrapper_post.time.sleep'):
        status, post_data = scraper.extract_post_data(article, set())

    assert status == tsp.POST_STATUS_OK
    assert post_data['text'] == "full long text"
    assert post_data['image_urls'] == [f"{MEDIA}A?format=jpg&name=large"]
    scraper.driver.switch_to.new_window.assert_called_once_with('tab')
    scraper.driver.get.assert_called_once_with(EPD_URL)
    assert events == ["images", "new_tab", "close", "window:orig-window"]


def test_extract_post_data_long_post_timeout_is_not_saved(scraper, caplog):
    """긴 글 본문 대기가 두 번 모두 타임아웃이면 (long_text_failed, None), WARNING 3줄. 탭은 시도마다 닫고 원래 창으로 돌아온다."""
    epd_scraper(scraper)
    article, _ = make_epd_article(text="short preview", long_post=True)
    scraper.driver.current_window_handle = "orig-window"
    scraper.wait.until.side_effect = TimeoutException("timeout")

    with patch('src.services.tweet_scrapper_post.time.sleep'), caplog.at_level(logging.INFO):
        result = scraper.extract_post_data(article, set())

    assert result == (tsp.POST_STATUS_LONG_TEXT_FAILED, None)
    assert scraper.driver.close.call_args_list == [call(), call()]
    assert scraper.driver.switch_to.window.call_args_list == [call("orig-window"), call("orig-window")]
    warnings = messages(caplog, logging.WARNING)
    assert len(warnings) == 3
    assert warnings[2] == f"[긴 글 본문 실패] {EPD_URL} | {EPD_CREATED_AT}"


def test_extract_post_data_long_post_non_timeout_error_closes_tab_and_propagates(scraper):
    """긴 글 읽기 중 TimeoutException 이 아닌 예외는 밖으로 나가되, 탭은 닫고 원래 창으로 돌아온다."""
    epd_scraper(scraper)
    article, _ = make_epd_article(long_post=True)
    scraper.driver.current_window_handle = "orig-window"
    scraper.driver.get.side_effect = RuntimeError("driver crashed")

    with patch('src.services.tweet_scrapper_post.time.sleep'):
        with pytest.raises(RuntimeError, match="driver crashed"):
            scraper.extract_post_data(article, set())

    scraper.driver.close.assert_called_once_with()
    scraper.driver.switch_to.window.assert_called_once_with("orig-window")


# --- 긴 글 본문 시간 초과: 재시도, 끝내 실패, 실행 단위 한도, 화면 상태 진단, 집계 ---
# (가짜 드라이버만 사용하며, 실제 브라우저·x.com 에 접근하지 않는다)

TIMED_OUT = TimeoutException("timeout")
LONG_TEXT_TIMEOUT_PREFIX = "[긴 글 시간 초과]"
LONG_TEXT_RETRY_OK_PREFIX = "[긴 글 재시도 성공]"
LONG_TEXT_RETRY_LIMIT_PREFIX = "[긴 글 재시도 한도]"
LONG_TEXT_FAILED_PREFIX = "[긴 글 본문 실패]"
LONG_TEXT_FAILURE_LIMIT_PREFIX = "[긴 글 본문 실패 한도]"
PROFILE_ARTICLE_XPATH = "//article[@data-testid='tweet']"


def epd_url(status_id) -> str:
    return f"https://x.com/{EPD_USER}/status/{status_id}"


def long_article(status_id):
    """타임라인의 긴 글(Show more) 1건. 타임라인 본문은 앞부분뿐이다."""
    return make_epd_article(text=f"preview {status_id}", long_post=True, status_id=status_id)[0]


def short_article(status_id):
    return make_epd_article(text=f"short {status_id}", status_id=status_id)[0]


class FakeLongPostTabs:
    """
    긴 글을 여는 새 탭의 대역. 원래 창(프로필 화면)과 새 탭을 구별한다.
    - bodies: 게시글 id -> 그 글을 열 때마다 차례로 쓸 결과 목록 (문자열이면 본문, 예외이면 본문 대기에서 나는 예외).
      목록에 없는 글을 열거나 목록보다 여러 번 열면 AssertionError 다.
    - articles: 원래 창의 게시글 목록 (스크롤마다 같은 목록)
    - events: new_tab / get:<id> / close / window:<창> 을 일어난 순서대로 남긴다.
    """

    def __init__(self, scraper, bodies, articles=()):
        self.bodies = {str(status_id): list(results) for status_id, results in bodies.items()}
        self.articles = list(articles)
        self.events = []
        self.in_tab = False
        self.opened_url = None
        driver = scraper.driver
        driver.current_window_handle = "orig-window"
        driver.title = "글 화면 / X"
        driver.current_url = "https://x.com/current"
        driver.switch_to.new_window.side_effect = self._new_window
        driver.get.side_effect = self._get
        driver.close.side_effect = self._close
        driver.switch_to.window.side_effect = lambda handle: self.events.append(f"window:{handle}")
        driver.find_elements.side_effect = self._find_elements
        scraper.wait.until.side_effect = self._until

    @property
    def opened_ids(self) -> list:
        """새 탭에서 연 게시글 id (연 순서대로)"""
        return [event.split(":", 1)[1] for event in self.events if event.startswith("get:")]

    def _new_window(self, kind):
        assert kind == "tab" and not self.in_tab, "이전 탭을 닫지 않고 새 탭을 열었다"
        self.in_tab = True
        self.events.append("new_tab")

    def _get(self, url):
        self.opened_url = url
        if self.in_tab:
            self.events.append(f"get:{url.rsplit('/', 1)[-1]}")

    def _close(self):
        assert self.in_tab, "원래 창을 닫으려 했다"
        self.in_tab = False
        self.events.append("close")

    def _until(self, condition):
        if not self.in_tab:
            return MagicMock()  # 프로필 화면의 대기
        results = self.bodies.get(self.opened_url.rsplit("/", 1)[-1])
        assert results, f"예상하지 않은 긴 글 열기: {self.opened_url}"
        result = results.pop(0)
        if isinstance(result, Exception):
            raise result
        element = MagicMock()
        element.text = result
        return element

    def _find_elements(self, by, xpath):
        return self.articles if not self.in_tab and xpath == PROFILE_ARTICLE_XPATH else []


def all_messages(caplog, prefix: str) -> list:
    return [r.getMessage() for r in caplog.records if r.getMessage().startswith(prefix)]


def long_post_counts(scraper) -> dict:
    """긴 글 집계. N 긴 글, T 시간 초과, retry 재시도, R 재시도로 읽음, K 본문 실패, S 한도로 열지 않음"""
    return {"N": scraper.long_post_count, "T": scraper.long_post_timeout_count,
            "retry": scraper.long_post_retry_count, "R": scraper.long_post_retry_ok_count,
            "K": scraper.long_post_failed_count, "S": scraper.long_post_not_opened_count}


def make_counts(N=0, T=0, retry=0, R=0, K=0, S=0) -> dict:
    return {"N": N, "T": T, "retry": retry, "R": R, "K": K, "S": S}


def test_long_post_constants():
    """시도 횟수·한도와 새 상태값이 계약과 같고, 새 상태값은 다른 상태와 겹치지 않는다."""
    assert tsp.LONG_POST_MAX_TRIES == 2
    assert tsp.LONG_POST_RETRY_LIMIT == 10
    assert tsp.LONG_POST_FAILURE_LIMIT == 5
    assert tsp.LONG_TEXT_FAILED_TEXT == "ft timeout"
    assert tsp.POST_STATUS_LONG_TEXT_FAILED == "long_text_failed"
    assert tsp.POST_STATUS_LONG_TEXT_FAILED not in {
        tsp.POST_STATUS_OK, tsp.POST_STATUS_DUPLICATE, tsp.POST_STATUS_OUT_OF_RANGE,
        tsp.POST_STATUS_ERROR, tsp.POST_STATUS_NO_TEXT}


@pytest.mark.parametrize("text, expected", [
    ("ft timeout", True),
    ("FT Timeout", True),
    ("  ft timeout\n", True),
    ("The request hit an ft timeout yesterday", False),
    ("ft timeout.", False),
    ("ft  timeout", False),
    ("", False),
    (None, False),
    (123, False),
    (["ft timeout"], False),
])
def test_is_long_text_failed_text(text, expected):
    """앞뒤 공백과 대소문자만 무시하고 전체가 실패 표지일 때만 True 다."""
    assert tsp.is_long_text_failed_text(text) is expected


def test_long_post_first_try_keeps_browser_calls(scraper, no_sleep, caplog):
    """첫 시도에 읽히면 브라우저 호출의 순서와 횟수가 재시도를 넣기 전과 같다. 진단용 조회도 없고, 집계는 긴 글 수만 1 이다."""
    epd_scraper(scraper)
    FakeLongPostTabs(scraper, {1: ["full text 1"]})

    with caplog.at_level(logging.INFO):
        status, post_data = scraper.extract_post_data(long_article(1), set())

    assert status == tsp.POST_STATUS_OK
    assert post_data == {'url': epd_url(1), 'id': '1', 'created_at': EPD_CREATED_AT,
                         'text': "full text 1", 'image_urls': []}
    assert scraper.driver.mock_calls == [call.switch_to.new_window('tab'), call.get(epd_url(1)),
                                         call.close(), call.switch_to.window("orig-window")]
    scraper.wait.until.assert_called_once()
    assert no_sleep.call_args_list == [call(2)]
    assert [r.getMessage() for r in caplog.records] == [
        f" -> 긴 글을 발견했습니다. 전체 텍스트를 가져옵니다: {epd_url(1)}"]
    assert long_post_counts(scraper) == make_counts(N=1)


def test_long_post_retry_reads_full_text(scraper, no_sleep, caplog):
    """첫 시도가 시간 초과이면 탭을 닫고 새 탭으로 같은 글을 한 번 더 열어 전문을 읽는다. 재시도 앞에 따로 쉬지 않는다."""
    epd_scraper(scraper)
    tabs = FakeLongPostTabs(scraper, {1: [TIMED_OUT, "full text 1"]})
    processed = set()

    with caplog.at_level(logging.INFO):
        status, post_data = scraper.extract_post_data(long_article(1), processed)

    assert status == tsp.POST_STATUS_OK
    assert post_data['text'] == "full text 1"
    assert tabs.events == ["new_tab", "get:1", "close", "window:orig-window"] * 2
    assert no_sleep.call_args_list == [call(2)]
    warnings = messages(caplog, logging.WARNING)
    assert len(warnings) == 1
    assert warnings[0].startswith(f"[긴 글 시간 초과] 시도 1/2 {epd_url(1)} | {EPD_CREATED_AT} | title=")
    assert all_messages(caplog, LONG_TEXT_RETRY_OK_PREFIX) == [f"[긴 글 재시도 성공] {epd_url(1)}"]
    assert messages(caplog, logging.INFO)[-1] == f"[긴 글 재시도 성공] {epd_url(1)}"
    assert processed == set()  # 읽은 글의 url 은 지금처럼 호출하는 쪽에서 넣는다
    assert long_post_counts(scraper) == make_counts(N=1, T=1, retry=1, R=1)


def test_long_post_both_tries_timeout_is_failed(scraper, no_sleep, caplog):
    """두 번 모두 시간 초과이면 (long_text_failed, None) 이다. 실패 표지도 타임라인의 앞부분도 돌려주지 않고 탭이 남지 않는다."""
    epd_scraper(scraper)
    tabs = FakeLongPostTabs(scraper, {1: [TIMED_OUT, TIMED_OUT]})

    with caplog.at_level(logging.DEBUG):
        result = scraper.extract_post_data(long_article(1), set())

    assert result == (tsp.POST_STATUS_LONG_TEXT_FAILED, None)
    assert tabs.events == ["new_tab", "get:1", "close", "window:orig-window"] * 2
    assert tabs.in_tab is False
    no_sleep.assert_not_called()
    warnings = messages(caplog, logging.WARNING)
    assert len(warnings) == 3
    assert warnings[0].startswith(f"[긴 글 시간 초과] 시도 1/2 {epd_url(1)} | {EPD_CREATED_AT} | title=")
    assert warnings[1].startswith(f"[긴 글 시간 초과] 시도 2/2 {epd_url(1)} | {EPD_CREATED_AT} | title=")
    assert warnings[2] == f"[긴 글 본문 실패] {epd_url(1)} | {EPD_CREATED_AT}"
    for gone in ("ft timeout", "full_text_element is timeout", "plz checkup post", "preview 1"):
        assert gone not in caplog.text
    assert messages(caplog, logging.ERROR) == []
    assert long_post_counts(scraper) == make_counts(N=1, T=2, retry=1, K=1)


def test_long_post_failed_url_is_not_opened_again(scraper, no_sleep):
    """끝내 실패한 글의 url 은 처리 집합에 들어가, 다음 스크롤에서 다시 만나면 새 탭을 열지 않고 duplicate 다."""
    epd_scraper(scraper)
    tabs = FakeLongPostTabs(scraper, {1: [TIMED_OUT, TIMED_OUT]})
    processed = {"https://x.com/other/status/9"}

    assert scraper.extract_post_data(long_article(1), processed)[0] == tsp.POST_STATUS_LONG_TEXT_FAILED
    assert processed == {"https://x.com/other/status/9", epd_url(1)}

    assert scraper.extract_post_data(long_article(1), processed) == (tsp.POST_STATUS_DUPLICATE, None)
    assert tabs.opened_ids == ["1", "1"]
    assert long_post_counts(scraper) == make_counts(N=1, T=2, retry=1, K=1)


def test_long_post_failed_without_processed_set(scraper, no_sleep):
    """처리 집합을 주지 않아도(None) 끝내 실패를 예외 없이 돌려준다."""
    epd_scraper(scraper)
    FakeLongPostTabs(scraper, {1: [TIMED_OUT, TIMED_OUT]})

    assert scraper.extract_post_data(long_article(1)) == (tsp.POST_STATUS_LONG_TEXT_FAILED, None)


def test_scrape_target_users_with_failed_long_post_saves_the_rest(scraper, no_sleep, tmp_path, caplog):
    """끝내 실패한 글은 파일에 없고 나머지 글은 저장된다. 스크롤마다 다시 만나도 두 번만 열고, 계정은 성공으로 센다."""
    epd_scraper(scraper)
    (tmp_path / "data").mkdir()
    tabs = FakeLongPostTabs(scraper, {1: [TIMED_OUT, TIMED_OUT], 3: [TIMED_OUT, "full text 3"], 4: ["full text 4"]},
                            articles=[long_article(1), short_article(2), long_article(3), long_article(4)])

    with caplog.at_level(logging.INFO), patch.object(scraper, "is_logged_in") as mock_check:
        assert scraper.scrape_target_users([EPD_USER], "20250628") == 3

    saved = json.loads((tmp_path / "data" / f"{EPD_USER}_posts.json").read_text(encoding="utf-8"))["data"]
    assert [(post["id"], post["text"]) for post in saved] == [
        ("2", "short 2"), ("3", "full text 3"), ("4", "full text 4")]
    assert scraper.driver.execute_script.call_count == tsp.SCROLL_COUNT
    assert tabs.opened_ids == ["1", "1", "3", "3", "4"]
    mock_check.assert_not_called()
    assert all_messages(caplog, "수집 결과:") == [
        "수집 결과: 대상 1명, 성공 1명, 실패 0명 (실패한 사용자: 없음), 게시글 합계 3건"]
    assert all_messages(caplog, "긴 글 결과:") == [
        "긴 글 결과: 긴 글 3건, 시간 초과 3번, 재시도로 읽음 1건, 본문 실패 1건"]


def test_long_post_retry_limit_allows_single_try_afterwards(scraper, no_sleep, caplog):
    """재시도를 한도만큼 쓰면 그 뒤 긴 글은 한 번만 연다(시도 1/1). 한도 로그는 한도에 닿을 때 한 번만 남긴다."""
    epd_scraper(scraper)
    limit = tsp.LONG_POST_RETRY_LIMIT
    bodies = {n: [TIMED_OUT, f"full text {n}"] for n in range(1, limit + 1)}
    bodies.update({101: [TIMED_OUT], 102: ["full text 102"], 103: [TIMED_OUT]})
    tabs = FakeLongPostTabs(scraper, bodies)

    with caplog.at_level(logging.INFO):
        for n in range(1, limit):
            assert scraper.extract_post_data(long_article(n), set())[0] == tsp.POST_STATUS_OK
        assert all_messages(caplog, LONG_TEXT_RETRY_LIMIT_PREFIX) == []

        # 한도의 마지막 재시도: 이 글은 두 번 연다
        assert scraper.extract_post_data(long_article(limit), set())[0] == tsp.POST_STATUS_OK
        assert len(all_messages(caplog, LONG_TEXT_RETRY_LIMIT_PREFIX)) == 1

        caplog.clear()
        results = [scraper.extract_post_data(long_article(n), set()) for n in (101, 102, 103)]

    assert [status for status, _ in results] == [
        tsp.POST_STATUS_LONG_TEXT_FAILED, tsp.POST_STATUS_OK, tsp.POST_STATUS_LONG_TEXT_FAILED]
    assert results[1][1]['text'] == "full text 102"
    assert tabs.opened_ids[2 * limit:] == ["101", "102", "103"]
    timeouts = all_messages(caplog, LONG_TEXT_TIMEOUT_PREFIX)
    assert [m.split(" | ")[0] for m in timeouts] == [
        f"[긴 글 시간 초과] 시도 1/1 {epd_url(101)}", f"[긴 글 시간 초과] 시도 1/1 {epd_url(103)}"]
    assert all_messages(caplog, LONG_TEXT_RETRY_LIMIT_PREFIX) == []
    assert long_post_counts(scraper) == make_counts(N=limit + 3, T=limit + 2, retry=limit, R=limit, K=2)


def test_long_post_retry_limit_log_text(scraper, no_sleep, monkeypatch, caplog):
    """재시도 한도 로그의 문구와 등급(WARNING)"""
    epd_scraper(scraper)
    monkeypatch.setattr(tsp, "LONG_POST_RETRY_LIMIT", 1)
    FakeLongPostTabs(scraper, {1: [TIMED_OUT, "full text 1"]})

    scraper.extract_post_data(long_article(1), set())

    assert [m for m in messages(caplog, logging.WARNING) if m.startswith(LONG_TEXT_RETRY_LIMIT_PREFIX)] == [
        "[긴 글 재시도 한도] 긴 글 재시도를 1번 써서 남은 긴 글은 한 번만 시도합니다."]


def test_long_post_retry_limit_counts_retries_not_timeouts_or_successes(scraper, no_sleep, caplog):
    """
    재시도 한도는 재시도 횟수로 센다. 시간 초과 횟수나 재시도로 읽은 건수로 세지 않는다.
    끝내 실패 4건(시간 초과 8번, 재시도 4번) 뒤에도 재시도가 6번 남고, 그 6번을 쓴 다음 글부터 한 번만 연다.
    """
    epd_scraper(scraper)
    failing = range(1, tsp.LONG_POST_FAILURE_LIMIT)
    left = tsp.LONG_POST_RETRY_LIMIT - len(failing)
    retried = range(101, 101 + left)
    bodies = {n: [TIMED_OUT, TIMED_OUT] for n in failing}
    bodies.update({n: [TIMED_OUT, f"full text {n}"] for n in retried})
    tabs = FakeLongPostTabs(scraper, {**bodies, 201: [TIMED_OUT], 202: ["full text 202"]})

    statuses = [scraper.extract_post_data(long_article(n), set())[0] for n in [*failing, *retried]]
    assert statuses == [tsp.POST_STATUS_LONG_TEXT_FAILED] * len(failing) + [tsp.POST_STATUS_OK] * left
    assert messages(caplog, logging.ERROR) == []

    # 재시도 한도를 다 쓴 뒤의 시간 초과 한 번이 실패 한도의 마지막 1건이 되어, 다음 글은 읽힐 글이어도 열지 않는다
    assert scraper.extract_post_data(long_article(201), set())[0] == tsp.POST_STATUS_LONG_TEXT_FAILED
    assert scraper.extract_post_data(long_article(202), set())[0] == tsp.POST_STATUS_LONG_TEXT_FAILED

    assert tabs.opened_ids == [str(n) for n in [*failing, *retried] for _ in range(2)] + ["201"]
    limit_logs = [r.getMessage().split("] ")[0] for r in caplog.records if " 한도] " in r.getMessage()]
    assert limit_logs == ["[긴 글 재시도 한도", "[긴 글 본문 실패 한도"]
    assert long_post_counts(scraper) == make_counts(N=12, T=8 + left + 1, retry=10, R=left, K=6, S=1)


def test_long_post_timeouts_per_run_are_bounded_by_both_limits(scraper, no_sleep):
    """긴 글이 모두 시간 초과되는 실행에서 가장 불리한 순서여도 시간 초과는 '재시도 한도 + 실패 한도'(15번)를 넘지 않는다."""
    epd_scraper(scraper)
    retried = range(1, tsp.LONG_POST_RETRY_LIMIT + 1)
    failing = range(101, 101 + tsp.LONG_POST_FAILURE_LIMIT)
    bodies = {n: [TIMED_OUT, f"full text {n}"] for n in retried}
    bodies.update({n: [TIMED_OUT] for n in failing})
    FakeLongPostTabs(scraper, bodies)

    for n in [*retried, *failing, *range(201, 230)]:      # 201 부터는 열면 AssertionError 다
        scraper.extract_post_data(long_article(n), set())

    assert scraper.long_post_timeout_count == tsp.LONG_POST_RETRY_LIMIT + tsp.LONG_POST_FAILURE_LIMIT == 15
    assert scraper.long_post_not_opened_count == 29


def test_long_post_failure_limit_stops_opening_tabs(scraper, no_sleep, tmp_path, caplog):
    """끝내 실패가 한도에 닿으면 ERROR 를 한 번 남기고, 그 뒤 긴 글은 새 탭을 열지 않는다. 짧은 글은 계속 수집한다."""
    epd_scraper(scraper)
    (tmp_path / "data").mkdir()
    limit = tsp.LONG_POST_FAILURE_LIMIT
    failing = list(range(1, limit + 1))
    articles = [long_article(n) for n in failing] + [long_article(101), short_article(102), long_article(103)]
    tabs = FakeLongPostTabs(scraper, {n: [TIMED_OUT, TIMED_OUT] for n in failing}, articles=articles)

    with caplog.at_level(logging.INFO):
        assert scraper.scrape_user_post(EPD_USER) == 1

    # 스크롤마다 같은 글을 다시 만나도 더 열지 않는다
    assert scraper.driver.execute_script.call_count == tsp.SCROLL_COUNT
    assert tabs.opened_ids == [str(n) for n in failing for _ in range(2)]
    assert saved_ids(tmp_path / "data" / f"{EPD_USER}_posts.json") == ["102"]

    assert messages(caplog, logging.ERROR) == [
        f"[긴 글 본문 실패 한도] 긴 글 본문 실패가 {limit}건에 이르러 남은 긴 글은 새 탭을 열지 않습니다. "
        "X 화면 구조가 바뀌었는지 확인해 주세요."]
    # 끝내 실패 로그 5줄 -> 한도 ERROR -> 한도로 열지 않은 글 2줄 순서다
    log = [r.getMessage() for r in caplog.records if r.getMessage().startswith("[긴 글 본문 실패")]
    assert log[:limit] == [f"[긴 글 본문 실패] {epd_url(n)} | {EPD_CREATED_AT}" for n in failing]
    assert log[limit].startswith(LONG_TEXT_FAILURE_LIMIT_PREFIX)
    assert log[limit + 1:] == [f"[긴 글 본문 실패] {epd_url(n)} | {EPD_CREATED_AT} | 한도 초과로 열지 않음"
                               for n in (101, 103)]
    # 열지 않은 글에는 전체 텍스트를 가져온다는 로그를 남기지 않는다
    assert len([m for m in messages(caplog, logging.INFO) if "긴 글을 발견했습니다" in m]) == limit
    assert long_post_counts(scraper) == make_counts(N=limit + 2, T=2 * limit, retry=limit, K=limit + 2, S=2)


def test_long_post_below_failure_limit_keeps_opening(scraper, no_sleep, caplog):
    """끝내 실패가 한도보다 하나 적으면 ERROR 가 없고 다음 긴 글을 계속 연다."""
    epd_scraper(scraper)
    failing = range(1, tsp.LONG_POST_FAILURE_LIMIT)
    bodies = {n: [TIMED_OUT, TIMED_OUT] for n in failing}
    FakeLongPostTabs(scraper, {**bodies, 101: ["full text 101"]})

    for n in failing:
        assert scraper.extract_post_data(long_article(n), set())[0] == tsp.POST_STATUS_LONG_TEXT_FAILED

    assert messages(caplog, logging.ERROR) == []
    assert scraper.extract_post_data(long_article(101), set())[1]['text'] == "full text 101"


def test_long_post_limits_are_per_scraper(scraper, no_sleep):
    """집계와 한도는 객체(실행)마다 따로다."""
    scraper.long_post_failed_count = tsp.LONG_POST_FAILURE_LIMIT
    assert long_post_counts(TweetScraper()) == make_counts()


def test_reset_long_post_counts_zeroes_every_count(scraper):
    """되돌리기는 __init__ 이 만드는 긴 글 집계 속성을 빠짐없이 0 으로 만들고, 다른 속성은 만들거나 바꾸지 않는다."""
    names = [name for name in vars(TweetScraper()) if name.startswith("long_post_")]
    assert len(names) == len(make_counts())
    for value, name in enumerate(names, start=1):
        setattr(scraper, name, value)
    others = {name: value for name, value in vars(scraper).items() if name not in names}

    scraper.reset_long_post_counts()

    assert {name: getattr(scraper, name) for name in names} == {name: 0 for name in names}
    assert {name: value for name, value in vars(scraper).items() if name not in names} == others


def test_scrape_target_users_accumulates_long_post_counts(scraper, no_sleep, tmp_path, caplog):
    """일일 수집은 계정이 바뀌어도 긴 글 집계를 되돌리지 않고 실행 전체로 센다."""
    epd_scraper(scraper)
    (tmp_path / "data").mkdir()
    FakeLongPostTabs(scraper, {1: [TIMED_OUT] * 4}, articles=[long_article(1), short_article(2)])

    with caplog.at_level(logging.INFO):
        assert scraper.scrape_target_users(["user_a", "user_b"], "20250628") == 2

    assert all_messages(caplog, "긴 글 결과:") == [
        "긴 글 결과: 긴 글 2건, 시간 초과 4번, 재시도로 읽음 0건, 본문 실패 2건"]


def test_long_post_failed_for_one_account_is_read_from_another_account(scraper, no_sleep, tmp_path):
    """같은 글이 다른 계정 타임라인에 리포스트로 다시 나오면 새로 연다. 앞 계정에서 실패했어도 뒤 계정의 파일에는 전문이 들어간다."""
    epd_scraper(scraper)
    (tmp_path / "data").mkdir()
    tabs = FakeLongPostTabs(scraper, {1: [TIMED_OUT, TIMED_OUT, "full text 1"]}, articles=[long_article(1), short_article(2)])

    assert scraper.scrape_target_users(["user_a", "user_b"], "20250628") == 3

    assert saved_ids(tmp_path / "data" / "user_a_posts.json") == ["2"]
    saved = json.loads((tmp_path / "data" / "user_b_posts.json").read_text(encoding="utf-8"))["data"]
    assert [(post["id"], post["text"]) for post in saved] == [("1", "full text 1"), ("2", "short 2")]
    assert tabs.opened_ids == ["1", "1", "1"]
    assert long_post_counts(scraper) == make_counts(N=2, T=2, retry=1, K=1)


@pytest.mark.parametrize("users, aborted", [(["user_a"], False), (["user_a", "user_b"], True)])
def test_run_with_only_failed_long_posts_counts_as_zero_posts(scraper, no_sleep, tmp_path, caplog, users, aborted):
    """
    읽은 글이 실패한 긴 글뿐이면 게시글 0건으로 센다. 예전 수집 파일은 남지 않아 업로드되지 않고,
    대상이 2명 이상이면 '[수집 게시글 0건]' 으로 중단한다. (예전에는 'ft timeout' 글이 합계에 들었다)
    """
    epd_scraper(scraper)
    stale = [put_stale_file(tmp_path / "data", user) for user in users]
    FakeLongPostTabs(scraper, {1: [TIMED_OUT] * 4}, articles=[long_article(1)])

    with patch.object(scraper, "is_logged_in", return_value=True), \
            patch.object(tsp.gcs_upload_json, "upload_local_file_to_gcs") as mock_upload, caplog.at_level(logging.INFO):
        if aborted:
            with pytest.raises(Exception, match=r"^\[수집 게시글 0건\] 대상 2명에서 수집된 게시글이 0건입니다"):
                scraper.scrape_target_users(users, "20250628", posts_json_upload=True)
        else:
            assert scraper.scrape_target_users(users, "20250628", posts_json_upload=True) == 0

    mock_upload.assert_not_called()
    assert not any(path.exists() for path in stale)
    count = len(users)
    assert all_messages(caplog, "긴 글 결과:") == [
        f"긴 글 결과: 긴 글 {count}건, 시간 초과 {2 * count}번, 재시도로 읽음 0건, 본문 실패 {count}건"]


@pytest.mark.parametrize("fail_at", ["body", "detail_article"])
def test_long_post_retry_repeats_show_original_for_target(scraper, no_sleep, caplog, fail_at):
    """지정 계정: 재시도 화면도 다시 번역 상태이므로 번역 버튼 대기와 'Show original' 처리를 처음부터 다시 한다."""
    epd_scraper(scraper)
    events = []
    post = FakePost(long_when_translated=True, long_when_original=True, events=events)
    detail = FakePost(original_text="日本語の原文 全文", translated_text="full translation", events=events)
    setup_detail_tab(scraper, detail, events)
    if fail_at == "body":
        scraper.wait.until.side_effect = [TIMED_OUT, scraper.wait.until.return_value]
    else:
        # 본문은 나타났지만 그 뒤 상세 화면을 다루다 시간 초과가 난 경우
        find_element = scraper.driver.find_element.side_effect
        detail_results = [TIMED_OUT]

        def find_element_timeout_once(by, xpath):
            if xpath == tsp.DETAIL_ARTICLE_XPATH and detail_results:
                raise detail_results.pop()
            return find_element(by, xpath)
        scraper.driver.find_element.side_effect = find_element_timeout_once

    status, post_data = scraper.extract_post_data(post.article, set())

    assert status == tsp.POST_STATUS_OK
    assert post_data['text'] == "日本語の原文 全文"
    assert events[events.index("check_long") + 1:] == [
        "new_tab", "close", "window:orig-window",
        "new_tab", "detail_article", "scroll", "click", "read_text:日本語の原文 全文", "close", "window:orig-window"]
    assert long_post_counts(scraper) == make_counts(N=1, T=1, retry=1, R=1)


def test_long_post_retry_still_translated_is_error(scraper, no_sleep, caplog):
    """지정 계정: 재시도 화면에 번역 상태가 남으면 지금처럼 error 다. 처리 집합에 넣지 않아 다음 스크롤에서 다시 읽을 수 있다."""
    epd_scraper(scraper)
    events = []
    post = FakePost(long_when_translated=True, long_when_original=True, events=events)
    detail = FakePost(click_works=False, events=events)
    setup_detail_tab(scraper, detail, events)
    scraper.wait.until.side_effect = [TIMED_OUT, scraper.wait.until.return_value]
    processed = set()

    result = scraper.extract_post_data(post.article, processed)

    assert result == (tsp.POST_STATUS_ERROR, None)
    assert processed == set()
    assert events.count("new_tab") == 2 and events.count("close") == 2
    assert events[-1] == "window:orig-window"
    errors = messages(caplog, logging.ERROR)
    assert len(errors) == 1 and errors[0].startswith("[원문 보기 실패]")
    assert all_messages(caplog, LONG_TEXT_RETRY_OK_PREFIX) == []
    assert all_messages(caplog, LONG_TEXT_FAILED_PREFIX) == []


@pytest.mark.parametrize("results, tries", [
    ([RuntimeError("driver crashed")], 1),
    ([TIMED_OUT, RuntimeError("driver crashed")], 2),
])
def test_long_post_other_exception_is_not_retried(scraper, no_sleep, results, tries):
    """시간 초과가 아닌 예외는 재시도하지 않고 올린다. 탭은 닫고 원래 창으로 돌아온다."""
    epd_scraper(scraper)
    tabs = FakeLongPostTabs(scraper, {1: results})
    processed = set()

    with pytest.raises(RuntimeError, match="driver crashed"):
        scraper.extract_post_data(long_article(1), processed)

    assert tabs.events == ["new_tab", "get:1", "close", "window:orig-window"] * tries
    assert processed == set()


def test_long_post_page_open_timeout_in_tab_is_retried(scraper, no_sleep, caplog):
    """새 탭에서 주소를 여는 호출(driver.get) 자체가 시간 초과여도 본문 대기의 시간 초과와 같이 다시 연다."""
    epd_scraper(scraper)
    tabs = FakeLongPostTabs(scraper, {1: ["full text 1"]})
    real_get, errors = scraper.driver.get.side_effect, [TimeoutException("page load")]

    def get(url):
        real_get(url)
        if errors:
            raise errors.pop()
    scraper.driver.get.side_effect = get

    status, post_data = scraper.extract_post_data(long_article(1), set())

    assert (status, post_data['text']) == (tsp.POST_STATUS_OK, "full text 1")
    assert tabs.events == ["new_tab", "get:1", "close", "window:orig-window"] * 2
    assert len(all_messages(caplog, LONG_TEXT_TIMEOUT_PREFIX)) == 1
    assert long_post_counts(scraper) == make_counts(N=1, T=1, retry=1, R=1)


@pytest.mark.parametrize("results", [["full text 1"], [TIMED_OUT]])
def test_long_post_tab_close_error_propagates_without_retry(scraper, no_sleep, results):
    """새 탭을 닫다 난 예외는 삼키지 않고 전과 같이 올린다(호출하는 쪽이 계정 실패로 셈). 시간 초과 뒤였어도 다시 열지 않는다."""
    epd_scraper(scraper)
    tabs = FakeLongPostTabs(scraper, {1: results})
    scraper.driver.close.side_effect = WebDriverException("tab gone")
    processed = set()

    with pytest.raises(WebDriverException, match="tab gone"):
        scraper.extract_post_data(long_article(1), processed)

    assert tabs.opened_ids == ["1"]
    assert processed == set()


def test_long_post_waits_for_text_of_the_opened_post_only(scraper, no_sleep):
    """상세 화면에는 답글도 함께 나오므로, 두 시도 모두 연 글(tabindex='-1')의 본문만 기다린다."""
    epd_scraper(scraper)
    FakeLongPostTabs(scraper, {1: [TIMED_OUT, "full text 1"]})

    scraper.extract_post_data(long_article(1), set())

    waited = [waited_xpath(c.args[0]) for c in scraper.wait.until.call_args_list]
    assert waited == [f"{tsp.DETAIL_ARTICLE_XPATH}//div[@data-testid='tweetText']"] * 2
    assert "@tabindex='-1'" in tsp.DETAIL_ARTICLE_XPATH


def test_long_post_missing_element_in_tab_is_error_without_retry(scraper, no_sleep, caplog):
    """새 탭에서 난 요소 예외(NoSuchElement)는 재시도하지 않고 지금처럼 error 와 'plz checkup post' 로그다."""
    epd_scraper(scraper)
    tabs = FakeLongPostTabs(scraper, {1: [NoSuchElementException("gone")]})

    assert scraper.extract_post_data(long_article(1), set()) == (tsp.POST_STATUS_ERROR, None)

    assert tabs.events == ["new_tab", "get:1", "close", "window:orig-window"]
    assert messages(caplog, logging.WARNING)[-1] == f"plz checkup post: {epd_url(1)} | {EPD_CREATED_AT}"


def set_screen(scraper, title="홈 / X", url="https://x.com/home", articles=0, texts=0, primary=False, body="본문"):
    """진단이 읽는 화면. 값 대신 예외를 주면 그 항목을 읽을 때 그 예외가 난다. page_source 접근 기록용 PropertyMock 을 돌려준다."""
    driver = scraper.driver

    def prop(value):
        return PropertyMock(side_effect=value) if isinstance(value, Exception) else PropertyMock(return_value=value)

    page_source = PropertyMock(return_value="<html>account info</html>")
    type(driver).title = prop(title)
    type(driver).current_url = prop(url)
    type(driver).page_source = page_source
    counts = {PROFILE_ARTICLE_XPATH: articles, "//div[@data-testid='tweetText']": texts,
              "//div[@data-testid='primaryColumn']": primary}

    def find_elements(by, xpath):
        value = counts[xpath]
        if isinstance(value, Exception):
            raise value
        return [MagicMock()] * int(value)
    driver.find_elements.side_effect = find_elements

    def find_element(by, name):
        assert (by, name) == (By.TAG_NAME, "body")
        if isinstance(body, Exception):
            raise body
        element = MagicMock()
        element.text = body
        return element
    driver.find_element.side_effect = find_element
    return page_source


def test_describe_screen_is_one_line_without_page_source(scraper):
    """화면 상태는 한 줄이고 제목·주소·개수·primaryColumn·화면 글자 앞 80자가 든다. 화면 소스와 쿠키는 읽지 않는다."""
    body = "Something went wrong.\nTry reloading.\n\n" + "가" * 100
    page_source = set_screen(scraper, title="문제 발생 / X", url="https://x.com/a/status/1", articles=2, texts=3,
                             primary=True, body=body)

    line = scraper.describe_screen()

    expected_text = ("Something went wrong. Try reloading. " + "가" * 100)[:80]
    assert line == ("title='문제 발생 / X' url=https://x.com/a/status/1 article=2 tweetText=3 primaryColumn=Y "
                    f"text='{expected_text}'")
    assert "\n" not in line
    page_source.assert_not_called()
    scraper.driver.get_cookies.assert_not_called()


def test_describe_screen_empty_screen(scraper):
    """아무것도 그려지지 않은 화면"""
    set_screen(scraper, title="", url="about:blank", body="")

    assert scraper.describe_screen() == "title='' url=about:blank article=0 tweetText=0 primaryColumn=N text=''"


def test_describe_screen_title_is_one_line_and_cut_too(scraper):
    """제목도 화면 글자처럼 공백·줄바꿈을 한 칸으로 줄이고 80자에서 자른다. 따옴표는 그대로 두며, 유니코드 줄 구분자도 남지 않는다."""
    title = "a\t'b'\r\n\"c\"\u2028" + "제" * 5000
    set_screen(scraper, title=title, body="x\u2029y\x85z" + " " * 3000 + "끝")

    line = scraper.describe_screen()

    assert line == ("title='" + ("a 'b' \"c\" " + "제" * 80)[:80] + "' url=https://x.com/home article=0 tweetText=0 "
                    "primaryColumn=N text='x y z 끝'")
    assert len(line.splitlines()) == 1


@pytest.mark.parametrize("item, name", [
    ("title", "title"), ("url", "url"), ("articles", "article"), ("texts", "tweetText"),
    ("primary", "primaryColumn"), ("body", "text"),
])
def test_describe_screen_keeps_other_items_when_one_fails(scraper, item, name):
    """항목 하나를 읽지 못하면 그 항목만 '?' 이고 나머지는 남는다."""
    set_screen(scraper, **{item: RuntimeError("tab crashed")})

    expected = {"title": "'홈 / X'", "url": "https://x.com/home", "article": "0", "tweetText": "0",
                "primaryColumn": "N", "text": "'본문'", name: "?"}
    assert scraper.describe_screen() == " ".join(f"{key}={value}" for key, value in expected.items())


@pytest.mark.parametrize("second, expected_status", [
    ("full text 1", "ok"),
    (TIMED_OUT, "long_text_failed"),
])
@pytest.mark.parametrize("error", [RuntimeError("tab crashed"), TimeoutException("diag timeout"),
                                   NoSuchElementException("no body")])
def test_long_post_flow_is_same_when_diagnosis_fails(scraper, no_sleep, caplog, error, second, expected_status):
    """진단 정보를 하나도 읽지 못해도 예외가 나가지 않고 재시도·실패 판정이 그대로다."""
    epd_scraper(scraper)
    tabs = FakeLongPostTabs(scraper, {1: [TIMED_OUT, second]})
    set_screen(scraper, title=error, url=error, articles=error, texts=error, primary=error, body=error)

    status, _ = scraper.extract_post_data(long_article(1), set())

    assert status == expected_status
    assert tabs.events == ["new_tab", "get:1", "close", "window:orig-window"] * 2
    assert all_messages(caplog, LONG_TEXT_TIMEOUT_PREFIX)[0] == (
        f"[긴 글 시간 초과] 시도 1/2 {epd_url(1)} | {EPD_CREATED_AT} | "
        "title=? url=? article=? tweetText=? primaryColumn=? text=?")


def test_long_post_diagnosis_reads_the_timed_out_tab(scraper, no_sleep, caplog):
    """화면 상태는 탭을 닫기 전에, 시간 초과가 난 그 탭에서 읽는다. 화면 소스는 읽지 않는다."""
    epd_scraper(scraper)
    tabs = FakeLongPostTabs(scraper, {1: [TIMED_OUT, "full text 1"]})
    page_source = set_screen(scraper)
    in_tab_when_read = []
    title = PropertyMock(side_effect=lambda: in_tab_when_read.append(tabs.in_tab) or "오류 / X")
    type(scraper.driver).title = title

    scraper.extract_post_data(long_article(1), set())

    assert in_tab_when_read == [True]
    assert all_messages(caplog, LONG_TEXT_TIMEOUT_PREFIX) == [
        f"[긴 글 시간 초과] 시도 1/2 {epd_url(1)} | {EPD_CREATED_AT} | "
        "title='오류 / X' url=https://x.com/home article=0 tweetText=0 primaryColumn=N text='본문'"]
    page_source.assert_not_called()


@pytest.mark.parametrize("counts, level, expected", [
    ((0, 0, 0, 0, 0), logging.INFO, "긴 글 결과: 긴 글 0건, 시간 초과 0번, 재시도로 읽음 0건, 본문 실패 0건"),
    ((12, 2, 2, 0, 0), logging.INFO, "긴 글 결과: 긴 글 12건, 시간 초과 2번, 재시도로 읽음 2건, 본문 실패 0건"),
    ((12, 3, 1, 1, 0), logging.WARNING, "긴 글 결과: 긴 글 12건, 시간 초과 3번, 재시도로 읽음 1건, 본문 실패 1건"),
    ((12, 10, 0, 9, 4), logging.WARNING,
     "긴 글 결과: 긴 글 12건, 시간 초과 10번, 재시도로 읽음 0건, 본문 실패 9건(한도로 열지 않음 4건 포함)"),
])
@pytest.mark.parametrize("failed_users, summary_level, summary", [
    ([], logging.INFO, "수집 결과: 대상 2명, 성공 2명, 실패 0명 (실패한 사용자: 없음), 게시글 합계 7건"),
    (["u2"], logging.WARNING, "수집 결과: 대상 2명, 성공 1명, 실패 1명 (실패한 사용자: u2), 게시글 합계 7건"),
])
def test_log_scrape_summary_adds_long_post_line(
        scraper, caplog, counts, level, expected, failed_users, summary_level, summary):
    """'긴 글 결과:' 줄이 맨 끝에 하나 더 붙고 본문 실패가 있으면 WARNING 이다. '수집 결과:' 줄의 문구·등급은 긴 글과 무관하다."""
    (scraper.long_post_count, scraper.long_post_timeout_count, scraper.long_post_retry_ok_count,
     scraper.long_post_failed_count, scraper.long_post_not_opened_count) = counts
    succeeded = [user for user in ("u1", "u2") if user not in failed_users]

    with caplog.at_level(logging.INFO):
        scraper._log_scrape_summary(["u1", "u2"], succeeded, failed_users, 7)

    assert [(r.levelno, r.getMessage()) for r in caplog.records] == [(summary_level, summary), (level, expected)]


# --- 프로필 화면 시간 초과: 한 번 다시 열기, 실행 단위 재시도 한도 ---
# (가짜 드라이버만 사용하며, 실제 브라우저·x.com 에 접근하지 않는다)

PROFILE_TIMEOUT_PREFIX = "[프로필 시간 초과]"
PROFILE_RETRY_OK_PREFIX = "[프로필 재시도 성공]"
PROFILE_RETRY_LIMIT_PREFIX = "[프로필 재시도 한도]"
PRIMARY_COLUMN_XPATH = "//div[@data-testid='primaryColumn']"
USER_NAME_XPATH = "//div[@data-testid='UserName']//span[1]//span[1]"
TIMELINE_XPATH = "//div[@data-testid='cellInnerDiv']"


def waited_xpath(condition) -> str:
    """wait.until 에 넘긴 presence_of_element_located 조건이 찾는 XPath"""
    probe = MagicMock()
    condition(probe)
    return probe.find_element.call_args.args[1]


class FakeProfiles:
    """
    프로필 화면의 대역.
    - results: 계정 -> 프로필을 열 때마다 primaryColumn 대기에서 차례로 쓸 결과 (None 이면 나타남, 예외이면 그 예외).
      없는 계정은 늘 나타난다. 목록보다 여러 번 열면 AssertionError 다.
    - articles: 계정 -> 게시글 목록 (스크롤마다 같은 목록)
    - screen_error: 프로필이 나타나기 전에 화면(제목·주소·요소)을 읽으면 나는 예외 (진단 실패용)
    - other_waits: XPath -> primaryColumn 이 아닌 대기에서 나는 예외
    - opened: 연 계정, waits: 기다린 XPath (모두 순서대로)
    """

    def __init__(self, scraper, results=None, articles=None, screen_error=None, other_waits=None):
        self.results = {user: list(items) for user, items in (results or {}).items()}
        self.articles = articles or {}
        self.screen_error = screen_error
        self.other_waits = other_waits or {}
        self.opened = []
        self.waits = []
        self.loaded = False
        driver = scraper.driver
        driver.get.side_effect = self._get
        driver.find_elements.side_effect = self._find_elements
        driver.find_element.side_effect = lambda by, name: self._read_screen(MagicMock(text="화면 글자"))
        type(driver).title = PropertyMock(side_effect=lambda: self._read_screen("프로필 / X"))
        type(driver).current_url = PropertyMock(side_effect=lambda: self._read_screen(f"https://x.com/{self.opened[-1]}"))
        scraper.wait.until.side_effect = self._until

    def _read_screen(self, value):
        if self.screen_error is not None and not self.loaded:
            raise self.screen_error
        return value

    def _get(self, url):
        assert url.startswith("https://x.com/")
        self.opened.append(url[len("https://x.com/"):])
        self.loaded = False

    def _until(self, condition):
        xpath = waited_xpath(condition)
        self.waits.append(xpath)
        if xpath != PRIMARY_COLUMN_XPATH:
            if xpath in self.other_waits:
                raise self.other_waits[xpath]
            return MagicMock(text="이름")
        user = self.opened[-1]
        if user in self.results:
            assert self.results[user], f"예상하지 않은 프로필 열기: {user}"
            result = self.results[user].pop(0)
            if result is not None:
                raise result
        self.loaded = True
        return MagicMock()

    def _find_elements(self, by, xpath):
        self._read_screen(None)
        return self.articles.get(self.opened[-1], []) if self.loaded and xpath == PROFILE_ARTICLE_XPATH else []


def profile_counts(scraper) -> tuple:
    """프로필 집계 (시간 초과 횟수, 재시도 횟수, 재시도로 열린 계정 수)"""
    return scraper.profile_timeout_count, scraper.profile_retry_count, scraper.profile_retry_ok_count


def profile_screen(user) -> str:
    return f"title='프로필 / X' url=https://x.com/{user} article=0 tweetText=0 primaryColumn=N text='화면 글자'"


def test_profile_constants():
    assert tsp.PROFILE_MAX_TRIES == 2
    assert tsp.PROFILE_RETRY_LIMIT == 5


def test_profile_first_try_keeps_browser_calls_and_logs(scraper, no_sleep, tmp_path, caplog):
    """첫 시도에 열리면 브라우저 호출의 순서·횟수와 로그가 재시도를 넣기 전과 같고 집계는 0 이다."""
    epd_scraper(scraper)
    (tmp_path / "data").mkdir()
    profiles = FakeProfiles(scraper, articles={"user_a": [short_article(1)]})

    with caplog.at_level(logging.INFO):
        assert scraper.scrape_user_post("user_a") == 1

    scroll = [call.find_elements(By.XPATH, PROFILE_ARTICLE_XPATH),
              call.execute_script("window.scrollTo(0, document.body.scrollHeight);")]
    assert scraper.driver.mock_calls == [
        call.get("https://x.com/user_a"),
        call.find_elements(By.XPATH, "//div[@data-testid='UserDescription']")] + scroll * tsp.SCROLL_COUNT
    assert profiles.waits == [PRIMARY_COLUMN_XPATH, USER_NAME_XPATH, TIMELINE_XPATH]
    assert len(no_sleep.call_args_list) == 1 + tsp.SCROLL_COUNT and no_sleep.call_args_list[0] == call(5)
    logs = [r.getMessage() for r in caplog.records]
    assert logs[:6] == ["-" * 40, "[user_a] 님의 프로필 페이지를 엽니다...", "[user_a] 님의 프로필 페이지 로딩 완료!",
                        "이름: 이름", "소개글이 없습니다.", "타임라인 콘텐츠가 로드될 때까지 대기합니다..."]
    assert not any(m.startswith("[프로필") for m in logs)
    assert messages(caplog, logging.WARNING) == []
    assert profile_counts(scraper) == (0, 0, 0)


def test_profile_retry_opens_and_collects(scraper, no_sleep, tmp_path, caplog):
    """첫 시도가 시간 초과이면 같은 주소를 쉬지 않고 한 번 더 열어 정상으로 수집한다. 계정은 성공으로 센다."""
    epd_scraper(scraper)
    (tmp_path / "data").mkdir()
    profiles = FakeProfiles(scraper, {"user_a": [TIMED_OUT, None]}, {"user_a": [short_article(1), short_article(2)]})

    with caplog.at_level(logging.INFO):
        assert scraper.scrape_target_users(["user_a"], "20250628") == 2

    assert profiles.opened == ["user_a", "user_a"]
    assert profiles.waits == [PRIMARY_COLUMN_XPATH, PRIMARY_COLUMN_XPATH, USER_NAME_XPATH, TIMELINE_XPATH]
    scraper.driver.switch_to.new_window.assert_not_called()          # 같은 창에서 다시 연다
    assert len(no_sleep.call_args_list) == 1 + tsp.SCROLL_COUNT      # 재시도 앞에 따로 쉬지 않는다
    assert saved_ids(tmp_path / "data" / "user_a_posts.json") == ["1", "2"]
    logs = [r.getMessage() for r in caplog.records]
    assert logs[:5] == ["-" * 40, "[user_a] 님의 프로필 페이지를 엽니다...",
                        f"[프로필 시간 초과] 시도 1/2 user_a | {profile_screen('user_a')}",
                        "[프로필 재시도 성공] user_a", "[user_a] 님의 프로필 페이지 로딩 완료!"]
    assert sum("프로필 페이지를 엽니다" in m for m in logs) == 1
    assert [r.levelno for r in caplog.records[2:4]] == [logging.WARNING, logging.INFO]
    assert messages(caplog, logging.ERROR) == []
    assert logs[-2:] == ["수집 결과: 대상 1명, 성공 1명, 실패 0명 (실패한 사용자: 없음), 게시글 합계 2건",
                         "긴 글 결과: 긴 글 0건, 시간 초과 0번, 재시도로 읽음 0건, 본문 실패 0건"]
    assert profile_counts(scraper) == (1, 1, 1)


def test_profile_both_tries_timeout_raises(scraper, no_sleep, tmp_path, caplog):
    """두 번 모두 시간 초과이면 마지막 TimeoutException 을 그대로 올린다. 예전 수집 파일은 남지 않는다."""
    stale = put_stale_file(tmp_path / "data", "user_a")
    last = TimeoutException("second")
    profiles = FakeProfiles(scraper, {"user_a": [TIMED_OUT, last]})

    with caplog.at_level(logging.INFO), pytest.raises(TimeoutException) as exc_info:
        scraper.scrape_user_post("user_a")

    assert exc_info.value is last
    assert profiles.opened == ["user_a", "user_a"] and profiles.waits == [PRIMARY_COLUMN_XPATH] * 2
    assert messages(caplog, logging.WARNING) == [
        f"[프로필 시간 초과] 시도 1/2 user_a | {profile_screen('user_a')}",
        f"[프로필 시간 초과] 시도 2/2 user_a | {profile_screen('user_a')}"]
    assert all_messages(caplog, PROFILE_RETRY_OK_PREFIX) == []
    assert not stale.exists()
    assert profile_counts(scraper) == (2, 1, 0)


def test_profile_failure_counts_one_consecutive_failure_and_retry_success_resets(scraper, no_sleep, tmp_path, caplog):
    """두 번 모두 시간 초과인 계정만 실패로 센다. 재시도로 열린 계정은 성공이라 연속 실패 수가 0 으로 돌아간다."""
    epd_scraper(scraper)
    (tmp_path / "data").mkdir()
    failed = [TIMED_OUT, TIMED_OUT]
    profiles = FakeProfiles(scraper, {"a": failed, "b": failed, "c": [TIMED_OUT, None], "d": failed},
                            {"c": [short_article(1)], "e": [short_article(2)]})

    with patch.object(scraper, "is_logged_in") as mock_check:
        assert scraper.scrape_target_users(["a", "b", "c", "d", "e"], "20250628") == 2

    assert profiles.opened == ["a", "a", "b", "b", "c", "c", "d", "d", "e"]
    mock_check.assert_not_called()
    errors = messages(caplog, logging.ERROR)
    assert [m.split(":")[0] for m in errors] == [
        f"[{user}] 님의 게시글 수집 중 오류가 발생해 건너뜁니다. (연속 실패 {n}/{tsp.MAX_CONSECUTIVE_SCRAPE_FAILURES})"
        for user, n in (("a", 1), ("b", 2), ("d", 1))]


def test_profile_three_accounts_failing_abort_as_before(scraper, no_sleep, caplog):
    """세 계정이 이어서 두 번 모두 시간 초과이면 지금처럼 중단한다. 프로필은 계정마다 두 번 연다."""
    failed = [TIMED_OUT, TIMED_OUT]
    profiles = FakeProfiles(scraper, {"a": failed, "b": failed, "c": failed})

    with patch.object(scraper, "is_logged_in", return_value=True) as mock_check:
        with pytest.raises(Exception, match=r"\[수집 연속 실패\] 연속 3명"):
            scraper.scrape_target_users(["a", "b", "c", "d"], "20250628")

    assert profiles.opened == ["a", "a", "b", "b", "c", "c"]
    mock_check.assert_called_once()


def test_profile_retry_limit_allows_single_try_afterwards(scraper, no_sleep, caplog):
    """재시도를 한도만큼 쓰면 그 뒤 계정은 한 번만 연다(시도 1/1). 한도 로그는 한도에 닿을 때 한 번만 남긴다."""
    limit = tsp.PROFILE_RETRY_LIMIT
    results = {f"r{n}": [TIMED_OUT, None] for n in range(1, limit + 1)}
    results.update({"x": [TIMED_OUT], "y": [None], "z": [TIMED_OUT]})
    profiles = FakeProfiles(scraper, results)

    for n in range(1, limit):
        scraper.scrape_user_post(f"r{n}")
    assert all_messages(caplog, PROFILE_RETRY_LIMIT_PREFIX) == []

    # 한도의 마지막 재시도: 이 계정은 두 번 연다
    scraper.scrape_user_post(f"r{limit}")
    assert [m for m in messages(caplog, logging.WARNING) if m.startswith(PROFILE_RETRY_LIMIT_PREFIX)] == [
        f"[프로필 재시도 한도] 프로필 재시도를 {limit}번 써서 남은 계정은 한 번만 엽니다."]

    caplog.clear()
    with pytest.raises(TimeoutException):
        scraper.scrape_user_post("x")
    scraper.scrape_user_post("y")
    with pytest.raises(TimeoutException):
        scraper.scrape_user_post("z")

    assert profiles.opened[2 * limit:] == ["x", "y", "z"]
    assert [m.split(" | ")[0] for m in all_messages(caplog, PROFILE_TIMEOUT_PREFIX)] == [
        "[프로필 시간 초과] 시도 1/1 x", "[프로필 시간 초과] 시도 1/1 z"]
    assert all_messages(caplog, PROFILE_RETRY_LIMIT_PREFIX) == []
    assert profile_counts(scraper) == (limit + 2, limit, limit)


def test_profile_retry_limit_and_consecutive_failure_abort_together(scraper, no_sleep, tmp_path, caplog):
    """재시도 한도에 닿은 뒤 한 번씩만 연 계정의 실패도 연속 실패로 센다. 한도에 닿은 계정부터 3명이 이어서 실패하면 중단한다."""
    epd_scraper(scraper)
    (tmp_path / "data").mkdir()
    opened_by_retry = [f"r{n}" for n in range(1, tsp.PROFILE_RETRY_LIMIT)]
    results = {user: [TIMED_OUT, None] for user in opened_by_retry}
    results.update({"x": [TIMED_OUT, TIMED_OUT], "y": [TIMED_OUT], "z": [TIMED_OUT]})
    profiles = FakeProfiles(scraper, results, {"r1": [short_article(1)]})

    with patch.object(scraper, "is_logged_in", return_value=True) as mock_check, caplog.at_level(logging.INFO):
        with pytest.raises(Exception, match=r"\[수집 연속 실패\] 연속 3명"):
            scraper.scrape_target_users([*opened_by_retry, "x", "y", "z", "never"], "20250628")

    assert profiles.opened == [user for user in [*opened_by_retry, "x"] for _ in range(2)] + ["y", "z"]
    assert len(all_messages(caplog, PROFILE_RETRY_LIMIT_PREFIX)) == 1
    mock_check.assert_called_once()
    assert all_messages(caplog, "수집 결과:") == [
        "수집 결과: 대상 8명, 성공 4명, 실패 3명 (실패한 사용자: x, y, z), 게시글 합계 1건, 중단으로 미수집 1명"]
    assert profile_counts(scraper) == (8, 5, 4)


def test_profile_and_long_post_retry_limits_are_separate(scraper, no_sleep):
    """프로필 재시도 한도와 긴 글 재시도 한도는 서로의 횟수를 쓰지 않는다."""
    epd_scraper(scraper)
    scraper.long_post_retry_count = tsp.LONG_POST_RETRY_LIMIT
    profiles = FakeProfiles(scraper, {"user_a": [TIMED_OUT, None]})
    scraper.scrape_user_post("user_a")
    assert profiles.opened == ["user_a", "user_a"]

    scraper.driver = MagicMock()
    scraper.long_post_retry_count, scraper.profile_retry_count = 0, tsp.PROFILE_RETRY_LIMIT
    tabs = FakeLongPostTabs(scraper, {1: [TIMED_OUT, "full text 1"]})
    assert scraper.extract_post_data(long_article(1), set())[0] == tsp.POST_STATUS_OK
    assert tabs.opened_ids == ["1", "1"]


@pytest.mark.parametrize("results, times", [
    ([RuntimeError("driver crashed")], 1),
    ([NoSuchElementException("driver crashed")], 1),
    ([TIMED_OUT, RuntimeError("driver crashed")], 2),
])
def test_profile_other_exception_is_not_retried(scraper, no_sleep, caplog, results, times):
    """시간 초과가 아닌 예외는 재시도하지 않고 그대로 올린다."""
    profiles = FakeProfiles(scraper, {"user_a": results})

    with pytest.raises(type(results[-1]), match="driver crashed"):
        scraper.scrape_user_post("user_a")

    assert profiles.opened == ["user_a"] * times
    assert len(all_messages(caplog, PROFILE_TIMEOUT_PREFIX)) == times - 1


def test_profile_timeout_of_page_open_is_not_retried(scraper, no_sleep, caplog):
    """주소를 여는 호출(driver.get) 자체의 시간 초과는 대상이 아니다. 지금처럼 바로 올린다."""
    scraper.driver.get.side_effect = TimeoutException("page load")

    with pytest.raises(TimeoutException, match="page load"):
        scraper.scrape_user_post("user_a")

    scraper.driver.get.assert_called_once_with("https://x.com/user_a")
    assert all_messages(caplog, "[프로필") == []
    assert profile_counts(scraper) == (0, 0, 0)


def test_profile_timeline_timeout_is_not_retried(scraper, no_sleep, caplog):
    """프로필이 열린 뒤의 대기는 전과 같다: 이름은 경고만 남기고, 타임라인은 재시도 없이 예외를 올린다."""
    profiles = FakeProfiles(scraper, other_waits={USER_NAME_XPATH: TimeoutException("name"),
                                                  TIMELINE_XPATH: TimeoutException("timeline")})

    with pytest.raises(TimeoutException, match="timeline"):
        scraper.scrape_user_post("user_a")

    assert profiles.opened == ["user_a"]
    assert messages(caplog, logging.WARNING) == ["이름을 찾을 수 없습니다."]


@pytest.mark.parametrize("screen_error", [RuntimeError("tab crashed"), TimeoutException("diag timeout")])
def test_profile_flow_is_same_when_diagnosis_fails(scraper, no_sleep, tmp_path, caplog, screen_error):
    """화면 상태를 하나도 읽지 못해도 재시도·실패 판정이 그대로다. 올라가는 예외도 대기의 시간 초과다."""
    epd_scraper(scraper)
    (tmp_path / "data").mkdir()
    last = TimeoutException("second")
    profiles = FakeProfiles(scraper, {"user_a": [TIMED_OUT, None], "user_b": [TIMED_OUT, last]},
                            {"user_a": [short_article(1)]}, screen_error=screen_error)

    assert scraper.scrape_user_post("user_a") == 1
    with pytest.raises(TimeoutException) as exc_info:
        scraper.scrape_user_post("user_b")

    assert exc_info.value is last
    assert profiles.opened == ["user_a", "user_a", "user_b", "user_b"]
    unread = "title=? url=? article=? tweetText=? primaryColumn=? text=?"
    assert all_messages(caplog, PROFILE_TIMEOUT_PREFIX) == [
        f"[프로필 시간 초과] 시도 {attempt}/2 {user} | {unread}"
        for user, attempt in (("user_a", 1), ("user_b", 1), ("user_b", 2))]


@pytest.mark.parametrize("second, exit_code", [(None, None), (TIMED_OUT, 1)])
def test_main_single_user_mode_retries_profile(main_env, no_sleep, tmp_path, monkeypatch, second, exit_code):
    """단일 계정 실행도 같다: 재시도에 열리면 정상 종료하고, 두 번 모두 시간 초과이면 종료 코드 1 이다."""
    set_webdriver = tsp.TweetScraper.set_webdriver
    made = []

    def set_webdriver_with_profiles(self):
        set_webdriver(self)
        made.append(FakeProfiles(self, {"user_a": [TIMED_OUT, second]}, {"user_a": [recent_article("user_a", 7)]}))
    monkeypatch.setattr(tsp.TweetScraper, "set_webdriver", set_webdriver_with_profiles)

    with patch.object(tsp.TweetScraper, "login_with_cookies", return_value=True):
        if exit_code is None:
            tsp.main(TODAY_YMD, tweet_username="user_a", data_dir=str(tmp_path))
        else:
            with pytest.raises(SystemExit) as exc_info:
                tsp.main(TODAY_YMD, tweet_username="user_a", data_dir=str(tmp_path))
            assert exc_info.value.code == exit_code

    assert made[0].opened == ["user_a", "user_a"]
    saved = tmp_path / "user_a_posts.json"
    assert saved_ids(saved) == ["7"] if exit_code is None else not saved.exists()
    main_env.quit.assert_called_once()


def test_reset_long_post_counts_keeps_profile_counts(scraper):
    """긴 글 집계 되돌리기는 프로필 집계를 건드리지 않는다."""
    scraper.profile_timeout_count, scraper.profile_retry_count, scraper.profile_retry_ok_count = 3, 2, 1

    scraper.reset_long_post_counts()

    assert profile_counts(scraper) == (3, 2, 1)


def test_extract_post_data_short_post_does_not_open_tab(scraper):
    """Show more 가 없는 글은 새 탭을 열거나 닫지 않는다."""
    epd_scraper(scraper)
    article, _ = make_epd_article(long_post=False)

    scraper.extract_post_data(article, set())

    scraper.driver.switch_to.new_window.assert_not_called()
    scraper.driver.close.assert_not_called()
    scraper.driver.switch_to.window.assert_not_called()


@pytest.mark.parametrize("stage", ["link", "time", "text"])
def test_extract_post_data_non_selenium_exception_propagates(scraper, stage):
    """Selenium 요소 예외가 아닌 예외는 error 로 삼키지 않고 밖으로 나간다."""
    epd_scraper(scraper)
    article, link = make_epd_article()
    original = article.find_element.side_effect

    if stage == "link":
        article.find_element.side_effect = RuntimeError("boom")
    elif stage == "time":
        link.find_element.side_effect = RuntimeError("boom")
    else:
        def boom(*args, **kwargs):
            if "tweetText" in args[1]:
                raise RuntimeError("boom")
            return original(*args, **kwargs)
        article.find_element.side_effect = boom

    with pytest.raises(RuntimeError, match="boom"):
        scraper.extract_post_data(article, set())


def test_extract_post_data_unparsable_timestamp_is_out_of_range(scraper):
    """시각 문자열을 파싱할 수 없으면(datetime.min) 구간 밖으로 판정한다. (scrape_user_post 의 기존 동작과 동일)"""
    epd_scraper(scraper)
    article, _ = make_epd_article(created_at="not-a-valid-date")

    assert scraper.extract_post_data(article, set()) == (tsp.POST_STATUS_OUT_OF_RANGE, None)


def run_scrape_with_fake_statuses(scraper, first_results):
    """scrape_user_post 를 돌린다. extract_post_data 는 article 마다 첫 호출에 first_results 의 값을 주고,
    이후 스크롤에서는 duplicate 를 준다. (첫 호출 때의 처리 집합 내용, saved 목록, execute_script 호출 수) 를 돌려준다."""
    epd_scraper(scraper)
    articles = [MagicMock() for _ in first_results]
    seen_calls = {}
    sets_at_first_call = []

    def fake_extract(article, processed_post_urls=None):
        if article in seen_calls:
            return tsp.POST_STATUS_DUPLICATE, None
        seen_calls[article] = True
        sets_at_first_call.append(set(processed_post_urls))
        return first_results[articles.index(article)]

    scraper.driver.find_elements.return_value = articles
    with patch('src.services.tweet_scrapper_post.time.sleep'), \
         patch('src.services.tweet_scrapper_post.open', new_callable=mock_open), \
         patch('src.services.tweet_scrapper_post.json.dump') as mock_dump, \
         patch.object(scraper, 'extract_post_data', side_effect=fake_extract):
        count = scraper.scrape_user_post("testuser")
    saved = mock_dump.call_args.args[0]["data"] if mock_dump.called else []
    return count, sets_at_first_call, saved, scraper.driver.execute_script.call_count


def fake_post(n):
    return tsp.POST_STATUS_OK, {'url': f'u{n}', 'id': str(n), 'created_at': 'c', 'text': 't', 'image_urls': []}


def test_scrape_user_post_adds_url_to_processed_set_only_when_ok(scraper):
    """ok 인 게시글만 목록에 담기고 그 url 이 처리 집합에 추가된다. duplicate/error/out_of_range 는 추가되지 않는다."""
    results = [fake_post(1), (tsp.POST_STATUS_DUPLICATE, None), (tsp.POST_STATUS_ERROR, None),
               (tsp.POST_STATUS_OUT_OF_RANGE, None), fake_post(2)]

    count, sets_at_first_call, saved, _ = run_scrape_with_fake_statuses(scraper, results)

    assert count == 2
    assert [p['id'] for p in saved] == ['1', '2']
    # u1 은 ok 직후부터, u2 는 ok 직후부터 집합에 들어간다 (그 앞 호출 시점에는 없다).
    assert sets_at_first_call == [set(), {'u1'}, {'u1'}, {'u1'}, {'u1'}]


@pytest.mark.parametrize("status, scrolls_expected", [
    (tsp.POST_STATUS_OUT_OF_RANGE, 1),  # 한 스크롤에서 4건이 구간 밖이면 스크롤을 멈춘다
    (tsp.POST_STATUS_DUPLICATE, tsp.SCROLL_COUNT),  # duplicate 는 skip_article_cnt 를 올리지 않는다
    (tsp.POST_STATUS_ERROR, tsp.SCROLL_COUNT),      # error 도 올리지 않는다
])
def test_scrape_user_post_skip_count_only_for_out_of_range(scraper, status, scrolls_expected):
    """skip_article_cnt 는 out_of_range 일 때만 오른다. 4 건 이상이면 조기 종료, 아니면 SCROLL_COUNT 번 스크롤한다."""
    _, _, _, scrolls = run_scrape_with_fake_statuses(scraper, [(status, None)] * 4)
    assert scrolls == scrolls_expected


def test_scrape_user_post_three_out_of_range_does_not_stop_scroll(scraper):
    """구간 밖 게시글이 3건이면(4건 미만) 스크롤을 멈추지 않는다."""
    _, _, _, scrolls = run_scrape_with_fake_statuses(scraper, [(tsp.POST_STATUS_OUT_OF_RANGE, None)] * 3)
    assert scrolls == tsp.SCROLL_COUNT


# ---------------------------------------------------------------------------
# 원문 읽기 지정 계정(SHOW_ORIGINAL_USERNAMES): 자동 번역 게시글의 "Show original" 버튼 누르기
# (가짜 화면 요소만 사용하며, 실제 브라우저·x.com 에 접근하지 않는다)
# ---------------------------------------------------------------------------

JP_USER = "mems6934"
JP_URL = f"https://x.com/{JP_USER}/status/123"
JP_TRANSLATED = "Translated English text"
JP_ORIGINAL = "日本語の原文です"


class FakePost:
    """
    자동 번역 상태를 흉내 낸 가짜 게시글(article).
    - translated=True 이면 처음에는 번역 상태: 게시글 자체의 "Show original" 버튼이 있고 본문은 번역문이다.
      버튼을 누르면(click 또는 스크립트 클릭) 원문 표시로 바뀌어 본문은 원문, "Show translation" 버튼만 남는다.
    - translated=False 이면 번역되지 않은 글: "Show original" 버튼 없이 "Show translation" 버튼만 있고 본문은 원문이다.
    - click_works=False 이면 눌러도 번역 상태가 그대로다.
    - buttons=False 이면 어느 상태에서도 게시글 자체의 번역 버튼("Show original"/"Show translation")이 없다.
      (화면 언어나 버튼 문구가 바뀌어 버튼을 못 찾는 경우, 또는 버튼 없이 원문이 보이는 글)
    - 본문 요소의 lang 속성은 번역문이면 "en", 원문이면 "ja" 다. lang_error 를 주면 lang 을 읽을 때 그 예외를 낸다.
    - long_when_translated / long_when_original: 각 상태에서 'Show more' 가 보이는지
    - 처리 순서를 events 에 남긴다. 모르는 XPath 로 find_elements 를 부르면 AssertionError 를 낸다.
    """

    def __init__(self, username=JP_USER, status_id=123, created_at=EPD_CREATED_AT,
                 translated_text=JP_TRANSLATED, original_text=JP_ORIGINAL, translated=True,
                 long_when_translated=False, long_when_original=False, img_srcs=None,
                 click_works=True, click_error=None, events=None, buttons=True, lang_error=None):
        self.url = f"https://x.com/{username}/status/{status_id}"
        self.translated = translated
        self.original_shown = not translated
        self.translated_text = translated_text
        self.original_text = original_text
        self.long_when_translated = long_when_translated
        self.long_when_original = long_when_original
        self.click_works = click_works
        self.click_error = click_error
        self.buttons = buttons
        self.lang_error = lang_error
        self.events = events if events is not None else []
        self.imgs = [make_img(s) for s in (img_srcs or [])]

        time_el = MagicMock()
        time_el.get_attribute.return_value = created_at
        self.link = MagicMock()
        self.link.get_attribute.return_value = self.url
        self.link.find_element.return_value = time_el

        self.button = MagicMock(name="show_original_button")
        self.button.fake_post = self
        self.button.click.side_effect = self._click

        self.article = MagicMock(name="article")
        self.article.find_element.side_effect = self._find_element
        self.article.find_elements.side_effect = self._find_elements

    def press(self):
        self.events.append("click")
        if self.click_works:
            self.original_shown = True

    def _click(self):
        if self.click_error is not None:
            self.events.append("click_blocked")
            raise self.click_error
        self.press()

    def _find_element(self, by, xpath):
        if ".//a[time]" in xpath:
            return self.link
        if "tweetText" in xpath:
            text = self.original_text if self.original_shown else self.translated_text
            lang = "ja" if self.original_shown else "en"
            self.events.append(f"read_text:{text}")
            el = MagicMock()
            el.text = text
            if self.lang_error is not None:
                el.get_attribute.side_effect = self.lang_error
            else:
                el.get_attribute.side_effect = lambda name: lang if name == 'lang' else None
            return el
        if "Show more" in xpath:
            self.events.append("check_long")
            if self.long_when_original if self.original_shown else self.long_when_translated:
                return MagicMock()
        raise NoSuchElementException("no element")

    def _find_elements(self, by, xpath):
        if xpath == tsp.SHOW_ORIGINAL_BUTTON_XPATH:
            return [self.button] if self.buttons and not self.original_shown else []
        if xpath == tsp.SHOW_TRANSLATION_BUTTON_XPATH:
            return [MagicMock(name="show_translation_button")] if self.buttons and self.original_shown else []
        if xpath == tsp.TWEET_PHOTO_IMG_XPATH:
            self.events.append("images")
            return self.imgs
        raise AssertionError(f"예상하지 않은 XPath 조회: {xpath}")


def install_fake_js(scraper, events):
    """driver.execute_script 대역: 스크롤은 기록만 하고, 스크립트 클릭은 버튼의 게시글을 원문 표시로 바꾼다."""
    def execute_script(script, *args):
        if "scrollIntoView" in script:
            events.append("scroll")
        elif "click()" in script:
            events.append("js_click")
            args[0].fake_post.press()
    scraper.driver.execute_script.side_effect = execute_script


@pytest.fixture
def no_sleep():
    with patch('src.services.tweet_scrapper_post.time.sleep') as mock_sleep:
        yield mock_sleep


def assert_no_translation_lookup(post):
    """원문 보기 버튼 조회·클릭이 한 번도 없었는지 확인한다."""
    looked_up = [c.args[1] for c in post.article.find_elements.call_args_list]
    assert tsp.SHOW_ORIGINAL_BUTTON_XPATH not in looked_up
    assert tsp.SHOW_TRANSLATION_BUTTON_XPATH not in looked_up
    post.button.click.assert_not_called()


# --- 상수 / 대상 판정 ---

def test_show_original_usernames_are_the_two_user_specified_accounts():
    """사용자가 직접 확인해 지정한 두 계정만 들어 있다."""
    assert tuple(tsp.SHOW_ORIGINAL_USERNAMES) == ("semi_journal_jp", "mems6934")
    assert tsp.SHOW_ORIGINAL_BUTTON_LABELS == ("Show original",)
    assert tsp.SHOW_TRANSLATION_BUTTON_LABELS == ("Show translation",)


@pytest.mark.parametrize("url, expected", [
    ("https://x.com/mems6934/status/1", True),
    ("https://x.com/semi_journal_jp/status/2", True),
    ("https://x.com/MEMS6934/status/1", True),           # 대소문자 무시
    ("https://x.com/Semi_Journal_JP/status/2", True),
    ("https://x.com/mems6934/status/1/photo/1", True),
    ("https://x.com/kakashiii111/status/1", False),       # 다른 계정
    ("https://x.com/mems69345/status/1", False),         # 이름이 겹치기만 하는 계정
    ("https://x.com/mems6934", False),                   # 게시글 url 이 아님
    ("https://x.com/i/web/status/1", False),
    ("", False),
    (None, False),
    (123, False),
])
def test_is_show_original_target(url, expected):
    assert tsp.is_show_original_target(url) is expected


def test_show_original_button_xpaths_are_relative_and_exclude_quoted_post():
    """버튼 XPath 는 article 기준 상대 경로이고, 사진 XPath 와 같은 조건으로 인용한 글 영역을 제외한다."""
    for xpath, label in ((tsp.SHOW_ORIGINAL_BUTTON_XPATH, "Show original"),
                         (tsp.SHOW_TRANSLATION_BUTTON_XPATH, "Show translation")):
        assert xpath.startswith(".//button[")
        assert f"@aria-label='{label}'" in xpath
        assert xpath.endswith(tsp.NOT_IN_QUOTED_POST_PREDICATE)
    assert tsp.NOT_IN_QUOTED_POST_PREDICATE in tsp.TWEET_PHOTO_IMG_XPATH
    assert tsp.build_button_xpath(("A", "B")) == (
        ".//button[@aria-label='A' or @aria-label='B']" + tsp.NOT_IN_QUOTED_POST_PREDICATE)


# 2026-12-18 실제 화면 구조(타임라인·상세 화면)를 줄여 옮긴 HTML.
# 게시글 자체: tweetText 바로 앞 형제 div[dir=ltr] 안에 "Translated from Japanese" 표시와 버튼이 있다.
# 인용한 글: article 안의 div[@role='link'] 안에 있고, "Translated from Japanese" 표시가 있다. (실제 화면에는 버튼이 없었지만
# XPath 가 인용한 글의 버튼에 걸리지 않는지 보려고 일부러 넣는다)
TRANSLATED_ARTICLE_HTML = """
<article data-testid="tweet" tabindex="0"><div><div><div>
  <div dir="ltr"><span><span>Translated from Japanese</span></span>
    <button role="button" aria-label="Show original"><span>Show original</span></button></div>
  <div dir="auto" lang="en" data-testid="tweetText"><span>Translated English text</span></div>
  <button role="button" data-testid="tweet-text-show-more-link"><span>Show more</span></button>
  <div><div tabindex="0" role="link"><div><div>
    <div dir="ltr"><span>Translated from Japanese</span>
      <button role="button" aria-label="Show original"><span>Show original</span></button>
      <button role="button" aria-label="Show translation"><span>Show translation</span></button></div>
    <div dir="auto" lang="en" data-testid="tweetText"><span>quoted translation</span></div>
  </div></div></div></div>
</div></div></div></article>
"""
ORIGINAL_ARTICLE_HTML = """
<article data-testid="tweet" tabindex="-1"><div><div><div>
  <div dir="ltr"><button role="button" aria-label="Show translation"><span>Show translation</span></button>
    <button role="button" aria-label="About automatic translation"></button></div>
  <div dir="auto" lang="ja" data-testid="tweetText"><span>日本語の原文です</span></div>
  <div><div tabindex="0" role="link"><div><div>
    <div dir="ltr"><span>Translated from Japanese</span>
      <button role="button" aria-label="Show original"><span>Show original</span></button></div>
    <div dir="auto" lang="en" data-testid="tweetText"><span>quoted translation</span></div>
  </div></div></div></div>
</div></div></div></article>
"""


def test_show_original_button_xpaths_evaluated_on_real_like_html():
    """실제 화면 구조를 본뜬 HTML 에서 XPath 를 실제로 평가한다. 인용한 글 안의 버튼은 고르지 않는다."""
    lxml_html = pytest.importorskip("lxml.html", reason="XPath 평가에 lxml 이 필요합니다 (requirements 에 없음)")

    translated = lxml_html.fromstring(TRANSLATED_ARTICLE_HTML)
    show_original = translated.xpath(tsp.SHOW_ORIGINAL_BUTTON_XPATH)
    assert len(show_original) == 1
    # 고른 버튼은 게시글 자체 본문(tweetText) 바로 앞 형제 안에 있다.
    assert show_original[0].getparent().getnext().get("lang") == "en"
    assert translated.xpath(tsp.SHOW_TRANSLATION_BUTTON_XPATH) == []

    original = lxml_html.fromstring(ORIGINAL_ARTICLE_HTML)
    assert original.xpath(tsp.SHOW_ORIGINAL_BUTTON_XPATH) == []
    assert len(original.xpath(tsp.SHOW_TRANSLATION_BUTTON_XPATH)) == 1
    assert len(original.xpath(tsp.DETAIL_ARTICLE_XPATH)) == 1


# --- extract_post_data: 지정 계정 ---

def test_extract_post_data_target_with_button_saves_original_text(scraper, no_sleep, caplog):
    """지정 계정 + 번역 상태: 버튼을 화면 가운데로 스크롤한 뒤 누르고, 누른 뒤의 원문을 저장한다."""
    epd_scraper(scraper)
    post = FakePost(img_srcs=[f"{MEDIA}A?format=jpg&name=small"])
    install_fake_js(scraper, post.events)

    with caplog.at_level(logging.INFO):
        status, post_data = scraper.extract_post_data(post.article, set())

    assert status == tsp.POST_STATUS_OK
    assert post_data == {
        'url': JP_URL,
        'id': '123',
        'created_at': EPD_CREATED_AT,
        'text': JP_ORIGINAL,
        'image_urls': [f"{MEDIA}A?format=jpg&name=large"],
    }
    assert list(post_data.keys()) == ['url', 'id', 'created_at', 'text', 'image_urls']
    # 스크롤 -> 클릭 -> 원문 본문 읽기 -> 이미지 -> 긴 글 판정 순서
    assert post.events == ["scroll", "click", f"read_text:{JP_ORIGINAL}", "images", "check_long"]
    scroll_call = scraper.driver.execute_script.call_args_list[0]
    assert "scrollIntoView" in scroll_call.args[0] and "center" in scroll_call.args[0]
    assert scroll_call.args[1] is post.button
    post.button.click.assert_called_once_with()
    scraper.driver.switch_to.new_window.assert_not_called()
    assert any("Show original" in m and JP_URL in m for m in messages(caplog, logging.INFO))
    assert not messages(caplog, logging.ERROR)


def test_extract_post_data_target_without_button_does_not_click(scraper, no_sleep):
    """지정 계정이지만 번역되지 않은 글(Show original 버튼 없음)은 누르지 않고 그대로 읽는다."""
    epd_scraper(scraper)
    post = FakePost(translated=False)
    install_fake_js(scraper, post.events)

    status, post_data = scraper.extract_post_data(post.article, set())

    assert status == tsp.POST_STATUS_OK
    assert post_data['text'] == JP_ORIGINAL
    post.button.click.assert_not_called()
    scraper.driver.execute_script.assert_not_called()
    assert post.events == [f"read_text:{JP_ORIGINAL}", "images", "check_long"]


@pytest.mark.parametrize("username", ["semi_journal_jp", "MEMS6934", "Semi_Journal_JP"])
def test_extract_post_data_target_is_case_insensitive(scraper, no_sleep, username):
    """작성 계정의 대소문자가 달라도 지정 계정으로 보고 버튼을 누른다."""
    epd_scraper(scraper)
    post = FakePost(username=username)
    install_fake_js(scraper, post.events)

    status, post_data = scraper.extract_post_data(post.article, set())

    assert status == tsp.POST_STATUS_OK
    assert post_data['text'] == JP_ORIGINAL
    post.button.click.assert_called_once()


def test_extract_post_data_other_account_with_button_is_unchanged(scraper, no_sleep):
    """지정 계정이 아닌 글은 Show original 버튼이 있어도 조회·클릭하지 않고 화면의 본문을 그대로 읽는다."""
    epd_scraper(scraper)
    post = FakePost(username="kakashiii111", img_srcs=[f"{MEDIA}A?name=small"])
    install_fake_js(scraper, post.events)

    status, post_data = scraper.extract_post_data(post.article, set())

    assert status == tsp.POST_STATUS_OK
    assert post_data['text'] == JP_TRANSLATED
    assert_no_translation_lookup(post)
    # 추가 조회 없음: find_elements 는 사진 XPath 한 번뿐, find_element 는 기존의 세 가지뿐이다.
    assert [c.args for c in post.article.find_elements.call_args_list] == [(By.XPATH, tsp.TWEET_PHOTO_IMG_XPATH)]
    looked = [c.args[1] for c in post.article.find_element.call_args_list]
    assert looked == [".//a[time]", ".//div[@data-testid='tweetText']",
                      ".//span[text()='Show more' or text()='더 보기']"]
    scraper.driver.execute_script.assert_not_called()
    scraper.driver.find_element.assert_not_called()


def test_extract_post_data_other_account_long_post_is_unchanged(scraper, no_sleep):
    """지정 계정이 아닌 긴 글은 지금처럼 새 탭에서 wait 로 찾은 본문을 읽고, 상세 화면의 버튼을 조회하지 않는다."""
    epd_scraper(scraper)
    post = FakePost(username="kakashiii111", long_when_translated=True)
    install_fake_js(scraper, post.events)
    full_text_el = MagicMock()
    full_text_el.text = "full text as shown"
    scraper.wait.until.return_value = full_text_el
    scraper.driver.current_window_handle = "orig-window"

    status, post_data = scraper.extract_post_data(post.article, set())

    assert status == tsp.POST_STATUS_OK
    assert post_data['text'] == "full text as shown"
    assert_no_translation_lookup(post)
    scraper.driver.find_element.assert_not_called()
    scraper.driver.execute_script.assert_not_called()
    scraper.driver.close.assert_called_once_with()
    scraper.driver.switch_to.window.assert_called_once_with("orig-window")


def test_extract_post_data_target_click_intercepted_falls_back_to_script_click(scraper, no_sleep, caplog):
    """클릭이 다른 요소에 가려 막히면 WARNING 을 남기고 스크립트로 다시 눌러 원문을 읽는다."""
    epd_scraper(scraper)
    post = FakePost(click_error=tsp.ElementClickInterceptedException("covered by header"))
    install_fake_js(scraper, post.events)

    with caplog.at_level(logging.INFO):
        status, post_data = scraper.extract_post_data(post.article, set())

    assert status == tsp.POST_STATUS_OK
    assert post_data['text'] == JP_ORIGINAL
    assert post.events[:4] == ["scroll", "click_blocked", "js_click", "click"]
    assert any("ElementClickInterceptedException" in m for m in messages(caplog, logging.WARNING))
    assert not messages(caplog, logging.ERROR)


def test_extract_post_data_target_still_translated_is_not_saved(scraper, no_sleep, caplog):
    """눌러도 번역 상태가 남으면 본문을 읽지 않고 (error, None), 게시글 url 이 든 '[원문 보기 실패]' ERROR 를 남긴다."""
    epd_scraper(scraper)
    post = FakePost(click_works=False, img_srcs=[f"{MEDIA}A?name=small"])
    install_fake_js(scraper, post.events)

    with caplog.at_level(logging.INFO):
        result = scraper.extract_post_data(post.article, set())

    assert result == (tsp.POST_STATUS_ERROR, None)
    assert post.events == ["scroll", "click"]  # 본문·이미지·긴 글 판정을 하지 않는다
    errors = messages(caplog, logging.ERROR)
    assert len(errors) == 1
    assert errors[0].startswith("[원문 보기 실패]") and JP_URL in errors[0]
    # 다른 요소 오류(WARNING 'find_element ...')와 구별된다.
    assert not any("find_element" in w for w in messages(caplog, logging.WARNING))
    # 스크롤 뒤 한 번 기다리고, 정해진 시간 동안 확인 간격마다 다시 확인했다.
    polls = round(tsp.SHOW_ORIGINAL_WAIT_SECONDS / tsp.SHOW_ORIGINAL_POLL_SECONDS)
    assert [c.args for c in no_sleep.call_args_list] == (
        [(tsp.SHOW_ORIGINAL_SCROLL_WAIT_SECONDS,)] + [(tsp.SHOW_ORIGINAL_POLL_SECONDS,)] * polls)
    scraper.driver.switch_to.new_window.assert_not_called()


@pytest.mark.parametrize("js_error", [
    tsp.JavascriptException("js failed"),
    StaleElementReferenceException("button gone"),
])
def test_extract_post_data_target_click_failure_is_not_saved(scraper, no_sleep, caplog, js_error):
    """클릭이 막히고 스크립트 클릭도 실패하면 저장하지 않고 '[원문 보기 실패]' ERROR 를 남긴다."""
    epd_scraper(scraper)
    post = FakePost(click_error=tsp.ElementClickInterceptedException("covered"))

    def execute_script(script, *args):
        if "click()" in script:
            raise js_error
    scraper.driver.execute_script.side_effect = execute_script

    with caplog.at_level(logging.INFO):
        result = scraper.extract_post_data(post.article, set())

    assert result == (tsp.POST_STATUS_ERROR, None)
    errors = messages(caplog, logging.ERROR)
    assert len(errors) == 1
    assert errors[0].startswith("[원문 보기 실패]") and JP_URL in errors[0] and type(js_error).__name__ in errors[0]
    assert not any(e.startswith("read_text") for e in post.events)


def test_extract_post_data_target_stale_button_lookup_is_not_saved(scraper, no_sleep, caplog):
    """버튼을 찾는 중 게시글이 화면에서 사라지면(stale) 저장하지 않고 '[원문 보기 실패]' ERROR 를 남긴다."""
    epd_scraper(scraper)
    post = FakePost()
    original_find_elements = post.article.find_elements.side_effect

    def stale_buttons(by, xpath):
        if xpath == tsp.SHOW_ORIGINAL_BUTTON_XPATH:
            raise StaleElementReferenceException("stale")
        return original_find_elements(by, xpath)
    post.article.find_elements.side_effect = stale_buttons

    with caplog.at_level(logging.INFO):
        result = scraper.extract_post_data(post.article, set())

    assert result == (tsp.POST_STATUS_ERROR, None)
    assert any(e.startswith("[원문 보기 실패]") and JP_URL in e for e in messages(caplog, logging.ERROR))


def test_extract_post_data_target_long_judged_after_click(scraper, no_sleep):
    """번역문에는 Show more 가 있지만 원문에는 없으면, 누른 뒤 판정하므로 새 탭을 열지 않는다."""
    epd_scraper(scraper)
    post = FakePost(long_when_translated=True, long_when_original=False)
    install_fake_js(scraper, post.events)

    status, post_data = scraper.extract_post_data(post.article, set())

    assert status == tsp.POST_STATUS_OK
    assert post_data['text'] == JP_ORIGINAL
    assert post.events.index("click") < post.events.index("check_long")
    scraper.driver.switch_to.new_window.assert_not_called()


def setup_detail_tab(scraper, detail_post, events):
    """새 탭(상세 화면) 대역: wait.until 은 상세 화면의 번역 상태 본문 요소를, DETAIL_ARTICLE_XPATH 조회는 detail_post 를 준다."""
    scraper.driver.current_window_handle = "orig-window"
    scraper.driver.switch_to.new_window.side_effect = lambda *a, **k: events.append("new_tab")
    scraper.driver.close.side_effect = lambda: events.append("close")
    scraper.driver.switch_to.window.side_effect = lambda h: events.append(f"window:{h}")
    first_text = MagicMock()
    first_text.text = detail_post.translated_text if detail_post.translated else detail_post.original_text
    scraper.wait.until.return_value = first_text

    def driver_find_element(by, xpath):
        if xpath == tsp.DETAIL_ARTICLE_XPATH:
            events.append("detail_article")
            return detail_post.article
        raise NoSuchElementException("no element")
    scraper.driver.find_element.side_effect = driver_find_element
    install_fake_js(scraper, events)


def test_extract_post_data_target_long_post_clicks_again_in_new_tab(scraper, no_sleep):
    """원문도 긴 글이면 새 탭을 열고, 상세 화면(다시 번역 상태)에서도 버튼을 눌러 원문 전체를 읽는다. 탭은 닫고 돌아온다."""
    epd_scraper(scraper)
    events = []
    post = FakePost(long_when_translated=True, long_when_original=True,
                    img_srcs=[f"{MEDIA}A?format=jpg&name=small"], events=events)
    detail = FakePost(original_text="日本語の原文 全文", translated_text="full translation", events=events)
    setup_detail_tab(scraper, detail, events)

    status, post_data = scraper.extract_post_data(post.article, set())

    assert status == tsp.POST_STATUS_OK
    assert post_data['text'] == "日本語の原文 全文"
    assert post_data['image_urls'] == [f"{MEDIA}A?format=jpg&name=large"]
    assert events == ["scroll", "click", f"read_text:{JP_ORIGINAL}", "images", "check_long",
                      "new_tab", "detail_article", "scroll", "click", "read_text:日本語の原文 全文",
                      "close", "window:orig-window"]
    scraper.driver.get.assert_called_once_with(JP_URL)


def test_extract_post_data_target_long_post_without_button_in_new_tab(scraper, no_sleep):
    """상세 화면에 Show original 버튼이 없으면(번역되지 않은 글) 누르지 않고 읽는다."""
    epd_scraper(scraper)
    events = []
    post = FakePost(translated=False, long_when_original=True, events=events)
    detail = FakePost(translated=False, original_text="原文 全文", events=events)
    setup_detail_tab(scraper, detail, events)

    status, post_data = scraper.extract_post_data(post.article, set())

    assert status == tsp.POST_STATUS_OK
    assert post_data['text'] == "原文 全文"
    assert "click" not in events
    assert events[-2:] == ["close", "window:orig-window"]


def test_extract_post_data_target_new_tab_still_translated_is_not_saved(scraper, no_sleep, caplog):
    """상세 화면에서 눌러도 번역 상태가 남으면 저장하지 않고 '[원문 보기 실패]' ERROR. 탭은 닫고 원래 창으로 돌아온다."""
    epd_scraper(scraper)
    events = []
    post = FakePost(long_when_translated=True, long_when_original=True, events=events)
    detail = FakePost(click_works=False, events=events)
    setup_detail_tab(scraper, detail, events)

    with caplog.at_level(logging.INFO):
        result = scraper.extract_post_data(post.article, set())

    assert result == (tsp.POST_STATUS_ERROR, None)
    assert events[-2:] == ["close", "window:orig-window"]
    assert events.count("close") == 1
    errors = messages(caplog, logging.ERROR)
    assert len(errors) == 1 and errors[0].startswith("[원문 보기 실패]") and JP_URL in errors[0]


def test_extract_post_data_target_new_tab_detail_article_missing_closes_tab(scraper, no_sleep, caplog):
    """상세 화면의 게시글 요소를 찾지 못하면 (error, None) 이고, 탭은 닫고 원래 창으로 돌아온다."""
    epd_scraper(scraper)
    events = []
    post = FakePost(long_when_translated=True, long_when_original=True, events=events)
    detail = FakePost(events=events)
    setup_detail_tab(scraper, detail, events)
    scraper.driver.find_element.side_effect = StaleElementReferenceException("detail gone")

    with caplog.at_level(logging.INFO):
        result = scraper.extract_post_data(post.article, set())

    assert result == (tsp.POST_STATUS_ERROR, None)
    assert events[-2:] == ["close", "window:orig-window"]


def test_extract_post_data_target_new_tab_non_selenium_error_closes_tab_and_propagates(scraper, no_sleep):
    """상세 화면 처리 중 Selenium 요소 예외가 아닌 예외는 밖으로 나가되, 탭은 닫고 원래 창으로 돌아온다."""
    epd_scraper(scraper)
    events = []
    post = FakePost(long_when_translated=True, long_when_original=True, events=events)
    detail = FakePost(events=events)
    setup_detail_tab(scraper, detail, events)
    scraper.driver.find_element.side_effect = RuntimeError("driver crashed")

    with pytest.raises(RuntimeError, match="driver crashed"):
        scraper.extract_post_data(post.article, set())

    assert events[-2:] == ["close", "window:orig-window"]


def test_extract_post_data_target_new_tab_timeout_is_not_saved(scraper, no_sleep):
    """지정 계정이어도 상세 화면 본문 대기가 두 번 모두 타임아웃이면 다른 계정과 같이 저장하지 않고 탭을 닫는다."""
    epd_scraper(scraper)
    events = []
    post = FakePost(long_when_translated=True, long_when_original=True, events=events)
    detail = FakePost(events=events)
    setup_detail_tab(scraper, detail, events)
    scraper.wait.until.side_effect = TimeoutException("timeout")

    assert scraper.extract_post_data(post.article, set()) == (tsp.POST_STATUS_LONG_TEXT_FAILED, None)

    assert "detail_article" not in events
    assert events[-6:] == ["new_tab", "close", "window:orig-window"] * 2


def test_extract_post_data_target_waits_for_buttons_in_new_tab(scraper, no_sleep):
    """상세 화면에서 번역 관련 버튼이 늦게 그려져도 나타날 때까지 기다렸다가 누른다."""
    epd_scraper(scraper)
    events = []
    post = FakePost(long_when_translated=True, long_when_original=True, events=events)
    detail = FakePost(original_text="原文 全文", events=events)
    setup_detail_tab(scraper, detail, events)
    # 처음 두 번의 확인에서는 버튼이 아직 없다.
    calls = {"n": 0}
    detail_find_elements = detail.article.find_elements.side_effect

    def late_buttons(by, xpath):
        if xpath in (tsp.SHOW_ORIGINAL_BUTTON_XPATH, tsp.SHOW_TRANSLATION_BUTTON_XPATH) and calls["n"] < 4:
            calls["n"] += 1
            return []
        return detail_find_elements(by, xpath)
    detail.article.find_elements.side_effect = late_buttons

    status, post_data = scraper.extract_post_data(post.article, set())

    assert status == tsp.POST_STATUS_OK
    assert post_data['text'] == "原文 全文"
    assert events.count("click") == 2


@pytest.mark.parametrize("created_at", ["2020-01-01T00:00:00.000Z", "2030-01-01T00:00:00.000Z"])
def test_extract_post_data_target_out_of_range_does_not_click(scraper, no_sleep, created_at):
    """구간 밖 글은 지정 계정이어도 버튼을 조회하거나 누르지 않는다."""
    epd_scraper(scraper)
    post = FakePost(created_at=created_at)

    assert scraper.extract_post_data(post.article, set()) == (tsp.POST_STATUS_OUT_OF_RANGE, None)
    assert_no_translation_lookup(post)
    post.article.find_elements.assert_not_called()


def test_extract_post_data_target_duplicate_does_not_click(scraper, no_sleep):
    """이미 처리한 글은 지정 계정이어도 버튼을 조회하거나 누르지 않는다."""
    epd_scraper(scraper)
    post = FakePost()

    assert scraper.extract_post_data(post.article, {JP_URL}) == (tsp.POST_STATUS_DUPLICATE, None)
    post.article.find_elements.assert_not_called()
    post.button.click.assert_not_called()


def test_extract_post_data_target_without_text_is_no_text(scraper, no_sleep):
    """지정 계정의 본문 없는 글(버튼도 없음)은 지금처럼 (no_text, None) 이다."""
    epd_scraper(scraper)
    post = FakePost(translated=False)
    original = post.article.find_element.side_effect

    def no_text(by, xpath):
        if "tweetText" in xpath:
            raise NoSuchElementException("no text")
        return original(by, xpath)
    post.article.find_element.side_effect = no_text

    assert scraper.extract_post_data(post.article, set()) == (tsp.POST_STATUS_NO_TEXT, None)
    post.button.click.assert_not_called()


@patch('src.services.tweet_scrapper_post.open', new_callable=mock_open)
@patch('src.services.tweet_scrapper_post.json.dump')
def test_scrape_user_post_rereads_target_post_that_stayed_translated(mock_json_dump, mock_file_open, scraper, no_sleep):
    """일일 수집: 처음에 번역 상태가 남은 글은 저장하지 않고, 다음 스크롤에서 다시 읽어 원문으로 저장한다."""
    epd_scraper(scraper)
    post = FakePost(click_works=False)
    other = FakePost(username="kakashiii111", status_id=456)
    install_fake_js(scraper, post.events)
    clicks = {"n": 0}

    def press():
        # 첫 번째 읽기에서는 눌러도 바뀌지 않고, 두 번째 읽기부터 바뀐다
        clicks["n"] += 1
        post.events.append("click")
        if clicks["n"] >= 2:
            post.original_shown = True
    post.press = press
    post.button.click.side_effect = press

    def find_elements(by, xpath):
        if xpath == "//article[@data-testid='tweet']":
            return [post.article, other.article]
        return []
    scraper.driver.find_elements.side_effect = find_elements

    assert scraper.scrape_user_post(JP_USER) == 2

    saved = mock_json_dump.call_args.args[0]["data"]
    assert [(p['url'], p['text']) for p in saved] == [
        (f"https://x.com/kakashiii111/status/456", JP_TRANSLATED),
        (JP_URL, JP_ORIGINAL),
    ]
    assert clicks["n"] == 2
    assert_no_translation_lookup(other)


# --- 독립 검증에서 추가: 원문 표시 판정(_is_original_shown)의 경계, 인용 글 제외 조건, 대상 판정 ---

class FakePostButtonVanishes(FakePost):
    """누르면 "Show original" 버튼은 사라지지만 "Show translation" 버튼이 나타나지 않는 게시글 (원문 표시 확인 불가)."""

    def _find_elements(self, by, xpath):
        if xpath == tsp.SHOW_TRANSLATION_BUTTON_XPATH:
            return []
        return super()._find_elements(by, xpath)


class FakePostBothButtons(FakePost):
    """누른 뒤 "Show translation" 버튼이 생기지만 게시글 자체의 "Show original" 버튼도 남아 있는 게시글."""

    def _find_elements(self, by, xpath):
        if xpath == tsp.SHOW_ORIGINAL_BUTTON_XPATH:
            return [self.button]
        if xpath == tsp.SHOW_TRANSLATION_BUTTON_XPATH:
            return [MagicMock(name="show_translation_button")] if self.original_shown else []
        return super()._find_elements(by, xpath)


@pytest.mark.parametrize("post_cls", [FakePostButtonVanishes, FakePostBothButtons])
def test_extract_post_data_target_original_not_confirmed_is_not_saved(scraper, no_sleep, caplog, post_cls):
    """원문 표시는 'Show original 이 없고 Show translation 이 있음' 둘 다 맞아야 한다. 하나만 맞으면 저장하지 않는다."""
    epd_scraper(scraper)
    post = post_cls()
    install_fake_js(scraper, post.events)

    with caplog.at_level(logging.INFO):
        result = scraper.extract_post_data(post.article, set())

    assert result == (tsp.POST_STATUS_ERROR, None)
    assert not any(e.startswith("read_text") for e in post.events)
    errors = messages(caplog, logging.ERROR)
    assert len(errors) == 1 and errors[0].startswith("[원문 보기 실패]") and JP_URL in errors[0]


def test_show_original_button_xpaths_exclude_quoted_post_without_lxml():
    """lxml 이 없는 환경에서도 인용한 글 영역 제외 조건이 버튼 XPath 에 실제로 들어 있는지 문자열로 확인한다."""
    predicate = "[not(ancestor::div[@role='link'][ancestor::article[@data-testid='tweet']])]"
    assert tsp.NOT_IN_QUOTED_POST_PREDICATE == predicate
    assert tsp.SHOW_ORIGINAL_BUTTON_XPATH.endswith(predicate)
    assert tsp.SHOW_TRANSLATION_BUTTON_XPATH.endswith(predicate)


@pytest.mark.parametrize("url", [
    "https://x.com/mems6934/lists/1",
    "https://x.com/semi_journal_jp/likes/2",
])
def test_is_show_original_target_requires_status_path(url):
    """지정 계정이라도 게시글(status) url 이 아니면 대상이 아니다."""
    assert tsp.is_show_original_target(url) is False


# ---------------------------------------------------------------------------
# 원문 읽기 지정 계정: 저장할 본문을 읽은 화면에 번역 버튼이 하나도 없으면 '[번역 버튼 없음]' WARNING
# (버튼을 영어 문구로만 찾으므로, 화면 언어나 버튼 문구가 바뀌면 번역문이 아무 로그 없이 저장되는 것을 막기 위한 경고)
# ---------------------------------------------------------------------------

NO_BUTTON_PREFIX = "[번역 버튼 없음]"


def no_button_warnings(caplog) -> list:
    return [m for m in messages(caplog, logging.WARNING) if m.startswith(NO_BUTTON_PREFIX)]


def button_lookups(post) -> list:
    """post.article 에서 번역 버튼 XPath 로 조회한 기록 (조회 순서대로)"""
    return [c.args[1] for c in post.article.find_elements.call_args_list
            if c.args[1] in (tsp.SHOW_ORIGINAL_BUTTON_XPATH, tsp.SHOW_TRANSLATION_BUTTON_XPATH)]


@pytest.mark.parametrize("username, translated, expected_text, expected_lang", [
    # 화면 언어·버튼 문구가 바뀌어 버튼을 못 찾은 번역 상태의 글 (번역문이 저장됨)
    (JP_USER, True, JP_TRANSLATED, "en"),
    # 버튼 없이 원문이 보이는 글 (2026-12-18 실제 화면의 semi_journal_jp 글 2건)
    ("semi_journal_jp", False, JP_ORIGINAL, "ja"),
])
def test_extract_post_data_target_without_any_button_warns_and_saves(
        scraper, no_sleep, caplog, username, translated, expected_text, expected_lang):
    """지정 계정 짧은 글에 두 버튼이 모두 없으면 지금처럼 저장하고, url·lang 이 든 '[번역 버튼 없음]' WARNING 을 한 번 남긴다."""
    epd_scraper(scraper)
    post = FakePost(username=username, translated=translated, buttons=False)
    install_fake_js(scraper, post.events)

    with caplog.at_level(logging.INFO):
        status, post_data = scraper.extract_post_data(post.article, set())

    assert status == tsp.POST_STATUS_OK
    assert post_data['url'] == post.url
    assert post_data['text'] == expected_text
    # 화면 호출 순서는 그대로다 (누르지 않음, 새 탭 없음)
    assert post.events == [f"read_text:{expected_text}", "images", "check_long"]
    post.button.click.assert_not_called()
    scraper.driver.execute_script.assert_not_called()
    scraper.driver.switch_to.new_window.assert_not_called()
    # 추가 조회는 저장 직전의 "Show translation" 조회 한 번뿐이다.
    assert button_lookups(post) == [tsp.SHOW_ORIGINAL_BUTTON_XPATH, tsp.SHOW_TRANSLATION_BUTTON_XPATH]
    warnings = no_button_warnings(caplog)
    assert len(warnings) == 1
    assert post.url in warnings[0]
    assert f"lang={expected_lang}" in warnings[0]
    assert "Show original" in warnings[0] and "Show translation" in warnings[0]
    assert not messages(caplog, logging.ERROR)


def test_extract_post_data_target_with_show_translation_only_does_not_warn(scraper, no_sleep, caplog):
    """'Show translation' 버튼만 있는 글(번역되지 않은 일본어 글)은 경고하지 않는다."""
    epd_scraper(scraper)
    post = FakePost(translated=False)

    with caplog.at_level(logging.INFO):
        status, post_data = scraper.extract_post_data(post.article, set())

    assert status == tsp.POST_STATUS_OK
    assert post_data['text'] == JP_ORIGINAL
    assert no_button_warnings(caplog) == []
    assert not messages(caplog, logging.WARNING)


def test_extract_post_data_target_clicked_does_not_warn(scraper, no_sleep, caplog):
    """'Show original' 을 눌러 원문 표시를 확인한 글은 경고하지 않는다."""
    epd_scraper(scraper)
    post = FakePost()
    install_fake_js(scraper, post.events)

    with caplog.at_level(logging.INFO):
        status, post_data = scraper.extract_post_data(post.article, set())

    assert status == tsp.POST_STATUS_OK
    assert post_data['text'] == JP_ORIGINAL
    assert post.events == ["scroll", "click", f"read_text:{JP_ORIGINAL}", "images", "check_long"]
    assert no_button_warnings(caplog) == []
    assert not messages(caplog, logging.WARNING)


def test_extract_post_data_target_long_post_without_any_button_warns_once(scraper, no_sleep, caplog):
    """긴 글: 타임라인에도 새 탭에도 버튼이 없으면 경고는 새 탭 기준으로 한 번만 남기고(lang 도 새 탭 본문), 그대로 저장한다."""
    epd_scraper(scraper)
    events = []
    post = FakePost(buttons=False, long_when_translated=True, events=events)
    detail = FakePost(buttons=False, translated_text="full translation", events=events)
    setup_detail_tab(scraper, detail, events)

    with caplog.at_level(logging.INFO):
        status, post_data = scraper.extract_post_data(post.article, set())

    assert status == tsp.POST_STATUS_OK
    assert post_data['text'] == "full translation"
    assert events == [f"read_text:{JP_TRANSLATED}", "images", "check_long",
                      "new_tab", "detail_article", "read_text:full translation",
                      "close", "window:orig-window"]
    # 타임라인에서는 경고 판정용 조회를 하지 않는다 (지금처럼 "Show original" 조회 한 번)
    assert button_lookups(post) == [tsp.SHOW_ORIGINAL_BUTTON_XPATH]
    warnings = no_button_warnings(caplog)
    assert len(warnings) == 1
    assert JP_URL in warnings[0] and "lang=en" in warnings[0]


def test_extract_post_data_target_long_post_clicked_in_new_tab_does_not_warn(scraper, no_sleep, caplog):
    """긴 글: 타임라인에는 버튼이 없어도 새 탭에서 눌러 원문을 확인했으면 경고하지 않는다."""
    epd_scraper(scraper)
    events = []
    post = FakePost(buttons=False, long_when_translated=True, events=events)
    detail = FakePost(original_text="原文 全文", events=events)
    setup_detail_tab(scraper, detail, events)

    with caplog.at_level(logging.INFO):
        status, post_data = scraper.extract_post_data(post.article, set())

    assert status == tsp.POST_STATUS_OK
    assert post_data['text'] == "原文 全文"
    assert events.count("click") == 1
    assert no_button_warnings(caplog) == []


def test_extract_post_data_target_long_post_new_tab_without_button_warns_once(scraper, no_sleep, caplog):
    """긴 글: 타임라인에서는 눌렀지만 새 탭에 버튼이 하나도 없으면, 저장하는 본문은 새 탭의 것이므로 경고를 한 번 남긴다."""
    epd_scraper(scraper)
    events = []
    post = FakePost(long_when_translated=True, long_when_original=True, events=events)
    detail = FakePost(buttons=False, translated_text="full translation", events=events)
    setup_detail_tab(scraper, detail, events)

    with caplog.at_level(logging.INFO):
        status, post_data = scraper.extract_post_data(post.article, set())

    assert status == tsp.POST_STATUS_OK
    assert post_data['text'] == "full translation"
    assert events.count("click") == 1
    assert events[-2:] == ["close", "window:orig-window"]
    warnings = no_button_warnings(caplog)
    assert len(warnings) == 1
    assert JP_URL in warnings[0] and "lang=en" in warnings[0]


def test_extract_post_data_target_long_post_timeout_does_not_warn(scraper, no_sleep, caplog):
    """긴 글의 새 탭 본문 대기가 타임아웃이면(저장하지 않음) 읽은 화면이 없으므로 이 경고는 남기지 않는다."""
    epd_scraper(scraper)
    events = []
    post = FakePost(buttons=False, long_when_translated=True, events=events)
    detail = FakePost(buttons=False, events=events)
    setup_detail_tab(scraper, detail, events)
    scraper.wait.until.side_effect = TimeoutException("timeout")

    with caplog.at_level(logging.INFO):
        result = scraper.extract_post_data(post.article, set())

    assert result == (tsp.POST_STATUS_LONG_TEXT_FAILED, None)
    assert no_button_warnings(caplog) == []


def test_extract_post_data_target_without_text_does_not_warn(scraper, no_sleep, caplog):
    """본문 없는 글은 버튼이 없어도 지금처럼 'has no text' WARNING 뒤 건너뛰고, '[번역 버튼 없음]' 은 남기지 않는다."""
    epd_scraper(scraper)
    post = FakePost(translated=False, buttons=False)
    original = post.article.find_element.side_effect

    def no_text(by, xpath):
        if "tweetText" in xpath:
            raise NoSuchElementException("no text")
        return original(by, xpath)
    post.article.find_element.side_effect = no_text

    with caplog.at_level(logging.INFO):
        assert scraper.extract_post_data(post.article, set()) == (tsp.POST_STATUS_NO_TEXT, None)

    assert no_button_warnings(caplog) == []
    warnings = messages(caplog, logging.WARNING)
    assert len(warnings) == 1 and "has no text" in warnings[0]


@pytest.mark.parametrize("created_at, processed, expected_status", [
    ("2020-01-01T00:00:00.000Z", set(), tsp.POST_STATUS_OUT_OF_RANGE),
    ("2030-01-01T00:00:00.000Z", set(), tsp.POST_STATUS_OUT_OF_RANGE),
    (EPD_CREATED_AT, {JP_URL}, tsp.POST_STATUS_DUPLICATE),
])
def test_extract_post_data_target_skipped_post_does_not_warn(scraper, no_sleep, caplog, created_at, processed, expected_status):
    """구간 밖·중복 글은 지금처럼 버튼을 조회하지 않고, '[번역 버튼 없음]' 경고도 없다."""
    epd_scraper(scraper)
    post = FakePost(created_at=created_at, buttons=False)

    with caplog.at_level(logging.INFO):
        assert scraper.extract_post_data(post.article, processed) == (expected_status, None)

    assert_no_translation_lookup(post)
    post.article.find_elements.assert_not_called()
    assert no_button_warnings(caplog) == []


@pytest.mark.parametrize("long_post", [False, True])
def test_extract_post_data_other_account_without_button_does_not_warn(scraper, no_sleep, caplog, long_post):
    """지정하지 않은 계정의 글은 버튼이 없어도 버튼을 조회하지 않고 경고도 없다. (짧은 글·긴 글)"""
    epd_scraper(scraper)
    post = FakePost(username="dnystedt", translated=False, buttons=False, long_when_original=long_post)
    full_text_el = MagicMock()
    full_text_el.text = "full text as shown"
    scraper.wait.until.return_value = full_text_el
    scraper.driver.current_window_handle = "orig-window"

    with caplog.at_level(logging.INFO):
        status, _ = scraper.extract_post_data(post.article, set())

    assert status == tsp.POST_STATUS_OK
    assert_no_translation_lookup(post)
    scraper.driver.find_element.assert_not_called()
    assert no_button_warnings(caplog) == []
    assert not messages(caplog, logging.WARNING)


@pytest.mark.parametrize("lang_error", [
    StaleElementReferenceException("text gone"),
    RuntimeError("unexpected"),
])
def test_extract_post_data_target_lang_read_error_still_saves_and_warns(scraper, no_sleep, caplog, lang_error):
    """본문의 lang 을 읽다가 예외가 나도 글은 저장하고, lang 을 확인하지 못했다는 내용으로 경고를 남긴다."""
    epd_scraper(scraper)
    post = FakePost(buttons=False, lang_error=lang_error)

    with caplog.at_level(logging.INFO):
        status, post_data = scraper.extract_post_data(post.article, set())

    assert status == tsp.POST_STATUS_OK
    assert post_data['text'] == JP_TRANSLATED
    warnings = no_button_warnings(caplog)
    assert len(warnings) == 1
    assert JP_URL in warnings[0]
    assert f"lang=확인 못 함({type(lang_error).__name__})" in warnings[0]
    assert not any("find_element" in w for w in messages(caplog, logging.WARNING))


def test_extract_post_data_target_missing_lang_attribute_is_shown_in_warning(scraper, no_sleep, caplog):
    """본문 요소에 lang 속성이 없으면 'lang=없음' 으로 남긴다."""
    epd_scraper(scraper)
    post = FakePost(buttons=False)
    original = post.article.find_element.side_effect

    def text_without_lang(by, xpath):
        el = original(by, xpath)
        if "tweetText" in xpath:
            el.get_attribute.side_effect = lambda name: None
        return el
    post.article.find_element.side_effect = text_without_lang

    with caplog.at_level(logging.INFO):
        status, _ = scraper.extract_post_data(post.article, set())

    assert status == tsp.POST_STATUS_OK
    warnings = no_button_warnings(caplog)
    assert len(warnings) == 1 and "lang=없음" in warnings[0]


def test_extract_post_data_target_button_check_error_still_saves_and_warns(scraper, no_sleep, caplog):
    """경고 판정용 'Show translation' 조회가 실패해도 글은 저장하고, 조회하지 못했다는 내용으로 경고를 남긴다."""
    epd_scraper(scraper)
    post = FakePost(buttons=False)
    original = post.article.find_elements.side_effect

    def stale_translation_lookup(by, xpath):
        if xpath == tsp.SHOW_TRANSLATION_BUTTON_XPATH:
            raise StaleElementReferenceException("gone")
        return original(by, xpath)
    post.article.find_elements.side_effect = stale_translation_lookup

    with caplog.at_level(logging.INFO):
        status, post_data = scraper.extract_post_data(post.article, set())

    assert status == tsp.POST_STATUS_OK
    assert post_data['text'] == JP_TRANSLATED
    warnings = no_button_warnings(caplog)
    assert len(warnings) == 1
    assert "StaleElementReferenceException" in warnings[0] and JP_URL in warnings[0] and "lang=en" in warnings[0]


@pytest.mark.parametrize("where", ["timeline", "new_tab"])
def test_extract_post_data_target_show_original_failure_does_not_warn_no_button(scraper, no_sleep, caplog, where):
    """'[원문 보기 실패]' 로 저장하지 않는 글에는 '[번역 버튼 없음]' 경고를 함께 남기지 않는다."""
    epd_scraper(scraper)
    events = []
    if where == "timeline":
        post = FakePost(click_works=False, events=events)
        install_fake_js(scraper, events)
    else:
        post = FakePost(buttons=False, long_when_translated=True, events=events)
        detail = FakePost(click_works=False, events=events)
        setup_detail_tab(scraper, detail, events)

    with caplog.at_level(logging.INFO):
        result = scraper.extract_post_data(post.article, set())

    assert result == (tsp.POST_STATUS_ERROR, None)
    errors = messages(caplog, logging.ERROR)
    assert len(errors) == 1 and errors[0].startswith("[원문 보기 실패]")
    assert no_button_warnings(caplog) == []


class LxmlElement:
    """lxml 요소를 selenium WebElement 처럼 쓰는 최소 어댑터 (find_elements 는 XPath 를 실제로 평가)."""

    def __init__(self, el):
        self.el = el

    def find_elements(self, by, xpath):
        assert by == By.XPATH
        return [LxmlElement(e) for e in self.el.xpath(xpath)]

    def find_element(self, by, xpath):
        found = self.find_elements(by, xpath)
        if not found:
            raise NoSuchElementException(xpath)
        return found[0]

    def get_attribute(self, name):
        return self.el.get(name)


# 게시글 자체에는 번역 버튼이 없고(화면 언어·버튼 문구가 바뀐 경우), 인용한 글 안에만 "Show translation" 버튼이 있는 화면
MAIN_NO_BUTTON_QUOTED_HAS_TRANSLATION_HTML = """
<article data-testid="tweet" tabindex="-1"><div><div><div>
  <div dir="ltr"><span><span>Traduit du japonais</span></span>
    <button role="button" aria-label="Afficher l'original"><span>Afficher l'original</span></button></div>
  <div dir="auto" lang="fr" data-testid="tweetText"><span>texte traduit</span></div>
  <div><div tabindex="0" role="link"><div><div>
    <div dir="ltr"><button role="button" aria-label="Show translation"><span>Show translation</span></button></div>
    <div dir="auto" lang="ja" data-testid="tweetText"><span>引用の原文</span></div>
  </div></div></div></div>
</div></div></div></article>
"""


@pytest.mark.parametrize("html, expect_warning, expected_lang", [
    # 인용한 글의 "Show translation" 은 세지 않으므로 게시글 자체에 버튼이 없다고 보고 경고한다 (lang 은 게시글 자체 본문)
    (MAIN_NO_BUTTON_QUOTED_HAS_TRANSLATION_HTML, True, "fr"),
    # 게시글 자체에 "Show translation" 이 있는 원문 표시 화면은 경고하지 않는다
    (ORIGINAL_ARTICLE_HTML, False, None),
])
def test_warn_if_no_translation_button_evaluated_on_real_like_html(scraper, caplog, html, expect_warning, expected_lang):
    """실제 화면 구조를 본뜬 HTML 에서 XPath 를 실제로 평가해, 인용한 글 안의 번역 버튼은 경고 판정에 세지 않는지 확인한다."""
    lxml_html = pytest.importorskip("lxml.html", reason="XPath 평가에 lxml 이 필요합니다 (requirements 에 없음)")
    article = LxmlElement(lxml_html.fromstring(html))
    text_element = article.find_element(By.XPATH, ".//div[@data-testid='tweetText']")

    with caplog.at_level(logging.INFO):
        scraper._warn_if_no_translation_button(article, text_element, JP_URL)

    warnings = no_button_warnings(caplog)
    if expect_warning:
        assert len(warnings) == 1
        assert JP_URL in warnings[0] and f"lang={expected_lang}" in warnings[0]
        assert "조회하지 못했습니다" not in warnings[0]
    else:
        assert warnings == []
    assert len(messages(caplog, logging.WARNING)) == len(warnings)


# ---------------------------------------------------------------------------
# 작업 폴더·예전 파일 삭제: 실패 지점별 · main() 연동 · 파일 형식 (독립 검증)
# ---------------------------------------------------------------------------

def arrange_driver(driver, articles_by_user, fail_user=None, fail_at=None):
    """
    가짜 드라이버를 준비한다. fail_user 의 프로필에서만 fail_at 단계가 예외를 낸다.
    fail_at: "open"(driver.get) / "list"(게시글 목록 받기) / "scroll"(글을 읽은 뒤 스크롤)
    """
    opened = []

    def current_user():
        return opened[-1].rsplit("/", 1)[-1] if opened else None

    def fail_if(step):
        if fail_at == step and current_user() == fail_user:
            raise TimeoutException(f"{step} failed")

    def get(url):
        opened.append(url)
        fail_if("open")

    def find_elements(by, xpath):
        if xpath != "//article[@data-testid='tweet']":
            return []
        fail_if("list")
        return articles_by_user.get(current_user(), [])

    driver.get.side_effect = get
    driver.find_elements.side_effect = find_elements
    driver.execute_script.side_effect = lambda *args: fail_if("scroll")


def recording_upload(uploaded: list):
    """업로드 대역: 부른 시점의 파일 경로와 내용을 기록한다"""
    def fake_upload(path, date_str):
        with open(path, "r", encoding="utf-8") as f:
            uploaded.append((path, f.read()))
        return 0
    return fake_upload


def recent_article(user, status_id, text="new post"):
    """main() 의 수집 구간(지금 - 18시간 이후) 안에 드는 가짜 article"""
    created_at = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    return make_scrape_article(user, status_id, created_at, text)


@pytest.mark.parametrize("fail_at", ["open", "list", "scroll"])
@patch('src.services.tweet_scrapper_post.time.sleep')
def test_user_failing_at_each_step_leaves_no_stale_file_and_is_not_uploaded(mock_sleep, scraper, tmp_path, fail_at):
    """화면 열기·목록 받기·스크롤 중 어디서 실패해도 그 계정의 예전 파일은 남지도 올라가지도 않고, 다른 계정은 정상 처리한다."""
    data_dir = tmp_path / "data"
    stale = put_stale_file(data_dir, "faileduser")
    bystander = put_stale_file(data_dir, "bystander")          # 이번 대상이 아닌 계정의 파일
    scraper.set_target_date_range(*IN_RANGE)
    arrange_driver(scraper.driver, {
        user: [make_scrape_article(user, 1, "2025-06-28T12:00:00.000Z", "new post")] for user in ("faileduser", "testuser")},
        fail_user="faileduser", fail_at=fail_at)
    uploaded = []

    with patch('src.services.tweet_scrapper_post.gcs_upload_json.upload_local_file_to_gcs',
               side_effect=recording_upload(uploaded)):
        assert scraper.scrape_target_users(["faileduser", "testuser"], "20250628", posts_json_upload=True) == 1

    assert not stale.exists()
    assert [path for path, _ in uploaded] == [str(data_dir / "testuser_posts.json")]
    assert bystander.read_text(encoding="utf-8") == STALE_TEXT


@pytest.mark.parametrize("fail_target", ["open", "json.dump"])
@patch('src.services.tweet_scrapper_post.time.sleep')
def test_save_failure_never_uploads_stale_content(mock_sleep, scraper, tmp_path, fail_target):
    """저장(파일 열기·직렬화)에 실패해도 예전 파일의 내용이 남거나 올라가지 않는다."""
    stale = put_stale_file(tmp_path / "data", "testuser")
    scraper.set_target_date_range(*IN_RANGE)
    arrange_driver(scraper.driver, {
        "testuser": [make_scrape_article("testuser", 1, "2025-06-28T12:00:00.000Z", "new post")]})
    uploaded = []
    if fail_target == "open":
        failure = patch('src.services.tweet_scrapper_post.open', create=True, side_effect=OSError("disk full"))
    else:
        failure = patch('src.services.tweet_scrapper_post.json.dump', side_effect=OSError("disk full"))

    with patch('src.services.tweet_scrapper_post.gcs_upload_json.upload_local_file_to_gcs',
               side_effect=recording_upload(uploaded)):
        with failure:
            scraper.scrape_target_users(["testuser"], "20250628", posts_json_upload=True)

    assert not stale.exists() or stale.read_text(encoding="utf-8") != STALE_TEXT
    assert all(content != STALE_TEXT for _, content in uploaded)
    if fail_target == "open":
        assert not stale.exists() and uploaded == []


@pytest.mark.parametrize("use_data_dir", [False, True])
@pytest.mark.parametrize("fail_at", [None, "open", "list"])
@patch('src.services.tweet_scrapper_post.time.sleep')
def test_main_single_user_mode_never_uploads_stale_file(mock_sleep, main_env, tmp_path, monkeypatch, use_data_dir, fail_at):
    """단일 계정 모드(main): 0건(fail_at=None)은 정상 종료, 실패는 SystemExit(1). 어느 쪽도 예전 파일이 남거나 올라가지 않는다."""
    monkeypatch.setattr(tsp, "pjt_home_path", str(tmp_path))
    data_dir = tmp_path / ("work" if use_data_dir else "data")
    stale = put_stale_file(data_dir, "u1")
    other = put_stale_file(data_dir, "u2")
    arrange_driver(main_env, {}, fail_user="u1", fail_at=fail_at)
    kwargs = {"data_dir": str(data_dir)} if use_data_dir else {}

    with patch.object(tsp.TweetScraper, "login_with_cookies", return_value=True), \
         patch('src.services.tweet_scrapper_post.gcs_upload_json.upload_local_file_to_gcs') as mock_upload:
        if fail_at is None:
            tsp.main(TODAY_YMD, posts_json_upload=True, tweet_username="u1", **kwargs)
        else:
            with pytest.raises(SystemExit) as exc_info:
                tsp.main(TODAY_YMD, posts_json_upload=True, tweet_username="u1", **kwargs)
            assert exc_info.value.code == 1

    assert not stale.exists()
    assert other.read_text(encoding="utf-8") == STALE_TEXT
    mock_upload.assert_not_called()


@patch('src.services.tweet_scrapper_post.time.sleep')
def test_cookie_collector_data_dir_reaches_delete_write_and_upload(mock_sleep, main_env, tmp_path, monkeypatch):
    """CookieTweetCollector.collect(data_dir=) 가 실제 main·TweetScraper 를 거쳐 삭제·저장·업로드까지 같은 폴더를 쓴다."""
    from src.services.tweet_collector import CookieTweetCollector
    monkeypatch.setattr(tsp, "pjt_home_path", str(tmp_path))
    default_files = [put_stale_file(tmp_path / "data", user) for user in ("zerouser", "testuser")]
    work_dir = tmp_path / "work"
    stale = put_stale_file(work_dir, "zerouser")
    arrange_driver(main_env, {"testuser": [recent_article("testuser", 7)]})
    uploaded = []

    with patch.object(tsp.TweetScraper, "login_with_cookies", return_value=True), \
         patch('src.services.tweet_scrapper_post.gcs_upload_json.upload_local_file_to_gcs',
               side_effect=recording_upload(uploaded)):
        CookieTweetCollector().collect(TODAY_YMD, True, tweet_usernames=["zerouser", "testuser"],
                                       data_dir=str(work_dir))

    assert not stale.exists()
    assert os.listdir(work_dir) == ["testuser_posts.json"]
    assert [path for path, _ in uploaded] == [str(work_dir / "testuser_posts.json")]
    assert [post["id"] for post in json.loads(uploaded[0][1])["data"]] == ["7"]
    assert all(path.read_text(encoding="utf-8") == STALE_TEXT for path in default_files)


def test_main_saves_and_uploads_login_error_page_from_data_dir(main_env, tmp_path, monkeypatch):
    """main(data_dir=) 에서 로그인에 실패하면 화면 소스를 그 폴더에 저장하고 그 파일을 올린다."""
    monkeypatch.setattr(tsp, "pjt_home_path", str(tmp_path))
    work_dir = tmp_path / "work"
    main_env.page_source = "<html>logged out</html>"

    def failing_login(self):
        self.save_login_error_page()
        return False

    with patch.object(tsp.TweetScraper, "login_with_cookies", autospec=True, side_effect=failing_login), \
         patch('src.services.tweet_scrapper_post.gcs_upload_json.upload_local_file_to_gcs') as mock_upload:
        with pytest.raises(SystemExit):
            tsp.main(TODAY_YMD, posts_json_upload=True, tweet_username="u1", data_dir=str(work_dir))

    pages = os.listdir(work_dir)
    assert len(pages) == 1 and pages[0].startswith("login_error_page_")
    assert mock_upload.call_args.args[0] == str(work_dir / pages[0])
    assert not (tmp_path / "data").exists()


@patch('src.services.tweet_scrapper_post.time.sleep')
def test_cookie_posts_file_bytes_keep_legacy_format(mock_sleep, scraper, tmp_path):
    """쿠키 경로의 파일 바이트: {"data": [...]}, ensure_ascii=False, indent=4, 끝 줄바꿈 없음 (하류가 MD5 로 변경을 감지)."""
    text = "半導体の新工場 \U0001F680\n라피더스"
    scraper.set_target_date_range(*IN_RANGE)
    arrange_driver(scraper.driver, {
        "testuser": [make_scrape_article("testuser", 1, "2025-06-28T12:00:00.000Z", text)]})
    (tmp_path / "data").mkdir()

    assert scraper.scrape_user_post("testuser") == 1

    expected = {"data": [{"url": "https://x.com/testuser/status/1", "id": "1",
                          "created_at": "2025-06-28T12:00:00.000Z", "text": text, "image_urls": []}]}
    assert (tmp_path / "data" / "testuser_posts.json").read_bytes() == \
        json.dumps(expected, ensure_ascii=False, indent=4).encode("utf-8")


# ---------------------------------------------------------------------------
# 수집 보고: 성공하면 CollectReport 를 돌려주고, 중단하면 보고를 실은 CollectAborted(SystemExit 하위, code 1)를 올린다
# ---------------------------------------------------------------------------

MAIN_ERROR_LOG = "스크립트 실행 중 처리되지 않은 예외 발생"
LOGIN_ABORT_REASON = "쿠키 로그인에 실패해 수집을 시작하지 못했습니다"
CONSECUTIVE_REASON = "연속 3명의 게시글 수집이 실패했습니다"
LOGGED_IN_GUIDE = "로그인 상태는 정상이지만 수집을 중단합니다. X 화면 구조 변경이나 네트워크 문제를 확인해 주세요."
LOGGED_OUT_GUIDE = ("로그인 상태를 재확인한 결과 로그인이 풀려 있어 수집을 중단합니다. "
                    "쿠키가 만료됐을 수 있습니다. tweet_cookies.json 을 갱신해 주세요.")
RECHECK_FAILED_GUIDE = "로그인 상태를 재확인하지 못했지만 수집을 중단합니다."


def run_main(results: dict, login_state=True, **kwargs):
    """
    로그인은 성공, 계정별 결과(게시글 수 또는 예외)는 results 로 바꿔 main() 을 부른다 (브라우저·GCS 없음).
    :param login_state: 중단 전 로그인 재확인 결과 (예외면 재확인 자체가 실패)
    """
    check_kwargs = ({"side_effect": login_state} if isinstance(login_state, Exception)
                    else {"return_value": login_state})
    if "tweet_username" not in kwargs:
        kwargs.setdefault("tweet_usernames", list(results))
    with patch.object(tsp.TweetScraper, "login_with_cookies", return_value=True), \
         patch.object(tsp.TweetScraper, "scrape_user_post", side_effect=make_scrape_side_effect(results)), \
         patch.object(tsp.TweetScraper, "upload_posts_json_to_gcs"), \
         patch.object(tsp.TweetScraper, "is_logged_in", **check_kwargs):
        return tsp.main(TODAY_YMD, **kwargs)


def abort_main(*args, **kwargs):
    """run_main 이 CollectAborted 로 끝나는 것을 확인하고 보고를 돌려준다"""
    with pytest.raises(SystemExit) as exc_info:
        run_main(*args, **kwargs)
    return checked_abort_report(exc_info.value)


def checked_abort_report(exc) -> CollectReport:
    """중단 예외의 공통 조건을 확인하고 보고를 돌려준다"""
    assert isinstance(exc, CollectAborted)
    assert exc.code == 1
    report = exc.report
    assert isinstance(report, CollectReport)
    assert report.collector == "cookie"
    assert report.abort is not None
    assert str(exc) == report.abort.reason
    assert report.abort.reason and "\n" not in report.abort.reason and len(report.abort.reason) <= 200
    for failure in report.failed:
        assert failure.reason and "\n" not in failure.reason and len(failure.reason) <= 120
    return report


def summary_lines(caplog) -> list:
    return [r.getMessage() for r in caplog.records if r.getMessage().startswith("수집 결과:")]


# --- 정상 종료: CollectReport 반환 ---

def test_main_returns_report_when_all_users_succeed(main_env, caplog):
    """전원 성공: 실패·중단이 없고 게시글 합계가 '수집 결과:' 줄과 같다."""
    report = run_main({"u1": 2, "u2": 0, "u3": 5})

    assert isinstance(report, CollectReport)
    assert report == CollectReport(collector="cookie", targets=["u1", "u2", "u3"], succeeded=["u1", "u2", "u3"],
                                   total_posts=7)
    assert report.failed == [] and report.partial == [] and report.abort is None
    assert report.not_attempted == []
    assert summary_lines(caplog) == [
        f"수집 결과: 대상 3명, 성공 3명, 실패 0명 (실패한 사용자: 없음), 게시글 합계 {report.total_posts}건"]
    main_env.quit.assert_called_once()


def test_main_report_has_failed_account_and_logs_are_unchanged(main_env, caplog):
    """한 계정의 TimeoutException(): 보고에 그 계정과 사유가 담기고, 로그 줄과 정상 종료는 지금과 같다."""
    report = run_main({"u1": 3, "wallstengine": TimeoutException(), "u3": 1})

    assert report.failed == [AccountFailure("wallstengine", "TimeoutException")]
    assert report.failed_users == ["wallstengine"]
    assert report.succeeded == ["u1", "u3"]
    assert report.targets == ["u1", "wallstengine", "u3"]
    assert (report.total_posts, report.abort, report.not_attempted) == (4, None, [])
    assert messages(caplog, logging.ERROR) == [
        f"[wallstengine] 님의 게시글 수집 중 오류가 발생해 건너뜁니다. (연속 실패 1/3): {TimeoutException()}"]
    assert summary_lines(caplog) == [
        "수집 결과: 대상 3명, 성공 2명, 실패 1명 (실패한 사용자: wallstengine), 게시글 합계 4건"]


def test_scrape_target_users_still_returns_int_total_and_fills_scrape_report(scraper):
    """scrape_target_users 의 반환값은 그대로 게시글 합계(int)이고, 계정별 결과는 scrape_report 로 나간다."""
    assert TweetScraper().scrape_report is None
    results = {"u1": 2, "u2": TimeoutException(), "u3": 4}

    with patch.object(scraper, "scrape_user_post", side_effect=make_scrape_side_effect(results)):
        total = scraper.scrape_target_users(list(results), "20261115")

    assert type(total) is int and total == 6
    assert scraper.scrape_report == CollectReport(
        collector="cookie", targets=["u1", "u2", "u3"], succeeded=["u1", "u3"],
        failed=[AccountFailure("u2", "TimeoutException")], total_posts=6)


def test_scrape_target_users_starts_a_new_report_each_time(scraper):
    """같은 객체로 다시 수집하면 앞 수집의 보고(실패·중단)가 섞이지 않고, 받은 목록 객체를 그대로 쓰지 않는다."""
    targets = ["u1", "u2"]
    with patch.object(scraper, "is_logged_in", return_value=True):
        with patch.object(scraper, "scrape_user_post", side_effect=TimeoutException()):
            with pytest.raises(tsp.ScrapeAborted):
                scraper.scrape_target_users(targets, "20261115")
        first = scraper.scrape_report
        with patch.object(scraper, "scrape_user_post", return_value=1):
            assert scraper.scrape_target_users(targets, "20261115") == 2

    assert first.abort.kind == "all_failed" and first.failed_users == targets
    assert scraper.scrape_report is not first
    assert scraper.scrape_report == CollectReport(collector="cookie", targets=targets, succeeded=targets, total_posts=2)
    assert scraper.scrape_report.targets is not targets


@pytest.mark.parametrize("error, expected", [
    (ValueError("첫 줄\n둘째 줄\n셋째 줄"), "ValueError: 첫 줄"),
    (TimeoutException("profile timeout\nsecond line"), "TimeoutException: profile timeout"),
    (RuntimeError(), "RuntimeError"),
    (RuntimeError("가" * 300 + "\n둘째 줄"), "RuntimeError: " + "가" * 105 + "…"),
])
def test_account_failure_reason_is_class_and_first_line(main_env, error, expected):
    """계정 실패 사유는 '클래스 이름: 메시지 첫 줄' 한 줄이고 120자 이하다."""
    report = run_main({"u1": 1, "u2": error})

    assert report.failed == [AccountFailure("u2", expected)]
    assert len(report.failed[0].reason) <= 120 and "\n" not in report.failed[0].reason


# --- 목록 모드의 중단 (_abort_scraping) ---

@pytest.mark.parametrize("login_state, tag, kind, guide", [
    (True, "[수집 연속 실패]", "consecutive_failures", LOGGED_IN_GUIDE),
    (RuntimeError("browser is gone"), "[수집 연속 실패]", "consecutive_failures", RECHECK_FAILED_GUIDE),
    (False, "[쿠키 로그인 실패]", "logged_out", LOGGED_OUT_GUIDE),
])
def test_main_aborts_with_report_after_consecutive_failures(main_env, monkeypatch, caplog, login_state, tag, kind, guide):
    """연속 3명 실패: 그때까지의 성공·실패 계정과 남은 계정이 보고에 있고, 사유는 머리말을 뗀 지금의 문장이다."""
    monkeypatch.setattr(tsp, "MAX_CONSECUTIVE_SCRAPE_FAILURES", 3)
    results = {"u1": 2, "u2": TimeoutException(), "u3": 1, "u4": TimeoutException(), "u5": ValueError("bad\nmore"),
               "u6": TimeoutException("late"), "u7": 9, "u8": 9}

    report = abort_main(results, login_state=login_state)

    assert report.abort == CollectAbort(kind, f"{CONSECUTIVE_REASON}. {guide}")
    assert report.targets == list(results)
    assert report.succeeded == ["u1", "u3"]
    assert report.failed == [AccountFailure("u2", "TimeoutException"), AccountFailure("u4", "TimeoutException"),
                             AccountFailure("u5", "ValueError: bad"), AccountFailure("u6", "TimeoutException: late")]
    assert report.not_attempted == ["u7", "u8"]
    assert sorted(report.succeeded + report.failed_users + report.not_attempted) == sorted(report.targets)
    assert report.total_posts == 3
    main_env.quit.assert_called_once()

    errors = messages(caplog, logging.ERROR)
    assert f"{tag} {CONSECUTIVE_REASON}. {guide}" in errors
    assert errors[-1] == MAIN_ERROR_LOG
    assert [r for r in caplog.records if r.getMessage() == MAIN_ERROR_LOG][0].exc_info is not None
    assert summary_lines(caplog) == [
        "수집 결과: 대상 8명, 성공 2명, 실패 4명 (실패한 사용자: u2, u4, u5, u6), 게시글 합계 3건, 중단으로 미수집 2명"]


@pytest.mark.parametrize("results, tag, kind, reason", [
    ({"u1": TimeoutException(), "u2": TimeoutException()}, "[수집 전원 실패]", "all_failed",
     "대상 2명 전원의 게시글 수집이 실패했습니다"),
    ({"u1": TimeoutException()}, "[수집 전원 실패]", "all_failed", "대상 1명 전원의 게시글 수집이 실패했습니다"),
    ({"u1": 0, "u2": TimeoutException(), "u3": 0}, "[수집 게시글 0건]", "zero_posts",
     "대상 3명에서 수집된 게시글이 0건입니다"),
])
@pytest.mark.parametrize("logged_in", [True, False])
def test_main_aborts_with_report_when_all_failed_or_zero_posts(main_env, caplog, results, tag, kind, reason, logged_in):
    """전원 실패·게시글 0건도 종류와 사유가 보고에 담긴다. 재확인에서 로그인이 풀려 있으면 logged_out 이다."""
    report = abort_main(results, login_state=logged_in)

    guide = LOGGED_IN_GUIDE if logged_in else LOGGED_OUT_GUIDE
    assert report.abort == CollectAbort(kind if logged_in else "logged_out", f"{reason}. {guide}")
    assert report.succeeded == [user for user, result in results.items() if result == 0]
    assert report.failed_users == [user for user, result in results.items() if result != 0]
    assert report.not_attempted == [] and report.total_posts == 0
    assert f"{tag if logged_in else '[쿠키 로그인 실패]'} {reason}. {guide}" in messages(caplog, logging.ERROR)


def test_abort_scraping_raises_scrape_aborted_with_unchanged_message(scraper, caplog):
    """두 인자 호출(tweet_scrapper_history 가 씀)이 그대로 통하고, 문구는 ERROR 로그와 같으며 종류의 기본값은 unexpected 다."""
    with patch.object(scraper, "is_logged_in", return_value=True):
        with pytest.raises(Exception) as exc_info:
            scraper._abort_scraping("[수집 연속 실패]", "연속 3건의 유저·일자 수집이 실패했습니다")

    exc = exc_info.value
    assert type(exc) is tsp.ScrapeAborted and not isinstance(exc, SystemExit)
    assert str(exc) == f"[수집 연속 실패] 연속 3건의 유저·일자 수집이 실패했습니다. {LOGGED_IN_GUIDE}"
    assert (exc.kind, exc.detail) == ("unexpected", f"연속 3건의 유저·일자 수집이 실패했습니다. {LOGGED_IN_GUIDE}")
    assert messages(caplog, logging.ERROR) == [str(exc)]
    assert scraper.scrape_report is None      # 목록 수집을 시작하지 않았으면 채울 보고가 없다


def test_scrape_report_keeps_progress_when_scraping_aborts(scraper, monkeypatch):
    """scrape_target_users 가 예외로 끝나도 그때까지의 내용과 중단 사유가 scrape_report 에 남는다."""
    monkeypatch.setattr(tsp, "MAX_CONSECUTIVE_SCRAPE_FAILURES", 2)
    results = {"u1": 2, "u2": TimeoutException(), "u3": TimeoutException(), "u4": 1}

    with patch.object(scraper, "scrape_user_post", side_effect=make_scrape_side_effect(results)), \
         patch.object(scraper, "is_logged_in", return_value=False):
        with pytest.raises(tsp.ScrapeAborted) as exc_info:
            scraper.scrape_target_users(list(results), "20261115")

    report = scraper.scrape_report
    assert (report.succeeded, report.failed_users, report.not_attempted) == (["u1"], ["u2", "u3"], ["u4"])
    assert report.total_posts == 2
    assert report.abort == CollectAbort(exc_info.value.kind, exc_info.value.detail)
    assert report.abort.kind == "logged_out"


def test_main_keeps_progress_when_list_mode_ends_with_unexpected_error(main_env, caplog):
    """목록 수집 도중 계정 실패로 세지 않는 예외가 나면 unexpected 이고, 그때까지의 성공·실패 계정은 보고에 남는다."""
    results = {"u1": TimeoutException(), "u2": 2, "u3": 1}
    with patch.object(tsp.TweetScraper, "login_with_cookies", return_value=True), \
         patch.object(tsp.TweetScraper, "upload_login_error_page_to_gcs"), \
         patch.object(tsp.TweetScraper, "scrape_user_post", side_effect=make_scrape_side_effect(results)), \
         patch.object(tsp.TweetScraper, "upload_posts_json_to_gcs", side_effect=MemoryError("no memory\nmore")):
        with pytest.raises(SystemExit) as exc_info:
            tsp.main(TODAY_YMD, posts_json_upload=True, tweet_usernames=list(results))

    report = checked_abort_report(exc_info.value)
    assert report.abort == CollectAbort("unexpected", "MemoryError: no memory")
    assert (report.succeeded, report.failed_users, report.not_attempted) == (["u2"], ["u1"], ["u3"])
    assert report.total_posts == 2
    assert messages(caplog, logging.ERROR)[-1] == MAIN_ERROR_LOG


# --- 수집을 시작하기 전의 중단 ---

def assert_not_started(report: CollectReport, targets: list):
    """수집을 시작하기 전에 중단된 보고: 대상만 있고 성공·실패 계정은 비어 있다"""
    assert report.targets == targets
    assert report.succeeded == [] and report.failed == [] and report.total_posts == 0
    assert report.not_attempted == targets


@pytest.mark.parametrize("target, targets", [
    ({"tweet_usernames": ["u1", "u2"]}, ["u1", "u2"]),
    ({"tweet_username": "u9", "tweet_usernames": ["u1", "u2"]}, ["u9"]),
    ({}, tsp.TARGET_USERNAMES),
])
def test_main_login_failure_has_fixed_reason(main_env, target, targets):
    """login_with_cookies() 가 False: 종류는 login, 사유는 정해진 문구이고 예외 문구는 들어가지 않는다."""
    with patch.object(tsp.TweetScraper, "login_with_cookies", return_value=False):
        with pytest.raises(SystemExit) as exc_info:
            tsp.main(TODAY_YMD, **target)

    report = checked_abort_report(exc_info.value)
    assert report.abort == CollectAbort("login", LOGIN_ABORT_REASON)
    assert_not_started(report, targets)
    assert report.targets is not tsp.TARGET_USERNAMES
    main_env.quit.assert_called_once()


def test_main_login_failure_reason_has_no_cookie_value(main_env, tmp_path, monkeypatch, caplog):
    """실제 login_with_cookies 가 쿠키 값이 든 예외를 처리하고 False 를 돌려줘도, 보고에는 쿠키 값이 없다."""
    cookie_path = tmp_path / "tweet_cookies.json"
    cookie_path.write_text(json.dumps(make_fake_cookies(dt.datetime.now(dt.timezone.utc))), encoding="utf-8")
    monkeypatch.setattr(tsp, "COOKIE_FILE", str(cookie_path))
    main_env.add_cookie.side_effect = Exception(f"bad cookie {FAKE_AUTH_TOKEN_VALUE}")

    with patch('src.services.tweet_scrapper_post.time.sleep'):
        with pytest.raises(SystemExit) as exc_info:
            tsp.main(TODAY_YMD, tweet_usernames=["u1"])

    report = checked_abort_report(exc_info.value)
    assert report.abort == CollectAbort("login", LOGIN_ABORT_REASON)
    assert not any(value in repr(report) for value in FAKE_COOKIE_VALUES)
    assert len(messages(caplog, logging.CRITICAL)) == 1


@pytest.mark.parametrize("step", ["login_with_cookies", "upload_login_error_page_to_gcs"])
@pytest.mark.parametrize("target", [{"tweet_username": "u1"}, {"tweet_usernames": ["u1"]}])
def test_main_login_step_exception_reason_has_class_name_only(main_env, caplog, step, target):
    """로그인 단계에서 난 예외는 문구(쿠키 값이 섞일 수 있음)를 넣지 않고 클래스 이름만 적는다."""
    steps = {"login_with_cookies": {"return_value": True}, "upload_login_error_page_to_gcs": {}}
    steps[step] = {"side_effect": RuntimeError(f"cookie {FAKE_AUTH_TOKEN_VALUE} {FAKE_CT0_VALUE}")}
    with patch.object(tsp.TweetScraper, "login_with_cookies", **steps["login_with_cookies"]), \
         patch.object(tsp.TweetScraper, "upload_login_error_page_to_gcs", **steps["upload_login_error_page_to_gcs"]), \
         patch.object(tsp.TweetScraper, "scrape_user_post") as mock_scrape:
        with pytest.raises(SystemExit) as exc_info:
            tsp.main(TODAY_YMD, posts_json_upload=True, **target)

    report = checked_abort_report(exc_info.value)
    assert report.abort == CollectAbort("unexpected", "로그인 단계에서 예외가 발생했습니다 (RuntimeError)")
    assert not any(value in repr(report) for value in FAKE_COOKIE_VALUES)
    assert_not_started(report, ["u1"])
    mock_scrape.assert_not_called()
    assert messages(caplog, logging.ERROR) == [MAIN_ERROR_LOG]


@pytest.mark.parametrize("content, reason, log", [
    (None, "설정 파일(config.json)을 찾을 수 없습니다", "오류: 설정 파일({path})을 찾을 수 없습니다."),
    ({"TWEET_USERNAME": "fake-user"}, "설정 파일(config.json)에 필요한 키가 없습니다",
     "오류: {path}에 'TWEET_USERNAME' 또는 'TWEET_PASSWORD' 또는 'VERIFICATION_INFO' 키가 없습니다."),
])
def test_main_config_error_has_fixed_reason_without_path(tmp_path, monkeypatch, caplog, content, reason, log):
    """설정 파일이 없거나 키가 없으면 config 이고, 사유에 경로를 넣지 않는다. ERROR 로그는 지금의 한 줄 그대로다."""
    config_path = tmp_path / "fake_config.json"
    if content is not None:
        config_path.write_text(json.dumps(content), encoding="utf-8")
    monkeypatch.setattr(tsp, "CONFIG_FILE", str(config_path))

    with patch.object(tsp.TweetScraper, "set_webdriver") as mock_webdriver:
        with pytest.raises(SystemExit) as exc_info:
            tsp.main(TODAY_YMD, tweet_usernames=["u1", "u2"])

    report = checked_abort_report(exc_info.value)
    assert report.abort == CollectAbort("config", reason)
    assert_not_started(report, ["u1", "u2"])
    assert messages(caplog, logging.ERROR) == [log.format(path=config_path)]
    mock_webdriver.assert_not_called()


@pytest.mark.parametrize("error, reason", [
    (RuntimeError("chrome not found\nstacktrace"), "RuntimeError: chrome not found"),
    (OSError("가" * 500), "OSError: " + "가" * 190 + "…"),
])
def test_main_webdriver_error_is_unexpected_abort(main_env, monkeypatch, caplog, error, reason):
    """웹 드라이버 설정에서 예외가 나면 unexpected 이고, 사유는 예외 클래스와 문구 첫 줄(200자 이하)이다."""
    monkeypatch.setattr(tsp.TweetScraper, "set_webdriver", MagicMock(side_effect=error))

    with pytest.raises(SystemExit) as exc_info:
        tsp.main(TODAY_YMD, tweet_usernames=["u1", "u2"])

    report = checked_abort_report(exc_info.value)
    assert report.abort == CollectAbort("unexpected", reason)
    assert_not_started(report, ["u1", "u2"])
    assert messages(caplog, logging.ERROR) == [MAIN_ERROR_LOG]


@pytest.mark.parametrize("base_ymd, reason, errors", [
    ("2026-12-18", "ValueError: time data '2026-12-18' does not match format '%Y%m%d'", [MAIN_ERROR_LOG]),
    # 구간 시작이 끝보다 늦음: 문구 없는 Exception 이라 사유는 정해진 문구로 적는다 (폴백 수집기와 같은 문구)
    ("20200101", "수집 구간 시작이 끝보다 늦습니다", ["start_date > end_date ... ! plz check up end_date!!", MAIN_ERROR_LOG]),
])
def test_main_base_ymd_error_is_unexpected_abort(main_env, caplog, base_ymd, reason, errors):
    with pytest.raises(SystemExit) as exc_info:
        tsp.main(base_ymd, tweet_usernames=["u1", "u2"])

    report = checked_abort_report(exc_info.value)
    assert report.abort == CollectAbort("unexpected", reason)
    assert_not_started(report, ["u1", "u2"])
    assert messages(caplog, logging.ERROR) == errors
    main_env.quit.assert_not_called()


def test_main_without_user_list_still_exits_after_login(main_env, caplog):
    """tweet_usernames=None 은 지금처럼 로그인 뒤 수집 단계에서 실패한다 (시작할 때 예외가 그대로 새어 나가지 않음)."""
    report = abort_main({}, tweet_usernames=None)

    assert report.abort.kind == "unexpected" and report.abort.reason.startswith("TypeError")
    assert_not_started(report, [])
    assert messages(caplog, logging.ERROR) == [MAIN_ERROR_LOG]
    main_env.quit.assert_called_once()


# --- 단일 계정 모드 ---

@pytest.mark.parametrize("post_count, total_posts", [(3, 3), (0, 0), (None, 0), ("3", 0)])
def test_main_single_user_mode_returns_report_of_that_user(main_env, post_count, total_posts):
    """단일 계정 성공: 그 계정 하나를 대상으로 한 보고. 게시글 수가 정수가 아니면 0 으로 적는다."""
    report = run_main({"u1": post_count}, tweet_username="u1", tweet_usernames=["other"])

    assert report == CollectReport(collector="cookie", targets=["u1"], succeeded=["u1"], total_posts=total_posts)


@pytest.mark.parametrize("error, described", [
    (TimeoutException(), "TimeoutException"),
    (TimeoutException("profile timeout\nmore"), "TimeoutException: profile timeout"),
    (ValueError("가" * 300), "ValueError: " + "가" * 107 + "…"),
])
def test_main_single_user_mode_failure_report(main_env, caplog, error, described):
    """단일 계정 실패: single_user_failed. 그 계정의 실패 사유와 중단 사유가 모두 담긴다."""
    report = abort_main({"u1": error}, tweet_username="u1")

    assert report.targets == ["u1"] and report.succeeded == [] and report.total_posts == 0
    assert report.failed == [AccountFailure("u1", described)]
    assert report.abort == CollectAbort("single_user_failed", f"[u1] 님의 게시글 수집이 실패했습니다 ({described})")
    assert messages(caplog, logging.ERROR) == [MAIN_ERROR_LOG]
    main_env.quit.assert_called_once()


@pytest.mark.parametrize("target", [{"tweet_username": "u1"}, {"tweet_usernames": ["u1"]}])
def test_main_error_after_collection_is_not_account_failure(main_env, target):
    """수집을 마친 뒤(브라우저 종료) 난 예외는 계정 실패가 아니라 unexpected 이고, 수집한 계정은 성공으로 남는다."""
    main_env.quit.side_effect = [RuntimeError("quit failed"), None]

    report = abort_main({"u1": 2}, **target)

    assert report.abort == CollectAbort("unexpected", "RuntimeError: quit failed")
    assert (report.succeeded, report.failed, report.total_posts) == (["u1"], [], 2)


# --- 스크립트로 실행했을 때의 종료 코드 ---

@pytest.mark.parametrize("args, last_line", [
    ([], "을 찾을 수 없습니다."),                 # 설정 파일 오류 (except FileNotFoundError 경로)
    (["20200101"], "Exception"),                  # 구간 오류 (except Exception 경로. traceback 이 로그로 나감)
])
def test_script_exit_code_is_one_and_prints_nothing_new_when_aborted(tmp_path, args, last_line):
    """
    모듈을 스크립트로 실행해 중단되면 종료 코드가 1 이고, 표준 오류는 비어 있으며 표준 출력은 기존 로그로 끝난다.
    (scripts/run_all_tweet_batch.sh 가 이 종료 코드를 본다)
    실제 체크아웃에는 config.json 이 있을 수 있어 필요한 모듈만 임시 폴더에 복사해 실행한다. 두 경우 모두 브라우저를 띄우기 전에 끝난다.
    """
    services = tmp_path / "src" / "services"
    services.mkdir(parents=True)
    for name in ("tweet_scrapper_post.py", "tweet_collect_report.py", "gcs_upload_json.py"):
        shutil.copy(os.path.join(pjt_home_path, "src", "services", name), services / name)
    env = {key: value for key, value in os.environ.items() if key != "PYTHONPATH"}

    done = subprocess.run([sys.executable, str(services / "tweet_scrapper_post.py"), *args],
                          capture_output=True, text=True, timeout=120, env=env, cwd=tmp_path)

    assert done.returncode == 1
    assert done.stderr == ""
    assert done.stdout.rstrip().endswith(last_line)
    assert "CollectAborted" not in done.stdout
    assert "웹 드라이버를 설정합니다" not in done.stdout


# --- 수집 보고의 경계 (검증 단계에서 더함) ---

@pytest.mark.parametrize("results, total_posts", [({}, 0), ({"u1": 0}, 0)], ids=["empty_list", "one_target_zero_posts"])
def test_main_returns_report_without_abort_for_empty_list_and_single_zero_target(main_env, results, total_posts):
    """대상이 없거나 1명인데 0건이면 중단하지 않고 보고를 돌려준다."""
    report = run_main(results)

    assert report == CollectReport(collector="cookie", targets=list(results), succeeded=list(results),
                                   total_posts=total_posts)
    main_env.quit.assert_called_once()


def test_main_report_records_every_attempt_of_duplicated_targets(main_env):
    """계정이 겹친 대상 목록: 수집을 시도한 만큼 적고 게시글 합계도 시도한 만큼 더한다 (변경 전 '수집 결과:' 와 같은 셈)."""
    report = run_main({"a": 2, "b": TimeoutException()}, tweet_usernames=["a", "b", "a", "b"])

    assert report.targets == ["a", "b", "a", "b"]
    assert report.succeeded == ["a", "a"]
    assert report.failed_users == ["b", "b"]
    assert (report.total_posts, report.not_attempted, report.abort) == (4, [], None)


def test_main_duplicated_target_left_over_after_abort_is_not_listed_twice(main_env, monkeypatch):
    """중단 뒤에 남은 자리가 이미 시도한 계정뿐이면 not_attempted 는 비어 있다 (이름으로 빼는 정의)."""
    monkeypatch.setattr(tsp, "MAX_CONSECUTIVE_SCRAPE_FAILURES", 3)
    results = {user: TimeoutException() for user in ("a", "b", "c")}

    report = abort_main(results, tweet_usernames=["a", "b", "c", "a"])

    assert report.abort.kind == "consecutive_failures"
    assert report.failed_users == ["a", "b", "c"]
    assert report.succeeded == [] and report.not_attempted == []


def test_main_consecutive_abort_lists_add_up_to_targets_and_log_total(main_env, monkeypatch, caplog):
    """성공·실패·미수집을 이으면 대상 목록과 순서까지 같고, 게시글 합계는 '수집 결과:' 줄의 값과 같다."""
    monkeypatch.setattr(tsp, "MAX_CONSECUTIVE_SCRAPE_FAILURES", 3)
    results = {"u1": 4, "u2": 7, "u3": TimeoutException(), "u4": TimeoutException(), "u5": TimeoutException(),
               "u6": 1, "u7": 1}

    report = abort_main(results)

    assert report.succeeded + report.failed_users + report.not_attempted == report.targets == list(results)
    logged_total = int(re.search(r"게시글 합계 (\d+)건", summary_lines(caplog)[0]).group(1))
    assert report.total_posts == logged_total == 11


def test_main_login_exception_text_is_nowhere_in_the_report(main_env, caplog):
    """
    로그인 단계 예외의 문구(쿠키처럼 보이는 값)는 보고·str(예외)·repr 어디에도 없다.
    기존 ERROR 로그의 traceback 은 변경 전처럼 원래 예외를 그대로 담는다.
    """
    secret = "auth_token=SECRET-COOKIE-1234567890"
    with patch.object(tsp.TweetScraper, "login_with_cookies", side_effect=RuntimeError(f"add_cookie failed {secret}")):
        with pytest.raises(SystemExit) as exc_info:
            tsp.main(TODAY_YMD, tweet_usernames=["u1"])

    exc = exc_info.value
    report = checked_abort_report(exc)
    for text in (str(exc), repr(exc), repr(report), report.abort.reason, f"{type(exc).__name__}: {exc}"):
        assert "SECRET" not in text and "auth_token" not in text
    record = [r for r in caplog.records if r.getMessage() == MAIN_ERROR_LOG][0]
    assert secret in str(record.exc_info[1])


def test_main_raised_collect_aborted_passes_through_except_exception(main_env):
    """main 이 올린 중단은 except Exception 에 잡히지 않고 except SystemExit 에 잡힌다."""
    with patch.object(tsp.TweetScraper, "login_with_cookies", return_value=False):
        try:
            try:
                tsp.main(TODAY_YMD, tweet_usernames=["u1"])
            except Exception:   # noqa: BLE001 - 잡히지 않는 것을 확인한다
                pytest.fail("except Exception 이 중단 예외를 잡았다")
        except SystemExit as e:
            assert isinstance(e, CollectAborted) and e.code == 1
        else:
            pytest.fail("중단하지 않았다")


@pytest.mark.parametrize("results, quit_effect", [
    ({"u1": 2}, RuntimeError("quit failed")),                     # 정상 수집 뒤 종료가 계속 실패
    ({"u1": TimeoutException()}, RuntimeError("quit failed")),    # 중단 처리 중 종료가 실패
])
def test_main_browser_quit_error_in_error_path_escapes_as_before(main_env, results, quit_effect):
    """
    예외 처리 안의 driver.quit() 도 실패하면 그 예외가 그대로 나간다 (CollectAborted 가 아님).
    변경 전과 같은 끝나는 방식이며, 배치는 '수집 보고 없는 실패'로 다뤄야 한다.
    """
    main_env.quit.side_effect = quit_effect

    with pytest.raises(RuntimeError, match="quit failed"):
        run_main(results)


SELENIUM_STACK = ["#0 0x55d5 <unknown>", "#1 0x55d6 <unknown>"]


@pytest.mark.parametrize("error, expected", [
    (NoSuchElementException("no such element: primaryColumn", stacktrace=SELENIUM_STACK),
     "NoSuchElementException: no such element: primaryColumn"),
    (TimeoutException(stacktrace=SELENIUM_STACK), "TimeoutException"),
])
def test_main_selenium_reason_has_no_stacktrace_or_support_text(main_env, monkeypatch, error, expected):
    """Selenium 예외의 계정 사유와 (드라이버 설정의) 중단 사유에 Stacktrace·문서 안내가 섞이지 않는다."""
    assert run_main({"u1": 1, "u2": error}).failed == [AccountFailure("u2", expected)]

    monkeypatch.setattr(tsp.TweetScraper, "set_webdriver", MagicMock(side_effect=error))
    with pytest.raises(SystemExit) as exc_info:
        tsp.main(TODAY_YMD, tweet_usernames=["u1"])

    assert checked_abort_report(exc_info.value).abort == CollectAbort("unexpected", expected)


# ---------------------------------------------------------------------------
# 프로필·긴 글 재시도와 수집 보고: scrape_user_post 를 바꾸지 않고 main() 목록 모드를 가짜 드라이버로 돌린다
# ---------------------------------------------------------------------------

def attach_fake_on_main(monkeypatch, install) -> list:
    """
    main() 이 만드는 수집기에 install(scraper) 로 가짜 드라이버 대역을 달고, 쿠키 로그인은 성공으로 둔다.
    main_env 와 함께 쓴다. 돌려주는 목록에는 main() 을 부른 뒤 대역이 담긴다.
    """
    set_webdriver = tsp.TweetScraper.set_webdriver
    fakes = []

    def set_webdriver_with_fake(self):
        set_webdriver(self)
        fakes.append(install(self))
    monkeypatch.setattr(tsp.TweetScraper, "set_webdriver", set_webdriver_with_fake)
    monkeypatch.setattr(tsp.TweetScraper, "login_with_cookies", lambda self: True)
    return fakes


class FakeAccountTabs(FakeLongPostTabs):
    """FakeLongPostTabs 에 계정별 타임라인을 더한 대역. 원래 창에서는 마지막으로 연 프로필의 게시글 목록을 돌려준다."""

    def __init__(self, scraper, bodies, articles_by_user):
        super().__init__(scraper, bodies)
        self.articles_by_user = articles_by_user
        self.profile_user = None

    def _get(self, url):
        super()._get(url)
        if not self.in_tab:
            self.profile_user = url.rsplit("/", 1)[-1]

    def _find_elements(self, by, xpath):
        if self.in_tab or xpath != PROFILE_ARTICLE_XPATH:
            return []
        return self.articles_by_user.get(self.profile_user, [])


def recent_long_article(user, status_id):
    """main() 의 수집 구간 안에 드는 긴 글(Show more) 가짜 article"""
    created_at = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    return make_scrape_article(user, status_id, created_at, f"preview {status_id}", long_post=True)


def saved_posts_by_user(data_dir) -> dict:
    """data_dir 에 저장된 수집 파일의 {계정: [게시글 id]}"""
    return {path.name.removesuffix("_posts.json"): saved_ids(path) for path in data_dir.glob("*_posts.json")}


def test_main_report_counts_account_opened_by_profile_retry_as_succeeded(main_env, no_sleep, tmp_path, monkeypatch):
    """프로필이 한 번 시간 초과된 뒤 재시도로 열린 계정은 보고의 성공에만 들어간다."""
    (tmp_path / "data").mkdir()
    articles = {user: [recent_article(user, n)] for n, user in enumerate(["u1", "slow", "u3"], start=1)}
    fakes = attach_fake_on_main(
        monkeypatch, lambda scraper: FakeProfiles(scraper, {"slow": [TimeoutException(), None]}, articles))

    with patch.object(tsp.TweetScraper, "is_logged_in") as mock_check:
        report = tsp.main(TODAY_YMD, tweet_usernames=list(articles), data_dir=str(tmp_path / "data"))

    assert fakes[0].opened == ["u1", "slow", "slow", "u3"]
    assert report.succeeded == ["u1", "slow", "u3"]
    assert report.failed == []
    assert (report.total_posts, report.abort, report.not_attempted) == (3, None, [])
    assert saved_posts_by_user(tmp_path / "data") == {"u1": ["1"], "slow": ["2"], "u3": ["3"]}
    mock_check.assert_not_called()


def test_main_report_lists_account_failing_both_profile_tries_once(main_env, no_sleep, tmp_path, monkeypatch, caplog):
    """프로필이 두 번 다 시간 초과된 계정은 보고의 실패에 한 번만 들어가고, 뒤의 계정은 계속 수집한다."""
    (tmp_path / "data").mkdir()
    fakes = attach_fake_on_main(
        monkeypatch, lambda scraper: FakeProfiles(scraper, {"dead": [TimeoutException(), TimeoutException()]},
                                                  {"u1": [recent_article("u1", 1)], "u3": [recent_article("u3", 3)]}))

    with patch.object(tsp.TweetScraper, "is_logged_in") as mock_check:
        report = tsp.main(TODAY_YMD, tweet_usernames=["u1", "dead", "u3"], data_dir=str(tmp_path / "data"))

    assert fakes[0].opened == ["u1", "dead", "dead", "u3"]
    assert report.failed == [AccountFailure("dead", "TimeoutException")]
    assert report.succeeded == ["u1", "u3"]
    assert (report.total_posts, report.abort, report.not_attempted) == (2, None, [])
    assert saved_posts_by_user(tmp_path / "data") == {"u1": ["1"], "u3": ["3"]}
    assert summary_lines(caplog) == [
        "수집 결과: 대상 3명, 성공 2명, 실패 1명 (실패한 사용자: dead), 게시글 합계 2건"]
    mock_check.assert_not_called()


def test_main_report_total_counts_only_saved_posts_when_long_post_fails(main_env, no_sleep, tmp_path, monkeypatch,
                                                                        caplog):
    """긴 글 본문을 끝내 읽지 못한 글이 있는 계정도 성공이고, 보고의 게시글 합계는 저장한 글 수와 같다."""
    (tmp_path / "data").mkdir()
    articles = {
        "mix": [recent_article("mix", 1), recent_long_article("mix", 2), recent_long_article("mix", 3)],
        "only_failed": [recent_long_article("only_failed", 4)],
    }
    bodies = {2: [TIMED_OUT, TIMED_OUT], 3: [TIMED_OUT, "full text 3"], 4: [TIMED_OUT, TIMED_OUT]}
    fakes = attach_fake_on_main(monkeypatch, lambda scraper: FakeAccountTabs(scraper, bodies, articles))

    with patch.object(tsp.TweetScraper, "is_logged_in") as mock_check:
        report = tsp.main(TODAY_YMD, tweet_usernames=list(articles), data_dir=str(tmp_path / "data"))

    assert fakes[0].opened_ids == ["2", "2", "3", "3", "4", "4"]
    saved = saved_posts_by_user(tmp_path / "data")
    assert saved == {"mix": ["1", "3"]}
    assert report.total_posts == sum(len(ids) for ids in saved.values()) == 2
    assert report.succeeded == ["mix", "only_failed"]
    assert report.failed == [] and report.abort is None
    assert all_messages(caplog, "긴 글 결과:") == [
        "긴 글 결과: 긴 글 3건, 시간 초과 5번, 재시도로 읽음 1건, 본문 실패 2건"]
    mock_check.assert_not_called()


@pytest.mark.parametrize("post_ids, opened_ids", [
    ({"u1": [1, 2], "u2": [3]}, [1, 2, 3]),
    # 본문 실패 한도(5건)에 닿은 뒤의 글은 새 탭을 열지 않고 본문 실패가 된다
    ({"u1": [1, 2, 3, 4], "u2": [5, 6, 7, 8]}, [1, 2, 3, 4, 5]),
])
def test_main_aborts_as_zero_posts_when_every_long_post_failed(main_env, no_sleep, tmp_path, monkeypatch, caplog,
                                                               post_ids, opened_ids):
    """읽은 글이 모두 본문 실패면 게시글 0건으로 중단하고, 보고에는 두 계정이 성공으로 남는다."""
    (tmp_path / "data").mkdir()
    articles = {user: [recent_long_article(user, n) for n in ids] for user, ids in post_ids.items()}
    bodies = {n: [TIMED_OUT, TIMED_OUT] for n in opened_ids}
    fakes = attach_fake_on_main(monkeypatch, lambda scraper: FakeAccountTabs(scraper, bodies, articles))

    with patch.object(tsp.TweetScraper, "is_logged_in", return_value=True) as mock_check:
        with pytest.raises(CollectAborted) as exc_info:
            tsp.main(TODAY_YMD, tweet_usernames=list(articles), data_dir=str(tmp_path / "data"))

    report = checked_abort_report(exc_info.value)
    reason = f"대상 2명에서 수집된 게시글이 0건입니다. {LOGGED_IN_GUIDE}"
    assert report.abort == CollectAbort(tsp.ABORT_ZERO_POSTS, reason)
    assert report.succeeded == ["u1", "u2"]
    assert report.failed == [] and report.not_attempted == []
    assert report.total_posts == 0
    assert saved_posts_by_user(tmp_path / "data") == {}
    assert fakes[0].opened_ids == [str(n) for n in opened_ids for _ in range(2)]
    assert [m for m in messages(caplog, logging.ERROR) if m.startswith("[수집")] == [f"[수집 게시글 0건] {reason}"]
    mock_check.assert_called_once()
    main_env.quit.assert_called_once()
