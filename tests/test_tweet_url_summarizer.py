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


# ============================================================
# 5. 가짜 GCS 버킷 (실제 UrlSummarizerStore 상속 체인 검증용)
# ============================================================

from google.api_core.exceptions import PreconditionFailed


class FakeBlob:
    def __init__(self, bucket, name: str, data: bytes = None, generation: int = None):
        self.bucket = bucket
        self.name = name
        self._data = data
        self.generation = generation

    def download_as_bytes(self, if_generation_match=None):
        entry = self.bucket._objects.get(self.name)
        if entry is None:
            raise KeyError(f"blob not found: {self.name}")
        data, gen = entry
        if if_generation_match is not None and gen != if_generation_match:
            raise PreconditionFailed("generation mismatch on download")
        return data

    def upload_from_string(self, content, content_type=None, if_generation_match=None):
        self.bucket.write_calls.append((self.name, if_generation_match))
        if self.name in self.bucket.fail_upload_names:
            err = self.bucket.fail_upload_names.pop(self.name)
            raise err
        raw = content if isinstance(content, bytes) else content.encode("utf-8")
        entry = self.bucket._objects.get(self.name)
        if if_generation_match == 0:
            if entry is not None:
                raise PreconditionFailed(f"already exists: {self.name}")
        elif if_generation_match is not None:
            if entry is None or entry[1] != if_generation_match:
                raise PreconditionFailed(f"generation mismatch: {self.name}")
        self.bucket._next_gen += 1
        self.generation = self.bucket._next_gen
        self.bucket._objects[self.name] = (raw, self.generation)


class FakeBucket:
    """google.cloud.storage.Bucket 최소 대역 (if_generation_match·copy_blob 조건 엄격 검증)"""

    def __init__(self, name: str = "fake-bucket"):
        self.name = name
        self._objects = {}          # blob_name -> (bytes, generation)
        self._next_gen = 100
        self.write_calls = []       # (blob_name, if_generation_match)
        self.copy_calls = []        # (src_name, dst_name)
        self.fail_upload_names = {} # blob_name -> Exception (1회성 주입)

    def put_bytes(self, name: str, data: bytes) -> int:
        self._next_gen += 1
        self._objects[name] = (data, self._next_gen)
        return self._next_gen

    def put_json(self, name: str, obj) -> int:
        return self.put_bytes(name, json.dumps(obj, ensure_ascii=False, indent=4).encode("utf-8"))

    def get_bytes(self, name: str):
        entry = self._objects.get(name)
        return entry[0] if entry is not None else None

    def get_json(self, name: str):
        raw = self.get_bytes(name)
        return json.loads(raw.decode("utf-8")) if raw is not None else None

    def get_blob(self, name: str):
        entry = self._objects.get(name)
        if entry is None:
            return None
        return FakeBlob(self, name, entry[0], entry[1])

    def blob(self, name: str):
        entry = self._objects.get(name)
        if entry is None:
            return FakeBlob(self, name, None, None)
        return FakeBlob(self, name, entry[0], entry[1])

    def list_blobs(self, prefix: str = "", match_glob: str = None):
        return [
            FakeBlob(self, name, data, gen)
            for name, (data, gen) in sorted(self._objects.items())
            if name.startswith(prefix)
        ]

    def copy_blob(self, source_blob, destination_bucket, new_name=None,
                  if_generation_match=None, if_source_generation_match=None):
        dst_name = new_name or source_blob.name
        self.copy_calls.append((source_blob.name, dst_name))
        src_entry = self._objects.get(source_blob.name)
        if src_entry is None:
            raise PreconditionFailed("source missing")
        src_data, src_gen = src_entry
        if if_source_generation_match is not None and src_gen != if_source_generation_match:
            raise PreconditionFailed("source generation mismatch")
        if if_generation_match == 0 and dst_name in destination_bucket._objects:
            raise PreconditionFailed("destination already exists")
        destination_bucket.put_bytes(dst_name, src_data)


def make_store(bucket=None):
    b = bucket if bucket is not None else FakeBucket()
    return tus.UrlSummarizerStore(b), b


def sample_existing_post(post_id="100", user=USER_KNOWN, text="Existing post text here."):
    return {
        "url": f"https://x.com/{user}/status/{post_id}",
        "id": str(post_id),
        "created_at": "2026-12-10T01:00:00.000Z",
        "text": text,
        "image_urls": [],
    }


def sample_existing_agg(post_id="100", user=USER_KNOWN, text="Existing post text here."):
    return {
        **sample_existing_post(post_id, user, text),
        "translated_text": "기존 번역입니다.",
    }


# ============================================================
# 6. --dry-run (기본 동작) 테스트
# ============================================================

def test_dry_run_default_makes_zero_external_calls_and_zero_writes(tmp_path, monkeypatch, capsys):
    store, bucket = make_store()
    work_dir = tmp_path / "never_created"

    # FxTwitter·Gemini 호출 시 즉시 실패하게 함
    def fail_gemini(*args, **kwargs):
        raise AssertionError("dry-run 에서 Gemini 를 호출하면 안 됩니다")

    monkeypatch.setattr(tweet_summarizer, "call_gemini_api", fail_gemini)
    # 플래그 생략 -> 기본 --dry-run
    non_batch_utc = dt.datetime(2026, 12, 15, 6, 0, 0, tzinfo=dt.timezone.utc)
    code = tus.main(
        ["--work-dir", str(work_dir), "--format", "json", f"https://x.com/{USER_EXTRA}/status/{ID1}"],
        store=store,
        now_fn=lambda: non_batch_utc,
    )
    assert code == 0
    assert not work_dir.exists()
    assert bucket.write_calls == []
    assert bucket.copy_calls == []

    payload = json.loads(capsys.readouterr().out)
    assert payload["run_mode"] == "dry_run"
    assert payload["totals"]["fx_requests"] == 0
    assert payload["totals"]["gemini_calls"] == 0
    item = payload["items"][0]
    assert item["status"] == tus.ITEM_PLANNED
    assert item["is_extra_account"] is True
    assert item["gcs"]["primary_action"] == "create"
    assert item["gcs"]["agg_action"] == "create"
    assert item["dry_run"]["cache_exists"] is False
    assert item["dry_run"]["expected_gemini_calls"] is None


def test_dry_run_with_cache_estimates_gemini_calls_and_checks_existing(tmp_path, capsys):
    store, bucket = make_store()
    # raw 캐시 미리 배치 (EN_LONG -> 예상 3회)
    status = make_status(post_id=ID1, user=USER_KNOWN, text=EN_LONG)
    tsh.write_json_atomic(
        tsf.raw_path(str(tmp_path), ID1),
        {"post_id": ID1, "url": status["url"], "body": {"code": 200, "status": status}},
    )
    # GCS 에는 다른 글 1건 존재 -> append 계획
    bucket.put_json(store.user_posts_name(YMD1, USER_KNOWN), {"data": [sample_existing_post()]})
    bucket.put_json(store.agg_name(YMD1), [sample_existing_agg()])

    non_batch_utc = dt.datetime(2026, 12, 15, 6, 0, 0, tzinfo=dt.timezone.utc)
    code = tus.main(
        ["--dry-run", "--work-dir", str(tmp_path), "--format", "json", f"https://x.com/{USER_KNOWN}/status/{ID1}"],
        store=store,
        now_fn=lambda: non_batch_utc,
    )
    assert code == 0
    item = json.loads(capsys.readouterr().out)["items"][0]
    assert item["dry_run"]["cache_usable"] is True
    assert item["dry_run"]["expected_gemini_calls"] == 3
    assert item["gcs"]["primary_action"] == "append"
    assert item["gcs"]["agg_action"] == "append"
    assert bucket.write_calls == []


def test_dry_run_detects_case_conflict_bad_file_and_batch_window(tmp_path, capsys):
    store, bucket = make_store()
    # 대소문자 충돌 파일
    bucket.put_json(f"{tib.DATA_BASE_PATH}/{YMD1}/Semi_Journal_JP_posts.json", {"data": []})
    code1 = tus.main(
        ["--dry-run", "--work-dir", str(tmp_path), "--format", "json", f"https://x.com/{USER_KNOWN}/status/{ID1}"],
        store=store,
        now_fn=lambda: dt.datetime(2026, 12, 15, 6, 0, 0, tzinfo=dt.timezone.utc),
    )
    assert code1 == 1
    item1 = json.loads(capsys.readouterr().out)["items"][0]
    assert item1["status"] == tus.ITEM_CASE_CONFLICT
    assert item1["gcs"]["case_conflict"] == "Semi_Journal_JP_posts.json"

    # 파손된 누적 파일
    store2, bucket2 = make_store()
    bucket2.put_bytes(store2.agg_name(YMD1), b"{corrupted json")
    code2 = tus.main(
        ["--dry-run", "--work-dir", str(tmp_path), "--format", "json", f"https://x.com/{USER_KNOWN}/status/{ID1}"],
        store=store2,
        now_fn=lambda: dt.datetime(2026, 12, 15, 6, 0, 0, tzinfo=dt.timezone.utc),
    )
    assert code2 == 1
    assert json.loads(capsys.readouterr().out)["items"][0]["status"] == tus.ITEM_BAD_FILE

    # UTC 오늘 + KST 19:40 배치 시간대 (10:40 UTC) -> 경고 표시, 종료 코드는 0
    store3, _ = make_store()
    batch_now = dt.datetime(2026, 12, 10, 10, 40, 0, tzinfo=dt.timezone.utc)
    code3 = tus.main(
        ["--dry-run", "--work-dir", str(tmp_path), "--format", "json", f"https://x.com/{USER_KNOWN}/status/{ID1}"],
        store=store3,
        now_fn=lambda: batch_now,
    )
    assert code3 == 0
    item3 = json.loads(capsys.readouterr().out)["items"][0]
    assert item3["dry_run"]["in_batch_window"] is True
    assert item3["dry_run"]["batch_window"] == "19:40"


def test_dry_run_i_web_status_without_cache(tmp_path, capsys):
    store, bucket = make_store()
    bucket.put_json(store.agg_name(YMD1), [sample_existing_agg(post_id=ID1, user=USER_KNOWN)])

    code = tus.main(
        ["--dry-run", "--work-dir", str(tmp_path), "--format", "json", f"https://x.com/i/web/status/{ID1}"],
        store=store,
        now_fn=lambda: dt.datetime(2026, 12, 15, 6, 0, 0, tzinfo=dt.timezone.utc),
    )
    assert code == 0
    item = json.loads(capsys.readouterr().out)["items"][0]
    assert item["gcs"]["primary_action"] == "pending_user_resolution"
    assert item["gcs"]["agg_action"] == "skip_exists"
    assert item["dry_run"]["expected_gemini_calls"] == 0


# ============================================================
# 7. --execute GCS 안전 반영 및 안전장치 6종
# ============================================================

def test_execute_creates_new_date_files_with_gen_0_and_syncs_local(tmp_path, monkeypatch, capsys):
    gemini = FakeGemini()
    monkeypatch.setattr(tweet_summarizer, "call_gemini_api", gemini)
    store, bucket = make_store()
    status = make_status(post_id=ID1, user=USER_KNOWN, text=EN_LONG, photos=[make_photo("NewPic", "jpg")])
    client = FakeFxClient({ID1: [ok_fetch(status)]})
    now = dt.datetime(2026, 12, 15, 6, 0, 0, tzinfo=dt.timezone.utc)

    code = tus.main(
        ["--execute", "--work-dir", str(tmp_path), "--format", "json", f"https://x.com/{USER_KNOWN}/status/{ID1}"],
        client=client,
        store=store,
        now_fn=lambda: now,
    )
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    item = payload["items"][0]
    assert item["status"] == tus.ITEM_OK
    assert item["gcs"]["primary_action"] == "created"
    assert item["gcs"]["agg_action"] == "created"
    assert item["gcs"]["primary_backup"] is None
    assert item["gcs"]["agg_backup"] is None
    # 신규 생성은 generation=0 조건부 쓰기, 백업 없음
    assert bucket.copy_calls == []
    assert bucket.write_calls == [
        (store.user_posts_name(YMD1, USER_KNOWN), 0),
        (store.agg_name(YMD1), 0),
    ]

    # 로컬 파일 바이트 == GCS 업로드 바이트 일치 검증
    local_primary_bytes = open(tsh.local_posts_path(USER_KNOWN, YMD1, str(tmp_path)), "rb").read()
    local_agg_bytes = open(tus.local_agg_path(str(tmp_path), YMD1), "rb").read()
    assert local_primary_bytes == bucket.get_bytes(store.user_posts_name(YMD1, USER_KNOWN))
    assert local_agg_bytes == bucket.get_bytes(store.agg_name(YMD1))

    # 실행 보고서 저장 확인
    assert payload["report_path"] and os.path.exists(payload["report_path"])
    report = json.loads(open(payload["report_path"], encoding="utf-8").read())
    assert report["items"][0]["gcs"]["primary_action"] == "created"
    assert report["items"][0]["gcs"]["agg_action"] == "created"


def test_execute_appends_to_existing_with_backup_and_preserves_first_backup(tmp_path, monkeypatch, capsys):
    gemini = FakeGemini()
    monkeypatch.setattr(tweet_summarizer, "call_gemini_api", gemini)
    store, bucket = make_store()

    existing_p = sample_existing_post("555", USER_KNOWN)
    existing_a = sample_existing_agg("555", USER_KNOWN)
    orig_primary_gen = bucket.put_json(store.user_posts_name(YMD1, USER_KNOWN), {"data": [existing_p]})
    orig_agg_gen = bucket.put_json(store.agg_name(YMD1), [existing_a])
    orig_primary_bytes = bucket.get_bytes(store.user_posts_name(YMD1, USER_KNOWN))
    orig_agg_bytes = bucket.get_bytes(store.agg_name(YMD1))

    status1 = make_status(post_id=ID1, user=USER_KNOWN, text=EN_LONG)
    status2 = make_status(post_id=ID2, user=USER_KNOWN, text=EN_SHORT)
    client = FakeFxClient({ID1: [ok_fetch(status1)], ID2: [ok_fetch(status2)]})
    now = dt.datetime(2026, 12, 15, 6, 0, 0, tzinfo=dt.timezone.utc)

    # 2건 연속 반영 (1건째가 최초 백업 생성, 2건째는 최초 백업 보존)
    code = tus.main(
        [
            "--execute",
            "--work-dir",
            str(tmp_path),
            "--format",
            "json",
            f"https://x.com/{USER_KNOWN}/status/{ID1}",
            f"https://x.com/{USER_KNOWN}/status/{ID2}",
        ],
        client=client,
        store=store,
        now_fn=lambda: now,
    )
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert [i["gcs"]["primary_action"] for i in payload["items"]] == ["appended", "appended"]
    assert [i["gcs"]["agg_action"] for i in payload["items"]] == ["appended", "appended"]

    # 최초 백업 경로 및 내용 불변 검증
    assert bucket.get_bytes(store.user_posts_backup_name(YMD1, USER_KNOWN)) == orig_primary_bytes
    assert bucket.get_bytes(store.backup_name(YMD1)) == orig_agg_bytes
    assert store.backup_name(YMD1) == f"news_data_backup/url_summarizer/{YMD1}/summarized_posts_agg.json"
    assert store.user_posts_backup_name(YMD1, USER_KNOWN) == (
        f"news_data_backup/url_summarizer/{YMD1}/{USER_KNOWN}_posts.json"
    )

    # 첫 업로드에 기존 generation 이 사용되었는지 확인
    assert bucket.write_calls[0] == (store.user_posts_name(YMD1, USER_KNOWN), orig_primary_gen)
    assert bucket.write_calls[1] == (store.agg_name(YMD1), orig_agg_gen)

    # 기존 항목이 0번에 그대로 보존되고 끝에 2건 추가됨
    final_primary = bucket.get_json(store.user_posts_name(YMD1, USER_KNOWN))["data"]
    final_agg = bucket.get_json(store.agg_name(YMD1))
    assert final_primary[0] == existing_p
    assert [p["id"] for p in final_primary] == ["555", ID1, ID2]
    assert final_agg[0] == existing_a
    assert [p["id"] for p in final_agg] == ["555", ID1, ID2]


def test_execute_skip_existing_by_post_id_makes_zero_gemini_and_gcs_writes(tmp_path, monkeypatch, capsys):
    def fail_gemini(*args, **kwargs):
        raise AssertionError("중복 skip 시 Gemini 를 호출하면 안 됩니다")

    monkeypatch.setattr(tweet_summarizer, "call_gemini_api", fail_gemini)
    store, bucket = make_store()
    # GCS 에는 URL 대소문자가 다르지만 같은 post_id 가 이미 존재
    existing_diff_case = {
        "url": f"https://x.com/Semi_Journal_JP/status/{ID1}",
        "id": ID1,
        "created_at": "2026-12-10T09:30:15.000Z",
        "text": EN_LONG,
        "image_urls": [],
    }
    bucket.put_json(store.user_posts_name(YMD1, USER_KNOWN), {"data": [existing_diff_case]})
    bucket.put_json(store.agg_name(YMD1), [{**existing_diff_case, "translated_text": "기존 번역", "title": "제목", "summary": "요약"}])

    status = make_status(post_id=ID1, user=USER_KNOWN, text=EN_LONG)
    client = FakeFxClient({ID1: [ok_fetch(status)]})

    code = tus.main(
        ["--execute", "--work-dir", str(tmp_path), "--format", "json", f"https://x.com/{USER_KNOWN}/status/{ID1}"],
        client=client,
        store=store,
        now_fn=lambda: dt.datetime(2026, 12, 15, 6, 0, 0, tzinfo=dt.timezone.utc),
    )
    assert code == 0
    assert bucket.write_calls == []
    payload = json.loads(capsys.readouterr().out)
    assert payload["totals"]["already_exists"] == 1
    assert payload["totals"]["gemini_calls"] == 0
    assert payload["items"][0]["status"] == tus.ITEM_ALREADY_EXISTS


def test_execute_replace_in_place_warns_daily_mail_and_rejects_duplicates(tmp_path, monkeypatch, capsys):
    gemini = FakeGemini()
    monkeypatch.setattr(tweet_summarizer, "call_gemini_api", gemini)
    store, bucket = make_store()

    p0 = sample_existing_post("100", USER_KNOWN)
    p1_old = sample_existing_post(ID1, USER_KNOWN, text="Old text before replace")
    p2 = sample_existing_post("200", USER_KNOWN)
    bucket.put_json(store.user_posts_name(YMD1, USER_KNOWN), {"data": [p0, p1_old, p2]})
    bucket.put_json(
        store.agg_name(YMD1),
        [
            sample_existing_agg("100", USER_KNOWN),
            {**p1_old, "translated_text": "예전 번역"},
            sample_existing_agg("200", USER_KNOWN),
        ],
    )
    # 당일 메일용 파일 존재 -> 경고 확인
    bucket.put_json(store.daily_mail_posts_name(YMD1), [])

    status = make_status(post_id=ID1, user=USER_KNOWN, text=EN_LONG)
    client = FakeFxClient({ID1: [ok_fetch(status)]})

    code = tus.main(
        [
            "--execute",
            "--on-exists",
            "replace",
            "--work-dir",
            str(tmp_path),
            "--format",
            "json",
            f"https://x.com/{USER_KNOWN}/status/{ID1}",
        ],
        client=client,
        store=store,
        now_fn=lambda: dt.datetime(2026, 12, 15, 6, 0, 0, tzinfo=dt.timezone.utc),
    )
    assert code == 0
    item = json.loads(capsys.readouterr().out)["items"][0]
    assert item["gcs"]["primary_action"] == "replaced"
    assert item["gcs"]["agg_action"] == "replaced"
    assert item["gcs"]["daily_mail_exists"] is True

    # 인덱스 1만 교체되고 0, 2는 그대로 유지
    final_agg = bucket.get_json(store.agg_name(YMD1))
    assert [p["id"] for p in final_agg] == ["100", ID1, "200"]
    assert final_agg[0] == sample_existing_agg("100", USER_KNOWN)
    assert final_agg[2] == sample_existing_agg("200", USER_KNOWN)
    assert final_agg[1]["text"] == EN_LONG.rstrip()

    # 중복 2건 이상이면 replace 거부 (Gemini 0회, 쓰기 0회)
    store2, bucket2 = make_store()
    bucket2.put_json(store2.user_posts_name(YMD1, USER_KNOWN), {"data": [p1_old, p1_old]})
    bucket2.put_json(store2.agg_name(YMD1), [{**p1_old, "translated_text": "a"}])
    gemini2 = FakeGemini()
    monkeypatch.setattr(tweet_summarizer, "call_gemini_api", gemini2)

    code2 = tus.main(
        [
            "--execute",
            "--on-exists",
            "replace",
            "--work-dir",
            str(tmp_path),
            "--format",
            "json",
            f"https://x.com/{USER_KNOWN}/status/{ID1}",
        ],
        client=client,
        store=store2,
        now_fn=lambda: dt.datetime(2026, 12, 15, 6, 0, 0, tzinfo=dt.timezone.utc),
    )
    assert code2 == 1
    assert gemini2.prompts == []
    assert bucket2.write_calls == []
    assert json.loads(capsys.readouterr().out)["items"][0]["status"] == tus.ITEM_DUPLICATE_IN_GCS


def test_execute_quality_flagged_blocked_by_default_and_allowed_with_flag(tmp_path, monkeypatch, capsys):
    # 3회 모두 용어 자동 교정으로 해결되지 않는 일본어 미번역 문자열 반환 -> quality_flagged
    def always_bad(n, prompt, options):
        if "제목" in prompt or "title" in prompt.lower():
            return "未翻訳テストタイトルです"
        if "3줄" in prompt or "요약" in prompt or "summarize" in prompt.lower():
            return "- 반도체 수요가 큽니다.\n- 공급이 부족합니다.\n- 투자가 늡니다."
        return "これは翻訳されていないテスト文章のままです。"

    monkeypatch.setattr(tweet_summarizer, "call_gemini_api", FakeGemini(handler=always_bad))
    store, bucket = make_store()
    status = make_status(post_id=ID1, user=USER_KNOWN, text=JA_LONG, lang="ja")
    client = FakeFxClient({ID1: [ok_fetch(status)]})
    now = dt.datetime(2026, 12, 15, 6, 0, 0, tzinfo=dt.timezone.utc)

    # 기본: 로컬은 저장, GCS 는 차단 (종료 코드 1)
    code1 = tus.main(
        ["--execute", "--work-dir", str(tmp_path), "--format", "json", f"https://x.com/{USER_KNOWN}/status/{ID1}"],
        client=client,
        store=store,
        now_fn=lambda: now,
    )
    assert code1 == 1
    assert bucket.write_calls == []
    assert os.path.exists(tus.local_agg_path(str(tmp_path), YMD1))
    assert json.loads(capsys.readouterr().out)["items"][0]["status"] == tus.ITEM_QUALITY_BLOCKED

    # --allow-flagged 명시 시 GCS 반영 허용 (종료 코드 0)
    code2 = tus.main(
        [
            "--execute",
            "--allow-flagged",
            "--work-dir",
            str(tmp_path),
            "--format",
            "json",
            f"https://x.com/{USER_KNOWN}/status/{ID1}",
        ],
        client=client,
        store=store,
        now_fn=lambda: now,
    )
    assert code2 == 0
    assert len(bucket.write_calls) == 2
    assert json.loads(capsys.readouterr().out)["items"][0]["status"] == tus.ITEM_OK


def test_execute_idempotency_after_agg_failure_and_concurrent_modification(tmp_path, monkeypatch, capsys):
    gemini = FakeGemini()
    monkeypatch.setattr(tweet_summarizer, "call_gemini_api", gemini)
    store, bucket = make_store()
    # 1차 성공 후 2차 업로드 시 PreconditionFailed -> ConcurrentModificationError 주입
    bucket.fail_upload_names[store.agg_name(YMD1)] = PreconditionFailed("race on agg")

    status = make_status(post_id=ID1, user=USER_KNOWN, text=EN_LONG)
    client = FakeFxClient({ID1: [ok_fetch(status)]})
    now = dt.datetime(2026, 12, 15, 6, 0, 0, tzinfo=dt.timezone.utc)

    # 1차 실행: 1차 업로드 성공, 2차 충돌로 실패
    code1 = tus.main(
        ["--execute", "--work-dir", str(tmp_path), "--format", "json", f"https://x.com/{USER_KNOWN}/status/{ID1}"],
        client=client,
        store=store,
        now_fn=lambda: now,
    )
    assert code1 == 1
    item1 = json.loads(capsys.readouterr().out)["items"][0]
    assert item1["status"] == tus.ITEM_CONFLICT
    assert item1["gcs"]["primary_action"] == "created"
    assert bucket.get_bytes(store.user_posts_name(YMD1, USER_KNOWN)) is not None
    assert bucket.get_bytes(store.agg_name(YMD1)) is None

    # 2차 재실행 (멱등성): raw 캐시 재사용(요청 0회), 1차는 already_exists 로 건너뛰고 2차만 생성 완료!
    code2 = tus.main(
        ["--execute", "--work-dir", str(tmp_path), "--format", "json", f"https://x.com/{USER_KNOWN}/status/{ID1}"],
        client=client,
        store=store,
        now_fn=lambda: now,
    )
    assert code2 == 0
    assert client.calls == [ID1]
    item2 = json.loads(capsys.readouterr().out)["items"][0]
    assert item2["gcs"]["primary_action"] == "already_exists"
    assert item2["gcs"]["agg_action"] == "created"
    assert bucket.get_bytes(store.agg_name(YMD1)) is not None


def test_execute_batch_window_blocks_today_and_yesterday_but_allows_past(tmp_path, monkeypatch, capsys):
    gemini = FakeGemini()
    monkeypatch.setattr(tweet_summarizer, "call_gemini_api", gemini)
    status = make_status(post_id=ID1, user=USER_KNOWN, text=EN_SHORT)
    client = FakeFxClient({ID1: [ok_fetch(status)]})

    # KST 19:40 배치 시간대 = UTC 10:40
    # 1) 대상 일자(20261210)가 UTC 오늘일 때 -> 차단
    store1, bucket1 = make_store()
    today_batch = dt.datetime(2026, 12, 10, 10, 40, 0, tzinfo=dt.timezone.utc)
    code1 = tus.main(
        ["--execute", "--work-dir", str(tmp_path), "--format", "json", f"https://x.com/{USER_KNOWN}/status/{ID1}"],
        client=client,
        store=store1,
        now_fn=lambda: today_batch,
    )
    assert code1 == 1
    assert client.calls == []
    assert gemini.prompts == []
    assert bucket1.write_calls == []
    assert json.loads(capsys.readouterr().out)["items"][0]["status"] == tus.ITEM_BATCH_WINDOW

    # 2) 대상 일자(20261210)가 UTC 어제일 때 (현재 2026-12-11 10:40 UTC) -> 차단
    yesterday_batch = dt.datetime(2026, 12, 11, 10, 40, 0, tzinfo=dt.timezone.utc)
    code2 = tus.main(
        ["--execute", "--work-dir", str(tmp_path), "--format", "json", f"https://x.com/{USER_KNOWN}/status/{ID1}"],
        client=client,
        store=store1,
        now_fn=lambda: yesterday_batch,
    )
    assert code2 == 1
    assert json.loads(capsys.readouterr().out)["items"][0]["status"] == tus.ITEM_BATCH_WINDOW

    # 3) 대상 일자(20261210)가 과거(2일 이상 전, 현재 2026-12-12 10:40 UTC) -> 배치 시간대여도 허용!
    past_batch = dt.datetime(2026, 12, 12, 10, 40, 0, tzinfo=dt.timezone.utc)
    code3 = tus.main(
        ["--execute", "--work-dir", str(tmp_path), "--format", "json", f"https://x.com/{USER_KNOWN}/status/{ID1}"],
        client=client,
        store=store1,
        now_fn=lambda: past_batch,
    )
    assert code3 == 0
    assert json.loads(capsys.readouterr().out)["items"][0]["status"] == tus.ITEM_OK

    # 4) 대상 일자(20261210)가 UTC 오늘이지만 배치 시간대 밖 (UTC 06:00 = KST 15:00) -> 허용!
    store2, _ = make_store()
    today_safe = dt.datetime(2026, 12, 10, 6, 0, 0, tzinfo=dt.timezone.utc)
    code4 = tus.main(
        ["--execute", "--work-dir", str(tmp_path), "--format", "json", f"https://x.com/{USER_KNOWN}/status/{ID1}"],
        client=client,
        store=store2,
        now_fn=lambda: today_safe,
    )
    assert code4 == 0
    assert json.loads(capsys.readouterr().out)["items"][0]["status"] == tus.ITEM_OK


def test_execute_blocks_case_conflict_bad_file_and_summary_failure_without_gcs_writes(tmp_path, monkeypatch, capsys):
    status = make_status(post_id=ID1, user=USER_KNOWN, text=EN_LONG)
    client = FakeFxClient({ID1: [ok_fetch(status)]})
    now = dt.datetime(2026, 12, 15, 6, 0, 0, tzinfo=dt.timezone.utc)

    # 1) 대소문자 충돌 -> Gemini 0회, GCS 쓰기 0회
    gemini1 = FakeGemini()
    monkeypatch.setattr(tweet_summarizer, "call_gemini_api", gemini1)
    store1, bucket1 = make_store()
    bucket1.put_json(f"{tib.DATA_BASE_PATH}/{YMD1}/Semi_Journal_JP_posts.json", {"data": []})
    code1 = tus.main(
        ["--execute", "--work-dir", str(tmp_path), "--format", "json", f"https://x.com/{USER_KNOWN}/status/{ID1}"],
        client=client,
        store=store1,
        now_fn=lambda: now,
    )
    assert code1 == 1
    assert gemini1.prompts == []
    assert bucket1.write_calls == []
    assert json.loads(capsys.readouterr().out)["items"][0]["status"] == tus.ITEM_CASE_CONFLICT

    # 2) 파손된 GCS JSON -> 덮어쓰지 않고 중단
    store2, bucket2 = make_store()
    bucket2.put_bytes(store2.user_posts_name(YMD1, USER_KNOWN), b"not-json")
    code2 = tus.main(
        ["--execute", "--work-dir", str(tmp_path), "--format", "json", f"https://x.com/{USER_KNOWN}/status/{ID1}"],
        client=client,
        store=store2,
        now_fn=lambda: now,
    )
    assert code2 == 1
    assert bucket2.write_calls == []
    assert bucket2.get_bytes(store2.user_posts_name(YMD1, USER_KNOWN)) == b"not-json"
    assert json.loads(capsys.readouterr().out)["items"][0]["status"] == tus.ITEM_BAD_FILE

    # 3) 요약 실패(API_ERR) -> GCS 1차·2차 모두 미반영
    monkeypatch.setattr(tweet_summarizer, "call_gemini_api", FakeGemini(handler=lambda n, p, o: API_ERR))
    store3, bucket3 = make_store()
    code3 = tus.main(
        ["--execute", "--work-dir", str(tmp_path), "--format", "json", f"https://x.com/{USER_KNOWN}/status/{ID1}"],
        client=client,
        store=store3,
        now_fn=lambda: now,
    )
    assert code3 == 1
    assert bucket3.write_calls == []
    assert json.loads(capsys.readouterr().out)["items"][0]["status"] == tus.ITEM_SUMMARY_FAILED

