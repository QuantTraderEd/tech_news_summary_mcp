#!/bin/bash
# 긴 글 시간 초과(본문이 'ft timeout' 으로 저장되는 문제) Cloud Run 로그 모니터링 실행 스크립트 (수동 실행)
# Cloud Logging 을 읽기만 하고(gcloud logging read) GCS·X·FxTwitter·Gemini 에는 접근하지 않습니다.
# 개발 계획서: doc/plans/DEV_PLAN_I3-5_FT_TIMEOUT_20261229.md
#
# 사용:
#   ./scripts/run_tweet_long_post_log_monitor.sh                                    # 최근 30일 (오늘(UTC) 포함)
#   ./scripts/run_tweet_long_post_log_monitor.sh --days 7                           # 최근 7일
#   ./scripts/run_tweet_long_post_log_monitor.sh --since 20261201 --until 20261215  # 기간 지정 (UTC 일자, 양 끝 포함)
#   ./scripts/run_tweet_long_post_log_monitor.sh --offline --format json            # 받아 둔 캐시만으로 JSON 출력
#
# 주요 옵션:
#   --days <N> | --since <YYYYMMDD> --until <YYYYMMDD>  : 대상 기간 (UTC 일자, 기본: --days 30)
#   --refetch | --offline                               : 캐시가 있어도 다시 받아 합치기 | gcloud 를 부르지 않고 캐시만 사용
#   --format text|json                                  : 표준 출력 형식 (기본: text, 진행 로그는 stderr 로 분리)
#   --work-dir <폴더>                                   : 작업 폴더 (기본: data/tweet_long_post_log_monitor, 상대 경로는 프로젝트 루트 기준)
#   --service <이름> / --project <ID>                   : Cloud Run 서비스 / GCP 프로젝트 (기본: gcloud 설정값)
#   --limit-per-day <N> / --timeout <초>                : 하루 최대 줄 수(기본 100000) / gcloud 호출 시간 제한(기본 300초)
#
# 표준 출력(리포트)은 {작업 폴더}/reports/{UTC 시각}_report.txt 에도 남습니다 (실패하면 남기지 않음).
# 종료 코드: 정상 0, 로그를 받지 못함·다른 서비스의 캐시·이미 실행 중(같은 작업 폴더) 1, 인자 오류 2

PJT_HOME="$(cd "$(dirname "$0")/.." && pwd)"
cd "$PJT_HOME" || exit 1

# gcloud 가 /snap/bin 에 있고 셸 PATH 에 빠져 있을 때가 있다
export PATH="$PATH:/snap/bin"

PYTHON="$PJT_HOME/.venv/bin/python3"
SCRIPT="$PJT_HOME/src/services/tweet_long_post_log_monitor.py"

# 리포트를 같은 작업 폴더에 남기기 위해 --work-dir 만 여기서도 읽는다
WORK_DIR="$PJT_HOME/data/tweet_long_post_log_monitor"
previous=""
for arg in "$@"; do
    case "$arg" in
        -h|--help) exec "$PYTHON" "$SCRIPT" --help ;;
        --work-dir=*) WORK_DIR="${arg#--work-dir=}" ;;
    esac
    [ "$previous" = "--work-dir" ] && WORK_DIR="$arg"
    previous="$arg"
done

mkdir -p "$WORK_DIR/reports" || exit 1

# 같은 장비에서 겹쳐 실행되지 않게 한다 (캐시·리포트 파일 충돌 방지)
exec 9> "$WORK_DIR/run.lock"
if ! flock -n 9; then
    echo "이미 실행 중입니다." >&2
    exit 1
fi

# 안내와 진행 로그는 stderr 에만 내고 stdout 은 그대로 보존한다 (--format json 파이핑 호환)
REPORT_FILE="$WORK_DIR/reports/$(date -u +%Y%m%d_%H%M%S)_report.txt"
"$PYTHON" "$SCRIPT" "$@" | tee "$REPORT_FILE"
exit_code=${PIPESTATUS[0]}
if [ "$exit_code" -eq 0 ]; then
    echo "리포트 저장: $REPORT_FILE" >&2
else
    rm -f "$REPORT_FILE"
    echo "tweet_long_post_log_monitor.py 가 실패했습니다. (exit code: $exit_code)" >&2
fi
exit "$exit_code"
