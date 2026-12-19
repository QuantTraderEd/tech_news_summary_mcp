import json
import logging
import os
import site
import subprocess
import sys

import pytest

# 프로젝트 루트를 파이썬 경로에 추가
src_path = os.path.dirname(__file__)
pjt_home_path = os.path.abspath(os.path.join(src_path, os.pardir))
site.addsitedir(pjt_home_path)

from src.services import gemini_config
from src.services.gemini_config import GeminiConfigError, load_gemini_api_key


def _error_messages(caplog, logger_name):
    return [r.getMessage() for r in caplog.records if r.name == logger_name and r.levelno == logging.ERROR]


def test_load_gemini_api_key_valid_and_strips_whitespace(tmp_path):
    """정상 config.json 에서 GEMINI_API_KEY 를 반환하고, 앞뒤 공백·개행이 있으면 strip() 해 반환한다."""
    cfg = tmp_path / "config.json"
    cfg.write_text(json.dumps({"GEMINI_API_KEY": "test-api-key-123"}), encoding="utf-8")
    assert load_gemini_api_key(str(cfg)) == "test-api-key-123"

    cfg_ws = tmp_path / "config_ws.json"
    cfg_ws.write_text(json.dumps({"GEMINI_API_KEY": "  \n test-api-key-456 \t\n "}), encoding="utf-8")
    assert load_gemini_api_key(str(cfg_ws)) == "test-api-key-456"


def test_load_gemini_api_key_missing_file_raises_and_logs_error(tmp_path, caplog):
    """설정 파일이 없으면 ERROR 로그를 남기고 GeminiConfigError 를 올린다."""
    missing = tmp_path / "missing_config.json"
    test_logger = logging.getLogger("test.gemini_config.missing")
    caplog.set_level(logging.ERROR, logger=test_logger.name)

    with pytest.raises(GeminiConfigError) as exc_info:
        load_gemini_api_key(str(missing), log=test_logger)

    assert str(missing) in str(exc_info.value)
    assert len(_error_messages(caplog, test_logger.name)) == 1


def test_load_gemini_api_key_os_error_raises_and_logs_error(tmp_path, caplog):
    """디렉토리 경로 등 읽기 오류(OSError)가 나면 ERROR 로그를 남기고 GeminiConfigError 를 올린다."""
    test_logger = logging.getLogger("test.gemini_config.oserror")
    caplog.set_level(logging.ERROR, logger=test_logger.name)

    with pytest.raises(GeminiConfigError):
        load_gemini_api_key(str(tmp_path), log=test_logger)

    assert len(_error_messages(caplog, test_logger.name)) == 1


def test_load_gemini_api_key_invalid_json_raises_and_logs_error(tmp_path, caplog):
    """JSON 형식이 깨져 있으면 ERROR 로그를 남기고 GeminiConfigError 를 올린다."""
    cfg = tmp_path / "config.json"
    cfg.write_text("{not valid json", encoding="utf-8")
    test_logger = logging.getLogger("test.gemini_config.invalid_json")
    caplog.set_level(logging.ERROR, logger=test_logger.name)

    with pytest.raises(GeminiConfigError):
        load_gemini_api_key(str(cfg), log=test_logger)

    assert len(_error_messages(caplog, test_logger.name)) == 1


@pytest.mark.parametrize("raw_json", ["[]", '"str"', "null", "123"], ids=["list", "str", "null", "int"])
def test_load_gemini_api_key_non_dict_top_level_raises_and_logs_error(tmp_path, caplog, raw_json):
    """최상위 JSON 값이 dict 가 아니면 ERROR 로그를 남기고 GeminiConfigError 를 올린다."""
    cfg = tmp_path / "config.json"
    cfg.write_text(raw_json, encoding="utf-8")
    test_logger = logging.getLogger("test.gemini_config.non_dict")
    caplog.set_level(logging.ERROR, logger=test_logger.name)

    with pytest.raises(GeminiConfigError):
        load_gemini_api_key(str(cfg), log=test_logger)

    assert len(_error_messages(caplog, test_logger.name)) == 1


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"GEMINI_API_KEY": ""},
        {"GEMINI_API_KEY": "   \n\t "},
        {"GEMINI_API_KEY": None},
        {"GEMINI_API_KEY": 123},
    ],
    ids=["missing", "empty", "whitespace", "none", "int"],
)
def test_load_gemini_api_key_invalid_field_raises_and_logs_error(tmp_path, caplog, payload):
    """GEMINI_API_KEY 가 없거나 문자열이 아니거나 공백만 있으면 ERROR 로그를 남기고 GeminiConfigError 를 올린다."""
    cfg = tmp_path / "config.json"
    cfg.write_text(json.dumps(payload), encoding="utf-8")
    test_logger = logging.getLogger("test.gemini_config.invalid_field")
    caplog.set_level(logging.ERROR, logger=test_logger.name)

    with pytest.raises(GeminiConfigError):
        load_gemini_api_key(str(cfg), log=test_logger)

    assert len(_error_messages(caplog, test_logger.name)) == 1


def test_load_gemini_api_key_never_exposes_secret_value(tmp_path, caplog):
    """정상 로드와 잘못된 설정 오류 메시지·로그 어디에도 실제 API 키 문자열이 노출되지 않는다."""
    secret = "SUPER-SECRET-GEMINI-KEY-987654321"
    test_logger = logging.getLogger("test.gemini_config.secret")
    caplog.set_level(logging.DEBUG, logger=test_logger.name)

    # 1) 정상 로드
    valid_cfg = tmp_path / "valid.json"
    valid_cfg.write_text(json.dumps({"GEMINI_API_KEY": secret}), encoding="utf-8")
    assert load_gemini_api_key(str(valid_cfg), log=test_logger) == secret
    assert secret not in caplog.text

    # 2) 파손된 JSON 안에 비밀 키가 들어 있는 경우
    caplog.clear()
    broken_cfg = tmp_path / "broken.json"
    broken_cfg.write_text(f'{{"GEMINI_API_KEY": "{secret}"', encoding="utf-8")
    with pytest.raises(GeminiConfigError) as exc_info:
        load_gemini_api_key(str(broken_cfg), log=test_logger)
    assert secret not in str(exc_info.value)
    assert secret not in caplog.text

    # 3) 최상위 JSON 문자열에 비밀 키가 들어 있는 경우
    caplog.clear()
    str_cfg = tmp_path / "str.json"
    str_cfg.write_text(json.dumps(secret), encoding="utf-8")
    with pytest.raises(GeminiConfigError) as exc_info:
        load_gemini_api_key(str(str_cfg), log=test_logger)
    assert secret not in str(exc_info.value)
    assert secret not in caplog.text


def test_load_gemini_api_key_does_not_fallback_to_env_var(tmp_path, monkeypatch):
    """GEMINI_API_KEY 환경변수가 설정돼 있어도 config.json 이 없으면 폴백하지 않고 GeminiConfigError 를 올린다."""
    monkeypatch.setenv(gemini_config.GEMINI_API_KEY_FIELD, "env-key-should-not-be-used")
    missing = tmp_path / "config.json"

    with pytest.raises(GeminiConfigError):
        load_gemini_api_key(str(missing))


def test_collect_test_gemini_api_call_without_opening_config_json():
    """config.json 열기와 genai.Client 생성을 차단한 새 프로세스에서 test_gemini_api_call.py 3건이 오류 없이 수집된다."""
    script = """
import builtins
import os
import sys
from google import genai
import pytest

_real_open = builtins.open
def _guard_open(file, *args, **kwargs):
    try:
        path = os.fspath(file)
    except TypeError:
        path = str(file)
    if isinstance(path, str) and "config.json" in path:
        raise AssertionError(f"수집 시점에 config.json 을 열었습니다: {path}")
    return _real_open(file, *args, **kwargs)

def _guard_client(*args, **kwargs):
    raise AssertionError("수집 시점에 genai.Client 를 생성했습니다.")

builtins.open = _guard_open
genai.Client = _guard_client

sys.exit(pytest.main(["tests/test_gemini_api_call.py", "--collect-only", "-q"]))
"""
    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=pjt_home_path,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
    collected = [line.strip() for line in proc.stdout.splitlines() if "::test_" in line]
    assert collected == [
        "tests/test_gemini_api_call.py::test_call_gemini_api",
        "tests/test_gemini_api_call.py::test_translate_call_gemini_api",
        "tests/test_gemini_api_call.py::test_summary_call_gemini_api",
    ]
