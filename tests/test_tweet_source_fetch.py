import os
import site
import json
import datetime as dt

import pytest
import requests
from unittest.mock import MagicMock

src_path = os.path.dirname(__file__)
pjt_home_path = os.path.abspath(os.path.join(src_path, os.pardir))
site.addsitedir(pjt_home_path)

from src.services import tweet_source_fetch as sf


# ------------------------------------------------------------------ 테스트 도우미
# 고정 입력은 모두 지어낸 글이다. 응답의 모양(키, facet 형식)만 FxTwitter /2/status 응답과 같게 만든다.

USER = "sample_user"
TWITTER_EPOCH_MS = 1288834974657


def id_for(when: dt.datetime, seq: int = 0) -> str:
    """작성 시각(UTC)에 맞는 글 id 를 만든다 ((id >> 22) + 1288834974657 = 밀리초)."""
    ms = int(when.timestamp() * 1000)
    return str(((ms - TWITTER_EPOCH_MS) << 22) + seq)


T1 = dt.datetime(2026, 12, 5, 9, 30, 15, tzinfo=dt.timezone.utc)
ID1 = id_for(T1)
ID2 = id_for(dt.datetime(2026, 12, 5, 11, 0, 0, tzinfo=dt.timezone.utc))
ID3 = id_for(dt.datetime(2026, 12, 6, 1, 2, 3, tzinfo=dt.timezone.utc))


def ts_of(post_id: str) -> int:
    return ((int(post_id) >> 22) + TWITTER_EPOCH_MS) // 1000


def url_facet(tco, display, replacement="https://example.com/some/long/path", start=0):
    return {"type": "url", "indices": [start, start + len(tco)], "original": tco,
            "replacement": replacement, "display": display}


def media_facet(tco, start=0):
    return {"type": "media", "indices": [start, start + len(tco)], "id": "1",
            "display": "pic.x.com/abcdef", "original": tco,
            "replacement": "https://x.com/sample_user/status/1/photo/1"}


def photo(key, ext="jpg"):
    return {"type": "photo", "id": "1", "url": f"https://pbs.twimg.com/media/{key}.{ext}?name=orig",
            "width": 100, "height": 100}


def video():
    return {"type": "video", "id": "2", "url": "https://video.twimg.com/ext_tw_video/2/vid/a.mp4",
            "thumbnail_url": "https://pbs.twimg.com/ext_tw_video_thumb/2/pu/img/thumb.jpg"}


def make_status(post_id=ID1, user=USER, text="テスト本文です。", facets=(), photos=(), videos=(),
                lang="ja", is_note_tweet=False, ts=None, quote=None, **extra):
    all_media = list(photos) + list(videos)
    media = None
    if all_media:
        media = {"all": all_media}
        if photos:
            media["photos"] = list(photos)
        if videos:
            media["videos"] = list(videos)
    status = {
        "type": "status",
        "url": f"https://x.com/{user}/status/{post_id}",
        "id": str(post_id),
        "text": text,
        "raw_text": {"text": text, "display_text_range": [0, len(text)], "facets": list(facets)},
        "author": {"screen_name": user, "id": "999", "name": "Sample"},
        "created_at": "Sat Dec 05 09:30:15 +0000 2026",
        "created_timestamp": ts_of(post_id) if ts is None else ts,
        "is_note_tweet": is_note_tweet,
        "lang": lang,
        "replying_to": None,
        "media": media,
        "quote": quote,
        "reposted_by": None,
    }
    status.update(extra)
    return status


def body_of(status):
    return {"code": 200, "status": status, "thread": None, "author": status["author"]}


def target(post_id=ID1, user=USER):
    return sf.Target(user=user, post_id=str(post_id), url=f"https://x.com/{user}/status/{post_id}", line_no=1)


class FakeClient:
    """FxStatusClient 대신 쓰는 가짜 조회기. post_id -> FetchResult 목록(차례로 돌려줌)."""

    def __init__(self, responses=None):
        self.responses = {key: list(value) for key, value in (responses or {}).items()}
        self.calls = []
        self.request_count = 0

    def fetch(self, post_id):
        self.calls.append(post_id)
        self.request_count += 1
        queue = self.responses.get(post_id)
        if not queue:
            raise AssertionError(f"예상하지 않은 요청: {post_id}")
        return queue.pop(0) if len(queue) > 1 else queue[0]


def ok(status):
    return sf.FetchResult(kind=sf.FETCH_OK, http_status=200, body=body_of(status))


def not_found(code=404):
    return sf.FetchResult(kind=sf.FETCH_NOT_FOUND, http_status=code, body=None, detail=f"HTTP {code}")


def failure(detail="HTTP 503", http_status=503):
    return sf.FetchResult(kind=sf.FETCH_ERROR, http_status=http_status, body=None, detail=detail)


def read_posts(out_dir, ymd, user=USER):
    with open(os.path.join(out_dir, ymd, f"{user}_posts.json"), encoding="utf-8") as f:
        return json.load(f)["data"]


def run(targets, out_dir, client, **kwargs):
    kwargs.setdefault("execute", True)
    return sf.run_by_url(targets, str(out_dir), client, **kwargs)


# ------------------------------------------------------------------ D.4 본문 변환

def test_plain_text_is_kept():
    assert sf.build_source_text(make_status(text="半導体の話。\n\n二行目")) == "半導体の話。\n\n二行目"


def test_url_display_with_ellipsis_gets_newline_before_ellipsis():
    tco = "https://t.co/AAAA111"
    status = make_status(text=f"出典：\n{tco}", facets=[url_facet(tco, "example.com/news/articl…")],
                         photos=[photo("KEY1")])
    assert sf.build_source_text(status) == "出典：\nexample.com/news/articl\n…"


def test_url_display_without_ellipsis_is_replaced_as_is():
    tco = "https://t.co/AAAA112"
    status = make_status(text=f"リンク {tco} です", facets=[url_facet(tco, "example.com")])
    assert sf.build_source_text(status) == "リンク example.com です"


def test_trailing_link_removed_when_no_photo_or_video():
    tco1, tco2 = "https://t.co/MID0001", "https://t.co/END0001"
    status = make_status(text=f"本文 {tco1} 続き\n{tco2}",
                         facets=[url_facet(tco1, "a.example.com"), url_facet(tco2, "b.example.com/x…")])
    # 끝 링크는 로그인 화면에서 카드로 보여 본문에서 빠진다. 가운데 링크는 display 로 남는다.
    assert sf.build_source_text(status) == "本文 a.example.com 続き"


def test_trailing_link_kept_when_photo_attached():
    tco = "https://t.co/END0002"
    status = make_status(text=f"写真付き\n{tco}", facets=[url_facet(tco, "b.example.com/x…")],
                         photos=[photo("KEY2")])
    assert sf.build_source_text(status) == "写真付き\nb.example.com/x\n…"


def test_trailing_link_kept_when_video_only():
    tco = "https://t.co/END0003"
    status = make_status(text=f"動画付き {tco}", facets=[url_facet(tco, "c.example.com")], videos=[video()])
    assert sf.build_source_text(status) == "動画付き c.example.com"


def test_media_tco_and_leftover_trailing_tco_removed():
    link, med, extra = "https://t.co/LNK0004", "https://t.co/MED0004", "https://t.co/QTE0004"
    status = make_status(text=f"本文 {link} {med}\n{extra}",
                         facets=[url_facet(link, "d.example.com"), media_facet(med)],
                         photos=[photo("KEY4")])
    assert sf.build_source_text(status) == "本文 d.example.com"


def test_html_entities_unescaped():
    status = make_status(text="A&amp;B &lt;テスト&gt; &quot;引用&quot;")
    assert sf.build_source_text(status) == 'A&B <テスト> "引用"'


def test_zero_width_space_removed_but_zwnj_and_word_joiner_kept():
    status = make_status(text="ゼロ\u200b幅\u200bスペース\u200c結合\u2060子")
    assert sf.build_source_text(status) == "ゼロ幅スペース\u200c結合\u2060子"


def test_trailing_whitespace_removed():
    status = make_status(text="末尾に空白  \n\n ")
    assert sf.build_source_text(status) == "末尾に空白"


def test_long_note_tweet_text_is_kept_in_full():
    long_text = "長文の段落です。" * 200  # 1,600자
    status = make_status(text=long_text, is_note_tweet=True)
    assert sf.build_source_text(status) == long_text
    assert len(sf.build_source_text(status)) == 1600


def test_missing_raw_text_raises_conversion_error():
    status = make_status()
    status["raw_text"] = None
    with pytest.raises(sf.ConversionError):
        sf.build_source_text(status)


def test_url_facet_without_display_raises_conversion_error():
    tco = "https://t.co/BAD0001"
    facet = url_facet(tco, "x")
    del facet["display"]
    with pytest.raises(sf.ConversionError):
        sf.build_source_text(make_status(text=f"本文 {tco} 続き", facets=[facet]))


# ------------------------------------------------------------------ 사진·작성 시각

def test_photo_urls_converted_to_scraper_format_in_order():
    status = make_status(photos=[photo("KeyA_1"), photo("KeyB-2", "png"), photo("KeyC3")])
    assert sf.convert_photo_urls(status) == [
        "https://pbs.twimg.com/media/KeyA_1?format=jpg&name=large",
        "https://pbs.twimg.com/media/KeyB-2?format=png&name=large",
        "https://pbs.twimg.com/media/KeyC3?format=jpg&name=large",
    ]


def test_video_only_post_has_no_image_urls():
    assert sf.convert_photo_urls(make_status(videos=[video()])) == []


def test_quoted_post_photos_are_not_included():
    quote = make_status(post_id=ID2, user="other_user", photos=[photo("QuotedKey")])
    status = make_status(quote=quote)
    assert sf.convert_photo_urls(status) == []
    status = make_status(quote=quote, photos=[photo("OwnKey")])
    assert sf.convert_photo_urls(status) == ["https://pbs.twimg.com/media/OwnKey?format=jpg&name=large"]


def test_unexpected_photo_url_raises_conversion_error():
    bad = photo("X")
    bad["url"] = "https://example.com/not-twimg.jpg"
    with pytest.raises(sf.ConversionError):
        sf.convert_photo_urls(make_status(photos=[bad]))


def test_created_at_format():
    assert sf.format_created_at(ts_of(ID1)) == "2026-12-05T09:30:15.000Z"


def test_created_at_from_post_id():
    assert sf.created_at_from_post_id(ID1) == T1


def test_convert_status_builds_saved_post_shape():
    tco = "https://t.co/LNK0009"
    status = make_status(text=f"本文\n{tco}", facets=[url_facet(tco, "e.example.com/abc…")],
                         photos=[photo("KeyZ")])
    post = sf.convert_status(status)
    assert list(post) == ["url", "id", "created_at", "text", "image_urls"]
    assert post == {
        "url": f"https://x.com/{USER}/status/{ID1}",
        "id": ID1,
        "created_at": "2026-12-05T09:30:15.000Z",
        "text": "本文\ne.example.com/abc\n…",
        "image_urls": ["https://pbs.twimg.com/media/KeyZ?format=jpg&name=large"],
    }
    assert isinstance(post["id"], str)


def test_post_ymd_uses_utc_date_at_midnight_boundary():
    before = id_for(dt.datetime(2026, 12, 5, 23, 59, 59, tzinfo=dt.timezone.utc))
    after = id_for(dt.datetime(2026, 12, 6, 0, 0, 0, tzinfo=dt.timezone.utc))
    assert sf.post_ymd(sf.convert_status(make_status(post_id=before))) == "20261205"
    assert sf.post_ymd(sf.convert_status(make_status(post_id=after))) == "20261206"


# ------------------------------------------------------------------ 받은 글의 검사

def test_evaluate_passes_matching_status():
    post, reasons = sf.evaluate_status(make_status(), target())
    assert reasons == []
    assert post["id"] == ID1


def test_evaluate_id_mismatch():
    post, reasons = sf.evaluate_status(make_status(post_id=ID2), target(ID1))
    assert post is None
    assert sf.REASON_ID_MISMATCH in reasons


def test_evaluate_author_mismatch_but_case_is_ignored():
    _, reasons = sf.evaluate_status(make_status(user="someone_else"), target())
    assert sf.REASON_AUTHOR_MISMATCH in reasons
    post, reasons = sf.evaluate_status(make_status(user="Sample_User"), target())
    assert reasons == []
    assert post["url"] == f"https://x.com/Sample_User/status/{ID1}"


def test_evaluate_author_with_non_ascii_lookalike_is_rejected():
    # 켈빈 기호(U+212A)는 lower() 가 k 가 되지만 계정 이름 형식이 아니므로 받지 않는다 (파일 경로에 쓰임)
    _, reasons = sf.evaluate_status(make_status(user="\u212aen"), target(user="ken"))
    assert sf.REASON_AUTHOR_MISMATCH in reasons


def test_evaluate_empty_text():
    tco = "https://t.co/ONLY001"
    status = make_status(text=tco, facets=[url_facet(tco, "x.example.com")])
    post, reasons = sf.evaluate_status(status, target())
    assert post is None
    assert reasons == [sf.REASON_EMPTY_TEXT]


def test_evaluate_time_mismatch_over_one_second():
    _, reasons = sf.evaluate_status(make_status(ts=ts_of(ID1) + 2), target())
    assert sf.REASON_TIME_MISMATCH in reasons
    _, reasons = sf.evaluate_status(make_status(ts=ts_of(ID1) + 1), target())
    assert reasons == []


def test_evaluate_missing_timestamp():
    status = make_status()
    status["created_timestamp"] = None
    post, reasons = sf.evaluate_status(status, target())
    assert post is None
    assert sf.REASON_NO_TIMESTAMP in reasons


def test_evaluate_conversion_error():
    bad = photo("X")
    bad["url"] = "https://example.com/x.jpg"
    post, reasons = sf.evaluate_status(make_status(photos=[bad]), target())
    assert post is None
    assert sf.REASON_CONVERSION_ERROR in reasons


# ------------------------------------------------------------------ URL 파일

def test_parse_status_url_accepts_x_and_twitter():
    assert sf.parse_status_url("https://x.com/sample_user/status/123") == ("sample_user", "123")
    assert sf.parse_status_url("https://twitter.com/Sample_User/status/456/") == ("Sample_User", "456")
    assert sf.parse_status_url("https://mobile.twitter.com/a_b/status/789?s=20") == ("a_b", "789")


@pytest.mark.parametrize("bad", [
    "x.com/sample_user/status/1",
    "https://example.com/sample_user/status/1",
    "https://x.com/sample_user/status/abc",
    "https://x.com/sample_user",
    "https://x.com/i/web/status",
    "https://x.com/bad-name!/status/1",
    "https://x.com/sample_user/status/1/photo/1",
])
def test_parse_status_url_rejects_bad_format(bad):
    with pytest.raises(ValueError):
        sf.parse_status_url(bad)


def test_load_url_targets_skips_blank_comment_and_duplicates(tmp_path):
    path = tmp_path / "urls.txt"
    path.write_text(f"# 주석\n\nhttps://x.com/{USER}/status/{ID1}\n  https://twitter.com/{USER}/status/{ID1}  \n"
                    f"https://x.com/{USER}/status/{ID2}\n", encoding="utf-8")
    loaded = sf.load_url_targets(str(path))
    assert [t.post_id for t in loaded.targets] == [ID1, ID2]
    assert loaded.targets[0].url == f"https://x.com/{USER}/status/{ID1}"
    assert loaded.duplicates == 1
    assert loaded.invalid == []


def test_load_url_targets_reports_invalid_lines(tmp_path):
    path = tmp_path / "urls.txt"
    path.write_text(f"https://x.com/{USER}/status/{ID1}\nnot a url\nhttps://x.com/other/status/{ID1}\n",
                    encoding="utf-8")
    loaded = sf.load_url_targets(str(path))
    assert [item["line_no"] for item in loaded.invalid] == [2, 3]


def test_main_rejects_bad_url_file_before_any_request(tmp_path):
    path = tmp_path / "urls.txt"
    path.write_text("https://x.com/sample_user/status/1\nhttps://example.com/oops\n", encoding="utf-8")
    client = FakeClient()
    with pytest.raises(SystemExit) as exc:
        sf.main(["by-url", "--urls-file", str(path), "--out-dir", str(tmp_path / "out"), "--execute"],
                client=client)
    assert exc.value.code == 2
    assert client.calls == []
    assert not (tmp_path / "out").exists()


def test_main_rejects_delay_below_floor(tmp_path):
    path = tmp_path / "urls.txt"
    path.write_text("https://x.com/sample_user/status/1\n", encoding="utf-8")
    with pytest.raises(SystemExit) as exc:
        sf.main(["by-url", "--urls-file", str(path), "--out-dir", str(tmp_path / "out"),
                 "--delay-min", "1", "--delay-max", "2"], client=FakeClient())
    assert exc.value.code == 2


# ------------------------------------------------------------------ 실행 (by-url)

def test_run_writes_posts_file_raw_and_report(tmp_path):
    out = tmp_path / "out"
    client = FakeClient({ID1: [ok(make_status(photos=[photo("K1")]))]})
    summary = run([target(ID1)], out, client)
    assert summary.exit_code == 0
    posts = read_posts(out, "20261205")
    assert posts == [{"url": f"https://x.com/{USER}/status/{ID1}", "id": ID1,
                      "created_at": "2026-12-05T09:30:15.000Z", "text": "テスト本文です。",
                      "image_urls": ["https://pbs.twimg.com/media/K1?format=jpg&name=large"]}]
    raw = json.loads((out / "raw" / f"{ID1}.json").read_text(encoding="utf-8"))
    assert raw["post_id"] == ID1 and raw["body"]["status"]["id"] == ID1
    reports = list((out / "reports").glob("*_by-url.json"))
    assert len(reports) == 1
    report = json.loads(reports[0].read_text(encoding="utf-8"))
    item = report["posts"][0]
    assert item["result"] == sf.RESULT_FETCHED
    assert item["lang"] == "ja" and item["lang_not_ja"] is False
    assert item["text_length"] == len("テスト本文です。")
    assert item["image_count"] == 1
    assert item["created_at"] == "2026-12-05T09:30:15.000Z"
    assert item["file"] == f"20261205/{USER}_posts.json"
    assert report["totals"]["fetched"] == 1
    assert report["totals"]["requests"] == 1


def test_run_merges_with_existing_day_file_and_sorts_newest_first(tmp_path):
    out = tmp_path / "out"
    day = out / "20261205"
    day.mkdir(parents=True)
    old_same = {"url": f"https://x.com/{USER}/status/{ID1}", "id": ID1, "created_at": "2026-12-05T09:30:15.000Z",
                "text": "古い本文", "image_urls": []}
    keep_later = {"url": f"https://x.com/{USER}/status/{ID2}", "id": ID2, "created_at": "2026-12-05T11:00:00.000Z",
                  "text": "そのまま", "image_urls": []}
    early_id = id_for(dt.datetime(2026, 12, 5, 1, 0, 0, tzinfo=dt.timezone.utc))
    keep_earlier = {"url": f"https://x.com/{USER}/status/{early_id}", "id": early_id,
                    "created_at": "2026-12-05T01:00:00.000Z", "text": "早い", "image_urls": []}
    (day / f"{USER}_posts.json").write_text(json.dumps({"data": [keep_earlier, old_same, keep_later]},
                                                       ensure_ascii=False), encoding="utf-8")
    client = FakeClient({ID1: [ok(make_status(text="新しい本文"))]})
    run([target(ID1)], out, client)
    posts = read_posts(out, "20261205")
    assert [p["id"] for p in posts] == [ID2, ID1, early_id]
    assert posts[1]["text"] == "新しい本文"
    assert posts[0] == keep_later and posts[2] == keep_earlier


def test_run_writes_each_post_into_its_utc_day_folder(tmp_path):
    out = tmp_path / "out"
    client = FakeClient({ID1: [ok(make_status(post_id=ID1))], ID3: [ok(make_status(post_id=ID3))]})
    run([target(ID1), target(ID3)], out, client)
    assert [p["id"] for p in read_posts(out, "20261205")] == [ID1]
    assert [p["id"] for p in read_posts(out, "20261206")] == [ID3]


def test_run_check_failure_is_reported_not_written(tmp_path):
    out = tmp_path / "out"
    client = FakeClient({ID1: [ok(make_status(user="someone_else"))]})
    summary = run([target(ID1)], out, client)
    assert summary.exit_code == 1
    assert not (out / "20261205").exists()
    item = summary.report["posts"][0]
    assert item["result"] == sf.RESULT_CHECK_FAILED
    assert sf.REASON_AUTHOR_MISMATCH in item["reasons"]
    assert summary.report["totals"]["check_failed"] == 1
    # 응답은 받았으므로 원본은 남긴다 (다시 실행해도 요청하지 않음)
    assert (out / "raw" / f"{ID1}.json").exists()


def test_run_not_found_continues_with_next_post(tmp_path):
    out = tmp_path / "out"
    client = FakeClient({ID1: [not_found()], ID2: [ok(make_status(post_id=ID2))]})
    summary = run([target(ID1), target(ID2)], out, client)
    assert summary.exit_code == 0
    results = [item["result"] for item in summary.report["posts"]]
    assert results == [sf.RESULT_NOT_FOUND, sf.RESULT_FETCHED]
    assert not (out / "raw" / f"{ID1}.json").exists()


def test_run_stops_after_consecutive_not_found(tmp_path):
    out = tmp_path / "out"
    ids = [id_for(dt.datetime(2026, 12, 5, h, tzinfo=dt.timezone.utc)) for h in range(1, 6)]
    client = FakeClient({post_id: [not_found()] for post_id in ids})
    summary = run([target(i) for i in ids], out, client, max_consecutive_not_found=3)
    assert summary.exit_code == 1
    assert summary.stop_reason == sf.STOP_CONSECUTIVE_NOT_FOUND
    assert client.calls == ids[:3]
    assert [item["result"] for item in summary.report["posts"]] == [sf.RESULT_NOT_FOUND] * 3 + [sf.RESULT_PENDING] * 2


def test_run_stops_after_two_consecutive_failures_without_retry(tmp_path):
    out = tmp_path / "out"
    client = FakeClient({ID1: [failure()], ID2: [failure("시간 초과", None)], ID3: [ok(make_status(post_id=ID3))]})
    summary = run([target(ID1), target(ID2), target(ID3)], out, client)
    assert summary.exit_code == 1
    assert summary.stop_reason == sf.STOP_CONSECUTIVE_FAILURES
    # 같은 글을 다시 요청하지 않고, 세 번째 글도 요청하지 않는다
    assert client.calls == [ID1, ID2]
    assert [item["result"] for item in summary.report["posts"]] == [sf.RESULT_ERROR, sf.RESULT_ERROR, sf.RESULT_PENDING]
    assert summary.report["stop_reason"] == sf.STOP_CONSECUTIVE_FAILURES


def test_run_single_failure_then_success_continues(tmp_path):
    out = tmp_path / "out"
    client = FakeClient({ID1: [failure()], ID2: [ok(make_status(post_id=ID2))], ID3: [failure()]})
    summary = run([target(ID1), target(ID2), target(ID3)], out, client)
    assert summary.stop_reason is None
    assert summary.exit_code == 1  # 오류 글이 있으므로
    assert client.calls == [ID1, ID2, ID3]


def test_run_resume_uses_saved_raw_without_request(tmp_path):
    out = tmp_path / "out"
    first = FakeClient({ID1: [ok(make_status())], ID2: [failure()], ID3: [failure()]})
    stopped = run([target(ID1), target(ID2), target(ID3)], out, first)
    assert first.calls == [ID1, ID2, ID3]
    assert stopped.stop_reason == sf.STOP_CONSECUTIVE_FAILURES
    assert [p["id"] for p in read_posts(out, "20261205")] == [ID1]

    second = FakeClient({ID2: [ok(make_status(post_id=ID2))], ID3: [ok(make_status(post_id=ID3))]})
    summary = run([target(ID1), target(ID2), target(ID3)], out, second)
    assert second.calls == [ID2, ID3]
    assert summary.exit_code == 0
    sources = {item["post_id"]: item["source"] for item in summary.report["posts"]}
    assert sources == {ID1: sf.SOURCE_CACHE, ID2: sf.SOURCE_REQUEST, ID3: sf.SOURCE_REQUEST}
    assert [p["id"] for p in read_posts(out, "20261205")] == [ID2, ID1]


def test_run_refetch_requests_again(tmp_path):
    out = tmp_path / "out"
    run([target(ID1)], out, FakeClient({ID1: [ok(make_status(text="一回目"))]}))
    client = FakeClient({ID1: [ok(make_status(text="二回目"))]})
    run([target(ID1)], out, client, refetch=True)
    assert client.calls == [ID1]
    assert read_posts(out, "20261205")[0]["text"] == "二回目"


def test_run_max_requests_leaves_rest_pending(tmp_path):
    out = tmp_path / "out"
    client = FakeClient({ID1: [ok(make_status())], ID2: [ok(make_status(post_id=ID2))]})
    summary = run([target(ID1), target(ID2)], out, client, max_requests=1)
    assert client.calls == [ID1]
    assert summary.stop_reason == sf.STOP_MAX_REQUESTS
    assert summary.exit_code == 0
    assert summary.report["posts"][1]["result"] == sf.RESULT_PENDING


def test_run_non_ja_lang_is_written_and_flagged(tmp_path, caplog):
    out = tmp_path / "out"
    client = FakeClient({ID1: [ok(make_status(text="This is English.", lang="en"))]})
    summary = run([target(ID1)], out, client)
    assert summary.exit_code == 0
    assert read_posts(out, "20261205")[0]["text"] == "This is English."
    item = summary.report["posts"][0]
    assert item["lang"] == "en" and item["lang_not_ja"] is True
    assert summary.report["totals"]["lang_not_ja"] == 1
    assert any("lang=en" in record.getMessage() and record.levelname == "WARNING" for record in caplog.records)


def test_run_stop_signal_leaves_rest_pending(tmp_path):
    out = tmp_path / "out"
    client = FakeClient({ID1: [ok(make_status())]})
    calls = {"n": 0}

    def stop_requested():
        calls["n"] += 1
        return calls["n"] > 1

    summary = run([target(ID1), target(ID2)], out, client, stop_requested=stop_requested)
    assert client.calls == [ID1]
    assert summary.stop_reason == sf.STOP_SIGNAL
    assert summary.exit_code == 1


def test_run_bad_existing_day_file_is_not_overwritten(tmp_path):
    out = tmp_path / "out"
    day = out / "20261205"
    day.mkdir(parents=True)
    (day / f"{USER}_posts.json").write_text("{broken", encoding="utf-8")
    client = FakeClient({ID1: [ok(make_status())]})
    summary = run([target(ID1)], out, client)
    assert (day / f"{USER}_posts.json").read_text(encoding="utf-8") == "{broken"
    assert summary.report["posts"][0]["result"] == sf.RESULT_ERROR
    assert summary.exit_code == 1


def test_preview_makes_no_request_and_writes_nothing(tmp_path):
    out = tmp_path / "out"
    raw_dir = out / "raw"
    raw_dir.mkdir(parents=True)
    (raw_dir / f"{ID1}.json").write_text(json.dumps({"post_id": ID1, "body": body_of(make_status())}),
                                         encoding="utf-8")
    before = sorted(str(p) for p in out.rglob("*"))
    client = FakeClient()
    summary = run([target(ID1), target(ID2)], out, client, execute=False)
    assert client.calls == []
    assert sorted(str(p) for p in out.rglob("*")) == before
    assert summary.exit_code == 0
    assert summary.report["totals"]["cached"] == 1
    assert summary.report["totals"]["to_fetch"] == 1


def test_main_preview_does_not_create_client_or_out_dir(tmp_path, monkeypatch):
    path = tmp_path / "urls.txt"
    path.write_text(f"https://x.com/{USER}/status/{ID1}\n", encoding="utf-8")
    monkeypatch.setattr(sf, "FxStatusClient", MagicMock(side_effect=AssertionError("조회기를 만들면 안 됨")))
    code = sf.main(["by-url", "--urls-file", str(path), "--out-dir", str(tmp_path / "out")])
    assert code == 0
    assert not (tmp_path / "out").exists()


def test_output_is_readable_by_restore_source_loader(tmp_path):
    if not os.path.exists(os.path.join(pjt_home_path, "config.json")):
        pytest.skip("config.json 이 없어 tweet_summary_backfill 을 import 할 수 없습니다.")
    from src.services import tweet_summary_backfill as tsb

    out = tmp_path / "out"
    client = FakeClient({ID1: [ok(make_status())], ID3: [ok(make_status(post_id=ID3, text="別の日"))]})
    run([target(ID1), target(ID3)], out, client)
    index = tsb.load_source_dir(str(out))
    assert index.files == 2
    assert index.posts == 2
    assert index.texts[f"https://x.com/{USER}/status/{ID1}"] == "テスト本文です。"
    assert index.texts[f"https://x.com/{USER}/status/{ID3}"] == "別の日"


# ------------------------------------------------------------------ HTTP 조회기

class FakeResponse:
    def __init__(self, status_code=200, body=None, text=None):
        self.status_code = status_code
        self._body = body
        self.text = text if text is not None else json.dumps(body)

    def json(self):
        if self._body is None:
            raise ValueError("not json")
        return self._body


def make_client(responses):
    session = MagicMock()
    session.headers = {}
    session.get.side_effect = list(responses)
    clock = {"t": 0.0}
    sleeps = []

    def sleep(seconds):
        sleeps.append(seconds)
        clock["t"] += seconds

    client = sf.FxStatusClient(session=session, sleep=sleep, monotonic=lambda: clock["t"],
                               uniform=lambda a, b: a)
    return client, session, sleeps


def test_client_requests_only_post_id_with_generic_headers():
    client, session, _ = make_client([FakeResponse(200, body_of(make_status()))])
    result = client.fetch(ID1)
    assert result.kind == sf.FETCH_OK
    args, kwargs = session.get.call_args
    assert args == (f"https://api.fxtwitter.com/2/status/{ID1}",)
    assert set(kwargs) == {"timeout", "allow_redirects"}
    assert kwargs["allow_redirects"] is False
    # 기본 세션의 헤더는 일반적인 User-Agent·Accept 와 requests 기본 헤더뿐이다
    default = sf.FxStatusClient()
    assert set(default.session.headers) >= {"User-Agent"}
    assert default.session.headers["User-Agent"].startswith("Mozilla/5.0")
    sent = " ".join(f"{k}: {v}" for k, v in default.session.headers.items())
    for word in ("@", "tech_news", "hyojoong", "claude"):
        assert word not in sent.lower()


def test_client_waits_between_requests_with_floor():
    client, _, sleeps = make_client([FakeResponse(200, body_of(make_status())),
                                     FakeResponse(200, body_of(make_status(post_id=ID2)))])
    client.fetch(ID1)
    client.fetch(ID2)
    assert sleeps == [sf.DEFAULT_DELAY_RANGE[0]]
    with pytest.raises(ValueError):
        sf.FxStatusClient(session=MagicMock(), delay_range=(1.0, 2.0))


@pytest.mark.parametrize("response,kind", [
    (FakeResponse(404, {"code": 404, "message": "NOT_FOUND"}), sf.FETCH_NOT_FOUND),
    (FakeResponse(401, {"code": 401, "message": "PRIVATE_TWEET"}), sf.FETCH_NOT_FOUND),
    (FakeResponse(200, {"code": 404, "status": None}), sf.FETCH_NOT_FOUND),
    (FakeResponse(503, None, text="<html>"), sf.FETCH_ERROR),
    (FakeResponse(429, {"code": 429}), sf.FETCH_ERROR),
    (FakeResponse(403, {"error": "Forbidden."}), sf.FETCH_ERROR),
    (FakeResponse(200, None, text="<html>"), sf.FETCH_ERROR),
    (FakeResponse(200, {"code": 200}), sf.FETCH_ERROR),
])
def test_client_classifies_responses(response, kind):
    client, session, _ = make_client([response])
    assert client.fetch(ID1).kind == kind
    assert session.get.call_count == 1


@pytest.mark.parametrize("exc", [requests.Timeout("t"), requests.ConnectionError("c")])
def test_client_network_errors_are_errors_without_retry(exc):
    client, session, _ = make_client([exc])
    result = client.fetch(ID1)
    assert result.kind == sf.FETCH_ERROR
    assert session.get.call_count == 1
    assert client.request_count == 1


# ------------------------------------------------------------------ 독립 검증에서 보탠 테스트

def test_text_is_built_from_raw_text_not_expanded_status_text():
    # 응답의 status.text 는 링크를 원래 주소로 펼쳐 준다. 저장 형식은 raw_text 의 t.co 를 display 로 바꾼 것이다.
    tco = "https://t.co/EXP0001"
    status = make_status(text=f"記事 {tco} を参照", facets=[url_facet(tco, "example.com/a/b…")],
                         photos=[photo("KeyE")])
    status["text"] = "記事 https://example.com/some/long/path を参照"
    assert sf.build_source_text(status) == "記事 example.com/a/b\n… を参照"
    assert sf.convert_status(status)["text"] == "記事 example.com/a/b\n… を参照"


def test_media_tco_removed_even_when_not_at_end():
    # D.4 4단계: media facet 의 t.co 는 위치와 관계없이 지운다 (끝 t.co 지우기와 별개)
    med = "https://t.co/MED0005"
    status = make_status(text=f"前半 {med} 後半", facets=[media_facet(med)], photos=[photo("KeyM")])
    assert sf.build_source_text(status) == "前半  後半"


def test_response_screen_name_casing_is_used_for_file_and_url(tmp_path):
    out = tmp_path / "out"
    client = FakeClient({ID1: [ok(make_status(user="Sample_User"))]})
    summary = run([target(ID1, user="sample_user")], out, client)
    assert summary.exit_code == 0
    item = summary.report["posts"][0]
    assert item["file"] == "20261205/Sample_User_posts.json"
    assert item["user_case_differs"] is True
    posts = read_posts(out, "20261205", user="Sample_User")
    assert posts[0]["url"] == f"https://x.com/Sample_User/status/{ID1}"


def _url_file(tmp_path, ids, user=USER):
    path = tmp_path / "urls.txt"
    path.write_text("".join(f"https://x.com/{user}/status/{i}\n" for i in ids), encoding="utf-8")
    return str(path)


def test_main_execute_returns_run_exit_code(tmp_path):
    urls = _url_file(tmp_path, [ID1, ID2, ID3])
    failing = FakeClient({ID1: [failure()], ID2: [failure("JSON 이 아닌 응답", 200)]})
    code = sf.main(["by-url", "--urls-file", urls, "--out-dir", str(tmp_path / "out1"), "--execute"], client=failing)
    assert code == 1
    assert failing.calls == [ID1, ID2]

    good = FakeClient({ID1: [ok(make_status())], ID2: [ok(make_status(post_id=ID2))],
                       ID3: [ok(make_status(post_id=ID3))]})
    code = sf.main(["by-url", "--urls-file", urls, "--out-dir", str(tmp_path / "out2"), "--execute"], client=good)
    assert code == 0
    assert good.calls == [ID1, ID2, ID3]


def test_main_execute_check_failed_returns_one(tmp_path):
    urls = _url_file(tmp_path, [ID1])
    client = FakeClient({ID1: [ok(make_status(user="someone_else"))]})
    code = sf.main(["by-url", "--urls-file", urls, "--out-dir", str(tmp_path / "out"), "--execute"], client=client)
    assert code == 1


def test_main_rejects_non_positive_limits_and_timeout(tmp_path):
    urls = _url_file(tmp_path, [ID1])
    for extra in (["--max-requests", "0"], ["--max-consecutive-not-found", "0"], ["--timeout", "0"],
                  ["--delay-min", "4", "--delay-max", "3"]):
        client = FakeClient()
        with pytest.raises(SystemExit) as exc:
            sf.main(["by-url", "--urls-file", urls, "--out-dir", str(tmp_path / "out"), "--execute", *extra],
                    client=client)
        assert exc.value.code == 2, extra
        assert client.calls == []
    assert not (tmp_path / "out").exists()


def test_client_waits_after_failed_request_too():
    # 실패(시간 초과·5xx) 뒤의 다음 요청도 하한 이상 기다린다
    client, session, sleeps = make_client([requests.Timeout("t"), FakeResponse(503, None, text="<html>"),
                                           FakeResponse(200, body_of(make_status(post_id=ID3)))])
    assert client.fetch(ID1).kind == sf.FETCH_ERROR
    assert client.fetch(ID2).kind == sf.FETCH_ERROR
    assert client.fetch(ID3).kind == sf.FETCH_OK
    assert sleeps == [sf.MIN_DELAY_SECONDS, sf.MIN_DELAY_SECONDS]
    assert session.get.call_count == 3


def test_client_first_request_has_no_wait_and_delay_is_drawn_from_range():
    session = MagicMock()
    session.headers = {}
    session.get.side_effect = [FakeResponse(200, body_of(make_status())),
                               FakeResponse(200, body_of(make_status(post_id=ID2)))]
    clock = {"t": 100.0}
    sleeps, drawn = [], []

    def sleep(seconds):
        sleeps.append(seconds)
        clock["t"] += seconds

    def uniform(a, b):
        drawn.append((a, b))
        return 4.25

    client = sf.FxStatusClient(session=session, sleep=sleep, monotonic=lambda: clock["t"], uniform=uniform)
    client.fetch(ID1)
    assert sleeps == []
    clock["t"] += 1.0  # 처리에 1초 걸림 -> 남은 시간만 기다린다
    client.fetch(ID2)
    assert drawn == [sf.DEFAULT_DELAY_RANGE]
    assert sleeps == [pytest.approx(3.25)]


def test_run_keeps_interval_across_cached_posts(tmp_path):
    # 원본이 있어 요청하지 않은 글을 사이에 두어도 앞 요청 기준의 간격을 지킨다
    out = tmp_path / "out"
    raw_dir = out / "raw"
    raw_dir.mkdir(parents=True)
    (raw_dir / f"{ID2}.json").write_text(json.dumps({"post_id": ID2, "body": body_of(make_status(post_id=ID2))}),
                                         encoding="utf-8")
    client, session, sleeps = make_client([FakeResponse(200, body_of(make_status())),
                                           FakeResponse(200, body_of(make_status(post_id=ID3)))])
    summary = run([target(ID1), target(ID2), target(ID3)], out, client)
    assert summary.exit_code == 0
    assert [c.args[0].rsplit("/", 1)[1] for c in session.get.call_args_list] == [ID1, ID3]
    assert sleeps == [sf.MIN_DELAY_SECONDS]
    assert summary.report["totals"]["requests"] == 2
    assert summary.report["totals"]["cached"] == 1


def test_run_cached_posts_do_not_count_toward_max_requests(tmp_path):
    out = tmp_path / "out"
    raw_dir = out / "raw"
    raw_dir.mkdir(parents=True)
    (raw_dir / f"{ID1}.json").write_text(json.dumps({"post_id": ID1, "body": body_of(make_status())}),
                                         encoding="utf-8")
    client = FakeClient({ID2: [ok(make_status(post_id=ID2))], ID3: [ok(make_status(post_id=ID3))]})
    summary = run([target(ID1), target(ID2), target(ID3)], out, client, max_requests=1)
    assert client.calls == [ID2]
    assert [item["result"] for item in summary.report["posts"]] == [sf.RESULT_FETCHED, sf.RESULT_FETCHED,
                                                                   sf.RESULT_PENDING]
    assert summary.exit_code == 0


def test_run_failure_streak_counts_only_consecutive_errors(tmp_path):
    # 실패, 받음, 실패, 실패 -> 네 번째에서 멈춤 (받은 글이 연속을 끊는다)
    out = tmp_path / "out"
    ids = [id_for(dt.datetime(2026, 12, 5, h, tzinfo=dt.timezone.utc)) for h in range(1, 6)]
    client = FakeClient({ids[0]: [failure()], ids[1]: [ok(make_status(post_id=ids[1]))],
                         ids[2]: [failure("HTTP 429", 429)], ids[3]: [failure("연결 오류", None)],
                         ids[4]: [ok(make_status(post_id=ids[4]))]})
    summary = run([target(i) for i in ids], out, client)
    assert client.calls == ids[:4]
    assert summary.stop_reason == sf.STOP_CONSECUTIVE_FAILURES
    assert summary.report["posts"][4]["result"] == sf.RESULT_PENDING
    assert summary.exit_code == 1


def test_run_not_found_streak_resets_on_fetched_post(tmp_path):
    out = tmp_path / "out"
    ids = [id_for(dt.datetime(2026, 12, 5, h, tzinfo=dt.timezone.utc)) for h in range(1, 6)]
    client = FakeClient({ids[0]: [not_found()], ids[1]: [not_found(401)], ids[2]: [ok(make_status(post_id=ids[2]))],
                         ids[3]: [not_found(410)], ids[4]: [not_found()]})
    summary = run([target(i) for i in ids], out, client)
    assert client.calls == ids
    assert summary.stop_reason is None
    assert summary.exit_code == 0
    assert summary.report["totals"]["not_found"] == 4


def test_run_report_has_no_post_text(tmp_path):
    out = tmp_path / "out"
    client = FakeClient({ID1: [ok(make_status(text="報告書に載せない本文"))]})
    summary = run([target(ID1)], out, client)
    report_text = open(summary.report_path, encoding="utf-8").read()
    assert "報告書に載せない本文" not in report_text


@pytest.mark.parametrize("response,kind", [
    (FakeResponse(410, {"code": 410}), sf.FETCH_NOT_FOUND),
    (FakeResponse(200, {"code": 401, "message": "PRIVATE_TWEET"}), sf.FETCH_NOT_FOUND),
    (FakeResponse(500, {"code": 500}), sf.FETCH_ERROR),
    (FakeResponse(502, None, text="Bad Gateway"), sf.FETCH_ERROR),
    (FakeResponse(200, ["not", "an", "object"]), sf.FETCH_ERROR),
    (FakeResponse(200, {"code": 200, "status": "text"}), sf.FETCH_ERROR),
])
def test_client_classifies_more_responses(response, kind):
    client, session, _ = make_client([response])
    assert client.fetch(ID1).kind == kind
    assert session.get.call_count == 1


def test_written_ids_never_include_failed_checks(tmp_path):
    # 검사에 걸린 글·오류 글·없는 글이 섞여도 _posts.json 에는 통과한 글만 들어간다
    out = tmp_path / "out"
    ids = [id_for(dt.datetime(2026, 12, 5, h, tzinfo=dt.timezone.utc)) for h in range(1, 7)]
    client = FakeClient({
        ids[0]: [ok(make_status(post_id=ids[0]))],
        ids[1]: [ok(make_status(post_id=ids[0]))],                       # 다른 글 id
        ids[2]: [ok(make_status(post_id=ids[2], ts=ts_of(ids[2]) + 5))],  # 시각 어긋남
        ids[3]: [not_found()],
        ids[4]: [failure()],
        ids[5]: [ok(make_status(post_id=ids[5], text="   "))],           # 빈 본문
    })
    summary = run([target(i) for i in ids], out, client)
    assert [p["id"] for p in read_posts(out, "20261205")] == [ids[0]]
    assert [item["result"] for item in summary.report["posts"]] == [
        sf.RESULT_FETCHED, sf.RESULT_CHECK_FAILED, sf.RESULT_CHECK_FAILED, sf.RESULT_NOT_FOUND, sf.RESULT_ERROR,
        sf.RESULT_CHECK_FAILED]
    assert summary.exit_code == 1


def test_run_not_found_breaks_failure_streak(tmp_path):
    # 글 없음 응답은 서비스가 정상 응답한 것이므로 요청 실패의 연속을 끊는다 (실패, 없음, 실패 -> 계속)
    out = tmp_path / "out"
    ids = [id_for(dt.datetime(2026, 12, 5, h, tzinfo=dt.timezone.utc)) for h in range(1, 5)]
    client = FakeClient({ids[0]: [failure()], ids[1]: [not_found()], ids[2]: [failure()],
                         ids[3]: [ok(make_status(post_id=ids[3]))]})
    summary = run([target(i) for i in ids], out, client)
    assert client.calls == ids
    assert summary.stop_reason is None


# ------------------------------------------------------------------ 리디렉트·환경 설정·보고서 이름 (독립 검증 후속)

def test_client_does_not_follow_redirect_and_classifies_it_as_error():
    # API 가 3xx 로 다른 주소(예: x.com)를 가리켜도 따라가지 않는다 (X 에 접속하지 않는다는 약속)
    client, session, _ = make_client([FakeResponse(302, None, text="")])
    result = client.fetch(ID1)
    _, kwargs = session.get.call_args
    assert kwargs["allow_redirects"] is False
    assert session.get.call_count == 1
    assert result.kind == sf.FETCH_ERROR
    assert result.http_status == 302
    assert "302" in result.detail and "리디렉트" in result.detail


@pytest.mark.parametrize("code", [301, 303, 307, 308])
def test_client_other_redirect_codes_are_errors(code):
    client, session, _ = make_client([FakeResponse(code, {"code": 200, "status": make_status()})])
    result = client.fetch(ID1)
    assert result.kind == sf.FETCH_ERROR
    assert "리디렉트" in result.detail
    assert session.get.call_count == 1


def test_run_redirect_is_error_and_writes_nothing(tmp_path):
    out = tmp_path / "out"
    client, session, _ = make_client([FakeResponse(302, None, text="")])
    summary = run([target(ID1)], out, client)
    assert summary.exit_code == 1
    item = summary.report["posts"][0]
    assert item["result"] == sf.RESULT_ERROR
    assert item["http_status"] == 302
    assert "302" in item["detail"] and "리디렉트" in item["detail"]
    assert not (out / "20261205").exists()
    assert not (out / "raw").exists()


def test_run_two_redirects_stop_as_consecutive_failures(tmp_path):
    out = tmp_path / "out"
    client, session, _ = make_client([FakeResponse(302, None, text=""), FakeResponse(302, None, text="")])
    summary = run([target(ID1), target(ID2), target(ID3)], out, client)
    assert session.get.call_count == 2
    assert summary.stop_reason == sf.STOP_CONSECUTIVE_FAILURES
    assert [item["result"] for item in summary.report["posts"]] == [sf.RESULT_ERROR, sf.RESULT_ERROR,
                                                                   sf.RESULT_PENDING]
    assert summary.exit_code == 1
    assert not (out / "raw").exists()


def test_default_session_ignores_env_proxy_and_netrc(tmp_path, monkeypatch):
    # 직접 만든 세션은 환경 변수 프록시와 ~/.netrc 를 쓰지 않는다 (요청을 보내지 않고 준비 단계만 확인)
    netrc = tmp_path / "netrc"
    netrc.write_text("machine api.fxtwitter.com login someone password secret\n", encoding="utf-8")
    netrc.chmod(0o600)
    monkeypatch.setenv("NETRC", str(netrc))
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.invalid:3128")
    monkeypatch.setenv("https_proxy", "http://proxy.invalid:3128")
    monkeypatch.delenv("NO_PROXY", raising=False)
    monkeypatch.delenv("no_proxy", raising=False)

    session = sf.FxStatusClient().session
    assert session.trust_env is False
    assert {"User-Agent", "Accept"} <= set(session.headers)
    url = sf.FX_STATUS_URL.format(post_id=ID1)
    prepared = session.prepare_request(requests.Request("GET", url))
    assert "Authorization" not in prepared.headers
    assert "Cookie" not in prepared.headers
    settings = session.merge_environment_settings(prepared.url, {}, None, None, None)
    assert not settings["proxies"]

    # 비교: trust_env 가 켜진 기본 세션이라면 둘 다 쓰인다 (위 확인이 의미 있는지 확인)
    plain = requests.Session()
    assert "Authorization" in plain.prepare_request(requests.Request("GET", url)).headers
    assert plain.merge_environment_settings(url, {}, None, None, None)["proxies"]


def test_injected_session_is_left_as_is():
    session = MagicMock()
    session.headers = {}
    session.trust_env = True
    client = sf.FxStatusClient(session=session)
    assert client.session is session
    assert session.trust_env is True
    assert session.headers == {}


def test_reports_in_same_second_are_not_overwritten(tmp_path, monkeypatch):
    out = tmp_path / "out"
    fixed = dt.datetime(2026, 12, 19, 1, 2, 3, 456789, tzinfo=dt.timezone.utc)
    monkeypatch.setattr(sf, "utc_now", lambda: fixed)
    first = run([target(ID1)], out, FakeClient({ID1: [ok(make_status())]}))
    second = run([target(ID2)], out, FakeClient({ID2: [ok(make_status(post_id=ID2))]}))
    third = run([target(ID3)], out, FakeClient({ID3: [not_found()]}))

    names = sorted(p.name for p in (out / "reports").iterdir())
    assert names == sorted(["20261219_010203_by-url.json", "20261219_010203_2_by-url.json",
                            "20261219_010203_3_by-url.json"])
    paths = [first.report_path, second.report_path, third.report_path]
    assert len(set(paths)) == 3
    for summary, post_id in ((first, ID1), (second, ID2), (third, ID3)):
        assert summary.report_path.endswith("_by-url.json")
        saved = json.loads(open(summary.report_path, encoding="utf-8").read())
        assert [item["post_id"] for item in saved["posts"]] == [post_id]
        assert saved == summary.report
    assert not [p for p in (out / "reports").iterdir() if p.name.endswith(".tmp")]


# ------------------------------------------------------------------ 실제 requests 세션의 리디렉트 처리·보고서 쓰기 실패 (독립 검증 후속 2)

class _RedirectAdapter(requests.adapters.BaseAdapter):
    """네트워크 없이 모든 요청에 x.com 으로의 302 를 돌려주는 어댑터. 보낸 요청의 주소를 기록한다."""

    def __init__(self):
        super().__init__()
        self.sent_urls = []

    def send(self, request, **kwargs):
        self.sent_urls.append(request.url)
        resp = requests.Response()
        resp.status_code = 302
        resp.headers["Location"] = "https://x.com/sample_user/status/1"
        resp.url = request.url
        resp.request = request
        resp._content = b""
        return resp

    def close(self):
        pass


def test_real_session_does_not_follow_location_header():
    # 가짜 mock 이 아닌 실제 requests 세션: Location 이 x.com 이어도 그 주소로 두 번째 요청을 보내지 않는다
    adapter = _RedirectAdapter()
    client = sf.FxStatusClient()
    client.session.mount("https://", adapter)
    result = client.fetch(ID1)
    assert adapter.sent_urls == [sf.FX_STATUS_URL.format(post_id=ID1)]
    assert result.kind == sf.FETCH_ERROR
    assert result.http_status == 302
    assert "리디렉트" in result.detail


def test_reserve_report_path_raises_instead_of_looping_when_dir_cannot_be_made(tmp_path):
    out = tmp_path / "out"
    out.mkdir()
    (out / sf.REPORT_DIR_NAME).write_text("파일이라 폴더를 만들 수 없음", encoding="utf-8")
    fixed = dt.datetime(2026, 12, 19, 1, 2, 3, tzinfo=dt.timezone.utc)
    with pytest.raises(OSError):
        sf.reserve_report_path(str(out), fixed)


def test_reserve_report_path_skips_existing_names_and_creates_empty_file(tmp_path):
    out = tmp_path / "out"
    fixed = dt.datetime(2026, 12, 19, 1, 2, 3, tzinfo=dt.timezone.utc)
    first = sf.reserve_report_path(str(out), fixed)
    second = sf.reserve_report_path(str(out), fixed)
    assert os.path.basename(first) == "20261219_010203_by-url.json"
    assert os.path.basename(second) == "20261219_010203_2_by-url.json"
    assert os.path.getsize(first) == 0 and os.path.getsize(second) == 0


def test_main_exit_code_is_nonzero_when_report_cannot_be_written(tmp_path):
    # 보고서를 쓰지 못해도 성공(0)으로 끝나지 않는다. 이미 받은 글 파일은 남는다
    out = tmp_path / "out"
    out.mkdir()
    (out / sf.REPORT_DIR_NAME).write_text("파일", encoding="utf-8")
    urls = tmp_path / "urls.txt"
    urls.write_text(target(ID1).url + "\n", encoding="utf-8")
    client = FakeClient({ID1: [ok(make_status())]})
    code = sf.main(["by-url", "--urls-file", str(urls), "--out-dir", str(out), "--execute"], client=client)
    assert code == 1
    assert read_posts(str(out), "20261205")[0]["url"] == target(ID1).url
