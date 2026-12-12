"""
src/services/tweet_history_import.py 단위 테스트

다른 장비에서 수집한 tweet_scrapper_history 결과(state/ 와 일자 폴더)를 작업 폴더에 합치는 도구를 확인한다.
X(Selenium)와 GCS 에는 접속하지 않는다. 파일은 tmp_path 에만 쓰고, 저장소 data/ 폴더는 바뀌지 않아야 한다.
"""
import os
import sys
import site
import json
import fcntl
import shutil
import subprocess
import datetime as dt

import pytest

src_path = os.path.dirname(__file__)
pjt_home_path = os.path.abspath(os.path.join(src_path, os.pardir))
site.addsitedir(pjt_home_path)

from src.services import tweet_scrapper_history as hist
from src.services import tweet_history_import as imp
from src.services import tweet_scrapper_post as tsp

USER = "kakashiii111"
USER2 = "mems6934"
FIXED_NOW = dt.datetime(2026, 12, 12, 5, 0, 0, tzinfo=dt.timezone.utc)
BACKUP_STAMP = "20261212T050000Z"
UPDATED_AT = "2026-12-11T05:00:00Z"
REPO_DATA_DIR = os.path.join(pjt_home_path, "data")


# ------------------------------------------------------------------ 안전장치


def snapshot_tree(path):
    """폴더 아래 모든 파일의 (경로, 내용). 폴더가 없으면 None"""
    if not os.path.exists(path):
        return None
    result = {}
    for root, _dirs, files in os.walk(path):
        for name in files:
            full = os.path.join(root, name)
            with open(full, "rb") as f:
                result[os.path.relpath(full, path)] = f.read()
    return result


def snapshot_without_lock(path):
    """snapshot_tree 에서 --execute 가 만드는 잠금 파일(run.lock, 내용 없음)을 뺀 것"""
    result = snapshot_tree(path)
    if result is not None:
        result.pop("run.lock", None)
    return result


def snapshot_stat(path):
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
    before = snapshot_stat(REPO_DATA_DIR)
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
    monkeypatch.setattr(hist.time, "sleep", lambda seconds: None)

    yield

    assert forbidden == []
    assert snapshot_stat(REPO_DATA_DIR) == before, "저장소 data/ 아래에 파일이 생기거나 바뀌었다"


# ------------------------------------------------------------------ 테스트 도우미


def make_post(user, ymd, n=1, text=None):
    day = f"{ymd[:4]}-{ymd[4:6]}-{ymd[6:]}"
    return {"url": f"https://x.com/{user}/status/{ymd}{n:02d}", "id": f"{ymd}{n:02d}",
            "created_at": f"{day}T12:{n:02d}:00.000Z", "text": text if text is not None else f"본문 {ymd} {n}",
            "image_urls": []}


def entry(status="ok", posts=None, gcs="none", include_replies=False, **extra):
    if posts is None:
        posts = 1 if status == "ok" else 0
    value = hist.make_state_entry(status, posts, gcs, UPDATED_AT, include_replies=include_replies)
    value.update(extra)
    return value


class Dirs:
    def __init__(self, tmp_path):
        self.source = str(tmp_path / "source")
        self.target = str(tmp_path / "target")

    def state_file(self, side, user=USER):
        return hist.state_path(user, getattr(self, side))

    def posts_file(self, side, ymd, user=USER):
        return hist.local_posts_path(user, ymd, getattr(self, side))

    def write_state(self, side, entries, user=USER, user_value=None):
        """tweet_scrapper_history.save_state 로 상태 파일을 쓴다 (배치가 만든 형식 그대로)"""
        os.makedirs(os.path.join(getattr(self, side), "state"), exist_ok=True)
        hist.save_state(self.state_file(side, user), user, entries)
        if user_value is not None:
            with open(self.state_file(side, user), encoding="utf-8") as f:
                obj = json.load(f)
            obj["user"] = user_value
            with open(self.state_file(side, user), "w", encoding="utf-8") as f:
                json.dump(obj, f)

    def write_raw_state(self, side, text, user=USER):
        path = self.state_file(side, user)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)

    def write_posts(self, side, ymd, posts, user=USER):
        hist.save_local_posts(self.posts_file(side, ymd, user), posts)

    def write_raw_posts(self, side, ymd, text, user=USER):
        path = self.posts_file(side, ymd, user)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)

    def entries(self, side="target", user=USER):
        with open(self.state_file(side, user), encoding="utf-8") as f:
            obj = json.load(f)
        assert obj["user"] == user
        return obj["dates"]

    def read_posts(self, side, ymd, user=USER):
        with open(self.posts_file(side, ymd, user), encoding="utf-8") as f:
            return json.load(f)["data"]

    def run(self, *extra, source=None, target=None):
        argv = ["--source", source or self.source, "--target", target or self.target] + list(extra)
        return imp.main(argv)

    def backups(self, user=USER):
        state_dir = os.path.join(self.target, "state")
        if not os.path.isdir(state_dir):
            return []
        return sorted(name for name in os.listdir(state_dir) if name.startswith(f"{user}.json.bak_"))


@pytest.fixture
def d(tmp_path):
    return Dirs(tmp_path)


# ------------------------------------------------------------------ 1. 신규 채택


def test_new_dates_are_adopted_with_posts_files_and_target_entries_are_kept(d):
    """target 에 없는 일자는 source 항목을 그대로 채택하고, ok 는 게시글 파일을 복사한다. target 의 다른 일자는 그대로 둔다."""
    posts = [make_post(USER, "20260101", 1), make_post(USER, "20260101", 2, text="한글 본문")]
    source_entries = {"20260101": entry("ok", 2), "20260102": entry("empty"),
                      "20260103": entry("error", detail="boom"), "20260104": entry("incomplete", detail="limit")}
    d.write_state("source", source_entries)
    d.write_posts("source", "20260101", posts)
    target_entries = {"20260612": entry("ok", 1), "20260613": entry("empty")}
    d.write_state("target", target_entries)
    d.write_posts("target", "20260612", [make_post(USER, "20260612")])

    assert d.run("--execute") == 0

    assert d.entries() == {**target_entries, **source_entries}
    assert d.read_posts("target", "20260101") == posts
    assert d.read_posts("target", "20260612") == [make_post(USER, "20260612")]
    with open(d.posts_file("source", "20260101"), "rb") as a, open(d.posts_file("target", "20260101"), "rb") as b:
        assert a.read() == b.read()
    assert not os.path.exists(d.posts_file("target", "20260102"))


def test_target_without_state_file_or_folder_gets_everything(d):
    d.write_state("source", {"20260101": entry("ok"), "20260102": entry("empty")})
    d.write_posts("source", "20260101", [make_post(USER, "20260101")])
    assert not os.path.exists(d.target)

    assert d.run("--execute") == 0
    assert d.entries() == {"20260101": entry("ok"), "20260102": entry("empty")}
    assert d.read_posts("target", "20260101") == [make_post(USER, "20260101")]
    assert d.backups() == []  # 백업할 상태 파일이 없었다


def test_rerun_is_idempotent_and_makes_no_new_backup(d, caplog):
    d.write_state("source", {"20260101": entry("ok"), "20260102": entry("empty")})
    d.write_posts("source", "20260101", [make_post(USER, "20260101")])
    d.write_state("target", {"20260612": entry("ok")})
    assert d.run("--execute") == 0
    assert d.backups() == [f"{USER}.json.bak_{BACKUP_STAMP}"]
    after_first = snapshot_tree(d.target)

    with caplog.at_level("INFO"):
        assert d.run("--execute") == 0
    assert snapshot_tree(d.target) == after_first  # run.lock 은 첫 실행에서 이미 생김
    assert "변화 없음 2건 (같음 2" in caplog.text


# ------------------------------------------------------------------ 2. 단계 우선순위


@pytest.mark.parametrize("source_entry,target_entry,expected", [
    (entry("ok", gcs="uploaded"), entry("ok", gcs="none"), "source"),
    (entry("ok", gcs="none"), entry("ok", gcs="uploaded"), "target"),
    (entry("ok", gcs="skipped"), entry("ok", gcs="none"), "source"),
    (entry("ok"), entry("error"), "source"),
    (entry("ok"), entry("incomplete"), "source"),
    (entry("empty"), entry("error"), "source"),
    (entry("empty"), entry("incomplete"), "source"),
    (entry("error"), entry("ok"), "target"),
    (entry("incomplete"), entry("empty"), "target"),
    (entry("empty"), entry("ok", gcs="merged"), "target"),
], ids=["gcs 반영 > none", "target gcs 반영", "skipped > none", "ok > error", "ok > incomplete",
        "empty > error", "empty > incomplete", "error < ok", "incomplete < empty", "empty < gcs 반영"])
def test_more_finished_entry_wins(d, source_entry, target_entry, expected):
    ymd = "20260301"
    d.write_state("source", {ymd: source_entry})
    d.write_state("target", {ymd: target_entry})
    d.write_posts("source", ymd, [make_post(USER, ymd)])
    if target_entry["status"] == "ok":
        d.write_posts("target", ymd, [make_post(USER, ymd)])

    assert d.run("--execute") == 0
    assert d.entries()[ymd] == (source_entry if expected == "source" else target_entry)
    if expected == "source" and source_entry["status"] == "ok":
        assert d.read_posts("target", ymd) == [make_post(USER, ymd)]


def test_update_over_error_copies_posts_file(d):
    d.write_state("source", {"20260301": entry("ok", 2)})
    d.write_posts("source", "20260301", [make_post(USER, "20260301", 1), make_post(USER, "20260301", 2)])
    d.write_state("target", {"20260301": entry("error", detail="x")})
    assert d.run("--execute") == 0
    assert d.entries()["20260301"] == entry("ok", 2)
    assert len(d.read_posts("target", "20260301")) == 2


def test_entry_stage_and_judge_entry_rules():
    assert imp.entry_stage(entry("ok", gcs="uploaded")) > imp.entry_stage(entry("ok")) == \
        imp.entry_stage(entry("empty")) > imp.entry_stage(entry("error")) == imp.entry_stage(entry("incomplete"))
    no_gcs_key = {"status": "ok", "posts": 1}
    assert imp.entry_stage(no_gcs_key) == imp.STAGE_COLLECTED
    assert imp.judge_entry(entry("ok"), None) == (imp.RESULT_NEW, None)
    # updated_at, detail, compare 만 다르면 같은 내용이다
    assert imp.judge_entry(entry("ok", updated_at="2026-01-01T00:00:00Z", compare={"common": 1}),
                           entry("ok"))[0] == imp.RESULT_SAME


# ------------------------------------------------------------------ 3. 충돌


@pytest.mark.parametrize("source_entry,target_entry", [
    (entry("ok", 3), entry("ok", 2)),
    (entry("empty"), entry("ok")),
    (entry("error"), entry("incomplete")),
    (entry("ok", gcs="uploaded"), entry("ok", gcs="skipped")),
], ids=["ok 건수 다름", "empty vs ok", "error vs incomplete", "uploaded vs skipped"])
def test_same_stage_with_different_content_is_conflict_and_keeps_target(d, caplog, source_entry, target_entry):
    ymd = "20260301"
    d.write_state("source", {ymd: source_entry, "20260302": entry("empty")})
    d.write_state("target", {ymd: target_entry})
    d.write_posts("source", ymd, [make_post(USER, ymd, i) for i in (1, 2, 3)])
    with caplog.at_level("INFO"):
        assert d.run("--execute") == 1
    assert d.entries() == {ymd: target_entry, "20260302": entry("empty")}  # 충돌 아닌 일자는 반영
    assert not os.path.exists(d.posts_file("target", ymd))
    assert f"[{USER} {ymd}] 충돌: 같은 단계인데 내용이 다름" in caplog.text
    assert "충돌·건너뜀이 아닌 일자는 반영했습니다" in caplog.text


@pytest.mark.parametrize("source_entry,target_entry", [
    (entry("ok", include_replies=True), entry("error")),
    (entry("ok", gcs="uploaded", include_replies=False), entry("ok", include_replies=True)),
    (entry("ok"), entry("ok", include_replies=True)),
], ids=["source 가 더 끝났어도", "target 만 답글 포함", "같은 단계"])
def test_include_replies_mismatch_is_conflict(d, caplog, source_entry, target_entry):
    ymd = "20260301"
    d.write_state("source", {ymd: source_entry})
    d.write_state("target", {ymd: target_entry})
    d.write_posts("source", ymd, [make_post(USER, ymd)])
    before = snapshot_tree(d.target)
    with caplog.at_level("INFO"):
        assert d.run("--execute") == 1
    assert snapshot_without_lock(d.target) == before
    assert "답글 포함 여부가 다름" in caplog.text


def test_missing_include_replies_key_is_treated_as_false(d):
    legacy = {"status": "ok", "posts": 1, "gcs": "none", "updated_at": UPDATED_AT}
    d.write_state("source", {"20260301": legacy})
    d.write_state("target", {"20260301": entry("ok")})
    assert d.run("--execute") == 0
    assert d.entries()["20260301"] == entry("ok")
    assert d.backups() == []  # 바꿀 일자가 없으면 백업도 하지 않는다


# ------------------------------------------------------------------ 4. 게시글 파일


@pytest.mark.parametrize("broken", [None, "{not json", '{"data": "x"}', '[1, 2]', '{"data": [1]}'],
                         ids=["없음", "JSON 아님", "data 가 목록 아님", "최상위 목록", "게시글이 dict 아님"])
def test_source_posts_file_missing_or_broken_skips_that_date(d, caplog, broken):
    d.write_state("source", {"20260301": entry("ok"), "20260302": entry("ok")})
    d.write_posts("source", "20260302", [make_post(USER, "20260302")])
    if broken is not None:
        d.write_raw_posts("source", "20260301", broken)
    d.write_state("target", {"20260612": entry("ok")})

    with caplog.at_level("INFO"):
        assert d.run("--execute") == 1
    entries = d.entries()
    assert "20260301" not in entries and not os.path.exists(d.posts_file("target", "20260301"))
    assert entries["20260302"] == entry("ok") and d.read_posts("target", "20260302") == [make_post(USER, "20260302")]
    assert f"[{USER} 20260301] 건너뜀: source 게시글 파일" in caplog.text


def test_source_posts_file_broken_does_not_replace_lower_stage_target_entry(d):
    d.write_state("source", {"20260301": entry("ok")})
    d.write_raw_posts("source", "20260301", "broken")
    d.write_state("target", {"20260301": entry("error", detail="x")})
    assert d.run("--execute") == 1
    assert d.entries()["20260301"] == entry("error", detail="x")


def test_target_posts_file_with_same_posts_adopts_state_without_rewriting(d):
    posts = [make_post(USER, "20260301")]
    d.write_state("source", {"20260301": entry("ok")})
    d.write_posts("source", "20260301", posts)
    d.write_state("target", {"20260301": entry("error")})
    # 서식은 달라도(들여쓰기 없음) 게시글이 같으면 같은 파일로 본다
    d.write_raw_posts("target", "20260301", json.dumps({"data": posts}))
    with open(d.posts_file("target", "20260301"), "rb") as f:
        raw_before = f.read()

    assert d.run("--execute") == 0
    assert d.entries()["20260301"] == entry("ok")
    with open(d.posts_file("target", "20260301"), "rb") as f:
        assert f.read() == raw_before


@pytest.mark.parametrize("target_text", [
    json.dumps({"data": [make_post(USER, "20260301", 9)]}),
    "broken json",
], ids=["내용 다름", "target 파일 깨짐"])
def test_target_posts_file_differs_is_conflict_and_nothing_is_overwritten(d, caplog, target_text):
    d.write_state("source", {"20260301": entry("ok"), "20260302": entry("empty")})
    d.write_posts("source", "20260301", [make_post(USER, "20260301")])
    d.write_state("target", {"20260301": entry("incomplete")})
    d.write_raw_posts("target", "20260301", target_text)

    with caplog.at_level("INFO"):
        assert d.run("--execute") == 1
    assert d.entries() == {"20260301": entry("incomplete"), "20260302": entry("empty")}
    with open(d.posts_file("target", "20260301"), encoding="utf-8") as f:
        assert f.read() == target_text
    assert f"[{USER} 20260301] 충돌: target " in caplog.text and "덮어쓰지 않음" in caplog.text


def test_target_orphan_posts_file_without_state_entry_is_conflict(d):
    """target 에 상태 기록은 없는데 다른 내용의 게시글 파일만 있으면 덮어쓰지 않는다."""
    d.write_state("source", {"20260301": entry("ok")})
    d.write_posts("source", "20260301", [make_post(USER, "20260301")])
    d.write_posts("target", "20260301", [make_post(USER, "20260301", 5)])
    assert d.run("--execute") == 1
    assert not os.path.exists(d.state_file("target"))
    assert d.read_posts("target", "20260301") == [make_post(USER, "20260301", 5)]


def test_empty_without_posts_file_is_normal(d):
    d.write_state("source", {"20260301": entry("empty"), "20260302": entry("empty")})
    d.write_state("target", {"20260302": entry("error")})
    assert d.run("--execute") == 0
    assert d.entries() == {"20260301": entry("empty"), "20260302": entry("empty")}
    assert not os.path.exists(os.path.join(d.target, "20260301"))


def test_empty_with_stray_source_file_does_not_copy_it(d):
    d.write_state("source", {"20260301": entry("empty")})
    d.write_posts("source", "20260301", [make_post(USER, "20260301")])
    assert d.run("--execute") == 0
    assert not os.path.exists(d.posts_file("target", "20260301"))


# ------------------------------------------------------------------ 5. 미리보기


def test_preview_writes_nothing(d, caplog):
    d.write_state("source", {"20260101": entry("ok"), "20260102": entry("empty"), "20260612": entry("ok", 2)})
    d.write_posts("source", "20260101", [make_post(USER, "20260101")])
    d.write_state("target", {"20260612": entry("ok")})
    d.write_posts("target", "20260612", [make_post(USER, "20260612")])
    before_target, before_source = snapshot_tree(d.target), snapshot_tree(d.source)

    with caplog.at_level("INFO"):
        assert d.run() == 1  # 20260612 충돌
    assert snapshot_tree(d.target) == before_target and snapshot_tree(d.source) == before_source
    assert not os.path.exists(os.path.join(d.target, "run.lock"))
    assert "반영 예정(미리보기): 일자 2건 [ok 1, empty 1, incomplete 0, error 0], 게시글 파일 복사 1개" in caplog.text
    assert "미리보기라 아무것도 쓰지 않았습니다" in caplog.text
    assert "--execute 로 실행하면 충돌·건너뜀이 아닌 일자는 반영합니다" in caplog.text


def test_preview_does_not_create_missing_target(d):
    d.write_state("source", {"20260101": entry("ok")})
    d.write_posts("source", "20260101", [make_post(USER, "20260101")])
    assert d.run() == 0
    assert not os.path.exists(d.target)


def test_preview_and_execute_make_the_same_decisions(d):
    d.write_state("source", {"20260101": entry("ok"), "20260102": entry("empty"), "20260103": entry("error")})
    d.write_posts("source", "20260101", [make_post(USER, "20260101")])
    d.write_state("target", {"20260103": entry("ok")})
    d.write_posts("target", "20260103", [make_post(USER, "20260103")])
    preview = imp.run_import([USER], d.source, d.target, execute=False)
    execute = imp.run_import([USER], d.source, d.target, execute=True)
    assert [(x.ymd, x.result) for x in preview.plans[0].decisions] == \
        [(x.ymd, x.result) for x in execute.plans[0].decisions] == \
        [("20260101", "new"), ("20260102", "new"), ("20260103", "keep")]
    assert preview.exit_code == execute.exit_code == 0 and execute.copied == 1


# ------------------------------------------------------------------ 6. 백업


def test_backup_keeps_original_state_and_does_not_affect_batch(d):
    original = {"20260612": entry("ok"), "20260613": entry("error")}
    d.write_state("target", original)
    d.write_posts("target", "20260612", [make_post(USER, "20260612")])
    with open(d.state_file("target"), "rb") as f:
        original_bytes = f.read()
    d.write_state("source", {"20260101": entry("ok"), "20260613": entry("empty")})
    d.write_posts("source", "20260101", [make_post(USER, "20260101")])

    assert d.run("--execute") == 0
    assert d.backups() == [f"{USER}.json.bak_{BACKUP_STAMP}"]
    with open(os.path.join(d.target, "state", d.backups()[0]), "rb") as f:
        assert f.read() == original_bytes
    merged = {"20260101": entry("ok"), "20260612": entry("ok"), "20260613": entry("empty")}
    # 배치는 state/{user}.json 만 읽는다. 백업 파일은 유저 상태 파일로도 보지 않는다
    assert hist.load_state(hist.state_path(USER, d.target)) == merged
    assert imp.discover_users(d.target) == ([USER], [f"{USER}.json.bak_{BACKUP_STAMP}"])


def test_backup_name_does_not_overwrite_earlier_backup_in_same_second(d):
    d.write_state("target", {"20260612": entry("ok")})
    d.write_state("source", {"20260101": entry("empty")})
    assert d.run("--execute") == 0
    d.write_state("source", {"20260101": entry("empty"), "20260102": entry("empty")})
    assert d.run("--execute") == 0
    assert d.backups() == [f"{USER}.json.bak_{BACKUP_STAMP}", f"{USER}.json.bak_{BACKUP_STAMP}_1"]


def test_backup_failure_leaves_user_untouched(d, monkeypatch, caplog):
    d.write_state("target", {"20260612": entry("ok")})
    d.write_state("source", {"20260101": entry("ok")})
    d.write_posts("source", "20260101", [make_post(USER, "20260101")])
    before = snapshot_tree(d.target)

    def fail_copy(*args, **kwargs):
        raise OSError("disk full")
    monkeypatch.setattr(imp.shutil, "copy2", fail_copy)
    with caplog.at_level("INFO"):
        assert d.run("--execute") == 1
    assert snapshot_without_lock(d.target) == before
    assert "백업하지 못해" in caplog.text


# ------------------------------------------------------------------ 7. 쓰기 순서와 실패


def test_posts_files_are_written_before_state_file(d, monkeypatch):
    d.write_state("source", {"20260101": entry("ok"), "20260102": entry("ok")})
    for ymd in ("20260101", "20260102"):
        d.write_posts("source", ymd, [make_post(USER, ymd)])
    order = []
    real_save_local, real_save_state = hist.save_local_posts, hist.save_state
    monkeypatch.setattr(hist, "save_local_posts", lambda p, posts: (order.append(("posts", p)), real_save_local(p, posts)))
    monkeypatch.setattr(hist, "save_state", lambda p, u, e: (order.append(("state", p)), real_save_state(p, u, e)))
    assert d.run("--execute") == 0
    assert [kind for kind, _ in order] == ["posts", "posts", "state"]


def test_posts_copy_failure_skips_that_date_only(d, monkeypatch, caplog):
    d.write_state("source", {"20260101": entry("ok"), "20260102": entry("ok")})
    for ymd in ("20260101", "20260102"):
        d.write_posts("source", ymd, [make_post(USER, ymd)])
    real = hist.save_local_posts

    def flaky(path, posts):
        if "20260101" in path:
            raise OSError("permission denied")
        return real(path, posts)
    monkeypatch.setattr(hist, "save_local_posts", flaky)
    with caplog.at_level("INFO"):
        assert d.run("--execute") == 1
    assert d.entries() == {"20260102": entry("ok")}  # 상태가 없는 파일을 가리키지 않는다
    assert f"[{USER} 20260101] 건너뜀: 게시글 파일을 복사하지 못함" in caplog.text


def test_state_save_failure_keeps_old_state(d, monkeypatch, caplog):
    d.write_state("target", {"20260612": entry("ok")})
    d.write_state("source", {"20260101": entry("ok")})
    d.write_posts("source", "20260101", [make_post(USER, "20260101")])

    def fail(*args, **kwargs):
        raise OSError("read-only file system")
    monkeypatch.setattr(hist, "save_state", fail)
    with caplog.at_level("INFO"):
        assert d.run("--execute") == 1
    assert d.entries() == {"20260612": entry("ok")}
    assert "상태 파일을 저장하지 못함" in caplog.text


# ------------------------------------------------------------------ 8. 잠금


def hold_lock(target):
    os.makedirs(target, exist_ok=True)
    f = open(os.path.join(target, "run.lock"), "w")
    fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    return f


def test_execute_while_locked_exits_1_and_writes_nothing(d, caplog):
    d.write_state("source", {"20260101": entry("ok")})
    d.write_posts("source", "20260101", [make_post(USER, "20260101")])
    d.write_state("target", {"20260612": entry("ok")})
    lock = hold_lock(d.target)
    try:
        before = snapshot_tree(d.target)
        with caplog.at_level("INFO"):
            assert d.run("--execute") == 1
        assert snapshot_tree(d.target) == before
        assert "이미 실행 중입니다" in caplog.text
    finally:
        lock.close()
    assert d.run("--execute") == 0
    assert "20260101" in d.entries()


def test_lock_is_released_after_execute(d):
    d.write_state("source", {"20260101": entry("empty")})
    assert d.run("--execute") == 0
    hold_lock(d.target).close()  # 잠금이 남아 있으면 BlockingIOError


def test_lock_file_is_the_one_the_batch_script_locks():
    with open(os.path.join(pjt_home_path, "scripts", "run_tweet_scrapper_history.sh"), encoding="utf-8") as f:
        script = f.read()
    assert imp.LOCK_FILE_NAME == "run.lock"
    assert 'WORK_DIR="$PJT_HOME/data/tweet_history"' in script and 'exec 9> "$WORK_DIR/run.lock"' in script


# ------------------------------------------------------------------ 9. 인자와 유저


def test_source_equal_to_target_is_rejected(d, tmp_path):
    d.write_state("source", {"20260101": entry("ok")})
    d.write_posts("source", "20260101", [make_post(USER, "20260101")])
    before = snapshot_tree(d.source)
    assert d.run("--execute", target=d.source) == 1
    assert d.run("--execute", target=d.source + os.sep) == 1
    assert d.run("--execute", target=os.path.join(d.source, "state", os.pardir)) == 1
    link = str(tmp_path / "link")
    os.symlink(d.source, link)
    assert d.run("--execute", target=link) == 1
    assert snapshot_tree(d.source) == before


def test_default_target_is_work_dir(d):
    d.write_state("source", {"20260101": entry("empty")})
    assert imp.main(["--source", d.source, "--execute"]) == 0
    assert hist.load_state(hist.state_path(USER, hist.WORK_DIR)) == {"20260101": entry("empty")}


@pytest.mark.parametrize("argv", [
    [],
    ["--source"],
    ["--source", "/nonexistent/tweet_history_import"],
    ["--source", "SOURCE", "--usernames", "bad name"],
    ["--source", "SOURCE", "--usernames", ",,"],
    ["--source", "SOURCE", "--unknown"],
], ids=["source 없음", "source 값 없음", "없는 폴더", "아이디 형식", "빈 아이디", "모르는 옵션"])
def test_bad_args_exit_1_without_writing(d, argv):
    d.write_state("source", {"20260101": entry("empty")})
    argv = [d.source if a == "SOURCE" else a for a in argv]
    assert imp.main(argv + ["--target", d.target, "--execute"]) == 1
    assert not os.path.exists(d.target)


def test_source_without_state_folder_or_user_files_is_rejected(d, tmp_path):
    os.makedirs(d.source)
    assert d.run("--execute") == 1
    os.makedirs(os.path.join(d.source, "state"))
    with open(os.path.join(d.source, "state", f"{USER}.pilot_20261211.json"), "w") as f:
        f.write("{}")
    assert d.run("--execute") == 1
    assert not os.path.exists(d.target)


def test_help_returns_0(capsys):
    assert imp.main(["--help"]) == 0
    assert "--source" in capsys.readouterr().out


def test_users_are_discovered_from_source_state_ignoring_other_files(d, caplog):
    d.write_state("source", {"20260101": entry("empty")}, user=USER)
    d.write_state("source", {"20260102": entry("empty")}, user=USER2)
    state_dir = os.path.join(d.source, "state")
    for name in (f"{USER}.pilot_20261211.json", f"{USER}.json.bak_20261211T000000Z", f"._{USER}.json",
                 f"{USER}.json.123.tmp", "notes.txt"):
        with open(os.path.join(state_dir, name), "w") as f:
            f.write("garbage")
    with caplog.at_level("INFO"):
        assert d.run("--execute") == 0
    assert d.entries(user=USER) == {"20260101": entry("empty")}
    assert d.entries(user=USER2) == {"20260102": entry("empty")}
    assert sorted(os.listdir(os.path.join(d.target, "state"))) == [f"{USER}.json", f"{USER2}.json"]
    assert "무시한 파일 5개" in caplog.text


def test_usernames_filter_only_imports_given_users(d):
    d.write_state("source", {"20260101": entry("empty")}, user=USER)
    d.write_state("source", {"20260102": entry("empty")}, user=USER2)
    assert d.run("--usernames", USER2, "--execute") == 0
    assert not os.path.exists(d.state_file("target", USER))
    assert d.entries(user=USER2) == {"20260102": entry("empty")}


def test_usernames_with_missing_source_state_is_error_but_others_are_imported(d, caplog):
    d.write_state("source", {"20260101": entry("empty")}, user=USER)
    with caplog.at_level("INFO"):
        assert d.run("--usernames", f"{USER},{USER2}", "--execute") == 1
    assert d.entries(user=USER) == {"20260101": entry("empty")}
    assert f"[{USER2}] 이 유저는 건너뜁니다: source 에 상태 파일이 없음" in caplog.text


def test_user_value_mismatch_in_source_skips_that_user(d, caplog):
    d.write_state("source", {"20260101": entry("empty")}, user=USER, user_value=USER2)
    d.write_state("source", {"20260102": entry("empty")}, user=USER2)
    with caplog.at_level("INFO"):
        assert d.run("--execute") == 1
    assert not os.path.exists(d.state_file("target", USER))
    assert d.entries(user=USER2) == {"20260102": entry("empty")}
    assert f"[{USER}] 이 유저는 건너뜁니다: source 상태 파일의 user 값('{USER2}')이 파일 이름의 유저({USER})와 다름" \
        in caplog.text
    assert "건너뛴 유저 1명" in caplog.text


@pytest.mark.parametrize("side", ["source", "target"])
@pytest.mark.parametrize("text", [
    "{broken",
    "[]",
    json.dumps({"user": USER, "dates": []}),
    json.dumps({"user": USER, "dates": {"2026-01-01": {"status": "ok"}}}),
    json.dumps({"user": USER, "dates": {"20260230": {"status": "ok"}}}),
    json.dumps({"user": USER, "dates": {"20260101": "ok"}}),
    json.dumps({"user": USER, "dates": {"20260101": {"status": "done"}}}),
    json.dumps({"user": USER, "dates": {"20260101": {"status": "ok", "gcs": "sent"}}}),
    json.dumps({"dates": {}}),
], ids=["JSON 아님", "목록", "dates 목록", "일자 형식", "없는 일자", "항목 문자열", "모르는 status", "모르는 gcs",
        "user 없음"])
def test_broken_state_file_skips_user_and_leaves_target_untouched(d, side, text):
    good = {"20260101": entry("empty")}
    if side == "source":
        d.write_raw_state("source", text)
        d.write_state("target", {"20260612": entry("ok")})
    else:
        d.write_state("source", good)
        d.write_raw_state("target", text)
    before = snapshot_tree(d.target)
    assert d.run("--execute") == 1
    assert snapshot_without_lock(d.target) == before


def test_target_user_value_mismatch_skips_user(d):
    d.write_state("source", {"20260101": entry("empty")})
    d.write_state("target", {"20260612": entry("ok")}, user_value="someone")
    assert d.run("--execute") == 1
    with open(d.state_file("target"), encoding="utf-8") as f:
        assert json.load(f)["user"] == "someone"


# ------------------------------------------------------------------ 10. 통합: 서버 + 맥북 -> --execute


class FakeCollector:
    """SearchCollector 와 같은 인터페이스. results: (user, ymd) -> CollectResult (없으면 게시글 1건 ok)"""

    def __init__(self, results=None):
        self.results = results or {}
        self.calls = []
        self.started = 0
        self.closed = 0

    def start(self):
        self.started += 1
        return True

    def collect_day(self, user, ymd, include_replies=False):
        self.calls.append((user, ymd))
        return self.results.get((user, ymd)) or hist.CollectResult(hist.STATUS_OK, posts=[make_post(user, ymd)])

    def abort(self, tag, reason):
        raise AssertionError("abort 가 불리면 안 된다")

    def close(self):
        self.closed += 1


class FakeStore:
    """GcsHistoryStore 와 같은 인터페이스의 메모리 저장소 (처음에는 비어 있음)"""

    def __init__(self):
        self.files = {}
        self.uploads = []
        self.cookie_calls = 0

    def download_cookies(self):
        self.cookie_calls += 1
        return True

    def read_posts(self, ymd, user):
        entry_ = self.files.get((ymd, user))
        return None if entry_ is None else hist.GcsPostsFile(posts=entry_[0], generation=entry_[1])

    def upload_posts(self, ymd, user, content, if_generation_match):
        assert if_generation_match == 0 and (ymd, user) not in self.files
        self.uploads.append((user, ymd))
        self.files[(ymd, user)] = (json.loads(content.decode("utf-8"))["data"], 1)
        return f"gs://fake/news_data/{ymd}/{user}_posts.json"


def date_range(start, end):
    first, last = hist.parse_ymd(start), hist.parse_ymd(end)
    return [(first + dt.timedelta(days=i)).strftime("%Y%m%d") for i in range((last - first).days + 1)]


def collect_preview_no_gcs(work_dir, users, dates):
    """tweet_scrapper_history 를 --no-gcs 미리보기로 돌려 그 형식 그대로의 작업 폴더를 만든다. (3일에 1일은 empty)"""
    results = {(user, ymd): hist.CollectResult(hist.STATUS_EMPTY)
               for user in users for i, ymd in enumerate(dates) if i % 3 == 2}
    collector = FakeCollector(results)
    summary = hist.run_history(users, dates, collector, None, execute=False, local_cookies=True, no_gcs=True,
                               work_dir=work_dir, sleep=lambda s: None, uniform=lambda a, b: 0,
                               now=lambda: FIXED_NOW)
    assert summary.exit_code == 0 and len(collector.calls) == len(users) * len(dates)
    return {(user, ymd) for user in users for ymd in dates if (user, ymd) not in results}


def test_server_and_macbook_results_merged_then_execute_uploads_all_ok_days_without_search(tmp_path, monkeypatch,
                                                                                          caplog):
    """
    서버(20260612~20261211)와 맥북(20260101~20260611, --no-gcs)이 각각 미리보기로 수집한 뒤, 맥북 결과를 tar 처럼
    state/ 와 2026* 일자 폴더만 옮겨 서버 작업 폴더에 합친다. 이어서 서버에서 20260101~20261211 을 --execute 로
    돌리면 두 구간의 ok 날이 모두 검색·쿠키·브라우저 없이 올라가고 empty 날은 건너뛴다.
    """
    users = [USER, USER2]
    server, macbook = str(tmp_path / "server_tweet_history"), str(tmp_path / "macbook_tweet_history")
    server_ok = collect_preview_no_gcs(server, users, date_range("20260612", "20261211"))
    macbook_ok = collect_preview_no_gcs(macbook, users, date_range("20260101", "20260611"))
    os.makedirs(os.path.join(macbook, "logs"))

    # tar 로 옮긴 것처럼: state/ 와 2026* 일자 폴더만 (logs 제외)
    imported = str(tmp_path / "tweet_history_import_20261212")
    shutil.copytree(os.path.join(macbook, "state"), os.path.join(imported, "state"))
    for name in os.listdir(macbook):
        if name.startswith("2026"):
            shutil.copytree(os.path.join(macbook, name), os.path.join(imported, name))

    before_preview = snapshot_tree(server)
    with caplog.at_level("INFO"):
        assert imp.main(["--source", imported, "--target", server, "--usernames", ",".join(users)]) == 0
        assert snapshot_tree(server) == before_preview  # 미리보기는 아무것도 쓰지 않는다
        assert imp.main(["--source", imported, "--target", server, "--usernames", ",".join(users),
                         "--execute"]) == 0
    assert "충돌 0건, 건너뜀 0건" in caplog.text
    for user in users:
        assert os.path.exists(os.path.join(server, "state", f"{user}.json.bak_{BACKUP_STAMP}"))

    monkeypatch.setattr(hist, "WORK_DIR", server)
    collector, store = FakeCollector(), FakeStore()
    argv = ["--usernames", ",".join(users), "--start-ymd", "20260101", "--end-ymd", "20261211", "--execute",
            "--delay-min", "0", "--delay-max", "0"]
    assert hist.main(argv, collector=collector, store=store) == 0

    assert collector.calls == [] and collector.started == 0 and store.cookie_calls == 0
    assert set(store.uploads) == server_ok | macbook_ok
    assert len(store.uploads) == len(server_ok | macbook_ok)
    assert any(ymd <= "20260611" for _, ymd in store.uploads) and any(ymd >= "20260612" for _, ymd in store.uploads)
    for user, ymd in store.uploads:
        assert store.files[(ymd, user)][0] == [make_post(user, ymd)]
    for user in users:
        entries = hist.load_state(hist.state_path(user, server))
        assert len(entries) == len(date_range("20260101", "20261211"))
        assert {ymd for ymd, e in entries.items() if e["gcs"] == "uploaded"} == \
            {ymd for u, ymd in server_ok | macbook_ok if u == user}
        assert all(e["status"] == "empty" for e in entries.values() if e["gcs"] == "none")


def test_preview_import_of_macbook_results_leaves_server_folder_unchanged(tmp_path):
    users = [USER, USER2]
    server, macbook = str(tmp_path / "server"), str(tmp_path / "macbook")
    collect_preview_no_gcs(server, users, date_range("20260612", "20260620"))
    collect_preview_no_gcs(macbook, users, date_range("20260601", "20260611"))
    before = snapshot_tree(server)
    assert imp.main(["--source", macbook, "--target", server]) == 0
    assert snapshot_tree(server) == before


# ------------------------------------------------------------------ 11. 실제 프로세스와 바이트 수준 확인 (독립 검증 추가)

IMPORT_SCRIPT = os.path.join(pjt_home_path, "src", "services", "tweet_history_import.py")
LOCK_HOLDER_CODE = (
    "import fcntl, sys\n"
    "f = open(sys.argv[1], 'a')\n"
    "fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)\n"
    "print('held', flush=True)\n"
    "sys.stdin.read()\n"  # 표준 입력이 닫힐 때까지 잠금을 쥐고 있는다 (대기 시간 없음)
)


def run_cli_process(*args):
    """명령줄 그대로(python src/services/tweet_history_import.py ...) 별도 프로세스로 실행한다."""
    return subprocess.run([sys.executable, IMPORT_SCRIPT, *args], capture_output=True, text=True, timeout=120)


def test_cli_process_exits_1_while_another_process_holds_the_lock(d):
    """다른 프로세스가 target/run.lock 을 flock 으로 잡고 있으면 --execute 는 아무것도 쓰지 않고 종료 코드 1."""
    d.write_state("source", {"20260101": entry("ok")})
    d.write_posts("source", "20260101", [make_post(USER, "20260101")])
    d.write_state("target", {"20260612": entry("ok")})
    d.write_posts("target", "20260612", [make_post(USER, "20260612")])
    os.makedirs(d.target, exist_ok=True)
    lock_path = os.path.join(d.target, "run.lock")

    holder = subprocess.Popen([sys.executable, "-c", LOCK_HOLDER_CODE, lock_path], stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, text=True)
    try:
        assert holder.stdout.readline().strip() == "held"
        before = snapshot_tree(d.target)  # 잠금 파일은 잠그는 쪽이 만든다
        result = run_cli_process("--source", d.source, "--target", d.target, "--execute")
        assert result.returncode == 1
        assert "이미 실행 중입니다" in result.stdout
        assert snapshot_tree(d.target) == before
        # 미리보기는 잠금과 상관없이 아무것도 쓰지 않고 끝난다 (충돌이 없으므로 0)
        assert run_cli_process("--source", d.source, "--target", d.target).returncode == 0
        assert snapshot_tree(d.target) == before
    finally:
        holder.stdin.close()
        holder.wait(timeout=30)
    assert holder.returncode == 0

    result = run_cli_process("--source", d.source, "--target", d.target, "--execute")  # 잠금이 풀린 뒤에는 성공
    assert result.returncode == 0, result.stdout
    assert set(d.entries()) == {"20260101", "20260612"}


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash 가 없음")
def test_cli_process_exits_1_while_batch_script_style_lock_is_held(d):
    """scripts/run_tweet_scrapper_history.sh 의 flock 이 없을 때 방식(셸이 fd 9 를 열고 python 이 flock)과 같은 잠금."""
    d.write_state("source", {"20260101": entry("empty")})
    os.makedirs(d.target, exist_ok=True)
    lock_path = os.path.join(d.target, "run.lock")
    holder_script = (
        f'exec 9> "{lock_path}"\n'
        f'"{sys.executable}" -I -S -c "import fcntl; fcntl.flock(9, fcntl.LOCK_EX | fcntl.LOCK_NB)" || exit 2\n'
        "echo held\n"
        "cat > /dev/null\n"  # 표준 입력이 닫힐 때까지 fd 9 를 열어 둔다
    )
    holder = subprocess.Popen(["bash", "-c", holder_script], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    try:
        assert holder.stdout.readline().strip() == "held"
        assert run_cli_process("--source", d.source, "--target", d.target, "--execute").returncode == 1
        assert not os.path.exists(d.state_file("target"))
    finally:
        holder.stdin.close()
        holder.wait(timeout=30)
    assert run_cli_process("--source", d.source, "--target", d.target, "--execute").returncode == 0
    assert d.entries() == {"20260101": entry("empty")}


def test_server_records_are_preserved_at_byte_level_and_rerun_changes_nothing(d):
    """서버(target) 일자 항목의 텍스트와 게시글 파일 바이트가 합친 뒤에도 그대로이고, 백업은 원본과 같다."""
    server_entries = {"20260612": entry("ok", 2, detail="한글 사유"), "20260613": entry("empty", compare={"common": 1}),
                      "20260614": entry("error", detail="boom", extra_key="keep")}
    d.write_state("target", server_entries)
    d.write_posts("target", "20260612", [make_post(USER, "20260612", 1, text="한글 😀"), make_post(USER, "20260612", 2)])
    state_before = open(d.state_file("target"), "rb").read()
    posts_before = open(d.posts_file("target", "20260612"), "rb").read()
    d.write_state("source", {"20260101": entry("ok"), "20260102": entry("empty")})
    d.write_posts("source", "20260101", [make_post(USER, "20260101", text="맥북 한글")])

    assert d.run("--execute") == 0

    assert open(d.posts_file("target", "20260612"), "rb").read() == posts_before
    state_after = open(d.state_file("target"), "rb").read().decode("utf-8")
    for ymd, value in server_entries.items():
        block = json.dumps(value, ensure_ascii=False, indent=4).replace("\n", "\n        ")
        assert f'"{ymd}": {block}' in state_after
    (backup,) = d.backups()
    assert open(os.path.join(d.target, "state", backup), "rb").read() == state_before
    with open(d.posts_file("source", "20260101"), "rb") as a, open(d.posts_file("target", "20260101"), "rb") as b:
        assert a.read() == b.read()

    after_first = snapshot_tree(d.target)
    assert d.run("--execute") == 0
    assert snapshot_tree(d.target) == after_first


def test_rerun_after_state_save_failure_converges_without_overwriting(d, monkeypatch):
    """상태 저장이 실패해 게시글 파일만 복사된 뒤 다시 실행하면, 그 파일을 덮어쓰지 않고 상태만 채택해 수렴한다."""
    d.write_state("target", {"20260612": entry("ok")})
    d.write_posts("target", "20260612", [make_post(USER, "20260612")])
    d.write_state("source", {"20260101": entry("ok")})
    d.write_posts("source", "20260101", [make_post(USER, "20260101")])
    state_before = open(d.state_file("target"), "rb").read()

    with monkeypatch.context() as m:
        def fail(*args, **kwargs):
            raise OSError("read-only file system")
        m.setattr(hist, "save_state", fail)
        assert d.run("--execute") == 1
    assert open(d.state_file("target"), "rb").read() == state_before
    assert d.read_posts("target", "20260101") == [make_post(USER, "20260101")]  # 상태가 가리키지 않는 파일만 남음
    assert sorted(os.listdir(os.path.join(d.target, "state"))) == [f"{USER}.json", f"{USER}.json.bak_{BACKUP_STAMP}"]
    copied_mtime = os.stat(d.posts_file("target", "20260101")).st_mtime_ns

    assert d.run("--execute") == 0
    assert set(d.entries()) == {"20260101", "20260612"}
    assert os.stat(d.posts_file("target", "20260101")).st_mtime_ns == copied_mtime  # 다시 쓰지 않음
    assert len(d.backups()) == 2  # 두 번째 실행의 백업은 이름이 겹치지 않아 _1 이 붙는다


@pytest.mark.skipif(
    not os.path.exists(os.path.join(os.path.dirname(os.path.abspath(__file__)).swapcase(), os.path.basename(__file__).swapcase())),
    reason="대소문자를 구분하지 않는 파일 시스템에서만 확인")
def test_source_equal_to_target_is_rejected_even_with_different_letter_case(d):
    d.write_state("source", {"20260101": entry("empty")})
    alias = d.source.replace("source", "SOURCE")
    assert os.path.exists(alias)
    before = snapshot_tree(d.source)
    assert d.run("--execute", target=alias) == 1
    assert snapshot_tree(d.source) == before
