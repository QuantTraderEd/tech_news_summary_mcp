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
    # 긴 글에서 제목만 한국어가 아니어도 그 글 전체를 다시 요약한다
    gemini.bad_when = lambda n, prompt: n == 2
    gemini.bad_value = JA_RESULT
    store = FakeStore({D1: [ja_post(1, JA_LONG)]})

    summary = sb.run_resummarize(store, [(D1, post_url(1))], execute=True)

    assert summary.exit_code == 0 and summary.failed == []
    assert gemini.count == 6 and summary.gemini_calls == 6
    post = store.agg_posts(D1)[0]
    assert (post["translated_text"], post["title"], post["summary"]) == ("생성값 4", "생성값 5", "생성값 6")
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
    ja = ja_post(1, "情ポヨさんが引用した記事によると、工場が止まった。")
    en = agg_post(2, EN_LONG, translated_text="번역 2")
    original = [ja, en]
    assert sb.check_only_fields_resummarized(
        original, [dict(ja, translated_text="情ポヨ가 인용한 기사에 따르면 공장이 멈췄다"), en], {0}) == (True, None)
    ok, reason = sb.check_only_fields_resummarized(
        original, [ja, dict(en, translated_text="情ポヨ가 인용한 기사")], {1})
    assert ok is False and "translated_text" in reason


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
