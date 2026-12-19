#!/bin/bash
# X 글 원문을 로그인 없이 받아 로컬 파일로 저장 (수동 실행, FxTwitter 공개 API. 로그인·쿠키·GCS 쓰기 없음.
# by-url·by-profile 은 X 에 접속하지 않고, verify-screen 만 로그인하지 않은 브라우저로 X 글 화면을 표본으로 연다)
# 사용: ./scripts/run_tweet_source_fetch.sh by-url --urls-file <파일> --out-dir <폴더> [--execute] [옵션...]
#   예) ./scripts/run_tweet_source_fetch.sh by-url --urls-file data/tweet_source_fetch/urls_67.txt --out-dir data/tweet_source_fetch/out_67              (미리보기)
#       ./scripts/run_tweet_source_fetch.sh by-url --urls-file data/tweet_source_fetch/urls_67.txt --out-dir data/tweet_source_fetch/out_67 --execute
#         --urls-file: 한 줄에 글 URL 하나(https://x.com/<계정>/status/<id>, twitter.com 도 허용). 빈 줄과 # 주석 무시
#         --out-dir  : {yyyymmdd}/{user}_posts.json(restore-source 입력 형식), raw/{id}.json(응답 원본), reports/(실행 보고서)
#         그 밖의 옵션: --refetch, --max-requests(기본 100), --max-consecutive-not-found(기본 3),
#                       --delay-min/--delay-max(기본 3~5초, 최소 3초), --timeout(기본 15초)
# 사용: ./scripts/run_tweet_source_fetch.sh by-profile --user <계정> --start-ymd <yyyymmdd> --end-ymd <yyyymmdd> --out-dir <폴더> [--execute] [옵션...]
#   예) ./scripts/run_tweet_source_fetch.sh by-profile --user semi_journal_jp --start-ymd 20261201 --end-ymd 20261217 --out-dir data/tweet_source_fetch/profile_semi_journal_jp_2026 --expect-lang ja              (미리보기)
#       ./scripts/run_tweet_source_fetch.sh by-profile --user semi_journal_jp --start-ymd 20261201 --end-ymd 20261217 --out-dir data/tweet_source_fetch/profile_semi_journal_jp_2026 --expect-lang ja --execute
#         계정 글 목록(FxTwitter /2/profile/<계정>/statuses)을 cursor 로 넘겨 기간(UTC, 양 끝 포함, 종료일은 UTC 어제까지)의
#         본인 글(답글·리포스트·다른 계정 글 제외)을 받는다. 다시 실행하면 저장한 쪽(profile/<계정>/pages/)은 요청하지 않고 이어 받는다
#         --user     : 파일·상태·쪽 폴더 이름에 이 표기를 그대로 쓰므로 같은 계정은 늘 같은 대소문자 표기로 준다
#         --out-dir  : {yyyymmdd}/{user}_posts.json, state/{user}.json(다 받은 날만), profile/{user}/(쪽 원본·meta), reports/. 과거 일자 수집기 작업 폴더 data/tweet_history 와 그 안쪽은 쓸 수 없다
#         그 밖의 옵션: --include-replies(출력 폴더마다 고정), --expect-lang, --restart(쪽을 archived/ 로 옮기고 1쪽부터, --execute 와 함께만),
#                       --max-requests(기본 100), --delay-min/--delay-max(기본 3~5초, 최소 3초), --timeout(기본 15초)
# 사용: ./scripts/run_tweet_source_fetch.sh verify-screen --urls-file <파일> --source-dir <by-url·by-profile 출력 폴더> [--execute] [옵션...]
#   예) ./scripts/run_tweet_source_fetch.sh verify-screen --urls-file data/tweet_source_fetch/screen_samples_2026.txt --source-dir data/tweet_source_fetch/profile_semi_journal_jp_2026              (미리보기)
#       ./scripts/run_tweet_source_fetch.sh verify-screen --urls-file data/tweet_source_fetch/screen_samples_2026.txt --source-dir data/tweet_source_fetch/profile_semi_journal_jp_2026 --execute
#         표본 URL 을 쿠키 없는 새 임시 프로필의 headless Chrome 으로 X 글 화면에서 열어 저장 본문·사진과 대조한다 (수집 경로가 아니라 표본 대조 전용)
#         --urls-file : by-url 과 같은 형식, 10건 이하 (넘으면 인자 오류)
#         --source-dir: 저장 본문을 찾을 폴더. 보고서는 그 안의 reports/{UTC 시각}_verify-screen.json (본문은 넣지 않음)
#         그 밖의 옵션: --lang(기본 en-US), --delay-min/--delay-max(기본 20~30초, 최소 20초), --save-html(screens/{글 id}.html 로 저장)
#         일일 배치 시간대(KST 00:40·07:40·11:40·13:40·18:00·19:40·21:40 의 5분 전 ~ 20분 뒤)에는 화면을 열지 않고 멈춘다 (끄는 옵션 없음)
#         로그인 화면·캡차·빈 화면이 나오면 즉시 멈추고 다시 시도하지 않는다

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
