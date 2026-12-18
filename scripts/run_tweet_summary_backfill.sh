#!/bin/bash
# 과거 트윗 요약 보완 배치 (1회성, GCP VM 에서 실행)
# 사용: ./scripts/run_tweet_summary_backfill.sh <fix-korean|retry-errors|summarize|resummarize|patch|restore-source> [옵션...]
#   예) ./scripts/run_tweet_summary_backfill.sh fix-korean                                              (미리보기)
#       ./scripts/run_tweet_summary_backfill.sh fix-korean --start-ymd 20261008 --end-ymd 20261008 --execute
#       ./scripts/run_tweet_summary_backfill.sh retry-errors --execute
#       ./scripts/run_tweet_summary_backfill.sh summarize --end-ymd 20261214                              (미리보기)
#       nohup ./scripts/run_tweet_summary_backfill.sh summarize --end-ymd 20261214 --execute > /dev/null 2>&1 &
#       ./scripts/run_tweet_summary_backfill.sh resummarize --targets data/backfill_summary/fix18/targets18.txt     (미리보기)
#       ./scripts/run_tweet_summary_backfill.sh resummarize --targets data/backfill_summary/fix18/targets18.txt --execute
#       ./scripts/run_tweet_summary_backfill.sh patch --patches data/backfill_summary/fix18/patches37_final.json            (미리보기)
#       ./scripts/run_tweet_summary_backfill.sh patch --patches data/backfill_summary/fix18/patches37_final.json --execute
#       ./scripts/run_tweet_summary_backfill.sh restore-source --source-dir data/tweet_history_recollect_20261218 --start-ymd 20261201 --end-ymd 20261216   (미리보기)
#       ./scripts/run_tweet_summary_backfill.sh restore-source --source-dir data/tweet_history_recollect_20261218 --start-ymd 20261201 --end-ymd 20261216 --execute

PJT_HOME="$(cd "$(dirname "$0")/.." && pwd)"
cd "$PJT_HOME" || exit 1

WORK_DIR="$PJT_HOME/data/backfill_summary"
mkdir -p "$WORK_DIR/logs"
LOG_FILE="$WORK_DIR/logs/$(date -u +%Y%m%d_%H%M%S)_${1:-noargs}.log"

# 같은 VM 에서 겹쳐 실행되지 않게 한다
exec 9> "$WORK_DIR/run.lock"
if ! flock -n 9; then
    echo "이미 실행 중입니다." | tee -a "$LOG_FILE"
    exit 1
fi

echo "Executing tweet_summary_backfill.py $*" | tee -a "$LOG_FILE"
"$PJT_HOME/.venv/bin/python3" "$PJT_HOME/src/services/tweet_summary_backfill.py" "$@" 2>&1 | tee -a "$LOG_FILE"
exit_code=${PIPESTATUS[0]}
echo "tweet_summary_backfill.py finished. (exit code: $exit_code)" | tee -a "$LOG_FILE"
exit $exit_code
