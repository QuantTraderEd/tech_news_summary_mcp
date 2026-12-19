import os
import sys
import site
import json
import logging
import builtins
import subprocess
import datetime as dt

import pytest
from unittest.mock import MagicMock, patch

src_path = os.path.dirname(__file__)
pjt_home_path = os.path.abspath(os.path.join(src_path, os.pardir))
site.addsitedir(pjt_home_path)

from src.services import tweet_collector as tc
from src.services import tweet_scrapper_post as tsp
from src.services import tweet_source_fetch as sf
from src.services import gcs_upload_json
from src.services import gcs_download_json

# 네트워크·GCS·브라우저는 쓰지 않는다. 조회기는 가짜(FakeProfileClient)이고, 업로드 함수는 autouse 픽스처가 mock 으로 바꾼다.
# 고정 입력의 글 본문은 모두 지어낸 글이다. 쪽 응답은 FxTwitter /2/profile/{계정}/statuses 의
# {"code": 200, "results": [...], "cursor": {"top", "bottom"}} 모양만 따른다.

UTC = dt.timezone.utc
USER = "sample_user"
USER2 = "second_user"
BASE_YMD = "20261218"
NOW = dt.datetime(2026, 12, 18, 12, 0, 0, tzinfo=UTC)        # 수집 구간: 12-17 18:00:00Z ~ 12-19 00:00:00Z (양 끝 포함)
TWITTER_EPOCH_MS = 1288834974657
RealFxProfileClient = sf.FxProfileClient                      # autouse 픽스처가 막기 전의 실제 조회기 (가짜 세션으로만 씀)


def T(month, day, hour=0, minute=0, second=0):
    return dt.datetime(2026, month, day, hour, minute, second, tzinfo=UTC)


def id_for(when: dt.datetime, seq: int = 0) -> str:
    """작성 시각(UTC)에 맞는 글 id ((id >> 22) + 1288834974657 = 밀리초)"""
    ms = int(when.timestamp() * 1000)
    return str(((ms - TWITTER_EPOCH_MS) << 22) + seq)


def make_status(when, user=USER, text=None, photos=(), replying_to=None, reposted_by=None, ts=None, post_id=None,
                lang="ja", **extra):
    post_id = post_id if post_id is not None else id_for(when)
    text = text if text is not None else f"テスト用の投稿です。{when:%m%d%H%M%S}"
    media = None
    if photos:
        items = [{"type": "photo", "id": "1", "url": f"https://pbs.twimg.com/media/{key}.jpg?name=orig",
                  "width": 100, "height": 100} for key in photos]
        media = {"all": items, "photos": items}
    status = {
        "type": "status",
        "url": f"https://x.com/{user}/status/{post_id}",
        "id": post_id,
        "text": text,
        "raw_text": {"text": text, "display_text_range": [0, len(text)], "facets": []},
        "author": {"screen_name": user, "id": "999", "name": "Sample"},
        "created_timestamp": int(when.timestamp()) if ts is None else ts,
        "lang": lang,
        "replying_to": replying_to,
        "media": media,
        "quote": None,
        "reposted_by": reposted_by,
    }
    status.update(extra)
    return status


def own(when, user=USER, **kw):
    return make_status(when, user=user, **kw)


def reply(when, user=USER, to_user="other_user", **kw):
    return make_status(when, user=user, text=f"返信の投稿です。{when:%m%d%H%M%S}",
                       replying_to={"screen_name": to_user, "status": "1", "url": f"https://x.com/{to_user}/status/1",
                                    "profile_url": f"https://x.com/{to_user}"}, **kw)


def repost(when, author="other_user", by=USER, **kw):
    return make_status(when, user=author, text="リポストされた投稿です。", reposted_by={"screen_name": by, "id": "999"}, **kw)


def other(when, user="other_user", **kw):
    return make_status(when, user=user, text="他のアカウントの投稿です。", **kw)


def page(statuses, bottom="NEXT"):
    return sf.FetchResult(kind=sf.FETCH_OK, http_status=200,
                          body={"code": 200, "results": list(statuses), "cursor": {"top": "TOP", "bottom": bottom}})


def failed(kind=sf.FETCH_ERROR, detail="HTTP 503"):
    return sf.FetchResult(kind=kind, http_status=503 if kind == sf.FETCH_ERROR else 404, detail=detail)


class FakeProfileClient:
    """FxProfileClient 대신 쓰는 가짜 조회기. (계정, cursor) -> FetchResult 또는 예외. 호출 (계정, cursor) 를 기록한다."""

    def __init__(self, pages=None):
        self.pages = dict(pages or {})
        self.calls = []
        self.request_count = 0

    def fetch_page(self, handle, cursor=None):
        self.calls.append((handle, cursor))
        self.request_count += 1
        if (handle, cursor) not in self.pages:
            raise AssertionError(f"예상하지 않은 요청: {handle} cursor={cursor}")
        result = self.pages[(handle, cursor)]
        if isinstance(result, BaseException):
            raise result
        return result

    def users(self):
        return [handle for handle, _ in self.calls]


def make_collector(tmp_path, client, now=NOW, **kw):
    factory = MagicMock(side_effect=lambda: client)
    collector = tc.FxProfileTweetCollector(client_factory=factory, data_dir=str(tmp_path / "data"),
                                           now=lambda: now, **kw)
    return collector, factory


def data_path(tmp_path, user=USER):
    return tmp_path / "data" / f"{user}_posts.json"


def read_ids(tmp_path, user=USER):
    with open(data_path(tmp_path, user), "r", encoding="utf-8") as f:
        return [post["id"] for post in json.load(f)["data"]]


def collector_records(caplog, level=None):
    """tweet_collector 모듈 로거가 남긴 기록"""
    records = [r for r in caplog.records if r.name == tc.logger.name]
    return [r for r in records if level is None or r.levelno == level]


def has_log(caplog, level, text):
    return any(r.levelno == level and text in r.getMessage() for r in caplog.records)


@pytest.fixture(autouse=True)
def isolate(monkeypatch):
    """
    - 환경 변수 TWEET_COLLECTOR 를 지운다
    - GCS 업로드 함수는 mock (테스트가 호출 인자를 확인)
    - 쿠키 경로(tweet_scrapper_post.main)와 실제 조회기(FxProfileClient)는 부르면 실패하게 막는다
      (쿠키 수집기 테스트는 patch 로 덮어써서 확인한다)
    """
    monkeypatch.delenv(tc.TWEET_COLLECTOR_ENV, raising=False)
    upload = MagicMock(return_value=0)
    monkeypatch.setattr(gcs_upload_json, "upload_local_file_to_gcs", upload)

    def forbidden(*args, **kwargs):
        raise AssertionError("폴백 테스트에서 부르면 안 되는 함수입니다")

    monkeypatch.setattr(tsp, "main", forbidden)
    monkeypatch.setattr(sf, "FxProfileClient", forbidden)
    return upload


@pytest.fixture(autouse=True)
def _forbid_real_external_calls(isolate, monkeypatch):
    """
    isolate 다음에 걸려, 테스트가 따로 바꾸지 않은 실제 구현을 부르면 실패하게 하고 호출을 기록한다
    (2026-12-19 사고 재발 방지. 전체 차단은 tests/conftest.py). 막힌 함수가 불리면 코드가 예외를 삼켜도 테스트가 끝날 때 실패한다.
    - 쿠키 경로 tweet_scrapper_post.main, 실제 조회기 FxProfileClient (기본 조회기 팩토리가 부르는 것. isolate 와 같은 차단에 기록을 더함)
    - GCS 다운로드 download_gcs_to_local (쿠키 파일 다운로드의 실제 구현)
    GCS 업로드 upload_local_file_to_gcs 는 isolate 의 mock 그대로 둔다 (테스트가 호출 인자를 확인).
    테스트가 patch·monkeypatch 로 바꾸면 그 가짜가 쓰인다.
    """
    called = []

    def forbid(name):
        def forbidden(*args, **kwargs):
            called.append(name)
            raise AssertionError(f"폴백 테스트에서 부르면 안 되는 함수입니다: {name} (테스트에서 mock 으로 바꿔 주세요)")
        return forbidden

    monkeypatch.setattr(tsp, "main", forbid("tweet_scrapper_post.main"))
    monkeypatch.setattr(sf, "FxProfileClient", forbid("tweet_source_fetch.FxProfileClient"))
    monkeypatch.setattr(gcs_download_json, "download_gcs_to_local", forbid("gcs_download_json.download_gcs_to_local"))
    yield called
    assert called == [], f"테스트가 막아 둔 실제 구현을 불렀습니다: {called}"


def test_local_guard_blocks_real_external_implementations(_forbid_real_external_calls):
    """이 파일의 autouse 픽스처가 막는 실제 구현은 부르면 AssertionError 이고 호출이 기록된다."""
    for blocked_call in (lambda: tsp.main(BASE_YMD, True), lambda: sf.FxProfileClient(),
                         lambda: tc._default_client_factory(),
                         lambda: gcs_download_json.download_gcs_to_local("tweet_cookies.json")):
        with pytest.raises(AssertionError, match="부르면 안 되는 함수입니다"):
            blocked_call()

    assert _forbid_real_external_calls == ["tweet_scrapper_post.main", "tweet_source_fetch.FxProfileClient",
                                           "tweet_source_fetch.FxProfileClient",
                                           "gcs_download_json.download_gcs_to_local"]
    _forbid_real_external_calls.clear()   # 일부러 부른 것이므로 끝날 때 실패로 보지 않는다


def test_fallback_collector_without_client_factory_is_stopped_by_local_guard(tmp_path, isolate,
                                                                              _forbid_real_external_calls):
    """조회기 팩토리 없이 만든 폴백 수집기는 실제 조회기를 만들지 못해 요청·업로드 없이 SystemExit(1) 로 끝난다."""
    collector = tc.FxProfileTweetCollector(data_dir=str(tmp_path / "data"), now=lambda: NOW)

    with pytest.raises(SystemExit) as exc:
        collector.collect(BASE_YMD, True, tweet_usernames=[USER, USER2])

    assert exc.value.code == 1
    isolate.assert_not_called()
    assert _forbid_real_external_calls == ["tweet_source_fetch.FxProfileClient"]
    _forbid_real_external_calls.clear()   # 막힌 것을 확인했으므로 끝날 때 실패로 보지 않는다


# ================================================================== 1~4. 수집기 선택

@pytest.mark.parametrize("environ", [{}, {"TWEET_COLLECTOR": ""}, {"TWEET_COLLECTOR": "cookie"},
                                     {"TWEET_COLLECTOR": " COOKIE "}, {"TWEET_COLLECTOR": "   "}])
def test_select_collector_default_values_choose_cookie_without_log(caplog, environ):
    """없음·빈 값·cookie(앞뒤 공백·대소문자 무시)는 쿠키 수집기이고 로그를 남기지 않는다 (기본 경로의 로그 불변)."""
    with caplog.at_level(logging.DEBUG):
        collector = tc.select_collector(environ)

    assert type(collector) is tc.CookieTweetCollector
    assert collector.name == tc.COLLECTOR_COOKIE
    assert collector.needs_cookies is True
    assert collector_records(caplog) == []


@pytest.mark.parametrize("value", ["fxtwitter", "FxTwitter ", " FXTWITTER"])
def test_select_collector_fxtwitter_values_choose_fallback_with_warning(caplog, value):
    collector = tc.select_collector({"TWEET_COLLECTOR": value})

    assert type(collector) is tc.FxProfileTweetCollector
    assert collector.name == tc.COLLECTOR_FXTWITTER
    assert collector.needs_cookies is False
    warnings = collector_records(caplog, logging.WARNING)
    assert len(warnings) == 1
    assert "[폴백 수집기]" in warnings[0].getMessage()
    assert "쿠키 다운로드 생략" in warnings[0].getMessage()


@pytest.mark.parametrize("value", ["fx", "twitter", "cookies", "fxtwitter2", "쿠키"])
def test_select_collector_unknown_value_uses_cookie_with_error(caplog, value):
    collector = tc.select_collector({"TWEET_COLLECTOR": value})

    assert type(collector) is tc.CookieTweetCollector
    errors = collector_records(caplog, logging.ERROR)
    assert len(errors) == 1
    assert "[수집기 설정 오류]" in errors[0].getMessage()
    assert f"'{value}'" in errors[0].getMessage()


def test_select_collector_reads_environment_at_call_time(monkeypatch):
    """모듈을 import 한 뒤에 환경 변수를 바꿔도 select_collector() 가 부를 때의 값을 따른다."""
    assert type(tc.select_collector()) is tc.CookieTweetCollector
    monkeypatch.setenv("TWEET_COLLECTOR", "fxtwitter")
    assert type(tc.select_collector()) is tc.FxProfileTweetCollector
    monkeypatch.setenv("TWEET_COLLECTOR", "cookie")
    assert type(tc.select_collector()) is tc.CookieTweetCollector
    monkeypatch.delenv("TWEET_COLLECTOR")
    assert type(tc.select_collector()) is tc.CookieTweetCollector


@pytest.mark.parametrize("value, expected", [
    (None, ("cookie", True)), ("", ("cookie", True)), ("  ", ("cookie", True)), ("Cookie", ("cookie", True)),
    (" fxTwitter\n", ("fxtwitter", True)), ("fx", ("cookie", False)),
])
def test_resolve_collector_name(value, expected):
    assert tc.resolve_collector_name(value) == expected


def test_importing_collector_does_not_load_fxtwitter_modules():
    """
    기본 경로(src.main 이 import 할 때)에 FxTwitter 조회 모듈이 딸려 오지 않는다.
    새 파이썬 프로세스에서 tweet_collector 만 import 하고 sys.modules 를 확인한다 (네트워크 없음).
    """
    code = ("import sys; sys.path.insert(0, %r); import src.services.tweet_collector; "
            "print('src.services.tweet_source_fetch' in sys.modules, 'src.services.tweet_scrapper_history' in sys.modules)"
            % pjt_home_path)
    env = {key: value for key, value in os.environ.items() if key != "TWEET_COLLECTOR"}
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=120, env=env,
                         cwd=pjt_home_path)
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip().splitlines()[-1] == "False False"


# ================================================================== 5. 쿠키 수집기

@pytest.mark.parametrize("args, kwargs, expected_args, expected_kwargs", [
    ((BASE_YMD, True), {}, (BASE_YMD, True), {}),
    ((BASE_YMD, True), {"tweet_usernames": ["a", "b"]}, (BASE_YMD, True), {"tweet_usernames": ["a", "b"]}),
    ((BASE_YMD, True, "fake_user"), {}, (BASE_YMD, True, "fake_user"), {}),
    # run_tweet_single_user_batch 가 tweet_username 없이 불릴 때 (지금 main.py 는 main(base_ymd, True, None) 을 부른다)
    ((BASE_YMD, True, None), {}, (BASE_YMD, True, None), {}),
    ((BASE_YMD, False), {}, (BASE_YMD, False), {}),
])
def test_cookie_collector_passes_call_shapes_unchanged(args, kwargs, expected_args, expected_kwargs):
    """쿠키 수집기는 받은 인자 모양 그대로 tweet_scrapper_post.main 을 부른다 (부를 때 모듈 속성으로 찾음)."""
    collector = tc.CookieTweetCollector()
    with patch("src.services.tweet_scrapper_post.main") as mock_main:
        collector.collect(*args, **kwargs)

    mock_main.assert_called_once_with(*expected_args, **expected_kwargs)


def test_cookie_collector_propagates_system_exit():
    """tweet_scrapper_post.main 의 sys.exit(1) 은 그대로 올라간다 (지금 배치와 같이 요약을 하지 않고 끝남)."""
    with patch("src.services.tweet_scrapper_post.main", side_effect=SystemExit(1)):
        with pytest.raises(SystemExit) as exc:
            tc.CookieTweetCollector().collect(BASE_YMD, True)
    assert exc.value.code == 1


# ================================================================== 6~7. 폴백: 수집 구간, 고르기, 파일 형식

def test_daily_window_matches_scrapper_post_main():
    """(now - 18h, base_ymd 00:00Z + 24h). tweet_scrapper_post.main 과 같은 계산"""
    start, end = tc.daily_window(BASE_YMD, NOW)
    assert start == T(12, 17, 18)
    assert end == T(12, 19)
    assert start.tzinfo is not None and end.tzinfo is not None


def test_fallback_window_and_selection_excludes_out_of_range_replies_reposts_and_others(tmp_path, caplog):
    """
    수집 구간(양 끝 포함) 안의 본인 글과 자기 답글을 쓴다. 구간 밖 글, 다른 계정에 단 답글, 리포스트, 다른 계정 글은 빠진다.
    (자기 답글은 2026-12-19 에 쿠키 경로와 맞추려고 넣기로 바뀜. 예전에는 빠졌다)
    """
    statuses = [
        own(T(12, 19, 0, 0, 1)),                  # 구간 끝 + 1초: 뺌
        own(T(12, 19, 0, 0, 0)),                  # 구간 끝 (포함)
        own(T(12, 18, 9, 30)),
        reply(T(12, 18, 9)),                      # 다른 계정에 단 답글: 뺌
        reply(T(12, 18, 8), to_user=USER),        # 자기 답글: 넣음
        other(T(12, 18, 7)),                      # 대화 묶음의 다른 계정 글
        repost(T(12, 18, 6)),                     # 리포스트
        own(T(12, 17, 18, 0, 0)),                 # 구간 시작 (포함)
        own(T(12, 17, 17, 59, 59)),               # 구간 시작 - 1초: 뺌 (쪽의 마지막 글이 구간 시작보다 이르다)
    ]
    client = FakeProfileClient({(USER, None): page(statuses, bottom="C1")})
    collector, _ = make_collector(tmp_path, client)

    collector.collect(BASE_YMD, False, USER)

    assert client.calls == [(USER, None)]
    assert read_ids(tmp_path) == [id_for(T(12, 19)), id_for(T(12, 18, 9, 30)), id_for(T(12, 18, 8)),
                                  id_for(T(12, 17, 18))]


# ------------------------------------------------------------------ 자기 답글 (쿠키 경로의 프로필 타임라인과 같은 글 집합)
# 2026-12-19 같은 날 같은 7개 계정 비교에서 쿠키 경로에만 있던 글 2건이 1초 앞 본인 글의 스레드 이어 쓰기로 추정되어
# 폴백도 자기 글에 단 답글(replying_to.screen_name 이 수집 계정과 같음, 대소문자 무시)을 넣는다.

def reply_to(when, replying_to, user=USER, **kw):
    """replying_to 를 그대로 넣은 답글 (계정 이름이 없거나 형이 이상한 경우를 만들 때 씀)"""
    return make_status(when, user=user, text=f"返信の投稿です。{when:%m%d%H%M%S}", replying_to=replying_to, **kw)


def page_log(caplog, user=USER, number=1):
    return next(r.getMessage() for r in collector_records(caplog, logging.INFO)
                if r.getMessage().startswith(f"[{user}] p{number} 받음"))


def selection_log(caplog, user=USER):
    return next(r.getMessage() for r in collector_records(caplog, logging.INFO)
                if r.getMessage().startswith(f"[{user}] 고른 글"))


def test_fallback_includes_self_replies_and_excludes_replies_to_other_accounts(tmp_path, caplog):
    statuses = [
        own(T(12, 18, 10)),
        reply(T(12, 18, 9), to_user="other_user"),                           # 다른 계정에 단 답글: 뺌
        reply(T(12, 18, 8), to_user=USER),                                   # 자기 답글: 넣음
        reply(T(12, 18, 7), to_user="SAMPLE_User"),                          # 대소문자만 다른 자기 답글: 넣음
        reply_to(T(12, 18, 6), {"status": "1", "url": "https://x.com/i/status/1"}),   # 계정 이름 없음: 뺌
        reply_to(T(12, 18, 5), {"screen_name": 123, "status": "1"}),          # 형이 이상함: 뺌
        reply_to(T(12, 18, 4), {"screen_name": None, "status": "1"}),         # 이름이 null: 뺌
        reply_to(T(12, 18, 3, 30), {"screen_name": [USER], "status": "1"}),   # 형이 이상함: 뺌
        reply(T(12, 18, 3), user="other_user", to_user=USER),                # 다른 계정이 이 계정 글에 단 답글: 뺌
        repost(T(12, 18, 2), author=USER),                                   # 자기 글 리포스트: 뺌
        own(T(12, 17, 10)),                                                  # 구간 시작 전 (쪽의 마지막 글)
    ]
    client = FakeProfileClient({(USER, None): page(statuses, bottom="C1")})
    collector, _ = make_collector(tmp_path, client)

    with caplog.at_level(logging.INFO):
        collector.collect(BASE_YMD, False, USER)

    assert client.calls == [(USER, None)]
    assert read_ids(tmp_path) == [id_for(T(12, 18, 10)), id_for(T(12, 18, 8)), id_for(T(12, 18, 7))]
    assert "본인 글 2, 답글 7 (그중 자기 답글 2), 다른 계정 1, 리포스트 1" in page_log(caplog)
    summary = selection_log(caplog)
    assert summary.startswith(f"[{USER}] 고른 글 3건 (자기 답글 2건 포함. 목록 11건: ")
    assert "답글 5," in summary and "다른 계정 1," in summary and "리포스트 1," in summary
    assert "返信の投稿" not in caplog.text                                   # 로그에 글 본문은 넣지 않는다


def test_fallback_saves_thread_head_and_self_reply_one_second_later_once_in_time_order(tmp_path, caplog):
    """스레드(본인 글 + 1초 뒤 자기 답글)는 둘 다 쓴다. 다음 쪽에 같은 글이 또 나와도 한 번만, 작성 시각 늦은 글부터."""
    head = own(T(12, 18, 22, 32, 26))
    follow = reply(T(12, 18, 22, 32, 27), to_user=USER)
    client = FakeProfileClient({
        (USER, None): page([follow, head, own(T(12, 18, 3))], bottom="C1"),
        (USER, "C1"): page([dict(follow), own(T(12, 17, 1))], bottom="C2"),
    })
    collector, _ = make_collector(tmp_path, client)

    with caplog.at_level(logging.INFO):
        collector.collect(BASE_YMD, False, USER)

    assert client.calls == [(USER, None), (USER, "C1")]
    with open(data_path(tmp_path), "r", encoding="utf-8") as f:
        saved = json.load(f)["data"]
    assert [post["id"] for post in saved] == [follow["id"], head["id"], id_for(T(12, 18, 3))]
    assert saved[0] == {"url": f"https://x.com/{USER}/status/{follow['id']}", "id": follow["id"],
                        "created_at": "2026-12-18T22:32:27.000Z", "text": follow["text"], "image_urls": []}
    assert saved[1]["created_at"] == "2026-12-18T22:32:26.000Z"
    summary = selection_log(caplog)
    assert "고른 글 3건 (자기 답글 1건 포함." in summary and "같은 글 1," in summary


def test_fallback_self_replies_can_be_turned_off_by_constructor_argument(tmp_path, caplog):
    head = own(T(12, 18, 22, 32, 26))
    follow = reply(T(12, 18, 22, 32, 27), to_user=USER)
    client = FakeProfileClient({(USER, None): page([follow, head, reply(T(12, 18, 5)), own(T(12, 17, 1))],
                                                   bottom="C1")})
    collector, _ = make_collector(tmp_path, client, include_self_replies=False)

    with caplog.at_level(logging.INFO):
        collector.collect(BASE_YMD, False, USER)

    assert collector.include_self_replies is False
    assert read_ids(tmp_path) == [head["id"]]
    assert "답글 2 (그중 자기 답글 1)" in page_log(caplog)
    summary = selection_log(caplog)
    assert summary.startswith(f"[{USER}] 고른 글 1건 (자기 답글 제외. 목록 4건: ") and "답글 2," in summary


def test_fallback_includes_self_replies_by_default_and_rejects_non_bool_switch(tmp_path):
    assert tc.FxProfileTweetCollector(client_factory=lambda: None, data_dir=str(tmp_path)).include_self_replies is True
    assert tc.select_collector({"TWEET_COLLECTOR": "fxtwitter"}).include_self_replies is True
    for value in ("false", 0, 1, None):
        with pytest.raises(ValueError):
            tc.FxProfileTweetCollector(include_self_replies=value)


def test_select_collector_fallback_warning_states_reply_scope(caplog):
    tc.select_collector({"TWEET_COLLECTOR": "fxtwitter"})

    message = collector_records(caplog, logging.WARNING)[0].getMessage()
    assert "자기 글에 단 답글 포함" in message
    assert "다른 계정에 단 답글·리포스트 제외" in message


def test_fallback_window_start_keeps_microseconds_like_scrapper_post(tmp_path):
    """now 에 소수 초가 있으면 구간 시작도 소수 초다. 그 초에 쓴 글은 tweet_scrapper_post 처럼 구간 밖이다."""
    now = dt.datetime(2026, 12, 18, 12, 0, 0, 500000, tzinfo=UTC)   # 시작 12-17 18:00:00.5
    statuses = [own(T(12, 17, 18, 0, 1)), own(T(12, 17, 18, 0, 0)), own(T(12, 17, 10))]
    client = FakeProfileClient({(USER, None): page(statuses)})
    collector, _ = make_collector(tmp_path, client, now=now)

    collector.collect(BASE_YMD, False, USER)

    assert read_ids(tmp_path) == [id_for(T(12, 17, 18, 0, 1))]


def test_fallback_file_format_matches_daily_collection(tmp_path):
    """{"data": [...]}, 키 순서(url·id·created_at·text·image_urls), ensure_ascii=False, indent=4, 늦은 글부터."""
    older = own(T(12, 18, 1, 2, 3), text="写真付きの投稿です。\n二行目。", photos=["KeyAbc1"])
    newer = own(T(12, 18, 5, 6, 7), text="新しい投稿です。")
    client = FakeProfileClient({(USER, None): page([older, newer, own(T(12, 16))])})
    collector, _ = make_collector(tmp_path, client)

    collector.collect(BASE_YMD, False, USER)

    expected = {"data": [
        {"url": f"https://x.com/{USER}/status/{newer['id']}", "id": newer["id"],
         "created_at": "2026-12-18T05:06:07.000Z", "text": "新しい投稿です。", "image_urls": []},
        {"url": f"https://x.com/{USER}/status/{older['id']}", "id": older["id"],
         "created_at": "2026-12-18T01:02:03.000Z", "text": "写真付きの投稿です。\n二行目。",
         "image_urls": ["https://pbs.twimg.com/media/KeyAbc1?format=jpg&name=large"]},
    ]}
    raw = data_path(tmp_path).read_text(encoding="utf-8")
    assert raw == json.dumps(expected, ensure_ascii=False, indent=4)
    assert list(json.loads(raw)["data"][0].keys()) == ["url", "id", "created_at", "text", "image_urls"]
    assert "新しい投稿" in raw   # ensure_ascii=False


# ================================================================== 8. 0건 계정과 업로드

def test_fallback_zero_post_user_writes_no_file_and_upload_needs_local_file(tmp_path, isolate, caplog):
    """0건 계정은 파일을 쓰지 않는다. 업로드는 로컬 파일이 있을 때만 (경로, date_str=base_ymd) 로 부른다."""
    client = FakeProfileClient({
        (USER, None): page([own(T(12, 18, 3)), own(T(12, 10))]),
        (USER2, None): page([own(T(12, 12), user=USER2), own(T(12, 11), user=USER2)]),   # 구간 안 글 없음
    })
    collector, _ = make_collector(tmp_path, client)

    collector.collect(BASE_YMD, True, tweet_usernames=[USER, USER2])

    assert data_path(tmp_path).exists()
    assert not data_path(tmp_path, USER2).exists()
    isolate.assert_called_once_with(str(data_path(tmp_path)), date_str=BASE_YMD)
    assert has_log(caplog, logging.WARNING, f"{USER2}_posts.json 파일이 없습니다!")


def test_fallback_zero_post_user_uploads_stale_local_file_like_cookie_path(tmp_path, isolate):
    """0건이라 이번에 쓰지 않았어도 예전 파일이 남아 있으면 올린다 (쿠키 경로 D-4 와 같은 동작. ROADMAP I1-2 는 범위 밖)."""
    stale = data_path(tmp_path, USER2)
    stale.parent.mkdir(parents=True)
    stale.write_text('{"data": []}', encoding="utf-8")
    client = FakeProfileClient({
        (USER, None): page([own(T(12, 18, 3)), own(T(12, 10))]),
        (USER2, None): page([own(T(12, 12), user=USER2)]),
    })
    collector, _ = make_collector(tmp_path, client)

    collector.collect(BASE_YMD, True, tweet_usernames=[USER, USER2])

    assert stale.read_text(encoding="utf-8") == '{"data": []}'
    assert [c.args[0] for c in isolate.call_args_list] == [str(data_path(tmp_path)), str(stale)]


def test_fallback_upload_exception_is_logged_and_batch_continues(tmp_path, isolate, caplog):
    isolate.side_effect = RuntimeError("bucket down")
    client = FakeProfileClient({(USER, None): page([own(T(12, 18, 3)), own(T(12, 10))]),
                                (USER2, None): page([own(T(12, 18, 4), user=USER2), own(T(12, 10), user=USER2)])})
    collector, _ = make_collector(tmp_path, client)

    collector.collect(BASE_YMD, True, tweet_usernames=[USER, USER2])

    assert isolate.call_count == 2
    assert has_log(caplog, logging.ERROR, f"{USER}_posts.json 업로드 중 오류 발생")


# ================================================================== 9. 쪽 넘기기와 멈춤

def test_page_tail_bound_uses_last_non_repost_and_later_of_two_times():
    tail = own(T(12, 10, 5))
    assert tc.page_tail_bound([own(T(12, 12)), tail, repost(T(11, 1)), "odd"]) == int(T(12, 10, 5).timestamp())
    assert tc.page_tail_bound([repost(T(12, 1))]) is None
    assert tc.page_tail_bound([]) is None
    # created_timestamp 가 잘못 작은 값이면 글 id 시각(늦은 값)을 쓴다 (더 받는 쪽으로만 틀림)
    assert tc.page_tail_bound([own(T(12, 18), ts=123)]) == int(T(12, 18).timestamp())
    # 마지막 글의 시각을 알 수 없으면 앞의 글로 넘어가지 않고 None (멈추지 않음)
    assert tc.page_tail_bound([own(T(12, 1)), own(T(12, 1), post_id="abc", ts=None)
                               | {"created_timestamp": None}]) is None


def test_fallback_stops_when_last_post_of_page_is_before_window_start(tmp_path):
    client = FakeProfileClient({(USER, None): page([own(T(12, 18, 3)), own(T(12, 17, 10))], bottom="C1")})
    collector, _ = make_collector(tmp_path, client)

    collector.collect(BASE_YMD, False, USER)

    assert client.calls == [(USER, None)]


def test_fallback_last_repost_is_ignored_for_tail_bound(tmp_path):
    """마지막 글이 리포스트면 그 앞의 글로 본다. 앞의 글이 구간 안이면 다음 쪽을 받는다."""
    client = FakeProfileClient({
        (USER, None): page([own(T(12, 18, 3)), own(T(12, 18, 1)), repost(T(11, 2))], bottom="C1"),
        (USER, "C1"): page([own(T(12, 17, 20)), own(T(12, 17, 1))], bottom="C2"),
    })
    collector, _ = make_collector(tmp_path, client)

    collector.collect(BASE_YMD, False, USER)

    assert client.calls == [(USER, None), (USER, "C1")]
    assert read_ids(tmp_path) == [id_for(T(12, 18, 3)), id_for(T(12, 18, 1)), id_for(T(12, 17, 20))]


def test_fallback_max_pages_warns_partial_and_writes_received_posts(tmp_path, caplog):
    client = FakeProfileClient({
        (USER, None): page([own(T(12, 18, 10)), own(T(12, 18, 9))], bottom="C1"),
        (USER, "C1"): page([own(T(12, 18, 8)), own(T(12, 18, 7))], bottom="C2"),
    })
    collector, _ = make_collector(tmp_path, client, max_pages=2)

    collector.collect(BASE_YMD, False, USER)

    assert client.calls == [(USER, None), (USER, "C1")]
    assert len(read_ids(tmp_path)) == 4
    assert has_log(caplog, logging.WARNING, "[폴백 수집 일부]")
    assert has_log(caplog, logging.INFO, "구간 일부만 받은 계정 1명")


def test_fallback_default_max_pages_is_five(tmp_path):
    pages = {}
    for number in range(1, 8):
        cursor = None if number == 1 else f"C{number - 1}"
        pages[(USER, cursor)] = page([own(T(12, 18, 20 - number * 2))], bottom=f"C{number}")
    client = FakeProfileClient(pages)
    collector, _ = make_collector(tmp_path, client)

    collector.collect(BASE_YMD, False, USER)

    assert tc.FALLBACK_MAX_PAGES_PER_USER == 5
    assert len(client.calls) == 5


@pytest.mark.parametrize("second, partial", [
    (page([], bottom="C2"), True),                              # 2쪽이 빈 쪽
    (page([own(T(12, 18, 1))], bottom="C1"), True),             # 같은 cursor 되풀이
    (page([own(T(12, 18, 1))], bottom=None), False),            # 목록 끝 (더 받을 글이 없음)
    (page([own(T(12, 18, 1))], bottom=""), False),
])
def test_fallback_stops_on_second_page_conditions_and_keeps_posts(tmp_path, caplog, second, partial):
    client = FakeProfileClient({
        (USER, None): page([own(T(12, 18, 3))], bottom="C1"),
        (USER, "C1"): second,
    })
    collector, _ = make_collector(tmp_path, client)

    collector.collect(BASE_YMD, False, USER)

    assert client.calls == [(USER, None), (USER, "C1")]
    assert id_for(T(12, 18, 3)) in read_ids(tmp_path)
    assert has_log(caplog, logging.WARNING, "[폴백 수집 일부]") is partial


# ================================================================== 10~12. 계정 실패와 배치 중단

@pytest.mark.parametrize("first", [failed(), failed(sf.FETCH_NOT_FOUND, "HTTP 404")])
def test_fallback_first_page_failure_fails_user_second_page_failure_keeps_first_page(tmp_path, isolate, caplog, first):
    client = FakeProfileClient({
        (USER, None): first,
        (USER2, None): page([own(T(12, 18, 3), user=USER2), own(T(12, 18, 2), user=USER2)], bottom="C1"),
        (USER2, "C1"): failed(),
    })
    collector, _ = make_collector(tmp_path, client)

    collector.collect(BASE_YMD, True, tweet_usernames=[USER, USER2])

    assert not data_path(tmp_path).exists()
    assert read_ids(tmp_path, USER2) == [id_for(T(12, 18, 3)), id_for(T(12, 18, 2))]
    isolate.assert_called_once_with(str(data_path(tmp_path, USER2)), date_str=BASE_YMD)
    assert has_log(caplog, logging.WARNING, f"실패한 사용자: {USER}")
    assert has_log(caplog, logging.WARNING, "[폴백 수집 일부]")


def test_fallback_three_consecutive_failures_abort_before_fourth_user(tmp_path, caplog):
    users = ["user_a", "user_b", "user_c", "user_d"]
    client = FakeProfileClient({(user, None): failed() for user in users[:3]})
    collector, _ = make_collector(tmp_path, client)

    with pytest.raises(SystemExit) as exc:
        collector.collect(BASE_YMD, True, tweet_usernames=users)

    assert exc.value.code == 1
    assert client.users() == users[:3]
    assert has_log(caplog, logging.ERROR, "[폴백 수집 연속 실패]")
    assert has_log(caplog, logging.WARNING, "중단으로 미수집 1명")


def test_fallback_non_consecutive_failures_do_not_abort(tmp_path):
    users = ["user_a", "user_b", "user_c", "user_d", "user_e"]
    client = FakeProfileClient({("user_a", None): failed(), ("user_b", None): failed(),
                                ("user_c", None): page([own(T(12, 18, 3), user="user_c")], bottom=None),
                                ("user_d", None): failed(), ("user_e", None): failed()})
    collector, _ = make_collector(tmp_path, client)

    collector.collect(BASE_YMD, False, tweet_usernames=users)

    assert client.users() == users


def test_fallback_all_users_failed_aborts(tmp_path, caplog):
    client = FakeProfileClient({(USER, None): failed(), (USER2, None): failed(sf.FETCH_NOT_FOUND)})
    collector, _ = make_collector(tmp_path, client)

    with pytest.raises(SystemExit) as exc:
        collector.collect(BASE_YMD, True, tweet_usernames=[USER, USER2])

    assert exc.value.code == 1
    assert has_log(caplog, logging.ERROR, "[폴백 수집 전원 실패]")


def test_fallback_two_users_with_zero_posts_aborts(tmp_path, caplog):
    client = FakeProfileClient({(USER, None): page([own(T(12, 10))]), (USER2, None): page([own(T(12, 9), user=USER2)])})
    collector, _ = make_collector(tmp_path, client)

    with pytest.raises(SystemExit) as exc:
        collector.collect(BASE_YMD, True, tweet_usernames=[USER, USER2])

    assert exc.value.code == 1
    assert has_log(caplog, logging.ERROR, "[폴백 수집 게시글 0건]")


def test_fallback_single_user_failure_aborts(tmp_path, isolate, caplog):
    client = FakeProfileClient({(USER, None): failed()})
    collector, _ = make_collector(tmp_path, client)

    with pytest.raises(SystemExit) as exc:
        collector.collect(BASE_YMD, True, USER)

    assert exc.value.code == 1
    isolate.assert_not_called()
    assert has_log(caplog, logging.ERROR, "[폴백 수집 실패]")


def test_fallback_single_user_zero_posts_is_ok(tmp_path, isolate):
    client = FakeProfileClient({(USER, None): page([own(T(12, 10))])})
    collector, _ = make_collector(tmp_path, client)

    collector.collect(BASE_YMD, True, USER)

    assert not data_path(tmp_path).exists()
    isolate.assert_not_called()


def test_fallback_unexpected_exception_counts_as_user_failure_and_continues(tmp_path, caplog):
    """계정 하나의 처리에서 난 예상 밖 예외는 그 계정의 실패(ERROR)로 세고 다음 계정으로 간다."""
    client = FakeProfileClient({(USER, None): RuntimeError("unexpected"),
                                (USER2, None): page([own(T(12, 18, 3), user=USER2)], bottom=None)})
    collector, _ = make_collector(tmp_path, client)

    collector.collect(BASE_YMD, False, tweet_usernames=[USER, USER2])

    assert client.users() == [USER, USER2]
    assert read_ids(tmp_path, USER2) == [id_for(T(12, 18, 3))]
    assert has_log(caplog, logging.ERROR, f"[{USER}]")
    assert has_log(caplog, logging.WARNING, f"실패한 사용자: {USER}")


def test_fallback_invalid_username_from_real_client_counts_as_failure(tmp_path, caplog):
    """FxProfileClient.fetch_page 가 계정 이름 형식 오류로 ValueError 를 내도 그 계정의 실패로 센다."""
    session = MagicMock()
    session.headers = {}
    session.get.side_effect = AssertionError("요청하면 안 됨")
    client = RealFxProfileClient(session=session, sleep=lambda s: None, monotonic=lambda: 0.0)
    collector, _ = make_collector(tmp_path, client)

    with pytest.raises(SystemExit):
        collector.collect(BASE_YMD, False, tweet_usernames=["bad-name!", "also bad"])

    session.get.assert_not_called()
    assert has_log(caplog, logging.ERROR, "[폴백 수집 전원 실패]")


def test_fallback_save_error_counts_as_user_failure_without_upload(tmp_path, isolate, caplog):
    """일자 파일을 쓰지 못하면 그 계정의 실패로 세고 예전 파일을 올리지 않는다."""
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    (data_dir / f"{USER}_posts.json").mkdir()          # 같은 이름의 폴더가 있어 파일로 바꿀 수 없음
    client = FakeProfileClient({(USER, None): page([own(T(12, 18, 3)), own(T(12, 10))]),
                                (USER2, None): page([own(T(12, 18, 4), user=USER2), own(T(12, 10), user=USER2)])})
    collector, _ = make_collector(tmp_path, client)

    collector.collect(BASE_YMD, True, tweet_usernames=[USER, USER2])

    isolate.assert_called_once_with(str(data_path(tmp_path, USER2)), date_str=BASE_YMD)
    assert has_log(caplog, logging.WARNING, f"실패한 사용자: {USER}")


@pytest.mark.parametrize("base_ymd", ["2026-12-18", "20261332", ""])
def test_fallback_invalid_base_ymd_exits_without_request(tmp_path, base_ymd):
    client = FakeProfileClient()
    collector, factory = make_collector(tmp_path, client)

    with pytest.raises(SystemExit) as exc:
        collector.collect(base_ymd, False, USER)

    assert exc.value.code == 1
    assert client.calls == []


def test_fallback_window_start_after_end_exits_without_request(tmp_path, caplog):
    """기준 일자가 너무 이르면(구간 시작 > 끝) tweet_scrapper_post.main 처럼 실패로 끝낸다."""
    client = FakeProfileClient()
    collector, factory = make_collector(tmp_path, client)

    with pytest.raises(SystemExit) as exc:
        collector.collect("20261201", True, USER)

    assert exc.value.code == 1
    assert client.calls == []
    factory.assert_not_called()
    assert has_log(caplog, logging.ERROR, "[폴백 수집기]")


def test_fallback_user_list_defaults_and_single_user_priority(tmp_path, monkeypatch):
    """tweet_usernames 가 없으면 TARGET_USERNAMES, tweet_username 이 있으면 그 계정만 (tweet_scrapper_post.main 과 같음)."""
    monkeypatch.setattr(tsp, "TARGET_USERNAMES", [USER, USER2])
    pages = {(USER, None): page([own(T(12, 18, 3))], bottom=None),
             (USER2, None): page([own(T(12, 18, 4), user=USER2)], bottom=None)}

    client = FakeProfileClient(pages)
    make_collector(tmp_path, client)[0].collect(BASE_YMD, False)
    assert client.users() == [USER, USER2]

    client = FakeProfileClient(pages)
    make_collector(tmp_path, client)[0].collect(BASE_YMD, False, None)      # 단일 계정 배치가 계정 없이 불림
    assert client.users() == [USER, USER2]

    client = FakeProfileClient(pages)
    make_collector(tmp_path, client)[0].collect(BASE_YMD, False, USER2, tweet_usernames=[USER])
    assert client.users() == [USER2]


# ================================================================== select_posts 의 결과 항목 처리

def test_fallback_skips_check_failed_invalid_id_unknown_time_and_warns_without_text(tmp_path, caplog):
    """
    check_failed(time_mismatch, invalid_id), unknown_time 글은 그 글만 건너뛰고 WARNING 에 건수와 사유를 남긴다.
    글 본문은 로그에 넣지 않는다. 같은 계정의 다른 글은 쓴다.
    """
    good = own(T(12, 18, 5), text="正常な投稿です。")
    mismatch = own(T(12, 18, 4), text="時刻がずれた投稿の本文", ts=int(T(12, 18, 4).timestamp()) + 30)
    bad_id = own(T(12, 18, 3), text="IDが壊れた投稿の本文", post_id="not-a-number")
    no_time = own(T(12, 18, 2), text="時刻のない投稿の本文", post_id="", ts=None) | {"created_timestamp": None}
    client = FakeProfileClient({(USER, None): page([good, mismatch, bad_id, no_time, own(T(12, 10))], bottom="C1")})
    collector, _ = make_collector(tmp_path, client)

    collector.collect(BASE_YMD, False, USER)

    assert read_ids(tmp_path) == [good["id"]]
    warnings = " ".join(r.getMessage() for r in collector_records(caplog, logging.WARNING))
    assert "검사에 걸린 글 2건" in warnings
    assert "time_mismatch" in warnings and "invalid_id" in warnings
    assert "작성 시각을 알 수 없는 글 1건" in warnings
    for text in ("時刻がずれた", "IDが壊れた", "時刻のない"):
        assert text not in caplog.text


def test_fallback_processing_error_skips_only_that_post(tmp_path, caplog, monkeypatch):
    """select_posts 의 안전망(processing_errors)에 걸린 글은 건너뛰고 예외 이름·건수를 WARNING 으로 남긴다."""
    good = own(T(12, 18, 5))
    broken = own(T(12, 18, 4), text="例外を起こす投稿の本文")
    original = sf.evaluate_status

    def evaluate(status, target):
        if status.get("id") == broken["id"]:
            raise KeyError("boom")
        return original(status, target)

    monkeypatch.setattr(sf, "evaluate_status", evaluate)
    client = FakeProfileClient({(USER, None): page([good, broken, own(T(12, 10))])})
    collector, _ = make_collector(tmp_path, client)

    collector.collect(BASE_YMD, False, USER)

    assert read_ids(tmp_path) == [good["id"]]
    assert has_log(caplog, logging.WARNING, "글 처리 중 예상하지 못한 예외가 난 글 1건")
    assert has_log(caplog, logging.WARNING, "KeyError")
    assert "例外を起こす" not in caplog.text


def test_fallback_duplicate_conflict_skips_that_post(tmp_path, caplog):
    """같은 글 id 가 내용이 다르게 두 번 나오면 어느 쪽이 맞는지 알 수 없으므로 그 글을 쓰지 않고 WARNING 을 남긴다."""
    first = own(T(12, 18, 3), text="一つ目の版の本文")
    second = dict(first, raw_text={"text": "二つ目の版の本文", "display_text_range": [0, 8], "facets": []})
    same = own(T(12, 18, 2))
    client = FakeProfileClient({
        (USER, None): page([first, same, own(T(12, 18, 1))], bottom="C1"),
        (USER, "C1"): page([second, dict(same), own(T(12, 10))], bottom="C2"),
    })
    collector, _ = make_collector(tmp_path, client)

    collector.collect(BASE_YMD, False, USER)

    assert read_ids(tmp_path) == [same["id"], id_for(T(12, 18, 1))]
    assert has_log(caplog, logging.WARNING, "내용이 다르게 두 번 나온 글 1건")
    assert "一つ目" not in caplog.text and "二つ目" not in caplog.text


# ================================================================== 13. 조회기 하나, 계정 사이 대기

class _Resp:
    def __init__(self, body):
        self.status_code = 200
        self._body = body

    def json(self):
        return self._body


def test_fallback_uses_one_client_and_waits_between_users(tmp_path):
    """조회기 하나로 모든 계정을 처리해 계정 사이에도 요청 간 대기(3초 이상)가 지켜진다."""
    session = MagicMock()
    session.headers = {}
    bodies = {USER: page([own(T(12, 18, 3)), own(T(12, 10))]).body,
              USER2: page([own(T(12, 18, 4), user=USER2), own(T(12, 10), user=USER2)]).body}
    session.get.side_effect = lambda url, **kw: _Resp(bodies[url.split("/")[-2]])
    sleeps = []
    client = RealFxProfileClient(session=session, sleep=sleeps.append, monotonic=lambda: 100.0,
                                 uniform=lambda a, b: 3.5)
    collector, factory = make_collector(tmp_path, client)

    collector.collect(BASE_YMD, False, tweet_usernames=[USER, USER2])

    factory.assert_called_once_with()
    assert [c.args[0] for c in session.get.call_args_list] == [sf.FX_PROFILE_URL.format(handle=USER),
                                                               sf.FX_PROFILE_URL.format(handle=USER2)]
    assert all(c.kwargs["params"] == {"with_replies": "1"} for c in session.get.call_args_list)
    assert sleeps == [3.5]
    assert client.request_count == 2


def test_fallback_default_client_factory_builds_profile_client(monkeypatch, tmp_path):
    """client_factory 가 없으면 부를 때 FxProfileClient() 를 기본 설정(대기 3~5초)으로 만든다."""
    built = []

    def fake_client(*args, **kwargs):
        built.append((args, kwargs))
        return FakeProfileClient({(USER, None): page([own(T(12, 18, 3))], bottom=None)})

    monkeypatch.setattr(sf, "FxProfileClient", fake_client)
    collector = tc.FxProfileTweetCollector(data_dir=str(tmp_path / "data"), now=lambda: NOW)

    collector.collect(BASE_YMD, False, USER)

    assert built == [((), {})]


# ================================================================== 14. 쿠키·브라우저·config.json 에 닿지 않음

def test_fallback_never_touches_scraper_cookies_or_config(tmp_path, isolate, monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("쿠키·브라우저 코드에 닿으면 안 됩니다")

    monkeypatch.setattr(tsp.TweetScraper, "set_webdriver", forbidden)
    monkeypatch.setattr(tsp.TweetScraper, "load_cookies", forbidden)
    monkeypatch.setattr(tsp.TweetScraper, "login_with_cookies", forbidden)
    monkeypatch.setattr(tsp, "TweetScraper", forbidden)
    real_open = builtins.open
    opened = []

    def guarded_open(file, *args, **kwargs):
        name = os.path.basename(os.fspath(file)) if isinstance(file, (str, bytes, os.PathLike)) else ""
        if name in ("config.json", "tweet_cookies.json"):
            raise AssertionError(f"읽으면 안 되는 파일: {file}")
        opened.append(file)
        return real_open(file, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", guarded_open)
    client = FakeProfileClient({(USER, None): page([own(T(12, 18, 3)), own(T(12, 10))]),
                                (USER2, None): page([own(T(12, 18, 4), user=USER2), own(T(12, 10), user=USER2)])})
    collector, _ = make_collector(tmp_path, client)

    collector.collect(BASE_YMD, True, tweet_usernames=[USER, USER2])

    assert isolate.call_count == 2
    assert read_ids(tmp_path, USER2) == [id_for(T(12, 18, 4))]


# ================================================================== 15. 로컬 확인 CLI

def test_cli_rejects_project_data_dir_and_does_not_request(capsys):
    client = FakeProfileClient()
    for data_dir in (os.path.join(pjt_home_path, "data"), os.path.join(pjt_home_path, "data", "")):
        with pytest.raises(SystemExit) as exc:
            tc.main(["--base-ymd", BASE_YMD, "--usernames", USER, "--data-dir", data_dir],
                    client_factory=lambda: client, now=lambda: NOW)
        assert exc.value.code == 2
    assert client.calls == []


@pytest.mark.parametrize("argv", [
    ["--base-ymd", "2026-12-18", "--usernames", USER],
    ["--base-ymd", BASE_YMD, "--usernames", "bad-name!"],
    ["--base-ymd", BASE_YMD, "--usernames", " , "],
    ["--base-ymd", BASE_YMD],                                             # 계정 지정 없음
    ["--base-ymd", BASE_YMD, "--usernames", USER, "--user-list", "1st"],  # 둘 다 줌
])
def test_cli_argument_errors(tmp_path, argv):
    client = FakeProfileClient()
    with pytest.raises(SystemExit) as exc:
        tc.main(argv + ["--data-dir", str(tmp_path / "out")], client_factory=lambda: client, now=lambda: NOW)
    assert exc.value.code == 2
    assert client.calls == []


def test_cli_runs_fallback_without_upload(tmp_path, isolate):
    out = tmp_path / "out"
    client = FakeProfileClient({(USER, None): page([own(T(12, 18, 3)), own(T(12, 10))]),
                                (USER2, None): page([own(T(12, 18, 4), user=USER2), own(T(12, 10), user=USER2)])})

    code = tc.main(["--base-ymd", BASE_YMD, "--usernames", f"{USER},{USER2}", "--data-dir", str(out)],
                   client_factory=lambda: client, now=lambda: NOW)

    assert code == 0
    isolate.assert_not_called()
    assert (out / f"{USER}_posts.json").exists() and (out / f"{USER2}_posts.json").exists()


def test_cli_user_list_and_failure_exit_code(tmp_path, isolate, monkeypatch):
    monkeypatch.setattr(tsp, "TARGET_USERNAMES_2ND", [USER, USER2])
    client = FakeProfileClient({(USER, None): failed(), (USER2, None): failed()})

    code = tc.main(["--base-ymd", BASE_YMD, "--user-list", "2nd", "--data-dir", str(tmp_path / "out")],
                   client_factory=lambda: client, now=lambda: NOW)

    assert code == 1
    assert client.users() == [USER, USER2]
    isolate.assert_not_called()
