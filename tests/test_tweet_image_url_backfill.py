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
    selection = bf.select_targets(posts, prev_urls={post_url(4)}, known_unavailable_urls={post_url(5)})
    assert [(t.index, t.post_id) for t in selection.targets] == [(0, "1"), (7, "6")]
    assert selection.had_key == 2
    assert selection.skipped_prev_day == 1
    assert selection.skipped_unavailable == 1
    assert selection.invalid_url == ["https://x.com/user", ""]
    assert selection.missing_key == 6


def test_select_targets_prev_day_check_uses_url_regardless_of_prev_key():
    """전일자 항목에 image_urls 가 있든 없든 url 만 같으면 건너뛴다 (판정은 url 집합만 본다)"""
    selection = bf.select_targets([make_post(1)], prev_urls={post_url(1)}, known_unavailable_urls=set())
    assert selection.targets == [] and selection.skipped_prev_day == 1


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
           "filled_total": 5}
    selection = bf.Selection(had_key=1, skipped_prev_day=2, invalid_url=["bad"])
    report = bf.merge_report(old, "20260101", 10, selection, 3,
                             [{"url": "u1", "reason": "deleted"}, {"url": "u2", "reason": "deleted"}],
                             [{"url": "u3", "reason": "HTTP 429"}], 0, "T")
    assert [item["url"] for item in report["unavailable"]] == ["u1", "u2"]
    assert report["errors"] == [{"url": "u3", "reason": "HTTP 429"}]
    assert report["filled"] == 3 and report["filled_total"] == 8
    assert report["invalid_url"] == ["bad"]
    assert report["skipped_prev_day"] == 2 and report["had_key"] == 1 and report["posts"] == 10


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


def test_run_skips_prev_day_posts_and_fills_only_first_date():
    """3일 연속 겹치는 게시글은 처음 나온 일자에만 채우고, 같은 실행에서 한 번만 조회한다"""
    store = FakeStore({D1: [make_post(1)], D2: [make_post(1), make_post(2)], D3: [make_post(1), make_post(2)]})
    client = FakeClient({"1": ok("A"), "2": ok("B")})
    run(store, client, execute=True)
    assert client.calls == ["1", "2"]
    assert store.agg_posts(D1)[0]["image_urls"] == [large("A")]
    assert "image_urls" not in store.agg_posts(D2)[0]
    assert store.agg_posts(D2)[1]["image_urls"] == [large("B")]
    assert all("image_urls" not in post for post in store.agg_posts(D3))
    assert store.read_report(D3) is None   # 조회 대상이 없던 일자는 보고서를 쓰지 않음


def test_run_result_does_not_depend_on_date_order():
    aggs = {D1: [make_post(1), make_post(5)], D2: [make_post(1), make_post(2)], D3: [make_post(2), make_post(3)]}
    results = {"1": ok("A"), "2": ok("B"), "3": ok(), "5": unavailable()}
    store_asc, store_desc = FakeStore(aggs), FakeStore(aggs)
    run(store_asc, FakeClient(results), [D1, D2, D3], execute=True)
    run(store_desc, FakeClient(results), [D3, D2, D1], execute=True)
    for ymd in (D1, D2, D3):
        assert store_asc.agg_posts(ymd) == store_desc.agg_posts(ymd)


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
    clock = iter([0.0, 0.0, 61.0])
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
    flags = iter([False, True])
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
    assert row2 == {**row2, "posts": 5, "had_key": 0, "missing_key": 5, "skipped_prev_day": 1, "invalid_url": 1,
                    "known_unavailable": 1, "targets": 2, "known_errors": 1, "pending": 1}
    assert result["totals"]["pending"] == 2
    assert result["first_date_with_key"] == D1
    assert result["bad_files"][0]["date"] == "20260104"
    assert any(c[0] == "write_json" and c[1].startswith(bf.STATE_BASE_PATH + "/inventory_") for c in store.calls)
    assert list(local_dir.glob("inventory_*.json"))


def test_inventory_pending_is_zero_after_full_run(local_dir):
    store = FakeStore({D1: [make_post(1), make_post(2), make_post(3)], D2: [make_post(3), make_post(4)]})
    run(store, FakeClient({"2": unavailable(), "4": error()}), execute=True)
    result = bf.run_inventory(store, [D1, D2], local_dir=str(local_dir), write_gcs=False)
    assert result["totals"]["pending"] == 0
    assert result["totals"]["missing_key"] == (result["totals"]["skipped_prev_day"] + result["totals"]["known_unavailable"]
                                               + result["totals"]["known_errors"] + result["totals"]["invalid_url"])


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
