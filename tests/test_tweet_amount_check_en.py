import ast
import os
import site
import subprocess
import sys
import time

import pytest

src_path = os.path.dirname(__file__)
pjt_home_path = os.path.abspath(os.path.join(src_path, os.pardir))
site.addsitedir(pjt_home_path)

from src.services import tweet_amount_check_en as en
from src.services.tweet_quality_check import _finding_word


def wrong(value, source):
    """걸린 금액만"""
    return [finding.partition("' (")[0].strip("'") for finding in en.find_wrong_amounts(value, source)]


def guide(source):
    """원문에서 확실히 읽은 금액의 안내. 읽은 값을 확인하는 데 쓴다"""
    return en.amount_guide("", source)


# ------------------------------------------------------------------ 자릿수가 다른 금액

@pytest.mark.parametrize("value, source, amount, word, original", [
    # 2026-12-11 ~ 12-29 에 실제로 저장된 값
    ("미국 내 반도체 생산에 400억 달러를 투자", "committing more than $400 Billion to build chips", "400억 달러", "400억 달러를", "$400 Billion"),
    ("100억 달러 규모", "over US$100 billion in", "100억 달러", "100억 달러", "US$100 billion"),
    ("매출 7,260만 달러, 전년비 증가", "Revenue: $726M", "7,260만 달러", "7,260만 달러,", "$726M"),
    ("총 555만 달러가 들었다", "spent $555K so far", "555만 달러", "555만 달러가", "$555K"),
    ("75억 달러(※원문의 오기) 이상", "more than $750 million in cloud services", "75억 달러", "75억 달러(※원문의", "$750 million"),
    ("5천 달러짜리 로봇", "A $50,000 HUMANOID ROBOT", "5천 달러", "5천 달러짜리", "$50,000"),
    ("0.1억 달러의 수주", "adding $0.1B to backlog", "0.1억 달러", "0.1억 달러의", "$0.1B"),
    ("(40억~11억 달러)", "than modeled ($4–11B in cost savings)", "40억~11억 달러", "(40억~11억 달러)", "$4–11B"),
    ("MW당 500만 달러", "at $50M/MW", "500만 달러", "500만 달러", "$50M"),
    ("약 10억~2.5억 달러)와", "is ~$1B–$2.5B per GW", "10억~2.5억 달러", "10억~2.5억 달러)와", "$1B–$2.5B"),
    ("1억 2,500만 달러를", "for $1.25 billion", "1억 2,500만 달러", "1억 2,500만 달러를", "$1.25 billion"),
    ("현재의 10~11억 달러에서 1200억~1300억 달러로", "from about $10-11 billion to $120-130 billion, and",
     "10~11억 달러", "10~11억 달러에서", "$10-11 billion"),
    # 대만달러·엔·원은 실제 오류 사례가 없어 실제 글의 표기에 자릿수를 바꾼 값을 쓴다
    ("약 160억 대만달러를", "(NT$160 billion) overseas", "160억 대만달러", "160억 대만달러를", "NT$160 billion"),
    ("38억 8천만 타이완 달러를", "with TSMC at NT$38.8B.", "38억 8천만 타이완 달러", "38억 8천만 타이완 달러를", "NT$38.8B"),
    ("공장을 30억 엔에", "plant for ¥30 billion+ (US$195M)", "30억 엔", "30억 엔에", "¥30 billion+"),
    ("5년간 1,000억 엔을", "eyes JPY 1T in capacity", "1,000억 엔", "1,000억 엔을", "JPY 1T"),
    ("12조 원(900억 달러)", "₩120 trillion won (US$90 billion)", "12조 원", "12조 원(900억", "₩120 trillion won"),
    ("4조 7,500억 원을", "Samsung spent ₩47.5T and", "4조 7,500억 원", "4조 7,500억 원을", "₩47.5T"),
    ("1,200조 원을", "a 120 trillion won plan", "1,200조 원", "1,200조 원을", "120 trillion won"),
    # 수 뒤에 쓴 통화 이름
    ("5억 달러", "a 5 billion dollar deal", "5억 달러", "5억 달러", "5 billion dollar"),
    ("40억 엔", "less than 4 million yen a year, ¥40 billion", "40억 엔", "40억 엔", "¥40 billion"),
    ("50억 대만달러", "50 billion New Taiwan dollars", "50억 대만달러", "50억 대만달러", "50 billion New Taiwan dollars"),
    ("10~11억 엔", "10-11 billion yen", "10~11억 엔", "10~11억 엔", "10-11 billion yen"),
])
def test_find_wrong_amounts_describes_amount_word_and_original(value, source, amount, word, original):
    findings = en.find_wrong_amounts(value, source)
    assert findings == [f"'{amount}' ({word}): 원문의 {original} 과 자릿수가 다른 금액"]
    assert _finding_word(findings[0]) == word           # 품질 게이트가 낱말을 꺼내는 모양


@pytest.mark.parametrize("value, source, expected", [
    # 맞는 금액과 섞인 글에서는 틀린 것만
    ("470억 달러를 넘어 47억 달러 규모", "$47 billion", ["47억 달러"]),
    ("400억 달러, 7억 2,600만 달러, 50억 달러", "$400 Billion, $726M, $5B", ["400억 달러"]),
    ("50억 3,500만 달러(약 160억 대만달러) 이상", "US$5.035 billion (NT$160 billion)", ["160억 대만달러"]),
    ("5억 350만 달러(약 1,600억 대만달러) 이상", "US$5.035 billion (NT$160 billion)", ["5억 350만 달러"]),
    ("2조 엔(12억 4천만 달러)", "¥2 trillion (US$12.4 billion)", ["12억 4천만 달러"]),
    # 배수는 10배·100배와 그 역수까지, 원문 금액은 1,000 이상
    ("500만 달러, 5천만 달러, 5억 달러, 50만 달러, 5만 달러", "$5 million", ["5천만 달러", "5억 달러", "50만 달러", "5만 달러"]),
    ("50억 달러, 5천 달러", "$5 million", []),
    ("1만 달러", "$1,000", ["1만 달러"]), ("9,990달러", "$999", []), ("50달러", "$5", []),
    ("5천 엔, 5천 원, 5천 대만달러", "¥50,000, ₩50,000, NT$50,000", ["5천 엔", "5천 원", "5천 대만달러"]),
    # 부호와 + 는 읽지 않는다. 음수의 - 는 범위가 아니다
    ("100억 달러, 508만 달러", "$100+ billion, Free Cash Flow: -$50.8M YTD", ["100억 달러", "508만 달러"]),
    ("5억 달러", "$5B+ -$50.8M", ["5억 달러"]),
    # 범위와 나열의 한쪽만 틀린 것
    ("25억~300억 달러", "$25–30B", ["25억~300억 달러"]),
    ("100억~12억 달러", "$10 to $12 billion", ["100억~12억 달러"]),
    ("88억 달러, 8.8억 달러, 4.5억 달러", "$10.2/$10/$8.8/$6.7/$4.5B", ["8.8억 달러", "4.5억 달러"]),
    ("1만 5천~25만 대만달러", "NT$150,000–$250,000", ["1만 5천~25만 대만달러"]),
    # to 로 이어진 두 수는 앞 수에 단위가 있으면 따로 읽지만 둘 다 걸 근거다
    ("10억~120억 달러, 100억~12억 달러", "$10 billion to $12 billion", ["10억~120억 달러", "100억~12억 달러"]),
    ("300만 달러 올린 8,750만~8억 7,600만 달러", "by $30 million to $875M-$876M", ["300만 달러", "8,750만~8억 7,600만 달러"]),
    # 낱말 won 은 수에 단위나 쉼표가 있어야 걸 근거다. 없는 것이 함께 있어도 다른 원화 금액은 본다
    ("500원, 500억 원, 500만 원", "5,000 won, 5 billion won, 50K won", ["500원", "500억 원", "500만 원"]),
    ("5천 원", "in 2026 won more orders, KRW 50,000", ["5천 원"]), ("2만 280원", "₩2028", ["2만 280원"]),
    # 대상이 아닌 통화와 길이(mm)는 달러를 거는 데 영향이 없다
    ("400억 달러", "A$180M, €5 billion, $400 billion", ["400억 달러"]), ("3억 달러", "300 mm fabs cost $3 billion", ["3억 달러"]),
    # 느슨한 값이 늘어도 놓치지 않는 것: 용량·전력의 글자(MW·TB)와 "~당" 의 수는 금액으로 읽지 않는다
    ("MW당 500만 달러, 5억 달러", "at $50M/MW for the 500MW campus", ["500만 달러", "5억 달러"]),
    ("10조 달러, 6만 4천 달러", "10TB, 64KB, 5MW, $1 trillion, $640K", ["10조 달러", "6만 4천 달러"]),
    ("308만 달러", "$3.08 per 1M tokens, $30.8M", ["308만 달러"]),
    ("100만 달러", "$0.15 per million input tokens, $137 per one million, $3/million, $10M", ["100만 달러"]),
    ("100만 달러", "millions of users, $10M", ["100만 달러"]),
    # 사람 수는 금액으로 읽힐 수 없다 ($0.8M 을 "8만 달러" 로 옮긴 실제 글에 80,000+ employees 가 있다)
    ("8만 달러", "to 80,000+ employees. $0.8M ADBE", ["8만 달러"]),
    ("1억 달러, 100만 달러", "100 million users, a million customers, $1B, $10M", ["1억 달러", "100만 달러"]),
    # 수에 붙은 단위 낱말은 낱말로만 쓴 수(1 × 단위)가 아니다
    ("10억 달러, 100만 달러", "$10 billion, $10+ billion, $10 million, $10-plus billion, $10  million", ["10억 달러", "100만 달러"]),
    # 단위 없는 수와 단위 있는 수 사이에 다른 말이 있으면 단위를 함께 쓴 것이 아니다
    ("8억 9천만 달러", "EPS $0.89, revenue $8.9B", ["8억 9천만 달러"]), ("8억 9천만 달러", "EPS: $0.89. $8.9B in revenue", ["8억 9천만 달러"]),
    ("5억 달러", "$0.5 for a chip and $5B", ["5억 달러"]), ("5억 달러", "$0.5\n$5B", ["5억 달러"]), ("5억 달러", "$0.5: $5B", ["5억 달러"]),
    # 금액이 여럿인 글에서 틀린 하나만
    ("400억 달러, 7억 2,600만 달러, 1,000억 달러, 5조 달러, 100만 명", "$400 Billion, $726M, US$100 billion, $5 trillion in 2025 dollars, a million users",
     ["400억 달러"]),
    ("4,000억 달러, 7,260만 달러, 2천 달러, 20달러", "$400 Billion, $726M revenue, $20/$200/$2K plans", ["7,260만 달러"]),
    # 빗금 나열의 단위와 따로 읽은 두 수도 걸 근거다
    ("200달러, 5만 달러", "$2,000/$5K", ["200달러", "5만 달러"]), ("5천 달러, 1천만 달러", "$50,000/$1M ARR", ["5천 달러", "1천만 달러"]),
    ("5억~4억 달러", "$5B-$4B", ["5억~4억 달러"]), ("150달러", "from $1,500 to $800", ["150달러"]),
    ("150달러, 2만 5천 달러", "$1,500 to $2,500", ["150달러", "2만 5천 달러"]), ("150달러, 2만 5천 달러", "$1,500 to 2,500", ["150달러"]),
    # 연도 모양의 수와 다른 나라 달러가 있어도 나머지 달러는 본다
    ("5,000억 달러", "$5 trillion in 2025 dollars", ["5,000억 달러"]), ("400억 달러", "$5 billion Canadian dollars, $400 billion", ["400억 달러"]),
    ("400억 달러", "MXN $5 billion, EPS $(0.35), $400 billion", ["400억 달러"]),
    # 통화가 붙지 않은 수(연도·수량·URL 의 수·낱말로 쓴 수)는 값이 똑같을 때만 맞는 것으로 본다. 어림한 값으로는 보지 않는다
    ("2천 달러", "In 2025, a $20,000 robot", ["2천 달러"]), ("2,000달러", "launching in 2026 at $20K", ["2,000달러"]),
    ("1,900달러", "$19,000 in 1925", ["1,900달러"]), ("2,100달러", "$21,000 in 2099", ["2,100달러"]),
    ("2천 달러", "$20,000 on Dec 29, 2026", ["2천 달러"]), ("2천 달러", "$20,000 FY2026", ["2천 달러"]),
    ("2천 달러", "$20,000 https://x.com/a/status/2025", ["2천 달러"]), ("2,000엔, 2,000원", "¥20,000 and ₩20,000 in 2026", ["2,000엔", "2,000원"]),
    ("1,000억 달러", "$1B for Mistral 5 Nano (95B total, 7B active)", ["1,000억 달러"]),
    ("2천 달러", "$20,000 from 2025 to 2026", ["2천 달러"]), ("100억 달러", "$1B, 9.6 billion tons", ["100억 달러"]),
    ("5천 달러", "4 950 units, 4.95-thousand units, $50,000", ["5천 달러"]), ("500만 달러", "4.95-plus million units, $50 million", ["500만 달러"]),
    # 1,000 이상인 수는 떨어져 있는 뒤 수의 단위를 함께 쓰지 않는다
    ("500만 달러", "$5,000, $500K, $2M", ["500만 달러"]), ("50억 달러", "$5,000, $50 billion... $5,000, $500M", ["50억 달러"]),
    ("10억 달러", "$1,000, $2M, $10B", ["10억 달러"]),
    # 앞 수에 단위가 있으면 빗금은 분수가 아니다
    ("857만 달러", "$85.7M / 10M units", ["857만 달러"]), ("300만 달러", "$30M/10M users", ["300만 달러"]), ("5억 달러", "$5B/10B", ["5억 달러"]),
    # 사람 수와 사람 낱말 사이에 꾸미는 말이 한둘 있어도 사람 수다 ($3M 을 "3만 달러" 로 옮긴 실제 글에 30,000 construction workers 가 있다)
    ("3만 달러", "nearly 30,000 construction workers, $3M", ["3만 달러"]), ("1억 달러", "100M monthly users, $10M", ["1억 달러"]),
    ("1억 달러", "100M monthly active users, $10M", ["1억 달러"]), ("100만 달러", "$10M, a million active users", ["100만 달러"]),
    ("5만 달러", "50,000 full-time employees, $500,000", ["5만 달러"]),
    # 범위로 묶지 않은 사람 수는 걸 근거가 아니다
    ("1,000만 달러", "$20 to 100 million users", []), ("500만 달러", "$5-10M users, $50M", ["500만 달러"]),
    # 확실히 읽은 금액은 그 통화의 금액하고만 맞는 것으로 본다
    ("15만 달러", "NT$150,000, $15,000", ["15만 달러"]),
    # 전각 문자, 폭 없는 문자, 줄바꿈 없는 공백
    ("400억 달러", "＄400\u00a0billion", ["400억 달러"]), ("400억 달러", "$400\u2060 billion", ["400억 달러"]),
])
def test_find_wrong_amounts(value, source, expected):
    assert wrong(value, source) == expected


@pytest.mark.parametrize("value, source", [
    # 맞는 번역
    ("4,000억 달러, 1,000억 달러, 7억 2,600만 달러", "$400 Billion, US$100 billion, $726M"),
    ("55만 5천 달러, 7억 5천만 달러, 5만 달러, 1억 달러", "$555K, $750 million, $50,000, $0.1B"),
    ("40억~110억 달러, MW당 5,000만 달러, 10억~25억 달러", "$4–11B, $50M/MW, $1B–$2.5B"),
    ("12억 5,000만 달러, 100억~110억 달러에서 1200억~1300억 달러", "$1.25 billion, $10-11 billion to $120-130 billion"),
    ("1,600억 대만달러, 388억 타이완 달러, 300억 엔, 1조 엔", "NT$160 billion, NT$38.8B, ¥30 billion+, JPY 1T"),
    ("120조 원, 47조 5천억 원", "₩120 trillion won, ₩47.5T"), ("120조 원", "120 trillion won"),
    ("100억 대만달러", "NT$10 billion"), ("5억 달러, 50억 달러", "500 million USD, 5 billion USD"),
    # 범위와 나열. 앞 수는 단위를 함께 쓴 값과 단위 없는 값이 모두 맞다
    ("25만~100만 달러", "$0.25–1.0M"), ("10~10.5달러", "$10–10.5"), ("250억~300억 달러, 25달러", "$25–30B, $2,500"),
    ("100억~120억 달러", "$10 to $12 billion"), ("102억/100억/88억/67억/45억 달러", "$10.2/$10/$8.8/$6.7/$4.5B"),
    ("15만~25만 타이완 달러(약 4,530~7,550달러)", "NT$150,000–$250,000 (US$4,530–$7,550)"),
    ("37억 5천만~40억 달러", "$3.75B - $4 Billion"),
    # 단위를 함께 쓴 것인지 확실하지 않은 이음은 어느 쪽으로 읽어도 걸지 않는다
    ("10억~100억 달러", "between $1 and $10 billion"), ("10억~100억 달러", "$1B–$10"), ("10억, 100억 달러", "$1 or $10 billion"),
    ("300억~3,000억 달러", "$300 to $30 billion"), ("5만~50만 달러", "$50,000 to 500,000"),
    ("10억~100억 달러, 100억 달러", "1/10bn, $1/10bn, $10 billion"),
    ("500달러에서 100만 달러로, 5,000달러에서 1,000만 달러로", "from $500 to $1 million, $5,000 to $10 million"),
    ("10억 달러에서 100억 달러로", "from $1 B to $10 billion"), ("500만 달러, 5억 달러", "$5 mil, $0.5bln, $50 million"),
    # to 로 갈라 읽은 두 수 중 통화를 쓰지 않은 쪽
    ("100억~1,000억 달러", "10B to 100B dollars"), ("100억~1,000억 엔", "10 billion to 100 billion yen"),
    ("100억~1,000억 달러", "$10B to 100B"), ("100억~1,000억 달러", "$10 billion to 100 billion"), ("100억~1,000억 달러", "10B to $100B"),
    # 원문의 수는 통화가 없거나 네 통화 밖이어도 그 값을 맞는 것으로 본다
    ("50억, 100억 달러, 500억 달러", "$5B, 10B, 50B"), ("20억 달러에서 200억 달러로", "$2B -> 20B"), ("20억 달러, 200억 달러", "$2B vs 20B"),
    ("2,000~3,000달러, 2만 달러", "2,000 to 3,000 dollars, $20,000"), ("100억~1,000억 달러", "10B-$100B"), ("100억 달러, 1,000억 달러", "10B and $100B"),
    ("5만 달러", "50,000 in 2025, $500,000 in 2026"), ("5만 달러", "50K, $500,000"), ("5억 달러", "500MM, $5 billion"),
    ("50억 달러", "A$5 billion, US$50 billion"), ("50억 달러", "CAD 5 billion, US$50 billion"), ("400억 달러", "HK$40 billion, $400 billion"),
    ("50억 달러", "$US5B, $50B"), ("50억 달러", "💲5B, $50B"), ("50억~100억 달러", "A$5-10 billion, $50 billion, $100 billion"),
    ("2,025달러", "from 2025 to 2026, $20,250"), ("2,025달러", "raised in 2025 to $9,000, $20,250"), ("10억 달러", "1B to 2B euros, $10 billion"),
    ("2만 260원", "KRW 2026"), ("2만 260원", "2026 KRW"), ("2,026달러", "USD 2026 outlook, $20,260"),
    # 단위 없는 수는 이어지는 수의 단위를 함께 쓴 값도 맞는 것으로 본다
    ("50억, 100억, 500억 달러", "$5, $10, and $50 billion, $100 billion"), ("50억 달러, 500억 달러", "$5 vs $50 billion"),
    ("50억 달러, 500억 달러", "$5 vs. $50 billion"),
    ("50억 달러에서 500억 달러로", "$5 → $50B"), ("50억~500억 달러", "$5 to about $50 billion"), ("50억~500억 달러", "$5-to-$50B"),
    ("50억~500억 달러", "$5--$50B"), ("50억, 500억 달러", "$5 & $50B"), ("50억, 500억 달러", "$5, then $50 billion"),
    ("50억~500억 달러", "$5-to-50 billion, $500 billion"),
    ("50억~500억 달러", "$5…$50B"), ("50억~500억 달러", "$5…50B, $500B"), ("20억 달러, 200억 달러", "$2B…20B"), ("50억~500억 달러", "$5 to as much as $50 billion"),
    ("50억, 60억, 500억 달러", "$5, 6, and 50 billion, $500 billion, $600 billion"),
    # 수 바로 뒤에 오는 단위
    ("50억 달러", "$5-plus billion, $50 billion"), ("50억 달러", "$5ish billion, $50 billion"), ("50억 달러", "$5-ish billion, $50 billion"),
    ("50억 달러", "$5  billion, $50 billion"), ("50억 달러", "$5\nbillion, $50 billion"), ("55억 달러", "$5½ billion, $55 billion"),
    ("55억 달러", "$5½B, $55 billion"),
    ("50억 달러", "$5BUSD, $50 billion"), ("50억 달러", "$5Bs, $50 billion"), ("50억 달러", "$5-B, $50 billion"),
    ("50억~60억 달러", "$5-6-plus billion, $50B, $60B"),
    ("500만 달러", "Net loss of $(5.0) million, $50 million"),
    # 숫자 없이 낱말로 쓴 수
    ("50만 달러, 500만 달러", "half a million, $5M"), ("50만 달러", "a half-million, $5M"), ("100만 달러", "one million, $10M"),
    ("100만 달러", "a cool million, $10M"),
    ("100만 달러", "a million, $10M"), ("50억 달러", "five billion in 2025, $50 billion"), ("50억 달러", "five-billion, $50 billion"),
    ("1조 달러 클럽, 1,000억 달러", "the trillion club; $100B"),
    # 드문 표기
    ("5만 달러", "$50 grand, $500,000"), ("5만 달러", "$50.000, $500,000"), ("5만 달러", "$50 000, $500,000"), ("50억 달러", "$5 000 000 000, $50B"),
    ("50억 달러", "$5'000'000'000, $50B"), ("50억 달러", "$(5B), $50B"), ("50억 달러", "$-5B, $50B"), ("50억 달러", "$~5B, $50B"), ("50억 달러", "USD ~5B, $50B"),
    ("50억 달러", "USD: 5B, $50B"), ("50억 달러", "5$B, $50B"), ("50억 달러", "$(5)B, $50B"), ("5억 달러", "$1/2 billion, $5 billion"),
    ("50억 달러", "$5 thousand million, $50B"), ("50억 달러", "5 thousand million, $50B"),
    # 빗금 나열은 단위를 함께 쓴 것으로도, 따로 쓴 것으로도 맞다
    ("20달러/200달러/2,000달러, 2만/20만 달러", "$20/$200/$2K plans"), ("2,000달러/5,000달러, 200만 달러", "$2,000/$5K, $20 million"),
    ("2만 5천/15만 달러, 25달러", "$25/$150K, $250,000"),
    # 앞의 통화를 이어 쓴 것일 수 있는 $
    ("2만 5천 달러, 25만 대만달러", "from NT$150,000 to $250,000"), ("50억 달러", "NT$6 billion-$5 billion, $500 million"),
    # 통화가 붙지 않은 수도 값이 똑같으면 맞는 것으로 본다. 연도와 똑같은 값은 놓친다
    ("2,026달러", "$20,260 in 2026"), ("5천 달러", "5,000 to hire, $50,000"), ("49억 5천만 달러", "$1B, 4.95B, $49.5B"),
    # 사이의 말이 전치사·접속사·관사이면 사람 수가 아니다
    ("500만 달러", "5 million to hire engineers, $50M"), ("500만 달러", "5 million for new employees, $50M"),
    ("500만 달러", "5 million from 200 customers, $50M"), ("500만 달러", "5 million funding to developers, $50M"),
    ("100만 달러", "a million for developers, $10M"), ("500만 달러", "5 million per the staff, $50M"),
    # 1,000 이상인 수도 줄표로 바로 이어지면 단위를 함께 쓴 값이 맞는 것이고, 사이에 낀 것은 그 앞의 수를 가리지 않는다
    ("12억~15억 달러", "$1,200-1,500 million, $12 billion, $150M"), ("50억 달러", "$5, $1,200, and $50 billion"),
    # 토큰 수의 단위는 금액의 단위가 아닐 수 있다. 어느 쪽으로 읽어도 걸지 않는다
    ("300만 달러/1,500만 달러, 3달러/15달러", "$3/$15M tokens, $30M, $150M, $1,500"), ("1천만 달러", "$10M token sale, $100M"),
    ("1천만 달러", "$5 to 10 million tokens, $100M"),
    # 주당순이익과 매출을 빗금으로 이은 것, 달러 환산값을 빗금으로 이은 것
    ("2.10달러/85억 달러, 21억 달러", "EPS/Rev $2.10/$8.5B, $210M"), ("1,600억 대만달러/50억 달러", "NT$160 billion/$5 billion, $500 million"),
    ("3만 2,000대만달러/1,000달러", "NT$32,000/$1,000, $10,000"), ("50억 대만달러", "NT$160 billion/$5 billion, NT$50 billion"),
    # 길이의 mm 가 아니라 백만인 mm
    ("500만~1,000만 달러", "$5-10mm, $50M"),
    # 어림수
    ("약 50억 달러", "A$4.95B, $50 billion"), ("약 50억 달러", "$4.95-plus billion, $50 billion"), ("약 50억 달러", "$4.95, $10 and $50 billion"),
    ("약 100억 달러", "$10.2B, $100 billion"), ("약 100억 달러", "$9.6B, $100 billion"), ("약 1조 엔", "¥0.98 trillion"),
    # 읽지 못한 표기가 있는 통화
    ("400억 달러", "$400 billion, about a dollar"), ("400억 달러", "$400 billion, 98 cents each"),
    ("400억 달러", "$400 billion, a few bucks"), ("400억 달러", "$400 billion, billions of dollars"),
    ("30억 엔", "¥30 billion, trillions of yen"), ("12조 원", "₩120 trillion, billions of won"),
    ("12조 원", "₩120 trillion, over a trillion won"), ("16억 대만달러", "NT$16 billion, paid in NT dollars"),
    ("15억 달러", "$1,5 billion, $15 billion"), ("400억 달러", "$400 billion, c$40"), ("400억 달러", f"$400 billion, ${'1' * 5000}"),
    # 통화가 바뀐 값
    ("10억 달러", "NT$10 billion"), ("40억 엔", "$4 billion"), ("12조 엔", "₩120 trillion won"),
    ("160억 달러", "US$5.035 billion (NT$160 billion)"),
    # 통화 없이 쓴 수, 금액이 아닌 것
    ("226억 달러", "US22.6 billion, $2.26 billion"), ("2만 2천 달러, 8만 4천 달러", "I paid 22K to CA, 84K to feds"),
    ("2억 달러", "$NVDA $TSM 20"), ("5파운드, 50파운드", "weighs 50 pounds, $50,000"), ("400억", "$400 billion"),
    # 원문에 그 통화의 금액이 없는 환산값
    ("9,000만 달러(약 1,200억 원)", "raised $90 million"), ("86억 달러(약 12조 원)", "worth $8.6 billion"),
    # 위안일 수 있는 ¥
    ("5억 엔", "¥5 billion, or 5 billion yuan"), ("5억 엔", "¥5 billion (RMB)"),
    # won 은 수 바로 뒤에 올 때만 통화다
    ("50억 달러, 5억 원", "won a $5 billion contract"), ("20만 원", "in 2,000 won a contract"), ("5만 원", "GPT 5000 won't help"),
    # 단위도 쉼표도 없는 수 뒤의 won 은 동사일 수 있어 걸 근거가 아니지만, 그 값은 맞는 것으로 본다
    ("2만 260원", "in 2026 won more orders"), ("5천 원", "a 50000 won ticket"), ("5,000원, 5만 원", "5000 won, KRW 50,000"),
    ("2,000~3,000원", "2000-3000 won, KRW 20,000, KRW 30,000"), ("5,000~6,000원", "5,000–6000 won, KRW 60,000"),
    # 네 통화 밖의 표기
    ("4억 달러", "HK$40 billion"), ("4억 달러", "A$40 billion, AU$4B"), ("4억 달러", "C$40 billion, CA$4B"),
    ("4억 달러", "S$40 billion, SG$4B"), ("4억 달러", "€40 billion, £4B"), ("4억 달러", "$40 billion CAD"),
    ("4억 엔", "CN¥40 billion"), ("4억 엔, 4억 달러", "RMB 40 billion, CNY 4B"), ("4억 달러", "HK$4–$40 billion"),
    # 한국어·중국어 원문
    ("3억 달러, 30억 달러", "매출은 3억 달러, 투자는 $30B"), ("3천만 달러", "3천만 달러, $300M"), ("5천 달러", "5천 달러, $50,000"),
    ("300억 달러", "投資30億美元，$3B"), ("30억 달러", "投资300亿美元，$30B"), ("5억 달러", "$5억, $50억"),
    # 잡지 않기로 한 것: 숫자가 바뀐 값, 단위 순서가 틀린 값, 줄여 쓰면서 자릿수까지 틀린 값
    ("9억 9,100만 달러", "$909.1M"), ("1만 9,500만 달러", "$195M"), ("63억 달러", "$63.6B"),
    ("금액이 없는 글", "$400 Billion"), ("400억 달러", "no amounts here"), ("", ""),
])
def test_find_wrong_amounts_keeps_right_or_uncertain_values(value, source):
    assert en.find_wrong_amounts(value, source) == []


def test_find_wrong_amounts_reports_same_place_once_and_shortens_word():
    source = "$400 billion"
    assert en.find_wrong_amounts("수출 400억 달러를 기록, 400억 달러를 넘어", source) == [
        "'400억 달러' (400억 달러를): 원문의 $400 billion 과 자릿수가 다른 금액"]
    assert en.find_wrong_amounts("수출 400억 달러를 기록, 400억 달러가 넘어", source) == [
        "'400억 달러' (400억 달러를): 원문의 $400 billion 과 자릿수가 다른 금액",
        "'400억 달러' (400억 달러가): 원문의 $400 billion 과 자릿수가 다른 금액"]
    word = "【속보】삼성전자·TSMC·인텔·마이크론(합계:400억 달러"
    assert _finding_word(en.find_wrong_amounts(f"오늘 {word})", source)[0]) == word[:30] + "…"
    # 범위의 두 값이 서로 다른 원문 금액과 어긋나도 한 곳이므로 설명은 하나다
    assert en.find_wrong_amounts("4억~5억 달러", "$4 billion, later $5 billion") == [
        "'4억~5억 달러' (4억~5억 달러): 원문의 $4 billion 과 자릿수가 다른 금액"]
    # 기준이 될 원문 금액이 둘이면 10배 차이인 것을 적는다
    assert en.find_wrong_amounts("4억 달러", "$40 billion, $4 billion") == [
        "'4억 달러' (4억 달러): 원문의 $4 billion 과 자릿수가 다른 금액"]


@pytest.mark.parametrize("value, source", [(None, "$400 billion"), ("400억 달러", None), (400, "$400 billion"), ("400억 달러", 400)])
def test_not_string(value, source):
    assert en.find_wrong_amounts(value, source) == []
    assert en.amount_guide(value, source) == ""


# ------------------------------------------------------------------ 원문 금액 읽기와 한국어 표기

@pytest.mark.parametrize("source, expected", [
    ("$400 Billion, $726M, $555K", "$400 Billion = 4,000억 달러; $726M = 7억 2,600만 달러; $555K = 55만 5,000 달러"),
    ("NT$160 billion ¥30 billion ₩47.5T", "NT$160 billion = 1,600억 대만달러; ¥30 billion = 300억 엔; ₩47.5T = 47조 5,000억 원"),
    # 낱말 단위와 줄임, 대소문자, 붙여 쓴 것과 - 로 이은 것
    ("$3trn, $3 tn, $2bn, $2 mn, $2 mln, $5MM, $5 thousand", "$3trn = 3조 달러; $3 tn = 3조 달러; $2bn = 20억 달러; $2 mn = 200만 달러; "
     "$2 mln = 200만 달러; $5MM = 500만 달러; $5 thousand = 5,000 달러"),
    ("$5 BİLLİON, $6 mıllıon, a BİLLİON, fıve mıllıon", "$5 BİLLİON = 50억 달러; $6 mıllıon = 600만 달러"),
    ("$8b, $1.5t, $250k, $5-billion, $5 millions", "$8b = 80억 달러; $1.5t = 1조 5,000억 달러; $250k = 25만 달러; $5-billion = 50억 달러; "
     "$5 millions = 500만 달러"),
    # 글자 단위는 수에 붙고 뒤에 글자·숫자가 없을 때만 단위다
    ("$5,000 B, $6,000Bcf, $7,000M2, $80M/MW", "$5,000 = 5,000 달러; $6,000 = 6,000 달러; $7,000 = 7,000 달러; $80M = 8,000만 달러"),
    # 통화 표기
    ("US$1B, US $2B, USD 3B, USD4B, 5 billion dollars, 6 million USD", "US$1B = 10억 달러; US $2B = 20억 달러; USD 3B = 30억 달러; "
     "USD4B = 40억 달러; 5 billion dollars = 50억 달러; 6 million USD = 600만 달러"),
    ("NTD 1B, TWD 2B, 3 billion NT dollars, 4 billion NTD, $5 billion TWD", "NTD 1B = 10억 대만달러; TWD 2B = 20억 대만달러; "
     "3 billion NT dollars = 30억 대만달러; 4 billion NTD = 40억 대만달러; $5 billion TWD = 50억 대만달러"),
    ("JP¥1B, JPY 2B, 4 million yen, ¥5 billion yen", "JP¥1B = 10억 엔; JPY 2B = 20억 엔; 4 million yen = 400만 엔; ¥5 billion yen = 50억 엔"),
    ("KRW 1T, ₩2T, 3 trillion won, a 4-trillion-won plan", "KRW 1T = 1조 원; ₩2T = 2조 원; 3 trillion won = 3조 원; 4-trillion-won = 4조 원"),
    ("in 2026 USD 5 billion", "USD 5 billion = 50억 달러"),
    ("the $5 billion won by SpaceX", "$5 billion = 50억 달러"),
    # 범위는 ~, 빗금 나열은 / 로 잇는다
    ("$4–11B, $1B–$2.5B, $10 to $12 billion, $10-11 billion", "$4–11B = 40억~110억 달러; $1B–$2.5B = 10억~25억 달러; "
     "$10 to $12 billion = 100억~120억 달러; $10-11 billion = 100억~110억 달러"),
    ("$10.2/$10/$8.8/$6.7/$4.5B", "$10.2/$10/$8.8/$6.7/$4.5B = 102억/100억/88억/67억/45억 달러"),
    ("NT$150,000–$250,000 (US$4,530–$7,550)", "NT$150,000–$250,000 = 15만~25만 대만달러; US$4,530–$7,550 = 4,530~7,550 달러"),
    ("$10-11 billion to $120-130 billion", "$10-11 billion = 100억~110억 달러; $120-130 billion = 1,200억~1,300억 달러"),
    ("₩1–₩2 trillion won", "₩1–₩2 trillion won = 1조~2조 원"),
    # 한 표기가 아닌 것: 단위당 값, 작아지는 범위, 통화가 다른 것, 빈칸이 있는 줄표 뒤의 통화 없는 수
    ("$3,000/1M tokens, $0.50/1M tokens", "$3,000 = 3,000 달러"), ("between $1 and $10 billion", "$10 billion = 100억 달러"),
    ("$1B-$2B to $3B-$4B", "$1B-$2B = 10억~20억 달러; $3B-$4B = 30억~40억 달러"),
    ("$5,000 to $1 million", "$5,000 = 5,000 달러; $1 million = 100만 달러"),
    ("$5B/¥700B", "$5B = 50억 달러; ¥700B = 7,000억 엔"), ("$1,500 - 2026 target", "$1,500 = 1,500 달러"),
    # to 앞의 수에 단위가 있으면 범위가 아니라 "~만큼 올려 ~로" 일 수 있다. 줄표와 빗금은 단위가 있어도 한 표기다
    ("raised its forecast by $30 million to $875M-$876M", "$30 million = 3,000만 달러; $875M-$876M = 8억 7,500만~8억 7,600만 달러"),
    ("$10 billion to $12 billion, ₩1 trillion to ₩2 trillion", "$10 billion = 100억 달러; $12 billion = 120억 달러; "
     "₩1 trillion = 1조 원; ₩2 trillion = 2조 원"),
    ("$10 to 12 billion, $10 billion–$12 billion, $1B/$2B", "$10 to 12 billion = 100억~120억 달러; "
     "$10 billion–$12 billion = 100억~120억 달러; $1B/$2B = 10억/20억 달러"),
    # 낱말 won 은 수에 단위나 쉼표가 있을 때만 금액이다. 통화 부호·코드를 쓴 것은 없어도 금액이다
    ("in 2026 won more orders, a 50000 won ticket, 2000-3000 won", ""),
    ("5,000 won, 5K won, 5 billion won, 5-6 trillion won", "5,000 won = 5,000 원; 5K won = 5,000 원; 5 billion won = 50억 원; "
     "5-6 trillion won = 5조~6조 원"),
    ("₩2028, ₩2029 won, KRW 5000", "₩2028 = 2,028 원; ₩2029 won = 2,029 원; KRW 5000 = 5,000 원"),
    # 통화가 낱말·코드로만 붙은 1900 ~ 2099 는 연도일 수 있다. 부호가 붙거나 단위·쉼표·소수점이 있으면 금액이다
    ("KRW 2026, 2027 KRW, USD 2026 outlook, JPY 2026 forecast, NTD 2026, TWD 1999", ""),
    ("$5 trillion in 2025 dollars", "$5 trillion = 5조 달러"), ("costs $10 billion (2024 dollars)", "$10 billion = 100억 달러"),
    ("Revenue in 2026 USD: 5B", ""),
    ("$2026, US$2026, NT$2026, ¥2026", "$2026 = 2,026 달러; US$2026 = 2,026 달러; NT$2026 = 2,026 대만달러; ¥2026 = 2,026 엔"),
    ("USD 50000, USD 2,026, 2026.5 dollars, 1899 yen, 2100 yen, USD 2026 million", "USD 50000 = 5만 달러; USD 2,026 = 2,026 달러; "
     "2026.5 dollars = 2,026.5 달러; 1899 yen = 1,899 엔; 2100 yen = 2,100 엔; USD 2026 million = 20억 2,600만 달러"),
    ("USD 2000-2050 million", "USD 2000-2050 million = 20억~20억 5,000만 달러"), ("JPY 2025-2026, USD 2025 to 2026", ""),
    ("$1,500-2026 model, $1,500 to 2026", "$1,500 = 1,500 달러"),
    ("$1,500-2,026, $1500-$2026", "$1,500-2,026 = 1,500~2,026 달러; $1500-$2026 = 1,500~2,026 달러"),
    # 빗금 나열은 단위를 함께 쓴 것이 확실할 때만 한 표기다: 단위 없는 수가 모두 1,000 미만이고 수의 크기가 서로 10배 안쪽이며 단위가 K 가 아닐 때
    ("$20/$200/$2K plans", "$2K = 2,000 달러"), ("$50,000/$1M ARR", "$50,000 = 5만 달러; $1M = 100만 달러"),
    ("$2,000/$5K", "$2,000 = 2,000 달러; $5K = 5,000 달러"),
    ("$1,500 / $2K", "$1,500 = 1,500 달러; $2K = 2,000 달러"), ("$100,000/$0.5M", "$100,000 = 10만 달러; $0.5M = 50만 달러"),
    ("$1,000/$2,000/$5K", "$1,000 = 1,000 달러; $2,000 = 2,000 달러; $5K = 5,000 달러"), ("$20/$3K, $25/$150K", "$3K = 3,000 달러; $150K = 15만 달러"),
    ("$5/$50B, $0/$5B", "$50B = 500억 달러; $5B = 50억 달러"), ("$6/$50B, $900/$1,200M", "$6/$50B = 60억/500억 달러; $900/$1,200M = 9억/12억 달러"),
    ("$1,000/$2,000, $5B/$4B", "$1,000/$2,000 = 1,000/2,000 달러; $5B/$4B = 50억/40억 달러"),
    # 줄표 범위는 커질 때만 한 표기다
    ("$5B-$4B, $5B-$5B, $50K-$40K", "$5B = 50억 달러; $4B = 40억 달러; $50K = 5만 달러; $40K = 4만 달러"),
    ("from $50,000-$30,000", "$50,000 = 5만 달러; $30,000 = 3만 달러"),
    ("$5,000 – $6,000, $5,000–6,000", "$5,000 – $6,000 = 5,000~6,000 달러; $5,000–6,000 = 5,000~6,000 달러"),
    # to 는 앞 수가 뒤 수의 단위를 함께 쓸 때만 범위다. 단위가 없으면 "~에서 ~로" 나 "~에게" 일 수 있다
    ("from $1,500 to $800", "$1,500 = 1,500 달러"), ("$1,500 to $2,500", "$1,500 = 1,500 달러; $2,500 = 2,500 달러"),
    ("$1,500 to 2,500, $5,000 to 4,000", "$1,500 = 1,500 달러; $5,000 = 5,000 달러"),
    ("gave $1,000 to 5,000 families", "$1,000 = 1,000 달러"), ("$10,000 to 20,000 GPUs", "$10,000 = 1만 달러"),
    ("paid $1,000 to 50,000 employees", "$1,000 = 1,000 달러"),
    ("USD 1,500 to 2,500, 2,000 to 3,000 dollars", "USD 1,500 = 1,500 달러; 3,000 dollars = 3,000 달러"),
    # 통화가 다른 두 수의 뒤가 $ 뿐이면 앞의 통화를 이어 쓴 것인지 알 수 없다. 범위(NT$150,000–$250,000)는 앞의 통화를 따른다
    ("from NT$150,000 to $250,000", "NT$150,000 = 15만 대만달러"), ("NT$6 billion to $7 billion-$8 billion", "NT$6 billion = 60억 대만달러"),
    ("US$5 billion to $6 billion", "US$5 billion = 50억 달러; $6 billion = 60억 달러"),
    # 빗금 뒤의 $ 는 앞의 통화를 따르지 않는다. 달러 환산값일 수 있다. 통화가 같거나 줄표 범위면 한 표기다
    ("NT$160 billion/$5 billion", "NT$160 billion = 1,600억 대만달러"), ("NT$32,000/$1,000", "NT$32,000 = 3만 2,000 대만달러"),
    ("NT$160 billion/$5 billion/$6 billion", "NT$160 billion = 1,600억 대만달러"), ("HK$50B/$6.4B, CN¥5B/¥6B", ""),
    ("US$5/$6 billion, NT$5B/NT$6B", "US$5/$6 billion = 50억/60억 달러; NT$5B/NT$6B = 50억/60억 대만달러"),
    # 센트까지 적은 수는 빗금 뒤의 단위를 함께 쓰지 않는다. 줄표 범위는 그대로다
    ("EPS/Rev $2.10/$8.5B", "$8.5B = 85억 달러"), ("$0.89/$1.2/$8.9 billion", "$8.9 billion = 89억 달러"),
    ("$2.1/$8.5B, $2.10B/$8.5B", "$2.1/$8.5B = 21억/85억 달러; $2.10B/$8.5B = 21억/85억 달러"),
    ("$3.75-$4.25 billion, $1.25 to 1.50 billion", "$3.75-$4.25 billion = 37억 5,000만~42억 5,000만 달러; $1.25 to 1.50 billion = 12억 5,000만~15억 달러"),
    # 사람 수와 토큰 수는 금액 범위의 뒤 수가 아니다. 단위 뒤에 tokens 가 오면 통화가 붙어 있어도 확실한 값이 아니다
    ("$20 to 100 million users, $5-10M users, $500-2,000 employees, $5 – 10 million new customers", ""),
    ("$1,500-2,500 seasonal workers", "$1,500 = 1,500 달러"), ("$5-10 million to hire engineers", "$5-10 million = 500만~1,000만 달러"),
    ("$5-10mm", "$5-10mm = 500만~1,000만 달러"),
    ("$3/$15M tokens, $3/$15 million tokens, $2-$12M tokens, $15M-token, $5-10M tokens, $0.50 to 1M tokens, $2/$8M tok", ""),
    ("$15M Tokyo office, $5,000 tokens", "$15M = 1,500만 달러; $5,000 = 5,000 달러"),
    # 네 통화 밖의 달러와 겹친 단위
    ("NZD $5 billion, MXN $5 billion, $5 billion MXN, CHF $5 billion, $5 billion BRL", ""),
    ("$5 billion Canadian dollars, $5 billion Hong Kong dollars, $5 billion Australian dollars, $5 billion Singapore dollars, $5B New Zealand dollars", ""),
    ("EPS $5,000, ARR $10M, IPO $5B, AI $6 billion", "$5,000 = 5,000 달러; $10M = 1,000만 달러; $5B = 50억 달러; $6 billion = 60억 달러"),
    ("$5 thousand million, $5 million billion", ""),
    # 느슨한 값은 넣지 않는다
    ("half a million, 50,000, 10B, $5-plus billion, $50 grand, $5, $10, and 50 billion", ""),
    # 1,000 미만은 넣지 않는다. 범위는 한쪽이라도 1,000 이상이면 넣는다
    ("$0.35, $5, $999, $1,000", "$1,000 = 1,000 달러"), ("$500–1,500", "$500–1,500 = 500~1,500 달러"),
    # 같은 표기는 한 번만
    ("$5B, $6B, $5B", "$5B = 50억 달러; $6B = 60억 달러"),
    # 확실하지 않은 것과 대상이 아닌 것은 넣지 않는다
    ("22.6 billion, 22K, $NVDA, HK$5 billion, €5–10 billion, $5 billion HKD, billions of dollars", ""),
    ("¥5 billion, 5 billion yuan", ""), ("$1,5 billion", ""), ("", ""),
])
def test_amount_guide(source, expected):
    assert guide(source) == expected


def test_amount_guide_puts_original_of_wrong_amount_first():
    source = "$5B in 2025, $6B in 2026, $400 billion by 2030, NT$70 billion"
    assert en.amount_guide("70억 대만달러, 400억 달러", source) == (
        "NT$70 billion = 700억 대만달러; $400 billion = 4,000억 달러; $5B = 50억 달러; $6B = 60억 달러")
    assert en.amount_guide("4,000억 달러", source).startswith("$5B = 50억 달러; ")
    # 범위의 두 값이 다른 원문 금액과 어긋나면 둘 다 앞에 적는다
    assert en.amount_guide("6억~400억 달러", source).startswith("$6B = 60억 달러; $400 billion = 4,000억 달러; $5B")


def test_amount_guide_has_at_most_20_notations():
    source = " ".join(f"${number} billion" for number in range(101, 131))
    entries = en.amount_guide("130억 달러", source).split("; ")
    assert len(entries) == 20
    assert entries[:2] == ["$130 billion = 1,300억 달러", "$101 billion = 1,010억 달러"]
    assert entries[-1] == "$119 billion = 1,190억 달러"
    # 길게 이어진 수는 한 표기로 읽지 않는다
    assert max(entry.count("~") for entry in guide("-".join(f"${number}" for number in range(1000, 1100))).split("; ")) == 9


@pytest.mark.parametrize("source", ["no amounts here", "", "$5, $0.35 and ¥999", "HK$5 billion, 22.6 billion, in 2026 won more orders"])
def test_korean_amounts_are_not_read_without_original_amount(monkeypatch, source):
    """원문에 걸 근거(1,000 이상의 확실한 금액)가 없으면 번역의 금액을 읽지 않는다. 읽는 함수가 긴 글에서 느리거나 예외를 낼 수 있다"""
    monkeypatch.setattr(en.tweet_amount_check, "_read_korean", lambda value: pytest.fail("번역의 금액을 읽었다"))
    for value in ("400억 달러", "1억 " * 5_000, "1" * 5_000 + " 달러"):
        assert en.find_wrong_amounts(value, source) == []
        assert en.amount_guide(value, source) == ""


@pytest.mark.parametrize("source", ["$1,000", "$5, later ₩5 trillion", "$500–1,500"])
def test_korean_amounts_are_read_with_original_amount(monkeypatch, source):
    values = []
    monkeypatch.setattr(en.tweet_amount_check, "_read_korean", lambda value: values.append(value) or [])
    assert en.find_wrong_amounts("400억 달러", source) == []
    assert en.amount_guide("300억 달러", source) == guide(source) != ""
    assert values == ["400억 달러", "300억 달러", ""]


# ------------------------------------------------------------------ 지표 이름의 Dollar

@pytest.mark.parametrize("metric", [
    # 저장된 글에 있는 꼴
    "Dollar-Based Net Retention", "Dollar-Based Net Retention Rate", "Dollar-Based Net Expansion Rate", "Dollar-Based NRR (Total)",
    "LTM Subscription & Telecom Dollar-Based Retention Rate", "Net Dollar Retention", "Net Dollar Retention (>$10K ARR)",
    "Enterprise Net Dollar Expansion Rate", "Annual Dollar Retention", "net dollar-based retention rate", "dollar-based gross and net retention rates",
    # 줄이지 않은 이름, 총유지율, 줄표를 다르게 쓴 것
    "Dollar-Based Net Revenue Retention", "Dollar-Based GRR", "Gross Dollar Retention", "Dollar Based Net Retention",
    "Dollar\u2011Based Net Retention", "NET-DOLLAR RETENTION", "Net-Dollar-Retention", "Dollar-Based Net-Retention",
])
def test_dollar_in_metric_name_does_not_hide_wrong_amounts(metric):
    """지표 이름의 Dollar 는 읽지 못한 금액 표기가 아니다. 지표 이름이 있는 글에서도 틀린 달러 금액을 찾는다"""
    assert wrong("1,272만 달러, 13억 5천만 달러, 114%", f"Revenue: $135M\n {metric}: 114%\n Share Repurchases: $127.2M") == [
        "1,272만 달러", "13억 5천만 달러"]
    assert wrong("1억 2,720만 달러, 1억 3,500만 달러, 114%", f"Revenue: $135M\n {metric}: 114%\n Share Repurchases: $127.2M") == []


@pytest.mark.parametrize("value, source, amount, original", [
    # 2026-10-29 와 11-04 에 실제로 저장된 값
    ("자사주 매입: 1,272만 달러", "Other Q3 Metrics:\n Dollar-Based Net Expansion Rate: 114%\n Non-GAAP Net Income: $266.9M (Est. $233M) \n\n"
     "Capital Return:\n Share Repurchases: $127.2M", "1,272만 달러", "$127.2M"),
    ("1억 5,800만 달러 ~ 1억 6,300만 달러 (예상치 1,350만 달러)", " Non-GAAP Oper Income: $158M-$163M (Est. $135M) \n\nOther Q3 Metrics:\n"
     " Net Dollar Retention Rate: 131%\n >$10K ARR Customers: 16,566", "1,350만 달러", "$135M"),
])
def test_stored_wrong_amounts_with_metric_name(value, source, amount, original):
    findings = en.find_wrong_amounts(value, source)
    assert len(findings) == 1
    assert findings[0].startswith(f"'{amount}' (") and findings[0].endswith(f"원문의 {original} 과 자릿수가 다른 금액")


@pytest.mark.parametrize("unread", [
    # 수를 숫자로 쓰지 않은 달러
    "millions of dollars", "a few dollars", "a single dollar", "a multi-billion dollar deal", "half a million dollars", "a few bucks", "98 cents each",
    # 지표 이름의 낱말이 금액 뒤에 온 것
    "a multi-million dollar retention bonus", "a multi-billion dollar expansion", "millions of dollars retention", "tens of millions of net dollars",
    "a multi-million dollar-based expansion", "a fifty million dollar-based expansion program", "a billion-dollar-based expansion",
    "fifty thousand dollar-based retention", "five hundred dollar-based retention", "a fifty million US dollar-based expansion",
    "a fifty million U.S. dollar-based expansion",
    # 유지율·확장률 지표가 아닌 것
    "dollar-based customers", "dollar-based fund expansion", "Dollar Tree", "the dollar index", "dollar content per rack",
    "internet dollar expansion", "cabinet dollar retention", "engross dollar retention", "biannual dollar retention",
    # 지표 이름과 읽지 못한 금액이 함께 있는 것
    "Net Dollar Retention: 110%, millions of dollars", "Dollar-Based NRR: 97%, about a dollar",
])
def test_dollar_outside_metric_name_is_still_unread(unread):
    assert wrong("400억 달러, 16억 대만달러", f"$400 billion, {unread}, NT$160 billion") == ["16억 대만달러"]


@pytest.mark.parametrize("source, expected", [
    # 줄이 바뀌거나 % 가 붙은 수는 처음부터 금액이 아니었다
    ("ARR: 501M\nDollar-Based Net Retention: 110%", ""), ("110% Dollar-Based Net Retention", ""), ("501M Net Dollar Retention", ""),
    # 지표 이름 바로 앞의 수
    ("ARR: 501M Dollar-Based Net Retention: 110%", ""), ("2,500 Dollar-Based NRR", ""), ("501M US Dollar-Based Net Expansion Rate", ""),
    ("5K-10K Dollar-Based Net Retention", ""),
    # 금액은 $ 까지만 읽는다
    ("Net New ARR: $31M Dollar-Based Net Retention: 108%", "$31M = 3,100만 달러"),
    # 지표 이름이 아닌 것은 수에 붙은 통화 낱말이다
    ("a 5 billion dollar expansion", "5 billion dollar = 50억 달러"), ("5 million dollar retention bonus", "5 million dollar = 500만 달러"),
    ("5 million dollar-based fund", "5 million dollar = 500만 달러"), ("a 5 million dollar-based expansion", "5 million dollar = 500만 달러"),
    ("5.02 billion dollar-based expansion", "5.02 billion dollar = 50억 2,000만 달러"),
    ("50 thousand US dollar-based retention", "50 thousand US dollar = 5만 달러"),
])
def test_dollar_in_metric_name_is_not_a_unit_of_number(source, expected):
    """지표 이름의 Dollar 를 옆의 수에 붙은 통화 낱말로 읽지 않는다"""
    assert guide(source) == expected


@pytest.mark.parametrize("value, source", [
    ("매출 5억 달러, 5,000만 달러 규모", "Revenue $500 million; a fifty million dollar-based expansion program"),
    ("수주 잔고 500억 달러, 50억 달러 규모", "$50 billion backlog; 5.02 billion dollar-based expansion"),
])
def test_right_amounts_before_dollar_based(value, source):
    """million·billion 바로 뒤의 dollar-based 는 지표 이름이 아니라 그 금액의 달러다"""
    assert en.find_wrong_amounts(value, source) == []


# ------------------------------------------------------------------ 순수 모듈, 시간

def test_module_imports_only_stdlib_and_pure_modules():
    with open(en.__file__, encoding="utf-8") as f:
        tree = ast.parse(f.read())
    names = {alias.name for node in ast.walk(tree) if isinstance(node, ast.Import) for alias in node.names}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            names.update(f"{node.module}.{alias.name}" for alias in node.names if node.module == "src.services")
            names.update({node.module} - {"src.services"})
    assert {name for name in names if name.split(".")[0] not in sys.stdlib_module_names} == {"src.services.tweet_amount_check"}
    assert names.isdisjoint({"socket", "ssl", "http", "urllib", "urllib.request", "subprocess", "os", "logging"})
    # 가져온 모듈이 다시 가져오는 것까지 본다 (GCS·Gemini·네트워크 모듈이 없다)
    code = ("import sys; sys.path.insert(0, sys.argv[1]); before = set(sys.modules); import src.services.tweet_amount_check_en; "
            "print(*sorted(name for name in set(sys.modules) - before if name.split('.')[0] not in sys.stdlib_module_names))")
    result = subprocess.run([sys.executable, "-c", code, pjt_home_path], capture_output=True, text=True, check=True)
    assert result.stdout.split() == ["src", "src.services", "src.services.tweet_amount_check", "src.services.tweet_amount_check_en",
                                     "src.services.tweet_term_fix"]


# 5만 자로 잰다 (실제 글은 2만 5천 자 안쪽이다). 걸리는 시간은 길이에 비례하며, 10만 자로 재면 가장 무거운 "$1–2B " 이 CPU 0.66 ~ 0.99초라
# 다른 작업이 도는 VM 에서 한도 1초를 넘을 때가 있었다
@pytest.mark.parametrize("source", [
    "$1-" * 16_666, "$1,234-" * 7_142, "$1," * 16_666, "$1/" * 16_666, "$1/$" * 12_500, "$1–2B " * 8_333, "$1 to " * 8_333,
    "$1,111,111" * 5_000, "1," * 25_000, "$" * 50_000, "1" * 50_000, "$" + "1" * 49_999, "$" + "1,111" * 10_000, "1." * 25_000,
    "5 won " * 8_333, "1 USD " * 8_333, "NT$1-$" * 8_333, "New Taiwan " * 4_545, "- " * 25_000,
    " ".join(f"${number}B" for number in range(1000, 8_500)),
    "$1, " * 12_500, "$1, " * 12_500 + "$1B", "$1 and to " * 5_000, "$1, " + "and " * 12_500, "$1 000" + " 000" * 12_500, "1 " * 25_000,
    "half a million " * 3_333, "." * 50_000, "$1..." * 10_000, "million " * 6_250, "a " * 25_000,
    "$1" + " " * 50_000 + "billion", "$1/" * 12_500 + "$1M", "5 thousand million " * 2_631,
    "1 new " * 8_333, "1 " + "a" * 50_000, "1 " + "a-" * 25_000, "million new new " * 3_333, "1M tok " * 7_142,
    "1 dollar-based net " * 2_631, "1 dollar-based" + " net" * 12_500, "net dollar " * 4_545,
], ids=lambda source: source[:12])
def test_long_source_is_fast(source):
    """되짚기가 늘지 않는지. 다른 프로세스의 부하에 흔들리지 않게 CPU 시간으로 잰다"""
    for function in (en.find_wrong_amounts, en.amount_guide):
        started = time.process_time()
        function("매출 400억 달러, 투자 5천 달러", source)
        assert time.process_time() - started < 1


# ------------------------------------------------------------------ 독립 검증
# 원문 표기와 한국어 금액을 구현의 표·표기 함수 없이 만들어, 참값을 아는 채로 견준다

_BILLION = 10 ** 9


def _korean(amount):
    """12억 5,000만"""
    parts = []
    for name, size in (("조", 10 ** 12), ("억", 10 ** 8), ("만", 10 ** 4), ("", 1)):
        count, amount = amount // size, amount % size
        if count:
            parts.append(f"{count:,}{name}")
    return " ".join(parts)


@pytest.mark.parametrize("notation, amount, name", [
    ("$400 billion", 400 * _BILLION, "달러"), ("$400bn", 400 * _BILLION, "달러"), ("US$400B", 400 * _BILLION, "미국 달러"),
    ("USD 400 billion", 400 * _BILLION, "달러"), ("400 billion U.S. dollars", 400 * _BILLION, "달러"),
    ("$400,000,000,000", 400 * _BILLION, "달러"), ("$1.25-billion", 1_250_000_000, "달러"), ("$555K", 555_000, "미 달러"),
    ("NT$38.8B", 38_800_000_000, "신대만달러"), ("TWD 5.035 billion", 5_035_000_000, "타이완 달러"), ("7.5 million NT dollars", 7_500_000, "대만달러"),
    ("¥30 billion", 30 * _BILLION, "엔"), ("JPY 1.2 trillion", 1_200 * _BILLION, "엔"), ("50,000,000 yen", 50_000_000, "엔"),
    ("₩47.5T", 47_500 * _BILLION, "원"), ("KRW 726 million", 726_000_000, "원"), ("3.75 trillion won", 3_750 * _BILLION, "원"),
])
def test_verified_only_shifted_digits_are_wrong(notation, amount, name):
    source = f"BREAKING: in Q3 2026 it signed ({notation}), up 15% YoY, for 2,000 employees https://t.co/a1B2c3"
    for numerator, denominator in ((1, 1), (3, 1), (1000, 1), (3, 2), (1, 1000)):
        assert wrong(f"회사는 {_korean(amount * numerator // denominator)} {name}에 샀다", source) == []
    for numerator, denominator in ((10, 1), (100, 1), (1, 10), (1, 100)):
        value = f"{_korean(amount * numerator // denominator)} {name}"
        findings = en.find_wrong_amounts(f"회사는 {value}에 샀다", source)
        assert findings == [f"'{value}' ({value}에): 원문의 {notation} 과 자릿수가 다른 금액"]
    korean_name = {"미국 달러": "달러", "미 달러": "달러", "신대만달러": "대만달러", "타이완 달러": "대만달러"}.get(name, name)
    assert guide(source) == f"{notation} = {_korean(amount)} {korean_name}"


@pytest.mark.parametrize("small, large", [
    ("$2B", "$20B"), ("$500M", "$5 billion"), ("$30M", "$300M"), ("$100 billion", "$1T"), ("$5,000", "$50K"), ("$10M", "$1B")])
@pytest.mark.parametrize("text", [
    "from {a} in 2024 to {b} in 2026", "{b} (up from {a})", "raised {a} at a {b} valuation", "{a} ARR to {b} ARR", "{a} vs. {b}", "{b}, or {a}/month",
    "{a}/{b}", "{a}–{b}", "{a} to {b}", "between {a} and {b}", "{a} → {b}", "~{a}, then {b}+", "({b}) and\n{a}"])
def test_verified_right_amounts_ten_times_apart(text, small, large):
    """한 글에 정확히 10배·100배인 맞는 금액이 함께 있어도 걸지 않는다"""
    amounts = {"$2B": "20억", "$20B": "200억", "$500M": "5억", "$5 billion": "50억", "$30M": "3천만", "$300M": "3억", "$100 billion": "1,000억",
               "$1T": "1조", "$5,000": "5천", "$50K": "5만", "$10M": "1,000만", "$1B": "10억"}
    source = text.format(a=small, b=large)
    assert en.find_wrong_amounts(f"{amounts[small]} 달러에서 {amounts[large]} 달러로", source) == []


@pytest.mark.parametrize("value, source", [
    # 금액이 아닌 수가 금액과 10배 관계인 글
    ("2026년 2만 260달러", "FY2026 $20,260"), ("213억 6,000만 달러", "https://x.com/a/status/2136 $21.36B"), ("50억 달러", "500K GPUs, call 555-5000, $5B"),
    ("100만 토큰당 3달러, 총 300만 달러", "$3/1M tokens, $3M total"), ("월 20달러, 연 2,000달러", "$20/month, $2,000/yr"), ("주당 0.89달러, 89억 달러", "EPS $0.89, $8.9B"),
    ("20달러/200달러/2,000달러 요금제", "$20/$200/$2,000 plans"),
    # 환산값을 함께 쓴 글, 다른 통화
    ("50억 3,500만 달러(1,600억 대만달러)", "US$5.035 billion (NT$160 billion)"), ("100억 대만달러(3억 달러)", "NT$10 billion ($300M)"),
    ("50억 호주 달러, 500억 달러", "A$5 billion, $50 billion"), ("50억 캐나다 달러, 500억 달러", "C$5 billion, $50 billion"),
    ("50억 싱가포르 달러, 500억 달러", "S$5 billion, $50 billion"), ("50억 뉴질랜드 달러, 500억 달러", "NZ$5 billion, $50 billion"),
    ("50억 위안, 5억 엔", "RMB 5B, ¥500M"), ("50억 헤알, 5억 달러", "R$5 billion, $500M"), ("50억 달러", "5 billion Hong Kong dollars, $50 billion"),
    # won 과 Yen 이 통화가 아닌 글
    ("3개 상 수상, 3만 원", "has won 3 awards, ₩30,000"), ("5,000엔", "Janet Yen paid ¥5,000"),
    # 낱말로 쓴 금액이 있는 글
    ("10억 달러짜리 회사, 1억 달러", "a billion dollar company, $100 million"), ("1조 달러 기업, 1,000억 달러", "a trillion-dollar company, $100B"),
    ("100만 달러, 1,000만 달러", "a million bucks, $10M"),
    # 번역이 원문 표기를 그대로 두거나 줄여 쓴 범위
    ("$400 billion 투자, 400B 달러", "$400 billion"), ("9~11억 달러", "$900M-1.1B"), ("5~10만 달러", "$50,000-$100,000"), ("3~5천만 달러", "$30-50 million"),
    ("1조2천억 달러, 0.12조 달러", "$1.2T, $120B"),
    # 드문 줄표와 빈칸
    ("50억~500억 달러", "$5\u201150B"), ("50억~500억 달러", "$5\u2212$50B"), ("50억~500억 달러", "$5\u2009–\u2009$50B"), ("50억, 500억 달러", "$5\u202fbillion, $5\u200b0B"),
])
def test_verified_right_translations(value, source):
    assert en.find_wrong_amounts(value, source) == []


@pytest.mark.parametrize("source, expected", [
    # 연도·수량·ID·주가는 싣지 않는다
    ("In 2026, 500K GPUs, 10M units, 2,000 employees, GPT-5, H100, 10x, 15%, 7:30, status/2136266160626942306", ""),
    ("FY27 revenue $20.26B in 2026, EPS $0.89", "$20.26B = 202억 6,000만 달러"),
    ("shipped 10M units for $100M", "$100M = 1억 달러"),
    # 범위가 아닌 두 수
    ("$30M at a $300M valuation", "$30M = 3,000만 달러; $300M = 3억 달러"), ("$10M ARR to $100M ARR", "$10M = 1,000만 달러; $100M = 1억 달러"),
    ("between $5,000 and $10,000", "$5,000 = 5,000 달러; $10,000 = 1만 달러"), ("$1,000–$1.5M", "$1,000 = 1,000 달러; $1.5M = 150만 달러"),
    # 단위가 다른 범위
    ("$900M-$1.1B, $500K–1M", "$900M-$1.1B = 9억~11억 달러; $500K–1M = 50만~100만 달러"),
    # 다른 통화는 싣지 않는다
    ("A$5B, C$5B, S$5B, R$5B, MX$5B, NZ$5B, TW$5B, ₹5B, CHF 5B", ""), ("A $5B deal", "$5B = 50억 달러"),
])
def test_verified_amount_guide(source, expected):
    assert guide(source) == expected


@pytest.mark.parametrize("source", ["\x00", "\ud800$5B", "$5B\udfff", "$" + "9" * 10_000 + " billion", "$1" + ",111" * 5_000 + "B", "$1." + "1" * 10_000 + "B", "$٣ billion"],
                         ids=lambda source: ascii(source[:8]))
def test_verified_odd_source_does_not_raise(source):
    assert isinstance(en.find_wrong_amounts("400억 달러", source), list)
    assert isinstance(en.amount_guide("400억 달러", source), str)


@pytest.mark.parametrize("make", [
    lambda n: "$1 " + "million" * (n // 7), lambda n: "$1K to " * (n // 7), lambda n: "1K" * (n // 2), lambda n: "$1 and $2 billion " * (n // 18),
    lambda n: "$5B" + " " * n + "$6B", lambda n: " ".join(f"${10 + i / 100_000:.5f}B" for i in range(n // 10)),
], ids=["million", "K to", "1K", "and", "spaces", "near values"])
def test_verified_long_source_is_fast(make):
    source = make(50_000)          # 부하가 걸린 VM 에서도 한도에 여유가 있게 5만 자로 잰다
    started = time.process_time()
    en.find_wrong_amounts("100억 달러, 1,000억 달러", source)
    assert time.process_time() - started < 1


@pytest.mark.parametrize("value, source, expected", [
    # 느슨한 값이 많은 글에서도 틀린 값은 걸린다: 실적 글, 수량이 많은 글
    ("매출 8억 9천만 달러, 가이던스 91억~95억 달러", "Q3 2025: Revenue $8.9B (Est. $8.7B), +15% YoY\nEPS $0.89 (Est. $0.84)\nQ4 Guide: $9.1B-$9.5B", ["8억 9천만 달러"]),
    ("4,500만 달러, 7억 1,500만~7억 9,500만 달러", "Adj. Op Inc: $715M-$795M (Est. $605M); 2,000-2,100 homes; FCF $450M", ["4,500만 달러"]),
    ("75억 달러", "500K GPUs, 120MW, 10TB, 3.2T parameters, 25,000 wafers and $750 million", ["75억 달러"]),
    ("160억 대만달러, 5억 달러, 16억 대만달러", "NT$16 billion ($500 million) for 300 mm fabs", ["16억 대만달러"]),
    ("3억 엔, 30조 원", "¥3 billion for 120 lines; ₩3 trillion by 2030", ["3억 엔", "30조 원"]),
    # 빗금 나열과 범위의 한쪽만 틀린 것
    ("10억/2억 달러", "$1/$2B", ["2억 달러"]), ("9억/110억 달러", "$900M/$1.1B", ["110억 달러"]), ("1,000/500달러", "$1,000/$2,000/$5K", ["500달러"]),
    ("5억~120억 달러", "$500M-$1.2B", ["5억~120억 달러"]), ("2만 5천~30만 달러", "$250,000 to 300,000", ["2만 5천~30만 달러"]),
    # 다른 달러와 함께 쓴 미국달러
    ("50억 캐나다 달러(3억 6천만 달러)", "$5B CAD ($3.6B USD)", ["3억 6천만 달러"]),
    # "~당" 과 수가 붙지 않은 복수형은 1 × 단위가 아니다
    ("10억 달러", "$100 million and billions of users", ["10억 달러"]), ("100만 달러", "$10M, price / million tokens", ["100만 달러"]),
])
def test_verified_wrong_amounts_among_other_numbers(value, source, expected):
    assert wrong(value, source) == expected


@pytest.mark.parametrize("value, source", [
    # 빗금·범위를 어느 쪽으로 읽어도 맞는 번역
    ("50억/500억 달러", "$5/$50B"), ("5달러/500억 달러", "$5/$50B, $5,000"), ("10억/20억 달러, 100억 달러", "$1/$2B, $10B"), ("102억/100억/88억 달러", "$10.2/$10/$8.8B, $1B"),
    ("50억 달러, 5억 달러", "CA$7B - $5B, $500M"), ("64억 달러", "HK$50B/$6.4B, $640M"),
    # 연도 모양의 수가 정말 금액인 글
    ("2,000달러", "USD 2000, $20,000"), ("1,900~2,000달러", "$1900-2000, $20,000"), ("1,800~2,000달러", "$1800-2000, $20,000, $18,000"),
    # 천 단위를 달리 나눈 수는 두 가지로 읽는다
    ("50달러, 5만 달러", "$50.000, $5,000, $500,000"), ("12억 3,400만 달러", "$1.234 billion, $123.4M"), ("5천 달러", "5 000 dollars, $50,000"),
    # 낱말로 쓴 수
    ("5억 달러", "half-a-billion, $5B"), ("5억 달러", "half billion, $5B"), ("20억 달러", "two-billion, $200M"), ("5천 달러", "five thousand, $50,000"),
    ("10억 달러짜리", "a billion-dollar company, $10B"),
])
def test_verified_either_reading_is_right(value, source):
    assert en.find_wrong_amounts(value, source) == []


@pytest.mark.parametrize("source, expected", [
    # AI 요금 표기의 빗금은 백만 토큰당 값이다
    ("$3/$15/M tokens, $0.98/$3.08 per 1M input/output, $3/M input, $5/$30 per million tokens", ""),
    ("$1/$2B, $900/$1.1B, $900M/$1.1B", "$1/$2B = 10억/20억 달러; $1.1B = 11억 달러; $900M/$1.1B = 9억/11억 달러"),
    ("$100/$200/$300M, $999/$1M", "$100/$200/$300M = 1억/2억/3억 달러; $1M = 100만 달러"),
    ("NT$5/NT$6 billion, ¥1/¥2 trillion", "NT$5/NT$6 billion = 50억/60억 대만달러; ¥1/¥2 trillion = 1조/2조 엔"),
    # 내림·같은 값·통화나 단위가 한쪽에만 있는 것
    ("$12 to $10 billion", "$10 billion = 100억 달러"), ("$12B-10B", "$12B = 120억 달러"), ("$1.2B-$500M", "$1.2B = 12억 달러; $500M = 5억 달러"),
    ("$10B-12B, $5 - 6B, 10–12 billion dollars", "$10B-12B = 100억~120억 달러; $5 - 6B = 50억~60억 달러; 10–12 billion dollars = 100억~120억 달러"),
    ("$1,500 to 2,500 people, $1500 to 2500 employees", "$1,500 = 1,500 달러; $1500 = 1,500 달러"),
    # 통화가 다른 두 수
    ("¥5B-$6B", "¥5B = 50억 엔; $6B = 60억 달러"), ("HK$5B/$640M, A$5B-$6B, C$5B – $6B", ""), ("NT$1.6 billion–$50 billion", "NT$1.6 billion–$50 billion = 16억~500억 대만달러"),
    # 연도와 금액이 이어진 것
    ("2026-$20B, FY2026: $5B-2027: $6B, 2025/2026 USD", "$20B = 200억 달러; $5B = 50억 달러; $6B = 60억 달러"), ("$1.234 billion", "$1.234 billion = 12억 3,400만 달러"),
    # 뒤에 이어진 단위 낱말이 따로 쓰인 것
    ("$5 billion, billion-dollar deals", "$5 billion = 50억 달러"), ("wait…5 billion dollars", "5 billion dollars = 50억 달러"),
])
def test_verified_amount_guide_of_joined_numbers(source, expected):
    assert guide(source) == expected


@pytest.mark.parametrize("make", [
    lambda n: "$1/$2/$3B/" * (n // 10), lambda n: "$1Bs " * (n // 5), lambda n: "$1 " + "and " * (n // 4) + "$2B", lambda n: "a " * (n // 2) + "million",
    lambda n: "$1 000 000 000 " * (n // 15), lambda n: "$1 plus " * (n // 8), lambda n: "$1" + "-" * n + "billion", lambda n: ", ".join(f"${i}" for i in range(n // 7)) + ", $1B",
], ids=["slash", "glued", "and", "a", "thousands", "plus", "dashes", "waiting"])
def test_verified_long_loose_source_is_fast(make):
    source = make(50_000)          # 부하가 걸린 VM 에서도 한도에 여유가 있게 5만 자로 잰다
    started = time.process_time()
    en.find_wrong_amounts("100억 달러, 1,000억 달러", source)
    assert time.process_time() - started < 1


@pytest.mark.parametrize("value, source, expected", [
    # 연도·수량·사람 수가 함께 있는 글에서도 어림으로 가려지지 않는다
    ("2천 달러, 200만 대만달러", "Dec 29, 2026: the $20,000 robot, NT$20 million plant, 2,048 GPUs", ["2천 달러", "200만 대만달러"]),
    ("5천만 엔, 1조 원", "¥500 million for 52M units; ₩10 trillion over 1.04T parameters", ["5천만 엔", "1조 원"]),
    ("30만 달러", "1M tokens for $3M", ["30만 달러"]), ("50만 달러", "$5 million staff bonus", ["50만 달러"]),
    ("2억 1천만 달러", "2.1B active AI users, $21 million", ["2억 1천만 달러"]), ("20만 달러", "in 2025 customers paid $2 million", ["20만 달러"]),
    # 어느 쪽에 통화가 있는지 분명한 빗금은 둘 다 걸 근거다
    ("5억 달러, 160억 대만달러", "NT$160 billion / US$5 billion", ["5억 달러", "160억 대만달러"]), ("5억 달러", "$5B/NT$160B", ["5억 달러"]),
    ("5억 9천만 달러", "€5B/$5.9B", ["5억 9천만 달러"]), ("2억 달러, 300억 달러", "$1 to $2 billion, $2 to 3 billion", ["2억 달러", "300억 달러"]),
])
def test_verified_other_numbers_do_not_hide_wrong_amounts(value, source, expected):
    assert wrong(value, source) == expected


@pytest.mark.parametrize("value, source", [
    # 통화 없이 쓴 금액도 똑같이 옮기면 걸지 않는다
    ("10억~20억 달러", "1-2 billion, $10B, $20B"), ("30만 달러", "$250,000 to 300,000, $3M"), ("5천~1만 달러", "$5,000 to 10K, $100K, $50K"),
    ("100억~200억 달러", "$10B to 20B, $100B, $200B"), ("1,500~2,500달러", "$1,500 to 2,500, $25,000"),
    # 통화가 붙은 범위와 나열은 어림해도 걸지 않는다
    ("약 20억 달러", "$1 to $1.98 billion, $200 million"), ("102억/106억/110억 달러", "$10.20/$10.60/$11B, $1.1B, $1.02B"),
    # 사람 낱말이 뒤에 오는 금액
    ("500만 달러", "$5 million staff bonus, $50M"), ("5억 달러", "$500M token raise, $5B"),
])
def test_verified_same_amounts_without_currency_are_right(value, source):
    assert en.find_wrong_amounts(value, source) == []


@pytest.mark.parametrize("source, expected", [
    ("$1,000 to 2,000 households, $1,500 to 2,500 sq ft, $2,000 to 3,000%", "$1,000 = 1,000 달러; $1,500 = 1,500 달러; $2,000 = 2,000 달러"),
    ("€5B/$5.9B, $5B/NT$160B, ₩1.4T/$1B", "$5.9B = 59억 달러; $5B = 50억 달러; NT$160B = 1,600억 대만달러; ₩1.4T = 1조 4,000억 원; $1B = 10억 달러"),
    ("US$5B/$6B, $7/US$8B", "US$5B/$6B = 50억/60억 달러; $7/US$8B = 70억/80억 달러"), ("$1B/$2/$3B", "$1B = 10억 달러; $2/$3B = 20억/30억 달러"),
    ("$8.8B/$10.20/$11B, $4,500.00/$5K", "$8.8B = 88억 달러; $11B = 110억 달러; $4,500.00 = 4,500 달러; $5K = 5,000 달러"),
    ("$500M tokenization deal, $2B in tokens, 1M tokens for $3M", "$500M = 5억 달러; $2B = 20억 달러; $3M = 300만 달러"),
    ("$20 to 100 million paying customers, $5-10M monthly active users", ""),
])
def test_verified_amount_guide_of_counts_and_slashes(source, expected):
    assert guide(source) == expected


@pytest.mark.parametrize("make", [
    lambda n: "1 a-" * (n // 4), lambda n: "1 " + "a-" * (n // 2), lambda n: "1 new new users " * (n // 16), lambda n: "$1/$2M tokens " * (n // 14),
], ids=["hyphen words", "one long word", "people", "tokens"])
def test_verified_long_counts_are_fast(make):
    source = "$1B " + make(50_000)
    started = time.process_time()
    en.find_wrong_amounts("100억 달러, 1억 달러", source)
    assert time.process_time() - started < 1


# ------------------------------------------------------------------ 변이 검사
# 코드에 결함을 하나씩 넣었을 때 위의 테스트가 잡지 못한 동작

@pytest.mark.parametrize("source, expected", [
    # 수 뒤에만 쓴 통화
    ("5 billion Taiwan dollars", "5 billion Taiwan dollars = 50억 대만달러"),
    ("5 billion JPY", "5 billion JPY = 50억 엔"), ("5 billion KRW", "5 billion KRW = 50억 원"),
    # ¥ 뒤의 다른 나라 달러
    ("¥5 billion HKD", ""),
    # 소문자나 띄어 쓴 대상 밖 통화 표기
    ("HK $5 billion", ""),
    # 점으로 시작하는 소수, 쉼표 묶음이 넷인 수
    ("$.5 billion", "$.5 billion = 5억 달러"), ("$1,000,000,000,000", "$1,000,000,000,000 = 1조 달러"),
    # 연도 모양의 양 끝
    ("1900 yen, 2099 yen", ""),
    # ₩ 를 붙인 범위는 뒤의 수에 won 이 와도 금액이다. won 이 동사일 수 있는 것은 금액이 아니다
    ("₩1,500-3000 won", "₩1,500-3000 won = 1,500~3,000 원"), ("Players ranked 5,000–6000 won nothing", ""),
])
def test_mutation_amount_guide_of_single_notations(source, expected):
    assert guide(source) == expected


@pytest.mark.parametrize("code", ["CNY", "RMB", "HKD", "AUD", "CAD", "SGD", "NZD", "MXN", "CHF", "BRL", "EUR", "GBP", "INR"])
def test_mutation_every_other_currency_code(code):
    """대상이 아닌 통화 코드는 앞에 쓰든 뒤에 쓰든 $ 금액을 달러로 읽지 않는다"""
    assert guide(f"$5 billion {code}") == ""
    assert guide(f"{code} $5 billion") == ""


@pytest.mark.parametrize("source, expected", [
    # 잇는 글자: 물결, to 뒤의 물결, 빈칸을 둔 빗금
    ("$4~11B", "$4~11B = 40억~110억 달러"), ("$4〜11B", "$4〜11B = 40억~110억 달러"),
    ("$10 to ~12 billion", "$10 to ~12 billion = 100억~120억 달러"), ("$1B / $2B", "$1B / $2B = 10억/20억 달러"),
    # 한 표기가 아닌 것: 통화가 다른 두 수, 빈칸 있는 줄표 뒤의 통화 없는 수, 잇는 말이 바뀌는 곳, 1,000 이상인 수의 빗금
    ("$5 billion-6 billion yen", "$5 billion = 50억 달러; 6 billion yen = 60억 엔"), ("$1,500 - 3,000 units", "$1,500 = 1,500 달러"),
    ("$10-20B/$30B", "$10-20B = 100억~200억 달러; $30B = 300억 달러"), ("$1,000/$1,200M", "$1,000 = 1,000 달러; $1,200M = 12억 달러"),
    # or 로 이은 달러 환산값은 달러다. 앞의 대만달러를 이어받지 않는다
    ("NT$100 billion or $3.2 billion", "NT$100 billion = 1,000억 대만달러; $3.2 billion = 32억 달러"),
    # 0 을 나누는 빗금에서 예외를 내지 않는다
    ("$1,000/0", "$1,000 = 1,000 달러"),
])
def test_mutation_amount_guide_of_joined_numbers(source, expected):
    assert guide(source) == expected


@pytest.mark.parametrize("value, source", [
    # 읽지 못한 표기: 수 뒤의 기호, 앞에 글자가 붙은 ¥·₩, Korean won, hundreds of won, 한글 단위(통화와 무관)
    ("400억 달러", "$400 billion, 40$ each"), ("3억 엔", "¥30 billion, c¥40"), ("12억 원", "₩120 billion, c₩40"),
    ("12조 원", "₩120 trillion, paid in Korean won"), ("12조 원", "₩120 trillion, hundreds of won"), ("3억 엔", "¥30 billion, 3억 원"),
    # 다른 통화의 어림값은 맞는 것으로 본다
    ("약 50억 달러", "€4.95B, $50 billion"), ("약 50억 달러", "4.95 billion yuan, $50 billion"),
    ("약 50억 달러", "4.95 billion renminbi, $50 billion"), ("약 50억 달러", "4.95 billion euros, $50 billion"),
    ("약 50억 달러", "4.95 billion pounds, $50 billion"), ("약 50억 달러", "4.95 billion rupees, $50 billion"),
    # 위안일 수 있는 ¥ 의 다른 표기
    ("5억 엔", "¥5 billion, or 5 billion renminbi"), ("5억 엔", "¥5 billion (CNY)"), ("5억 엔", "¥5 billion, CN¥1 billion"),
    ("5억 엔", "¥5 billion (人民币)"), ("5억 엔", "¥5 billion (人民幣)"),
    # 통화 없는 분수, 통화 없는 and 범위
    ("5억 달러", "nearly 1/2 billion, $5 billion"), ("10억~100억 달러", "between 1 and 10 billion dollars"),
    # 사람 낱말 앞의 꾸미는 말이 셋이면 사람 수가 아니다 (금액일 수 있다)
    ("500만 달러", "5 million helps us reach users, $50M"),
    # 통화가 붙은 mm 는 백만이라 앞의 수가 그 단위를 함께 쓴다
    ("500만 달러", "$5, $10, and $50mm"),
    # 떨어진 뒤 수의 단위는 사이가 25자까지면 함께 쓴다
    ("50억 달러", "$5" + " " * 25 + "$50B"),
    # 단위 없는 수가 이어지면 모두 뒤 수의 단위를 함께 쓴다
    ("60억 달러", "$5, 6, and $50 billion, $600 billion"),
    # 수 바로 뒤의 단위와 그 줄임
    ("50억 달러", "$5-odd billion, $50 billion"), ("50억 달러", "$5-something billion, $50 billion"),
    ("50억 달러", "$5 or so billion, $50 billion"), ("5조 달러", "$5 tril, $50 trillion"), ("5조 달러", "$5 trln, $50 trillion"),
    ("50억 달러", "$5 bil, $50 billion"),
    # 분수 글자: 분수를 더한 값과 빠뜨린 값 모두 자릿수 오류가 아니다
    ("10억 달러", "$1½ billion, $10 billion"), ("52억 5천만 달러", "$5¼ billion, $52.5 billion"),
    ("57억 5천만 달러", "$5¾ billion, $57.5 billion"),
    # 천 단위를 ’ 와 _ 로 나눈 수
    ("5만 달러", "$50’000, $500,000"), ("5만 달러", "$50_000, $500,000"),
])
def test_mutation_keeps_right_or_uncertain_values(value, source):
    assert en.find_wrong_amounts(value, source) == []


@pytest.mark.parametrize("value, source", [
    # 위안이 함께 있어도 달러는 본다. CN¥ 는 엔의 읽지 못한 표기가 아니다
    ("400억 달러", "$400 billion and 5 billion yuan"), ("3억 엔", "CN¥40 billion, JPY 30 billion"),
    # 사이가 25자를 넘으면 단위를 함께 쓰지 않는다
    ("50억 달러", "$5" + " " * 26 + "$50B"),
    # 길이(300 mm), 통화 없는 첫 수(GPT 5)는 뒤 수의 단위를 함께 쓰지 않는다
    ("300조 달러", "$5, 300 mm, and $3 trillion"), ("50억 달러", "GPT 5, $50 billion"),
    # 뒤 수의 단위는 가장 가까운 것 하나만 함께 쓴다
    ("5조 달러", "$5, $50B, $50 trillion"),
    # $5.0001 은 천 단위를 나눈 수가 아니고, "1,5 billion" 의 5 는 따로 읽는 수가 아니다
    ("5천 달러", "$5.0001 per unit, $50,000"), ("50억 달러", "1,5 billion tons, $50 billion"),
])
def test_mutation_flags_wrong_values(value, source):
    assert wrong(value, source) == [value]


@pytest.mark.parametrize("people", ["people", "employees", "workers", "staff", "users", "customers", "subscribers", "members",
                                    "followers", "developers", "engineers", "jobs"])
def test_mutation_every_people_word(people):
    """사람 수는 금액의 근거가 아니다. 80,000 명이 있어도 $0.8M 을 잘못 옮긴 "8만 달러" 는 걸린다"""
    assert wrong("8만 달러", f"to 80,000+ {people}. $0.8M ADBE") == ["8만 달러"]


@pytest.mark.parametrize("length, word", [(30, "가" * 22 + "400억 달러를"), (31, "가" * 23 + "400억 달러…")])
def test_mutation_word_is_shortened_over_30_characters(length, word):
    value = "가" * (length - 8) + "400억 달러를"
    assert len(value) == length
    assert _finding_word(en.find_wrong_amounts(value, "$400 billion")[0]) == word


def test_mutation_first_notation_of_same_amount_is_reported():
    """같은 값을 두 번 쓴 원문은 처음 쓴 표기를 걸린 설명에 적는다"""
    assert en.find_wrong_amounts("400억 달러", "$400 billion, later $400B") == [
        "'400억 달러' (400억 달러): 원문의 $400 billion 과 자릿수가 다른 금액"]
