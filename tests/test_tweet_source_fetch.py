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


# ================================================================== by-profile (계정 글 목록)
# 고정 입력은 모두 지어낸 글이다. 쪽 응답은 FxTwitter /2/profile/{계정}/statuses 의
# {"code": 200, "results": [...], "cursor": {"top", "bottom"}} 모양만 따른다.

from src.services import tweet_scrapper_history as tsh  # noqa: E402

NOW = dt.datetime(2026, 12, 19, 7, 21, 11, tzinfo=dt.timezone.utc)
DATES = [f"202612{day:02d}" for day in range(2, 9)]   # 20261202 ~ 20261208


def P(month, day, hour=12, minute=0, second=0, seq=0):
    """2026년 그 시각(UTC)에 쓴 글의 id"""
    return id_for(dt.datetime(2026, month, day, hour, minute, second, tzinfo=dt.timezone.utc), seq)


def utc_ts(month, day, hour=0, minute=0, second=0):
    return int(dt.datetime(2026, month, day, hour, minute, second, tzinfo=dt.timezone.utc).timestamp())


def own_post(post_id, text=None, user=USER, **kw):
    return make_status(post_id=post_id, user=user, text=text or f"本人の投稿です。番号{post_id[-6:]}", **kw)


def reply_post(post_id, to_user="other_user", user=USER, **kw):
    replying_to = {"screen_name": to_user, "status": "1", "url": f"https://x.com/{to_user}/status/1",
                   "profile_url": f"https://x.com/{to_user}"}
    return make_status(post_id=post_id, user=user, text=f"返信です。番号{post_id[-6:]}", replying_to=replying_to, **kw)


def other_post(post_id, user="other_user", **kw):
    return make_status(post_id=post_id, user=user, text="他のアカウントの投稿です。", **kw)


def repost_entry(post_id, author="other_user", by=USER, **kw):
    return make_status(post_id=post_id, user=author, text="リポストされた投稿です。",
                       reposted_by={"screen_name": by, "id": "999"}, **kw)


def page_body(statuses, bottom, top="TOPCURSOR"):
    return {"code": 200, "results": list(statuses), "cursor": {"top": top, "bottom": bottom}}


def page_ok(statuses, bottom):
    return sf.FetchResult(kind=sf.FETCH_OK, http_status=200, body=page_body(statuses, bottom))


class FakeProfileClient:
    """FxProfileClient 대신 쓰는 가짜 조회기. cursor(1쪽은 None) -> FetchResult. 호출 (계정, cursor) 를 기록한다."""

    def __init__(self, pages=None):
        self.pages = dict(pages or {})
        self.calls = []
        self.request_count = 0

    def fetch_page(self, handle, cursor=None):
        self.calls.append((handle, cursor))
        self.request_count += 1
        if cursor not in self.pages:
            raise AssertionError(f"예상하지 않은 요청: cursor={cursor}")
        return self.pages[cursor]

    @property
    def cursors(self):
        return [cursor for _, cursor in self.calls]


def standard_statuses():
    """
    기간 20261202 ~ 20261208 의 표준 목록 4쪽.
    p1: 12-09 10:00(기간 뒤), 12-08 09:00, 답글 12-08 08:00, 12-07 20:00(사진), 12-07 08:00      -> 경계 12-09 10:00
    p2: 다른 계정 원글 12-05 11:00, 그 글에 단 답글 12-06 09:00, 12-05 10:00, 리포스트(12-01), 12-04 15:00 -> 경계 12-06 09:00
    p3: 12-03 23:00, 12-02 00:00:00(시작 경계), 12-01 23:59:59(기간 앞)                         -> 경계 12-03 23:00
    p4: 11-30 10:00, 11-29 10:00                                                               -> 경계 11-30 10:00 (시작일 도달)
    """
    return {
        "p1": [own_post(P(12, 9, 10)), own_post(P(12, 8, 9)), reply_post(P(12, 8, 8)),
               own_post(P(12, 7, 20), photos=[photo("KeyP1a")]), own_post(P(12, 7, 8))],
        "p2": [other_post(P(12, 5, 11)), reply_post(P(12, 6, 9)), own_post(P(12, 5, 10)),
               repost_entry(P(12, 1, 1)), own_post(P(12, 4, 15))],
        "p3": [own_post(P(12, 3, 23)), own_post(P(12, 2, 0, 0, 0)), own_post(P(12, 1, 23, 59, 59))],
        "p4": [own_post(P(11, 30, 10)), own_post(P(11, 29, 10))],
    }


STANDARD_WRITTEN = [P(12, 8, 9), P(12, 7, 20), P(12, 7, 8), P(12, 5, 10), P(12, 4, 15), P(12, 3, 23), P(12, 2, 0, 0, 0)]


def standard_pages(statuses=None):
    s = statuses or standard_statuses()
    return {None: page_ok(s["p1"], "C1"), "C1": page_ok(s["p2"], "C2"), "C2": page_ok(s["p3"], "C3"),
            "C3": page_ok(s["p4"], "C4")}


def standard_client(**override):
    pages = standard_pages()
    pages.update(override)
    return FakeProfileClient(pages)


def run_profile(out_dir, client, dates=None, **kwargs):
    kwargs.setdefault("execute", True)
    kwargs.setdefault("now", lambda: NOW)
    return sf.run_by_profile(USER, dates or DATES, str(out_dir), client, **kwargs)


def read_state(out_dir, user=USER):
    return tsh.load_state(tsh.state_path(user, str(out_dir)))


def snapshot(out_dir, skip=("reports",)):
    """출력 폴더의 파일 내용 (보고서 폴더 제외). 상대 경로 -> 바이트"""
    result = {}
    for path in sorted(p for p in out_dir.rglob("*") if p.is_file()):
        relative = path.relative_to(out_dir)
        if relative.parts[0] in skip:
            continue
        result[str(relative)] = path.read_bytes()
    return result


def profile_args(out_dir, *extra, start="20261202", end="20261208", user=USER):
    return ["by-profile", "--user", user, "--start-ymd", start, "--end-ymd", end, "--out-dir", str(out_dir), *extra]


@pytest.fixture
def fixed_today(monkeypatch):
    """main 의 일자 검증(UTC 오늘)을 NOW 로 고정한다"""
    monkeypatch.setattr(sf, "utc_now", lambda: NOW)


# ------------------------------------------------------------------ by-profile: 조회기 (FxProfileClient)

def make_profile_client(responses):
    session = MagicMock()
    session.headers = {}
    session.get.side_effect = list(responses)
    clock = {"t": 0.0}
    sleeps = []

    def sleep(seconds):
        sleeps.append(seconds)
        clock["t"] += seconds

    client = sf.FxProfileClient(session=session, sleep=sleep, monotonic=lambda: clock["t"], uniform=lambda a, b: a)
    return client, session, sleeps


def test_profile_client_requests_with_replies_and_cursor_only():
    client, session, _ = make_profile_client([FakeResponse(200, page_body([own_post(ID1)], "C1")),
                                              FakeResponse(200, page_body([], None))])
    assert client.fetch_page(USER).kind == sf.FETCH_OK
    assert client.fetch_page(USER, "C1").kind == sf.FETCH_OK
    first, second = session.get.call_args_list
    assert first.args == (f"https://api.fxtwitter.com/2/profile/{USER}/statuses",)
    assert first.kwargs == {"params": {"with_replies": "1"}, "timeout": sf.REQUEST_TIMEOUT, "allow_redirects": False}
    assert second.args == first.args
    assert second.kwargs == {"params": {"with_replies": "1", "cursor": "C1"}, "timeout": sf.REQUEST_TIMEOUT,
                             "allow_redirects": False}
    # 기본 세션: 쿠키·인증 없음, 환경 변수 프록시·.netrc 를 쓰지 않음, 일반 헤더만
    default = sf.FxProfileClient()
    assert default.session.trust_env is False
    assert default.session.headers["User-Agent"].startswith("Mozilla/5.0")
    prepared = default.session.prepare_request(requests.Request(
        "GET", sf.FX_PROFILE_URL.format(handle=USER), params={"with_replies": "1", "cursor": "C1"}))
    assert "Cookie" not in prepared.headers and "Authorization" not in prepared.headers
    assert prepared.url == f"https://api.fxtwitter.com/2/profile/{USER}/statuses?with_replies=1&cursor=C1"
    sent = " ".join(f"{k}: {v}" for k, v in default.session.headers.items())
    for word in ("@", "tech_news", "hyojoong", "claude"):
        assert word not in sent.lower()


@pytest.mark.parametrize("response,kind", [
    (FakeResponse(200, page_body([own_post(ID1)], "C1")), sf.FETCH_OK),
    (FakeResponse(200, page_body([], None)), sf.FETCH_OK),
    (FakeResponse(404, {"code": 404, "message": "NOT_FOUND"}), sf.FETCH_NOT_FOUND),
    (FakeResponse(401, {"code": 401}), sf.FETCH_NOT_FOUND),
    (FakeResponse(410, {"code": 410}), sf.FETCH_NOT_FOUND),
    (FakeResponse(200, {"code": 404}), sf.FETCH_NOT_FOUND),
    (FakeResponse(500, {"code": 500, "results": [], "cursor": {"top": None, "bottom": None}}), sf.FETCH_ERROR),
    (FakeResponse(503, None, text="<html>"), sf.FETCH_ERROR),
    (FakeResponse(429, {"code": 429}), sf.FETCH_ERROR),
    (FakeResponse(403, {"error": "Forbidden."}), sf.FETCH_ERROR),
    (FakeResponse(302, None, text=""), sf.FETCH_ERROR),
    (FakeResponse(301, page_body([], None)), sf.FETCH_ERROR),
    (FakeResponse(200, None, text="<html>"), sf.FETCH_ERROR),
    (FakeResponse(200, {"code": 200, "cursor": {"top": None, "bottom": None}}), sf.FETCH_ERROR),
    (FakeResponse(200, {"code": 200, "results": []}), sf.FETCH_ERROR),
    (FakeResponse(200, {"code": 200, "results": ["text"], "cursor": {"bottom": None}}), sf.FETCH_ERROR),
    (FakeResponse(200, {"code": 500, "results": [], "cursor": {"top": None, "bottom": None}}), sf.FETCH_ERROR),
    (FakeResponse(200, ["not", "an", "object"]), sf.FETCH_ERROR),
])
def test_profile_client_classifies_responses(response, kind):
    client, session, _ = make_profile_client([response])
    result = client.fetch_page(USER)
    assert result.kind == kind
    assert session.get.call_count == 1
    if kind == sf.FETCH_OK:
        assert result.body == response.json()


@pytest.mark.parametrize("exc", [requests.Timeout("t"), requests.ConnectionError("c")])
def test_profile_client_network_errors_are_errors_without_retry(exc):
    client, session, _ = make_profile_client([exc])
    result = client.fetch_page(USER, "C1")
    assert result.kind == sf.FETCH_ERROR
    assert result.http_status is None
    assert session.get.call_count == 1
    assert client.request_count == 1


def test_profile_client_waits_with_same_rule_as_status_client():
    client, _, sleeps = make_profile_client([FakeResponse(200, page_body([], "C1")),
                                             FakeResponse(200, page_body([], None))])
    client.fetch_page(USER)
    client.fetch_page(USER, "C1")
    assert sleeps == [sf.MIN_DELAY_SECONDS]
    with pytest.raises(ValueError):
        sf.FxProfileClient(session=MagicMock(), delay_range=(1.0, 2.0))
    # 대기·요청 규칙은 공통부(FxApiClient) 하나를 나눠 쓴다
    assert issubclass(sf.FxProfileClient, sf.FxApiClient) and issubclass(sf.FxStatusClient, sf.FxApiClient)
    assert sf.FxProfileClient._throttle is sf.FxStatusClient._throttle is sf.FxApiClient._throttle
    assert sf.FxProfileClient._get_json is sf.FxStatusClient._get_json


def test_status_client_still_sends_no_query_after_refactor():
    # A-3: 글 1건 조회는 params 키를 넘기지 않는다 (성공·실패 응답 모두)
    client, session, _ = make_client([FakeResponse(200, body_of(make_status())), FakeResponse(503, None, text="x"),
                                      FakeResponse(404, {"code": 404})])
    assert [client.fetch(ID1).kind, client.fetch(ID2).kind, client.fetch(ID3).kind] == [
        sf.FETCH_OK, sf.FETCH_ERROR, sf.FETCH_NOT_FOUND]
    for call in session.get.call_args_list:
        assert set(call.kwargs) == {"timeout", "allow_redirects"}


def test_profile_client_rejects_bad_handle_without_request():
    client, session, _ = make_profile_client([])
    for bad in ("../x", "a" * 16, "bad name", ""):
        with pytest.raises(ValueError):
            client.fetch_page(bad)
    assert session.get.call_count == 0


# ------------------------------------------------------------------ by-profile: 글 고르기 (순수 함수)

def test_classify_status_kinds():
    assert sf.classify_status(own_post(ID1), USER) == sf.KIND_OWN
    assert sf.classify_status(other_post(ID1), USER) == sf.KIND_OTHER_AUTHOR
    assert sf.classify_status(reply_post(ID1, to_user="other_user"), USER) == sf.KIND_REPLY
    assert sf.classify_status(reply_post(ID1, to_user=USER), USER) == sf.KIND_REPLY          # 자기 글에 단 답글
    assert sf.classify_status(repost_entry(ID1, author="other_user"), USER) == sf.KIND_REPOST
    assert sf.classify_status(repost_entry(ID1, author=USER), USER) == sf.KIND_REPOST         # 자기 글 리포스트
    assert sf.classify_status(own_post(ID1, user="Sample_USER"), USER) == sf.KIND_OWN         # 대소문자 무시
    assert sf.classify_status(reply_post(ID1, user="SAMPLE_user"), USER) == sf.KIND_REPLY
    no_author = own_post(ID1)
    no_author["author"] = None
    assert sf.classify_status(no_author, USER) == sf.KIND_OTHER_AUTHOR


DAY_START, DAY_END = utc_ts(12, 2), utc_ts(12, 9)


def test_select_excludes_replies_by_default_and_includes_them_on_request():
    statuses = [own_post(P(12, 5, 10)), reply_post(P(12, 5, 11), to_user="other_user"),
                reply_post(P(12, 5, 12), to_user=USER)]
    default = sf.select_posts(statuses, USER, DAY_START, DAY_END)
    assert [p["id"] for p in default.posts] == [P(12, 5, 10)]
    assert default.counts["reply"] == 2 and default.counts["own"] == 1
    included = sf.select_posts(statuses, USER, DAY_START, DAY_END, include_replies=True)
    assert [p["id"] for p in included.posts] == [P(12, 5, 12), P(12, 5, 11), P(12, 5, 10)]
    assert included.counts["reply"] == 0 and included.counts["own"] == 3


def test_select_drops_reposts_and_other_authors():
    statuses = [repost_entry(P(12, 6, 1), author=USER), other_post(P(12, 6, 2)), own_post(P(12, 6, 3)),
                own_post(P(12, 6, 4), user="Sample_User")]
    selection = sf.select_posts(statuses, USER, DAY_START, DAY_END)
    assert [p["id"] for p in selection.posts] == [P(12, 6, 4), P(12, 6, 3)]
    assert selection.posts[0]["url"] == f"https://x.com/Sample_User/status/{P(12, 6, 4)}"   # url 은 응답의 표기
    assert (selection.counts["repost"], selection.counts["other_author"]) == (1, 1)


def test_select_self_repost_does_not_hide_original():
    # 1쪽 위에 자기 글 리포스트가 먼저 나와도 뒤에 나오는 원글은 쓴다 (리포스트는 id 자리를 차지하지 않음)
    post_id = P(12, 4, 9)
    statuses = [repost_entry(post_id, author=USER), own_post(P(12, 6, 1)), own_post(post_id)]
    selection = sf.select_posts(statuses, USER, DAY_START, DAY_END)
    assert post_id in [p["id"] for p in selection.posts]
    assert selection.counts["duplicate"] == 0 and selection.counts["repost"] == 1


def test_select_duplicate_id_written_once_and_conflict_blocks_day():
    same = [own_post(P(12, 5, 10), text="同じ投稿"), own_post(P(12, 4, 1)), own_post(P(12, 5, 10), text="同じ投稿")]
    selection = sf.select_posts(same, USER, DAY_START, DAY_END)
    assert [p["id"] for p in selection.posts] == [P(12, 5, 10), P(12, 4, 1)]
    assert selection.counts["duplicate"] == 1 and selection.counts["duplicate_conflict"] == 0
    assert selection.blocked_ymds == set()

    conflict = [own_post(P(12, 5, 10), text="最初の本文"), own_post(P(12, 5, 10), text="編集された本文")]
    selection = sf.select_posts(conflict, USER, DAY_START, DAY_END)
    assert [p["text"] for p in selection.posts] == ["最初の本文"]
    assert selection.counts["duplicate"] == 1 and selection.counts["duplicate_conflict"] == 1
    assert selection.blocked_ymds == {"20261205"}
    assert selection.duplicate_conflicts[0]["post_id"] == P(12, 5, 10)


def test_select_utc_day_boundaries():
    statuses = [own_post(P(12, 9, 0, 0, 0)), own_post(P(12, 8, 23, 59, 59)), own_post(P(12, 2, 0, 0, 0)),
                own_post(P(12, 1, 23, 59, 59))]
    selection = sf.select_posts(statuses, USER, DAY_START, DAY_END)
    assert [p["id"] for p in selection.posts] == [P(12, 8, 23, 59, 59), P(12, 2, 0, 0, 0)]
    assert selection.counts["out_of_range"] == 2


def test_status_time_falls_back_to_post_id_and_unknown_time_blocks_all_days():
    post_id = P(12, 5, 10, 30, 15)
    no_ts = own_post(post_id)
    no_ts["created_timestamp"] = None
    assert sf.status_time(no_ts) == utc_ts(12, 5, 10, 30, 15)
    assert sf.status_time(own_post(post_id)) == utc_ts(12, 5, 10, 30, 15)
    neither = own_post(post_id)
    neither["created_timestamp"] = None
    neither["id"] = "not-an-id"
    assert sf.status_time(neither) is None

    selection = sf.select_posts([own_post(P(12, 6, 1)), neither], USER, DAY_START, DAY_END)
    assert selection.unknown_time is True
    assert selection.counts["unknown_time"] == 1
    assert sf.complete_ymds(DATES, utc_ts(11, 30), NOW, selection.blocked_ymds, selection.unknown_time) == []
    assert sf.complete_ymds(DATES, utc_ts(11, 30), NOW, selection.blocked_ymds, False) == DATES


def test_select_time_mismatch_blocks_day_but_photo_only_post_does_not():
    mismatch = own_post(P(12, 5, 10), ts=ts_of(P(12, 5, 10)) + 5)
    med = "https://t.co/MEDONLY1"
    photo_only = make_status(post_id=P(12, 6, 10), text=med, facets=[media_facet(med)], photos=[photo("OnlyKey")])
    selection = sf.select_posts([mismatch, photo_only, own_post(P(12, 6, 11))], USER, DAY_START, DAY_END)
    assert [p["id"] for p in selection.posts] == [P(12, 6, 11)]
    assert selection.counts["check_failed"] == 1 and selection.counts["no_text"] == 1
    assert selection.check_failed == [{"url": f"https://x.com/{USER}/status/{P(12, 5, 10)}", "post_id": P(12, 5, 10),
                                       "ymd": "20261205", "reasons": [sf.REASON_TIME_MISMATCH]}]
    assert selection.blocked_ymds == {"20261205"}


def test_page_upper_bound_ignores_reposts():
    assert sf.page_upper_bound([repost_entry(P(12, 10, 1)), own_post(P(12, 5, 1)), other_post(P(12, 4, 1))]) == \
        utc_ts(12, 5, 1)
    assert sf.page_upper_bound([repost_entry(P(12, 10, 1)), repost_entry(P(12, 9, 1))]) is None
    assert sf.page_upper_bound([]) is None


def _page(number, statuses, cursor_in=None, bottom=None):
    return sf.ProfilePage(number=number, cursor_in=cursor_in, fetched_at="2026-12-19T07:21:11Z", http_status=200,
                          body=page_body(statuses, bottom))


def test_coverage_bound_is_minimum_of_page_upper_bounds():
    pages = [_page(1, [own_post(P(12, 5, 1)), own_post(P(12, 4, 1))]),
             _page(2, [own_post(P(12, 7, 1)), own_post(P(12, 3, 1))]),       # 앞 쪽 상한이 더 작다
             _page(3, [repost_entry(P(11, 1, 1))]),                          # 리포스트만 있는 쪽은 빼고 계산
             _page(4, [])]
    assert sf.coverage_bound(pages) == utc_ts(12, 5, 1)
    assert sf.coverage_bound([]) is None
    assert sf.coverage_bound([_page(1, [])]) is None


def test_order_violation_page():
    normal = [_page(1, [own_post(P(12, 9, 1))]), _page(2, [own_post(P(12, 6, 1))]), _page(3, [own_post(P(12, 3, 1))])]
    assert sf.order_violation_page(normal) is None
    broken = [_page(1, [own_post(P(12, 9, 1))]), _page(2, [own_post(P(12, 6, 1))]), _page(3, [own_post(P(12, 8, 1))])]
    assert sf.order_violation_page(broken) == 3


def test_complete_ymds_bound_chain_top_and_blocked():
    dates = [(dt.date(2026, 11, 22) + dt.timedelta(days=i)).strftime("%Y%m%d") for i in range(28)]   # 11-22 ~ 12-19
    bound = utc_ts(11, 23, 0, 53)
    chain_top = dt.datetime(2026, 12, 19, 7, 21, tzinfo=dt.timezone.utc)
    complete = sf.complete_ymds(dates, bound, chain_top, set(), False)
    assert complete[0] == "20261124" and complete[-1] == "20261218"
    assert "20261123" not in complete and "20261219" not in complete
    assert len(complete) == 25
    assert sf.complete_ymds(dates, bound, chain_top, {"20261201"}, False) == [d for d in complete if d != "20261201"]
    assert sf.complete_ymds(dates, None, chain_top, set(), False) == []
    assert sf.complete_ymds(dates, bound, None, set(), False) == []


def test_pinned_old_post_at_top_of_first_page_changes_nothing(tmp_path):
    # 검토 의견 1: 1쪽 맨 앞에 기간 밖의 오래된 본인 글(고정 글)이 와도 경계·정렬 위반·다 받은 날이 같다
    base = tmp_path / "base"
    pinned = tmp_path / "pinned"
    base_summary = run_profile(base, standard_client())
    statuses = standard_statuses()
    statuses["p1"].insert(0, own_post(P(6, 1, 9), text="固定された古い投稿"))
    pinned_summary = run_profile(pinned, FakeProfileClient(standard_pages(statuses)))

    pages = sf.load_pages(str(pinned), USER)
    assert sf.page_upper_bound(pages[0].results) == utc_ts(12, 9, 10)
    assert sf.order_violation_page(pages) is None
    assert sf.coverage_bound(pages) == sf.coverage_bound(sf.load_pages(str(base), USER))
    assert pinned_summary.stop_reason == base_summary.stop_reason == sf.STOP_REACHED_START
    assert pinned_summary.report["requests"] == base_summary.report["requests"] == 4
    assert pinned_summary.report["coverage"] == base_summary.report["coverage"]
    assert pinned_summary.report["not_covered"] == base_summary.report["not_covered"] == []
    assert read_state(pinned) == read_state(base)
    assert snapshot(pinned, skip=("reports", "profile")) == snapshot(base, skip=("reports", "profile"))
    assert pinned_summary.report["totals"]["out_of_range"] == base_summary.report["totals"]["out_of_range"] + 1
    assert pinned_summary.exit_code == 0


def test_pinned_post_inside_range_is_written_once(tmp_path):
    statuses = standard_statuses()
    pinned = own_post(P(12, 3, 23))       # p3 에 제자리로 다시 나오는 글
    statuses["p1"].insert(0, copy_status(pinned))
    summary = run_profile(tmp_path / "out", FakeProfileClient(standard_pages(statuses)))
    assert summary.report["totals"]["duplicate"] == 1 and summary.report["totals"]["duplicate_conflict"] == 0
    assert [p["id"] for p in read_posts(tmp_path / "out", "20261203")] == [P(12, 3, 23)]
    assert summary.report["coverage"]["complete_days"] == 7
    assert sf.order_violation_page(sf.load_pages(str(tmp_path / "out"), USER)) is None


def copy_status(status):
    return json.loads(json.dumps(status))


def test_expect_lang_flags_but_writes_posts(tmp_path, caplog):
    statuses = standard_statuses()
    statuses["p1"][1] = own_post(P(12, 8, 9), text="This is English.", lang="en")
    statuses["p2"][2] = own_post(P(12, 5, 10), text="リンクのみ", lang=None)
    summary = run_profile(tmp_path / "out", FakeProfileClient(standard_pages(statuses)), expect_lang="ja")
    assert summary.exit_code == 0
    assert read_posts(tmp_path / "out", "20261208")[0]["text"] == "This is English."
    expected = {f"https://x.com/{USER}/status/{P(12, 8, 9)}", f"https://x.com/{USER}/status/{P(12, 5, 10)}"}
    assert set(summary.report["lang_unexpected"]) == expected
    assert summary.report["totals"]["lang_unexpected"] == 2
    assert summary.report["totals"]["lang_counts"] == {"ja": 5, "en": 1, "null": 1}
    warned = [r.getMessage() for r in caplog.records if r.levelname == "WARNING" and "[주의] lang=" in r.getMessage()]
    assert len(warned) == 2
    # --expect-lang 이 없으면 분포만 남기고 표시하지 않는다
    plain = run_profile(tmp_path / "plain", FakeProfileClient(standard_pages(statuses)))
    assert plain.report["lang_unexpected"] == [] and plain.report["totals"]["lang_counts"]["en"] == 1


# ------------------------------------------------------------------ by-profile: 실행

def test_profile_preview_via_main_makes_no_client_and_no_out_dir(tmp_path, monkeypatch, fixed_today):
    monkeypatch.setattr(sf, "FxProfileClient", MagicMock(side_effect=AssertionError("조회기를 만들면 안 됨")))
    out = tmp_path / "out"
    assert sf.main(profile_args(out)) == 0
    assert not out.exists()


def test_profile_preview_with_saved_pages_writes_nothing(tmp_path, monkeypatch, fixed_today, caplog):
    out = tmp_path / "out"
    run_profile(out, standard_client(), max_requests=2)
    before = snapshot(out, skip=())
    monkeypatch.setattr(sf, "FxProfileClient", MagicMock(side_effect=AssertionError("조회기를 만들면 안 됨")))
    assert sf.main(profile_args(out)) == 0
    assert snapshot(out, skip=()) == before
    summary = sf.run_by_profile(USER, DATES, str(out), None, execute=False)
    assert summary.report["pages"]["saved"] == 2
    assert summary.report["stop_reason"] is None
    assert summary.report["remaining_pages"] == 2     # 쪽당 약 3일, 경계 12-06 09:00 -> 시작일까지 2쪽 추정
    assert summary.report["coverage"]["complete_days"] == 2      # 12-07, 12-08
    assert any("남은 쪽 추정 2" in r.getMessage() for r in caplog.records)


def test_profile_execute_writes_pages_day_files_state_and_report(tmp_path):
    out = tmp_path / "out"
    client = standard_client()
    summary = run_profile(out, client)
    assert summary.exit_code == 0

    # 쪽 응답 원본
    pages_dir = out / "profile" / USER / "pages"
    assert sorted(p.name for p in pages_dir.iterdir()) == ["p0001.json", "p0002.json", "p0003.json", "p0004.json"]
    p2 = json.loads((pages_dir / "p0002.json").read_text(encoding="utf-8"))
    assert p2["page"] == 2 and p2["cursor_in"] == "C1" and p2["user"] == USER
    assert p2["fetched_at"] == "2026-12-19T07:21:11Z" and p2["http_status"] == 200
    assert p2["body"]["cursor"]["bottom"] == "C2"
    meta = json.loads((out / "profile" / USER / "meta.json").read_text(encoding="utf-8"))
    assert meta["include_replies"] is False and meta["chain_started_at"] == "2026-12-19T07:21:11Z"

    # 일자 파일은 by-url 로 같은 글을 받은 결과와 바이트까지 같다
    by_status = {s["id"]: s for page in standard_statuses().values() for s in page}
    url_out = tmp_path / "by_url"
    run([target(i) for i in STANDARD_WRITTEN], url_out, FakeClient({i: [ok(by_status[i])] for i in STANDARD_WRITTEN}))
    for ymd in ("20261202", "20261203", "20261204", "20261205", "20261207", "20261208"):
        name = f"{ymd}/{USER}_posts.json"
        assert (out / name).read_bytes() == (url_out / name).read_bytes(), ymd
    assert [p["id"] for p in read_posts(out, "20261207")] == [P(12, 7, 20), P(12, 7, 8)]
    assert read_posts(out, "20261207")[0]["image_urls"] == ["https://pbs.twimg.com/media/KeyP1a?format=jpg&name=large"]
    assert not (out / "20261206").exists()          # 답글만 있는 날은 파일 없음 (empty)

    # 상태 파일: 다 받은 날만
    state = read_state(out)
    assert sorted(state) == DATES
    for ymd in DATES:
        entry = state[ymd]
        assert entry["gcs"] == "none" and entry["include_replies"] is False and entry["source"] == "fx_profile"
        assert entry["updated_at"] == "2026-12-19T07:21:11Z"
    assert state["20261206"]["status"] == "empty" and state["20261206"]["posts"] == 0
    assert state["20261207"]["status"] == "ok" and state["20261207"]["posts"] == 2
    assert {ymd for ymd in DATES if state[ymd]["status"] == "ok"} == set(DATES) - {"20261206"}

    # 보고서
    assert summary.report_path.endswith("_by-profile.json")
    assert os.path.basename(summary.report_path) == "20261219_072111_by-profile.json"
    saved = json.loads(open(summary.report_path, encoding="utf-8").read())
    assert saved == summary.report
    assert saved["command"] == "by-profile" and saved["mode"] == "execute"
    assert saved["pages"] == {"before": 0, "fetched": 4, "total": 4, "chain_started_at": "2026-12-19T07:21:11Z",
                              "restarted_from": None}
    assert saved["coverage"]["complete_days"] == 7 and saved["coverage"]["first_complete"] == "20261202"
    assert saved["coverage"]["bound"] == "2026-11-30T10:00:00Z"
    totals = saved["totals"]
    assert (totals["statuses"], totals["written"], totals["reply"], totals["repost"], totals["other_author"],
            totals["out_of_range"]) == (15, 7, 2, 1, 1, 4)
    assert [d["ymd"] for d in saved["days"]] == DATES
    report_text = open(summary.report_path, encoding="utf-8").read()
    for status in by_status.values():
        assert status["raw_text"]["text"] not in report_text


def test_profile_stops_when_start_date_reached(tmp_path):
    client = standard_client()
    summary = run_profile(tmp_path / "out", client)
    assert client.cursors == [None, "C1", "C2", "C3"]     # C4 는 요청하지 않음
    assert summary.stop_reason == sf.STOP_REACHED_START
    assert summary.exit_code == 0


def test_profile_end_of_list_leaves_days_below_bound_uncovered(tmp_path):
    s = standard_statuses()
    client = FakeProfileClient({None: page_ok(s["p1"], "C1"), "C1": page_ok(s["p2"], None)})
    out = tmp_path / "out"
    summary = run_profile(out, client)
    assert summary.stop_reason == sf.STOP_END_OF_LIST
    assert summary.exit_code == 0
    assert sorted(read_state(out)) == ["20261207", "20261208"]       # 경계 12-06 09:00 보다 늦은 날만
    assert summary.report["not_covered"] == [{"from": "20261202", "to": "20261206", "reason": "below_bound"}]
    assert [p["id"] for p in read_posts(out, "20261205")] == [P(12, 5, 10)]   # 파일은 쓰되 상태는 없음


def test_profile_request_failure_stops_without_retry_and_keeps_pages(tmp_path):
    s = standard_statuses()
    client = FakeProfileClient({None: page_ok(s["p1"], "C1"), "C1": failure()})
    out = tmp_path / "out"
    summary = run_profile(out, client)
    assert client.cursors == [None, "C1"]
    assert summary.stop_reason == sf.STOP_REQUEST_FAILED
    assert summary.exit_code == 1
    assert (out / "profile" / USER / "pages" / "p0001.json").exists()
    assert not (out / "profile" / USER / "pages" / "p0002.json").exists()
    assert [p["id"] for p in read_posts(out, "20261208")] == [P(12, 8, 9)]
    assert read_state(out) == {}                                    # 경계 12-09 10:00 -> 다 받은 날 없음
    assert summary.report_path and os.path.exists(summary.report_path)


def test_profile_account_not_found(tmp_path):
    client = FakeProfileClient({None: not_found()})
    out = tmp_path / "out"
    summary = run_profile(out, client)
    assert client.cursors == [None]
    assert summary.stop_reason == sf.STOP_ACCOUNT_NOT_FOUND
    assert summary.exit_code == 1
    assert summary.report["not_covered"] == [{"from": "20261202", "to": "20261208", "reason": "below_bound"}]
    assert not any((out / ymd).exists() for ymd in DATES)


def test_profile_single_empty_page_continues_but_two_stop(tmp_path):
    s = standard_statuses()
    one_empty = FakeProfileClient({None: page_ok(s["p1"], "C1"), "C1": page_ok([], "E1"),
                                   "E1": page_ok(s["p2"] + s["p3"], "C3"), "C3": page_ok(s["p4"], "C4")})
    summary = run_profile(tmp_path / "one", one_empty)
    assert one_empty.cursors == [None, "C1", "E1", "C3"]
    assert summary.stop_reason == sf.STOP_REACHED_START and summary.exit_code == 0

    two_empty = FakeProfileClient({None: page_ok(s["p1"], "C1"), "C1": page_ok([], "E1"), "E1": page_ok([], "E2")})
    summary = run_profile(tmp_path / "two", two_empty)
    assert two_empty.cursors == [None, "C1", "E1"]
    assert summary.stop_reason == sf.STOP_CONSECUTIVE_EMPTY and summary.exit_code == 1
    # 다시 실행해도 저장한 쪽 끝에서 빈 쪽을 세므로 요청 없이 멈춘다
    again = FakeProfileClient()
    assert run_profile(tmp_path / "two", again).stop_reason == sf.STOP_CONSECUTIVE_EMPTY
    assert again.calls == []


def test_profile_cursor_repeat_stops(tmp_path):
    s = standard_statuses()
    client = FakeProfileClient({None: page_ok(s["p1"], "C1"), "C1": page_ok(s["p2"], "C1")})
    summary = run_profile(tmp_path / "out", client)
    assert client.cursors == [None, "C1"]
    assert summary.stop_reason == sf.STOP_CURSOR_REPEAT
    assert summary.exit_code == 1


def test_profile_order_violation_saves_page_and_stops_again_on_rerun(tmp_path):
    s = standard_statuses()
    back_to_first = [copy_status(status) for status in s["p1"]]
    client = FakeProfileClient({None: page_ok(s["p1"], "C1"), "C1": page_ok(s["p2"], "C2"),
                                "C2": page_ok(back_to_first, "C1B")})
    out = tmp_path / "out"
    summary = run_profile(out, client)
    assert client.cursors == [None, "C1", "C2"]
    assert (out / "profile" / USER / "pages" / "p0003.json").exists()
    assert summary.stop_reason == sf.STOP_ORDER_VIOLATION and summary.exit_code == 1
    assert summary.report["coverage"]["bound"] == "2026-12-06T09:00:00Z"   # 위반한 쪽 때문에 넓어지지 않음
    again = FakeProfileClient()
    rerun = run_profile(out, again)
    assert again.calls == []
    assert rerun.stop_reason == sf.STOP_ORDER_VIOLATION and rerun.exit_code == 1


def test_profile_max_requests_then_resume_from_saved_cursor(tmp_path):
    out = tmp_path / "out"
    first = standard_client()
    summary = run_profile(out, first, max_requests=2)
    assert first.cursors == [None, "C1"]
    assert summary.stop_reason == sf.STOP_MAX_REQUESTS and summary.exit_code == 0
    second = standard_client()
    summary = run_profile(out, second)
    assert second.cursors == ["C2", "C3"]
    assert summary.stop_reason == sf.STOP_REACHED_START
    assert summary.report["pages"]["before"] == 2 and summary.report["pages"]["fetched"] == 2
    assert summary.report["coverage"]["complete_days"] == 7


def test_profile_rerun_is_idempotent_and_makes_no_request(tmp_path):
    out = tmp_path / "out"
    run_profile(out, standard_client())
    before = snapshot(out)
    again = FakeProfileClient()
    summary = run_profile(out, again)
    assert again.calls == []
    assert summary.stop_reason == sf.STOP_REACHED_START and summary.exit_code == 0
    assert summary.report["requests"] == 0
    assert snapshot(out) == before
    assert len(list((out / "reports").iterdir())) == 2


@pytest.mark.parametrize("damage", ["missing_page", "cursor_mismatch", "broken_json"])
def test_profile_broken_page_chain_stops_before_request(tmp_path, damage, fixed_today):
    out = tmp_path / "out"
    run_profile(out, standard_client(), max_requests=3)
    pages_dir = out / "profile" / USER / "pages"
    if damage == "missing_page":
        (pages_dir / "p0002.json").unlink()
    elif damage == "cursor_mismatch":
        page = json.loads((pages_dir / "p0003.json").read_text(encoding="utf-8"))
        page["cursor_in"] = "OTHER"
        (pages_dir / "p0003.json").write_text(json.dumps(page), encoding="utf-8")
    else:
        (pages_dir / "p0002.json").write_text("{broken", encoding="utf-8")
    client = FakeProfileClient()
    with pytest.raises(sf.ProfileSetupError):
        run_profile(out, client)
    assert sf.main(profile_args(out, "--execute"), client=client) == 1
    assert client.calls == []


def test_profile_restart_archives_pages_and_starts_from_first_page(tmp_path, fixed_today):
    out = tmp_path / "out"
    run_profile(out, standard_client(), max_requests=2)
    client = standard_client()
    summary = run_profile(out, client, restart=True)
    assert client.cursors == [None, "C1", "C2", "C3"]
    archived = list((out / "profile" / USER / "archived").iterdir())
    assert len(archived) == 1 and archived[0].name == "20261219_072111"
    assert sorted(p.name for p in archived[0].iterdir()) == ["p0001.json", "p0002.json"]
    assert summary.report["pages"]["restarted_from"] == f"profile/{USER}/archived/20261219_072111"
    meta = json.loads((out / "profile" / USER / "meta.json").read_text(encoding="utf-8"))
    assert len(meta["restarts"]) == 1 and meta["chain_started_at"] == "2026-12-19T07:21:11Z"
    with pytest.raises(SystemExit) as exc:
        sf.main(profile_args(out, "--restart"), client=FakeProfileClient())
    assert exc.value.code == 2
    with pytest.raises(sf.ProfileSetupError):
        run_profile(out, FakeProfileClient(), execute=False, restart=True)


def test_profile_include_replies_must_match_out_dir(tmp_path, fixed_today):
    out = tmp_path / "out"
    run_profile(out, standard_client(), max_requests=1)
    client = FakeProfileClient()
    with pytest.raises(sf.ProfileSetupError):
        run_profile(out, client, include_replies=True)
    assert sf.main(profile_args(out, "--execute", "--include-replies"), client=client) == 1
    assert sf.main(profile_args(out, "--include-replies"), client=client) == 1      # 미리보기도 알려 준다
    assert client.calls == []

    # meta 가 없어도 상태 항목의 답글 설정이 다르면 멈춘다
    other = tmp_path / "other"
    entry = tsh.make_state_entry("ok", 1, "none", "2026-12-18T00:00:00Z", include_replies=True)
    tsh.save_state(tsh.state_path(USER, str(other)), USER, {"20261203": entry})
    with pytest.raises(sf.ProfileSetupError):
        run_profile(other, client)
    assert client.calls == []


def test_profile_uploaded_day_is_left_alone_and_new_posts_are_warned(tmp_path, caplog):
    out = tmp_path / "out"
    day = out / "20261207"
    day.mkdir(parents=True)
    kept = sf.convert_status(own_post(P(12, 7, 8)))
    original = json.dumps({"data": [kept]}, ensure_ascii=False, indent=4).encode("utf-8")
    (day / f"{USER}_posts.json").write_bytes(original)
    uploaded = tsh.make_state_entry("ok", 1, "uploaded", "2026-12-18T00:00:00Z")
    uploaded["source"] = "fx_profile"
    tsh.save_state(tsh.state_path(USER, str(out)), USER, {"20261207": uploaded})

    summary = run_profile(out, standard_client())
    assert (day / f"{USER}_posts.json").read_bytes() == original
    assert read_state(out)["20261207"] == uploaded
    record = next(d for d in summary.report["days"] if d["ymd"] == "20261207")
    assert record["new_after_reflect"] == [f"https://x.com/{USER}/status/{P(12, 7, 20)}"]
    assert any("[반영 뒤 새 글]" in w for w in summary.report["warnings"])
    assert any("[반영 뒤 새 글]" in r.getMessage() and r.levelname == "WARNING" for r in caplog.records)
    assert read_state(out)["20261208"]["gcs"] == "none"          # 다른 날은 그대로 적음
    assert summary.exit_code == 0


def test_profile_broken_day_file_is_not_overwritten(tmp_path):
    out = tmp_path / "out"
    day = out / "20261205"
    day.mkdir(parents=True)
    (day / f"{USER}_posts.json").write_text("{broken", encoding="utf-8")
    summary = run_profile(out, standard_client())
    assert (day / f"{USER}_posts.json").read_text(encoding="utf-8") == "{broken"
    state = read_state(out)
    assert "20261205" not in state and "20261204" in state
    record = next(d for d in summary.report["days"] if d["ymd"] == "20261205")
    assert record["error"]
    assert summary.exit_code == 1


def test_profile_blocked_day_removes_old_unuploaded_state_entry(tmp_path):
    out = tmp_path / "out"
    old = tsh.make_state_entry("ok", 1, "none", "2026-12-18T00:00:00Z")
    old["source"] = "fx_profile"
    tsh.save_state(tsh.state_path(USER, str(out)), USER, {"20261204": old, "20261203": dict(old)})
    statuses = standard_statuses()
    statuses["p2"][4] = own_post(P(12, 4, 15), ts=ts_of(P(12, 4, 15)) + 5)   # 12-04 의 글이 검사에 걸림
    summary = run_profile(out, FakeProfileClient(standard_pages(statuses)))
    state = read_state(out)
    assert "20261204" not in state
    assert state["20261203"]["updated_at"] == "2026-12-18T00:00:00Z"          # 내용이 같으면 그대로 둔다
    assert summary.report["check_failed"][0]["ymd"] == "20261204"
    assert {"from": "20261204", "to": "20261204", "reason": "blocked"} in summary.report["not_covered"]
    assert summary.exit_code == 1


def test_profile_stop_signal_keeps_fetched_page(tmp_path):
    calls = {"n": 0}

    def stop_requested():
        calls["n"] += 1
        return calls["n"] > 1

    client = standard_client()
    out = tmp_path / "out"
    summary = run_profile(out, client, stop_requested=stop_requested)
    assert client.cursors == [None]
    assert (out / "profile" / USER / "pages" / "p0001.json").exists()
    assert [p["id"] for p in read_posts(out, "20261208")] == [P(12, 8, 9)]
    assert summary.stop_reason == sf.STOP_SIGNAL and summary.exit_code == 1


@pytest.mark.parametrize("extra", [
    ["--user", "../x"],
    ["--user", "a" * 16],
    ["--end-ymd", "20261219"],                  # UTC 오늘(NOW)
    ["--start-ymd", "20261209"],                # 시작일 > 종료일
    ["--delay-min", "1", "--delay-max", "2"],
    ["--timeout", "0"],
    ["--max-requests", "0"],
])
def test_profile_main_rejects_bad_arguments(tmp_path, extra, fixed_today):
    out = tmp_path / "out"
    client = FakeProfileClient()
    with pytest.raises(SystemExit) as exc:
        sf.main(profile_args(out, "--execute", *extra), client=client)
    assert exc.value.code == 2
    assert client.calls == []
    assert not out.exists()


def test_profile_state_is_read_by_history_collector_as_upload_or_skip(tmp_path):
    out = tmp_path / "out"
    run_profile(out, standard_client())
    state = tsh.load_state(tsh.state_path(USER, str(out)))
    for ymd in DATES:
        action = tsh.decide_action(state[ymd], execute=True, on_exists="skip", has_local_file=True)
        assert action == (tsh.ACTION_SKIP if state[ymd]["status"] == "empty" else tsh.ACTION_UPLOAD), ymd
    assert tsh.decide_action(state["20261206"], execute=True, on_exists="skip", has_local_file=False) == tsh.ACTION_SKIP


def test_profile_main_execute_uses_injected_client_and_returns_exit_code(tmp_path, fixed_today):
    out = tmp_path / "out"
    client = standard_client()
    assert sf.main(profile_args(out, "--execute", "--expect-lang", "ja"), client=client) == 0
    assert client.cursors == [None, "C1", "C2", "C3"]
    report = json.loads(next((out / "reports").glob("*_by-profile.json")).read_text(encoding="utf-8"))
    assert report["expect_lang"] == "ja" and report["args"]["user"] == USER


def test_reserve_report_path_uses_command_name(tmp_path):
    fixed = dt.datetime(2026, 12, 19, 1, 2, 3, tzinfo=dt.timezone.utc)
    first = sf.reserve_report_path(str(tmp_path), fixed, command="by-profile")
    second = sf.reserve_report_path(str(tmp_path), fixed, command="by-profile")
    default = sf.reserve_report_path(str(tmp_path), fixed)
    assert os.path.basename(first) == "20261219_010203_by-profile.json"
    assert os.path.basename(second) == "20261219_010203_2_by-profile.json"
    assert os.path.basename(default) == "20261219_010203_by-url.json"


# ------------------------------------------------------------------ by-profile: 과거 일자 수집기 작업 폴더 보호

@pytest.fixture
def history_dir(tmp_path, monkeypatch):
    """tsh.WORK_DIR 을 tmp_path 아래 폴더로 바꾼다 (폴더는 만들어 두지만 비어 있다)"""
    work = tmp_path / "tweet_history"
    work.mkdir()
    monkeypatch.setattr(tsh, "WORK_DIR", str(work))
    return work


def test_is_history_work_dir_matches_work_dir_and_inside_only(tmp_path, history_dir, monkeypatch):
    assert sf.is_history_work_dir(str(history_dir)) is True
    assert sf.is_history_work_dir(str(history_dir / "sub")) is True               # 아직 없는 안쪽 폴더
    assert sf.is_history_work_dir(str(history_dir / "state")) is True
    assert sf.is_history_work_dir(str(history_dir / "20261201" / "deep")) is True
    assert sf.is_history_work_dir(str(history_dir) + "/") is True                 # 끝의 /
    assert sf.is_history_work_dir(str(history_dir / "state" / "..")) is True      # .. 로 돌아온 경로
    assert sf.is_history_work_dir(str(tmp_path / "tweet_history_x")) is False     # 이름만 비슷한 형제 폴더
    assert sf.is_history_work_dir(str(tmp_path)) is False                         # 바깥(부모) 폴더
    assert sf.is_history_work_dir(str(tmp_path / "elsewhere" / "out")) is False

    monkeypatch.chdir(tmp_path)                                                   # 상대 경로
    assert sf.is_history_work_dir("tweet_history") is True
    assert sf.is_history_work_dir("./tweet_history/sub/") is True
    assert sf.is_history_work_dir("tweet_history_x") is False


def test_is_history_work_dir_reads_work_dir_at_call_time(tmp_path, history_dir, monkeypatch):
    other = tmp_path / "other_work"
    assert sf.is_history_work_dir(str(other)) is False
    monkeypatch.setattr(tsh, "WORK_DIR", str(other))
    assert sf.is_history_work_dir(str(other / "sub")) is True
    assert sf.is_history_work_dir(str(history_dir)) is False


@pytest.mark.parametrize("execute", [False, True])
@pytest.mark.parametrize("sub", ["", "state", "new_sub/deeper"])
def test_profile_main_refuses_history_work_dir(tmp_path, history_dir, monkeypatch, fixed_today, caplog, execute, sub):
    monkeypatch.setattr(sf, "FxProfileClient", MagicMock(side_effect=AssertionError("조회기를 만들면 안 됨")))
    target = history_dir / sub if sub else history_dir
    client = FakeProfileClient()
    extra = ["--execute"] if execute else []
    with pytest.raises(SystemExit) as exc:
        sf.main(profile_args(target, *extra), client=client)
    assert exc.value.code == 2
    assert client.calls == []
    assert list(history_dir.iterdir()) == []                                      # 폴더·파일·보고서 모두 생기지 않음


def test_profile_main_refuses_history_work_dir_error_message(tmp_path, history_dir, fixed_today, capsys):
    with pytest.raises(SystemExit):
        sf.main(profile_args(history_dir, "--execute"), client=FakeProfileClient())
    err = capsys.readouterr().err
    assert "data/tweet_history" in err and "새 폴더를 쓰세요" in err and str(history_dir) in err


@pytest.mark.parametrize("execute", [False, True])
def test_profile_main_refuses_symlink_to_history_work_dir(tmp_path, history_dir, fixed_today, execute):
    link = tmp_path / "link_to_history"
    link.symlink_to(history_dir, target_is_directory=True)
    client = FakeProfileClient()
    extra = ["--execute"] if execute else []
    for target in (link, link / "new_sub"):                                       # 링크 자체와 링크 아래 새 폴더
        with pytest.raises(SystemExit) as exc:
            sf.main(profile_args(target, *extra), client=client)
        assert exc.value.code == 2
    assert client.calls == []
    assert list(history_dir.iterdir()) == []


def test_profile_main_allows_sibling_dir_with_similar_name(tmp_path, history_dir, fixed_today):
    sibling = tmp_path / "tweet_history_x"
    client = standard_client()
    assert sf.main(profile_args(sibling, "--execute"), client=client) == 0
    assert client.cursors == [None, "C1", "C2", "C3"]
    assert list(history_dir.iterdir()) == []


def test_by_url_preview_with_history_work_dir_is_not_blocked(tmp_path, history_dir, monkeypatch):
    """by-url 의 동작은 바꾸지 않는다 (작업 폴더 검사는 by-profile 에만)"""
    monkeypatch.setattr(sf, "FxStatusClient", MagicMock(side_effect=AssertionError("조회기를 만들면 안 됨")))
    urls = _url_file(tmp_path, [ID1])
    assert sf.main(["by-url", "--urls-file", urls, "--out-dir", str(history_dir / "out")]) == 0
    assert list(history_dir.iterdir()) == []                                      # 미리보기라 아무것도 쓰지 않음


# ------------------------------------------------------------------ by-profile: 독립 검증에서 더한 경계 테스트 (tester)

def test_complete_ymds_day_starting_exactly_at_bound_is_not_complete():
    # 완료 경계가 일자 시작(00:00:00Z)과 정확히 같으면 그 날은 다 받은 날이 아니다 (d 00:00Z > bound, 같음은 제외)
    bound = utc_ts(12, 5)
    assert sf.complete_ymds(DATES, bound, NOW, set(), False) == ["20261206", "20261207", "20261208"]
    assert sf.complete_ymds(DATES, bound - 1, NOW, set(), False) == ["20261205", "20261206", "20261207", "20261208"]


def test_profile_bound_equal_to_start_day_requests_one_more_page(tmp_path):
    # 2쪽의 가장 늦은 글이 시작일 00:00:00Z 정각이면 아직 시작일에 닿지 않았으므로 3쪽을 요청한다.
    # 3쪽이 실패하면 시작일은 다 받은 날이 아니다.
    client = FakeProfileClient({None: page_ok([own_post(P(12, 9, 10)), own_post(P(12, 5, 1))], "C1"),
                                "C1": page_ok([own_post(P(12, 2, 0, 0, 0)), own_post(P(12, 1, 20))], "C2"),
                                "C2": failure()})
    out = tmp_path / "out"
    summary = run_profile(out, client)
    assert client.cursors == [None, "C1", "C2"]
    assert summary.stop_reason == sf.STOP_REQUEST_FAILED
    assert summary.report["coverage"]["bound"] == "2026-12-02T00:00:00Z"
    assert sorted(read_state(out)) == DATES[1:]                       # 20261202 은 없음
    assert {"from": "20261202", "to": "20261202", "reason": "below_bound"} in summary.report["not_covered"]
    assert [p["id"] for p in read_posts(out, "20261202")] == [P(12, 2, 0, 0, 0)]   # 파일은 씀


def test_profile_chain_top_stays_at_first_page_time_when_resumed_later(tmp_path):
    # 1쪽을 12-10 에 받고 나머지를 12-20 에 이어 받으면, 12-10 이후의 글은 이 쪽 묶음에 없으므로
    # 12-10 ~ 12-19 는 다 받은 날이 아니다 (쪽 묶음의 위쪽 끝은 마지막 쪽이 아니라 1쪽을 받은 시각)
    t1 = dt.datetime(2026, 12, 10, 3, 0, 0, tzinfo=dt.timezone.utc)
    t2 = dt.datetime(2026, 12, 20, 3, 0, 0, tzinfo=dt.timezone.utc)
    pages = {None: page_ok([own_post(P(12, 10, 1)), own_post(P(12, 8, 1))], "C1"),
             "C1": page_ok([own_post(P(12, 6, 1))], "C2"),
             "C2": page_ok([own_post(P(12, 1, 1))], "C3")}
    out = tmp_path / "out"
    run_profile(out, FakeProfileClient(pages), now=lambda: t1, max_requests=1)
    dates = [f"202612{day:02d}" for day in range(2, 20)]              # 20261202 ~ 20261219
    second = FakeProfileClient(pages)
    summary = run_profile(out, second, dates=dates, now=lambda: t2)
    assert second.cursors == ["C1", "C2"]
    assert summary.stop_reason == sf.STOP_REACHED_START
    assert summary.report["coverage"]["chain_top"] == "2026-12-10T03:00:00Z"
    assert sorted(read_state(out)) == [f"202612{day:02d}" for day in range(2, 10)]
    assert {"from": "20261210", "to": "20261219", "reason": "after_chain_top"} in summary.report["not_covered"]


def test_profile_state_posts_counts_merged_day_file(tmp_path):
    # 일자 파일에 다른 경로(by-url 등)로 받은 글이 이미 있으면 상태의 posts 는 합친 뒤 파일의 글 수다
    out = tmp_path / "out"
    day = out / "20261205"
    day.mkdir(parents=True)
    earlier = sf.convert_status(own_post(P(12, 5, 20)))
    (day / f"{USER}_posts.json").write_text(json.dumps({"data": [earlier]}, ensure_ascii=False, indent=4),
                                            encoding="utf-8")
    client = FakeProfileClient({None: page_ok([own_post(P(12, 9, 10)), own_post(P(12, 5, 1))], "C1"),
                                "C1": page_ok([own_post(P(11, 30, 1))], "C2")})
    run_profile(out, client)
    assert [p["id"] for p in read_posts(out, "20261205")] == [P(12, 5, 20), P(12, 5, 1)]
    entry = read_state(out)["20261205"]
    assert entry["status"] == "ok" and entry["posts"] == 2


def test_profile_unknown_time_writes_no_state_and_exits_1(tmp_path):
    neither = own_post(P(12, 5, 1))
    neither["created_timestamp"] = None
    neither["id"] = "not-an-id"
    client = FakeProfileClient({None: page_ok([own_post(P(12, 9, 10)), neither, own_post(P(12, 4, 1))], "C1"),
                                "C1": page_ok([own_post(P(11, 30, 1))], "C2")})
    out = tmp_path / "out"
    summary = run_profile(out, client)
    assert summary.stop_reason == sf.STOP_REACHED_START
    assert summary.exit_code == 1
    assert read_state(out) == {}
    assert summary.report["not_covered"] == [{"from": "20261202", "to": "20261208", "reason": "unknown_time"}]
    assert summary.report["totals"]["unknown_time"] == 1
    assert any(w.startswith("unknown_time") for w in summary.report["warnings"])


# ------------------------------------------------------------------ by-profile: 독립 검증 2차 지적 수정 (글 id 형식 오류, meta 없는 쪽 폴더)

def with_id(status, bad_id):
    """status 의 id 만 바꾼다 (created_timestamp·작성자 등은 그대로)"""
    status = copy_status(status)
    status["id"] = bad_id
    return status


def with_invalid_id_own_post_on_page2(bad_id):
    """표준 목록의 2쪽 12-05 10:00 본인 글(1건)의 id 를 bad_id 로 바꾼 쪽 묶음"""
    statuses = standard_statuses()
    assert statuses["p2"][2]["id"] == P(12, 5, 10)
    statuses["p2"][2] = with_id(statuses["p2"][2], bad_id)
    return FakeProfileClient(standard_pages(statuses))


INVALID_IDS = ["abc", None, "", "12a", 1.5, True, -5, ["1"]]
OTHER_DAYS = [ymd for ymd in DATES if ymd != "20261205"]


@pytest.mark.parametrize("bad_id", INVALID_IDS, ids=repr)
def test_profile_invalid_id_own_post_blocks_its_day_without_exception_and_rerun_is_same(tmp_path, bad_id, fixed_today):
    out = tmp_path / "out"
    summary = run_profile(out, with_invalid_id_own_post_on_page2(bad_id))      # 예외 없이 끝남
    assert summary.exit_code == 1 and summary.stop_reason == sf.STOP_REACHED_START
    assert summary.report["totals"]["check_failed"] == 1
    assert summary.report["check_failed"] == [{"url": None, "post_id": str(bad_id), "ymd": "20261205",
                                               "reasons": [sf.REASON_INVALID_ID]}]
    assert sf.REASON_INVALID_ID == "invalid_id"
    assert summary.report["totals"]["duplicate"] == 0
    assert "20261205" not in read_state(out)
    assert sorted(read_state(out)) == OTHER_DAYS                              # 다른 날은 정상
    assert summary.report["not_covered"] == [{"from": "20261205", "to": "20261205", "reason": "blocked"}]
    assert [d for d in summary.report["days"] if d["ymd"] == "20261205"][0]["blocked"] == [
        {"post_id": str(bad_id), "reasons": ["invalid_id"]}]
    assert not (out / "20261205").exists()                                    # 그 날 일자 파일은 쓸 글이 없음
    assert [p["id"] for p in read_posts(out, "20261204")] == [P(12, 4, 15)]
    assert [p["id"] for p in read_posts(out, "20261208")] == [P(12, 8, 9)]
    reports = sorted((out / "reports").glob("*_by-profile.json"))
    assert len(reports) == 1 and json.loads(reports[0].read_text(encoding="utf-8"))["check_failed"][0]["url"] is None

    # 같은 폴더에서 다시 실행: 요청 0회, 같은 결과 (예전에는 같은 예외가 되풀이됨)
    before = snapshot(out)
    again = FakeProfileClient()
    rerun = run_profile(out, again)
    assert again.calls == []
    assert rerun.report["requests"] == 0 and rerun.exit_code == 1
    assert rerun.report["check_failed"] == summary.report["check_failed"]
    assert rerun.report["not_covered"] == summary.report["not_covered"]
    assert snapshot(out) == before
    assert sf.main(profile_args(out, "--execute"), client=FakeProfileClient()) == 1       # main 경유 종료 코드 1


def test_profile_invalid_id_via_main_returns_one_and_writes_report(tmp_path, fixed_today, caplog):
    out = tmp_path / "out"
    client = with_invalid_id_own_post_on_page2("abc")
    assert sf.main(profile_args(out, "--execute"), client=client) == 1
    assert client.cursors == [None, "C1", "C2", "C3"]
    report = json.loads(next((out / "reports").glob("*_by-profile.json")).read_text(encoding="utf-8"))
    assert report["exit_code"] == 1 and report["check_failed"][0]["reasons"] == ["invalid_id"]
    assert any("invalid_id" in r.getMessage() and "abc" in r.getMessage() for r in caplog.records)   # url 이 None 이어도 로그에 글 id 가 남음


def test_profile_invalid_id_blocks_day_and_removes_old_unuploaded_state_entry(tmp_path):
    out = tmp_path / "out"
    old = tsh.make_state_entry("ok", 1, "none", "2026-12-18T00:00:00Z")
    old["source"] = "fx_profile"
    tsh.save_state(tsh.state_path(USER, str(out)), USER, {"20261205": old, "20261204": dict(old)})
    summary = run_profile(out, with_invalid_id_own_post_on_page2("abc"))
    state = read_state(out)
    assert "20261205" not in state and state["20261204"]["updated_at"] == "2026-12-18T00:00:00Z"
    assert summary.exit_code == 1


@pytest.mark.parametrize("bad_id", [None, "abc"], ids=repr)
def test_select_invalid_id_own_post_with_timestamp_is_check_failed(bad_id):
    selection = sf.select_posts([own_post(P(12, 6, 1)), with_id(own_post(P(12, 5, 10)), bad_id)], USER, DAY_START, DAY_END)
    assert [p["id"] for p in selection.posts] == [P(12, 6, 1)]
    assert selection.check_failed == [{"url": None, "post_id": str(bad_id), "ymd": "20261205",
                                       "reasons": ["invalid_id"]}]
    assert selection.blocked_ymds == {"20261205"} and selection.unknown_time is False
    assert selection.counts["own"] == 2 and selection.counts["check_failed"] == 1 and selection.counts["written"] == 1


def test_select_int_id_is_normalized_to_string_but_bool_is_invalid():
    selection = sf.select_posts([with_id(own_post(P(12, 5, 10)), int(P(12, 5, 10)))], USER, DAY_START, DAY_END)
    assert [p["id"] for p in selection.posts] == [P(12, 5, 10)] and selection.check_failed == []
    selection = sf.select_posts([with_id(own_post(P(12, 5, 10)), True)], USER, DAY_START, DAY_END)
    assert selection.posts == [] and selection.check_failed[0]["post_id"] == "True"


def test_profile_invalid_id_without_any_time_is_unknown_time(tmp_path):
    neither = with_id(own_post(P(12, 5, 1)), None)
    neither["created_timestamp"] = None
    selection = sf.select_posts([neither], USER, DAY_START, DAY_END)
    assert selection.unknown_time is True and selection.check_failed == []
    assert selection.counts["unknown_time"] == 1 and selection.counts["check_failed"] == 0

    client = FakeProfileClient({None: page_ok([own_post(P(12, 9, 10)), neither, own_post(P(12, 4, 1))], "C1"),
                                "C1": page_ok([own_post(P(11, 30, 1))], "C2")})
    out = tmp_path / "out"
    summary = run_profile(out, client)
    assert summary.exit_code == 1 and read_state(out) == {}                   # 다 받은 날 없음
    assert summary.report["not_covered"] == [{"from": "20261202", "to": "20261208", "reason": "unknown_time"}]
    assert summary.report["check_failed"] == [] and summary.report["totals"]["unknown_time"] == 1


def test_select_invalid_id_posts_of_other_kinds_are_counted_and_block_nothing():
    statuses = [
        with_id(other_post(P(12, 5, 1)), None),                          # 다른 계정 글 (id 없음)
        with_id(other_post(P(12, 5, 2)), None),                          # id 가 같은 "None" 이라고 중복으로 묶지 않음
        with_id(reply_post(P(12, 5, 3)), "abc"),                         # 답글 (포함 설정 아님)
        with_id(repost_entry(P(12, 5, 4)), None),                        # 리포스트
        with_id(own_post(P(12, 20, 1)), "abc"),                          # 기간 밖 본인 글
        with_id(own_post(P(11, 20, 1)), "abc"),                          # 기간 밖 본인 글 (기간 앞)
    ]
    selection = sf.select_posts(statuses, USER, DAY_START, DAY_END)
    assert selection.posts == [] and selection.check_failed == [] and selection.duplicate_conflicts == []
    assert selection.blocked_ymds == set() and selection.unknown_time is False
    counts = selection.counts
    assert (counts["statuses"], counts["other_author"], counts["reply"], counts["repost"], counts["out_of_range"]) == \
        (6, 2, 1, 1, 2)
    assert counts["duplicate"] == 0 and counts["duplicate_conflict"] == 0 and counts["check_failed"] == 0
    assert counts["own"] == 2

    # 답글을 포함하는 설정이면 기간 안의 답글은 본인 글 취급이라 id 형식 오류로 막는다
    included = sf.select_posts(statuses, USER, DAY_START, DAY_END, include_replies=True)
    assert included.counts["reply"] == 0 and included.counts["check_failed"] == 1
    assert included.check_failed[0]["post_id"] == "abc" and included.blocked_ymds == {"20261205"}


def test_select_invalid_ids_do_not_collide_as_duplicates():
    # id 가 없는 다른 계정 글 뒤에 id 가 없는 본인 글: 예전에는 str(None) 이 같아 본인 글이 duplicate 로 빠졌다
    statuses = [with_id(other_post(P(12, 5, 1)), None), with_id(own_post(P(12, 5, 2)), None)]
    selection = sf.select_posts(statuses, USER, DAY_START, DAY_END)
    assert selection.counts["duplicate"] == 0 and selection.counts["other_author"] == 1
    assert selection.check_failed == [{"url": None, "post_id": "None", "ymd": "20261205", "reasons": ["invalid_id"]}]
    assert selection.blocked_ymds == {"20261205"}

    # 본인 글 둘이 모두 id 가 없으면 둘 다 막는다 (둘째가 첫째의 중복으로 사라지지 않음)
    both = sf.select_posts([with_id(own_post(P(12, 5, 2)), None), with_id(own_post(P(12, 6, 2)), None)],
                           USER, DAY_START, DAY_END)
    assert both.counts["duplicate"] == 0 and both.counts["check_failed"] == 2
    assert both.blocked_ymds == {"20261205", "20261206"}


def test_profile_missing_ids_on_two_posts_block_the_day_and_exit_1(tmp_path):
    statuses = standard_statuses()
    statuses["p1"][4] = with_id(statuses["p1"][4], None)                      # 12-07 08:00 본인 글 (id 없음)
    statuses["p1"].insert(4, with_id(other_post(P(12, 7, 9)), None))           # 그 앞에 id 없는 다른 계정 글
    out = tmp_path / "out"
    summary = run_profile(out, FakeProfileClient(standard_pages(statuses)))
    assert summary.exit_code == 1
    assert summary.report["totals"]["duplicate"] == 0 and summary.report["totals"]["check_failed"] == 1
    assert "20261207" not in read_state(out)
    assert {"from": "20261207", "to": "20261207", "reason": "blocked"} in summary.report["not_covered"]
    assert [p["id"] for p in read_posts(out, "20261207")] == [P(12, 7, 20)]       # 그 날 다른 본인 글은 파일에 씀


# ------------------------------------------------------------------ by-profile: 쪽은 있고 meta 가 없는 폴더

def _run_with_replies_then_delete_meta(out):
    run_profile(out, standard_client(), max_requests=1, include_replies=True)     # 일자 파일에 자기 답글이 들어감
    assert [p["id"] for p in read_posts(out, "20261208")] == [P(12, 8, 9), P(12, 8, 8)]
    (out / "profile" / USER / "meta.json").unlink()


@pytest.mark.parametrize("include_replies", [False, True])
def test_profile_pages_without_meta_stop_before_request_in_preview_run_and_restart(tmp_path, fixed_today, include_replies):
    out = tmp_path / "out"
    _run_with_replies_then_delete_meta(out)
    before = snapshot(out)
    reports_before = sorted(p.name for p in (out / "reports").iterdir())
    client = FakeProfileClient()

    with pytest.raises(sf.ProfileSetupError, match="meta.json"):
        run_profile(out, client, execute=False, include_replies=include_replies)       # 미리보기
    with pytest.raises(sf.ProfileSetupError, match="meta.json"):
        run_profile(out, client, include_replies=include_replies)                      # 실행
    with pytest.raises(sf.ProfileSetupError, match="meta.json"):
        run_profile(out, client, include_replies=include_replies, restart=True)        # --restart 로도 지나가지 못함
    flags = ["--include-replies"] if include_replies else []
    assert sf.main(profile_args(out, *flags), client=client) == 1                      # main 미리보기
    assert sf.main(profile_args(out, "--execute", *flags), client=client) == 1
    assert sf.main(profile_args(out, "--execute", "--restart", *flags), client=client) == 1

    assert client.calls == []
    assert snapshot(out) == before                                   # 파일 변화 없음 (meta 도 다시 만들지 않음, 쪽도 옮기지 않음)
    assert sorted(p.name for p in (out / "reports").iterdir()) == reports_before
    assert not (out / "profile" / USER / "meta.json").exists()
    assert not (out / "profile" / USER / "archived").exists()


def test_profile_pages_without_meta_message_tells_to_use_other_out_dir(tmp_path):
    out = tmp_path / "out"
    _run_with_replies_then_delete_meta(out)
    with pytest.raises(sf.ProfileSetupError) as exc:
        run_profile(out, FakeProfileClient())
    assert "meta.json" in str(exc.value) and "다른 --out-dir" in str(exc.value)


def test_profile_without_pages_and_meta_creates_meta_as_before(tmp_path, fixed_today):
    # 새 폴더
    fresh = tmp_path / "fresh"
    summary = run_profile(fresh, standard_client())
    assert summary.exit_code == 0
    meta = json.loads((fresh / "profile" / USER / "meta.json").read_text(encoding="utf-8"))
    assert meta["include_replies"] is False and meta["chain_started_at"] == "2026-12-19T07:21:11Z"

    # by-url 이 쓴 폴더 (쪽 폴더 없음, 일자 파일만 있음) 와 쪽 파일이 하나도 없는 쪽 폴더
    other = tmp_path / "by_url_dir"
    run([target(ID1)], other, FakeClient({ID1: [ok(make_status(ID1))]}))
    (other / "profile" / USER / "pages").mkdir(parents=True)
    (other / "profile" / USER / "pages" / "p0001.json.tmp").write_text("{}", encoding="utf-8")   # 임시 파일은 쪽이 아님
    summary = run_profile(other, standard_client())
    assert summary.exit_code == 0
    assert (other / "profile" / USER / "meta.json").exists()
    assert len(sf.load_pages(str(other), USER)) == 4

    # 다른 계정의 쪽만 있는 폴더는 이 계정에 영향이 없다
    third = tmp_path / "third"
    run_profile(third, standard_client(), max_requests=1)
    assert sf.main(["by-profile", "--user", "other_user", "--start-ymd", "20261202", "--end-ymd", "20261208",
                    "--out-dir", str(third)]) == 0


# ------------------------------------------------------------------ by-profile: duplicate_conflicts 의 url

def test_select_duplicate_conflict_url_uses_response_author_name():
    first = make_status(post_id=P(12, 5, 11), user="Other_User", text="最初の本文")
    second = make_status(post_id=P(12, 5, 11), user="Other_User", text="編集された本文")
    selection = sf.select_posts([first, second], USER, DAY_START, DAY_END)
    assert selection.counts["duplicate_conflict"] == 1
    assert selection.duplicate_conflicts == [{"url": f"https://x.com/Other_User/status/{P(12, 5, 11)}",
                                              "post_id": P(12, 5, 11), "ymd": "20261205"}]
    assert selection.blocked_ymds == {"20261205"}

    # 본인 글의 충돌은 응답의 본인 표기(대소문자 포함)로
    own_first = own_post(P(12, 5, 10), text="最初の本文", user="Sample_User")
    own_second = own_post(P(12, 5, 10), text="編集された本文", user="Sample_User")
    selection = sf.select_posts([own_first, own_second], USER, DAY_START, DAY_END)
    assert selection.duplicate_conflicts[0]["url"] == f"https://x.com/Sample_User/status/{P(12, 5, 10)}"


@pytest.mark.parametrize("bad_author", [None, "bad name", "a" * 16, ""])
def test_select_duplicate_conflict_url_falls_back_to_user_when_author_name_is_invalid(bad_author):
    first = make_status(post_id=P(12, 5, 11), user="other_user", text="最初の本文")
    second = make_status(post_id=P(12, 5, 11), user="other_user", text="編集された本文")
    second["author"] = {"screen_name": bad_author} if bad_author is not None else None
    selection = sf.select_posts([first, second], USER, DAY_START, DAY_END)
    assert selection.counts["duplicate_conflict"] == 1
    assert selection.duplicate_conflicts[0]["url"] == f"https://x.com/{USER}/status/{P(12, 5, 11)}"


# ------------------------------------------------------------------ by-profile: 글 항목에 예상 밖의 값이 와도 예외로 끝나지 않음 (견고성 보강)
# 저장된 쪽의 글 항목 필드가 다른 형으로 와도 처리하지 않은 예외로 끝나지 않고, 잘못된 글이 있는 날을 다 받은 날로 남기지 않는다.

DELETE = object()   # 필드 변이: 키를 지운다
MUTATION_FIELDS = ["id", "created_timestamp", "author", "author.screen_name", "raw_text", "raw_text.text",
                   "raw_text.facets", "media", "media.photos", "media.all", "replying_to", "reposted_by", "lang", "text"]
# 요구한 값 12개 + 지수가 아주 큰 정수(float 로 바꿀 수 없음)와 NaN
MUTATION_VALUES = [None, "x", 123, -1, 1.5, True, [], {}, [1], {"a": 1}, 10**15, DELETE, 10**400, float("nan")]
MUTATED_ID = P(12, 5, 10)
MUTATED_YMD = "20261205"
MUTATED_URL = f"https://x.com/{USER}/status/{MUTATED_ID}"
# 본인 글이 아니라고 정당하게 분류된 경우의 totals 키 (리포스트·다른 계정·답글·기간 밖·본문 없음)
NON_OWN_TOTAL_KEYS = ("repost", "other_author", "reply", "out_of_range", "no_text")


def mutation_value_id(value):
    if value is DELETE:
        return "DELETE"
    if value != value:
        return "nan"
    if isinstance(value, int) and not isinstance(value, bool) and value > 10**100:
        return "10**400"
    return repr(value)


def mutation_base_status():
    """정상인 기간 안 본인 글 하나 (링크 facet 과 사진이 있어 raw_text.facets·media.photos·media.all 변이가 의미 있음)"""
    tco = "https://t.co/MUTBASE1"
    return own_post(MUTATED_ID, text=f"変異の基準になる投稿です。 {tco}", facets=[url_facet(tco, "example.com/a")],
                    photos=[photo("KeyMutation")])


def mutate_field(status, field, value):
    """field(점으로 이어 쓴 경로)의 값을 value 로 바꾸거나 DELETE 면 키를 지운다 (본문 변환 도우미 밖의 별도 복사본)"""
    status = copy_status(status)
    *parents, key = field.split(".")
    holder = status
    for name in parents:
        holder = holder[name]
    if value is DELETE:
        del holder[key]
    else:
        holder[key] = value
    return status


def mutation_client(mutated):
    """표준 목록 2쪽 12-05 10:00 본인 글 자리에 mutated 를 넣은 가짜 조회기"""
    statuses = standard_statuses()
    assert statuses["p2"][2]["id"] == MUTATED_ID
    statuses["p2"][2] = mutated
    return FakeProfileClient(standard_pages(statuses))


def written_ids_by_day(out_dir):
    """출력 폴더의 일자 파일에 쓴 글 id (일자 -> 목록)"""
    result = {}
    for day_dir in sorted(p for p in out_dir.iterdir() if p.is_dir() and p.name.isdigit()):
        result[day_dir.name] = [p["id"] for p in read_posts(out_dir, day_dir.name)]
    return result


@pytest.fixture(scope="module")
def mutation_baseline(tmp_path_factory):
    """변이 없이 같은 쪽 묶음을 돌린 결과 (totals 와 일자별 글 id)"""
    out = tmp_path_factory.mktemp("mutation_baseline") / "out"
    summary = sf.run_by_profile(USER, DATES, str(out), mutation_client(mutation_base_status()), execute=True,
                                now=lambda: NOW)
    assert summary.exit_code == 0 and sorted(read_state(out)) == DATES
    return {"totals": summary.report["totals"], "written": written_ids_by_day(out)}


@pytest.mark.parametrize("value", MUTATION_VALUES, ids=mutation_value_id)
@pytest.mark.parametrize("field", MUTATION_FIELDS)
def test_profile_field_mutation_never_raises_and_never_keeps_lost_day_complete(tmp_path, fixed_today, mutation_baseline,
                                                                                field, value):
    out = tmp_path / "out"
    summary = run_profile(out, mutation_client(mutate_field(mutation_base_status(), field, value)))   # 예외 없이 끝남
    saved = json.loads(open(summary.report_path, encoding="utf-8").read())                              # 보고서가 써짐
    assert saved["exit_code"] == summary.exit_code and saved["command"] == "by-profile"
    totals = summary.report["totals"]
    baseline = mutation_baseline["totals"]
    state = read_state(out)

    # 종료 코드: 검사에 걸린 글·안전망·시각 모름·같은 글 내용 다름이 있으면 1
    blocking = (totals["check_failed"] or totals["processing_error"] or totals["unknown_time"]
                or totals["duplicate_conflict"])
    if blocking:
        assert summary.exit_code == 1
    # 막힌 날과 안전망·시각 모름은 상태 파일에 남지 않는다
    for item in summary.report["check_failed"] + summary.report["duplicate_conflicts"]:
        assert item["ymd"] not in state
    if totals["processing_error"] or totals["unknown_time"]:
        assert state == {}

    # 바꾼 글이 쓰이지 않았다면: 그 날이 다 받은 날로 남지 않았거나 본인 글이 아니라고 정당하게 분류된 경우만 허용
    day_file = out / MUTATED_YMD / f"{USER}_posts.json"
    written_urls = {p["url"] for p in read_posts(out, MUTATED_YMD)} if day_file.exists() else set()
    if MUTATED_URL not in written_urls:
        classified_non_own = any(totals[key] > baseline[key] for key in NON_OWN_TOTAL_KEYS)
        if field == "created_timestamp":
            # created_timestamp 만 바꾼 글은 기간 밖으로 분류하는 것이 정당하지 않다 (글 id 시각은 기간 안). 엉뚱한 양의 정수(예: 123)도
            # 글 id 시각과 어긋난 시각 불일치 글(check_failed)로 남아 그 날이 상태에 없어야 한다 (예전에는 기간 밖으로 조용히 빠졌다)
            assert totals["check_failed"] == 1 and totals["out_of_range"] == baseline["out_of_range"], totals
            assert MUTATED_YMD not in state, (totals, state.get(MUTATED_YMD))
        else:
            assert classified_non_own or MUTATED_YMD not in state, (totals, state.get(MUTATED_YMD))

    # 바꾸지 않은 다른 날의 글은 정상적으로 쓰인다 (안전망이 걸려도 일자 파일은 쓰임)
    written = written_ids_by_day(out)
    for ymd, ids in mutation_baseline["written"].items():
        if ymd != MUTATED_YMD:
            assert written.get(ymd) == ids, ymd

    # 같은 폴더에서 다시 실행: 요청 0회, 예외 없음, 같은 종료 코드·같은 파일
    before = snapshot(out)
    again = FakeProfileClient()
    rerun = run_profile(out, again)
    assert again.calls == [] and rerun.report["requests"] == 0
    assert rerun.exit_code == summary.exit_code
    assert rerun.report["check_failed"] == summary.report["check_failed"]
    assert rerun.report["processing_errors"] == summary.report["processing_errors"]
    assert snapshot(out) == before


# ------------------------------------------------------------------ by-profile: created_timestamp 가 밀리초로 온 글

def ms_post(post_id, **kw):
    """created_timestamp 가 초 대신 밀리초로 온 본인 글"""
    return own_post(post_id, ts=ts_of(post_id) * 1000, **kw)


def test_profile_millisecond_timestamp_post_blocks_its_day_by_id_time_without_exception(tmp_path, fixed_today, caplog):
    statuses = standard_statuses()
    statuses["p2"][2] = ms_post(MUTATED_ID)                                   # 12-05 10:00 본인 글
    out = tmp_path / "out"
    summary = run_profile(out, FakeProfileClient(standard_pages(statuses)))   # 예외 없이 끝남 (예전: 쪽 로그에서 ValueError)
    assert summary.stop_reason == sf.STOP_REACHED_START and summary.exit_code == 1
    assert summary.report["check_failed"] == [{"url": MUTATED_URL, "post_id": MUTATED_ID, "ymd": "20261205",
                                               "reasons": [sf.REASON_TIME_MISMATCH]}]
    assert summary.report["totals"]["check_failed"] == 1 and summary.report["totals"]["processing_error"] == 0
    assert "20261205" not in read_state(out) and sorted(read_state(out)) == OTHER_DAYS
    assert summary.report["not_covered"] == [{"from": "20261205", "to": "20261205", "reason": "blocked"}]
    assert summary.report["coverage"]["bound"] == "2026-11-30T10:00:00Z"
    assert [p["id"] for p in read_posts(out, "20261204")] == [P(12, 4, 15)]       # 다른 날은 정상
    assert not (out / "20261205").exists()
    # 쪽 로그가 id 기준 시각으로 찍힘 (2쪽: 12-01 01:00 리포스트 ~ 12-06 09:00 답글)
    page2 = [r.getMessage() for r in caplog.records if r.getMessage().startswith("[p0002]")]
    assert len(page2) == 1 and "12-01 01:00 ~ 12-06 09:00" in page2[0] and "?" not in page2[0]

    again = FakeProfileClient()
    rerun = run_profile(out, again)
    assert again.calls == [] and rerun.exit_code == 1 and rerun.report["check_failed"] == summary.report["check_failed"]


def test_profile_millisecond_timestamp_post_uses_id_time_for_coverage_bound(tmp_path, fixed_today, caplog):
    # 쪽 2 의 가장 늦은 글이 밀리초 시각 글(id 기준 12-06 09:00). 그 시각이 아니라 id 기준 시각이 완료 경계가 된다
    ms_id = P(12, 6, 9)
    client = FakeProfileClient({None: page_ok([own_post(P(12, 9, 10)), own_post(P(12, 8, 9))], "C1"),
                                "C1": page_ok([ms_post(ms_id), own_post(P(12, 5, 8))], None)})
    out = tmp_path / "out"
    summary = run_profile(out, client)
    assert summary.stop_reason == sf.STOP_END_OF_LIST and summary.exit_code == 1
    assert summary.report["coverage"]["bound"] == "2026-12-06T09:00:00Z"
    assert summary.report["check_failed"] == [{"url": f"https://x.com/{USER}/status/{ms_id}", "post_id": ms_id,
                                               "ymd": "20261206", "reasons": ["time_mismatch"]}]
    assert sorted(read_state(out)) == ["20261207", "20261208"]                     # 경계 뒤의 날만 다 받은 날
    assert [p["id"] for p in read_posts(out, "20261205")] == [P(12, 5, 8)]          # 쓰지 않은 날의 일자 파일은 쓰임
    assert any(r.getMessage().startswith("[p0002]") and "완료 경계 12-06 09:00Z" in r.getMessage()
               for r in caplog.records)


def test_profile_all_millisecond_timestamps_block_every_day_with_own_posts(tmp_path, fixed_today):
    statuses = standard_statuses()
    for page in statuses.values():
        for status in page:
            status["created_timestamp"] *= 1000
    out = tmp_path / "out"
    summary = run_profile(out, FakeProfileClient(standard_pages(statuses)))       # 예외 없이 끝남
    assert summary.stop_reason == sf.STOP_REACHED_START and summary.exit_code == 1
    totals = summary.report["totals"]
    assert totals["written"] == 0 and totals["check_failed"] == 7 and totals["processing_error"] == 0
    assert {tuple(item["reasons"]) for item in summary.report["check_failed"]} == {("time_mismatch",)}
    # 본인 글이 있는 날은 모두 막힘. 본인 글이 없는 12-06 만 (빈 날로) 다 받은 날
    assert sorted(read_state(out)) == ["20261206"] and read_state(out)["20261206"]["status"] == "empty"
    assert summary.report["not_covered"] == [{"from": "20261202", "to": "20261205", "reason": "blocked"},
                                             {"from": "20261207", "to": "20261208", "reason": "blocked"}]
    assert written_ids_by_day(out) == {}


def test_profile_preview_with_saved_pages_of_millisecond_timestamp_post_does_not_raise(tmp_path, fixed_today, caplog):
    statuses = standard_statuses()
    statuses["p2"][2] = ms_post(MUTATED_ID)
    out = tmp_path / "out"
    run_profile(out, FakeProfileClient(standard_pages(statuses)))
    before = snapshot(out)
    preview = run_profile(out, FakeProfileClient(), execute=False)                # 미리보기 (저장한 쪽만 사용)
    assert preview.exit_code == 0 and preview.stop_reason == sf.STOP_REACHED_START
    assert preview.report["totals"]["check_failed"] == 1 and preview.report["coverage"]["complete_days"] == 6
    assert preview.report["coverage"]["bound"] == "2026-11-30T10:00:00Z"
    assert snapshot(out) == before
    assert sf.main(profile_args(out), client=FakeProfileClient()) == 0            # main 미리보기


# ------------------------------------------------------------------ by-profile: 글 한 건 처리의 안전망

def test_profile_unexpected_error_on_one_status_is_contained_and_blocks_all_complete_days(tmp_path, monkeypatch,
                                                                                         fixed_today, caplog):
    real_evaluate = sf.evaluate_status

    def flaky_evaluate(status, target_):
        if target_.post_id == MUTATED_ID:
            raise RuntimeError("검사 중 예상하지 못한 오류\n두 번째 줄 " + "あ" * 200)
        return real_evaluate(status, target_)

    monkeypatch.setattr(sf, "evaluate_status", flaky_evaluate)
    out = tmp_path / "out"
    summary = run_profile(out, standard_client())                                 # 예외 없이 끝남
    assert summary.stop_reason == sf.STOP_REACHED_START and summary.exit_code == 1
    totals = summary.report["totals"]
    assert totals["processing_error"] == 1 and totals["unknown_time"] == 0 and totals["check_failed"] == 0
    # 건수: 예외가 난 글은 단계별 건수에 넣지 않는다 (statuses = repost + other_author + reply + own + processing_error)
    assert (totals["statuses"], totals["own"], totals["written"], totals["out_of_range"]) == (15, 10, 6, 4)
    assert totals["statuses"] == totals["repost"] + totals["other_author"] + totals["reply"] + totals["own"] + 1

    # 다 받은 날을 하나도 인정하지 않음
    assert read_state(out) == {} and summary.report["coverage"]["complete_days"] == 0
    assert summary.report["not_covered"] == [{"from": "20261202", "to": "20261208", "reason": "unknown_time"}]
    # 보고서: 예외 이름, 메시지 앞부분(한 줄·100자 이내), 건수, 글 id 표본. 글 본문은 없음
    [error] = summary.report["processing_errors"]
    assert error["error"] == "RuntimeError" and error["count"] == 1 and error["post_ids"] == [MUTATED_ID]
    assert error["message"].startswith("검사 중 예상하지 못한 오류 두 번째 줄 あ") and "\n" not in error["message"]
    assert len(error["message"]) == sf.PROCESSING_ERROR_MESSAGE_LIMIT
    assert any(w.startswith("processing_error:") and "RuntimeError" in w for w in summary.report["warnings"])
    assert not any(w.startswith("unknown_time") for w in summary.report["warnings"])
    saved = json.loads(open(summary.report_path, encoding="utf-8").read())
    assert saved["processing_errors"] == summary.report["processing_errors"]
    assert "変異の" not in open(summary.report_path, encoding="utf-8").read()
    assert any(r.levelname == "WARNING" and "RuntimeError" in r.getMessage() for r in caplog.records)

    # 다른 글은 계속 처리해 일자 파일에 씀 (그 글의 날은 쓸 글이 없음)
    assert sorted(written_ids_by_day(out)) == ["20261202", "20261203", "20261204", "20261207", "20261208"]
    assert [p["id"] for p in read_posts(out, "20261207")] == [P(12, 7, 20), P(12, 7, 8)]

    # 같은 폴더에서 다시 실행해도 같은 결과 (요청 0회)
    again = FakeProfileClient()
    rerun = run_profile(out, again)
    assert again.calls == [] and rerun.exit_code == 1 and rerun.report["processing_errors"] == summary.report["processing_errors"]
    assert read_state(out) == {}


def test_profile_unexpected_errors_are_grouped_by_name_and_message(tmp_path, monkeypatch, fixed_today):
    real_evaluate = sf.evaluate_status

    def flaky_evaluate(status, target_):
        if target_.post_id in (P(12, 7, 8), P(12, 7, 20)):
            raise KeyError("same")
        if target_.post_id == P(12, 4, 15):
            raise ValueError("other")
        return real_evaluate(status, target_)

    monkeypatch.setattr(sf, "evaluate_status", flaky_evaluate)
    summary = run_profile(tmp_path / "out", standard_client())
    assert summary.exit_code == 1 and summary.report["totals"]["processing_error"] == 3
    assert summary.report["processing_errors"] == [
        {"error": "KeyError", "message": "'same'", "count": 2, "post_ids": [P(12, 7, 20), P(12, 7, 8)]},
        {"error": "ValueError", "message": "other", "count": 1, "post_ids": [P(12, 4, 15)]}]


def test_select_unexpected_error_does_not_touch_other_statuses_and_rolls_back_counts(monkeypatch):
    real_evaluate = sf.evaluate_status

    def flaky_evaluate(status, target_):
        if target_.post_id == P(12, 5, 10):
            raise RuntimeError("boom")
        return real_evaluate(status, target_)

    monkeypatch.setattr(sf, "evaluate_status", flaky_evaluate)
    selection = sf.select_posts([own_post(P(12, 6, 1)), own_post(P(12, 5, 10)), own_post(P(12, 4, 1))], USER,
                                DAY_START, DAY_END)
    assert [p["id"] for p in selection.posts] == [P(12, 6, 1), P(12, 4, 1)]
    assert selection.unknown_time is True and selection.check_failed == [] and selection.blocked_ymds == set()
    assert selection.counts["processing_error"] == 1 and selection.counts["statuses"] == 3
    assert selection.counts["own"] == 2 and selection.counts["written"] == 2          # 예외가 난 글의 own 은 되돌림
    assert selection.processing_errors == [{"error": "RuntimeError", "message": "boom", "count": 1,
                                            "post_ids": [P(12, 5, 10)]}]


def test_describe_exception_is_one_line_limited_and_utf8_safe():
    name, message = sf._describe_exception(RuntimeError("a\nb\t" + "\ud800" + "c" * 300))
    assert name == "RuntimeError" and len(message) == sf.PROCESSING_ERROR_MESSAGE_LIMIT
    assert message.startswith("a b ?c") and "\n" not in message
    message.encode("utf-8")                                                           # 보고서에 쓸 수 있음

    class BadMessage(Exception):
        def __str__(self):
            raise RuntimeError("str 도 실패")

    assert sf._describe_exception(BadMessage()) == ("BadMessage", "")


def test_conversion_or_none_returns_none_for_any_error(monkeypatch):
    status = own_post(P(12, 5, 10))
    assert sf._conversion_or_none(status)["id"] == P(12, 5, 10)
    assert sf._conversion_or_none(own_post(P(12, 5, 10), ts=10**15)) is None            # 시각이 너무 커서 datetime 변환 실패
    assert sf._conversion_or_none(own_post(P(12, 5, 10), ts=10**400)) is None
    broken = own_post(P(12, 5, 10))
    broken["raw_text"] = None
    assert sf._conversion_or_none(broken) is None                                      # ConversionError
    monkeypatch.setattr(sf, "convert_status", lambda status: (_ for _ in ()).throw(RuntimeError("boom")))
    assert sf._conversion_or_none(status) is None


def test_select_non_dict_items_are_unknown_time_without_exception():
    selection = sf.select_posts([None, 5, "x", [1], own_post(P(12, 5, 10))], USER, DAY_START, DAY_END)
    assert selection.unknown_time is True and selection.counts["unknown_time"] == 4
    assert selection.counts["statuses"] == 5 and selection.counts["processing_error"] == 0
    assert [p["id"] for p in selection.posts] == [P(12, 5, 10)]
    page = sf.ProfilePage(number=1, cursor_in=None, fetched_at="2026-12-19T07:21:11Z", http_status=200,
                          body=page_body([None, 5, own_post(P(12, 5, 10))], "C1"))
    assert sf.page_upper_bound(page.results) == utc_ts(12, 5, 10)
    sf._log_page(page, USER, [page])                                                  # 형식이 다른 항목이 있어도 예외 없음


# ------------------------------------------------------------------ by-profile: 시각 도우미와 필드 판정

def test_status_time_ignores_timestamp_too_large_for_datetime():
    post_id = P(12, 5, 10, 30, 15)
    expected = utc_ts(12, 5, 10, 30, 15)
    for too_large in (sf.MAX_TIMESTAMP_SECONDS + 1, ts_of(post_id) * 1000, 10**15, 10**400):
        assert sf.status_time(own_post(post_id, ts=too_large)) == expected              # 글 id 기준 시각
    assert sf.status_time(own_post(post_id, ts=sf.MAX_TIMESTAMP_SECONDS)) == sf.MAX_TIMESTAMP_SECONDS   # 상한 이하는 그대로
    assert sf.status_time(own_post(post_id, ts=1)) == 1

    # 글 id 도 잘못됐으면 None (_valid_timestamp 는 by-url 이 쓰므로 그대로)
    for bad_id in (None, "abc", "", True, 1.5, -5, ["1"], 10**25):
        status = with_id(own_post(post_id, ts=10**15), bad_id)
        assert sf.status_time(status) is None
    assert sf._valid_timestamp(10**15) is True and sf._valid_timestamp(True) is False
    assert sf.status_time({"id": post_id, "created_timestamp": 10**15}) == expected
    assert sf.status_time(None) is None and sf.status_time("x") is None


def test_time_display_helpers_do_not_raise_for_unconvertible_values():
    for value in (10**15, 10**400, sf.MAX_TIMESTAMP_SECONDS + 1, -10**15, float("inf"), float("nan"), "x", [1], {"a": 1}):
        assert sf._fmt_ts(value) == "?"
        assert sf._iso_ts(value) is None
        assert sf._ymd_of_ts(value) is None                                           # 일자로 쓰이는 값이라 대체 글자가 아니라 None
    assert sf._fmt_ts(None) == "-" and sf._iso_ts(None) is None
    assert sf._fmt_ts(utc_ts(12, 5, 10)) == "12-05 10:00"
    assert sf._iso_ts(utc_ts(12, 5, 10)) == "2026-12-05T10:00:00Z"
    assert sf._ymd_of_ts(utc_ts(12, 5, 10)) == "20261205"
    assert sf._iso_ts(sf.MAX_TIMESTAMP_SECONDS) == "9999-12-31T23:59:59Z"            # 상한은 변환됨


def test_marker_fields_follow_truthiness_and_odd_types_are_not_repost_or_reply():
    # 예전과 같은 판정: 없음·None·빈 dict·빈 값은 리포스트·답글이 아니고, 비어 있지 않은 dict 는 맞다
    for empty in (None, {}, [], "", 0, False):
        assert sf.classify_status(own_post(ID1, reposted_by=empty), USER) == sf.KIND_OWN
        assert sf.classify_status(own_post(ID1, replying_to=empty), USER) == sf.KIND_OWN
    assert sf.classify_status(own_post(ID1, reposted_by={"screen_name": "a"}), USER) == sf.KIND_REPOST
    assert sf.classify_status(own_post(ID1, replying_to={"screen_name": "a"}), USER) == sf.KIND_REPLY
    # 형이 이상한 참인 값(문자열·숫자·불리언·목록)은 리포스트·답글로 보지 않아 본인 글 검사를 거친다 (조용히 빠지지 않음)
    for odd in ("x", 123, -1, 1.5, True, [1], 10**15):
        assert sf.classify_status(own_post(ID1, reposted_by=odd), USER) == sf.KIND_OWN
        assert sf.classify_status(own_post(ID1, replying_to=odd), USER) == sf.KIND_OWN
        assert sf.classify_status(other_post(ID1, reposted_by=odd), USER) == sf.KIND_OTHER_AUTHOR
    # 경계 계산도 같은 기준: 형이 이상한 값은 리포스트가 아니라 시각이 들어가고, dict 리포스트는 빠진다
    results = [repost_entry(P(12, 10, 1)), own_post(P(12, 5, 1), reposted_by="x"), own_post(P(12, 4, 1))]
    assert sf.page_upper_bound(results) == utc_ts(12, 5, 1)
    assert sf.page_upper_bound([repost_entry(P(12, 10, 1)), own_post(P(12, 6, 1), reposted_by={})]) == utc_ts(12, 6, 1)


def test_pure_boundary_functions_accept_extreme_but_valid_times():
    page = _page(1, [own_post(P(12, 5, 1), ts=sf.MAX_TIMESTAMP_SECONDS), own_post(P(12, 4, 1))], bottom="C1")
    assert sf.page_upper_bound(page.results) == sf.MAX_TIMESTAMP_SECONDS
    assert sf.coverage_bound([page]) == sf.MAX_TIMESTAMP_SECONDS
    assert sf.order_violation_page([page, _page(2, [own_post(P(12, 3, 1))], "C1", "C2")]) is None
    assert sf.complete_ymds(DATES, sf.MAX_TIMESTAMP_SECONDS, NOW, set(), False) == []
    ranges = sf.not_covered_ranges(DATES, sf.MAX_TIMESTAMP_SECONDS, NOW, set(), False, [])
    assert ranges == [{"from": "20261202", "to": "20261208", "reason": "below_bound"}]
    assert sf._estimate_remaining_pages([page, _page(2, [own_post(P(12, 3, 1))], "C1", "C2")], DAY_START) == 1


# ------------------------------------------------------------------ by-profile: created_timestamp 와 글 id 시각이 어긋난 글 (완료 판정의 마지막 틈)
# 작성 시각은 created_timestamp 와 글 id 로 계산한 시각을 서로 대조한다. 어긋나면 그 글을 검사에 걸린 글(time_mismatch)로 남기고
# 관련된 날을 막으며, 완료 경계는 둘 중 늦은 시각으로 계산한다.

def _p2_with_all_non_repost_timestamps(timestamp):
    """표준 목록 2쪽의 리포스트 아닌 글(다른 계정 글·답글·본인 글 3건)의 created_timestamp 를 모두 바꾼 목록"""
    statuses = standard_statuses()
    for status in statuses["p2"]:
        if not status["reposted_by"]:
            status["created_timestamp"] = timestamp
    return statuses


def test_profile_tiny_created_timestamp_on_in_period_own_post_blocks_its_day_not_out_of_range(tmp_path, fixed_today):
    statuses = standard_statuses()
    statuses["p2"][2] = own_post(MUTATED_ID, ts=123)                          # 12-05 10:00 본인 글, created_timestamp 만 123
    out = tmp_path / "out"
    summary = run_profile(out, FakeProfileClient(standard_pages(statuses)))   # 예외 없이 끝남
    assert summary.stop_reason == sf.STOP_REACHED_START and summary.exit_code == 1
    assert summary.report["check_failed"] == [{"url": MUTATED_URL, "post_id": MUTATED_ID, "ymd": "20261205",
                                               "reasons": [sf.REASON_TIME_MISMATCH]}]
    totals = summary.report["totals"]
    # 기간 밖(out_of_range)으로 조용히 세지 않는다: 표준 목록의 기간 밖 본인 글 4건만 센다
    assert totals["check_failed"] == 1 and totals["out_of_range"] == 4
    assert totals["processing_error"] == 0 and totals["unknown_time"] == 0 and totals["written"] == 6
    # id 시각의 날(12-05)이 상태에 없고, 다른 날은 정상
    assert "20261205" not in read_state(out) and sorted(read_state(out)) == OTHER_DAYS
    assert summary.report["not_covered"] == [{"from": "20261205", "to": "20261205", "reason": "blocked"}]
    assert summary.report["coverage"]["bound"] == "2026-11-30T10:00:00Z"
    assert not (out / "20261205").exists()
    assert [p["id"] for p in read_posts(out, "20261204")] == [P(12, 4, 15)]

    again = FakeProfileClient()
    rerun = run_profile(out, again)                                           # 저장한 쪽에서 다시 만들어도 같은 결과
    assert again.calls == [] and rerun.exit_code == 1 and rerun.report["check_failed"] == summary.report["check_failed"]
    assert sorted(read_state(out)) == OTHER_DAYS


def test_select_tiny_created_timestamp_post_is_check_failed_and_evaluate_status_is_not_called(monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("시각 불일치 글은 evaluate_status 를 부르지 않는다")

    monkeypatch.setattr(sf, "evaluate_status", forbidden)
    selection = sf.select_posts([own_post(MUTATED_ID, ts=123)], USER, DAY_START, DAY_END)
    assert selection.check_failed == [{"url": MUTATED_URL, "post_id": MUTATED_ID, "ymd": "20261205",
                                       "reasons": ["time_mismatch"]}]
    assert selection.blocked_ymds == {"20261205"} and selection.posts == []
    assert selection.unknown_time is False and selection.processing_errors == []
    counts = selection.counts
    assert (counts["own"], counts["check_failed"], counts["out_of_range"], counts["written"]) == (1, 1, 0, 0)


@pytest.mark.parametrize("gap", [2, -2, 3600, -86400])
def test_select_created_timestamp_off_from_id_time_by_more_than_one_second_is_time_mismatch(gap):
    post_id = P(12, 5, 10)
    selection = sf.select_posts([own_post(post_id, ts=ts_of(post_id) + gap)], USER, DAY_START, DAY_END)
    assert [item["reasons"] for item in selection.check_failed] == [["time_mismatch"]]
    assert "20261205" in selection.blocked_ymds and selection.posts == []


def test_select_created_timestamp_on_another_day_blocks_both_days():
    # id 시각은 12-05, created_timestamp 는 12-08. 둘 다 기간 안이라 두 날을 모두 막고 ymd 는 이른 날
    selection = sf.select_posts([own_post(MUTATED_ID, ts=utc_ts(12, 8, 9))], USER, DAY_START, DAY_END)
    assert selection.check_failed == [{"url": MUTATED_URL, "post_id": MUTATED_ID, "ymd": "20261205",
                                       "reasons": ["time_mismatch"]}]
    assert selection.blocked_ymds == {"20261205", "20261208"}
    # 순서를 바꿔 id 시각이 늦은 날이어도 ymd 는 이른 날
    late_id = P(12, 8, 9)
    selection = sf.select_posts([own_post(late_id, ts=utc_ts(12, 5, 10))], USER, DAY_START, DAY_END)
    assert selection.check_failed[0]["ymd"] == "20261205" and selection.check_failed[0]["post_id"] == late_id
    assert selection.blocked_ymds == {"20261205", "20261208"}


def test_profile_created_timestamp_on_another_in_period_day_blocks_both_days(tmp_path, fixed_today):
    statuses = standard_statuses()
    statuses["p2"][2] = own_post(MUTATED_ID, ts=utc_ts(12, 8, 12))            # id 시각 12-05 10:00, created_timestamp 12-08 12:00
    out = tmp_path / "out"
    summary = run_profile(out, FakeProfileClient(standard_pages(statuses)))
    assert summary.stop_reason == sf.STOP_REACHED_START and summary.exit_code == 1
    assert summary.report["check_failed"] == [{"url": MUTATED_URL, "post_id": MUTATED_ID, "ymd": "20261205",
                                               "reasons": ["time_mismatch"]}]
    assert sorted(read_state(out)) == ["20261202", "20261203", "20261204", "20261206", "20261207"]
    assert summary.report["not_covered"] == [{"from": "20261205", "to": "20261205", "reason": "blocked"},
                                             {"from": "20261208", "to": "20261208", "reason": "blocked"}]
    assert summary.report["totals"]["written"] == 6 and summary.report["totals"]["out_of_range"] == 4
    assert [p["id"] for p in read_posts(out, "20261208")] == [P(12, 8, 9)]    # 막힌 날의 정상 글은 일자 파일에 쓰임


def test_select_mismatched_times_both_outside_period_are_out_of_range_and_block_nothing():
    before_period = P(12, 1, 10)
    after_period = P(12, 20, 10)
    selection = sf.select_posts(
        [own_post(before_period, ts=utc_ts(12, 20, 1)),                        # id 시각은 기간 앞, created_timestamp 는 기간 뒤
         own_post(after_period, ts=utc_ts(12, 1, 1)),                          # 반대
         own_post(P(12, 1, 11), ts=123)],                                      # 둘 다 기간 앞
        USER, DAY_START, DAY_END)
    assert selection.counts["out_of_range"] == 3 and selection.counts["own"] == 3
    assert selection.counts["check_failed"] == 0 and selection.check_failed == []
    assert selection.blocked_ymds == set() and selection.unknown_time is False and selection.posts == []


def test_select_mismatch_with_only_one_time_in_period_blocks_only_that_days():
    # id 시각은 기간 뒤(12-20), created_timestamp 는 기간 안(12-05): 기간 안에 드는 12-05 만 막는다
    selection = sf.select_posts([own_post(P(12, 20, 10), ts=utc_ts(12, 5, 10))], USER, DAY_START, DAY_END)
    assert [(item["ymd"], item["reasons"]) for item in selection.check_failed] == [("20261205", ["time_mismatch"])]
    assert selection.blocked_ymds == {"20261205"}
    # id 시각은 기간 안(12-05), created_timestamp 는 기간 앞(1970): 12-05 만
    selection = sf.select_posts([own_post(MUTATED_ID, ts=123)], USER, DAY_START, DAY_END)
    assert selection.blocked_ymds == {"20261205"}


def test_profile_both_times_outside_period_and_mismatched_is_out_of_range_with_exit_code_zero(tmp_path, fixed_today):
    statuses = standard_statuses()
    statuses["p4"][1] = own_post(P(11, 29, 10), ts=123)                       # id 시각 11-29, created_timestamp 1970: 둘 다 기간 앞
    out = tmp_path / "out"
    summary = run_profile(out, FakeProfileClient(standard_pages(statuses)))
    assert summary.stop_reason == sf.STOP_REACHED_START and summary.exit_code == 0
    assert summary.report["check_failed"] == [] and summary.report["totals"]["out_of_range"] == 4
    assert sorted(read_state(out)) == DATES and summary.report["not_covered"] == []
    assert summary.report["coverage"]["bound"] == "2026-11-30T10:00:00Z"


def test_profile_page_of_tiny_created_timestamps_does_not_lower_coverage_bound_or_end_early(tmp_path, fixed_today, caplog):
    statuses = _p2_with_all_non_repost_timestamps(123)
    # 단위: 2쪽의 리포스트 아닌 글이 모두 123 이어도 쪽 상한은 id 시각 기준(12-06 09:00)이라 경계가 123 으로 내려가지 않는다
    pages = [_page(1, statuses["p1"], None, "C1"), _page(2, statuses["p2"], "C1", "C2")]
    assert sf.page_upper_bound(pages[1].results) == utc_ts(12, 6, 9)
    assert sf.coverage_bound(pages) == utc_ts(12, 6, 9) and sf.order_violation_page(pages) is None
    assert sf._stop_before_request(pages, DAY_START) == (None, "C2")           # 시작일에 닿은 것으로 보지 않고 계속 받는다

    out = tmp_path / "out"
    client = FakeProfileClient(standard_pages(statuses))
    summary = run_profile(out, client)
    assert client.cursors == [None, "C1", "C2", "C3"]                          # 1~2쪽만 받고 끝나지 않는다
    assert summary.stop_reason == sf.STOP_REACHED_START and summary.exit_code == 1
    assert summary.report["coverage"]["bound"] == "2026-11-30T10:00:00Z"
    # 그 글들(12-05 10:00, 12-04 15:00 본인 글)의 날은 다 받은 날이 아니다. 답글만 있는 12-06 등은 정상
    assert {item["ymd"] for item in summary.report["check_failed"]} == {"20261205", "20261204"}
    assert {tuple(item["reasons"]) for item in summary.report["check_failed"]} == {("time_mismatch",)}
    assert sorted(read_state(out)) == ["20261202", "20261203", "20261206", "20261207", "20261208"]
    assert summary.report["not_covered"] == [{"from": "20261204", "to": "20261205", "reason": "blocked"}]
    assert [p["id"] for p in read_posts(out, "20261203")] == [P(12, 3, 23)]
    # 쪽 로그의 시간 범위도 id 시각 기준
    page2 = [r.getMessage() for r in caplog.records if r.getMessage().startswith("[p0002]")]
    assert len(page2) == 1 and "12-01 01:00 ~ 12-06 09:00" in page2[0] and "01-01" not in page2[0]

    again = FakeProfileClient()
    rerun = run_profile(out, again)
    assert again.calls == [] and rerun.exit_code == 1 and rerun.report["check_failed"] == summary.report["check_failed"]
    assert sorted(read_state(out)) == ["20261202", "20261203", "20261206", "20261207", "20261208"]


def test_profile_all_tiny_created_timestamps_leave_no_complete_day_with_their_posts(tmp_path, fixed_today):
    statuses = standard_statuses()
    for page in statuses.values():
        for status in page:
            status["created_timestamp"] = 123
    out = tmp_path / "out"
    client = FakeProfileClient(standard_pages(statuses))
    summary = run_profile(out, client)                                         # 예외 없이 끝남
    assert client.cursors == [None, "C1", "C2", "C3"]
    assert summary.stop_reason == sf.STOP_REACHED_START and summary.exit_code == 1
    totals = summary.report["totals"]
    assert totals["written"] == 0 and totals["check_failed"] == 7 and totals["out_of_range"] == 4
    assert totals["processing_error"] == 0 and totals["unknown_time"] == 0
    assert {tuple(item["reasons"]) for item in summary.report["check_failed"]} == {("time_mismatch",)}
    own_days = {"20261202", "20261203", "20261204", "20261205", "20261207", "20261208"}
    assert own_days.isdisjoint(read_state(out))                               # 기간 안 본인 글이 있는 날은 하나도 다 받은 날이 아니다
    assert {item["ymd"] for item in summary.report["check_failed"]} == own_days
    assert sorted(read_state(out)) == ["20261206"] and read_state(out)["20261206"]["status"] == "empty"
    assert summary.report["coverage"]["bound"] == "2026-11-30T10:00:00Z"
    assert written_ids_by_day(out) == {}


def test_status_times_returns_usable_created_timestamp_and_id_time_without_raising():
    post_id = P(12, 5, 10, 30, 15)
    id_time = utc_ts(12, 5, 10, 30, 15)
    assert sf._status_times(own_post(post_id)) == (id_time, id_time)
    assert sf._status_times(own_post(post_id, ts=123)) == (123, id_time)
    assert sf._status_times(own_post(post_id, ts=id_time + 1)) == (id_time + 1, id_time)
    # created_timestamp 를 쓸 수 없으면(너무 큼·0·음수·문자열·실수·불리언·없음) ts 는 None, id 시각은 그대로
    for unusable in (sf.MAX_TIMESTAMP_SECONDS + 1, 10**15, 10**400, 0, -1, "x", 1.5, True, [1], {}):
        assert sf._status_times(own_post(post_id, ts=unusable)) == (None, id_time)
    assert sf._status_times(own_post(post_id, created_timestamp=None)) == (None, id_time)
    status = own_post(post_id)
    del status["created_timestamp"]
    assert sf._status_times(status) == (None, id_time)
    # 글 id 가 형식에 맞지 않으면 id_time 은 None (id 를 숫자 문자열로 맞출 수 있으면 계산)
    for bad_id in (None, "abc", "", True, 1.5, -5, ["1"], 10**25):
        assert sf._status_times(with_id(own_post(post_id), bad_id)) == (id_time, None)
    assert sf._status_times(with_id(own_post(post_id), int(post_id))) == (id_time, id_time)
    assert sf._status_times({"id": post_id}) == (None, id_time) and sf._status_times({}) == (None, None)
    assert sf._status_times(None) == (None, None) and sf._status_times("x") == (None, None)


def test_status_time_contract_prefers_created_timestamp_and_bound_time_is_the_later_of_the_two():
    post_id = P(12, 5, 10, 30, 15)
    id_time = utc_ts(12, 5, 10, 30, 15)
    # status_time: created_timestamp 우선, 없으면 id 시각, 둘 다 없으면 None (단계 D 가 쓰는 계약)
    assert sf.status_time(own_post(post_id, ts=123)) == 123
    assert sf.status_time(own_post(post_id, ts=10**11)) == 10**11
    assert sf.status_time(own_post(post_id, ts=10**15)) == id_time
    assert sf.status_time(with_id(own_post(post_id, ts=777), None)) == 777
    assert sf.status_time(with_id(own_post(post_id, ts=10**15), None)) is None
    # status_bound_time: 있는 것들의 최댓값
    assert sf.status_bound_time(own_post(post_id)) == id_time
    assert sf.status_bound_time(own_post(post_id, ts=123)) == id_time                          # 작은 값은 id 시각에 가려진다
    assert sf.status_bound_time(own_post(post_id, ts=10**11)) == 10**11                        # 큰 값은 경계를 높인다
    assert sf.status_bound_time(own_post(post_id, ts=id_time + 1)) == id_time + 1
    assert sf.status_bound_time(own_post(post_id, ts=10**15)) == id_time                       # 쓸 수 없는 값은 빠진다
    assert sf.status_bound_time(with_id(own_post(post_id, ts=777), None)) == 777               # 하나만 있으면 그 값
    assert sf.status_bound_time({"id": post_id}) == id_time
    assert sf.status_bound_time(with_id(own_post(post_id, ts=10**15), None)) is None           # 둘 다 없으면 None
    assert sf.status_bound_time({}) is None and sf.status_bound_time(None) is None and sf.status_bound_time("x") is None


def test_page_upper_bound_and_log_use_bound_time():
    post_id = P(12, 5, 10)
    assert sf.page_upper_bound([own_post(post_id, ts=123), own_post(P(12, 4, 10), ts=123)]) == utc_ts(12, 5, 10)
    assert sf.page_upper_bound([own_post(post_id, ts=10**11)]) == 10**11
    assert sf.page_upper_bound([repost_entry(P(12, 9, 1), ts=123), own_post(P(12, 6, 1), ts=123)]) == utc_ts(12, 6, 1)
    # 큰 가짜 값은 경계를 높여 정렬 위반으로 멈춘다 (지금까지의 동작)
    pages = [_page(1, [own_post(P(12, 9, 1))], None, "C1"), _page(2, [own_post(P(12, 6, 1), ts=10**11)], "C1", "C2")]
    assert sf.order_violation_page(pages) == 2
    # 작은 가짜 값만 있는 쪽은 경계를 낮추지 못한다
    pages = [_page(1, [own_post(P(12, 9, 1))], None, "C1"), _page(2, [own_post(P(12, 6, 1), ts=123)], "C1", "C2")]
    assert sf.order_violation_page(pages) is None and sf.coverage_bound(pages) == utc_ts(12, 6, 1)
    assert sf._estimate_remaining_pages(pages, DAY_START) == sf._estimate_remaining_pages(
        [_page(1, [own_post(P(12, 9, 1))], None, "C1"), _page(2, [own_post(P(12, 6, 1))], "C1", "C2")], DAY_START)


def test_log_page_time_span_uses_bound_time(caplog):
    page = _page(1, [own_post(P(12, 8, 9), ts=123), own_post(P(12, 7, 8))], None, "C1")
    sf._log_page(page, USER, [page])
    messages = [r.getMessage() for r in caplog.records if r.getMessage().startswith("[p0001]")]
    assert len(messages) == 1 and "12-07 08:00 ~ 12-08 09:00" in messages[0] and "01-01" not in messages[0]


@pytest.mark.parametrize("gap", [0, 1, -1])
def test_profile_created_timestamp_within_one_second_of_id_time_is_written_and_not_blocked(tmp_path, fixed_today, gap):
    # id 시각과 created_timestamp 의 차이가 0초·1초이면 정상 글이다 (글은 created_timestamp 로 일자 파일에 쓰임)
    statuses = standard_statuses()
    statuses["p2"][2] = own_post(MUTATED_ID, ts=ts_of(MUTATED_ID) + gap)
    out = tmp_path / "out"
    summary = run_profile(out, FakeProfileClient(standard_pages(statuses)))
    assert summary.stop_reason == sf.STOP_REACHED_START and summary.exit_code == 0
    assert summary.report["check_failed"] == [] and summary.report["totals"]["written"] == 7
    assert summary.report["totals"]["out_of_range"] == 4
    assert sorted(read_state(out)) == DATES and summary.report["not_covered"] == []
    [post] = [p for p in read_posts(out, "20261205") if p["id"] == MUTATED_ID]
    assert post["created_at"] == sf.format_created_at(ts_of(MUTATED_ID) + gap)
    selection = sf.select_posts([own_post(MUTATED_ID, ts=ts_of(MUTATED_ID) + gap)], USER, DAY_START, DAY_END)
    assert selection.check_failed == [] and selection.blocked_ymds == set() and len(selection.posts) == 1


def test_select_duplicate_conflict_blocks_days_of_every_usable_time_of_both_responses():
    # 같은 id 의 두 응답: 한쪽의 created_timestamp 만 다른 날이면 id 시각의 날(12-05)과 그 날(12-08)이 모두 막힌다
    first = own_post(MUTATED_ID, text="同じ本文")
    second = own_post(MUTATED_ID, text="同じ本文", ts=utc_ts(12, 8, 9))
    selection = sf.select_posts([first, second], USER, DAY_START, DAY_END)
    assert selection.counts["duplicate"] == 1 and selection.counts["duplicate_conflict"] == 1
    assert selection.blocked_ymds == {"20261205", "20261208"}
    assert selection.duplicate_conflicts == [{"url": MUTATED_URL, "post_id": MUTATED_ID, "ymd": "20261205"}]
    # 처음 나온 응답 쪽이 다른 날이어도 같다
    selection = sf.select_posts([second, first], USER, DAY_START, DAY_END)
    assert selection.counts["duplicate_conflict"] == 1 and "20261205" in selection.blocked_ymds
    assert {"20261205", "20261208"} <= selection.blocked_ymds
    # 두 응답의 created_timestamp 가 같은 다른 날이어도 본문이 다르면 그 날과 id 시각의 날을 모두 막는다
    third = own_post(MUTATED_ID, text="編集された本文", ts=utc_ts(12, 8, 9))
    selection = sf.select_posts([second, third], USER, DAY_START, DAY_END)
    assert selection.counts["duplicate_conflict"] == 1 and selection.blocked_ymds >= {"20261205", "20261208"}
    # 충돌이 없는 같은 글(변환 결과가 같음)은 막지 않는다
    selection = sf.select_posts([first, own_post(MUTATED_ID, text="同じ本文")], USER, DAY_START, DAY_END)
    assert selection.counts["duplicate_conflict"] == 0 and selection.blocked_ymds == set()


def test_profile_duplicate_conflict_with_other_day_created_timestamp_blocks_both_days(tmp_path, fixed_today):
    statuses = standard_statuses()
    statuses["p2"][2] = own_post(MUTATED_ID, text="同じ本文")
    statuses["p3"].insert(0, own_post(MUTATED_ID, text="同じ本文", ts=utc_ts(12, 8, 9)))   # 같은 글이 3쪽에 다시 나옴
    out = tmp_path / "out"
    summary = run_profile(out, FakeProfileClient(standard_pages(statuses)))
    assert summary.exit_code == 1 and summary.report["totals"]["duplicate_conflict"] == 1
    assert summary.report["duplicate_conflicts"] == [{"url": MUTATED_URL, "post_id": MUTATED_ID, "ymd": "20261205"}]
    assert "20261205" not in read_state(out) and "20261208" not in read_state(out)


def test_select_huge_but_convertible_created_timestamp_blocks_id_time_day():
    # created_timestamp 가 id 시각보다 훨씬 크지만 쓸 수 있는 값(10**11 = 5138년)이면 기간 밖이고 id 시각만 기간 안: 그 날을 막는다
    selection = sf.select_posts([own_post(MUTATED_ID, ts=10**11)], USER, DAY_START, DAY_END)
    assert [(item["ymd"], item["reasons"]) for item in selection.check_failed] == [("20261205", ["time_mismatch"])]
    assert selection.blocked_ymds == {"20261205"} and selection.counts["out_of_range"] == 0


def test_select_created_timestamp_above_limit_is_not_a_mismatch_post_and_goes_through_evaluate_status(monkeypatch):
    # 상한보다 큰 created_timestamp 는 ts 가 None 이라 시각 불일치 글이 아니다: evaluate_status 가 time_mismatch 로 가려낸다
    calls = []
    real_evaluate = sf.evaluate_status

    def spy(status, target_):
        calls.append(target_.post_id)
        return real_evaluate(status, target_)

    monkeypatch.setattr(sf, "evaluate_status", spy)
    selection = sf.select_posts([own_post(MUTATED_ID, ts=ts_of(MUTATED_ID) * 1000)], USER, DAY_START, DAY_END)
    assert calls == [MUTATED_ID]
    assert selection.check_failed == [{"url": MUTATED_URL, "post_id": MUTATED_ID, "ymd": "20261205",
                                       "reasons": ["time_mismatch"]}]
    assert selection.blocked_ymds == {"20261205"}


# ------------------------------------------------------------------ by-profile: 재검증 때 추가한 경계 테스트 (tester)

def _id_at(timestamp: int) -> str:
    return id_for(dt.datetime.fromtimestamp(timestamp, dt.timezone.utc))


@pytest.mark.parametrize("id_ts, created_ts, blocked, out_of_range", [
    (DAY_START, DAY_START - 3600, {"20261202"}, 0),             # id 시각이 기간 시작 정각(포함), created_timestamp 는 기간 앞
    (DAY_START - 1, DAY_START + 3600, {"20261202"}, 0),         # id 시각이 시작 1초 전, created_timestamp 는 기간 안
    (DAY_END - 1, DAY_END + 3600, {"20261208"}, 0),             # id 시각이 끝 1초 전(기간 안), created_timestamp 는 기간 뒤
    (DAY_END, DAY_END - 3600, {"20261208"}, 0),                 # id 시각이 끝 정각(제외), created_timestamp 는 기간 안
    (DAY_START - 1, DAY_START - 3600, set(), 1),                # 둘 다 시작 앞
    (DAY_END, DAY_END + 3600, set(), 1),                        # 둘 다 끝(제외) 이후
])
def test_select_mismatch_at_period_edges_blocks_only_the_in_period_day(id_ts, created_ts, blocked, out_of_range):
    selection = sf.select_posts([own_post(_id_at(id_ts), ts=created_ts)], USER, DAY_START, DAY_END)
    assert selection.blocked_ymds == blocked and selection.counts["out_of_range"] == out_of_range
    assert len(selection.check_failed) == (1 if blocked else 0) and selection.posts == []
    assert selection.unknown_time is False and selection.processing_errors == []


@pytest.mark.parametrize("gap, kept", [(0, True), (1, True), (-1, True), (2, False), (-2, False)])
def test_select_gap_of_exactly_one_second_is_not_a_mismatch_but_two_seconds_is(gap, kept):
    post_id = P(12, 5, 10)
    selection = sf.select_posts([own_post(post_id, ts=ts_of(post_id) + gap)], USER, DAY_START, DAY_END)
    assert (len(selection.posts) == 1) is kept and (selection.blocked_ymds == set()) is kept


def test_select_mismatched_times_of_reposts_other_authors_and_excluded_replies_block_nothing():
    post_id = P(12, 5, 10)
    statuses = [repost_entry(P(12, 5, 11), ts=123), other_post(P(12, 5, 12), ts=123), reply_post(post_id, ts=123)]
    selection = sf.select_posts(statuses, USER, DAY_START, DAY_END)
    assert selection.blocked_ymds == set() and selection.check_failed == [] and selection.posts == []
    assert selection.unknown_time is False
    # 답글을 넣는 설정이면 본인 글과 같게 검사에 걸린다
    included = sf.select_posts([reply_post(post_id, ts=123)], USER, DAY_START, DAY_END, include_replies=True)
    assert included.blocked_ymds == {"20261205"} and included.counts["check_failed"] == 1


def test_page_upper_bound_counts_other_author_and_reply_times_but_not_reposts():
    far = utc_ts(12, 20)
    # 다른 계정 글·답글은 경계 계산에 들어가고(어긋난 큰 created_timestamp 는 경계를 높임), 리포스트는 빠진다
    assert sf.page_upper_bound([other_post(P(12, 5, 10), ts=far)]) == far
    assert sf.page_upper_bound([reply_post(P(12, 5, 10), ts=far)]) == far
    assert sf.page_upper_bound([repost_entry(P(12, 5, 10), ts=far)]) is None
    assert sf.page_upper_bound([other_post(P(12, 5, 10), ts=123)]) == utc_ts(12, 5, 10)
    pages = [_page(1, [own_post(P(12, 8, 10))], None, "C1"), _page(2, [other_post(P(12, 5, 10), ts=far)], "C1", "C2")]
    assert sf.order_violation_page(pages) == 2


def test_estimate_remaining_pages_uses_latest_time_in_page_not_first_status():
    # 1쪽 맨 앞에 오래된 고정 글이 있어도 쪽 상한(12-09 01:00)을 기준으로 추정한다
    pages = [_page(1, [own_post(P(12, 1, 1)), own_post(P(12, 9, 1))], None, "C1"), _page(2, [own_post(P(12, 6, 1))], "C1", "C2")]
    assert sf._estimate_remaining_pages(pages, DAY_START) == 2


# ------------------------------------------------------------------ verify-screen 표본 읽기 (단계 C)
# 화면 읽기·실행 규칙은 tests/test_tweet_screen_verify.py 에서 확인한다. 여기서는 --source-dir 에서 저장 글과 답글 여부를 찾는 것만 본다.

def write_day_file(root, ymd, file_user, posts):
    path = os.path.join(str(root), ymd, f"{file_user}_posts.json")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump({"data": posts}, f, ensure_ascii=False)
    return path


def saved_post(post_id, user=USER, text="保存された本文です。"):
    created = sf.created_at_from_post_id(post_id).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    return {"url": f"https://x.com/{user}/status/{post_id}", "id": str(post_id), "created_at": created, "text": text,
            "image_urls": []}


def write_raw(root, status, post_id=None):
    post_id = post_id or status["id"]
    path = sf.raw_path(str(root), post_id)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump({"post_id": post_id, "url": f"https://x.com/{USER}/status/{post_id}", "fetched_at": "2026-12-19T07:21:11Z",
                   "http_status": 200, "body": body_of(status)}, f, ensure_ascii=False)


def write_profile_page(root, number, statuses, user=USER):
    path = sf.page_path(str(root), user, number)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump({"page": number, "user": user, "cursor_in": None, "fetched_at": "2026-12-19T07:21:11Z",
                   "http_status": 200, "body": {"code": 200, "results": statuses, "cursor": {"top": None, "bottom": None}}},
                  f, ensure_ascii=False)
    return path


REPLYING_TO = {"screen_name": "other_user", "status": "2120000000000000001",
               "url": "https://x.com/other_user/status/2120000000000000001", "profile_url": "https://x.com/other_user"}


def test_find_stored_post_uses_utc_day_folder_computed_from_post_id(tmp_path):
    write_day_file(tmp_path, "20261205", USER, [saved_post(ID2), saved_post(ID1)])
    write_day_file(tmp_path, "20261206", USER, [saved_post(ID3)])
    post, relative = sf.find_stored_post(str(tmp_path), USER, ID1)
    assert post == saved_post(ID1)
    assert relative == os.path.join("20261205", f"{USER}_posts.json")
    post, relative = sf.find_stored_post(str(tmp_path), USER, ID3)
    assert post["id"] == ID3 and relative == os.path.join("20261206", f"{USER}_posts.json")


def test_find_stored_post_does_not_look_in_other_day_folders(tmp_path):
    write_day_file(tmp_path, "20261205", USER, [saved_post(ID3)])      # ID3 는 12-06 글
    assert sf.find_stored_post(str(tmp_path), USER, ID3) == (None, None)
    assert sf.find_stored_post(str(tmp_path / "none"), USER, ID1) == (None, None)


def test_find_stored_post_matches_file_account_case_insensitively(tmp_path):
    write_day_file(tmp_path, "20261205", "Sample_User", [saved_post(ID1, user="Sample_User")])
    write_day_file(tmp_path, "20261205", "other_user", [saved_post(ID2, user="other_user")])
    post, relative = sf.find_stored_post(str(tmp_path), "sample_user", ID1)
    assert post["id"] == ID1 and relative == os.path.join("20261205", "Sample_User_posts.json")
    # 다른 계정 파일의 글은 찾지 않는다
    assert sf.find_stored_post(str(tmp_path), "sample_user", ID2) == (None, None)


def test_find_stored_post_prefers_exact_file_and_falls_back_to_other_case(tmp_path):
    write_day_file(tmp_path, "20261205", USER, [saved_post(ID1, text="正確な表記のファイル")])
    write_day_file(tmp_path, "20261205", "SAMPLE_USER", [saved_post(ID1, text="別の表記"), saved_post(ID2)])
    post, relative = sf.find_stored_post(str(tmp_path), USER, ID1)
    assert post["text"] == "正確な表記のファイル" and relative == os.path.join("20261205", f"{USER}_posts.json")
    post, relative = sf.find_stored_post(str(tmp_path), USER, ID2)
    assert post["id"] == ID2 and relative == os.path.join("20261205", "SAMPLE_USER_posts.json")


def test_find_stored_post_skips_broken_file_with_warning(tmp_path, caplog):
    broken = os.path.join(str(tmp_path), "20261205", f"{USER}_posts.json")
    os.makedirs(os.path.dirname(broken))
    with open(broken, "w", encoding="utf-8") as f:
        f.write("{not json")
    write_day_file(tmp_path, "20261205", "Sample_User", [saved_post(ID1)])
    post, relative = sf.find_stored_post(str(tmp_path), USER, ID1)
    assert post["id"] == ID1 and relative == os.path.join("20261205", "Sample_User_posts.json")
    assert "일자 파일을 읽지 못해 건너뜁니다" in caplog.text


def test_find_stored_post_checks_next_day_when_id_time_is_within_one_second_of_midnight(tmp_path):
    near = id_for(dt.datetime(2026, 12, 5, 23, 59, 59, 600000, tzinfo=dt.timezone.utc))
    write_day_file(tmp_path, "20261206", USER, [saved_post(near)])    # created_timestamp 가 다음 날로 넘어간 경우
    post, relative = sf.find_stored_post(str(tmp_path), USER, near)
    assert post["id"] == near and relative == os.path.join("20261206", f"{USER}_posts.json")


def test_find_is_reply_from_raw_status(tmp_path):
    write_raw(tmp_path, make_status(ID1, replying_to=REPLYING_TO))
    write_raw(tmp_path, make_status(ID2))                           # replying_to null
    write_raw(tmp_path, make_status(ID3, replying_to={}))           # 빈 dict 는 답글 아님 (_has_marker)
    assert sf.find_is_reply(str(tmp_path), ID1) is True
    assert sf.find_is_reply(str(tmp_path), ID2) is False
    assert sf.find_is_reply(str(tmp_path), ID3) is False


def test_find_is_reply_from_profile_pages_and_none_without_source(tmp_path):
    other = id_for(dt.datetime(2026, 12, 7, 1, 0, 0, tzinfo=dt.timezone.utc))
    write_profile_page(tmp_path, 1, [make_status(ID1), make_status(ID2, replying_to=REPLYING_TO), "not a status"])
    write_profile_page(tmp_path, 2, [make_status(ID3, replying_to="odd type")])   # 형이 이상한 값은 답글로 보지 않음
    assert sf.find_is_reply(str(tmp_path), ID1) is False
    assert sf.find_is_reply(str(tmp_path), ID2) is True
    assert sf.find_is_reply(str(tmp_path), ID3) is False
    assert sf.find_is_reply(str(tmp_path), other) is None
    assert sf.find_is_reply(str(tmp_path / "empty"), ID1) is None


def test_find_is_reply_same_id_on_two_pages_is_reply_if_either_says_so(tmp_path):
    write_profile_page(tmp_path, 1, [make_status(ID1)])
    write_profile_page(tmp_path, 2, [make_status(ID1, replying_to=REPLYING_TO)])
    assert sf.find_is_reply(str(tmp_path), ID1) is True


def test_find_is_reply_ignores_raw_of_other_id_and_broken_page(tmp_path, caplog):
    write_raw(tmp_path, make_status(ID2, replying_to=REPLYING_TO), post_id=ID1)   # raw/ID1.json 안의 글이 ID2
    broken = sf.page_path(str(tmp_path), USER, 1)
    os.makedirs(os.path.dirname(broken))
    with open(broken, "w", encoding="utf-8") as f:
        f.write("{")
    write_profile_page(tmp_path, 2, [make_status(ID1)])
    assert sf.find_is_reply(str(tmp_path), ID1) is False
    assert "쪽 파일을 읽지 못해" in caplog.text


def test_load_screen_samples_builds_samples_in_url_order(tmp_path):
    source = tmp_path / "source"
    write_day_file(source, "20261205", USER, [saved_post(ID2), saved_post(ID1)])
    write_raw(source, make_status(ID2, replying_to=REPLYING_TO))
    urls = tmp_path / "urls.txt"
    urls.write_text(f"# 표본\nhttps://x.com/Sample_User/status/{ID1}\n\nhttps://twitter.com/{USER}/status/{ID2}?s=20\n"
                    f"https://x.com/{USER}/status/{ID3}\nhttps://x.com/{USER}/status/{ID2}\n", encoding="utf-8")
    samples = sf.load_screen_samples(str(urls), str(source))
    assert [type(s).__name__ for s in samples] == ["ScreenSample"] * 3
    assert [(s.url, s.post_id, s.user) for s in samples] == [
        (f"https://x.com/Sample_User/status/{ID1}", ID1, "Sample_User"),
        (f"https://x.com/{USER}/status/{ID2}", ID2, USER),
        (f"https://x.com/{USER}/status/{ID3}", ID3, USER)]
    assert samples[0].stored == saved_post(ID1) and samples[0].stored_file == os.path.join("20261205", f"{USER}_posts.json")
    assert samples[0].is_reply is None
    assert samples[1].is_reply is True
    assert samples[2].stored is None and samples[2].stored_file is None


def test_load_screen_samples_rejects_bad_files_before_reading_source(tmp_path, monkeypatch):
    def no_source(*_args, **_kwargs):
        raise AssertionError("URL 파일 문제가 있으면 저장 글을 찾지 않는다")
    monkeypatch.setattr(sf, "find_stored_post", no_source)
    eleven = tmp_path / "eleven.txt"
    eleven.write_text("".join(f"https://x.com/{USER}/status/{int(ID1) + n}\n" for n in range(11)), encoding="utf-8")
    with pytest.raises(sf.ScreenSampleError, match="10건까지"):
        sf.load_screen_samples(str(eleven), str(tmp_path))
    bad = tmp_path / "bad.txt"
    bad.write_text(f"https://x.com/{USER}/status/{ID1}\nhttps://x.com/{USER}\n", encoding="utf-8")
    with pytest.raises(sf.ScreenSampleError, match="형식이 잘못된 줄"):
        sf.load_screen_samples(str(bad), str(tmp_path))
    empty = tmp_path / "empty.txt"
    empty.write_text("# 없음\n\n", encoding="utf-8")
    with pytest.raises(sf.ScreenSampleError, match="글 URL 이 없습니다"):
        sf.load_screen_samples(str(empty), str(tmp_path))
    with pytest.raises(OSError):
        sf.load_screen_samples(str(tmp_path / "missing.txt"), str(tmp_path))


def test_find_is_reply_same_id_on_two_pages_reply_on_first_page_stays_reply(tmp_path):
    # 독립 검증이 더함: 뒤 쪽 값으로 덮어쓰지 않고 "하나라도 답글이면 답글" 이어야 한다 (기존 테스트는 답글이 뒤 쪽에만 있음)
    write_profile_page(tmp_path, 1, [make_status(ID1, replying_to=REPLYING_TO)])
    write_profile_page(tmp_path, 2, [make_status(ID1)])
    assert sf.find_is_reply(str(tmp_path), ID1) is True


def _write_broken_raw(root, post_id, content):
    path = sf.raw_path(str(root), post_id)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(content)
    return path


@pytest.mark.parametrize("content", ["{", json.dumps({"body": {"no_status": True}})])
def test_find_is_reply_broken_raw_warns_without_by_url_refetch_wording(tmp_path, caplog, content):
    # verify-screen 은 요청하지 않으므로 "다시 받습니다" 라고 경고하면 안 된다. 깨진 원본은 건너뛰고 쪽 파일로 판정한다
    _write_broken_raw(tmp_path, ID1, content)
    write_profile_page(tmp_path, 1, [make_status(ID1, replying_to=REPLYING_TO)])
    assert sf.find_is_reply(str(tmp_path), ID1) is True
    assert "답글 여부 확인에서 뺍니다" in caplog.text
    assert "다시 받습니다" not in caplog.text


@pytest.mark.parametrize("content, expected", [("{", "응답 원본을 읽지 못해 다시 받습니다"),
                                               (json.dumps({"body": {"no_status": True}}), "응답 원본에 status 가 없어 다시 받습니다")])
def test_load_raw_status_default_warning_for_by_url_is_unchanged(tmp_path, caplog, content, expected):
    path = _write_broken_raw(tmp_path, ID1, content)
    assert sf.load_raw_status(path) is None
    assert expected in caplog.text


# ================================================================== 자기 답글 (폴백 수집기만 켜는 include_self_replies)
# 일일 배치 폴백(tweet_collector)은 쿠키 경로의 프로필 타임라인처럼 스레드 이어 쓰기(자기 글에 단 답글)를 넣는다.
# by-profile 은 이 인자를 넘기지 않으므로 "답글 제외 = 자기 답글도 제외" 기본값과 --include-replies 의 뜻이 그대로다.
# replying_to 의 실제 모양(2026-12-19 저장 응답): {"profile_url", "screen_name", "status", "url"} (screen_name·status 는 문자열)

def replying_to_status(post_id, replying_to, user=USER, **kw):
    """replying_to 를 그대로 넣은 답글 (계정 이름이 없거나 형이 이상한 경우를 만들 때 씀)"""
    return make_status(post_id=post_id, user=user, text=f"返信です。番号{post_id[-6:]}", replying_to=replying_to, **kw)


SELF_REPLY_UNKNOWN_NAMES = [
    {"status": "1", "url": "https://x.com/i/status/1", "profile_url": "https://x.com/i"},   # screen_name 없음
    {"screen_name": None, "status": "1"},
    {"screen_name": 123, "status": "1"},
    {"screen_name": [USER], "status": "1"},
    {"screen_name": {"name": USER}, "status": "1"},
    {"screen_name": "", "status": "1"},
    {"screen_name": f" {USER} ", "status": "1"},                                          # 앞뒤 공백은 같은 이름으로 보지 않음
]


def self_reply_mix():
    """
    기간 안의 글: 본인 글 1, 다른 계정에 단 답글 1, 자기 답글 2(같은 표기·대소문자 다름),
    계정 이름을 알 수 없는 답글 7, 다른 계정이 이 계정 글에 단 답글 1
    """
    return [
        own_post(P(12, 5, 10)),
        reply_post(P(12, 5, 11), to_user="other_user"),
        reply_post(P(12, 5, 12), to_user=USER),
        reply_post(P(12, 5, 13), to_user="SAMPLE_User"),
        *[replying_to_status(P(12, 4, 1, seq=seq), dict(value)) for seq, value in enumerate(SELF_REPLY_UNKNOWN_NAMES)],
        reply_post(P(12, 5, 20), to_user=USER, user="other_user"),
    ]


def test_is_self_reply_requires_own_author_reply_marker_and_same_screen_name():
    assert sf.is_self_reply(reply_post(ID1, to_user=USER), USER) is True
    assert sf.is_self_reply(reply_post(ID1, to_user="Sample_USER"), USER) is True              # 대소문자 무시
    assert sf.is_self_reply(reply_post(ID1, to_user="SAMPLE_user", user="Sample_User"), USER) is True
    assert sf.is_self_reply(reply_post(ID1, to_user="other_user"), USER) is False
    assert sf.is_self_reply(own_post(ID1), USER) is False
    assert sf.is_self_reply(reply_post(ID1, to_user=USER, user="other_user"), USER) is False   # 작성자가 다른 계정
    self_repost = repost_entry(ID1, author=USER)
    self_repost["replying_to"] = {"screen_name": USER, "status": "1"}
    assert sf.is_self_reply(self_repost, USER) is False                                       # 리포스트는 답글이 아님
    for value in SELF_REPLY_UNKNOWN_NAMES:
        assert sf.is_self_reply(replying_to_status(ID1, dict(value)), USER) is False, value
    # lower() 로는 같아지지만 계정 이름 형식이 아닌 글자(켈빈 기호 U+212A)는 자기 답글로 보지 않는다
    assert "\u212aanji_user".lower() == "kanji_user"
    assert sf.is_self_reply(reply_post(ID1, to_user="kanji_user", user="kanji_user"), "kanji_user") is True
    assert sf.is_self_reply(reply_post(ID1, to_user="\u212aanji_user", user="kanji_user"), "kanji_user") is False
    # replying_to 자체가 비어 있지 않은 dict 가 아니면 답글이 아니다 (classify_status 와 같은 _has_marker 기준, 지금 동작)
    for value in (None, {}, USER, [USER], 1, True):
        assert sf.is_self_reply(make_status(ID1, replying_to=value), USER) is False, value


def test_select_include_self_replies_keeps_only_replies_to_self():
    selection = sf.select_posts(self_reply_mix(), USER, DAY_START, DAY_END, include_self_replies=True)
    assert [p["id"] for p in selection.posts] == [P(12, 5, 13), P(12, 5, 12), P(12, 5, 10)]
    assert selection.self_reply_ids == {P(12, 5, 12), P(12, 5, 13)}
    counts = selection.counts
    assert (counts["statuses"], counts["own"], counts["written"], counts["reply"], counts["other_author"]) == (
        12, 3, 3, 8, 1)
    assert set(counts) == set(sf.SELECTION_COUNT_KEYS)        # 세는 키는 늘지 않는다 (자기 답글은 own·written 의 일부)
    assert selection.check_failed == [] and selection.blocked_ymds == set() and selection.unknown_time is False


def test_select_self_replies_are_excluded_by_default_like_before():
    default = sf.select_posts(self_reply_mix(), USER, DAY_START, DAY_END)
    assert [p["id"] for p in default.posts] == [P(12, 5, 10)]
    assert (default.counts["reply"], default.counts["own"], default.counts["written"]) == (10, 1, 1)
    assert default.self_reply_ids == set()
    assert set(default.counts) == set(sf.SELECTION_COUNT_KEYS)
    explicit = sf.select_posts(self_reply_mix(), USER, DAY_START, DAY_END, include_self_replies=False)
    assert explicit.posts == default.posts and explicit.counts == default.counts


def test_select_include_replies_keeps_all_replies_regardless_of_include_self_replies():
    expected = sorted([P(12, 5, 10), P(12, 5, 11), P(12, 5, 12), P(12, 5, 13)]
                      + [P(12, 4, 1, seq=seq) for seq in range(len(SELF_REPLY_UNKNOWN_NAMES))], key=int, reverse=True)
    for include_self_replies in (False, True):
        selection = sf.select_posts(self_reply_mix(), USER, DAY_START, DAY_END, include_replies=True,
                                    include_self_replies=include_self_replies)
        assert [p["id"] for p in selection.posts] == expected
        assert (selection.counts["reply"], selection.counts["own"], selection.counts["other_author"]) == (0, 11, 1)
        assert selection.self_reply_ids == set()


def test_select_include_self_replies_is_keyword_only():
    with pytest.raises(TypeError):
        sf.select_posts(self_reply_mix(), USER, DAY_START, DAY_END, False, True)


def test_select_self_reply_keeps_duplicate_rule_range_and_sort_order():
    """자기 답글도 같은 글 id 는 한 번만 쓰고, 기간 밖이면 빼며, 작성 시각 늦은 순(같으면 id 큰 순)으로 정렬한다."""
    thread_head = own_post(P(12, 5, 10))
    thread_next = reply_post(P(12, 5, 10, 0, 1), to_user=USER)          # 1초 뒤 스레드 이어 쓰기
    same_second = reply_post(P(12, 5, 10, 0, 1, seq=1), to_user=USER)    # 같은 초, id 가 더 큼
    outside = reply_post(P(12, 9, 0, 0, 0), to_user=USER)                # 기간 끝(12-09 00:00Z)은 기간 밖
    statuses = [outside, thread_head, thread_next, same_second, copy_status(thread_next)]
    selection = sf.select_posts(statuses, USER, DAY_START, DAY_END, include_self_replies=True)
    assert [p["id"] for p in selection.posts] == [P(12, 5, 10, 0, 1, seq=1), P(12, 5, 10, 0, 1), P(12, 5, 10)]
    assert selection.counts["duplicate"] == 1 and selection.counts["duplicate_conflict"] == 0
    assert selection.counts["out_of_range"] == 1
    assert selection.self_reply_ids == {P(12, 5, 10, 0, 1), P(12, 5, 10, 0, 1, seq=1)}   # 기간 밖 자기 답글은 넣지 않음


def self_reply_profile_statuses():
    """표준 목록 p1 에 자기 답글(12-08 09:00 글의 1초 뒤 스레드 이어 쓰기)을 더한다"""
    s = standard_statuses()
    s["p1"].insert(2, reply_post(P(12, 8, 9, 0, 1), to_user=USER))
    return s


def test_profile_excludes_self_replies_by_default_like_before(tmp_path):
    out = tmp_path / "out"
    summary = run_profile(out, FakeProfileClient(standard_pages(self_reply_profile_statuses())))
    assert summary.exit_code == 0
    assert [p["id"] for p in read_posts(out, "20261208")] == [P(12, 8, 9)]
    totals = summary.report["totals"]
    assert (totals["statuses"], totals["written"], totals["reply"]) == (16, 7, 3)
    assert set(totals) == set(sf.SELECTION_COUNT_KEYS) | {"lang_counts", "lang_unexpected"}


def test_profile_include_replies_keeps_self_reply_and_reply_to_other_account(tmp_path, fixed_today):
    out = tmp_path / "out"
    client = FakeProfileClient(standard_pages(self_reply_profile_statuses()))
    assert sf.main(profile_args(out, "--execute", "--include-replies"), client=client) == 0
    assert [p["id"] for p in read_posts(out, "20261208")] == [P(12, 8, 9, 0, 1), P(12, 8, 9), P(12, 8, 8)]
    assert [p["id"] for p in read_posts(out, "20261206")] == [P(12, 6, 9)]     # 다른 계정 글에 단 답글
    report = json.loads(next((out / "reports").glob("*_by-profile.json")).read_text(encoding="utf-8"))
    assert report["include_replies"] is True
    assert (report["totals"]["written"], report["totals"]["reply"]) == (10, 0)


# ================================================================== 독립 검증에서 더한 테스트 (단계 D, 자기 답글)
# 무작위로 섞은 목록(시드 고정)에서 include_self_replies 를 켠 결과와 끈 결과의 관계를 확인한다. 글 본문은 지어낸 글이다.

import random as _random  # noqa: E402

_SELF_REPLY_NAMES = [USER, "SAMPLE_USER", "Sample_User", "other_user", "", " sample_user", "sample_user ",
                     "\u212aample_user", None, 123]


def _random_status(rng, index):
    """기간 안팎·종류·형식 오류를 섞은 글 하나 (id 는 시각에 맞추되 일부는 어긋나게)"""
    day = rng.choice([1, 2, 5, 8, 9])
    post_id = P(12, day, rng.randrange(24), rng.randrange(60), rng.randrange(60), seq=rng.randrange(4))
    kind = rng.choice(["own", "own", "self", "self", "reply_other", "reply_unknown", "repost", "other",
                       "self_mismatch", "self_no_text", "self_bad_id"])
    to_user = rng.choice(_SELF_REPLY_NAMES)
    if kind == "own":
        status = own_post(post_id)
    elif kind == "self":
        status = reply_post(post_id, to_user=rng.choice([USER, "SAMPLE_USER", "Sample_User"]))
    elif kind == "reply_other":
        status = reply_post(post_id, to_user="other_user")
    elif kind == "reply_unknown":
        status = reply_post(post_id)
        status["replying_to"] = {"screen_name": to_user, "status": "1"}
    elif kind == "repost":
        status = repost_entry(post_id, author=rng.choice([USER, "other_user"]))
        if rng.random() < 0.5:
            status["replying_to"] = {"screen_name": USER, "status": "1"}
    elif kind == "other":
        status = reply_post(post_id, to_user=USER, user="other_user") if rng.random() < 0.5 else other_post(post_id)
    elif kind == "self_mismatch":
        status = reply_post(post_id, to_user=USER)
        status["created_timestamp"] += rng.choice([30, -30, 3600])
    elif kind == "self_no_text":
        status = reply_post(post_id, to_user=USER)
        status["raw_text"] = {"text": "", "display_text_range": [0, 0], "facets": []}
        status["text"] = ""
    else:
        status = reply_post(post_id, to_user=USER)
        status["id"] = rng.choice(["abc", None, "", -1])
    if rng.random() < 0.1 and index > 0:
        return "duplicate"
    return status


def _random_statuses(seed, n=40):
    rng = _random.Random(seed)
    statuses = []
    for index in range(n):
        status = _random_status(rng, index)
        if status == "duplicate":
            source = copy_status(rng.choice([s for s in statuses if isinstance(s, dict)]))
            if rng.random() < 0.3:
                source["raw_text"] = {"text": "別の版の本文です。", "display_text_range": [0, 9], "facets": []}
            status = source
        statuses.append(status)
    return statuses


@pytest.mark.parametrize("seed", range(60))
def test_select_include_self_replies_only_adds_self_replies(seed):
    """
    켠 결과 = 끈 결과 + 자기 답글: 끈 결과의 글은 모두 켠 결과에 같은 내용으로 있고, 더해진 글은 모두 self_reply_ids 에 있으며
    자기 답글로 분류되는 글이다. 리포스트·다른 계정·중복 건수는 같고, 답글 건수가 준 만큼 own 이 는다.
    """
    statuses = _random_statuses(seed)
    off = sf.select_posts(statuses, USER, DAY_START, DAY_END)
    off_explicit = sf.select_posts(statuses, USER, DAY_START, DAY_END, include_self_replies=False)
    on = sf.select_posts(statuses, USER, DAY_START, DAY_END, include_self_replies=True)

    assert off_explicit.posts == off.posts and off_explicit.counts == off.counts
    assert off.self_reply_ids == set() and off_explicit.self_reply_ids == set()
    on_by_id = {p["id"]: p for p in on.posts}
    assert all(on_by_id.get(p["id"]) == p for p in off.posts)
    added = set(on_by_id) - {p["id"] for p in off.posts}
    assert added == on.self_reply_ids
    status_by_id = {}
    for status in statuses:
        if isinstance(status, dict) and sf._normalize_post_id(status.get("id")) is not None:
            status_by_id.setdefault(sf._normalize_post_id(status.get("id")), status)
    assert all(sf.is_self_reply(status_by_id[post_id], USER) for post_id in added)
    for key in ("statuses", "repost", "other_author", "duplicate", "duplicate_conflict"):
        assert on.counts[key] == off.counts[key], key
    assert on.counts["own"] - off.counts["own"] == off.counts["reply"] - on.counts["reply"]
    assert [p["id"] for p in on.posts] == [p["id"] for p in sorted(on.posts, key=sf._sort_key, reverse=True)]
    # 켠 결과의 검사 실패·차단 일자는 끈 결과를 포함한다 (자기 답글은 검사를 거친다)
    assert {item["post_id"] for item in off.check_failed} <= {item["post_id"] for item in on.check_failed}
    assert off.blocked_ymds <= on.blocked_ymds


def test_select_self_reply_check_failures_are_reported_not_written():
    """자기 답글도 시각 불일치·id 형식 오류·본문 없음 검사를 거친다 (쓰지 않고 self_reply_ids 에도 넣지 않음)."""
    mismatch = reply_post(P(12, 5, 10), to_user=USER)
    mismatch["created_timestamp"] += 30
    bad_id = reply_post(P(12, 5, 11), to_user=USER)
    bad_id["id"] = "not-a-number"
    no_text = reply_post(P(12, 5, 12), to_user=USER)
    no_text["raw_text"] = {"text": "", "display_text_range": [0, 0], "facets": []}
    good = reply_post(P(12, 5, 13), to_user=USER)

    on = sf.select_posts([mismatch, bad_id, no_text, good], USER, DAY_START, DAY_END, include_self_replies=True)
    off = sf.select_posts([mismatch, bad_id, no_text, good], USER, DAY_START, DAY_END)

    assert [p["id"] for p in on.posts] == [P(12, 5, 13)]
    assert on.self_reply_ids == {P(12, 5, 13)}
    assert sorted(r for item in on.check_failed for r in item["reasons"]) == ["invalid_id", "time_mismatch"]
    assert on.counts["no_text"] == 1 and on.blocked_ymds == {"20261205"}
    assert off.posts == [] and off.check_failed == [] and off.blocked_ymds == set() and off.counts["reply"] == 4


def test_by_profile_call_sites_do_not_pass_include_self_replies():
    """by-profile(run_profile 등)의 select_posts 호출은 include_self_replies 를 넘기지 않는다 (기본값 False 그대로)."""
    import inspect
    source = inspect.getsource(sf)
    calls = [line.strip() for line in source.splitlines() if "select_posts(" in line and "def select_posts" not in line
             and not line.strip().startswith("#")]
    code_calls = [line for line in calls if line.startswith("selection = select_posts(")]
    assert len(code_calls) == 2
    assert all("include_self_replies" not in line for line in code_calls)


@pytest.mark.parametrize("user, value", [("12345", 12345), ("None", None), ("True", True), ("1", 1.0)])
def test_self_reply_non_string_screen_name_is_not_self_even_if_its_text_form_equals_user(user, value):
    """replying_to.screen_name 이 문자열이 아니면 str() 로 바꾼 글자가 계정 이름과 같아도 자기 답글이 아니다 (형이 이상한 값은 뺀다)."""
    status = make_status(post_id=P(12, 5, 10), user=user, text="返信です。",
                         replying_to={"screen_name": value, "status": "1"})
    assert sf.classify_status(status, user) == sf.KIND_REPLY
    assert sf.is_self_reply(status, user) is False
    selection = sf.select_posts([status], user, DAY_START, DAY_END, include_self_replies=True)
    assert selection.posts == [] and selection.self_reply_ids == set() and selection.counts["reply"] == 1
    # 같은 이름을 문자열로 주면 자기 답글이다 (위 결과가 계정 이름 형식 때문이 아님을 확인)
    status["replying_to"]["screen_name"] = str(value) if not isinstance(value, float) else "1"
    assert sf.is_self_reply(status, user) is True
