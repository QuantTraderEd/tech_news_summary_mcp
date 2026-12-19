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
#       ./scripts/run_tweet_summary_backfill.sh restore-source --source-dir data/tweet_history_recollect_20261218 --reviewed-file data/backfill_summary/restore/reviewed.json   (미리보기)
#         --reviewed-file: 사람이 검토한 값(JSON 배열, 항목은 {"url", "translated_text", ["title"], ["summary"]})을 그 url 의 대상 글에 Gemini 대신 씀.
#                          같은 품질 검사·반영 전 검사를 그대로 거치고 걸리면 실패로 남김(다시 시도하지 않음, text 도 그대로).
#                          이미 원문인 글에는 쓰지 않음. 번역만 글은 translated_text 만 쓰고 title·summary 는 적용하지 않음.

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
