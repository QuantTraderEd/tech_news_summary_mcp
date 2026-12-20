import json
import logging

DEFAULT_CONFIG_FILENAME = "config.json"
GEMINI_API_KEY_FIELD = "GEMINI_API_KEY"

logger = logging.getLogger(__name__)


class GeminiConfigError(RuntimeError):
    """Gemini API 설정 파일(config.json) 또는 API 키가 없거나 올바르지 않을 때 발생합니다."""


def load_gemini_api_key(config_path: str, log: logging.Logger = None) -> str:
    """
    지정한 config.json 파일에서 GEMINI_API_KEY 문자열을 읽어 반환합니다 (UTF-8 및 UTF-8 BOM 지원).

    검증 규칙:
      - 파일 없음·읽기 오류(OSError) -> ERROR 로그 후 GeminiConfigError
      - UTF-8 디코딩 오류(UnicodeDecodeError) -> ERROR 로그 후 GeminiConfigError (원시 바이트 체이닝 차단)
      - JSON 파싱 오류(json.JSONDecodeError) -> ERROR 로그 후 GeminiConfigError (원문 체이닝 차단, 위치만 기록)
      - 최상위 JSON 값이 dict 가 아님(list, str, null 등) -> ERROR 로그 후 GeminiConfigError
      - 'GEMINI_API_KEY' 키가 없거나 str 이 아니거나 공백만 있음 -> ERROR 로그 후 GeminiConfigError
      - 정상 문자열이면 앞뒤 공백을 제거(strip)해 반환. 오류 메시지·로그에는 파일 경로만 적고 키 값은 넣지 않는다.
    """
    active_log = log if log is not None else logger

    try:
        with open(config_path, "r", encoding="utf-8-sig") as config_file:
            config = json.load(config_file)
    except FileNotFoundError as exc:
        msg = f"오류: 설정 파일 '{config_path}'을(를) 찾을 수 없습니다."
        active_log.error(msg)
        raise GeminiConfigError(msg) from exc
    except OSError as exc:
        msg = f"오류: 설정 파일 '{config_path}'을(를) 읽는 중 오류가 발생했습니다 ({type(exc).__name__})."
        active_log.error(msg)
        raise GeminiConfigError(msg) from exc
    except UnicodeDecodeError:
        msg = f"오류: 설정 파일 '{config_path}'을(를) UTF-8로 디코딩할 수 없습니다."
        active_log.error(msg)
        raise GeminiConfigError(msg) from None
    except json.JSONDecodeError as exc:
        msg = f"오류: '{config_path}' 파일이 올바른 JSON 형식이 아닙니다 (line {exc.lineno}, column {exc.colno})."
        active_log.error(msg)
        raise GeminiConfigError(msg) from None

    if not isinstance(config, dict):
        msg = (
            f"오류: '{config_path}' 파일의 최상위 JSON 값은 객체(dict)여야 합니다 "
            f"(현재 타입: {type(config).__name__})."
        )
        active_log.error(msg)
        raise GeminiConfigError(msg)

    api_key = config.get(GEMINI_API_KEY_FIELD)
    if not isinstance(api_key, str) or not api_key.strip():
        msg = f"오류: '{config_path}' 파일에 '{GEMINI_API_KEY_FIELD}'가 없거나 유효한 문자열이 아닙니다."
        active_log.error(msg)
        raise GeminiConfigError(msg)

    return api_key.strip()
