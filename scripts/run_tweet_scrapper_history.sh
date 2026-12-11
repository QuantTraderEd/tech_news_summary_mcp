#!/bin/bash
# 트위터 유저별 과거 일자 범위 수집 배치
# 사용: ./scripts/run_tweet_scrapper_history.sh (--usernames <a,b> | --user-list <1st|2nd|all>) --start-ymd <yyyymmdd> --end-ymd <yyyymmdd> [옵션...]
#   예) ./scripts/run_tweet_scrapper_history.sh --usernames kakashiii111 --start-ymd 20261201 --end-ymd 20261203             (미리보기)
#       nohup ./scripts/run_tweet_scrapper_history.sh --usernames kakashiii111 --start-ymd 20261101 --end-ymd 20261130 --execute > /dev/null 2>&1 &   (반영)
#       ./scripts/run_tweet_scrapper_history.sh --user-list 2nd --start-ymd 20261205 --end-ymd 20261207 --execute

PJT_HOME="$(cd "$(dirname "$0")/.." && pwd)"
cd "$PJT_HOME" || exit 1

WORK_DIR="$PJT_HOME/data/tweet_history"
mkdir -p "$WORK_DIR/logs"
LOG_FILE="$WORK_DIR/logs/$(date -u +%Y%m%d_%H%M%S).log"

# 같은 장비에서 겹쳐 실행되지 않게 한다
exec 9> "$WORK_DIR/run.lock"
if ! flock -n 9; then
    echo "이미 실행 중입니다." | tee -a "$LOG_FILE"
    exit 1
fi

echo "Executing tweet_scrapper_history.py $*" | tee -a "$LOG_FILE"
"$PJT_HOME/.venv/bin/python3" "$PJT_HOME/src/services/tweet_scrapper_history.py" "$@" 2>&1 | tee -a "$LOG_FILE"
exit_code=${PIPESTATUS[0]}
echo "tweet_scrapper_history.py finished. (exit code: $exit_code)" | tee -a "$LOG_FILE"
exit $exit_code
