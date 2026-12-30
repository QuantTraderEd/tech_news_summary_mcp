"""
트윗 수집 보고 자료형 (수집기가 채우고, 배치의 수집 알림이 읽는다)

성공·실패한 계정과 중단 사유를 담는 값과, 수집을 중단할 때 올리는 예외(CollectAborted)만 있다.
로그를 남기지 않고 네트워크·GCS·파일에 접근하지 않는 순수 모듈이며, 표준 라이브러리만 쓴다.
"""
from dataclasses import dataclass, field

# 수집 중단 종류
ABORT_COOKIE_DOWNLOAD = "cookie_download"      # GCS 에서 쿠키 파일을 받지 못함
ABORT_CONFIG = "config"                        # config.json 없음·키 없음
ABORT_LOGIN = "login"                          # 처음 쿠키 로그인 실패
ABORT_LOGGED_OUT = "logged_out"                # 수집 중 재확인에서 로그인이 풀려 있음
ABORT_CONSECUTIVE = "consecutive_failures"     # 여러 계정이 연속으로 실패
ABORT_ALL_FAILED = "all_failed"                # 모든 계정이 실패
ABORT_ZERO_POSTS = "zero_posts"                # 수집한 게시글이 0건
ABORT_SINGLE_USER = "single_user_failed"       # 단일 계정 모드의 실패
ABORT_UNEXPECTED = "unexpected"                # 그 밖 (웹 드라이버 설정 실패, 기준 일자 오류 등)

# 중단 종류 -> 알림에 쓰는 이름
ABORT_LABELS = {
    ABORT_COOKIE_DOWNLOAD: "쿠키 파일 오류",
    ABORT_CONFIG: "설정 파일 오류",
    ABORT_LOGIN: "쿠키 로그인 실패",
    ABORT_LOGGED_OUT: "수집 중 로그인 풀림",
    ABORT_CONSECUTIVE: "수집 연속 실패",
    ABORT_ALL_FAILED: "수집 전원 실패",
    ABORT_ZERO_POSTS: "수집 게시글 0건",
    ABORT_SINGLE_USER: "단일 계정 수집 실패",
    ABORT_UNEXPECTED: "수집 중 예기치 못한 오류",
}

# 사유 한 줄의 길이 제한
ACCOUNT_REASON_LIMIT = 120
ABORT_REASON_LIMIT = 200

# Selenium 이 일부 예외의 msg 뒤에 덧붙이는 문서 안내의 시작 부분 (알림 사유에서는 잘라낸다)
_SELENIUM_SUPPORT_MARKER = "; For documentation on this error"


def one_line(text, limit: int) -> str:
    """연속 공백(줄바꿈·탭 포함)을 공백 하나로 줄여 limit 글자 이하의 한 줄로 만듭니다. 넘치면 끝에 … 를 붙입니다"""
    if text is None:
        return ""
    line = " ".join(str(text).split())
    if len(line) > limit:
        return line[:limit - 1] + "…"
    return line


def describe_exception(exc: BaseException, limit: int = ACCOUNT_REASON_LIMIT) -> str:
    """예외를 알림에 쓸 한 줄("클래스 이름: 메시지 첫 줄")로 바꿉니다. 메시지가 없으면 클래스 이름만 씁니다"""
    message = str(exc)
    # Selenium 예외의 str() 은 "Message: …" 뒤에 Stacktrace 가 붙는 모양이라, 메시지만 담긴 msg 속성을 쓴다
    if message.startswith("Message:") and hasattr(exc, "msg"):
        message = str(exc.msg or "")
        if _SELENIUM_SUPPORT_MARKER in message:
            message = message.split(_SELENIUM_SUPPORT_MARKER, 1)[0]
            # 메시지 없이 만든 예외는 안내 문구 앞에 "None" 만 남는다
            if message.strip() == "None":
                message = ""
    first_line = next((line.strip() for line in message.splitlines() if line.strip()), "")
    name = type(exc).__name__
    return one_line(f"{name}: {first_line}" if first_line else name, limit)


@dataclass(frozen=True)
class AccountFailure:
    """수집에 실패한 계정과 그 사유"""
    user: str
    reason: str

    def __post_init__(self):
        object.__setattr__(self, "reason", one_line(self.reason, ACCOUNT_REASON_LIMIT))


@dataclass(frozen=True)
class CollectAbort:
    """수집을 중단한 종류(ABORT_*)와 사유"""
    kind: str
    reason: str

    def __post_init__(self):
        object.__setattr__(self, "reason", one_line(self.reason, ABORT_REASON_LIMIT))


@dataclass
class CollectReport:
    """수집 한 번의 결과"""
    collector: str                                          # "cookie" | "fxtwitter"
    targets: list                                           # 대상 계정 (수집 순서)
    succeeded: list = field(default_factory=list)
    failed: list = field(default_factory=list)              # AccountFailure
    total_posts: int = 0
    partial: list = field(default_factory=list)             # 비로그인 수집기: 구간 일부만 받은 계정
    abort: CollectAbort | None = None

    @property
    def failed_users(self) -> list:
        """실패한 계정 이름 (failed 순서)"""
        return [failure.user for failure in self.failed]

    @property
    def not_attempted(self) -> list:
        """성공도 실패도 아닌 대상 계정 (대상 순서)"""
        attempted = set(self.succeeded) | set(self.failed_users)
        return [user for user in self.targets if user not in attempted]


class CollectAborted(SystemExit):
    """수집을 중단했다. code 는 1 (sys.exit(1) 과 같은 종료 코드)이고, 중단 내용은 report.abort 에 있다"""

    def __init__(self, report: CollectReport):
        super().__init__(1)
        self.report = report

    def __str__(self) -> str:
        if self.report.abort is None:
            return "수집을 중단했습니다"
        return self.report.abort.reason
