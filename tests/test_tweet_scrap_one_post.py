import os
import site
import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from selenium.common.exceptions import NoSuchElementException, TimeoutException

src_path = os.path.dirname(__file__)
pjt_home_path = os.path.abspath(os.path.join(src_path, os.pardir))
site.addsitedir(pjt_home_path)

from src.services import tweet_scrap_one_post

URL_A = "https://x.com/user1/status/1"
URL_B = "https://x.com/user2/status/2"
URL_C = "https://x.com/user1/status/3"
CREATED_AT = "2026-12-29T01:02:03.000Z"


@pytest.fixture
def one_post_env(tmp_path, monkeypatch):
    """main() 을 임시 폴더와 대역 드라이버로 돌리는 환경. texts 는 글 주소 -> 본문이고, 없는 주소는 본문 대기가 시간 초과된다."""
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    texts = {}
    driver = MagicMock()
    driver.current_window_handle = "main-window"
    driver.find_element.return_value.get_attribute.return_value = CREATED_AT

    def until(condition):
        post_url = driver.get.call_args.args[0]
        if post_url not in texts:
            raise TimeoutException()
        return SimpleNamespace(text=texts[post_url])

    def set_webdriver(self):
        self.driver = driver
        self.wait = MagicMock()
        self.wait.until.side_effect = until

    monkeypatch.setattr(tweet_scrap_one_post, "pjt_home_path", str(tmp_path))
    monkeypatch.setattr(tweet_scrap_one_post.TweetScrapOnePost, "set_webdriver", set_webdriver)
    monkeypatch.setattr(tweet_scrap_one_post.time, "sleep", lambda seconds: None)

    def run(post_urls):
        (data_dir / "manual_post_urls.json").write_text(json.dumps(post_urls), encoding="utf-8")
        tweet_scrap_one_post.main()
        return (data_dir / "tweet_agg_one_posts.json").read_text(encoding="utf-8")

    return SimpleNamespace(run=run, texts=texts, driver=driver)


def _post(post_url, text):
    return {"url": post_url, "id": post_url.split("/")[-1], "created_at": CREATED_AT, "text": text}


def test_timed_out_post_is_left_out_of_result(one_post_env, caplog):
    """본문 대기가 시간 초과된 글은 결과에 없고(실패 문구도 저장하지 않음) WARNING 이 남는다. 나머지 글은 전과 같이 저장한다."""
    env = one_post_env
    env.texts.update({URL_A: "첫 글 본문", URL_C: "셋째 글 본문"})
    caplog.set_level("INFO")

    raw = env.run([URL_A, URL_B, URL_C])

    assert json.loads(raw) == {"data": [_post(URL_A, "첫 글 본문"), _post(URL_C, "셋째 글 본문")]}
    assert "ft timeout" not in raw and URL_B not in raw
    warnings = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    assert warnings == [f"[본문 시간 초과] 저장하지 않습니다: {URL_B}"]
    # 시간 초과된 글도 탭을 닫고 원래 창으로 돌아오며, 다시 열지 않는다
    assert [call.args[0] for call in env.driver.get.call_args_list] == [URL_A, URL_B, URL_C]
    assert env.driver.close.call_count == 3
    assert [call.args[0] for call in env.driver.switch_to.window.call_args_list] == ["main-window"] * 3


def test_other_exception_closes_tab_and_propagates(one_post_env):
    """시간 초과가 아닌 예외는 빠진 글로 처리하지 않고 전과 같이 올린다. 탭은 닫고 원래 창으로 돌아온다."""
    env = one_post_env
    env.texts[URL_A] = "본문"
    env.driver.find_element.side_effect = NoSuchElementException("no time")

    with pytest.raises(NoSuchElementException):
        env.run([URL_A])

    env.driver.close.assert_called_once_with()
    env.driver.switch_to.window.assert_called_once_with("main-window")


def test_all_posts_timed_out_writes_empty_result(one_post_env):
    """모든 글이 시간 초과되면 결과 파일의 글 목록이 빈다."""
    assert json.loads(one_post_env.run([URL_A, URL_B])) == {"data": []}
