import os
import re
import site
import json
import time
import datetime as dt
from collections import Counter
from pathlib import Path

import pytest
from unittest.mock import MagicMock
from google.api_core.exceptions import PreconditionFailed

src_path = os.path.dirname(__file__)
pjt_home_path = os.path.abspath(os.path.join(src_path, os.pardir))
site.addsitedir(pjt_home_path)

from src.services import tweet_summarizer
from src.services import tweet_image_url_backfill as bf
from src.services import tweet_summary_backfill as sb
from src.services.gemini_config import GeminiConfigError

API_ERR = tweet_summarizer.API_ERROR_TEXT
# autouse 픽스처가 바꾸기 전의 로컬 작업 폴더
ORIGINAL_LOCAL_WORK_DIR = sb.LOCAL_WORK_DIR

D1, D2, D3 = "20260101", "20260102", "20260103"

KO = "메모리 가격이 내년에도 계속 오른다고 합니다"
EN = "Memory prices will keep rising next year"
KO_LONG = "메모리 가격이 내년에도 계속 오른다고 합니다. " * 12      # 250자 이상 한국어
EN_LONG = "Memory prices will keep rising next year. " * 8           # 250자 이상 영어
TINY = "short"                                                      # 15자 미만


# ------------------------------------------------------------------ 테스트 도우미

def post_url(post_id, user="user"):
    return f"https://x.com/{user}/status/{post_id}"


def raw_post(post_id, text, user="user", **extra):
    """{user}_posts.json 에 들어 있는 수집 결과 게시글 (일일 수집과 같은 키 순서)"""
    post = {"url": post_url(post_id, user), "id": str(post_id), "created_at": "2026-01-01T01:00:00.000Z",
            "text": text, "image_urls": []}
    post.update(extra)
    return post


def agg_post(post_id, text, user="user", **fields):
    """누적 파일에 들어 있는 요약 결과 게시글"""
    post = raw_post(post_id, text, user)
    post.update(fields)
    return post


def long_post(post_id, user="user", text=EN_LONG, **overrides):
    fields = {"translated_text": f"번역 {post_id}", "title": f"제목 {post_id}", "summary": f"요약 {post_id}"}
    fields.update(overrides)
    return agg_post(post_id, text, user, **fields)


class FakeStore:
    """SummaryBackfillStore 와 같은 인터페이스의 메모리 저장소 (누적 파일·게시글 파일·백업)"""

    agg_name = staticmethod(sb.SummaryBackfillStore.agg_name)
    backup_name = staticmethod(sb.SummaryBackfillStore.backup_name)
    user_posts_name = staticmethod(sb.SummaryBackfillStore.user_posts_name)

    def __init__(self, aggs=None, user_posts=None):
        self.aggs = {}            # ymd -> (bytes, generation)
        self.user_files = {}      # (ymd, username) -> bytes
        self.backups = {}         # ymd -> bytes
        self.next_generation = 100
        self.calls = []
        self.conflict_dates = set()   # 이 일자는 업로드할 때 ConcurrentModificationError
        self.read_errors = {}         # ymd -> 누적 파일을 읽을 때 낼 예외
        for ymd, posts in (aggs or {}).items():
            self.put_agg(ymd, bf.serialize_agg(posts))
        for (ymd, username), posts in (user_posts or {}).items():
            self.put_user_posts(ymd, username, posts)

    def put_agg(self, ymd, data):
        self.next_generation += 1
        self.aggs[ymd] = (data, self.next_generation)

    def put_user_posts(self, ymd, username, posts):
        data = posts if isinstance(posts, bytes) else json.dumps({"data": posts}, ensure_ascii=False).encode()
        self.user_files[(ymd, username)] = data

    def gs_uri(self, name):
        return f"gs://fake/{name}"

    def list_agg_dates(self):
        return sorted(self.aggs)

    def read_agg(self, ymd):
        self.calls.append(("read_agg", ymd))
        if ymd in self.read_errors:
            raise self.read_errors[ymd]
        if ymd not in self.aggs:
            return None
        data, generation = self.aggs[ymd]
        return bf.AggFile(posts=bf.parse_agg_bytes(data), generation=generation)

    def read_user_posts(self, ymd, username):
        self.calls.append(("read_user_posts", ymd, username))
        if (ymd, username) not in self.user_files:
            return []
        return sb.parse_user_posts_bytes(self.user_files[(ymd, username)])

    def backup_agg(self, ymd, generation):
        self.calls.append(("backup_agg", ymd))
        if ymd in self.backups:
            return False
        data, current = self.aggs[ymd]
        if current != generation:
            raise bf.ConcurrentModificationError("changed")
        self.backups[ymd] = data
        return True

    def upload_agg(self, ymd, content, generation):
        self.calls.append(("upload_agg", ymd))
        if ymd in self.conflict_dates or self.aggs[ymd][1] != generation:
            raise bf.ConcurrentModificationError(f"{ymd} conflict")
        self.put_agg(ymd, content)
        return self.next_generation

    # --- 확인용
    def agg_posts(self, ymd):
        return json.loads(self.aggs[ymd][0])

    def agg_bytes(self, ymd):
        return self.aggs[ymd][0]

    def ops(self, kind, ymd=None):
        return [c for c in self.calls if c[0] == kind and (ymd is None or c[1] == ymd)]


class FakeGemini:
    """
    call_gemini_api 대역. 프롬프트와 선택 인자(모델, 생각 수준)를 기록하고 호출 순서대로 고유한 값을 돌려준다.
    bad_when(n, prompt) 가 참이면 bad_value, block_when(n, prompt) 가 참이면 쿨다운을 걸고 실패 문구를 돌려준다.
    """

    def __init__(self):
        self.prompts = []
        self.options = []             # 호출마다 받은 선택 인자. 일일 배치와 같은 호출이면 {}
        self.bad_when = lambda n, prompt: False
        self.bad_value = API_ERR
        self.block_when = lambda n, prompt: False

    def __call__(self, prompt, **options):
        self.prompts.append(prompt)
        self.options.append(options)
        n = len(self.prompts)
        if self.block_when(n, prompt):
            # 실제 call_gemini_api 가 재시도로도 해결되지 않았을 때와 같이 쿨다운을 건다
            tweet_summarizer._gemini_blocked_until = time.monotonic() + tweet_summarizer.GEMINI_COOLDOWN
            return API_ERR
        if self.bad_when(n, prompt):
            return self.bad_value
        return f"생성값 {n}"

    @property
    def count(self):
        return len(self.prompts)


@pytest.fixture(autouse=True)
def isolate(monkeypatch, tmp_path):
    """실제 Gemini·GCS 호출과 로컬 작업 폴더(data/backfill_summary) 쓰기를 막는다."""
    forbidden = MagicMock()
    forbidden.models.generate_content.side_effect = AssertionError("테스트에서 실제 Gemini API 를 호출했습니다")
    monkeypatch.setattr(tweet_summarizer, "client", forbidden)
    monkeypatch.setattr(tweet_summarizer, "_managed_client", None)
    monkeypatch.setattr(tweet_summarizer, "_managed_client_pid", None)
    monkeypatch.setattr(tweet_summarizer, "_gemini_blocked_until", 0.0)

    from google.cloud import storage

    def no_gcs(*args, **kwargs):
        raise AssertionError("테스트에서 실제 GCS 클라이언트를 만들었습니다")

    monkeypatch.setattr(storage, "Client", no_gcs)
    monkeypatch.setattr(sb, "LOCAL_WORK_DIR", str(tmp_path / "backfill_summary"), raising=False)


@pytest.fixture
def gemini(monkeypatch):
    fake = FakeGemini()
    monkeypatch.setattr(tweet_summarizer, "call_gemini_api", fake)
    return fake


# ==================================================================
# 작업 1: 저장소와 fix-korean
# ==================================================================

@pytest.mark.parametrize("post, expected", [
    ({"text": KO, "translated_text": "제공해주신 텍스트는 이미 한국어입니다."}, True),
    ({"text": KO, "translated_text": "Error during API call."}, True),
    ({"text": KO, "translated_text": ""}, False),
    ({"text": KO}, False),                                  # 키가 없으면 만들지 않는다
    ({"text": "링크 참고", "translated_text": "x"}, False),  # 15자 미만
    ({"text": EN, "translated_text": "번역"}, False),
    ({"translated_text": "x"}, False),
])
def test_needs_korean_fix(post, expected):
    assert sb.needs_korean_fix(post) is expected


def test_clear_korean_changes_only_translated_text():
    ko = long_post(1, text=KO_LONG, translated_text="제공해주신 텍스트는 이미 한국어입니다.")
    en = long_post(2)
    dup_a = agg_post(3, KO, translated_text="Memory prices keep rising")
    dup_b = agg_post(3, KO, translated_text="번역 거절")          # 같은 url 이 한 파일에 두 번
    original = [ko, en, dup_a, dup_b]
    snapshot = json.loads(json.dumps(original))

    updated, changed = sb.clear_korean_translations(original)

    assert changed == {0, 2, 3}
    assert original == snapshot                                   # 원본 목록과 게시글은 그대로
    assert updated[1] is original[1]
    for index in changed:
        before, after = original[index], updated[index]
        assert list(after) == list(before)                        # 키 순서 그대로
        assert after["translated_text"] == ""
        assert {k: v for k, v in after.items() if k != "translated_text"} == \
               {k: v for k, v in before.items() if k != "translated_text"}
    assert updated[0]["title"] == ko["title"] and updated[0]["summary"] == ko["summary"]
    assert sb.check_only_korean_cleared(original, updated, changed) == (True, None)


def test_check_only_korean_cleared_rejects_other_changes():
    ko = long_post(1, text=KO_LONG, translated_text="이미 한국어입니다.")
    en = long_post(2)
    original = [ko, en]
    updated, changed = sb.clear_korean_translations(original)
    assert sb.check_only_korean_cleared(original, updated, changed) == (True, None)

    # 제목 변경
    bad = list(updated)
    bad[0] = {**updated[0], "title": "다른 제목"}
    assert sb.check_only_korean_cleared(original, bad, changed)[0] is False

    # 영어 항목의 translated_text 비우기 (changed 에 넣어도, 안 넣어도 잡는다)
    bad = list(updated)
    bad[1] = {**en, "translated_text": ""}
    assert sb.check_only_korean_cleared(original, bad, changed)[0] is False
    assert sb.check_only_korean_cleared(original, bad, changed | {1})[0] is False

    # 항목 삭제
    assert sb.check_only_korean_cleared(original, updated[:1], changed)[0] is False

    # 키 순서 변경
    bad = list(updated)
    bad[0] = {key: updated[0][key] for key in reversed(list(updated[0]))}
    assert sb.check_only_korean_cleared(original, bad, changed)[0] is False


def korean_store():
    return FakeStore({
        D1: [long_post(1), agg_post(2, KO, translated_text="이미 한국어입니다.")],
        D2: [agg_post(3, KO, translated_text="Memory prices keep rising"), long_post(4)],
        D3: [long_post(5)],
    })


def test_fix_korean_preview_writes_nothing():
    store = korean_store()
    before = {ymd: store.agg_bytes(ymd) for ymd in (D1, D2, D3)}

    summary = sb.run_fix_korean(store, [D1, D2, D3], execute=False)

    assert store.backups == {}
    assert {ymd: store.agg_bytes(ymd) for ymd in (D1, D2, D3)} == before
    assert store.ops("upload_agg") == [] and store.ops("backup_agg") == []
    assert summary.dates[D1]["targets"] == 1 and summary.dates[D2]["targets"] == 1
    assert summary.dates[D3]["targets"] == 0
    assert summary.exit_code == 0 and summary.uploaded_dates == []


def test_fix_korean_execute_backs_up_original_then_uploads():
    store = korean_store()
    original_d1 = store.agg_bytes(D1)
    original_d3 = store.agg_bytes(D3)

    summary = sb.run_fix_korean(store, [D1, D2, D3], execute=True)

    assert summary.exit_code == 0
    assert summary.uploaded_dates == [D1, D2]
    assert store.backups[D1] == original_d1
    d1_ops = [c[0] for c in store.calls if c[0] in ("backup_agg", "upload_agg") and c[1] == D1]
    assert d1_ops == ["backup_agg", "upload_agg"]
    posts = store.agg_posts(D1)
    assert posts[0] == long_post(1)
    assert posts[1] == agg_post(2, KO, translated_text="")
    assert store.agg_bytes(D3) == original_d3 and D3 not in store.backups   # 바꿀 것이 없는 일자는 쓰지 않는다
    assert {"date": D1, "url": post_url(2)} in summary.changed
    assert {"date": D2, "url": post_url(3)} in summary.changed


def test_fix_korean_second_run_is_noop():
    store = korean_store()
    sb.run_fix_korean(store, [D1, D2, D3], execute=True)
    uploads = len(store.ops("upload_agg"))
    after_first = {ymd: store.agg_bytes(ymd) for ymd in (D1, D2, D3)}

    summary = sb.run_fix_korean(store, [D1, D2, D3], execute=True)

    assert len(store.ops("upload_agg")) == uploads
    assert {ymd: store.agg_bytes(ymd) for ymd in (D1, D2, D3)} == after_first
    assert summary.uploaded_dates == [] and summary.changed == [] and summary.exit_code == 0


def test_fix_korean_conflict_skips_date_and_continues():
    store = korean_store()
    store.conflict_dates.add(D1)
    original_d1 = store.agg_bytes(D1)

    summary = sb.run_fix_korean(store, [D1, D2, D3], execute=True)

    assert summary.conflict_dates == [D1]
    assert summary.uploaded_dates == [D2]
    assert store.agg_bytes(D1) == original_d1
    assert store.agg_posts(D2)[0]["translated_text"] == ""
    assert summary.dates[D1]["result"] == "conflict"
    assert all(item["date"] != D1 for item in summary.changed)
    assert summary.exit_code == 1


def test_fix_korean_does_not_upload_when_invariant_check_fails(monkeypatch):
    store = korean_store()
    before = store.agg_bytes(D1)
    real = sb.clear_korean_translations

    def bad_clear(posts):
        updated, changed = real(posts)
        updated[0] = {**updated[0], "title": "몰래 바뀐 제목"}      # 정리 대상이 아닌 항목을 건드린다
        return updated, changed

    monkeypatch.setattr(sb, "clear_korean_translations", bad_clear)
    summary = sb.run_fix_korean(store, [D1], execute=True)

    assert summary.verify_failed_dates == [D1] and summary.uploaded_dates == []
    assert summary.exit_code == 1 and summary.changed == []
    assert store.agg_bytes(D1) == before and store.backups == {} and store.ops("upload_agg") == []


def test_fix_korean_signal_stops_before_next_date():
    store = korean_store()

    def stop_after_first_date():
        return len(store.ops("read_agg")) >= 1

    summary = sb.run_fix_korean(store, [D1, D2, D3], execute=True, stop_requested=stop_after_first_date)

    assert summary.stop_reason == "signal" and summary.exit_code == 1
    assert summary.uploaded_dates == [D1]
    assert store.ops("read_agg", D2) == []
    assert store.agg_posts(D2)[0]["translated_text"] == "Memory prices keep rising"


def test_fix_korean_bad_agg_file_is_skipped_and_reported():
    store = korean_store()
    store.put_agg(D2, b'{"not": "a list"}')

    summary = sb.run_fix_korean(store, [D1, D2, D3], execute=True)

    assert summary.uploaded_dates == [D1]
    assert [item["date"] for item in summary.bad_files] == [D2]
    assert store.agg_bytes(D2) == b'{"not": "a list"}'
    assert summary.exit_code == 1


def make_bucket():
    bucket = MagicMock()
    bucket.name = "bucket"
    return bucket


def test_store_paths_and_read_user_posts():
    assert sb.SummaryBackfillStore.backup_name(D1) == f"news_data_backup/summary_backfill/{D1}/summarized_posts_agg.json"
    assert sb.SummaryBackfillStore.agg_name(D1) == f"news_data/{D1}/summarized_posts_agg.json"
    assert sb.SummaryBackfillStore.user_posts_name(D1, "mems6934") == f"news_data/{D1}/mems6934_posts.json"

    bucket = make_bucket()
    store = sb.SummaryBackfillStore(bucket)

    # 파일 없음 -> []
    bucket.get_blob.return_value = None
    assert store.read_user_posts(D1, "mems6934") == []
    bucket.get_blob.assert_called_with(f"news_data/{D1}/mems6934_posts.json")

    # 정상 파일
    blob = MagicMock(generation=7)
    blob.download_as_bytes.return_value = json.dumps({"data": [raw_post(1, EN)]}).encode()
    bucket.get_blob.return_value = blob
    assert store.read_user_posts(D1, "mems6934") == [raw_post(1, EN)]

    # 형식 오류 -> AggFormatError
    for data in (b"{broken", b"[]", b'{"data": {}}', b'{"data": [1]}', b'{"other": []}'):
        blob.download_as_bytes.return_value = data
        with pytest.raises(bf.AggFormatError):
            store.read_user_posts(D1, "mems6934")

    # 백업은 summary_backfill 경로로 (부모 클래스의 backup_agg 가 self.backup_name 을 쓴다)
    bucket = make_bucket()
    store = sb.SummaryBackfillStore(bucket)
    assert store.backup_agg(D1, 7) is True
    assert bucket.copy_blob.call_args.kwargs == {
        "new_name": f"news_data_backup/summary_backfill/{D1}/summarized_posts_agg.json",
        "if_generation_match": 0, "if_source_generation_match": 7}
    bucket.copy_blob.side_effect = PreconditionFailed("exists")
    bucket.get_blob.return_value = MagicMock()
    assert store.backup_agg(D1, 7) is False
    bucket.get_blob.assert_called_with(f"news_data_backup/summary_backfill/{D1}/summarized_posts_agg.json")


def test_create_store_backs_up_to_summary_backfill_path(monkeypatch):
    from google.cloud import storage

    client = MagicMock()
    bucket = make_bucket()
    client.bucket.return_value = bucket
    monkeypatch.setattr(storage, "Client", lambda *a, **kw: client)

    store = sb.create_store()

    assert isinstance(store, sb.SummaryBackfillStore)
    client.bucket.assert_called_once_with("gcs-private-pjt-data")
    store.backup_agg(D1, 7)
    assert bucket.copy_blob.call_args.kwargs["new_name"] == \
           f"news_data_backup/summary_backfill/{D1}/summarized_posts_agg.json"


# ==================================================================
# 작업 2: 게시글 1건 요약
# ==================================================================

DAILY_KEY_ORDER = ["url", "id", "created_at", "text", "image_urls", "translated_text", "title", "summary"]


def test_summarize_post_long_english_has_daily_key_order(gemini):
    post = raw_post(1, EN_LONG, image_urls=["https://pbs.twimg.com/media/A?format=jpg&name=large"])
    snapshot = json.loads(json.dumps(post))
    stats = Counter()

    result = sb.summarize_post(post, stats)

    assert list(result) == DAILY_KEY_ORDER
    assert stats["gemini_calls"] == 3 and gemini.count == 3
    assert result["translated_text"] == "생성값 1" and result["title"] == "생성값 2" and result["summary"] == "생성값 3"
    assert result["image_urls"] == post["image_urls"]
    assert post == snapshot and list(post) == list(snapshot)       # 넘긴 post 는 바뀌지 않음
    assert result is not post


def test_summarize_post_mid_english_calls_once(gemini):
    post = raw_post(1, EN)
    stats = Counter()

    result = sb.summarize_post(post, stats)

    assert list(result) == DAILY_KEY_ORDER[:6]
    assert result["translated_text"] == "생성값 1"
    assert stats["gemini_calls"] == 1 and gemini.count == 1


def test_summarize_post_tiny_text_is_kept_without_calls(gemini):
    post = raw_post(1, TINY)
    stats = Counter()

    result = sb.summarize_post(post, stats)

    assert result == post and list(result) == list(post)
    assert stats["gemini_calls"] == 0 and gemini.count == 0


def test_summarize_post_korean_long_keeps_empty_translation(gemini):
    post = raw_post(1, KO_LONG)
    stats = Counter()

    result = sb.summarize_post(post, stats)

    assert result is not None
    assert list(result) == DAILY_KEY_ORDER
    assert result["translated_text"] == ""
    assert result["title"] == "생성값 1" and result["summary"] == "생성값 2"
    assert stats["gemini_calls"] == 2 and gemini.count == 2


@pytest.mark.parametrize("bad", ["Error during API call.", "", "  "])
def test_summarize_post_returns_none_when_any_field_fails(gemini, bad):
    gemini.bad_when = lambda n, prompt: n == 2          # 번역은 성공, 제목만 실패
    gemini.bad_value = bad
    post = raw_post(1, EN_LONG)
    snapshot = json.loads(json.dumps(post))
    stats = Counter()

    assert sb.summarize_post(post, stats) is None
    assert stats["gemini_calls"] == 3
    assert post == snapshot


def test_summarize_post_with_itself_as_reuse_refills_only_failed_field(gemini):
    existing = long_post(1, title=API_ERR, image_urls=["https://pbs.twimg.com/media/A?format=jpg&name=large"])
    snapshot = json.loads(json.dumps(existing))
    stats = Counter()

    result = sb.summarize_post(existing, stats, reuse=existing)

    assert gemini.count == 1 and stats["gemini_calls"] == 1
    assert result["title"] == "생성값 1"
    assert list(result) == list(existing)
    for key in existing:
        if key != "title":
            assert result[key] == existing[key], key
    assert existing == snapshot                          # 재사용 후보로 넘긴 기존 항목도 바뀌지 않음


def test_summarize_post_returns_none_when_process_posts_gives_nothing(monkeypatch, gemini):
    # process_posts 는 넘긴 파일을 읽지 못하면 경고만 남기고 돌아온다
    monkeypatch.setattr(tweet_summarizer, "process_posts", lambda *args, **kwargs: None)
    assert sb.summarize_post(raw_post(1, EN), Counter()) is None


@pytest.mark.parametrize("post, expected", [
    (raw_post(1, TINY), True),                                        # 요약 필드가 없으면 완성으로 본다
    (long_post(1), True),
    (long_post(1, title=API_ERR), False),
    (long_post(1, summary=""), False),
    (long_post(1, translated_text="   "), False),
    (long_post(1, text=KO_LONG, translated_text=""), True),           # 한국어 게시글의 "" 만 예외
    (long_post(1, translated_text=""), False),                        # 영어 게시글의 "" 는 실패
    (agg_post(1, "링크 참고", translated_text=""), False),             # 15자 미만은 한국어 예외가 아님
])
def test_is_summary_complete(post, expected):
    assert sb.is_summary_complete(post) is expected


def test_select_missing_posts_skips_existing_duplicate_and_no_url():
    agg_posts = [long_post(1), long_post(1), long_post(2)]           # 누적 파일 안의 중복 url 도 견딘다
    user_posts = [
        raw_post(1, EN_LONG),                                         # 이미 있음
        raw_post(2, "원문이 달라도 url 이 있으면 건너뛴다 " * 3),        # 이미 있음 (원문 다름)
        raw_post(3, EN),
        {"id": "4", "text": EN},                                      # url 없음
        {"url": "", "text": EN},                                      # url 빈 문자열
        raw_post(5, EN),
        raw_post(3, EN),                                              # 게시글 파일 안의 중복
    ]

    selected = sb.select_missing_posts(agg_posts, user_posts)

    assert selected == [raw_post(3, EN), raw_post(5, EN)]
    assert selected[0] is user_posts[2]


def test_check_only_posts_appended_rejects_changes_to_existing():
    original = [long_post(1), long_post(2)]
    added = [long_post(3), agg_post(4, TINY)]
    updated = original + added
    assert sb.check_only_posts_appended(original, updated, added) == (True, None)

    # 기존 항목 변경
    bad = [dict(original[0], title="다른 제목"), original[1]] + added
    assert sb.check_only_posts_appended(original, bad, added)[0] is False

    # 기존 항목 순서 변경
    bad = [original[1], original[0]] + added
    assert sb.check_only_posts_appended(original, bad, added)[0] is False

    # 앞쪽에 삽입
    bad = added + original
    assert sb.check_only_posts_appended(original, bad, added)[0] is False
    bad = [original[0]] + added + [original[1]]
    assert sb.check_only_posts_appended(original, bad, added)[0] is False

    # 기존에 있던 url 추가
    dup = [long_post(2, title="다시 요약")]
    assert sb.check_only_posts_appended(original, original + dup, dup)[0] is False

    # 추가한 항목끼리 url 중복
    twice = [long_post(3), long_post(3)]
    assert sb.check_only_posts_appended(original, original + twice, twice)[0] is False

    # 기존 항목의 키 순서 변경
    reordered = {key: original[0][key] for key in reversed(list(original[0]))}
    assert sb.check_only_posts_appended(original, [reordered, original[1]] + added, added)[0] is False

    # 요약이 완성되지 않은 항목 추가
    broken = [long_post(3, summary=API_ERR)]
    assert sb.check_only_posts_appended(original, original + broken, broken)[0] is False


# ==================================================================
# 작업 3: retry-errors
# ==================================================================

FAIL_MARK = "FAILME"


def error_store():
    return FakeStore({
        D1: [long_post(1, title=API_ERR),
             long_post(2),
             long_post(3, translated_text=API_ERR, summary=API_ERR),
             agg_post(4, TINY)],
        D2: [agg_post(5, EN, translated_text=API_ERR)],
        D3: [long_post(6)],
    })


def test_retry_errors_preview_counts_without_calling_gemini(gemini):
    store = error_store()
    before = {ymd: store.agg_bytes(ymd) for ymd in (D1, D2, D3)}

    summary = sb.run_retry_errors(store, [D1, D2, D3], execute=False)

    assert gemini.count == 0 and summary.gemini_calls == 0
    assert summary.dates[D1]["target_posts"] == 2 and summary.dates[D1]["error_values"] == 3
    assert summary.dates[D2]["target_posts"] == 1 and summary.dates[D2]["error_values"] == 1
    assert summary.dates[D3]["target_posts"] == 0
    assert store.backups == {} and store.ops("upload_agg") == []
    assert {ymd: store.agg_bytes(ymd) for ymd in (D1, D2, D3)} == before
    assert summary.failed == [] and summary.exit_code == 0


def test_retry_errors_fills_only_failed_fields_in_place(gemini):
    store = error_store()
    original = store.agg_posts(D1)
    original_bytes = store.agg_bytes(D1)

    summary = sb.run_retry_errors(store, [D1, D2, D3], execute=True)

    assert summary.exit_code == 0 and summary.failed == []
    assert summary.uploaded_dates == [D1, D2]
    assert store.backups[D1] == original_bytes                   # 백업은 바꾸기 전 원본
    posts = store.agg_posts(D1)
    assert len(posts) == len(original)
    assert [p["url"] for p in posts] == [p["url"] for p in original]
    assert posts[0] == dict(original[0], title="생성값 1") and list(posts[0]) == list(original[0])
    assert posts[1] == original[1] and posts[3] == original[3]
    assert posts[2] == dict(original[2], translated_text="생성값 2", summary="생성값 3")
    assert list(posts[2]) == list(original[2])
    assert store.agg_posts(D2) == [dict(agg_post(5, EN), translated_text="생성값 4")]
    assert gemini.count == 4 and summary.gemini_calls == 4
    assert {(item["date"], item["url"]) for item in summary.changed} == \
           {(D1, post_url(1)), (D1, post_url(3)), (D2, post_url(5))}


def test_retry_errors_uploads_successes_when_another_post_in_same_date_fails(gemini):
    gemini.bad_when = lambda n, prompt: FAIL_MARK in prompt
    store = FakeStore({D1: [long_post(1, title=API_ERR),
                            long_post(2, text=EN_LONG + FAIL_MARK, summary=API_ERR)]})
    original = store.agg_posts(D1)

    summary = sb.run_retry_errors(store, [D1], execute=True)

    assert summary.uploaded_dates == [D1]
    posts = store.agg_posts(D1)
    assert posts[0]["title"] == "생성값 1"
    assert posts[1] == original[1]                                # 실패한 게시글은 그대로
    assert summary.failed == [{"date": D1, "url": post_url(2), "fields": ["summary"]}]
    assert [item["url"] for item in summary.changed] == [post_url(1)]
    assert summary.dates[D1]["filled"] == 1 and summary.dates[D1]["failed"] == 1
    assert summary.exit_code == 1 and summary.stop_reason is None


def test_retry_errors_stops_on_cooldown_and_saves_finished_posts(gemini):
    gemini.block_when = lambda n, prompt: FAIL_MARK in prompt
    store = FakeStore({
        D1: [long_post(1, title=API_ERR),
             long_post(2, text=EN_LONG + FAIL_MARK, title=API_ERR),
             long_post(3, title=API_ERR)],
        D2: [long_post(4, title=API_ERR)],
    })
    original = store.agg_posts(D1)

    summary = sb.run_retry_errors(store, [D1, D2], execute=True)

    assert summary.stop_reason == "gemini_cooldown" and summary.exit_code == 1
    assert gemini.count == 2                                      # 쿨다운 뒤에는 남은 게시글을 요청하지 않는다
    assert summary.uploaded_dates == [D1]
    posts = store.agg_posts(D1)
    assert posts[0]["title"] == "생성값 1"
    assert posts[1] == original[1] and posts[2] == original[2]
    assert [item["url"] for item in summary.failed] == [post_url(2)]  # 남은 게시글은 실패로 쌓지 않는다
    assert store.ops("read_agg", D2) == []


def test_retry_errors_skips_posts_waiting_for_korean_fix(gemini, caplog):
    store = FakeStore({D1: [
        long_post(1, text=KO_LONG, translated_text=API_ERR),                 # fix-korean 대상
        long_post(2, text=KO_LONG, translated_text="번역 거절", title=API_ERR),  # fix-korean 대상
        long_post(3, text=KO_LONG, translated_text="", title=API_ERR),        # 정리 끝난 한국어
        long_post(4, summary=API_ERR),
    ]})
    original = store.agg_posts(D1)

    summary = sb.run_retry_errors(store, [D1], execute=True)

    assert gemini.count == 2
    posts = store.agg_posts(D1)
    assert posts[0] == original[0] and posts[1] == original[1]
    assert posts[2] == dict(original[2], title="생성값 1")       # translated_text 는 "" 그대로
    assert posts[3] == dict(original[3], summary="생성값 2")
    assert summary.dates[D1]["skipped_korean"] == 2
    assert summary.failed == [] and summary.exit_code == 0
    assert post_url(1) in caplog.text and post_url(2) in caplog.text and "fix-korean" in caplog.text


def test_retry_errors_second_run_is_noop(gemini):
    store = error_store()
    sb.run_retry_errors(store, [D1, D2, D3], execute=True)
    calls, uploads = gemini.count, len(store.ops("upload_agg"))
    after_first = {ymd: store.agg_bytes(ymd) for ymd in (D1, D2, D3)}

    summary = sb.run_retry_errors(store, [D1, D2, D3], execute=True)

    assert gemini.count == calls and len(store.ops("upload_agg")) == uploads
    assert {ymd: store.agg_bytes(ymd) for ymd in (D1, D2, D3)} == after_first
    assert summary.changed == [] and summary.exit_code == 0


def test_retry_errors_rejects_result_that_changes_good_values(gemini):
    # url 이 없으면 자신을 재사용 후보로 쓸 수 없어 모든 필드를 다시 요약한다 -> 정상 값이 바뀌므로 실패로 둔다
    no_url = long_post(2, title=API_ERR)
    del no_url["url"]
    store = FakeStore({D1: [long_post(1, title=API_ERR), no_url]})
    original = store.agg_posts(D1)

    summary = sb.run_retry_errors(store, [D1], execute=True)

    posts = store.agg_posts(D1)
    assert posts[0]["title"] != API_ERR
    assert posts[1] == original[1]
    assert summary.uploaded_dates == [D1] and summary.verify_failed_dates == []
    assert len(summary.failed) == 1 and summary.failed[0]["url"] is None


def test_retry_errors_signal_saves_partial_date(gemini):
    store = FakeStore({D1: [long_post(1, title=API_ERR), long_post(2, title=API_ERR)],
                       D2: [long_post(3, title=API_ERR)]})

    summary = sb.run_retry_errors(store, [D1, D2], execute=True, stop_requested=lambda: gemini.count >= 1)

    assert summary.stop_reason == "signal" and summary.exit_code == 1
    assert gemini.count == 1
    posts = store.agg_posts(D1)
    assert posts[0]["title"] == "생성값 1" and posts[1]["title"] == API_ERR
    assert summary.uploaded_dates == [D1] and store.ops("read_agg", D2) == []


def test_retry_errors_does_not_upload_when_date_level_check_fails(gemini, monkeypatch):
    store = FakeStore({D1: [long_post(1, title=API_ERR), long_post(2)]})
    before = store.agg_bytes(D1)
    real = sb.check_only_errors_filled

    def reject_date_level(original, updated, changed):
        if len(original) > 1:                                    # 일자 전체 검사만 거절한다 (게시글 단위 검사는 그대로)
            return False, "test"
        return real(original, updated, changed)

    monkeypatch.setattr(sb, "check_only_errors_filled", reject_date_level)
    summary = sb.run_retry_errors(store, [D1], execute=True)

    assert gemini.count == 1                                      # 게시글 단위 검사는 통과해 채워졌다
    assert summary.verify_failed_dates == [D1] and summary.uploaded_dates == []
    assert summary.changed == [] and summary.exit_code == 1
    assert store.agg_bytes(D1) == before and store.backups == {} and store.ops("upload_agg") == []


def test_check_only_errors_filled_rejects_changes_to_good_values():
    original = [long_post(1, title=API_ERR), long_post(2), long_post(3, summary=API_ERR)]
    updated = [dict(original[0], title="새 제목"), original[1], original[2]]   # 3번은 아직 실패 문구(changed 아님)
    assert sb.check_only_errors_filled(original, updated, {0}) == (True, None)

    # changed 항목의 정상 값 변경
    bad = [dict(updated[0], summary="다른 요약"), original[1], original[2]]
    assert sb.check_only_errors_filled(original, bad, {0})[0] is False

    # changed 항목에 실패 문구가 남음 / 빈 값으로 바뀜
    assert sb.check_only_errors_filled(original, list(original), {0})[0] is False
    bad = [dict(original[0], title=""), original[1], original[2]]
    assert sb.check_only_errors_filled(original, bad, {0})[0] is False

    # 다른 항목 변경
    bad = [updated[0], dict(original[1], title="다른 제목"), original[2]]
    assert sb.check_only_errors_filled(original, bad, {0})[0] is False
    assert sb.check_only_errors_filled(original, bad, {0, 1})[0] is False   # 실패 문구가 없던 항목

    # 항목 추가·삭제
    assert sb.check_only_errors_filled(original, updated + [long_post(4)], {0})[0] is False
    assert sb.check_only_errors_filled(original, updated[:2], {0})[0] is False

    # 키 순서 변경
    reordered = {key: updated[0][key] for key in reversed(list(updated[0]))}
    assert sb.check_only_errors_filled(original, [reordered, original[1], original[2]], {0})[0] is False


def test_error_fields_and_is_gemini_blocked(monkeypatch):
    assert sb.error_fields(long_post(1, translated_text=API_ERR, summary=API_ERR)) == ["translated_text", "summary"]
    assert sb.error_fields(long_post(1)) == []
    assert sb.is_gemini_blocked() is False
    monkeypatch.setattr(tweet_summarizer, "_gemini_blocked_until", time.monotonic() + 600)
    assert sb.is_gemini_blocked() is True


# ==================================================================
# 작업 4: summarize
# ==================================================================

KAKA, MEMS, NEWS = "kakashiii111", "mems6934", "news2082680"
KO_MID = KO + " 정말입니다"


def test_default_usernames():
    assert sb.DEFAULT_USERNAMES == (KAKA, MEMS, NEWS)
    assert sb.MAX_CONSECUTIVE_FAILURES == 20


def test_summarize_preview_counts_without_calling_gemini(gemini):
    kaka_posts = ([raw_post(i, EN_LONG + str(i), KAKA) for i in range(10)]            # 3회씩 30
                  + [raw_post(10 + i, f"{EN} {i}", KAKA) for i in range(8)]          # 1회씩 8
                  + [raw_post(20 + i, TINY, KAKA) for i in range(3)]                 # 0회
                  + [raw_post(30 + i, KO_LONG + str(i), KAKA) for i in range(2)]     # 2회씩 4
                  + [raw_post(40 + i, KO_MID + str(i), KAKA) for i in range(2)])     # 0회
    store = FakeStore({D1: [long_post(1, user="other")], D2: [long_post(2, user="other")]},
                      {(D1, KAKA): kaka_posts, (D2, MEMS): [raw_post(50, EN, MEMS)]})
    before = {ymd: store.agg_bytes(ymd) for ymd in (D1, D2)}
    original_call_gemini_api = tweet_summarizer.call_gemini_api

    summary = sb.run_summarize(store, [D1, D2], [KAKA, MEMS], execute=False)

    assert gemini.count == 0 and summary.gemini_calls == 0
    assert tweet_summarizer.call_gemini_api is original_call_gemini_api
    assert summary.dates[D1]["targets"] == 25 and summary.dates[D1]["expected_calls"] == 42
    assert summary.dates[D1]["users"][KAKA] == {"targets": 25, "expected_calls": 42}
    assert summary.dates[D2]["targets"] == 1 and summary.dates[D2]["expected_calls"] == 1
    assert summary.failed == [] and summary.stop_reason is None and summary.exit_code == 0
    assert store.backups == {} and store.ops("upload_agg") == []
    assert {ymd: store.agg_bytes(ymd) for ymd in (D1, D2)} == before
    assert summary.dates[D1]["result"] == "preview" and summary.dates[D2]["result"] == "preview"


def test_summarize_preview_restores_call_gemini_api_on_error(gemini, monkeypatch):
    def broken(*args, **kwargs):
        raise RuntimeError("process_posts 오류")

    monkeypatch.setattr(sb, "summarize_post", broken)
    store = FakeStore({D1: []}, {(D1, KAKA): [raw_post(1, EN, KAKA)]})
    with pytest.raises(RuntimeError):
        sb.run_summarize(store, [D1], [KAKA], execute=False)
    assert tweet_summarizer.call_gemini_api is gemini


def test_summarize_execute_appends_in_user_then_file_order(gemini):
    existing = [long_post(1, user="other"), agg_post(2, TINY, user="other")]
    store = FakeStore({D1: existing}, {
        (D1, MEMS): [raw_post(20, EN, MEMS), raw_post(21, EN_LONG, MEMS)],
        (D1, KAKA): [raw_post(10, EN_LONG, KAKA), raw_post(11, TINY, KAKA), raw_post(12, KO_LONG, KAKA)],
    })
    original_bytes = store.agg_bytes(D1)

    summary = sb.run_summarize(store, [D1], [KAKA, MEMS], execute=True)

    assert summary.exit_code == 0 and summary.uploaded_dates == [D1]
    assert store.backups[D1] == original_bytes
    posts = store.agg_posts(D1)
    assert posts[:2] == existing
    assert [p["url"] for p in posts[2:]] == [post_url(10, KAKA), post_url(11, KAKA), post_url(12, KAKA),
                                             post_url(20, MEMS), post_url(21, MEMS)]
    assert list(posts[2]) == DAILY_KEY_ORDER and posts[2]["translated_text"] == "생성값 1"
    assert posts[3] == raw_post(11, TINY, KAKA)
    assert posts[4]["translated_text"] == "" and list(posts[4]) == DAILY_KEY_ORDER
    assert list(posts[6]) == DAILY_KEY_ORDER
    assert gemini.count == 3 + 0 + 2 + 1 + 3 == summary.gemini_calls
    assert summary.dates[D1]["added"] == 5
    assert [item["url"] for item in summary.changed] == [p["url"] for p in posts[2:]]


def test_summarize_skips_url_already_in_agg_even_if_text_differs(gemini, caplog):
    store = FakeStore({D1: [agg_post(1, "ft timeout", KAKA)]},
                      {(D1, KAKA): [raw_post(1, EN_LONG, KAKA), raw_post(2, EN, KAKA)]})

    summary = sb.run_summarize(store, [D1], [KAKA], execute=True)

    posts = store.agg_posts(D1)
    assert posts[0] == agg_post(1, "ft timeout", KAKA)
    assert [p["url"] for p in posts] == [post_url(1, KAKA), post_url(2, KAKA)]
    assert summary.dates[D1]["existing_text_differs"] == 1
    assert post_url(1, KAKA) in caplog.text


def test_summarize_second_run_is_noop(gemini):
    store = FakeStore({D1: [long_post(1, user="other")], D2: []},
                      {(D1, KAKA): [raw_post(10, EN_LONG, KAKA)], (D2, MEMS): [raw_post(20, EN, MEMS)]})
    sb.run_summarize(store, [D1, D2], [KAKA, MEMS], execute=True)
    calls, uploads = gemini.count, len(store.ops("upload_agg"))
    after_first = {ymd: store.agg_bytes(ymd) for ymd in (D1, D2)}

    summary = sb.run_summarize(store, [D1, D2], [KAKA, MEMS], execute=True)

    assert gemini.count == calls and len(store.ops("upload_agg")) == uploads
    assert {ymd: store.agg_bytes(ymd) for ymd in (D1, D2)} == after_first
    assert summary.changed == [] and summary.exit_code == 0


def test_summarize_failed_post_is_left_out_and_retried_next_run(gemini):
    gemini.bad_when = lambda n, prompt: FAIL_MARK in prompt
    store = FakeStore({D1: [long_post(1, user="other")]},
                      {(D1, KAKA): [raw_post(10, EN_LONG, KAKA), raw_post(11, EN_LONG + FAIL_MARK, KAKA),
                                    raw_post(12, EN, KAKA)]})

    first = sb.run_summarize(store, [D1], [KAKA], execute=True)

    assert first.exit_code == 1 and first.stop_reason is None
    assert first.failed == [{"date": D1, "url": post_url(11, KAKA), "user": KAKA}]
    assert [p["url"] for p in store.agg_posts(D1)] == [post_url(1, "other"), post_url(10, KAKA), post_url(12, KAKA)]

    gemini.bad_when = lambda n, prompt: False
    calls = gemini.count
    second = sb.run_summarize(store, [D1], [KAKA], execute=True)

    assert second.exit_code == 0 and second.failed == []
    assert gemini.count - calls == 3                               # 실패했던 게시글만 다시 요약
    posts = store.agg_posts(D1)
    assert [p["url"] for p in posts] == [post_url(1, "other"), post_url(10, KAKA), post_url(12, KAKA), post_url(11, KAKA)]
    assert sb.is_summary_complete(posts[-1]) and posts[-1]["summary"] != API_ERR


def test_summarize_stops_on_cooldown_and_saves_finished_posts(gemini):
    gemini.block_when = lambda n, prompt: FAIL_MARK in prompt
    store = FakeStore({D1: [long_post(1, user="other")], D2: [long_post(2, user="other")]},
                      {(D1, KAKA): [raw_post(10, EN, KAKA), raw_post(11, EN + FAIL_MARK, KAKA),
                                    raw_post(12, EN, KAKA)],
                       (D1, MEMS): [raw_post(20, EN, MEMS)],
                       (D2, KAKA): [raw_post(30, EN, KAKA)]})
    d2_before = store.agg_bytes(D2)

    summary = sb.run_summarize(store, [D1, D2], [KAKA, MEMS], execute=True)

    assert summary.stop_reason == "gemini_cooldown" and summary.exit_code == 1
    assert gemini.count == 2
    assert summary.uploaded_dates == [D1]
    assert [p["url"] for p in store.agg_posts(D1)] == [post_url(1, "other"), post_url(10, KAKA)]
    assert [item["url"] for item in summary.failed] == [post_url(11, KAKA)]
    assert store.ops("read_agg", D2) == [] and store.agg_bytes(D2) == d2_before
    assert store.ops("read_user_posts", D1)[-1] == ("read_user_posts", D1, KAKA)   # 다음 계정도 읽지 않음


def test_summarize_stops_after_max_consecutive_failures(gemini):
    gemini.bad_when = lambda n, prompt: FAIL_MARK in prompt
    kaka_posts = ([raw_post(1, EN, KAKA)]
                  + [raw_post(100 + i, f"{EN} {FAIL_MARK} {i}", KAKA) for i in range(10)]
                  + [raw_post(2, TINY, KAKA)]                                        # 짧은 글은 연속 실패 수를 끊지 않는다
                  + [raw_post(200 + i, f"{EN} {FAIL_MARK} {i}", KAKA) for i in range(15)])
    store = FakeStore({D1: [], D2: []}, {(D1, KAKA): kaka_posts, (D2, KAKA): [raw_post(3, EN, KAKA)]})

    summary = sb.run_summarize(store, [D1, D2], [KAKA], execute=True)

    assert summary.stop_reason == "consecutive_failures" and summary.exit_code == 1
    assert len(summary.failed) == 20
    assert gemini.count == 1 + 20
    assert [p["url"] for p in store.agg_posts(D1)] == [post_url(1, KAKA), post_url(2, KAKA)]
    assert store.ops("read_agg", D2) == []


def test_summarize_consecutive_failure_count_resets_on_success(gemini, monkeypatch):
    monkeypatch.setattr(sb, "MAX_CONSECUTIVE_FAILURES", 3)
    gemini.bad_when = lambda n, prompt: FAIL_MARK in prompt
    kaka_posts = [raw_post(1, EN + FAIL_MARK, KAKA), raw_post(2, EN + FAIL_MARK, KAKA), raw_post(3, EN, KAKA),
                  raw_post(4, EN + FAIL_MARK, KAKA), raw_post(5, EN + FAIL_MARK, KAKA), raw_post(6, EN, KAKA)]
    store = FakeStore({D1: []}, {(D1, KAKA): kaka_posts})

    summary = sb.run_summarize(store, [D1], [KAKA], execute=True)

    assert summary.stop_reason is None and len(summary.failed) == 4
    assert [p["url"] for p in store.agg_posts(D1)] == [post_url(3, KAKA), post_url(6, KAKA)]


def test_summarize_signal_saves_partial_date(gemini):
    store = FakeStore({D1: [], D2: []},
                      {(D1, KAKA): [raw_post(10, EN, KAKA), raw_post(11, EN, KAKA)],
                       (D2, KAKA): [raw_post(20, EN, KAKA)]})

    summary = sb.run_summarize(store, [D1, D2], [KAKA], execute=True, stop_requested=lambda: gemini.count >= 1)

    assert summary.stop_reason == "signal" and summary.exit_code == 1
    assert gemini.count == 1
    assert summary.uploaded_dates == [D1]
    assert [p["url"] for p in store.agg_posts(D1)] == [post_url(10, KAKA)]
    assert store.ops("read_agg", D2) == []


def test_summarize_after_fix_korean_keeps_first_backup(gemini):
    original = [agg_post(1, KO, translated_text="이미 한국어입니다.")]
    store = FakeStore({D1: original}, {(D1, KAKA): [raw_post(10, EN, KAKA)]})
    original_bytes = store.agg_bytes(D1)

    sb.run_fix_korean(store, [D1], execute=True)
    summary = sb.run_summarize(store, [D1], [KAKA], execute=True)

    assert summary.uploaded_dates == [D1]
    assert store.backups[D1] == original_bytes                    # 이 배치 전 원본
    posts = store.agg_posts(D1)
    assert posts[0]["translated_text"] == "" and posts[1]["url"] == post_url(10, KAKA)
    assert len(store.ops("backup_agg", D1)) == 2 and len(store.ops("upload_agg", D1)) == 2


def test_summarize_bad_user_file_skips_only_that_file(gemini):
    store = FakeStore({D1: [], D2: []},
                      {(D1, KAKA): b'{"data": "broken"}',
                       (D1, MEMS): [raw_post(20, EN, MEMS)],
                       (D2, KAKA): [raw_post(30, EN, KAKA)]})

    summary = sb.run_summarize(store, [D1, D2], [KAKA, MEMS], execute=True)

    assert [p["url"] for p in store.agg_posts(D1)] == [post_url(20, MEMS)]
    assert [p["url"] for p in store.agg_posts(D2)] == [post_url(30, KAKA)]
    assert len(summary.bad_files) == 1
    assert summary.bad_files[0]["date"] == D1 and summary.bad_files[0]["file"] == f"{KAKA}_posts.json"
    assert summary.uploaded_dates == [D1, D2]
    assert summary.exit_code == 1 and summary.stop_reason is None


def test_summarize_conflict_skips_date_and_continues(gemini):
    store = FakeStore({D1: [], D2: []},
                      {(D1, KAKA): [raw_post(10, EN, KAKA)], (D2, KAKA): [raw_post(20, EN, KAKA)]})
    store.conflict_dates.add(D1)

    summary = sb.run_summarize(store, [D1, D2], [KAKA], execute=True)

    assert summary.conflict_dates == [D1] and summary.uploaded_dates == [D2]
    assert store.agg_posts(D1) == []
    assert [item["url"] for item in summary.changed] == [post_url(20, KAKA)]
    assert summary.exit_code == 1


def test_summarize_does_not_upload_when_invariant_check_fails(gemini, monkeypatch):
    store = FakeStore({D1: [long_post(1, user="other")]}, {(D1, KAKA): [raw_post(10, EN, KAKA)]})
    before = store.agg_bytes(D1)
    monkeypatch.setattr(sb, "check_only_posts_appended", lambda original, updated, added: (False, "test"))

    summary = sb.run_summarize(store, [D1], [KAKA], execute=True)

    assert summary.verify_failed_dates == [D1] and summary.uploaded_dates == []
    assert summary.exit_code == 1 and summary.changed == []
    assert store.agg_bytes(D1) == before and store.ops("upload_agg") == [] and store.backups == {}


def test_summarize_generation_mismatch_is_reported_as_conflict(gemini):
    """읽은 뒤 다른 실행이 파일을 바꾼 상황 (FakeStore.conflict_dates 가 아니라 실제 generation 불일치)"""
    store = FakeStore({D1: [long_post(1, user="other")]}, {(D1, KAKA): [raw_post(10, EN, KAKA)]})
    real_read = store.read_agg

    def read_then_change(ymd):
        agg = real_read(ymd)
        store.put_agg(ymd, bf.serialize_agg([long_post(99, user="other")]))   # 읽은 직후 다른 실행이 덮어씀
        return agg

    store.read_agg = read_then_change

    summary = sb.run_summarize(store, [D1], [KAKA], execute=True)

    assert summary.conflict_dates == [D1] and summary.uploaded_dates == [] and summary.exit_code == 1
    assert [p["url"] for p in store.agg_posts(D1)] == [post_url(99, "other")]   # 다른 실행의 결과가 남음


# ==================================================================
# 작업 5: CLI
# ==================================================================

import signal  # noqa: E402


def read_reports(local_dir, command):
    paths = sorted((local_dir / "reports").glob(f"*_{command}.json"))
    return paths, [json.loads(path.read_text(encoding="utf-8")) for path in paths]


def test_local_work_dir_default():
    assert ORIGINAL_LOCAL_WORK_DIR == os.path.join(pjt_home_path, "data", "backfill_summary")
    assert sb.LOCAL_WORK_DIR != ORIGINAL_LOCAL_WORK_DIR             # 테스트는 실제 작업 폴더에 쓰지 않는다


def test_main_excludes_yesterday_and_today():
    today = dt.datetime.now(dt.timezone.utc).date()
    old, yesterday, today_ymd = [(today - dt.timedelta(days=d)).strftime("%Y%m%d") for d in (2, 1, 0)]
    store = FakeStore({ymd: [agg_post(1, KO, translated_text="번역")] for ymd in (old, yesterday, today_ymd)})

    assert sb.main(["fix-korean", "--execute"], store=store) == 0

    assert [c[1] for c in store.ops("read_agg")] == [old]
    assert store.agg_posts(old)[0]["translated_text"] == ""
    assert store.agg_posts(yesterday)[0]["translated_text"] == "번역"
    assert store.agg_posts(today_ymd)[0]["translated_text"] == "번역"


@pytest.mark.parametrize("argv", [
    ["fix-korean", "--start-ymd", "20260102", "--end-ymd", "20260101"],
    ["retry-errors", "--start-ymd", "2026-01-01"],
    ["summarize", "--usernames", " , "],
    ["summarize", "--max-posts", "1"],
    ["unknown"],
    [],
])
def test_main_rejects_reversed_range(argv):
    with pytest.raises(SystemExit):
        sb.main(argv, store=FakeStore())


def test_main_returns_1_when_some_posts_failed(gemini):
    gemini.bad_when = lambda n, prompt: FAIL_MARK in prompt
    store = FakeStore({D1: [long_post(1, title=API_ERR), long_post(2, text=EN_LONG + FAIL_MARK, title=API_ERR)]})

    assert sb.main(["retry-errors", "--execute"], store=store) == 1
    assert store.agg_posts(D1)[0]["title"] == "생성값 1"

    gemini.bad_when = lambda n, prompt: False
    assert sb.main(["retry-errors", "--execute"], store=store) == 0
    assert store.agg_posts(D1)[1]["title"] != API_ERR


def test_main_preview_returns_0_and_writes_nothing(gemini):
    store = FakeStore({D1: [long_post(1, title=API_ERR)]}, {(D1, KAKA): [raw_post(10, EN, KAKA)]})
    before = store.agg_bytes(D1)
    for command in ("fix-korean", "retry-errors", "summarize"):
        assert sb.main([command], store=store) == 0
    assert gemini.count == 0 and store.backups == {} and store.agg_bytes(D1) == before


def test_main_writes_report_even_when_store_raises():
    store = FakeStore({D1: [agg_post(1, KO, translated_text="번역")], D2: [agg_post(2, KO, translated_text="번역")]})
    store.read_errors[D2] = RuntimeError("GCS 403")

    assert sb.main(["fix-korean", "--execute"], store=store) == 1

    paths, reports = read_reports(Path(sb.LOCAL_WORK_DIR), "fix-korean")
    assert len(reports) == 1
    report = reports[0]
    assert report["exit_code"] == 1 and report["stop_reason"] == "exception"
    assert report["dates"][D1]["result"] == "uploaded"
    assert report["uploaded_dates"] == [D1]
    assert report["changed"] == [{"date": D1, "url": post_url(1)}]
    assert D2 not in report["dates"]


def test_main_writes_run_report(tmp_path, monkeypatch, gemini):
    monkeypatch.setattr(sb, "LOCAL_WORK_DIR", str(tmp_path))
    gemini.bad_when = lambda n, prompt: FAIL_MARK in prompt
    store = FakeStore({D1: [long_post(1, user="other")]},
                      {(D1, KAKA): [raw_post(10, EN, KAKA), raw_post(11, EN + FAIL_MARK, KAKA)]})

    assert sb.main(["summarize", "--execute", "--usernames", KAKA], store=store) == 1

    paths, reports = read_reports(tmp_path, "summarize")
    assert len(paths) == 1
    assert re.fullmatch(r"\d{8}_\d{6}_summarize\.json", paths[0].name)
    report = reports[0]
    assert report["command"] == "summarize" and report["execute"] is True
    assert report["usernames"] == [KAKA]
    assert report["dates"][D1]["targets"] == 2 and report["dates"][D1]["added"] == 1
    assert report["dates"][D1]["failed"] == 1 and report["dates"][D1]["result"] == "uploaded"
    assert report["totals"]["targets"] == 2 and report["totals"]["added"] == 1
    assert report["changed"] == [{"date": D1, "url": post_url(10, KAKA), "user": KAKA}]
    assert report["failed"] == [{"date": D1, "url": post_url(11, KAKA), "user": KAKA}]
    assert report["exit_code"] == 1 and report["stop_reason"] is None
    assert report["gemini_calls"] == 2
    assert report["started_at"] and report["finished_at"]


def test_main_default_usernames_and_preview_report(gemini):
    store = FakeStore({D1: []}, {(D1, NEWS): [raw_post(1, EN_LONG, NEWS)], (D1, "other"): [raw_post(2, EN, "other")]})

    assert sb.main(["summarize"], store=store) == 0

    _, reports = read_reports(Path(sb.LOCAL_WORK_DIR), "summarize")
    report = reports[0]
    assert report["execute"] is False and report["usernames"] == list(sb.DEFAULT_USERNAMES)
    assert report["dates"][D1]["targets"] == 1 and report["dates"][D1]["expected_calls"] == 3
    assert report["totals"]["expected_calls"] == 3
    assert report["changed"] == [] and gemini.count == 0


def test_main_signal_stops_and_restores_handlers(gemini):
    before = {sig: signal.getsignal(sig) for sig in (signal.SIGINT, signal.SIGTERM)}

    def send_sigterm(n, prompt):
        # main 이 종료 신호 처리기를 설치한 상태에서만 보낸다 (아니면 테스트 프로세스가 끝난다)
        assert signal.getsignal(signal.SIGTERM) is not before[signal.SIGTERM]
        if n == 1:
            signal.raise_signal(signal.SIGTERM)
        return False

    gemini.bad_when = send_sigterm
    store = FakeStore({D1: [], D2: []},
                      {(D1, KAKA): [raw_post(10, EN, KAKA), raw_post(11, EN, KAKA)],
                       (D2, KAKA): [raw_post(20, EN, KAKA)]})

    assert sb.main(["summarize", "--execute"], store=store) == 1

    assert gemini.count == 1
    assert [p["url"] for p in store.agg_posts(D1)] == [post_url(10, KAKA)]
    assert store.ops("read_agg", D2) == []
    assert {sig: signal.getsignal(sig) for sig in (signal.SIGINT, signal.SIGTERM)} == before
    _, reports = read_reports(Path(sb.LOCAL_WORK_DIR), "summarize")
    assert reports[0]["stop_reason"] == "signal"


# ==================================================================
# 작업 6: resummarize (지정한 게시글만 다시 요약해 제자리 교체)
# ==================================================================

JA_SHORT = "キオクシア岩手に行くために北上駅に降り立つと、そこから北上線が横手駅に伸びている。"   # 15~249자 일본어
JA_LONG = JA_SHORT * 7                                                               # 250자 이상 일본어
JA_RESULT = "日本語のままの結果です"                                                    # 한국어가 아닌 결과


def ja_post(post_id, text=JA_SHORT, user="user", **fields):
    """일본어로 잘못 저장된 기존 항목 (짧은 글은 translated_text 만, 긴 글은 세 필드)"""
    if len(text) >= 250:
        values = {"translated_text": "日本語の訳", "title": "日本語の題", "summary": "日本語の要約"}
    else:
        values = {"translated_text": "日本語の訳"}
    values.update(fields)
    return agg_post(post_id, text, user, **values)


def write_targets(tmp_path, content, name="targets.txt"):
    path = tmp_path / name
    path.write_text(content, encoding="utf-8")
    return str(path)


def old_ymd(days=10):
    """처리 제외 일자(UTC 오늘·어제)가 아닌 일자"""
    return (dt.datetime.now(dt.timezone.utc).date() - dt.timedelta(days=days)).strftime("%Y%m%d")


@pytest.mark.parametrize("text, expected", [
    ("지쿠호에 가서 깨달은 것인데, 지명은 하루라고 읽는다.", False),
    ("'原'은 'はる'로 읽는다", False),                                 # 한국어 문장 안의 일본어 인용
    ("이쓰키 원작의 가와라다케는 'かわらだけ'라고 읽으며 '春'은 '와라'이다.", False),
    ("원(原)과 춘(春)", False),
    ("原は 한글", False),                                              # 가나·한자 2 = 한글 2 (많지 않음)
    ("原はる 한", True),                                               # 가나·한자 3 > 한글 1
    ("筑豊に行って気付いたが、地名の原ははると読む。", True),
    ("キオクシア", True),                                              # 가타카나만
    ("ｷｵｸｼｱ", True),                                                   # 반각 가타카나
    ("中国的煤矿事故", True),                                           # 한자만
    ("Memory prices will keep rising.", True),                          # 한글 없이 번역할 글자가 있음
    ("NVIDIA GTC 2026", True),                                          # 고유명사만이어도 한글이 없으면 걸린다 (주석의 결정)
    ("NVIDIA 의 Blackwell GPU 출하", False),                             # 영문이 섞인 한국어
    ("ㅋㅋㅋ", False),                                                   # 한글 자모
    ("$NVDA $AMD https://t.co/abc @user 2026", False),                  # 링크·@·$티커·숫자뿐 -> 번역할 글자 없음
    ("#日本語 #キオクシア 정리", False),                                  # #태그는 세지 않는다
    ("@日本語ユーザー https://example.jp/日本 1,234.5%", False),
    ("", False),
    ("「」。、・", False),                                               # 문장 부호뿐 -> 번역할 글자 없음
    ("「ハーフ」", True),                                                # 장음 부호(ー)도 가나로 센다
])
def test_looks_non_korean(text, expected):
    assert sb.looks_non_korean(text) is expected


def test_non_korean_fields():
    post = long_post(1, translated_text="번역", title=JA_RESULT, summary="요약 English mixed")
    assert sb.non_korean_fields(post) == ["title"]
    assert sb.non_korean_fields(agg_post(1, TINY)) == []                 # 요약 필드가 없음
    assert sb.non_korean_fields(agg_post(1, EN, translated_text="Memory")) == ["translated_text"]


# 다른 문자가 섞인 결과 판정용 원문 (실제 저장된 값에서 깨졌던 글의 원문을 줄인 것)
MIX_EN_SRC = ("Tokyo Electron, Bloomberg, Computex, Sam Altman and neoclouds. Jensen raises the export policy matter. "
              "JR East named the train SOAR. Hello Mr. Intrator. Huawei 1-alpha DRAM.")
MIX_JA_SRC = ("プラズマチャンバー内壁のスキャナーはラピダスとキーエンスが使う。電子顕微鏡、地政学的、紡織、神戸電機、"
              "電解研磨、岩手、第一三共、旭化成マイクロデバイス。地名の「原」は「はる」と読む。情ポヨさんとUMCジャパン。")
MIXED_RESULT = "도쿄일렉ตร론의 극저온 에처는 불산을 직접 분사한다"         # 한국어지만 단어 하나가 태국 문자로 깨진 결과


@pytest.mark.parametrize("value, source, flagged", [
    # 한글·로마자·한자·가나·그리스 문자가 아닌 문자 체계 (원문에 없음)
    ("도쿄일렉ตร론의 극저온 에처", MIX_EN_SRC, "ตร"),                 # 태국 문자
    ("샘 أل트먼은 말했다", MIX_EN_SRC, "أل"),                           # 아랍 문자
    ("반도ет업체들의 투자", MIX_EN_SRC, "ет"),                         # 키릴 문자
    ("네וק라우드 기업", MIX_EN_SRC, "וק"),                              # 히브리 문자
    ("아소 다وك이 설립했다", MIX_JA_SRC, "وك"),
    # 가나: 한글 바로 뒤, 원문에 가나가 없음, 인용·괄호 밖에서 조사 없이 남음
    ("블룸버グ에 따르면", MIX_EN_SRC, "グ"),
    ("스캐ナー 장비", MIX_JA_SRC, "ナー"),                              # 원문에 가나가 있어도 한글 바로 뒤면 걸린다
    ("라피ダス가 도입", MIX_JA_SRC, "ダス"),
    ("#라피ダス(Rapidus)가 도입", MIX_EN_SRC, "ダス"),                  # #태그 안도 검사한다
    ("컴퓨텍ックス 2026", MIX_EN_SRC, "ックス"),
    ("키エンス의 센서", MIX_JA_SRC, "エンス"),
    ("통역사 カール・グッツラフ(찰스 귀츨라프)", MIX_EN_SRC, "カール"),   # 영어 원문인데 가나
    ("플라즈마 チャンバー(아니오) 내벽", MIX_JA_SRC, "チャンバー"),      # 번역하지 않고 남긴 낱말
    # 한자: 한글 바로 뒤, 원문에 없는 2자 이상의 한자어가 괄호·따옴표 밖에 있음
    ("전자显미경으로 관찰", MIX_JA_SRC, "显"),
    ("지政학적 위험", MIX_JA_SRC, "政"),
    ("방纺직 공장", MIX_JA_SRC, "纺"),
    ("신고베電機로의 매각", MIX_JA_SRC, "電機"),                         # 원문에 있는 한자어라도 한글 바로 뒤면 걸린다
    ("전해研磨 공정", MIX_JA_SRC, "研磨"),
    ("젠슨이 수출 政策 문제를 제기", MIX_EN_SRC, "政策"),
    ("JR東日本 신칸센", MIX_EN_SRC, "東日本"),
    # 로마자: 한글 바로 뒤의 소문자, 원문에 없는 소문자 낱말 + 조사
    ("이wate가 유명하다", MIX_JA_SRC, "wate"),
    ("네ocloud들은 GPU를 산다", MIX_EN_SRC, "ocloud"),
    ("다ek이치 산쿄", MIX_JA_SRC, "ek"),
    ("마이크로 dispositivi의 센서", MIX_JA_SRC, "dispositivi"),
    # 그리스 문자: 한글 바로 뒤
    ("인τρα토 대표님", MIX_EN_SRC, "τρα"),
])
def test_find_mixed_script_flags_broken_words(value, source, flagged):
    findings = sb.find_mixed_script(value, source)
    assert findings, value
    assert any(flagged in finding for finding in findings), findings


@pytest.mark.parametrize("value, source", [
    ("대(對)중국 수출 규제", MIX_EN_SRC),                               # 괄호 안 한 글자 한자
    ("전(前) 도호쿠 파이오니어", MIX_EN_SRC),
    ("고(故) 니시자와 교수", MIX_EN_SRC),
    ("삼성·SK하이닉스, 中 AMEC 식각 장비", MIX_EN_SRC),                 # 한 글자 한자 약칭
    ("우에노 에이신(上野英信)의 저서", MIX_JA_SRC),                      # 괄호 안 한자 병기 (원문에 없어도)
    ("자오하이쥔(赵海军) 공동 CEO", MIX_EN_SRC),
    ("HBM 높이를 900\u00b5m로 완화", MIX_EN_SRC),                       # U+00B5 MICRO SIGN
    ("19μm 두께, 50Ω, 1α DRAM, 표준편차 σ는", MIX_EN_SRC),              # 숫자·공백 뒤 그리스 문자
    ("'原(원)'은 'はる'로 읽는다", MIX_JA_SRC),                          # 인용한 원문 표기
    ("「原」은 「はる」로 읽는다", MIX_JA_SRC),
    ("情ポヨ가 인용한 기사", MIX_JA_SRC),                                # 원문에 있는 별명 뒤의 조사
    ("UMCジャパン이 있었다", MIX_JA_SRC),
    ("SK하이닉스와 AI가 HBM용 메모리를 공급", MIX_EN_SRC),               # 로마자 대문자와 한글의 결합
    ("CoreWeave는 iPhone과 xAI를", MIX_EN_SRC),                         # 대문자가 섞인 낱말 + 조사
    ("HBM3e를 사용하고 v8e도 채택", MIX_EN_SRC),                        # 숫자 뒤 소문자
    ("neocloud들에게 공급", MIX_EN_SRC),                                 # 원문에 있는 소문자 낱말 + 조사
    ("수십nm 공정과 수백μm 두께", MIX_EN_SRC),                          # 수를 나타내는 한글 뒤 단위
    ("'Meals & Café Roiche'가 자리", MIX_EN_SRC),
    ("자세히 보기: https://t.co/abc가나다 pse.is/8kafyz에서", MIX_EN_SRC),   # 링크는 세지 않는다
    ("ㅋㅋ 메모리 가격", MIX_EN_SRC),
    ("", MIX_EN_SRC),
    (None, MIX_EN_SRC),
])
def test_find_mixed_script_allows_normal_notation(value, source):
    assert sb.find_mixed_script(value, source) == []


JA_FULL_WIDTH = "濃度は３ｐｐｍ（ｐｐｍは１００万分の１）で、ﾛｰﾑの工場は４７万ｍ²。"


@pytest.mark.parametrize("value, source, flagged", [
    # 전각과 반각은 같은 글자로 본다
    ("농도는 3ppm(ppm은 100만분의 1)이다", JA_FULL_WIDTH, None),
    ("농도는 3ppm(ppm은 100만분의 1)이다", "濃度は3ppb。", "ppm"),
    ("농도는 3ppm(ｐｐｍ은 100만분의 1)이다", "濃度は3ppm。", None),
    ("ローム가 지은 공장", JA_FULL_WIDTH, None),
    # 수를 나타내는 한글 뒤의 단위는 지수나 조사가 붙어도 정상
    ("부지는 47만m²(약 14만 평)", JA_FULL_WIDTH, None),
    ("부지는 47만m²의 공장, 수백km²에", JA_FULL_WIDTH, None),
    ("용적은 5천m³이고 수십nm의 회로, 수백ｎｍ급", JA_FULL_WIDTH, None),
    # 단위로 시작할 뿐인 깨진 글자와 수가 아닌 한글 뒤는 그대로 걸린다
    ("다수만okichi가", JA_FULL_WIDTH, "okichi"),
    ("47만mospheric 설비", JA_FULL_WIDTH, "mospheric"),
    ("네ocloud들은 GPU를 산다", JA_FULL_WIDTH, "ocloud"),
    ("부지m²", JA_FULL_WIDTH, "m"),
    # 악센트 붙은 로마자에서 끊어 앞부분만 단위로 보지 않는다. 글자가 아닌 × ÷ 에서는 끊는다
    ("수백만más 늘었다", JA_FULL_WIDTH, "más"),
    ("조múltiple 공정", JA_FULL_WIDTH, "múltiple"),
    ("다만sản xuất", JA_FULL_WIDTH, "sản"),
    ("부지 47만m×2동", JA_FULL_WIDTH, None),
    ("수십만km÷h", JA_FULL_WIDTH, None),
    ("두께는 수백µm의 막", JA_FULL_WIDTH, None),
    ("2027년도within", JA_FULL_WIDTH, "within"),
])
def test_find_mixed_script_width_and_units(value, source, flagged):
    findings = sb.find_mixed_script(value, source)
    assert [finding.split("'")[1] for finding in findings] == ([flagged] if flagged else []), findings


def test_find_mixed_script_other_script_in_source_is_allowed_unless_next_to_hangul():
    source = "Привет мир, Samsung"
    assert sb.find_mixed_script("러시아어 인사 'Привет'", source) == []
    assert sb.find_mixed_script("러시아어 Привет 인사", source) == []
    assert sb.find_mixed_script("러시아어Привет 인사", source) != []          # 원문에 있어도 한글에 붙으면 걸린다


def test_find_mixed_script_reports_each_word_once():
    findings = sb.find_mixed_script("네ocloud와 네ocloud와 네ocloud가", MIX_EN_SRC)
    assert len(findings) == 2 and all("ocloud" in finding for finding in findings)


def test_mixed_script_fields():
    post = long_post(1, text=EN_LONG, translated_text=MIXED_RESULT, title="정상 제목", summary="블룸버グ에 따르면")
    fields = sb.mixed_script_fields(post)
    assert list(fields) == ["translated_text", "summary"]
    assert any("ตร" in finding for finding in fields["translated_text"])
    assert sb.mixed_script_fields(agg_post(1, TINY)) == {}                       # 요약 필드가 없음
    # 원문(text)과 대조한다: 원문에 있는 별명 뒤의 조사는 통과, 원문에 가나가 없으면 걸린다
    assert sb.mixed_script_fields(agg_post(1, "情ポヨさんの記事", translated_text="情ポヨ가 인용")) == {}
    assert list(sb.mixed_script_fields(agg_post(1, EN, translated_text="情ポヨ가 인용"))) == ["translated_text"]


def test_parse_targets_skips_comments_blank_and_duplicates():
    lines = [
        "# 대상 목록",
        "",
        f"{D2} {post_url(2)}",
        f"  {D1}\t{post_url(1)}  ",
        "   # 들여쓴 주석",
        f"{D2} {post_url(2)}",                       # 같은 줄 -> 한 번만
        f"{D1} {post_url(2)}",                       # 같은 url 이라도 일자가 다르면 다른 대상
    ]
    assert sb.parse_targets(lines) == [(D2, post_url(2)), (D1, post_url(1)), (D1, post_url(2))]


@pytest.mark.parametrize("lines", [
    [f"2026010 {post_url(1)}"],                      # 일자 자릿수
    [f"20260230 {post_url(1)}"],                     # 없는 날짜
    [f"2026-01-01 {post_url(1)}"],
    [D1],                                            # url 없음
    [f"{D1} {post_url(1)} extra"],                   # 항목이 셋
    [f"{D1} x.com/user/status/1"],                   # http(s) url 이 아님
    [f"{post_url(1)} {D1}"],                         # 순서가 바뀜
    [],
    ["# 주석만", "", "   "],                          # 대상 0개
])
def test_parse_targets_rejects_bad_format(lines):
    with pytest.raises(ValueError):
        sb.parse_targets(lines)


def test_read_targets_file(tmp_path):
    path = write_targets(tmp_path, f"# 주석\n{D1} {post_url(1)}\n\n{D1} {post_url(1)}\n")
    assert sb.read_targets_file(path) == [(D1, post_url(1))]
    with pytest.raises(OSError):
        sb.read_targets_file(str(tmp_path / "missing.txt"))
    bad = write_targets(tmp_path, f"{D1}\n", name="bad.txt")
    with pytest.raises(ValueError, match="1"):                           # 오류 메시지에 줄 번호
        sb.read_targets_file(bad)


def test_check_only_fields_resummarized_rejects_other_changes():
    long_ja = ja_post(1, JA_LONG)
    short_ja = ja_post(2)
    other = long_post(3)
    original = [long_ja, short_ja, other]
    new_long = dict(long_ja, translated_text="새 번역", title="새 제목", summary="새 요약")
    updated = [new_long, short_ja, other]
    assert sb.check_only_fields_resummarized(original, updated, {0}) == (True, None)

    # 세 필드가 아닌 값이 바뀜
    assert sb.check_only_fields_resummarized(original, [dict(new_long, text="다른 원문"), short_ja, other], {0})[0] is False
    # 키 순서 변경 / 키 추가
    reordered = {key: new_long[key] for key in reversed(list(new_long))}
    assert sb.check_only_fields_resummarized(original, [reordered, short_ja, other], {0})[0] is False
    assert sb.check_only_fields_resummarized(original, [dict(new_long, extra=1), short_ja, other], {0})[0] is False
    added_key = dict(short_ja, title="새 제목")
    assert sb.check_only_fields_resummarized(original, [long_ja, added_key, other], {1})[0] is False
    # 새 값이 한국어가 아님 / 실패 문구 / 빈 값
    for bad_value in (JA_RESULT, API_ERR, "", "  "):
        bad = [dict(new_long, title=bad_value), short_ja, other]
        assert sb.check_only_fields_resummarized(original, bad, {0})[0] is False, bad_value
    # 새 값에 다른 문자가 섞임 (원문 text 와 대조)
    ok, reason = sb.check_only_fields_resummarized(original, [dict(new_long, summary=MIXED_RESULT), short_ja, other], {0})
    assert ok is False and "summary" in reason and "ตร" in reason
    # 지정하지 않은 항목 변경
    bad = [new_long, short_ja, dict(other, title="다른 제목")]
    assert sb.check_only_fields_resummarized(original, bad, {0})[0] is False
    # 항목 추가·삭제·순서 변경
    assert sb.check_only_fields_resummarized(original, updated + [long_post(4)], {0})[0] is False
    assert sb.check_only_fields_resummarized(original, updated[:2], {0})[0] is False
    assert sb.check_only_fields_resummarized(original, [short_ja, new_long, other], {1})[0] is False

    # 대상이 될 수 없는 항목: 한국어 원문, 요약 필드 없음, url 중복, url 없음
    ko = long_post(5, text=KO_LONG, translated_text="")
    assert sb.check_only_fields_resummarized([ko], [dict(ko, title="새 제목")], {0})[0] is False
    tiny = agg_post(6, TINY)
    assert sb.check_only_fields_resummarized([tiny], [tiny], {0})[0] is False
    dup = [short_ja, ja_post(2, translated_text="다른 값")]
    assert sb.check_only_fields_resummarized(dup, [dict(short_ja, translated_text="새 번역"), dup[1]], {0})[0] is False
    no_url = dict(short_ja)
    del no_url["url"]
    assert sb.check_only_fields_resummarized([no_url], [dict(no_url, translated_text="새 번역")], {0})[0] is False


def resummarize_store():
    # 키 순서가 일일 배치와 다른 항목도 키 순서를 그대로 둔다
    odd_order = {"url": post_url(1), "translated_text": "日本語の訳", "id": "1", "text": JA_LONG,
                 "title": "日本語の題", "created_at": "2026-01-01T01:00:00.000Z", "summary": "日本語の要約",
                 "image_urls": ["https://pbs.twimg.com/media/A?format=jpg&name=large"], "extra": {"k": [1, 2]}}
    return FakeStore({
        D1: [odd_order, long_post(2), ja_post(3), agg_post(4, TINY), long_post(5, text=EN_LONG + " 5")],
        D2: [ja_post(6)],
    })


def test_resummarize_replaces_only_targets_in_place(gemini):
    store = resummarize_store()
    original = store.agg_posts(D1)
    original_bytes = store.agg_bytes(D1)
    d2_bytes = store.agg_bytes(D2)

    summary = sb.run_resummarize(store, [(D1, post_url(3)), (D1, post_url(1))], execute=True)

    assert summary.exit_code == 0 and summary.failed == [] and summary.stop_reason is None
    assert summary.uploaded_dates == [D1]
    assert store.backups[D1] == original_bytes
    posts = store.agg_posts(D1)
    assert [p["url"] for p in posts] == [p["url"] for p in original]
    # 파일 순서(3 -> 1)대로 요약: 3번은 호출 1회, 1번은 3회
    assert posts[2] == dict(original[2], translated_text="생성값 1") and list(posts[2]) == list(original[2])
    assert posts[0] == dict(original[0], translated_text="생성값 2", title="생성값 3", summary="생성값 4")
    assert list(posts[0]) == list(original[0])
    for index in (1, 3, 4):
        assert posts[index] == original[index] and list(posts[index]) == list(original[index])
    assert store.agg_bytes(D2) == d2_bytes and D2 not in store.backups
    assert gemini.count == 4 and summary.gemini_calls == 4
    # 저장된 값을 재사용하지 않는다 (세 필드 모두 다시 요청)
    assert all("日本語の" not in prompt for prompt in gemini.prompts)
    # 실행 보고서용: 이전 값과 새 값
    assert summary.changed == [
        {"date": D1, "url": post_url(3), "attempts": 1,
         "old": {"translated_text": "日本語の訳"}, "new": {"translated_text": "생성값 1"}},
        {"date": D1, "url": post_url(1), "attempts": 1,
         "old": {"translated_text": "日本語の訳", "title": "日本語の題", "summary": "日本語の要約"},
         "new": {"translated_text": "생성값 2", "title": "생성값 3", "summary": "생성값 4"}},
    ]
    row = summary.dates[D1]
    assert row["targets"] == 2 and row["found"] == 2 and row["replaced"] == 2 and row["failed"] == 0
    assert row["result"] == "uploaded"


def test_resummarize_keeps_existing_backup(gemini):
    store = FakeStore({D1: [ja_post(1)]})
    original_bytes = store.agg_bytes(D1)

    first = sb.run_resummarize(store, [(D1, post_url(1))], execute=True)
    second = sb.run_resummarize(store, [(D1, post_url(1))], execute=True)

    assert first.uploaded_dates == [D1] and second.uploaded_dates == [D1]
    assert store.backups[D1] == original_bytes                            # 처음 원본 그대로
    assert store.agg_posts(D1)[0]["translated_text"] == "생성값 2"         # 두 번째 실행도 다시 요약
    assert len(store.ops("backup_agg", D1)) == 2 and len(store.ops("upload_agg", D1)) == 2


def test_resummarize_after_fix_korean_keeps_first_backup(gemini):
    store = FakeStore({D1: [agg_post(1, KO, translated_text="이미 한국어입니다."), ja_post(2)]})
    original_bytes = store.agg_bytes(D1)

    sb.run_fix_korean(store, [D1], execute=True)
    summary = sb.run_resummarize(store, [(D1, post_url(2))], execute=True)

    assert summary.uploaded_dates == [D1]
    assert store.backups[D1] == original_bytes
    posts = store.agg_posts(D1)
    assert posts[0]["translated_text"] == "" and posts[1]["translated_text"] == "생성값 1"


def test_resummarize_retries_non_korean_result_then_applies(gemini):
    # 긴 글에서 제목만 한국어가 아니면 제목만 다시 요청하고, 통과한 번역·요약은 그대로 쓴다
    gemini.bad_when = lambda n, prompt: n == 2
    gemini.bad_value = JA_RESULT
    store = FakeStore({D1: [ja_post(1, JA_LONG)]})

    summary = sb.run_resummarize(store, [(D1, post_url(1))], execute=True)

    assert summary.exit_code == 0 and summary.failed == []
    assert gemini.count == 4 and summary.gemini_calls == 4
    post = store.agg_posts(D1)[0]
    assert (post["translated_text"], post["title"], post["summary"]) == ("생성값 1", "생성값 4", "생성값 3")
    assert summary.changed[0]["attempts"] == 2
    assert summary.dates[D1]["retries"] == 1


def test_resummarize_non_korean_until_limit_keeps_old_value_and_applies_others(gemini):
    assert sb.RESUMMARIZE_MAX_ATTEMPTS == 3
    gemini.bad_when = lambda n, prompt: FAIL_MARK in prompt
    gemini.bad_value = JA_RESULT
    store = FakeStore({D1: [ja_post(1, JA_SHORT + FAIL_MARK), ja_post(2)]})
    original = store.agg_posts(D1)

    summary = sb.run_resummarize(store, [(D1, post_url(1)), (D1, post_url(2))], execute=True)

    assert gemini.count == 3 + 1
    posts = store.agg_posts(D1)
    assert posts[0] == original[0]                                        # 쓰지 않고 기존 값 유지
    assert posts[1] == dict(original[1], translated_text="생성값 4")      # 같은 일자의 다른 글은 반영
    assert summary.uploaded_dates == [D1]
    assert summary.failed == [{"date": D1, "url": post_url(1), "reason": "non_korean", "attempts": 3,
                               "old": {"translated_text": "日本語の訳"},
                               "rejected": {"translated_text": JA_RESULT}}]
    assert [item["url"] for item in summary.changed] == [post_url(2)]
    assert summary.exit_code == 1 and summary.stop_reason is None
    assert summary.dates[D1]["replaced"] == 1 and summary.dates[D1]["failed"] == 1


def test_resummarize_retries_mixed_script_result_then_applies(gemini, caplog):
    # 한국어지만 단어 하나가 다른 문자로 깨진 결과도 다시 요약한다
    gemini.bad_when = lambda n, prompt: n == 1
    gemini.bad_value = MIXED_RESULT
    store = FakeStore({D1: [ja_post(1)]})

    summary = sb.run_resummarize(store, [(D1, post_url(1))], execute=True)

    assert summary.exit_code == 0 and summary.failed == []
    assert gemini.count == 2 and summary.gemini_calls == 2
    assert store.agg_posts(D1)[0]["translated_text"] == "생성값 2"
    assert summary.changed[0]["attempts"] == 2 and summary.dates[D1]["retries"] == 1
    assert "ตร" in caplog.text and "1/3" in caplog.text                     # 어떤 글자가 걸렸는지 로그에 남긴다


def test_resummarize_mixed_script_until_limit_keeps_old_value_and_returns_1(tmp_path, gemini):
    ymd = old_ymd()
    gemini.bad_when = lambda n, prompt: FAIL_MARK in prompt
    gemini.bad_value = MIXED_RESULT
    store = FakeStore({ymd: [ja_post(1), ja_post(2, JA_SHORT + FAIL_MARK)]})
    original = store.agg_posts(ymd)
    path = write_targets(tmp_path, f"{ymd} {post_url(1)}\n{ymd} {post_url(2)}\n")

    assert sb.main(["resummarize", "--targets", path, "--execute"], store=store) == 1

    posts = store.agg_posts(ymd)
    assert posts[0] == dict(original[0], translated_text="생성값 1")      # 같은 일자의 다른 글은 반영
    assert posts[1] == original[1]                                          # 쓰지 않고 기존 값 유지
    _, reports = read_reports(Path(sb.LOCAL_WORK_DIR), "resummarize")
    report = reports[0]
    assert report["gemini_calls"] == 1 + 3 and report["uploaded_dates"] == [ymd]
    [failed] = report["failed"]
    assert (failed["url"], failed["reason"], failed["attempts"]) == (post_url(2), "mixed_script", 3)
    assert failed["old"] == {"translated_text": "日本語の訳"}
    assert failed["rejected"] == {"translated_text": MIXED_RESULT}
    assert list(failed["mixed_script"]) == ["translated_text"]                # 어떤 글자가 걸렸는지 보고서에 남긴다
    assert any("ตร" in finding for finding in failed["mixed_script"]["translated_text"])


def test_resummarize_failure_reason_is_from_last_attempt(gemini):
    # 한국어가 아닌 결과 다음에 섞인 결과가 나오면 마지막 사유(mixed_script)로 남긴다. 둘 다면 non_korean 이 먼저
    def bad(n, prompt):
        gemini.bad_value = JA_RESULT if n == 1 else MIXED_RESULT
        return True
    gemini.bad_when = bad
    store = FakeStore({D1: [ja_post(1)]})

    summary = sb.run_resummarize(store, [(D1, post_url(1))], execute=True)

    assert gemini.count == 3
    assert [(item["reason"], item["attempts"]) for item in summary.failed] == [("mixed_script", 3)]
    assert store.agg_posts(D1)[0]["translated_text"] == "日本語の訳"
    assert summary.exit_code == 1

    gemini.bad_when = lambda n, prompt: True
    gemini.bad_value = "日本語の結果 도쿄일렉ตร론"                           # 한국어가 아니면서 섞임
    summary = sb.run_resummarize(store, [(D1, post_url(1))], execute=True)
    assert [item["reason"] for item in summary.failed] == ["non_korean"]
    assert "mixed_script" not in summary.failed[0]


@pytest.mark.parametrize("bad", [API_ERR, ""])
def test_resummarize_api_failure_keeps_old_value_without_retry(gemini, bad):
    gemini.bad_when = lambda n, prompt: FAIL_MARK in prompt
    gemini.bad_value = bad
    store = FakeStore({D1: [ja_post(1, JA_LONG + FAIL_MARK), ja_post(2)]})
    original = store.agg_posts(D1)

    summary = sb.run_resummarize(store, [(D1, post_url(1)), (D1, post_url(2))], execute=True)

    assert gemini.count == 3 + 1                                          # 요약 실패는 다시 시도하지 않는다
    posts = store.agg_posts(D1)
    assert posts[0] == original[0]
    assert posts[1]["translated_text"] == "생성값 4"
    assert [(item["url"], item["reason"]) for item in summary.failed] == [(post_url(1), "summary_failed")]
    assert summary.exit_code == 1


def test_resummarize_does_not_upload_when_date_level_check_fails(gemini, monkeypatch):
    store = FakeStore({D1: [ja_post(1), long_post(2)]})
    before = store.agg_bytes(D1)
    real = sb.check_only_fields_resummarized

    def reject_date_level(original, updated, changed):
        if len(original) > 1:                                    # 일자 전체 검사만 거절한다 (게시글 단위 검사는 그대로)
            return False, "test"
        return real(original, updated, changed)

    monkeypatch.setattr(sb, "check_only_fields_resummarized", reject_date_level)
    summary = sb.run_resummarize(store, [(D1, post_url(1))], execute=True)

    assert gemini.count == 1
    assert summary.verify_failed_dates == [D1] and summary.uploaded_dates == []
    assert summary.changed == [] and summary.exit_code == 1
    assert store.agg_bytes(D1) == before and store.backups == {} and store.ops("upload_agg") == []


def test_resummarize_post_level_check_failure_is_recorded(gemini):
    # 기존 항목에 title 이 없는 250자 이상 글: 요약하면 키가 늘어나므로 쓰지 않는다
    post = agg_post(1, JA_LONG, translated_text="日本語の訳")
    store = FakeStore({D1: [post, ja_post(2)]})

    summary = sb.run_resummarize(store, [(D1, post_url(1)), (D1, post_url(2))], execute=True)

    posts = store.agg_posts(D1)
    assert posts[0] == post and posts[1]["translated_text"] == "생성값 4"
    assert [(item["url"], item["reason"]) for item in summary.failed] == [(post_url(1), "check_failed")]
    assert summary.exit_code == 1


def test_resummarize_unresolved_targets_are_failed_without_calls(gemini):
    today = dt.datetime.now(dt.timezone.utc).date()
    yesterday, today_ymd = [(today - dt.timedelta(days=d)).strftime("%Y%m%d") for d in (1, 0)]
    store = FakeStore({
        D1: [ja_post(1), ja_post(2), ja_post(2, translated_text="중복"), long_post(3, text=KO_LONG, translated_text=""),
             agg_post(4, TINY)],
        yesterday: [ja_post(10)],
        today_ymd: [ja_post(11)],
    })
    store.put_agg(D3, b"{broken")
    before = {ymd: store.agg_bytes(ymd) for ymd in (D1, yesterday, today_ymd)}
    targets = [(D1, post_url(1)), (D1, post_url(2)), (D1, post_url(3)), (D1, post_url(4)), (D1, post_url(99)),
               (D2, post_url(20)), (D3, post_url(30)), (yesterday, post_url(10)), (today_ymd, post_url(11))]

    summary = sb.run_resummarize(store, targets, execute=True)

    assert gemini.count == 1                                              # 1번만 요약
    assert store.agg_posts(D1)[0]["translated_text"] == "생성값 1"
    assert summary.uploaded_dates == [D1]
    reasons = {(item["date"], item["url"]): item["reason"] for item in summary.failed}
    assert reasons == {
        (D1, post_url(2)): "duplicate_url",
        (D1, post_url(3)): "korean_post",
        (D1, post_url(4)): "nothing_to_summarize",
        (D1, post_url(99)): "not_found",
        (D2, post_url(20)): "no_agg_file",
        (D3, post_url(30)): "bad_agg_file",
        (yesterday, post_url(10)): "excluded_date",
        (today_ymd, post_url(11)): "excluded_date",
    }
    assert store.ops("read_agg", yesterday) == [] and store.ops("read_agg", today_ymd) == []
    assert store.agg_bytes(yesterday) == before[yesterday] and store.agg_bytes(today_ymd) == before[today_ymd]
    assert [item["date"] for item in summary.bad_files] == [D3]
    assert summary.dates[D1]["unresolved"] == 4 and summary.dates[D1]["found"] == 1
    assert summary.dates[yesterday]["result"] == "excluded"
    assert summary.exit_code == 1


def test_resummarize_preview_counts_without_calls_or_writes(gemini):
    store = FakeStore({D1: [ja_post(1, JA_LONG), ja_post(2), long_post(3, text=KO_LONG, translated_text="")],
                       D2: [ja_post(4)]})
    before = {ymd: store.agg_bytes(ymd) for ymd in (D1, D2)}
    original_call_gemini_api = tweet_summarizer.call_gemini_api

    summary = sb.run_resummarize(store, [(D1, post_url(1)), (D1, post_url(2)), (D1, post_url(3)),
                                         (D1, post_url(99)), (D2, post_url(4))], execute=False)

    assert gemini.count == 0 and summary.gemini_calls == 0
    assert tweet_summarizer.call_gemini_api is original_call_gemini_api
    assert store.backups == {} and store.ops("upload_agg") == [] and store.ops("backup_agg") == []
    assert {ymd: store.agg_bytes(ymd) for ymd in (D1, D2)} == before
    row = summary.dates[D1]
    assert row["targets"] == 5 - 1 and row["found"] == 2 and row["unresolved"] == 2
    assert row["expected_calls"] == 3 + 1 and row["result"] == "preview"
    assert summary.dates[D2]["expected_calls"] == 1 and summary.dates[D2]["result"] == "preview"
    assert {(item["url"], item["reason"]) for item in summary.failed} == {(post_url(3), "korean_post"),
                                                                           (post_url(99), "not_found")}
    assert summary.changed == [] and summary.exit_code == 1


def test_resummarize_preview_all_found_returns_0(gemini):
    store = FakeStore({D1: [ja_post(1), ja_post(2, JA_LONG)]})

    summary = sb.run_resummarize(store, [(D1, post_url(1)), (D1, post_url(2))], execute=False)

    assert summary.exit_code == 0 and summary.failed == []
    assert summary.dates[D1]["found"] == 2 and summary.dates[D1]["expected_calls"] == 4
    assert gemini.count == 0


def test_resummarize_stops_on_cooldown_and_saves_finished_posts(gemini):
    gemini.block_when = lambda n, prompt: FAIL_MARK in prompt
    store = FakeStore({D1: [ja_post(1), ja_post(2, JA_SHORT + FAIL_MARK), ja_post(3)], D2: [ja_post(4)]})
    original = store.agg_posts(D1)
    d2_before = store.agg_bytes(D2)
    targets = [(D1, post_url(1)), (D1, post_url(2)), (D1, post_url(3)), (D2, post_url(4))]

    summary = sb.run_resummarize(store, targets, execute=True)

    assert summary.stop_reason == "gemini_cooldown" and summary.exit_code == 1
    assert gemini.count == 2
    posts = store.agg_posts(D1)
    assert posts[0]["translated_text"] == "생성값 1"
    assert posts[1] == original[1] and posts[2] == original[2]
    assert summary.uploaded_dates == [D1]
    assert [item["url"] for item in summary.failed] == [post_url(2)]
    assert summary.pending == [{"date": D1, "url": post_url(3)}, {"date": D2, "url": post_url(4)}]
    assert store.ops("read_agg", D2) == [] and store.agg_bytes(D2) == d2_before


def test_resummarize_stops_after_max_consecutive_failures(gemini, monkeypatch):
    monkeypatch.setattr(sb, "MAX_CONSECUTIVE_FAILURES", 2)
    gemini.bad_when = lambda n, prompt: FAIL_MARK in prompt
    gemini.bad_value = JA_RESULT
    store = FakeStore({D1: [ja_post(1, JA_SHORT + FAIL_MARK), ja_post(2, JA_SHORT + FAIL_MARK + "2"), ja_post(3)]})

    summary = sb.run_resummarize(store, [(D1, post_url(1)), (D1, post_url(2)), (D1, post_url(3))], execute=True)

    assert summary.stop_reason == "consecutive_failures" and summary.exit_code == 1
    assert gemini.count == 3 + 3
    assert len(summary.failed) == 2 and summary.pending == [{"date": D1, "url": post_url(3)}]
    assert summary.dates[D1]["result"] == "no_change" and store.ops("upload_agg") == []


def test_resummarize_signal_saves_partial_date(gemini):
    store = FakeStore({D1: [ja_post(1), ja_post(2)], D2: [ja_post(3)]})

    summary = sb.run_resummarize(store, [(D1, post_url(1)), (D1, post_url(2)), (D2, post_url(3))],
                                 execute=True, stop_requested=lambda: gemini.count >= 1)

    assert summary.stop_reason == "signal" and summary.exit_code == 1
    assert gemini.count == 1
    posts = store.agg_posts(D1)
    assert posts[0]["translated_text"] == "생성값 1" and posts[1]["translated_text"] == "日本語の訳"
    assert summary.uploaded_dates == [D1] and store.ops("read_agg", D2) == []
    assert summary.pending == [{"date": D1, "url": post_url(2)}, {"date": D2, "url": post_url(3)}]


def test_main_resummarize_preview_and_report(tmp_path, gemini):
    ymd = old_ymd()
    store = FakeStore({ymd: [ja_post(1), ja_post(2, JA_LONG)]})
    before = store.agg_bytes(ymd)
    path = write_targets(tmp_path, f"# 18건\n{ymd} {post_url(1)}\n{ymd} {post_url(2)}\n{ymd} {post_url(1)}\n")

    assert sb.main(["resummarize", "--targets", path], store=store) == 0

    assert gemini.count == 0 and store.backups == {} and store.agg_bytes(ymd) == before
    _, reports = read_reports(Path(sb.LOCAL_WORK_DIR), "resummarize")
    report = reports[0]
    assert report["execute"] is False and report["targets_file"] == path and report["target_count"] == 2
    assert report["start_ymd"] is None and report["usernames"] is None
    assert report["totals"]["found"] == 2 and report["totals"]["expected_calls"] == 4
    assert report["exit_code"] == 0


def test_main_resummarize_execute_report_has_old_and_new(tmp_path, gemini):
    ymd = old_ymd()
    gemini.bad_when = lambda n, prompt: FAIL_MARK in prompt
    gemini.bad_value = JA_RESULT
    store = FakeStore({ymd: [ja_post(1), ja_post(2, JA_SHORT + FAIL_MARK)]})
    path = write_targets(tmp_path, f"{ymd} {post_url(1)}\n{ymd} {post_url(2)}\n{ymd} {post_url(3)}\n")

    assert sb.main(["resummarize", "--targets", path, "--execute"], store=store) == 1

    _, reports = read_reports(Path(sb.LOCAL_WORK_DIR), "resummarize")
    report = reports[0]
    assert report["changed"] == [{"date": ymd, "url": post_url(1), "attempts": 1,
                                  "old": {"translated_text": "日本語の訳"}, "new": {"translated_text": "생성값 1"}}]
    assert [(item["url"], item["reason"]) for item in report["failed"]] == [(post_url(3), "not_found"),
                                                                            (post_url(2), "non_korean")]
    assert report["failed"][1]["rejected"] == {"translated_text": JA_RESULT}
    assert report["uploaded_dates"] == [ymd] and report["gemini_calls"] == 1 + 3
    assert store.agg_posts(ymd)[0]["translated_text"] == "생성값 1"


def test_main_resummarize_excludes_yesterday_and_today(tmp_path, gemini):
    today = dt.datetime.now(dt.timezone.utc).date()
    yesterday, today_ymd = [(today - dt.timedelta(days=d)).strftime("%Y%m%d") for d in (1, 0)]
    store = FakeStore({yesterday: [ja_post(1)], today_ymd: [ja_post(2)]})
    path = write_targets(tmp_path, f"{yesterday} {post_url(1)}\n{today_ymd} {post_url(2)}\n")

    assert sb.main(["resummarize", "--targets", path, "--execute"], store=store) == 1

    assert gemini.count == 0 and store.ops("read_agg") == [] and store.ops("upload_agg") == []


@pytest.mark.parametrize("content", [
    "",
    "# 주석만\n\n",
    f"{D1}\n",
    f"{D1} {post_url(1)} extra\n",
    f"20260230 {post_url(1)}\n",
])
def test_main_resummarize_rejects_bad_targets_file(tmp_path, content):
    path = write_targets(tmp_path, content)
    store = FakeStore({D1: [ja_post(1)]})
    with pytest.raises(SystemExit) as exc:
        sb.main(["resummarize", "--targets", path, "--execute"], store=store)
    assert exc.value.code == 2
    assert store.calls == []


@pytest.mark.parametrize("extra", [
    [],                                                       # --targets 없음
    ["--targets", "MISSING"],                                 # 파일 없음
    ["--targets", "TARGETS", "--start-ymd", D1],              # 일자는 대상 파일에서 정해진다
    ["--targets", "TARGETS", "--end-ymd", D1],
    ["--targets", "TARGETS", "--usernames", KAKA],
])
def test_main_resummarize_rejects_bad_arguments(tmp_path, extra):
    targets = write_targets(tmp_path, f"{D1} {post_url(1)}\n")
    argv = ["resummarize"] + [{"TARGETS": targets, "MISSING": str(tmp_path / "missing.txt")}.get(a, a) for a in extra]
    store = FakeStore({D1: [ja_post(1)]})
    with pytest.raises(SystemExit) as exc:
        sb.main(argv, store=store)
    assert exc.value.code == 2
    assert store.calls == []


def test_main_resummarize_signal_stops_and_restores_handlers(tmp_path, gemini):
    before = {sig: signal.getsignal(sig) for sig in (signal.SIGINT, signal.SIGTERM)}

    def send_sigterm(n, prompt):
        assert signal.getsignal(signal.SIGTERM) is not before[signal.SIGTERM]
        if n == 1:
            signal.raise_signal(signal.SIGTERM)
        return False

    gemini.bad_when = send_sigterm
    ymd = old_ymd()
    store = FakeStore({ymd: [ja_post(1), ja_post(2)]})
    path = write_targets(tmp_path, f"{ymd} {post_url(1)}\n{ymd} {post_url(2)}\n")

    assert sb.main(["resummarize", "--targets", path, "--execute"], store=store) == 1

    assert gemini.count == 1
    posts = store.agg_posts(ymd)
    assert posts[0]["translated_text"] == "생성값 1" and posts[1]["translated_text"] == "日本語の訳"
    assert {sig: signal.getsignal(sig) for sig in (signal.SIGINT, signal.SIGTERM)} == before
    _, reports = read_reports(Path(sb.LOCAL_WORK_DIR), "resummarize")
    assert reports[0]["stop_reason"] == "signal" and reports[0]["pending"] == [{"date": ymd, "url": post_url(2)}]


# ------------------------------------------------------------------ resummarize 독립 검증 (tester 추가)

def test_resummarize_upload_bytes_differ_only_in_target_field_lines(gemini):
    """
    올린 바이트를 원본 바이트와 줄 단위로 직접 비교한다 (구현의 검사 함수를 쓰지 않는 독립 판정).
    원본은 일일 배치 형식(ensure_ascii=False, indent=4)이고, 바뀐 줄은 모두 대상 글의 요약 필드 한 줄이어야 한다.
    """
    import difflib
    tricky = {"url": post_url(1), "id": "1", "created_at": "2026-01-01T01:00:00.000Z",
              "text": 'EN "quote" \\ back\nslash 😀 $NVDA ' * 10, "image_urls": ["https://a/b?x=1&y=2"],
              "translated_text": "번역 1", "title": "제목 \"1\"", "summary": "- 요약\n- 둘", "score": 1.5,
              "count": 3, "flag": True, "none": None, "nested": {"k": [1, {"z": "ㅋ"}]}}
    target_long = ja_post(2, JA_LONG)
    target_short = ja_post(3)
    original = [tricky, target_long, dict(tricky, url=post_url(4)), target_short, agg_post(5, TINY)]
    original_bytes = json.dumps(original, ensure_ascii=False, indent=4).encode("utf-8")
    store = FakeStore()
    store.put_agg(D1, original_bytes)

    summary = sb.run_resummarize(store, [(D1, post_url(2)), (D1, post_url(3))], execute=True)

    assert summary.uploaded_dates == [D1] and summary.exit_code == 0
    new_bytes = store.agg_bytes(D1)
    old_lines, new_lines = original_bytes.decode().split("\n"), new_bytes.decode().split("\n")
    changed = []
    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, old_lines, new_lines, autojunk=False).get_opcodes():
        if tag == "equal":
            continue
        assert tag == "replace" and i2 - i1 == j2 - j1, (tag, i1, i2, j1, j2)
        changed.extend(zip(old_lines[i1:i2], new_lines[j1:j2]))
    # 긴 대상 3줄 + 짧은 대상 1줄만 바뀌고, 각 줄의 키는 그대로
    assert len(changed) == 4
    for old_line, new_line in changed:
        old_key = re.match(r'^        "(translated_text|title|summary)": ', old_line)
        new_key = re.match(r'^        "(translated_text|title|summary)": ', new_line)
        assert old_key and new_key and old_key.group(1) == new_key.group(1), (old_line, new_line)
    # 바뀐 줄을 원본 값으로 되돌리면 원본 바이트와 같다
    assert all("日本語の" in old_line and "생성값" in new_line for old_line, new_line in changed)


def test_resummarize_upload_conflict_skips_date_and_continues(gemini):
    store = FakeStore({D1: [ja_post(1)], D2: [ja_post(2)]})
    store.conflict_dates.add(D1)
    d1_before = store.agg_bytes(D1)

    summary = sb.run_resummarize(store, [(D1, post_url(1)), (D2, post_url(2))], execute=True)

    assert summary.conflict_dates == [D1] and summary.uploaded_dates == [D2]
    assert store.agg_bytes(D1) == d1_before
    assert [item["url"] for item in summary.changed] == [post_url(2)]     # 올리지 못한 글은 changed 에 넣지 않음
    assert summary.dates[D1]["result"] == "conflict" and summary.exit_code == 1


def test_resummarize_does_not_overwrite_concurrent_write(gemini):
    """읽은 뒤 일일 배치 등이 파일을 바꾸면(generation 불일치) 그 일자를 올리지 않고 다른 실행의 결과를 남긴다."""
    store = FakeStore({D1: [ja_post(1), long_post(2)]})
    real_read = store.read_agg
    concurrent = bf.serialize_agg([ja_post(1), long_post(2), long_post(3)])

    def read_then_change(ymd):
        agg = real_read(ymd)
        store.put_agg(ymd, concurrent)
        return agg

    store.read_agg = read_then_change
    summary = sb.run_resummarize(store, [(D1, post_url(1))], execute=True)

    assert summary.conflict_dates == [D1] and summary.uploaded_dates == [] and summary.exit_code == 1
    assert store.agg_bytes(D1) == concurrent and store.backups == {}


def test_resummarize_with_real_store_uses_read_generation_and_keeps_existing_backup(gemini):
    """실제 SummaryBackfillStore 로: 읽은 generation 조건으로 올리고, 백업이 이미 있으면 새로 만들지 않는다."""
    original_bytes = bf.serialize_agg([ja_post(1), long_post(2)])
    agg_blob = MagicMock(generation=7)
    agg_blob.name = sb.SummaryBackfillStore.agg_name(D1)
    agg_blob.download_as_bytes.return_value = original_bytes
    existing_backup = MagicMock()
    upload_blob = MagicMock()
    bucket = make_bucket()
    bucket.get_blob.side_effect = lambda name: {sb.SummaryBackfillStore.agg_name(D1): agg_blob,
                                                sb.SummaryBackfillStore.backup_name(D1): existing_backup}.get(name)
    bucket.copy_blob.side_effect = PreconditionFailed("backup exists")
    bucket.blob.return_value = upload_blob
    store = sb.SummaryBackfillStore(bucket)

    summary = sb.run_resummarize(store, [(D1, post_url(1))], execute=True)

    assert summary.uploaded_dates == [D1] and summary.exit_code == 0
    agg_blob.download_as_bytes.assert_called_once_with(if_generation_match=7)
    assert bucket.copy_blob.call_count == 1
    assert bucket.copy_blob.call_args.kwargs == {
        "new_name": f"news_data_backup/summary_backfill/{D1}/summarized_posts_agg.json",
        "if_generation_match": 0, "if_source_generation_match": 7}
    existing_backup.assert_not_called()
    upload_blob.upload_from_string.assert_called_once()
    args, kwargs = upload_blob.upload_from_string.call_args
    assert kwargs == {"content_type": "application/json", "if_generation_match": 7}
    uploaded = json.loads(args[0])
    assert uploaded == [dict(ja_post(1), translated_text="생성값 1"), long_post(2)]
    # bucket.blob 은 백업 복사의 원본과 업로드 대상으로만 쓴다 (백업 경로에 직접 쓰지 않는다)
    assert [c.args for c in bucket.blob.call_args_list] == [(sb.SummaryBackfillStore.agg_name(D1),)] * 2


@pytest.mark.parametrize("kind", ["non_utf8", "directory"])
def test_main_resummarize_rejects_unreadable_targets_file(tmp_path, kind):
    if kind == "non_utf8":
        path = tmp_path / "targets.txt"
        path.write_bytes(b"\xff\xfe" + f"{D1} {post_url(1)}\n".encode())
    else:
        path = tmp_path / "targets_dir"
        path.mkdir()
    store = FakeStore({D1: [ja_post(1)]})
    with pytest.raises(SystemExit) as exc:
        sb.main(["resummarize", "--targets", str(path), "--execute"], store=store)
    assert exc.value.code == 2
    assert store.calls == []


# ==================================================================
# find_mixed_script 독립 검증 (tester): 구현자의 예가 아닌 사례와 무력화 시험에서 빠진 규칙
# ==================================================================

INDEP_EN_SRC = ("Samsung and Nvidia agreed. TSMC Arizona fab. Micron HBM4 yield is 70%. Jensen Huang said there is "
                "a shortage of power. Apple iPhone 17 Pro, A19, macOS, iOS, eSIM, pH 5. Nvidia's results.")
INDEP_JA_SRC = "ソニーとキオクシアの工場。東京エレクトロンの装置。工場が3交代で動く。"


@pytest.mark.parametrize("value, source, flagged", [
    ("삼성전자 파운드리는 엔비디ア와 협력", INDEP_EN_SRC, "ア"),
    ("엔비디ｱ 실적", INDEP_EN_SRC, "ｱ"),                                  # 반각 가타카나
    ("블룸バ그 통신", INDEP_EN_SRC, "バ"),                                 # 한글 사이에 낀 가나
    ("**엔비디ア**는 실적", INDEP_EN_SRC, "ア"),                           # 굵은 글씨 안
    ("• 키オクシア 공장", INDEP_JA_SRC, "オクシア"),                        # 글머리표 줄
    ("TSMC 애리조나 공장 マイクロン도", INDEP_EN_SRC, "マイクロン"),
    ("소니 ソニー 공장", INDEP_EN_SRC, "ソニー"),
    ("도쿄 東京エレクトロン 장비", INDEP_JA_SRC, "エレクトロン"),             # 원문에 있어도 조사 없이 남은 가나
    ("인텔은 반도체 補助금을 받았다", INDEP_EN_SRC, "補助"),
    ("엔비디아는 이를 確認했다", INDEP_EN_SRC, "確認"),
    ("반도체業계", INDEP_EN_SRC, "業"),
    ("#반도体 #HBM", INDEP_EN_SRC, "体"),
    ("젠슨 황은 블랙웰ell 칩", INDEP_EN_SRC, "ell"),
    ("데이터센터 전력 shortage가 심각", INDEP_JA_SRC, "shortage"),
    ("삼성ｅｌｅｃｔｒｏｎｉｃｓ", INDEP_EN_SRC, "ｅｌｅｃｔｒｏｎｉｃｓ"),     # 전각 로마자 소문자
    ("미디어텍은 칩을 출시했다고 ДИ밝혔다", INDEP_EN_SRC, "ДИ"),
    # 한글에 붙지 않고 따로 떨어진 다른 문자 체계 (원문에 없음)
    ("인도의 टाटा 그룹", INDEP_EN_SRC, "ट"),
    ("도쿄일렉 ตร 론의 장비", INDEP_EN_SRC, "ตร"),
    # 원문에 가나가 없으면 인용·괄호 안의 가나도 걸린다
    ("'マイクロン'이라는 이름", INDEP_EN_SRC, "マイクロン"),
    ("「はる」로 읽는다", INDEP_EN_SRC, "はる"),
    # 원문에 없는 한자어는 괄호 밖에 두면 걸린다 (원문에 있으면 통과: 아래 allows 테스트)
    ("工場(공장)이 3교대로 돌아간다", INDEP_EN_SRC, "工場"),
])
def test_find_mixed_script_independent_broken_cases(value, source, flagged):
    findings = sb.find_mixed_script(value, source)
    assert any(flagged in finding for finding in findings), (value, findings)


@pytest.mark.parametrize("value, source", [
    ("TSMC는 3nm 공정에서 수율 80%를 달성했다", INDEP_EN_SRC),
    ("삼성전자의 HBM3E 12단 제품, 10nm급 D램, 1c나노 공정", INDEP_EN_SRC),
    ("엔비디아 H100·B200 GPU를 공급, GB200 NVL72는", INDEP_EN_SRC),
    ("SK하이닉스는 1b nm DRAM", INDEP_EN_SRC),
    ("애플 iPhone 17 Pro의 A19 칩, macOS를 지원, iOS와 eSIM을, pH는 5", INDEP_EN_SRC),
    ("AMD의 MI300X는 192GB HBM3를 탑재, SoC를 설계, SoIC 패키징, CoWoS-L 증설", INDEP_EN_SRC),
    ("전력은 1.2kW, 대역폭은 2TB/s, 약 5mm 크기, kWh당 전력, ms 단위, Gbps급, 3dB 손실", INDEP_EN_SRC),
    ("수십억kWh, 2nm(나노미터) 1.4nm", INDEP_EN_SRC),
    ("엔비디아(NVIDIA)·TSMC(대만반도체제조)", INDEP_EN_SRC),
    ("日 정부가 라피더스에 보조금, 美·中 갈등", INDEP_EN_SRC),                # 한 글자 약칭
    ("반도체(半導體) 산업, 손정의(孫正義) 회장과 젠슨 황(Jensen Huang)", INDEP_EN_SRC),   # 한자·인명 병기
    ("🚀 엔비디아 실적 발표 📈 🇰🇷", INDEP_EN_SRC),                       # 이모지
    ("#반도체 #HBM #엔비디아 @nvidia $NVDA", INDEP_EN_SRC),                 # 해시태그·계정·티커
    ("• 첫째\n- 둘째\n* 셋째\n1. 넷째", INDEP_EN_SRC),                      # 글머리표
    ("**삼성전자**는 __HBM__을", INDEP_EN_SRC),                            # 굵은 글씨
    ("x86 아키텍처와 ARM64, 2배 vs 3배, e스포츠와 e북", INDEP_EN_SRC),
    ("응우옌(Nguyễn) 총리, Café, Großbritannien", INDEP_EN_SRC),            # 발음 구별 기호가 있는 로마자
    ("ㅇㅇ 그렇다ㅋㅋ ㆍ 가운뎃점", INDEP_EN_SRC),                           # 한글 자모
    ("갤럭시Ⅱ 50℃ 10㎚ 5m² 3×", INDEP_EN_SRC),                            # 글자가 아닌 기호
    ("“블랙웰”과 ‘루빈’, 구글은 'Gemini 3'를", INDEP_EN_SRC),
    ("오픈AI·스페이스X·챗GPT·비GAAP·하이NA·프리IPO", INDEP_EN_SRC),        # 한글 + 로마자 대문자
    ("10억 달러(약 1조 4,000억 원)", INDEP_EN_SRC),
    ("ソニー의 이미지센서", INDEP_JA_SRC),                                  # 원문에 있는 이름 + 조사
    ("工場(공장)이 3교대로 돌아간다", INDEP_JA_SRC),                         # 원문에 있는 한자어 (실제 저장된 값 443311)
    ("출처 https://ja.wikipedia.org/wiki/東京エレクトロン 참고", INDEP_EN_SRC),   # 링크 안의 가나·한자는 세지 않는다
    ("엔비디아ʼ 실적", INDEP_EN_SRC),                                       # 수정자 글자(U+02BC)는 글자로 세지 않는다
])
def test_find_mixed_script_independent_normal_notation(value, source):
    assert sb.find_mixed_script(value, source) == []


def test_check_only_fields_resummarized_compares_with_original_text():
    # 섞임 검사는 원래 항목의 원문(text)과 대조한다: 원문에 있는 이름 + 조사는 통과, 원문에 가나가 없으면 실패
    ja = ja_post(1, "情ポヨさんが引用したarxivの記事によると、工場が止まった。")
    en = agg_post(2, EN_LONG, translated_text="번역 2")
    original = [ja, en]
    assert sb.check_only_fields_resummarized(
        original, [dict(ja, translated_text="arxiv의 기사에 따르면 공장이 멈췄다"), en], {0}) == (True, None)
    for index, value, expected in ((1, "arxiv의 기사", "mixed_script"), (1, "情ポヨ가 인용한 기사", "mixed_script"),
                                   (0, "情ポヨ가 인용한 기사에 따르면 공장이 멈췄다", "japanese_leftover")):   # 원문이 일본어면 남은 일본어도 본다
        updated = list(original)
        updated[index] = dict(original[index], translated_text=value)
        ok, reason = sb.check_only_fields_resummarized(original, updated, {index})
        assert ok is False and "translated_text" in reason and expected in reason, reason


def test_resummarize_report_keeps_findings_of_last_attempt(gemini):
    # 시도마다 다르게 깨지면 보고서의 rejected·mixed_script 는 마지막 결과의 것
    values = {1: "블룸버グ에 따르면 메모리 가격이 오른다", 2: "삼성전자 파운드리는 엔비디ア와 협력", 3: MIXED_RESULT}

    def bad(n, prompt):
        gemini.bad_value = values[n]
        return True
    gemini.bad_when = bad
    store = FakeStore({D1: [ja_post(1)]})

    summary = sb.run_resummarize(store, [(D1, post_url(1))], execute=True)

    assert gemini.count == 3
    [failed] = summary.failed
    assert failed["reason"] == "mixed_script" and failed["rejected"] == {"translated_text": MIXED_RESULT}
    findings = failed["mixed_script"]["translated_text"]
    assert any("ตร" in f for f in findings) and not any("グ" in f or "ア" in f for f in findings)
    assert store.agg_posts(D1)[0]["translated_text"] == "日本語の訳"


# ==================================================================
# 작업 7: patch (사람이 검토한 수정 목록대로 깨진 부분만 바꾸기, Gemini 호출 없음)
# ==================================================================

import logging  # noqa: E402

BROKEN_TT = "도쿄일렉ตร론의 장비는 전자显미경으로 검사한다"
FIXED_TT = "도쿄일렉트론의 장비는 전자현미경으로 검사한다"
BROKEN_SUMMARY = "- 전자显미경 검사\n- 극저온 에처"
FIXED_SUMMARY = "- 전자현미경 검사\n- 극저온 에처"
PATCH_KEYS = ["ymd", "url", "field", "old", "new"]
GOOD_PATCH = {"ymd": D1, "url": post_url(1), "field": "translated_text", "old": "显", "new": "현"}


def patch_item(ymd, post_id, field, old, new, **extra):
    item = {"ymd": ymd, "url": post_url(post_id), "field": field, "old": old, "new": new}
    item.update(extra)
    return item


def fix_all(ymd, post_id):
    """broken_post 의 깨진 곳 세 군데를 고치는 수정 목록"""
    return [patch_item(ymd, post_id, "translated_text", "ตร", "트"),
            patch_item(ymd, post_id, "translated_text", "显", "현"),
            patch_item(ymd, post_id, "summary", "显", "현")]


def broken_post(post_id, **overrides):
    """단어 일부가 다른 문자로 깨진 기존 항목 (원문은 250자 이상 영어)"""
    fields = {"translated_text": BROKEN_TT, "title": "도쿄일렉트론 장비", "summary": BROKEN_SUMMARY}
    fields.update(overrides)
    return agg_post(post_id, EN_LONG, **fields)


def write_patches(tmp_path, items, name="patches.json"):
    path = tmp_path / name
    path.write_text(items if isinstance(items, str) else json.dumps(items, ensure_ascii=False), encoding="utf-8")
    return str(path)


# ------------------------------------------------------------------ 수정 목록 읽기

def test_parse_patches_keeps_required_keys_in_file_order():
    items = [patch_item(D1, 1, "translated_text", "显", "현", source="mixed_script_more.txt", note="메모", confidence=0.9),
             patch_item(D1, 2, "summary", " 군더더기", ""),                       # 지우는 수정
             patch_item(D2, 1, "title", "a\nb", "c\n"),
             # 완전히 같지 않은 항목(new 만 다름)은 인자 오류가 아니다 (적용할 때 구간 겹침으로 거부)
             patch_item(D1, 1, "translated_text", "显", "헌")]
    patches = sb.parse_patches(items)
    assert patches == [{key: item[key] for key in PATCH_KEYS} for item in items]
    assert all(list(patch) == PATCH_KEYS for patch in patches)


@pytest.mark.parametrize("items", [
    {"patches": [GOOD_PATCH]},                                          # 목록이 아님
    GOOD_PATCH,
    [],                                                                 # 빈 목록
    [GOOD_PATCH, "문자열"],                                              # 항목이 객체가 아님
    [{key: value for key, value in GOOD_PATCH.items() if key != "new"}],  # 필수 키 없음
    [{key: value for key, value in GOOD_PATCH.items() if key != "old"}],
    [dict(GOOD_PATCH, ymd=20260101)],                                   # 문자열이 아님
    [dict(GOOD_PATCH, new=None)],
    [dict(GOOD_PATCH, old=["显"])],
    [dict(GOOD_PATCH, ymd="")],                                         # 빈 문자열 (new 만 허용)
    [dict(GOOD_PATCH, url="")],
    [dict(GOOD_PATCH, field="")],
    [dict(GOOD_PATCH, old="")],
    [dict(GOOD_PATCH, ymd="2026-01-01")],                               # 잘못된 일자
    [dict(GOOD_PATCH, ymd="20260230")],
    [dict(GOOD_PATCH, ymd="2026010")],
    [dict(GOOD_PATCH, url="x.com/user/status/1")],                      # http(s):// 가 아님
    [dict(GOOD_PATCH, field="text")],                                   # 요약 필드가 아님
    [dict(GOOD_PATCH, field="url")],
    [dict(GOOD_PATCH, new="显")],                                       # old == new
    [GOOD_PATCH, dict(GOOD_PATCH, note="메모만 다름")],                   # 완전히 같은 항목 (무시하는 키 제외)
])
def test_parse_patches_rejects_bad_format(items):
    with pytest.raises(ValueError):
        sb.parse_patches(items)


def test_parse_patches_error_names_item_number():
    with pytest.raises(ValueError, match="2번째"):
        sb.parse_patches([GOOD_PATCH, dict(GOOD_PATCH, field="text")])
    with pytest.raises(ValueError, match="1번째.*3번째|3번째.*1번째"):
        sb.parse_patches([GOOD_PATCH, dict(GOOD_PATCH, new="헌"), GOOD_PATCH])


def test_read_patches_file(tmp_path):
    path = write_patches(tmp_path, [dict(GOOD_PATCH, note="무시")])
    assert sb.read_patches_file(path) == [GOOD_PATCH]
    with pytest.raises(OSError):
        sb.read_patches_file(str(tmp_path / "missing.json"))
    with pytest.raises(ValueError):
        sb.read_patches_file(write_patches(tmp_path, "[{", name="broken.json"))
    non_utf8 = tmp_path / "non_utf8.json"
    non_utf8.write_bytes(b"\xff\xfe" + json.dumps([GOOD_PATCH], ensure_ascii=False).encode("utf-8"))
    with pytest.raises(ValueError):
        sb.read_patches_file(str(non_utf8))


# ------------------------------------------------------------------ 적용 규칙

def test_patch_applies_several_patches_in_one_post_in_place(gemini):
    # 키 순서가 일일 배치와 다른 항목도 키 순서를 그대로 둔다
    odd_order = {"url": post_url(1), "translated_text": BROKEN_TT, "id": "1", "text": EN_LONG,
                 "title": "도쿄일렉ตร론 장비", "created_at": "2026-01-01T01:00:00.000Z", "summary": BROKEN_SUMMARY,
                 "image_urls": ["https://pbs.twimg.com/media/A?format=jpg&name=large"], "extra": {"k": [1, 2]}}
    store = FakeStore({D1: [odd_order, broken_post(2), long_post(3)], D2: [broken_post(4)]})
    original = store.agg_posts(D1)
    original_bytes = store.agg_bytes(D1)
    d2_bytes = store.agg_bytes(D2)
    patches = [patch_item(D1, 1, "summary", "显", "현"),
               patch_item(D1, 1, "translated_text", "ตร", "트"),
               patch_item(D1, 1, "title", "ตร", "트"),
               patch_item(D1, 1, "translated_text", "显", "현")]

    summary = sb.run_patch(store, sb.parse_patches(patches), execute=True)

    assert summary.exit_code == 0 and summary.failed == [] and summary.stop_reason is None
    assert summary.uploaded_dates == [D1]
    posts = store.agg_posts(D1)
    assert posts[0] == dict(original[0], translated_text=FIXED_TT, title="도쿄일렉트론 장비", summary=FIXED_SUMMARY)
    assert list(posts[0]) == list(original[0])
    assert posts[1:] == original[1:]
    assert store.backups[D1] == original_bytes
    assert store.agg_bytes(D2) == d2_bytes and D2 not in store.backups
    assert gemini.count == 0 and summary.gemini_calls == 0
    # 실행 보고서용: 바꾼 필드와 이전 값·새 값 (resummarize 의 changed 와 같은 old/new 형식)
    assert summary.changed == [{
        "date": D1, "url": post_url(1), "fields": ["translated_text", "title", "summary"],
        "old": {"translated_text": BROKEN_TT, "title": "도쿄일렉ตร론 장비", "summary": BROKEN_SUMMARY},
        "new": {"translated_text": FIXED_TT, "title": "도쿄일렉트론 장비", "summary": FIXED_SUMMARY}}]
    row = summary.dates[D1]
    assert row["targets"] == 1 and row["patches"] == 4 and row["found"] == 1 and row["to_change"] == 1
    assert row["failed"] == 0 and row["already_applied"] == 0 and row["result"] == "uploaded"


def test_patch_post_with_one_unmatched_patch_is_left_unchanged_and_other_posts_apply():
    store = FakeStore({D1: [broken_post(1), broken_post(2)]})
    original = store.agg_posts(D1)
    patches = [patch_item(D1, 1, "translated_text", "ตร", "트"),
               patch_item(D1, 1, "translated_text", "없는 문구", "다른 문구"),
               patch_item(D1, 1, "summary", "显", "현")] + fix_all(D1, 2)

    summary = sb.run_patch(store, patches, execute=True)

    posts = store.agg_posts(D1)
    assert posts[0] == original[0]                                        # 한 글의 수정은 전부 적용하거나 전부 안 함
    assert posts[1] == dict(original[1], translated_text=FIXED_TT, summary=FIXED_SUMMARY)
    assert summary.uploaded_dates == [D1] and summary.exit_code == 1
    assert [item["url"] for item in summary.changed] == [post_url(2)]
    [failed] = summary.failed
    assert failed["date"] == D1 and failed["url"] == post_url(1) and failed["reason"] == "old_not_found"
    assert [p["result"] for p in failed["patches"]] == ["ok", "old_not_found", "ok"]
    assert failed["patches"][1]["old"] == "없는 문구"
    assert failed["old"] == sb.summary_values(original[0])
    assert summary.dates[D1]["failed"] == 1 and summary.dates[D1]["to_change"] == 1


def test_patch_old_appearing_more_than_once_fails():
    store = FakeStore({D1: [broken_post(1, summary="- 전자显미경 검사\n- 전자显미경 판독"),
                            broken_post(2, title="웃음 ㅋㅋㅋ")]})
    before = store.agg_bytes(D1)
    patches = [patch_item(D1, 1, "summary", "显", "현"),
               patch_item(D1, 2, "title", "ㅋㅋ", "ㅎㅎ")]                  # 겹쳐 나오는 것도 여러 번으로 센다

    summary = sb.run_patch(store, patches, execute=True)

    assert [(item["url"], item["reason"]) for item in summary.failed] == [(post_url(1), "old_multiple"),
                                                                           (post_url(2), "old_multiple")]
    assert store.agg_bytes(D1) == before and store.ops("upload_agg") == []
    assert summary.dates[D1]["result"] == "no_change" and summary.exit_code == 1


def test_patch_overlapping_patches_in_same_field_fail():
    store = FakeStore({D1: [broken_post(1), broken_post(2), broken_post(3)]})
    original = store.agg_posts(D1)
    patches = [
        # 1번: "일렉ตร" 와 "ตร론" 의 구간이 겹침
        patch_item(D1, 1, "translated_text", "일렉ตร", "일렉트"),
        patch_item(D1, 1, "translated_text", "ตร론", "트론"),
        # 2번: 같은 old 를 다르게 바꾸는 두 수정
        patch_item(D1, 2, "translated_text", "ตร", "트"),
        patch_item(D1, 2, "translated_text", "ตร", "뜨"),
        # 3번: 맞닿은 구간("도쿄일렉" 끝 = "ตร" 시작)은 겹치지 않는다
        patch_item(D1, 3, "translated_text", "도쿄일렉", "도쿄 일렉"),
        patch_item(D1, 3, "translated_text", "ตร", "트"),
        patch_item(D1, 3, "translated_text", "显", "현"),
        patch_item(D1, 3, "summary", "显", "현"),
    ]

    summary = sb.run_patch(store, patches, execute=True)

    failed = {item["url"]: item for item in summary.failed}
    assert set(failed) == {post_url(1), post_url(2)}
    assert failed[post_url(1)]["reason"] == "overlap" and failed[post_url(2)]["reason"] == "overlap"
    assert [p["result"] for p in failed[post_url(2)]["patches"]] == ["overlap", "overlap"]
    posts = store.agg_posts(D1)
    assert posts[0] == original[0] and posts[1] == original[1]
    assert posts[2]["translated_text"] == "도쿄 일렉트론의 장비는 전자현미경으로 검사한다"


def test_patch_positions_are_found_in_original_value():
    store = FakeStore({D1: [broken_post(1), broken_post(2)]})
    patches = [
        # 1번: 뒤 수정의 old("검사")가 앞 수정의 new 안에 생겨도 원래 값의 위치만 바꾼다
        patch_item(D1, 1, "translated_text", "장비는", "검사 장비는"),
        patch_item(D1, 1, "translated_text", "검사", "점검"),
        patch_item(D1, 1, "translated_text", "ตร", "트"),
        patch_item(D1, 1, "translated_text", "显", "현"),
        patch_item(D1, 1, "summary", "显", "현"),
        # 2번: 앞 수정의 결과에만 있는 문구는 찾지 않는다 (차례로 적용하면 맞았을 수정)
        patch_item(D1, 2, "translated_text", "ตร", "트"),
        patch_item(D1, 2, "translated_text", "트론의", "트론이"),
    ]

    summary = sb.run_patch(store, patches, execute=True)

    posts = store.agg_posts(D1)
    assert posts[0]["translated_text"] == "도쿄일렉트론의 검사 장비는 전자현미경으로 점검한다"
    assert [(item["url"], item["reason"]) for item in summary.failed] == [(post_url(2), "old_not_found")]
    assert posts[1]["translated_text"] == BROKEN_TT


def test_patch_empty_new_deletes_phrase():
    store = FakeStore({D1: [broken_post(1, translated_text=FIXED_TT, summary="- 전자현미경 검사显\n- 극저온 에처")]})

    summary = sb.run_patch(store, [patch_item(D1, 1, "summary", "显", "")], execute=True)

    assert summary.exit_code == 0 and summary.uploaded_dates == [D1]
    assert store.agg_posts(D1)[0]["summary"] == FIXED_SUMMARY


def test_patch_replaces_whole_field():
    store = FakeStore({D1: [broken_post(1, translated_text=FIXED_TT, summary=FIXED_SUMMARY, title="도쿄일렉ตร론")]})

    summary = sb.run_patch(store, [patch_item(D1, 1, "title", "도쿄일렉ตร론", "도쿄일렉트론의 극저온 에처")],
                           execute=True)

    assert summary.exit_code == 0
    assert store.agg_posts(D1)[0]["title"] == "도쿄일렉트론의 극저온 에처"


def test_patch_old_and_new_with_newlines():
    store = FakeStore({D1: [broken_post(1, translated_text=FIXED_TT)]})
    patch = patch_item(D1, 1, "summary", "显미경 검사\n- 극저온", "현미경 검사\n\n- 극저온")

    summary = sb.run_patch(store, [patch], execute=True)

    assert summary.exit_code == 0
    assert store.agg_posts(D1)[0]["summary"] == "- 전자현미경 검사\n\n- 극저온 에처"


def test_patch_rerun_marks_already_applied_without_writing():
    store = FakeStore({D1: [broken_post(1), long_post(2)]})
    patches = fix_all(D1, 1)
    first = sb.run_patch(store, patches, execute=True)
    after_first = store.agg_bytes(D1)

    second = sb.run_patch(store, patches, execute=True)

    assert first.uploaded_dates == [D1]
    assert second.exit_code == 0 and second.failed == [] and second.changed == [] and second.uploaded_dates == []
    assert second.already_applied == [{"date": D1, "url": post_url(1), "fields": ["translated_text", "summary"]}]
    assert second.dates[D1]["already_applied"] == 1 and second.dates[D1]["result"] == "no_change"
    assert store.agg_bytes(D1) == after_first
    assert len(store.ops("upload_agg")) == 1 and len(store.ops("backup_agg")) == 1


def test_patch_rerun_that_cannot_be_told_apart_fails_without_writing():
    store = FakeStore({D1: [
        broken_post(1, translated_text=FIXED_TT, summary="- 전자현미경 검사显\n- 극저온 에처"),
        broken_post(2, translated_text=FIXED_TT, summary=FIXED_SUMMARY, title="도쿄일렉ตร론 장비"),
        broken_post(3),
    ]})
    first_patches = [
        patch_item(D1, 1, "summary", "显", ""),                       # 지우는 수정: 지운 뒤에는 흔적이 없다
        patch_item(D1, 2, "title", "ตร", "트"),
        patch_item(D1, 2, "title", "장비", "극저온 장비"),              # new 안에 old 가 들어 있음
        patch_item(D1, 3, "translated_text", "ตร", "트"),
    ]
    # 3번은 처음에 ตร 만 고쳐도 다른 깨진 곳이 남아 결과 검사에 걸리므로, 첫 실행은 1·2번만 확인한다
    first = sb.run_patch(store, first_patches, execute=True)
    assert [item["url"] for item in first.changed] == [post_url(1), post_url(2)]
    assert store.agg_posts(D1)[1]["title"] == "도쿄일렉트론 극저온 장비"
    partly_fixed = dict(broken_post(3), translated_text=BROKEN_TT.replace("ตร", "트"))
    store.put_agg(D1, bf.serialize_agg(store.agg_posts(D1)[:2] + [partly_fixed]))
    before = store.agg_bytes(D1)

    second_patches = first_patches + [patch_item(D1, 3, "translated_text", "显", "현"),
                                      patch_item(D1, 3, "summary", "显", "현")]
    second = sb.run_patch(store, second_patches, execute=True)

    reasons = {item["url"]: item["reason"] for item in second.failed}
    assert reasons == {post_url(1): "old_not_found",            # new 가 빈 문자열이라 이미 적용됐는지 알 수 없음
                       post_url(2): "ambiguous_applied",        # old 가 new 안에서 다시 나옴
                       post_url(3): "old_not_found"}            # 일부만 적용된 글
    assert [p["result"] for p in {i["url"]: i for i in second.failed}[post_url(3)]["patches"]] == [
        "old_not_found", "ok", "ok"]
    assert second.already_applied == [] and second.exit_code == 1
    assert store.agg_bytes(D1) == before                          # "극저온 극저온 장비" 처럼 두 번 바꾸지 않는다


def test_patch_unresolved_targets_are_failed_and_excluded_dates_are_not_read():
    today = dt.datetime.now(dt.timezone.utc).date()
    yesterday, today_ymd = [(today - dt.timedelta(days=d)).strftime("%Y%m%d") for d in (1, 0)]
    store = FakeStore({
        D1: [broken_post(1), broken_post(2), broken_post(2), agg_post(3, JA_SHORT, translated_text="번역显"),
             long_post(4, translated_text=None)],
        yesterday: [broken_post(10)],
        today_ymd: [broken_post(11)],
    })
    store.put_agg(D3, b"{broken")
    before = {ymd: store.agg_bytes(ymd) for ymd in (yesterday, today_ymd)}
    patches = (fix_all(D1, 1) + fix_all(D1, 2)
               + [patch_item(D1, 3, "title", "显", "현"),                 # 필드 없음
                  patch_item(D1, 4, "translated_text", "显", "현"),       # 값이 문자열이 아님
                  patch_item(D1, 99, "title", "显", "현"),
                  patch_item(D2, 20, "title", "显", "현"),
                  patch_item(D3, 30, "title", "显", "현")]
               + fix_all(yesterday, 10) + fix_all(today_ymd, 11))

    summary = sb.run_patch(store, patches, execute=True)

    assert store.agg_posts(D1)[0]["translated_text"] == FIXED_TT and summary.uploaded_dates == [D1]
    reasons = {(item["date"], item["url"]): item["reason"] for item in summary.failed}
    assert reasons == {
        (D1, post_url(2)): "duplicate_url",
        (D1, post_url(3)): "no_field",
        (D1, post_url(4)): "no_field",
        (D1, post_url(99)): "not_found",
        (D2, post_url(20)): "no_agg_file",
        (D3, post_url(30)): "bad_agg_file",
        (yesterday, post_url(10)): "excluded_date",
        (today_ymd, post_url(11)): "excluded_date",
    }
    assert store.ops("read_agg", yesterday) == [] and store.ops("read_agg", today_ymd) == []
    assert {ymd: store.agg_bytes(ymd) for ymd in (yesterday, today_ymd)} == before
    assert [item["date"] for item in summary.bad_files] == [D3]
    assert summary.dates[D1]["unresolved"] == 2 and summary.dates[D1]["found"] == 3
    assert summary.dates[yesterday]["result"] == "excluded" and summary.exit_code == 1


def test_patch_result_that_fails_checks_is_not_written():
    store = FakeStore({D1: [
        broken_post(1),                                                   # 다른 깨진 곳(显)이 남음
        long_post(2, title="도쿄일렉ตร론"),                                # 결과가 한국어가 아님
        long_post(3, title="도쿄일렉ตร론"),                                # 결과가 빈 값
        long_post(4, title="도쿄일렉ตร론"),                                # 결과가 API 실패 문구
        long_post(5, translated_text="전자显미경", summary="블룸버グ에 따르면"),  # 수정하지 않는 필드는 검사하지 않음
    ]})
    original = store.agg_posts(D1)
    patches = [patch_item(D1, 1, "translated_text", "ตร", "트"),
               patch_item(D1, 2, "title", "도쿄일렉ตร론", "Tokyo Electron"),
               patch_item(D1, 3, "title", "도쿄일렉ตร론", ""),
               patch_item(D1, 4, "title", "도쿄일렉ตร론", API_ERR),
               patch_item(D1, 5, "translated_text", "显", "현")]

    summary = sb.run_patch(store, patches, execute=True)

    failed = {item["url"]: item for item in summary.failed}
    assert {url: item["reason"] for url, item in failed.items()} == {
        post_url(n): "check_failed" for n in (1, 2, 3, 4)}
    assert failed[post_url(1)]["rejected"] == {"translated_text": BROKEN_TT.replace("ตร", "트")}
    assert "显" in failed[post_url(1)]["detail"]
    assert failed[post_url(2)]["rejected"] == {"title": "Tokyo Electron"}
    posts = store.agg_posts(D1)
    assert posts[:4] == original[:4]
    assert posts[4] == dict(original[4], translated_text="전자현미경")
    assert summary.uploaded_dates == [D1] and summary.exit_code == 1


def test_patch_upload_bytes_differ_only_in_target_field_lines():
    """올린 바이트를 원본 바이트와 줄 단위로 비교한다 (구현의 검사 함수를 쓰지 않는 판정)."""
    import difflib
    tricky = {"url": post_url(1), "id": "1", "created_at": "2026-01-01T01:00:00.000Z",
              "text": 'EN "quote" \\ back\nslash 😀 $NVDA ' * 10, "image_urls": ["https://a/b?x=1&y=2"],
              "translated_text": "번역 1", "title": "제목 \"1\"", "summary": "- 요약\n- 둘", "score": 1.5,
              "count": 3, "flag": True, "none": None, "nested": {"k": [1, {"z": "ㅋ"}]}}
    original = [tricky, broken_post(2), dict(tricky, url=post_url(3)), broken_post(4), agg_post(5, TINY)]
    original_bytes = json.dumps(original, ensure_ascii=False, indent=4).encode("utf-8")
    store = FakeStore()
    store.put_agg(D1, original_bytes)

    summary = sb.run_patch(store, fix_all(D1, 2) + fix_all(D1, 4), execute=True)

    assert summary.uploaded_dates == [D1] and summary.exit_code == 0
    old_lines, new_lines = original_bytes.decode().split("\n"), store.agg_bytes(D1).decode().split("\n")
    changed = []
    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, old_lines, new_lines, autojunk=False).get_opcodes():
        if tag == "equal":
            continue
        assert tag == "replace" and i2 - i1 == j2 - j1, (tag, i1, i2, j1, j2)
        changed.extend(zip(old_lines[i1:i2], new_lines[j1:j2]))
    # 글마다 translated_text 1줄 + summary 1줄만 바뀌고, 각 줄의 키는 그대로
    assert len(changed) == 4
    for old_line, new_line in changed:
        old_key = re.match(r'^        "(translated_text|summary)": ', old_line)
        new_key = re.match(r'^        "(translated_text|summary)": ', new_line)
        assert old_key and new_key and old_key.group(1) == new_key.group(1), (old_line, new_line)
        assert "显" in old_line and "显" not in new_line and "현" in new_line


def test_patch_keeps_existing_backup():
    store = FakeStore({D1: [broken_post(1)]})
    store.backups[D1] = b"earlier original"

    summary = sb.run_patch(store, fix_all(D1, 1), execute=True)

    assert summary.uploaded_dates == [D1]
    assert store.backups[D1] == b"earlier original"
    assert len(store.ops("backup_agg", D1)) == 1 and len(store.ops("upload_agg", D1)) == 1


def test_patch_after_fix_korean_keeps_first_backup():
    store = FakeStore({D1: [agg_post(1, KO, translated_text="이미 한국어입니다."), broken_post(2)]})
    original_bytes = store.agg_bytes(D1)

    sb.run_fix_korean(store, [D1], execute=True)
    summary = sb.run_patch(store, fix_all(D1, 2), execute=True)

    assert summary.uploaded_dates == [D1] and store.backups[D1] == original_bytes
    posts = store.agg_posts(D1)
    assert posts[0]["translated_text"] == "" and posts[1]["translated_text"] == FIXED_TT


def test_patch_does_not_overwrite_concurrent_write():
    """읽은 뒤 다른 실행이 파일을 바꾸면(generation 불일치) 그 일자를 올리지 않고 다른 실행의 결과를 남긴다."""
    store = FakeStore({D1: [broken_post(1), long_post(2)]})
    real_read = store.read_agg
    concurrent = bf.serialize_agg([broken_post(1), long_post(2), long_post(3)])

    def read_then_change(ymd):
        agg = real_read(ymd)
        store.put_agg(ymd, concurrent)
        return agg

    store.read_agg = read_then_change
    summary = sb.run_patch(store, fix_all(D1, 1), execute=True)

    assert summary.conflict_dates == [D1] and summary.uploaded_dates == [] and summary.exit_code == 1
    assert summary.changed == [] and summary.dates[D1]["result"] == "conflict"
    assert store.agg_bytes(D1) == concurrent and store.backups == {}


def test_patch_upload_conflict_skips_date_and_continues():
    store = FakeStore({D1: [broken_post(1)], D2: [broken_post(2)]})
    store.conflict_dates.add(D1)
    d1_before = store.agg_bytes(D1)

    summary = sb.run_patch(store, fix_all(D1, 1) + fix_all(D2, 2), execute=True)

    assert summary.conflict_dates == [D1] and summary.uploaded_dates == [D2]
    assert store.agg_bytes(D1) == d1_before
    assert [item["url"] for item in summary.changed] == [post_url(2)]
    assert summary.exit_code == 1


def test_patch_does_not_upload_when_date_level_check_fails(monkeypatch):
    store = FakeStore({D1: [broken_post(1), long_post(2)]})
    before = store.agg_bytes(D1)
    monkeypatch.setattr(sb, "check_only_patches_applied", lambda original, updated, changed: (False, "test"))

    summary = sb.run_patch(store, fix_all(D1, 1), execute=True)

    assert summary.verify_failed_dates == [D1] and summary.uploaded_dates == []
    assert summary.changed == [] and summary.exit_code == 1
    assert store.agg_bytes(D1) == before and store.backups == {} and store.ops("upload_agg") == []


def test_check_only_patches_applied_rejects_other_changes():
    post, other = broken_post(1), long_post(2)
    original = [post, other]
    patches = fix_all(D1, 1)
    good = dict(post, translated_text=FIXED_TT, summary=FIXED_SUMMARY)
    assert sb.check_only_patches_applied(original, [good, other], {0: patches}) == (True, None)

    def rejected(updated, changed=None):
        ok, reason = sb.check_only_patches_applied(original, updated, {0: patches} if changed is None else changed)
        return ok is False and bool(reason)

    # 수정 목록을 적용한 값과 다름 (더 바꿈 / 덜 바꿈 / 지정하지 않은 필드를 바꿈)
    assert rejected([dict(good, translated_text=FIXED_TT + "."), other])
    assert rejected([dict(good, summary=BROKEN_SUMMARY), other])
    assert rejected([dict(good, title="다른 제목"), other])
    # 요약 필드가 아닌 값 변경, 키 순서 변경, 키 추가
    assert rejected([dict(good, text="다른 원문"), other])
    assert rejected([{key: good[key] for key in reversed(list(good))}, other])
    assert rejected([dict(good, extra=1), other])
    # 지정하지 않은 글 변경, 항목 추가·삭제·순서 변경
    assert rejected([good, dict(other, title="다른 제목")])
    assert rejected([good, other, long_post(3)])
    assert rejected([good])
    assert rejected([other, good], {1: patches})
    # 수정 목록이 맞지 않는 글 (old 없음), 결과 검사에 걸리는 글, url 이 겹치는 글
    assert rejected([dict(good), other], {0: [patch_item(D1, 1, "title", "없는 문구", "x")]})
    assert rejected([dict(post, translated_text=BROKEN_TT.replace("ตร", "트")), other],
                    {0: [patch_item(D1, 1, "translated_text", "ตร", "트")]})
    dup = [post, dict(post, title="같은 url")]
    ok, _ = sb.check_only_patches_applied(dup, [good, dup[1]], {0: patches})
    assert ok is False


def test_patch_context_shows_surrounding_text():
    assert sb.patch_context("0123456789", 4, 6, "X", width=2) == ("…23⟦45⟧67…", "…23⟦X⟧67…")
    assert sb.patch_context("0123", 0, 4, "", width=2) == ("⟦0123⟧", "⟦⟧")
    assert sb.patch_context("가\n나", 1, 2, " ", width=5) == ("가⟦\\n⟧나", "가⟦ ⟧나")


# ------------------------------------------------------------------ 미리보기·중단·CLI

def test_patch_preview_writes_nothing_and_shows_changes_with_context(gemini, caplog):
    caplog.set_level(logging.INFO)
    store = FakeStore({D1: [broken_post(1), broken_post(2)], D2: [broken_post(3)]})
    before = {ymd: store.agg_bytes(ymd) for ymd in (D1, D2)}
    patches = fix_all(D1, 1) + [patch_item(D1, 2, "translated_text", "없는 문구", "x")] + fix_all(D2, 3)

    summary = sb.run_patch(store, patches, execute=False)

    assert gemini.count == 0 and summary.gemini_calls == 0
    assert store.backups == {} and store.ops("upload_agg") == [] and store.ops("backup_agg") == []
    assert {ymd: store.agg_bytes(ymd) for ymd in (D1, D2)} == before
    assert summary.changed == [] and summary.uploaded_dates == []
    assert [(item["url"], item["reason"]) for item in summary.failed] == [(post_url(2), "old_not_found")]
    assert summary.exit_code == 1
    assert [item["url"] for item in summary.planned] == [post_url(1), post_url(3)]
    assert summary.planned[0]["new"]["translated_text"] == FIXED_TT
    assert summary.dates[D1]["result"] == "preview" and summary.dates[D2]["result"] == "preview"
    # 수정 전후를 앞뒤 문맥과 함께 보여 주고, 실패할 항목과 사유도 보여 준다
    assert "도쿄일렉⟦ตร⟧론의" in caplog.text and "도쿄일렉⟦트⟧론의" in caplog.text
    assert "old_not_found" in caplog.text and post_url(2) in caplog.text


def test_patch_preview_without_failures_returns_0(gemini):
    store = FakeStore({D1: [broken_post(1)]})
    summary = sb.run_patch(store, fix_all(D1, 1), execute=False)
    assert summary.exit_code == 0 and summary.failed == [] and gemini.count == 0
    assert store.ops("upload_agg") == []


def test_patch_signal_stops_before_next_date():
    store = FakeStore({D1: [broken_post(1)], D2: [broken_post(2)]})

    summary = sb.run_patch(store, fix_all(D1, 1) + fix_all(D2, 2), execute=True,
                           stop_requested=lambda: len(store.ops("upload_agg")) >= 1)

    assert summary.stop_reason == "signal" and summary.exit_code == 1
    assert summary.uploaded_dates == [D1] and store.ops("read_agg", D2) == []
    assert summary.pending == [{"date": D2, "url": post_url(2)}]


def test_main_patch_preview_and_report(tmp_path, gemini):
    ymd = old_ymd()
    store = FakeStore({ymd: [broken_post(1), broken_post(2)]})
    before = store.agg_bytes(ymd)
    items = [dict(p, source="mixed_script_more.txt", note="검토함") for p in fix_all(ymd, 1)]
    items.append(patch_item(ymd, 2, "title", "없는 문구", "x"))
    path = write_patches(tmp_path, items)

    assert sb.main(["patch", "--patches", path], store=store) == 1

    assert gemini.count == 0 and store.backups == {} and store.agg_bytes(ymd) == before
    _, reports = read_reports(Path(sb.LOCAL_WORK_DIR), "patch")
    report = reports[0]
    assert report["command"] == "patch" and report["execute"] is False
    assert report["patches_file"] == path and report["patch_count"] == 4
    assert report["start_ymd"] is None and report["usernames"] is None
    assert [item["url"] for item in report["planned"]] == [post_url(1)]
    assert [(item["url"], item["reason"]) for item in report["failed"]] == [(post_url(2), "old_not_found")]
    assert report["changed"] == [] and report["gemini_calls"] == 0 and report["exit_code"] == 1


def test_main_patch_execute_report_has_old_and_new_and_rerun_returns_0(tmp_path):
    ymd = old_ymd()
    store = FakeStore({ymd: [broken_post(1), long_post(2)]})
    path = write_patches(tmp_path, fix_all(ymd, 1))

    assert sb.main(["patch", "--patches", path, "--execute"], store=store) == 0

    _, reports = read_reports(Path(sb.LOCAL_WORK_DIR), "patch")
    assert reports[0]["changed"] == [{
        "date": ymd, "url": post_url(1), "fields": ["translated_text", "summary"],
        "old": {"translated_text": BROKEN_TT, "title": "도쿄일렉트론 장비", "summary": BROKEN_SUMMARY},
        "new": {"translated_text": FIXED_TT, "title": "도쿄일렉트론 장비", "summary": FIXED_SUMMARY}}]
    assert reports[0]["uploaded_dates"] == [ymd] and reports[0]["already_applied"] == []

    # 같은 파일로 다시 실행하면 이미 적용된 글로 남기고 쓰지 않는다
    for report_path in (Path(sb.LOCAL_WORK_DIR) / "reports").glob("*_patch.json"):
        report_path.unlink()
    assert sb.main(["patch", "--patches", path, "--execute"], store=store) == 0
    _, reports = read_reports(Path(sb.LOCAL_WORK_DIR), "patch")
    assert reports[0]["changed"] == [] and reports[0]["uploaded_dates"] == []
    assert reports[0]["already_applied"] == [{"date": ymd, "url": post_url(1),
                                              "fields": ["translated_text", "summary"]}]
    assert len(store.ops("upload_agg")) == 1


def test_main_patch_signal_stops_and_restores_handlers(tmp_path):
    before = {sig: signal.getsignal(sig) for sig in (signal.SIGINT, signal.SIGTERM)}
    d1, d2 = old_ymd(11), old_ymd(10)
    store = FakeStore({d1: [broken_post(1)], d2: [broken_post(2)]})
    real_read = store.read_agg

    def read_and_signal(ymd):
        assert signal.getsignal(signal.SIGTERM) is not before[signal.SIGTERM]
        if ymd == d1:
            signal.raise_signal(signal.SIGTERM)
        return real_read(ymd)

    store.read_agg = read_and_signal
    path = write_patches(tmp_path, fix_all(d1, 1) + fix_all(d2, 2))

    assert sb.main(["patch", "--patches", path, "--execute"], store=store) == 1

    assert store.agg_posts(d1)[0]["translated_text"] == FIXED_TT          # 읽던 일자는 반영
    assert store.ops("read_agg", d2) == [] and store.agg_posts(d2)[0]["translated_text"] == BROKEN_TT
    assert {sig: signal.getsignal(sig) for sig in (signal.SIGINT, signal.SIGTERM)} == before
    _, reports = read_reports(Path(sb.LOCAL_WORK_DIR), "patch")
    assert reports[0]["stop_reason"] == "signal" and reports[0]["pending"] == [{"date": d2, "url": post_url(2)}]


@pytest.mark.parametrize("content", [
    "",
    "[]",
    "[{",
    json.dumps(GOOD_PATCH),
    json.dumps([dict(GOOD_PATCH, field="text")]),
    json.dumps([GOOD_PATCH, GOOD_PATCH]),
    json.dumps([dict(GOOD_PATCH, new="显")]),
    json.dumps([dict(GOOD_PATCH, ymd="20260230")]),
])
def test_main_patch_rejects_bad_patches_file(tmp_path, content):
    path = write_patches(tmp_path, content)
    store = FakeStore({D1: [broken_post(1)]})
    with pytest.raises(SystemExit) as exc:
        sb.main(["patch", "--patches", path, "--execute"], store=store)
    assert exc.value.code == 2
    assert store.calls == []


@pytest.mark.parametrize("extra", [
    [],                                                       # --patches 없음
    ["--patches", "MISSING"],                                 # 파일 없음
    ["--patches", "DIR"],                                     # 폴더
    ["--patches", "NON_UTF8"],                                # UTF-8 이 아님
    ["--patches", "PATCHES", "--start-ymd", D1],              # 일자는 수정 목록에서 정해진다
    ["--patches", "PATCHES", "--targets", "PATCHES"],
    ["--patches", "PATCHES", "--usernames", KAKA],
])
def test_main_patch_rejects_bad_arguments(tmp_path, extra):
    patches = write_patches(tmp_path, [GOOD_PATCH])
    (tmp_path / "dir").mkdir()
    non_utf8 = tmp_path / "non_utf8.json"
    non_utf8.write_bytes(b"\xff\xfe" + json.dumps([GOOD_PATCH], ensure_ascii=False).encode("utf-8"))
    names = {"PATCHES": patches, "MISSING": str(tmp_path / "missing.json"), "DIR": str(tmp_path / "dir"),
             "NON_UTF8": str(non_utf8)}
    store = FakeStore({D1: [broken_post(1)]})
    with pytest.raises(SystemExit) as exc:
        sb.main(["patch"] + [names.get(a, a) for a in extra], store=store)
    assert exc.value.code == 2
    assert store.calls == []


# ------------------------------------------------------------------ patch 독립 검증 (tester 추가)

def test_patch_result_check_covers_every_patched_field():
    """결과 검사는 수정한 필드마다 한다. 어느 필드든 걸리면 그 글의 수정은 하나도 쓰지 않는다."""
    store = FakeStore({D1: [
        # translated_text 는 다 고쳐지지만 summary 에 다른 문자(ตร)가 남음 (뒤쪽 필드가 걸림)
        broken_post(1, summary="- 도쿄일렉ตร론 전자显미경 검사"),
        # summary 는 다 고쳐지지만 translated_text 에 显 가 남음 (앞쪽 필드가 걸림)
        broken_post(2),
        broken_post(3),                                    # 같은 일자의 다른 글은 반영됨
    ]})
    original = store.agg_posts(D1)
    patches = [patch_item(D1, 1, "translated_text", "ตร", "트"),
               patch_item(D1, 1, "translated_text", "显", "현"),
               patch_item(D1, 1, "summary", "显", "현"),
               patch_item(D1, 2, "translated_text", "ตร", "트"),
               patch_item(D1, 2, "summary", "显", "현")] + fix_all(D1, 3)

    summary = sb.run_patch(store, sb.parse_patches(patches), execute=True)

    failed = {item["url"]: item for item in summary.failed}
    assert set(failed) == {post_url(1), post_url(2)}
    assert {item["reason"] for item in failed.values()} == {"check_failed"}
    assert "summary" in failed[post_url(1)]["detail"] and "ตร" in failed[post_url(1)]["detail"]
    assert "translated_text" in failed[post_url(2)]["detail"] and "显" in failed[post_url(2)]["detail"]
    assert failed[post_url(1)]["rejected"] == {"translated_text": FIXED_TT, "summary": "- 도쿄일렉ตร론 전자현미경 검사"}
    posts = store.agg_posts(D1)
    assert posts[:2] == original[:2]
    assert posts[2] == dict(original[2], translated_text=FIXED_TT, summary=FIXED_SUMMARY)
    assert summary.uploaded_dates == [D1] and summary.exit_code == 1


def test_check_only_patches_applied_rejects_patches_of_another_post():
    """같은 내용의 글이라도 수정 목록의 url 과 다른 글에 적용한 결과는 거부한다."""
    post1, post2 = broken_post(1), broken_post(2)
    good1 = dict(post1, translated_text=FIXED_TT, summary=FIXED_SUMMARY)
    assert sb.check_only_patches_applied([post1, post2], [good1, post2], {0: fix_all(D1, 1)}) == (True, None)
    ok, reason = sb.check_only_patches_applied([post1, post2], [good1, post2], {0: fix_all(D1, 2)})
    assert ok is False and reason
    # 한 글의 수정 목록에 다른 글의 수정이 섞여 있어도 거부한다
    mixed = fix_all(D1, 1)[:2] + [patch_item(D1, 2, "summary", "显", "현")]
    ok, reason = sb.check_only_patches_applied([post1, post2], [good1, post2], {0: mixed})
    assert ok is False and reason


def test_check_only_patches_applied_rejects_key_order_change_of_untouched_post():
    post, other = broken_post(1), long_post(2)
    good = dict(post, translated_text=FIXED_TT, summary=FIXED_SUMMARY)
    reordered = {key: other[key] for key in reversed(list(other))}
    assert reordered == other and list(reordered) != list(other)
    ok, reason = sb.check_only_patches_applied([post, other], [good, reordered], {0: fix_all(D1, 1)})
    assert ok is False and reason


# ==================================================================
# 작업 8: restore-source (재수집한 원문으로 text 교체 + 원문에서 다시 요약)
# ==================================================================

SJ = "semi_journal_jp"
EN_TRANSLATED = "Kioxia Iwate: when you get off at Kitakami Station, the Kitakami Line stretches to Yokote."  # 영어 번역문
EN_TRANSLATED_LONG = EN_TRANSLATED * 4                                                             # 250자 이상


def sj_url(post_id):
    return post_url(post_id, SJ)


def sj_raw(post_id, text):
    return raw_post(post_id, text, SJ)


def en_agg(post_id, text=EN_TRANSLATED_LONG, **fields):
    """영어 번역문으로 저장된 누적 파일 항목 (250자 이상이면 세 필드, 아니면 번역만)"""
    if len(text) >= 250:
        values = {"translated_text": f"영어에서 옮긴 번역 {post_id}", "title": f"영어 제목 {post_id}",
                  "summary": f"영어 요약 {post_id}"}
    else:
        values = {"translated_text": f"영어에서 옮긴 번역 {post_id}"}
    values.update(fields)
    return agg_post(post_id, text, SJ, **values)


class FakeRestoreStore(FakeStore):
    """SourceRestoreStore 와 같은 인터페이스의 메모리 저장소. 백업은 경로 이름으로 보관한다."""

    backup_name = staticmethod(sb.SourceRestoreStore.backup_name)
    user_posts_backup_name = staticmethod(sb.SourceRestoreStore.user_posts_backup_name)

    def __init__(self, aggs=None, user_posts=None):
        self.user_generations = {}
        self.user_conflicts = set()      # (ymd, username): 업로드할 때 ConcurrentModificationError
        self.named_backups = {}          # 백업 경로 -> bytes
        super().__init__(aggs, user_posts)

    def put_user_posts(self, ymd, username, posts):
        if isinstance(posts, bytes):
            data = posts
        elif isinstance(posts, dict):
            data = json.dumps(posts, ensure_ascii=False, indent=4).encode()
        else:
            data = json.dumps({"data": posts}, ensure_ascii=False, indent=4).encode()
        self.next_generation += 1
        self.user_files[(ymd, username)] = data
        self.user_generations[(ymd, username)] = self.next_generation

    def list_user_posts_dates(self, username):
        return sorted(ymd for (ymd, name) in self.user_files if name == username)

    def read_user_posts_file(self, ymd, username):
        self.calls.append(("read_user_posts_file", ymd, username))
        if (ymd, username) not in self.user_files:
            return None
        obj = sb.parse_user_posts_object(self.user_files[(ymd, username)])
        return sb.UserPostsFile(obj=obj, posts=obj["data"], generation=self.user_generations[(ymd, username)])

    def backup_agg(self, ymd, generation):
        self.calls.append(("backup_agg", ymd))
        name = self.backup_name(ymd)
        if name in self.named_backups:
            return False
        data, current = self.aggs[ymd]
        if current != generation:
            raise bf.ConcurrentModificationError("changed")
        self.named_backups[name] = data
        return True

    def backup_user_posts(self, ymd, username, generation):
        self.calls.append(("backup_user_posts", ymd, username))
        name = self.user_posts_backup_name(ymd, username)
        if name in self.named_backups:
            return False
        if self.user_generations[(ymd, username)] != generation:
            raise bf.ConcurrentModificationError("changed")
        self.named_backups[name] = self.user_files[(ymd, username)]
        return True

    def upload_user_posts(self, ymd, username, content, generation):
        self.calls.append(("upload_user_posts", ymd, username))
        if (ymd, username) in self.user_conflicts or self.user_generations[(ymd, username)] != generation:
            raise bf.ConcurrentModificationError(f"{ymd} {username} conflict")
        self.put_user_posts(ymd, username, content)
        return self.next_generation

    # --- 확인용
    def user_posts(self, ymd, username):
        return json.loads(self.user_files[(ymd, username)])["data"]


def write_source(tmp_path, files, name="recollect"):
    """재수집 결과 폴더를 만든다. files: {(yyyymmdd, user): [게시글]}. state/logs 같은 다른 폴더도 둔다."""
    root = tmp_path / name
    for (ymd, username), posts in files.items():
        (root / ymd).mkdir(parents=True, exist_ok=True)
        (root / ymd / f"{username}_posts.json").write_text(
            json.dumps({"data": posts}, ensure_ascii=False, indent=4), encoding="utf-8")
    for other in ("state", "logs", "tools", "verify"):
        (root / other).mkdir(parents=True, exist_ok=True)
    (root / "state" / f"{SJ}.json").write_text('{"days": {}}', encoding="utf-8")
    (root / "logs" / "x_posts.json").write_text("not json", encoding="utf-8")    # 일자 폴더가 아니면 무시
    return str(root)


def load_source(tmp_path, files, usernames=None):
    return sb.load_source_dir(write_source(tmp_path, files), usernames)


def run_restore(store, source, **kwargs):
    return sb.run_restore_source(store, source, **kwargs)


def ops_count(store, kind):
    return len([c for c in store.calls if c[0] == kind])


# ------------------------------------------------------------------ 판정 도우미

def test_has_kana_and_whitespace_only():
    assert sb.has_kana("キオクシア") and sb.has_kana("ひらがな") and sb.has_kana("ｷｵｸｼｱ")
    assert not sb.has_kana("中国的煤矿事故") and not sb.has_kana("Memory prices") and not sb.has_kana("")
    assert not sb.has_kana("ー・゠") and not sb.has_kana(None)          # 장음 부호·가운뎃점 같은 부호만으로는 세지 않는다

    assert sb.differs_only_in_whitespace("a b\nc", "ab c")
    assert sb.differs_only_in_whitespace(JA_SHORT + "\u200b", JA_SHORT)  # 폭 없는 공백
    assert sb.differs_only_in_whitespace("【見出し】本文", "【見出し】\n\n本文")
    assert not sb.differs_only_in_whitespace(JA_SHORT, JA_SHORT)         # 같으면 공백만 다른 것이 아님
    assert not sb.differs_only_in_whitespace(EN_TRANSLATED, JA_SHORT)
    assert not sb.differs_only_in_whitespace(None, JA_SHORT)


def test_source_text_problem_follows_summarizer_length_rules():
    assert sb.source_text_problem(JA_SHORT) == (None, ["translated_text"])
    assert sb.source_text_problem(JA_LONG) == (None, ["translated_text", "title", "summary"])
    assert sb.source_text_problem("")[0] == "nothing_to_summarize"
    assert sb.source_text_problem(None)[0] == "nothing_to_summarize"
    assert sb.source_text_problem("キオクシア岩手")[0] == "nothing_to_summarize"          # 15자 미만
    assert sb.source_text_problem(EN_TRANSLATED)[0] == "no_kana"                         # 번역문을 읽었을 수 있음
    assert sb.source_text_problem("中国的煤矿事故导致产量下降，这是今年第三次发生事故。")[0] == "no_kana"
    assert sb.source_text_problem(KO + " キ")[0] == "korean_post"


def test_planned_summary_fields_ignores_stored_values_and_restores_call(gemini):
    post = en_agg(1, text=JA_LONG)
    assert sb.planned_summary_fields(post) == ["translated_text", "title", "summary"]
    assert sb.planned_summary_fields(agg_post(2, JA_SHORT, translated_text="저장된 번역")) == ["translated_text"]
    assert sb.planned_summary_fields(agg_post(3, TINY)) == []
    assert gemini.count == 0 and tweet_summarizer.call_gemini_api is gemini


# ------------------------------------------------------------------ 입력 폴더

def test_load_source_dir_reads_date_folders_and_detects_conflicts(tmp_path):
    files = {
        ("20261201", SJ): [sj_raw(1, JA_SHORT), sj_raw(2, JA_LONG), {"id": "x", "text": "url 없음"}],
        ("20261202", SJ): [sj_raw(2, JA_LONG), sj_raw(3, JA_SHORT)],               # 2: 같은 원문이 두 파일에
        ("20261203", SJ): [sj_raw(3, JA_SHORT + "違う")],                            # 3: 원문이 엇갈림
        ("20261203", MEMS): [raw_post(9, JA_SHORT, MEMS)],
    }
    source = load_source(tmp_path, files)

    assert source.usernames == [MEMS, SJ]
    assert source.files == 4 and source.posts == 6
    assert source.texts == {sj_url(1): JA_SHORT, sj_url(2): JA_LONG, post_url(9, MEMS): JA_SHORT}
    assert source.conflicts == {sj_url(3): [f"20261202/{SJ}_posts.json", f"20261203/{SJ}_posts.json"]}
    assert source.source_dates[sj_url(2)] == ["20261201", "20261202"]
    assert source.has_url(sj_url(3)) and not source.has_url(sj_url(4))
    assert len(source.invalid_posts) == 1 and source.invalid_posts[0]["reason"] == "url 없음"

    only_mems = sb.load_source_dir(source.source_dir, (MEMS,))
    assert only_mems.usernames == [MEMS] and list(only_mems.texts) == [post_url(9, MEMS)]


def test_load_source_dir_rejects_bad_input(tmp_path):
    with pytest.raises(ValueError):
        sb.load_source_dir(str(tmp_path / "missing"))
    root = write_source(tmp_path, {("20261201", SJ): [sj_raw(1, JA_SHORT)]})
    with pytest.raises(ValueError):                                        # 계정이 없으면 읽은 글 0건
        sb.load_source_dir(root, ("nobody",))
    Path(root, "20261202").mkdir()
    Path(root, "20261202", f"{SJ}_posts.json").write_text('{"data": [', encoding="utf-8")   # 쓰는 중인 파일
    with pytest.raises(ValueError):
        sb.load_source_dir(root)


# ------------------------------------------------------------------ 저장소

def test_source_restore_store_paths_and_gcs_calls():
    S = sb.SourceRestoreStore
    assert S.backup_name(D1) == f"news_data_backup/source_restore/{D1}/summarized_posts_agg.json"
    assert S.user_posts_backup_name(D1, SJ) == f"news_data_backup/source_restore/{D1}/{SJ}_posts.json"
    assert S.agg_name(D1) == f"news_data/{D1}/summarized_posts_agg.json"

    bucket = make_bucket()
    store = S(bucket)
    # 누적 파일 백업도 새 경로로 (부모 클래스의 backup_agg 가 self.backup_name 을 쓴다)
    assert store.backup_agg(D1, 7) is True
    assert bucket.copy_blob.call_args.kwargs == {
        "new_name": f"news_data_backup/source_restore/{D1}/summarized_posts_agg.json",
        "if_generation_match": 0, "if_source_generation_match": 7}
    assert store.backup_user_posts(D1, SJ, 8) is True
    assert bucket.copy_blob.call_args.kwargs == {
        "new_name": f"news_data_backup/source_restore/{D1}/{SJ}_posts.json",
        "if_generation_match": 0, "if_source_generation_match": 8}
    # 백업이 이미 있으면 False, 없는데 실패하면 원본이 바뀐 것
    bucket.copy_blob.side_effect = PreconditionFailed("exists")
    bucket.get_blob.return_value = MagicMock()
    assert store.backup_user_posts(D1, SJ, 8) is False
    bucket.get_blob.return_value = None
    with pytest.raises(bf.ConcurrentModificationError):
        store.backup_user_posts(D1, SJ, 8)

    # 업로드는 generation 조건으로
    blob = MagicMock()
    bucket.blob.return_value = blob
    store.upload_user_posts(D1, SJ, b"{}", 9)
    bucket.blob.assert_called_with(f"news_data/{D1}/{SJ}_posts.json")
    assert blob.upload_from_string.call_args.kwargs == {"content_type": "application/json", "if_generation_match": 9}
    blob.upload_from_string.side_effect = PreconditionFailed("changed")
    with pytest.raises(bf.ConcurrentModificationError):
        store.upload_user_posts(D1, SJ, b"{}", 9)

    # 읽기: 최상위 객체와 generation
    file_blob = MagicMock(generation=5)
    file_blob.download_as_bytes.return_value = json.dumps({"data": [sj_raw(1, EN)], "meta": 1}).encode()
    bucket.get_blob.return_value = file_blob
    user_file = store.read_user_posts_file(D1, SJ)
    assert user_file.obj == {"data": [sj_raw(1, EN)], "meta": 1} and user_file.posts == [sj_raw(1, EN)]
    assert user_file.generation == 5
    assert file_blob.download_as_bytes.call_args.kwargs == {"if_generation_match": 5}
    file_blob.download_as_bytes.return_value = b'{"data": {}}'
    with pytest.raises(bf.AggFormatError):
        store.read_user_posts_file(D1, SJ)
    bucket.get_blob.return_value = None
    assert store.read_user_posts_file(D1, SJ) is None

    # 목록
    bucket.list_blobs.return_value = [MagicMock(), MagicMock()]
    bucket.list_blobs.return_value[0].name = f"news_data/{D2}/{SJ}_posts.json"
    bucket.list_blobs.return_value[1].name = f"news_data/{D1}/{SJ}_posts.json"
    assert store.list_user_posts_dates(SJ) == [D1, D2]
    assert bucket.list_blobs.call_args.kwargs == {"prefix": "news_data/", "match_glob": f"news_data/*/{SJ}_posts.json"}


def test_create_source_restore_store(monkeypatch):
    from google.cloud import storage

    client = MagicMock()
    client.bucket.return_value = make_bucket()
    monkeypatch.setattr(storage, "Client", lambda *a, **kw: client)
    store = sb.create_source_restore_store()
    assert isinstance(store, sb.SourceRestoreStore)
    client.bucket.assert_called_once_with("gcs-private-pjt-data")


# ------------------------------------------------------------------ 반영

def basic_case(tmp_path):
    """
    D1 누적 파일: 0 다른 계정 글, 1 영어(긴 글) -> 원문 250자 이상, 2 영어(긴 글, 제목·요약 있음) -> 원문 250자 미만,
                  3 이미 원문, 4 공백류만 다름, 5 입력 폴더에 없음
    D1 사용자별 파일: 1, 2, 3, 4 와 누적 파일에 없는 6(영어)
    """
    odd_order = {"url": sj_url(1), "translated_text": "영어에서 옮긴 번역 1", "id": "1", "text": EN_TRANSLATED_LONG,
                 "title": "영어 제목 1", "created_at": "2026-01-01T01:00:00.000Z", "summary": "영어 요약 1",
                 "image_urls": ["https://pbs.twimg.com/media/A?format=jpg&name=large"], "extra": {"k": [1, 2]}}
    agg = [long_post(10, user="other"), odd_order, en_agg(2), en_agg(3, text=JA_SHORT),
           en_agg(4, text=JA_SHORT.replace("、", "、\n")), en_agg(5)]
    user = {"data": [sj_raw(6, EN_TRANSLATED), sj_raw(4, JA_SHORT.replace("、", "、\n")), sj_raw(3, JA_SHORT),
                     sj_raw(2, EN_TRANSLATED_LONG), sj_raw(1, EN_TRANSLATED_LONG)],
            "meta": {"collected_by": "daily"}}
    store = FakeRestoreStore({D1: agg}, {(D1, SJ): user})
    source = load_source(tmp_path, {("20260101", SJ): [sj_raw(1, JA_LONG), sj_raw(2, JA_SHORT), sj_raw(3, JA_SHORT),
                                                       sj_raw(4, JA_SHORT), sj_raw(6, JA_SHORT)]})
    return store, source


def test_restore_long_short_and_keep_title_summary(tmp_path, gemini):
    store, source = basic_case(tmp_path)
    original = store.agg_posts(D1)
    original_agg_bytes = store.agg_bytes(D1)
    original_user = store.user_posts(D1, SJ)
    original_user_bytes = store.user_files[(D1, SJ)]

    summary = run_restore(store, source, execute=True)

    assert summary.exit_code == 0 and summary.failed == [] and summary.stop_reason is None
    posts = store.agg_posts(D1)
    # 1: 원문 250자 이상 -> text 와 세 필드 모두 원문에서 다시 만듦. 키 순서와 다른 값은 그대로
    assert posts[1] == dict(original[1], text=JA_LONG, translated_text="생성값 1", title="생성값 2", summary="생성값 3")
    assert list(posts[1]) == list(original[1])
    # 2: 원문 250자 미만 -> 번역만 다시 만들고 저장된 제목·요약은 값과 키를 그대로
    assert posts[2] == dict(original[2], text=JA_SHORT, translated_text="생성값 4")
    assert posts[2]["title"] == "영어 제목 2" and posts[2]["summary"] == "영어 요약 2"
    assert list(posts[2]) == list(original[2])
    for index in (0, 3, 4, 5):
        assert posts[index] == original[index] and list(posts[index]) == list(original[index])
    # 원문으로 요약했다 (영어 본문을 넘기지 않음), 저장된 값을 재사용하지 않음
    assert gemini.count == 4 and summary.gemini_calls == 4
    assert all("Kioxia" not in prompt and "영어에서 옮긴" not in prompt for prompt in gemini.prompts)
    assert all("キオクシア" in prompt for prompt in gemini.prompts)

    # 사용자별 파일: 누적 파일에서 바꾼 1·2 와 누적 파일에 없는 6 의 text 만 바뀐다. 3(같음)·4(공백류만 다름)는 그대로
    user = store.user_posts(D1, SJ)
    assert [p["text"] for p in user] == [JA_SHORT, original_user[1]["text"], JA_SHORT, JA_SHORT, JA_LONG]
    for before, after in zip(original_user, user):
        assert list(after) == list(before)
        assert {k: v for k, v in after.items() if k != "text"} == {k: v for k, v in before.items() if k != "text"}
    assert json.loads(store.user_files[(D1, SJ)])["meta"] == {"collected_by": "daily"}   # 최상위 값도 그대로

    # 백업은 새 경로에 원본 그대로
    assert store.named_backups == {
        f"news_data_backup/source_restore/{D1}/summarized_posts_agg.json": original_agg_bytes,
        f"news_data_backup/source_restore/{D1}/{SJ}_posts.json": original_user_bytes}
    # 누적 파일을 먼저 반영한 뒤 사용자별 파일
    kinds = [c[0] for c in store.calls if c[0] in ("upload_agg", "upload_user_posts")]
    assert kinds == ["upload_agg", "upload_user_posts"]

    row = summary.dates[D1]
    assert (row["target_long"], row["target_short"], row["already_source"], row["whitespace_only"]) == (1, 1, 1, 1)
    assert (row["restored"], row["user_targets"], row["user_restored"], row["failed"]) == (2, 3, 3, 0)
    assert row["result"] == "uploaded" and row["users"][SJ]["result"] == "uploaded"
    agg_changed = [item for item in summary.changed if item["file"] == "summarized_posts_agg.json"]
    assert [(item["url"], item["fields"]) for item in agg_changed] == [
        (sj_url(1), ["translated_text", "title", "summary"]), (sj_url(2), ["translated_text"])]
    assert agg_changed[1]["old"] == {"translated_text": "영어에서 옮긴 번역 2", "title": "영어 제목 2", "summary": "영어 요약 2"}
    assert agg_changed[1]["new"] == {"translated_text": "생성값 4", "title": "영어 제목 2", "summary": "영어 요약 2"}
    assert {item["url"] for item in summary.changed if item["file"] == f"{SJ}_posts.json"} == \
           {sj_url(1), sj_url(2), sj_url(6)}
    # 글별 분류에는 본문을 넣지 않는다
    classes = {(item["file"], item["url"]): item["class"] for item in summary.items}
    assert classes[("summarized_posts_agg.json", sj_url(1))] == "target_long"
    assert classes[("summarized_posts_agg.json", sj_url(2))] == "target_short"
    assert classes[("summarized_posts_agg.json", sj_url(3))] == "already_source"
    assert classes[("summarized_posts_agg.json", sj_url(4))] == "whitespace_only"
    assert classes[(f"{SJ}_posts.json", sj_url(6))] == "target"
    assert all("text" not in item for item in summary.items)
    item1 = next(item for item in summary.items if item["url"] == sj_url(1) and item["file"] == "summarized_posts_agg.json")
    assert (item1["stored_len"], item1["source_len"], item1["result"]) == (len(EN_TRANSLATED_LONG), len(JA_LONG), "restored")


def test_restore_second_run_skips_everything(tmp_path, gemini):
    store, source = basic_case(tmp_path)
    run_restore(store, source, execute=True)
    agg_bytes, user_bytes = store.agg_bytes(D1), store.user_files[(D1, SJ)]
    calls, uploads = gemini.count, ops_count(store, "upload_agg") + ops_count(store, "upload_user_posts")

    summary = run_restore(store, source, execute=True)

    assert summary.exit_code == 0 and gemini.count == calls
    assert ops_count(store, "upload_agg") + ops_count(store, "upload_user_posts") == uploads
    assert store.agg_bytes(D1) == agg_bytes and store.user_files[(D1, SJ)] == user_bytes
    row = summary.dates[D1]
    assert row["target_long"] == row["target_short"] == row["user_targets"] == 0
    assert row["already_source"] == 3 and row["whitespace_only"] == 1


def test_restore_preview_writes_nothing_and_counts(tmp_path, gemini):
    store, source = basic_case(tmp_path)
    agg_bytes, user_bytes = store.agg_bytes(D1), store.user_files[(D1, SJ)]

    summary = run_restore(store, source)

    assert gemini.count == 0 and summary.gemini_calls == 0
    assert store.agg_bytes(D1) == agg_bytes and store.user_files[(D1, SJ)] == user_bytes
    assert store.named_backups == {} and ops_count(store, "backup_agg") == 0 and ops_count(store, "upload_agg") == 0
    assert ops_count(store, "backup_user_posts") == 0 and ops_count(store, "upload_user_posts") == 0
    row = summary.dates[D1]
    assert (row["target_long"], row["target_short"], row["already_source"], row["whitespace_only"]) == (1, 1, 1, 1)
    assert row["expected_calls"] == 3 + 1 and row["user_targets"] == 3 and row["result"] == "preview"
    assert "restored" not in row and "failed" not in row
    assert summary.exit_code == 0 and summary.changed == []


def test_restore_quality_failure_keeps_text_too(tmp_path, gemini):
    # 1: 한국어가 아닌 결과가 3번 -> text 도 그대로, 2: 같은 일자의 다른 글은 반영
    gemini.bad_when = lambda n, prompt: FAIL_MARK in prompt
    gemini.bad_value = JA_RESULT
    bad_source = JA_SHORT + FAIL_MARK
    store = FakeRestoreStore({D1: [en_agg(1, EN_TRANSLATED), en_agg(2, EN_TRANSLATED)]},
                             {(D1, SJ): [sj_raw(1, EN_TRANSLATED), sj_raw(2, EN_TRANSLATED)]})
    original = store.agg_posts(D1)
    source = load_source(tmp_path, {(D1, SJ): [sj_raw(1, bad_source), sj_raw(2, JA_SHORT)]})

    summary = run_restore(store, source, execute=True)

    assert gemini.count == 3 + 1
    posts = store.agg_posts(D1)
    assert posts[0] == original[0]                                         # text 도 바꾸지 않음
    assert posts[1] == dict(original[1], text=JA_SHORT, translated_text="생성값 4")
    user = store.user_posts(D1, SJ)
    assert user[0]["text"] == EN_TRANSLATED and user[1]["text"] == JA_SHORT   # 실패한 글은 사용자별 파일도 그대로
    assert [(f["url"], f["reason"], f["attempts"]) for f in summary.failed] == [(sj_url(1), "non_korean", 3)]
    assert summary.failed[0]["rejected"] == {"translated_text": JA_RESULT}
    assert summary.exit_code == 1
    row = summary.dates[D1]
    assert row["failed"] == 1 and row["retries"] == 2 and row["restored"] == 1 and row["user_waiting_agg"] == 1
    waiting = [item for item in summary.items if item["class"] == "waiting_agg"]
    assert [(item["file"], item["url"]) for item in waiting] == [(f"{SJ}_posts.json", sj_url(1))]

    # 다시 실행하면 실패한 글만 다시 시도하고 사용자별 파일도 함께 바뀐다
    gemini.bad_when = lambda n, prompt: False
    again = run_restore(store, source, execute=True)
    assert again.exit_code == 0 and gemini.count == 4 + 1
    assert store.agg_posts(D1)[0]["text"] == bad_source and store.user_posts(D1, SJ)[0]["text"] == bad_source


@pytest.mark.parametrize("bad, reason, calls", [
    (MIXED_RESULT, "mixed_script", 3),     # 다른 문자가 섞인 결과도 3회까지
    (API_ERR, "summary_failed", 1),         # 요약 실패는 다시 시도하지 않는다
])
def test_restore_mixed_script_or_api_failure_keeps_text(tmp_path, gemini, bad, reason, calls):
    gemini.bad_when = lambda n, prompt: True
    gemini.bad_value = bad
    store = FakeRestoreStore({D1: [en_agg(1)]}, {(D1, SJ): [sj_raw(1, EN_TRANSLATED_LONG)]})
    agg_bytes, user_bytes = store.agg_bytes(D1), store.user_files[(D1, SJ)]
    source = load_source(tmp_path, {(D1, SJ): [sj_raw(1, JA_LONG)]})

    summary = run_restore(store, source, execute=True)

    assert gemini.count == calls * 3                                      # 긴 원문이라 시도마다 세 필드
    assert store.agg_bytes(D1) == agg_bytes and store.user_files[(D1, SJ)] == user_bytes
    assert [(f["reason"], f["attempts"]) for f in summary.failed] == [(reason, calls)]
    assert summary.dates[D1]["result"] == "no_change" and summary.exit_code == 1
    assert ops_count(store, "upload_agg") == 0 and ops_count(store, "upload_user_posts") == 0


@pytest.mark.parametrize("source_text, reason", [
    (EN_TRANSLATED_LONG + " more", "no_kana"),                          # 재수집이 번역문을 읽었을 수 있음
    ("中国的煤矿事故导致产量下降，这是今年第三次发生事故。", "no_kana"),
    ("キオクシア岩手", "nothing_to_summarize"),                           # 15자 미만
    ("", "nothing_to_summarize"),
])
def test_restore_skips_unusable_source_with_reason(tmp_path, gemini, source_text, reason):
    store = FakeRestoreStore({D1: [en_agg(1)]}, {(D1, SJ): [sj_raw(1, EN_TRANSLATED_LONG)]})
    agg_bytes, user_bytes = store.agg_bytes(D1), store.user_files[(D1, SJ)]
    source = load_source(tmp_path, {(D1, SJ): [sj_raw(1, source_text)]})

    summary = run_restore(store, source, execute=True)

    assert gemini.count == 0
    assert store.agg_bytes(D1) == agg_bytes and store.user_files[(D1, SJ)] == user_bytes
    assert {(item["file"], item["reason"]) for item in summary.skipped} == {
        ("summarized_posts_agg.json", reason), (f"{SJ}_posts.json", reason)}
    assert summary.dates[D1][f"skipped_{reason}"] == 1
    assert summary.exit_code == 0 and summary.failed == []      # 사유를 남기고 넘어간다 (종료 코드에는 반영하지 않음)


def test_restore_skips_source_conflict_and_duplicate_url(tmp_path, gemini):
    store = FakeRestoreStore({D1: [en_agg(1), en_agg(2), en_agg(2, EN_TRANSLATED_LONG + " again")]},
                             {(D1, SJ): [sj_raw(1, EN_TRANSLATED_LONG), sj_raw(2, EN_TRANSLATED_LONG)]})
    agg_bytes, user_bytes = store.agg_bytes(D1), store.user_files[(D1, SJ)]
    source = load_source(tmp_path, {("20260101", SJ): [sj_raw(1, JA_LONG), sj_raw(2, JA_LONG)],
                                    ("20260102", SJ): [sj_raw(1, JA_LONG + "改")]})

    summary = run_restore(store, source, execute=True)

    assert gemini.count == 0 and store.agg_bytes(D1) == agg_bytes and store.user_files[(D1, SJ)] == user_bytes
    reasons = {(item["file"], item["url"]): item["reason"] for item in summary.skipped}
    assert reasons[("summarized_posts_agg.json", sj_url(1))] == "source_conflict"
    assert reasons[("summarized_posts_agg.json", sj_url(2))] == "duplicate_url"
    assert reasons[(f"{SJ}_posts.json", sj_url(1))] == "source_conflict"
    # 누적 파일에서 겹친 글은 사용자별 파일도 그대로 둔다 (누적 파일을 기다림)
    assert [item["url"] for item in summary.items if item["class"] == "waiting_agg"] == [sj_url(2)]


def test_restore_same_post_in_two_date_folders(tmp_path, gemini):
    # 일일 배치는 배치를 돌린 일자 폴더에 저장하므로 같은 글이 이틀 치 폴더에 들어 있다. 입력 폴더의 일자(작성일)와도 다르다
    store = FakeRestoreStore({D1: [en_agg(1)], D2: [en_agg(1), en_agg(2, EN_TRANSLATED)], D3: [long_post(3)]},
                             {(D1, SJ): [sj_raw(1, EN_TRANSLATED_LONG)], (D2, SJ): [sj_raw(1, EN_TRANSLATED_LONG)]})
    d3_bytes = store.agg_bytes(D3)
    source = load_source(tmp_path, {("20251231", SJ): [sj_raw(1, JA_LONG)], ("20260102", SJ): [sj_raw(2, JA_SHORT)]})

    preview = run_restore(store, source)
    assert preview.dates[D1]["expected_calls"] == 3
    assert preview.dates[D2]["expected_calls"] == 1                     # 1 은 앞 일자의 값을 다시 쓰므로 세지 않는다
    assert preview.report_extra["multi_date_urls"] == {sj_url(1): [D1, D2]}
    assert D3 not in preview.dates

    summary = run_restore(store, source, execute=True)

    assert summary.exit_code == 0 and summary.uploaded_dates == [D1, D2]
    d1, d2 = store.agg_posts(D1)[0], store.agg_posts(D2)[0]
    assert d1["text"] == d2["text"] == JA_LONG
    assert summary_of(d1) == summary_of(d2) == ("생성값 1", "생성값 2", "생성값 3")   # 같은 값을 쓴다
    assert store.agg_posts(D2)[1]["text"] == JA_SHORT
    assert gemini.count == 3 + 1
    assert store.user_posts(D1, SJ)[0]["text"] == store.user_posts(D2, SJ)[0]["text"] == JA_LONG
    assert store.agg_bytes(D3) == d3_bytes
    reused = [item for item in summary.changed if item.get("reused")]
    assert [(item["date"], item["url"], item["attempts"]) for item in reused] == [(D2, sj_url(1), 0)]
    assert summary.report_extra["url_totals"]["in_two_or_more_agg_dates"] == 1


def summary_of(post):
    return post["translated_text"], post["title"], post["summary"]


def test_restore_long_source_adds_missing_summary_keys_at_end(tmp_path, gemini):
    # 저장된 글에 제목·요약이 없어도(영어 본문이 250자 미만) 원문이 250자 이상이면 세 필드를 만든다
    store = FakeRestoreStore({D1: [en_agg(1, EN_TRANSLATED)]})
    original = store.agg_posts(D1)[0]
    source = load_source(tmp_path, {(D1, SJ): [sj_raw(1, JA_LONG)]})

    summary = run_restore(store, source, execute=True)

    post = store.agg_posts(D1)[0]
    assert list(post) == list(original) + ["title", "summary"]
    assert summary_of(post) == ("생성값 1", "생성값 2", "생성값 3") and summary.exit_code == 0


def test_restore_user_file_rules(tmp_path, gemini):
    """
    D1: 누적 파일이 이전 실행에서 이미 원문(1) -> 사용자별 파일만 바꿈
    D2: 누적 파일에 그 글이 없음(2) -> 사용자별 파일만 바꿈. 사용자별 파일에서 공백류만 다른 글(3)은 그대로
    """
    store = FakeRestoreStore({D1: [en_agg(1, JA_SHORT)], D2: [long_post(9, user="other")]},
                             {(D1, SJ): [sj_raw(1, EN_TRANSLATED)],
                              (D2, SJ): [sj_raw(2, EN_TRANSLATED), sj_raw(3, JA_SHORT + " ")]})
    d1_agg, d2_agg = store.agg_bytes(D1), store.agg_bytes(D2)
    source = load_source(tmp_path, {(D1, SJ): [sj_raw(1, JA_SHORT), sj_raw(2, JA_SHORT), sj_raw(3, JA_SHORT)]})

    summary = run_restore(store, source, execute=True)

    assert gemini.count == 0 and summary.exit_code == 0
    assert store.agg_bytes(D1) == d1_agg and store.agg_bytes(D2) == d2_agg
    assert store.user_posts(D1, SJ)[0]["text"] == JA_SHORT
    assert [p["text"] for p in store.user_posts(D2, SJ)] == [JA_SHORT, JA_SHORT + " "]
    assert summary.dates[D2]["users"][SJ]["whitespace_only"] == 1
    assert summary.dates[D1]["user_restored"] == 1 and summary.dates[D2]["user_restored"] == 1


def test_restore_keeps_existing_backup(tmp_path, gemini):
    store = FakeRestoreStore({D1: [en_agg(1)]}, {(D1, SJ): [sj_raw(1, EN_TRANSLATED_LONG)]})
    agg_name = f"news_data_backup/source_restore/{D1}/summarized_posts_agg.json"
    user_name = f"news_data_backup/source_restore/{D1}/{SJ}_posts.json"
    store.named_backups[agg_name] = b"earlier agg backup"
    store.named_backups[user_name] = b"earlier user backup"
    # 지난 작업(summary_backfill)의 백업이 있어도 이 명령의 백업은 따로 만든다
    store.named_backups[f"news_data_backup/summary_backfill/{D2}/summarized_posts_agg.json"] = b"old"
    store.put_agg(D2, bf.serialize_agg([en_agg(2)]))
    d2_original = store.agg_bytes(D2)
    source = load_source(tmp_path, {(D1, SJ): [sj_raw(1, JA_LONG), sj_raw(2, JA_LONG)]})

    summary = run_restore(store, source, execute=True)

    assert summary.uploaded_dates == [D1, D2]
    assert store.named_backups[agg_name] == b"earlier agg backup"          # 덮어쓰지 않음
    assert store.named_backups[user_name] == b"earlier user backup"
    assert store.named_backups[f"news_data_backup/source_restore/{D2}/summarized_posts_agg.json"] == d2_original
    assert store.agg_posts(D1)[0]["text"] == JA_LONG and store.user_posts(D1, SJ)[0]["text"] == JA_LONG


def test_restore_agg_generation_mismatch_skips_date_and_user_file(tmp_path, gemini):
    store = FakeRestoreStore({D1: [en_agg(1)], D2: [en_agg(2)]},
                             {(D1, SJ): [sj_raw(1, EN_TRANSLATED_LONG)], (D2, SJ): [sj_raw(2, EN_TRANSLATED_LONG)]})
    real_read = store.read_agg

    def read_then_change(ymd):
        agg = real_read(ymd)
        if ymd == D1:
            store.put_agg(D1, store.agg_bytes(D1))          # 읽은 뒤 다른 실행이 같은 내용으로 다시 씀 (generation 만 바뀜)
        return agg

    store.read_agg = read_then_change
    d1_bytes, d1_user = store.agg_bytes(D1), store.user_files[(D1, SJ)]
    source = load_source(tmp_path, {(D1, SJ): [sj_raw(1, JA_LONG), sj_raw(2, JA_LONG)]})

    summary = run_restore(store, source, execute=True)

    assert summary.conflict_dates == [D1] and summary.uploaded_dates == [D2] and summary.exit_code == 1
    assert store.agg_bytes(D1) == d1_bytes and store.user_files[(D1, SJ)] == d1_user   # 사용자별 파일도 그대로
    assert store.user_posts(D2, SJ)[0]["text"] == JA_LONG
    item = next(i for i in summary.items if i["date"] == D1 and i["file"] == "summarized_posts_agg.json")
    assert (item["result"], item["reason"]) == ("not_uploaded", "conflict")
    assert not [c for c in store.calls if c[0] == "upload_user_posts" and c[1] == D1]


def test_restore_user_file_generation_mismatch(tmp_path, gemini):
    store = FakeRestoreStore({D1: [en_agg(1)]}, {(D1, SJ): [sj_raw(1, EN_TRANSLATED_LONG)]})
    real_read = store.read_user_posts_file

    def read_then_change(ymd, username):
        user_file = real_read(ymd, username)
        store.put_user_posts(ymd, username, store.user_files[(ymd, username)])
        return user_file

    store.read_user_posts_file = read_then_change
    user_bytes = store.user_files[(D1, SJ)]
    source = load_source(tmp_path, {(D1, SJ): [sj_raw(1, JA_LONG)]})

    summary = run_restore(store, source, execute=True)

    assert summary.uploaded_dates == [D1] and store.agg_posts(D1)[0]["text"] == JA_LONG
    assert store.user_files[(D1, SJ)] == user_bytes
    assert summary.conflict_dates == [D1] and summary.exit_code == 1
    assert summary.dates[D1]["users"][SJ]["result"] == "conflict"

    # 다시 실행하면 누적 파일은 이미 원문이라 건너뛰고 사용자별 파일만 바꾼다
    store.read_user_posts_file = real_read
    calls = gemini.count
    again = run_restore(store, source, execute=True)
    assert again.exit_code == 0 and gemini.count == calls
    assert store.user_posts(D1, SJ)[0]["text"] == JA_LONG


def test_restore_date_level_check_blocks_upload(tmp_path, gemini, monkeypatch):
    store = FakeRestoreStore({D1: [en_agg(1), long_post(2)]}, {(D1, SJ): [sj_raw(1, EN_TRANSLATED_LONG)]})
    agg_bytes, user_bytes = store.agg_bytes(D1), store.user_files[(D1, SJ)]
    real = sb.check_only_source_restored

    def reject_date_level(original, updated, changed):
        if len(original) > 1:                                    # 일자 전체 검사만 거절한다 (글 단위 검사는 그대로)
            return False, "test"
        return real(original, updated, changed)

    monkeypatch.setattr(sb, "check_only_source_restored", reject_date_level)
    source = load_source(tmp_path, {(D1, SJ): [sj_raw(1, JA_LONG)]})

    summary = run_restore(store, source, execute=True)

    assert summary.verify_failed_dates == [D1] and summary.exit_code == 1
    assert store.agg_bytes(D1) == agg_bytes and store.user_files[(D1, SJ)] == user_bytes
    assert store.named_backups == {}


def test_restore_user_file_check_blocks_upload(tmp_path, gemini, monkeypatch):
    store = FakeRestoreStore({D1: [en_agg(1)]}, {(D1, SJ): [sj_raw(1, EN_TRANSLATED_LONG)]})
    user_bytes = store.user_files[(D1, SJ)]
    monkeypatch.setattr(sb, "check_only_text_restored", lambda original, updated, changed: (False, "test"))
    source = load_source(tmp_path, {(D1, SJ): [sj_raw(1, JA_LONG)]})

    summary = run_restore(store, source, execute=True)

    assert summary.uploaded_dates == [D1] and store.user_files[(D1, SJ)] == user_bytes
    assert summary.verify_failed_dates == [D1] and summary.dates[D1]["users"][SJ]["result"] == "verify_failed"
    assert ops_count(store, "backup_user_posts") == 0


def test_check_only_source_restored_rejects_other_changes():
    long_before, short_before = en_agg(1), en_agg(2)
    long_after = dict(long_before, text=JA_LONG, translated_text="새 번역", title="새 제목", summary="새 요약")
    short_after = dict(short_before, text=JA_SHORT, translated_text="새 번역")
    other = long_post(3, user="other")
    original = [long_before, short_before, other]
    good = [long_after, short_after, other]
    changed = {0: JA_LONG, 1: JA_SHORT}
    assert sb.check_only_source_restored(original, good, changed) == (True, None)

    def rejects(updated, changed_map=changed, base=original):
        ok, reason = sb.check_only_source_restored(base, updated, changed_map)
        return ok is False and bool(reason)

    assert rejects([long_after, short_after, dict(other, title="바뀜")])                     # 대상이 아닌 글
    assert rejects([dict(long_after, id="999"), short_after, other])                          # 요약 필드가 아닌 값
    assert rejects([long_after, dict(short_after, title="새 제목"), other])                   # 짧은 원문의 제목은 유지해야
    assert rejects([long_after, dict(short_after, text=JA_SHORT + "x"), other])               # text 가 원문과 다름
    assert rejects([dict(long_after, title=long_before["title"]), short_after, other])        # 다시 만들지 않은 필드
    assert rejects([dict(long_after, summary=JA_RESULT), short_after, other])                 # 한국어가 아님
    assert rejects([dict(long_after, summary=MIXED_RESULT), short_after, other])              # 다른 문자가 섞임
    assert rejects([dict(long_after, summary=API_ERR), short_after, other])
    assert rejects([long_after, dict(short_after, extra="x"), other])                         # 키가 생김
    reordered = {key: long_after[key] for key in reversed(list(long_after))}
    assert rejects([reordered, short_after, other])                                           # 키 순서
    assert rejects([long_after, short_after])                                                 # 게시글 수
    # 원문 쪽 방어: 가나 없음, 이미 원문, 공백류만 다름, 겹친 url
    en_source = EN_TRANSLATED_LONG + " more"
    assert rejects([dict(long_after, text=en_source), short_after, other], {0: en_source, 1: JA_SHORT})
    assert rejects(good, changed, [dict(long_before, text=JA_LONG), short_before, other])
    assert rejects(good, changed, [dict(long_before, text=JA_LONG + "\n"), short_before, other])
    dup = [long_before, dict(short_before, url=long_before["url"]), other]
    assert rejects([long_after, dict(short_after, url=long_before["url"]), other], changed, dup)
    # 짧은 원문의 저장된 글에 제목·요약이 없으면 만들지 않는다
    bare = agg_post(4, EN_TRANSLATED, SJ, translated_text="번역")
    assert sb.check_only_source_restored([bare], [dict(bare, text=JA_SHORT, translated_text="새 번역")],
                                         {0: JA_SHORT}) == (True, None)
    assert rejects([dict(bare, text=JA_SHORT, translated_text="새 번역", title="새 제목")], {0: JA_SHORT}, [bare])


def test_check_only_text_restored_rejects_other_changes():
    before = {"data": [sj_raw(1, EN_TRANSLATED), sj_raw(2, EN_TRANSLATED)], "meta": 1}
    after = {"data": [dict(before["data"][0], text=JA_SHORT), before["data"][1]], "meta": 1}
    assert sb.check_only_text_restored(before, after, {0: JA_SHORT}) == (True, None)

    def rejects(updated, changed=None, base=before):
        ok, reason = sb.check_only_text_restored(base, updated, changed or {0: JA_SHORT})
        return ok is False and bool(reason)

    assert rejects(dict(after, meta=2))
    assert rejects({"data": after["data"]})
    assert rejects({"data": [after["data"][0], dict(before["data"][1], text=JA_SHORT)], "meta": 1})
    assert rejects({"data": [dict(after["data"][0], id="9"), before["data"][1]], "meta": 1})
    assert rejects({"data": [dict(after["data"][0], text=JA_SHORT + "x"), before["data"][1]], "meta": 1})
    assert rejects({"data": [after["data"][0]], "meta": 1})
    assert rejects({"data": [dict(before["data"][0], text=EN_TRANSLATED + " x"), before["data"][1]], "meta": 1},
                   {0: EN_TRANSLATED + " x"})                                                # 가나 없음


def test_restore_stops_on_cooldown_and_reports_pending(tmp_path, gemini):
    gemini.block_when = lambda n, prompt: n == 2
    store = FakeRestoreStore({D1: [en_agg(1, EN_TRANSLATED), en_agg(2, EN_TRANSLATED), en_agg(3, EN_TRANSLATED)],
                              D2: [en_agg(4, EN_TRANSLATED)]},
                             {(D1, SJ): [sj_raw(1, EN_TRANSLATED), sj_raw(2, EN_TRANSLATED), sj_raw(3, EN_TRANSLATED)]})
    d2_bytes = store.agg_bytes(D2)
    source = load_source(tmp_path, {(D1, SJ): [sj_raw(i, JA_SHORT + str(i)) for i in (1, 2, 3, 4)]})

    summary = run_restore(store, source, execute=True)

    assert summary.stop_reason == "gemini_cooldown" and summary.exit_code == 1
    assert [p["text"] for p in store.agg_posts(D1)] == [JA_SHORT + "1", EN_TRANSLATED, EN_TRANSLATED]
    assert [p["text"] for p in store.user_posts(D1, SJ)] == [JA_SHORT + "1", EN_TRANSLATED, EN_TRANSLATED]
    assert summary.pending == [{"date": D1, "file": "summarized_posts_agg.json", "url": sj_url(3)}]
    assert store.agg_bytes(D2) == d2_bytes and store.ops("read_agg", D2) == []


def test_restore_signal_stops_before_next_date(tmp_path, gemini):
    stop = {"now": False}

    def stop_after_first_call(n, prompt):
        stop["now"] = True
        return False

    gemini.bad_when = stop_after_first_call
    store = FakeRestoreStore({D1: [en_agg(1, EN_TRANSLATED), en_agg(2, EN_TRANSLATED)], D2: [en_agg(3, EN_TRANSLATED)]})
    source = load_source(tmp_path, {(D1, SJ): [sj_raw(i, JA_SHORT + str(i)) for i in (1, 2, 3)]})

    summary = run_restore(store, source, execute=True, stop_requested=lambda: stop["now"])

    assert summary.stop_reason == "signal" and gemini.count == 1
    assert [p["text"] for p in store.agg_posts(D1)] == [JA_SHORT + "1", EN_TRANSLATED]
    assert [item["url"] for item in summary.pending] == [sj_url(2)]
    assert store.ops("read_agg", D2) == []


def test_restore_bad_files_are_skipped(tmp_path, gemini):
    store = FakeRestoreStore({D2: [en_agg(2)]}, {(D1, SJ): [sj_raw(1, EN_TRANSLATED)], (D2, SJ): b'{"data": {}}'})
    store.put_agg(D1, b"{broken")
    d1_user = store.user_files[(D1, SJ)]
    source = load_source(tmp_path, {(D1, SJ): [sj_raw(1, JA_SHORT), sj_raw(2, JA_LONG)]})

    summary = run_restore(store, source, execute=True)

    # D1: 누적 파일이 깨졌으면 사용자별 파일도 그대로, D2: 깨진 사용자별 파일만 건너뛰고 누적 파일은 반영
    assert store.user_files[(D1, SJ)] == d1_user and summary.dates[D1] == {"result": "bad_file"}
    assert store.agg_posts(D2)[0]["text"] == JA_LONG
    assert [(f["date"], f["file"]) for f in summary.bad_files] == [(D1, "summarized_posts_agg.json"),
                                                                    (D2, f"{SJ}_posts.json")]
    assert summary.exit_code == 1


def test_restore_user_file_without_agg_file(tmp_path, gemini):
    store = FakeRestoreStore({}, {(D1, SJ): [sj_raw(1, EN_TRANSLATED)]})
    source = load_source(tmp_path, {(D1, SJ): [sj_raw(1, JA_SHORT)]})

    summary = run_restore(store, source, execute=True)

    assert store.user_posts(D1, SJ)[0]["text"] == JA_SHORT
    assert summary.dates[D1]["result"] == "no_agg_file" and summary.exit_code == 0


# ------------------------------------------------------------------ main

def test_main_restore_source_preview_report_and_excluded_dates(tmp_path, gemini):
    today = dt.datetime.now(dt.timezone.utc).date()
    old, yesterday = old_ymd(), (today - dt.timedelta(days=1)).strftime("%Y%m%d")
    store = FakeRestoreStore({old: [en_agg(1), en_agg(5)], yesterday: [en_agg(2)]},
                             {(old, SJ): [sj_raw(1, EN_TRANSLATED_LONG)]})
    before = (store.agg_bytes(old), store.agg_bytes(yesterday), store.user_files[(old, SJ)])
    root = write_source(tmp_path, {(old, SJ): [sj_raw(1, JA_LONG), sj_raw(5, EN_TRANSLATED + " x")],
                                   (yesterday, SJ): [sj_raw(2, JA_SHORT), sj_raw(3, JA_SHORT)]})

    assert sb.main(["restore-source", "--source-dir", root], store=store) == 0

    assert gemini.count == 0 and store.named_backups == {}
    assert (store.agg_bytes(old), store.agg_bytes(yesterday), store.user_files[(old, SJ)]) == before
    assert [c[1] for c in store.ops("read_agg")] == [old]                     # UTC 어제·오늘은 읽지 않는다
    _, reports = read_reports(Path(sb.LOCAL_WORK_DIR), "restore-source")
    report = reports[0]
    assert report["command"] == "restore-source" and report["execute"] is False and report["source_dir"] == root
    assert report["usernames"] is None
    assert report["dates"][old]["target_long"] == 1 and report["dates"][old]["expected_calls"] == 3
    assert report["totals"]["user_targets"] == 1
    assert report["source"]["files"] == 2 and report["source"]["urls"] == 4
    assert report["url_totals"] == {"source_urls": 4, "found_in_agg": 2, "target_in_agg": 1,
                                    "in_two_or_more_agg_dates": 0, "not_found_in_range": 2}
    assert {item["url"] for item in report["not_found"]} == {sj_url(2), sj_url(3)}
    assert [(s["url"], s["reason"]) for s in report["skipped"]] == [(sj_url(5), "no_kana")]
    assert report["pending"] == [] and report["changed"] == []
    assert {"date", "file", "url", "stored_len", "source_len", "class"} <= set(report["items"][0])
    assert JA_LONG not in json.dumps(report, ensure_ascii=False)              # 본문은 넣지 않는다


def test_main_restore_source_execute_with_range_and_usernames(tmp_path, gemini):
    store = FakeRestoreStore({D1: [en_agg(1)], D2: [en_agg(2), agg_post(7, EN_TRANSLATED, MEMS, translated_text="t")]})
    root = write_source(tmp_path, {(D1, SJ): [sj_raw(1, JA_LONG), sj_raw(2, JA_LONG)],
                                   (D2, MEMS): [raw_post(7, JA_SHORT, MEMS)]})

    assert sb.main(["restore-source", "--source-dir", root, "--start-ymd", D2, "--end-ymd", D2,
                    "--usernames", MEMS, "--execute"], store=store) == 0

    assert store.agg_posts(D1)[0]["text"] == EN_TRANSLATED_LONG                 # 범위 밖
    assert store.agg_posts(D2)[0]["text"] == EN_TRANSLATED_LONG                 # 다른 계정
    assert store.agg_posts(D2)[1]["text"] == JA_SHORT
    _, reports = read_reports(Path(sb.LOCAL_WORK_DIR), "restore-source")
    assert reports[0]["usernames"] == [MEMS] and reports[0]["uploaded_dates"] == [D2]
    assert reports[0]["gemini_calls"] == 1


@pytest.mark.parametrize("argv", [
    ["restore-source"],                                                      # --source-dir 필수
    ["restore-source", "--source-dir", "/nonexistent/recollect"],
    ["restore-source", "--source-dir", "/tmp", "--start-ymd", "20260102", "--end-ymd", "20260101"],
    ["restore-source", "--source-dir", "/tmp", "--usernames", " , "],
])
def test_main_restore_source_rejects_bad_arguments(argv):
    store = FakeRestoreStore()
    with pytest.raises(SystemExit):
        sb.main(argv, store=store)
    assert store.calls == []


# ------------------------------------------------------------------ restore-source 독립 검증 (tester 추가)

def test_planned_summary_fields_restores_call_even_when_processing_raises(gemini, monkeypatch):
    # 미리보기용 대역으로 바꾼 call_gemini_api 는 예외가 나도 되돌려야 한다 (남으면 실행 중 요약이 모두 실패 문구가 된다)
    def boom(post, stats, reuse=None):
        assert tweet_summarizer.call_gemini_api is sb._preview_call_gemini_api
        raise RuntimeError("process_posts 실패")

    monkeypatch.setattr(sb, "process_one_post", boom)
    with pytest.raises(RuntimeError):
        sb.planned_summary_fields(en_agg(1, text=JA_LONG))
    assert tweet_summarizer.call_gemini_api is gemini


def test_main_restore_source_creates_source_restore_store(tmp_path, gemini, monkeypatch):
    # 저장소를 넘기지 않으면 restore-source 는 새 백업 경로의 저장소를 만든다 (다른 명령은 기존 저장소)
    restore_store = FakeRestoreStore({D1: [en_agg(1)]})
    plain_store = FakeStore({D1: [long_post(1)]})
    made = []
    monkeypatch.setattr(sb, "create_source_restore_store", lambda: made.append("restore") or restore_store)
    monkeypatch.setattr(sb, "create_store", lambda: made.append("plain") or plain_store)
    root = write_source(tmp_path, {(D1, SJ): [sj_raw(1, JA_LONG)]})

    assert sb.main(["restore-source", "--source-dir", root]) == 0
    assert made == ["restore"] and restore_store.ops("read_agg", D1)

    assert sb.main(["fix-korean"]) == 0
    assert made == ["restore", "plain"]


def test_restore_post_level_check_failure_does_not_block_other_posts(tmp_path, gemini):
    # 다시 만든 번역이 저장된 번역과 글자까지 같으면 글 단위 검사에 걸린다(다시 만들어지지 않음).
    # 그 글만 실패로 남기고 text 도 그대로 두며, 같은 일자의 다른 글은 반영해야 한다 (일자 전체를 막지 않음)
    marker_source = JA_SHORT + "同じ"
    gemini.bad_when = lambda n, prompt: "同じ" in prompt
    gemini.bad_value = "영어에서 옮긴 번역 1"                                # 저장된 값과 같은 결과
    store = FakeRestoreStore({D1: [en_agg(1, EN_TRANSLATED), en_agg(2, EN_TRANSLATED)]},
                             {(D1, SJ): [sj_raw(1, EN_TRANSLATED), sj_raw(2, EN_TRANSLATED)]})
    original = store.agg_posts(D1)
    source = load_source(tmp_path, {(D1, SJ): [sj_raw(1, marker_source), sj_raw(2, JA_SHORT)]})

    summary = run_restore(store, source, execute=True)

    assert summary.uploaded_dates == [D1] and summary.verify_failed_dates == []
    posts = store.agg_posts(D1)
    assert posts[0] == original[0]
    assert posts[1]["text"] == JA_SHORT
    assert [(f["url"], f["reason"]) for f in summary.failed] == [(sj_url(1), "check_failed")]
    assert [p["text"] for p in store.user_posts(D1, SJ)] == [EN_TRANSLATED, JA_SHORT]
    assert summary.exit_code == 1


def test_restore_reused_values_are_checked_against_later_folder(tmp_path, gemini):
    # 뒤 일자의 저장된 번역이 앞 일자에서 만든 값과 같으면 재사용 값은 글 단위 검사에 걸리므로 그 일자에서 다시 만든다
    store = FakeRestoreStore({D1: [en_agg(1, EN_TRANSLATED)],
                              D2: [en_agg(1, EN_TRANSLATED, translated_text="생성값 1")]})
    source = load_source(tmp_path, {(D1, SJ): [sj_raw(1, JA_SHORT)]})

    summary = run_restore(store, source, execute=True)

    assert summary.uploaded_dates == [D1, D2] and summary.exit_code == 0
    assert store.agg_posts(D1)[0]["translated_text"] == "생성값 1"
    assert store.agg_posts(D2)[0]["translated_text"] == "생성값 2" and store.agg_posts(D2)[0]["text"] == JA_SHORT
    assert gemini.count == 2
    assert not [item for item in summary.changed if item.get("reused")]


def test_check_only_source_restored_rejects_key_order_change_of_other_post():
    before, other = en_agg(1), long_post(3, user="other")
    after = dict(before, text=JA_LONG, translated_text="새 번역", title="새 제목", summary="새 요약")
    reordered_other = {key: other[key] for key in reversed(list(other))}
    assert sb.check_only_source_restored([before, other], [after, other], {0: JA_LONG}) == (True, None)
    ok, reason = sb.check_only_source_restored([before, other], [after, reordered_other], {0: JA_LONG})
    assert ok is False and reason


def test_check_only_text_restored_rejects_key_changes_and_unrestorable_targets():
    before = {"data": [sj_raw(1, EN_TRANSLATED), sj_raw(2, EN_TRANSLATED)], "meta": 1}
    target = dict(before["data"][0], text=JA_SHORT)

    def rejects(first, base=before, changed=None):
        updated = {"data": [first] + base["data"][1:], "meta": 1}
        ok, reason = sb.check_only_text_restored(base, updated, changed or {0: JA_SHORT})
        return ok is False and bool(reason)

    assert not rejects(target)
    assert rejects(dict(target, extra="x"))                                          # 키가 생김
    assert rejects({key: target[key] for key in reversed(list(target))})            # 키 순서
    assert rejects({key: value for key, value in target.items() if key != "image_urls"})   # 키가 빠짐 (예외가 아니라 거절)
    dup = {"data": [sj_raw(1, EN_TRANSLATED), sj_raw(1, EN_TRANSLATED)], "meta": 1}
    assert rejects(target, base=dup)                                                 # 파일 안에서 url 이 겹침
    already = {"data": [sj_raw(1, JA_SHORT), before["data"][1]], "meta": 1}
    assert rejects(target, base=already)                                             # 이미 원문
    spaced = {"data": [sj_raw(1, JA_SHORT + "\n"), before["data"][1]], "meta": 1}
    assert rejects(target, base=spaced)                                              # 공백류만 다름


# ------------------------------------------------------------------ restore-source: 일본어가 남은 결과 거르기

JA_SRC_FACTORY = "半導体の生産ラインを拡張する計画です。キオクシアは北上工場に投資する。"
JP_LEFTOVERS = [
    "삼성전자의 半導体 생산 라인이 확장됩니다",       # 원문에 있는 한자어가 그대로 남음
    "반도체 생산 라인을 拡張합니다",                   # 한글에 붙은 한자어
    "키옥시아의 半導体생산 라인 투자가 이어진다",       # 한글에 붙은 한자어 (값 전체는 한국어)
]


@pytest.mark.parametrize("value, flagged", [
    ("삼성전자의 半導体 생산 라인이 확장됩니다", ["半導体"]),
    ("반도체 생산 라인을 拡張합니다", ["拡張"]),
    ("키옥시아의 半導体생산 라인 투자가 이어진다", ["半導体"]),
    ("플라즈마 チャンバー 를 교체한다", ["チャンバー"]),          # 가타카나
    ("공장을 짓기로 했다 する", ["する"]),                        # 히라가나 한 글자라도
    ("美中 갈등이 커진다", ["美中"]),                             # 한자 2자 이상은 약칭이어도 걸린다 (지시된 기준)
])
def test_find_japanese_leftover_flags_untranslated_japanese(value, flagged):
    findings = sb.find_japanese_leftover(value)
    assert [finding.split("'")[1] for finding in findings] == flagged


@pytest.mark.parametrize("value", [
    "키옥시아(キオクシア)가 투자를 늘린다",                        # 괄호 안 병기
    "니혼게이자이 「半導体」 특집과 『日経新聞』 보도",               # 인용
    "“拡張計画” 이라고 밝혔다, '北上工場' 도 언급",               # 따옴표
    "반도체 투자 #半導体 #キオクシア 확대",                        # 해시태그
    "자세한 내용 https://example.jp/半導体/キオクシア 참고",        # 링크
    "@日本ユーザー 님이 $日本 을 언급",                            # @계정, $티커
    "美 정부와 中 기업, 日 정부의 대응",                            # 한 글자 한자 약칭
    "메모리 가격이 오른다", "", None,
])
def test_find_japanese_leftover_allows_quoted_tags_links_and_single_kanji(value):
    assert sb.find_japanese_leftover(value) == []


def test_japanese_check_is_opt_in_and_other_commands_are_unchanged():
    # 기존 검사(기본값)는 원문에 있는 낱말이면 통과시킨다. restore-source 만 japanese_check=True 로 거른다
    for value in JP_LEFTOVERS:
        assert sb.patched_value_problem("translated_text", value, JA_SRC_FACTORY) is None
        assert sb.find_mixed_script(value, JA_SRC_FACTORY) == []
        problem = sb.patched_value_problem("translated_text", value, JA_SRC_FACTORY, japanese_check=True)
        assert problem and "일본어가 남음" in problem
    assert sb.patched_value_problem("title", "키옥시아(キオクシア) 투자", JA_SRC_FACTORY, japanese_check=True) is None
    assert sb.japanese_leftover_fields({"text": JA_SRC_FACTORY, "translated_text": JP_LEFTOVERS[0], "title": "제목"}) == \
           {"translated_text": ["'半導体' (半導体): 한자 2자 이상"]}


def test_resummarize_rejects_japanese_leftover_and_keeps_old_value(gemini):
    # 원문에 있는 한자어라 find_mixed_script 는 통과하지만, 번역되지 않고 남은 일본어이므로 쓰지 않는다
    gemini.bad_when = lambda n, prompt: True
    gemini.bad_value = JP_LEFTOVERS[1]
    store = FakeStore({D1: [ja_post(1, "ラインを拡張します。" + JA_SRC_FACTORY)]})
    before = store.agg_bytes(D1)

    summary = sb.run_resummarize(store, [(D1, post_url(1))], execute=True)

    assert gemini.count == 3 and store.agg_bytes(D1) == before and summary.exit_code == 1
    [failed] = summary.failed
    assert (failed["reason"], failed["attempts"]) == ("japanese_leftover", 3)
    assert failed["rejected"] == {"translated_text": JP_LEFTOVERS[1]}
    assert failed["japanese_leftover"] == {"translated_text": ["'拡張' (拡張합니다): 한자 2자 이상"]}
    assert "mixed_script" not in failed and "untranslated_quote" not in failed


def test_patch_and_resummarize_post_default_still_accept_japanese_leftover(gemini):
    gemini.bad_when = lambda n, prompt: True
    gemini.bad_value = JP_LEFTOVERS[0]
    result, attempts, reason, _, _ = sb.resummarize_post(raw_post(2, JA_SRC_FACTORY), Counter())
    assert (result["translated_text"], attempts, reason) == (JP_LEFTOVERS[0], 1, None)
    post = agg_post(3, JA_SRC_FACTORY, translated_text="삼성전자의 반도체 생산 라인")
    plan = sb.plan_post_patches(post, [{"ymd": D1, "url": post_url(3), "field": "translated_text",
                                        "old": "반도체", "new": "半導体"}])
    assert plan.status == sb.PLAN_APPLY


def test_restore_japanese_leftover_until_limit_keeps_text(tmp_path, gemini):
    gemini.bad_when = lambda n, prompt: True
    gemini.bad_value = JP_LEFTOVERS[1]
    store = FakeRestoreStore({D1: [en_agg(1, EN_TRANSLATED)]}, {(D1, SJ): [sj_raw(1, EN_TRANSLATED)]})
    agg_bytes, user_bytes = store.agg_bytes(D1), store.user_files[(D1, SJ)]
    source = load_source(tmp_path, {(D1, SJ): [sj_raw(1, JA_SRC_FACTORY)]})

    summary = run_restore(store, source, execute=True)

    assert gemini.count == 3                                                 # 처음 포함 3회
    assert store.agg_bytes(D1) == agg_bytes and store.user_files[(D1, SJ)] == user_bytes   # text 도 그대로
    [failed] = summary.failed
    assert (failed["url"], failed["reason"], failed["attempts"]) == (sj_url(1), "japanese_leftover", 3)
    assert failed["rejected"] == {"translated_text": JP_LEFTOVERS[1]}
    assert failed["japanese_leftover"] == {"translated_text": ["'拡張' (拡張합니다): 한자 2자 이상"]}
    assert summary.exit_code == 1 and summary.dates[D1]["retries"] == 2


def test_restore_japanese_leftover_then_clean_result_is_applied(tmp_path, gemini, caplog):
    # 긴 원문: 첫 시도의 제목에만 일본어가 남아도 그 글 전체를 다시 요약한다
    gemini.bad_when = lambda n, prompt: n == 2
    gemini.bad_value = "北上駅 투자 확대"                 # 원문에 있는 한자어라 기존 검사(find_mixed_script)는 통과한다
    store = FakeRestoreStore({D1: [en_agg(1)]}, {(D1, SJ): [sj_raw(1, EN_TRANSLATED_LONG)]})
    source = load_source(tmp_path, {(D1, SJ): [sj_raw(1, JA_LONG)]})

    summary = run_restore(store, source, execute=True)

    assert summary.exit_code == 0 and summary.failed == [] and gemini.count == 6
    post = store.agg_posts(D1)[0]
    assert post["text"] == JA_LONG and summary_of(post) == ("생성값 4", "생성값 5", "생성값 6")
    assert summary.changed[0]["attempts"] == 2 and summary.dates[D1]["retries"] == 1
    assert "일본어가 남은 결과" in caplog.text and "北上駅" in caplog.text
    assert store.user_posts(D1, SJ)[0]["text"] == JA_LONG


def test_restore_kept_title_summary_are_not_checked_for_japanese(tmp_path, gemini):
    # 원문 250자 미만: 다시 만든 번역만 검사하고, 유지하는 제목·요약에 일본어가 있어도 거르지 않는다
    store = FakeRestoreStore({D1: [en_agg(1, title="半導体 제목", summary="キオクシア 요약")]})
    source = load_source(tmp_path, {(D1, SJ): [sj_raw(1, JA_SHORT)]})

    summary = run_restore(store, source, execute=True)

    post = store.agg_posts(D1)[0]
    assert summary.exit_code == 0 and post["text"] == JA_SHORT and post["translated_text"] == "생성값 1"
    assert (post["title"], post["summary"]) == ("半導体 제목", "キオクシア 요약")


def test_check_only_source_restored_rejects_japanese_leftover_in_generated_fields():
    long_before, short_before = en_agg(1), en_agg(2)
    long_after = dict(long_before, text=JA_LONG, translated_text="새 번역", title="새 제목", summary="새 요약")
    short_after = dict(short_before, text=JA_SHORT, translated_text="새 번역")
    # 원문에 있는 낱말이라 기존 검사(find_mixed_script)는 통과하는 값
    leftover = "키옥시아 이와테의 北上駅 에서 내리면 横手駅 까지 이어진다"
    assert sb.find_mixed_script(leftover, JA_LONG) == []
    for name in ("translated_text", "title", "summary"):
        ok, reason = sb.check_only_source_restored([long_before], [dict(long_after, **{name: leftover})],
                                                   {0: JA_LONG})
        assert ok is False and "일본어가 남음" in reason
    ok, reason = sb.check_only_source_restored([short_before], [dict(short_after, translated_text=leftover)],
                                               {0: JA_SHORT})
    assert ok is False and "일본어가 남음" in reason
    # 괄호 병기는 통과
    assert sb.check_only_source_restored(
        [long_before], [dict(long_after, title="키옥시아(キオクシア) 투자")], {0: JA_LONG}) == (True, None)


def test_restore_reused_values_with_japanese_leftover_are_not_reused(tmp_path, gemini, monkeypatch):
    # 앞 일자 값 재사용도 같은 검사를 거친다: 검사를 건너뛴 값이 캐시에 들어가도 뒤 일자에서는 쓰지 않고 다시 요약한다
    leftover = "키옥시아 이와테의 北上駅 에서 내린다"
    store = FakeRestoreStore({D1: [en_agg(1, EN_TRANSLATED)], D2: [en_agg(1, EN_TRANSLATED)]})
    source = load_source(tmp_path, {(D1, SJ): [sj_raw(1, JA_SHORT)]})
    real = sb.restore_post
    calls = []

    def first_unchecked(stored, src, stats):
        calls.append(stored["url"])
        if len(calls) == 1:
            values = {"translated_text": leftover}
            return sb.build_restored_post(stored, src, values), 1, None, None, None, values
        return real(stored, src, stats)

    monkeypatch.setattr(sb, "restore_post", first_unchecked)
    summary = run_restore(store, source, execute=True)

    assert summary.verify_failed_dates == [D1]                       # 일자 전체 검사가 막는다
    assert store.agg_posts(D1)[0]["text"] == EN_TRANSLATED
    d2 = store.agg_posts(D2)[0]
    assert (d2["text"], d2["translated_text"]) == (JA_SHORT, "생성값 1")    # 캐시 값을 쓰지 않고 다시 요약
    assert len(calls) == 2 and not [item for item in summary.changed if item.get("reused")]


def test_restore_japanese_leftover_failure_does_not_block_other_posts_in_date(tmp_path, gemini):
    # (tester 추가) 일본어가 끝내 남은 글은 그 글만 실패로 남기고 text 도 그대로 둔다.
    # 일자 전체 검사에 기대지 않고 글 단위에서 걸러야 같은 일자의 다른 글이 반영된다
    gemini.bad_when = lambda n, prompt: "拡張" in prompt
    gemini.bad_value = JP_LEFTOVERS[1]
    store = FakeRestoreStore({D1: [en_agg(1, EN_TRANSLATED), en_agg(2, EN_TRANSLATED)]},
                             {(D1, SJ): [sj_raw(1, EN_TRANSLATED), sj_raw(2, EN_TRANSLATED)]})
    original = store.agg_posts(D1)
    source = load_source(tmp_path, {(D1, SJ): [sj_raw(1, JA_SRC_FACTORY), sj_raw(2, JA_SHORT)]})

    summary = run_restore(store, source, execute=True)

    assert summary.uploaded_dates == [D1] and summary.verify_failed_dates == []
    posts = store.agg_posts(D1)
    assert posts[0] == original[0]
    assert (posts[1]["text"], posts[1]["translated_text"]) == (JA_SHORT, "생성값 4")
    assert [(f["url"], f["reason"], f["attempts"]) for f in summary.failed] == [(sj_url(1), "japanese_leftover", 3)]
    assert [p["text"] for p in store.user_posts(D1, SJ)] == [EN_TRANSLATED, JA_SHORT]
    assert summary.dates[D1]["restored"] == 1 and summary.exit_code == 1


# ------------------------------------------------------------------ restore-source: 사람이 검토한 값 (--reviewed-file)

REV_SHORT = "키옥시아 이와테에 가려고 기타카미역에 내리면 거기서 기타카미선이 요코테역까지 뻗어 있다."
REV_LONG = {"translated_text": "검토한 긴 번역입니다", "title": "검토한 제목", "summary": "검토한 요약입니다"}


def reviewed_entry(post_id, **values):
    entry = {"url": sj_url(post_id)}
    entry.update(values)
    return entry


def write_reviewed(tmp_path, items, name="reviewed.json"):
    path = tmp_path / name
    path.write_text(items if isinstance(items, str) else json.dumps(items, ensure_ascii=False), encoding="utf-8")
    return str(path)


def run_reviewed(store, source, items, **kwargs):
    return run_restore(store, source, reviewed=sb.parse_reviewed(items), **kwargs)


def reviewed_report(summary):
    return summary.report_extra["reviewed"]


def test_parse_reviewed_keeps_summary_fields_and_ignores_other_keys():
    reviewed = sb.parse_reviewed([
        {"url": sj_url(1), "translated_text": "번역", "note": "보ッシュ -> 보쉬", "confidence": 1},
        {"url": sj_url(2), "translated_text": "번역 2", "title": "제목", "summary": "요약", "ymd": D1},
    ])
    assert reviewed == {sj_url(1): {"translated_text": "번역"},
                        sj_url(2): {"translated_text": "번역 2", "title": "제목", "summary": "요약"}}
    assert list(reviewed) == [sj_url(1), sj_url(2)]                     # 파일 순서


@pytest.mark.parametrize("items", [
    {"url": "https://x.com/a/status/1", "translated_text": "번역"},                  # 목록이 아님
    [],                                                                          # 빈 목록
    ["https://x.com/a/status/1"],                                                # 항목이 객체가 아님
    [{"translated_text": "번역"}],                                                # url 없음
    [{"url": "", "translated_text": "번역"}],                                     # url 이 빈 문자열
    [{"url": 1, "translated_text": "번역"}],                                      # url 이 문자열이 아님
    [{"url": "https://x.com/a/status/1"}],                                       # translated_text 없음
    [{"url": "https://x.com/a/status/1", "translated_text": ""}],                # translated_text 가 빈 문자열
    [{"url": "https://x.com/a/status/1", "translated_text": None}],              # 값이 문자열이 아님
    [{"url": "https://x.com/a/status/1", "translated_text": "번역", "title": 3}],
    [{"url": "https://x.com/a/status/1", "translated_text": "번역", "summary": None}],
    [{"url": "https://x.com/a/status/1", "translated_text": "번역"},
     {"url": "https://x.com/a/status/1", "translated_text": "다른 번역"}],          # 같은 url 이 두 번
])
def test_parse_reviewed_rejects_bad_format(items):
    with pytest.raises(ValueError):
        sb.parse_reviewed(items)


@pytest.mark.parametrize("content", [
    json.dumps({"url": "x", "translated_text": "번역"}),
    json.dumps([]),
    json.dumps([{"url": "https://x.com/a/status/1"}]),
    json.dumps([{"url": "https://x.com/a/status/1", "translated_text": ""}]),
    json.dumps([{"url": "https://x.com/a/status/1", "translated_text": "a"},
                {"url": "https://x.com/a/status/1", "translated_text": "b"}]),
    '[{"url": ',                                                                 # JSON 형식 오류
    None,                                                                        # 파일 없음
])
def test_main_restore_source_rejects_bad_reviewed_file_before_gcs(tmp_path, gemini, content):
    store = FakeRestoreStore({D1: [en_agg(1)]})
    root = write_source(tmp_path, {(D1, SJ): [sj_raw(1, JA_LONG)]})
    path = str(tmp_path / "missing.json") if content is None else write_reviewed(tmp_path, content)
    with pytest.raises(SystemExit) as exc:
        sb.main(["restore-source", "--source-dir", root, "--reviewed-file", path, "--execute"], store=store)
    assert exc.value.code == 2                                               # 다른 인자 오류와 같은 종료 코드
    assert store.calls == [] and gemini.count == 0


def test_reviewed_file_option_only_for_restore_source():
    with pytest.raises(SystemExit):
        sb.build_parser().parse_args(["resummarize", "--targets", "t.txt", "--reviewed-file", "r.json"])


def test_restore_reviewed_short_post_writes_only_translated_text(tmp_path, gemini):
    # 번역만 글: translated_text 만 쓰고, 파일의 title·summary 는 적용하지 않고 보고한다. Gemini 를 부르지 않는다
    store = FakeRestoreStore({D1: [en_agg(1)]}, {(D1, SJ): [sj_raw(1, EN_TRANSLATED_LONG)]})
    original = store.agg_posts(D1)[0]
    source = load_source(tmp_path, {(D1, SJ): [sj_raw(1, JA_SHORT)]})
    items = [reviewed_entry(1, translated_text=REV_SHORT, title="검토 제목", summary="검토 요약", note="메모")]

    summary = run_reviewed(store, source, items, execute=True)

    assert gemini.count == 0 and summary.gemini_calls == 0 and summary.exit_code == 0
    post = store.agg_posts(D1)[0]
    assert post == dict(original, text=JA_SHORT, translated_text=REV_SHORT)
    assert (post["title"], post["summary"]) == ("영어 제목 1", "영어 요약 1") and list(post) == list(original)
    assert store.user_posts(D1, SJ)[0]["text"] == JA_SHORT
    agg_changed = [item for item in summary.changed if item["file"] == "summarized_posts_agg.json"]
    assert [(c["url"], c["fields"], c["source"], c["attempts"]) for c in agg_changed] == [
        (sj_url(1), ["translated_text"], "reviewed", 0)]
    assert agg_changed[0]["unapplied_fields"] == ["title", "summary"]
    item = next(i for i in summary.items if i["file"] == "summarized_posts_agg.json")
    assert (item["source"], item["review_check"], item["result"]) == ("reviewed", "ok", "restored")
    report = reviewed_report(summary)
    assert report["unapplied_fields"] == [{"date": D1, "url": sj_url(1), "fields": ["title", "summary"]}]
    assert report["totals"] == {"entries": 1, "target_urls": 1, "targets": 1, "check_ok": 1, "check_failed": 0,
                                "restored": 1, "unapplied": 1, "unused": 0}
    assert report["unused"] == []
    assert "note" not in json.dumps(summary.changed, ensure_ascii=False)


def test_restore_reviewed_long_post_writes_three_fields(tmp_path, gemini):
    store = FakeRestoreStore({D1: [en_agg(1, EN_TRANSLATED)]}, {(D1, SJ): [sj_raw(1, EN_TRANSLATED)]})
    original = store.agg_posts(D1)[0]
    source = load_source(tmp_path, {(D1, SJ): [sj_raw(1, JA_LONG)]})

    summary = run_reviewed(store, source, [reviewed_entry(1, **REV_LONG)], execute=True)

    assert gemini.count == 0 and summary.exit_code == 0
    post = store.agg_posts(D1)[0]
    assert post == dict(original, text=JA_LONG, **REV_LONG)
    assert list(post) == list(original) + ["title", "summary"]           # 없던 키는 기존 키 뒤에
    assert store.user_posts(D1, SJ)[0]["text"] == JA_LONG
    [changed] = [c for c in summary.changed if c["file"] == "summarized_posts_agg.json"]
    assert changed["fields"] == ["translated_text", "title", "summary"] and "unapplied_fields" not in changed
    assert reviewed_report(summary)["unapplied_fields"] == []


@pytest.mark.parametrize("missing", ["title", "summary"])
def test_restore_reviewed_long_post_incomplete_is_failed(tmp_path, gemini, missing):
    store = FakeRestoreStore({D1: [en_agg(1)]}, {(D1, SJ): [sj_raw(1, EN_TRANSLATED_LONG)]})
    agg_bytes, user_bytes = store.agg_bytes(D1), store.user_files[(D1, SJ)]
    source = load_source(tmp_path, {(D1, SJ): [sj_raw(1, JA_LONG)]})
    values = {key: value for key, value in REV_LONG.items() if key != missing}

    summary = run_reviewed(store, source, [reviewed_entry(1, **values)], execute=True)

    assert gemini.count == 0                                               # Gemini 로 대신 만들지 않는다
    assert store.agg_bytes(D1) == agg_bytes and store.user_files[(D1, SJ)] == user_bytes
    [failed] = summary.failed
    assert (failed["url"], failed["reason"], failed["source"], failed["attempts"]) == \
           (sj_url(1), "reviewed_incomplete", "reviewed", 0)
    assert failed["missing_fields"] == [missing]
    assert summary.exit_code == 1 and summary.dates[D1]["result"] == "no_change"
    assert ops_count(store, "upload_agg") == 0 and ops_count(store, "upload_user_posts") == 0


JA_FACTORY_SHORT = "半導体の生産ラインを拡張する計画です。キオクシアは北上工場に投資する。"


@pytest.mark.parametrize("source_text, values, reason, detail_key", [
    (JA_SHORT, {"translated_text": JA_RESULT}, "non_korean", "non_korean"),
    (JA_SHORT, {"translated_text": "보ッシュ의 투자가 이어진다"}, "mixed_script", "mixed_script"),
    (JA_SHORT, {"translated_text": "자본主义 경제가 이어진다"}, "mixed_script", "mixed_script"),
    (JA_FACTORY_SHORT, {"translated_text": "삼성전자의 半導体 생산 라인이 확장됩니다"}, "japanese_leftover", "japanese_leftover"),
    (JA_LONG, dict(REV_LONG, title="北上駅の投資計画"), "non_korean", "non_korean"),
])
def test_restore_reviewed_quality_failure_is_not_retried(tmp_path, gemini, source_text, values, reason, detail_key):
    stored_text = EN_TRANSLATED_LONG if len(source_text) >= 250 else EN_TRANSLATED
    store = FakeRestoreStore({D1: [en_agg(1, stored_text), en_agg(2, EN_TRANSLATED)]},
                             {(D1, SJ): [sj_raw(1, stored_text), sj_raw(2, EN_TRANSLATED)]})
    original = store.agg_posts(D1)
    source = load_source(tmp_path, {(D1, SJ): [sj_raw(1, source_text), sj_raw(2, JA_SHORT)]})

    summary = run_reviewed(store, source, [reviewed_entry(1, **values)], execute=True)

    assert gemini.count == 1                                                # 검토 파일에 없는 2 만 Gemini 로
    posts = store.agg_posts(D1)
    assert posts[0] == original[0]                                          # text 도 그대로
    assert (posts[1]["text"], posts[1]["translated_text"]) == (JA_SHORT, "생성값 1")
    assert [p["text"] for p in store.user_posts(D1, SJ)] == [stored_text, JA_SHORT]
    [failed] = summary.failed
    assert (failed["url"], failed["reason"], failed["attempts"], failed["source"]) == (sj_url(1), reason, 0, "reviewed")
    assert failed["rejected"] == values and failed[detail_key]
    assert summary.dates[D1]["retries"] == 0 and summary.exit_code == 1
    item = next(i for i in summary.items if i["url"] == sj_url(1) and i["file"] == "summarized_posts_agg.json")
    assert (item["review_check"], item["result"]) == (reason, "failed")
    [check] = [c for c in reviewed_report(summary)["checks"] if c["url"] == sj_url(1)]
    assert check["check"] == reason and check[detail_key] and check["result"] == "failed"
    waiting = [i for i in summary.items if i["class"] == "waiting_agg"]
    assert [(i["file"], i["url"]) for i in waiting] == [(f"{SJ}_posts.json", sj_url(1))]


@pytest.mark.parametrize("value", ["영어에서 옮긴 번역 1", "   "])
def test_restore_reviewed_post_level_check_failure(tmp_path, gemini, value):
    # 저장된 번역과 같은 값, 공백뿐인 값은 반영 전 검사(check_only_source_restored)에 걸린다
    store = FakeRestoreStore({D1: [en_agg(1, EN_TRANSLATED)]}, {(D1, SJ): [sj_raw(1, EN_TRANSLATED)]})
    agg_bytes, user_bytes = store.agg_bytes(D1), store.user_files[(D1, SJ)]
    source = load_source(tmp_path, {(D1, SJ): [sj_raw(1, JA_SHORT)]})

    summary = run_reviewed(store, source, [reviewed_entry(1, translated_text=value)], execute=True)

    assert gemini.count == 0
    assert store.agg_bytes(D1) == agg_bytes and store.user_files[(D1, SJ)] == user_bytes
    [failed] = summary.failed
    assert failed["reason"] == "check_failed" and failed["detail"] and failed["source"] == "reviewed"


def test_restore_reviewed_check_cannot_be_bypassed(tmp_path, gemini, monkeypatch):
    # 글 단위 검사를 통과하더라도 일자 전체 검사(check_only_source_restored)는 그대로 거친다
    store = FakeRestoreStore({D1: [en_agg(1, EN_TRANSLATED), long_post(2)]})
    agg_bytes = store.agg_bytes(D1)
    real = sb.check_only_source_restored
    seen = []

    def reject_date_level(original, updated, changed):
        seen.append(len(original))
        if len(original) > 1:
            return False, "test"
        return real(original, updated, changed)

    monkeypatch.setattr(sb, "check_only_source_restored", reject_date_level)
    source = load_source(tmp_path, {(D1, SJ): [sj_raw(1, JA_SHORT)]})

    summary = run_reviewed(store, source, [reviewed_entry(1, translated_text=REV_SHORT)], execute=True)

    assert 1 in seen and 2 in seen
    assert summary.verify_failed_dates == [D1] and store.agg_bytes(D1) == agg_bytes


def test_restore_reviewed_same_post_in_two_date_folders(tmp_path, gemini):
    store = FakeRestoreStore({D1: [en_agg(1)], D2: [en_agg(1)]},
                             {(D1, SJ): [sj_raw(1, EN_TRANSLATED_LONG)], (D2, SJ): [sj_raw(1, EN_TRANSLATED_LONG)]})
    source = load_source(tmp_path, {(D1, SJ): [sj_raw(1, JA_LONG)]})

    preview = run_reviewed(store, source, [reviewed_entry(1, **REV_LONG)])
    assert preview.dates[D1]["expected_calls"] == preview.dates[D2]["expected_calls"] == 0

    summary = run_reviewed(store, source, [reviewed_entry(1, **REV_LONG)], execute=True)

    assert gemini.count == 0 and summary.exit_code == 0 and summary.uploaded_dates == [D1, D2]
    for ymd in (D1, D2):
        post = store.agg_posts(ymd)[0]
        assert post["text"] == JA_LONG and summary_of(post) == tuple(REV_LONG.values())
        assert store.user_posts(ymd, SJ)[0]["text"] == JA_LONG
    assert reviewed_report(summary)["totals"]["targets"] == 2
    assert reviewed_report(summary)["totals"]["target_urls"] == 1
    assert not [c for c in summary.changed if c.get("reused")]


def test_restore_reviewed_values_not_used_for_non_targets(tmp_path, gemini):
    """
    1: 이미 원문 (번역을 덮어쓰지 않음), 2: 공백류만 다름, 3: 원문에 가나 없음(건너뜀), 4: 입력 폴더에 없음,
    5: 입력 폴더에는 있지만 범위 안 누적 파일에 없음(사용자별 파일에만), 6: 범위 밖 일자에만 있음, 7: 다른 계정(--usernames 밖)
    """
    store = FakeRestoreStore({D1: [en_agg(1, JA_SHORT), en_agg(2, JA_SHORT + "\n"), en_agg(3)],
                              D3: [en_agg(6, EN_TRANSLATED)]},
                             {(D1, SJ): [sj_raw(5, EN_TRANSLATED)]})
    agg_bytes = store.agg_bytes(D1)
    root = write_source(tmp_path, {(D1, SJ): [sj_raw(1, JA_SHORT), sj_raw(2, JA_SHORT), sj_raw(3, EN_TRANSLATED + " x"),
                                              sj_raw(5, JA_SHORT), sj_raw(6, JA_SHORT)],
                                   (D1, MEMS): [raw_post(7, JA_SHORT, MEMS)]})
    source = sb.load_source_dir(root, (SJ,))
    items = [reviewed_entry(n, translated_text=f"검토한 번역 {n}") for n in (1, 2, 3, 4, 5, 6)]
    items.append({"url": post_url(7, MEMS), "translated_text": "검토한 번역 7"})

    summary = run_reviewed(store, source, items, execute=True, end_ymd=D2)

    assert gemini.count == 0 and summary.changed == [c for c in summary.changed if c["file"] == f"{SJ}_posts.json"]
    assert store.agg_bytes(D1) == agg_bytes                                 # 이미 원문인 글의 번역도 그대로
    assert store.user_posts(D1, SJ)[0]["text"] == JA_SHORT                  # 사용자별 파일은 기존 규칙 그대로
    unused = {(u["url"], u["reason"]) for u in reviewed_report(summary)["unused"]}
    assert unused == {(sj_url(1), "already_source"), (sj_url(2), "whitespace_only"), (sj_url(3), "no_kana"),
                      (sj_url(4), "not_in_source"), (sj_url(5), "not_found_in_agg"), (sj_url(6), "not_found_in_agg"),
                      (post_url(7, MEMS), "not_in_source")}
    assert reviewed_report(summary)["totals"]["unused"] == 7
    assert reviewed_report(summary)["totals"]["targets"] == 0
    assert not [i for i in summary.items if i.get("source")]


def test_restore_reviewed_and_gemini_in_one_run(tmp_path, gemini):
    store = FakeRestoreStore({D1: [en_agg(1, EN_TRANSLATED), en_agg(2, EN_TRANSLATED), en_agg(3)]},
                             {(D1, SJ): [sj_raw(1, EN_TRANSLATED), sj_raw(2, EN_TRANSLATED)]})
    source = load_source(tmp_path, {(D1, SJ): [sj_raw(1, JA_SHORT), sj_raw(2, JA_SHORT + "二"), sj_raw(3, JA_LONG)]})

    summary = run_reviewed(store, source, [reviewed_entry(2, translated_text=REV_SHORT)], execute=True)

    assert summary.exit_code == 0 and gemini.count == 1 + 3 and summary.gemini_calls == 4
    posts = store.agg_posts(D1)
    assert [p["translated_text"] for p in posts] == ["생성값 1", REV_SHORT, "생성값 2"]
    sources = {c["url"]: c.get("source") for c in summary.changed if c["file"] == "summarized_posts_agg.json"}
    assert sources == {sj_url(1): None, sj_url(2): "reviewed", sj_url(3): None}
    assert [p["text"] for p in store.user_posts(D1, SJ)] == [JA_SHORT, JA_SHORT + "二"]


def test_restore_reviewed_preview_checks_without_writes(tmp_path, gemini):
    # 1: 검토 값 통과(번역만, title 은 적용하지 않음), 2: 검토 값이 검사에 걸림, 3: Gemini 대상, 4: 쓰지 않는 검토 값(이미 원문)
    store = FakeRestoreStore({D1: [en_agg(1, EN_TRANSLATED), en_agg(2, EN_TRANSLATED), en_agg(3), en_agg(4, JA_SHORT)]},
                             {(D1, SJ): [sj_raw(1, EN_TRANSLATED), sj_raw(2, EN_TRANSLATED)]})
    agg_bytes, user_bytes = store.agg_bytes(D1), store.user_files[(D1, SJ)]
    source = load_source(tmp_path, {(D1, SJ): [sj_raw(1, JA_SHORT), sj_raw(2, JA_SHORT + "二"), sj_raw(3, JA_LONG),
                                               sj_raw(4, JA_SHORT)]})
    items = [reviewed_entry(1, translated_text=REV_SHORT, title="검토 제목"),
             reviewed_entry(2, translated_text="보ッシュ의 투자"),
             reviewed_entry(4, translated_text="검토한 번역 4")]

    summary = run_reviewed(store, source, items)

    assert gemini.count == 0 and summary.gemini_calls == 0
    assert store.agg_bytes(D1) == agg_bytes and store.user_files[(D1, SJ)] == user_bytes
    assert ops_count(store, "backup_agg") == ops_count(store, "upload_agg") == 0
    assert ops_count(store, "upload_user_posts") == 0
    row = summary.dates[D1]
    assert row["expected_calls"] == 3 and row["result"] == "preview"        # 검토 값을 쓰는 글은 세지 않는다
    assert row["user_targets"] == 1 and row["user_waiting_agg"] == 1        # 검사에 걸릴 2 는 사용자별 파일도 그대로
    assert summary.failed == [] and summary.exit_code == 0                  # 미리보기는 종료 코드에 반영하지 않음
    report = reviewed_report(summary)
    checks = {c["url"]: c for c in report["checks"]}
    assert checks[sj_url(1)]["check"] == "ok" and "result" not in checks[sj_url(1)]
    assert checks[sj_url(2)]["check"] == "mixed_script" and checks[sj_url(2)]["mixed_script"]
    assert report["unapplied_fields"] == [{"date": D1, "url": sj_url(1), "fields": ["title"]}]
    assert report["unused"] == [{"url": sj_url(4), "reason": "already_source", "dates": [D1]}]
    assert report["totals"] == {"entries": 3, "target_urls": 2, "targets": 2, "check_ok": 1, "check_failed": 1,
                                "restored": 0, "unapplied": 1, "unused": 1}


def test_restore_reviewed_failure_does_not_count_toward_stop_rules(tmp_path, gemini, monkeypatch):
    # 검토 값이 걸린 것은 Gemini 실패가 아니므로 연속 실패 수·쿨다운 중단에 넣지 않는다
    monkeypatch.setattr(sb, "MAX_CONSECUTIVE_FAILURES", 1)
    store = FakeRestoreStore({D1: [en_agg(1, EN_TRANSLATED), en_agg(2, EN_TRANSLATED)]})
    source = load_source(tmp_path, {(D1, SJ): [sj_raw(1, JA_SHORT), sj_raw(2, JA_SHORT + "二")]})

    summary = run_reviewed(store, source, [reviewed_entry(1, translated_text=JA_RESULT)], execute=True)

    assert summary.stop_reason is None and gemini.count == 1
    assert store.agg_posts(D1)[1]["text"] == JA_SHORT + "二"


def test_restore_without_reviewed_has_no_reviewed_report(tmp_path, gemini):
    store, source = basic_case(tmp_path)
    summary = run_restore(store, source, execute=True)
    assert "reviewed" not in summary.report_extra
    assert not [i for i in summary.items if "source" in i or "review_check" in i]
    assert not [c for c in summary.changed if "source" in c]


def test_main_restore_source_with_reviewed_file_report(tmp_path, gemini):
    store = FakeRestoreStore({D1: [en_agg(1), en_agg(2, EN_TRANSLATED)]}, {(D1, SJ): [sj_raw(1, EN_TRANSLATED_LONG)]})
    root = write_source(tmp_path, {(D1, SJ): [sj_raw(1, JA_LONG), sj_raw(2, JA_SHORT)]})
    path = write_reviewed(tmp_path, [reviewed_entry(1, **REV_LONG), reviewed_entry(9, translated_text="없는 글")])

    assert sb.main(["restore-source", "--source-dir", root, "--reviewed-file", path, "--execute"], store=store) == 0

    assert gemini.count == 1                                                # 2 만 Gemini 로
    assert summary_of(store.agg_posts(D1)[0]) == tuple(REV_LONG.values())
    _, reports = read_reports(Path(sb.LOCAL_WORK_DIR), "restore-source")
    report = reports[0]
    assert report["reviewed_file"] == path
    assert report["reviewed"]["totals"]["restored"] == 1
    assert report["reviewed"]["unused"] == [{"url": sj_url(9), "reason": "not_in_source"}]
    assert [(i["url"], i["source"]) for i in report["items"] if i.get("source")] == [(sj_url(1), "reviewed")]
    assert [c["source"] for c in report["changed"] if c.get("source")] == ["reviewed"]


def test_main_restore_source_without_reviewed_file_report_keys(tmp_path, gemini):
    store = FakeRestoreStore({D1: [en_agg(1)]})
    root = write_source(tmp_path, {(D1, SJ): [sj_raw(1, JA_LONG)]})
    assert sb.main(["restore-source", "--source-dir", root], store=store) == 0
    _, reports = read_reports(Path(sb.LOCAL_WORK_DIR), "restore-source")
    assert "reviewed_file" not in reports[0] and "reviewed" not in reports[0]


# ------------------------------------------------------------------ restore-source 검토 값: 검증 보강

@pytest.mark.parametrize("items", [
    5,                                                   # 최상위가 수 (목록이 아님)
    True,                                                # 최상위가 참/거짓
    [5],                                                 # 항목이 수
    [None],                                              # 항목이 null
    [["https://x.com/a/status/1", "번역"]],               # 항목이 목록
])
def test_parse_reviewed_rejects_non_container_values_with_value_error(items):
    # 목록·객체 검사가 없으면 TypeError 가 나 main 이 인자 오류(종료 코드 2)로 거부하지 못하고 예외로 끝난다
    with pytest.raises(ValueError):
        sb.parse_reviewed(items)


@pytest.mark.parametrize("content", ["5", "[5]", "[null]", '"https://x.com/a/status/1"'])
def test_main_restore_source_rejects_non_container_reviewed_file(tmp_path, gemini, content):
    store = FakeRestoreStore({D1: [en_agg(1)]})
    root = write_source(tmp_path, {(D1, SJ): [sj_raw(1, JA_LONG)]})
    path = write_reviewed(tmp_path, content)
    with pytest.raises(SystemExit) as exc:
        sb.main(["restore-source", "--source-dir", root, "--reviewed-file", path, "--execute"], store=store)
    assert exc.value.code == 2
    assert store.calls == [] and gemini.count == 0


def test_main_restore_source_rejects_empty_reviewed_file_path(tmp_path, gemini):
    # 셸 변수가 비어 --reviewed-file "" 가 되면 옵션을 무시하고 Gemini 로 처리하지 않고 인자 오류로 거부한다
    store = FakeRestoreStore({D1: [en_agg(1)]})
    before = store.agg_bytes(D1)
    root = write_source(tmp_path, {(D1, SJ): [sj_raw(1, JA_LONG)]})
    with pytest.raises(SystemExit) as exc:
        sb.main(["restore-source", "--source-dir", root, "--reviewed-file", "", "--execute"], store=store)
    assert exc.value.code == 2
    assert store.calls == [] and gemini.count == 0
    assert store.agg_bytes(D1) == before


def test_main_restore_source_rejects_empty_reviewed_file_path_in_preview(tmp_path, gemini, capsys):
    # --execute 없이(미리보기)도 빈 경로는 무시하지 않고 인자 오류로 거부한다. 저장소·Gemini 호출 0, 오류 문구에 옵션 이름
    store = FakeRestoreStore({D1: [en_agg(1)]})
    before = store.agg_bytes(D1)
    root = write_source(tmp_path, {(D1, SJ): [sj_raw(1, JA_LONG)]})
    with pytest.raises(SystemExit) as exc:
        sb.main(["restore-source", "--source-dir", root, "--reviewed-file", ""], store=store)
    assert exc.value.code == 2
    assert "검토 값 파일을 읽지 못했습니다" in capsys.readouterr().err
    assert store.calls == [] and gemini.count == 0
    assert store.agg_bytes(D1) == before


def test_restore_reviewed_two_folders_keep_each_folders_other_values(tmp_path, gemini):
    # 두 일자 폴더의 사본은 그 폴더의 글로 따로 만든다. 앞 폴더에서 만든 글을 뒤 폴더에 그대로 넣지 않는다
    d2_image = ["https://pbs.twimg.com/media/d2.jpg"]
    store = FakeRestoreStore({D1: [en_agg(1, EN_TRANSLATED)], D2: [dict(en_agg(1, EN_TRANSLATED), image_urls=d2_image)]},
                             {(D1, SJ): [sj_raw(1, EN_TRANSLATED)], (D2, SJ): [sj_raw(1, EN_TRANSLATED)]})
    before = {ymd: store.agg_posts(ymd)[0] for ymd in (D1, D2)}
    source = load_source(tmp_path, {(D1, SJ): [sj_raw(1, JA_SHORT)]})

    summary = run_reviewed(store, source, [reviewed_entry(1, translated_text=REV_SHORT)], execute=True)

    assert gemini.count == 0 and summary.exit_code == 0 and summary.uploaded_dates == [D1, D2]
    for ymd in (D1, D2):
        assert store.agg_posts(ymd)[0] == dict(before[ymd], text=JA_SHORT, translated_text=REV_SHORT)
    assert store.agg_posts(D2)[0]["image_urls"] == d2_image and store.agg_posts(D1)[0]["image_urls"] == []
    checks = reviewed_report(summary)["checks"]
    assert [(c["date"], c["check"], c["result"]) for c in checks] == [(D1, "ok", "restored"), (D2, "ok", "restored")]


@pytest.mark.parametrize("failing", [D1, D2])
def test_restore_reviewed_failure_in_one_folder_does_not_use_gemini_in_other(tmp_path, gemini, failing):
    # 한 폴더의 사본만 검사에 걸리면(저장된 번역이 검토 값과 같음) 그 폴더만 실패로 남긴다.
    # 다른 폴더는 같은 검토 값을 쓰고, 걸린 폴더도 Gemini 로 대신 만들지 않는다. 사용자별 파일은 걸린 폴더만 그대로
    passing = D2 if failing == D1 else D1
    aggs = {passing: [en_agg(1, EN_TRANSLATED)], failing: [en_agg(1, EN_TRANSLATED, translated_text=REV_SHORT)]}
    store = FakeRestoreStore(aggs, {(D1, SJ): [sj_raw(1, EN_TRANSLATED)], (D2, SJ): [sj_raw(1, EN_TRANSLATED)]})
    failing_agg, failing_user = store.agg_bytes(failing), store.user_files[(failing, SJ)]
    source = load_source(tmp_path, {(D1, SJ): [sj_raw(1, JA_SHORT)]})
    # 번역만 글: 파일의 title·summary 는 적용하지 않으므로 저장된 글에 없던 키도 생기지 않는다
    items = [reviewed_entry(1, translated_text=REV_SHORT, title="검토 제목", summary="검토 요약")]

    summary = run_reviewed(store, source, items, execute=True)

    assert gemini.count == 0 and summary.gemini_calls == 0
    assert store.agg_bytes(failing) == failing_agg and store.user_files[(failing, SJ)] == failing_user
    post = store.agg_posts(passing)[0]
    assert (post["text"], post["translated_text"]) == (JA_SHORT, REV_SHORT)
    assert "title" not in post and "summary" not in post
    assert store.user_posts(passing, SJ)[0]["text"] == JA_SHORT
    [failed] = summary.failed
    assert (failed["date"], failed["reason"], failed["source"], failed["attempts"]) == (failing, "check_failed", "reviewed", 0)
    assert summary.exit_code == 1 and summary.stop_reason is None
    checks = {c["date"]: c for c in reviewed_report(summary)["checks"]}
    assert (checks[passing]["check"], checks[passing]["result"]) == ("ok", "restored")
    assert (checks[failing]["check"], checks[failing]["result"]) == ("check_failed", "failed")
    waiting = [(i["date"], i["file"]) for i in summary.items if i["class"] == "waiting_agg"]
    assert waiting == [(failing, f"{SJ}_posts.json")]


def test_restore_reviewed_agg_conflict_keeps_user_file_then_rerun(tmp_path, gemini):
    # 검토 값을 쓴 누적 파일을 올리지 못하면 사용자별 파일도 그대로 둔다. 다시 실행하면 함께 처리되고, 그다음은 쓰지 않는다
    store = FakeRestoreStore({D1: [en_agg(1, EN_TRANSLATED)]}, {(D1, SJ): [sj_raw(1, EN_TRANSLATED)]})
    agg_bytes, user_bytes = store.agg_bytes(D1), store.user_files[(D1, SJ)]
    source = load_source(tmp_path, {(D1, SJ): [sj_raw(1, JA_SHORT)]})
    items = [reviewed_entry(1, translated_text=REV_SHORT)]
    store.conflict_dates.add(D1)

    first = run_reviewed(store, source, items, execute=True)

    assert gemini.count == 0 and first.conflict_dates == [D1] and first.exit_code == 1
    assert store.agg_bytes(D1) == agg_bytes and store.user_files[(D1, SJ)] == user_bytes
    assert ops_count(store, "upload_user_posts") == 0
    [check] = reviewed_report(first)["checks"]
    assert (check["check"], check["result"]) == ("ok", "not_uploaded")
    assert reviewed_report(first)["totals"]["restored"] == 0

    store.conflict_dates.clear()
    second = run_reviewed(store, source, items, execute=True)

    assert second.exit_code == 0 and gemini.count == 0
    assert store.agg_posts(D1)[0]["translated_text"] == REV_SHORT
    assert store.user_posts(D1, SJ)[0]["text"] == JA_SHORT
    assert reviewed_report(second)["totals"]["restored"] == 1

    uploads = ops_count(store, "upload_agg") + ops_count(store, "upload_user_posts")
    third = run_reviewed(store, source, items, execute=True)

    assert ops_count(store, "upload_agg") + ops_count(store, "upload_user_posts") == uploads   # 쓰기 0
    assert third.exit_code == 0 and gemini.count == 0
    assert reviewed_report(third)["unused"] == [{"url": sj_url(1), "reason": "already_source", "dates": [D1]}]


# ------------------------------------------------------------------ config.json 부재 시 지연 초기화 동작

def test_main_non_gemini_commands_and_preview_succeed_without_config_json(tmp_path, monkeypatch):
    """config.json 이 없고 client 가 None 이어도 fix-korean --execute, patch --execute, summarize 미리보기는 exit_code 0 으로 완료된다."""
    no_config_home = tmp_path / "no_config_home"
    no_config_home.mkdir()
    monkeypatch.setattr(tweet_summarizer, "client", None)
    monkeypatch.setattr(tweet_summarizer, "pjt_home_path", str(no_config_home))

    # 1) fix-korean --execute
    ko_store = FakeStore({D1: [agg_post(1, KO, translated_text="이미 한국어입니다.")]})
    assert sb.main(["fix-korean", "--execute"], store=ko_store) == 0
    assert ko_store.agg_posts(D1)[0]["translated_text"] == ""
    assert len(ko_store.ops("upload_agg", D1)) == 1

    # 2) patch --execute
    patch_store = FakeStore({D1: [broken_post(1)]})
    patches_path = write_patches(tmp_path, fix_all(D1, 1))
    assert sb.main(["patch", "--patches", patches_path, "--execute"], store=patch_store) == 0
    assert len(patch_store.ops("upload_agg", D1)) == 1

    # 3) summarize 미리보기 (--execute 없음)
    preview_store = FakeStore({D1: []}, {(D1, KAKA): [raw_post(10, EN, KAKA)]})
    assert sb.main(["summarize", "--usernames", KAKA], store=preview_store) == 0
    assert preview_store.ops("upload_agg") == []
    _, reports = read_reports(Path(sb.LOCAL_WORK_DIR), "summarize")
    assert reports[-1]["exit_code"] == 0 and reports[-1]["totals"]["expected_calls"] == 1


def test_main_summarize_execute_fails_with_gemini_config_error_without_config_json(tmp_path, monkeypatch, caplog):
    """config.json 이 없을 때 summarize --execute 는 GeminiConfigError 로 즉시 중단되며 GCS 업로드 없이 보고서에 exception 을 남긴다."""
    no_config_home = tmp_path / "no_config_home"
    no_config_home.mkdir()
    monkeypatch.setattr(tweet_summarizer, "client", None)
    monkeypatch.setattr(tweet_summarizer, "pjt_home_path", str(no_config_home))

    store = FakeStore({D1: [long_post(1, user="other")]}, {(D1, KAKA): [raw_post(10, EN, KAKA)]})
    before = store.agg_bytes(D1)
    caplog.set_level("ERROR", logger=sb.logger.name)

    exit_code = sb.main(["summarize", "--execute", "--usernames", KAKA], store=store)

    assert exit_code == 1
    assert store.ops("upload_agg") == []
    assert store.agg_bytes(D1) == before
    _, reports = read_reports(Path(sb.LOCAL_WORK_DIR), "summarize")
    assert len(reports) == 1
    assert reports[0]["exit_code"] == 1 and reports[0]["stop_reason"] == "exception"
    assert any(
        r.exc_info is not None and isinstance(r.exc_info[1], GeminiConfigError)
        for r in caplog.records
    )


# ==================================================================
# 용어 자동 교정과 품질 검사 (summarize, resummarize)
# ==================================================================

SEMI = "semi_journal_jp"
JA_TERMS = "Rapidus（ラピダス）とキオクシアは、京セラのセラミックとデータセンター向けのメモリーを使う。ブロードコムも参加。"   # 15~249자
JA_TERMS_LONG = JA_TERMS * 5                                                                              # 250자 이상
HEADER_LEFT = "【TDK、太陽誘電異例の協業 AI特需가 흔드는 전자부품업계】"
HEADER_LEFT_POST = HEADER_LEFT + "\n\nTDK가 다른 회사와 협업에 나섰다. 전자부품 수요가 크게 늘고 있다."      # 전체로는 한국어


def answers(gemini, *values):
    """Gemini 응답을 호출 순서대로 정한다. 정한 것보다 더 부르면 FakeGemini 의 기본값("생성값 n")"""
    def pick(n, prompt):
        if n > len(values):
            return False
        gemini.bad_value = values[n - 1]
        return True
    gemini.bad_when = pick


def semi_store(text=JA_TERMS, count=1):
    return FakeStore({D1: [long_post(900, user="other")]},
                     {(D1, SEMI): [raw_post(i, text, SEMI) for i in range(1, count + 1)]})


@pytest.mark.parametrize("value, flagged", [
    (HEADER_LEFT + "\n\nTDK가 협업에 나섰다.", ["'の'"]),
    ("\"AlN은 세계 최초로 반도체화에 성공한,いわば(말하자면) NTT발 반도체다\"라고 한다", ["'い'"]),
    ("“성공한 いわば NTT발”", ["'い'"]),
    ("‘키옥시아의 メモリ 사업’", ["'メ'"]),
    ("「공장을 する」 『공장을 する』", ["'す'", "'す'"]),
    ("[르네사스, 반도체の 설계]", ["'の'"]),
    ("【キオクシア、AIメモリーで韓国勢の代替狙う】\n키옥시아는 26일", ["【キオクシア"]),        # 줄 처음의 머리글 전체가 일본어
    ("첫 줄\n  【半導体増産】 둘째 줄", ["【半導体増産】"]),
    ("[キオクシア(키옥시아)] 투자", ["["]),
    ("【키옥시아 “메모리の 증산”】", ["'の'"]),                                                # 안쪽 인용은 한 번만
])
def test_find_untranslated_quote_flags_leftover_japanese(value, flagged):
    findings = sb.find_untranslated_quote(value, JA_TERMS)
    assert len(findings) == len(flagged), findings
    assert all(finding.startswith(head) for finding, head in zip(findings, flagged)), findings


@pytest.mark.parametrize("value", [
    "'原'은 'はる'로 읽는다", "지명은 “はる”, 「はる」, 【はる】라고 쓴다",                       # 한글이 없는 인용
    "【키옥시아(キオクシア), 증산】", "“키옥시아（キオクシア）가 증산”",                          # 안쪽 괄호의 병기
    "【키옥시아 'キオクシア' 증산】", "「『はる』라고 읽는다」",                                   # 안쪽의 다른 인용
    "【삼성・SK, 증산ー투자】",                                                                  # 가운뎃점·줄표로 쓴 기호
    "“자세한 내용 #キオクシア @キオクシア https://a.jp/キオクシア 참고”",
    "Moore's 법칙은 'はる'라고 읽는 'なつ'와 다르다",                                             # 영어 소유격은 따옴표가 아니다
    "본문 중간의 【半導体】 표기", "【NVIDIA GTC 2026】", "【키옥시아, 太陽誘電와 협력】",
    "키옥시아가 메모리를 증산한다", "", None,
])
def test_find_untranslated_quote_allows_normal_text(value):
    assert sb.find_untranslated_quote(value, JA_TERMS) == []


def test_find_untranslated_quote_chinese_header_needs_japanese_source():
    # 한자만 있는 머리글은 원문이 일본어일 때만 본다 (중국어 계정의 글이 다시 요청되지 않도록)
    assert sb.find_untranslated_quote("【半導体増産】 소식", "【半導体増産】中国企業在擴產") == []
    assert len(sb.find_untranslated_quote("【半導体増産】 소식", "【半導体増産】を発表")) == 1


def test_new_quote_check_is_not_used_by_patch_and_restore_source(tmp_path, gemini):
    source = "【TDK、太陽誘電異例の協業】" + JA_TERMS
    assert sb.find_mixed_script(HEADER_LEFT_POST, source) == []                  # 기존 검사의 판정은 그대로
    assert len(sb.find_untranslated_quote(HEADER_LEFT_POST, source)) == 1
    assert sb.patched_value_problem("translated_text", HEADER_LEFT_POST, source) is None
    # restore-source 는 용어도 고치지 않고 글 전체를 다시 요청한다
    answers(gemini, "라피ダス가 증산한다", "라피다스가 증산한다")
    store = FakeRestoreStore({D1: [en_agg(1, "Rapidus uses ceramic parts from Kyocera.", translated_text="번역")]})
    summary = run_restore(store, load_source(tmp_path, {(D1, SJ): [sj_raw(1, JA_TERMS)]}), execute=True)
    assert gemini.count == 2 and summary.failed == [] and summary.auto_fixes == []
    assert store.agg_posts(D1)[0]["translated_text"] == "라피다스가 증산한다"


def test_summarize_fixes_broken_terms_without_another_request(gemini, tmp_path):
    answers(gemini, "라피ダス은 브ロードコム(브로드コム)과 협력한다. 키옥시아(キオクシア)도 참여한다.")
    store = semi_store()

    assert sb.main(["summarize", "--execute", "--usernames", SEMI], store=store) == 0

    assert gemini.count == 1
    assert store.agg_posts(D1)[1] == raw_post(
        1, JA_TERMS, SEMI, translated_text="라피더스는 브로드컴과 협력한다. 키옥시아(キオクシア)도 참여한다.")
    paths, [report] = read_reports(Path(sb.LOCAL_WORK_DIR), "summarize")
    where = {"date": D1, "url": post_url(1, SEMI), "field": "translated_text"}
    assert report["auto_fixes"] == [{**where, "before": "라피ダス은", "after": "라피더스는"},
                                    {**where, "before": "브ロードコム(브로드コム)과", "after": "브로드컴과"}]
    assert report["auto_fix_count"] == 2 and report["retries"] == 0 and report["quality_flagged"] == []
    assert "flagged_targets_file" not in report and list(paths[0].parent.glob("*.txt")) == []
    assert report["dates"][D1]["auto_fixes"] == 2 and report["totals"]["auto_fixes"] == 2


def test_summarize_requests_only_flagged_fields_again(gemini):
    # 번역은 교정으로 해결, 제목은 일본어라 다시 요청, 요약은 통과 -> 호출 3 + 1
    answers(gemini, "세라ミック를 쓴다", "キオクシアとラピダスが協業", "요약", "키옥시アと 협업", "키옥시아와 라피다스의 협업")
    store = semi_store(JA_TERMS_LONG)

    summary = sb.run_summarize(store, [D1], [SEMI], execute=True)

    assert gemini.count == 5 == summary.gemini_calls                     # 3 + 제목 2번
    assert all("title" in prompt for prompt in gemini.prompts[3:])
    post = store.agg_posts(D1)[1]
    assert list(post) == DAILY_KEY_ORDER
    assert (post["translated_text"], post["title"], post["summary"]) == ("세라믹을 쓴다", "키옥시아와 라피더스의 협업", "요약")
    assert summary.dates[D1]["retries"] == 2 and summary.quality_flagged == [] and summary.exit_code == 0
    assert [fix["field"] for fix in summary.auto_fixes] == ["translated_text", "title"]


def test_summarize_quote_check_requests_again(gemini):
    answers(gemini, HEADER_LEFT, "【TDK, 태양유전과 협업】")
    store = semi_store()
    summary = sb.run_summarize(store, [D1], [SEMI], execute=True)
    assert gemini.count == 2 and summary.quality_flagged == []
    assert store.agg_posts(D1)[1]["translated_text"] == "【TDK, 태양유전과 협업】"


def test_summarize_flagged_until_limit_stores_least_flagged_value(gemini, caplog):
    # 끝까지 걸리면 가장 적게 걸린 값을 저장하고 목록에 남긴다. 종료 코드는 0
    answers(gemini, "번역", "도쿄일렉ตร론과 블룸버グ", "요약", "키옥시아와 블룸버グ", "日本語のままの題名")
    store = semi_store(JA_TERMS_LONG)

    assert sb.main(["summarize", "--execute", "--usernames", SEMI], store=store) == 0

    assert gemini.count == 3 + 2
    post = store.agg_posts(D1)[1]
    assert (post["translated_text"], post["title"], post["summary"]) == ("번역", "키옥시아와 블룸버グ", "요약")
    paths, [report] = read_reports(Path(sb.LOCAL_WORK_DIR), "summarize")
    [flagged] = report["quality_flagged"]
    assert (flagged["date"], flagged["url"], flagged["user"], flagged["attempts"]) == (D1, post_url(1, SEMI), SEMI, 3)
    assert list(flagged["fields"]) == ["title"] and flagged["fields"]["title"]["reason"] == "mixed_script"
    assert ["グ" in finding for finding in flagged["fields"]["title"]["findings"]] == [True]
    assert report["exit_code"] == 0 and report["failed"] == [] and report["retries"] == 2
    assert report["dates"][D1]["quality_flagged"] == 1 and report["dates"][D1]["added"] == 1
    # 걸린 글은 WARNING 로그와 resummarize --targets 에 넣을 수 있는 파일로도 남는다
    warnings = [record.getMessage() for record in caplog.records if record.levelname == "WARNING"]
    assert any(post_url(1, SEMI) in line and D1 in line and "title" in line and "グ" in line for line in warnings)
    path = Path(report["flagged_targets_file"])
    assert path.parent == paths[0].parent and path.name == paths[0].stem + "_targets.txt"
    assert sb.read_targets_file(str(path)) == [(D1, post_url(1, SEMI))]


def test_summarize_least_flagged_prefers_korean_and_first_value(gemini):
    # 한국어가 아닌 값은 걸린 곳 수와 관계없이 가장 나쁘고, 같은 정도면 먼저 나온 값을 쓴다
    answers(gemini, "日本語の訳文です", "블룸버グ, 도쿄일렉ตร론", "인텔グ, 도쿄일렉ตร론")
    store = semi_store()
    summary = sb.run_summarize(store, [D1], [SEMI], execute=True)
    assert gemini.count == 3
    assert store.agg_posts(D1)[1]["translated_text"] == "블룸버グ, 도쿄일렉ตร론"
    assert len(summary.quality_flagged[0]["fields"]["translated_text"]["findings"]) == 2


def test_summarize_does_not_store_partly_fixed_japanese_as_korean(gemini):
    # 번역되지 않은 일본어 제목에서 용어만 한글로 바뀌면 한자가 남아도 검사를 통과할 수 있으므로 고치지 않는다
    terms = sb.tweet_term_fix.load_terms()
    source = "キオクシア、増産投資。" + JA_TERMS
    assert sb.fix_summary_value("キオクシア、増産投資", source, terms) == ("キオクシア、増産投資", [])
    assert sb.fix_summary_value("キオクシア、NVIDIA", source, terms)[0] == "키옥시아、NVIDIA"
    answers(gemini, "キオクシア、増産投資", "키옥시아, 증산 투자")
    store = semi_store(source)
    sb.run_summarize(store, [D1], [SEMI], execute=True)
    assert gemini.count == 2 and store.agg_posts(D1)[1]["translated_text"] == "키옥시아, 증산 투자"


def test_summarize_api_failure_on_second_request_is_a_failure(gemini):
    # 다시 요청하다 API 가 실패하면 기존 규칙대로 저장하지 않는다. 다시 실행하면 그 글만 처리된다
    answers(gemini, "日本語の訳文です", API_ERR, "번역 2")
    store = semi_store(count=2)

    first = sb.run_summarize(store, [D1], [SEMI], execute=True)

    assert first.failed == [{"date": D1, "url": post_url(1, SEMI), "user": SEMI}] and first.exit_code == 1
    assert first.quality_flagged == [] and gemini.count == 3
    assert [p["url"] for p in store.agg_posts(D1)[1:]] == [post_url(2, SEMI)]
    second = sb.run_summarize(store, [D1], [SEMI], execute=True)
    assert second.exit_code == 0 and gemini.count == 4 and len(store.agg_posts(D1)) == 3


def test_summarize_cooldown_on_second_request_stops(gemini):
    answers(gemini, "日本語の訳文です")
    gemini.block_when = lambda n, prompt: n == 2
    store = semi_store(count=3)
    summary = sb.run_summarize(store, [D1], [SEMI], execute=True)
    assert summary.stop_reason == "gemini_cooldown" and gemini.count == 2
    assert len(store.agg_posts(D1)) == 1 and store.ops("upload_agg") == []


def test_summarize_conflict_does_not_report_fixes_or_flagged(gemini):
    # 올리지 못한 일자의 값은 저장되지 않았으므로 대상 파일·교정 내역에 넣지 않는다
    answers(gemini, "라피ダス", "블룸버グ에", "블룸버グ에", "블룸버グ에")
    store = semi_store(count=2)
    store.conflict_dates.add(D1)
    summary = sb.run_summarize(store, [D1], [SEMI], execute=True)
    assert summary.conflict_dates == [D1]
    assert summary.auto_fixes == [] and summary.quality_flagged == []


def test_summarize_other_languages_are_unchanged(gemini):
    # 영어·중국어·한국어 원문의 정상 결과는 다시 요청하지 않고 값도 그대로다
    chinese = "【快讯】中芯国际（SMIC）将在上海扩建半导体工厂，预计明年投产。"
    values = ["\"엔비디아(NVIDIA)의 Blackwell\" 출하가 늘고 있다", "【속보】 SMIC(중신궈지, 中芯国际)가 상하이 공장을 증설한다", "제목", "요약"]
    answers(gemini, *values)
    store = FakeStore({D1: []}, {(D1, KAKA): [raw_post(1, EN, KAKA), raw_post(2, chinese, KAKA), raw_post(3, KO_LONG, KAKA)]})
    summary = sb.run_summarize(store, [D1], [KAKA], execute=True)
    assert gemini.count == 4 and summary.quality_flagged == [] and summary.auto_fixes == []
    posts = store.agg_posts(D1)
    assert [post["translated_text"] for post in posts] == [values[0], values[1], ""]
    assert (posts[2]["title"], posts[2]["summary"]) == ("제목", "요약")


def test_summarize_korean_source_keeps_empty_translation_when_title_is_requested_again(gemini):
    answers(gemini, "Korean title", "요약", "한국어 제목")
    store = FakeStore({D1: []}, {(D1, KAKA): [raw_post(1, KO_LONG, KAKA)]})
    summary = sb.run_summarize(store, [D1], [KAKA], execute=True)
    [post] = store.agg_posts(D1)
    assert (post["translated_text"], post["title"], post["summary"]) == ("", "한국어 제목", "요약")
    assert gemini.count == 3 and summary.exit_code == 0


def test_summarize_preview_does_not_check_or_write(gemini):
    store = semi_store(JA_TERMS_LONG)
    assert sb.main(["summarize", "--usernames", SEMI], store=store) == 0
    paths, [report] = read_reports(Path(sb.LOCAL_WORK_DIR), "summarize")
    assert gemini.count == 0 and report["totals"]["expected_calls"] == 3
    assert (report["retries"], report["auto_fix_count"], report["quality_flagged"]) == (0, 0, [])
    assert list(paths[0].parent.glob("*.txt")) == []


def test_resummarize_fixes_broken_terms_and_reports(tmp_path, gemini):
    ymd = old_ymd()
    answers(gemini, "라피ダス와 라피다스를 확인", "키엔스 アップル")
    store = FakeStore({ymd: [ja_post(1, JA_TERMS)]})
    path = write_targets(tmp_path, f"{ymd} {post_url(1)}\n")

    assert sb.main(["resummarize", "--targets", path, "--execute"], store=store) == 0

    assert gemini.count == 1
    assert store.agg_posts(ymd)[0]["translated_text"] == "라피더스와 라피더스를 확인"
    _, [report] = read_reports(Path(sb.LOCAL_WORK_DIR), "resummarize")
    assert report["changed"][0]["new"] == {"translated_text": "라피더스와 라피더스를 확인"}
    assert [(fix["before"], fix["after"]) for fix in report["auto_fixes"]] == [("라피ダス와", "라피더스와"), ("라피다스를", "라피더스를")]
    assert report["auto_fix_count"] == 2 and report["retries"] == 0 and "quality_flagged" not in report


def test_resummarize_untranslated_quote_until_limit_keeps_old_value(gemini):
    answers(gemini, "번역", HEADER_LEFT_POST, "요약", HEADER_LEFT_POST, HEADER_LEFT_POST)
    store = FakeStore({D1: [ja_post(1, JA_TERMS_LONG)]})
    before = store.agg_bytes(D1)

    summary = sb.run_resummarize(store, [(D1, post_url(1))], execute=True)

    assert gemini.count == 3 + 1 + 1 and store.agg_bytes(D1) == before
    [failed] = summary.failed
    assert (failed["reason"], failed["attempts"]) == ("untranslated_quote", 3)
    rejected = dict(failed["rejected"])
    assert "太陽誘電異例の協業 AI特需가" in rejected.pop("title")                    # 줄바꿈은 process_posts 가 정리한다
    assert rejected == {"translated_text": "번역", "summary": "요약"}
    assert list(failed["untranslated_quote"]) == ["title"] and "mixed_script" not in failed
    assert summary.auto_fixes == [] and summary.exit_code == 1


def test_check_only_fields_resummarized_rejects_untranslated_quote():
    original = [ja_post(1, JA_TERMS)]
    ok, reason = sb.check_only_fields_resummarized(original, [dict(original[0], translated_text=HEADER_LEFT_POST)], {0})
    assert ok is False and "인용·머리글" in reason


@pytest.mark.parametrize("content", ["{", "{}", '{"terms": [{"ja": ["アイ"]}]}', None])
def test_main_rejects_bad_terms_file_before_gcs(tmp_path, gemini, monkeypatch, content):
    path = tmp_path / "terms.json"
    if content is not None:
        path.write_text(content, encoding="utf-8")
    real = sb.tweet_term_fix.load_terms
    monkeypatch.setattr(sb.tweet_term_fix, "load_terms", lambda: real(str(path)))
    targets = write_targets(tmp_path, f"{D1} {post_url(1)}\n")
    store = semi_store()
    for argv in (["summarize", "--execute"], ["resummarize", "--targets", targets]):
        with pytest.raises(SystemExit) as exc:
            sb.main(argv, store=store)
        assert exc.value.code == 2
    assert store.calls == [] and gemini.count == 0
    assert sb.main(["fix-korean"], store=store) == 0                     # 용어 목록을 쓰지 않는 명령은 그대로 동작한다


def test_run_report_is_written_even_if_flagged_targets_file_fails(gemini):
    answers(gemini, "블룸버グ에", "블룸버グ에", "블룸버グ에")
    store = semi_store()
    started_at = sb.dt.datetime(2026, 12, 22, 1, 2, 3)
    summary = sb.run_summarize(store, [D1], [SEMI], execute=True)
    args = sb.build_parser().parse_args(["summarize", "--execute"])
    # 대상 파일과 같은 이름의 폴더가 있어 쓰지 못하는 경우
    (Path(sb.LOCAL_WORK_DIR) / "reports" / "20261222_010203_summarize_targets.txt").mkdir(parents=True)
    path = sb.write_run_report(args, summary, started_at)
    report = json.loads(Path(path).read_text(encoding="utf-8"))
    assert report["flagged_targets_file"] is None and len(report["quality_flagged"]) == 1


@pytest.mark.parametrize("value", ["“【キオクシア】 소식”", "【米】 소식", "【키옥시아(キオクシア(Kioxia)) 증산】"])
def test_find_untranslated_quote_boundaries(value):
    assert sb.find_untranslated_quote(value, JA_TERMS) == []


def test_value_problem_counts_both_checks():
    problem = sb.find_value_problem("블룸버グ는 “성공한 いわば 반도체”라고 전했다", JA_TERMS)
    assert problem["reason"] == "mixed_script" and len(problem["findings"]) == 2


def test_resummarize_reason_prefers_non_korean_and_conflict_reports_no_fixes(gemini):
    answers(gemini, "번역", *["블룸버グ에", "日本語の要約です"] * 3)
    store = FakeStore({D1: [ja_post(1, JA_TERMS_LONG)]})
    summary = sb.run_resummarize(store, [(D1, post_url(1))], execute=True)
    assert summary.failed[0]["reason"] == "non_korean"

    answers(gemini, *["라피ダス가 증산"] * 20)
    store = FakeStore({D1: [ja_post(1, JA_TERMS)]})
    store.conflict_dates.add(D1)
    summary = sb.run_resummarize(store, [(D1, post_url(1))], execute=True)
    assert summary.conflict_dates == [D1] and summary.auto_fixes == []


# ------------------------------------------------------------------ 일본어가 남음 (summarize, resummarize)

LEFTOVER = "신형 装置 도입으로 생산이 늘었다"
JA_DEVICE = "新型装置の導入で生産が増えた。" + JA_TERMS


@pytest.mark.parametrize("value, source, reason, count", [
    (LEFTOVER, JA_DEVICE, "japanese_leftover", 1),
    ("装置가 늘고 ブロードコム도 새로 참여한다고 밝혔다", JA_DEVICE, "japanese_leftover", 2),
    ("블룸버グ에 따르면 늘었다", JA_DEVICE, "mixed_script", 1),                       # 두 검사가 잡아도 같은 낱말은 한 번만 센다
    ("코일은 우巻き와 같다", "コイルは右巻きです。", "mixed_script", 1),               # 한자는 섞임, 가나는 일본어가 남음
    ("블룸버グ에 따르면 装置 도입이 늘었다", JA_DEVICE, "mixed_script", 2),
    ("【TDK의 협업】\n“성공한 いわば 반도체”와 装置 도입", JA_DEVICE, "untranslated_quote", 2),
    ("日本語のままの題名", JA_DEVICE, "non_korean", 1),
    ("美·日 정부와 中 기업의 협력", JA_DEVICE, None, 0),                               # 한 글자 한자 약칭
    ("신형 장치(装置)와 키옥시아(キオクシア), 「装置」 표기", JA_DEVICE, None, 0),     # 병기와 인용
    ("#新型装置 @装置 https://a.jp/装置 참고", JA_DEVICE, None, 0),
])
def test_value_problem_finds_japanese_leftover(value, source, reason, count):
    problem = sb.find_value_problem(value, source)
    assert (problem["reason"], len(problem["findings"])) == (reason, count) if reason else problem is None, problem


@pytest.mark.parametrize("source", ["新型装置的导入使产量增加，中芯国际参与。", "The new 装置 raised output.", "신형 装置 도입", None])
def test_japanese_leftover_is_checked_only_for_japanese_source(source):
    problem = sb.find_value_problem(LEFTOVER, source)
    assert problem is None or problem["reason"] == "mixed_script"           # 원문에 한자어가 없을 때의 기존 판정뿐이다
    if source:
        assert problem is None


def test_summarize_requests_only_field_with_japanese_leftover(gemini):
    answers(gemini, "번역", LEFTOVER, "요약", "신형 장치 도입")
    store = semi_store(JA_DEVICE * 5)
    summary = sb.run_summarize(store, [D1], [SEMI], execute=True)
    assert gemini.count == 4 and "title" in gemini.prompts[3] and summary.quality_flagged == []
    post = store.agg_posts(D1)[1]
    assert (post["translated_text"], post["title"], post["summary"]) == ("번역", "신형 장치 도입", "요약")


def test_summarize_japanese_leftover_until_limit_is_stored_and_flagged(gemini):
    # 2번째 값이 가장 적게 걸렸다(1곳). 두 검사가 잡은 같은 곳을 두 번 세면 첫 값(2곳)과 같아져 첫 값을 저장하게 된다
    answers(gemini, "装置와 導入이 크게 늘었다고 한다", "블룸버グ에 따르면", "装置와 導入이 크게 늘었다")
    store = semi_store(JA_DEVICE)
    summary = sb.run_summarize(store, [D1], [SEMI], execute=True)
    assert gemini.count == 3 and summary.exit_code == 0
    assert store.agg_posts(D1)[1]["translated_text"] == "블룸버グ에 따르면"

    answers(gemini, *[""] * 3, *[LEFTOVER] * 3)
    store = semi_store(JA_DEVICE)
    summary = sb.run_summarize(store, [D1], [SEMI], execute=True)
    assert store.agg_posts(D1)[1]["translated_text"] == LEFTOVER and summary.exit_code == 0
    assert summary.quality_flagged[0]["fields"] == {
        "translated_text": {"reason": "japanese_leftover", "findings": ["'装置' (装置): 한자 2자 이상"]}}


def test_summarize_keeps_leftover_words_of_other_languages(gemini):
    # 중국어·영어 원문의 결과는 전과 같이 한 번에 받아들인다
    chinese = "【快讯】中芯国际（SMIC）将在上海扩建半导体工厂，预计明年投产。"
    values = ["中芯国际가 상하이 공장을 증설한다", "Applied Materials 株式会社가 참여한다"]
    answers(gemini, *values)
    store = FakeStore({D1: []}, {(D1, KAKA): [raw_post(1, chinese, KAKA),
                                             raw_post(2, "Applied Materials 株式会社 joined the project.", KAKA)]})
    summary = sb.run_summarize(store, [D1], [KAKA], execute=True)
    assert gemini.count == 2 and summary.quality_flagged == []
    assert [post["translated_text"] for post in store.agg_posts(D1)] == values


def test_resummarize_reason_order_with_japanese_leftover(gemini):
    # 필드마다 사유가 다르면 일본어가 남음은 가장 나중이다
    answers(gemini, "번역", *[LEFTOVER, "日本語の要約です"] * 3)
    store = FakeStore({D1: [ja_post(1, JA_DEVICE * 5)]})
    summary = sb.run_resummarize(store, [(D1, post_url(1))], execute=True)
    [failed] = summary.failed
    assert failed["reason"] == "non_korean"
    assert failed["japanese_leftover"] == {"title": ["'装置' (装置): 한자 2자 이상"]}


# ------------------------------------------------------------------ 금액 대조와 다시 요청할 때의 지시 (summarize, resummarize)

JA_AMOUNT = "韓国の9月の輸出は1209億ドル（約18兆円）だった。" + JA_TERMS
AMOUNT_GUIDE = "1209億ドル = 1,209억 달러; 18兆円 = 18조 엔"


@pytest.mark.parametrize("value, source, reason, count", [
    ("수출은 1209억 달러(약 18조 엔)였다", JA_AMOUNT, None, 0),
    ("수출은 120억 달러(약 18조 엔)였다", JA_AMOUNT, "amount_mismatch", 1),
    ("수출은 120억 달러(약 18조 엔)였다", "South Korea's exports were $120.9 billion in September.", None, 0),   # 일본어 원문만 본다
    ("블룸버グ에 따르면 120억 달러", JA_AMOUNT, "mixed_script", 2),                       # 사유는 앞의 것, 걸린 곳은 모두
    ("신형 装置 수출은 120억 달러", JA_DEVICE + JA_AMOUNT, "japanese_leftover", 2),
    ("수출은 120억 달러グ", JA_AMOUNT, "mixed_script", 1),                                 # 같은 낱말은 한 번만 센다
])
def test_value_problem_checks_amounts_last(value, source, reason, count):
    problem = sb.find_value_problem(value, source)
    assert (problem["reason"], len(problem["findings"])) == (reason, count) if reason else problem is None, problem


def test_summarize_fixes_currency_without_another_request(gemini):
    answers(gemini, "라피ダス는 1209억 달러(약 18조 원)를 기록")
    store = semi_store(JA_AMOUNT)
    summary = sb.run_summarize(store, [D1], [SEMI], execute=True)
    assert gemini.count == 1 and summary.quality_flagged == [] and summary.rejected_attempts == []
    assert store.agg_posts(D1)[1]["translated_text"] == "라피더스는 1209억 달러(약 18조 엔)를 기록"
    assert [(fix["before"], fix["after"]) for fix in summary.auto_fixes] == [
        ("라피ダス는", "라피더스는"), ("18조 원)를", "18조 엔)를")]


def test_currency_is_not_fixed_for_other_languages(gemini):
    terms = sb.tweet_term_fix.load_terms()
    assert sb.fix_summary_value("18조 원 규모", "18兆円（約1150億美元）规模", terms) == ("18조 원 규모", [])
    assert sb.fix_summary_value("18조 원 규모", JA_AMOUNT, terms)[0] == "18조 엔 규모"


def test_summarize_requests_wrong_amount_again_with_amounts_of_source(gemini):
    # 제목만 금액이 틀림 -> 제목만 다시 요청하고 원문 금액의 한국어 표기를 덧붙인다
    source = JA_AMOUNT * 5
    answers(gemini, "번역", "수출 120억 달러", "요약", "수출 1,209억 달러")
    store = semi_store(source)

    assert sb.main(["summarize", "--execute", "--usernames", SEMI], store=store) == 0

    assert gemini.count == 4
    first, second = gemini.prompts[1], gemini.prompts[3]
    assert first.endswith(f"\n---\n{tweet_summarizer.KOREAN_ONLY_REMINDER}\n{sb.FIRST_REQUEST_INSTRUCTIONS['title']}")
    assert second == f"{first}\n{sb.RETRY_WRONG_AMOUNTS} In Korean, some of the amounts in the text are: {AMOUNT_GUIDE}"
    assert "120억 달러" not in second.replace("1,209억 달러", "")                         # 직전 답은 넣지 않는다
    assert store.agg_posts(D1)[1]["title"] == "수출 1,209억 달러"
    # 다시 요청해 통과한 글도 시도별 사유가 보고서에 남는다
    _, [report] = read_reports(Path(sb.LOCAL_WORK_DIR), "summarize")
    assert report["retries"] == 1 and report["quality_flagged"] == []
    assert report["rejected_attempts"] == [{
        "date": D1, "url": post_url(1, SEMI), "attempt": 1,
        "fields": {"title": {"reason": "amount_mismatch", "findings": ["'120억 달러' (120억 달러): 원문에 없는 금액"]}}}]


@pytest.mark.parametrize("text, value, expected", [
    (JA_AMOUNT, "韓国の輸出は1209億ドル", sb.RETRY_JAPANESE_ANSWER),
    (JA_AMOUNT, "South Korea exports", sb.RETRY_NON_KOREAN_ANSWER),
    (EN, "メモリ価格は上がる", sb.RETRY_NON_KOREAN_ANSWER),
    (JA_AMOUNT, "블룸버グ에 따르면", sb.RETRY_BROKEN_WORDS),
    (JA_AMOUNT, HEADER_LEFT_POST, sb.RETRY_BROKEN_WORDS),
    (JA_AMOUNT, "신형 装置 도입", sb.RETRY_BROKEN_WORDS),
    (EN, "블룸버グ에 따르면", sb.RETRY_BROKEN_WORDS),
    (JA_AMOUNT, "블룸버グ에 따르면 54조원",
     f"{sb.RETRY_BROKEN_WORDS}\n{sb.RETRY_WRONG_AMOUNTS} In Korean, some of the amounts in the text are: {AMOUNT_GUIDE}"),
    (JA_TERMS, "라피더스는 5억 엔을 투자", sb.RETRY_WRONG_AMOUNTS),                         # 원문에 금액이 없으면 안내할 것도 없다
])
def test_retry_instruction_matches_reason(gemini, text, value, expected):
    answers(gemini, value, "번역")
    store = FakeStore({D1: []}, {(D1, SEMI): [raw_post(1, text, SEMI)]})
    sb.run_summarize(store, [D1], [SEMI], execute=True)
    assert gemini.count == 2 and gemini.prompts[1] == f"{gemini.prompts[0]}\n{expected}"


def test_retry_instruction_follows_last_answer(gemini):
    # 지시는 직전 답의 사유를 따르고, 통과한 필드는 다시 요청하지 않는다
    answers(gemini, "번역", "日本語のままの題名", "수출 120억 달러", "수출 120억 달러", "수출 1209억 달러", "블룸버グ에")
    store = semi_store(JA_AMOUNT * 5)
    summary = sb.run_summarize(store, [D1], [SEMI], execute=True)
    title, summary_prompt = gemini.prompts[1], gemini.prompts[2]
    amounts = f"{sb.RETRY_WRONG_AMOUNTS} In Korean, some of the amounts in the text are: {AMOUNT_GUIDE}"
    assert gemini.prompts[3:] == [f"{title}\n{sb.RETRY_JAPANESE_ANSWER}", f"{summary_prompt}\n{amounts}", f"{title}\n{amounts}"]
    assert [(item["attempt"], {name: problem["reason"] for name, problem in item["fields"].items()})
            for item in summary.rejected_attempts] == [
        (1, {"title": "non_korean", "summary": "amount_mismatch"}), (2, {"title": "amount_mismatch"}), (3, {"title": "mixed_script"})]
    assert summary.gemini_calls == 6 and summary.dates[D1]["retries"] == 2
    # 끝까지 걸린 제목은 한 곳만 걸린 값 중 먼저 나온 것
    assert store.agg_posts(D1)[1]["title"] == "수출 120억 달러" and len(summary.quality_flagged) == 1


def test_summarize_unclear_yuan_is_requested_again_without_guide(gemini):
    # 나라 이름 없는 元 은 통화를 고치지도 안내하지도 않는다
    answers(gemini, "매출은 3000억 원", "매출은 3000억 대만달러")
    store = semi_store("TSMCの売上は3000億元だった。" + JA_TERMS)
    summary = sb.run_summarize(store, [D1], [SEMI], execute=True)
    assert gemini.prompts == [gemini.prompts[0], f"{gemini.prompts[0]}\n{sb.RETRY_WRONG_AMOUNTS}"]
    assert store.agg_posts(D1)[1]["translated_text"] == "매출은 3000억 대만달러"
    assert summary.auto_fixes == [] and summary.quality_flagged == []


def test_api_failure_after_wrong_amount_keeps_first_rejection(gemini):
    answers(gemini, "수출 120억 달러", API_ERR)
    store = semi_store(JA_AMOUNT)
    summary = sb.run_summarize(store, [D1], [SEMI], execute=True)
    assert summary.failed == [{"date": D1, "url": post_url(1, SEMI), "user": SEMI}] and summary.exit_code == 1
    assert [(item["attempt"], item["fields"]["translated_text"]["reason"]) for item in summary.rejected_attempts] == [
        (1, "amount_mismatch")]
    assert gemini.count == 2 and len(store.agg_posts(D1)) == 1

    answers(gemini, *[""] * 2, "수출 120억 달러", API_ERR)
    store = FakeStore({D1: [ja_post(1, JA_AMOUNT)]})
    summary = sb.run_resummarize(store, [(D1, post_url(1))], execute=True)
    assert [item["reason"] for item in summary.failed] == ["summary_failed"]
    assert [item["attempt"] for item in summary.rejected_attempts] == [1]


def test_resummarize_wrong_amount_until_limit_keeps_old_value(gemini):
    answers(gemini, *["수출은 120억 달러"] * 3)
    store = FakeStore({D1: [ja_post(1, JA_AMOUNT)]})
    before = store.agg_bytes(D1)
    summary = sb.run_resummarize(store, [(D1, post_url(1))], execute=True)
    [failed] = summary.failed
    findings = {"translated_text": ["'120억 달러' (120억 달러): 원문에 없는 금액"]}
    assert (failed["reason"], failed["attempts"], failed["amount_mismatch"]) == ("amount_mismatch", 3, findings)
    assert store.agg_bytes(D1) == before and gemini.count == 3
    assert [item["attempt"] for item in summary.rejected_attempts] == [1, 2, 3]

    original = [ja_post(1, JA_AMOUNT)]
    ok, reason = sb.check_only_fields_resummarized(original, [dict(original[0], translated_text="수출은 120억 달러")], {0})
    assert ok is False and "amount_mismatch" in reason


def test_amount_check_and_retry_instruction_are_not_used_by_other_commands(tmp_path, gemini):
    value = "수출은 120억 달러(약 18조 원)였다"
    assert sb.patched_value_problem("translated_text", value, JA_AMOUNT) is None
    # restore-source 는 금액을 고치거나 보지 않고, 다시 요청할 때도 같은 프롬프트를 쓴다
    answers(gemini, "日本語の訳文です", value)
    store = FakeRestoreStore({D1: [en_agg(1, "South Korea's exports reached a record.", translated_text="번역")]})
    summary = run_restore(store, load_source(tmp_path, {(D1, SJ): [sj_raw(1, JA_AMOUNT)]}), execute=True)
    assert summary.failed == [] and store.agg_posts(D1)[0]["translated_text"] == value
    assert gemini.count == 2 and gemini.prompts[0] == gemini.prompts[1]
    assert summary.rejected_attempts == [] and summary.auto_fixes == []


# 일본어가 아닌 원문의 금액 자릿수 검사(english_amounts)는 일일 게이트만 쓴다. 원문과 틀린 값은 실제로 저장된 글
EN_AMOUNT = ("Samsung and TSMC alone committing more than $400 Billion to build chips in the USA. \n"
             "AI is the catalyst to re-industrialize America. ")
EN_AMOUNT_WRONG = "삼성과 TSMC 두 회사만 해도 미국 내 반도체 생산에 400억 달러 이상을 투자하기로 했습니다."


def test_english_amount_is_not_checked_by_backfill(gemini, monkeypatch):
    for name in ("TWEET_QUALITY_GATE", "TWEET_EN_AMOUNT_CHECK"):                        # 일일 배치의 환경 변수와 관계없다
        monkeypatch.setenv(name, "on")
    problem = sb.find_value_problem(EN_AMOUNT_WRONG, EN_AMOUNT, "translated_text", english_amounts=True)
    assert problem["reason"] == "amount_mismatch"                                       # 일일 게이트에서는 걸리는 값

    answers(gemini, EN_AMOUNT_WRONG)
    checked = sb.summarize_with_checks(raw_post(1, EN_AMOUNT), Counter(), sb.tweet_term_fix.load_terms())
    assert gemini.count == 1 and checked.post["translated_text"] == EN_AMOUNT_WRONG
    assert (checked.reason, checked.problems, checked.rejections) == (None, {}, [])

    original = [agg_post(1, EN_AMOUNT, translated_text="번역")]
    assert sb.check_only_fields_resummarized(original, [dict(original[0], translated_text=EN_AMOUNT_WRONG)], {0}) == (True, None)


def test_backfill_retry_prompt_does_not_mention_english_amount(gemini):
    # 다른 사유로 걸린 값의 금액이 함께 틀려도 걸린 곳과 재요청 지시에 금액이 없다
    answers(gemini, f"블룸버グ에 따르면 {EN_AMOUNT_WRONG}", EN_AMOUNT_WRONG)
    checked = sb.summarize_with_checks(raw_post(1, EN_AMOUNT), Counter(), sb.tweet_term_fix.load_terms())
    assert gemini.prompts == [gemini.prompts[0], f"{gemini.prompts[0]}\n{sb.RETRY_BROKEN_WORDS}"]
    assert checked.rejections == [{"attempt": 1, "fields": {
        "translated_text": {"reason": "mixed_script", "findings": ["'グ' (블룸버グ에): 한글 바로 뒤의 가나"]}}}]
    assert checked.post["translated_text"] == EN_AMOUNT_WRONG and checked.problems == {}


@pytest.mark.parametrize("gate, amount_check", [("on", "on"), ("check", " ON "), ("off", "off"), ("offf", "offf")])
def test_english_amount_in_long_post_is_not_retried_by_backfill_with_any_environment(gemini, monkeypatch, gate, amount_check):
    """긴 글의 번역·제목·요약이 모두 자릿수가 틀려도 필드마다 한 번만 요청하고, 환경 변수의 값과 관계없이 쓰기 검증을 통과한다."""
    monkeypatch.setenv("TWEET_QUALITY_GATE", gate)
    monkeypatch.setenv("TWEET_EN_AMOUNT_CHECK", amount_check)
    source = EN_AMOUNT * 2                                                              # 250자 이상 (번역·제목·요약)
    values = {"translated_text": EN_AMOUNT_WRONG, "title": "삼성·TSMC, 미국에 400억 달러 투자",
              "summary": "* 삼성과 TSMC가 400억 달러 이상을 투자합니다."}
    for name, value in values.items():
        assert sb.find_value_problem(value, source, name, english_amounts=True)["reason"] == "amount_mismatch"

    answers(gemini, *values.values())
    checked = sb.summarize_with_checks(raw_post(1, source), Counter(), sb.tweet_term_fix.load_terms())

    assert gemini.count == 3 and {name: checked.post[name] for name in values} == values
    assert (checked.attempts, checked.reason, checked.problems, checked.rejections) == (1, None, {}, [])
    assert not any(sb.tweet_summarizer.tweet_quality_check.RETRY_WRONG_AMOUNT_DIGITS in prompt for prompt in gemini.prompts)
    original = [agg_post(1, source, translated_text="번역", title="제목", summary="요약")]
    assert sb.check_only_fields_resummarized(original, [dict(original[0], **values)], {0}) == (True, None)


# ------------------------------------------------------------------ 모델, 첫 요청의 지시, 링크와 약어 (summarize, resummarize)

LINK = "nikkei.com/article/DGXZQO"
JA_LINK = f"【東芝、増産へ】\n\n東芝は増産する。{JA_TERMS}\n\n出典：日本経済新聞\n{LINK}\n…"
KO_NO_LINK = "【도시바, 증산】\n\n도시바는 증산한다.\n\n출처: 니혼게이자이신문"
KO_LINK = f"{KO_NO_LINK}\n{LINK}\n…"
JA_MID_LINK = f"詳しくは {LINK} を参照。{JA_TERMS}"            # 링크가 글 중간에 있어 끝 줄로 되살릴 수 없음
CHECKED_OPTIONS = {"model": "gemini-helium", "thinking_level": "MINIMAL"}


def daily_prompts(text, monkeypatch):
    """일일 배치와 같이 인자 없이 부른 process_posts 의 프롬프트 (지금 대역의 기록은 건드리지 않는다)"""
    fake = FakeGemini()
    with monkeypatch.context() as patched:
        patched.setattr(tweet_summarizer, "call_gemini_api", fake)
        sb.summarize_post(raw_post(1, text), Counter())
    assert fake.options == [{}] * fake.count
    return fake.prompts


JA_PLAN = "東芝は2027年度にも国内で国産CPUを量産する。"            # 国内·国産 과 시기 뒤의 にも 가 모두 있음


@pytest.mark.parametrize("text, fields", [
    (JA_TERMS, ["translated_text"]), (JA_TERMS_LONG, ["translated_text", "title", "summary"]),
    (JA_PLAN + JA_TERMS, ["translated_text"]), (JA_PLAN + JA_TERMS_LONG, ["translated_text", "title", "summary"]),
    (EN_LONG, ["translated_text", "title", "summary"]), (KO_LONG, ["title", "summary"]),
])
def test_only_summarize_and_resummarize_use_other_model_and_first_instruction(tmp_path, gemini, monkeypatch, text, fields):
    daily = daily_prompts(text, monkeypatch)
    extra = f"\n{sb.DOMESTIC_WORDS_INSTRUCTION}\n{sb.AS_EARLY_AS_INSTRUCTION}" if JA_PLAN in text else ""
    expected = [f"{prompt}\n{sb.FIRST_REQUEST_INSTRUCTIONS[name]}{extra}" for prompt, name in zip(daily, fields, strict=True)]

    sb.run_summarize(semi_store(text), [D1], [SEMI], execute=True)
    assert gemini.prompts == expected and gemini.options == [CHECKED_OPTIONS] * len(fields)

    if text != KO_LONG:                                                  # 한국어 원문은 resummarize 대상이 아니다
        gemini.prompts.clear(), gemini.options.clear()
        sb.run_resummarize(FakeStore({D1: [ja_post(1, text)]}), [(D1, post_url(1))], execute=True)
        assert gemini.prompts == expected and gemini.options == [CHECKED_OPTIONS] * len(fields)

    # 나머지 명령은 일일 배치와 같은 프롬프트이고 모델을 정하지 않는다
    gemini.prompts.clear(), gemini.options.clear()
    failed = {name: API_ERR for name in fields}
    if text == KO_LONG:
        failed["translated_text"] = ""
    sb.run_retry_errors(FakeStore({D1: [agg_post(1, text, **failed)]}), [D1], execute=True)
    assert gemini.prompts == daily and gemini.options == [{}] * len(fields)
    if JA_TERMS in text:
        gemini.prompts.clear(), gemini.options.clear()
        store = FakeRestoreStore({D1: [en_agg(1, "Rapidus uses ceramic parts from Kyocera.", translated_text="번역")]})
        run_restore(store, load_source(tmp_path, {(D1, SJ): [sj_raw(1, text)]}), execute=True)
        assert gemini.prompts == daily and gemini.options == [{}] * len(fields)


def test_summarize_sends_model_and_thinking_level_to_sdk(monkeypatch):
    client = MagicMock()
    client.models.generate_content.return_value.text = "라피더스가 증산한다"
    monkeypatch.setattr(tweet_summarizer, "client", client)
    sb.run_summarize(semi_store(), [D1], [SEMI], execute=True)
    kwargs = client.models.generate_content.call_args.kwargs
    assert kwargs["model"] == "gemini-helium"
    assert kwargs["config"].thinking_config.model_dump(exclude_none=True) == {"thinking_level": "MINIMAL"}
    assert tweet_summarizer.GEMINI_MODEL == "gemini-3.5-flash-lite"


def test_first_instruction_mentions_web_address_only_for_translation():
    assert "web address" in sb.FIRST_REQUEST_INSTRUCTIONS["translated_text"]
    assert "web address" not in sb.FIRST_REQUEST_INSTRUCTIONS["title"] + sb.FIRST_REQUEST_INSTRUCTIONS["summary"]
    assert list(sb.FIRST_REQUEST_INSTRUCTIONS) == list(sb.SUMMARY_FIELDS)


@pytest.mark.parametrize("name", ["translated_text", "title", "summary"])
def test_first_instruction_keeps_abbreviations_but_not_names(name):
    keep, names = sb.FIRST_REQUEST_INSTRUCTIONS[name].split(" Write everything else in Korean (Hangul). ")
    for word in ("@account", "AI", "HBM", "DRAM", "HDD", "SK", "TSMC", "XTECH"):
        assert re.search(rf"(?<!\w){word}(?![A-Z])", keep), word
    assert "names" not in keep                                           # 이름은 영문으로 두는 예외가 아니다
    for pair in ("Samsung → 삼성", "NVIDIA → 엔비디아", "Reuters → 로이터", "SK hynix → SK하이닉스"):
        assert pair in names


def test_title_and_summary_instruction_keeps_facts():
    for name in ("title", "summary"):
        assert sb.FIRST_REQUEST_INSTRUCTIONS[name].endswith(
            "Do not state a plan, a review, an estimate, or a possibility as a settled fact (검토한다 must not become 추진한다). "
            "Keep the conditions attached to a record or a comparison (such as 같은 기간 기준), "
            "and never add anything that is not in the text.")
    assert "settled fact" not in sb.FIRST_REQUEST_INSTRUCTIONS["translated_text"]


def added_instructions(source):
    """원문에 따라 덧붙은 지시: "국내"(DOMESTIC_WORDS_INSTRUCTION), "이르면"(AS_EARLY_AS_INSTRUCTION). 세 필드에 똑같이 붙어야 한다"""
    result = sb.first_request_instructions(source)
    assert list(result) == list(sb.SUMMARY_FIELDS)
    [added] = {result[name].removeprefix(sb.FIRST_REQUEST_INSTRUCTIONS[name]) for name in sb.SUMMARY_FIELDS}
    names = {"": [], sb.DOMESTIC_WORDS_INSTRUCTION: ["국내"], sb.AS_EARLY_AS_INSTRUCTION: ["이르면"],
             f"{sb.DOMESTIC_WORDS_INSTRUCTION}\n{sb.AS_EARLY_AS_INSTRUCTION}": ["국내", "이르면"]}
    return names[added.removeprefix("\n")]


@pytest.mark.parametrize("source, added", [
    # 일본을 가리키는 国内·国産·全国 (semi_journal_jp 2026년 원문의 표현)
    ("富士通が国産CPUを開発", ["국내"]), ("国内のAI向けデータセンター", ["국내"]), ("高専機構、全国51校のネットワークを活用", ["국내"]),
    ("日本国内で不足してきた", ["국내"]), ("現在、国内外の20社以上で評価が進んでいる", ["국내"]), ("中国は国産製造装置での製造に意欲", ["국내"]),
    ("韓国国内での大規模なデータセンター", ["국내"]), ("米国内と日本の国内で生産する", ["국내"]),
    # 나라 이름의 끝 글자인 것과 다른 낱말
    ("関税賦課を決定し、米国内での生産を奨励", []), ("中国産半導体が中国外の市場で", []), ("データを自国内で管理する", []),
    ("四国産の部材を使う", []), ("実質国内総生産（GDP）の伸び", []), ("安全国家の取り組み", []), ("海外のメーカーが参入する", []),
    ("韓国内に118兆円を投資する", []), ("同国内で生産する", []), ("両国内の工場", []),
    # 원문에 가나가 없으면 덧붙이지 않는다
    ("国产芯片 国内 国産", []), ("中国国内市场, 全国", []), ("国内 production in Japan", []), ("국내 반도체 전국 51개교", []),
    # 시기 뒤의 にも (2026년 1~11월 원문의 표현)
    ("2027年にも量産が始まる", ["이르면"]), ("2027年度にも回収効率を高めた部材の商用生産に乗り出す", ["이르면"]), ("年内にも稼働へ", ["이르면"]),
    ("2026年内にも開始する", ["이르면"]), ("今期中にも出荷へ", ["이르면"]), ("2027年3月期中にも始める", ["이르면"]), ("来春にも発売", ["이르면"]),
    ("この夏にも、導入を目指す", ["이르면"]), ("10日にも会議を開く", ["이르면"]), ("2026年末にも生産開始", ["이르면"]), ("8月中にも復旧", ["이르면"]),
    ("２０２７年度にも量産", ["이르면"]), ("来年度（2027年度）にも量産", ["이르면"]), ("8月下旬にも合意", ["이르면"]), ("2027年度の後半にも", ["이르면"]),
    ("数カ月後にも発表", ["이르면"]), ("7〜9月期にも黒字化", ["이르면"]), ("月内にも決める", ["이르면"]), ("来年春ごろにも稼働", ["이르면"]),
    ("明日にも発表する", ["이르면"]), ("下期にも出荷する", ["이르면"]), ("30年代にも実用化する", ["이르면"]), ("今週にも発表する", ["이르면"]),
    ("第3四半期にも出荷する", ["이르면"]), ("同月にも稼働する", ["이르면"]), ("年明けにも合意する", ["이르면"]), ("3年以内にも量産する", ["이르면"]),
    # 시기가 아닌 にも
    ("米国にも工場を建てる", []), ("ほかにも3社が参加", []), ("日本にも拠点", []), ("海外にも進出", []), ("初学者にもおすすめ", []),
    ("メモリーにも波及", []), ("来日にも意欲を示す", []), ("この時期にも増産した", []), ("前年同期にも赤字だった", []), ("国内にも工場がある", ["국내"]),
    # 기간의 길이, 정도
    ("交渉は10年にも及ぶ", []), ("3カ月にもわたる停止", []), ("在庫は1日にも満たない", []), ("2027年にもかかわらず", []), ("1年にもなる", []),
    ("2027年度にも国内で量産", ["국내", "이르면"]),
])
def test_first_request_instructions_follow_words_in_source(source, added):
    assert added_instructions(source) == added


def test_first_request_instructions_without_text():
    assert sb.first_request_instructions(None) == sb.first_request_instructions("") == sb.FIRST_REQUEST_INSTRUCTIONS


def test_retry_keeps_instructions_added_for_source(gemini):
    answers(gemini, "블룸버グ에 따르면", "이르면 2027년도에 일본 내에서 일본산 CPU를 양산한다")
    summary = sb.run_summarize(semi_store(JA_PLAN + JA_TERMS), [D1], [SEMI], execute=True)
    first, second = gemini.prompts
    assert first.endswith(f"\n{sb.FIRST_REQUEST_INSTRUCTIONS['translated_text']}\n{sb.DOMESTIC_WORDS_INSTRUCTION}\n{sb.AS_EARLY_AS_INSTRUCTION}")
    assert second == f"{first}\n{sb.RETRY_BROKEN_WORDS}" and summary.quality_flagged == []


def test_full_width_unit_in_source_is_not_requested_again(gemini):
    # 원문의 ３ｐｐｍ 을 ppm 으로 옮긴 맞는 번역을 두 번 다시 요청해 "피피엠"이 되던 것
    answers(gemini, "농도는 3ppm(ppm은 100만분의 1)이고 부지는 47만m²의 공장이다")
    store = semi_store(JA_FULL_WIDTH + JA_TERMS)
    summary = sb.run_summarize(store, [D1], [SEMI], execute=True)
    assert gemini.count == 1 and summary.quality_flagged == [] and summary.auto_fixes == []


@pytest.mark.parametrize("command", ["summarize", "resummarize"])
def test_run_report_and_log_have_model(tmp_path, gemini, caplog, command):
    argv = [command] + (["--targets", write_targets(tmp_path, f"{D1} {post_url(900, 'other')}\n")] if command == "resummarize" else [])
    sb.main(argv, store=semi_store())
    _, [report] = read_reports(Path(sb.LOCAL_WORK_DIR), command)
    assert (report["model"], report["thinking_level"]) == ("gemini-helium", "MINIMAL")
    assert sum("gemini-helium(생각 수준 MINIMAL)" in record.getMessage() for record in caplog.records) == 1


def test_run_report_of_other_commands_has_no_model(gemini):
    sb.main(["fix-korean"], store=semi_store())
    _, [report] = read_reports(Path(sb.LOCAL_WORK_DIR), "fix-korean")
    assert "model" not in report and "thinking_level" not in report


def test_summarize_restores_tail_link_and_acronym_without_another_request(gemini):
    source = JA_LINK.replace("増産する。", "HBMを増産する。")
    answers(gemini, KO_NO_LINK.replace("증산한다", "에이치비엠을 증산한다"))
    store = semi_store(source)

    assert sb.main(["summarize", "--execute", "--usernames", SEMI], store=store) == 0

    assert gemini.count == 1
    assert store.agg_posts(D1)[1]["translated_text"] == KO_LINK.replace("증산한다", "HBM을 증산한다")
    _, [report] = read_reports(Path(sb.LOCAL_WORK_DIR), "summarize")
    assert [(fix["field"], fix["before"], fix["after"]) for fix in report["auto_fixes"]] == [
        ("translated_text", "에이치비엠을", "HBM을"),
        ("translated_text", "출처: 니혼게이자이신문", f"출처: 니혼게이자이신문\n{LINK}\n…")]
    assert report["auto_fix_count"] == 2 and report["rejected_attempts"] == []


def test_summarize_requests_again_with_missing_link(gemini):
    answers(gemini, "자세한 것은 닛케이를 참고", f"자세한 것은 {LINK} 를 참고")
    store = semi_store(JA_MID_LINK)
    summary = sb.run_summarize(store, [D1], [SEMI], execute=True)
    first, second = gemini.prompts
    assert second == f"{first}\n{sb.RETRY_CHANGED_LINKS}\n{LINK}"
    assert gemini.options == [CHECKED_OPTIONS] * 2                                         # 다시 요청할 때도 같은 모델
    assert store.agg_posts(D1)[1]["translated_text"] == f"자세한 것은 {LINK} 를 참고"
    assert summary.quality_flagged == [] and [item["fields"] for item in summary.rejected_attempts] == [
        {"translated_text": {"reason": "link_changed", "findings": [f"'{LINK}': 번역에 없는 원문의 링크"]}}]


def test_retry_instruction_joins_all_reasons(gemini):
    # 낱말이 깨지고 금액과 링크도 틀리면 지시를 모두 덧붙인다. 사유는 앞의 것
    source = f"詳しくは {LINK} を参照。{JA_AMOUNT}"
    answers(gemini, "블룸버グ에 따르면 120억 달러", f"{LINK} 에 따르면 1209억 달러")
    summary = sb.run_summarize(semi_store(source), [D1], [SEMI], execute=True)
    [rejected] = summary.rejected_attempts
    assert rejected["fields"]["translated_text"]["reason"] == "mixed_script"
    assert len(rejected["fields"]["translated_text"]["findings"]) == 3
    assert gemini.prompts[1] == "\n".join([
        gemini.prompts[0], sb.RETRY_BROKEN_WORDS,
        f"{sb.RETRY_WRONG_AMOUNTS} In Korean, some of the amounts in the text are: {AMOUNT_GUIDE}", sb.RETRY_CHANGED_LINKS, LINK])


@pytest.mark.parametrize("value, source, name, reason", [
    (KO_LINK, JA_LINK, "translated_text", None),
    (KO_NO_LINK, JA_LINK, "translated_text", "link_changed"),
    (KO_NO_LINK, JA_LINK, "title", None),                                    # 제목·요약에는 링크가 없어도 된다
    (KO_NO_LINK, JA_LINK, "summary", None),
    (KO_NO_LINK, JA_LINK, None, None),
    ("요약 글 링크", f"Read this post: {LINK}", "translated_text", "link_changed"),       # 원문 언어와 관계없이 본다
    ("", f"{KO_LONG}\n{LINK}", "translated_text", None),                     # 한국어 원문의 빈 번역
    ("東芝は増産する", JA_LINK, "translated_text", "non_korean"),
    (f"{LINK}\n…", f"{LINK}\n…", "translated_text", None),                   # 원문이 링크뿐이면 링크만 옮긴 것이 맞다
    ("nikkei.com/article/DGXZQ0", f"{LINK}\n…", "translated_text", "link_changed"),
    (f"{LINK}\n…", JA_LINK, "translated_text", "non_korean"),
    ("Kioxia", f"{LINK}\n…", "translated_text", "non_korean"),
    ("Kioxia", None, "translated_text", "non_korean"),
    ("수출은 120억 달러", JA_AMOUNT + LINK, "translated_text", "amount_mismatch"),           # 링크는 사유의 맨 뒤
])
def test_value_problem_checks_links_last_and_only_in_translation(value, source, name, reason):
    problem = sb.find_value_problem(value, source, name)
    assert (problem and problem["reason"]) == reason


def test_links_are_not_restored_in_title_or_untranslated_value():
    terms = sb.tweet_term_fix.load_terms()
    assert sb.fix_summary_value(KO_NO_LINK, JA_LINK, terms, "translated_text")[0] == KO_LINK
    assert sb.fix_summary_value(KO_NO_LINK, JA_LINK, terms, "summary") == (KO_NO_LINK, [])
    japanese = "【工場を建てる】\n\n来年から作ると発表した。"                             # 용어 목록에 있는 말이 없는 일본어
    assert sb.fix_summary_value(japanese, f"{japanese}\n{LINK}\n…", terms, "translated_text") == (japanese, [])


def test_acronyms_are_fixed_only_for_japanese_source():
    terms = sb.tweet_term_fix.load_terms()
    assert sb.fix_summary_value("에이치비엠이 늘었다", "HBMが増えた", terms, "title")[0] == "HBM이 늘었다"
    assert sb.fix_summary_value("피에스케이와 협력", "Lam works with PSK", terms, "title") == ("피에스케이와 협력", [])


def test_summarize_korean_source_with_link_is_not_requested_again(gemini):
    answers(gemini, "제목", "요약")
    store = semi_store(f"{KO_LONG}\n{LINK}\n…")
    summary = sb.run_summarize(store, [D1], [SEMI], execute=True)
    assert gemini.count == 2 and summary.quality_flagged == [] and store.agg_posts(D1)[1]["translated_text"] == ""


def test_changed_link_until_limit(gemini):
    # summarize 는 저장하고 목록에 남기며, resummarize 는 기존 값을 둔다
    answers(gemini, *["자세한 것은 닛케이를 참고"] * 6)
    store = semi_store(JA_MID_LINK)
    summary = sb.run_summarize(store, [D1], [SEMI], execute=True)
    assert gemini.count == 3 and summary.exit_code == 0 and len(store.agg_posts(D1)) == 2
    assert summary.quality_flagged[0]["fields"]["translated_text"]["reason"] == "link_changed"

    store = FakeStore({D1: [ja_post(1, JA_MID_LINK)]})
    before = store.agg_bytes(D1)
    summary = sb.run_resummarize(store, [(D1, post_url(1))], execute=True)
    [failed] = summary.failed
    findings = {"translated_text": [f"'{LINK}': 번역에 없는 원문의 링크"]}
    assert (failed["reason"], failed["attempts"], failed["link_changed"]) == ("link_changed", 3, findings)
    assert gemini.count == 6 and store.agg_bytes(D1) == before

    original = [ja_post(1, JA_LINK)]
    assert sb.check_only_fields_resummarized(original, [dict(original[0], translated_text=KO_LINK)], {0}) == (True, None)
    ok, reason = sb.check_only_fields_resummarized(original, [dict(original[0], translated_text=KO_NO_LINK)], {0})
    assert ok is False and "link_changed" in reason


# 끝까지 걸린 번역에서 저장할 값 고르기. 링크 두 개가 글 중간에 있어 되살릴 수 없고, 금액은 1209억 달러 하나다
JA_LINKS_AMOUNT = f"詳しくは {LINK} と news.jp/i/222 を参照。韓国の9月の輸出は1209億ドルだった。"
KO_GOOD = f"자세한 것은 {LINK} 와 news.jp/i/222 를 참조. 수출은 1209억 달러였다."
KO_NO_LINKS = "자세한 것은 기사를 참조. 수출은 1209억 달러였다."                      # 링크 2개가 빠짐
KO_ONE_LINK = KO_GOOD.replace(LINK, "기사")                                           # 링크 1개가 빠짐
KO_WRONG_AMOUNT = KO_GOOD.replace("1209", "120")                                      # 금액 1곳
KO_BROKEN_WORD = f"{KO_GOOD} 블룸버グ"                                                # 낱말 1곳


@pytest.mark.parametrize("values, stored, reason", [
    ([KO_NO_LINKS, KO_WRONG_AMOUNT, KO_WRONG_AMOUNT], KO_NO_LINKS, "link_changed"),   # 빠진 링크가 더 많아도 틀린 금액보다 낫다
    ([KO_WRONG_AMOUNT, KO_WRONG_AMOUNT, KO_NO_LINKS], KO_NO_LINKS, "link_changed"),
    ([KO_WRONG_AMOUNT, KO_ONE_LINK, KO_WRONG_AMOUNT], KO_ONE_LINK, "link_changed"),   # 한 곳씩이면 먼저 나온 것이 아니라 링크만 빠진 것
    ([KO_BROKEN_WORD, KO_NO_LINKS, KO_BROKEN_WORD], KO_NO_LINKS, "link_changed"),
    (["輸出は1209億ドルだった", KO_NO_LINKS, "輸出は1209億ドルだった"], KO_NO_LINKS, "link_changed"),
    ([KO_NO_LINKS, KO_ONE_LINK, KO_NO_LINKS], KO_ONE_LINK, "link_changed"),           # 링크끼리는 적게 빠진 것
    # 다른 것도 걸렸으면 그 수를 먼저 보고, 같을 때만 링크 수를 본다
    ([f"{KO_WRONG_AMOUNT} 블룸버グ", KO_NO_LINKS.replace("1209", "120")] * 2, KO_NO_LINKS.replace("1209", "120"), "amount_mismatch"),
    ([KO_NO_LINKS.replace("1209", "120"), KO_WRONG_AMOUNT, KO_WRONG_AMOUNT], KO_WRONG_AMOUNT, "amount_mismatch"),
    ([KO_WRONG_AMOUNT, KO_BROKEN_WORD, KO_BROKEN_WORD], KO_WRONG_AMOUNT, "amount_mismatch"),   # 금액과 깨진 낱말은 같은 무게
    ([KO_BROKEN_WORD, KO_WRONG_AMOUNT, KO_WRONG_AMOUNT], KO_BROKEN_WORD, "mixed_script"),
])
def test_missing_link_never_loses_to_wrong_amount_or_broken_word(gemini, values, stored, reason):
    answers(gemini, *values)
    store = semi_store(JA_LINKS_AMOUNT)
    summary = sb.run_summarize(store, [D1], [SEMI], execute=True)
    assert gemini.count == 3
    assert store.agg_posts(D1)[1]["translated_text"] == stored
    [flagged] = summary.quality_flagged
    assert flagged["fields"] == {"translated_text": sb.find_value_problem(stored, JA_LINKS_AMOUNT, "translated_text")}
    assert flagged["fields"]["translated_text"]["reason"] == reason


def test_link_check_is_not_used_by_patch_and_restore_source(tmp_path, gemini):
    assert sb.patched_value_problem("translated_text", KO_NO_LINK, JA_LINK, japanese_check=True) is None
    answers(gemini, KO_NO_LINK)
    store = FakeRestoreStore({D1: [en_agg(1, "Toshiba will increase production.", translated_text="번역")]})
    summary = run_restore(store, load_source(tmp_path, {(D1, SJ): [sj_raw(1, JA_LINK)]}), execute=True)
    assert gemini.count == 1 and summary.failed == [] and summary.auto_fixes == []
    assert store.agg_posts(D1)[0]["translated_text"] == KO_NO_LINK
