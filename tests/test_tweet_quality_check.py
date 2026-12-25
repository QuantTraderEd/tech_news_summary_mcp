import ast
import os
import site
import sys

import pytest

src_path = os.path.dirname(__file__)
pjt_home_path = os.path.abspath(os.path.join(src_path, os.pardir))
site.addsitedir(pjt_home_path)

from src.services import tweet_amount_check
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
PURE_MODULES = [qc, tweet_term_fix, tweet_amount_check, tweet_verbatim_check]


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
