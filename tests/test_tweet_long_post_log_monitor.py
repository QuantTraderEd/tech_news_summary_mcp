import os
import re
import sys
import site
import gzip
import json
import fcntl
import shutil
import logging
import subprocess
import datetime as dt

import pytest

src_path = os.path.dirname(__file__)
pjt_home_path = os.path.abspath(os.path.join(src_path, os.pardir))
site.addsitedir(pjt_home_path)

from src.services import tweet_long_post_log_monitor as mon

UTC = dt.timezone.utc
SECRET_PROJECT = "my-secret-project-123"
SERVICE = "tech-news-summarize"
WRAPPER = os.path.join(pjt_home_path, "scripts", "run_tweet_long_post_log_monitor.sh")


# ============================================================
# 테스트 도우미
# ============================================================

def at(text: str) -> dt.datetime:
    """'2026-12-10 22:40:00' (UTC) -> datetime"""
    return dt.datetime.fromisoformat(text).replace(tzinfo=UTC)


def day(ymd: str) -> dt.date:
    return dt.datetime.strptime(ymd, "%Y%m%d").date()


def url(user: str, number) -> str:
    return f"https://x.com/{user}/status/{number}"


class Logs:
    """운영 로그와 같은 모양의 줄을 만든다 (앞의 시각·파일명·행 번호는 배포마다 달라지므로 행 번호를 일부러 바꾼다)"""

    def __init__(self):
        self.rows = []

    def add(self, when, text, instance="i1", level="INFO", source="tweet_scrapper_post.py"):
        number = len(self.rows)
        self.rows.append({
            "timestamp": when.isoformat().replace("+00:00", "Z"),
            "text": f"{when:%Y-%m-%d %H:%M:%S} [{level}] {source} {100 + number % 900}: {text}",
            "instance": instance,
            "revision": "tech-news-summarize-00100-abc",
            "insert_id": f"id{number:06d}",
        })
        return self

    def task(self, when, batch_type, instance="i1"):
        return self.add(when, f"Worker received task for batch_type: {batch_type} with params: {{'key': 'value'}}",
                        instance, source="main.py")

    def driver(self, when, instance="i1"):
        return self.add(when, "웹 드라이버를 설정합니다...", instance)

    def profile(self, when, user, instance="i1"):
        return self.add(when, f"[{user}] 님의 프로필 페이지를 엽니다...", instance)

    def long(self, when, post_url, instance="i1"):
        return self.add(when, f" -> 긴 글을 발견했습니다. 전체 텍스트를 가져옵니다: {post_url}", instance)

    def warn_timeout(self, when, instance="i1"):
        return self.add(when, "full_text_element is timeout!! ==>", instance, "WARNING")

    def checkup(self, when, post_url, instance="i1"):
        return self.add(when, f"plz checkup post: {post_url} | 2026-12-01T18:49:19.000Z", instance, "WARNING")

    def timeout(self, when, post_url, instance="i1"):
        self.warn_timeout(when, instance)
        return self.checkup(when + dt.timedelta(microseconds=50), post_url, instance)

    def result(self, when, instance="i1"):
        return self.add(when, "수집 결과: 대상 16명, 성공 16명, 실패 0명 (실패한 사용자: 없음), 게시글 합계 28건", instance)

    def account_failure(self, when, user, message="Message: ", instance="i1"):
        return self.add(when, f"[{user}] 님의 게시글 수집 중 오류가 발생해 건너뜁니다. (연속 실패 1/3): {message}",
                        instance, "ERROR")

    def done(self, when, batch_type, elapsed, instance="i1"):
        return self.add(when, f"[배치 종료] batch_type={batch_type} status=completed elapsed={elapsed}s", instance,
                        source="main.py")

    def failed(self, when, batch_type, instance="i1"):
        return self.add(when, f"[배치 실패] batch_type={batch_type} elapsed=12.3s error=SystemExit: 1", instance,
                        "ERROR", "main.py")

    def batch(self, start, batch_type, accounts, instance="i1", result=300.0):
        """
        배치 하나를 통째로 넣는다. accounts: [(계정, 프로필 여는 초, [(긴 글 여는 초, url, 시간 초과까지의 초 또는 None)])]
        """
        def after(seconds):
            return start + dt.timedelta(seconds=seconds)

        self.task(after(-1), batch_type, instance)
        self.driver(start, instance)
        for user, opened, posts in accounts:
            self.profile(after(opened), user, instance)
            for offset, post_url, wait in posts:
                self.long(after(offset), post_url, instance)
                if wait is not None:
                    self.timeout(after(offset + wait), post_url, instance)
        if result is not None:
            self.result(after(result), instance)
        return self


def find(rows, **conditions):
    """목록에서 조건에 맞는 항목 하나"""
    matched = [row for row in rows if all(row[key] == value for key, value in conditions.items())]
    assert len(matched) == 1, f"{conditions} -> {len(matched)}개: {rows}"
    return matched[0]


def counts(row):
    return row["attempts"], row["timeouts"], row["rate_pct"]


def to_gcloud(rows) -> list:
    """Logs 의 줄을 gcloud logging read --format=json 항목 모양으로 바꾼다 (프로젝트 ID 가 여러 자리에 들어 있다)"""
    return [{
        "insertId": row["insert_id"],
        "labels": {"instanceId": row["instance"]},
        "logName": f"projects/{SECRET_PROJECT}/logs/run.googleapis.com%2Fstdout",
        "receiveTimestamp": row["timestamp"],
        "resource": {"type": "cloud_run_revision",
                     "labels": {"project_id": SECRET_PROJECT, "service_name": SERVICE, "location": "asia-northeast3",
                                "configuration_name": SERVICE, "revision_name": row["revision"]}},
        "textPayload": row["text"],
        "timestamp": row["timestamp"],
    } for row in rows]


class FakeGcloud:
    """subprocess.run 대역. 필터의 일자에 맞는 줄만 돌려주고 부른 명령을 기록한다"""

    def __init__(self, rows=(), fail_on=None, stderr="ERROR: (gcloud.logging.read) PERMISSION_DENIED"):
        self.rows = list(rows)
        self.fail_on = fail_on
        self.stderr = stderr
        self.commands = []
        self.kwargs = []

    def __call__(self, command, **kwargs):
        self.commands.append(command)
        self.kwargs.append(kwargs)
        wanted = command[3].split('timestamp>="')[1][:10]
        if self.fail_on == wanted:
            return subprocess.CompletedProcess(command, 1, stdout="", stderr=self.stderr)
        limit = int(next(arg for arg in command if arg.startswith("--limit=")).split("=")[1])
        rows = [row for row in self.rows if row["timestamp"].startswith(wanted)][:limit]
        return subprocess.CompletedProcess(command, 0, stdout=json.dumps(to_gcloud(rows)), stderr="")

    @property
    def days(self):
        return [command[3].split('timestamp>="')[1][:10].replace("-", "") for command in self.commands]


@pytest.fixture(autouse=True)
def _no_real_gcloud(monkeypatch):
    """대역을 넣지 않은 테스트가 실제 gcloud 를 부르지 못하게 한다 (conftest 의 소켓 차단은 자식 프로세스에 걸리지 않는다)"""
    def refuse(*args, **kwargs):
        raise AssertionError("테스트에서 실제 gcloud 를 부르려 했습니다")
    monkeypatch.setattr(mon, "run_subprocess", refuse)
    monkeypatch.setattr(mon, "find_gcloud", lambda: "/fake/gcloud")


NOW = at("2026-12-12 03:00:00")


def write_cache(work_dir, ymd, rows=(), complete=True, fetched_at="2026-12-12T02:00:00Z", **extra):
    path = mon.cache_path(str(work_dir), day(ymd))
    mon.write_cache(path, {"ymd": ymd, "fetched_at": fetched_at, "complete": complete, "lines": list(rows), **extra})
    return path


def read_bytes(path) -> bytes:
    with open(path, "rb") as f:
        return f.read()


def by_time(rows) -> list:
    """캐시에 저장되는 순서 (시각순, 같은 시각은 원래 순서)"""
    return sorted(rows, key=lambda row: dt.datetime.fromisoformat(row["timestamp"]))


def run_main(work_dir, *args, gcloud=None, now=NOW, sleeps=None):
    return mon.main([*args, "--work-dir", str(work_dir)], run_command=gcloud, now_fn=lambda: now,
                    sleep=(sleeps.append if sleeps is not None else lambda seconds: None))


# ============================================================
# 배치 재구성
# ============================================================

def two_instance_logs() -> Logs:
    """같은 시간에 도는 1차·2차 배치 (인스턴스 2개의 줄이 시각순으로 섞인다)"""
    logs = Logs()
    logs.batch(at("2026-12-10 22:40:00"), "tweet", [
        ("alpha", 10, [(20, url("alpha", 1), None)]),
        ("beta", 40, [(60, url("beta", 2), 16.0), (80, url("beta", 3), None)]),
    ], instance="i1", result=300)
    logs.batch(at("2026-12-10 22:40:30"), "tweet_2nd", [
        ("xray", 15, [(32, url("xray", 9), None)]),
        ("yankee", 40, [(47, url("yankee", 8), None)]),
    ], instance="i2", result=200)
    return logs


def test_batches_are_rebuilt_per_instance_when_lines_are_interleaved():
    report = mon.analyze(two_instance_logs().rows)

    assert report["summary"]["batches"] == {"tweet": 1, "tweet_2nd": 1}
    assert report["summary"]["attempts"] == 5
    assert report["summary"]["timeouts"] == 1
    assert report["summary"]["rate_pct"] == 20.0
    accounts = [(row["batch_type"], row["account"], row["order"], *counts(row)) for row in report["by_account"]]
    assert accounts == [
        ("tweet", "alpha", 1, 1, 0, 0.0),
        ("tweet", "beta", 2, 2, 1, 50.0),
        ("tweet_2nd", "xray", 1, 1, 0, 0.0),
        ("tweet_2nd", "yankee", 2, 1, 0, 0.0),
    ]


def test_input_order_does_not_matter_and_duplicates_are_removed():
    rows = two_instance_logs().rows
    expected = mon.analyze(rows)
    shuffled = list(reversed(rows)) + rows[:7]
    assert mon.analyze(shuffled) == expected


def test_mixed_timestamp_precision_is_sorted_by_time():
    """밀리초·마이크로초 표기가 섞이면 문자열 순서와 시각 순서가 다르다 ('…14.867Z' 가 '…14.867243Z' 보다 앞)"""
    logs = Logs()
    logs.task(at("2026-12-10 22:39:59"), "tweet").driver(at("2026-12-10 22:40:00")).profile(at("2026-12-10 22:40:01"), "alpha")
    logs.long(at("2026-12-10 22:40:14.867243"), url("alpha", 2))
    logs.long(at("2026-12-10 22:40:14.867000"), url("alpha", 1))
    logs.rows[-1]["timestamp"] = "2026-12-10T22:40:14.867Z"
    logs.timeout(at("2026-12-10 22:40:20"), url("alpha", 1))
    assert mon.analyze(logs.rows)["timeouts"][0]["ordinal"] == 1


def test_two_batches_on_one_instance_are_separated_by_driver_line():
    logs = Logs()
    logs.batch(at("2026-12-10 22:40:00"), "tweet", [("alpha", 5, [(10, url("alpha", 1), None)])], result=60)
    logs.batch(at("2026-12-11 02:40:00"), "tweet_2nd", [("xray", 5, [(10, url("xray", 2), 16.0)])], result=60)
    report = mon.analyze(logs.rows)
    assert report["summary"]["batches"] == {"tweet": 1, "tweet_2nd": 1}
    item = report["timeouts"][0]
    assert (item["batch_type"], item["account"], item["account_order"], item["ordinal"], item["batch_attempts"]) == \
        ("tweet_2nd", "xray", 1, 1, 1)


def test_lines_before_a_batch_start_are_counted_as_unassigned():
    logs = Logs()
    logs.profile(at("2026-12-10 22:30:00"), "alpha").long(at("2026-12-10 22:30:10"), url("alpha", 1))
    logs.result(at("2026-12-10 22:31:00"))
    logs.batch(at("2026-12-10 22:40:00"), "tweet", [("alpha", 5, [(10, url("alpha", 1), None)])], instance="i2")
    summary = mon.analyze(logs.rows)["summary"]
    assert summary["unassigned_lines"] == 3
    assert summary["attempts"] == 1


def test_batch_without_task_line_is_unknown_type_and_not_in_distributions():
    logs = Logs()
    logs.driver(at("2026-12-10 22:40:00")).profile(at("2026-12-10 22:40:05"), "alpha")
    logs.long(at("2026-12-10 22:40:10"), url("alpha", 1))
    report = mon.analyze(logs.rows)
    assert report["summary"]["batches"] == {mon.UNKNOWN_BATCH_TYPE: 1}
    assert report["summary"]["attempts"] == 1
    assert report["by_account"] == []


def test_other_batch_types_count_in_totals_but_not_in_distributions():
    logs = Logs()
    logs.batch(at("2026-12-10 22:40:00"), "tweet", [("alpha", 5, [(10, url("alpha", 1), None)])])
    logs.batch(at("2026-12-11 00:10:00"), "tweet_single_user", [("beta", 5, [(10, url("beta", 2), 16.0)])], instance="i2")
    report = mon.analyze(logs.rows)
    assert report["summary"]["batches"] == {"tweet": 1, "tweet_single_user": 1}
    assert (report["summary"]["attempts"], report["summary"]["regular_attempts"]) == (2, 1)
    assert report["summary"]["timeouts"] == 1
    assert len(report["timeouts"]) == 1
    assert [row["account"] for row in report["by_account"]] == ["alpha"]
    assert sum(row["attempts"] for row in report["by_ordinal"]) == 1
    assert report["timeouts_per_batch"] == [{"timeouts": 0, "batches": 1}]


# ============================================================
# 시간 초과를 시도에 붙이기
# ============================================================

def test_same_url_timing_out_twice_is_counted_twice():
    post = url("beta", 2)
    logs = Logs()
    logs.batch(at("2026-12-10 22:40:00"), "tweet", [("beta", 5, [(10, post, 16.0)])])
    logs.batch(at("2026-12-11 04:40:00"), "tweet", [("beta", 5, [(10, post, 15.8)])], instance="i2")
    report = mon.analyze(logs.rows)
    summary = report["summary"]
    assert (summary["attempts"], summary["timeouts"], summary["timeout_urls"], summary["repeated_timeout_urls"]) == (2, 2, 1, 1)
    assert [(item["attempts_before"], item["attempts_after"], item["wait_seconds"]) for item in report["timeouts"]] == \
        [(0, 1, 16.0), (1, 0, 15.8)]
    assert {item["classification"] for item in report["timeouts"]} == {mon.CLASS_NEVER_READ}
    assert report["not_reread_urls"] == [post]


def test_same_url_twice_in_one_batch_attaches_to_the_nearest_attempt():
    post = url("beta", 2)
    logs = Logs()
    logs.batch(at("2026-12-10 22:40:00"), "tweet", [("beta", 5, [(10, post, None), (20, post, 16.0)])])
    item = mon.analyze(logs.rows)["timeouts"][0]
    assert (item["ordinal"], item["wait_seconds"]) == (2, 16.0)


@pytest.mark.parametrize("wait, attached", [(0.0, 1), (16.0, 1), (30.0, 1), (30.5, 0)])
def test_timeout_is_attached_only_within_30_seconds(wait, attached):
    logs = Logs()
    logs.batch(at("2026-12-10 22:40:00"), "tweet", [("beta", 5, [(10, url("beta", 2), wait)])])
    summary = mon.analyze(logs.rows)["summary"]
    assert (summary["timeouts"], summary["unattached_timeouts"]) == (attached, 1 - attached)


def test_timeout_is_not_attached_to_the_same_url_on_another_instance():
    post = url("beta", 2)
    logs = Logs()
    logs.batch(at("2026-12-10 22:40:00"), "tweet", [("beta", 5, [(10, post, None)])], instance="i1")
    logs.batch(at("2026-12-10 22:40:01"), "tweet", [("beta", 5, [])], instance="i2")
    logs.timeout(at("2026-12-10 22:40:26"), post, instance="i2")
    report = mon.analyze(logs.rows)
    assert (report["summary"]["timeouts"], report["summary"]["unattached_timeouts"]) == (0, 1)
    assert report["unattached_timeouts"][0]["url"] == post


def test_checkup_of_another_instance_between_the_two_lines_is_not_taken():
    logs = Logs()
    logs.batch(at("2026-12-10 22:40:00"), "tweet", [("beta", 5, [(10, url("beta", 2), None)])], instance="i1", result=None)
    logs.warn_timeout(at("2026-12-10 22:40:26"), "i1")
    logs.checkup(at("2026-12-10 22:40:26.000010"), url("xray", 7), "i2")
    logs.checkup(at("2026-12-10 22:40:26.000020"), url("beta", 2), "i1")
    report = mon.analyze(logs.rows)
    assert report["timeouts"][0]["url"] == url("beta", 2)
    assert (report["summary"]["find_element_lines"], report["summary"]["find_element_urls"]) == (1, 1)


def test_timeout_without_checkup_line_is_unattached_and_does_not_steal_the_next_one():
    logs = Logs()
    logs.batch(at("2026-12-10 22:40:00"), "tweet", [("beta", 5, [(10, url("beta", 2), None)])], result=None)
    logs.warn_timeout(at("2026-12-10 22:40:26"))
    logs.long(at("2026-12-10 22:40:27"), url("beta", 3))
    logs.timeout(at("2026-12-10 22:40:43"), url("beta", 3))
    report = mon.analyze(logs.rows)
    assert (report["summary"]["timeouts"], report["summary"]["unattached_timeouts"]) == (1, 1)
    assert report["timeouts"][0]["url"] == url("beta", 3)
    assert report["unattached_timeouts"][0]["url"] is None
    assert report["summary"]["find_element_lines"] == 0


def test_find_element_failures_are_separated_from_timeouts():
    logs = Logs()
    logs.batch(at("2026-12-10 22:40:00"), "tweet", [("beta", 5, [(10, url("beta", 2), 16.0)])], result=None)
    for seconds, number in ((40, 5), (50, 5), (60, 6)):
        logs.checkup(at("2026-12-10 22:40:00") + dt.timedelta(seconds=seconds), url("beta", number))
    summary = mon.analyze(logs.rows)["summary"]
    assert summary["timeouts"] == 1
    assert (summary["find_element_lines"], summary["find_element_urls"]) == (3, 2)


# ============================================================
# 분포 표
# ============================================================

def test_ordinal_table_values():
    """긴 글 37건을 한 배치에서 열고 6·10·11·36·37번째가 시간 초과"""
    posts = [(10 + i * 2, url("beta", i), 1.0 if i in (6, 10, 11, 36, 37) else None) for i in range(1, 38)]
    logs = Logs().batch(at("2026-12-10 22:40:00"), "tweet", [("beta", 5, posts)])
    table = mon.analyze(logs.rows)["by_ordinal"]
    assert [(row["label"], *counts(row)) for row in table] == [
        ("1~5번째", 5, 0, 0.0),
        ("6~10번째", 5, 2, 40.0),
        ("11~15번째", 5, 1, 20.0),
        ("16~20번째", 5, 0, 0.0),
        ("21~25번째", 5, 0, 0.0),
        ("26~30번째", 5, 0, 0.0),
        ("31~35번째", 5, 0, 0.0),
        ("36번째 이상", 2, 2, 100.0),
    ]


def test_elapsed_minute_table_values():
    posts = [(59.9, url("beta", 1), None), (60, url("beta", 2), 16.0), (539, url("beta", 3), None),
             (540, url("beta", 4), None), (900, url("beta", 5), 16.0)]
    logs = Logs().batch(at("2026-12-10 22:40:00"), "tweet", [("beta", 5, posts)], result=1000)
    table = mon.analyze(logs.rows)["by_elapsed_minute"]
    assert [row["label"] for row in table] == [f"{i}분대" for i in range(9)] + ["9분대 이상"]
    assert [counts(row) for row in table if row["attempts"]] == [(1, 0, 0.0), (1, 1, 100.0), (1, 0, 0.0), (2, 1, 50.0)]
    assert counts(table[2]) == (0, 0, None)


def test_account_order_by_ordinal_table_values():
    """계정 11개. 1~9번째 계정이 긴 글 11건을 열고 10번째가 1건, 11번째가 1건(시간 초과)"""
    accounts = [(f"u{i}", i, []) for i in range(1, 9)]
    accounts.append(("u9", 9, [(10 + i, url("u9", i), None) for i in range(1, 9)]))          # 순번 1~8
    accounts.append(("u10", 30, [(31, url("u10", 1), None), (32, url("u10", 2), None),       # 순번 9~11
                                 (33, url("u10", 3), 16.0)]))
    accounts.append(("u11", 60, [(61, url("u11", 1), 16.0)]))                                # 순번 12
    logs = Logs().batch(at("2026-12-10 22:40:00"), "tweet", accounts)
    second = [(f"v{i}", i, [(10 + i, url("v", i), None)] if i == 1 else []) for i in range(1, 3)]
    second[0] = ("v1", 1, [(10 + i, url("v1", i), None) for i in range(1, 13)])              # 순번 1~12, 1번째 계정
    logs.batch(at("2026-12-11 02:40:00"), "tweet_2nd", second, instance="i2")
    table = mon.analyze(logs.rows)["by_account_order_and_ordinal"]
    assert [(row["account_order"], row["ordinal"], *counts(row)) for row in table] == [
        ("1~9번째 계정", "10번째까지", 18, 0, 0.0),
        ("1~9번째 계정", "11번째 이후", 2, 0, 0.0),
        ("10번째 이후 계정", "10번째까지", 2, 0, 0.0),
        ("10번째 이후 계정", "11번째 이후", 2, 2, 100.0),
    ]


def test_start_time_table_uses_kst_ten_minute_buckets():
    logs = Logs()
    logs.batch(at("2026-12-10 22:40:16"), "tweet", [("a", 5, [(10, url("a", 1), 16.0)])], instance="i1")
    logs.batch(at("2026-12-11 22:49:59"), "tweet", [("a", 5, [(10, url("a", 2), None)])], instance="i2")
    logs.batch(at("2026-12-11 02:40:00"), "tweet_2nd", [("x", 5, [(10, url("x", 1), None)])], instance="i3")
    table = mon.analyze(logs.rows)["by_start_time"]
    assert [(row["batch_type"], row["start_time"], *counts(row)) for row in table] == [
        ("tweet", "07:40", 2, 1, 50.0),
        ("tweet_2nd", "11:40", 1, 0, 0.0),
    ]


def test_account_order_is_the_median_and_accounts_without_long_posts_are_listed():
    """순서는 로그의 프로필 줄에서 구한다: gamma 는 2번째·3번째·3번째 -> 3, delta 는 긴 글이 없다"""
    logs = Logs()
    logs.batch(at("2026-12-10 22:40:00"), "tweet", [("alpha", 1, []), ("gamma", 2, [(3, url("gamma", 1), None)])])
    for hour, instance in ((4, "i2"), (10, "i3")):
        logs.batch(at(f"2026-12-11 {hour:02d}:40:00"), "tweet",
                   [("alpha", 1, []), ("delta", 2, []), ("gamma", 3, [(4, url("gamma", 1), None)])], instance=instance)
    table = mon.analyze(logs.rows)["by_account"]
    assert [(row["account"], row["order"], row["attempts"], row["rate_pct"]) for row in table] == \
        [("alpha", 1, 0, None), ("delta", 2, 0, None), ("gamma", 3, 3, 0.0)]


def test_trend_by_kst_date_and_recent_seven_days():
    """마지막 로그의 KST 일자(12-20)를 끝으로 하는 7일(12-14 ~ 12-20)과 그 앞을 나눈다"""
    logs = Logs()
    plan = [("2026-12-12 22:40:00", 4, 1), ("2026-12-13 14:59:00", 1, 0),   # KST 12-13 07:40, 12-13 23:59
            ("2026-12-13 15:00:00", 2, 1), ("2026-12-19 22:40:00", 2, 1)]   # KST 12-14 00:00, 12-20 07:40
    for index, (start, attempts, timeouts) in enumerate(plan):
        posts = [(1 + i, url("a", index * 10 + i), 1.0 if i < timeouts else None) for i in range(attempts)]
        logs.batch(at(start), "tweet", [("a", 0.5, posts)], instance=f"i{index}", result=20)
    trend = mon.analyze(logs.rows)["trend"]
    assert [(row["date"], row["batches"], *counts(row)) for row in trend["by_date"]] == [
        ("2026-12-13", 2, 5, 1, 20.0), ("2026-12-14", 1, 2, 1, 50.0), ("2026-12-20", 1, 2, 1, 50.0)]
    # 첫 로그(12-13)가 최근 7일보다 앞이므로 날짜를 맞추지 않는다
    assert (trend["recent"]["from"], trend["recent"]["to"], *counts(trend["recent"])) == ("2026-12-14", "2026-12-20", 4, 2, 50.0)
    assert (trend["before"]["from"], trend["before"]["to"], *counts(trend["before"])) == ("2026-12-13", "2026-12-13", 5, 1, 20.0)


def test_trend_without_earlier_period():
    logs = Logs().batch(at("2026-12-10 22:40:00"), "tweet", [("a", 5, [(10, url("a", 1), None)])])
    trend = mon.analyze(logs.rows)["trend"]
    assert counts(trend["recent"]) == (1, 0, 0.0)
    assert counts(trend["before"]) == (0, 0, None)


def test_next_long_post_after_a_timeout():
    logs = Logs()
    logs.batch(at("2026-12-10 22:40:00"), "tweet", [
        ("a", 5, [(10, url("a", 1), 16.0), (30, url("a", 2), None)]),       # 다음 긴 글은 성공
        ("b", 40, [(50, url("b", 1), 16.0), (70, url("b", 2), 16.0)]),      # 다음도 시간 초과, 그다음은 배치의 마지막
    ])
    logs.batch(at("2026-12-11 04:40:00"), "tweet", [("a", 5, [(10, url("a", 3), None)])], instance="i2")
    logs.batch(at("2026-12-11 10:40:00"), "tweet", [("a", 5, [])], instance="i3")
    report = mon.analyze(logs.rows)
    assert report["next_after_timeout"] == {"success": 1, "timeout": 1, "last_in_batch": 1}
    assert report["timeouts_per_batch"] == [{"timeouts": 0, "batches": 2}, {"timeouts": 3, "batches": 1}]


def test_visits_per_post_by_batch_type():
    logs = Logs()
    for index in range(3):
        posts = [(10, url("a", 1), None)] + ([(20, url("a", 2), None)] if index == 0 else [])
        logs.batch(at(f"2026-12-1{index} 22:40:00"), "tweet", [("a", 5, posts)], instance=f"i{index}")
    logs.batch(at("2026-12-11 02:40:00"), "tweet_2nd", [("x", 5, [(10, url("x", 1), None), (20, url("x", 1), None)])],
               instance="j")
    visits = mon.analyze(logs.rows)["visits_per_post"]
    assert visits == [
        {"batch_type": "tweet", "posts": 2, "distribution": [{"batches": 1, "posts": 1, "pct": 50.0},
                                                             {"batches": 3, "posts": 1, "pct": 50.0}]},
        {"batch_type": "tweet_2nd", "posts": 1, "distribution": [{"batches": 1, "posts": 1, "pct": 100.0}]},
    ]


def test_timeout_wait_seconds_range():
    logs = Logs().batch(at("2026-12-10 22:40:00"), "tweet", [
        ("a", 5, [(10, url("a", 1), 15.8), (30, url("a", 2), 16.6), (50, url("a", 3), 16.0)])])
    assert mon.analyze(logs.rows)["timeout_wait_seconds"] == {"count": 3, "min": 15.8, "max": 16.6}


# ============================================================
# 배치 시간, 계정 단위 실패
# ============================================================

def test_batch_time_summary():
    logs = Logs()
    for index, (seconds, posts) in enumerate(((300, 1), (400, 2), (500, 3), (1500, 4), (1501, 5), (None, 6))):
        items = [(10 + i, url("a", index * 10 + i), None) for i in range(posts)]
        start = at("2026-12-01 22:40:00") + dt.timedelta(days=index)
        logs.batch(start, "tweet", [("a", 5, items)], instance=f"i{index}", result=seconds)
    for index, elapsed in enumerate((391.5, 277.6, 435.2)):
        logs.done(at("2026-12-01 23:00:00") + dt.timedelta(days=index), "tweet", elapsed, f"i{index}")
    logs.done(at("2026-12-02 09:05:00"), "news", 88.0, "n1")
    logs.failed(at("2026-12-07 23:00:00"), "tweet", "i5")
    result = mon.analyze(logs.rows)["batch_time"]

    collect = find(result["collect"], batch_type="tweet")
    assert collect["batches"] == 4
    assert (collect["min"], collect["median"], collect["p90"], collect["max"]) == (300.0, 450.0, 1500.0, 1500.0)
    assert (collect["outliers"], collect["without_result"]) == (1, 1)
    posts = find(result["long_posts"], batch_type="tweet")
    assert (posts["batches"], posts["median"], posts["p90"], posts["max"]) == (6, 3.5, 6, 6)
    assert find(result["completed"], batch_type="tweet") == \
        {"batch_type": "tweet", "count": 3, "min": 277.6, "median": 391.5, "max": 435.2}
    assert find(result["completed"], batch_type="news")["count"] == 1
    assert result["failed_lines"] == 1


def test_account_failures_are_listed():
    logs = Logs()
    logs.batch(at("2026-12-10 22:40:00"), "tweet", [("alpha", 5, [])], result=None)
    logs.account_failure(at("2026-12-10 22:45:57"), "alpha")
    logs.account_failure(at("2026-12-10 22:46:10"), "beta", "Message: " + "가" * 100)
    logs.account_failure(at("2026-12-10 22:46:20"), "gamma", "")
    failures = mon.analyze(logs.rows)["account_failures"]
    assert [(item["account"], item["since_batch_start"], item["message"], item["message_empty"]) for item in failures] == [
        ("alpha", 357.0, "Message:", True),
        ("beta", 370.0, ("Message: " + "가" * 100)[:60], False),
        ("gamma", 380.0, "", True),
    ]
    assert failures[0]["time"] == "2026-12-11T07:45:57+09:00"
    text = mon.format_text(mon.analyze(logs.rows))
    assert text.count("(빈 메시지)") == 2


# ============================================================
# 시간 초과 목록과 분류
# ============================================================

def classification_logs() -> Logs:
    """세 배치에서 네 글을 본다: 1=뒤 배치가 읽음, 2=앞 배치만 읽음, 3=한 번만 봄, 4=정상"""
    logs = Logs()
    logs.batch(at("2026-12-10 04:40:00"), "tweet", [("a", 5, [(10, url("a", 2), None), (20, url("a", 1), 16.0)])], instance="i1")
    logs.batch(at("2026-12-10 10:40:00"), "tweet", [
        ("a", 5, [(10, url("a", 1), None), (20, url("a", 2), 16.0), (40, url("a", 3), 16.0), (60, url("a", 4), None)])],
        instance="i2")
    return logs


def test_timeout_classification():
    report = mon.analyze(classification_logs().rows)
    assert [(item["url"], item["attempts_before"], item["attempts_after"], item["classification"]) for item in report["timeouts"]] == [
        (url("a", 1), 0, 1, "뒤 배치가 다시 읽음"),
        (url("a", 2), 1, 0, "앞 배치만 읽음(정상 글을 덮었을 수 있음)"),
        (url("a", 3), 0, 0, "이 배치에서만 봄(읽지 못함)"),
    ]
    assert report["timeouts_by_classification"] == {
        "뒤 배치가 다시 읽음": 1, "앞 배치만 읽음(정상 글을 덮었을 수 있음)": 1, "이 배치에서만 봄(읽지 못함)": 1}
    assert report["not_reread_urls"] == [url("a", 2), url("a", 3)]


def test_read_then_timed_out_twice_is_read_earlier_only():
    post = url("a", 1)
    logs = Logs()
    for index, wait in enumerate((None, 16.0, 16.0)):
        logs.batch(at(f"2026-12-1{index} 22:40:00"), "tweet", [("a", 5, [(10, post, wait)])], instance=f"i{index}")
    report = mon.analyze(logs.rows)
    assert [item["classification"] for item in report["timeouts"]] == [mon.CLASS_READ_BEFORE, mon.CLASS_READ_BEFORE]
    assert [(item["attempts_before"], item["attempts_after"]) for item in report["timeouts"]] == [(1, 1), (2, 0)]
    assert report["not_reread_urls"] == [post]


def test_timeout_list_fields():
    item = mon.analyze(two_instance_logs().rows)["timeouts"][0]
    assert item["time"] == "2026-12-11T07:41:16+09:00"
    assert (item["batch_type"], item["account"], item["account_order"]) == ("tweet", "beta", 2)
    assert (item["ordinal"], item["batch_attempts"], item["wait_seconds"]) == (2, 3, 16.0)
    assert item["url"] == url("beta", 2)


# ============================================================
# 견고함
# ============================================================

def test_empty_input_produces_a_report():
    report = mon.analyze([])
    assert report["summary"]["attempts"] == 0
    assert report["summary"]["rate_pct"] is None
    assert report["log_range"] == {"first": None, "last": None, "lines": 0}
    assert report["timeout_wait_seconds"] == {"count": 0, "min": None, "max": None}
    assert report["timeouts"] == [] and report["not_reread_urls"] == []
    json.loads(mon.format_json(report))
    assert "긴 글" in mon.format_text(report)


def test_no_timeouts_produces_a_report():
    logs = Logs().batch(at("2026-12-10 22:40:00"), "tweet", [("a", 5, [(10, url("a", 1), None)])])
    report = mon.analyze(logs.rows)
    assert report["summary"]["rate_pct"] == 0.0
    assert report["next_after_timeout"] == {"success": 0, "timeout": 0, "last_in_batch": 0}
    assert "0.00%" in mon.format_text(report)


@pytest.mark.parametrize("text", [
    "긴 글을 발견했습니다",                       # URL 없음
    "프로필 페이지를 엽니다...",                  # 계정 없음
    "plz checkup post: ",
    "[배치 종료] batch_type=tweet",
    "Worker received task for batch_type",
    "표지가 없는 줄",
    "",
    None,
])
def test_lines_that_do_not_match_are_skipped_and_counted(text):
    logs = two_instance_logs()
    expected = mon.analyze(logs.rows)
    broken = {"timestamp": "2026-12-10T22:41:01Z", "text": text, "instance": "i1", "revision": None, "insert_id": "broken"}
    report = mon.analyze(logs.rows + [broken])
    assert report["summary"]["skipped_lines"] == 1
    assert report["summary"]["attempts"] == expected["summary"]["attempts"]
    assert report["timeouts"] == expected["timeouts"]


@pytest.mark.parametrize("timestamp", [None, "", "어제", 5])
def test_lines_with_a_bad_timestamp_are_skipped_and_counted(timestamp):
    logs = two_instance_logs()
    broken = dict(logs.rows[0], timestamp=timestamp, insert_id="broken")
    assert mon.analyze(logs.rows + [broken])["summary"]["skipped_lines"] == 1


def test_report_is_json_serializable_and_keeps_korean():
    report = mon.analyze(classification_logs().rows)
    text = mon.format_json(report)
    assert json.loads(text) == report
    assert "뒤 배치가 다시 읽음" in text


# ============================================================
# 일자 계획
# ============================================================

def plan_map(plans):
    return {f"{plan.day:%Y%m%d}": plan.action for plan in plans}


def test_plan_skips_complete_and_fetches_incomplete_or_missing():
    days = [day("20261209"), day("20261210"), day("20261211"), day("20261212")]
    caches = {days[0]: {"complete": True, "lines": []}, days[1]: {"complete": False, "lines": []},
              days[3]: {"complete": False, "lines": []}}
    assert plan_map(mon.plan_days(days, caches, NOW)) == {
        "20261209": mon.ACTION_CACHE, "20261210": mon.ACTION_FETCH, "20261211": mon.ACTION_FETCH, "20261212": mon.ACTION_FETCH}


@pytest.mark.parametrize("refetch", [False, True])
def test_plan_never_requests_days_entirely_outside_retention(refetch):
    """보존 30일. 지금이 12-12 03:00Z 면 11-11 은 끝(11-12 00:00Z)이 30일보다 앞이고, 11-12 는 아직 일부가 남아 있다"""
    days = [day("20261110"), day("20261111"), day("20261112")]
    caches = {days[0]: {"complete": False, "lines": []}}
    assert plan_map(mon.plan_days(days, caches, NOW, refetch=refetch)) == {
        "20261110": mon.ACTION_CACHE, "20261111": mon.ACTION_NO_DATA, "20261112": mon.ACTION_FETCH}


def test_plan_retention_boundary():
    one = [day("20261111")]
    assert plan_map(mon.plan_days(one, {}, at("2026-12-11 23:59:59"))) == {"20261111": mon.ACTION_FETCH}
    assert plan_map(mon.plan_days(one, {}, at("2026-12-12 00:00:00"))) == {"20261111": mon.ACTION_NO_DATA}


def test_plan_refetch_and_offline():
    days = [day("20261210"), day("20261211")]
    caches = {days[0]: {"complete": True, "lines": []}}
    assert set(plan_map(mon.plan_days(days, caches, NOW, refetch=True)).values()) == {mon.ACTION_FETCH}
    assert plan_map(mon.plan_days(days, caches, NOW, offline=True)) == {
        "20261210": mon.ACTION_CACHE, "20261211": mon.ACTION_NO_DATA}


@pytest.mark.parametrize("fetched_at, complete", [
    ("2026-12-11 23:59:00", False), ("2026-12-12 00:09:59", False), ("2026-12-12 00:10:00", True)])
def test_day_is_complete_ten_minutes_after_it_ends(fetched_at, complete):
    assert mon.is_day_complete(day("20261211"), at(fetched_at)) is complete


# ============================================================
# gcloud 명령
# ============================================================

def test_command_arguments():
    command = mon.build_command("/usr/bin/gcloud", SERVICE, day("20261231"), 100000)
    assert command[:3] == ["/usr/bin/gcloud", "logging", "read"]
    assert command[4:] == ["--order=asc", "--limit=100000", "--format=json"]
    log_filter = command[3]
    assert log_filter.startswith('resource.type="cloud_run_revision" AND resource.labels.service_name="tech-news-summarize" AND '
                                 'timestamp>="2026-12-31T00:00:00Z" AND timestamp<"2027-01-01T00:00:00Z" AND (textPayload:"')
    assert log_filter.endswith('")')
    for marker in ("full_text_element is timeout", "plz checkup post", "긴 글을 발견했습니다", "프로필 페이지를 엽니다",
                   "개의 게시글을 수집했습니다", "게시글을 수집하지 못했습니다", "수집 결과:", "[배치 종료]", "[배치 실패]",
                   "웹 드라이버를 설정합니다", "오류가 발생해 건너뜁니다", "Worker received task for batch_type"):
        assert f'textPayload:"{marker}"' in log_filter
    assert log_filter.count("textPayload:") == len(mon.LOG_MARKERS) == 12


def test_command_has_project_only_when_given():
    without = mon.build_command("gcloud", SERVICE, day("20261210"), 10)
    assert not any("--project" in arg for arg in without)
    assert mon.build_command("gcloud", SERVICE, day("20261210"), 10, SECRET_PROJECT)[-2:] == ["--project", SECRET_PROJECT]


@pytest.mark.parametrize("on_path, snap, expected", [
    ("/usr/bin/gcloud", True, "/usr/bin/gcloud"), (None, True, mon.SNAP_GCLOUD), (None, False, None)])
def test_find_gcloud(monkeypatch, on_path, snap, expected):
    monkeypatch.undo()   # 자동 대역을 풀고 진짜 find_gcloud 를 본다 (실행은 하지 않는다)
    monkeypatch.setattr(mon.shutil, "which", lambda name: on_path)
    monkeypatch.setattr(mon.os.path, "exists", lambda path: snap)
    if expected is None:
        with pytest.raises(mon.GcloudError, match="gcloud"):
            mon.find_gcloud()
    else:
        assert mon.find_gcloud() == expected


# ============================================================
# 받기와 캐시 (main 을 끝까지, gcloud 는 대역)
# ============================================================

def test_fetch_caches_each_day_and_reuses_complete_ones(tmp_path, capsys):
    logs = two_instance_logs()                                   # 모두 12-10 (UTC)
    gcloud, sleeps = FakeGcloud(logs.rows), []
    assert run_main(tmp_path, "--since", "20261210", "--until", "20261212", gcloud=gcloud, sleeps=sleeps) == 0
    assert gcloud.days == ["20261210", "20261211", "20261212"]
    assert sleeps == [mon.CALL_INTERVAL_SECONDS] * 2             # 호출 사이에만 쉰다
    assert all(kwargs["timeout"] == 300 for kwargs in gcloud.kwargs)
    assert sorted(os.listdir(tmp_path / "logs")) == ["20261210.json.gz", "20261211.json.gz", "20261212.json.gz"]
    assert "긴 글" in capsys.readouterr().out

    again = FakeGcloud(logs.rows)
    assert run_main(tmp_path, "--since", "20261210", "--until", "20261212", gcloud=again) == 0
    assert again.days == ["20261211", "20261212"]                # 0줄로 받은 일자와 오늘(미완료)만 다시 받는다


def test_cache_contents_have_no_project_id(tmp_path):
    logs = two_instance_logs()
    assert run_main(tmp_path, "--since", "20261210", "--until", "20261210", "--project", SECRET_PROJECT,
                    gcloud=FakeGcloud(logs.rows)) == 0
    path = mon.cache_path(str(tmp_path), day("20261210"))
    with gzip.open(path, "rt", encoding="utf-8") as f:
        text = f.read()
    assert SECRET_PROJECT not in text
    cache = json.loads(text)
    assert cache["fetched_at"] == "2026-12-12T03:00:00Z"
    assert cache["complete"] is True
    assert cache["lines"] == by_time(logs.rows)
    assert set(cache["lines"][0]) == {"timestamp", "text", "instance", "revision", "insert_id"}
    leftovers = [name for name in os.listdir(tmp_path / "logs") if not name.endswith(".json.gz")]
    assert leftovers == []


def test_project_id_is_not_written_anywhere_in_output(tmp_path, capsys, caplog):
    with caplog.at_level(logging.DEBUG):
        run_main(tmp_path, "--since", "20261210", "--until", "20261210", "--project", SECRET_PROJECT,
                 gcloud=FakeGcloud(two_instance_logs().rows))
    captured = capsys.readouterr()
    assert SECRET_PROJECT not in captured.out + captured.err + caplog.text


def test_default_period_is_30_days_including_today(tmp_path):
    gcloud = FakeGcloud()
    assert run_main(tmp_path, gcloud=gcloud) == 0
    assert (len(gcloud.days), gcloud.days[0], gcloud.days[-1]) == (30, "20261113", "20261212")


def test_days_option(tmp_path):
    gcloud = FakeGcloud()
    assert run_main(tmp_path, "--days", "2", gcloud=gcloud) == 0
    assert gcloud.days == ["20261211", "20261212"]


def test_expired_days_use_cache_or_are_reported_as_missing(tmp_path, capsys):
    logs = Logs().batch(at("2026-11-01 22:40:00"), "tweet", [("a", 5, [(10, url("a", 1), 16.0)])])
    path = write_cache(tmp_path, "20261101", logs.rows)
    before = read_bytes(path)
    assert run_main(tmp_path, "--since", "20261101", "--until", "20261102", "--refetch", "--format", "json",
                    gcloud=FakeGcloud()) == 0                     # 부르면 days 에 남는다
    assert read_bytes(path) == before
    report = json.loads(capsys.readouterr().out)
    assert report["summary"]["timeouts"] == 1
    assert report["period"]["days_with_data"] == 1
    assert report["period"]["days_without_data"] == ["20261102"]


def test_expired_days_are_not_requested(tmp_path):
    gcloud = FakeGcloud()
    run_main(tmp_path, "--since", "20261101", "--until", "20261102", gcloud=gcloud)
    assert gcloud.commands == []


def test_refetch_adds_the_missing_lines(tmp_path):
    logs = two_instance_logs()
    path = write_cache(tmp_path, "20261210", logs.rows[:3])
    gcloud = FakeGcloud(logs.rows)
    assert run_main(tmp_path, "--since", "20261210", "--until", "20261210", "--refetch", gcloud=gcloud) == 0
    assert gcloud.days == ["20261210"]
    assert mon.load_cache(path)["lines"] == by_time(logs.rows)


@pytest.mark.parametrize("args, complete", [(["--refetch"], True), ([], False)])
def test_fewer_lines_are_merged_into_the_cache_with_a_warning(tmp_path, capsys, caplog, args, complete):
    """--refetch 든 미완료 캐시를 다시 받을 때든, 새로 받은 줄이 적어도 받아 둔 줄은 줄지 않는다"""
    logs = two_instance_logs()
    path = write_cache(tmp_path, "20261210", logs.rows, complete=complete)
    with caplog.at_level(logging.WARNING):
        code = run_main(tmp_path, "--since", "20261210", "--until", "20261210", "--format", "json", *args,
                        gcloud=FakeGcloud(logs.rows[:5]))
    assert code == 0
    cache = mon.load_cache(path)
    assert (cache["lines"], cache["complete"]) == (by_time(logs.rows), True)
    assert f"새로 받은 줄(5)이 기존 캐시({len(logs.rows)})보다 적습니다. 기존 줄을 그대로 두고 합칩니다." in caplog.text
    assert "그대로 둡니다" not in caplog.text                     # 0줄이 왔을 때의 문구
    assert json.loads(capsys.readouterr().out)["summary"]["attempts"] == 5   # 합친 줄로 리포트한다


def test_reaching_the_limit_marks_the_day_incomplete(tmp_path, caplog):
    logs = two_instance_logs()
    with caplog.at_level(logging.WARNING):
        run_main(tmp_path, "--since", "20261210", "--until", "20261210", "--limit-per-day", "4", gcloud=FakeGcloud(logs.rows))
    assert "--limit-per-day" in caplog.text
    cache = mon.load_cache(mon.cache_path(str(tmp_path), day("20261210")))
    assert (len(cache["lines"]), cache["complete"]) == (4, False)
    again = FakeGcloud(logs.rows)
    run_main(tmp_path, "--since", "20261210", "--until", "20261210", gcloud=again)
    assert again.days == ["20261210"]
    assert mon.load_cache(mon.cache_path(str(tmp_path), day("20261210")))["complete"] is True


def test_gcloud_failure_exits_1_and_keeps_earlier_days(tmp_path, capsys, caplog):
    gcloud = FakeGcloud(two_instance_logs().rows, fail_on="2026-12-11")
    with caplog.at_level(logging.ERROR):
        assert run_main(tmp_path, "--since", "20261210", "--until", "20261212", gcloud=gcloud) == 1
    assert "PERMISSION_DENIED" in caplog.text
    assert gcloud.days == ["20261210", "20261211"]               # 다시 시도하지 않고 멈춘다
    assert os.listdir(tmp_path / "logs") == ["20261210.json.gz"]
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize("error", [subprocess.TimeoutExpired(["gcloud"], 300), OSError("실행할 수 없음")])
def test_gcloud_exceptions_exit_1(tmp_path, error):
    def broken(command, **kwargs):
        raise error
    assert run_main(tmp_path, "--days", "1", gcloud=broken) == 1


@pytest.mark.parametrize("stdout", ["not json", '{"a": 1}'])
def test_unreadable_gcloud_output_exits_1(tmp_path, stdout):
    def broken(command, **kwargs):
        return subprocess.CompletedProcess(command, 0, stdout=stdout, stderr="")
    assert run_main(tmp_path, "--days", "1", gcloud=broken) == 1
    assert not (tmp_path / "logs").exists() or os.listdir(tmp_path / "logs") == []


def test_empty_gcloud_output_is_zero_lines(tmp_path):
    def empty(command, **kwargs):
        return subprocess.CompletedProcess(command, 0, stdout="", stderr="")
    assert run_main(tmp_path, "--days", "1", gcloud=empty) == 0


def test_missing_gcloud_exits_1(tmp_path, monkeypatch, caplog):
    def missing():
        raise mon.GcloudError("gcloud 를 찾을 수 없습니다")
    monkeypatch.setattr(mon, "find_gcloud", missing)
    assert run_main(tmp_path, "--days", "1") == 1
    assert "gcloud 를 찾을 수 없습니다" in caplog.text


def test_broken_cache_is_fetched_again(tmp_path):
    path = write_cache(tmp_path, "20261210", two_instance_logs().rows)
    with open(path, "wb") as f:
        f.write(b"broken")
    assert mon.load_cache(path) is None
    gcloud = FakeGcloud(two_instance_logs().rows)
    assert run_main(tmp_path, "--since", "20261210", "--until", "20261210", gcloud=gcloud) == 0
    assert gcloud.days == ["20261210"]


def test_failed_cache_write_keeps_the_previous_file(tmp_path, monkeypatch):
    path = write_cache(tmp_path, "20261210", two_instance_logs().rows)
    before = read_bytes(path)

    def fail(src, dst):
        raise OSError("디스크 오류")
    monkeypatch.setattr(mon.os, "replace", fail)
    with pytest.raises(OSError):
        mon.write_cache(path, {"ymd": "20261210", "fetched_at": "x", "complete": True, "lines": []})
    assert read_bytes(path) == before
    assert os.listdir(tmp_path / "logs") == ["20261210.json.gz"]


def test_cache_of_another_service_is_refused(tmp_path, caplog):
    write_cache(tmp_path, "20261210", two_instance_logs().rows, service=SERVICE)
    code = run_main(tmp_path, "--since", "20261210", "--until", "20261210", "--service", "other", "--offline")
    assert code == 1
    assert "--work-dir" in caplog.text


def test_cache_with_other_markers_is_warned(tmp_path, caplog):
    write_cache(tmp_path, "20261210", two_instance_logs().rows, markers=["옛 표지"])
    assert run_main(tmp_path, "--since", "20261210", "--until", "20261210", "--offline") == 0
    assert "다른 표지로 받은 캐시" in caplog.text and "20261210" in caplog.text
    caplog.clear()
    assert run_main(tmp_path, "--since", "20261210", "--until", "20261210", "--refetch",
                    gcloud=FakeGcloud(two_instance_logs().rows)) == 0
    assert "다른 표지로 받은 캐시" not in caplog.text             # 새 표지로 다시 받았다
    assert run_main(tmp_path, "--since", "20261210", "--until", "20261210", "--offline") == 0
    assert "다른 표지로 받은 캐시" not in caplog.text


def test_day_without_any_line_is_warned(tmp_path, caplog):
    """프로젝트·서비스 설정이 틀리면 gcloud 는 오류 없이 0줄을 돌려준다. 완료로 치지 않으므로 --refetch 는 필요 없다"""
    assert run_main(tmp_path, "--since", "20261210", "--until", "20261210", gcloud=FakeGcloud()) == 0
    assert "받은 줄이 없습니다" in caplog.text and "다음 실행 때 다시 받습니다" in caplog.text
    assert "--service" in caplog.text and "--refetch" not in caplog.text


# ============================================================
# CLI
# ============================================================

@pytest.mark.parametrize("args", [
    ["--days", "3", "--since", "20261210", "--until", "20261211"],
    ["--days", "3", "--until", "20261211"],
    ["--since", "20261210"],
    ["--until", "20261210"],
    ["--since", "20261211", "--until", "20261210"],
    ["--since", "2026-12-10", "--until", "20261211"],
    ["--since", "20261210", "--until", "20261213"],              # 오늘(UTC 12-12)보다 뒤
    ["--days", "0"],
    ["--limit-per-day", "0"],
    ["--timeout", "0"],
    ["--offline", "--refetch"],
    ["--format", "xml"],
])
def test_bad_arguments_exit_2(tmp_path, args):
    with pytest.raises(SystemExit) as raised:
        run_main(tmp_path, *args)
    assert raised.value.code == 2
    assert os.listdir(tmp_path) == []


def offline_args(*extra):
    return ["--since", "20261209", "--until", "20261211", "--offline", *extra]


def test_offline_text_report(tmp_path, capsys):
    write_cache(tmp_path, "20261210", classification_logs().rows)
    write_cache(tmp_path, "20261211", [], complete=False)
    assert run_main(tmp_path, *offline_args()) == 0
    out = capsys.readouterr().out
    for number in range(1, 12):
        assert f"[{number}]" in out
    assert "자료 없음" in out and "20261209" in out
    assert "시간 초과 3건" in out and "50.00%" in out
    assert "앞 배치만 읽음(정상 글을 덮었을 수 있음)" in out
    assert url("a", 2) in out.split("[11]")[1] and url("a", 1) not in out.split("[11]")[1]
    assert not (tmp_path / "reports").exists()                   # 리포트 파일은 래퍼가 남긴다


def test_offline_json_report(tmp_path, capsys):
    write_cache(tmp_path, "20261210", classification_logs().rows)
    write_cache(tmp_path, "20261211", [], complete=False)
    assert run_main(tmp_path, *offline_args("--format", "json")) == 0
    out = capsys.readouterr().out
    report = json.loads(out)
    assert "\\u" not in out
    assert report["period"] == {
        "since": "20261209", "until": "20261211", "days": 3, "days_with_data": 2, "days_without_data": ["20261209"],
        "days_incomplete": ["20261211"], "days_with_no_lines": ["20261211"]}
    assert (report["summary"]["attempts"], report["summary"]["timeouts"]) == (6, 3)
    assert report["log_range"]["first"] == "2026-12-10T13:39:59+09:00"


def test_offline_without_any_cache(tmp_path, capsys):
    assert run_main(tmp_path, *offline_args()) == 0
    assert "자료 없음" in capsys.readouterr().out


def test_source_has_no_hardcoded_accounts():
    from src.services import tweet_scrapper_post as tsp
    with open(mon.__file__, encoding="utf-8") as f:
        source = f.read()
    for name in (*tsp.TARGET_USERNAMES, *tsp.TARGET_USERNAMES_2ND):
        assert name not in source


# ============================================================
# 실행 래퍼 (--offline 으로만 돌린다: 자식 프로세스에는 conftest 의 차단이 걸리지 않는다)
# ============================================================

needs_venv = pytest.mark.skipif(not os.path.exists(os.path.join(pjt_home_path, ".venv", "bin", "python3")) or not shutil.which("flock"),
                                reason=".venv 또는 flock 이 없음")


def run_wrapper(*args):
    return subprocess.run([WRAPPER, *args], capture_output=True, text=True, timeout=120)


@needs_venv
@pytest.mark.parametrize("joined", [False, True])
def test_wrapper_keeps_stdout_and_saves_the_report(tmp_path, joined):
    write_cache(tmp_path, "20261210", classification_logs().rows)
    work_dir = [f"--work-dir={tmp_path}"] if joined else ["--work-dir", str(tmp_path)]
    done = run_wrapper(*offline_args("--format", "json"), *work_dir)
    assert done.returncode == 0, done.stderr
    assert json.loads(done.stdout)["summary"]["timeouts"] == 3
    reports = os.listdir(tmp_path / "reports")
    assert len(reports) == 1 and reports[0].endswith("_report.txt")
    assert (tmp_path / "reports" / reports[0]).read_text(encoding="utf-8") == done.stdout


@needs_venv
def test_wrapper_passes_the_exit_code_and_leaves_no_empty_report(tmp_path):
    done = run_wrapper("--offline", "--refetch", "--work-dir", str(tmp_path))
    assert done.returncode == 2
    assert done.stdout == ""
    assert os.listdir(tmp_path / "reports") == []


def test_wrapper_is_executable():
    assert os.access(WRAPPER, os.X_OK)


# ============================================================
# 독립 검증 보강: 캐시 덮어쓰기·gcloud 호출 인자·실패 경로
# ============================================================

ONE_DAY = ["--since", "20261210", "--until", "20261210"]


def test_same_lines_again_complete_an_incomplete_cache_without_duplicates(tmp_path):
    """새 줄이 없어도 캐시를 다시 써야 한다. 그러지 않으면 낮에 받은 미완료 일자가 완료가 되지 못한다"""
    logs = two_instance_logs()
    path = write_cache(tmp_path, "20261210", logs.rows, complete=False, fetched_at="2026-12-10T23:00:00Z")
    assert run_main(tmp_path, *ONE_DAY, gcloud=FakeGcloud(logs.rows)) == 0
    cache = mon.load_cache(path)
    assert (cache["complete"], cache["fetched_at"], cache["lines"]) == (True, "2026-12-12T03:00:00Z", by_time(logs.rows))


@pytest.mark.parametrize("mode", ["offline", "all_complete"])
def test_gcloud_is_not_even_looked_up_when_nothing_is_fetched(tmp_path, monkeypatch, mode):
    def missing():
        raise AssertionError("받을 일자가 없는데 gcloud 를 찾았습니다")
    monkeypatch.setattr(mon, "find_gcloud", missing)
    write_cache(tmp_path, "20261210", two_instance_logs().rows)
    assert run_main(tmp_path, *ONE_DAY, *(["--offline"] if mode == "offline" else [])) == 0


def test_main_passes_options_to_gcloud(tmp_path):
    gcloud = FakeGcloud()
    assert run_main(tmp_path, *ONE_DAY, "--service", "other-service", "--project", SECRET_PROJECT,
                    "--limit-per-day", "7", "--timeout", "12.5", gcloud=gcloud) == 0
    command, kwargs = gcloud.commands[0], gcloud.kwargs[0]
    assert command[:3] == ["/fake/gcloud", "logging", "read"]
    assert 'resource.labels.service_name="other-service"' in command[3]
    assert command[4:] == ["--order=asc", "--limit=7", "--format=json", "--project", SECRET_PROJECT]
    assert kwargs == {"stdin": subprocess.DEVNULL, "capture_output": True, "text": True, "timeout": 12.5}


def test_main_without_project_option_does_not_pass_project(tmp_path):
    gcloud = FakeGcloud()
    assert run_main(tmp_path, *ONE_DAY, gcloud=gcloud) == 0
    assert not any("--project" in arg for arg in gcloud.commands[0])


@pytest.mark.parametrize("failure", ["timeout", "not_json"])
def test_failure_on_a_later_day_keeps_the_earlier_cache(tmp_path, capsys, failure):
    good = FakeGcloud(two_instance_logs().rows)

    def second_call_fails(command, **kwargs):
        if not good.commands:
            return good(command, **kwargs)
        if failure == "timeout":
            raise subprocess.TimeoutExpired(command, kwargs["timeout"])
        return subprocess.CompletedProcess(command, 0, stdout="[{", stderr="")

    assert run_main(tmp_path, "--since", "20261210", "--until", "20261212", gcloud=second_call_fails) == 1
    assert os.listdir(tmp_path / "logs") == ["20261210.json.gz"]
    assert capsys.readouterr().out == ""


def test_cache_write_failure_exits_1(tmp_path, monkeypatch, caplog):
    def fail(src, dst):
        raise OSError("디스크 오류")
    monkeypatch.setattr(mon.os, "replace", fail)
    assert run_main(tmp_path, *ONE_DAY, gcloud=FakeGcloud(two_instance_logs().rows)) == 1
    assert "디스크 오류" in caplog.text
    assert os.listdir(tmp_path / "logs") == []


def _gzipped(value) -> bytes:
    return gzip.compress(value if isinstance(value, bytes) else json.dumps(value).encode("utf-8"))


@pytest.mark.parametrize("content", [
    _gzipped({"lines": [{"text": "x" * 500}]})[:-12],                        # 잘린 gzip
    _gzipped({"lines": []})[:10] + b"\xff" * 20,                             # 압축 데이터 손상
    _gzipped(b"{not json"),
    _gzipped(b"\xff\xfe\x00"),
    _gzipped([1, 2]),
    _gzipped({"lines": "abc"}),
    _gzipped({"lines": [1]}),
    b"",
], ids=["truncated", "deflate", "bad_json", "bad_utf8", "json_list", "lines_str", "lines_int", "empty_file"])
def test_damaged_cache_is_reported_as_missing_and_left_alone(tmp_path, capsys, content):
    path = mon.cache_path(str(tmp_path), day("20261210"))
    os.makedirs(os.path.dirname(path))
    with open(path, "wb") as f:
        f.write(content)
    assert run_main(tmp_path, *ONE_DAY, "--offline", "--format", "json") == 0
    assert json.loads(capsys.readouterr().out)["period"]["days_without_data"] == ["20261210"]
    assert read_bytes(path) == content


def test_partly_expired_day_is_fetched_with_a_warning(tmp_path, caplog):
    """NOW 가 12-12 03:00Z 면 11-12 는 앞 3시간이 보존 기간 밖이고 11-13 은 온전하다"""
    with caplog.at_level(logging.WARNING):
        assert run_main(tmp_path, "--since", "20261112", "--until", "20261113", gcloud=FakeGcloud()) == 0
    warned = [record.getMessage() for record in caplog.records if "앞부분" in record.getMessage()]
    assert len(warned) == 1 and warned[0].startswith("[20261112]")


@pytest.mark.parametrize("args", [
    ["--limit-per-day", "-1"],
    ["--timeout", "-1"],
    ["--timeout", "inf"],
    ["--timeout", "nan"],
    ["--since", "20261301", "--until", "20261302"],
    ["--days", "3.5"],
    ["--work", "x"],                                             # 줄여 쓰기 금지 (실행 스크립트가 --work-dir 를 그대로 읽음)
    ["--off"],
])
def test_more_bad_arguments_exit_2(tmp_path, args):
    with pytest.raises(SystemExit) as raised:
        run_main(tmp_path, *args)
    assert raised.value.code == 2
    assert os.listdir(tmp_path) == []


# ============================================================
# 독립 검증 보강: 배치 재구성·분류의 경계
# ============================================================

@pytest.mark.parametrize("between, paired", [(0, True), (2, True), (3, False)])
def test_checkup_is_looked_for_in_the_next_three_lines_only(between, paired):
    post = url("beta", 2)
    logs = Logs().batch(at("2026-12-10 22:40:00"), "tweet", [("beta", 5, [(10, post, None)])], result=None)
    logs.warn_timeout(at("2026-12-10 22:40:26"))
    for index in range(between):
        logs.profile(at("2026-12-10 22:40:26") + dt.timedelta(microseconds=index + 1), f"next{index}")
    logs.checkup(at("2026-12-10 22:40:27"), post)
    summary = mon.analyze(logs.rows)["summary"]
    expected = (1, 0, 0) if paired else (0, 1, 1)
    assert (summary["timeouts"], summary["unattached_timeouts"], summary["find_element_lines"]) == expected


def test_two_timeout_lines_in_a_row_do_not_share_one_checkup():
    post = url("beta", 2)
    logs = Logs().batch(at("2026-12-10 22:40:00"), "tweet", [("beta", 5, [(10, post, None)])], result=None)
    logs.warn_timeout(at("2026-12-10 22:40:26"))
    logs.warn_timeout(at("2026-12-10 22:40:26.000001"))
    logs.checkup(at("2026-12-10 22:40:26.000002"), post)
    report = mon.analyze(logs.rows)
    assert (report["summary"]["timeouts"], report["summary"]["unattached_timeouts"]) == (1, 1)
    assert [item["url"] for item in report["unattached_timeouts"]] == [None]


def test_timeout_before_the_attempt_is_not_attached():
    post = url("beta", 2)
    logs = Logs().batch(at("2026-12-10 22:40:00"), "tweet", [("beta", 5, [(30, post, None)])], result=None)
    logs.timeout(at("2026-12-10 22:40:20"), post)
    summary = mon.analyze(logs.rows)["summary"]
    assert (summary["timeouts"], summary["unattached_timeouts"]) == (0, 1)


def test_one_attempt_takes_only_one_timeout():
    post = url("beta", 2)
    logs = Logs().batch(at("2026-12-10 22:40:00"), "tweet", [("beta", 5, [(10, post, 16.0)])], result=None)
    logs.timeout(at("2026-12-10 22:40:27"), post)
    report = mon.analyze(logs.rows)
    assert (report["summary"]["timeouts"], report["summary"]["unattached_timeouts"]) == (1, 1)
    assert report["timeouts"][0]["wait_seconds"] == 16.0


def test_read_both_before_and_after_counts_as_reread():
    post = url("a", 1)
    logs = Logs()
    for index, wait in enumerate((None, 16.0, None)):
        logs.batch(at(f"2026-12-1{index} 22:40:00"), "tweet", [("a", 5, [(10, post, wait)])], instance=f"i{index}")
    report = mon.analyze(logs.rows)
    assert [item["classification"] for item in report["timeouts"]] == [mon.CLASS_REREAD]
    assert report["not_reread_urls"] == []


def test_collect_time_ends_at_the_first_result_line():
    logs = Logs().batch(at("2026-12-10 22:40:00"), "tweet", [("a", 5, [])], result=300)
    logs.result(at("2026-12-10 22:55:00"))
    collect = find(mon.analyze(logs.rows)["batch_time"]["collect"], batch_type="tweet")
    assert (collect["batches"], collect["max"]) == (1, 300.0)


def test_p90_of_ten_batches():
    logs = Logs()
    for index in range(10):
        posts = [(10 + i, url("a", index * 100 + i), None) for i in range(index + 1)]
        logs.batch(at("2026-12-01 22:40:00") + dt.timedelta(days=index), "tweet", [("a", 5, posts)],
                   instance=f"i{index}", result=100 * (index + 1))
    times = mon.analyze(logs.rows)["batch_time"]
    assert find(times["collect"], batch_type="tweet")["p90"] == 1000.0
    assert find(times["long_posts"], batch_type="tweet")["p90"] == 10


def test_text_report_shows_the_same_values_as_the_report_dict():
    """값이 서로 달라지도록 만든 자료로, text 의 자리마다 같은 값이 나오는지 본다"""
    logs = Logs()
    logs.batch(at("2026-12-01 22:40:00"), "tweet", [("a", 5, [(10, url("a", 9), None), (20, url("a", 8), None)])],
               instance="old")                                                       # 그 앞 기간: 0/2
    for index, waits in enumerate(((16.0, None), (16.0, None), (16.0, None), (None, 16.0))):
        posts = [(10, url("a", index * 2), waits[0]), (40, url("a", index * 2 + 1), waits[1])]
        logs.batch(at("2026-12-10 22:40:00") + dt.timedelta(hours=index), "tweet", [("a", 5, posts)], instance=f"i{index}")
    report = mon.analyze(logs.rows)
    text = mon.format_text(report)
    assert report["next_after_timeout"] == {"success": 3, "timeout": 0, "last_in_batch": 1}
    assert "성공 3, 시간 초과 0, 배치의 마지막 긴 글 1" in text
    assert "최근 7일(12-05 ~ 12-11) 4/8 = 50.00%  |  그 앞 기간(12-02 ~ 12-04) 0/2 = 0.00%" in text
    assert "배치당 시간 초과 수: 0건 1개, 1건 4개" in text
    assert "분류: 이 배치에서만 봄(읽지 못함) 4건" in text
    assert "분류: 뒤 배치가 다시 읽음 0건" in text
    ordinal = text.split("긴 글 순번별")[1].split("배치 시작 뒤")[0]
    assert re.search(r"1~5번째\s+시도\s+10\s+시간 초과\s+4\s+40\.00%", ordinal)


# ============================================================
# 독립 검증 보강: 실행 래퍼 (--offline 으로만)
# ============================================================

@needs_venv
def test_wrapper_refuses_to_run_twice_on_one_work_dir(tmp_path):
    write_cache(tmp_path, "20261210", classification_logs().rows)
    with open(tmp_path / "run.lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        done = run_wrapper(*offline_args(), "--work-dir", str(tmp_path))
    assert done.returncode == 1
    assert done.stdout == ""
    assert "이미 실행 중" in done.stderr
    assert os.listdir(tmp_path / "reports") == []
    assert run_wrapper(*offline_args(), "--work-dir", str(tmp_path)).returncode == 0


@needs_venv
def test_wrapper_help_does_not_create_a_work_dir(tmp_path):
    done = run_wrapper("--help", "--work-dir", str(tmp_path / "work"))
    assert done.returncode == 0 and "--offline" in done.stdout
    assert not (tmp_path / "work").exists()


# ============================================================
# 캐시 합치기, 0줄 일자, 다른 서비스의 캐시
# ============================================================

def hourly_logs(ymd_text, hours) -> list:
    """시각마다 한 줄씩 (insert_id 는 시각으로 정해 여러 번 만들어도 같다)"""
    rows = []
    for hour in hours:
        row = Logs().done(at(f"{ymd_text} {hour:02d}:00:00"), "tweet", 300.0).rows[0]
        rows.append(dict(row, insert_id=f"h{hour:02d}"))
    return rows


def test_refetching_a_partly_expired_day_keeps_the_lines_received_earlier(tmp_path):
    """11-10 06시에 01~03시 3줄을 받아 둔 일자를 12-10 08시에 다시 받으면 앞부분이 사라져 13~20시 8줄만 온다"""
    early, late = hourly_logs("2026-11-10", range(1, 4)), hourly_logs("2026-11-10", range(13, 21))
    day_args = ["--since", "20261110", "--until", "20261110"]
    assert run_main(tmp_path, *day_args, gcloud=FakeGcloud(early), now=at("2026-11-10 06:00:00")) == 0
    path = mon.cache_path(str(tmp_path), day("20261110"))
    assert (len(mon.load_cache(path)["lines"]), mon.load_cache(path)["complete"]) == (3, False)

    assert run_main(tmp_path, *day_args, gcloud=FakeGcloud(late), now=at("2026-12-10 08:00:00")) == 0
    cache = mon.load_cache(path)
    assert [line["insert_id"] for line in cache["lines"]] == [f"h{hour:02d}" for hour in (1, 2, 3, *range(13, 21))]
    assert cache["complete"] is True


def test_merge_lines_sorts_by_parsed_time_and_keeps_order_of_equal_times():
    def line(timestamp, insert_id):
        return {"timestamp": timestamp, "text": "x", "instance": "i1", "revision": None, "insert_id": insert_id}
    old = [line("2026-12-10T01:00:00.867243Z", "c"), line("2026-12-10T02:00:00Z", "d")]
    new = [line("2026-12-10T01:00:00.867Z", "b"), line("2026-12-10T02:00:00Z", "e"), line("2026-12-10T00:00:00Z", "a")]
    assert [item["insert_id"] for item in mon.merge_lines(old, new)] == ["a", "b", "c", "d", "e"]


def test_merge_lines_removes_duplicates():
    def line(insert_id, text="x", instance="i1", timestamp="2026-12-10T01:00:00Z"):
        return {"timestamp": timestamp, "text": text, "instance": instance, "revision": None, "insert_id": insert_id}
    same_id = [line("a"), line("b")]                              # 내용이 같아도 insert_id 가 다르면 다른 줄
    assert mon.merge_lines(same_id, [line("b"), line("a")]) == same_id
    without_id = [line(None), line(None, text="y"), line(None, instance="i2"), line("")]
    more = [line(None), line(None, timestamp="2026-12-10T01:00:01Z")]
    assert mon.merge_lines(without_id, more) == [*without_id[:3], more[1]]


def test_merge_lines_keeps_strange_lines_at_the_end():
    """손으로 고친 캐시: 시각을 읽을 수 없거나 insert_id 가 목록이어도 줄을 버리거나 멈추지 않는다"""
    strange = [{"timestamp": None, "text": 5, "instance": ["x"], "insert_id": ["a"]}, {}]
    good = hourly_logs("2026-12-10", [1])
    assert mon.merge_lines(strange, good + good) == good + strange


def test_zero_line_day_is_incomplete_and_fetched_again(tmp_path):
    logs = two_instance_logs()
    assert run_main(tmp_path, *ONE_DAY, gcloud=FakeGcloud()) == 0
    path = mon.cache_path(str(tmp_path), day("20261210"))
    assert (mon.load_cache(path)["lines"], mon.load_cache(path)["complete"]) == ([], False)
    again = FakeGcloud(logs.rows)                                # gcloud 설정을 고친 뒤 옵션 없이 다시 실행
    assert run_main(tmp_path, *ONE_DAY, gcloud=again) == 0
    assert again.days == ["20261210"]
    assert (len(mon.load_cache(path)["lines"]), mon.load_cache(path)["complete"]) == (len(logs.rows), True)


def test_zero_new_lines_do_not_complete_a_half_received_day(tmp_path, caplog):
    """낮에 일부만 받아 둔 일자를 설정이 틀린 채 다시 받아 0줄이 온 경우. 완료로 치면 나머지 줄을 다시 받지 않게 된다"""
    logs = two_instance_logs()
    path = write_cache(tmp_path, "20261210", by_time(logs.rows)[:4], complete=False, fetched_at="2026-12-10T22:41:00Z")
    before = read_bytes(path)
    assert run_main(tmp_path, *ONE_DAY, gcloud=FakeGcloud()) == 0
    assert read_bytes(path) == before                            # 받은 시각도 그대로 (이번에 받은 것이 없다)
    assert "받은 줄이 없어 기존 캐시(4줄)를 그대로 둡니다" in caplog.text
    assert run_main(tmp_path, *ONE_DAY, gcloud=FakeGcloud(logs.rows)) == 0
    assert (mon.load_cache(path)["lines"], mon.load_cache(path)["complete"]) == (by_time(logs.rows), True)


def test_zero_new_lines_keep_a_complete_day_complete(tmp_path):
    logs = two_instance_logs()
    path = write_cache(tmp_path, "20261210", by_time(logs.rows), complete=True)
    before = read_bytes(path)
    assert run_main(tmp_path, *ONE_DAY, "--refetch", gcloud=FakeGcloud()) == 0
    assert read_bytes(path) == before


def test_expired_zero_line_cache_is_not_requested_and_is_reported(tmp_path, capsys):
    write_cache(tmp_path, "20261101", [], complete=False, service=SERVICE)
    gcloud = FakeGcloud()
    args = ["--since", "20261101", "--until", "20261101"]
    assert run_main(tmp_path, *args, gcloud=gcloud) == 0
    assert gcloud.commands == []
    assert "받았지만 0줄: 1일 (20261101)" in capsys.readouterr().out
    assert run_main(tmp_path, *args, "--format", "json", gcloud=gcloud) == 0
    period = json.loads(capsys.readouterr().out)["period"]
    assert (period["days_with_data"], period["days_with_no_lines"], period["days_without_data"]) == (1, ["20261101"], [])


def test_zero_line_cache_of_another_service_does_not_block(tmp_path):
    """--service 오타로 한 번 돌려 0줄 캐시가 남은 뒤 올바른 서비스로 다시 실행"""
    logs = two_instance_logs()
    assert run_main(tmp_path, *ONE_DAY, "--service", "tech-news-sumarize", gcloud=FakeGcloud()) == 0
    path = mon.cache_path(str(tmp_path), day("20261210"))
    assert mon.load_cache(path)["service"] == "tech-news-sumarize"
    gcloud = FakeGcloud(logs.rows)
    assert run_main(tmp_path, *ONE_DAY, gcloud=gcloud) == 0
    assert gcloud.days == ["20261210"]
    cache = mon.load_cache(path)
    assert (cache["service"], cache["lines"], cache["complete"]) == (SERVICE, by_time(logs.rows), True)


def test_zero_line_cache_of_another_service_counts_as_no_data_offline(tmp_path, capsys):
    path = write_cache(tmp_path, "20261210", [], complete=True, service="other")
    before = read_bytes(path)
    assert run_main(tmp_path, *ONE_DAY, "--offline", "--format", "json") == 0
    assert json.loads(capsys.readouterr().out)["period"]["days_without_data"] == ["20261210"]
    assert read_bytes(path) == before


def test_cache_with_lines_of_another_service_stops_before_fetching(tmp_path, caplog):
    """줄이 있는 캐시가 하나라도 다른 서비스의 것이면 아무 일자도 받지 않고 멈춘다 (0줄 캐시는 사유에 넣지 않음)"""
    path = write_cache(tmp_path, "20261210", two_instance_logs().rows, service="other")
    write_cache(tmp_path, "20261211", [], service="other")
    before, gcloud = read_bytes(path), FakeGcloud()
    assert run_main(tmp_path, "--since", "20261209", "--until", "20261211", "--refetch", gcloud=gcloud) == 1
    assert gcloud.commands == [] and read_bytes(path) == before
    assert "20261210" in caplog.text and "20261211" not in caplog.text


# ============================================================
# 최근 7일 표시, 인자·입력 견고함
# ============================================================

@pytest.mark.parametrize("first, expected_from", [
    ("2026-12-17 22:40:00", "2026-12-18"),                       # 받은 로그가 3일치
    ("2026-12-13 22:40:00", "2026-12-14"),                       # 정확히 7일치
    ("2026-12-12 22:40:00", "2026-12-14"),                       # 8일치: 7일로 자른다
])
def test_recent_period_starts_no_earlier_than_the_first_log(first, expected_from):
    logs = Logs()
    for index, start in enumerate((first, "2026-12-19 22:40:00")):
        logs.batch(at(start), "tweet", [("a", 5, [(10, url("a", index), None)])], instance=f"i{index}")
    trend = mon.analyze(logs.rows)["trend"]
    assert (trend["recent"]["from"], trend["recent"]["to"]) == (expected_from, "2026-12-20")
    assert trend["recent"]["attempts"] + trend["before"]["attempts"] == 2
    assert f"최근 7일({expected_from[5:]} ~ 12-20)" in mon.format_text(mon.analyze(logs.rows))


@pytest.mark.parametrize("args", [
    ["--days", "3651"], ["--days", "1000000"], ["--days", "9" * 30], ["--since", "00010101", "--until", "20261210"]])
def test_too_long_period_exits_2(tmp_path, capsys, args):
    with pytest.raises(SystemExit) as raised:
        run_main(tmp_path, *args)
    assert raised.value.code == 2
    assert "3650" in capsys.readouterr().err


def test_longest_period_is_accepted(tmp_path, capsys):
    assert run_main(tmp_path, "--days", "3650", "--offline", "--format", "json") == 0
    assert json.loads(capsys.readouterr().out)["period"]["days"] == 3650


@pytest.mark.parametrize("change", [
    {"text": 5}, {"text": ["긴 글을 발견했습니다"]}, {"text": {"a": 1}}, {"insert_id": ["x"]}, {"insert_id": {"a": 1}},
    {"instance": ["i1"]}, {"instance": {"a": 1}}])
def test_strange_cache_lines_are_skipped_and_counted(tmp_path, capsys, change):
    logs = two_instance_logs()
    expected = mon.analyze(logs.rows)
    strange = {**logs.rows[3], "insert_id": "strange", **change}
    write_cache(tmp_path, "20261210", [strange, *logs.rows])
    assert run_main(tmp_path, *ONE_DAY, "--offline", "--format", "json") == 0
    report = json.loads(capsys.readouterr().out)
    assert report["summary"] == {**expected["summary"], "skipped_lines": 1}
    assert report["timeouts"] == expected["timeouts"]


# ============================================================
# 독립 재검증 보강: 합치기·경고·기간 상한의 경계
# ============================================================

def test_merge_lines_keeps_the_cached_line_for_the_same_insert_id():
    cached = hourly_logs("2026-12-10", [1])
    received = [dict(cached[0], text="다시 받은 내용")]
    assert mon.merge_lines(cached, received) == cached


def test_line_limit_is_judged_by_the_received_lines_not_the_merged_ones(tmp_path, caplog):
    """캐시가 상한보다 많아도 이번에 받은 줄이 상한보다 적으면 잘린 것이 아니다"""
    logs = two_instance_logs()
    path = write_cache(tmp_path, "20261210", by_time(logs.rows))
    assert run_main(tmp_path, *ONE_DAY, "--refetch", "--limit-per-day", "5", gcloud=FakeGcloud(logs.rows[:3])) == 0
    assert mon.load_cache(path)["complete"] is True
    assert "상한" not in caplog.text


def test_same_number_of_lines_received_again_is_not_warned_as_fewer(tmp_path, caplog):
    logs = two_instance_logs()
    write_cache(tmp_path, "20261210", by_time(logs.rows))
    assert run_main(tmp_path, *ONE_DAY, "--refetch", gcloud=FakeGcloud(logs.rows)) == 0
    assert "적습니다" not in caplog.text


def test_day_with_cached_lines_is_not_warned_as_having_no_line(tmp_path, caplog):
    write_cache(tmp_path, "20261210", two_instance_logs().rows, complete=False)
    assert run_main(tmp_path, *ONE_DAY, gcloud=FakeGcloud()) == 0
    assert "받은 줄이 없습니다" not in caplog.text


def test_since_until_period_limit_is_exactly_3650_days(tmp_path, capsys):
    until = day("20261210")
    longest = f"{until - dt.timedelta(days=3649):%Y%m%d}"
    too_long = f"{until - dt.timedelta(days=3650):%Y%m%d}"
    assert run_main(tmp_path, "--since", longest, "--until", "20261210", "--offline", "--format", "json") == 0
    assert json.loads(capsys.readouterr().out)["period"]["days"] == 3650
    with pytest.raises(SystemExit) as raised:
        run_main(tmp_path, "--since", too_long, "--until", "20261210", "--offline")
    assert raised.value.code == 2


def test_incomplete_day_label_in_text_report(tmp_path, capsys):
    write_cache(tmp_path, "20261210", two_instance_logs().rows, complete=False)
    assert run_main(tmp_path, *ONE_DAY, "--offline") == 0
    assert "미완료(보존 기간 안이면 다음 실행 때 다시 받음): 1일 (20261210)" in capsys.readouterr().out


@pytest.mark.parametrize("ymd", ["20261210", "20261112"], ids=["within_retention", "partly_expired"])
@pytest.mark.parametrize("complete", [True, False])
def test_zero_new_lines_leave_the_cache_with_a_single_warning(tmp_path, caplog, ymd, complete):
    """합치지 않으므로 "합칩니다" 라고 하지 않는다. 보존 기간 경계의 일자여도 경고는 한 줄뿐이다"""
    path = write_cache(tmp_path, ymd, two_instance_logs().rows[:4], complete=complete)
    before = read_bytes(path)
    with caplog.at_level(logging.WARNING):
        assert run_main(tmp_path, "--since", ymd, "--until", ymd, "--refetch", gcloud=FakeGcloud()) == 0
    warned = [record.getMessage() for record in caplog.records if record.levelno >= logging.WARNING]
    assert len(warned) == 1
    assert warned[0].startswith(f"[{ymd}] 받은 줄이 없어 기존 캐시(4줄)를 그대로 둡니다(완료 여부도 바꾸지 않음).")
    assert "--service" in warned[0] and "합칩니다" not in warned[0]
    assert read_bytes(path) == before


@pytest.mark.parametrize("complete", [True, False])
def test_zero_line_cache_is_rewritten_as_incomplete_when_zero_lines_come_again(tmp_path, complete):
    """지킬 줄이 없는 캐시는 그대로 두지 않는다. 이번에 받은 시각의 미완료 0줄 캐시로 저장한다"""
    path = write_cache(tmp_path, "20261210", [], complete=complete)
    assert run_main(tmp_path, *ONE_DAY, "--refetch", gcloud=FakeGcloud()) == 0
    cache = mon.load_cache(path)
    assert (cache["lines"], cache["complete"], cache["fetched_at"]) == ([], False, "2026-12-12T03:00:00Z")
