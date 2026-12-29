"""
번역·제목·요약의 품질을 검사하고 고치는 함수 모음 (일일 배치의 품질 게이트 tweet_summarizer.QualityGate 와 tweet_summary_backfill 의 명령들이 쓴다)

Gemini 결과는 낱말 일부가 다른 문자로 깨지거나, 일본어가 남거나, 금액·링크가 원문과 달라질 수 있다. 여기서 확실한 것은 고치고,
나머지는 걸린 곳을 찾아 다시 요청할 때 쓸 지시를 만든다. 글자만 다루는 순수 함수이며 GCS·Gemini 등 외부에 접속하지 않는다.

  fix_summary_value                              : 깨진 용어·통화·약어·끝 줄의 링크를 고친다
  find_value_problem                             : 품질 검사. 걸린 사유(REASON_*)와 걸린 곳을 돌려준다
  first_request_instructions, retry_instruction  : 첫 요청과 다시 요청할 때 프롬프트 끝에 덧붙이는 지시
  RETRY_KEEP_IDENTIFIERS                         : 다시 요청할 때 위의 두 지시 사이에 넣는 지시 (일일 게이트만 쓴다)
  strip_translation_preface                      : 번역 앞에 붙은 머리말을 지운다 (일일 게이트만 쓴다)

tweet_summarizer 가 이 파일을 가져다 쓰므로, 여기서 tweet_summarizer·tweet_summary_backfill 을 import 하지 않는다. (순환 import)
아래 주석의 RESUMMARIZE_MAX_ATTEMPTS·SUMMARIZE_MODEL 과 명령 이름(summarize·resummarize·restore-source·patch)은
tweet_summary_backfill 의 것이고, "일일 게이트"는 tweet_summarizer.QualityGate 다.
"""
import re
import unicodedata

from src.services import tweet_amount_check
from src.services import tweet_amount_check_en
from src.services import tweet_term_fix
from src.services import tweet_verbatim_check

# process_posts 가 만드는 요약 필드 (일일 배치의 키 순서)
SUMMARY_FIELDS = ("translated_text", "title", "summary")

# 한글 비율을 셀 때 원문에서 지우는 부분: URL, @계정, #태그, $티커
_KOREAN_RATIO_EXCLUDE_PATTERN = re.compile(r"https?://\S+|[@#$]\w+")

# 가나: 히라가나(ぁ~ゖ), 가타카나(ァ~ヺ), 가타카나 음성 확장, 반각 가타카나. 장음 부호·가운뎃점 같은 부호는 세지 않는다
_KANA_LETTER_PATTERN = re.compile(r"[\u3041-\u3096\u30a1-\u30fa\u31f0-\u31ff\uff66-\uff9d]")


def has_kana(text) -> bool:
    """가나 글자가 하나라도 있는지"""
    return isinstance(text, str) and _KANA_LETTER_PATTERN.search(text) is not None


# 품질 검사에 걸린 사유 (find_value_problem 의 reason). 옆의 설명은 tweet_summary_backfill 의 보고서에 남을 때의 뜻이다.
# 일일 게이트는 로그([품질 검사 미해결])에만 쓴다
REASON_NON_KOREAN = "non_korean"                      # RESUMMARIZE_MAX_ATTEMPTS 번 모두 쓸 수 없는 결과이고 마지막 결과가 한국어가 아님
REASON_MIXED_SCRIPT = "mixed_script"                  # RESUMMARIZE_MAX_ATTEMPTS 번 모두 쓸 수 없는 결과이고 마지막 결과에 다른 문자가 섞임
REASON_UNTRANSLATED_QUOTE = "untranslated_quote"      # (summarize, resummarize) 위와 같고 마지막 결과의 인용·머리글 안에 일본어가 남음
REASON_JAPANESE_LEFTOVER = "japanese_leftover"        # (summarize, resummarize, restore-source) RESUMMARIZE_MAX_ATTEMPTS 번 모두 쓸 수 없는 결과이고 마지막 결과에 일본어가 남음
REASON_AMOUNT_MISMATCH = "amount_mismatch"            # (summarize, resummarize) 위와 같고 마지막 결과에 원문과 맞지 않는 금액이 있음
REASON_LINK_CHANGED = "link_changed"                  # (summarize, resummarize) 위와 같고 마지막 번역에 원문의 링크가 빠지거나 바뀜

# 가나(히라가나·가타카나·가타카나 음성 확장·반각 가타카나), 일본어 반복 부호(々〆), 한자(CJK 통합 한자·확장 A·호환 한자)
_KANA_KANJI_PATTERN = re.compile(r"[\u3040-\u30ff\u31f0-\u31ff\uff66-\uff9f\u3005\u3006\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]")
# 한글 음절과 호환 자모 (ㅋㅋ 처럼 자모만 쓴 표현도 한글로 센다)
_HANGUL_PATTERN = re.compile(r"[\uac00-\ud7a3\u3131-\u318e]")


def looks_non_korean(text: str) -> bool:
    """
    요약 결과 값이 한국어가 아닌 것으로 보이는지 판정합니다.
    URL·@계정·#태그·$티커를 지운 나머지(tweet_summarizer.is_korean_text 와 같은 제외 규칙)에서 글자(str.isalpha())만 셉니다.
      - 가나·한자가 한글보다 많으면 한국어가 아님 (일본어·중국어로 나온 결과)
      - 한글이 하나도 없는데 글자가 있으면 한국어가 아님 (번역하지 않은 영어 등)
      - 숫자·기호·링크·@·#·$티커뿐이면 번역할 글자가 없으므로 통과
    한국어 문장 안에 일본어 표기를 인용한 결과('原'은 'はる'로 읽는다)는 한글이 더 많아 통과합니다.
    가나·한자와 한글 수가 같으면 통과로 봅니다. (인용이 많은 정상 번역을 막지 않도록)

    원문이 고유명사뿐이라 한글 없는 결과가 맞을 수 있는 경우(예: "NVIDIA GTC 2026")도 한국어가 아닌 것으로 봅니다.
    결과 값만으로는 번역하지 않은 영어 문장과 구별할 수 없기 때문입니다. 잘못 걸리면 그 필드를 다시 요청하고 실행 보고서에 남기므로
    (summarize 는 quality_flagged 와 함께 저장, 그 밖의 명령은 기존 값을 두고 rejected) 사람이 확인하면 되지만,
    놓치면 번역되지 않은 값을 저장하게 됩니다. 그래서 놓치지 않는 쪽을 택합니다.
    (일일 게이트도 같다: 다시 요청해도 걸리면 그 값을 저장하고 로그에 남긴다)
    """
    if not isinstance(text, str):
        return False
    letters = [ch for ch in _KOREAN_RATIO_EXCLUDE_PATTERN.sub("", text) if ch.isalpha()]
    hangul_cnt = sum(1 for ch in letters if _HANGUL_PATTERN.match(ch))
    kana_kanji_cnt = sum(1 for ch in letters if _KANA_KANJI_PATTERN.match(ch))
    if kana_kanji_cnt > hangul_cnt:
        return True
    return hangul_cnt == 0 and len(letters) > 0


# --- 한국어 결과 안에 다른 문자가 섞인 단어 (find_mixed_script) ---
# 링크는 세지 않는다. (#태그·@계정은 센다: 번역한 #태그 안에서도 깨진다. 예: "#라피ダス")
_MIXED_SCRIPT_EXCLUDE_PATTERN = re.compile(r"https?://\S+")
# 인용·병기로 보는 구간: 괄호(소·대·전각)와 「」『』【】〈〉《》, 따옴표 “” ‘’ '' "" (같은 줄 안, 중첩은 안쪽만)
_MIXED_SCRIPT_QUOTED_PATTERN = re.compile(
    r"\([^()\n]*\)|（[^（）\n]*）|\[[^\[\]\n]*\]|「[^「」]*」|『[^『』]*』|【[^【】]*】|〈[^〈〉]*〉|《[^《》]*》"
    r"|“[^“”]*”|‘[^‘’]*’|'[^'\n]*'|\"[^\"\n]*\"")
# 수를 나타내는 한글 바로 뒤의 단위는 정상 표기로 본다 ("수십nm", "수백μm")
_MIXED_SCRIPT_NUMBER_WORDS = "십백천만억조몇"
_MIXED_SCRIPT_UNITS = {"nm", "um", "μm", "mm", "cm", "km", "m", "mg", "kg", "g", "ms", "μs", "ns", "s",
                       "kHz", "mA", "mV", "mW", "kW", "kWh", "mAh", "ppm", "ppb"}


def _char_script(ch: str):
    """
    글자의 문자 체계: "hangul", "latin", "han", "kana", "greek" 또는 유니코드 이름의 첫 단어(예: "THAI", "ARABIC").
    글자가 아니면(str.isalpha() 가 아님) None. 전각·반각·호환 문자는 NFKC 로 바꿔 본다 (ｱ -> 가나, µ(MICRO SIGN) -> 그리스 문자).
    수정자 글자(MODIFIER LETTER ...)는 문자 체계를 정할 수 없어 글자로 세지 않는다.
    """
    if not ch.isalpha():
        return None
    norm = unicodedata.normalize("NFKC", ch)[:1] or ch
    if norm.isascii():
        return "latin"
    name = unicodedata.name(norm, "")
    if not name:
        return "UNKNOWN"
    if name.startswith("MODIFIER LETTER"):
        return None
    if name.startswith("HANGUL"):
        return "hangul"
    if "LATIN" in name:
        return "latin"
    if name.startswith("GREEK"):
        return "greek"
    if name.startswith(("CJK", "IDEOGRAPHIC")):          # 한자, 々〆
        return "han"
    if name.startswith(("HIRAGANA", "KATAKANA")):        # 반각 가타카나·장음 부호(ー) 포함
        return "kana"
    return name.split()[0]


def _script_runs(text: str) -> list:
    """같은 문자 체계 글자가 이어진 구간 목록 [(문자 체계, 시작, 끝)]. 글자가 아닌 문자는 구간을 끊는다"""
    runs = []
    index = 0
    while index < len(text):
        script = _char_script(text[index])
        if script is None:
            index += 1
            continue
        end = index + 1
        while end < len(text) and _char_script(text[end]) == script:
            end += 1
        runs.append((script, index, end))
        index = end
    return runs


def _in_source(word: str, source: str) -> bool:
    """값의 낱말이 원문에 있는지. 전각과 반각은 같은 글자로 본다 (원문 "３ｐｐｍ" 과 번역의 "ppm")"""
    return word in source or unicodedata.normalize("NFKC", word) in unicodedata.normalize("NFKC", source)


def _mixed_script_reason(text: str, runs: list, k: int, source: str, source_scripts: set, quoted: list):
    """runs[k] 구간이 깨진 것으로 보이면 사유, 아니면 None (find_mixed_script 의 규칙)"""
    script, start, end = runs[k]
    frag = text[start:end]
    after_hangul = k > 0 and runs[k - 1][2] == start and runs[k - 1][0] == "hangul"
    before_hangul = k + 1 < len(runs) and runs[k + 1][1] == end and runs[k + 1][0] == "hangul"
    in_quote = any(quoted[start:end])
    if after_hangul and text[start - 1] in _MIXED_SCRIPT_NUMBER_WORDS and script in ("latin", "greek"):
        # 이어진 로마자·그리스 문자 전체가 단위일 때만 정상이다. 뒤의 지수와 조사는 빼고 본다 ("47만m²의", "수십nm의")
        last = k
        while last + 1 < len(runs) and runs[last + 1][1] == runs[last][2] and runs[last + 1][0] in ("latin", "greek"):
            last += 1
        if unicodedata.normalize("NFKC", text[start:runs[last][2]]) in _MIXED_SCRIPT_UNITS:
            return None
    if script == "latin":
        if after_hangul and frag[0].islower():
            return "한글 바로 뒤의 로마자 소문자"
        # 소문자로만 된 낱말 + 조사 (예: "iwate현", "dispositivi의"). 숫자·로마자·링크 뒤(HBM3e를, pse.is/8kafyz에서)와
        # 원문에 있는 낱말(neocloud들, capex가), 대문자가 섞인 낱말(iPhone을, xAI가)은 정상으로 본다
        preceded = start > 0 and (text[start - 1].isalnum() or text[start - 1] in "./-_")
        if before_hangul and len(frag) >= 2 and frag.islower() and not preceded and not _in_source(frag, source):
            return "원문에 없는 로마자 소문자 낱말"
        return None
    if script == "greek":
        # 숫자·공백 뒤의 단위·기호(900µm, 50Ω, 1α)는 정상. 한글 바로 뒤에 붙은 것만 본다 (예: "인τρα토")
        return "한글 바로 뒤의 그리스 문자" if after_hangul else None
    if script == "kana":
        if after_hangul:
            return "한글 바로 뒤의 가나"
        if "kana" not in source_scripts:
            return "원문에 가나가 없는데 결과에 가나"
        # 원문에 가나가 있으면 인용·괄호 안의 원문 표기('はる'로)와, 원문에 있는 이름 바로 뒤의 조사(情ポヨ가)만 정상으로 본다.
        # 이름은 이어진 한자·가나를 한 낱말로 원문과 대조한다. 조사 없이 남은 가나("플라즈마 チャンバー(...)")는 번역하지 않은 것
        if in_quote:
            return None
        first, last = k, k
        while first > 0 and runs[first - 1][2] == runs[first][1] and runs[first - 1][0] in ("han", "kana"):
            first -= 1
        while last + 1 < len(runs) and runs[last + 1][1] == runs[last][2] and runs[last + 1][0] in ("han", "kana"):
            last += 1
        if before_hangul and _in_source(text[runs[first][1]:runs[last][2]], source):
            return None
        return "인용·괄호 밖에 남은 가나"
    if script == "han":
        # 한글 바로 뒤의 한자는 원문에 있는 한자어여도 깨진 것으로 본다 (예: "신고베電機로의", 한자 병기는 "대(對)" 처럼 괄호 안)
        if after_hangul:
            return "한글 바로 뒤의 한자"
        # 한 글자 약칭(中 AMEC)과 괄호·따옴표 안의 병기·인용(자오하이쥔(赵海军))은 정상.
        # 원문에 있는 한자어를 괄호 밖에 그대로 둔 것(工場(공장)이)은 원문 표기로 보고 통과시킨다
        if end - start >= 2 and not in_quote and not _in_source(frag, source):
            return "원문에 없는 한자어"
        return None
    # 한글·로마자·한자·가나·그리스 문자가 아닌 문자(태국·아랍·키릴·히브리 문자 등)는 원문에 없으면 깨진 것으로 본다
    if script not in source_scripts:
        return f"원문에 없는 문자({script})"
    if after_hangul or before_hangul:
        return f"한글에 붙은 문자({script})"
    return None


def find_mixed_script(text: str, source: str) -> list:
    """
    한국어 결과 값에서 단어 일부가 다른 문자로 깨진 곳을 찾습니다. (예: "도쿄일렉ตร론", "블룸버グ", "전자显미경", "이wate가")
    looks_non_korean 은 값 전체의 비율만 보므로 이런 값을 통과시킨다. 일일 게이트와 summarize·resummarize·restore-source 의
    새 결과와 patch 로 고친 필드에 쓴다.
    원문(source)과 대조하며, 링크(http(s)://)는 값과 원문 모두에서 뺀다. 2026-12 저장된 값 2,249건에서 측정해 정한 규칙:
      - 한글·로마자·한자·가나·그리스 문자가 아닌 문자(태국·아랍·키릴·히브리 문자 등)가 원문에 없음. 원문에 있어도 한글에 붙으면 걸린다
      - 가나: 한글 바로 뒤, 원문에 가나가 없음, 또는 인용·괄호 밖에 남은 가나(원문에 있는 이름 + 조사는 정상)
      - 한자: 한글 바로 뒤, 또는 원문에 없는 2자 이상의 한자어가 괄호·따옴표 밖에 있음
      - 로마자: 한글 바로 뒤의 소문자(네ocloud들은), 원문에 없는 소문자 낱말 + 조사(iwate현). 대문자와 한글의 결합(SK하이닉스)은 정상
      - 그리스 문자: 한글 바로 뒤 (숫자 뒤 단위 900µm 는 정상)
      - 수를 나타내는 한글 뒤의 단위(수십nm, 47만m²)는 정상
    원문에 있는지 볼 때 전각과 반각은 같은 글자로 본다. (_in_source)
    애매한 표기(번역하지 않은 소문자 낱말 등)는 걸리는 쪽으로 정했다. 걸리면 다시 요약하고, 끝내 걸리면 실행 보고서(일일 게이트는 로그)에
    남겨 사람이 확인하지만, 놓치면 깨진 값을 그대로 쓰게 되기 때문이다. (looks_non_korean 과 같은 이유)
    :return: 걸린 곳 설명 목록 ("'ตร' (도쿄일렉ตร론의): 원문에 없는 문자(THAI)"). 같은 설명은 한 번만. 없으면 []
    """
    if not isinstance(text, str) or not text:
        return []
    value = _MIXED_SCRIPT_EXCLUDE_PATTERN.sub(" ", text)
    source = _MIXED_SCRIPT_EXCLUDE_PATTERN.sub(" ", source if isinstance(source, str) else "")
    source_scripts = {_char_script(ch) for ch in source} - {None}
    quoted = [False] * len(value)
    for match in _MIXED_SCRIPT_QUOTED_PATTERN.finditer(value):
        quoted[match.start():match.end()] = [True] * (match.end() - match.start())
    runs = _script_runs(value)
    findings = []
    for k, (script, start, end) in enumerate(runs):
        if script == "hangul":
            continue
        reason = _mixed_script_reason(value, runs, k, source, source_scripts, quoted)
        if reason is None:
            continue
        word_start, word_end = start, end
        while word_start > 0 and not value[word_start - 1].isspace():
            word_start -= 1
        while word_end < len(value) and not value[word_end].isspace():
            word_end += 1
        word = value[word_start:word_end]
        if len(word) > 30:
            word = word[:30] + "…"
        finding = f"'{value[start:end]}' ({word}): {reason}"
        if finding not in findings:
            findings.append(finding)
    return findings


def find_japanese_leftover(text: str) -> list:
    """
    (일일 게이트, summarize·resummarize·restore-source) 한국어 결과 값에 일본어가 번역되지 않고 남은 곳을 찾습니다.
    find_mixed_script 는 원문에 있는 낱말을 통과시키므로, 원문이 일본어이면 "삼성전자의 半導体 생산", "拡張합니다" 같은 결과가
    통과한다. 그래서 원문과 대조하지 않고 다음을 걸린 것으로 본다. 원문이 일본어인 글에만 쓴다. (restore-source 의 원문은
    모두 일본어이고, 일일 게이트와 summarize·resummarize 는 원문에 가나가 있을 때만 본다. patch 는 쓰지 않는다)
      - 가나(히라가나·가타카나, 장음 부호 포함) 글자가 하나라도 있음
      - 한자(々〆 포함)가 2글자 이상 이어진 곳이 있음. 한 글자짜리 한자는 한국어 기사의 약칭(美, 日, 中)일 수 있어 허용한다
    링크·@계정·#태그·$티커(looks_non_korean 과 같은 제외 규칙)와 괄호·따옴표 안(find_mixed_script 와 같은 인용 규칙.
    예: "키옥시아(キオクシア)", "「半導体」")은 원문 표기의 병기·인용으로 보고 세지 않는다.
    :return: 걸린 곳 설명 목록 ("'半導体' (半導体생산): 한자 2자 이상"). 같은 설명은 한 번만. 없으면 []
    """
    if not isinstance(text, str) or not text:
        return []
    value = _KOREAN_RATIO_EXCLUDE_PATTERN.sub(" ", text)
    quoted = [False] * len(value)
    for match in _MIXED_SCRIPT_QUOTED_PATTERN.finditer(value):
        quoted[match.start():match.end()] = [True] * (match.end() - match.start())
    findings = []
    for script, start, end in _script_runs(value):
        if script == "kana":
            reason = "가나"
        elif script == "han" and end - start >= 2:
            reason = "한자 2자 이상"
        else:
            continue
        if any(quoted[start:end]):
            continue
        word_start, word_end = start, end
        while word_start > 0 and not value[word_start - 1].isspace():
            word_start -= 1
        while word_end < len(value) and not value[word_end].isspace():
            word_end += 1
        word = value[word_start:word_end]
        if len(word) > 30:
            word = word[:30] + "…"
        finding = f"'{value[start:end]}' ({word}): {reason}"
        if finding not in findings:
            findings.append(finding)
    return findings


_PAREN_PATTERN = re.compile(r"\([^()\n]*\)|（[^（）\n]*）")


def find_untranslated_quote(text: str, source: str) -> list:
    """
    (일일 게이트, summarize·resummarize 전용) 인용·머리글 안에 번역되지 않고 남은 일본어를 찾습니다.
    find_mixed_script 는 따옴표·【】·[]·「」 안을 원문 표기의 인용으로 보고 통과시키는데, 번역한 머리글이나 인용문 안에도 일본어가 남는다.
    (예: "【TDK、太陽誘電異例の協業 AI特需가 흔드는 전자부품업계】", "“성공한,いわば(말하자면) NTT발 반도체다”")
      - 한 구간 안에 한글과 가나가 함께 있으면 번역이 덜 된 것으로 본다. 한글이 없는 인용('はる')은 정상이다
      - 줄 처음의 머리글(【…】, Gemini 가 […] 로 바꾸기도 한다)에 한글 없이 일본어만 있으면 번역하지 않은 것으로 본다.
        한자만 있는 머리글은 원문이 일본어(가나가 있음)일 때만 본다
    안쪽 괄호 () 의 병기와 안쪽의 다른 인용, 링크·@계정·#태그·$티커는 세지 않는다.
    :return: 걸린 곳 설명 목록. 같은 설명은 한 번만. 없으면 []
    """
    if not isinstance(text, str) or not text:
        return []
    source_has_kana = has_kana(source)
    findings = []

    def blank_quotes(value: str, top: bool) -> str:
        """인용 구간을 안쪽부터 검사하고, 바깥 구간을 볼 때 한글만 세도록 가나·한자를 지운 글자를 돌려준다"""
        while True:
            match = tweet_term_fix.QUOTED_PATTERN.search(value)
            if match is None:
                return value
            quoted = match.group(0)
            inner = blank_quotes(quoted[1:-1], False)
            hangul, kana = "".join(_HANGUL_PATTERN.findall(inner)), _KANA_LETTER_PATTERN.search(inner)
            shown = quoted if len(quoted) <= 30 else quoted[:30] + "…"
            finding = None
            if hangul and kana:
                finding = f"'{kana.group(0)}' ({shown}): 번역한 인용·머리글 안에 남은 가나"
            elif (not hangul and top and quoted[0] in "【[" and not value[:match.start()].rpartition("\n")[2].strip()
                  and (kana or (source_has_kana and re.search(r"[\u4e00-\u9fff]{2}", inner)))):
                finding = f"{shown}: 번역하지 않은 머리글"
            if finding and finding not in findings:
                findings.append(finding)
            value = f"{value[:match.start()]}·{hangul}·{value[match.end():]}"

    value, replaced = _KOREAN_RATIO_EXCLUDE_PATTERN.sub("·", text), 1
    while replaced:
        value, replaced = _PAREN_PATTERN.subn("·", value)
    blank_quotes(value, True)
    return findings


def _show_text(text: str) -> str:
    """로그에 한 줄로 보이도록 줄바꿈을 \\n 으로 바꿉니다"""
    return text.replace("\r", "\\r").replace("\n", "\\n")


def fix_summary_value(value: str, source: str, terms: tweet_term_fix.TermList, name: str = None) -> tuple:
    """
    요약 필드 값에서 일본어가 섞여 깨진 용어를 용어 목록으로 고치고(tweet_term_fix.fix_text), 원문이 일본어이면 통화만 바뀐 금액
    (tweet_amount_check.fix_currency)과 한글로 읽어 적은 약어(tweet_verbatim_check.fix_acronyms)도 고칩니다.
    번역(translated_text)이면 빠지거나 바뀐 끝 줄의 링크를 되살립니다. (tweet_verbatim_check.restore_tail_links)
    값 전체가 한국어가 아니면(번역되지 않은 일본어 제목 등) 고친 결과에 일본어가 남지 않을 때만 고친 값을 쓴다. 용어 몇 개만
    한글로 바뀌어 비율로 보는 looks_non_korean 을 통과하면 번역되지 않은 값을 저장하게 되기 때문이다.
    :param name: 필드 이름 (링크는 translated_text 에서만 본다)
    :return: (고친 값, 고친 내역 [{"before", "after"}])
    """
    fixed, fixes = tweet_term_fix.fix_text(value, source, terms)
    if fixes and looks_non_korean(value) and find_japanese_leftover(fixed):
        return value, []
    if has_kana(source):
        fixed, currency_fixes = tweet_amount_check.fix_currency(fixed, source)
        fixed, acronym_fixes = tweet_verbatim_check.fix_acronyms(fixed, source)
        fixes = fixes + currency_fixes + acronym_fixes
    if name == "translated_text" and not looks_non_korean(fixed):
        fixed, link_fixes = tweet_verbatim_check.restore_tail_links(fixed, source)
        fixes = fixes + link_fixes
    return fixed, fixes


# 번역 앞에 붙은 머리말: 첫 줄 "다음은 요청하신 텍스트의 한국어 번역입니다:"(끝에 괄호 메모가 붙기도 한다) 또는
# "Here is the translation into Korean:" 뒤에 빈 줄과 구분선(---)이 오는 것. 본문은 구분선 다음의 글자가 있는 첫 줄부터다
# 공백이나 괄호가 길게 이어진 값에서도 걸리는 시간이 길이에 비례하도록 되돌아가지 않는 반복(*+, ++)과 묶음((?>…))을 쓴다.
#   - (?>[^\n]*?번역), (?>[^\n]*?…\(): 가장 앞의 "번역"과, "입니다" 바로 뒤의 가장 앞 괄호만 본다. 뒤의 것으로 맞는 줄은 앞의 것으로도 맞는다
#   - 끝맺음(입니다. / 입니다. (메모): / translation …:)마다 줄 끝까지 이어지는지는 그 뒤의 공백·부호만 읽어 정한다
_TRANSLATION_PREFACE_PATTERN = re.compile(
    r"\s*+(?:(?:다음은|아래는)(?>[^\n]*?번역)"
    r"(?:[^\n]*(?:입니다|습니다)|(?>[^\n]*?(?:입니다|습니다)[^\S\n]*+[.:]*+[^\S\n]*+\()[^\n]*\))[^\S\n]*+[.:]*+"
    r"|here(?:'s| is)(?>[^\n]*?\btranslation\b)[^\n]*:)"
    r"[^\S\n]*+\n(?:[^\S\n]*+\n)++[^\S\n]*+-{3,}+[^\S\n]*+\n(?:[^\S\n]*+\n)*+", re.IGNORECASE)
# 값 끝의 구분선과 그 앞의 공백·빈 줄. (?<!\s): 이어진 공백의 첫 글자에서만 찾기 시작한다 (중간에서 시작하면 공백 수의 제곱만큼 걸린다)
_LAST_SEPARATOR_PATTERN = re.compile(r"(?<!\s)\s*\n[^\S\n]*+-{3,}+\s*+\Z")


def strip_translation_preface(value: str) -> tuple:
    """
    (일일 게이트) 번역(translated_text) 앞에 붙은 머리말과 그 뒤의 구분선을 지웁니다. 머리말을 지웠을 때만 값 끝에 홀로 남은 구분선도 지웁니다.
    "번역"이 없는 첫 줄(다음은 삼성전자의 3분기 실적입니다.)과 구분선이 따르지 않는 첫 줄은 본문일 수 있어 지우지 않습니다.
    본문이 남지 않으면 지우지 않습니다.
    :return: (값, 지웠는지). 지우지 않았으면 (value, False)
    """
    match = _TRANSLATION_PREFACE_PATTERN.match(value)
    if not match:
        return value, False
    body = _LAST_SEPARATOR_PATTERN.sub("", value[match.end():])
    if not body.strip().strip("-"):
        return value, False
    return body, True


def _finding_word(finding: str) -> str:
    """품질 검사의 설명 "'グ' (블룸버グ에): 사유" 에서 낱말(블룸버グ에)"""
    return finding.partition("' (")[2].rpartition("): ")[0]


_MISSING_LINK_FINDING = ": 번역에 없는 원문의 링크"      # 빠진 링크 설명의 끝. _problem_score 가 이것으로 링크를 가려 센다


def find_value_problem(value: str, source: str, name: str = None, *, english_amounts: bool = False):
    """
    (일일 게이트, summarize, resummarize) 요약 필드 값의 품질 검사. 사유는 앞에 있는 것을 쓴다:
    한국어가 아님 -> 다른 문자가 섞임 -> 인용·머리글 안에 일본어가 남음 -> (원문이 일본어일 때만) 일본어가 남음 -> 원문과 맞지 않는 금액
    -> (번역일 때만) 원문의 링크가 빠지거나 바뀜
    금액은 원문이 일본어일 때 보고(tweet_amount_check), 그 밖의 원문은 english_amounts 를 줄 때만 자릿수가 어긋난 것을 본다.
    :param name: 필드 이름 (링크는 translated_text 에서만 본다)
    :param english_amounts: 일본어가 아닌 원문의 금액도 볼지 (tweet_amount_check_en). 일일 게이트만 준다. 원문이 일본어이면 관계없다
    :return: {"reason": 사유, "findings": 걸린 곳 목록}. 걸린 곳이 없으면 None
    """
    # 원문이 링크뿐인 글은 링크만 그대로 옮긴 것이 맞는 번역이다
    if looks_non_korean(value) and not (name == "translated_text" and tweet_verbatim_check.is_link_only(source)
                                        and tweet_verbatim_check.is_link_only(value)):
        return {"reason": REASON_NON_KOREAN, "findings": [f"한국어가 아닌 값: {_show_text(value[:40])}"]}
    mixed, quoted = find_mixed_script(value, source), find_untranslated_quote(value, source)
    leftover, amounts = [], []
    if has_kana(source):
        leftover, amounts = find_japanese_leftover(value), tweet_amount_check.find_wrong_amounts(value, source)
    elif english_amounts:
        amounts = tweet_amount_check_en.find_wrong_amounts(value, source)
    # 두 검사가 잡은 같은 낱말은 한 번만 센다. 두 번 세면 가장 적게 걸린 값을 고르는 점수가 어긋난다
    found_words = {_finding_word(finding) for finding in mixed}
    leftover = [finding for finding in leftover if _finding_word(finding) not in found_words]
    found_words.update(_finding_word(finding) for finding in leftover)
    amounts = [finding for finding in amounts if found_words.isdisjoint(_finding_word(finding).split())]
    # 한국어 원문의 번역은 비워 두므로("") 링크를 보지 않는다
    missing = tweet_verbatim_check.find_missing_links(value, source) if name == "translated_text" and value else []
    links = [f"'{link}'{_MISSING_LINK_FINDING}" for link in missing]
    for reason, findings in ((REASON_MIXED_SCRIPT, mixed), (REASON_UNTRANSLATED_QUOTE, quoted),
                             (REASON_JAPANESE_LEFTOVER, leftover), (REASON_AMOUNT_MISMATCH, amounts), (REASON_LINK_CHANGED, links)):
        if findings:
            return {"reason": reason, "findings": mixed + quoted + leftover + amounts + links}
    return None


def _problem_score(problem) -> tuple:
    """
    (일일 게이트, summarize, resummarize) 끝까지 걸린 필드에서 저장할 값을 고르는 점수. 낮을수록 낫다.
    한국어가 아닌 값이 가장 나쁘고, 다음은 링크를 뺀 걸린 곳 수, 그다음이 빠진 링크 수다. 틀린 금액은 잘못된 사실이므로 일본어가 남은 곳보다
    가볍게 세지 않는다. 링크는 원문에서 찾을 수 있으므로 링크만 빠진 값은 금액이 틀리거나 낱말이 깨진 값보다 항상 낫다.
    :param problem: find_value_problem 결과 (통과했으면 None)
    :return: (한국어가 아님, 링크를 뺀 걸린 곳 수, 빠진 링크 수)
    """
    if problem is None:
        return False, 0, 0
    links = sum(finding.endswith(_MISSING_LINK_FINDING) for finding in problem["findings"])
    return problem["reason"] == REASON_NON_KOREAN, len(problem["findings"]) - links, links


def describe_problems(problems: dict) -> str:
    """로그에 보일 필드별 걸린 곳. problems 는 {필드 이름: find_value_problem 결과}"""
    return ", ".join(f"{name}: {'; '.join(problem['findings'])}" for name, problem in problems.items())


# 첫 요청부터 프롬프트 끝(원문과 KOREAN_ONLY_REMINDER 다음)에 덧붙이는 지시. SUMMARIZE_MODEL 은 한국어로만 쓰라는 지시를 글자 그대로
# 따라 링크를 빼거나 한글로 적고 영문 약어도 한글로 적으므로(시험에서 링크 15개 중 8개), 그 지시의 예외를 분명히 적는다.
# 약어만 예외이고 이름은 아님을 함께 적는다. "한국 언론이 영문으로 쓰는 이름"까지 예외로 두었더니 원문이 영문으로 쓴 이름이
# 그대로 남아(시험에서 "Samsung Electronics와", "Reuters를 비롯한") 한국어로 검색할 수 없었다.
# 제목·요약에는 링크를 넣으라는 뜻으로 읽히지 않게 웹 주소를 말하지 않는다. 한국어 원문의 제목·요약에도 같은 지시를 쓴다.
_ABBREVIATIONS_IN_LATIN = ("abbreviations (such as AI, HBM, DRAM, HDD, SK, TSMC, XTECH) in Latin letters as in the text, "
                           "and never spell out their letters in Hangul")
_NAMES_IN_HANGUL = (
    "Write everything else in Korean (Hangul). This includes the names of companies, products, and people that Korean news writes in Hangul, "
    "even if the text has them in Latin letters (Samsung → 삼성, NVIDIA → 엔비디아, Reuters → 로이터). "
    "If such a name contains an abbreviation, keep only the abbreviation in Latin letters (SK hynix → SK하이닉스).")
_FIRST_TRANSLATION_INSTRUCTION = (
    "There are two exceptions to writing only in Korean. First, copy every web address and every @account exactly as it appears in the text, "
    f"character for character, and never leave one out. Second, keep {_ABBREVIATIONS_IN_LATIN}. {_NAMES_IN_HANGUL}")
# 제목·요약에서 사실이 바뀌는 오류를 줄이는 지시. 9~11월분 321건을 사람이 원문과 대조해 찾은 오류에서 정했다.
# (検討していく -> "추진하며", 同期間として過去最高 -> "역대 최고치", 원문에 없는 "자율주행 등")
_KEEP_FACTS = (
    "Do not state a plan, a review, an estimate, or a possibility as a settled fact (검토한다 must not become 추진한다). "
    "Keep the conditions attached to a record or a comparison (such as 같은 기간 기준), and never add anything that is not in the text.")
_FIRST_TITLE_INSTRUCTION = (
    f"There is one exception to writing only in Korean. Keep @accounts and {_ABBREVIATIONS_IN_LATIN}. {_NAMES_IN_HANGUL} {_KEEP_FACTS}")
FIRST_REQUEST_INSTRUCTIONS = {"translated_text": _FIRST_TRANSLATION_INSTRUCTION, "title": _FIRST_TITLE_INSTRUCTION,
                              "summary": _FIRST_TITLE_INSTRUCTION}

# 일본어 원문에 그 표현이 있을 때만 모든 필드의 지시에 덧붙이는 지시 (first_request_instructions). 표현은 NFKC 로 바꾼 원문에서 찾는다.
# 1. 일본을 가리키는 国内·国産·全国. "국내"·"국산"·"전국"으로 옮기면 한국으로 읽힌다. (国産CPU -> "국산 CPU")
#    나라 이름의 끝 글자인 것(米国内, 中国産)과 国内総生産(GDP), 安全国家 같은 다른 낱말은 뺀다.
#    셋 중 하나는 다른 나라의 국내이고 그 문장에 나라가 없기도 해서(제목만 中国半導体, 본문은 国内自給率80%) 글 전체를 보게 한다.
#    글의 주제인 회사의 나라로 정해도 틀린다. (韓国SK 가 일본에 지을 공장의 国内で…打診 은 일본 내)
_DOMESTIC_PATTERN = re.compile(r"(?<![米中韓英独仏四他外自同各両諸])国(?:内(?!総生産)|産)|(?<!安)全国")
DOMESTIC_WORDS_INSTRUCTION = (
    "In this Japanese text, 国内, 国産, and 全国 mean Japan unless they describe something inside another country. Decide each one from the "
    "whole text, not only from its sentence, and by where it happens, not by which country the company comes from. Korean readers would "
    "take 국내, 국산, and 전국 alone to mean Korea, so always name the country: 일본 내, 일본산, 일본 전국 (国産CPU → 일본산 CPU), "
    "or 중국 내 and so on for another country (中国の国産化 → 중국의 국산화).")
# 2. 시기 바로 뒤의 にも (2027年度にも, 2027年3月期中にも, 年内にも, 来春にも, 8月下旬にも). "~에도"로 옮기면 뜻이 달라진다.
#    시기가 아닌 말(米国にも, ほかにも)과 기간의 길이(10年にも及ぶ)는 뺀다. 지난 일이면 "~에도"가 맞을 수 있어
#    (5月にも…発表しており) 지시에 앞으로의 일일 때라고 적는다
_AS_EARLY_AS_PATTERN = re.compile(
    r"(?:(?:[0-9一二三四五六七八九十数][カか個ヶヵケ]?|[今来翌当本])(?:年度?|年代|月期?|週間?|四?半期|期)|[0-9一二三四五六七八九十数今翌本当同明]日"
    r"|同[年月]|(?:年度?|月|週|期)(?=内|末|明け|初)|[上下]半?期|近日|あす|[春夏秋冬])"
    r"(?:\([^()]*\))?(?:の?(?:以?内|中|後|末|明け|初頭|初め|初|半ば|前半|後半|[上下]半?期|[上中下初]旬|[春夏秋冬]|ごろ|頃))*"
    r"にも(?!及|わた|満た|かかわ|関わ|な[っりる])")
AS_EARLY_AS_INSTRUCTION = (
    "When にも comes right after a time and tells when a planned or expected event will happen, it means \"as early as\", not \"also\" "
    "(2027年度にも → 이르면 2027년도에, not 2027년도에도).")


def first_request_instructions(source: str) -> dict:
    """
    (일일 게이트, summarize, resummarize) 필드 이름 -> 첫 요청부터 프롬프트에 덧붙일 지시. FIRST_REQUEST_INSTRUCTIONS 에, 원문이 일본어이고
    그 표현이 있을 때만 DOMESTIC_WORDS_INSTRUCTION·AS_EARLY_AS_INSTRUCTION 을 더한다.
    (일일 게이트는 일본어 원문 글만 첫 요청부터 덧붙이고, 그 밖의 글은 다시 요청할 때 덧붙인다)
    """
    extra = []
    if has_kana(source):
        text = unicodedata.normalize("NFKC", source)
        extra = [instruction for pattern, instruction in ((_DOMESTIC_PATTERN, DOMESTIC_WORDS_INSTRUCTION),
                                                          (_AS_EARLY_AS_PATTERN, AS_EARLY_AS_INSTRUCTION)) if pattern.search(text)]
    return {name: "\n".join([instruction, *extra]) for name, instruction in FIRST_REQUEST_INSTRUCTIONS.items()}


# (일일 게이트) 다시 요청할 때만 first_request_instructions 의 지시와 retry_instruction 의 지시 사이에 넣는다. 위의 예외는 웹 주소·@계정·약어뿐이라
# 상위 모델이 모델 이름과 티커를 한글 소리로 적었다. (2026-12-25 재시험의 60개 필드 중 7개. gpt-oss-120b -> "지피티-오에스에스-120비", $NKE -> "엔케이이")
# 아래 RETRY_BROKEN_WORDS 의 "Apart from the exceptions above" 가 이 예외도 가리키도록 그 앞에 둔다. 제목·요약에도 쓰므로 웹 주소를 말하지 않는다.
# 일본어 원문 글의 첫 요청과 과거 글 보완(summarize, resummarize)의 프롬프트에는 넣지 않는다.
RETRY_KEEP_IDENTIFIERS = (
    "There is one more exception to writing only in Korean. Keep stock tickers ($NVDA) and names that mix Latin letters with digits or symbols, "
    "such as model names, version numbers, product codes, and file or library names (gpt-oss-120b, K3.1, Three.js), exactly as they appear "
    "in the text, and never spell out their letters in Hangul.")

# 품질 검사에 걸린 필드를 다시 요청할 때 위의 지시 다음에 덧붙이는 지시. 같은 프롬프트를 그대로 보내면
# 같은 답이 다시 나오기도 한다. (2026-10월분에서 3건은 세 번 모두 일본어였다)
RETRY_JAPANESE_ANSWER = ("Your previous answer was left untranslated in Japanese. Translate every sentence into Korean (Hangul) this time, "
                         "and do not copy Japanese sentences from the text.")
RETRY_NON_KOREAN_ANSWER = ("Your previous answer was not written in Korean. Write every sentence in Korean (Hangul) this time, "
                           "and do not copy sentences from the text.")
RETRY_BROKEN_WORDS = ("Your previous answer left some words, or parts of words, in the original script. Apart from the exceptions above, "
                      "write every word completely in Korean, including inside headings and quotation marks, and never leave part of a word "
                      "in Japanese, Chinese characters, or Latin letters.")
RETRY_WRONG_AMOUNTS = ("Your previous answer had an amount of money that does not match the text. Use only the amounts in the text, "
                       "keep their currencies, and do not add converted amounts.")
# (일일 게이트) 일본어가 아닌 원문의 금액에 위의 지시 대신 쓴다. billion 을 "억"으로 옮겨 자릿수만 틀린 것이므로 단위를 알려 준다.
# 위의 "do not add converted amounts" 는 넣지 않는다. 넣으면 걸린 필드에서만 원화 환산값("약 1,200억 원")이 함께 사라진다
RETRY_WRONG_AMOUNT_DIGITS = (
    "Your previous answer wrote an amount of money with the wrong number of digits. Korean counts in 만 (10 thousand), "
    "억 (100 million), and 조 (1 trillion), so 1 million = 100만, 1 billion = 10억, and 100 billion = 1,000억. "
    "Write every amount with the same value and currency as in the text.")
RETRY_CHANGED_LINKS = ("Your previous answer left out or changed web addresses in the text. Copy these exactly as they are, "
                       "in the same place as in the text:")


def retry_instruction(value: str, source: str, problem: dict, name: str = None, *, english_amounts: bool = False) -> str:
    """
    (일일 게이트, summarize, resummarize) 품질 검사에 걸린 필드를 다시 요청할 때 덧붙일 지시. 직전 답과 원문은 다시 넣지 않는다.
    금액이 틀렸으면 원문의 금액과 그 한국어 표기를 함께 준다. (1209億ドル = 1,209억 달러. 어림수와 나라 이름 없는 元 은 빠지므로 전체 목록이라고 하지 않는다)
    일본어가 아닌 원문이면 지시가 다르고(RETRY_WRONG_AMOUNT_DIGITS), 틀린 금액의 표기를 먼저 적는다. ($400 Billion = 4,000억 달러)
    번역에서 링크가 빠지거나 바뀌었으면 그 링크를 적어 준다.
    :param value: 걸린 값
    :param problem: 그 값의 find_value_problem 결과
    :param name: 필드 이름 (링크는 translated_text 에서만 본다)
    :param english_amounts: find_value_problem 에 준 것과 같은 값
    """
    if problem["reason"] == REASON_NON_KOREAN:
        japanese = has_kana(source) and _KANA_KANJI_PATTERN.search(value)
        return RETRY_JAPANESE_ANSWER if japanese else RETRY_NON_KOREAN_ANSWER
    instructions = []
    if problem["reason"] not in (REASON_AMOUNT_MISMATCH, REASON_LINK_CHANGED):
        instructions.append(RETRY_BROKEN_WORDS)
    if has_kana(source) and tweet_amount_check.find_wrong_amounts(value, source):
        guide = tweet_amount_check.amount_guide(source)
        instructions.append(RETRY_WRONG_AMOUNTS + (f" In Korean, some of the amounts in the text are: {guide}" if guide else ""))
    if english_amounts and not has_kana(source) and tweet_amount_check_en.find_wrong_amounts(value, source):
        guide = tweet_amount_check_en.amount_guide(value, source)
        instructions.append(RETRY_WRONG_AMOUNT_DIGITS + (f" In Korean, some of the amounts in the text are: {guide}" if guide else ""))
    missing = tweet_verbatim_check.find_missing_links(value, source) if name == "translated_text" else []
    if missing:
        instructions.append("\n".join([RETRY_CHANGED_LINKS, *missing]))
    return "\n".join(instructions)
