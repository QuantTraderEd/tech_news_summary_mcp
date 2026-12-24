"""
POST /execute-batch 를 HTTP 로 부르는 테스트 (실행 방식과 응답 계약)

- 정기 배치 3종(news, tweet, tweet_2nd)은 응답 전에 끝까지 돌고, 끝나면 200·실패하면 500 을 JSON 본문으로 돌려준다.
- 나머지 3종(tweet_rerun, tweet_single_user, tweet_daily_dup)은 백그라운드로 넘기고 바로 200·빈 본문을 돌려준다.
- 본문이 요청 모델(src/batch_request.py)에 맞지 않으면 아무 배치도 돌리지 않고 422 를 돌려준다.

배치 함수 6개는 autouse 픽스처가 모두 가짜로 바꿔 둔다. 실제 배치 함수를 거치는 테스트만 되돌려 쓰고, 그 안의 수집·요약은 가짜로 바꾼다.
"""
import io
import os
import json
import sys
import site
import inspect
import logging
import tempfile
import threading
from types import SimpleNamespace
from unittest.mock import MagicMock, call, patch

import pytest
from fastapi.testclient import TestClient

src_path = os.path.dirname(__file__)
pjt_home_path = os.path.join(src_path, os.pardir)
pjt_home_path = os.path.abspath(pjt_home_path)
site.addsitedir(pjt_home_path)

from src import main as app_main
from src.batch_request import batch_request_adapter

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


def _assert_rejected(response, fake_batches, caplog):
    """본문 검증에서 거절됐는지 본다: 422, 배치 함수 호출 0회, [배치 요청 거부] WARNING 한 줄, 시작 로그 없음. 그 WARNING 을 돌려줌"""
    assert response.status_code == 422
    assert response.json()["detail"]
    assert not any(fake.called for fake in fake_batches.values())
    assert not any("Worker received task" in r.getMessage() for r in caplog.records)
    rejected = [m for m in _messages(caplog, logging.WARNING) if m.startswith("[배치 요청 거부]")]
    assert len(rejected) == 1
    return rejected[0]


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

def test_health_check_still_answers(client):
    response = client.get("/")

    assert response.status_code == 200
    assert response.json() == "Tech News Summary (FASTAPI) Good!!"


# ---------------------------------------------------------------------------
# 독립 검증 보강: 실행 순서와 이벤트 루프
# ---------------------------------------------------------------------------

SYNC_TYPES = [("news", "run_news_batch"), ("tweet", "run_tweet_batch"), ("tweet_2nd", "run_tweet_2nd_batch")]
BACKGROUND_TYPES = [
    ("tweet_rerun", "run_tweet_rerun_batch"),
    ("tweet_single_user", "run_tweet_single_user_batch"),
    ("tweet_daily_dup", "run_tweet_daily_dup_batch"),
]


def _events_of_one_request(fake_batches, batch_type, batch_name):
    """요청 하나에서 배치가 끝난 시점과 응답이 나가기 시작한 시점의 순서를 돌려줌"""
    events = []
    fake_batches[batch_name].side_effect = lambda *args: events.append("batch_end")

    async def recording_app(scope, receive, send):
        async def recording_send(message):
            if message["type"] == "http.response.start":
                events.append("response_start")
            await send(message)

        await app_main.app(scope, receive, recording_send)

    TestClient(recording_app).post("/execute-batch", json={"batch_type": batch_type})
    return events


@pytest.mark.parametrize("batch_type, batch_name", SYNC_TYPES)
def test_sync_batch_finishes_before_response_starts(fake_batches, batch_type, batch_name):
    assert _events_of_one_request(fake_batches, batch_type, batch_name) == ["batch_end", "response_start"]


@pytest.mark.parametrize("batch_type, batch_name", BACKGROUND_TYPES)
def test_background_batch_runs_after_response_starts(fake_batches, batch_type, batch_name):
    assert _events_of_one_request(fake_batches, batch_type, batch_name) == ["response_start", "batch_end"]


@pytest.mark.parametrize("batch_type, batch_name", SYNC_TYPES)
def test_health_check_answers_while_sync_batch_is_running(fake_batches, batch_type, batch_name):
    """
    배치가 도는 동안 같은 이벤트 루프가 GET / (활성 검사)에 답하고, 배치 응답은 배치가 끝날 때까지 나가지 않는다.
    배치가 이벤트 루프를 막으면 GET / 는 가짜 배치의 대기 시간(5초)이 지난 뒤에야 답하므로 실패한다.
    """
    started, release, finished = threading.Event(), threading.Event(), threading.Event()

    def blocking_batch():
        started.set()
        release.wait(timeout=5)
        finished.set()

    fake_batches[batch_name].side_effect = blocking_batch
    responses = []

    # with 로 열어야 요청들이 이벤트 루프 하나를 같이 쓴다
    with TestClient(app_main.app) as client:
        worker = threading.Thread(
            target=lambda: responses.append(client.post("/execute-batch", json={"batch_type": batch_type})), daemon=True)
        worker.start()
        try:
            assert started.wait(timeout=5)
            health = client.get("/")
            running_when_health_answered = not finished.is_set()
            answered_before_batch_end = bool(responses)
        finally:
            release.set()
            worker.join(timeout=10)

    assert health.status_code == 200
    assert running_when_health_answered
    assert not answered_before_batch_end
    assert [r.status_code for r in responses] == [200]


# ---------------------------------------------------------------------------
# 독립 검증 보강: 정기 배치의 그 밖의 입력
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("batch_type, batch_name", SYNC_TYPES)
@pytest.mark.parametrize("failure, error", [
    (SystemExit(1), "SystemExit: 1"),
    (RuntimeError("boom"), "RuntimeError: boom"),
], ids=["system_exit", "exception"])
def test_each_sync_batch_type_reports_failure(client, fake_batches, batch_type, batch_name, failure, error):
    fake_batches[batch_name].side_effect = failure

    response = client.post("/execute-batch", json={"batch_type": batch_type})

    assert response.status_code == 500
    result = response.json()
    assert (result["batch_type"], result["status"], result["error"]) == (batch_type, "failed", error)


@pytest.mark.parametrize("batch_type, batch_name", SYNC_TYPES)
@pytest.mark.parametrize("params", [
    {"key": "value"},                                   # 2026-12-24 의 운영 Scheduler 본문
    {"base_ymd": "20200101", "tweet_username": "x"},    # 정기 배치는 params 를 쓰지 않는다
], ids=["scheduler_body", "undefined_params"])
def test_sync_batch_types_reject_undefined_params(client, fake_batches, caplog, batch_type, batch_name, params):
    """정기 배치는 받는 인자가 없으므로 params 에 키가 있으면 무시하지 않고 거절한다. 같은 본문에서 키만 빼면 돈다."""
    response = client.post("/execute-batch", json={"batch_type": batch_type, "params": params})

    _assert_rejected(response, fake_batches, caplog)
    assert [(e["type"], e["loc"]) for e in response.json()["detail"]] == [
        ("extra_forbidden", ["body", batch_type, "params", key]) for key in params]

    assert client.post("/execute-batch", json={"batch_type": batch_type, "params": {}}).status_code == 200
    _assert_only_called(fake_batches, batch_name, call())


@pytest.mark.parametrize("exit_arg, error", [
    (2, "SystemExit: 2"),
    (-1, "SystemExit: -1"),
    ("수집을 중단합니다", "SystemExit: 수집을 중단합니다"),
    ("", "SystemExit: "),    # 빈 문자열도 0·None 이 아니다 (파이썬의 종료 코드로는 1)
], ids=["two", "negative", "text", "empty_text"])
def test_sys_exit_with_other_codes_returns_500(client, fake_batches, exit_arg, error):
    fake_batches["run_tweet_batch"].side_effect = lambda: sys.exit(exit_arg)

    response = client.post("/execute-batch", json={"batch_type": "tweet"})

    assert response.status_code == 500
    assert response.json()["error"] == error


@pytest.mark.parametrize("failure, error", [
    (RuntimeError(), "RuntimeError: "),
    (KeyError(), "KeyError: "),
    (KeyError("data"), "KeyError: 'data'"),
], ids=["runtime_error", "key_error", "key_error_with_key"])
def test_exception_without_message(client, fake_batches, failure, error):
    fake_batches["run_tweet_batch"].side_effect = failure

    response = client.post("/execute-batch", json={"batch_type": "tweet"})

    assert response.status_code == 500
    assert response.json()["error"] == error


@pytest.mark.parametrize("total_length", [199, 200, 201])
def test_error_text_boundary_with_korean(client, fake_batches, caplog, total_length):
    """200자는 바이트가 아니라 글자 수다. 200자까지는 그대로이고 201자부터 자른다."""
    message = "한" * (total_length - len("RuntimeError: ") - 1) + "끝"
    full = f"RuntimeError: {message}"
    assert len(full) == total_length
    fake_batches["run_tweet_batch"].side_effect = RuntimeError(message)

    response = client.post("/execute-batch", json={"batch_type": "tweet"})

    assert response.json()["error"] == full[:200]
    assert _failure_records(caplog)[0].getMessage().endswith(f" error={full[:200]}")


@pytest.mark.parametrize("returned", [True, False, 0, 1, "failed", {"status": "failed"}])
def test_return_value_of_batch_function_is_ignored(client, fake_batches, returned):
    """성공·실패는 예외로만 가른다. 돌려준 값은 응답에 넣지 않는다."""
    fake_batches["run_tweet_batch"].return_value = returned

    response = client.post("/execute-batch", json={"batch_type": "tweet"})

    assert response.status_code == 200
    assert set(response.json()) == {"batch_type", "status", "elapsed_sec"}
    assert response.json()["status"] == "completed"


def test_consecutive_requests_do_not_share_result(client, fake_batches, caplog):
    """같은 종류를 이어서 불러도 앞 요청의 실패가 다음 응답에 남지 않는다."""
    fake_batches["run_tweet_batch"].side_effect = [RuntimeError("first"), None, SystemExit(1)]

    responses = [client.post("/execute-batch", json={"batch_type": "tweet"}) for _ in range(3)]

    assert [r.status_code for r in responses] == [500, 200, 500]
    assert [r.json().get("error") for r in responses] == ["RuntimeError: first", None, "SystemExit: 1"]
    assert fake_batches["run_tweet_batch"].call_args_list == [call(), call(), call()]
    assert len(_failure_records(caplog)) == 2


# ---------------------------------------------------------------------------
# 독립 검증 보강: 실제 배치 함수를 거치는 실패 전달
# ---------------------------------------------------------------------------

NEWS_STEPS = ["news_crawler_zdnet", "news_crawler_thelec", "news_crawler_etnews", "gcs_upload_json", "news_summarizer"]


@pytest.mark.parametrize("failing_step", NEWS_STEPS)
def test_real_news_batch_sys_exit_returns_500(client, monkeypatch, failing_step):
    """서비스 모듈의 sys.exit(1) 이 실제 run_news_batch 를 지나 500 이 되고, 뒤 단계는 돌지 않는다."""
    monkeypatch.setattr(app_main, "run_news_batch", REAL_BATCH_FUNCTIONS["run_news_batch"])
    steps = {name: MagicMock(name=name) for name in NEWS_STEPS}
    steps[failing_step].side_effect = lambda *args: sys.exit(1)
    for name, fake in steps.items():
        monkeypatch.setattr(getattr(app_main, name), "main", fake)

    response = client.post("/execute-batch", json={"batch_type": "news"})

    assert response.status_code == 500
    assert response.json()["error"] == "SystemExit: 1"
    assert steps[failing_step].call_count == 1
    assert not any(steps[name].called for name in NEWS_STEPS[NEWS_STEPS.index(failing_step) + 1:])


@pytest.mark.parametrize("batch_type, batch_name", SYNC_TYPES[1:])
@pytest.mark.parametrize("failing_step", ["collect", "summarize"])
def test_real_tweet_batch_sys_exit_returns_500_and_removes_work_dir(client, monkeypatch, tmp_path,
                                                                    batch_type, batch_name, failing_step):
    monkeypatch.setattr(app_main, batch_name, REAL_BATCH_FUNCTIONS[batch_name])
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    work_dirs_during_batch = []

    def stop(*args, **kwargs):
        work_dirs_during_batch.append(len(os.listdir(tmp_path)))
        sys.exit(1)

    collector = MagicMock(name="collector")
    summarize = MagicMock(name="summarize")
    count = MagicMock(name="count")
    (collector.collect if failing_step == "collect" else summarize).side_effect = stop
    monkeypatch.setattr(app_main, "prepare_tweet_collector", MagicMock(return_value=collector))
    monkeypatch.setattr(app_main.tweet_summarizer, "main", summarize)
    monkeypatch.setattr(app_main, "count_tweet_posts", count)

    response = client.post("/execute-batch", json={"batch_type": batch_type})

    assert response.status_code == 500
    assert response.json()["error"] == "SystemExit: 1"
    assert work_dirs_during_batch == [1]
    assert os.listdir(tmp_path) == []
    count.assert_not_called()


# ---------------------------------------------------------------------------
# 독립 검증 보강: 나머지 3종의 느슨한 params
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("body, batch_name, expected_call", [
    ({"batch_type": "tweet_single_user"}, "run_tweet_single_user_batch", call(None, None)),
    ({"batch_type": "tweet_rerun", "params": {"base_ymd": 20261129, "extra": 1}}, "run_tweet_rerun_batch", call(20261129)),
    ({"batch_type": "tweet_single_user", "params": {"username": "x"}}, "run_tweet_single_user_batch", call(None, None)),
    ({"batch_type": "tweet_daily_dup", "params": {"base_ymd": "", "mode": "abc", "extra": 1}},
     "run_tweet_daily_dup_batch", call("", "abc")),
    ({"batch_type": "tweet_daily_dup", "params": {"mode": None}}, "run_tweet_daily_dup_batch", call(None, None)),
], ids=["single_user_no_params", "rerun_int_and_extra", "single_user_unknown_key", "daily_dup_unknown_mode",
        "daily_dup_null_mode"])
def test_background_batch_types_pass_params_as_before(client, fake_batches, body, batch_name, expected_call):
    response = client.post("/execute-batch", json=body)

    assert response.status_code == 200
    assert response.content == b""
    _assert_only_called(fake_batches, batch_name, expected_call)


# ---------------------------------------------------------------------------
# 독립 검증 보강: 오류 문구에 짝 없는 서로게이트 문자
# ---------------------------------------------------------------------------

LONE_SURROGATE_MESSAGE = "bad \ud83d end"


def test_lone_surrogate_in_error_still_returns_500(fake_batches):
    """Scheduler 는 실패(500)로 알고, 워커는 다음 요청에 답한다."""
    fake_batches["run_tweet_batch"].side_effect = RuntimeError(LONE_SURROGATE_MESSAGE)
    client = TestClient(app_main.app, raise_server_exceptions=False)

    response = client.post("/execute-batch", json={"batch_type": "tweet"})

    assert response.status_code == 500
    assert client.get("/").status_code == 200


def test_lone_surrogate_in_error_keeps_json_body(fake_batches):
    fake_batches["run_tweet_batch"].side_effect = RuntimeError(LONE_SURROGATE_MESSAGE)
    client = TestClient(app_main.app, raise_server_exceptions=False)

    response = client.post("/execute-batch", json={"batch_type": "tweet"})

    assert response.json()["status"] == "failed"


def test_lone_surrogate_in_error_keeps_failure_log(fake_batches, monkeypatch):
    """운영의 stdout 처럼 UTF-8 로 인코딩하는 핸들러에 [배치 실패] 줄이 남아야 한다."""
    buffer = io.BytesIO()
    stream = io.TextIOWrapper(buffer, encoding="utf-8")
    handler = logging.StreamHandler(stream)
    handler.handleError = lambda record: None    # 인코딩 실패 때 stderr 에 쓰는 "--- Logging error ---" 출력을 끈다
    fake_batches["run_tweet_batch"].side_effect = RuntimeError(LONE_SURROGATE_MESSAGE)
    client = TestClient(app_main.app, raise_server_exceptions=False)

    app_main.logger.addHandler(handler)
    try:
        client.post("/execute-batch", json={"batch_type": "tweet"})
        stream.flush()
    finally:
        app_main.logger.removeHandler(handler)

    assert "[배치 실패]" in buffer.getvalue().decode("utf-8")


@pytest.fixture
def utf8_log():
    """운영의 stdout 처럼 UTF-8 로 인코딩하는 핸들러를 src.main 의 로거에 붙인다. 지금까지 남은 출력을 돌려주는 함수를 내줌"""
    buffer = io.BytesIO()
    stream = io.TextIOWrapper(buffer, encoding="utf-8")
    handler = logging.StreamHandler(stream)
    handler.setFormatter(app_main.formatter)
    lost = []
    handler.handleError = lambda record: lost.append(record.getMessage())

    def read():
        stream.flush()
        assert lost == [], "핸들러가 쓰지 못한 로그가 있습니다"
        return buffer.getvalue().decode("utf-8")

    app_main.logger.addHandler(handler)
    yield read
    app_main.logger.removeHandler(handler)


@pytest.mark.parametrize("failure, error", [
    (RuntimeError(LONE_SURROGATE_MESSAGE), "RuntimeError: bad \\ud83d end"),
    (SystemExit(LONE_SURROGATE_MESSAGE), "SystemExit: bad \\ud83d end"),
], ids=["exception", "system_exit"])
def test_lone_surrogate_in_error_is_escaped_in_json_body(client, fake_batches, failure, error):
    """인코딩할 수 없는 문자는 사라지지 않고 역슬래시 표기로 보인다."""
    fake_batches["run_tweet_batch"].side_effect = failure

    response = client.post("/execute-batch", json={"batch_type": "tweet"})

    assert response.status_code == 500
    assert response.headers["content-type"] == "application/json"
    response.content.decode("utf-8")
    result = response.json()
    assert set(result) == {"batch_type", "status", "elapsed_sec", "error"}
    assert (result["batch_type"], result["status"], result["error"]) == ("tweet", "failed", error)


@pytest.mark.parametrize("message, escaped", [
    ("\ud83d" * 100, "\\ud83d" * 100),                          # 원래는 200자보다 짧고, 바꾼 뒤에 200자를 넘는다
    ("가" * 185 + "\ud83d" * 10, "가" * 185 + "\\ud83d" * 10),    # 역슬래시 표기의 중간에서 잘린다
], ids=["longer_only_after_escape", "cut_inside_escape"])
def test_error_text_is_escaped_before_truncation(client, fake_batches, message, escaped):
    fake_batches["run_tweet_batch"].side_effect = RuntimeError(message)

    response = client.post("/execute-batch", json={"batch_type": "tweet"})

    response.content.decode("utf-8")
    error = response.json()["error"]
    assert len(error) == 200
    assert error == f"RuntimeError: {escaped}"[:200]


def _raise_with_surrogate_only_in_cause():
    try:
        raise ValueError(LONE_SURROGATE_MESSAGE)
    except ValueError as e:
        raise RuntimeError("boom") from e


@pytest.mark.parametrize("side_effect, error, last_lines", [
    (RuntimeError("boom"), "RuntimeError: boom", ["RuntimeError: boom"]),
    (RuntimeError(LONE_SURROGATE_MESSAGE), "RuntimeError: bad \\ud83d end", ["RuntimeError: bad \\ud83d end"]),
    (SystemExit(LONE_SURROGATE_MESSAGE), "SystemExit: bad \\ud83d end", ["SystemExit: bad \\ud83d end"]),
    # error 에는 없고 traceback 에만 있는 경우 두 가지
    (RuntimeError("가" * 300 + "\ud83d"), "RuntimeError: " + "가" * 186, ["RuntimeError: " + "가" * 300 + "\\ud83d"]),
    (_raise_with_surrogate_only_in_cause, "RuntimeError: boom", ["ValueError: bad \\ud83d end", "RuntimeError: boom"]),
], ids=["encodable", "exception", "system_exit", "after_200_chars", "only_in_cause"])
def test_failure_log_and_traceback_reach_utf8_stream(client, fake_batches, utf8_log, side_effect, error, last_lines):
    """[배치 실패] 줄 바로 다음에 traceback 이 남는다. 인코딩할 수 있는 오류든 아니든 모양이 같다."""
    fake_batches["run_tweet_batch"].side_effect = side_effect

    response = client.post("/execute-batch", json={"batch_type": "tweet"})

    assert response.json()["error"] == error
    lines = utf8_log().splitlines()
    failed = [i for i, line in enumerate(lines) if "[배치 실패]" in line]
    assert len(failed) == 1
    assert "[ERROR]" in lines[failed[0]] and lines[failed[0]].endswith(f" error={error}")
    traceback_lines = lines[failed[0] + 1:]
    assert traceback_lines[0] == "Traceback (most recent call last):"
    assert traceback_lines.count("Traceback (most recent call last):") == len(last_lines)
    assert [line for line in traceback_lines if line in last_lines] == last_lines
    assert traceback_lines[-1] == last_lines[-1]


# ---------------------------------------------------------------------------
# 요청 본문 검증 (src/batch_request.py 의 BatchRequest)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("body", [
    {"batch_type": "nws"},
    {"params": {}},
    {"batch_type": "tweet", "params": {"key": "value"}},    # 2026-12-24 의 운영 Scheduler 본문
    {"batch_type": "tweet_2nd", "params": {"key": "value"}},
    {"batch_type": "news", "params": {"key": "value"}},
    {"batch_type": "news", "params": {"base_ymd": "20261129"}},
    {"batch_type": "news", "parms": {}},
], ids=["unknown_type", "no_type", "tweet_scheduler_body", "tweet_2nd_scheduler_body", "news_scheduler_body",
        "news_base_ymd", "news_misspelled_params"])
def test_invalid_request_returns_422_and_runs_nothing(client, fake_batches, caplog, body):
    response = client.post("/execute-batch", json=body)

    _assert_rejected(response, fake_batches, caplog)


def test_unknown_batch_type_is_no_longer_204(client, fake_batches, caplog):
    response = client.post("/execute-batch", json={"batch_type": "nws"})

    assert response.status_code != 204
    assert "union_tag_invalid" in _assert_rejected(response, fake_batches, caplog)


@pytest.mark.parametrize("body, batch_name, expected_call", [
    ({"batch_type": "tweet_rerun", "params": {"base_ymd_t": "20261129"}}, "run_tweet_rerun_batch", call(None)),
    ({"batch_type": "tweet_single_user", "params": {"anything": 1}, "extra": 1},
     "run_tweet_single_user_batch", call(None, None)),
    ({"batch_type": "tweet_daily_dup", "params": {"mode": "MIX"}}, "run_tweet_daily_dup_batch", call(None, "MIX")),
], ids=["rerun", "single_user", "daily_dup"])
def test_background_batch_types_keep_free_form_params(client, fake_batches, caplog, body, batch_name, expected_call):
    response = client.post("/execute-batch", json=body)

    assert response.status_code == 200
    assert response.content == b""
    _assert_only_called(fake_batches, batch_name, expected_call)
    assert _messages(caplog, logging.WARNING) == []


def test_non_json_content_type_returns_422(client, fake_batches, caplog):
    response = client.post("/execute-batch", content=json.dumps({"batch_type": "tweet"}).encode("utf-8"),
                           headers={"Content-Type": "application/octet-stream"})

    _assert_rejected(response, fake_batches, caplog)


@pytest.mark.parametrize("content", [b'{"batch_type": "tweet"', b""], ids=["broken_json", "empty_body"])
def test_broken_json_and_empty_body_return_422(client, fake_batches, caplog, content):
    response = client.post("/execute-batch", content=content, headers={"Content-Type": "application/json"})

    _assert_rejected(response, fake_batches, caplog)


def test_start_log_shows_params_as_dict(client, caplog):
    client.post("/execute-batch", json={"batch_type": "tweet"})
    client.post("/execute-batch", json={"batch_type": "tweet_daily_dup", "params": {"base_ymd": "20261017", "mode": "mix"}})

    started = [m for m in _messages(caplog, logging.INFO) if m.startswith("Worker received task")]
    assert started == [
        "Worker received task for batch_type: tweet with params: {}",
        "Worker received task for batch_type: tweet_daily_dup with params: {'base_ymd': '20261017', 'mode': 'mix'}",
    ]


def test_openapi_schema_builds(client):
    assert client.get("/openapi.json").status_code == 200


def test_rejection_log_has_type_and_location_of_each_error_without_values(client, fake_batches, caplog):
    """로그에는 오류마다 종류와 위치만 적고, 요청이 보낸 값은 옮기지 않는다. 응답은 FastAPI 기본 모양 그대로다."""
    response = client.post("/execute-batch",
                           json={"batch_type": "tweet", "params": {"token": "sent-value-1"}, "extra": "sent-value-2"})

    message = _assert_rejected(response, fake_batches, caplog)
    assert message == ("[배치 요청 거부] type=extra_forbidden loc=('body', 'tweet', 'params', 'token'), "
                       "type=extra_forbidden loc=('body', 'tweet', 'extra')")
    assert "sent-value" not in caplog.text
    assert [set(e) for e in response.json()["detail"]] == [{"type", "loc", "msg", "input"}] * 2


def test_unknown_batch_type_value_is_not_logged(client, fake_batches, caplog):
    response = client.post("/execute-batch", json={"batch_type": "sent-value"})

    assert _assert_rejected(response, fake_batches, caplog) == "[배치 요청 거부] type=union_tag_invalid loc=('body',)"
    assert "sent-value" not in caplog.text


@pytest.mark.parametrize("key, logged", [
    ("a\nb", "[배치 요청 거부] type=extra_forbidden loc=('body', 'tweet', 'params', 'a\\nb')"),
    ("a\ud83d", "[배치 요청 거부] type=string_unicode loc=('body', 'tweet', 'params')"),
], ids=["newline", "lone_surrogate"])
def test_rejection_log_stays_on_one_line_for_unprintable_key(fake_batches, utf8_log, key, logged):
    """키 이름은 위치로 로그에 남으므로, 줄바꿈이나 UTF-8 로 쓸 수 없는 문자가 있어도 로그 한 줄로 남아야 한다."""
    client = TestClient(app_main.app, raise_server_exceptions=False)

    # client 의 json= 은 이 문자를 인코딩하지 못하므로, 이스케이프해서 적는 json.dumps 로 본문을 만든다
    body = json.dumps({"batch_type": "tweet", "params": {key: 1}})

    client.post("/execute-batch", content=body, headers={"Content-Type": "application/json"})

    assert not any(fake.called for fake in fake_batches.values())
    lines = utf8_log().splitlines()
    assert len(lines) == 1
    assert "[WARNING]" in lines[0] and lines[0].endswith(logged)


# ---------------------------------------------------------------------------
# 독립 검증 보강(단계 3): 실제로 들어오는 모양의 요청
# ---------------------------------------------------------------------------

JSON_HEADERS = {"Content-Type": "application/json"}


def _post_raw(client, content, headers=JSON_HEADERS):
    return client.post("/execute-batch", content=content, headers=headers)


def _assert_nothing_started(fake_batches, caplog):
    assert not any(fake.called for fake in fake_batches.values())
    assert not any("Worker received task" in r.getMessage() for r in caplog.records)


@pytest.mark.parametrize("content_type", ["application/json", "application/json; charset=utf-8"],
                         ids=["plain", "charset"])
@pytest.mark.parametrize("raw, batch_name, expected_call", [
    # 2026-12-24 에 켜져 있는 3개: 지금 본문은 거절된다
    (b'{"batch_type": "tweet", "params": {"key": "value"}}', None, None),
    (b'{"batch_type": "tweet_2nd", "params": {"key": "value"}}', None, None),
    (b'{"batch_type": "news", "params": {"key": "value"}}', None, None),
    # 배포 뒤 고칠 본문
    (b'{"batch_type": "tweet", "params": {}}', "run_tweet_batch", call()),
    (b'{"batch_type": "tweet_2nd", "params": {}}', "run_tweet_2nd_batch", call()),
    (b'{"batch_type": "news", "params": {}}', "run_news_batch", call()),
    # 일시 중지 3개: 그대로 통과한다
    (b'{"batch_type": "tweet_daily_dup", "params": {"base_ymd": "20261017", "mode": "mix"}}',
     "run_tweet_daily_dup_batch", call("20261017", "mix")),
    (b'{"batch_type": "tweet_rerun", "params": {"base_ymd": "20261129"}}',
     "run_tweet_rerun_batch", call("20261129")),
    (b'{"batch_type": "tweet_single_user", "params": {"base_ymd": "20261129", "tweet_username": "wallstengine"}}',
     "run_tweet_single_user_batch", call("20261129", "wallstengine")),
], ids=["tweet_old", "tweet_2nd_old", "news_old", "tweet_new", "tweet_2nd_new", "news_new",
        "daily_dup", "rerun", "single_user"])
def test_scheduler_bytes_and_content_type(client, fake_batches, caplog, raw, batch_name, expected_call, content_type):
    response = _post_raw(client, raw, {"Content-Type": content_type})

    if batch_name is None:
        _assert_rejected(response, fake_batches, caplog)
    else:
        assert response.status_code == 200
        _assert_only_called(fake_batches, batch_name, expected_call)


@pytest.mark.parametrize("headers", [{}, {"Content-Type": "text/plain"},
                                     {"Content-Type": "application/x-www-form-urlencoded"}],
                         ids=["no_content_type", "text_plain", "form"])
def test_body_without_json_content_type_returns_422(client, fake_batches, caplog, headers):
    response = _post_raw(client, b'{"batch_type": "tweet"}', headers)

    _assert_rejected(response, fake_batches, caplog)


@pytest.mark.parametrize("raw", [b"[]", b'[{"batch_type": "news"}]', b'"news"', b"null", b"1"],
                         ids=["empty_array", "array_of_request", "string", "null", "number"])
def test_body_that_is_not_an_object_returns_422(client, fake_batches, caplog, raw):
    _assert_rejected(_post_raw(client, raw), fake_batches, caplog)


@pytest.mark.parametrize("params", [None, [], [["base_ymd", "20261129"]]], ids=["null", "empty_array", "pairs"])
@pytest.mark.parametrize("batch_type", [t for t, _ in SYNC_TYPES + BACKGROUND_TYPES])
def test_params_null_or_array_returns_422(client, fake_batches, caplog, batch_type, params):
    response = client.post("/execute-batch", json={"batch_type": batch_type, "params": params})

    _assert_rejected(response, fake_batches, caplog)


@pytest.mark.parametrize("batch_type", ["TWEET", "Tweet_2nd", " tweet", "news ", "tweet_rerun\n"])
def test_batch_type_must_match_exactly(client, fake_batches, caplog, batch_type):
    response = client.post("/execute-batch", json={"batch_type": batch_type})

    _assert_rejected(response, fake_batches, caplog)


@pytest.mark.parametrize("batch_type, batch_name", SYNC_TYPES)
def test_top_level_argument_is_rejected_for_sync_types(client, fake_batches, caplog, batch_type, batch_name):
    response = client.post("/execute-batch", json={"batch_type": batch_type, "base_ymd": "20261129"})

    _assert_rejected(response, fake_batches, caplog)


@pytest.mark.parametrize("batch_type, batch_name, expected_call", [
    ("tweet_rerun", "run_tweet_rerun_batch", call(None)),
    ("tweet_single_user", "run_tweet_single_user_batch", call(None, None)),
    ("tweet_daily_dup", "run_tweet_daily_dup_batch", call(None, "default")),
])
def test_top_level_argument_is_ignored_for_background_types(client, fake_batches, batch_type, batch_name, expected_call):
    response = client.post("/execute-batch", json={"batch_type": batch_type, "base_ymd": "20261129"})

    assert response.status_code == 200
    _assert_only_called(fake_batches, batch_name, expected_call)


@pytest.mark.parametrize("params, batch_type, batch_name, expected_call", [
    ({"base_ymd": ""}, "tweet_rerun", "run_tweet_rerun_batch", call("")),
    ({"base_ymd": "", "tweet_username": ""}, "tweet_single_user", "run_tweet_single_user_batch", call("", "")),
    ({"base_ymd": 0, "mode": ""}, "tweet_daily_dup", "run_tweet_daily_dup_batch", call(0, "")),
], ids=["rerun", "single_user", "daily_dup"])
def test_background_batch_types_pass_empty_values_unchanged(client, fake_batches, params, batch_type, batch_name,
                                                            expected_call):
    """빈 값을 None 이나 기본값으로 바꾸지 않고 그대로 넘긴다. (바꾸는 것은 배치 함수의 몫)"""
    response = client.post("/execute-batch", json={"batch_type": batch_type, "params": params})

    assert response.status_code == 200
    _assert_only_called(fake_batches, batch_name, expected_call)


@pytest.mark.parametrize("method", ["GET", "PUT", "PATCH", "DELETE"])
def test_other_methods_do_not_run_batch(client, fake_batches, caplog, method):
    response = client.request(method, "/execute-batch", content=b'{"batch_type": "tweet"}', headers=JSON_HEADERS)

    assert response.status_code == 405
    _assert_nothing_started(fake_batches, caplog)


def test_large_rejected_value_is_not_copied_to_log(client, fake_batches, caplog):
    body = json.dumps({"batch_type": "tweet", "params": {"key": "v" * 5_000_000}}).encode()

    message = _assert_rejected(_post_raw(client, body), fake_batches, caplog)

    assert message == "[배치 요청 거부] type=extra_forbidden loc=('body', 'tweet', 'params', 'key')"
    assert len(caplog.text) < 2000


def test_many_undefined_keys_are_rejected_in_one_warning(client, fake_batches, caplog):
    body = json.dumps({"batch_type": "news", "params": {f"k{i}": 1 for i in range(1000)}}).encode()

    response = _post_raw(client, body)

    message = _assert_rejected(response, fake_batches, caplog)
    assert len(response.json()["detail"]) == 1000
    assert message.count("type=extra_forbidden") == 1000


def test_large_background_body_is_accepted(client, fake_batches):
    body = json.dumps({"batch_type": "tweet_rerun",
                       "params": {"base_ymd": "20261129", "pad": "v" * 1_000_000}}).encode()

    response = _post_raw(client, body)

    assert response.status_code == 200
    _assert_only_called(fake_batches, "run_tweet_rerun_batch", call("20261129"))


@pytest.mark.parametrize("content, headers", [
    (b'{"batch_type": "tweet", "params": {"key": "sent-value"}', JSON_HEADERS),       # 닫는 괄호가 없는 JSON
    (b'{"batch_type": "sent-value"}', {"Content-Type": "application/octet-stream"}),
    (b'["sent-value"]', JSON_HEADERS),
], ids=["broken_json", "non_json_content_type", "array"])
def test_rejection_log_has_no_body_of_unreadable_request(client, fake_batches, caplog, content, headers):
    _assert_rejected(_post_raw(client, content, headers), fake_batches, caplog)

    assert "sent-value" not in caplog.text


def test_rejection_log_has_no_header_or_query_value(client, fake_batches, caplog):
    """Cloud Scheduler 는 Authorization 헤더에 ID 토큰을 싣는다. 헤더와 쿼리 값은 로그에 남지 않아야 한다."""
    response = client.post("/execute-batch?token=sent-query", json={"batch_type": "nws"},
                           headers={"Authorization": "Bearer sent-token", "X-Note": "sent-header"})

    _assert_rejected(response, fake_batches, caplog)
    assert "sent-" not in caplog.text


@pytest.mark.parametrize("content", [
    b'{"batch_type": "tweet", "params": {"key": "a\\ud83d"}}',    # 짝 없는 서로게이트 값
    b'{"batch_type": "\\ud83d"}',
    b'{"batch_type": "tweet", "params": {"key": NaN}}',
    b'{"batch_type": "news", "params": {"key": 1e999}}',          # 올바른 JSON 이지만 무한대로 읽힌다
], ids=["surrogate_value", "surrogate_batch_type", "nan", "huge_float"])
def test_rejected_value_that_cannot_be_echoed_never_runs_batch(fake_batches, caplog, content):
    """
    FastAPI 기본 422 응답은 거절한 값을 되돌려 적는데, 이 값들은 JSON 으로 다시 쓸 수 없어 지금은 500 이 된다.
    어느 코드든 성공(2xx)으로 알리지 않고, 배치를 돌리지 않으며, 거절 WARNING 은 남아야 한다.
    """
    client = TestClient(app_main.app, raise_server_exceptions=False)

    response = _post_raw(client, content)

    assert response.status_code >= 400
    _assert_nothing_started(fake_batches, caplog)
    assert len([m for m in _messages(caplog, logging.WARNING) if m.startswith("[배치 요청 거부]")]) == 1


@pytest.mark.parametrize("content", [
    b'{"batch_type": "tweet", "x": "\xff"}',                      # UTF-8 이 아닌 바이트
    b'{"batch_type": "tweet", "x": ' + b"9" * 10_000 + b"}",      # 파이썬이 읽지 않는 긴 정수
    b"[" * 100_000 + b"]" * 100_000,                              # 너무 깊은 중첩
], ids=["invalid_utf8", "huge_int", "too_deep"])
def test_unparsable_body_is_client_error_and_runs_nothing(client, fake_batches, caplog, content):
    """
    JSON 문법 오류가 아닌 파싱 실패는 FastAPI 가 검증 전에 400 으로 끝낸다. (422 도 [배치 요청 거부] 로그도 아니다)
    """
    response = _post_raw(client, content)

    assert 400 <= response.status_code < 500
    _assert_nothing_started(fake_batches, caplog)


def test_every_batch_type_of_the_schema_is_dispatched(client, fake_batches):
    """
    요청 모델에 종류를 더하고 execute_batch 의 분기를 빠뜨리면 실패한다.
    (백그라운드 종류는 분기가 없어도 200 이 나가므로 응답 코드만으로는 드러나지 않는다)
    """
    batch_types = sorted(batch_request_adapter.json_schema()["discriminator"]["mapping"])
    assert batch_types

    for batch_type in batch_types:
        for fake in fake_batches.values():
            fake.reset_mock()

        response = client.post("/execute-batch", json={"batch_type": batch_type})

        assert response.status_code == 200, batch_type
        called = {name: fake.call_count for name, fake in fake_batches.items() if fake.called}
        assert called == {f"run_{batch_type}_batch": 1}, batch_type
