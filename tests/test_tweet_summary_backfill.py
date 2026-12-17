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

# tweet_summary_backfill 은 tweet_summarizer 를 가져다 쓰고, tweet_summarizer 는 import 시점에
# config.json 의 GEMINI_API_KEY 를 읽고 없으면 sys.exit(1) 한다.
if not os.path.exists(os.path.join(pjt_home_path, 'config.json')):
    pytest.skip("config.json 이 없어 tweet_summarizer 를 import 할 수 없습니다.", allow_module_level=True)

from src.services import tweet_summarizer
from src.services import tweet_image_url_backfill as bf
from src.services import tweet_summary_backfill as sb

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
    call_gemini_api 대역. 프롬프트를 기록하고 호출 순서대로 고유한 값을 돌려준다.
    bad_when(n, prompt) 가 참이면 bad_value, block_when(n, prompt) 가 참이면 쿨다운을 걸고 실패 문구를 돌려준다.
    """

    def __init__(self):
        self.prompts = []
        self.bad_when = lambda n, prompt: False
        self.bad_value = API_ERR
        self.block_when = lambda n, prompt: False

    def __call__(self, prompt):
        self.prompts.append(prompt)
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
