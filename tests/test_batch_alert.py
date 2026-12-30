"""
정기 트윗 배치의 Mattermost 알림(src/services/batch_alert.py) 테스트

실제 Mattermost·GCS 에는 닿지 않는다. 상태 파일은 메모리의 가짜 GCS 클라이언트, 전송은 가짜 전송 함수나 루프백(127.0.0.1)
임시 서버를 쓰고, 시간 한도는 가짜 시계로 확인한다.
"""
import os
import re
import json
import site
import socket
import inspect
import logging
import threading
import datetime as dt
import urllib.error
import urllib.request
from types import SimpleNamespace
from unittest.mock import MagicMock
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from google.api_core.exceptions import Forbidden, NotFound, PreconditionFailed, ServiceUnavailable

src_path = os.path.dirname(__file__)
pjt_home_path = os.path.abspath(os.path.join(src_path, os.pardir))
site.addsitedir(pjt_home_path)

from src.services import batch_alert as ba
from src.services import tweet_collect_report as cr

UTC = dt.timezone.utc
START = dt.datetime(2026, 12, 29, 10, 40, 14, tzinfo=UTC)      # 2026-12-29 19:40 KST
NOW = dt.datetime(2026, 12, 29, 10, 47, 31, tzinfo=UTC)
TOKEN = "SECRET-TOKEN"
WEBHOOK = f"http://127.0.0.1:18065/hooks/{TOKEN}"
OTHER_RUN = {"started_at": "2026-12-28T00:00:00Z", "status": "ok", "signature": "ok", "failed_users": [],
             "user_streaks": {}, "streak": 0, "since": None}


# ------------------------------------------------------------------ 도우미

class FakeGcs:
    """상태 파일 하나를 메모리에 두는 가짜 GCS 클라이언트 (generation 조건을 실제처럼 확인한다)"""

    def __init__(self, state=None, raw=None):
        self.content = raw if raw is not None else None if state is None else json.dumps(state).encode("utf-8")
        self.generation = 0 if self.content is None else 7
        self.calls = []              # (동작, 버킷, 경로, 인자)
        self.download_errors = []    # 읽을 때마다 앞에서 하나씩 꺼내 올린다 (None 이면 정상)
        self.upload_errors = []
        self.before_upload = []      # 쓰기 직전에 하나씩 꺼내 부른다 (그 사이 다른 실행이 끼어든 상황)

    def bucket(self, bucket_name):
        return SimpleNamespace(blob=lambda path: FakeBlob(self, bucket_name, path))

    def put(self, state):
        self.content = json.dumps(state).encode("utf-8")
        self.generation += 1

    def count(self, action):
        return sum(1 for call in self.calls if call[0] == action)

    @property
    def state(self):
        return json.loads(self.content)


class FakeBlob:
    def __init__(self, gcs, bucket_name, path):
        self._gcs, self._bucket_name, self._path = gcs, bucket_name, path
        self.generation = None

    def download_as_bytes(self, **kwargs):
        self._gcs.calls.append(("read", self._bucket_name, self._path, kwargs))
        error = self._gcs.download_errors.pop(0) if self._gcs.download_errors else None
        if error is not None:
            raise error
        if self._gcs.content is None:
            raise NotFound("no such object")
        self.generation = self._gcs.generation
        return self._gcs.content

    def upload_from_string(self, data, content_type="text/plain", if_generation_match=None, **kwargs):
        self._gcs.calls.append(("write", self._bucket_name, self._path,
                                {"content_type": content_type, "if_generation_match": if_generation_match, **kwargs}))
        if self._gcs.before_upload:
            self._gcs.before_upload.pop(0)()
        error = self._gcs.upload_errors.pop(0) if self._gcs.upload_errors else None
        if error is not None:
            raise error
        if if_generation_match != self._gcs.generation:
            raise PreconditionFailed("conditionNotMet")
        self._gcs.content = data if isinstance(data, bytes) else data.encode("utf-8")
        self._gcs.generation += 1


class FakeClock:
    """time.monotonic 대신 쓰는 시계. advance 로만 간다"""

    def __init__(self):
        self.value = 1000.0

    def __call__(self):
        return self.value

    def advance(self, seconds):
        self.value += seconds


class FakeSender:
    """받은 글을 모으는 전송 함수. fail_at 번째(1부터) 호출부터 error 를 올린다"""

    def __init__(self, fail_at=None, error=None, clock=None, seconds=0):
        self.texts, self.calls = [], 0
        self.fail_at, self.error = fail_at, error or ba.NotifyError("URLError")
        self.clock, self.seconds = clock, seconds

    def __call__(self, text):
        self.calls += 1
        if self.clock:
            self.clock.advance(self.seconds)
        if self.fail_at is not None and self.calls >= self.fail_at:
            raise self.error
        self.texts.append(text)


def report(failed=(), targets=None, total_posts=18, **kwargs):
    """계정 16명(또는 targets) 중 failed 가 실패한 수집 보고. failed 는 이름이나 (이름, 사유) 의 목록"""
    failures = [cr.AccountFailure(*item) if isinstance(item, tuple) else cr.AccountFailure(item, "TimeoutException")
                for item in failed]
    names = [failure.user for failure in failures]
    if targets is None:
        targets = names + [f"user{n}" for n in range(1, 17 - len(names))]
    kwargs.setdefault("collector", "cookie")
    kwargs.setdefault("succeeded", [user for user in targets if user not in names])
    return cr.CollectReport(targets=list(targets), failed=failures, total_posts=total_posts, **kwargs)


def ok_run(batch_type="tweet", started_at=START):
    return ba.describe_run(batch_type, started_at, report=report())


def partial_run(*users, batch_type="tweet", started_at=START):
    return ba.describe_run(batch_type, started_at, report=report(users or ["wallstengine"]))


def failed_run(kind=cr.ABORT_LOGIN, batch_type="tweet", started_at=START, collect_report=None):
    return ba.describe_run(batch_type, started_at, report=collect_report, exc=SystemExit(1),
                           aborted=(kind, "쿠키 로그인에 실패했습니다"))


def last_run(status, signature, streak=1, since="2026-12-28T00:00:00Z", failed_users=(), user_streaks=None):
    return {"started_at": "2026-12-29T05:00:00Z", "status": status, "signature": signature,
            "failed_users": list(failed_users), "user_streaks": user_streaks or {},
            "streak": streak if status != "ok" else 0, "since": since if status != "ok" else None}


def state_with(entry=None, pending=(), batch_type="tweet"):
    return {"version": 1, "last_run": {batch_type: entry} if entry else {}, "pending": list(pending)}


def notice(name, created_at="2026-12-29T00:00:00Z"):
    return {"id": name, "kind": "partial", "batch_type": "tweet", "text": f"글 {name}", "created_at": created_at}


def kinds(notices):
    return [item["kind"] for item in notices]


def finish(gcs, run, send, clock=None, now=NOW):
    return ba.finish_batch_run(ba.AlertStateStore(gcs), run, send=send, now=now, clock=clock or FakeClock())


def warnings_of(caplog):
    return [record.getMessage() for record in caplog.records if record.levelno >= logging.WARNING]


def alert_lines(caplog):
    return [record.getMessage() for record in caplog.records if record.getMessage().startswith("[수집 알림]")]


# ------------------------------------------------------------------ 상수와 모듈

def test_constants():
    assert ba.WEBHOOK_ENV == "MATTERMOST_WEBHOOK_URL"
    assert ba.STATE_BUCKET == "gcs-private-pjt-data"
    assert ba.STATE_BLOB == "batch_state/tech_news_summary_mcp.json"
    assert ba.STATE_VERSION == 1
    assert ba.SEND_TIMEOUT_SECONDS == 10
    assert ba.DELIVER_BUDGET_SECONDS == 20
    assert ba.TOTAL_BUDGET_SECONDS == 60
    assert ba.STATE_REQUEST_TIMEOUT == (5, 10)
    assert ba.STATE_RETRY_DEADLINE_SECONDS == 10
    assert ba.PENDING_MAX_COUNT == 50
    assert ba.PENDING_MAX_AGE_DAYS == 7
    assert ba.MAX_LISTED_USERS == 10


def test_default_store_does_not_create_a_client_until_it_is_used():
    # conftest 는 storage.Client 생성을 막는다. 만들기만 해서는 아무 일도 없어야 한다
    assert isinstance(ba.default_store(), ba.AlertStateStore)


def test_module_keeps_no_state_between_runs():
    mutable = {name for name, value in vars(ba).items()
               if not name.startswith("__") and isinstance(value, (dict, list, set)) and name != "ABORT_LABELS"}
    assert mutable == set()


# ------------------------------------------------------------------ 결과 판정 (describe_run)

@pytest.mark.parametrize("exc, outcome", [
    (None, "ok"),
    (SystemExit(0), "ok"),
    (SystemExit(None), "ok"),
    (SystemExit(1), "failed"),
    (SystemExit("문구"), "failed"),
    (SystemExit(""), "failed"),
    (RuntimeError("x"), "failed"),
    (cr.CollectAborted(report(abort=cr.CollectAbort(cr.ABORT_LOGIN, "사유"))), "failed"),
])
def test_outcome_follows_the_rule_of_run_batch_and_respond(exc, outcome):
    assert ba.describe_run("tweet", START, exc=exc).outcome == outcome


@pytest.mark.parametrize("exc", [None, SystemExit(0), SystemExit(None)])
def test_finished_run_with_a_failed_account_is_partial(exc):
    assert ba.describe_run("tweet", START, exc=exc, report=report(["a"])).outcome == "partial"
    assert ba.describe_run("tweet", START, exc=exc, report=report()).outcome == "ok"


@pytest.mark.parametrize("value", [None, MagicMock(), {"failed": ["a"]}, 3])
def test_anything_but_a_collect_report_is_no_report(value):
    run = ba.describe_run("tweet", START, report=value)
    assert (run.outcome, run.report) == ("ok", None)


def test_failed_run_prefers_the_report_of_the_exception():
    aborted = report(["x"], abort=cr.CollectAbort(cr.ABORT_LOGGED_OUT, "로그인이 풀렸습니다"))
    run = ba.describe_run("tweet", START, report=report(["y"]), exc=cr.CollectAborted(aborted))
    assert run.report.failed_users == ["x"]
    assert (run.abort_kind, run.reason) == (cr.ABORT_LOGGED_OUT, "로그인이 풀렸습니다")


def test_reason_order_is_watch_then_report_then_exception():
    exc = cr.CollectAborted(report(abort=cr.CollectAbort(cr.ABORT_ZERO_POSTS, "게시글 0건")))
    first = ba.describe_run("tweet", START, exc=exc, aborted=(cr.ABORT_COOKIE_DOWNLOAD, "쿠키 파일 없음"))
    assert (first.abort_kind, first.reason) == (cr.ABORT_COOKIE_DOWNLOAD, "쿠키 파일 없음")
    second = ba.describe_run("tweet", START, exc=exc)
    assert (second.abort_kind, second.reason) == (cr.ABORT_ZERO_POSTS, "게시글 0건")
    third = ba.describe_run("tweet", START, exc=ValueError("요약\n실패"), report=report())
    assert (third.abort_kind, third.error_name, third.reason) == (None, "ValueError", "ValueError: 요약 실패")


def test_exception_without_a_message_is_described_by_its_class_name():
    assert ba.describe_run("tweet", START, exc=RuntimeError()).reason == "RuntimeError"


def test_describe_run_does_not_change_the_report():
    original = report([("a`b", "사유 https://x.com/a?token=1")])
    ba.describe_run("tweet", START, report=original)
    assert original.failed == [cr.AccountFailure("a`b", "사유 https://x.com/a?token=1")]


# ------------------------------------------------------------------ 판단 (record_run)

LAST_RUNS = {
    "없음": None,
    "정상": last_run("ok", "ok"),
    "일부 실패": last_run("partial", "partial|other", streak=2, failed_users=["other"], user_streaks={"other": 2}),
    "같은 실패": last_run("failed", "failed|login", streak=2),
    "다른 실패": last_run("failed", "failed|config", streak=2),
}


@pytest.mark.parametrize("current, last, expected_kinds, streak, since", [
    # 이번 실패(500)
    ("failed", "없음", ["failed"], 1, "2026-12-29T10:40:14Z"),
    ("failed", "정상", ["failed"], 1, "2026-12-29T10:40:14Z"),
    ("failed", "일부 실패", ["failed"], 1, "2026-12-29T10:40:14Z"),
    ("failed", "다른 실패", ["failed"], 3, "2026-12-28T00:00:00Z"),
    ("failed", "같은 실패", [], 3, "2026-12-28T00:00:00Z"),
    # 이번 일부 실패
    ("partial", "없음", ["partial"], 1, "2026-12-29T10:40:14Z"),
    ("partial", "정상", ["partial"], 1, "2026-12-29T10:40:14Z"),
    ("partial", "일부 실패", ["partial"], 3, "2026-12-28T00:00:00Z"),
    ("partial", "같은 실패", ["recovered", "partial"], 1, "2026-12-29T10:40:14Z"),
    # 이번 정상
    ("ok", "없음", [], 0, None),
    ("ok", "정상", [], 0, None),
    ("ok", "일부 실패", [], 0, None),
    ("ok", "같은 실패", ["recovered"], 0, None),
])
def test_record_run_table(current, last, expected_kinds, streak, since):
    run = {"failed": failed_run, "partial": partial_run, "ok": ok_run}[current]()
    entry, notices = ba.record_run(state_with(LAST_RUNS[last]), run, now=NOW)

    assert kinds(notices) == expected_kinds
    users = ["wallstengine"] if current == "partial" else []
    assert entry == {
        "started_at": "2026-12-29T10:40:14Z",
        "status": current,
        "signature": {"failed": "failed|login", "partial": "partial|wallstengine", "ok": "ok"}[current],
        "failed_users": users,
        "user_streaks": {user: 1 for user in users},
        "streak": streak,
        "since": since,
    }


def test_notice_item_shape():
    _, [recovered, partial] = ba.record_run(state_with(LAST_RUNS["같은 실패"]), partial_run(), now=NOW)
    assert set(partial) == {"id", "kind", "batch_type", "text", "created_at"}
    assert partial["id"] == "20261229T104014Z-tweet-partial"
    assert recovered["id"] == "20261229T104014Z-tweet-recovered"
    assert (partial["kind"], partial["batch_type"], partial["created_at"]) == ("partial", "tweet", "2026-12-29T10:47:31Z")


def test_signature_sorts_failed_accounts_and_uses_the_exception_class():
    entry, _ = ba.record_run(state_with(), partial_run("semi_journal_jp", "DrNHJ"), now=NOW)
    assert entry["signature"] == "partial|DrNHJ,semi_journal_jp"
    assert entry["failed_users"] == ["semi_journal_jp", "DrNHJ"]
    entry, _ = ba.record_run(state_with(), ba.describe_run("tweet", START, exc=KeyError("x")), now=NOW)
    assert entry["signature"] == "failed|KeyError"


def test_record_run_is_pure():
    state = state_with(LAST_RUNS["일부 실패"], [notice("n1")])
    before = json.dumps(state, sort_keys=True)
    ba.record_run(state, partial_run("other"), now=NOW)
    assert json.dumps(state, sort_keys=True) == before


def replay(*runs, state=None):
    """실행을 차례로 record_run 에 넣어 만든 알림을 모두 돌려준다"""
    state = state or state_with()
    made = []
    for run in runs:
        entry, notices = ba.record_run(state, run, now=NOW)
        state["last_run"][run.batch_type] = entry
        made += notices
    return made, state


def test_same_failure_three_times_then_ok_makes_one_failure_and_one_recovery():
    later = [START + dt.timedelta(hours=5 * n) for n in range(4)]
    made, state = replay(*[failed_run(started_at=moment) for moment in later[:3]], ok_run(started_at=later[3]))
    assert kinds(made) == ["failed", "recovered"]
    assert made[1]["text"].endswith("- 실패가 3회 이어졌습니다 (처음 2026-12-29 19:40 KST, 사유 `쿠키 로그인 실패`).")
    assert state["last_run"]["tweet"]["streak"] == 0


def test_streak_goes_on_when_the_signature_changes():
    made, state = replay(failed_run(cr.ABORT_LOGIN), failed_run(cr.ABORT_CONFIG), failed_run(cr.ABORT_CONFIG), ok_run())
    assert kinds(made) == ["failed", "failed", "recovered"]
    assert "실패가 3회 이어졌습니다" in made[2]["text"] and "사유 `설정 파일 오류`" in made[2]["text"]


def test_recovery_from_an_exception_shows_its_class_name():
    made, _ = replay(ba.describe_run("tweet", START, exc=RuntimeError("x")), ok_run())
    assert "사유 `RuntimeError`" in made[1]["text"]


def test_account_failing_again_is_marked_with_its_own_streak():
    made, state = replay(partial_run("a"), partial_run("a", "b"), partial_run("b", "c"))
    assert "`a`: `TimeoutException`\n" in made[0]["text"]
    assert "  - `a`: `TimeoutException` (2회 연속)\n  - `b`: `TimeoutException`\n" in made[1]["text"]
    assert "  - `b`: `TimeoutException` (2회 연속)\n  - `c`: `TimeoutException`\n" in made[2]["text"]
    assert state["last_run"]["tweet"]["user_streaks"] == {"b": 2, "c": 1}
    assert state["last_run"]["tweet"]["streak"] == 3


def test_account_streak_continues_through_a_failed_run_with_a_report():
    made, _ = replay(failed_run(collect_report=report(["a"])), partial_run("a"))
    assert "`a`: `TimeoutException` (2회 연속)" in made[-1]["text"]


def test_failed_run_without_a_report_clears_the_account_streaks():
    _, state = replay(partial_run("a"), failed_run())
    assert state["last_run"]["tweet"]["failed_users"] == []
    assert state["last_run"]["tweet"]["user_streaks"] == {}


def test_batch_types_do_not_touch_each_other():
    made, state = replay(partial_run("a"), partial_run("a", batch_type="tweet_2nd"), ok_run(),
                         partial_run("a", batch_type="tweet_2nd"))
    assert [item["batch_type"] for item in made] == ["tweet", "tweet_2nd", "tweet_2nd"]
    assert "(2회 연속)" not in made[1]["text"] and "(2회 연속)" in made[2]["text"]
    assert state["last_run"]["tweet"]["status"] == "ok"
    assert state["last_run"]["tweet_2nd"]["streak"] == 2


def test_first_run_puts_the_enabled_notice_first():
    _, notices = ba.record_run(state_with(), partial_run(), now=NOW, first_run=True)
    assert kinds(notices) == ["enabled", "partial"]
    _, notices = ba.record_run(state_with(), ok_run(), now=NOW, first_run=True)
    assert kinds(notices) == ["enabled"]


@pytest.mark.parametrize("broken", [
    "문자열", [], {}, {"status": "failed"}, {"status": "이상함", "signature": "x"},
    {"status": "failed", "signature": 3, "streak": 1, "since": "2026-12-28T00:00:00Z"},
    {"status": "failed", "signature": "failed|login", "streak": "셋", "since": "2026-12-28T00:00:00Z"},
    {"status": "failed", "signature": "failed|login", "streak": 2, "since": "어제"},
    {"status": "failed", "signature": "failed|login", "streak": 2, "since": "2026-12-28T00:00:00"},
])
def test_broken_last_run_entry_is_treated_as_no_last_run(broken):
    state = state_with()
    state["last_run"]["tweet"] = broken
    entry, notices = ba.record_run(state, failed_run(), now=NOW)
    assert kinds(notices) == ["failed"]
    assert entry["streak"] == 1


@pytest.mark.parametrize("streaks", [None, [], "a", {"a": "둘"}, {"a": None}])
def test_missing_or_broken_user_streaks_start_over(streaks):
    entry = {**last_run("partial", "partial|a"), "user_streaks": streaks}
    entry, notices = ba.record_run(state_with(entry), partial_run("a"), now=NOW)
    assert kinds(notices) == ["partial"]
    assert entry["user_streaks"] == {"a": 1}


# ------------------------------------------------------------------ 문구

def text_of(run, state=None):
    return ba.record_run(state or state_with(), run, now=NOW)[1][-1]["text"]


def test_partial_text_matches_the_plan():
    assert text_of(partial_run("wallstengine")) == (
        "#### ⚠️ 트윗 수집 일부 실패: tweet (2026-12-29 19:40 KST)\n"
        "- 대상 16명 중 실패 1명 (성공 15명, 게시글 18건)\n"
        "  - `wallstengine`: `TimeoutException`\n"
        "- 다음 배치가 최근 18시간을 다시 수집합니다.\n"
        "- 실행: `tweet` · 수집기 `cookie` · 로그 검색어 `수집 결과:`")


def test_failed_text_matches_the_plan():
    failed = ["DrNHJ", "SawyerMerritt", "kakashiii111"]
    reason = "연속 3명의 게시글 수집이 실패했습니다. 로그인 상태는 정상이지만 수집을 중단합니다."
    aborted = report(failed, targets=failed + [f"u{n}" for n in range(11)], succeeded=[f"u{n}" for n in range(5)],
                     abort=cr.CollectAbort(cr.ABORT_CONSECUTIVE, reason))
    run = ba.describe_run("tweet_2nd", dt.datetime(2026, 12, 30, 2, 40, 5, tzinfo=UTC), exc=cr.CollectAborted(aborted))
    assert text_of(run) == (
        "#### ❌ 트윗 배치 실패: tweet_2nd (2026-12-30 11:40 KST)\n"
        "- 사유: `수집 연속 실패` — `연속 3명의 게시글 수집이 실패했습니다. 로그인 상태는 정상이지만 수집을 중단합니다.`\n"
        "- 수집: 대상 14명 중 성공 5명, 실패 3명(`DrNHJ`, `SawyerMerritt`, `kakashiii111`), 중단으로 미수집 6명\n"
        "- 응답 500. 이 배치의 요약은 저장되지 않았습니다.\n"
        "- 실행: `tweet_2nd` · 수집기 `cookie` · 로그 검색어 `[배치 실패]`")


def test_recovered_text_matches_the_plan():
    state = state_with(last_run("failed", "failed|login", streak=3, since="2026-12-29T10:40:14Z"))
    assert text_of(ok_run(started_at=dt.datetime(2026, 12, 30, 4, 40, 9, tzinfo=UTC)), state) == (
        "#### ✅ 트윗 배치 복구: tweet (2026-12-30 13:40 KST)\n"
        "- 실패가 3회 이어졌습니다 (처음 2026-12-29 19:40 KST, 사유 `쿠키 로그인 실패`).")


def test_enabled_text():
    _, [enabled] = ba.record_run(state_with(), ok_run(), now=NOW, first_run=True)
    assert enabled["text"] == (
        "#### 🔔 트윗 수집 실패 알림이 켜졌습니다 (2026-12-29 19:40 KST)\n"
        "- 정기 배치 `tweet` · `tweet_2nd` 에서 계정이 빠지거나 배치가 실패하면 이 채널로 알립니다.\n"
        "- 서버가 꺼진 시간의 알림은 보관했다가 다음 배치에서 보냅니다.")


def test_partial_text_of_the_second_list_warns_about_missing_posts():
    text = text_of(partial_run("SawyerMerritt", batch_type="tweet_2nd"))
    assert "- 하루 두 번 도는 목록이라 약 6시간 구간의 글이 빠질 수 있습니다.\n" in text
    assert "18시간" not in text


def test_partial_text_adds_accounts_with_only_part_of_the_period():
    run = ba.describe_run("tweet", START, report=report(["a"], collector="fxtwitter", partial=["b_1", "c"]))
    assert ("- 다음 배치가 최근 18시간을 다시 수집합니다.\n"
            "- 구간 일부만 받은 계정 2명: `b_1`, `c`\n"
            "- 실행: `tweet` · 수집기 `fxtwitter` · ") in text_of(run)
    many = ba.describe_run("tweet", START, report=report(["a"], partial=[f"p{n}" for n in range(12)]))
    assert "구간 일부만 받은 계정 12명: `p0`, " in text_of(many)
    assert "`p9`, 그 밖 2명\n" in text_of(many) and "`p10`" not in text_of(many)


def test_partial_text_lists_ten_accounts_and_counts_the_rest():
    ten = text_of(partial_run(*[f"f{n}" for n in range(10)]))
    assert ten.count("`TimeoutException`") == 10 and "그 밖" not in ten
    eleven = text_of(partial_run(*[f"f{n}" for n in range(11)]))
    assert eleven.count("`TimeoutException`") == 10
    assert "  - `f9`: `TimeoutException`\n  - 그 밖 1명\n- 다음 배치가" in eleven


def test_failed_text_without_a_report():
    assert text_of(ba.describe_run("tweet", START, exc=RuntimeError("요약 실패"))) == (
        "#### ❌ 트윗 배치 실패: tweet (2026-12-29 19:40 KST)\n"
        "- 사유: `RuntimeError: 요약 실패`\n"
        "- 응답 500.\n"
        "- 실행: `tweet` · 로그 검색어 `[배치 실패]`")


def test_failed_text_after_a_finished_collection_leaves_out_empty_parts():
    text = text_of(ba.describe_run("tweet", START, exc=RuntimeError("요약 실패"), report=report()))
    assert "- 수집: 대상 16명 중 성공 16명, 실패 0명\n" in text
    assert "- 실행: `tweet` · 수집기 `cookie` · 로그 검색어 `[배치 실패]`" in text


def test_failed_text_leaves_out_the_collect_line_when_no_target_was_decided():
    # 비로그인 수집기가 대상 계정을 정하기 전에 중단한 경우 (기준 일자·구간 오류)
    empty = cr.CollectReport(collector="fxtwitter", targets=[], abort=cr.CollectAbort(cr.ABORT_UNEXPECTED, "기준 일자 오류"))
    assert text_of(ba.describe_run("tweet", START, exc=cr.CollectAborted(empty))) == (
        "#### ❌ 트윗 배치 실패: tweet (2026-12-29 19:40 KST)\n"
        "- 사유: `수집 중 예기치 못한 오류` — `기준 일자 오류`\n"
        "- 응답 500. 이 배치의 요약은 저장되지 않았습니다.\n"
        "- 실행: `tweet` · 수집기 `fxtwitter` · 로그 검색어 `[배치 실패]`")


def test_failed_text_keeps_the_collect_line_when_no_target_was_started():
    waiting = report(succeeded=[], total_posts=0, abort=cr.CollectAbort(cr.ABORT_CONFIG, "config.json 없음"))
    text = text_of(ba.describe_run("tweet", START, exc=cr.CollectAborted(waiting)))
    assert "- 수집: 대상 16명 중 성공 0명, 실패 0명, 중단으로 미수집 16명\n" in text


def test_failed_text_adds_accounts_with_only_part_of_the_period():
    collected = report(["a"], collector="fxtwitter", partial=["b_1", "c"])
    assert ("- 수집: 대상 16명 중 성공 15명, 실패 1명(`a`)\n"
            "- 구간 일부만 받은 계정 2명: `b_1`, `c`\n"
            "- 응답 500. ") in text_of(failed_run(collect_report=collected))
    many = text_of(failed_run(collect_report=report(["a"], partial=[f"p{n}" for n in range(12)])))
    assert "- 구간 일부만 받은 계정 12명: `p0`, " in many and "`p9`, 그 밖 2명\n" in many and "`p10`" not in many
    assert "구간 일부만" not in text_of(failed_run(collect_report=report(["a"])))


def test_failed_text_after_a_finished_collection_matches_the_plan():
    # 요약기는 어떤 오류든 sys.exit(1) 로 끝낸다
    assert text_of(ba.describe_run("tweet", START, exc=SystemExit(1), report=report(["a"]))) == (
        "#### ❌ 트윗 배치 실패: tweet (2026-12-29 19:40 KST)\n"
        "- 사유: `SystemExit: 1`\n"
        "- 수집: 대상 16명 중 성공 15명, 실패 1명(`a`)\n"
        "- 응답 500. 수집 뒤 단계(번역/요약 등)에서 실패했습니다. 앞서 처리한 계정의 요약은 저장됐을 수 있습니다.\n"
        "- 실행: `tweet` · 수집기 `cookie` · 로그 검색어 `[배치 실패]`")


NOT_SAVED = "- 응답 500. 이 배치의 요약은 저장되지 않았습니다."
MAYBE_SAVED = "- 응답 500. 수집 뒤 단계(번역/요약 등)에서 실패했습니다. 앞서 처리한 계정의 요약은 저장됐을 수 있습니다."


@pytest.mark.parametrize("exc, collected, aborted, expected", [
    # 수집 단계에서 끝남: 중단 종류가 있거나, 보고에 abort 가 없어도 CollectAborted 다
    (cr.CollectAborted(report(["a"], abort=cr.CollectAbort(cr.ABORT_LOGGED_OUT, "사유"))), None, None, NOT_SAVED),
    (RuntimeError("쿠키 파일 없음"), None, (cr.ABORT_COOKIE_DOWNLOAD, "사유"), NOT_SAVED),
    (cr.CollectAborted(report(["a"])), None, None, NOT_SAVED),
    # 수집 보고를 받은 뒤에 실패
    (SystemExit(1), report(), None, MAYBE_SAVED),
    (SystemExit(1), report(["a"]), None, MAYBE_SAVED),
    (RuntimeError("요약 실패"), report(), None, MAYBE_SAVED),
    (SystemExit(1), report(["a"], targets=["a"]), None, MAYBE_SAVED),      # 성공한 계정이 없어도 수집은 끝났다
    # 어디까지 갔는지 모름
    (SystemExit(1), None, None, "- 응답 500."),
    (RuntimeError("x"), None, None, "- 응답 500."),
    (RuntimeError("x"), {"failed": ["a"]}, None, "- 응답 500."),
])
def test_failed_text_tells_whether_summaries_may_have_been_saved(exc, collected, aborted, expected):
    lines = text_of(ba.describe_run("tweet", START, exc=exc, report=collected, aborted=aborted)).splitlines()
    assert lines[-2] == expected and lines[-1].startswith("- 실행: ")
    assert sum("응답 500" in line for line in lines) == 1


def test_unknown_abort_kind_is_shown_as_it_is():
    run = ba.describe_run("tweet", START, exc=SystemExit(1), aborted=("new_kind", "사유 문장"))
    assert "- 사유: `new_kind` — `사유 문장`\n" in text_of(run)


@pytest.mark.parametrize("user", ["sean_________", "semi_journal_jp", "_under_"])
def test_account_names_with_underscores_stay_inside_code_spans(user):
    texts = [text_of(partial_run(user)),
             text_of(ba.describe_run("tweet", START, report=report(["x"], partial=[user]))),
             text_of(failed_run(collect_report=report([user])))]
    for text in texts:
        assert f"`{user}`" in text
        assert user not in re.sub(r"`[^`\n]*`", "", text)      # 백틱 밖에는 없다


def test_text_stays_short_when_every_account_fails():
    everyone = [(f"account_name_{n:02d}", "TimeoutException: " + "가" * 300) for n in range(16)]
    collected = report(everyone, total_posts=0, partial=[name for name, _ in everyone])
    for run in (ba.describe_run("tweet", START, report=collected),
                failed_run(cr.ABORT_ALL_FAILED, collect_report=collected)):
        text = text_of(run)
        assert "그 밖 6명" in text and "account_name_09" in text and "account_name_10" not in text
        assert len(text) < 2500


# ------------------------------------------------------------------ 사유 정리

def reason_span(run):
    """배치 실패 문구의 사유 줄에서 마지막 백틱 안의 글"""
    [line] = [line for line in text_of(run).splitlines() if line.startswith("- 사유:")]
    return re.findall(r"`([^`]*)`", line)[-1]


@pytest.mark.parametrize("message, expected", [
    ("첫 줄\n둘째 줄\t셋째\r\n", "첫 줄 둘째 줄 셋째"),
    ("값 `x` 가 없습니다", "값 'x' 가 없습니다"),
    (f"전송 {WEBHOOK} 실패", "전송 실패"),
    (f"전송 '{WEBHOOK}' 실패", "전송 '' 실패"),
    (f"전송 {WEBHOOK}?a=b 실패", "전송 실패"),
    ("GET https://api.x.com/v1/a?key=abc&t=1 실패", "GET https://api.x.com/v1/a 실패"),
    ("(url: HTTP://a.b/c?d=e)", "(url: HTTP://a.b/c"),
    ("짝 없는 \ud83d 문자", "짝 없는 \\ud83d 문자"),
])
def test_reason_is_cleaned(message, expected):
    for run in (ba.describe_run("tweet", START, exc=SystemExit(1), aborted=(cr.ABORT_UNEXPECTED, message), webhook_url=WEBHOOK),
                ba.describe_run("tweet", START, exc=SystemExit(1), webhook_url=WEBHOOK,
                                report=report(abort=cr.CollectAbort(cr.ABORT_UNEXPECTED, message)))):
        assert reason_span(run) == expected
    assert reason_span(ba.describe_run("tweet", START, exc=RuntimeError(message), webhook_url=WEBHOOK)) == f"RuntimeError: {expected}"
    text = text_of(ba.describe_run("tweet", START, report=report([("a", message)]), webhook_url=WEBHOOK))
    assert f"  - `a`: `{expected}`\n" in text


def test_reason_with_everything_stays_one_writable_line():
    message = "앞`부분`\n" + f"{WEBHOOK} https://x.com/a?secret=1 \udc80" + "가\ud800" * 200
    run = ba.describe_run("tweet", START, exc=RuntimeError(message), report=report([("a", message)]), webhook_url=WEBHOOK)
    reason = reason_span(run)
    assert len(reason) == 200 and reason.endswith("…")
    assert len(run.report.failed[0].reason) <= 120
    for value in (reason, run.report.failed[0].reason):
        assert not re.search(r"[\n`]", value) and TOKEN not in value and "secret=1" not in value
    entry, notices = ba.record_run(state_with(), run, now=NOW)
    json.dumps([entry, notices], ensure_ascii=False).encode("utf-8")


@pytest.mark.parametrize("cut", range(1, len(TOKEN)))
def test_webhook_url_cut_by_the_length_limit_is_removed_too(cut):
    # 수집 보고는 사유를 미리 120자·200자로 자르므로 주소의 앞부분만 남아 있을 수 있다
    visible = WEBHOOK[:len(WEBHOOK) - cut]
    padding = "가" * (cr.ACCOUNT_REASON_LIMIT - 1 - len(visible) - 1)
    failure = cr.AccountFailure("a", f"{padding} {WEBHOOK}{'나' * 50}")
    assert failure.reason.endswith(f"{visible}…")
    run = ba.describe_run("tweet", START, report=report([(failure.user, failure.reason)]), webhook_url=WEBHOOK)
    assert "SECRET" not in text_of(run) and "/hooks/" not in text_of(run)


def test_account_and_collector_names_are_cleaned():
    dirty = report([("a`b\ud800", "x")], partial=["c\nd"], collector="co`okie")
    text = text_of(ba.describe_run("tweet", START, report=dirty))
    assert "  - `a'b\\ud800`: `x`\n" in text
    assert "`c d`" in text and "수집기 `co'okie`" in text


def test_empty_reason_does_not_break_the_code_span():
    assert "  - `a`: `-`\n" in text_of(partial_run(("a", "")))


# ------------------------------------------------------------------ 버림·전달

def test_prune_drops_notices_older_than_seven_days():
    pending = [notice("old", "2026-12-22T10:47:30Z"), notice("edge", "2026-12-22T10:47:31Z"), notice("new")]
    assert [item["id"] for item in ba.prune(pending, NOW)] == ["edge", "new"]


def test_prune_drops_the_oldest_beyond_fifty():
    pending = [notice(f"n{n}") for n in range(53)]
    kept = ba.prune(pending, NOW)
    assert len(kept) == 50
    assert (kept[0]["id"], kept[-1]["id"]) == ("n3", "n52")
    assert len(pending) == 53


def test_deliver_sends_oldest_first_and_stops_at_the_first_failure(caplog):
    pending = [notice(name) for name in ("a", "b", "c")]
    send = FakeSender()
    assert ba.deliver(pending, send, clock=FakeClock()) == 3
    assert send.texts == ["글 a", "글 b", "글 c"]

    send = FakeSender(fail_at=2, error=ba.NotifyError("HTTP 403"))
    assert ba.deliver(pending, send, clock=FakeClock()) == 1
    assert send.calls == 2
    [warning] = warnings_of(caplog)
    assert "HTTP 403" in warning and "2건" in warning


def test_deliver_logs_only_the_class_name_of_other_exceptions(caplog):
    assert ba.deliver([notice("a")], FakeSender(fail_at=1, error=ValueError(WEBHOOK)), clock=FakeClock()) == 0
    assert "ValueError" in caplog.text
    assert TOKEN not in caplog.text


@pytest.mark.parametrize("seconds, sent", [(9.9, 3), (10, 2), (20, 1), (25, 1)])
def test_deliver_does_not_start_another_send_after_twenty_seconds(caplog, seconds, sent):
    clock = FakeClock()
    send = FakeSender(clock=clock, seconds=seconds)
    assert ba.deliver([notice(name) for name in ("a", "b", "c")], send, clock=clock) == sent
    assert len(send.texts) == sent
    assert len(warnings_of(caplog)) == (0 if sent == 3 else 1)


# ------------------------------------------------------------------ 전송 (루프백 서버)

@pytest.fixture
def mattermost(monkeypatch):
    """127.0.0.1 임시 수신 서버. server.code 로 답하고, 받은 요청을 server.requests 에 (메서드, 경로, 헤더, 본문) 으로 모은다"""
    monkeypatch.setenv("no_proxy", "127.0.0.1")
    release = threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def _answer(self):
            body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            server.requests.append((self.command, self.path, dict(self.headers), body))
            if server.hang:
                release.wait(5)      # 테스트가 끝나면 바로 풀린다
                return
            self.send_response(server.code)
            if 300 <= server.code < 400:
                self.send_header("Location", f"/moved/{TOKEN}")
            self.send_header("Content-Length", "0")
            self.end_headers()

        do_GET = do_POST = _answer

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    server.code, server.hang, server.requests = 200, False, []
    server.url = f"http://127.0.0.1:{server.server_port}/hooks/{TOKEN}"
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    thread.start()
    yield server
    release.set()
    server.shutdown()
    thread.join()
    server.server_close()


def send_error(url, **kwargs):
    with pytest.raises(ba.NotifyError) as caught:
        ba.send_to_mattermost(url, "글", **kwargs)
    error = caught.value
    # 원래 예외에는 주소가 있을 수 있으므로 어느 쪽으로도 이어져 있지 않아야 한다
    assert error.__cause__ is None and error.__context__ is None and error.__suppress_context__
    assert TOKEN not in repr(error) and "127.0.0.1" not in repr(error)
    return str(error)


@pytest.mark.parametrize("code", [200, 201, 204])
def test_send_posts_the_text_as_utf8_json(mattermost, code):
    mattermost.code = code
    text = "#### ⚠️ 한글\n- `a`"
    assert ba.send_to_mattermost(mattermost.url, text) is None
    [(method, path, headers, body)] = mattermost.requests
    assert (method, path) == ("POST", f"/hooks/{TOKEN}")
    assert headers["Content-Type"] == "application/json"
    assert json.loads(body) == {"text": text}
    assert "한글".encode("utf-8") in body


@pytest.mark.parametrize("code", [500, 404, 403, 301, 302, 303, 307, 308])
def test_send_fails_on_any_other_answer_without_following_redirects(mattermost, code):
    mattermost.code = code
    assert send_error(mattermost.url) == f"HTTP {code}"
    assert [request[:2] for request in mattermost.requests] == [("POST", f"/hooks/{TOKEN}")]


def test_send_to_a_closed_port():
    with socket.socket() as closed:
        closed.bind(("127.0.0.1", 0))
        port = closed.getsockname()[1]
    assert send_error(f"http://127.0.0.1:{port}/hooks/{TOKEN}") == "URLError"


def test_send_gives_up_on_a_server_that_does_not_answer(mattermost):
    mattermost.hang = True
    assert send_error(mattermost.url, timeout=0.3) == "TimeoutError"


@pytest.mark.parametrize("url", [f"{WEBHOOK}\nx", f"{WEBHOOK} x", f"127.0.0.1/hooks/{TOKEN}", f"http://127.0.0.1:포트/{TOKEN}"])
def test_send_hides_the_url_when_urllib_rejects_it(url):
    assert re.fullmatch(r"[A-Za-z]+", send_error(url))


def test_send_writes_unpaired_surrogates(mattermost):
    ba.send_to_mattermost(mattermost.url, "짝 없는 \ud800")
    assert json.loads(mattermost.requests[0][3]) == {"text": "짝 없는 \ud800"}


def test_send_uses_the_ten_second_limit_by_default(monkeypatch):
    seen = []

    def fake_open(self, request, data=None, timeout=None):
        seen.append(timeout)
        raise urllib.error.URLError(WEBHOOK)

    monkeypatch.setattr(urllib.request.OpenerDirector, "open", fake_open)
    assert send_error(WEBHOOK) == "URLError"
    with pytest.raises(ba.NotifyError):
        ba.make_sender(WEBHOOK)("글")
    assert seen == [10, 10]


def test_make_sender_hides_the_url(mattermost):
    send = ba.make_sender(mattermost.url)
    assert TOKEN not in repr(send)
    send("글")
    assert json.loads(mattermost.requests[0][3]) == {"text": "글"}


# ------------------------------------------------------------------ 저장소 (가짜 GCS 클라이언트)

def test_store_creates_one_client_when_it_is_first_used(monkeypatch):
    gcs, created = FakeGcs(state_with()), []
    monkeypatch.setattr("google.cloud.storage.Client", lambda: created.append(1) or gcs)
    store = ba.default_store()
    assert created == []
    state, generation = store.load()
    store.save(state, generation)
    assert created == [1]


def test_store_starts_empty_when_the_file_is_missing(caplog):
    assert ba.AlertStateStore(FakeGcs()).load() == ({"version": 1, "last_run": {}, "pending": []}, 0)
    assert warnings_of(caplog) == []


def test_store_returns_the_state_with_its_generation():
    gcs = FakeGcs(state_with(LAST_RUNS["정상"], [notice("a")]))
    assert ba.AlertStateStore(gcs).load() == (gcs.state, 7)


@pytest.mark.parametrize("raw", [b"", b"{", b"\xff\xfe", b"[]", b"null", b'"x"', b"{}",
                                 b'{"version": 2, "last_run": {}, "pending": []}',
                                 f'{{"version": "{WEBHOOK}"}}'.encode()])
def test_store_starts_over_with_a_warning_when_the_file_is_broken(caplog, raw):
    assert ba.AlertStateStore(FakeGcs(raw=raw)).load() == ({"version": 1, "last_run": {}, "pending": []}, 7)
    assert len(warnings_of(caplog)) == 1
    assert TOKEN not in caplog.text


def test_store_raises_other_read_errors():
    gcs = FakeGcs(state_with())
    gcs.download_errors = [Forbidden("denied")]
    with pytest.raises(Forbidden):
        ba.AlertStateStore(gcs).load()


def test_store_treats_a_missing_generation_as_a_read_error():
    # generation 없이 쓰면 조건 없는 덮어쓰기가 되므로 읽지 못한 것으로 본다
    gcs = FakeGcs(state_with())
    gcs.generation = None
    with pytest.raises(TypeError):
        ba.AlertStateStore(gcs).load()


def test_store_saves_with_the_generation_condition():
    gcs = FakeGcs(state_with())
    store = ba.AlertStateStore(gcs)
    new_state = state_with(LAST_RUNS["일부 실패"], [notice("한글 \ud800")])
    store.save(new_state, 7)
    assert gcs.state == new_state
    assert "한글".encode("utf-8") in gcs.content
    [(action, bucket_name, path, kwargs)] = gcs.calls
    assert (action, bucket_name, path) == ("write", "gcs-private-pjt-data", "batch_state/tech_news_summary_mcp.json")
    assert (kwargs["if_generation_match"], kwargs["content_type"]) == (7, "application/json")


def test_store_raises_a_conflict_when_the_condition_fails():
    gcs = FakeGcs(state_with())
    store = ba.AlertStateStore(gcs)
    with pytest.raises(ba.StateConflict):
        store.save(state_with(), 6)
    with pytest.raises(ba.StateConflict):
        store.save(state_with(), 0)      # 없을 때만
    gcs.upload_errors = [Forbidden("denied")]
    with pytest.raises(Forbidden):
        store.save(state_with(), 7)


def test_store_limits_the_time_of_every_request():
    gcs = FakeGcs(state_with())
    store = ba.AlertStateStore(gcs)
    state, generation = store.load()
    store.save(state, generation)
    assert [call[0] for call in gcs.calls] == ["read", "write"]
    for _, bucket_name, path, kwargs in gcs.calls:
        assert (bucket_name, path) == (ba.STATE_BUCKET, ba.STATE_BLOB)
        assert kwargs["timeout"] == (5, 10)
        assert kwargs["retry"].timeout == 10


# ------------------------------------------------------------------ 전체 흐름 (finish_batch_run)

def test_first_run_sends_the_enabled_notice_and_creates_the_file():
    gcs, send = FakeGcs(), FakeSender()
    result = finish(gcs, partial_run(), send)
    assert result == ba.FinishResult(result="sent", notices=2, sent=2, pending=0, state="saved")
    assert [text.split(":")[0].split(" (")[0] for text in send.texts] == [
        "#### 🔔 트윗 수집 실패 알림이 켜졌습니다", "#### ⚠️ 트윗 수집 일부 실패"]
    assert gcs.state["pending"] == [] and list(gcs.state["last_run"]) == ["tweet"]
    assert gcs.calls[-1][3]["if_generation_match"] == 0

    # 파일이 생긴 뒤에는 켜짐 알림이 다시 오지 않는다
    assert finish(gcs, ok_run("tweet_2nd"), send).notices == 0


def test_unsent_notice_is_stored_and_sent_by_a_later_run_in_order(caplog):
    caplog.set_level(logging.INFO)
    gcs = FakeGcs(state_with(LAST_RUNS["정상"]))
    result = finish(gcs, partial_run("a"), FakeSender(fail_at=1))
    assert result == ba.FinishResult(result="stored", notices=1, sent=0, pending=1, state="saved")
    assert [item["id"] for item in gcs.state["pending"]] == ["20261229T104014Z-tweet-partial"]
    assert "[수집 알림] batch_type=tweet outcome=partial notices=1 sent=0 pending=1 state=saved" in alert_lines(caplog)

    later = START + dt.timedelta(hours=5)
    send = FakeSender()
    result = finish(gcs, partial_run("b", started_at=later), send, now=later)
    assert result == ba.FinishResult(result="sent", notices=1, sent=2, pending=0, state="saved")
    assert "`a`" in send.texts[0] and "`b`" in send.texts[1]
    assert gcs.state["pending"] == []


def test_ok_after_ok_only_reads(caplog):
    caplog.set_level(logging.INFO)
    gcs, send = FakeGcs(state_with(LAST_RUNS["정상"])), FakeSender()
    before = gcs.content
    assert finish(gcs, ok_run(), send) == ba.FinishResult(result="none", notices=0, sent=0, pending=0, state="unchanged")
    assert (gcs.count("read"), gcs.count("write"), send.calls, gcs.content) == (1, 0, 0, before)
    assert alert_lines(caplog) == ["[수집 알림] batch_type=tweet outcome=ok notices=0 sent=0 pending=0 state=unchanged"]


def test_ok_after_ok_does_not_write_when_the_stored_notice_still_cannot_be_sent():
    gcs = FakeGcs(state_with(LAST_RUNS["정상"], [notice("a")]))
    result = finish(gcs, ok_run(), FakeSender(fail_at=1))
    assert result == ba.FinishResult(result="stored", notices=0, sent=0, pending=1, state="unchanged")
    assert gcs.count("write") == 0


@pytest.mark.parametrize("last, run, notices", [
    ("일부 실패", ok_run, 0),       # 상태만 바뀜
    ("같은 실패", failed_run, 0),   # 이어진 횟수만 셈
    ("없음", ok_run, 0),            # 이 배치 종류의 첫 기록
])
def test_state_change_without_a_notice_is_written(last, run, notices):
    gcs = FakeGcs(state_with(LAST_RUNS[last]))
    result = finish(gcs, run(), FakeSender())
    assert result == ba.FinishResult(result="none", notices=notices, sent=0, pending=0, state="saved")
    assert gcs.state["last_run"]["tweet"]["started_at"] == "2026-12-29T10:40:14Z"


def test_delivery_stops_in_the_middle_and_the_rest_is_stored():
    gcs = FakeGcs(state_with(LAST_RUNS["정상"], [notice("a"), notice("b")]))
    result = finish(gcs, partial_run(), FakeSender(fail_at=2))
    assert result == ba.FinishResult(result="stored", notices=1, sent=1, pending=2, state="saved")
    assert [item["id"] for item in gcs.state["pending"]] == ["b", "20261229T104014Z-tweet-partial"]


def test_other_batch_types_and_unknown_fields_are_kept():
    state = state_with(LAST_RUNS["정상"], batch_type="tweet_2nd")
    state["last_run"]["새 배치"] = ["모르는 모양"]
    state["note"] = "사람이 적은 메모"
    gcs = FakeGcs(state)
    finish(gcs, partial_run(), FakeSender())
    assert gcs.state["last_run"]["tweet_2nd"] == LAST_RUNS["정상"]
    assert gcs.state["last_run"]["새 배치"] == ["모르는 모양"]
    assert gcs.state["note"] == "사람이 적은 메모"


@pytest.mark.parametrize("raw", [b"", b"{", b"[]", b'{"version": 99}'])
def test_broken_file_is_replaced_without_the_enabled_notice(caplog, raw):
    gcs, send = FakeGcs(raw=raw), FakeSender()
    result = finish(gcs, ok_run(), send)
    assert result == ba.FinishResult(result="none", notices=0, sent=0, pending=0, state="saved")
    assert send.calls == 0
    assert gcs.state["version"] == 1 and gcs.state["last_run"]["tweet"]["status"] == "ok"
    assert gcs.calls[-1][3]["if_generation_match"] == 7
    assert len(warnings_of(caplog)) == 1


@pytest.mark.parametrize("changes, sent", [
    ({"pending": "글"}, 1),
    ({"pending": None}, 1),
    ({"last_run": []}, 1),
    ({"last_run": None}, 1),
    ({"pending": ["글", {"text": "id 없음", "created_at": "2026-12-29T00:00:00Z"}, {"id": "x", "text": 3},
                  {"id": "x", "text": "시각 이상", "created_at": "어제"},
                  {"id": "x", "text": "시각 없음"}, notice("ok")]}, 2),
])
def test_hand_edited_state_loses_only_the_broken_part(caplog, changes, sent):
    gcs, send = FakeGcs({**state_with(LAST_RUNS["정상"]), **changes}), FakeSender()
    result = finish(gcs, partial_run(), send)
    assert result == ba.FinishResult(result="sent", notices=1, sent=sent, pending=0, state="saved")
    assert gcs.state["pending"] == [] and gcs.state["last_run"]["tweet"]["status"] == "partial"
    assert len(warnings_of(caplog)) == 1


def test_hand_edited_state_is_repaired_even_when_nothing_else_changed():
    gcs = FakeGcs({**state_with(LAST_RUNS["정상"]), "pending": {"a": 1}})
    assert finish(gcs, ok_run(), FakeSender()).state == "saved"
    assert gcs.state["pending"] == []
    assert finish(gcs, ok_run(), FakeSender()).state == "unchanged"


def test_deleted_file_starts_over_with_the_enabled_notice():
    gcs = FakeGcs(state_with(LAST_RUNS["같은 실패"]))
    gcs.content, gcs.generation = None, 0
    send = FakeSender()
    assert finish(gcs, ok_run(), send).notices == 1
    assert send.texts[0].startswith("#### 🔔")


def test_stale_notices_are_dropped_with_a_warning(caplog):
    gcs = FakeGcs(state_with(LAST_RUNS["정상"], [notice("old", "2026-12-01T00:00:00Z"), notice("new")]))
    send = FakeSender()
    result = finish(gcs, ok_run(), send)
    assert (result.sent, result.pending, result.state) == (1, 0, "saved")
    assert send.texts == ["글 new"]
    assert len(warnings_of(caplog)) == 1


@pytest.mark.parametrize("error", [Forbidden("denied"), ServiceUnavailable("down"), TimeoutError("slow")])
def test_unreadable_state_sends_only_this_notice_and_is_not_saved(caplog, error):
    gcs, send = FakeGcs(state_with(LAST_RUNS["같은 실패"], [notice("a")])), FakeSender()
    before = gcs.content
    gcs.download_errors = [error]
    result = finish(gcs, partial_run(), send)
    assert result == ba.FinishResult(result="failed", notices=1, sent=1, pending=0, state="failed")
    [text] = send.texts
    assert text.startswith("#### ⚠️ 트윗 수집 일부 실패: tweet ")
    assert (gcs.count("write"), gcs.content) == (0, before)
    [warning] = warnings_of(caplog)
    assert type(error).__name__ in warning


def test_unreadable_state_with_an_ok_run_sends_nothing():
    gcs, send = FakeGcs(), FakeSender()
    gcs.download_errors = [ServiceUnavailable("down")]
    assert finish(gcs, ok_run(), send) == ba.FinishResult(result="failed", notices=0, sent=0, pending=0, state="failed")
    assert send.calls == 0


def test_failed_write_does_not_raise(caplog):
    gcs = FakeGcs(state_with(LAST_RUNS["정상"]))
    gcs.upload_errors = [Forbidden("denied")]
    result = finish(gcs, partial_run(), FakeSender())
    assert result == ba.FinishResult(result="failed", notices=1, sent=1, pending=0, state="failed")
    assert gcs.count("write") == 1
    [warning] = warnings_of(caplog)
    assert "Forbidden" in warning


# --- 쓰기 충돌

def test_conflict_merges_with_what_the_other_run_wrote():
    mine_old, theirs = notice("old"), notice("theirs", "2026-12-29T10:45:00Z")
    other_run = {**OTHER_RUN, "started_at": "2026-12-29T10:44:00Z"}
    gcs = FakeGcs(state_with(LAST_RUNS["정상"], [mine_old]))
    # 이번 실행이 읽은 뒤 다른 실행(tweet_2nd)이 알림 하나를 더해 저장했다
    gcs.before_upload = [lambda: gcs.put({"version": 1, "pending": [mine_old, theirs],
                                          "last_run": {"tweet": last_run("partial", "partial|x"), "tweet_2nd": other_run}})]
    result = finish(gcs, partial_run(), FakeSender(fail_at=2))      # old 만 보내고 이번 알림은 못 보냄
    assert result == ba.FinishResult(result="stored", notices=1, sent=1, pending=2, state="saved")
    assert [item["id"] for item in gcs.state["pending"]] == ["theirs", "20261229T104014Z-tweet-partial"]
    assert gcs.state["last_run"]["tweet_2nd"] == other_run
    assert gcs.state["last_run"]["tweet"]["signature"] == "partial|wallstengine"
    assert (gcs.count("read"), gcs.count("write")) == (2, 2)


def test_conflict_keeps_the_merged_notices_in_time_order():
    gcs = FakeGcs(state_with(LAST_RUNS["정상"]))
    gcs.before_upload = [lambda: gcs.put(state_with(LAST_RUNS["정상"], [notice("later", "2026-12-29T10:50:00Z")]))]
    finish(gcs, partial_run(), FakeSender(fail_at=1))
    assert [item["id"] for item in gcs.state["pending"]] == ["20261229T104014Z-tweet-partial", "later"]


def test_conflict_does_not_bring_back_what_the_other_run_sent():
    gcs = FakeGcs(state_with(LAST_RUNS["정상"], [notice("a"), notice("b")]))
    gcs.before_upload = [lambda: gcs.put(state_with(LAST_RUNS["정상"]))]      # 다른 실행이 a, b 를 모두 보냈다
    result = finish(gcs, partial_run(), FakeSender(fail_at=1))
    assert [item["id"] for item in gcs.state["pending"]] == ["20261229T104014Z-tweet-partial"]
    assert result.pending == 1


def test_conflict_after_own_write_went_through_does_not_duplicate_the_notice():
    # 쓰기는 됐는데 응답을 못 받아 다시 시도하면 조건이 맞지 않는다. 다시 읽은 내용에 이번 알림이 이미 있다
    gcs = FakeGcs(state_with(LAST_RUNS["정상"]))
    store = ba.AlertStateStore(gcs)
    own_id = "20261229T104014Z-tweet-partial"
    gcs.before_upload = [lambda: gcs.put(state_with(LAST_RUNS["일부 실패"], [notice(own_id, "2026-12-29T10:47:31Z")]))]
    ba.finish_batch_run(store, partial_run(), send=FakeSender(fail_at=1), now=NOW, clock=FakeClock())
    assert [item["id"] for item in gcs.state["pending"]] == [own_id]


def test_second_conflict_gives_up_with_a_warning(caplog):
    gcs = FakeGcs(state_with(LAST_RUNS["정상"]))
    final = state_with(LAST_RUNS["일부 실패"])
    gcs.before_upload = [lambda: gcs.put(state_with()), lambda: gcs.put(final)]
    result = finish(gcs, partial_run(), FakeSender())
    assert (result.result, result.state) == ("failed", "failed")
    assert (gcs.count("write"), gcs.state) == (2, final)
    assert len(warnings_of(caplog)) == 1


def test_conflict_and_then_a_read_error_gives_up(caplog):
    gcs = FakeGcs(state_with(LAST_RUNS["정상"]))
    gcs.before_upload = [lambda: gcs.put(state_with())]
    gcs.download_errors = [None, ServiceUnavailable("down")]
    assert finish(gcs, partial_run(), FakeSender()).state == "failed"
    assert gcs.count("write") == 1
    [warning] = warnings_of(caplog)
    assert "ServiceUnavailable" in warning


def test_conflict_with_a_hand_edited_file_does_not_raise():
    gcs = FakeGcs(state_with(LAST_RUNS["정상"]))
    gcs.before_upload = [lambda: gcs.put({"version": 1, "pending": ["이상함"], "last_run": 3})]
    assert finish(gcs, partial_run(), FakeSender()).state == "saved"
    assert gcs.state["pending"] == [] and list(gcs.state["last_run"]) == ["tweet"]


# --- 전체 한도

class SlowStore:
    """읽기·쓰기마다 시계를 보내는 저장소"""

    def __init__(self, gcs, clock, read=0, write=0):
        self._store, self._clock, self._read, self._write = ba.AlertStateStore(gcs), clock, read, write

    def load(self):
        self._clock.advance(self._read)
        return self._store.load()

    def save(self, state, generation):
        self._clock.advance(self._write)
        self._store.save(state, generation)


@pytest.mark.parametrize("error", [None, ServiceUnavailable("down")])
def test_slow_read_skips_sending_and_writing(caplog, error):
    clock, gcs, send = FakeClock(), FakeGcs(state_with(LAST_RUNS["정상"])), FakeSender()
    gcs.download_errors = [error]
    result = ba.finish_batch_run(SlowStore(gcs, clock, read=60), partial_run(), send=send, now=NOW, clock=clock)
    assert result == ba.FinishResult(result="failed", notices=1, sent=0, pending=1, state="failed")
    assert (send.calls, gcs.count("write")) == (0, 0)
    assert any("60초" in warning for warning in warnings_of(caplog))


def test_slow_read_with_nothing_left_to_do_is_not_a_failure(caplog):
    clock, gcs = FakeClock(), FakeGcs(state_with(LAST_RUNS["정상"]))
    result = ba.finish_batch_run(SlowStore(gcs, clock, read=70), ok_run(), send=FakeSender(), now=NOW, clock=clock)
    assert result == ba.FinishResult(result="none", notices=0, sent=0, pending=0, state="unchanged")
    assert warnings_of(caplog) == []


def test_write_is_skipped_after_the_limit(caplog):
    clock, gcs = FakeClock(), FakeGcs(state_with(LAST_RUNS["정상"]))
    send = FakeSender(clock=clock, seconds=60)
    result = ba.finish_batch_run(ba.AlertStateStore(gcs), partial_run(), send=send, now=NOW, clock=clock)
    assert result == ba.FinishResult(result="failed", notices=1, sent=1, pending=0, state="failed")
    assert gcs.count("write") == 0
    assert any("60초" in warning for warning in warnings_of(caplog))


def test_conflict_is_not_retried_after_the_limit():
    clock, gcs = FakeClock(), FakeGcs(state_with(LAST_RUNS["정상"]))
    gcs.before_upload = [lambda: gcs.put(state_with())]
    result = ba.finish_batch_run(SlowStore(gcs, clock, write=60), partial_run(), send=FakeSender(), now=NOW, clock=clock)
    assert result.state == "failed"
    assert (gcs.count("read"), gcs.count("write")) == (1, 1)


def test_just_under_the_limit_every_step_runs():
    clock, gcs = FakeClock(), FakeGcs(state_with(LAST_RUNS["정상"]))
    result = ba.finish_batch_run(SlowStore(gcs, clock, read=59.9), partial_run(), send=FakeSender(), now=NOW, clock=clock)
    assert result.result == "sent"


def test_finish_never_raises(caplog):
    broken_store = SimpleNamespace(load=lambda: (_ for _ in ()).throw(RuntimeError(WEBHOOK)))
    assert ba.finish_batch_run(broken_store, ok_run(), send=FakeSender(), now=NOW).result == "failed"
    # 판단에서 나는 예외 (시각이 아닌 값)
    result = ba.finish_batch_run(ba.AlertStateStore(FakeGcs()), ok_run(), send=FakeSender(), now=None)
    assert result == ba.FinishResult(result="failed", notices=0, sent=0, pending=0, state="failed")
    assert "[수집 알림] 처리 실패 (AttributeError)" in warnings_of(caplog)
    assert TOKEN not in caplog.text


# ------------------------------------------------------------------ 감시기 (watch_batch)

@pytest.fixture
def wired(monkeypatch):
    """웹훅이 설정된 배치. 가짜 저장소·전송기를 넣고, make_sender 가 받은 주소를 urls 에 모은다"""
    fakes = SimpleNamespace(gcs=FakeGcs(state_with(LAST_RUNS["정상"])), send=FakeSender(), urls=[])

    def fake_make_sender(url):
        fakes.urls.append(url)
        return fakes.send

    monkeypatch.setenv("MATTERMOST_WEBHOOK_URL", WEBHOOK)
    monkeypatch.setattr(ba, "default_store", lambda: ba.AlertStateStore(fakes.gcs))
    monkeypatch.setattr(ba, "make_sender", fake_make_sender)
    return fakes


def run_watched(exc=None, collect_report=None, aborted=None, batch_type="tweet"):
    """watch_batch 블록 안에서 exc 를 올리고, 블록 밖으로 나온 예외를 돌려준다"""
    try:
        with ba.watch_batch(batch_type) as watch:
            watch.collect_report = collect_report
            if aborted:
                watch.aborted(*aborted)
            if exc is not None:
                raise exc
    except BaseException as escaped:
        return escaped
    return None


def outcome_of(caplog):
    [line] = [line for line in alert_lines(caplog) if "outcome=" in line]
    return re.search(r"outcome=(\w+)", line).group(1)


ABORTED = cr.CollectAborted(report(["a"], abort=cr.CollectAbort(cr.ABORT_LOGIN, "쿠키 로그인에 실패했습니다")))


@pytest.mark.parametrize("exc, collect_report, outcome", [
    (None, None, "ok"),
    (None, report(), "ok"),
    (None, report(["a"]), "partial"),
    (SystemExit(0), None, "ok"),
    (SystemExit(None), None, "ok"),
    (SystemExit(0), report(["a"]), "partial"),
    (SystemExit(1), None, "failed"),
    (SystemExit("문구"), None, "failed"),
    (SystemExit(""), None, "failed"),
    (RuntimeError("x"), report(["a"]), "failed"),
    (ABORTED, None, "failed"),
])
def test_watch_judges_the_batch_and_lets_the_exception_through(wired, caplog, exc, collect_report, outcome):
    caplog.set_level(logging.INFO)
    assert run_watched(exc, collect_report) is exc
    assert outcome_of(caplog) == outcome
    assert wired.gcs.state["last_run"]["tweet"]["status"] == outcome


@pytest.mark.parametrize("exc", [KeyboardInterrupt(), GeneratorExit()])
def test_watch_ignores_other_base_exceptions(wired, caplog, exc):
    caplog.set_level(logging.INFO)
    assert run_watched(exc, report(["a"])) is exc
    assert (wired.gcs.calls, wired.urls, wired.send.calls, alert_lines(caplog)) == ([], [], 0, [])


@pytest.mark.parametrize("exc", [None, SystemExit(0), SystemExit(1), RuntimeError("x"), KeyboardInterrupt()])
def test_exit_always_returns_false(wired, exc):
    watch = ba.watch_batch("tweet")
    assert watch.__enter__() is watch
    assert watch.__exit__(type(exc) if exc else None, exc, None) is False


def test_watch_uses_the_time_the_batch_started(wired):
    moments = iter([START, NOW])
    with ba.watch_batch("tweet_2nd", now=lambda: next(moments), clock=FakeClock()) as watch:
        watch.collect_report = report(["a"])
        wired.send.fail_at = 1
    [item] = wired.gcs.state["pending"]
    assert item["id"] == "20261229T104014Z-tweet_2nd-partial"
    assert item["created_at"] == "2026-12-29T10:47:31Z"
    assert item["text"].startswith("#### ⚠️ 트윗 수집 일부 실패: tweet_2nd (2026-12-29 19:40 KST)")


def test_watch_uses_real_clocks_by_default(wired):
    before = dt.datetime.now(UTC).replace(microsecond=0)
    run_watched(collect_report=report(["a"]))
    started = dt.datetime.fromisoformat(wired.gcs.state["last_run"]["tweet"]["started_at"])
    assert before <= started <= dt.datetime.now(UTC)


def test_watch_aborted_reason_goes_into_the_notice(wired):
    exc = RuntimeError("쿠키 파일을 내려받지 못해 트윗을 수집하지 못했습니다.")
    assert run_watched(exc, aborted=(cr.ABORT_COOKIE_DOWNLOAD, "쿠키 파일(tweet_cookies.json)을 내려받지 못했습니다")) is exc
    [text] = wired.send.texts
    assert "- 사유: `쿠키 파일 오류` — `쿠키 파일(tweet_cookies.json)을 내려받지 못했습니다`\n" in text


def test_watch_keeps_the_report_of_a_batch_that_failed_later(wired):
    run_watched(ValueError("요약 실패"), report(["a"]))
    [text] = wired.send.texts
    assert "- 사유: `ValueError: 요약 실패`\n- 수집: 대상 16명 중 성공 15명, 실패 1명(`a`)\n" in text


@pytest.mark.parametrize("value", [None, MagicMock(), "보고"])
def test_watch_treats_other_values_as_no_report(wired, caplog, value):
    caplog.set_level(logging.INFO)
    assert run_watched(collect_report=value) is None
    assert outcome_of(caplog) == "ok"


@pytest.mark.parametrize("suffix", ["\n", "\r\n", "  ", " \n\n"])
def test_watch_strips_the_webhook_setting(wired, monkeypatch, suffix):
    monkeypatch.setenv("MATTERMOST_WEBHOOK_URL", f" {WEBHOOK}{suffix}")
    run_watched(RuntimeError(f"{WEBHOOK} 에서 오류"))
    assert wired.urls == [WEBHOOK]
    assert TOKEN not in wired.send.texts[0]


def test_watch_reads_the_setting_only_when_leaving(wired, monkeypatch):
    monkeypatch.delenv("MATTERMOST_WEBHOOK_URL")
    with ba.watch_batch("tweet"):
        monkeypatch.setenv("MATTERMOST_WEBHOOK_URL", WEBHOOK)
    assert wired.urls == [WEBHOOK]


@pytest.mark.parametrize("value", [None, "", "   ", "\n", " \t\r\n"])
@pytest.mark.parametrize("exc", [None, SystemExit(1), ABORTED])
def test_watch_does_nothing_without_a_webhook(monkeypatch, caplog, value, exc):
    caplog.set_level(logging.DEBUG)

    def must_not_be_called(*args):
        pytest.fail("웹훅이 없는데 저장소나 전송기를 만들었다")

    monkeypatch.setattr(ba, "default_store", must_not_be_called)
    monkeypatch.setattr(ba, "make_sender", must_not_be_called)
    if value is None:
        monkeypatch.delenv("MATTERMOST_WEBHOOK_URL", raising=False)
    else:
        monkeypatch.setenv("MATTERMOST_WEBHOOK_URL", value)
    assert run_watched(exc, report(["a"]), aborted=(cr.ABORT_LOGIN, "사유")) is exc
    assert caplog.records == []


@pytest.mark.parametrize("exc", [None, SystemExit(1), RuntimeError("배치 예외"), ABORTED])
@pytest.mark.parametrize("name", ["default_store", "make_sender", "describe_run"])
def test_alert_errors_never_replace_the_result_of_the_batch(wired, monkeypatch, caplog, name, exc):
    def broken(*args, **kwargs):
        raise LookupError(f"알림 처리 오류 {WEBHOOK}")

    monkeypatch.setattr(ba, name, broken)
    assert run_watched(exc, report(["a"])) is exc
    assert warnings_of(caplog) == ["[수집 알림] 처리 실패 (LookupError)"]
    assert "Traceback" not in caplog.text and TOKEN not in caplog.text


def test_overlapping_batches_do_not_mix(wired):
    with ba.watch_batch("tweet") as first:
        with ba.watch_batch("tweet_2nd") as second:
            first.collect_report = report(["a"])
            second.collect_report = report(["b"])
    assert "tweet_2nd" in wired.send.texts[0] and "`b`" in wired.send.texts[0] and "`a`" not in wired.send.texts[0]
    assert "`a`" in wired.send.texts[1] and "`b`" not in wired.send.texts[1]


def test_watch_batch_needs_only_the_batch_type():
    required = [name for name, parameter in inspect.signature(ba.watch_batch).parameters.items()
                if parameter.default is inspect.Parameter.empty]
    assert required == ["batch_type"]


# ------------------------------------------------------------------ 웹훅 주소가 새지 않는지 (전체 흐름)

def leaky_error(kind=RuntimeError):
    return kind(f"보내기 {WEBHOOK} 실패\n{WEBHOOK}?a=1 '{WEBHOOK}'")


@pytest.mark.parametrize("flow", ["성공", "전송 실패", "전송기 예외", "읽기 오류", "쓰기 실패", "쓰기 충돌", "처리 예외"])
def test_webhook_url_never_leaves_the_sender(monkeypatch, caplog, capsys, mattermost, flow):
    caplog.set_level(logging.DEBUG)
    gcs = FakeGcs(state_with(LAST_RUNS["같은 실패"], [notice("a")]))
    monkeypatch.setenv("MATTERMOST_WEBHOOK_URL", mattermost.url + "\n")
    monkeypatch.setattr(ba, "default_store", lambda: ba.AlertStateStore(gcs))
    results = []
    real_finish = ba.finish_batch_run
    monkeypatch.setattr(ba, "finish_batch_run", lambda *args, **kwargs: results.append(real_finish(*args, **kwargs)))
    if flow == "전송 실패":
        mattermost.code = 403
    elif flow == "전송기 예외":
        monkeypatch.setattr(ba, "make_sender", lambda url: FakeSender(fail_at=1, error=ValueError(url)))
    elif flow == "읽기 오류":
        gcs.download_errors = [leaky_error(TimeoutError)]
    elif flow == "쓰기 실패":
        gcs.upload_errors = [leaky_error()]
    elif flow == "쓰기 충돌":
        gcs.before_upload = [lambda: gcs.put(state_with()), lambda: gcs.put(state_with())]
    elif flow == "처리 예외":
        monkeypatch.setattr(ba, "default_store", lambda: (_ for _ in ()).throw(leaky_error()))

    message = f"배치 오류 {mattermost.url} '{mattermost.url}'"
    aborted = report([("a", message)], abort=cr.CollectAbort(cr.ABORT_UNEXPECTED, message))
    for exc in (cr.CollectAborted(aborted), RuntimeError(message)):
        assert run_watched(exc, report([("a", message)])) is exc

    bodies = b"".join(request[3] for request in mattermost.requests).decode("utf-8")
    output = capsys.readouterr()
    for place in (caplog.text, repr(results), gcs.content.decode("utf-8"), bodies, output.out, output.err):
        assert TOKEN not in place and mattermost.url not in place
    # 보관분 1건과 실행마다 1건. 전송 실패는 실행마다 한 번만 시도하고, 저장하지 못한 실행의 것은 다음 실행이 다시 보낸다
    assert len(mattermost.requests) == {"전송기 예외": 0, "처리 예외": 0, "전송 실패": 2, "쓰기 실패": 4}.get(flow, 3)
    assert len(results) == (0 if flow == "처리 예외" else 2)


# ==================================================================
# 독립 검증에서 더한 테스트 (계획서 5.1·5.2·5.5 대조, 적대적 확인)
# ==================================================================

SECRET_HEAD = TOKEN[:6]        # 잘려서 앞부분만 남아도 찾을 수 있게 토큰의 앞 6자로 확인한다


@pytest.fixture
def full_flow(wired, monkeypatch, caplog, capsys):
    """감시기를 끝까지 돌린 뒤 로그(DEBUG 까지)·표준 출력·처리 결과·상태 파일·보낸 글을 모아 주는 배치"""
    caplog.set_level(logging.DEBUG)
    wired.results = []
    real_finish = ba.finish_batch_run

    def recorded(*args, **kwargs):
        wired.results.append(real_finish(*args, **kwargs))
        return wired.results[-1][1]

    monkeypatch.setattr(ba, "finish_batch_run", recorded)

    def places():
        output = capsys.readouterr()
        return {"로그": caplog.text, "출력": output.out + output.err, "결과": repr(wired.results),
                "상태": wired.gcs.content.decode("utf-8"), "전송": "\n".join(wired.send.texts)}

    wired.places = places
    return wired


def leaked_places(places, needle=SECRET_HEAD):
    return [name for name, text in places.items() if needle.lower() in text.lower()]


# ------------------------------------------------------------------ 주소 누출

def raising(error):
    def broken(*args, **kwargs):
        raise error
    return broken


@pytest.mark.parametrize("batch_error", [None, RuntimeError("배치 예외")])
@pytest.mark.parametrize("place, result", [
    ("load", "failed"), ("save", "failed"), ("send", "stored"), ("default_store", None), ("make_sender", None)])
def test_errors_carrying_the_webhook_url_leak_nowhere(full_flow, monkeypatch, place, result, batch_error):
    error = ValueError(f"요청 실패 {WEBHOOK}\n{WEBHOOK}?a=1 '{WEBHOOK}'")
    if place in ("load", "save"):
        monkeypatch.setattr(ba.AlertStateStore, place, raising(error))
    elif place == "send":
        full_flow.send.fail_at, full_flow.send.error = 1, error
    else:
        monkeypatch.setattr(ba, place, raising(error))

    assert run_watched(batch_error, report(["a"])) is batch_error
    places = full_flow.places()
    assert leaked_places(places) == []
    assert "ValueError" in places["로그"] and "요청 실패" not in places["로그"]      # 클래스 이름만 적는다
    assert [item.result for item in full_flow.results] == ([result] if result else [])


@pytest.mark.parametrize("form", [
    "{url}", "앞{url}", "{url}'", "({url})", "{url}.", "{url}/x", "{url}이후", "{url}?a=1", "{url}…", "{cut}…", "{cut}",
    "{url}{url}", "\n{url}\n", "`{url}`", "<{url}>", "{url}\ud800",
])
@pytest.mark.parametrize("place", ["예외 문구", "계정 사유", "중단 사유", "배치가 알린 사유", "중단 종류", "계정 이름", "구간 일부 이름",
                                   "수집기 이름"])
def test_webhook_url_in_the_batch_text_is_removed_everywhere(full_flow, place, form):
    dirty = form.format(url=WEBHOOK, cut=WEBHOOK[:-3])
    full_flow.send.fail_at = 2        # 하나는 나가고(보낸 글) 하나는 상태 파일에 남는다
    full_flow.gcs.put(state_with(LAST_RUNS["다른 실패"], [notice("먼저")]))
    exc, aborted, collected = RuntimeError("x"), None, report(["a"])
    if place == "예외 문구":
        exc = RuntimeError(dirty)
    elif place == "계정 사유":
        collected = report([("a", dirty)])
    elif place == "중단 사유":
        exc = cr.CollectAborted(report(["a"], abort=cr.CollectAbort(cr.ABORT_LOGIN, dirty)))
    elif place == "배치가 알린 사유":
        aborted = (cr.ABORT_COOKIE_DOWNLOAD, dirty)
    elif place == "중단 종류":
        aborted = (dirty, "사유")
    elif place == "계정 이름":
        collected = report([dirty])
    elif place == "구간 일부 이름":
        collected = report(["a"], partial=[dirty])
    else:
        collected = report(["a"], collector=dirty)

    assert run_watched(exc, collected, aborted) is exc                 # 배치 실패 알림
    assert run_watched(None, collected if place != "중단 사유" else exc.report) is None      # 일부 실패 알림
    assert len(full_flow.gcs.state["pending"]) >= 2
    full_flow.send.fail_at = None
    run_watched(None, report())                                        # 남은 것을 모두 보낸다
    assert len(full_flow.send.texts) >= 3 and full_flow.gcs.state["pending"] == []
    places = full_flow.places()
    assert leaked_places(places) == [] and leaked_places(places, "/hooks/") == []


@pytest.mark.parametrize("dirty", [WEBHOOK.replace("http", "HTTP"), WEBHOOK.replace("http", "Http"), WEBHOOK.lower(),
                                   WEBHOOK.upper()])
def test_webhook_url_with_other_letter_case_is_removed(dirty):
    run = ba.describe_run("tweet", START, exc=RuntimeError(f"요청 {dirty} 실패"), webhook_url=WEBHOOK)
    assert SECRET_HEAD.lower() not in text_of(run).lower()


@pytest.mark.parametrize("closing", [")", "'", "\"}", ".", " 뒤"])
def test_cut_webhook_url_followed_by_other_characters_is_removed(closing):
    # 이미 … 로 자른 사유를 다시 괄호나 따옴표로 감싼 문구
    run = ba.describe_run("tweet", START, exc=RuntimeError(f"수집 중단 ({WEBHOOK[:-3]}…{closing}"), webhook_url=WEBHOOK)
    assert SECRET_HEAD not in text_of(run)


@pytest.mark.parametrize("suffix", ["\n", "\r\n", " ", "\t", "\u3000"])
def test_webhook_setting_with_trailing_whitespace_is_used_clean_and_hidden(monkeypatch, caplog, mattermost, suffix):
    caplog.set_level(logging.DEBUG)
    gcs = FakeGcs(state_with(LAST_RUNS["정상"]))
    monkeypatch.setattr(ba, "default_store", lambda: ba.AlertStateStore(gcs))
    monkeypatch.setenv("MATTERMOST_WEBHOOK_URL", mattermost.url + suffix)
    exc = RuntimeError(f"오류 {mattermost.url}{suffix}끝")
    assert run_watched(exc) is exc
    [(method, path, _, body)] = mattermost.requests
    assert (method, path) == ("POST", f"/hooks/{TOKEN}")
    assert "`RuntimeError: 오류 끝`" in json.loads(body)["text"]
    assert TOKEN not in caplog.text and TOKEN not in gcs.content.decode("utf-8") and TOKEN not in body.decode("utf-8")


def test_batch_run_holds_only_cleaned_text():
    dirty = f"앞`{WEBHOOK}`\n뒤 https://x.com/a?token=1"
    collected = report([(dirty, dirty)], targets=[dirty, "b"], succeeded=[dirty], partial=[dirty], collector=dirty)
    for run in (ba.describe_run("tweet", START, report=collected, webhook_url=WEBHOOK),
                ba.describe_run("tweet", START, report=collected, exc=RuntimeError(dirty), webhook_url=WEBHOOK),
                ba.describe_run("tweet", START, report=collected, exc=SystemExit(1), aborted=(dirty, dirty), webhook_url=WEBHOOK)):
        assert TOKEN not in repr(run) and "token=1" not in repr(run) and "\\n" not in repr(run)
        clean = "앞'' 뒤 https://x.com/a"
        assert (run.report.targets, run.report.succeeded, run.report.partial) == ([clean, "b"], [clean], [clean])
        assert (run.report.collector, run.report.failed) == (clean, [cr.AccountFailure(clean, clean)])


def test_abort_kept_in_the_batch_run_is_cleaned_too():
    # 알림 문구에는 정리한 사유가 나가지만, BatchRun 이 들고 있는 보고의 abort 에도 주소가 남지 않아야 한다
    dirty = f"요청 {WEBHOOK} 실패"
    run = ba.describe_run("tweet", START, exc=cr.CollectAborted(report(abort=cr.CollectAbort(cr.ABORT_LOGIN, dirty))),
                          webhook_url=WEBHOOK)
    assert run.reason == "요청 실패"
    assert TOKEN not in repr(run)


def test_names_that_change_when_cleaned_are_not_counted_as_uncollected():
    collected = report([("f`1", "x")], targets=["f`1", "s`1", "s2"])
    assert "- 수집: 대상 3명 중 성공 2명, 실패 1명(`f'1`)\n" in text_of(failed_run(collect_report=collected))


def test_reason_is_shortened_after_the_url_is_removed():
    run = ba.describe_run("tweet", START, exc=ValueError(f"{WEBHOOK} {'가' * 188}"), webhook_url=WEBHOOK)
    assert run.reason == "ValueError: " + "가" * 188


def test_everything_after_the_first_question_mark_is_removed():
    run = ba.describe_run("tweet", START, exc=ValueError("https://a.b/c?token=1?x=2 뒤 http://d.e?f"), webhook_url=WEBHOOK)
    assert run.reason == "ValueError: https://a.b/c 뒤 http://d.e"


def test_repr_of_every_object_hides_the_webhook_url(wired, monkeypatch):
    seen = []
    monkeypatch.setattr(ba, "make_sender", REAL_MAKE_SENDER)
    monkeypatch.setattr(ba, "send_to_mattermost", lambda url, text, timeout=None: seen.append(url))
    real_finish = ba.finish_batch_run

    def recorded(store, run, *, send, **kwargs):
        result = real_finish(store, run, send=send, **kwargs)
        seen.append([repr(store), repr(run), str(run), repr(send), repr(result), repr(kwargs)])
        return result

    monkeypatch.setattr(ba, "finish_batch_run", recorded)
    watch = ba.watch_batch("tweet")
    exc = cr.CollectAborted(report([(WEBHOOK, WEBHOOK)], abort=cr.CollectAbort(cr.ABORT_LOGIN, WEBHOOK)))
    with pytest.raises(cr.CollectAborted):
        with watch:
            watch.aborted(cr.ABORT_LOGIN, WEBHOOK)
            raise exc
    assert seen[0] == WEBHOOK          # 전송 함수는 주소를 갖고 있다
    assert len(seen) == 2 and TOKEN not in "".join(seen[1])
    # 감시기는 웹훅 설정을 들고 있지 않는다 (배치가 넣은 중단 사유는 배치의 것이라 뺀다)
    watch._aborted = None
    assert TOKEN not in repr(watch) and TOKEN not in repr(vars(watch))


REAL_MAKE_SENDER = ba.make_sender


def test_state_conflict_does_not_chain_the_original_error():
    gcs = FakeGcs(state_with())
    with pytest.raises(ba.StateConflict) as caught:
        ba.AlertStateStore(gcs).save(state_with(), 6)
    assert caught.value.__cause__ is None and caught.value.__suppress_context__


# ------------------------------------------------------------------ 배치 결과 불변

BREAKABLE = ["default_store", "make_sender", "load", "save", "send"]


def break_part(fakes, monkeypatch, place, error):
    if place in ("load", "save"):
        monkeypatch.setattr(ba.AlertStateStore, place, raising(error))
    elif place == "send":
        fakes.send.fail_at, fakes.send.error = 1, error
    else:
        monkeypatch.setattr(ba, place, raising(error))


@pytest.mark.parametrize("exc", [None, SystemExit(0), SystemExit(1), RuntimeError("배치 예외"), ABORTED])
@pytest.mark.parametrize("place", BREAKABLE)
def test_exception_of_any_part_keeps_the_batch_result(wired, monkeypatch, caplog, place, exc):
    break_part(wired, monkeypatch, place, OSError("알림 오류"))
    assert run_watched(exc, report(["a"])) is exc
    [warning] = warnings_of(caplog)
    assert warning.startswith("[수집 알림]") and "OSError" in warning and "알림 오류" not in warning


@pytest.mark.parametrize("code", [0, 1])
@pytest.mark.parametrize("place", BREAKABLE)
def test_system_exit_of_the_alert_does_not_replace_the_batch_error(wired, monkeypatch, place, code):
    # code 0 이면 run_batch_and_respond 가 실패한 배치를 200 으로 답하게 된다
    break_part(wired, monkeypatch, place, SystemExit(code))
    exc = RuntimeError("배치 예외")
    assert run_watched(exc, report(["a"])) is exc


@pytest.mark.parametrize("place", BREAKABLE)
def test_system_exit_of_the_alert_does_not_fail_a_finished_batch(wired, monkeypatch, place):
    break_part(wired, monkeypatch, place, SystemExit(1))
    assert run_watched(None, report(["a"])) is None


def test_batch_exception_is_not_altered(wired):
    cause = KeyError("원인")
    exc = RuntimeError("배치 예외")
    exc.__cause__ = cause
    wired.send.fail_at = 1
    escaped = run_watched(exc)
    assert escaped is exc and escaped.args == ("배치 예외",)
    assert escaped.__cause__ is cause and escaped.__context__ is None and not hasattr(escaped, "__notes__")
    assert escaped.__traceback__.tb_next is None       # 알림 코드의 프레임이 붙지 않는다


def test_return_value_and_early_return_of_the_batch_are_kept(wired):
    def batch():
        with ba.watch_batch("tweet") as watch:
            watch.collect_report = report(["a"])
            return "반환값"

    assert batch() == "반환값"
    assert len(wired.send.texts) == 1


def test_aborted_reason_without_an_exception_is_not_a_failure(wired):
    assert run_watched(None, report(), aborted=(cr.ABORT_LOGIN, "사유")) is None
    assert wired.send.texts == [] and wired.gcs.state["last_run"]["tweet"]["status"] == "ok"


# ------------------------------------------------------------------ 상태 파일을 사람이 고친 경우

@pytest.mark.parametrize("raw", [b"", b"  \n", b"null", b"[]", b"3", b"{", b"\xef\xbb\xbf{}", b'{"version": null}'])
def test_unusable_file_content_starts_over_and_still_alerts(caplog, raw):
    gcs, send = FakeGcs(raw=raw), FakeSender()
    result = finish(gcs, partial_run(), send)
    assert result == ba.FinishResult(result="sent", notices=1, sent=1, pending=0, state="saved")
    assert send.texts[0].startswith("#### ⚠️")       # 켜짐 알림은 없다
    assert gcs.calls[-1][3]["if_generation_match"] == 7
    assert len(warnings_of(caplog)) == 1
    assert finish(gcs, ok_run(), send).state == "saved" and len(warnings_of(caplog)) == 1       # 다음 실행부터는 멀쩡하다


BROKEN_ITEMS = [
    {"id": "글 없음", "created_at": "2026-12-29T00:00:00Z"},
    {"id": "시간대 없음", "text": "글", "created_at": "2026-12-29T00:00:00"},
    {"id": "숫자 시각", "text": "글", "created_at": 1798500000},
    {"id": "시각이 참", "text": "글", "created_at": True},
    {"id": "시각이 목록", "text": "글", "created_at": ["2026-12-29T00:00:00Z"]},
    {"id": 3, "text": "id 가 숫자", "created_at": "2026-12-29T00:00:00Z"},
    {"id": "글이 사전", "text": {"a": 1}, "created_at": "2026-12-29T00:00:00Z"},
    None, [], "글",
]


@pytest.mark.parametrize("broken", BROKEN_ITEMS)
def test_broken_pending_item_is_dropped_alone(caplog, broken):
    gcs, send = FakeGcs(state_with(LAST_RUNS["정상"], [notice("앞"), broken, notice("뒤")])), FakeSender()
    result = finish(gcs, ok_run(), send)
    assert result == ba.FinishResult(result="sent", notices=0, sent=2, pending=0, state="saved")
    assert send.texts == ["글 앞", "글 뒤"]
    assert len(warnings_of(caplog)) == 1


def test_pending_item_with_another_offset_or_a_future_time_is_sent():
    items = [notice("한국 시각", "2026-12-29T19:47:31+09:00"), notice("미래", "2027-06-01T00:00:00Z")]
    gcs, send = FakeGcs(state_with(LAST_RUNS["정상"], items)), FakeSender(fail_at=1)
    assert finish(gcs, ok_run(), send).pending == 2
    send = FakeSender()
    assert finish(gcs, ok_run(), send).result == "sent"
    assert send.texts == ["글 한국 시각", "글 미래"]


LAST_FAILED = last_run("failed", "failed|login", streak=2)


@pytest.mark.parametrize("entry", [
    {**LAST_FAILED, "streak": "둘"}, {**LAST_FAILED, "streak": None}, {**LAST_FAILED, "streak": 2.5}, {**LAST_FAILED, "since": 3},
    {key: value for key, value in LAST_FAILED.items() if key != "since"},
    {key: value for key, value in LAST_FAILED.items() if key != "streak"},
    {key: value for key, value in LAST_FAILED.items() if key != "signature"},
    {**LAST_FAILED, "status": "이상함"}, {**LAST_FAILED, "status": ["failed"]},
])
def test_last_run_that_cannot_be_read_is_replaced(entry):
    for run, kind in ((failed_run(), ["failed"]), (ok_run(), []), (partial_run(), ["partial"])):
        state = state_with(entry)
        new_entry, notices = ba.record_run(state, run, now=NOW)
        assert kinds(notices) == kind
        assert new_entry["streak"] == (0 if run.outcome == "ok" else 1)
        gcs = FakeGcs(state)
        assert finish(gcs, run, FakeSender()).state == "saved"
        assert gcs.state["last_run"]["tweet"] == new_entry


@pytest.mark.parametrize("streak", [-3, 0, True])
def test_odd_streak_numbers_do_not_break_the_alert(streak):
    # 이상한 streak 의 지난 실행은 없는 것으로 본다: 복구 알림이 없고, 이번 기록으로 바뀐다
    entry = {**LAST_FAILED, "streak": streak, "user_streaks": {"a": streak}}
    for run, made in ((failed_run(cr.ABORT_CONFIG), ["배치 실패"]), (ok_run(), []), (partial_run("a"), ["일부 실패"])):
        gcs, send = FakeGcs(state_with(entry)), FakeSender()
        result = finish(gcs, run, send)
        assert (result.result, result.state) == ("sent" if made else "none", "saved")
        assert [title for text in send.texts for title in ("배치 실패", "일부 실패", "복구") if title in text.splitlines()[0]] == made
        # "True회 이어졌습니다", "-3회 연속" 같은 글이 나가지 않는다
        assert not any("회 이어" in text or "회 연속" in text for text in send.texts)
        ok, failed_users = run.outcome == "ok", ["a"] if run.outcome == "partial" else []
        assert gcs.state["last_run"]["tweet"] == {
            "started_at": "2026-12-29T10:40:14Z", "status": run.outcome,
            "signature": {"ok": "ok", "partial": "partial|a", "failed": "failed|config"}[run.outcome],
            "failed_users": failed_users, "user_streaks": {user: 1 for user in failed_users},
            "streak": 0 if ok else 1, "since": None if ok else "2026-12-29T10:40:14Z"}
        assert '"streak": true' not in gcs.content.decode("utf-8")


def test_broken_pending_does_not_lose_the_last_run():
    gcs = FakeGcs({**state_with(LAST_FAILED), "pending": {"a": 1}})
    assert finish(gcs, failed_run(), FakeSender()).notices == 0       # 같은 실패가 이어지는 중
    assert gcs.state["last_run"]["tweet"]["streak"] == 3


@pytest.mark.parametrize("last_runs", [[], "글", 3, None])
def test_last_run_of_another_shape_is_replaced(last_runs):
    gcs = FakeGcs({"version": 1, "last_run": last_runs, "pending": [notice("a")]})
    send = FakeSender()
    assert finish(gcs, ok_run(), send).state == "saved"
    assert send.texts == ["글 a"]
    assert list(gcs.state["last_run"]) == ["tweet"]


def test_unknown_batch_types_survive_the_merge_too():
    unknown = {"새 배치": ["모르는 모양"], "news": {"status": "ok"}}
    gcs = FakeGcs(state_with(LAST_RUNS["정상"]))
    gcs.before_upload = [lambda: gcs.put({"version": 1, "last_run": unknown, "pending": [], "note": "메모"})]
    assert finish(gcs, partial_run(), FakeSender()).state == "saved"
    assert {name: gcs.state["last_run"][name] for name in unknown} == unknown
    assert gcs.state["note"] == "메모" and gcs.state["last_run"]["tweet"]["status"] == "partial"


def test_huge_pending_list_is_cut_to_fifty_with_the_new_notice(caplog):
    gcs = FakeGcs(state_with(LAST_RUNS["정상"], [notice(f"n{n}") for n in range(1000)]))
    result = finish(gcs, partial_run(), FakeSender(fail_at=1))
    assert result == ba.FinishResult(result="stored", notices=1, sent=0, pending=50, state="saved")
    ids = [item["id"] for item in gcs.state["pending"]]
    assert ids == [f"n{n}" for n in range(951, 1000)] + ["20261229T104014Z-tweet-partial"]
    assert any("951건" in warning for warning in warnings_of(caplog))


# ------------------------------------------------------------------ 겹친 실행

def test_interleaved_runs_keep_both_last_runs_and_every_notice():
    # 읽기 A → 읽기 B → 쓰기 B → 쓰기 A(충돌) → 합치기
    gcs = FakeGcs(state_with(LAST_RUNS["정상"], [notice("먼저")]))
    results = []

    def run_b():
        results.append(finish(gcs, partial_run("b", batch_type="tweet_2nd"), FakeSender(fail_at=1)))

    class SenderA(FakeSender):
        def __call__(self, text):
            if self.calls == 0:
                run_b()                      # A 가 읽은 뒤, 쓰기 전에 B 가 읽고 쓴다
            super().__call__(text)

    result = finish(gcs, partial_run("a"), SenderA(fail_at=1))
    assert (result.state, results[0].state) == ("saved", "saved")
    assert sorted(gcs.state["last_run"]) == ["tweet", "tweet_2nd"]
    assert gcs.state["last_run"]["tweet"]["signature"] == "partial|a"
    assert gcs.state["last_run"]["tweet_2nd"]["signature"] == "partial|b"
    assert sorted(item["id"] for item in gcs.state["pending"]) == sorted(
        ["먼저", "20261229T104014Z-tweet-partial", "20261229T104014Z-tweet_2nd-partial"])
    assert result.pending == 3
    send = FakeSender()                      # 다음 실행이 하나씩만 보낸다
    finish(gcs, ok_run(started_at=START + dt.timedelta(hours=3)), send)
    assert len(send.texts) == 3 and gcs.state["pending"] == []


def test_interleaved_runs_sending_the_same_stored_notice_leave_a_clean_state():
    gcs = FakeGcs(state_with(LAST_RUNS["정상"], [notice("a"), notice("b")]))
    send_a, send_b = FakeSender(), FakeSender()
    gcs.before_upload = [lambda: finish(gcs, partial_run("y", batch_type="tweet_2nd"), send_b)]
    result = finish(gcs, partial_run("x"), send_a)
    assert send_a.texts[:2] == send_b.texts[:2] == ["글 a", "글 b"]        # 두 번 가는 것은 막지 않는다
    assert result == ba.FinishResult(result="sent", notices=1, sent=3, pending=0, state="saved")
    assert gcs.state["pending"] == [] and sorted(gcs.state["last_run"]) == ["tweet", "tweet_2nd"]


def test_two_first_runs_together_keep_both_records():
    gcs = FakeGcs()
    gcs.before_upload = [lambda: finish(gcs, partial_run("y", batch_type="tweet_2nd"), FakeSender(fail_at=1))]
    result = finish(gcs, partial_run("x"), FakeSender(fail_at=1))
    assert [call[3]["if_generation_match"] for call in gcs.calls if call[0] == "write"] == [0, 0, 1]
    assert result.pending == 4 and sorted(gcs.state["last_run"]) == ["tweet", "tweet_2nd"]


def test_merge_applies_the_keeping_limits():
    gcs = FakeGcs(state_with(LAST_RUNS["정상"]))
    crowded = [notice("낡음", "2026-12-01T00:00:00Z")] + [notice(f"n{n}") for n in range(50)]
    gcs.before_upload = [lambda: gcs.put(state_with(LAST_RUNS["정상"], crowded))]
    result = finish(gcs, partial_run(), FakeSender(fail_at=1))
    ids = [item["id"] for item in gcs.state["pending"]]
    assert result.pending == len(ids) == 50
    assert (ids[0], ids[-1]) == ("n1", "20261229T104014Z-tweet-partial")


def test_merge_does_not_store_the_notice_that_was_just_sent():
    gcs = FakeGcs(state_with(LAST_RUNS["정상"]))
    gcs.before_upload = [lambda: gcs.put(state_with(LAST_RUNS["정상"], [notice("theirs")]))]
    result = finish(gcs, partial_run(), FakeSender())
    assert [item["id"] for item in gcs.state["pending"]] == ["theirs"]
    assert result == ba.FinishResult(result="stored", notices=1, sent=1, pending=1, state="saved")


def test_retry_after_a_conflict_uses_the_new_generation():
    gcs = FakeGcs(state_with(LAST_RUNS["정상"]))
    gcs.before_upload = [lambda: gcs.put(state_with())]
    finish(gcs, partial_run(), FakeSender())
    assert [call[3]["if_generation_match"] for call in gcs.calls if call[0] == "write"] == [7, 8]


def test_conflict_is_not_written_again_when_the_second_read_reaches_the_limit(caplog):
    clock, gcs = FakeClock(), FakeGcs(state_with(LAST_RUNS["정상"]))
    gcs.before_upload = [lambda: gcs.put(state_with())]
    result = ba.finish_batch_run(SlowStore(gcs, clock, read=30), partial_run(), send=FakeSender(), now=NOW, clock=clock)
    assert (result.result, result.state) == ("failed", "failed")
    assert (gcs.count("read"), gcs.count("write")) == (2, 1)
    assert any("60초" in warning for warning in warnings_of(caplog))


def test_delivery_limit_uses_the_given_clock(wired):
    waiting = [notice("a"), notice("b")]
    clock, gcs = FakeClock(), FakeGcs(state_with(LAST_RUNS["정상"], waiting))
    result = finish(gcs, ok_run(), FakeSender(clock=clock, seconds=20), clock=clock)
    assert result == ba.FinishResult(result="stored", notices=0, sent=1, pending=1, state="saved")
    assert [item["id"] for item in gcs.state["pending"]] == ["b"]

    # 감시기에 준 시계도 같은 자리까지 간다
    wired.gcs.put(state_with(LAST_RUNS["정상"], waiting))
    wired.send.clock, wired.send.seconds = FakeClock(), 20
    with ba.watch_batch("tweet", clock=wired.send.clock):
        pass
    assert wired.send.texts == ["글 a"]


# ------------------------------------------------------------------ 스레드

def test_batches_in_two_threads_do_not_mix(monkeypatch):
    monkeypatch.setenv("MATTERMOST_WEBHOOK_URL", WEBHOOK)
    gcs = {name: FakeGcs(state_with(LAST_RUNS["정상"])) for name in ("tweet", "tweet_2nd")}
    texts = {name: [] for name in gcs}
    monkeypatch.setattr(ba, "default_store", lambda: ba.AlertStateStore(gcs[threading.current_thread().name]))
    monkeypatch.setattr(ba, "make_sender", lambda url: texts[threading.current_thread().name].append)
    barrier = threading.Barrier(2, timeout=5)
    escaped = {}

    def batch(name, start, user, exc):
        try:
            with ba.watch_batch(name, now=lambda: start) as watch:
                barrier.wait()
                watch.collect_report = report([user])
                barrier.wait()
                watch.aborted(cr.ABORT_LOGIN, f"{user} 사유")
                barrier.wait()
                raise exc
        except RuntimeError as e:
            escaped[name] = e

    jobs = {"tweet": (START, "user_a", RuntimeError("A")), "tweet_2nd": (START + dt.timedelta(hours=1), "user_b", RuntimeError("B"))}
    threads = [threading.Thread(target=batch, name=name, args=(name, *job)) for name, job in jobs.items()]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(10)
    for name, (start, user, exc) in jobs.items():
        other = {"user_a": "user_b", "user_b": "user_a"}[user]
        [text] = texts[name]
        assert escaped[name] is exc
        assert text.startswith(f"#### ❌ 트윗 배치 실패: {name} ({'2026-12-29 19:40' if name == 'tweet' else '2026-12-29 20:40'} KST)")
        assert f"`{user} 사유`" in text and f"실패 1명(`{user}`)" in text and other not in text
        assert gcs[name].state["last_run"][name]["failed_users"] == [user]


# ------------------------------------------------------------------ 시각

@pytest.mark.parametrize("started, ended, title, started_text, created_text", [
    # KST 자정을 넘김 (UTC 날짜는 같다)
    ((2026, 12, 29, 14, 55, 0), (2026, 12, 29, 15, 5, 0), "2026-12-29 23:55 KST", "2026-12-29T14:55:00Z", "2026-12-29T15:05:00Z"),
    # UTC 자정을 넘김 (KST 는 아침)
    ((2026, 12, 29, 23, 58, 59), (2026, 12, 30, 0, 4, 1), "2026-12-30 08:58 KST", "2026-12-29T23:58:59Z", "2026-12-30T00:04:01Z"),
    # 해를 넘김
    ((2026, 12, 31, 15, 40, 0), (2026, 12, 31, 15, 47, 0), "2027-01-01 00:40 KST", "2026-12-31T15:40:00Z", "2026-12-31T15:47:00Z"),
])
def test_times_around_midnight(wired, started, ended, title, started_text, created_text):
    moments = iter([dt.datetime(*started, tzinfo=UTC), dt.datetime(*ended, tzinfo=UTC)])
    wired.send.fail_at = 1
    with ba.watch_batch("tweet", now=lambda: next(moments)) as watch:
        watch.collect_report = report(["a"])
    entry, [item] = wired.gcs.state["last_run"]["tweet"], wired.gcs.state["pending"]
    assert f"({title})\n" in item["text"]
    assert (entry["started_at"], entry["since"], item["created_at"]) == (started_text, started_text, created_text)
    assert item["id"].startswith(re.sub(r"[-:]", "", started_text))


def test_times_in_another_zone_are_written_in_utc():
    kst = dt.timezone(dt.timedelta(hours=9))
    run = partial_run(started_at=dt.datetime(2026, 12, 30, 0, 5, tzinfo=kst))
    entry, [item] = ba.record_run(state_with(), run, now=dt.datetime(2026, 12, 30, 0, 12, tzinfo=kst))
    assert (entry["started_at"], item["created_at"]) == ("2026-12-29T15:05:00Z", "2026-12-29T15:12:00Z")
    assert item["id"] == "20261229T150500Z-tweet-partial" and "(2026-12-30 00:05 KST)" in item["text"]


def test_notice_is_kept_for_exactly_seven_days_and_dropped_a_second_later():
    # 계획서의 "7일이 지난 것" 은 7일을 넘긴 것이다. 정확히 7일째는 아직 보낸다
    item = notice("a", "2026-12-22T10:47:31Z")
    assert ba.prune([item], NOW) == [item]
    assert ba.prune([item], NOW + dt.timedelta(seconds=1)) == []
    gcs, send = FakeGcs(state_with(LAST_RUNS["정상"], [item])), FakeSender()
    assert finish(gcs, ok_run(), send, now=NOW + dt.timedelta(seconds=1)) == ba.FinishResult("none", 0, 0, 0, "saved")
    assert send.calls == 0 and gcs.state["pending"] == []


# ------------------------------------------------------------------ 큰 입력과 문구의 빈틈

def test_ten_account_limit_is_the_same_in_every_place():
    for count, rest in ((10, None), (11, 1), (16, 6)):
        users = [f"name_{n:02d}" for n in range(count)]
        collected = report(users, targets=users, total_posts=0, partial=users)
        partial = text_of(ba.describe_run("tweet", START, report=collected))
        failed = text_of(failed_run(cr.ABORT_ALL_FAILED, collect_report=collected))
        listed = [re.findall(r"^  - `(\w+)`:", partial, re.M)]
        for text, mark in ((partial, "- 구간 일부만"), (failed, "- 구간 일부만"), (failed, "- 수집:")):
            [line] = [line for line in text.splitlines() if line.startswith(mark)]
            listed.append(re.findall(r"`(\w+)`", line))
        assert listed == [users[:10]] * 4
        for text, places in ((partial, 2), (failed, 2)):
            assert text.count("그 밖") == (places if rest else 0)
            assert text.count(f"그 밖 {rest}명") == (places if rest else 0)


def test_length_limits_of_the_reasons():
    for size, limit, make in (
            (120, 120, lambda text: ba.describe_run("tweet", START, report=report([("a", text)]))),
            (200, 200, lambda text: failed_run_with(text))):
        for extra in (0, 1):
            text = text_of(make("가" * (size + extra)))
            [longest] = [found for found in re.findall(r"`([^`]*)`", text) if "가" in found]
            assert len(longest) == limit and longest.endswith("…") == bool(extra)
    # 예외 사유는 클래스 이름까지 합쳐 200자
    exact = "ValueError: " + "나" * 188
    assert reason_span(ba.describe_run("tweet", START, exc=ValueError("나" * 188))) == exact
    assert len(reason_span(ba.describe_run("tweet", START, exc=ValueError("나" * 189)))) == 200


def failed_run_with(reason):
    return ba.describe_run("tweet", START, exc=SystemExit(1), aborted=(cr.ABORT_LOGIN, reason))


def test_very_long_account_name_is_limited():
    assert "가" * 120 not in text_of(partial_run("가" * 500))


def test_partial_failure_after_a_failure_tells_the_recovery_first_and_in_full():
    state = state_with(last_run("failed", "failed|login", streak=3, since="2026-12-29T10:40:14Z"))
    gcs, send = FakeGcs(state), FakeSender()
    finish(gcs, partial_run("a"), send)
    assert [text.splitlines()[0].split(":")[0] for text in send.texts] == ["#### ✅ 트윗 배치 복구", "#### ⚠️ 트윗 수집 일부 실패"]
    assert "- 실패가 3회 이어졌습니다 (처음 2026-12-29 19:40 KST, 사유 `쿠키 로그인 실패`)." in send.texts[0]


def test_failure_details_do_not_change_the_signature():
    # 같은 종류로 이어지는 실패는 사유 문장·보고가 달라도 한 번만 알린다
    made, state = replay(failed_run_with("첫 사유"), failed_run_with("다른 사유"),
                         failed_run(collect_report=report(["a"])))
    assert kinds(made) == ["failed"] and state["last_run"]["tweet"]["streak"] == 3
    made, _ = replay(ba.describe_run("tweet", START, exc=RuntimeError("하나")), ba.describe_run("tweet", START, exc=RuntimeError("둘")),
                     ba.describe_run("tweet", START, exc=ValueError("둘")))
    assert kinds(made) == ["failed", "failed"]


def test_summary_line_is_written_once_for_every_enabled_batch(wired, caplog):
    caplog.set_level(logging.INFO)
    run_watched(None, report())
    run_watched(RuntimeError("x"), report())
    wired.gcs.download_errors = [ServiceUnavailable("down")]
    run_watched(None, report(["a"]))
    lines = [record for record in caplog.records if "outcome=" in record.getMessage()]
    assert [record.levelno for record in lines] == [logging.INFO] * 3
    assert [record.getMessage() for record in lines] == [
        "[수집 알림] batch_type=tweet outcome=ok notices=0 sent=0 pending=0 state=unchanged",
        "[수집 알림] batch_type=tweet outcome=failed notices=1 sent=1 pending=0 state=saved",
        "[수집 알림] batch_type=tweet outcome=partial notices=1 sent=1 pending=0 state=failed"]


# ------------------------------------------------------------------ 독립 검증 뒤의 수정 (D1 ~ D3, S1, S2)

def test_abort_kind_kept_in_the_batch_run_is_cleaned_too():
    collected = report(abort=cr.CollectAbort(f"kind`{WEBHOOK}", f"사유\ud800 {WEBHOOK[:-3]}…)"))
    run = ba.describe_run("tweet", START, exc=cr.CollectAborted(collected), webhook_url=WEBHOOK)
    assert run.report.abort == cr.CollectAbort("kind'", "사유\\ud800 )") == cr.CollectAbort(run.abort_kind, run.reason)
    assert collected.abort.kind == f"kind`{WEBHOOK}"       # 받은 보고는 바꾸지 않는다


@pytest.mark.parametrize("place", BREAKABLE)
def test_system_exit_of_the_alert_is_logged_by_its_class_name_only(wired, monkeypatch, caplog, place):
    break_part(wired, monkeypatch, place, SystemExit(f"종료 {WEBHOOK}"))
    assert run_watched(None, report(["a"])) is None
    assert warnings_of(caplog) == ["[수집 알림] 처리 실패 (SystemExit)"]


def test_finish_does_not_raise_system_exit():
    result = finish(FakeGcs(state_with(LAST_RUNS["정상"])), partial_run(), FakeSender(fail_at=1, error=SystemExit(0)))
    assert result == ba.FinishResult(result="failed", notices=0, sent=0, pending=0, state="failed")


@pytest.mark.parametrize("place", BREAKABLE)
def test_keyboard_interrupt_during_the_alert_still_stops_the_process(wired, monkeypatch, place):
    error = KeyboardInterrupt()
    break_part(wired, monkeypatch, place, error)
    assert run_watched(None, report(["a"])) is error


@pytest.mark.parametrize("message, expected", [
    (f"키 {TOKEN} 오류", "키 오류"),
    (f"키 {TOKEN.lower()} 오류", "키 오류"),
    (f"Max retries exceeded with url: /hooks/{TOKEN}", "Max retries exceeded with url: /hooks/"),
    (f"Max retries exceeded with url: /hooks/{TOKEN}?a=1 (끝)", "Max retries exceeded with url: /hooks/?a=1 (끝)"),
    (f"127.0.0.1:18065/hooks/{TOKEN} 접속 실패", "127.0.0.1:18065/hooks/ 접속 실패"),
    (f"https://other.example/{TOKEN}/x", "https://other.example//x"),
    (f"({WEBHOOK.upper()})", "()"),
    (f"({WEBHOOK[:-3]}…)", "()"),
    (f"({WEBHOOK[:-3].upper()}…)", "()"),
])
def test_webhook_token_and_other_forms_of_the_url_are_removed(message, expected):
    collected = report([(message, message)], partial=[message], collector=message)
    run = ba.describe_run("tweet", START, report=collected, exc=SystemExit(1), aborted=(message, message), webhook_url=WEBHOOK)
    assert (run.reason, run.abort_kind, run.report.collector) == (expected, expected, expected)
    assert run.report.failed == [cr.AccountFailure(expected, expected)]
    assert TOKEN.lower() not in repr(run).lower()


@pytest.mark.parametrize("url, message, expected", [
    # 토큰이 8자 미만이면 흔한 낱말일 수 있어 주소 전체만 지운다
    ("http://127.0.0.1:18065/hooks/timeout", "timeout: http://127.0.0.1:18065/hooks/timeout", "timeout:"),
    ("http://127.0.0.1:18065/hooks/timeouts", "timeouts: http://127.0.0.1:18065/hooks/timeouts", ":"),
    ("http://127.0.0.1:18065/hooks/timeouts/?a=1", "timeouts 실패", "실패"),
    # 경로가 없으면 토큰도 없다 (서버 이름을 토큰으로 보지 않는다)
    ("https://chat.example.com", "chat.example.com 접속 실패", "chat.example.com 접속 실패"),
    ("https://chat.example.com/", "chat.example.com 접속 실패", "chat.example.com 접속 실패"),
    # 정규식 기호가 든 주소도 글자 그대로 다룬다
    ("http://127.0.0.1:18065/hooks/a.c(d+e)*", "abc a.c(d+e)* 끝", "abc 끝"),
])
def test_only_a_long_last_path_part_counts_as_the_token(url, message, expected):
    run = ba.describe_run("tweet", START, exc=SystemExit(1), aborted=(cr.ABORT_LOGIN, message), webhook_url=url)
    assert run.reason == expected


@pytest.mark.parametrize("change", [
    {"streak": True}, {"streak": False}, {"streak": 0}, {"streak": -3},
    {"since": "9999-12-31T23:59:59Z"}, {"since": "0001-01-01T00:00:00+09:00"},
])
def test_unusable_failure_record_is_replaced_without_an_odd_recovery(change):
    entry = {**LAST_FAILED, **change}
    for run, expected in ((ok_run(), []), (partial_run("a"), ["partial"]), (failed_run(), ["failed"])):
        gcs, send = FakeGcs(state_with(entry)), FakeSender()
        result = finish(gcs, run, send)
        assert (result.result, result.notices, result.state) == ("sent" if expected else "none", len(expected), "saved")
        assert not any("복구" in text for text in send.texts)
        saved = gcs.state["last_run"]["tweet"]
        assert (saved["status"], saved["streak"], saved["since"]) == (
            (run.outcome, 1, "2026-12-29T10:40:14Z") if expected else ("ok", 0, None))
        assert finish(gcs, ok_run(), send).result == ("sent" if run.outcome == "failed" else "none")      # 다음 실행은 평소대로 돈다


@pytest.mark.parametrize("value", [True, False, 0, -1])
def test_odd_account_streaks_start_over(value):
    entry = last_run("partial", "partial|a", failed_users=["a"], user_streaks={"a": value})
    entry, [item] = ba.record_run(state_with(entry), partial_run("a"), now=NOW)
    assert "회 연속" not in item["text"]
    assert entry["user_streaks"] == {"a": 1} and entry["user_streaks"]["a"] is not True


def test_pending_items_with_extreme_times_do_not_break_the_run():
    far, old = notice("먼 미래", "9999-12-31T23:59:59-12:00"), notice("먼 과거", "0001-01-01T00:00:00+09:00")
    gcs, send = FakeGcs(state_with(LAST_RUNS["정상"], [far, old, notice("a")])), FakeSender()
    # 충돌 뒤 합치며 정렬하는 길까지 지난다. 먼 과거의 것만 7일이 지나 버린다
    gcs.before_upload = [lambda: gcs.put(state_with(LAST_RUNS["정상"], [far, old, notice("b")]))]
    result = finish(gcs, partial_run(), FakeSender(fail_at=1))
    assert (result.result, result.state) == ("stored", "saved")
    assert [item["id"] for item in gcs.state["pending"]] == ["b", "20261229T104014Z-tweet-partial", "먼 미래"]
    assert finish(gcs, ok_run(), send) == ba.FinishResult(result="sent", notices=0, sent=3, pending=0, state="saved")


# ------------------------------------------------------------------ 재검증에서 더한 테스트 (D1 ~ D3, S1, S2 의 조합)

@pytest.mark.parametrize("message, expected", [
    # 온전한 주소·대소문자가 다른 주소·잘린 주소·토큰 단독이 한 문구에 여러 번
    (f"가 {WEBHOOK} 나 {WEBHOOK.upper()} 다 {WEBHOOK[:-3].upper()}… 라 {TOKEN.lower()} 마", "가 나 다 라 마"),
    (f"{WEBHOOK},{WEBHOOK}", ","),
    (f"{TOKEN}{TOKEN.lower()}", ""),
    (f"['{WEBHOOK}', '{WEBHOOK[:-1]}…', '{TOKEN}']", "['', '', '']"),
    # 잘린 사유를 감싼 문구가 다시 잘려 … 가 둘
    (f"({WEBHOOK[:-3]}…) 뒤 ({WEBHOOK[:-3]}…)…", "() 뒤 ()…"),
    # 다른 주소의 경로나 다른 낱말에 토큰이 붙어 있어도 토큰만 지운다
    (f"x{TOKEN}y my_{TOKEN}_key", "xy my__key"),
    (f"https://x.com/a/{TOKEN}?t=1 {WEBHOOK}", "https://x.com/a/"),
    # 토큰의 일부만 같은 낱말과 다른 주소는 그대로 둔다
    ("SECRET TOKEN SECRET_TOKEN https://127.0.0.1:18065/hooks/", "SECRET TOKEN SECRET_TOKEN https://127.0.0.1:18065/hooks/"),
    ("https://x.com/긴경로… 뒤", "https://x.com/긴경로… 뒤"),
])
def test_mixed_forms_of_the_webhook_url_in_one_text(message, expected):
    run = ba.describe_run("tweet", START, exc=SystemExit(1), aborted=(cr.ABORT_LOGIN, message), webhook_url=WEBHOOK)
    assert run.reason == expected


@pytest.mark.parametrize("message", [
    f"{WEBHOOK[:-3]}…,{WEBHOOK[:-3]}…",
    f"['{WEBHOOK[:-3]}…','{WEBHOOK[:-3]}…']",
    f"https://x.com/a,{WEBHOOK[:-3]}…",
])
def test_cut_webhook_url_right_after_another_url_is_removed(message):
    # 주소 두 개가 공백 없이 이어지면 주소 하나로 읽어 뒤의 잘린 웹훅 주소를 놓치지 않아야 한다
    run = ba.describe_run("tweet", START, exc=RuntimeError(message), webhook_url=WEBHOOK)
    assert SECRET_HEAD not in run.reason


@pytest.mark.parametrize("message, expected", [
    (f"https://x.com/a,{WEBHOOK[:-3]}… 뒤", "https://x.com/a, 뒤"),
    (f"https://x.com/a{WEBHOOK[:-3].upper()}…,HTTPS://x.com/b", "https://x.com/a,HTTPS://x.com/b"),
    (f"{WEBHOOK[:-3]}…,https://x.com/긴경로…", ",https://x.com/긴경로…"),
    # ? 뒤에 있는 주소도 ? 뒤와 함께 지운다
    ("https://x.com/a?u=https://b.c/d 뒤", "https://x.com/a 뒤"),
    (f"https://x.com/a?u={WEBHOOK[:-3]}…,https://b.c/d 뒤", "https://x.com/a 뒤"),
    (f"https://x.com/a,https://b.c/d?t=1,{WEBHOOK}", "https://x.com/a,https://b.c/d"),
])
def test_urls_without_a_space_between_them_are_cleaned_one_by_one(message, expected):
    run = ba.describe_run("tweet", START, exc=SystemExit(1), aborted=(cr.ABORT_LOGIN, message), webhook_url=WEBHOOK)
    assert run.reason == expected


@pytest.mark.parametrize("scheme", ["http", "https"])
@pytest.mark.parametrize("message, expected", [
    # 주소가 셋 이상 이어져도 하나씩 본다. 온전한 것, 대소문자가 다른 것, 잘린 것이 섞여 있다
    ("https://x.com/a,https://b.c/d,{cut}… 뒤", "https://x.com/a,https://b.c/d, 뒤"),
    ("https://x.com/a{hook}http://b.c/d{cut}…'{cut}…'{HOOK}", "https://x.com/ahttp://b.c/d''"),
    ("['{cut}…','{HOOK}','https://x.com/a','{CUT}…','{hook}']", "['','','https://x.com/a','','']"),
    ("({cut}…)(HTTPS://x.com/a)({HOOK})(http://b.c/긴경로…)({CUT}…)", "()(HTTPS://x.com/a)()(http://b.c/긴경로…)()"),
    # ? 뒤에 있는 웹훅 주소
    ("https://x.com/a?u={hook} 뒤", "https://x.com/a 뒤"),
    ("https://x.com/a,{cut}…,https://b.c/d?u={HOOK},{CUT}… 뒤", "https://x.com/a,,https://b.c/d 뒤"),
])
def test_three_or_more_joined_urls_lose_only_the_webhook(scheme, message, expected):
    url = WEBHOOK.replace("http", scheme)
    message = message.format(hook=url, HOOK=url.upper(), cut=url[:-3], CUT=url[:-3].upper())
    assert SECRET_HEAD.lower() in message.lower()
    run = ba.describe_run("tweet", START, exc=SystemExit(1), aborted=(cr.ABORT_LOGIN, message), webhook_url=url)
    assert run.reason == expected


@pytest.mark.parametrize("url", ["https://chat.example.com", "https://chat.example.com/", "https://chat.example.com//",
                                 "https://chat.example.com:18065/hooks/", "https://chat.example.com/?token=abcdefghij",
                                 "chat.example.com", "https://"])
def test_webhook_setting_without_a_token_removes_nothing_else(url):
    message = "chat.example.com 의 hooks 에서 abcdefghij 오류 (18065) / 끝"
    run = ba.describe_run("tweet", START, exc=SystemExit(1), aborted=(cr.ABORT_LOGIN, message), webhook_url=url)
    assert run.reason == (message if url != "chat.example.com" else message.replace(url, "").strip())


def test_webhook_url_that_is_not_a_valid_pattern_is_removed():
    url = "http://127.0.0.1:18065/hooks/a[b(c+d\\1"
    message = f"앞 {url} 가 {url.upper()} 나 a[b(c+d\\1 다 {url[:-2]}…) 끝"
    run = ba.describe_run("tweet", START, exc=SystemExit(1), aborted=(cr.ABORT_LOGIN, message), webhook_url=url)
    assert run.reason == "앞 가 나 다 ) 끝"


@pytest.mark.parametrize("batch_error", [None, RuntimeError("배치 예외")])
@pytest.mark.parametrize("place", BREAKABLE)
def test_stored_notices_survive_a_system_exit_of_the_alert(wired, monkeypatch, caplog, place, batch_error):
    wired.gcs.put(state_with(LAST_RUNS["정상"], [notice("a"), notice("b")]))
    before = wired.gcs.content
    with monkeypatch.context() as broken:
        break_part(wired, broken, place, SystemExit(0))
        assert run_watched(batch_error, report(["x"])) is batch_error
    assert warnings_of(caplog) == ["[수집 알림] 처리 실패 (SystemExit)"]
    assert wired.gcs.content == before                # 읽은 그대로 남는다

    wired.send.fail_at, wired.send.texts = None, []
    assert run_watched(None, report()) is None        # 다음 실행이 보관분을 보낸다
    assert wired.send.texts == ["글 a", "글 b"] and wired.gcs.state["pending"] == []


def test_abort_reason_of_the_report_keeps_two_hundred_characters():
    reason = "가" * 200
    run = ba.describe_run("tweet", START, exc=cr.CollectAborted(report(abort=cr.CollectAbort(cr.ABORT_LOGIN, reason))),
                          webhook_url=WEBHOOK)
    assert run.reason == run.report.abort.reason == reason


def test_reading_time_of_since_accepts_the_edges_that_can_be_shown():
    for since, shown in (("9999-12-31T14:59:59Z", "9999-12-31 23:59 KST"), ("2026-12-29T19:40:14+09:00", "2026-12-29 19:40 KST")):
        _, [recovered] = ba.record_run(state_with({**LAST_FAILED, "since": since}), ok_run(), now=NOW)
        assert f"(처음 {shown}, " in recovered["text"]
