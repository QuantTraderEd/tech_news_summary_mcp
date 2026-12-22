#!/bin/bash
# 트위터(X) 단건 URL 일회성 비로그인 수집·번역·요약 및 운영 GCS 반영 실행 스크립트 (수동 실행)
# 쿠키·로그인·브라우저 없이 FxTwitter 공개 API 로 수집하고, 일일 배치와 동일한 길이·언어 기준으로 번역·요약한 뒤
# 1차({user}_posts.json)·2차(summarized_posts_agg.json)를 로컬 및 운영 GCS 에 안전하게 반영합니다.
# 개발 계획서: doc/plans/DEV_PLAN_TWEET_URL_SUMMARIZER_20261222.md
#
# 사용:
#   ./scripts/run_tweet_url_summarizer.sh --dry-run "<URL>"           # 드라이 런 (기본 동작, 쓰기·FxTwitter·Gemini 0회)
#   ./scripts/run_tweet_url_summarizer.sh --local-only "<URL>"        # 로컬 수집·번역·요약 확인 (GCS 미접근)
#   ./scripts/run_tweet_url_summarizer.sh --execute "<URL>"           # 운영 GCS 1차·2차 안전 반영
#   ./scripts/run_tweet_url_summarizer.sh --urls-file <파일> --dry-run --format json
#
# 주요 옵션:
#   --dry-run (기본) | --local-only | --execute  : 실행 모드 (상호 배타)
#   --on-exists skip|replace                     : GCS 동일 글 존재 시 처리 (기본: skip)
#   --mode quality|daily                         : 요약 모드 (기본: quality=gemini-helium+교정·검사, daily=일일 배치 동일)
#   --allow-flagged                              : quality 모드 품질 경고 잔존 시에도 GCS 반영 허용 (기본: 차단)
#   --refetch                                    : raw/{post_id}.json 캐시 무시 후 재요청
#   --work-dir <폴더>                            : 로컬 작업 폴더 (기본: data/tweet_one_shot)
#   --format text|json                           : 표준 출력 형식 (기본: text, 로그는 stderr 로 분리)
#   --max-requests <N>                           : 최대 FxTwitter 요청 수 (기본: 20)
#   --delay-min / --delay-max / --timeout        : 요청 간 대기(기본 3~5초, 최소 3초) 및 타임아웃(기본 15초)
#   --quiet                                      : 진행 INFO 로그 생략 (경고·오류만 stderr 출력)

PJT_HOME="$(cd "$(dirname "$0")/.." && pwd)"
cd "$PJT_HOME" || exit 1

WORK_DIR="$PJT_HOME/data/tweet_one_shot"
mkdir -p "$WORK_DIR/logs"
LOG_FILE="$WORK_DIR/logs/$(date -u +%Y%m%d_%H%M%S)_url_summarizer.log"

# 같은 장비에서 겹쳐 실행되지 않게 한다 (요청 간격 및 로컬/GCS 충돌 방지)
exec 9> "$WORK_DIR/run.lock"
if ! flock -n 9; then
    echo "이미 실행 중입니다." | tee -a "$LOG_FILE" >&2
    exit 1
fi

# 래퍼 안내 및 진행 로그(stderr)는 로그 파일과 stderr 에만 남기고 stdout 은 그대로 보존한다 (--format json 파이핑 호환)
echo "Executing tweet_url_summarizer.py $*" | tee -a "$LOG_FILE" >&2
exec 3>&1
"$PJT_HOME/.venv/bin/python3" "$PJT_HOME/src/services/tweet_url_summarizer.py" "$@" 2>&1 1>&3 | tee -a "$LOG_FILE" >&2
exit_code=${PIPESTATUS[0]}
exec 3>&-
echo "tweet_url_summarizer.py finished. (exit code: $exit_code)" | tee -a "$LOG_FILE" >&2
exit $exit_code
