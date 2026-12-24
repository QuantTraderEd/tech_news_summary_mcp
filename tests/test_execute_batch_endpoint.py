"""
POST /execute-batch 를 HTTP 로 부르는 테스트 (실행 방식과 응답 계약)

- 정기 배치 3종(news, tweet, tweet_2nd)은 응답 전에 끝까지 돌고, 끝나면 200·실패하면 500 을 JSON 본문으로 돌려준다.
- 나머지 3종(tweet_rerun, tweet_single_user, tweet_daily_dup)은 백그라운드로 넘기고 바로 200·빈 본문을 돌려준다.

배치 함수 6개는 autouse 픽스처가 모두 가짜로 바꿔 둔다. 실제 배치 함수를 거치는 테스트만 되돌려 쓰고, 그 안의 수집·요약은 가짜로 바꾼다.
"""
import os
import site
import inspect
import logging
from types import SimpleNamespace
from unittest.mock import MagicMock, call, patch

import pytest
from fastapi.testclient import TestClient

src_path = os.path.dirname(__file__)
pjt_home_path = os.path.join(src_path, os.pardir)
pjt_home_path = os.path.abspath(pjt_home_path)
site.addsitedir(pjt_home_path)

from src import main as app_main

BATCH_FUNCTIONS = [
    "run_news_batch",
    "run_tweet_batch",
    "run_tweet_2nd_batch",
    "run_tweet_rerun_batch",
    "run_tweet_single_user_batch",
    "run_tweet_daily_dup_batch",
]
REAL_BATCH_FUNCTIONS = {name: getattr(app_main, name) for name in BATCH_FUNCTIONS}

BACKGROUND_LOG = "Successfully run batch.. batch will run background.."


@pytest.fixture(autouse=True)
def fake_batches(monkeypatch):
    """배치 함수 6개를 가짜로 바꾼다 (실제 배치가 돌지 않게). 배치 함수 이름 -> 가짜 를 돌려줌"""
    # 테스트를 돌리는 셸의 값과 무관하게 기본값(쿠키 경로, 실행별 임시 폴더)으로 둔다
    monkeypatch.delenv("TWEET_COLLECTOR", raising=False)
    monkeypatch.delenv("BATCH_WORK_DIR", raising=False)

    fakes = {name: MagicMock(name=name, return_value=None) for name in BATCH_FUNCTIONS}
    for name, fake in fakes.items():
        monkeypatch.setattr(app_main, name, fake)
    return fakes


@pytest.fixture
def client():
    return TestClient(app_main.app)


def _assert_only_called(fake_batches, batch_name, expected_call):
    """batch_name 만 expected_call 모양으로 한 번 불리고 나머지 5개는 불리지 않았는지 본다"""
    calls = {name: fake.call_args_list for name, fake in fake_batches.items() if fake.called}
    assert calls == {batch_name: [expected_call]}


def _messages(caplog, level):
    return [r.getMessage() for r in caplog.records if r.levelno == level]


def _failure_records(caplog):
    return [r for r in caplog.records if r.levelno == logging.ERROR and r.getMessage().startswith("[배치 실패]")]


# ---------------------------------------------------------------------------
# 정기 배치 3종: 응답 전에 끝까지 실행
# ---------------------------------------------------------------------------

def test_execute_batch_is_sync_function():
    """async def 면 배치가 이벤트 루프를 막아 GET / (활성 검사)가 답하지 못한다."""
    assert inspect.iscoroutinefunction(app_main.execute_batch) is False


@pytest.mark.parametrize("body, batch_name", [
    ({"batch_type": "news"}, "run_news_batch"),
    ({"batch_type": "tweet", "params": {}}, "run_tweet_batch"),
    ({"batch_type": "tweet_2nd"}, "run_tweet_2nd_batch"),
], ids=["news", "tweet", "tweet_2nd"])
def test_sync_batch_types_call_function_once(client, fake_batches, body, batch_name):
    response = client.post("/execute-batch", json=body)

    _assert_only_called(fake_batches, batch_name, call())
    assert response.status_code == 200
    result = response.json()
    assert set(result) == {"batch_type", "status", "elapsed_sec"}
    assert result["batch_type"] == body["batch_type"]
    assert result["status"] == "completed"
    assert isinstance(result["elapsed_sec"], float) and result["elapsed_sec"] >= 0


def test_success_logs_start_and_end(client, caplog):
    client.post("/execute-batch", json={"batch_type": "tweet", "params": {}})

    infos = _messages(caplog, logging.INFO)
    started = [i for i, m in enumerate(infos) if m == "Worker received task for batch_type: tweet with params: {}"]
    ended = [i for i, m in enumerate(infos) if m.startswith("[배치 종료] batch_type=tweet status=completed")]
    assert len(started) == 1 and len(ended) == 1
    assert started[0] < ended[0]
    assert not any(BACKGROUND_LOG in m for m in infos)


@pytest.mark.parametrize("failure, status", [(None, "completed"), (RuntimeError("boom"), "failed")], ids=["ok", "failed"])
def test_elapsed_sec_is_rounded_monotonic_difference(client, fake_batches, monkeypatch, caplog, failure, status):
    """elapsed_sec 는 time.monotonic() 차이를 소수 첫째 자리로 반올림한 값이고, 로그에도 같은 값을 적는다."""
    ticks = iter([1000.0, 1463.24])
    # time 모듈의 monotonic 을 바꾸면 이벤트 루프도 그 값을 쓰므로, src.main 이 보는 이름만 바꾼다
    monkeypatch.setattr(app_main, "time", SimpleNamespace(monotonic=lambda: next(ticks)))
    fake_batches["run_tweet_batch"].side_effect = failure

    response = client.post("/execute-batch", json={"batch_type": "tweet"})

    assert (response.json()["status"], response.json()["elapsed_sec"]) == (status, 463.2)
    if failure is None:
        assert "[배치 종료] batch_type=tweet status=completed elapsed=463.2s" in _messages(caplog, logging.INFO)
    else:
        assert "[배치 실패] batch_type=tweet elapsed=463.2s error=RuntimeError: boom" in _messages(caplog, logging.ERROR)


# ---------------------------------------------------------------------------
# 정기 배치 3종: 실패 전달
# ---------------------------------------------------------------------------

def test_batch_exception_returns_500(client, fake_batches, caplog):
    fake_batches["run_tweet_batch"].side_effect = RuntimeError("boom")

    response = client.post("/execute-batch", json={"batch_type": "tweet"})

    assert response.status_code == 500
    result = response.json()
    assert set(result) == {"batch_type", "status", "elapsed_sec", "error"}
    assert result["batch_type"] == "tweet"
    assert result["status"] == "failed"
    assert isinstance(result["elapsed_sec"], float) and result["elapsed_sec"] >= 0
    assert result["error"] == "RuntimeError: boom"

    records = _failure_records(caplog)
    assert len(records) == 1
    assert "batch_type=tweet" in records[0].getMessage() and "error=RuntimeError: boom" in records[0].getMessage()
    assert records[0].exc_info[0] is RuntimeError and records[0].exc_info[2] is not None
    assert not any("[배치 종료]" in m for m in _messages(caplog, logging.INFO))


def test_batch_system_exit_1_returns_500(client, fake_batches, caplog):
    """서비스 모듈은 실패를 sys.exit(1) 로 알린다."""
    fake_batches["run_news_batch"].side_effect = SystemExit(1)

    response = client.post("/execute-batch", json={"batch_type": "news"})

    assert response.status_code == 500
    result = response.json()
    assert (result["batch_type"], result["status"], result["error"]) == ("news", "failed", "SystemExit: 1")
    records = _failure_records(caplog)
    assert len(records) == 1 and records[0].exc_info[0] is SystemExit


@pytest.mark.parametrize("code", [0, None])
def test_batch_system_exit_0_or_none_is_success(client, fake_batches, caplog, code):
    fake_batches["run_tweet_batch"].side_effect = SystemExit(code)

    response = client.post("/execute-batch", json={"batch_type": "tweet"})

    assert response.status_code == 200
    assert response.json()["status"] == "completed" and "error" not in response.json()
    assert any(m.startswith("[배치 종료] batch_type=tweet status=completed") for m in _messages(caplog, logging.INFO))
    assert _failure_records(caplog) == []


def test_batch_failed_returns_500(client, fake_batches):
    fake_batches["run_tweet_2nd_batch"].side_effect = app_main.BatchFailed("x")

    response = client.post("/execute-batch", json={"batch_type": "tweet_2nd"})

    assert response.status_code == 500
    result = response.json()
    assert (result["batch_type"], result["status"], result["error"]) == ("tweet_2nd", "failed", "BatchFailed: x")


def test_error_text_is_truncated(client, fake_batches):
    fake_batches["run_tweet_batch"].side_effect = RuntimeError("가" * 1000)

    response = client.post("/execute-batch", json={"batch_type": "tweet"})

    assert app_main.ERROR_TEXT_MAX == 200
    error = response.json()["error"]
    assert len(error) == 200
    assert error == ("RuntimeError: " + "가" * 1000)[:200]


def test_keyboard_interrupt_is_not_caught():
    """실패로 보는 것은 Exception 과 SystemExit 뿐이다. (엔드포인트로 부르면 테스트의 이벤트 루프가 멈추므로 함수를 직접 부른다)"""
    with pytest.raises(KeyboardInterrupt):
        app_main.run_batch_and_respond("tweet", MagicMock(side_effect=KeyboardInterrupt()))


@pytest.mark.parametrize("batch_type, batch_name", [
    ("tweet", "run_tweet_batch"),
    ("tweet_2nd", "run_tweet_2nd_batch"),
])
def test_cookie_download_failure_returns_500_without_collecting(client, monkeypatch, caplog, batch_type, batch_name):
    """쿠키 파일을 내려받지 못하면 수집·요약을 하지 않고 500 으로 알린다. (실제 배치 함수를 거친다)"""
    monkeypatch.setattr(app_main, batch_name, REAL_BATCH_FUNCTIONS[batch_name])
    with patch("src.main.download_tweet_cookies", return_value=False) as mock_download, \
         patch("src.main.tweet_scrapper_post.main") as mock_scrape_main, \
         patch("src.main.tweet_summarizer.main") as mock_summary_main, \
         patch("src.main.count_tweet_posts") as mock_count:
        response = client.post("/execute-batch", json={"batch_type": batch_type})

    assert response.status_code == 500
    result = response.json()
    assert (result["batch_type"], result["status"]) == (batch_type, "failed")
    assert result["error"].startswith("BatchFailed: ")
    assert any("[쿠키 파일 오류]" in m for m in _messages(caplog, logging.ERROR))
    mock_download.assert_called_once_with()
    mock_scrape_main.assert_not_called()
    mock_summary_main.assert_not_called()
    mock_count.assert_not_called()


# ---------------------------------------------------------------------------
# 나머지 3종: 백그라운드 실행 (예전 동작 그대로)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("body, batch_name, expected_call", [
    ({"batch_type": "tweet_rerun", "params": {"base_ymd": "20261129"}}, "run_tweet_rerun_batch", call("20261129")),
    ({"batch_type": "tweet_rerun"}, "run_tweet_rerun_batch", call(None)),
    ({"batch_type": "tweet_single_user", "params": {"base_ymd": "20261129", "tweet_username": "wallstengine"}},
     "run_tweet_single_user_batch", call("20261129", "wallstengine")),
    ({"batch_type": "tweet_single_user", "params": {}}, "run_tweet_single_user_batch", call(None, None)),
    ({"batch_type": "tweet_daily_dup", "params": {"base_ymd": "20261017", "mode": "mix"}},
     "run_tweet_daily_dup_batch", call("20261017", "mix")),
    ({"batch_type": "tweet_daily_dup"}, "run_tweet_daily_dup_batch", call(None, "default")),
], ids=["rerun", "rerun_no_params", "single_user", "single_user_empty_params", "daily_dup", "daily_dup_no_params"])
def test_background_batch_types_are_unchanged(client, fake_batches, caplog, body, batch_name, expected_call):
    response = client.post("/execute-batch", json=body)

    assert response.status_code == 200
    assert response.content == b""
    _assert_only_called(fake_batches, batch_name, expected_call)
    infos = _messages(caplog, logging.INFO)
    assert f"Worker received task for batch_type: {body['batch_type']} with params: {body.get('params', {})}" in infos
    assert f"{BACKGROUND_LOG}: {body['batch_type']}" in infos
    assert not any("[배치 종료]" in m for m in infos)


@pytest.mark.parametrize("batch_type, batch_name", [
    ("tweet_rerun", "run_tweet_rerun_batch"),
    ("tweet_single_user", "run_tweet_single_user_batch"),
    ("tweet_daily_dup", "run_tweet_daily_dup_batch"),
])
def test_background_batch_types_return_200_even_when_batch_raises(fake_batches, batch_type, batch_name):
    """응답이 배치보다 먼저 정해지므로 배치가 예외를 내도 200·빈 본문이다."""
    fake_batches[batch_name].side_effect = RuntimeError("boom")
    client = TestClient(app_main.app, raise_server_exceptions=False)

    response = client.post("/execute-batch", json={"batch_type": batch_type})

    fake_batches[batch_name].assert_called_once()
    assert response.status_code == 200
    assert response.content == b""


# ---------------------------------------------------------------------------
# 그 밖
# ---------------------------------------------------------------------------

def test_unknown_batch_type_still_returns_204_with_warning(client, fake_batches, caplog):
    response = client.post("/execute-batch", json={"batch_type": "unknown"})

    assert response.status_code == 204
    assert response.content == b""
    assert not any(fake.called for fake in fake_batches.values())
    assert "Error: Unknown batch type 'unknown'." in _messages(caplog, logging.WARNING)


def test_health_check_still_answers(client):
    response = client.get("/")

    assert response.status_code == 200
    assert response.json() == "Tech News Summary (FASTAPI) Good!!"
