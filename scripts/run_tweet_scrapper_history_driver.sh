#!/bin/bash
# 트위터 과거 수집 드라이버: run_tweet_scrapper_history.sh 를 일일 배치 시간대를 피해 반복 실행
# 사용: ./scripts/run_tweet_scrapper_history_driver.sh <드라이버 로그> -- <run_tweet_scrapper_history.sh 인자...>
#   예) nohup ./scripts/run_tweet_scrapper_history_driver.sh data/tweet_history/logs/driver.log -- \
#         --usernames news2082680 --start-ymd 20260101 --end-ymd 20260630 --delay-min 10 --delay-max 20 > /dev/null 2>&1 &
# - KST 수집 가능 시간대 안에서만 실행 (--max-minutes = 남은 분 - 2, 남은 시간 < 6분이면 다음 시간대 대기)
#   (일일 배치 00:40, 07:40, 11:40, 13:40, 19:40, 21:40 KST 를 피함. --max-minutes 는 드라이버가 붙이므로 인자로 주지 않는다)
# - 연속 실패(consecutive_failures)로 멈추면 180초 쉬고 재실행 (최대 20번), 그 밖의 사유로 중단되면 종료 코드 1
# - 요약에 incomplete 0, error 0, 미수집 0 이면 종료 코드 0. error·incomplete 만 남으면 최대 3번 더 재실행
DLOG="$1"; shift; [ "$1" = "--" ] && shift
PJT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$PJT" || exit 1
log() { echo "$(TZ=Asia/Seoul date '+%F %T KST') $*" | tee -a "$DLOG"; }

# 시간대 (KST, 분 단위 시작~끝). 22:00~00:35 는 22:00~24:00 + 00:00~00:35
WINDOWS="0-35 60-455 480-695 720-815 840-1175 1200-1295 1320-1440"

remaining_minutes() {  # 지금이 시간대 안이면 남은 분, 아니면 -1
    local now=$(( 10#$(TZ=Asia/Seoul date +%H) * 60 + 10#$(TZ=Asia/Seoul date +%M) ))
    local w s e
    for w in $WINDOWS; do
        s=${w%-*}; e=${w#*-}
        if [ "$now" -ge "$s" ] && [ "$now" -lt "$e" ]; then
            local rem=$(( e - now ))
            [ "$e" -eq 1440 ] && rem=$(( rem + 35 ))   # 22:00~00:35 연속 구간
            echo "$rem"; return
        fi
    done
    echo -1
}

restarts=0; error_retries=0
while true; do
    rem=$(remaining_minutes)
    if [ "$rem" -lt 6 ]; then
        log "수집 가능 시간대가 아님(남은 ${rem}분). 60초 대기"
        sleep 60; continue
    fi
    maxm=$(( rem - 2 ))
    log "실행 (--max-minutes $maxm, 재시작 $restarts, error 재시도 $error_retries)"
    out=$("$PJT/scripts/run_tweet_scrapper_history.sh" "$@" --max-minutes "$maxm" 2>&1 | tail -3)
    code=$?
    summary=$(echo "$out" | grep "수집 결과 (")
    log "요약: $summary"
    if echo "$summary" | grep -q "incomplete 0, error 0, .*미수집 0\]"; then
        log "완료"; exit 0
    fi
    if echo "$summary" | grep -q "consecutive_failures"; then
        restarts=$((restarts + 1))
        if [ "$restarts" -gt 20 ]; then log "재시작 20번 초과로 중단"; exit 1; fi
        log "연속 실패로 멈춤. 180초 후 재실행"; sleep 180; continue
    fi
    if echo "$summary" | grep -q "중단 사유"; then
        if echo "$summary" | grep -q "max_minutes\|time_limit\|시간"; then
            log "시간 한도로 멈춤. 다음 시간대에 이어서"; sleep 60; continue
        fi
        log "그 밖의 사유로 중단: $out"; exit 1
    fi
    if [ -z "$summary" ]; then
        log "요약 줄 없음. 출력: $out"; exit 1
    fi
    if echo "$summary" | grep -q "미수집 0\]"; then
        error_retries=$((error_retries + 1))
        if [ "$error_retries" -gt 3 ]; then log "error/incomplete 가 남은 채 재시도 3번 초과로 종료"; exit 1; fi
        log "error/incomplete 가 남아 다시 실행"; sleep 60; continue
    fi
    log "미수집이 남음(시간 한도 등). 이어서 실행"; sleep 60
done
