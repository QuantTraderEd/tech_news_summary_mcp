"""
번역·제목·요약의 금액을 일본어 원문의 금액과 대조하는 함수 모음 (tweet_summary_backfill 의 summarize·resummarize 가 쓴다)

Gemini 가 일본어 글을 옮길 때 통화를 바꾸거나(70兆円 -> 70조 원) 자릿수를 틀린다(1209億ドル -> 120억 달러). 순한글이라 문자 섞임
검사에는 걸리지 않는다. 글자만 다루는 순수 함수이며 GCS·Gemini 등 외부에 접속하지 않는다. 원문이 일본어인지는 부르는 쪽이 확인한다.

  fix_currency        : 원문에 값이 같은 금액이 한 통화로만 있고 통화만 다르면 통화를 고친다 (70조 원 -> 70조 엔)
  find_wrong_amounts  : 원문의 어떤 금액과도 맞지 않는 금액을 찾는다. 원문에 없는 환산 금액(約400億ドル -> 54조 원)도 해당한다
  amount_guide        : 다시 요청할 때 알려 줄 원문 금액의 한국어 표기 (1209億ドル = 1,209억 달러)

원칙은 용어 교정(tweet_term_fix)과 같이 "확실하지 않으면 바꾸지 않는다" 이다. 읽을 수 없는 표기는 틀렸다고 보지도 않는다.
  - 번역의 "수십억 엔", "10억여 엔" 은 읽지 않는다. 원문의 数十億円·十数億円 은 범위(10억~100억, 10억~20억)로 읽어 그 안이면 맞는 것으로 본다
  - 통화 없이 쓴 원문의 수(3兆5000億→18兆8400億)는 어느 통화와도 맞는 것으로 본다
  - 원문의 로마자 단위는 수에 바로 붙은 대문자 K·M·B·T 와 통화가 이어질 때만 읽는다 (30M米ドル, 1.5B円). 그 밖의 로마자(30bnドル, 30m円)가
    수와 통화 사이에 있으면 읽지 못한 표기로 본다. 4Kテレビ 처럼 통화가 없는 것은 금액이 아니다
  - 나라 이름 없는 元 은 위안·대만달러·홍콩달러 중 무엇인지 알 수 없다. 셋 다 맞는 것으로 보고, 고치거나 안내하는 근거로는 쓰지 않는다
  - "4원계", "제1원리", "100만 엔진", "원가 절감" 처럼 통화가 아닌 말은 읽지 않는다 (_ENDING_PATTERN, _WON_WORD_PATTERN)
"""
import re
import unicodedata
from dataclasses import dataclass
from fractions import Fraction

from src.services import tweet_term_fix

_BIG_UNITS = {"兆": 10**12, "億": 10**8, "万": 10**4, "조": 10**12, "억": 10**8, "만": 10**4}
_SMALL_UNITS = {"千": 1000, "百": 100, "十": 10, "천": 1000, "백": 100, "십": 10}
_UNITS = "".join([*_BIG_UNITS, *_SMALL_UNITS])

_NUMBER = r"(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?"
# 수 하나: "1兆6000億", "1조 6천억", "22兆7千", "2万5950", "0.01". 마지막 수 말고는 단위가 있어야 한다 ("DDR5 100억" 은 100억)
_QUANTITY = rf"(?:{_NUMBER} ?[{_UNITS}]+ ?)*{_NUMBER}(?: ?[{_UNITS}]+)?"
# 범위의 앞 수: "340億〜390億ユーロ", "2~3조 엔", "100億から200億円"
_RANGE = rf"(?:(?P<low>{_QUANTITY})(?: ?[~〜∼–—] ?|-|から|에서 ?))?(?P<high>{_QUANTITY})"
# 수의 중간부터 읽지 않는다. 数100億·수100억 도 읽을 수 없는 표기다
_START = r"(?<![\d.数何수몇])(?<!\d,)"

_JA_CURRENCIES = {
    "TWD": r"(?:新?台湾|NT) ?(?:ドル|元)",
    "HKD": r"香港 ?ドル",
    "USD": r"(?:米国?|US)? ?ドル",
    "JPY": r"(?:日本)?円",
    "KRW": r"(?:韓国)?ウォン",
    "CNY": r"(?:中国人民|中国|人民)元",
    "YUAN": r"元(?![系素])",      # 나라 이름 없는 元 (_YUAN_CURRENCIES 중 하나)
    "EUR": r"ユーロ",
    "GBP": r"(?:英)?ポンド",
    "INR": r"(?:インド)?ルピー",
}
_KO_CURRENCIES = {
    "TWD": r"(?:신?대만|타이완|NT) ?(?:달러|위안)",
    "HKD": r"홍콩 ?달러",
    "USD": r"(?:미국|미|US)? ?달러",
    "JPY": r"(?:일본)? ?엔",
    "KRW": r"(?:한국)? ?원",
    "CNY": r"(?:중국)? ?위안",
    "EUR": r"유로",
    "GBP": r"(?:영국)? ?파운드",
    "INR": r"(?:인도)? ?루피",
}
_YUAN_CURRENCIES = ("CNY", "TWD", "HKD")
# 고칠 때와 안내할 때 쓰는 한국어 표기
_KO_NAMES = {"TWD": "대만달러", "HKD": "홍콩달러", "USD": "달러", "JPY": "엔", "KRW": "원", "CNY": "위안", "EUR": "유로",
             "GBP": "파운드", "INR": "루피"}


def _names(currencies: dict) -> str:
    """통화 표기 중 하나와 맞는 정규식. 맞은 통화는 그룹 이름(match.lastgroup)으로 안다"""
    return "|".join(f"(?P<{code}>{word})" for code, word in currencies.items())


_JA_AMOUNT_PATTERN = re.compile(rf"{_START}{_RANGE} ?(?:{_names(_JA_CURRENCIES)})")
_KO_AMOUNT_PATTERN = re.compile(rf"{_START}{_RANGE} ?(?:{_names(_KO_CURRENCIES)})")
# 원문의 어림수: 数億円, 数十億ドル, 十数億円, 10数億円. 百数十億円 은 읽지 않는다
_JA_VAGUE_PATTERN = re.compile(
    rf"(?<![百千])(?P<tens>十|\d+)?数(?P<unit>[千百十]?[兆億万]?) ?(?:{_names(_JA_CURRENCIES)})")
# 로마자 단위가 붙은 금액: 30M米ドル, 1.5B円, 30M〜50Mドル, 30〜50Mドル. 한자 단위로 바꿔 값을 읽는다 (30M -> 30百万).
# 확실하지 않은 것은 읽지 않는다: 제품 이름(H200Kドル), 다른 단위에 이어진 수(1兆500B円, 30bn〜50Mドル), 통화 기호가 붙은 수
# ($30Mドル), 시세(1K円安). 이것들은 _JA_UNREAD_PATTERN 에 걸린다
_LETTER_UNITS = str.maketrans({"K": "千", "M": "百万", "B": "十億", "T": "兆"})
_LETTER_START = rf"(?<![A-Za-z\d.数何{_UNITS}])(?<!\d,)"
_NOT_CURRENCY = r"(?! ?(?:円[形筒盤板周柱状錐環弧卓]|元年|ドルビー))"      # 300mm円形, 5G元年, 4K ドルビービジョン
_JA_LETTER_PATTERN = re.compile(
    rf"{_LETTER_START}(?<![$€£¥₩])(?<![$€£¥₩] )(?<![A-Za-z][-~〜∼–—])"
    rf"(?:(?P<low>{_NUMBER}[KMBT]?)(?: ?[~〜∼–—] ?|-|から))?(?P<high>{_NUMBER}[KMBT])"
    rf" ?{_NOT_CURRENCY}(?:{_names(_JA_CURRENCIES)})(?![安高])")
# 뒤의 금액에만 통화를 쓴 수: 30M→50Mドル, 10M、30M、50M円, 30M〜1億ドル. 앞의 수는 통화 없이 쓴 수로 본다
_LETTER_LINK = r" ?(?:[-~〜∼–—→⇒、,/・&と]|から) ?"
_JA_LETTER_BARE_PATTERN = re.compile(
    rf"{_LETTER_START}({_NUMBER}[KMBT])(?=(?:{_LETTER_LINK}{_NUMBER}[KMBT]){{0,4}}{_LETTER_LINK}"
    rf"(?:{_NUMBER}[KMBT]|{_QUANTITY}) ?{_NOT_CURRENCY}(?:{_names(_JA_CURRENCIES)}))")
# 읽지 못한 금액: 一兆円, 百数十億円, 3000億1兆円, 30bnドル, 数Mドル 처럼 숫자·단위(와 로마자) 뒤에 통화가 있는데 위의 모양이 아닌 것
_JA_UNREAD_PATTERN = re.compile(
    rf"[\d一二三四五六七八九{_UNITS}数何] ?(?:[A-Za-z]{{1,8}}? ?{_NOT_CURRENCY})??(?:{_names(_JA_CURRENCIES)})")
_SIGN_PATTERN = re.compile(r"([$€£¥₩]) ?\d")
_SIGN_CURRENCIES = {"$": ("USD", "TWD", "HKD"), "€": ("EUR",), "£": ("GBP",), "¥": ("JPY", "CNY"), "₩": ("KRW",)}
_BARE_PATTERN = re.compile(rf"{_START}{_QUANTITY}")
_TOKEN_PATTERN = re.compile(rf"({_NUMBER}) ?([{_UNITS}]*)")

# 통화 바로 뒤에 붙을 수 있는 말. 뒤의 한글이 이것과 정확히 맞지 않으면 통화가 아닌 것으로 본다 (4원계, 제1원리, 100만 엔진)
_ENDING_PATTERN = re.compile(
    r"(?:대|짜리|어치|규모|가량|정도|안팎|이상|이하|미만|초과|상당|수준|씩|선)?"
    rf"(?:{tweet_term_fix._WORD_ENDING_PATTERN.pattern}|(?:이었|였|입니|인데|이지|지만|이던)[가-힣]*)")
# "원" 과 이어져 다른 낱말이 되는 말: 원가, 원로, 원인, 원형, 원하는 등. "100억 원인 반면" 처럼 통화가 맞는 것도 함께 읽지 않는다
_WON_WORD_PATTERN = re.compile(r"가|로(?:의|는|도|부터|서|써)?|(?:인|형|용|제|화|하)[가-힣]*")
_HANGUL_RUN_PATTERN = re.compile(r"[가-힣]*")
# 받침이 있는 통화(엔·원·위안)와 없는 통화(달러·유로 등)를 서로 바꿔도 모양이 그대로인 말 (그 밖에는 조사 한 개만 맞출 수 있다)
_SAME_ENDING_PATTERN = re.compile(r"(?:의|에|도|만|까지|부터|보다|대|짜리|어치|규모|가량|정도|이상|이하|상당)[가-힣]*")


@dataclass(frozen=True)
class _Amount:
    """글에서 읽은 금액 하나. 범위(2~3조 엔)는 values 가 둘이다"""
    values: tuple
    currency: str
    span: tuple              # 글에서의 위치 (수부터 통화까지)
    currency_start: int      # 통화 표기의 시작 위치


@dataclass(frozen=True)
class _Source:
    """원문에서 읽은 금액"""
    amounts: list            # 통화까지 정확히 읽은 금액 [_Amount]
    ranges: list             # 대조할 값 [(가장 작은 값, 가장 큰 값, 통화)]. 어림수만 두 값이 다르고, 통화 없이 쓴 수는 통화가 None
    unread: set              # 읽지 못한 금액이 있는 통화. 그 통화의 금액은 틀렸는지 알 수 없다

    def has(self, value: Fraction, currency: str) -> bool:
        """번역의 금액이 원문의 금액 중 하나와 맞는지"""
        same = (None, currency, "YUAN") if currency in _YUAN_CURRENCIES else (None, currency)
        return not self.unread.isdisjoint(same) or any(
            source_currency in same and (low <= value <= high or (low == high and _is_rounded(value, low)))
            for low, high, source_currency in self.ranges)


# ============================================================
# 금액 읽기
# ============================================================

def _normalize(text: str) -> tuple:
    """
    금액을 읽기 위한 정규화: 전각·호환 문자는 NFKC 로 바꾸고, 폭 없는 문자(U+2060 등)는 지우고, ①·² 같은 숫자 기호는 공백으로 둔다.
    :return: (정규화한 글, 글자마다 원래 글에서의 위치)
    """
    chars, positions = [], []
    for index, ch in enumerate(text):
        category = unicodedata.category(ch)
        if category == "Cf":
            continue
        for new in " " if category == "No" else unicodedata.normalize("NFKC", ch):
            chars.append(new)
            positions.append(index)
    return "".join(chars), positions


def _parse_quantity(text: str):
    """수 표기("1兆6000億", "1조 6천억", "45백만")의 값. 큰 단위가 내려가는 순서가 아니면(3000億1兆) 읽을 수 없으므로 None"""
    total = section = Fraction(0)
    limit = None
    for number, units in _TOKEN_PATTERN.findall(text):
        value = Fraction(number.replace(",", ""))
        for unit in units:
            if unit in _SMALL_UNITS:
                value *= _SMALL_UNITS[unit]
                continue
            if limit is not None and _BIG_UNITS[unit] >= limit:
                return None
            limit = _BIG_UNITS[unit]
            total += (section + value) * limit
            section = value = Fraction(0)
        section += value
    return total + section


def _parse_range(low: str, high: str) -> tuple:
    """범위의 값. 앞 수에 단위가 없으면 뒤 수의 첫 단위를 함께 쓴 것으로 본다 (2〜3兆円). 앞이 더 작지 않으면 뒤의 값만 쓴다"""
    high_value = _parse_quantity(high)
    if low is None or high_value is None:
        return () if high_value is None else (high_value,)
    if not re.search(f"[{_UNITS}]", low):
        low += _TOKEN_PATTERN.match(high).group(2)
    low_value = _parse_quantity(low)
    return (low_value, high_value) if low_value is not None and low_value < high_value else (high_value,)


def _read_amounts(text: str, positions: list, pattern: re.Pattern) -> tuple:
    """:return: (금액 목록 [_Amount], 읽은 곳을 공백으로 바꾼 글)"""
    amounts, rest = [], list(text)
    for match in pattern.finditer(text):
        # 로마자 단위는 _JA_LETTER_PATTERN 에만 있다. 다른 패턴의 수는 translate 해도 그대로다
        values = _parse_range(*(number and number.translate(_LETTER_UNITS) for number in match.group("low", "high")))
        # 한 자리 원·元 은 통화가 아니라 개수일 수 있다 (4元系, 3원 촉매)
        if not values or (match.lastgroup in ("KRW", "YUAN") and values[-1] < 10):
            continue
        amounts.append(_Amount(values, match.lastgroup, (positions[match.start()], positions[match.end() - 1] + 1),
                               positions[match.start(match.lastgroup)]))
        rest[match.start():match.end()] = " " * (match.end() - match.start())
    return amounts, "".join(rest)


def _read_source(source: str) -> _Source:
    text, positions = _normalize(source)
    letter_amounts, rest = _read_amounts(text, positions, _JA_LETTER_PATTERN)
    amounts, rest = _read_amounts(rest, positions, _JA_AMOUNT_PATTERN)
    amounts = sorted(letter_amounts + amounts, key=lambda amount: amount.span)
    ranges = [(value, value, amount.currency) for amount in amounts for value in amount.values]
    for match in _JA_LETTER_BARE_PATTERN.finditer(text):
        if rest[match.start()] != " ":      # 위에서 금액으로 읽은 범위의 앞 수가 아닐 때
            value = _parse_quantity(match.group(1).translate(_LETTER_UNITS))
            ranges.append((value, value, None))
    for match in _JA_VAGUE_PATTERN.finditer(rest):
        tens = int((match.group("tens") or "0").replace("十", "10"))
        unit = _parse_quantity("1" + match.group("unit"))
        ranges.append((max(tens, 1) * unit, (tens + 10) * unit, match.lastgroup))
    rest = _JA_VAGUE_PATTERN.sub(" ", rest)
    unread = {match.lastgroup for match in _JA_UNREAD_PATTERN.finditer(rest)}
    for sign in _SIGN_PATTERN.findall(rest):
        unread.update(_SIGN_CURRENCIES[sign])
    # 통화 없이 쓴 수 (NVIDIA：3兆5000億→18兆8400億). 큰 단위가 있는 것만 본다
    for match in _BARE_PATTERN.finditer(rest):
        value = _parse_quantity(match.group(0))
        if value is not None and re.search("[兆億万]", match.group(0)):
            ranges.append((value, value, None))
    return _Source(amounts, ranges, unread)


def _read_korean(value: str) -> list:
    """번역·제목·요약의 금액 목록 [_Amount]. 통화가 다른 낱말의 일부인 것은 뺀다"""
    return [amount for amount in _read_amounts(*_normalize(value), _KO_AMOUNT_PATTERN)[0]
            if _ENDING_PATTERN.fullmatch(_following(value, amount))
            and not (amount.currency == "KRW" and _WON_WORD_PATTERN.fullmatch(_following(value, amount)))]


def _following(value: str, amount: _Amount) -> str:
    """금액 바로 뒤에 붙은 한글 (조사 등)"""
    return _HANGUL_RUN_PATTERN.match(value, amount.span[1]).group(0)


# ============================================================
# 대조하기
# ============================================================

def _is_rounded(value: Fraction, exact: Fraction) -> bool:
    """
    value 가 exact 를 줄여 쓴 값인지. 마지막 숫자 자리에서 반올림하거나 버린 것이고 10% 미만으로 다를 때만 그렇게 본다.
    (1兆4942億 -> 1조 5천억, 1조 4,900억, 1조 4천억. 유효 숫자가 두 자리 이상이면 늘 10% 미만이다)
    저장된 번역의 금액 460개(2026년 semi_journal_jp·mems6934)에는 줄여 쓴 것이 없었고, 자릿수가 틀린 금액은 모두 10배 이상 달랐다.
    """
    if value == 0:
        return False
    place = Fraction(1)
    while value % place:
        place /= 10
    while value % (place * 10) == 0:
        place *= 10
    difference = exact - value
    return (0 <= difference < place or abs(difference) <= place / 2) and abs(difference) * 10 < exact


def fix_currency(value: str, source: str) -> tuple:
    """
    원문과 값은 같고 통화만 다른 금액의 통화를 고칩니다. (70兆円 -> "70조 원으로" 를 "70조 엔으로")
    그 값이 원문에서 한 통화로만 나올 때만 고친다. 받침이 달라지는 통화로 바꾸면 조사도 맞추고, 맞출 수 없는 말이 붙어 있으면
    고치지 않는다. "대만달러"·"홍콩달러" 도 원문이 나라 이름을 줄여 쓴 것일 수 있어 "달러" 로 바꾸지 않는다. 나라 이름 없는 元 으로도
    고치지 않는다. (3000億元 -> "3000억 원" 은 어느 통화로 고칠지 알 수 없으므로 다시 요청한다)
    :return: (고친 값, 고친 내역 [{"before", "after"}]). 고칠 것이 없으면 (value, [])
    """
    if not isinstance(value, str) or not isinstance(source, str):
        return value, []
    read = _read_source(source)
    currencies = {}     # 값 -> 원문에서 그 값에 쓴 통화
    for amount in read.amounts:
        for number in amount.values:
            currencies.setdefault(number, set()).add(amount.currency)
    edits = []
    for amount in _read_korean(value):
        if all(read.has(number, amount.currency) for number in amount.values):
            continue
        found = set().union(*(currencies.get(number, {None}) for number in amount.values))
        currency = found.pop() if len(found) == 1 else None
        if currency in (None, "YUAN") or (currency == "USD" and amount.currency in ("TWD", "HKD")):
            continue
        name, following = _KO_NAMES[currency], _following(value, amount)
        if (_has_final(name) != _has_final(_KO_NAMES[amount.currency]) and following
                and following not in tweet_term_fix._JOSA and not _SAME_ENDING_PATTERN.fullmatch(following)):
            continue
        edits.append(tweet_term_fix._Edit(*amount.span, value[amount.span[0]:amount.currency_start] + name, ()))
    if not edits:
        return value, []
    tweet_term_fix._fix_josa(value, edits)
    return tweet_term_fix._apply(value, edits), tweet_term_fix._describe(value, edits)


def _has_final(word: str) -> bool:
    """한글 낱말의 마지막 글자에 받침이 있는지"""
    return (ord(word[-1]) - 0xAC00) % 28 != 0


def find_wrong_amounts(value: str, source: str) -> list:
    """
    번역·제목·요약에서 원문의 어떤 금액과도 맞지 않는 금액을 찾습니다. 통화가 같고 값이 같거나 줄여 쓴 값(_is_rounded)이면 맞는 것이다.
    :return: 걸린 곳 설명 목록 ("'120억 달러' (120억 달러를): 원문에 없는 금액"). 같은 설명은 한 번만. 없으면 []
    """
    if not isinstance(value, str) or not isinstance(source, str):
        return []
    read = _read_source(source)
    findings = []
    for amount in _read_korean(value):
        if all(read.has(number, amount.currency) for number in amount.values):
            continue
        start, end = amount.span
        while start > 0 and not value[start - 1].isspace():
            start -= 1
        while end < len(value) and not value[end].isspace():
            end += 1
        word = value[start:end]
        if len(word) > 30:
            word = word[:30] + "…"
        finding = f"'{value[slice(*amount.span)]}' ({word}): 원문에 없는 금액"
        if finding not in findings:
            findings.append(finding)
    return findings


# ============================================================
# 원문 금액의 한국어 표기
# ============================================================

def _format_number(value: Fraction) -> str:
    """1.6兆 -> "1조 6,000억", 2万5950 -> "2만 5,950", 0.01 -> "0.01" """
    parts = []
    for name in "조억만":
        count, value = divmod(value, _BIG_UNITS[name])
        if count:
            parts.append(f"{count:,}{name}")
    if value or not parts:
        parts.append(f"{float(value):,.10g}")
    return " ".join(parts)


def amount_guide(source: str) -> str:
    """
    원문에서 읽은 금액마다 한국어 표기를 적은 글 ("1209億ドル = 1,209억 달러; 2〜3兆円 = 2조~3조 엔"). 없으면 "".
    나라 이름 없는 元 은 어느 통화인지 알 수 없으므로 넣지 않는다.
    """
    if not isinstance(source, str):
        return ""
    pairs = {}
    for amount in _read_source(source).amounts:
        if amount.currency == "YUAN":
            continue
        original = _normalize(source[slice(*amount.span)])[0]
        pairs[original] = f"{'~'.join(map(_format_number, amount.values))} {_KO_NAMES[amount.currency]}"
    return "; ".join(f"{original} = {korean}" for original, korean in pairs.items())
