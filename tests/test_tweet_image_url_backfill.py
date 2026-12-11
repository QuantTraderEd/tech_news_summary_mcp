import os
import site
import json
import random
import datetime as dt

import pytest
import requests
from unittest.mock import MagicMock
from google.api_core.exceptions import PreconditionFailed

src_path = os.path.dirname(__file__)
pjt_home_path = os.path.abspath(os.path.join(src_path, os.pardir))
site.addsitedir(pjt_home_path)

from src.services import tweet_image_url_backfill as bf


# ------------------------------------------------------------------ 테스트 도우미

def post_url(post_id, user="user"):
    return f"https://x.com/{user}/status/{post_id}"


def make_post(post_id, **extra):
    post = {"url": post_url(post_id), "id": str(post_id), "created_at": "2026-01-28T01:00:00.000Z",
            "text": f"text {post_id}", "translated_text": f"번역 {post_id}"}
    post.update(extra)
    return post


def large(key, ext="jpg"):
    return f"https://pbs.twimg.com/media/{key}?format={ext}&name=large"


def tweet_body(post_id, photos=(), extra_media=(), **extra):
    media = [{"type": "photo", "media_url_https": f"https://pbs.twimg.com/media/{key}.jpg"} for key in photos]
    media += list(extra_media)
    body = {"__typename": "Tweet", "id_str": str(post_id), "mediaDetails": media}
    body.update(extra)
    return body


def ok(*keys):
    return {"status": "ok", "image_urls": [large(key) for key in keys], "detail": None, "shape": None}


def unavailable(detail="TweetTombstone: deleted"):
    return {"status": "unavailable", "image_urls": None, "detail": detail, "shape": None}


def error(detail="HTTP 429"):
    return {"status": "error", "image_urls": None, "detail": detail, "shape": None}


class FakeStore:
    """GcsBackfillStore 와 같은 인터페이스의 메모리 저장소"""

    def __init__(self, aggs=None, reports=None):
        self.files = {}          # name -> (bytes, generation)
        self.next_generation = 100
        self.calls = []
        self.read_errors = {}    # ymd -> exception
        self.conflict_dates = set()
        for ymd, posts in (aggs or {}).items():
            self.put(bf.GcsBackfillStore.agg_name(ymd), bf.serialize_agg(posts))
        for ymd, report in (reports or {}).items():
            self.put(bf.GcsBackfillStore.report_name(ymd), json.dumps(report).encode())

    def put(self, name, data):
        self.next_generation += 1
        self.files[name] = (data, self.next_generation)
        return self.next_generation

    agg_name = staticmethod(bf.GcsBackfillStore.agg_name)
    backup_name = staticmethod(bf.GcsBackfillStore.backup_name)
    report_name = staticmethod(bf.GcsBackfillStore.report_name)

    def gs_uri(self, name):
        return f"gs://fake/{name}"

    def list_agg_dates(self):
        return sorted(name.split("/")[1] for name in self.files
                      if name.startswith(bf.DATA_BASE_PATH + "/") and name.endswith(bf.AGG_FILE_NAME))

    def read_agg(self, ymd):
        self.calls.append(("read_agg", ymd))
        if ymd in self.read_errors:
            raise self.read_errors[ymd]
        name = self.agg_name(ymd)
        if name not in self.files:
            return None
        data, generation = self.files[name]
        return bf.AggFile(posts=bf.parse_agg_bytes(data), generation=generation)

    def agg_posts(self, ymd):
        return json.loads(self.files[self.agg_name(ymd)][0])

    def read_report(self, ymd):
        name = self.report_name(ymd)
        return json.loads(self.files[name][0]) if name in self.files else None

    def write_json(self, name, obj):
        self.calls.append(("write_json", name))
        self.put(name, json.dumps(obj, ensure_ascii=False).encode())
        return self.gs_uri(name)

    def write_report(self, ymd, report):
        self.calls.append(("write_report", ymd))
        return self.write_json(self.report_name(ymd), report)

    def backup_agg(self, ymd, generation):
        self.calls.append(("backup_agg", ymd))
        if ymd in self.conflict_dates:
            raise bf.ConcurrentModificationError("conflict")
        if self.backup_name(ymd) in self.files:
            return False
        data, current = self.files[self.agg_name(ymd)]
        if current != generation:
            raise bf.ConcurrentModificationError("changed")
        self.put(self.backup_name(ymd), data)
        return True

    def upload_agg(self, ymd, content, generation):
        self.calls.append(("upload_agg", ymd))
        if self.files[self.agg_name(ymd)][1] != generation:
            raise bf.ConcurrentModificationError("conflict")
        return self.put(self.agg_name(ymd), content)


class FakeClient:
    def __init__(self, results=None, default=None):
        self.results = results or {}
        self.default = default
        self.calls = []

    def fetch(self, post_id):
        self.calls.append(post_id)
        result = self.results.get(post_id, self.default)
        if callable(result):
            result = result()
        return result if result is not None else ok()


# ------------------------------------------------------------------ URL 변환

@pytest.mark.parametrize("ext", ["jpg", "png", "webp"])
def test_to_scraper_image_url_converts_extension_to_format_query(ext):
    assert bf.to_scraper_image_url(f"https://pbs.twimg.com/media/AbC_1-x.{ext}") == large("AbC_1-x", ext)


@pytest.mark.parametrize("src", [
    "https://pbs.twimg.com/media/AbC",                                  # 확장자 없음
    "https://pbs.twimg.com/media/AbC?format=jpg&name=small",            # 이미 쿼리 형식
    "https://pbs.twimg.com/ext_tw_video_thumb/1/pu/img/AbC.jpg",        # 동영상 썸네일
    "https://pbs.twimg.com/profile_images/1/AbC.jpg",                   # 프로필 사진
    "http://pbs.twimg.com/media/AbC.jpg",
    "", None, 123,
])
def test_to_scraper_image_url_rejects_unexpected_urls(src):
    assert bf.to_scraper_image_url(src) is None


def test_extract_post_id():
    assert bf.extract_post_id("https://x.com/user/status/123?s=20") == "123"
    assert bf.extract_post_id("https://x.com/user/status/123/photo/1") == "123"
    assert bf.extract_post_id("https://x.com/user") is None
    assert bf.extract_post_id(None) is None


def test_make_embed_token_is_non_empty():
    for post_id in ("20", "2016999046901375015"):
        token = bf.make_embed_token(post_id)
        assert token and "." not in token and "0" not in token


# ------------------------------------------------------------------ 응답 해석

def test_parse_one_photo():
    assert bf.parse_embed_response("1", tweet_body(1, ["A"])) == {"status": "ok", "image_urls": [large("A")], "detail": None}


def test_parse_four_photos_keeps_order_and_dedupes():
    body = tweet_body(1, ["D", "B", "C", "A", "B"])
    assert bf.parse_embed_response("1", body)["image_urls"] == [large(k) for k in ("D", "B", "C", "A")]


def test_parse_no_photo_is_empty_list():
    assert bf.parse_embed_response("1", tweet_body(1))["image_urls"] == []
    assert bf.parse_embed_response("1", {"__typename": "Tweet", "id_str": "1"})["image_urls"] == []


def test_parse_video_and_gif_only_is_empty_list():
    media = [{"type": "video", "media_url_https": "https://pbs.twimg.com/ext_tw_video_thumb/1/pu/img/V.jpg"},
             {"type": "animated_gif", "media_url_https": "https://pbs.twimg.com/tweet_video_thumb/G.jpg"}]
    result = bf.parse_embed_response("1", tweet_body(1, extra_media=media))
    assert result["status"] == "ok" and result["image_urls"] == []


def test_parse_photo_and_video_keeps_photo_only():
    media = [{"type": "video", "media_url_https": "https://pbs.twimg.com/ext_tw_video_thumb/1/pu/img/V.jpg"}]
    assert bf.parse_embed_response("1", tweet_body(1, ["A"], extra_media=media))["image_urls"] == [large("A")]


def test_parse_ignores_quoted_tweet_photos():
    body = tweet_body(1, quoted_tweet=tweet_body(2, ["Q"]))
    assert bf.parse_embed_response("1", body)["image_urls"] == []


def test_parse_tombstone_is_unavailable_with_reason():
    body = {"__typename": "TweetTombstone",
            "tombstone": {"text": {"text": "This post was deleted by the post author. Learn more"}}}
    result = bf.parse_embed_response("1", body)
    assert result["status"] == "unavailable"
    assert "deleted by the post author" in result["detail"]


@pytest.mark.parametrize("body", [{}, None, [], {"foo": 1}, tweet_body(999), {"__typename": "Tweet", "id_str": "1", "mediaDetails": "x"}])
def test_parse_unexpected_bodies_are_errors(body):
    assert bf.parse_embed_response("1", body)["status"] == "error"


def test_parse_any_unconvertible_photo_makes_whole_post_error():
    media = [{"type": "photo", "media_url_https": "https://pbs.twimg.com/media/A.jpg"},
             {"type": "photo", "media_url_https": "https://example.com/B.jpg"}]
    result = bf.parse_embed_response("1", tweet_body(1, extra_media=media))
    assert result["status"] == "error" and result["image_urls"] is None


def test_describe_embed_shape():
    media = [{"type": "video"}]
    body = tweet_body(1, ["A"], extra_media=media, quoted_tweet=tweet_body(2, ["Q1", "Q2"]), video={})
    assert bf.describe_embed_shape(body) == {"media_types": ["photo", "video"], "has_quoted": True,
                                             "quoted_photo_count": 2, "has_video": True}
    assert bf.describe_embed_shape(None) is None


# ------------------------------------------------------------------ 요청 (EmbedClient)

def make_response(status_code, body=None, json_error=False):
    resp = MagicMock()
    resp.status_code = status_code
    if json_error:
        resp.json.side_effect = ValueError("not json")
    else:
        resp.json.return_value = body
    return resp


def make_client(responses):
    session = MagicMock()
    session.get.side_effect = responses
    sleeps = []
    client = bf.EmbedClient(session=session, sleep=sleeps.append, monotonic=lambda: 0.0, uniform=lambda a, b: 1.0)
    return client, session, sleeps


def test_fetch_ok_includes_shape_and_sends_token():
    client, session, _ = make_client([make_response(200, tweet_body(5, ["A"]))])
    result = client.fetch("5")
    assert result["status"] == "ok" and result["image_urls"] == [large("A")]
    assert result["shape"]["media_types"] == ["photo"]
    params = session.get.call_args.kwargs["params"]
    assert params["id"] == "5" and params["token"]
    assert session.get.call_args.kwargs["timeout"] == bf.REQUEST_TIMEOUT


def test_fetch_404_is_unavailable():
    client, _, _ = make_client([make_response(404)])
    assert client.fetch("5")["status"] == "unavailable"


def test_fetch_429_then_success_retries_with_backoff():
    client, session, sleeps = make_client([make_response(429), make_response(200, tweet_body(5))])
    assert client.fetch("5")["status"] == "ok"
    assert session.get.call_count == 2
    assert bf.RETRY_BASE_DELAY in sleeps


def test_fetch_server_errors_and_timeouts_give_error_after_max_attempts():
    client, session, sleeps = make_client([make_response(503), requests.Timeout("t"), requests.ConnectionError("c")])
    result = client.fetch("5")
    assert result["status"] == "error" and "ConnectionError" in result["detail"]
    assert session.get.call_count == bf.MAX_ATTEMPTS
    assert [d for d in sleeps if d >= bf.RETRY_BASE_DELAY] == [5.0, 10.0]


def test_fetch_other_4xx_is_error_without_retry():
    client, session, _ = make_client([make_response(403)])
    assert client.fetch("5") == {"status": "error", "image_urls": None, "detail": "HTTP 403", "shape": None}
    assert session.get.call_count == 1


def test_fetch_non_json_is_error():
    client, _, _ = make_client([make_response(200, json_error=True)])
    assert client.fetch("5")["status"] == "error"


def test_fetch_waits_between_requests_but_not_before_first():
    client, _, sleeps = make_client([make_response(200, tweet_body(1)), make_response(200, tweet_body(2))])
    client.fetch("1")
    assert sleeps == []
    client.fetch("2")
    assert sleeps == [1.0]


# ------------------------------------------------------------------ 일자 범위

def test_select_dates_excludes_recent_placeholder_and_invalid():
    all_dates = ["20000101", "20251001", "20251002", "abc", "2025100", "20251399",
                 "20261204", "20261205", "20261206", "20261207"]
    today = dt.date(2026, 12, 6)
    assert bf.select_dates(all_dates, today=today) == ["20251001", "20251002", "20261204"]


def test_select_dates_range_is_inclusive_and_sorted_ascending():
    all_dates = ["20251003", "20251001", "20251002", "20251004"]
    assert bf.select_dates(all_dates, "20251002", "20251003", today=dt.date(2026, 1, 1)) == ["20251002", "20251003"]


def test_prev_ymd_crosses_month_and_year():
    assert bf.prev_ymd("20260101") == "20251231"
    assert bf.prev_ymd("20260301") == "20260228"


# ------------------------------------------------------------------ 대상 추출

def test_select_targets_rules():
    posts = [
        make_post(1),                                   # 대상
        make_post(2, image_urls=[]),                    # 키 있음 ([] 도 제외)
        make_post(3, image_urls=[large("A")]),          # 키 있음
        make_post(4),                                   # 전일자 중복
        make_post(5),                                   # 보고서에 조회 불가
        {"url": "https://x.com/user", "text": "t"},     # url 형식 불량
        {"text": "url 없음"},                            # url 없음
        make_post(6),                                   # 대상
    ]
    selection = bf.select_targets(posts, prev_posts={post_url(4): make_post(4)}, known_unavailable_urls={post_url(5)})
    assert [(t.index, t.post_id) for t in selection.targets] == [(0, "1"), (7, "6")]
    assert selection.had_key == 2
    assert selection.skipped_prev_day == 1 and selection.prev_day_no_value == 1 and selection.copies == {}
    assert selection.skipped_unavailable == 1
    assert selection.invalid_url == ["https://x.com/user", ""]
    assert selection.missing_key == 6


def test_select_targets_copies_prev_day_value_only_when_it_is_a_list(caplog):
    """전일자 중복은 조회하지 않는다. 전일자 항목 값이 목록이면 사본을 복사하고, 키가 없거나 목록이 아니면 키 없이 둔다"""
    prev_value = [large("A")]
    prev_posts = bf.index_posts_by_url([make_post(1, image_urls=prev_value), make_post(2, image_urls=[]),
                                        make_post(3), make_post(4, image_urls="bad"),
                                        make_post(6, image_urls=[large("NEW")])])
    posts = [make_post(1), make_post(2), make_post(3), make_post(4), make_post(5),
             make_post(6, image_urls=[large("OLD")])]   # 키가 있으면 전일자 값과 달라도 그대로
    selection = bf.select_targets(posts, prev_posts, known_unavailable_urls=set())
    assert [t.post_id for t in selection.targets] == ["5"]
    assert selection.copies == {0: [large("A")], 1: []}
    assert selection.copies[0] is not prev_value          # 전일자 값의 사본
    assert selection.prev_day_no_value == 2 and selection.skipped_prev_day == 4
    assert selection.had_key == 1 and selection.missing_key == 5
    assert any("목록이 아니라" in record.message for record in caplog.records)


def test_index_posts_by_url_keeps_first_and_skips_missing_url():
    first, second = make_post(1, image_urls=[large("A")]), make_post(1)
    assert bf.index_posts_by_url([first, second, {"text": "url 없음"}, {"url": None}]) == {post_url(1): first}


# ------------------------------------------------------------------ 게시글 보완·불변 검사

def test_insert_image_urls_after_text_keeps_other_keys_order():
    post = make_post(1, title="제목", summary="요약")
    updated = bf.insert_image_urls(post, [large("A")])
    assert list(updated) == ["url", "id", "created_at", "text", "image_urls", "translated_text", "title", "summary"]
    assert updated["image_urls"] == [large("A")]
    assert "image_urls" not in post  # 원본은 바꾸지 않음


def test_insert_image_urls_without_text_goes_last():
    assert list(bf.insert_image_urls({"url": "u", "id": "1"}, [])) == ["url", "id", "image_urls"]


def test_check_only_image_urls_added_passes_and_catches_tampering():
    original = [make_post(1), make_post(2)]
    updated = [bf.insert_image_urls(original[0], [large("A")]), dict(original[1])]
    assert bf.check_only_image_urls_added(original, updated, {0}) == (True, None)

    tampered = [dict(updated[0], text="changed"), updated[1]]
    assert bf.check_only_image_urls_added(original, tampered, {0})[0] is False

    other_changed = [updated[0], dict(original[1], title="new")]
    assert bf.check_only_image_urls_added(original, other_changed, {0})[0] is False

    assert bf.check_only_image_urls_added(original, updated[:1], {0})[0] is False
    assert bf.check_only_image_urls_added(original, updated, set())[0] is False


def test_check_only_image_urls_added_rejects_existing_key_and_key_order_change():
    original = [make_post(1, image_urls=[])]
    assert bf.check_only_image_urls_added(original, [dict(original[0])], {0})[0] is False
    reordered = [{k: original[0][k] for k in reversed(list(original[0]))}]
    assert bf.check_only_image_urls_added(original, reordered, set())[0] is False


def test_serialize_agg_matches_existing_format():
    posts = [make_post(1, translated_text="한글")]
    assert bf.serialize_agg(posts) == json.dumps(posts, ensure_ascii=False, indent=4).encode("utf-8")


@pytest.mark.parametrize("data", [b"{bad", b'{"data": []}', b'[1, 2]', b"\xff"])
def test_parse_agg_bytes_rejects_bad_format(data):
    with pytest.raises(bf.AggFormatError):
        bf.parse_agg_bytes(data)


# ------------------------------------------------------------------ 보고서

def test_merge_report_accumulates_unavailable_and_replaces_errors():
    old = {"unavailable": [{"url": "u1", "reason": "deleted"}], "errors": [{"url": "u9", "reason": "old"}],
           "filled_total": 5, "copied_total": 4}
    selection = bf.Selection(had_key=1, copies={3: [], 4: [large("A")]}, prev_day_no_value=1, invalid_url=["bad"])
    report = bf.merge_report(old, "20260101", 10, selection, 3, 2,
                             [{"url": "u1", "reason": "deleted"}, {"url": "u2", "reason": "deleted"}],
                             [{"url": "u3", "reason": "HTTP 429"}], 0, "T")
    assert [item["url"] for item in report["unavailable"]] == ["u1", "u2"]
    assert report["errors"] == [{"url": "u3", "reason": "HTTP 429"}]
    assert report["filled"] == 3 and report["filled_total"] == 8
    assert report["copied"] == 2 and report["copied_total"] == 6
    assert report["invalid_url"] == ["bad"]
    assert report["skipped_prev_day"] == 3 and report["prev_day_no_value"] == 1
    assert report["had_key"] == 1 and report["posts"] == 10


def test_merge_report_starts_totals_from_zero_without_old_report():
    report = bf.merge_report(None, "20260101", 2, bf.Selection(copies={0: []}), 1, 1, [], [], 0, "T")
    assert report["filled_total"] == 1 and report["copied_total"] == 1


# ------------------------------------------------------------------ run

D1, D2, D3 = "20260101", "20260102", "20260103"


def run(store, client, dates=None, **kwargs):
    kwargs.setdefault("local_dir", None)
    return bf.run_backfill(store, client, dates or store.list_agg_dates(), **kwargs)


@pytest.fixture(autouse=True)
def local_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(bf, "LOCAL_WORK_DIR", str(tmp_path))
    return tmp_path


def test_run_preview_does_not_write_gcs_and_saves_local_preview(local_dir):
    store = FakeStore({D1: [make_post(1), make_post(2)]})
    before = dict(store.files)
    summary = run(store, FakeClient({"1": ok("A")}, default=ok()), execute=False)
    assert store.files == before
    assert not [c for c in store.calls if c[0] in ("upload_agg", "backup_agg", "write_report", "write_json")]
    preview = json.loads((local_dir / "preview" / f"{D1}.json").read_text(encoding="utf-8"))
    assert preview["filled"] == 2 and preview["preview_fills"][post_url(1)] == [large("A")]
    assert summary.exit_code == 0 and summary.fetched == 2


def test_run_execute_fills_backs_up_then_uploads_and_writes_report():
    store = FakeStore({D1: [make_post(1), make_post(2, image_urls=[]), make_post(3), make_post(4)]})
    original_bytes = store.files[store.agg_name(D1)][0]
    client = FakeClient({"1": ok("A", "B"), "3": unavailable(), "4": error()})
    summary = run(store, client, execute=True)

    posts = store.agg_posts(D1)
    assert posts[0]["image_urls"] == [large("A"), large("B")]
    assert list(posts[0])[4] == "image_urls"
    assert posts[1]["image_urls"] == []
    assert "image_urls" not in posts[2] and "image_urls" not in posts[3]

    ops = [c for c in store.calls if c[0] in ("backup_agg", "upload_agg", "write_report")]
    assert ops == [("backup_agg", D1), ("upload_agg", D1), ("write_report", D1)]
    assert store.files[store.backup_name(D1)][0] == original_bytes

    report = store.read_report(D1)
    assert report["filled"] == 1 and report["filled_total"] == 1
    assert report["unavailable"][0]["url"] == post_url(3)
    assert report["errors"][0]["url"] == post_url(4)
    assert summary.uploaded_dates == [D1] and summary.exit_code == 0


def test_run_second_execution_fetches_only_errors_and_changes_nothing_else():
    store = FakeStore({D1: [make_post(1), make_post(3), make_post(4)]})
    run(store, FakeClient({"1": ok("A"), "3": unavailable(), "4": error()}), execute=True)

    client = FakeClient({"4": error()})
    store.calls.clear()
    summary = run(store, client, execute=True)
    assert client.calls == ["4"]               # 조회 불가(3)·채운 게시글(1)은 다시 조회하지 않음
    assert summary.filled == 0
    assert not [c for c in store.calls if c[0] == "upload_agg"]

    # 오류였던 게시글이 성공하면 채워지고, 그 뒤에는 조회 0건·변경 0건
    run(store, FakeClient({"4": ok("C")}), execute=True)
    client = FakeClient()
    store.calls.clear()
    summary = run(store, client, execute=True)
    assert client.calls == [] and summary.fetched == 0
    assert not [c for c in store.calls if c[0] in ("upload_agg", "backup_agg", "write_report")]
    assert store.agg_posts(D1)[2]["image_urls"] == [large("C")]


def test_run_backup_is_not_overwritten_on_later_runs():
    store = FakeStore({D1: [make_post(1), make_post(2)]})
    original_bytes = store.files[store.agg_name(D1)][0]
    run(store, FakeClient({"1": ok("A"), "2": error()}), execute=True)
    run(store, FakeClient({"2": ok("B")}), execute=True)
    assert store.files[store.backup_name(D1)][0] == original_bytes


def test_run_copies_prev_day_value_instead_of_fetching():
    """2일 연속: 전일자에서 조회해 채운 값을 다음 일자에 복사한다. 조회는 한 번, 위치는 text 바로 뒤"""
    store = FakeStore({D1: [make_post(1)], D2: [make_post(1, title="제목"), make_post(2)]})
    client = FakeClient({"1": ok("A"), "2": ok("B")})
    summary = run(store, client, execute=True)
    assert client.calls == ["1", "2"]
    posts = store.agg_posts(D2)
    assert posts[0]["image_urls"] == [large("A")]
    assert list(posts[0]) == ["url", "id", "created_at", "text", "image_urls", "translated_text", "title"]
    assert posts[1]["image_urls"] == [large("B")]
    report = store.read_report(D2)
    assert report == {**report, "skipped_prev_day": 1, "copied": 1, "copied_total": 1, "prev_day_no_value": 0,
                      "filled": 1, "filled_total": 1, "remaining": 0}
    assert summary.fetched == 2 and summary.filled == 2 and summary.copied == 1
    assert summary.uploaded_dates == [D1, D2]


def test_run_chains_copies_over_three_days_and_applies_copy_only_date():
    """3일 연속 겹치는 게시글은 첫 일자에서 조회하고 D2 -> D3 로 이어 복사한다. 조회 대상 0건인 일자도 복사를 반영한다"""
    store = FakeStore({D1: [make_post(1)], D2: [make_post(1)], D3: [make_post(1), make_post(3)]})
    originals = {ymd: store.files[store.agg_name(ymd)][0] for ymd in (D1, D2, D3)}
    client = FakeClient({"1": ok("A"), "3": ok()})
    summary = run(store, client, execute=True)
    assert client.calls == ["1", "3"]
    for ymd in (D1, D2, D3):
        assert store.agg_posts(ymd)[0]["image_urls"] == [large("A")]
        assert store.files[store.backup_name(ymd)][0] == originals[ymd]
    # D2 는 복사만 있는 일자: 백업 -> 업로드 -> 보고서 순서는 조회가 있는 일자와 같다
    ops = [c for c in store.calls if c[0] in ("backup_agg", "upload_agg", "write_report") and c[1] == D2]
    assert ops == [("backup_agg", D2), ("upload_agg", D2), ("write_report", D2)]
    report = store.read_report(D2)
    assert report == {**report, "copied": 1, "copied_total": 1, "filled": 0, "remaining": 0, "errors": []}
    assert summary.uploaded_dates == [D1, D2, D3]
    assert summary.fetched == 2 and summary.filled == 2 and summary.copied == 2


def test_run_leaves_key_missing_when_prev_day_has_no_value():
    """전일자 항목이 조회 불가·오류라 키가 없으면 다음 일자도 다시 조회하지 않고 키 없이 둔다"""
    store = FakeStore({D1: [make_post(1), make_post(2)], D2: [make_post(1), make_post(2), make_post(3)]})
    client = FakeClient({"1": unavailable(), "2": error(), "3": ok("C")})
    summary = run(store, client, execute=True)
    assert client.calls == ["1", "2", "3"]
    posts = store.agg_posts(D2)
    assert "image_urls" not in posts[0] and "image_urls" not in posts[1]
    assert posts[2]["image_urls"] == [large("C")]
    report = store.read_report(D2)
    assert report == {**report, "skipped_prev_day": 2, "copied": 0, "prev_day_no_value": 2, "filled": 1,
                      "unavailable": [], "errors": []}
    assert summary.copied == 0


def test_run_copies_from_gcs_prev_day_outside_range():
    """전일자가 실행 범위 밖이면 GCS 의 전일자 누적 파일에 있는 값을 복사한다 (범위 밖 일자는 건드리지 않음)"""
    store = FakeStore({D1: [make_post(1, image_urls=[large("A")]), make_post(2)],
                       D2: [make_post(1), make_post(2), make_post(3)]})
    d1_before = store.files[store.agg_name(D1)]
    client = FakeClient()
    run(store, client, [D2], execute=True)
    assert client.calls == ["3"]
    posts = store.agg_posts(D2)
    assert posts[0]["image_urls"] == [large("A")]
    assert "image_urls" not in posts[1]
    assert posts[2]["image_urls"] == []
    assert store.files[store.agg_name(D1)] == d1_before
    report = store.read_report(D2)
    assert report["copied"] == 1 and report["prev_day_no_value"] == 1


def test_run_preview_chains_copies_in_memory_without_writing(local_dir):
    """미리보기는 쓰지 않지만 반영했다면 됐을 상태로 연쇄 복사를 계산하고 preview 에 복사 예정을 남긴다"""
    aggs = {D1: [make_post(1)], D2: [make_post(1), make_post(2)], D3: [make_post(1), make_post(2)]}
    results = {"1": ok("A"), "2": ok("B")}
    store = FakeStore(aggs)
    before = dict(store.files)
    summary = run(store, FakeClient(results), execute=False)
    assert store.files == before
    assert not [c for c in store.calls if c[0] in ("upload_agg", "backup_agg", "write_report", "write_json")]
    p2 = json.loads((local_dir / "preview" / f"{D2}.json").read_text(encoding="utf-8"))
    p3 = json.loads((local_dir / "preview" / f"{D3}.json").read_text(encoding="utf-8"))
    assert p2["preview_fills"] == {post_url(2): [large("B")]} and p2["filled"] == 1
    assert p2["preview_copies"] == {post_url(1): [large("A")]} and p2["copied"] == 1
    assert p3["preview_fills"] == {} and p3["filled"] == 0
    assert p3["preview_copies"] == {post_url(1): [large("A")], post_url(2): [large("B")]} and p3["copied"] == 2
    assert summary.copied == 3 and summary.fetched == 2

    # 같은 입력으로 실제 실행한 결과와 같다
    executed = FakeStore(aggs)
    run(executed, FakeClient(results), execute=True)
    assert {post["url"]: post["image_urls"] for post in executed.agg_posts(D3)} == p3["preview_copies"]


def test_run_does_not_copy_value_that_failed_to_apply_on_prev_day():
    """--execute 에서 전일자 반영이 충돌로 실패하면 전일자 유효 상태는 GCS 원본이므로 복사하지 않는다. 다시 실행하면 이어 채운다"""
    store = FakeStore({D1: [make_post(1)], D2: [make_post(1), make_post(2)]})
    store.conflict_dates.add(D1)
    summary = run(store, FakeClient({"1": ok("A"), "2": ok("B")}), execute=True)
    assert summary.conflict_dates == [D1] and summary.uploaded_dates == [D2]
    posts = store.agg_posts(D2)
    assert "image_urls" not in posts[0] and posts[1]["image_urls"] == [large("B")]
    report = store.read_report(D2)
    assert report["copied"] == 0 and report["prev_day_no_value"] == 1

    store.conflict_dates.clear()
    client = FakeClient({"1": ok("A")})
    run(store, client, execute=True)
    assert client.calls == ["1"]
    assert store.agg_posts(D1)[0]["image_urls"] == [large("A")]
    assert store.agg_posts(D2)[0]["image_urls"] == [large("A")]
    assert store.read_report(D2)["copied_total"] == 1 and store.read_report(D2)["filled_total"] == 1


def test_run_does_not_copy_value_that_failed_verification_on_prev_day(monkeypatch):
    store = FakeStore({D1: [make_post(1)], D2: [make_post(1), make_post(2)]})
    real_check = bf.check_only_image_urls_added
    checked = []

    def fail_first(original, updated, indices):
        checked.append(set(indices))
        return (False, "변조") if len(checked) == 1 else real_check(original, updated, indices)

    monkeypatch.setattr(bf, "check_only_image_urls_added", fail_first)
    summary = run(store, FakeClient({"1": ok("A")}), execute=True)
    assert summary.verify_failed_dates == [D1] and summary.uploaded_dates == [D2]
    assert "image_urls" not in store.agg_posts(D1)[0] and "image_urls" not in store.agg_posts(D2)[0]
    assert checked == [{0}, {1}]   # D2 는 복사 없이 조회분(2)만 반영


def test_run_verification_covers_copied_posts(monkeypatch):
    store = FakeStore({D1: [make_post(1)], D2: [make_post(2), make_post(1)]})
    real_check = bf.check_only_image_urls_added
    checked = []

    def spy(original, updated, indices):
        checked.append(set(indices))
        return real_check(original, updated, indices)

    monkeypatch.setattr(bf, "check_only_image_urls_added", spy)
    run(store, FakeClient(), execute=True)
    assert checked == [{0}, {0, 1}]   # D2 는 조회분(0)과 복사분(1) 모두 검사


def test_run_never_touches_posts_with_key_even_if_prev_day_value_differs():
    store = FakeStore({D1: [make_post(1, image_urls=[large("A")]), make_post(2, image_urls=[large("B")])],
                       D2: [make_post(1, image_urls=[large("OLD")]), make_post(2, image_urls=[])]})
    before = store.files[store.agg_name(D2)]
    client = FakeClient()
    summary = run(store, client, execute=True)
    assert client.calls == [] and summary.copied == 0
    assert store.files[store.agg_name(D2)] == before
    assert not [c for c in store.calls if c[0] in ("backup_agg", "upload_agg", "write_report")]


def test_run_copies_do_not_count_toward_max_posts():
    """복사는 조회 한도에 세지 않는다. 같은 일자 안의 복사분은 한도와 관계없이 반영되고, 한도에 도달한 뒤 다음 일자는 시작하지 않는다"""
    store = FakeStore({D1: [make_post(1), make_post(2)], D2: [make_post(1), make_post(2), make_post(3)],
                       D3: [make_post(3), make_post(4)]})
    client = FakeClient({"1": ok("A"), "2": ok("B"), "3": ok("C")})
    summary = run(store, client, execute=True, max_posts=3)
    # 복사 2건을 셌다면 D2 의 3 은 조회하지 못했을 것이다
    assert client.calls == ["1", "2", "3"]
    assert summary.fetched == 3 and summary.copied == 2
    assert summary.stop_reason == "max_posts" and summary.exit_code == 0
    assert [post["image_urls"] for post in store.agg_posts(D2)] == [[large("A")], [large("B")], [large("C")]]
    assert all("image_urls" not in post for post in store.agg_posts(D3))
    assert store.read_report(D3) is None


def test_run_copies_of_max_posts_date_are_applied_even_after_limit_reached_inside_date():
    """한도에 걸린 일자도 그 일자의 복사분은 모두 반영한다 (조회 대상보다 뒤에 있는 복사분 포함)"""
    store = FakeStore({D1: [make_post(1), make_post(2)], D2: [make_post(3), make_post(4), make_post(1), make_post(2)]})
    client = FakeClient({"1": ok("A"), "2": ok("B"), "3": ok("C")})
    summary = run(store, client, execute=True, max_posts=3)
    assert client.calls == ["1", "2", "3"] and summary.stop_reason == "max_posts"
    posts = store.agg_posts(D2)
    assert posts[0]["image_urls"] == [large("C")] and "image_urls" not in posts[1]
    assert posts[2]["image_urls"] == [large("A")] and posts[3]["image_urls"] == [large("B")]
    report = store.read_report(D2)
    assert report["filled"] == 1 and report["copied"] == 2 and report["remaining"] == 1


def test_run_signal_after_date_does_not_start_next_copy_only_date():
    """종료 신호를 받은 뒤에는 다음 일자가 복사만 있는 일자여도 처리하지 않고 종료 코드 1 로 끝낸다"""
    store = FakeStore({D1: [make_post(1)], D2: [make_post(1)]})
    stop = {"stop": False}

    def fetch_then_signal():
        stop["stop"] = True   # D1 의 마지막 조회 중에 종료 신호를 받음
        return ok("A")

    summary = run(store, FakeClient({"1": fetch_then_signal}), execute=True, stop_requested=lambda: stop["stop"])
    assert summary.stop_reason == "signal" and summary.exit_code == 1
    assert store.agg_posts(D1)[0]["image_urls"] == [large("A")]   # 처리 중이던 일자는 반영
    assert "image_urls" not in store.agg_posts(D2)[0]
    assert ("read_agg", D2) not in store.calls
    assert store.read_report(D2) is None and summary.copied == 0 and summary.dates_processed == 1


def test_run_max_posts_reached_at_date_end_does_not_start_next_copy_only_date():
    store = FakeStore({D1: [make_post(1)], D2: [make_post(1)], D3: [make_post(5)]})
    client = FakeClient({"1": ok("A")})
    summary = run(store, client, execute=True, max_posts=1)
    assert client.calls == ["1"]
    assert summary.stop_reason == "max_posts" and summary.exit_code == 0
    assert "image_urls" not in store.agg_posts(D2)[0]
    assert ("read_agg", D2) not in store.calls
    assert not [c for c in store.calls if c[0] in ("backup_agg", "upload_agg", "write_report") and c[1] != D1]
    assert summary.copied == 0 and summary.uploaded_dates == [D1]


def test_run_max_minutes_reached_at_date_end_does_not_start_next_copy_only_date():
    store = FakeStore({D1: [make_post(1)], D2: [make_post(1)]})
    now = {"t": 0.0}

    def fetch_slowly():
        now["t"] = 61.0   # D1 의 마지막 조회 중에 시간 한도가 지남
        return ok("A")

    summary = run(store, FakeClient({"1": fetch_slowly}), execute=True, max_minutes=1, monotonic=lambda: now["t"])
    assert summary.stop_reason == "max_minutes" and summary.exit_code == 0
    assert store.agg_posts(D1)[0]["image_urls"] == [large("A")]
    assert "image_urls" not in store.agg_posts(D2)[0]
    assert ("read_agg", D2) not in store.calls and summary.copied == 0


def test_run_signal_between_date_start_and_first_fetch_leaves_date_untouched_including_copies():
    """일자 시작 확인은 통과했지만 첫 조회 전에 종료 신호를 받으면, 그 일자는 복사분도 반영하지 않는다"""
    store = FakeStore({D1: [make_post(1)], D2: [make_post(1), make_post(2)]})
    flags = iter([False, False, False, True])   # D1 시작 확인, 1 조회 전, D2 시작 확인, 2 조회 전
    client = FakeClient({"1": ok("A")})
    summary = run(store, client, execute=True, stop_requested=lambda: next(flags))
    assert summary.stop_reason == "signal" and summary.exit_code == 1
    assert client.calls == ["1"]
    assert store.agg_posts(D2) == [make_post(1), make_post(2)]
    assert not [c for c in store.calls if c[0] in ("backup_agg", "upload_agg", "write_report") and c[1] == D2]
    assert summary.copied == 0


def test_run_partial_date_applies_fetched_and_copied_together():
    store = FakeStore({D1: [make_post(1)], D2: [make_post(2), make_post(1), make_post(3)]})
    summary = run(store, FakeClient({"1": ok("A"), "2": ok("B")}), execute=True, max_posts=2)
    assert summary.stop_reason == "max_posts"
    posts = store.agg_posts(D2)
    assert posts[0]["image_urls"] == [large("B")] and posts[1]["image_urls"] == [large("A")]
    assert "image_urls" not in posts[2]
    report = store.read_report(D2)
    assert report["filled"] == 1 and report["copied"] == 1 and report["remaining"] == 1


def test_run_second_execution_after_copies_changes_nothing():
    store = FakeStore({D1: [make_post(1), make_post(5)],
                       D2: [make_post(1), make_post(5), make_post(2)],
                       D3: [make_post(2), make_post(1)]})
    first = run(store, FakeClient({"1": ok("A"), "2": ok("B"), "5": unavailable()}), execute=True)
    assert first.copied == 3
    snapshot = {name: data for name, (data, _) in store.files.items()}

    client = FakeClient()
    store.calls.clear()
    summary = run(store, client, execute=True)
    assert client.calls == [] and summary.fetched == 0 and summary.filled == 0 and summary.copied == 0
    assert not [c for c in store.calls if c[0] in ("upload_agg", "backup_agg", "write_report")]
    assert {name: data for name, (data, _) in store.files.items()} == snapshot


def test_run_processes_dates_oldest_first_regardless_of_given_order():
    """전일자 값을 이어 복사하므로 run_backfill 은 받은 일자를 오름차순으로 정렬해(중복 제거) 처리한다"""
    aggs = {D1: [make_post(1)], D2: [make_post(1), make_post(2)], D3: [make_post(1), make_post(2)]}
    results = {"1": ok("A"), "2": ok("B")}
    store_asc, store_shuffled = FakeStore(aggs), FakeStore(aggs)
    run(store_asc, FakeClient(results), [D1, D2, D3], execute=True)
    summary = run(store_shuffled, FakeClient(results), [D3, D1, D2, D1], execute=True)
    assert summary.dates_processed == 3
    assert [c[1] for c in store_shuffled.calls if c[0] == "upload_agg"] == [D1, D2, D3]
    for ymd in (D1, D2, D3):
        assert store_asc.agg_posts(ymd) == store_shuffled.agg_posts(ymd)
    assert [post["image_urls"] for post in store_shuffled.agg_posts(D3)] == [[large("A")], [large("B")]]


def test_run_same_post_id_fetched_once_even_when_not_adjacent():
    store = FakeStore({D1: [make_post(1)], D3: [make_post(1)]})  # D2 없음 -> D3 에서 전일자 중복 아님
    client = FakeClient({"1": ok("A")})
    run(store, client, execute=True)
    assert client.calls == ["1"]
    assert store.agg_posts(D3)[0]["image_urls"] == [large("A")]


def test_run_prev_day_format_error_means_no_skip():
    store = FakeStore({D2: [make_post(1)]})
    store.put(store.agg_name(D1), b"{broken")
    client = FakeClient({"1": ok("A")})
    run(store, client, [D2], execute=True)
    assert client.calls == ["1"]


def test_run_prev_day_access_error_aborts():
    store = FakeStore({D2: [make_post(1)]})
    store.read_errors[D1] = RuntimeError("403 forbidden")
    with pytest.raises(RuntimeError):
        run(store, FakeClient(), [D2], execute=True)


def test_run_reads_prev_day_outside_selected_range():
    store = FakeStore({D1: [make_post(1)], D2: [make_post(1), make_post(2)]})
    client = FakeClient()
    run(store, client, [D2], execute=True)
    assert client.calls == ["2"]


def test_run_conflict_skips_date_and_continues():
    store = FakeStore({D1: [make_post(1)], D2: [make_post(2)]})
    store.conflict_dates.add(D1)
    summary = run(store, FakeClient(), execute=True)
    assert summary.conflict_dates == [D1] and summary.uploaded_dates == [D2]
    assert "image_urls" not in store.agg_posts(D1)[0]
    assert store.read_report(D1) is None
    assert summary.exit_code == 0


def test_run_upload_generation_mismatch_is_conflict():
    store = FakeStore({D1: [make_post(1)]})
    real_read = store.read_agg

    def read_then_change(ymd):
        agg = real_read(ymd)
        if ymd == D1 and agg is not None:
            store.put(store.agg_name(D1), bf.serialize_agg([make_post(1), make_post(9)]))  # 다른 실행이 바꿈
        return agg

    store.read_agg = read_then_change
    summary = run(store, FakeClient(), [D1], execute=True)
    assert summary.conflict_dates == [D1]
    assert len(store.agg_posts(D1)) == 2


def test_run_verification_failure_does_not_upload(monkeypatch):
    store = FakeStore({D1: [make_post(1)]})
    monkeypatch.setattr(bf, "check_only_image_urls_added", lambda *a: (False, "변조"))
    summary = run(store, FakeClient(), execute=True)
    assert summary.verify_failed_dates == [D1]
    assert not [c for c in store.calls if c[0] in ("upload_agg", "backup_agg", "write_report")]


def test_run_max_posts_stops_and_applies_partial_date():
    store = FakeStore({D1: [make_post(1), make_post(2), make_post(3)], D2: [make_post(4)]})
    client = FakeClient()
    summary = run(store, client, execute=True, max_posts=2)
    assert client.calls == ["1", "2"]
    assert summary.stop_reason == "max_posts" and summary.exit_code == 0
    posts = store.agg_posts(D1)
    assert "image_urls" in posts[0] and "image_urls" in posts[1] and "image_urls" not in posts[2]
    assert store.read_report(D1)["remaining"] == 1
    assert "image_urls" not in store.agg_posts(D2)[0]


def test_run_max_posts_at_date_boundary_leaves_next_report_untouched():
    store = FakeStore({D1: [make_post(1)], D2: [make_post(2)]},
                      reports={D2: {"errors": [{"url": post_url(2), "reason": "old"}]}})
    run(store, FakeClient(), execute=True, max_posts=1)
    assert store.read_report(D2) == {"errors": [{"url": post_url(2), "reason": "old"}]}


def test_run_partial_date_keeps_previous_errors_of_unprocessed_targets():
    store = FakeStore({D1: [make_post(1), make_post(2)]},
                      reports={D1: {"errors": [{"url": post_url(1), "reason": "old1"},
                                               {"url": post_url(2), "reason": "old2"}]}})
    run(store, FakeClient({"1": error("new1")}), execute=True, max_posts=1)
    assert store.read_report(D1)["errors"] == [{"url": post_url(1), "reason": "new1"},
                                               {"url": post_url(2), "reason": "old2"}]


def test_run_max_minutes_stops():
    store = FakeStore({D1: [make_post(1), make_post(2)]})
    clock = iter([0.0, 0.0, 0.0, 61.0])   # 시작 시각, D1 시작 확인, 1 조회 전, 2 조회 전
    summary = run(store, FakeClient(), execute=True, max_minutes=1, monotonic=lambda: next(clock))
    assert summary.stop_reason == "max_minutes" and summary.fetched == 1 and summary.exit_code == 0


def test_run_consecutive_errors_stop_with_exit_code_1_after_applying():
    posts = [make_post(1)] + [make_post(i) for i in range(10, 25)]
    store = FakeStore({D1: posts})
    client = FakeClient({"1": ok("A")}, default=error())
    summary = run(store, client, execute=True)
    assert summary.stop_reason == "consecutive_errors" and summary.exit_code == 1
    assert len(client.calls) == 1 + bf.MAX_CONSECUTIVE_ERRORS
    assert store.agg_posts(D1)[0]["image_urls"] == [large("A")]
    report = store.read_report(D1)
    assert len(report["errors"]) == bf.MAX_CONSECUTIVE_ERRORS
    assert report["remaining"] == len(posts) - 1 - bf.MAX_CONSECUTIVE_ERRORS


def test_run_consecutive_error_count_resets_on_success():
    ids = list(range(1, 21))
    results = {str(i): (ok() if i % 5 == 0 else error()) for i in ids}
    summary = run(FakeStore({D1: [make_post(i) for i in ids]}), FakeClient(results), execute=True)
    assert summary.stop_reason is None and summary.fetched == 20


def test_run_signal_stops_with_exit_code_1():
    store = FakeStore({D1: [make_post(1), make_post(2)]})
    client = FakeClient()
    flags = iter([False, False, True])   # D1 시작 확인, 1 조회 전, 2 조회 전
    summary = run(store, client, execute=True, stop_requested=lambda: next(flags))
    assert summary.stop_reason == "signal" and summary.exit_code == 1
    assert client.calls == ["1"]
    assert store.agg_posts(D1)[0]["image_urls"] == []


def test_run_does_not_touch_posts_with_existing_key_or_other_files():
    store = FakeStore({D1: [make_post(1, image_urls=[large("OLD")]), make_post(2)]})
    store.put(f"{bf.DATA_BASE_PATH}/{D1}/summarized_posts.json", b"[]")
    other = store.files[f"{bf.DATA_BASE_PATH}/{D1}/summarized_posts.json"]
    run(store, FakeClient({"1": ok("NEW"), "2": ok("B")}), execute=True)
    assert store.agg_posts(D1)[0]["image_urls"] == [large("OLD")]
    assert store.files[f"{bf.DATA_BASE_PATH}/{D1}/summarized_posts.json"] == other


# ------------------------------------------------------------------ inventory

def test_inventory_counts_and_pending(local_dir):
    store = FakeStore({D1: [make_post(1, image_urls=[]), make_post(2)],
                       D2: [make_post(2), make_post(3), make_post(4), make_post(5), {"url": "bad"}]},
                      reports={D2: {"unavailable": [{"url": post_url(4)}], "errors": [{"url": post_url(5)}]}})
    store.put(store.agg_name("20260104"), b"{broken")
    result = bf.run_inventory(store, [D1, D2, "20260104"], local_dir=str(local_dir), write_gcs=True)
    row1, row2 = result["rows"]
    assert row1 == {**row1, "posts": 2, "had_key": 1, "missing_key": 1, "targets": 1, "pending": 1}
    assert row2 == {**row2, "posts": 5, "had_key": 0, "missing_key": 5, "skipped_prev_day": 1,
                    "prev_day_copyable": 0, "prev_day_no_value": 1, "invalid_url": 1,
                    "known_unavailable": 1, "targets": 2, "known_errors": 1, "pending": 1}
    assert result["totals"]["pending"] == 2
    assert result["first_date_with_key"] == D1
    assert result["bad_files"][0]["date"] == "20260104"
    assert any(c[0] == "write_json" and c[1].startswith(bf.STATE_BASE_PATH + "/inventory_") for c in store.calls)
    assert list(local_dir.glob("inventory_*.json"))


def test_inventory_splits_prev_day_duplicates_by_prev_value_and_is_read_only(local_dir):
    store = FakeStore({D1: [make_post(1, image_urls=[large("A")]), make_post(2), make_post(3, image_urls=[])],
                       D2: [make_post(1), make_post(2), make_post(3), make_post(4)]})
    before = dict(store.files)
    result = bf.run_inventory(store, [D1, D2], local_dir=str(local_dir), write_gcs=False)
    row2 = result["rows"][1]
    assert row2 == {**row2, "missing_key": 4, "skipped_prev_day": 3, "prev_day_copyable": 2, "prev_day_no_value": 1,
                    "targets": 1, "pending": 1}
    assert result["totals"]["prev_day_copyable"] == 2 and result["totals"]["prev_day_no_value"] == 1
    assert store.files == before


def test_inventory_after_full_run_meets_completion_condition(local_dir):
    store = FakeStore({D1: [make_post(1), make_post(2), make_post(3), {"url": "bad"}],
                       D2: [make_post(3), make_post(2), make_post(4), make_post(5)]})
    results = {"1": ok("A"), "2": unavailable(), "3": ok("C"), "4": error(), "5": ok()}

    # D1 만 반영한 상태: D2 의 3 은 전일자에 값이 있어 다음 run 에서 복사될 게시글
    run(store, FakeClient(results), [D1], execute=True)
    partial = bf.run_inventory(store, [D1, D2], local_dir=str(local_dir), write_gcs=False)["totals"]
    assert partial["prev_day_copyable"] == 1 and partial["prev_day_no_value"] == 1 and partial["pending"] == 2

    run(store, FakeClient(results), execute=True)
    totals = bf.run_inventory(store, [D1, D2], local_dir=str(local_dir), write_gcs=False)["totals"]
    assert totals["pending"] == 0 and totals["prev_day_copyable"] == 0
    assert totals["prev_day_no_value"] == 1   # D2 의 2 (D1 에서 조회 불가)
    assert totals["missing_key"] == (totals["prev_day_no_value"] + totals["known_unavailable"]
                                     + totals["known_errors"] + totals["invalid_url"])


# ------------------------------------------------------------------ pilot

@pytest.mark.parametrize("expected, fetched, category", [
    ([large("A")], [large("A")], "match"),
    ([large("A")], ["https://pbs.twimg.com/media/A?format=jpg&name=small"], "format"),
    ([large("A"), large("B")], [large("B"), large("A")], "order"),
    ([large("A"), large("B")], [large("A")], "expected_only"),
    ([], [large("A")], "fetched_only"),
    ([large("A")], [large("B")], "both_differ"),
])
def test_classify_comparison(expected, fetched, category):
    assert bf.classify_comparison(expected, fetched) == category


def test_collect_pilot_samples_balances_photo_and_no_photo():
    posts = [make_post(i, image_urls=[large(f"P{i}")]) for i in range(1, 11)]
    posts += [make_post(i, image_urls=[]) for i in range(11, 21)]
    posts += [make_post(99)]  # 키 없음은 제외
    store = FakeStore({D1: posts})
    samples = bf.collect_pilot_samples(store, [D1], 6, random.Random(1))
    assert len(samples) == 6
    assert sum(1 for s in samples if s["expected"]) == 3
    assert all(s["post_id"] != "99" for s in samples)


def test_collect_pilot_samples_fills_from_other_pool_when_short():
    posts = [make_post(1, image_urls=[large("A")])] + [make_post(i, image_urls=[]) for i in range(2, 10)]
    samples = bf.collect_pilot_samples(FakeStore({D1: posts}), [D1], 6, random.Random(1))
    assert len(samples) == 6 and sum(1 for s in samples if s["expected"]) == 1


def test_run_pilot_reports_categories_shape_and_does_not_modify_data(local_dir):
    posts = [make_post(1, image_urls=[large("A")]), make_post(2, image_urls=[]),
             make_post(3, image_urls=[large("C"), large("D")]), make_post(4, image_urls=[])]
    store = FakeStore({D1: posts})
    before = store.files[store.agg_name(D1)]
    quoted_shape = {"media_types": [], "has_quoted": True, "quoted_photo_count": 1, "has_video": False}
    client = FakeClient({"1": ok("A"), "2": {**ok(), "shape": quoted_shape},
                         "3": ok("D", "C"), "4": unavailable()})
    result = bf.run_pilot(store, client, [D1], sample_size=4, local_dir=str(local_dir), write_gcs=False,
                          monotonic=iter([0.0, 8.0]).__next__)
    assert result["categories"] == {"match": 2, "order": 1, "unavailable": 1}
    assert result["auto_pass"] is False
    assert result["shape_counts"]["quoted"] == 1 and result["shape_counts"]["quoted_with_photo"] == 1
    assert result["seconds_per_post"] == 2.0
    assert {r["post_id"] for r in result["manual_review"]} == {"2", "3", "4"}
    assert store.files[store.agg_name(D1)] == before
    assert list(local_dir.glob("pilot_report_*.json"))


# ------------------------------------------------------------------ GcsBackfillStore

def make_bucket():
    bucket = MagicMock()
    bucket.name = "bucket"
    return bucket


def test_store_list_agg_dates_uses_match_glob():
    bucket = make_bucket()
    bucket.list_blobs.return_value = [MagicMock(name=n) for n in ("a", "b")]
    bucket.list_blobs.return_value[0].name = f"news_data/{D2}/summarized_posts_agg.json"
    bucket.list_blobs.return_value[1].name = f"news_data/{D1}/summarized_posts_agg.json"
    assert bf.GcsBackfillStore(bucket).list_agg_dates() == [D1, D2]
    assert bucket.list_blobs.call_args.kwargs["match_glob"] == "news_data/*/summarized_posts_agg.json"


def test_store_read_agg_missing_and_present():
    bucket = make_bucket()
    bucket.get_blob.return_value = None
    store = bf.GcsBackfillStore(bucket)
    assert store.read_agg(D1) is None

    blob = MagicMock(generation=7)
    blob.download_as_bytes.return_value = bf.serialize_agg([make_post(1)])
    bucket.get_blob.return_value = blob
    agg = store.read_agg(D1)
    assert agg.generation == 7 and agg.posts == [make_post(1)]
    blob.download_as_bytes.assert_called_once_with(if_generation_match=7)
    bucket.get_blob.assert_called_with(f"news_data/{D1}/summarized_posts_agg.json")


def test_store_backup_uses_generation_conditions_and_tolerates_existing_backup():
    bucket = make_bucket()
    store = bf.GcsBackfillStore(bucket)
    assert store.backup_agg(D1, 7) is True
    kwargs = bucket.copy_blob.call_args.kwargs
    assert kwargs == {"new_name": f"news_data_backup/image_urls_backfill/{D1}/summarized_posts_agg.json",
                      "if_generation_match": 0, "if_source_generation_match": 7}

    bucket.copy_blob.side_effect = PreconditionFailed("exists")
    bucket.get_blob.return_value = MagicMock()
    assert store.backup_agg(D1, 7) is False

    bucket.get_blob.return_value = None  # 백업이 없는데 실패 -> 원본이 바뀐 것
    with pytest.raises(bf.ConcurrentModificationError):
        store.backup_agg(D1, 7)


def test_store_upload_uses_generation_match_and_raises_conflict():
    bucket = make_bucket()
    blob = MagicMock(generation=8)
    bucket.blob.return_value = blob
    store = bf.GcsBackfillStore(bucket)
    assert store.upload_agg(D1, b"[]", 7) == 8
    blob.upload_from_string.assert_called_once_with(b"[]", content_type="application/json", if_generation_match=7)

    blob.upload_from_string.side_effect = PreconditionFailed("changed")
    with pytest.raises(bf.ConcurrentModificationError):
        store.upload_agg(D1, b"[]", 7)


def test_store_read_report_handles_missing_and_broken():
    bucket = make_bucket()
    store = bf.GcsBackfillStore(bucket)
    bucket.get_blob.return_value = None
    assert store.read_report(D1) is None
    blob = MagicMock()
    blob.download_as_bytes.return_value = b"{broken"
    bucket.get_blob.return_value = blob
    assert store.read_report(D1) is None
    bucket.get_blob.assert_called_with(f"news_data_backfill/image_urls/report/{D1}.json")


# ------------------------------------------------------------------ CLI

def test_main_run_defaults_to_preview_and_returns_exit_code(monkeypatch):
    store = FakeStore({"20250101": [make_post(1)]})
    assert bf.main(["run"], store=store, client=FakeClient()) == 0
    assert "image_urls" not in store.agg_posts("20250101")[0]
    assert bf.main(["run", "--execute"], store=store, client=FakeClient()) == 0
    assert store.agg_posts("20250101")[0]["image_urls"] == []


def test_main_returns_1_on_unexpected_error():
    store = FakeStore({"20250102": [make_post(1)]})
    store.read_errors["20250101"] = RuntimeError("403")
    assert bf.main(["run", "--execute"], store=store, client=FakeClient()) == 1


@pytest.mark.parametrize("argv", [["run", "--start-ymd", "2025-01-01"], ["run", "--max-posts", "0"],
                                  ["run", "--start-ymd", "20250102", "--end-ymd", "20250101"],
                                  ["run", "--delay-min", "2", "--delay-max", "1"], ["unknown"]])
def test_main_rejects_bad_arguments(argv):
    with pytest.raises(SystemExit):
        bf.main(argv, store=FakeStore(), client=FakeClient())


def test_main_inventory_and_pilot(local_dir):
    store = FakeStore({"20250101": [make_post(1, image_urls=[large("A")])]})
    assert bf.main(["inventory"], store=store) == 0
    assert bf.main(["pilot", "--sample-size", "1"], store=store, client=FakeClient({"1": ok("A")})) == 0


# ==================================================================
# 독립 검증 (tester): 전일자 값 복사·나눠 실행·무작위 시나리오
# ==================================================================

import copy as _copy

D4, D5, D6 = "20260104", "20260105", "20260106"


def ops_for(store, ymd, kinds=("backup_agg", "upload_agg", "write_report")):
    return [c[0] for c in store.calls if c[0] in kinds and c[1] == ymd]


def agg_bytes(store):
    """누적 파일(news_data/...)만 name -> bytes"""
    return {name: data for name, (data, _) in store.files.items() if name.startswith(bf.DATA_BASE_PATH + "/")}


# ------------------------------------------------------------------ 요구 1: 복사 규칙 (run 수준)

def test_tester_run_copies_empty_list_and_skips_non_list_prev_values(caplog):
    """D-1 값이 [] 면 [] 로 복사, None/문자열/dict 면 복사하지 않고 경고, text 없는 게시글은 맨 뒤에 복사"""
    d1 = [make_post(1, image_urls=[]), make_post(2, image_urls=None), make_post(3, image_urls="x"),
          make_post(4, image_urls={"a": 1}), make_post(5), make_post(6, image_urls=[large("F")])]
    d2 = [make_post(1), make_post(2), make_post(3), make_post(4), make_post(5), {"url": post_url(6), "id": "6"}]
    store = FakeStore({D1: d1, D2: d2})
    d1_before = store.files[store.agg_name(D1)]
    client = FakeClient({"5": unavailable()})
    summary = run(store, client, execute=True)

    assert client.calls == ["5"]                                  # D2 는 하나도 조회하지 않음
    assert store.files[store.agg_name(D1)] == d1_before           # D1 은 바꿀 게시글이 없어 올리지 않음
    assert ops_for(store, D1) == ["write_report"]
    posts = store.agg_posts(D2)
    assert posts[0]["image_urls"] == [] and list(posts[0]).index("image_urls") == list(posts[0]).index("text") + 1
    for i in (1, 2, 3, 4):
        assert "image_urls" not in posts[i]
    assert posts[5] == {"url": post_url(6), "id": "6", "image_urls": [large("F")]}
    report = store.read_report(D2)
    assert report == {**report, "copied": 2, "copied_total": 2, "prev_day_no_value": 4, "skipped_prev_day": 6,
                      "filled": 0, "filled_total": 0, "remaining": 0, "errors": [], "unavailable": []}
    assert summary.copied == 2 and summary.fetched == 1
    assert sum("목록이 아니라" in r.message for r in caplog.records) == 3


def test_tester_copied_list_is_independent_object():
    """복사한 목록은 D-1 항목의 목록·조회 결과(memo)와 다른 객체다 (한쪽 수정이 다른 쪽에 번지지 않음)"""
    prev_value = [large("A")]
    prev = bf.index_posts_by_url([make_post(1, image_urls=prev_value)])
    selection = bf.select_targets([make_post(1)], prev, set())
    updated = bf.apply_image_urls([make_post(1)], selection.copies)
    assert updated[0]["image_urls"] == prev_value
    assert updated[0]["image_urls"] is not prev_value
    updated[0]["image_urls"].append("mutated")
    assert prev_value == [large("A")]


def test_tester_run_chain_lists_are_not_shared_between_days(monkeypatch):
    """한 실행 안에서 D1 -> D2 -> D3 로 이어 복사한 목록과 조회 결과가 서로 같은 객체를 공유하지 않는다"""
    remembered = {}
    real_remember = bf.remember_day

    def spy(cache, ymd, posts):
        remembered[ymd] = posts
        return real_remember(cache, ymd, posts)

    monkeypatch.setattr(bf, "remember_day", spy)
    fetched = ok("A")
    store = FakeStore({D1: [make_post(1)], D2: [make_post(1)], D3: [make_post(1)]})
    for execute in (False, True):
        remembered.clear()
        run(_copy.deepcopy(store), FakeClient({"1": fetched}), execute=execute)
        lists = [remembered[d][0]["image_urls"] for d in (D1, D2, D3)] + [fetched["image_urls"]]
        assert all(v == [large("A")] for v in lists)
        assert len({id(v) for v in lists}) == 4


# ------------------------------------------------------------------ 요구 2: D-1 값의 출처

def test_tester_failed_prev_day_copies_gcs_original_values_only():
    """D-1 반영이 충돌로 실패하면 GCS 원본에 원래 있던 값은 복사하고, 이번에 조회한(반영 못 한) 값은 복사하지 않는다"""
    store = FakeStore({D1: [make_post(1, image_urls=[large("A")]), make_post(2)],
                       D2: [make_post(1), make_post(2), make_post(3)]})
    store.conflict_dates.add(D1)
    client = FakeClient({"2": ok("B"), "3": ok("C")})
    run(store, client, execute=True)
    assert client.calls == ["2", "3"]
    posts = store.agg_posts(D2)
    assert posts[0]["image_urls"] == [large("A")]
    assert "image_urls" not in posts[1]
    assert posts[2]["image_urls"] == [large("C")]
    assert store.read_report(D1) is None
    report = store.read_report(D2)
    assert report == {**report, "copied": 1, "prev_day_no_value": 1, "skipped_prev_day": 2, "filled": 1}


def test_tester_verify_failed_prev_day_copies_gcs_original_values_only(monkeypatch):
    store = FakeStore({D1: [make_post(1, image_urls=[large("A")]), make_post(2)],
                       D2: [make_post(1), make_post(2)]})
    real_check = bf.check_only_image_urls_added
    calls = []

    def fail_d1(original, updated, indices):
        calls.append(1)
        return (False, "변조") if len(calls) == 1 else real_check(original, updated, indices)

    monkeypatch.setattr(bf, "check_only_image_urls_added", fail_d1)
    summary = run(store, FakeClient({"2": ok("B")}), execute=True)
    assert summary.verify_failed_dates == [D1] and summary.uploaded_dates == [D2]
    posts = store.agg_posts(D2)
    assert posts[0]["image_urls"] == [large("A")] and "image_urls" not in posts[1]
    assert store.read_report(D1) is None


def test_tester_prev_day_not_in_date_list_is_read_from_gcs_not_from_older_processed_day():
    """D2 가 GCS 에 있지만 넘긴 일자 목록에 없으면, D3 의 전일자는 (이번에 처리한 D1 이 아니라) GCS 의 D2 다"""
    store = FakeStore({D1: [make_post(1)], D2: [make_post(1, image_urls=[large("OLD")]), make_post(2)],
                       D3: [make_post(1), make_post(2)]})
    d2_before = store.files[store.agg_name(D2)]
    client = FakeClient({"1": ok("A")})
    run(store, client, [D1, D3], execute=True)
    assert client.calls == ["1"]
    assert store.files[store.agg_name(D2)] == d2_before
    posts = store.agg_posts(D3)
    assert posts[0]["image_urls"] == [large("OLD")]      # GCS D2 의 값
    assert "image_urls" not in posts[1]                   # GCS D2 에 값 없음 -> 키 없이 (조회도 안 함)
    assert store.read_report(D3) == {**store.read_report(D3), "copied": 1, "prev_day_no_value": 1}


def test_tester_missing_file_day_in_date_list_breaks_chain_and_uses_memo():
    """중간 일자 파일이 없으면 다음 일자는 전일자 중복이 아니라 조회 대상이 된다 (같은 ID 는 메모로 1회 조회)"""
    store = FakeStore({D1: [make_post(1)], D3: [make_post(1), make_post(2)], D4: [make_post(2)]})
    client = FakeClient({"1": ok("A"), "2": ok("B")})
    run(store, client, [D1, D2, D3, D4], execute=True)
    assert client.calls == ["1", "2"]
    assert [p["image_urls"] for p in store.agg_posts(D3)] == [[large("A")], [large("B")]]
    assert store.read_report(D3) == {**store.read_report(D3), "filled": 2, "copied": 0, "skipped_prev_day": 0}
    assert store.read_report(D4) == {**store.read_report(D4), "filled": 0, "copied": 1}


def test_tester_malformed_file_inside_range_aborts_run_without_writing_it(local_dir):
    """(현재 동작 기록) 실행 범위 안 일자의 누적 파일 형식이 잘못되면 run 은 그 일자에서 예외로 멈춘다.
    앞 일자는 반영돼 있고, 그 일자와 뒤 일자에는 아무것도 쓰지 않는다. main 은 1 을 돌려준다."""
    store = FakeStore({D1: [make_post(1)], D3: [make_post(1)]})
    store.put(store.agg_name(D2), b"{broken")
    with pytest.raises(bf.AggFormatError):
        run(store, FakeClient(), execute=True)
    assert store.agg_posts(D1)[0]["image_urls"] == []
    assert ops_for(store, D2) == [] and ops_for(store, D3) == []


# ------------------------------------------------------------------ 요구 3: 3일 이상 연속

def test_tester_five_day_chain_fetches_once_and_preview_matches_execute(local_dir):
    aggs = {d: [make_post(9, title=d), make_post(1)] for d in (D1, D2, D3, D4, D5)}
    aggs[D1] = [make_post(1)]
    results = {"1": ok("A", "B"), "9": ok()}
    preview_store = FakeStore(aggs)
    pclient = FakeClient(results)
    run(preview_store, pclient, execute=False)
    store = FakeStore(aggs)
    client = FakeClient(results)
    summary = run(store, client, execute=True)
    assert client.calls == pclient.calls == ["1", "9"]
    for d in (D2, D3, D4, D5):
        posts = store.agg_posts(d)
        assert posts[1]["image_urls"] == [large("A"), large("B")]
        preview = json.loads((local_dir / "preview" / f"{d}.json").read_text(encoding="utf-8"))
        added = {p["url"]: p["image_urls"] for p in posts}
        assert {**preview["preview_fills"], **preview["preview_copies"]} == added
    assert summary.fetched == 2 and summary.copied == 4 + 3 and summary.uploaded_dates == [D1, D2, D3, D4, D5]


# ------------------------------------------------------------------ 요구 5: 복사와 중단 조건

def test_tester_copies_do_not_reset_or_count_consecutive_errors():
    """복사는 연속 오류 계산에 영향이 없다: D1 끝의 오류 5건 + D2 의 복사 + 오류 5건 = 연속 10건으로 중단"""
    d1 = [make_post(1)] + [make_post(i) for i in range(10, 15)]
    d2 = [make_post(1)] + [make_post(i) for i in range(20, 30)]
    client = FakeClient({"1": ok("A")}, default=error())
    store = FakeStore({D1: d1, D2: d2})
    summary = run(store, client, execute=True)
    assert summary.stop_reason == "consecutive_errors" and summary.exit_code == 1
    assert client.calls == ["1"] + [str(i) for i in range(10, 15)] + [str(i) for i in range(20, 25)]
    assert store.agg_posts(D2)[0]["image_urls"] == [large("A")]   # 처리 중이던 일자의 복사분은 반영
    report = store.read_report(D2)
    assert report == {**report, "copied": 1, "remaining": 5, "filled": 0}
    assert len(report["errors"]) == 5


def test_tester_max_posts_zero_fetch_date_with_copies_not_applied_and_report_untouched():
    """한도에 걸린 뒤의 일자는 복사만 있어도, 조회 대상과 복사가 함께 있어도 읽지 않는다. 기존 보고서도 그대로"""
    old = {"errors": [{"url": post_url(2), "reason": "old"}], "filled_total": 7, "copied_total": 3}
    store = FakeStore({D1: [make_post(1)], D2: [make_post(1), make_post(2)]}, reports={D2: old})
    summary = run(store, FakeClient({"1": ok("A")}), execute=True, max_posts=1)
    assert summary.stop_reason == "max_posts"
    assert store.read_report(D2) == old
    assert "image_urls" not in store.agg_posts(D2)[0]
    assert summary.copied == 0


# ------------------------------------------------------------------ 요구 7: 안전장치

@pytest.mark.parametrize("value", [None, "x", 0, {}, [], [large("OLD")], False])
def test_tester_existing_key_with_any_value_is_never_changed(value):
    store = FakeStore({D1: [make_post(1, image_urls=[large("A")])],
                       D2: [make_post(1, image_urls=value), make_post(2)]})
    before = store.agg_posts(D2)
    run(store, FakeClient({"2": ok("B")}), execute=True)
    after = store.agg_posts(D2)
    assert after[0] == before[0] and list(after[0]) == list(before[0])
    assert after[1]["image_urls"] == [large("B")]


def test_tester_backup_stays_first_original_across_split_runs():
    store = FakeStore({D1: [make_post(1), make_post(2), make_post(3)]})
    original = store.files[store.agg_name(D1)][0]
    for _ in range(3):
        run(store, FakeClient(), execute=True, max_posts=1)
    assert all("image_urls" in p for p in store.agg_posts(D1))
    assert store.files[store.backup_name(D1)][0] == original


# ------------------------------------------------------------------ 요구 9: 보고서 값

def test_tester_report_totals_not_inflated_by_failed_apply_and_converge():
    store = FakeStore({D1: [make_post(1), make_post(2)], D2: [make_post(1), make_post(3)]})
    store.conflict_dates.add(D1)
    run(store, FakeClient(), execute=True)
    assert store.read_report(D1) is None
    assert store.read_report(D2) == {**store.read_report(D2), "copied": 0, "copied_total": 0,
                                      "prev_day_no_value": 1, "filled": 1, "filled_total": 1}
    store.conflict_dates.clear()
    run(store, FakeClient(), execute=True)
    r1, r2 = store.read_report(D1), store.read_report(D2)
    assert r1 == {**r1, "filled": 2, "filled_total": 2, "copied_total": 0}
    assert r2 == {**r2, "copied": 1, "copied_total": 1, "filled": 0, "filled_total": 1, "prev_day_no_value": 0,
                  "skipped_prev_day": 1}
    snapshot = dict(store.files)
    client = FakeClient()
    store.calls.clear()
    run(store, client, execute=True)
    assert client.calls == [] and store.files == snapshot


def test_tester_partial_runs_report_remaining_errors_and_totals():
    """나눠 실행한 일자의 remaining·errors·unavailable·*_total 이 실행마다 맞게 바뀐다"""
    state = {"2": 0}

    def flaky_2():
        state["2"] += 1
        return error(f"e{state['2']}") if state["2"] <= 3 else ok("Two")

    results = {"1": ok("A"), "2": flaky_2, "3": unavailable(), "4": ok("D"), "5": ok("E")}
    store = FakeStore({D1: [make_post(i) for i in (1, 2, 3, 4)], D2: [make_post(1), make_post(4), make_post(5)]})

    run(store, FakeClient(results), execute=True, max_posts=2)          # 1 ok, 2 error
    r = store.read_report(D1)
    assert r == {**r, "filled": 1, "filled_total": 1, "remaining": 2, "unavailable": []}
    assert r["errors"] == [{"url": post_url(2), "reason": "e1"}]
    assert store.read_report(D2) is None

    run(store, FakeClient(results), execute=True, max_posts=2)          # 2 error, 3 unavailable
    r = store.read_report(D1)
    assert r == {**r, "filled": 0, "filled_total": 1, "remaining": 1}
    assert r["errors"] == [{"url": post_url(2), "reason": "e2"}]
    assert [u["url"] for u in r["unavailable"]] == [post_url(3)]

    run(store, FakeClient(results), execute=True)                       # 2 error, 4 ok, D2 복사·조회
    r = store.read_report(D1)
    assert r == {**r, "filled": 1, "filled_total": 2, "remaining": 0}
    assert r["errors"] == [{"url": post_url(2), "reason": "e3"}]
    r2 = store.read_report(D2)
    assert r2 == {**r2, "copied": 2, "copied_total": 2, "filled": 1, "filled_total": 1, "remaining": 0}

    client = FakeClient(results)
    run(store, client, execute=True)                                    # 2 ok
    assert client.calls == ["2"]
    r = store.read_report(D1)
    assert r == {**r, "filled": 1, "filled_total": 3, "remaining": 0, "errors": []}
    assert [u["url"] for u in r["unavailable"]] == [post_url(3)]
    assert store.read_report(D2)["copied_total"] == 2 and store.read_report(D2)["filled_total"] == 1


# ------------------------------------------------------------------ 요구 10: inventory 는 누적 파일을 쓰지 않음

def test_tester_inventory_with_gcs_write_only_writes_inventory_json(local_dir):
    store = FakeStore({D1: [make_post(1, image_urls=[large("A")])], D2: [make_post(1), make_post(2)]})
    before = agg_bytes(store)
    bf.run_inventory(store, [D1, D2], local_dir=str(local_dir), write_gcs=True)
    writes = [c for c in store.calls if c[0] != "read_agg"]
    assert len(writes) == 1 and writes[0][0] == "write_json"
    assert writes[0][1].startswith(bf.STATE_BASE_PATH + "/inventory_")
    assert agg_bytes(store) == before


# ------------------------------------------------------------------ 같은 파일 안의 중복 url

def test_tester_duplicate_url_in_same_file_fetched_once_and_both_filled():
    store = FakeStore({D1: [make_post(1), make_post(1, title="dup")], D2: [make_post(1)]})
    client = FakeClient({"1": ok("A")})
    run(store, client, execute=True)
    assert client.calls == ["1"]
    assert [p["image_urls"] for p in store.agg_posts(D1)] == [[large("A")], [large("A")]]
    assert store.agg_posts(D2)[0]["image_urls"] == [large("A")]
    assert store.read_report(D1)["filled"] == 2


def test_tester_url_less_and_non_string_url_posts_are_left_alone():
    d1 = [{"text": "no url"}, {"url": None, "text": "t"}, {"url": 123, "text": "t"}, make_post(1)]
    d2 = [{"text": "no url"}, {"url": None, "text": "t"}, {"url": 123, "text": "t"}, make_post(1)]
    store = FakeStore({D1: d1, D2: d2})
    run(store, FakeClient({"1": ok("A")}), execute=True)
    for d, original in ((D1, d1), (D2, d2)):
        posts = store.agg_posts(d)
        assert posts[:3] == original[:3]
        assert posts[3]["image_urls"] == [large("A")]
    assert store.read_report(D2)["invalid_url"] == ["", "", ""]


# ------------------------------------------------------------------ 오류 뒤 재실행에서 이어 복사

def test_tester_prev_day_error_then_rerun_fills_and_copies_in_same_run():
    store = FakeStore({D1: [make_post(1)], D2: [make_post(1)], D3: [make_post(1)]})
    run(store, FakeClient({"1": error()}), execute=True)
    assert all("image_urls" not in store.agg_posts(d)[0] for d in (D1, D2, D3))
    assert [e["url"] for e in store.read_report(D1)["errors"]] == [post_url(1)]
    assert store.read_report(D2) is None and store.read_report(D3) is None   # 할 일이 없는 일자는 보고서 없음

    client = FakeClient({"1": ok("A")})
    run(store, client, execute=True)
    assert client.calls == ["1"]
    assert all(store.agg_posts(d)[0]["image_urls"] == [large("A")] for d in (D1, D2, D3))
    assert store.read_report(D1)["errors"] == []
    assert store.read_report(D3) == {**store.read_report(D3), "copied": 1, "copied_total": 1}


# ------------------------------------------------------------------ 나눠 실행 vs 한 번에 실행 (결정적 시나리오)

def _scenario_aggs():
    return {
        D1: [make_post(1), make_post(2), make_post(3)],
        D2: [make_post(1), make_post(2), make_post(4), make_post(5)],
        D3: [make_post(1), make_post(4), make_post(6)],
        D5: [make_post(1), make_post(6), make_post(7)],            # D4 없음
        D6: [make_post(7), make_post(1)],
    }


_SCENARIO_RESULTS = {"1": ok("A"), "2": unavailable(), "3": ok(), "4": ok("D", "E"), "5": ok("F"),
                     "6": ok("G"), "7": ok()}


def _final_state(store):
    files = {n: d for n, d in agg_bytes(store).items()}
    reports = {}
    for ymd in store.list_agg_dates():
        r = store.read_report(ymd)
        if r is not None:
            reports[ymd] = (r["filled_total"], r["copied_total"], r["remaining"],
                            sorted(u["url"] for u in r["unavailable"]), sorted(e["url"] for e in r["errors"]))
    return files, reports


def test_tester_recent_range_first_then_full_converges_to_one_shot():
    one_shot = FakeStore(_scenario_aggs())
    run(one_shot, FakeClient(_SCENARIO_RESULTS), execute=True)

    split = FakeStore(_scenario_aggs())
    run(split, FakeClient(_SCENARIO_RESULTS), [D5, D6], execute=True)     # 최근 일자 먼저
    run(split, FakeClient(_SCENARIO_RESULTS), [D2, D3], execute=True)
    run(split, FakeClient(_SCENARIO_RESULTS), execute=True)               # 전체
    assert _final_state(split) == _final_state(one_shot)


def test_tester_max_posts_one_at_a_time_converges_to_one_shot():
    one_shot = FakeStore(_scenario_aggs())
    run(one_shot, FakeClient(_SCENARIO_RESULTS), execute=True)

    split = FakeStore(_scenario_aggs())
    for _ in range(30):
        summary = run(split, FakeClient(_SCENARIO_RESULTS), execute=True, max_posts=1)
        if summary.stop_reason is None:
            break
    else:
        pytest.fail("max_posts=1 로 30회 실행해도 끝나지 않음")
    assert _final_state(split) == _final_state(one_shot)


def test_tester_cli_split_ranges_converge_to_one_shot():
    one_shot = FakeStore(_scenario_aggs())
    assert bf.main(["run", "--execute"], store=one_shot, client=FakeClient(_SCENARIO_RESULTS)) == 0

    split = FakeStore(_scenario_aggs())
    for start, end in ((D3, D6), (D1, D2), (D1, D6)):
        assert bf.main(["run", "--execute", "--start-ymd", start, "--end-ymd", end],
                       store=split, client=FakeClient(_SCENARIO_RESULTS)) == 0
    assert _final_state(split) == _final_state(one_shot)


# ------------------------------------------------------------------ 무작위 시나리오 속성 테스트

class _WorldClient:
    """게시글 ID 별 진짜 결과. transient 는 정해진 횟수만큼 오류 뒤 성공 (실행을 넘어 상태 유지)"""

    def __init__(self, truth, state):
        self.truth, self.state, self.calls = truth, state, []

    def fetch(self, post_id):
        self.calls.append(post_id)
        kind, urls, n = self.truth[post_id]
        self.state[post_id] = self.state.get(post_id, 0) + 1
        if kind == "unavailable":
            return unavailable()
        if kind == "error" or (kind == "transient" and self.state[post_id] <= n):
            return error()
        return {"status": "ok", "image_urls": list(urls), "detail": None, "shape": None}


def _random_world(rng):
    n_days = rng.randint(3, 7)
    dates = [f"202601{d:02d}" for d in range(1, n_days + 1)]
    missing = set(rng.sample(dates[1:-1], k=min(len(dates) - 2, rng.choice([0, 0, 1]))))
    ids = [str(i) for i in range(1, rng.randint(5, 14))]
    truth = {}
    for i in ids:
        kind = rng.choices(["ok", "unavailable", "error", "transient"], weights=[6, 1, 1, 2])[0]
        truth[i] = (kind, [large(f"K{i}x{j}") for j in range(rng.randint(0, 3))], rng.randint(1, 2))
    aggs, window = {}, []
    for ymd in dates:
        window = [i for i in window if rng.random() < 0.7] + rng.sample(ids, k=rng.randint(1, 4))
        window = list(dict.fromkeys(window))
        if ymd in missing:
            continue
        posts = []
        for i in window:
            post = make_post(i)
            r = rng.random()
            if r < 0.12 and truth[i][0] in ("ok", "transient"):
                post["image_urls"] = list(truth[i][1])           # 운영 배치가 넣은 값 (진짜 값과 같음)
            elif r < 0.16:
                post["image_urls"] = rng.choice([None, "bad"])   # 목록이 아닌 기존 값
            if rng.random() < 0.1:
                del post["text"]
            posts.append(post)
        if rng.random() < 0.15 and posts:
            dup = dict(rng.choice(posts))
            dup.pop("image_urls", None)
            posts.insert(rng.randint(0, len(posts)), dup)         # 같은 url 이 두 번
        if rng.random() < 0.2:
            posts.insert(rng.randint(0, len(posts)), {"url": "https://x.com/user", "text": "bad"})
        rng.shuffle(posts)
        aggs[ymd] = posts
    return dates, aggs, truth


def _run_until_stable(store, truth, state, max_rounds=25):
    permanent_errors = {i for i, (kind, _, _) in truth.items() if kind == "error"}
    for _ in range(max_rounds):
        before = agg_bytes(store)
        client = _WorldClient(truth, state)
        summary = run(store, client, execute=True)
        if summary.stop_reason is None and agg_bytes(store) == before and set(client.calls) <= permanent_errors:
            return
    pytest.fail("수렴하지 않음")


def _check_world_invariants(store, aggs, truth, local_dir):
    for ymd, original in aggs.items():
        final = store.agg_posts(ymd)
        gained = {i for i, (b, a) in enumerate(zip(original, final)) if "image_urls" not in b and "image_urls" in a}
        # (a) image_urls 추가 외 변화 없음 (게시글 수·순서·키 순서 포함)
        ok_, reason = bf.check_only_image_urls_added(original, final, gained)
        assert ok_, (ymd, reason)
        # (b) 새로 넣은 값은 진짜 값과 같다
        for i in gained:
            post_id = bf.extract_post_id(final[i]["url"])
            assert final[i]["image_urls"] == truth[post_id][1], (ymd, i)
            assert truth[post_id][0] in ("ok", "transient")
        # 백업은 최초 원본
        if store.backup_name(ymd) in store.files:
            assert store.files[store.backup_name(ymd)][0] == bf.serialize_agg(original)
        else:
            assert not gained
        # 보고서 누적값 = 실제로 채운 수 / 복사한 수
        prev = aggs.get(bf.prev_ymd(ymd))
        prev_urls = {p.get("url") for p in prev} if prev else set()
        filled = sum(1 for i in gained if final[i]["url"] not in prev_urls)
        copied = sum(1 for i in gained if final[i]["url"] in prev_urls)
        report = store.read_report(ymd)
        if report is None:
            assert not gained
        else:
            assert (report["filled_total"], report["copied_total"], report["remaining"]) == (filled, copied, 0), ymd
    # (b') 같은 url 은 모든 일자에서 같은 목록 값 또는 키 없음/목록 아닌 기존 값
    values = {}
    for ymd in aggs:
        for post in store.agg_posts(ymd):
            if isinstance(post.get("image_urls"), list) and isinstance(post.get("url"), str):
                values.setdefault(post["url"], set()).add(tuple(post["image_urls"]))
    assert all(len(v) == 1 for v in values.values())

    # (d) inventory 완료 조건
    totals = bf.run_inventory(store, sorted(aggs), local_dir=str(local_dir), write_gcs=False)["totals"]
    assert totals.get("pending", 0) == 0 and totals.get("prev_day_copyable", 0) == 0
    assert totals.get("missing_key", 0) == (totals.get("prev_day_no_value", 0) + totals.get("known_unavailable", 0)
                                            + totals.get("known_errors", 0) + totals.get("invalid_url", 0))

    # (c) 다시 실행해도 누적 파일·백업은 바뀌지 않고 조회는 영구 오류만
    snapshot = {n: d for n, (d, _) in store.files.items() if not n.startswith(bf.STATE_BASE_PATH)}
    store.calls.clear()
    client = _WorldClient(truth, {})
    summary = run(store, client, execute=True)
    assert set(client.calls) <= {i for i, (k, _, _) in truth.items() if k == "error"}
    assert summary.copied == 0 and summary.filled == 0
    assert not [c for c in store.calls if c[0] in ("upload_agg", "backup_agg")]
    assert {n: d for n, (d, _) in store.files.items() if not n.startswith(bf.STATE_BASE_PATH)} == snapshot


def _check_copies_match_gcs_prev_day(store, aggs):
    """어느 시점이든: 배치가 넣은 값 중 전일자 중복(D-1 파일에 같은 url)인 게시글의 값은 GCS D-1 의 첫 항목 값과 같다.
    (반영에 실패한 D-1 값이나 미리보기 값을 복사하면 깨진다)"""
    for ymd, original in aggs.items():
        prev_ymd = bf.prev_ymd(ymd)
        if prev_ymd not in aggs:
            continue
        prev_now = bf.index_posts_by_url(store.agg_posts(prev_ymd))
        for before, after in zip(original, store.agg_posts(ymd)):
            if "image_urls" in before or "image_urls" not in after or after.get("url") not in prev_now:
                continue
            assert prev_now[after["url"]].get("image_urls") == after["image_urls"], (ymd, after["url"])


@pytest.mark.parametrize("seed", range(120))
def test_tester_random_split_runs_converge_to_one_shot(seed, local_dir, monkeypatch):
    rng = random.Random(seed)
    dates, aggs, truth = _random_world(rng)

    one_shot = FakeStore(aggs)
    _run_until_stable(one_shot, truth, {})
    _check_world_invariants(one_shot, aggs, truth, local_dir)

    split = FakeStore(aggs)
    state = {}
    real_dates = split.list_agg_dates()
    for _ in range(rng.randint(1, 6)):
        lo = rng.randrange(len(real_dates))
        hi = rng.randrange(lo, len(real_dates))
        chosen = real_dates[lo:hi + 1]
        rng.shuffle(chosen)
        max_posts = rng.choice([None, 1, 2, 3])
        if rng.random() < 0.3:
            before = dict(split.files)
            run(split, _WorldClient(truth, dict(state)), chosen, execute=False, max_posts=max_posts)
            assert split.files == before
            continue
        split.conflict_dates = set(rng.sample(chosen, k=1)) if rng.random() < 0.25 else set()
        if rng.random() < 0.25:
            target = rng.choice(chosen)
            real_check = bf.check_only_image_urls_added
            monkeypatch.setattr(bf, "check_only_image_urls_added",
                                lambda o, u, i, _t=target, _seen=[]: (
                                    (False, "변조") if (_seen.append(1) or len(_seen) == 1) else real_check(o, u, i)))
            run(split, _WorldClient(truth, state), chosen, execute=True, max_posts=max_posts)
            monkeypatch.setattr(bf, "check_only_image_urls_added", real_check)
        else:
            run(split, _WorldClient(truth, state), chosen, execute=True, max_posts=max_posts)
        split.conflict_dates = set()
        _check_copies_match_gcs_prev_day(split, aggs)

    _run_until_stable(split, truth, state)
    _check_copies_match_gcs_prev_day(split, aggs)
    _check_world_invariants(split, aggs, truth, local_dir)
    assert _final_state(split) == _final_state(one_shot)


@pytest.mark.parametrize("seed", range(60))
def test_tester_random_preview_matches_execute(seed, local_dir):
    """같은 시작 상태·같은 조회 결과면 미리보기의 채움·복사 예정 값이 실제 반영 결과와 같다 (나눠 실행 도중 상태 포함)"""
    rng = random.Random(1000 + seed)
    dates, aggs, truth = _random_world(rng)
    store = FakeStore(aggs)
    state = {}
    if rng.random() < 0.5:   # 일부를 먼저 반영해 둔 중간 상태에서 비교
        run(store, _WorldClient(truth, state), execute=True, max_posts=rng.randint(1, 4))
    max_posts = rng.choice([None, 2, 5])

    preview_dir = local_dir / "preview"
    if preview_dir.exists():
        for f in preview_dir.iterdir():
            f.unlink()
    before_files = dict(store.files)
    run(store, _WorldClient(truth, dict(state)), execute=False, max_posts=max_posts)
    assert store.files == before_files
    previews = {p.stem: json.loads(p.read_text(encoding="utf-8")) for p in preview_dir.glob("*.json")} \
        if preview_dir.exists() else {}

    before_posts = {ymd: store.agg_posts(ymd) for ymd in store.list_agg_dates()}
    run(store, _WorldClient(truth, dict(state)), execute=True, max_posts=max_posts)
    for ymd, before in before_posts.items():
        after = store.agg_posts(ymd)
        added = {a["url"]: a["image_urls"] for b, a in zip(before, after) if "image_urls" not in b and "image_urls" in a}
        if ymd in previews:
            p = previews[ymd]
            assert {**p["preview_fills"], **p["preview_copies"]} == added, ymd
        else:
            assert added == {}, ymd
