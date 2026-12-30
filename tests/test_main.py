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
    """
    트윗 배치는 환경 변수 TWEET_COLLECTOR 로 수집기를, BATCH_WORK_DIR 로 작업 폴더를 고르므로, 테스트를 돌리는 셸의 값과 무관하게
    기본값(쿠키 경로, 실행별 임시 폴더)으로 둔다.
    """
    monkeypatch.delenv("TWEET_COLLECTOR", raising=False)
    monkeypatch.delenv("BATCH_WORK_DIR", raising=False)


@pytest.fixture(autouse=True)
def _forbid_real_external_calls(monkeypatch):
    """
    테스트가 따로 바꾸지 않은 실제 구현은 부르면 실패하게 막는다 (2026-12-19 사고 재발 방지: 변이 검사에서 이 파일의 테스트가
    진짜 폴백 수집기로 run_tweet_batch 를 끝까지 돌려 실제 FxTwitter 요청과 운영 GCS 덮어쓰기를 했다. 전체 차단은 tests/conftest.py).
    - 폴백 수집기의 기본 조회기 팩토리 (FxProfileClient 생성)
    - GCS 업로드 upload_local_file_to_gcs
    - GCS 다운로드 download_gcs_to_local (download_tweet_cookies 와 download_gcs_posts_json_to_local 의 실제 구현이 부르는 함수.
      download_tweet_cookies 자체는 막지 않는다: 그 반환값을 확인하는 테스트가 download_gcs_to_local 을 mock 하고 직접 부른다)
    - 누적 파일의 메모리 읽기 download_bytes_with_generation 과 조건부 쓰기 upload_bytes_if_generation_match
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
    monkeypatch.setattr(app_main.gcs_download_json, "download_bytes_with_generation",
                        forbid("gcs_download_json.download_bytes_with_generation"))
    monkeypatch.setattr(app_main.gcs_upload_json, "upload_bytes_if_generation_match",
                        forbid("gcs_upload_json.upload_bytes_if_generation_match"))
    monkeypatch.setattr(app_main.tweet_scrapper_post, "main", forbid("tweet_scrapper_post.main"))
    yield called
    assert called == [], f"테스트가 막아 둔 실제 구현을 불렀습니다: {called}"


@pytest.fixture
def fixed_work_dir(tmp_path, monkeypatch):
    """배치가 넘기는 작업 폴더를 인자로 대조할 수 있게 BATCH_WORK_DIR 를 테스트용 폴더로 둔다 (경로 문자열을 돌려줌)"""
    work_dir = str(tmp_path / "work")
    monkeypatch.setenv("BATCH_WORK_DIR", work_dir)
    return work_dir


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


# 쿠키 파일을 내려받지 못하면 BatchFailed 로 알리는 배치. 나머지는 조용히 돌아온다
BATCHES_RAISING_ON_COOKIE_FAILURE = ("run_tweet_batch", "run_tweet_2nd_batch")


@pytest.mark.parametrize("batch_name, args", TWEET_BATCHES)
def test_tweet_batch_stops_when_cookie_download_fails(caplog, batch_name, args):
    """
    쿠키 파일을 내려받지 못하면 [쿠키 파일 오류] 로그를 남기고 수집·요약을 실행하지 않는다.
    정기 배치(tweet, tweet_2nd)는 BatchFailed 를 올리고, 단일 계정 배치는 조용히 돌아온다.
    """
    with patch("src.main.download_tweet_cookies", return_value=False), \
         patch("src.main.tweet_scrapper_post.main") as mock_scrape_main, \
         patch("src.main.tweet_summarizer.main") as mock_summary_main, \
         patch("src.main.count_tweet_posts") as mock_count:
        if batch_name in BATCHES_RAISING_ON_COOKIE_FAILURE:
            with pytest.raises(app_main.BatchFailed):
                getattr(app_main, batch_name)(*args)
        else:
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


def test_rerun_targets_both_username_lists_and_passes_only_downloaded_users(fixed_work_dir):
    """
    TARGET_USERNAMES + TARGET_USERNAMES_2ND 를 대상으로 내려받고(두 목록에 모두 있는 사용자는 한 번만),
    실제로 내려받은 사용자만 요약과 건수 집계에 넘긴다. 셋 모두 같은 작업 폴더를 받는다.
    """
    with patch.object(app_main.tweet_scrapper_post, 'TARGET_USERNAMES', ['a', 'b', 'shared']), \
         patch.object(app_main.tweet_scrapper_post, 'TARGET_USERNAMES_2ND', ['shared', 'c', 'd']), \
         patch("src.main.gcs_download_json.download_gcs_posts_json_to_local", return_value=['a', 'shared', 'd']) as mock_download, \
         patch("src.main.tweet_summarizer.main") as mock_summary_main, \
         patch("src.main.count_tweet_posts") as mock_count:
        app_main.run_tweet_rerun_batch(RERUN_YMD)

    mock_download.assert_called_once_with(target_user_list=['a', 'b', 'shared', 'c', 'd'], target_date=RERUN_YMD,
                                          local_file_path=fixed_work_dir)
    mock_summary_main.assert_called_once_with(RERUN_YMD, tweet_usernames=['a', 'shared', 'd'], data_dir=fixed_work_dir)
    mock_count.assert_called_once_with(tweet_usernames=['a', 'shared', 'd'], data_dir=fixed_work_dir)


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
    (날짜, 파일명) -> JSON 문자열을 보관하는 메모리 기반 가짜 GCS. 다운로드하면 local_file_path 폴더에,
    받지 않으면 (실제 함수의 기본값처럼) 프로젝트 data 디렉토리에 쓴다.
    요약기의 누적 파일은 메모리로 읽고(download_bytes) generation 이 같을 때만 쓴다(upload_bytes. 파일이 없으면 generation 0).
    """

    def __init__(self, data_dir):
        self.data_dir = data_dir
        self.store = {}
        self.generations = {}   # 조건부로 쓴 파일의 generation. 테스트가 store 에 직접 넣은 파일은 1 로 본다
        self.downloads = []

    def download(self, file_name, date_str=None, local_file_path=None, **kwargs):
        self.downloads.append((date_str, file_name))
        if (date_str, file_name) not in self.store:
            return 1
        with open(os.path.join(local_file_path or self.data_dir, file_name), 'w', encoding='utf-8') as f:
            f.write(self.store[(date_str, file_name)])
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
def rerun_env(tmp_path, mocker, fixed_work_dir):
    """
    run_tweet_rerun_batch 를 실제 tweet_summarizer.main 까지 돌리되, 파일은 tmp_path 에서만 읽고 쓰며
    GCS 와 Gemini 는 모두 가짜로 대체한다.
    대상 사용자: TARGET_USERNAMES = [t1, t2], TARGET_USERNAMES_2ND = [s1, s2]
    첫 반환값은 배치의 작업 폴더(BATCH_WORK_DIR, tmp_path/work)다. 프로젝트 data 자리(tmp_path/data)와는 다른 폴더다.
    """
    project_data_dir = tmp_path / "data"
    project_data_dir.mkdir()
    data_dir = tmp_path / "work"
    data_dir.mkdir()
    assert str(data_dir) == fixed_work_dir
    gcs = _RerunGcs(project_data_dir)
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

    # 메일용 파일은 작업 폴더에만 있고 GCS 에는 올라가지 않는다
    summarized = json.loads((data_dir / 'summarized_posts.json').read_text(encoding='utf-8'))
    assert [p['id'] for p in summarized] == ['1', '2']
    assert (RERUN_YMD, 'summarized_posts.json') not in gcs.store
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


# (배치 함수, 인자, (기준 일자, 작업 폴더) -> 수집 호출 모양).
# 수집 호출 모양은 main.py 가 예전에 tweet_scrapper_post.main 을 부르던 모양에 작업 폴더(data_dir)만 더한 것이다
COLLECT_CASES = [
    ("run_tweet_batch", (), lambda ymd, work_dir: call(ymd, True, data_dir=work_dir)),
    ("run_tweet_2nd_batch", (),
     lambda ymd, work_dir: call(ymd, True, tweet_usernames=app_main.tweet_scrapper_post.TARGET_USERNAMES_2ND,
                                data_dir=work_dir)),
    ("run_tweet_single_user_batch", ("20261115", "fake_user"),
     lambda ymd, work_dir: call("20261115", True, "fake_user", data_dir=work_dir)),
    ("run_tweet_single_user_batch", ("20261115",),
     lambda ymd, work_dir: call("20261115", True, None, data_dir=work_dir)),
]


def _summary_calls(batch_name, ymd, work_dir):
    """배치마다 수집 뒤에 부르는 요약·건수 집계의 호출 (단일 계정 배치는 둘 다 부르지 않음)"""
    users_2nd = app_main.tweet_scrapper_post.TARGET_USERNAMES_2ND
    if batch_name == "run_tweet_batch":
        return [call(ymd, data_dir=work_dir)], [call(data_dir=work_dir)]
    if batch_name == "run_tweet_2nd_batch":
        return ([call(ymd, tweet_usernames=users_2nd, data_dir=work_dir)],
                [call(tweet_usernames=users_2nd, data_dir=work_dir)])
    return [], []


@pytest.mark.parametrize("batch_name, args, expected", COLLECT_CASES)
def test_default_collector_calls_scrapper_main_with_same_arguments(caplog, fixed_work_dir, batch_name, args, expected):
    """
    환경 변수가 없으면 지금과 같이 download_tweet_cookies() -> tweet_scrapper_post.main(...) 순서로 부르고,
    인자 모양(위치·키워드)도 작업 폴더(data_dir)가 더해진 것 말고는 지금과 같으며, WARNING 이상의 로그를 새로 남기지 않는다.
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
    assert mock_scrape_main.call_args_list == [expected(ymd, fixed_work_dir)]
    assert [name for name, _, _ in order.mock_calls] == ["download", "scrape"]
    summary_calls, count_calls = _summary_calls(batch_name, ymd, fixed_work_dir)
    assert mock_summary_main.call_args_list == summary_calls
    assert mock_count.call_args_list == count_calls
    assert not any(r.levelno >= logging.WARNING for r in caplog.records)


def test_prepare_tweet_collector_default_path():
    with patch("src.main.download_tweet_cookies", return_value=True):
        assert type(app_main.prepare_tweet_collector()) is tweet_collector.CookieTweetCollector
    with patch("src.main.download_tweet_cookies", return_value=False):
        assert app_main.prepare_tweet_collector() is None


@pytest.mark.parametrize("batch_name, args, expected", COLLECT_CASES)
def test_fxtwitter_collector_skips_cookie_download_and_scrapper_main(monkeypatch, caplog, fixed_work_dir,
                                                                     batch_name, args, expected):
    """
    TWEET_COLLECTOR=fxtwitter 면 쿠키를 내려받지 않고 tweet_scrapper_post.main 도 부르지 않으며,
    폴백 수집기의 collect 를 같은 인자 모양으로 부른다. 요약·건수 집계는 쿠키 경로와 같은 인자로 부른다.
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
    assert mock_collect.call_args_list == [expected(ymd, fixed_work_dir)]
    summary_calls, count_calls = _summary_calls(batch_name, ymd, fixed_work_dir)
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
def test_unknown_collector_value_uses_cookie_path(monkeypatch, caplog, fixed_work_dir, batch_name, args, expected):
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
    assert mock_scrape_main.call_args_list == [expected(ymd, fixed_work_dir)]
    assert any(r.levelno == logging.ERROR and "[수집기 설정 오류]" in r.getMessage() for r in caplog.records)


def test_local_guard_blocks_real_external_implementations(_forbid_real_external_calls):
    """이 파일의 autouse 픽스처가 막는 실제 구현은 부르면 AssertionError 이고 호출이 기록된다."""
    calls = [
        lambda: app_main.tweet_collector._default_client_factory(),
        lambda: app_main.gcs_upload_json.upload_local_file_to_gcs("x_posts.json", date_str=RERUN_YMD),
        lambda: app_main.gcs_download_json.download_gcs_to_local("tweet_cookies.json"),
        lambda: app_main.gcs_download_json.download_bytes_with_generation("x.json", date_str=RERUN_YMD),
        lambda: app_main.gcs_upload_json.upload_bytes_if_generation_match(b"[]", "x.json", 0, date_str=RERUN_YMD),
        lambda: app_main.tweet_scrapper_post.main(RERUN_YMD, True),
    ]
    for blocked_call in calls:
        with pytest.raises(AssertionError, match="실제 구현을 부르면 안 됩니다"):
            blocked_call()

    assert len(_forbid_real_external_calls) == 6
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
        with pytest.raises(app_main.BatchFailed):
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
def fallback_env(monkeypatch, tmp_path, fixed_work_dir):
    """
    TWEET_COLLECTOR=fxtwitter 로 run_tweet_batch 를 실제 select_collector·FxProfileTweetCollector·tweet_summarizer.main 으로 돌린다.
    - 수집기·요약기·건수 집계의 프로젝트 폴더를 tmp_path 로 바꿈 (data/ 에 쓰지 않음)
    - 작업 폴더는 BATCH_WORK_DIR 로 고정한 state["work"] (배치가 끝난 뒤 결과 파일을 확인할 수 있게. tmp_path/data 와 다른 폴더)
    - 기본 조회기 팩토리는 가짜 조회기, GCS 업로드(누적 파일의 조건부 쓰기 포함)·누적 파일 읽기·Gemini 는 가짜.
      두 가지 업로드는 모두 state["upload"] 에 기록된다 (누적 파일은 로컬 경로가 아니라 파일 이름으로).
      누적 파일로 올린 내용은 state["agg_contents"] 에도 차례로 남는다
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
    state = {"users": users, "tmp": tmp_path, "work": tmp_path / "work", "upload": upload, "prompts": prompts,
             "today_agg": [], "agg_generation": 1, "agg_contents": []}
    assert str(state["work"]) == fixed_work_dir

    def fake_load_agg(date_str):
        today = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%d")
        if date_str != today:
            return app_main.tweet_summarizer.AggSnapshot([], 0)
        return app_main.tweet_summarizer.AggSnapshot([dict(p) for p in state["today_agg"]], state["agg_generation"])

    def fake_upload_bytes(content, file_name, generation, date_str=None, **kwargs):
        if generation != state["agg_generation"]:
            raise app_main.gcs_upload_json.GcsGenerationConflict(f"{date_str}/{file_name}")
        upload(file_name, date_str=date_str)
        state["agg_contents"].append(json.loads(content.decode("utf-8")))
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
    """폴백이 작업 폴더에 쓴 {user}_posts.json 의 글(자기 답글 포함)이 빠짐없이 요약 단계의 처리 대상이 된다."""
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

    work = fallback_env["work"]
    with open(work / f"{user_a}_posts.json", encoding="utf-8") as f:
        saved_a = json.load(f)["data"]
    assert [p["id"] for p in saved_a] == [a2["id"], a1["id"]]
    with open(work / "summarized_posts.json", encoding="utf-8") as f:
        summarized = json.load(f)
    assert [p["url"] for p in summarized] == [p["url"] for p in saved_a] + [f"https://x.com/{user_b}/status/{b1['id']}"]
    assert all(p["translated_text"].startswith("가짜 번역") for p in summarized)
    assert len(fallback_env["prompts"]) == 3
    uploaded = [c.args[0] if c.args else c.kwargs["local_file_path"] for c in fallback_env["upload"].call_args_list]
    assert str(work / f"{user_a}_posts.json") in uploaded
    assert str(work / f"{user_b}_posts.json") in uploaded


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
    with open(fallback_env["work"] / "summarized_posts_agg.json", encoding="utf-8") as f:
        agg = json.load(f)
    urls = [p["url"] for p in agg]
    assert len(urls) == len(set(urls)) == 3
    by_url = {p["url"]: p for p in agg}
    assert by_url[same["url"]]["translated_text"] == "쿠키 경로 때 번역 (같은 본문)"
    assert by_url[changed["url"]]["text"] == changed["text"]
    assert by_url[changed["url"]]["translated_text"].startswith("가짜 번역")


# ---------------------------------------------------------------------------
# 배치 실행별 작업 폴더 (batch_work_dir, 환경 변수 BATCH_WORK_DIR)
# ---------------------------------------------------------------------------
import tempfile  # noqa: E402


@pytest.fixture
def temp_root(tmp_path, monkeypatch):
    """임시 폴더가 생기는 자리를 tmp_path 안의 빈 폴더로 바꾼다 (배치가 끝난 뒤 남은 폴더가 있는지 볼 수 있게)"""
    root = tmp_path / "temp_root"
    root.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(root))
    return root


def test_batch_work_dir_default_is_fresh_temp_dir_removed_on_exit(temp_root, caplog):
    with app_main.batch_work_dir("tweet_2nd") as work_dir:
        assert os.path.dirname(work_dir) == str(temp_root)
        assert os.path.basename(work_dir).startswith("tweet_2nd_")
        assert os.path.isdir(work_dir) and os.listdir(work_dir) == []
        with open(os.path.join(work_dir, "u_posts.json"), "w", encoding="utf-8") as f:
            f.write("{}")
        started = [r for r in caplog.records if work_dir in r.getMessage()]

    assert not os.path.exists(work_dir)
    assert os.listdir(temp_root) == []
    assert [(r.levelno, "tweet_2nd" in r.getMessage()) for r in started] == [(logging.INFO, True)]


def test_batch_work_dir_removed_when_block_raises_system_exit(temp_root):
    """수집기·요약기의 sys.exit(1) 로 나가도 폴더는 지워지고 SystemExit 는 그대로 올라간다."""
    with pytest.raises(SystemExit) as exc:
        with app_main.batch_work_dir("tweet") as work_dir:
            with open(os.path.join(work_dir, "u_posts.json"), "w", encoding="utf-8") as f:
                f.write("{}")
            sys.exit(1)

    assert exc.value.code == 1
    assert not os.path.exists(work_dir)
    assert os.listdir(temp_root) == []


def test_batch_work_dir_env_uses_given_dir_creates_it_and_keeps_it(tmp_path, temp_root, monkeypatch):
    """값이 있으면 그 폴더를 (없으면 만들어) 쓰고 지우지 않는다. 상대 경로는 실행 위치가 아니라 프로젝트 루트 기준이다."""
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.setattr(app_main, "pjt_home_path", str(project))
    absolute = tmp_path / "somewhere" / "work"

    for value, expected in [("out/nested", project / "out" / "nested"), (" out2 ", project / "out2"),
                            (str(absolute), absolute)]:
        monkeypatch.setenv("BATCH_WORK_DIR", value)
        assert not expected.exists()
        with app_main.batch_work_dir("tweet") as work_dir:
            assert work_dir == str(expected)
            (expected / "u_posts.json").write_text("{}", encoding="utf-8")
        assert (expected / "u_posts.json").read_text(encoding="utf-8") == "{}"

        # 이미 있는 폴더도 그대로 쓰고, 안의 파일도 SystemExit 뒤에도 남는다
        with pytest.raises(SystemExit):
            with app_main.batch_work_dir("tweet") as work_dir:
                assert work_dir == str(expected)
                sys.exit(1)
        assert os.listdir(expected) == ["u_posts.json"]

    assert os.listdir(temp_root) == []


@pytest.mark.parametrize("value", ["", "   ", "\t\n"])
def test_batch_work_dir_blank_env_is_treated_as_unset(tmp_path, temp_root, monkeypatch, value):
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.setattr(app_main, "pjt_home_path", str(project))
    monkeypatch.setenv("BATCH_WORK_DIR", value)

    with app_main.batch_work_dir("tweet") as work_dir:
        assert os.path.dirname(work_dir) == str(temp_root)

    assert not os.path.exists(work_dir)
    assert project.is_dir() and os.listdir(project) == []


def test_two_batch_runs_get_different_work_dirs(temp_root):
    """
    한 배치가 요약하는 동안 다른 배치가 처음부터 끝까지 돌아도 서로 다른 폴더를 쓰고, 나중 배치가 끝나며 지우는 것은
    자기 폴더뿐이다. 같은 배치를 다시 돌려도 새 빈 폴더를 받는다.
    """
    seen = []   # (수집할 때 받은 폴더, 그때 폴더 안의 파일)

    def collect(base_ymd, posts_json_upload, tweet_usernames=None, data_dir=None):
        seen.append((data_dir, os.listdir(data_dir)))
        with open(os.path.join(data_dir, f"run{len(seen)}_posts.json"), "w", encoding="utf-8") as f:
            f.write("{}")

    def summarize(base_ymd, tweet_usernames=None, data_dir=None):
        if len(seen) == 1:
            app_main.run_tweet_2nd_batch()
            assert os.listdir(data_dir) == ["run1_posts.json"]
            assert os.listdir(temp_root) == [os.path.basename(data_dir)]

    with patch("src.main.download_tweet_cookies", return_value=True), \
         patch("src.main.tweet_scrapper_post.main", side_effect=collect), \
         patch("src.main.tweet_summarizer.main", side_effect=summarize), \
         patch("src.main.count_tweet_posts"):
        app_main.run_tweet_batch()
        app_main.run_tweet_batch()

    assert len({folder for folder, _ in seen}) == 3
    assert [files for _, files in seen] == [[], [], []]
    assert os.listdir(temp_root) == []


@pytest.mark.parametrize("batch_name, args, steps", [
    ("run_tweet_batch", (), ["cookies", "collect", "summarize", "count"]),
    ("run_tweet_2nd_batch", (), ["cookies", "collect", "summarize", "count"]),
    ("run_tweet_single_user_batch", ("20261115", "fake_user"), ["cookies", "collect"]),
], ids=["tweet", "tweet_2nd", "tweet_single_user"])
def test_tweet_batches_pass_work_dir_to_collector_summarizer_and_count(tmp_path, monkeypatch, batch_name, args, steps):
    """수집·요약·건수 집계가 모두 BATCH_WORK_DIR 폴더를 받고, 부를 때 그 폴더가 이미 있다. (전체 인자 모양은 COLLECT_CASES 테스트가 본다)"""
    work_dir = tmp_path / "not_created_yet"
    monkeypatch.setenv("BATCH_WORK_DIR", str(work_dir))
    calls = []

    def step(name):
        def fake(*args, **kwargs):
            calls.append((name, kwargs.get("data_dir"), work_dir.is_dir()))
            return True
        return fake

    with patch("src.main.download_tweet_cookies", side_effect=step("cookies")), \
         patch("src.main.tweet_scrapper_post.main", side_effect=step("collect")), \
         patch("src.main.tweet_summarizer.main", side_effect=step("summarize")), \
         patch("src.main.count_tweet_posts", side_effect=step("count")):
        getattr(app_main, batch_name)(*args)

    assert calls == [(name, None if name == "cookies" else str(work_dir), True) for name in steps]


def test_rerun_downloads_posts_into_work_dir(tmp_path, temp_root, monkeypatch, mocker):
    """rerun 은 수집 파일을 이번 실행의 작업 폴더로 내려받아 요약기에 넘기고, 프로젝트 data 폴더는 건드리지 않는다."""
    project_data = tmp_path / "data"
    project_data.mkdir()
    monkeypatch.setattr(app_main, "pjt_home_path", str(tmp_path))
    monkeypatch.setattr(app_main.tweet_scrapper_post, "TARGET_USERNAMES", ["t1", "t2"])
    monkeypatch.setattr(app_main.tweet_scrapper_post, "TARGET_USERNAMES_2ND", ["s1"])
    gcs = _RerunGcs(project_data)
    gcs.store[(RERUN_YMD, "t1_posts.json")] = _collected("t1", "1", "t1 post")
    gcs.store[(RERUN_YMD, "s1_posts.json")] = _collected("s1", "2", "s1 post")
    mocker.patch.object(app_main.gcs_download_json, "download_gcs_to_local", side_effect=gcs.download)
    seen = {}

    def summarize(base_ymd, tweet_usernames=None, data_dir=None):
        seen.update(users=tweet_usernames, data_dir=data_dir, files=sorted(os.listdir(data_dir)))

    with patch("src.main.tweet_summarizer.main", side_effect=summarize), \
         patch("src.main.count_tweet_posts", wraps=app_main.count_tweet_posts) as spy_count:
        app_main.run_tweet_rerun_batch(RERUN_YMD)

    assert seen["users"] == ["t1", "s1"]
    assert seen["files"] == ["s1_posts.json", "t1_posts.json"]
    assert os.path.dirname(seen["data_dir"]) == str(temp_root)
    spy_count.assert_called_once_with(tweet_usernames=["t1", "s1"], data_dir=seen["data_dir"])
    assert os.listdir(project_data) == [] and os.listdir(temp_root) == []


def test_daily_dup_batch_passes_work_dir_to_dup_check_and_mail(monkeypatch, fixed_work_dir):
    monkeypatch.setenv("NVR_MAIL_PWD", "fake-pwd")
    order = MagicMock()
    with patch("src.main.tweet_daily_dup_check.main") as mock_dup, \
         patch("src.main.send_mail_tweet.main") as mock_mail:
        order.attach_mock(mock_dup, "dup")
        order.attach_mock(mock_mail, "mail")
        app_main.run_tweet_daily_dup_batch("20261115", "mix")

    assert order.mock_calls == [call.dup("20261115", "mix", data_dir=fixed_work_dir),
                                call.mail("fake-pwd", "20261115", data_dir=fixed_work_dir)]


def test_daily_dup_batch_end_to_end_mails_tagged_posts_from_work_dir(tmp_path, temp_root, monkeypatch, mocker):
    """
    기본(임시) 작업 폴더에서 실제 중복 체크와 메일 만들기를 이어 돌리면, 중복 체크가 쓴 파일로 메일을 만들고 HTML 을 올린 뒤
    폴더를 지운다. 프로젝트 data 폴더의 예전 메일용 파일은 쓰지도 고치지도 않는다. (GCS·메일 발송은 가짜)
    """
    project_data = tmp_path / "data"
    project_data.mkdir()
    stale = json.dumps([{"url": "u0", "created_at": "2026-11-01T00:00:00Z", "text": "STALE mail post over fifteen"}])
    (project_data / "summarized_posts.json").write_text(stale, encoding="utf-8")
    for module in (app_main, app_main.tweet_daily_dup_check, app_main.send_mail_tweet):
        monkeypatch.setattr(module, "pjt_home_path", str(tmp_path))
    monkeypatch.setenv("NVR_MAIL_PWD", "fake-pwd")

    def post(n, title):
        return {"url": f"https://x.com/u/status/{n}", "created_at": f"2026-11-15T0{n}:00:00Z",
                "text": f"invented post number {n} text", "title": title, "summary": "요약"}

    gcs = _RerunGcs(project_data)
    gcs.store[(RERUN_YMD, "summarized_posts_agg.json")] = json.dumps([post(1, "제목1"), post(2, "제목2")])
    gcs.store[(RERUN_PREV_YMD, "summarized_posts_agg.json")] = json.dumps([post(1, "전일 제목1")])
    monkeypatch.setattr(app_main.gcs_download_json, "download_bytes_with_generation", gcs.download_bytes)
    monkeypatch.setattr(app_main.gcs_upload_json, "upload_local_file_to_gcs", gcs.upload)
    monkeypatch.setattr(app_main.send_mail_tweet.send_mail, "load_recv_emails_from_config", lambda: ["a@example.com"])
    mock_send = mocker.patch.object(app_main.send_mail_tweet, "send_email_with_tweet")

    app_main.run_tweet_daily_dup_batch(RERUN_YMD)

    mock_send.assert_called_once()
    body = mock_send.call_args.args[-1]
    assert "[중복] 제목1" in body and "제목2" in body and "[중복] 제목2" not in body and "STALE" not in body
    html = [content for (ymd, name), content in gcs.store.items() if ymd == RERUN_YMD and name.endswith(".html")]
    assert html == [body]
    assert os.listdir(project_data) == ["summarized_posts.json"]
    assert (project_data / "summarized_posts.json").read_text(encoding="utf-8") == stale
    assert os.listdir(temp_root) == []


@pytest.mark.parametrize("failure", [None, SystemExit(1), RuntimeError("boom")], ids=["ok", "system_exit", "exception"])
@pytest.mark.parametrize("batch_name, args", [
    ("run_tweet_batch", ()),
    ("run_tweet_2nd_batch", ()),
    ("run_tweet_rerun_batch", (RERUN_YMD,)),
    ("run_tweet_single_user_batch", (RERUN_YMD, "fake_user")),
    ("run_tweet_daily_dup_batch", (RERUN_YMD,)),
])
def test_every_tweet_batch_removes_its_temp_work_dir(temp_root, batch_name, args, failure):
    """배치 5종 모두 기본 작업 폴더는 임시 폴더이고, 정상 종료·SystemExit·예외 어느 쪽으로 끝나도 지워진다."""
    folders = []

    def step(*args, data_dir=None, **kwargs):
        folders.append(data_dir)
        with open(os.path.join(data_dir, "x_posts.json"), "w", encoding="utf-8") as f:
            f.write("{}")
        if failure is not None:
            raise failure

    with patch("src.main.download_tweet_cookies", return_value=True), \
         patch("src.main.gcs_download_json.download_gcs_posts_json_to_local", return_value=["fake_user"]), \
         patch("src.main.tweet_scrapper_post.main", side_effect=step), \
         patch("src.main.tweet_summarizer.main", side_effect=step), \
         patch("src.main.tweet_daily_dup_check.main", side_effect=step), \
         patch("src.main.send_mail_tweet.main", side_effect=step), \
         patch("src.main.count_tweet_posts"):
        if failure is None:
            getattr(app_main, batch_name)(*args)
        else:
            with pytest.raises(type(failure)) as exc:
                getattr(app_main, batch_name)(*args)
            assert exc.value is failure

    assert folders and len(set(folders)) == 1
    assert os.path.dirname(folders[0]) == str(temp_root)
    assert os.listdir(temp_root) == []


@pytest.mark.parametrize("batch_name, args", TWEET_BATCHES + [("run_tweet_rerun_batch", (RERUN_YMD,))])
def test_early_return_removes_temp_work_dir(temp_root, batch_name, args):
    """쿠키를 내려받지 못했거나(수집 배치) GCS 에 수집 파일이 없어(rerun) 중간에 멈춰도(BatchFailed 포함) 임시 폴더가 남지 않는다."""
    during = []

    def stop(result):
        def fake(*args, **kwargs):
            during.append(len(os.listdir(temp_root)))
            return result
        return fake

    with patch("src.main.download_tweet_cookies", side_effect=stop(False)), \
         patch("src.main.gcs_download_json.download_gcs_posts_json_to_local", side_effect=stop([])):
        if batch_name in BATCHES_RAISING_ON_COOKIE_FAILURE:
            with pytest.raises(app_main.BatchFailed):
                getattr(app_main, batch_name)(*args)
        else:
            getattr(app_main, batch_name)(*args)

    assert during == [1]
    assert os.listdir(temp_root) == []


def test_stale_file_in_project_data_is_neither_summarized_nor_uploaded(fallback_env, temp_root, monkeypatch):
    """
    프로젝트 data 폴더에 예전 {user}_posts.json 이 있어도 기본(임시) 작업 폴더로 돈 배치는 그 글을 올리지도 요약하지도 않는다.
    예전 파일 자체도 지우거나 고치지 않는다. (fake_user_a 는 이번에 글이 0건, fake_user_b 는 1건)
    """
    monkeypatch.delenv("BATCH_WORK_DIR")
    now = dt.datetime.now(dt.timezone.utc)
    user_a, user_b = fallback_env["users"]
    project_data = fallback_env["tmp"] / "data"
    stale = {}
    for user in (user_a, user_b):
        stale[f"{user}_posts.json"] = _collected(user, "1", f"STALE post of {user} over fifteen chars")
        (project_data / f"{user}_posts.json").write_text(stale[f"{user}_posts.json"], encoding="utf-8")
    b1 = _fx_status(user_b, now - dt.timedelta(hours=1), "Fresh invented post about wafer supply.")
    old_a = _fx_status(user_a, now - dt.timedelta(hours=30), "Too old invented post outside the window.")
    old_b = _fx_status(user_b, now - dt.timedelta(hours=30), "Too old invented post for second account.")
    fallback_env["install_client"]({(user_a, None): [old_a], (user_b, None): [b1, old_b]})
    uploaded = {}   # 올린 파일 이름 -> 올릴 때의 내용 (작업 폴더는 배치가 끝나면 지워지므로 그때 읽어 둔다)

    def record_upload(local_file_path, date_str=None, **kwargs):
        if os.path.dirname(local_file_path):
            assert os.path.dirname(os.path.dirname(local_file_path)) == str(temp_root)
            with open(local_file_path, encoding="utf-8") as f:
                uploaded[os.path.basename(local_file_path)] = f.read()
        return 0

    fallback_env["upload"].side_effect = record_upload

    app_main.run_tweet_batch()

    assert f"{user_a}_posts.json" not in uploaded
    assert [p["id"] for p in json.loads(uploaded[f"{user_b}_posts.json"])["data"]] == [b1["id"]]
    assert not any("STALE" in content for content in uploaded.values())
    assert [[p["url"] for p in agg] for agg in fallback_env["agg_contents"]] == [[b1["url"]]]
    assert not any("STALE" in prompt for prompt in fallback_env["prompts"])
    assert {path.name: path.read_text(encoding="utf-8") for path in project_data.iterdir()} == stale
    assert os.listdir(temp_root) == []


def test_count_tweet_posts_uses_given_data_dir_and_defaults_to_project_data(tmp_path, monkeypatch):
    """data_dir 를 주면 그 폴더를, 주지 않으면 부르는 시점의 {프로젝트}/data 를 센다. 파일이 없는 사용자는 0 이다."""
    given = tmp_path / "given"
    project_data = tmp_path / "project" / "data"
    for folder, count in ((given, 3), (project_data, 1)):
        folder.mkdir(parents=True)
        (folder / "a_posts.json").write_text(json.dumps({"data": [{}] * count}), encoding="utf-8")
    monkeypatch.setattr(app_main, "pjt_home_path", str(tmp_path / "project"))
    monkeypatch.setattr(app_main.tweet_scrapper_post, "TARGET_USERNAMES", ["a", "b"])

    assert app_main.count_tweet_posts(data_dir=str(given))["cnt"].to_dict() == {"a": 3, "b": 0}
    assert app_main.count_tweet_posts(["a"], str(given))["cnt"].to_dict() == {"a": 3}
    assert app_main.count_tweet_posts()["cnt"].to_dict() == {"a": 1, "b": 0}


# ---------------------------------------------------------------------------
# 독립 검증에서 더한 테스트 (I1-2 단계 3·4): 프로젝트 data/ 격리, 겹쳐 도는 실행, 중복 체크 실패와 메일, 셸의 BATCH_WORK_DIR
# 배치를 기본(임시) 작업 폴더로 끝까지 돌린다. 조회기·GCS·Gemini·메일 발송은 가짜이고 글은 지어낸 글이다.
# ---------------------------------------------------------------------------
import builtins  # noqa: E402
import threading  # noqa: E402

MAIL_FILE = "summarized_posts.json"
AGG_FILE = "summarized_posts_agg.json"


def _today_and_yesterday():
    today = dt.datetime.now(dt.timezone.utc)
    return today.strftime("%Y%m%d"), (today - dt.timedelta(days=1)).strftime("%Y%m%d")


def _record_access(monkeypatch, folder):
    """folder(폴더 자체 포함)에 닿는 파일 함수 호출을 (함수 이름, 경로) 로 기록한다. 읽기와 있는지 확인도 포함하고, 막지는 않는다"""
    touched = []
    root = str(folder)

    def watch(owner, name):
        real = getattr(owner, name)

        def watched(*args, **kwargs):
            for arg in list(args[:2]) + list(kwargs.values()):
                if isinstance(arg, (str, os.PathLike)):
                    path = os.path.abspath(os.fspath(arg))
                    if path == root or path.startswith(root + os.sep):
                        touched.append((name, path))
            return real(*args, **kwargs)

        monkeypatch.setattr(owner, name, watched)

    watch(builtins, "open")
    for name in ("open", "listdir", "scandir", "mkdir", "makedirs", "remove", "unlink", "rename", "replace", "rmdir", "stat"):
        watch(os, name)
    for name in ("exists", "isfile", "isdir", "getsize", "getmtime"):
        watch(os.path, name)
    return touched


@pytest.fixture
def isolated_env(monkeypatch, tmp_path, temp_root, mocker):
    """
    배치 5종을 기본(임시) 작업 폴더로 실제 폴백 수집기·요약기·중복 체크·메일 만들기까지 돌리는 환경.
    - 모든 모듈의 프로젝트 폴더는 tmp_path 이고, 그 data/ 에는 예전 실행의 파일(STALE)이 종류별로 있다
    - state["touched"]: 그 data/ 에 닿은 파일 함수 호출, state["clients"]: 스레드 이름 -> 가짜 조회기 (없으면 "" 의 것)
    """
    users, users_2nd = ["fake_user_a", "fake_user_b"], ["fake_user_c", "fake_user_d"]
    project_data = tmp_path / "data"
    project_data.mkdir()
    for user in users + users_2nd:
        (project_data / f"{user}_posts.json").write_text(_collected(user, "1", f"STALE post of {user} over fifteen chars"),
                                                         encoding="utf-8")
    for name in (MAIL_FILE, AGG_FILE):
        (project_data / name).write_text(json.dumps([{
            "url": "https://x.com/stale/status/9", "id": "9", "created_at": "2026-11-15T00:00:00Z",
            "text": f"STALE content of {name}", "title": "STALE 제목", "summary": "STALE 요약"}]), encoding="utf-8")
    stale = {path.name: path.read_bytes() for path in project_data.iterdir()}

    for module in (app_main, app_main.tweet_collector, app_main.tweet_scrapper_post, app_main.tweet_summarizer,
                   app_main.tweet_daily_dup_check, app_main.send_mail_tweet):
        monkeypatch.setattr(module, "pjt_home_path", str(tmp_path))
    monkeypatch.setenv("TWEET_COLLECTOR", "fxtwitter")
    monkeypatch.setenv("NVR_MAIL_PWD", "fake-pwd")
    monkeypatch.setattr(app_main.tweet_scrapper_post, "TARGET_USERNAMES", users)
    monkeypatch.setattr(app_main.tweet_scrapper_post, "TARGET_USERNAMES_2ND", users_2nd)

    gcs = _RerunGcs(project_data)
    monkeypatch.setattr(app_main.gcs_download_json, "download_gcs_to_local", gcs.download)
    monkeypatch.setattr(app_main.gcs_download_json, "download_bytes_with_generation", gcs.download_bytes)
    monkeypatch.setattr(app_main.gcs_upload_json, "upload_local_file_to_gcs", gcs.upload)
    monkeypatch.setattr(app_main.gcs_upload_json, "upload_bytes_if_generation_match", gcs.upload_bytes)
    prompts = []
    monkeypatch.setattr(app_main.tweet_summarizer, "call_gemini_api",
                        lambda prompt: prompts.append(prompt) or f"가짜 번역 {len(prompts)}")
    clients = {}
    monkeypatch.setattr(tweet_collector, "_default_client_factory",
                        lambda: clients.get(threading.current_thread().name) or clients[""])
    monkeypatch.setattr(app_main.send_mail_tweet.send_mail, "load_recv_emails_from_config", lambda: ["a@example.com"])
    send = mocker.patch.object(app_main.send_mail_tweet, "send_email_with_tweet")
    return {"gcs": gcs, "prompts": prompts, "clients": clients, "send": send, "stale": stale, "temp_root": temp_root,
            "project_data": project_data, "touched": _record_access(monkeypatch, project_data)}


def test_access_recorder_sees_reads_and_existence_checks(isolated_env):
    """아래 테스트의 "닿지 않았다"가 뜻을 가지려면, 기록 함수가 읽기·있는지 확인·지우기 시도를 실제로 잡아야 한다."""
    path = isolated_env["project_data"] / "fake_user_a_posts.json"
    with open(path, encoding="utf-8"):
        pass
    os.path.isfile(str(path))
    app_main.tweet_scrapper_post.remove_stale_posts_file(str(isolated_env["project_data"]), "no_such_user")

    names = [name for name, _ in isolated_env["touched"]]
    assert "open" in names and names.count("isfile") >= 2


@pytest.mark.parametrize("batch_name, args, collected_user, expected_changed", [
    ("run_tweet_batch", (), "fake_user_b", {"fake_user_b_posts.json", AGG_FILE}),
    ("run_tweet_2nd_batch", (), "fake_user_d", {"fake_user_d_posts.json", AGG_FILE}),
    ("run_tweet_single_user_batch", (None, "fake_user_b"), "fake_user_b", {"fake_user_b_posts.json"}),
    ("run_tweet_rerun_batch", (), "fake_user_b", {AGG_FILE}),
    ("run_tweet_daily_dup_batch", ("today", "default"), None, {"<mail>.html"}),
    ("run_tweet_daily_dup_batch", ("today", "mix"), None, {"<mail>.html"}),
], ids=["tweet", "tweet_2nd", "tweet_single_user", "tweet_rerun", "daily_dup_default", "daily_dup_mix"])
def test_batch_end_to_end_never_touches_project_data_nor_existing_mail_file_in_gcs(
        isolated_env, batch_name, args, collected_user, expected_changed):
    """
    배치 5종을 끝까지 돌려도 프로젝트 data/ 를 읽지도 쓰지도(있는지 보지도) 않고, 거기 있던 예전 수집·누적·메일 파일의 내용이
    업로드·Gemini 요청·메일에 섞이지 않는다. GCS 의 기존 summarized_posts.json 은 그대로이고, 임시 폴더는 남지 않는다.
    """
    env, gcs = isolated_env, isolated_env["gcs"]
    today, yesterday = _today_and_yesterday()
    now = dt.datetime.now(dt.timezone.utc)
    for ymd in (yesterday, today):
        gcs.store[(ymd, MAIL_FILE)] = f'[{{"url": "existing mail file {ymd}"}}]'
    fresh = _fx_status(collected_user or "fake_user_b", now - dt.timedelta(minutes=1), "Fresh invented post about wafer supply.")
    if batch_name == "run_tweet_rerun_batch":
        gcs.store[(today, f"{collected_user}_posts.json")] = json.dumps({"data": [
            {"url": fresh["url"], "id": fresh["id"], "created_at": "x", "text": fresh["text"]}]})
    elif batch_name == "run_tweet_daily_dup_batch":
        args = (today, args[1])
        gcs.store[(today, AGG_FILE)] = json.dumps([{
            "url": fresh["url"], "id": fresh["id"], "created_at": f"{today}T00:00:00Z", "text": fresh["text"],
            "title": "새 제목", "summary": "요약"}])
    else:
        # 목록의 다른 계정은 수집 구간 안의 글이 0건이다
        all_users = app_main.tweet_scrapper_post.TARGET_USERNAMES + app_main.tweet_scrapper_post.TARGET_USERNAMES_2ND
        env["clients"][""] = _FakeFxClient({
            (user, None): ([fresh] if user == collected_user else [])
            + [_fx_status(user, now - dt.timedelta(hours=30), "Too old invented post.")] for user in all_users})
    before = dict(gcs.store)

    getattr(app_main, batch_name)(*args)

    assert env["touched"] == []
    changed = {name if not name.endswith(".html") else "<mail>.html"
               for (ymd, name), content in gcs.store.items() if before.get((ymd, name)) != content}
    assert changed == expected_changed
    assert not any("STALE" in content for content in gcs.store.values())
    assert not any("STALE" in prompt for prompt in env["prompts"])
    if batch_name == "run_tweet_daily_dup_batch":
        env["send"].assert_called_once()
        body = env["send"].call_args.args[-1]
        assert "새 제목" in body and "STALE" not in body
    else:
        env["send"].assert_not_called()
    assert os.listdir(env["temp_root"]) == []
    assert {path.name: path.read_bytes() for path in env["project_data"].iterdir()} == env["stale"]


def test_overlapping_batches_in_threads_do_not_see_each_others_files(isolated_env, monkeypatch):
    """
    같은 배치가 스레드 두 개에서 겹쳐 돈다: 둘 다 같은 계정을 (서로 다른 글로) 수집한 뒤, 먼저 실행이 끝까지 돌아 폴더를
    지우고 나서 나중 실행이 요약을 시작한다. 각 실행의 메일용 파일과 건수에는 자기 글만 있고, 누적에는 두 실행의 글이 다 있다.
    """
    env, gcs = isolated_env, isolated_env["gcs"]
    now = dt.datetime.now(dt.timezone.utc)
    user_a, user_b = app_main.tweet_scrapper_post.TARGET_USERNAMES
    fresh = {}
    for minutes, run in ((1, "run_first"), (2, "run_second")):
        fresh[run] = _fx_status(user_b, now - dt.timedelta(minutes=minutes), f"Fresh invented post seen by {run}.")
        env["clients"][run] = _FakeFxClient({
            (user_a, None): [_fx_status(user_a, now - dt.timedelta(hours=30), "Too old invented post.")],
            (user_b, None): [fresh[run], _fx_status(user_b, now - dt.timedelta(hours=30), "Too old invented post.")]})
    both_collected, first_done = threading.Barrier(2, timeout=30), threading.Event()
    seen, errors = {}, {}
    real_summarize, real_count = app_main.tweet_summarizer.main, app_main.count_tweet_posts

    def summarize(base_ymd, **kwargs):
        run, folder = threading.current_thread().name, kwargs["data_dir"]
        both_collected.wait()
        if run == "run_second":
            assert first_done.wait(30)
        files_before = sorted(os.listdir(folder))
        real_summarize(base_ymd, **kwargs)
        with open(os.path.join(folder, MAIL_FILE), encoding="utf-8") as f:
            seen[run] = {"folder": folder, "files": files_before, "mail_urls": [p["url"] for p in json.load(f)]}

    def count(**kwargs):
        seen[threading.current_thread().name]["count"] = real_count(**kwargs)["cnt"].to_dict()

    def run_batch():
        name = threading.current_thread().name
        try:
            app_main.run_tweet_batch()
        except BaseException as e:   # noqa: BLE001 - 스레드의 예외(SystemExit 포함)를 본 스레드에서 확인한다
            errors[name] = e
        finally:
            if name == "run_first":
                first_done.set()

    monkeypatch.setattr(app_main.tweet_summarizer, "main", summarize)
    monkeypatch.setattr(app_main, "count_tweet_posts", count)
    threads = [threading.Thread(target=run_batch, name=name, daemon=True) for name in ("run_first", "run_second")]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(60)

    assert errors == {} and not any(thread.is_alive() for thread in threads)
    assert seen["run_first"]["folder"] != seen["run_second"]["folder"]
    for run in ("run_first", "run_second"):
        assert seen[run]["files"] == [f"{user_b}_posts.json"]
        assert seen[run]["mail_urls"] == [fresh[run]["url"]]
        assert seen[run]["count"] == {user_a: 0, user_b: 1}
    aggs = [json.loads(content) for (_, name), content in gcs.store.items() if name == AGG_FILE]
    assert sorted(p["url"] for agg in aggs for p in agg) == sorted(post["url"] for post in fresh.values())
    assert env["touched"] == [] and os.listdir(env["temp_root"]) == []


@pytest.mark.parametrize("mode, failing_offset", [("default", 0), ("default", -1), ("mix", 0), ("mix", 1)],
                         ids=["default_base", "default_prev", "mix_base", "mix_next"])
@pytest.mark.parametrize("failure", ["gcs_error", "missing"])
def test_daily_dup_batch_sends_no_mail_when_dup_check_fails(isolated_env, monkeypatch, failure, mode, failing_offset):
    """
    중복 체크가 누적 파일을 GCS 예외로 읽지 못하면(어느 일자든) exit 1 이고 메일·HTML 업로드가 없다. 프로젝트 data/ 에 예전 메일용
    파일이 있어도 그것으로 보내지 않는다. 파일이 없는 것은 기준 일자일 때만 중단이고, 비교할 일자면 태그 없이 보낸다.
    """
    env, gcs = isolated_env, isolated_env["gcs"]
    base = dt.datetime.strptime(RERUN_YMD, "%Y%m%d")
    failing_ymd = (base + dt.timedelta(days=failing_offset)).strftime("%Y%m%d")
    for offset in (-1, 0, 1):
        ymd = (base + dt.timedelta(days=offset)).strftime("%Y%m%d")
        if failure == "gcs_error" or ymd != failing_ymd:
            gcs.store[(ymd, AGG_FILE)] = json.dumps([{
                "url": "https://x.com/u/status/1", "id": "1", "created_at": "2026-11-15T01:00:00Z",
                "text": "invented post number one text", "title": f"제목 {ymd}", "summary": "요약"}])

    def read(file_name, date_str=None, **kwargs):
        if failure == "gcs_error" and date_str == failing_ymd:
            raise OSError("no access")
        return gcs.download_bytes(file_name, date_str=date_str)

    monkeypatch.setattr(app_main.gcs_download_json, "download_bytes_with_generation", read)
    before = dict(gcs.store)

    if failure == "missing" and failing_offset != 0:
        app_main.run_tweet_daily_dup_batch(RERUN_YMD, mode)
        env["send"].assert_called_once()
        assert f"제목 {RERUN_YMD}" in env["send"].call_args.args[-1] and "[중복]" not in env["send"].call_args.args[-1]
    else:
        with pytest.raises(SystemExit) as exc:
            app_main.run_tweet_daily_dup_batch(RERUN_YMD, mode)
        assert exc.value.code == 1
        env["send"].assert_not_called()
        assert gcs.store == before
    assert env["touched"] == [] and os.listdir(env["temp_root"]) == []


def test_shell_batch_work_dir_does_not_reach_other_test_files(tmp_path):
    """
    셸에 BATCH_WORK_DIR 가 있어도 tests/conftest.py 가 지우므로, 이 파일 밖에서 run_tweet_batch 를 부르는 테스트
    (tests/test_network_guard.py 의 사고 재현)도 그 폴더를 만들거나 쓰지 않는다. (별도 pytest 프로세스로 확인)
    """
    shell_dir = tmp_path / "shell_work_dir"
    target = ("tests/test_network_guard.py::"
              "test_incident_reproduction_real_fallback_collector_cannot_reach_outside")
    proc = subprocess.run([sys.executable, "-m", "pytest", target, "-q", "-p", "no:cacheprovider"], cwd=pjt_home_path,
                          env=dict(os.environ, BATCH_WORK_DIR=str(shell_dir)), capture_output=True, text=True)

    assert proc.returncode == 0, f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
    assert "1 passed" in proc.stdout
    assert not shell_dir.exists()


# ---------------------------------------------------------------------------
# 뉴스 배치 (I3-2): 수집 섹션과 순서, 요약기가 읽는 파일 목록과의 일치
# ---------------------------------------------------------------------------

def test_news_batch_calls_sections_in_order(mocker):
    """섹션 10개를 정해진 순서로 수집하고 업로드 3번 뒤에 요약한다. 디일렉은 자동차 대신 방산에너지를 수집한다."""
    calls = []
    for name in ("news_crawler_zdnet", "news_crawler_thelec", "news_crawler_etnews", "gcs_upload_json", "news_summarizer"):
        mocker.patch.object(getattr(app_main, name), "main", side_effect=lambda *args, name=name: calls.append((name, *args)))

    app_main.run_news_batch()

    base_ymd = calls[0][-1]
    assert dt.datetime.strptime(base_ymd, "%Y%m%d")
    assert calls == [
        ("news_crawler_zdnet", "반도체", base_ymd),
        ("news_crawler_zdnet", "자동차", base_ymd),
        ("news_crawler_zdnet", "배터리", base_ymd),
        ("news_crawler_zdnet", "컴퓨팅", base_ymd),
        ("news_crawler_thelec", "반도체", base_ymd),
        ("news_crawler_thelec", "배터리", base_ymd),
        ("news_crawler_thelec", "방산에너지", base_ymd),
        ("news_crawler_etnews", "전자", base_ymd),
        ("news_crawler_etnews", "SW", base_ymd),
        ("news_crawler_etnews", "IT", base_ymd),
        ("gcs_upload_json", "zdnet", base_ymd),
        ("gcs_upload_json", "thelec", base_ymd),
        ("gcs_upload_json", "etnews", base_ymd),
        ("news_summarizer", base_ymd),
    ]


def test_news_batch_writes_every_file_the_summarizer_reads(tmp_path, mocker):
    """
    배치가 만드는 기사 파일은 요약기의 NEWS_SOURCE_LIST 와 빠짐없이 같다 (하나라도 없으면 요약기가 SystemExit(1) 로 끝난다).
    크롤러 main 은 진짜로 돌리고, 사이트를 읽는 크롤러 클래스와 GCS 업로드·요약은 가짜로 바꾼다.
    """
    (tmp_path / "data").mkdir()
    for module, class_name in ((app_main.news_crawler_zdnet, "NewsCrawler_ZDNet"),
                               (app_main.news_crawler_thelec, "ThelecNewsCrawler"),
                               (app_main.news_crawler_etnews, "NewsCrawlerEtnews")):
        mocker.patch.object(module, "pjt_home_path", str(tmp_path))
        mocker.patch.object(module, class_name).return_value.fetch_articles.return_value = []
    mocker.patch.object(app_main.gcs_upload_json, "main")
    mocker.patch.object(app_main.news_summarizer, "main")

    app_main.run_news_batch()

    assert sorted(os.listdir(tmp_path / "data")) == sorted(
        f"{source}_articles.json" for source in app_main.news_summarizer.NEWS_SOURCE_LIST)


# ---------------------------------------------------------------------------
# 정기 트윗 배치의 수집 실패 알림 (F3-2, src/services/batch_alert.py). 응답 코드까지 보는 테스트는 test_execute_batch_endpoint.py
# 상태 파일과 전송은 가짜다. 웹훅 주소도 지어낸 값이고 접속하지 않는다
# ---------------------------------------------------------------------------
import contextlib  # noqa: E402
from types import SimpleNamespace  # noqa: E402

from src.services import batch_alert  # noqa: E402
from src.services.tweet_collect_report import AccountFailure, CollectAbort, CollectAborted, CollectReport  # noqa: E402

ALERT_WEBHOOK = "http://127.0.0.1:1/hooks/SECRET-TOKEN"
LAST_OK_RUN = {"started_at": "2026-12-28T00:00:00Z", "status": "ok", "signature": "ok", "failed_users": [],
               "user_streaks": {}, "streak": 0, "since": None}


class _AlertStore:
    """상태를 메모리에 두는 가짜 저장소. 두 정기 배치의 지난 실행이 모두 정상인 상태에서 시작한다"""

    def __init__(self):
        self.state = {**batch_alert.empty_state(), "last_run": {"tweet": LAST_OK_RUN, "tweet_2nd": LAST_OK_RUN}}
        self.on_load = lambda: None
        self.loads = self.saves = 0

    def load(self):
        self.loads += 1
        self.on_load()
        return self.state, 1

    def save(self, state, generation):
        self.saves += 1
        self.state = state


@pytest.fixture
def alert(monkeypatch):
    """웹훅을 설정하고 저장소와 전송을 가짜로 바꾼다. store 는 가짜 저장소, texts 는 보낸 글"""
    store, texts = _AlertStore(), []
    monkeypatch.setenv("MATTERMOST_WEBHOOK_URL", ALERT_WEBHOOK)
    monkeypatch.setattr(batch_alert, "default_store", lambda: store)
    monkeypatch.setattr(batch_alert, "make_sender", lambda url: texts.append)
    return SimpleNamespace(store=store, texts=texts)


@contextlib.contextmanager
def _faked_tweet_steps(collect=None, cookies=True):
    """정기 트윗 배치의 쿠키 내려받기·수집·요약·건수 집계를 가짜로 바꾼다. collect 는 수집의 반환값이나 올릴 예외"""
    raised = collect if isinstance(collect, BaseException) else None
    with patch("src.main.download_tweet_cookies", return_value=cookies), \
         patch("src.main.tweet_scrapper_post.main", return_value=collect, side_effect=raised) as mock_collect, \
         patch("src.main.tweet_summarizer.main") as mock_summary, \
         patch("src.main.count_tweet_posts") as mock_count:
        yield mock_collect, mock_summary, mock_count


def _alert_lines(caplog):
    return [r.getMessage() for r in caplog.records if r.name == batch_alert.logger.name]


def _partial_report():
    return CollectReport(collector="cookie", targets=["a", "b"], succeeded=["a"], total_posts=3,
                         failed=[AccountFailure("b", "TimeoutException")])


def _aborted():
    return CollectAborted(CollectReport(collector="cookie", targets=["a", "b"],
                                        abort=CollectAbort("login", "쿠키 로그인에 실패해 수집을 시작하지 못했습니다")))


SCHEDULED_TWEET_BATCHES = [("run_tweet_batch", "tweet"), ("run_tweet_2nd_batch", "tweet_2nd")]


@pytest.mark.parametrize("webhook", [None, "", " \t\n"], ids=["unset", "empty", "blank"])
@pytest.mark.parametrize("make_collect, cookies", [
    (lambda: None, True), (_partial_report, True), (_aborted, True), (lambda: RuntimeError("boom"), True), (lambda: None, False),
], ids=["ok", "partial", "aborted", "exception", "no_cookies"])
@pytest.mark.parametrize("batch_name, batch_type", SCHEDULED_TWEET_BATCHES)
def test_without_webhook_batch_runs_as_if_there_were_no_alert(monkeypatch, caplog, fixed_work_dir, batch_name, batch_type,
                                                              make_collect, cookies, webhook):
    """
    웹훅이 없거나 비어 있으면 저장소도 전송 함수도 만들지 않고, 감시기를 아무 일도 하지 않는 것으로 바꿔 돌린 배치와
    수집·요약·집계 호출, 반환값, 예외, 로그가 모두 같다.
    """
    if webhook is None:
        monkeypatch.delenv("MATTERMOST_WEBHOOK_URL", raising=False)
    else:
        monkeypatch.setenv("MATTERMOST_WEBHOOK_URL", webhook)
    default_store, make_sender = MagicMock(name="default_store"), MagicMock(name="make_sender")
    monkeypatch.setattr(batch_alert, "default_store", default_store)
    monkeypatch.setattr(batch_alert, "make_sender", make_sender)
    collect = make_collect()

    def run():
        caplog.clear()
        returned = raised = None
        with _faked_tweet_steps(collect, cookies) as steps:
            try:
                returned = getattr(app_main, batch_name)()
            except (Exception, SystemExit) as e:
                raised = e
        return (returned, type(raised), str(raised), [step.call_args_list for step in steps],
                [(r.name, r.levelno, r.getMessage()) for r in caplog.records]), raised

    watched, raised = run()
    assert _alert_lines(caplog) == [] and "[수집 알림]" not in caplog.text
    no_watch = MagicMock(side_effect=lambda batch_type: contextlib.nullcontext(MagicMock()))
    monkeypatch.setattr(batch_alert, "watch_batch", no_watch)
    unwatched, _ = run()

    no_watch.assert_called_once_with(batch_type)    # 비교 대상이 정말 감시기 없는 실행인지
    assert watched == unwatched
    if isinstance(collect, BaseException):
        assert raised is collect
    default_store.assert_not_called()
    make_sender.assert_not_called()


@pytest.mark.parametrize("batch_name, batch_type", SCHEDULED_TWEET_BATCHES)
def test_ok_batch_with_webhook_leaves_one_info_line_and_writes_nothing(caplog, alert, batch_name, batch_type):
    """지난 실행도 정상이면 상태 파일을 읽기만 하고, 로그는 INFO 한 줄이다."""
    collected = CollectReport(collector="cookie", targets=["a"], succeeded=["a"], total_posts=1)
    with _faked_tweet_steps(collected):
        getattr(app_main, batch_name)()

    assert _alert_lines(caplog) == [f"[수집 알림] batch_type={batch_type} outcome=ok notices=0 sent=0 pending=0 state=unchanged"]
    assert alert.texts == [] and (alert.store.loads, alert.store.saves) == (1, 0)


@pytest.mark.parametrize("returned", [None, MagicMock(name="collect_result"), 0, {"failed": ["b"]}],
                         ids=["none", "magic_mock", "int", "dict"])
def test_collect_result_that_is_not_a_report_is_treated_as_no_report(caplog, alert, returned):
    with _faked_tweet_steps(returned) as (_, mock_summary, mock_count):
        assert app_main.run_tweet_batch() is None

    mock_summary.assert_called_once()
    mock_count.assert_called_once()
    assert _alert_lines(caplog) == ["[수집 알림] batch_type=tweet outcome=ok notices=0 sent=0 pending=0 state=unchanged"]
    assert alert.texts == []


@pytest.mark.parametrize("collected", [_partial_report(), _aborted()], ids=["partial", "aborted"])
@pytest.mark.parametrize("batch_name", ["run_tweet_batch", "run_tweet_2nd_batch"])
def test_alert_is_handled_after_work_dir_is_removed(temp_root, alert, batch_name, collected):
    """작업 폴더 정리가 먼저 끝나고 알림 처리가 그 뒤에 돈다. 배치가 어떻게 끝나든 같다."""
    left_at_load = []
    alert.store.on_load = lambda: left_at_load.append(os.listdir(temp_root))
    with _faked_tweet_steps(collected) as (mock_collect, _, _):
        with pytest.raises(CollectAborted) if isinstance(collected, CollectAborted) else contextlib.nullcontext():
            getattr(app_main, batch_name)()

    assert os.path.dirname(mock_collect.call_args.kwargs["data_dir"]) == str(temp_root)
    assert left_at_load == [[]]
    assert len(alert.texts) == 1


def test_keyboard_interrupt_passes_through_without_alert(caplog, alert):
    """배치의 결과가 아니므로 알림을 만들지 않는다. run_batch_and_respond 도 잡지 않는다."""
    interrupt = KeyboardInterrupt()
    with _faked_tweet_steps(interrupt), pytest.raises(KeyboardInterrupt) as exc:
        app_main.run_batch_and_respond("tweet", app_main.run_tweet_batch)

    assert exc.value is interrupt
    assert (alert.store.loads, alert.store.saves, alert.texts, _alert_lines(caplog)) == (0, 0, [], [])


@pytest.mark.parametrize("failure", [None, SystemExit(1)], ids=["ok", "failed"])
@pytest.mark.parametrize("batch_name, args", [
    ("run_news_batch", ()),
    ("run_tweet_rerun_batch", (RERUN_YMD,)),
    ("run_tweet_single_user_batch", (RERUN_YMD, "fake_user")),
    ("run_tweet_daily_dup_batch", (RERUN_YMD,)),
])
def test_other_batches_do_not_pass_through_alert(monkeypatch, caplog, mocker, batch_name, args, failure):
    """알림 대상은 정기 트윗 배치 2종뿐이다. 나머지는 웹훅이 있어도, 실패해도 알림 코드를 지나지 않는다."""
    monkeypatch.setenv("MATTERMOST_WEBHOOK_URL", ALERT_WEBHOOK)
    alert_functions = [mocker.patch.object(batch_alert, name) for name in ("watch_batch", "default_store", "make_sender")]
    steps = [mocker.patch.object(getattr(app_main, name), "main", side_effect=failure)
             for name in ("news_crawler_zdnet", "news_crawler_thelec", "news_crawler_etnews", "gcs_upload_json",
                          "news_summarizer", "tweet_scrapper_post", "tweet_summarizer", "tweet_daily_dup_check", "send_mail_tweet")]
    mocker.patch.object(app_main, "download_tweet_cookies", return_value=True)
    mocker.patch.object(app_main.gcs_download_json, "download_gcs_posts_json_to_local", return_value=["fake_user"])
    mocker.patch.object(app_main, "count_tweet_posts")

    with pytest.raises(SystemExit) if failure else contextlib.nullcontext():
        getattr(app_main, batch_name)(*args)

    assert any(step.called for step in steps)
    assert [function.call_count for function in alert_functions] == [0, 0, 0]
    assert "[수집 알림]" not in caplog.text


def test_shell_webhook_is_removed_by_conftest():
    """셸에 웹훅 주소가 있는 채 테스트를 돌려도 tests/conftest.py 가 지운다. (실제 채널과 운영 상태 파일에 닿지 않게)"""
    script = """
import importlib.util
import os

assert os.environ["MATTERMOST_WEBHOOK_URL"]
spec = importlib.util.spec_from_file_location("shell_webhook_conftest", os.path.join("tests", "conftest.py"))
spec.loader.exec_module(importlib.util.module_from_spec(spec))
assert "MATTERMOST_WEBHOOK_URL" not in os.environ
"""
    proc = subprocess.run([sys.executable, "-c", script], cwd=pjt_home_path,
                          env=dict(os.environ, MATTERMOST_WEBHOOK_URL=ALERT_WEBHOOK), capture_output=True, text=True)

    assert proc.returncode == 0, f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
