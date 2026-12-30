import os
import ast
import sys
import site
import subprocess
import dataclasses

import pytest
from selenium.common.exceptions import NoSuchElementException, StaleElementReferenceException, TimeoutException

src_path = os.path.dirname(__file__)
pjt_home_path = os.path.abspath(os.path.join(src_path, os.pardir))
site.addsitedir(pjt_home_path)

from src.services import tweet_collect_report as cr

MODULE_PATH = os.path.join(pjt_home_path, "src", "services", "tweet_collect_report.py")

EXPECTED_ABORTS = {
    "ABORT_COOKIE_DOWNLOAD": ("cookie_download", "쿠키 파일 오류"),
    "ABORT_CONFIG": ("config", "설정 파일 오류"),
    "ABORT_LOGIN": ("login", "쿠키 로그인 실패"),
    "ABORT_LOGGED_OUT": ("logged_out", "수집 중 로그인 풀림"),
    "ABORT_CONSECUTIVE": ("consecutive_failures", "수집 연속 실패"),
    "ABORT_ALL_FAILED": ("all_failed", "수집 전원 실패"),
    "ABORT_ZERO_POSTS": ("zero_posts", "수집 게시글 0건"),
    "ABORT_SINGLE_USER": ("single_user_failed", "단일 계정 수집 실패"),
    "ABORT_UNEXPECTED": ("unexpected", "수집 중 예기치 못한 오류"),
}


def make_report(**kwargs):
    kwargs.setdefault("collector", "cookie")
    kwargs.setdefault("targets", ["a", "b", "c", "d", "e"])
    return cr.CollectReport(**kwargs)


def aborted_report(reason="연속 3명 수집 실패"):
    return make_report(abort=cr.CollectAbort(cr.ABORT_CONSECUTIVE, reason))


# ------------------------------------------------------------------ 상수

def test_abort_constants_and_labels():
    for name, (value, label) in EXPECTED_ABORTS.items():
        assert getattr(cr, name) == value
        assert cr.ABORT_LABELS[value] == label


def test_abort_labels_cover_every_abort_constant():
    kinds = {getattr(cr, name) for name in dir(cr)
             if name.startswith("ABORT_") and name not in ("ABORT_LABELS", "ABORT_REASON_LIMIT")}
    assert len(kinds) == 9
    assert set(cr.ABORT_LABELS) == kinds


def test_reason_limits():
    assert cr.ACCOUNT_REASON_LIMIT == 120
    assert cr.ABORT_REASON_LIMIT == 200


# ------------------------------------------------------------------ one_line

@pytest.mark.parametrize("text, expected", [
    ("첫 줄\n둘째 줄", "첫 줄 둘째 줄"),
    ("  앞\t\t뒤  \r\n\r\n 끝  ", "앞 뒤 끝"),
    (None, ""),
    ("", ""),
    (" \n\t ", ""),
    (12345, "12345"),
])
def test_one_line_collapses_whitespace(text, expected):
    assert cr.one_line(text, 50) == expected


def test_one_line_keeps_text_of_exactly_limit():
    assert cr.one_line("x" * 10, 10) == "x" * 10


def test_one_line_cuts_text_over_limit():
    line = cr.one_line("0123456789a", 10)
    assert line == "012345678…"
    assert len(line) == 10


def test_one_line_measures_length_after_collapsing():
    assert cr.one_line("ab  \n\n  cd", 5) == "ab cd"


# ------------------------------------------------------------------ describe_exception

@pytest.mark.parametrize("exc, expected", [
    (ValueError("a\nb"), "ValueError: a"),
    (ValueError("\n  \n  둘째부터 \t 내용  \n셋째"), "ValueError: 둘째부터 내용"),
    (RuntimeError(), "RuntimeError"),
    (RuntimeError("  \n "), "RuntimeError"),
    # str(exc) 가 "Message: " 로 시작해도 msg 속성이 없으면 그대로 쓴다
    (ValueError("Message: hi"), "ValueError: Message: hi"),
])
def test_describe_exception(exc, expected):
    assert cr.describe_exception(exc) == expected


@pytest.mark.parametrize("exc, expected", [
    (TimeoutException(), "TimeoutException"),
    (TimeoutException(""), "TimeoutException"),
    (TimeoutException("요소 없음"), "TimeoutException: 요소 없음"),
    (TimeoutException("요소 없음\nStacktrace:\n#0 0x55"), "TimeoutException: 요소 없음"),
    (TimeoutException("요소 없음", stacktrace=["#0 0x55", "#1 0x56"]), "TimeoutException: 요소 없음"),
    (TimeoutException(stacktrace=["#0 0x55"]), "TimeoutException"),
])
def test_describe_selenium_exception(exc, expected):
    assert str(exc).startswith("Message:")      # 이 모양을 전제로 한 검사다
    assert cr.describe_exception(exc) == expected


@pytest.mark.parametrize("exc, expected", [
    (NoSuchElementException("요소 없음"), "NoSuchElementException: 요소 없음"),
    (NoSuchElementException(), "NoSuchElementException"),
    (StaleElementReferenceException("x"), "StaleElementReferenceException: x"),
])
def test_describe_selenium_exception_drops_support_text(exc, expected):
    assert "; For documentation on this error" in exc.msg      # 안내 문구가 msg 에 붙어 있다는 전제
    line = cr.describe_exception(exc, cr.ABORT_REASON_LIMIT)
    assert line == expected
    assert "selenium.dev" not in line


def test_describe_exception_keeps_none_text_of_plain_exception():
    # 남은 "None" 을 버리는 것은 안내 문구를 잘라낸 경우뿐이다
    assert cr.describe_exception(ValueError("None")) == "ValueError: None"


def test_describe_exception_cuts_long_message():
    line = cr.describe_exception(ValueError("x" * 500))
    assert len(line) == cr.ACCOUNT_REASON_LIMIT
    assert line.startswith("ValueError: xxx")
    assert line.endswith("…")


def test_describe_exception_limit_argument():
    line = cr.describe_exception(ValueError("x" * 500), limit=20)
    assert line == "ValueError: xxxxxxx…"
    assert len(line) == 20
    assert len(cr.describe_exception(ValueError("x" * 500), cr.ABORT_REASON_LIMIT)) == 200


# ------------------------------------------------------------------ AccountFailure · CollectAbort

def test_account_failure_reason_becomes_one_line():
    assert cr.AccountFailure("a", "x\ny") == cr.AccountFailure("a", "x y")
    assert cr.AccountFailure("a", "x\ny").reason == "x y"
    assert cr.AccountFailure("a", None).reason == ""


def test_account_failure_reason_is_limited():
    failure = cr.AccountFailure("a", "x" * 500)
    assert len(failure.reason) == cr.ACCOUNT_REASON_LIMIT
    assert failure.reason.endswith("…")


def test_collect_abort_reason_becomes_one_line_and_limited():
    assert cr.CollectAbort(cr.ABORT_LOGIN, "  x\n\ty  ").reason == "x y"
    abort = cr.CollectAbort(cr.ABORT_LOGIN, "x" * 500)
    assert len(abort.reason) == cr.ABORT_REASON_LIMIT
    assert abort.reason.endswith("…")


def test_collect_abort_accepts_unknown_kind():
    assert cr.CollectAbort("모르는 종류", "사유").kind == "모르는 종류"


@pytest.mark.parametrize("obj, field_name", [
    (cr.AccountFailure("a", "x"), "user"),
    (cr.AccountFailure("a", "x"), "reason"),
    (cr.CollectAbort(cr.ABORT_LOGIN, "x"), "kind"),
    (cr.CollectAbort(cr.ABORT_LOGIN, "x"), "reason"),
])
def test_failure_and_abort_are_frozen(obj, field_name):
    with pytest.raises(dataclasses.FrozenInstanceError):
        setattr(obj, field_name, "y")


# ------------------------------------------------------------------ CollectReport

def test_report_defaults():
    report = make_report()
    assert report.succeeded == []
    assert report.failed == []
    assert report.total_posts == 0
    assert report.partial == []
    assert report.abort is None
    assert report.failed_users == []
    assert report.not_attempted == ["a", "b", "c", "d", "e"]


def test_report_default_lists_are_not_shared():
    first = make_report()
    second = make_report()
    first.succeeded.append("a")
    first.failed.append(cr.AccountFailure("b", "x"))
    first.partial.append("c")
    assert second.succeeded == []
    assert second.failed == []
    assert second.partial == []


def test_failed_users_keeps_order():
    report = make_report(failed=[cr.AccountFailure("c", "x"), cr.AccountFailure("a", "y")])
    assert report.failed_users == ["c", "a"]


def test_not_attempted_keeps_target_order():
    report = make_report(targets=["e", "d", "c", "b", "a"], succeeded=["e", "c"],
                         failed=[cr.AccountFailure("d", "x")])
    assert report.not_attempted == ["b", "a"]


def test_report_can_be_filled_after_creation():
    report = make_report()
    report.total_posts += 3
    report.abort = cr.CollectAbort(cr.ABORT_ZERO_POSTS, "0건")
    assert report.total_posts == 3
    assert report.abort.kind == cr.ABORT_ZERO_POSTS


# ------------------------------------------------------------------ CollectAborted

def test_collect_aborted_is_system_exit_with_code_1():
    report = aborted_report("연속 3명 수집 실패")
    error = cr.CollectAborted(report)
    assert isinstance(error, SystemExit)
    assert error.code == 1
    assert str(error) == "연속 3명 수집 실패"
    assert error.report is report


def test_collect_aborted_without_abort():
    assert str(cr.CollectAborted(make_report())) == "수집을 중단했습니다"


def test_collect_aborted_is_caught_as_system_exit():
    with pytest.raises(SystemExit) as excinfo:
        raise cr.CollectAborted(aborted_report())
    assert excinfo.value.code == 1


def test_collect_aborted_batch_error_text():
    # 배치의 실패 응답은 f"{type(e).__name__}: {e}" 로 문구를 만든다
    error = cr.CollectAborted(aborted_report("첫 줄\n둘째 줄"))
    assert f"{type(error).__name__}: {error}" == "CollectAborted: 첫 줄 둘째 줄"


def test_uncaught_collect_aborted_exits_with_code_1_without_traceback():
    code = (
        "from src.services import tweet_collect_report as cr\n"
        "abort = cr.CollectAbort(cr.ABORT_LOGIN, '쿠키 로그인 실패')\n"
        "raise cr.CollectAborted(cr.CollectReport(collector='cookie', targets=['a'], abort=abort))\n"
    )
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60, cwd=pjt_home_path)
    assert out.returncode == 1, out.stderr
    assert "Traceback" not in out.stderr


# ------------------------------------------------------------------ 순수 모듈

def module_source() -> str:
    with open(MODULE_PATH, "r", encoding="utf-8") as f:
        return f.read()


@pytest.mark.parametrize("word", ["import logging", "requests", "google", "selenium"])
def test_module_source_has_no_external_dependency(word):
    assert word not in module_source()


def test_module_imports_standard_library_only():
    imported = []
    for node in ast.walk(ast.parse(module_source())):
        if isinstance(node, ast.Import):
            imported += [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0
            imported.append(node.module)
    assert imported
    assert all(name.split(".")[0] in sys.stdlib_module_names for name in imported), imported


def test_collect_aborted_is_not_caught_by_except_exception():
    """SystemExit 하위라, 계정 단위 처리의 except Exception 에 삼켜지지 않는다."""
    caught = None
    try:
        try:
            raise cr.CollectAborted(aborted_report())
        except Exception:   # noqa: BLE001 - 잡히지 않는 것을 확인한다
            pytest.fail("except Exception 이 CollectAborted 를 잡았다")
    except SystemExit as e:
        caught = e

    assert type(caught) is cr.CollectAborted and caught.code == 1
    assert not isinstance(caught, Exception)
