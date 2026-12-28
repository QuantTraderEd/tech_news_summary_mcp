"""
트윗에 첨부된 사진의 내용을 글로 바꿔 게시글의 image_texts 필드에 넣는 모듈

사진마다 모델에 한 번 물어 한국어 설명(description)과 사진에 적힌 글을 옮긴 글(text)을 받습니다. 읽은 사진은 항목 하나로 남고,
둘 다 빈 항목은 "읽었으나 저장할 것이 없는 사진"(로고)입니다. 읽지 못한 사진은 항목이 없어 다음 배치가 다시 읽습니다.
  "image_texts": [{"url": 사진 URL, "description": 설명, "text": 옮긴 글}, ...]

  download_image                             : 사진 내려받기 (pbs.twimg.com/media/ 만)
  clean_image_answer                         : 모델의 답을 설명과 옮긴 글로 나누고, 저장할 수 없는 답을 거른다
  valid_image_texts, carry_over_image_texts  : 저장된 항목의 형식 확인, 누적 글에서 이어받기
  ImageTextReader, build_image_reader        : 실행 한 번의 판독기 (여러 장을 동시에 읽기, 상한, 집계)

Gemini 를 부르는 함수(read_image)는 밖에서 받습니다. tweet_summarizer 가 이 파일을 가져다 쓰므로 여기서 tweet_summarizer 를
import 하지 않습니다. (순환 import)
"""
import itertools
import logging
import os
import queue
import re
import sys
import time
from collections import Counter, deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field

import requests
import urllib3

from src.services import tweet_term_fix
from src.services.gemini_config import GeminiConfigError

# 로깅 설정
logger = logging.getLogger(__file__)
formatter = logging.Formatter('%(asctime)s [%(levelname)s] %(filename)s %(lineno)d: %(message)s', datefmt='%Y-%m-%d %H:%M:%S')
logger.setLevel(logging.INFO)
stream_log = logging.StreamHandler(sys.stdout)
stream_log.setFormatter(formatter)
logger.addHandler(stream_log)

IMAGE_TEXTS_FIELD = "image_texts"
IMAGE_TEXT_ITEM_KEYS = ("url", "description", "text")   # 항목의 키 (저장하는 순서)

# 사진 읽기를 켜고 끄는 환경 변수 (build_image_reader)
IMAGE_TEXT_ENV = "TWEET_IMAGE_TEXT"
IMAGE_TEXT_ON = "on"      # 변수가 없거나 비어 있을 때의 기본값
IMAGE_TEXT_OFF = "off"

# 실행 한 번의 상한. 걸린 사진은 항목이 없으므로 수집 구간 안의 다음 배치가 읽는다
IMAGE_TEXT_MAX_IMAGES_PER_POST = 4           # 글 하나에서 읽는 사진 수 (image_urls 의 앞에서부터)
IMAGE_TEXT_MAX_WORKERS = 6                   # 동시에 읽는 사진 수
IMAGE_TEXT_TIME_BUDGET = 90.0                # 사진 읽기 단계의 시간 상한(초). 지나면 아직 시작하지 않은 사진은 읽지 않는다
IMAGE_TEXT_MAX_IMAGES_PER_RUN = 150          # 실행 한 번에 읽는 사진 수 (호출이 빨라도 비용이 이 이상 늘지 않게)
IMAGE_TEXT_MAX_CONSECUTIVE_FAILURES = 6      # 이만큼 잇달아 읽지 못하면 남은 사진을 읽지 않는다 (CDN 차단·모델 장애)
# 그 사진 한 장만의 문제인 내려받기 실패(ImageDownloadError.reason). 잇단 실패로 세지 않는다. 세면 지워진 사진이 앞쪽에 여섯 장 있을 때
# 뒤의 사진이 배치마다 밀린다 (읽는 순서가 매번 같다)
IMAGE_ONLY_DOWNLOAD_FAILURES = ("http_404", "http_410", "too_large", "not_allowed_url")

# 사진 URL 접두어. tweet_scrapper_post.TWEET_IMAGE_URL_PREFIX 와 같은 값이어야 한다
IMAGE_URL_PREFIX = "https://pbs.twimg.com/media/"
IMAGE_MAX_BYTES = 5 * 1024 * 1024            # 사진 한 장의 크기 상한
IMAGE_READ_SIZE = 64 * 1024                  # 본문을 한 번에 읽는 크기
IMAGE_DOWNLOAD_TIMEOUT = (5.0, 10.0)         # 연결, 응답 대기(초). 내려받기 전체는 둘의 합을 넘기지 않는다
IMAGE_MIME_TYPES = ("image/jpeg", "image/png", "image/webp")

IMAGE_TEXT_MAX_CHARS = 4000                  # 옮긴 글(text)의 글자 수 상한
IMAGE_DESCRIPTION_MAX_CHARS = 800            # 설명(description)의 글자 수 상한
# 옮긴 글에서 같은 줄이 이만큼 잇달아 나오면 모델이 되풀이한 것으로 보고 답을 버린다. 차트 눈금(0%)이나 표의 빈 행(- | - | -)은
# 정상인 답에서도 몇 줄씩 이어지므로 넉넉히 둔다
IMAGE_TEXT_REPEATED_LINES = 20

SUMMARY_MARKER = "===SUMMARY==="             # 답의 설명 부분을 여는 줄
TEXT_MARKER = "===TEXT==="                   # 답의 옮긴 글 부분을 여는 줄
NO_TEXT_ANSWER = "NONE"                      # 저장할 것이 없는 사진(로고·워터마크뿐)의 답

# 유료 시험(2026-12-25)에서 다듬은 문안이다. 답의 형식(표시 줄 두 개, NONE)은 _parse_answer 와 맞아야 한다
# 2026-12-26 실제 경로 확인에서 일본어·중국어 사진의 설명에 원문 낱말이 남아, 설명은 항상 한국어로 쓰고 일본어·중국어로 적힌 이름은
# 한국어 이름 뒤 괄호 안에 원문을 한 번 적게 고쳤다
IMAGE_TEXT_PROMPT = """Read this image and answer in two parts, each introduced by its marker line, in this order:

===SUMMARY===
===TEXT===

SUMMARY part: 2 to 3 sentences in Korean that say what kind of image this is (table, chart, screenshot, slide, document, photo) and what it shows: the subject, what is measured or compared, and the main point or trend. For a plain photograph, one sentence is enough.
- Use only what is visible in the image. Do not add background knowledge or guesses.
- Write the summary in Korean, whatever language the image is in. Put headings, labels, categories, units, and dates printed in Japanese or Chinese into Korean (製造プロセス → 제조 공정, 兆米ドル → 조 달러, 2027年後半 → 2027년 하반기). Terms and abbreviations printed in English may stay in English.
- Copy numbers exactly as printed, and do not convert a value into another unit.
- Names (companies, products, models, people, tickers): keep a name printed in Latin letters or in Hangul exactly as printed (NVIDIA, TSMC). For a name printed in Japanese or Chinese, write its usual Korean name followed once by the printed form in parentheses, as in 엔비디아(エヌビディア), 라피더스(ラピダス), 화웨이(华为). If you do not know a usual Korean name for it, write only the printed form.
- Do not estimate values that are not printed as numbers; describe the direction or ranking in words instead.
- Do not name a person unless the name is printed in the image.

TEXT part: transcribe the informative text and numbers printed in the image, exactly as written and in their original language. Do not translate, summarize, or explain.
- Leave out interface chrome (menus, buttons, toolbars, tabs, window titles, navigation links, ads) and incidental text inside a photograph (signs, clothing, equipment labels, watermarks).
- Keep the reading order (top to bottom, left to right). Write each heading, label, list item, or paragraph on its own line, and join the lines of one sentence or paragraph that are only wrapped to fit the image.
- For a table, write one row per line and separate the cells with " | ".
- For a chart, write its title, axis labels, legend entries, and the data labels printed on it. When a printed value clearly belongs to a category label (for example a bar and its name), write them together as "label: value".
- Use plain Unicode characters (such as →, ×, ≥, ε). Do not use LaTeX or Markdown markup.
- If the image has no informative printed text (for example a plain photograph), write nothing after the marker.

If the image is only a brand logo or a watermark, answer with exactly: NONE"""

# 집계(log_summary)와 로그에 쓰는 이름
# 읽은 사진
READ_BOTH, READ_DESCRIPTION, READ_TEXT, READ_NOTHING = "설명·글", "설명만", "글만", "저장할 것 없음"
# 읽지 못한 사진: 내려받지 못함, 모델의 답을 받지 못함, 답이 정해진 형식이 아님, 답에서 같은 줄이 되풀이됨
FAIL_DOWNLOAD, FAIL_GEMINI, FAIL_FORMAT, FAIL_REJECTED = "내려받기", "Gemini", "형식 어긋남", "답 버림"
# 상한에 걸려 미룬 사진
DEFER_TIME, DEFER_RUN, DEFER_FAILURES, DEFER_POST = "시간 상한", "장수 상한", "잇단 실패", "글당 상한"


# ============================================================
# 내려받기
# ============================================================

@dataclass(frozen=True)
class DownloadedImage:
    data: bytes
    mime_type: str


class ImageDownloadError(Exception):
    """
    사진을 내려받지 못했을 때의 예외.
    reason: not_allowed_url, http_<코드>, unsupported_type, too_large, empty_body, timeout, connection
    """

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def download_image(url: str, get=requests.get, clock=time.monotonic) -> DownloadedImage:
    """
    사진 한 장을 내려받습니다. 쿠키·인증 헤더를 붙이지 않고, 리다이렉트를 따르지 않고, 다시 시도하지 않습니다.
    IMAGE_URL_PREFIX 로 시작하지 않는 URL 에는 요청을 보내지 않습니다. (저장된 값이 잘못됐을 때 다른 곳에 접속하지 않게)
    :param get: requests.get 과 같은 함수 (테스트에서 가짜를 넣는다)
    :param clock: 시각(초)을 돌려주는 함수 (테스트에서 가짜를 넣는다)
    :raise ImageDownloadError: 내려받지 못함
    """
    if not url.startswith(IMAGE_URL_PREFIX):
        raise ImageDownloadError("not_allowed_url")
    deadline = clock() + sum(IMAGE_DOWNLOAD_TIMEOUT)
    try:
        response = get(url, timeout=IMAGE_DOWNLOAD_TIMEOUT, allow_redirects=False, stream=True)
        try:
            if response.status_code != 200:
                raise ImageDownloadError(f"http_{response.status_code}")
            mime_type = (response.headers.get("Content-Type") or "").partition(";")[0].strip().lower()
            if mime_type not in IMAGE_MIME_TYPES:
                raise ImageDownloadError("unsupported_type")
            data = _read_body(response.raw, deadline, clock)
        finally:
            response.close()
    # 본문은 requests 를 거치지 않고 읽으므로(_read_body) urllib3 의 예외가 그대로 올라온다
    except (requests.Timeout, urllib3.exceptions.TimeoutError) as e:
        raise ImageDownloadError("timeout") from e
    except (requests.RequestException, urllib3.exceptions.HTTPError) as e:
        raise ImageDownloadError("connection") from e
    if not data:
        raise ImageDownloadError("empty_body")
    return DownloadedImage(data, mime_type)


def _read_body(raw, deadline: float, clock) -> bytes:
    """
    응답 본문을 IMAGE_MAX_BYTES 를 넘는지 알 수 있을 만큼만 읽습니다. deadline 이 지나면 timeout 으로 끝냅니다.
    requests 의 iter_content 는 정한 크기가 찰 때까지 돌아오지 않아 조금씩 오는 응답을 끊지 못한다. 그래서 온 만큼 바로 돌려주는
    urllib3 의 read1 로 읽는다.
    """
    body = bytearray()
    while True:
        remaining = deadline - clock()
        if remaining <= 0:
            raise ImageDownloadError("timeout")
        # 한 번의 대기도 남은 시간을 넘지 않게 한다. (본문을 다 읽었거나 서버가 연결을 끊는 응답이면 소켓이 없다)
        sock = getattr(getattr(raw, "connection", None), "sock", None)
        if sock is not None:
            sock.settimeout(min(remaining, IMAGE_DOWNLOAD_TIMEOUT[1]))
        chunk = raw.read1(min(IMAGE_READ_SIZE, IMAGE_MAX_BYTES + 1 - len(body)), decode_content=True)
        if not chunk:
            return bytes(body)
        body += chunk
        if len(body) > IMAGE_MAX_BYTES:
            raise ImageDownloadError("too_large")


# ============================================================
# 답 나누기
# ============================================================

# 답 전체를 싼 코드 블록의 여는 줄 (```, ```text). 여는 줄이 있을 때만 끝의 닫는 표시도 뗀다
_OPENING_FENCE_PATTERN = re.compile(r"```[^\S\n]*(?:[\w+-]*[^\S\n]*\n)?")
# 표시 줄과 NONE 의 앞뒤에 모델이 덧붙이는 것: 공백(폭 없는 공백 U+200B 와 BOM U+FEFF 포함)과 마크다운 꾸밈(굵게·기울임 * _, 코드 `, 제목 #)
_BLANK_CHARS = r"\s\u200b\ufeff"
_DECORATION_CHARS = r"*_`#"


def _marker_line_pattern(marker: str) -> re.Pattern:
    """
    줄의 앞쪽이 표시(===이름===)인 줄에 맞는 정규식. 표시와 그것을 싼 꾸밈까지만 맞으므로, 맞은 곳의 뒤가 표시에 붙은 글이다.
    표시의 앞에는 공백과 꾸밈만 올 수 있고, 대소문자와 === 안쪽의 띄어쓰기는 무시한다. = 이 네 개 이상이면 표시가 아니다.
    표시 바로 뒤(닫는 꾸밈의 앞이나 뒤)의 쌍점 하나는 표시의 일부로 본다.
    """
    name = marker.strip("=")
    closing = r"(?(wrapped)[*_`]*)"      # 닫는 꾸밈. 여는 꾸밈이 있을 때만
    return re.compile(rf"[{_BLANK_CHARS}#]*(?P<wrapped>[*_`][{_BLANK_CHARS}{_DECORATION_CHARS}]*)?"
                      rf"===[{_BLANK_CHARS}]*{name}[{_BLANK_CHARS}]*===(?!=)(?:[:：]{closing}|{closing}[:：]?)[{_BLANK_CHARS}]*", re.IGNORECASE)


_SUMMARY_LINE_PATTERN = _marker_line_pattern(SUMMARY_MARKER)
_TEXT_LINE_PATTERN = _marker_line_pattern(TEXT_MARKER)
# 줄의 어느 자리든 글 표시와 비슷한 글자 (====TEXT====, - ===TEXT===, ==text==). = 이 더 많아도 안쪽의 두 개씩에 맞는다. ={2,} 로 쓰면
# = 이 길게 이어진 줄에서 찾는 시간이 길이의 제곱으로 는다
_TEXT_MARKER_LIKE_PATTERN = re.compile(rf"==[{_BLANK_CHARS}]*{TEXT_MARKER.strip('=')}[{_BLANK_CHARS}]*==", re.IGNORECASE)
_ONLY_DECORATION_PATTERN = re.compile(rf"[{_BLANK_CHARS}{_DECORATION_CHARS}]*")
_WITHOUT_OUTER_BLANK_PATTERN = re.compile(rf"[^{_BLANK_CHARS}](?:.*[^{_BLANK_CHARS}])?", re.DOTALL)
# NONE 한 낱말뿐인 글 (대소문자, 앞뒤의 공백·꾸밈, 끝의 마침표는 무시)
_NONE_PATTERN = re.compile(rf"[{_BLANK_CHARS}{_DECORATION_CHARS}]*{NO_TEXT_ANSWER}[{_BLANK_CHARS}{_DECORATION_CHARS}.]*", re.IGNORECASE)
# 문장 끝. 소수점(57.0)·주소(x.com)처럼 숫자·영문자가 바로 이어지는 마침표와, 숫자 뒤에서 글이 끝난 마침표(소수점에서 잘린 것)는 아니다
_SENTENCE_END_PATTERN = re.compile(r"(?<!\d)\.(?![0-9A-Za-z])|(?<=\d)\.(?=[^0-9A-Za-z])|[。\n]")


class _AnswerError(Exception):
    """저장할 수 없는 답. kind 는 집계의 분류(FAIL_FORMAT, FAIL_REJECTED), detail 은 로그에 남길 이유"""

    def __init__(self, kind: str, detail: str):
        super().__init__(f"{kind}({detail})")
        self.kind = kind
        self.detail = detail


def clean_image_answer(answer: str, truncated: bool = False, terms: tweet_term_fix.TermList = None) -> dict | None:
    """
    모델의 답을 저장할 값으로 나눕니다. 거절·안내 문구처럼 정해진 형식(IMAGE_TEXT_PROMPT)이 아닌 답은 저장하지 않습니다.
    형식이 조금 어긋나도 뜻이 분명하면 받습니다: 표시 줄이 꾸밈에 싸였거나 대소문자·띄어쓰기가 다름, 표시 줄에 쌍점이나 글이 붙음,
    한 줄 설명 뒤에 글 표시 줄이 없음 (일반 사진). 답을 되풀이한 것은 저장하지 않습니다.
    :param bool truncated: 답이 도중에 끊겼는지 (출력 상한, 안전 필터 등). 끊겼으면 끝의 온전하지 않은 문장·줄을 버린다.
                           이 때문이든 글자 수 상한 때문이든 잘라서 남는 것이 없으면 저장하지 않는다
    :param terms: 주면 설명에 용어 목록 교정을 건다. 옮긴 글은 고치지 않는다
    :return: {"description": 설명, "text": 옮긴 글}. 둘 다 "" 이면 저장할 것이 없는 사진(로고). None 이면 저장하지 않는다
    """
    try:
        return _parse_answer(answer, truncated, terms)[0]
    except _AnswerError:
        return None


def _parse_answer(answer: str, truncated: bool, terms) -> tuple:
    """
    clean_image_answer 의 본체
    :return: ({"description", "text"}, 설명의 용어를 고친 내역 [{"before", "after"}])
    :raise _AnswerError: 저장할 수 없는 답
    """
    answer = answer.replace("\r\n", "\n").replace("\r", "\n").strip()
    fence = _OPENING_FENCE_PATTERN.match(answer)
    if fence:
        answer = answer[fence.end():].rstrip().removesuffix("```").strip()
    if not answer:
        raise _AnswerError(FAIL_FORMAT, "빈 답")
    if _is_none_answer(answer):
        return {"description": "", "text": ""}, []

    lines = answer.split("\n")
    if not _SUMMARY_LINE_PATTERN.match(lines[0]):
        raise _AnswerError(FAIL_FORMAT, "설명 표시 줄로 시작하지 않음")
    # 첫 번째 글 표시 줄에서 나눈다. 뒤에 또 나오면 사진에 찍힌 글일 수 있어 옮긴 글의 한 줄로 둔다. 없으면 설명만 있는 답이다
    text_at = next((index for index, line in enumerate(lines) if _TEXT_LINE_PATTERN.match(line)), len(lines))
    has_text_marker = text_at < len(lines)

    description = _part_text(_SUMMARY_LINE_PATTERN, lines[:text_at])
    text = _part_text(_TEXT_LINE_PATTERN, lines[text_at:]) if has_text_marker else ""
    if not has_text_marker:
        # 보통 글 한 줄인 설명만 받는다. 표시 줄을 다르게 적어 나눌 곳을 알아보지 못한 답을 저장하면 옮긴 글까지 설명으로 굳어 다시 읽지 않는다
        if _ONLY_DECORATION_PATTERN.fullmatch(description):
            raise _AnswerError(FAIL_FORMAT, "글 표시 줄이 없고 설명도 비어 있음")       # 형식을 다 쓰지 않아 로고로 볼 근거가 없다
        if "\n" in description or _SUMMARY_LINE_PATTERN.match(description) or _TEXT_MARKER_LIKE_PATTERN.search(description):
            raise _AnswerError(FAIL_FORMAT, "글 표시 줄을 알아볼 수 없음")
    if _has_another_answer(text):
        raise _AnswerError(FAIL_FORMAT, "답을 되풀이함")
    had_content = bool(description or text)
    if len(description) > IMAGE_DESCRIPTION_MAX_CHARS or (truncated and not has_text_marker):
        description = _cut_after_sentence(description)
    if _has_repeated_lines(text):
        raise _AnswerError(FAIL_REJECTED, f"같은 줄이 {IMAGE_TEXT_REPEATED_LINES}번 이상 반복")
    if len(text) > IMAGE_TEXT_MAX_CHARS or truncated:
        text = _strip_blank(text[:IMAGE_TEXT_MAX_CHARS].rpartition("\n")[0])
    if (truncated or had_content) and not description and not text:
        # 빈 항목으로 저장하면 로고와 구별되지 않아 다시 읽지 않는다. 저장하지 않고 다음 배치가 다시 읽게 한다
        raise _AnswerError(FAIL_FORMAT, "잘려서 남는 것이 없음")

    fixes = []
    if terms is not None:
        description, fixes = tweet_term_fix.fix_text(description, text, terms)
    return {"description": description, "text": text}, fixes


def _is_none_answer(text: str) -> bool:
    """글이 NONE 한 낱말뿐인지 (_NONE_PATTERN)"""
    return _NONE_PATTERN.fullmatch(text) is not None


def _strip_blank(text: str) -> str:
    """앞뒤의 공백을 뗀 글. 폭 없는 공백과 BOM 도 공백으로 본다 (_BLANK_CHARS)"""
    match = _WITHOUT_OUTER_BLANK_PATTERN.search(text)
    return match.group() if match else ""


def _part_text(marker_pattern: re.Pattern, lines: list) -> str:
    """
    표시 줄과 그 아래의 줄들에서 한 부분의 글. 표시 줄에 붙은 글은 첫 줄로 쓰고, NONE 한 낱말뿐이면 비어 있는 것으로 본다
    :param lines: 첫 줄이 marker_pattern 에 맞는 표시 줄
    """
    attached = lines[0][marker_pattern.match(lines[0]).end():]
    if _ONLY_DECORATION_PATTERN.fullmatch(attached):       # 제목 표시 줄을 닫는 ## 등
        attached = ""
    part = _strip_blank("\n".join([attached, *lines[1:]]))
    return "" if _is_none_answer(part) else part


def _has_another_answer(text: str) -> bool:
    """옮긴 글에 설명 표시 줄이 있고 그 뒤에 글 표시 줄이 또 있는지 (답을 되풀이한 것). 하나만 있으면 사진에 찍힌 글일 수 있다"""
    lines = iter(text.split("\n"))      # 둘째 any 는 첫째가 멈춘 다음 줄부터 본다
    return any(_SUMMARY_LINE_PATTERN.match(line) for line in lines) and any(_TEXT_LINE_PATTERN.match(line) for line in lines)


def _cut_after_sentence(description: str) -> str:
    """설명에서 상한 안의 마지막 문장 끝까지만 남깁니다. 없으면 빈 문자열"""
    ends = [match.end() for match in _SENTENCE_END_PATTERN.finditer(description) if match.end() <= IMAGE_DESCRIPTION_MAX_CHARS]
    return _strip_blank(description[:ends[-1]]) if ends else ""


def _has_repeated_lines(text: str) -> bool:
    """같은 줄이 IMAGE_TEXT_REPEATED_LINES 번 이상 잇달아 나오는지 (빈 줄은 세지 않는다)"""
    return any(line and sum(1 for _ in group) >= IMAGE_TEXT_REPEATED_LINES
               for line, group in itertools.groupby(line.strip() for line in text.split("\n")))


# ============================================================
# 저장 형식
# ============================================================

def _photo_urls(image_urls) -> list:
    """글의 image_urls 값에서 사진 URL 을 순서대로 (목록이 아니면 없음, 문자열이 아닌 값은 건너뜀, 같은 URL 은 한 번만)"""
    if not isinstance(image_urls, list):
        return []
    return list(dict.fromkeys(url for url in image_urls if isinstance(url, str)))


def valid_image_texts(value, image_urls: list) -> list:
    """
    저장된 image_texts 값에서 쓸 수 있는 항목만 image_urls 순서로 돌려줍니다. (새 dict 로 복사한다)
    항목이 dict 가 아니거나, 세 키 중 문자열이 아닌 것이 있거나, url 이 image_urls 에 없으면 그 항목만 버립니다.
    같은 url 이 여러 번 있으면 앞의 것을 씁니다.
    """
    items = {}
    for item in value if isinstance(value, list) else []:
        if isinstance(item, dict) and all(isinstance(item.get(key), str) for key in IMAGE_TEXT_ITEM_KEYS):
            items.setdefault(item["url"], {key: item[key] for key in IMAGE_TEXT_ITEM_KEYS})
    return [items[url] for url in _photo_urls(image_urls) if url in items]


def carry_over_image_texts(post: dict, candidate: dict | None) -> None:
    """
    누적 파일에 있던 같은 글(candidate)의 image_texts 를 post 로 이어받습니다. 이미 읽은 사진을 다시 읽지 않게 하려는 것이다.
    사진 글은 본문에 달려 있지 않으므로 원문이 달라도 이어받고, post 의 image_urls 에 있는 사진만 복사합니다.
    post 에 이미 키가 있거나 이어받을 항목이 없으면 아무것도 하지 않습니다.
    """
    if IMAGE_TEXTS_FIELD in post or not candidate:
        return
    items = valid_image_texts(candidate.get(IMAGE_TEXTS_FIELD), post.get("image_urls"))
    if items:
        post[IMAGE_TEXTS_FIELD] = items


def _add_image_texts(posts: list, results: dict) -> int:
    """
    새로 읽은 사진(사진 url -> {"description", "text"})을 글마다 image_texts 에 넣습니다. 키는 글의 맨 뒤에 둡니다.
    새 항목이 없는 글은 건드리지 않습니다. (형식이 어긋난 값이 있어도 그대로 둔다)
    :return: 항목이 늘어난 글 수
    """
    changed = 0
    for post in posts:
        image_urls = post.get("image_urls")
        items = valid_image_texts(post.get(IMAGE_TEXTS_FIELD), image_urls)
        have = {item["url"] for item in items}
        new_items = [{"url": url, **results[url]} for url in _photo_urls(image_urls) if url in results and url not in have]
        if new_items:
            post.pop(IMAGE_TEXTS_FIELD, None)
            post[IMAGE_TEXTS_FIELD] = valid_image_texts(items + new_items, image_urls)
            changed += 1
    return changed


# ============================================================
# 판독기
# ============================================================

@dataclass
class _Outcome:
    """작업 스레드가 사진 한 장을 읽은 결과"""
    url: str
    usage: Counter = field(default_factory=Counter)   # read_image 가 더한 사용량 (calls, requests, succeeded, cut)
    downloaded_bytes: int = 0
    texts: dict | None = None        # {"description", "text"}. 읽지 못했으면 None
    fixes: list = field(default_factory=list)         # 설명의 용어를 고친 내역
    failure: str = ""                # 읽지 못했을 때의 분류 (FAIL_*)
    detail: str = ""                 # 그 이유 (로그용)
    error: Exception | None = None   # 예상하지 못한 예외 또는 GeminiConfigError


class ImageTextReader:
    """
    실행 한 번(main 한 번)의 사진 판독기. 번역·요약을 모두 저장한 뒤 fill_posts 를 한 번 부르고, 끝에 log_summary 를 부릅니다.
    작업 스레드는 사진 한 장을 읽어 결과를 돌려주기만 하고(_read_one), 글과 집계는 fill_posts 를 부른 스레드만 고칩니다.
    """

    def __init__(self, read_image, download=download_image, terms: tweet_term_fix.TermList = None, model_name: str = "",
                 max_workers: int = IMAGE_TEXT_MAX_WORKERS, time_budget: float = IMAGE_TEXT_TIME_BUDGET, clock=time.monotonic):
        """
        :param read_image: read_image(image_bytes, mime_type, usage: Counter, client) -> 모델의 답 그대로. 실패면 None.
                           여러 스레드에서 동시에 불린다. usage 는 사진마다 새 Counter 이고 calls·requests·succeeded·cut 을 더한다.
                           cut 이 1 이상이면 답이 도중에 끊긴 것으로 본다
        :param download: 사진 URL -> DownloadedImage. 실패면 ImageDownloadError
        :param terms: 주면 설명에 용어 목록 교정을 건다
        :param str model_name: 집계 로그에 적는 모델 이름
        :param clock: 시각(초)을 돌려주는 함수 (테스트에서 가짜를 넣는다)
        """
        self._read_image = read_image
        self._download = download
        self._terms = terms
        self._clock = clock
        self.model_name = model_name
        self.max_workers = max_workers
        self.time_budget = time_budget
        # 집계 (log_summary)
        self.post_count = 0               # 사진 있는 글
        self.settled_post_count = 0       # 그중 읽을 사진이 없던 글
        self.counts = Counter()           # READ_*·FAIL_*·DEFER_* -> 사진 수 (같은 사진은 여러 글에 있어도 한 장)
        self.usage = Counter()            # 사진별 usage 의 합
        self.downloaded_bytes = 0
        self.elapsed_seconds = 0.0

    def fill_posts(self, posts: list, client=None) -> int:
        """
        글 목록에서 아직 읽지 않은 사진을 동시에 여러 장씩 읽어 글마다 image_texts 를 채웁니다.
        한 장의 실패는 그 사진만 빠지게 하고, 상한에 걸린 사진은 읽지 않습니다. 글은 모든 작업이 끝난 뒤에만 바뀝니다.
        :param client: read_image 에 그대로 넘기는 Gemini 클라이언트
        :return: 항목이 늘어난 글 수
        :raises GeminiConfigError: 설정 오류. 이미 시작한 다른 작업의 결과를 글에 넣은 뒤 그대로 올립니다.
        """
        started_at = self._clock()
        targets = self._collect_targets(posts)
        if not targets:
            return 0
        results, config_error = self._read_all(targets, client, started_at + self.time_budget)
        changed = _add_image_texts(posts, results)
        self.elapsed_seconds += self._clock() - started_at
        if config_error is not None:
            raise config_error
        return changed

    def _collect_targets(self, posts: list) -> dict:
        """읽을 사진을 글 순서대로 모읍니다. :return: 사진 url -> 그 사진이 처음 나온 글의 url (로그용)"""
        targets, over_run, over_post = {}, set(), set()
        for post in posts:
            urls = _photo_urls(post.get("image_urls"))
            if not urls:
                continue
            self.post_count += 1
            done = {item["url"] for item in valid_image_texts(post.get(IMAGE_TEXTS_FIELD), urls)}
            missing = [url for url in urls[:IMAGE_TEXT_MAX_IMAGES_PER_POST] if url not in done]
            over_post.update(url for url in urls[IMAGE_TEXT_MAX_IMAGES_PER_POST:] if url not in done)
            if not missing:
                self.settled_post_count += 1
            for url in missing:
                if url in targets:
                    continue
                if len(targets) < IMAGE_TEXT_MAX_IMAGES_PER_RUN:
                    targets[url] = post.get("url")
                else:
                    over_run.add(url)
        self.counts[DEFER_RUN] += len(over_run)
        self.counts[DEFER_POST] += len(over_post - targets.keys() - over_run)   # 다른 글의 앞쪽에도 있는 사진은 뺀다
        if over_run:
            logger.warning(f"[사진 읽기] 실행 한 번의 장수 상한({IMAGE_TEXT_MAX_IMAGES_PER_RUN}장)을 넘은 사진 {len(over_run)}장은 "
                           f"이번에 읽지 않습니다.")
        return targets

    def _read_all(self, targets: dict, client, deadline: float) -> tuple:
        """
        사진을 max_workers 장씩 동시에 읽습니다. 작업은 한꺼번에 넣지 않고, 자리가 나고 앞서 끝난 결과를 집계한 뒤에 하나씩 넣는다.
        그래서 시간 상한이 지나거나 중단을 정한 뒤에 시작하는 작업이 없다. 이미 시작한 작업은 끝까지 기다린다.
        :return: (읽은 사진 url -> {"description", "text"}, GeminiConfigError 또는 None)
        """
        waiting = deque(targets)
        finished = queue.SimpleQueue()     # 끝난 작업(Future). 끝난 순서대로 들어온다
        results, config_error = {}, None
        stopped_by, running, failures_in_row = None, 0, 0
        with ThreadPoolExecutor(max_workers=self.max_workers, thread_name_prefix="tweet_image_text") as pool:
            while True:
                while waiting and running < self.max_workers and stopped_by is None:
                    if self._clock() >= deadline:
                        stopped_by = DEFER_TIME
                        logger.warning(f"[사진 읽기] 시간 상한({self.time_budget:.0f}초)이 지나 남은 사진 {len(waiting)}장은 이번에 읽지 않습니다.")
                        break
                    pool.submit(self._read_one, waiting.popleft(), client).add_done_callback(finished.put)
                    running += 1
                if not running:
                    break
                outcome = finished.get().result()
                running -= 1
                self._record(outcome, targets[outcome.url])
                if outcome.texts is not None:
                    results[outcome.url] = outcome.texts
                    failures_in_row = 0
                    continue
                if outcome.failure == FAIL_DOWNLOAD and outcome.detail in IMAGE_ONLY_DOWNLOAD_FAILURES:
                    continue       # 세던 수를 늘리지도 0 으로 되돌리지도 않는다
                failures_in_row += 1
                if isinstance(outcome.error, GeminiConfigError):
                    config_error = config_error or outcome.error
                    stopped_by = stopped_by or DEFER_FAILURES      # 집계에 설정 오류의 칸은 따로 없다
                elif failures_in_row >= IMAGE_TEXT_MAX_CONSECUTIVE_FAILURES and waiting and stopped_by is None:
                    stopped_by = DEFER_FAILURES
                    logger.warning(f"[사진 읽기] {failures_in_row}번 잇달아 실패해 남은 사진 {len(waiting)}장은 이번에 읽지 않습니다.")
        if waiting:
            self.counts[stopped_by] += len(waiting)
        return results, config_error

    def _read_one(self, url: str, client) -> _Outcome:
        """(작업 스레드) 사진 한 장을 내려받아 읽습니다. 예외를 올리지 않고 결과에 담아 돌려줍니다."""
        outcome = _Outcome(url)
        stage = FAIL_DOWNLOAD      # 지금 단계에서 실패하면 셀 분류
        try:
            image = self._download(url)
            outcome.downloaded_bytes = len(image.data)
            stage = FAIL_GEMINI
            answer = self._read_image(image.data, image.mime_type, outcome.usage, client)
            if answer is None:
                outcome.failure = FAIL_GEMINI
                return outcome
            stage = FAIL_FORMAT
            outcome.texts, outcome.fixes = _parse_answer(answer, outcome.usage["cut"] > 0, self._terms)
        except ImageDownloadError as e:
            outcome.failure, outcome.detail = FAIL_DOWNLOAD, e.reason
        except _AnswerError as e:
            outcome.failure, outcome.detail = e.kind, e.detail
        except Exception as e:
            outcome.failure, outcome.error = stage, e
        return outcome

    def _record(self, outcome: _Outcome, post_url: str):
        """끝난 작업 하나를 집계하고 로그를 남깁니다."""
        self.usage += outcome.usage
        self.downloaded_bytes += outcome.downloaded_bytes
        where = f"{outcome.url} ({post_url})"
        if outcome.texts is None:
            self.counts[outcome.failure] += 1
            if isinstance(outcome.error, GeminiConfigError):
                logger.warning(f"[사진 읽기 실패] {outcome.failure}(설정 오류): {where}")
            elif outcome.error is not None:
                logger.error(f"[사진 읽기 실패] {outcome.failure}(예상하지 못한 오류): {where} "
                             f"=> {type(outcome.error).__name__}: {outcome.error}", exc_info=outcome.error)
            else:
                detail = f"({outcome.detail})" if outcome.detail else ""
                logger.warning(f"[사진 읽기 실패] {outcome.failure}{detail}: {where}")
            return
        description, text = outcome.texts["description"], outcome.texts["text"]
        if description or text:
            self.counts[READ_BOTH if description and text else READ_DESCRIPTION if description else READ_TEXT] += 1
            saved = f"설명 {len(description)}자 · 글 {len(text)}자"
        else:
            self.counts[READ_NOTHING] += 1
            saved = "저장할 것 없음"
        if outcome.fixes:
            saved += " · 용어 교정: " + ", ".join(f"{fix['before']} → {fix['after']}" for fix in outcome.fixes)
        logger.info(f"[사진 읽기] 저장 ({saved}): {where}")

    def log_summary(self) -> None:
        """실행 끝의 집계 로그 다섯 줄 (한 장도 읽지 않았어도 남긴다)"""
        logger.info(f"Tweet 사진 읽기 집계 - 사진 있는 글: {self.post_count}건 (읽을 사진이 없던 글 {self.settled_post_count}건)")
        for label, kinds in (("읽은 사진", (READ_BOTH, READ_DESCRIPTION, READ_TEXT, READ_NOTHING)),
                             ("읽지 못한 사진", (FAIL_DOWNLOAD, FAIL_GEMINI, FAIL_FORMAT, FAIL_REJECTED)),
                             ("미룬 사진", (DEFER_TIME, DEFER_RUN, DEFER_FAILURES, DEFER_POST))):
            logger.info(f"Tweet 사진 읽기 집계 - {label}: {sum(self.counts[kind] for kind in kinds)}장 "
                        f"({' · '.join(f'{kind} {self.counts[kind]}' for kind in kinds)})")
        logger.info(f"[사진 읽기 사용] {self.model_name} - {self.usage['calls']}건 · 성공 {self.usage['succeeded']}건 "
                    f"· 잘림 {self.usage['cut']}건 · API 요청 {self.usage['requests']}회 "
                    f"· 내려받기 {self.downloaded_bytes / (1024 * 1024):.1f}MB "
                    f"· 걸린 시간 {self.elapsed_seconds:.1f}초 (동시 {self.max_workers}장)")


def build_image_reader(read_image, model_name: str = "") -> ImageTextReader | None:
    """
    환경 변수 TWEET_IMAGE_TEXT 를 읽어 이번 실행에 쓸 판독기를 만듭니다. (앞뒤 공백과 대소문자는 무시)
    없거나 비어 있으면 on 입니다. 모르는 값은 끄려다 오타를 낸 것일 수 있어 끄고 WARNING 을 남깁니다.
    용어 목록을 읽지 못하면 WARNING 을 남기고 설명의 용어 교정 없이 읽습니다.
    :param read_image: ImageTextReader 의 read_image
    :param str model_name: 집계 로그에 적는 모델 이름
    :return: ImageTextReader. 끄면 None
    """
    mode = os.environ.get(IMAGE_TEXT_ENV, "").strip().lower() or IMAGE_TEXT_ON
    if mode == IMAGE_TEXT_OFF:
        return None
    if mode != IMAGE_TEXT_ON:
        logger.warning(f"[사진 읽기] {IMAGE_TEXT_ENV} 의 값을 알 수 없어 사진 읽기를 끕니다: {mode!r} "
                       f"({IMAGE_TEXT_ON}·{IMAGE_TEXT_OFF} 중 하나)")
        return None
    terms = None
    try:
        terms = tweet_term_fix.load_terms()
    except (OSError, ValueError) as e:
        logger.warning(f"[사진 읽기] 용어 목록을 읽지 못해 설명의 용어 교정 없이 사진을 읽습니다. => {type(e).__name__}: {e}")
    return ImageTextReader(read_image, terms=terms, model_name=model_name)
