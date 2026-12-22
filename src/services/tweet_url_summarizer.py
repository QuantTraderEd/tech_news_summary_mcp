"""
트위터(X) 단건 URL 일회성 수집·번역·요약 및 운영 GCS 반영 CLI (수동 실행)

특정 트위터(X) 게시글 URL 을 입력받아 로그인·쿠키·브라우저 없이 FxTwitter 공개 API 로 원문·메타데이터·사진 URL 을 수집하고,
일일 배치(tweet_summarizer.py)와 동일한 길이·언어 기준으로 한국어 번역 및 제목·3줄 요약을 수행한 뒤
1차 데이터({계정명}_posts.json)와 2차 누적 데이터(summarized_posts_agg.json)를 로컬 및 운영 GCS 에 반영합니다.

개발 계획서: doc/plans/DEV_PLAN_TWEET_URL_SUMMARIZER_20261222.md

실행 모드 (상호 배타)
  --dry-run (기본) : 읽기 전용 계획 확인 (FxTwitter·Gemini·GCS 쓰기·로컬 쓰기 0회)
  --local-only     : FxTwitter 수집 + Gemini 번역·요약 + 로컬 1차/2차 JSON 저장·출력 (GCS 미접근)
  --execute        : 수집·번역·요약 검증 후 운영 GCS 1차·2차 안전 반영 + 로컬 동기화·보고서 저장
"""
import os
import re
import sys
import math
import site
import json
import signal
import logging
import argparse
import contextlib
import threading
import datetime as dt
from collections import Counter
from dataclasses import dataclass, field

src_path = os.path.dirname(__file__)
pjt_home_path = os.path.join(src_path, os.pardir, os.pardir)
pjt_home_path = os.path.abspath(pjt_home_path)
site.addsitedir(pjt_home_path)

from src.services import tweet_summarizer
from src.services import tweet_term_fix
from src.services import tweet_source_fetch as tsf
from src.services import tweet_summary_backfill as tsb
from src.services import tweet_scrapper_history as tsh
from src.services import tweet_image_url_backfill as tib
from src.services import tweet_screen_verify as tsv
from src.services import tweet_scrapper_post as tsp
from src.services.gemini_config import GeminiConfigError
from src.services.tweet_source_fetch import (
    FxStatusClient,
    Target,
    parse_status_url,
    created_at_from_post_id,
    post_ymd,
    author_screen_name,
    evaluate_status,
    describe_status,
    raw_path,
    load_raw_status,
    reserve_report_path,
    utc_timestamp,
    utc_now,
    FETCH_OK,
    FETCH_NOT_FOUND,
    FETCH_ERROR,
    MIN_DELAY_SECONDS,
    DEFAULT_DELAY_RANGE,
    REQUEST_TIMEOUT,
    MAX_CONSECUTIVE_FAILURES,
    POST_ID_PATTERN,
    SOURCE_REQUEST,
    SOURCE_CACHE,
    REASON_AUTHOR_MISMATCH,
    is_history_work_dir,
)
from src.services.tweet_summary_backfill import (
    SourceRestoreStore,
    UserPostsFile,
    parse_user_posts_object,
    serialize_user_posts,
    apply_date,
    check_only_posts_appended,
    summarize_with_checks,
    summarize_post,
    estimate_gemini_calls,
    is_summary_complete,
    describe_problems,
    SUMMARIZE_MODEL,
    SUMMARIZE_THINKING_LEVEL,
    is_gemini_blocked,
    RESULT_UPLOADED,
    RESULT_CONFLICT,
    RESULT_VERIFY_FAILED,
)
from src.services.tweet_scrapper_history import (
    USERNAME_PATTERN,
    PostsFormatError,
    merge_posts,
    parse_posts_bytes,
    serialize_posts,
    write_json_atomic,
    local_posts_path,
)
from src.services.tweet_image_url_backfill import (
    BUCKET_NAME,
    DATA_BASE_PATH,
    AGG_FILE_NAME,
    AggFile,
    AggFormatError,
    ConcurrentModificationError,
    parse_agg_bytes,
    serialize_agg,
    extract_post_id,
)

# --- 로거 설정 (진행 로그는 항상 stderr 로 출력) ---
logger = logging.getLogger(__file__)
formatter = logging.Formatter(
    "%(asctime)s [%(levelname)s] %(filename)s %(lineno)d: %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger.setLevel(logging.INFO)
stream_log = logging.StreamHandler(sys.stderr)
stream_log.setFormatter(formatter)
logger.addHandler(stream_log)

# --- 상수 ---
DEFAULT_WORK_DIR = os.path.join(pjt_home_path, "data", "tweet_one_shot")
DEFAULT_MAX_REQUESTS = 20
MAX_DELAY_SECONDS = 3600.0
GCS_BACKUP_BASE_PATH = "news_data_backup/url_summarizer"
DAILY_MAIL_FILE_NAME = "summarized_posts.json"

RUN_MODE_DRY_RUN = "dry_run"
RUN_MODE_LOCAL_ONLY = "local_only"
RUN_MODE_EXECUTE = "execute"

SUMMARIZE_MODE_QUALITY = "quality"
SUMMARIZE_MODE_DAILY = "daily"

ON_EXISTS_SKIP = "skip"
ON_EXISTS_REPLACE = "replace"

FORMAT_TEXT = "text"
FORMAT_JSON = "json"

# 글 단위 처리 상태
ITEM_OK = "ok"
ITEM_ALREADY_EXISTS = "already_exists"
ITEM_PLANNED = "planned"
ITEM_NOT_FOUND = "not_found"
ITEM_FETCH_ERROR = "fetch_error"
ITEM_CHECK_FAILED = "check_failed"
ITEM_SUMMARY_FAILED = "summary_failed"
ITEM_GEMINI_CONFIG_ERROR = "gemini_config_error"
ITEM_QUALITY_BLOCKED = "quality_blocked"
ITEM_LOCAL_ERROR = "local_error"
ITEM_BAD_FILE = "bad_file"
ITEM_CASE_CONFLICT = "case_conflict"
ITEM_DUPLICATE_IN_GCS = "duplicate_in_gcs"
ITEM_CONFLICT = "conflict"
ITEM_VERIFY_FAILED = "verify_failed"
ITEM_GCS_ERROR = "gcs_error"
ITEM_BATCH_WINDOW = "batch_window"
ITEM_PENDING = "pending"

KNOWN_DAILY_USERS_LOWER = frozenset(
    name.lower() for name in (*tsp.TARGET_USERNAMES, *tsp.TARGET_USERNAMES_2ND)
)

# /i/web/status/<id>, /i/status/<id> (+ 선택적 /photo/N, /video/N, 쿼리, 프래그먼트)
_WEB_STATUS_URL_PATTERN = re.compile(
    r"^https?://(?:www\.|mobile\.)?(?:x|twitter)\.com/i/(?:web/)?status/([^/?#]+)"
    r"(?:/(?:photo|video)/\d+)?/?(?:[?#].*)?$",
    re.IGNORECASE,
)
# 일반 URL 끝의 /photo/N 또는 /video/N 뷰어 경로 제거용
_MEDIA_SUFFIX_PATTERN = re.compile(
    r"^(https?://(?:www\.|mobile\.)?(?:x|twitter)\.com/[^/?#]+/status/[^/?#]+)"
    r"/(?:photo|video)/\d+(/?(?:[?#].*)?)$",
    re.IGNORECASE,
)
_SCHEME_HOST_PATTERN = re.compile(
    r"^(https?://(?:www\.|mobile\.)?(?:x|twitter)\.com)(/[^/?#]+)(/status/)(.*)$",
    re.IGNORECASE,
)


# ============================================================
# 로거 stderr 분리 컨텍스트
# ============================================================

def _managed_loggers() -> list:
    return [
        logger,
        tsf.logger,
        tsb.logger,
        tweet_summarizer.logger,
        tsh.logger,
        tib.logger,
        tsv.logger,
    ]


@contextlib.contextmanager
def redirect_loggers_to_stderr(quiet: bool = False):
    """
    재사용 모듈을 포함한 모든 로거의 StreamHandler 를 임시로 sys.stderr 로 전환해
    stdout 이 순수 출력(특히 --format json)만 담도록 보장하고, 종료 시 원래 스트림·레벨로 복원합니다.
    """
    saved_streams = []
    saved_levels = []
    seen_handlers = set()
    try:
        for log in _managed_loggers():
            if quiet:
                saved_levels.append((log, log.level))
                if log.level < logging.WARNING:
                    log.setLevel(logging.WARNING)
            for handler in log.handlers:
                if id(handler) in seen_handlers:
                    continue
                if isinstance(handler, logging.StreamHandler) and not isinstance(handler, logging.FileHandler):
                    seen_handlers.add(id(handler))
                    saved_streams.append((handler, handler.stream))
                    handler.setStream(sys.stderr)
        yield
    finally:
        for handler, orig_stream in saved_streams:
            handler.setStream(orig_stream)
        for log, orig_level in saved_levels:
            log.setLevel(orig_level)


# ============================================================
# 작업 폴더 가드 및 URL 파싱
# ============================================================

def _is_same_or_subpath(base: str, target: str) -> bool:
    base_real = os.path.realpath(base)
    target_real = os.path.realpath(target)
    try:
        return os.path.commonpath([base_real, target_real]) == base_real
    except ValueError:
        return False


def validate_work_dir(path: str) -> str:
    """
    --work-dir 이 금지 경로(프로젝트 루트 data/ 자체, data/tweet_history·data/backfill_summary·
    data/backfill_image_urls 및 그 하위)인지 검사합니다.
    :return: 정규화된 절대 경로
    :raise ValueError: 금지된 경로일 때
    """
    if not isinstance(path, str) or not path.strip():
        raise ValueError("--work-dir 경로가 비어 있습니다.")
    target_real = os.path.realpath(path)
    data_root = os.path.realpath(os.path.join(pjt_home_path, "data"))
    if target_real == data_root:
        raise ValueError(
            f"--work-dir 로 프로젝트 루트 data/ 자체는 쓸 수 없습니다. 하위 전용 폴더를 지정하세요: {path}"
        )
    if is_history_work_dir(path):
        raise ValueError(
            f"--work-dir 로 과거 일자 수집기 작업 폴더(data/tweet_history)나 그 하위는 쓸 수 없습니다: {path}"
        )
    if _is_same_or_subpath(tsb.LOCAL_WORK_DIR, path):
        raise ValueError(
            f"--work-dir 로 요약 보완 배치 작업 폴더(data/backfill_summary)나 그 하위는 쓸 수 없습니다: {path}"
        )
    if _is_same_or_subpath(tib.LOCAL_WORK_DIR, path):
        raise ValueError(
            f"--work-dir 로 이미지 보완 배치 작업 폴더(data/backfill_image_urls)나 그 하위는 쓸 수 없습니다: {path}"
        )
    return os.path.abspath(path)


@dataclass(frozen=True)
class ParsedTweetUrl:
    raw_url: str
    expected_user: str | None     # /i/web/status/<id> 또는 /i/status/<id> 형태면 None
    post_id: str                  # 1~20자리 숫자 문자열 (POST_ID_PATTERN)
    normalized_url: str           # https://x.com/{user}/status/{id} 또는 https://x.com/i/status/{id}
    estimated_ymd: str            # created_at_from_post_id(post_id) 로 계산한 예상 UTC 일자 (yyyymmdd)


def _estimated_ymd_from_post_id(post_id: str) -> str:
    try:
        created = created_at_from_post_id(post_id)
    except (OverflowError, OSError, ValueError) as e:
        raise ValueError(f"글 id 에서 작성 시각을 계산할 수 없음: {post_id}") from e
    return created.strftime("%Y%m%d")


def parse_tweet_url(raw_url: str) -> ParsedTweetUrl:
    """
    트위터(X) 글 URL 을 파싱·정규화하고 Snowflake ID 기준 예상 UTC 일자를 계산합니다.
    - x.com / twitter.com / www. / mobile. / 쿼리 / 프래그먼트 / 끝 '/' 허용
    - 끝의 /photo/<숫자>, /video/<숫자> 뷰어 경로 제거 후 tweet_source_fetch.parse_status_url 위임
    - /i/web/status/<id>, /i/status/<id> 는 expected_user=None 으로 허용
    :raise ValueError: URL 형식이 올바르지 않을 때
    """
    if not isinstance(raw_url, str) or not raw_url.strip():
        raise ValueError("URL 이 비어 있습니다.")
    cleaned = raw_url.strip()

    web_match = _WEB_STATUS_URL_PATTERN.match(cleaned)
    if web_match:
        post_id = web_match.group(1)
        if not POST_ID_PATTERN.match(post_id):
            raise ValueError(f"글 id 형식이 아님: {post_id}")
        return ParsedTweetUrl(
            raw_url=cleaned,
            expected_user=None,
            post_id=post_id,
            normalized_url=f"https://x.com/i/status/{post_id}",
            estimated_ymd=_estimated_ymd_from_post_id(post_id),
        )

    candidate = cleaned
    media_match = _MEDIA_SUFFIX_PATTERN.match(candidate)
    if media_match:
        candidate = media_match.group(1) + media_match.group(2)

    # 스킴·호스트·/status/ 대소문자 정규화 (계정명 대소문자는 그대로 유지)
    sh_match = _SCHEME_HOST_PATTERN.match(candidate)
    if sh_match:
        candidate = sh_match.group(1).lower() + sh_match.group(2) + "/status/" + sh_match.group(4)

    user, post_id = parse_status_url(candidate)
    return ParsedTweetUrl(
        raw_url=cleaned,
        expected_user=user,
        post_id=post_id,
        normalized_url=f"https://x.com/{user}/status/{post_id}",
        estimated_ymd=_estimated_ymd_from_post_id(post_id),
    )


def load_input_urls(cli_urls: list, urls_file: str = None) -> tuple:
    """
    위치 인자 URL 목록과 --urls-file 내용을 합쳐 파싱하고 post_id 기준으로 중복을 제거합니다.
    - 같은 post_id 가 같은 계정(대소문자 무시)이거나 한쪽이 None 이면 첫 등장 순서를 유지하며 중복 제거
    - 같은 post_id 에 서로 다른 두 계정이 지정되면 ValueError
    :return: (ParsedTweetUrl 목록, 중복 제거 건수)
    :raise ValueError: 입력이 없거나, 파일을 읽지 못하거나, 형식 오류·계정 충돌이 있을 때
    """
    raw_entries = []
    for url in cli_urls or []:
        raw_entries.append(("CLI", url))
    if urls_file is not None:
        try:
            with open(urls_file, "r", encoding="utf-8-sig") as f:
                for line_no, raw_line in enumerate(f, start=1):
                    line = raw_line.strip()
                    if not line or line.startswith("#"):
                        continue
                    raw_entries.append((f"{urls_file}:{line_no}", line))
        except OSError as e:
            raise ValueError(f"--urls-file 을 읽을 수 없습니다: {urls_file} ({e})") from e

    if not raw_entries:
        raise ValueError("처리할 트위터(X) URL 을 하나 이상 지정하세요 (위치 인자 또는 --urls-file).")

    parsed_list = []
    seen_index = {}   # post_id -> parsed_list index
    duplicates = 0

    for origin, raw_url in raw_entries:
        try:
            parsed = parse_tweet_url(raw_url)
        except ValueError as e:
            raise ValueError(f"[{origin}] 잘못된 URL ({raw_url}): {e}") from e

        if parsed.post_id in seen_index:
            idx = seen_index[parsed.post_id]
            prev = parsed_list[idx]
            if prev.expected_user is not None and parsed.expected_user is not None:
                if prev.expected_user.lower() != parsed.expected_user.lower():
                    raise ValueError(
                        f"[{origin}] 같은 글 id({parsed.post_id})에 서로 다른 계정이 지정되었습니다: "
                        f"{prev.expected_user} vs {parsed.expected_user}"
                    )
            elif prev.expected_user is None and parsed.expected_user is not None:
                # 첫 등장 순서는 유지하면서 확인된 계정 정보를 채운다
                parsed_list[idx] = parsed
            duplicates += 1
            continue

        seen_index[parsed.post_id] = len(parsed_list)
        parsed_list.append(parsed)

    return parsed_list, duplicates


def is_extra_account(username: str | None) -> bool:
    """일일 배치 대상(TARGET_USERNAMES·TARGET_USERNAMES_2ND) 밖의 외부 계정인지 판정합니다."""
    if not username:
        return False
    return username.lower() not in KNOWN_DAILY_USERS_LOWER


# ============================================================
# 비로그인 수집 및 검증 (FxStatusClient·evaluate_status 재사용)
# ============================================================

@dataclass
class FetchOutcome:
    ok: bool
    status_code: str                  # ITEM_OK, ITEM_NOT_FOUND, ITEM_FETCH_ERROR, ITEM_CHECK_FAILED
    source: str | None = None         # SOURCE_CACHE, SOURCE_REQUEST
    http_status: int | None = None
    post: dict | None = None          # 표준 5키 (url, id, created_at, text, image_urls)
    user: str | None = None
    ymd: str | None = None
    meta: dict = field(default_factory=dict)
    reasons: list = field(default_factory=list)
    warnings: list = field(default_factory=list)
    detail: str | None = None
    requested_network: bool = False


def _enrich_status_meta(status: dict) -> tuple:
    """describe_status 결과에 인용(quote)·X Article(article) 여부와 경고 목록을 덧붙입니다."""
    meta = describe_status(status)
    meta["has_quote"] = bool(status.get("quote"))
    meta["has_article"] = bool(status.get("article"))
    warnings = []
    if meta["has_article"]:
        warnings.append("X Article 이 포함된 글입니다. FxTwitter 응답에서 장문 Article 본문이 누락될 수 있습니다.")
    if meta["has_quote"]:
        warnings.append("인용 글(quote)이 포함되어 있습니다. 인용 원문과 인용 사진은 본문에 포함되지 않습니다.")
    if meta["is_reply"]:
        warnings.append("답글(reply) 게시글입니다.")
    if meta["has_video"]:
        warnings.append("동영상 첨부 글입니다. 동영상·썸네일은 image_urls 에 포함되지 않습니다.")
    return meta, warnings


def _build_eval_target(parsed: ParsedTweetUrl, status: dict) -> tuple:
    """
    evaluate_status 에 넘길 Target 을 만듭니다.
    /i/web/status/<id> 처럼 expected_user 가 None 이면 응답의 author.screen_name 을 검증해 사용합니다.
    :return: (Target 또는 None, 실패 사유 목록)
    """
    if parsed.expected_user is not None:
        return Target(user=parsed.expected_user, post_id=parsed.post_id, url=parsed.normalized_url), []
    resolved = author_screen_name(status)
    if resolved is None or not USERNAME_PATTERN.match(resolved):
        return None, [REASON_AUTHOR_MISMATCH]
    return Target(user=resolved, post_id=parsed.post_id, url=f"https://x.com/{resolved}/status/{parsed.post_id}"), []


def evaluate_cached_status(parsed: ParsedTweetUrl, work_dir: str) -> tuple:
    """
    로컬 raw/{post_id}.json 캐시를 읽기 전용으로 확인해 (post, user, ymd, meta) 를 반환합니다.
    캐시가 없거나 검증에 실패하면 (None, None, None, None).
    """
    cache_file = raw_path(work_dir, parsed.post_id)
    if not os.path.exists(cache_file):
        return None, None, None, None
    status = load_raw_status(cache_file, fallback_note="캐시를 쓰지 않습니다")
    if status is None:
        return None, None, None, None
    target, pre_reasons = _build_eval_target(parsed, status)
    if pre_reasons or target is None:
        return None, None, None, None
    post, reasons = evaluate_status(status, target)
    if reasons or post is None:
        return None, None, None, None
    meta, _ = _enrich_status_meta(status)
    user = post["url"].split("/")[3]
    return post, user, post_ymd(post), meta


def fetch_tweet(parsed: ParsedTweetUrl, work_dir: str, client, refetch: bool = False) -> FetchOutcome:
    """
    비로그인 경로(로컬 캐시 우선 -> FxStatusClient)로 글 1건을 수집하고 표준 5키로 검증·변환합니다.
    """
    cache_file = raw_path(work_dir, parsed.post_id)
    status = None if refetch else load_raw_status(cache_file)
    source = SOURCE_CACHE
    http_status = None
    requested_network = False

    if status is None:
        source = SOURCE_REQUEST
        requested_network = True
        result = client.fetch(parsed.post_id)
        http_status = result.http_status
        if result.kind == FETCH_NOT_FOUND:
            return FetchOutcome(
                ok=False,
                status_code=ITEM_NOT_FOUND,
                source=source,
                http_status=http_status,
                detail=result.detail,
                requested_network=True,
            )
        if result.kind != FETCH_OK:
            return FetchOutcome(
                ok=False,
                status_code=ITEM_FETCH_ERROR,
                source=source,
                http_status=http_status,
                detail=result.detail,
                requested_network=True,
            )
        write_json_atomic(
            cache_file,
            {
                "post_id": parsed.post_id,
                "url": parsed.normalized_url,
                "fetched_at": utc_timestamp(),
                "http_status": http_status,
                "body": result.body,
            },
        )
        status = result.body["status"]

    meta, warnings = _enrich_status_meta(status)
    target, pre_reasons = _build_eval_target(parsed, status)
    if pre_reasons or target is None:
        return FetchOutcome(
            ok=False,
            status_code=ITEM_CHECK_FAILED,
            source=source,
            http_status=http_status,
            meta=meta,
            reasons=pre_reasons,
            warnings=warnings,
            detail=f"응답 검사 실패: {pre_reasons}",
            requested_network=requested_network,
        )

    post, reasons = evaluate_status(status, target)
    if reasons or post is None:
        return FetchOutcome(
            ok=False,
            status_code=ITEM_CHECK_FAILED,
            source=source,
            http_status=http_status,
            meta=meta,
            reasons=reasons,
            warnings=warnings,
            detail=f"응답 검사 실패: {reasons}",
            requested_network=requested_network,
        )

    user = post["url"].split("/")[3]
    ymd = post_ymd(post)
    for warn in warnings:
        logger.warning(f"  [주의] {post['url']}: {warn}")
    return FetchOutcome(
        ok=True,
        status_code=ITEM_OK,
        source=source,
        http_status=http_status,
        post=post,
        user=user,
        ymd=ymd,
        meta=meta,
        warnings=warnings,
        requested_network=requested_network,
    )


# ============================================================
# 번역·요약 (일일 배치와 동일한 길이·언어 기준, 기존 함수 재사용)
# ============================================================

@dataclass
class SummarizeOutcome:
    ok: bool
    mode: str
    model: str
    thinking_level: str | None
    post: dict | None = None
    gemini_calls: int = 0
    attempts: int = 0
    problems: dict = field(default_factory=dict)
    fixes: list = field(default_factory=list)
    rejections: list = field(default_factory=list)
    reason: str | None = None


def summarize_tweet(post: dict, mode: str = SUMMARIZE_MODE_QUALITY, terms=None) -> SummarizeOutcome:
    """
    표준 5키 게시글 1건을 일일 배치와 동일한 길이·언어 기준으로 번역·요약합니다.
    - quality (기본): tweet_summary_backfill.summarize_with_checks (gemini-helium + 교정·검사·재요청)
    - daily         : tweet_summary_backfill.summarize_post (gemini-3.5-flash-lite, 일일 배치 동일)
    GeminiConfigError 는 삼키지 않고 그대로 전파합니다.
    """
    stats = Counter()
    if mode == SUMMARIZE_MODE_QUALITY:
        active_terms = terms if terms is not None else tweet_term_fix.load_terms()
        checked = summarize_with_checks(post, stats, active_terms)
        return SummarizeOutcome(
            ok=checked.post is not None,
            mode=mode,
            model=SUMMARIZE_MODEL,
            thinking_level=SUMMARIZE_THINKING_LEVEL,
            post=checked.post,
            gemini_calls=stats["gemini_calls"],
            attempts=checked.attempts,
            problems=dict(checked.problems),
            fixes=list(checked.fixes),
            rejections=list(checked.rejections),
            reason=checked.reason,
        )
    if mode == SUMMARIZE_MODE_DAILY:
        result = summarize_post(post, stats)
        return SummarizeOutcome(
            ok=result is not None,
            mode=mode,
            model=tweet_summarizer.GEMINI_MODEL,
            thinking_level=None,
            post=result,
            gemini_calls=stats["gemini_calls"],
            attempts=1,
            reason=None if result is not None else "summary_failed",
        )
    raise ValueError(f"지원하지 않는 요약 모드입니다: {mode}")


# ============================================================
# 게시글 동일성 판정(url + post_id) 및 로컬 1차·2차 저장
# ============================================================

def post_identifier(post: dict) -> str | None:
    """게시글의 post_id 를 id 필드 또는 url(/status/<id>)에서 추출합니다."""
    if not isinstance(post, dict):
        return None
    raw_id = post.get("id")
    if isinstance(raw_id, int) and not isinstance(raw_id, bool):
        raw_id = str(raw_id)
    if isinstance(raw_id, str) and POST_ID_PATTERN.match(raw_id):
        return raw_id
    return extract_post_id(post.get("url"))


def find_matching_indices(posts: list, target_url: str | None, target_post_id: str | None) -> list:
    """목록에서 url 일치 또는 post_id 일치하는 모든 항목의 인덱스를 반환합니다."""
    matches = []
    for idx, item in enumerate(posts or []):
        if not isinstance(item, dict):
            continue
        item_url = item.get("url")
        if target_url and isinstance(item_url, str) and item_url == target_url:
            matches.append(idx)
            continue
        if target_post_id and post_identifier(item) == target_post_id:
            matches.append(idx)
    return matches


def local_agg_path(work_dir: str, ymd: str) -> str:
    """로컬 2차 누적 파일 경로: {work_dir}/{yyyymmdd}/summarized_posts_agg.json"""
    return os.path.join(work_dir, ymd, AGG_FILE_NAME)


def save_local_user_posts(work_dir: str, ymd: str, user: str, post: dict,
                          on_exists: str = ON_EXISTS_SKIP) -> tuple:
    """
    로컬 1차 파일({work_dir}/{ymd}/{user}_posts.json)에 게시글을 병합·저장합니다.
    신규 추가 시 tweet_scrapper_history.merge_posts 를 직접 재사용합니다.
    :return: (저장 경로, action: created|appended|replaced|already_exists)
    :raise PostsFormatError: 기존 로컬 파일이 파손된 경우 (덮어쓰지 않음)
    :raise ValueError: on_exists=replace 인데 동일 글이 2건 이상 중복된 경우
    """
    path = local_posts_path(user, ymd, work_dir)
    if not os.path.exists(path):
        write_json_atomic(path, {"data": [post]})
        return path, "created"

    with open(path, "rb") as f:
        existing = parse_posts_bytes(f.read())

    matches = find_matching_indices(existing, post.get("url"), post_identifier(post))
    if not matches:
        merged, _ = merge_posts(existing, [post])
        write_json_atomic(path, {"data": merged})
        return path, "appended"
    if on_exists == ON_EXISTS_SKIP:
        return path, "already_exists"
    if len(matches) >= 2:
        raise ValueError(f"로컬 1차 파일에 같은 글이 {len(matches)}건 중복되어 replace 할 수 없습니다: {path}")
    updated = list(existing)
    updated[matches[0]] = post
    write_json_atomic(path, {"data": updated})
    return path, "replaced"


def save_local_agg_posts(work_dir: str, ymd: str, summarized_post: dict,
                         on_exists: str = ON_EXISTS_SKIP) -> tuple:
    """
    로컬 2차 파일({work_dir}/{ymd}/summarized_posts_agg.json)에 번역·요약 결과를 저장합니다.
    :return: (저장 경로, action: created|appended|replaced|already_exists)
    :raise AggFormatError: 기존 로컬 파일이 파손된 경우 (덮어쓰지 않음)
    :raise ValueError: on_exists=replace 인데 동일 글이 2건 이상 중복된 경우
    """
    path = local_agg_path(work_dir, ymd)
    if not os.path.exists(path):
        write_json_atomic(path, [summarized_post])
        return path, "created"

    with open(path, "rb") as f:
        existing = parse_agg_bytes(f.read())

    matches = find_matching_indices(existing, summarized_post.get("url"), post_identifier(summarized_post))
    if not matches:
        updated = list(existing) + [summarized_post]
        write_json_atomic(path, updated)
        return path, "appended"
    if on_exists == ON_EXISTS_SKIP:
        return path, "already_exists"
    if len(matches) >= 2:
        raise ValueError(f"로컬 2차 파일에 같은 글이 {len(matches)}건 중복되어 replace 할 수 없습니다: {path}")
    updated = list(existing)
    updated[matches[0]] = summarized_post
    write_json_atomic(path, updated)
    return path, "replaced"


# ============================================================
# 실행 결과 및 --local-only 실행기
# ============================================================

@dataclass
class RunResult:
    run_mode: str
    summarize_mode: str
    on_exists: str
    exit_code: int = 0
    stop_reason: str | None = None
    report_path: str | None = None
    items: list = field(default_factory=list)
    fx_requests: int = 0
    cache_hits: int = 0
    gemini_calls: int = 0
    duplicates_removed: int = 0

    def to_dict(self) -> dict:
        succeeded = sum(1 for item in self.items if item["status"] in (ITEM_OK, ITEM_PLANNED))
        already_exists = sum(1 for item in self.items if item["status"] == ITEM_ALREADY_EXISTS)
        failed = len(self.items) - succeeded - already_exists
        return {
            "run_mode": self.run_mode,
            "summarize_mode": self.summarize_mode,
            "on_exists": self.on_exists,
            "exit_code": self.exit_code,
            "stop_reason": self.stop_reason,
            "report_path": self.report_path,
            "totals": {
                "targets": len(self.items),
                "succeeded": succeeded,
                "already_exists": already_exists,
                "failed": failed,
                "fx_requests": self.fx_requests,
                "cache_hits": self.cache_hits,
                "gemini_calls": self.gemini_calls,
                "duplicates_removed": self.duplicates_removed,
            },
            "items": self.items,
        }


def _make_base_item(parsed: ParsedTweetUrl) -> dict:
    return {
        "raw_url": parsed.raw_url,
        "url": parsed.normalized_url,
        "post_id": parsed.post_id,
        "user": parsed.expected_user,
        "ymd": parsed.estimated_ymd,
        "status": ITEM_PENDING,
        "source": None,
        "is_extra_account": is_extra_account(parsed.expected_user) if parsed.expected_user else None,
        "post": None,
        "meta": {},
        "summary": None,
        "gcs": None,
        "local_files": {},
        "warnings": [],
        "detail": None,
    }


def _summary_dict(outcome: SummarizeOutcome) -> dict:
    return {
        "mode": outcome.mode,
        "model": outcome.model,
        "thinking_level": outcome.thinking_level,
        "gemini_calls": outcome.gemini_calls,
        "attempts": outcome.attempts,
        "problems": outcome.problems,
        "fixes": outcome.fixes,
        "rejections": outcome.rejections,
        "reason": outcome.reason,
    }


def run_local_only(
    targets: list,
    work_dir: str,
    client,
    *,
    mode: str = SUMMARIZE_MODE_QUALITY,
    on_exists: str = ON_EXISTS_SKIP,
    refetch: bool = False,
    max_requests: int = DEFAULT_MAX_REQUESTS,
    stop_requested=lambda: False,
    terms=None,
    duplicates_removed: int = 0,
) -> RunResult:
    """
    --local-only 실행기: FxTwitter 수집 + Gemini 번역·요약 + 로컬 1차/2차 JSON 저장·출력.
    GCS 클라이언트를 생성하거나 GCS 에 접근하지 않습니다.
    """
    run_res = RunResult(
        run_mode=RUN_MODE_LOCAL_ONLY,
        summarize_mode=mode,
        on_exists=on_exists,
        duplicates_removed=duplicates_removed,
    )
    active_terms = terms if (terms is not None or mode != SUMMARIZE_MODE_QUALITY) else tweet_term_fix.load_terms()
    consecutive_failures = 0

    for idx, parsed in enumerate(targets, start=1):
        if stop_requested():
            run_res.stop_reason = "signal"
            run_res.exit_code = 1
            for rem in targets[idx - 1:]:
                pending = _make_base_item(rem)
                pending["detail"] = "종료 신호로 중단됨"
                run_res.items.append(pending)
            break

        item = _make_base_item(parsed)
        cache_exists = (not refetch) and os.path.exists(raw_path(work_dir, parsed.post_id))
        if not cache_exists and run_res.fx_requests >= max_requests:
            run_res.stop_reason = "max_requests"
            run_res.exit_code = 1
            for rem in targets[idx - 1:]:
                pending = _make_base_item(rem)
                pending["detail"] = f"최대 요청 수(--max-requests {max_requests}) 도달"
                run_res.items.append(pending)
            break

        logger.info(f"[{idx}/{len(targets)}] 수집 시작: {parsed.normalized_url}")
        fetched = fetch_tweet(parsed, work_dir, client, refetch=refetch)
        if fetched.requested_network:
            run_res.fx_requests += 1
        elif fetched.source == SOURCE_CACHE:
            run_res.cache_hits += 1

        item["source"] = fetched.source
        item["meta"] = fetched.meta
        item["warnings"].extend(fetched.warnings)

        if not fetched.ok:
            item["status"] = fetched.status_code
            item["detail"] = fetched.detail
            run_res.exit_code = 1
            run_res.items.append(item)
            logger.warning(f"[{idx}/{len(targets)}] 수집 실패 ({fetched.status_code}): {parsed.normalized_url} ({fetched.detail})")
            if fetched.status_code == ITEM_FETCH_ERROR:
                consecutive_failures += 1
                if consecutive_failures >= MAX_CONSECUTIVE_FAILURES:
                    run_res.stop_reason = "consecutive_failures"
                    logger.error(f"FxTwitter 요청 실패가 {consecutive_failures}회 연속 발생해 중단합니다.")
                    for rem in targets[idx:]:
                        pending = _make_base_item(rem)
                        pending["detail"] = "연속 요청 실패로 중단됨"
                        run_res.items.append(pending)
                    break
            else:
                consecutive_failures = 0
            continue

        consecutive_failures = 0
        post = fetched.post
        user = fetched.user
        ymd = fetched.ymd
        item["url"] = post["url"]
        item["user"] = user
        item["ymd"] = ymd
        item["is_extra_account"] = is_extra_account(user)
        item["post"] = post
        if item["is_extra_account"]:
            item["warnings"].append(f"일일 배치 목록 외 계정(@{user})입니다. tech_news_search 동기화 시 extra 그룹으로 분류됩니다.")

        # 1차 로컬 저장
        try:
            primary_path, primary_action = save_local_user_posts(work_dir, ymd, user, post, on_exists=on_exists)
            item["local_files"]["user_posts"] = primary_path
            item["local_files"]["user_posts_action"] = primary_action
        except (OSError, PostsFormatError, ValueError) as e:
            item["status"] = ITEM_LOCAL_ERROR
            item["detail"] = f"로컬 1차 파일 저장 실패: {e}"
            run_res.exit_code = 1
            run_res.items.append(item)
            logger.error(f"[{idx}/{len(targets)}] {item['detail']}")
            continue

        # 번역·요약
        try:
            sum_outcome = summarize_tweet(post, mode=mode, terms=active_terms)
        except GeminiConfigError as e:
            item["status"] = ITEM_GEMINI_CONFIG_ERROR
            item["detail"] = str(e)
            run_res.exit_code = 1
            run_res.stop_reason = "gemini_config_error"
            run_res.items.append(item)
            logger.error(f"[{idx}/{len(targets)}] Gemini 설정 오류: {e}")
            for rem in targets[idx:]:
                pending = _make_base_item(rem)
                pending["detail"] = "Gemini 설정 오류로 중단됨"
                run_res.items.append(pending)
            break

        run_res.gemini_calls += sum_outcome.gemini_calls
        item["summary"] = _summary_dict(sum_outcome)

        if not sum_outcome.ok or sum_outcome.post is None:
            item["status"] = ITEM_SUMMARY_FAILED
            item["detail"] = f"번역·요약 실패 ({sum_outcome.reason or 'summary_failed'})"
            run_res.exit_code = 1
            run_res.items.append(item)
            logger.error(f"[{idx}/{len(targets)}] {item['detail']}: {post['url']}")
            if is_gemini_blocked():
                run_res.stop_reason = "gemini_cooldown"
                for rem in targets[idx:]:
                    pending = _make_base_item(rem)
                    pending["detail"] = "Gemini 쿨다운으로 중단됨"
                    run_res.items.append(pending)
                break
            continue

        summarized_post = sum_outcome.post
        item["post"] = summarized_post
        if sum_outcome.problems:
            msg = f"품질 경고 남음 ({describe_problems(sum_outcome.problems)})"
            item["warnings"].append(msg)
            logger.warning(f"[{idx}/{len(targets)}] {msg}: {post['url']}")

        # 2차 로컬 저장
        try:
            agg_path, agg_action = save_local_agg_posts(work_dir, ymd, summarized_post, on_exists=on_exists)
            item["local_files"]["agg_posts"] = agg_path
            item["local_files"]["agg_posts_action"] = agg_action
        except (OSError, AggFormatError, ValueError) as e:
            item["status"] = ITEM_LOCAL_ERROR
            item["detail"] = f"로컬 2차 파일 저장 실패: {e}"
            run_res.exit_code = 1
            run_res.items.append(item)
            logger.error(f"[{idx}/{len(targets)}] {item['detail']}")
            continue

        item["status"] = ITEM_OK
        run_res.items.append(item)
        logger.info(
            f"[{idx}/{len(targets)}] 로컬 완료: {post['url']} (ymd={ymd}, "
            f"gemini_calls={sum_outcome.gemini_calls}, 1차={primary_action}, 2차={agg_action})"
        )

    return run_res


# ============================================================
# 출력 포맷터 (text / json — 마크다운 저장·출력 없음)
# ============================================================

def format_json_output(result: RunResult) -> str:
    return json.dumps(result.to_dict(), ensure_ascii=False, indent=2)


def format_text_output(result: RunResult) -> str:
    mode_labels = {
        RUN_MODE_DRY_RUN: "DRY-RUN (읽기 전용)",
        RUN_MODE_LOCAL_ONLY: "LOCAL-ONLY (로컬 전용, GCS 미접근)",
        RUN_MODE_EXECUTE: "EXECUTE (운영 GCS 반영)",
    }
    lines = [
        f"=== 트위터 단건 URL 요약기 [{mode_labels.get(result.run_mode, result.run_mode)}] ===",
        f"요약 모드: {result.summarize_mode} | 중복 처리: {result.on_exists} | 대상: {len(result.items)}건",
    ]
    for idx, item in enumerate(result.items, start=1):
        lines.append("-" * 60)
        user_str = f"@{item['user']}" if item.get("user") else "(계정 미확인)"
        extra_tag = " [extra]" if item.get("is_extra_account") else ""
        lines.append(f"[{idx}/{len(result.items)}] {item['url']} ({user_str}{extra_tag}, ymd={item.get('ymd')})")
        lines.append(f"  상태: {item['status']}" + (f" | 출처: {item['source']}" if item.get("source") else ""))
        if item.get("detail"):
            lines.append(f"  상세: {item['detail']}")

        post = item.get("post")
        if isinstance(post, dict):
            text = post.get("text") or ""
            images = post.get("image_urls") or []
            lines.append(f"  작성시각: {post.get('created_at')} | 원문 {len(text)}자 | 사진 {len(images)}장")
            if "title" in post and post["title"]:
                lines.append(f"  제목: {post['title']}")
            if "summary" in post and post["summary"]:
                lines.append("  요약:")
                for sline in str(post["summary"]).splitlines():
                    lines.append(f"    {sline}")
            if "translated_text" in post:
                translated = post["translated_text"]
                if translated == "":
                    lines.append("  번역: (한국어 원문으로 생략)")
                else:
                    lines.append("  번역:")
                    for tline in str(translated).splitlines():
                        lines.append(f"    {tline}")
            lines.append("  원문:")
            for oline in text.splitlines():
                lines.append(f"    {oline}")

        summary_info = item.get("summary")
        if isinstance(summary_info, dict):
            lines.append(
                f"  요약정보: model={summary_info.get('model')}, calls={summary_info.get('gemini_calls')}, "
                f"attempts={summary_info.get('attempts')}"
            )
            if summary_info.get("problems"):
                lines.append(f"  품질경고: {describe_problems(summary_info['problems'])}")

        gcs_info = item.get("gcs")
        if isinstance(gcs_info, dict):
            lines.append(
                f"  GCS: 1차={gcs_info.get('primary_action')} | 2차={gcs_info.get('agg_action')}"
            )
            if gcs_info.get("primary_backup"):
                lines.append(f"  GCS 1차 백업: {gcs_info['primary_backup']}")
            if gcs_info.get("agg_backup"):
                lines.append(f"  GCS 2차 백업: {gcs_info['agg_backup']}")

        local_files = item.get("local_files") or {}
        if local_files.get("user_posts"):
            lines.append(
                f"  로컬 1차: {local_files['user_posts']} ({local_files.get('user_posts_action')})"
            )
        if local_files.get("agg_posts"):
            lines.append(
                f"  로컬 2차: {local_files['agg_posts']} ({local_files.get('agg_posts_action')})"
            )

        for warn in item.get("warnings") or []:
            lines.append(f"  [경고] {warn}")

    totals = result.to_dict()["totals"]
    lines.append("=" * 60)
    lines.append(
        f"합계: 대상 {totals['targets']}건 | 성공/계획 {totals['succeeded']}건 | "
        f"기존 유지 {totals['already_exists']}건 | 실패 {totals['failed']}건 | "
        f"FxTwitter 요청 {totals['fx_requests']}회 (캐시 {totals['cache_hits']}회) | "
        f"Gemini 호출 {totals['gemini_calls']}회"
    )
    if result.report_path:
        lines.append(f"실행 보고서: {result.report_path}")
    if result.stop_reason:
        lines.append(f"중단 사유: {result.stop_reason}")
    return "\n".join(lines)


# ============================================================
# CLI 파서 및 진입점
# ============================================================

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="트위터(X) 단건 URL 비로그인 수집·번역·요약 및 운영 GCS 반영 CLI"
    )
    parser.add_argument(
        "urls",
        nargs="*",
        help="처리할 트위터(X) 글 URL 1개 이상 (--urls-file 과 병용 가능)",
    )
    parser.add_argument(
        "--urls-file",
        default=None,
        help="한 줄에 URL 하나가 적힌 텍스트 파일 (# 주석·빈 줄 무시)",
    )

    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument(
        "--dry-run",
        action="store_true",
        help="읽기 전용 드라이 런 (기본 동작. FxTwitter·Gemini·쓰기 0회)",
    )
    mode_group.add_argument(
        "--local-only",
        action="store_true",
        help="FxTwitter 수집·Gemini 번역/요약 및 로컬 1차/2차 JSON 저장만 수행 (GCS 미접근)",
    )
    mode_group.add_argument(
        "--execute",
        action="store_true",
        help="수집·번역·요약 검증 후 운영 GCS 1차·2차 안전 반영",
    )

    parser.add_argument(
        "--on-exists",
        choices=(ON_EXISTS_SKIP, ON_EXISTS_REPLACE),
        default=ON_EXISTS_SKIP,
        help="동일 글(url/post_id)이 이미 있을 때 동작 (기본: skip)",
    )
    parser.add_argument(
        "--mode",
        choices=(SUMMARIZE_MODE_QUALITY, SUMMARIZE_MODE_DAILY),
        default=SUMMARIZE_MODE_QUALITY,
        help="요약 모드 (기본: quality=gemini-helium+교정·검사, daily=일일 배치 동일)",
    )
    parser.add_argument(
        "--allow-flagged",
        action="store_true",
        help="quality 모드에서 3회 후 품질 경고가 남아도 GCS 반영 허용 (기본은 차단)",
    )
    parser.add_argument(
        "--refetch",
        action="store_true",
        help="raw/{post_id}.json 캐시를 무시하고 FxTwitter 에 다시 요청",
    )
    parser.add_argument(
        "--work-dir",
        default=DEFAULT_WORK_DIR,
        help=f"로컬 저장 폴더 (기본: {DEFAULT_WORK_DIR})",
    )
    parser.add_argument(
        "--format",
        choices=(FORMAT_TEXT, FORMAT_JSON),
        default=FORMAT_TEXT,
        help="표준 출력 형식 (기본: text)",
    )
    parser.add_argument(
        "--max-requests",
        type=int,
        default=DEFAULT_MAX_REQUESTS,
        help=f"한 번 실행의 최대 FxTwitter 요청 수 (기본: {DEFAULT_MAX_REQUESTS})",
    )
    parser.add_argument(
        "--delay-min",
        type=float,
        default=DEFAULT_DELAY_RANGE[0],
        help=f"다건 FxTwitter 요청 간 최소 대기(초, 하한 {MIN_DELAY_SECONDS:g}초)",
    )
    parser.add_argument(
        "--delay-max",
        type=float,
        default=DEFAULT_DELAY_RANGE[1],
        help="다건 FxTwitter 요청 간 최대 대기(초)",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=REQUEST_TIMEOUT,
        help=f"FxTwitter 요청 타임아웃(초, 기본: {REQUEST_TIMEOUT})",
    )
    parser.add_argument(
        "--quiet",
        action="store_true",
        help="진행 INFO 로그 생략 (경고·오류만 stderr 출력)",
    )
    return parser


def _validate_numeric_args(parser: argparse.ArgumentParser, args) -> None:
    if args.max_requests < 1:
        parser.error("--max-requests 는 1 이상의 정수여야 합니다.")
    if not (math.isfinite(args.delay_min) and math.isfinite(args.delay_max)):
        parser.error("--delay-min 과 --delay-max 는 유한한 수여야 합니다.")
    if args.delay_min < MIN_DELAY_SECONDS or args.delay_min > args.delay_max:
        parser.error(
            f"--delay-min 은 {MIN_DELAY_SECONDS:g} 이상이고 --delay-max 보다 클 수 없습니다."
        )
    if args.delay_max > MAX_DELAY_SECONDS:
        parser.error(f"--delay-max 는 {MAX_DELAY_SECONDS:g} 이하이어야 합니다.")
    if not math.isfinite(args.timeout) or args.timeout <= 0:
        parser.error("--timeout 은 0 보다 큰 유한한 수여야 합니다.")


def main(argv=None, client=None, store=None, now_fn=utc_now, terms=None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    _validate_numeric_args(parser, args)

    try:
        work_dir = validate_work_dir(args.work_dir)
        targets, duplicates = load_input_urls(args.urls, args.urls_file)
    except ValueError as e:
        parser.error(str(e))

    if args.local_only:
        run_mode = RUN_MODE_LOCAL_ONLY
    elif args.execute:
        run_mode = RUN_MODE_EXECUTE
    else:
        run_mode = RUN_MODE_DRY_RUN

    stop_flag = {"stop": False}

    def handle_signal(signum, _frame):
        logger.warning(f"종료 신호({signal.Signals(signum).name})를 받았습니다. 현재 처리 후 종료합니다.")
        stop_flag["stop"] = True

    with redirect_loggers_to_stderr(quiet=args.quiet):
        previous_handlers = {}
        if run_mode in (RUN_MODE_LOCAL_ONLY, RUN_MODE_EXECUTE) and threading.current_thread() is threading.main_thread():
            previous_handlers = {
                sig: signal.signal(sig, handle_signal) for sig in (signal.SIGINT, signal.SIGTERM)
            }
        try:
            if run_mode == RUN_MODE_LOCAL_ONLY:
                active_client = client or FxStatusClient(
                    delay_range=(args.delay_min, args.delay_max),
                    timeout=args.timeout,
                )
                result = run_local_only(
                    targets,
                    work_dir,
                    active_client,
                    mode=args.mode,
                    on_exists=args.on_exists,
                    refetch=args.refetch,
                    max_requests=args.max_requests,
                    stop_requested=lambda: stop_flag["stop"],
                    terms=terms,
                    duplicates_removed=duplicates,
                )
            else:
                raise NotImplementedError(f"{run_mode} 모드는 2단계에서 구현됩니다.")
        except Exception:
            logger.error("스크립트 실행 중 처리되지 않은 예외가 발생했습니다.", exc_info=True)
            return 1
        finally:
            for sig, handler in previous_handlers.items():
                signal.signal(sig, handler)

        output = format_json_output(result) if args.format == FORMAT_JSON else format_text_output(result)
        print(output, file=sys.stdout)
        return result.exit_code


if __name__ == "__main__":
    sys.exit(main())
