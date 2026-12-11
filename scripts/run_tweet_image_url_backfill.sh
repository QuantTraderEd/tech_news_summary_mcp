#!/bin/bash
# 과거 트윗 수집 내역 image_urls 보완 배치 (1회성, GCP VM 에서 실행)
# 사용: ./scripts/run_tweet_image_url_backfill.sh <inventory|pilot|run> [옵션...]
#   예) ./scripts/run_tweet_image_url_backfill.sh inventory
#       ./scripts/run_tweet_image_url_backfill.sh pilot
#       ./scripts/run_tweet_image_url_backfill.sh run --start-ymd 20251001 --end-ymd 20251003          (미리보기)
#       nohup ./scripts/run_tweet_image_url_backfill.sh run --execute > /dev/null 2>&1 &               (반영)

PJT_HOME="$(cd "$(dirname "$0")/.." && pwd)"
cd "$PJT_HOME" || exit 1

WORK_DIR="$PJT_HOME/data/backfill_image_urls"
mkdir -p "$WORK_DIR/logs"
LOG_FILE="$WORK_DIR/logs/$(date -u +%Y%m%d_%H%M%S)_${1:-noargs}.log"

# 같은 VM 에서 겹쳐 실행되지 않게 한다
exec 9> "$WORK_DIR/run.lock"
if ! flock -n 9; then
    echo "이미 실행 중입니다." | tee -a "$LOG_FILE"
    exit 1
fi

echo "Executing tweet_image_url_backfill.py $*" | tee -a "$LOG_FILE"
"$PJT_HOME/.venv/bin/python3" "$PJT_HOME/src/services/tweet_image_url_backfill.py" "$@" 2>&1 | tee -a "$LOG_FILE"
exit_code=${PIPESTATUS[0]}
echo "tweet_image_url_backfill.py finished. (exit code: $exit_code)" | tee -a "$LOG_FILE"
exit $exit_code
