"""
일본어가 섞여 깨진 번역·요약 값을 용어 목록으로 고치는 함수 모음 (tweet_summary_backfill 의 summarize·resummarize 가 쓴다)

Gemini 가 일본어 글을 한국어로 옮길 때 용어의 일부가 일본어로 남는다. (예: "라피ダス", "세라ミック", "에レクト로닉스")
같은 용어는 다시 요청해도 같은 자리에서 또 깨지므로, 용어 목록(tweet_terms_ja_ko.json)으로 고칠 수 있는 것은 여기서 고친다.
글자만 다루는 순수 함수이며 GCS·Gemini 등 외부에 접속하지 않는다.

고치는 것 (fix_text). 원칙은 "확실하지 않으면 바꾸지 않는다" 이다. 고치지 못한 값은 대개 품질 검사에 걸려 다시 요청되지만,
잘못 고친 값은 한글만 남아 검사를 통과하고 그대로 저장되기 때문이다.
  - 깨진 낱말  : "한국어 표기의 앞부분 + 일본어 표기의 일부 + 한국어 표기의 뒷부분" 으로 앞뒤 조각이 모두 맞는 것
  - 남은 용어  : 괄호·인용 밖에 일본어 표기가 통째로 남은 것 (키옥시아 대신 キオクシア)
  - 깨진 모양  : 원문에 없는 글자(중국어 간체 등)로 깨진 것은 목록에 적은 모양과 정확히 같을 때만 (반导体 -> 반도체)
  - 표기 통일  : 용어에 unify 를 적은 것만 (라피다스·라피두스 -> 라피더스)
깨진 낱말은 옆의 한글을 가장 적게 쓰는 용어로 고친다. 옆 낱말은 삼키거나 지우지 않는다. (半導体 장비 -> 반도체 장비)
깨진 모양 외에는 원문에 그 용어(ja 또는 en)가 있을 때만 한다. 고친 뒤 같은 말이 겹치면(브로드컴(브로드컴)) 하나로 줄이고,
바꾼 낱말 바로 뒤의 조사를 받침에 맞춘다.

용어 목록 파일의 형식 (UTF-8 JSON)
  {"terms": [{"ja": ["データセンター", ...],    일본어 표기 (같은 뜻의 표기 여러 개)
              "ko": "데이터센터",               한국어 표준 표기 (고친 결과)
              "variants": ["데이터 센터", ...],  (선택) 깨진 조각을 맞출 때만 쓰는 다른 한국어 표기. 띄어쓰기 차이는 적지 않아도 된다
              "en": ["Rapidus"],                (선택) 원문의 영문 표기. 원문에 ja 대신 이것만 있어도 용어가 있는 것으로 본다
              "unify": ["라피다스"]}, ...],      (선택) 깨지지 않았어도 표준 표기로 바꿀 한국어 표기
   "broken_shapes": [{"broken": "반导体", "ko": "반도체"}, ...]}
"""
import os
import re
import json
import functools
import unicodedata
from dataclasses import dataclass

TERMS_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "tweet_terms_ja_ko.json")

# 가나(히라가나·가타카나·장음 부호·가타카나 음성 확장·반각), 일본어 반복 부호 등(々〆〇), 한자. 가운뎃점(・)은 넣지 않는다
_JA_CHARS = (r"\u3041-\u3096\u309d-\u309f\u30a1-\u30fa\u30fc-\u30ff\u31f0-\u31ff\uff66-\uff9f"
             r"\u3005-\u3007\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff")
_JA_PATTERN = re.compile(f"[{_JA_CHARS}]")
# 이어진 일본어 구간. 일본어 글자 사이의 가운뎃점은 이름의 일부로 본다 (レゾナック・ホールディングス)
_JA_RUN_PATTERN = re.compile(f"[{_JA_CHARS}]+(?:[・･·][{_JA_CHARS}]+)*")
_HANGUL_PATTERN = re.compile(r"[\uac00-\ud7a3]")
_HANGUL_RUN_PATTERN = re.compile(r"[\uac00-\ud7a3]+")

# 고치지 않는 구간: 링크, @계정. #태그 안은 깨진 낱말만 고친다 (통째로 남은 원문 태그는 그대로 둔다)
_LINK_PATTERN = re.compile(r"https?://\S+|@\w+")
_TAG_PATTERN = re.compile(r"#\w+")
# 인용으로 보는 구간 (tweet_summary_backfill 의 인용 규칙과 같은 기호. 괄호는 _paren_spans 가 따로 본다)
QUOTED_PATTERN = re.compile(
    r"\[[^\[\]\n]*\]|「[^「」]*」|『[^『』]*』|【[^【】]*】|〈[^〈〉]*〉|《[^《》]*》"
    r"|“[^“”]*”|‘[^‘’]*’|(?<![0-9A-Za-z])'[^'\n]*'|\"[^\"\n]*\"")

# 낱말 안에서 건너뛰고 맞추는 구분 문자 (띄어쓰기 차이, "레조낙・ホールディングス")
_SEPARATORS = " ・･·"
# 한국어 표기에서 맞춘 조각의 비율과 일본어 표기에서 남은 조각의 위치 비율이 이보다 어긋나면 다른 낱말로 본다.
# 2026-11 의 실제 깨진 값에서 가장 크게 어긋난 것은 0.27 (세라ミック: 2/3 과 2/5)
_POSITION_TOLERANCE = 0.35

# 받침이 있을 때와 없을 때의 조사. 바꾼 낱말 뒤의 한글이 이 중 하나와 정확히 같을 때만 조사로 본다
_JOSA_PAIRS = (("과", "와"), ("이", "가"), ("을", "를"), ("은", "는"), ("으로", "로"),
               ("과의", "와의"), ("과는", "와는"), ("과도", "와도"),
               ("으로의", "로의"), ("으로는", "로는"), ("으로도", "로도"), ("으로부터", "로부터"),
               ("으로서", "로서"), ("으로써", "로써"))
_JOSA = {josa: pair for pair in _JOSA_PAIRS for josa in pair}
# 용어 바로 뒤에 붙을 수 있는 말: 용·들·하는 같은 말과 조사. 뒤의 한글이 이것과 정확히 맞으면 그 앞에서 용어가 끝난 것으로 본다.
# 그 밖의 한글은 용어의 남은 조각일 수 있다 (半導体조 장비, 日立타치제작소). 저장된 번역에서 용어 뒤에 실제로 붙은 말로 정했다
_WORD_ENDING_PATTERN = re.compile(
    "(?:용|들|형|급|제|화|별|당|끼리|업계|업체|기업|시장|산업|미터|하는|하고|하여|되는|되고)?(?:" + "|".join(sorted(
        {*_JOSA, "의", "에", "에서", "에게", "에는", "에도", "에의", "에서는", "에서도", "에서의", "도", "만", "만의", "까지", "부터",
         "보다", "이나", "나", "이라는", "라는", "이라고", "라고", "이며", "며", "이고", "이다", "다", "인", "입니다", "이었다", "였다",
         "뿐만", "조차", "로서는", "으로서는", "로서의", "으로서의"}, key=len, reverse=True)) + ")?")

# 고친 내역(before·after)에 남기는 앞뒤 글자 수의 한도
_REPORT_CONTEXT = 15


@dataclass(frozen=True)
class Term:
    """용어 1개 (용어 목록 파일의 terms 항목)"""
    ja: tuple                 # 일본어 표기 (NFKC)
    ko: str                   # 한국어 표준 표기
    variants: tuple = ()      # 깨진 조각을 맞출 때 쓰는 다른 한국어 표기
    en: tuple = ()            # 원문의 영문 표기 (ja 대신 이것만 있어도 원문에 용어가 있는 것으로 본다)
    unify: tuple = ()         # 표준 표기로 바꿀 한국어 표기

    @property
    def forms(self) -> tuple:
        """조각을 맞춰 볼 한국어 표기 전부 (표준 표기가 먼저)"""
        return (self.ko, *self.variants, *self.unify)


@dataclass(frozen=True)
class TermList:
    terms: tuple
    broken_shapes: tuple = ()   # ((깨진 모양, 한국어 표기), ...). 긴 모양이 먼저


@dataclass
class _Edit:
    """값의 [start, end) 를 new 로 바꾸는 수정"""
    start: int
    end: int
    new: str
    forms: tuple              # 같은 말로 볼 한국어 표기 (겹침을 줄일 때 쓴다)


# ============================================================
# 용어 목록 읽기
# ============================================================

def _string_list(item: dict, key: str, where: str, required: bool = False) -> tuple:
    values = item.get(key, [])
    if not isinstance(values, list) or not all(isinstance(value, str) and value.strip() for value in values):
        raise ValueError(f"{where}의 {key} 는 빈 값이 없는 문자열 목록이어야 합니다")
    if required and not values:
        raise ValueError(f"{where}에 {key} 가 없습니다")
    return tuple(values)


def _korean_value(item: dict, key: str, where: str) -> str:
    value = item.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{where}에 {key} 가 없습니다")
    if _JA_PATTERN.search(value):
        raise ValueError(f"{where}의 {key} 에 가나나 한자가 있습니다: {value}")
    return value


def parse_terms(obj) -> TermList:
    """
    용어 목록(JSON 에서 읽은 값)을 확인해 TermList 로 만듭니다.
    :raise ValueError: 형식 오류, 일본어 표기에 가나·한자가 없음, 한국어 표기에 가나·한자가 있음, 같은 일본어 표기·깨진 모양의 중복
    """
    if not isinstance(obj, dict) or not isinstance(obj.get("terms"), list) or not obj["terms"]:
        raise ValueError('용어 목록은 {"terms": [...]} 형식이어야 합니다')
    terms, seen = [], {}
    for item_no, item in enumerate(obj["terms"], start=1):
        where = f"terms {item_no}번째 항목"
        if not isinstance(item, dict):
            raise ValueError(f"{where}이 객체가 아닙니다")
        ko = _korean_value(item, "ko", where)
        ja = tuple(_normalize_ja(value) for value in _string_list(item, "ja", where, required=True))
        for value in ja:
            if not _JA_PATTERN.search(value):
                raise ValueError(f"{where}의 ja 에 가나나 한자가 없습니다: {value}")
            if value in seen:
                raise ValueError(f"{where}의 ja 가 {seen[value]}번째 항목과 겹칩니다: {value}")
            seen[value] = item_no
        variants, unify = _string_list(item, "variants", where), _string_list(item, "unify", where)
        for value in (*variants, *unify):
            if _JA_PATTERN.search(value) or value == ko:
                raise ValueError(f"{where}의 variants·unify 는 ko 와 다른 한국어 표기여야 합니다: {value}")
        terms.append(Term(ja=ja, ko=ko, variants=variants, en=_string_list(item, "en", where), unify=unify))

    shapes, shape_items = {}, obj.get("broken_shapes", [])
    if not isinstance(shape_items, list):
        raise ValueError("broken_shapes 는 목록이어야 합니다")
    for item_no, item in enumerate(shape_items, start=1):
        where = f"broken_shapes {item_no}번째 항목"
        if not isinstance(item, dict) or not isinstance(item.get("broken"), str):
            raise ValueError(f"{where}에 broken 이 없습니다")
        broken = item["broken"]
        # 한글과 다른 글자가 섞인 모양만 받는다 (원문에 있을 수 있는 낱말을 통째로 적어 잘못 바꾸지 않도록)
        if not _HANGUL_PATTERN.search(broken) or all(ch.isascii() or _HANGUL_PATTERN.match(ch) for ch in broken):
            raise ValueError(f"{where}의 broken 은 한글과 다른 문자가 섞인 모양이어야 합니다: {broken}")
        if broken in shapes:
            raise ValueError(f"{where}의 broken 이 겹칩니다: {broken}")
        shapes[broken] = _korean_value(item, "ko", where)
    return TermList(terms=tuple(terms),
                    broken_shapes=tuple(sorted(shapes.items(), key=lambda pair: -len(pair[0]))))


@functools.lru_cache(maxsize=None)
def load_terms(path: str = TERMS_FILE) -> TermList:
    """
    용어 목록 파일을 읽습니다. 같은 경로는 한 번만 읽습니다.
    :raise OSError: 파일을 읽지 못함
    :raise ValueError: JSON·UTF-8 형식 오류, parse_terms 의 형식 오류
    """
    with open(path, "r", encoding="utf-8") as f:
        return parse_terms(json.load(f))


# ============================================================
# 고칠 곳 찾기
# ============================================================

def _normalize_ja(text: str) -> str:
    """일본어 표기를 비교하기 위한 정규화 (반각 가타카나·전각 로마자는 NFKC, 가운뎃점은 ・ 로)"""
    return re.sub("[･·]", "・", unicodedata.normalize("NFKC", text))


def _compact(text: str) -> str:
    """구분 문자(띄어쓰기·가운뎃점)를 뺀 글자"""
    return "".join(ch for ch in text if ch not in _SEPARATORS)


def _is_hangul(ch: str) -> bool:
    return bool(_HANGUL_PATTERN.match(ch))


def _is_ascii_word(ch: str) -> bool:
    return ch.isascii() and ch.isalnum()


def _same_word(left: str, right: str) -> bool:
    """맞닿은 두 글자가 한 낱말로 이어지는지 (한글끼리, 로마자·숫자끼리, 어느 쪽이든 일본어)"""
    return ((_is_hangul(left) and _is_hangul(right)) or (_is_ascii_word(left) and _is_ascii_word(right))
            or bool(_JA_PATTERN.match(left)) or bool(_JA_PATTERN.match(right)))


def _match_before(value: str, start: int, form: str) -> list:
    """
    value 의 start 바로 앞이 한국어 표기(form)의 앞부분으로 끝나는 경우를 모두 찾습니다. 낱말의 처음부터 맞아야 한다.
    띄어 쓴 한 글자는 다른 낱말(이, 세)일 수 있어 조각으로 보지 않는다.
    :return: [(시작 위치, 맞은 글자 수)]
    """
    matches = []
    separated = start > 0 and value[start - 1] in _SEPARATORS
    for size in range(2 if separated else 1, len(form) + 1):
        index = start
        for ch in reversed(form[:size]):
            if index > 0 and value[index - 1] in _SEPARATORS:
                index -= 1
            if index == 0 or value[index - 1] != ch:
                break
            index -= 1
        else:
            if index == 0 or not _same_word(value[index - 1], value[index]):
                matches.append((index, size))
    return matches


def _ends_word(form: str, value: str, index: int) -> bool:
    """한국어 표기(form)를 value[index] 앞에 놓으면 거기서 낱말이 끝나는지 (다른 글자가 이어지지 않거나 접미사·조사만 이어짐)"""
    if index == len(value) or not _same_word(form[-1], value[index]):
        return True
    match = _HANGUL_RUN_PATTERN.match(value, index)
    following = match.group(0) if match else ""
    if not _WORD_ENDING_PATTERN.fullmatch(following) or not following:
        return False
    # 표기의 끝 글자가 또 나오면 조사가 아니라 남은 조각일 수 있다 (インド도, 닛経이). 받침에 맞는 조사일 때만 조사로 본다 (安川와)
    return following[0] != form[-1] or (following in _JOSA and _josa_for(form, following) == following)


def _match_after(value: str, end: int, form: str) -> list:
    """
    value 의 end 바로 뒤가 한국어 표기(form)의 뒷부분으로 시작하는 경우를 모두 찾습니다. 거기서 낱말이 끝나야 하고,
    띄어 쓴 한 글자는 조각으로 보지 않는다. 다음 낱말의 앞 글자를 용어의 끝으로 삼키지 않기 위해서다. (センサ 서비스)
    :return: [(끝 위치, 맞은 글자 수)]
    """
    matches = []
    separated = end < len(value) and value[end] in _SEPARATORS
    for size in range(2 if separated else 1, len(form) + 1):
        index = end
        for ch in form[-size:]:
            if index < len(value) and value[index] in _SEPARATORS:
                index += 1
            if index == len(value) or value[index] != ch:
                break
            index += 1
        else:
            if _ends_word(form, value, index):
                matches.append((index, size))
    return matches


def _match_term(value: str, start: int, end: int, term: Term) -> list:
    """
    value[start:end](이어진 일본어 구간)를 이 용어의 남은 조각으로 볼 수 있는 경우를 모두 찾습니다.
    남은 조각이 일본어 표기의 처음부터이면 앞에 한국어 조각이 없어야 하고, 처음이 아니면 있어야 한다. 끝도 같다.
    거기서 낱말이 끝나는 경우가 있으면 그것만 쓴다. (メモリ리: メモリ + 리 가 아니라 メモリー 의 끝이 "리"로 남은 것)
    :return: [(시작, 끝)]
    """
    fragment = _normalize_ja(value[start:end])
    # 장음 부호만으로는 어느 용어의 조각인지 알 수 없으므로 앞의 한국어 표기가 온전할 때만 본다 (서버ー)
    only_mark = not fragment.strip("ー")
    candidates = []
    for ja in term.ja:
        position = ja.find(fragment)
        while position != -1:
            head, tail = position / len(ja), (position + len(fragment)) / len(ja)
            for form in map(_compact, term.forms):
                if position == 0:
                    # 앞에 한글이 붙어 있으면 다른 낱말의 일부일 수 있다
                    joined = start > 0 and _is_hangul(value[start - 1])
                    befores = [] if joined else [(start, 0)]
                else:
                    befores = [m for m in _match_before(value, start, form)
                               if abs(m[1] / len(form) - head) <= _POSITION_TOLERANCE
                               and (m[1] == len(form) or not only_mark)]
                if position + len(fragment) == len(ja):
                    afters = [(end, 0)]
                else:
                    afters = [m for m in _match_after(value, end, form)
                              if abs(1 - m[1] / len(form) - tail) <= _POSITION_TOLERANCE]
                for before, before_size in befores:
                    for after, after_size in afters:
                        if before_size + after_size <= len(form):
                            candidates.append((before, after))
            position = ja.find(fragment, position + 1)
    return [span for span in candidates if _ends_word(term.ko, value, span[1])] or candidates


def _paren_spans(value: str) -> list:
    """괄호 () （） 안의 구간 목록 [(여는 괄호 다음, 닫는 괄호)]. 같은 줄 안에서만 짝을 맞춘다"""
    spans, stack = [], []
    for index, ch in enumerate(value):
        if ch == "\n":
            stack = []
        elif ch in "(（":
            stack.append(index)
        elif ch in ")）" and stack:
            spans.append((stack.pop() + 1, index))
    return spans


def _is_line_start(value: str, index: int) -> bool:
    return not value[value.rfind("\n", 0, index) + 1:index].strip()


def _original_text_spans(value: str) -> list:
    """
    원문 표기의 병기·인용으로 보고 통째로 남은 용어를 그대로 두는 구간: 괄호 안, 한글이 없는 인용.
    한글이 있는 인용은 번역한 글이고, 줄 처음의 머리글(【…】, […])은 인용이 아니므로 넣지 않는다.
    """
    spans = _paren_spans(value)
    for match in QUOTED_PATTERN.finditer(value):
        if _HANGUL_PATTERN.search(match.group(0)):
            continue
        if value[match.start()] in "【[" and _is_line_start(value, match.start()):
            continue
        spans.append(match.span())
    return spans


def _overlaps(start: int, end: int, spans) -> bool:
    return any(start < span_end and span_start < end for span_start, span_end in spans)


def _choose(value: str, candidates: list):
    """
    한 일본어 구간의 후보 [(시작, 끝, 용어)] 중 쓸 것을 고릅니다.
    옆의 한글을 가장 적게 쓰는 후보를 고르고, 그런 후보가 서로 다른 용어면(도쿄大学: 도쿄대, 도쿄과학대) 고르지 않는다.
    더 넓은 후보는 고친 글이 띄어쓰기만 다를 때 표준 띄어쓰기를 따르려고 쓴다. (에ッジAI -> 엣지 AI, 半導体 장비 는 반도체 제조 장비 가 아니다)
    고른 자리에서 낱말이 끝나지 않으면 뒤의 한글이 용어의 남은 조각일 수 있으므로 고르지 않는다. (半導体조 장비)
    :return: (시작, 끝, 용어). 고를 수 없으면 None
    """
    width = min((right - left for left, right, _ in candidates), default=0)
    narrowest = [candidate for candidate in candidates if candidate[1] - candidate[0] == width]
    if len({(left, right, term.ko) for left, right, term in narrowest}) != 1:
        return None
    left, right, term = narrowest[0]
    same = [other for other in candidates if other[0] <= left and right <= other[1]
            and _compact(value[other[0]:left] + term.ko + value[right:other[1]]) == _compact(other[2].ko)]
    chosen = max(same, key=lambda other: other[1] - other[0], default=narrowest[0])
    return chosen if _ends_word(chosen[2].ko, value, chosen[1]) else None


def _find_edits(value: str, source: str, term_list: TermList) -> list:
    """고칠 곳을 모두 찾습니다. 서로 겹치지 않으며 앞에서부터 차례로 돌려준다"""
    links = [match.span() for match in _LINK_PATTERN.finditer(value)]
    edits = []

    def add(start, end, new, forms):
        if not _overlaps(start, end, links) and not _overlaps(start, end, [(e.start, e.end) for e in edits]):
            edits.append(_Edit(start, end, new, forms))

    source_ja = _normalize_ja(source)
    source_lower = source_ja.lower()
    in_source = [term for term in term_list.terms
                 if any(ja in source_ja for ja in term.ja) or any(en.lower() in source_lower for en in term.en)]
    for term in in_source:
        for word in term.unify:
            for match in re.finditer(re.escape(word), value):
                if match.start() == 0 or not _is_hangul(value[match.start() - 1]):      # 다른 낱말의 일부 (올라피다지만)
                    add(match.start(), match.end(), term.ko, term.forms)

    tags = [match.span() for match in _TAG_PATTERN.finditer(value)]
    originals = _original_text_spans(value)
    for run in _JA_RUN_PATTERN.finditer(value):
        start, end = run.span()
        chosen = _choose(value, [(*span, term) for term in in_source for span in _match_term(value, start, end, term)])
        if chosen is None:
            continue
        left, right, term = chosen
        # 한글 조각이 없으면 통째로 남은 용어다. 병기·인용·태그 안의 원문 표기는 정상이므로 두고, 깨진 낱말만 고친다
        if _HANGUL_PATTERN.search(value[left:right]) or not _overlaps(start, end, originals + tags):
            add(left, right, term.ko, term.forms)

    # 용어로 고치지 못한 곳만 본다 (반도体材料 는 半導体材料 로 고칠 수 있다)
    for broken, ko in term_list.broken_shapes:
        for match in re.finditer(re.escape(broken), value):
            add(match.start(), match.end(), ko, (ko,))
    return sorted(edits, key=lambda edit: edit.start)


# ============================================================
# 겹침 줄이기, 조사 맞추기
# ============================================================

_PAREN_AFTER_PATTERN = re.compile(r" ?[(（]([^()（）\n]*)[)）]")


def _apply(value: str, edits: list, start: int = 0, end: int = None) -> str:
    """value[start:end] 에 그 안의 수정을 적용한 글자"""
    end = len(value) if end is None else end
    parts, position = [], start
    for edit in edits:
        if start <= edit.start and edit.end <= end:
            parts += [value[position:edit.start], edit.new]
            position = edit.end
    return "".join(parts) + value[position:end]


def _ends_with_word(value: str, end: int, forms: tuple):
    """value[:end] 가 forms 중 하나로 끝나면 그 시작 위치, 아니면 None. 낱말의 처음부터 맞아야 한다"""
    for form in forms:
        start = end - len(form)
        if start >= 0 and value[start:end] == form and (start == 0 or not _same_word(value[start - 1], form[0])):
            return start
    return None


def _merge_repeated(value: str, edits: list) -> list:
    """
    고친 결과가 "브로드컴(브로드컴)" 처럼 괄호 안팎이 같은 말이 되면 하나로 줄이도록 수정의 범위를 넓힙니다. 고친 낱말이 낀 것만 줄인다.
    띄어 쓴 같은 말은 겹친 것인지 확실하지 않으므로 지우지 않는다. (ダイヤモンド 다이아몬드 파운드리)
    """
    merged, index = [], 0
    while index < len(edits):
        edit = edits[index]
        index += 1
        same = {_compact(form) for form in edit.forms}
        # 앞의 같은 말: "브로드컴([브로드コム])"
        limit = merged[-1].end if merged else 0
        if edit.start > limit and value[edit.start - 1] in "(（" and value[edit.end:edit.end + 1] in (")", "）"):
            opening = edit.start - 1
            word_end = opening - 1 if opening > 0 and value[opening - 1] == " " else opening
            start = _ends_with_word(value, word_end, edit.forms)
            if start is not None and start >= limit:
                edit.start, edit.end = start, edit.end + 1
        # 뒤의 같은 말: "[브로드コム](브로드컴)", "[브ロードコム](브로드コム)"
        match = _PAREN_AFTER_PATTERN.match(value, edit.end)
        if match and _compact(_apply(value, edits[index:], *match.span(1))) in same:
            edit.end = match.end()
            while index < len(edits) and edits[index].start < edit.end:
                index += 1
        merged.append(edit)
    return merged


def _josa_for(word: str, josa: str) -> str:
    """word 뒤에 올 조사. word 가 한글로 끝나지 않으면 읽는 소리를 알 수 없으므로 그대로 둔다"""
    if not word or not _is_hangul(word[-1]):
        return josa
    with_final, without_final = _JOSA[josa]
    final = (ord(word[-1]) - 0xAC00) % 28
    if with_final.startswith("으로"):
        return without_final if final in (0, 8) else with_final      # 8: ㄹ 받침 (퓨리티로, 칩렛으로, 모델로)
    return with_final if final else without_final


def _fix_josa(value: str, edits: list):
    """바꾼 낱말 바로 뒤의 조사를 받침에 맞게 고칩니다. 뒤의 한글이 조사 하나와 정확히 같지 않으면 그대로 둔다"""
    for index, edit in enumerate(edits):
        match = _HANGUL_RUN_PATTERN.match(value, edit.end)
        if not match or match.group(0) not in _JOSA:
            continue
        if index + 1 < len(edits) and edits[index + 1].start < match.end():
            continue
        # 조사 바로 뒤에 일본어가 붙어 있으면 조사가 아니라 다른 깨진 낱말의 일부일 수 있다
        if match.end() < len(value) and _JA_PATTERN.match(value[match.end()]):
            continue
        josa = _josa_for(edit.new, match.group(0))
        if josa != match.group(0):
            edit.new += josa
            edit.end = match.end()


def _describe(value: str, edits: list) -> list:
    """고친 내역 [{"before", "after"}]. 본문 전체가 아니라 고친 낱말과 붙어 있는 글자만 남긴다"""
    windows = []
    for edit in edits:
        start, end = edit.start, edit.end
        while start > 0 and not value[start - 1].isspace() and edit.start - start < _REPORT_CONTEXT:
            start -= 1
        while end < len(value) and not value[end].isspace() and end - edit.end < _REPORT_CONTEXT:
            end += 1
        if windows and start < windows[-1][1]:
            windows[-1][1] = max(end, windows[-1][1])
        else:
            windows.append([start, end])
    # 창의 경계가 다른 수정의 중간에 걸리면 그 수정까지 넓힌다
    for window in windows:
        for edit in edits:
            if edit.start < window[1] and window[0] < edit.end:
                window[0], window[1] = min(window[0], edit.start), max(window[1], edit.end)
    return [{"before": value[start:end], "after": _apply(value, edits, start, end)} for start, end in windows]


def fix_text(value, source, term_list: TermList) -> tuple:
    """
    번역·요약 값에서 일본어가 섞여 깨진 용어를 고칩니다. 규칙은 이 파일 맨 위의 설명과 같다.
    :param value: 번역·제목·요약 값
    :param source: 원문 (용어가 원문에 있는지 확인한다)
    :return: (고친 값, 고친 내역 [{"before", "after"}]). 고칠 것이 없으면 (value, [])
    """
    if not isinstance(value, str) or not value or not isinstance(source, str):
        return value, []
    edits = _merge_repeated(value, _find_edits(value, source, term_list))
    if not edits:
        return value, []
    _fix_josa(value, edits)
    return _apply(value, edits), _describe(value, edits)
