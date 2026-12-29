import ast
import inspect
import os
import signal
import site
import sys

import pytest

src_path = os.path.dirname(__file__)
pjt_home_path = os.path.abspath(os.path.join(src_path, os.pardir))
site.addsitedir(pjt_home_path)

from src.services import tweet_amount_check
from src.services import tweet_amount_check_en
from src.services import tweet_quality_check as qc
from src.services import tweet_summarizer
from src.services import tweet_summary_backfill as sb
from src.services import tweet_term_fix
from src.services import tweet_verbatim_check

# tweet_summary_backfill 에서 옮겨 온 이름. 과거 글 보완 도구와 단건 URL CLI 가 tweet_summary_backfill.<이름> 으로도 쓴다.
# 검사·교정 함수의 동작은 tests/test_tweet_summary_backfill.py 가 그 이름으로 시험한다
MOVED_NAMES = [
    # 필드·사유 상수
    "SUMMARY_FIELDS", "REASON_NON_KOREAN", "REASON_MIXED_SCRIPT", "REASON_UNTRANSLATED_QUOTE", "REASON_JAPANESE_LEFTOVER",
    "REASON_AMOUNT_MISMATCH", "REASON_LINK_CHANGED",
    # 검사
    "_KANA_LETTER_PATTERN", "_KANA_KANJI_PATTERN", "_HANGUL_PATTERN", "_MIXED_SCRIPT_EXCLUDE_PATTERN",
    "_MIXED_SCRIPT_QUOTED_PATTERN", "_MIXED_SCRIPT_NUMBER_WORDS", "_MIXED_SCRIPT_UNITS", "_PAREN_PATTERN",
    "has_kana", "looks_non_korean", "_char_script", "_script_runs", "_in_source", "_mixed_script_reason",
    "find_mixed_script", "find_japanese_leftover", "find_untranslated_quote",
    # 교정·판정
    "_MISSING_LINK_FINDING", "_show_text", "fix_summary_value", "_finding_word", "find_value_problem", "_problem_score",
    "describe_problems",
    # 지시
    "_ABBREVIATIONS_IN_LATIN", "_NAMES_IN_HANGUL", "_FIRST_TRANSLATION_INSTRUCTION", "_KEEP_FACTS", "_FIRST_TITLE_INSTRUCTION",
    "FIRST_REQUEST_INSTRUCTIONS", "_DOMESTIC_PATTERN", "DOMESTIC_WORDS_INSTRUCTION", "_AS_EARLY_AS_PATTERN",
    "AS_EARLY_AS_INSTRUCTION", "first_request_instructions", "RETRY_JAPANESE_ANSWER", "RETRY_NON_KOREAN_ANSWER",
    "RETRY_BROKEN_WORDS", "RETRY_WRONG_AMOUNTS", "RETRY_CHANGED_LINKS", "retry_instruction",
]
# 외부에 접속하지 않는 모듈. 서로와 표준 라이브러리만 import 한다
PURE_MODULES = [qc, tweet_term_fix, tweet_amount_check, tweet_amount_check_en, tweet_verbatim_check]


def parse_module(module):
    with open(module.__file__, encoding="utf-8") as f:
        return ast.parse(f.read())


def module_bindings(module) -> dict:
    """파일의 맨 바깥에서 정의하거나 대입한 이름 -> 그 구문 목록 (import 로 가져온 이름은 넣지 않는다).
    if·try·for·with 블록 안과 튜플 대입도 넣고, 함수·클래스 안은 넣지 않는다"""
    bindings = {}

    def visit(node, statement):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            bindings.setdefault(node.name, []).append(node)
            return
        if isinstance(node, ast.stmt):
            statement = node
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
            bindings.setdefault(node.id, []).append(statement)
        for child in ast.iter_child_nodes(node):
            visit(child, statement)

    visit(parse_module(module), None)
    return bindings


def imported_modules(tree) -> set:
    """파일 안의 모든 import (함수 안의 것 포함). from src.services import x 는 src.services.x 로 적는다"""
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            base = "." * node.level + (node.module or "")
            names.update(f"{base}.{alias.name}" if base == "src.services" else base for alias in node.names)
    return names


# ------------------------------------------------------------------ Q-1 옮긴 이름

@pytest.mark.parametrize("name", MOVED_NAMES)
def test_moved_name_is_same_object_in_backfill(name):
    assert getattr(sb, name) is getattr(qc, name)


def test_backfill_does_not_define_moved_names_again():
    """같은 글자의 문자열과 정규식(re 의 캐시)은 따로 만들어도 is 가 참이므로, 다시 정의한 곳이 없는지도 본다"""
    defined = module_bindings(sb)
    assert "summarize_with_checks" in defined
    assert defined.keys().isdisjoint(MOVED_NAMES)


# ------------------------------------------------------------------ Q-2 import

def test_quality_check_does_not_import_summarizer_or_external_modules():
    """tweet_summarizer 가 이 모듈을 가져다 쓰므로 반대로 import 하면 순환이 된다. GCS·Gemini 도 부르지 않는다"""
    imported = imported_modules(parse_module(qc))
    assert "src.services.tweet_term_fix" in imported
    parts = {part for name in imported for part in name.split(".")}
    assert parts.isdisjoint({"tweet_summarizer", "tweet_summary_backfill", "google"})
    assert not [part for part in parts if part.startswith("gcs_")]


@pytest.mark.parametrize("module", PURE_MODULES, ids=lambda module: module.__name__.rpartition(".")[2])
def test_quality_check_and_its_modules_import_only_each_other_and_stdlib(module):
    others = {name for name in imported_modules(parse_module(module)) - {pure.__name__ for pure in PURE_MODULES}
              if name.split(".")[0] not in sys.stdlib_module_names}
    assert others == set()


# ------------------------------------------------------------------ Q-3 한글 비율 패턴

def test_summarizer_ratio_pattern_is_same_object():
    assert tweet_summarizer._KOREAN_RATIO_EXCLUDE_PATTERN is qc._KOREAN_RATIO_EXCLUDE_PATTERN
    # 같은 정규식을 다시 compile 해도 is 가 참이므로(re 의 캐시), 새로 만들지 않고 가져다 쓰는지도 본다
    for node in module_bindings(tweet_summarizer).get("_KOREAN_RATIO_EXCLUDE_PATTERN", []):
        value = getattr(node, "value", None)
        assert isinstance(value, (ast.Attribute, ast.Name))
        assert getattr(value, "attr", getattr(value, "id", None)) == "_KOREAN_RATIO_EXCLUDE_PATTERN"


# ------------------------------------------------------------------ P 번역 머리말 (strip_translation_preface)

PREFACE_BODY = "수정된 시장 중립형(market neutral) 롱/숏 포트폴리오 현황.\n\n현금 70%, 주식 30%."

# 2026-12-11 ~ 12-17 저장분에서 많이 나온 첫 줄 12가지
FREQUENT_PREFACES = [
    "다음은 요청하신 텍스트의 자연스러운 한국어 번역입니다.",
    "다음은 요청하신 텍스트의 한국어 번역입니다:",
    "다음은 제공해주신 텍스트의 자연스러운 한국어 번역입니다:",
    "다음은 요청하신 텍스트의 자연스러운 한국어 번역입니다:",
    "다음은 자연스러운 한국어 번역입니다:",
    "다음은 제공해주신 텍스트의 한국어 번역입니다.",
    "다음은 제공해주신 텍스트의 한국어 번역입니다:",
    "다음은 한국어 번역입니다:",
    "다음은 제시된 텍스트의 한국어 번역입니다:",
    "다음은 제시된 텍스트의 자연스러운 한국어 번역입니다.",
    "다음은 제시된 영문 텍스트의 자연스러운 한국어 번역입니다.",
    "다음은 제시된 영문 텍스트의 한국어 번역입니다.",
]
# 끝에 메모가 붙어 하류(tech_news_search)의 패턴으로 지워지지 않은 첫 줄 4건
PREFACES_WITH_NOTE = [
    "다음은 요청하신 텍스트의 자연스러운 한국어 번역입니다. (금융/투자 업계의 실무적인 톤을 살렸습니다.)",
    "다음은 자연스러운 한국어 번역입니다 (인터넷/커뮤니티 톤 반영):",
    "다음은 자연스러운 한국어 번역입니다 (코인/주식 커뮤니티의 은어와 톤을 살렸습니다):",
    "다음은 제시해주신 영문 텍스트의 한국어 번역입니다. 문장의 잘린 부분(colla...)은 문맥상 '금융붕괴(financial collapse)'를 "
    "의미하므로 자연스럽게 완성하여 번역했습니다.",
]
ENGLISH_PREFACES = [
    "Here is the translation into Korean:",
    "Here is the translation of the text into Korean:",
    "Here is the natural Korean translation of the text:",
    "Here's the Korean translation:",
]


@pytest.mark.parametrize("separator", ["\n\n---\n", "\n\n---\n\n"], ids=["body_next_line", "blank_line_before_body"])
@pytest.mark.parametrize("preface", FREQUENT_PREFACES + PREFACES_WITH_NOTE + ENGLISH_PREFACES + ["아래는 번역된 텍스트입니다:"])
def test_strip_translation_preface_removes_only_the_preface(preface, separator):
    """P-1·P-2: 첫 줄과 빈 줄·구분선을 지우고 본문은 그대로 둔다. 본문 안의 구분선과 끝의 공백도 그대로다"""
    for body in (PREFACE_BODY, f"{PREFACE_BODY}\n\n---\n\n이어지는 본문 \n"):
        assert qc.strip_translation_preface(preface + separator + body) == (body, True)


def test_strip_translation_preface_ignores_blank_before_preface():
    """P-1: 머리말 앞에 공백·빈 줄이 있어도 지운다"""
    assert qc.strip_translation_preface(f"\n 다음은 한국어 번역입니다:\n\n---\n{PREFACE_BODY}") == (PREFACE_BODY, True)


@pytest.mark.parametrize("ending", ["\n---", "\n\n---\n", " \n---  \n\n"])
def test_strip_translation_preface_removes_last_separator_only_with_preface(ending):
    """P-1: 값 끝에 홀로 남은 구분선은 머리말을 지웠을 때만 지운다"""
    assert qc.strip_translation_preface(f"다음은 한국어 번역입니다:\n\n---\n{PREFACE_BODY}{ending}") == (PREFACE_BODY, True)
    assert qc.strip_translation_preface(PREFACE_BODY + ending) == (PREFACE_BODY + ending, False)


@pytest.mark.parametrize("value", [
    "",
    PREFACE_BODY,
    "다음은 ERCOT의 전체 배치 제로 검증 및 감사 보고서입니다. ercot.com/files/docs/202…",
    "다음은 2027년 메타의 주요 과제입니다:\n\n1. 2027년 상반기에 대기업용 AI 비서를 출시합니다.",
    "다음은 삼성전자의 3분기 실적입니다.\n\n---\n매출 79조 원",                       # "번역"이 없음
    "Here is the full report:\n\n---\n매출 79조 원",                                # translation 이 없음
    "다음은 딥엘의 번역 품질 평가 결과입니다:\n\n1. 영어 92점",                          # 구분선이 없음
    "다음은 한국어 번역입니다:\n---\n본문",                                           # 빈 줄이 없음 (마크다운 제목 꼴)
    f"{PREFACE_BODY}\n\n다음은 한국어 번역입니다:\n\n---\n본문",                      # 첫 줄이 아님
    "다음은 요청하신 텍스트의 한국어 번역입니다:",                                          # 본문이 없음
    "다음은 요청하신 텍스트의 한국어 번역입니다:\n\n---\n",
    "다음은 요청하신 텍스트의 한국어 번역입니다:\n\n---\n\n---",
])
def test_strip_translation_preface_leaves_other_values(value):
    """P-3: 머리말이 아닌 첫 줄과 본문이 없는 값은 그대로 둔다"""
    assert qc.strip_translation_preface(value) == (value, False)


@pytest.mark.parametrize("first_line, stripped", [
    ("다음은 번역입니다. 자연스러운 번역입니다:", True),
    ("다음은 번역본입니다 (직역입니다. (초안)) :.", True),
    ("다음은 번역입니다 (직역) 결과입니다 (의역)", True),
    ("다음은 번역 (직역) 결과입니다.", True),
    ("다음은 번역입니다 (직역) (의역):", True),
    ("Here is the translation: Korean translation:", True),
    ("다음은 번역입니다 (직역) 이어지는 글:", False),                # 괄호 메모 뒤에 글이 있음
    ("다음은 번역입니다 (직역:", False),                          # 괄호를 닫지 않음
    ("다음은 번역입니다 . . (직역)", False),                      # 부호가 두 번 떨어져 있음
    ("다음은 결과입니다: 번역", False),                           # "번역" 뒤에 "입니다"가 없음
    ("Here is the translations:", False),
    ("Here is the translation: 본문", False),
])
def test_strip_translation_preface_with_repeated_words_in_first_line(first_line, stripped):
    """첫 줄에 "번역"·"입니다"·괄호가 여러 번 나와도 줄 끝까지 머리말 꼴로 끝나는지로 정한다"""
    value = f"{first_line}\n\n---\n{PREFACE_BODY}"
    assert qc.strip_translation_preface(value) == ((PREFACE_BODY, True) if stripped else (value, False))


PREFACE_LINE = "다음은 한국어 번역입니다"
PREFACE = f"{PREFACE_LINE}:\n\n---\n"
LONG = 20_000


@pytest.mark.parametrize("value, body", [
    (f"{PREFACE_LINE}{' ' * LONG}x", None),
    (f"{PREFACE_LINE}{' ' * LONG}\n\n본문", None),
    (f"{PREFACE_LINE}{chr(9) * LONG}x", None),
    (f"{PREFACE_LINE}{chr(9) * LONG}:\n\n---\n본문", "본문"),
    (f"{PREFACE_LINE}{'(' * LONG}x", None),
    (f"{PREFACE_LINE}{'(' * LONG}):\n\n---\n본문", "본문"),
    (f"{PREFACE_LINE}{'입니다()' * (LONG // 5)}x", None),
    (f"{PREFACE_LINE}{'번역입니다 ' * (LONG // 6)}x", None),
    (f"Here is the{' translation:' * (LONG // 13)}x", None),
    (f"{PREFACE_LINE}:\n\n{'-' * LONG}x", None),
    (f"{PREFACE_LINE}:\n\n{'-' * LONG}\n본문", "본문"),
    (f"{PREFACE_LINE}:{chr(10) * LONG}본문", None),
    (f"{PREFACE_LINE}:{chr(10) * LONG}---{chr(10) * LONG}본문", "본문"),
    (f"{PREFACE}본문{' ' * LONG}x", f"본문{' ' * LONG}x"),
    (f"{PREFACE}본문{chr(10) * LONG}x", f"본문{chr(10) * LONG}x"),
    (f"{PREFACE}본문{chr(10) * LONG}---{chr(10) * LONG}", "본문"),
    (f"{PREFACE}본문\n{'-' * LONG}x", f"본문\n{'-' * LONG}x"),
], ids=["spaces", "spaces_no_separator", "tabs", "tabs_preface", "parens", "parens_preface", "repeated_ending_with_parens",
        "repeated_words", "repeated_english", "dashes", "dashes_preface", "blank_lines", "blank_lines_preface",
        "spaces_in_body", "blank_lines_in_body", "blank_lines_around_last_separator", "dashes_in_body"])
def test_strip_translation_preface_is_fast_on_long_runs(value, body):
    """공백·괄호·구분선·빈 줄이 수만 개 이어져도 1초 안에 끝난다 (길이에 비례). 넘기면 기다리지 않고 멈춰 실패한다"""
    def stop(signum, frame):
        raise TimeoutError("1초 안에 끝나지 않음")

    previous = signal.signal(signal.SIGALRM, stop)
    signal.setitimer(signal.ITIMER_REAL, 1.0)
    try:
        result = qc.strip_translation_preface(value)
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)
    assert result == ((value, False) if body is None else (body, True))


def test_backfill_does_not_strip_preface():
    """일일 게이트만 머리말을 지운다. 과거 글 보완 도구의 결과는 그대로다"""
    assert not hasattr(sb, "strip_translation_preface")
    preface = f"다음은 한국어 번역입니다:\n\n---\n{PREFACE_BODY}"
    assert sb.fix_summary_value(preface, "Updated mkt neutral long/short book.", tweet_term_fix.load_terms(),
                                "translated_text") == (preface, [])


# ------------------------------------------------------------------ 재요청에만 넣는 식별자 지시 (RETRY_KEEP_IDENTIFIERS)

def test_identifier_instruction_text():
    """티커와 모델·버전·라이브러리 이름의 예를 들고, 제목·요약에도 쓰므로 링크를 넣으라는 뜻으로 읽힐 말은 하지 않는다"""
    instruction = qc.RETRY_KEEP_IDENTIFIERS
    for word in ("($NVDA)", "gpt-oss-120b", "K3.1", "Three.js", "exception", "never spell out their letters in Hangul"):
        assert word in instruction
    for word in ("web", "address", "link", "url", "http"):
        assert word not in instruction.lower()


def test_identifier_instruction_is_only_for_daily_retry():
    """과거 글 보완 도구와 함께 쓰는 지시(첫 요청, 사유별)에는 넣지 않고, 보완 도구는 이 이름을 가져다 쓰지 않는다"""
    assert "RETRY_KEEP_IDENTIFIERS" not in vars(sb)
    source = "東芝は2027年度にも国内で国産CPUを1209億ドルで量産する。 nikkei.com/article/ を参照"       # 덧붙는 지시가 모두 있는 원문
    values = ["東芝は量産する", "Toshiba", "도시バ, 120억 달러", "도시바, 120억 달러", "도시바가 양산한다"]
    shared = [*qc.FIRST_REQUEST_INSTRUCTIONS.values(), *qc.first_request_instructions(source).values()]
    for name in qc.SUMMARY_FIELDS:
        problems = [(value, qc.find_value_problem(value, source, name)) for value in values]
        shared += [qc.retry_instruction(value, source, problem, name) for value, problem in problems if problem]
    assert len(shared) == 6 + 13
    assert not [instruction for instruction in shared if "one more exception" in instruction]


@pytest.mark.parametrize("source, value", [
    ("gpt-oss-120b was ahead of Gemma 4 31B and Kimi K3.1 Pro", "gpt-oss-120b였습니다. 젬마 4 31B와 키미 K3.1 프로보다 앞섰습니다."),
    ("A1.2 from Characterai uses Three.js", "Characterai의 A1.2는 Three.js를 씁니다."),
    ("$NKE\n dropped Kevin Durant over the same issue Monday.", "$NKE는 월요일 케빈 듀란트와 계약을 해지했습니다."),
    ("新モデルgpt-oss-120bとK3.1を発表し、$NVDAが上昇した", "새 모델 gpt-oss-120b와 K3.1을 발표했고 $NVDA가 올랐습니다."),
])
def test_values_with_identifiers_kept_as_in_source_pass(source, value):
    """식별자 지시를 따른 답이 교정으로 바뀌거나 섞인 문자로 다시 걸리지 않는다"""
    terms = tweet_term_fix.load_terms()
    for name in qc.SUMMARY_FIELDS:
        assert qc.fix_summary_value(value, source, terms, name) == (value, [])
        assert qc.find_value_problem(value, source, name) is None


# ------------------------------------------------------------------ 일본어가 아닌 원문의 금액 자릿수 (english_amounts)

# 원문과 틀린 값은 실제로 저장된 글이다
FAB = ("Samsung and TSMC alone committing more than $400 Billion to build chips in the USA. \n"
       "AI is the catalyst to re-industrialize America. ")
FAB_WRONG = "삼성과 TSMC 두 회사만 해도 미국 내 반도체 생산에 400억 달러 이상을 투자하기로 한 가운데, AI는 미국의 재산업화를 이끌고 있습니다."
FAB_RIGHT = FAB_WRONG.replace("400억", "4,000억")
FAB_FINDING = "'400억 달러' (400억 달러): 원문의 $400 Billion 과 자릿수가 다른 금액"
FAB_DIGITS = f"{qc.RETRY_WRONG_AMOUNT_DIGITS} In Korean, some of the amounts in the text are: $400 Billion = 4,000억 달러"
JA_AMOUNT = "韓国の9月の輸出は1209億ドル（約18兆円）だった。"
JA_DOLLAR = "東芝は$5 billionを投資すると発表した。"          # 일본어 금액 대조가 읽지 못하는 표기라 걸지 않는다


def both_ways(value, source, name):
    """인자 없이 부른 판정·지시와 english_amounts=True 로 부른 것"""
    results = []
    for options in ({}, {"english_amounts": True}):
        problem = qc.find_value_problem(value, source, name, **options)
        results.append((problem, problem and qc.retry_instruction(value, source, problem, name, **options)))
    return results


@pytest.mark.parametrize("name", qc.SUMMARY_FIELDS)
def test_english_amount_is_checked_only_when_asked(name):
    """자릿수가 틀린 금액은 english_amounts 를 줄 때만 걸린다. 맞는 금액은 주어도 통과한다"""
    before, after = both_ways(FAB_WRONG, FAB, name)
    assert before == (None, None)
    assert after == ({"reason": "amount_mismatch", "findings": [FAB_FINDING]}, FAB_DIGITS)
    assert both_ways(FAB_RIGHT, FAB, name) == [(None, None)] * 2


@pytest.mark.parametrize("value, source, reason", [
    ("수출은 1209억 달러(약 18조 엔)였다", JA_AMOUNT, None),
    ("수출은 120억 달러(약 18조 엔)였다", JA_AMOUNT, "amount_mismatch"),
    ("블룸버グ에 따르면 수출은 120억 달러", JA_AMOUNT, "mixed_script"),
    ("韓国 수출은 120억 달러였다", JA_AMOUNT, "japanese_leftover"),
    ("韓国の輸出は1209億ドル", JA_AMOUNT, "non_korean"),
    ("도시바는 5억 달러를 투자한다고 발표했다", JA_DOLLAR, None),
    ("블룸버グ에 따르면 도시바는 5억 달러를 투자한다", JA_DOLLAR, "mixed_script"),
])
def test_english_amounts_does_not_change_japanese_source(value, source, reason):
    """원문이 일본어이면 english_amounts 를 줘도 판정과 재요청 지시가 주지 않은 것과 같다"""
    for name in qc.SUMMARY_FIELDS:
        before, after = both_ways(value, source, name)
        assert before == after and (before[0] and before[0]["reason"]) == reason
        assert qc.RETRY_WRONG_AMOUNT_DIGITS not in (after[1] or "")


def test_japanese_source_case_would_be_flagged_as_english():
    """위의 JA_DOLLAR 는 일본어 원문이라서 걸리지 않는 것이다. 영어 원문의 검사로는 걸린다"""
    assert tweet_amount_check_en.find_wrong_amounts("도시바는 5억 달러를 투자한다고 발표했다", JA_DOLLAR) != []


@pytest.mark.parametrize("value, reason, findings", [
    # 사유는 앞의 것, 걸린 곳은 모두
    (f"블룸버グ에 따르면 {FAB_WRONG}", "mixed_script", ["'グ' (블룸버グ에): 한글 바로 뒤의 가나", FAB_FINDING]),
    # 두 검사가 잡은 같은 낱말은 한 번만 센다
    ("삼성과 TSMC가 400억 달러グ를 투자합니다.", "mixed_script", ["'グ' (달러グ를): 한글 바로 뒤의 가나"]),
    # 한국어가 아닌 값에서는 금액을 보지 않는다
    ("三星電子 台積電 米国 半導体 工場 投資 400억 달러", "non_korean", ["한국어가 아닌 값: 三星電子 台積電 米国 半導体 工場 投資 400억 달러"]),
])
def test_english_amount_with_other_problems(value, reason, findings):
    problem = qc.find_value_problem(value, FAB, "title", english_amounts=True)
    assert problem == {"reason": reason, "findings": findings}


def test_retry_instruction_for_english_amount():
    """자릿수 지시와 원문 금액의 한국어 표기를 준다. 금액만 걸렸으면 낱말이 깨졌다는 지시는 넣지 않고, 일본어 쪽 지시도 쓰지 않는다"""
    both = f"블룸버グ에 따르면 {FAB_WRONG}"
    link = f"{FAB}\nMore: trendforce.com/news/ for details"
    cases = [
        (FAB_WRONG, FAB, "amount_mismatch", FAB_DIGITS),
        (both, FAB, "mixed_script", f"{qc.RETRY_BROKEN_WORDS}\n{FAB_DIGITS}"),
        (FAB_WRONG, link, "amount_mismatch", f"{FAB_DIGITS}\n{qc.RETRY_CHANGED_LINKS}\ntrendforce.com/news/"),
        (f"블룸버グ에 따르면 {FAB_RIGHT}", FAB, "mixed_script", qc.RETRY_BROKEN_WORDS),
        ("Samsung and TSMC", FAB, "non_korean", qc.RETRY_NON_KOREAN_ANSWER),
    ]
    for value, source, reason, expected in cases:
        problem = qc.find_value_problem(value, source, "translated_text", english_amounts=True)
        assert problem["reason"] == reason
        assert qc.retry_instruction(value, source, problem, "translated_text", english_amounts=True) == expected
    # 인자를 주지 않으면 지시도 전과 같다
    problem = qc.find_value_problem(both, FAB, "translated_text")
    assert qc.retry_instruction(both, FAB, problem, "translated_text") == qc.RETRY_BROKEN_WORDS


def test_retry_instruction_for_english_amount_without_guide(monkeypatch):
    monkeypatch.setattr(tweet_amount_check_en, "amount_guide", lambda value, source: "")
    problem = qc.find_value_problem(FAB_WRONG, FAB, "title", english_amounts=True)
    assert qc.retry_instruction(FAB_WRONG, FAB, problem, "title", english_amounts=True) == qc.RETRY_WRONG_AMOUNT_DIGITS


@pytest.mark.parametrize("function", [qc.find_value_problem, qc.retry_instruction], ids=["find", "instruction"])
def test_english_amounts_is_keyword_only_and_off_by_default(function):
    """과거 글 보완 도구처럼 인자를 차례로만 넘기는 호출에서 금액 검사가 켜지지 않는다."""
    parameter = inspect.signature(function).parameters["english_amounts"]
    assert (parameter.default, parameter.kind) == (False, inspect.Parameter.KEYWORD_ONLY)


def test_english_amount_with_mixed_script_and_missing_link():
    """셋이 함께 걸리면 사유는 맨 앞의 것, 걸린 곳은 문자·금액·링크 순서이고 지시도 그 순서다. 링크만 점수에서 따로 센다."""
    source = f"{FAB}\nMore: trendforce.com/news/ for details"
    value = f"블룸버グ에 따르면 {FAB_WRONG}"
    problem = qc.find_value_problem(value, source, "translated_text", english_amounts=True)
    assert problem == {"reason": "mixed_script", "findings": [
        "'グ' (블룸버グ에): 한글 바로 뒤의 가나", FAB_FINDING, "'trendforce.com/news/': 번역에 없는 원문의 링크"]}
    assert qc._problem_score(problem) == (False, 2, 1)
    assert qc.retry_instruction(value, source, problem, "translated_text", english_amounts=True) == (
        f"{qc.RETRY_BROKEN_WORDS}\n{FAB_DIGITS}\n{qc.RETRY_CHANGED_LINKS}\ntrendforce.com/news/")
    # 제목·요약은 링크를 보지 않으므로 금액까지만 걸린다
    title = qc.find_value_problem(value, source, "title", english_amounts=True)
    assert title["findings"] == problem["findings"][:2]


def test_english_amount_check_is_skipped_for_non_korean_value(monkeypatch):
    """한국어가 아닌 값은 금액을 대조하지 않고, 지시도 한국어로 쓰라는 것 하나다."""
    def fail(value, source):
        raise AssertionError("금액 검사를 불렀습니다")

    monkeypatch.setattr(tweet_amount_check_en, "find_wrong_amounts", fail)
    value = "三星電子 台積電 米国 半導体 工場 投資 400억 달러"
    problem = qc.find_value_problem(value, FAB, "title", english_amounts=True)
    assert problem["reason"] == "non_korean"
    assert qc.retry_instruction(value, FAB, problem, "title", english_amounts=True) == qc.RETRY_NON_KOREAN_ANSWER


def test_amount_instruction_texts():
    """일본어 쪽 지시는 유료 재시험으로 확인한 글자 그대로다. 영어 쪽 지시는 환산값을 빼라고 하지 않고, 과거 글 보완 도구는 쓰지 않는다"""
    assert qc.RETRY_WRONG_AMOUNTS == (
        "Your previous answer had an amount of money that does not match the text. Use only the amounts in the text, "
        "keep their currencies, and do not add converted amounts.")
    assert qc.RETRY_WRONG_AMOUNT_DIGITS == (
        "Your previous answer wrote an amount of money with the wrong number of digits. Korean counts in 만 (10 thousand), "
        "억 (100 million), and 조 (1 trillion), so 1 million = 100만, 1 billion = 10억, and 100 billion = 1,000억. "
        "Write every amount with the same value and currency as in the text.")
    assert "RETRY_WRONG_AMOUNT_DIGITS" not in vars(sb)


# ------------------------------------------------------------------ 변이 검사
# 코드에 결함을 하나씩 넣었을 때 위의 테스트가 잡지 못한 동작

# 금액이 없는 영어 원문. 일본어 쪽 금액 대조는 번역의 금액을 "원문에 없는 금액" 으로 건다
NO_AMOUNT = "They invested a lot in new chip plants."
AMOUNT_VALUE = "회사는 50억 달러를 투자했습니다."


def test_mutation_japanese_amount_case_would_be_flagged():
    """아래 두 테스트의 값은 일본어 쪽 금액 대조라면 걸리는 것이다"""
    assert tweet_amount_check.find_wrong_amounts(AMOUNT_VALUE, NO_AMOUNT) != []


def test_mutation_english_source_is_not_compared_like_japanese_source():
    """일본어가 아닌 원문은 자릿수만 본다. 원문에 없는 금액이라는 이유로는 걸지 않는다"""
    for name in qc.SUMMARY_FIELDS:
        assert both_ways(AMOUNT_VALUE, NO_AMOUNT, name) == [(None, None)] * 2


def test_mutation_english_retry_instruction_has_no_japanese_amount_part():
    """일본어가 아닌 원문의 값이 다른 사유로 걸리면, 금액이 원문에 없어도 일본어 쪽 금액 지시를 넣지 않는다"""
    for problem, instruction in both_ways(f"블룸버グ에 따르면 {AMOUNT_VALUE}", NO_AMOUNT, "title"):
        assert problem["reason"] == "mixed_script"
        assert instruction == qc.RETRY_BROKEN_WORDS
