import os
import sys
import site
import subprocess

import pytest

from pydantic import ValidationError

src_path = os.path.dirname(__file__)
pjt_home_path = os.path.join(src_path, os.pardir)
pjt_home_path = os.path.abspath(pjt_home_path)
site.addsitedir(pjt_home_path)

from src import batch_request
from src.batch_request import batch_request_adapter

SYNC_TYPES = ["news", "tweet", "tweet_2nd"]
BACKGROUND_TYPES = ["tweet_rerun", "tweet_single_user", "tweet_daily_dup"]

MODEL_BY_TYPE = {
    "news": batch_request.NewsBatchRequest,
    "tweet": batch_request.TweetBatchRequest,
    "tweet_2nd": batch_request.Tweet2ndBatchRequest,
    "tweet_rerun": batch_request.TweetRerunBatchRequest,
    "tweet_single_user": batch_request.TweetSingleUserBatchRequest,
    "tweet_daily_dup": batch_request.TweetDailyDupBatchRequest,
}


def _errors(body):
    """body 가 거절되는지 확인하고 오류 목록을 돌려줍니다"""
    with pytest.raises(ValidationError) as exc_info:
        batch_request_adapter.validate_python(body)
    return exc_info.value.errors()


@pytest.mark.parametrize("body", [
    {"batch_type": "tweet", "params": {}},
    {"batch_type": "tweet_2nd", "params": {}},
    {"batch_type": "news", "params": {}},
    {"batch_type": "tweet_daily_dup", "params": {"base_ymd": "20261017", "mode": "mix"}},
    {"batch_type": "tweet_rerun", "params": {"base_ymd": "20261129"}},
    {"batch_type": "tweet_single_user", "params": {"base_ymd": "20261129", "tweet_username": "wallstengine"}},
])
def test_scheduler_bodies_after_cleanup_are_valid(body):
    request = batch_request_adapter.validate_python(body)

    assert type(request) is MODEL_BY_TYPE[body["batch_type"]]
    assert request.batch_type == body["batch_type"]


@pytest.mark.parametrize("batch_type", ["tweet", "tweet_2nd", "news"])
def test_legacy_scheduler_body_with_dummy_key_is_rejected(batch_type):
    errors = _errors({"batch_type": batch_type, "params": {"key": "value"}})

    assert [(error["type"], error["loc"]) for error in errors] == [("extra_forbidden", (batch_type, "params", "key"))]


@pytest.mark.parametrize("batch_type", SYNC_TYPES + BACKGROUND_TYPES)
def test_params_can_be_omitted(batch_type):
    request = batch_request_adapter.validate_python({"batch_type": batch_type})

    assert type(request) is MODEL_BY_TYPE[batch_type]
    if batch_type in BACKGROUND_TYPES:
        assert request.params == {}
    else:
        assert type(request.params) is batch_request.NoParams


@pytest.mark.parametrize("body, error_type", [
    ({"batch_type": "nws"}, "union_tag_invalid"),
    ({"batch_type": "TWEET"}, "union_tag_invalid"),
    ({"batch_type": "tweet "}, "union_tag_invalid"),
    ({"batch_type": None}, "union_tag_invalid"),
    ({"params": {}}, "union_tag_not_found"),
])
def test_unknown_or_missing_batch_type_is_rejected(body, error_type):
    assert [error["type"] for error in _errors(body)] == [error_type]


@pytest.mark.parametrize("batch_type", SYNC_TYPES)
@pytest.mark.parametrize("extra", [
    {"parms": {}},                              # 최상위 키 오타
    {"base_ymd": "20261129"},                   # 최상위에 둔 인자
    {"params": {"base_ymd": "20261129"}},       # 받지 않는 인자
])
def test_undefined_keys_are_rejected_for_sync_types(batch_type, extra):
    errors = _errors({"batch_type": batch_type, **extra})

    assert [error["type"] for error in errors] == ["extra_forbidden"]


@pytest.mark.parametrize("batch_type", SYNC_TYPES + BACKGROUND_TYPES)
def test_params_null_is_rejected(batch_type):
    errors = _errors({"batch_type": batch_type, "params": None})

    assert [error["loc"] for error in errors] == [(batch_type, "params")]


@pytest.mark.parametrize("body", [
    {"batch_type": "tweet_rerun", "params": {"base_ymd_t": "20261129"}},
    {"batch_type": "tweet_single_user", "params": {}},
    {"batch_type": "tweet_single_user", "params": {"base_ymd": "2026-11-29", "anything": 1}},
    {"batch_type": "tweet_daily_dup", "params": {"base_ymd": "2026-10-17", "mode": "MIX"}},
    {"batch_type": "tweet_rerun", "params": {"base_ymd": "20261129"}, "extra_key": "x"},
    {"batch_type": "tweet_single_user", "params": {}, "extra_key": "x"},
    {"batch_type": "tweet_daily_dup", "params": {}, "extra_key": "x"},
])
def test_background_types_keep_free_form_params(body):
    request = batch_request_adapter.validate_python(body)

    assert type(request) is MODEL_BY_TYPE[body["batch_type"]]
    assert request.params == body["params"]
    assert "extra_key" not in request.model_dump()    # 모르는 최상위 키는 무시


def test_background_batch_types_constant():
    assert batch_request.BACKGROUND_BATCH_TYPES == ("tweet_rerun", "tweet_single_user", "tweet_daily_dup")


def test_module_imports_only_stdlib_and_pydantic():
    # 이 프로세스에는 다른 테스트가 불러온 모듈이 남아 있으므로 새 파이썬에서 확인한다
    script = (
        "import sys\n"
        "import src.batch_request\n"
        "print([name for name in sys.modules if name.startswith(('fastapi', 'selenium', 'google'))])\n"
    )
    proc = subprocess.run([sys.executable, "-c", script], cwd=pjt_home_path, capture_output=True, text=True, timeout=60)

    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == "[]"
