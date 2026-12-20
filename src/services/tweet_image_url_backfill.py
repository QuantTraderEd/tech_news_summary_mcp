"""
과거 트윗 수집 내역 image_urls 보완 배치 (1회성)

GCS 의 일자별 누적 파일(news_data/{yyyymmdd}/summarized_posts_agg.json)에서 image_urls 키가 없는 게시글을 찾아,
X 의 공개 임베드 응답(https://cdn.syndication.twimg.com/tweet-result)으로 첨부 사진 URL 을 조회해 채웁니다.
개발 계획서: doc/plans/DEV_PLAN_TWEET_IMAGE_URL_BACKFILL_20261206.md

명령
  inventory : 대상 파악 (읽기 전용, 조회 없음). run 이 끝난 뒤 다시 실행하면 검증에 쓴다
  pilot     : 운영 배치가 이미 저장한 image_urls 와 조회 결과를 대조해 조회 방식을 검증 (읽기 전용)
  run       : 오래된 일자부터 일자 단위로 조회·복사하고 반영 (--execute 를 줘야 GCS 에 쓴다)

조회 대상 (일자 D 의 누적 파일에서 모두 만족하는 게시글)
  1. image_urls 키가 없다 (키가 있으면 값이 [] 여도 대상이 아니다)
  2. url 에서 /status/(\\d+) 로 게시글 ID 를 얻을 수 있다
  3. 전일자(D-1) 누적 파일에 같은 url 이 없다
  4. D 의 보고서에 조회 불가(unavailable)로 기록돼 있지 않다

전일자 중복 (1·2 를 만족하고 D-1 누적 파일에 같은 url 이 있는 게시글)
  조회하지 않고, D-1 항목에 image_urls 값(목록)이 있으면 그 값을 복사해 넣습니다.
  D-1 항목에 키가 없으면(조회 불가·오류·미처리) 키 없이 둡니다. 값이 목록이 아니면 복사하지 않고 경고합니다.
  D-1 의 값은 이렇게 정합니다.
    - D-1 을 이번 실행에서 처리했으면 이번 실행의 채움·복사가 반영된 상태
      (미리보기는 반영했다면 됐을 상태, --execute 에서 반영에 실패했으면 읽은 원본)
    - 이번 실행에서 처리하지 않았으면(범위 밖 등) GCS 의 D-1 누적 파일
  그래서 3일 이상 이어지는 게시글도 한 번의 실행에서 D-2 -> D-1 -> D 로 이어 복사됩니다.
  결과가 처리 순서에 따라 달라지므로 run 은 일자를 반드시 오래된 순으로 처리합니다.

GCS 접근은 실행 환경(GCP VM)의 서비스 계정을 씁니다. config.json, X 쿠키, Chrome 은 필요 없습니다.
"""
import os
import re
import sys
import site
import json
import math
import time
import random
import signal
import logging
import argparse
import datetime as dt
from collections import Counter
from dataclasses import dataclass, field
from urllib.parse import urlparse

import requests
from google.api_core.exceptions import PreconditionFailed

src_path = os.path.dirname(__file__)
pjt_home_path = os.path.join(src_path, os.pardir, os.pardir)
pjt_home_path = os.path.abspath(pjt_home_path)
site.addsitedir(pjt_home_path)

from src.services.tweet_scrapper_post import normalize_image_url

# --- 로거 설정 ---
logger = logging.getLogger(__file__)
formatter = logging.Formatter('%(asctime)s [%(levelname)s] %(filename)s %(lineno)d: %(message)s', datefmt='%Y-%m-%d %H:%M:%S')
logger.setLevel(logging.INFO)
stream_log = logging.StreamHandler(sys.stdout)
stream_log.setFormatter(formatter)
logger.addHandler(stream_log)

# --- GCS 경로 ---
BUCKET_NAME = "gcs-private-pjt-data"
DATA_BASE_PATH = "news_data"
AGG_FILE_NAME = "summarized_posts_agg.json"
STATE_BASE_PATH = "news_data_backfill/image_urls"
BACKUP_BASE_PATH = "news_data_backup/image_urls_backfill"
# 일자 폴더가 아닌 자리표시자 일자 (gcs_upload_json 의 기본값)
PLACEHOLDER_YMD = "20000101"
# 로컬 작업 폴더 (로그, 미리보기 보고서, inventory·pilot 보고서 사본)
LOCAL_WORK_DIR = os.path.join(pjt_home_path, "data", "backfill_image_urls")

# --- 임베드 조회 설정 ---
EMBED_URL = "https://cdn.syndication.twimg.com/tweet-result"
REQUEST_TIMEOUT = 10                 # 요청 한 번의 응답 대기 시간(초)
DEFAULT_DELAY_RANGE = (0.8, 1.5)     # 요청 사이 대기 시간(초) 범위
MAX_ATTEMPTS = 3                     # 429·5xx·네트워크 오류 시 최대 시도 횟수
RETRY_BASE_DELAY = 5.0               # 재시도 대기 시간(초). 2배씩 증가 (5, 10)
MAX_CONSECUTIVE_ERRORS = 10          # 연속 오류가 이만큼이면 중단 (차단·응답 형식 변경으로 판단)
USER_AGENT = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/141.0.0.0 Safari/537.36")

STATUS_OK = "ok"
STATUS_UNAVAILABLE = "unavailable"
STATUS_ERROR = "error"

# pilot 기본 표본 수
DEFAULT_PILOT_SAMPLE_SIZE = 300

YMD_PATTERN = re.compile(r"^\d{8}$")
STATUS_ID_PATTERN = re.compile(r"/status/(\d+)")
MEDIA_URL_PATTERN = re.compile(r"^https://pbs\.twimg\.com/media/([A-Za-z0-9_-]+)\.([A-Za-z0-9]+)$")
_BASE36_DIGITS = "0123456789abcdefghijklmnopqrstuvwxyz"


class AggFormatError(ValueError):
    """누적 파일이 게시글(dict) 목록 형식이 아닐 때"""


class ConcurrentModificationError(Exception):
    """읽은 뒤 다른 실행이 누적 파일을 바꿔 generation 조건이 맞지 않을 때"""


# ============================================================
# 조회·해석·변환 (proto_type/tweet_image_url_embed.py 에서 옮김)
# ============================================================

def extract_post_id(post_url):
    """게시글 url(https://x.com/{user}/status/{id})에서 게시글 ID 를 꺼냅니다. 없으면 None."""
    if not isinstance(post_url, str):
        return None
    match = STATUS_ID_PATTERN.search(urlparse(post_url).path)
    return match.group(1) if match else None


def make_embed_token(post_id: str) -> str:
    """
    임베드 요청의 token 값을 만듭니다.
    공개 임베드 위젯의 계산식 ((id / 1e15) * PI).toString(36) 에서 '0' 과 '.' 을 뺀 값을 근사합니다.
    2026-12-06 확인 시 비어 있지 않은 아무 값이나 통과했고, 빈 값이면 {} 가 왔습니다.
    """
    num = (int(post_id) / 1e15) * math.pi
    int_part, frac = int(num), num - int(num)
    digits = ""
    while True:
        int_part, r = divmod(int_part, 36)
        digits = _BASE36_DIGITS[r] + digits
        if int_part == 0:
            break
    frac_digits = ""
    while frac > 0 and len(frac_digits) < 11:
        frac *= 36
        d = int(frac)
        frac_digits += _BASE36_DIGITS[d]
        frac -= d
    return re.sub(r"(0+|\.)", "", f"{digits}.{frac_digits}") or "a"


def to_scraper_image_url(media_url):
    """
    임베드 응답의 사진 URL 을 일일 수집과 같은 형식으로 바꿉니다.
    https://pbs.twimg.com/media/AbC.jpg -> https://pbs.twimg.com/media/AbC?format=jpg&name=large
    형식이 다르면 None 을 반환합니다.
    """
    if not isinstance(media_url, str):
        return None
    match = MEDIA_URL_PATTERN.match(media_url)
    if not match:
        return None
    media_key, ext = match.groups()
    return normalize_image_url(f"https://pbs.twimg.com/media/{media_key}?format={ext}&name=large")


def parse_embed_response(post_id: str, body) -> dict:
    """
    임베드 응답(JSON)을 해석합니다.
    :return: {"status": ok|unavailable|error, "image_urls": list|None, "detail": str|None}
      - ok: 게시글을 받음. 최상위 mediaDetails 중 type == "photo" 만 사용 (인용 게시글 quoted_tweet 아래는 보지 않음)
      - unavailable: 삭제·공개 범위 제한 등으로 볼 수 없는 게시글 (TweetTombstone 등)
      - error: 빈 응답, 알 수 없는 형식, ID 불일치, 사진 URL 변환 실패 -> "사진 없음"으로 보면 안 됨
    """
    if not isinstance(body, dict) or not body:
        return {"status": STATUS_ERROR, "image_urls": None, "detail": "빈 응답 또는 형식 오류"}

    typename = body.get("__typename")
    if typename is None:
        return {"status": STATUS_ERROR, "image_urls": None, "detail": "__typename 없음"}
    if typename != "Tweet":
        tombstone = body.get("tombstone") if isinstance(body.get("tombstone"), dict) else {}
        tombstone_text = tombstone.get("text") if isinstance(tombstone.get("text"), dict) else {}
        return {"status": STATUS_UNAVAILABLE, "image_urls": None,
                "detail": f"{typename}: {tombstone_text.get('text')}"}
    if body.get("id_str") != post_id:
        return {"status": STATUS_ERROR, "image_urls": None, "detail": f"ID 불일치 (응답 id_str={body.get('id_str')})"}

    media_details = body.get("mediaDetails") or []
    if not isinstance(media_details, list):
        return {"status": STATUS_ERROR, "image_urls": None, "detail": "mediaDetails 형식 오류"}

    image_urls = []
    for media in media_details:
        if not isinstance(media, dict) or media.get("type") != "photo":
            continue  # video, animated_gif 등은 제외
        image_url = to_scraper_image_url(media.get("media_url_https"))
        if image_url is None:
            # 사진 하나라도 예상 형식이 아니면 일부만 채우지 않고 게시글 전체를 오류로 둔다.
            return {"status": STATUS_ERROR, "image_urls": None,
                    "detail": f"사진 URL 변환 실패: {media.get('media_url_https')}"}
        if image_url not in image_urls:
            image_urls.append(image_url)

    return {"status": STATUS_OK, "image_urls": image_urls, "detail": None}


def describe_embed_shape(body) -> dict:
    """
    pilot 기록용 응답 형태 정보: 최상위 mediaDetails 의 type 목록, quoted_tweet 유무와 그 아래 사진 수, video 유무.
    응답이 dict 가 아니면 None 을 반환합니다.
    """
    if not isinstance(body, dict):
        return None

    def media_types(details):
        if not isinstance(details, list):
            return []
        return [media.get("type") for media in details if isinstance(media, dict)]

    quoted = body.get("quoted_tweet") if isinstance(body.get("quoted_tweet"), dict) else None
    quoted_types = media_types(quoted.get("mediaDetails")) if quoted else []
    return {
        "media_types": media_types(body.get("mediaDetails")),
        "has_quoted": quoted is not None,
        "quoted_photo_count": quoted_types.count("photo"),
        "has_video": "video" in body,
    }


class EmbedClient:
    """
    공개 임베드 응답 조회기. 단일 스레드로 요청 사이에 무작위 대기를 둡니다.
    429·5xx·네트워크 오류는 대기 시간을 늘려 가며 MAX_ATTEMPTS 회까지 시도합니다.
    """

    def __init__(self, session=None, delay_range=DEFAULT_DELAY_RANGE,
                 sleep=time.sleep, monotonic=time.monotonic, uniform=random.uniform):
        if session is None:
            session = requests.Session()
            session.headers.update({"User-Agent": USER_AGENT})
        self.session = session
        self.delay_range = delay_range
        self._sleep = sleep
        self._monotonic = monotonic
        self._uniform = uniform
        self._last_request_at = None
        self.request_count = 0

    def _throttle(self):
        if self._last_request_at is None:
            return
        delay = self._uniform(*self.delay_range)
        remaining = self._last_request_at + delay - self._monotonic()
        if remaining > 0:
            self._sleep(remaining)

    def _get(self, post_id: str):
        self._throttle()
        try:
            return self.session.get(EMBED_URL,
                                    params={"id": post_id, "token": make_embed_token(post_id), "lang": "en"},
                                    timeout=REQUEST_TIMEOUT)
        finally:
            self._last_request_at = self._monotonic()
            self.request_count += 1

    def fetch(self, post_id: str) -> dict:
        """
        게시글 ID 로 임베드 응답을 받아 해석합니다.
        :return: parse_embed_response 결과에 "shape"(describe_embed_shape) 를 더한 dict
        """
        last_detail = None
        for attempt in range(1, MAX_ATTEMPTS + 1):
            try:
                resp = self._get(post_id)
            except requests.RequestException as e:
                last_detail = f"{type(e).__name__}: {e}"
            else:
                if resp.status_code == 404:
                    return {"status": STATUS_UNAVAILABLE, "image_urls": None, "detail": "HTTP 404", "shape": None}
                if resp.status_code == 200:
                    try:
                        body = resp.json()
                    except ValueError:
                        return {"status": STATUS_ERROR, "image_urls": None, "detail": "JSON 이 아닌 응답", "shape": None}
                    return {**parse_embed_response(post_id, body), "shape": describe_embed_shape(body)}
                last_detail = f"HTTP {resp.status_code}"
                if resp.status_code != 429 and resp.status_code < 500:
                    return {"status": STATUS_ERROR, "image_urls": None, "detail": last_detail, "shape": None}

            if attempt < MAX_ATTEMPTS:
                delay = RETRY_BASE_DELAY * (2 ** (attempt - 1))
                logger.warning(f"  - {post_id}: {last_detail}. {delay:.0f}초 후 재시도합니다. ({attempt}/{MAX_ATTEMPTS})")
                self._sleep(delay)

        return {"status": STATUS_ERROR, "image_urls": None,
                "detail": f"{MAX_ATTEMPTS}회 시도 후 실패: {last_detail}", "shape": None}


# ============================================================
# 판단 로직 (순수 함수)
# ============================================================

def parse_ymd(value: str) -> dt.date:
    return dt.datetime.strptime(value, "%Y%m%d").date()


def prev_ymd(ymd: str) -> str:
    """달력상 하루 전 일자 (요약기의 base_ymd - 1 과 같다)"""
    return (parse_ymd(ymd) - dt.timedelta(days=1)).strftime("%Y%m%d")


def select_dates(all_dates, start_ymd: str = None, end_ymd: str = None, today: dt.date = None) -> list:
    """
    처리할 일자를 오래된 순으로 고릅니다.
    - 8자리 일자 형식이 아니거나 자리표시자(20000101)이면 제외
    - UTC 기준 어제·오늘(과 그 이후)은 일일 배치가 쓰는 중일 수 있으므로 제외
    - start_ymd ~ end_ymd (양 끝 포함) 범위만
    """
    if today is None:
        today = dt.datetime.now(dt.timezone.utc).date()
    cutoff = today - dt.timedelta(days=1)

    selected = set()
    for ymd in all_dates:
        if not isinstance(ymd, str) or not YMD_PATTERN.match(ymd) or ymd == PLACEHOLDER_YMD:
            continue
        try:
            date = parse_ymd(ymd)
        except ValueError:
            continue
        if date >= cutoff:
            continue
        if start_ymd and ymd < start_ymd:
            continue
        if end_ymd and ymd > end_ymd:
            continue
        selected.add(ymd)
    return sorted(selected)


def parse_agg_bytes(data: bytes) -> list:
    """누적 파일 내용을 게시글(dict) 목록으로 읽습니다. 형식이 다르면 AggFormatError."""
    try:
        posts = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as e:
        raise AggFormatError(f"JSON 파싱 오류: {e}") from e
    if not isinstance(posts, list) or not all(isinstance(post, dict) for post in posts):
        raise AggFormatError("게시글(dict) 목록 형식이 아님")
    return posts


def serialize_agg(posts: list) -> bytes:
    """기존 요약기와 같은 형식(ensure_ascii=False, indent=4)으로 직렬화합니다."""
    return json.dumps(posts, ensure_ascii=False, indent=4).encode("utf-8")


@dataclass
class Target:
    index: int
    url: str
    post_id: str


@dataclass
class Selection:
    targets: list = field(default_factory=list)
    copies: dict = field(default_factory=dict)   # 게시글 인덱스 -> 전일자 항목에서 복사할 image_urls (사본)
    had_key: int = 0
    prev_day_no_value: int = 0                   # 전일자 중복인데 전일자 항목에 복사할 값이 없어 키 없이 남는 수
    skipped_unavailable: int = 0
    invalid_url: list = field(default_factory=list)

    @property
    def skipped_prev_day(self) -> int:
        """키 없는 게시글 중 전일자 중복이라 조회하지 않은 수 (복사 + 전일자 값 없음)"""
        return len(self.copies) + self.prev_day_no_value

    @property
    def missing_key(self) -> int:
        return len(self.targets) + self.skipped_prev_day + self.skipped_unavailable + len(self.invalid_url)


def index_posts_by_url(posts: list) -> dict:
    """게시글 목록을 url -> 게시글로 정리합니다. url 이 문자열이 아니면 빼고, 같은 url 이 여러 번이면 처음 것을 씁니다."""
    by_url = {}
    for post in posts:
        post_url = post.get("url")
        if isinstance(post_url, str) and post_url:
            by_url.setdefault(post_url, post)
    return by_url


def select_targets(posts: list, prev_posts: dict, known_unavailable_urls: set) -> Selection:
    """
    누적 파일 게시글에서 조회 대상과 전일자 값 복사 대상을 고릅니다. (모듈 설명의 조회 대상 1~4, 전일자 중복)
    키가 있는 게시글 -> had_key, url 에서 ID 를 못 얻음 -> invalid_url,
    전일자(prev_posts: url -> 전일자 게시글)에 같은 url -> 전일자 항목에 값(목록)이 있으면 copies, 없으면 prev_day_no_value,
    보고서에 조회 불가 -> skipped_unavailable, 나머지 -> targets
    """
    selection = Selection()
    for index, post in enumerate(posts):
        if "image_urls" in post:
            selection.had_key += 1
            continue
        post_url = post.get("url")
        post_id = extract_post_id(post_url)
        if post_id is None:
            selection.invalid_url.append(post_url if isinstance(post_url, str) else "")
            continue
        if post_url in prev_posts:
            prev_post = prev_posts[post_url]
            if "image_urls" not in prev_post:
                selection.prev_day_no_value += 1
            elif isinstance(prev_post["image_urls"], list):
                selection.copies[index] = list(prev_post["image_urls"])
            else:
                logger.warning(f"  전일자 항목의 image_urls 가 목록이 아니라 복사하지 않습니다 "
                               f"({type(prev_post['image_urls']).__name__}): {post_url}")
                selection.prev_day_no_value += 1
            continue
        if post_url in known_unavailable_urls:
            selection.skipped_unavailable += 1
            continue
        selection.targets.append(Target(index=index, url=post_url, post_id=post_id))
    return selection


def insert_image_urls(post: dict, image_urls: list) -> dict:
    """
    게시글에 image_urls 를 넣은 새 dict 를 반환합니다. 위치는 text 바로 뒤(새로 수집한 게시글과 같은 키 순서),
    text 가 없으면 맨 뒤입니다. 다른 키의 순서와 값은 그대로입니다.
    """
    if "text" not in post:
        return {**post, "image_urls": list(image_urls)}
    updated = {}
    for key, value in post.items():
        updated[key] = value
        if key == "text":
            updated["image_urls"] = list(image_urls)
    return updated


def apply_image_urls(posts: list, changes: dict) -> list:
    """changes(게시글 인덱스 -> image_urls)를 넣은 새 게시글 목록을 반환합니다. 원본 목록과 게시글은 바꾸지 않습니다."""
    updated = list(posts)
    for index, image_urls in changes.items():
        updated[index] = insert_image_urls(posts[index], image_urls)
    return updated


def check_only_image_urls_added(original: list, updated: list, changed_indices: set):
    """
    updated 에서 이번에 넣은 image_urls(조회로 채운 것과 전일자에서 복사한 것)를 빼면 original 과 완전히 같은지 확인합니다.
    :return: (통과 여부, 실패 사유)
    """
    if len(original) != len(updated):
        return False, f"게시글 수가 다름 ({len(original)} -> {len(updated)})"
    for index, (before, after) in enumerate(zip(original, updated)):
        if index in changed_indices:
            if "image_urls" in before:
                return False, f"{index}번 게시글은 원래 image_urls 가 있음"
            if "image_urls" not in after:
                return False, f"{index}번 게시글에 image_urls 가 없음"
            stripped = {key: value for key, value in after.items() if key != "image_urls"}
            if stripped != before or list(stripped) != list(before):
                return False, f"{index}번 게시글의 다른 내용이 바뀜"
        elif after != before or list(after) != list(before):
            return False, f"{index}번 게시글이 바뀜 (보완 대상이 아님)"
    return True, None


def merge_report(old_report, ymd: str, posts_count: int, selection: Selection, filled: int, copied: int,
                 unavailable: list, errors: list, remaining: int, updated_at: str) -> dict:
    """
    일자별 보고서를 만듭니다. unavailable 은 이전 보고서에 누적하고(url 기준 중복 제거), errors 는 이번 결과로 바꿉니다.
    filled 는 이번 실행에서 조회해 채운 수, copied 는 이번 실행에서 전일자 항목 값을 복사한 수이고, *_total 은 누적입니다.
    skipped_prev_day 는 읽을 때 키가 없던 게시글 중 전일자 중복이라 조회하지 않은 수(복사 + 전일자 값 없음),
    prev_day_no_value 는 그중 전일자 항목에 값이 없어 키 없이 남은 수입니다.
    """
    old_report = old_report if isinstance(old_report, dict) else {}
    merged_unavailable = []
    seen_urls = set()
    for item in list(old_report.get("unavailable") or []) + list(unavailable):
        if not isinstance(item, dict) or item.get("url") in seen_urls:
            continue
        seen_urls.add(item.get("url"))
        merged_unavailable.append(item)

    return {
        "date": ymd,
        "updated_at": updated_at,
        "posts": posts_count,
        "had_key": selection.had_key,
        "skipped_prev_day": selection.skipped_prev_day,
        "copied": copied,
        "copied_total": int(old_report.get("copied_total") or 0) + copied,
        "prev_day_no_value": selection.prev_day_no_value,
        "filled": filled,
        "filled_total": int(old_report.get("filled_total") or 0) + filled,
        "remaining": remaining,
        "unavailable": merged_unavailable,
        "errors": list(errors),
        "invalid_url": list(selection.invalid_url),
    }


def media_key(image_url: str) -> str:
    """사진 URL 에서 형식·크기와 무관한 사진 키를 꺼냅니다. (.../media/AbC?format=jpg -> AbC, .../media/AbC.jpg -> AbC)"""
    name = urlparse(image_url).path.rsplit("/", 1)[-1]
    return name.split(".", 1)[0]


def classify_comparison(expected: list, fetched: list) -> str:
    """
    운영 배치가 저장한 값(expected)과 조회 결과(fetched)를 비교합니다.
    :return: match | format (사진은 같고 URL 문자열만 다름) | order (사진은 같고 순서만 다름)
             | expected_only (정답에만 있음) | fetched_only (조회 결과에만 있음) | both_differ
    """
    if expected == fetched:
        return "match"
    expected_keys = [media_key(url) for url in expected]
    fetched_keys = [media_key(url) for url in fetched]
    if expected_keys == fetched_keys:
        return "format"
    expected_set, fetched_set = set(expected_keys), set(fetched_keys)
    if expected_set == fetched_set:
        return "order"
    if expected_set - fetched_set and not fetched_set - expected_set:
        return "expected_only"
    if fetched_set - expected_set and not expected_set - fetched_set:
        return "fetched_only"
    return "both_differ"


def utc_timestamp() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ============================================================
# GCS 입출력
# ============================================================

@dataclass
class AggFile:
    posts: list
    generation: int


class GcsBackfillStore:
    """누적 파일·보고서·백업의 GCS 입출력"""

    def __init__(self, bucket):
        self.bucket = bucket

    @staticmethod
    def agg_name(ymd: str) -> str:
        return f"{DATA_BASE_PATH}/{ymd}/{AGG_FILE_NAME}"

    @staticmethod
    def backup_name(ymd: str) -> str:
        return f"{BACKUP_BASE_PATH}/{ymd}/{AGG_FILE_NAME}"

    @staticmethod
    def report_name(ymd: str) -> str:
        return f"{STATE_BASE_PATH}/report/{ymd}.json"

    def gs_uri(self, name: str) -> str:
        return f"gs://{self.bucket.name}/{name}"

    def list_agg_dates(self) -> list:
        """누적 파일이 있는 일자 폴더 목록"""
        blobs = self.bucket.list_blobs(prefix=f"{DATA_BASE_PATH}/",
                                       match_glob=f"{DATA_BASE_PATH}/*/{AGG_FILE_NAME}")
        return sorted({blob.name.split("/")[1] for blob in blobs})

    def read_agg(self, ymd: str):
        """
        누적 파일을 generation 과 함께 읽습니다. 파일이 없으면 None, 형식이 다르면 AggFormatError.
        GCS 접근 오류는 그대로 올립니다.
        """
        blob = self.bucket.get_blob(self.agg_name(ymd))
        if blob is None:
            return None
        data = blob.download_as_bytes(if_generation_match=blob.generation)
        return AggFile(posts=parse_agg_bytes(data), generation=blob.generation)

    def read_report(self, ymd: str):
        """일자별 보고서. 없거나 형식이 다르면 None (형식 오류는 경고만 남긴다)"""
        blob = self.bucket.get_blob(self.report_name(ymd))
        if blob is None:
            return None
        try:
            report = json.loads(blob.download_as_bytes().decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as e:
            logger.warning(f"{ymd} 보고서를 읽지 못해 없는 것으로 봅니다: {e}")
            return None
        return report if isinstance(report, dict) else None

    def write_json(self, name: str, obj) -> str:
        blob = self.bucket.blob(name)
        blob.upload_from_string(json.dumps(obj, ensure_ascii=False, indent=4).encode("utf-8"),
                                content_type="application/json")
        return self.gs_uri(name)

    def write_report(self, ymd: str, report: dict) -> str:
        return self.write_json(self.report_name(ymd), report)

    def backup_agg(self, ymd: str, generation: int) -> bool:
        """
        원본 누적 파일을 백업 경로로 서버 측 복사합니다. 백업이 이미 있으면 덮어쓰지 않습니다.
        :return: 이번에 백업을 만들었으면 True, 이미 있었으면 False
        :raise ConcurrentModificationError: 백업이 없는데 원본이 읽은 뒤 바뀐 경우
        """
        source_blob = self.bucket.blob(self.agg_name(ymd))
        try:
            self.bucket.copy_blob(source_blob, self.bucket, new_name=self.backup_name(ymd),
                                  if_generation_match=0, if_source_generation_match=generation)
            return True
        except PreconditionFailed:
            if self.bucket.get_blob(self.backup_name(ymd)) is not None:
                return False
            raise ConcurrentModificationError(f"{ymd} 누적 파일이 읽은 뒤 바뀌었습니다 (백업 단계)")

    def upload_agg(self, ymd: str, content: bytes, generation: int):
        """
        누적 파일을 읽을 때의 generation 조건으로 덮어씁니다.
        :return: 새 generation
        :raise ConcurrentModificationError: 읽은 뒤 다른 실행이 파일을 바꾼 경우
        """
        blob = self.bucket.blob(self.agg_name(ymd))
        try:
            blob.upload_from_string(content, content_type="application/json", if_generation_match=generation)
        except PreconditionFailed:
            raise ConcurrentModificationError(f"{ymd} 누적 파일이 읽은 뒤 바뀌었습니다 (업로드 단계)")
        return blob.generation


def read_prev_day(store, ymd: str, cache: dict = None) -> dict:
    """
    전일자(D-1) 게시글을 url -> 게시글로 돌려줍니다. 전일자 중복 판정과 복사할 값에 씁니다.
    cache 에 D-1 이 있으면 그것을 씁니다. run 은 처리한 일자의 유효 상태(이번 실행의 채움·복사 반영)를 cache 에 넣는다.
    cache 에 없으면 GCS 의 D-1 누적 파일을 읽습니다.
    파일이 없거나 형식이 잘못됐으면 빈 dict(전일자 중복 없음, 요약기와 같은 처리). GCS 접근 오류는 그대로 올린다.
    """
    prev = prev_ymd(ymd)
    if cache is not None and prev in cache:
        return cache[prev]
    try:
        agg = store.read_agg(prev)
    except AggFormatError as e:
        logger.warning(f"전일자 {prev} 누적 파일 형식이 잘못돼 전일자 중복이 없는 것으로 봅니다: {e}")
        agg = None
    prev_posts = index_posts_by_url(agg.posts) if agg else {}
    if cache is not None:
        cache[prev] = prev_posts
    return prev_posts


def remember_day(cache: dict, ymd: str, posts: list):
    """처리한 일자의 게시글(유효 상태)을 다음 일자의 전일자로 쓰도록 남깁니다. 다음 일자에는 이 일자만 필요하므로 나머지는 지운다."""
    cache.clear()
    cache[ymd] = index_posts_by_url(posts)


def save_local_json(name: str, obj, local_dir: str = None) -> str:
    local_dir = local_dir or LOCAL_WORK_DIR
    path = os.path.join(local_dir, name)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=4)
    return path


# ============================================================
# ① inventory
# ============================================================

def run_inventory(store, dates: list, local_dir: str = None, write_gcs: bool = True) -> dict:
    """
    일자별·전체 집계를 냅니다. (조회 없음, GCS 의 현재 상태만 본다)
    - pending 은 보고서에 한 번도 기록되지 않은 조회 대상 수입니다.
    - 전일자 중복(skipped_prev_day)은 전일자 항목에 값이 있어 다음 run 에서 복사될 수(prev_day_copyable)와
      전일자 항목에 값이 없는 수(prev_day_no_value)로 나눕니다. 전일자가 아직 조회되지 않은 경우도 값 없음으로 센다.
    run 이 끝난 뒤에는 pending 과 prev_day_copyable 이 0 이어야 하고,
    키 없음 = 전일자 값 없음 + 보고서의 조회 불가·오류 + url 형식 불량 이 됩니다.
    """
    day_cache = {}
    rows = []
    bad_files = []
    totals = Counter()

    for ymd in dates:
        try:
            agg = store.read_agg(ymd)
        except AggFormatError as e:
            bad_files.append({"date": ymd, "reason": str(e)})
            logger.warning(f"[{ymd}] 누적 파일 형식 오류: {e}")
            continue
        if agg is None:
            continue

        report = store.read_report(ymd) or {}
        known_unavailable = {item.get("url") for item in report.get("unavailable") or [] if isinstance(item, dict)}
        known_errors = {item.get("url") for item in report.get("errors") or [] if isinstance(item, dict)}
        selection = select_targets(agg.posts, read_prev_day(store, ymd, day_cache), known_unavailable)
        remember_day(day_cache, ymd, agg.posts)
        known_error_cnt = sum(1 for target in selection.targets if target.url in known_errors)

        row = {
            "date": ymd,
            "posts": len(agg.posts),
            "had_key": selection.had_key,
            "missing_key": selection.missing_key,
            "skipped_prev_day": selection.skipped_prev_day,
            "prev_day_copyable": len(selection.copies),
            "prev_day_no_value": selection.prev_day_no_value,
            "invalid_url": len(selection.invalid_url),
            "known_unavailable": selection.skipped_unavailable,
            "targets": len(selection.targets),
            "known_errors": known_error_cnt,
            "pending": len(selection.targets) - known_error_cnt,
            "key_ratio": round(selection.had_key / len(agg.posts), 4) if agg.posts else None,
        }
        rows.append(row)
        for key in ("posts", "had_key", "missing_key", "skipped_prev_day", "prev_day_copyable", "prev_day_no_value",
                    "invalid_url", "known_unavailable", "targets", "known_errors", "pending"):
            totals[key] += row[key]
        logger.info(f"[{ymd}] 게시글 {row['posts']}, 키 있음 {row['had_key']}, 키 없음 {row['missing_key']} "
                    f"(전일자 중복 {row['skipped_prev_day']} [복사 가능 {row['prev_day_copyable']}, "
                    f"전일자 값 없음 {row['prev_day_no_value']}], url 불량 {row['invalid_url']}, "
                    f"조회 불가 {row['known_unavailable']}, 조회 대상 {row['targets']} "
                    f"[이전 오류 {row['known_errors']}, 미처리 {row['pending']}])")

    first_key_date = next((row["date"] for row in rows if row["had_key"] > 0), None)
    result = {
        "created_at": utc_timestamp(),
        "date_range": [dates[0], dates[-1]] if dates else None,
        "dates": len(rows),
        "totals": dict(totals),
        "first_date_with_key": first_key_date,
        "bad_files": bad_files,
        "rows": rows,
    }

    logger.info("=" * 50)
    logger.info(f"inventory: 일자 {len(rows)}개, 게시글 {totals['posts']}, 키 있음 {totals['had_key']}, "
                f"키 없음 {totals['missing_key']}")
    logger.info(f"  키 없음 내역: 전일자 중복 {totals['skipped_prev_day']} "
                f"(복사 가능 {totals['prev_day_copyable']}, 전일자 값 없음 {totals['prev_day_no_value']}), "
                f"url 불량 {totals['invalid_url']}, 조회 불가 {totals['known_unavailable']}, 조회 대상 {totals['targets']} "
                f"(이전 오류 {totals['known_errors']}, 미처리 {totals['pending']})")
    logger.info(f"  image_urls 키가 처음 나온 일자: {first_key_date}, 형식 오류 파일: {len(bad_files)}개")
    run_complete = totals["pending"] == 0 and totals["prev_day_copyable"] == 0
    logger.info(f"  run 완료 조건(미처리 0, 복사 가능 0): {'충족' if run_complete else '미충족'}")

    file_name = f"inventory_{dt.datetime.now(dt.timezone.utc).strftime('%Y%m%d_%H%M%S')}.json"
    logger.info(f"  로컬 저장: {save_local_json(file_name, result, local_dir)}")
    if write_gcs:
        logger.info(f"  GCS 저장: {store.write_json(f'{STATE_BASE_PATH}/{file_name}', result)}")
    return result


# ============================================================
# ② pilot
# ============================================================

def collect_pilot_samples(store, dates: list, sample_size: int, rng: random.Random) -> list:
    """
    운영 배치가 이미 image_urls 를 저장한 게시글을 최근 일자부터 모아, 사진 있음·없음을 절반씩 고릅니다.
    한쪽이 모자라면 다른 쪽으로 채웁니다. url 기준으로 중복은 뺍니다.
    """
    half = sample_size // 2
    pool_cap = max(sample_size, 1) * 3
    with_photo, without_photo, seen = [], [], set()

    for ymd in sorted(dates, reverse=True):
        if len(with_photo) >= pool_cap and len(without_photo) >= pool_cap:
            break
        try:
            agg = store.read_agg(ymd)
        except AggFormatError:
            continue
        if agg is None:
            continue
        for post in agg.posts:
            image_urls = post.get("image_urls")
            post_url = post.get("url")
            post_id = extract_post_id(post_url)
            if not isinstance(image_urls, list) or post_id is None or post_url in seen:
                continue
            seen.add(post_url)
            sample = {"date": ymd, "url": post_url, "post_id": post_id, "expected": image_urls}
            (with_photo if image_urls else without_photo).append(sample)

    photo_n = min(half, len(with_photo))
    no_photo_n = min(sample_size - photo_n, len(without_photo))
    photo_n = min(sample_size - no_photo_n, len(with_photo))
    return rng.sample(with_photo, photo_n) + rng.sample(without_photo, no_photo_n)


def run_pilot(store, client, dates: list, sample_size: int = DEFAULT_PILOT_SAMPLE_SIZE,
              local_dir: str = None, write_gcs: bool = True, seed: int = 20261206,
              monotonic=time.monotonic) -> dict:
    """운영 배치가 저장한 image_urls 와 조회 결과를 대조합니다. (누적 파일은 바꾸지 않음)"""
    samples = collect_pilot_samples(store, dates, sample_size, random.Random(seed))
    logger.info(f"pilot 표본 {len(samples)}건 (사진 있음 {sum(1 for s in samples if s['expected'])}건)")

    categories = Counter()
    records = []
    started = monotonic()
    for i, sample in enumerate(samples, start=1):
        result = client.fetch(sample["post_id"])
        if result["status"] == STATUS_OK:
            category = classify_comparison(sample["expected"], result["image_urls"])
        else:
            category = result["status"]
        categories[category] += 1
        shape = result.get("shape") or {}
        record = {**sample, "status": result["status"], "fetched": result["image_urls"],
                  "detail": result["detail"], "category": category, "shape": result.get("shape")}
        records.append(record)
        logger.info(f"[{i}/{len(samples)}] {category} {sample['url']} "
                    f"(정답 {len(sample['expected'])}장, 조회 {len(result['image_urls'] or [])}장"
                    f"{', 인용 게시글' if shape.get('has_quoted') else ''}{', 동영상' if shape.get('has_video') else ''})")
    elapsed = monotonic() - started

    review = [record for record in records
              if record["category"] not in ("match",)
              or (record["shape"] or {}).get("has_quoted") or (record["shape"] or {}).get("has_video")
              or any(t != "photo" for t in (record["shape"] or {}).get("media_types", []))]
    auto_pass = categories["format"] == 0 and categories["order"] == 0
    shape_counts = {
        "quoted": sum(1 for r in records if (r["shape"] or {}).get("has_quoted")),
        "quoted_with_photo": sum(1 for r in records if (r["shape"] or {}).get("quoted_photo_count")),
        "video": sum(1 for r in records if (r["shape"] or {}).get("has_video")),
        "non_photo_media": sum(1 for r in records
                               if any(t != "photo" for t in (r["shape"] or {}).get("media_types", []))),
    }
    result = {
        "created_at": utc_timestamp(),
        "samples": len(samples),
        "categories": dict(categories),
        "auto_pass": auto_pass,
        "shape_counts": shape_counts,
        "seconds_per_post": round(elapsed / len(samples), 3) if samples else None,
        "error_rate": round(categories[STATUS_ERROR] / len(samples), 4) if samples else None,
        "manual_review": review,
        "records": records,
    }

    logger.info("=" * 50)
    logger.info(f"pilot 결과: {dict(categories)}")
    logger.info(f"  응답 형태: 인용 게시글 {shape_counts['quoted']}건(그 아래 사진 있음 {shape_counts['quoted_with_photo']}건), "
                f"동영상 {shape_counts['video']}건, 사진 외 미디어 {shape_counts['non_photo_media']}건")
    logger.info(f"  게시글당 {result['seconds_per_post']}초, 오류율 {result['error_rate']}")
    logger.info(f"  자동 기준(형식·순서 차이 0건): {'통과' if auto_pass else '실패'}, 사람이 확인할 게시글 {len(review)}건")

    file_name = f"pilot_report_{dt.datetime.now(dt.timezone.utc).strftime('%Y%m%d_%H%M%S')}.json"
    logger.info(f"  로컬 저장: {save_local_json(file_name, result, local_dir)}")
    if write_gcs:
        logger.info(f"  GCS 저장: {store.write_json(f'{STATE_BASE_PATH}/{file_name}', result)}")
    return result


# ============================================================
# ③ run
# ============================================================

@dataclass
class RunSummary:
    exit_code: int = 0
    stop_reason: str = None
    dates_processed: int = 0
    fetched: int = 0
    filled: int = 0
    copied: int = 0
    unavailable: int = 0
    errors: int = 0
    uploaded_dates: list = field(default_factory=list)
    conflict_dates: list = field(default_factory=list)
    verify_failed_dates: list = field(default_factory=list)


def run_backfill(store, client, dates: list, execute: bool = False, max_posts: int = None,
                 max_minutes: float = None, stop_requested=lambda: False,
                 monotonic=time.monotonic, local_dir: str = None) -> RunSummary:
    """
    오래된 일자부터 일자 단위로 조회하고, 전일자 중복 게시글에는 전일자 항목의 값을 복사해 반영합니다.
    - execute=False(미리보기)이면 조회까지만 하고 GCS 에 쓰지 않습니다. 일자별 결과는 로컬 preview/ 에 남깁니다.
    - 처리한 일자의 유효 상태(채움·복사 반영)를 다음 일자의 전일자로 씁니다. 미리보기는 반영했다면 됐을 상태,
      --execute 에서 반영에 실패한 일자는 읽은 원본입니다. 그래서 받은 일자를 오래된 순으로 정렬해 처리합니다.
    - 중단 조건(max_posts, max_minutes, 종료 신호)은 각 일자를 시작할 때와 게시글을 조회하기 직전에 확인합니다.
      일자를 시작할 때 걸리면 그 일자부터는 읽지도 쓰지도 않고 끝냅니다(복사만 있는 일자도 마찬가지).
    - 처리 중인 일자에서 중단 조건(연속 오류 포함)에 걸리면 그 일자의 조회분과 복사분까지 반영하고 끝냅니다.
      그 일자의 조회를 하나도 못 했으면 그 일자는 복사분도 반영하지 않습니다.
    - 복사는 조회가 아니므로 max_posts, 연속 오류, 조회 건수(fetched)에 세지 않습니다. 같은 일자 안의 복사분은 한도와 관계없이 반영합니다.
    - 같은 실행 안에서 같은 게시글 ID 는 한 번만 조회합니다.
    """
    # 전일자 값을 이어 복사하므로 결과가 처리 순서에 따라 달라진다. 받은 순서와 관계없이 오래된 일자부터 처리한다.
    dates = sorted(set(dates))
    summary = RunSummary()
    memo = {}
    day_cache = {}
    consecutive_errors = 0
    deadline = monotonic() + max_minutes * 60 if max_minutes else None
    mode = "실행" if execute else "미리보기"
    logger.info(f"run ({mode}): 대상 일자 {len(dates)}개 {dates[0] + '~' + dates[-1] if dates else ''}")

    def should_stop() -> bool:
        """중단 조건(종료 신호, 조회 한도, 시간 한도)을 확인해 걸리면 summary 에 사유를 남깁니다."""
        if stop_requested():
            summary.stop_reason, summary.exit_code = "signal", 1
        elif max_posts is not None and summary.fetched >= max_posts:
            summary.stop_reason = "max_posts"
        elif deadline is not None and monotonic() >= deadline:
            summary.stop_reason = "max_minutes"
        return summary.stop_reason is not None

    for ymd in dates:
        if should_stop():
            # 한도·종료 신호에 걸린 뒤에는 다음 일자를 시작하지 않는다 (복사만 있는 일자도 읽거나 쓰지 않는다)
            logger.info(f"[{ymd}] 중단 조건({summary.stop_reason})에 걸려 이 일자부터 처리하지 않습니다.")
            break
        agg = store.read_agg(ymd)
        if agg is None:
            continue
        prev_posts = read_prev_day(store, ymd, day_cache)
        old_report = store.read_report(ymd)
        known_unavailable = {item.get("url") for item in (old_report or {}).get("unavailable") or []
                             if isinstance(item, dict)}
        selection = select_targets(agg.posts, prev_posts, known_unavailable)
        copies = selection.copies
        summary.dates_processed += 1
        if not selection.targets and not copies:
            logger.info(f"[{ymd}] 조회·복사 대상 없음 (키 있음 {selection.had_key}, "
                        f"전일자 중복 {selection.skipped_prev_day} [전일자 값 없음 {selection.prev_day_no_value}])")
            remember_day(day_cache, ymd, agg.posts)
            continue
        logger.info(f"[{ymd}] 조회 대상 {len(selection.targets)}건, 복사 {len(copies)}건 "
                    f"(게시글 {len(agg.posts)}, 키 있음 {selection.had_key}, "
                    f"전일자 중복 {selection.skipped_prev_day} [전일자 값 없음 {selection.prev_day_no_value}])")

        fills = {}
        unavailable, errors = [], []
        attempted = 0
        for target in selection.targets:
            if target.post_id not in memo:
                if should_stop():
                    break
                memo[target.post_id] = client.fetch(target.post_id)
                summary.fetched += 1
                fetched_now = True
            else:
                fetched_now = False

            result = memo[target.post_id]
            attempted += 1
            if result["status"] == STATUS_OK:
                fills[target.index] = result["image_urls"]
            elif result["status"] == STATUS_UNAVAILABLE:
                unavailable.append({"url": target.url, "reason": result["detail"]})
            else:
                errors.append({"url": target.url, "reason": result["detail"]})

            if fetched_now:
                logger.info(f"  {result['status']} {target.url} 사진 {len(result['image_urls'] or [])}장"
                            f"{' (' + result['detail'] + ')' if result['detail'] else ''}")
                consecutive_errors = consecutive_errors + 1 if result["status"] == STATUS_ERROR else 0
                if consecutive_errors >= MAX_CONSECUTIVE_ERRORS:
                    summary.stop_reason, summary.exit_code = "consecutive_errors", 1
                    logger.error(f"연속 오류 {consecutive_errors}건이라 중단합니다. 차단이나 응답 형식 변경을 확인하세요.")
                    break

        if selection.targets and attempted == 0:
            # 중단 조건에 걸려 이 일자의 조회를 하나도 하지 못했다. 복사분도 반영하지 않고 보고서도 바꾸지 않는다.
            break

        summary.filled += len(fills)
        summary.copied += len(copies)
        summary.unavailable += len(unavailable)
        summary.errors += len(errors)
        remaining_targets = selection.targets[attempted:]
        remaining_urls = {target.url for target in remaining_targets}
        # 이번에 처리하지 못한 대상의 이전 오류 기록은 남긴다 (처리한 대상은 이번 결과로 바꾼다)
        carried_errors = [item for item in (old_report or {}).get("errors") or []
                          if isinstance(item, dict) and item.get("url") in remaining_urls]
        report = merge_report(old_report, ymd, len(agg.posts), selection,
                              len(fills) if execute else 0, len(copies) if execute else 0,
                              unavailable, errors + carried_errors, len(remaining_targets), utc_timestamp())
        logger.info(f"[{ymd}] 채움 {len(fills)}, 복사 {len(copies)}, 전일자 값 없음 {selection.prev_day_no_value}, "
                    f"조회 불가 {len(unavailable)}, 오류 {len(errors)}, 미처리 {len(remaining_targets)}")

        # 조회 대상과 복사 대상은 서로 겹치지 않는다 (select_targets)
        changes = {**fills, **copies}
        updated = apply_image_urls(agg.posts, changes)
        if execute:
            applied = _apply_date(store, ymd, agg, updated, set(changes), report, summary)
            # 반영에 실패했으면 GCS 에 들어간 값이 없으므로 다음 일자는 읽은 원본에서 복사한다
            remember_day(day_cache, ymd, updated if applied else agg.posts)
        else:
            # 미리보기는 쓰지 않지만 다음 일자가 반영했다면 됐을 상태에서 이어 복사하도록 넘긴다
            remember_day(day_cache, ymd, updated)
            preview = {**report, "filled": len(fills), "copied": len(copies),
                       "preview_fills": {agg.posts[index]["url"]: urls for index, urls in fills.items()},
                       "preview_copies": {agg.posts[index]["url"]: urls for index, urls in copies.items()}}
            save_local_json(os.path.join("preview", f"{ymd}.json"), preview, local_dir)

        if summary.stop_reason:
            break

    logger.info("=" * 50)
    logger.info(f"run ({mode}) 종료: 처리 일자 {summary.dates_processed}개, 조회 {summary.fetched}건, "
                f"채움 {summary.filled}, 복사 {summary.copied}, 조회 불가 {summary.unavailable}, 오류 {summary.errors}")
    if execute:
        logger.info(f"  반영한 일자 {len(summary.uploaded_dates)}개")
    if summary.conflict_dates:
        logger.warning(f"  동시 수정으로 건너뛴 일자: {summary.conflict_dates} (다시 실행하면 처리됩니다)")
    if summary.verify_failed_dates:
        logger.error(f"  추가 외 불변 검사에 실패해 올리지 않은 일자: {summary.verify_failed_dates}")
    if summary.stop_reason:
        logger.info(f"  종료 사유: {summary.stop_reason} (종료 코드 {summary.exit_code})")
    return summary


def _apply_date(store, ymd: str, agg: AggFile, updated: list, changed_indices: set, report: dict,
                summary: RunSummary) -> bool:
    """
    한 일자의 채움·복사 결과(updated)를 누적 파일에 반영하고 보고서를 씁니다. (안전장치 1~3, 6)
    :return: 반영했거나 바꿀 게시글이 없었으면 True, 불변 검사 실패·동시 수정으로 올리지 못했으면 False
    """
    if changed_indices:
        content = serialize_agg(updated)

        ok, reason = check_only_image_urls_added(agg.posts, updated, changed_indices)
        if ok and parse_agg_bytes(content) != updated:
            ok, reason = False, "직렬화 결과가 다름"
        if not ok:
            logger.error(f"[{ymd}] 추가 외 불변 검사 실패로 올리지 않습니다: {reason}")
            summary.verify_failed_dates.append(ymd)
            return False

        try:
            if store.backup_agg(ymd, agg.generation):
                logger.info(f"[{ymd}] 원본 백업: {store.gs_uri(store.backup_name(ymd))}")
            store.upload_agg(ymd, content, agg.generation)
        except ConcurrentModificationError as e:
            logger.error(f"[{ymd}] {e}. 이 일자를 건너뜁니다.")
            summary.conflict_dates.append(ymd)
            return False
        summary.uploaded_dates.append(ymd)
        logger.info(f"[{ymd}] 누적 파일 반영: 채움 {report['filled']}, 복사 {report['copied']}")

    store.write_report(ymd, report)
    return True


# ============================================================
# CLI
# ============================================================

def _ymd_arg(value: str) -> str:
    try:
        parse_ymd(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"잘못된 날짜 형식입니다: {value}. yyyymmdd 형식으로 입력해주세요.")
    return value


def _positive_int(value: str) -> int:
    number = int(value)
    if number <= 0:
        raise argparse.ArgumentTypeError("1 이상이어야 합니다.")
    return number


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="과거 트윗 수집 내역 image_urls 보완 배치 (1회성)")
    sub = parser.add_subparsers(dest="command", required=True)

    def add_range(p):
        p.add_argument("--start-ymd", type=_ymd_arg, default=None, help="시작 일자 (yyyymmdd, 포함)")
        p.add_argument("--end-ymd", type=_ymd_arg, default=None, help="끝 일자 (yyyymmdd, 포함)")

    def add_delay(p):
        p.add_argument("--delay-min", type=float, default=DEFAULT_DELAY_RANGE[0], help="요청 간 최소 대기(초)")
        p.add_argument("--delay-max", type=float, default=DEFAULT_DELAY_RANGE[1], help="요청 간 최대 대기(초)")

    p_inventory = sub.add_parser("inventory", help="대상 파악 (읽기 전용, 조회 없음)")
    add_range(p_inventory)

    p_pilot = sub.add_parser("pilot", help="운영 배치가 저장한 image_urls 와 대조해 조회 방식 검증 (읽기 전용)")
    p_pilot.add_argument("--sample-size", type=_positive_int, default=DEFAULT_PILOT_SAMPLE_SIZE, help="표본 수")
    add_delay(p_pilot)

    p_run = sub.add_parser("run", help="오래된 일자부터 조회하고 반영 (--execute 를 줘야 GCS 에 씀)")
    add_range(p_run)
    p_run.add_argument("--max-posts", type=_positive_int, default=None, help="한 번 실행에서 조회할 최대 건수")
    p_run.add_argument("--max-minutes", type=float, default=None, help="한 번 실행의 최대 시간(분)")
    p_run.add_argument("--execute", action="store_true", help="GCS 에 반영 (없으면 미리보기)")
    add_delay(p_run)
    return parser


def create_store():
    from google.cloud import storage
    return GcsBackfillStore(storage.Client().bucket(BUCKET_NAME))


def main(argv=None, store=None, client=None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if getattr(args, "delay_min", 0) > getattr(args, "delay_max", 0) or getattr(args, "delay_min", 0) < 0:
        parser.error("--delay-min 은 0 이상이고 --delay-max 보다 클 수 없습니다.")
    if getattr(args, "start_ymd", None) and getattr(args, "end_ymd", None) and args.start_ymd > args.end_ymd:
        parser.error("--start-ymd 가 --end-ymd 보다 늦습니다.")

    logger.info(f"==== tweet_image_url_backfill {args.command} ====")
    logger.info(f"args => {vars(args)}")

    stop_flag = {"stop": False}

    def handle_signal(signum, _frame):
        logger.warning(f"종료 신호({signal.Signals(signum).name})를 받았습니다. 처리 중인 일자를 반영하고 종료합니다.")
        stop_flag["stop"] = True

    try:
        store = store or create_store()
        if args.command in ("pilot", "run") and client is None:
            client = EmbedClient(delay_range=(args.delay_min, args.delay_max))

        if args.command == "inventory":
            dates = select_dates(store.list_agg_dates(), args.start_ymd, args.end_ymd)
            run_inventory(store, dates)
            return 0

        if args.command == "pilot":
            # 운영 배치가 저장한 최근 값을 정답으로 쓰므로 어제·오늘 일자도 표본에 포함한다 (읽기 전용)
            dates = [ymd for ymd in store.list_agg_dates() if YMD_PATTERN.match(ymd) and ymd != PLACEHOLDER_YMD]
            run_pilot(store, client, dates, sample_size=args.sample_size)
            return 0

        dates = select_dates(store.list_agg_dates(), args.start_ymd, args.end_ymd)
        previous_handlers = {sig: signal.signal(sig, handle_signal) for sig in (signal.SIGINT, signal.SIGTERM)}
        try:
            summary = run_backfill(store, client, dates, execute=args.execute, max_posts=args.max_posts,
                                   max_minutes=args.max_minutes, stop_requested=lambda: stop_flag["stop"])
        finally:
            for sig, handler in previous_handlers.items():
                signal.signal(sig, handler)
        return summary.exit_code

    except Exception:
        logger.error("스크립트 실행 중 처리되지 않은 예외 발생", exc_info=True)
        return 1


if __name__ == "__main__":
    sys.exit(main())
