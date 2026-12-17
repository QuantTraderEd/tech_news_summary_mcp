"""
과거 트윗 요약 보완 배치 (1회성)

GCS 의 일자별 누적 파일(news_data/{yyyymmdd}/summarized_posts_agg.json)을 일일 배치의 요약 규칙에 맞게 고칩니다.
개발 계획서: doc/DEV_PLAN_TWEET_SUMMARY_BACKFILL_20261216.md

명령 (모두 --execute 가 없으면 대상만 세고 GCS 에 쓰지 않는다)
  fix-korean   : 한국어 게시글의 translated_text 를 빈 문자열("")로 바꿉니다. (Gemini 호출 없음)
  retry-errors : 번역·제목·요약 중 API 실패 문구(Error during API call.)가 든 값만 다시 요약해 채웁니다.
  summarize    : {user}_posts.json 에 있고 같은 일자 누적 파일에 없는 게시글을 요약해 누적 파일 끝에 추가합니다.
  resummarize  : 대상 파일(한 줄에 "yyyymmdd url")로 지정한 게시글만 저장된 값을 재사용하지 않고 다시 요약해
                 그 자리의 translated_text·title·summary 를 바꿉니다. 한국어가 아닌 결과는 쓰지 않습니다.
  patch        : 사람이 검토한 수정 목록(JSON, 항목은 {"ymd", "url", "field", "old", "new"})대로 지정한 글의 필드에서
                 old 부분만 new 로 바꿉니다. 한 글의 수정은 전부 적용하거나 전부 적용하지 않습니다. (Gemini 호출 없음)

요약은 일일 배치와 같은 tweet_summarizer.process_posts() 로 합니다. 프롬프트와 길이 기준은 이 파일에 두지 않습니다.

안전장치
  1. 처음 덮어쓰기 전에 원본을 news_data_backup/summary_backfill/{yyyymmdd}/summarized_posts_agg.json 으로 복사합니다.
     백업이 이미 있으면 덮어쓰지 않으므로 이 배치를 하기 전 상태가 남습니다.
  2. 읽은 뒤 다른 실행이 파일을 바꿨으면(generation 불일치) 그 일자는 쓰지 않고 건너뜁니다.
  3. 올리기 전에 명령마다 정해진 변경만 있는지 검사하고, 아니면 올리지 않습니다.
  4. UTC 기준 어제와 오늘 일자는 처리하지 않습니다.
  5. 세 필드 중 하나라도 실패한 게시글은 추가하거나 바꾸지 않습니다. 같은 명령을 다시 실행하면 남은 것만 처리합니다.

GCS 접근은 실행 환경(GCP VM)의 서비스 계정을 씁니다. Gemini API 키는 tweet_summarizer 가 config.json 에서 읽습니다.
"""
import os
import re
import sys
import site
import json
import tempfile
import time
import signal
import logging
import argparse
import unicodedata
import datetime as dt
from collections import Counter
from dataclasses import dataclass, field

src_path = os.path.dirname(__file__)
pjt_home_path = os.path.join(src_path, os.pardir, os.pardir)
pjt_home_path = os.path.abspath(pjt_home_path)
site.addsitedir(pjt_home_path)

from src.services import tweet_summarizer
from src.services.tweet_image_url_backfill import (
    BUCKET_NAME,
    DATA_BASE_PATH,
    AGG_FILE_NAME,
    GcsBackfillStore,
    AggFile,
    AggFormatError,
    ConcurrentModificationError,
    select_dates,
    parse_ymd,
    utc_timestamp,
    parse_agg_bytes,
    serialize_agg,
    save_local_json,
)

# --- 로거 설정 ---
logger = logging.getLogger(__file__)
formatter = logging.Formatter('%(asctime)s [%(levelname)s] %(filename)s %(lineno)d: %(message)s', datefmt='%Y-%m-%d %H:%M:%S')
logger.setLevel(logging.INFO)
stream_log = logging.StreamHandler(sys.stdout)
stream_log.setFormatter(formatter)
logger.addHandler(stream_log)

# --- GCS 경로 ---
BACKUP_BASE_PATH = "news_data_backup/summary_backfill"
# 로컬 작업 폴더 (로그, 실행 보고서)
LOCAL_WORK_DIR = os.path.join(pjt_home_path, "data", "backfill_summary")

# 한국어 원문으로 판별하는 최소 길이. tweet_summarizer.process_posts 가 이보다 짧은 글은 한국어 판별을 하지 않는다.
KOREAN_MIN_TEXT_LENGTH = 15

# 일자별 처리 결과
RESULT_UPLOADED = "uploaded"
RESULT_CONFLICT = "conflict"
RESULT_VERIFY_FAILED = "verify_failed"
RESULT_PREVIEW = "preview"
RESULT_NO_TARGET = "no_target"
RESULT_NO_CHANGE = "no_change"   # --execute 에서 대상은 있었지만 성공한 게시글이 없어 쓰지 않음
RESULT_BAD_FILE = "bad_file"
RESULT_EXCLUDED = "excluded"     # (resummarize) 처리 제외 일자(UTC 오늘·어제)라 읽지 않음
RESULT_NO_AGG_FILE = "no_agg_file"  # (resummarize) 대상 일자에 누적 파일이 없음


# ============================================================
# 실행 결과
# ============================================================

@dataclass
class RunSummary:
    exit_code: int = 0
    stop_reason: str = None
    dates: dict = field(default_factory=dict)                 # 일자 -> 일자별 결과 dict
    uploaded_dates: list = field(default_factory=list)
    conflict_dates: list = field(default_factory=list)
    verify_failed_dates: list = field(default_factory=list)
    changed: list = field(default_factory=list)               # 바꾸거나 추가해 올린 게시글 {"date", "url", ...}
    failed: list = field(default_factory=list)                # 요약에 실패한 게시글 {"date", "url", ...}
    bad_files: list = field(default_factory=list)             # 형식이 잘못돼 건너뛴 파일 {"date", "file", "reason"}
    pending: list = field(default_factory=list)               # (resummarize, patch) 중단돼 처리하지 않은 대상 {"date", "url"}
    planned: list = field(default_factory=list)               # (patch 미리보기) 바꿀 게시글 {"date", "url", "fields", "old", "new"}
    already_applied: list = field(default_factory=list)       # (patch) 이미 적용돼 바꾸지 않은 게시글 {"date", "url", "fields"}
    gemini_calls: int = 0


def finish_summary(summary: RunSummary) -> RunSummary:
    """중간에 멈췄거나 실패한 게시글·건너뛴 일자·건너뛴 파일이 하나라도 있으면 종료 코드를 1 로 합니다."""
    if (summary.stop_reason or summary.failed or summary.conflict_dates
            or summary.verify_failed_dates or summary.bad_files):
        summary.exit_code = 1
    return summary


# ============================================================
# GCS 입출력
# ============================================================

def parse_user_posts_bytes(data: bytes) -> list:
    """{user}_posts.json 내용({"data": [게시글(dict) 목록]})을 게시글 목록으로 읽습니다. 형식이 다르면 AggFormatError."""
    try:
        obj = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as e:
        raise AggFormatError(f"JSON 파싱 오류: {e}") from e
    posts = obj.get("data") if isinstance(obj, dict) else None
    if not isinstance(posts, list) or not all(isinstance(post, dict) for post in posts):
        raise AggFormatError('{"data": [게시글(dict) 목록]} 형식이 아님')
    return posts


class SummaryBackfillStore(GcsBackfillStore):
    """누적 파일·게시글 파일·백업의 GCS 입출력. 백업 경로만 이 배치 전용으로 바꾼다."""

    @staticmethod
    def backup_name(ymd: str) -> str:
        return f"{BACKUP_BASE_PATH}/{ymd}/{AGG_FILE_NAME}"

    @staticmethod
    def user_posts_name(ymd: str, username: str) -> str:
        return f"{DATA_BASE_PATH}/{ymd}/{username}_posts.json"

    def read_user_posts(self, ymd: str, username: str) -> list:
        """
        유저·일자 게시글 파일을 읽습니다. 파일이 없으면 [], 형식이 다르면 AggFormatError.
        GCS 접근 오류는 그대로 올립니다.
        """
        blob = self.bucket.get_blob(self.user_posts_name(ymd, username))
        if blob is None:
            return []
        data = blob.download_as_bytes(if_generation_match=blob.generation)
        return parse_user_posts_bytes(data)


def create_store() -> SummaryBackfillStore:
    # tweet_image_url_backfill.create_store() 는 부모 클래스를 돌려줘 백업이 다른 경로에 쌓이므로 쓰지 않는다
    from google.cloud import storage
    return SummaryBackfillStore(storage.Client().bucket(BUCKET_NAME))


def read_agg_or_skip(store, ymd: str, summary: RunSummary):
    """누적 파일을 읽습니다. 형식이 잘못됐으면 bad_files 에 남기고 None 을 돌려줍니다. GCS 접근 오류는 그대로 올린다."""
    try:
        agg = store.read_agg(ymd)
    except AggFormatError as e:
        logger.error(f"[{ymd}] 누적 파일 형식이 잘못돼 이 일자를 건너뜁니다: {e}")
        summary.bad_files.append({"date": ymd, "file": AGG_FILE_NAME, "reason": str(e)})
        summary.dates[ymd] = {"result": RESULT_BAD_FILE}
        return None
    if agg is None:
        logger.info(f"[{ymd}] 누적 파일이 없어 건너뜁니다.")
    return agg


def apply_date(store, ymd: str, agg: AggFile, updated: list, check) -> str:
    """
    한 일자의 변경 결과(updated)를 누적 파일에 반영합니다. (안전장치 1~3)
    불변 검사 -> 직렬화 결과 확인 -> 원본 백업 -> generation 조건부 업로드 순서로 합니다.
    :param check: 인자 없이 부르면 (통과 여부, 실패 사유) 를 돌려주는 함수
    :return: "uploaded" | "conflict" | "verify_failed"
    """
    ok, reason = check()
    content = serialize_agg(updated) if ok else None
    if ok and parse_agg_bytes(content) != updated:
        ok, reason = False, "직렬화 결과가 다름"
    if not ok:
        logger.error(f"[{ymd}] 불변 검사 실패로 올리지 않습니다: {reason}")
        return RESULT_VERIFY_FAILED

    try:
        if store.backup_agg(ymd, agg.generation):
            logger.info(f"[{ymd}] 원본 백업: {store.gs_uri(store.backup_name(ymd))}")
        store.upload_agg(ymd, content, agg.generation)
    except ConcurrentModificationError as e:
        logger.error(f"[{ymd}] {e}. 이 일자를 건너뜁니다. (다시 실행하면 처리됩니다)")
        return RESULT_CONFLICT
    logger.info(f"[{ymd}] 누적 파일 반영 완료")
    return RESULT_UPLOADED


def record_apply_result(summary: RunSummary, ymd: str, result: str, changed_items: list):
    """apply_date 결과를 summary 에 남깁니다. 올렸을 때만 changed_items 를 changed 에 더한다."""
    summary.dates[ymd]["result"] = result
    if result == RESULT_UPLOADED:
        summary.uploaded_dates.append(ymd)
        summary.changed.extend(changed_items)
    elif result == RESULT_CONFLICT:
        summary.conflict_dates.append(ymd)
    else:
        summary.verify_failed_dates.append(ymd)


def log_run_end(name: str, execute: bool, summary: RunSummary, totals: str,
                failed_message: str = "요약에 실패한 게시글 {count}건 (다시 실행하면 다시 시도합니다)"):
    """:param failed_message: 실패한 게시글이 있을 때의 안내 문구 ({count} 에 건수)"""
    mode = "실행" if execute else "미리보기"
    logger.info("=" * 50)
    logger.info(f"{name} ({mode}) 종료: 일자 {len(summary.dates)}개, {totals}")
    if execute:
        logger.info(f"  반영한 일자 {len(summary.uploaded_dates)}개, 바꾸거나 추가한 게시글 {len(summary.changed)}건, "
                    f"Gemini 호출 {summary.gemini_calls}회")
    if summary.failed:
        logger.warning("  " + failed_message.format(count=len(summary.failed)))
    if summary.conflict_dates:
        logger.warning(f"  동시 수정으로 건너뛴 일자: {summary.conflict_dates} (다시 실행하면 처리됩니다)")
    if summary.verify_failed_dates:
        logger.error(f"  불변 검사에 실패해 올리지 않은 일자: {summary.verify_failed_dates}")
    if summary.bad_files:
        logger.error(f"  형식이 잘못돼 건너뛴 파일: {summary.bad_files}")
    if summary.stop_reason:
        logger.info(f"  종료 사유: {summary.stop_reason} (종료 코드 {summary.exit_code})")


# ============================================================
# ① fix-korean
# ============================================================

def is_korean_post(post: dict) -> bool:
    """원문이 15자 이상이고 한국어인지 (tweet_summarizer.process_posts 가 번역을 생략하는 조건과 같다)"""
    text = post.get("text")
    return (isinstance(text, str) and len(text) >= KOREAN_MIN_TEXT_LENGTH
            and tweet_summarizer.is_korean_text(text))


def needs_korean_fix(post: dict) -> bool:
    """한국어 게시글인데 translated_text 키가 있고 값이 "" 이 아닌지 (키가 없으면 만들지 않는다)"""
    return is_korean_post(post) and "translated_text" in post and post["translated_text"] != ""


def clear_korean_translations(posts: list) -> tuple:
    """
    한국어 게시글의 translated_text 를 "" 로 바꾼 새 목록을 만듭니다. 키 순서와 다른 값은 그대로입니다.
    원본 목록과 게시글은 바꾸지 않습니다.
    :return: (새 목록, 바꾼 인덱스 set)
    """
    updated = list(posts)
    changed = set()
    for index, post in enumerate(posts):
        if needs_korean_fix(post):
            updated[index] = {**post, "translated_text": ""}
            changed.add(index)
    return updated, changed


def check_only_korean_cleared(original: list, updated: list, changed: set) -> tuple:
    """
    updated 가 original 에서 changed 항목의 translated_text 만 "" 로 바뀐 것인지 확인합니다.
    :return: (통과 여부, 실패 사유)
    """
    if len(original) != len(updated):
        return False, f"게시글 수가 다름 ({len(original)} -> {len(updated)})"
    for index, (before, after) in enumerate(zip(original, updated)):
        if index in changed:
            if not needs_korean_fix(before):
                return False, f"{index}번 게시글은 한국어 정리 대상이 아님"
            if list(after) != list(before):
                return False, f"{index}번 게시글의 키 또는 키 순서가 바뀜"
            if after.get("translated_text") != "":
                return False, f"{index}번 게시글의 translated_text 가 비어 있지 않음"
            for key in before:
                if key != "translated_text" and after[key] != before[key]:
                    return False, f"{index}번 게시글의 {key} 가 바뀜"
        elif after != before or list(after) != list(before):
            return False, f"{index}번 게시글이 바뀜 (정리 대상이 아님)"
    return True, None


def run_fix_korean(store, dates: list, execute: bool = False, stop_requested=lambda: False,
                   summary: RunSummary = None) -> RunSummary:
    """
    오래된 일자부터 누적 파일의 한국어 게시글 translated_text 를 "" 로 바꿉니다. (Gemini 호출 없음)
    종료 신호는 일자를 시작할 때마다 확인합니다.
    """
    summary = summary if summary is not None else RunSummary()
    dates = sorted(set(dates))
    logger.info(f"fix-korean ({'실행' if execute else '미리보기'}): 대상 일자 {len(dates)}개 "
                f"{dates[0] + '~' + dates[-1] if dates else ''}")
    target_total = 0

    for ymd in dates:
        if stop_requested():
            summary.stop_reason = "signal"
            logger.info(f"[{ymd}] 종료 신호를 받아 이 일자부터 처리하지 않습니다.")
            break
        agg = read_agg_or_skip(store, ymd, summary)
        if agg is None:
            continue

        updated, changed = clear_korean_translations(agg.posts)
        row = {"posts": len(agg.posts), "targets": len(changed)}
        summary.dates[ymd] = row
        target_total += len(changed)
        if not changed:
            row["result"] = RESULT_NO_TARGET
            continue
        logger.info(f"[{ymd}] 한국어 정리 대상 {len(changed)}건 (게시글 {len(agg.posts)})")
        if not execute:
            row["result"] = RESULT_PREVIEW
            continue

        result = apply_date(store, ymd, agg, updated,
                            lambda: check_only_korean_cleared(agg.posts, updated, changed))
        record_apply_result(summary, ymd, result,
                            [{"date": ymd, "url": agg.posts[index].get("url")} for index in sorted(changed)])

    finish_summary(summary)
    log_run_end("fix-korean", execute, summary, f"한국어 정리 대상 {target_total}건")
    return summary


# ============================================================
# 게시글 1건 요약 (tweet_summarizer.process_posts 사용)
# ============================================================

# process_posts 가 만드는 요약 필드 (일일 배치의 키 순서)
SUMMARY_FIELDS = ("translated_text", "title", "summary")


def is_summary_complete(post: dict) -> bool:
    """
    결과에 있는 요약 필드(translated_text, title, summary)가 모두 쓸 수 있는 값인지 확인합니다.
    판정은 일일 배치가 재사용 여부를 정할 때와 같은 tweet_summarizer._get_reusable_value() 로 합니다.
    한국어 게시글의 translated_text 가 "" 인 것만 예외로 통과시킵니다. 요약 필드가 없으면(짧은 글) 완성으로 봅니다.
    """
    for name in SUMMARY_FIELDS:
        if name not in post:
            continue
        if tweet_summarizer._get_reusable_value(post, name) is not None:
            continue
        if name == "translated_text" and post[name] == "" and is_korean_post(post):
            continue
        return False
    return True


def summarize_post(post: dict, stats, reuse: dict = None):
    """
    게시글 1건을 일일 배치와 같은 규칙(tweet_summarizer.process_posts)으로 번역·요약합니다.
    게시글 사본을 임시 폴더의 {"data": [post]} 파일로 써서 넘기므로, 넘긴 post 와 reuse 는 바뀌지 않습니다.
    :param stats: Gemini 호출 횟수 등을 누적할 Counter (process_posts 의 stats)
    :param reuse: 재사용 후보 게시글. 기존 항목 자신을 넘기면 실패한 필드만 다시 요청한다
    :return: 요약한 게시글. 세 필드 중 하나라도 실패했거나 결과가 없으면 None
    """
    post_url = post.get("url")
    reuse_posts = {post_url: reuse} if reuse and post_url else {}
    with tempfile.TemporaryDirectory(prefix="tweet_summary_backfill_") as tmp_dir:
        input_filename = os.path.join(tmp_dir, "post.json")
        # 기본값(ensure_ascii=True)으로 써서 어떤 문자열이든 그대로 다시 읽히게 한다
        with open(input_filename, "w", encoding="utf-8") as f:
            json.dump({"data": [post]}, f)
        results = []
        tweet_summarizer.process_posts(input_filename, results, reuse_posts, stats)

    if len(results) != 1:
        logger.error(f"  요약 결과가 1건이 아닙니다({len(results)}건): {post_url}")
        return None
    result = results[0]
    if not is_summary_complete(result):
        return None
    return result


def post_urls(posts: list) -> set:
    """게시글 목록의 url 집합 (url 이 비어 있지 않은 문자열인 것만)"""
    return {post.get("url") for post in posts if isinstance(post.get("url"), str) and post.get("url")}


def select_missing_posts(agg_posts: list, user_posts: list) -> list:
    """
    게시글 파일에서 누적 파일에 없는 게시글을 파일 순서대로 고릅니다.
    url 이 없거나 누적 파일에 이미 있는 게시글(원문이 달라도)과, 게시글 파일 안에서 두 번째 이후로 나온 url 은 뺍니다.
    """
    existing = post_urls(agg_posts)
    selected, seen = [], set()
    for post in user_posts:
        post_url = post.get("url")
        if not isinstance(post_url, str) or not post_url:
            continue
        if post_url in existing or post_url in seen:
            continue
        seen.add(post_url)
        selected.append(post)
    return selected


def check_only_posts_appended(original: list, updated: list, added: list) -> tuple:
    """
    updated 가 original 끝에 added 를 그대로 붙인 것인지 확인합니다.
    added 의 url 은 기존에 없고 서로 겹치지 않아야 하며, 요약이 완성된 게시글이어야 합니다.
    :return: (통과 여부, 실패 사유)
    """
    if len(updated) != len(original) + len(added):
        return False, f"게시글 수가 다름 ({len(original)} + {len(added)} -> {len(updated)})"
    for index, (before, after) in enumerate(zip(original, updated)):
        if after != before or list(after) != list(before):
            return False, f"{index}번 게시글이 바뀜 (기존 항목)"
    existing = post_urls(original)
    seen = set()
    for offset, (expected, after) in enumerate(zip(added, updated[len(original):])):
        index = len(original) + offset
        if after != expected or list(after) != list(expected):
            return False, f"{index}번 게시글이 추가한 게시글과 다름"
        post_url = after.get("url")
        if not isinstance(post_url, str) or not post_url:
            return False, f"{index}번 추가 게시글에 url 이 없음"
        if post_url in existing:
            return False, f"{index}번 추가 게시글의 url 이 이미 있음: {post_url}"
        if post_url in seen:
            return False, f"{index}번 추가 게시글의 url 이 추가 게시글끼리 겹침: {post_url}"
        seen.add(post_url)
        if not is_summary_complete(after):
            return False, f"{index}번 추가 게시글의 요약이 완성되지 않음: {post_url}"
    return True, None


# ============================================================
# 중단 규칙 (retry-errors, summarize 공통)
# ============================================================

# 이만큼 연속으로 요약에 실패하면 중단한다 (안전 필터 차단 같은 게시글 몇 건으로는 멈추지 않도록 넉넉히 둔다)
MAX_CONSECUTIVE_FAILURES = 20


def is_gemini_blocked() -> bool:
    """tweet_summarizer 가 재시도로도 해결되지 않은 오류 뒤에 Gemini 호출을 건너뛰는 중(쿨다운)인지"""
    return time.monotonic() < tweet_summarizer._gemini_blocked_until


class StopRules:
    """
    게시글 요약 중의 중단 규칙. 걸리면 summary.stop_reason 에 사유를 남깁니다.
      - signal: 종료 신호 (일자를 시작할 때와 게시글을 요약하기 직전에 확인)
      - gemini_cooldown: 요약에 실패했을 때 Gemini 쿨다운이 걸려 있음 (남은 게시글을 실패로 쌓지 않는다)
      - consecutive_failures: MAX_CONSECUTIVE_FAILURES 건 연속 실패
    """

    def __init__(self, summary: RunSummary, stop_requested):
        self.summary = summary
        self.stop_requested = stop_requested
        self.consecutive_failures = 0

    def signal_received(self) -> bool:
        if self.stop_requested():
            self.summary.stop_reason = "signal"
            logger.warning("종료 신호를 받아 지금까지 완성한 게시글을 반영하고 종료합니다.")
            return True
        return False

    def record_success(self, gemini_calls: int):
        # Gemini 를 부르지 않은 게시글(짧은 글)은 Gemini 가 정상이라는 근거가 아니므로 연속 실패 수를 그대로 둔다
        if gemini_calls > 0:
            self.consecutive_failures = 0

    def record_failure(self) -> bool:
        """실패를 기록하고 중단해야 하면 True"""
        self.consecutive_failures += 1
        if is_gemini_blocked():
            self.summary.stop_reason = "gemini_cooldown"
            logger.error("Gemini API 쿨다운이 걸려 중단합니다. 지금까지 완성한 게시글을 반영합니다. "
                         "원인을 확인한 뒤 같은 명령을 다시 실행하세요.")
        elif self.consecutive_failures >= MAX_CONSECUTIVE_FAILURES:
            self.summary.stop_reason = "consecutive_failures"
            logger.error(f"요약 실패가 {self.consecutive_failures}건 연속이라 중단합니다. 지금까지 완성한 게시글을 반영합니다. "
                         f"원인을 확인한 뒤 같은 명령을 다시 실행하세요.")
        return self.summary.stop_reason is not None


# ============================================================
# ② retry-errors
# ============================================================

def error_fields(post: dict) -> list:
    """값이 API 실패 문구(tweet_summarizer.API_ERROR_TEXT)인 요약 필드 이름"""
    return [name for name in SUMMARY_FIELDS if post.get(name) == tweet_summarizer.API_ERROR_TEXT]


def check_only_errors_filled(original: list, updated: list, changed: set) -> tuple:
    """
    updated 가 original 에서 changed 항목의 실패 문구였던 필드만 정상 값으로 바뀐 것인지 확인합니다.
    changed 에 든 항목: 키와 키 순서가 같고, 실패 문구였던 필드는 모두 쓸 수 있는 값이며, 나머지 값은 그대로.
    나머지 항목: 원본과 같음 (실패 문구가 남아 있어도 됨)
    :return: (통과 여부, 실패 사유)
    """
    if len(original) != len(updated):
        return False, f"게시글 수가 다름 ({len(original)} -> {len(updated)})"
    for index, (before, after) in enumerate(zip(original, updated)):
        if index in changed:
            fields = error_fields(before)
            if not fields:
                return False, f"{index}번 게시글은 실패 문구가 없음"
            if list(after) != list(before):
                return False, f"{index}번 게시글의 키 또는 키 순서가 바뀜"
            for key in before:
                if key in fields:
                    if tweet_summarizer._get_reusable_value(after, key) is None:
                        return False, f"{index}번 게시글의 {key} 가 실패 문구이거나 비어 있음"
                elif after[key] != before[key]:
                    return False, f"{index}번 게시글의 {key} 가 바뀜 (실패 문구가 아니던 값)"
        elif after != before or list(after) != list(before):
            return False, f"{index}번 게시글이 바뀜 (재요약 대상이 아님)"
    return True, None


def run_retry_errors(store, dates: list, execute: bool = False, stop_requested=lambda: False,
                     summary: RunSummary = None) -> RunSummary:
    """
    오래된 일자부터 누적 파일에서 실패 문구가 든 값만 다시 요약해 그 자리의 항목을 바꿉니다.
    - 기존 항목 자신을 재사용 후보로 넘겨 process_posts 가 실패한 필드만 다시 요청하게 한다.
    - 한국어 정리(fix-korean)가 필요한 항목은 건너뛴다. process_posts 가 translated_text 까지 비워 불변 검사에 걸리기 때문이다.
    - execute=False 이면 일자별 게시글 수와 실패 값 수만 센다. (Gemini 호출 없음)
    - 중단 규칙(StopRules)에 걸리면 그 일자에서 완성한 게시글까지 반영하고 끝낸다.
    """
    summary = summary if summary is not None else RunSummary()
    rules = StopRules(summary, stop_requested)
    dates = sorted(set(dates))
    logger.info(f"retry-errors ({'실행' if execute else '미리보기'}): 대상 일자 {len(dates)}개 "
                f"{dates[0] + '~' + dates[-1] if dates else ''}")
    totals = Counter()

    for ymd in dates:
        if rules.signal_received():
            break
        agg = read_agg_or_skip(store, ymd, summary)
        if agg is None:
            continue

        targets, skipped_korean = [], 0
        for index, post in enumerate(agg.posts):
            fields = error_fields(post)
            if not fields:
                continue
            if needs_korean_fix(post):
                skipped_korean += 1
                logger.warning(f"[{ymd}] 한국어 정리(fix-korean) 전이라 건너뜁니다: {post.get('url')} "
                               f"({', '.join(fields)})")
                continue
            targets.append(index)
        error_values = sum(len(error_fields(agg.posts[index])) for index in targets)
        row = {"posts": len(agg.posts), "target_posts": len(targets), "error_values": error_values,
               "skipped_korean": skipped_korean}
        summary.dates[ymd] = row
        totals.update(target_posts=len(targets), error_values=error_values, skipped_korean=skipped_korean)
        if not targets:
            row["result"] = RESULT_NO_TARGET
            continue
        logger.info(f"[{ymd}] 재요약 대상 게시글 {len(targets)}건, 실패 값 {error_values}개 (게시글 {len(agg.posts)})")
        if not execute:
            row["result"] = RESULT_PREVIEW
            continue

        updated = list(agg.posts)
        changed, changed_items, failed_cnt = set(), [], 0
        for index in targets:
            if rules.signal_received():
                break
            post = agg.posts[index]
            fields = error_fields(post)
            stats = Counter()
            result = summarize_post(post, stats, reuse=post)
            summary.gemini_calls += stats["gemini_calls"]
            if result is not None:
                ok, reason = check_only_errors_filled([post], [result], {0})
                if not ok:
                    logger.error(f"[{ymd}] 실패한 값 외에 다른 값이 바뀌어 쓰지 않습니다: {post.get('url')} ({reason})")
                    result = None
            if result is None:
                failed_cnt += 1
                summary.failed.append({"date": ymd, "url": post.get("url"), "fields": fields})
                logger.warning(f"[{ymd}] 재요약 실패: {post.get('url')} ({', '.join(fields)})")
                if rules.record_failure():
                    break
                continue
            rules.record_success(stats["gemini_calls"])
            updated[index] = result
            changed.add(index)
            changed_items.append({"date": ymd, "url": post.get("url"), "fields": fields})
            logger.info(f"[{ymd}] 재요약 완료: {post.get('url')} ({', '.join(fields)})")

        row["filled"], row["failed"] = len(changed), failed_cnt
        totals.update(filled=len(changed), failed=failed_cnt)
        if changed:
            result = apply_date(store, ymd, agg, updated,
                                lambda: check_only_errors_filled(agg.posts, updated, changed))
            record_apply_result(summary, ymd, result, changed_items)
        else:
            row["result"] = RESULT_NO_CHANGE

        if summary.stop_reason:
            break

    finish_summary(summary)
    log_run_end("retry-errors", execute, summary,
                f"재요약 대상 게시글 {totals['target_posts']}건, 실패 값 {totals['error_values']}개, "
                f"한국어 정리 전이라 건너뜀 {totals['skipped_korean']}건, 채움 {totals['filled']}건, "
                f"실패 {totals['failed']}건")
    return summary


# ============================================================
# ③ summarize
# ============================================================

# tweet_scrapper_history 로 과거분을 수집해 올린 계정 (개발 계획서 4장 결정 3)
DEFAULT_USERNAMES = ("kakashiii111", "mems6934", "news2082680")


def _preview_call_gemini_api(prompt_text):
    """미리보기용 call_gemini_api 대역. Gemini 를 부르지 않고 실패 문구만 돌려준다 (잘못 남아도 결과가 저장되지 않도록)"""
    return tweet_summarizer.API_ERROR_TEXT


def estimate_gemini_calls(post: dict) -> int:
    """
    Gemini 를 부르지 않고 이 게시글을 요약할 때의 호출 수를 셉니다.
    길이 기준을 이 파일에 다시 적지 않도록, call_gemini_api 를 실패 문구만 돌려주는 함수로 잠시 바꿔
    summarize_post 를 돌리고 stats['gemini_calls'] 를 씁니다.
    """
    original_call = tweet_summarizer.call_gemini_api
    tweet_summarizer.call_gemini_api = _preview_call_gemini_api
    try:
        stats = Counter()
        summarize_post(post, stats)
    finally:
        tweet_summarizer.call_gemini_api = original_call
    return stats["gemini_calls"]


def find_existing_text_differs(agg_posts: list, user_posts: list) -> list:
    """게시글 파일에서 같은 url 이 누적 파일에 있지만 원문이 다른 게시글의 url (summarize 는 이 게시글을 건너뛴다)"""
    agg_texts = {}
    for post in agg_posts:
        post_url = post.get("url")
        if isinstance(post_url, str) and post_url:
            agg_texts.setdefault(post_url, []).append(post.get("text"))
    return [post.get("url") for post in user_posts
            if post.get("url") in agg_texts and post.get("text") not in agg_texts[post.get("url")]]


def run_summarize(store, dates: list, usernames, execute: bool = False, stop_requested=lambda: False,
                  summary: RunSummary = None) -> RunSummary:
    """
    오래된 일자부터 {user}_posts.json 에 있고 같은 일자 누적 파일에 url 이 없는 게시글을 요약해 누적 파일 끝에 추가합니다.
    - 일자 안에서는 usernames 순서, 게시글 파일 안의 순서대로 처리하고 그 순서대로 추가한다. 기존 항목은 바꾸지 않는다.
    - 같은 일자 누적 파일에 url 이 있으면 원문이 달라도 건너뛴다.
    - execute=False 이면 Gemini 를 부르지 않고 일자·계정별 대상 수와 예상 호출 수만 센다. (중단 규칙 미적용)
    - 중단 규칙(StopRules)에 걸리면 그 일자에서 완성한 게시글까지 반영하고 끝낸다.
    - {user}_posts.json 형식이 잘못됐으면 그 파일만 건너뛰고 bad_files 에 남긴다.
    """
    summary = summary if summary is not None else RunSummary()
    rules = StopRules(summary, stop_requested)
    usernames = list(usernames)
    dates = sorted(set(dates))
    logger.info(f"summarize ({'실행' if execute else '미리보기'}): 계정 {usernames}, 대상 일자 {len(dates)}개 "
                f"{dates[0] + '~' + dates[-1] if dates else ''}")
    totals = Counter()

    for ymd in dates:
        if rules.signal_received():
            break
        agg = read_agg_or_skip(store, ymd, summary)
        if agg is None:
            continue

        row = {"posts": len(agg.posts), "targets": 0, "expected_calls": 0, "added": 0, "failed": 0,
               "existing_text_differs": 0, "users": {}}
        summary.dates[ymd] = row
        # url 기준 중복 판단용: 기존 항목 + 이 일자에서 앞서 처리한 계정의 대상
        seen_posts = list(agg.posts)
        added, added_items = [], []

        for username in usernames:
            try:
                user_posts = store.read_user_posts(ymd, username)
            except AggFormatError as e:
                file_name = f"{username}_posts.json"
                logger.error(f"[{ymd}] {file_name} 형식이 잘못돼 이 파일을 건너뜁니다: {e}")
                summary.bad_files.append({"date": ymd, "file": file_name, "reason": str(e)})
                continue

            differs = find_existing_text_differs(agg.posts, user_posts)
            if differs:
                row["existing_text_differs"] += len(differs)
                logger.warning(f"[{ymd}] 누적 파일에 url 이 있지만 원문이 달라 건너뜁니다 ({username}): {differs}")
            targets = select_missing_posts(seen_posts, user_posts)
            seen_posts.extend(targets)
            if not targets:
                continue
            user_row = {"targets": len(targets)}
            row["users"][username] = user_row
            row["targets"] += len(targets)
            logger.info(f"[{ymd}] {username}: 요약 대상 {len(targets)}건 (게시글 파일 {len(user_posts)}건)")

            if not execute:
                expected_calls = sum(estimate_gemini_calls(post) for post in targets)
                user_row["expected_calls"] = expected_calls
                row["expected_calls"] += expected_calls
                continue

            user_added = user_failed = 0
            for post in targets:
                if rules.signal_received():
                    break
                stats = Counter()
                result = summarize_post(post, stats)
                summary.gemini_calls += stats["gemini_calls"]
                if result is None:
                    user_failed += 1
                    summary.failed.append({"date": ymd, "url": post.get("url"), "user": username})
                    logger.warning(f"[{ymd}] 요약 실패: {post.get('url')}")
                    if rules.record_failure():
                        break
                    continue
                rules.record_success(stats["gemini_calls"])
                added.append(result)
                added_items.append({"date": ymd, "url": post.get("url"), "user": username})
                user_added += 1
            user_row["added"], user_row["failed"] = user_added, user_failed
            row["failed"] += user_failed
            if summary.stop_reason:
                break

        row["added"] = len(added)
        totals.update(targets=row["targets"], expected_calls=row["expected_calls"], added=row["added"],
                      failed=row["failed"], existing_text_differs=row["existing_text_differs"])
        if not row["targets"]:
            row["result"] = RESULT_NO_TARGET
        elif not execute:
            row["result"] = RESULT_PREVIEW
        elif added:
            updated = agg.posts + added
            result = apply_date(store, ymd, agg, updated,
                                lambda: check_only_posts_appended(agg.posts, updated, added))
            record_apply_result(summary, ymd, result, added_items)
        else:
            row["result"] = RESULT_NO_CHANGE

        if summary.stop_reason:
            break

    finish_summary(summary)
    log_run_end("summarize", execute, summary,
                f"요약 대상 {totals['targets']}건"
                + (f", 예상 Gemini 호출 {totals['expected_calls']}회" if not execute else
                   f", 추가 {totals['added']}건, 실패 {totals['failed']}건")
                + f", 원문이 달라 건너뜀 {totals['existing_text_differs']}건")
    return summary


# ============================================================
# ④ resummarize
# ============================================================

# 결과가 한국어가 아니거나 다른 문자가 섞였을 때 그 게시글을 요약하는 최대 횟수 (처음 포함).
# 고친 프롬프트로도 일본어 짧은 글은 가끔 일본어로 나온다. (2026-12 시험에서 39회 중 3회)
# 한국어 결과 안의 단어 하나가 다른 문자로 깨지기도 한다. (예: "도쿄일렉ตร론", 저장된 값 2,249건 중 55건)
RESUMMARIZE_MAX_ATTEMPTS = 3

# 대상을 처리하지 못한 사유 (summary.failed 의 reason)
REASON_EXCLUDED_DATE = "excluded_date"                # UTC 오늘·어제 (일일 배치가 쓰는 중일 수 있음)
REASON_NO_AGG_FILE = "no_agg_file"                    # 그 일자에 누적 파일이 없음
REASON_BAD_AGG_FILE = "bad_agg_file"                  # 누적 파일 형식이 잘못됨
REASON_NOT_FOUND = "not_found"                        # 누적 파일에 url 이 없음
REASON_DUPLICATE_URL = "duplicate_url"                # 누적 파일에 같은 url 이 둘 이상 (어느 것을 바꿀지 정할 수 없음)
REASON_KOREAN_POST = "korean_post"                    # 한국어 원문 (번역하지 않는 글. 한국어 정리는 fix-korean 이 맡는다)
REASON_NOTHING_TO_SUMMARIZE = "nothing_to_summarize"  # 원문이 15자 미만이거나 비어 있어 일일 배치도 요약하지 않는 글
REASON_SUMMARY_FAILED = "summary_failed"              # 요약 실패 (API 오류 등)
REASON_NON_KOREAN = "non_korean"                      # RESUMMARIZE_MAX_ATTEMPTS 번 모두 쓸 수 없는 결과이고 마지막 결과가 한국어가 아님
REASON_MIXED_SCRIPT = "mixed_script"                  # RESUMMARIZE_MAX_ATTEMPTS 번 모두 쓸 수 없는 결과이고 마지막 결과에 다른 문자가 섞임
REASON_CHECK_FAILED = "check_failed"                  # 세 필드 외의 값이나 키가 바뀌는 결과

# 가나(히라가나·가타카나·가타카나 음성 확장·반각 가타카나), 일본어 반복 부호(々〆), 한자(CJK 통합 한자·확장 A·호환 한자)
_KANA_KANJI_PATTERN = re.compile(r"[\u3040-\u30ff\u31f0-\u31ff\uff66-\uff9f\u3005\u3006\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")
# 한글 음절과 호환 자모 (ㅋㅋ 처럼 자모만 쓴 표현도 한글로 센다)
_HANGUL_PATTERN = re.compile(r"[\uac00-\ud7a3\u3131-\u318e]")


def looks_non_korean(text: str) -> bool:
    """
    요약 결과 값이 한국어가 아닌 것으로 보이는지 판정합니다.
    URL·@계정·#태그·$티커를 지운 나머지(tweet_summarizer.is_korean_text 와 같은 제외 규칙)에서 글자(str.isalpha())만 셉니다.
      - 가나·한자가 한글보다 많으면 한국어가 아님 (일본어·중국어로 나온 결과)
      - 한글이 하나도 없는데 글자가 있으면 한국어가 아님 (번역하지 않은 영어 등)
      - 숫자·기호·링크·@·#·$티커뿐이면 번역할 글자가 없으므로 통과
    한국어 문장 안에 일본어 표기를 인용한 결과('原'은 'はる'로 읽는다)는 한글이 더 많아 통과합니다.
    가나·한자와 한글 수가 같으면 통과로 봅니다. (인용이 많은 정상 번역을 막지 않도록)

    원문이 고유명사뿐이라 한글 없는 결과가 맞을 수 있는 경우(예: "NVIDIA GTC 2026")도 한국어가 아닌 것으로 봅니다.
    결과 값만으로는 번역하지 않은 영어 문장과 구별할 수 없기 때문입니다. 이 판정은 resummarize 가 지정한 몇 건에만 쓰므로,
    잘못 걸리면 기존 값을 그대로 두고 실패로 남겨(실행 보고서의 rejected) 사람이 확인하면 되지만,
    놓치면 고치려던 것과 같은 잘못된 값을 다시 쓰게 됩니다. 그래서 놓치지 않는 쪽을 택합니다. (일일 배치는 이 판정을 쓰지 않는다)
    """
    if not isinstance(text, str):
        return False
    letters = [ch for ch in tweet_summarizer._KOREAN_RATIO_EXCLUDE_PATTERN.sub("", text) if ch.isalpha()]
    hangul_cnt = sum(1 for ch in letters if _HANGUL_PATTERN.match(ch))
    kana_kanji_cnt = sum(1 for ch in letters if _KANA_KANJI_PATTERN.match(ch))
    if kana_kanji_cnt > hangul_cnt:
        return True
    return hangul_cnt == 0 and len(letters) > 0


def non_korean_fields(post: dict) -> list:
    """요약 필드 중 값이 한국어가 아닌 것으로 보이는 필드 이름 (looks_non_korean)"""
    return [name for name in SUMMARY_FIELDS if name in post and looks_non_korean(post[name])]


# --- 한국어 결과 안에 다른 문자가 섞인 단어 (find_mixed_script) ---
# 링크는 세지 않는다. (#태그·@계정은 센다: 번역한 #태그 안에서도 깨진다. 예: "#라피ダス")
_MIXED_SCRIPT_EXCLUDE_PATTERN = re.compile(r"https?://\S+")
# 인용·병기로 보는 구간: 괄호(소·대·전각)와 「」『』【】〈〉《》, 따옴표 “” ‘’ '' "" (같은 줄 안, 중첩은 안쪽만)
_MIXED_SCRIPT_QUOTED_PATTERN = re.compile(
    r"\([^()\n]*\)|（[^（）\n]*）|\[[^\[\]\n]*\]|「[^「」]*」|『[^『』]*』|【[^【】]*】|〈[^〈〉]*〉|《[^《》]*》"
    r"|“[^“”]*”|‘[^‘’]*’|'[^'\n]*'|\"[^\"\n]*\"")
# 수를 나타내는 한글 바로 뒤의 단위는 정상 표기로 본다 ("수십nm", "수백μm")
_MIXED_SCRIPT_NUMBER_WORDS = "십백천만억조몇"
_MIXED_SCRIPT_UNITS = {"nm", "um", "μm", "mm", "cm", "km", "m", "mg", "kg", "g", "ms", "μs", "ns", "s",
                       "kHz", "mA", "mV", "mW", "kW", "kWh", "mAh", "ppm", "ppb"}


def _char_script(ch: str):
    """
    글자의 문자 체계: "hangul", "latin", "han", "kana", "greek" 또는 유니코드 이름의 첫 단어(예: "THAI", "ARABIC").
    글자가 아니면(str.isalpha() 가 아님) None. 전각·반각·호환 문자는 NFKC 로 바꿔 본다 (ｱ -> 가나, µ(MICRO SIGN) -> 그리스 문자).
    수정자 글자(MODIFIER LETTER ...)는 문자 체계를 정할 수 없어 글자로 세지 않는다.
    """
    if not ch.isalpha():
        return None
    norm = unicodedata.normalize("NFKC", ch)[:1] or ch
    if norm.isascii():
        return "latin"
    name = unicodedata.name(norm, "")
    if not name:
        return "UNKNOWN"
    if name.startswith("MODIFIER LETTER"):
        return None
    if name.startswith("HANGUL"):
        return "hangul"
    if "LATIN" in name:
        return "latin"
    if name.startswith("GREEK"):
        return "greek"
    if name.startswith(("CJK", "IDEOGRAPHIC")):          # 한자, 々〆
        return "han"
    if name.startswith(("HIRAGANA", "KATAKANA")):        # 반각 가타카나·장음 부호(ー) 포함
        return "kana"
    return name.split()[0]


def _script_runs(text: str) -> list:
    """같은 문자 체계 글자가 이어진 구간 목록 [(문자 체계, 시작, 끝)]. 글자가 아닌 문자는 구간을 끊는다"""
    runs = []
    index = 0
    while index < len(text):
        script = _char_script(text[index])
        if script is None:
            index += 1
            continue
        end = index + 1
        while end < len(text) and _char_script(text[end]) == script:
            end += 1
        runs.append((script, index, end))
        index = end
    return runs


def _mixed_script_reason(text: str, runs: list, k: int, source: str, source_scripts: set, quoted: list):
    """runs[k] 구간이 깨진 것으로 보이면 사유, 아니면 None (find_mixed_script 의 규칙)"""
    script, start, end = runs[k]
    frag = text[start:end]
    after_hangul = k > 0 and runs[k - 1][2] == start and runs[k - 1][0] == "hangul"
    before_hangul = k + 1 < len(runs) and runs[k + 1][1] == end and runs[k + 1][0] == "hangul"
    in_quote = any(quoted[start:end])
    if after_hangul and text[start - 1] in _MIXED_SCRIPT_NUMBER_WORDS and script in ("latin", "greek"):
        unit = re.match(r"[^\W\d_]+", text[start:]).group(0)
        if unit in _MIXED_SCRIPT_UNITS or unicodedata.normalize("NFKC", unit) in _MIXED_SCRIPT_UNITS:
            return None
    if script == "latin":
        if after_hangul and frag[0].islower():
            return "한글 바로 뒤의 로마자 소문자"
        # 소문자로만 된 낱말 + 조사 (예: "iwate현", "dispositivi의"). 숫자·로마자·링크 뒤(HBM3e를, pse.is/8kafyz에서)와
        # 원문에 있는 낱말(neocloud들, capex가), 대문자가 섞인 낱말(iPhone을, xAI가)은 정상으로 본다
        preceded = start > 0 and (text[start - 1].isalnum() or text[start - 1] in "./-_")
        if before_hangul and len(frag) >= 2 and frag.islower() and not preceded and frag not in source:
            return "원문에 없는 로마자 소문자 낱말"
        return None
    if script == "greek":
        # 숫자·공백 뒤의 단위·기호(900µm, 50Ω, 1α)는 정상. 한글 바로 뒤에 붙은 것만 본다 (예: "인τρα토")
        return "한글 바로 뒤의 그리스 문자" if after_hangul else None
    if script == "kana":
        if after_hangul:
            return "한글 바로 뒤의 가나"
        if "kana" not in source_scripts:
            return "원문에 가나가 없는데 결과에 가나"
        # 원문에 가나가 있으면 인용·괄호 안의 원문 표기('はる'로)와, 원문에 있는 이름 바로 뒤의 조사(情ポヨ가)만 정상으로 본다.
        # 이름은 이어진 한자·가나를 한 낱말로 원문과 대조한다. 조사 없이 남은 가나("플라즈마 チャンバー(...)")는 번역하지 않은 것
        if in_quote:
            return None
        first, last = k, k
        while first > 0 and runs[first - 1][2] == runs[first][1] and runs[first - 1][0] in ("han", "kana"):
            first -= 1
        while last + 1 < len(runs) and runs[last + 1][1] == runs[last][2] and runs[last + 1][0] in ("han", "kana"):
            last += 1
        if before_hangul and text[runs[first][1]:runs[last][2]] in source:
            return None
        return "인용·괄호 밖에 남은 가나"
    if script == "han":
        # 한글 바로 뒤의 한자는 원문에 있는 한자어여도 깨진 것으로 본다 (예: "신고베電機로의", 한자 병기는 "대(對)" 처럼 괄호 안)
        if after_hangul:
            return "한글 바로 뒤의 한자"
        # 한 글자 약칭(中 AMEC)과 괄호·따옴표 안의 병기·인용(자오하이쥔(赵海军))은 정상.
        # 원문에 있는 한자어를 괄호 밖에 그대로 둔 것(工場(공장)이)은 원문 표기로 보고 통과시킨다
        if end - start >= 2 and not in_quote and frag not in source:
            return "원문에 없는 한자어"
        return None
    # 한글·로마자·한자·가나·그리스 문자가 아닌 문자(태국·아랍·키릴·히브리 문자 등)는 원문에 없으면 깨진 것으로 본다
    if script not in source_scripts:
        return f"원문에 없는 문자({script})"
    if after_hangul or before_hangul:
        return f"한글에 붙은 문자({script})"
    return None


def find_mixed_script(text: str, source: str) -> list:
    """
    한국어 결과 값에서 단어 일부가 다른 문자로 깨진 곳을 찾습니다. (예: "도쿄일렉ตร론", "블룸버グ", "전자显미경", "이wate가")
    looks_non_korean 은 값 전체의 비율만 보므로 이런 값을 통과시킨다. resummarize 가 지정한 글에만 쓴다. (일일 배치는 쓰지 않는다)
    원문(source)과 대조하며, 링크(http(s)://)는 값과 원문 모두에서 뺀다. 2026-12 저장된 값 2,249건에서 측정해 정한 규칙:
      - 한글·로마자·한자·가나·그리스 문자가 아닌 문자(태국·아랍·키릴·히브리 문자 등)가 원문에 없음. 원문에 있어도 한글에 붙으면 걸린다
      - 가나: 한글 바로 뒤, 원문에 가나가 없음, 또는 인용·괄호 밖에 남은 가나(원문에 있는 이름 + 조사는 정상)
      - 한자: 한글 바로 뒤, 또는 원문에 없는 2자 이상의 한자어가 괄호·따옴표 밖에 있음
      - 로마자: 한글 바로 뒤의 소문자(네ocloud들은), 원문에 없는 소문자 낱말 + 조사(iwate현). 대문자와 한글의 결합(SK하이닉스)은 정상
      - 그리스 문자: 한글 바로 뒤 (숫자 뒤 단위 900µm 는 정상)
      - 수를 나타내는 한글 뒤의 단위(수십nm)는 정상
    애매한 표기(번역하지 않은 소문자 낱말 등)는 걸리는 쪽으로 정했다. 걸리면 다시 요약하고, 끝내 걸리면 기존 값을 두고
    실패로 남겨 사람이 확인하지만, 놓치면 깨진 값을 그대로 쓰게 되기 때문이다. (looks_non_korean 과 같은 이유)
    :return: 걸린 곳 설명 목록 ("'ตร' (도쿄일렉ตร론의): 원문에 없는 문자(THAI)"). 같은 설명은 한 번만. 없으면 []
    """
    if not isinstance(text, str) or not text:
        return []
    value = _MIXED_SCRIPT_EXCLUDE_PATTERN.sub(" ", text)
    source = _MIXED_SCRIPT_EXCLUDE_PATTERN.sub(" ", source if isinstance(source, str) else "")
    source_scripts = {_char_script(ch) for ch in source} - {None}
    quoted = [False] * len(value)
    for match in _MIXED_SCRIPT_QUOTED_PATTERN.finditer(value):
        quoted[match.start():match.end()] = [True] * (match.end() - match.start())
    runs = _script_runs(value)
    findings = []
    for k, (script, start, end) in enumerate(runs):
        if script == "hangul":
            continue
        reason = _mixed_script_reason(value, runs, k, source, source_scripts, quoted)
        if reason is None:
            continue
        word_start, word_end = start, end
        while word_start > 0 and not value[word_start - 1].isspace():
            word_start -= 1
        while word_end < len(value) and not value[word_end].isspace():
            word_end += 1
        word = value[word_start:word_end]
        if len(word) > 30:
            word = word[:30] + "…"
        finding = f"'{value[start:end]}' ({word}): {reason}"
        if finding not in findings:
            findings.append(finding)
    return findings


def mixed_script_fields(post: dict) -> dict:
    """요약 필드 중 다른 문자가 섞인 필드와 걸린 곳 {필드 이름: find_mixed_script 결과}. 원문은 post 의 text"""
    source = post.get("text")
    fields = {}
    for name in SUMMARY_FIELDS:
        if name in post:
            findings = find_mixed_script(post[name], source)
            if findings:
                fields[name] = findings
    return fields


def summary_values(post: dict) -> dict:
    """게시글에 있는 요약 필드 값 (실행 보고서에 이전 값·새 값으로 남긴다)"""
    return {name: post[name] for name in SUMMARY_FIELDS if name in post}


def parse_targets(lines) -> list:
    """
    대상 파일 내용(줄 목록)을 (일자, url) 목록으로 읽습니다. 파일에 처음 나온 순서이며 같은 (일자, url) 은 한 번만 넣습니다.
    한 줄은 "yyyymmdd url" (공백으로 구분) 이고, 빈 줄과 # 으로 시작하는 줄(앞 공백 무시)은 건너뜁니다.
    :raise ValueError: 형식이 틀린 줄이 있거나 대상이 0개
    """
    targets, seen = [], set()
    for line_no, line in enumerate(lines, start=1):
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        parts = stripped.split()
        if len(parts) != 2:
            raise ValueError(f"{line_no}번째 줄이 'yyyymmdd url' 형식이 아닙니다: {stripped}")
        ymd, target_url = parts
        try:
            if not re.fullmatch(r"\d{8}", ymd):
                raise ValueError(ymd)
            parse_ymd(ymd)
        except ValueError:
            raise ValueError(f"{line_no}번째 줄의 일자가 잘못됐습니다 (yyyymmdd): {ymd}")
        if not target_url.startswith(("https://", "http://")):
            raise ValueError(f"{line_no}번째 줄의 url 이 http(s):// 로 시작하지 않습니다: {target_url}")
        if (ymd, target_url) in seen:
            continue
        seen.add((ymd, target_url))
        targets.append((ymd, target_url))
    if not targets:
        raise ValueError("대상이 없습니다 (빈 줄과 # 주석만 있음)")
    return targets


def read_targets_file(path: str) -> list:
    """
    대상 파일을 읽어 (일자, url) 목록을 돌려줍니다. (parse_targets)
    :raise OSError: 파일을 읽지 못함
    :raise ValueError: 형식 오류, 대상 0개, UTF-8 이 아님
    """
    with open(path, "r", encoding="utf-8") as f:
        return parse_targets(f.read().splitlines())


def group_targets_by_date(targets) -> dict:
    """(일자, url) 목록을 {일자: [url, ...]} 로 묶습니다. 일자 안에서는 처음 나온 순서이고 같은 url 은 한 번만 넣습니다."""
    by_date = {}
    for ymd, target_url in targets:
        by_date.setdefault(ymd, [])
        if target_url not in by_date[ymd]:
            by_date[ymd].append(target_url)
    return by_date


def find_url_index(agg_posts: list, target_url: str) -> tuple:
    """
    누적 파일에서 url 이 같은 항목을 찾습니다.
    :return: (인덱스, None) 또는 (None, 사유). 없음·중복은 사유를 돌려준다
    """
    indices = [index for index, post in enumerate(agg_posts) if post.get("url") == target_url]
    if not indices:
        return None, REASON_NOT_FOUND
    if len(indices) > 1:
        return None, REASON_DUPLICATE_URL
    return indices[0], None


def find_target_index(agg_posts: list, target_url: str) -> tuple:
    """
    (resummarize) 누적 파일에서 url 이 같은 항목을 찾습니다. (find_url_index + 한국어 원문 거부)
    :return: (인덱스, None) 또는 (None, 사유). 없음·중복·한국어 원문은 사유를 돌려준다
    """
    index, reason = find_url_index(agg_posts, target_url)
    if index is not None and is_korean_post(agg_posts[index]):
        return None, REASON_KOREAN_POST
    return index, reason


def unresolved_recorder(summary: RunSummary, done: set):
    """
    (resummarize, patch) 처리할 수 없는 대상을 summary.failed 에 남기는 함수 record(일자, url, 사유) 를 만듭니다.
    남긴 (일자, url) 은 done 에 더한다. (중단됐을 때 처리하지 않은 대상을 가려내는 데 쓴다)
    """
    def record(ymd, target_url, reason):
        done.add((ymd, target_url))
        summary.failed.append({"date": ymd, "url": target_url, "reason": reason})
        logger.error(f"[{ymd}] 처리할 수 없는 대상입니다 ({reason}): {target_url}")
    return record


def read_target_agg(store, ymd: str, target_urls: list, allowed_dates: set, summary: RunSummary, record_unresolved):
    """
    (resummarize, patch) 대상 일자의 누적 파일을 읽습니다. 처리 제외 일자(UTC 오늘·어제)는 읽지 않습니다.
    제외 일자이거나 누적 파일이 없거나 형식이 잘못됐으면 그 일자의 대상을 모두 record_unresolved(일자, url, 사유) 로 남기고
    summary.dates[ymd] 에 일자 결과({"targets", "unresolved", "result"})를 쓴 뒤 None 을 돌려줍니다. GCS 접근 오류는 그대로 올린다.
    """
    if ymd not in allowed_dates:
        summary.dates[ymd] = {"targets": len(target_urls), "unresolved": len(target_urls), "result": RESULT_EXCLUDED}
        for target_url in target_urls:
            record_unresolved(ymd, target_url, REASON_EXCLUDED_DATE)
        return None

    agg = read_agg_or_skip(store, ymd, summary)
    if agg is None:
        bad_file = summary.dates.get(ymd, {}).get("result") == RESULT_BAD_FILE
        summary.dates[ymd] = {"targets": len(target_urls), "unresolved": len(target_urls),
                              "result": RESULT_BAD_FILE if bad_file else RESULT_NO_AGG_FILE}
        for target_url in target_urls:
            record_unresolved(ymd, target_url, REASON_BAD_AGG_FILE if bad_file else REASON_NO_AGG_FILE)
    return agg


def check_only_fields_resummarized(original: list, updated: list, changed: set) -> tuple:
    """
    updated 가 original 에서 changed 항목의 요약 필드(translated_text, title, summary) 값만 바뀐 것인지 확인합니다.
    changed 에 든 항목: url 이 original 안에서 하나뿐이고, 한국어 원문이 아니며, 요약 필드가 하나 이상 있고,
                       키와 키 순서가 같고, 요약 필드는 모두 쓸 수 있는 한국어 값이며(다른 문자가 섞이지 않음), 나머지 값은 그대로.
    나머지 항목: 원본과 같음
    :return: (통과 여부, 실패 사유)
    """
    if len(original) != len(updated):
        return False, f"게시글 수가 다름 ({len(original)} -> {len(updated)})"
    url_counts = Counter(post.get("url") for post in original)
    for index, (before, after) in enumerate(zip(original, updated)):
        if index in changed:
            before_url = before.get("url")
            if not isinstance(before_url, str) or not before_url:
                return False, f"{index}번 게시글에 url 이 없음"
            if url_counts[before_url] != 1:
                return False, f"{index}번 게시글의 url 이 누적 파일 안에서 겹침: {before_url}"
            if is_korean_post(before):
                return False, f"{index}번 게시글은 한국어 원문임"
            if not any(name in before for name in SUMMARY_FIELDS):
                return False, f"{index}번 게시글에 요약 필드가 없음"
            if list(after) != list(before):
                return False, f"{index}번 게시글의 키 또는 키 순서가 바뀜"
            for key in before:
                if key in SUMMARY_FIELDS:
                    value = tweet_summarizer._get_reusable_value(after, key)
                    if value is None:
                        return False, f"{index}번 게시글의 {key} 가 실패 문구이거나 비어 있음"
                    if looks_non_korean(value):
                        return False, f"{index}번 게시글의 {key} 가 한국어가 아님"
                    findings = find_mixed_script(value, before.get("text"))
                    if findings:
                        return False, f"{index}번 게시글의 {key} 에 다른 문자가 섞임 ({'; '.join(findings)})"
                elif after[key] != before[key]:
                    return False, f"{index}번 게시글의 {key} 가 바뀜 (요약 필드가 아님)"
        elif after != before or list(after) != list(before):
            return False, f"{index}번 게시글이 바뀜 (지정한 대상이 아님)"
    return True, None


def resummarize_post(post: dict, stats) -> tuple:
    """
    게시글 1건을 저장된 값을 재사용하지 않고 다시 요약합니다. (summarize_post, reuse 없음)
    결과의 요약 필드 중 하나라도 한국어가 아니거나(non_korean_fields) 다른 문자가 섞였으면(mixed_script_fields)
    처음부터 다시 요약하며, 처음 포함 RESUMMARIZE_MAX_ATTEMPTS 번까지 합니다. 둘 다면 한국어가 아닌 것으로 본다.
    요약 자체가 실패하면(API 오류 등) 다시 시도하지 않습니다. (call_gemini_api 가 이미 재시도한다)
    :return: (결과 또는 None, 시도 횟수, 실패 사유 또는 None, 마지막으로 거절한 결과의 요약 필드 값 또는 None,
              마지막 결과에서 다른 문자가 섞인 곳 {필드 이름: 걸린 곳 목록} 또는 None (사유가 mixed_script 일 때만))
    """
    post_url = post.get("url")
    rejected, reason, mixed = None, None, None
    for attempt in range(1, RESUMMARIZE_MAX_ATTEMPTS + 1):
        result = summarize_post(post, stats)
        if result is None:
            return None, attempt, REASON_SUMMARY_FAILED, None, None
        bad_fields = non_korean_fields(result)
        mixed = None if bad_fields else mixed_script_fields(result)
        if not bad_fields and not mixed:
            return result, attempt, None, None, None
        rejected = summary_values(result)
        if bad_fields:
            reason = REASON_NON_KOREAN
            logger.warning(f"  한국어가 아닌 결과 ({', '.join(bad_fields)}), 시도 {attempt}/{RESUMMARIZE_MAX_ATTEMPTS}: {post_url}")
        else:
            reason = REASON_MIXED_SCRIPT
            detail = ", ".join(f"{name}: {'; '.join(findings)}" for name, findings in mixed.items())
            logger.warning(f"  다른 문자가 섞인 결과 ({detail}), 시도 {attempt}/{RESUMMARIZE_MAX_ATTEMPTS}: {post_url}")
    return None, RESUMMARIZE_MAX_ATTEMPTS, reason, rejected, (mixed or None)


def run_resummarize(store, targets: list, execute: bool = False, stop_requested=lambda: False,
                    summary: RunSummary = None, today: dt.date = None) -> RunSummary:
    """
    대상 (일자, url) 의 게시글만 저장된 값을 재사용하지 않고 다시 요약해 누적 파일의 그 자리에서 바꿉니다.
    - 오래된 일자부터, 일자 안에서는 대상 목록 순서대로 처리한다. 바뀌는 것은 요약 필드 값뿐이고 다른 값·항목 순서·키 순서는 그대로.
    - 처리 제외 일자(UTC 오늘·어제)는 읽지 않는다. 누적 파일이 없거나 형식이 잘못됐거나, url 이 없거나 겹치거나,
      한국어 원문이거나, 요약할 필드가 없는 대상은 실패(summary.failed)로 남긴다.
    - 요약 실패·한국어가 아니거나 다른 문자가 섞인 결과(RESUMMARIZE_MAX_ATTEMPTS 번)·게시글 단위 검사 실패는 쓰지 않고 기존 값을 둔다.
      같은 일자의 다른 대상은 그대로 반영한다.
    - execute=False 이면 Gemini 를 부르지 않고 찾은 대상과 예상 호출 수만 센다. (중단 규칙 미적용)
    - 중단 규칙(StopRules)에 걸리면 그 일자에서 완성한 게시글까지 반영하고 끝낸다. 남은 대상은 summary.pending 에 남긴다.
    """
    summary = summary if summary is not None else RunSummary()
    rules = StopRules(summary, stop_requested)
    by_date = group_targets_by_date(targets)
    dates = sorted(by_date)
    allowed_dates = set(select_dates(dates, today=today))
    logger.info(f"resummarize ({'실행' if execute else '미리보기'}): 대상 {sum(len(urls) for urls in by_date.values())}건, "
                f"일자 {len(dates)}개 {dates[0] + '~' + dates[-1] if dates else ''}")
    totals = Counter()
    done = set()   # 바꿨거나 실패로 남겼거나 미리보기로 확인한 (일자, url)
    record_unresolved = unresolved_recorder(summary, done)

    for ymd in dates:
        urls = by_date[ymd]
        if rules.signal_received():
            break
        agg = read_target_agg(store, ymd, urls, allowed_dates, summary, record_unresolved)
        if agg is None:
            totals.update(targets=len(urls), unresolved=len(urls))
            continue

        found = []   # (인덱스, url)
        expected_calls = 0
        for target_url in urls:
            index, reason = find_target_index(agg.posts, target_url)
            calls = estimate_gemini_calls(agg.posts[index]) if index is not None else 0
            if index is not None and calls == 0:
                reason = REASON_NOTHING_TO_SUMMARIZE
            if reason:
                record_unresolved(ymd, target_url, reason)
                continue
            found.append((index, target_url))
            expected_calls += calls
            logger.info(f"[{ymd}] 대상: {target_url} ({index}번 게시글, 예상 Gemini 호출 {calls}회)")
        row = {"posts": len(agg.posts), "targets": len(urls), "found": len(found),
               "unresolved": len(urls) - len(found), "expected_calls": expected_calls}
        summary.dates[ymd] = row
        totals.update(targets=row["targets"], found=row["found"], unresolved=row["unresolved"],
                      expected_calls=expected_calls)
        if not found:
            row["result"] = RESULT_NO_TARGET
            continue
        if not execute:
            done.update((ymd, target_url) for _, target_url in found)
            row["result"] = RESULT_PREVIEW
            continue

        updated = list(agg.posts)
        changed, changed_items, failed_cnt, retries = set(), [], 0, 0
        for index, target_url in found:
            if rules.signal_received():
                break
            post = agg.posts[index]
            stats = Counter()
            result, attempts, reason, rejected, mixed = resummarize_post(post, stats)
            summary.gemini_calls += stats["gemini_calls"]
            retries += attempts - 1
            if result is not None:
                ok, check_reason = check_only_fields_resummarized([post], [result], {0})
                if not ok:
                    logger.error(f"[{ymd}] 요약 필드 외에 다른 값이 바뀌어 쓰지 않습니다: {target_url} ({check_reason})")
                    result, reason, rejected = None, REASON_CHECK_FAILED, summary_values(result)
            done.add((ymd, target_url))
            if result is None:
                failed_cnt += 1
                item = {"date": ymd, "url": target_url, "reason": reason, "attempts": attempts,
                        "old": summary_values(post)}
                if rejected is not None:
                    item["rejected"] = rejected
                if reason == REASON_MIXED_SCRIPT and mixed:
                    item["mixed_script"] = mixed      # 어떤 글자가 걸렸는지 (실행 보고서)
                summary.failed.append(item)
                logger.warning(f"[{ymd}] 다시 요약하지 못해 기존 값을 둡니다 ({reason}): {target_url}")
                if rules.record_failure():
                    break
                continue
            rules.record_success(stats["gemini_calls"])
            updated[index] = result
            changed.add(index)
            changed_items.append({"date": ymd, "url": target_url, "attempts": attempts,
                                  "old": summary_values(post), "new": summary_values(result)})
            logger.info(f"[{ymd}] 다시 요약 완료 (시도 {attempts}회): {target_url}")

        row["replaced"], row["failed"], row["retries"] = len(changed), failed_cnt, retries
        totals.update(replaced=len(changed), failed=failed_cnt, retries=retries)
        if changed:
            result = apply_date(store, ymd, agg, updated,
                                lambda: check_only_fields_resummarized(agg.posts, updated, changed))
            record_apply_result(summary, ymd, result, changed_items)
        else:
            row["result"] = RESULT_NO_CHANGE

        if summary.stop_reason:
            break

    if summary.stop_reason:
        summary.pending = [{"date": ymd, "url": target_url}
                           for ymd in dates for target_url in by_date[ymd] if (ymd, target_url) not in done]
    finish_summary(summary)
    log_run_end("resummarize", execute, summary,
                f"대상 {totals['targets']}건, 찾음 {totals['found']}건, 처리할 수 없음 {totals['unresolved']}건"
                + (f", 예상 Gemini 호출 {totals['expected_calls']}회 "
                   f"(한국어가 아니거나 다른 문자가 섞인 결과로 다시 시도하면 최대 {totals['expected_calls'] * RESUMMARIZE_MAX_ATTEMPTS}회)"
                   if not execute else
                   f", 교체 {totals['replaced']}건, 실패 {totals['failed']}건, "
                   f"한국어가 아니거나 다른 문자가 섞여 다시 시도 {totals['retries']}회"))
    for item in summary.failed:
        logger.warning(f"  처리하지 못한 대상 [{item['date']}] {item['url']} ({item['reason']})")
    if summary.pending:
        logger.warning(f"  중단돼 처리하지 않은 대상 {len(summary.pending)}건: "
                       f"{[item['date'] + ' ' + item['url'] for item in summary.pending]}")
    return summary


# ============================================================
# ⑤ patch
# ============================================================

# 수정 목록 항목의 필수 키 (그 밖의 키는 무시한다)
PATCH_KEYS = ("ymd", "url", "field", "old", "new")
# 미리보기·로그에서 바꾸는 부분 앞뒤로 보여 줄 글자 수
PATCH_CONTEXT_WIDTH = 20

# 수정 1건의 판정 (실행 보고서 failed 의 patches[].result). 실패면 아래 사유 중 하나
PATCH_OK = "ok"                                 # old 가 원래 값에 정확히 한 번 나옴 (바꿀 수 있음)
PATCH_ALREADY_APPLIED = "already_applied"       # old 가 없고 new 가 있음
REASON_NO_FIELD = "no_field"                    # 지정한 필드가 없거나 값이 문자열이 아님
REASON_OLD_NOT_FOUND = "old_not_found"          # old 가 없음 (이미 적용됐다고 볼 수 없는 경우 포함, plan_post_patches)
REASON_OLD_MULTIPLE = "old_multiple"            # old 가 두 번 이상 나옴 (겹쳐 나오는 것도 센다)
REASON_OVERLAP = "overlap"                      # 같은 필드의 다른 수정과 바꿀 구간이 겹침
REASON_AMBIGUOUS_APPLIED = "ambiguous_applied"  # old 가 new 안에 들어 있고 값에 new 가 이미 있어 이미 적용됐는지 알 수 없음
# 결과 검사 실패는 resummarize 와 같은 REASON_CHECK_FAILED

# 한 글에 대한 판정 (PatchPlan.status)
PLAN_APPLY = "apply"
PLAN_ALREADY_APPLIED = "already_applied"
PLAN_FAILED = "failed"


def parse_patches(items) -> list:
    """
    수정 목록(JSON 에서 읽은 값)을 확인해 필수 키만 남긴 dict 목록으로 돌려줍니다. 파일 순서 그대로입니다.
    항목은 {"ymd", "url", "field", "old", "new"} 객체이고 모두 문자열이며, new 만 빈 문자열("", 문구를 지움)을 허용합니다.
    그 밖의 키(source, note, confidence 등)는 무시합니다.
    :raise ValueError: 목록이 아니거나 비었음, 항목 형식 오류, 잘못된 일자, url 이 http(s):// 로 시작하지 않음,
                       field 가 요약 필드가 아님, old == new, 완전히 같은 항목(무시하는 키 제외)의 중복
    """
    if not isinstance(items, list):
        raise ValueError("수정 목록은 JSON 배열이어야 합니다")
    if not items:
        raise ValueError("수정 목록이 비어 있습니다")
    patches, first_seen = [], {}
    for item_no, item in enumerate(items, start=1):
        where = f"{item_no}번째 항목"
        if not isinstance(item, dict):
            raise ValueError(f"{where}이 객체가 아닙니다")
        for key in PATCH_KEYS:
            if key not in item:
                raise ValueError(f"{where}에 {key} 가 없습니다")
            if not isinstance(item[key], str):
                raise ValueError(f"{where}의 {key} 가 문자열이 아닙니다")
            if key != "new" and not item[key]:
                raise ValueError(f"{where}의 {key} 가 비어 있습니다")
        patch = {key: item[key] for key in PATCH_KEYS}
        try:
            if not re.fullmatch(r"\d{8}", patch["ymd"]):
                raise ValueError(patch["ymd"])
            parse_ymd(patch["ymd"])
        except ValueError:
            raise ValueError(f"{where}의 일자가 잘못됐습니다 (yyyymmdd): {patch['ymd']}")
        if not patch["url"].startswith(("https://", "http://")):
            raise ValueError(f"{where}의 url 이 http(s):// 로 시작하지 않습니다: {patch['url']}")
        if patch["field"] not in SUMMARY_FIELDS:
            raise ValueError(f"{where}의 field 는 {', '.join(SUMMARY_FIELDS)} 중 하나여야 합니다: {patch['field']}")
        if patch["old"] == patch["new"]:
            raise ValueError(f"{where}의 old 와 new 가 같습니다")
        key = tuple(patch.values())
        if key in first_seen:
            raise ValueError(f"{first_seen[key]}번째 항목과 {item_no}번째 항목이 같습니다")
        first_seen[key] = item_no
        patches.append(patch)
    return patches


def read_patches_file(path: str) -> list:
    """
    수정 목록 파일(UTF-8 JSON)을 읽어 parse_patches 결과를 돌려줍니다.
    :raise OSError: 파일을 읽지 못함
    :raise ValueError: JSON 형식 오류, UTF-8 이 아님, parse_patches 의 형식 오류
    """
    with open(path, "r", encoding="utf-8") as f:
        try:
            items = json.load(f)
        except json.JSONDecodeError as e:
            raise ValueError(f"JSON 형식 오류: {e}") from e
    return parse_patches(items)


def find_all(text: str, sub: str) -> list:
    """text 에서 sub 가 나오는 모든 시작 위치. 겹쳐 나오는 것도 센다 ("ㅋㅋ" 는 "ㅋㅋㅋ" 안에 두 번)"""
    positions = []
    start = text.find(sub)
    while start != -1:
        positions.append(start)
        start = text.find(sub, start + 1)
    return positions


def locate_patch(value, patch: dict) -> tuple:
    """
    수정 1건을 지금 값(value)에서 찾아 판정합니다.
    :return: (판정, 시작 위치 또는 None, 설명 또는 None). 판정은 PATCH_OK, PATCH_ALREADY_APPLIED 또는 실패 사유
    """
    if not isinstance(value, str):
        return REASON_NO_FIELD, None, "필드가 없거나 값이 문자열이 아님"
    old, new = patch["old"], patch["new"]
    positions = find_all(value, old)
    new_found = new != "" and new in value
    if len(positions) > 1:
        return REASON_OLD_MULTIPLE, None, f"old 가 {len(positions)}번 나옴"
    if len(positions) == 1:
        # new 안에 old 가 들어 있으면("장비" -> "극저온 장비") 적용한 뒤에도 old 가 new 안에 남는다.
        # 값에 new 가 이미 있으면 이미 적용한 글인지 원래 그런 글인지 구별할 수 없고, 다시 바꾸면
        # "극저온 극저온 장비" 처럼 두 번 바뀌므로 실패로 둔다 (애매하면 실패)
        if old in new and new_found:
            return (REASON_AMBIGUOUS_APPLIED, positions[0],
                    "old 가 new 안에 들어 있고 값에 new 가 이미 있어 이미 적용됐는지 알 수 없음")
        return PATCH_OK, positions[0], None
    if new_found:
        return PATCH_ALREADY_APPLIED, None, None
    if new == "":
        # 지우는 수정은 적용한 뒤에 흔적이 남지 않아, 이미 적용한 것인지 old 를 잘못 적었거나 다른 실행이 값을 바꾼 것인지
        # 구별할 수 없다. 그래서 이미 적용됨으로 보지 않고 실패로 둔다 (애매하면 실패)
        return REASON_OLD_NOT_FOUND, None, "old 가 없음 (new 가 빈 문자열이라 이미 적용됐는지 알 수 없음)"
    return REASON_OLD_NOT_FOUND, None, "old 와 new 가 모두 없음"


def patched_value_problem(name: str, value: str, source) -> str:
    """
    수정 목록을 적용한 필드 값을 쓸 수 없으면 사유, 쓸 수 있으면 None.
    resummarize 결과와 같은 검사: 빈 값·실패 문구, 한국어가 아님(looks_non_korean), 다른 문자가 섞임(find_mixed_script, 원문 source 와 대조)
    """
    if tweet_summarizer._get_reusable_value({name: value}, name) is None:
        return f"{name} 가 실패 문구이거나 비어 있음"
    if looks_non_korean(value):
        return f"{name} 가 한국어가 아님"
    findings = find_mixed_script(value, source)
    if findings:
        return f"{name} 에 다른 문자가 섞임 ({'; '.join(findings)})"
    return None


@dataclass
class PatchPlan:
    """한 글에 대한 수정 목록의 판정 (plan_post_patches)"""
    status: str                                   # PLAN_APPLY | PLAN_ALREADY_APPLIED | PLAN_FAILED
    results: list                                 # 수정마다 {"field", "old", "new", "result", ["detail"]} (수정 목록 순서)
    starts: list                                  # 수정마다 원래 값에서 old 의 시작 위치 (찾지 못했으면 None)
    reason: str = None                            # (실패) 글의 실패 사유: 수정 목록 순서로 처음 걸린 사유
    detail: str = None                            # (결과 검사 실패) 걸린 곳 설명
    values: dict = field(default_factory=dict)    # (적용, 결과 검사 실패) 수정한 필드 -> 수정 목록을 적용한 값

    @property
    def fields(self) -> list:
        """수정하는 필드 이름 (SUMMARY_FIELDS 순서)"""
        return [name for name in SUMMARY_FIELDS if any(item["field"] == name for item in self.results)]


def plan_post_patches(post: dict, patches: list) -> PatchPlan:
    """
    한 글에 대한 수정 목록을 판정하고, 모두 적용할 수 있으면 적용한 값을 만듭니다. post 는 바꾸지 않습니다.
      - 수정마다 old 를 원래 값에서 찾는다(locate_patch). 앞 수정의 결과에 뒤 수정이 걸리지 않는다
      - 같은 필드에서 바꿀 구간이 겹치면 겹친 수정을 모두 overlap 으로 본다. 맞닿은 구간은 겹치지 않는다
      - 하나라도 실패면 글 전체를 실패로 본다 (전부 적용하거나 전부 적용하지 않음)
      - 모든 수정이 이미 적용됨이면 이미 적용된 글로 본다
      - 일부만 이미 적용됨이고 나머지는 바꿀 수 있으면, 수정 목록을 만든 뒤에 값이 바뀐 것이어서 이미 적용됐다고 볼 수 없다.
        이미 적용됨이던 수정을 old_not_found 로 바꿔 실패로 둔다 (애매하면 실패)
      - 적용한 값은 수정한 필드만 검사한다(patched_value_problem). 걸리면 사유 check_failed
    """
    results, starts = [], []
    for patch in patches:
        verdict, start, detail = locate_patch(post.get(patch["field"]), patch)
        item = {"field": patch["field"], "old": patch["old"], "new": patch["new"], "result": verdict}
        if detail:
            item["detail"] = detail
        results.append(item)
        starts.append(start)

    ok = [k for k, item in enumerate(results) if item["result"] == PATCH_OK]
    for a_pos, a in enumerate(ok):
        for b in ok[a_pos + 1:]:
            if results[a]["field"] != results[b]["field"]:
                continue
            if starts[a] < starts[b] + len(results[b]["old"]) and starts[b] < starts[a] + len(results[a]["old"]):
                for k, other in ((a, b), (b, a)):
                    results[k]["result"] = REASON_OVERLAP
                    results[k]["detail"] = f"같은 글의 {other + 1}번째 수정과 바꿀 구간이 겹침"

    verdicts = [item["result"] for item in results]
    if all(v == PATCH_ALREADY_APPLIED for v in verdicts):
        return PatchPlan(PLAN_ALREADY_APPLIED, results, starts)
    failures = [v for v in verdicts if v not in (PATCH_OK, PATCH_ALREADY_APPLIED)]
    if not failures and PATCH_ALREADY_APPLIED in verdicts:
        for item in results:
            if item["result"] == PATCH_ALREADY_APPLIED:
                item["result"] = REASON_OLD_NOT_FOUND
                item["detail"] = "old 가 없고 new 는 있지만 같은 글의 다른 수정이 적용 전이라 이미 적용됐다고 볼 수 없음"
        failures = [item["result"] for item in results if item["result"] != PATCH_OK]
    if failures:
        return PatchPlan(PLAN_FAILED, results, starts, reason=failures[0])

    # 모두 바꿀 수 있음: 필드마다 원래 값에서 뒤쪽 구간부터 바꾼다 (구간이 겹치지 않으므로 앞쪽 위치는 그대로다)
    values = {}
    for name in SUMMARY_FIELDS:
        located = sorted((k for k, item in enumerate(results) if item["field"] == name),
                         key=lambda k: starts[k], reverse=True)
        if not located:
            continue
        value = post[name]
        for k in located:
            value = value[:starts[k]] + results[k]["new"] + value[starts[k] + len(results[k]["old"]):]
        values[name] = value
    problems = [problem for name, value in values.items()
                if (problem := patched_value_problem(name, value, post.get("text")))]
    if problems:
        return PatchPlan(PLAN_FAILED, results, starts, reason=REASON_CHECK_FAILED, detail="; ".join(problems),
                         values=values)
    return PatchPlan(PLAN_APPLY, results, starts, values=values)


def check_only_patches_applied(original: list, updated: list, changed: dict) -> tuple:
    """
    updated 가 original 에서 changed 항목의 지정한 필드만 수정 목록을 적용한 값으로 바뀐 것인지 확인합니다.
    :param changed: {인덱스: 그 글의 수정 목록}
    changed 에 든 항목: url 이 original 안에서 하나뿐이고 수정 목록의 url 과 같으며, 원래 값에 수정 목록을 모두 적용할 수 있고
                       (plan_post_patches 의 판정이 적용, 결과 검사 포함), 지정한 필드는 적용한 값과 정확히 같고,
                       키·키 순서와 나머지 값은 그대로.
    나머지 항목: 원본과 같음
    :return: (통과 여부, 실패 사유)
    """
    if len(original) != len(updated):
        return False, f"게시글 수가 다름 ({len(original)} -> {len(updated)})"
    url_counts = Counter(post.get("url") for post in original)
    for index, (before, after) in enumerate(zip(original, updated)):
        if index in changed:
            patches = changed[index]
            before_url = before.get("url")
            if not isinstance(before_url, str) or not before_url:
                return False, f"{index}번 게시글에 url 이 없음"
            if url_counts[before_url] != 1:
                return False, f"{index}번 게시글의 url 이 누적 파일 안에서 겹침: {before_url}"
            if not patches or any(patch["url"] != before_url for patch in patches):
                return False, f"{index}번 게시글의 url 이 수정 목록의 url 과 다름"
            plan = plan_post_patches(before, patches)
            if plan.status != PLAN_APPLY:
                return False, f"{index}번 게시글에 수정 목록을 적용할 수 없음 ({plan.reason})"
            if list(after) != list(before):
                return False, f"{index}번 게시글의 키 또는 키 순서가 바뀜"
            for key in before:
                if key in plan.values:
                    if after[key] != plan.values[key]:
                        return False, f"{index}번 게시글의 {key} 가 수정 목록을 적용한 값과 다름"
                elif after[key] != before[key]:
                    return False, f"{index}번 게시글의 {key} 가 바뀜 (수정하지 않는 값)"
        elif after != before or list(after) != list(before):
            return False, f"{index}번 게시글이 바뀜 (수정 대상이 아님)"
    return True, None


def _show_text(text: str) -> str:
    """로그에 한 줄로 보이도록 줄바꿈을 \\n 으로 바꿉니다"""
    return text.replace("\r", "\\r").replace("\n", "\\n")


def patch_context(value: str, start: int, end: int, replacement: str, width: int = PATCH_CONTEXT_WIDTH) -> tuple:
    """
    value[start:end] 를 replacement 로 바꾸는 수정을 앞뒤 width 글자의 문맥과 함께 보여 줄 (수정 전, 수정 후) 문자열.
    바꾸는 부분은 ⟦ ⟧ 로 감싸고, 줄바꿈은 \\n 으로, 잘린 문맥은 … 로 표시합니다.
    """
    head = _show_text(value[max(0, start - width):start])
    tail = _show_text(value[end:end + width])
    prefix = "…" if start - width > 0 else ""
    suffix = "…" if end + width < len(value) else ""
    return (f"{prefix}{head}⟦{_show_text(value[start:end])}⟧{tail}{suffix}",
            f"{prefix}{head}⟦{_show_text(replacement)}⟧{tail}{suffix}")


def log_patch_plan(ymd: str, target_url: str, index: int, post: dict, plan: PatchPlan):
    """한 글의 판정과 수정마다의 수정 전후(앞뒤 문맥 포함)를 로그로 보여 줍니다. (미리보기와 실행 공통)"""
    if plan.status == PLAN_APPLY:
        logger.info(f"[{ymd}] 수정 대상: {target_url} ({index}번 게시글, 수정 {len(plan.results)}개)")
    elif plan.status == PLAN_ALREADY_APPLIED:
        logger.info(f"[{ymd}] 이미 적용된 글이라 바꾸지 않습니다: {target_url} ({index}번 게시글)")
    else:
        logger.warning(f"[{ymd}] 수정할 수 없는 글이라 그대로 둡니다 ({plan.reason}): {target_url} ({index}번 게시글)"
                       + (f" - {plan.detail}" if plan.detail else ""))
    for item, start in zip(plan.results, plan.starts):
        log = logger.info if item["result"] in (PATCH_OK, PATCH_ALREADY_APPLIED) else logger.warning
        label = "" if item["result"] == PATCH_OK else f" [{item['result']}]"
        if start is None:
            log(f"    {item['field']}{label}: old '{_show_text(item['old'])}' -> new '{_show_text(item['new'])}'"
                + (f" ({item['detail']})" if item.get("detail") else ""))
            continue
        before, after = patch_context(post[item["field"]], start, start + len(item["old"]), item["new"])
        log(f"    {item['field']}{label}: {before}"
            + (f" ({item['detail']})" if item.get("detail") else ""))
        log(f"    {' ' * len(item['field'] + label)}  -> {after}")


def run_patch(store, patches: list, execute: bool = False, stop_requested=lambda: False,
              summary: RunSummary = None, today: dt.date = None) -> RunSummary:
    """
    사람이 검토한 수정 목록(parse_patches)대로 지정한 글의 지정한 필드에서 old 부분만 new 로 바꿉니다. (Gemini 호출 없음)
    - 오래된 일자부터, 일자 안에서는 수정 목록에 글이 처음 나온 순서대로 판정한다. 같은 글의 수정은 파일 안 위치와 관계없이 함께 본다.
      바뀌는 것은 지정한 필드의 old 부분뿐이고 다른 값·항목 순서·키 순서는 그대로.
    - 한 글의 수정은 전부 적용하거나 전부 적용하지 않는다(plan_post_patches). 적용하지 못한 글은 실패(summary.failed)로 남기고
      같은 일자의 다른 글은 반영한다. 이미 적용된 글은 summary.already_applied 에 남기고 실패로 치지 않는다.
    - 처리 제외 일자(UTC 오늘·어제)는 읽지 않는다. 누적 파일이 없거나 형식이 잘못됐거나, url 이 없거나 겹치는 글은 실패로 남긴다.
      한국어 원문 글도 거부하지 않는다 (지정한 필드만 바꾸고 결과를 검사하므로).
    - execute=False 이면 쓰지 않고, 바꿀 글(summary.planned)과 실패할 글·사유를 보여 준다.
    - 종료 신호는 일자를 시작할 때마다 확인한다. (일자 안의 처리는 Gemini 를 부르지 않아 금방 끝난다) 남은 글은 summary.pending 에 남긴다.
    """
    summary = summary if summary is not None else RunSummary()
    by_date = group_targets_by_date((patch["ymd"], patch["url"]) for patch in patches)
    post_patches = {}
    for patch in patches:
        post_patches.setdefault((patch["ymd"], patch["url"]), []).append(patch)
    dates = sorted(by_date)
    allowed_dates = set(select_dates(dates, today=today))
    logger.info(f"patch ({'실행' if execute else '미리보기'}): 수정 {len(patches)}개, "
                f"게시글 {sum(len(urls) for urls in by_date.values())}건, "
                f"일자 {len(dates)}개 {dates[0] + '~' + dates[-1] if dates else ''}")
    totals = Counter()
    done = set()   # 바꿨거나 실패·이미 적용됨으로 남겼거나 미리보기로 확인한 (일자, url)
    record_unresolved = unresolved_recorder(summary, done)

    for ymd in dates:
        urls = by_date[ymd]
        if stop_requested():
            summary.stop_reason = "signal"
            logger.info(f"[{ymd}] 종료 신호를 받아 이 일자부터 처리하지 않습니다.")
            break
        patch_cnt = sum(len(post_patches[(ymd, target_url)]) for target_url in urls)
        agg = read_target_agg(store, ymd, urls, allowed_dates, summary, record_unresolved)
        if agg is None:
            summary.dates[ymd]["patches"] = patch_cnt
            totals.update(targets=len(urls), patches=patch_cnt, unresolved=len(urls))
            continue

        row = {"posts": len(agg.posts), "targets": len(urls), "patches": patch_cnt, "found": 0, "unresolved": 0,
               "to_change": 0, "already_applied": 0, "failed": 0}
        summary.dates[ymd] = row
        updated = list(agg.posts)
        changed, changed_items = {}, []
        for target_url in urls:
            index, reason = find_url_index(agg.posts, target_url)
            if reason:
                row["unresolved"] += 1
                record_unresolved(ymd, target_url, reason)
                continue
            row["found"] += 1
            done.add((ymd, target_url))
            post = agg.posts[index]
            plan = plan_post_patches(post, post_patches[(ymd, target_url)])
            log_patch_plan(ymd, target_url, index, post, plan)
            if plan.status == PLAN_ALREADY_APPLIED:
                row["already_applied"] += 1
                summary.already_applied.append({"date": ymd, "url": target_url, "fields": plan.fields})
            elif plan.status == PLAN_FAILED:
                row["failed"] += 1
                item = {"date": ymd, "url": target_url, "reason": plan.reason, "patches": plan.results,
                        "old": summary_values(post)}
                if plan.reason == REASON_CHECK_FAILED:
                    item["rejected"] = dict(plan.values)     # 수정 목록을 적용했지만 검사에 걸린 값
                    item["detail"] = plan.detail
                summary.failed.append(item)
            else:
                new_post = {**post, **plan.values}            # 있는 키만 바꾸므로 키 순서는 그대로
                updated[index] = new_post
                changed[index] = post_patches[(ymd, target_url)]
                changed_items.append({"date": ymd, "url": target_url, "fields": plan.fields,
                                      "old": summary_values(post), "new": summary_values(new_post)})
        row["to_change"] = len(changed)
        totals.update(targets=row["targets"], patches=patch_cnt, found=row["found"], unresolved=row["unresolved"],
                      to_change=row["to_change"], already_applied=row["already_applied"], failed=row["failed"])

        if not execute:
            row["result"] = RESULT_PREVIEW
            summary.planned.extend(changed_items)
        elif changed:
            result = apply_date(store, ymd, agg, updated,
                                lambda: check_only_patches_applied(agg.posts, updated, changed))
            record_apply_result(summary, ymd, result, changed_items)
        else:
            row["result"] = RESULT_NO_CHANGE

    if summary.stop_reason:
        summary.pending = [{"date": ymd, "url": target_url}
                           for ymd in dates for target_url in by_date[ymd] if (ymd, target_url) not in done]
    finish_summary(summary)
    log_run_end("patch", execute, summary,
                f"게시글 {totals['targets']}건(수정 {totals['patches']}개), 찾음 {totals['found']}건, "
                f"처리할 수 없음 {totals['unresolved']}건, {'바꿀' if not execute else '바꾸려 한'} 글 {totals['to_change']}건, "
                f"이미 적용됨 {totals['already_applied']}건, 수정할 수 없음 {totals['failed']}건",
                failed_message="수정하지 못한 게시글 {count}건 (기존 값을 그대로 둡니다. 수정 목록을 확인하세요)")
    for item in summary.failed:
        logger.warning(f"  처리하지 못한 대상 [{item['date']}] {item['url']} ({item['reason']})")
    if summary.pending:
        logger.warning(f"  중단돼 처리하지 않은 대상 {len(summary.pending)}건: "
                       f"{[item['date'] + ' ' + item['url'] for item in summary.pending]}")
    return summary


# ============================================================
# CLI
# ============================================================

COMMANDS = ("fix-korean", "retry-errors", "summarize", "resummarize", "patch")


def _ymd_arg(value: str) -> str:
    try:
        parse_ymd(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"잘못된 날짜 형식입니다: {value}. yyyymmdd 형식으로 입력해주세요.")
    return value


def _usernames_arg(value: str) -> tuple:
    usernames = tuple(name.strip() for name in value.split(",") if name.strip())
    if not usernames:
        raise argparse.ArgumentTypeError("계정을 하나 이상 쉼표로 구분해 입력해주세요.")
    return usernames


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="과거 트윗 요약 보완 배치 (1회성)")
    sub = parser.add_subparsers(dest="command", required=True)

    def add_common(p):
        p.add_argument("--start-ymd", type=_ymd_arg, default=None, help="시작 일자 (yyyymmdd, 포함)")
        p.add_argument("--end-ymd", type=_ymd_arg, default=None, help="끝 일자 (yyyymmdd, 포함)")
        p.add_argument("--execute", action="store_true", help="GCS 에 반영 (없으면 미리보기)")

    add_common(sub.add_parser("fix-korean", help="한국어 게시글의 translated_text 를 \"\" 로 바꿈 (Gemini 호출 없음)"))
    add_common(sub.add_parser("retry-errors", help="API 실패 문구가 든 값만 다시 요약"))
    p_summarize = sub.add_parser("summarize", help="누적 파일에 없는 게시글을 요약해 끝에 추가")
    add_common(p_summarize)
    p_summarize.add_argument("--usernames", type=_usernames_arg, default=DEFAULT_USERNAMES,
                             help=f"쉼표로 구분한 계정 (기본: {','.join(DEFAULT_USERNAMES)})")
    # 일자는 대상 파일에서 정해지므로 --start-ymd/--end-ymd 를, 대상을 url 로 지정하므로 --usernames 를 받지 않는다
    p_resummarize = sub.add_parser("resummarize", help="대상 파일로 지정한 게시글만 다시 요약해 그 자리에서 바꿈")
    p_resummarize.add_argument("--targets", required=True,
                               help="대상 파일 (한 줄에 'yyyymmdd url', 빈 줄과 # 으로 시작하는 줄은 무시)")
    p_resummarize.add_argument("--execute", action="store_true", help="GCS 에 반영 (없으면 미리보기)")
    # resummarize 와 같은 이유로 일자 범위·계정 옵션을 받지 않는다
    p_patch = sub.add_parser("patch", help="수정 목록(JSON)대로 지정한 글의 필드에서 깨진 부분만 바꿈 (Gemini 호출 없음)")
    p_patch.add_argument("--patches", required=True,
                         help='수정 목록 파일 (UTF-8 JSON 배열, 항목은 {"ymd", "url", "field", "old", "new"})')
    p_patch.add_argument("--execute", action="store_true", help="GCS 에 반영 (없으면 미리보기)")
    return parser


def sum_date_rows(rows: dict) -> dict:
    """일자별 결과에서 숫자 항목(최상위)만 더한 합계"""
    totals = Counter()
    for row in rows.values():
        for key, value in row.items():
            if isinstance(value, int) and not isinstance(value, bool):
                totals[key] += value
    return dict(totals)


def write_run_report(args, summary: RunSummary, started_at: dt.datetime, targets: list = None) -> str:
    """
    실행 보고서를 로컬 {LOCAL_WORK_DIR}/reports/{YYYYmmdd_HHMMSS}_{command}.json 에 씁니다. (GCS 에는 쓰지 않는다)
    resummarize 는 대상 파일 경로·대상 수·중단돼 처리하지 않은 대상(pending)을 더 남긴다.
    patch 는 수정 목록 파일 경로·수정 수·pending·이미 적용된 글(already_applied)·미리보기에서 바꿀 글(planned)을 더 남긴다.
    :param targets: (resummarize) 대상 파일에서 읽은 (일자, url) 목록, (patch) 수정 목록 파일에서 읽은 수정 목록
    :return: 저장한 경로
    """
    report = {
        "command": args.command,
        "execute": args.execute,
        "start_ymd": getattr(args, "start_ymd", None),     # resummarize 에는 일자 범위 인자가 없다
        "end_ymd": getattr(args, "end_ymd", None),
        "usernames": list(args.usernames) if args.command == "summarize" else None,
        "started_at": started_at.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "finished_at": utc_timestamp(),
        "exit_code": summary.exit_code,
        "stop_reason": summary.stop_reason,
        "gemini_calls": summary.gemini_calls,
        "totals": sum_date_rows(summary.dates),
        "uploaded_dates": summary.uploaded_dates,
        "conflict_dates": summary.conflict_dates,
        "verify_failed_dates": summary.verify_failed_dates,
        "bad_files": summary.bad_files,
        "failed": summary.failed,
        "changed": summary.changed,
        "dates": summary.dates,
    }
    if args.command == "resummarize":
        report["targets_file"] = args.targets
        report["target_count"] = len(targets) if targets is not None else None
        report["pending"] = summary.pending
    elif args.command == "patch":
        report["patches_file"] = args.patches
        report["patch_count"] = len(targets) if targets is not None else None
        report["pending"] = summary.pending
        report["already_applied"] = summary.already_applied
        report["planned"] = summary.planned
    file_name = f"{started_at.strftime('%Y%m%d_%H%M%S')}_{args.command}.json"
    # save_local_json 의 기본 폴더는 image_urls 보완 배치의 것이므로 반드시 이 배치의 폴더를 넘긴다
    return save_local_json(os.path.join("reports", file_name), report, local_dir=LOCAL_WORK_DIR)


def main(argv=None, store=None) -> int:
    """
    종료 코드: 모두 처리했으면 0. 중간에 멈췄거나, 실패한 게시글·건너뛴 일자(conflict, verify_failed)·
    건너뛴 파일(bad_files)이 하나라도 있거나, 예외가 나면 1. 실행 보고서는 어떤 경우에도 남긴다.
    """
    parser = build_parser()
    args = parser.parse_args(argv)
    if getattr(args, "start_ymd", None) and getattr(args, "end_ymd", None) and args.start_ymd > args.end_ymd:
        parser.error("--start-ymd 가 --end-ymd 보다 늦습니다.")
    targets = None
    if args.command == "resummarize":
        # 대상 파일 오류는 인자 오류로 거부한다 (저장소를 만들기 전)
        try:
            targets = read_targets_file(args.targets)
        except (OSError, ValueError) as e:
            parser.error(f"대상 파일을 읽지 못했습니다 ({args.targets}): {e}")
    elif args.command == "patch":
        # 수정 목록 오류도 인자 오류로 거부한다 (저장소를 만들기 전)
        try:
            targets = read_patches_file(args.patches)
        except (OSError, ValueError) as e:
            parser.error(f"수정 목록 파일을 읽지 못했습니다 ({args.patches}): {e}")

    logger.info(f"==== tweet_summary_backfill {args.command} ({'실행' if args.execute else '미리보기'}) ====")
    logger.info(f"args => {vars(args)}")

    started_at = dt.datetime.now(dt.timezone.utc)
    summary = RunSummary()
    stop_flag = {"stop": False}

    def handle_signal(signum, _frame):
        logger.warning(f"종료 신호({signal.Signals(signum).name})를 받았습니다. 지금까지 완성한 것을 반영하고 종료합니다.")
        stop_flag["stop"] = True

    try:
        store = store or create_store()
        if args.command not in ("resummarize", "patch"):
            dates = select_dates(store.list_agg_dates(), args.start_ymd, args.end_ymd)
        stop_requested = lambda: stop_flag["stop"]
        previous_handlers = {sig: signal.signal(sig, handle_signal) for sig in (signal.SIGINT, signal.SIGTERM)}
        try:
            if args.command == "fix-korean":
                run_fix_korean(store, dates, execute=args.execute, stop_requested=stop_requested, summary=summary)
            elif args.command == "retry-errors":
                run_retry_errors(store, dates, execute=args.execute, stop_requested=stop_requested, summary=summary)
            elif args.command == "summarize":
                run_summarize(store, dates, args.usernames, execute=args.execute,
                              stop_requested=stop_requested, summary=summary)
            elif args.command == "resummarize":
                run_resummarize(store, targets, execute=args.execute, stop_requested=stop_requested, summary=summary)
            else:
                run_patch(store, targets, execute=args.execute, stop_requested=stop_requested, summary=summary)
        finally:
            for sig, handler in previous_handlers.items():
                signal.signal(sig, handler)
    except Exception:
        logger.error("스크립트 실행 중 처리되지 않은 예외 발생", exc_info=True)
        summary.exit_code, summary.stop_reason = 1, "exception"
    except KeyboardInterrupt:
        # 종료 신호 처리기를 설치하기 전(저장소 준비·일자 목록 조회 중)에 Ctrl+C 를 누른 경우
        logger.warning("종료 신호 처리기를 설치하기 전에 중단됐습니다.")
        summary.exit_code, summary.stop_reason = 1, "signal"
    finally:
        finish_summary(summary)
        try:
            logger.info(f"실행 보고서: {write_run_report(args, summary, started_at, targets)}")
        except Exception:
            logger.error("실행 보고서를 쓰지 못했습니다", exc_info=True)
            summary.exit_code = 1

    logger.info(f"종료 코드 {summary.exit_code}")
    return summary.exit_code


if __name__ == "__main__":
    sys.exit(main())
