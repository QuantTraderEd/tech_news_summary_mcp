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
                  "브로드コム（브로드컴）과", "브로드컴 ブロードコム과", "ブロードコム 브로드컴과"):
        assert fix(f"KDDI는 {value} 기술 실증") == "KDDI는 브로드컴과 기술 실증", value
    assert fix("ラピダス(라피다스)는") == "라피더스는"
    # 괄호 안이 다른 말이면(영문 병기, 설명) 그대로 둔다
    assert fix("브로드コム(Broadcom)과") == "브로드컴(Broadcom)과"
    assert fix("동판積層板(구리)") == "동박적층판(구리)"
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
    assert [term.ko for term in TERMS.terms if term.en] == ["라피더스"]
    assert tf.fix_text("키옥시ア와 세라ミック", "Kioxia and Kyocera ceramic", TERMS) == ("키옥시ア와 세라ミック", [])


def test_only_rapidus_is_unified():
    # 표기 통일은 사용자가 정한 Rapidus 에만 켠다. 다른 용어의 이표기는 깨지지 않았으면 그대로 둔다
    assert [term.ko for term in TERMS.terms if term.unify] == ["라피더스"]
    value = "데이터 센터, 인코포레이티드, 일본경제신문, 에지 AI, 도쿄대학교"
    assert tf.fix_text(value, JA_SOURCE, TERMS) == (value, [])


# ------------------------------------------------------------------ 조사

@pytest.mark.parametrize("value, expected", [
    ("키エンス은", "키엔스는"), ("키エンス이", "키엔스가"), ("키エンス을", "키엔스를"), ("키エンス과", "키엔스와"),
    ("키エンス으로", "키엔스로"), ("키エンス과의", "키엔스와의"),
    ("세라ミック는", "세라믹은"), ("세라ミック가", "세라믹이"), ("세라ミック를", "세라믹을"), ("세라ミック와", "세라믹과"),
    ("세라ミック로", "세라믹으로"), ("세라ミック로부터", "세라믹으로부터"),
    ("황산銅을", "황산구리를"),
    ("키エンス는", "키엔스는"), ("세라ミック으로", "세라믹으로"),          # 이미 맞음
    ("키エンス의", "키엔스의"), ("키エンス에서", "키엔스에서"),            # 받침과 관계없는 조사
    ("키エンス은행", "키엔스은행"), ("키エンス이라는", "키엔스이라는"),    # 조사인지 확실하지 않으면 그대로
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


# ------------------------------------------------------------------ 용어 목록 파일

def test_terms_file_contents():
    by_ja = {ja: term for term in TERMS.terms for ja in term.ja}
    assert by_ja["ラピダス"].ko == "라피더스" and by_ja["ラピダス"].en == ("Rapidus",)
    for ja, ko in (("太陽誘電", "태양유전"), ("信越半導体", "신에츠 반도체"), ("信越化学工業", "신에츠화학공업"),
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
