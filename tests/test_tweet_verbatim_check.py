import os
import site

import pytest

src_path = os.path.dirname(__file__)
pjt_home_path = os.path.abspath(os.path.join(src_path, os.pardir))
site.addsitedir(pjt_home_path)

from src.services import tweet_verbatim_check as vc


# ------------------------------------------------------------------ 링크 찾기

@pytest.mark.parametrize("text, links", [
    ("出典：日本経済新聞\nnikkei.com/article/DGXZQO\n…", ["nikkei.com/article/DGXZQO"]),
    ("txbiz.tv-tokyo.co.jp/you/news/post_\n…", ["txbiz.tv-tokyo.co.jp/you/news/post_"]),
    ("https://t.co/WydWq… 와 http://example.com", ["https://t.co/WydWq", "http://example.com"]),
    ("(youtu.be/q-jKP-yZ5TQ?t=10), 참고", ["youtu.be/q-jKP-yZ5TQ?t=10"]),
    ("詳細はnews.jp/i/148をご覧。pse.is/9kweqn.", ["news.jp/i/148", "pse.is/9kweqn"]),             # 앞뒤에 붙은 일본어, 마침표
    ("nikkei.com/article/DGXZQO\nnikkei.com/article/DGXZQO", ["nikkei.com/article/DGXZQO"]),      # 같은 링크는 한 번만
    # 링크가 아닌 것: 회사명, 숫자·버전, 파일 이름, 메일 주소, 종목 코드, 붙여 쓴 문장, 단위
    ("Amazon.com 과 Crypto.com, nikkei.com", []),
    ("3.5/4.0 버전, GPT-5.5/Claude, No.1/No.2, U.S./China", []),
    ("GDP.pdf, config.json/README.md, node.js/React, llama.cpp/ggml", []),
    ("a@example.com/x 와 222800.KQ/", []),
    ("in 2027.More on this, 10km/h", []),
])
def test_find_links(text, links):
    assert vc.find_links(text) == links


@pytest.mark.parametrize("value, missing", [
    ("출처: 니혼게이자이신문\nnikkei.com/article/DGXZQO\n…", []),
    ("출처: 니혼게이자이신문 (nikkei.com/article/DGXZQO...)", []),
    ("[nikkei.com/article/DGXZQO](https://nikkei.com/article/DGXZQO)", []),                       # 마크다운 링크
    ("nikkei.com/article/DGXZQOUC", []),                                                          # 잘린 링크를 이어 쓴 것
    ("출처: 니혼게이자이신문", ["nikkei.com/article/DGXZQO"]),
    ("닛케이닷컴/아티클/DGXZQO", ["nikkei.com/article/DGXZQO"]),
    ("nikkei.com/article/DGXZQ0", ["nikkei.com/article/DGXZQO"]),
    ("", ["nikkei.com/article/DGXZQO"]),
    (None, []),
])
def test_find_missing_links(value, missing):
    assert vc.find_missing_links(value, "出典：日本経済新聞\nnikkei.com/article/DGXZQO\n…") == missing


# ------------------------------------------------------------------ 끝 줄의 링크 되살리기

SOURCE = "【東芝、増産へ】\n\n東芝は増産する。\n\n出典：産経新聞\nsankei.com/article/202610\n…"
BODY = "【도시바, 증산】\n\n도시바는 증산한다.\n\n출처: 산케이신문"
RESTORED = BODY + "\nsankei.com/article/202610\n…"


@pytest.mark.parametrize("value", [
    BODY,                                                  # 링크 앞에서 끝남
    BODY + "\n\n",
    BODY + "\n…",                                          # 링크만 빠지고 … 은 남음
    BODY + "\n산케이닷컴/아티클/202610\n…",                # 한글로 읽어 적음 (2026-10 시험의 실제 답)
    BODY + "\n산케이.컴/아티클/202610",
    BODY + "\nsankei.com/article/20261\n...",              # 글자가 바뀐 링크 줄
])
def test_restore_tail_links(value):
    fixed, [fix] = vc.restore_tail_links(value, SOURCE)
    assert fixed == RESTORED
    assert fix["after"] == "출처: 산케이신문\nsankei.com/article/202610\n…"
    assert fix["before"].startswith("출처: 산케이신문") and value.rstrip().endswith(fix["before"])


@pytest.mark.parametrize("source, value, expected", [
    # 링크가 둘이면 하나만 빠져도 끝 줄 전체를 원문대로
    ("出典：日経\nnikkei.com/a/1\n…\nnikkei.com/a/2\n…", "출처: 닛케이\nnikkei.com/a/1\n…",
     "출처: 닛케이\nnikkei.com/a/1\n…\nnikkei.com/a/2\n…"),
    ("出典：TECH+\nnews.mynavi.jp/techplus/artic\n…", "출처: 테크플러스\n뉴스.마이나비.제이피/테크플러스/아티클\n…",
     "출처: 테크플러스\nnews.mynavi.jp/techplus/artic\n…"),
    # 원문이 링크뿐인 글
    ("morganstanley.com/content/dam/im\n…", "모건스탠리닷컴/콘텐츠/담/임", "morganstanley.com/content/dam/im\n…"),
])
def test_restore_tail_links_other_shapes(source, value, expected):
    assert vc.restore_tail_links(value, source)[0] == expected


@pytest.mark.parametrize("source, value", [
    (SOURCE, RESTORED),                                                                  # 빠진 것이 없으면 그대로
    (SOURCE, BODY + "\nsankei.com/article/202610\n..."),                                 # "…" 표기만 다름
    (SOURCE, "【도시바, 증산】\n\n도시바는"),                                              # 번역이 중간에 끊김
    (SOURCE, "【도시바, 증산】\n\n도시바는 증산한다.\n생산도 늘린다.\n\n출처: 산케이신문"),    # 줄 수가 다름
    (SOURCE, BODY + " 산케이닷컴/아티클/202610\n…"),                                      # 되살려도 바뀐 링크가 본문에 남음
    (SOURCE, BODY + " sankei.com/article/2026\n…"),
    ("出典：EETimes eetimes.itmedia.co.jp/ee/articles/26\n…", "출처: EETimes"),           # 링크가 출처와 같은 줄
    ("記事 nikkei.com/a/1\nを読む\npse.is/9\n…", "기사\n를 읽다\npse.is/9\n…"),            # 빠진 링크가 끝 줄에 없음
    (SOURCE, ""),
    (SOURCE, None),
    (None, BODY),
])
def test_restore_tail_links_keeps_value_when_unsure(source, value):
    assert vc.restore_tail_links(value, source) == (value, [])


def test_restore_tail_links_does_not_take_normal_last_line_as_link():
    # "/" 가 있는 정상 본문 줄은 링크로 보고 지우지 않는다. 줄 수가 맞지 않아 그대로 둔다
    source = "対象\nメモリー/ロジック\nnikkei.com/article/DGXZQO\n…"
    assert vc.restore_tail_links("대상\n3.5세대/메모리/로직\n…", source) == ("대상\n3.5세대/메모리/로직\n…", [])
    assert vc.restore_tail_links("대상\n메모리/로직", source)[0] == "대상\n메모리/로직\nnikkei.com/article/DGXZQO\n…"
    assert vc.restore_tail_links("대상\n3.5세대/로직", source)[0] == "대상\n3.5세대/로직\nnikkei.com/article/DGXZQO\n…"


# ------------------------------------------------------------------ 한글로 읽어 적은 약어

@pytest.mark.parametrize("value, source, expected", [
    # 2026-10 시험의 실제 답
    ("단백질을 생성하는 에이아이나 이를 지원하는 에이아이인 '프로테인 에이아이'가", "タンパク質を生成するAIや「プロテインAI」",
     "단백질을 생성하는 AI나 이를 지원하는 AI인 '프로테인 AI'가"),
    ("메모리 반도체 ‘에이치비엠’의 가격", "メモリー半導体「HBM」の価格", "메모리 반도체 ‘HBM’의 가격"),
    ("대기업 에스케이하이닉스가", "大手SKハイニックスが", "대기업 SK하이닉스가"),
    ("【제이엑스 금속, 폐반도체】 제이엑스금속이", "【JX金属、廃半導体】JX金属が", "【JX 금속, 폐반도체】 JX금속이"),
    ("에이치비엠4와 티에스엠씨에서", "HBM4とＴＳＭＣで", "HBM4와 TSMC에서"),                       # 뒤의 숫자, 전각 로마자
])
def test_fix_acronyms(value, source, expected):
    assert vc.fix_acronyms(value, source)[0] == expected


def test_fix_acronyms_reports_changed_words():
    assert vc.fix_acronyms("에이아이가 로봇을 조작하고 에이아이를 쓴다", "AIがロボットを操作")[1] == [
        {"before": "에이아이가", "after": "AI가"}, {"before": "에이아이를", "after": "AI를"}]


@pytest.mark.parametrize("value, source", [
    ("오픈에이아이의 새 모델", "OpenAIの新AIモデル"),                            # 다른 낱말의 일부
    ("에이엠디(AMD)와 TSMC(티에스엠씨)", "AMDとTSMC"),                          # 읽는 법을 함께 적은 것
    ("에이유오(AUO)는 공장을 짓고 에이유오가 투자한다", "AUOは工場を建てる"),
    ("무산을 이유로, 아이디어를, 아이티 지진", "EUの理由、IDのアイデア、ITとハイチ"),   # 짧은 읽기는 정상 낱말일 수 있다
    ("에스케이하이닉스", "SKの株価とハイニックス"),                              # 원문에서는 붙어 있지 않음
    ("에스에이치 공사", "SA株式会社"),                                          # 더 긴 약어(SH)의 앞부분
    ("에이아이티 기술", "AI技術"),
    ("에이아이가 늘었다", "人工知能が増えた"),                                   # 원문에 약어가 없음
    ("에이아이가 늘었다", "OpenAIとAIxxが増えた @AI example.com/AI"),            # 다른 낱말·계정·링크의 일부
    ("SK하이닉스와 AI 반도체, HBM", "SKハイニックスとAI半導体、HBM"),
    ("", "AI"),
    (None, "AI"),
    ("에이아이가", None),
])
def test_fix_acronyms_keeps_value_when_unsure(value, source):
    assert vc.fix_acronyms(value, source) == (value, [])
