import os
import sys
import ast
import json
import site
import subprocess

import pytest

from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import BaseModel, Field, ValidationError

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


# ============================================================
# 독립 검증 보강: JSON 바이트 입력, 객체가 아닌 값, 예전 모델과의 대조
# ============================================================

# 2026-12-24 에 조회한 운영 Cloud Scheduler 본문 (바이트 그대로)
ENABLED_SCHEDULER_BODIES = [
    b'{"batch_type": "tweet", "params": {"key": "value"}}',
    b'{"batch_type": "tweet_2nd", "params": {"key": "value"}}',
    b'{"batch_type": "news", "params": {"key": "value"}}',
]
PAUSED_SCHEDULER_BODIES = [
    b'{"batch_type": "tweet_daily_dup", "params": {"base_ymd": "20261017", "mode": "mix"}}',
    b'{"batch_type": "tweet_rerun", "params": {"base_ymd": "20261129"}}',
    b'{"batch_type": "tweet_single_user", "params": {"base_ymd": "20261129", "tweet_username": "wallstengine"}}',
]
# 배포 뒤 고칠 본문
CLEANED_ENABLED_SCHEDULER_BODIES = [
    b'{"batch_type": "tweet", "params": {}}',
    b'{"batch_type": "tweet_2nd", "params": {}}',
    b'{"batch_type": "news", "params": {}}',
]


@pytest.mark.parametrize("raw", CLEANED_ENABLED_SCHEDULER_BODIES + PAUSED_SCHEDULER_BODIES)
def test_validate_json_accepts_scheduler_bytes(raw):
    body = json.loads(raw)

    request = batch_request_adapter.validate_json(raw)

    assert type(request) is MODEL_BY_TYPE[body["batch_type"]]
    assert request.batch_type == body["batch_type"]
    assert request.model_dump() == body    # params 가 그대로 남는다


@pytest.mark.parametrize("raw", ENABLED_SCHEDULER_BODIES)
def test_validate_json_rejects_current_enabled_scheduler_bytes(raw):
    with pytest.raises(ValidationError) as exc_info:
        batch_request_adapter.validate_json(raw)

    batch_type = json.loads(raw)["batch_type"]
    assert [(error["type"], error["loc"]) for error in exc_info.value.errors()] == [
        ("extra_forbidden", (batch_type, "params", "key"))
    ]


@pytest.mark.parametrize("raw", [
    b"null",
    b"true",
    b"1",
    b'"news"',
    b"[]",
    b'["news"]',
    b'[{"batch_type": "news"}]',
    b'"{\\"batch_type\\": \\"news\\"}"',      # 두 번 인코딩한 본문
])
def test_non_object_body_is_rejected(raw):
    with pytest.raises(ValidationError) as json_info:
        batch_request_adapter.validate_json(raw)

    assert [error["loc"] for error in json_info.value.errors()] == [()]
    assert [error["loc"] for error in _errors(json.loads(raw))] == [()]


@pytest.mark.parametrize("raw", [
    b"",
    b'{"batch_type": "news",}',
    b"{'batch_type': 'news'}",
    b'{"batch_type": "news"}{}',
])
def test_malformed_json_bytes_are_rejected(raw):
    with pytest.raises(ValidationError) as exc_info:
        batch_request_adapter.validate_json(raw)

    assert [error["type"] for error in exc_info.value.errors()] == ["json_invalid"]


@pytest.mark.parametrize("params", [[], [1], [["base_ymd", "20261129"]], "", "{}", 0, 1.5, False])
@pytest.mark.parametrize("batch_type", SYNC_TYPES + BACKGROUND_TYPES)
def test_params_must_be_an_object(batch_type, params):
    body = {"batch_type": batch_type, "params": params}

    assert [error["loc"] for error in _errors(body)] == [(batch_type, "params")]
    with pytest.raises(ValidationError):
        batch_request_adapter.validate_json(json.dumps(body).encode())


@pytest.mark.parametrize("batch_type", [1, 1.5, True, ["news"], {"news": 1}, ""])
def test_non_string_or_empty_batch_type_is_rejected(batch_type):
    body = {"batch_type": batch_type}

    assert [error["type"] for error in _errors(body)] == ["union_tag_invalid"]
    with pytest.raises(ValidationError):
        batch_request_adapter.validate_json(json.dumps(body).encode())


class _LegacyBatchParams(BaseModel):
    """develop(c9317c8) src/main.py 의 BatchParams 사본. 범위 밖 3종의 검증은 이것과 같아야 한다"""
    batch_type: str
    params: dict = Field(default_factory=dict)


_NO_PARAMS_KEY = object()


def _outcome(validate, value):
    """(통과 여부, 통과했을 때의 batch_type·params)"""
    try:
        request = validate(value)
    except ValidationError:
        return ("rejected",)
    return ("accepted", request.batch_type, repr(request.params))


@pytest.mark.parametrize("extra", [{}, {"extra_key": "x"}, {"parms": {}}])
@pytest.mark.parametrize("params", [
    _NO_PARAMS_KEY, {}, None, [], [1], [["a", 1]], "", "x", "{}", 0, 1.5, True,
    {"base_ymd": "20261129"}, {"base_ymd": None}, {"base_ymd": 20261129}, {"a": {"b": [1, None]}}, {"": 1},
])
@pytest.mark.parametrize("batch_type", BACKGROUND_TYPES)
def test_background_types_match_legacy_batch_params(batch_type, params, extra):
    body = {"batch_type": batch_type, **extra}
    if params is not _NO_PARAMS_KEY:
        body["params"] = params
    raw = json.dumps(body).encode()

    assert _outcome(batch_request_adapter.validate_python, body) == _outcome(_LegacyBatchParams.model_validate, body)
    assert _outcome(batch_request_adapter.validate_json, raw) == _outcome(_LegacyBatchParams.model_validate_json, raw)


def test_union_accepts_exactly_the_known_batch_types():
    mapping = batch_request_adapter.json_schema()["discriminator"]["mapping"]

    assert sorted(mapping) == sorted(SYNC_TYPES + BACKGROUND_TYPES)
    assert sorted(set(mapping) - set(batch_request.BACKGROUND_BATCH_TYPES)) == sorted(SYNC_TYPES)


def test_module_source_imports_only_stdlib_and_pydantic():
    # 위의 sys.modules 검사는 접두어 3개만 보므로, 소스의 import 문 전체를 확인한다
    with open(batch_request.__file__, encoding="utf-8") as f:
        tree = ast.parse(f.read())

    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0, "상대 import 는 쓰지 않는다"
            imported.add(node.module.split(".")[0])

    assert imported - set(sys.stdlib_module_names) == {"pydantic"}


@pytest.fixture(scope="module")
def body_client():
    """BatchRequest 를 FastAPI 본문 모델로 쓴 최소 앱 (src.main 은 쓰지 않는다)"""
    app = FastAPI()

    @app.post("/execute-batch")
    def execute_batch(payload: batch_request.BatchRequest):
        return {"model": type(payload).__name__, "batch_type": payload.batch_type}

    with TestClient(app) as client:
        yield client


def _post(client, raw):
    return client.post("/execute-batch", content=raw, headers={"Content-Type": "application/json"})


@pytest.mark.parametrize("raw", CLEANED_ENABLED_SCHEDULER_BODIES + PAUSED_SCHEDULER_BODIES)
def test_fastapi_body_accepts_scheduler_bytes_without_embedding(body_client, raw):
    response = _post(body_client, raw)

    batch_type = json.loads(raw)["batch_type"]
    assert response.status_code == 200, response.text
    assert response.json() == {"model": MODEL_BY_TYPE[batch_type].__name__, "batch_type": batch_type}


@pytest.mark.parametrize("raw", ENABLED_SCHEDULER_BODIES + [
    b"", b"null", b"[]", b'"news"', b"1",
    b'{"batch_type": 1}',
    b'{"batch_type": "news", "params": []}',
    b'{"batch_type": "tweet_rerun", "params": "x"}',
])
def test_fastapi_body_rejects_invalid_bytes_with_422(body_client, raw):
    assert _post(body_client, raw).status_code == 422
