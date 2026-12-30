"""
트위터 유저별 과거 일자 범위 수집 배치

지정한 유저의 지정한 과거 일자(UTC) 범위 게시글을 X 검색 화면에서 하루치씩 수집해
유저·일자별 {user}_posts.json 으로 저장합니다. 로그인·게시글 읽기는 tweet_scrapper_post.TweetScraper 를 다시 씁니다.
개발 계획서: doc/plans/DEV_PLAN_TWEET_SCRAPPER_HISTORY_20261211.md

처리 순서: 유저 순서대로, 각 유저 안에서 오래된 일자부터 유저·일자 1건씩 처리합니다.
  1. 상태 확인: 유저별 상태 파일(data/tweet_history/state/{user}.json)에서 이미 끝난 건은 건너뜁니다.
     기록된 답글 포함 여부(include_replies)가 이번 실행과 다르면 끝난 건(ok·empty)도 다시 수집합니다.
     --execute --on-exists skip 이면 검색하기 전에 GCS 에 같은 유저·일자 파일이 있는지 확인하고,
     있으면(형식이 깨진 파일 포함) 검색하지 않고 상태 파일에도 기록하지 않습니다. (X 검색 횟수를 줄임)
  2. 검색 화면 수집: from:{user} since:{일자} until:{다음 일자} 의 최신순 검색 결과를 끝까지 스크롤해 읽습니다.
     검색 결과에는 다음 일자 게시글(until 일자가 포함되는 것처럼 보임)과 다른 유저의 게시글(리포스트로 추정)도
     섞여 나옵니다. 끝까지 읽었는지는 이런 게시글까지 포함해 본 적 없는 게시글(url 기준)이 더 나오는지로 판정하고,
     다른 유저의 게시글은 본문을 읽지 않고 건너뜁니다. (scroll_and_collect, COLLECT_OTHER_USERS_POSTS)
  3. 로컬 저장: 그 일자(UTC 00:00~24:00) 게시글만 data/tweet_history/{yyyymmdd}/{user}_posts.json 에 저장합니다.
     게시글이 없으면 파일을 만들지 않습니다. --execute 가 없으면(미리보기) GCS 의 같은 유저·일자 파일과
     url 을 비교해 로그로 남기고 끝냅니다. (GCS 에 쓰지 않음. --no-gcs 이면 비교도 생략)
  4. GCS 반영(--execute): gs://gcs-private-pjt-data/news_data/{yyyymmdd}/{user}_posts.json 이 없으면 올리고,
     있으면 --on-exists 에 따라 그대로 두거나(skip) 기존 항목은 그대로 둔 채 없는 url 만 뒤에 추가합니다(merge).

상태 (다시 실행하면 ok·empty 는 건너뛰고 incomplete·error 만 다시 수집)
  ok         : 그 일자 게시글을 1건 이상 읽음 (읽지 못한 글이 있어도 ok. 읽기 오류 횟수는 로그에 남음)
  empty      : 게시글 없음 (결과 없음 화면, 또는 읽기 오류 없이 그 일자 게시글이 0건)
  incomplete : 스크롤 한도에 닿음. 로컬에 저장하지도 GCS 에 올리지도 않음
  error      : 오류 (화면 요소 없음, 로그인 화면으로 이동, 읽기 오류로 0건, 예외)
  긴 글("더 보기" 글)의 본문을 끝내 읽지 못하면 그 글을 저장하지 않고 다시 읽지 않는 읽기 오류로 셉니다. 그래서 그런 글뿐인
  날은 empty 가 아니라 error 입니다. (예전에는 본문이 'ft timeout' 인 글로 저장되고 ok 였음)
  긴 글의 재시도 한도와 본문 실패 한도(tweet_scrapper_post 의 LONG_POST_*_LIMIT)는 유저·일자마다 새로 셉니다.
GCS 처리 결과
  none     : 반영하지 않음 (미리보기, 반영 실패). ok 인 건은 --execute 실행 때 다시 수집하지 않고
             로컬 파일로 반영만 함 (로컬 파일이 없으면 다시 수집)
  uploaded : 새로 올림
  skipped  : 기존 파일이 있어 그대로 둠. --on-exists merge 로 다시 실행하면 로컬 파일로 병합만 함
  merged   : 기존 파일에 없는 url 만 뒤에 추가함 (추가할 게시글이 없으면 올리지 않음)

중단 조건
  - 쿠키 다운로드·로그인 실패: 수집하지 않고 종료 코드 1
  - 유저·일자 수집이 MAX_CONSECUTIVE_SCRAPE_FAILURES 건 연속 실패: 로그인 상태를 재확인하고 중단, 종료 코드 1
  - 시간 한도(--max-minutes): 처리 중이던 유저·일자까지 저장하고 종료 코드 0
  - 종료 신호(SIGINT·SIGTERM): 처리 중이던 유저·일자까지 저장하고 종료 코드 1

쿠키 다운로드와 브라우저 시작·로그인은 실제로 검색할 첫 건에서 합니다. 수집할 건이 하나도 없으면(모두 끝났거나
반영만 남았거나 GCS 기존 파일로 모두 걸러짐) 쿠키를 내려받지 않고 브라우저도 띄우지 않습니다.
거꾸로 상태 파일에 기록이 없거나 다시 수집할 건(incomplete·error·답글 설정 다름·ok 인데 로컬 파일 없음)이 하나라도
있으면, 미리보기와 --no-gcs 도 그 건을 검색하려고 쿠키 로그인을 합니다. (예외는 --execute --on-exists skip 에서 GCS 에
같은 파일이 이미 있는 건뿐) 쿠키 로그인은 처리 순서상 첫 수집 건에서 하므로 그 앞의 반영만 하는 건은 이미 처리된 뒤입니다.
로그인하지 않고 올리기만 하려면 --upload-only 를 씁니다.
config.json 은 읽지 않습니다. 쿠키 로그인(tweet_cookies.json)만 씁니다.

업로드만 (--upload-only, 쿠키 로그인 없이 이미 있는 로컬 파일만 GCS 에 올릴 때)
  쿠키를 내려받지 않고, 수집기(SearchCollector)를 만들지 않으며(브라우저·쿠키 로그인 코드에 닿지 않음), 검색하지 않습니다.
  상태가 ok 이고 로컬 파일이 있으며 GCS none(--on-exists merge 이면 skipped 도)인 건만 위 4 처럼 GCS 에 반영합니다.
  수집이 필요한 건은 검색하지 않고 '받지 못함'으로 세며(사유: 상태 없음·미완료·답글 설정 다름·로컬 파일 없음), 상태 파일에도
  기록하지 않습니다. tweet_source_fetch.py by-profile 이 쓴 출력 폴더(다 받은 날만 ok·empty, GCS none)를 --work-dir 로 주어
  올리는 데 씁니다. --execute 가 없으면 업로드 미리보기로, GCS 클라이언트를 만들지 않고 올릴 건·받지 못할 건만 로그로 남기며
  파일·상태를 바꾸지 않습니다. --no-gcs, --local-cookies 와 함께 쓸 수 없습니다(종료 코드 1).
  종료 코드: 종료 신호 또는 GCS 반영 실패가 있으면 1, 그 밖에는 0 (받지 못한 건은 WARNING 만).

작업 폴더 (--work-dir, 모든 모드)
  상태 파일·로컬 수집 결과를 data/tweet_history 대신 이 폴더에서 읽고 씁니다. 이미 있는 폴더여야 합니다(없으면 종료 코드 1).
  실행 스크립트(scripts/run_tweet_scrapper_history.sh)의 잠금 파일·로그는 --work-dir 와 관계없이 data/tweet_history 에 남습니다.

GCS 없이 미리보기 (--no-gcs, GCS 인증이 없는 장비에서 수집만 할 때)
  GCS 클라이언트를 만들지 않고 GCS 를 읽지도 쓰지도 않습니다. --local-cookies 를 자동으로 켜고(프로젝트 루트의
  tweet_cookies.json 사용), 미리보기의 GCS 기존 파일 비교를 생략합니다. --execute 와 함께 쓸 수 없습니다(종료 코드 1).
  상태 파일은 미리보기와 같게(GCS none) 기록하므로, data/tweet_history 를 GCS 를 쓸 수 있는 장비로 옮겨 같은 범위를
  --execute 로 실행하면 ok 건은 다시 검색하지 않고 로컬 파일로 반영합니다.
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
from urllib.parse import urlencode, urlparse, quote

from google.api_core.exceptions import PreconditionFailed
from selenium.webdriver.common.by import By
from selenium.webdriver.support import expected_conditions as EC
from selenium.common.exceptions import TimeoutException, NoSuchElementException, StaleElementReferenceException

src_path = os.path.dirname(__file__)
pjt_home_path = os.path.join(src_path, os.pardir, os.pardir)
pjt_home_path = os.path.abspath(pjt_home_path)
site.addsitedir(pjt_home_path)

from src.services import tweet_scrapper_post as tsp
from src.services import gcs_download_json

# --- 로거 설정 ---
logger = logging.getLogger(__file__)
formatter = logging.Formatter('%(asctime)s [%(levelname)s] %(filename)s %(lineno)d: %(message)s', datefmt='%Y-%m-%d %H:%M:%S')
logger.setLevel(logging.INFO)
stream_log = logging.StreamHandler(sys.stdout)
stream_log.setFormatter(formatter)
logger.addHandler(stream_log)

# --- GCS 경로 ---
BUCKET_NAME = "gcs-private-pjt-data"
DATA_BASE_PATH = "news_data"             # 일일 수집과 같은 위치 (tweet_rerun 이 그대로 읽음)
COOKIE_FILE_NAME = "tweet_cookies.json"
COOKIE_GCS_BASE_PATH = "config"
COOKIE_GCS_DATE = "20000101"

# --- 로컬 경로 ---
# 수집 결과는 {WORK_DIR}/{yyyymmdd}/{user}_posts.json, 진행 상태는 {WORK_DIR}/state/{user}.json
WORK_DIR = os.path.join(pjt_home_path, "data", "tweet_history")
STATE_DIR_NAME = "state"

# --- 검색 화면 ---
# 2026-12-11 파일럿(kakashiii111, 20261208~20261210 미리보기 1회)에서 아래 검색 URL·질의·게시글 요소로 검색과 읽기가
# 동작하는 것을 확인했습니다. 아직 확인하지 못한 값에는 '확인 필요'를 적습니다.
# 검색 URL. 질의(q)는 build_search_query 로 만들고 나머지 쿼리 값은 SEARCH_URL_PARAMS 를 붙인다. (파일럿에서 최신순으로 나옴)
SEARCH_URL_BASE = "https://x.com/search"
SEARCH_URL_PARAMS = (("src", "typed_query"), ("f", "live"))  # f=live: 최신순
# 하루치는 since = 그 일자, until = 다음 일자 (build_search_query)
# 파일럿에서는 until 일자가 포함되는 것처럼 보였다. since:2026-12-08 until:2026-12-09 검색에 12-09T23:58Z 글이,
# since:2026-12-09 until:2026-12-10 검색에 12-10 글이 나왔다. 즉 그 일자와 다음 일자 이틀치로 보인다.
# (3일치 결과를 이어 본 추론이며 질의를 바꿔 직접 확인하지는 않았다)
# until 이 그 일자를 포함하든 제외하든 그 일자가 빠지지 않도록 until 은 다음 일자로 두고 그 일자로 줄이지 않는다.
# 결과에 그 일자 게시글만 남는 것은 created_at 일자 구간(set_target_date_range, filter_posts_for_day)이 보장한다.
# 최신순이라 다음 일자 게시글(구간 밖)이 먼저 나오므로, 스크롤 종료는 구간 안 게시글이 아니라 본 적 없는 게시글로 판정한다.
# 또 from:{user} 검색에 다른 유저의 게시글이 섞여 나온다. (파일럿 4건, 리포스트로 추정. 처리는 COLLECT_OTHER_USERS_POSTS)
SEARCH_QUERY_TEMPLATE = "from:{user} since:{since} until:{until}"
# 확인 필요: 답글 제외 조건 (파일럿은 이 조건으로 실행했지만 답글이 빠지는지는 확인하지 못함)
SEARCH_EXCLUDE_REPLIES = "-filter:replies"
# 검색 결과의 게시글 요소 (타임라인과 같음)
SEARCH_ARTICLE_XPATH = "//article[@data-testid='tweet']"
# 게시글 요소 안의 게시글 링크 (TweetScraper.extract_post_data 가 url 을 읽는 요소와 같음). href 가 게시글 url
POST_LINK_XPATH = ".//a[time]"
# 확인 필요: 검색 결과가 없을 때 나오는 화면 요소 (후보. 파일럿에서는 이 화면이 나오지 않아 확인하지 못함)
SEARCH_EMPTY_STATE_XPATH = "//div[@data-testid='emptyState']"
# 검색 화면을 연 뒤 둘 중 하나가 나올 때까지 기다린다 (TweetScraper.wait, 15초)
SEARCH_RESULT_XPATH = f"{SEARCH_ARTICLE_XPATH} | {SEARCH_EMPTY_STATE_XPATH}"
# 확인 필요: 스크롤 한도. 이만큼 스크롤한 뒤에도 본 적 없는 게시글이 나오면 incomplete
SEARCH_MAX_SCROLLS = 30
# 확인 필요: 본 적 없는 게시글(url 기준. 구간 밖·다른 유저 게시글 포함)이 이 횟수만큼 연속으로 나오지 않으면
# 끝까지 읽은 것으로 본다
SEARCH_NO_NEW_POSTS_STOP_COUNT = 2
# 게시글 1건(url)을 읽는 최대 횟수. extract_post_data 가 POST_STATUS_ERROR 를 주면 다음 화면에 다시 보일 때 다시 읽는다.
# (스크롤 직후 화면이 다시 그려지며 나는 일시적인 stale 오류로 글이 조용히 빠지지 않게 함. 본문 없는 글처럼 계속 실패하는
# 글을 끝없이 다시 읽지 않도록 이 횟수에서 멈춘다)
POST_READ_MAX_ATTEMPTS = 3
# 파일럿에서 확인 필요: 검색 화면 사이 대기 시간(초) 기본값 (--delay-min, --delay-max)
DEFAULT_DELAY_RANGE = (4.0, 8.0)
# 결과가 나타난 뒤 첫 화면을 읽기 전 대기 시간(초)
SEARCH_SETTLE_WAIT_RANGE = (2.0, 3.0)
# 스크롤한 뒤 새 게시글이 나올 때까지의 대기 시간(초). 일일 수집(scrape_user_post)과 같은 값
SCROLL_WAIT_RANGE = (3.7, 5.5)

# --- 다른 유저 게시글 정책 ---
# from:{user} 검색 결과에 다른 유저의 게시글이 섞여 나온다. (2026-12-11 파일럿, 리포스트로 추정)
# False: 작성자(게시글 url 의 유저 아이디)가 대상 유저인 게시글만 수집한다. 다른 유저의 게시글은 스크롤 중에 본문을
#        읽지 않고 건너뛰고(긴 글이면 새 탭을 열어 본문을 읽는 비용을 피함), 저장 직전에도 한 번 더 뺀다.
# True : 다른 유저의 게시글도 읽어 대상 유저의 파일에 저장한다. (리포스트 포함)
# 정책은 이 값과 should_collect_author 에만 둔다. 스크롤 중 건너뛰기(scroll_and_collect)와
# 저장 직전 필터(filter_posts_by_author)가 모두 should_collect_author 를 따른다.
COLLECT_OTHER_USERS_POSTS = False

# --- 유저·일자 1건의 수집 상태 ---
STATUS_OK = "ok"
STATUS_EMPTY = "empty"
STATUS_INCOMPLETE = "incomplete"
STATUS_ERROR = "error"
STATUSES = (STATUS_OK, STATUS_EMPTY, STATUS_INCOMPLETE, STATUS_ERROR)
# 요약 로그에서 상태 파일에 기록이 없는 건 (상태 파일에는 쓰지 않음)
STATUS_PENDING = "pending"
# 요약 로그에서 이번 실행에 GCS 기존 파일이 있어 검색하지 않은 건 (상태 파일에는 쓰지 않음)
STATUS_GCS_EXISTS = "gcs_exists"
# 검색 화면 판정에서 게시글이 있다는 뜻 (judge_search_page 의 반환값)
PAGE_HAS_ARTICLES = "articles"

# --- GCS 처리 결과 ---
GCS_NONE = "none"
GCS_UPLOADED = "uploaded"
GCS_SKIPPED = "skipped"
GCS_MERGED = "merged"
GCS_RESULTS = (GCS_UPLOADED, GCS_MERGED, GCS_SKIPPED, GCS_NONE)

# --- --on-exists ---
ON_EXISTS_SKIP = "skip"
ON_EXISTS_MERGE = "merge"

# --- 유저·일자 1건의 처리 방법 (decide_action 의 반환값) ---
ACTION_COLLECT = "collect"   # 검색 화면에서 수집
ACTION_UPLOAD = "upload"     # 다시 수집하지 않고 로컬 파일로 GCS 반영만
ACTION_SKIP = "skip"         # 이미 끝남

# --- --upload-only 에서 수집이 필요한 건(ACTION_COLLECT)을 받지 못한 사유 (explain_collect 의 반환값) ---
NOT_COLLECTED_NO_STATE = "no_state"                  # 상태 기록 없음
NOT_COLLECTED_NOT_FINISHED = "not_finished"          # incomplete·error·알 수 없는 상태
NOT_COLLECTED_REPLIES_MISMATCH = "replies_mismatch"  # 기록된 답글 포함 여부가 이번 실행과 다름
NOT_COLLECTED_LOCAL_MISSING = "local_missing"        # ok 인데 로컬 파일을 읽지 못함
# 요약 로그에 남기는 순서와 이름
NOT_COLLECTED_LABELS = ((NOT_COLLECTED_NO_STATE, "상태 없음"), (NOT_COLLECTED_NOT_FINISHED, "미완료"),
                        (NOT_COLLECTED_REPLIES_MISMATCH, "답글 설정 다름"), (NOT_COLLECTED_LOCAL_MISSING, "로컬 파일 없음"))

# --- --user-list ---
USER_LIST_CHOICES = ("1st", "2nd", "all")

YMD_PATTERN = re.compile(r"^\d{8}$")
# X 유저 아이디 형식 (영문·숫자·밑줄 1~15자). 검색 질의와 로컬 파일 이름에 그대로 쓰므로 미리 확인한다.
USERNAME_PATTERN = re.compile(r"^[A-Za-z0-9_]{1,15}$")


class PostsFormatError(ValueError):
    """{user}_posts.json 이 {"data": [게시글(dict) 목록]} 형식이 아닐 때"""


class ConcurrentModificationError(Exception):
    """읽은 뒤 다른 실행이 GCS 파일을 바꿔 generation 조건이 맞지 않을 때"""


# ============================================================
# 판단 로직 (순수 함수)
# ============================================================

def utc_now() -> dt.datetime:
    """현재 시각 (UTC). 테스트에서 바꿔 끼울 수 있게 모듈 수준 함수로 둡니다."""
    return dt.datetime.now(dt.timezone.utc)


def format_utc(value: dt.datetime) -> str:
    """상태 파일의 갱신 시각 형식 (예: 2026-12-11T05:12:00Z). tz 가 없으면 UTC 로 봅니다."""
    if value.tzinfo is None:
        value = value.replace(tzinfo=dt.timezone.utc)
    return value.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_ymd(value: str) -> dt.date:
    """yyyymmdd 문자열을 일자로 바꿉니다. 8자리 숫자가 아니거나 없는 일자면 ValueError."""
    if not isinstance(value, str) or not YMD_PATTERN.match(value):
        raise ValueError(f"yyyymmdd 형식이 아님: {value}")
    return dt.datetime.strptime(value, "%Y%m%d").date()


def build_dates(start_ymd: str, end_ymd: str, today: dt.date) -> list:
    """
    시작일~종료일(양 끝 포함)의 일자 목록을 오래된 순으로 만듭니다.
    :param today: UTC 오늘. 오늘과 그 이후 일자는 일일 배치가 쓰는 중이라 받지 않습니다.
    :raise ValueError: 형식 오류, 시작일 > 종료일, 종료일이 UTC 오늘 이후
    """
    start = parse_ymd(start_ymd)
    end = parse_ymd(end_ymd)
    if start > end:
        raise ValueError(f"--start-ymd({start_ymd})가 --end-ymd({end_ymd})보다 늦습니다.")
    if end >= today:
        yesterday = (today - dt.timedelta(days=1)).strftime("%Y%m%d")
        raise ValueError(f"UTC 오늘({today.strftime('%Y%m%d')})과 그 이후 일자는 일일 배치가 쓰는 중이라 받지 않습니다. "
                         f"--end-ymd 는 {yesterday} 이전이어야 합니다. (입력: {end_ymd})")
    return [(start + dt.timedelta(days=i)).strftime("%Y%m%d") for i in range((end - start).days + 1)]


def parse_usernames(value: str) -> list:
    """
    쉼표로 구분한 유저 아이디를 목록으로 바꿉니다. 앞뒤 공백과 빈 항목은 빼고, 중복은 처음 위치만 남깁니다.
    :raise ValueError: 아이디가 하나도 없거나 형식(USERNAME_PATTERN)이 맞지 않는 아이디가 있을 때
    """
    names = [name.strip() for name in (value or "").split(",")]
    names = [name for name in names if name]
    if not names:
        raise ValueError("--usernames 에 유저 아이디가 없습니다.")
    invalid = [name for name in names if not USERNAME_PATTERN.match(name)]
    if invalid:
        raise ValueError(f"유저 아이디 형식이 올바르지 않습니다: {', '.join(invalid)} "
                         "(영문·숫자·밑줄 1~15자, @ 없이 입력)")
    return list(dict.fromkeys(names))


def resolve_usernames(usernames: str = None, user_list: str = None) -> list:
    """
    수집 대상 유저 목록을 정합니다. 중복은 처음 위치만 남기고 순서는 유지합니다.
    - usernames: 쉼표로 구분한 아이디 (parse_usernames)
    - user_list: 1st(TARGET_USERNAMES), 2nd(TARGET_USERNAMES_2ND), all(1st 다음에 2nd)
    :raise ValueError: 둘 다 없거나 둘 다 있을 때, 아이디 형식 오류, 알 수 없는 목록 이름
    """
    if usernames is None and user_list is None:
        raise ValueError("--usernames 또는 --user-list 중 하나를 지정해야 합니다.")
    if usernames is not None and user_list is not None:
        raise ValueError("--usernames 와 --user-list 는 함께 쓸 수 없습니다.")
    if usernames is not None:
        return parse_usernames(usernames)

    if user_list == "1st":
        names = list(tsp.TARGET_USERNAMES)
    elif user_list == "2nd":
        names = list(tsp.TARGET_USERNAMES_2ND)
    elif user_list == "all":
        names = list(tsp.TARGET_USERNAMES) + list(tsp.TARGET_USERNAMES_2ND)
    else:
        raise ValueError(f"알 수 없는 --user-list 값입니다: {user_list} ({', '.join(USER_LIST_CHOICES)} 중 하나)")
    return list(dict.fromkeys(names))


def day_range(ymd: str) -> tuple:
    """
    일자(UTC)의 수집 구간을 돌려줍니다. (그 일자 00:00:00 UTC, 다음 일자 00:00:00 UTC - 1마이크로초)
    TweetScraper.set_target_date_range 와 filter_posts_for_day 가 이 구간을 씁니다. (양 끝 포함)
    """
    start = dt.datetime.combine(parse_ymd(ymd), dt.time.min, tzinfo=dt.timezone.utc)
    end = start + dt.timedelta(days=1) - dt.timedelta(microseconds=1)
    return start, end


def build_search_query(user: str, ymd: str, include_replies: bool = False) -> str:
    """
    유저·일자 하루치 검색 질의를 만듭니다. since 는 그 일자, until 은 다음 일자입니다.
    2026-12-11 파일럿에서는 until 일자도 포함되는 것처럼 보였습니다. (그 일자와 다음 일자 이틀치 결과)
    until 이 포함이든 아니든 그 일자가 빠지지 않도록 until 을 그 일자로 줄이지 않습니다.
    그 일자 게시글만 남기는 것은 created_at 일자 구간(set_target_date_range, filter_posts_for_day)이 맡습니다.
    예) from:kakashiii111 since:2026-11-01 until:2026-11-02 -filter:replies
    """
    day = parse_ymd(ymd)
    query = SEARCH_QUERY_TEMPLATE.format(user=user, since=day.isoformat(),
                                         until=(day + dt.timedelta(days=1)).isoformat())
    if not include_replies:
        query += f" {SEARCH_EXCLUDE_REPLIES}"
    return query


def build_search_url(user: str, ymd: str, include_replies: bool = False) -> str:
    """
    유저·일자 하루치 검색 화면(최신순) URL 을 만듭니다. 질의의 공백은 %20, 콜론은 %3A 로 인코딩합니다.
    예) https://x.com/search?q=from%3Akakashiii111%20since%3A2026-11-01%20until%3A2026-11-02%20-filter%3Areplies&src=typed_query&f=live
    """
    params = [("q", build_search_query(user, ymd, include_replies))] + list(SEARCH_URL_PARAMS)
    return f"{SEARCH_URL_BASE}?{urlencode(params, quote_via=quote, safe='')}"


def parse_created_at(value) -> dt.datetime:
    """
    게시글의 created_at(예: 2026-11-01T23:59:59.000Z)을 aware datetime 으로 바꿉니다.
    문자열이 아니거나 해석하지 못하면 None. tz 가 없으면 UTC 로 봅니다.
    """
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return parsed


def filter_posts_for_day(posts: list, ymd: str) -> tuple:
    """
    그 일자(UTC, day_range 양 끝 포함)에 작성된 게시글만 남깁니다. 작성 시각을 해석하지 못한 게시글은 뺍니다.
    :return: (남긴 게시글 목록, 뺀 게시글 목록). 순서는 유지합니다.
    """
    start, end = day_range(ymd)
    kept, dropped = [], []
    for post in posts:
        created_at = parse_created_at(post.get("created_at")) if isinstance(post, dict) else None
        if created_at is not None and start <= created_at <= end:
            kept.append(post)
        else:
            dropped.append(post)
    return kept, dropped


def post_author(post_url) -> str:
    """게시글 url(https://x.com/{user}/status/{id})의 작성자 아이디. 형식이 다르면 None."""
    if not isinstance(post_url, str):
        return None
    parts = urlparse(post_url).path.split("/")
    if len(parts) >= 4 and parts[1] and parts[2] == "status":
        return parts[1]
    return None


def should_collect_author(post_url, user: str) -> bool:
    """
    게시글 url 의 작성자를 보고 수집할 게시글인지 정합니다. 다른 유저 게시글 정책은 이 함수와
    COLLECT_OTHER_USERS_POSTS 에만 둡니다. (scroll_and_collect, filter_posts_by_author 가 이 함수를 따름)
    - url 에서 작성자를 읽지 못하면 False
    - 작성자가 user 이면 True (대소문자 무시)
    - 다른 유저이면 COLLECT_OTHER_USERS_POSTS (지금은 False)
    """
    author = post_author(post_url)
    if author is None:
        return False
    if author.lower() == user.lower():
        return True
    return COLLECT_OTHER_USERS_POSTS


def filter_posts_by_author(posts: list, user: str) -> tuple:
    """
    작성자로 수집할 게시글(should_collect_author)만 남깁니다. 지금 정책은 url 의 작성자가 user 인 게시글만입니다. (대소문자 무시)
    다른 유저의 게시글(리포스트로 추정)은 스크롤 중에 이미 건너뛰므로, 저장 직전의 안전망입니다.
    :return: (남긴 게시글 목록, 뺀 게시글 목록). 순서는 유지합니다.
    """
    kept, dropped = [], []
    for post in posts:
        post_url = post.get("url") if isinstance(post, dict) else None
        if should_collect_author(post_url, user):
            kept.append(post)
        else:
            dropped.append(post)
    return kept, dropped


def _post_urls(posts: list) -> list:
    """게시글 목록의 url 을 처음 나온 순서대로 중복 없이 돌려줍니다. url 이 문자열이 아니면 뺍니다."""
    urls = []
    for post in posts or []:
        url = post.get("url") if isinstance(post, dict) else None
        if isinstance(url, str) and url:
            urls.append(url)
    return list(dict.fromkeys(urls))


def merge_posts(existing: list, new: list) -> tuple:
    """
    기존 게시글은 그대로(순서·내용 유지) 두고, 기존에 없는 url 의 새 게시글만 뒤에 붙입니다.
    새 게시글끼리 url 이 겹치면 처음 것만 붙입니다. 인자 목록은 바꾸지 않습니다.
    :return: (병합한 게시글 목록, 추가한 건수)
    """
    seen_urls = set(_post_urls(existing))
    merged = list(existing)
    added = 0
    for post in new:
        url = post.get("url")
        if url in seen_urls:
            continue
        seen_urls.add(url)
        merged.append(post)
        added += 1
    return merged, added


def compare_post_urls(search_posts: list, existing_posts: list) -> dict:
    """
    검색으로 수집한 게시글과 GCS 기존 파일의 게시글을 url 로 비교합니다.
    :return: {"common": [...], "search_only": [...], "existing_only": [...]} (각 목록은 원래 순서)
    """
    search_urls = _post_urls(search_posts)
    existing_urls = _post_urls(existing_posts)
    search_set, existing_set = set(search_urls), set(existing_urls)
    return {
        "common": [url for url in search_urls if url in existing_set],
        "search_only": [url for url in search_urls if url not in existing_set],
        "existing_only": [url for url in existing_urls if url not in search_set],
    }


def count_compare(compare: dict) -> dict:
    """compare_post_urls 결과를 건수로 바꿉니다. (상태 파일의 compare 항목)"""
    return {key: len(compare.get(key) or []) for key in ("common", "search_only", "existing_only")}


def recorded_include_replies(entry) -> bool:
    """상태 항목에 기록된 답글 포함 여부. 키가 없는 항목(기록하기 전 형식)은 False 로 봅니다."""
    return bool(entry.get("include_replies", False)) if isinstance(entry, dict) else False


def decide_action(entry, execute: bool, on_exists: str, has_local_file: bool, include_replies: bool = False) -> str:
    """
    상태 파일의 유저·일자 항목으로 이번 실행에서 할 일을 정합니다.
    - 기록 없음, incomplete, error, 알 수 없는 상태 -> collect (다시 수집)
    - 기록된 답글 포함 여부(키가 없으면 False)가 이번 실행의 include_replies 와 다름 -> collect
      (ok·empty 도 다시 수집. 답글 제외로 수집한 로컬 파일이 --include-replies 실행에서 그대로 올라가지 않게 함)
    - empty -> skip
    - ok:
      - 미리보기 -> skip (이미 수집함)
      - GCS uploaded·merged -> skip
      - GCS skipped -> --on-exists merge 이면 로컬 파일로 병합(upload), 아니면 skip
      - GCS none(미리보기로 수집했거나 반영 실패) -> 로컬 파일로 반영(upload)
      - 반영해야 하는데 로컬 파일이 없으면 -> collect
    :param entry: 상태 파일의 항목 (없으면 None)
    :param has_local_file: 로컬 수집 결과 파일을 읽을 수 있는지
    :param include_replies: 이번 실행의 답글 포함 여부
    :return: ACTION_COLLECT, ACTION_UPLOAD, ACTION_SKIP 중 하나
    """
    status = entry.get("status") if isinstance(entry, dict) else None
    if status in (STATUS_OK, STATUS_EMPTY) and recorded_include_replies(entry) != bool(include_replies):
        return ACTION_COLLECT
    if status == STATUS_EMPTY:
        return ACTION_SKIP
    if status != STATUS_OK:
        return ACTION_COLLECT
    if not execute:
        return ACTION_SKIP

    gcs = entry.get("gcs")
    if gcs in (GCS_UPLOADED, GCS_MERGED):
        return ACTION_SKIP
    if gcs == GCS_SKIPPED and on_exists != ON_EXISTS_MERGE:
        return ACTION_SKIP
    return ACTION_UPLOAD if has_local_file else ACTION_COLLECT


def explain_collect(entry, include_replies: bool) -> str:
    """
    decide_action 이 collect 로 정한 건의 사유를 돌려줍니다. (--upload-only 의 받지 못함 집계)
    decide_action 과 같은 순서로 봅니다.
    - 기록 없음 -> NOT_COLLECTED_NO_STATE
    - ok·empty 인데 기록된 답글 포함 여부(키가 없으면 False)가 이번 실행과 다름 -> NOT_COLLECTED_REPLIES_MISMATCH
    - ok (반영해야 하는데 로컬 파일을 읽지 못함) -> NOT_COLLECTED_LOCAL_MISSING
    - 그 밖(incomplete, error, 알 수 없는 상태) -> NOT_COLLECTED_NOT_FINISHED
    :param entry: 상태 파일의 항목 (없으면 None)
    :param include_replies: 이번 실행의 답글 포함 여부
    """
    if not isinstance(entry, dict):
        return NOT_COLLECTED_NO_STATE
    status = entry.get("status")
    if status in (STATUS_OK, STATUS_EMPTY) and recorded_include_replies(entry) != bool(include_replies):
        return NOT_COLLECTED_REPLIES_MISMATCH
    if status == STATUS_OK:
        return NOT_COLLECTED_LOCAL_MISSING
    return NOT_COLLECTED_NOT_FINISHED


def judge_search_page(has_articles: bool, has_empty_state: bool) -> str:
    """
    검색 화면을 연 직후의 판정. 게시글이 있으면 PAGE_HAS_ARTICLES(계속 읽음),
    게시글 없이 결과 없음 화면이면 empty, 둘 다 아니면 error 입니다.
    """
    if has_articles:
        return PAGE_HAS_ARTICLES
    if has_empty_state:
        return STATUS_EMPTY
    return STATUS_ERROR


def judge_collect_status(posts_count: int, read_errors: int, reached_limit: bool) -> str:
    """
    게시글을 읽은 뒤의 판정.
    - 스크롤 한도에 닿음 -> incomplete
    - 읽은 게시글이 있음 -> ok
    - 0건인데 읽기 오류가 한 번이라도 있었음 -> error, 아니면 empty
    """
    if reached_limit:
        return STATUS_INCOMPLETE
    if posts_count > 0:
        return STATUS_OK
    return STATUS_ERROR if read_errors > 0 else STATUS_EMPTY


@dataclass
class ScrollResult:
    posts: list = field(default_factory=list)
    # 읽기 오류 횟수: url 을 읽지 못한 게시글 요소(다음 화면에 다시 나오면 다시 셈)
    #               + 마지막으로 읽은 결과가 POST_STATUS_ERROR 인 url (url 마다 1번. 다시 읽어 성공한 url 은 세지 않음)
    #               + 긴 글 본문을 끝내 읽지 못한 url (long_text_failed)
    read_errors: int = 0
    # 긴 글 본문을 끝내 읽지 못한 게시글 수 (POST_STATUS_LONG_TEXT_FAILED, url 마다 1번. read_errors 에 포함)
    long_text_failed: int = 0
    reached_limit: bool = False  # 스크롤 한도에 닿음
    scrolls: int = 0             # 스크롤한 횟수
    out_of_range: int = 0        # 작성 시각이 수집 구간 밖인 게시글 수 (POST_STATUS_OUT_OF_RANGE, url 마다 1번)
    # 작성자가 수집 대상이 아니라(should_collect_author) 읽지 않고 건너뛴 게시글 url (처음 나온 순서, 중복 없음)
    other_user_urls: list = field(default_factory=list)

    @property
    def other_users(self) -> int:
        """다른 유저 게시글 수 (other_user_urls 의 건수)"""
        return len(self.other_user_urls)


def scroll_and_collect(find_articles, extract_post, scroll_down, read_post_url, user: str, first_articles=None,
                       max_scrolls: int = None, stop_after_no_new: int = None,
                       max_read_attempts: int = None) -> ScrollResult:
    """
    검색 화면을 스크롤하며 게시글을 읽습니다. (화면 접근은 함수로 받아 driver 없이 테스트할 수 있다)
    - 화면을 읽을 때마다 보이는 게시글의 url 을 read_post_url 로 먼저 읽습니다.
      - url 을 읽지 못하면 읽기 오류로 세고 새 게시글로 세지 않습니다.
      - 처음 본 url 이면 새 게시글로 셉니다. 구간 밖·다른 유저의 게시글도 새 게시글입니다.
      - 작성자가 수집 대상이 아니면(should_collect_author) extract_post 를 부르지 않고 건너뜁니다. (other_user_urls)
      - 그 밖에는 extract_post 로 읽어 POST_STATUS_OK 는 posts 에, 구간 밖은 out_of_range 에 셉니다.
      - 이미 본 url 은 다시 읽지 않습니다. 다만 extract_post 가 POST_STATUS_ERROR 를 준 url 은 다음에 화면에 보일 때
        다시 읽습니다. (url 마다 모두 max_read_attempts 번까지) 다시 읽는 url 은 새 게시글로 세지 않습니다.
      - extract_post 가 POST_STATUS_LONG_TEXT_FAILED(긴 글 본문을 끝내 읽지 못함)를 준 url 은 다시 읽지 않습니다.
        (extract_post 가 이미 새 탭을 다시 열어 본 글이고, 처리한 url 로 기록해 다시 읽어도 중복으로 돌아옴)
    - read_errors 는 url 을 읽지 못한 요소 수, 마지막으로 읽은 결과가 POST_STATUS_ERROR 인 url 수, 긴 글 본문을 끝내 읽지 못한
      url 수(long_text_failed)의 합입니다. 다시 읽어 POST_STATUS_OK·구간 밖이 된 url 은 읽기 오류로 세지 않습니다.
    - 새 게시글이 하나도 없는 화면이 stop_after_no_new 번 연속이면 끝까지 읽은 것으로 보고 끝냅니다.
      (검색 결과는 최신순이라 다음 일자의 구간 밖 게시글이 먼저 나오므로 구간 안 게시글 수로 판정하지 않는다)
    - max_scrolls 번 스크롤한 뒤 읽은 화면에서도 끝나지 않으면 reached_limit=True 로 끝냅니다. (incomplete)
    :param find_articles: 현재 화면의 게시글 요소 목록을 돌려주는 함수
    :param extract_post: (article, processed_urls) -> (상태, post_data). TweetScraper.extract_post_data
    :param scroll_down: 화면을 아래로 스크롤하고 새 게시글을 기다리는 함수
    :param read_post_url: article -> 게시글 url, 읽지 못하면 None. (read_article_url)
    :param user: 수집 대상 유저 아이디 (작성자 판정에 씀)
    :param first_articles: 첫 번째로 읽을 게시글 목록 (None 이면 find_articles 로 읽음)
    :param max_scrolls: 스크롤 한도 (None 이면 SEARCH_MAX_SCROLLS)
    :param stop_after_no_new: 종료 판정 연속 횟수 (None 이면 SEARCH_NO_NEW_POSTS_STOP_COUNT)
    :param max_read_attempts: 게시글 1건(url)을 읽는 최대 횟수 (None 이면 POST_READ_MAX_ATTEMPTS)
    """
    if max_scrolls is None:
        max_scrolls = SEARCH_MAX_SCROLLS
    if stop_after_no_new is None:
        stop_after_no_new = SEARCH_NO_NEW_POSTS_STOP_COUNT
    if max_read_attempts is None:
        max_read_attempts = POST_READ_MAX_ATTEMPTS

    result = ScrollResult()
    seen_urls = set()       # 화면에서 본 게시글 url (상태와 관계없이). 새 게시글 판정에 씀
    processed_urls = set()  # POST_STATUS_OK 로 읽은 url (extract_post 의 중복 검사용. 긴 글 본문 실패 url 은 extract_post 가 넣음)
    read_attempts = {}      # url -> extract_post 로 읽은 횟수
    error_urls = set()      # 마지막으로 읽은 결과가 POST_STATUS_ERROR 인 url
    # 긴 글 본문을 끝내 읽지 못한 url. error_urls 에 넣으면 다시 읽어 중복(POST_STATUS_DUPLICATE)이 되면서 오류 기록이 지워지므로 따로 둔다
    long_text_failed_urls = set()
    unreadable = 0          # url 을 읽지 못한 게시글 요소 수
    no_new_streak = 0
    articles = first_articles if first_articles is not None else find_articles()

    while True:
        new_count = 0
        screen_urls = set()  # 이 화면에서 이미 다룬 url (같은 화면에서 두 번 읽지 않음)
        for article in articles:
            post_url = read_post_url(article)
            if not post_url:
                unreadable += 1
                continue
            if post_url in screen_urls:
                continue
            screen_urls.add(post_url)
            if post_url in seen_urls:
                # 이미 본 url 은 읽기 오류였고 횟수가 남았을 때만 다시 읽는다 (새 게시글로 세지 않음)
                if post_url not in error_urls or read_attempts.get(post_url, 0) >= max_read_attempts:
                    continue
            else:
                seen_urls.add(post_url)
                new_count += 1
                if not should_collect_author(post_url, user):
                    # 버릴 게시글이라 읽지 않는다 (긴 글이면 extract_post 가 새 탭을 열어 본문을 읽음)
                    result.other_user_urls.append(post_url)
                    continue

            read_attempts[post_url] = read_attempts.get(post_url, 0) + 1
            status, post_data = extract_post(article, processed_urls)
            if status == tsp.POST_STATUS_ERROR:
                error_urls.add(post_url)
                continue
            error_urls.discard(post_url)
            if status == tsp.POST_STATUS_OK:
                result.posts.append(post_data)
                processed_urls.add(post_data["url"])
                seen_urls.add(post_data["url"])
            elif status == tsp.POST_STATUS_OUT_OF_RANGE:
                result.out_of_range += 1
            elif status == tsp.POST_STATUS_LONG_TEXT_FAILED:
                long_text_failed_urls.add(post_url)

        result.long_text_failed = len(long_text_failed_urls)
        result.read_errors = unreadable + len(error_urls) + result.long_text_failed
        no_new_streak = 0 if new_count else no_new_streak + 1
        if no_new_streak >= stop_after_no_new:
            return result
        if result.scrolls >= max_scrolls:
            result.reached_limit = True
            return result

        scroll_down()
        result.scrolls += 1
        articles = find_articles()


def summarize_states(users: list, dates: list, states: dict, existing_skipped=None) -> tuple:
    """
    대상 유저·일자의 상태 파일 기록을 셉니다.
    :param states: user -> (ymd -> 상태 항목)
    :param existing_skipped: 이번 실행에서 GCS 기존 파일이 있어 검색하지 않은 (user, ymd) 목록.
                             상태 파일에 남은 예전 기록과 관계없이 STATUS_GCS_EXISTS 로 셉니다.
    :return: (상태별 건수 Counter, GCS 처리 결과별 건수 Counter)
             상태 기록이 없으면 STATUS_PENDING 으로 셉니다. GCS 처리 결과는 ok 인 건만 셉니다.
    """
    existing_skipped = set(existing_skipped or [])
    status_counts = Counter({status: 0 for status in STATUSES + (STATUS_GCS_EXISTS, STATUS_PENDING)})
    gcs_counts = Counter({result: 0 for result in GCS_RESULTS})
    for user in users:
        entries = states.get(user) or {}
        for ymd in dates:
            if (user, ymd) in existing_skipped:
                status_counts[STATUS_GCS_EXISTS] += 1
                continue
            entry = entries.get(ymd)
            status = entry.get("status") if isinstance(entry, dict) else None
            if status not in STATUSES:
                status = STATUS_PENDING
            status_counts[status] += 1
            if status == STATUS_OK:
                gcs_counts[entry.get("gcs") or GCS_NONE] += 1
    return status_counts, gcs_counts


def make_state_entry(status: str, posts: int, gcs: str, updated_at: str, detail: str = None,
                     compare: dict = None, include_replies: bool = False) -> dict:
    """
    상태 파일의 유저·일자 항목을 만듭니다. include_replies 는 그 수집의 답글 포함 여부입니다.
    detail(오류·incomplete 사유)과 compare(GCS 기존 파일과의 url 비교 건수)는 값이 있을 때만 넣습니다.
    """
    entry = {"status": status, "posts": posts, "gcs": gcs, "include_replies": bool(include_replies),
             "updated_at": updated_at}
    if detail:
        entry["detail"] = detail
    if compare is not None:
        entry["compare"] = compare
    return entry


def short_error(e: Exception, limit: int = 300) -> str:
    """상태 파일에 남길 예외 요약 (예외 이름 + 메시지 첫 줄, limit 자 이내)"""
    message = str(e).strip().splitlines()[0] if str(e).strip() else ""
    text = f"{type(e).__name__}: {message}" if message else type(e).__name__
    return text[:limit]


# ============================================================
# 로컬 파일 (수집 결과, 상태)
# ============================================================

def serialize_posts(posts: list) -> bytes:
    """일일 수집과 같은 형식({"data": [...]}, ensure_ascii=False, indent=4)으로 직렬화합니다."""
    return json.dumps({"data": posts}, ensure_ascii=False, indent=4).encode("utf-8")


def parse_posts_obj(obj) -> list:
    """{"data": [게시글(dict) 목록]} 에서 게시글 목록을 꺼냅니다. 형식이 다르면 PostsFormatError."""
    posts = obj.get("data") if isinstance(obj, dict) else None
    if not isinstance(posts, list) or not all(isinstance(post, dict) for post in posts):
        raise PostsFormatError('{"data": [게시글(dict) 목록]} 형식이 아님')
    return posts


def parse_posts_bytes(data: bytes) -> list:
    """{user}_posts.json 내용을 게시글 목록으로 읽습니다. 형식이 다르면 PostsFormatError."""
    try:
        obj = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as e:
        raise PostsFormatError(f"JSON 파싱 오류: {e}") from e
    return parse_posts_obj(obj)


def local_posts_path(user: str, ymd: str, work_dir: str = None) -> str:
    """로컬 수집 결과 경로: {work_dir}/{yyyymmdd}/{user}_posts.json"""
    return os.path.join(work_dir or WORK_DIR, ymd, f"{user}_posts.json")


def state_path(user: str, work_dir: str = None) -> str:
    """유저별 상태 파일 경로: {work_dir}/state/{user}.json"""
    return os.path.join(work_dir or WORK_DIR, STATE_DIR_NAME, f"{user}.json")


def write_json_atomic(path: str, obj):
    """
    JSON 을 같은 폴더의 임시 파일에 쓴 뒤 교체합니다. 쓰는 도중 끊겨도 기존 파일이 깨지지 않습니다.
    형식은 ensure_ascii=False, indent=4 입니다.
    """
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp_path = f"{path}.{os.getpid()}.tmp"
    try:
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False, indent=4)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, path)
    except BaseException:
        try:
            os.remove(tmp_path)
        except OSError:
            pass
        raise


def save_local_posts(path: str, posts: list):
    """수집 결과를 {"data": [...]} 형식으로 저장합니다."""
    write_json_atomic(path, {"data": posts})


def load_local_posts(path: str):
    """
    로컬 수집 결과의 게시글 목록을 읽습니다.
    파일이 없으면 None, 읽지 못하거나 형식이 다르면 WARNING 을 남기고 None 입니다.
    """
    if not os.path.exists(path):
        return None
    try:
        with open(path, "rb") as f:
            return parse_posts_bytes(f.read())
    except (OSError, PostsFormatError) as e:
        logger.warning(f"로컬 수집 결과 파일을 읽지 못했습니다: {path} ({e})")
        return None


def load_state(path: str) -> dict:
    """
    유저별 상태 파일에서 일자별 항목(ymd -> 항목)을 읽습니다.
    파일이 없으면 빈 dict, 읽지 못하거나 형식이 다르면 WARNING 을 남기고 빈 dict 입니다. (그 유저는 처음부터 수집)
    """
    if not os.path.exists(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            obj = json.load(f)
    except (OSError, UnicodeDecodeError, ValueError) as e:
        logger.warning(f"상태 파일을 읽지 못해 기록이 없는 것으로 봅니다: {path} ({e})")
        return {}
    dates = obj.get("dates") if isinstance(obj, dict) else None
    if not isinstance(dates, dict):
        logger.warning(f"상태 파일 형식이 올바르지 않아 기록이 없는 것으로 봅니다: {path}")
        return {}
    return {ymd: entry for ymd, entry in dates.items() if isinstance(entry, dict)}


def save_state(path: str, user: str, entries: dict):
    """유저별 상태 파일을 저장합니다. (일자 순으로 정렬, 임시 파일에 쓴 뒤 교체)"""
    write_json_atomic(path, {"user": user, "dates": dict(sorted(entries.items()))})


# ============================================================
# GCS 입출력
# ============================================================

@dataclass
class GcsPostsFile:
    posts: list
    generation: int


class GcsHistoryStore:
    """
    수집 결과({user}_posts.json)의 GCS 입출력과 쿠키 내려받기.
    run_history 가 쓰는 메서드: download_cookies(), read_posts(), upload_posts()
    """

    def __init__(self, bucket):
        self.bucket = bucket

    @staticmethod
    def posts_name(ymd: str, user: str) -> str:
        return f"{DATA_BASE_PATH}/{ymd}/{user}_posts.json"

    def gs_uri(self, name: str) -> str:
        return f"gs://{self.bucket.name}/{name}"

    def download_cookies(self) -> bool:
        """
        X 로그인 쿠키(gs://gcs-private-pjt-data/config/20000101/tweet_cookies.json)를 프로젝트 루트로 내려받습니다.
        (src/main.py 의 download_tweet_cookies 와 같은 호출. 쿠키 값은 로그에 남기지 않음)
        :return: 성공하면 True, 실패하면(반환값이 0 이 아니거나 예외 발생) False
        """
        try:
            ret = gcs_download_json.download_gcs_to_local(file_name=COOKIE_FILE_NAME,
                                                          bucket_name=BUCKET_NAME,
                                                          gcs_base_path=COOKIE_GCS_BASE_PATH,
                                                          date_str=COOKIE_GCS_DATE,
                                                          local_file_path=pjt_home_path)
        except Exception as e:
            logger.error(f"{COOKIE_FILE_NAME} 다운로드 중 오류 발생: {e}", exc_info=True)
            return False

        if ret != 0:
            logger.error(f"{COOKIE_FILE_NAME} 다운로드 실패 (반환값: {ret}, 1: GCS 에 파일 없음, 2: 버킷 접근 오류)")
            return False
        return True

    def read_posts(self, ymd: str, user: str):
        """
        GCS 의 유저·일자 파일을 generation 과 함께 읽습니다.
        :return: GcsPostsFile, 파일이 없으면 None
        :raise PostsFormatError: 형식이 다를 때 (파일은 있음)
        GCS 접근 오류는 그대로 올립니다.
        """
        blob = self.bucket.get_blob(self.posts_name(ymd, user))
        if blob is None:
            return None
        data = blob.download_as_bytes(if_generation_match=blob.generation)
        return GcsPostsFile(posts=parse_posts_bytes(data), generation=blob.generation)

    def upload_posts(self, ymd: str, user: str, content: bytes, if_generation_match: int) -> str:
        """
        유저·일자 파일을 generation 조건으로 올립니다.
        :param if_generation_match: 0 이면 파일이 없을 때만, 그 밖에는 읽을 때의 generation 일 때만 씁니다.
        :return: 올린 파일의 gs:// 경로
        :raise ConcurrentModificationError: 확인한 뒤 다른 실행이 파일을 만들었거나 바꾼 경우
        """
        name = self.posts_name(ymd, user)
        blob = self.bucket.blob(name)
        try:
            blob.upload_from_string(content, content_type="application/json",
                                    if_generation_match=if_generation_match)
        except PreconditionFailed:
            raise ConcurrentModificationError(f"GCS 파일({self.gs_uri(name)})이 확인한 뒤 바뀌었습니다")
        return self.gs_uri(name)


def create_store():
    from google.cloud import storage
    return GcsHistoryStore(storage.Client().bucket(BUCKET_NAME))


def log_url_compare(tag: str, compare: dict):
    """GCS 기존 파일과의 url 비교 건수와, 한쪽에만 있는 url 을 로그로 남깁니다."""
    counts = count_compare(compare)
    logger.info(f"{tag} GCS 기존 파일과 url 비교: 공통 {counts['common']}건, "
                f"검색에만 {counts['search_only']}건, 기존 파일에만 {counts['existing_only']}건")
    for url in compare.get("search_only") or []:
        logger.info(f"{tag}   검색에만 있음: {url}")
    for url in compare.get("existing_only") or []:
        logger.info(f"{tag}   기존 파일에만 있음: {url}")


def gcs_posts_exists(store, user: str, ymd: str):
    """
    GCS 에 같은 유저·일자 파일이 있는지 확인합니다. (--execute --on-exists skip 에서 검색 전에 확인)
    형식이 깨진 파일도 있는 것으로 봅니다. 확인에 실패하면 WARNING 을 남기고 None 을 돌려줍니다.
    :return: 있으면 True, 없으면 False, 확인 실패면 None
    """
    try:
        return store.read_posts(ymd, user) is not None
    except PostsFormatError:
        return True
    except Exception as e:
        logger.warning(f"[{user} {ymd}] GCS 기존 파일을 확인하지 못해 수집을 진행합니다: {e}", exc_info=True)
        return None


def preview_compare(store, user: str, ymd: str, posts: list):
    """
    미리보기: GCS 에 같은 유저·일자 파일이 있으면 url 을 비교해 로그로 남깁니다. GCS 에 쓰지 않습니다.
    GCS 를 읽지 못하면 WARNING 만 남깁니다.
    :return: 비교 건수 dict (count_compare), 기존 파일이 없거나 읽지 못하면 None
    """
    tag = f"[{user} {ymd}]"
    try:
        existing = store.read_posts(ymd, user)
    except PostsFormatError as e:
        logger.warning(f"{tag} GCS 기존 파일 형식이 올바르지 않아 비교하지 못했습니다: {e}")
        return None
    except Exception as e:
        logger.warning(f"{tag} GCS 기존 파일을 읽지 못해 비교하지 못했습니다: {e}", exc_info=True)
        return None

    if existing is None:
        logger.info(f"{tag} GCS 에 기존 파일이 없습니다. (미리보기)")
        return None
    compare = compare_post_urls(posts, existing.posts)
    log_url_compare(tag, compare)
    return count_compare(compare)


@dataclass
class GcsOutcome:
    result: str = None    # GCS_UPLOADED, GCS_SKIPPED, GCS_MERGED. 반영에 실패하면 None
    compare: dict = None  # 기존 파일과의 url 비교 건수 (기존 파일을 읽었을 때만)


def reflect_to_gcs(store, user: str, ymd: str, posts: list, on_exists: str) -> GcsOutcome:
    """
    수집한 게시글을 GCS 에 반영합니다. 오류는 ERROR 로그만 남기고 result=None 으로 돌려줍니다. (다음 실행에서 다시 반영)
    - 파일이 없으면 올립니다(uploaded). 확인한 뒤 다른 실행이 만들었으면 올리지 않습니다.
    - 파일이 있으면 skip 은 그대로 두고(skipped), merge 는 기존 항목을 그대로 둔 채 없는 url 만 뒤에 붙여
      올립니다(merged, 붙일 게시글이 없으면 올리지 않음). 읽은 뒤 다른 실행이 바꿨으면 올리지 않습니다.
    - 기존 파일 형식이 잘못됐으면 skip 은 그대로 두고(skipped), merge 는 반영하지 않습니다.
    """
    tag = f"[{user} {ymd}]"
    try:
        existing = store.read_posts(ymd, user)
    except PostsFormatError as e:
        if on_exists == ON_EXISTS_SKIP:
            logger.warning(f"{tag} GCS 기존 파일 형식이 올바르지 않지만 --on-exists skip 이라 그대로 둡니다: {e}")
            return GcsOutcome(GCS_SKIPPED)
        logger.error(f"{tag} GCS 기존 파일 형식이 올바르지 않아 병합하지 않습니다: {e}")
        return GcsOutcome()
    except Exception as e:
        logger.error(f"{tag} GCS 기존 파일 확인 중 오류 발생: {e}", exc_info=True)
        return GcsOutcome()

    counts = None
    try:
        if existing is None:
            uri = store.upload_posts(ymd, user, serialize_posts(posts), if_generation_match=0)
            logger.info(f"{tag} GCS 에 새로 올렸습니다. (게시글 {len(posts)}건) {uri}")
            return GcsOutcome(GCS_UPLOADED)

        compare = compare_post_urls(posts, existing.posts)
        log_url_compare(tag, compare)
        counts = count_compare(compare)
        if on_exists != ON_EXISTS_MERGE:
            logger.info(f"{tag} GCS 에 기존 파일이 있어 그대로 둡니다. (--on-exists skip)")
            return GcsOutcome(GCS_SKIPPED, counts)

        merged, added = merge_posts(existing.posts, posts)
        if added == 0:
            logger.info(f"{tag} 기존 파일에 없는 게시글이 없어 올리지 않습니다. (--on-exists merge)")
            return GcsOutcome(GCS_MERGED, counts)
        uri = store.upload_posts(ymd, user, serialize_posts(merged), if_generation_match=existing.generation)
        logger.info(f"{tag} 기존 파일 {len(existing.posts)}건 뒤에 {added}건을 붙여 올렸습니다. {uri}")
        return GcsOutcome(GCS_MERGED, counts)
    except ConcurrentModificationError as e:
        logger.error(f"{tag} {e}. 이번에는 반영하지 않습니다. (다시 실행하면 반영합니다)")
        return GcsOutcome(compare=counts)
    except Exception as e:
        logger.error(f"{tag} GCS 업로드 중 오류 발생: {e}", exc_info=True)
        return GcsOutcome(compare=counts)


# ============================================================
# 검색 화면 수집 (Selenium)
# ============================================================

@dataclass
class CollectResult:
    status: str                                  # STATUS_OK, STATUS_EMPTY, STATUS_INCOMPLETE, STATUS_ERROR
    posts: list = field(default_factory=list)    # 읽은 게시글 (url, id, created_at, text, image_urls)
    detail: str = None                           # error·incomplete 사유
    scrolls: int = 0
    read_errors: int = 0
    out_of_range: int = 0                        # 수집 구간 밖이라 뺀 게시글 수 (ScrollResult.out_of_range)
    other_users: int = 0                         # 다른 유저 게시글이라 읽지 않은 수 (ScrollResult.other_users)


def read_article_url(article):
    """
    게시글 요소의 url(POST_LINK_XPATH 의 href. extract_post_data 가 읽는 요소와 같음)만 가볍게 읽습니다.
    요소가 없거나(NoSuchElementException) 화면에서 사라졌거나(StaleElementReferenceException),
    href 가 비었거나 문자열이 아니면 None 입니다. 그 밖의 예외는 그대로 올립니다.
    """
    try:
        post_url = article.find_element(By.XPATH, POST_LINK_XPATH).get_attribute("href")
    except (NoSuchElementException, StaleElementReferenceException):
        return None
    return post_url if isinstance(post_url, str) and post_url else None


class SearchCollector:
    """
    X 검색 화면에서 유저·일자 하루치 게시글을 읽는 수집기. 로그인·게시글 읽기는 TweetScraper 를 다시 씁니다.
    run_history 가 쓰는 메서드: start(), collect_day(), abort(), close()
    """

    def __init__(self, scraper=None, sleep=None, uniform=None, max_scrolls: int = None, read_post_url=None):
        """
        :param read_post_url: article -> 게시글 url 또는 None (None 이면 read_article_url). 테스트용
        """
        # TweetScraper() 는 브라우저를 띄우지 않는다 (start 에서 띄움)
        self.scraper = scraper if scraper is not None else tsp.TweetScraper()
        self._sleep = sleep or time.sleep
        self._uniform = uniform or random.uniform
        self._read_post_url = read_post_url or read_article_url
        self.max_scrolls = SEARCH_MAX_SCROLLS if max_scrolls is None else max_scrolls

    def start(self) -> bool:
        """브라우저를 띄우고 쿠키로 로그인합니다. :return: 수집을 계속해도 되면 True"""
        self.scraper.set_webdriver()
        return self.scraper.login_with_cookies()

    def abort(self, tag: str, reason: str):
        """로그인 상태를 재확인해 원인에 맞는 ERROR 로그를 남기고 예외를 올립니다. (TweetScraper._abort_scraping)"""
        self.scraper._abort_scraping(tag, reason)

    def close(self):
        """브라우저를 닫습니다. 띄우지 않았으면 아무것도 하지 않습니다."""
        driver = getattr(self.scraper, "driver", None)
        if driver is None:
            return
        try:
            driver.quit()
        except Exception as e:
            logger.warning(f"브라우저 종료 중 오류 발생: {e}")

    def _current_url(self) -> str:
        """현재 URL. 읽지 못하거나 문자열이 아니면 빈 문자열"""
        try:
            current_url = self.scraper.driver.current_url
        except Exception:
            return ""
        return current_url if isinstance(current_url, str) else ""

    def _find_articles(self) -> list:
        return self.scraper.driver.find_elements(By.XPATH, SEARCH_ARTICLE_XPATH)

    def _scroll_down(self):
        # 페이지 맨 아래로 스크롤하고 새 게시글이 나올 때까지 기다린다 (일일 수집과 같은 방식)
        self.scraper.driver.execute_script("window.scrollTo(0, document.body.scrollHeight);")
        self._sleep(self._uniform(*SCROLL_WAIT_RANGE))

    def collect_day(self, user: str, ymd: str, include_replies: bool = False) -> CollectResult:
        """
        유저·일자 하루치 검색 화면(최신순)을 열어 끝까지 스크롤하며 게시글을 읽습니다.
        - 수집 구간은 그 일자 00:00:00 UTC ~ 다음 일자 00:00:00 UTC - 1마이크로초 (set_target_date_range)
        - 게시글 또는 결과 없음 화면이 나올 때까지 기다립니다. 결과 없음 화면이면 empty, 둘 다 나오지 않으면 error
        - 로그인 화면으로 이동했으면 error (화면을 연 직후와 다 읽은 뒤 확인)
        - 그 밖의 판정은 scroll_and_collect, judge_collect_status 를 따릅니다.
        - 읽지 않고 건너뛴 다른 유저 게시글의 url 은 INFO 로그로 한 번 남깁니다.
        - 긴 글 집계와 한도는 시작할 때 되돌려 유저·일자마다 새로 셉니다. (TweetScraper.reset_long_post_counts)
          끝내 읽지 못한 긴 글은 읽기 오류로 세고, 있으면 그 건수를 결과 로그와 error 사유에 함께 남깁니다.
        Selenium 예외 중 extract_post_data·read_article_url 이 처리하지 않는 것은 그대로 올립니다.
        (run_history 가 error 로 기록)
        """
        tag = f"[{user} {ymd}]"
        start, end = day_range(ymd)
        self.scraper.set_target_date_range(start, end)
        # 객체 하나로 여러 유저·일자를 수집하므로, 앞 일자에서 쓴 긴 글 한도가 이어지지 않게 한다
        self.scraper.reset_long_post_counts()

        search_url = build_search_url(user, ymd, include_replies)
        logger.info(f"{tag} 검색 화면을 엽니다: {search_url}")
        self.scraper.driver.get(search_url)

        try:
            self.scraper.wait.until(EC.presence_of_element_located((By.XPATH, SEARCH_RESULT_XPATH)))
            appeared = True
        except TimeoutException:
            appeared = False

        current_url = self._current_url()
        if tsp.is_login_page_url(current_url):
            return CollectResult(STATUS_ERROR, detail=f"로그인 화면으로 이동됨 (현재 URL: {current_url})")
        if not appeared:
            return CollectResult(STATUS_ERROR, detail="게시글과 결과 없음 화면이 모두 나오지 않음")

        # 첫 화면이 다 그려질 시간을 둔다
        self._sleep(self._uniform(*SEARCH_SETTLE_WAIT_RANGE))
        articles = self._find_articles()
        has_empty_state = False
        if not articles:
            has_empty_state = bool(self.scraper.driver.find_elements(By.XPATH, SEARCH_EMPTY_STATE_XPATH))
        page = judge_search_page(bool(articles), has_empty_state)
        if page == STATUS_EMPTY:
            logger.info(f"{tag} 검색 결과 없음 화면입니다.")
            return CollectResult(STATUS_EMPTY)
        if page == STATUS_ERROR:
            return CollectResult(STATUS_ERROR, detail="결과가 나타난 뒤 게시글과 결과 없음 화면이 모두 사라짐")

        scroll_result = scroll_and_collect(find_articles=self._find_articles,
                                           extract_post=self.scraper.extract_post_data,
                                           scroll_down=self._scroll_down,
                                           read_post_url=self._read_post_url,
                                           user=user,
                                           first_articles=articles,
                                           max_scrolls=self.max_scrolls)
        if scroll_result.other_user_urls:
            logger.info(f"{tag} 다른 유저의 게시글 {scroll_result.other_users}건은 읽지 않고 건너뛰었습니다: "
                        f"{scroll_result.other_user_urls}")

        # 스크롤하는 동안 로그인 화면으로 이동했으면 읽은 게시글이 일부뿐이므로 오류로 본다
        current_url = self._current_url()
        if tsp.is_login_page_url(current_url):
            return CollectResult(STATUS_ERROR, posts=scroll_result.posts,
                                 detail=f"스크롤 중 로그인 화면으로 이동됨 (현재 URL: {current_url})",
                                 scrolls=scroll_result.scrolls, read_errors=scroll_result.read_errors,
                                 out_of_range=scroll_result.out_of_range, other_users=scroll_result.other_users)

        status = judge_collect_status(len(scroll_result.posts), scroll_result.read_errors,
                                      scroll_result.reached_limit)
        read_error_text = f"읽기 오류 {scroll_result.read_errors}회"
        if scroll_result.long_text_failed:
            read_error_text += f", 그중 긴 글 본문 실패 {scroll_result.long_text_failed}건"
        detail = None
        if status == STATUS_INCOMPLETE:
            detail = (f"스크롤 한도({self.max_scrolls}회)에 닿음 (읽은 게시글 {len(scroll_result.posts)}건)")
        elif status == STATUS_ERROR:
            detail = f"게시글을 읽지 못함 ({read_error_text})"
        logger.info(f"{tag} 스크롤 {scroll_result.scrolls}회, 게시글 {len(scroll_result.posts)}건, "
                    f"구간 밖 {scroll_result.out_of_range}건, 다른 유저 {scroll_result.other_users}건, "
                    f"{read_error_text} -> {status}")
        return CollectResult(status, posts=scroll_result.posts, detail=detail,
                             scrolls=scroll_result.scrolls, read_errors=scroll_result.read_errors,
                             out_of_range=scroll_result.out_of_range, other_users=scroll_result.other_users)


# ============================================================
# 실행
# ============================================================

@dataclass
class WorkItem:
    user: str
    ymd: str
    action: str   # ACTION_COLLECT, ACTION_UPLOAD, ACTION_SKIP


def plan_work(users: list, dates: list, states: dict, execute: bool, on_exists: str, has_local_file,
              include_replies: bool = False) -> list:
    """
    유저 순서대로, 각 유저 안에서 일자 순서대로 처리 방법(decide_action)을 정합니다.
    GCS 기존 파일 확인(--execute --on-exists skip)은 여기서 하지 않고 run_history 가 검색 직전에 합니다.
    :param states: user -> (ymd -> 상태 항목)
    :param has_local_file: (user, ymd) -> 로컬 수집 결과를 읽을 수 있는지. ok 이고 --execute 일 때만 부릅니다.
    :param include_replies: 이번 실행의 답글 포함 여부
    """
    work = []
    for user in users:
        entries = states.get(user) or {}
        for ymd in dates:
            entry = entries.get(ymd)
            needs_local = execute and isinstance(entry, dict) and entry.get("status") == STATUS_OK
            local = bool(has_local_file(user, ymd)) if needs_local else False
            work.append(WorkItem(user, ymd, decide_action(entry, execute, on_exists, local, include_replies)))
    return work


@dataclass
class RunSummary:
    exit_code: int = 0
    stop_reason: str = None    # signal, max_minutes, consecutive_failures, login_failed, cookie_download_failed
    planned: Counter = field(default_factory=Counter)      # 처리 방법별 계획 건수
    collected: Counter = field(default_factory=Counter)    # 이번 실행에서 수집한 건의 상태별 건수
    reflected: int = 0                                     # 이번 실행에서 로컬 파일로 반영만 시도한 건수
    gcs_results: Counter = field(default_factory=Counter)  # 이번 실행의 GCS 처리 결과별 건수
    gcs_failures: int = 0                                  # 이번 실행에서 GCS 반영에 실패한 건수 (--execute)
    processed: list = field(default_factory=list)          # 이번 실행에서 처리(수집·반영)한 (user, ymd)
    # 이번 실행에서 GCS 에 기존 파일이 있어 검색하지 않은 (user, ymd) (--execute --on-exists skip). 건수는 len()
    existing_skipped: list = field(default_factory=list)
    # --upload-only: 수집이 필요해 검색하지 않고 넘긴 (user, ymd, 사유 NOT_COLLECTED_*). 건수는 len()
    not_collected: list = field(default_factory=list)
    upload_planned: int = 0                                # --upload-only 미리보기: 올릴 건수


def _urls_for_log(posts: list) -> list:
    """로그에 남길 게시글 url 목록 (dict 가 아니면 형식 이름)"""
    return [post.get("url") if isinstance(post, dict) else type(post).__name__ for post in posts]


def _collect_one(collector, user: str, ymd: str, include_replies: bool, work_dir: str) -> CollectResult:
    """
    유저·일자 1건을 수집하고, ok 이면 그 유저·그 일자 게시글만 남겨 로컬에 저장합니다.
    예외는 잡아 error 로 돌려줍니다. (로컬 저장 실패도 error)
    """
    tag = f"[{user} {ymd}]"
    try:
        result = collector.collect_day(user, ymd, include_replies)
        if result.status != STATUS_OK:
            return result

        posts, out_of_day = filter_posts_for_day(result.posts, ymd)
        if out_of_day:
            logger.warning(f"{tag} 그 일자(UTC) 밖이거나 작성 시각을 해석하지 못한 게시글 {len(out_of_day)}건을 뺐습니다: "
                           f"{_urls_for_log(out_of_day)}")
        posts, other_user = filter_posts_by_author(posts, user)
        if other_user:
            logger.warning(f"{tag} 다른 유저의 게시글 {len(other_user)}건을 뺐습니다: {_urls_for_log(other_user)}")
        counts = dict(scrolls=result.scrolls, read_errors=result.read_errors,
                      out_of_range=result.out_of_range, other_users=result.other_users)
        if not posts:
            return CollectResult(STATUS_EMPTY, **counts)

        for i, post in enumerate(posts, start=1):
            logger.info(f"{tag}   [{i}] {post.get('created_at')} {post.get('url')} "
                        f"(이미지 {len(post.get('image_urls') or [])}장)")
        path = local_posts_path(user, ymd, work_dir)
        save_local_posts(path, posts)
        logger.info(f"{tag} 게시글 {len(posts)}건을 '{path}' 에 저장했습니다.")
        return CollectResult(STATUS_OK, posts=posts, **counts)
    except Exception as e:
        logger.error(f"{tag} 수집 중 오류가 발생했습니다: {e}", exc_info=True)
        return CollectResult(STATUS_ERROR, detail=short_error(e))


def log_run_summary(summary: RunSummary, users: list, dates: list, states: dict, mode: str,
                    upload_only: bool = False, execute: bool = False):
    """
    대상 유저·일자의 상태별 건수, GCS 처리 결과별 건수(ok 인 건), 이번 실행의 처리 건수를 한 줄로 남깁니다.
    이번 실행에서 GCS 기존 파일이 있어 검색하지 않은 건은 상태 파일의 예전 기록과 관계없이 '검색 생략'으로 셉니다.
    error·incomplete 가 있거나 이번 실행에서 GCS 반영에 실패한 건이 있으면 WARNING 입니다.
    upload_only 이면 '이번 실행 [...]' 뒤(중단 사유 앞)에 받지 못한 건수와 사유별 건수를, 미리보기(execute 아님)면 그 뒤에
    올릴 건수를 덧붙이고, 받지 못한 건이나 GCS 반영 실패가 있으면 WARNING 입니다.
    기존 모드의 문장은 바꾸지 않습니다. (scripts/run_tweet_scrapper_history_driver.sh 가 grep 함)
    """
    status_counts, gcs_counts = summarize_states(users, dates, states, summary.existing_skipped)
    msg = (f"수집 결과 ({mode}): 대상 {len(users) * len(dates)}건 "
           f"[ok {status_counts[STATUS_OK]}, empty {status_counts[STATUS_EMPTY]}, "
           f"incomplete {status_counts[STATUS_INCOMPLETE]}, error {status_counts[STATUS_ERROR]}, "
           f"검색 생략(GCS 기존 파일) {status_counts[STATUS_GCS_EXISTS]}, 미수집 {status_counts[STATUS_PENDING]}], "
           f"GCS(ok 건) [uploaded {gcs_counts[GCS_UPLOADED]}, merged {gcs_counts[GCS_MERGED]}, "
           f"skipped {gcs_counts[GCS_SKIPPED]}, none {gcs_counts[GCS_NONE]}], "
           f"이번 실행 [수집 {sum(summary.collected.values())}건, 반영만 {summary.reflected}건, "
           f"GCS 기존 파일이 있어 검색하지 않음 {len(summary.existing_skipped)}건, "
           f"건너뜀 {summary.planned[ACTION_SKIP]}건, GCS 반영 실패 {summary.gcs_failures}건]")
    if upload_only:
        reasons = Counter(reason for _user, _ymd, reason in summary.not_collected)
        msg += (f", 받지 못함 {len(summary.not_collected)}건 ("
                + ", ".join(f"{label} {reasons[reason]}" for reason, label in NOT_COLLECTED_LABELS) + ")")
        if not execute:
            msg += f", 올릴 건 {summary.upload_planned}건"
    if summary.stop_reason:
        msg += f", 중단 사유 {summary.stop_reason} (종료 코드 {summary.exit_code})"

    if upload_only:
        if summary.not_collected or summary.gcs_failures:
            logger.warning(msg + " - 받지 못한 건은 --upload-only 로 올리지 않습니다. "
                                 "GCS 반영에 실패한 건은 같은 명령으로 다시 실행하면 다시 올립니다.")
        else:
            logger.info(msg)
    elif status_counts[STATUS_ERROR] or status_counts[STATUS_INCOMPLETE] or summary.gcs_failures:
        logger.warning(msg + " - error·incomplete 는 같은 명령으로 다시 실행하면 다시 수집합니다.")
    else:
        logger.info(msg)


def run_history(users: list, dates: list, collector, store, execute: bool = False,
                on_exists: str = ON_EXISTS_SKIP, include_replies: bool = False, local_cookies: bool = False,
                max_minutes: float = None, delay_range: tuple = DEFAULT_DELAY_RANGE,
                stop_requested=None, work_dir: str = None, sleep=None, uniform=None,
                monotonic=None, now=None, no_gcs: bool = False, upload_only: bool = False) -> RunSummary:
    """
    유저 순서대로, 각 유저 안에서 오래된 일자부터 유저·일자 1건씩 처리합니다. (모듈 설명의 1~4)
    - execute 이고 on_exists 가 skip 이면, 수집할 건(collect)마다 검색 전에 GCS 에 같은 유저·일자 파일이 있는지
      확인합니다(gcs_posts_exists). 있으면 검색하지 않고 상태 파일에도 기록하지 않으며, 검색 사이 대기·연속 실패 수에
      영향을 주지 않습니다(summary.existing_skipped 에 남김). 확인에 실패하면 WARNING 후 수집합니다.
    - 쿠키 다운로드(local_cookies 가 아니면)와 브라우저 시작·로그인은 실제로 검색할 첫 건에서 합니다.
      그래서 검색할 건이 없으면(모두 건너뜀·반영만·GCS 기존 파일) 브라우저를 띄우지 않습니다.
      쿠키 다운로드나 로그인에 실패하면 그 건부터 처리하지 않고 종료 코드 1 입니다.
      (그 앞의 반영만 하는 건과 GCS 기존 파일 확인은 이미 처리됐을 수 있습니다)
    - 유저·일자 1건이 끝날 때마다 상태 파일을 저장합니다. 수집한 건에는 include_replies 를 기록합니다.
    - 수집 사이에는 delay_range 범위에서 무작위로 기다립니다. (첫 수집 전에는 기다리지 않음)
    - 수집이 tsp.MAX_CONSECUTIVE_SCRAPE_FAILURES 건 연속 error 이면 collector.abort 로 로그인을 재확인하고
      중단합니다(종료 코드 1). error 가 아닌 결과(ok·empty·incomplete)가 나오면 연속 실패 수를 0 으로 되돌립니다.
    - 시간 한도와 종료 신호는 각 건을 시작할 때와 수집 전 대기 뒤에 확인합니다. 처리 중인 건은 끝까지 처리합니다.
      시간 한도는 종료 코드 0, 종료 신호는 1 입니다.
    - no_gcs 이면 store 를 전혀 쓰지 않습니다(None 이어도 됨). 미리보기의 GCS 기존 파일 비교를 생략하고(INFO 로그 1번),
      상태 파일은 미리보기와 같게(GCS none, compare 없음) 기록합니다.
    - upload_only 이면 쿠키를 내려받지 않고 collector 를 전혀 쓰지 않습니다(None 이어도 됨). 계획은 execute 와 같게 세워
      (ok·GCS none 은 반영, --on-exists merge 이면 GCS skipped 도 반영) 반영할 건만 처리하고, 수집할 건(collect)은
      검색·GCS 기존 파일 확인 없이 summary.not_collected 에 사유(explain_collect)와 함께 남기고 넘깁니다(상태 파일 기록 없음).
      execute 가 아니면(업로드 미리보기) store 도 쓰지 않고(None 이어도 됨) 반영할 건을 summary.upload_planned 로만 셉니다.
      종료 코드는 종료 신호 또는 GCS 반영 실패가 있으면 1, 그 밖에는 0 입니다. (받지 못한 건은 요약 로그의 WARNING 만)
    :param collector: start() -> bool, collect_day(user, ymd, include_replies) -> CollectResult,
                      abort(tag, reason), close() 를 가진 수집기 (SearchCollector). upload_only 이면 쓰지 않음
    :param store: download_cookies() -> bool, read_posts(ymd, user) -> GcsPostsFile|None,
                  upload_posts(ymd, user, content, if_generation_match) -> str 를 가진 저장소 (GcsHistoryStore)
    :param stop_requested: 종료 신호를 받았으면 True 를 돌려주는 함수
    :param work_dir: 로컬 작업 폴더 (None 이면 WORK_DIR)
    :param sleep, uniform, monotonic, now: 테스트용 (None 이면 time.sleep, random.uniform, time.monotonic, utc_now)
    :param no_gcs: GCS 를 쓰지 않음 (--no-gcs). execute=False, local_cookies=True 일 때만 받습니다.
    :param upload_only: 수집하지 않고 로컬 파일만 반영 (--upload-only). no_gcs 와 함께 받지 않습니다.
    :raise ValueError: no_gcs 인데 execute 이거나 local_cookies 가 아닐 때 (GCS 를 써야 하는 조합),
                       upload_only 와 no_gcs 를 함께 줬을 때
    """
    if no_gcs and (execute or not local_cookies):
        raise ValueError("no_gcs 는 execute=False, local_cookies=True 일 때만 쓸 수 있습니다.")
    if upload_only and no_gcs:
        raise ValueError("upload_only 는 no_gcs 와 함께 쓸 수 없습니다.")
    work_dir = work_dir or WORK_DIR
    stop_requested = stop_requested or (lambda: False)
    sleep = sleep or time.sleep
    uniform = uniform or random.uniform
    monotonic = monotonic or time.monotonic
    now = now or utc_now

    summary = RunSummary()
    # 시작·요약 로그에 --no-gcs 를 드러낸다 (요약의 GCS 건수는 상태 파일 기록일 뿐 이번 실행은 GCS 를 읽지 않음)
    if upload_only:
        mode = "업로드만 실행" if execute else "업로드만 미리보기"
    else:
        mode = "실행" if execute else ("미리보기 --no-gcs" if no_gcs else "미리보기")
    deadline = monotonic() + max_minutes * 60 if max_minutes else None

    include_replies = bool(include_replies)
    # 업로드만 모드는 수집할 건을 검색하지 않으므로 검색 전 GCS 확인도 하지 않는다
    check_gcs_before_search = execute and on_exists == ON_EXISTS_SKIP and not upload_only
    states = {user: load_state(state_path(user, work_dir)) for user in users}
    # 업로드만 미리보기도 --execute 때와 같은 계획을 세운다 (올릴 건·받지 못할 건을 미리 보여 줌)
    work = plan_work(users, dates, states, execute or upload_only, on_exists,
                     has_local_file=lambda u, d: load_local_posts(local_posts_path(u, d, work_dir)) is not None,
                     include_replies=include_replies)
    summary.planned.update(item.action for item in work)
    if upload_only:
        logger.info(f"run ({mode}): 대상 {len(work)}건 (유저 {len(users)}명 x 일자 {len(dates)}일) - "
                    f"올릴 건 {summary.planned[ACTION_UPLOAD]}건, "
                    f"받지 못함(수집이 필요해 검색하지 않음) {summary.planned[ACTION_COLLECT]}건, "
                    f"건너뜀 {summary.planned[ACTION_SKIP]}건")
    else:
        logger.info(f"run ({mode}): 대상 {len(work)}건 (유저 {len(users)}명 x 일자 {len(dates)}일) - "
                    f"수집 {summary.planned[ACTION_COLLECT]}건"
                    f"{' (검색 전에 GCS 기존 파일 확인)' if check_gcs_before_search else ''}, "
                    f"반영만 {summary.planned[ACTION_UPLOAD]}건, 건너뜀 {summary.planned[ACTION_SKIP]}건")
    if no_gcs:
        logger.info("GCS 비교 생략(--no-gcs): GCS 를 읽거나 쓰지 않습니다. ok 건은 상태 파일에 GCS none 으로 남아, "
                    "data/tweet_history 를 옮겨 같은 범위를 --execute 로 실행하면 다시 검색하지 않고 로컬 파일로 반영합니다.")

    def should_stop() -> bool:
        """중단 조건(종료 신호, 시간 한도)을 확인해 걸리면 summary 에 사유를 남깁니다."""
        if summary.stop_reason is None:
            if stop_requested():
                summary.stop_reason, summary.exit_code = "signal", 1
            elif deadline is not None and monotonic() >= deadline:
                summary.stop_reason = "max_minutes"
        return summary.stop_reason is not None

    def save_entry(user: str, ymd: str, entry: dict):
        states[user][ymd] = entry
        save_state(state_path(user, work_dir), user, states[user])

    # started: 브라우저 시작을 시도했는지 (끝날 때 close 대상), ready: 로그인까지 끝났는지
    browser = {"started": False, "ready": False}

    def ensure_collector_ready() -> bool:
        """
        실제로 검색할 첫 건에서 쿠키를 내려받고 브라우저를 띄워 로그인합니다.
        실패하면 summary 에 사유와 종료 코드 1 을 남기고 False 를 돌려줍니다.
        """
        if browser["ready"]:
            return True
        if not local_cookies and not store.download_cookies():
            logger.error("[쿠키 파일 오류] GCS 에서 tweet_cookies.json 을 내려받지 못해 수집하지 않고 종료합니다.")
            summary.stop_reason, summary.exit_code = "cookie_download_failed", 1
            return False
        browser["started"] = True
        if not collector.start():
            logger.error("[쿠키 로그인 실패] 로그인에 실패해 수집하지 않고 종료합니다.")
            summary.stop_reason, summary.exit_code = "login_failed", 1
            return False
        browser["ready"] = True
        return True

    try:
        total = len(work)
        consecutive_failures = 0
        collect_count = 0
        for index, item in enumerate(work, start=1):
            user, ymd = item.user, item.ymd
            tag = f"({index}/{total}) [{user} {ymd}]"

            if item.action == ACTION_SKIP:
                entry = states[user].get(ymd) or {}
                logger.info(f"{tag} 이미 끝난 건이라 건너뜁니다. (상태 {entry.get('status')}, GCS {entry.get('gcs')})")
                continue
            if should_stop():
                logger.info(f"{tag} 중단 조건({summary.stop_reason})에 걸려 이 건부터 처리하지 않습니다.")
                break

            if item.action == ACTION_UPLOAD and upload_only and not execute:
                # 업로드 미리보기: GCS 를 읽지 않고 올릴 건만 센다 (파일·상태를 바꾸지 않음)
                local_path = local_posts_path(user, ymd, work_dir)
                posts = load_local_posts(local_path)
                if posts is None:
                    # 계획한 뒤 파일이 사라졌거나 깨짐. --execute 였다면 반영하지 못할 건이라 받지 못함으로 센다
                    logger.warning(f"{tag} 로컬 수집 결과 파일을 다시 읽지 못해 올릴 건에서 뺍니다: {local_path} (미리보기)")
                    summary.not_collected.append((user, ymd, NOT_COLLECTED_LOCAL_MISSING))
                    continue
                summary.upload_planned += 1
                logger.info(f"{tag} 올릴 건 (미리보기, 게시글 {len(posts)}건)")
                continue

            if item.action == ACTION_UPLOAD:
                # 미리보기로 수집했거나(none) 기존 파일이 있어 건너뛴(skipped) 건: 다시 수집하지 않고 로컬 파일로 반영만
                logger.info(f"{tag} 이미 수집한 로컬 파일로 GCS 반영만 합니다. (--on-exists {on_exists})")
                summary.reflected += 1
                summary.processed.append((user, ymd))
                local_path = local_posts_path(user, ymd, work_dir)
                posts = load_local_posts(local_path)
                if posts is None:
                    logger.error(f"{tag} 로컬 수집 결과 파일을 읽지 못해 GCS 에 반영하지 못했습니다: {local_path}")
                    outcome = GcsOutcome()
                else:
                    outcome = reflect_to_gcs(store, user, ymd, posts, on_exists)
                if outcome.result is None:
                    # 상태 파일은 그대로 둔다 (다음 실행에서 다시 반영)
                    summary.gcs_failures += 1
                    continue
                summary.gcs_results[outcome.result] += 1
                entry = dict(states[user].get(ymd) or {})
                # include_replies 는 decide_action 이 이번 실행과 같은 건만 반영하게 하므로 이번 값으로 채운다 (키가 없던 항목 포함)
                entry.update(gcs=outcome.result, include_replies=include_replies, updated_at=format_utc(now()))
                if outcome.compare is not None:
                    entry["compare"] = outcome.compare
                save_entry(user, ymd, entry)
                continue

            # --- 수집 ---
            if upload_only:
                # 검색·GCS 기존 파일 확인·쿠키 다운로드·수집기 준비를 하지 않는다 (collector 가 None 이어도 됨).
                # 상태 파일에도 기록하지 않는다.
                reason = explain_collect(states[user].get(ymd), include_replies)
                summary.not_collected.append((user, ymd, reason))
                logger.info(f"{tag} 받지 못한 건이라 건너뜁니다. (사유 {reason}, --upload-only 는 검색하지 않음)")
                continue
            if check_gcs_before_search and gcs_posts_exists(store, user, ymd):
                # 수집하지 않았으므로 상태 파일에 기록하지 않는다. (다음 실행에서도 GCS 확인만 다시 하고,
                # --on-exists merge 로 실행하면 수집해 병합한다) 검색 사이 대기·연속 실패 수에도 넣지 않는다.
                logger.info(f"{tag} GCS 에 기존 파일이 있어 검색하지 않습니다. "
                            "(--execute --on-exists skip, 상태 파일에 기록하지 않음)")
                summary.existing_skipped.append((user, ymd))
                continue
            if not ensure_collector_ready():
                logger.info(f"{tag} 수집기를 준비하지 못해 이 건부터 처리하지 않습니다.")
                break
            if collect_count:
                sleep(uniform(*delay_range))
                if should_stop():
                    logger.info(f"{tag} 중단 조건({summary.stop_reason})에 걸려 이 건부터 처리하지 않습니다.")
                    break
            collect_count += 1
            summary.processed.append((user, ymd))
            logger.info("-" * 40)
            logger.info(f"{tag} 수집을 시작합니다.")
            result = _collect_one(collector, user, ymd, include_replies, work_dir)

            gcs_result, compare = GCS_NONE, None
            if result.status == STATUS_OK:
                if execute:
                    outcome = reflect_to_gcs(store, user, ymd, result.posts, on_exists)
                    compare = outcome.compare
                    if outcome.result is None:
                        summary.gcs_failures += 1
                    else:
                        gcs_result = outcome.result
                        summary.gcs_results[gcs_result] += 1
                elif not no_gcs:
                    # 미리보기 (--no-gcs 이면 비교를 생략한다. 시작할 때 INFO 로그를 한 번 남김)
                    compare = preview_compare(store, user, ymd, result.posts)
            elif result.status == STATUS_EMPTY and not execute and not no_gcs:
                # 미리보기: 검색 결과가 없어도 기존 파일에만 있는 url 수를 보고한다
                compare = preview_compare(store, user, ymd, [])

            save_entry(user, ymd, make_state_entry(result.status, len(result.posts), gcs_result,
                                                   format_utc(now()), detail=result.detail, compare=compare,
                                                   include_replies=include_replies))
            summary.collected[result.status] += 1

            result_msg = f"{tag} 수집 결과: {result.status}, 게시글 {len(result.posts)}건, GCS {gcs_result}"
            if result.detail:
                result_msg += f" ({result.detail})"

            if result.status != STATUS_ERROR:
                if result.status == STATUS_INCOMPLETE:
                    logger.warning(result_msg + " - 저장·반영하지 않고 다음 실행 때 다시 수집합니다.")
                else:
                    logger.info(result_msg)
                consecutive_failures = 0
                continue

            consecutive_failures += 1
            max_failures = tsp.MAX_CONSECUTIVE_SCRAPE_FAILURES
            logger.error(f"{result_msg} (연속 실패 {consecutive_failures}/{max_failures})")
            if consecutive_failures >= max_failures:
                summary.stop_reason, summary.exit_code = "consecutive_failures", 1
                try:
                    collector.abort("[수집 연속 실패]", f"연속 {consecutive_failures}건의 유저·일자 수집이 실패했습니다")
                except Exception:
                    # _abort_scraping 은 사유를 ERROR 로그로 남긴 뒤 예외를 올린다
                    pass
                break
        if upload_only and summary.gcs_failures:
            # 업로드만 모드는 반영이 할 일의 전부라 반영 실패를 종료 코드에 넣는다 (기존 모드는 WARNING 만)
            summary.exit_code = 1
        return summary
    finally:
        if browser["started"]:
            collector.close()
        log_run_summary(summary, users, dates, states, mode, upload_only=upload_only, execute=execute)


# ============================================================
# CLI
# ============================================================

def _ymd_arg(value: str) -> str:
    try:
        parse_ymd(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"잘못된 날짜 형식입니다: {value}. yyyymmdd 형식으로 입력해주세요.")
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="트위터 유저별 과거 일자 범위 수집 배치 (X 검색 화면에서 유저·일자 하루치씩 수집)",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=("사용 예:\n"
                "  미리보기 (로컬에만 저장하고 GCS 기존 파일과 url 비교):\n"
                "    --usernames kakashiii111 --start-ymd 20261201 --end-ymd 20261203\n"
                "  반영 (GCS 에 올림):\n"
                "    --usernames kakashiii111 --start-ymd 20261101 --end-ymd 20261130 --execute\n"
                "  기존 목록 전체:\n"
                "    --user-list 2nd --start-ymd 20261205 --end-ymd 20261207 --execute\n"
                "  GCS 없이 미리보기 (GCS 인증 없는 장비. 로컬 tweet_cookies.json 사용, GCS 비교 생략):\n"
                "    --usernames kakashiii111 --start-ymd 20261201 --end-ymd 20261203 --no-gcs\n"
                "    (data/tweet_history 를 GCS 를 쓸 수 있는 장비로 옮겨 같은 범위를 --execute 로 실행하면 반영)\n"
                "  업로드만 (쿠키 로그인 없이 by-profile 출력 폴더의 다 받은 날만 GCS 에 올림):\n"
                "    --usernames semi_journal_jp --start-ymd 20260101 --end-ymd 20261128 --upload-only "
                "--work-dir <폴더>            (업로드 미리보기)\n"
                "    --usernames semi_journal_jp --start-ymd 20260101 --end-ymd 20261128 --upload-only "
                "--work-dir <폴더> --execute  (업로드)\n"
                "중단돼도 같은 명령으로 다시 실행하면 남은 것만 이어서 수집합니다.\n"
                "로컬 결과: data/tweet_history/{yyyymmdd}/{user}_posts.json, 상태: data/tweet_history/state/{user}.json "
                "(--work-dir 로 바꿀 수 있음)"))

    user_group = parser.add_mutually_exclusive_group()
    user_group.add_argument("--usernames", default=None,
                            help="쉼표로 구분한 유저 아이디 (예: a,b). --user-list 와 둘 중 하나는 필수")
    user_group.add_argument("--user-list", choices=USER_LIST_CHOICES, default=None,
                            help="기존 목록: 1st(TARGET_USERNAMES), 2nd(TARGET_USERNAMES_2ND), all(둘 다)")
    parser.add_argument("--start-ymd", type=_ymd_arg, required=True, help="시작 일자 (yyyymmdd, 포함, UTC)")
    parser.add_argument("--end-ymd", type=_ymd_arg, required=True,
                        help="끝 일자 (yyyymmdd, 포함, UTC). UTC 오늘과 그 이후는 받지 않음")
    parser.add_argument("--execute", action="store_true",
                        help="GCS 에 반영. 없으면 로컬 저장과 GCS 기존 파일 비교 보고만 하는 미리보기")
    parser.add_argument("--on-exists", choices=(ON_EXISTS_SKIP, ON_EXISTS_MERGE), default=ON_EXISTS_SKIP,
                        help="GCS 에 같은 유저·일자 파일이 있을 때: skip 은 건드리지 않고 "
                             "(--execute 에서는 검색 전에 확인해 검색하지 않음), "
                             "merge 는 없는 url 만 뒤에 추가 (기본값: %(default)s)")
    parser.add_argument("--include-replies", action="store_true",
                        help="답글도 수집 (기본은 답글 제외). 상태 파일에 기록한 값과 다르면 끝난 건도 다시 수집")
    parser.add_argument("--local-cookies", action="store_true",
                        help="GCS 에서 쿠키를 내려받지 않고 로컬 tweet_cookies.json 을 사용 (--no-gcs 이면 자동으로 켬)")
    parser.add_argument("--no-gcs", action="store_true",
                        help="GCS 를 쓰지 않음 (GCS 인증 불필요, 미리보기 전용). GCS 기존 파일 비교를 생략하고 "
                             "--local-cookies 를 자동으로 켬. --execute 와 함께 쓸 수 없음")
    parser.add_argument("--upload-only", action="store_true",
                        help="쿠키를 내려받지 않고 브라우저를 띄우지 않으며 검색하지 않음. 상태 ok·로컬 파일 있음·GCS none "
                             "(--on-exists merge 이면 skipped 도)인 건만 GCS 에 올리고, 수집이 필요한 건은 받지 못함으로 셈. "
                             "--execute 가 없으면 GCS 를 쓰지 않는 업로드 미리보기. --no-gcs, --local-cookies 와 함께 쓸 수 없음")
    parser.add_argument("--work-dir", default=None,
                        help="작업 폴더 (상태 파일·로컬 수집 결과를 읽고 쓰는 곳, 기본값: data/tweet_history). "
                             "이미 있는 폴더여야 함")
    parser.add_argument("--max-minutes", type=float, default=None,
                        help="실행 시간 한도(분). 넘으면 처리 중이던 유저·일자까지 저장하고 끝냄")
    parser.add_argument("--delay-min", type=float, default=DEFAULT_DELAY_RANGE[0],
                        help="검색 화면 사이 최소 대기(초) (기본값: %(default)s)")
    parser.add_argument("--delay-max", type=float, default=DEFAULT_DELAY_RANGE[1],
                        help="검색 화면 사이 최대 대기(초) (기본값: %(default)s)")
    return parser


def validate_args(parser: argparse.ArgumentParser, args, today: dt.date) -> tuple:
    """
    파싱한 인자를 검증하고 (유저 목록, 일자 목록)을 돌려줍니다. 오류면 parser.error 로 끝냅니다(SystemExit).
    --work-dir 는 있는 폴더인지 확인하고 절대 경로로 바꿔 args.work_dir 에 다시 넣습니다. (폴더를 만들지 않음)
    네트워크에 접근하지 않습니다.
    """
    if not (math.isfinite(args.delay_min) and math.isfinite(args.delay_max)
            and 0 <= args.delay_min <= args.delay_max):
        parser.error("--delay-min 은 0 이상이고 --delay-max 보다 클 수 없습니다.")
    if args.max_minutes is not None and not args.max_minutes > 0:
        parser.error("--max-minutes 는 0 보다 커야 합니다.")
    if args.no_gcs and args.execute:
        parser.error("--no-gcs 는 --execute 와 함께 쓸 수 없습니다. (GCS 에 반영하려면 GCS 를 쓸 수 있는 장비에서 "
                     "--no-gcs 없이 실행)")
    if args.upload_only and args.no_gcs:
        parser.error("--upload-only 는 --no-gcs 와 함께 쓸 수 없습니다. (업로드에는 GCS 가 필요하고, "
                     "--execute 없는 --upload-only 미리보기는 GCS 를 쓰지 않습니다)")
    if args.upload_only and args.local_cookies:
        parser.error("--upload-only 는 --local-cookies 와 함께 쓸 수 없습니다. (쿠키를 쓰지 않는 모드입니다)")
    if args.work_dir is not None:
        # 오타로 빈 폴더를 만들어 모든 날을 기록 없음으로 보는 일을 막으려고 없는 폴더는 받지 않는다
        if not os.path.isdir(args.work_dir):
            parser.error(f"--work-dir 폴더가 없습니다: {args.work_dir} (이미 있는 폴더를 지정하세요)")
        args.work_dir = os.path.abspath(args.work_dir)
    try:
        users = resolve_usernames(args.usernames, args.user_list)
        dates = build_dates(args.start_ymd, args.end_ymd, today)
    except ValueError as e:
        parser.error(str(e))
    return users, dates


def main(argv=None, collector=None, store=None) -> int:
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
        users, dates = validate_args(parser, args, today=utc_now().date())
    except SystemExit as e:
        # --help 는 0, 인자 오류는 argparse 기본값(2) 대신 1 로 끝낸다
        return 0 if e.code in (0, None) else 1

    logger.info("==== tweet_scrapper_history ====")
    logger.info(f"args => {vars(args)}")
    logger.info(f"대상 유저 {len(users)}명: {users}")
    logger.info(f"대상 일자 {len(dates)}일: {dates[0]} ~ {dates[-1]} (UTC)")
    if args.no_gcs and not args.local_cookies:
        args.local_cookies = True
        logger.info("--no-gcs 라 --local-cookies 를 자동으로 켭니다. (프로젝트 루트의 tweet_cookies.json 사용)")
    if args.work_dir:
        logger.info(f"작업 폴더(--work-dir): {args.work_dir}")
    if args.upload_only:
        logger.info("업로드만(--upload-only): 쿠키를 내려받지 않고 브라우저를 띄우지 않습니다. "
                    "수집이 필요한 건은 검색하지 않고 받지 못함으로 셉니다.")
        if not args.execute:
            logger.info("--execute 가 없어 업로드 미리보기입니다. GCS 를 읽거나 쓰지 않고 파일·상태도 바꾸지 않습니다.")

    stop_flag = {"stop": False}

    def handle_signal(signum, _frame):
        logger.warning(f"종료 신호({signal.Signals(signum).name})를 받았습니다. 처리 중인 유저·일자까지 저장하고 종료합니다.")
        stop_flag["stop"] = True

    try:
        # --no-gcs 이면 GCS 클라이언트를 만들지 않는다 (GCS 인증 없이 실행. run_history 는 store 를 쓰지 않음)
        # 업로드 미리보기(--upload-only, --execute 없음)도 GCS 를 쓰지 않으므로 만들지 않는다
        upload_preview = args.upload_only and not args.execute
        if store is None and not args.no_gcs and not upload_preview:
            store = create_store()
        # --upload-only 이면 수집기를 만들지 않는다 (브라우저·쿠키 로그인 코드에 닿지 않음. run_history 는 collector 를 쓰지 않음)
        if collector is None and not args.upload_only:
            collector = SearchCollector()
        previous_handlers = {sig: signal.signal(sig, handle_signal) for sig in (signal.SIGINT, signal.SIGTERM)}
        try:
            summary = run_history(users, dates, collector, store, execute=args.execute,
                                  on_exists=args.on_exists, include_replies=args.include_replies,
                                  local_cookies=args.local_cookies, max_minutes=args.max_minutes,
                                  delay_range=(args.delay_min, args.delay_max),
                                  stop_requested=lambda: stop_flag["stop"],
                                  work_dir=args.work_dir or WORK_DIR, now=utc_now, no_gcs=args.no_gcs,
                                  upload_only=args.upload_only)
        finally:
            for sig, handler in previous_handlers.items():
                signal.signal(sig, handler)
        return summary.exit_code

    except Exception:
        logger.error("스크립트 실행 중 처리되지 않은 예외 발생", exc_info=True)
        return 1


if __name__ == "__main__":
    sys.exit(main())
