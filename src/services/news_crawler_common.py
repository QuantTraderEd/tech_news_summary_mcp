"""
뉴스 크롤러 3종(ZDNet·디일렉·ETNews)이 함께 쓰는 요청·파싱 도우미.

requests, time, random 은 모듈로 import 하고 requests.get(...), time.sleep(...), random.uniform(...) 형태로 부른다.
크롤러 테스트가 바꿔 끼우는 대역(<크롤러 모듈>.requests.get, <크롤러 모듈>.time.sleep)이 여기에도 그대로 듣게 하기 위해서다.
"""
import os
import re
import sys
import time
import random
import logging

import requests
from bs4 import Comment, NavigableString

# 로깅 설정
logger = logging.getLogger(__file__)
formatter = logging.Formatter('%(asctime)s [%(levelname)s] %(filename)s %(lineno)d: %(message)s', datefmt='%Y-%m-%d %H:%M:%S')
logger.setLevel(logging.INFO)
stream_log = logging.StreamHandler(sys.stdout)
stream_log.setFormatter(formatter)
logger.addHandler(stream_log)

# User-Agent 설정. 모바일 User-Agent 에는 사이트가 다른 구조의 화면을 주므로 데스크톱만 쓴다.
UA_PLATFORMS = ("desktop",)
# fake_useragent 의 데스크톱 목록에도 모바일 화면을 받는 값이 섞여 있어 한 번 더 거른다.
MOBILE_UA_PATTERN = re.compile(r"Mobile|Android|iPhone|iPad|iPod|Tablet")
# User-Agent 를 뽑는 최대 횟수. 모두 모바일 표지에 걸리면 FALLBACK_USER_AGENT 를 쓴다.
MAX_UA_DRAWS = 5
FALLBACK_USER_AGENT = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                       "(KHTML, like Gecko) Chrome/135.0.0.0 Safari/537.36")

# HTTP 요청 설정
REQUEST_TIMEOUT_SEC = 10
# 재시도 대상 오류의 최대 시도 횟수 (첫 시도 포함)
MAX_REQUEST_ATTEMPTS = 3
# 재시도 대기 시간(초). 시도마다 2배씩 늘어난다 (2초, 4초, ...)
RETRY_BACKOFF_SEC = 2
# 타임아웃·연결 오류와 함께 재시도하는 HTTP 상태 코드
RETRY_STATUS_CODES = (429, 500, 502, 503, 504)
# 재시도까지 한 요청이 이만큼 이어서 실패하면 그 크롤러의 기사 요청을 멈춘다.
MAX_CONSECUTIVE_FAILURES = 3

# 개발 VM 에서만 요청 하나를 보내기 직전에 쉬는 시간(초)의 범위. 이 안에서 무작위로 뽑는다.
# 개발 VM 의 Cloud NAT 는 같은 목적지로 120초 안에 새 접속을 64개까지만 열어 준다.
# 요청 하나에 접속을 1개 여는 ZDNet 은 3초 이상 띄우면 이 한도에 걸리지 않는다. ETNews 는 www 로 넘어가는 리다이렉트 때문에
# 접속을 2개 열지만, 기사 뒤의 1~3초 대기가 더해져 실제 확인(2026-12-28)에서 125초 구간의 새 접속이 최대 46개였다.
DEV_VM_REQUEST_DELAY_RANGE_SEC = (3.0, 5.0)
# 요청 대기를 켜고 끄는 환경 변수: auto(기본, 개발 VM 이면 켜짐), on, off
REQUEST_DELAY_ENV = "NEWS_CRAWLER_REQUEST_DELAY"
# GCE VM 인지 보는 파일과 값
GCE_PRODUCT_NAME_FILE = "/sys/class/dmi/id/product_name"
GCE_PRODUCT_NAME = "Google Compute Engine"
# Cloud Run 이 서비스와 작업에 넣어 주는 환경 변수. 하나라도 값이 있으면 운영으로 본다.
CLOUD_RUN_ENVS = ("K_SERVICE", "CLOUD_RUN_JOB")

# 글을 나눌 때 줄이 바뀌는 자리로 보는 태그
BLOCK_TAGS = {'p', 'div', 'blockquote', 'h1', 'h2', 'h3', 'h4', 'h5', 'h6', 'li', 'ul', 'ol',
              'table', 'tr', 'td', 'th', 'section', 'article', 'dl', 'dt', 'dd', 'pre', 'br', 'hr'}


def pick_desktop_user_agent(ua) -> str:
    """
    ua.random 에서 모바일 표지가 없는 User-Agent 를 골라 돌려줍니다.
    MAX_UA_DRAWS 번 모두 모바일 표지에 걸리면 FALLBACK_USER_AGENT 를 돌려줍니다.
    :param ua: fake_useragent.UserAgent 인스턴스
    """
    for _ in range(MAX_UA_DRAWS):
        user_agent = ua.random
        if not MOBILE_UA_PATTERN.search(user_agent):
            return user_agent
    return FALLBACK_USER_AGENT


def build_headers(user_agent: str) -> dict:
    """
    크롤러 공통 요청 헤더를 만듭니다.
    Accept-Encoding 은 넣지 않는다. requests 가 스스로 풀 수 있는 압축 방식만 넣게 하기 위해서다.
    """
    return {
        'User-Agent': user_agent,
        'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,*/*;q=0.8',
        'Accept-Language': 'ko-KR,ko;q=0.8,en-US;q=0.5,en;q=0.3',
        'Connection': 'keep-alive',
        'Upgrade-Insecure-Requests': '1',
        'Cache-Control': 'no-cache',
        'Pragma': 'no-cache'
    }


def is_dev_vm() -> bool:
    """
    Cloud Run 이 아닌 GCE VM(개발 VM)에서 도는지 확인합니다. 환경 변수와 로컬 파일만 봅니다.
    Cloud Run 도 제품 이름이 GCE 로 보일 수 있어 Cloud Run 표지를 먼저 본다. 제품 이름을 읽지 못하면 False 입니다.
    """
    if any(os.environ.get(name) for name in CLOUD_RUN_ENVS):
        return False
    try:
        with open(GCE_PRODUCT_NAME_FILE, encoding='utf-8') as f:
            return GCE_PRODUCT_NAME in f.read()
    except (OSError, ValueError):   # ValueError: 글자로 풀 수 없는 값(UnicodeDecodeError)
        return False


def request_delay_enabled() -> bool:
    """
    환경 변수 NEWS_CRAWLER_REQUEST_DELAY 로 요청 대기를 켤지 정합니다. 부를 때 환경 변수를 읽습니다(import 할 때 읽지 않음).
    앞뒤 공백·대소문자는 무시합니다.
    - on -> True, off -> False
    - 없음·빈 값·auto -> is_dev_vm()
    - 그 밖 -> WARNING 을 남기고 auto 로 봅니다
    """
    value = os.environ.get(REQUEST_DELAY_ENV, "")
    normalized = value.strip().lower()
    if normalized == "on":
        return True
    if normalized == "off":
        return False
    if normalized not in ("", "auto"):
        logger.warning(f"{REQUEST_DELAY_ENV} 값 '{value}' 를 알 수 없어 auto(개발 VM 에서만 대기)로 봅니다.")
    return is_dev_vm()


def wait_before_request() -> float:
    """
    요청 대기가 켜져 있으면 DEV_VM_REQUEST_DELAY_RANGE_SEC 안에서 무작위로 뽑은 만큼 쉬고, 쉰 시간(초)을 돌려줍니다.
    꺼져 있으면 쉬지 않고 0.0 을 돌려줍니다.
    """
    if not request_delay_enabled():
        return 0.0
    delay = random.uniform(*DEV_VM_REQUEST_DELAY_RANGE_SEC)
    time.sleep(delay)
    return delay


def get_with_retry(url: str, headers: dict, timeout: int = REQUEST_TIMEOUT_SEC) -> requests.Response:
    """
    GET 요청을 보내고, 타임아웃·연결 오류나 RETRY_STATUS_CODES 응답이면 잠시 기다렸다가 같은 헤더로 다시 시도합니다.
    MAX_REQUEST_ATTEMPTS 번 모두 실패하면 마지막 예외를 그대로 던집니다(상태 코드로 실패했으면 HTTPError).
    그 밖의 HTTP 오류(403·404 등)는 재시도하지 않고 raise_for_status() 의 HTTPError 를 던집니다.
    """
    for attempt in range(1, MAX_REQUEST_ATTEMPTS + 1):
        is_last_attempt = attempt == MAX_REQUEST_ATTEMPTS
        try:
            response = requests.get(url, headers=headers, timeout=timeout)
        except (requests.exceptions.Timeout, requests.exceptions.ConnectionError) as e:
            if is_last_attempt:
                logger.error(f"Request failed after {attempt} attempts for {url}: {e}")
                raise
            reason = e
        else:
            is_retry_status = response.status_code in RETRY_STATUS_CODES
            reason = f"HTTP {response.status_code}"
            if is_retry_status and is_last_attempt:
                logger.error(f"Request failed after {attempt} attempts for {url}: {reason}")
            if is_last_attempt or not is_retry_status:
                response.raise_for_status()
                return response

        delay = RETRY_BACKOFF_SEC * (2 ** (attempt - 1))
        logger.warning(f"Request attempt {attempt}/{MAX_REQUEST_ATTEMPTS} failed for {url}: {reason}. "
                       f"Retrying in {delay}s...")
        time.sleep(delay)


def is_retryable_failure(exc: Exception) -> bool:
    """get_with_retry() 가 재시도하는 종류의 실패(타임아웃·연결 오류·RETRY_STATUS_CODES 응답)인지 확인합니다."""
    if isinstance(exc, (requests.exceptions.Timeout, requests.exceptions.ConnectionError)):
        return True
    if isinstance(exc, requests.exceptions.HTTPError):
        # Response 는 4xx/5xx 일 때 거짓으로 평가되므로 None 인지로 확인한다.
        return exc.response is not None and exc.response.status_code in RETRY_STATUS_CODES
    return False


def extract_block_texts(container) -> list[str]:
    """
    블록 요소의 경계와 <br> 에서 줄을 나눠 글을 한 번씩만 돌려줍니다.
    감싼 div 안에 p 가 있어도 문단은 한 번만 나옵니다. script 같은 불필요한 요소는 부르는 쪽에서 먼저 지웁니다.
    """
    lines, buf = [], []

    def flush():
        text = re.sub(r'\s+', ' ', ''.join(buf).replace('\xa0', ' ')).strip()
        buf.clear()
        if text:
            lines.append(text)

    def walk(node):
        for child in node.children:
            if isinstance(child, Comment):
                continue
            if isinstance(child, NavigableString):
                buf.append(str(child))
            elif child.name in BLOCK_TAGS:
                flush()
                walk(child)
                flush()
            else:
                walk(child)

    walk(container)
    flush()
    return lines


def dedupe_by_url(articles: list[dict]) -> list[dict]:
    """url 이 같은 항목은 먼저 나온 것만 남기고 순서를 지킵니다. url 이 없거나 빈 항목은 그대로 둡니다."""
    seen_urls = set()
    unique_articles = []
    for article in articles:
        url = article.get('url')
        if url:
            if url in seen_urls:
                continue
            seen_urls.add(url)
        unique_articles.append(article)
    return unique_articles


def strip_reporter_suffix(text: str) -> str:
    """
    기자 이름의 앞뒤 공백과 끝의 직함을 뗍니다. 빈 값은 "" 입니다.
    끝 낱말이 "기자" 로 끝나면 통째로 떼고("문슬예 기자", "이수환 전문기자" -> 이름만),
    낱말이 하나뿐이면 끝의 "기자" 만 뗀다("김윤희기자" -> "김윤희").
    공동 기사의 "외 N명" 은 먼저 뗀다("김동원 기자 외 1명" -> "김동원").
    """
    text = re.sub(r'\s*외\s*\d+명$', '', (text or "").strip())
    if not text.endswith("기자"):
        return text
    words = text.rsplit(maxsplit=1)
    return words[0] if len(words) > 1 else text.removesuffix("기자")


def log_collect_summary(logger, file_name: str, articles: list[dict]) -> None:
    """
    크롤러가 파일 하나를 쓴 뒤 수집 결과를 한 줄로 남깁니다. 기간 내 기사가 0건이면 WARNING 입니다.
    운영 확인에서 이 문구를 찾으므로 세 크롤러가 모두 이 함수를 쓴다.
    :param logger: 부르는 크롤러의 로거
    :param file_name: 경로를 뺀 파일 이름 (예: thelec_semiconductor_articles.json)
    """
    empty_count = sum(1 for article in articles if not (article.get('content') or '').strip())
    message = f"[수집 집계] {file_name}: 기간 내 기사 {len(articles)}건, 본문 빈 기사 {empty_count}건"
    if articles:
        logger.info(message)
    else:
        logger.warning(message)


class FailureGuard:
    """
    요청 실패가 이어지는지 세는 연속 실패 차단 장치.
    실패가 limit 번 이어지면 blocked 가 True 가 되고, 그 뒤로는 성공이 들어와도 바뀌지 않는다.
    """

    def __init__(self, limit: int = MAX_CONSECUTIVE_FAILURES):
        self.limit = limit
        self.consecutive_failures = 0
        self.blocked = False

    def record(self, ok: bool) -> None:
        """요청 결과를 넣습니다. 성공이면 연속 실패 횟수가 0이 됩니다."""
        if ok:
            self.consecutive_failures = 0
            return
        self.consecutive_failures += 1
        if self.consecutive_failures >= self.limit:
            self.blocked = True
