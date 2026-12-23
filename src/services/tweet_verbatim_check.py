"""
번역에서 원문 그대로 남아야 하는 링크와 영문 약어를 지키는 함수 모음 (tweet_summary_backfill 의 summarize·resummarize 가 쓴다)

한국어로만 쓰라는 지시를 글자 그대로 따르는 모델은 글 끝의 링크 줄을 빼거나 한글로 읽어 적고(sankei.com/article/202610 ->
산케이닷컴/아티클/202610), 영문 약어도 읽는 소리로 적는다(AI -> 에이아이). 순한글이라 문자 섞임 검사에는 걸리지 않는다.
글자만 다루는 순수 함수이며 GCS·Gemini 등 외부에 접속하지 않는다.

  find_missing_links : 원문의 링크 중 번역에 그대로 있지 않은 것
  restore_tail_links : 원문의 끝 줄들이 링크뿐이고 번역의 나머지 줄 수가 원문과 같으면, 빠지거나 바뀐 끝 줄을 원문 줄로 되살린다
  fix_acronyms       : 원문의 약어를 한 글자씩 읽어 적은 것을 원문 표기로 고친다 (에이치비엠의 -> HBM의)

원칙은 용어 교정(tweet_term_fix)과 같이 "확실하지 않으면 바꾸지 않는다" 이다.
"""
import re
import unicodedata

from src.services import tweet_term_fix

# 링크에 쓰는 글자. 일본어·한글과 잘린 링크 뒤의 "…" 는 들어가지 않는다
_URL_CHAR = r"[A-Za-z0-9\-._~:/?#\[\]@!$&'()*+,;=%]"
# 링크: https://... 와, X 화면처럼 앞부분이 없는 "도메인/경로". 회사명(Amazon.com)·숫자(3.5)는 "/" 가 없어서, 파일 이름
# (node.js/React)은 확장자라서 링크로 보지 않는다. 저장된 원문 36,569건의 "도메인/경로" 는 이 규칙으로 모두 실제 링크였다 (2026-12-22)
_LINK_PATTERN = re.compile(
    rf"https?://{_URL_CHAR}+"
    r"|(?<![A-Za-z0-9@._/\-])(?:[A-Za-z0-9](?:[A-Za-z0-9\-]*[A-Za-z0-9])?\.)+"
    rf"(?!(?:js|ts|py|cpp|json|md|txt|pdf|csv|html?)/)[a-z]{{2,}}/{_URL_CHAR}*")
# 링크 끝에 붙은 문장 부호는 링크가 아니다
_LINK_END_CHARS = ".,:;!?'\")]*"
# 한글로 읽어 적은 링크: "산케이닷컴/아티클/202610", "뉴스.마이나비.제이피/테크플러스/아티클"
_READ_LINK_PATTERN = re.compile(r"(?=\S*[가-힣])[^\s/]+[.닷][^\s/]+/\S*")

_ACCOUNT_PATTERN = re.compile(r"@\w+")
_HANGUL_RUN_PATTERN = re.compile(r"[가-힣]*")
# 약어: 앞뒤에 다른 로마자가 없는 대문자 두 글자 이상 (HBM4 의 HBM 은 약어로 본다)
_ACRONYM_PATTERN = re.compile(r"(?<![A-Za-z0-9])[A-Z]{2,}(?![A-Za-z])")
_LETTER_NAMES = {
    "A": "에이", "B": "비", "C": "씨|시", "D": "디", "E": "이", "F": "에프", "G": "지", "H": "에이치|에이취", "I": "아이",
    "J": "제이", "K": "케이", "L": "엘", "M": "엠", "N": "엔", "O": "오", "P": "피", "Q": "큐", "R": "알|아르", "S": "에스",
    "T": "티", "U": "유", "V": "브이", "W": "더블유|더블류", "X": "엑스", "Y": "와이", "Z": "제트|지",
}
_LETTER_NAME_PATTERN = re.compile("|".join(_LETTER_NAMES.values()))
# 읽기가 이보다 짧으면 정상 낱말일 수 있어 고치지 않는다 (EU -> 이유, ID -> 아이디, IT -> 아이티)
_MIN_READING_LENGTH = 4


# ============================================================
# 링크
# ============================================================

def find_links(text: str) -> list:
    """글에 있는 링크 (나온 순서대로, 같은 링크는 한 번만)"""
    return list(dict.fromkeys(match.group(0).rstrip(_LINK_END_CHARS) for match in _LINK_PATTERN.finditer(text)))


def find_missing_links(value, source) -> list:
    """
    원문의 링크 중 번역에 그대로 있지 않은 것. 모두 있으면 [].
    잘린 링크를 이어 쓴 것(…/knowledg -> …/knowledge)과 마크다운 링크는 원문의 링크가 들어 있으므로 있는 것으로 본다.
    """
    if not isinstance(value, str) or not isinstance(source, str):
        return []
    return [link for link in find_links(source) if link not in value]


def _split_tail(text: str, is_tail_line) -> tuple:
    """끝에 이어진 is_tail_line 줄들을 나눈다. :return: (본문, 끝 줄들). 끝 줄들은 앞의 줄바꿈부터 시작한다"""
    text = text.rstrip()
    lines = text.split("\n")
    count = len(lines)
    while count > 0 and is_tail_line(lines[count - 1]):
        count -= 1
    body = "\n".join(lines[:count])
    return body, text[len(body):]


def is_link_only(text) -> bool:
    """링크와 기호(…)뿐인지 (빈 글도 그렇다고 본다)"""
    return isinstance(text, str) and not any(ch.isalnum() for ch in _LINK_PATTERN.sub("", text))


def _count_lines(text: str) -> int:
    return sum(1 for line in text.split("\n") if line.strip())


def restore_tail_links(value, source) -> tuple:
    """
    원문의 끝 줄들이 링크·"…" 뿐인데 번역에서 그 링크가 빠지거나 바뀌었으면 끝 줄들을 원문 그대로 되살립니다.
    번역의 끝에서 링크 줄과 한글로 읽어 적은 링크 줄("/" 수가 원문의 링크와 같은 것)을 뺀 나머지 줄 수가 원문의 본문 줄 수와 같을 때만
    한다. 줄 수가 다르면 번역이 중간에 끊겼거나 자리를 알 수 없고, 본문 안에 바뀐 링크가 있으면 되살려도 그것이 남으므로 고치지 않는다.
    :return: (고친 값, 고친 내역 [{"before", "after"}]). 고칠 것이 없으면 (value, [])
    """
    missing = find_missing_links(value, source)
    if not missing or not value.strip():
        return value, []
    source_body, source_tail = _split_tail(source, is_link_only)
    tail_links = find_links(source_tail)
    if not any(link in tail_links for link in missing):
        return value, []
    slash_counts = {link.count("/") for link in tail_links}

    def is_read_link(word: str) -> bool:
        return bool(_READ_LINK_PATTERN.fullmatch(word)) and word.count("/") in slash_counts

    body, tail = _split_tail(value, lambda line: is_link_only(line) or is_read_link(line.strip()))
    if (_count_lines(body) != _count_lines(source_body) or any(map(is_read_link, body.split()))
            or not set(find_links(body)) <= set(find_links(source))):
        return value, []
    body = body.rstrip()
    # 고친 내역에는 본문의 마지막 줄과 끝 줄들만 남긴다
    last_line = body.rpartition("\n")[2]
    return body + source_tail, [{"before": last_line + tail, "after": last_line + source_tail}]


# ============================================================
# 영문 약어
# ============================================================

def fix_acronyms(value, source) -> tuple:
    """
    원문의 영문 약어를 한 글자씩 읽어 한글로 적은 것을 원문 표기로 고칩니다. (에이아이가 -> AI가, 에스케이하이닉스 -> SK하이닉스)
    읽기 전체가 정확히 맞고 네 글자 이상이며, 낱말의 처음이고, 뒤에 조사가 오거나 아무것도 붙지 않을 때만 고친다. 그 밖의 한글이
    붙은 것은 원문에서도 약어 바로 뒤에 일본어 낱말이 붙어 있을 때만 고친다(SKハイニックス). 읽는 소리가 같으므로 조사는 그대로 맞는다.
    값에 그 약어가 영문으로도 있으면 읽는 법을 함께 적은 것(에이엠디(AMD))일 수 있으므로 고치지 않는다.
    :return: (고친 값, 고친 내역 [{"before", "after"}]). 고칠 것이 없으면 (value, [])
    """
    if not isinstance(value, str) or not isinstance(source, str):
        return value, []
    source = _ACCOUNT_PATTERN.sub(" ", _LINK_PATTERN.sub(" ", unicodedata.normalize("NFKC", source)))
    edits = []
    for acronym in sorted(set(_ACRONYM_PATTERN.findall(source)), key=lambda word: (-len(word), word)):
        if acronym in value:
            continue
        joined = re.search(rf"(?<![A-Za-z0-9]){acronym}[\u30a1-\u30fa\u4e00-\u9fff]", source)      # 가타카나·한자 (조사는 히라가나)
        reading = "".join(f"(?:{_LETTER_NAMES[letter]})" for letter in acronym)
        for match in re.finditer(rf"(?<![가-힣A-Za-z0-9@./]){reading}", value):
            following = _HANGUL_RUN_PATTERN.match(value, match.end()).group(0)
            # 뒤에 글자 이름이 이어지면 더 긴 약어일 수 있다 (SA 의 "에스에이" 와 SH 의 "에스에이치")
            ends = (tweet_term_fix._WORD_ENDING_PATTERN.fullmatch(following)
                    or (joined and not following.startswith(("치", "취")) and not _LETTER_NAME_PATTERN.match(following)))
            if (len(match.group(0)) >= _MIN_READING_LENGTH and ends
                    and not any(match.start() < edit.end and edit.start < match.end() for edit in edits)):
                edits.append(tweet_term_fix._Edit(*match.span(), acronym, ()))
    if not edits:
        return value, []
    edits.sort(key=lambda edit: edit.start)
    return tweet_term_fix._apply(value, edits), tweet_term_fix._describe(value, edits)
