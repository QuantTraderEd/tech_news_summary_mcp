"""
번역·제목·요약의 금액 가운데 영어 원문의 금액과 자릿수만 어긋난 것을 찾는 함수 모음

영어는 1,000 배마다(million·billion) 단위가 바뀌고 한국어는 10,000 배마다(만·억·조) 바뀌어, Gemini 가 billion 을 "억" 으로 옮기면
금액이 1/10 이 된다($400 Billion -> 400억 달러). 글자만 다루는 순수 함수이며 GCS·Gemini 등 외부에 접속하지 않는다. 원문이 일본어인지는
부르는 쪽이 가려낸다(일본어 원문의 금액은 tweet_amount_check 가 본다).

  find_wrong_amounts  : 같은 통화의 원문 금액과 자릿수만 어긋난 금액을 찾는다 (미국달러·대만달러·엔·원)
  amount_guide        : 다시 요청할 때 알려 줄 원문 금액의 한국어 표기 ($400 Billion = 4,000억 달러)

원칙은 tweet_amount_check 와 같이 "확실하지 않으면 걸지 않는다" 이다. 읽을 수 없는 표기는 틀렸다고 보지 않는다. 원문의 금액은 셋으로 나눈다.
  - 확실한 값: 걸 근거가 된다 ($400 Billion, $4–11B 의 40억과 110억)
  - 느슨한 값: 번역의 금액이 맞다고 볼 근거로만 쓴다 (통화 없는 22.6 billion, $4–11B 의 앞 수를 단위 없이 읽은 4,
    won 이 동사일 수 있는 2026 won)
  - 읽지 못한 표기: 그 통화의 금액은 걸지 않는다 (about a dollar, billions of won). 숫자 뒤의 한글·한자 단위(3억)는 네 통화 모두 걸지 않는다

잡지 않는 것: 숫자가 바뀐 값($909.1M -> 9억 9,100만 달러), 통화가 바뀐 값(NT$10 billion -> 100억 달러), 원문에 없는 환산값(약 1,200억 원),
줄여 쓰면서 자릿수까지 틀린 값($63.6B -> 63억 달러), 번역에서 빠진 금액.
"""
import re
from bisect import bisect_left, bisect_right
from fractions import Fraction
from functools import lru_cache
from itertools import chain
from typing import NamedTuple

from src.services import tweet_amount_check

WRONG_DIGITS = "자릿수가 다른 금액"      # 걸린 곳 설명의 끝. 운영 로그에서 이 문구로 찾는다
_SHIFTS = (1, -1, 2, -2)                # 원문 금액의 10^k 배인 번역 금액을 건다. 앞의 것부터 찾는다
_MIN_AMOUNT = 1000                      # 걸 근거로 쓰고 안내에 넣는 원문 금액의 최솟값. 통화와 무관하게 수로 본다
_GUIDE_LIMIT = 20                       # 금액 안내에 넣을 원문 표기 수
_VALUE_LIMIT = 10                       # 범위·나열 하나로 읽을 값의 수. 이보다 길게 이어지면 나눠 읽는다

_OTHER = "OTHER"        # 대상이 아닌 통화. $·¥ 로 잘못 읽지 않으려고 가려내기만 한다
_OTHER_CODES = "CNY|RMB|HKD|AUD|CAD|SGD|EUR|GBP|INR"
# 수 앞에 붙는 통화 표기. 통화를 더하려면 이 표와 _WORDS 에 넣는다 (한국어 이름은 tweet_amount_check._KO_NAMES)
_SIGNS = {
    "USD": r"US ?\$|USD ?\$?|\$",
    "TWD": r"NT ?\$|(?:NTD|TWD) ?\$?",
    "JPY": r"JP ?¥|JPY ?¥?|¥",
    "KRW": r"KRW ?₩?|₩",
    _OTHER: rf"(?-i:[A-Z]{{1,3}}\$)|HK ?\$|CN ?¥|[€£₹]|(?:{_OTHER_CODES}) ?[$¥€£₹]?",
}
# 수(와 단위) 뒤에 붙는 통화 표기. "in 2026 USD 5 billion" 의 USD 는 뒤의 수에 붙은 것이고, "won't"·"won a contract" 는 동사다
_WORDS = {
    "USD": r"(?:(?:US|U\.S\.) ?)?dollars?|USD(?! ?[\d$])",
    "TWD": r"(?:NT|(?:New )?Taiwan) ?dollars?|(?:NTD|TWD)(?! ?[\d$])",
    "JPY": r"yen|JPY(?! ?[\d¥])",
    "KRW": r"won(?!['’]| (?:an?|the|its|their|his|her|our|my)\b)|KRW(?! ?[\d₩])",
    _OTHER: rf"yuan|renminbi|euros?|pounds?|rupees?|(?:{_OTHER_CODES})(?! ?[\d$¥€£₹])",
}
_UNITS = {"trillion": 10**12, "trn": 10**12, "tn": 10**12, "t": 10**12, "billion": 10**9, "bn": 10**9, "b": 10**9,
          "million": 10**6, "mln": 10**6, "mn": 10**6, "mm": 10**6, "m": 10**6, "thousand": 10**3, "k": 10**3}

# 자릿수를 30개로 묶는다. 4,300자리를 넘는 수는 int 로 바꿀 수 없다(ValueError)
_NUMBER = r"(?:\d{1,3}(?:,\d{3}){1,9}+(?!\d)|\d{1,30}+)(?:\.\d{1,30}+)?|\.\d{1,30}+"
# 수 하나와 그 통화·단위. 범위와 나열은 되짚기가 늘지 않게 정규식으로 잇지 않고 _read_source 가 잇는다.
# 글자 단위(K·M·B·T)는 수에 바로 붙고 뒤에 글자·숫자가 이어지지 않을 때만 단위다. 띄어 쓴 것($5 B)과 드문 줄임($5 mil)은 단위로 읽지 않고
# unsure 로 적어 두었다가 느슨한 값에만 쓴다. broken 은 수를 끝까지 읽지 못했다는 표시다 ($1,5 billion)
_NUMBER_PATTERN = re.compile(
    rf"(?:(?<![A-Za-z\d])(?P<sign>{'|'.join(_SIGNS.values())}) ?|(?<![\d.$¥₩€£₹])(?<!\d,))"
    rf"(?P<number>{_NUMBER})(?:(?=[.,]?\d)(?P<broken>))?\+?"
    r"(?:[ \-‐]?(?P<word>(?:trillion|billion|million|thousand)s?|trn|tn|bn|mln|mn|mm)(?![A-Za-z\d])"
    r"|(?P<letter>[KMBT])(?![A-Za-z\d])|(?= ?(?P<unsure>[KMBT]|mil|bil|bln|tril|trln)(?![A-Za-z\d])))?\+?(?P<end>)"
    rf"(?:[ \-‐]?(?=[A-Z])(?P<after>{'|'.join(_WORDS.values())})(?![A-Za-z\d]))?", re.I)
# 두 수를 잇는 말. unsure 는 범위인지 알 수 없으므로(between $1 and $10 billion, "$5B -$2B" 의 음수) 느슨한 값에만 쓴다
_LINK_PATTERN = re.compile(r"(?P<dash>[-‐–—~〜∼−])|(?P<spaced_dash> [-‐–—~〜∼−] )|(?P<to> to ~?)|(?P<slash> ?/ ?)"
                           r"|(?P<unsure> (?:and|or) ~?| [-‐–—~〜∼−]|[-‐–—~〜∼−] )", re.I)

# 읽지 못한 표기: 숫자 없이 쓴 통화 이름, 읽고 남은 통화 기호, 숫자 뒤의 한글·한자 단위(통화와 무관)
_UNREAD_PATTERN = re.compile(
    r"(?<![A-Za-z])(?:(?P<TWD>(?:NT|(?:New )?Taiwan) ?dollars?)|(?P<USD>dollars?|bucks?|cents?)|(?P<JPY>yen)"
    r"|(?P<KRW>(?:(?:hundred|thousand|million|billion|trillion)s?(?: of)?|Korean) won))(?![A-Za-z])", re.I)
_UNREAD_SIGN_PATTERN = re.compile(r"([$¥₩]) ?\.?\d|\d[KMBT]?([$¥₩])(?![A-Za-z])", re.I)
_UNREAD_SIGNS = {"$": "USD", "¥": "JPY", "₩": "KRW"}
_HAN_UNIT_PATTERN = re.compile(r"\d ?[조억만천백십兆億亿万萬千百十]")
_YUAN_PATTERN = re.compile(r"(?<![A-Za-z])(?:yuan|renminbi|RMB|CNY)(?![A-Za-z])|CN ?¥|人民[币幣]", re.I)
_TOKEN_PATTERN = re.compile(r"\S+")


def _compile_names(currencies: dict) -> re.Pattern:
    """통화 표기 하나와 맞는 정규식. 맞은 통화는 그룹 이름(match.lastgroup)으로 안다"""
    return re.compile("|".join(f"(?P<{code}>{word})" for code, word in currencies.items()), re.I)


_SIGN_PATTERN, _WORD_PATTERN = _compile_names(_SIGNS), _compile_names(_WORDS)


class _Number(NamedTuple):
    """원문의 수 하나"""
    value: Fraction          # 단위를 곱하지 않은 수
    unit: int                # 수에 붙은 단위. 없으면 1
    amount: Fraction         # value 에 unit 을 곱한 값
    is_worded: bool          # 단위가 낱말인지. 통화가 없어도 큰 수로 본다 (22.6 billion). 길이일 수 있는 mm 는 아니다
    currency: str            # 수에 붙은 통화. 없으면 "", 대상이 아닌 통화면 _OTHER
    sign: str                # 수 앞의 통화 표기 (빈칸을 뺀 것. "$", "NT$"). 없으면 ""
    has_after: bool          # 수 뒤의 통화 표기까지 이 수의 것인지
    is_doubtful: bool        # 통화가 단위도 쉼표도 없는 수 뒤의 낱말 won 뿐인지. 동사일 수 있다 (in 2026 won more orders)


class _Original(NamedTuple):
    """원문에서 확실히 읽은 금액 표기 하나. 범위와 나열은 values 가 둘 이상이다"""
    text: str                # 원문에 쓰인 그대로
    currency: str
    values: tuple
    joiner: str              # 한국어 표기에서 값을 잇는 글자


class _Source(NamedTuple):
    """원문에서 읽은 금액"""
    originals: list          # 확실한 금액 [_Original]. 원문에 나온 순서
    loose: set               # 느슨한 값
    unread: set              # 읽지 못한 표기가 있는 통화


# ============================================================
# 원문의 금액 읽기
# ============================================================

@lru_cache(maxsize=1024)
def _parse_number(sign: str, digits: str, word: str, letter: str, after: str) -> _Number:
    """_NUMBER_PATTERN 이 나눈 표기의 값과 통화. 없는 부분은 None"""
    unit_name = (word or letter or "").lower()
    whole, _, decimals = digits.replace(",", "").partition(".")
    value = Fraction(int(whole + decimals), 10 ** len(decimals))
    unit = _UNITS[unit_name.removesuffix("s")] if unit_name else 1
    sign = (sign or "").replace(" ", "").upper()
    currency = _SIGN_PATTERN.fullmatch(sign).lastgroup if sign else ""
    after_currency = _WORD_PATTERN.fullmatch(after).lastgroup if after else ""
    # 뒤의 표기는 앞에 통화가 없거나, 같거나, $·¥ 가 어느 나라 것인지 알려 줄 때만 쓴다 ($5 billion TWD. "$5 billion won by" 는 아니다)
    has_after = bool(after) and (not sign or after_currency == currency
                                 or (sign in ("$", "¥") and after_currency in ("TWD", _OTHER)))
    is_doubtful = not sign and (after or "").lower() == "won" and not unit_name and "," not in digits
    return _Number(value, unit, value * unit, bool(word) and unit_name != "mm", after_currency if has_after else currency, sign,
                   has_after, is_doubtful)


def _is_one_notation(first: _Number, left: _Number, right: _Number, link: str) -> bool:
    """
    left 에 이어진 right 가 같은 범위·나열의 수인지 (first 는 그 표기의 첫 수). 통화와 단위를 함께 쓴 것이 확실할 때만 그렇게 본다.
    통화 표기 없이 빗금 뒤에 온 수는 "~당" 일 수 있고($3/1M tokens), 앞 수가 더 큰 범위는 단위를 함께 쓴 것이 아니다($500 to $1 million).
    단위가 있는 수 뒤의 to 는 범위가 아니라 "~만큼 올려 ~로" 일 수 있다(raised by $30 million to $875M).
    """
    if link == "unsure" or left.unit > right.unit == 1 or (link == "to" and left.unit > 1):
        return False
    if right.sign:
        # 뒤 수의 $ 는 앞 수의 통화를 따른다 (NT$150,000–$250,000)
        if right.currency != first.currency and not (first.sign and first.sign.endswith(right.sign)):
            return False
        if link == "slash" or left.unit > 1 or right.unit == 1:
            return True
    else:
        currencies = {first.currency, right.currency} - {""}
        if link == "slash" or len(currencies) != 1 or (right.unit == 1 and link != "dash"):
            return False
    return (left.amount if left.unit > 1 else left.value * right.unit) < right.amount


def _values(numbers: list, unit: int = 1) -> list:
    """수마다 단위를 곱한 값. 단위가 없는 수는 뒤에 있는 수의 단위를 함께 쓰고($4–11B), 뒤에도 없으면 unit 을 쓴다"""
    values = []
    for number in reversed(numbers):
        if number.unit > 1:
            unit = number.unit
            values.append(number.amount)
        else:
            values.append(number.value * unit if unit > 1 else number.value)
    return values[::-1]


def _read_source(source: str) -> _Source:
    text, positions = tweet_amount_check._normalize(source)
    originals, loose, unread = [], set(), set()
    rest, rest_start = [], 0                    # 금액으로 읽지 않은 글
    notations = []                              # 표기마다 [수 목록, 잇는 말, 시작 위치, 끝 위치]
    for match in _NUMBER_PATTERN.finditer(text):
        sign, digits, broken, word, letter, unsure, after = match.group(
            "sign", "number", "broken", "word", "letter", "unsure", "after")
        number = _parse_number(sign, digits, word, letter, after)
        start, end = match.start(), match.end() if number.has_after else match.start("end")
        if number.currency:
            rest.append(text[rest_start:start])
            rest_start = end
        if broken is not None:
            unread.add(number.currency)
            continue
        if unsure:
            loose.add(number.value * _UNITS[unsure[0].lower()])
        link = _LINK_PATTERN.fullmatch(text, notations[-1][3], start) if notations else None
        if link:
            numbers, kind, *_ = notations[-1]
            if (kind in (None, link.lastgroup) and len(numbers) < _VALUE_LIMIT
                    and _is_one_notation(numbers[0], numbers[-1], number, link.lastgroup)):
                numbers.append(number)
                notations[-1][1], notations[-1][3] = link.lastgroup, end
                continue
            # 이어졌지만 한 표기인지 확실하지 않은 수는 서로의 단위를 함께 쓴 값도 느슨한 값으로 둔다 (between $1 and $10 billion)
            if numbers[-1].unit == 1 < number.unit:
                loose.update(_values(numbers, number.unit))
            elif (link.lastgroup == "to" and numbers[-1].unit > 1 and not numbers[0].currency
                    and number.currency not in ("", _OTHER)):
                loose.add(numbers[-1].amount)       # 뒤 수의 통화로 쓴 것일 수 있다 (10B to 100B dollars)
            if not number.currency or number.unit == 1 < numbers[-1].unit:
                loose.update(_values([number], numbers[-1].unit))
        notations.append([[number], None, start, end])

    has_yuan = bool(_YUAN_PATTERN.search(text))
    for numbers, kind, start, end in notations:
        currency = numbers[0].currency or numbers[-1].currency
        if currency in ("", _OTHER):
            # 통화 없이 쓴 금액 (22.6 billion). 글자 단위(22K)는 금액으로 보지 않는다
            loose.update(number.amount for number in numbers if not currency and number.is_worded)
            continue
        values = _values(numbers)
        # 엔인지 위안인지 알 수 없는 ¥ 와 통화인지 동사인지 알 수 없는 won
        if (has_yuan and numbers[0].sign == "¥") or all(number.is_doubtful for number in numbers if number.currency):
            loose.update(values)
            continue
        if numbers[-1].unit > 1:
            loose.update(number.value for number in numbers if number.unit == 1)
        originals.append(_Original(source[positions[start]:positions[end - 1] + 1], currency, tuple(values),
                                   "/" if kind == "slash" else "~"))

    rest = " ".join([*rest, text[rest_start:]])
    unread.update(match.lastgroup for match in _UNREAD_PATTERN.finditer(rest))
    unread.update(_UNREAD_SIGNS[before or after] for before, after in _UNREAD_SIGN_PATTERN.findall(rest))
    if _HAN_UNIT_PATTERN.search(text):
        unread.update(_SIGNS)
    return _Source(originals, loose, unread)


# ============================================================
# 대조하기
# ============================================================

def _find_original(value: Fraction, exact: dict, known: list):
    """
    번역의 값과 맞는 값이 원문에 없고, 확실한 원문 금액의 정확히 10^k 배이면 그 원문 금액을 찾는다.
    :param exact: 같은 통화의 확실한 원문 금액 {값: _Original}
    :param known: 맞다고 볼 원문의 값 (확실한 값과 느슨한 값). 작은 것부터
    :return: 기준이 된 _Original. 걸리지 않으면 None
    """
    for shift in _SHIFTS:
        original = value / Fraction(10) ** shift
        if original >= _MIN_AMOUNT and original in exact:
            break
    else:
        return None
    # 줄여 쓴 값은 원문의 값과 10% 미만으로 다르다(_is_rounded). 값이 많은 글에서도 느려지지 않게 그 둘레만 본다
    near = known[bisect_left(known, float(value) * 0.9, key=float):bisect_right(known, float(value) * 1.12, key=float)]
    if any(value == number or tweet_amount_check._is_rounded(value, number) for number in near):
        return None
    return exact[original]


def _find_shifted(value: str, read: _Source) -> list:
    """자릿수만 어긋난 번역의 금액과 그 기준이 된 원문 금액 [(_Amount, [_Original])]"""
    # 걸 근거가 없으면 번역을 읽지 않는다. _read_korean 은 금액이 길게 이어지면 느리고 4,300자리를 넘는 수에서 예외를 낸다
    if not any(number >= _MIN_AMOUNT for original in read.originals for number in original.values):
        return []
    amounts = tweet_amount_check._read_korean(value)
    # 통화 -> {값: 그 값을 처음 쓴 원문 금액}. 읽지 못한 표기가 있는 통화는 넣지 않는다
    exact = {amount.currency: {} for amount in amounts if amount.currency not in read.unread}
    for original in read.originals:
        if original.currency in exact:
            for number in original.values:
                exact[original.currency].setdefault(number, original)
    known = {currency: sorted({*numbers, *read.loose}, key=float) for currency, numbers in exact.items() if numbers}
    shifted = []
    for amount in amounts:
        if amount.currency not in known:
            continue
        found = [_find_original(number, exact[amount.currency], known[amount.currency]) for number in amount.values]
        if any(found):
            shifted.append((amount, [original for original in found if original]))
    return shifted


def find_wrong_amounts(value: str, source: str) -> list:
    """
    번역·제목·요약의 금액(USD·TWD·JPY·KRW) 중 같은 통화의 원문 금액과 자릿수만 어긋난 것을 찾습니다. 문자열이 아니면 [].
    범위(40억~11억 달러)는 한쪽만 틀려도 걸고, 금액 하나에 설명 하나를 낸다.
    :return: 걸린 곳 설명 목록 ("'400억 달러' (400억 달러를): 원문의 $400 Billion 과 자릿수가 다른 금액"). 같은 설명은 한 번만. 없으면 []
    """
    if not isinstance(value, str) or not isinstance(source, str):
        return []
    shifted = _find_shifted(value, _read_source(source))
    tokens = [match.span() for match in _TOKEN_PATTERN.finditer(value)] if shifted else []
    starts = [start for start, _ in tokens]
    findings = {}
    for amount, originals in shifted:
        start = tokens[bisect_right(starts, amount.span[0]) - 1][0]
        end = tokens[bisect_right(starts, amount.span[1] - 1) - 1][1]
        word = value[start:end] if end - start <= 30 else value[start:start + 30] + "…"
        findings[f"'{value[slice(*amount.span)]}' ({word}): 원문의 {originals[0].text} 과 {WRONG_DIGITS}"] = None
    return list(findings)


# ============================================================
# 원문 금액의 한국어 표기
# ============================================================

def amount_guide(value: str, source: str) -> str:
    """
    재요청 때 알려 줄 원문 금액의 한국어 표기 ("$400 Billion = 4,000억 달러; $4–11B = 40억~110억 달러"). 없으면 "". 문자열이 아니면 "".
    value 에서 걸린 금액의 기준이 된 원문 표기를 먼저 적고, 이어서 나머지 확실한 표기를 원문에 나온 순서로 적는다. 1,000 미만은 넣지 않는다.
    """
    if not isinstance(value, str) or not isinstance(source, str):
        return ""
    read = _read_source(source)
    first = [original for _, found in _find_shifted(value, read) for original in found]
    pairs = {}
    for original in chain(first, (original for original in read.originals if max(original.values) >= _MIN_AMOUNT)):
        if len(pairs) == _GUIDE_LIMIT:
            break
        if original.text not in pairs:
            korean = original.joiner.join(map(tweet_amount_check._format_number, original.values))
            pairs[original.text] = f"{korean} {tweet_amount_check._KO_NAMES[original.currency]}"
    return "; ".join(f"{text} = {korean}" for text, korean in pairs.items())
