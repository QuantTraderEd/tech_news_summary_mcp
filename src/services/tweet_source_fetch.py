"""
X 글 원문을 로그인 없이 받아 로컬 파일로 저장하는 명령 (수동 실행)

X 의 자동 번역 때문에 영어 본문으로 저장된 일본어 계정 글을 원문으로 바꾸려고, FxTwitter 공개 API
(https://api.fxtwitter.com/2/status/<글 id>)로 글을 받아 restore-source(tweet_summary_backfill.py)의
입력 폴더 형식({yyyymmdd}/{user}_posts.json, 내용은 {"data": [{url, id, created_at, text, image_urls}]})으로 씁니다.
검토 문서: doc/analysis/REVIEW_TWEET_RECOLLECT_WITHOUT_LOGIN_20261219.md (D.2, D.4, 5절)

명령
  by-url : URL 파일(한 줄에 글 URL 하나)의 글을 한 건씩 받는다 (--execute 를 줘야 요청하고 파일을 쓴다)

X(x.com, twitter.com)에 접속하지 않고, 로그인·쿠키 파일을 쓰지 않으며, GCS 에 쓰지 않습니다.
요청에는 주소의 글 id 와 일반 헤더(User-Agent, Accept, requests 기본 헤더 Accept-Encoding·Connection)만 들어가고
쿠키·인증 정보·쿼리는 넣지 않습니다. 리디렉트는 따라가지 않고(3xx 는 요청 실패), 환경 변수 프록시(HTTPS_PROXY 등)와
~/.netrc 는 쓰지 않습니다. config.json 은 읽지 않습니다.

출력 폴더 (--out-dir)
  {yyyymmdd}/{user}_posts.json : 과거 일자 수집기(tweet_scrapper_history.py)와 같은 형식. 일자는 작성 시각의 UTC 날짜,
                                 user 는 응답의 작성자 계정 이름. 파일이 이미 있으면 url 기준으로 합친다
                                 (같은 url 은 새 값으로 바꾸고 나머지는 그대로, 작성 시각이 늦은 글부터 정렬).
  raw/{글 id}.json             : 받은 응답 원본. 다시 실행하면 이 파일이 있는 글은 요청하지 않고 원본에서 다시 만든다.
  reports/{UTC 시각}_by-url.json : 실행 보고서 (글마다 결과와 합계). 같은 이름이 있으면 덮어쓰지 않고
                                   {UTC 시각}_2_by-url.json, _3_ … 으로 쓴다
  restore-source 는 8자리 일자 이름이 아닌 폴더를 무시하므로 raw/, reports/ 는 읽지 않는다.

받은 글의 검사 (걸리면 _posts.json 에 쓰지 않고 보고서에 남김)
  응답의 글 id = 요청한 id, 작성자 계정 = URL 의 계정(대소문자 무시, 계정 이름 형식이어야 함),
  변환한 본문이 비어 있지 않음, created_timestamp 와 글 id 로 계산한 시각이 1초 넘게 어긋나지 않음, 변환 오류 없음.
  lang 이 ja 가 아닌 글은 쓰되 로그(WARNING)와 보고서에 표시한다.

중단 조건 (자동으로 기다렸다 다시 요청하지 않는다)
  - 요청 실패(HTTP 5xx·429·3xx 리디렉트·그 밖의 예상하지 않은 응답, 시간 초과, 연결 오류, JSON 이 아닌 응답)가
    연속 2번: 종료 코드 1
  - 글 없음(삭제·비공개로 보이는 응답)이 연속 --max-consecutive-not-found 번: 종료 코드 1
  - 요청 수가 --max-requests 에 닿음: 남은 글은 미처리로 남기고 종료 코드 0
  - 종료 신호(SIGINT·SIGTERM): 처리 중이던 글까지 저장하고 종료 코드 1
  중간에 멈춰도 그때까지 받은 글은 원본과 _posts.json 에 남으므로 같은 명령을 다시 실행하면 이어서 받는다.
"""
import os
import re
import sys
import site
import html
import json
import time
import random
import signal
import logging
import argparse
import datetime as dt
from dataclasses import dataclass, field
from urllib.parse import urlparse

import requests

src_path = os.path.dirname(__file__)
pjt_home_path = os.path.join(src_path, os.pardir, os.pardir)
pjt_home_path = os.path.abspath(pjt_home_path)
site.addsitedir(pjt_home_path)

# 아래 두 모듈은 import 할 때 selenium·GCS 모듈을 읽기만 하고 브라우저·쿠키·GCS 에 접근하지 않는다 (2026-12-19 확인)
from src.services.tweet_image_url_backfill import USER_AGENT, to_scraper_image_url
from src.services.tweet_scrapper_history import (USERNAME_PATTERN, PostsFormatError, local_posts_path,
                                                 parse_posts_bytes, write_json_atomic)

# --- 로거 설정 ---
logger = logging.getLogger(__file__)
formatter = logging.Formatter('%(asctime)s [%(levelname)s] %(filename)s %(lineno)d: %(message)s', datefmt='%Y-%m-%d %H:%M:%S')
logger.setLevel(logging.INFO)
stream_log = logging.StreamHandler(sys.stdout)
stream_log.setFormatter(formatter)
logger.addHandler(stream_log)

# --- FxTwitter 조회 설정 ---
FX_STATUS_URL = "https://api.fxtwitter.com/2/status/{post_id}"
REQUEST_TIMEOUT = 15                 # 요청 한 번의 응답 대기 시간(초)
DEFAULT_DELAY_RANGE = (3.0, 5.0)     # 요청 사이 대기 시간(초) 범위 (무작위)
MIN_DELAY_SECONDS = 3.0              # 요청 간 대기의 하한 (검토 문서 5.5: 3초 이상). 옵션으로 이보다 줄일 수 없다
DEFAULT_MAX_REQUESTS = 100           # 한 번 실행의 최대 요청 수
MAX_CONSECUTIVE_FAILURES = 2         # 요청 실패가 이만큼 이어지면 멈춘다 (검토 문서 5.5)
# 글 없음이 이만큼 이어지면 멈춘다. 대상은 로그인 수집기가 최근 저장한 글이라 삭제·비공개가 드물다.
# 한 번은 그 글의 사정일 수 있지만 3번 이어지면 차단이나 응답 형식 변경일 가능성이 크다고 본다.
DEFAULT_MAX_CONSECUTIVE_NOT_FOUND = 3
NOT_FOUND_HTTP_CODES = (401, 404, 410)   # 글 없음으로 보는 HTTP 상태 (401: 비공개, 404·410: 삭제·없음)

# --- 출력 폴더 ---
RAW_DIR_NAME = "raw"
REPORT_DIR_NAME = "reports"

# --- 작성 시각 ---
TWITTER_EPOCH_MS = 1288834974657     # 글 id 의 시각 기준 ((id >> 22) + 이 값 = 작성 시각 밀리초)
MAX_TIME_DIFF_SECONDS = 1            # created_timestamp 와 글 id 로 계산한 시각의 허용 차이(초)

# --- 조회 결과 (FxStatusClient.fetch) ---
FETCH_OK = "ok"                      # 글(status)이 든 응답
FETCH_NOT_FOUND = "not_found"        # 삭제·비공개로 보이는 응답
FETCH_ERROR = "error"                # 그 밖의 실패 (중단 판정에 셈)

# --- 글별 결과 (보고서) ---
RESULT_FETCHED = "fetched"           # 받음 (_posts.json 에 씀)
RESULT_NOT_FOUND = "not_found"       # 없음 (삭제·비공개)
RESULT_ERROR = "error"               # 오류 (요청 실패, 기존 파일 형식 오류 등)
RESULT_CHECK_FAILED = "check_failed"  # 받았지만 검사에 걸림 (쓰지 않음)
RESULT_PENDING = "pending"           # 미처리 (중단·요청 한도)
RESULT_LABELS = {RESULT_FETCHED: "받음", RESULT_NOT_FOUND: "없음", RESULT_ERROR: "오류",
                 RESULT_CHECK_FAILED: "검사에 걸림", RESULT_PENDING: "미처리"}

SOURCE_REQUEST = "request"           # 이번 실행에서 요청해 받음
SOURCE_CACHE = "cache"               # 저장해 둔 원본(raw/)에서 다시 만듦

# --- 검사 사유 ---
REASON_ID_MISMATCH = "id_mismatch"
REASON_AUTHOR_MISMATCH = "author_mismatch"
REASON_EMPTY_TEXT = "empty_text"
REASON_TIME_MISMATCH = "time_mismatch"
REASON_NO_TIMESTAMP = "no_timestamp"
REASON_CONVERSION_ERROR = "conversion_error"

# --- 중단 사유 ---
STOP_CONSECUTIVE_FAILURES = "consecutive_failures"
STOP_CONSECUTIVE_NOT_FOUND = "consecutive_not_found"
STOP_MAX_REQUESTS = "max_requests"
STOP_SIGNAL = "signal"

STATUS_URL_PATTERN = re.compile(
    r"^https?://(?:www\.|mobile\.)?(?:x|twitter)\.com/([^/?#]+)/status/([^/?#]+)/?(?:[?#].*)?$")
POST_ID_PATTERN = re.compile(r"^\d{1,20}$")
PHOTO_URL_PATTERN = re.compile(r"^(https://pbs\.twimg\.com/media/[A-Za-z0-9_-]+\.[A-Za-z0-9]+)(?:\?.*)?$")
TRAILING_TCO_PATTERN = re.compile(r"https?://t\.co/[A-Za-z0-9]+\s*$")
ELLIPSIS = "…"
ZERO_WIDTH_SPACE = "\u200b"


class ConversionError(ValueError):
    """응답을 저장 형식으로 바꾸지 못할 때 (필요한 키가 없거나 형식이 예상과 다름)"""


# ============================================================
# URL 파일
# ============================================================

@dataclass
class Target:
    user: str        # URL 의 계정 이름
    post_id: str
    url: str         # https://x.com/{user}/status/{id} 로 맞춘 URL
    line_no: int = 0


@dataclass
class UrlTargets:
    targets: list = field(default_factory=list)
    invalid: list = field(default_factory=list)   # {"line_no", "line", "reason"}
    duplicates: int = 0                           # 같은 글이 다시 나와 무시한 줄 수


def parse_status_url(value: str) -> tuple:
    """
    글 URL(https://x.com/{user}/status/{id}, twitter.com·www.·mobile. 도 허용)에서 (계정, 글 id) 를 꺼냅니다.
    끝의 / 와 쿼리(?s=20 등)는 허용하고, /photo/1 같은 뒷부분은 받지 않습니다.
    :raise ValueError: 형식이 다를 때
    """
    match = STATUS_URL_PATTERN.match(value.strip()) if isinstance(value, str) else None
    if not match:
        raise ValueError("글 URL 형식이 아님 (https://x.com/<계정>/status/<id>)")
    user, post_id = match.groups()
    if not USERNAME_PATTERN.match(user):
        raise ValueError(f"계정 이름 형식이 아님: {user}")
    if not POST_ID_PATTERN.match(post_id):
        raise ValueError(f"글 id 형식이 아님: {post_id}")
    return user, post_id


def load_url_targets(path: str) -> UrlTargets:
    """
    URL 파일을 읽습니다. 한 줄에 글 URL 하나, 빈 줄과 # 으로 시작하는 줄은 무시합니다.
    같은 글(id)이 같은 계정으로 다시 나오면 한 번만 받고(duplicates), 다른 계정으로 나오면 형식 오류로 봅니다.
    :raise OSError: 파일을 읽지 못할 때
    """
    loaded = UrlTargets()
    seen = {}   # 글 id -> 계정 (소문자)
    with open(path, "r", encoding="utf-8-sig") as f:
        for line_no, raw_line in enumerate(f, start=1):
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            try:
                user, post_id = parse_status_url(line)
            except ValueError as e:
                loaded.invalid.append({"line_no": line_no, "line": line, "reason": str(e)})
                continue
            if post_id in seen:
                if seen[post_id] != user.lower():
                    loaded.invalid.append({"line_no": line_no, "line": line,
                                           "reason": f"같은 글 id 가 다른 계정으로 앞에 나옴 ({post_id})"})
                else:
                    loaded.duplicates += 1
                continue
            seen[post_id] = user.lower()
            loaded.targets.append(Target(user=user, post_id=post_id,
                                         url=f"https://x.com/{user}/status/{post_id}", line_no=line_no))
    return loaded


# ============================================================
# 저장 형식으로 바꾸기 (순수 함수. 검토 문서 D.4)
# ============================================================

def created_at_from_post_id(post_id) -> dt.datetime:
    """글 id 에서 작성 시각(UTC, 밀리초까지)을 계산합니다. ((id >> 22) + 1288834974657 밀리초)"""
    ms = (int(post_id) >> 22) + TWITTER_EPOCH_MS
    return dt.datetime.fromtimestamp(ms / 1000, tz=dt.timezone.utc)


def format_created_at(timestamp) -> str:
    """created_timestamp(초)를 수집기의 created_at 형식(YYYY-MM-DDTHH:MM:SS.000Z)으로 바꿉니다."""
    return dt.datetime.fromtimestamp(int(timestamp), tz=dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def _valid_timestamp(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def has_attached_media(status: dict) -> bool:
    """글에 사진·동영상이 붙어 있는지 (media.all 이 비어 있지 않음. all 이 없으면 photos·videos 로 판정)"""
    media = status.get("media")
    if not isinstance(media, dict):
        return False
    if isinstance(media.get("all"), list):
        return bool(media["all"])
    return bool(media.get("photos") or media.get("videos"))


def _facets(raw_text: dict, facet_type: str) -> list:
    facets = raw_text.get("facets") or []
    if not isinstance(facets, list):
        raise ConversionError("raw_text.facets 가 목록이 아님")
    selected = []
    for facet in facets:
        if not isinstance(facet, dict) or facet.get("type") != facet_type:
            continue
        if not isinstance(facet.get("original"), str) or not facet["original"]:
            raise ConversionError(f"{facet_type} facet 에 original 이 없음")
        if facet_type == "url" and not isinstance(facet.get("display"), str):
            raise ConversionError(f"url facet 에 display 가 없음 ({facet['original']})")
        selected.append(facet)
    return selected


def build_source_text(status: dict) -> str:
    """
    FxTwitter 응답의 status 에서 로그인 수집기가 저장하는 본문을 만듭니다. (검토 문서 D.4 의 7단계)
    status.text 는 링크를 원래 주소로 펼쳐 주므로 쓰지 않고 raw_text 에서 만듭니다.
      1. raw_text.text 에서 시작
      2. 사진·동영상이 없는 글이면 본문 끝의 url facet t.co 를 지움 (로그인 화면에서 카드로 보여 본문에서 빠지는 링크)
      3. 나머지 url facet 의 t.co 를 display 로 바꿈. display 가 … 로 끝나면 … 앞에서 줄을 바꿈
      4. media facet 의 t.co 를 지우고, 끝에 남은 t.co 를 지움
      5. HTML 표기(&amp; 등)를 풂
      6. 폭 없는 공백 U+200B 를 지움 (U+200C, U+2060 은 그대로)
      7. 끝 공백을 지움
    :raise ConversionError: raw_text 나 facet 의 형식이 예상과 다를 때
    """
    raw_text = status.get("raw_text")
    if not isinstance(raw_text, dict) or not isinstance(raw_text.get("text"), str):
        raise ConversionError("raw_text.text 가 없음")
    text = raw_text["text"]
    url_facets = _facets(raw_text, "url")
    media_facets = _facets(raw_text, "media")

    # 2. 사진·동영상이 없는 글의 끝 링크 (끝에 있는 url facet = 마지막 url facet)
    if not has_attached_media(status):
        stripped = text.rstrip()
        for facet in url_facets:
            if stripped.endswith(facet["original"]):
                text = stripped[:-len(facet["original"])]
                url_facets = [other for other in url_facets if other is not facet]
                break

    # 3. 링크를 화면 표시(display)로
    for facet in url_facets:
        display = facet["display"]
        if display.endswith(ELLIPSIS):
            display = display[:-len(ELLIPSIS)] + "\n" + ELLIPSIS
        text = text.replace(facet["original"], display, 1)

    # 4. 미디어 t.co 와 끝에 남은 t.co
    for facet in media_facets:
        text = text.replace(facet["original"], "", 1)
    while True:
        trimmed = TRAILING_TCO_PATTERN.sub("", text.rstrip())
        if trimmed == text.rstrip():
            break
        text = trimmed

    # 5 ~ 7
    text = html.unescape(text)
    text = text.replace(ZERO_WIDTH_SPACE, "")
    return text.rstrip()


def convert_photo_urls(status: dict) -> list:
    """
    글에 붙은 사진(media.photos)의 주소를 수집기 형식으로 바꿉니다. 동영상과 인용한 글(quote)의 사진은 넣지 않습니다.
    https://pbs.twimg.com/media/<키>.<확장자>?name=orig -> https://pbs.twimg.com/media/<키>?format=<확장자>&name=large
    :raise ConversionError: 사진 주소 형식이 예상과 다를 때
    """
    media = status.get("media")
    photos = media.get("photos") if isinstance(media, dict) else None
    if not photos:
        return []
    if not isinstance(photos, list):
        raise ConversionError("media.photos 가 목록이 아님")
    image_urls = []
    for item in photos:
        photo_url = item.get("url") if isinstance(item, dict) else None
        match = PHOTO_URL_PATTERN.match(photo_url) if isinstance(photo_url, str) else None
        image_url = to_scraper_image_url(match.group(1)) if match else None
        if image_url is None:
            raise ConversionError(f"사진 주소 형식이 다름: {photo_url}")
        if image_url not in image_urls:
            image_urls.append(image_url)
    return image_urls


def author_screen_name(status: dict):
    author = status.get("author")
    name = author.get("screen_name") if isinstance(author, dict) else None
    return name if isinstance(name, str) else None


def convert_status(status: dict) -> dict:
    """
    FxTwitter 응답의 status 를 수집기 저장 형식의 글로 바꿉니다. 키 순서는 수집기와 같습니다.
    url 은 응답의 작성자 계정 이름과 글 id 로 만들고, id 는 문자열입니다.
    :raise ConversionError: 필요한 값이 없거나 형식이 다를 때
    """
    post_id = status.get("id")
    if isinstance(post_id, int) and not isinstance(post_id, bool):
        post_id = str(post_id)
    if not isinstance(post_id, str) or not POST_ID_PATTERN.match(post_id):
        raise ConversionError(f"글 id 형식이 다름: {post_id}")
    user = author_screen_name(status)
    if user is None or not USERNAME_PATTERN.match(user):
        raise ConversionError(f"작성자 계정 이름 형식이 다름: {user}")
    timestamp = status.get("created_timestamp")
    if not _valid_timestamp(timestamp):
        raise ConversionError(f"created_timestamp 가 없음: {timestamp}")
    return {
        "url": f"https://x.com/{user}/status/{post_id}",
        "id": post_id,
        "created_at": format_created_at(timestamp),
        "text": build_source_text(status),
        "image_urls": convert_photo_urls(status),
    }


def post_ymd(post: dict) -> str:
    """저장 형식 글의 일자 폴더 이름 (작성 시각의 UTC 날짜, yyyymmdd)"""
    return post["created_at"][:10].replace("-", "")


def evaluate_status(status: dict, target: Target) -> tuple:
    """
    받은 status 를 검사하고 저장 형식으로 바꿉니다.
    :return: (글 또는 None, 걸린 사유 목록). 사유가 하나라도 있으면 글은 None 이다 (쓰지 않음)
    """
    reasons = []
    if str(status.get("id")) != target.post_id:
        reasons.append(REASON_ID_MISMATCH)
    user = author_screen_name(status)
    # lower() 만 비교하면 켈빈 기호(U+212A) 같은 글자가 통과하므로 계정 이름 형식도 확인한다 (파일 경로에 쓰임)
    if user is None or not USERNAME_PATTERN.match(user) or user.lower() != target.user.lower():
        reasons.append(REASON_AUTHOR_MISMATCH)
    timestamp = status.get("created_timestamp")
    if not _valid_timestamp(timestamp):
        reasons.append(REASON_NO_TIMESTAMP)
    elif REASON_ID_MISMATCH not in reasons:
        expected = created_at_from_post_id(target.post_id).timestamp()
        if abs(timestamp - expected) > MAX_TIME_DIFF_SECONDS:
            reasons.append(REASON_TIME_MISMATCH)

    post = None
    if not reasons:
        try:
            post = convert_status(status)
        except ConversionError:
            reasons.append(REASON_CONVERSION_ERROR)
        else:
            if not post["text"]:
                reasons.append(REASON_EMPTY_TEXT)
                post = None
    else:
        # 사유를 모두 보고서에 남기기 위해 변환만 따로 시도한다 (결과는 쓰지 않음)
        try:
            build_source_text(status)
            convert_photo_urls(status)
        except ConversionError:
            reasons.append(REASON_CONVERSION_ERROR)
    return post, reasons


def describe_status(status: dict) -> dict:
    """보고서용 응답 정보 (lang, 긴 글 표시, 답글 여부, 동영상 여부)"""
    media = status.get("media") if isinstance(status.get("media"), dict) else {}
    lang = status.get("lang")
    return {
        "lang": lang,
        "lang_not_ja": lang != "ja",
        "is_note_tweet": status.get("is_note_tweet"),
        "is_reply": bool(status.get("replying_to")),
        "has_video": bool(media.get("videos")),
    }


# ============================================================
# 일자 파일 합치기
# ============================================================

def _sort_key(post: dict) -> tuple:
    created_at = post.get("created_at")
    post_id = post.get("id")
    return (created_at if isinstance(created_at, str) else "",
            int(post_id) if isinstance(post_id, str) and post_id.isdigit() else -1)


def merge_user_posts(existing: list, new_posts: list) -> list:
    """
    일자 파일의 기존 글과 새 글을 url 기준으로 합칩니다. 같은 url 은 새 값으로 바꾸고 나머지 기존 글은 그대로 둡니다.
    정렬은 과거 일자 수집기 결과와 같게 작성 시각이 늦은 글부터(같으면 글 id 가 큰 글부터)입니다.
    인자 목록은 바꾸지 않습니다.
    """
    new_by_url = {}
    for post in new_posts:
        new_by_url[post["url"]] = post
    merged = [post for post in existing if post.get("url") not in new_by_url]
    merged.extend(new_by_url.values())
    return sorted(merged, key=_sort_key, reverse=True)


def write_post(out_dir: str, post: dict) -> str:
    """
    글 하나를 그 일자·계정 파일에 합쳐 씁니다(임시 파일에 쓴 뒤 교체).
    :return: 출력 폴더 기준 상대 경로 ({yyyymmdd}/{user}_posts.json)
    :raise PostsFormatError: 기존 파일의 형식이 잘못됐을 때 (덮어쓰지 않음)
    """
    user = post["url"].split("/")[3]
    ymd = post_ymd(post)
    path = local_posts_path(user, ymd, out_dir)
    existing = []
    if os.path.exists(path):
        with open(path, "rb") as f:
            existing = parse_posts_bytes(f.read())
    write_json_atomic(path, {"data": merge_user_posts(existing, [post])})
    return os.path.relpath(path, out_dir)


def raw_path(out_dir: str, post_id: str) -> str:
    return os.path.join(out_dir, RAW_DIR_NAME, f"{post_id}.json")


def load_raw_status(path: str):
    """저장해 둔 응답 원본에서 status 를 꺼냅니다. 파일이 없거나 형식이 다르면 None (형식 오류는 경고)."""
    if not os.path.exists(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as f:
            raw = json.load(f)
    except (OSError, UnicodeDecodeError, ValueError) as e:
        logger.warning(f"응답 원본을 읽지 못해 다시 받습니다: {path} ({e})")
        return None
    body = raw.get("body") if isinstance(raw, dict) else None
    status = body.get("status") if isinstance(body, dict) else None
    if not isinstance(status, dict):
        logger.warning(f"응답 원본에 status 가 없어 다시 받습니다: {path}")
        return None
    return status


# ============================================================
# FxTwitter 조회
# ============================================================

@dataclass
class FetchResult:
    kind: str                 # FETCH_OK, FETCH_NOT_FOUND, FETCH_ERROR
    http_status: int = None   # 응답이 없으면 None (시간 초과·연결 오류)
    body: dict = None         # FETCH_OK 일 때 응답 JSON
    detail: str = None        # 실패·없음 사유


class FxStatusClient:
    """
    FxTwitter 글 1건 조회기. 단일 스레드로 요청 사이에 무작위 대기(하한 MIN_DELAY_SECONDS)를 둡니다.
    실패해도 다시 요청하지 않습니다(연속 실패를 요청 한도로 단정해 재시도하지 않는다. 중단 판정은 호출하는 쪽).
    요청에는 주소의 글 id 와 일반 헤더(User-Agent, Accept, requests 기본 헤더 Accept-Encoding·Connection)만 들어가고,
    쿠키·인증 정보·쿼리는 넣지 않습니다. 리디렉트는 따라가지 않고(3xx 는 요청 실패),
    직접 만드는 세션은 환경 변수 프록시와 ~/.netrc 를 쓰지 않습니다(trust_env=False).
    """

    def __init__(self, session=None, delay_range=DEFAULT_DELAY_RANGE, timeout=REQUEST_TIMEOUT,
                 sleep=time.sleep, monotonic=time.monotonic, uniform=random.uniform):
        if delay_range[0] < MIN_DELAY_SECONDS or delay_range[0] > delay_range[1]:
            raise ValueError(f"요청 간 대기는 {MIN_DELAY_SECONDS:g}초 이상이고 최소가 최대보다 클 수 없습니다: {delay_range}")
        if session is None:
            session = requests.Session()
            # HTTPS_PROXY 같은 환경 변수 프록시와 ~/.netrc 의 인증 정보가 요청에 실리지 않게 한다
            session.trust_env = False
            session.headers.update({"User-Agent": USER_AGENT, "Accept": "application/json"})
        self.session = session
        self.delay_range = delay_range
        self.timeout = timeout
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

    def fetch(self, post_id: str) -> FetchResult:
        """글 id 로 응답을 받아 분류합니다. (한 번만 요청)"""
        self._throttle()
        try:
            # 리디렉트를 따라가지 않는다 (API 가 x.com 등 다른 주소를 가리켜도 접속하지 않음)
            resp = self.session.get(FX_STATUS_URL.format(post_id=post_id), timeout=self.timeout,
                                    allow_redirects=False)
        except requests.Timeout as e:
            return FetchResult(kind=FETCH_ERROR, detail=f"시간 초과 ({type(e).__name__})")
        except requests.RequestException as e:
            return FetchResult(kind=FETCH_ERROR, detail=f"연결 오류 ({type(e).__name__}: {e})"[:300])
        finally:
            self._last_request_at = self._monotonic()
            self.request_count += 1

        code = resp.status_code
        if 300 <= code < 400:
            return FetchResult(kind=FETCH_ERROR, http_status=code, detail=f"HTTP {code} 리디렉트 (따라가지 않음)")
        if code in NOT_FOUND_HTTP_CODES:
            return FetchResult(kind=FETCH_NOT_FOUND, http_status=code, detail=f"HTTP {code}")
        if code != 200:
            return FetchResult(kind=FETCH_ERROR, http_status=code, detail=f"HTTP {code}")
        try:
            body = resp.json()
        except ValueError:
            return FetchResult(kind=FETCH_ERROR, http_status=code, detail="JSON 이 아닌 응답")
        if not isinstance(body, dict):
            return FetchResult(kind=FETCH_ERROR, http_status=code, detail="JSON 객체가 아닌 응답")
        if isinstance(body.get("status"), dict):
            return FetchResult(kind=FETCH_OK, http_status=code, body=body)
        if body.get("code") in NOT_FOUND_HTTP_CODES:
            return FetchResult(kind=FETCH_NOT_FOUND, http_status=code, detail=f"응답 code {body.get('code')}")
        return FetchResult(kind=FETCH_ERROR, http_status=code, detail=f"status 가 없는 응답 (code={body.get('code')})")


# ============================================================
# by-url
# ============================================================

@dataclass
class RunSummary:
    exit_code: int = 0
    stop_reason: str = None
    report: dict = field(default_factory=dict)
    report_path: str = None


def utc_timestamp() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def utc_now() -> dt.datetime:
    """보고서 파일 이름에 쓰는 현재 시각 (UTC)"""
    return dt.datetime.now(dt.timezone.utc)


def reserve_report_path(out_dir: str, now: dt.datetime) -> str:
    """
    실행 보고서 경로를 정하고 빈 파일을 만들어 자리를 잡아 둡니다(이미 있는 이름은 쓰지 않음).
    이름은 {UTC 시각}_by-url.json 이고, 같은 초에 끝난 실행이 앞 보고서를 덮어쓰지 않게
    같은 이름이 있으면 {UTC 시각}_2_by-url.json, {UTC 시각}_3_by-url.json … 으로 씁니다.
    """
    report_dir = os.path.join(out_dir, REPORT_DIR_NAME)
    os.makedirs(report_dir, exist_ok=True)
    stamp = now.strftime("%Y%m%d_%H%M%S")
    number = 1
    while True:
        file_name = f"{stamp}_by-url.json" if number == 1 else f"{stamp}_{number}_by-url.json"
        path = os.path.join(report_dir, file_name)
        try:
            with open(path, "x", encoding="utf-8"):
                pass
        except FileExistsError:
            number += 1
            continue
        return path


def _item(target: Target, result: str, source: str = None, **extra) -> dict:
    item = {"url": target.url, "post_id": target.post_id, "user": target.user, "line_no": target.line_no,
            "result": result, "source": source}
    item.update(extra)
    return item


def _log_item(index: int, total: int, item: dict):
    label = RESULT_LABELS[item["result"]]
    if item["result"] == RESULT_FETCHED:
        note = "긴 글 표시, " if item.get("is_note_tweet") else ""
        logger.info(f"[{index}/{total}] {label}{' (원본)' if item['source'] == SOURCE_CACHE else ''} {item['url']} "
                    f"(lang={item.get('lang')}, {note}본문 {item.get('text_length')}자, 사진 {item.get('image_count')}장, "
                    f"{item.get('created_at')} -> {item.get('file')})")
        if item.get("lang_not_ja"):
            logger.warning(f"  [주의] lang={item.get('lang')} 인 글입니다. 원문인지 확인하세요: {item['url']}")
    elif item["result"] == RESULT_CHECK_FAILED:
        logger.warning(f"[{index}/{total}] {label} {item['url']} 사유 {item.get('reasons')} (쓰지 않음)")
    elif item["result"] in (RESULT_NOT_FOUND, RESULT_ERROR):
        logger.warning(f"[{index}/{total}] {label} {item['url']} ({item.get('detail')})")


def _process_status(out_dir: str, target: Target, status: dict, source: str, http_status) -> dict:
    """받은 status 를 검사·변환해 일자 파일에 쓰고 보고서 항목을 돌려줍니다."""
    info = describe_status(status)
    post, reasons = evaluate_status(status, target)
    preview_text = None
    try:
        preview_text = build_source_text(status)
    except ConversionError:
        pass
    common = {**info, "http_status": http_status,
              "text_length": len(post["text"]) if post else (len(preview_text) if preview_text is not None else None),
              "created_at": post["created_at"] if post else None,
              "image_count": len(post["image_urls"]) if post else None}
    if reasons:
        return _item(target, RESULT_CHECK_FAILED, source, reasons=reasons, **common)
    try:
        relative = write_post(out_dir, post)
    except (OSError, PostsFormatError) as e:
        return _item(target, RESULT_ERROR, source, reasons=[], detail=f"일자 파일을 쓰지 못함: {e}", **common)
    user_case_differs = post["url"].split("/")[3] != target.user
    if user_case_differs:
        logger.warning(f"  URL 파일의 계정 표기({target.user})와 응답의 표기({post['url'].split('/')[3]})가 다릅니다. "
                       f"응답의 표기로 저장합니다.")
    return _item(target, RESULT_FETCHED, source, reasons=[], file=relative,
                 user_case_differs=user_case_differs, **common)


def _totals(items: list, requests_made: int) -> dict:
    totals = {"targets": len(items), "requests": requests_made}
    for result in RESULT_LABELS:
        totals[result] = sum(1 for item in items if item["result"] == result)
    totals["cached"] = sum(1 for item in items if item.get("source") == SOURCE_CACHE)
    totals["lang_not_ja"] = sum(1 for item in items if item["result"] == RESULT_FETCHED and item.get("lang_not_ja"))
    return totals


def preview_by_url(targets: list, out_dir: str, refetch: bool = False,
                   max_requests: int = DEFAULT_MAX_REQUESTS) -> RunSummary:
    """미리보기: 요청하지 않고 파일도 쓰지 않습니다. 원본이 이미 있는 글과 받을 글을 셉니다."""
    cached = [t for t in targets if not refetch and os.path.exists(raw_path(out_dir, t.post_id))]
    to_fetch = [t for t in targets if t not in cached]
    will_request = min(len(to_fetch), max_requests)
    report = {
        "mode": "preview",
        "totals": {"targets": len(targets), "cached": len(cached), "to_fetch": len(to_fetch),
                   "will_request": will_request, "over_limit": len(to_fetch) - will_request},
        "cached": [t.url for t in cached],
        "to_fetch": [t.url for t in to_fetch],
    }
    logger.info(f"by-url (미리보기): 대상 {len(targets)}건, 이미 받은 글(원본 있음) {len(cached)}건, 받을 글 {len(to_fetch)}건")
    for t in cached:
        logger.info(f"  원본 있음(요청 안 함) {t.url}")
    for t in to_fetch[:will_request]:
        logger.info(f"  받을 글 {t.url}")
    if len(to_fetch) > will_request:
        logger.info(f"  요청 한도(--max-requests {max_requests})를 넘는 {len(to_fetch) - will_request}건은 이번 실행에서 받지 않습니다.")
    logger.info(f"  --execute 로 실행하면 요청 {will_request}회 (간격 {DEFAULT_DELAY_RANGE[0]:g}~{DEFAULT_DELAY_RANGE[1]:g}초 기준 "
                f"약 {will_request * sum(DEFAULT_DELAY_RANGE) / 2 / 60:.1f}분)")
    return RunSummary(exit_code=0, report=report)


def run_by_url(targets: list, out_dir: str, client, execute: bool = False, refetch: bool = False,
               max_requests: int = DEFAULT_MAX_REQUESTS,
               max_consecutive_not_found: int = DEFAULT_MAX_CONSECUTIVE_NOT_FOUND,
               stop_requested=lambda: False, args: dict = None) -> RunSummary:
    """
    URL 목록의 글을 순서대로 받아 일자 파일에 씁니다. (execute=False 이면 preview_by_url)
    - 원본(raw/{id}.json)이 있으면 요청하지 않고 원본에서 다시 만듭니다(refetch=True 이면 다시 요청).
    - 받은 응답은 검사·변환하기 전에 원본으로 저장합니다. 글 없음·요청 실패는 원본을 남기지 않습니다(다시 실행하면 다시 요청).
    - 중단 조건에 걸리면 그 자리에서 멈추고 남은 글은 미처리로 남깁니다. 보고서는 멈춰도 씁니다.
    - 종료 코드: 요청 실패·글 없음 연속·종료 신호로 멈췄거나 오류·검사에 걸린 글이 있으면 1, 아니면 0
      (글 없음, lang 이 ja 가 아닌 글, 요청 한도에 닿은 것은 종료 코드에 반영하지 않음)
    """
    if not execute:
        return preview_by_url(targets, out_dir, refetch=refetch, max_requests=max_requests)

    summary = RunSummary()
    started_at = utc_timestamp()
    items = []
    requests_made = 0
    consecutive_failures = 0
    consecutive_not_found = 0
    total = len(targets)
    logger.info(f"by-url (실행): 대상 {total}건, 출력 폴더 {out_dir}")

    try:
        for index, target in enumerate(targets, start=1):
            if stop_requested():
                summary.stop_reason = STOP_SIGNAL
                break

            status = None if refetch else load_raw_status(raw_path(out_dir, target.post_id))
            if status is not None:
                item = _process_status(out_dir, target, status, SOURCE_CACHE, None)
                items.append(item)
                _log_item(index, total, item)
                continue

            if requests_made >= max_requests:
                summary.stop_reason = STOP_MAX_REQUESTS
                break

            result = client.fetch(target.post_id)
            requests_made += 1
            if result.kind == FETCH_OK:
                consecutive_failures = consecutive_not_found = 0
                write_json_atomic(raw_path(out_dir, target.post_id),
                                  {"post_id": target.post_id, "url": target.url, "fetched_at": utc_timestamp(),
                                   "http_status": result.http_status, "body": result.body})
                item = _process_status(out_dir, target, result.body["status"], SOURCE_REQUEST, result.http_status)
            elif result.kind == FETCH_NOT_FOUND:
                consecutive_failures = 0
                consecutive_not_found += 1
                item = _item(target, RESULT_NOT_FOUND, SOURCE_REQUEST, http_status=result.http_status,
                             detail=result.detail, reasons=[])
            else:
                consecutive_failures += 1
                item = _item(target, RESULT_ERROR, SOURCE_REQUEST, http_status=result.http_status,
                             detail=result.detail, reasons=[])
            items.append(item)
            _log_item(index, total, item)

            if consecutive_failures >= MAX_CONSECUTIVE_FAILURES:
                summary.stop_reason = STOP_CONSECUTIVE_FAILURES
                logger.error(f"요청 실패가 {consecutive_failures}번 이어져 멈춥니다. 다시 요청하지 않습니다. "
                             f"서비스 상태를 확인한 뒤 같은 명령으로 이어서 받으세요.")
                break
            if consecutive_not_found >= max_consecutive_not_found:
                summary.stop_reason = STOP_CONSECUTIVE_NOT_FOUND
                logger.error(f"글 없음이 {consecutive_not_found}번 이어져 멈춥니다. 차단이나 응답 형식 변경일 수 있습니다.")
                break
    finally:
        done = {item["post_id"] for item in items}
        for target in targets:
            if target.post_id not in done:
                items.append(_item(target, RESULT_PENDING, None, detail=summary.stop_reason))
        totals = _totals(items, requests_made)
        stopped_badly = summary.stop_reason in (STOP_CONSECUTIVE_FAILURES, STOP_CONSECUTIVE_NOT_FOUND, STOP_SIGNAL)
        summary.exit_code = 1 if stopped_badly or totals[RESULT_ERROR] or totals[RESULT_CHECK_FAILED] else 0
        summary.report = {
            "mode": "execute",
            "started_at": started_at,
            "finished_at": utc_timestamp(),
            "args": args or {},
            "out_dir": out_dir,
            "stop_reason": summary.stop_reason,
            "exit_code": summary.exit_code,
            "totals": totals,
            "posts": items,
        }
        # 빈 파일로 자리를 잡은 뒤 임시 파일 교체로 내용을 쓴다 (같은 초의 다른 실행 보고서를 덮어쓰지 않음)
        summary.report_path = reserve_report_path(out_dir, utc_now())
        write_json_atomic(summary.report_path, summary.report)

        logger.info("=" * 50)
        logger.info(f"by-url (실행) 종료: 대상 {totals['targets']}건, 요청 {requests_made}회, "
                    f"받음 {totals[RESULT_FETCHED]}(원본에서 {totals['cached']}), 없음 {totals[RESULT_NOT_FOUND]}, "
                    f"오류 {totals[RESULT_ERROR]}, 검사에 걸림 {totals[RESULT_CHECK_FAILED]}, 미처리 {totals[RESULT_PENDING]}")
        if totals["lang_not_ja"]:
            logger.warning(f"  lang 이 ja 가 아닌 글 {totals['lang_not_ja']}건: "
                           f"{[item['url'] for item in items if item['result'] == RESULT_FETCHED and item.get('lang_not_ja')]}")
        if summary.stop_reason:
            logger.info(f"  종료 사유: {summary.stop_reason}")
        logger.info(f"  실행 보고서: {summary.report_path} (종료 코드 {summary.exit_code})")
    return summary


# ============================================================
# CLI
# ============================================================

def _positive_int(value: str) -> int:
    number = int(value)
    if number <= 0:
        raise argparse.ArgumentTypeError("1 이상이어야 합니다.")
    return number


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="X 글 원문을 로그인 없이 받아 로컬 파일로 저장 (FxTwitter 공개 API)")
    sub = parser.add_subparsers(dest="command", required=True)

    p_url = sub.add_parser("by-url", help="URL 파일의 글을 한 건씩 받기 (--execute 를 줘야 요청하고 씀)")
    p_url.add_argument("--urls-file", required=True, help="한 줄에 글 URL 하나 (빈 줄과 # 주석 무시)")
    p_url.add_argument("--out-dir", required=True, help="출력 폴더 ({yyyymmdd}/{user}_posts.json, raw/, reports/)")
    p_url.add_argument("--execute", action="store_true", help="요청하고 파일을 씀 (없으면 미리보기)")
    p_url.add_argument("--refetch", action="store_true", help="원본(raw/)이 있는 글도 다시 요청")
    p_url.add_argument("--max-requests", type=_positive_int, default=DEFAULT_MAX_REQUESTS,
                       help=f"한 번 실행의 최대 요청 수 (기본 {DEFAULT_MAX_REQUESTS})")
    p_url.add_argument("--max-consecutive-not-found", type=_positive_int, default=DEFAULT_MAX_CONSECUTIVE_NOT_FOUND,
                       help=f"글 없음이 이만큼 이어지면 멈춤 (기본 {DEFAULT_MAX_CONSECUTIVE_NOT_FOUND})")
    p_url.add_argument("--delay-min", type=float, default=DEFAULT_DELAY_RANGE[0],
                       help=f"요청 간 최소 대기(초, {MIN_DELAY_SECONDS:g} 이상, 기본 {DEFAULT_DELAY_RANGE[0]:g})")
    p_url.add_argument("--delay-max", type=float, default=DEFAULT_DELAY_RANGE[1],
                       help=f"요청 간 최대 대기(초, 기본 {DEFAULT_DELAY_RANGE[1]:g})")
    p_url.add_argument("--timeout", type=float, default=REQUEST_TIMEOUT,
                       help=f"요청 한 번의 응답 대기 시간(초, 기본 {REQUEST_TIMEOUT})")
    return parser


def main(argv=None, client=None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.delay_min < MIN_DELAY_SECONDS or args.delay_min > args.delay_max:
        parser.error(f"--delay-min 은 {MIN_DELAY_SECONDS:g} 이상이고 --delay-max 보다 클 수 없습니다.")
    if args.timeout <= 0:
        parser.error("--timeout 은 0 보다 커야 합니다.")

    logger.info(f"==== tweet_source_fetch {args.command} ====")
    logger.info(f"args => {vars(args)}")

    try:
        loaded = load_url_targets(args.urls_file)
    except (OSError, UnicodeDecodeError) as e:
        parser.error(f"URL 파일을 읽지 못했습니다: {args.urls_file} ({e})")
    if loaded.invalid:
        for item in loaded.invalid:
            logger.error(f"  형식이 잘못된 줄 {item['line_no']}: {item['line']} ({item['reason']})")
        parser.error(f"URL 파일에 형식이 잘못된 줄이 {len(loaded.invalid)}개 있습니다. 고친 뒤 다시 실행하세요.")
    if not loaded.targets:
        parser.error("URL 파일에 글 URL 이 없습니다.")
    logger.info(f"URL 파일: 대상 {len(loaded.targets)}건 (같은 글이라 무시한 줄 {loaded.duplicates}개)")

    out_dir = os.path.abspath(args.out_dir)
    if not args.execute:
        preview_by_url(loaded.targets, out_dir, refetch=args.refetch, max_requests=args.max_requests)
        return 0

    stop_flag = {"stop": False}

    def handle_signal(signum, _frame):
        logger.warning(f"종료 신호({signal.Signals(signum).name})를 받았습니다. 처리 중인 글까지 저장하고 종료합니다.")
        stop_flag["stop"] = True

    try:
        if client is None:
            client = FxStatusClient(delay_range=(args.delay_min, args.delay_max), timeout=args.timeout)
        previous_handlers = {sig: signal.signal(sig, handle_signal) for sig in (signal.SIGINT, signal.SIGTERM)}
        try:
            summary = run_by_url(loaded.targets, out_dir, client, execute=True, refetch=args.refetch,
                                 max_requests=args.max_requests,
                                 max_consecutive_not_found=args.max_consecutive_not_found,
                                 stop_requested=lambda: stop_flag["stop"], args=vars(args))
        finally:
            for sig, handler in previous_handlers.items():
                signal.signal(sig, handler)
        return summary.exit_code
    except Exception:
        logger.error("스크립트 실행 중 처리되지 않은 예외 발생", exc_info=True)
        return 1


if __name__ == "__main__":
    sys.exit(main())
