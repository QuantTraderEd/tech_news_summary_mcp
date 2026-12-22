import os
import sys
import site
import json
import logging
import datetime as dt

import pytest
from unittest.mock import MagicMock

src_path = os.path.dirname(__file__)
pjt_home_path = os.path.abspath(os.path.join(src_path, os.pardir))
site.addsitedir(pjt_home_path)

from src.services import tweet_summarizer
from src.services import tweet_source_fetch as tsf
from src.services import tweet_summary_backfill as tsb
from src.services import tweet_scrapper_history as tsh
from src.services import tweet_image_url_backfill as tib
from src.services import tweet_url_summarizer as tus
from src.services.gemini_config import GeminiConfigError

TWITTER_EPOCH_MS = 1288834974657
API_ERR = tweet_summarizer.API_ERROR_TEXT

EN_LONG = "Semiconductor memory demand from AI data centers keeps accelerating across hyperscalers. " * 4
JA_LONG = "AIデータセンター向けの半導体メモリ需要が主要クラウド各社で急拡大しており、供給逼迫が続いています。" * 6
KO_LONG = "인공지능 데이터센터용 메모리 반도체 수요가 올해도 빠르게 늘어나고 있습니다. " * 7
EN_SHORT = "HBM4 mass production starts next quarter."
KO_SHORT = "차세대 메모리 양산이 다음 분기에 시작됩니다."
TINY_TEXT = "Hi!"


# ============================================================
# 테스트 도우미
# ============================================================

def id_for(when: dt.datetime, seq: int = 0) -> str:
    ms = int(when.timestamp() * 1000)
    return str(((ms - TWITTER_EPOCH_MS) << 22) + seq)


def ts_of(post_id: str) -> int:
    return ((int(post_id) >> 22) + TWITTER_EPOCH_MS) // 1000


T1 = dt.datetime(2026, 12, 10, 9, 30, 15, tzinfo=dt.timezone.utc)
T2 = dt.datetime(2026, 12, 10, 14, 15, 0, tzinfo=dt.timezone.utc)
ID1 = id_for(T1)
ID2 = id_for(T2)
YMD1 = "20261210"
USER_KNOWN = "semi_journal_jp"
USER_EXTRA = "ext_analyst"


def make_photo(key: str, ext: str = "jpg") -> dict:
    return {
        "type": "photo",
        "id": "1",
        "url": f"https://pbs.twimg.com/media/{key}.{ext}?name=orig",
        "width": 100,
        "height": 100,
    }


def make_video() -> dict:
    return {
        "type": "video",
        "id": "2",
        "url": "https://video.twimg.com/ext_tw_video/2/vid/a.mp4",
        "thumbnail_url": "https://pbs.twimg.com/ext_tw_video_thumb/2/pu/img/thumb.jpg",
    }


def make_status(
    post_id: str = ID1,
    user: str = USER_KNOWN,
    text: str = EN_LONG,
    lang: str = "en",
    photos=(),
    videos=(),
    ts: int = None,
    replying_to=None,
    quote=None,
    article=None,
    is_note_tweet: bool = False,
) -> dict:
    all_media = list(photos) + list(videos)
    media = None
    if all_media:
        media = {"all": all_media}
        if photos:
            media["photos"] = list(photos)
        if videos:
            media["videos"] = list(videos)
    return {
        "type": "status",
        "url": f"https://x.com/{user}/status/{post_id}",
        "id": str(post_id),
        "text": text,
        "raw_text": {"text": text, "display_text_range": [0, len(text)], "facets": []},
        "author": {"screen_name": user, "id": "999", "name": "Test Author"},
        "created_at": "Thu Dec 10 09:30:15 +0000 2026",
        "created_timestamp": ts_of(post_id) if ts is None else ts,
        "is_note_tweet": is_note_tweet,
        "lang": lang,
        "replying_to": replying_to,
        "media": media,
        "quote": quote,
        "article": article,
        "reposted_by": None,
    }


def ok_fetch(status: dict) -> tsf.FetchResult:
    return tsf.FetchResult(
        kind=tsf.FETCH_OK,
        http_status=200,
        body={"code": 200, "status": status, "thread": None, "author": status["author"]},
    )


def not_found_fetch(code: int = 404) -> tsf.FetchResult:
    return tsf.FetchResult(kind=tsf.FETCH_NOT_FOUND, http_status=code, detail=f"HTTP {code}")


def error_fetch(detail: str = "HTTP 500", code: int = 500) -> tsf.FetchResult:
    return tsf.FetchResult(kind=tsf.FETCH_ERROR, http_status=code, detail=detail)


class FakeFxClient:
    """FxStatusClient 대역"""

    def __init__(self, responses=None):
        self.responses = {k: list(v) for k, v in (responses or {}).items()}
        self.calls = []
        self.request_count = 0

    def fetch(self, post_id: str) -> tsf.FetchResult:
        self.calls.append(post_id)
        self.request_count += 1
        queue = self.responses.get(post_id)
        if not queue:
            raise AssertionError(f"예상하지 않은 FxTwitter 요청: {post_id}")
        return queue.pop(0) if len(queue) > 1 else queue[0]


class FakeGemini:
    """tweet_summarizer.call_gemini_api 대역"""

    def __init__(self, handler=None):
        self.prompts = []
        self.options = []
        self.handler = handler

    def __call__(self, prompt, **options):
        self.prompts.append(prompt)
        self.options.append(options)
        n = len(self.prompts)
        if self.handler is not None:
            return self.handler(n, prompt, options)
        if "제목" in prompt or "title" in prompt.lower():
            return f"테스트 제목 {n}"
        if "3줄" in prompt or "요약" in prompt or "summarize" in prompt.lower():
            return "- 첫 번째 핵심 요약입니다.\n- 두 번째 핵심 요약입니다.\n- 세 번째 핵심 요약입니다."
        return f"테스트 한국어 번역 결과 {n}입니다."


@pytest.fixture(autouse=True)
def reset_gemini_cooldown():
    tweet_summarizer._gemini_blocked_until = 0.0
    yield
    tweet_summarizer._gemini_blocked_until = 0.0


# ============================================================
# 1. 임포트 무부작용 및 URL 파싱·인자 검증
# ============================================================

def test_import_has_no_gemini_client_side_effect():
    assert tus.tweet_summarizer.client is None


@pytest.mark.parametrize(
    "raw_url, expected_user, expected_id, expected_norm",
    [
        (
            f"https://x.com/semi_journal_jp/status/{ID1}",
            "semi_journal_jp",
            ID1,
            f"https://x.com/semi_journal_jp/status/{ID1}",
        ),
        (
            f"https://twitter.com/semi_journal_jp/status/{ID1}?s=20&t=abc",
            "semi_journal_jp",
            ID1,
            f"https://x.com/semi_journal_jp/status/{ID1}",
        ),
        (
            f"https://mobile.twitter.com/Semi_User/status/{ID1}/#top",
            "Semi_User",
            ID1,
            f"https://x.com/Semi_User/status/{ID1}",
        ),
        (
            f"https://www.x.com/semi_journal_jp/status/{ID1}/photo/1",
            "semi_journal_jp",
            ID1,
            f"https://x.com/semi_journal_jp/status/{ID1}",
        ),
        (
            f"https://x.com/semi_journal_jp/status/{ID1}/video/2?s=46",
            "semi_journal_jp",
            ID1,
            f"https://x.com/semi_journal_jp/status/{ID1}",
        ),
        (
            f"https://x.com/i/web/status/{ID1}",
            None,
            ID1,
            f"https://x.com/i/status/{ID1}",
        ),
        (
            f"https://twitter.com/i/status/{ID1}/photo/1?s=20",
            None,
            ID1,
            f"https://x.com/i/status/{ID1}",
        ),
    ],
)
def test_parse_tweet_url_valid(raw_url, expected_user, expected_id, expected_norm):
    parsed = tus.parse_tweet_url(raw_url)
    assert parsed.expected_user == expected_user
    assert parsed.post_id == expected_id
    assert parsed.normalized_url == expected_norm
    assert parsed.estimated_ymd == YMD1


@pytest.mark.parametrize(
    "bad_url",
    [
        "",
        "   ",
        "https://x.com/semi_journal_jp",
        "https://example.com/user/status/12345",
        "https://x.com/user/status/not_a_number",
        f"https://x.com/user/status/{ID1}/photo/abc",
        f"https://x.com/user/status/{ID1}/extra",
        f"https://x.com/i/web/status/abc",
    ],
)
def test_parse_tweet_url_invalid(bad_url):
    with pytest.raises(ValueError):
        tus.parse_tweet_url(bad_url)


def test_load_input_urls_dedup_and_conflict(tmp_path):
    urls_file = tmp_path / "urls.txt"
    urls_file.write_text(
        f"# 주석\n\nhttps://x.com/i/web/status/{ID1}\n"
        f"https://twitter.com/semi_journal_jp/status/{ID1}?s=20\n"
        f"https://x.com/semi_journal_jp/status/{ID2}\n",
        encoding="utf-8",
    )
    parsed, dupes = tus.load_input_urls([], str(urls_file))
    assert dupes == 1
    assert [p.post_id for p in parsed] == [ID1, ID2]
    assert parsed[0].expected_user == "semi_journal_jp"

    # 같은 post_id 에 다른 계정 충돌 -> ValueError
    with pytest.raises(ValueError, match="서로 다른 계정"):
        tus.load_input_urls(
            [f"https://x.com/alice/status/{ID1}", f"https://x.com/bob/status/{ID1}"]
        )


def test_cli_validation_errors(tmp_path):
    # URL 미입력 -> 종료 코드 2
    with pytest.raises(SystemExit) as exc:
        tus.main(["--local-only", "--work-dir", str(tmp_path)])
    assert exc.value.code == 2

    # 잘못된 URL -> 종료 코드 2
    with pytest.raises(SystemExit) as exc:
        tus.main(["--local-only", "--work-dir", str(tmp_path), "https://example.com/bad"])
    assert exc.value.code == 2

    # 상호 배타 모드 동시 지정 -> 종료 코드 2
    with pytest.raises(SystemExit) as exc:
        tus.main(["--dry-run", "--local-only", f"https://x.com/a/status/{ID1}"])
    assert exc.value.code == 2

    with pytest.raises(SystemExit) as exc:
        tus.main(["--local-only", "--execute", f"https://x.com/a/status/{ID1}"])
    assert exc.value.code == 2

    # delay-min 하한 위반 -> 종료 코드 2
    with pytest.raises(SystemExit) as exc:
        tus.main(["--local-only", "--work-dir", str(tmp_path), "--delay-min", "1.0", f"https://x.com/a/status/{ID1}"])
    assert exc.value.code == 2


@pytest.mark.parametrize(
    "forbidden_rel",
    [
        "data",
        os.path.join("data", "tweet_history"),
        os.path.join("data", "tweet_history", "sub"),
        os.path.join("data", "backfill_summary"),
        os.path.join("data", "backfill_summary", "sub"),
        os.path.join("data", "backfill_image_urls"),
        os.path.join("data", "backfill_image_urls", "sub"),
    ],
)
def test_validate_work_dir_rejects_forbidden_paths(forbidden_rel):
    forbidden_path = os.path.join(pjt_home_path, forbidden_rel)
    with pytest.raises(ValueError):
        tus.validate_work_dir(forbidden_path)
    with pytest.raises(SystemExit) as exc:
        tus.main(["--local-only", "--work-dir", forbidden_path, f"https://x.com/a/status/{ID1}"])
    assert exc.value.code == 2


def test_validate_work_dir_allows_safe_paths(tmp_path):
    assert tus.validate_work_dir(str(tmp_path)) == os.path.abspath(str(tmp_path))
    # 형제 폴더 이름은 허용
    sibling = os.path.join(pjt_home_path, "data", "tweet_one_shot")
    assert tus.validate_work_dir(sibling) == os.path.abspath(sibling)


# ============================================================
# 2. 비로그인 수집·캐시·응답 검증
# ============================================================

def test_fetch_tweet_cache_and_refetch(tmp_path):
    status = make_status(post_id=ID1, user=USER_KNOWN, text=EN_LONG, photos=[make_photo("ImgKey1", "png")])
    client = FakeFxClient({ID1: [ok_fetch(status)]})
    parsed = tus.parse_tweet_url(f"https://x.com/{USER_KNOWN}/status/{ID1}/photo/1")

    # 1회차: FxTwitter 요청 및 raw 캐시 저장
    out1 = tus.fetch_tweet(parsed, str(tmp_path), client)
    assert out1.ok
    assert out1.source == tsf.SOURCE_REQUEST
    assert out1.requested_network is True
    assert client.calls == [ID1]
    assert out1.post["image_urls"] == ["https://pbs.twimg.com/media/ImgKey1?format=png&name=large"]
    assert os.path.exists(tsf.raw_path(str(tmp_path), ID1))

    # 2회차: 캐시 히트 (FxTwitter 0회)
    out2 = tus.fetch_tweet(parsed, str(tmp_path), client, refetch=False)
    assert out2.ok
    assert out2.source == tsf.SOURCE_CACHE
    assert out2.requested_network is False
    assert client.calls == [ID1]
    assert out2.post == out1.post

    # 3회차: --refetch -> 재요청
    out3 = tus.fetch_tweet(parsed, str(tmp_path), client, refetch=True)
    assert out3.ok
    assert out3.source == tsf.SOURCE_REQUEST
    assert client.calls == [ID1, ID1]


def test_fetch_tweet_i_web_status_resolves_author(tmp_path):
    status = make_status(post_id=ID1, user="ResolvedUser", text=EN_LONG)
    client = FakeFxClient({ID1: [ok_fetch(status)]})
    parsed = tus.parse_tweet_url(f"https://x.com/i/web/status/{ID1}")

    out = tus.fetch_tweet(parsed, str(tmp_path), client)
    assert out.ok
    assert out.user == "ResolvedUser"
    assert out.post["url"] == f"https://x.com/ResolvedUser/status/{ID1}"


def test_fetch_tweet_special_metadata_warnings(tmp_path):
    status = make_status(
        post_id=ID1,
        user=USER_KNOWN,
        text=EN_LONG,
        videos=[make_video()],
        replying_to={"screen_name": "other"},
        quote={"id": "1"},
        article={"title": "Long article"},
    )
    client = FakeFxClient({ID1: [ok_fetch(status)]})
    parsed = tus.parse_tweet_url(f"https://x.com/{USER_KNOWN}/status/{ID1}")

    out = tus.fetch_tweet(parsed, str(tmp_path), client)
    assert out.ok
    assert out.meta["is_reply"] is True
    assert out.meta["has_video"] is True
    assert out.meta["has_quote"] is True
    assert out.meta["has_article"] is True
    assert len(out.warnings) == 4


@pytest.mark.parametrize(
    "fetch_resp, expected_status",
    [
        (not_found_fetch(404), tus.ITEM_NOT_FOUND),
        (not_found_fetch(401), tus.ITEM_NOT_FOUND),
        (error_fetch("HTTP 500", 500), tus.ITEM_FETCH_ERROR),
        (error_fetch("HTTP 302 리디렉트 (따라가지 않음)", 302), tus.ITEM_FETCH_ERROR),
        (ok_fetch(make_status(post_id=ID1, user=USER_KNOWN, text="")), tus.ITEM_CHECK_FAILED),
        (ok_fetch(make_status(post_id=ID1, user=USER_KNOWN, text=EN_LONG, ts=ts_of(ID1) + 120)), tus.ITEM_CHECK_FAILED),
    ],
)
def test_local_only_fetch_failures_skip_gemini(tmp_path, monkeypatch, fetch_resp, expected_status):
    gemini = FakeGemini()
    monkeypatch.setattr(tweet_summarizer, "call_gemini_api", gemini)
    client = FakeFxClient({ID1: [fetch_resp]})

    code = tus.main(
        ["--local-only", "--work-dir", str(tmp_path), "--format", "json", f"https://x.com/{USER_KNOWN}/status/{ID1}"],
        client=client,
    )
    assert code == 1
    assert gemini.prompts == []


# ============================================================
# 3. 번역·요약 (일일 배치와 동일한 길이·언어 기준 및 quality/daily 모드)
# ============================================================

@pytest.mark.parametrize(
    "text, expected_calls, expected_keys, expected_trans_empty",
    [
        (EN_LONG, 3, {"translated_text", "title", "summary"}, False),
        (KO_LONG, 2, {"translated_text", "title", "summary"}, True),
        (EN_SHORT, 1, {"translated_text"}, False),
        (KO_SHORT, 0, {"translated_text"}, True),
        (TINY_TEXT, 0, set(), False),
    ],
)
def test_summarize_tweet_daily_length_and_language_rules(
    monkeypatch, text, expected_calls, expected_keys, expected_trans_empty
):
    gemini = FakeGemini()
    monkeypatch.setattr(tweet_summarizer, "call_gemini_api", gemini)
    post = {
        "url": f"https://x.com/{USER_KNOWN}/status/{ID1}",
        "id": ID1,
        "created_at": "2026-12-10T09:30:15.000Z",
        "text": text,
        "image_urls": [],
    }
    outcome = tus.summarize_tweet(post, mode=tus.SUMMARIZE_MODE_DAILY)
    assert outcome.ok
    assert outcome.gemini_calls == expected_calls
    assert outcome.model == tweet_summarizer.GEMINI_MODEL
    assert outcome.thinking_level is None
    for opt in gemini.options:
        assert opt == {}
    summary_keys = set(outcome.post.keys()) - set(post.keys())
    assert summary_keys == expected_keys
    if expected_trans_empty:
        assert outcome.post["translated_text"] == ""


def test_summarize_tweet_quality_mode_uses_helium_and_retries(monkeypatch):
    calls = {"count": 0}

    def flaky_handler(n, prompt, options):
        calls["count"] += 1
        assert options["model"] == tsb.SUMMARIZE_MODEL
        assert options["thinking_level"] == tsb.SUMMARIZE_THINKING_LEVEL
        if "제목" in prompt or "title" in prompt.lower():
            return "반도체 메모리 수요 급증"
        if "3줄" in prompt or "요약" in prompt or "summarize" in prompt.lower():
            return "- 반도체 수요가 급증했습니다.\n- 메모리 공급이 부족합니다.\n- 클라우드 투자가 늘고 있습니다."
        # 첫 번역 시도는 일본어 가나가 남도록 반환 -> 2번째 시도에서 정상 한국어 반환
        if calls["count"] == 1:
            return "データセンター向けの半導体メモリ需要が急拡大しています。"
        return "AI 데이터센터용 반도체 메모리 수요가 주요 클라우드 업체에서 급증하고 있습니다."

    gemini = FakeGemini(handler=flaky_handler)
    monkeypatch.setattr(tweet_summarizer, "call_gemini_api", gemini)
    post = {
        "url": f"https://x.com/{USER_KNOWN}/status/{ID1}",
        "id": ID1,
        "created_at": "2026-12-10T09:30:15.000Z",
        "text": JA_LONG,
        "image_urls": [],
    }
    outcome = tus.summarize_tweet(post, mode=tus.SUMMARIZE_MODE_QUALITY)
    assert outcome.ok
    assert outcome.model == tsb.SUMMARIZE_MODEL
    assert outcome.thinking_level == tsb.SUMMARIZE_THINKING_LEVEL
    assert outcome.attempts == 2
    assert outcome.problems == {}
    assert len(outcome.rejections) == 1


def test_local_only_gemini_config_error_exits_1(tmp_path, monkeypatch):
    def raise_cfg(*args, **kwargs):
        raise GeminiConfigError("config.json 없음")

    monkeypatch.setattr(tweet_summarizer, "call_gemini_api", raise_cfg)
    status = make_status(post_id=ID1, user=USER_KNOWN, text=EN_LONG)
    client = FakeFxClient({ID1: [ok_fetch(status)]})

    code = tus.main(
        ["--local-only", "--work-dir", str(tmp_path), f"https://x.com/{USER_KNOWN}/status/{ID1}"],
        client=client,
    )
    assert code == 1
    assert not os.path.exists(tus.local_agg_path(str(tmp_path), YMD1))


# ============================================================
# 4. 로컬 1차·2차 저장, --local-only GCS 격리, text/json 출력 분리
# ============================================================

def test_local_only_saves_primary_and_agg_and_json_stdout_clean(tmp_path, monkeypatch, capsys):
    gemini = FakeGemini()
    monkeypatch.setattr(tweet_summarizer, "call_gemini_api", gemini)
    status = make_status(post_id=ID1, user=USER_EXTRA, text=EN_LONG, photos=[make_photo("PicA", "jpg")])
    client = FakeFxClient({ID1: [ok_fetch(status)]})

    orig_streams = {
        id(h): h.stream
        for log in tus._managed_loggers()
        for h in log.handlers
        if isinstance(h, logging.StreamHandler) and not isinstance(h, logging.FileHandler)
    }

    code = tus.main(
        [
            "--local-only",
            "--work-dir",
            str(tmp_path),
            "--format",
            "json",
            f"https://x.com/{USER_EXTRA}/status/{ID1}",
        ],
        client=client,
    )
    assert code == 0
    captured = capsys.readouterr()

    # stdout 은 순수 유효 JSON 이어야 함
    payload = json.loads(captured.out)
    assert payload["run_mode"] == "local_only"
    assert payload["exit_code"] == 0
    assert payload["totals"]["succeeded"] == 1
    assert payload["totals"]["fx_requests"] == 1
    assert payload["totals"]["gemini_calls"] == 3
    item = payload["items"][0]
    assert item["user"] == USER_EXTRA
    assert item["is_extra_account"] is True
    assert item["local_files"]["user_posts_action"] == "created"
    assert item["local_files"]["agg_posts_action"] == "created"
    # 진행 로그는 stderr 로 출력됨
    assert "수집 시작" in captured.err

    # 로거 스트림이 원래대로 복원되었는지 확인
    for log in tus._managed_loggers():
        for h in log.handlers:
            if id(h) in orig_streams:
                assert h.stream is orig_streams[id(h)]

    # 로컬 1차·2차 파일 스키마 확인
    primary_file = tsh.local_posts_path(USER_EXTRA, YMD1, str(tmp_path))
    agg_file = tus.local_agg_path(str(tmp_path), YMD1)
    primary_data = json.loads(open(primary_file, encoding="utf-8").read())
    agg_data = json.loads(open(agg_file, encoding="utf-8").read())
    assert list(primary_data.keys()) == ["data"]
    assert len(primary_data["data"]) == 1
    assert list(primary_data["data"][0].keys()) == ["url", "id", "created_at", "text", "image_urls"]
    assert isinstance(agg_data, list) and len(agg_data) == 1
    assert agg_data[0]["title"]
    assert agg_data[0]["summary"]
    assert agg_data[0]["translated_text"]


def test_local_only_text_output_and_on_exists_replace(tmp_path, monkeypatch, capsys):
    gemini = FakeGemini()
    monkeypatch.setattr(tweet_summarizer, "call_gemini_api", gemini)
    status1 = make_status(post_id=ID1, user=USER_KNOWN, text=EN_LONG)
    status2 = make_status(post_id=ID2, user=USER_KNOWN, text=EN_SHORT)
    client = FakeFxClient({ID1: [ok_fetch(status1)], ID2: [ok_fetch(status2)]})

    # 1차 실행: 2건 생성
    code1 = tus.main(
        [
            "--local-only",
            "--work-dir",
            str(tmp_path),
            f"https://x.com/{USER_KNOWN}/status/{ID1}",
            f"https://x.com/{USER_KNOWN}/status/{ID2}",
        ],
        client=client,
    )
    assert code1 == 0
    out1 = capsys.readouterr().out
    assert "LOCAL-ONLY" in out1
    assert "제목:" in out1

    # 2차 실행 (--on-exists replace): 제자리 교체 확인
    code2 = tus.main(
        [
            "--local-only",
            "--on-exists",
            "replace",
            "--work-dir",
            str(tmp_path),
            "--format",
            "json",
            f"https://x.com/{USER_KNOWN}/status/{ID1}",
        ],
        client=client,
    )
    assert code2 == 0
    payload2 = json.loads(capsys.readouterr().out)
    assert payload2["totals"]["cache_hits"] == 1
    assert payload2["totals"]["fx_requests"] == 0
    assert payload2["items"][0]["local_files"]["user_posts_action"] == "replaced"
    assert payload2["items"][0]["local_files"]["agg_posts_action"] == "replaced"

    agg_data = json.loads(open(tus.local_agg_path(str(tmp_path), YMD1), encoding="utf-8").read())
    assert len(agg_data) == 2
    assert agg_data[0]["id"] == ID1
    assert agg_data[1]["id"] == ID2
