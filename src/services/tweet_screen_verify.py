"""
로그인 없는 X 글 화면으로 저장 본문을 표본 대조하는 도구 (tweet_source_fetch.py verify-screen 이 씀)

FxTwitter(제3자 서비스)로 받은 본문이 X 의 실제 화면과 같은지 소수 표본으로만 확인합니다. 수집 경로로 쓰지 않습니다.
(사용자 결정 2026-12-19: 로그인 없는 글 화면은 표본 대조만. 한 번에 최대 10건, 화면 사이 20초 이상)
개발 계획서: doc/plans/DEV_PLAN_TWEET_NOLOGIN_COLLECT_20261219.md (3.3절)

로그인 정보에 닿지 않는다는 보장
  - 이 모듈은 맨 위에서 표준 라이브러리만 import 하고, selenium·webdriver_manager 는 NoLoginBrowser.start() 안에서만 import 한다.
  - 로그인 수집기(tweet_scrapper_post), 과거 일자 수집기(tweet_scrapper_history), GCS 모듈(gcs_*), tweet_source_fetch 를
    import 하지 않는다. 필요한 상수는 출처를 주석으로 적고 복사했다.
  - 브라우저는 표본마다 새 임시 프로필(--user-data-dir)로 띄우고, 닫을 때 브라우저를 끝내고 프로필 폴더를 지운다.
    로그인 정보 파일을 읽거나 브라우저에 넣는 코드가 없다. 바깥에는 open(url) -> ScreenCapture 와 close() 만 내놓는다.

화면 읽기 규칙 (2026-12-19 에 로그인 없이 연 글 화면 HTML 7건으로 정함. 계획서 3.3.4)
  - 본문: <html> 을 뺀 요소 가운데 처음 나오는 lang 속성 요소. 그 안의 글자를 모두 이어 붙이고 <br> 은 줄바꿈으로 둔다.
  - 링크: 본문 안 <a href="https://t.co/…"> 의 표시 글자와 본문 안 시작 위치.
  - 사진·동영상 영역: 본문 요소가 닫힌 뒤부터 본문 요소의 부모가 닫히거나, 다음 lang 요소가 열리거나,
    인용 글 틀(data-slot="embedded-tweet-frame" 또는 <article>)이 열리는 곳까지.
    이 영역의 img[src^="https://pbs.twimg.com/media/"] 가 사진, <video> 나 src 에 video_thumb 가 든 img 가 동영상이다.
  - 저장 형식으로 바꾸기(screen_saved_text): 사진·동영상이 없으면 본문 끝의 링크를 지우고(카드로 보이는 링크),
    표시 글자가 … 로 끝나는 링크는 … 앞에서 줄을 바꾸고, U+200B 와 끝 공백을 지운다.

실행 (run_verify_screen)
  - 시작할 때와 표본마다 화면을 열기 직전에 일일 배치 시간대(KST 각 배치 시각 5분 전 ~ 20분 뒤)인지 확인하고,
    시간대이면 브라우저를 띄우지 않고 멈춘다(batch_window). 끄는 옵션은 없다.
  - 표본은 SCREEN_MAX_URLS(10)건까지, 화면 사이 대기는 SCREEN_MIN_DELAY_SECONDS(20초) 이상이다(첫 화면 전에는 기다리지 않음).
    대기 범위는 유한한 수여야 하고 최댓값은 SCREEN_MAX_DELAY_SECONDS(3600초) 이하이며, 어기면 화면을 열기 전에 ValueError 다.
    범위를 지켜도 실행부는 무작위 대기 값이 20초보다 작거나 유한하지 않으면 20초로 올려 잔다(간격이 20초 아래로 내려가지 않게 한 겹 더).
  - 로그인 화면·캡차·본문 없음·다른 글 화면·번역 표시 화면·브라우저 오류가 나오면 그 표본에서 멈추고 남은 표본은 열지 않는다.
    자동으로 다시 시도하지 않는다.
  - 보고서와 로그에는 글 본문을 넣지 않는다(글자 수, 첫 다른 위치, 그 위치의 글자 한 개만 보고서에 남김).
"""
import os
import re
import sys
import json
import math
import time
import random
import shutil
import logging
import tempfile
import datetime as dt
from dataclasses import dataclass, field
from html.parser import HTMLParser
from urllib.parse import urlparse

# --- 로거 설정 ---
logger = logging.getLogger(__file__)
formatter = logging.Formatter('%(asctime)s [%(levelname)s] %(filename)s %(lineno)d: %(message)s', datefmt='%Y-%m-%d %H:%M:%S')
logger.setLevel(logging.INFO)
stream_log = logging.StreamHandler(sys.stdout)
stream_log.setFormatter(formatter)
logger.addHandler(stream_log)

# --- 표본·간격 (옵션으로 이 값을 넘거나 줄일 수 없다) ---
SCREEN_MAX_URLS = 10                       # 한 번 실행의 최대 표본 수
SCREEN_MIN_DELAY_SECONDS = 20.0            # 화면 사이 대기의 하한(초)
SCREEN_MAX_DELAY_SECONDS = 3600.0          # 화면 사이 대기 최댓값의 상한(초). 인자 실수로 며칠을 자는 실행을 막는다
DEFAULT_SCREEN_DELAY_RANGE = (20.0, 30.0)  # 화면 사이 무작위 대기(초)
DEFAULT_BROWSER_LANG = "en-US"             # 브라우저 언어 (2026-12-19 실측은 en-US 6건·ko-KR 1건)
BROWSER_LANG_PATTERN = re.compile(r"^[A-Za-z]{2,3}(?:-[A-Za-z0-9]{2,8})*$")

# --- 화면 기다리기 ---
SCREEN_WAIT_SECONDS = 25        # 본문 lang 요소 또는 로그인 화면을 기다리는 최대 시간
SCREEN_SETTLE_SECONDS = 4       # 본문이 나온 뒤 다 그려질 때까지
SCREEN_POLL_SECONDS = 1.0       # 기다리는 동안 화면을 확인하는 간격
PAGE_LOAD_TIMEOUT_SECONDS = 60  # driver.get 의 최대 대기 (selenium 기본 300초. 넘으면 예외 -> browser_error 로 멈춤)
# 본문 lang 요소나 캡차 iframe 이 나오면 화면이 준비된 것으로 본다 (최종 판정은 page_source 를 읽어서 한다)
READY_SELECTOR = ("body [lang], iframe[src*='arkoselabs'], iframe[src*='captcha'], iframe[src*='challenge']")

# --- 일일 배치 시간대 (KST) ---
DAILY_BATCH_TIMES_KST = ("00:40", "07:40", "11:40", "13:40", "18:00", "19:40", "21:40")
BATCH_GUARD_BEFORE_MINUTES = 5  # scripts/run_tweet_scrapper_history_driver.sh 의 시간대와 같은 여유 (+18:00 추가)
BATCH_GUARD_AFTER_MINUTES = 20
KST = dt.timezone(dt.timedelta(hours=9))

# --- 브라우저 ---
# tweet_scrapper_post.py 259-260행(set_webdriver)의 User-Agent 를 복사했다 (그 모듈을 import 하지 않으려고)
BROWSER_USER_AGENT = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                      "(KHTML, like Gecko) Chrome/141.0.0.0 Safari/537.36")
PROFILE_DIR_PREFIX = "nologin_chrome_"     # 표본마다 만드는 새 임시 프로필 폴더 이름의 앞부분
# tweet_scrapper_post.py 100행 LOGIN_PAGE_PATHS 를 복사했다. 현재 URL 경로가 이 경로(또는 그 아래)이면 로그인 화면이다
LOGIN_PAGE_PATHS = ("/login", "/i/flow/login")

# --- 화면 읽기 ---
PHOTO_SRC_PREFIX = "https://pbs.twimg.com/media/"
VIDEO_THUMB_MARKER = "video_thumb"
TCO_PREFIX = "https://t.co/"
CAPTCHA_SRC_MARKERS = ("arkoselabs", "captcha", "challenge")   # iframe src 에 들어 있으면 캡차 화면 (대소문자 무시)
SHOW_ORIGINAL_TEXTS = ("Show original", "원문 보기", "原文を表示")  # 번역문을 보여 주는 화면에만 있는 글자
QUOTE_FRAME_SLOT = "embedded-tweet-frame"  # 인용 글 틀의 data-slot 값 (s1·s5 에서 확인)
ELLIPSIS = "…"
ZERO_WIDTH_SPACE = "\u200b"
VOID_TAGS = frozenset({"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param",
                       "source", "track", "wbr"})
RAW_TEXT_TAGS = frozenset({"script", "style"})

# --- 중단 사유 (그 표본에서 멈추고 남은 표본은 열지 않음. 종료 코드 1) ---
STOP_LOGIN_WALL = "login_wall"          # 현재 URL 이 로그인 화면
STOP_CAPTCHA = "captcha"                # 캡차 iframe
STOP_NO_BODY = "no_body"                # 기다린 뒤에도 본문 lang 요소가 없음 (빈 화면·삭제 글·오류 화면)
STOP_WRONG_PAGE = "wrong_page"          # canonical 이 이 글이 아님
STOP_TRANSLATED = "translated"          # 번역문을 보여 주는 화면 (로그인 없는 화면은 원문이 기본)
STOP_BROWSER_ERROR = "browser_error"    # 브라우저 시작·화면 열기 예외
STOP_BATCH_WINDOW = "batch_window"      # 일일 배치 시간대 (브라우저를 띄우지 않음)
STOP_SIGNAL = "signal"                  # 종료 신호 (SIGINT·SIGTERM)

# --- 표본별 결과 (보고서) ---
RESULT_SAME = "same"                            # 본문·사진 같음
RESULT_TEXT_DIFFERENT = "text_different"        # 본문 다름
RESULT_PHOTOS_DIFFERENT = "photos_different"    # 본문은 같고 사진 다름
RESULT_NOT_IN_SOURCE = "not_in_source"          # --source-dir 에 저장 본문이 없음 (열지 않음)
RESULT_SKIPPED_REPLY = "skipped_reply"          # 답글이라 열지 않음 (종료 코드에 반영하지 않음)
RESULT_STOPPED = "stopped"                      # 이 표본에서 중단 사유가 나옴 (stop_reason 에 사유)
RESULT_PENDING = "pending"                      # 중단으로 열지 않음
RESULT_LABELS = {RESULT_SAME: "같음", RESULT_TEXT_DIFFERENT: "본문 다름", RESULT_PHOTOS_DIFFERENT: "사진 다름",
                 RESULT_NOT_IN_SOURCE: "저장 본문 없음", RESULT_SKIPPED_REPLY: "답글이라 건너뜀",
                 RESULT_STOPPED: "중단", RESULT_PENDING: "미처리"}
BAD_RESULTS = (RESULT_TEXT_DIFFERENT, RESULT_PHOTOS_DIFFERENT, RESULT_NOT_IN_SOURCE, RESULT_STOPPED, RESULT_PENDING)
STOP_MESSAGES = {
    STOP_LOGIN_WALL: "로그인 화면으로 넘어갔습니다",
    STOP_CAPTCHA: "캡차 화면이 나왔습니다",
    STOP_NO_BODY: "기다린 뒤에도 본문이 없습니다(빈 화면·삭제된 글·오류 화면)",
    STOP_WRONG_PAGE: "다른 글의 화면입니다(canonical 이 이 글이 아님)",
    STOP_TRANSLATED: "번역문을 보여 주는 화면입니다",
    STOP_BROWSER_ERROR: "브라우저를 띄우거나 화면을 열다가 오류가 났습니다",
}

REPORT_DIR_NAME = "reports"
REPORT_COMMAND = "verify-screen"           # 보고서 이름 {UTC 시각}_verify-screen.json
DETAIL_LIMIT = 200                         # 보고서·로그에 남기는 예외 메시지 앞부분의 글자 수


# ============================================================
# 자료 형태
# ============================================================

@dataclass
class ScreenRead:
    body_text: str = None           # 본문 요소의 글자 (<br> 는 \n), 없으면 None
    body_lang: str = None
    links: list = field(default_factory=list)        # 본문 안 t.co 링크 [(본문 안 시작 위치, 표시 글자)]
    photo_keys: list = field(default_factory=list)   # 본문 영역 사진 키 (중복 없음, 순서 유지)
    has_video: bool = False
    canonical_url: str = None
    lang_element_count: int = 0
    has_show_original: bool = False  # "Show original"/"원문 보기"/"原文を表示" 글자가 있음 (번역 표시 상태)
    has_captcha: bool = False        # iframe src 에 arkoselabs·captcha·challenge


@dataclass
class ScreenSample:
    url: str
    post_id: str
    user: str
    stored: dict = None             # 저장 형식 글, 못 찾으면 None
    stored_file: str = None         # --source-dir 기준 상대 경로
    is_reply: bool = None           # 원본(raw/ 또는 profile 쪽)으로 안 경우만 True/False, 모르면 None


@dataclass
class ScreenCapture:
    current_url: str
    page_source: str


@dataclass
class VerifySummary:
    exit_code: int = 0
    stop_reason: str = None
    batch_window: str = None        # 걸린 배치 시각 ("19:40")
    report: dict = field(default_factory=dict)
    report_path: str = None


# ============================================================
# 화면 읽기 (순수 함수)
# ============================================================

def photo_key(url) -> str:
    """사진 주소의 키 (경로 마지막 부분에서 쿼리·확장자를 뺀 것). pbs.twimg.com/media/ 주소가 아니면 None"""
    if not isinstance(url, str) or not url.startswith(PHOTO_SRC_PREFIX):
        return None
    last = urlparse(url).path.rsplit("/", 1)[-1]
    key = last.split(".", 1)[0]
    return key or None


class _ScreenParser(HTMLParser):
    """page_source 를 한 번 읽어 ScreenRead 를 만듭니다. 열린 요소를 쌓아 두고 닫힘으로 본문·영역의 끝을 압니다."""

    _BEFORE, _IN_BODY, _REGION, _DONE = range(4)

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.read = ScreenRead()
        self._stack = []            # 열린 요소 이름 (빈 요소 제외)
        self._state = self._BEFORE
        self._body_depth = None     # 본문 요소의 깊이 (스택 길이)
        self._pieces = []           # 본문 글자 조각
        self._length = 0            # 지금까지 이어 붙인 본문 글자 수
        self._link_depth = None     # 열려 있는 t.co 링크 요소의 깊이
        self._link_start = 0
        self._link_text = []
        self._visible = []          # 번역 표시 판정용 글자 (script·style 제외)

    def _append_body(self, text: str):
        self._pieces.append(text)
        self._length += len(text)
        if self._link_depth is not None:
            self._link_text.append(text)

    def handle_starttag(self, tag, attrs):
        attr = {name: (value or "") for name, value in attrs}
        if tag == "link" and self.read.canonical_url is None and "canonical" in attr.get("rel", "").lower().split():
            self.read.canonical_url = attr.get("href") or None
        if tag == "iframe":
            src = attr.get("src", "").lower()
            if any(marker in src for marker in CAPTCHA_SRC_MARKERS):
                self.read.has_captcha = True
        label = attr.get("aria-label", "")
        if label and any(text in label for text in SHOW_ORIGINAL_TEXTS):
            self.read.has_show_original = True

        if self._state == self._REGION:
            if tag == "img":
                src = attr.get("src", "")
                key = photo_key(src)
                if key and key not in self.read.photo_keys:
                    self.read.photo_keys.append(key)
                if VIDEO_THUMB_MARKER in src:
                    self.read.has_video = True
            elif tag == "video":
                self.read.has_video = True

        if tag in VOID_TAGS:
            if tag == "br" and self._state == self._IN_BODY:
                self._append_body("\n")
            return

        self._stack.append(tag)
        depth = len(self._stack)
        if self._state == self._REGION and (tag == "article" or attr.get("data-slot") == QUOTE_FRAME_SLOT):
            self._state = self._DONE   # 인용 글 틀: 그 안의 사진은 본문 글의 사진이 아니다
        if attr.get("lang") and tag != "html":
            self.read.lang_element_count += 1
            if self._state == self._BEFORE:
                self._state = self._IN_BODY
                self._body_depth = depth
                self.read.body_lang = attr["lang"]
            elif self._state == self._REGION:
                self._state = self._DONE   # 다음 lang 요소 (인용 글·답글)
        if (self._state == self._IN_BODY and tag == "a" and self._link_depth is None
                and attr.get("href", "").startswith(TCO_PREFIX)):
            self._link_depth = depth
            self._link_start = self._length
            self._link_text = []

    def handle_endtag(self, tag):
        if tag in VOID_TAGS or tag not in self._stack:
            return
        while self._stack:
            popped = self._stack.pop()
            self._closed(len(self._stack) + 1)
            if popped == tag:
                break

    def _closed(self, depth: int):
        if self._link_depth == depth:
            self.read.links.append((self._link_start, "".join(self._link_text)))
            self._link_depth = None
        if self._state == self._IN_BODY and depth == self._body_depth:
            self._state = self._REGION
        elif self._state == self._REGION and depth == self._body_depth - 1:
            self._state = self._DONE       # 본문 요소의 부모가 닫힘

    def handle_data(self, data):
        if self._stack and self._stack[-1] in RAW_TEXT_TAGS:
            return
        self._visible.append(data)
        if self._state == self._IN_BODY:
            self._append_body(data)

    def finish(self) -> ScreenRead:
        self.close()
        if self._link_depth is not None:     # 닫히지 않은 링크 (잘린 HTML)
            self.read.links.append((self._link_start, "".join(self._link_text)))
            self._link_depth = None
        if self._state != self._BEFORE:
            self.read.body_text = "".join(self._pieces)
        visible = "".join(self._visible)
        if any(text in visible for text in SHOW_ORIGINAL_TEXTS):
            self.read.has_show_original = True
        return self.read


def parse_screen_html(html_text: str) -> ScreenRead:
    """글 화면의 page_source 를 읽습니다(html.parser, 표준 라이브러리). 화면 읽기 규칙은 모듈 설명을 봅니다."""
    parser = _ScreenParser()
    parser.feed(html_text or "")
    return parser.finish()


def screen_saved_text(read: ScreenRead) -> str:
    """
    화면 본문을 저장 형식 본문으로 바꿉니다 (FxTwitter 변환 build_source_text 의 2·3·6·7단계에 대응).
      1. 사진·동영상이 없으면 본문 끝(뒤 공백 제외)이 마지막 링크 표시 글자일 때 그 링크를 지운다 (카드로 보이는 링크)
      2. 표시 글자가 … 로 끝나는 링크는 … 앞에서 줄을 바꾼다 (위치가 밀리지 않게 뒤에서부터)
      3. U+200B 를 지우고 끝 공백을 지운다
    본문이 없으면 빈 문자열입니다.
    """
    if read.body_text is None:
        return ""
    text = read.body_text
    links = sorted(read.links)
    if not read.photo_keys and not read.has_video and links:
        start, shown = links[-1]
        if shown and text[start:start + len(shown)] == shown and not text[start + len(shown):].strip():
            text = text[:start]
            links = links[:-1]
    for start, shown in reversed(links):
        if shown.endswith(ELLIPSIS) and text[start:start + len(shown)] == shown:
            text = text[:start] + shown[:-len(ELLIPSIS)] + "\n" + ELLIPSIS + text[start + len(shown):]
    return text.replace(ZERO_WIDTH_SPACE, "").rstrip()


def is_login_path(url) -> bool:
    """현재 URL 의 경로가 로그인 화면(/login, /i/flow/login 또는 그 아래)인지"""
    path = urlparse(url).path if isinstance(url, str) else ""
    path = path.rstrip("/") or "/"
    return any(path == login or path.startswith(login + "/") for login in LOGIN_PAGE_PATHS)


def canonical_matches(canonical_url, post_id: str, user: str = None) -> bool:
    """canonical 의 경로가 /{계정}/status/{글 id} 인지 (계정은 대소문자 무시, user 가 None 이면 계정은 보지 않음)"""
    if not isinstance(canonical_url, str):
        return False
    parts = urlparse(canonical_url).path.rstrip("/").split("/")
    if len(parts) != 4 or parts[0] != "" or parts[2] != "status" or not parts[1]:
        return False
    if parts[3] != str(post_id):
        return False
    return user is None or parts[1].lower() == user.lower()


def judge_screen(read: ScreenRead, current_url: str, post_id: str, user: str = None) -> str:
    """
    화면이 대조할 수 있는 화면인지 봅니다. 아래 순서로 처음 걸린 중단 사유를 돌려주고, 걸린 것이 없으면 None 입니다.
    login_wall(현재 URL 이 로그인 화면) -> captcha -> no_body(본문 lang 요소 없음) -> wrong_page(canonical 이 이 글이 아님)
    -> translated("Show original" 등 번역 표시 글자가 있음)
    "Log in or sign up for X", "Continue to X", "See all the replies", "Show translation" 은 정상 화면에도 있어 보지 않습니다.
    """
    if is_login_path(current_url):
        return STOP_LOGIN_WALL
    if read.has_captcha:
        return STOP_CAPTCHA
    if read.body_text is None:
        return STOP_NO_BODY
    if not canonical_matches(read.canonical_url, post_id, user):
        return STOP_WRONG_PAGE
    if read.has_show_original:
        return STOP_TRANSLATED
    return None


def _first_diff(a: str, b: str):
    """두 글자열이 처음 다른 위치. 같으면 None, 한쪽이 다른 쪽의 앞부분이면 짧은 쪽 길이"""
    for index, (x, y) in enumerate(zip(a, b)):
        if x != y:
            return index
    return None if len(a) == len(b) else min(len(a), len(b))


def _char_at(text: str, index):
    if index is None or index >= len(text):
        return None
    return repr(text[index])


def stored_photo_keys(stored: dict):
    """저장 형식 글의 image_urls 에서 사진 키 목록 (순서 유지). image_urls 가 목록이 아니면 None"""
    urls = stored.get("image_urls") if isinstance(stored, dict) else None
    if not isinstance(urls, list):
        return None
    return [photo_key(url) or url for url in urls]


def compare_with_stored(read: ScreenRead, stored: dict) -> dict:
    """
    화면과 저장 글을 대조합니다. 본문은 screen_saved_text == stored["text"], 사진은 화면 키 목록과
    저장 image_urls 의 키 목록(순서 포함)을 비교합니다.
    :return: {"result": same|text_different|photos_different, "first_diff", "screen_length", "stored_length",
              "screen_char", "stored_char", "photos_same", "screen_photo_count", "stored_photo_count"}
             본문 자체는 넣지 않습니다(다르면 첫 다른 위치와 그 위치의 글자 한 개씩만 repr 로 남김).
    """
    screen_text = screen_saved_text(read)
    stored_text = stored.get("text") if isinstance(stored, dict) else None
    stored_keys = stored_photo_keys(stored)
    photos_same = stored_keys is not None and read.photo_keys == stored_keys
    result = {
        "result": RESULT_SAME,
        "first_diff": None,
        "screen_length": len(screen_text),
        "stored_length": len(stored_text) if isinstance(stored_text, str) else None,
        "screen_char": None,
        "stored_char": None,
        "photos_same": photos_same,
        "screen_photo_count": len(read.photo_keys),
        "stored_photo_count": len(stored_keys) if stored_keys is not None else None,
    }
    if not isinstance(stored_text, str) or screen_text != stored_text:
        other = stored_text if isinstance(stored_text, str) else ""
        index = _first_diff(screen_text, other)
        result.update(result=RESULT_TEXT_DIFFERENT, first_diff=0 if index is None else index,
                      screen_char=_char_at(screen_text, index), stored_char=_char_at(other, index))
    elif not photos_same:
        result["result"] = RESULT_PHOTOS_DIFFERENT
    return result


def batch_window_at(now_utc: dt.datetime) -> str:
    """
    지금이 일일 배치 시간대(KST 각 배치 시각 5분 전 ~ 20분 뒤, 양 끝 포함)이면 그 배치 시각("19:40"), 아니면 None.
    시각대가 없는 시각은 UTC 로 봅니다.
    """
    if now_utc.tzinfo is None:
        now_utc = now_utc.replace(tzinfo=dt.timezone.utc)
    now_kst = now_utc.astimezone(KST)
    before = dt.timedelta(minutes=BATCH_GUARD_BEFORE_MINUTES)
    after = dt.timedelta(minutes=BATCH_GUARD_AFTER_MINUTES)
    for hhmm in DAILY_BATCH_TIMES_KST:
        hour, minute = (int(part) for part in hhmm.split(":"))
        for day_offset in (-1, 0, 1):    # 자정을 넘는 시간대도 놓치지 않게 앞뒤 날의 배치도 본다
            day = now_kst.date() + dt.timedelta(days=day_offset)
            batch_at = dt.datetime(day.year, day.month, day.day, hour, minute, tzinfo=KST)
            if batch_at - before <= now_kst <= batch_at + after:
                return hhmm
    return None


# ============================================================
# 로그인 정보 없는 브라우저
# ============================================================

class NoLoginBrowser:
    """
    로그인하지 않은 headless Chrome. 처음 open 할 때(또는 start) 새 임시 프로필 폴더를 만들어 --user-data-dir 로 넘기고,
    close 에서 브라우저를 끝내고 그 폴더를 지웁니다. 한 객체는 표본 하나에만 씁니다(표본마다 새로 만듦).
    로그인 정보 파일을 읽거나 브라우저에 넣지 않습니다. 바깥에는 open(url) -> ScreenCapture 와 close() 만 내놓습니다.
    """

    def __init__(self, lang: str = DEFAULT_BROWSER_LANG, wait_seconds=SCREEN_WAIT_SECONDS,
                 settle_seconds=SCREEN_SETTLE_SECONDS, sleep=time.sleep):
        if not isinstance(lang, str) or not BROWSER_LANG_PATTERN.match(lang):
            raise ValueError(f"브라우저 언어 형식이 아닙니다(예: en-US): {lang}")
        self.lang = lang
        self.wait_seconds = wait_seconds
        self.settle_seconds = settle_seconds
        self._sleep = sleep
        self._driver = None
        self.profile_dir = None

    def chrome_arguments(self) -> list:
        """Chrome 실행 인자 (tweet_scrapper_post.set_webdriver 의 인자 + 새 임시 프로필 + 언어)"""
        return ["--headless=new", "--window-size=1920,1080", "--no-sandbox", "--disable-dev-shm-usage",
                "--disable-gpu", "--disable-blink-features=AutomationControlled",
                f"--user-agent={BROWSER_USER_AGENT}", f"--user-data-dir={self.profile_dir}", f"--lang={self.lang}"]

    def start(self):
        """새 임시 프로필로 브라우저를 띄웁니다. 실패해도 close() 를 부르면 프로필 폴더를 지웁니다."""
        if self._driver is not None:
            return
        # selenium·webdriver_manager 는 여기서만 import 한다 (화면 읽기 규칙만 쓰는 쪽은 브라우저 모듈을 읽지 않음)
        from selenium import webdriver
        from selenium.webdriver.chrome.service import Service
        from webdriver_manager.chrome import ChromeDriverManager

        if self.profile_dir is None:
            self.profile_dir = tempfile.mkdtemp(prefix=PROFILE_DIR_PREFIX)
        options = webdriver.ChromeOptions()
        for argument in self.chrome_arguments():
            options.add_argument(argument)
        options.add_experimental_option("excludeSwitches", ["enable-automation"])
        options.add_experimental_option("useAutomationExtension", False)
        options.add_experimental_option("prefs", {"intl.accept_languages": self.lang})
        self._driver = webdriver.Chrome(service=Service(ChromeDriverManager().install()), options=options)
        self._driver.set_page_load_timeout(PAGE_LOAD_TIMEOUT_SECONDS)

    def _ready(self) -> bool:
        if is_login_path(self._driver.current_url):
            return True
        return bool(self._driver.find_elements("css selector", READY_SELECTOR))

    def open(self, url: str) -> ScreenCapture:
        """
        글 화면을 열고, 본문 lang 요소·캡차 iframe 이 나오거나 로그인 화면으로 넘어갈 때까지 최대 wait_seconds 기다린 뒤
        (본문이 나왔으면 settle_seconds 더 기다려) 현재 URL 과 page_source 를 돌려줍니다.
        """
        if self._driver is None:
            self.start()
        self._driver.get(url)
        waited = 0.0
        ready = self._ready()
        while not ready and waited < self.wait_seconds:
            self._sleep(SCREEN_POLL_SECONDS)
            waited += SCREEN_POLL_SECONDS
            ready = self._ready()
        if ready and not is_login_path(self._driver.current_url):
            self._sleep(self.settle_seconds)
        return ScreenCapture(current_url=self._driver.current_url, page_source=self._driver.page_source)

    def close(self):
        """브라우저를 끝내고 임시 프로필 폴더를 지웁니다. 여러 번 불러도 됩니다."""
        driver, self._driver = self._driver, None
        profile_dir, self.profile_dir = self.profile_dir, None
        try:
            if driver is not None:
                driver.quit()
        finally:
            if profile_dir:
                shutil.rmtree(profile_dir, ignore_errors=True)
                if os.path.exists(profile_dir):
                    logger.warning(f"임시 프로필 폴더를 다 지우지 못했습니다: {profile_dir}")


# ============================================================
# 대조 실행
# ============================================================

def _utc_now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def _format_utc(value: dt.datetime) -> str:
    return value.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _write_json_atomic(path: str, obj):
    """JSON 을 같은 폴더의 임시 파일에 쓴 뒤 교체합니다 (tweet_scrapper_history.write_json_atomic 과 같은 형식)."""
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


def reserve_report_path(report_dir: str, now: dt.datetime) -> str:
    """
    보고서 경로를 정하고 빈 파일로 자리를 잡습니다. 이름은 {UTC 시각}_verify-screen.json 이고, 같은 이름이 있으면
    {UTC 시각}_2_verify-screen.json, _3_ … 으로 씁니다 (tweet_source_fetch.reserve_report_path 와 같은 이름 규칙).
    """
    os.makedirs(report_dir, exist_ok=True)
    stamp = now.astimezone(dt.timezone.utc).strftime("%Y%m%d_%H%M%S")
    number = 1
    while True:
        name = f"{stamp}_{REPORT_COMMAND}.json" if number == 1 else f"{stamp}_{number}_{REPORT_COMMAND}.json"
        path = os.path.join(report_dir, name)
        try:
            with open(path, "x", encoding="utf-8"):
                pass
        except FileExistsError:
            number += 1
            continue
        return path


def _describe_error(error: Exception) -> str:
    message = " ".join(str(error).split())
    return f"{type(error).__name__}: {message}"[:DETAIL_LIMIT]


def _base_item(index: int, sample: ScreenSample, result: str) -> dict:
    return {"index": index, "url": sample.url, "post_id": sample.post_id, "user": sample.user,
            "stored_file": sample.stored_file, "is_reply": sample.is_reply, "result": result}


def _save_html(save_html_dir: str, post_id: str, page_source: str):
    """
    화면을 {save_html_dir}/{글 id}.html 로 저장합니다(사람이 보는 용도). 저장은 부가 기능이라 어떤 이유로 실패해도
    경고만 남기고 None 을 돌려주며(대조는 계속됨, 글 본문은 로그에 넣지 않음), 빈 파일·반쯤 쓴 파일을 남기지 않습니다.
    짝 없는 서로게이트처럼 UTF-8 로 쓸 수 없는 글자는 \\ud800 같은 표기로 바꿔 씁니다.
    임시 파일에 쓴 뒤 바꿔 넣으므로, 실패해도 같은 이름의 예전 파일은 그대로 남습니다.
    """
    path = os.path.join(save_html_dir, f"{post_id}.html")
    tmp_path = f"{path}.{os.getpid()}.tmp"
    try:
        os.makedirs(save_html_dir, exist_ok=True)
        with open(tmp_path, "w", encoding="utf-8", errors="backslashreplace") as f:
            f.write(page_source or "")
        os.replace(tmp_path, path)
    except Exception as e:
        try:
            os.remove(tmp_path)
        except OSError:
            pass
        # 예외 메시지에 화면 글자가 섞일 수 있어 OSError 는 사유 문구만, 그 밖은 예외 이름만 남긴다
        reason = e.strerror if isinstance(e, OSError) and e.strerror else type(e).__name__
        logger.warning(f"  화면을 저장하지 못했습니다: {path} ({reason})")
        return None
    return path


def _open_and_compare(index: int, sample: ScreenSample, browser_factory, save_html_dir: str = None) -> dict:
    """새 브라우저로 화면 하나를 열고(예외가 나도 닫음) 판정·대조한 보고서 항목을 돌려줍니다."""
    browser = None
    try:
        browser = browser_factory()
        capture = browser.open(sample.url)
    except Exception as e:
        item = _base_item(index, sample, RESULT_STOPPED)
        item.update(stop_reason=STOP_BROWSER_ERROR, detail=_describe_error(e))
        return item
    finally:
        if browser is not None:
            try:
                browser.close()
            except Exception as e:
                logger.warning(f"  브라우저를 닫다가 오류가 났습니다: {_describe_error(e)}")

    saved_html = _save_html(save_html_dir, sample.post_id, capture.page_source) if save_html_dir else None
    read = parse_screen_html(capture.page_source)
    reason = judge_screen(read, capture.current_url, sample.post_id, sample.user)
    item = _base_item(index, sample, RESULT_STOPPED if reason else RESULT_SAME)
    item.update(current_url=capture.current_url, canonical_url=read.canonical_url, body_lang=read.body_lang,
                lang_element_count=read.lang_element_count, has_video=read.has_video,
                screen_photo_count=len(read.photo_keys), saved_html=saved_html)
    if reason:
        item["stop_reason"] = reason
        return item
    item.update(compare_with_stored(read, sample.stored))
    return item


def _log_item(total: int, item: dict):
    index, label, url = item["index"], RESULT_LABELS[item["result"]], item["url"]
    result = item["result"]
    if result in (RESULT_SAME, RESULT_TEXT_DIFFERENT, RESULT_PHOTOS_DIFFERENT):
        sizes = (f"화면 본문 {item.get('screen_length')}자, 저장 본문 {item.get('stored_length')}자, "
                 f"사진 {item.get('screen_photo_count')}/{item.get('stored_photo_count')}")
        if result == RESULT_SAME:
            logger.info(f"[{index}/{total}] {label} {url} ({sizes})")
        elif result == RESULT_TEXT_DIFFERENT:
            logger.warning(f"[{index}/{total}] {label} {url} ({sizes}, 첫 다른 위치 {item.get('first_diff')})")
        else:
            logger.warning(f"[{index}/{total}] {label} {url} ({sizes})")
    elif result == RESULT_NOT_IN_SOURCE:
        logger.warning(f"[{index}/{total}] {label} {url} (--source-dir 에서 이 글을 찾지 못해 화면을 열지 않음)")
    elif result == RESULT_SKIPPED_REPLY:
        logger.info(f"[{index}/{total}] {label} {url} (답글 화면은 원글이 위에 나와 이 규칙으로 대조할 수 없음)")
    elif result == RESULT_STOPPED:
        reason = item.get("stop_reason")
        where = item.get("detail") or f"현재 URL {item.get('current_url')}"
        logger.error(f"[{index}/{total}] {label}({reason}) {url} - {STOP_MESSAGES.get(reason, reason)} ({where})")


def _totals(items: list, opened: int) -> dict:
    totals = {"samples": len(items), "opened": opened}
    for result in RESULT_LABELS:
        totals[result] = sum(1 for item in items if item["result"] == result)
    return totals


def _is_finite_number(value) -> bool:
    """불리언·문자열이 아닌 유한한 수(int·float)인지. nan·inf 와 float 로 바꿀 수 없을 만큼 큰 int 는 아님"""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def validate_delay_range(delay_range):
    """
    화면 사이 대기 범위(초 단위 (최소, 최대))가 쓸 수 있는 값인지 확인합니다. 화면을 열기 전에 불러야 합니다.
    (tweet_source_fetch 의 --delay-min·--delay-max 검사도 이 함수를 씁니다.)
    :raise ValueError: 두 값이 아니거나, 수가 아니거나(불리언·문자열 포함), 유한하지 않거나(nan·inf),
                       최소가 SCREEN_MIN_DELAY_SECONDS 보다 작거나, 최소가 최대보다 크거나, 최대가 SCREEN_MAX_DELAY_SECONDS 보다 큼
    """
    try:
        low, high = delay_range
    except (TypeError, ValueError):
        raise ValueError(f"화면 사이 대기는 (최소, 최대) 두 값이어야 합니다: {delay_range!r}") from None
    if not (_is_finite_number(low) and _is_finite_number(high)):
        raise ValueError(f"화면 사이 대기는 유한한 수(초)여야 합니다: {delay_range!r}")
    if low < SCREEN_MIN_DELAY_SECONDS:
        raise ValueError(f"화면 사이 대기는 {SCREEN_MIN_DELAY_SECONDS:g}초 이상이어야 합니다: {delay_range!r}")
    if low > high:
        raise ValueError(f"화면 사이 대기의 최소가 최대보다 클 수 없습니다: {delay_range!r}")
    if high > SCREEN_MAX_DELAY_SECONDS:
        raise ValueError(f"화면 사이 대기의 최대는 {SCREEN_MAX_DELAY_SECONDS:g}초 이하여야 합니다: {delay_range!r}")


def _wait_seconds(value) -> float:
    """무작위 대기 값을 잘 때 쓸 초로 바꿉니다. 하한보다 작거나 유한한 수가 아니면 하한으로 올려 화면 사이가 하한 아래로 내려가지 않게 합니다."""
    if _is_finite_number(value) and value >= SCREEN_MIN_DELAY_SECONDS:
        return float(value)
    return SCREEN_MIN_DELAY_SECONDS


def preview_verify_screen(samples: list, now=None, delay_range=DEFAULT_SCREEN_DELAY_RANGE) -> VerifySummary:
    """
    미리보기: 브라우저를 띄우지 않고 파일도 쓰지 않습니다. 표본별로 열지·건너뛸지와 지금이 배치 시간대인지 알려 줍니다.
    :raise ValueError: delay_range 가 validate_delay_range 를 통과하지 못할 때 (실행했을 때와 같은 값 검사)
    """
    validate_delay_range(delay_range)
    now = now or _utc_now
    window = batch_window_at(now())
    plans = []
    for index, sample in enumerate(samples, start=1):
        if sample.stored is None:
            plan = RESULT_NOT_IN_SOURCE
        elif sample.is_reply:
            plan = RESULT_SKIPPED_REPLY
        else:
            plan = "open"
        plans.append({"index": index, "url": sample.url, "post_id": sample.post_id, "stored_file": sample.stored_file,
                      "is_reply": sample.is_reply, "plan": plan})
    to_open = sum(1 for plan in plans if plan["plan"] == "open")
    report = {"mode": "preview", "batch_window": window,
              "totals": {"samples": len(samples), "open": to_open,
                         RESULT_NOT_IN_SOURCE: sum(1 for p in plans if p["plan"] == RESULT_NOT_IN_SOURCE),
                         RESULT_SKIPPED_REPLY: sum(1 for p in plans if p["plan"] == RESULT_SKIPPED_REPLY)},
              "samples": plans}
    logger.info(f"verify-screen (미리보기): 표본 {len(samples)}건, 열 화면 {to_open}건, "
                f"저장 본문 없음 {report['totals'][RESULT_NOT_IN_SOURCE]}건, 답글이라 건너뜀 {report['totals'][RESULT_SKIPPED_REPLY]}건")
    for plan in plans:
        if plan["plan"] == "open":
            reply_note = "" if plan["is_reply"] is False else " (답글 여부를 알 수 없음: 원본 없음)"
            logger.info(f"  [{plan['index']}] 열 화면 {plan['url']} (저장 본문 {plan['stored_file']}){reply_note}")
        elif plan["plan"] == RESULT_NOT_IN_SOURCE:
            logger.warning(f"  [{plan['index']}] 저장 본문 없음(열지 않음, 종료 코드 1) {plan['url']}")
        else:
            logger.info(f"  [{plan['index']}] 답글이라 건너뜀(열지 않음) {plan['url']}")
    if window:
        logger.warning(f"  지금은 일일 배치 시간대({window} KST 전후)라 --execute 로 실행하면 화면을 열지 않고 멈춥니다.")
    if to_open:
        seconds = (to_open - 1) * sum(delay_range) / 2 + to_open * (SCREEN_SETTLE_SECONDS + 10)
        logger.info(f"  --execute 로 실행하면 화면 {to_open}회 (간격 {delay_range[0]:g}~{delay_range[1]:g}초, 약 {seconds / 60:.1f}분)")
    return VerifySummary(exit_code=0, batch_window=window, report=report)


def run_verify_screen(samples: list, report_dir: str, browser_factory, execute: bool = False,
                      delay_range=DEFAULT_SCREEN_DELAY_RANGE, save_html_dir: str = None, now=None,
                      sleep=time.sleep, uniform=random.uniform, stop_requested=lambda: False,
                      args: dict = None) -> VerifySummary:
    """
    표본을 차례로 화면에서 열어 저장 본문과 대조합니다. (execute=False 이면 preview_verify_screen)
    - 표본 수가 SCREEN_MAX_URLS 를 넘거나 대기 범위가 validate_delay_range 를 통과하지 못하면(nan·inf, 수가 아닌 값,
      하한 SCREEN_MIN_DELAY_SECONDS 미만, 최소가 최대보다 큼, 최대가 SCREEN_MAX_DELAY_SECONDS 초과) ValueError (화면을 열지 않음)
    - 시작할 때와 표본마다 화면을 열기 직전에 배치 시간대이면 batch_window 로 멈춘다 (브라우저를 띄우지 않음)
    - 저장 본문 없음 -> not_in_source, 답글 -> skipped_reply (둘 다 열지 않음). 그 밖은 두 번째 화면부터 무작위 대기 뒤
      browser_factory() -> open(url) -> close()(예외가 나도 닫음) -> judge_screen -> compare_with_stored
    - 중단 사유(judge_screen·browser_error·batch_window·signal)가 나오면 멈추고 남은 표본은 pending
    - 종료 코드: 대조한 표본이 모두 same 이면 0. 다름·중단·미처리·not_in_source 가 하나라도 있으면 1
      (skipped_reply 는 반영하지 않음). 보고서는 멈춰도 {report_dir}/{UTC 시각}_verify-screen.json 에 쓴다
    :param now: 현재 시각(UTC, aware)을 돌려주는 함수 (테스트가 바꿔 끼움)
    """
    if len(samples) > SCREEN_MAX_URLS:
        raise ValueError(f"표본은 한 번에 {SCREEN_MAX_URLS}건까지입니다: {len(samples)}건")
    validate_delay_range(delay_range)
    now = now or _utc_now
    if not execute:
        return preview_verify_screen(samples, now=now, delay_range=delay_range)

    summary = VerifySummary()
    started_at = _format_utc(now())
    items = []
    opened = 0
    total = len(samples)
    logger.info(f"verify-screen (실행): 표본 {total}건, 보고서 폴더 {report_dir}")

    def check_window() -> bool:
        window = batch_window_at(now())
        if window:
            summary.stop_reason = STOP_BATCH_WINDOW
            summary.batch_window = window
            logger.error(f"일일 배치 시간대({window} KST, {BATCH_GUARD_BEFORE_MINUTES}분 전 ~ {BATCH_GUARD_AFTER_MINUTES}분 뒤)라 "
                         f"화면을 열지 않고 멈춥니다. 시간대가 지난 뒤 같은 명령을 다시 실행하세요.")
            return True
        return False

    try:
        if not check_window():
            for index, sample in enumerate(samples, start=1):
                if stop_requested():
                    summary.stop_reason = STOP_SIGNAL
                    break
                if sample.stored is None:
                    item = _base_item(index, sample, RESULT_NOT_IN_SOURCE)
                elif sample.is_reply:
                    item = _base_item(index, sample, RESULT_SKIPPED_REPLY)
                else:
                    if opened:
                        sleep(_wait_seconds(uniform(*delay_range)))
                        if stop_requested():
                            summary.stop_reason = STOP_SIGNAL
                            break
                    if check_window():
                        break
                    opened += 1
                    item = _open_and_compare(index, sample, browser_factory, save_html_dir)
                items.append(item)
                _log_item(total, item)
                if item["result"] == RESULT_STOPPED:
                    summary.stop_reason = item["stop_reason"]
                    break
    finally:
        done = {item["index"] for item in items}
        for index, sample in enumerate(samples, start=1):
            if index not in done:
                pending = _base_item(index, sample, RESULT_PENDING)
                pending["detail"] = summary.stop_reason
                items.append(pending)
        totals = _totals(items, opened)
        bad = summary.stop_reason is not None or any(item["result"] in BAD_RESULTS for item in items)
        summary.exit_code = 1 if bad else 0
        summary.report = {
            "mode": "execute",
            "started_at": started_at,
            "finished_at": _format_utc(now()),
            "args": args or {},
            "report_dir": report_dir,
            "stop_reason": summary.stop_reason,
            "batch_window": summary.batch_window,
            "exit_code": summary.exit_code,
            "totals": totals,
            "samples": items,
        }
        summary.report_path = reserve_report_path(report_dir, now())
        _write_json_atomic(summary.report_path, summary.report)

        logger.info("=" * 50)
        logger.info(f"verify-screen (실행) 종료: 표본 {totals['samples']}건, 연 화면 {opened}건, 같음 {totals[RESULT_SAME]}, "
                    f"본문 다름 {totals[RESULT_TEXT_DIFFERENT]}, 사진 다름 {totals[RESULT_PHOTOS_DIFFERENT]}, "
                    f"저장 본문 없음 {totals[RESULT_NOT_IN_SOURCE]}, 답글이라 건너뜀 {totals[RESULT_SKIPPED_REPLY]}, "
                    f"중단 {totals[RESULT_STOPPED]}, 미처리 {totals[RESULT_PENDING]}")
        if summary.stop_reason:
            logger.warning(f"  종료 사유: {summary.stop_reason} (자동으로 다시 시도하지 않습니다)")
        if totals["samples"] and totals[RESULT_SKIPPED_REPLY] == totals["samples"]:
            logger.warning("  대조한 표본이 없습니다 (모두 답글). 답글이 아닌 글로 표본을 다시 고르세요.")
        logger.info(f"  실행 보고서: {summary.report_path} (종료 코드 {summary.exit_code})")
    return summary
