"""
src/services/tweet_scrapper_history.py 단위 테스트

기대값은 doc/plans/DEV_PLAN_TWEET_SCRAPPER_HISTORY_20261211.md (5장, 8장)와 구현 지시서의 확정 동작에서 가져온다.
X(Selenium)와 GCS 에는 접속하지 않는다. 수집기·저장소는 가짜 객체를 주입하고, 파일은 tmp_path 에만 쓴다.
"""
import os
import re
import site
import json
import signal
import logging
import datetime as dt
from urllib.parse import urlparse, parse_qs
from unittest.mock import MagicMock, PropertyMock, patch

import pytest
from google.api_core.exceptions import PreconditionFailed
from google.cloud import storage as gcs_storage
from selenium.webdriver.common.by import By
from selenium.common.exceptions import TimeoutException, NoSuchElementException, StaleElementReferenceException

src_path = os.path.dirname(__file__)
pjt_home_path = os.path.abspath(os.path.join(src_path, os.pardir))
site.addsitedir(pjt_home_path)

from src.services import tweet_scrapper_history as hist
from src.services import tweet_scrapper_post as tsp

# autouse 픽스처가 hist.SearchCollector 를 막으므로, 수집기 자체를 테스트할 때 쓸 원본을 미리 잡아 둔다.
RealSearchCollector = hist.SearchCollector

USER = "kakashiii111"
FIXED_NOW = dt.datetime(2026, 12, 11, 5, 0, 0, tzinfo=dt.timezone.utc)
FIXED_NOW_STR = "2026-12-11T05:00:00Z"
REPO_DATA_DIR = os.path.join(pjt_home_path, "data")
LOGIN_URL = "https://x.com/i/flow/login"
SEARCH_URL = "https://x.com/search?q=x&src=typed_query&f=live"


# ------------------------------------------------------------------ 안전장치


def snapshot_tree(path):
    result = set()
    for root, _dirs, files in os.walk(path):
        for name in files:
            full = os.path.join(root, name)
            stat = os.stat(full)
            result.add((full, stat.st_size, stat.st_mtime_ns))
    return result


@pytest.fixture(autouse=True)
def isolate(tmp_path, monkeypatch):
    """실제 X·GCS·Chrome·긴 대기·저장소 data/ 폴더 쓰기를 막는다."""
    before = snapshot_tree(REPO_DATA_DIR)
    forbidden = []

    def forbid(name):
        def _raise(*args, **kwargs):
            forbidden.append(name)
            raise RuntimeError(f"테스트에서 {name} 을(를) 호출하면 안 된다")
        return _raise

    monkeypatch.setattr(hist, "WORK_DIR", str(tmp_path / "default_work"))
    monkeypatch.setattr(hist, "utc_now", lambda: FIXED_NOW)
    monkeypatch.setattr(hist, "create_store", forbid("create_store"))
    monkeypatch.setattr(hist, "SearchCollector", forbid("SearchCollector()"))
    monkeypatch.setattr(tsp.TweetScraper, "set_webdriver", forbid("TweetScraper.set_webdriver"))
    monkeypatch.setattr(hist.gcs_download_json, "download_gcs_to_local", forbid("download_gcs_to_local"))

    long_sleeps = []

    def fake_sleep(seconds):
        if seconds and seconds > 0:
            long_sleeps.append(seconds)
    monkeypatch.setattr(hist.time, "sleep", fake_sleep)

    yield

    assert forbidden == []
    assert long_sleeps == [], "실제 time.sleep 이 0 초보다 길게 호출되었다 (sleep 주입 누락)"
    assert snapshot_tree(REPO_DATA_DIR) == before, "저장소 data/ 아래에 파일이 생기거나 바뀌었다"


# ------------------------------------------------------------------ 테스트 도우미


def dates_n(n, start="20261101"):
    base = dt.datetime.strptime(start, "%Y%m%d").date()
    return [(base + dt.timedelta(days=i)).strftime("%Y%m%d") for i in range(n)]


def make_post(user, ymd, n=1, text=None, created_at=None):
    day = f"{ymd[:4]}-{ymd[4:6]}-{ymd[6:]}"
    return {
        "url": f"https://x.com/{user}/status/{ymd}{n:02d}",
        "id": f"{ymd}{n:02d}",
        "created_at": created_at or f"{day}T12:{n:02d}:00.000Z",
        "text": text if text is not None else f"본문 {ymd} {n}",
        "image_urls": [],
    }


def ok_result(user, ymd, n=1):
    return hist.CollectResult(hist.STATUS_OK, posts=[make_post(user, ymd, i) for i in range(1, n + 1)])


def err_result(detail="fail"):
    return hist.CollectResult(hist.STATUS_ERROR, detail=detail)


BAD = object()  # 형식이 깨진 GCS 파일


class FakeCollector:
    """SearchCollector 와 같은 인터페이스의 가짜. results: (user, ymd) 또는 ymd -> 결과/예외/함수/결과 목록"""

    def __init__(self, results=None, default=None, events=None, start_ok=True, start_exc=None, abort_exc=None):
        self.results = results or {}
        self.default = default
        self.events = events if events is not None else []
        self.start_ok = start_ok
        self.start_exc = start_exc
        self.abort_exc = abort_exc
        self.calls = []
        self.started = 0
        self.closed = 0
        self.aborts = []

    def start(self):
        self.started += 1
        self.events.append("start")
        if self.start_exc:
            raise self.start_exc
        return self.start_ok

    def collect_day(self, user, ymd, include_replies=False):
        self.calls.append((user, ymd, include_replies))
        self.events.append("collect")
        res = self.results.get((user, ymd), self.results.get(ymd, self.default))
        if isinstance(res, list):
            res = res.pop(0)
        if callable(res):
            res = res(user, ymd, include_replies)
        if isinstance(res, BaseException):
            raise res
        return res if res is not None else ok_result(user, ymd)

    def abort(self, tag, reason):
        self.aborts.append((tag, reason))
        self.events.append("abort")
        if self.abort_exc:
            raise self.abort_exc

    def close(self):
        self.closed += 1
        self.events.append("close")

    @property
    def collected(self):
        return [(u, d) for u, d, _ in self.calls]


class FakeStore:
    """GcsHistoryStore 와 같은 인터페이스의 메모리 저장소"""

    def __init__(self, files=None, events=None, cookies_ok=True):
        self.files = dict(files or {})      # (ymd, user) -> (posts, generation) 또는 BAD
        self.events = events if events is not None else []
        self.cookies_ok = cookies_ok
        self.cookie_calls = 0
        self.read_errors = {}               # (ymd, user) -> 예외
        self.upload_exc = None              # 모든 업로드에 던질 예외
        self.upload_exc_for = {}            # ymd -> 예외
        self.uploads = []                   # dict(ymd, user, content, if_generation_match)
        self.next_generation = 500

    def download_cookies(self):
        self.cookie_calls += 1
        self.events.append("cookies")
        return self.cookies_ok

    def read_posts(self, ymd, user):
        self.events.append("read")
        if (ymd, user) in self.read_errors:
            raise self.read_errors[(ymd, user)]
        entry = self.files.get((ymd, user))
        if entry is None:
            return None
        if entry is BAD:
            raise hist.PostsFormatError("깨진 파일")
        posts, generation = entry
        return hist.GcsPostsFile(posts=json.loads(json.dumps(posts)), generation=generation)

    def upload_posts(self, ymd, user, content, if_generation_match):
        self.events.append("upload")
        self.uploads.append({"ymd": ymd, "user": user, "content": content,
                             "if_generation_match": if_generation_match})
        exc = self.upload_exc_for.get(ymd, self.upload_exc)
        if exc is not None:
            raise exc
        entry = self.files.get((ymd, user))
        current = 0 if entry is None or entry is BAD else entry[1]
        if current != if_generation_match:
            raise hist.ConcurrentModificationError("generation 불일치")
        self.next_generation += 1
        self.files[(ymd, user)] = (json.loads(content.decode("utf-8"))["data"], self.next_generation)
        return f"gs://fake/news_data/{ymd}/{user}_posts.json"

    def uploaded_posts(self, index=-1):
        return json.loads(self.uploads[index]["content"].decode("utf-8"))["data"]


class Env:
    def __init__(self, tmp_path):
        self.work_dir = str(tmp_path / "work")
        self.sleeps = []
        self.uniform_args = []
        self.events = []

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.events.append("sleep")

    def uniform(self, low, high):
        self.uniform_args.append((low, high))
        return low

    def collector(self, **kwargs):
        return FakeCollector(events=self.events, **kwargs)

    def store(self, **kwargs):
        return FakeStore(events=self.events, **kwargs)

    def run(self, collector, store, users=(USER,), dates=None, **kwargs):
        kwargs.setdefault("sleep", self.sleep)
        kwargs.setdefault("uniform", self.uniform)
        kwargs.setdefault("now", lambda: FIXED_NOW)
        kwargs.setdefault("work_dir", self.work_dir)
        return hist.run_history(list(users), list(dates if dates is not None else dates_n(3)),
                                collector, store, **kwargs)

    def local_path(self, ymd, user=USER):
        return os.path.join(self.work_dir, ymd, f"{user}_posts.json")

    def state_file(self, user=USER):
        return os.path.join(self.work_dir, "state", f"{user}.json")

    def state(self, user=USER):
        with open(self.state_file(user), encoding="utf-8") as f:
            return json.load(f)

    def entries(self, user=USER):
        return self.state(user)["dates"]

    def write_state(self, entries, user=USER):
        os.makedirs(os.path.dirname(self.state_file(user)), exist_ok=True)
        with open(self.state_file(user), "w", encoding="utf-8") as f:
            json.dump({"user": user, "dates": entries}, f)

    def write_local(self, ymd, posts, user=USER):
        path = self.local_path(ymd, user)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"data": posts}, f, ensure_ascii=False, indent=4)


@pytest.fixture
def env(tmp_path):
    return Env(tmp_path)


# ------------------------------------------------------------------ 1. 인자 검증


BAD_ARGV = {
    "유저 지정 누락": ["--start-ymd", "20261201", "--end-ymd", "20261203"],
    "usernames 와 user-list 동시": ["--usernames", "a", "--user-list", "1st",
                                  "--start-ymd", "20261201", "--end-ymd", "20261203"],
    "시작일 > 종료일": ["--usernames", "a", "--start-ymd", "20261205", "--end-ymd", "20261203"],
    "7자리 일자": ["--usernames", "a", "--start-ymd", "2026120", "--end-ymd", "20261203"],
    "9자리 일자": ["--usernames", "a", "--start-ymd", "20261201", "--end-ymd", "202612031"],
    "없는 일자(13월)": ["--usernames", "a", "--start-ymd", "20261301", "--end-ymd", "20261302"],
    "없는 일자(2월 30일)": ["--usernames", "a", "--start-ymd", "20260228", "--end-ymd", "20260230"],
    "숫자가 아닌 일자": ["--usernames", "a", "--start-ymd", "2026-12-01", "--end-ymd", "20261203"],
    "UTC 오늘": ["--usernames", "a", "--start-ymd", "20261210", "--end-ymd", "20261211"],
    "UTC 내일": ["--usernames", "a", "--start-ymd", "20261210", "--end-ymd", "20261212"],
    "먼 미래": ["--usernames", "a", "--start-ymd", "20271201", "--end-ymd", "20271203"],
    "아이디에 공백": ["--usernames", "bad name", "--start-ymd", "20261201", "--end-ymd", "20261203"],
    "아이디에 @": ["--usernames", "@abc", "--start-ymd", "20261201", "--end-ymd", "20261203"],
    "아이디 16자": ["--usernames", "a" * 16, "--start-ymd", "20261201", "--end-ymd", "20261203"],
    "아이디에 경로 문자": ["--usernames", "../x", "--start-ymd", "20261201", "--end-ymd", "20261203"],
    "빈 아이디": ["--usernames", "", "--start-ymd", "20261201", "--end-ymd", "20261203"],
    "쉼표만": ["--usernames", ",,", "--start-ymd", "20261201", "--end-ymd", "20261203"],
    "알 수 없는 user-list": ["--user-list", "3rd", "--start-ymd", "20261201", "--end-ymd", "20261203"],
    "시작일 누락": ["--usernames", "a", "--end-ymd", "20261203"],
    "delay-min > delay-max": ["--usernames", "a", "--start-ymd", "20261201", "--end-ymd", "20261203",
                              "--delay-min", "9", "--delay-max", "1"],
    "delay 음수": ["--usernames", "a", "--start-ymd", "20261201", "--end-ymd", "20261203",
                 "--delay-min", "-1", "--delay-max", "1"],
    "max-minutes 0": ["--usernames", "a", "--start-ymd", "20261201", "--end-ymd", "20261203",
                      "--max-minutes", "0"],
}


@pytest.mark.parametrize("argv", list(BAD_ARGV.values()), ids=list(BAD_ARGV.keys()))
def test_main_rejects_bad_args_without_touching_collector_or_store(env, argv):
    collector, store = env.collector(), env.store()
    assert hist.main(argv, collector=collector, store=store) != 0
    assert collector.calls == [] and collector.started == 0 and collector.closed == 0
    assert store.cookie_calls == 0 and store.uploads == [] and env.events == []
    assert not os.path.exists(hist.WORK_DIR)


def test_main_help_returns_zero_without_calls(env, capsys):
    collector, store = env.collector(), env.store()
    assert hist.main(["--help"], collector=collector, store=store) == 0
    assert env.events == []
    assert "--start-ymd" in capsys.readouterr().out


def test_main_accepts_yesterday_as_last_allowed_end_date(env):
    collector, store = env.collector(), env.store()
    argv = ["--usernames", USER, "--start-ymd", "20261210", "--end-ymd", "20261210",
            "--delay-min", "0", "--delay-max", "0"]
    assert hist.main(argv, collector=collector, store=store) == 0
    assert collector.collected == [(USER, "20261210")]


def test_main_uses_utc_now_for_today(env, monkeypatch):
    """UTC 오늘은 utc_now() 기준이다. 시각을 하루 뒤로 옮기면 어제까지였던 허용 범위도 하루 뒤로 간다."""
    monkeypatch.setattr(hist, "utc_now", lambda: dt.datetime(2026, 12, 12, 0, 0, 0, tzinfo=dt.timezone.utc))
    collector, store = env.collector(), env.store()
    rejected = ["--usernames", USER, "--start-ymd", "20261211", "--end-ymd", "20261212"]
    assert hist.main(rejected, collector=collector, store=store) != 0
    assert collector.calls == []
    accepted = ["--usernames", USER, "--start-ymd", "20261211", "--end-ymd", "20261211"]
    assert hist.main(accepted, collector=collector, store=store) == 0
    assert collector.collected == [(USER, "20261211")]


def test_build_dates_inclusive_ascending_across_month_and_year():
    assert hist.build_dates("20261230", "20270102", dt.date(2027, 1, 5)) == \
        ["20261230", "20261231", "20270101", "20270102"]
    assert hist.build_dates("20261201", "20261201", dt.date(2026, 12, 11)) == ["20261201"]


# ------------------------------------------------------------------ 2. 유저 목록


def run_main(env, argv_extra, collector=None, store=None):
    collector = collector or env.collector()
    store = store or env.store()
    code = hist.main(argv_extra + ["--start-ymd", "20261210", "--end-ymd", "20261210",
                                   "--delay-min", "0", "--delay-max", "0"],
                     collector=collector, store=store)
    return code, collector, store


def test_user_list_1st_follows_target_usernames(env):
    code, collector, _ = run_main(env, ["--user-list", "1st"])
    assert code == 0
    assert [u for u, _ in collector.collected] == list(tsp.TARGET_USERNAMES)


def test_user_list_2nd_follows_target_usernames_2nd(env):
    code, collector, _ = run_main(env, ["--user-list", "2nd"])
    assert code == 0
    assert [u for u, _ in collector.collected] == list(tsp.TARGET_USERNAMES_2ND)


def test_user_list_all_dedups_and_keeps_order(env, monkeypatch):
    monkeypatch.setattr(tsp, "TARGET_USERNAMES", ["a", "b", "c"])
    monkeypatch.setattr(tsp, "TARGET_USERNAMES_2ND", ["c", "d", "a", "e"])
    code, collector, _ = run_main(env, ["--user-list", "all"])
    assert code == 0
    assert [u for u, _ in collector.collected] == ["a", "b", "c", "d", "e"]


def test_user_list_all_with_real_lists_is_1st_then_2nd(env):
    users = hist.resolve_usernames(user_list="all")
    expected = list(dict.fromkeys(list(tsp.TARGET_USERNAMES) + list(tsp.TARGET_USERNAMES_2ND)))
    assert users == expected


def test_usernames_dedup_keep_order_and_strip(env):
    code, collector, _ = run_main(env, ["--usernames", " zed, alpha ,zed,,Mid,alpha"])
    assert code == 0
    assert [u for u, _ in collector.collected] == ["zed", "alpha", "Mid"]


# ------------------------------------------------------------------ 3. 검색 URL


def query_of(url):
    return parse_qs(urlparse(url).query)


def test_search_url_basic_fields():
    url = hist.build_search_url("kakashiii111", "20261101")
    parsed = urlparse(url)
    assert (parsed.scheme, parsed.netloc, parsed.path) == ("https", "x.com", "/search")
    q = query_of(url)
    assert q["q"] == ["from:kakashiii111 since:2026-11-01 until:2026-11-02 -filter:replies"]
    assert q["f"] == ["live"]


def test_search_url_query_is_percent_encoded():
    url = hist.build_search_url("kakashiii111", "20261101")
    raw_query = url.split("?", 1)[1]
    assert " " not in raw_query and ":" not in raw_query
    assert "from%3Akakashiii111" in raw_query
    assert "%20" in raw_query or "+" in raw_query


def test_search_url_include_replies_has_no_replies_filter():
    url = hist.build_search_url("kakashiii111", "20261101", include_replies=True)
    q = query_of(url)
    assert q["q"] == ["from:kakashiii111 since:2026-11-01 until:2026-11-02"]
    assert "filter" not in url
    assert q["f"] == ["live"]


@pytest.mark.parametrize("ymd,since,until", [
    ("20261130", "2026-11-30", "2026-12-01"),   # 월말
    ("20261231", "2026-12-31", "2027-01-01"),   # 연말
    ("20240228", "2024-02-28", "2024-02-29"),   # 윤년
    ("20240229", "2024-02-29", "2024-03-01"),
    ("20250228", "2025-02-28", "2025-03-01"),   # 평년
])
def test_search_url_until_is_next_day(ymd, since, until):
    q = query_of(hist.build_search_url("u", ymd))["q"][0]
    assert f"since:{since} until:{until}" in q


# ------------------------------------------------------------------ SearchCollector 용 가짜 화면


def make_article(ident, kind="ok", user="u", ymd="20261201", url=None):
    """가짜 게시글 요소(dict). kind: ok(구간 안), oor(구간 밖), err(읽기 오류)"""
    day = f"{ymd[:4]}-{ymd[4:6]}-{ymd[6:]}"
    url = url if url is not None else f"https://x.com/{user}/status/{ident}"
    return {"url": url, "kind": kind,
            "post": {"url": url, "id": str(ident), "created_at": f"{day}T01:00:00.000Z",
                     "text": f"t{ident}", "image_urls": []}}


def url_of(ident, user="u"):
    return f"https://x.com/{user}/status/{ident}"


def unreadable_article(url=None):
    """url 을 읽지 못하는 게시글 요소 (href 가 None 이거나 빈 값)"""
    return {"url": url, "kind": "ok", "post": {}}


def article_url(article):
    """dict 가짜 요소용 read_post_url"""
    return article.get("url")


class ExtractFake:
    """TweetScraper.extract_post_data 대용. 호출한 url 을 calls 에 남긴다.
    outcomes: url -> 그 url 을 읽을 때마다 쓸 종류 목록(ok/oor/err/longfail). 다 쓰면 요소의 kind 를 쓴다.
    longfail(긴 글 본문 실패)은 실제 extract_post_data 처럼 url 을 처리 집합에 넣어, 다시 읽으면 duplicate 가 된다."""

    def __init__(self, outcomes=None):
        self.outcomes = {url: list(kinds) for url, kinds in (outcomes or {}).items()}
        self.calls = []

    def __call__(self, article, processed):
        url = article["url"]
        self.calls.append(url)
        pending = self.outcomes.get(url)
        kind = pending.pop(0) if pending else article["kind"]
        if kind == "err":
            return tsp.POST_STATUS_ERROR, None
        if url in processed:
            return tsp.POST_STATUS_DUPLICATE, None
        if kind == "oor":
            return tsp.POST_STATUS_OUT_OF_RANGE, None
        if kind == "notext":
            return tsp.POST_STATUS_NO_TEXT, None
        if kind == "longfail":
            processed.add(url)
            return tsp.POST_STATUS_LONG_TEXT_FAILED, None
        return tsp.POST_STATUS_OK, dict(article["post"])


def make_scraper(pages, empty_state=False, wait_timeout=False, url=SEARCH_URL, login_after_scroll=False,
                 outcomes=None):
    """MagicMock driver. pages: 화면별 article 목록(다 쓰면 [] 반복) 또는 page_index -> 목록 함수"""
    s = MagicMock()
    state = {"page": 0, "login": False}
    type(s.driver).current_url = PropertyMock(side_effect=lambda: LOGIN_URL if state["login"] else url)
    if wait_timeout:
        s.wait.until.side_effect = TimeoutException()

    def find_elements(by, xpath):
        if xpath == hist.SEARCH_ARTICLE_XPATH:
            index = state["page"]
            state["page"] += 1
            if callable(pages):
                return pages(index)
            return pages[index] if index < len(pages) else []
        if xpath == hist.SEARCH_EMPTY_STATE_XPATH:
            return [MagicMock()] if empty_state else []
        raise AssertionError(f"예상하지 못한 XPath: {xpath}")
    s.driver.find_elements.side_effect = find_elements

    def execute_script(*args, **kwargs):
        if login_after_scroll:
            state["login"] = True
    s.driver.execute_script.side_effect = execute_script

    s._extract = ExtractFake(outcomes)
    s.extract_post_data.side_effect = s._extract
    s._state = state
    return s


def make_collector(scraper, read_post_url=article_url, **kwargs):
    """read_post_url=None 이면 SearchCollector 의 기본값(read_article_url)을 쓴다"""
    return RealSearchCollector(scraper=scraper, sleep=lambda s: None, uniform=lambda a, b: a,
                               read_post_url=read_post_url, **kwargs)


# ------------------------------------------------------------------ 3. 검색 URL (collect_day)


def test_collect_day_opens_expected_search_url_and_sets_date_range():
    scraper = make_scraper([[make_article(1, user="kakashiii111")]])
    result = make_collector(scraper).collect_day("kakashiii111", "20261130")
    assert result.status == hist.STATUS_OK
    url = scraper.driver.get.call_args[0][0]
    assert query_of(url)["q"] == ["from:kakashiii111 since:2026-11-30 until:2026-12-01 -filter:replies"]
    scraper.set_target_date_range.assert_called_once_with(
        dt.datetime(2026, 11, 30, 0, 0, 0, tzinfo=dt.timezone.utc),
        dt.datetime(2026, 11, 30, 23, 59, 59, 999999, tzinfo=dt.timezone.utc))


def test_collect_day_include_replies_url_has_no_replies_filter():
    scraper = make_scraper([[make_article(1)]])
    make_collector(scraper).collect_day("u", "20261201", include_replies=True)
    assert "filter" not in scraper.driver.get.call_args[0][0]


# ------------------------------------------------------------------ 4. 일자 구간과 필터


def test_day_range_values():
    start, end = hist.day_range("20261101")
    assert start == dt.datetime(2026, 11, 1, 0, 0, 0, tzinfo=dt.timezone.utc)
    assert end == dt.datetime(2026, 11, 1, 23, 59, 59, 999999, tzinfo=dt.timezone.utc)


@pytest.mark.parametrize("created_at,kept", [
    ("2026-11-01T00:00:00.000Z", True),     # 시작 경계 포함
    ("2026-11-01T23:59:59.000Z", True),
    ("2026-11-01T23:59:59.999Z", True),     # 끝 경계 포함
    ("2026-11-01T23:59:59.999999Z", True),  # 구간 끝(다음 날 00:00:00 - 1마이크로초) 정확히 포함
    ("2026-11-02T00:00:00.000001Z", False),
    ("2026-11-02T00:00:00.000Z", False),    # 다음 날 00:00:00 제외
    ("2026-10-31T23:59:59.999Z", False),    # 전날 마지막
    ("2026-11-02T08:00:00+09:00", True),    # KST 로는 11-02 이지만 UTC 로는 11-01 23:00
    ("2026-11-01T01:00:00+09:00", False),   # UTC 로는 10-31 16:00
])
def test_filter_posts_for_day_boundaries(created_at, kept):
    post = {"url": "https://x.com/u/status/1", "created_at": created_at}
    kept_posts, dropped = hist.filter_posts_for_day([post], "20261101")
    assert (kept_posts == [post]) is kept
    assert (dropped == [post]) is (not kept)


@pytest.mark.parametrize("created_at", ["not-a-date", "", None, 12345, "2026-13-45T00:00:00Z"])
def test_filter_posts_for_day_drops_unparseable_time(created_at):
    post = {"url": "https://x.com/u/status/1", "created_at": created_at}
    kept, dropped = hist.filter_posts_for_day([post], "20261101")
    assert kept == [] and dropped == [post]


def test_filter_posts_for_day_drops_post_without_created_at_and_keeps_order():
    a, b, c = (make_post("u", "20261101", n) for n in (1, 2, 3))
    no_time = {"url": "https://x.com/u/status/9", "text": "x"}
    kept, dropped = hist.filter_posts_for_day([a, no_time, b, c], "20261101")
    assert kept == [a, b, c] and dropped == [no_time]


def test_run_history_saves_only_in_day_posts(env):
    ymd = "20261101"
    posts = [
        make_post(USER, ymd, 1, created_at="2026-11-01T00:00:00.000Z"),
        make_post(USER, ymd, 2, created_at="2026-11-01T23:59:59.999Z"),
        make_post(USER, ymd, 3, created_at="2026-11-02T00:00:00.000Z"),
        make_post(USER, ymd, 4, created_at="garbage"),
    ]
    collector = env.collector(default=hist.CollectResult(hist.STATUS_OK, posts=posts))
    env.run(collector, env.store(), dates=[ymd])
    with open(env.local_path(ymd), encoding="utf-8") as f:
        saved = json.load(f)["data"]
    assert [p["id"] for p in saved] == [posts[0]["id"], posts[1]["id"]]
    assert env.entries()[ymd]["posts"] == 2


def test_run_history_all_posts_out_of_day_becomes_empty_without_file(env):
    ymd = "20261101"
    posts = [make_post(USER, ymd, 1, created_at="2026-11-02T00:00:00.000Z")]
    collector = env.collector(default=hist.CollectResult(hist.STATUS_OK, posts=posts))
    store = env.store()
    env.run(collector, store, dates=[ymd], execute=True)
    assert env.entries()[ymd]["status"] == "empty"
    assert not os.path.exists(env.local_path(ymd))
    assert store.uploads == []


def real_scraper():
    with patch("src.services.tweet_scrapper_post.ChromeDriverManager"), \
            patch("src.services.tweet_scrapper_post.webdriver.Chrome"):
        scraper = tsp.TweetScraper()
    scraper.driver = MagicMock()
    scraper.wait = MagicMock()
    scraper.driver.current_url = SEARCH_URL
    return scraper


def real_article(user, ident, created_at, long_post=False):
    """실제 TweetScraper.extract_post_data / read_article_url 이 읽는 MagicMock 게시글 요소"""
    link = MagicMock()
    link.get_attribute.return_value = f"https://x.com/{user}/status/{ident}"
    time_el = MagicMock()
    time_el.get_attribute.return_value = created_at
    link.find_element.return_value = time_el
    text_el = MagicMock()
    text_el.text = f"t{ident}"
    art = MagicMock()

    def find_element(by, xpath):
        if ".//a[time]" in xpath:
            return link
        if "tweetText" in xpath:
            return text_el
        if "Show more" in xpath and long_post:
            return MagicMock()
        raise NoSuchElementException()
    art.find_element.side_effect = find_element
    art.find_elements.return_value = []
    return art


def set_pages(scraper, pages):
    pages = list(pages)

    def find_elements(by, xpath):
        if xpath == hist.SEARCH_ARTICLE_XPATH:
            return pages.pop(0) if pages else []
        return []
    scraper.driver.find_elements.side_effect = find_elements


def test_collect_day_with_real_tweet_scraper_applies_day_boundaries():
    """실제 TweetScraper.extract_post_data 의 구간 판정이 collect_day 가 지정한 구간과 맞물리는지 확인"""
    scraper = real_scraper()
    articles = [real_article("u", 1, "2026-10-31T23:59:59.999Z"), real_article("u", 2, "2026-11-01T00:00:00.000Z"),
                real_article("u", 3, "2026-11-01T23:59:59.000Z"), real_article("u", 4, "2026-11-01T23:59:59.999Z"),
                real_article("u", 5, "2026-11-02T00:00:00.000Z"), real_article("u", 6, "not-a-time")]
    set_pages(scraper, [articles])

    result = make_collector(scraper, read_post_url=None).collect_day("u", "20261101")
    assert result.status == hist.STATUS_OK
    assert [p["id"] for p in result.posts] == ["2", "3", "4"]
    assert result.out_of_range == 3


# ------------------------------------------------------------------ 5. 스크롤 종료
#
# 새 사양: 화면을 읽을 때마다 상태(OK·구간 밖·다른 유저·읽기 오류)와 관계없이 처음 보는 url 이 하나라도 있으면
# "새 게시글 있음". 처음 보는 url 이 하나도 없는 화면이 2번 연속이면 끝. 한도(30회)에 닿으면 incomplete.


def run_scroll(pages, max_scrolls=None, user="u", outcomes=None, max_read_attempts=None, read_post_url=article_url):
    """scroll_and_collect 를 가짜 화면으로 실행한다. :return: (ScrollResult, 스크롤 횟수, ExtractFake)"""
    state = {"page": 0}
    scrolls = []
    extract = ExtractFake(outcomes)

    def find_articles():
        index = state["page"]
        state["page"] += 1
        return pages(index) if callable(pages) else (pages[index] if index < len(pages) else [])

    result = hist.scroll_and_collect(find_articles, extract, lambda: scrolls.append(1), read_post_url, user,
                                     max_scrolls=max_scrolls, max_read_attempts=max_read_attempts)
    return result, len(scrolls), extract


def ids(result):
    return [p["id"] for p in result.posts]


def test_scroll_stops_after_two_consecutive_screens_without_unseen_urls():
    result, scroll_count, _ = run_scroll([[make_article(1), make_article(2)], [make_article(3)], [], []])
    assert ids(result) == ["1", "2", "3"]
    assert result.reached_limit is False
    assert result.scrolls == scroll_count == 3


def test_scroll_screens_with_only_already_seen_urls_end_the_scroll():
    pages = [[make_article(1), make_article(2)], [make_article(3)], [make_article(1), make_article(2)],
             [make_article(3)], [make_article(4)]]
    result, scroll_count, extract = run_scroll(pages)
    assert ids(result) == ["1", "2", "3"]        # 5번째 화면(4번)은 읽지 않는다
    assert scroll_count == 3 and result.reached_limit is False
    assert extract.calls == [url_of(1), url_of(2), url_of(3)]


def test_scroll_single_screen_without_unseen_urls_does_not_stop_if_new_posts_follow():
    result, _, _ = run_scroll([[make_article(1)], [], [make_article(2)], [], []])
    assert ids(result) == ["1", "2"]
    assert result.reached_limit is False


def test_scroll_seen_url_screen_between_new_screens_resets_the_streak():
    result, _, _ = run_scroll([[make_article(1)], [make_article(1)], [make_article(2)], [make_article(2)], []])
    assert ids(result) == ["1", "2"]


def test_scroll_keeps_reading_through_many_out_of_range_screens_until_in_range_posts_appear():
    """핵심 회귀: 구간 밖 글만 있는 화면이 3번 이어진 뒤 구간 안 글이 나와도 끝까지 읽어 모두 수집한다."""
    pages = [[make_article(11, "oor")], [make_article(12, "oor")], [make_article(13, "oor")],
             [make_article(4), make_article(5)], [make_article(6)], [], []]
    result, scroll_count, _ = run_scroll(pages)
    assert ids(result) == ["4", "5", "6"]
    assert result.out_of_range == 3 and result.reached_limit is False
    assert scroll_count == 6


def test_scroll_out_of_range_only_screens_count_as_new_posts():
    pages = [[make_article(i, "oor")] for i in range(1, 7)] + [[make_article(7)], [], []]
    result, _, _ = run_scroll(pages)
    assert ids(result) == ["7"] and result.out_of_range == 6


def test_scroll_stops_when_only_seen_out_of_range_urls_repeat():
    pages = [[make_article(1, "oor")], [make_article(1, "oor")], [make_article(1, "oor")], [make_article(2)]]
    result, _, extract = run_scroll(pages)
    assert result.posts == [] and result.out_of_range == 1
    assert extract.calls == [url_of(1)]          # 본 url 은 다시 읽지 않는다


def test_scroll_does_not_reread_seen_urls():
    pages = [[make_article(1), make_article(2)], [make_article(2), make_article(1), make_article(3)], [], []]
    result, _, extract = run_scroll(pages)
    assert ids(result) == ["1", "2", "3"]
    assert extract.calls == [url_of(1), url_of(2), url_of(3)]


def test_scroll_same_url_twice_in_one_screen_is_read_once():
    result, _, extract = run_scroll([[make_article(1), make_article(1)], [], []])
    assert ids(result) == ["1"] and extract.calls == [url_of(1)]


def test_scroll_other_users_urls_are_skipped_without_extract_but_count_as_new():
    others = [make_article(i, user="someone_else") for i in (21, 22, 23)]
    pages = [[others[0]], [others[1]], [others[2]], [make_article(4)], [], []]
    result, _, extract = run_scroll(pages)
    assert ids(result) == ["4"]
    assert extract.calls == [url_of(4)]                       # 다른 유저 url 에는 extract 를 부르지 않는다
    assert result.other_user_urls == [url_of(i, "someone_else") for i in (21, 22, 23)]
    assert result.other_users == 3


def test_scroll_author_match_is_case_insensitive():
    result, _, extract = run_scroll([[make_article(1, user="KakaShiii111")], [], []], user="kakashiii111")
    assert ids(result) == ["1"] and result.other_users == 0
    assert extract.calls == [url_of(1, "KakaShiii111")]
    result, _, _ = run_scroll([[make_article(1, user="kakashiii111")], [], []], user="KAKASHIII111")
    assert ids(result) == ["1"]


@pytest.mark.parametrize("weird_url", ["https://x.com/i/ads/123", "https://x.com/u", "not a url", "https://x.com/u/likes/1"])
def test_scroll_url_whose_author_cannot_be_read_is_skipped_like_other_users(weird_url):
    result, _, extract = run_scroll([[make_article(1, url=weird_url)], [], []])
    assert result.posts == [] and extract.calls == []
    assert result.other_user_urls == [weird_url]


def test_scroll_other_user_urls_are_listed_once_even_if_seen_again():
    other = make_article(9, user="someone_else")
    result, _, extract = run_scroll([[other], [other], [make_article(1)], [], []])
    assert result.other_user_urls == [other["url"]] and extract.calls == [url_of(1)]


def test_scroll_other_users_screens_only_count_as_new_once_then_end():
    other = make_article(9, user="someone_else")
    result, scroll_count, _ = run_scroll([[other], [other], [other], [make_article(1)]])
    assert result.posts == [] and scroll_count == 2


def test_scroll_collects_other_users_posts_when_policy_flag_is_on(monkeypatch):
    monkeypatch.setattr(hist, "COLLECT_OTHER_USERS_POSTS", True)
    other = make_article(9, user="someone_else")
    result, _, extract = run_scroll([[other, make_article(1)], [], []])
    assert ids(result) == ["9", "1"] and result.other_users == 0
    assert extract.calls == [other["url"], url_of(1)]


@pytest.mark.parametrize("bad_url", [None, ""])
def test_scroll_unreadable_url_elements_are_read_errors_and_not_new(bad_url):
    pages = [[unreadable_article(bad_url)], [unreadable_article(bad_url), unreadable_article(bad_url)], [make_article(1)]]
    result, scroll_count, extract = run_scroll(pages)
    # url 을 읽지 못한 화면은 새 게시글이 없는 화면이라 2번 연속이면 끝난다 (3번째 화면은 읽지 않음)
    assert result.posts == [] and extract.calls == []
    assert result.read_errors == 3 and scroll_count == 1


def test_scroll_screen_with_unreadable_element_and_new_url_still_counts_as_new():
    pages = [[unreadable_article()], [unreadable_article(), make_article(1)], [unreadable_article()],
             [unreadable_article()], [make_article(2)]]
    result, scroll_count, _ = run_scroll(pages)
    # 화면 2 는 새 url 이 있어 연속 횟수가 0 으로 돌아가고, 화면 3·4 가 연속으로 새 url 이 없어 끝난다
    assert ids(result) == ["1"] and scroll_count == 3 and result.read_errors == 4


def test_scroll_stale_or_missing_link_elements_are_unreadable():
    """실제 read_article_url 을 쓰는 경우: 요소 없음·stale 은 url 없음으로 처리된다"""
    missing, stale = MagicMock(), MagicMock()
    missing.find_element.side_effect = NoSuchElementException()
    stale.find_element.side_effect = StaleElementReferenceException()
    result, _, extract = run_scroll([[missing, stale], []], read_post_url=hist.read_article_url)
    assert result.posts == [] and result.read_errors == 2 and extract.calls == []


def test_scroll_unseen_error_urls_count_as_new_and_remain_read_errors():
    pages = [[make_article(1, "err")], [make_article(2, "err")], [make_article(3, "err")], [], []]
    result, scroll_count, _ = run_scroll(pages)
    assert result.posts == [] and result.read_errors == 3
    assert scroll_count == 4 and result.reached_limit is False


# --- 읽기 오류 재시도 ---


def test_scroll_retries_error_url_when_it_appears_again_and_collects_it():
    pages = [[make_article(1)], [make_article(1)], [make_article(2)], [], []]
    result, _, extract = run_scroll(pages, outcomes={url_of(1): ["err", "ok"]})
    assert ids(result) == ["1", "2"] and result.read_errors == 0
    assert extract.calls == [url_of(1), url_of(1), url_of(2)]


def test_scroll_retry_success_after_two_errors_on_third_attempt():
    pages = [[make_article(1)], [make_article(1)], [make_article(2)], [make_article(1)], [], []]
    result, _, extract = run_scroll(pages, outcomes={url_of(1): ["err", "err", "ok"]})
    assert ids(result) == ["2", "1"] and result.read_errors == 0
    assert extract.calls.count(url_of(1)) == 3


def test_scroll_retry_is_not_counted_as_new_post():
    """재시도만 있는 화면이 2번 연속이면 끝난다 (뒤에 새 게시글이 있어도 읽지 않는다)"""
    pages = [[make_article(1)], [make_article(1)], [make_article(1)], [make_article(2)]]
    result, scroll_count, extract = run_scroll(pages, outcomes={url_of(1): ["err", "err", "err"]})
    assert result.posts == [] and scroll_count == 2 and extract.calls == [url_of(1)] * 3
    assert result.read_errors == 1


def test_scroll_does_not_call_extract_a_fourth_time_for_an_always_failing_url():
    assert hist.POST_READ_MAX_ATTEMPTS == 3
    pages = [[make_article(1)], [make_article(1)], [make_article(2)], [make_article(1)], [make_article(1)], [make_article(1)]]
    result, _, extract = run_scroll(pages, outcomes={url_of(1): ["err"] * 10})
    assert extract.calls.count(url_of(1)) == 3
    assert ids(result) == ["2"] and result.read_errors == 1


def test_scroll_custom_max_read_attempts():
    pages = [[make_article(1)], [make_article(1)], [make_article(2)], [make_article(1)], []]
    result, _, extract = run_scroll(pages, outcomes={url_of(1): ["err"] * 10}, max_read_attempts=1)
    assert extract.calls.count(url_of(1)) == 1


def test_scroll_retried_url_that_becomes_out_of_range_is_not_a_read_error():
    pages = [[make_article(1)], [make_article(1)], [], []]
    result, _, _ = run_scroll(pages, outcomes={url_of(1): ["err", "oor"]})
    assert result.posts == [] and result.read_errors == 0 and result.out_of_range == 1


def test_scroll_no_text_post_is_skipped_not_a_read_error_and_counts_as_new():
    """본문 없는 게시글은 건너뛴다. 읽기 오류가 아니고 새 게시글로 세며 다시 읽지 않는다."""
    pages = [[make_article(1, "notext")], [make_article(1, "notext"), make_article(2)], [], []]
    result, scroll_count, extract = run_scroll(pages)
    assert ids(result) == ["2"] and result.read_errors == 0
    assert extract.calls == [url_of(1), url_of(2)]


def test_judge_status_day_with_only_no_text_post_is_empty_not_error():
    """그날 글이 본문 없는 게시글뿐이면 읽기 오류가 없으므로 empty 다."""
    pages = [[make_article(1, "notext")], [], []]
    result, _, _ = run_scroll(pages)
    assert hist.judge_collect_status(len(result.posts), result.read_errors, result.reached_limit) == hist.STATUS_EMPTY


def test_scroll_read_errors_is_unreadable_elements_plus_urls_still_failing():
    pages = [[unreadable_article(), make_article(1)], [unreadable_article(), make_article(1)],
             [unreadable_article(), make_article(1)], [make_article(1)]]
    result, _, _ = run_scroll(pages, outcomes={url_of(1): ["err"] * 10})
    # 화면 3 까지 읽고 끝난다. 읽지 못한 요소 3개 + 끝까지 ERROR 인 url 1건
    assert result.read_errors == 4


def test_scroll_retry_success_removes_the_read_error():
    pages = [[unreadable_article(), make_article(1)], [make_article(1)], [], []]
    result, _, _ = run_scroll(pages, outcomes={url_of(1): ["err", "ok"]})
    assert ids(result) == ["1"] and result.read_errors == 1     # 읽지 못한 요소 1개만 남는다


# --- 긴 글 본문 실패 (다시 읽지 않는 읽기 오류) ---


def test_scroll_long_text_failed_url_is_a_read_error_and_not_read_again():
    """끝내 읽지 못한 긴 글은 다음 화면에 다시 보여도 다시 읽지 않고, 읽기 오류로 한 번만 센다. 새 게시글로는 센다."""
    pages = [[make_article(1, "longfail")], [make_article(1, "longfail")], [make_article(1, "longfail"), make_article(2)],
             [make_article(1, "longfail")], []]
    result, scroll_count, extract = run_scroll(pages)
    assert ids(result) == ["2"]
    assert extract.calls == [url_of(1), url_of(2)]
    assert result.read_errors == 1 and result.long_text_failed == 1
    assert scroll_count == 4 and result.reached_limit is False


def test_scroll_error_url_that_becomes_long_text_failed_is_one_read_error():
    """읽기 오류였다가 다시 읽어 긴 글 본문 실패가 된 url 은 두 번 세지 않고, 그 뒤로는 다시 읽지 않는다."""
    pages = [[make_article(1)], [make_article(1)], [make_article(2)], [make_article(1)], []]
    result, _, extract = run_scroll(pages, outcomes={url_of(1): ["err", "longfail"]})
    assert ids(result) == ["2"]
    assert extract.calls == [url_of(1), url_of(1), url_of(2)]
    assert result.read_errors == 1 and result.long_text_failed == 1


def test_scroll_read_errors_adds_up_all_kinds():
    """읽기 오류 = 읽지 못한 요소 + 끝까지 ERROR 인 url + 긴 글 본문 실패 url"""
    pages = [[unreadable_article(), make_article(1, "err"), make_article(2, "longfail"), make_article(3, "longfail"),
              make_article(4)], [], []]
    result, _, _ = run_scroll(pages)
    assert ids(result) == ["4"]
    assert result.read_errors == 4 and result.long_text_failed == 2


def test_scroll_without_long_text_failure_has_zero_long_text_failed():
    pages = [[unreadable_article(), make_article(1, "err"), make_article(2, "oor"), make_article(3, "notext"),
              make_article(4), make_article(5, user="someone_else")], [], []]
    result, _, _ = run_scroll(pages)
    assert result.read_errors == 2 and result.long_text_failed == 0
    assert hist.ScrollResult().long_text_failed == 0


# --- 한도 ---


def test_scroll_reaches_limit_when_new_posts_keep_coming():
    assert hist.SEARCH_MAX_SCROLLS == 30
    result, scroll_count, _ = run_scroll(lambda i: [make_article(i)])
    assert result.reached_limit is True
    assert result.scrolls == scroll_count == 30


def test_scroll_reaches_limit_when_only_out_of_range_posts_keep_coming():
    result, scroll_count, _ = run_scroll(lambda i: [make_article(i, "oor")])
    assert result.reached_limit is True and scroll_count == 30 and result.posts == []


def test_scroll_custom_limit():
    result, scroll_count, _ = run_scroll(lambda i: [make_article(i)], max_scrolls=3)
    assert result.reached_limit is True and scroll_count == 3 and len(result.posts) == 4


def test_collect_day_reports_incomplete_at_scroll_limit():
    scraper = make_scraper(lambda i: [make_article(i)])
    result = make_collector(scraper, max_scrolls=3).collect_day("u", "20261201")
    assert result.status == hist.STATUS_INCOMPLETE
    assert result.scrolls == 3 and result.detail


def test_collect_day_default_scroll_limit_is_thirty():
    scraper = make_scraper(lambda i: [make_article(i)])
    result = make_collector(scraper).collect_day("u", "20261201")
    assert result.status == hist.STATUS_INCOMPLETE and result.scrolls == 30
    assert scraper.driver.execute_script.call_count == 30


def test_collect_day_screen_with_only_seen_urls_ends_scrolling():
    pages = [[make_article(1), make_article(2)], [make_article(1), make_article(2)], [make_article(2)]]
    scraper = make_scraper(pages)
    result = make_collector(scraper).collect_day("u", "20261201")
    assert result.status == hist.STATUS_OK and len(result.posts) == 2
    assert scraper.driver.execute_script.call_count == 2
    assert scraper._extract.calls == [url_of(1), url_of(2)]


def test_collect_day_collects_everything_after_out_of_range_only_screens():
    pages = [[make_article(11, "oor")], [make_article(12, "oor")], [make_article(13, "oor")],
             [make_article(4), make_article(5)], [make_article(6)], []]
    scraper = make_scraper(pages)
    result = make_collector(scraper).collect_day("u", "20261201")
    assert result.status == hist.STATUS_OK
    assert ids(result) == ["4", "5", "6"] and result.out_of_range == 3


def test_collect_day_does_not_call_extract_for_other_users_and_reports_counts(caplog):
    pages = [[make_article(1, user="rt_user"), make_article(2)], [make_article(3, "oor"), make_article(4, user="x")], [], []]
    scraper = make_scraper(pages)
    with caplog.at_level("INFO"):
        result = make_collector(scraper).collect_day("u", "20261201")
    assert result.status == hist.STATUS_OK and ids(result) == ["2"]
    assert scraper._extract.calls == [url_of(2), url_of(3)]
    assert (result.out_of_range, result.other_users, result.read_errors) == (1, 2, 0)
    assert "구간 밖 1건, 다른 유저 2건" in caplog.text


def test_collect_day_only_other_users_posts_is_empty():
    scraper = make_scraper([[make_article(1, user="rt_user")], [make_article(2, user="rt2")], []])
    result = make_collector(scraper).collect_day("u", "20261201")
    assert result.status == hist.STATUS_EMPTY and result.other_users == 2 and scraper._extract.calls == []


def test_collect_day_retries_read_error_and_collects():
    scraper = make_scraper([[make_article(1)], [make_article(1)], []], outcomes={url_of(1): ["err", "ok"]})
    result = make_collector(scraper).collect_day("u", "20261201")
    assert result.status == hist.STATUS_OK and ids(result) == ["1"] and result.read_errors == 0


def test_collect_day_other_users_long_post_does_not_open_new_tab():
    """실제 TweetScraper.extract_post_data 를 쓰면, 다른 유저의 '더 보기' 글에서 새 탭을 열지 않는다"""
    scraper = real_scraper()
    pages = [[real_article("rt_user", 1, "2026-11-01T10:00:00.000Z", long_post=True),
              real_article("u", 2, "2026-11-01T09:00:00.000Z")], [], []]
    set_pages(scraper, pages)
    result = make_collector(scraper, read_post_url=None).collect_day("u", "20261101")
    assert result.status == hist.STATUS_OK and ids(result) == ["2"] and result.other_users == 1
    scraper.driver.switch_to.new_window.assert_not_called()
    scraper.driver.get.assert_called_once()           # 검색 화면 한 번만 (긴 글 열기 없음)


# ------------------------------------------------------------------ 6. 결과 판정


def test_collect_day_articles_present_is_ok():
    result = make_collector(make_scraper([[make_article(1), make_article(2)]])).collect_day("u", "20261201")
    assert result.status == hist.STATUS_OK
    assert [p["id"] for p in result.posts] == ["1", "2"]


def test_collect_day_empty_state_screen_is_empty():
    result = make_collector(make_scraper([], empty_state=True)).collect_day("u", "20261201")
    assert result.status == hist.STATUS_EMPTY and result.posts == []


def test_collect_day_wait_timeout_is_error():
    result = make_collector(make_scraper([], wait_timeout=True)).collect_day("u", "20261201")
    assert result.status == hist.STATUS_ERROR and result.detail


def test_collect_day_neither_articles_nor_empty_state_is_error():
    result = make_collector(make_scraper([], empty_state=False)).collect_day("u", "20261201")
    assert result.status == hist.STATUS_ERROR


@pytest.mark.parametrize("wait_timeout", [False, True])
def test_collect_day_login_page_after_open_is_error(wait_timeout):
    scraper = make_scraper([[make_article(1)]], url=LOGIN_URL, wait_timeout=wait_timeout)
    result = make_collector(scraper).collect_day("u", "20261201")
    assert result.status == hist.STATUS_ERROR and "로그인" in result.detail


def test_collect_day_redirected_to_login_while_scrolling_is_error():
    scraper = make_scraper([[make_article(1)], [make_article(2)], []], login_after_scroll=True)
    result = make_collector(scraper).collect_day("u", "20261201")
    assert result.status == hist.STATUS_ERROR and "로그인" in result.detail


def test_collect_day_zero_posts_with_read_errors_is_error():
    result = make_collector(make_scraper([[make_article(1, "err")], [make_article(2, "err")]])).collect_day("u", "20261201")
    assert result.status == hist.STATUS_ERROR and result.read_errors >= 1


def test_collect_day_zero_posts_without_read_errors_is_empty():
    pages = [[make_article(1, "oor")], [make_article(2, "oor")]]
    result = make_collector(make_scraper(pages)).collect_day("u", "20261201")
    assert result.status == hist.STATUS_EMPTY and result.read_errors == 0


def test_collect_day_some_posts_and_some_errors_is_ok():
    pages = [[make_article(1), make_article(2, "err")], []]
    result = make_collector(make_scraper(pages)).collect_day("u", "20261201")
    assert result.status == hist.STATUS_OK and len(result.posts) == 1


def test_collect_day_unexpected_selenium_exception_propagates():
    scraper = make_scraper([[make_article(1)]])
    scraper.driver.get.side_effect = RuntimeError("chrome crashed")
    with pytest.raises(RuntimeError):
        make_collector(scraper).collect_day("u", "20261201")


def test_run_history_records_collector_exception_as_error(env):
    collector = env.collector(default=RuntimeError("chrome crashed"))
    summary = env.run(collector, env.store(), dates=["20261101"])
    entry = env.entries()["20261101"]
    assert entry["status"] == "error" and "RuntimeError" in entry["detail"]
    assert summary.exit_code == 0 and not os.path.exists(env.local_path("20261101"))


def test_search_collector_close_without_browser_is_noop_and_quits_driver_otherwise():
    scraper = MagicMock()
    scraper.driver = None
    make_collector(scraper).close()
    driver = MagicMock()
    scraper.driver = driver
    make_collector(scraper).close()
    driver.quit.assert_called_once()


def test_search_collector_start_logs_in_with_cookies():
    scraper = MagicMock()
    scraper.login_with_cookies.return_value = True
    assert make_collector(scraper).start() is True
    scraper.set_webdriver.assert_called_once()
    scraper.login_with_cookies.return_value = False
    assert make_collector(scraper).start() is False


def test_collect_day_zero_posts_and_url_failing_every_retry_is_error():
    pages = [[make_article(1)], [make_article(1)], [make_article(1)], [make_article(1)], []]
    scraper = make_scraper(pages, outcomes={url_of(1): ["err"] * 10})
    result = make_collector(scraper).collect_day("u", "20261201")
    assert result.status == hist.STATUS_ERROR and result.read_errors == 1
    assert scraper._extract.calls == [url_of(1)] * 3          # 4번째는 부르지 않는다


def test_collect_day_zero_posts_and_unreadable_elements_only_is_error():
    scraper = make_scraper([[unreadable_article()], [unreadable_article()], []])
    result = make_collector(scraper).collect_day("u", "20261201")
    assert result.status == hist.STATUS_ERROR and result.read_errors == 2


def test_collect_day_zero_posts_after_successful_retry_of_out_of_range_is_empty():
    scraper = make_scraper([[make_article(1)], [make_article(1)], [], []], outcomes={url_of(1): ["err", "oor"]})
    result = make_collector(scraper).collect_day("u", "20261201")
    assert result.status == hist.STATUS_EMPTY and result.read_errors == 0 and result.out_of_range == 1


# --- 긴 글 본문 실패가 있는 날의 판정, 긴 글 한도의 범위 ---


def collect_logs(caplog, prefix):
    return [r.getMessage() for r in caplog.records if r.getMessage().startswith(prefix)]


@pytest.mark.parametrize("pages, status, detail, line", [
    ([[make_article(1), make_article(2, "oor")]], "ok", None,
     "[u 20261201] 스크롤 2회, 게시글 1건, 구간 밖 1건, 다른 유저 0건, 읽기 오류 0회 -> ok"),
    ([[make_article(1), make_article(2, "err")]], "ok", None,
     "[u 20261201] 스크롤 2회, 게시글 1건, 구간 밖 0건, 다른 유저 0건, 읽기 오류 1회 -> ok"),
    ([[make_article(1, "err"), unreadable_article()]], "error", "게시글을 읽지 못함 (읽기 오류 2회)",
     "[u 20261201] 스크롤 2회, 게시글 0건, 구간 밖 0건, 다른 유저 0건, 읽기 오류 2회 -> error"),
    ([[make_article(1, "notext")]], "empty", None,
     "[u 20261201] 스크롤 2회, 게시글 0건, 구간 밖 0건, 다른 유저 0건, 읽기 오류 0회 -> empty"),
])
def test_collect_day_log_and_detail_without_long_text_failure(caplog, pages, status, detail, line):
    """긴 글 본문 실패가 없으면 그날의 로그 줄과 사유의 문구가 전과 같다."""
    with caplog.at_level("INFO"):
        result = make_collector(make_scraper(pages)).collect_day("u", "20261201")
    assert (result.status, result.detail) == (status, detail)
    assert collect_logs(caplog, "[u 20261201] 스크롤") == [line]


@pytest.mark.parametrize("pages, status, detail, line", [
    ([[make_article(1, "longfail")]], "error", "게시글을 읽지 못함 (읽기 오류 1회, 그중 긴 글 본문 실패 1건)",
     "[u 20261201] 스크롤 2회, 게시글 0건, 구간 밖 0건, 다른 유저 0건, 읽기 오류 1회, 그중 긴 글 본문 실패 1건 -> error"),
    ([[make_article(1, "longfail"), make_article(2), make_article(3, "err"), make_article(4, "longfail")]], "ok", None,
     "[u 20261201] 스크롤 2회, 게시글 1건, 구간 밖 0건, 다른 유저 0건, 읽기 오류 3회, 그중 긴 글 본문 실패 2건 -> ok"),
])
def test_collect_day_log_and_detail_with_long_text_failure(caplog, pages, status, detail, line):
    with caplog.at_level("INFO"):
        result = make_collector(make_scraper(pages)).collect_day("u", "20261201")
    assert (result.status, result.detail) == (status, detail)
    assert collect_logs(caplog, "[u 20261201] 스크롤") == [line]


def real_scraper_with_tabs(pages, bodies):
    """실제 TweetScraper + 긴 글 새 탭 대역.
    :param bodies: 게시글 id -> 그 글을 새 탭으로 열 때마다 쓸 결과 (문자열이면 본문, None 이면 시간 초과)
    :return: (scraper, 새 탭에서 연 게시글 id 목록)"""
    scraper = real_scraper()
    set_pages(scraper, pages)
    search_find_elements = scraper.driver.find_elements.side_effect
    state = {"tab": False, "id": None}
    opened = []

    def get(url):
        if state["tab"]:
            state["id"] = url.rsplit("/", 1)[-1]
            opened.append(state["id"])

    def until(condition):
        if not state["tab"]:
            return MagicMock()
        body = bodies[int(state["id"])].pop(0)
        if body is None:
            raise TimeoutException("timeout")
        element = MagicMock()
        element.text = body
        return element
    scraper.driver.switch_to.new_window.side_effect = lambda kind: state.update(tab=True)
    scraper.driver.close.side_effect = lambda: state.update(tab=False)
    scraper.driver.get.side_effect = get
    # 새 탭에는 게시글 요소가 없다 (시간 초과 때의 화면 상태 조회가 검색 화면의 목록을 소모하지 않게 함)
    scraper.driver.find_elements.side_effect = (
        lambda by, xpath: [] if state["tab"] else search_find_elements(by, xpath))
    scraper.wait.until.side_effect = until
    return scraper, opened


def long_real_article(ident, ymd):
    return real_article("u", ident, f"{ymd[:4]}-{ymd[4:6]}-{ymd[6:]}T10:00:00.000Z", long_post=True)


def test_collect_day_only_failing_long_post_is_error_and_collected_again():
    """그날의 유일한 글이 긴 글이고 끝내 읽지 못하면 empty 가 아니라 error 라, 다음 실행에서 다시 수집한다."""
    article = long_real_article(1, "20261101")
    scraper, opened = real_scraper_with_tabs([[article], [article], [article]], {1: [None, None]})

    result = make_collector(scraper, read_post_url=None).collect_day("u", "20261101")

    assert result.status == hist.STATUS_ERROR and result.posts == [] and result.read_errors == 1
    assert opened == ["1", "1"]              # 다음 화면에 다시 보여도 더 열지 않는다
    entry = hist.make_state_entry(result.status, 0, hist.GCS_NONE, FIXED_NOW_STR, detail=result.detail)
    assert hist.decide_action(entry, False, hist.ON_EXISTS_SKIP, False) == hist.ACTION_COLLECT


def test_collect_day_failing_long_post_with_other_posts_is_ok():
    """긴 글 일부가 실패해도 다른 글을 읽었으면 ok 이고, 읽은 글만 담긴다. 실패 건수는 읽기 오류에 든다."""
    ymd = "20261101"
    page = [long_real_article(1, ymd), real_article("u", 2, "2026-11-01T09:00:00.000Z"), long_real_article(3, ymd)]
    scraper, opened = real_scraper_with_tabs([page, page, page], {1: [None, None], 3: [None, "full text 3"]})

    with patch("src.services.tweet_scrapper_post.time.sleep"):
        result = make_collector(scraper, read_post_url=None).collect_day("u", ymd)

    assert result.status == hist.STATUS_OK and result.read_errors == 1
    assert [(p["id"], p["text"]) for p in result.posts] == [("2", "t2"), ("3", "full text 3")]
    assert opened == ["1", "1", "3", "3"]


def test_collect_day_counts_long_post_limits_per_user_day(caplog):
    """앞 일자가 재시도 한도와 실패 한도에 모두 닿았어도, 다음 유저·일자는 처음부터 다시 센다. 같은 날 안에서는 한도가 걸린다."""
    retry_limit, failure_limit = tsp.LONG_POST_RETRY_LIMIT, tsp.LONG_POST_FAILURE_LIMIT
    retried = list(range(1, retry_limit + 1))                                 # 재시도 한도까지 재시도로 읽는다
    failing = list(range(101, 101 + failure_limit))                           # 그 뒤 실패 한도까지 실패한다
    day1 = [long_real_article(n, "20261101") for n in retried + failing + [200]]
    day2 = [long_real_article(301, "20261102"), long_real_article(302, "20261102")]
    bodies = {n: [None, f"full {n}"] for n in retried}
    bodies.update({n: [None] for n in failing})
    bodies.update({301: [None, "full 301"], 302: [None, None]})
    scraper, opened = real_scraper_with_tabs([day1, [], [], day2, [], []], bodies)
    collector = make_collector(scraper, read_post_url=None)

    with patch("src.services.tweet_scrapper_post.time.sleep"), caplog.at_level("INFO"):
        first = collector.collect_day("u", "20261101")
        opened_day1 = list(opened)
        limit_logs = [m for m in (r.getMessage() for r in caplog.records) if " 한도] " in m]
        caplog.clear()
        opened.clear()
        second = collector.collect_day("u", "20261102")

    assert first.status == hist.STATUS_OK and len(first.posts) == retry_limit
    assert first.read_errors == failure_limit + 1
    assert opened_day1[2 * retry_limit:] == [str(n) for n in failing]         # 200번은 열지 않는다
    assert [m.split("] ")[0] for m in limit_logs] == ["[긴 글 재시도 한도", "[긴 글 본문 실패 한도"]

    assert opened == ["301", "301", "302", "302"]
    assert second.status == hist.STATUS_OK and ids(second) == ["301"] and second.read_errors == 1
    assert not any(" 한도] " in r.getMessage() for r in caplog.records)


def test_collect_day_resets_long_post_counts_before_opening_search():
    """집계는 그날의 검색 화면을 열기 전에 한 번 되돌린다."""
    scraper = make_scraper([[make_article(1)]])
    make_collector(scraper).collect_day("u", "20261201")
    names = [c[0] for c in scraper.mock_calls]
    assert names.count("reset_long_post_counts") == 1
    assert names.index("reset_long_post_counts") < names.index("driver.get")


def test_judge_collect_status_rules_are_unchanged():
    assert hist.judge_collect_status(0, 0, False) == hist.STATUS_EMPTY
    assert hist.judge_collect_status(0, 1, False) == hist.STATUS_ERROR
    assert hist.judge_collect_status(3, 5, False) == hist.STATUS_OK
    assert hist.judge_collect_status(3, 0, True) == hist.STATUS_INCOMPLETE


# --- read_article_url / should_collect_author ---


def test_read_article_url_returns_href_of_post_link():
    article = MagicMock()
    article.find_element.return_value.get_attribute.return_value = "https://x.com/u/status/1"
    assert hist.read_article_url(article) == "https://x.com/u/status/1"
    article.find_element.assert_called_once_with(By.XPATH, hist.POST_LINK_XPATH)
    article.find_element.return_value.get_attribute.assert_called_once_with("href")


def test_read_article_url_post_link_xpath_is_the_one_extract_post_data_reads():
    assert hist.POST_LINK_XPATH == ".//a[time]"


@pytest.mark.parametrize("exc", [NoSuchElementException(), StaleElementReferenceException()],
                         ids=["no_such_element", "stale"])
def test_read_article_url_returns_none_when_link_missing_or_stale(exc):
    article = MagicMock()
    article.find_element.side_effect = exc
    assert hist.read_article_url(article) is None


@pytest.mark.parametrize("href", [None, "", 123])
def test_read_article_url_returns_none_for_empty_or_non_string_href(href):
    article = MagicMock()
    article.find_element.return_value.get_attribute.return_value = href
    assert hist.read_article_url(article) is None


def test_read_article_url_does_not_swallow_other_exceptions():
    article = MagicMock()
    article.find_element.side_effect = RuntimeError("driver died")
    with pytest.raises(RuntimeError):
        hist.read_article_url(article)


@pytest.mark.parametrize("url,user,expected", [
    ("https://x.com/kakashiii111/status/1", "kakashiii111", True),
    ("https://x.com/KakaShiii111/status/1", "kakashiii111", True),      # 대소문자 무시
    ("https://x.com/kakashiii111/status/1", "KAKASHIII111", True),
    ("https://x.com/someone_else/status/1", "kakashiii111", False),    # 다른 유저(리포스트)
    ("https://x.com/kakashiii1112/status/1", "kakashiii111", False),   # 접두어만 같음
    ("https://x.com/i/ads/1", "kakashiii111", False),                  # 작성자를 읽지 못함
    ("https://x.com/kakashiii111", "kakashiii111", False),
    ("", "kakashiii111", False),
    (None, "kakashiii111", False),
    (123, "kakashiii111", False),
])
def test_should_collect_author(url, user, expected):
    assert hist.should_collect_author(url, user) is expected


def test_should_collect_author_with_policy_flag_on_still_rejects_unreadable_author(monkeypatch):
    monkeypatch.setattr(hist, "COLLECT_OTHER_USERS_POSTS", True)
    assert hist.should_collect_author("https://x.com/someone_else/status/1", "u") is True
    assert hist.should_collect_author("https://x.com/i/ads/1", "u") is False
    assert hist.should_collect_author(None, "u") is False


def test_default_policy_does_not_collect_other_users():
    assert hist.COLLECT_OTHER_USERS_POSTS is False


def test_collect_result_has_out_of_range_and_other_users_defaults():
    result = hist.CollectResult(hist.STATUS_EMPTY)
    assert result.out_of_range == 0 and result.other_users == 0


def test_scroll_result_other_users_property_counts_urls():
    result = hist.ScrollResult(other_user_urls=["a", "b"])
    assert result.other_users == 2


# ------------------------------------------------------------------ 7. 로컬 저장


def test_local_file_path_content_and_format(env):
    ymd = "20261101"
    posts = [make_post(USER, ymd, 1, text="한글 본문 \"인용\" 😀"), make_post(USER, ymd, 2)]
    collector = env.collector(default=hist.CollectResult(hist.STATUS_OK, posts=posts))
    env.run(collector, env.store(), dates=[ymd])

    expected_path = os.path.join(env.work_dir, ymd, f"{USER}_posts.json")
    assert os.path.isfile(expected_path)
    with open(expected_path, encoding="utf-8") as f:
        text = f.read()
    assert json.loads(text) == {"data": posts}
    assert "한글 본문" in text and "\\u" not in text      # ensure_ascii=False
    assert text.rstrip("\n") == json.dumps({"data": posts}, ensure_ascii=False, indent=4)
    assert text.startswith('{\n    "data": [\n        {\n            "url"')   # indent=4
    assert os.listdir(os.path.join(env.work_dir, ymd)) == [f"{USER}_posts.json"]   # 임시 파일 없음


def test_empty_result_creates_no_local_file_but_records_state(env):
    collector = env.collector(default=hist.CollectResult(hist.STATUS_EMPTY))
    env.run(collector, env.store(), dates=["20261101"])
    assert not os.path.exists(env.local_path("20261101"))
    assert env.entries()["20261101"]["status"] == "empty"


@pytest.mark.parametrize("execute", [False, True])
def test_incomplete_result_is_neither_saved_locally_nor_uploaded(env, execute):
    ymd = "20261101"
    result = hist.CollectResult(hist.STATUS_INCOMPLETE, posts=[make_post(USER, ymd, 1)], detail="한도")
    store = env.store()
    summary = env.run(env.collector(default=result), store, dates=[ymd], execute=execute)
    assert not os.path.exists(env.local_path(ymd))
    assert store.uploads == []
    assert env.entries()[ymd]["status"] == "incomplete"
    assert summary.exit_code == 0


def test_error_result_with_partial_posts_is_not_saved(env):
    ymd = "20261101"
    result = hist.CollectResult(hist.STATUS_ERROR, posts=[make_post(USER, ymd, 1)], detail="로그인")
    store = env.store()
    env.run(env.collector(default=result), store, dates=[ymd], execute=True)
    assert not os.path.exists(env.local_path(ymd)) and store.uploads == []


def test_state_entry_fields(env):
    ymd = "20261101"
    env.run(env.collector(default=ok_result(USER, ymd, 2)), env.store(), dates=[ymd])
    entry = env.entries()[ymd]
    assert entry["status"] == "ok" and entry["posts"] == 2 and entry["gcs"] == "none"
    assert entry["include_replies"] is False and entry["updated_at"] == FIXED_NOW_STR


# ------------------------------------------------------------------ 8. 상태 파일과 이어 하기


def test_state_file_location_and_user_key(env):
    env.run(env.collector(), env.store(), dates=dates_n(2))
    path = os.path.join(env.work_dir, "state", f"{USER}.json")
    assert os.path.isfile(path)
    assert env.state()["user"] == USER and set(env.entries()) == set(dates_n(2))


def test_rerun_skips_ok_and_empty_and_recollects_error_and_incomplete(env):
    d_ok, d_empty, d_err, d_inc = dates_n(4)
    results = {
        d_ok: ok_result(USER, d_ok),
        d_empty: hist.CollectResult(hist.STATUS_EMPTY),
        d_err: err_result(),
        d_inc: hist.CollectResult(hist.STATUS_INCOMPLETE, detail="한도"),
    }
    first = env.collector(results=dict(results))
    env.run(first, env.store(), dates=[d_ok, d_empty, d_err, d_inc])
    assert first.collected == [(USER, d) for d in (d_ok, d_empty, d_err, d_inc)]
    assert {d: e["status"] for d, e in env.entries().items()} == \
        {d_ok: "ok", d_empty: "empty", d_err: "error", d_inc: "incomplete"}

    second = env.collector()   # 기본값: 모두 ok
    env.run(second, env.store(), dates=[d_ok, d_empty, d_err, d_inc])
    assert second.collected == [(USER, d_err), (USER, d_inc)]
    assert {d: e["status"] for d, e in env.entries().items()} == \
        {d_ok: "ok", d_empty: "empty", d_err: "ok", d_inc: "ok"}


def test_state_is_saved_after_each_item(env):
    dates = dates_n(3)
    seen = []

    def observe(user, ymd, include_replies):
        path = env.state_file()
        seen.append((ymd, sorted(env.entries()) if os.path.exists(path) else None))
        return ok_result(user, ymd)

    env.run(env.collector(default=observe), env.store(), dates=dates)
    assert seen == [(dates[0], None), (dates[1], dates[:1]), (dates[2], dates[:2])]


def test_state_of_finished_items_survives_exception_that_aborts_the_run(env):
    dates = dates_n(3)

    def boom(seconds):
        raise RuntimeError("process interrupted")

    with pytest.raises(RuntimeError):
        env.run(env.collector(), env.store(), dates=dates, sleep=boom)
    assert sorted(env.entries()) == [dates[0]]
    assert os.path.isfile(env.local_path(dates[0]))


def test_rerun_after_interruption_continues_with_remaining_items(env):
    dates = dates_n(3)
    with pytest.raises(RuntimeError):
        env.run(env.collector(), env.store(), dates=dates, sleep=lambda s: (_ for _ in ()).throw(RuntimeError("x")))
    second = env.collector()
    env.run(second, env.store(), dates=dates)
    assert second.collected == [(USER, dates[1]), (USER, dates[2])]


def test_state_is_kept_per_user(env):
    env.run(env.collector(), env.store(), users=["aa", "bb"], dates=dates_n(2))
    assert sorted(os.listdir(os.path.join(env.work_dir, "state"))) == ["aa.json", "bb.json"]
    assert env.state("aa")["user"] == "aa" and env.state("bb")["user"] == "bb"


def test_corrupt_state_file_is_treated_as_no_record(env):
    os.makedirs(os.path.dirname(env.state_file()))
    with open(env.state_file(), "w", encoding="utf-8") as f:
        f.write("{not json")
    collector = env.collector()
    env.run(collector, env.store(), dates=dates_n(2))
    assert len(collector.calls) == 2 and env.entries()[dates_n(2)[0]]["status"] == "ok"


def test_rerun_with_all_done_collects_nothing_and_leaves_state_untouched(env):
    dates = dates_n(2)
    env.run(env.collector(), env.store(), dates=dates)
    before = env.state()
    second = env.collector()
    summary = env.run(second, env.store(), dates=dates)
    assert second.calls == [] and env.state() == before and summary.exit_code == 0


# ------------------------------------------------------------------ 9. 미리보기


def test_preview_never_uploads(env):
    store = env.store()
    summary = env.run(env.collector(), store, dates=dates_n(3), execute=False)
    assert store.uploads == [] and summary.exit_code == 0
    assert all(e["gcs"] == "none" for e in env.entries().values())


def test_preview_records_url_compare_counts_with_existing_gcs_file(env):
    ymd = "20261101"
    existing = [make_post(USER, ymd, n) for n in (2, 3, 9)]
    store = env.store(files={(ymd, USER): (existing, 7)})
    search = hist.CollectResult(hist.STATUS_OK, posts=[make_post(USER, ymd, n) for n in (1, 2, 3)])
    env.run(env.collector(default=search), store, dates=[ymd])
    assert store.uploads == []
    assert env.entries()[ymd]["compare"] == {"common": 2, "search_only": 1, "existing_only": 1}
    assert env.entries()[ymd]["gcs"] == "none"


def test_preview_without_gcs_file_has_no_compare(env):
    env.run(env.collector(), env.store(), dates=["20261101"])
    assert "compare" not in env.entries()["20261101"]


def test_preview_empty_result_with_existing_gcs_file_reports_existing_only(env):
    ymd = "20261101"
    store = env.store(files={(ymd, USER): ([make_post(USER, ymd, 1), make_post(USER, ymd, 2)], 3)})
    env.run(env.collector(default=hist.CollectResult(hist.STATUS_EMPTY)), store, dates=[ymd])
    assert env.entries()[ymd]["compare"] == {"common": 0, "search_only": 0, "existing_only": 2}
    assert store.uploads == []


def test_preview_gcs_read_failure_does_not_stop_run(env):
    ymd = "20261101"
    store = env.store()
    store.read_errors[(ymd, USER)] = RuntimeError("gcs down")
    summary = env.run(env.collector(), store, dates=[ymd, dates_n(2)[1]])
    assert summary.exit_code == 0 and env.entries()[ymd]["status"] == "ok"


def test_preview_then_execute_uploads_local_file_without_recollecting(env):
    dates = dates_n(2)
    first = env.collector()
    env.run(first, env.store(), dates=dates)
    assert len(first.calls) == 2

    second = env.collector()
    store = env.store()
    env.run(second, store, dates=dates, execute=True)
    assert second.calls == []
    assert [u["ymd"] for u in store.uploads] == dates
    assert all(u["if_generation_match"] == 0 for u in store.uploads)
    assert store.uploaded_posts(0) == [make_post(USER, dates[0], 1)]
    assert {e["gcs"] for e in env.entries().values()} == {"uploaded"}
    # 이미 올린 뒤에는 다시 올리지도 수집하지도 않는다
    third_store = env.store()
    env.run(env.collector(), third_store, dates=dates, execute=True)
    assert third_store.uploads == []


def test_preview_then_execute_recollects_when_local_file_is_missing(env):
    dates = dates_n(2)
    env.run(env.collector(), env.store(), dates=dates)
    os.remove(env.local_path(dates[0]))

    second = env.collector()
    store = env.store()
    env.run(second, store, dates=dates, execute=True)
    assert second.collected == [(USER, dates[0])]
    assert [u["ymd"] for u in store.uploads] == dates


def test_preview_then_execute_skip_with_existing_gcs_file_does_not_recollect_and_marks_skipped(env):
    ymd = "20261101"
    env.run(env.collector(), env.store(), dates=[ymd])
    store = env.store(files={(ymd, USER): ([make_post(USER, ymd, 5)], 4)})
    second = env.collector()
    env.run(second, store, dates=[ymd], execute=True)
    assert second.calls == [] and store.uploads == []
    assert env.entries()[ymd]["gcs"] == "skipped"


def test_skipped_item_is_merged_from_local_file_on_merge_rerun(env):
    ymd = "20261101"
    env.run(env.collector(), env.store(), dates=[ymd])
    existing = [make_post(USER, ymd, 5)]
    store = env.store(files={(ymd, USER): (existing, 4)})
    env.run(env.collector(), store, dates=[ymd], execute=True)
    assert env.entries()[ymd]["gcs"] == "skipped"

    third = env.collector()
    env.run(third, store, dates=[ymd], execute=True, on_exists="merge")
    assert third.calls == []
    assert store.uploaded_posts() == existing + [make_post(USER, ymd, 1)]
    assert env.entries()[ymd]["gcs"] == "merged"


# ------------------------------------------------------------------ 10. GCS 반영


def test_execute_uploads_new_file_with_generation_zero(env):
    ymd = "20261101"
    posts = [make_post(USER, ymd, 1, text="한글"), make_post(USER, ymd, 2)]
    store = env.store()
    env.run(env.collector(default=hist.CollectResult(hist.STATUS_OK, posts=posts)), store,
            dates=[ymd], execute=True)
    assert len(store.uploads) == 1
    upload = store.uploads[0]
    assert (upload["ymd"], upload["user"], upload["if_generation_match"]) == (ymd, USER, 0)
    assert isinstance(upload["content"], bytes) and "한글" in upload["content"].decode("utf-8")
    assert store.uploaded_posts() == posts
    assert env.entries()[ymd]["gcs"] == "uploaded"


def test_execute_merge_keeps_existing_items_and_appends_only_new_urls(env):
    ymd = "20261101"
    e1 = make_post(USER, ymd, 1, text="기존 한글")
    e2 = make_post(USER, ymd, 2, text="old")
    search = [make_post(USER, ymd, 2, text="new"), make_post(USER, ymd, 3), make_post(USER, ymd, 4)]
    store = env.store(files={(ymd, USER): ([e1, e2], 7)})
    env.run(env.collector(default=hist.CollectResult(hist.STATUS_OK, posts=search)), store,
            dates=[ymd], execute=True, on_exists="merge")
    assert len(store.uploads) == 1
    assert store.uploads[0]["if_generation_match"] == 7
    assert store.uploaded_posts() == [e1, e2, search[1], search[2]]
    assert "기존 한글" in store.uploads[0]["content"].decode("utf-8")
    assert env.entries()[ymd]["gcs"] == "merged"


def test_execute_merge_with_nothing_to_add_does_not_upload(env):
    ymd = "20261101"
    existing = [make_post(USER, ymd, 1), make_post(USER, ymd, 2)]
    store = env.store(files={(ymd, USER): (existing, 7)})
    search = hist.CollectResult(hist.STATUS_OK, posts=[make_post(USER, ymd, 2, text="다른 본문")])
    summary = env.run(env.collector(default=search), store, dates=[ymd], execute=True, on_exists="merge")
    assert store.uploads == [] and summary.exit_code == 0
    assert env.entries()[ymd]["gcs"] == "merged"


def test_execute_merge_without_existing_file_uploads_new(env):
    ymd = "20261101"
    store = env.store()
    env.run(env.collector(), store, dates=[ymd], execute=True, on_exists="merge")
    assert store.uploads[0]["if_generation_match"] == 0
    assert env.entries()[ymd]["gcs"] == "uploaded"


def test_execute_merge_with_malformed_existing_file_does_not_overwrite_it(env):
    ymd = "20261101"
    store = env.store(files={(ymd, USER): BAD})
    summary = env.run(env.collector(), store, dates=[ymd], execute=True, on_exists="merge")
    assert store.uploads == [] and summary.exit_code == 0
    assert env.entries()[ymd]["gcs"] == "none"


@pytest.mark.parametrize("exc", [hist.ConcurrentModificationError("conflict"), RuntimeError("network"),
                                 PreconditionFailed("412")])
def test_upload_failure_does_not_stop_run_and_leaves_gcs_none(env, exc):
    dates = dates_n(2)
    store = env.store()
    store.upload_exc_for[dates[0]] = exc
    collector = env.collector()
    summary = env.run(collector, store, dates=dates, execute=True)
    assert summary.exit_code == 0 and summary.gcs_failures == 1
    assert collector.collected == [(USER, d) for d in dates]      # 다음 건도 계속 처리
    assert env.entries()[dates[0]]["status"] == "ok" and env.entries()[dates[0]]["gcs"] == "none"
    assert env.entries()[dates[1]]["gcs"] == "uploaded"


def test_upload_failure_is_retried_from_local_file_on_next_run(env):
    ymd = "20261101"
    store = env.store()
    store.upload_exc = RuntimeError("network")
    env.run(env.collector(), store, dates=[ymd], execute=True)
    assert env.entries()[ymd]["gcs"] == "none"

    store.upload_exc = None
    second = env.collector()
    env.run(second, store, dates=[ymd], execute=True)
    assert second.calls == []
    assert env.entries()[ymd]["gcs"] == "uploaded"
    assert store.uploaded_posts() == [make_post(USER, ymd, 1)]


def test_concurrent_creation_between_check_and_upload_leaves_gcs_none(env):
    """read_posts 가 None 을 돌려준 뒤 다른 실행이 파일을 만들면 generation 0 조건이 실패해 덮어쓰지 않는다."""
    ymd = "20261101"
    store = env.store()
    original = store.read_posts

    def read_then_create(ymd_, user):
        result = original(ymd_, user)
        store.files[(ymd_, user)] = ([make_post(USER, ymd, 9)], 33)
        return result
    store.read_posts = read_then_create
    env.run(env.collector(), store, dates=[ymd], execute=True, on_exists="merge")
    assert store.files[(ymd, USER)] == ([make_post(USER, ymd, 9)], 33)
    assert env.entries()[ymd]["gcs"] == "none"


def test_execute_skip_with_malformed_gcs_file_does_not_overwrite(env):
    ymd = "20261101"
    store = env.store(files={(ymd, USER): BAD})
    collector = env.collector()
    env.run(collector, store, dates=[ymd], execute=True)
    assert collector.calls == [] and store.uploads == []


# ------------------------------------------------------------------ 11. skip 사전 확인


def test_execute_skip_precheck_skips_search_for_existing_gcs_file_without_recording_state(env):
    d1, d2 = dates_n(2)
    store = env.store(files={(d1, USER): ([make_post(USER, d1, 1)], 3)})
    collector = env.collector()
    summary = env.run(collector, store, dates=[d1, d2], execute=True)
    assert collector.collected == [(USER, d2)]
    assert list(env.entries()) == [d2]
    assert summary.existing_skipped == [(USER, d1)]
    assert [u["ymd"] for u in store.uploads] == [d2]


def test_execute_skip_precheck_treats_malformed_file_as_existing(env):
    d1, d2 = dates_n(2)
    store = env.store(files={(d1, USER): BAD})
    collector = env.collector()
    env.run(collector, store, dates=[d1, d2], execute=True)
    assert collector.collected == [(USER, d2)]
    assert d1 not in env.entries()
    assert all(u["ymd"] != d1 for u in store.uploads)


def test_execute_skip_all_filtered_does_not_download_cookies_or_start_browser(env):
    dates = dates_n(3)
    files = {(d, USER): ([make_post(USER, d, 1)], 1) for d in dates[:2]}
    files[(dates[2], USER)] = BAD
    store = env.store(files=files)
    collector = env.collector()
    summary = env.run(collector, store, dates=dates, execute=True)
    assert collector.calls == [] and collector.started == 0 and collector.closed == 0
    assert store.cookie_calls == 0 and store.uploads == []
    assert not os.path.exists(env.state_file())
    assert summary.exit_code == 0 and len(summary.existing_skipped) == 3


def test_execute_skip_precheck_failure_proceeds_with_collection(env):
    d1, d2 = dates_n(2)
    store = env.store()
    store.read_errors[(d1, USER)] = RuntimeError("gcs 장애")
    collector = env.collector()
    summary = env.run(collector, store, dates=[d1, d2], execute=True)
    assert collector.collected == [(USER, d1), (USER, d2)]
    assert summary.exit_code == 0 and summary.existing_skipped == []
    assert env.entries()[d1]["status"] == "ok"


def test_execute_skip_precheck_happens_before_collection(env):
    store = env.store()
    env.run(env.collector(), store, dates=["20261101"], execute=True)
    assert env.events[:3] == ["read", "cookies", "start"]
    assert env.events.index("read") < env.events.index("collect")


def test_precheck_existing_items_do_not_cause_waits_or_count_as_failures(env):
    d1, d2, d3, d4 = dates_n(4)
    store = env.store(files={(d1, USER): ([make_post(USER, d1, 1)], 1)})
    collector = env.collector(results={d2: err_result(), d3: ok_result(USER, d3), d4: ok_result(USER, d4)})
    env.run(collector, store, dates=[d1, d2, d3, d4], execute=True)
    # 첫 수집(d2) 앞에는 기다리지 않고, 수집 사이(d2→d3, d3→d4)에서만 기다린다
    assert len(env.sleeps) == 2


def test_preview_does_not_precheck_gcs(env):
    ymd = "20261101"
    store = env.store(files={(ymd, USER): ([make_post(USER, ymd, 1)], 1)})
    collector = env.collector()
    env.run(collector, store, dates=[ymd], execute=False)
    assert collector.collected == [(USER, ymd)]
    assert env.events.index("collect") < env.events.index("read")


def test_merge_does_not_precheck_gcs(env):
    ymd = "20261101"
    store = env.store(files={(ymd, USER): ([make_post(USER, ymd, 5)], 4)})
    collector = env.collector()
    env.run(collector, store, dates=[ymd], execute=True, on_exists="merge")
    assert collector.collected == [(USER, ymd)]
    assert env.events.index("collect") < env.events.index("read")
    assert env.entries()[ymd]["gcs"] == "merged"


# ------------------------------------------------------------------ 12. 답글 설정


def test_collect_day_receives_include_replies_flag_and_state_records_it(env):
    dates = dates_n(1)
    for flag in (False, True):
        collector = env.collector()
        env.run(collector, env.store(), dates=dates, include_replies=flag,
                work_dir=os.path.join(env.work_dir, str(flag)))
        assert collector.calls == [(USER, dates[0], flag)]
        with open(os.path.join(env.work_dir, str(flag), "state", f"{USER}.json"), encoding="utf-8") as f:
            assert json.load(f)["dates"][dates[0]]["include_replies"] is flag


@pytest.mark.parametrize("first,second,status", [
    (False, True, "ok"), (True, False, "ok"), (False, True, "empty"), (True, False, "empty"),
])
def test_rerun_with_different_include_replies_recollects_done_items(env, first, second, status):
    ymd = "20261101"
    result = ok_result(USER, ymd) if status == "ok" else hist.CollectResult(hist.STATUS_EMPTY)
    env.run(env.collector(default=result), env.store(), dates=[ymd], include_replies=first)
    collector = env.collector()
    env.run(collector, env.store(), dates=[ymd], include_replies=second)
    assert collector.collected == [(USER, ymd)]
    assert env.entries()[ymd]["include_replies"] is second


@pytest.mark.parametrize("flag", [False, True])
def test_rerun_with_same_include_replies_does_not_recollect(env, flag):
    dates = dates_n(2)
    env.run(env.collector(results={dates[1]: hist.CollectResult(hist.STATUS_EMPTY)}), env.store(),
            dates=dates, include_replies=flag)
    collector = env.collector()
    env.run(collector, env.store(), dates=dates, include_replies=flag)
    assert collector.calls == []


@pytest.mark.parametrize("status,flag,recollect", [
    ("ok", False, False), ("empty", False, False), ("ok", True, True), ("empty", True, True),
])
def test_state_entry_without_include_replies_key_is_treated_as_false(env, status, flag, recollect):
    ymd = "20261101"
    env.write_state({ymd: {"status": status, "posts": 1 if status == "ok" else 0, "gcs": "none",
                           "updated_at": "2026-12-01T00:00:00Z"}})
    collector = env.collector()
    env.run(collector, env.store(), dates=[ymd], include_replies=flag)
    assert bool(collector.calls) is recollect


def test_error_item_is_recollected_regardless_of_include_replies(env):
    ymd = "20261101"
    env.write_state({ymd: {"status": "error", "posts": 0, "gcs": "none", "include_replies": False,
                           "updated_at": "2026-12-01T00:00:00Z"}})
    collector = env.collector()
    env.run(collector, env.store(), dates=[ymd])
    assert collector.collected == [(USER, ymd)]


def test_execute_after_preview_with_different_replies_setting_recollects_instead_of_uploading_old_file(env):
    ymd = "20261101"
    env.run(env.collector(), env.store(), dates=[ymd], include_replies=False)
    collector, store = env.collector(), env.store()
    env.run(collector, store, dates=[ymd], execute=True, include_replies=True)
    assert collector.calls == [(USER, ymd, True)]
    assert len(store.uploads) == 1


# ------------------------------------------------------------------ 13. 브라우저·쿠키


def test_nothing_to_collect_does_not_download_cookies_or_start_browser(env):
    dates = dates_n(2)
    env.run(env.collector(), env.store(), dates=dates)
    collector, store = env.collector(), env.store()
    summary = env.run(collector, store, dates=dates)
    assert collector.started == 0 and collector.closed == 0 and store.cookie_calls == 0
    assert collector.calls == [] and summary.exit_code == 0


def test_reflect_only_run_does_not_download_cookies_or_start_browser(env):
    dates = dates_n(2)
    env.run(env.collector(), env.store(), dates=dates)
    collector, store = env.collector(), env.store()
    env.run(collector, store, dates=dates, execute=True)
    assert len(store.uploads) == 2
    assert collector.started == 0 and store.cookie_calls == 0 and collector.closed == 0


def test_cookies_downloaded_then_browser_started_once_and_closed(env):
    collector, store = env.collector(), env.store()
    env.run(collector, store, dates=dates_n(3))
    assert store.cookie_calls == 1 and collector.started == 1 and collector.closed == 1
    assert env.events.index("cookies") < env.events.index("start") < env.events.index("collect")
    assert env.events[-1] == "close"


def test_local_cookies_skips_cookie_download(env):
    collector, store = env.collector(), env.store(cookies_ok=False)
    summary = env.run(collector, store, dates=dates_n(2), local_cookies=True)
    assert store.cookie_calls == 0 and collector.started == 1 and len(collector.calls) == 2
    assert summary.exit_code == 0


def test_cookie_download_failure_exits_1_without_collecting(env):
    collector, store = env.collector(), env.store(cookies_ok=False)
    summary = env.run(collector, store, dates=dates_n(3))
    assert summary.exit_code == 1
    assert collector.calls == [] and collector.started == 0
    assert not os.path.exists(env.state_file())


def test_start_returning_false_exits_1_without_collecting_and_closes(env):
    collector = env.collector(start_ok=False)
    summary = env.run(collector, env.store(), dates=dates_n(3))
    assert summary.exit_code == 1 and collector.calls == []
    assert collector.closed == 1


def test_start_raising_still_closes(env):
    collector = env.collector(start_exc=RuntimeError("chrome failed to start"))
    with pytest.raises(RuntimeError):
        env.run(collector, env.store(), dates=dates_n(2))
    assert collector.closed == 1


def test_close_is_called_when_run_ends_with_exception(env):
    collector = env.collector()

    def boom(seconds):
        raise RuntimeError("interrupted")

    with pytest.raises(RuntimeError):
        env.run(collector, env.store(), dates=dates_n(3), sleep=boom)
    assert collector.started == 1 and collector.closed == 1


def test_close_is_called_on_consecutive_failure_abort(env):
    collector = env.collector(default=err_result())
    env.run(collector, env.store(), dates=dates_n(5))
    assert collector.closed == 1


def test_cookie_failure_via_main_returns_1(env):
    collector, store = env.collector(), env.store(cookies_ok=False)
    code, _, _ = run_main(env, ["--usernames", USER], collector=collector, store=store)
    assert code == 1 and collector.calls == []


# ------------------------------------------------------------------ 14. 중단


def test_three_consecutive_errors_abort_with_exit_1_and_stop_processing(env):
    collector = env.collector(default=err_result())
    summary = env.run(collector, env.store(), dates=dates_n(6))
    assert summary.exit_code == 1 and summary.stop_reason == "consecutive_failures"
    assert len(collector.calls) == tsp.MAX_CONSECUTIVE_SCRAPE_FAILURES == 3
    assert len(collector.aborts) == 1
    assert len(env.entries()) == 3 and all(e["status"] == "error" for e in env.entries().values())


def test_abort_counts_exceptions_and_error_results_together(env):
    d = dates_n(5)
    collector = env.collector(results={d[0]: RuntimeError("a"), d[1]: err_result(), d[2]: ValueError("b")})
    summary = env.run(collector, env.store(), dates=d)
    assert summary.exit_code == 1 and len(collector.calls) == 3 and len(collector.aborts) == 1


def test_abort_exception_from_collector_is_swallowed_and_exit_is_still_1(env):
    collector = env.collector(default=err_result(), abort_exc=RuntimeError("로그인 만료"))
    summary = env.run(collector, env.store(), dates=dates_n(5))
    assert summary.exit_code == 1 and len(collector.calls) == 3


def test_two_consecutive_errors_do_not_abort(env):
    d = dates_n(3)
    collector = env.collector(results={d[0]: err_result(), d[1]: err_result()})
    summary = env.run(collector, env.store(), dates=d)
    assert summary.exit_code == 0 and collector.aborts == [] and len(collector.calls) == 3


@pytest.mark.parametrize("resetting", [
    ok_result(USER, "20261101"), hist.CollectResult(hist.STATUS_EMPTY),
    hist.CollectResult(hist.STATUS_INCOMPLETE, detail="한도"),
], ids=["ok", "empty", "incomplete"])
def test_non_error_results_reset_consecutive_failure_count(env, resetting):
    d = dates_n(7)
    results = {d[0]: err_result(), d[1]: err_result(), d[2]: resetting,
               d[3]: err_result(), d[4]: err_result(), d[5]: resetting, d[6]: err_result()}
    collector = env.collector(results=results)
    summary = env.run(collector, env.store(), dates=d)
    assert summary.exit_code == 0 and collector.aborts == [] and len(collector.calls) == 7


def test_time_limit_saves_the_item_in_progress_and_stops_with_exit_0(env):
    clock = {"t": 0.0}

    def advance(user, ymd, include_replies):
        clock["t"] += 60
        return ok_result(user, ymd)

    dates = dates_n(6)
    collector = env.collector(default=advance)
    summary = env.run(collector, env.store(), dates=dates, max_minutes=2.5, monotonic=lambda: clock["t"])
    # 0초 시작 -> 60초 -> 120초 -> 180초. 3번째 건은 150초 한도 안에서 시작해 끝까지 저장하고, 4번째부터 하지 않는다.
    assert len(collector.calls) == 3
    assert summary.exit_code == 0 and summary.stop_reason == "max_minutes"
    assert sorted(env.entries()) == dates[:3]
    assert os.path.isfile(env.local_path(dates[2]))
    assert collector.closed == 1


def test_time_limit_reached_while_waiting_between_items_skips_next_item(env):
    clock = {"t": 0.0}

    def long_sleep(seconds):
        clock["t"] += 1000

    dates = dates_n(3)
    collector = env.collector()
    summary = env.run(collector, env.store(), dates=dates, max_minutes=1, monotonic=lambda: clock["t"],
                      sleep=long_sleep)
    assert len(collector.calls) == 1
    assert summary.exit_code == 0 and sorted(env.entries()) == dates[:1]


def test_time_limit_not_reached_processes_everything(env):
    collector = env.collector()
    summary = env.run(collector, env.store(), dates=dates_n(4), max_minutes=10, monotonic=lambda: 0.0)
    assert len(collector.calls) == 4 and summary.stop_reason is None


def test_stop_requested_from_start_exits_1_and_processes_nothing(env):
    collector = env.collector()
    summary = env.run(collector, env.store(), dates=dates_n(3), stop_requested=lambda: True)
    assert summary.exit_code == 1 and summary.stop_reason == "signal" and collector.calls == []


def test_stop_requested_during_item_finishes_and_saves_that_item_then_exits_1(env):
    flag = {"stop": False}

    def collect_and_request_stop(user, ymd, include_replies):
        flag["stop"] = True
        return ok_result(user, ymd)

    dates = dates_n(3)
    collector = env.collector(default=collect_and_request_stop)
    summary = env.run(collector, env.store(), dates=dates, stop_requested=lambda: flag["stop"])
    assert summary.exit_code == 1 and len(collector.calls) == 1
    assert sorted(env.entries()) == dates[:1] and collector.closed == 1


def test_sigterm_through_main_stops_gracefully_with_exit_1_and_restores_handlers(env):
    dates_argv = ["--usernames", USER, "--start-ymd", "20261101", "--end-ymd", "20261103",
                  "--delay-min", "0", "--delay-max", "0"]
    before = {sig: signal.getsignal(sig) for sig in (signal.SIGINT, signal.SIGTERM)}

    def send_sigterm(user, ymd, include_replies):
        os.kill(os.getpid(), signal.SIGTERM)
        return ok_result(user, ymd)

    collector = env.collector(default=send_sigterm)
    assert hist.main(dates_argv, collector=collector, store=env.store()) == 1
    assert len(collector.calls) == 1
    assert {sig: signal.getsignal(sig) for sig in before} == before


def test_main_returns_zero_when_some_items_remain_error(env):
    collector = env.collector(results={"20261210": err_result()})
    code, _, _ = run_main(env, ["--usernames", USER], collector=collector)
    assert code == 0


# ------------------------------------------------------------------ 15. 처리 순서와 대기


def test_processing_order_is_user_major_and_oldest_date_first(env):
    dates = dates_n(3)
    collector = env.collector()
    env.run(collector, env.store(), users=["aa", "bb"], dates=dates)
    assert collector.collected == [(u, d) for u in ("aa", "bb") for d in dates]


def test_main_processes_dates_oldest_first(env):
    collector = env.collector()
    argv = ["--usernames", "aa,bb", "--start-ymd", "20261101", "--end-ymd", "20261103",
            "--delay-min", "0", "--delay-max", "0"]
    assert hist.main(argv, collector=collector, store=env.store()) == 0
    assert collector.collected == [(u, d) for u in ("aa", "bb") for d in ("20261101", "20261102", "20261103")]


def test_wait_only_between_collections_not_before_first(env):
    collector = env.collector()
    env.run(collector, env.store(), users=["aa", "bb"], dates=dates_n(2), delay_range=(1.5, 2.5))
    collect_and_sleep = [e for e in env.events if e in ("collect", "sleep")]
    assert collect_and_sleep == ["collect", "sleep", "collect", "sleep", "collect", "sleep", "collect"]
    assert env.uniform_args == [(1.5, 2.5)] * 3
    assert env.sleeps == [1.5] * 3


def test_wait_is_not_added_for_skipped_items(env):
    dates = dates_n(4)
    env.write_state({dates[0]: {"status": "ok", "posts": 1, "gcs": "none", "include_replies": False,
                                "updated_at": "x"},
                     dates[2]: {"status": "empty", "posts": 0, "gcs": "none", "include_replies": False,
                                "updated_at": "x"}})
    collector = env.collector()
    env.run(collector, env.store(), dates=dates)
    assert collector.collected == [(USER, dates[1]), (USER, dates[3])]
    assert len(env.sleeps) == 1


def test_single_collection_never_waits(env):
    env.run(env.collector(), env.store(), dates=["20261101"])
    assert env.sleeps == []


# ------------------------------------------------------------------ 16. 다른 유저 게시글 제거


def test_posts_by_other_users_are_removed_case_insensitive(env):
    ymd = "20261101"
    mine = make_post("KakaShiii111", ymd, 1)       # 대소문자가 달라도 같은 유저
    other = make_post("someone_else", ymd, 2)
    mine2 = make_post(USER, ymd, 3)
    broken = {"url": "https://x.com/i/ads/123", "created_at": f"2026-11-01T10:00:00.000Z", "text": "ad"}
    result = hist.CollectResult(hist.STATUS_OK, posts=[mine, other, broken, mine2])
    store = env.store()
    env.run(env.collector(default=result), store, dates=[ymd], execute=True)
    with open(env.local_path(ymd), encoding="utf-8") as f:
        assert json.load(f)["data"] == [mine, mine2]
    assert store.uploaded_posts() == [mine, mine2]
    assert env.entries()[ymd]["posts"] == 2


def test_only_other_users_posts_means_empty_without_file(env):
    ymd = "20261101"
    result = hist.CollectResult(hist.STATUS_OK, posts=[make_post("someone_else", ymd, 1)])
    store = env.store()
    env.run(env.collector(default=result), store, dates=[ymd], execute=True)
    assert env.entries()[ymd]["status"] == "empty"
    assert not os.path.exists(env.local_path(ymd)) and store.uploads == []


# ------------------------------------------------------------------ 17. GCS 없이 미리보기 (--no-gcs)


NO_GCS_ARGV = ["--usernames", USER, "--start-ymd", "20261209", "--end-ymd", "20261210",
               "--delay-min", "0", "--delay-max", "0", "--no-gcs"]


def warnings_in(caplog):
    return [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]


def test_no_gcs_main_does_not_create_store_or_gcs_client(env, monkeypatch, caplog):
    """--no-gcs 이면 store 를 주입하지 않아도 create_store·storage.Client 를 부르지 않고 미리보기를 끝까지 한다."""
    client_calls = []

    def forbid_client(*args, **kwargs):
        client_calls.append((args, kwargs))
        raise RuntimeError("테스트에서 storage.Client 를 만들면 안 된다")
    monkeypatch.setattr(gcs_storage, "Client", forbid_client)

    collector = env.collector()
    with caplog.at_level("INFO"):
        code = hist.main(NO_GCS_ARGV, collector=collector, store=None)
    assert code == 0 and client_calls == []  # create_store 는 isolate 픽스처가 막는다
    assert collector.collected == [(USER, "20261209"), (USER, "20261210")]
    with open(hist.state_path(USER), encoding="utf-8") as f:
        entries = json.load(f)["dates"]
    assert {ymd: (e["status"], e["gcs"]) for ymd, e in entries.items()} == \
        {"20261209": ("ok", "none"), "20261210": ("ok", "none")}
    assert all("compare" not in e for e in entries.values())
    assert warnings_in(caplog) == []


def test_no_gcs_with_execute_is_rejected_with_exit_1(env, capsys):
    collector = env.collector()
    assert hist.main(NO_GCS_ARGV + ["--execute"], collector=collector, store=None) == 1
    assert collector.calls == [] and collector.started == 0 and env.events == []
    assert not os.path.exists(hist.WORK_DIR)
    assert "--no-gcs 는 --execute 와 함께 쓸 수 없습니다" in capsys.readouterr().err


def test_no_gcs_turns_on_local_cookies_and_never_touches_store(env, monkeypatch, caplog):
    """--local-cookies 없이 --no-gcs 만 줘도 쿠키를 내려받지 않고, 주입한 store 도 전혀 쓰지 않는다."""
    seen = {}
    real_run_history = hist.run_history

    def spy_run_history(*args, **kwargs):
        seen.update(kwargs)
        return real_run_history(*args, **kwargs)
    monkeypatch.setattr(hist, "run_history", spy_run_history)

    collector = env.collector()
    # 쿠키 다운로드를 부르면 실패해 종료 코드 1 이 되도록 둔다
    store = env.store(cookies_ok=False, files={("20261209", USER): ([make_post(USER, "20261209", 9)], 3)})
    with caplog.at_level("INFO"):
        code = hist.main(NO_GCS_ARGV, collector=collector, store=store)
    assert code == 0
    assert seen["local_cookies"] is True and seen["no_gcs"] is True and seen["execute"] is False
    assert store.cookie_calls == 0 and store.uploads == []
    assert env.events == ["start", "collect", "collect", "close"]  # read·cookies·upload 없음
    assert "--local-cookies 를 자동으로 켭니다" in caplog.text


def test_no_gcs_preview_skips_compare_and_records_state_like_preview(env, tmp_path, caplog):
    """
    --no-gcs 미리보기는 GCS 기존 파일이 있어도 읽지 않는다. 비교 생략은 INFO 1번만 남기고 경고는 없다.
    상태 파일·로컬 파일은 GCS 에 기존 파일이 없을 때의 일반 미리보기와 같다.
    """
    d = dates_n(3)
    results = {d[0]: ok_result(USER, d[0], 2), d[1]: hist.CollectResult(hist.STATUS_EMPTY),
               d[2]: ok_result(USER, d[2], 1)}
    files = {(ymd, USER): ([make_post(USER, ymd, 7)], 5) for ymd in d}
    store = env.store(files=files)
    with caplog.at_level("INFO"):
        summary = env.run(env.collector(results=dict(results)), store, dates=d, local_cookies=True, no_gcs=True)
    assert summary.exit_code == 0 and store.uploads == []
    assert "read" not in env.events and "cookies" not in env.events
    assert caplog.text.count("GCS 비교 생략(--no-gcs)") == 1
    assert warnings_in(caplog) == []
    assert "수집 결과 (미리보기 --no-gcs)" in caplog.text

    entries = env.entries()
    assert {ymd: (e["status"], e["posts"], e["gcs"]) for ymd, e in entries.items()} == \
        {d[0]: ("ok", 2, "none"), d[1]: ("empty", 0, "none"), d[2]: ("ok", 1, "none")}
    assert all("compare" not in e for e in entries.values())
    assert os.path.exists(env.local_path(d[0])) and not os.path.exists(env.local_path(d[1]))

    # GCS 에 기존 파일이 없을 때의 일반 미리보기와 상태 파일·로컬 파일이 같다
    normal = Env(tmp_path / "normal")
    normal.run(normal.collector(results=dict(results)), normal.store(), dates=d)
    assert normal.state() == env.state()
    for ymd in (d[0], d[2]):
        with open(normal.local_path(ymd), "rb") as a, open(env.local_path(ymd), "rb") as b:
            assert a.read() == b.read()


def test_no_gcs_preview_then_execute_uploads_local_files_without_recollecting(env):
    """--no-gcs 로 수집한 상태·로컬 파일을 그대로 두고 --execute 로 실행하면 ok 건은 검색 없이 올리고 empty 는 건너뛴다."""
    d = dates_n(2)
    env.run(env.collector(results={d[1]: hist.CollectResult(hist.STATUS_EMPTY)}), None, dates=d,
            local_cookies=True, no_gcs=True)

    second, store = env.collector(), env.store()
    summary = env.run(second, store, dates=d, execute=True)
    assert summary.exit_code == 0 and second.calls == [] and second.started == 0
    assert store.cookie_calls == 0
    assert [(u["ymd"], u["if_generation_match"]) for u in store.uploads] == [(d[0], 0)]
    assert store.uploaded_posts(0) == [make_post(USER, d[0], 1)]
    assert env.entries()[d[0]]["gcs"] == "uploaded" and env.entries()[d[1]]["status"] == "empty"


@pytest.mark.parametrize("kwargs", [dict(execute=True, local_cookies=True), dict(execute=False, local_cookies=False)],
                         ids=["execute", "GCS 쿠키"])
def test_run_history_rejects_no_gcs_with_options_that_need_gcs(env, kwargs):
    collector = env.collector()
    with pytest.raises(ValueError):
        env.run(collector, None, dates=dates_n(1), no_gcs=True, **kwargs)
    assert collector.calls == [] and collector.started == 0
    assert not os.path.exists(env.state_file())


class UntouchableStore:
    """--no-gcs 에 넘겨도 어떤 속성·메서드도 쓰면 안 되는 저장소. 접근은 기록하고 AssertionError 를 올린다."""

    def __init__(self):
        object.__setattr__(self, "touched", [])

    def __getattr__(self, name):
        self.touched.append(name)
        raise AssertionError(f"--no-gcs 인데 store.{name} 에 접근했다")


def test_no_gcs_error_incomplete_empty_ok_never_touch_store(env, caplog):
    """ok·empty·incomplete·error 모든 결과 분기에서 store 를 쓰지 않고, 재실행은 error·incomplete 만 다시 수집한다."""
    d = dates_n(5)
    results = {d[0]: ok_result(USER, d[0], 2), d[1]: hist.CollectResult(hist.STATUS_EMPTY),
               d[2]: hist.CollectResult(hist.STATUS_INCOMPLETE, detail="scroll limit"), d[3]: err_result("boom"),
               d[4]: ok_result(USER, d[4], 1)}
    store = UntouchableStore()
    with caplog.at_level("INFO"):
        summary = env.run(env.collector(results=dict(results)), store, dates=d, local_cookies=True, no_gcs=True)
    assert summary.exit_code == 0 and store.touched == []
    assert {ymd: e["status"] for ymd, e in env.entries().items()} == \
        {d[0]: "ok", d[1]: "empty", d[2]: "incomplete", d[3]: "error", d[4]: "ok"}
    assert all(e["gcs"] == "none" and "compare" not in e for e in env.entries().values())
    # 경고 이상은 incomplete 1건, error 1건, 끝 요약 1건뿐이다 (GCS 비교 생략 때문에 유저·일자마다 경고가 쏟아지지 않음)
    assert len(warnings_in(caplog)) == 3

    second = env.collector()
    summary = env.run(second, store, dates=d, local_cookies=True, no_gcs=True)
    assert summary.exit_code == 0 and store.touched == []
    assert second.collected == [(USER, d[2]), (USER, d[3])]


def test_no_gcs_rerun_ignores_gcs_state_from_earlier_execute_and_never_uploads(env):
    """같은 장비에서 --execute 로 올린 기록(uploaded·skipped)이 있어도 --no-gcs 재실행은 건너뛰고 store 를 쓰지 않는다."""
    d = dates_n(3)
    now = "2026-12-11T05:00:00Z"
    env.write_state({d[0]: dict(status="ok", posts=1, gcs="uploaded", include_replies=False, updated_at=now),
                     d[1]: dict(status="ok", posts=1, gcs="skipped", include_replies=False, updated_at=now),
                     d[2]: dict(status="ok", posts=1, gcs="none", include_replies=False, updated_at=now)})
    for ymd in d:
        env.write_local(ymd, [make_post(USER, ymd, 1)])
    store, collector = UntouchableStore(), env.collector()
    summary = env.run(collector, store, dates=d, local_cookies=True, no_gcs=True, on_exists=hist.ON_EXISTS_MERGE)
    assert summary.exit_code == 0 and store.touched == [] and collector.calls == [] and collector.started == 0
    assert summary.reflected == 0


def test_no_gcs_stop_paths_never_touch_store(env):
    """로그인 실패·연속 실패 중단·종료 신호·시간 한도 경로에서도 store 를 쓰지 않는다."""
    store = UntouchableStore()

    failed = env.collector(start_ok=False)
    assert env.run(failed, store, dates=dates_n(2), local_cookies=True, no_gcs=True).exit_code == 1
    assert failed.calls == [] and failed.closed == 1

    fails = env.collector(default=err_result())
    summary = env.run(fails, store, dates=dates_n(6, "20261201"), local_cookies=True, no_gcs=True)
    assert summary.exit_code == 1 and summary.stop_reason == "consecutive_failures" and len(fails.aborts) == 1

    signalled = env.collector()
    summary = env.run(signalled, store, dates=dates_n(3, "20261120"), local_cookies=True, no_gcs=True,
                      stop_requested=lambda: True)
    assert summary.exit_code == 1 and signalled.calls == []

    clock = iter([0, 0, 10 ** 6, 10 ** 6, 10 ** 6, 10 ** 6])
    limited = env.collector()
    summary = env.run(limited, store, dates=dates_n(3, "20261125"), local_cookies=True, no_gcs=True,
                      max_minutes=1, monotonic=lambda: next(clock))
    assert summary.exit_code == 0 and summary.stop_reason == "max_minutes" and len(limited.calls) == 1
    assert store.touched == []


def test_no_gcs_include_replies_change_recollects_without_store(env):
    d = dates_n(2)
    store = UntouchableStore()
    env.run(env.collector(), store, dates=d, local_cookies=True, no_gcs=True)
    again = env.collector()
    env.run(again, store, dates=d, local_cookies=True, no_gcs=True, include_replies=True)
    assert again.calls == [(USER, d[0], True), (USER, d[1], True)] and store.touched == []
    assert all(e["include_replies"] is True for e in env.entries().values())


def test_no_gcs_preview_to_server_execute_through_main(env, tmp_path, monkeypatch):
    """
    main() 으로 --no-gcs 수집 -> data/tweet_history 폴더 통째 복사(다른 장비) -> --no-gcs 없이 --execute.
    ok 날은 검색·브라우저·쿠키 다운로드 없이 로컬 파일로 올리고, empty 날은 건너뛴다.
    """
    import shutil
    laptop, server = str(tmp_path / "laptop"), str(tmp_path / "server")
    argv = ["--usernames", USER, "--start-ymd", "20261207", "--end-ymd", "20261209", "--delay-min", "0",
            "--delay-max", "0"]
    monkeypatch.setattr(hist, "WORK_DIR", laptop)
    first = env.collector(results={"20261208": hist.CollectResult(hist.STATUS_EMPTY)})
    assert hist.main(argv + ["--no-gcs"], collector=first, store=None) == 0
    assert first.collected == [(USER, "20261207"), (USER, "20261208"), (USER, "20261209")]

    shutil.copytree(laptop, server)
    monkeypatch.setattr(hist, "WORK_DIR", server)
    second, store = env.collector(), env.store()
    assert hist.main(argv + ["--execute"], collector=second, store=store) == 0
    assert second.calls == [] and second.started == 0 and store.cookie_calls == 0
    assert sorted(u["ymd"] for u in store.uploads) == ["20261207", "20261209"]
    assert all(u["if_generation_match"] == 0 for u in store.uploads)
    assert store.uploaded_posts(0) == [make_post(USER, "20261207", 1)]
    with open(os.path.join(server, "state", f"{USER}.json"), encoding="utf-8") as f:
        entries = json.load(f)["dates"]
    assert {ymd: e["gcs"] for ymd, e in entries.items() if e["status"] == "ok"} == \
        {"20261207": "uploaded", "20261209": "uploaded"}


def test_without_no_gcs_preview_still_compares_with_gcs(env, caplog):
    """--no-gcs 가 없으면 기존 미리보기대로 GCS 기존 파일을 읽어 비교를 상태 파일에 남긴다(회귀 확인)."""
    d = dates_n(2)
    store = env.store(files={(d[0], USER): ([make_post(USER, d[0], 1), make_post(USER, d[0], 9)], 4)})
    with caplog.at_level("INFO"):
        env.run(env.collector(results={d[0]: ok_result(USER, d[0], 2)}), store, dates=d)
    assert "GCS 비교 생략" not in caplog.text and "미리보기 --no-gcs" not in caplog.text
    assert env.events.count("read") == 2 and store.uploads == []
    assert env.entries()[d[0]]["compare"] == {"common": 1, "search_only": 1, "existing_only": 1}


# ------------------------------------------------------------------ 보조 함수와 GCS 저장소 어댑터


def test_merge_posts_keeps_existing_order_and_does_not_mutate_inputs():
    existing = [{"url": "u2", "text": "b"}, {"url": "u1", "text": "a"}]
    new = [{"url": "u1", "text": "changed"}, {"url": "u3"}, {"url": "u3", "text": "dup"}]
    snapshot = json.loads(json.dumps([existing, new]))
    merged, added = hist.merge_posts(existing, new)
    assert merged == [{"url": "u2", "text": "b"}, {"url": "u1", "text": "a"}, {"url": "u3"}] and added == 1
    assert [existing, new] == snapshot


def test_compare_post_urls_buckets():
    result = hist.compare_post_urls([{"url": "a"}, {"url": "b"}], [{"url": "b"}, {"url": "c"}])
    assert result == {"common": ["b"], "search_only": ["a"], "existing_only": ["c"]}


def test_gcs_store_read_posts_missing_returns_none():
    bucket = MagicMock()
    bucket.get_blob.return_value = None
    assert hist.GcsHistoryStore(bucket).read_posts("20261101", USER) is None
    bucket.get_blob.assert_called_once_with(f"news_data/20261101/{USER}_posts.json")


def test_gcs_store_read_posts_returns_posts_and_generation():
    bucket = MagicMock()
    blob = MagicMock()
    blob.generation = 42
    blob.download_as_bytes.return_value = json.dumps({"data": [{"url": "a"}]}).encode()
    bucket.get_blob.return_value = blob
    result = hist.GcsHistoryStore(bucket).read_posts("20261101", USER)
    assert result.posts == [{"url": "a"}] and result.generation == 42
    blob.download_as_bytes.assert_called_once_with(if_generation_match=42)


@pytest.mark.parametrize("content", [b"{not json", b'{"data": "x"}', b'{"data": [1]}', b"[]"])
def test_gcs_store_read_posts_malformed_raises_format_error(content):
    bucket = MagicMock()
    blob = MagicMock()
    blob.generation = 1
    blob.download_as_bytes.return_value = content
    bucket.get_blob.return_value = blob
    with pytest.raises(hist.PostsFormatError):
        hist.GcsHistoryStore(bucket).read_posts("20261101", USER)


def test_gcs_store_upload_posts_uses_generation_condition_and_maps_precondition_failed():
    bucket = MagicMock()
    bucket.name = "bkt"
    blob = MagicMock()
    bucket.blob.return_value = blob
    store = hist.GcsHistoryStore(bucket)
    uri = store.upload_posts("20261101", USER, b"{}", if_generation_match=0)
    assert uri == f"gs://bkt/news_data/20261101/{USER}_posts.json"
    bucket.blob.assert_called_once_with(f"news_data/20261101/{USER}_posts.json")
    assert blob.upload_from_string.call_args.kwargs["if_generation_match"] == 0

    blob.upload_from_string.side_effect = PreconditionFailed("412")
    with pytest.raises(hist.ConcurrentModificationError):
        store.upload_posts("20261101", USER, b"{}", if_generation_match=5)


@pytest.mark.parametrize("ret,exc,expected", [(0, None, True), (1, None, False), (2, None, False),
                                              (None, RuntimeError("x"), False)])
def test_gcs_store_download_cookies(ret, exc, expected):
    with patch.object(hist.gcs_download_json, "download_gcs_to_local",
                      side_effect=exc, return_value=ret) as download:
        assert hist.GcsHistoryStore(MagicMock()).download_cookies() is expected
    kwargs = download.call_args.kwargs
    assert kwargs["file_name"] == "tweet_cookies.json"
    assert kwargs["bucket_name"] == "gcs-private-pjt-data"
    assert (kwargs["gcs_base_path"], kwargs["date_str"]) == ("config", "20000101")


# ------------------------------------------------------------------ 18. 업로드만 (--upload-only), 작업 폴더 (--work-dir)
# 기대값은 doc/plans/DEV_PLAN_TWEET_NOLOGIN_COLLECT_20261219.md 3.2 절과 4장 단계 B 에서 가져온다.
# 업로드만 모드는 쿠키를 내려받지 않고, 수집기를 만들거나 부르지 않으며, 검색하지 않는다.


OLD_UPDATED_AT = "2026-12-01T00:00:00Z"
UPLOAD_ARGV = ["--usernames", USER, "--start-ymd", "20261101", "--end-ymd", "20261105", "--upload-only"]


def state_entry(status, posts=0, gcs="none", include_replies=False, **extra):
    entry = dict(status=status, posts=posts, gcs=gcs, include_replies=include_replies, updated_at=OLD_UPDATED_AT)
    entry.update(extra)
    return entry


def ok_entry(posts=1, gcs="none", include_replies=False, **extra):
    return state_entry("ok", posts, gcs, include_replies, **extra)


def prepare_upload_dir(env, dates):
    """
    업로드만 모드의 표준 작업 폴더 (일자 5개)
      d0 ok·gcs none·로컬 파일 2건 -> 올림
      d1 empty                      -> 건너뜀
      d2 ok·gcs uploaded            -> 건너뜀
      d3 기록 없음                  -> 받지 못함 (no_state)
      d4 ok·gcs none·로컬 파일 1건 -> 올림
    """
    env.write_state({dates[0]: ok_entry(2), dates[1]: state_entry("empty"), dates[2]: ok_entry(1, gcs="uploaded"),
                     dates[4]: ok_entry(1)})
    env.write_local(dates[0], [make_post(USER, dates[0], 1), make_post(USER, dates[0], 2)])
    env.write_local(dates[2], [make_post(USER, dates[2], 1)])
    env.write_local(dates[4], [make_post(USER, dates[4], 1)])


def capture_run_history(monkeypatch):
    """main 이 run_history 에 넘긴 위치 인자·키워드 인자와 돌려받은 RunSummary 를 기록한다"""
    seen = {}
    real_run_history = hist.run_history

    def spy(*args, **kwargs):
        seen["args"], seen["kwargs"] = args, kwargs
        seen["summary"] = real_run_history(*args, **kwargs)
        return seen["summary"]
    monkeypatch.setattr(hist, "run_history", spy)
    return seen


def summary_records(caplog):
    return [r for r in caplog.records if r.getMessage().startswith("수집 결과 (")]


def test_upload_only_main_uploads_ok_none_items_without_collector_or_cookies(env, monkeypatch):
    """
    1. --upload-only --execute 는 collector 를 주지 않아도 SearchCollector()(isolate 가 막음)·쿠키 다운로드·브라우저 없이
       ok·gcs none·로컬 파일 있음 건만 올리고 상태를 uploaded 로 바꾼다.
    """
    d = dates_n(5)
    prepare_upload_dir(env, d)
    seen = capture_run_history(monkeypatch)
    store = env.store(cookies_ok=False)   # 쿠키를 내려받으려 하면 실패하도록 둔다
    code = hist.main(UPLOAD_ARGV + ["--execute", "--work-dir", env.work_dir], store=store)
    assert code == 0
    assert seen["args"][2] is None                       # 수집기를 만들지 않음
    assert seen["kwargs"]["upload_only"] is True and seen["kwargs"]["execute"] is True
    assert store.cookie_calls == 0 and "cookies" not in env.events
    assert [(u["ymd"], u["if_generation_match"]) for u in store.uploads] == [(d[0], 0), (d[4], 0)]
    assert store.uploaded_posts(0) == [make_post(USER, d[0], 1), make_post(USER, d[0], 2)]
    entries = env.entries()
    assert {ymd: e["gcs"] for ymd, e in entries.items()} == \
        {d[0]: "uploaded", d[1]: "none", d[2]: "uploaded", d[4]: "uploaded"}
    assert entries[d[0]] == ok_entry(2, gcs="uploaded", updated_at=FIXED_NOW_STR)
    assert entries[d[2]] == ok_entry(1, gcs="uploaded")  # 이미 올린 건은 그대로
    assert d[3] not in entries                           # 받지 못한 건은 상태 파일에 기록하지 않음
    assert seen["summary"].not_collected == [(USER, d[3], "no_state")]


def test_upload_only_collect_items_are_not_collected_and_reasons_are_recorded(env):
    """
    2. 기록 없음·error·incomplete·알 수 없는 상태·답글 설정 다름·ok 인데 로컬 파일 없음 건은
       collect_day·start·GCS 기존 파일 확인 없이 summary.not_collected 에 사유와 함께 남고 상태도 바뀌지 않는다.
    """
    d = dates_n(8)
    entries = {d[1]: state_entry("error", detail="boom"), d[2]: state_entry("incomplete", detail="limit"),
               d[3]: ok_entry(1, include_replies=True), d[4]: state_entry("empty", include_replies=True),
               d[5]: ok_entry(1),                       # 로컬 파일 없음
               d[6]: {"posts": 0, "gcs": "none"},        # status 가 없는 항목 (알 수 없는 상태)
               d[7]: ok_entry(1)}
    env.write_state(entries)
    env.write_local(d[3], [make_post(USER, d[3], 1)])
    env.write_local(d[7], [make_post(USER, d[7], 1)])
    collector, store = env.collector(), env.store()
    summary = env.run(collector, store, dates=d, execute=True, upload_only=True)

    assert collector.calls == [] and collector.started == 0 and collector.closed == 0
    assert store.cookie_calls == 0 and env.sleeps == []
    assert summary.not_collected == [(USER, d[0], "no_state"), (USER, d[1], "not_finished"),
                                     (USER, d[2], "not_finished"), (USER, d[3], "replies_mismatch"),
                                     (USER, d[4], "replies_mismatch"), (USER, d[5], "local_missing"),
                                     (USER, d[6], "not_finished")]
    # 받지 못한 건은 GCS 기존 파일도 확인하지 않는다 (--on-exists skip 이지만 read 는 올린 d7 의 1번뿐)
    assert env.events == ["read", "upload"]
    assert [u["ymd"] for u in store.uploads] == [d[7]]
    assert summary.exit_code == 0 and summary.stop_reason is None
    assert summary.existing_skipped == [] and sum(summary.collected.values()) == 0 and summary.processed == [(USER, d[7])]
    after = env.entries()
    assert {ymd: after[ymd] for ymd in entries if ymd != d[7]} == {ymd: e for ymd, e in entries.items() if ymd != d[7]}


def test_upload_only_run_history_accepts_none_collector(env):
    """3. collector=None 이어도 받지 못할 건과 올릴 건이 섞인 실행이 예외 없이 끝난다."""
    d = dates_n(3)
    env.write_state({d[1]: ok_entry(1)})
    env.write_local(d[1], [make_post(USER, d[1], 1)])
    store = env.store()
    summary = env.run(None, store, dates=d, execute=True, upload_only=True)
    assert summary.exit_code == 0 and summary.stop_reason is None
    assert [u["ymd"] for u in store.uploads] == [d[1]]
    assert summary.not_collected == [(USER, d[0], "no_state"), (USER, d[2], "no_state")]


@pytest.mark.parametrize("on_exists", ["merge", "skip"])
def test_upload_only_gcs_skipped_item_follows_on_exists(env, on_exists):
    """4. gcs skipped 건은 --on-exists merge 면 로컬 파일로 병합해 올리고, skip 이면 GCS 를 읽지도 않고 그대로 둔다."""
    ymd = "20261101"
    existing = [make_post(USER, ymd, 9)]
    env.write_state({ymd: ok_entry(2, gcs="skipped")})
    env.write_local(ymd, [make_post(USER, ymd, 1), make_post(USER, ymd, 9)])
    store = env.store(files={(ymd, USER): (existing, 7)})
    summary = env.run(None, store, dates=[ymd], execute=True, upload_only=True, on_exists=on_exists)
    assert summary.exit_code == 0 and summary.not_collected == []
    if on_exists == "merge":
        assert [(u["ymd"], u["if_generation_match"]) for u in store.uploads] == [(ymd, 7)]
        assert store.uploaded_posts() == existing + [make_post(USER, ymd, 1)]
        assert env.entries()[ymd]["gcs"] == "merged" and summary.reflected == 1
    else:
        assert store.uploads == [] and env.events == []
        assert env.entries()[ymd] == ok_entry(2, gcs="skipped")
        assert summary.planned[hist.ACTION_SKIP] == 1 and summary.reflected == 0


def test_upload_only_preview_via_main_touches_no_gcs_and_changes_nothing(env, monkeypatch, caplog):
    """
    5. --execute 없는 --upload-only (업로드 미리보기): create_store·SearchCollector 없이(isolate 가 막음) 올릴 건만 세고
       파일·상태를 바꾸지 않으며 종료 코드 0 이다.
    """
    d = dates_n(5)
    prepare_upload_dir(env, d)
    before = snapshot_tree(env.work_dir)
    seen = capture_run_history(monkeypatch)
    with caplog.at_level("INFO"):
        code = hist.main(UPLOAD_ARGV + ["--work-dir", env.work_dir])
    assert code == 0
    assert seen["args"][2] is None and seen["args"][3] is None   # 수집기·GCS 저장소를 만들지 않음
    summary = seen["summary"]
    assert summary.upload_planned == 2 and summary.reflected == 0 and summary.gcs_failures == 0
    assert sum(summary.gcs_results.values()) == 0 and summary.processed == []
    assert summary.not_collected == [(USER, d[3], "no_state")]
    assert snapshot_tree(env.work_dir) == before
    assert f"[{USER} {d[0]}] 올릴 건 (미리보기, 게시글 2건)" in caplog.text
    assert f"[{USER} {d[4]}] 올릴 건 (미리보기, 게시글 1건)" in caplog.text


def test_upload_only_preview_never_touches_store_and_counts_merge_candidates(env):
    """5. 업로드 미리보기는 store 가 주어져도 쓰지 않고, --on-exists merge 면 gcs skipped 건도 올릴 건으로 센다."""
    d = dates_n(4)
    env.write_state({d[0]: ok_entry(1), d[1]: ok_entry(1, gcs="skipped"), d[2]: ok_entry(1, gcs="merged"),
                     d[3]: state_entry("error")})
    for ymd in d[:3]:
        env.write_local(ymd, [make_post(USER, ymd, 1)])
    before = snapshot_tree(env.work_dir)
    store = UntouchableStore()
    summary = env.run(None, store, dates=d, upload_only=True, on_exists=hist.ON_EXISTS_MERGE)
    assert summary.exit_code == 0 and store.touched == []
    assert summary.upload_planned == 2 and summary.planned[hist.ACTION_SKIP] == 1
    assert summary.not_collected == [(USER, d[3], "not_finished")]
    assert snapshot_tree(env.work_dir) == before


@pytest.mark.parametrize("extra,message", [
    (["--no-gcs"], "--upload-only 는 --no-gcs 와 함께 쓸 수 없습니다"),
    (["--local-cookies"], "--upload-only 는 --local-cookies 와 함께 쓸 수 없습니다"),
    (["--local-cookies", "--execute"], "--upload-only 는 --local-cookies 와 함께 쓸 수 없습니다"),
], ids=["no-gcs", "local-cookies", "local-cookies execute"])
def test_upload_only_rejects_no_gcs_and_local_cookies_with_exit_1(env, capsys, extra, message):
    """6. --upload-only 와 --no-gcs·--local-cookies 는 인자 오류(종료 코드 1)이고 수집기·저장소에 닿지 않는다."""
    collector, store = env.collector(), env.store()
    assert hist.main(UPLOAD_ARGV + extra, collector=collector, store=store) == 1
    assert env.events == [] and collector.calls == [] and collector.started == 0 and store.cookie_calls == 0
    assert not os.path.exists(hist.WORK_DIR)
    assert message in capsys.readouterr().err


def test_run_history_rejects_upload_only_with_no_gcs(env):
    """6. run_history 도 upload_only 와 no_gcs 를 함께 받지 않는다."""
    with pytest.raises(ValueError):
        env.run(None, None, dates=dates_n(1), upload_only=True, no_gcs=True, local_cookies=True)
    assert not os.path.exists(env.state_file())


def test_work_dir_must_be_an_existing_folder(env, tmp_path, capsys):
    """7. --work-dir 가 없는 폴더이거나 파일이면 어느 모드든 인자 오류(종료 코드 1)이고 폴더를 만들지 않는다."""
    missing = str(tmp_path / "no_such_dir")
    a_file = tmp_path / "a_file"
    a_file.write_text("x", encoding="utf-8")
    collector, store = env.collector(), env.store()
    for work_dir in (missing, str(a_file)):
        for extra in ([], ["--execute"], ["--upload-only"], ["--upload-only", "--execute"]):
            argv = ["--usernames", USER, "--start-ymd", "20261101", "--end-ymd", "20261102",
                    "--work-dir", work_dir] + extra
            assert hist.main(argv, collector=collector, store=store) == 1, (work_dir, extra)
    assert env.events == [] and collector.calls == []
    assert not os.path.exists(missing) and not os.path.exists(hist.WORK_DIR)
    assert "--work-dir" in capsys.readouterr().err


def test_work_dir_is_used_for_state_and_local_files_in_every_mode(env, tmp_path, monkeypatch):
    """
    7. --work-dir 를 주면 수집(미리보기)과 업로드만 모두 그 폴더의 상태·로컬 파일을 쓰고 hist.WORK_DIR 은 건드리지 않는다.
       상대 경로는 절대 경로로 바꿔 넘긴다.
    """
    os.makedirs(env.work_dir)
    monkeypatch.chdir(tmp_path)
    seen = capture_run_history(monkeypatch)
    base = ["--usernames", USER, "--start-ymd", "20261101", "--end-ymd", "20261102",
            "--delay-min", "0", "--delay-max", "0", "--work-dir", "work"]

    collector = env.collector()
    assert hist.main(base, collector=collector, store=env.store()) == 0   # 기존 수집 미리보기
    passed = seen["kwargs"]["work_dir"]
    assert os.path.isabs(passed) and os.path.realpath(passed) == os.path.realpath(env.work_dir)
    assert seen["kwargs"]["upload_only"] is False
    assert collector.collected == [(USER, "20261101"), (USER, "20261102")]
    assert sorted(env.entries()) == ["20261101", "20261102"]
    assert os.path.isfile(env.local_path("20261101"))

    store = env.store()
    assert hist.main(base + ["--upload-only", "--execute"], store=store) == 0
    assert sorted(u["ymd"] for u in store.uploads) == ["20261101", "20261102"]
    assert all(e["gcs"] == "uploaded" for e in env.entries().values())
    assert not os.path.exists(hist.WORK_DIR)


def test_main_without_work_dir_still_uses_work_dir_constant(env, monkeypatch):
    """7. --work-dir 를 주지 않으면 지금처럼 WORK_DIR 을 쓴다 (upload_only=False)."""
    seen = capture_run_history(monkeypatch)
    code, _, _ = run_main(env, ["--usernames", USER])
    assert code == 0
    assert seen["kwargs"]["work_dir"] == hist.WORK_DIR and seen["kwargs"]["upload_only"] is False
    assert os.path.isfile(hist.state_path(USER))


@pytest.mark.parametrize("exc", [RuntimeError("network"), hist.ConcurrentModificationError("conflict")])
def test_upload_only_gcs_failure_exits_1_and_keeps_gcs_none(env, exc):
    """8. 업로드만 모드에서 GCS 반영에 실패하면 다음 건은 계속 올리고 종료 코드 1, 실패한 건의 상태는 gcs none 그대로다."""
    d = dates_n(2)
    env.write_state({ymd: ok_entry(1) for ymd in d})
    for ymd in d:
        env.write_local(ymd, [make_post(USER, ymd, 1)])
    store = env.store()
    store.upload_exc_for[d[0]] = exc
    summary = env.run(None, store, dates=d, execute=True, upload_only=True)
    assert summary.exit_code == 1 and summary.gcs_failures == 1 and summary.stop_reason is None
    assert env.entries()[d[0]] == ok_entry(1)        # 다음 실행에서 다시 올림
    assert env.entries()[d[1]]["gcs"] == "uploaded"


def test_upload_only_unreadable_local_file_at_upload_is_a_gcs_failure(env, monkeypatch):
    """8. 계획 뒤 로컬 파일을 읽지 못하면(경합) 올리지 않고 GCS 반영 실패로 세어 종료 코드 1 이다."""
    ymd = "20261101"
    env.write_state({ymd: ok_entry(1)})
    env.write_local(ymd, [make_post(USER, ymd, 1)])
    real_load = hist.load_local_posts
    calls = {"n": 0}

    def load_once(path):
        calls["n"] += 1
        return real_load(path) if calls["n"] == 1 else None   # 계획 때만 읽힌다
    monkeypatch.setattr(hist, "load_local_posts", load_once)
    store = env.store()
    summary = env.run(None, store, dates=[ymd], execute=True, upload_only=True)
    assert summary.exit_code == 1 and summary.gcs_failures == 1 and store.uploads == []
    assert env.entries()[ymd] == ok_entry(1)


def test_upload_only_preview_unreadable_local_file_is_counted_as_local_missing(env, monkeypatch):
    """5. 업로드 미리보기에서 계획 뒤 로컬 파일을 읽지 못하면 올릴 건에서 빼고 받지 못함(local_missing)으로 센다."""
    ymd = "20261101"
    env.write_state({ymd: ok_entry(1)})
    env.write_local(ymd, [make_post(USER, ymd, 1)])
    real_load = hist.load_local_posts
    calls = {"n": 0}

    def load_once(path):
        calls["n"] += 1
        return real_load(path) if calls["n"] == 1 else None   # 계획 때만 읽힌다
    monkeypatch.setattr(hist, "load_local_posts", load_once)
    summary = env.run(None, UntouchableStore(), dates=[ymd], upload_only=True)
    assert summary.exit_code == 0 and summary.upload_planned == 0
    assert summary.not_collected == [(USER, ymd, "local_missing")]


def test_existing_execute_mode_gcs_failure_still_exits_0(env):
    """8. 기존 --execute 의 종료 코드 규칙은 그대로다 (같은 상황에서 upload_only 가 아니면 0)."""
    d = dates_n(2)
    env.write_state({ymd: ok_entry(1) for ymd in d})
    for ymd in d:
        env.write_local(ymd, [make_post(USER, ymd, 1)])
    store = env.store()
    store.upload_exc_for[d[0]] = RuntimeError("network")
    summary = env.run(env.collector(), store, dates=d, execute=True)
    assert summary.exit_code == 0 and summary.gcs_failures == 1


def test_upload_only_stop_signal_exits_1(env):
    """9. 업로드만 모드에서 종료 신호를 받으면 그 뒤 건은 올리지 않고 종료 코드 1 이다."""
    d = dates_n(3)
    env.write_state({ymd: ok_entry(1) for ymd in d})
    for ymd in d:
        env.write_local(ymd, [make_post(USER, ymd, 1)])
    store = env.store()
    summary = env.run(None, store, dates=d, execute=True, upload_only=True,
                      stop_requested=lambda: len(store.uploads) >= 1)
    assert summary.exit_code == 1 and summary.stop_reason == "signal"
    assert [u["ymd"] for u in store.uploads] == [d[0]]
    assert env.entries()[d[1]] == ok_entry(1) and env.entries()[d[2]] == ok_entry(1)


def test_upload_only_sigterm_through_main_exits_1_and_restores_handlers(env):
    """9. main 으로 실행 중 SIGTERM 을 받으면 처리 중인 건까지 올리고 종료 코드 1, 신호 처리기는 되돌린다."""
    d = dates_n(5)
    prepare_upload_dir(env, d)
    before = {sig: signal.getsignal(sig) for sig in (signal.SIGINT, signal.SIGTERM)}

    class SigtermStore(FakeStore):
        def upload_posts(self, ymd, user, content, if_generation_match):
            uri = super().upload_posts(ymd, user, content, if_generation_match)
            os.kill(os.getpid(), signal.SIGTERM)
            return uri

    store = SigtermStore(events=env.events)
    assert hist.main(UPLOAD_ARGV + ["--execute", "--work-dir", env.work_dir], store=store) == 1
    assert [u["ymd"] for u in store.uploads] == [d[0]]
    assert env.entries()[d[0]]["gcs"] == "uploaded" and env.entries()[d[4]]["gcs"] == "none"
    assert {sig: signal.getsignal(sig) for sig in before} == before


def prepare_summary_dir(env, d):
    """요약 로그 확인용: d0 올림, d1 error, d2 답글 설정 다름, d3 ok 인데 로컬 파일 없음, d4 기록 없음"""
    env.write_state({d[0]: ok_entry(1), d[1]: state_entry("error"), d[2]: ok_entry(1, include_replies=True),
                     d[3]: ok_entry(1)})
    env.write_local(d[0], [make_post(USER, d[0], 1)])
    env.write_local(d[2], [make_post(USER, d[2], 1)])


def test_upload_only_summary_log_appends_not_collected_counts(env, caplog):
    """10. 요약 로그는 '수집 결과 (업로드만 실행): ' 로 시작하고 기존 형식 뒤에 받지 못함 건수가 붙으며, 받지 못함이 있으면 WARNING 이다."""
    d = dates_n(5)
    prepare_summary_dir(env, d)
    with caplog.at_level("INFO"):
        env.run(None, env.store(), dates=d, execute=True, upload_only=True)
    [record] = summary_records(caplog)
    message = record.getMessage()
    assert record.levelno == logging.WARNING
    assert message.startswith(
        "수집 결과 (업로드만 실행): 대상 5건 [ok 3, empty 0, incomplete 0, error 1, 검색 생략(GCS 기존 파일) 0, 미수집 1], "
        "GCS(ok 건) [uploaded 1, merged 0, skipped 0, none 2], "
        "이번 실행 [수집 0건, 반영만 1건, GCS 기존 파일이 있어 검색하지 않음 0건, 건너뜀 0건, GCS 반영 실패 0건], "
        "받지 못함 4건 (상태 없음 1, 미완료 1, 답글 설정 다름 1, 로컬 파일 없음 1)")
    assert "올릴 건" not in message and "다시 수집합니다" not in message


def test_upload_only_preview_summary_log_has_upload_planned(env, caplog):
    """10. 업로드 미리보기의 요약 로그는 '수집 결과 (업로드만 미리보기): ' 로 시작하고 받지 못함 뒤에 올릴 건 수가 붙는다."""
    d = dates_n(5)
    prepare_summary_dir(env, d)
    with caplog.at_level("INFO"):
        env.run(None, None, dates=d, upload_only=True)
    [record] = summary_records(caplog)
    assert record.levelno == logging.WARNING
    assert record.getMessage().startswith(
        "수집 결과 (업로드만 미리보기): 대상 5건 [ok 3, empty 0, incomplete 0, error 1, 검색 생략(GCS 기존 파일) 0, "
        "미수집 1], GCS(ok 건) [uploaded 0, merged 0, skipped 0, none 3], "
        "이번 실행 [수집 0건, 반영만 0건, GCS 기존 파일이 있어 검색하지 않음 0건, 건너뜀 0건, GCS 반영 실패 0건], "
        "받지 못함 4건 (상태 없음 1, 미완료 1, 답글 설정 다름 1, 로컬 파일 없음 1), 올릴 건 1건")


def test_upload_only_summary_log_is_info_when_everything_uploaded_and_shows_stop_reason_last(env, caplog):
    """10. 받지 못함·GCS 반영 실패가 없으면 INFO 이고, 중단 사유는 기존처럼 맨 뒤에 붙는다."""
    d = dates_n(2)
    env.write_state({ymd: ok_entry(1) for ymd in d})
    for ymd in d:
        env.write_local(ymd, [make_post(USER, ymd, 1)])
    with caplog.at_level("INFO"):
        env.run(None, env.store(), dates=d, execute=True, upload_only=True)
    [record] = summary_records(caplog)
    assert record.levelno == logging.INFO
    assert record.getMessage().endswith(
        "받지 못함 0건 (상태 없음 0, 미완료 0, 답글 설정 다름 0, 로컬 파일 없음 0)")

    caplog.clear()
    with caplog.at_level("INFO"):
        env.run(None, env.store(), dates=dates_n(2, "20261201"), execute=True, upload_only=True,
                stop_requested=lambda: True)
    [record] = summary_records(caplog)
    assert record.getMessage().endswith(
        "받지 못함 0건 (상태 없음 0, 미완료 0, 답글 설정 다름 0, 로컬 파일 없음 0), 중단 사유 signal (종료 코드 1)")


def test_existing_mode_summary_log_is_unchanged(env, caplog):
    """10. 기존 모드의 요약 로그는 한 글자도 바뀌지 않는다 (scripts/run_tweet_scrapper_history_driver.sh 가 grep 함)."""
    d = dates_n(3)
    results = {d[0]: ok_result(USER, d[0], 2), d[1]: hist.CollectResult(hist.STATUS_EMPTY), d[2]: err_result("boom")}
    with caplog.at_level("INFO"):
        env.run(env.collector(results=results), env.store(), dates=d)
    [record] = summary_records(caplog)
    assert record.levelno == logging.WARNING
    assert record.getMessage() == (
        "수집 결과 (미리보기): 대상 3건 [ok 1, empty 1, incomplete 0, error 1, 검색 생략(GCS 기존 파일) 0, 미수집 0], "
        "GCS(ok 건) [uploaded 0, merged 0, skipped 0, none 1], "
        "이번 실행 [수집 3건, 반영만 0건, GCS 기존 파일이 있어 검색하지 않음 0건, 건너뜀 0건, GCS 반영 실패 0건]"
        " - error·incomplete 는 같은 명령으로 다시 실행하면 다시 수집합니다.")

    caplog.clear()
    with caplog.at_level("INFO"):
        env.run(env.collector(), env.store(), dates=dates_n(2, "20261201"), execute=True)
    [record] = summary_records(caplog)
    message = record.getMessage()
    assert record.levelno == logging.INFO
    assert message == (
        "수집 결과 (실행): 대상 2건 [ok 2, empty 0, incomplete 0, error 0, 검색 생략(GCS 기존 파일) 0, 미수집 0], "
        "GCS(ok 건) [uploaded 2, merged 0, skipped 0, none 0], "
        "이번 실행 [수집 2건, 반영만 0건, GCS 기존 파일이 있어 검색하지 않음 0건, 건너뜀 0건, GCS 반영 실패 0건]")
    assert re.search(r"incomplete 0, error 0, .*미수집 0\]", message)   # 드라이버의 완료 판정

    caplog.clear()
    with caplog.at_level("INFO"):
        env.run(env.collector(), env.store(), dates=dates_n(2, "20261205"), stop_requested=lambda: True)
    [record] = summary_records(caplog)
    assert record.getMessage() == (
        "수집 결과 (미리보기): 대상 2건 [ok 0, empty 0, incomplete 0, error 0, 검색 생략(GCS 기존 파일) 0, 미수집 2], "
        "GCS(ok 건) [uploaded 0, merged 0, skipped 0, none 0], "
        "이번 실행 [수집 0건, 반영만 0건, GCS 기존 파일이 있어 검색하지 않음 0건, 건너뜀 0건, GCS 반영 실패 0건], "
        "중단 사유 signal (종료 코드 1)")
    assert "받지 못함" not in caplog.text and "올릴 건" not in caplog.text


def test_upload_only_keeps_source_key_and_changes_only_gcs_fields(env):
    """11. 상태 항목에 "source": "fx_profile" 가 있어도 반영 뒤 남고 gcs·updated_at 만 바뀐다."""
    ymd = "20261101"
    entry = ok_entry(2, source="fx_profile")
    env.write_state({ymd: entry})
    env.write_local(ymd, [make_post(USER, ymd, 1), make_post(USER, ymd, 2)])
    env.run(None, env.store(), dates=[ymd], execute=True, upload_only=True)
    assert env.entries()[ymd] == dict(entry, gcs="uploaded", updated_at=FIXED_NOW_STR)


@pytest.mark.parametrize("entry,include_replies,reason", [
    (None, False, "no_state"),
    ({"status": "error"}, False, "not_finished"),
    ({"status": "incomplete"}, False, "not_finished"),
    ({"status": "weird"}, False, "not_finished"),
    ({"posts": 1, "gcs": "none"}, False, "not_finished"),
    ({"status": "ok", "gcs": "none", "include_replies": True}, False, "replies_mismatch"),
    ({"status": "empty", "gcs": "none"}, True, "replies_mismatch"),       # 키가 없으면 False 로 봄
    ({"status": "ok", "gcs": "none", "include_replies": True}, True, "local_missing"),
    ({"status": "ok", "gcs": "skipped"}, False, "local_missing"),
])
def test_explain_collect_matches_decide_action(entry, include_replies, reason):
    """decide_action 이 collect 로 정한 건의 사유. 각 경우는 실제로 collect 인 건이다."""
    assert hist.decide_action(entry, execute=True, on_exists=hist.ON_EXISTS_MERGE, has_local_file=False,
                              include_replies=include_replies) == hist.ACTION_COLLECT
    assert hist.explain_collect(entry, include_replies) == reason


@pytest.mark.parametrize("extra", [["--include-replies"], ["--max-minutes", "5"], ["--on-exists", "merge"],
                                   ["--delay-min", "0", "--delay-max", "0"]],
                         ids=["include-replies", "max-minutes", "on-exists merge", "delay"])
def test_upload_only_accepts_other_options(env, extra):
    """3.2.2: --include-replies·--max-minutes·--on-exists·--delay-* 는 --upload-only 와 함께 쓸 수 있다."""
    d = dates_n(5)
    prepare_upload_dir(env, d)
    store = env.store()
    assert hist.main(UPLOAD_ARGV + ["--execute", "--work-dir", env.work_dir] + extra, store=store) == 0
    assert store.cookie_calls == 0
    if extra == ["--include-replies"]:
        # 기록된 답글 설정(제외)과 달라 받지 못함(replies_mismatch)이 되고 아무것도 올리지 않는다
        assert store.uploads == []
    else:
        assert [u["ymd"] for u in store.uploads] == [d[0], d[4]]


def test_help_lists_upload_only_and_work_dir(env, capsys):
    assert hist.main(["--help"]) == 0
    out = capsys.readouterr().out
    assert "--upload-only" in out and "--work-dir" in out


# 단계 A(tweet_source_fetch by-profile)와의 연결. 목록 응답은 지어낸 글로 만들고 모양만 FxTwitter
# /2/profile/{계정}/statuses 의 results[] 를 따른다. (tests/test_tweet_source_fetch.py 의 도우미를 줄여 따로 둠)
FX_USER = "fx_sample"
FX_EPOCH_MS = 1288834974657
FX_NOW = dt.datetime(2026, 12, 10, 12, 0, 0, tzinfo=dt.timezone.utc)


def fx_post_id(month, day, hour, minute=0):
    """2026년 그 시각(UTC)에 쓴 글의 id ((id >> 22) + 1288834974657 = 밀리초)"""
    when = dt.datetime(2026, month, day, hour, minute, tzinfo=dt.timezone.utc)
    return str((int(when.timestamp() * 1000) - FX_EPOCH_MS) << 22)


def fx_status(post_id, text):
    ts = ((int(post_id) >> 22) + FX_EPOCH_MS) // 1000
    return {"type": "status", "url": f"https://x.com/{FX_USER}/status/{post_id}", "id": post_id, "text": text,
            "raw_text": {"text": text, "display_text_range": [0, len(text)], "facets": []},
            "author": {"screen_name": FX_USER, "id": "999", "name": "Sample"},
            "created_timestamp": ts, "is_note_tweet": False, "lang": "ja",
            "replying_to": None, "media": None, "quote": None, "reposted_by": None}


class FxPagesClient:
    """FxProfileClient 대신 쓰는 가짜 조회기. cursor(1쪽은 None) -> FetchResult"""

    def __init__(self, pages):
        self.pages = pages
        self.cursors = []
        self.request_count = 0

    def fetch_page(self, handle, cursor=None):
        self.cursors.append(cursor)
        self.request_count += 1
        return self.pages[cursor]


def test_upload_only_uploads_by_profile_output_complete_days_only(env, tmp_path, monkeypatch):
    """
    12. 단계 A 의 run_by_profile 로 만든 출력 폴더(가짜 조회기)를 --upload-only --execute --work-dir 로 올리면
        다 받은 ok 날만 올라가고, 다 받은 empty 날은 건너뛰며, 다 받지 못한 날은 no_state 로 남는다.
    """
    from src.services import tweet_source_fetch as sf   # 이 테스트만 쓰므로 여기서 읽는다

    def page(statuses, bottom):
        return sf.FetchResult(kind=sf.FETCH_OK, http_status=200,
                              body={"code": 200, "results": statuses, "cursor": {"top": "TOP", "bottom": bottom}})

    # p1 상한 12-07 10:00, p2 상한 12-04 15:00 -> 완료 경계 12-04 15:00. 12-05·12-06 은 다 받은 날, 12-02~12-04 는 아님
    p1 = [fx_status(fx_post_id(12, 7, 10), "架空の投稿です。期間の後。"),
          fx_status(fx_post_id(12, 5, 20), "架空の投稿です。五日の夜。"),
          fx_status(fx_post_id(12, 5, 9), "架空の投稿です。五日の朝。")]
    p2 = [fx_status(fx_post_id(12, 4, 15), "架空の投稿です。四日の午後。"),
          fx_status(fx_post_id(12, 4, 8), "架空の投稿です。四日の朝。")]
    out = str(tmp_path / "fx_out")
    dates = ["20261202", "20261203", "20261204", "20261205", "20261206"]
    client = FxPagesClient({None: page(p1, "C1"), "C1": page(p2, None)})
    fx_summary = sf.run_by_profile(FX_USER, dates, out, client=client, execute=True, now=lambda: FX_NOW)
    assert fx_summary.exit_code == 0 and client.cursors == [None, "C1"]
    state = hist.load_state(hist.state_path(FX_USER, out))
    assert {ymd: (e["status"], e["gcs"], e["source"]) for ymd, e in state.items()} == \
        {"20261205": ("ok", "none", "fx_profile"), "20261206": ("empty", "none", "fx_profile")}
    assert os.path.isfile(hist.local_posts_path(FX_USER, "20261204", out))   # 다 받지 못한 날도 일자 파일은 있음

    seen = capture_run_history(monkeypatch)
    store = env.store(cookies_ok=False)
    argv = ["--usernames", FX_USER, "--start-ymd", dates[0], "--end-ymd", dates[-1],
            "--upload-only", "--execute", "--work-dir", out]
    assert hist.main(argv, store=store) == 0
    assert store.cookie_calls == 0
    assert [(u["ymd"], u["user"], u["if_generation_match"]) for u in store.uploads] == [("20261205", FX_USER, 0)]
    with open(hist.local_posts_path(FX_USER, "20261205", out), encoding="utf-8") as f:
        assert store.uploaded_posts(0) == json.load(f)["data"]
    assert [p["text"] for p in store.uploaded_posts(0)] == ["架空の投稿です。五日の夜。", "架空の投稿です。五日の朝。"]
    assert seen["summary"].not_collected == [(FX_USER, "20261202", "no_state"), (FX_USER, "20261203", "no_state"),
                                             (FX_USER, "20261204", "no_state")]
    after = hist.load_state(hist.state_path(FX_USER, out))
    assert after["20261205"] == dict(state["20261205"], gcs="uploaded", updated_at=FIXED_NOW_STR)
    assert after["20261206"] == state["20261206"]
    assert sorted(after) == ["20261205", "20261206"]
    assert not os.path.exists(hist.WORK_DIR)


# ------------------------------------------------------------------ 19. 단계 B 독립 검증에서 추가 (변이 확인으로 찾은 틈)


def test_upload_only_execute_creates_store_once_but_never_a_collector(env, monkeypatch):
    """
    --upload-only --execute 를 store 없이 부르면 GCS 저장소는 만들고(create_store 1번) 수집기는 만들지 않는다.
    (isolate 픽스처가 SearchCollector() 를 막으므로 만들면 실패한다. 저장소를 안 만들면 올릴 곳이 없다.)
    """
    d = dates_n(5)
    prepare_upload_dir(env, d)
    store = env.store()
    created = []
    monkeypatch.setattr(hist, "create_store", lambda: created.append(1) or store)
    assert hist.main(UPLOAD_ARGV + ["--execute", "--work-dir", env.work_dir]) == 0
    assert created == [1]
    assert [u["ymd"] for u in store.uploads] == [d[0], d[4]]
    assert store.cookie_calls == 0


def test_upload_only_main_and_run_start_logs(env, caplog):
    """--upload-only 의 시작 안내·실행 계획 로그·받지 못한 건 로그가 문서(README, 계획서 3.2.3)대로 남는다."""
    d = dates_n(5)
    prepare_upload_dir(env, d)
    with caplog.at_level("INFO"):
        assert hist.main(UPLOAD_ARGV + ["--work-dir", env.work_dir]) == 0
    text = caplog.text
    assert f"작업 폴더(--work-dir): {os.path.abspath(env.work_dir)}" in text
    assert ("업로드만(--upload-only): 쿠키를 내려받지 않고 브라우저를 띄우지 않습니다. "
            "수집이 필요한 건은 검색하지 않고 받지 못함으로 셉니다.") in text
    assert "--execute 가 없어 업로드 미리보기입니다. GCS 를 읽거나 쓰지 않고 파일·상태도 바꾸지 않습니다." in text
    assert ("run (업로드만 미리보기): 대상 5건 (유저 1명 x 일자 5일) - 올릴 건 2건, "
            "받지 못함(수집이 필요해 검색하지 않음) 1건, 건너뜀 2건") in text
    assert f"[{USER} {d[3]}] 받지 못한 건이라 건너뜁니다. (사유 no_state, --upload-only 는 검색하지 않음)" in text

    caplog.clear()
    prepare_upload_dir(env, d)
    with caplog.at_level("INFO"):
        assert hist.main(UPLOAD_ARGV + ["--execute", "--work-dir", env.work_dir], store=env.store()) == 0
    assert "run (업로드만 실행): 대상 5건 (유저 1명 x 일자 5일) - 올릴 건 2건, 받지 못함" in caplog.text
    assert "업로드 미리보기입니다" not in caplog.text


def test_existing_mode_start_logs_are_unchanged_and_have_no_new_lines(env, caplog):
    """기존 모드(--upload-only·--work-dir 없음)의 시작 로그는 c9e6f98 과 같고, 새 안내 로그는 나오지 않는다."""
    with caplog.at_level("INFO"):
        env.run(env.collector(), env.store(), dates=dates_n(3))
        env.run(env.collector(), env.store(), dates=dates_n(3, "20261201"), execute=True)
        run_main(env, ["--usernames", USER])
    text = caplog.text
    assert "run (미리보기): 대상 3건 (유저 1명 x 일자 3일) - 수집 3건, 반영만 0건, 건너뜀 0건" in text
    assert ("run (실행): 대상 3건 (유저 1명 x 일자 3일) - 수집 3건 (검색 전에 GCS 기존 파일 확인), "
            "반영만 0건, 건너뜀 0건") in text
    for new_line in ("작업 폴더(--work-dir)", "업로드만", "받지 못함", "올릴 건"):
        assert new_line not in text


def test_existing_mode_summary_is_warning_for_incomplete_only_and_for_gcs_failure_only(env, caplog):
    """기존 모드 요약 로그의 WARNING 조건(incomplete·error 또는 GCS 반영 실패)과 꼬리 문장이 그대로다."""
    tail = " - error·incomplete 는 같은 명령으로 다시 실행하면 다시 수집합니다."
    d = dates_n(2)
    with caplog.at_level("INFO"):
        env.run(env.collector(results={d[0]: hist.CollectResult(hist.STATUS_INCOMPLETE, detail="limit")}),
                env.store(), dates=d)
    [record] = summary_records(caplog)
    assert record.levelno == logging.WARNING and record.getMessage().endswith(tail)

    caplog.clear()
    store = env.store()
    store.upload_exc = RuntimeError("network")
    with caplog.at_level("INFO"):
        env.run(env.collector(), store, dates=dates_n(2, "20261201"), execute=True)
    [record] = summary_records(caplog)
    assert record.levelno == logging.WARNING and record.getMessage().endswith("GCS 반영 실패 2건]" + tail)
