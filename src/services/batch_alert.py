"""
정기 트윗 배치가 끝날 때 "계정이 빠졌거나 배치가 실패했다"를 Mattermost 수신 웹훅으로 알리는 모듈

배치 함수가 본문을 watch_batch 로 감싸면, 블록이 어떻게 끝나든(정상, 예외, SystemExit) 결과를 보고 알림을 만들어 보냅니다.
  with batch_alert.watch_batch("tweet") as watch:
      watch.collect_report = collector.collect(...)

  describe_run, record_run           : 배치 결과 판정, 지난 실행과 비교해 알림 만들기 (입출력 없음)
  prune, deliver                     : 오래된 알림 버리기, 오래된 것부터 보내기
  send_to_mattermost, make_sender    : 수신 웹훅 전송
  AlertStateStore                    : 상태 파일(GCS) 읽기·조건부 쓰기
  finish_batch_run                   : 읽기 → 판단 → 정리 → 전송 → 쓰기

Mattermost 서버는 밤과 주말에 꺼져 있으므로, 보내지 못한 알림은 상태 파일에 두었다가 다음 배치가 끝날 때 보냅니다.
환경 변수 MATTERMOST_WEBHOOK_URL 이 없거나 비어 있으면 아무것도 하지 않습니다 (전송·상태 파일·로그 모두 없음).

웹훅 주소는 비밀 값입니다. 로그·예외 문구·반환값·알림 문구·상태 파일에 옮기지 않습니다. 다른 곳에서 받은 예외의 문구에는 주소가
있을 수 있으므로 로그에는 예외 클래스 이름만 적습니다.
알림 처리에서 난 예외는 배치에 영향을 주지 않습니다. 배치의 예외는 그대로 지나갑니다.
"""
import datetime as dt
import json
import logging
import os
import re
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, replace

import pytz

from src.services.tweet_collect_report import (ABORT_LABELS, ABORT_REASON_LIMIT, ACCOUNT_REASON_LIMIT, AccountFailure,
                                               CollectAbort, CollectAborted, CollectReport, one_line)

# 로깅 설정
logger = logging.getLogger(__file__)
formatter = logging.Formatter('%(asctime)s [%(levelname)s] %(filename)s %(lineno)d: %(message)s', datefmt='%Y-%m-%d %H:%M:%S')
logger.setLevel(logging.INFO)
stream_log = logging.StreamHandler(sys.stdout)
stream_log.setFormatter(formatter)
logger.addHandler(stream_log)

kst_timezone = pytz.timezone('Asia/Seoul')

WEBHOOK_ENV = "MATTERMOST_WEBHOOK_URL"

# 상태 파일: 배치 종류별 지난 실행과 아직 보내지 못한 알림
STATE_BUCKET = "gcs-private-pjt-data"
STATE_BLOB = "batch_state/tech_news_summary_mcp.json"
STATE_VERSION = 1

# 시간 한도 (초). 배치가 응답하기 전에 돌기 때문에 단계마다 둔다
SEND_TIMEOUT_SECONDS = 10           # 알림 하나의 전송
DELIVER_BUDGET_SECONDS = 20         # 이 시간이 지나면 다음 알림을 보내지 않는다
TOTAL_BUDGET_SECONDS = 60           # 이 시간이 지나면 다음 단계(전송, 쓰기)를 시작하지 않는다
STATE_REQUEST_TIMEOUT = (5, 10)     # 상태 파일 요청 한 번의 (연결, 읽기)
STATE_RETRY_DEADLINE_SECONDS = 10   # 실패한 상태 파일 요청을 다시 시도하는 시간 (시도하기 전에만 확인하므로 최악은 셋의 합)

# 보관 한도
PENDING_MAX_COUNT = 50
PENDING_MAX_AGE_DAYS = 7

MAX_LISTED_USERS = 10               # 문구에 이름을 적는 계정 수

# 배치 결과 (상태 파일의 status)
OUTCOME_OK = "ok"
OUTCOME_PARTIAL = "partial"         # 끝까지 돌았으나 실패한 계정이 있음
OUTCOME_FAILED = "failed"           # 500 으로 끝남

_UTC_FORMAT = "%Y-%m-%dT%H:%M:%SZ"
_URL_PATTERN = re.compile(r"https?://\S*", re.IGNORECASE)
_TOKEN_MIN_LENGTH = 8               # 웹훅 주소의 마지막 경로 조각이 이보다 짧으면 흔한 낱말일 수 있어 따로 지우지 않는다


class NotifyError(Exception):
    """알림을 보내지 못했을 때의 예외. 문구에 웹훅 주소가 없다"""


class StateConflict(Exception):
    """상태 파일을 읽은 뒤 다른 실행이 바꾸거나 만들어 쓰지 않았을 때의 예외"""


# ============================================================
# 배치 결과
# ============================================================

@dataclass(frozen=True)
class BatchRun:
    """배치 한 번의 결과. 글자는 모두 알림에 그대로 쓸 수 있게 정리돼 있다 (describe_run 으로 만든다)"""
    batch_type: str
    started_at: dt.datetime
    outcome: str                            # OUTCOME_*
    report: CollectReport | None = None
    abort_kind: str | None = None           # 실패: 중단 종류. 중단 종류가 없는 예외면 None
    error_name: str = ""                    # 실패: 예외 클래스 이름
    reason: str = ""                        # 실패: 중단 사유, 중단 종류가 없으면 "예외 클래스 이름: 문구"


def _webhook_token(webhook_url: str) -> str:
    """웹훅 주소의 마지막 경로 조각. 없거나 짧으면 빈 글자"""
    path = webhook_url.split("://", 1)[-1].partition("/")[2]
    token = path.split("?", 1)[0].rstrip("/").rpartition("/")[2]
    return token if len(token) >= _TOKEN_MIN_LENGTH else ""


def _clean(text, limit: int, webhook_url: str = "") -> str:
    """
    알림의 백틱 안에 넣을 수 있는 limit 글자 이하의 한 줄로 만듭니다.
    웹훅 주소(대소문자 무시)와 그 토큰, 다른 주소의 ? 뒤는 지웁니다.
    """
    def shorten(match):
        # 공백 없이 이어진 주소들은 하나로 잡힌다. ? 뒤를 먼저 지우고 나눈다 (나눈 뒤에 지우면 ? 뒤에 있던 주소가 남는다)
        addresses = re.split(r"(?=https?://)", match.group(0).split("?", 1)[0], flags=re.IGNORECASE)
        return "".join(remove_cut_webhook(address) for address in addresses if address)

    def remove_cut_webhook(address):
        # 수집 보고의 사유는 이미 길이를 잘라 … 가 붙어 있을 수 있다. 웹훅 주소의 앞부분만 남았어도 지운다
        head, _, rest = address.partition("…")
        return rest if webhook_url.lower().startswith(head.lower()) else address

    text = _URL_PATTERN.sub(shorten, "" if text is None else str(text))
    for secret in (webhook_url, _webhook_token(webhook_url)):
        if secret:
            text = re.sub(re.escape(secret), "", text, flags=re.IGNORECASE)
    # UTF-8 로 쓸 수 없는 문자(짝 없는 서로게이트)는 역슬래시 표기로 바꾼다. 길어지므로 자르기 전에 바꾼다
    text = text.encode("utf-8", "backslashreplace").decode("utf-8").replace("`", "'")
    return one_line(text, limit)


def _clean_report(report: CollectReport, webhook_url: str) -> CollectReport:
    def names(users):
        return [_clean(user, ACCOUNT_REASON_LIMIT, webhook_url) for user in users]

    abort = report.abort
    if abort is not None:
        abort = CollectAbort(_clean(abort.kind, ABORT_REASON_LIMIT, webhook_url),
                             _clean(abort.reason, ABORT_REASON_LIMIT, webhook_url))
    return replace(report, abort=abort, collector=_clean(report.collector, ACCOUNT_REASON_LIMIT, webhook_url),
                   targets=names(report.targets), succeeded=names(report.succeeded), partial=names(report.partial),
                   failed=[AccountFailure(_clean(failure.user, ACCOUNT_REASON_LIMIT, webhook_url),
                                          _clean(failure.reason, ACCOUNT_REASON_LIMIT, webhook_url))
                           for failure in report.failed])


def describe_run(batch_type: str, started_at: dt.datetime, *, report=None, exc: BaseException | None = None,
                 aborted: tuple | None = None, webhook_url: str = "") -> BatchRun:
    """
    배치가 끝난 모양을 보고 결과(정상, 일부 실패, 실패)와 실패 사유를 정합니다.
    완료와 실패를 가르는 규칙은 src/main.py 의 run_batch_and_respond 와 같습니다 (한쪽을 바꾸면 다른 쪽도 바꿀 것).
    :param report: 배치가 받은 수집 보고. CollectReport 가 아니면 없는 것으로 본다. exc 에 수집 보고가 있으면 그쪽을 쓴다
    :param exc: 배치가 올린 예외 (Exception 이나 SystemExit), 없으면 None
    :param aborted: 배치가 알려 준 (중단 종류, 사유), 없으면 None
    :param webhook_url: 사유에서 지울 웹훅 주소 (결과에는 남지 않는다)
    """
    if isinstance(exc, CollectAborted):
        report = exc.report
    report = _clean_report(report, webhook_url) if isinstance(report, CollectReport) else None

    if exc is None or (isinstance(exc, SystemExit) and exc.code in (0, None)):
        outcome = OUTCOME_PARTIAL if report and report.failed else OUTCOME_OK
        return BatchRun(batch_type, started_at, outcome, report)

    if aborted is None and report and report.abort:
        aborted = (report.abort.kind, report.abort.reason)
    error_name = type(exc).__name__
    kind, reason = aborted or (None, f"{error_name}: {exc}" if str(exc).strip() else error_name)
    if kind is not None:
        kind = _clean(kind, ABORT_REASON_LIMIT, webhook_url)
    return BatchRun(batch_type, started_at, OUTCOME_FAILED, report, kind, error_name,
                    _clean(reason, ABORT_REASON_LIMIT, webhook_url))


# ============================================================
# 시각
# ============================================================

def _utc_now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def _format_utc(moment: dt.datetime) -> str:
    return moment.astimezone(dt.timezone.utc).strftime(_UTC_FORMAT)


def _parse_time(value) -> dt.datetime | None:
    """시간대가 있는 ISO 시각이면 datetime, 아니면 None"""
    try:
        moment = dt.datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    return moment if moment.utcoffset() is not None else None


def _kst(moment: dt.datetime) -> str:
    return moment.astimezone(kst_timezone).strftime("%Y-%m-%d %H:%M KST")


def _kst_from_text(value) -> str | None:
    """상태 파일의 시각을 문구에 쓰는 KST 로 바꿉니다. 시각이 아니거나 KST 로 바꾸면 날짜 범위를 넘으면 None"""
    moment = _parse_time(value)
    try:
        return _kst(moment) if moment else None
    except OverflowError:
        return None


# ============================================================
# 문구 (Mattermost 마크다운)
# ============================================================

def _code(text: str) -> str:
    """코드 표시. 계정 이름의 밑줄이 기울임으로 바뀌지 않게 한다"""
    return f"`{text or '-'}`"


def _name_list(users: list) -> str:
    names = [_code(user) for user in users[:MAX_LISTED_USERS]]
    if len(users) > MAX_LISTED_USERS:
        names.append(f"그 밖 {len(users) - MAX_LISTED_USERS}명")
    return ", ".join(names)


def _partial_period_lines(report: CollectReport) -> list:
    """구간 일부만 받은 계정 줄. 이것만으로는 알리지 않고, 다른 이유로 알림이 나갈 때 덧붙인다"""
    if not report.partial:
        return []
    return [f"- 구간 일부만 받은 계정 {len(report.partial)}명: {_name_list(report.partial)}"]


def _run_line(run: BatchRun, log_keyword: str) -> str:
    collector = f" · 수집기 {_code(run.report.collector)}" if run.report else ""
    return f"- 실행: {_code(run.batch_type)}{collector} · 로그 검색어 {_code(log_keyword)}"


def _partial_text(run: BatchRun, user_streaks: dict) -> str:
    report = run.report
    lines = [f"#### ⚠️ 트윗 수집 일부 실패: {run.batch_type} ({_kst(run.started_at)})",
             f"- 대상 {len(report.targets)}명 중 실패 {len(report.failed)}명 "
             f"(성공 {len(report.succeeded)}명, 게시글 {report.total_posts}건)"]
    for failure in report.failed[:MAX_LISTED_USERS]:
        streak = user_streaks[failure.user]
        lines.append(f"  - {_code(failure.user)}: {_code(failure.reason)}" + (f" ({streak}회 연속)" if streak >= 2 else ""))
    if len(report.failed) > MAX_LISTED_USERS:
        lines.append(f"  - 그 밖 {len(report.failed) - MAX_LISTED_USERS}명")
    # tweet_2nd 는 하루 두 번(간격 10·14시간)이라 한 번 빠지면 다음 배치의 수집 구간(18시간)이 그 몫을 다 덮지 못한다
    if run.batch_type == "tweet_2nd":
        lines.append("- 하루 두 번 도는 목록이라 약 6시간 구간의 글이 빠질 수 있습니다.")
    else:
        lines.append("- 다음 배치가 최근 18시간을 다시 수집합니다.")
    lines += _partial_period_lines(report)
    lines.append(_run_line(run, "수집 결과:"))
    return "\n".join(lines)


def _failed_text(run: BatchRun) -> str:
    lines = [f"#### ❌ 트윗 배치 실패: {run.batch_type} ({_kst(run.started_at)})"]
    if run.abort_kind is not None:
        lines.append(f"- 사유: {_code(ABORT_LABELS.get(run.abort_kind, run.abort_kind))} — {_code(run.reason)}")
    else:
        lines.append(f"- 사유: {_code(run.reason)}")
    if run.report:
        report, not_attempted = run.report, len(run.report.not_attempted)
        # 대상 계정을 정하기 전에 중단했으면 대상이 비어 있다. "대상 0명" 은 알려 주는 것이 없어 적지 않는다
        if report.targets:
            lines.append(f"- 수집: 대상 {len(report.targets)}명 중 성공 {len(report.succeeded)}명, 실패 {len(report.failed)}명"
                         + (f"({_name_list(report.failed_users)})" if report.failed else "")
                         + (f", 중단으로 미수집 {not_attempted}명" if not_attempted else ""))
        lines += _partial_period_lines(report)
    # 요약기는 계정 한 명을 처리할 때마다 저장하므로, 수집이 끝난 뒤에 실패했으면 앞 계정들의 요약은 남아 있을 수 있다
    if run.abort_kind is not None or run.error_name == CollectAborted.__name__:
        lines.append("- 응답 500. 이 배치의 요약은 저장되지 않았습니다.")
    elif run.report:
        lines.append("- 응답 500. 수집 뒤 단계(번역/요약 등)에서 실패했습니다. 앞서 처리한 계정의 요약은 저장됐을 수 있습니다.")
    else:
        lines.append("- 응답 500.")
    lines.append(_run_line(run, "[배치 실패]"))
    return "\n".join(lines)


def _recovered_text(run: BatchRun, last: dict) -> str:
    cause = last["signature"].partition("|")[2]
    return (f"#### ✅ 트윗 배치 복구: {run.batch_type} ({_kst(run.started_at)})\n"
            f"- 실패가 {last['streak']}회 이어졌습니다 "
            f"(처음 {_kst_from_text(last['since'])}, 사유 {_code(ABORT_LABELS.get(cause, cause))}).")


def _enabled_text(run: BatchRun) -> str:
    return (f"#### 🔔 트윗 수집 실패 알림이 켜졌습니다 ({_kst(run.started_at)})\n"
            "- 정기 배치 `tweet` · `tweet_2nd` 에서 계정이 빠지거나 배치가 실패하면 이 채널로 알립니다.\n"
            "- 서버가 꺼진 시간의 알림은 보관했다가 다음 배치에서 보냅니다.")


# ============================================================
# 판단
# {"version": 1, "last_run": {배치 종류: 지난 실행}, "pending": [알림, ...]}
# ============================================================

def empty_state() -> dict:
    return {"version": STATE_VERSION, "last_run": {}, "pending": []}


def _is_count(value) -> bool:
    """1 이상의 정수인지 (JSON 의 true 는 파이썬에서 정수로 통하므로 뺀다)"""
    return isinstance(value, int) and not isinstance(value, bool) and value >= 1


def _last_run(state: dict, batch_type: str) -> dict | None:
    """이 배치 종류의 지난 실행. 없거나 사람이 고쳐 모양이 다르면 None"""
    last = state["last_run"].get(batch_type)
    if not isinstance(last, dict) or not isinstance(last.get("signature"), str):
        return None
    if last.get("status") == OUTCOME_OK:
        return last
    if last.get("status") not in (OUTCOME_PARTIAL, OUTCOME_FAILED):
        return None
    if not _is_count(last.get("streak")) or _kst_from_text(last.get("since")) is None:
        return None
    return last


def record_run(state: dict, run: BatchRun, *, now: dt.datetime, first_run: bool = False) -> tuple[dict, list]:
    """
    같은 배치 종류의 지난 실행과 비교해 이번 실행의 기록과 알림을 만듭니다. (state 는 바꾸지 않음)
    일부 실패는 실행마다 알리고, 배치 실패는 서명이 같은 실패가 이어지면 처음 한 번만, 복구는 배치 실패 뒤에만 알립니다.
    :param now: 알림을 만든 시각
    :param first_run: 상태 파일이 없던 실행이면 True (켜짐 알림을 넣는다)
    :return: (last_run[배치 종류] 에 넣을 기록, 알림 목록)
    """
    last = _last_run(state, run.batch_type)
    last_status = last["status"] if last else None
    started_at = _format_utc(run.started_at)
    failed_users = run.report.failed_users if run.report else []

    if run.outcome == OUTCOME_FAILED:
        signature = f"{OUTCOME_FAILED}|{run.error_name if run.abort_kind is None else run.abort_kind}"
    elif run.outcome == OUTCOME_PARTIAL:
        signature = f"{OUTCOME_PARTIAL}|{','.join(sorted(failed_users))}"
    else:
        signature = OUTCOME_OK

    if run.outcome == OUTCOME_OK:
        streak, since = 0, None
    elif run.outcome == last_status:
        streak, since = last["streak"] + 1, last["since"]
    else:
        streak, since = 1, started_at

    last_streaks = last.get("user_streaks") if last else None
    if not isinstance(last_streaks, dict):
        last_streaks = {}
    user_streaks = {}
    for user in failed_users:
        previous = last_streaks.get(user)
        user_streaks[user] = previous + 1 if _is_count(previous) else 1

    texts = []
    if first_run:
        texts.append(("enabled", _enabled_text(run)))
    if last_status == OUTCOME_FAILED and run.outcome != OUTCOME_FAILED:
        texts.append(("recovered", _recovered_text(run, last)))
    if run.outcome == OUTCOME_PARTIAL:
        texts.append((OUTCOME_PARTIAL, _partial_text(run, user_streaks)))
    elif run.outcome == OUTCOME_FAILED and not (last and last["signature"] == signature):
        texts.append((OUTCOME_FAILED, _failed_text(run)))

    id_prefix = f"{run.started_at.astimezone(dt.timezone.utc):%Y%m%dT%H%M%SZ}-{run.batch_type}"
    notices = [{"id": f"{id_prefix}-{kind}", "kind": kind, "batch_type": run.batch_type, "text": text,
                "created_at": _format_utc(now)} for kind, text in texts]
    entry = {"started_at": started_at, "status": run.outcome, "signature": signature, "failed_users": failed_users,
             "user_streaks": user_streaks, "streak": streak, "since": since}
    return entry, notices


def prune(pending: list, now: dt.datetime) -> list:
    """만든 지 PENDING_MAX_AGE_DAYS 일이 지난 알림과, 그 뒤에도 PENDING_MAX_COUNT 개를 넘는 만큼 오래된 알림을 뺀 목록"""
    oldest = now - dt.timedelta(days=PENDING_MAX_AGE_DAYS)
    return [notice for notice in pending if _parse_time(notice["created_at"]) >= oldest][-PENDING_MAX_COUNT:]


def deliver(pending: list, send, *, clock=time.monotonic) -> int:
    """
    앞(오래된 것)에서부터 보내고 보낸 개수를 돌려줍니다. (pending 은 바꾸지 않음)
    첫 실패에서 멈추고, 시작한 지 DELIVER_BUDGET_SECONDS 초가 지났으면 다음 것을 보내지 않습니다.
    """
    started = clock()
    for sent, notice in enumerate(pending):
        left = len(pending) - sent
        if clock() - started >= DELIVER_BUDGET_SECONDS:
            logger.warning(f"[수집 알림] 전달 한도({DELIVER_BUDGET_SECONDS}초)가 지나 멈춥니다 (남은 알림 {left}건)")
            return sent
        try:
            send(notice["text"])
        except Exception as e:
            cause = str(e) if isinstance(e, NotifyError) else type(e).__name__
            logger.warning(f"[수집 알림] 전송 실패 ({cause}), 남은 알림 {left}건")
            return sent
    return len(pending)


# ============================================================
# 전송 (Mattermost 수신 웹훅)
# ============================================================

class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """3xx 를 따라가지 않고 HTTPError 로 만든다. 따라가면 본문이 빠진 채 성공처럼 보인다"""

    def redirect_request(self, *args, **kwargs):
        return None


def send_to_mattermost(url: str, text: str, timeout: float = SEND_TIMEOUT_SECONDS) -> None:
    """글 하나를 보냅니다. 2xx 만 성공이고, 실패는 모두 주소가 없는 문구의 NotifyError 로 바꿉니다"""
    try:
        body = json.dumps({"text": text}, ensure_ascii=False).encode("utf-8", "backslashreplace")
        request = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.build_opener(_NoRedirect).open(request, timeout=timeout):
            return
    except urllib.error.HTTPError as e:
        e.close()
        failure = f"HTTP {e.code}"
    except Exception as e:
        failure = type(e).__name__
    # 원래 예외에는 주소가 있을 수 있다. except 밖에서 올려 __context__ 로도 이어지지 않게 한다
    raise NotifyError(failure) from None


def make_sender(url: str):
    """웹훅 주소를 안에 담은 전송 함수 send(text) 를 만듭니다. (주소가 repr 에 나오지 않게 partial 대신 함수로 감쌈)"""
    def send(text: str) -> None:
        send_to_mattermost(url, text)
    return send


# ============================================================
# 상태 파일 (GCS)
# ============================================================

class AlertStateStore:
    """상태 파일 하나를 읽고 generation 조건으로 쓴다. GCS 클라이언트는 받지 않았으면 처음 쓸 때 만든다"""

    def __init__(self, client=None):
        self._client = client

    def _get_blob(self):
        if self._client is None:
            from google.cloud import storage
            self._client = storage.Client()
        return self._client.bucket(STATE_BUCKET).blob(STATE_BLOB)

    @staticmethod
    def _request_limits() -> dict:
        """요청마다 거는 시간 제한. 라이브러리 기본값(한 번에 60초, 120초 동안 재시도)은 배치를 오래 붙잡는다"""
        from google.cloud.storage.retry import DEFAULT_RETRY
        return {"timeout": STATE_REQUEST_TIMEOUT, "retry": DEFAULT_RETRY.with_timeout(STATE_RETRY_DEADLINE_SECONDS)}

    def load(self) -> tuple[dict, int]:
        """
        :return: (상태, 읽은 내용의 generation). 파일이 없으면 (빈 상태, 0), 내용이 깨졌거나 모르는 version 이면 WARNING 을
                 남기고 (빈 상태, 그 파일의 generation). 그 밖의 GCS 오류는 그대로 올린다
        """
        from google.api_core.exceptions import NotFound

        blob = self._get_blob()
        try:
            raw = blob.download_as_bytes(**self._request_limits())
        except NotFound:
            return empty_state(), 0
        # 내려받은 응답의 generation. 없으면 예외로 끝낸다 (조건 없이 쓰면 다른 실행의 변경을 덮어쓴다)
        generation = int(blob.generation)

        problem = None
        try:
            state = json.loads(raw)
        except ValueError as e:
            problem = type(e).__name__
        else:
            if not isinstance(state, dict):
                problem = "최상위가 사전이 아님"
            elif state.get("version") != STATE_VERSION:
                problem = "모르는 version"
        if problem:
            logger.warning(f"[수집 알림] 상태 파일 내용이 올바르지 않아 새로 시작합니다 ({problem})")
            return empty_state(), generation
        return state, generation

    def save(self, state: dict, generation: int) -> None:
        """파일의 지금 generation 이 읽을 때와 같을 때만 씁니다 (0 이면 파일이 없을 때만). 다르면 StateConflict"""
        from google.api_core.exceptions import PreconditionFailed

        # backslashreplace 가 쓰는 \udXXX 는 JSON 의 이스케이프와 같아, 짝 없는 서로게이트도 다시 읽을 수 있게 남는다
        content = json.dumps(state, ensure_ascii=False, indent=1).encode("utf-8", "backslashreplace")
        try:
            self._get_blob().upload_from_string(content, content_type="application/json", if_generation_match=generation,
                                                **self._request_limits())
        except PreconditionFailed:
            raise StateConflict(f"generation {generation}") from None


def default_store() -> AlertStateStore:
    """운영 상태 파일의 저장소"""
    return AlertStateStore()


# ============================================================
# 전체 흐름
# ============================================================

@dataclass(frozen=True)
class FinishResult:
    """알림 처리 한 번의 결과"""
    result: str      # sent: 모두 보냄 | stored: 보관된 알림이 남음 | none: 보낼 것이 없음 | failed: 읽기·쓰기 실패나 한도 초과
    notices: int     # 이번 실행이 만든 알림 수
    sent: int        # 이번에 보낸 수 (보관분 포함)
    pending: int     # 보내지 못하고 남은 수 (state 가 failed 면 저장되지 않았다)
    state: str       # 상태 파일: saved | unchanged | failed


def _is_notice(item) -> bool:
    return (isinstance(item, dict) and isinstance(item.get("id"), str) and isinstance(item.get("text"), str)
            and _parse_time(item.get("created_at")) is not None)


def _usable_state(state: dict) -> dict:
    """사람이 고쳐 모양이 달라진 부분만 버린 상태. (last_run 의 항목은 그 배치 종류가 돌 때 _last_run 이 확인)"""
    pending, last_run = state.get("pending"), state.get("last_run")
    notices = [item for item in pending if _is_notice(item)] if isinstance(pending, list) else []
    if notices != pending or not isinstance(last_run, dict):
        logger.warning("[수집 알림] 상태 파일에서 모양이 이상한 부분을 버립니다")
    return {**state, "last_run": last_run if isinstance(last_run, dict) else {}, "pending": notices}


def _is_changed(before: dict, after: dict, batch_type: str) -> bool:
    """쓸 것이 있는지. 정상이 이어질 때마다 쓰지 않게, 지난 실행의 시작 시각만 다른 것은 바뀐 것으로 보지 않는다"""
    if before.get("pending") != after["pending"] or not isinstance(before.get("last_run"), dict):
        return True
    last = before["last_run"].get(batch_type)
    entry = after["last_run"][batch_type]
    return not isinstance(last, dict) or {**last, "started_at": None} != {**entry, "started_at": None}


def _merge(latest: dict, batch_type: str, entry: dict, sent_ids: set, unsent: list, now: dt.datetime) -> dict:
    """다른 실행이 그 사이 저장한 상태에 이번 실행의 변경만 얹습니다"""
    latest = _usable_state(latest)
    pending = [notice for notice in latest["pending"] if notice["id"] not in sent_ids]
    # 쓰기가 됐는데 응답만 못 받은 경우에는 이번 알림이 이미 들어 있다
    known_ids = {notice["id"] for notice in pending}
    pending += [notice for notice in unsent if notice["id"] not in known_ids]
    pending.sort(key=lambda notice: _parse_time(notice["created_at"]))
    return {**latest, "last_run": {**latest["last_run"], batch_type: entry}, "pending": prune(pending, now)}


def finish_batch_run(store: AlertStateStore, run: BatchRun, *, send, now: dt.datetime, clock=time.monotonic) -> FinishResult:
    """
    배치 한 번의 알림을 처리합니다: 상태 읽기 → 알림 만들기 → 오래된 것 버리기 → 전송 → (바뀐 것이 있으면) 상태 쓰기.
    예외를 올리지 않습니다.
    :param send: 전송 함수 send(text)
    :param now: 알림을 만든 시각
    :param clock: 시간 한도를 재는 시계 (초)
    """
    try:
        result = _finish(store, run, send, now, clock)
    except (Exception, SystemExit) as e:
        logger.warning(f"[수집 알림] 처리 실패 ({type(e).__name__})")
        return FinishResult("failed", 0, 0, 0, "failed")
    logger.info(f"[수집 알림] batch_type={run.batch_type} outcome={run.outcome} notices={result.notices} "
                f"sent={result.sent} pending={result.pending} state={result.state}")
    return result


def _finish(store, run: BatchRun, send, now: dt.datetime, clock) -> FinishResult:
    started = clock()

    def out_of_time(next_step: str) -> bool:
        if clock() - started < TOTAL_BUDGET_SECONDS:
            return False
        logger.warning(f"[수집 알림] 전체 한도({TOTAL_BUDGET_SECONDS}초)가 지나 {next_step}부터 건너뜁니다")
        return True

    generation = None      # None 이면 읽지 못해 저장하지 않는다
    try:
        loaded, generation = store.load()
    except Exception as e:
        logger.warning(f"[수집 알림] 상태 파일을 읽지 못해 이번 알림만 보내 보고 저장하지 않습니다 ({type(e).__name__})")
        loaded = empty_state()

    state = _usable_state(loaded)
    entry, notices = record_run(state, run, now=now, first_run=generation == 0)
    pending = prune(state["pending"] + notices, now)
    dropped = len(state["pending"]) + len(notices) - len(pending)
    if dropped:
        logger.warning(f"[수집 알림] 오래된 알림 {dropped}건을 보내지 못한 채 버립니다")

    sent = 0
    if pending:
        if out_of_time("전송"):
            return FinishResult("failed", len(notices), 0, len(pending), "failed")
        sent = deliver(pending, send, clock=clock)
    sent_ids = {notice["id"] for notice in pending[:sent]}
    pending = pending[sent:]

    if generation is None:
        return FinishResult("failed", len(notices), sent, len(pending), "failed")

    state = {**state, "last_run": {**state["last_run"], run.batch_type: entry}, "pending": pending}
    state_result = "unchanged"
    if _is_changed(loaded, state, run.batch_type):
        def merge(latest):
            unsent = [notice for notice in notices if notice["id"] not in sent_ids]
            return _merge(latest, run.batch_type, entry, sent_ids, unsent, now)

        saved = _save(store, state, generation, merge, out_of_time)
        if saved is None:
            return FinishResult("failed", len(notices), sent, len(pending), "failed")
        state, state_result = saved, "saved"

    left = len(state["pending"])
    return FinishResult("stored" if left else "sent" if sent else "none", len(notices), sent, left, state_result)


def _save(store, state: dict, generation: int, merge, out_of_time) -> dict | None:
    """상태를 쓰고 쓴 내용을 돌려줍니다. 그 사이 다른 실행이 썼으면 한 번만 다시 읽어 합칩니다. 쓰지 못하면 None"""
    if out_of_time("상태 쓰기"):
        return None
    try:
        try:
            store.save(state, generation)
            return state
        except StateConflict:
            if out_of_time("상태 다시 쓰기"):
                return None
        latest, generation = store.load()
        state = merge(latest)
        if out_of_time("상태 다시 쓰기"):
            return None
        store.save(state, generation)
        return state
    except Exception as e:
        logger.warning(f"[수집 알림] 상태 파일을 쓰지 못했습니다 ({type(e).__name__})")
        return None


# ============================================================
# 배치 감시
# ============================================================

class BatchWatch:
    """watch_batch 가 내주는 컨텍스트 매니저. 블록 안에서 수집 보고와 중단 사유를 받는다"""

    def __init__(self, batch_type: str, now, clock):
        self.collect_report = None      # 배치가 수집기의 반환값을 넣는다 (CollectReport 가 아니면 보고 없음으로 본다)
        self._batch_type = batch_type
        self._now = now
        self._clock = clock
        self._aborted = None
        self._started_at = None

    def aborted(self, kind: str, reason: str) -> None:
        """배치가 스스로 중단하는 이유(ABORT_* 와 사유 문장)를 알립니다. 이어서 예외를 올려야 실패로 처리됩니다"""
        self._aborted = (kind, reason)

    def __enter__(self):
        self._started_at = self._now()
        return self

    def __exit__(self, exc_type, exc, traceback):
        # 배치 결과가 아닌 것(KeyboardInterrupt, GeneratorExit 등)은 지나 보낸다
        if exc is None or isinstance(exc, (Exception, SystemExit)):
            try:
                self._notify(exc)
            # 알림 처리에서 난 SystemExit 가 나가면 배치의 예외를 가려, 실패한 배치가 200 이 되거나 끝난 배치가 500 이 된다
            except (Exception, SystemExit) as e:
                logger.warning(f"[수집 알림] 처리 실패 ({type(e).__name__})")
        return False    # 배치의 예외를 삼키지 않는다

    def _notify(self, exc):
        webhook_url = os.environ.get(WEBHOOK_ENV, "").strip()
        if not webhook_url:
            return
        run = describe_run(self._batch_type, self._started_at, report=self.collect_report, exc=exc,
                           aborted=self._aborted, webhook_url=webhook_url)
        finish_batch_run(default_store(), run, send=make_sender(webhook_url), now=self._now(), clock=self._clock)


def watch_batch(batch_type: str, *, now=None, clock=time.monotonic) -> BatchWatch:
    """
    정기 배치 한 번을 감시합니다. 블록이 끝나면 결과에 따라 Mattermost 로 알립니다.
    배치의 예외는 그대로 올라가고, 알림 처리의 예외는 밖으로 나가지 않습니다. 웹훅 설정은 블록을 나갈 때 읽습니다.
    :param batch_type: 배치 종류 (tweet, tweet_2nd)
    :param now: 지금 시각(UTC datetime)을 돌려주는 함수, 없으면 실제 시각
    :param clock: 시간 한도를 재는 시계 (초)
    """
    return BatchWatch(batch_type, now or _utc_now, clock)
