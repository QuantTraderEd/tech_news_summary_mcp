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


# ============================================================
# 8. 독립 검증 보강: URL·폴더·드라이런·수집중단·요약·GCS 안전장치·로그복원
# ============================================================

@pytest.mark.parametrize(
    "raw_url, expected_user, expected_id, expected_norm",
    [
        (
            f"  HTTPS://X.COM/Semi_User/STATUS/{ID1}  ",
            "Semi_User",
            ID1,
            f"https://x.com/Semi_User/status/{ID1}",
        ),
        (
            f"HTTPS://X.COM/I/WEB/STATUS/{ID1}/PHOTO/1?s=20",
            None,
            ID1,
            f"https://x.com/i/status/{ID1}",
        ),
        (
            f"https://x.com/alice/status/99999999999999999999",
            "alice",
            "99999999999999999999",
            "https://x.com/alice/status/99999999999999999999",
        ),
    ],
)
def test_parse_tweet_url_case_whitespace_and_max_digits(raw_url, expected_user, expected_id, expected_norm):
    parsed = tus.parse_tweet_url(raw_url)
    assert parsed.expected_user == expected_user
    assert parsed.post_id == expected_id
    assert parsed.normalized_url == expected_norm


def test_parse_tweet_url_rejects_21_digits_and_overflow_error(monkeypatch):
    with pytest.raises(ValueError):
        tus.parse_tweet_url("https://x.com/alice/status/123456789012345678901")

    def raise_overflow(_post_id):
        raise OverflowError("out of range")

    monkeypatch.setattr(tus, "created_at_from_post_id", raise_overflow)
    with pytest.raises(ValueError, match="작성 시각을 계산할 수 없음"):
        tus.parse_tweet_url(f"https://x.com/alice/status/{ID1}")


def test_load_input_urls_bom_empty_missing_and_dedup_variants(tmp_path):
    # UTF-8 BOM + 주석 + 빈 줄 + ("Alice", id) 뒤 (None, id) / ("alice", id)
    bom_file = tmp_path / "bom_urls.txt"
    bom_file.write_bytes(
        (
            "\ufeff# comment\n"
            "\n"
            f"https://x.com/Alice/status/{ID1}\n"
            f"https://x.com/i/web/status/{ID1}\n"
            f"https://x.com/alice/status/{ID1}\n"
        ).encode("utf-8")
    )
    parsed, dupes = tus.load_input_urls([], str(bom_file))
    assert dupes == 2
    assert len(parsed) == 1
    assert parsed[0].expected_user == "Alice"

    # CLI + urls-file 병합 시 (None, id) 뒤에 ("Alice", id) 가 오면 "Alice" 로 보강
    file_with_user = tmp_path / "with_user.txt"
    file_with_user.write_text(f"https://x.com/Alice/status/{ID1}\n", encoding="utf-8")
    merged, merged_dupes = tus.load_input_urls([f"https://x.com/i/status/{ID1}"], str(file_with_user))
    assert merged_dupes == 1
    assert merged[0].expected_user == "Alice"

    # 주석만 있는 빈 파일 -> ValueError
    empty_file = tmp_path / "empty.txt"
    empty_file.write_text("# only comment\n   \n", encoding="utf-8")
    with pytest.raises(ValueError, match="URL 을 하나 이상"):
        tus.load_input_urls([], str(empty_file))

    # 존재하지 않는 파일 -> ValueError
    with pytest.raises(ValueError, match="읽을 수 없습니다"):
        tus.load_input_urls([], str(tmp_path / "does_not_exist.txt"))


@pytest.mark.parametrize(
    "bad_args",
    [
        ["--dry-run", "--execute"],
        ["--dry-run", "--local-only", "--execute"],
        ["--max-requests", "0"],
        ["--delay-min", "nan"],
        ["--delay-min", "inf"],
        ["--delay-max", "3601"],
        ["--delay-min", "6", "--delay-max", "5"],
        ["--timeout", "0"],
        ["--timeout", "-1"],
        ["--timeout", "nan"],
        ["--timeout", "inf"],
    ],
)
def test_cli_additional_validation_errors(tmp_path, bad_args):
    with pytest.raises(SystemExit) as exc:
        tus.main([*bad_args, "--work-dir", str(tmp_path), f"https://x.com/a/status/{ID1}"])
    assert exc.value.code == 2


@pytest.mark.parametrize(
    "target_rel",
    [
        "data",
        os.path.join("data", "tweet_history"),
        os.path.join("data", "tweet_history", "sub"),
        os.path.join("data", "backfill_summary"),
        os.path.join("data", "backfill_image_urls"),
    ],
)
def test_validate_work_dir_rejects_symlinks_to_forbidden_paths(tmp_path, target_rel):
    link_path = tmp_path / "sneaky_link"
    os.symlink(os.path.join(pjt_home_path, target_rel), link_path)
    with pytest.raises(ValueError):
        tus.validate_work_dir(str(link_path))
    with pytest.raises(SystemExit) as exc:
        tus.main(["--local-only", "--work-dir", str(link_path), f"https://x.com/a/status/{ID1}"])
    assert exc.value.code == 2


def test_dry_run_corrupted_cache_and_gcs_error_and_replace_duplicate(tmp_path, capsys):
    # 1) 손상된 raw 캐시 -> cache_exists=True, cache_usable=False, expected_gemini_calls=None, exit 0
    bad_cache = tsf.raw_path(str(tmp_path), ID1)
    os.makedirs(os.path.dirname(bad_cache), exist_ok=True)
    with open(bad_cache, "w", encoding="utf-8") as f:
        f.write("{broken json")
    store1, _ = make_store()
    code1 = tus.main(
        ["--dry-run", "--work-dir", str(tmp_path), "--format", "json", f"https://x.com/{USER_KNOWN}/status/{ID1}"],
        store=store1,
        now_fn=lambda: dt.datetime(2026, 12, 15, 6, 0, 0, tzinfo=dt.timezone.utc),
    )
    assert code1 == 0
    item1 = json.loads(capsys.readouterr().out)["items"][0]
    assert item1["dry_run"]["cache_exists"] is True
    assert item1["dry_run"]["cache_usable"] is False
    assert item1["dry_run"]["expected_gemini_calls"] is None

    # 2) GCS 조회 예외 -> gcs_error, exit 1
    class BrokenStore:
        def find_case_conflict_user_posts(self, ymd, user):
            raise RuntimeError("GCS unavailable")

        def read_user_posts_file(self, ymd, user):
            raise RuntimeError("GCS unavailable")

        def read_agg(self, ymd):
            raise RuntimeError("GCS unavailable")

    code2 = tus.main(
        ["--dry-run", "--work-dir", str(tmp_path), "--format", "json", f"https://x.com/{USER_KNOWN}/status/{ID1}"],
        store=BrokenStore(),
        now_fn=lambda: dt.datetime(2026, 12, 15, 6, 0, 0, tzinfo=dt.timezone.utc),
    )
    assert code2 == 1
    item2 = json.loads(capsys.readouterr().out)["items"][0]
    assert item2["status"] == tus.ITEM_GCS_ERROR
    assert item2["gcs"]["primary_action"] == "gcs_error"
    assert item2["gcs"]["agg_action"] == "gcs_error"

    # 3) --on-exists replace + 2차 중복 2건 + summarized_posts.json 존재 경고
    store3, bucket3 = make_store()
    dup = sample_existing_agg(post_id=ID1, user=USER_KNOWN)
    bucket3.put_json(store3.agg_name(YMD1), [dup, dup])
    bucket3.put_json(store3.daily_mail_posts_name(YMD1), [])
    code3 = tus.main(
        [
            "--dry-run",
            "--on-exists",
            "replace",
            "--work-dir",
            str(tmp_path),
            "--format",
            "json",
            f"https://x.com/{USER_KNOWN}/status/{ID1}",
        ],
        store=store3,
        now_fn=lambda: dt.datetime(2026, 12, 15, 6, 0, 0, tzinfo=dt.timezone.utc),
    )
    assert code3 == 1
    item3 = json.loads(capsys.readouterr().out)["items"][0]
    assert item3["status"] == tus.ITEM_DUPLICATE_IN_GCS
    assert item3["gcs"]["agg_action"] == "duplicate_in_gcs"
    assert item3["gcs"]["daily_mail_exists"] is True


@pytest.mark.parametrize(
    "text, lang, expected_calls",
    [
        (KO_LONG, "ko", 2),
        (EN_SHORT, "en", 1),
        (KO_SHORT, "ko", 0),
        (TINY_TEXT, "en", 0),
    ],
)
def test_dry_run_estimates_gemini_calls_for_all_length_language_buckets(tmp_path, capsys, text, lang, expected_calls):
    status = make_status(post_id=ID1, user=USER_KNOWN, text=text, lang=lang)
    tsh.write_json_atomic(
        tsf.raw_path(str(tmp_path), ID1),
        {"post_id": ID1, "url": status["url"], "body": {"code": 200, "status": status}},
    )
    store, _ = make_store()
    code = tus.main(
        ["--dry-run", "--work-dir", str(tmp_path), "--format", "json", f"https://x.com/{USER_KNOWN}/status/{ID1}"],
        store=store,
        now_fn=lambda: dt.datetime(2026, 12, 15, 6, 0, 0, tzinfo=dt.timezone.utc),
    )
    assert code == 0
    item = json.loads(capsys.readouterr().out)["items"][0]
    assert item["dry_run"]["expected_gemini_calls"] == expected_calls


def test_fetch_error_and_not_found_do_not_save_raw_cache(tmp_path):
    id_nf = id_for(dt.datetime(2026, 12, 10, 1, 0, 0, tzinfo=dt.timezone.utc))
    id_err = id_for(dt.datetime(2026, 12, 10, 2, 0, 0, tzinfo=dt.timezone.utc))
    client = FakeFxClient({id_nf: [not_found_fetch(404)], id_err: [error_fetch("HTTP 500", 500)]})

    out_nf = tus.fetch_tweet(tus.parse_tweet_url(f"https://x.com/{USER_KNOWN}/status/{id_nf}"), str(tmp_path), client)
    out_err = tus.fetch_tweet(tus.parse_tweet_url(f"https://x.com/{USER_KNOWN}/status/{id_err}"), str(tmp_path), client)
    assert not out_nf.ok and out_nf.status_code == tus.ITEM_NOT_FOUND
    assert not out_err.ok and out_err.status_code == tus.ITEM_FETCH_ERROR
    assert not os.path.exists(tsf.raw_path(str(tmp_path), id_nf))
    assert not os.path.exists(tsf.raw_path(str(tmp_path), id_err))


def test_not_found_resets_consecutive_failures_and_stops_on_two_errors(tmp_path, monkeypatch, capsys):
    ids = [id_for(dt.datetime(2026, 12, 10, h, 0, 0, tzinfo=dt.timezone.utc)) for h in range(1, 6)]
    client = FakeFxClient(
        {
            ids[0]: [error_fetch("HTTP 500", 500)],
            ids[1]: [not_found_fetch(404)],       # resets consecutive_failures
            ids[2]: [error_fetch("HTTP 502", 502)],
            ids[3]: [error_fetch("HTTP 503", 503)],  # 2nd consecutive -> stop!
            ids[4]: [ok_fetch(make_status(post_id=ids[4], user=USER_KNOWN, text=EN_SHORT))],
        }
    )
    monkeypatch.setattr(tweet_summarizer, "call_gemini_api", FakeGemini())
    store, bucket = make_store()

    code = tus.main(
        ["--execute", "--work-dir", str(tmp_path), "--format", "json", *[f"https://x.com/{USER_KNOWN}/status/{i}" for i in ids]],
        client=client,
        store=store,
        now_fn=lambda: dt.datetime(2026, 12, 15, 6, 0, 0, tzinfo=dt.timezone.utc),
    )
    assert code == 1
    assert bucket.write_calls == []
    assert client.calls == ids[:4]
    payload = json.loads(capsys.readouterr().out)
    assert payload["stop_reason"] == "consecutive_failures"
    assert [it["status"] for it in payload["items"]] == [
        tus.ITEM_FETCH_ERROR,
        tus.ITEM_NOT_FOUND,
        tus.ITEM_FETCH_ERROR,
        tus.ITEM_FETCH_ERROR,
        tus.ITEM_PENDING,
    ]


def test_max_requests_stops_and_marks_remaining_pending(tmp_path, monkeypatch, capsys):
    ids = [id_for(dt.datetime(2026, 12, 10, h, 0, 0, tzinfo=dt.timezone.utc)) for h in range(1, 4)]
    client = FakeFxClient(
        {
            ids[0]: [ok_fetch(make_status(post_id=ids[0], user=USER_KNOWN, text=EN_SHORT))],
            ids[1]: [ok_fetch(make_status(post_id=ids[1], user=USER_KNOWN, text=EN_SHORT))],
            ids[2]: [ok_fetch(make_status(post_id=ids[2], user=USER_KNOWN, text=EN_SHORT))],
        }
    )
    monkeypatch.setattr(tweet_summarizer, "call_gemini_api", FakeGemini())
    code = tus.main(
        [
            "--local-only",
            "--max-requests",
            "1",
            "--work-dir",
            str(tmp_path),
            "--format",
            "json",
            *[f"https://x.com/{USER_KNOWN}/status/{i}" for i in ids],
        ],
        client=client,
    )
    assert code == 1
    assert client.calls == [ids[0]]
    payload = json.loads(capsys.readouterr().out)
    assert payload["stop_reason"] == "max_requests"
    assert [it["status"] for it in payload["items"]] == [tus.ITEM_OK, tus.ITEM_PENDING, tus.ITEM_PENDING]


def test_execute_partial_exists_idempotency_both_directions(tmp_path, monkeypatch, capsys):
    status = make_status(post_id=ID1, user=USER_KNOWN, text=EN_LONG)
    client = FakeFxClient({ID1: [ok_fetch(status)]})
    now = dt.datetime(2026, 12, 15, 6, 0, 0, tzinfo=dt.timezone.utc)

    # (a) 1차만 있고 2차 없음 -> 1차 skip, 요약 후 2차만 업로드
    gemini_a = FakeGemini()
    monkeypatch.setattr(tweet_summarizer, "call_gemini_api", gemini_a)
    store_a, bucket_a = make_store()
    bucket_a.put_json(store_a.user_posts_name(YMD1, USER_KNOWN), {"data": [sample_existing_post(ID1, USER_KNOWN, text=EN_LONG.rstrip())]})
    code_a = tus.main(
        ["--execute", "--work-dir", str(tmp_path), "--format", "json", f"https://x.com/{USER_KNOWN}/status/{ID1}"],
        client=client,
        store=store_a,
        now_fn=lambda: now,
    )
    assert code_a == 0
    assert len(gemini_a.prompts) == 3
    assert bucket_a.write_calls == [(store_a.agg_name(YMD1), 0)]
    item_a = json.loads(capsys.readouterr().out)["items"][0]
    assert item_a["gcs"]["primary_action"] == "already_exists"
    assert item_a["gcs"]["agg_action"] == "created"

    # (b) 2차만 있고 1차 없음 -> Gemini 0회, 1차만 업로드
    def fail_gemini(*args, **kwargs):
        raise AssertionError("2차가 이미 있으면 skip 시 Gemini 를 호출하면 안 됩니다")

    monkeypatch.setattr(tweet_summarizer, "call_gemini_api", fail_gemini)
    store_b, bucket_b = make_store()
    bucket_b.put_json(store_b.agg_name(YMD1), [sample_existing_agg(ID1, USER_KNOWN, text=EN_LONG.rstrip())])
    code_b = tus.main(
        ["--execute", "--work-dir", str(tmp_path), "--format", "json", f"https://x.com/{USER_KNOWN}/status/{ID1}"],
        client=client,
        store=store_b,
        now_fn=lambda: now,
    )
    assert code_b == 0
    assert bucket_b.write_calls == [(store_b.user_posts_name(YMD1, USER_KNOWN), 0)]
    item_b = json.loads(capsys.readouterr().out)["items"][0]
    assert item_b["gcs"]["primary_action"] == "created"
    assert item_b["gcs"]["agg_action"] == "already_exists"


def test_execute_daily_mode_and_gemini_cooldown_and_config_error(tmp_path, monkeypatch, capsys):
    status1 = make_status(post_id=ID1, user=USER_KNOWN, text=EN_LONG)
    status2 = make_status(post_id=ID2, user=USER_KNOWN, text=EN_LONG)
    client = FakeFxClient({ID1: [ok_fetch(status1)], ID2: [ok_fetch(status2)]})
    now = dt.datetime(2026, 12, 15, 6, 0, 0, tzinfo=dt.timezone.utc)

    # 1) --mode daily 실행
    gemini = FakeGemini()
    monkeypatch.setattr(tweet_summarizer, "call_gemini_api", gemini)
    store1, bucket1 = make_store()
    code1 = tus.main(
        [
            "--execute",
            "--mode",
            "daily",
            "--work-dir",
            str(tmp_path),
            "--format",
            "json",
            f"https://x.com/{USER_KNOWN}/status/{ID1}",
        ],
        client=client,
        store=store1,
        now_fn=lambda: now,
    )
    assert code1 == 0
    item1 = json.loads(capsys.readouterr().out)["items"][0]
    assert item1["summary"]["model"] == tweet_summarizer.GEMINI_MODEL
    assert item1["summary"]["thinking_level"] is None
    assert all(opt == {} for opt in gemini.options)
    assert len(bucket1.write_calls) == 2

    # 2) is_gemini_blocked() 쿨다운 -> GCS 무변경, 잔여 URL pending
    def cooldown_gemini(*args, **kwargs):
        tweet_summarizer._block_gemini_calls("test cooldown")
        return API_ERR

    monkeypatch.setattr(tweet_summarizer, "call_gemini_api", cooldown_gemini)
    store2, bucket2 = make_store()
    code2 = tus.main(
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
        store=store2,
        now_fn=lambda: now,
    )
    assert code2 == 1
    assert bucket2.write_calls == []
    payload2 = json.loads(capsys.readouterr().out)
    assert payload2["stop_reason"] == "gemini_cooldown"
    assert [it["status"] for it in payload2["items"]] == [tus.ITEM_SUMMARY_FAILED, tus.ITEM_PENDING]

    # 3) GeminiConfigError -> GCS 1차·2차 무변경, 잔여 URL pending
    tweet_summarizer._gemini_blocked_until = 0.0

    def raise_cfg(*args, **kwargs):
        raise GeminiConfigError("missing config.json")

    monkeypatch.setattr(tweet_summarizer, "call_gemini_api", raise_cfg)
    store3, bucket3 = make_store()
    code3 = tus.main(
        [
            "--execute",
            "--mode",
            "daily",
            "--work-dir",
            str(tmp_path),
            "--format",
            "json",
            f"https://x.com/{USER_KNOWN}/status/{ID1}",
            f"https://x.com/{USER_KNOWN}/status/{ID2}",
        ],
        client=client,
        store=store3,
        now_fn=lambda: now,
    )
    assert code3 == 1
    assert bucket3.write_calls == []
    payload3 = json.loads(capsys.readouterr().out)
    assert payload3["stop_reason"] == "gemini_config_error"
    assert [it["status"] for it in payload3["items"]] == [tus.ITEM_GEMINI_CONFIG_ERROR, tus.ITEM_PENDING]


def test_execute_backup_stage_conflict_and_primary_upload_conflict_and_bad_agg(tmp_path, monkeypatch, capsys):
    gemini = FakeGemini()
    monkeypatch.setattr(tweet_summarizer, "call_gemini_api", gemini)
    status = make_status(post_id=ID1, user=USER_KNOWN, text=EN_SHORT)
    client = FakeFxClient({ID1: [ok_fetch(status)]})
    now = dt.datetime(2026, 12, 15, 6, 0, 0, tzinfo=dt.timezone.utc)

    # 1) 1차 백업 단계 동시 수정 충돌 (copy_blob PreconditionFailed & 백업 미존재)
    store1, bucket1 = make_store()
    bucket1.put_json(store1.user_posts_name(YMD1, USER_KNOWN), {"data": [sample_existing_post()]})

    def fail_copy(*args, **kwargs):
        raise PreconditionFailed("source generation changed before backup")

    monkeypatch.setattr(bucket1, "copy_blob", fail_copy)
    code1 = tus.main(
        ["--execute", "--work-dir", str(tmp_path), "--format", "json", f"https://x.com/{USER_KNOWN}/status/{ID1}"],
        client=client,
        store=store1,
        now_fn=lambda: now,
    )
    assert code1 == 1
    assert bucket1.write_calls == []
    assert json.loads(capsys.readouterr().out)["items"][0]["status"] == tus.ITEM_CONFLICT

    # 2) 1차 업로드 단계 충돌 -> 2차 업로드 시도 안 함
    store2, bucket2 = make_store()
    bucket2.fail_upload_names[store2.user_posts_name(YMD1, USER_KNOWN)] = PreconditionFailed("race on primary")
    code2 = tus.main(
        ["--execute", "--work-dir", str(tmp_path), "--format", "json", f"https://x.com/{USER_KNOWN}/status/{ID1}"],
        client=client,
        store=store2,
        now_fn=lambda: now,
    )
    assert code2 == 1
    assert bucket2.write_calls == [(store2.user_posts_name(YMD1, USER_KNOWN), 0)]
    assert bucket2.get_bytes(store2.agg_name(YMD1)) is None
    assert json.loads(capsys.readouterr().out)["items"][0]["status"] == tus.ITEM_CONFLICT

    # 3) 2차 GCS 파일 파손(AggFormatError) -> 1차도 쓰지 않고 원본 유지
    store3, bucket3 = make_store()
    bucket3.put_bytes(store3.agg_name(YMD1), b"not-valid-agg")
    code3 = tus.main(
        ["--execute", "--work-dir", str(tmp_path), "--format", "json", f"https://x.com/{USER_KNOWN}/status/{ID1}"],
        client=client,
        store=store3,
        now_fn=lambda: now,
    )
    assert code3 == 1
    assert bucket3.write_calls == []
    assert bucket3.get_bytes(store3.agg_name(YMD1)) == b"not-valid-agg"
    assert json.loads(capsys.readouterr().out)["items"][0]["status"] == tus.ITEM_BAD_FILE


def test_execute_multi_item_uses_latest_generation_and_preserves_key_order_and_bytes(tmp_path, monkeypatch, capsys):
    gemini = FakeGemini()
    monkeypatch.setattr(tweet_summarizer, "call_gemini_api", gemini)
    store, bucket = make_store()

    existing_p = {"text": "old", "url": f"https://x.com/{USER_KNOWN}/status/111", "id": "111", "created_at": "2026-12-10T01:00:00.000Z", "image_urls": []}
    existing_a = {"translated_text": "기존", "url": f"https://x.com/{USER_KNOWN}/status/111", "id": "111", "created_at": "2026-12-10T01:00:00.000Z", "text": "old", "image_urls": []}
    g_p0 = bucket.put_json(store.user_posts_name(YMD1, USER_KNOWN), {"data": [existing_p], "meta": "keep"})
    g_a0 = bucket.put_json(store.agg_name(YMD1), [existing_a])

    status1 = make_status(post_id=ID1, user=USER_KNOWN, text=EN_SHORT)
    status2 = make_status(post_id=ID2, user=USER_KNOWN, text=EN_SHORT)
    client = FakeFxClient({ID1: [ok_fetch(status1)], ID2: [ok_fetch(status2)]})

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
        now_fn=lambda: dt.datetime(2026, 12, 15, 6, 0, 0, tzinfo=dt.timezone.utc),
    )
    assert code == 0
    # 2번째 항목이 1번째 업로드 직후의 최신 generation 을 사용했는지 확인
    assert bucket.write_calls[0] == (store.user_posts_name(YMD1, USER_KNOWN), g_p0)
    assert bucket.write_calls[1] == (store.agg_name(YMD1), g_a0)
    assert bucket.write_calls[2][1] > g_p0
    assert bucket.write_calls[3][1] > g_a0

    # 기존 최상위 키 및 0번 항목 키 순서 불변
    final_p_obj = bucket.get_json(store.user_posts_name(YMD1, USER_KNOWN))
    assert final_p_obj["meta"] == "keep"
    assert list(final_p_obj["data"][0].keys()) == list(existing_p.keys())
    final_a_list = bucket.get_json(store.agg_name(YMD1))
    assert list(final_a_list[0].keys()) == list(existing_a.keys())

    # 로컬 동기화 바이트 == GCS 최종 바이트
    assert open(tsh.local_posts_path(USER_KNOWN, YMD1, str(tmp_path)), "rb").read() == bucket.get_bytes(
        store.user_posts_name(YMD1, USER_KNOWN)
    )
    assert open(tus.local_agg_path(str(tmp_path), YMD1), "rb").read() == bucket.get_bytes(store.agg_name(YMD1))


def test_execute_batch_window_entered_during_summary_blocks_upload(tmp_path, monkeypatch, capsys):
    gemini = FakeGemini()
    monkeypatch.setattr(tweet_summarizer, "call_gemini_api", gemini)
    status = make_status(post_id=ID1, user=USER_KNOWN, text=EN_SHORT)
    client = FakeFxClient({ID1: [ok_fetch(status)]})
    store, bucket = make_store()

    # 사전/수집 직후에는 배치 시간대 밖, 업로드 직전에는 KST 19:40 배치 시간대 진입
    times = iter(
        [
            dt.datetime(2026, 12, 10, 10, 0, 0, tzinfo=dt.timezone.utc),   # pre-fetch
            dt.datetime(2026, 12, 10, 10, 0, 0, tzinfo=dt.timezone.utc),   # post-fetch
            dt.datetime(2026, 12, 10, 10, 40, 0, tzinfo=dt.timezone.utc),  # pre-upload -> block!
            dt.datetime(2026, 12, 10, 10, 40, 0, tzinfo=dt.timezone.utc),  # report
        ]
    )
    code = tus.main(
        ["--execute", "--work-dir", str(tmp_path), "--format", "json", f"https://x.com/{USER_KNOWN}/status/{ID1}"],
        client=client,
        store=store,
        now_fn=lambda: next(times),
    )
    assert code == 1
    assert bucket.write_calls == []
    assert json.loads(capsys.readouterr().out)["items"][0]["status"] == tus.ITEM_BATCH_WINDOW


def test_execute_rejects_replace_when_agg_has_duplicates_and_leaves_daily_mail_untouched(tmp_path, monkeypatch, capsys):
    gemini = FakeGemini()
    monkeypatch.setattr(tweet_summarizer, "call_gemini_api", gemini)
    store, bucket = make_store()
    dup = sample_existing_agg(post_id=ID1, user=USER_KNOWN)
    bucket.put_json(store.agg_name(YMD1), [dup, dup])
    daily_orig = [{"keep": True}]
    bucket.put_json(store.daily_mail_posts_name(YMD1), daily_orig)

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
    assert code == 1
    assert gemini.prompts == []
    assert bucket.write_calls == []
    assert bucket.get_json(store.daily_mail_posts_name(YMD1)) == daily_orig
    assert json.loads(capsys.readouterr().out)["items"][0]["status"] == tus.ITEM_DUPLICATE_IN_GCS


def test_find_case_conflict_user_posts_filters_correctly():
    store, bucket = make_store()
    bucket.put_json(f"{tib.DATA_BASE_PATH}/{YMD1}/alice_posts.json", {"data": []})
    bucket.put_json(f"{tib.DATA_BASE_PATH}/{YMD1}/alice2_posts.json", {"data": []})
    bucket.put_json(f"{tib.DATA_BASE_PATH}/{YMD1}/sub/Alice_posts.json", {"data": []})
    bucket.put_json(f"{tib.DATA_BASE_PATH}/{YMD1}/summarized_posts.json", [])
    bucket.put_json(f"{tib.DATA_BASE_PATH}/{YMD1}/summarized_posts_agg.json", [])
    assert store.find_case_conflict_user_posts(YMD1, "alice") is None

    bucket.put_json(f"{tib.DATA_BASE_PATH}/{YMD1}/Alice_posts.json", {"data": []})
    assert store.find_case_conflict_user_posts(YMD1, "alice") == "Alice_posts.json"


def test_main_restores_logger_streams_and_levels_on_exception_and_quiet(tmp_path, capsys):
    orig_streams = {
        id(h): h.stream
        for log in tus._managed_loggers()
        for h in log.handlers
        if isinstance(h, logging.StreamHandler) and not isinstance(h, logging.FileHandler)
    }
    orig_levels = {id(log): log.level for log in tus._managed_loggers()}

    class ExplodingStore:
        def __getattribute__(self, name):
            raise RuntimeError("boom")

    def boom_dry_run(*args, **kwargs):
        raise RuntimeError("unhandled boom")

    orig_run_dry_run = tus.run_dry_run
    tus.run_dry_run = boom_dry_run
    try:
        code = tus.main(
            ["--dry-run", "--quiet", "--format", "json", "--work-dir", str(tmp_path), f"https://x.com/{USER_KNOWN}/status/{ID1}"],
            store=ExplodingStore(),
        )
    finally:
        tus.run_dry_run = orig_run_dry_run

    assert code == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "처리되지 않은 예외" in captured.err

    for log in tus._managed_loggers():
        assert log.level == orig_levels[id(log)]
        for h in log.handlers:
            if id(h) in orig_streams:
                assert h.stream is orig_streams[id(h)]


def test_invariance_checkers_reject_mutations_and_incomplete_summary():
    p0 = sample_existing_post("100", USER_KNOWN)
    p_new = sample_existing_post(ID1, USER_KNOWN)
    a0 = sample_existing_agg("100", USER_KNOWN)
    a_new = sample_existing_agg(ID1, USER_KNOWN)

    # 1차: 기존 항목 변조 거부
    ok, _ = tus.check_user_posts_appended([p0], [{**p0, "text": "changed"}, p_new], p_new)
    assert not ok
    # 1차: 키 순서 변경 거부
    reordered = {"text": p0["text"], "url": p0["url"], "id": p0["id"], "created_at": p0["created_at"], "image_urls": []}
    ok, _ = tus.check_user_posts_appended([p0], [reordered, p_new], p_new)
    assert not ok
    # 1차: post_id 중복 거부
    dup_diff_case = {**p0, "url": f"https://x.com/Semi_Journal_JP/status/100"}
    ok, _ = tus.check_user_posts_appended([p0], [p0, dup_diff_case], dup_diff_case)
    assert not ok
    # 2차: 요약 미완성 거부
    incomplete = {**a_new, "translated_text": API_ERR}
    ok, _ = tus.check_agg_created([incomplete], incomplete)
    assert not ok
    ok, _ = tus.check_agg_replaced([a0, a_new], [a0, incomplete], 1, incomplete)
    assert not ok
    # 2차: post_id 중복 추가 거부
    ok, _ = tus.check_agg_appended([a0], [a0, {**a0, "url": f"https://twitter.com/{USER_KNOWN}/status/100"}], {**a0, "url": f"https://twitter.com/{USER_KNOWN}/status/100"})
    assert not ok
    # 2차: 교체 시 비대상 변경 거부
    ok, _ = tus.check_agg_replaced([a0, a_new], [{**a0, "text": "tampered"}, a_new], 1, a_new)
    assert not ok


def test_post_identifier_handles_legacy_url_and_bool_id():
    assert tus.post_identifier({"url": f"https://twitter.com/{USER_KNOWN}/status/{ID1}"}) == ID1
    assert tus.post_identifier({"id": int(ID1)}) == ID1
    assert tus.post_identifier({"id": True, "url": f"https://x.com/{USER_KNOWN}/status/{ID1}"}) == ID1


def test_backup_agg_conflict_and_existing_backup_preserved_and_local_bad_file(tmp_path, monkeypatch, capsys):
    gemini = FakeGemini()
    monkeypatch.setattr(tweet_summarizer, "call_gemini_api", gemini)
    status = make_status(post_id=ID1, user=USER_KNOWN, text=EN_SHORT)
    client = FakeFxClient({ID1: [ok_fetch(status)]})
    now = dt.datetime(2026, 12, 15, 6, 0, 0, tzinfo=dt.timezone.utc)

    # 1) 2차 백업 단계 동시 수정 충돌 (copy_blob PreconditionFailed & 백업 미존재) -> ITEM_CONFLICT
    store1, bucket1 = make_store()
    bucket1.put_json(store1.agg_name(YMD1), [sample_existing_agg("100", USER_KNOWN)])

    def fail_copy(*args, **kwargs):
        raise PreconditionFailed("agg changed before backup")

    monkeypatch.setattr(bucket1, "copy_blob", fail_copy)
    res1 = tus.apply_agg_gcs(
        store1,
        YMD1,
        store1.read_agg(YMD1),
        {**sample_existing_agg(ID1, USER_KNOWN), "text": EN_SHORT.rstrip()},
    )
    assert res1["ok"] is False
    assert res1["status"] == tus.ITEM_CONFLICT
    assert bucket1.write_calls == []

    # 2) 기존 백업이 이미 존재하면 copy_blob PreconditionFailed 를 무시하고 기존 백업 보존 + 업로드 성공
    store2, bucket2 = make_store()
    bucket2.put_json(store2.user_posts_name(YMD1, USER_KNOWN), {"data": [sample_existing_post("100", USER_KNOWN)]})
    bucket2.put_json(store2.agg_name(YMD1), [sample_existing_agg("100", USER_KNOWN)])
    orig_p_backup = b'{"data": [{"marker": "first-primary-backup"}]}'
    orig_a_backup = b'[{"marker": "first-agg-backup"}]'
    bucket2.put_bytes(store2.user_posts_backup_name(YMD1, USER_KNOWN), orig_p_backup)
    bucket2.put_bytes(store2.backup_name(YMD1), orig_a_backup)
    code2 = tus.main(
        ["--execute", "--work-dir", str(tmp_path), "--format", "json", f"https://x.com/{USER_KNOWN}/status/{ID1}"],
        client=client,
        store=store2,
        now_fn=lambda: now,
    )
    assert code2 == 0
    assert json.loads(capsys.readouterr().out)["items"][0]["status"] == tus.ITEM_OK
    assert bucket2.get_bytes(store2.user_posts_backup_name(YMD1, USER_KNOWN)) == orig_p_backup
    assert bucket2.get_bytes(store2.backup_name(YMD1)) == orig_a_backup
    assert len(bucket2.write_calls) == 2

    # 3) 로컬 1차 파일 파손(PostsFormatError) -> ITEM_LOCAL_ERROR, GCS 쓰기 0회
    bad_local_dir = tmp_path / "bad_local"
    bad_local_primary = tsh.local_posts_path(USER_KNOWN, YMD1, str(bad_local_dir))
    os.makedirs(os.path.dirname(bad_local_primary), exist_ok=True)
    with open(bad_local_primary, "wb") as f:
        f.write(b"{corrupt local")
    store3, bucket3 = make_store()
    code3 = tus.main(
        ["--execute", "--work-dir", str(bad_local_dir), "--format", "json", f"https://x.com/{USER_KNOWN}/status/{ID1}"],
        client=client,
        store=store3,
        now_fn=lambda: now,
    )
    assert code3 == 1
    assert bucket3.write_calls == []
    assert json.loads(capsys.readouterr().out)["items"][0]["status"] == tus.ITEM_LOCAL_ERROR


def test_dry_run_yesterday_batch_window_and_skip_by_legacy_url_without_id(tmp_path, monkeypatch, capsys):
    # 1) UTC 어제(20261210, 현재 2026-12-11 10:40 UTC = KST 19:40) -> 배치 시간대 경고, exit 0
    store1, _ = make_store()
    code1 = tus.main(
        ["--dry-run", "--work-dir", str(tmp_path), "--format", "json", f"https://x.com/{USER_KNOWN}/status/{ID1}"],
        store=store1,
        now_fn=lambda: dt.datetime(2026, 12, 11, 10, 40, 0, tzinfo=dt.timezone.utc),
    )
    assert code1 == 0
    item1 = json.loads(capsys.readouterr().out)["items"][0]
    assert item1["dry_run"]["in_batch_window"] is True
    assert item1["dry_run"]["batch_window"] == "19:40"

    # 2) GCS 기존 항목에 id 필드가 없고 twitter.com URL 만 있어도 skip 중복 판정 (Gemini 0회, 쓰기 0회)
    def fail_gemini(*args, **kwargs):
        raise AssertionError("skip 중복 시 Gemini 호출 금지")

    monkeypatch.setattr(tweet_summarizer, "call_gemini_api", fail_gemini)
    store2, bucket2 = make_store()
    legacy_p = {
        "url": f"https://twitter.com/{USER_KNOWN}/status/{ID1}",
        "created_at": "2026-12-10T09:30:15.000Z",
        "text": EN_SHORT,
        "image_urls": [],
    }
    bucket2.put_json(store2.user_posts_name(YMD1, USER_KNOWN), {"data": [legacy_p]})
    bucket2.put_json(store2.agg_name(YMD1), [{**legacy_p, "translated_text": "기존 번역"}])
    client = FakeFxClient({ID1: [ok_fetch(make_status(post_id=ID1, user=USER_KNOWN, text=EN_SHORT))]})
    code2 = tus.main(
        ["--execute", "--work-dir", str(tmp_path), "--format", "json", f"https://x.com/{USER_KNOWN}/status/{ID1}"],
        client=client,
        store=store2,
        now_fn=lambda: dt.datetime(2026, 12, 15, 6, 0, 0, tzinfo=dt.timezone.utc),
    )
    assert code2 == 0
    assert bucket2.write_calls == []
    assert json.loads(capsys.readouterr().out)["items"][0]["status"] == tus.ITEM_ALREADY_EXISTS


def test_execute_stop_requested_marks_all_pending(tmp_path):
    store, bucket = make_store()
    targets = [
        tus.parse_tweet_url(f"https://x.com/{USER_KNOWN}/status/{ID1}"),
        tus.parse_tweet_url(f"https://x.com/{USER_KNOWN}/status/{ID2}"),
    ]
    res = tus.run_execute(
        targets,
        str(tmp_path),
        FakeFxClient(),
        store,
        stop_requested=lambda: True,
        now_fn=lambda: dt.datetime(2026, 12, 15, 6, 0, 0, tzinfo=dt.timezone.utc),
    )
    assert res.exit_code == 1
    assert res.stop_reason == "signal"
    assert [it["status"] for it in res.items] == [tus.ITEM_PENDING, tus.ITEM_PENDING]
    assert bucket.write_calls == []


# ============================================================
# 8. 회귀 테스트 (손상 캐시 max-requests, 부분 중복 경고, 비ASCII 숫자, 동기화 OSError)
# ============================================================

def test_corrupted_raw_cache_cannot_bypass_max_requests_in_local_and_execute(tmp_path, monkeypatch, capsys):
    gemini = FakeGemini()
    monkeypatch.setattr(tweet_summarizer, "call_gemini_api", gemini)

    # 1) --local-only: ID1 이 max-requests=1 소진 후, ID2 의 손상된 raw 캐시가 있어도 요청하지 않고 중단
    local_dir = tmp_path / "local_case"
    corrupt_path = tsf.raw_path(str(local_dir), ID2)
    os.makedirs(os.path.dirname(corrupt_path), exist_ok=True)
    with open(corrupt_path, "w", encoding="utf-8") as f:
        f.write("{corrupted json")

    client1 = FakeFxClient({ID1: [ok_fetch(make_status(post_id=ID1, user=USER_KNOWN, text=EN_SHORT))]})
    code1 = tus.main(
        [
            "--local-only",
            "--max-requests",
            "1",
            "--work-dir",
            str(local_dir),
            "--format",
            "json",
            f"https://x.com/{USER_KNOWN}/status/{ID1}",
            f"https://x.com/{USER_KNOWN}/status/{ID2}",
        ],
        client=client1,
    )
    assert code1 == 1
    assert client1.calls == [ID1]
    payload1 = json.loads(capsys.readouterr().out)
    assert payload1["stop_reason"] == "max_requests"
    assert payload1["totals"]["fx_requests"] == 1
    assert [it["status"] for it in payload1["items"]] == [tus.ITEM_OK, tus.ITEM_PENDING]

    # 2) --execute: status 키가 없는 손상 캐시도 max-requests=1 을 우회하지 못함
    exec_dir = tmp_path / "exec_case"
    corrupt_path2 = tsf.raw_path(str(exec_dir), ID2)
    os.makedirs(os.path.dirname(corrupt_path2), exist_ok=True)
    with open(corrupt_path2, "w", encoding="utf-8") as f:
        json.dump({"post_id": ID2, "body": {}}, f)

    store, bucket = make_store()
    client2 = FakeFxClient({ID1: [ok_fetch(make_status(post_id=ID1, user=USER_KNOWN, text=EN_SHORT))]})
    code2 = tus.main(
        [
            "--execute",
            "--max-requests",
            "1",
            "--work-dir",
            str(exec_dir),
            "--format",
            "json",
            f"https://x.com/{USER_KNOWN}/status/{ID1}",
            f"https://x.com/{USER_KNOWN}/status/{ID2}",
        ],
        client=client2,
        store=store,
        now_fn=lambda: dt.datetime(2026, 12, 15, 6, 0, 0, tzinfo=dt.timezone.utc),
    )
    assert code2 == 1
    assert client2.calls == [ID1]
    payload2 = json.loads(capsys.readouterr().out)
    assert payload2["stop_reason"] == "max_requests"
    assert [it["status"] for it in payload2["items"]] == [tus.ITEM_OK, tus.ITEM_PENDING]

    # 3) 유효 캐시가 있는 ID2 는 max-requests=1 도달 뒤에도 네트워크 요청 없이 캐시로 정상 처리됨
    valid_dir = tmp_path / "valid_cache_case"
    status2 = make_status(post_id=ID2, user=USER_KNOWN, text=EN_SHORT)
    tsh.write_json_atomic(
        tsf.raw_path(str(valid_dir), ID2),
        {"post_id": ID2, "url": status2["url"], "body": {"code": 200, "status": status2}},
    )
    client3 = FakeFxClient({ID1: [ok_fetch(make_status(post_id=ID1, user=USER_KNOWN, text=EN_SHORT))]})
    code3 = tus.main(
        [
            "--local-only",
            "--max-requests",
            "1",
            "--work-dir",
            str(valid_dir),
            "--format",
            "json",
            f"https://x.com/{USER_KNOWN}/status/{ID1}",
            f"https://x.com/{USER_KNOWN}/status/{ID2}",
        ],
        client=client3,
    )
    assert code3 == 0
    assert client3.calls == [ID1]
    payload3 = json.loads(capsys.readouterr().out)
    assert payload3["totals"]["fx_requests"] == 1
    assert payload3["totals"]["cache_hits"] == 1
    assert [it["status"] for it in payload3["items"]] == [tus.ITEM_OK, tus.ITEM_OK]


def test_corrupted_cache_within_budget_reads_once_without_duplicate_warning(tmp_path, monkeypatch, caplog):
    gemini = FakeGemini()
    monkeypatch.setattr(tweet_summarizer, "call_gemini_api", gemini)
    corrupt_path = tsf.raw_path(str(tmp_path), ID1)
    os.makedirs(os.path.dirname(corrupt_path), exist_ok=True)
    with open(corrupt_path, "w", encoding="utf-8") as f:
        f.write("{broken")

    client = FakeFxClient({ID1: [ok_fetch(make_status(post_id=ID1, user=USER_KNOWN, text=EN_SHORT))]})
    with caplog.at_level(logging.WARNING):
        res = tus.run_local_only(
            [tus.parse_tweet_url(f"https://x.com/{USER_KNOWN}/status/{ID1}")],
            str(tmp_path),
            client,
            max_requests=1,
        )
    assert res.exit_code == 0
    assert client.calls == [ID1]
    warn_msgs = [r.message for r in caplog.records if "응답 원본을 읽지 못해" in r.message]
    assert len(warn_msgs) == 1


def test_execute_partial_exists_skip_records_duplicate_warnings_in_item(tmp_path, monkeypatch, capsys):
    now = dt.datetime(2026, 12, 15, 6, 0, 0, tzinfo=dt.timezone.utc)
    status = make_status(post_id=ID1, user=USER_KNOWN, text=EN_SHORT)
    client = FakeFxClient({ID1: [ok_fetch(status)]})

    # 1) 1차에만 동일 글 2건 존재, 2차 없음 -> 1차 중복 경고가 item["warnings"] 에 기록되고 2차 생성
    gemini1 = FakeGemini()
    monkeypatch.setattr(tweet_summarizer, "call_gemini_api", gemini1)
    store1, bucket1 = make_store()
    dup_p = sample_existing_post(ID1, USER_KNOWN, text=EN_SHORT)
    bucket1.put_json(store1.user_posts_name(YMD1, USER_KNOWN), {"data": [dup_p, dup_p]})

    code1 = tus.main(
        ["--execute", "--work-dir", str(tmp_path / "p1"), "--format", "json", f"https://x.com/{USER_KNOWN}/status/{ID1}"],
        client=client,
        store=store1,
        now_fn=lambda: now,
    )
    assert code1 == 0
    item1 = json.loads(capsys.readouterr().out)["items"][0]
    assert item1["gcs"]["primary_action"] == "already_exists"
    assert item1["gcs"]["agg_action"] == "created"
    assert any("GCS 1차 파일에 같은 글이 2건 중복" in w for w in item1["warnings"])

    # 2) 2차에만 동일 글 2건 존재, 1차 없음 -> Gemini 0회, 2차 중복 경고가 item["warnings"] 에 기록되고 1차 생성
    def fail_gemini(*args, **kwargs):
        raise AssertionError("2차 skip 시 Gemini 호출 금지")

    monkeypatch.setattr(tweet_summarizer, "call_gemini_api", fail_gemini)
    store2, bucket2 = make_store()
    dup_a = {**dup_p, "translated_text": "기존 번역"}
    bucket2.put_json(store2.agg_name(YMD1), [dup_a, dup_a])

    code2 = tus.main(
        ["--execute", "--work-dir", str(tmp_path / "p2"), "--format", "json", f"https://x.com/{USER_KNOWN}/status/{ID1}"],
        client=client,
        store=store2,
        now_fn=lambda: now,
    )
    assert code2 == 0
    item2 = json.loads(capsys.readouterr().out)["items"][0]
    assert item2["gcs"]["primary_action"] == "created"
    assert item2["gcs"]["agg_action"] == "already_exists"
    assert any("GCS 2차 파일에 같은 글이 2건 중복" in w for w in item2["warnings"])


@pytest.mark.parametrize(
    "bad_unicode_url",
    [
        "https://x.com/alice/status/\u0661\u0662\u0663",           # 아랍-인도 숫자 ١٢٣
        "https://x.com/i/web/status/\u0661\u0662\u0663",
        "https://x.com/alice/status/\uff11\uff12\uff13",           # 전각 숫자 １２３
        f"https://x.com/alice/status/{ID1}/photo/\u0661",          # 비ASCII photo 번호
    ],
)
def test_parse_tweet_url_rejects_non_ascii_digits(bad_unicode_url, tmp_path):
    with pytest.raises(ValueError):
        tus.parse_tweet_url(bad_unicode_url)
    with pytest.raises(SystemExit) as exc:
        tus.main(["--local-only", "--work-dir", str(tmp_path), bad_unicode_url])
    assert exc.value.code == 2
    assert tus.post_identifier({"id": "\u0661\u0662\u0663"}) is None


def test_execute_local_sync_oserror_after_gcs_upload_still_records_item_and_report(tmp_path, monkeypatch, capsys):
    gemini = FakeGemini()
    monkeypatch.setattr(tweet_summarizer, "call_gemini_api", gemini)
    store, bucket = make_store()
    status = make_status(post_id=ID1, user=USER_KNOWN, text=EN_SHORT)
    client = FakeFxClient({ID1: [ok_fetch(status)]})
    now = dt.datetime(2026, 12, 15, 6, 0, 0, tzinfo=dt.timezone.utc)

    def fail_sync_bytes(path, content):
        raise OSError("disk full during sync")

    monkeypatch.setattr(tus, "write_bytes_atomic", fail_sync_bytes)

    code = tus.main(
        ["--execute", "--work-dir", str(tmp_path), "--format", "json", f"https://x.com/{USER_KNOWN}/status/{ID1}"],
        client=client,
        store=store,
        now_fn=lambda: now,
    )
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert len(payload["items"]) == 1
    item = payload["items"][0]
    assert item["status"] == tus.ITEM_OK
    assert item["gcs"]["primary_action"] == "created"
    assert item["gcs"]["agg_action"] == "created"
    assert item["local_files"]["user_posts_action"] == "sync_failed"
    assert item["local_files"]["agg_posts_action"] == "sync_failed"
    assert any("로컬 1차 사본 동기화에 실패" in w for w in item["warnings"])
    assert any("로컬 2차 사본 동기화에 실패" in w for w in item["warnings"])
    # 실행 보고서에도 GCS 반영 내역이 정확히 기록됨
    assert payload["report_path"] and os.path.exists(payload["report_path"])
    report = json.loads(open(payload["report_path"], encoding="utf-8").read())
    assert report["items"][0]["gcs"]["primary_action"] == "created"
    assert report["items"][0]["gcs"]["agg_action"] == "created"




