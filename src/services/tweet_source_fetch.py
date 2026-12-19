"""
X 글 원문을 로그인 없이 받아 로컬 파일로 저장하는 명령 (수동 실행)

X 의 자동 번역 때문에 영어 본문으로 저장된 일본어 계정 글을 원문으로 바꾸려고, FxTwitter 공개 API
(https://api.fxtwitter.com/2/status/<글 id>)로 글을 받아 restore-source(tweet_summary_backfill.py)의
입력 폴더 형식({yyyymmdd}/{user}_posts.json, 내용은 {"data": [{url, id, created_at, text, image_urls}]})으로 씁니다.
검토 문서: doc/analysis/REVIEW_TWEET_RECOLLECT_WITHOUT_LOGIN_20261219.md (D.2, D.4, 5절)
개발 계획서(by-profile): doc/plans/DEV_PLAN_TWEET_NOLOGIN_COLLECT_20261219.md (3.1절)

명령
  by-url     : URL 파일(한 줄에 글 URL 하나)의 글을 한 건씩 받는다 (--execute 를 줘야 요청하고 파일을 쓴다)
  by-profile : 계정 글 목록(https://api.fxtwitter.com/2/profile/<계정>/statuses)을 cursor 로 넘겨 가며
               지정 기간(UTC)의 본인 글을 by-url 과 같은 형식으로 받고, 빠짐없이 받은 날만
               과거 일자 수집기 상태 파일 형식(state/{user}.json)에 적는다 (--execute 를 줘야 요청하고 파일을 쓴다)
  verify-screen : 표본 URL(최대 10건)을 로그인하지 않은 headless Chrome(표본마다 새 임시 프로필)으로 X 글 화면에서 열어
                  by-url·by-profile 이 저장한 본문·사진과 대조한다 (--execute 를 줘야 화면을 연다). 수집 경로가 아니라
                  FxTwitter 본문을 확인하는 표본 대조 전용이다. 화면 읽기·브라우저·대조는 tweet_screen_verify.py 에 있고,
                  이 명령을 실행할 때만 import 한다 (by-url·by-profile 은 그 모듈과 브라우저를 읽지 않는다)

by-url·by-profile 은 X(x.com, twitter.com)에 접속하지 않습니다. 세 명령 모두 로그인·쿠키 파일을 쓰지 않으며, GCS 에 쓰지 않습니다.
요청에는 주소(글 id 또는 계정 이름)와 일반 헤더(User-Agent, Accept, requests 기본 헤더 Accept-Encoding·Connection)만
들어가고, 쿠키·인증 정보는 넣지 않습니다. 쿼리는 목록 요청(by-profile)의 with_replies·cursor 만 넣습니다.
리디렉트는 따라가지 않고(3xx 는 요청 실패), 환경 변수 프록시(HTTPS_PROXY 등)와 ~/.netrc 는 쓰지 않습니다.
config.json 은 읽지 않습니다.

출력 폴더 (by-url --out-dir)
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

by-profile 출력 폴더 (--out-dir. 계정·용도마다 새 폴더를 권한다)
  {yyyymmdd}/{user}_posts.json       : by-url 과 같은 형식. 파일 이름의 계정은 --user 표기, 글의 url 은 응답의 표기
  state/{user}.json                  : 과거 일자 수집기 상태 파일 형식. 다 받은 날만 ok·empty, gcs none,
                                       include_replies, source fx_profile 로 적는다
  profile/{user}/meta.json           : {"user", "include_replies", "created_at", "chain_started_at", "restarts"}
                                       쪽 파일은 있는데 meta.json 이 없으면 답글 설정을 확인할 수 없어 요청하지 않고
                                       종료 코드 1 (--restart 로도 지나가지 못함. 다른 --out-dir 을 쓴다)
  profile/{user}/pages/p0001.json …  : 받은 쪽 응답 원본. 다시 실행하면 저장한 쪽은 요청하지 않고 마지막 쪽의 cursor 부터 받는다
  profile/{user}/archived/{UTC 시각}/ : --restart 로 옮긴 이전 쪽
  reports/{UTC 시각}_by-profile.json : 실행 보고서 (본문은 넣지 않음)

by-profile 다 받은 날 (완료 경계)
  목록은 "대화 묶음의 가장 늦은 글" 기준 최신순이고 cursor 는 그 정렬 위치를 가리키므로, 아직 받지 않은 쪽의 글은
  이미 받은 각 쪽의 (리포스트가 아닌 글 중) 가장 늦은 시각보다 이르다. 그 최솟값(완료 경계)보다 일자 시작(00:00Z)이
  늦고, 1쪽을 받은 시각 전에 끝난 날이며, 검사에 걸린 글이 없는 날만 다 받은 날로 본다.
  목록이 끝나도(cursor 없음) 경계 아래를 다 받았다고 보지 않는다.
  작성 시각은 created_timestamp 와 글 id 로 계산한 시각을 서로 대조한다. 어긋나면 그 글을 검사에 걸린 글(time_mismatch)로 남기고
  관련된 날을 막으며, 완료 경계는 둘 중 늦은 시각으로 계산한다(어긋난 작은 값이 경계를 낮추지 못한다).

by-profile 중단 조건 (자동으로 기다렸다 다시 요청하지 않는다. 같은 cursor 를 다시 요청하지 않는다)
  - 시작일까지 받음(reached_start), 목록 끝(end_of_list), 요청 한도(max_requests): 종료 코드 0
  - 요청 실패(request_failed), 계정 없음(account_not_found), 빈 쪽 연속 2번(consecutive_empty),
    cursor 되풀이(cursor_repeat), 정렬 가정 깨짐(order_violation), 종료 신호(signal): 종료 코드 1
  검사에 걸린 글·같은 글 내용 다름·작성 시각을 알 수 없는 글·글 처리 중 예외가 난 글·일자 파일 오류가 있어도 종료 코드 1
  목록 응답의 글 id 가 숫자 형식이 아닌 본인 글(기간 안)은 검사에 걸린 글(사유 invalid_id, url 없음)로 남기고 그 날을 막는다
  created_timestamp 가 시각으로 바꿀 수 없을 만큼 크면(밀리초 등) 글 id 기준 시각을 쓰고 그 글은 time_mismatch 로 막는다.
  created_timestamp 를 쓸 수 있는데 글 id 시각과 1초 넘게 어긋난 글: 두 시각 모두 기간 밖이면 기간 밖, 하나라도 기간 안이면
  검사에 걸린 글(time_mismatch)로 남기고 기간 안에 드는 시각의 날을 모두 막는다
  글 하나를 처리하다 예상하지 못한 예외가 나면(안전망) 그 글만 작성 시각을 알 수 없는 글처럼 다루고(다 받은 날 없음, 종료 코드 1)
  예외 이름·메시지 앞부분·건수를 보고서(processing_errors)와 WARNING 로그에 남긴다. 다른 글은 계속 처리한다

verify-screen (개발 계획서 3.3절. --source-dir 는 by-url·by-profile 출력 폴더)
  표본 읽기: 글 id 로 계산한 UTC 날짜 폴더의 {user}_posts.json(계정 대소문자 무시)에서 저장 글을 찾고,
             raw/{글 id}.json 또는 profile/*/pages/*.json 의 replying_to 로 답글 여부를 안다(원본이 없으면 모름)
  저장 글이 없으면 not_in_source, 답글이면 skipped_reply 로 화면을 열지 않는다
  쓰는 파일: reports/{UTC 시각}_verify-screen.json (본문은 넣지 않음), --save-html 이면 screens/{글 id}.html
  제한(옵션으로 풀 수 없음): 표본 10건 이하, 화면 사이 20초 이상(--delay-min·--delay-max 는 유한한 수이고 최대 3600초 이하,
             어기면 미리보기에서도 인자 오류), 일일 배치 시간대(KST 00:40·07:40·11:40·13:40·18:00·19:40·21:40 의
             5분 전 ~ 20분 뒤)에는 화면을 열지 않고 멈춤(batch_window)
  중단(자동으로 다시 시도하지 않음): 로그인 화면(login_wall)·캡차(captcha)·본문 없음(no_body)·다른 글 화면(wrong_page)·
             번역 표시 화면(translated)·브라우저 오류(browser_error)·배치 시간대·종료 신호. 남은 표본은 열지 않는다
  종료 코드: 대조한 표본이 모두 같으면 0, 다름·중단·미처리·not_in_source 가 있으면 1 (skipped_reply 는 반영 안 함), 미리보기는 0
"""
import os
import re
import sys
import copy
import math
import site
import html
import json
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

src_path = os.path.dirname(__file__)
pjt_home_path = os.path.join(src_path, os.pardir, os.pardir)
pjt_home_path = os.path.abspath(pjt_home_path)
site.addsitedir(pjt_home_path)

# 아래 두 모듈은 import 할 때 selenium·GCS 모듈을 읽기만 하고 브라우저·쿠키·GCS 에 접근하지 않는다 (2026-12-19 확인)
from src.services.tweet_image_url_backfill import USER_AGENT, to_scraper_image_url
from src.services import tweet_scrapper_history as tsh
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
FX_PROFILE_URL = "https://api.fxtwitter.com/2/profile/{handle}/statuses"
PROFILE_QUERY_WITH_REPLIES = {"with_replies": "1"}   # 없으면 HTTP 500 (검토 문서 D.3)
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
PROFILE_DIR_NAME = "profile"             # by-profile: profile/{user}/
PAGES_DIR_NAME = "pages"                 # by-profile: profile/{user}/pages/p0001.json …
ARCHIVED_DIR_NAME = "archived"           # by-profile: profile/{user}/archived/{UTC 시각}/ (--restart)
PROFILE_META_FILE_NAME = "meta.json"     # by-profile: profile/{user}/meta.json
PAGE_FILE_PATTERN = re.compile(r"^p(\d+)\.json$")
STATE_SOURCE_FX_PROFILE = "fx_profile"   # by-profile 이 쓴 상태 항목의 source 값

# --- 작성 시각 ---
TWITTER_EPOCH_MS = 1288834974657     # 글 id 의 시각 기준 ((id >> 22) + 이 값 = 작성 시각 밀리초)
MAX_TIME_DIFF_SECONDS = 1            # created_timestamp 와 글 id 로 계산한 시각의 허용 차이(초)
MAX_TIMESTAMP_SECONDS = 253402300799  # 9999-12-31T23:59:59Z 의 epoch 초. 이보다 큰 created_timestamp 는 datetime 으로 바꿀 수 없다 (by-profile)
PROCESSING_ERROR_MESSAGE_LIMIT = 100  # by-profile 안전망: 보고서·로그에 남기는 예외 메시지 앞부분의 글자 수
PROCESSING_ERROR_SAMPLE_IDS = 3       # by-profile 안전망: 예외별로 남기는 글 id 표본 수

# --- 조회 결과 (FxStatusClient.fetch, FxProfileClient.fetch_page) ---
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
REASON_INVALID_ID = "invalid_id"      # by-profile 전용: 목록 응답의 글 id 가 숫자 형식이 아님 (url 을 만들 수 없음)

# --- 중단 사유 ---
STOP_CONSECUTIVE_FAILURES = "consecutive_failures"
STOP_CONSECUTIVE_NOT_FOUND = "consecutive_not_found"
STOP_MAX_REQUESTS = "max_requests"           # by-profile 도 씀 (종료 코드 0)
STOP_SIGNAL = "signal"                       # by-profile 도 씀 (종료 코드 1)

# --- by-profile 중단 사유 (주석은 종료 코드) ---
STOP_REACHED_START = "reached_start"         # 0
STOP_END_OF_LIST = "end_of_list"             # 0 (경계 아래는 받지 못함으로 남김)
STOP_REQUEST_FAILED = "request_failed"       # 1
STOP_ACCOUNT_NOT_FOUND = "account_not_found" # 1
STOP_CONSECUTIVE_EMPTY = "consecutive_empty" # 1
STOP_CURSOR_REPEAT = "cursor_repeat"         # 1
STOP_ORDER_VIOLATION = "order_violation"     # 1
PROFILE_BAD_STOPS = (STOP_REQUEST_FAILED, STOP_ACCOUNT_NOT_FOUND, STOP_CONSECUTIVE_EMPTY, STOP_CURSOR_REPEAT,
                     STOP_ORDER_VIOLATION, STOP_SIGNAL)
MAX_CONSECUTIVE_EMPTY_PAGES = 2              # 빈 쪽(results 가 빈 목록)이 이만큼 이어지면 멈춘다

# --- by-profile 글 고르기 (classify_status) ---
KIND_OWN, KIND_REPLY, KIND_REPOST, KIND_OTHER_AUTHOR = "own", "reply", "repost", "other_author"
# PostSelection.counts 의 키. own 은 2~4단계(리포스트·작성자·답글)를 지난 글, 그 뒤의 키는 각 단계에서 뺀 글 수다.
# statuses = duplicate + repost + other_author + reply + own,
# own = unknown_time + out_of_range + no_text + check_failed + written (duplicate_conflict 는 duplicate 의 일부)
# processing_error 는 글 하나를 처리하다 예상하지 못한 예외가 난 글(안전망)이다. statuses 에는 들어가지만 위 단계별 건수에는 넣지 않는다
# (예외가 나기 전까지 센 건수는 되돌림). 그래서 statuses = (위 합) + processing_error
# select_posts(include_self_replies=True)(일일 배치 폴백만 씀)로 넣은 자기 답글은 reply 가 아니라 own(쓰면 written)에 들어간다
SELECTION_COUNT_KEYS = ("statuses", "own", "written", "duplicate", "duplicate_conflict", "repost", "other_author",
                        "reply", "out_of_range", "no_text", "check_failed", "unknown_time", "processing_error")

# --- by-profile 받지 못한 날의 사유 (보고서 not_covered) ---
NOT_COVERED_BELOW_BOUND = "below_bound"          # 완료 경계보다 오래됨 (아직 닿지 못함)
NOT_COVERED_AFTER_CHAIN_TOP = "after_chain_top"  # 1쪽을 받은 시각 이후에 끝나는 날
NOT_COVERED_BLOCKED = "blocked"                  # 검사에 걸린 글·같은 글 내용 다름이 있는 날
NOT_COVERED_UNKNOWN_TIME = "unknown_time"        # 작성 시각을 알 수 없는 글이 있어 이번 실행은 다 받은 날을 인정하지 않음

DAY_SECONDS = 24 * 60 * 60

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


def load_raw_status(path: str, fallback_note: str = "다시 받습니다"):
    """
    저장해 둔 응답 원본에서 status 를 꺼냅니다. 파일이 없거나 형식이 다르면 None (형식 오류는 경고).
    :param fallback_note: 형식 오류 경고에 붙일 "그래서 어떻게 하는지" 문구. 기본은 by-url 의 동작("다시 받습니다")이고,
                          요청하지 않는 쪽(verify-screen 의 답글 판정)은 자기 동작에 맞는 문구를 넘긴다
    """
    if not os.path.exists(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as f:
            raw = json.load(f)
    except (OSError, UnicodeDecodeError, ValueError) as e:
        logger.warning(f"응답 원본을 읽지 못해 {fallback_note}: {path} ({e})")
        return None
    body = raw.get("body") if isinstance(raw, dict) else None
    status = body.get("status") if isinstance(body, dict) else None
    if not isinstance(status, dict):
        logger.warning(f"응답 원본에 status 가 없어 {fallback_note}: {path}")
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


class FxApiClient:
    """
    FxTwitter 조회 공통부 (글 1건 조회기 FxStatusClient 와 계정 글 목록 조회기 FxProfileClient 가 나눠 씀).
    단일 스레드로 요청 사이에 무작위 대기(하한 MIN_DELAY_SECONDS)를 둡니다.
    실패해도 다시 요청하지 않습니다(연속 실패를 요청 한도로 단정해 재시도하지 않는다. 중단 판정은 호출하는 쪽).
    요청에는 주소(글 id 또는 계정 이름)와 일반 헤더(User-Agent, Accept, requests 기본 헤더 Accept-Encoding·Connection)만
    들어가고, 쿠키·인증 정보는 넣지 않습니다. 쿼리는 목록 요청의 with_replies·cursor 만 넣습니다.
    리디렉트는 따라가지 않고(3xx 는 요청 실패), 직접 만드는 세션은 환경 변수 프록시와 ~/.netrc 를 쓰지 않습니다(trust_env=False).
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

    def _get_json(self, url: str, params: dict = None) -> tuple:
        """
        한 번만 요청합니다. 성공(HTTP 200, JSON 객체)이면 (body, http_status, None),
        아니면 (None, http_status, FetchResult(실패 또는 글 없음)) 입니다.
        - 시간 초과·연결 오류·3xx·401/404/410 이 아닌 비 200·JSON 아님·JSON 객체 아님: FETCH_ERROR
        - HTTP 401·404·410: FETCH_NOT_FOUND
        params 가 None 이면 session.get 에 params 키를 넘기지 않습니다 (글 1건 조회는 쿼리 없음).
        """
        self._throttle()
        # 리디렉트를 따라가지 않는다 (API 가 x.com 등 다른 주소를 가리켜도 접속하지 않음)
        kwargs = {"timeout": self.timeout, "allow_redirects": False}
        if params is not None:
            kwargs["params"] = params
        try:
            resp = self.session.get(url, **kwargs)
        except requests.Timeout as e:
            return None, None, FetchResult(kind=FETCH_ERROR, detail=f"시간 초과 ({type(e).__name__})")
        except requests.RequestException as e:
            return None, None, FetchResult(kind=FETCH_ERROR, detail=f"연결 오류 ({type(e).__name__}: {e})"[:300])
        finally:
            self._last_request_at = self._monotonic()
            self.request_count += 1

        code = resp.status_code
        if 300 <= code < 400:
            return None, code, FetchResult(kind=FETCH_ERROR, http_status=code, detail=f"HTTP {code} 리디렉트 (따라가지 않음)")
        if code in NOT_FOUND_HTTP_CODES:
            return None, code, FetchResult(kind=FETCH_NOT_FOUND, http_status=code, detail=f"HTTP {code}")
        if code != 200:
            return None, code, FetchResult(kind=FETCH_ERROR, http_status=code, detail=f"HTTP {code}")
        try:
            body = resp.json()
        except ValueError:
            return None, code, FetchResult(kind=FETCH_ERROR, http_status=code, detail="JSON 이 아닌 응답")
        if not isinstance(body, dict):
            return None, code, FetchResult(kind=FETCH_ERROR, http_status=code, detail="JSON 객체가 아닌 응답")
        return body, code, None


class FxStatusClient(FxApiClient):
    """FxTwitter 글 1건 조회기 (by-url). 요청 주소에는 글 id 만 들어가고 쿼리는 넣지 않습니다."""

    def fetch(self, post_id: str) -> FetchResult:
        """글 id 로 응답을 받아 분류합니다. (한 번만 요청)"""
        body, code, failed = self._get_json(FX_STATUS_URL.format(post_id=post_id))
        if failed is not None:
            return failed
        if isinstance(body.get("status"), dict):
            return FetchResult(kind=FETCH_OK, http_status=code, body=body)
        if body.get("code") in NOT_FOUND_HTTP_CODES:
            return FetchResult(kind=FETCH_NOT_FOUND, http_status=code, detail=f"응답 code {body.get('code')}")
        return FetchResult(kind=FETCH_ERROR, http_status=code, detail=f"status 가 없는 응답 (code={body.get('code')})")


class FxProfileClient(FxApiClient):
    """FxTwitter 계정 글 목록 조회기 (by-profile). 쿼리는 with_replies=1 과 (2쪽부터) cursor 만 넣습니다."""

    def fetch_page(self, handle: str, cursor: str = None) -> FetchResult:
        """
        계정 글 목록 한 쪽을 받아 분류합니다. (한 번만 요청)
        - 시간 초과·연결 오류·3xx·401/404/410 이 아닌 비 200·JSON 아님: FETCH_ERROR
        - 401·404·410 (HTTP 또는 body.code): FETCH_NOT_FOUND (계정 없음·비공개·정지로 봄)
        - 200 이고 body.results 가 글(dict) 목록(빈 목록 포함)이고 body.cursor 가 dict 이며
          body.code 가 없거나 200: FETCH_OK
        - 그 밖의 200: FETCH_ERROR ("results 가 없거나 형식이 다른 응답")
        :raise ValueError: 계정 이름 형식이 아닐 때 (요청하지 않음)
        """
        if not isinstance(handle, str) or not USERNAME_PATTERN.match(handle):
            raise ValueError(f"계정 이름 형식이 아님: {handle}")
        params = dict(PROFILE_QUERY_WITH_REPLIES)
        if cursor:
            params["cursor"] = cursor
        body, code, failed = self._get_json(FX_PROFILE_URL.format(handle=handle), params=params)
        if failed is not None:
            return failed
        if body.get("code") in NOT_FOUND_HTTP_CODES:
            return FetchResult(kind=FETCH_NOT_FOUND, http_status=code, detail=f"응답 code {body.get('code')}")
        results = body.get("results")
        if (body.get("code", 200) == 200 and isinstance(results, list) and isinstance(body.get("cursor"), dict)
                and all(isinstance(item, dict) for item in results)):
            return FetchResult(kind=FETCH_OK, http_status=code, body=body)
        return FetchResult(kind=FETCH_ERROR, http_status=code,
                           detail=f"results 가 없거나 형식이 다른 응답 (code={body.get('code')})")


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


def reserve_report_path(out_dir: str, now: dt.datetime, command: str = "by-url") -> str:
    """
    실행 보고서 경로를 정하고 빈 파일을 만들어 자리를 잡아 둡니다(이미 있는 이름은 쓰지 않음).
    이름은 {UTC 시각}_{명령}.json(예: _by-url.json, _by-profile.json) 이고, 같은 초에 끝난 실행이 앞 보고서를
    덮어쓰지 않게 같은 이름이 있으면 {UTC 시각}_2_{명령}.json, {UTC 시각}_3_{명령}.json … 으로 씁니다.
    """
    report_dir = os.path.join(out_dir, REPORT_DIR_NAME)
    os.makedirs(report_dir, exist_ok=True)
    stamp = now.strftime("%Y%m%d_%H%M%S")
    number = 1
    while True:
        file_name = f"{stamp}_{command}.json" if number == 1 else f"{stamp}_{number}_{command}.json"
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
# by-profile: 쪽 저장과 이어 받기
# ============================================================

class ProfileSetupError(ValueError):
    """요청 전에 멈춰야 하는 출력 폴더 문제 (쪽이 이어지지 않음, 답글 설정 다름, 쪽은 있는데 meta 없음, --restart 를 미리보기에서 씀 등)"""


@dataclass
class ProfilePage:
    number: int
    cursor_in: str        # 이 쪽을 요청할 때 넘긴 cursor. 1쪽은 None
    fetched_at: str       # YYYY-MM-DDTHH:MM:SSZ (요청 직전 시각. 1쪽이면 쪽 묶음의 위쪽 끝으로 쓴다)
    http_status: int
    body: dict            # 응답 JSON ({"code", "results": [...], "cursor": {"top", "bottom"}})

    @property
    def results(self) -> list:
        return self.body["results"]

    @property
    def bottom_cursor(self):
        """다음 쪽 cursor (body.cursor.bottom). 없거나 빈 문자열이면 None"""
        cursor = self.body["cursor"].get("bottom")
        return cursor if isinstance(cursor, str) and cursor else None

    def to_file(self, user: str) -> dict:
        return {"page": self.number, "user": user, "cursor_in": self.cursor_in, "fetched_at": self.fetched_at,
                "http_status": self.http_status, "body": self.body}


def profile_dir(out_dir: str, user: str) -> str:
    """계정별 쪽·meta 폴더: {out_dir}/profile/{user}"""
    return os.path.join(out_dir, PROFILE_DIR_NAME, user)


def page_path(out_dir: str, user: str, number: int) -> str:
    """쪽 파일 경로: {out_dir}/profile/{user}/pages/p{number:04d}.json"""
    return os.path.join(profile_dir(out_dir, user), PAGES_DIR_NAME, f"p{number:04d}.json")


def _parse_utc_text(value) -> dt.datetime:
    """YYYY-MM-DDTHH:MM:SSZ 를 UTC 시각으로 바꿉니다. 형식이 다르면 ValueError."""
    if not isinstance(value, str):
        raise ValueError(f"시각 형식이 아님: {value}")
    return dt.datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.timezone.utc)


def _page_from_file(path: str, number: int) -> ProfilePage:
    """쪽 파일 하나를 읽습니다. :raise ProfileSetupError: 읽지 못하거나 형식이 다를 때"""
    try:
        with open(path, "r", encoding="utf-8") as f:
            obj = json.load(f)
    except (OSError, UnicodeDecodeError, ValueError) as e:
        raise ProfileSetupError(f"쪽 파일을 읽지 못했습니다: {path} ({e})") from e
    body = obj.get("body") if isinstance(obj, dict) else None
    results = body.get("results") if isinstance(body, dict) else None
    if (not isinstance(body, dict) or not isinstance(results, list) or not isinstance(body.get("cursor"), dict)
            or not all(isinstance(item, dict) for item in results)):
        raise ProfileSetupError(f"쪽 파일 형식이 다릅니다 (body.results·body.cursor): {path}")
    if obj.get("page") != number:
        raise ProfileSetupError(f"쪽 파일의 page 값({obj.get('page')})이 파일 이름과 다릅니다: {path}")
    cursor_in = obj.get("cursor_in")
    if cursor_in is not None and (not isinstance(cursor_in, str) or not cursor_in):
        raise ProfileSetupError(f"쪽 파일의 cursor_in 형식이 다릅니다: {path}")
    try:
        _parse_utc_text(obj.get("fetched_at"))
    except ValueError as e:
        raise ProfileSetupError(f"쪽 파일의 fetched_at 형식이 다릅니다: {path} ({e})") from e
    return ProfilePage(number=number, cursor_in=cursor_in, fetched_at=obj["fetched_at"],
                       http_status=obj.get("http_status"), body=body)


def load_pages(out_dir: str, user: str) -> list:
    """
    저장한 쪽을 p0001 부터 차례로 읽습니다. 쪽 폴더가 없으면 빈 목록입니다.
    - 번호가 빠졌거나(p0001, p0003), 이름 형식이 다르거나(p1.json), JSON 을 읽지 못하면 ProfileSetupError
    - 1쪽의 cursor_in 은 None, k ≥ 2 인 쪽의 cursor_in 은 k-1 쪽의 bottom_cursor 와 같아야 함 (아니면 ProfileSetupError)
    임시 파일(*.tmp) 같은 다른 이름의 파일은 무시합니다.
    """
    pages_dir = os.path.join(profile_dir(out_dir, user), PAGES_DIR_NAME)
    if not os.path.isdir(pages_dir):
        return []
    numbers = []
    for name in os.listdir(pages_dir):
        match = PAGE_FILE_PATTERN.match(name)
        if not match:
            continue
        number = int(match.group(1))
        if number < 1 or name != os.path.basename(page_path(out_dir, user, number)):
            raise ProfileSetupError(f"쪽 파일 이름 형식이 다릅니다(p0001.json 형식이어야 함): {os.path.join(pages_dir, name)}")
        numbers.append(number)
    numbers.sort()
    if numbers != list(range(1, len(numbers) + 1)):
        missing = sorted(set(range(1, (numbers[-1] if numbers else 0) + 1)) - set(numbers))
        raise ProfileSetupError(f"쪽 번호가 이어지지 않습니다 (빠진 쪽 {['p%04d' % n for n in missing]}): {pages_dir}")

    pages = []
    for number in numbers:
        page = _page_from_file(page_path(out_dir, user, number), number)
        expected = pages[-1].bottom_cursor if pages else None
        if page.cursor_in != expected:
            raise ProfileSetupError(f"p{number:04d} 의 cursor_in 이 앞 쪽의 cursor.bottom 과 다릅니다 "
                                    f"(쪽이 이어지지 않음): {pages_dir}")
        pages.append(page)
    return pages


def save_page(out_dir: str, user: str, page: ProfilePage) -> str:
    """쪽 응답 원본을 저장합니다(임시 파일에 쓴 뒤 교체). :return: 쪽 파일 경로"""
    path = page_path(out_dir, user, page.number)
    write_json_atomic(path, page.to_file(user))
    return path


def _meta_path(out_dir: str, user: str) -> str:
    return os.path.join(profile_dir(out_dir, user), PROFILE_META_FILE_NAME)


def load_profile_meta(out_dir: str, user: str):
    """
    profile/{user}/meta.json 을 읽습니다. 없으면 None.
    :raise ProfileSetupError: 읽지 못하거나 형식이 다를 때 (include_replies 가 bool 이어야 함)
    """
    path = _meta_path(out_dir, user)
    if not os.path.exists(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as f:
            meta = json.load(f)
    except (OSError, UnicodeDecodeError, ValueError) as e:
        raise ProfileSetupError(f"meta 파일을 읽지 못했습니다: {path} ({e})") from e
    if not isinstance(meta, dict) or not isinstance(meta.get("include_replies"), bool):
        raise ProfileSetupError(f"meta 파일 형식이 다릅니다 (include_replies): {path}")
    if not isinstance(meta.get("restarts"), list):
        meta["restarts"] = []
    return meta


def save_profile_meta(out_dir: str, user: str, meta: dict):
    """profile/{user}/meta.json 을 저장합니다(임시 파일에 쓴 뒤 교체)."""
    write_json_atomic(_meta_path(out_dir, user), meta)


def _new_profile_meta(user: str, include_replies: bool, now: dt.datetime) -> dict:
    return {"user": user, "include_replies": bool(include_replies), "created_at": tsh.format_utc(now),
            "chain_started_at": None, "restarts": []}


def archive_pages(out_dir: str, user: str, now: dt.datetime) -> str:
    """
    저장한 쪽 폴더(pages/)를 profile/{user}/archived/{UTC 시각}/ 으로 옮깁니다(같은 이름이 있으면 _2, _3 …).
    :return: 옮긴 경로, 쪽이 없으면 None (아무것도 옮기지 않음)
    """
    pages_dir = os.path.join(profile_dir(out_dir, user), PAGES_DIR_NAME)
    if not os.path.isdir(pages_dir) or not os.listdir(pages_dir):
        return None
    archive_root = os.path.join(profile_dir(out_dir, user), ARCHIVED_DIR_NAME)
    os.makedirs(archive_root, exist_ok=True)
    stamp = now.strftime("%Y%m%d_%H%M%S")
    destination = os.path.join(archive_root, stamp)
    number = 2
    while os.path.exists(destination):
        destination = os.path.join(archive_root, f"{stamp}_{number}")
        number += 1
    os.replace(pages_dir, destination)
    return destination


def _load_state_strict(out_dir: str, user: str) -> dict:
    """
    출력 폴더의 상태 파일을 읽습니다. 없으면 빈 dict.
    tsh.load_state 는 형식이 잘못된 파일을 빈 dict 로 읽으므로(덮어쓰면 기록이 사라짐) 요청 전에 따로 확인합니다.
    :raise ProfileSetupError: 파일이 있는데 읽지 못하거나 형식({"user", "dates": {...}})이 다를 때
    """
    path = tsh.state_path(user, out_dir)
    if not os.path.exists(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            obj = json.load(f)
    except (OSError, UnicodeDecodeError, ValueError) as e:
        raise ProfileSetupError(f"상태 파일을 읽지 못했습니다: {path} ({e})") from e
    if not isinstance(obj, dict) or not isinstance(obj.get("dates"), dict):
        raise ProfileSetupError(f"상태 파일 형식이 다릅니다: {path}")
    return {ymd: entry for ymd, entry in obj["dates"].items() if isinstance(entry, dict)}


def has_saved_pages(out_dir: str, user: str) -> bool:
    """저장한 쪽 파일(pages/ 안의 p*.json)이 하나라도 있는지. 쪽 파일을 읽지 않고 이름만 봅니다."""
    pages_dir = os.path.join(profile_dir(out_dir, user), PAGES_DIR_NAME)
    if not os.path.isdir(pages_dir):
        return False
    return any(PAGE_FILE_PATTERN.match(name) for name in os.listdir(pages_dir))


def check_profile_setup(out_dir: str, user: str, include_replies: bool, meta) -> None:
    """
    요청 전 출력 폴더 검사. 일자 파일이 url 병합이라 답글 설정을 바꾸면 답글이 섞이므로 출력 폴더마다 고정합니다.
    쪽 파일은 있는데 meta 가 없으면 예전 일자 파일에 답글이 들어 있는지 알 수 없으므로 막습니다(--restart 로도 지나가지 못함).
    쪽도 meta 도 없는 폴더(새 폴더, by-url 이 쓴 폴더)는 통과하고, run_by_profile 이 meta 를 새로 만듭니다.
    :raise ProfileSetupError: meta 또는 상태 항목의 include_replies 가 이번 설정과 다를 때, 쪽 파일은 있는데 meta 가 없을 때,
                              상태 파일 형식 오류
    """
    if meta is None and has_saved_pages(out_dir, user):
        raise ProfileSetupError("쪽 파일은 있는데 meta.json 이 없어 이 출력 폴더의 답글 설정을 확인할 수 없습니다. "
                                "다른 --out-dir 을 쓰세요.")
    if meta is not None and bool(meta.get("include_replies")) != bool(include_replies):
        raise ProfileSetupError(f"이 출력 폴더는 --include-replies {'켜고' if meta.get('include_replies') else '끄고'} "
                                f"받은 폴더입니다(meta). 답글 설정을 바꾸려면 다른 --out-dir 을 쓰세요.")
    state = _load_state_strict(out_dir, user)
    mismatched = sorted(ymd for ymd, entry in state.items()
                        if tsh.recorded_include_replies(entry) != bool(include_replies))
    if mismatched:
        raise ProfileSetupError(f"상태 파일에 답글 설정이 다른 날이 {len(mismatched)}일 있습니다 "
                                f"({mismatched[0]} ~ {mismatched[-1]}). 다른 --out-dir 을 쓰세요.")


# ============================================================
# by-profile: 글 고르기와 다 받은 날 판정 (순수 함수)
# ============================================================

def _usable_timestamp(value) -> bool:
    """
    by-profile 이 작성 시각으로 쓸 수 있는 created_timestamp: 양의 정수이고 datetime 으로 바꿀 수 있는 크기(MAX_TIMESTAMP_SECONDS 이하).
    밀리초 단위로 온 값 같은 터무니없이 큰 값은 쓰지 않는다. (_valid_timestamp 는 by-url 이 쓰므로 그대로 둔다)
    """
    return _valid_timestamp(value) and value <= MAX_TIMESTAMP_SECONDS


def _status_times(status: dict) -> tuple:
    """
    글의 작성 시각 두 가지를 함께 꺼냅니다. 예외를 내지 않습니다.
      ts      : 쓸 수 있는 created_timestamp(_usable_timestamp). 없거나 쓸 수 없으면(너무 큼·0 이하·정수가 아님) None
      id_time : 글 id 가 형식에 맞을 때 id 로 계산한 초(내림). 형식이 다르거나 시각으로 바꿀 수 없으면 None
    글 id 시각은 created_timestamp 와 독립된 교차 확인 값이다 (실제 응답에서는 둘이 초까지 같았다).
    :return: (ts, id_time)
    """
    if not isinstance(status, dict):
        return None, None
    timestamp = status.get("created_timestamp")
    ts = timestamp if _usable_timestamp(timestamp) else None
    id_time = None
    post_id = _normalize_post_id(status.get("id"))
    if post_id is not None:
        try:
            id_time = int(created_at_from_post_id(post_id).timestamp())
        except (ValueError, OverflowError, OSError):
            id_time = None
    return ts, id_time


def status_time(status: dict):
    """
    글의 작성 시각(UTC epoch 초). created_timestamp(양의 정수이고 MAX_TIMESTAMP_SECONDS 이하)가 있으면 그 값,
    없거나 너무 크면 글 id 로 계산한 초(내림), 둘 다 안 되면 None 입니다.
    너무 큰 created_timestamp 는 그대로 돌려주면 시각 변환에서 예외가 나고 완료 경계가 터무니없이 커지므로 id 기준 시각으로 넘어갑니다.
    (그 글은 select_posts 가 evaluate_status 로 검사해 time_mismatch 로 막고, 시각은 id 기준으로 그 날을 막는다)
    이 함수는 created_timestamp 를 우선하는 계약을 지킨다. 두 시각의 대조는 select_posts, 경계 계산은 status_bound_time 이 맡는다.
    """
    ts, id_time = _status_times(status)
    return ts if ts is not None else id_time


def status_bound_time(status: dict):
    """
    완료 경계 계산에 쓰는 글의 시각: created_timestamp(쓸 수 있는 값)와 글 id 시각 가운데 있는 것들의 최댓값, 둘 다 없으면 None.
    created_timestamp 가 id 시각보다 작게 어긋난 값(예: 123)이어도 id 시각에 가려져 경계를 낮추지 못하고(경계가 무너져
    기간 전체를 다 받은 것으로 보는 조용한 실패를 막음), 크게 어긋난 값은 경계를 높여(덜 확정) 정렬 가정이 깨진 것으로 멈추게 한다.
    """
    times = [value for value in _status_times(status) if value is not None]
    return max(times) if times else None


def _has_marker(status: dict, key: str) -> bool:
    """
    reposted_by·replying_to 가 "있음"인지. FxTwitter 는 있으면 dict(작성자 정보 등), 없으면 null 로 준다.
    비어 있지 않은 dict 만 있음으로 본다. 없음·None·빈 dict 는 예전처럼 없음이다.
    형이 이상한 값(문자열·숫자·불리언·목록처럼 참이지만 dict 가 아닌 값)은 리포스트·답글인지 알 수 없다. 있음으로 보면 본인 글이
    조용히 빠지고 그 날이 다 받은 날로 남을 수 있으므로(리포스트·답글은 쓰지도 막지도 않고 건너뛴다) 없음으로 보고,
    작성자·시각·본문 변환 검사를 거치게 한다. 그 글이 실제로는 답글이면 답글 제외 설정이어도 일자 파일에 섞일 수 있지만,
    글이 빠지는 쪽보다 낫다고 본다. 경계 계산(page_upper_bound)에서도 그 글의 시각을 넣어 경계가 낮아지지(덜 보수적이 되지) 않게 한다.
    """
    value = status.get(key)
    return isinstance(value, dict) and bool(value)


def classify_status(status: dict, user: str) -> str:
    """
    목록의 글 종류. 리포스트(reposted_by 있음, 작성자와 관계없음) -> 작성자가 user 가 아님(대소문자 무시)
    -> 답글(replying_to 있음, 자기 글에 단 답글 포함) -> 본인 글 순서로 정합니다.
    reposted_by·replying_to 가 "있음"인지는 _has_marker 기준입니다(형이 이상한 값은 없음).
    :return: KIND_REPOST, KIND_OTHER_AUTHOR, KIND_REPLY, KIND_OWN 중 하나
    """
    if _has_marker(status, "reposted_by"):
        return KIND_REPOST
    author = author_screen_name(status)
    # 작성자 필드가 없거나 형식이 다른 항목은 삭제된 원글 같은 자리 표시일 가능성이 커서 다른 계정 글로 둔다
    # (본인 글로 보고 막으면 정상 실행도 끝나지 못할 수 있다. 지휘 세션 결정)
    if author is None or author.lower() != user.lower():
        return KIND_OTHER_AUTHOR
    if _has_marker(status, "replying_to"):
        return KIND_REPLY
    return KIND_OWN


def _replying_to_self(status: dict, user: str) -> bool:
    """
    replying_to.screen_name 이 user 와 같은지(대소문자 무시). replying_to 가 "있음"(_has_marker)인 글에만 부른다.
    계정 이름이 없거나 문자열이 아니거나 계정 이름 형식(USERNAME_PATTERN)이 아니면 자기 답글로 보지 않는다
    (안전한 쪽: 지금처럼 답글로 뺀다). 앞뒤 공백도 다듬지 않는다. 형식을 보는 것은 lower() 만 비교하면 켈빈 기호(U+212A)
    같은 글자가 통과하기 때문이다(evaluate_status 의 작성자 검사와 같은 이유).
    """
    name = status["replying_to"].get("screen_name")
    return isinstance(name, str) and USERNAME_PATTERN.match(name) is not None and name.lower() == user.lower()


def is_self_reply(status: dict, user: str) -> bool:
    """
    자기 글에 단 답글(스레드 이어 쓰기)인지: classify_status 가 KIND_REPLY(리포스트 아님, 작성자가 user, replying_to 있음)이고
    replying_to.screen_name 이 user 와 같다(대소문자 무시). 계정 이름을 알 수 없거나 형이 이상하면 False 입니다.
    일일 배치 폴백(tweet_collector)이 select_posts(include_self_replies=True) 로 쓰고, 쪽 요약 로그의 건수에도 씁니다.
    """
    return classify_status(status, user) == KIND_REPLY and _replying_to_self(status, user)


@dataclass
class PostSelection:
    posts: list          # 저장 형식 글 (작성 시각 늦은 순, 같으면 id 큰 순 — merge_user_posts 의 정렬과 같음)
    lang_by_url: dict    # url -> lang (보고서·--expect-lang 용)
    counts: Counter      # SELECTION_COUNT_KEYS
    check_failed: list   # {"url", "post_id", "ymd", "reasons"} (id 형식이 잘못된 글은 url None, post_id 는 응답 값의 str())
    blocked_ymds: set    # 다 받은 날로 볼 수 없는 일자 (check_failed, duplicate_conflict)
    unknown_time: bool
    duplicate_conflicts: list = field(default_factory=list)   # {"url", "post_id", "ymd"} (같은 id 인데 변환 결과가 다름)
    # 글 하나를 처리하다 예상하지 못한 예외가 난 경우(안전망). 예외 이름·메시지 앞부분이 같은 것끼리 묶는다:
    # {"error": 예외 이름, "message": 메시지 앞부분, "count": 건수, "post_ids": 글 id 표본(숫자 형식인 것만)}. 글 본문은 넣지 않는다
    processing_errors: list = field(default_factory=list)
    # include_self_replies 로 본인 글과 같이 넣어 posts 에 쓴 자기 답글의 글 id. 그 인자를 켤 때만 채운다(by-profile 은 늘 빈 집합).
    # counts 에 키를 더하지 않는 것은 by-profile 보고서(totals)의 모양을 바꾸지 않기 위해서다
    self_reply_ids: set = field(default_factory=set)


def _ymd_of_ts(timestamp):
    """
    UTC 일자(yyyymmdd). 바꿀 수 없는 값(너무 크거나 숫자가 아님)이면 None.
    판정에 쓰이는 값이라 표시용 대체 글자("?")를 돌려주지 않는다. 호출하는 쪽이 None 을 처리한다.
    """
    try:
        return dt.datetime.fromtimestamp(timestamp, tz=dt.timezone.utc).strftime("%Y%m%d")
    except (ValueError, OverflowError, OSError, TypeError):
        return None


def _day_start_ts(ymd: str) -> int:
    """일자(UTC) 00:00:00 의 epoch 초"""
    return int(dt.datetime.combine(tsh.parse_ymd(ymd), dt.time.min, tzinfo=dt.timezone.utc).timestamp())


def _conversion_or_none(status: dict):
    """
    저장 형식 변환 결과, 변환할 수 없으면 None. by-profile 의 같은 글 id 중복 비교에만 쓴다(두 응답 모두 변환할 수 없으면 같은 것으로 봄).
    ConversionError 뿐 아니라 변환 중의 다른 예외(시각이 너무 커서 datetime 으로 못 바꾸는 경우 등)도 None 이다.
    """
    try:
        return convert_status(status)
    except Exception:   # noqa: BLE001 - 비교용이라 어떤 예외든 "변환 불가"로 본다
        return None


def _normalize_post_id(value):
    """
    응답의 글 id 를 문자열로 맞춥니다. int(불리언 제외)는 문자열로, 문자열은 그대로 둡니다.
    :return: POST_ID_PATTERN 에 맞는 문자열, 맞지 않으면(없음·None·숫자가 아님 등) None (id 형식이 잘못된 글)
    """
    if isinstance(value, int) and not isinstance(value, bool):
        value = str(value)
    if isinstance(value, str) and POST_ID_PATTERN.match(value):
        return value
    return None


def _describe_exception(error: Exception) -> tuple:
    """안전망으로 잡은 예외의 (이름, 메시지 앞부분). 메시지는 한 줄로 줄이고 UTF-8 로 쓸 수 없는 글자는 ? 로 바꾼다"""
    try:
        message = " ".join(str(error).split())
    except Exception:   # noqa: BLE001 - 메시지를 만들다 또 예외가 나도 안전망은 끝까지 간다
        message = ""
    return type(error).__name__, message.encode("utf-8", "replace").decode("utf-8")[:PROCESSING_ERROR_MESSAGE_LIMIT]


def _record_processing_error(selection: PostSelection, error: Exception, status):
    """안전망에 걸린 글을 selection.processing_errors 에 적습니다 (같은 예외 이름·메시지는 건수를 올리고 글 id 표본만 보탬)"""
    name, message = _describe_exception(error)
    post_id = _normalize_post_id(status.get("id")) if isinstance(status, dict) else None
    for item in selection.processing_errors:
        if item["error"] == name and item["message"] == message:
            item["count"] += 1
            if post_id is not None and len(item["post_ids"]) < PROCESSING_ERROR_SAMPLE_IDS:
                item["post_ids"].append(post_id)
            return
    selection.processing_errors.append({"error": name, "message": message, "count": 1,
                                        "post_ids": [post_id] if post_id is not None else []})


def select_posts(statuses: list, user: str, start_ts: int, end_ts: int,
                 include_replies: bool = False, *, include_self_replies: bool = False) -> PostSelection:
    """
    쪽 순서대로 이어 붙인 목록에서 기간 [start_ts, end_ts) 의 본인 글을 고르고 저장 형식으로 바꿉니다.
      1. 리포스트(reposted_by 있음)는 뺀다 (repost). 리포스트는 같은 id 의 원글 자리를 차지하지 않는다
      2. id 중복: 처음 나온 것만 쓴다 (duplicate). 뒤에 나온 것을 변환한 결과가 앞의 것과 다르면
         duplicate_conflict 로 기록하고 그 날을 막는다 (두 응답의 created_timestamp·글 id 시각 가운데 일자로 바꿀 수 있는 것의 날을 모두 막음).
         id 형식이 잘못된 글(_normalize_post_id 가 None)은 id 가 없는 것과 같아 중복 판정에 넣지 않는다
         (id 가 None 인 글 둘이 "None" 으로 묶여 본인 글이 사라지는 것을 막음)
      3. 작성자가 user 가 아니면 뺀다 (other_author, 대소문자 무시)
      4. 답글(replying_to 있음, 자기 답글 포함)은 include_replies 가 아니면 뺀다 (reply).
         include_self_replies(키워드 전용, 기본 꺼짐)를 켜면 자기 글에 단 답글(is_self_reply: replying_to.screen_name 이
         user 와 같음, 대소문자 무시)은 빼지 않고 본인 글과 같이 5단계부터 처리하며(own 에 셈), posts 에 쓰면 글 id 를
         selection.self_reply_ids 에 남긴다. 계정 이름을 알 수 없거나 형이 이상한 답글은 그대로 뺀다.
         일일 배치 폴백만 켠다(쿠키 경로의 프로필 타임라인과 같은 글 집합). by-profile 은 넘기지 않으므로 동작이 그대로다.
         include_replies 가 켜져 있으면 답글을 모두 넣으므로 이 인자는 결과를 바꾸지 않는다(self_reply_ids 도 비어 있음)
      5. 작성 시각(status_time)을 알 수 없으면 unknown_time (이번 실행은 다 받은 날을 하나도 인정하지 않음)
      6. 작성 시각은 created_timestamp 와 글 id 로 계산한 시각(_status_times)을 서로 대조한다. 둘 다 있고 차이가
         MAX_TIME_DIFF_SECONDS 보다 크면 시각 불일치 글이다: 두 시각 가운데 기간 안에 드는 것이 없으면 out_of_range,
         있으면 check_failed(사유 time_mismatch, ymd 는 기간 안에 드는 시각의 날 가운데 이른 날)로 기록하고
         기간 안에 드는 시각의 날을 모두 막는다. evaluate_status 는 부르지 않는다
         (created_timestamp 하나만 믿고 기간 밖으로 빼면 그 글의 실제 날이 다 받은 날로 조용히 남기 때문)
      7. 기간 밖(status_time 기준)이면 뺀다 (out_of_range)
      8. 본인 글의 id 형식이 잘못됐으면 check_failed(사유 invalid_id)로 기록하고 그 날을 막는다.
         url 을 만들 수 없어 url 은 None 이고, evaluate_status 는 부르지 않는다
      9. 글별 검사(evaluate_status): 사유가 empty_text 하나뿐이면 no_text 로 건너뛰고(사진·동영상만 있는 글,
         그 날을 막지 않음), 그 밖의 사유는 check_failed 로 기록하고 그 날을 막는다.
         created_timestamp 가 MAX_TIMESTAMP_SECONDS 보다 크면 쓸 수 있는 시각이 아니라(ts 없음) 6단계의 불일치 글이 아니고,
         status_time 이 id 기준 시각을 써서 기간 안으로 들어오며, 여기서 time_mismatch 로 걸려 그 날이 막힌다
    안전망: 글 한 건을 처리하다 위에서 예상하지 못한 예외(변환·검사 코드의 예외)가 나면 그 글은 unknown_time 과 같이 다룬다
    (selection.unknown_time = True 라 이번 실행은 다 받은 날을 하나도 인정하지 않음). 예외 이름·메시지 앞부분·건수는
    selection.processing_errors 에 남고(counts 의 processing_error), 그 글이 건드린 건수는 되돌린다. 안전망은 글 한 건의 처리에만
    걸려 있어 다른 글의 처리는 계속한다.
    """
    counts = Counter({key: 0 for key in SELECTION_COUNT_KEYS})
    selection = PostSelection(posts=[], lang_by_url={}, counts=counts, check_failed=[], blocked_ymds=set(),
                              unknown_time=False)
    first_seen = {}   # 글 id -> (처음 나온 응답의 변환 결과 또는 None, (created_timestamp, id 시각)). id 형식이 잘못된 글은 넣지 않는다
    posts = []

    def process(status):
        """글 한 건의 처리 (위 1~9단계). 예상하지 못한 예외는 부르는 쪽의 안전망이 잡는다"""
        if not isinstance(status, dict):
            # 응답 형식이 다른 항목. 시각을 알 수 없는 글처럼 다 받은 날을 인정하지 않는다
            counts["unknown_time"] += 1
            selection.unknown_time = True
            return
        kind = classify_status(status, user)
        if kind == KIND_REPOST:
            counts["repost"] += 1
            return

        post_id = _normalize_post_id(status.get("id"))   # None 이면 id 형식이 잘못된 글
        ts, id_time = _status_times(status)
        timestamp = ts if ts is not None else id_time   # status_time(status) 와 같은 값
        if post_id is not None:
            if post_id in first_seen:
                counts["duplicate"] += 1
                first_converted, first_times = first_seen[post_id]
                if _conversion_or_none(status) != first_converted:
                    counts["duplicate_conflict"] += 1
                    # 두 응답의 created_timestamp·id 시각 가운데 일자로 바꿀 수 있는 것의 날을 모두 막는다
                    ymds = sorted({ymd for ymd in (_ymd_of_ts(value) for value in (*first_times, ts, id_time)
                                                   if value is not None) if ymd is not None})
                    selection.blocked_ymds.update(ymds)
                    # 다른 계정 글의 충돌일 수 있으므로 url 의 계정은 응답의 작성자 표기(형식이 맞을 때)로 만든다
                    author = author_screen_name(status)
                    conflict_user = author if author is not None and USERNAME_PATTERN.match(author) else user
                    selection.duplicate_conflicts.append({"url": f"https://x.com/{conflict_user}/status/{post_id}",
                                                          "post_id": post_id, "ymd": ymds[0] if ymds else None})
                return
            first_seen[post_id] = (_conversion_or_none(status), (ts, id_time))

        if kind == KIND_OTHER_AUTHOR:
            counts["other_author"] += 1
            return
        self_reply = False
        if kind == KIND_REPLY and not include_replies:
            # kind 가 KIND_REPLY 이므로 replying_to 는 비어 있지 않은 dict 다 (_replying_to_self 의 전제)
            if not (include_self_replies and _replying_to_self(status, user)):
                counts["reply"] += 1
                return
            self_reply = True
        counts["own"] += 1
        if timestamp is None:
            counts["unknown_time"] += 1
            selection.unknown_time = True
            return
        if ts is not None and id_time is not None and abs(ts - id_time) > MAX_TIME_DIFF_SECONDS:
            # 시각 불일치 글: created_timestamp 와 글 id 시각이 어긋나 어느 쪽이 맞는지 알 수 없다. 두 시각 가운데 기간 안에 드는 것이
            # 하나도 없으면 기간 밖이고, 있으면 그 날들을 모두 막는다 (created_timestamp 를 믿고 기간 밖으로 빼면 실제 날이 조용히 남음).
            # created_timestamp 가 상한보다 큰 글은 ts 가 None 이라 여기 오지 않고 아래 evaluate_status 가 time_mismatch 로 가려낸다.
            in_period = [value for value in (ts, id_time) if start_ts <= value < end_ts]
            if not in_period:
                counts["out_of_range"] += 1
                return
            ymds = sorted({_ymd_of_ts(value) for value in in_period})   # 기간 안의 시각은 일자로 바꿀 수 있다
            counts["check_failed"] += 1
            selection.check_failed.append({"url": f"https://x.com/{user}/status/{post_id}", "post_id": post_id,
                                           "ymd": ymds[0], "reasons": [REASON_TIME_MISMATCH]})
            selection.blocked_ymds.update(ymds)
            return
        if not (start_ts <= timestamp < end_ts):
            counts["out_of_range"] += 1
            return

        ymd = _ymd_of_ts(timestamp)
        if ymd is None:
            # 기간 안인데 일자로 바꿀 수 없는 시각 (기간 값이 이상할 때만 가능). 일자를 알 수 없으므로 시각을 모르는 글과 같게 다룬다
            counts["unknown_time"] += 1
            selection.unknown_time = True
            return
        if post_id is None:
            # 기간 안 본인 글인데 id 를 알 수 없어 저장할 수 없다. 그 날을 다 받은 날로 보지 않는다
            counts["check_failed"] += 1
            selection.check_failed.append({"url": None, "post_id": str(status.get("id")), "ymd": ymd,
                                           "reasons": [REASON_INVALID_ID]})
            selection.blocked_ymds.add(ymd)
            return
        target_url = f"https://x.com/{user}/status/{post_id}"
        checked = status
        raw_timestamp = status.get("created_timestamp")
        if _valid_timestamp(raw_timestamp) and raw_timestamp > MAX_TIMESTAMP_SECONDS:
            # 너무 큰 정수는 evaluate_status 의 시각 비교(float 변환)에서 예외가 날 수 있다. 같은 사유(time_mismatch)가 나오는
            # 값(상한 + 1)으로 줄여 검사한다 (검사 결과로 쓰는 것은 사유뿐이고 본문 변환은 상한 위 값과 무관)
            checked = {**status, "created_timestamp": MAX_TIMESTAMP_SECONDS + 1}
        post, reasons = evaluate_status(checked, Target(user=user, post_id=post_id, url=target_url))
        if reasons == [REASON_EMPTY_TEXT]:
            counts["no_text"] += 1
            return
        if reasons:
            counts["check_failed"] += 1
            selection.check_failed.append({"url": target_url, "post_id": post_id, "ymd": ymd, "reasons": reasons})
            selection.blocked_ymds.add(ymd)
            return
        counts["written"] += 1
        posts.append(post)
        selection.lang_by_url[post["url"]] = status.get("lang")
        if self_reply:
            selection.self_reply_ids.add(post_id)

    for status in statuses:
        counts["statuses"] += 1
        before = counts.copy()
        try:
            process(status)
        except Exception as error:   # noqa: BLE001 - 안전망. 글 한 건의 처리 범위에만 둔다 (루프 전체를 감싸지 않음)
            counts.clear()
            counts.update(before)
            counts["processing_error"] += 1
            selection.unknown_time = True
            _record_processing_error(selection, error, status)
    selection.posts = sorted(posts, key=_sort_key, reverse=True)
    return selection


def page_upper_bound(results: list):
    """
    쪽 안의 리포스트가 아닌 글의 status_bound_time(created_timestamp 와 글 id 시각 중 늦은 시각) 최댓값. 그런 글이 없으면 None.
    created_timestamp 만으로 정하지 않으므로 어긋난 작은 값(예: 123)이 쪽 상한과 완료 경계를 낮추지 못한다.
    """
    times = [status_bound_time(status) for status in results
             if isinstance(status, dict) and not _has_marker(status, "reposted_by")]
    times = [timestamp for timestamp in times if timestamp is not None]
    return max(times) if times else None


def coverage_bound(pages: list):
    """
    완료 경계 V = 리포스트가 아닌 글이 있는 쪽들의 page_upper_bound 중 최솟값. 그런 쪽이 없으면 None.
    V 보다 늦은 글은 모두 이미 받았다고 봅니다. (쪽의 첫 글이 가장 늦다고 가정하지 않으므로
    1쪽 맨 앞에 오래된 고정 글이 있어도 경계가 달라지지 않는다)
    """
    bounds = [page_upper_bound(page.results) for page in pages]
    bounds = [bound for bound in bounds if bound is not None]
    return min(bounds) if bounds else None


def order_violation_page(pages: list):
    """앞 쪽들의 완료 경계보다 page_upper_bound 가 큰 첫 쪽 번호 (정렬 가정이 깨짐 또는 1쪽으로 돌아감). 없으면 None."""
    bound = None
    for page in pages:
        upper = page_upper_bound(page.results)
        if upper is None:
            continue
        if bound is not None and upper > bound:
            return page.number
        bound = upper if bound is None else min(bound, upper)
    return None


def complete_ymds(dates: list, bound: int, chain_top: dt.datetime, blocked: set, unknown_time: bool) -> list:
    """
    다 받은 날 (dates 순서). 일자 d 는 아래를 모두 만족할 때만 다 받은 날입니다.
    - bound 가 있고 d 00:00Z(초) > bound
    - d 다음 날 00:00Z <= chain_top (1쪽을 받은 시각 이후의 글은 이 쪽 묶음에 없음)
    - d 가 blocked 에 없음, unknown_time 이 아님
    """
    if unknown_time or bound is None or chain_top is None:
        return []
    top = chain_top.timestamp()
    return [ymd for ymd in dates
            if _day_start_ts(ymd) > bound and _day_start_ts(ymd) + DAY_SECONDS <= top and ymd not in blocked]


def not_covered_ranges(dates: list, bound, chain_top: dt.datetime, blocked: set, unknown_time: bool,
                       complete: list) -> list:
    """다 받지 못한 날을 사유별로 이어지는 구간으로 묶습니다. [{"from", "to", "reason"}] (보고서 not_covered)"""
    complete_set = set(complete)
    top = chain_top.timestamp() if chain_top is not None else None
    ranges = []
    for ymd in dates:
        if ymd in complete_set:
            continue
        start = _day_start_ts(ymd)
        if top is not None and start + DAY_SECONDS > top:
            reason = NOT_COVERED_AFTER_CHAIN_TOP
        elif bound is None or start <= bound:
            reason = NOT_COVERED_BELOW_BOUND     # 쪽이 없어 경계가 없는 경우도 아직 닿지 못한 것으로 본다
        elif ymd in blocked:
            reason = NOT_COVERED_BLOCKED
        else:
            reason = NOT_COVERED_UNKNOWN_TIME
        if ranges and ranges[-1]["reason"] == reason and ranges[-1]["_next"] == ymd:
            ranges[-1]["to"] = ymd
        else:
            ranges.append({"from": ymd, "to": ymd, "reason": reason})
        ranges[-1]["_next"] = (tsh.parse_ymd(ymd) + dt.timedelta(days=1)).strftime("%Y%m%d")
    for item in ranges:
        item.pop("_next")
    return ranges


# ============================================================
# by-profile: 일자 파일과 상태 파일 쓰기
# ============================================================

def _read_day_file(path: str):
    """일자 파일의 글 목록. 파일이 없으면 None. :raise OSError, PostsFormatError: 읽지 못하거나 형식이 다를 때"""
    if not os.path.exists(path):
        return None
    with open(path, "rb") as f:
        return parse_posts_bytes(f.read())


def _same_entry(old, new: dict) -> bool:
    """갱신 시각(updated_at)만 다른 상태 항목인지 (같으면 기존 항목을 그대로 둔다. 다시 실행해도 상태가 같게)"""
    if not isinstance(old, dict):
        return False
    return ({k: v for k, v in old.items() if k != "updated_at"} ==
            {k: v for k, v in new.items() if k != "updated_at"})


def write_profile_outputs(out_dir: str, user: str, dates: list, selection: PostSelection, complete: list,
                          include_replies: bool, now: dt.datetime) -> list:
    """
    고른 글을 일자 파일에 합쳐 쓰고, 다 받은 날만 상태 파일에 적습니다. 상태 파일은 끝에 한 번 저장합니다(바뀐 때만).
    - 상태 항목의 gcs 가 none 이 아니면(이미 올림) 일자 파일과 상태를 바꾸지 않는다. 그 파일에 없는 고른 글이 있으면
      WARNING [반영 뒤 새 글]
    - 고른 글이 있으면 기존 일자 파일과 url 기준으로 합쳐 쓴다(다 받은 날이 아니어도). 기존 파일 형식이 잘못됐으면
      덮어쓰지 않고 그 날을 오류로 두며 상태도 쓰지 않는다
    - 다 받은 날이면 상태 항목(ok: 파일의 글 수 / empty, gcs none, include_replies, source fx_profile)을 쓴다
    - 이번에 막힌 날(blocked_ymds)의 gcs none 상태 항목은 지운다 (검사에 걸린 글이 빠진 채 올라가지 않게)
    :return: 일자별 결과 목록 (보고서 days). 항목: ymd, posts(일자 파일의 글 수), complete, state, file, blocked,
             note, error(일자 파일 오류 문구 또는 None), new_after_reflect(반영 뒤 새 글 url 목록)
    """
    path = tsh.state_path(user, out_dir)
    state = tsh.load_state(path)
    original = copy.deepcopy(state)
    complete_set = set(complete)
    updated_at = tsh.format_utc(now)

    new_by_ymd = {}
    for post in selection.posts:
        new_by_ymd.setdefault(post_ymd(post), []).append(post)
    blocked_by_ymd = {}
    for item in selection.check_failed:
        blocked_by_ymd.setdefault(item["ymd"], []).append({"post_id": item["post_id"], "reasons": item["reasons"]})
    for item in selection.duplicate_conflicts:
        blocked_by_ymd.setdefault(item["ymd"], []).append({"post_id": item["post_id"],
                                                           "reasons": ["duplicate_conflict"]})

    days = []
    for ymd in dates:
        new_posts = new_by_ymd.get(ymd, [])
        file_path = local_posts_path(user, ymd, out_dir)
        relative = os.path.relpath(file_path, out_dir)
        entry = state.get(ymd)
        day = {"ymd": ymd, "posts": 0, "complete": ymd in complete_set,
               "state": entry.get("status") if entry else None, "file": None,
               "blocked": blocked_by_ymd.get(ymd, []), "note": None, "error": None, "new_after_reflect": []}
        days.append(day)

        if entry is not None and entry.get("gcs") != tsh.GCS_NONE:
            # 이미 GCS 에 올린 날: 바꾸지 않는다 (올린 파일과 로컬 파일이 달라지지 않게)
            day["note"] = f"GCS 반영됨(gcs {entry.get('gcs')}): 일자 파일·상태를 바꾸지 않음"
            try:
                existing = _read_day_file(file_path)
            except (OSError, PostsFormatError) as e:
                existing = None
                day["note"] += f", 일자 파일을 읽지 못함 ({e})"
            if existing is not None:
                day.update(posts=len(existing), file=relative)
            known = {post.get("url") for post in existing or []}
            day["new_after_reflect"] = [post["url"] for post in new_posts if post["url"] not in known]
            if day["new_after_reflect"]:
                logger.warning(f"[반영 뒤 새 글] {ymd}: GCS 에 이미 반영한 날(gcs {entry.get('gcs')})에 일자 파일에 없는 글 "
                               f"{len(day['new_after_reflect'])}건이 있습니다. 파일·상태는 바꾸지 않습니다: "
                               f"{day['new_after_reflect']}")
            continue

        try:
            existing = _read_day_file(file_path)
            merged = existing or []
            if new_posts:
                merged = merge_user_posts(existing or [], new_posts)
                write_json_atomic(file_path, {"data": merged})
        except (OSError, PostsFormatError) as e:
            day["error"] = f"일자 파일을 쓰지 못함: {e}"
            logger.error(f"  {ymd}: 기존 일자 파일을 읽거나 쓰지 못해 덮어쓰지 않고 상태도 쓰지 않습니다: {file_path} ({e})")
            continue
        if new_posts or existing is not None:
            day.update(posts=len(merged), file=relative)

        if ymd in complete_set:
            new_entry = tsh.make_state_entry(tsh.STATUS_OK if merged else tsh.STATUS_EMPTY, len(merged), tsh.GCS_NONE,
                                             updated_at, include_replies=include_replies)
            new_entry["source"] = STATE_SOURCE_FX_PROFILE
            if not _same_entry(entry, new_entry):
                state[ymd] = new_entry
            day["state"] = state[ymd]["status"]
        elif ymd in selection.blocked_ymds and entry is not None:
            del state[ymd]
            day["state"] = None
            day["note"] = "검사에 걸린 글이 있어 예전 상태 항목(gcs none)을 지움"
            logger.warning(f"  {ymd}: 검사에 걸린 글이 있어 예전 상태 항목(gcs none)을 지웁니다.")

    if state != original:
        tsh.save_state(path, user, state)
    return days


# ============================================================
# by-profile: 실행
# ============================================================

def _fmt_ts(timestamp, fmt: str = "%m-%d %H:%M"):
    """로그용 시각 글자. None 이면 "-", 시각으로 바꿀 수 없는 값이면 "?" (표시용이라 판정에 쓰지 않는다)"""
    if timestamp is None:
        return "-"
    try:
        return dt.datetime.fromtimestamp(timestamp, tz=dt.timezone.utc).strftime(fmt)
    except (ValueError, OverflowError, OSError, TypeError):
        return "?"


def _iso_ts(timestamp):
    """보고서용 시각 글자. None 이거나 시각으로 바꿀 수 없는 값이면 None"""
    if timestamp is None:
        return None
    try:
        return tsh.format_utc(dt.datetime.fromtimestamp(timestamp, tz=dt.timezone.utc))
    except (ValueError, OverflowError, OSError, TypeError):
        return None


def _chain_top(pages: list):
    """쪽 묶음의 위쪽 끝 = 1쪽을 요청한 시각 (그 뒤에 쓴 글은 이 쪽 묶음에 없음). 쪽이 없으면 None"""
    return _parse_utc_text(pages[0].fetched_at) if pages else None


def _trailing_empty_pages(pages: list) -> int:
    count = 0
    for page in reversed(pages):
        if page.results:
            break
        count += 1
    return count


def _stop_before_request(pages: list, start_ts: int):
    """
    저장한 쪽만 보고 요청 전에 멈춰야 하는지 정합니다 (계획서 3.1.8 의 루프 2~5단계).
    :return: (중단 사유 또는 None, 다음에 요청할 cursor). 쪽이 없으면 (None, None) — 1쪽부터 받는다
    """
    if order_violation_page(pages) is not None:
        return STOP_ORDER_VIOLATION, None
    if _trailing_empty_pages(pages) >= MAX_CONSECUTIVE_EMPTY_PAGES:
        return STOP_CONSECUTIVE_EMPTY, None
    if not pages:
        return None, None
    cursor = pages[-1].bottom_cursor
    if cursor is None:
        return STOP_END_OF_LIST, None
    used = {page.cursor_in for page in pages} | {page.bottom_cursor for page in pages[:-1]}
    if cursor in used:
        return STOP_CURSOR_REPEAT, None
    bound = coverage_bound(pages)
    if bound is not None and bound < start_ts:
        return STOP_REACHED_START, None
    return None, cursor


STOP_MESSAGES = {
    STOP_REACHED_START: "시작일까지 받았습니다.",
    STOP_END_OF_LIST: "목록 끝(cursor 없음)에 닿았습니다. 완료 경계보다 오래된 날은 받지 못한 날로 남깁니다.",
    STOP_MAX_REQUESTS: "요청 한도(--max-requests)에 닿아 멈춥니다. 같은 명령을 다시 실행하면 이어서 받습니다.",
    STOP_REQUEST_FAILED: "요청이 실패해 멈춥니다. 같은 cursor 를 다시 요청하지 않습니다. "
                         "서비스 상태를 확인한 뒤 같은 명령으로 이어서 받으세요.",
    STOP_ACCOUNT_NOT_FOUND: "계정 글 목록이 없다는 응답(계정 없음·비공개·정지로 봄)이라 멈춥니다. 계정 이름을 확인하세요.",
    STOP_CONSECUTIVE_EMPTY: f"빈 쪽이 {MAX_CONSECUTIVE_EMPTY_PAGES}번 이어져 멈춥니다. cursor 가 만료됐을 수 있습니다. "
                            f"쪽 파일을 확인한 뒤 --restart 여부를 정하세요.",
    STOP_CURSOR_REPEAT: "다음 cursor 가 앞에서 쓴 cursor 와 같아 멈춥니다. 쪽 파일을 확인한 뒤 --restart 여부를 정하세요.",
    STOP_ORDER_VIOLATION: "어떤 쪽의 가장 늦은 글이 앞 쪽들의 완료 경계보다 늦습니다(정렬 가정이 깨졌거나 cursor 가 "
                          "1쪽으로 돌아감). 쪽 파일을 확인한 뒤 --restart 여부를 정하세요.",
    STOP_SIGNAL: "종료 신호로 멈춥니다.",
}


def _log_page(page: ProfilePage, user: str, pages: list):
    statuses = [status for status in page.results if isinstance(status, dict)]
    odd = len(page.results) - len(statuses)   # 응답 형식이 다른 항목 (dict 가 아님). 종류를 세지 않고 건수만 남긴다
    kinds = Counter(classify_status(status, user) for status in statuses)
    times = [status_bound_time(status) for status in statuses]   # 완료 경계와 같은 시각으로 보여 준다
    times = [timestamp for timestamp in times if timestamp is not None]
    span = f" {_fmt_ts(min(times))} ~ {_fmt_ts(max(times))}" if times else ""
    odd_text = f", 형식이 다른 항목 {odd}" if odd else ""
    logger.info(f"[p{page.number:04d}] 받음 {len(page.results)}건 (본인 글 {kinds[KIND_OWN]}, 답글 {kinds[KIND_REPLY]}, "
                f"다른 계정 {kinds[KIND_OTHER_AUTHOR]}, 리포스트 {kinds[KIND_REPOST]}{odd_text}){span}, "
                f"완료 경계 {_fmt_ts(coverage_bound(pages), '%m-%d %H:%MZ')}")


def _estimate_remaining_pages(pages: list, start_ts: int):
    """
    시작일에 닿을 때까지 더 받아야 할 쪽 수 추정 (저장한 쪽의 평균 기간으로 나눈 값).
    쪽이 2개 미만이거나 기간을 계산할 수 없으면 None (알 수 없음). 이미 닿았으면 0.
    """
    bound = coverage_bound(pages)
    first = next((page_upper_bound(page.results) for page in pages if page_upper_bound(page.results) is not None), None)
    if bound is not None and bound < start_ts:
        return 0
    if len(pages) < 2 or bound is None or first is None or first <= bound:
        return None
    average = (first - bound) / (len(pages) - 1)
    return math.floor((bound - start_ts) / average) + 1


def _processing_error_text(item: dict) -> str:
    """안전망에 걸린 글 묶음의 한 줄 설명 (예외 이름·메시지 앞부분·건수·글 id 표본. 글 본문은 없음)"""
    ids = f", 글 id {item['post_ids']}" if item["post_ids"] else ""
    return f"{item['error']}: {item['message']} ({item['count']}건{ids})"


def _log_processing_errors(selection: PostSelection):
    """글 처리 중 예상하지 못한 예외가 난 글이 있으면 WARNING 으로 남긴다 (그런 글이 하나라도 있으면 다 받은 날을 인정하지 않음)"""
    if not selection.processing_errors:
        return
    logger.warning(f"  글 처리 중 예상하지 못한 예외가 난 글이 {selection.counts['processing_error']}건 있어 이번 실행은 "
                   f"다 받은 날을 인정하지 않습니다 (다른 글의 처리는 계속함).")
    for item in selection.processing_errors:
        logger.warning(f"    {_processing_error_text(item)}")


def preview_by_profile(user: str, dates: list, out_dir: str, include_replies: bool = False,
                       max_requests: int = DEFAULT_MAX_REQUESTS) -> RunSummary:
    """
    미리보기: 조회기를 만들지 않고 요청·쓰기를 하지 않습니다(출력 폴더도 만들지 않음).
    저장한 쪽이 있으면 같은 계산을 메모리에서만 해 로그로 남깁니다.
    :raise ProfileSetupError: 실행했을 때 요청 전에 멈출 출력 폴더 문제 (쪽이 이어지지 않음, 답글 설정 다름, 쪽은 있는데 meta 없음 등)
    """
    meta = load_profile_meta(out_dir, user)
    check_profile_setup(out_dir, user, include_replies, meta)
    pages = load_pages(out_dir, user)
    start_ts, end_ts = _day_start_ts(dates[0]), _day_start_ts(dates[-1]) + DAY_SECONDS
    selection = select_posts([s for page in pages for s in page.results], user, start_ts, end_ts, include_replies)
    bound = coverage_bound(pages)
    chain_top = _chain_top(pages)
    complete = complete_ymds(dates, bound, chain_top, selection.blocked_ymds, selection.unknown_time)
    stop_reason, _ = _stop_before_request(pages, start_ts)
    remaining = None if stop_reason else _estimate_remaining_pages(pages, start_ts)
    if stop_reason:
        will_request = 0
    else:
        will_request = min(remaining, max_requests) if remaining is not None else max_requests
    minutes = will_request * sum(DEFAULT_DELAY_RANGE) / 2 / 60

    logger.info(f"by-profile (미리보기): 계정 {user}, 기간 {dates[0]} ~ {dates[-1]} ({len(dates)}일), 출력 폴더 {out_dir}, "
                f"답글 {'포함' if include_replies else '제외'}")
    if pages:
        logger.info(f"  저장한 쪽 {len(pages)}, 1쪽 받은 시각 {pages[0].fetched_at}, "
                    f"지금 완료 경계 {_iso_ts(bound) or '없음'}, 고른 글 {len(selection.posts)}건")
        if complete:
            logger.info(f"  다 받은 날 {len(complete)}일 ({complete[0]} ~ {complete[-1]})")
        else:
            logger.info("  다 받은 날 없음")
    else:
        logger.info("  저장한 쪽 없음. --execute 로 실행하면 1쪽부터 받습니다.")
    _log_processing_errors(selection)
    if stop_reason == STOP_REACHED_START:
        logger.info("  시작일까지 받았습니다. --execute 로 실행하면 요청하지 않고 일자 파일·상태 파일만 다시 만듭니다.")
    elif stop_reason:
        logger.warning(f"  --execute 로 실행해도 요청하지 않고 멈춥니다 (사유 {stop_reason}). {STOP_MESSAGES[stop_reason]}")
    else:
        logger.info(f"  더 받아야 합니다. 남은 쪽 추정 {remaining if remaining is not None else '알 수 없음'}")
    logger.info(f"  --execute 로 실행하면 요청 최대 {will_request}회 (--max-requests {max_requests}, 간격 "
                f"{DEFAULT_DELAY_RANGE[0]:g}~{DEFAULT_DELAY_RANGE[1]:g}초 기준 약 {minutes:.1f}분)")
    report = {
        "mode": "preview", "command": "by-profile", "user": user, "start_ymd": dates[0], "end_ymd": dates[-1],
        "include_replies": bool(include_replies),
        "pages": {"saved": len(pages), "chain_started_at": pages[0].fetched_at if pages else None},
        "coverage": {"bound": _iso_ts(bound), "complete_days": len(complete),
                     "first_complete": complete[0] if complete else None,
                     "last_complete": complete[-1] if complete else None},
        "stop_reason": stop_reason, "remaining_pages": remaining, "will_request": will_request,
        "totals": dict(selection.counts), "processing_errors": selection.processing_errors,
    }
    return RunSummary(exit_code=0, stop_reason=stop_reason, report=report)


def run_by_profile(user: str, dates: list, out_dir: str, client, execute: bool = False,
                   include_replies: bool = False, expect_lang: str = None, restart: bool = False,
                   max_requests: int = DEFAULT_MAX_REQUESTS, stop_requested=lambda: False,
                   args: dict = None, now=None) -> RunSummary:
    """
    계정 글 목록을 cursor 로 넘겨 받아 지정 기간의 본인 글을 일자 파일에 쓰고, 다 받은 날만 상태 파일에 적습니다.
    (execute=False 이면 preview_by_profile)
    - 받은 쪽은 받자마자 저장하고 그 뒤에 중단 조건을 본다. 다시 실행하면 저장한 쪽은 요청하지 않는다.
    - 요청 전에 차례로 확인: 종료 신호 -> 정렬 가정 깨짐·빈 쪽 연속 -> 목록 끝 -> cursor 되풀이 -> 시작일 도달 -> 요청 한도
    - 요청 실패·계정 없음은 같은 cursor 를 다시 요청하지 않고 바로 멈춘다.
    - 루프가 어떻게 끝나든(처리하지 않은 예외 제외) 저장한 쪽 전체로 고르기 -> 완료 경계 -> 다 받은 날 -> 파일 쓰기 -> 보고서.
    - 종료 코드: 종료 코드 1 인 중단 사유(PROFILE_BAD_STOPS), check_failed·duplicate_conflict, unknown_time,
      글 처리 중 예상하지 못한 예외(processing_error. unknown_time 과 같이 다 받은 날을 인정하지 않음), 일자 파일 오류 중
      하나라도 있으면 1, 아니면 0
    :param now: 현재 시각(UTC datetime)을 돌려주는 함수. None 이면 utc_now. 쪽 fetched_at·상태 updated_at·보고서 이름에 쓴다
    :raise ProfileSetupError: 요청 전 출력 폴더 문제 (답글 설정 다름, 쪽은 있는데 meta 없음, 쪽이 이어지지 않음,
                              --restart 를 미리보기에서 씀)
    """
    if not dates:
        raise ValueError("일자 목록이 비었습니다.")
    if not execute:
        if restart:
            raise ProfileSetupError("--restart 는 --execute 와 함께만 쓸 수 있습니다.")
        return preview_by_profile(user, dates, out_dir, include_replies=include_replies, max_requests=max_requests)
    now = now or utc_now

    # 1. 요청 전 검사와 --restart
    started_at = tsh.format_utc(now())
    meta = load_profile_meta(out_dir, user)
    check_profile_setup(out_dir, user, include_replies, meta)
    restarted_from = None
    if restart:
        archived = archive_pages(out_dir, user, now())
        meta = meta or _new_profile_meta(user, include_replies, now())
        if archived:
            restarted_from = os.path.relpath(archived, out_dir)
            meta["restarts"].append({"archived_at": tsh.format_utc(now()), "archived_to": restarted_from,
                                     "chain_started_at": meta.get("chain_started_at")})
            logger.info(f"--restart: 저장한 쪽을 {archived} 로 옮기고 1쪽부터 새로 받습니다. (일자 파일·상태 파일은 그대로)")
        meta["chain_started_at"] = None
        save_profile_meta(out_dir, user, meta)

    # 2. 저장한 쪽
    pages = load_pages(out_dir, user)
    if meta is None:
        # 쪽 파일이 있는데 meta 가 없는 폴더는 check_profile_setup 이 이미 막았으므로 여기서는 쪽이 없다 (1쪽을 받을 때 채움)
        meta = _new_profile_meta(user, include_replies, now())
        save_profile_meta(out_dir, user, meta)
    pages_before = len(pages)
    start_ts, end_ts = _day_start_ts(dates[0]), _day_start_ts(dates[-1]) + DAY_SECONDS
    logger.info(f"by-profile (실행): 계정 {user}, 기간 {dates[0]} ~ {dates[-1]} ({len(dates)}일), 출력 폴더 {out_dir}, "
                f"답글 {'포함' if include_replies else '제외'}, 저장한 쪽 {pages_before}")

    # 3. 루프
    summary = RunSummary()
    requests_made = 0
    fetched = 0
    while True:
        if stop_requested():
            summary.stop_reason = STOP_SIGNAL
            break
        stop_reason, cursor = _stop_before_request(pages, start_ts)
        if stop_reason:
            summary.stop_reason = stop_reason
            break
        if requests_made >= max_requests:
            summary.stop_reason = STOP_MAX_REQUESTS
            break
        requested_at = now()
        result = client.fetch_page(user, cursor)
        requests_made += 1
        number = len(pages) + 1
        if result.kind == FETCH_ERROR:
            summary.stop_reason = STOP_REQUEST_FAILED
            logger.error(f"[p{number:04d}] 요청 실패 ({result.detail})")
            break
        if result.kind == FETCH_NOT_FOUND:
            summary.stop_reason = STOP_ACCOUNT_NOT_FOUND
            logger.error(f"[p{number:04d}] 계정 없음으로 보이는 응답 ({result.detail})")
            break
        page = ProfilePage(number=number, cursor_in=cursor, fetched_at=tsh.format_utc(requested_at),
                           http_status=result.http_status, body=result.body)
        save_page(out_dir, user, page)
        pages.append(page)
        fetched += 1
        if number == 1:
            meta["chain_started_at"] = page.fetched_at
            save_profile_meta(out_dir, user, meta)
        _log_page(page, user, pages)

    if summary.stop_reason in PROFILE_BAD_STOPS:
        logger.error(STOP_MESSAGES[summary.stop_reason])
    else:
        logger.info(STOP_MESSAGES[summary.stop_reason])

    # 4. 고르기 -> 완료 경계 -> 다 받은 날 -> 파일 쓰기
    selection = select_posts([s for page in pages for s in page.results], user, start_ts, end_ts, include_replies)
    bound = coverage_bound(pages)
    chain_top = _chain_top(pages)
    complete = complete_ymds(dates, bound, chain_top, selection.blocked_ymds, selection.unknown_time)
    days = write_profile_outputs(out_dir, user, dates, selection, complete, include_replies, now())
    not_covered = not_covered_ranges(dates, bound, chain_top, selection.blocked_ymds, selection.unknown_time,
                                     complete)

    for item in selection.check_failed:
        label = item["url"] or f"(글 id 형식이 잘못됨: {item['post_id']})"   # id 형식 오류 글은 url 을 만들 수 없다
        logger.warning(f"  검사에 걸림 {label} ({item['ymd']}) 사유 {item['reasons']} (쓰지 않음, 그 날은 다 받은 날로 보지 않음)")
    for item in selection.duplicate_conflicts:
        logger.warning(f"  같은 글이 두 번 나왔는데 내용이 다릅니다: {item['url']} ({item['ymd']}, 그 날은 다 받은 날로 보지 않음)")
    if selection.counts["unknown_time"]:
        logger.warning(f"  작성 시각을 알 수 없는 글이 {selection.counts['unknown_time']}건 있어 이번 실행은 다 받은 날을 "
                       f"인정하지 않습니다.")
    _log_processing_errors(selection)
    lang_counts = Counter()
    lang_unexpected = []
    for post in selection.posts:
        lang = selection.lang_by_url.get(post["url"])
        lang_counts[lang if isinstance(lang, str) else "null"] += 1
        if expect_lang and lang != expect_lang:
            lang_unexpected.append(post["url"])
            logger.warning(f"  [주의] lang={lang} 인 글입니다. 원문인지 확인하세요: {post['url']}")

    # 5. 종료 코드와 보고서
    day_errors = [day for day in days if day["error"]]
    warnings = []
    if summary.stop_reason in PROFILE_BAD_STOPS:
        warnings.append(f"{summary.stop_reason}: {STOP_MESSAGES[summary.stop_reason]}")
    for day in days:
        if day["new_after_reflect"]:
            warnings.append(f"[반영 뒤 새 글] {day['ymd']}: {day['new_after_reflect']}")
        if day["error"]:
            warnings.append(f"{day['ymd']}: {day['error']}")
    if selection.counts["unknown_time"]:
        warnings.append(f"unknown_time: 작성 시각을 알 수 없는 글 {selection.counts['unknown_time']}건")
    for item in selection.processing_errors:
        warnings.append(f"processing_error: 글 처리 중 예상하지 못한 예외 {_processing_error_text(item)}")
    stopped_badly = summary.stop_reason in PROFILE_BAD_STOPS
    has_blocking = selection.counts["check_failed"] or selection.counts["duplicate_conflict"]
    summary.exit_code = 1 if stopped_badly or has_blocking or selection.unknown_time or day_errors else 0
    summary.report = {
        "mode": "execute",
        "command": "by-profile",
        "started_at": started_at,
        "finished_at": tsh.format_utc(now()),
        "args": args or {},
        "out_dir": out_dir,
        "user": user,
        "start_ymd": dates[0],
        "end_ymd": dates[-1],
        "include_replies": bool(include_replies),
        "expect_lang": expect_lang,
        "stop_reason": summary.stop_reason,
        "exit_code": summary.exit_code,
        "requests": requests_made,
        "pages": {"before": pages_before, "fetched": fetched, "total": len(pages),
                  "chain_started_at": pages[0].fetched_at if pages else None, "restarted_from": restarted_from},
        "coverage": {"bound": _iso_ts(bound), "chain_top": tsh.format_utc(chain_top) if chain_top else None,
                     "complete_days": len(complete), "first_complete": complete[0] if complete else None,
                     "last_complete": complete[-1] if complete else None},
        "not_covered": not_covered,
        "days": days,
        "totals": {**{key: selection.counts[key] for key in SELECTION_COUNT_KEYS},
                   "lang_counts": dict(lang_counts), "lang_unexpected": len(lang_unexpected)},
        "check_failed": selection.check_failed,
        "duplicate_conflicts": selection.duplicate_conflicts,
        "processing_errors": selection.processing_errors,
        "lang_unexpected": lang_unexpected,
        "warnings": warnings,
    }
    # 빈 파일로 자리를 잡은 뒤 임시 파일 교체로 내용을 쓴다 (같은 초의 다른 실행 보고서를 덮어쓰지 않음)
    summary.report_path = reserve_report_path(out_dir, now(), command="by-profile")
    write_json_atomic(summary.report_path, summary.report)

    not_complete = len(dates) - len(complete)
    complete_text = f"{len(complete)}일" + (f" ({complete[0]} ~ {complete[-1]})" if complete else "")
    ranges_text = [f"{item['from']}~{item['to']} {item['reason']}" for item in not_covered]
    log = logger.warning if not_complete or has_blocking else logger.info
    logger.info("=" * 50)
    log(f"by-profile (실행) 종료: 요청 {requests_made}회, 쪽 {len(pages)}(이번 {fetched}), 고른 글 {len(selection.posts)}건, "
        f"다 받은 날 {complete_text}, 받지 못한 날 {not_complete}일 {ranges_text}, "
        f"검사에 걸림 {selection.counts['check_failed']}건, 종료 사유 {summary.stop_reason}, "
        f"실행 보고서 {summary.report_path} (종료 코드 {summary.exit_code})")
    if lang_unexpected:
        logger.warning(f"  lang 이 {expect_lang} 이 아닌 글 {len(lang_unexpected)}건: {lang_unexpected}")
    return summary


# ============================================================
# verify-screen: 표본 읽기 (화면 읽기·브라우저·대조는 tweet_screen_verify.py)
# ============================================================

# verify-screen 옵션의 상한·기본값. tweet_screen_verify 의 SCREEN_MAX_URLS, DEFAULT_SCREEN_DELAY_RANGE, SCREEN_MAX_DELAY_SECONDS,
# DEFAULT_BROWSER_LANG 과 같아야 한다(테스트가 확인). 인자 해석(build_parser)이 by-url·by-profile 실행 때 tweet_screen_verify 를
# import 하지 않게 복사해 둔다. 상한·하한 검사는 tweet_screen_verify 의 값·함수로 한다(_main_verify_screen, run_verify_screen).
VERIFY_SCREEN_MAX_URLS = 10
VERIFY_SCREEN_DELAY_RANGE = (20.0, 30.0)
VERIFY_SCREEN_MAX_DELAY_SECONDS = 3600.0
VERIFY_SCREEN_LANG = "en-US"
SCREENS_DIR_NAME = "screens"                       # --save-html: {source-dir}/screens/{글 id}.html
POSTS_FILE_PATTERN = re.compile(r"^(.+)_posts\.json$")


class ScreenSampleError(ValueError):
    """verify-screen URL 파일 문제 (형식이 잘못된 줄, 글 URL 없음, 표본 수 초과). _main_verify_screen 이 인자 오류로 바꾼다"""


def _sample_days(post_id: str) -> list:
    """
    저장 글을 찾을 일자 폴더 이름 (글 id 로 계산한 작성 시각의 UTC 날짜, yyyymmdd).
    저장 파일의 일자는 created_timestamp 기준이고 글 id 시각과 1초까지 어긋날 수 있으므로, 1초 앞뒤가 다른 날이면 그 날도 본다.
    """
    when = created_at_from_post_id(post_id)
    days = []
    for offset in (0, -MAX_TIME_DIFF_SECONDS, MAX_TIME_DIFF_SECONDS):
        ymd = (when + dt.timedelta(seconds=offset)).strftime("%Y%m%d")
        if ymd not in days:
            days.append(ymd)
    return days


def find_stored_post(source_dir: str, user: str, post_id: str) -> tuple:
    """
    출력 폴더에서 저장 글을 찾습니다. 일자 폴더는 글 id 로 계산한 UTC 날짜이고, 그 폴더의 {user}_posts.json 을 먼저 보고
    없으면 파일 이름의 계정을 대소문자 무시로 맞춥니다(by-url 은 응답 표기, by-profile 은 --user 표기로 쓰기 때문).
    읽지 못하거나 형식이 다른 파일은 경고하고 건너뜁니다.
    :return: (저장 형식 글 또는 None, source_dir 기준 상대 경로 또는 None)
    """
    for ymd in _sample_days(post_id):
        day_dir = os.path.join(source_dir, ymd)
        if not os.path.isdir(day_dir):
            continue
        exact = f"{user}_posts.json"
        names = [exact] if os.path.isfile(os.path.join(day_dir, exact)) else []
        try:
            listed = sorted(os.listdir(day_dir))
        except OSError as e:
            logger.warning(f"  일자 폴더를 읽지 못했습니다: {day_dir} ({e})")
            listed = []
        for name in listed:
            match = POSTS_FILE_PATTERN.match(name)
            if match and name != exact and match.group(1).lower() == user.lower():
                names.append(name)
        for name in names:
            path = os.path.join(day_dir, name)
            try:
                with open(path, "rb") as f:
                    posts = parse_posts_bytes(f.read())
            except (OSError, PostsFormatError) as e:
                logger.warning(f"  일자 파일을 읽지 못해 건너뜁니다: {path} ({e})")
                continue
            for post in posts:
                if str(post.get("id")) == post_id:
                    return post, os.path.relpath(path, source_dir)
    return None, None


def _profile_reply_index(source_dir: str) -> dict:
    """
    {source_dir}/profile/*/pages/p*.json 의 글 id -> 답글 여부(replying_to 가 비어 있지 않은 dict, _has_marker 기준).
    같은 글 id 가 여러 쪽에 나오면 하나라도 답글이면 답글로 봅니다. 읽지 못하거나 형식이 다른 쪽 파일은 경고하고 건너뜁니다.
    """
    index = {}
    profile_root = os.path.join(source_dir, PROFILE_DIR_NAME)
    if not os.path.isdir(profile_root):
        return index
    try:
        user_dirs = sorted(os.listdir(profile_root))
    except OSError as e:
        logger.warning(f"  profile 폴더를 읽지 못해 답글 여부를 확인하지 못합니다: {profile_root} ({e})")
        return index
    for user_dir in user_dirs:
        pages_dir = os.path.join(profile_root, user_dir, PAGES_DIR_NAME)
        if not os.path.isdir(pages_dir):
            continue
        try:
            page_names = sorted(os.listdir(pages_dir))
        except OSError as e:
            logger.warning(f"  쪽 폴더를 읽지 못해 답글 여부 확인에서 뺍니다: {pages_dir} ({e})")
            continue
        for name in page_names:
            if not PAGE_FILE_PATTERN.match(name):
                continue
            path = os.path.join(pages_dir, name)
            try:
                with open(path, "r", encoding="utf-8") as f:
                    obj = json.load(f)
            except (OSError, UnicodeDecodeError, ValueError) as e:
                logger.warning(f"  쪽 파일을 읽지 못해 답글 여부 확인에서 뺍니다: {path} ({e})")
                continue
            body = obj.get("body") if isinstance(obj, dict) else None
            results = body.get("results") if isinstance(body, dict) else None
            if not isinstance(results, list):
                logger.warning(f"  쪽 파일 형식이 달라 답글 여부 확인에서 뺍니다 (body.results): {path}")
                continue
            for status in results:
                if not isinstance(status, dict):
                    continue
                status_id = _normalize_post_id(status.get("id"))
                if status_id is not None:
                    index[status_id] = index.get(status_id, False) or _has_marker(status, "replying_to")
    return index


def find_is_reply(source_dir: str, post_id: str, profile_index: dict = None):
    """
    글이 답글인지 원본으로 판정합니다. raw/{글 id}.json(by-url 응답 원본)을 먼저 보고, 없으면 profile/*/pages/*.json
    (by-profile 쪽 원본)에서 그 글 id 를 찾습니다. 답글 기준은 by-profile 과 같은 _has_marker(status, "replying_to") 입니다.
    :param profile_index: _profile_reply_index 결과 (여러 글을 볼 때 쪽 파일을 한 번만 읽으려고 넘김). None 이면 여기서 만든다
    :return: True(답글)/False(답글 아님)/None(원본이 없어 모름)
    """
    # 이 함수는 요청하지 않으므로 깨진 원본 경고에 by-url 의 "다시 받습니다" 대신 verify-screen 의 동작을 적는다
    status = load_raw_status(raw_path(source_dir, post_id), fallback_note="답글 여부 확인에서 뺍니다")
    if status is not None and str(status.get("id")) == post_id:
        return _has_marker(status, "replying_to")
    if profile_index is None:
        profile_index = _profile_reply_index(source_dir)
    return profile_index.get(post_id)


def load_screen_samples(urls_file: str, source_dir: str) -> list:
    """
    verify-screen 표본을 읽습니다. URL 파일은 by-url 과 같은 형식(load_url_targets)입니다.
    :return: tweet_screen_verify.ScreenSample 목록 (URL 파일 순서)
    :raise OSError, UnicodeDecodeError: URL 파일을 읽지 못할 때
    :raise ScreenSampleError: 형식이 잘못된 줄이 있거나, 글 URL 이 없거나, SCREEN_MAX_URLS 건을 넘을 때 (저장 글을 찾기 전에 확인)
    """
    # by-url·by-profile 실행 경로에 들어가지 않도록 verify-screen 에서만 import 한다
    from src.services import tweet_screen_verify as tsv

    loaded = load_url_targets(urls_file)
    if loaded.invalid:
        for item in loaded.invalid:
            logger.error(f"  형식이 잘못된 줄 {item['line_no']}: {item['line']} ({item['reason']})")
        raise ScreenSampleError(f"URL 파일에 형식이 잘못된 줄이 {len(loaded.invalid)}개 있습니다. 고친 뒤 다시 실행하세요.")
    if not loaded.targets:
        raise ScreenSampleError("URL 파일에 글 URL 이 없습니다.")
    if len(loaded.targets) > tsv.SCREEN_MAX_URLS:
        raise ScreenSampleError(f"verify-screen 표본은 한 번에 {tsv.SCREEN_MAX_URLS}건까지입니다 "
                                f"(URL 파일 {len(loaded.targets)}건). 나눠서 실행하세요.")
    logger.info(f"URL 파일: 표본 {len(loaded.targets)}건 (같은 글이라 무시한 줄 {loaded.duplicates}개)")
    profile_index = _profile_reply_index(source_dir)
    samples = []
    for target in loaded.targets:
        stored, stored_file = find_stored_post(source_dir, target.user, target.post_id)
        samples.append(tsv.ScreenSample(url=target.url, post_id=target.post_id, user=target.user, stored=stored,
                                        stored_file=stored_file,
                                        is_reply=find_is_reply(source_dir, target.post_id, profile_index)))
    return samples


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

    p_prof = sub.add_parser("by-profile", help="계정 글 목록에서 지정 기간의 본인 글 받기 (--execute 를 줘야 요청하고 씀)")
    p_prof.add_argument("--user", required=True, help="계정 하나 (일자 파일·상태 파일 이름에 이 표기를 그대로 씀)")
    p_prof.add_argument("--start-ymd", required=True, help="시작일 (yyyymmdd, UTC, 포함)")
    p_prof.add_argument("--end-ymd", required=True, help="종료일 (yyyymmdd, UTC, 포함, UTC 어제까지)")
    p_prof.add_argument("--out-dir", required=True,
                        help="출력 폴더 ({yyyymmdd}/{user}_posts.json, state/, profile/, reports/). 계정·용도마다 새 폴더 권장")
    p_prof.add_argument("--execute", action="store_true", help="요청하고 파일을 씀 (없으면 미리보기)")
    p_prof.add_argument("--include-replies", action="store_true",
                        help="답글(자기 답글 포함)도 넣음 (기본 제외. 출력 폴더마다 고정)")
    p_prof.add_argument("--expect-lang", default=None,
                        help="이 lang 이 아닌 글을 경고·보고서에 표시 (쓰기는 함. 예: ja)")
    p_prof.add_argument("--restart", action="store_true",
                        help="저장한 쪽을 profile/{user}/archived/ 로 옮기고 1쪽부터 새로 받음 (--execute 와 함께만)")
    p_prof.add_argument("--max-requests", type=_positive_int, default=DEFAULT_MAX_REQUESTS,
                        help=f"한 번 실행의 최대 요청 수 (기본 {DEFAULT_MAX_REQUESTS})")
    p_prof.add_argument("--delay-min", type=float, default=DEFAULT_DELAY_RANGE[0],
                        help=f"요청 간 최소 대기(초, {MIN_DELAY_SECONDS:g} 이상, 기본 {DEFAULT_DELAY_RANGE[0]:g})")
    p_prof.add_argument("--delay-max", type=float, default=DEFAULT_DELAY_RANGE[1],
                        help=f"요청 간 최대 대기(초, 기본 {DEFAULT_DELAY_RANGE[1]:g})")
    p_prof.add_argument("--timeout", type=float, default=REQUEST_TIMEOUT,
                        help=f"요청 한 번의 응답 대기 시간(초, 기본 {REQUEST_TIMEOUT})")

    p_scr = sub.add_parser("verify-screen",
                           help=f"로그인 없는 X 글 화면으로 저장 본문을 표본 대조 (최대 {VERIFY_SCREEN_MAX_URLS}건, "
                                f"--execute 를 줘야 화면을 엶)")
    p_scr.add_argument("--urls-file", required=True,
                       help=f"한 줄에 글 URL 하나 (by-url 과 같은 형식, {VERIFY_SCREEN_MAX_URLS}건 이하)")
    p_scr.add_argument("--source-dir", required=True,
                       help="저장 본문을 찾을 by-url·by-profile 출력 폴더 (보고서는 그 안의 reports/, --save-html 은 screens/)")
    p_scr.add_argument("--execute", action="store_true", help="화면을 열어 대조 (없으면 미리보기: 브라우저 없음)")
    p_scr.add_argument("--lang", default=VERIFY_SCREEN_LANG,
                       help=f"브라우저 언어 (기본 {VERIFY_SCREEN_LANG})")
    p_scr.add_argument("--delay-min", type=float, default=VERIFY_SCREEN_DELAY_RANGE[0],
                       help=f"화면 사이 최소 대기(초, {VERIFY_SCREEN_DELAY_RANGE[0]:g} 이상, "
                            f"기본 {VERIFY_SCREEN_DELAY_RANGE[0]:g})")
    p_scr.add_argument("--delay-max", type=float, default=VERIFY_SCREEN_DELAY_RANGE[1],
                       help=f"화면 사이 최대 대기(초, {VERIFY_SCREEN_MAX_DELAY_SECONDS:g} 이하, "
                            f"기본 {VERIFY_SCREEN_DELAY_RANGE[1]:g})")
    p_scr.add_argument("--save-html", action="store_true",
                       help="화면 HTML 을 {source-dir}/screens/{글 id}.html 로 저장 (사람이 볼 때)")
    return parser


def main(argv=None, client=None, browser_factory=None) -> int:
    """
    명령줄 진입점. 하위 명령마다 _main_by_url, _main_by_profile, _main_verify_screen 으로 나눕니다.
    :param client: 조회기를 바꿔 끼울 때 (테스트). by-url 은 FxStatusClient, by-profile 은 FxProfileClient 자리
    :param browser_factory: verify-screen 의 브라우저를 바꿔 끼울 때 (테스트). 인자 없이 불러 open(url)·close() 가 있는 객체를
                            돌려주는 함수. None 이면 tweet_screen_verify.NoLoginBrowser(lang=--lang)
    """
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "by-profile":
        return _main_by_profile(parser, args, client)
    if args.command == "verify-screen":
        return _main_verify_screen(parser, args, browser_factory)
    return _main_by_url(parser, args, client)


def _main_by_url(parser, args, client) -> int:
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


def is_history_work_dir(path: str) -> bool:
    """
    path 가 과거 일자 수집기(tweet_scrapper_history)의 작업 폴더 자체이거나 그 안쪽 폴더인지 판정합니다.
    by-profile 이 그 폴더의 일자 파일·상태 파일(source 표시)을 건드리지 못하게 막는 데 씁니다.
    realpath 로 정규화하므로 상대 경로, 끝의 '/', 심볼릭 링크도 같은 폴더로 봅니다.
    이름만 비슷한 형제 폴더(예: tweet_history_x)는 아니라고 봅니다.
    WORK_DIR 은 호출 시점에 읽습니다 (테스트가 바꿀 수 있게).
    """
    work_dir = os.path.realpath(tsh.WORK_DIR)
    target = os.path.realpath(path)
    try:
        return os.path.commonpath([work_dir, target]) == work_dir
    except ValueError:
        return False


def _main_by_profile(parser, args, client) -> int:
    if not USERNAME_PATTERN.match(args.user):
        parser.error(f"--user 는 계정 이름 형식(영문·숫자·밑줄 1~15자, @ 없이)이어야 합니다: {args.user}")
    try:
        dates = tsh.build_dates(args.start_ymd, args.end_ymd, utc_now().date())
    except ValueError as e:
        parser.error(str(e))
    if args.delay_min < MIN_DELAY_SECONDS or args.delay_min > args.delay_max:
        parser.error(f"--delay-min 은 {MIN_DELAY_SECONDS:g} 이상이고 --delay-max 보다 클 수 없습니다.")
    if args.timeout <= 0:
        parser.error("--timeout 은 0 보다 커야 합니다.")
    if args.restart and not args.execute:
        parser.error("--restart 는 --execute 와 함께만 쓸 수 있습니다.")
    if args.expect_lang is not None and not args.expect_lang.strip():
        parser.error("--expect-lang 이 비었습니다.")
    if is_history_work_dir(args.out_dir):
        parser.error(f"--out-dir 로 과거 일자 수집기 작업 폴더(data/tweet_history)나 그 안쪽을 쓸 수 없습니다. "
                     f"새 폴더를 쓰세요: {args.out_dir}")

    logger.info(f"==== tweet_source_fetch {args.command} ====")
    logger.info(f"args => {vars(args)}")
    out_dir = os.path.abspath(args.out_dir)
    expect_lang = args.expect_lang.strip() if args.expect_lang else None

    if not args.execute:
        try:
            preview_by_profile(args.user, dates, out_dir, include_replies=args.include_replies,
                               max_requests=args.max_requests)
        except ProfileSetupError as e:
            logger.error(f"출력 폴더 문제: {e}")
            return 1
        return 0

    stop_flag = {"stop": False}

    def handle_signal(signum, _frame):
        logger.warning(f"종료 신호({signal.Signals(signum).name})를 받았습니다. 처리 중인 쪽까지 저장하고 종료합니다.")
        stop_flag["stop"] = True

    try:
        if client is None:
            client = FxProfileClient(delay_range=(args.delay_min, args.delay_max), timeout=args.timeout)
        previous_handlers = {sig: signal.signal(sig, handle_signal) for sig in (signal.SIGINT, signal.SIGTERM)}
        try:
            summary = run_by_profile(args.user, dates, out_dir, client, execute=True,
                                     include_replies=args.include_replies, expect_lang=expect_lang,
                                     restart=args.restart, max_requests=args.max_requests,
                                     stop_requested=lambda: stop_flag["stop"], args=vars(args))
        finally:
            for sig, handler in previous_handlers.items():
                signal.signal(sig, handler)
        return summary.exit_code
    except ProfileSetupError as e:
        logger.error(f"출력 폴더 문제로 요청하지 않고 멈춥니다: {e} "
                     f"(쪽 파일 문제는 파일을 확인하거나 --restart 로 1쪽부터 다시 받고, 답글 설정·meta·상태 파일 문제는 다른 --out-dir 을 쓰세요)")
        return 1
    except Exception:
        logger.error("스크립트 실행 중 처리되지 않은 예외 발생", exc_info=True)
        return 1


def _main_verify_screen(parser, args, browser_factory) -> int:
    # 화면 읽기·브라우저 모듈은 이 명령에서만 import 한다 (by-url·by-profile 실행 경로에 들어가지 않음)
    from src.services import tweet_screen_verify as tsv

    # 대기 값 검사는 tsv.validate_delay_range 로 한다 (nan·inf 는 비교식이 모두 거짓이라 크기 비교만으로는 못 거름).
    # 미리보기 때도 같이 거른다. 화면을 열기 전에 인자 오류(종료 코드 2)로 끝낸다.
    try:
        tsv.validate_delay_range((args.delay_min, args.delay_max))
    except ValueError as e:
        parser.error(f"--delay-min·--delay-max 값이 올바르지 않습니다: {e}")
    if not tsv.BROWSER_LANG_PATTERN.match(args.lang):
        parser.error(f"--lang 은 언어 코드 형식(예: en-US, ko-KR)이어야 합니다: {args.lang}")
    if not os.path.isdir(args.source_dir):
        parser.error(f"--source-dir 폴더가 없습니다: {args.source_dir}")

    logger.info(f"==== tweet_source_fetch {args.command} ====")
    logger.info(f"args => {vars(args)}")
    source_dir = os.path.abspath(args.source_dir)
    try:
        samples = load_screen_samples(args.urls_file, source_dir)
    except (OSError, UnicodeDecodeError) as e:
        parser.error(f"URL 파일을 읽지 못했습니다: {args.urls_file} ({e})")
    except ScreenSampleError as e:
        parser.error(str(e))

    report_dir = os.path.join(source_dir, REPORT_DIR_NAME)
    delay_range = (args.delay_min, args.delay_max)
    if not args.execute:
        tsv.run_verify_screen(samples, report_dir, browser_factory=None, execute=False, delay_range=delay_range)
        return 0

    if browser_factory is None:
        def browser_factory():
            return tsv.NoLoginBrowser(lang=args.lang)

    stop_flag = {"stop": False}

    def handle_signal(signum, _frame):
        logger.warning(f"종료 신호({signal.Signals(signum).name})를 받았습니다. 지금 화면까지 대조하고 종료합니다.")
        stop_flag["stop"] = True

    try:
        previous_handlers = {sig: signal.signal(sig, handle_signal) for sig in (signal.SIGINT, signal.SIGTERM)}
        try:
            summary = tsv.run_verify_screen(
                samples, report_dir, browser_factory, execute=True, delay_range=delay_range,
                save_html_dir=os.path.join(source_dir, SCREENS_DIR_NAME) if args.save_html else None,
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
