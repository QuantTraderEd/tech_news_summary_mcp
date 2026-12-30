import os
import sys
import site
import logging
import time
import json
import random
import datetime as dt
from urllib.parse import urlparse, urlencode, parse_qsl, urlunparse

from webdriver_manager.chrome import ChromeDriverManager
from selenium import webdriver
from selenium.webdriver.chrome.service import Service
from selenium.webdriver.common.by import By
from selenium.webdriver.common.action_chains import ActionChains
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC
from selenium.common.exceptions import (TimeoutException,
                                        NoSuchElementException,
                                        StaleElementReferenceException,
                                        ElementClickInterceptedException,
                                        ElementNotInteractableException,
                                        JavascriptException)

src_path = os.path.dirname(__file__)
pjt_home_path = os.path.join(src_path, os.pardir, os.pardir)
pjt_home_path = os.path.abspath(pjt_home_path)
site.addsitedir(pjt_home_path)

from src.services import gcs_upload_json
from src.services.tweet_collect_report import (ABORT_ALL_FAILED,
                                               ABORT_CONFIG,
                                               ABORT_CONSECUTIVE,
                                               ABORT_LOGGED_OUT,
                                               ABORT_LOGIN,
                                               ABORT_REASON_LIMIT,
                                               ABORT_SINGLE_USER,
                                               ABORT_UNEXPECTED,
                                               ABORT_ZERO_POSTS,
                                               AccountFailure,
                                               CollectAbort,
                                               CollectAborted,
                                               CollectReport,
                                               describe_exception)

# --- 로거 설정 ---
logger = logging.getLogger(__file__)
formatter = logging.Formatter('%(asctime)s [%(levelname)s] %(filename)s %(lineno)d: %(message)s', datefmt='%Y-%m-%d %H:%M:%S')
logger.setLevel(logging.INFO)
stream_log = logging.StreamHandler(sys.stdout)
stream_log.setFormatter(formatter)
logger.addHandler(stream_log)

# --- 설정 ---
# 조회하고 싶은 트위터 사용자 아이디 목록을 리스트로 입력하세요.
TARGET_USERNAMES = [
    "semi_journal_jp",
    "Aaronwei3n",
    # "MooreMorrisSemi",    # 미활동 계정     
    "insane_analyst",
    "BenBajarin",
    "OmerCheema",
    "lithos_graphein",
    "DrFrederickChen",
    "SKundojjala",
    "SemiAnalysis_",
    "artificialanlys",
    "EpochAIResearch",    
    "scaling01",
    "mweinbach",
    "danielnewmanUV",
    "sssjeffpu",
    "wallstengine",
 ]

TARGET_USERNAMES_2ND = [
    "rwang07",
    "dnystedt",
    "mems6934",    # Shuji Tanaka
    "IanCutress",
    "mingchikuo",
    "sean_________",
    "pequityresearch",
    "semivision_tw",
    "news2082680",    # TrendForce Insight News
    "kimmonismus",
    "The_AI_Investor",
    "DrNHJ",
    "SawyerMerritt",
    "kakashiii111",
]

# 스크롤을 몇 번 내릴지 설정합니다. (숫자가 클수록 더 많은 게시글을 가져옵니다)
SCROLL_COUNT = 5
# 쿠키 로그인 후 로그인 상태 확인(is_logged_in) 결과를 수집 진행 여부에 반영할지 설정합니다.
# - False(관찰 모드): 로그인 확인에 실패해도 ERROR 로그와 화면 소스 저장만 하고 수집을 계속합니다.
#   로그인 상태의 /home 화면에 확인용 요소(LOGGED_IN_ELEMENT_XPATH)가 실제로 나오는지 아직 운영 환경에서
#   검증하지 못했기 때문에, 잘못된 판정으로 배치 전체가 멈추는 일을 막기 위한 설정입니다.
# - True(강제 모드): 로그인 확인에 실패하면 login_with_cookies() 가 False 를 반환해 스크립트를 즉시 중단합니다.
ENFORCE_LOGIN_CHECK = True
# 사용자 목록 수집 중 연속으로 이 인원만큼 수집에 실패하면 로그인 상태를 재확인한 뒤 수집을 중단합니다.
MAX_CONSECUTIVE_SCRAPE_FAILURES = 3
# 로그인 쿠키 만료까지 남은 일수가 이 값 이내이면 경고합니다. (쿠키는 주 1회 수동으로 갱신)
COOKIE_EXPIRY_WARNING_DAYS = 7
# 로그인에 필요한 쿠키 이름 (만료 점검 대상)
LOGIN_COOKIE_NAMES = ("auth_token", "ct0")
# 로그인 상태에서만 보이는 화면 요소. 하나라도 나타나면 로그인된 것으로 판정합니다.
LOGGED_IN_ELEMENT_XPATH = (
    "//a[@data-testid='AppTabBar_Home_Link']"
    " | //*[@data-testid='SideNav_AccountSwitcher_Button']"
    " | //div[@data-testid='primaryColumn']"
)
# 로그인 화면 URL 경로. 현재 URL 이 이 경로이면 로그인되지 않은 것으로 판정합니다.
LOGIN_PAGE_PATHS = ("/login", "/i/flow/login")
# 게시글(article) 기준 사진 img 요소의 상대 XPath.
# 인용한 게시글 영역(article 안의 div[@role='link'] 컨테이너) 안의 사진은 제외합니다.
# (ancestor:: 축은 article 바깥까지 올라가므로 "article 안에 있는 div[@role='link']" 로 한정)
TWEET_PHOTO_IMG_XPATH = (
    ".//div[@data-testid='tweetPhoto']"
    "[not(ancestor::div[@role='link'][ancestor::article[@data-testid='tweet']])]//img"
)
# 게시글에 첨부된 사진 URL 의 접두어. 이 경로는 사진 전용이라 프로필 사진, 링크 카드, 동영상 썸네일이 걸러집니다.
TWEET_IMAGE_URL_PREFIX = "https://pbs.twimg.com/media/"
# 저장할 사진 크기. 타임라인의 src 는 축소본(name=small 등)이므로 name 쿼리 값을 이 값으로 통일합니다.
TWEET_IMAGE_SIZE_NAME = "large"
# --- 자동 번역 게시글의 원문 읽기 ---
# 로그인한 화면은 외국어 게시글을 Grok 자동 번역문으로 보여 주므로, 화면의 본문(tweetText)을 그대로 읽으면 번역문이 원문으로
# 저장됩니다. 아래 계정의 게시글은 "Show original" 버튼을 눌러 원문으로 바꾼 뒤 읽습니다.
# 사용자가 직접 확인해 지정한 일본어 계정만 넣습니다. (게시글 url 의 작성 계정으로 판정, 대소문자 무시)
SHOW_ORIGINAL_USERNAMES = (
    "semi_journal_jp",
    "mems6934",
)
# 자동 번역 상태에서 원문을 보여 주는 버튼의 aria-label.
# 2026-12-18 영어 화면(lang=en)에서 확인한 문구입니다. 한국어 화면의 문구는 확인하지 못해 넣지 않았습니다.
SHOW_ORIGINAL_BUTTON_LABELS = ("Show original",)
# 원문을 보여 주는 상태에서 번역문을 보여 주는 버튼의 aria-label (원문 표시로 바뀌었는지 확인하는 데 씀. 영어 화면에서 확인)
SHOW_TRANSLATION_BUTTON_LABELS = ("Show translation",)
# 게시글(article) 기준 버튼의 상대 XPath 에 붙이는 조건: 인용한 게시글 영역(article 안의 div[@role='link']) 안의 요소는 제외합니다.
# (TWEET_PHOTO_IMG_XPATH 와 같은 조건. 인용한 글에도 "Translated from ..." 표시가 붙음)
NOT_IN_QUOTED_POST_PREDICATE = "[not(ancestor::div[@role='link'][ancestor::article[@data-testid='tweet']])]"


def build_button_xpath(labels) -> str:
    """
    aria-label 이 labels 중 하나인 게시글 자체(인용한 글 제외)의 button 을 찾는 상대 XPath 를 만듭니다.
    """
    label_condition = " or ".join(f"@aria-label='{label}'" for label in labels)
    return f".//button[{label_condition}]{NOT_IN_QUOTED_POST_PREDICATE}"


# 게시글 자체의 "Show original" / "Show translation" 버튼 (게시글 article 기준 상대 XPath)
SHOW_ORIGINAL_BUTTON_XPATH = build_button_xpath(SHOW_ORIGINAL_BUTTON_LABELS)
SHOW_TRANSLATION_BUTTON_XPATH = build_button_xpath(SHOW_TRANSLATION_BUTTON_LABELS)
# 버튼을 화면 가운데로 스크롤한 뒤 누르기 전까지의 대기 시간(초). (상단 고정 영역에 가려 클릭이 막히는 것을 피함)
SHOW_ORIGINAL_SCROLL_WAIT_SECONDS = 0.5
# 버튼을 누른 뒤 원문으로 바뀔 때까지 기다리는 최대 시간(초)과 확인 간격(초)
SHOW_ORIGINAL_WAIT_SECONDS = 8
SHOW_ORIGINAL_POLL_SECONDS = 0.5
# 긴 글을 새 탭(상세 화면)으로 열었을 때, 번역 관련 버튼(Show original / Show translation)이 나타날 때까지 기다리는 최대 시간(초).
# 둘 다 나타나지 않으면(번역 대상이 아닌 글) 그대로 읽습니다.
SHOW_ORIGINAL_DETAIL_SETTLE_SECONDS = 3
# 긴 글 상세 화면의 게시글(article) 요소
DETAIL_ARTICLE_XPATH = "//article[@data-testid='tweet' and @tabindex='-1']"
# 게시글 1건 처리 결과 상태 (TweetScraper.extract_post_data 의 반환값)
POST_STATUS_OK = "ok"                      # 게시글을 읽음
POST_STATUS_DUPLICATE = "duplicate"        # 이미 처리한 url
POST_STATUS_OUT_OF_RANGE = "out_of_range"  # 작성 시각이 수집 구간 밖
POST_STATUS_ERROR = "error"                # 화면 요소를 찾지 못함, 또는 원문 읽기 지정 계정의 글이 번역 상태로 남음
POST_STATUS_NO_TEXT = "no_text"            # 본문(tweetText)이 없는 게시글 (이미지·동영상만 있는 글, X Article 등). 건너뜀
POST_STATUS_LONG_TEXT_FAILED = "long_text_failed"  # 긴 글의 본문을 끝내 읽지 못함 (저장하지 않음)
# --- 긴 글(Show more / 더 보기) 읽기 ---
# 상세 화면의 본문이 시간 안에 나타나지 않으면 새 탭으로 다시 엽니다. 화면이 늦게 뜨는 것이 아니라 끝내 뜨지 않는 경우이고
# 바로 다음에 연 화면은 읽히므로(2026-12 운영 로그), 대기 시간을 늘리지 않고 다시 여는 방법을 씁니다.
# 아래 한도의 "실행"은 일일 수집에서는 실행 1회입니다. 과거 일자 수집기(tweet_scrapper_history)는 객체 하나로 여러 유저·일자를
# 수집하므로 유저·일자마다 새로 셉니다. (reset_long_post_counts)
LONG_POST_MAX_TRIES = 2       # 긴 글 1건을 여는 최대 횟수 (첫 시도 + 재시도 1회)
LONG_POST_RETRY_LIMIT = 10    # 실행당 재시도 횟수 한도. 다 쓰면 남은 긴 글은 한 번만 엽니다.
LONG_POST_FAILURE_LIMIT = 5   # 실행당 본문 실패 건수 한도. 닿으면 남은 긴 글은 새 탭을 열지 않습니다.
# 예전 버전이 긴 글을 읽지 못했을 때 본문으로 저장하던 실패 표지. 수집기는 더는 이 값을 만들지 않습니다.
# 저장된 글과 예전 수집 파일에 남은 값을 알아보는 데만 씁니다. (is_long_text_failed_text)
LONG_TEXT_FAILED_TEXT = "ft timeout"
# --- 프로필 화면 열기 ---
# 프로필 화면(primaryColumn)이 시간 안에 나타나지 않으면 같은 주소를 다시 엽니다. (긴 글 시간 초과와 같은 시간대에 나는 문제)
PROFILE_MAX_TRIES = 2         # 계정 1명의 프로필을 여는 최대 횟수 (첫 시도 + 재시도 1회)
PROFILE_RETRY_LIMIT = 5       # 실행당 프로필 재시도 횟수 한도. 다 쓰면 남은 계정은 한 번만 엽니다. (늘어나는 시간을 약 80초로 묶음)
# 화면 상태 진단(describe_screen)에 남기는 제목·화면 글자의 최대 길이
SCREEN_TEXT_MAX_CHARS = 80
# 설정 파일 이름
CONFIG_FILE = f"{pjt_home_path}/config.json"
# 로그인 쿠키 파일 이름 (GCS 에서 내려받아 사용)
COOKIE_FILE = f"{pjt_home_path}/tweet_cookies.json"
# 수집 보고(CollectReport)에 적는 수집기 이름
REPORT_COLLECTOR_NAME = "cookie"


def is_long_text_failed_text(text) -> bool:
    """
    본문이 예전 버전의 긴 글 실패 표지(LONG_TEXT_FAILED_TEXT)인지 확인합니다.
    앞뒤 공백과 대소문자만 무시하고 전체가 같을 때만 True 입니다. (검색 서비스 tech_news_search 의 판정과 같음)
    문자열이 아니면 False 입니다.
    """
    return isinstance(text, str) and text.strip().lower() == LONG_TEXT_FAILED_TEXT


def is_login_page_url(url: str) -> bool:
    """
    URL 이 X(트위터) 로그인 화면(/login, /i/flow/login 등)인지 확인합니다.
    """
    path = urlparse(url or "").path.rstrip("/")
    return any(path == login_path or path.startswith(login_path + "/") for login_path in LOGIN_PAGE_PATHS)


def is_show_original_target(post_url) -> bool:
    """
    게시글 url(https://x.com/{계정}/status/{id})의 작성 계정이 SHOW_ORIGINAL_USERNAMES 에 있는지 확인합니다. (대소문자 무시)
    url 이 문자열이 아니거나 게시글 url 형식이 아니면 False 입니다.
    """
    if not isinstance(post_url, str) or not post_url:
        return False
    parts = urlparse(post_url).path.split("/")
    # parts: ['', '{계정}', 'status', '{id}', ...]
    if len(parts) < 4 or not parts[1] or parts[2] != "status":
        return False
    author = parts[1].lower()
    return any(author == username.lower() for username in SHOW_ORIGINAL_USERNAMES)


def normalize_image_url(src) -> str:
    """
    게시글에 첨부된 사진의 src 를 저장용 URL 로 정규화합니다.
    - 문자열이 아니거나 비어 있거나 TWEET_IMAGE_URL_PREFIX 로 시작하지 않으면(프로필 사진, 링크 카드,
      동영상 썸네일, 이모지 등) None 을 반환합니다.
    - 사진 URL 이면 쿼리의 name 값을 TWEET_IMAGE_SIZE_NAME 으로 바꿉니다. name 이 없으면 추가하고,
      format 등 다른 쿼리 값과 순서는 유지합니다.
      (예: .../media/AbC?format=jpg&name=small -> .../media/AbC?format=jpg&name=large)
    :param src: img 요소의 src 속성값
    :return: 정규화한 사진 URL, 사진 URL 이 아니면 None
    """
    if not isinstance(src, str) or not src or not src.startswith(TWEET_IMAGE_URL_PREFIX):
        return None

    parts = urlparse(src)
    query_items = []
    name_replaced = False
    for key, value in parse_qsl(parts.query, keep_blank_values=True):
        if key == "name":
            # name 이 여러 개여도 첫 번째 위치에 한 번만 남깁니다.
            if not name_replaced:
                query_items.append((key, TWEET_IMAGE_SIZE_NAME))
                name_replaced = True
            continue
        query_items.append((key, value))
    if not name_replaced:
        query_items.append(("name", TWEET_IMAGE_SIZE_NAME))

    return urlunparse(parts._replace(query=urlencode(query_items)))


def remove_stale_posts_file(data_dir: str, username: str) -> bool:
    """
    예전 실행이 남긴 {data_dir}/{username}_posts.json 을 지웁니다. 계정 하나의 수집을 시작하기 직전에 부릅니다.
    글이 0건이거나 수집이 실패한 계정의 예전 파일이 이번 결과처럼 업로드·요약되지 않게 해, 파일이 있으면 이번 실행이
    쓴 것이 되게 합니다. (폴백 수집기 tweet_collector 도 이 함수를 씀)
    :param str data_dir: 수집 파일 폴더
    :param str username: 트위터 사용자 아이디
    :return: 지웠으면 True, 파일이 없으면 False
    :raise OSError: 파일을 지우지 못했을 때 (호출하는 쪽이 그 계정의 실패로 센다)
    """
    stale_file_path = os.path.join(data_dir, f"{username}_posts.json")
    if not os.path.isfile(stale_file_path):
        return False

    os.remove(stale_file_path)
    logger.info(f"[{username}] 님의 예전 수집 파일을 지웠습니다: {stale_file_path}")
    return True


class ScrapeAborted(Exception):
    """
    사용자 목록 수집을 중단했을 때 TweetScraper._abort_scraping 이 올리는 예외. str() 은 ERROR 로그와 같은 문구입니다.
    kind: 중단 종류 (tweet_collect_report 의 ABORT_*), detail: 문구에서 맨 앞의 [머리말] 을 뺀 사유
    """

    def __init__(self, msg: str, kind: str = ABORT_UNEXPECTED, detail: str = None):
        super().__init__(msg)
        self.kind = kind
        self.detail = msg if detail is None else detail


class TweetScraper:

    def __init__(self, data_dir: str = None):
        """
        :param str data_dir: {user}_posts.json 과 로그인 실패 화면 소스를 둘 폴더. None 이면 {프로젝트}/data
        """
        self.data_dir = data_dir
        self.driver = None
        self.wait = None
        self.actions = None
        # 이 객체로 수집하는 동안(실행 1회)의 긴 글 집계. 재시도·실패 한도 판정과 '긴 글 결과:' 로그에 씁니다.
        self.long_post_count = 0             # 처리한 긴 글 수 (읽음 + 본문 실패)
        self.long_post_timeout_count = 0     # 시간 초과 횟수 (시도마다 셈)
        self.long_post_retry_count = 0       # 재시도 횟수
        self.long_post_retry_ok_count = 0    # 재시도로 읽은 긴 글 수
        self.long_post_failed_count = 0      # 본문 실패 건수 (한도로 열지 않은 글 포함)
        self.long_post_not_opened_count = 0  # 본문 실패 한도 때문에 열지 않은 긴 글 수
        # 프로필 화면 집계 (실행 1회). 재시도 횟수는 한도 판정에 씁니다. (_open_profile_page)
        self.profile_timeout_count = 0       # 시간 초과 횟수 (시도마다 셈)
        self.profile_retry_count = 0         # 재시도 횟수
        self.profile_retry_ok_count = 0      # 재시도로 열린 계정 수
        self.end_date = dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=24)
        self.start_date = self.end_date - dt.timedelta(days=2)
        # 쿠키 로그인 확인 실패 시 저장한 화면 소스 파일 경로 (저장하지 않았으면 None)
        self.login_error_page_path = None
        # scrape_target_users 가 채우는 수집 보고 (수집을 시작하지 않았으면 None). 중단돼도 그때까지의 내용이 남는다
        self.scrape_report = None

    def _get_data_dir(self) -> str:
        """작업 폴더. data_dir 를 받지 않았으면 (객체를 만들 때가 아니라) 부르는 시점의 {프로젝트}/data 입니다."""
        return self.data_dir or os.path.join(pjt_home_path, 'data')

    def set_target_date_range(self, start_date: dt.datetime, end_date: dt.datetime):
        """
        tweet post 필터링 일자 설정 함수
        """
        self.start_date = start_date
        self.end_date = end_date
        logger.info(f"start_date=> {start_date}")
        logger.info(f"end_date=> {end_date}")

    def human_like_typing(self, element, text):
        """
        사람처럼 타이핑하는 함수
        """
        for char in text:
            element.send_keys(char)
            time.sleep(random.uniform(0.1, 0.3))  # 각 글자 사이 0.1~0.3초 랜덤 딜레이

    def set_webdriver(self):
        # --- 드라이버 설정 및 로그인 (최초 한 번만 실행) ---
        logger.info("웹 드라이버를 설정합니다...")
        service = Service(ChromeDriverManager().install())
        options = webdriver.ChromeOptions()
        options.add_argument("--headless=new") # 브라우저를 숨기기
        options.add_argument("--window-size=1920,1080")  # 충분한 창 크기 설정
        options.add_argument("--no-sandbox") # Sandbox 프로세스 사용 안함: Docker 컨테이너와 같은 제한된 환경에서 필요
        options.add_argument("--disable-dev-shm-usage") # /dev/shm 파티션 사용 안함: 일부 Docker 환경에서 메모리 부족 오류 방지
        options.add_argument("--disable-gpu") # GPU 가속 비활성화
        options.add_argument("--disable-blink-features=AutomationControlled")
        options.add_experimental_option("excludeSwitches", ["enable-automation"])
        options.add_experimental_option('useAutomationExtension', False)
        # 크롬 최신 버전으로 유지 필요 - 추후 fake-agent 활용 검토 필요
        options.add_argument(
            "--user-agent=Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/141.0.0.0 Safari/537.36")
        self.driver = webdriver.Chrome(service=service, options=options)
        self.wait = WebDriverWait(self.driver, 15)
        self.actions = ActionChains(self.driver)

    # --- 로그인 함수 ---
    def login_to_twitter(self, username: str, password: str, verification_info: str):
        """
        제공된 정보로 X(트위터)에 로그인합니다.
        """
        try:
            logger.info("로그인을 시작합니다...")
            self.driver.get("https://x.com/login")

            # 1. 사용자 이름/이메일 입력
            user_input = self.wait.until(EC.presence_of_element_located((By.XPATH, "//input[@name='text']")))
            # 입력창으로 마우스 이동 후 클릭
            self.actions.move_to_element(user_input).click().perform()
            # user_input.send_keys(username)
            self.human_like_typing(user_input, username)
            time.sleep(random.uniform(1.5, 2.2))

            # '다음' 버튼 클릭
            next_button = self.wait.until(EC.element_to_be_clickable((By.XPATH, "//span[contains(text(), 'Next')]")))
            self.actions.move_to_element(next_button).click().perform()
            logger.info("사용자 이름 입력 완료.")
            time.sleep(random.uniform(1.0, 2.0))

            # [수정됨] 사용자 이름 확인 / 전화번호,이메일 인증 / 비밀번호 입력의 동적 단계를 처리
            try:
                # 다음 단계가 무엇인지 확인: 비밀번호 필드 또는 다른 입력 필드
                next_input_xpath = "//input[@name='password'] | //input[@name='text']"
                next_input_element = self.wait.until(EC.presence_of_element_located((By.XPATH, next_input_xpath)))
                
                element_name = next_input_element.get_attribute("name")

                if element_name == 'password':
                    # 시나리오 1: 바로 비밀번호 입력 단계로 넘어간 경우
                    logger.info("비밀번호 입력 단계로 바로 진행합니다.")
                    password_input = next_input_element
                
                elif element_name == 'text':
                    # 시나리오 2 또는 3: 사용자 이름 재확인 또는 전화/이메일 인증 단계
                    page_text = self.driver.find_element(By.TAG_NAME, 'body').text
                    if "unusual login activity" in page_text or "phone number or email" in page_text:
                        # 시나리오 3: 비정상 로그인 활동으로 인한 추가 인증
                        logger.warning("비정상 로그인 활동 감지. 전화번호/이메일 인증을 시도합니다.")
                        if not verification_info:
                            logger.error("config.json에 'verification_info'가 필요하지만 설정되지 않았습니다.")
                            return False
                        next_input_element.send_keys(verification_info)
                        self.wait.until(EC.element_to_be_clickable((By.XPATH, "//span[contains(text(), 'Next')]"))).click()
                        logger.info("인증 정보(verification_info) 입력 완료!!!")
                    else:
                        # could not login in now.. try again later... 애러 발생 케이스
                        logger.error("could not login in now.. try again later...!!!!")
                        return False

                    # 위 단계를 거친 후, 최종적으로 비밀번호 입력창을 기다림
                    logger.info("비밀번호 필드를 기다립니다...")
                    password_input = self.wait.until(EC.presence_of_element_located((By.XPATH, "//input[@name='password']")))

            except TimeoutException:
                logger.error("로그인 다음 단계의 입력 필드를 찾을 수 없습니다. CAPTCHA 또는 예상치 못한 페이지일 수 있습니다.")
                error_page_filename = f"{pjt_home_path}/login_error_page.html"
                with open(error_page_filename, "w", encoding="utf-8") as f:
                    f.write(self.driver.page_source)
                logger.error(f"현재 페이지 소스를 '{error_page_filename}' 파일로 저장했습니다. 파일을 열어 문제를 확인하세요.")
                return False
            

            # 2. 비밀번호 입력
            logger.info("비밀번호 입력 필드를 찾았습니다.")
            password_input.send_keys(password)

            # '로그인' 버튼 클릭
            logger.info("로그인 버튼을 찾고 있습니다...")
            login_button = self.wait.until(
                EC.element_to_be_clickable((By.XPATH, "//span[text()='로그인' or text()='Log in']//ancestor::button"))
            )
            logger.info("로그인 버튼 클릭!!")
            login_button.click()

            # UI가 완전히 안정화될 시간을 주기 위해 짧은 대기 시간을 추가합니다.
            time.sleep(3)

            # 3. 로그인 완료 확인
            self.wait.until(EC.presence_of_element_located((By.XPATH, "//a[@data-testid='AppTabBar_Home_Link']")))
            logger.info("로그인 성공!")
            return True

        except (TimeoutException, NoSuchElementException):
            logger.error("로그인 중 오류가 발생했습니다. CSS 선택자 또는 페이지 구조가 변경되었을 수 있습니다.", exc_info=True)
            error_page_filename = f"{pjt_home_path}/login_error_page.html"
            with open(error_page_filename, "w", encoding="utf-8") as f:
                f.write(self.driver.page_source)
            logger.error(f"현재 페이지 소스를 '{error_page_filename}' 파일로 저장했습니다. 파일을 열어 문제를 확인하세요.")
            return False
        except Exception as e:
            logger.error(f"예상치 못한 오류 발생: {e}", exc_info=True)
            return False

    def load_cookies(self):
        """
        쿠키 파일(tweet_cookies.json)을 읽어 쿠키 dict 리스트를 반환합니다.
        파일이 없거나 JSON 형식이 잘못됐으면 [쿠키 파일 오류] ERROR 로그를 남기고 None 을 반환합니다.
        (쿠키 값은 로그에 남기지 않습니다)
        """
        try:
            with open(COOKIE_FILE, "r") as file:
                cookies = json.load(file)
        except FileNotFoundError:
            logger.error(f"[쿠키 파일 오류] 쿠키 파일({COOKIE_FILE})이 없습니다. "
                         "GCS 의 tweet_cookies.json 을 확인해 주세요.")
            return None
        except ValueError as e:
            # JSONDecodeError 메시지에는 오류 위치만 담기고 파일 내용은 담기지 않습니다.
            logger.error(f"[쿠키 파일 오류] 쿠키 파일({COOKIE_FILE})의 JSON 형식이 올바르지 않습니다. "
                         f"tweet_cookies.json 을 다시 내보내 갱신해 주세요. ({e})")
            return None
        except OSError as e:
            logger.error(f"[쿠키 파일 오류] 쿠키 파일({COOKIE_FILE})을 읽지 못했습니다: {e}")
            return None

        if not isinstance(cookies, list) or not cookies or not all(isinstance(cookie, dict) for cookie in cookies):
            logger.error(f"[쿠키 파일 오류] 쿠키 파일({COOKIE_FILE})의 형식이 올바르지 않습니다. "
                         "쿠키 정보(dict)가 1개 이상 든 리스트여야 합니다. tweet_cookies.json 을 다시 내보내 갱신해 주세요.")
            return None

        logger.info(f"쿠키 파일을 읽었습니다. (쿠키 {len(cookies)}개)")
        return cookies

    def check_cookie_expiry(self, cookies: list, now: dt.datetime = None):
        """
        로그인에 필요한 쿠키(LOGIN_COOKIE_NAMES)의 만료까지 남은 일수를 로그로 남깁니다.
        경고만 하고 로그인 진행 여부에는 영향을 주지 않습니다. (쿠키 값은 로그에 남기지 않습니다)
        :param list cookies: 쿠키 파일에서 읽은 쿠키 dict 리스트 (expirationDate 또는 expiry 키 사용)
        :param dt.datetime now: 기준 시각, 미지정 시 현재 시각 (UTC)
        """
        if now is None:
            now = dt.datetime.now(dt.timezone.utc)

        for cookie_name in LOGIN_COOKIE_NAMES:
            cookie = next((c for c in cookies if c.get('name') == cookie_name), None)
            if cookie is None:
                logger.error(f"[쿠키 누락] 로그인에 필요한 {cookie_name} 쿠키가 쿠키 파일에 없습니다. "
                             "로그인에 실패할 수 있으니 tweet_cookies.json 을 갱신해 주세요.")
                continue

            expires_at = cookie.get('expirationDate', cookie.get('expiry'))
            if expires_at is None:
                logger.info(f"{cookie_name} 쿠키에 만료 시각 정보가 없습니다. (세션 쿠키)")
                continue

            try:
                expires_dt = dt.datetime.fromtimestamp(float(expires_at), tz=dt.timezone.utc)
            except (TypeError, ValueError, OverflowError, OSError):
                logger.warning(f"{cookie_name} 쿠키의 만료 시각을 해석하지 못했습니다. tweet_cookies.json 을 확인해 주세요.")
                continue

            remaining_days = (expires_dt - now).total_seconds() / 86400
            expires_str = expires_dt.strftime('%Y-%m-%d %H:%M:%S UTC')
            if remaining_days <= 0:
                logger.error(f"[쿠키 만료] {cookie_name} 쿠키가 {abs(remaining_days):.1f}일 전에 만료됐습니다. "
                             f"(만료 시각: {expires_str}) tweet_cookies.json 을 갱신해 주세요.")
            elif remaining_days <= COOKIE_EXPIRY_WARNING_DAYS:
                logger.warning(f"[쿠키 만료 임박] {cookie_name} 쿠키 만료까지 {remaining_days:.1f}일 남았습니다. "
                               f"(만료 시각: {expires_str}) tweet_cookies.json 을 갱신해 주세요.")
            else:
                logger.info(f"{cookie_name} 쿠키 만료까지 {remaining_days:.1f}일 남았습니다. (만료 시각: {expires_str})")

    def _current_url(self) -> str:
        """
        로그용 현재 URL 을 반환합니다. 읽을 수 없으면 '(확인 불가)' 를 반환합니다.
        """
        try:
            return self.driver.current_url
        except Exception:
            return "(확인 불가)"

    def is_logged_in(self) -> bool:
        """
        https://x.com/home 으로 이동해 로그인 상태인지 확인합니다.
        로그인 상태에서만 보이는 화면 요소(LOGGED_IN_ELEMENT_XPATH) 중 하나가 나타나고,
        현재 URL 이 로그인 화면(LOGIN_PAGE_PATHS)이 아니면 로그인된 것으로 판정합니다.
        :return: 로그인 상태이면 True, 아니면 False
        """
        logger.info("로그인 상태를 확인합니다... (https://x.com/home)")
        self.driver.get("https://x.com/home")

        try:
            self.wait.until(EC.presence_of_element_located((By.XPATH, LOGGED_IN_ELEMENT_XPATH)))
        except TimeoutException:
            logger.error("[쿠키 로그인 실패] 로그인 상태를 확인하지 못했습니다(로그인 상태에서만 보이는 화면 요소를 찾지 못함). "
                         "쿠키가 만료됐을 수 있습니다. tweet_cookies.json 을 갱신해 주세요. "
                         f"(현재 URL: {self._current_url()})")
            return False

        current_url = self._current_url()
        if is_login_page_url(current_url):
            logger.error("[쿠키 로그인 실패] 로그인 화면으로 이동됐습니다. "
                         "쿠키가 만료됐을 수 있습니다. tweet_cookies.json 을 갱신해 주세요. "
                         f"(현재 URL: {current_url})")
            return False

        logger.info(f"로그인 상태 확인 성공 (현재 URL: {current_url})")
        return True

    def save_login_error_page(self):
        """
        로그인 확인에 실패했을 때의 화면 소스를 작업 폴더(기본 data/)의 login_error_page_<HHMMSS>.html (UTC 기준) 로 저장합니다.
        저장에 실패해도 예외를 올리지 않고 경고만 남깁니다.
        :return: 저장한 파일 경로, 실패하면 None
        """
        try:
            local_data_dir = self._get_data_dir()
            os.makedirs(local_data_dir, exist_ok=True)
            hhmmss = dt.datetime.now(dt.timezone.utc).strftime("%H%M%S")
            error_page_filename = os.path.join(local_data_dir, f"login_error_page_{hhmmss}.html")
            with open(error_page_filename, "w", encoding="utf-8") as f:
                f.write(self.driver.page_source)
        except Exception as e:
            logger.warning(f"로그인 실패 화면 소스 저장 중 오류 발생: {e}", exc_info=True)
            return None

        self.login_error_page_path = error_page_filename
        logger.error(f"현재 페이지 소스를 '{error_page_filename}' 파일로 저장했습니다. 파일을 열어 문제를 확인하세요. "
                     "(서버 배치의 작업 폴더는 배치가 끝나면 지워지므로 GCS 일자 폴더에 올라간 사본을 확인하세요.)")
        return error_page_filename

    def upload_login_error_page_to_gcs(self, base_ymd: str):
        """
        save_login_error_page() 로 저장한 화면 소스 파일을 GCS 에 업로드합니다.
        저장한 파일이 없으면 아무것도 하지 않고, 업로드에 실패해도 경고만 남깁니다.
        """
        if not self.login_error_page_path:
            return

        try:
            ret = gcs_upload_json.upload_local_file_to_gcs(self.login_error_page_path, date_str=base_ymd)
            if ret != 0:
                logger.warning(f"로그인 실패 화면 소스 업로드 실패 (반환값: {ret}): {self.login_error_page_path}")
        except Exception as e:
            logger.warning(f"로그인 실패 화면 소스 업로드 중 오류 발생: {e}", exc_info=True)

    def login_with_cookies(self) -> bool:
        """
        쿠키 파일(tweet_cookies.json)의 쿠키를 브라우저에 적용해 X(트위터)에 로그인하고 로그인 상태를 확인합니다.
        - 쿠키 파일이 없거나 형식이 잘못됐으면 ENFORCE_LOGIN_CHECK 값과 무관하게 False 를 반환합니다.
        - 로그인 확인에 실패하면 화면 소스를 작업 폴더(기본 data/)에 저장하고,
          ENFORCE_LOGIN_CHECK 가 True(강제 모드)이면 False, False(관찰 모드)이면 True 를 반환합니다.
        - False 를 반환할 때는 '[쿠키 로그인 실패] 쿠키 로그인에 실패해' 로 시작하는 CRITICAL 로그를 남깁니다.
        :return: 수집을 계속해도 되면 True, 중단해야 하면 False
        """
        self.login_error_page_path = None

        cookies = self.load_cookies()
        if cookies is None:
            logger.critical("[쿠키 로그인 실패] 쿠키 로그인에 실패해 수집을 진행할 수 없습니다. (사유: 쿠키 파일 오류)")
            return False
        self.check_cookie_expiry(cookies)

        try:
            logger.info("X.com으로 이동합니다.")
            self.driver.get("https://x.com")
            time.sleep(3)

            for cookie in cookies:
                if 'sameSite' in cookie:
                    if cookie['sameSite'] not in ['Strict', 'Lax', 'None']:
                        del cookie['sameSite']

                if 'expirationDate' in cookie:
                    cookie['expiry'] = int(cookie['expirationDate'])
                    del cookie['expirationDate']

                self.driver.add_cookie(cookie)

            logger.info("쿠키 정보를 브라우저에 적용했습니다.")

            self.driver.refresh()
            logger.info("페이지를 새로고침하여 로그인 상태를 확인합니다.")
            logged_in = self.is_logged_in()
            time.sleep(random.uniform(3.5, 5.3))

        except Exception as e:
            logger.error(f"[쿠키 로그인 실패] 쿠키 로그인 중 예상치 못한 오류 발생: {e}", exc_info=True)
            logger.critical("[쿠키 로그인 실패] 쿠키 로그인에 실패해 수집을 진행할 수 없습니다. (사유: 쿠키 적용 중 오류)")
            return False

        if logged_in:
            logger.info("쿠키 로그인 성공!")
            return True

        self.save_login_error_page()

        if ENFORCE_LOGIN_CHECK:
            logger.critical(
                "[쿠키 로그인 실패] 쿠키 로그인에 실패해 수집을 진행할 수 없습니다. "
                "(사유: 로그인 상태 확인 실패, ENFORCE_LOGIN_CHECK=True 강제 모드이므로 스크립트를 중단합니다.)"
            )
            return False

        logger.warning("ENFORCE_LOGIN_CHECK=False(관찰 모드)이므로 로그인 확인 실패를 기록만 하고 수집을 계속합니다.")
        return True

    def parse_tweet_datetime(self, datetime_str: str) -> dt.datetime:
        """
        Tweet 날짜시간 문자열을 datetime 객체로 파싱합니다.
        Tweet 날짜 형식: YYYY-MM-DDTHH:MM:SS.Z  (예: 2025-06-03T22:14:35.000Z)
        """
        try:
            # 'Z'를 '+00:00'으로 변환
            datetime_str = datetime_str.replace('Z', '+00:00')
            # datetime 객체로 파싱
            result = dt.datetime.fromisoformat(datetime_str)
            if result.tzinfo is None:
                # 타임존 정보가 없으면 UTC 로 간주 (aware datetime 과 비교 가능하도록)
                result = result.replace(tzinfo=dt.timezone.utc)
            return result
        except ValueError as e:
            logger.error(f"Failed to parse date string '{datetime_str}': {e}", exc_info=True)
            # 파싱 실패 시 매우 오래된 날짜 반환하여 필터링되도록 함
            # (start_date/end_date 가 aware 이므로 tz 없는 datetime.min 은 비교 시 TypeError 발생)
            return dt.datetime.min.replace(tzinfo=dt.timezone.utc)

    def extract_image_urls(self, article) -> list:
        """
        게시글(article) 에 첨부된 사진의 URL 목록을 반환합니다.
        - 인용한 게시글 영역 안의 사진은 제외하고(TWEET_PHOTO_IMG_XPATH), 사진이 아닌 img 는 건너뜁니다.
        - 화면에 표시된 순서를 유지하고, 같은 URL 은 한 번만 넣습니다.
        - 요소 조회에 실패하면 WARNING 로그를 남기고 빈 목록을 반환합니다. (이미지 추출 실패가 텍스트 수집을 막지 않도록)
        :param article: 게시글 article 요소
        :return: 정규화한 사진 URL 목록 (사진이 없으면 빈 목록)
        """
        image_urls = []
        try:
            for img in article.find_elements(By.XPATH, TWEET_PHOTO_IMG_XPATH):
                image_url = normalize_image_url(img.get_attribute('src'))
                if image_url is not None and image_url not in image_urls:
                    image_urls.append(image_url)
        except (NoSuchElementException, StaleElementReferenceException) as e:
            logger.warning(f"게시글의 이미지 URL 을 추출하지 못했습니다. 이미지 없이 계속합니다: {type(e).__name__}")
            return []

        return image_urls

    def _is_original_shown(self, article) -> bool:
        """
        게시글 자체(인용한 글 제외)가 원문 표시 상태인지 확인합니다.
        "Show original" 버튼이 없고 "Show translation" 버튼이 있으면 원문 표시 상태로 봅니다.
        """
        if article.find_elements(By.XPATH, SHOW_ORIGINAL_BUTTON_XPATH):
            return False
        return bool(article.find_elements(By.XPATH, SHOW_TRANSLATION_BUTTON_XPATH))

    def _wait_for_translation_buttons(self, article, timeout: float):
        """
        게시글 자체의 "Show original" 또는 "Show translation" 버튼이 나타날 때까지 최대 timeout 초 기다립니다.
        둘 다 나타나지 않아도 예외 없이 돌아갑니다. (번역 대상이 아닌 글)
        """
        polls = max(1, int(round(timeout / SHOW_ORIGINAL_POLL_SECONDS)))
        for i in range(polls + 1):
            if (article.find_elements(By.XPATH, SHOW_ORIGINAL_BUTTON_XPATH)
                    or article.find_elements(By.XPATH, SHOW_TRANSLATION_BUTTON_XPATH)):
                return
            if i < polls:
                time.sleep(SHOW_ORIGINAL_POLL_SECONDS)

    def _click_show_original(self, button):
        """
        "Show original" 버튼을 화면 가운데로 스크롤한 뒤 누릅니다.
        클릭이 다른 요소에 가려 막히면(ElementClickInterceptedException 등) 스크립트로 다시 누릅니다.
        """
        self.driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", button)
        time.sleep(SHOW_ORIGINAL_SCROLL_WAIT_SECONDS)
        try:
            button.click()
        except (ElementClickInterceptedException, ElementNotInteractableException) as e:
            logger.warning(f" -> 'Show original' 버튼 클릭이 막혀 스크립트로 다시 누릅니다: {type(e).__name__}")
            self.driver.execute_script("arguments[0].click();", button)

    def show_original_text(self, article, post_url: str) -> bool:
        """
        게시글이 자동 번역 상태이면(게시글 자체의 "Show original" 버튼이 있으면) 버튼을 눌러 원문 표시로 바꿉니다.
        - 버튼이 없으면(번역되지 않은 글) 누르지 않고 True 를 반환합니다.
        - 버튼을 누른 뒤 원문 표시(_is_original_shown)로 바뀔 때까지 최대 SHOW_ORIGINAL_WAIT_SECONDS 초 기다립니다.
        - 원문 표시로 바뀌지 않았거나 버튼을 누르지 못했으면 게시글 url 이 든 '[원문 보기 실패]' ERROR 로그를 남기고
          False 를 반환합니다. (번역문을 원문으로 저장하지 않도록 호출하는 쪽에서 그 글을 저장하지 않음)
        :param article: 게시글 article 요소 (타임라인 또는 상세 화면)
        :param post_url: 로그에 남길 게시글 url
        :return: 원문을 읽어도 되는 상태이면 True, 번역 상태가 남았으면 False
        """
        try:
            buttons = article.find_elements(By.XPATH, SHOW_ORIGINAL_BUTTON_XPATH)
            if not buttons:
                return True

            logger.info(f" -> 자동 번역문이 보이는 게시글입니다. 'Show original' 버튼을 눌러 원문을 읽습니다: {post_url}")
            self._click_show_original(buttons[0])

            polls = max(1, int(round(SHOW_ORIGINAL_WAIT_SECONDS / SHOW_ORIGINAL_POLL_SECONDS)))
            for i in range(polls + 1):
                if self._is_original_shown(article):
                    return True
                if i < polls:
                    time.sleep(SHOW_ORIGINAL_POLL_SECONDS)
            reason = f"버튼을 누른 뒤 {SHOW_ORIGINAL_WAIT_SECONDS}초 안에 원문 표시로 바뀌지 않음"
        except (NoSuchElementException, StaleElementReferenceException,
                ElementClickInterceptedException, ElementNotInteractableException, JavascriptException) as e:
            reason = f"버튼을 누르지 못함: {type(e).__name__}"

        logger.error(f"[원문 보기 실패] 자동 번역 상태가 남아 있어 이 게시글을 저장하지 않습니다. "
                     f"({reason}) url: {post_url}")
        return False

    def _warn_if_no_translation_button(self, article, text_element, post_url: str):
        """
        원문 읽기 지정 계정의 게시글을 저장하기 전에, 저장할 본문을 읽은 화면의 게시글(article)에 게시글 자체(인용한 글 제외)의
        번역 버튼("Show original" / "Show translation")이 하나도 없으면 '[번역 버튼 없음]' WARNING 로그를 남깁니다.
        - 버튼은 영어 문구로만 찾으므로, 화면 언어나 버튼 문구가 바뀌면 버튼을 못 찾아 번역문이 그대로 저장될 수 있습니다.
          번역되지 않은 글에도 버튼이 없는 경우가 있어, 구별할 수 있도록 본문 요소(text_element)의 lang 값을 함께 남깁니다.
        - show_original_text 가 True 를 반환한 화면에서만 부릅니다. 그때는 "Show original" 버튼이 이미 없으므로
          "Show translation" 버튼만 조회합니다.
        - 경고 판정용 조회이므로 조회 중 예외가 나도 밖으로 내보내지 않습니다. (경고만 남기고 글은 그대로 저장)
        :param article: 저장할 본문을 읽은 게시글 article 요소 (짧은 글은 타임라인, 긴 글은 새 탭의 상세 화면)
        :param text_element: 저장할 본문 요소 (div[data-testid='tweetText'])
        :param post_url: 로그에 남길 게시글 url
        """
        try:
            if article.find_elements(By.XPATH, SHOW_TRANSLATION_BUTTON_XPATH):
                return
            reason = "'Show original'·'Show translation' 버튼을 찾지 못했습니다"
        except Exception as e:
            reason = f"'Show original'·'Show translation' 버튼을 조회하지 못했습니다({type(e).__name__})"

        try:
            lang = text_element.get_attribute('lang')
            lang_text = lang if lang else "없음"
        except Exception as e:
            lang_text = f"확인 못 함({type(e).__name__})"

        logger.warning(f"[번역 버튼 없음] 지정 계정 게시글에서 {reason}. "
                       f"화면 언어나 버튼 문구가 바뀌었다면 자동 번역문이 저장됐을 수 있습니다. "
                       f"(본문 lang={lang_text}) url: {post_url}")

    def describe_screen(self) -> str:
        """
        지금 보고 있는 창의 화면 상태를 로그용 한 줄로 만듭니다. (화면이 시간 안에 뜨지 않았을 때의 원인 진단용)
        예: title='...' url=... article=0 tweetText=0 primaryColumn=N text='...'
        - 항목 하나를 읽다 예외가 나면 그 항목만 '?' 로 두고, 예외를 밖으로 내보내지 않습니다.
        - 로그인한 화면이라 계정 정보가 들어 있으므로 화면 소스(page_source)와 쿠키는 읽지 않습니다.
        """
        def one_line(text) -> str:
            return "'" + " ".join(str(text).split())[:SCREEN_TEXT_MAX_CHARS] + "'"

        def count(xpath) -> int:
            return len(self.driver.find_elements(By.XPATH, xpath))

        items = (
            ("title", lambda: one_line(self.driver.title)),
            ("url", lambda: self.driver.current_url),
            ("article", lambda: count("//article[@data-testid='tweet']")),
            ("tweetText", lambda: count("//div[@data-testid='tweetText']")),
            ("primaryColumn", lambda: "Y" if count("//div[@data-testid='primaryColumn']") else "N"),
            ("text", lambda: one_line(self.driver.find_element(By.TAG_NAME, 'body').text)),
        )
        parts = []
        for name, read in items:
            try:
                value = read()
            except Exception:
                value = "?"
            parts.append(f"{name}={value}")
        return " ".join(parts)

    def reset_long_post_counts(self):
        """
        긴 글 집계(long_post_*)를 모두 0 으로 되돌립니다. 재시도 한도와 본문 실패 한도도 처음부터 다시 셉니다.
        객체 하나로 여러 유저·일자를 수집하는 과거 일자 수집기(tweet_scrapper_history)가 유저·일자마다 부릅니다.
        일일 수집은 실행 전체를 한 번에 세므로 부르지 않습니다. (집계 속성의 뜻은 __init__ 참고. 속성을 더하면 여기에도 더함)
        """
        self.long_post_count = 0
        self.long_post_timeout_count = 0
        self.long_post_retry_count = 0
        self.long_post_retry_ok_count = 0
        self.long_post_failed_count = 0
        self.long_post_not_opened_count = 0

    def _fail_long_post(self, post_url: str, timestamp: str, note: str = "") -> tuple:
        """
        긴 글 1건을 본문 실패로 확정합니다. 건수가 LONG_POST_FAILURE_LIMIT 에 닿는 순간에만 ERROR 로그를 남깁니다.
        :param str note: '[긴 글 본문 실패]' 로그 끝에 붙일 말
        :return: (POST_STATUS_LONG_TEXT_FAILED, None)
        """
        self.long_post_count += 1
        self.long_post_failed_count += 1
        logger.warning(f"[긴 글 본문 실패] {post_url} | {timestamp}{note}")
        if self.long_post_failed_count == LONG_POST_FAILURE_LIMIT:
            logger.error(f"[긴 글 본문 실패 한도] 긴 글 본문 실패가 {LONG_POST_FAILURE_LIMIT}건에 이르러 "
                         "남은 긴 글은 새 탭을 열지 않습니다. X 화면 구조가 바뀌었는지 확인해 주세요.")
        return POST_STATUS_LONG_TEXT_FAILED, None

    def _read_long_post_text(self, post_url: str, timestamp: str, show_original: bool) -> tuple:
        """
        긴 글을 새 탭(상세 화면)으로 열어 전체 본문을 읽습니다.
        - 본문이 시간 안에 나타나지 않으면(TimeoutException) 화면 상태를 '[긴 글 시간 초과]' WARNING 으로 남기고, 탭을 닫은 뒤
          새 탭으로 같은 글을 다시 엽니다. 모두 LONG_POST_MAX_TRIES 번까지이고, 실행의 재시도 횟수가 LONG_POST_RETRY_LIMIT 에
          닿은 뒤에는 한 번만 엽니다.
        - 끝내 읽지 못하면 '[긴 글 본문 실패]' WARNING 을 남깁니다. 실행의 본문 실패 건수가 LONG_POST_FAILURE_LIMIT 에 닿은
          뒤에는 새 탭을 열지 않고 바로 본문 실패로 처리합니다.
        - 시간 초과가 아닌 예외는 재시도하지 않고 그대로 올립니다.
        - 새 탭은 어떤 경우에도 닫고 원래 창으로 돌아옵니다.
        :param post_url: 게시글 url
        :param timestamp: 로그에 남길 작성 시각
        :param show_original: 원문 읽기 지정 계정의 글인지 (is_show_original_target)
        :return: (POST_STATUS_OK, 본문), (POST_STATUS_LONG_TEXT_FAILED, None),
                 상세 화면에 번역 상태가 남았으면 (POST_STATUS_ERROR, None)
        """
        if self.long_post_failed_count >= LONG_POST_FAILURE_LIMIT:
            self.long_post_not_opened_count += 1
            return self._fail_long_post(post_url, timestamp, note=" | 한도 초과로 열지 않음")

        logger.info(f" -> 긴 글을 발견했습니다. 전체 텍스트를 가져옵니다: {post_url}")
        max_tries = LONG_POST_MAX_TRIES if self.long_post_retry_count < LONG_POST_RETRY_LIMIT else 1
        original_window = self.driver.current_window_handle
        for attempt in range(1, max_tries + 1):
            if attempt > 1:
                self.long_post_retry_count += 1
                if self.long_post_retry_count == LONG_POST_RETRY_LIMIT:
                    logger.warning(f"[긴 글 재시도 한도] 긴 글 재시도를 {LONG_POST_RETRY_LIMIT}번 써서 "
                                   "남은 긴 글은 한 번만 시도합니다.")
            try:
                self.driver.switch_to.new_window('tab')
                self.driver.get(post_url)
                full_text_xpath = "//article[@data-testid='tweet' and @tabindex='-1']//div[@data-testid='tweetText']"
                full_text_element = self.wait.until(EC.presence_of_element_located((By.XPATH, full_text_xpath)))
                if show_original:
                    # 새로 연 상세 화면은 다시 번역 상태이므로, 번역 관련 버튼이 그려지기를 기다렸다가 원문으로 바꾼 뒤 읽는다
                    detail_article = self.driver.find_element(By.XPATH, DETAIL_ARTICLE_XPATH)
                    self._wait_for_translation_buttons(detail_article, SHOW_ORIGINAL_DETAIL_SETTLE_SECONDS)
                    if not self.show_original_text(detail_article, post_url):
                        # 상세 화면에서 번역 상태가 남았으면 번역문을 저장하지 않는다
                        return POST_STATUS_ERROR, None
                    full_text_element = detail_article.find_element(By.XPATH, ".//div[@data-testid='tweetText']")
                    # 긴 글은 새 탭의 본문을 저장하므로 번역 버튼 확인도 이 화면에서 한다 (타임라인에서는 하지 않음)
                    self._warn_if_no_translation_button(detail_article, full_text_element, post_url)
                post_text = full_text_element.text
                time.sleep(2)
            except TimeoutException:
                self.long_post_timeout_count += 1
                # 화면 상태는 탭을 닫기 전에 읽는다
                logger.warning(f"[긴 글 시간 초과] 시도 {attempt}/{max_tries} {post_url} | {timestamp} | "
                               f"{self.describe_screen()}")
                continue
            finally:
                self.driver.close()
                self.driver.switch_to.window(original_window)

            self.long_post_count += 1
            if attempt > 1:
                self.long_post_retry_ok_count += 1
                logger.info(f"[긴 글 재시도 성공] {post_url}")
            return POST_STATUS_OK, post_text

        return self._fail_long_post(post_url, timestamp)

    def extract_post_data(self, article, processed_post_urls: set = None) -> tuple:
        """
        게시글(article) 1건을 읽어 (상태, post_data) 를 반환합니다.
        - 게시글 url 이 processed_post_urls 에 있으면 POST_STATUS_DUPLICATE 를 반환합니다.
          processed_post_urls 가 None 이면 중복 검사를 하지 않습니다.
          이 메서드는 processed_post_urls 를 수정하지 않습니다. (url 추가는 호출하는 쪽에서 함)
          예외: 긴 글의 본문을 끝내 읽지 못했으면(POST_STATUS_LONG_TEXT_FAILED) 그 url 을 넣습니다. 다음 스크롤에서 같은 글을
          다시 만나도 새 탭을 열지 않고 POST_STATUS_DUPLICATE 가 됩니다.
        - 작성 시각이 self.start_date ~ self.end_date (양 끝 포함) 밖이면 POST_STATUS_OUT_OF_RANGE 를 반환합니다.
        - 게시글 url 의 작성 계정이 SHOW_ORIGINAL_USERNAMES 에 있으면(is_show_original_target), 구간 판정 뒤 본문을 읽기
          전에 show_original_text 로 "Show original" 버튼을 눌러 원문 표시로 바꿉니다. 긴 글 판정도 그 뒤에 합니다.
          긴 글을 새 탭에서 읽을 때도(새 화면은 다시 번역 상태) 본문을 읽기 전에 같은 처리를 합니다.
          눌러도 번역 상태가 남으면 '[원문 보기 실패]' ERROR 로그를 남기고 POST_STATUS_ERROR 를 반환합니다. (번역문 저장 방지)
          저장할 본문을 읽은 화면(짧은 글은 타임라인, 긴 글은 새 탭의 상세 화면)에 번역 버튼이 하나도 없으면
          '[번역 버튼 없음]' WARNING 로그를 글마다 한 번 남기고 그대로 저장합니다. (_warn_if_no_translation_button)
          긴 글의 상세 화면 본문 대기가 타임아웃이면(저장하지 않음) 읽은 화면이 없으므로 이 경고를 남기지 않습니다.
          그 밖의 계정의 글은 버튼을 찾거나 누르지 않습니다.
        - 구간 안이지만 본문(tweetText)이 없으면(이미지·동영상만 있는 글, X Article 등) WARNING 로그를 남기고 POST_STATUS_NO_TEXT 를 반환합니다. (건너뜀, 오류 아님)
        - 긴 글(Show more / 더 보기)은 새 탭에서 전체 본문을 읽습니다. 타임아웃이면 새 탭으로 한 번 더 엽니다.
          끝내 읽지 못하면 POST_STATUS_LONG_TEXT_FAILED 를 반환합니다. (실패 문구도 타임라인의 앞부분 본문도 저장하지 않음)
          새 탭은 어떤 경우에도 닫고 원래 창으로 돌아옵니다. (_read_long_post_text)
        - 화면 요소를 찾지 못하면(NoSuchElementException, StaleElementReferenceException)
          WARNING 로그를 남기고 POST_STATUS_ERROR 를 반환합니다.
        :param article: 게시글 article 요소
        :param processed_post_urls: 이미 처리한 게시글 url 집합 (None 이면 중복 검사 안 함)
        :return: (POST_STATUS_OK, dict) 또는 (그 밖의 상태, None)
                 dict 의 키: url, id, created_at, text, image_urls
        """
        timestamp = None
        post_url = None
        try:
            # 게시글 URL을 포함하는 링크 요소 찾기
            link_element = article.find_element(By.XPATH, ".//a[time]")
            post_url = link_element.get_attribute('href')

            # 이미 처리한 게시글은 건너뛰기
            if processed_post_urls is not None and post_url in processed_post_urls:
                return POST_STATUS_DUPLICATE, None

            # 기본 정보 추출
            timestamp = link_element.find_element(By.TAG_NAME, "time").get_attribute('datetime')
            post_id = post_url.split('/')[-1]

            created_at_time = self.parse_tweet_datetime(timestamp)
            if created_at_time < self.start_date or created_at_time > self.end_date:
                logger.info(f"skip {post_url}...  {timestamp} is outside target date...")
                return POST_STATUS_OUT_OF_RANGE, None

            # 원문 읽기 지정 계정의 글은 자동 번역문이 아닌 원문을 읽도록, 본문과 긴 글 여부를 읽기 전에 "Show original" 을 누른다
            show_original = is_show_original_target(post_url)
            if show_original and not self.show_original_text(article, post_url):
                return POST_STATUS_ERROR, None

            # 본문(tweetText)이 없는 게시글(이미지·동영상만 있는 글, X Article 등)은 오류로 보지 않고 건너뛴다
            try:
                text_element = article.find_element(By.XPATH, ".//div[@data-testid='tweetText']")
                post_text = text_element.text
            except NoSuchElementException:
                logger.warning(f"skip {post_url}...  {timestamp} has no text (본문 없는 게시글)")
                return POST_STATUS_NO_TEXT, None

            # 첨부 이미지 URL 추출 (긴 글 처리로 새 탭으로 전환하기 전에 읽음)
            image_urls = self.extract_image_urls(article)

            # 긴 글 처리 로직
            is_long_post = False
            try:
                article.find_element(By.XPATH, ".//span[text()='Show more' or text()='더 보기']")
                is_long_post = True
            except NoSuchElementException:
                pass

            # 지정 계정의 짧은 글은 타임라인의 본문을 저장하므로, 저장하기 전에 이 화면에 번역 버튼이 있었는지 확인한다
            # (긴 글은 새 탭에서 본문을 다시 읽으므로 그 화면에서 확인한다. 경고는 글마다 한 번)
            if show_original and not is_long_post:
                self._warn_if_no_translation_button(article, text_element, post_url)

            if is_long_post:
                long_status, post_text = self._read_long_post_text(post_url, timestamp, show_original)
                if long_status == POST_STATUS_LONG_TEXT_FAILED and processed_post_urls is not None:
                    # 타임라인은 스크롤마다 같은 글을 다시 보여 주므로, 끝내 읽지 못한 글을 다시 열지 않게 처리한 글로 기록한다
                    processed_post_urls.add(post_url)
                if long_status != POST_STATUS_OK:
                    return long_status, None

            # 수집한 정보를 딕셔너리로 묶어 반환
            post_data = {
                'url': post_url,
                'id': post_id,
                'created_at': timestamp,
                'text': post_text,
                'image_urls': image_urls
            }
            return POST_STATUS_OK, post_data

        except (NoSuchElementException, StaleElementReferenceException):
            # msg = traceback.format_exc()
            msg = 'chk traceback....'
            logger.warning(f'find_element 함수에 의해서 요소를 찾을 수 없음. ==>\n{msg}')
            if post_url is not None and timestamp is not None:
                logger.warning(f"plz checkup post: {post_url} | {timestamp}")
            return POST_STATUS_ERROR, None

    def _open_profile_page(self, target_username: str):
        """
        프로필 주소를 열고 화면(primaryColumn)이 나타날 때까지 기다립니다.
        - 화면이 시간 안에 나타나지 않으면(TimeoutException) 화면 상태를 '[프로필 시간 초과]' WARNING 으로 남기고 같은 창에서
          같은 주소를 다시 엽니다. 모두 PROFILE_MAX_TRIES 번까지이고, 실행의 재시도 횟수가 PROFILE_RETRY_LIMIT 에 닿은 뒤에는
          한 번만 엽니다.
        - 마지막 시도도 시간 초과이면 TimeoutException 을 그대로 올립니다. (호출하는 쪽이 그 계정의 실패로 셈)
        - 주소를 여는 호출(driver.get)의 예외와 시간 초과가 아닌 예외는 재시도하지 않고 그대로 올립니다.
        """
        profile_url = f"https://x.com/{target_username}"
        max_tries = PROFILE_MAX_TRIES if self.profile_retry_count < PROFILE_RETRY_LIMIT else 1
        for attempt in range(1, max_tries + 1):
            if attempt > 1:
                self.profile_retry_count += 1
                if self.profile_retry_count == PROFILE_RETRY_LIMIT:
                    logger.warning(f"[프로필 재시도 한도] 프로필 재시도를 {PROFILE_RETRY_LIMIT}번 써서 "
                                   "남은 계정은 한 번만 엽니다.")
            self.driver.get(profile_url)
            try:
                self.wait.until(EC.presence_of_element_located((By.XPATH, "//div[@data-testid='primaryColumn']")))
            except TimeoutException:
                self.profile_timeout_count += 1
                logger.warning(f"[프로필 시간 초과] 시도 {attempt}/{max_tries} {target_username} | {self.describe_screen()}")
                if attempt == max_tries:
                    raise
                continue

            if attempt > 1:
                self.profile_retry_ok_count += 1
                logger.info(f"[프로필 재시도 성공] {target_username}")
            return

    def scrape_user_post(self, target_username: str) -> int:
        """
        특정 사용자의 프로필 페이지로 이동하여 게시글을 수집하고 파일로 저장합니다.
        시작할 때 그 사용자의 예전 수집 파일을 지우므로, 글이 0건이거나 도중에 예외가 나면 파일이 남지 않습니다.
        프로필 화면이 시간 안에 나타나지 않으면 한 번 더 열고, 그래도 나타나지 않으면 TimeoutException 을 올립니다. (_open_profile_page)
        :return: 수집한 게시글 수 (0 이상)
        """
        remove_stale_posts_file(self._get_data_dir(), target_username)

        # --- 프로필 페이지로 이동 ---
        logger.info("-" * 40)
        logger.info(f"[{target_username}] 님의 프로필 페이지를 엽니다...")
        self._open_profile_page(target_username)
        logger.info(f"[{target_username}] 님의 프로필 페이지 로딩 완료!")

        # --- 프로필 정보 추출 및 출력 ---
        try:
            name_xpath = "//div[@data-testid='UserName']//span[1]//span[1]"
            name_element = self.wait.until(EC.presence_of_element_located((By.XPATH, name_xpath)))
            logger.info(f"이름: {name_element.text}")
        except (TimeoutException, NoSuchElementException):
            logger.warning("이름을 찾을 수 없습니다.")

        try:
            bio_elements = self.driver.find_elements(By.XPATH, "//div[@data-testid='UserDescription']")
            if bio_elements:
                logger.info(f"소개:\n{bio_elements[0].text}")
            else:
                logger.info("소개글이 없습니다.")
        except NoSuchElementException:
            logger.warning("소개글을 찾을 수 없습니다.")

        logger.info("타임라인 콘텐츠가 로드될 때까지 대기합니다...")
        self.wait.until(EC.presence_of_element_located((By.XPATH, "//div[@data-testid='cellInnerDiv']")))
        time.sleep(5)  # 스크롤 관련 스크립트가 완전히 초기화될 시간을 추가로 확보합니다.

        logger.info("게시글을 수집합니다...")
        posts_list = []
        processed_post_urls = set()

        for i in range(SCROLL_COUNT):
            logger.info(f"스크롤 {i + 1}/{SCROLL_COUNT} 진행 중...")
            articles = self.driver.find_elements(By.XPATH, "//article[@data-testid='tweet']")
            skip_article_cnt = 0
            for article in articles:
                # 게시글 1건 읽기 (중복·구간 밖·요소 오류는 extract_post_data 가 판정하고 로그를 남김)
                # 긴 글 본문 실패(POST_STATUS_LONG_TEXT_FAILED)도 목록에 넣지 않으며, url 은 extract_post_data 가 처리한 url 로 기록함
                status, post_data = self.extract_post_data(article, processed_post_urls)
                if status == POST_STATUS_OUT_OF_RANGE:
                    skip_article_cnt += 1
                elif status == POST_STATUS_OK:
                    # 수집한 게시글을 리스트에 추가하고 처리한 url 로 기록
                    posts_list.append(post_data)
                    processed_post_urls.add(post_data['url'])

            # 페이지 맨 아래로 스크롤하여 새 게시글을 로드합니다.
            self.driver.execute_script("window.scrollTo(0, document.body.scrollHeight);")
            # 새 게시글이 로드될 때까지 잠시 기다립니다.
            time.sleep(random.uniform(3.7, 5.5))

            if skip_article_cnt >= 4:
                logger.info(f"skip_article_cnt ==> {skip_article_cnt}")
                logger.info("stop scroll for skip out-date post!!")
                break

        # --- 결과 출력 및 파일 저장 ---
        if posts_list:
            # 수집된 게시글 목록 출력
            for i, post in enumerate(posts_list):
                msg = post['text'][:50].replace('\n', ' ')
                logger.info(f"[{i + 1}]")
                logger.info(f"  URL: {post['url']}")
                logger.info(f"  작성 시간: {post['created_at']}")
                logger.info(f"  내용(50글자):{msg}")
                logger.info(f"  이미지 수: {len(post['image_urls'])}")
                logger.info("-" * 20)

            logger.info(f"[{target_username}] 님으로부터 총 {len(posts_list)}개의 게시글을 수집했습니다.")
            output_filename = os.path.join(self._get_data_dir(), f"{target_username}_posts.json")
            data_to_save = {"data": posts_list}
            # JSON 파일로 저장하는 부분
            try:
                with open(output_filename, 'w', encoding='utf-8') as f:
                    json.dump(data_to_save, f, ensure_ascii=False, indent=4)
                logger.info(f"-> 게시글을 '{output_filename}' 파일로 성공적으로 저장했습니다.")
            except Exception as e:
                logger.warning(f"-> '{output_filename}' 파일 저장 중 오류 발생: {e}", exc_info=True)
        else:
            logger.warning(f"[{target_username}] 님의 게시글을 수집하지 못했습니다.")

        return len(posts_list)

    def upload_posts_json_to_gcs(self, target_username: str, base_ymd: str):
        local_data_dir = self._get_data_dir()
        filename = f"{target_username}_posts.json"
        local_file_path = os.path.join(local_data_dir, filename)
        
        if not os.path.exists(local_file_path):
            logger.warning(f"{filename} 파일이 없습니다!")
            return
        
        try:                
            gcs_upload_json.upload_local_file_to_gcs(local_file_path, date_str=base_ymd)
            
        except Exception as e:            
            logger.error(f"{filename} 업로드 중 오류 발생: {e}", exc_info=True)

    def scrape_target_users(self, target_usernames: list, base_ymd: str, posts_json_upload: bool = False) -> int:
        """
        사용자 목록의 게시글을 차례로 수집합니다.
        - 한 사용자의 수집에서 예외가 나면 ERROR 로그를 남기고 그 사용자만 건너뜁니다(GCS 업로드도 하지 않음).
        - 연속으로 MAX_CONSECUTIVE_SCRAPE_FAILURES 명이 실패하면 로그인 상태를 재확인한 뒤 예외를 올려 중단합니다.
        - 대상이 1명 이상인데 수집에 성공한 사용자가 없으면(전원 예외로 실패) 로그인 상태를 재확인한 뒤 예외를 올려 실패로 처리합니다.
        - 대상이 2명 이상인데 수집된 게시글 합계가 0건이면 로그인 상태를 재확인한 뒤 예외를 올려 실패로 처리합니다.
          (전원 실패와 동시에 해당하면 전원 실패로 처리합니다)
        - 게시글 0건은 수집 실패로 보지 않습니다.
        - 성공·실패한 사용자와 게시글 합계, 중단 사유를 self.scrape_report(CollectReport)에 채웁니다. 예외로 중단해도 남습니다.
        :param list target_usernames: 수집 대상 트위터 사용자 아이디 목록
        :param str base_ymd: GCS 업로드 기준 일자 (yyyymmdd)
        :param bool posts_json_upload: posts.json 파일 GCS 업로드 여부
        :return: 수집한 게시글 합계
        """
        succeeded_users = []
        failed_users = []
        total_posts = 0
        consecutive_failures = 0
        report = CollectReport(collector=REPORT_COLLECTOR_NAME, targets=list(target_usernames))
        self.scrape_report = report

        for user in target_usernames:
            try:
                post_count = self.scrape_user_post(user)
            except Exception as e:
                failed_users.append(user)
                report.failed.append(AccountFailure(user, describe_exception(e)))
                consecutive_failures += 1
                logger.error(f"[{user}] 님의 게시글 수집 중 오류가 발생해 건너뜁니다. "
                             f"(연속 실패 {consecutive_failures}/{MAX_CONSECUTIVE_SCRAPE_FAILURES}): {e}", exc_info=True)

                if consecutive_failures >= MAX_CONSECUTIVE_SCRAPE_FAILURES:
                    self._log_scrape_summary(target_usernames, succeeded_users, failed_users, total_posts)
                    self._abort_scraping("[수집 연속 실패]", f"연속 {consecutive_failures}명의 게시글 수집이 실패했습니다",
                                         ABORT_CONSECUTIVE)
                continue

            consecutive_failures = 0
            succeeded_users.append(user)
            report.succeeded.append(user)
            total_posts += post_count
            report.total_posts = total_posts
            if posts_json_upload:
                self.upload_posts_json_to_gcs(user, base_ymd)

        self._log_scrape_summary(target_usernames, succeeded_users, failed_users, total_posts)

        # 전원 실패를 먼저 판정하고, 해당하지 않을 때만 게시글 합계 0건을 판정 (_abort_scraping 은 한 번만 호출)
        if target_usernames and not succeeded_users:
            self._abort_scraping("[수집 전원 실패]", f"대상 {len(target_usernames)}명 전원의 게시글 수집이 실패했습니다",
                                 ABORT_ALL_FAILED)
        elif len(target_usernames) >= 2 and total_posts == 0:
            self._abort_scraping("[수집 게시글 0건]", f"대상 {len(target_usernames)}명에서 수집된 게시글이 0건입니다",
                                 ABORT_ZERO_POSTS)

        return total_posts

    def _log_scrape_summary(self, target_usernames: list, succeeded_users: list, failed_users: list, total_posts: int):
        """
        사용자 목록 수집 결과(성공/실패 사용자 수, 실패한 사용자, 게시글 합계)를 한 줄로 로그에 남깁니다.
        이어서 긴 글 집계를 '긴 글 결과:' 줄로 남깁니다. 본문 실패가 있으면 WARNING 이며, 계정의 성공·실패 집계와는 무관합니다.
        """
        not_attempted = len(target_usernames) - len(succeeded_users) - len(failed_users)
        msg = (f"수집 결과: 대상 {len(target_usernames)}명, 성공 {len(succeeded_users)}명, "
               f"실패 {len(failed_users)}명 (실패한 사용자: {', '.join(failed_users) if failed_users else '없음'}), "
               f"게시글 합계 {total_posts}건")
        if not_attempted > 0:
            msg += f", 중단으로 미수집 {not_attempted}명"

        if failed_users:
            logger.warning(msg)
        else:
            logger.info(msg)

        long_post_msg = (f"긴 글 결과: 긴 글 {self.long_post_count}건, 시간 초과 {self.long_post_timeout_count}번, "
                         f"재시도로 읽음 {self.long_post_retry_ok_count}건, 본문 실패 {self.long_post_failed_count}건")
        if self.long_post_not_opened_count > 0:
            long_post_msg += f"(한도로 열지 않음 {self.long_post_not_opened_count}건 포함)"
        if self.long_post_failed_count > 0:
            logger.warning(long_post_msg)
        else:
            logger.info(long_post_msg)

    def _abort_scraping(self, tag: str, reason: str, kind: str = ABORT_UNEXPECTED):
        """
        로그인 상태를 재확인해 원인에 맞는 ERROR 로그를 남긴 뒤 예외를 올려 수집을 중단합니다.
        (ENFORCE_LOGIN_CHECK 값과 무관하게 중단하며, 재확인 자체가 실패해도 중단합니다)
        :param str tag: 로그인은 정상일 때 쓸 로그 머리말 (예: [수집 연속 실패])
        :param str reason: 중단 사유
        :param str kind: 중단 종류 (ABORT_*). 재확인에서 로그인이 풀려 있으면 이 값 대신 ABORT_LOGGED_OUT 을 씁니다
        :raise ScrapeAborted: 항상. self.scrape_report 가 있으면 중단 종류와 사유를 채운 뒤 올립니다
        """
        try:
            logged_in = self.is_logged_in()
        except Exception as e:
            logger.error(f"로그인 상태 재확인 중 오류 발생: {e}", exc_info=True)
            logged_in = None

        if logged_in is False:
            tag = "[쿠키 로그인 실패]"
            kind = ABORT_LOGGED_OUT
            detail = (f"{reason}. 로그인 상태를 재확인한 결과 로그인이 풀려 있어 수집을 중단합니다. "
                      "쿠키가 만료됐을 수 있습니다. tweet_cookies.json 을 갱신해 주세요.")
        elif logged_in:
            detail = (f"{reason}. 로그인 상태는 정상이지만 수집을 중단합니다. "
                      "X 화면 구조 변경이나 네트워크 문제를 확인해 주세요.")
        else:
            detail = f"{reason}. 로그인 상태를 재확인하지 못했지만 수집을 중단합니다."

        msg = f"{tag} {detail}"
        logger.error(msg)
        if self.scrape_report is not None:
            self.scrape_report.abort = CollectAbort(kind, detail)
        raise ScrapeAborted(msg, kind, detail)


def main(base_ymd: str,
         posts_json_upload: bool = False,
         tweet_username: str = None,
         tweet_usernames: list = TARGET_USERNAMES,
         data_dir: str = None,
         ) -> CollectReport:
    """
    tweet post 수집의 메인 실행 함수.
    :param str base_ymd: post 수집 기준 일자 (yyyymmdd)
    :param bool posts_json_upload: posts.json 파일 GCS 업로드 여부
    :param str tweet_username: 조회하고 싶은 트위터 사용자 아이디
    :param list tweet_usernames: 조회하고 싶은 트위터 사용자 아이디 목록, tweet_username 값이 있으면 해당 값이 우선순위로 처리
    :param str data_dir: 수집 파일을 쓸 폴더, None 이면 {프로젝트}/data
    :return: 수집 보고 (대상·성공·실패한 사용자, 게시글 합계). 일부 사용자만 실패해도 정상 종료입니다
    :raise CollectAborted: 수집을 중단했을 때. SystemExit 의 하위 클래스(code 1)라 스크립트로 실행하면 종료 코드 1 로 끝나고,
                           중단 종류·사유와 그때까지의 결과는 예외의 report 에 있습니다
    """
    tweet_scraper = None
    # 수집을 시작하기 전에 중단하거나 단일 사용자 모드일 때 쓰는 보고 (목록 모드는 tweet_scraper.scrape_report)
    report = CollectReport(collector=REPORT_COLLECTOR_NAME,
                           targets=[tweet_username] if tweet_username else list(tweet_usernames or []))

    logger.info("==== input param ====")
    logger.info(f"base_ymd => {base_ymd}")
    logger.info(f"posts_json_upload => {posts_json_upload}")
    logger.info(f"tweet_username => {tweet_username}")
    logger.info(f"tweet_usernames => {tweet_usernames}")
    logger.info("=====================")
    
    try:
        # 날짜 범위 설정
        end_date = dt.datetime.strptime(base_ymd, "%Y%m%d")
        end_date = end_date.replace(tzinfo=dt.timezone.utc) + dt.timedelta(hours=24)
        # start_date = end_date - dt.timedelta(days=2)
        now_utc_dt = dt.datetime.now(dt.timezone.utc)
        start_date = now_utc_dt - dt.timedelta(hours=18)
        start_date = start_date.replace(tzinfo=dt.timezone.utc)
        
        if start_date > end_date:
            logger.error("start_date > end_date ... ! plz check up end_date!!")
            report.abort = CollectAbort(ABORT_UNEXPECTED, "수집 구간 시작이 끝보다 늦습니다")
            raise Exception

        # --- 설정 파일 로드 ---
        try:
            with open(CONFIG_FILE, 'r') as f:
                config = json.load(f)
            login_username = config['TWEET_USERNAME']
            login_password = config['TWEET_PASSWORD']
            verification_info = config['VERIFICATION_INFO']
        except FileNotFoundError:
            logger.error(f"오류: 설정 파일({CONFIG_FILE})을 찾을 수 없습니다.")
            report.abort = CollectAbort(ABORT_CONFIG, "설정 파일(config.json)을 찾을 수 없습니다")
            raise CollectAborted(report)  # 프로그램 종료
        except KeyError:
            logger.error(f"오류: {CONFIG_FILE}에 'TWEET_USERNAME' 또는 'TWEET_PASSWORD' 또는 'VERIFICATION_INFO' 키가 없습니다.")
            report.abort = CollectAbort(ABORT_CONFIG, "설정 파일(config.json)에 필요한 키가 없습니다")
            raise CollectAborted(report)  # 프로그램 종료

        # scraper 설정
        tweet_scraper = TweetScraper(data_dir=data_dir)
        tweet_scraper.set_target_date_range(start_date, end_date)
        tweet_scraper.set_webdriver()

        try:
            login_ok = tweet_scraper.login_with_cookies()
            # 로그인 확인 실패 시 저장한 화면 소스가 있으면 GCS 에도 올림 (업로드 실패는 경고만 남김)
            if posts_json_upload:
                tweet_scraper.upload_login_error_page_to_gcs(base_ymd)
        except Exception as e:
            # 로그인 단계의 예외 문구에는 쿠키 값이 섞일 수 있어 보고에는 클래스 이름만 적는다
            report.abort = CollectAbort(ABORT_UNEXPECTED, f"로그인 단계에서 예외가 발생했습니다 ({type(e).__name__})")
            raise
        if not login_ok:
            report.abort = CollectAbort(ABORT_LOGIN, "쿠키 로그인에 실패해 수집을 시작하지 못했습니다")
            raise Exception("로그인에 실패하여 스크립트를 중단합니다.")

        # --- 지정된 사용자가 없으면 모든 사용자에 대해 스크래핑 실행 ---
        if tweet_username:
            # 단일 사용자 모드: 수집 중 예외가 나면 바로 실패 처리 (0건은 실패로 보지 않음)
            user = tweet_username
            try:
                post_count = tweet_scraper.scrape_user_post(user)
            except Exception as e:
                error = describe_exception(e)
                report.failed.append(AccountFailure(user, error))
                report.abort = CollectAbort(ABORT_SINGLE_USER, f"[{user}] 님의 게시글 수집이 실패했습니다 ({error})")
                raise
            report.succeeded.append(user)
            report.total_posts = post_count if isinstance(post_count, int) else 0
            if posts_json_upload:
                    tweet_scraper.upload_posts_json_to_gcs(user, base_ymd)

        else:
            # 사용자 목록 모드: 실패한 사용자는 건너뛰고, 연속 실패·전체 0건이면 예외로 중단
            tweet_scraper.scrape_target_users(tweet_usernames, base_ymd, posts_json_upload)
            report = tweet_scraper.scrape_report

        # 모든 작업이 끝나면 브라우저 종료
        if tweet_scraper.driver: tweet_scraper.driver.quit()
        logger.info("\n모든 작업이 완료되어 스크립트를 종료합니다.")

    except Exception as e:
        # 브라우저 종료
        if tweet_scraper:
            if tweet_scraper.driver: tweet_scraper.driver.quit()
        logger.error("스크립트 실행 중 처리되지 않은 예외 발생", exc_info=True)

        # 목록 모드에서 수집을 시작했으면 그때까지의 성공·실패 사용자가 든 보고를 쓴다
        if tweet_scraper and tweet_scraper.scrape_report is not None:
            report = tweet_scraper.scrape_report
        if isinstance(e, ScrapeAborted):
            report.abort = CollectAbort(e.kind, e.detail)
        elif report.abort is None:
            report.abort = CollectAbort(ABORT_UNEXPECTED, describe_exception(e, ABORT_REASON_LIMIT))
        raise CollectAborted(report)

    return report

# --- 메인 실행 부분 ---
if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(
        description="tweet post 수집 메인 배치 함수"
    )

    # base_ymd 인자 추가
    parser.add_argument(
        "base_ymd",
        type=str,
        default=dt.datetime.now(dt.timezone.utc).strftime("%Y%m%d"),  # 기본값은 현재 날짜 (UTC 기준)
        help="post 수집 기준 일자 (yyyymmdd), 미입력 시 현재 날짜가 기본값",
        nargs='?'
    )

    # tweet_username 인자 추가
    parser.add_argument(
        "-u", "--tweet_username",
        type=str,
        default=None,
        help="특정 사용자 한 명만 수집할 때 지정, 미입력 시 TARGET_USERNAMES 전체 수집",
    )

    args = parser.parse_args()

    # base_ymd 유효성 검증
    try:
        dt.datetime.strptime(args.base_ymd, "%Y%m%d")
    except ValueError:
        parser.error(f"잘못된 날짜 형식입니다: {args.base_ymd}. yyyymmdd 형식으로 입력해주세요.")

    main(base_ymd=args.base_ymd, posts_json_upload=False, tweet_username=args.tweet_username)
