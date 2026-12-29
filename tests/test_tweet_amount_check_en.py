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
    ("2,025달러", "from 2025 to 2026, $20,250", ["2,025달러"]), ("10억 달러", "1B to 2B euros, $10 billion", ["10억 달러"]),
    ("2,025달러", "raised in 2025 to $9,000, $20,250", ["2,025달러"]),
    # 낱말 won 은 수에 단위나 쉼표가 있어야 걸 근거다. 없는 것이 함께 있어도 다른 원화 금액은 본다
    ("500원, 500억 원, 500만 원", "5,000 won, 5 billion won, 50K won", ["500원", "500억 원", "500만 원"]),
    ("5천 원", "in 2026 won more orders, KRW 50,000", ["5천 원"]), ("2만 260원", "KRW 2026", ["2만 260원"]),
    # 대상이 아닌 통화와 길이(mm)는 달러를 거는 데 영향이 없다
    ("400억 달러", "A$180M, €5 billion, $400 billion", ["400억 달러"]), ("3억 달러", "300 mm fabs cost $3 billion", ["3억 달러"]),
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
    # 어림수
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
    ("KRW 2026, 2027 KRW, ₩2028, ₩2029 won", "KRW 2026 = 2,026 원; 2027 KRW = 2,027 원; ₩2028 = 2,028 원; ₩2029 won = 2,029 원"),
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
    assert max(entry.count("~") for entry in guide("$1,000-" * 100).split("; ")) < 10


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


@pytest.mark.parametrize("source", [
    "$1-" * 33_333, "$1,234-" * 14_285, "$1," * 33_333, "$1/" * 33_333, "$1/$" * 25_000, "$1–2B " * 16_666, "$1 to " * 16_666,
    "$1,111,111" * 10_000, "1," * 50_000, "$" * 100_000, "1" * 100_000, "$" + "1" * 99_999, "$" + "1,111" * 20_000, "1." * 50_000,
    "5 won " * 16_666, "1 USD " * 16_666, "NT$1-$" * 16_666, "New Taiwan " * 9_090, "- " * 50_000,
    " ".join(f"${number}B" for number in range(1000, 16_000)),
], ids=lambda source: source[:12])
def test_long_source_is_fast(source):
    """되짚기가 늘지 않는지. 다른 프로세스의 부하에 흔들리지 않게 CPU 시간으로 잰다"""
    for function in (en.find_wrong_amounts, en.amount_guide):
        started = time.process_time()
        function("매출 400억 달러, 투자 5천 달러", source)
        assert time.process_time() - started < 1
