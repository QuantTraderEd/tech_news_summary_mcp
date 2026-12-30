"""
긴 글 시간 초과(ROADMAP I3-5) Cloud Run 로그 모니터링 CLI (수동 실행)

쿠키 경로 수집기(tweet_scrapper_post.py)가 남긴 로그를 Cloud Logging 에서 읽어 배치·계정·순서별 시간 초과 분포와
시간 초과가 난 글 목록을 표준 출력에 냅니다. 외부 접근은 `gcloud logging read`(읽기 전용) 하나뿐이고
GCS·X·FxTwitter·Gemini 에는 접근하지 않습니다.

로그 형식은 두 가지이고 한 기간에 섞여 있어도 됩니다. 시간 초과는 두 형식 모두 '그 긴 글의 첫 시도가 시간 초과된 것'으로 셉니다.
  옛 형식: 시간 초과된 글을 다시 열지 않고 본문을 'ft timeout' 으로 저장 (full_text_element is timeout!! + plz checkup post 줄)
  새 형식: 새 탭으로 한 번 더 열고, 끝내 읽지 못한 글은 저장하지 않음 ([긴 글 ...] 머리말, 프로필 화면은 [프로필 ...] 머리말)

Cloud Logging 은 로그를 30일만 보존하므로 받은 줄을 일자(UTC)별로 {작업 폴더}/logs/{yyyymmdd}.json.gz 에 남깁니다.
적어도 4주에 한 번 돌리면 보존 기간이 지난 일자도 캐시로 이어서 볼 수 있습니다.

수집기의 로그 문구가 바뀌면 아래 LINE_RULES 만 고칩니다.

개발 계획서: doc/plans/DEV_PLAN_I3-5_FT_TIMEOUT_20261229.md (2.2 로그 분석)
"""
import os
import re
import sys
import gzip
import json
import time
import zlib
import shutil
import logging
import argparse
import statistics
import subprocess
import unicodedata
import datetime as dt
from collections import Counter, defaultdict
from dataclasses import dataclass, field

src_path = os.path.dirname(__file__)
pjt_home_path = os.path.join(src_path, os.pardir, os.pardir)
pjt_home_path = os.path.abspath(pjt_home_path)

# --- 로거 설정 (진행 로그는 항상 stderr 로 출력, 리포트만 stdout) ---
logger = logging.getLogger(__file__)
formatter = logging.Formatter(
    "%(asctime)s [%(levelname)s] %(filename)s %(lineno)d: %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger.setLevel(logging.INFO)
stream_log = logging.StreamHandler(sys.stderr)
stream_log.setFormatter(formatter)
logger.addHandler(stream_log)

# --- 상수: 받기 ---
DEFAULT_WORK_DIR = os.path.join(pjt_home_path, "data", "tweet_long_post_log_monitor")
DEFAULT_SERVICE = "tech-news-summarize"
DEFAULT_DAYS = 30
MAX_DAYS = 3650                                     # 한 번에 볼 수 있는 최대 일수 (잘못 친 값을 거르는 상한)
DEFAULT_LIMIT_PER_DAY = 100000
DEFAULT_TIMEOUT_SECONDS = 300
CALL_INTERVAL_SECONDS = 1
LOG_RETENTION_DAYS = 30                             # Cloud Logging 기본 보존 기간
COMPLETE_MARGIN = dt.timedelta(minutes=10)          # 일자가 끝나고 이만큼 지난 뒤에 받아야 완료로 본다 (늦게 들어오는 줄)
SNAP_GCLOUD = "/snap/bin/gcloud"                    # 셸 PATH 에 /snap/bin 이 빠져 있을 때
CACHE_FORMAT_VERSION = 1

ACTION_FETCH = "fetch"
ACTION_CACHE = "cache"
ACTION_NO_DATA = "no_data"

FORMAT_TEXT = "text"
FORMAT_JSON = "json"

# --- 상수: 로그 줄 ---
KIND_TASK = "task"
KIND_START = "start"
KIND_PROFILE = "profile"
KIND_LONG_POST = "long_post"
KIND_TIMEOUT = "timeout"
KIND_CHECKUP = "checkup"
KIND_COLLECTED = "collected"
KIND_NOT_COLLECTED = "not_collected"
KIND_ACCOUNT_FAILED = "account_failed"
KIND_RESULT = "result"
KIND_COMPLETED = "completed"
KIND_FAILED = "failed"
# 새 형식(재시도가 있는 수집기)의 줄
KIND_LONG_TIMEOUT = "long_timeout"
KIND_LONG_RETRY_OK = "long_retry_ok"
KIND_LONG_RETRY_LIMIT = "long_retry_limit"
KIND_LONG_FAILED = "long_failed"
KIND_LONG_FAILURE_LIMIT = "long_failure_limit"
KIND_LONG_RESULT = "long_result"
KIND_PROFILE_TIMEOUT = "profile_timeout"
KIND_PROFILE_RETRY_OK = "profile_retry_ok"
KIND_PROFILE_RETRY_LIMIT = "profile_retry_limit"

# (종류, 표지, 값을 읽는 정규식). 표지는 Cloud Logging 필터와 줄 분류에 함께 쓴다.
# 줄 앞의 시각·파일명·행 번호는 배포마다 달라지므로 정규식은 표지와 그 옆의 값만 본다.
# 표지가 들어 있는 첫 규칙을 쓴다. 화면 글자가 든 줄(시간 초과 두 가지)은 글자 안에 다른 표지가 있을 수 있어 맨 앞에 둔다.
# 규칙을 더하면 그 표지 없이 받은 캐시는 보존 기간 안에서 자동으로 다시 받는다 (_fetch_days).
# 옛 문구의 규칙은 받아 둔 캐시를 읽는 데 쓰므로 지우지 않는다.
LINE_RULES = (
    (KIND_LONG_TIMEOUT, "[긴 글 시간 초과]", re.compile(r"\[긴 글 시간 초과\] 시도 (\d+)/(\d+) (\S+) \| \S+ \| (.*)", re.DOTALL)),
    (KIND_PROFILE_TIMEOUT, "[프로필 시간 초과]", re.compile(r"\[프로필 시간 초과\] 시도 (\d+)/(\d+) (\S+) \| (.*)", re.DOTALL)),
    (KIND_LONG_RETRY_OK, "[긴 글 재시도 성공]", re.compile(r"\[긴 글 재시도 성공\] (\S+)")),
    (KIND_LONG_RETRY_LIMIT, "[긴 글 재시도 한도]", re.compile(r"\[긴 글 재시도 한도\]")),
    (KIND_LONG_FAILED, "[긴 글 본문 실패]", re.compile(r"\[긴 글 본문 실패\] (\S+) \| \S+(?: \| (한도 초과로 열지 않음))?")),
    (KIND_LONG_FAILURE_LIMIT, "[긴 글 본문 실패 한도]", re.compile(r"\[긴 글 본문 실패 한도\]")),
    (KIND_LONG_RESULT, "긴 글 결과:",
     re.compile(r"긴 글 결과: 긴 글 (\d+)건, 시간 초과 (\d+)번, 재시도로 읽음 (\d+)건, 본문 실패 (\d+)건(?:\(한도로 열지 않음 (\d+)건 포함\))?")),
    (KIND_PROFILE_RETRY_OK, "[프로필 재시도 성공]", re.compile(r"\[프로필 재시도 성공\] (\S+)")),
    (KIND_PROFILE_RETRY_LIMIT, "[프로필 재시도 한도]", re.compile(r"\[프로필 재시도 한도\]")),
    (KIND_TIMEOUT, "full_text_element is timeout", re.compile(r"full_text_element is timeout")),
    (KIND_CHECKUP, "plz checkup post", re.compile(r"plz checkup post: (\S+) \| \S+")),
    (KIND_LONG_POST, "긴 글을 발견했습니다", re.compile(r"긴 글을 발견했습니다[^:]*: (https?://\S+)")),
    (KIND_PROFILE, "프로필 페이지를 엽니다", re.compile(r"\[([^\]\s]+)\] 님의 프로필 페이지를 엽니다")),
    (KIND_COLLECTED, "개의 게시글을 수집했습니다", re.compile(r"\[([^\]\s]+)\] 님으로부터 총 (\d+)개의 게시글을 수집했습니다")),
    (KIND_NOT_COLLECTED, "게시글을 수집하지 못했습니다", re.compile(r"\[([^\]\s]+)\] 님의 게시글을 수집하지 못했습니다")),
    (KIND_RESULT, "수집 결과:", re.compile(r"수집 결과:")),
    (KIND_COMPLETED, "[배치 종료]", re.compile(r"\[배치 종료\] batch_type=(\w+) status=completed elapsed=(\d+(?:\.\d+)?)s")),
    (KIND_FAILED, "[배치 실패]", re.compile(r"\[배치 실패\]")),
    (KIND_START, "웹 드라이버를 설정합니다", re.compile(r"웹 드라이버를 설정합니다")),
    (KIND_ACCOUNT_FAILED, "오류가 발생해 건너뜁니다",
     re.compile(r"\[([^\]\s]+)\] 님의 [^\[\]]*오류가 발생해 건너뜁니다[^:]*:?(.*)", re.DOTALL)),
    (KIND_TASK, "Worker received task for batch_type", re.compile(r"Worker received task for batch_type: (\w+)")),
)
LOG_MARKERS = tuple(marker for _, marker, _ in LINE_RULES)

# 새 형식의 줄. 앞서 난 긴 글 시도·프로필에 붙는다 (attach_retry_lines)
RETRY_LINE_KINDS = frozenset({
    KIND_LONG_TIMEOUT, KIND_LONG_RETRY_OK, KIND_LONG_RETRY_LIMIT, KIND_LONG_FAILED, KIND_LONG_FAILURE_LIMIT, KIND_LONG_RESULT,
    KIND_PROFILE_TIMEOUT, KIND_PROFILE_RETRY_OK, KIND_PROFILE_RETRY_LIMIT})
# 배치에 속해야 하는 줄. 배치 시작 줄 없이 나오면 '배치에 못 붙인 줄'로 센다
BATCH_LINE_KINDS = RETRY_LINE_KINDS | {
    KIND_PROFILE, KIND_LONG_POST, KIND_COLLECTED, KIND_NOT_COLLECTED, KIND_ACCOUNT_FAILED, KIND_RESULT}

# 수집기의 describe_screen 이 남기는 화면 상태. 읽지 못한 항목은 '?' 이다. 제목·글자에는 따옴표나 ' | ' 도 들어올 수 있다
SCREEN_PATTERN = re.compile(r"title=(\?|'.*?') url=(\S*) article=(\d+|\?) tweetText=(\d+|\?) primaryColumn=([YN?]) text=(\?|'.*')",
                            re.DOTALL)

# --- 상수: 분석 ---
KST = dt.timezone(dt.timedelta(hours=9))
REGULAR_BATCH_TYPES = ("tweet", "tweet_2nd")        # 분포 표의 대상 (정기 배치)
UNKNOWN_BATCH_TYPE = "unknown"                      # 'Worker received task' 줄을 못 본 배치
CHECKUP_LOOKAHEAD_LINES = 3                         # 시간 초과 줄 뒤 이 줄 수 안의 checkup 줄이 그 글이다
MAX_WAIT_SECONDS = 30                               # 긴 글을 연 뒤 이 초 안에 난 시간 초과만 그 시도에 붙인다 (옛 형식)
MAX_COLLECT_SECONDS = 1500                          # 이보다 긴 수집 단계 시간은 이상값으로 뺀다
RECENT_DAYS = 7
ORDINAL_GROUP_SIZE = 5
LAST_ORDINAL_GROUP = 7                              # 36번째 이상
LAST_ELAPSED_MINUTE = 9                             # 9분대 이상
LATE_ACCOUNT_ORDER = 10
LATE_ORDINAL = 11
MESSAGE_PREVIEW_LENGTH = 60

CLASS_REREAD = "뒤 배치가 다시 읽음"
CLASS_READ_BEFORE = "앞 배치만 읽음(정상 글을 덮었을 수 있음)"
CLASS_NEVER_READ = "이 배치에서만 봄(읽지 못함)"
CLASSIFICATIONS = (CLASS_REREAD, CLASS_READ_BEFORE, CLASS_NEVER_READ)
# 아래 둘은 새 형식에서만 나온다. 새 형식은 읽지 못한 글을 저장하지 않으므로 앞 배치가 저장한 글을 덮지 않는다
CLASS_KEPT = "앞 배치가 읽음(저장된 글은 그대로)"
CLASS_OVERWRITTEN = "앞 배치가 읽음(그 뒤 ft timeout 으로 덮였을 수 있음)"    # 읽은 뒤에 옛 형식의 시간 초과가 끼어 있다 (배포 경계)
NEW_FORMAT_CLASSIFICATIONS = (CLASS_KEPT, CLASS_OVERWRITTEN)

# 긴 글 시도의 결말
OUTCOME_READ = "한 번에 읽음"                        # 시간 초과도 읽기 오류도 아닌 시도 전부 ('[원문 보기 실패]' 는 받지 않아 가리지 못한다)
OUTCOME_RETRY = "재시도로 읽음"
OUTCOME_FAILED = "본문 실패(저장하지 않음)"
OUTCOME_FT_SAVED = "ft timeout 으로 저장"            # 옛 형식의 시간 초과
OUTCOME_UNKNOWN = "결말 로그 없음"                   # 재시도 중 시간 초과가 아닌 오류가 났거나 줄이 빠짐
OUTCOME_READ_ERROR = "읽기 오류(저장하지 않음)"       # 시간 초과 없이 find_element 실패로 끝남. 수집기는 다음 스크롤에서 같은 글을 다시 연다
TIMEOUT_OUTCOMES = (OUTCOME_RETRY, OUTCOME_FAILED, OUTCOME_FT_SAVED, OUTCOME_UNKNOWN)
OUTCOMES = (OUTCOME_READ, *TIMEOUT_OUTCOMES, OUTCOME_READ_ERROR)

TARGET_LONG_POST = "긴 글"                           # 화면 상태를 남긴 대상
TARGET_PROFILE = "프로필"


class GcloudError(RuntimeError):
    """gcloud 를 찾지 못했거나 로그를 받지 못했을 때"""


class CacheMismatchError(RuntimeError):
    """작업 폴더의 캐시가 다른 서비스의 로그일 때"""


def utc_now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


# ============================================================
# 일자별 캐시
# ============================================================

def format_ymd(day: dt.date) -> str:
    return day.strftime("%Y%m%d")


def day_start(day: dt.date) -> dt.datetime:
    """UTC 일자의 시작 시각"""
    return dt.datetime.combine(day, dt.time(), tzinfo=dt.timezone.utc)


def day_end(day: dt.date) -> dt.datetime:
    """UTC 일자의 끝 시각 (다음 일자의 시작)"""
    return day_start(day + dt.timedelta(days=1))


def is_day_complete(day: dt.date, fetched_at: dt.datetime) -> bool:
    """fetched_at 에 받은 로그에 그 일자의 줄이 다 들어 있다고 볼 수 있는지"""
    return fetched_at >= day_end(day) + COMPLETE_MARGIN


def cache_path(work_dir: str, day: dt.date) -> str:
    return os.path.join(work_dir, "logs", f"{format_ymd(day)}.json.gz")


def load_cache(path: str) -> dict | None:
    """일자 캐시를 읽습니다. 없거나 깨졌으면 None (깨진 파일은 경고만 하고 건드리지 않음)"""
    if not os.path.exists(path):
        return None
    try:
        with gzip.open(path, "rt", encoding="utf-8") as f:
            cache = json.load(f)
    except (OSError, EOFError, ValueError, zlib.error) as e:
        logger.warning(f"캐시 파일을 읽지 못해 없는 것으로 봅니다: {path} ({e})")
        return None
    lines = cache.get("lines") if isinstance(cache, dict) else None
    if not isinstance(lines, list) or not all(isinstance(line, dict) for line in lines):
        logger.warning(f"캐시 파일의 형식이 달라 없는 것으로 봅니다: {path}")
        return None
    return cache


def write_cache(path: str, cache: dict) -> None:
    """일자 캐시를 같은 폴더의 임시 파일에 쓴 뒤 원자적으로 교체합니다."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp_path = f"{path}.{os.getpid()}.tmp"
    try:
        with gzip.open(tmp_path, "wt", encoding="utf-8") as f:
            json.dump(cache, f, ensure_ascii=False)
        os.replace(tmp_path, path)
    except BaseException:
        try:
            os.remove(tmp_path)
        except OSError:
            pass
        raise


def _parse_timestamp(value) -> dt.datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = dt.datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=dt.timezone.utc)


def _line_key(line: dict):
    """같은 로그 줄인지 가리는 값. insert_id 가 없으면 시각·인스턴스·내용으로 본다"""
    insert_id = line.get("insert_id")
    if isinstance(insert_id, str) and insert_id:
        return insert_id
    return "content", repr((line.get("timestamp"), line.get("instance"), line.get("text")))


def merge_lines(old: list, new: list) -> list:
    """
    받아 둔 줄과 새로 받은 줄의 합집합을 시각순으로 돌려줍니다. 받아 둔 줄은 어떤 경우에도 줄지 않습니다
    (보존 기간이 지난 일자를 다시 받으면 앞부분이 빠진 채로 온다).
    시각이 같은 줄은 원래 순서를 지키고, 시각을 읽을 수 없는 줄은 끝에 둡니다.
    """
    merged = {}
    for line in [*old, *new]:
        merged.setdefault(_line_key(line), line)

    def sort_key(line):
        when = _parse_timestamp(line.get("timestamp"))
        return (1, 0.0) if when is None else (0, when)
    return sorted(merged.values(), key=sort_key)


def has_old_markers(cache: dict) -> bool:
    """
    지금 표지 가운데 빠진 것이 있는 채로 받은 캐시인지 (그 표지의 줄이 캐시에 없다).
    표지 기록이 없는 캐시는 지금 표지로 받은 것으로 봅니다.
    """
    markers = cache.get("markers")
    return isinstance(markers, list) and any(marker not in markers for marker in LOG_MARKERS)


@dataclass(frozen=True)
class DayPlan:
    day: dt.date
    action: str                     # ACTION_FETCH, ACTION_CACHE, ACTION_NO_DATA
    for_markers: bool = False       # 다 받은 일자인데 표지가 바뀌어 다시 받는 것인지


def plan_days(days: list, caches: dict, now: dt.datetime, refetch: bool = False, offline: bool = False) -> list:
    """
    일자마다 받을지, 캐시를 쓸지, 자료가 없는지를 정합니다. 완료된 캐시도 예전 표지로 받은 것이면 다시 받습니다.
    일자 전체가 보존 기간보다 앞이면 --refetch 여도 요청하지 않습니다 (빈 결과가 돌아올 뿐이다).
    :param dict caches: 일자(date) -> 캐시 dict. 캐시가 없는 일자는 넣지 않거나 None
    """
    oldest = now - dt.timedelta(days=LOG_RETENTION_DAYS)
    plans = []
    for day in days:
        cache = caches.get(day)
        can_fetch = not offline and day_end(day) > oldest
        if can_fetch and (refetch or cache is None or not cache.get("complete")):
            plans.append(DayPlan(day, ACTION_FETCH))
        elif can_fetch and has_old_markers(cache):
            plans.append(DayPlan(day, ACTION_FETCH, for_markers=True))
        else:
            plans.append(DayPlan(day, ACTION_NO_DATA if cache is None else ACTION_CACHE))
    return plans


# ============================================================
# Cloud Logging 읽기 (gcloud logging read)
# ============================================================

def find_gcloud() -> str:
    found = shutil.which("gcloud")
    if found:
        return found
    if os.path.exists(SNAP_GCLOUD):
        return SNAP_GCLOUD
    raise GcloudError(f"gcloud 를 찾을 수 없습니다. 설치하거나 PATH 를 확인하세요 (PATH 와 {SNAP_GCLOUD} 를 찾아봄). "
                      f"받아 둔 캐시만 보려면 --offline 을 쓰세요.")


def build_filter(service: str, day: dt.date) -> str:
    """하루치 로그 필터. timestamp 조건이 없으면 gcloud 가 최근 1일(--freshness=1d)만 읽는다"""
    markers = " OR ".join(f'textPayload:"{marker}"' for marker in LOG_MARKERS)
    return (f'resource.type="cloud_run_revision" AND resource.labels.service_name="{service}" AND '
            f'timestamp>="{day_start(day):%Y-%m-%dT%H:%M:%SZ}" AND timestamp<"{day_end(day):%Y-%m-%dT%H:%M:%SZ}" AND ({markers})')


def build_command(gcloud: str, service: str, day: dt.date, limit: int, project: str | None = None) -> list:
    command = [gcloud, "logging", "read", build_filter(service, day), "--order=asc", f"--limit={limit}", "--format=json"]
    if project:
        command += ["--project", project]
    return command


def run_subprocess(command: list, **kwargs):
    """gcloud 를 실제로 실행하는 유일한 자리 (테스트에서는 대역으로 바꾼다)"""
    return subprocess.run(command, **kwargs)


def slim_entry(entry: dict) -> dict:
    """로그 항목에서 분석에 쓰는 값만 남깁니다 (logName·resource 에 든 프로젝트 ID 는 저장하지 않는다)"""
    resource_labels = (entry.get("resource") or {}).get("labels") or {}
    return {
        "timestamp": entry.get("timestamp"),
        "text": entry.get("textPayload"),
        "instance": (entry.get("labels") or {}).get("instanceId"),
        "revision": resource_labels.get("revision_name"),
        "insert_id": entry.get("insertId"),
    }


def read_day_logs(command: list, timeout: float, run_command) -> list:
    """
    gcloud 를 한 번 실행해 하루치 줄을 돌려줍니다. 다시 시도하지 않습니다.
    :raise GcloudError: 실행 실패, 시간 초과, 0 이 아닌 종료 코드, 읽을 수 없는 출력
    """
    try:
        # 표준 입력을 닫아 gcloud 가 로그인 입력을 기다리며 멈추지 않게 한다
        done = run_command(command, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired as e:
        raise GcloudError(f"gcloud 가 {timeout:g}초 안에 끝나지 않았습니다 (--timeout 으로 늘릴 수 있음)") from e
    except OSError as e:
        raise GcloudError(f"gcloud 를 실행하지 못했습니다: {e}") from e
    if done.returncode != 0:
        raise GcloudError(f"gcloud 가 종료 코드 {done.returncode} 로 끝났습니다:\n{(done.stderr or '').strip()}")
    try:
        entries = json.loads(done.stdout) if done.stdout.strip() else []
    except ValueError as e:
        raise GcloudError(f"gcloud 출력이 JSON 이 아닙니다: {e}") from e
    if not isinstance(entries, list) or not all(isinstance(entry, dict) for entry in entries):
        raise GcloudError("gcloud 출력이 로그 항목 목록이 아닙니다")
    return [slim_entry(entry) for entry in entries]


def _load_caches(days: list, work_dir: str, service: str) -> dict:
    """
    기간의 일자별 캐시를 읽습니다. 다른 서비스의 0줄 캐시(--service 를 잘못 준 흔적)는 없는 것으로 봅니다.
    :return: 일자(date) -> 캐시
    :raise CacheMismatchError: 줄이 있는 캐시가 다른 서비스의 것일 때 (섞어서 세거나 합치지 않게 멈춘다)
    """
    caches, others = {}, []
    for day in days:
        cache = load_cache(cache_path(work_dir, day))
        if cache is None:
            continue
        if cache.get("service", service) == service:
            caches[day] = cache
        elif cache["lines"]:
            others.append(format_ymd(day))
    if others:
        raise CacheMismatchError(f"작업 폴더의 캐시가 다른 서비스의 로그입니다 (일자 {', '.join(others)}). "
                                 f"서비스마다 --work-dir 를 따로 지정하세요.")
    return caches


def _report_old_markers(days: list, caches: dict, now: dt.datetime) -> None:
    """다시 받지 않고 쓸 캐시 가운데 예전 표지로 받은 일자 수를 남깁니다. 다시 받을 수 있는 일자(--offline)만 경고합니다."""
    old = [day for day in days if has_old_markers(caches[day])]
    fetchable = sum(day_end(day) > now - dt.timedelta(days=LOG_RETENTION_DAYS) for day in old)
    if fetchable:
        logger.warning(f"예전 표지로 받은 캐시가 {fetchable}일 있어 새 문구의 줄이 빠졌을 수 있습니다. "
                       f"--offline 없이 실행하면 자동으로 다시 받아 합칩니다.")
    if len(old) > fetchable:
        logger.info(f"예전 표지로 받은 캐시 {len(old) - fetchable}일은 로그 보존 기간이 지나 그대로 씁니다.")


def _fetch_day(day: dt.date, old_cache: dict | None, gcloud: str, args, run_command, now: dt.datetime) -> tuple:
    """
    하루치를 받아 기존 캐시의 줄과 합쳐 저장합니다 (0줄이 오면 기존 캐시를 그대로 둠).
    :return: (그 일자의 캐시, 이번에 받은 줄 수)
    """
    ymd = format_ymd(day)
    command = build_command(gcloud, args.service, day, args.limit_per_day, args.project)
    received = read_day_logs(command, args.timeout, run_command)
    old_lines = old_cache["lines"] if old_cache else []
    if old_lines and not received:
        # 합칠 것이 없다. gcloud 설정이 틀려 0줄이 온 것일 수 있으므로 미완료였던 일자를 완료로 바꾸지 않는다
        logger.warning(f"[{ymd}] 받은 줄이 없어 기존 캐시({len(old_lines)}줄)를 그대로 둡니다(완료 여부도 바꾸지 않음). "
                       f"로그 보존 기간이 지났거나 gcloud 의 프로젝트 설정·--service 가 다를 수 있습니다.")
        return old_cache, 0

    lines = merge_lines(old_lines, received)
    truncated = len(received) >= args.limit_per_day
    if truncated:
        logger.warning(f"[{ymd}] 받은 줄 수가 상한({args.limit_per_day})에 닿아 잘렸을 수 있습니다. 미완료로 저장합니다. "
                       f"--limit-per-day 를 늘려 다시 실행하세요.")
    if not lines:
        logger.warning(f"[{ymd}] 받은 줄이 없습니다. 미완료로 저장하고 보존 기간 안이면 다음 실행 때 다시 받습니다. 배치가 돌았던 "
                       f"일자인데 0줄이 이어지면 gcloud 의 프로젝트 설정과 --service 를 확인하세요.")
    if day_start(day) < now - dt.timedelta(days=LOG_RETENTION_DAYS):
        logger.warning(f"[{ymd}] 일자의 앞부분이 로그 보존 기간({LOG_RETENTION_DAYS}일)을 지나 빠졌을 수 있습니다.")
    if len(received) < len(old_lines):
        logger.warning(f"[{ymd}] 새로 받은 줄({len(received)})이 기존 캐시({len(old_lines)})보다 적습니다. 기존 줄을 그대로 두고 "
                       f"합칩니다. 로그 보존 기간이 지났거나 프로젝트 설정이 다를 수 있습니다.")

    cache = {
        "format_version": CACHE_FORMAT_VERSION,
        "ymd": ymd,
        "service": args.service,
        "markers": list(LOG_MARKERS),
        "fetched_at": now.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "complete": is_day_complete(day, now) and not truncated and bool(lines),
        "lines": lines,
    }
    write_cache(cache_path(args.work_dir, day), cache)
    logger.info(f"[{ymd}] {len(received)}줄 받음, {len(lines)}줄 저장"
                f"{'' if cache['complete'] else ' (미완료: 다음 실행 때 다시 받음)'}")
    return cache, len(received)


def _fetch_days(plans: list, caches: dict, args, run_command, now_fn, sleep) -> None:
    """
    받을 일자를 차례로 받아 caches 를 채웁니다. 표지가 바뀌어 다시 받는 일자는 나머지를 받은 뒤 최근 일자부터 받습니다.
    표지 때문에 다시 받은 일자에 0줄이 왔을 때
      - 이번 실행에서 줄을 받은 적이 없으면: gcloud 설정이 틀린 것으로 보고 남은 일자를 요청하지 않는다. 캐시를 그대로 두므로
        다음 실행에서 다시 확인하고, 설정이 고쳐져 있으면 모두 받는다 (틀린 동안에는 실행마다 하루치만 요청한다)
      - 줄을 받은 적이 있으면: 설정은 맞고 그 일자의 로그가 없어진 것이므로, 캐시에 지금 표지를 적어 다시 요청하지 않는다
    """
    new_days = [plan for plan in plans if not plan.for_markers]
    marker_days = [plan for plan in reversed(plans) if plan.for_markers]
    if marker_days:
        logger.info(f"예전 표지로 받은 캐시 {len(marker_days)}일을 다시 받아 합칩니다 (표지가 바뀐 뒤 한 번만).")
    gcloud = find_gcloud()
    any_line = False
    for index, plan in enumerate(new_days + marker_days):
        if index:
            sleep(CALL_INTERVAL_SECONDS)
        # 완료 여부는 받기 시작한 시각으로 판단한다 (받는 사이에 들어온 줄은 빠졌을 수 있다)
        cache, received = _fetch_day(plan.day, caches.get(plan.day), gcloud, args, run_command, now_fn())
        any_line = any_line or received > 0
        if plan.for_markers and not received:
            if not any_line:
                logger.warning(f"표지가 바뀐 캐시를 다시 받지 못했습니다. 남은 {len(new_days) + len(marker_days) - index - 1}일은 이번에 "
                               f"요청하지 않습니다. gcloud 의 프로젝트 설정과 --service 를 확인하세요 (다음 실행 때 다시 시도합니다).")
                return
            logger.info(f"[{format_ymd(plan.day)}] 다른 일자는 줄이 왔으므로 이 일자의 로그는 남아 있지 않은 것으로 보고, 다음부터 요청하지 않습니다.")
            cache = {**cache, "markers": list(LOG_MARKERS)}
            write_cache(cache_path(args.work_dir, plan.day), cache)
        caches[plan.day] = cache


def collect_days(days: list, args, run_command, now_fn, sleep) -> dict:
    """
    기간의 일자별 캐시를 준비합니다 (필요한 일자만 받음).
    :return: 일자(date) -> 캐시. 자료가 없는 일자는 들어 있지 않음
    :raise GcloudError: 로그를 받지 못했을 때 (그때까지 받은 일자의 캐시는 남는다)
    :raise CacheMismatchError: 작업 폴더에 다른 서비스의 로그가 있을 때
    """
    caches = _load_caches(days, args.work_dir, args.service)
    now = now_fn()
    plans = plan_days(days, caches, now, refetch=args.refetch, offline=args.offline)
    targets = [plan for plan in plans if plan.action == ACTION_FETCH]
    logger.info(f"일자 {len(days)}개: 받기 {len(targets)}, 캐시 {sum(plan.action == ACTION_CACHE for plan in plans)}, "
                f"자료 없음 {sum(plan.action == ACTION_NO_DATA for plan in plans)}")
    _report_old_markers([plan.day for plan in plans if plan.action == ACTION_CACHE], caches, now)
    if targets:
        _fetch_days(targets, caches, args, run_command, now_fn, sleep)
    return caches


def describe_period(days: list, caches: dict) -> dict:
    """리포트에 넣을 요청 기간과 일자별 자료 상태"""
    return {
        "since": format_ymd(days[0]),
        "until": format_ymd(days[-1]),
        "days": len(days),
        "days_with_data": sum(day in caches for day in days),
        "days_without_data": [format_ymd(day) for day in days if day not in caches],
        "days_incomplete": [format_ymd(day) for day in days if day in caches and not caches[day].get("complete")],
        "days_with_no_lines": [format_ymd(day) for day in days if day in caches and not caches[day]["lines"]],
    }


# ============================================================
# 분석 1: 로그 줄 -> 배치·시도 (입출력 없음)
# ============================================================

@dataclass(frozen=True, eq=False)
class Event:
    when: dt.datetime
    instance: str
    revision: str | None
    kind: str
    values: tuple


@dataclass(eq=False)
class Batch:
    instance: str
    batch_type: str
    start: dt.datetime
    accounts: list = field(default_factory=list)    # 프로필을 연 순서
    attempts: list = field(default_factory=list)    # 긴 글을 연 순서
    collected_at: dt.datetime | None = None         # '수집 결과:' 줄의 시각


@dataclass(eq=False)
class Attempt:
    """긴 글을 새 탭에서 연 시도 하나"""
    when: dt.datetime
    url: str
    batch: Batch
    account: str | None
    account_order: int      # 배치 안 계정 순서 (1부터)
    ordinal: int            # 배치 안 긴 글 순번 (1부터)
    revision: str | None
    wait: float | None = None       # (첫 시도의) 시간 초과 경고까지의 초. None 이면 시간 초과가 아님
    max_tries: int | None = None    # 이 글을 열 수 있던 횟수 ('시도 1/2' 의 2). 옛 형식이거나 시간 초과가 아니면 None
    ending: str | None = None       # 로그 줄로 확인한 결말 (OUTCOME_RETRY, OUTCOME_FAILED, OUTCOME_FT_SAVED, OUTCOME_READ_ERROR)

    @property
    def timed_out(self) -> bool:
        """첫 시도가 시간 초과됐는지 (재시도로 읽었어도 True)"""
        return self.wait is not None

    @property
    def outcome(self) -> str:
        return self.ending or (OUTCOME_UNKNOWN if self.timed_out else OUTCOME_READ)

    @property
    def was_read(self) -> bool:
        """본문을 읽어 저장했다고 볼 수 있는지"""
        return self.outcome in (OUTCOME_READ, OUTCOME_RETRY)


@dataclass(frozen=True)
class RetryLine:
    """새 형식의 줄 하나와 그 줄이 나온 배치·계정"""
    event: Event
    batch: Batch | None
    account: str | None


def parse_events(rows: list) -> tuple:
    """
    로그 줄을 종류별 사건으로 바꿔 시각순으로 돌려줍니다 (insert_id 가 같은 줄은 하나만).
    :return: (Event 목록, 규칙에 맞지 않아 건너뛴 줄 수)
    """
    events, seen, skipped = [], set(), 0
    for row in rows:
        insert_id, instance, text = row.get("insert_id"), row.get("instance") or "", row.get("text")
        if not isinstance(text, str) or not isinstance(instance, str) or isinstance(insert_id, (list, dict)):
            skipped += 1    # 손으로 고친 캐시처럼 도구가 만들지 않는 모양의 줄
            continue
        if insert_id:
            if insert_id in seen:
                continue
            seen.add(insert_id)
        when = _parse_timestamp(row.get("timestamp"))
        rule = next(((kind, pattern) for kind, marker, pattern in LINE_RULES if marker in text), None)
        match = rule[1].search(text) if rule else None
        if when is None or match is None:
            skipped += 1
            continue
        events.append(Event(when, instance, row.get("revision"), rule[0], match.groups()))
    # 시각이 같은 줄은 받은 순서를 지킨다. 표기 자릿수가 섞여 있어 문자열로는 정렬할 수 없다
    events.sort(key=lambda event: event.when)
    return events, skipped


def build_batches(events: list) -> tuple:
    """
    인스턴스별로 배치를 다시 만들고 긴 글 시도를 붙입니다.
    'Worker received task' 가 그 인스턴스의 다음 배치 종류를, '웹 드라이버를 설정합니다' 가 배치 시작을 정합니다.
    :return: (Batch 목록, 계정 단위 실패 목록 [(Event, Batch 또는 None)], 새 형식의 줄 [RetryLine], 배치에 못 붙인 줄 수,
              checkup Event -> 그 줄이 가리키는 시도. 그런 시도가 없는 checkup 은 들어 있지 않음)
    """
    batches, account_failures, retry_lines, unassigned, checkup_attempts = [], [], [], 0, {}
    current, next_type = {}, {}
    for event in events:
        if event.kind == KIND_TASK:
            next_type[event.instance] = event.values[0]
            continue
        if event.kind == KIND_START:
            batch = Batch(event.instance, next_type.get(event.instance, UNKNOWN_BATCH_TYPE), event.when)
            current[event.instance] = batch
            batches.append(batch)
            continue
        batch = current.get(event.instance)
        if event.kind == KIND_CHECKUP and batch:
            # 같은 계정을 여는 동안 그 글을 마지막으로 연 시도. 다른 계정의 타임라인에 리포스트로 다시 나온 글일 수 있어 계정까지 본다
            attempt = next((item for item in reversed(batch.attempts)
                            if item.url == event.values[0] and item.account_order == len(batch.accounts)), None)
            if attempt:
                checkup_attempts[event] = attempt
        if event.kind not in BATCH_LINE_KINDS:
            continue

        if event.kind == KIND_ACCOUNT_FAILED:
            account_failures.append((event, batch))
        elif event.kind in RETRY_LINE_KINDS:
            retry_lines.append(RetryLine(event, batch, batch.accounts[-1] if batch and batch.accounts else None))
        if batch is None:
            unassigned += 1
        elif event.kind == KIND_PROFILE:
            batch.accounts.append(event.values[0])
        elif event.kind == KIND_LONG_POST:
            batch.attempts.append(Attempt(
                when=event.when,
                url=event.values[0],
                batch=batch,
                account=batch.accounts[-1] if batch.accounts else None,
                account_order=len(batch.accounts),
                ordinal=len(batch.attempts) + 1,
                revision=event.revision,
            ))
        elif event.kind == KIND_RESULT and batch.collected_at is None:
            batch.collected_at = event.when
    return batches, account_failures, retry_lines, unassigned, checkup_attempts


def pair_timeouts(events: list) -> tuple:
    """
    시간 초과 줄과 바로 이어지는(같은 인스턴스의 뒤 3줄 안) checkup 줄을 짝지어 어느 글인지 찾습니다.
    :return: ([(시간 초과 Event, url 또는 None)], 시간 초과에 이어지지 않는 checkup Event 목록 = find_element 실패)
    """
    streams = defaultdict(list)
    for event in events:
        streams[event.instance].append(event)
    timeouts, find_element_events = [], []
    for stream in streams.values():
        used = set()
        for index, event in enumerate(stream):
            if event.kind == KIND_CHECKUP and index not in used:
                find_element_events.append(event)
            if event.kind != KIND_TIMEOUT:
                continue
            url = None
            for offset, following in enumerate(stream[index + 1:index + 1 + CHECKUP_LOOKAHEAD_LINES], start=1):
                if following.kind == KIND_TIMEOUT:      # 다음 시간 초과의 checkup 을 가져오지 않는다
                    break
                if following.kind == KIND_CHECKUP:
                    used.add(index + offset)
                    url = following.values[0]
                    break
            timeouts.append((event, url))
    timeouts.sort(key=lambda pair: pair[0].when)
    return timeouts, find_element_events


def attach_timeouts(timeouts: list, batches: list) -> list:
    """
    옛 형식의 시간 초과를 같은 인스턴스·같은 URL 의 시도 가운데 0 ~ 30초 앞의 가장 가까운 것에 붙입니다 (Attempt.wait 를 채움).
    같은 URL 이 여러 번 시간 초과될 수 있으므로 시도 하나에 하나씩만 붙입니다.
    :return: 시도에 못 붙인 시간 초과 [(Event, url 또는 None)]
    """
    candidates = defaultdict(list)
    for batch in batches:
        for attempt in batch.attempts:
            candidates[(batch.instance, attempt.url)].append(attempt)
    unattached = []
    for event, url in timeouts:
        waits = [((event.when - attempt.when).total_seconds(), attempt)
                 for attempt in candidates.get((event.instance, url), []) if not attempt.timed_out]
        waits = [pair for pair in waits if 0 <= pair[0] <= MAX_WAIT_SECONDS]
        if waits:
            wait, attempt = min(waits, key=lambda pair: pair[0])
            attempt.wait, attempt.ending = wait, OUTCOME_FT_SAVED
        else:
            unattached.append((event, url))
    return unattached


def attach_retry_lines(retry_lines: list) -> tuple:
    """
    새 형식의 긴 글 줄을 같은 배치에서 그 URL 을 마지막으로 연 시도에 붙입니다 (Attempt.wait, max_tries, ending 을 채움).
    줄에 URL 이 있어 어느 시도인지 분명하므로, 옛 형식과 달리 경과 시간은 따지지 않습니다.
    새 탭을 열지 않은 글의 줄은 붙일 시도가 없는 것이 정상이라 세지 않습니다.
    :return: (시도에 못 붙인 첫 시도의 시간 초과 [(Event, url)], 배치는 알지만 시도에 못 붙인 나머지 줄 수)
    """
    unattached, lost_lines = [], 0
    for line in retry_lines:
        event = line.event
        if event.kind == KIND_LONG_TIMEOUT:
            tried, max_tries, url, _ = event.values
        elif event.kind == KIND_LONG_RETRY_OK or event.kind == KIND_LONG_FAILED and not event.values[1]:
            url = event.values[0]
        else:
            continue
        opened = line.batch.attempts if line.batch else []
        attempt = next((item for item in reversed(opened) if item.url == url and item.when <= event.when), None)
        if event.kind == KIND_LONG_TIMEOUT and int(tried) == 1:
            if attempt is None or attempt.timed_out:
                unattached.append((event, url))
            else:
                attempt.wait, attempt.max_tries = (event.when - attempt.when).total_seconds(), int(max_tries)
        elif attempt is None:
            lost_lines += line.batch is not None
        elif event.kind != KIND_LONG_TIMEOUT:
            attempt.ending = OUTCOME_RETRY if event.kind == KIND_LONG_RETRY_OK else OUTCOME_FAILED
    return unattached, lost_lines


def mark_read_errors(find_element_events: list, checkup_attempts: dict) -> None:
    """
    긴 글을 열다 find_element 실패로 끝난 시도에 읽기 오류를 적습니다 (저장되지 않은 글을 읽은 것으로 보지 않게).
    시간 초과나 다른 결말이 있는 시도는 그대로 둡니다. 재시도 중에 난 읽기 오류는 '결말 로그 없음'으로 남습니다.
    """
    for event in find_element_events:
        attempt = checkup_attempts.get(event)
        if attempt and not attempt.timed_out and attempt.ending is None:
            attempt.ending = OUTCOME_READ_ERROR


# ============================================================
# 분석 2: 집계 (입출력 없음, 결과는 JSON 으로 바꿀 수 있는 dict)
# ============================================================

def _kst(when: dt.datetime) -> dt.datetime:
    return when.astimezone(KST)


def _iso(when: dt.datetime | None) -> str | None:
    return _kst(when).isoformat(timespec="seconds") if when else None


def _tally(attempts) -> dict:
    """시도 목록의 시도 수, 시간 초과 수, 비율(%)"""
    attempts = list(attempts)
    timeouts = sum(attempt.timed_out for attempt in attempts)
    return {
        "attempts": len(attempts),
        "timeouts": timeouts,
        "rate_pct": round(100 * timeouts / len(attempts), 2) if attempts else None,
    }


def _percentile(values: list, q: float):
    """정렬한 값의 q 위치 값 (보간하지 않음)"""
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(q * len(ordered)))]


def _group(items, key) -> dict:
    groups = defaultdict(list)
    for item in items:
        groups[key(item)].append(item)
    return groups


def _trend(regular: list, attempts: list, not_opened: list, events: list) -> dict:
    """
    KST 일자별 추세와, 마지막 로그의 KST 일자를 끝으로 하는 최근 7일·그 앞 기간의 비교.
    일자별 본문 실패(failed)에는 한도 때문에 열지 않은 글도 들어 있습니다 (수집기의 '긴 글 결과:' 줄과 같음).
    """
    by_date = _group(attempts, lambda attempt: _kst(attempt.when).date())
    batches = Counter(_kst(batch.start).date() for batch in regular)
    outcomes = Counter((_kst(attempt.when).date(), attempt.outcome) for attempt in attempts)
    outcomes.update((_kst(line.event.when).date(), OUTCOME_FAILED) for line in not_opened
                    if line.batch and line.batch.batch_type in REGULAR_BATCH_TYPES)
    rows = [{"date": day.isoformat(), "batches": batches[day], **_tally(by_date.get(day, [])),
             "read_by_retry": outcomes[day, OUTCOME_RETRY], "failed": outcomes[day, OUTCOME_FAILED]}
            for day in sorted(set(by_date) | set(batches) | {day for day, _ in outcomes})]
    if not events:
        empty = {"from": None, "to": None, **_tally([])}
        return {"by_date": rows, "recent": empty, "before": dict(empty)}

    first, last = _kst(events[0].when).date(), _kst(events[-1].when).date()
    recent_from = last - dt.timedelta(days=RECENT_DAYS - 1)
    has_before = first < recent_from
    return {
        "by_date": rows,
        "recent": {"from": max(first, recent_from).isoformat(), "to": last.isoformat(),
                   **_tally(a for day, items in by_date.items() if day >= recent_from for a in items)},
        "before": {"from": first.isoformat() if has_before else None,
                   "to": (recent_from - dt.timedelta(days=1)).isoformat() if has_before else None,
                   **_tally(a for day, items in by_date.items() if day < recent_from for a in items)},
    }


def _by_account(regular: list, attempts: list) -> list:
    """배치 종류·계정별. 계정과 순서는 로그의 프로필 줄에서 구하므로 긴 글이 없던 계정도 나온다"""
    orders = defaultdict(list)
    for batch in regular:
        for order, account in enumerate(batch.accounts, start=1):
            orders[(batch.batch_type, account)].append(order)
    grouped = _group(attempts, lambda attempt: (attempt.batch.batch_type, attempt.account))
    rows = [{"batch_type": batch_type, "account": account, "order": statistics.median(positions),
             **_tally(grouped.get((batch_type, account), []))} for (batch_type, account), positions in orders.items()]
    return sorted(rows, key=lambda row: (REGULAR_BATCH_TYPES.index(row["batch_type"]), row["order"], row["account"]))


def _by_ordinal(attempts: list) -> list:
    groups = _group(attempts, lambda attempt: min((attempt.ordinal - 1) // ORDINAL_GROUP_SIZE, LAST_ORDINAL_GROUP))
    rows = []
    for index in range(LAST_ORDINAL_GROUP + 1):
        first = index * ORDINAL_GROUP_SIZE + 1
        label = f"{first}번째 이상" if index == LAST_ORDINAL_GROUP else f"{first}~{first + ORDINAL_GROUP_SIZE - 1}번째"
        rows.append({"label": label, **_tally(groups.get(index, []))})
    return rows


def _by_elapsed_minute(attempts: list) -> list:
    groups = _group(attempts, lambda attempt: min(int((attempt.when - attempt.batch.start).total_seconds() // 60),
                                                  LAST_ELAPSED_MINUTE))
    return [{"label": f"{minute}분대" + (" 이상" if minute == LAST_ELAPSED_MINUTE else ""), **_tally(groups.get(minute, []))}
            for minute in range(LAST_ELAPSED_MINUTE + 1)]


def _by_account_order_and_ordinal(attempts: list) -> list:
    groups = _group(attempts, lambda attempt: (attempt.account_order >= LATE_ACCOUNT_ORDER, attempt.ordinal >= LATE_ORDINAL))
    account_labels = {False: f"1~{LATE_ACCOUNT_ORDER - 1}번째 계정", True: f"{LATE_ACCOUNT_ORDER}번째 이후 계정"}
    ordinal_labels = {False: f"{LATE_ORDINAL - 1}번째까지", True: f"{LATE_ORDINAL}번째 이후"}
    return [{"account_order": account_labels[late_account], "ordinal": ordinal_labels[late_ordinal],
             **_tally(groups.get((late_account, late_ordinal), []))}
            for late_account in (False, True) for late_ordinal in (False, True)]


def _by_start_time(attempts: list) -> list:
    """배치 종류와 시작 시각(KST, 10분 단위)별"""
    groups = _group(attempts, lambda attempt: (attempt.batch.batch_type, _kst(attempt.batch.start).strftime("%H:%M")[:4] + "0"))
    return [{"batch_type": batch_type, "start_time": start_time, **_tally(items)}
            for (batch_type, start_time), items in sorted(groups.items(), key=lambda pair: pair[0])]


def _next_after_timeout(regular: list) -> dict:
    """시간 초과 바로 다음에 연 긴 글(같은 배치)의 결과"""
    result = {"success": 0, "timeout": 0, "last_in_batch": 0}
    for batch in regular:
        for attempt, following in zip(batch.attempts, [*batch.attempts[1:], None]):
            if attempt.timed_out:
                result["last_in_batch" if following is None else "timeout" if following.timed_out else "success"] += 1
    return result


def _visits_per_post(regular: list) -> list:
    """긴 글 하나를 본 배치 수의 분포 (배치 종류별)"""
    rows = []
    for batch_type in REGULAR_BATCH_TYPES:
        visits = Counter()
        for batch in regular:
            if batch.batch_type == batch_type:
                visits.update({attempt.url for attempt in batch.attempts})
        if visits:
            distribution = sorted(Counter(visits.values()).items())
            rows.append({"batch_type": batch_type, "posts": len(visits), "distribution": [
                {"batches": batches, "posts": posts, "pct": round(100 * posts / len(visits), 1)} for batches, posts in distribution]})
    return rows


def _batch_time(regular: list, events: list) -> dict:
    """수집 단계 시간·배치당 긴 글 수(정기 배치)와 '[배치 종료]'·'[배치 실패]' 줄(전체 종류)"""
    collect, long_posts = [], []
    for batch_type in REGULAR_BATCH_TYPES:
        batches = [batch for batch in regular if batch.batch_type == batch_type]
        if not batches:
            continue
        seconds = [(batch.collected_at - batch.start).total_seconds() for batch in batches if batch.collected_at]
        usual = [value for value in seconds if value <= MAX_COLLECT_SECONDS]
        collect.append({
            "batch_type": batch_type,
            "batches": len(usual),
            "min": round(min(usual), 1) if usual else None,
            "median": round(statistics.median(usual), 1) if usual else None,
            "p90": round(_percentile(usual, 0.9), 1) if usual else None,
            "max": round(max(usual), 1) if usual else None,
            "outliers": len(seconds) - len(usual),
            "without_result": len(batches) - len(seconds),
        })
        numbers = [len(batch.attempts) for batch in batches]
        long_posts.append({"batch_type": batch_type, "batches": len(numbers), "median": statistics.median(numbers),
                           "p90": _percentile(numbers, 0.9), "max": max(numbers)})
    elapsed = defaultdict(list)
    for event in events:
        if event.kind == KIND_COMPLETED:
            elapsed[event.values[0]].append(float(event.values[1]))
    completed = [{"batch_type": batch_type, "count": len(values), "min": min(values),
                  "median": round(statistics.median(values), 1), "max": max(values)}
                 for batch_type, values in sorted(elapsed.items())]
    return {"collect": collect, "long_posts": long_posts, "completed": completed,
            "failed_lines": sum(event.kind == KIND_FAILED for event in events)}


def _account_failure_rows(account_failures: list) -> list:
    rows = []
    for event, batch in account_failures:
        account, message = event.values[0], event.values[1].strip()
        rows.append({
            "time": _iso(event.when),
            "batch_type": batch.batch_type if batch else None,
            "account": account,
            "since_batch_start": round((event.when - batch.start).total_seconds(), 1) if batch else None,
            "message": message[:MESSAGE_PREVIEW_LENGTH],
            # selenium 의 시간 초과 예외는 메시지가 비어 'Message:' 만 남는다
            "message_empty": message in ("", "Message:"),
        })
    return rows


def _classify(attempt: Attempt, before: list, after: list) -> str | None:
    """시간 초과된 시도의 분류 (그 시점에 저장돼 있을 본문을 따른다). 같은 배치에서 재시도로 읽었으면 가릴 것이 없으므로 None"""
    if attempt.was_read:
        return None
    if any(other.was_read for other in after):
        return CLASS_REREAD
    last_read = max((other.when for other in before if other.was_read), default=None)
    if last_read is None:
        return CLASS_NEVER_READ
    if attempt.outcome == OUTCOME_FT_SAVED:
        return CLASS_READ_BEFORE
    if any(other.outcome == OUTCOME_FT_SAVED and other.when > last_read for other in before):
        return CLASS_OVERWRITTEN
    return CLASS_KEPT


def _timeout_rows(attempts: list) -> list:
    """시간 초과 목록과 분류. 분류는 같은 URL 의 기간 안 다른 시도만 보고 정한다"""
    by_url = _group(attempts, lambda attempt: attempt.url)
    rows = []
    for attempt in sorted((attempt for attempt in attempts if attempt.timed_out), key=lambda item: item.when):
        same_url = [other for other in by_url[attempt.url] if other is not attempt]
        before = [other for other in same_url if other.when < attempt.when]
        after = [other for other in same_url if other.when > attempt.when]
        rows.append({
            "time": _iso(attempt.when + dt.timedelta(seconds=attempt.wait)),
            "batch_type": attempt.batch.batch_type,
            "account": attempt.account,
            "account_order": attempt.account_order,
            "ordinal": attempt.ordinal,
            "batch_attempts": len(attempt.batch.attempts),
            "wait_seconds": round(attempt.wait, 1),
            "max_tries": attempt.max_tries,
            "outcome": attempt.outcome,
            "attempts_before": len(before),
            "attempts_after": len(after),
            "classification": _classify(attempt, before, after),
            "revision": attempt.revision,
            "url": attempt.url,
        })
    return rows


def _not_reread_urls(attempts: list, retry_lines: list) -> list:
    """
    복구 대상 후보: 본문을 읽지 못했고 그 뒤 배치도 다시 읽지 못한 글의 URL (시각순, 중복 없음).
    읽지 못한 글이 저장되지 않는 새 형식에서는, 앞 배치가 읽은 글이면 그때 저장한 본문이 남아 있으므로 넣지 않습니다.
    '[긴 글 본문 실패]' 줄은 시도에 붙이지 못했거나 새 탭을 열지 않은 글이어도 모두 봅니다.
    시간 초과 없이 읽기 오류로만 끝난 시도는 읽은 것으로도 후보로도 보지 않습니다 (요약의 find_element 집계가 셈).
    """
    read_at = _group((attempt for attempt in attempts if attempt.was_read), lambda attempt: attempt.url)
    unread = [(attempt.when, attempt.url, attempt.outcome == OUTCOME_FT_SAVED) for attempt in attempts
              if not attempt.was_read and attempt.outcome != OUTCOME_READ_ERROR]
    unread += [(line.event.when, line.event.values[0], False) for line in retry_lines if line.event.kind == KIND_LONG_FAILED]
    urls = []
    for when, url, overwritten in sorted(unread, key=lambda item: item[0]):
        reads = read_at.get(url, [])
        if any(read.when > when for read in reads) or reads and not overwritten:
            continue
        urls.append(url)
    return list(dict.fromkeys(urls))


def _count_lines(retry_lines: list, kind: str) -> int:
    return sum(line.event.kind == kind for line in retry_lines)


def _limit_batches(retry_lines: list, kind: str) -> int:
    """한도 줄이 나온 배치 수 (배치에 못 붙인 줄은 뺀다)"""
    return len({id(line.batch) for line in retry_lines if line.event.kind == kind and line.batch})


def _long_post_retry(attempts: list, not_opened: list, lost_lines: int, retry_lines: list) -> dict:
    """긴 글 재시도 집계. 본문 실패(failed)에는 한도 때문에 열지 않은 글도 들어 있다 (수집기의 '긴 글 결과:' 줄과 같음)"""
    read = sum(attempt.outcome == OUTCOME_RETRY for attempt in attempts)
    # '시도 1/1' 은 재시도 한도 뒤라 다시 열지 않은 글이다
    retried = sum((attempt.max_tries or 0) >= 2 or attempt.outcome == OUTCOME_RETRY for attempt in attempts)
    return {
        "retried": retried,
        "read": read,
        "read_pct": round(100 * read / retried, 2) if retried else None,
        "failed": sum(attempt.outcome == OUTCOME_FAILED for attempt in attempts) + len(not_opened),
        "not_opened": len(not_opened),
        "unattached_lines": lost_lines,
        "retry_limit_batches": _limit_batches(retry_lines, KIND_LONG_RETRY_LIMIT),
        "failure_limit_batches": _limit_batches(retry_lines, KIND_LONG_FAILURE_LIMIT),
    }


def _profile_retry(retry_lines: list) -> dict:
    """프로필 화면의 시간 초과(첫 시도 기준)와 결말. 마지막 시도('시도 2/2', 한도 뒤에는 '시도 1/1')도 시간 초과면 끝내 실패다"""
    timeouts = [line.event.values for line in retry_lines if line.event.kind == KIND_PROFILE_TIMEOUT]
    return {
        "timeouts": sum(int(values[0]) == 1 for values in timeouts),
        "opened": _count_lines(retry_lines, KIND_PROFILE_RETRY_OK),
        "failed": sum(int(values[0]) == int(values[1]) for values in timeouts),
        "retry_limit_batches": _limit_batches(retry_lines, KIND_PROFILE_RETRY_LIMIT),
    }


def parse_screen(raw: str) -> dict | None:
    """
    화면 상태 한 줄을 항목별로 나눕니다. 이름은 로그에 적힌 그대로이고, 수집기가 읽지 못한 항목('?')은 None 입니다.
    :return: 모양이 달라 나누지 못하면 None
    """
    match = SCREEN_PATTERN.fullmatch(raw.strip())
    if match is None:
        return None
    title, url, article, tweet_text, primary_column, text = (None if value == "?" else value for value in match.groups())
    return {
        "title": title[1:-1] if title is not None else None,
        "url": url,
        "article": int(article) if article is not None else None,
        "tweetText": int(tweet_text) if tweet_text is not None else None,
        "primaryColumn": primary_column,
        "text": text[1:-1] if text is not None else None,
    }


def _screen_rows(retry_lines: list) -> list:
    """시간 초과 줄마다(재시도의 시간 초과도 한 줄씩) 그때의 화면 상태. 로그는 30일 뒤 사라지므로 원문도 함께 넣는다"""
    rows = []
    for line in retry_lines:
        if line.event.kind not in (KIND_LONG_TIMEOUT, KIND_PROFILE_TIMEOUT):
            continue
        is_long_post = line.event.kind == KIND_LONG_TIMEOUT
        tried, max_tries, name, raw = line.event.values
        rows.append({
            "time": _iso(line.event.when),
            "target": TARGET_LONG_POST if is_long_post else TARGET_PROFILE,
            "batch_type": line.batch.batch_type if line.batch else None,
            "account": line.account if is_long_post else name,
            "post_url": name if is_long_post else None,
            "try": int(tried),
            "max_tries": int(max_tries),
            "screen": parse_screen(raw),
            "raw": raw,
        })
    return rows


def _screens_by_state(screens: list) -> list:
    """화면 상태가 같은 줄의 묶음 (많은 것부터, 같으면 처음 나온 것부터)"""
    keys = ("title", "article", "tweetText", "primaryColumn")
    groups = Counter((row["target"], *(row["screen"][key] for key in keys)) for row in screens if row["screen"])
    return [{**dict(zip(("target", *keys), group)), "count": count} for group, count in groups.most_common()]


def _check_long_post_results(retry_lines: list) -> dict:
    """
    수집기가 배치 끝에 남긴 '긴 글 결과:' 줄의 숫자와 이 도구가 센 줄 수를 배치마다 견줍니다 (로그 줄이 빠졌는지 확인).
    수집기는 읽기 오류로 끝난 긴 글을 '긴 글 N건'에 넣지 않으므로, 긴 글 수는 이 도구가 센 것보다 많을 때만 다른 것으로 봅니다.
    """
    checked, mismatched = 0, []
    for batch, lines in _group((line for line in retry_lines if line.batch), lambda line: line.batch).items():
        result = next((line.event for line in lines if line.event.kind == KIND_LONG_RESULT), None)
        if result is None:
            continue
        checked += 1
        names = ("long_posts", "timeouts", "read_by_retry", "failed", "not_opened")
        logged = dict(zip(names, (int(value or 0) for value in result.values)))
        not_opened = sum(line.event.kind == KIND_LONG_FAILED and bool(line.event.values[1]) for line in lines)
        counted = dict(zip(names, (len(batch.attempts) + not_opened, _count_lines(lines, KIND_LONG_TIMEOUT),
                                   _count_lines(lines, KIND_LONG_RETRY_OK), _count_lines(lines, KIND_LONG_FAILED), not_opened)))
        if logged["long_posts"] > counted["long_posts"] or any(logged[name] != counted[name] for name in names[1:]):
            mismatched.append({"time": _iso(result.when), "batch_type": batch.batch_type, "logged": logged, "counted": counted})
    return {"batches": checked, "mismatched": mismatched}


def analyze(rows: list, period: dict | None = None) -> dict:
    """
    로그 줄(slim_entry 형식)의 시간 초과 분포를 계산합니다. 입출력이 없는 순수 함수입니다.
    분포 표는 정기 배치(tweet, tweet_2nd)만, 전체 합계와 시간 초과 목록은 모든 배치를 대상으로 합니다.
    :param dict period: 리포트에 그대로 넣을 요청 기간·자료 상태 (describe_period)
    """
    events, skipped = parse_events(rows)
    batches, account_failures, retry_lines, unassigned, checkup_attempts = build_batches(events)
    timeouts, find_element_events = pair_timeouts(events)
    unattached = attach_timeouts(timeouts, batches)
    unattached_new, lost_lines = attach_retry_lines(retry_lines)
    unattached = sorted(unattached + unattached_new, key=lambda pair: pair[0].when)
    mark_read_errors(find_element_events, checkup_attempts)
    not_opened = [line for line in retry_lines if line.event.kind == KIND_LONG_FAILED and line.event.values[1]]

    all_attempts = [attempt for batch in batches for attempt in batch.attempts]
    regular = [batch for batch in batches if batch.batch_type in REGULAR_BATCH_TYPES]
    attempts = [attempt for batch in regular for attempt in batch.attempts]
    timeout_rows = _timeout_rows(all_attempts)
    timeouts_by_url = Counter(row["url"] for row in timeout_rows)
    waits = [row["wait_seconds"] for row in timeout_rows]
    per_batch = Counter(sum(attempt.timed_out for attempt in batch.attempts) for batch in regular)
    classes = Counter(row["classification"] for row in timeout_rows)
    class_names = [*CLASSIFICATIONS, *(name for name in NEW_FORMAT_CLASSIFICATIONS if classes[name])]
    outcomes = Counter(attempt.outcome for attempt in all_attempts)
    screens = _screen_rows(retry_lines)

    return {
        "period": period,
        "log_range": {"first": _iso(events[0].when) if events else None, "last": _iso(events[-1].when) if events else None,
                      "lines": len(events)},
        "summary": {
            "batches": dict(sorted(Counter(batch.batch_type for batch in batches).items())),
            **_tally(all_attempts),
            "regular_attempts": len(attempts),
            "timeout_urls": len(timeouts_by_url),
            "repeated_timeout_urls": sum(count >= 2 for count in timeouts_by_url.values()),
            "unattached_timeouts": len(unattached),
            "find_element_lines": len(find_element_events),
            "find_element_urls": len({event.values[0] for event in find_element_events}),
            "unassigned_lines": unassigned,
            "skipped_lines": skipped,
            "outcomes": {name: outcomes[name] for name in OUTCOMES},
            "retry_log_lines": len(retry_lines),        # 새 형식의 줄 수. 0 이면 옛 형식만 있는 기간
            "long_post_retry": _long_post_retry(all_attempts, not_opened, lost_lines, retry_lines),
            "profile_retry": _profile_retry(retry_lines),
        },
        "trend": _trend(regular, attempts, not_opened, events),
        "by_account": _by_account(regular, attempts),
        "by_ordinal": _by_ordinal(attempts),
        "by_elapsed_minute": _by_elapsed_minute(attempts),
        "by_account_order_and_ordinal": _by_account_order_and_ordinal(attempts),
        "by_start_time": _by_start_time(attempts),
        "next_after_timeout": _next_after_timeout(regular),
        "timeouts_per_batch": [{"timeouts": number, "batches": count} for number, count in sorted(per_batch.items())],
        "visits_per_post": _visits_per_post(regular),
        "timeout_wait_seconds": {"count": len(waits), "min": min(waits, default=None), "max": max(waits, default=None)},
        "batch_time": _batch_time(regular, events),
        "account_failures": _account_failure_rows(account_failures),
        "timeouts": timeout_rows,
        "timeouts_by_classification": {name: classes[name] for name in class_names},
        "unattached_timeouts": [{"time": _iso(event.when), "url": url} for event, url in unattached],
        "not_reread_urls": _not_reread_urls(all_attempts, retry_lines),
        "not_opened": [{"time": _iso(line.event.when), "batch_type": line.batch.batch_type if line.batch else None,
                        "account": line.account, "url": line.event.values[0]} for line in not_opened],
        "long_post_result_check": _check_long_post_results(retry_lines),
        "screens": screens,
        "screens_by_state": _screens_by_state(screens),
    }


# ============================================================
# 출력
# ============================================================

def format_json(report: dict) -> str:
    return json.dumps(report, ensure_ascii=False, indent=2)


def _pad(value, width: int) -> str:
    """화면 너비(한글은 2칸)를 맞춰 오른쪽을 채웁니다."""
    text = str(value)
    return text + " " * (width - sum(2 if unicodedata.east_asian_width(ch) in "WF" else 1 for ch in text))


def _rate(row: dict) -> str:
    return "-" if row["rate_pct"] is None else f"{row['rate_pct']:.2f}%"


def _tally_text(row: dict) -> str:
    return f"시도 {row['attempts']:5d}  시간 초과 {row['timeouts']:3d}  {_rate(row)}"


def _short_time(iso: str) -> str:
    """'2026-12-11T07:41:16+09:00' -> '12-11 07:41:16'"""
    return iso[5:19].replace("T", " ")


def _text_summary(report: dict) -> list:
    period, summary, log_range = report["period"], report["summary"], report["log_range"]
    read_errors = summary["outcomes"][OUTCOME_READ_ERROR]
    lines = ["[1] 요약"]
    if period:
        lines.append(f"  요청 기간(UTC 일자): {period['since']} ~ {period['until']} ({period['days']}일), 자료 있음 {period['days_with_data']}일")
        for key, label in (("days_without_data", "자료 없음"), ("days_incomplete", "미완료(보존 기간 안이면 다음 실행 때 다시 받음)"),
                           ("days_with_no_lines", "받았지만 0줄")):
            if period[key]:
                lines.append(f"  {label}: {len(period[key])}일 ({', '.join(period[key])})")
    if log_range["lines"]:
        lines.append(f"  실제 로그 범위(KST): {log_range['first']} ~ {log_range['last']} ({log_range['lines']:,}줄)")
    else:
        lines.append("  로그 줄이 없습니다.")
    batches = ", ".join(f"{name} {count}" for name, count in summary["batches"].items()) or "없음"
    lines += [
        f"  배치 {sum(summary['batches'].values())}개 ({batches})",
        f"  긴 글 시도 {summary['attempts']:,}회 (정기 배치 {summary['regular_attempts']:,}회), "
        f"시간 초과 {summary['timeouts']}건 ({_rate(summary)})",
        f"  시간 초과 URL {summary['timeout_urls']}개, 두 번 이상 시간 초과된 URL {summary['repeated_timeout_urls']}개",
        f"  find_element 실패(시간 초과가 아닌 'plz checkup post') {summary['find_element_lines']}줄, "
        f"URL {summary['find_element_urls']}개"
        + (f", 그중 긴 글을 열다 난 것 {read_errors}회" if read_errors else ""),
        f"  배치에 못 붙인 줄 {summary['unassigned_lines']}개, 시도에 못 붙인 시간 초과 {summary['unattached_timeouts']}건, "
        f"규칙에 맞지 않아 건너뛴 줄 {summary['skipped_lines']}개",
    ]
    for item in report["unattached_timeouts"]:
        lines.append(f"    시도에 못 붙인 시간 초과: {_short_time(item['time'])} {item['url'] or '(글을 알 수 없음)'}")
    return lines + (_text_retry(report) if summary["retry_log_lines"] else [])


def _text_retry(report: dict) -> list:
    """[1] 요약의 재시도 집계 (새 형식의 줄이 있는 기간에만)"""
    summary, check = report["summary"], report["long_post_result_check"]
    long_post, profile = summary["long_post_retry"], summary["profile_retry"]
    read_pct = "-" if long_post["read_pct"] is None else f"{long_post['read_pct']:.2f}%"
    lines = [
        "  시간 초과의 결말: " + ", ".join(f"{name} {summary['outcomes'][name]}건" for name in TIMEOUT_OUTCOMES),
        f"  긴 글 재시도 {long_post['retried']}건 가운데 {long_post['read']}건을 읽음 ({read_pct}), "
        f"본문 실패 {long_post['failed']}건(한도로 열지 않음 {long_post['not_opened']}건 포함)",
        f"  프로필 화면 시간 초과 {profile['timeouts']}건(첫 시도 기준): 재시도로 열림 {profile['opened']}건, 끝내 실패 {profile['failed']}건",
        f"  한도에 닿은 배치: 긴 글 재시도 {long_post['retry_limit_batches']}개, 긴 글 본문 실패 {long_post['failure_limit_batches']}개, "
        f"프로필 재시도 {profile['retry_limit_batches']}개",
    ]
    if long_post["unattached_lines"]:
        lines.append(f"  시도에 못 붙인 재시도·결말 줄 {long_post['unattached_lines']}개 ('긴 글을 발견했습니다' 줄이 빠졌을 수 있음)")
    if check["mismatched"]:
        lines.append(f"  '긴 글 결과' 줄이 센 값과 다른 배치 {len(check['mismatched'])}개 / 확인한 배치 {check['batches']}개 "
                     f"(로그 줄이 빠졌을 수 있음)")
    for item in check["mismatched"]:
        logged, counted = item["logged"], item["counted"]
        numbers = ", ".join(f"{label} {logged[key]}/{counted[key]}" for label, key in (
            ("긴 글", "long_posts"), ("시간 초과", "timeouts"), ("재시도로 읽음", "read_by_retry"), ("본문 실패", "failed"),
            ("열지 않음", "not_opened")))
        lines.append(f"    {_short_time(item['time'])} {item['batch_type']} (로그/센 값): {numbers}")
    return lines


def _text_date_retry(row: dict) -> str:
    """추세 한 줄의 끝에 붙이는 재시도 결과 (있는 일자에만)"""
    if not row["read_by_retry"] and not row["failed"]:
        return ""
    return f"  재시도로 읽음 {row['read_by_retry']}, 본문 실패 {row['failed']}"


def _text_trend(report: dict) -> list:
    trend = report["trend"]
    lines = ["[2] 추세 (KST 일자별, 정기 배치)"]
    lines += [f"  {row['date'][5:]}  배치 {row['batches']:2d}  {_tally_text(row)}{_text_date_retry(row)}" for row in trend["by_date"]]
    parts = []
    for key, label in (("recent", f"최근 {RECENT_DAYS}일"), ("before", "그 앞 기간")):
        row = trend[key]
        dates = f"({row['from'][5:]} ~ {row['to'][5:]})" if row["from"] else "(자료 없음)"
        parts.append(f"{label}{dates} {row['timeouts']}/{row['attempts']} = {_rate(row)}")
    return lines + ["  " + "  |  ".join(parts)]


def _text_tables(report: dict) -> list:
    lines = ["[3] 계정별 (정기 배치, 순서는 배치 안 계정 순서의 중앙값)"]
    lines += [f"  {_pad(row['batch_type'], 10)} {row['order']:4g}  {_pad(row['account'], 18)} {_tally_text(row)}"
              for row in report["by_account"]]
    lines += ["", "[4] 배치 안 위치별 (정기 배치)"]
    for title, key, label in (
            ("긴 글 순번별", "by_ordinal", lambda row: row["label"]),
            ("배치 시작 뒤 경과 분별", "by_elapsed_minute", lambda row: row["label"]),
            ("계정 순서 × 순번", "by_account_order_and_ordinal", lambda row: f"{row['account_order']}, {row['ordinal']}"),
            ("배치 종류·시작 시각(KST)별", "by_start_time", lambda row: f"{row['batch_type']} {row['start_time']}")):
        lines.append(f"  {title}")
        lines += [f"    {_pad(label(row), 32)} {_tally_text(row)}" for row in report[key]]

    following = report["next_after_timeout"]
    per_batch = ", ".join(f"{row['timeouts']}건 {row['batches']}개" for row in report["timeouts_per_batch"]) or "없음"
    lines += ["", "[5] 시간 초과 바로 다음 긴 글 (정기 배치)",
              f"  성공 {following['success']}, 시간 초과 {following['timeout']}, 배치의 마지막 긴 글 {following['last_in_batch']}",
              f"  배치당 시간 초과 수: {per_batch}",
              "", "[6] 긴 글 하나를 본 배치 수 (정기 배치)"]
    for row in report["visits_per_post"]:
        distribution = ", ".join(f"{item['batches']}번 {item['posts']}개({item['pct']:.0f}%)" for item in row["distribution"])
        lines.append(f"  {_pad(row['batch_type'], 10)} 글 {row['posts']}개: {distribution}")
    wait = report["timeout_wait_seconds"]
    lines += ["", "[7] 긴 글 발견 → 시간 초과 경고 (첫 시도)",
              f"  {wait['count']}건: 최소 {wait['min']}초, 최대 {wait['max']}초" if wait["count"] else "  시간 초과 없음"]
    return lines


def _text_batch_time(report: dict) -> list:
    times = report["batch_time"]
    lines = ["[8] 배치 시간", "  수집 단계(웹 드라이버 설정 → 수집 결과, 정기 배치)"]
    for row in times["collect"]:
        numbers = (f"최소 {row['min']:.0f}, 중앙값 {row['median']:.0f}, 90% {row['p90']:.0f}, 최대 {row['max']:.0f}초"
                   if row["batches"] else "자료 없음")
        lines.append(f"    {_pad(row['batch_type'], 10)} {row['batches']}개: {numbers} "
                     f"({MAX_COLLECT_SECONDS:,}초 넘어 뺀 것 {row['outliers']}개, '수집 결과' 줄 없음 {row['without_result']}개)")
    lines.append("  배치당 긴 글 수 (정기 배치)")
    lines += [f"    {_pad(row['batch_type'], 10)} 중앙값 {row['median']:g}, 90% {row['p90']}, 최대 {row['max']}"
              for row in times["long_posts"]]
    lines.append("  [배치 종료] status=completed 의 elapsed")
    lines += [f"    {_pad(row['batch_type'], 10)} {row['count']}회: 최소 {row['min']}, 중앙값 {row['median']}, 최대 {row['max']}초"
              for row in times["completed"]]
    return lines + [f"  [배치 실패] {times['failed_lines']}줄"]


def _text_lists(report: dict) -> list:
    lines = [f"[9] 계정 단위 수집 실패 {len(report['account_failures'])}건 (KST)"]
    for item in report["account_failures"]:
        since = "배치를 알 수 없음" if item["since_batch_start"] is None else f"배치 시작 뒤 {item['since_batch_start']:.0f}초"
        message = f"{item['message']} (빈 메시지)".strip() if item["message_empty"] else item["message"]
        lines.append(f"  {_short_time(item['time'])} {_pad(item['batch_type'] or '-', 10)} {_pad(item['account'], 18)} {since}, "
                     f"예외 메시지: {message}")

    lines += ["", f"[10] 시간 초과 목록 {len(report['timeouts'])}건 (KST. 앞·뒤는 같은 URL 의 기간 안 다른 시도 수)"]
    for item in report["timeouts"]:
        lines.append(f"  {_short_time(item['time'])} {_pad(item['batch_type'], 10)} {_pad(item['account'] or '-', 18)} "
                     f"계정 순서 {item['account_order']:2d}  순번 {item['ordinal']:2d}/{item['batch_attempts']:2d}  "
                     f"대기 {item['wait_seconds']:4.1f}초  앞 {item['attempts_before']} 뒤 {item['attempts_after']}  "
                     f"{', '.join(filter(None, (item['outcome'], item['classification'])))}  {item['url']}")
    lines += [f"  분류: {name} {count}건" for name, count in report["timeouts_by_classification"].items()]

    lines += ["", f"[11] 읽지 못했고 뒤 배치도 다시 읽지 못한 글의 URL {len(report['not_reread_urls'])}개 (복구 대상 후보)"]
    return lines + [f"  {url}" for url in report["not_reread_urls"]]


def _text_screens(report: dict) -> list:
    screens = report["screens"]
    lines = [f"[12] 시간 초과 때의 화면 상태 {len(screens)}줄 (새 형식만. 재시도 때의 시간 초과도 한 줄씩. 줄마다의 전체 내용은 --format json)"]
    for row in report["screens_by_state"]:
        title, article, tweet_text, column = ("?" if row[key] is None else row[key]
                                              for key in ("title", "article", "tweetText", "primaryColumn"))
        title = title if row["title"] is None else f"'{title}'"
        lines.append(f"  {_pad(row['target'], 6)} {row['count']:3d}줄  title={title} article={article} tweetText={tweet_text} "
                     f"primaryColumn={column}")
    unread = sum(row["screen"] is None for row in screens)
    return lines + ([f"  화면 상태의 형식을 읽지 못한 줄 {unread}개"] if unread else [])


def format_text(report: dict) -> str:
    """analyze 결과를 사람이 읽는 텍스트 리포트로 그립니다."""
    sections = [["=== 긴 글 시간 초과 로그 리포트 ==="], _text_summary(report), _text_trend(report),
                _text_tables(report), _text_batch_time(report), _text_lists(report), _text_screens(report)]
    return "\n\n".join("\n".join(section) for section in sections)


# ============================================================
# CLI 파서 및 진입점
# ============================================================

def _parse_ymd(value: str) -> dt.date:
    if not re.fullmatch(r"[0-9]{8}", value):
        raise argparse.ArgumentTypeError(f"일자 형식이 YYYYMMDD 가 아님: {value}")
    try:
        return dt.datetime.strptime(value, "%Y%m%d").date()
    except ValueError as e:
        raise argparse.ArgumentTypeError(f"없는 일자: {value}") from e


def build_parser() -> argparse.ArgumentParser:
    # 옵션 줄여 쓰기를 막는다 (실행 스크립트가 --work-dir 를 그대로 읽어 리포트 폴더를 정한다)
    parser = argparse.ArgumentParser(
        description="긴 글 시간 초과 Cloud Run 로그 모니터링 (Cloud Logging 읽기 전용)", allow_abbrev=False)
    parser.add_argument("--days", type=int, default=None,
                        help=f"오늘(UTC)을 포함한 최근 N일 (기본: {DEFAULT_DAYS}. --since/--until 과 함께 쓸 수 없음)")
    parser.add_argument("--since", type=_parse_ymd, default=None, help="시작 일자 YYYYMMDD (UTC, 포함). --until 과 함께 지정")
    parser.add_argument("--until", type=_parse_ymd, default=None, help="끝 일자 YYYYMMDD (UTC, 포함). --since 와 함께 지정")
    source_group = parser.add_mutually_exclusive_group()
    source_group.add_argument("--refetch", action="store_true",
                              help="캐시가 있어도 다시 받아 기존 줄과 합치기")
    source_group.add_argument("--offline", action="store_true", help="gcloud 를 부르지 않고 받아 둔 캐시만으로 리포트")
    parser.add_argument("--format", choices=(FORMAT_TEXT, FORMAT_JSON), default=FORMAT_TEXT, help="표준 출력 형식 (기본: text)")
    parser.add_argument("--work-dir", default=DEFAULT_WORK_DIR, help=f"캐시를 둘 작업 폴더 (기본: {DEFAULT_WORK_DIR})")
    parser.add_argument("--service", default=DEFAULT_SERVICE, help=f"Cloud Run 서비스 이름 (기본: {DEFAULT_SERVICE})")
    parser.add_argument("--project", default=None, help="GCP 프로젝트 ID (기본: gcloud 설정값)")
    parser.add_argument("--limit-per-day", type=int, default=DEFAULT_LIMIT_PER_DAY,
                        help=f"하루에 받을 최대 줄 수 (기본: {DEFAULT_LIMIT_PER_DAY})")
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT_SECONDS,
                        help=f"gcloud 호출 한 번의 시간 제한(초, 기본: {DEFAULT_TIMEOUT_SECONDS})")
    return parser


def resolve_days(parser: argparse.ArgumentParser, args, now: dt.datetime) -> list:
    """인자에서 대상 일자(UTC) 목록을 구합니다. 잘못된 조합이면 종료 코드 2 로 끝냅니다."""
    today = now.astimezone(dt.timezone.utc).date()
    if args.since is None and args.until is None:
        count = DEFAULT_DAYS if args.days is None else args.days
        if count < 1:
            parser.error("--days 는 1 이상의 정수여야 합니다.")
        if count > MAX_DAYS:
            parser.error(f"--days 는 {MAX_DAYS} 이하여야 합니다.")
        since, until = today - dt.timedelta(days=count - 1), today
    else:
        if args.days is not None:
            parser.error("--days 와 --since/--until 은 함께 쓸 수 없습니다.")
        if args.since is None or args.until is None:
            parser.error("--since 와 --until 은 함께 지정해야 합니다.")
        since, until = args.since, args.until
        if since > until:
            parser.error("--since 가 --until 보다 뒤입니다.")
        if (until - since).days >= MAX_DAYS:
            parser.error(f"--since ~ --until 기간은 {MAX_DAYS}일 이하여야 합니다.")
        if until > today:
            parser.error(f"--until 이 오늘(UTC {format_ymd(today)})보다 뒤입니다. 일자는 UTC 기준입니다.")
    return [since + dt.timedelta(days=offset) for offset in range((until - since).days + 1)]


def main(argv=None, run_command=None, now_fn=utc_now, sleep=time.sleep) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.limit_per_day < 1:
        parser.error("--limit-per-day 는 1 이상의 정수여야 합니다.")
    if not 0 < args.timeout < float("inf"):
        parser.error("--timeout 은 0 보다 큰 유한한 수여야 합니다.")
    days = resolve_days(parser, args, now_fn())

    try:
        caches = collect_days(days, args, run_command or run_subprocess, now_fn, sleep)
    except (GcloudError, CacheMismatchError, OSError) as e:
        logger.error(f"로그를 준비하지 못해 끝냅니다: {e}")
        return 1
    rows = [line for day in days if day in caches for line in caches[day]["lines"]]
    report = analyze(rows, describe_period(days, caches))
    print(format_json(report) if args.format == FORMAT_JSON else format_text(report))
    return 0


if __name__ == "__main__":
    sys.exit(main())
