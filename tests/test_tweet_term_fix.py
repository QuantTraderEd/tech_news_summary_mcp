import os
import re
import site
import json
import subprocess
import sys

import pytest

src_path = os.path.dirname(__file__)
pjt_home_path = os.path.abspath(os.path.join(src_path, os.pardir))
site.addsitedir(pjt_home_path)

from src.services import tweet_term_fix as tf

TERMS = tf.load_terms()

# 용어가 여럿 든 일본어 원문 (깨진 값은 모두 이 원문을 옮기다 나온 것으로 본다)
JA_SOURCE = (
    "【TDK、太陽誘電と異例の協業　AI特需が揺らす電子部品業界】\n"
    "Rapidus（ラピダス、東京・千代田）、キオクシア、キーエンス、ディスコ、ダイフク、米エヌビディア、三井化学、JX金属が参画する。\n"
    "ルネサスエレクトロニクスとレゾナック・ホールディングスは、データセンター向けのセラミックパッケージと銅張積層板、"
    "高純度硫酸銅を増産する。KDDIは米Broadcom（ブロードコム）と技術実証。フジミインコーポレーテッドはコーティング材。\n"
    "エッジAI向け半導体、生成AI、メモリー、メーカー、ムーアの法則、日本経済新聞、東京大学。クロームめっき。"
)


def fix(value, source=JA_SOURCE):
    return tf.fix_text(value, source, TERMS)[0]


# ------------------------------------------------------------------ 깨진 낱말

@pytest.mark.parametrize("value, expected", [
    # 앞은 한글, 뒤는 일본어
    ("라피ダス 참여", "라피더스 참여"),
    ("라피ダス(도쿄·지요다) 등이", "라피더스(도쿄·지요다) 등이"),
    ("AI 데이터センター, 고성능", "AI 데이터센터, 고성능"),
    ("반도체 패키지와 세라ミック 부품", "반도체 패키지와 세라믹 부품"),
    ("1위는 키エンス 2,178만 엔", "1위는 키엔스 2,178만 엔"),
    ("어드반테스트, 디スコ, 도쿄", "어드반테스트, 디스코, 도쿄"),
    ("다이후ク", "다이후쿠"),
    ("필름 코ティング 분야", "필름 코팅 분야"),
    # 가운데만 일본어
    ("르네사스 에レクト로닉스는", "르네사스 일렉트로닉스는"),
    ("레ゾナック・ホールディング스의 순이익", "레조낙 홀딩스의 순이익"),
    ("무어の법칙", "무어의 법칙"),
    # 앞은 일본어, 뒤는 한글
    ("キオクシ아가", "키옥시아가"),
    ("データ센터", "데이터센터"),
    # 로마자가 든 용어
    ("수요가 급증하는 에ッジAI 분야", "수요가 급증하는 엣지 AI 분야"),
    ("다양한 에ッジ AI 시스템", "다양한 엣지 AI 시스템"),
    # 한자
    ("첨단 반도체용 황산銅 생산", "첨단 반도체용 황산구리 생산"),
    ("[미쓰이化学, JSR 인수", "[미쓰이화학, JSR 인수"),
    ("동판積層板 등 소재", "동박적층판 등 소재"),
    ("반導체", "반도체"),
    ("日本경제신문", "니혼게이자이신문"),
    # 이표기로 옮긴 조각도 표준 표기로
    ("후지미 인코포레이テッド", "후지미 인코퍼레이티드"),
    ("후지미 인코퍼레이テッド", "후지미 인코퍼레이티드"),
    ("라피다ス", "라피더스"),
    # 띄어쓰기가 다른 조각
    ("데이터 センター", "데이터센터"),
    ("레조낙・ホールディングス", "레조낙 홀딩스"),
    # 머리글·인용 안
    ("【2나노… 라피ダス 참여 LSTC】", "【2나노… 라피더스 참여 LSTC】"),
    ("“세라ミック 패키지”", "“세라믹 패키지”"),
])
def test_fix_broken_words(value, expected):
    assert fix(value) == expected


def test_fix_removes_repeated_words():
    # 겹쳐서 깨진 모양: 괄호 안이 같은 말이 되면 하나로 줄이고 조사를 맞춘다
    for value in ("브ロードコム(브로드コム)과", "브로드コム(브로드컴)과", "브로드컴(브로드コム)과", "ブロードコム(브로드컴)과",
                  "브로드コム（브로드컴）과"):
        assert fix(f"KDDI는 {value} 기술 실증") == "KDDI는 브로드컴과 기술 실증", value
    assert fix("ラピダス(라피다스)는") == "라피더스는"
    # 괄호 안이 다른 말이면(영문 병기, 설명) 그대로 둔다
    assert fix("브로드コム(Broadcom)과") == "브로드컴(Broadcom)과"
    assert fix("동판積層板(구리)") == "동박적층판(구리)"
    # 띄어 쓴 같은 말은 겹친 것인지 확실하지 않으므로 지우지 않는다 ("미국 다이아몬드 [기업] 다이아몬드 파운드리")
    assert fix("브로드컴 ブロードコム과") == fix("ブロードコム 브로드컴과") == "브로드컴 브로드컴과"
    # 원래부터 겹쳐 있던 말은 고친 낱말이 없으면 건드리지 않는다
    assert tf.fix_text("브로드컴(브로드컴)과", JA_SOURCE, TERMS) == ("브로드컴(브로드컴)과", [])


def test_fix_whole_japanese_term_outside_parens():
    assert fix("キオクシア가 투자를 늘린다") == "키옥시아가 투자를 늘린다"
    assert fix("ｷｵｸｼｱ는") == "키옥시아는"                              # 반각 가타카나
    assert fix("JX金属은 5일") == "JX금속은 5일"
    assert fix("TDK, 太陽誘電와 협력") == "TDK, 태양유전과 협력"
    assert fix("AI特需가 흔드는") == "AI 특수가 흔드는"
    assert fix("【キオクシア、NVIDIA】") == "【키옥시아、NVIDIA】"        # 줄 처음의 머리글은 인용이 아니다
    assert fix("“키옥시아와 エヌビディア가 협력”") == "“키옥시아와 엔비디아가 협력”"   # 번역한 인용 안


@pytest.mark.parametrize("value", [
    "키옥시아(キオクシア)가",                      # 괄호 안 원문 병기는 정상 (사용자 기준)
    "키옥시아（キオクシア）가",
    "JX금속(JX金属)은",
    "생성형 AI(生成AI) 수요",
    "'キオクシア'라고 쓴다",                       # 한글이 없는 인용
    "「キオクシア」, “キオクシア”",
])
def test_fix_keeps_original_notation(value):
    assert tf.fix_text(value, JA_SOURCE, TERMS) == (value, [])


def test_fix_only_when_term_is_in_source():
    for value in ("라피ダス 참여", "キオクシア가", "세라ミック", "라피다스가"):
        assert tf.fix_text(value, "半導体工場を増設する。", TERMS) == (value, [])
        assert tf.fix_text(value, "A chip maker expands its fab.", TERMS) == (value, [])
    assert tf.fix_text("라피ダス", None, TERMS) == ("라피ダス", [])


@pytest.mark.parametrize("value", [
    "크로ーム 도금",             # ロームは クローム의 일부 (원문에 "ローム" 이 글자로는 들어 있다)
    "キオクシアの工場",           # 이어진 일본어의 일부
    "キオクシア岩手",
    "키오クシア",                 # 앞 조각이 한국어 표기와 맞지 않음
    "소라ミック",
    "반도체メモリー",             # 한글에 붙어 있어 어디까지가 깨진 낱말인지 알 수 없음
    "라피スダ",                   # 일본어 표기에 없는 조각
    "키ア",                       # 조각의 위치가 맞지 않음
    "메モ",                       # 뒷부분이 없음
    "メーカー사가",               # 제조사 + 사
])
def test_fix_leaves_uncertain_words(value):
    source = JA_SOURCE + "ローム"
    assert tf.fix_text(value, source, TERMS) == (value, [])


def test_fix_leaves_links_mentions_and_original_tags():
    value = "https://a.jp/キオクシア/라피ダス @キオクシア #キオクシア #半導体"
    assert tf.fix_text(value, JA_SOURCE, TERMS) == (value, [])
    # #태그 안은 깨진 낱말만 고친다
    assert fix("#라피ダス(Rapidus)가 #キオクシア") == "#라피더스(Rapidus)가 #キオクシア"


@pytest.mark.parametrize("value", [
    "키옥시아는 26일, 미국 엔비디아와 협력해 반도체 메모리를 인공지능(AI) 연산에 활용한다.",
    "2nm(나노미터) 세대의 SK하이닉스 HBM3E, 수십nm 공정",
    "【교세라, 상반기 매출 최대… 데이터 센터 수요】\n\n출처: 닛케이 XTECH\nxtech.nikkei.com/atcl",
    "'原'은 'はる'로 읽는다", "美 정부와 中 기업", "", "   ",
])
def test_fix_keeps_normal_text(value):
    assert tf.fix_text(value, JA_SOURCE, TERMS) == (value, [])


def test_fix_non_string_value():
    assert tf.fix_text(None, JA_SOURCE, TERMS) == (None, [])


def test_longest_term_wins_and_ambiguous_is_left():
    source = "データセンターのセンター"
    assert tf.fix_text("데이터センター", source, TERMS)[0] == "데이터센터"
    # 같은 길이의 후보가 다른 표기로 갈리면 바꾸지 않는다
    terms = tf.parse_terms({"terms": [{"ja": ["アイウカ"], "ko": "가나다라"}, {"ja": ["アイエカ"], "ko": "가나마바"}]})
    assert tf.fix_text("가나カ", "アイウカとアイエカ", terms) == ("가나カ", [])
    assert tf.fix_text("가나カ", "アイウカ", terms)[0] == "가나다라"


# ------------------------------------------------------------------ 원문에 없는 글자, 표기 통일

def test_fix_broken_shapes_by_exact_list():
    assert fix("반导체 기업과 반导体은", "Chip makers") == "반도체 기업과 반도체는"
    assert fix("대체 노린다… 엔비디亚와 실증") == "대체 노린다… 엔비디아와 실증"
    assert fix("유나이티드 인테그레이ेटेड 서비스") == "유나이티드 인테그레이티드 서비스"
    for value in ("반导", "导体", "半导体", "엔비亚", "인테그레이ेट"):            # 목록의 모양과 다르면 그대로
        assert tf.fix_text(value, JA_SOURCE, TERMS) == (value, [])


def test_rapidus_is_unified_only_when_source_has_it():
    assert fix("라피다스는 【라피다스, 2나노】 (라피다스) #라피다스") == "라피더스는 【라피더스, 2나노】 (라피더스) #라피더스"
    assert fix("라피다스가", "Rapidus plans a 2nm fab") == "라피더스가"
    assert fix("라피다스가", "RAPIDUS plans a 2nm fab") == "라피더스가"
    assert fix("라피다스가", "ラピダスが量産") == "라피더스가"
    assert fix("라피다스가", "TSMC plans a 2nm fab") == "라피다스가"
    assert fix("https://a.kr/라피다스 라피더스") == "https://a.kr/라피다스 라피더스"


@pytest.mark.parametrize("word", ["라피다스", "라피두스", "래피더스", "래피두스", "래피다스", "랩피더스", "라피다지"])
def test_all_rapidus_spellings_are_unified(word):
    for source in ("Rapidus plans a 2nm fab", "ラピダスが量産"):
        assert fix(f"{word}는 {word}의 '{word} 코어(Rapidus CORE)'", source) == "라피더스는 라피더스의 '라피더스 코어(Rapidus CORE)'"
    assert fix(f"{word}(라피더스)와 라피더스({word})", "Rapidus") == "라피더스와 라피더스"
    assert tf.fix_text(f"{word}는", "TSMC plans a 2nm fab", TERMS) == (f"{word}는", [])


def test_rapidus_spelling_shared_with_another_company_is_left():
    # 라피단은 Rapidan(에너지 컨설팅 회사)의 표기이기도 하므로 통일하지 않는다
    assert tf.fix_text("라피단이", "Rapidus plans a 2nm fab", TERMS) == ("라피단이", [])


def test_broken_word_is_fixed_when_source_has_only_english_name():
    # en 을 적은 용어(Rapidus)는 원문이 영어여도 깨진 낱말을 고친다
    source = "Lam's Kallisto supports 600mm panels. #Rapidus will use it."
    assert fix("일본의 #라피ダス(Rapidus)가", source) == "일본의 #라피더스(Rapidus)가"
    assert fix("* 라피ダス, 2027년 양산", source) == "* 라피더스, 2027년 양산"
    assert fix("래피ダス은 ラピダス와 라피두ス", source) == "라피더스는 라피더스와 라피더스"
    assert tf.fix_text("라피더스(ラピダス)는", source, TERMS) == ("라피더스(ラピダス)는", [])      # 괄호 병기는 그대로
    # en 이 없는 용어는 원문에 일본어 표기가 있을 때만 고친다
    assert [term.ko for term in TERMS.terms if term.en] == ["라피더스", "사이버캡"]
    assert tf.fix_text("키옥시ア와 세라ミック", "Kioxia and Kyocera ceramic", TERMS) == ("키옥시ア와 세라ミック", [])


def test_only_decided_names_are_unified():
    # 표기 통일은 사용자가 정한 Rapidus·Cybercab 에만 켠다. 다른 용어의 이표기는 깨지지 않았으면 그대로 둔다
    assert [term.ko for term in TERMS.terms if term.unify] == ["라피더스", "사이버캡"]
    value = "데이터 센터, 인코포레이티드, 일본경제신문, 에지 AI, 도쿄대학교"
    assert tf.fix_text(value, JA_SOURCE, TERMS) == (value, [])


CYBERCAB_SOURCE = "Tesla has registered 99 more Cybercabs in Texas."


@pytest.mark.parametrize("value, expected", [
    ("사이버캐브가", "사이버캡이"), ("사이버캐브를", "사이버캡을"), ("사이버캐브는", "사이버캡은"), ("사이버캐브와", "사이버캡과"),
    ("사이버캐브로", "사이버캡으로"), ("사이버캐브로부터", "사이버캡으로부터"),
    ("사이버캐브의", "사이버캡의"), ("사이버캐브입니다", "사이버캡입니다"), ("사이버캐브보다", "사이버캡보다"), ("사이버캐브들이", "사이버캡들이"),
    ("사이버택시가", "사이버캡이"), ("사이버 택시는", "사이버캡은"),                    # 같은 차를 옮긴 다른 표기 두 가지
    ("#사이버캐브 https://a.kr/사이버캐브", "#사이버캡 https://a.kr/사이버캐브"),      # 태그는 바꾸고 링크는 그대로
    ("사이버캐브(사이버캡)는", "사이버캡은"),                                           # 같은 말이 겹치면 하나로
    ("사이버캐브(Cybercab)를", "사이버캡(Cybercab)를"),                                # 괄호 뒤의 조사는 그대로
])
def test_cybercab_is_unified_with_matching_particle(value, expected):
    # I3-6: Cybercab 은 "사이버캡"으로 통일하고, 받침이 생기므로 바로 뒤의 조사도 맞춘다
    assert fix(value, CYBERCAB_SOURCE) == expected


def test_cybercab_is_unified_only_when_source_has_it():
    # 원문에 영문(대소문자 무시)이나 일본어 표기가 있을 때만 통일한다. 이미 맞는 표기와 다른 낱말은 그대로 둔다
    assert fix("사이버캐브가", "CYBERCAB production starts in April") == "사이버캡이"
    assert fix("사이버캐브가", "サイバーキャブが量産") == "사이버캡이"
    for value, source in (("사이버캐브가", "Tesla Robotaxi rides start"), ("사이버캡이 사이버트럭보다", CYBERCAB_SOURCE)):
        assert tf.fix_text(value, source, TERMS) == (value, [])


def test_cybercab_unification_leaves_robotaxi_alone():
    # 저장된 번역(2026-12-24)의 문장: 한 값에 여러 번 나와도 모두 고치고, 함께 나오는 로보택시(Robotaxi)는 바꾸지 않는다
    source = ("Tesla registered a record 416 Cybercabs for its Robotaxi fleet in Texas this morning. Tesla has now registered "
              "a total of 2,862 Cybercab and Model Y robotaxis to date in the state, with 74% being Cybercabs.")
    value = ("로보택시 플릿을 위해 기록적인 416대의 사이버택시를 등록했습니다. 총 2,862대의 사이버택시 및 모델 Y 로보택시를 등록했으며, "
             "이 중 74%가 사이버택시입니다.")
    assert fix(value, source) == (
        "로보택시 플릿을 위해 기록적인 416대의 사이버캡을 등록했습니다. 총 2,862대의 사이버캡 및 모델 Y 로보택시를 등록했으며, "
        "이 중 74%가 사이버캡입니다.")


# ------------------------------------------------------------------ 조사

@pytest.mark.parametrize("value, expected", [
    ("키エンス은", "키엔스는"), ("키エンス이", "키엔스가"), ("키エンス을", "키엔스를"), ("키エンス과", "키엔스와"),
    ("키エンス으로", "키엔스로"), ("키エンス과의", "키엔스와의"),
    ("세라ミック는", "세라믹은"), ("세라ミック가", "세라믹이"), ("세라ミック를", "세라믹을"), ("세라ミック와", "세라믹과"),
    ("세라ミック로", "세라믹으로"), ("세라ミック로부터", "세라믹으로부터"),
    ("황산銅을", "황산구리를"),
    ("키エンス는", "키엔스는"), ("세라ミック으로", "세라믹으로"),          # 이미 맞음
    ("키エンス의", "키엔스의"), ("키エンス에서", "키엔스에서"),            # 받침과 관계없는 조사
    ("키エンス이라는", "키엔스이라는"), ("키エンス들은", "키엔스들은"),    # 받침에 맞추는 조사가 아니면 그대로
    ("키エンス은행", "키エンス은행"),                                      # 조사가 아닌 한글이 이어지면 고치지 않는다
    ("키エンス 은", "키엔스 은"),                                          # 띄어 쓴 말은 조사로 보지 않는다
    ("키エンス(Keyence)은", "키엔스(Keyence)은"),                          # 괄호 뒤의 조사는 그대로
])
def test_fix_josa_after_fixed_word(value, expected):
    assert fix(value) == expected


def test_fix_josa_rieul_and_non_hangul_ending():
    terms = tf.parse_terms({"terms": [{"ja": ["モジュール"], "ko": "모듈"}, {"ja": ["パソコン"], "ko": "PC"}]})
    source = "モジュールとパソコン"
    assert tf.fix_text("モジュール으로 모ジュール를", source, terms)[0] == "모듈로 모듈을"
    assert tf.fix_text("パソコン는 パソコン으로", source, terms)[0] == "PC는 PC으로"     # 로마자로 끝나면 소리를 알 수 없다


# ------------------------------------------------------------------ 고친 내역

def test_fixes_describe_only_around_the_broken_word():
    head, tail = "앞 문장이 길게 이어진다. " * 20, " 뒤 문장도 길게 이어진다." * 20 + " "
    fixed, fixes = tf.fix_text(f"{head}KDDI는 브ロードコム(브로드コム)과 협력{tail}키エンス은", JA_SOURCE, TERMS)
    assert fixed == f"{head}KDDI는 브로드컴과 협력{tail}키엔스는"
    assert fixes == [{"before": "브ロードコム(브로드コム)과", "after": "브로드컴과"},
                     {"before": "키エンス은", "after": "키엔스는"}]
    # 띄어쓰기 없는 긴 글이어도 앞뒤 일부만 남긴다
    _, [entry] = tf.fix_text("가" * 100 + "/라피ダス/" + "나" * 100, JA_SOURCE, TERMS)
    assert "라피ダス" in entry["before"] and "라피더스" in entry["after"] and len(entry["before"]) < 50


def test_fix_is_stable_when_applied_again():
    value = "라피ダス은 브ロードコム(브로드コム)과 キオクシア, 레ゾナック・ホールディング스의 황산銅을"
    fixed, fixes = tf.fix_text(value, JA_SOURCE, TERMS)
    assert fixes and tf.fix_text(fixed, JA_SOURCE, TERMS) == (fixed, [])


# ------------------------------------------------------------------ 독립 검증에서 더한 경계 검사

@pytest.mark.parametrize("value, expected", [
    ("세ラ믹ス", "세ラ믹ス"),                                    # 뒤 조각 바로 뒤가 일본어면 낱말이 끝나지 않았다
    ("에ッジAIX", "엣지AIX"),                                    # 뒤 조각의 로마자가 더 이어지면 그 용어가 아니다
    ("세라ミ라믹", "세라ミ라믹"),                                # 앞뒤 조각의 합이 표기보다 길다
    ("라피ダ스", "라피더스"),                                    # 앞뒤 조각의 합이 표기와 같다
    ("본문 [キオクシア] 투자", "본문 [キオクシア] 투자"),        # 줄 처음이 아닌 [] 는 인용
    ("(이하\nキオクシア)가", "(이하\n키옥시아)가"),              # 괄호는 같은 줄에서만 짝을 맞춘다
    ("브로드컴 (브로드コム)과", "브로드컴과"),
    ("브로드コム (브로드컴)과", "브로드컴과"),
    ("신키옥시아 キオクシア", "신키옥시아 키옥시아"),            # 앞말이 다른 낱말의 끝이면 겹침이 아니다
    ("データ 센터", "데이터센터"),                               # 일본어 뒤의 띄어쓰기
    ("데이터센터ー", "데이터센터"),                              # 일본어 표기에 두 번 나오는 조각(ー)은 둘 다 맞춰 본다
    ("ラピダス 라피다스는", "라피더스 라피더스는"),
    ("라피다스 ラピダス는", "라피더스 라피더스는"),
])
def test_fix_boundaries(value, expected):
    assert fix(value) == expected


def test_fix_josa_same_as_last_letter():
    # 용어의 끝 글자와 같은 말이 이어지면 받침에 맞는 조사일 때만 조사로 본다. 아니면 용어의 남은 조각일 수 있다
    terms = tf.parse_terms({"terms": [{"ja": ["安川"], "ko": "야스카와"}, {"ja": ["日経"], "ko": "닛케이"}]})
    assert tf.fix_text("安川와 협력", "安川", terms)[0] == "야스카와와 협력"
    assert tf.fix_text("닛経이 XTECH", "日経", terms) == ("닛経이 XTECH", [])
    assert tf.fix_text("닛経가 보도", "日経", terms)[0] == "닛케이가 보도"
    assert tf.fix_text("ディスプレイ이", "ディスプレイ", TERMS) == ("ディスプレイ이", [])


def test_longer_broken_shape_wins():
    terms = tf.parse_terms({"terms": [{"ja": ["アイ"], "ko": "가"}],
                            "broken_shapes": [{"broken": "가漢", "ko": "가한"}, {"broken": "가漢字", "ko": "가한자"}]})
    assert tf.fix_text("가漢字", "", terms)[0] == "가한자"


@pytest.mark.parametrize("source, value, expected", [
    # 띄어 쓴 다음 낱말의 앞 글자를 용어의 끝으로 삼키지 않는다
    ("半導体材料の在庫", "반導体 재고가 늘었다", "반도체 재고가 늘었다"),
    ("半導体材料の再編", "半導体 재편", "반도체 재편"),
    ("メモリ", "メモリ 리스크가", "메모리 리스크가"),
    ("センサ", "センサ 서비스", "센서 서비스"),
    ("サーバ", "サーバ 버전", "서버 버전"),
    ("熊本県", "熊本 현지 공장", "구마모토 현지 공장"),
    # 번역에 없던 말을 붙이거나 온전한 옆 낱말을 바꾸지 않는다
    ("半導体製造装置", "半導体 장비", "반도체 장비"),
    ("半導体製造装置", "(半導体 장비)", "(半導体 장비)"),
    ("半導体材料", "반도体 재료", "반도체 재료"),
    # 뒤에 붙은 한글이 용어의 남은 조각일 수 있으면 그대로 둔다
    ("半導体材料", "半導体재고가", "半導体재고가"),
    ("半導体製造装置", "半導体조 장비", "半導体조 장비"),
    ("半導体製造装置", "半導体장비", "半導体장비"),
    ("日立製作所、日立", "日立타치제작소", "日立타치제작소"),
    ("パッケージ", "첨단 パッケージ징", "첨단 パッケージ징"),
    # 짧은 쪽 용어가 목록에 없으면 그대로 둔다
    ("電子部品", "電子 품질", "電子 품질"),
    ("電子部品", "電子품질", "電子품질"),
    ("電子部品", "電子 품은", "電子 품은"),
    ("設備投資", "設備 자금", "設備 자금"),
    ("セラミック", "이 세 ラミック", "이 세 ラミック"),
    # 겹침으로 보고 다음 낱말을 지우지 않는다
    ("ダイヤモンド", "ダイヤモンド 다이아몬드 파운드리", "다이아몬드 다이아몬드 파운드리"),
    ("アップルのアプリケーション", "アップル 애플리케이션", "애플 애플리케이션"),
    ("インド、インドネシア", "インド 인도네시아", "인도 인도네시아"),
    ("チップ、チップレット", "チップ 칩렛", "칩 칩렛"),
    # 어느 용어인지 알 수 없으면 그대로 둔다
    ("東京大学と東京科学大学", "도쿄大学 연구팀", "도쿄大学 연구팀"),
    ("データセンター", "데이터ー센터", "데이터ー센터"),
    ("データセンター", "데이터ー 활용", "데이터ー 활용"),
    ("東京大学", "東京大学교", "東京大学교"),
])
def test_fix_does_not_change_neighbouring_words(source, value, expected):
    assert tf.fix_text(value, source, TERMS)[0] == expected


@pytest.mark.parametrize("source, value, expected", [
    ("電子部品", "電子 부품은", "전자부품은"),                   # 두 글자 이상이고 거기서 낱말이 끝나면 용어의 일부다
    ("電子部品", "電子부품", "전자부품"),
    ("データセンター", "データ 센터의", "데이터센터의"),          # 고친 글이 띄어쓰기만 다르면 표준 띄어쓰기를 따른다
    ("エッジAI", "エッジAI용", "엣지 AI용"),
    ("東京大学", "도쿄大学 연구팀", "도쿄대 연구팀"),
    ("東京大学と東京科学大学", "도쿄과학大学", "도쿄과학대"),
    ("サーバー", "서버ー는", "서버는"),
    ("ナノ", "2ナノ미터 공정", "2나노미터 공정"),
    ("積層", "積層하는 방식", "적층하는 방식"),
    ("センサー", "センサ서는", "센서는"),
    ("ミネベアミツミ", "미네베아ミ쓰미에", "미네베아미쓰미에"),
    ("産業技術総合研究所", "산업기술종합研구소의", "산업기술종합연구소의"),
    ("データセンター", "데이터センター용으로", "데이터센터용으로"),   # 접미사와 조사가 붙은 것은 용어가 끝난 것이다
    ("半導体製造装置", "반도체製造装置용", "반도체 제조 장비용"),
    ("メーカー", "メーカー들은", "제조사들은"),
])
def test_fix_still_joins_certain_pieces(source, value, expected):
    assert tf.fix_text(value, source, TERMS)[0] == expected


def test_broken_shape_is_used_only_where_terms_do_not_apply():
    assert tf.fix_text("반도体材料", "半導体材料", TERMS)[0] == "반도체 소재"
    assert tf.fix_text("반도体製造装置", "半導体製造装置", TERMS)[0] == "반도체 제조 장비"
    assert tf.fix_text("세계반도体市場統計", "世界半導体市場統計", TERMS)[0] == "세계반도체시장통계"
    assert tf.fix_text("반도体 기업", "Chip makers", TERMS)[0] == "반도체 기업"


def test_paren_repeat_needs_whole_left_word():
    # 괄호 앞의 말이 다른 낱말의 끝이면 같은 말의 겹침이 아니다
    assert fix("신키옥시아(키옥シア)가") == "신키옥시아(키옥시아)가"


def test_unify_does_not_touch_part_of_another_word():
    assert tf.fix_text("산을 올라피다지만", "Rapidus", TERMS) == ("산을 올라피다지만", [])
    assert tf.fix_text("산을 라피다지만", "Rapidus", TERMS)[0] == "산을 라피더스만"


def test_standard_spelling_follows_stored_translations():
    # 저장된 번역에서 더 많이 쓰인 표기. 밀려난 표기는 깨진 조각을 맞출 때만 쓰고 통일하지는 않는다
    assert tf.fix_text("アンソロピック와 앤스로ピック", "アンソロピック", TERMS)[0] == "앤트로픽과 앤트로픽"
    assert tf.fix_text("レーザーテック와 레이저테ック", "レーザーテック", TERMS)[0] == "레이저텍과 레이저텍"
    assert tf.fix_text("앤스로픽, 레이저테크", "アンソロピックとレーザーテック", TERMS) == ("앤스로픽, 레이저테크", [])


def test_shinetsu_and_sumitomo_bakelite_use_stored_spelling():
    source = "信越化学と信越化学工業、信越半導体、住友ベークライトが値上げ"
    for value, expected in (("신에츠化学와", "신에쓰화학과"), ("신에쓰化学工業은", "신에쓰화학공업은"), ("信越반도체가", "신에쓰반도체가"),
                            ("스미토모 베이크ライト는", "스미토모베이클라이트는"), ("스미토모베이클ライト는", "스미토모베이클라이트는"),
                            ("住友ベークライト는", "스미토모베이클라이트는")):
        assert tf.fix_text(value, source, TERMS)[0] == expected
    # 깨지지 않은 다른 표기는 통일하지 않는다
    assert tf.fix_text("신에츠화학, 스미토모 베이크라이트", source, TERMS) == ("신에츠화학, 스미토모 베이크라이트", [])


# ------------------------------------------------------------------ 용어 목록 파일

def test_terms_file_contents():
    by_ja = {ja: term for term in TERMS.terms for ja in term.ja}
    assert by_ja["ラピダス"].ko == "라피더스" and by_ja["ラピダス"].en == ("Rapidus",)
    for ja, ko in (("太陽誘電", "태양유전"), ("信越半導体", "신에쓰반도체"), ("信越化学工業", "신에쓰화학공업"),
                   ("信越化学", "신에쓰화학"), ("住友ベークライト", "스미토모베이클라이트"),
                   ("三井化学", "미쓰이화학"), ("硫酸銅", "황산구리"), ("銅張積層板", "동박적층판")):
        assert by_ja[ja].ko == ko
    # 표준 표기로 고친 결과가 다시 다른 용어의 교정 대상이 되지 않는다
    for term in TERMS.terms:
        assert tf.fix_text(term.ko, " ".join(ja for t in TERMS.terms for ja in t.ja), TERMS) == (term.ko, [])
        assert not re.search("라피다스|래피더스", term.ko)


def test_every_term_fixes_whole_and_broken_forms():
    for term in TERMS.terms:
        for ja in term.ja:
            assert tf.fix_text(f"{ja} 관련", ja, TERMS)[0] == f"{term.ko} 관련", ja


@pytest.mark.parametrize("obj, message", [
    ([], "terms"), ({}, "terms"), ({"terms": []}, "terms"), ({"terms": ["x"]}, "1번째"),
    ({"terms": [{"ko": "가"}]}, "ja"), ({"terms": [{"ja": [], "ko": "가"}]}, "ja"),
    ({"terms": [{"ja": "アイ", "ko": "가"}]}, "ja"), ({"terms": [{"ja": ["abc"], "ko": "가"}]}, "가나나 한자"),
    ({"terms": [{"ja": ["アイ"]}]}, "ko"), ({"terms": [{"ja": ["アイ"], "ko": "가イ"}]}, "ko"),
    ({"terms": [{"ja": ["アイ"], "ko": "가"}, {"ja": ["ｱｲ"], "ko": "나"}]}, "겹칩니다"),
    ({"terms": [{"ja": ["アイ"], "ko": "가", "variants": ["가"]}]}, "variants"),
    ({"terms": [{"ja": ["アイ"], "ko": "가", "unify": [""]}]}, "unify"),
    ({"terms": [{"ja": ["アイ"], "ko": "가"}], "broken_shapes": {}}, "broken_shapes"),
    ({"terms": [{"ja": ["アイ"], "ko": "가"}], "broken_shapes": [{"ko": "가"}]}, "broken"),
    ({"terms": [{"ja": ["アイ"], "ko": "가"}], "broken_shapes": [{"broken": "半导体", "ko": "반도체"}]}, "한글과"),
    ({"terms": [{"ja": ["アイ"], "ko": "가"}], "broken_shapes": [{"broken": "반도체", "ko": "반도체"}]}, "한글과"),
    ({"terms": [{"ja": ["アイ"], "ko": "가"}],
      "broken_shapes": [{"broken": "반导", "ko": "반도"}, {"broken": "반导", "ko": "반도체"}]}, "겹칩니다"),
])
def test_parse_terms_rejects_bad_format(obj, message):
    with pytest.raises(ValueError, match=message):
        tf.parse_terms(obj)


def test_load_terms_reads_utf8_file(tmp_path):
    path = tmp_path / "terms.json"
    path.write_text(json.dumps({"terms": [{"ja": ["アイ"], "ko": "가나"}]}, ensure_ascii=False), encoding="utf-8")
    assert tf.load_terms(str(path)).terms == (tf.Term(ja=("アイ",), ko="가나"),)
    with pytest.raises(OSError):
        tf.load_terms(str(tmp_path / "none.json"))
    bad = tmp_path / "bad.json"
    bad.write_text("{", encoding="utf-8")
    with pytest.raises(ValueError):
        tf.load_terms(str(bad))


def test_module_does_not_import_external_clients():
    code = ("import sys; from src.services import tweet_term_fix; "
            "print([m for m in sys.modules if m.startswith(('google', 'httpx', 'requests', 'src.services.tweet_sum'))])")
    result = subprocess.run([sys.executable, "-c", code], cwd=pjt_home_path, capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().splitlines()[-1] == "[]"
