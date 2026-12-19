import os
import site

from google import genai
from google.genai import types
import pytest

src_path = os.path.dirname(__file__)
pjt_home_path = os.path.join(src_path, os.pardir)
pjt_home_path = os.path.abspath(pjt_home_path)
site.addsitedir(pjt_home_path)

from src.services import gemini_config


def _get_client():
    """실제 테스트 실행 시점에만 config.json 에서 API 키를 읽어 Gemini 클라이언트를 생성한다."""
    config_path = os.path.join(pjt_home_path, gemini_config.DEFAULT_CONFIG_FILENAME)
    api_key = gemini_config.load_gemini_api_key(config_path)
    return genai.Client(api_key=api_key)

# 모델 선택 (예: Gemini 3.5 Flash Lite)
# https://cloud.google.com/vertex-ai/generative-ai/docs/learn/model-versions
model_name = 'gemini-3.5-flash-lite'
request_config = types.GenerateContentConfig(
    cache_control=types.RequestCacheControl(mode=types.RequestCacheControlMode.OFF),
)

@pytest.mark.skip('need API KEY')
def test_call_gemini_api():
    # 프롬프트 설정 및 요청
    response = _get_client().models.generate_content(
        model=model_name,
        contents="한국의 수도는 어디인가요?",
        config=request_config)

    # 결과 출력
    result = response.text
    assert hasattr(response, 'text')
    print(result)

@pytest.mark.skip('need API KEY')
def test_translate_call_gemini_api():
    original_text = "xAI $200bn valuation ? It can be bigger than Tesla at this rate."
    translation_prompt = (f"Translate the following text into most natural and modern Korean. "
                          f"Write only in Korean (Hangul), never in the original language of the text. "
                          f"Translate every sentence without omitting any, and provide only one translation "
                          f"without any other options or labels.:\n\n---\n{original_text}\n---\n"
                          f"Answer only in Korean, never in the original language of the text.")
    response = _get_client().models.generate_content(
        model=model_name,
        contents=translation_prompt,
        config=request_config)

    # 결과 출력
    result = response.text
    assert hasattr(response, 'text')
    print(result)

@pytest.mark.skip('need API KEY')
def test_summary_call_gemini_api():
    original_text = "$NVDA China restart faces production obstacles reported by Reuters, citing The Information The U.S. government's April ban on sales of the H20 chips had forced Nvidia to void customer orders and cancel manufacturing capacity it had booked at $TSM, said the report in tech publication The Information, citing two people with knowledge of the matter. TSMC had shifted its H20 production lines to produce other chips for other customers, and manufacturing new chips from scratch could take nine months, Nvidia CEO Jensen Huang said at a media event in Beijing this week, according to the report. The report also said Nvidia did not plan to restart production, without citing any sources or giving details. *any surprise here?"
    summary_prompt = (
        f"Summarize the following text into a 3-point bullet list in most natural and modern Korean. "
        f"Write only in Korean (Hangul), never in the original language of the text. "
        f"Do not provide any other explanations or the original text.:\n\n"
        f"---\n{original_text}\n---\n"
        f"Answer only in Korean, never in the original language of the text.")

    response = _get_client().models.generate_content(
        model=model_name,
        contents=summary_prompt,
        config=request_config)

    # 결과 출력
    result = response.text
    assert hasattr(response, 'text')
    print(result)


if __name__ == "__main__":
    # test_call_gemini_api()
    # test_translate_call_gemini_api()
    test_summary_call_gemini_api()
