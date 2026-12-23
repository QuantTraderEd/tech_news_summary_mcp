#!/bin/bash
# 트위터 유저별 과거 일자 범위 수집 배치
# 사용: ./scripts/run_tweet_scrapper_history.sh (--usernames <a,b> | --user-list <1st|2nd|all>) --start-ymd <yyyymmdd> --end-ymd <yyyymmdd> [옵션...]
#   예) ./scripts/run_tweet_scrapper_history.sh --usernames kakashiii111 --start-ymd 20261201 --end-ymd 20261203             (미리보기)
#       nohup ./scripts/run_tweet_scrapper_history.sh --usernames kakashiii111 --start-ymd 20261101 --end-ymd 20261130 --execute > /dev/null 2>&1 &   (반영)
#       ./scripts/run_tweet_scrapper_history.sh --user-list 2nd --start-ymd 20261205 --end-ymd 20261207 --execute
#       ./scripts/run_tweet_scrapper_history.sh --usernames kakashiii111 --start-ymd 20261201 --end-ymd 20261203 --no-gcs   (GCS 없이 미리보기)
#   업로드만 (--upload-only: 쿠키 다운로드·브라우저·검색 없이, 상태 ok·로컬 파일 있음·GCS none 인 건만 GCS 에 올림.
#            tweet_source_fetch.py by-profile 출력 폴더를 --work-dir 로 줌. 수집이 필요한 건은 받지 못함으로 세고 넘어감)
#       ./scripts/run_tweet_scrapper_history.sh --usernames semi_journal_jp --start-ymd 20260101 --end-ymd 20261128 --upload-only --work-dir data/tweet_source_fetch/profile_semi_journal_jp_2026             (업로드 미리보기, GCS 를 쓰지 않음)
#       ./scripts/run_tweet_scrapper_history.sh --usernames semi_journal_jp --start-ymd 20260101 --end-ymd 20261128 --upload-only --work-dir data/tweet_source_fetch/profile_semi_journal_jp_2026 --execute   (업로드)
#   --work-dir 의 상대 경로는 프로젝트 루트 기준이다(아래에서 cd 함). 잠금 파일과 로그는 --work-dir 와 관계없이 data/tweet_history 에 남는다.

PJT_HOME="$(cd "$(dirname "$0")/.." && pwd)"
cd "$PJT_HOME" || exit 1

WORK_DIR="$PJT_HOME/data/tweet_history"
mkdir -p "$WORK_DIR/logs"
LOG_FILE="$WORK_DIR/logs/$(date -u +%Y%m%d_%H%M%S).log"

# 같은 장비에서 겹쳐 실행되지 않게 한다
# flock 명령이 없으면(macOS 기본) 같은 flock(2) 잠금을 python(fcntl.flock)으로 fd 9 에 건다.
# 잠금은 fd 9 를 연 프로세스(이 셸과 python·tee)가 모두 끝날 때까지 유지되고, 비정상 종료해도 커널이 풀어 준다.
# (남은 잠금을 지우거나 PID 를 확인할 필요가 없다)
exec 9> "$WORK_DIR/run.lock"
if command -v flock > /dev/null 2>&1; then
    if ! flock -n 9; then
        echo "이미 실행 중입니다." | tee -a "$LOG_FILE"
        exit 1
    fi
else
    # 종료 코드 0: 잠금, 3: 다른 실행이 잠금 중, 그 밖: 잠금 오류
    "$PJT_HOME/.venv/bin/python3" -I -S -c '
import errno, fcntl, sys
try:
    fcntl.flock(9, fcntl.LOCK_EX | fcntl.LOCK_NB)
except OSError as e:
    if e.errno in (errno.EWOULDBLOCK, errno.EAGAIN):
        sys.exit(3)
    print(f"flock 오류: {e}", file=sys.stderr)
    sys.exit(2)
'
    lock_status=$?
    if [ "$lock_status" -eq 3 ]; then
        echo "이미 실행 중입니다." | tee -a "$LOG_FILE"
        exit 1
    elif [ "$lock_status" -ne 0 ]; then
        echo "잠금 파일($WORK_DIR/run.lock)을 잠그지 못해 실행하지 않습니다. (종료 코드 $lock_status)" | tee -a "$LOG_FILE"
        exit 1
    fi
fi

echo "Executing tweet_scrapper_history.py $*" | tee -a "$LOG_FILE"
"$PJT_HOME/.venv/bin/python3" "$PJT_HOME/src/services/tweet_scrapper_history.py" "$@" 2>&1 | tee -a "$LOG_FILE"
exit_code=${PIPESTATUS[0]}
echo "tweet_scrapper_history.py finished. (exit code: $exit_code)" | tee -a "$LOG_FILE"
exit $exit_code
