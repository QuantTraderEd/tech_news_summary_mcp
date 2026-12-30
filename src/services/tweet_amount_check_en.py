"""
번역·제목·요약의 금액 가운데 영어 원문의 금액과 자릿수만 어긋난 것을 찾는 함수 모음

영어는 1,000 배마다(million·billion) 단위가 바뀌고 한국어는 10,000 배마다(만·억·조) 바뀌어, Gemini 가 billion 을 "억" 으로 옮기면
금액이 1/10 이 된다($400 Billion -> 400억 달러). 글자만 다루는 순수 함수이며 GCS·Gemini 등 외부에 접속하지 않는다. 원문이 일본어인지는
부르는 쪽이 가려낸다(일본어 원문의 금액은 tweet_amount_check 가 본다).

  find_wrong_amounts  : 같은 통화의 원문 금액과 자릿수만 어긋난 금액을 찾는다 (미국달러·대만달러·엔·원)
  amount_guide        : 다시 요청할 때 알려 줄 원문 금액의 한국어 표기 ($400 Billion = 4,000억 달러)

원칙은 tweet_amount_check 와 같이 "확실하지 않으면 걸지 않는다" 이다. 읽을 수 없는 표기는 틀렸다고 보지 않는다. 원문의 금액은 셋으로 나눈다.
  - 확실한 값: 걸 근거가 되고 금액 안내에 싣는다 ($400 Billion, $4–11B 의 40억과 110억)
  - 느슨한 값: 번역의 금액이 맞다고 볼 근거로만 쓴다. 원문의 수를 그럴듯하게 읽은 값은 모두 남긴다 (다른 나라의 A$5 billion, 뒤의 단위를
    함께 쓴 "$5, $10, and $50 billion" 의 50억, 연도일 수 있는 2025 dollars). 통화가 붙지 않은 수(10B, 50,000, half a million)는 연도나
    수량일 때가 많아 값이 똑같을 때만 근거가 된다. 어림한 값까지 인정하면 "In 2025, a $20,000 robot" 의 틀린 "2천 달러" 를 놓친다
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
# 대소문자를 가리지 않으므로 영어 낱말과 겹치는 코드(TRY·COP·PEN·RUB·SAR 등)는 넣지 않는다
_OTHER_CODES = "CNY|RMB|HKD|AUD|CAD|SGD|NZD|MXN|CHF|BRL|EUR|GBP|INR"
# 수 앞에 붙는 통화 표기. 통화를 더하려면 이 표와 _WORDS 에 넣는다 (한국어 이름은 tweet_amount_check._KO_NAMES)
_SIGNS = {
    "USD": r"US ?\$|USD ?\$?|\$",
    "TWD": r"NT ?\$|(?:NTD|TWD) ?\$?",
    "JPY": r"JP ?¥|JPY ?¥?|¥",
    "KRW": r"KRW ?₩?|₩",
    _OTHER: rf"(?-i:[A-Z]{{1,3}}\$)|HK ?\$|CN ?¥|[€£₹]|(?:{_OTHER_CODES}) ?[$¥€£₹]?",
}
# 유지율·확장률 지표의 이름에 쓴 Dollar 는 금액이 아니다: Dollar-Based Net Retention, Net Dollar Expansion Rate. "multi-billion dollar expansion" 처럼
# 금액 뒤에 온 말과 헷갈리지 않게 based 가 없으면 앞에 net·gross·annual 이 있을 때만, based 가 있으면 앞에 낱말로 쓴 단위가 없을 때만
# (fifty million dollar-based expansion) 지표 이름으로 본다. 글자 단위 뒤는 "ARR: 501M Dollar-Based Net Retention: 110%" 처럼 지표 이름이다
_AFTER_UNIT = "|".join(rf"(?<={unit}[ \-‐]{country})" for unit in ("llion", "thousand", "hundred") for country in ("", "US ", r"U\.S\. "))
_METRIC_DOLLAR = (rf"(?!{_AFTER_UNIT})dollar[ \-‐]based(?:[ \-‐](?:net|gross|and|revenue))*+[ \-‐](?:retention|expansion|[NG]RR)|(?:"
                  + "|".join(rf"(?<=(?<![A-Za-z]){word}[ \-‐])" for word in ("net", "gross", "annual"))
                  + r")dollar[ \-‐](?:retention|expansion)")
_DOLLARS = rf"(?!{_METRIC_DOLLAR})dollars?"
# 수(와 단위) 뒤에 붙는 통화 표기. "in 2026 USD 5 billion" 의 USD 는 뒤의 수에 붙은 것이고, "won't"·"won a contract" 는 동사다
_WORDS = {
    "USD": rf"(?:(?:US|U\.S\.) ?)?{_DOLLARS}|USD(?! ?[\d$])",
    "TWD": r"(?:NT|(?:New )?Taiwan) ?dollars?|(?:NTD|TWD)(?! ?[\d$])",
    "JPY": r"yen|JPY(?! ?[\d¥])",
    "KRW": r"won(?!['’]| (?:an?|the|its|their|his|her|our|my)\b)|KRW(?! ?[\d₩])",
    _OTHER: r"(?:Canadian|Australian|Hong Kong|Singapore|New Zealand) dollars?|yuan|renminbi|euros?|pounds?|rupees?"
            rf"|(?:{_OTHER_CODES})(?! ?[\d$¥€£₹])",
}
_UNITS = {"trillion": 10**12, "trn": 10**12, "tn": 10**12, "t": 10**12, "billion": 10**9, "bn": 10**9, "b": 10**9,
          "million": 10**6, "mln": 10**6, "mn": 10**6, "mm": 10**6, "m": 10**6, "thousand": 10**3, "k": 10**3}

# 자릿수를 30개로 묶는다. 4,300자리를 넘는 수는 int 로 바꿀 수 없다(ValueError)
_NUMBER = r"(?:\d{1,3}(?:,\d{3}){1,9}+(?!\d)|\d{1,30}+)(?:\.\d{1,30}+)?|\.\d{1,30}+"
# 수 하나와 그 통화·단위. 범위와 나열은 되짚기가 늘지 않게 정규식으로 잇지 않고 _read_source 가 잇는다.
# 소수점 뒤의 숫자부터 읽지 않되 줄임표 뒤의 수($2B…20B)는 읽는다.
# 글자 단위(K·M·B·T)는 수에 바로 붙고 뒤에 글자·숫자가 이어지지 않을 때만 단위다. 띄어 쓴 것($5 B)과 드문 줄임($5 mil)은 _NEAR_UNIT_PATTERN 으로
# 느슨한 값에만 쓴다. broken 은 수를 끝까지 읽지 못했다는 표시다 ($1,5 billion)
_NUMBER_PATTERN = re.compile(
    rf"(?:(?<![A-Za-z\d])(?P<sign>{'|'.join(_SIGNS.values())}) ?|(?:(?<![\d.$¥₩€£₹])|(?<=\.\.)(?=\d))(?<!\d,))"
    rf"(?P<number>{_NUMBER})(?:(?=[.,]?\d)(?P<broken>))?\+?"
    r"(?:[ \-‐]?(?P<word>(?:trillion|billion|million|thousand)s?|trn|tn|bn|mln|mn|mm)(?![A-Za-z\d])"
    r"|(?P<letter>[KMBT])(?![A-Za-z\d]))?\+?(?P<end>)"
    rf"(?:[ \-‐]?(?=[A-Z])(?P<after>{'|'.join(_WORDS.values())})(?![A-Za-z\d]))?", re.I)
# 두 수를 잇는 말. unsure 는 범위인지 알 수 없으므로(between $1 and $10 billion, "$5B -$2B" 의 음수) 느슨한 값에만 쓴다
_LINK_PATTERN = re.compile(r"(?P<dash>[-‐–—~〜∼−])|(?P<spaced_dash> [-‐–—~〜∼−] )|(?P<to> to ~?)|(?P<slash> ?/ ?)"
                           r"|(?P<unsure> (?:and|or) ~?| [-‐–—~〜∼−]|[-‐–—~〜∼−] )", re.I)

# ---- 느슨한 값에만 쓰는 읽기
_LOOSE_UNITS = {**_UNITS, "tril": 10**12, "trln": 10**12, "bil": 10**9, "bln": 10**9, "mil": 10**6, "grand": 10**3}
# 단위 없는 수 바로 뒤의 단위: $5-plus billion, $5ish billion, 빈칸이 둘이거나 줄이 바뀐 것, "$(5.0) million", $5 B, 5$B, $5-B, $5BUSD.
# glued(글자 단위 + 글자)는 앞에 통화 기호가 있는 수에만 쓴다. 500MW·10TB 를 5억·10조로 읽으면 그 값으로 잘못 옮긴 금액을 놓친다
_NEAR_UNIT_PATTERN = re.compile(
    r"(?:[\s\-‐–—$)]{0,3}(?:(?:plus|ish|odd|something|or so)[\s\-‐–—]{0,2})?"
    r"(?P<word>trillion|billion|million|thousand|grand|trln|tril|trn|bln|bil|bn|mln|mil)"
    r"|[ $)\-]?(?P<letter>[KMBT]))(?![A-Za-z\d])|(?P<glued>[KMBT])(?=[A-Za-z\d])", re.I)
# re.I 는 터키어의 İ·ı 도 i 로 보지만 lower() 는 i 로 바꾸지 않아 단위표에서 찾지 못한다 ($5 BİLLİON)
_DOTTED_I = str.maketrans("İı", "Ii")
_FRACTIONS = {"½": Fraction(1, 2), "¼": Fraction(1, 4), "¾": Fraction(3, 4)}    # _normalize 가 공백으로 바꾼다 ($5½ billion)
# 단위 없는 수($5)와 단위 있는 수($50 billion) 사이에 이것만 있으면 앞 수도 그 단위를 쓴 것일 수 있다: "$5, $10, and $50 billion", $5 → $50B,
# "$5 to about $50 billion". 저장된 글 3,045건에서 6낱말 안에 두 수가 온 63곳을 보면 단위를 함께 쓴 것은 줄표·빗금·to 뿐이고, 다른 말이 낀 것은
# 모두 따로 쓴 수였다($3.08 per 1M, $16: $32.7B, "$63,000 a year per GPU, or $16.2B"). 그래서 잇는 말과 부호만 받고 길이도 짧게 둔다
_GAP_PATTERN = re.compile(
    r"(?:[ \t,&+*~<>=≈→⇒➜➔()/\-‐–—―−∼〜]|\.\.\.?|(?:and|or|to|vs|versus|then|up|from|as|much|high|about|around|roughly|nearly|almost"
    r"|approximately|over|even|maybe|perhaps)\b\.?)*", re.I)
_GAP_LIMIT = 25
# 쉼표 말고 다른 것으로 천 단위를 나눈 수: $50.000, $50 000, $5'000'000'000
_THOUSANDS_PATTERN = re.compile(r"\d{1,3}(?:[. '’_]\d{3}){1,5}(?!\d|[.,]\d)")
# 숫자 없이 낱말로 쓴 수: half a million, five billion. 세는 말이 없으면 1 × 단위로 본다(the trillion club). "per million tokens" 는 금액이 아니다
_COUNTS = {"half": Fraction(1, 2), "a": 1, "an": 1, **{word: count for count, word in enumerate(
    ("one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten"), 1)}}
_WORD_AMOUNT_PATTERN = re.compile(
    rf"(?<![A-Za-z])(?P<per>per |/ ?)?(?:(?P<count>{'|'.join(_COUNTS)})(?:[ \-]an?)?[ \-])?"
    r"(?P<unit>trillion|billion|million|thousand)(?P<plural>s)?(?![A-Za-z])", re.I)
# 사람이나 일자리 수는 금액으로 읽힐 수 없다. 느슨한 값으로도 두지 않아야 "80,000+ employees" 가 $0.8M 을 잘못 옮긴 "8만 달러" 를
# 가리지 않는다 (저장된 글에 있는 예). 꾸미는 말은 둘까지 받고(100M monthly active users) 전치사·접속사·관사가 끼면 사람 수로 보지 않는다
# (5 million to hire engineers)
_PEOPLE_PATTERN = re.compile(
    r"(?: (?!(?:to|for|from|of|in|on|at|by|with|into|as|than|and|or|but|while|per|an?|the)(?![A-Za-z\-]))[A-Za-z][A-Za-z\-]*+){0,2}"
    r" (?:people|employees|workers|staff|users|customers|subscribers|members|followers|developers|engineers|jobs)(?![A-Za-z])", re.I)
# 단위 뒤에 오면 그 단위는 금액이 아니라 토큰 수의 것일 수 있다: $3/$15M tokens (백만 토큰당 3달러·15달러)
_TOKENS_PATTERN = re.compile(r"[ \-]?tok(?:en)?s?(?![A-Za-z])", re.I)
# 단위에 이어진 또 하나의 단위: $5 thousand million
_SECOND_UNIT_PATTERN = re.compile(r"[ \-]?(?P<unit>trillion|billion|million|thousand)s?(?![A-Za-z])", re.I)

# 읽지 못한 표기: 숫자 없이 쓴 통화 이름(지표 이름의 Dollar 는 뺀다), 읽고 남은 통화 기호, 숫자 뒤의 한글·한자 단위(통화와 무관)
_UNREAD_PATTERN = re.compile(
    rf"(?<![A-Za-z])(?:(?P<TWD>(?:NT|(?:New )?Taiwan) ?dollars?)|(?P<USD>{_DOLLARS}|bucks?|cents?)|(?P<JPY>yen)"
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
    is_quantity: bool        # 통화 없이 쓴, 금액이 아닌 수인지: 길이일 수 있는 소문자 mm (300 mm fabs), 사람 수 (80,000 employees)
    is_counted: bool         # 사람이나 토큰을 센 수인지. 앞의 금액과 한 범위일 수 없다 ($20 to 100 million users, $3/$15M tokens)
    can_share: bool          # 떨어져 있거나 빗금으로 이어진 뒤 수의 단위를 함께 쓸 수 있는지. 단위 없는 1,000 미만이다 ("$5, $10, and $50 billion")
    has_cents: bool          # 소수 둘째 자리까지 적었는지 ($2.10)
    currency: str            # 수에 붙은 통화. 없으면 "", 대상이 아닌 통화면 _OTHER
    sign: str                # 수 앞의 통화 표기 (빈칸을 뺀 것. "$", "NT$"). 없으면 ""
    has_after: bool          # 수 뒤의 통화 표기까지 이 수의 것인지
    is_year: bool            # 통화 기호도 단위·쉼표·소수점도 없는 1900 ~ 2099 인지. 연도일 수 있다 (in 2025 dollars, USD 2026 outlook)
    is_doubtful: bool        # 금액인지 확실하지 않은지. is_year 이거나, 단위도 쉼표도 없는 수 뒤의 won 이 동사일 수 있다 (in 2026 won more orders)


class _Original(NamedTuple):
    """원문에서 확실히 읽은 금액 표기 하나. 범위와 나열은 values 가 둘 이상이다"""
    text: str                # 원문에 쓰인 그대로
    currency: str
    values: tuple
    joiner: str              # 한국어 표기에서 값을 잇는 글자


class _Source(NamedTuple):
    """원문에서 읽은 금액"""
    originals: list          # 확실한 금액 [_Original]. 원문에 나온 순서
    loose: set               # 통화가 붙은 수에서 나온 느슨한 값. 어림한 값도 맞는 것으로 본다
    loose_equal: set         # 통화가 붙지 않은 수에서 나온 느슨한 값. 똑같은 값만 맞는 것으로 본다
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
    is_plain = not unit_name and "," not in digits
    is_year = is_plain and "." not in digits and 1900 <= value <= 2099 and not sign.endswith(tuple("$¥₩€£₹"))
    is_doubtful = is_year or (is_plain and not sign and (after or "").lower() == "won")
    currency = after_currency if has_after else currency
    return _Number(value, unit, value * unit, word == "mm" and not currency, False, unit == 1 and value < 1000, len(decimals) >= 2,
                   currency, sign, has_after, is_year, is_doubtful)


def _is_one_notation(first: _Number, left: _Number, right: _Number, link: str) -> bool:
    """
    left 에 이어진 right 가 같은 범위·나열의 수인지 (first 는 그 표기의 첫 수). 통화와 단위를 함께 쓴 것이 확실할 때만 그렇게 본다.
    통화 표기 없이 빗금 뒤에 온 수는 "~당" 일 수 있고($3/1M tokens), 커지지 않는 두 수는 범위가 아니다($5B-$4B, $500 to $1 million).
    to 는 "~에서 ~로"(from $1,500 to $800)나 "~만큼 올려 ~로"(raised by $30 million to $875M), "~에게"(gave $1,000 to 5,000 families) 일 수
    있으므로, 앞 수가 뒤 수의 단위를 함께 쓸 때만 범위로 본다 ($10 to $12 billion).
    """
    if link == "unsure" or left.unit > right.unit == 1 or right.is_year or right.is_counted:
        return False
    if link == "to" and (left.unit > 1 or right.unit == 1):
        return False
    if link == "slash":
        # 앞과 다른 통화는 환산값일 수 있다 (NT$160 billion/$5 billion)
        return bool(right.sign) and right.currency == first.currency
    if right.sign:
        # 뒤 수의 $ 는 앞 수의 통화를 따른다 (NT$150,000–$250,000)
        if right.currency != first.currency and not (first.sign and first.sign.endswith(right.sign)):
            return False
    elif len({first.currency, right.currency} - {""}) != 1 or (right.unit == 1 and link != "dash"):
        return False
    return (left.amount if left.unit > 1 else left.value * right.unit) < right.amount


def _is_unit_shared(numbers: list) -> bool:
    """
    빗금 나열의 단위 없는 수가 뒤 수의 단위를 함께 쓴 것이 확실한지 ($10.2/$10/$8.8/$6.7/$4.5B). 함께 쓸 단위가 없는 나열도 True.
    단위 없는 수가 1,000 이상이거나($50,000/$1M) 센트까지 적혀 있거나(EPS/Rev $2.10/$8.5B) 수의 크기가 10배 이상 다르면($20/$200/$2K) 따로 쓴
    금액일 수 있다. K 는 $20/$3K 처럼 크기가 비슷해도 따로 쓴 것일 수 있어 함께 쓴 것으로 보지 않는다.
    """
    bare = [number for number in numbers if number.unit == 1]
    if not bare or len(bare) == len(numbers):
        return True
    shared = numbers[len(bare)]         # 단위가 있는 수 뒤에는 단위 없는 수가 이어지지 않는다 (_is_one_notation)
    values = [number.value for number in (*bare, shared)]
    return (shared.unit >= 10**6 and all(number.can_share and not number.has_cents for number in bare)
            and max(values) < min(values) * 10)


def _values(numbers: list) -> list:
    """수마다 단위를 곱한 값. 단위가 없는 수는 뒤에 있는 수의 단위를 함께 쓴다 ($4–11B)"""
    if len(numbers) == 1:
        return [numbers[0].amount]
    values, unit = [], 1
    for number in reversed(numbers):
        if number.unit > 1:
            unit = number.unit
            values.append(number.amount)
        else:
            values.append(number.value * unit if unit > 1 else number.value)
    return values[::-1]


def _read_word_amounts(text: str, unit_starts: set) -> set:
    """숫자 없이 낱말로 쓴 수의 값. unit_starts 는 숫자에 붙은 단위의 위치"""
    values = set()
    for match in _WORD_AMOUNT_PATTERN.finditer(text):
        count = match.group("count")
        if (match.group("per") or match.start("unit") in unit_starts or (match.group("plural") and not count)
                or _PEOPLE_PATTERN.match(text, match.end())):
            continue
        values.add(Fraction(_COUNTS[count.lower()] if count else 1) * _UNITS[match.group("unit").lower()])
    return values


def _read_source(source: str) -> _Source:
    text, positions = tweet_amount_check._normalize(source)
    text = text.translate(_DOTTED_I)
    originals, loose, loose_equal, unread = [], set(), set(), set()

    def add_loose(number: _Number, value: Fraction) -> None:
        """number 를 value 로도 읽을 수 있다고 적어 둔다"""
        (loose if number.currency else loose_equal).add(value)

    rest, rest_start = [], 0                    # 금액으로 읽지 않은 글
    notations = []                              # 표기마다 [수 목록, 잇는 말, 수마다 (시작 위치, 끝 위치)]
    unit_starts = set()                         # 숫자에 붙은 단위 낱말의 위치
    waiting, waiting_end = [], 0                # 뒤 수의 단위를 함께 쓸 수 있는 앞 수와 그 끝 위치
    for match in _NUMBER_PATTERN.finditer(text):
        sign, digits, broken, word, letter, after = match.group("sign", "number", "broken", "word", "letter", "after")
        number = _parse_number(sign, digits, word, letter, after)
        start, unit_end = match.start(), match.start("end")
        end = match.end() if number.has_after else unit_end
        if number.currency:
            rest.append(text[rest_start:start])
            rest_start = end
        elif _PEOPLE_PATTERN.match(text, unit_end):
            number = number._replace(is_quantity=True, is_counted=True)
        if number.unit > 1 and _TOKENS_PATTERN.match(text, unit_end):
            if number.currency:
                loose.add(number.value)
            number = number._replace(is_counted=True, currency=number.currency and _OTHER)      # 확실한 값으로 읽지 않는다
        if word:
            unit_starts.add(match.start("word"))
        second = _SECOND_UNIT_PATTERN.match(text, unit_end) if number.unit > 1 else None
        if second:
            unit_starts.add(second.start("unit"))
            add_loose(number, number.amount * _UNITS[second.group("unit").lower()])
        if broken is not None or second:
            unread.add(number.currency)
            waiting = []
            continue

        # 느슨한 값: 수 바로 뒤의 단위를 쓴 값, 이어지는 수의 단위를 함께 쓴 값, 천 단위를 다르게 나눈 값
        unit = 1 if number.is_quantity else number.unit
        if number.unit == 1:
            near = _NEAR_UNIT_PATTERN.match(text, unit_end)
            if near and (number.sign or not near.group("glued")):
                unit = _LOOSE_UNITS[near.group(near.lastgroup).lower()]
                unit_starts.add(near.start(near.lastgroup))
                fraction = _FRACTIONS.get(source[positions[unit_end]], 0)
                add_loose(number, number.value * unit)
                add_loose(number, (number.value + fraction) * unit)
            thousands = _THOUSANDS_PATTERN.match(text, match.start("number"))
            if thousands:
                add_loose(number, Fraction(re.sub(r"\D", "", thousands.group(0))))
        if start - waiting_end > _GAP_LIMIT or not _GAP_PATTERN.fullmatch(text, waiting_end, start):
            waiting = []
        if unit > 1:
            for each in waiting:
                add_loose(each, each.value * unit)
            waiting = []
        elif number.can_share and (waiting or number.sign):
            waiting.append(number)
        waiting_end = end

        link = _LINK_PATTERN.fullmatch(text, notations[-1][2][-1][1], start) if notations else None
        if link:
            kind = link.lastgroup
            numbers, notation_kind, spans = notations[-1]
            first, left = numbers[0], numbers[-1]
            if notation_kind in (None, kind) and len(numbers) < _VALUE_LIMIT and _is_one_notation(first, left, number, kind):
                numbers.append(number)
                notations[-1][1] = kind
                spans.append((start, end))
                continue
            # 이어졌지만 한 표기인지 확실하지 않은 수는 서로의 단위를 함께 쓴 값도 느슨한 값으로 둔다 (between $1 and $10 billion)
            if left.unit == 1 < unit:
                for each in numbers:
                    add_loose(each, each.value * unit)
            elif number.unit == 1 < left.unit:
                add_loose(number, number.value * left.unit)
            if kind == "slash" and left.unit == 1 and not number.sign and number.value:
                add_loose(left, left.value / number.value * number.unit)        # 분수일 수 있다 ($1/2 billion)
            # from NT$150,000 to $250,000 의 $ 는 앞의 통화를 이어 쓴 것인지 알 수 없다
            if kind != "unsure" and number.currency != first.currency and number.sign and first.sign.endswith(number.sign):
                number = number._replace(currency=_OTHER)
        notations.append([[number], None, [(start, end)]])
    loose_equal.update(_read_word_amounts(text, unit_starts))

    has_yuan = bool(_YUAN_PATTERN.search(text))
    for numbers, kind, spans in notations:
        currency = numbers[0].currency or numbers[-1].currency
        if not currency and numbers[0].is_quantity:
            continue
        values = _values(numbers)
        if numbers[-1].unit > 1:
            for number in numbers:
                if number.unit == 1:
                    add_loose(number, number.value)
        if not currency:
            loose_equal.update(values)
            continue
        # 대상이 아닌 통화, 엔인지 위안인지 알 수 없는 ¥, 연도나 동사일 수 있는 표기.
        # 단위를 함께 쓴 USD 2000-2050 million 은 금액이다
        if (currency == _OTHER or (has_yuan and numbers[0].sign == "¥")
                or (numbers[-1].unit == 1 and all(number.is_doubtful for number in numbers if number.currency))):
            loose.update(values)
            continue
        if kind == "slash" and not _is_unit_shared(numbers):
            loose.update(values)
            parts = [([number.amount], [span]) for number, span in zip(numbers, spans)]
        else:
            parts = [(values, spans)]
        originals += [_Original(source[positions[spans[0][0]]:positions[spans[-1][1] - 1] + 1], currency, tuple(values),
                                "/" if kind == "slash" else "~") for values, spans in parts]

    rest = " ".join([*rest, text[rest_start:]])
    unread.update(match.lastgroup for match in _UNREAD_PATTERN.finditer(rest))
    unread.update(_UNREAD_SIGNS[before or after] for before, after in _UNREAD_SIGN_PATTERN.findall(rest))
    if _HAN_UNIT_PATTERN.search(text):
        unread.update(_SIGNS)
    return _Source(originals, loose, loose_equal, unread)


# ============================================================
# 대조하기
# ============================================================

def _find_original(value: Fraction, exact: dict, known: list, loose_equal: set):
    """
    번역의 값과 맞는 값이 원문에 없고, 확실한 원문 금액의 정확히 10^k 배이면 그 원문 금액을 찾는다.
    :param exact: 같은 통화의 확실한 원문 금액 {값: _Original}
    :param known: 줄여 쓴 값까지 맞다고 볼 원문의 값 (확실한 값과 통화가 붙은 느슨한 값). 작은 것부터
    :param loose_equal: 똑같을 때만 맞다고 볼 원문의 값
    :return: 기준이 된 _Original. 걸리지 않으면 None
    """
    for shift in _SHIFTS:
        original = value / Fraction(10) ** shift
        if original >= _MIN_AMOUNT and original in exact:
            break
    else:
        return None
    if value in loose_equal:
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
        found = [_find_original(number, exact[amount.currency], known[amount.currency], read.loose_equal) for number in amount.values]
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
