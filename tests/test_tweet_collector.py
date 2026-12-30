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
from src.services.tweet_collect_report import AccountFailure, CollectAbort, CollectAborted, CollectReport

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


@pytest.mark.parametrize("args, kwargs, expected_args, expected_kwargs", [
    ((BASE_YMD, True), {}, (BASE_YMD, True), {}),
    ((BASE_YMD, True), {"data_dir": None}, (BASE_YMD, True), {}),
    ((BASE_YMD, True), {"data_dir": "/fake/work"}, (BASE_YMD, True), {"data_dir": "/fake/work"}),
    ((BASE_YMD, True), {"tweet_usernames": ["a"], "data_dir": "/fake/work"},
     (BASE_YMD, True), {"tweet_usernames": ["a"], "data_dir": "/fake/work"}),
    ((BASE_YMD, True, None), {"data_dir": "/fake/work"}, (BASE_YMD, True, None), {"data_dir": "/fake/work"}),
])
def test_cookie_collector_passes_data_dir_only_when_given(args, kwargs, expected_args, expected_kwargs):
    """data_dir 는 None 이 아닐 때만 tweet_scrapper_post.main 에 넘긴다. 주지 않으면 지금의 인자 모양 그대로다."""
    with patch("src.services.tweet_scrapper_post.main") as mock_main:
        tc.CookieTweetCollector().collect(*args, **kwargs)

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


def put_stale_file(path):
    """예전 실행이 남긴 {user}_posts.json 을 만든다"""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('{"data": [{"id": "old"}]}', encoding="utf-8")
    return path


def test_fallback_zero_post_user_removes_stale_file_and_does_not_upload(tmp_path, isolate, caplog):
    """0건 계정은 예전 파일이 남아 있어도 지우고 올리지 않는다. 업로드는 이번에 글이 있는 계정 1회뿐이다 (쿠키 경로와 같음)."""
    stale = put_stale_file(data_path(tmp_path, USER2))
    client = FakeProfileClient({
        (USER, None): page([own(T(12, 18, 3)), own(T(12, 10))]),
        (USER2, None): page([own(T(12, 12), user=USER2)]),
    })
    collector, _ = make_collector(tmp_path, client)

    collector.collect(BASE_YMD, True, tweet_usernames=[USER, USER2])

    assert not stale.exists()
    isolate.assert_called_once_with(str(data_path(tmp_path)), date_str=BASE_YMD)
    assert has_log(caplog, logging.WARNING, f"{USER2}_posts.json 파일이 없습니다!")


@pytest.mark.parametrize("first", [failed(), failed(sf.FETCH_NOT_FOUND, "HTTP 404"), RuntimeError("unexpected")])
def test_fallback_failed_user_stale_file_is_removed(tmp_path, isolate, first):
    """1쪽을 받지 못해 실패한 계정(요청 실패·예상 밖 예외)의 예전 파일도 남지 않고 올라가지 않는다."""
    stale = put_stale_file(data_path(tmp_path))
    client = FakeProfileClient({(USER, None): first})
    collector, _ = make_collector(tmp_path, client)

    with pytest.raises(SystemExit) as exc:
        collector.collect(BASE_YMD, True, USER)

    assert exc.value.code == 1
    assert client.users() == [USER]
    assert not stale.exists()
    isolate.assert_not_called()


def test_fallback_user_with_undeletable_stale_file_fails_without_request_or_upload(tmp_path, isolate, monkeypatch, caplog):
    """예전 파일을 지우지 못한 계정은 요청 없이 실패로 세고 올리지 않는다. 다음 계정은 계속 처리한다."""
    stale = put_stale_file(data_path(tmp_path))
    client = FakeProfileClient({(USER2, None): page([own(T(12, 18, 4), user=USER2)], bottom=None)})
    collector, _ = make_collector(tmp_path, client)
    monkeypatch.setattr(tsp.os, "remove", MagicMock(side_effect=PermissionError("read-only")))

    collector.collect(BASE_YMD, True, tweet_usernames=[USER, USER2])

    assert client.users() == [USER2]
    assert stale.exists()
    isolate.assert_called_once_with(str(data_path(tmp_path, USER2)), date_str=BASE_YMD)
    assert has_log(caplog, logging.WARNING, f"실패한 사용자: {USER})")


def test_fallback_collect_data_dir_argument_overrides_constructor(tmp_path, isolate):
    """collect(data_dir=) 가 생성자의 data_dir 보다 우선한다. 그 호출에만 적용되고, 주지 않은 다음 호출은 생성자의 폴더를 쓴다."""
    work_dir = tmp_path / "work"
    kept = put_stale_file(data_path(tmp_path, USER2))                  # 생성자 폴더의 파일은 건드리지 않는다
    stale = put_stale_file(work_dir / f"{USER2}_posts.json")
    pages = {(USER, None): page([own(T(12, 18, 3)), own(T(12, 10))]), (USER2, None): page([own(T(12, 12), user=USER2)])}
    collector, _ = make_collector(tmp_path, FakeProfileClient(pages))

    collector.collect(BASE_YMD, True, tweet_usernames=[USER, USER2], data_dir=str(work_dir))

    assert os.listdir(work_dir) == [f"{USER}_posts.json"] and not stale.exists()
    isolate.assert_called_once_with(str(work_dir / f"{USER}_posts.json"), date_str=BASE_YMD)
    assert kept.exists() and not data_path(tmp_path).exists()

    collector.collect(BASE_YMD, False, tweet_usernames=[USER, USER2])

    assert read_ids(tmp_path) == [id_for(T(12, 18, 3))]
    assert not kept.exists()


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


# ================================================================== 독립 검증에서 더한 테스트 (단계 D)
# 모두 가짜 조회기·가짜 세션만 쓴다. 고정 입력의 글 본문은 지어낸 글이다.

import requests  # noqa: E402


def reply_with_text(when, text, to_user=USER, user=USER, **kw):
    """본문을 정한 답글 (reply() 는 본문을 정할 수 없어 따로 둠)"""
    return make_status(when, user=user, text=text,
                       replying_to={"screen_name": to_user, "status": "1", "url": f"https://x.com/{to_user}/status/1",
                                    "profile_url": f"https://x.com/{to_user}"}, **kw)


def test_fallback_requests_next_page_when_page_tail_equals_window_start(tmp_path):
    """
    쪽의 마지막 글 시각이 수집 구간 시작과 정확히 같으면(구간 시작은 포함) 다음 쪽에 같은 초의 글이 더 있을 수 있으므로
    더 요청한다. 멈춤 조건은 "구간 시작보다 이름(<)"이지 "같거나 이름(<=)"이 아니다.
    """
    start = T(12, 17, 18)                                   # NOW - 18h
    tail_same_second = own(start, post_id=id_for(start, seq=5))
    next_page_same_second = own(start, post_id=id_for(start, seq=1))
    client = FakeProfileClient({
        (USER, None): page([own(T(12, 18, 3)), tail_same_second], bottom="C1"),
        (USER, "C1"): page([next_page_same_second, own(T(12, 17, 10))], bottom="C2"),
    })
    collector, _ = make_collector(tmp_path, client)

    collector.collect(BASE_YMD, False, USER)

    assert client.calls == [(USER, None), (USER, "C1")]
    assert read_ids(tmp_path) == [id_for(T(12, 18, 3)), id_for(start, seq=5), id_for(start, seq=1)]


def test_fallback_stops_when_page_tail_is_one_second_before_window_start(tmp_path):
    """마지막 글이 구간 시작 1초 전이면 더 요청하지 않는다 (위 테스트와 짝)."""
    client = FakeProfileClient({(USER, None): page([own(T(12, 18, 3)), own(T(12, 17, 17, 59, 59))], bottom="C1")})
    collector, _ = make_collector(tmp_path, client)

    collector.collect(BASE_YMD, False, USER)

    assert client.calls == [(USER, None)]
    assert read_ids(tmp_path) == [id_for(T(12, 18, 3))]


# ------------------------------------------------------------------ 1쪽 맨 위의 오래된 고정 글
# 고정 글은 시각과 관계없이 1쪽 맨 위에 온다. 그 뒤가 모두 리포스트면 고정 글이 "쪽의 마지막 글"로 골라지므로, 그 시각으로
# 멈추면 2쪽의 구간 안 글을 경고 없이 놓친다. 수집 구간 시작은 12-17 18:00Z (NOW - 18h).

PINNED_AT = T(10, 19, 12)                                      # NOW 60일 전
PINNED_LOG = "맨 위 고정 글일 수 있어 그 시각으로 멈추지 않습니다"
PINNED_PAGE_NOTE = "(맨 위 고정 글일 수 있어 멈춤 판정에 쓰지 않음)"


def old_reposts(count=19):
    """원글 시각이 수집 구간보다 이른 리포스트들"""
    return [repost(T(12, 15, 12) - dt.timedelta(hours=i)) for i in range(count)]


def unknown_time_post():
    """작성 시각을 알 수 없는 본인 글 (created_timestamp 없음, 글 id 로도 계산할 수 없음)"""
    return own(PINNED_AT, post_id="abc") | {"created_timestamp": None}


def pinned_logs(caplog):
    return [r for r in collector_records(caplog) if PINNED_LOG in r.getMessage()]


@pytest.mark.parametrize("head", [
    [own(PINNED_AT)],                                                               # 고정 글 하나
    [own(PINNED_AT), reply(T(10, 20, 12), to_user=USER)],                           # 고정 글과 이어 쓴 답글
    [own(PINNED_AT), reply(PINNED_AT, to_user=USER, post_id=id_for(PINNED_AT, 1))],   # 같은 초에 이어 쓴 답글
    [unknown_time_post(), reply(T(10, 20, 12), to_user=USER)],                      # 묶음 안에 시각을 알 수 없는 글
], ids=["pinned", "pinned_thread", "pinned_thread_same_second", "unknown_time_in_thread"])
def test_fallback_old_pinned_post_then_reposts_requests_next_page_and_saves_its_posts(tmp_path, caplog, head):
    """1쪽이 오래된 고정 글(묶음)과 리포스트뿐이면 멈추지 않고 2쪽을 받아 구간 안 글을 파일에 쓴다."""
    client = FakeProfileClient({
        (USER, None): page(head + old_reposts(), bottom="C1"),
        (USER, "C1"): page([own(T(12, 18, 7)), own(T(12, 18, 6)), own(T(12, 16, 20))], bottom="C2"),
    })
    collector, _ = make_collector(tmp_path, client)

    with caplog.at_level(logging.INFO):
        collector.collect(BASE_YMD, False, USER)

    assert client.calls == [(USER, None), (USER, "C1")]
    assert read_ids(tmp_path) == [id_for(T(12, 18, 7)), id_for(T(12, 18, 6))]
    assert not has_log(caplog, logging.WARNING, "[폴백 수집 일부]")               # 2쪽에서 구간 시작까지 받음
    logs = pinned_logs(caplog)
    assert [(r.levelno, r.getMessage().startswith(f"[{USER}] ")) for r in logs] == [(logging.INFO, True)]
    assert page_log(caplog).endswith(PINNED_PAGE_NOTE)
    assert PINNED_PAGE_NOTE not in page_log(caplog, number=2)
    assert "テスト用の投稿" not in caplog.text and "返信の投稿" not in caplog.text    # 로그에 글 본문은 넣지 않는다


@pytest.mark.parametrize("statuses, saved", [
    ([own(T(12, 18, 11)), own(T(12, 17, 16)), repost(T(12, 15))], [T(12, 18, 11)]),
    ([own(PINNED_AT), own(T(12, 18, 11)), own(T(12, 17, 16))], [T(12, 18, 11)]),
    ([own(PINNED_AT), own(T(12, 18, 11)), own(T(12, 17, 16)), repost(T(12, 15))], [T(12, 18, 11)]),
    ([own(PINNED_AT), repost(T(12, 15)), own(T(12, 17, 16))], []),
    ([own(PINNED_AT), repost(T(12, 15)), own(T(12, 17, 16)), repost(T(12, 14))], []),
], ids=["no_pinned", "pinned_then_own", "pinned_then_own_then_repost", "pinned_repost_own", "pinned_repost_own_repost"])
def test_fallback_first_page_still_stops_when_tail_is_not_the_pinned_post(tmp_path, caplog, statuses, saved):
    """
    마지막 글이 고정 글일 수 없으면(앞에서 시각이 줄어드는 곳이 있음, 맨 위에서 이어지지 않음, 뒤에 리포스트가 없음)
    1쪽에서도 지금처럼 요청 1회로 멈춘다.
    """
    client = FakeProfileClient({(USER, None): page(statuses, bottom="C1")})
    collector, _ = make_collector(tmp_path, client)

    with caplog.at_level(logging.INFO):
        collector.collect(BASE_YMD, False, USER)

    assert client.calls == [(USER, None)]
    assert (read_ids(tmp_path) if data_path(tmp_path).exists() else []) == [id_for(when) for when in saved]
    assert has_log(caplog, logging.INFO, "쪽의 마지막 글이 수집 구간 시작보다 일러 더 요청하지 않습니다")
    assert pinned_logs(caplog) == []
    assert PINNED_PAGE_NOTE not in page_log(caplog)


def test_fallback_second_page_with_one_old_post_then_reposts_still_stops(tmp_path, caplog):
    """고정 글은 1쪽에만 온다. 2쪽이 [구간 시작 전 본인 글, 리포스트…] 면 지금처럼 멈춘다."""
    client = FakeProfileClient({
        (USER, None): page([own(T(12, 18, 11))], bottom="C1"),
        (USER, "C1"): page([own(T(12, 16, 20))] + old_reposts(), bottom="C2"),
    })
    collector, _ = make_collector(tmp_path, client)

    with caplog.at_level(logging.INFO):
        collector.collect(BASE_YMD, False, USER)

    assert client.calls == [(USER, None), (USER, "C1")]
    assert read_ids(tmp_path) == [id_for(T(12, 18, 11))]
    assert not has_log(caplog, logging.WARNING, "[폴백 수집 일부]")
    assert pinned_logs(caplog) == []


def test_fallback_pinned_post_then_reposts_at_end_of_list_makes_no_extra_request(tmp_path, caplog):
    """1쪽이 목록 끝(cursor 없음)이면 고정 글 규칙과 관계없이 더 요청하지 않고, 규칙 로그도 남기지 않는다."""
    client = FakeProfileClient({(USER, None): page([own(PINNED_AT)] + old_reposts(3), bottom=None)})
    collector, _ = make_collector(tmp_path, client)

    with caplog.at_level(logging.INFO):
        collector.collect(BASE_YMD, False, USER)

    assert client.calls == [(USER, None)]
    assert has_log(caplog, logging.INFO, "목록 끝(cursor 없음)에 닿았습니다")
    assert not has_log(caplog, logging.WARNING, "[폴백 수집 일부]")
    assert pinned_logs(caplog) == []


def test_fallback_pinned_post_then_only_reposts_until_max_pages_warns_partial(tmp_path, caplog):
    """고정 글 뒤로 최대 쪽 수까지 리포스트뿐이면 구간 시작까지 받았는지 알 수 없으므로 [폴백 수집 일부] 를 남긴다."""
    pages = {(USER, None): page([own(PINNED_AT)] + old_reposts(), bottom="C1")}
    for number in range(2, tc.FALLBACK_MAX_PAGES_PER_USER + 1):
        pages[(USER, f"C{number - 1}")] = page(old_reposts(), bottom=f"C{number}")
    client = FakeProfileClient(pages)
    collector, _ = make_collector(tmp_path, client)

    with caplog.at_level(logging.INFO):
        collector.collect(BASE_YMD, False, USER)

    assert len(client.calls) == tc.FALLBACK_MAX_PAGES_PER_USER
    assert has_log(caplog, logging.WARNING, "[폴백 수집 일부]")
    assert len(pinned_logs(caplog)) == 1


def test_fallback_pinned_rule_is_not_logged_when_first_page_tail_is_inside_window(tmp_path, caplog):
    """1쪽이 [구간 안 본인 글, 리포스트…] 면 원래 다음 쪽을 받는 경우이므로 고정 글 규칙 로그를 남기지 않는다."""
    client = FakeProfileClient({
        (USER, None): page([own(T(12, 18, 11))] + old_reposts(3), bottom="C1"),
        (USER, "C1"): page([own(T(12, 18, 7)), own(T(12, 16, 20))], bottom="C2"),
    })
    collector, _ = make_collector(tmp_path, client)

    with caplog.at_level(logging.INFO):
        collector.collect(BASE_YMD, False, USER)

    assert client.calls == [(USER, None), (USER, "C1")]
    assert read_ids(tmp_path) == [id_for(T(12, 18, 11)), id_for(T(12, 18, 7))]
    assert pinned_logs(caplog) == []
    assert PINNED_PAGE_NOTE not in page_log(caplog)


# ------------------------------------------------------------------ 고정 글 규칙의 경계 (추가 검사)
@pytest.mark.parametrize("statuses", [
    [own(T(10, 19, 12)), repost(T(9, 1))],
    [own(T(10, 19, 12)), reply(T(10, 20, 12), to_user=USER), reply(T(10, 21, 12), to_user=USER), repost(T(12, 15))],
    [own(T(10, 25)), own(T(10, 19), post_id="abc") | {"created_timestamp": None}, own(T(10, 19)), repost(T(12, 15))],
    [own(T(10, 19, 12)), reply(T(10, 20, 12), to_user=USER, ts=123), repost(T(12, 15))],
], ids=["one_repost_older_than_pinned", "pinned_thread_of_three", "unknown_time_beats_decrease", "small_created_timestamp"])
def test_fallback_pinned_rule_edges_request_next_page(tmp_path, statuses):
    """
    리포스트 1건(원글이 고정 글보다 오래됨), 3건 묶음, 시각을 알 수 없는 글과 줄어드는 시각, created_timestamp 가 작게 어긋난 글:
    모두 다음 쪽을 받는다.
    """
    client = FakeProfileClient({
        (USER, None): page(statuses, bottom="C1"),
        (USER, "C1"): page([own(T(12, 18, 7)), own(T(12, 16, 20))], bottom="C2"),
    })
    collector, _ = make_collector(tmp_path, client)

    collector.collect(BASE_YMD, False, USER)

    assert client.calls == [(USER, None), (USER, "C1")]
    assert id_for(T(12, 18, 7)) in read_ids(tmp_path)


def test_fallback_first_page_stops_when_times_decrease_before_the_last_pair(tmp_path):
    """앞쪽에서 시각이 줄어들면 마지막 두 글이 늘어나도 맨 위 묶음이 아니므로 1쪽에서 멈춘다."""
    client = FakeProfileClient({(USER, None): page(
        [own(T(12, 18, 11)), own(T(10, 1)), own(T(10, 2)), repost(T(12, 15))], bottom="C1")})
    collector, _ = make_collector(tmp_path, client)

    collector.collect(BASE_YMD, False, USER)

    assert client.calls == [(USER, None)]


def test_page_tail_bound_treats_empty_reposted_by_as_not_a_repost():
    """reposted_by 가 빈 dict 면 리포스트가 아니다 (classify_status 와 같은 기준)."""
    tail = own(T(12, 16)) | {"reposted_by": {}}

    assert tc.page_tail_bound([own(T(12, 18)), tail]) == int(T(12, 16).timestamp())


# ------------------------------------------------------------------ 파일 형식: 쿠키 경로의 저장 코드와 바이트 비교

def _save_with_cookie_path(monkeypatch, home, user, posts):
    """tweet_scrapper_post.TweetScraper.scrape_user_post 의 저장 코드로 posts 를 쓴다 (브라우저는 가짜, 글 읽기는 posts 를 차례로 돌려줌)"""
    (home / "data").mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(tsp, "pjt_home_path", str(home))
    monkeypatch.setattr(tsp, "time", MagicMock())          # 스크롤 사이 대기 없음
    scraper = tsp.TweetScraper()
    scraper.driver = MagicMock()
    scraper.wait = MagicMock()
    articles = [object() for _ in posts]
    scraper.driver.find_elements.side_effect = lambda by, xpath: list(articles) if "article" in xpath else []

    def extract(article, processed_urls):
        post = posts[articles.index(article)]
        if post["url"] in processed_urls:
            return tsp.POST_STATUS_DUPLICATE, None
        return tsp.POST_STATUS_OK, dict(post)

    monkeypatch.setattr(scraper, "extract_post_data", extract)
    assert scraper.scrape_user_post(user) == len(posts)
    return home / "data" / f"{user}_posts.json"


def test_fallback_file_bytes_equal_cookie_path_save_for_same_posts(tmp_path, monkeypatch):
    """
    폴백이 실제로 만든 글 목록을 쿠키 경로의 저장 코드에 그대로 넣으면 두 파일의 바이트가 같다
    (최상위 키, 글의 키와 순서, indent=4, ensure_ascii=False, 끝 줄바꿈 없음).
    """
    statuses = [
        own(T(12, 18, 9), text="絵文字つき🚀の投稿です。\n二行目 \"引用\" と \\ バックスラッシュ\tタブ", photos=["KeyA1", "KeyB2"]),
        reply_with_text(T(12, 18, 8, 0, 1), "続きの投稿です。$TICK @someone"),
        own(T(12, 18, 7), text="Plain ASCII post with a link https://example.com"),
        own(T(12, 16)),
    ]
    client = FakeProfileClient({(USER, None): page(statuses)})
    collector, _ = make_collector(tmp_path, client)
    collector.collect(BASE_YMD, False, USER)
    fallback_file = data_path(tmp_path)
    with open(fallback_file, "r", encoding="utf-8") as f:
        posts = json.load(f)["data"]
    assert len(posts) == 3

    cookie_file = _save_with_cookie_path(monkeypatch, tmp_path / "cookie_home", USER, posts)

    fallback_bytes = fallback_file.read_bytes()
    assert cookie_file.read_bytes() == fallback_bytes
    assert not fallback_bytes.endswith(b"\n")
    assert "🚀".encode("utf-8") in fallback_bytes and b"\\u" not in fallback_bytes.replace(b"\\\\", b"")


def test_save_user_posts_and_cookie_path_write_same_bytes_for_hand_made_posts(tmp_path, monkeypatch):
    """save_user_posts 와 쿠키 경로 저장 코드에 같은 글 목록(빈 image_urls·여러 장 포함)을 넣으면 바이트가 같다."""
    posts = [
        {"url": f"https://x.com/{USER}/status/3", "id": "3", "created_at": "2026-12-18T09:00:00.000Z",
         "text": "日本語と한국어とEnglish ✨", "image_urls": []},
        {"url": f"https://x.com/{USER}/status/2", "id": "2", "created_at": "2026-12-18T08:00:00.000Z",
         "text": "line1\nline2", "image_urls": ["https://pbs.twimg.com/media/K1?format=jpg&name=large",
                                                "https://pbs.twimg.com/media/K2?format=png&name=large"]},
    ]
    path = tc.save_user_posts(str(tmp_path / "fb"), USER, [dict(p) for p in posts])
    cookie_file = _save_with_cookie_path(monkeypatch, tmp_path / "cookie_home", USER, posts)

    with open(path, "rb") as f:
        assert f.read() == cookie_file.read_bytes()


# ------------------------------------------------------------------ 실패 판정: 잘못된 응답 (실제 조회기 + 가짜 세션)

class _HttpResp:
    def __init__(self, status_code=200, body=None, json_error=False):
        self.status_code = status_code
        self._body = body
        self._json_error = json_error

    def json(self):
        if self._json_error:
            raise ValueError("not json")
        return self._body


def _real_client(responses):
    """(계정, cursor) -> _HttpResp 또는 예외. 실제 FxProfileClient 에 가짜 세션을 넣어 응답 분류까지 실제 코드로 돈다."""
    session = MagicMock()
    session.headers = {}

    def get(url, **kwargs):
        key = (url.split("/")[-2], kwargs.get("params", {}).get("cursor"))
        result = responses[key]
        if isinstance(result, BaseException):
            raise result
        return result

    session.get.side_effect = get
    return RealFxProfileClient(session=session, sleep=lambda s: None, monotonic=lambda: 0.0), session


def _ok_body(statuses, bottom="C1"):
    return {"code": 200, "results": list(statuses), "cursor": {"top": "TOP", "bottom": bottom}}


BAD_RESPONSES = {
    "not_json": _HttpResp(json_error=True),
    "json_array": _HttpResp(body=[1, 2]),
    "no_results": _HttpResp(body={"code": 200, "cursor": {"bottom": "C9"}}),
    "results_not_list": _HttpResp(body={"code": 200, "results": {"a": 1}, "cursor": {"bottom": "C9"}}),
    "results_item_not_dict": _HttpResp(body={"code": 200, "results": [own(T(12, 18, 5)), "odd"],
                                             "cursor": {"bottom": "C9"}}),
    "cursor_missing": _HttpResp(body={"code": 200, "results": [own(T(12, 18, 5))]}),
    "cursor_not_dict": _HttpResp(body={"code": 200, "results": [own(T(12, 18, 5))], "cursor": "C9"}),
    "body_code_500": _HttpResp(body={"code": 500, "results": [], "cursor": {"bottom": "C9"}}),
    "body_code_404": _HttpResp(body={"code": 404, "message": "User not found"}),
    "http_404": _HttpResp(status_code=404),
    "http_429": _HttpResp(status_code=429),
    "http_500": _HttpResp(status_code=500),
    "http_302": _HttpResp(status_code=302),
    "timeout": requests.Timeout("timed out"),
    "connection_error": requests.ConnectionError("refused"),
}


@pytest.mark.parametrize("name", sorted(BAD_RESPONSES))
def test_fallback_bad_first_page_fails_only_that_user_and_batch_continues(tmp_path, isolate, caplog, name):
    """1쪽이 잘못된 응답이면 예외가 새지 않고 그 계정만 실패로 센다. 다음 계정은 받고 업로드하며 배치는 멈추지 않는다."""
    client, session = _real_client({
        (USER, None): BAD_RESPONSES[name],
        (USER2, None): _HttpResp(body=_ok_body([own(T(12, 18, 4), user=USER2), own(T(12, 10), user=USER2)])),
    })
    collector, _ = make_collector(tmp_path, client)

    collector.collect(BASE_YMD, True, tweet_usernames=[USER, USER2])   # SystemExit 없음

    assert session.get.call_count == 2
    assert not data_path(tmp_path).exists()
    assert read_ids(tmp_path, USER2) == [id_for(T(12, 18, 4))]
    isolate.assert_called_once_with(str(data_path(tmp_path, USER2)), date_str=BASE_YMD)
    assert has_log(caplog, logging.WARNING, f"실패한 사용자: {USER})")


@pytest.mark.parametrize("name", sorted(BAD_RESPONSES))
def test_fallback_bad_second_page_keeps_first_page_as_partial(tmp_path, isolate, caplog, name):
    """2쪽이 잘못된 응답이면 1쪽에서 받은 글은 쓰고 올리며 [폴백 수집 일부] WARNING 을 남긴다 (계정 실패 아님)."""
    client, _ = _real_client({
        (USER, None): _HttpResp(body=_ok_body([own(T(12, 18, 6)), own(T(12, 18, 5))], bottom="C1")),
        (USER, "C1"): BAD_RESPONSES[name],
    })
    collector, _ = make_collector(tmp_path, client)

    collector.collect(BASE_YMD, True, USER)

    assert read_ids(tmp_path) == [id_for(T(12, 18, 6)), id_for(T(12, 18, 5))]
    isolate.assert_called_once_with(str(data_path(tmp_path)), date_str=BASE_YMD)
    assert has_log(caplog, logging.WARNING, "[폴백 수집 일부]")
    assert has_log(caplog, logging.INFO, "구간 일부만 받은 계정 1명")


@pytest.mark.parametrize("bottom", [123, ["C2"], {"v": "C2"}, True])
def test_fallback_non_string_bottom_cursor_does_not_raise_and_keeps_first_page(tmp_path, bottom):
    """cursor.bottom 이 문자열이 아니면 예외 없이 목록 끝으로 보고(더 요청하지 않음) 1쪽 글은 쓴다."""
    client, session = _real_client({(USER, None): _HttpResp(body=_ok_body([own(T(12, 18, 6))], bottom=bottom))})
    collector, _ = make_collector(tmp_path, client)

    collector.collect(BASE_YMD, False, USER)

    assert session.get.call_count == 1
    assert read_ids(tmp_path) == [id_for(T(12, 18, 6))]


def test_fallback_client_factory_exception_exits_without_request_or_upload(tmp_path, isolate, caplog):
    factory = MagicMock(side_effect=RuntimeError("cannot build client"))
    collector = tc.FxProfileTweetCollector(client_factory=factory, data_dir=str(tmp_path / "data"), now=lambda: NOW)

    with pytest.raises(SystemExit) as exc:
        collector.collect(BASE_YMD, True, tweet_usernames=[USER, USER2])

    assert exc.value.code == 1
    factory.assert_called_once_with()
    isolate.assert_not_called()
    assert not (tmp_path / "data").exists()
    assert has_log(caplog, logging.ERROR, "FxTwitter 조회기를 만들지 못했습니다")


def test_fallback_posts_missing_timestamp_id_or_author_do_not_break_user(tmp_path, caplog):
    """
    created_timestamp·id 가 없는 본인 글은 검사에 걸려(no_timestamp·invalid_id) 그 글만 건너뛰고 WARNING,
    author 가 없거나 형이 다른 글은 다른 계정 글로 센다. 같은 계정의 다른 글은 쓰고 예외는 새지 않는다.
    """
    good = own(T(12, 18, 6))
    no_ts = own(T(12, 18, 5), text="時刻欄のない投稿の本文")
    del no_ts["created_timestamp"]
    no_id = own(T(12, 18, 4), text="ID欄のない投稿の本文")
    del no_id["id"]
    no_author = own(T(12, 18, 3), text="作者欄のない投稿の本文")
    del no_author["author"]
    bad_author = own(T(12, 18, 2), text="作者欄が文字列の投稿の本文") | {"author": USER}
    client = FakeProfileClient({(USER, None): page([good, no_ts, no_id, no_author, bad_author, own(T(12, 10))])})
    collector, _ = make_collector(tmp_path, client)

    with caplog.at_level(logging.INFO):
        collector.collect(BASE_YMD, False, USER)

    assert read_ids(tmp_path) == [good["id"]]
    warnings = " ".join(r.getMessage() for r in collector_records(caplog, logging.WARNING))
    assert "검사에 걸린 글 2건" in warnings and "no_timestamp" in warnings and "invalid_id" in warnings
    assert "다른 계정 2," in selection_log(caplog)
    for text in ("時刻欄のない", "ID欄のない", "作者欄"):
        assert text not in caplog.text


def test_fallback_first_page_empty_with_cursor_is_partial_success_with_zero_posts(tmp_path, isolate, caplog):
    """1쪽이 빈 쪽인데 cursor 가 있으면 실패가 아니라 0건 성공 + [폴백 수집 일부] WARNING 이다 (단일 계정 배치는 멈추지 않음)."""
    client = FakeProfileClient({(USER, None): page([], bottom="C1")})
    collector, _ = make_collector(tmp_path, client)

    collector.collect(BASE_YMD, True, USER)

    assert client.calls == [(USER, None)]
    assert not data_path(tmp_path).exists()
    assert has_log(caplog, logging.WARNING, "[폴백 수집 일부]")


def test_fallback_first_page_empty_without_cursor_is_covered_zero_posts(tmp_path, caplog):
    client = FakeProfileClient({(USER, None): page([], bottom=None)})
    collector, _ = make_collector(tmp_path, client)

    collector.collect(BASE_YMD, False, USER)

    assert not has_log(caplog, logging.WARNING, "[폴백 수집 일부]")


def test_fallback_mixed_failure_kinds_count_as_consecutive_and_abort(tmp_path, isolate, caplog):
    """요청 실패·예상 밖 예외·파일 쓰기 실패가 이어지면 모두 연속 실패로 세어 세 번째에서 멈추고 네 번째 계정은 요청하지 않는다."""
    users = ["user_a", "user_b", "user_c", "user_d"]
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    (data_dir / "user_c_posts.json").mkdir()                    # 파일로 바꿀 수 없음
    client = FakeProfileClient({
        ("user_a", None): failed(),
        ("user_b", None): RuntimeError("unexpected"),
        ("user_c", None): page([own(T(12, 18, 3), user="user_c"), own(T(12, 10), user="user_c")]),
    })
    collector, _ = make_collector(tmp_path, client)

    with pytest.raises(SystemExit) as exc:
        collector.collect(BASE_YMD, True, tweet_usernames=users)

    assert exc.value.code == 1
    assert client.users() == users[:3]
    isolate.assert_not_called()
    assert has_log(caplog, logging.ERROR, "[폴백 수집 연속 실패]")


def test_fallback_consecutive_failure_threshold_follows_cookie_path_constant(tmp_path, monkeypatch, caplog):
    """연속 실패 기준은 쿠키 경로의 MAX_CONSECUTIVE_SCRAPE_FAILURES 를 그대로 쓴다 (값이 바뀌면 같이 바뀜)."""
    assert tsp.MAX_CONSECUTIVE_SCRAPE_FAILURES == 3
    monkeypatch.setattr(tsp, "MAX_CONSECUTIVE_SCRAPE_FAILURES", 2)
    users = ["user_a", "user_b", "user_c"]
    client = FakeProfileClient({(user, None): failed() for user in users})
    collector, _ = make_collector(tmp_path, client)

    with pytest.raises(SystemExit):
        collector.collect(BASE_YMD, False, tweet_usernames=users)

    assert client.users() == users[:2]


def test_fallback_one_user_list_follows_cookie_path_rules(tmp_path, caplog):
    """목록 모드에 계정이 1명이면 쿠키 경로처럼 0건은 정상, 실패는 전원 실패로 멈춘다."""
    client = FakeProfileClient({(USER, None): page([own(T(12, 10))])})
    make_collector(tmp_path, client)[0].collect(BASE_YMD, False, tweet_usernames=[USER])   # 0건: 멈추지 않음

    client = FakeProfileClient({(USER, None): failed()})
    with pytest.raises(SystemExit):
        make_collector(tmp_path, client)[0].collect(BASE_YMD, False, tweet_usernames=[USER])
    assert has_log(caplog, logging.ERROR, "[폴백 수집 전원 실패]")


def test_fallback_empty_user_list_does_not_request_or_abort(tmp_path, isolate):
    """빈 목록이면 요청·업로드 없이 끝난다 (쿠키 경로 scrape_target_users([]) 와 같이 멈추지 않음)."""
    client = FakeProfileClient()
    make_collector(tmp_path, client)[0].collect(BASE_YMD, True, tweet_usernames=[])

    assert client.calls == []
    isolate.assert_not_called()


def test_fallback_single_user_second_page_failure_is_not_batch_failure(tmp_path, isolate):
    client = FakeProfileClient({(USER, None): page([own(T(12, 18, 3))], bottom="C1"), (USER, "C1"): failed()})
    collector, _ = make_collector(tmp_path, client)

    collector.collect(BASE_YMD, True, USER)

    assert read_ids(tmp_path) == [id_for(T(12, 18, 3))]
    isolate.assert_called_once_with(str(data_path(tmp_path)), date_str=BASE_YMD)


# ------------------------------------------------------------------ 자기 답글: 경계·중복·검사와 함께 있을 때, 로그 수치

def test_fallback_self_replies_at_window_edges(tmp_path):
    """자기 답글도 수집 구간 양 끝(시작·끝과 정확히 같은 시각)은 넣고, 1초 밖은 뺀다."""
    statuses = [
        reply(T(12, 19, 0, 0, 1), to_user=USER),       # 끝 + 1초: 뺌
        reply(T(12, 19), to_user=USER),                # 끝: 넣음
        own(T(12, 18, 3)),
        reply(T(12, 17, 18), to_user=USER),            # 시작: 넣음
        reply(T(12, 17, 17, 59, 59), to_user=USER),    # 시작 - 1초: 뺌 (쪽의 마지막 글이라 더 요청하지 않음)
    ]
    client = FakeProfileClient({(USER, None): page(statuses, bottom="C1")})
    collector, _ = make_collector(tmp_path, client)

    collector.collect(BASE_YMD, False, USER)

    assert client.calls == [(USER, None)]
    assert read_ids(tmp_path) == [id_for(T(12, 19)), id_for(T(12, 18, 3)), id_for(T(12, 17, 18))]


def test_fallback_self_reply_tail_bound_uses_reply_time_for_paging(tmp_path):
    """쪽의 마지막 글이 자기 답글이어도 그 시각으로 멈춤을 판정한다 (구간 안이면 다음 쪽을 받는다)."""
    client = FakeProfileClient({
        (USER, None): page([own(T(12, 18, 3)), reply(T(12, 17, 20), to_user=USER)], bottom="C1"),
        (USER, "C1"): page([reply(T(12, 17, 19), to_user=USER), own(T(12, 17, 1))], bottom="C2"),
    })
    collector, _ = make_collector(tmp_path, client)

    collector.collect(BASE_YMD, False, USER)

    assert client.calls == [(USER, None), (USER, "C1")]
    assert read_ids(tmp_path) == [id_for(T(12, 18, 3)), id_for(T(12, 17, 20)), id_for(T(12, 17, 19))]


def test_fallback_self_reply_conflict_and_time_mismatch_are_skipped_and_not_counted(tmp_path, caplog):
    """
    내용이 다르게 두 번 나온 자기 답글과 시각이 어긋난 자기 답글은 쓰지 않고, 고르기 요약의 "자기 답글 M건 포함" 에도
    넣지 않는다. 쪽 요약의 "그중 자기 답글" 은 분류 건수(구간 밖·중복 포함)다.
    """
    kept = reply(T(12, 18, 9), to_user=USER)
    conflict_first = reply_with_text(T(12, 18, 8), "一つ目の版の続き投稿")
    conflict_second = dict(conflict_first, raw_text={"text": "二つ目の版の続き投稿", "display_text_range": [0, 10],
                                                     "facets": []})
    mismatch = reply_with_text(T(12, 18, 7), "時刻ずれの続き投稿", ts=int(T(12, 18, 7).timestamp()) + 30)
    outside = reply(T(12, 17, 1), to_user=USER)
    client = FakeProfileClient({
        (USER, None): page([kept, conflict_first, mismatch, own(T(12, 18, 6))], bottom="C1"),
        (USER, "C1"): page([conflict_second, outside], bottom="C2"),
    })
    collector, _ = make_collector(tmp_path, client)

    with caplog.at_level(logging.INFO):
        collector.collect(BASE_YMD, False, USER)

    assert read_ids(tmp_path) == [kept["id"], id_for(T(12, 18, 6))]
    assert "답글 3 (그중 자기 답글 3)" in page_log(caplog, number=1)
    assert "답글 2 (그중 자기 답글 2)" in page_log(caplog, number=2)
    assert selection_log(caplog).startswith(f"[{USER}] 고른 글 2건 (자기 답글 1건 포함. 목록 6건: ")
    for text in ("一つ目", "二つ目", "時刻ずれ"):
        assert text not in caplog.text


@pytest.mark.parametrize("name", [
    "sample_user\t", "\nsample_user", "sample_user\u200b", "\uff53ample_user",   # 탭·줄바꿈·폭 없는 공백·전각 s
    "sample_usеr",                                                              # 키릴 е (U+0435)
    "sample_user ", " sample_user", "", "sample-user", "sample_user2", "sample_use",
])
def test_fallback_self_reply_name_lookalikes_are_excluded(tmp_path, name):
    client = FakeProfileClient({(USER, None): page([own(T(12, 18, 5)), reply(T(12, 18, 4), to_user=name),
                                                    own(T(12, 10))])})
    collector, _ = make_collector(tmp_path, client)

    collector.collect(BASE_YMD, False, USER)

    assert read_ids(tmp_path) == [id_for(T(12, 18, 5))]


def test_fallback_self_reply_kelvin_sign_lookalike_is_excluded(tmp_path):
    """lower() 로는 같아지는 켈빈 기호(U+212A)는 자기 답글이 아니다."""
    user = "kanji_user"
    assert "\u212aanji_user".lower() == user
    client = FakeProfileClient({(user, None): page([own(T(12, 18, 5), user=user),
                                                    reply(T(12, 18, 4), user=user, to_user="\u212aanji_user"),
                                                    reply(T(12, 18, 3), user=user, to_user="KANJI_USER"),
                                                    own(T(12, 10), user=user)])})
    collector, _ = make_collector(tmp_path, client)

    collector.collect(BASE_YMD, False, user)

    assert read_ids(tmp_path, user) == [id_for(T(12, 18, 5)), id_for(T(12, 18, 3))]


def test_fallback_self_reply_repost_and_other_author_reply_to_user_are_excluded(tmp_path):
    """자기 답글 모양이어도 리포스트이거나 작성자가 다른 계정이면 넣지 않는다."""
    self_reply_repost = reply(T(12, 18, 4), to_user=USER) | {"reposted_by": {"screen_name": USER, "id": "999"}}
    other_author = reply(T(12, 18, 3), user="other_user", to_user=USER)
    client = FakeProfileClient({(USER, None): page([own(T(12, 18, 5)), self_reply_repost, other_author,
                                                    own(T(12, 10))])})
    collector, _ = make_collector(tmp_path, client)

    collector.collect(BASE_YMD, False, USER)

    assert read_ids(tmp_path) == [id_for(T(12, 18, 5))]


def test_fallback_constructor_rejects_non_bool_self_reply_switch_before_any_request():
    for value in ("true", "", 0, 1, 0.0, None, [], [True], object()):
        with pytest.raises(ValueError):
            tc.FxProfileTweetCollector(client_factory=lambda: FakeProfileClient(), include_self_replies=value)
    for value in (True, False):
        assert tc.FxProfileTweetCollector(client_factory=lambda: None).include_self_replies is True
        assert tc.FxProfileTweetCollector(client_factory=lambda: None,
                                          include_self_replies=value).include_self_replies is value


def test_collect_user_recent_passes_self_reply_switch_to_select_posts(monkeypatch):
    """collect_user_recent 는 include_self_replies 를 select_posts 에 그대로 넘기고 include_replies 는 늘 False 다."""
    seen = []
    original = sf.select_posts

    def spy(*args, **kwargs):
        seen.append((args[4] if len(args) > 4 else kwargs.get("include_replies"), kwargs.get("include_self_replies")))
        return original(*args, **kwargs)

    monkeypatch.setattr(sf, "select_posts", spy)
    start, end = tc.daily_window(BASE_YMD, NOW)
    for flag in (True, False):
        client = FakeProfileClient({(USER, None): page([own(T(12, 18, 3))], bottom=None)})
        tc.collect_user_recent(client, USER, start, end, include_self_replies=flag)
    assert seen == [(False, True), (False, False)]


def test_fallback_empty_string_username_means_user_list_like_cookie_path(tmp_path, monkeypatch):
    """tweet_username 이 빈 문자열이면 tweet_scrapper_post.main(`if tweet_username:`) 처럼 단일 계정이 아니라 목록 모드다."""
    monkeypatch.setattr(tsp, "TARGET_USERNAMES", [USER, USER2])
    client = FakeProfileClient({(USER, None): page([own(T(12, 18, 3))], bottom=None),
                                (USER2, None): page([own(T(12, 18, 4), user=USER2)], bottom=None)})

    make_collector(tmp_path, client)[0].collect(BASE_YMD, False, "")

    assert client.users() == [USER, USER2]


# ------------------------------------------------------------------ 기본 시각, 계정 이름·순서, CLI 폴더 검사

def test_fallback_default_now_is_current_utc_time():
    """now 를 주지 않으면 시간대가 UTC 인 현재 시각을 쓴다 (KST 등으로 어긋나면 수집 구간이 밀려 글을 놓침)."""
    before = dt.datetime.now(UTC)
    value = tc.FxProfileTweetCollector(client_factory=lambda: None).now()
    after = dt.datetime.now(UTC)

    assert value.utcoffset() == dt.timedelta(0)
    assert before <= value <= after


def test_fallback_keeps_user_order_and_letter_case_in_requests_and_file_names(tmp_path, isolate):
    """계정은 받은 순서대로 처리하고, 요청·파일·업로드 이름은 받은 대소문자 그대로다 (요약기가 같은 이름의 파일을 읽음)."""
    users = ["Zeta_User", "alpha_user", "MidUser"]
    pages = {(user, None): page([own(T(12, 18, 3), user=user)], bottom=None) for user in users}
    client = FakeProfileClient(pages)
    make_collector(tmp_path, client)[0].collect(BASE_YMD, True, tweet_usernames=users)

    assert client.users() == users
    assert [c.args[0] for c in isolate.call_args_list] == [str(data_path(tmp_path, user)) for user in users]

    client = FakeProfileClient(pages)
    make_collector(tmp_path / "single", client)[0].collect(BASE_YMD, False, "Zeta_User")
    assert client.users() == ["Zeta_User"]
    assert os.listdir(tmp_path / "single" / "data") == ["Zeta_User_posts.json"]


def test_cli_rejects_symlink_to_project_data_dir(tmp_path, monkeypatch):
    """--data-dir 가 프로젝트 data/ 를 가리키는 심볼릭 링크여도 인자 오류다 (일일 배치 파일을 덮어쓰지 않게)."""
    home = tmp_path / "home"
    (home / "data").mkdir(parents=True)
    link = tmp_path / "link"
    link.symlink_to(home / "data", target_is_directory=True)
    monkeypatch.setattr(tc, "pjt_home_path", str(home))
    client = FakeProfileClient()

    with pytest.raises(SystemExit) as exc:
        tc.main(["--base-ymd", BASE_YMD, "--usernames", USER, "--data-dir", str(link)],
                client_factory=lambda: client, now=lambda: NOW)

    assert exc.value.code == 2
    assert client.calls == []


# ================================================================== 작업 폴더·예전 파일 삭제 (독립 검증)

def test_fallback_stale_file_is_gone_before_first_request_of_each_user(tmp_path):
    """계정마다 첫 요청을 보내는 시점에 그 계정의 예전 파일은 이미 없고, 아직 차례가 아닌 계정의 파일은 남아 있다."""
    first, second = put_stale_file(data_path(tmp_path)), put_stale_file(data_path(tmp_path, USER2))
    seen = []

    class CheckingClient(FakeProfileClient):
        def fetch_page(self, handle, cursor=None):
            seen.append((handle, first.exists(), second.exists()))
            return super().fetch_page(handle, cursor)

    client = CheckingClient({(USER, None): page([own(T(12, 16))]),
                             (USER2, None): page([own(T(12, 16), user=USER2)])})
    collector, _ = make_collector(tmp_path, client)

    with pytest.raises(SystemExit):                          # 2명 이상인데 합계 0건
        collector.collect(BASE_YMD, False, tweet_usernames=[USER, USER2])

    assert seen == [(USER, False, True), (USER2, False, False)]


def test_fallback_single_user_zero_posts_removes_stale_file_without_error(tmp_path, isolate):
    """단일 계정 모드의 0건은 정상 종료이고, 예전 파일은 지워지며 올리지 않는다."""
    stale = put_stale_file(data_path(tmp_path))
    collector, _ = make_collector(tmp_path, FakeProfileClient({(USER, None): page([own(T(12, 16))])}))

    collector.collect(BASE_YMD, True, USER)

    assert not stale.exists()
    isolate.assert_not_called()


def test_fallback_save_failure_removes_stale_file_and_does_not_upload(tmp_path, isolate, monkeypatch):
    """저장(교체)에 실패한 계정은 예전 파일도 임시 파일도 남지 않고 올라가지 않는다. 다음 계정은 저장하고 올린다."""
    stale = put_stale_file(data_path(tmp_path))
    real_replace = os.replace

    def replace(src, dst):
        if str(dst) == str(stale):
            raise OSError("disk full")
        return real_replace(src, dst)

    monkeypatch.setattr(os, "replace", replace)
    client = FakeProfileClient({(USER, None): page([own(T(12, 18, 3)), own(T(12, 10))]),
                                (USER2, None): page([own(T(12, 18, 4), user=USER2)], bottom=None)})
    collector, _ = make_collector(tmp_path, client)

    collector.collect(BASE_YMD, True, tweet_usernames=[USER, USER2])

    assert os.listdir(tmp_path / "data") == [f"{USER2}_posts.json"]
    isolate.assert_called_once_with(str(data_path(tmp_path, USER2)), date_str=BASE_YMD)


def test_fallback_keeps_files_of_accounts_outside_the_run(tmp_path, isolate):
    """이번 대상이 아닌 계정의 파일(이름이 앞부분만 같은 것 포함)과 다른 산출물은 건드리지 않는다."""
    kept = [put_stale_file(data_path(tmp_path, name)) for name in (USER2, f"{USER}2", f"x_{USER}")]
    kept.append(put_stale_file(tmp_path / "data" / "summarized_posts.json"))
    before = [path.read_bytes() for path in kept]
    collector, _ = make_collector(tmp_path, FakeProfileClient({(USER, None): page([own(T(12, 16))])}))

    collector.collect(BASE_YMD, True, USER)

    assert [path.read_bytes() for path in kept] == before


def test_fallback_default_data_dir_is_module_project_data(tmp_path, monkeypatch, isolate):
    """data_dir 를 생성자와 collect 어디에도 주지 않으면 {tweet_collector.pjt_home_path}/data 를 쓴다."""
    monkeypatch.setattr(tc, "pjt_home_path", str(tmp_path))
    monkeypatch.setattr(tsp, "pjt_home_path", str(tmp_path / "other_home"))
    stale = put_stale_file(data_path(tmp_path, USER2))
    client = FakeProfileClient({(USER, None): page([own(T(12, 18, 3)), own(T(12, 10))]),
                                (USER2, None): page([own(T(12, 16), user=USER2)])})
    collector = tc.FxProfileTweetCollector(client_factory=lambda: client, now=lambda: NOW)

    collector.collect(BASE_YMD, True, tweet_usernames=[USER, USER2])

    assert not stale.exists()
    assert os.listdir(tmp_path / "data") == [f"{USER}_posts.json"]
    isolate.assert_called_once_with(str(data_path(tmp_path)), date_str=BASE_YMD)


# ================================================================== 예전 파일을 지우지 않는 설정 (remove_stale_files, 로컬 확인 CLI)

USER3 = "third_user"


def test_cli_keeps_existing_files_and_overwrites_only_accounts_with_posts(tmp_path, isolate):
    """로컬 확인 CLI 는 --data-dir 의 기존 파일을 지우지 않는다: 0건·요청 실패 계정은 내용까지 그대로, 글이 있는 계정만 덮어쓴다."""
    out = tmp_path / "out"
    files = {user: put_stale_file(out / f"{user}_posts.json") for user in (USER, USER2, USER3)}
    before = {user: path.read_bytes() for user, path in files.items()}
    seen = []

    class CheckingClient(FakeProfileClient):
        def fetch_page(self, handle, cursor=None):
            seen.append((handle, files[handle].exists()))
            return super().fetch_page(handle, cursor)

    client = CheckingClient({(USER, None): page([own(T(12, 18, 3)), own(T(12, 10))]),
                             (USER2, None): page([own(T(12, 16), user=USER2)]),      # 구간 안 글 없음
                             (USER3, None): failed()})

    code = tc.main(["--base-ymd", BASE_YMD, "--usernames", f"{USER},{USER2},{USER3}", "--data-dir", str(out)],
                   client_factory=lambda: client, now=lambda: NOW)

    assert code == 0
    assert seen == [(USER, True), (USER2, True), (USER3, True)]            # 요청을 보내는 시점에도 지워져 있지 않다
    assert [post["id"] for post in json.loads(files[USER].read_text(encoding="utf-8"))["data"]] == [id_for(T(12, 18, 3))]
    assert {user: files[user].read_bytes() for user in (USER2, USER3)} == {user: before[user] for user in (USER2, USER3)}
    isolate.assert_not_called()


@pytest.mark.parametrize("make_result", [lambda user: failed(), lambda user: page([own(T(12, 16), user=user)])],
                         ids=["all_failed", "all_zero_posts"])
def test_cli_keeps_existing_files_when_collection_ends_with_failure(tmp_path, isolate, make_result):
    """전원 실패·합계 0건으로 종료 코드 1 이 되어도 --data-dir 의 기존 파일은 그대로 남는다."""
    out = tmp_path / "out"
    files = [put_stale_file(out / f"{user}_posts.json") for user in (USER, USER2)]
    before = [path.read_bytes() for path in files]
    client = FakeProfileClient({(user, None): make_result(user) for user in (USER, USER2)})

    code = tc.main(["--base-ymd", BASE_YMD, "--usernames", f"{USER},{USER2}", "--data-dir", str(out)],
                   client_factory=lambda: client, now=lambda: NOW)

    assert code == 1
    assert client.users() == [USER, USER2]
    assert [path.read_bytes() for path in files] == before
    isolate.assert_not_called()


def test_fallback_remove_stale_files_false_keeps_files_in_collect_data_dir(tmp_path, isolate):
    """remove_stale_files=False 면 collect(data_dir=) 로 준 폴더에서도 0건·실패 계정의 기존 파일을 지우지 않는다."""
    work_dir = tmp_path / "work"
    files = [put_stale_file(work_dir / f"{user}_posts.json") for user in (USER2, USER3)]
    before = [path.read_bytes() for path in files]
    client = FakeProfileClient({(USER, None): page([own(T(12, 18, 3)), own(T(12, 10))]),
                                (USER2, None): page([own(T(12, 16), user=USER2)]),
                                (USER3, None): failed()})
    collector, _ = make_collector(tmp_path, client, remove_stale_files=False)

    collector.collect(BASE_YMD, False, tweet_usernames=[USER, USER2, USER3], data_dir=str(work_dir))

    assert [path.read_bytes() for path in files] == before
    assert sorted(os.listdir(work_dir)) == sorted(f"{user}_posts.json" for user in (USER, USER2, USER3))
    assert not (tmp_path / "data").exists()


def test_select_collector_fallback_removes_stale_files_by_default(tmp_path, isolate, monkeypatch):
    """일일 배치가 쓰는 select_collector() 의 폴백 수집기는 0건·실패 계정의 예전 파일을 지우고 올리지 않는다 (기본값 고정)."""
    work_dir = tmp_path / "work"
    for user in (USER2, USER3):
        put_stale_file(work_dir / f"{user}_posts.json")
    client = FakeProfileClient({(USER, None): page([own(T(12, 18, 3)), own(T(12, 10))]),
                                (USER2, None): page([own(T(12, 16), user=USER2)]),
                                (USER3, None): failed()})
    monkeypatch.setattr(sf, "FxProfileClient", lambda: client)
    collector = tc.select_collector({tc.TWEET_COLLECTOR_ENV: "fxtwitter"})
    collector.now = lambda: NOW

    collector.collect(BASE_YMD, True, tweet_usernames=[USER, USER2, USER3], data_dir=str(work_dir))

    assert collector.remove_stale_files is True
    assert os.listdir(work_dir) == [f"{USER}_posts.json"]
    isolate.assert_called_once_with(str(work_dir / f"{USER}_posts.json"), date_str=BASE_YMD)


@pytest.mark.parametrize("value", [None, 0, 1, "false"])
def test_fallback_constructor_rejects_non_bool_remove_stale_files(value):
    with pytest.raises(ValueError, match="remove_stale_files"):
        tc.FxProfileTweetCollector(remove_stale_files=value)


def test_cli_keeps_existing_file_of_account_with_unexpected_error(tmp_path, isolate):
    """로컬 확인 CLI: 처리 중 예상 밖 예외가 난 계정의 기존 파일도 내용까지 그대로 남고, 다음 계정은 이번 내용으로 덮인다."""
    out = tmp_path / "out"
    broken = put_stale_file(out / f"{USER}_posts.json")
    updated = put_stale_file(out / f"{USER2}_posts.json")
    before = broken.read_bytes()
    client = FakeProfileClient({(USER, None): RuntimeError("unexpected"),
                                (USER2, None): page([own(T(12, 18, 4), user=USER2), own(T(12, 10), user=USER2)])})

    code = tc.main(["--base-ymd", BASE_YMD, "--usernames", f"{USER},{USER2}", "--data-dir", str(out)],
                   client_factory=lambda: client, now=lambda: NOW)

    assert code == 0
    assert client.users() == [USER, USER2]
    assert broken.read_bytes() == before
    assert [post["id"] for post in json.loads(updated.read_text(encoding="utf-8"))["data"]] == [id_for(T(12, 18, 4))]
    assert sorted(os.listdir(out)) == sorted([broken.name, updated.name])
    isolate.assert_not_called()


def test_cli_keeps_existing_files_when_consecutive_failures_abort(tmp_path, isolate):
    """로컬 확인 CLI: 연속 실패로 중단돼도 시도한 계정과 시도하지 않은 계정의 기존 파일이 모두 그대로 남는다."""
    out = tmp_path / "out"
    users = [f"fake_user_{n}" for n in range(tsp.MAX_CONSECUTIVE_SCRAPE_FAILURES + 1)]
    files = [put_stale_file(out / f"{user}_posts.json") for user in users]
    before = [path.read_bytes() for path in files]
    client = FakeProfileClient({(user, None): failed() for user in users[:-1]})

    code = tc.main(["--base-ymd", BASE_YMD, "--usernames", ",".join(users), "--data-dir", str(out)],
                   client_factory=lambda: client, now=lambda: NOW)

    assert code == 1
    assert client.users() == users[:-1]
    assert [path.read_bytes() for path in files] == before


def test_cli_keeps_existing_file_when_overwrite_fails(tmp_path, isolate, monkeypatch):
    """로컬 확인 CLI: 글이 있어도 덮어쓰기(임시 파일 교체)가 실패하면 기존 파일이 그대로 남고 임시 파일도 남지 않는다."""
    out = tmp_path / "out"
    stale = put_stale_file(out / f"{USER}_posts.json")
    before = stale.read_bytes()
    client = FakeProfileClient({(USER, None): page([own(T(12, 18, 3)), own(T(12, 10))])})
    replace = MagicMock(side_effect=OSError("disk full"))
    monkeypatch.setattr(os, "replace", replace)

    code = tc.main(["--base-ymd", BASE_YMD, "--usernames", USER, "--data-dir", str(out)],
                   client_factory=lambda: client, now=lambda: NOW)

    assert code == 1
    replace.assert_called_once()
    assert stale.read_bytes() == before
    assert os.listdir(out) == [stale.name]


@pytest.mark.parametrize("batch", ["run_tweet_batch", "run_tweet_2nd_batch", "run_tweet_single_user_batch"])
def test_daily_batch_fallback_collector_still_removes_stale_files(tmp_path, isolate, monkeypatch, batch):
    """
    src/main.py 의 배치 함수가 쓰는 폴백 수집기는 작업 폴더의 0건·실패 계정 예전 파일을 지우고 올리지 않는다.
    (로컬 확인 CLI 만 지우지 않는다. 요약·건수 집계는 가짜)
    """
    from src import main as app_main

    work_dir = tmp_path / "work"
    now = dt.datetime.now(dt.timezone.utc)
    recent, old = now - dt.timedelta(hours=1), now - dt.timedelta(hours=30)
    monkeypatch.setenv(tc.TWEET_COLLECTOR_ENV, "fxtwitter")
    monkeypatch.setenv(app_main.BATCH_WORK_DIR_ENV, str(work_dir))
    monkeypatch.setattr(tsp, "TARGET_USERNAMES", [USER, USER2, USER3])
    monkeypatch.setattr(tsp, "TARGET_USERNAMES_2ND", [USER, USER2, USER3])
    monkeypatch.setattr(app_main.tweet_summarizer, "main", MagicMock())
    monkeypatch.setattr(app_main, "count_tweet_posts", MagicMock())

    if batch == "run_tweet_single_user_batch":
        stale = [put_stale_file(work_dir / f"{USER2}_posts.json")]
        client = FakeProfileClient({(USER2, None): page([own(old, user=USER2)])})
        monkeypatch.setattr(sf, "FxProfileClient", lambda: client)

        app_main.run_tweet_single_user_batch(None, USER2)

        assert not stale[0].exists()
        assert os.listdir(work_dir) == []
        isolate.assert_not_called()
        return

    for user in (USER, USER2, USER3):
        put_stale_file(work_dir / f"{user}_posts.json")
    client = FakeProfileClient({(USER, None): page([own(recent), own(old)]),
                                (USER2, None): page([own(old, user=USER2)]),
                                (USER3, None): failed()})
    monkeypatch.setattr(sf, "FxProfileClient", lambda: client)

    getattr(app_main, batch)()

    assert os.listdir(work_dir) == [f"{USER}_posts.json"]
    saved = json.loads((work_dir / f"{USER}_posts.json").read_text(encoding="utf-8"))["data"]
    assert [post["id"] for post in saved] == [id_for(recent)]
    assert isolate.call_count == 1
    assert isolate.call_args.args == (str(work_dir / f"{USER}_posts.json"),)


# ================================================================== 수집 보고 (CollectReport 반환, 중단은 CollectAborted)

def ok_page(user, *hours):
    """구간 안의 글 여러 건과 목록 끝 (구간 전체를 받은 계정)"""
    return page([own(T(12, 18, hour), user=user) for hour in hours], bottom=None)


def collect_aborted(collector, *args, **kwargs) -> CollectReport:
    """collect 가 CollectAborted(SystemExit 하위, code 1)로 끝나는 것을 확인하고 보고를 돌려준다"""
    with pytest.raises(SystemExit) as exc:
        collector.collect(*args, **kwargs)

    assert isinstance(exc.value, CollectAborted)
    assert exc.value.code == 1
    report = exc.value.report
    assert report.collector == "fxtwitter"
    assert str(exc.value) == report.abort.reason
    assert report.abort.reason and "\n" not in report.abort.reason and len(report.abort.reason) <= 200
    assert all(f.reason and "\n" not in f.reason and len(f.reason) <= 120 for f in report.failed)
    return report


@pytest.mark.parametrize("args, kwargs", [
    ((BASE_YMD, True), {}),
    ((BASE_YMD, True), {"tweet_usernames": ["a", "b"], "data_dir": "/fake/work"}),
    ((BASE_YMD, True, "fake_user"), {"data_dir": "/fake/work"}),
])
def test_cookie_collector_returns_main_result_unchanged(args, kwargs):
    """쿠키 수집기는 tweet_scrapper_post.main 의 반환값을 그대로 돌려주고, 호출 인자는 지금과 같다."""
    report = CollectReport(collector="cookie", targets=["a"])
    with patch("src.services.tweet_scrapper_post.main", return_value=report) as mock_main:
        assert tc.CookieTweetCollector().collect(*args, **kwargs) is report

    mock_main.assert_called_once_with(*args, **kwargs)


def test_cookie_collector_propagates_collect_aborted_with_report():
    """main 이 올린 CollectAborted 는 보고를 실은 채 그대로 올라간다."""
    aborted = CollectAborted(CollectReport(collector="cookie", targets=["a"], abort=CollectAbort("login", "사유")))
    with patch("src.services.tweet_scrapper_post.main", side_effect=aborted):
        with pytest.raises(SystemExit) as exc:
            tc.CookieTweetCollector().collect(BASE_YMD, True)

    assert exc.value is aborted


def test_fallback_returns_report_with_partial_accounts(tmp_path, caplog):
    """전원 성공: 구간 일부만 받은 계정은 partial 에 담기고, 건수가 '수집 결과:' 줄과 같다."""
    client = FakeProfileClient({(USER, None): ok_page(USER, 3, 2),
                                (USER2, None): page([own(T(12, 18, 5), user=USER2)], bottom="C1"),
                                (USER2, "C1"): failed(),
                                (USER3, None): page([own(T(12, 10), user=USER3)], bottom=None)})
    collector, _ = make_collector(tmp_path, client)

    report = collector.collect(BASE_YMD, True, tweet_usernames=[USER, USER2, USER3])

    assert report == CollectReport(collector="fxtwitter", targets=[USER, USER2, USER3],
                                   succeeded=[USER, USER2, USER3], total_posts=3, partial=[USER2])
    assert report.failed == [] and report.abort is None and report.not_attempted == []
    assert has_log(caplog, logging.INFO, f"수집 결과: 대상 3명, 성공 3명, 실패 0명 (실패한 사용자: 없음), 게시글 합계 3건 "
                                         f"(폴백 FxTwitter, 구간 일부만 받은 계정 1명: {USER2})")


@pytest.mark.parametrize("result, reason", [
    (failed(), "request_failed 1쪽 요청 실패 (HTTP 503)"),
    (failed(sf.FETCH_NOT_FOUND, "HTTP 404"), "account_not_found 1쪽 계정 없음으로 보이는 응답 (HTTP 404)"),
    (RuntimeError("unexpected\nsecond line"), "unexpected_error RuntimeError: unexpected second line"),
    (failed(detail="x" * 500), "request_failed 1쪽 요청 실패 (" + "x" * 94 + "…"),
])
def test_fallback_report_has_failed_account_with_stop_reason(tmp_path, caplog, result, reason):
    """실패한 계정의 사유는 멈춘 이유와 상세를 이은 한 줄(120자 이하)이다. 나머지 계정은 성공으로 담긴다."""
    client = FakeProfileClient({(USER, None): result, (USER2, None): ok_page(USER2, 4)})
    collector, _ = make_collector(tmp_path, client)

    report = collector.collect(BASE_YMD, False, tweet_usernames=[USER, USER2])

    assert report.failed == [AccountFailure(USER, reason)]
    assert len(report.failed[0].reason) <= 120
    assert (report.succeeded, report.total_posts, report.abort) == ([USER2], 1, None)
    assert has_log(caplog, logging.ERROR, f"[{USER}] 님의 게시글 수집이 실패해 건너뜁니다. (연속 실패 1/3, 폴백 FxTwitter): ")


def test_fallback_failed_account_without_detail_uses_stop_reason_only(tmp_path, monkeypatch):
    """상세가 없으면 멈춘 이유만 적는다 (None 이나 끝 공백이 남지 않음)."""
    results = {USER: tc.UserFallbackResult(user=USER, ok=False, posts=[], pages=0, covered=False, stop_reason="request_failed"),
               USER2: tc.UserFallbackResult(user=USER2, ok=True, posts=[], pages=1, covered=True, stop_reason="covered")}
    monkeypatch.setattr(tc, "collect_user_recent", lambda client, user, *args, **kwargs: results[user])
    monkeypatch.setattr(tc, "save_user_posts", lambda data_dir, user, posts: None)
    collector, _ = make_collector(tmp_path, FakeProfileClient())

    report = collect_aborted(collector, BASE_YMD, False, tweet_usernames=[USER, USER2])

    assert report.failed == [AccountFailure(USER, "request_failed")]


def test_fallback_consecutive_failures_abort_has_report(tmp_path, caplog):
    """연속 실패 중단: 그때까지의 성공·일부·실패 계정과 남은 계정을 합치면 대상 목록과 같다. ERROR 로그는 그대로다."""
    users = [USER, "user_a", "user_b", "user_c", "user_d"]
    client = FakeProfileClient({(USER, None): page([own(T(12, 18, 3))], bottom="C1"), (USER, "C1"): failed(),
                                **{(user, None): failed() for user in users[1:4]}})
    collector, _ = make_collector(tmp_path, client)

    report = collect_aborted(collector, BASE_YMD, False, tweet_usernames=users)

    assert report.abort == CollectAbort("consecutive_failures", "연속 3명의 게시글 수집이 실패했습니다")
    assert (report.succeeded, report.partial, report.failed_users) == ([USER], [USER], users[1:4])
    assert report.not_attempted == ["user_d"]
    assert report.succeeded + report.failed_users + report.not_attempted == report.targets == users
    assert report.total_posts == 1
    assert [r.getMessage() for r in collector_records(caplog, logging.ERROR)][-1] == \
        "[폴백 수집 연속 실패] 연속 3명의 게시글 수집이 실패했습니다. FxTwitter 서비스 상태를 확인해 주세요."


@pytest.mark.parametrize("make_pages, target, abort, failed_users, tag", [
    (lambda: {(USER, None): failed(), (USER2, None): failed()}, {"tweet_usernames": [USER, USER2]},
     CollectAbort("all_failed", "대상 2명 전원의 게시글 수집이 실패했습니다"), [USER, USER2], "[폴백 수집 전원 실패]"),
    (lambda: {(USER, None): page([], bottom=None), (USER2, None): page([], bottom=None)},
     {"tweet_usernames": [USER, USER2]},
     CollectAbort("zero_posts", "대상 2명에서 수집된 게시글이 0건입니다"), [], "[폴백 수집 게시글 0건]"),
    (lambda: {(USER, None): failed()}, {"tweet_username": USER},
     CollectAbort("single_user_failed", f"[{USER}] 님의 게시글 수집이 실패했습니다 (request_failed)"), [USER],
     "[폴백 수집 실패]"),
], ids=["all_failed", "zero_posts", "single_user"])
def test_fallback_abort_kinds_and_unchanged_error_logs(tmp_path, caplog, make_pages, target, abort, failed_users, tag):
    """전원 실패·게시글 0건·단일 계정 실패의 종류와 사유. 사유에는 로그의 머리말과 서비스 확인 안내가 없다."""
    client = FakeProfileClient(make_pages())
    collector, _ = make_collector(tmp_path, client)

    report = collect_aborted(collector, BASE_YMD, False, **target)

    targets = target.get("tweet_usernames") or [USER]
    assert report.abort == abort
    assert report.targets == targets and report.failed_users == failed_users
    assert report.succeeded == [user for user in targets if user not in failed_users]
    assert (report.total_posts, report.not_attempted) == (0, [])
    assert [r.getMessage() for r in collector_records(caplog, logging.ERROR)][-1] == \
        f"{tag} {abort.reason}. FxTwitter 서비스 상태를 확인해 주세요."


@pytest.mark.parametrize("base_ymd, reason, log", [
    ("2026-12-18", "기준 일자(base_ymd)가 yyyymmdd 형식이 아닙니다",
     "[폴백 수집기] 기준 일자(base_ymd)가 yyyymmdd 형식이 아닙니다: '2026-12-18' ("),
    (None, "기준 일자(base_ymd)가 yyyymmdd 형식이 아닙니다",
     "[폴백 수집기] 기준 일자(base_ymd)가 yyyymmdd 형식이 아닙니다: None ("),
    ("20261201", "수집 구간 시작이 끝보다 늦습니다", "[폴백 수집기] 수집 구간 시작(2026-12-17 18:00:00)이 끝("),
])
def test_fallback_base_ymd_errors_are_unexpected_aborts(tmp_path, caplog, base_ymd, reason, log):
    """기준 일자 형식 오류와 구간 오류는 unexpected 이고 사유는 정해진 문구다. 수집을 시작하지 않는다."""
    client = FakeProfileClient()
    collector, factory = make_collector(tmp_path, client)

    report = collect_aborted(collector, base_ymd, False, tweet_usernames=[USER, USER2])

    assert report.abort == CollectAbort("unexpected", reason)
    assert report.succeeded == [] and report.failed == [] and report.total_posts == 0
    assert client.calls == []
    factory.assert_not_called()
    errors = [r.getMessage() for r in collector_records(caplog, logging.ERROR)]
    assert len(errors) == 1 and errors[0].startswith(log)


def test_fallback_client_factory_error_is_unexpected_abort(tmp_path, caplog):
    """조회기 생성 실패는 unexpected 이고, 사유에는 예외 클래스 이름만 넣는다. 대상은 모두 미수집으로 남는다."""
    factory = MagicMock(side_effect=RuntimeError("cannot build client"))
    collector = tc.FxProfileTweetCollector(client_factory=factory, data_dir=str(tmp_path / "data"), now=lambda: NOW)

    report = collect_aborted(collector, BASE_YMD, True, tweet_usernames=[USER, USER2])

    assert report.abort == CollectAbort("unexpected", "FxTwitter 조회기를 만들지 못했습니다 (RuntimeError)")
    assert report.targets == report.not_attempted == [USER, USER2]
    errors = collector_records(caplog, logging.ERROR)
    assert [r.getMessage() for r in errors] == ["[폴백 수집기] FxTwitter 조회기를 만들지 못했습니다: cannot build client"]
    assert errors[0].exc_info is not None


def test_fallback_single_user_and_empty_list_return_report(tmp_path):
    """단일 계정 모드(0건 포함)와 빈 목록도 정상 종료면 보고를 돌려준다."""
    client = FakeProfileClient({(USER, None): ok_page(USER, 3), (USER2, None): page([], bottom=None)})
    collector, _ = make_collector(tmp_path, client)

    assert collector.collect(BASE_YMD, False, USER, tweet_usernames=[USER2]) == \
        CollectReport(collector="fxtwitter", targets=[USER], succeeded=[USER], total_posts=1)
    assert collector.collect(BASE_YMD, False, USER2) == \
        CollectReport(collector="fxtwitter", targets=[USER2], succeeded=[USER2])
    assert collector.collect(BASE_YMD, False, tweet_usernames=[]) == CollectReport(collector="fxtwitter", targets=[])


def test_fallback_report_does_not_share_target_list(tmp_path, monkeypatch):
    """보고의 대상 목록은 복사본이라, 보고를 고쳐도 TARGET_USERNAMES 나 넘긴 목록이 바뀌지 않는다."""
    monkeypatch.setattr(tsp, "TARGET_USERNAMES", [USER])
    client = FakeProfileClient({(USER, None): ok_page(USER, 3)})
    given = [USER]

    for kwargs in ({}, {"tweet_usernames": given}):
        report = make_collector(tmp_path, client)[0].collect(BASE_YMD, False, **kwargs)
        assert report.targets == [USER]
        report.targets.append("extra")

    assert tsp.TARGET_USERNAMES == [USER] and given == [USER]


def test_abort_helper_accepts_tag_and_reason_only(caplog):
    """_abort(tag, reason) 두 인자 호출이 그대로 통하고, 보고를 주지 않으면 대상이 빈 unexpected 보고를 쓴다."""
    with pytest.raises(SystemExit) as exc:
        tc._abort("[시험]", "사유 문장")

    assert exc.value.code == 1
    assert exc.value.report == CollectReport(collector="fxtwitter", targets=[],
                                             abort=CollectAbort("unexpected", "사유 문장"))
    assert [r.getMessage() for r in collector_records(caplog, logging.ERROR)] == \
        ["[시험] 사유 문장. FxTwitter 서비스 상태를 확인해 주세요."]


# --- 수집기 선택을 거친 보고 (검증 단계에서 더함) ---

REAL_SCRAPER_MAIN = tsp.main        # autouse 픽스처가 막기 전의 실제 main


@pytest.mark.parametrize("args, kwargs", [
    ((BASE_YMD, True, None), {}),
    ((BASE_YMD, True), {"tweet_usernames": None}),
    ((BASE_YMD,), {}),
])
def test_cookie_collector_passes_explicit_none_and_returns_report(args, kwargs):
    """None 을 명시해 넘긴 인자도 그대로 전달하고 main 의 반환값을 돌려준다."""
    report = CollectReport(collector="cookie", targets=[])
    with patch("src.services.tweet_scrapper_post.main", return_value=report) as mock_main:
        assert tc.CookieTweetCollector().collect(*args, **kwargs) is report

    expected_args = args if len(args) > 1 else (args[0], False)     # 업로드 여부는 기본값 False 를 채워 넘긴다
    mock_main.assert_called_once_with(*expected_args, **kwargs)


def test_selected_cookie_collector_returns_collect_report(tmp_path, monkeypatch):
    """TWEET_COLLECTOR 가 없으면 고른 수집기가 실제 main 을 거쳐 CollectReport 를 돌려준다 (브라우저는 대역)."""
    config_path = tmp_path / "fake_config.json"
    config_path.write_text(json.dumps({"TWEET_USERNAME": "x", "TWEET_PASSWORD": "x", "VERIFICATION_INFO": "x"}),
                           encoding="utf-8")
    monkeypatch.setattr(tsp, "CONFIG_FILE", str(config_path))
    monkeypatch.setattr(tsp, "main", REAL_SCRAPER_MAIN)
    monkeypatch.setattr(tsp.TweetScraper, "set_webdriver", lambda self: setattr(self, "driver", MagicMock()))
    monkeypatch.setattr(tsp.TweetScraper, "login_with_cookies", lambda self: True)
    monkeypatch.setattr(tsp.TweetScraper, "scrape_user_post", lambda self, user: 2)

    today = dt.datetime.now(UTC).strftime("%Y%m%d")     # 실제 main 은 지금 시각으로 수집 구간을 정한다
    report = tc.select_collector({}).collect(today, False, tweet_usernames=[USER, USER2],
                                             data_dir=str(tmp_path / "data"))

    assert report == CollectReport(collector="cookie", targets=[USER, USER2], succeeded=[USER, USER2], total_posts=4)


def test_selected_fallback_collector_returns_collect_report(tmp_path):
    """TWEET_COLLECTOR=fxtwitter 로 고른 수집기도 CollectReport 를 돌려준다."""
    collector = tc.select_collector({tc.TWEET_COLLECTOR_ENV: "fxtwitter"})
    client = FakeProfileClient({(USER, None): page([], bottom=None)})
    collector.client_factory = lambda: client
    collector.now = lambda: NOW

    report = collector.collect(BASE_YMD, False, tweet_usernames=[USER], data_dir=str(tmp_path / "data"))

    assert report == CollectReport(collector="fxtwitter", targets=[USER], succeeded=[USER])
