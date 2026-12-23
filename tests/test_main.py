import os
import sys
import site
import logging
import subprocess
import pytest

from unittest.mock import patch

src_path = os.path.dirname(__file__)
pjt_home_path = os.path.join(src_path, os.pardir)
pjt_home_path = os.path.abspath(pjt_home_path)
site.addsitedir(pjt_home_path)

from src import main as app_main

# GCS 접근과 실제 수집·요약은 모두 mock 처리한다.


@pytest.fixture(autouse=True)
def _clear_tweet_collector_env(monkeypatch):
    """트윗 배치는 환경 변수 TWEET_COLLECTOR 로 수집기를 고르므로, 테스트를 돌리는 셸의 값과 무관하게 기본 경로(쿠키)로 둔다."""
    monkeypatch.delenv("TWEET_COLLECTOR", raising=False)


@pytest.fixture(autouse=True)
def _forbid_real_external_calls(monkeypatch):
    """
    테스트가 따로 바꾸지 않은 실제 구현은 부르면 실패하게 막는다 (2026-12-19 사고 재발 방지: 변이 검사에서 이 파일의 테스트가
    진짜 폴백 수집기로 run_tweet_batch 를 끝까지 돌려 실제 FxTwitter 요청과 운영 GCS 덮어쓰기를 했다. 전체 차단은 tests/conftest.py).
    - 폴백 수집기의 기본 조회기 팩토리 (FxProfileClient 생성)
    - GCS 업로드 upload_local_file_to_gcs
    - GCS 다운로드 download_gcs_to_local (download_tweet_cookies 와 download_gcs_posts_json_to_local 의 실제 구현이 부르는 함수.
      download_tweet_cookies 자체는 막지 않는다: 그 반환값을 확인하는 테스트가 download_gcs_to_local 을 mock 하고 직접 부른다)
    - 쿠키 로그인 수집 tweet_scrapper_post.main
    테스트가 patch·mocker 로 바꾸면 그 가짜가 쓰인다. 막은 함수가 불리면 코드가 예외를 삼켜도 테스트가 끝날 때 실패한다.
    """
    called = []

    def forbid(name):
        def forbidden(*args, **kwargs):
            called.append(name)
            raise AssertionError(f"테스트에서 실제 구현을 부르면 안 됩니다: {name} (테스트에서 mock 으로 바꿔 주세요)")
        return forbidden

    monkeypatch.setattr(app_main.tweet_collector, "_default_client_factory",
                        forbid("tweet_collector._default_client_factory (FxProfileClient 생성)"))
    monkeypatch.setattr(app_main.gcs_upload_json, "upload_local_file_to_gcs",
                        forbid("gcs_upload_json.upload_local_file_to_gcs"))
    monkeypatch.setattr(app_main.gcs_download_json, "download_gcs_to_local",
                        forbid("gcs_download_json.download_gcs_to_local"))
    monkeypatch.setattr(app_main.tweet_scrapper_post, "main", forbid("tweet_scrapper_post.main"))
    yield called
    assert called == [], f"테스트가 막아 둔 실제 구현을 불렀습니다: {called}"


@pytest.mark.parametrize("ret, expected", [(0, True), (1, False), (2, False)])
def test_download_tweet_cookies_returns_success_flag(ret, expected):
    """download_gcs_to_local() 반환값이 0 일 때만 성공으로 본다 (1: GCS 에 파일 없음, 2: 버킷 접근 오류)."""
    with patch("src.main.gcs_download_json.download_gcs_to_local", return_value=ret) as mock_download:
        assert app_main.download_tweet_cookies() is expected

    mock_download.assert_called_once_with(file_name='tweet_cookies.json',
                                          bucket_name='gcs-private-pjt-data',
                                          gcs_base_path='config',
                                          date_str='20000101',
                                          local_file_path=app_main.pjt_home_path)


def test_download_tweet_cookies_returns_false_on_exception(caplog):
    with patch("src.main.gcs_download_json.download_gcs_to_local", side_effect=Exception("download error")):
        assert app_main.download_tweet_cookies() is False

    assert any(r.levelno == logging.ERROR for r in caplog.records)


TWEET_BATCHES = [
    ("run_tweet_batch", ()),
    ("run_tweet_2nd_batch", ()),
    ("run_tweet_single_user_batch", ("20261115", "fake_user")),
]


@pytest.mark.parametrize("batch_name, args", TWEET_BATCHES)
def test_tweet_batch_stops_when_cookie_download_fails(caplog, batch_name, args):
    """쿠키 파일을 내려받지 못하면 [쿠키 파일 오류] 로그를 남기고 수집·요약을 실행하지 않는다."""
    with patch("src.main.download_tweet_cookies", return_value=False), \
         patch("src.main.tweet_scrapper_post.main") as mock_scrape_main, \
         patch("src.main.tweet_summarizer.main") as mock_summary_main, \
         patch("src.main.count_tweet_posts") as mock_count:
        getattr(app_main, batch_name)(*args)

    mock_scrape_main.assert_not_called()
    mock_summary_main.assert_not_called()
    mock_count.assert_not_called()
    assert any(r.levelno == logging.ERROR and "[쿠키 파일 오류]" in r.getMessage() for r in caplog.records)


@pytest.mark.parametrize("batch_name, args", TWEET_BATCHES)
def test_tweet_batch_runs_when_cookie_download_succeeds(batch_name, args):
    with patch("src.main.download_tweet_cookies", return_value=True), \
         patch("src.main.tweet_scrapper_post.main") as mock_scrape_main, \
         patch("src.main.tweet_summarizer.main"), \
         patch("src.main.count_tweet_posts"):
        getattr(app_main, batch_name)(*args)

    mock_scrape_main.assert_called_once()


# ---------------------------------------------------------------------------
# run_tweet_rerun_batch
# ---------------------------------------------------------------------------
import json  # noqa: E402

RERUN_YMD = "20261115"
RERUN_PREV_YMD = "20261114"


def test_rerun_targets_both_username_lists_and_passes_only_downloaded_users():
    """
    TARGET_USERNAMES + TARGET_USERNAMES_2ND 를 대상으로 내려받고(두 목록에 모두 있는 사용자는 한 번만),
    실제로 내려받은 사용자만 요약과 건수 집계에 넘긴다.
    """
    with patch.object(app_main.tweet_scrapper_post, 'TARGET_USERNAMES', ['a', 'b', 'shared']), \
         patch.object(app_main.tweet_scrapper_post, 'TARGET_USERNAMES_2ND', ['shared', 'c', 'd']), \
         patch("src.main.gcs_download_json.download_gcs_posts_json_to_local", return_value=['a', 'shared', 'd']) as mock_download, \
         patch("src.main.tweet_summarizer.main") as mock_summary_main, \
         patch("src.main.count_tweet_posts") as mock_count:
        app_main.run_tweet_rerun_batch(RERUN_YMD)

    mock_download.assert_called_once_with(target_user_list=['a', 'b', 'shared', 'c', 'd'], target_date=RERUN_YMD)
    mock_summary_main.assert_called_once_with(RERUN_YMD, tweet_usernames=['a', 'shared', 'd'])
    mock_count.assert_called_once_with(tweet_usernames=['a', 'shared', 'd'])


def test_rerun_skips_summary_with_warning_when_nothing_downloaded(caplog):
    """GCS 에 수집 파일이 있는 사용자가 한 명도 없으면 WARNING 을 남기고 요약·집계를 호출하지 않는다."""
    with patch.object(app_main.tweet_scrapper_post, 'TARGET_USERNAMES', ['a']), \
         patch.object(app_main.tweet_scrapper_post, 'TARGET_USERNAMES_2ND', ['b']), \
         patch("src.main.gcs_download_json.download_gcs_posts_json_to_local", return_value=[]), \
         patch("src.main.tweet_summarizer.main") as mock_summary_main, \
         patch("src.main.count_tweet_posts") as mock_count:
        app_main.run_tweet_rerun_batch(RERUN_YMD)

    mock_summary_main.assert_not_called()
    mock_count.assert_not_called()
    assert any(r.levelno == logging.WARNING and RERUN_YMD in r.getMessage() for r in caplog.records)


class _RerunGcs:
    """
    (날짜, 파일명) -> JSON 문자열을 보관하는 메모리 기반 가짜 GCS. 다운로드하면 로컬 data 디렉토리에 쓴다.
    요약기의 누적 파일은 메모리로 읽고(download_bytes) generation 이 같을 때만 쓴다(upload_bytes. 파일이 없으면 generation 0).
    """

    def __init__(self, data_dir):
        self.data_dir = data_dir
        self.store = {}
        self.generations = {}   # 조건부로 쓴 파일의 generation. 테스트가 store 에 직접 넣은 파일은 1 로 본다
        self.downloads = []

    def download(self, file_name, date_str=None, **kwargs):
        self.downloads.append((date_str, file_name))
        if (date_str, file_name) not in self.store:
            return 1
        (self.data_dir / file_name).write_text(self.store[(date_str, file_name)], encoding='utf-8')
        return 0

    def upload(self, local_file_path, date_str=None, **kwargs):
        with open(local_file_path, 'r', encoding='utf-8') as f:
            self.store[(date_str, os.path.basename(local_file_path))] = f.read()
        return 0

    def _generation(self, key):
        return self.generations.get(key, 1) if key in self.store else 0

    def download_bytes(self, file_name, date_str=None, **kwargs):
        key = (date_str, file_name)
        self.downloads.append(key)
        return (self.store[key].encode('utf-8') if key in self.store else None), self._generation(key)

    def upload_bytes(self, content, file_name, generation, date_str=None, **kwargs):
        key = (date_str, file_name)
        if generation != self._generation(key):
            raise app_main.gcs_upload_json.GcsGenerationConflict(f"{date_str}/{file_name}")
        self.store[key] = content.decode('utf-8')
        self.generations[key] = generation + 1
        return self.generations[key]


def _collected(user, tag, text):
    return json.dumps({"data": [{"url": f"https://x.com/{user}/status/{tag}", "id": tag, "text": text}]})


@pytest.fixture
def rerun_env(tmp_path, mocker):
    """
    run_tweet_rerun_batch 를 실제 tweet_summarizer.main 까지 돌리되, 파일은 tmp_path 에서만 읽고 쓰며
    GCS 와 Gemini 는 모두 가짜로 대체한다.
    대상 사용자: TARGET_USERNAMES = [t1, t2], TARGET_USERNAMES_2ND = [s1, s2]
    """
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    gcs = _RerunGcs(data_dir)
    gemini_calls = []

    def fake_gemini(prompt):
        gemini_calls.append(prompt)
        return f"번역{len(gemini_calls)}"

    mocker.patch.object(app_main, 'pjt_home_path', str(tmp_path))
    mocker.patch.object(app_main.tweet_summarizer, 'pjt_home_path', str(tmp_path))
    mocker.patch.object(app_main.tweet_scrapper_post, 'TARGET_USERNAMES', ['t1', 't2'])
    mocker.patch.object(app_main.tweet_scrapper_post, 'TARGET_USERNAMES_2ND', ['s1', 's2'])
    # download_gcs_to_local 은 기본 인자(local_file_path)가 정의 시점의 실제 data/ 경로로 고정되므로 통째로 대체한다.
    mocker.patch.object(app_main.gcs_download_json, 'download_gcs_to_local', side_effect=gcs.download)
    mocker.patch.object(app_main.gcs_upload_json, 'upload_local_file_to_gcs', side_effect=gcs.upload)
    mocker.patch.object(app_main.gcs_download_json, 'download_bytes_with_generation', side_effect=gcs.download_bytes)
    mocker.patch.object(app_main.gcs_upload_json, 'upload_bytes_if_generation_match', side_effect=gcs.upload_bytes)
    mocker.patch.object(app_main.tweet_summarizer, 'call_gemini_api', side_effect=fake_gemini)
    return data_dir, gcs, gemini_calls


def test_rerun_end_to_end_summarizes_only_users_present_in_gcs_from_both_lists(rerun_env):
    """
    GCS 에 수집 파일이 있는 t1, s1 만 요약한다. GCS 에 없는 t2 는 로컬에 예전 t2_posts.json 이 남아 있어도 처리하지 않고,
    2ND 목록의 s1 도 대상에 들어간다. (s2 는 GCS 에도 로컬에도 없음)
    """
    data_dir, gcs, gemini_calls = rerun_env
    gcs.store[(RERUN_YMD, 't1_posts.json')] = _collected('t1', '1', "t1 post text over fifteen chars")
    gcs.store[(RERUN_YMD, 's1_posts.json')] = _collected('s1', '2', "s1 post text over fifteen chars")
    (data_dir / 't2_posts.json').write_text(_collected('t2', '3', "STALE t2 post over fifteen chars"), encoding='utf-8')

    app_main.run_tweet_rerun_batch(RERUN_YMD)

    summarized = json.loads(gcs.store[(RERUN_YMD, 'summarized_posts.json')])
    assert [p['id'] for p in summarized] == ['1', '2']
    assert len(gemini_calls) == 2
    assert not any("STALE" in prompt for prompt in gemini_calls)
    agg = json.loads(gcs.store[(RERUN_YMD, 'summarized_posts_agg.json')])
    assert [p['id'] for p in agg] == ['1', '2']
    assert (RERUN_YMD, 't2_posts.json') in [(d, f) for d, f in gcs.downloads], "GCS 에 있는지 확인은 해야 한다"


def test_rerun_second_run_reuses_saved_summaries_without_gemini_calls(rerun_env):
    """같은 일자를 다시 rerun 하면 이미 요약한 게시물은 Gemini 를 부르지 않고, 새로 올라온 사용자 게시물만 요약한다."""
    data_dir, gcs, gemini_calls = rerun_env
    gcs.store[(RERUN_YMD, 't1_posts.json')] = _collected('t1', '1', "t1 post text over fifteen chars")

    app_main.run_tweet_rerun_batch(RERUN_YMD)
    assert len(gemini_calls) == 1
    first_agg = json.loads(gcs.store[(RERUN_YMD, 'summarized_posts_agg.json')])

    gemini_calls.clear()
    app_main.run_tweet_rerun_batch(RERUN_YMD)
    assert gemini_calls == []
    assert json.loads(gcs.store[(RERUN_YMD, 'summarized_posts_agg.json')]) == first_agg

    # 이후 s1 의 수집 파일이 새로 올라오면 s1 만 호출한다
    gcs.store[(RERUN_YMD, 's1_posts.json')] = _collected('s1', '2', "s1 post text over fifteen chars")
    app_main.run_tweet_rerun_batch(RERUN_YMD)
    assert len(gemini_calls) == 1
    agg = json.loads(gcs.store[(RERUN_YMD, 'summarized_posts_agg.json')])
    assert sorted(p['id'] for p in agg) == ['1', '2']


def test_rerun_end_to_end_nothing_in_gcs_does_not_touch_stale_local_files(rerun_env, caplog):
    """GCS 에 아무 수집 파일도 없으면 로컬에 남은 예전 파일이 있어도 요약하지 않고 업로드도 하지 않는다."""
    data_dir, gcs, gemini_calls = rerun_env
    (data_dir / 't1_posts.json').write_text(_collected('t1', '1', "STALE t1 post over fifteen chars"), encoding='utf-8')

    app_main.run_tweet_rerun_batch(RERUN_YMD)

    assert gemini_calls == []
    assert gcs.store == {}
    assert any(r.levelno == logging.WARNING for r in caplog.records)


def test_import_src_main_has_no_config_or_client_side_effects():
    """새 프로세스에서 config.json 열기와 genai.Client 생성을 막아도 src.main import 가 성공한다(gunicorn --preload 무부작용)."""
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

import src.main as m
assert m.news_summarizer.client is None
assert m.tweet_summarizer.client is None
"""
    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=pjt_home_path,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"


# ---------------------------------------------------------------------------
# 트윗 배치의 수집기 선택 (환경 변수 TWEET_COLLECTOR. 없으면 지금의 쿠키 로그인 수집 그대로)
# ---------------------------------------------------------------------------
import datetime as dt  # noqa: E402
from unittest.mock import MagicMock, call  # noqa: E402

from src.services import tweet_collector  # noqa: E402


def _utc_today():
    return dt.datetime.now(dt.timezone.utc).strftime("%Y%m%d")


# (배치 함수, 인자, 기준 일자 -> 수집 호출 모양). 수집 호출 모양은 지금 main.py 가 tweet_scrapper_post.main 을 부르는 모양과 같다
COLLECT_CASES = [
    ("run_tweet_batch", (), lambda ymd: call(ymd, True)),
    ("run_tweet_2nd_batch", (),
     lambda ymd: call(ymd, True, tweet_usernames=app_main.tweet_scrapper_post.TARGET_USERNAMES_2ND)),
    ("run_tweet_single_user_batch", ("20261115", "fake_user"), lambda ymd: call("20261115", True, "fake_user")),
    ("run_tweet_single_user_batch", ("20261115",), lambda ymd: call("20261115", True, None)),
]


def _summary_calls(batch_name, ymd):
    """배치마다 수집 뒤에 부르는 요약·건수 집계의 호출 (단일 계정 배치는 둘 다 부르지 않음)"""
    users_2nd = app_main.tweet_scrapper_post.TARGET_USERNAMES_2ND
    if batch_name == "run_tweet_batch":
        return [call(ymd)], [call()]
    if batch_name == "run_tweet_2nd_batch":
        return [call(ymd, tweet_usernames=users_2nd)], [call(tweet_usernames=users_2nd)]
    return [], []


@pytest.mark.parametrize("batch_name, args, expected", COLLECT_CASES)
def test_default_collector_calls_scrapper_main_with_same_arguments(caplog, batch_name, args, expected):
    """
    환경 변수가 없으면 지금과 같이 download_tweet_cookies() -> tweet_scrapper_post.main(...) 순서로 부르고,
    인자 모양(위치·키워드)도 지금과 같으며, WARNING 이상의 로그를 새로 남기지 않는다.
    """
    before = _utc_today()
    with patch("src.main.download_tweet_cookies", return_value=True) as mock_download, \
         patch("src.main.tweet_scrapper_post.main") as mock_scrape_main, \
         patch("src.main.tweet_summarizer.main") as mock_summary_main, \
         patch("src.main.count_tweet_posts") as mock_count:
        order = MagicMock()
        order.attach_mock(mock_download, "download")
        order.attach_mock(mock_scrape_main, "scrape")
        getattr(app_main, batch_name)(*args)
    after = _utc_today()

    mock_download.assert_called_once_with()
    ymd = mock_scrape_main.call_args.args[0]
    if not args:
        assert ymd in (before, after)
    assert mock_scrape_main.call_args_list == [expected(ymd)]
    assert [name for name, _, _ in order.mock_calls] == ["download", "scrape"]
    summary_calls, count_calls = _summary_calls(batch_name, ymd)
    assert mock_summary_main.call_args_list == summary_calls
    assert mock_count.call_args_list == count_calls
    assert not any(r.levelno >= logging.WARNING for r in caplog.records)


def test_prepare_tweet_collector_default_path():
    with patch("src.main.download_tweet_cookies", return_value=True):
        assert type(app_main.prepare_tweet_collector()) is tweet_collector.CookieTweetCollector
    with patch("src.main.download_tweet_cookies", return_value=False):
        assert app_main.prepare_tweet_collector() is None


@pytest.mark.parametrize("batch_name, args, expected", COLLECT_CASES)
def test_fxtwitter_collector_skips_cookie_download_and_scrapper_main(monkeypatch, caplog, batch_name, args, expected):
    """
    TWEET_COLLECTOR=fxtwitter 면 쿠키를 내려받지 않고 tweet_scrapper_post.main 도 부르지 않으며,
    폴백 수집기의 collect 를 같은 인자 모양으로 부른다. 요약·건수 집계는 지금과 같은 인자로 부른다.
    """
    monkeypatch.setenv("TWEET_COLLECTOR", "fxtwitter")
    with patch("src.main.download_tweet_cookies") as mock_download, \
         patch("src.main.tweet_scrapper_post.main") as mock_scrape_main, \
         patch.object(tweet_collector.FxProfileTweetCollector, "collect") as mock_collect, \
         patch("src.main.tweet_summarizer.main") as mock_summary_main, \
         patch("src.main.count_tweet_posts") as mock_count:
        getattr(app_main, batch_name)(*args)

    mock_download.assert_not_called()
    mock_scrape_main.assert_not_called()
    ymd = mock_collect.call_args.args[0]
    assert mock_collect.call_args_list == [expected(ymd)]
    summary_calls, count_calls = _summary_calls(batch_name, ymd)
    assert mock_summary_main.call_args_list == summary_calls
    assert mock_count.call_args_list == count_calls
    assert any(r.levelno == logging.WARNING and "[폴백 수집기]" in r.getMessage() for r in caplog.records)


def test_fxtwitter_collector_failure_stops_batch_before_summary(monkeypatch):
    """폴백 수집이 SystemExit(1) 로 끝나면 쿠키 경로(sys.exit(1))와 같이 요약·건수 집계를 하지 않는다."""
    monkeypatch.setenv("TWEET_COLLECTOR", "fxtwitter")
    with patch.object(tweet_collector.FxProfileTweetCollector, "collect", side_effect=SystemExit(1)), \
         patch("src.main.download_tweet_cookies") as mock_download, \
         patch("src.main.tweet_summarizer.main") as mock_summary_main, \
         patch("src.main.count_tweet_posts") as mock_count:
        with pytest.raises(SystemExit):
            app_main.run_tweet_batch()

    mock_download.assert_not_called()
    mock_summary_main.assert_not_called()
    mock_count.assert_not_called()


@pytest.mark.parametrize("batch_name, args, expected", COLLECT_CASES)
def test_unknown_collector_value_uses_cookie_path(monkeypatch, caplog, batch_name, args, expected):
    """알 수 없는 값이면 [수집기 설정 오류] ERROR 를 남기고 기본 경로(쿠키)로 돈다."""
    monkeypatch.setenv("TWEET_COLLECTOR", "fx")
    with patch("src.main.download_tweet_cookies", return_value=True) as mock_download, \
         patch("src.main.tweet_scrapper_post.main") as mock_scrape_main, \
         patch.object(tweet_collector.FxProfileTweetCollector, "collect") as mock_collect, \
         patch("src.main.tweet_summarizer.main"), \
         patch("src.main.count_tweet_posts"):
        getattr(app_main, batch_name)(*args)

    mock_download.assert_called_once_with()
    mock_collect.assert_not_called()
    ymd = mock_scrape_main.call_args.args[0]
    assert mock_scrape_main.call_args_list == [expected(ymd)]
    assert any(r.levelno == logging.ERROR and "[수집기 설정 오류]" in r.getMessage() for r in caplog.records)


def test_local_guard_blocks_real_external_implementations(_forbid_real_external_calls):
    """이 파일의 autouse 픽스처가 막는 실제 구현은 부르면 AssertionError 이고 호출이 기록된다."""
    calls = [
        lambda: app_main.tweet_collector._default_client_factory(),
        lambda: app_main.gcs_upload_json.upload_local_file_to_gcs("x_posts.json", date_str=RERUN_YMD),
        lambda: app_main.gcs_download_json.download_gcs_to_local("tweet_cookies.json"),
        lambda: app_main.tweet_scrapper_post.main(RERUN_YMD, True),
    ]
    for blocked_call in calls:
        with pytest.raises(AssertionError, match="실제 구현을 부르면 안 됩니다"):
            blocked_call()

    assert len(_forbid_real_external_calls) == 4
    _forbid_real_external_calls.clear()   # 일부러 부른 것이므로 끝날 때 실패로 보지 않는다


def test_incident_mutation_is_stopped_by_local_guard(monkeypatch, caplog, _forbid_real_external_calls):
    """
    2026-12-19 사고의 변이(select_collector 가 진짜 폴백 수집기를 돌려줌)를 아래 테스트와 같은 mock 으로 재현하면
    기본 조회기 팩토리가 막혀 요청 없이 SystemExit(1) 로 끝나고 요약을 부르지 않는다.
    """
    monkeypatch.setenv("TWEET_COLLECTOR", "fx")
    monkeypatch.setattr(app_main.tweet_collector, "select_collector",
                        lambda environ=None: app_main.tweet_collector.FxProfileTweetCollector())
    with patch("src.main.download_tweet_cookies", return_value=False), \
         patch("src.main.tweet_scrapper_post.main") as mock_scrape_main, \
         patch("src.main.tweet_summarizer.main") as mock_summary_main:
        with pytest.raises(SystemExit) as exc:
            app_main.run_tweet_batch()

    assert exc.value.code == 1
    mock_scrape_main.assert_not_called()
    mock_summary_main.assert_not_called()
    assert _forbid_real_external_calls == ["tweet_collector._default_client_factory (FxProfileClient 생성)"]
    _forbid_real_external_calls.clear()   # 막힌 것을 확인했으므로 끝날 때 실패로 보지 않는다


def test_unknown_collector_value_still_stops_when_cookie_download_fails(monkeypatch, caplog):
    monkeypatch.setenv("TWEET_COLLECTOR", "fx")
    with patch("src.main.download_tweet_cookies", return_value=False), \
         patch("src.main.tweet_scrapper_post.main") as mock_scrape_main, \
         patch("src.main.tweet_summarizer.main") as mock_summary_main:
        app_main.run_tweet_batch()

    mock_scrape_main.assert_not_called()
    mock_summary_main.assert_not_called()
    assert any(r.levelno == logging.ERROR and "[쿠키 파일 오류]" in r.getMessage() for r in caplog.records)


# ---------------------------------------------------------------------------
# 독립 검증에서 더한 테스트 (단계 D): 폴백 실패 때 배치 흐름, 폴백 파일 -> 요약기, 하루 중간 수집기 전환
# 조회기는 가짜, 파일은 tmp_path 에만 쓰고, Gemini·GCS 는 가짜로 바꾼다. 글 본문은 지어낸 글이다.
# ---------------------------------------------------------------------------
import json  # noqa: E402

from src.services import tweet_source_fetch as fx_module  # noqa: E402

_TWITTER_EPOCH_MS = 1288834974657


@pytest.mark.parametrize("batch_name, args", [
    ("run_tweet_batch", ()),
    ("run_tweet_2nd_batch", ()),
    ("run_tweet_single_user_batch", ("20261115", "fake_user")),
])
def test_fxtwitter_failure_stops_every_tweet_batch_before_summary(monkeypatch, batch_name, args):
    """세 트윗 배치 모두 폴백 수집이 SystemExit(1) 이면 그대로 밖으로 나가고 요약·건수 집계·쿠키 다운로드를 하지 않는다."""
    monkeypatch.setenv("TWEET_COLLECTOR", "fxtwitter")
    with patch.object(tweet_collector.FxProfileTweetCollector, "collect", side_effect=SystemExit(1)) as mock_collect, \
         patch("src.main.download_tweet_cookies") as mock_download, \
         patch("src.main.tweet_summarizer.main") as mock_summary_main, \
         patch("src.main.count_tweet_posts") as mock_count:
        with pytest.raises(SystemExit) as exc:
            getattr(app_main, batch_name)(*args)

    assert exc.value.code == 1
    mock_collect.assert_called_once()
    mock_download.assert_not_called()
    mock_summary_main.assert_not_called()
    mock_count.assert_not_called()


def _fx_status(user, when, text, replying_to=None):
    ms = int(when.timestamp() * 1000)
    post_id = str((ms - _TWITTER_EPOCH_MS) << 22)
    return {"type": "status", "id": post_id, "url": f"https://x.com/{user}/status/{post_id}", "text": text,
            "raw_text": {"text": text, "display_text_range": [0, len(text)], "facets": []},
            "author": {"screen_name": user, "id": "999"}, "created_timestamp": int(when.timestamp()),
            "lang": "en", "replying_to": replying_to, "media": None, "quote": None, "reposted_by": None}


class _FakeFxClient:
    def __init__(self, pages):
        self.pages = pages
        self.calls = []
        self.request_count = 0

    def fetch_page(self, handle, cursor=None):
        self.calls.append((handle, cursor))
        self.request_count += 1
        result = self.pages[(handle, cursor)]
        if isinstance(result, fx_module.FetchResult):
            return result
        return fx_module.FetchResult(kind=fx_module.FETCH_OK, http_status=200,
                                     body={"code": 200, "results": result, "cursor": {"top": "T", "bottom": "B1"}})


@pytest.fixture
def fallback_env(monkeypatch, tmp_path):
    """
    TWEET_COLLECTOR=fxtwitter 로 run_tweet_batch 를 실제 select_collector·FxProfileTweetCollector·tweet_summarizer.main 으로 돌린다.
    - 수집기·요약기·건수 집계의 프로젝트 폴더를 tmp_path 로 바꿈 (data/ 에 쓰지 않음)
    - 기본 조회기 팩토리는 가짜 조회기, GCS 업로드(누적 파일의 조건부 쓰기 포함)·누적 파일 읽기·Gemini 는 가짜.
      두 가지 업로드는 모두 state["upload"] 에 기록된다 (누적 파일은 로컬 경로가 아니라 파일 이름으로)
    """
    users = ["fake_user_a", "fake_user_b"]
    (tmp_path / "data").mkdir()
    monkeypatch.setenv("TWEET_COLLECTOR", "fxtwitter")
    monkeypatch.setattr(app_main.tweet_scrapper_post, "TARGET_USERNAMES", users)
    monkeypatch.setattr(tweet_collector, "pjt_home_path", str(tmp_path))
    monkeypatch.setattr(app_main.tweet_summarizer, "pjt_home_path", str(tmp_path))
    monkeypatch.setattr(app_main, "pjt_home_path", str(tmp_path))
    upload = MagicMock(return_value=0)
    monkeypatch.setattr(app_main.gcs_upload_json, "upload_local_file_to_gcs", upload)
    prompts = []

    def fake_gemini(prompt):
        prompts.append(prompt)
        return f"가짜 번역 {len(prompts)}"

    monkeypatch.setattr(app_main.tweet_summarizer, "call_gemini_api", fake_gemini)
    state = {"users": users, "tmp": tmp_path, "upload": upload, "prompts": prompts, "today_agg": [], "agg_generation": 1}

    def fake_load_agg(date_str):
        today = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%d")
        if date_str != today:
            return app_main.tweet_summarizer.AggSnapshot([], 0)
        return app_main.tweet_summarizer.AggSnapshot([dict(p) for p in state["today_agg"]], state["agg_generation"])

    def fake_upload_bytes(content, file_name, generation, date_str=None, **kwargs):
        if generation != state["agg_generation"]:
            raise app_main.gcs_upload_json.GcsGenerationConflict(f"{date_str}/{file_name}")
        upload(file_name, date_str=date_str)
        state["agg_generation"] += 1
        return state["agg_generation"]

    monkeypatch.setattr(app_main.tweet_summarizer, "load_summarized_posts_agg", fake_load_agg)
    monkeypatch.setattr(app_main.gcs_upload_json, "upload_bytes_if_generation_match", fake_upload_bytes)

    def install_client(pages):
        client = _FakeFxClient(pages)
        monkeypatch.setattr(tweet_collector, "_default_client_factory", lambda: client)
        state["client"] = client
        return client

    state["install_client"] = install_client
    return state


def test_fxtwitter_end_to_end_fallback_files_are_summarized_without_missing_posts(fallback_env):
    """폴백이 쓴 data/{user}_posts.json 의 글(자기 답글 포함)이 빠짐없이 요약 단계의 처리 대상이 된다."""
    now = dt.datetime.now(dt.timezone.utc)
    user_a, user_b = fallback_env["users"]
    a1 = _fx_status(user_a, now - dt.timedelta(hours=1), "An invented post about memory chip prices rising.")
    a2 = _fx_status(user_a, now - dt.timedelta(hours=1) + dt.timedelta(seconds=1),
                    "Continuation of the invented thread with more detail.",
                    replying_to={"screen_name": user_a, "status": a1["id"]})
    b1 = _fx_status(user_b, now - dt.timedelta(hours=2), "Another invented post about foundry capacity.")
    old_a = _fx_status(user_a, now - dt.timedelta(hours=30), "Too old invented post outside the window.")
    old_b = _fx_status(user_b, now - dt.timedelta(hours=30), "Too old invented post for second account.")
    fallback_env["install_client"]({(user_a, None): [a2, a1, old_a], (user_b, None): [b1, old_b]})

    app_main.run_tweet_batch()

    tmp = fallback_env["tmp"]
    with open(tmp / "data" / f"{user_a}_posts.json", encoding="utf-8") as f:
        saved_a = json.load(f)["data"]
    assert [p["id"] for p in saved_a] == [a2["id"], a1["id"]]
    with open(tmp / "data" / "summarized_posts.json", encoding="utf-8") as f:
        summarized = json.load(f)
    assert [p["url"] for p in summarized] == [p["url"] for p in saved_a] + [f"https://x.com/{user_b}/status/{b1['id']}"]
    assert all(p["translated_text"].startswith("가짜 번역") for p in summarized)
    assert len(fallback_env["prompts"]) == 3
    uploaded = [c.args[0] if c.args else c.kwargs["local_file_path"] for c in fallback_env["upload"].call_args_list]
    assert str(tmp / "data" / f"{user_a}_posts.json") in uploaded
    assert str(tmp / "data" / f"{user_b}_posts.json") in uploaded


def test_fxtwitter_end_to_end_all_users_failed_stops_before_summary(fallback_env):
    user_a, user_b = fallback_env["users"]
    failed = fx_module.FetchResult(kind=fx_module.FETCH_ERROR, http_status=503, detail="HTTP 503")
    fallback_env["install_client"]({(user_a, None): failed, (user_b, None): failed})

    with patch("src.main.tweet_summarizer.main") as mock_summary_main, \
         patch("src.main.count_tweet_posts") as mock_count:
        with pytest.raises(SystemExit) as exc:
            app_main.run_tweet_batch()

    assert exc.value.code == 1
    mock_summary_main.assert_not_called()
    mock_count.assert_not_called()
    fallback_env["upload"].assert_not_called()


def test_switching_collector_mid_day_resummarizes_only_changed_text_without_duplicates(fallback_env):
    """
    하루 중간에 쿠키 경로에서 폴백으로 바꾸면: 당일 누적에 같은 url·같은 본문이 있으면 재사용, 본문이 다르면(이모지 차이 등)
    다시 요약하고, 누적 파일에는 url 하나에 한 건만 남는다(이번 실행 결과가 남음).
    """
    now = dt.datetime.now(dt.timezone.utc)
    user_a, user_b = fallback_env["users"]
    same = _fx_status(user_a, now - dt.timedelta(hours=1), "Invented post whose text is identical on both paths.")
    changed = _fx_status(user_a, now - dt.timedelta(hours=2), "Invented post with an emoji only on fallback 🚀")
    b1 = _fx_status(user_b, now - dt.timedelta(hours=3), "Invented post that only the fallback collected.")
    old = _fx_status(user_a, now - dt.timedelta(hours=30), "Old invented post.")
    fallback_env["today_agg"] = [
        {"url": same["url"], "id": same["id"], "created_at": "x", "text": same["text"], "image_urls": [],
         "translated_text": "쿠키 경로 때 번역 (같은 본문)"},
        {"url": changed["url"], "id": changed["id"], "created_at": "x",
         "text": "Invented post with an emoji only on fallback", "image_urls": [],
         "translated_text": "쿠키 경로 때 번역 (이모지 없는 본문)"},
    ]
    fallback_env["install_client"]({(user_a, None): [same, changed, old],
                                    (user_b, None): [b1, _fx_status(user_b, now - dt.timedelta(hours=30), "Old.")]})

    app_main.run_tweet_batch()

    assert len(fallback_env["prompts"]) == 2                       # changed + b1 (same 는 재사용)
    assert any(changed["text"] in prompt for prompt in fallback_env["prompts"])
    with open(fallback_env["tmp"] / "data" / "summarized_posts_agg.json", encoding="utf-8") as f:
        agg = json.load(f)
    urls = [p["url"] for p in agg]
    assert len(urls) == len(set(urls)) == 3
    by_url = {p["url"]: p for p in agg}
    assert by_url[same["url"]]["translated_text"] == "쿠키 경로 때 번역 (같은 본문)"
    assert by_url[changed["url"]]["text"] == changed["text"]
    assert by_url[changed["url"]]["translated_text"].startswith("가짜 번역")
