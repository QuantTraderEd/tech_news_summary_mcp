#!/bin/bash
# X 글 원문을 로그인 없이 받아 로컬 파일로 저장 (수동 실행, FxTwitter 공개 API. X 접속·로그인·GCS 쓰기 없음)
# 사용: ./scripts/run_tweet_source_fetch.sh by-url --urls-file <파일> --out-dir <폴더> [--execute] [옵션...]
#   예) ./scripts/run_tweet_source_fetch.sh by-url --urls-file data/tweet_source_fetch/urls_67.txt --out-dir data/tweet_source_fetch/out_67              (미리보기)
#       ./scripts/run_tweet_source_fetch.sh by-url --urls-file data/tweet_source_fetch/urls_67.txt --out-dir data/tweet_source_fetch/out_67 --execute
#         --urls-file: 한 줄에 글 URL 하나(https://x.com/<계정>/status/<id>, twitter.com 도 허용). 빈 줄과 # 주석 무시
#         --out-dir  : {yyyymmdd}/{user}_posts.json(restore-source 입력 형식), raw/{id}.json(응답 원본), reports/(실행 보고서)
#         그 밖의 옵션: --refetch, --max-requests(기본 100), --max-consecutive-not-found(기본 3),
#                       --delay-min/--delay-max(기본 3~5초, 최소 3초), --timeout(기본 15초)

PJT_HOME="$(cd "$(dirname "$0")/.." && pwd)"
cd "$PJT_HOME" || exit 1

WORK_DIR="$PJT_HOME/data/tweet_source_fetch"
mkdir -p "$WORK_DIR/logs"
LOG_FILE="$WORK_DIR/logs/$(date -u +%Y%m%d_%H%M%S)_${1:-noargs}.log"

# 같은 장비에서 겹쳐 실행되지 않게 한다 (요청 간격을 지키기 위해)
exec 9> "$WORK_DIR/run.lock"
if ! flock -n 9; then
    echo "이미 실행 중입니다." | tee -a "$LOG_FILE"
    exit 1
fi

echo "Executing tweet_source_fetch.py $*" | tee -a "$LOG_FILE"
"$PJT_HOME/.venv/bin/python3" "$PJT_HOME/src/services/tweet_source_fetch.py" "$@" 2>&1 | tee -a "$LOG_FILE"
exit_code=${PIPESTATUS[0]}
echo "tweet_source_fetch.py finished. (exit code: $exit_code)" | tee -a "$LOG_FILE"
exit $exit_code
