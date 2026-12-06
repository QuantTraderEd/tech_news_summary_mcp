# 테크 뉴스 요약 MCP 서버

## 아키텍처 개요

- 클라이언트/트리거: 외부에서 HTTP 요청을 통해 Cloud Run 서비스의 FastAPI 엔드포인트를 호출합니다. (예: Postman, cURL, GCP Cloud Scheduler 등)
- GCP Cloud Run: Docker 이미지를 기반으로 FastAPI 애플리케이션을 호스팅합니다. 요청이 있을 때만 컨테이너가 실행되며, 트래픽에 따라 자동으로 확장됩니다.
- FastAPI 애플리케이션:
    - 데이터 수집 모듈:
      - 뉴스 웹사이트 크롤러: 지정된 테크 뉴스 웹사이트(ZDNet Korea, 디일렉, ETNEWS)에서 기사 제목, URL, 내용을 크롤링
      - Tweet 스크래퍼: Selenium(headless Chrome)으로 X(트위터)에 쿠키 로그인한 뒤 지정한 사용자들의 최신 게시글을 수집
    - 데이터 통합 및 정제 모듈: 수집된 뉴스 기사 및 트윗 데이터를 일관된 형식으로 통합하고, 불필요한 정보 제거, 중복 확인 등의 정제 작업을 수행합니다.
    - 요약 모듈: 크롤링된 기사 내용을 요약합니다. 이 기능은 Gemini API를 호출하여 AI 기반 번역 요약을 수행
    - 이메일 발송 모듈: 요약된 뉴스를 **SMTP(Simple Mail Transfer Protocol)** 를 통해 지정된 수신자에게 이메일로 발송

## 트위터 게시글 수집 (Selenium 스크래핑)
- **수집 대상**: `src/services/tweet_scrapper_post.py` 의 `TARGET_USERNAMES`, `TARGET_USERNAMES_2ND`
- **수집 항목**: 게시글마다 `url`, `id`, `created_at`, `text`, `image_urls` 를 `data/{username}_posts.json` 에 저장합니다.
  - `image_urls` 는 게시글에 첨부된 사진의 URL 목록입니다(`https://pbs.twimg.com/media/...`, 크기는 `name=large` 로 통일). 사진이 없으면 빈 목록(`[]`)이고, 인용한 게시글의 사진·동영상 썸네일·링크 카드 이미지는 넣지 않습니다.
  - 이 필드가 추가되기 전에 수집한 파일에는 `image_urls` 가 없으므로, 읽을 때는 `post.get('image_urls', [])` 를 씁니다.
  - 과거 일자는 1회성 보완 배치(아래)로 일자별 누적 파일(`summarized_posts_agg.json`)에만 `image_urls` 를 채웁니다. 보완 후에도 키가 없을 수 있으니 읽는 규칙은 같습니다.

## 과거 트윗 image_urls 보완 (1회성 배치)
GCS 일자별 누적 파일 `news_data/{yyyymmdd}/summarized_posts_agg.json` 에서 `image_urls` 키가 없는 게시글을 X 의 공개 임베드 응답으로 조회해 채웁니다. Cloud Run 이 아니라 별도 GCP 리눅스 VM 에서 실행합니다(Chrome·X 쿠키·`config.json` 불필요, VM 서비스 계정에 버킷 읽기·쓰기 권한 필요). 개발 계획서: `doc/DEV_PLAN_TWEET_IMAGE_URL_BACKFILL_20261206.md`

```bash
./scripts/run_tweet_image_url_backfill.sh inventory                                   # 대상 파악 (조회 없음, 완료 후 검증에도 사용)
./scripts/run_tweet_image_url_backfill.sh pilot                                       # 운영 배치가 저장한 값과 대조해 조회 방식 검증
./scripts/run_tweet_image_url_backfill.sh run --start-ymd 20251001 --end-ymd 20251003 # 미리보기 (GCS 에 쓰지 않음)
nohup ./scripts/run_tweet_image_url_backfill.sh run --execute > /dev/null 2>&1 &      # 반영 (오래된 일자부터)
```

- 전일자 누적 파일(`news_data/{전일자}/summarized_posts_agg.json`)에 같은 url 이 있는 게시글은 다시 조회하지 않고 전일자 항목의 `image_urls` 값을 복사합니다. 여러 일자에 이어 나오는 게시글은 처음 나온 일자에서 조회한 값이 다음 일자들로 이어 복사됩니다. 그래서 `run` 은 항상 오래된 일자부터 처리합니다.
- 전일자 항목에도 값이 없으면 그 게시글은 키 없이 남습니다. 전일자가 조회 오류였던 경우는 다시 실행하면 채워지고, 조회 불가(삭제·공개 범위 제한)였던 경우는 계속 키 없이 남습니다.
- 삭제·공개 범위 제한 등으로 조회되지 않는 게시글은 키 없이 남고, 사유는 `gs://gcs-private-pjt-data/news_data_backfill/image_urls/report/{yyyymmdd}.json` 에 남습니다.
- 덮어쓰기 전 원본은 `gs://gcs-private-pjt-data/news_data_backup/image_urls_backfill/{yyyymmdd}/` 에 한 번만 복사됩니다. 롤백은 이 사본을 원래 위치로 복사합니다. 값이 잘못돼 되돌릴 때는 그 값이 복사된 이후 일자(연속으로 겹친 마지막 일자까지)도 함께 복원합니다.
- 과거 일자를 `tweet_rerun` 하면 그 일자의 보완분 일부가 사라지므로, 재실행 뒤 `run --execute --start-ymd <일자> --end-ymd <일자>` 로 다시 채웁니다.
- 중단되면 같은 명령을 다시 실행하면 남은 것만 조회합니다. 로그는 VM 의 `data/backfill_image_urls/logs/` 에 남습니다.
- **번역/요약**: 수집한 게시글을 Gemini API로 번역·요약합니다.
  - 요약 전에 당일·전일 누적 파일(`summarized_posts_agg.json`)을 받아, URL과 원문이 같은 게시글은 기존 번역·요약을 재사용합니다(API 실패 문구가 든 항목만 다시 요약).
  - 사용자 한 명을 처리할 때마다 당일 누적 파일을 GCS에 저장하므로, 중간에 끊겨도 그때까지의 요약이 남고 다음 실행이 나머지만 요약합니다.
  - 전일 누적 파일에 있는 게시글에는 `summarized_posts.json`에서 `[중복]` 태그를 붙입니다.

## 배치 실행 (POST /execute-batch)
요청 본문: `{"batch_type": "<type>", "params": {...}}` — 배치는 응답 반환 후 백그라운드로 실행됩니다.

| batch_type | params | 내용 |
|---|---|---|
| `news` | - | 뉴스 수집(ZDNet/디일렉/ETNEWS) → GCS 업로드 → 요약 → 메일 발송 |
| `tweet` | - | `TARGET_USERNAMES` 게시글 수집 → 번역/요약 |
| `tweet_2nd` | - | `TARGET_USERNAMES_2ND` 게시글 수집 → 번역/요약 |
| `tweet_rerun` | `base_ymd` | `TARGET_USERNAMES`·`TARGET_USERNAMES_2ND` 중 해당 일자 GCS 에 posts.json 이 있는 사용자만 내려받아 번역/요약 재실행 (이미 요약된 게시글은 재사용하므로 남은 것만 요약) |
| `tweet_single_user` | `base_ymd`, `tweet_username` | 한 사용자의 게시글만 수집 |
| `tweet_daily_dup` | `base_ymd`, `mode`(`default`/`mix`) | 일자별 중복 정리 후 Tweet 요약 메일 발송 |

## GCP Cloud Run Service + Cloud Scheduler 활용
- Cloud Run Service (with Cloud Scheduler trigger):
    - 목적: HTTP 요청 처리.
    - 종료 조건: 요청 처리가 완료되고 일정 유휴 시간(Idle Timeout)이 지나면 인스턴스가 0으로 스케일 다운
    - 장점: 웹 서비스 및 배치 작업 겸용 가능. 기존 서비스 활용 가능.
    - 단점: 배치 작업의 명확한 종료 시점을 파악하기 어려울 수 있고, 긴 백그라운드 작업의 경우 인스턴스가 종료될 위험 있음.

## 프로젝트 구조

```
tech_news_summary_mcp/
├── Dockerfile
├── README.md
├── cloudbuild.yml                 # Google Cloud Build 설정 파일
├── data                           # json 파일데이터
├── proto_type                     # 프로토타입 개발용 소스코드
├── scripts
│   ├── generate_config.sh         # config.json 파일 생성 스크립트
│   ├── gunicorn_start.sh          # fastapi 서버 실행 스크립트
│   ├── run_all_batch.sh           # news 수집+요약+메일링 일괄 배치 스크립트
│   ├── run_all_tweet_batch.sh     # tweets 스크래핑+요약+메일링 배치 스크립트
│   ├── run_tweet_image_url_backfill.sh  # (1회성, GCP VM) 과거 트윗 image_urls 보완 배치 실행 스크립트
│   ├── send_summary.sh            # news 요약 메일 발송 스크립트
│   └── start_batch.sh             # news 수집+GCS 업로드+요약 배치 스크립트
├── src
│   ├── main.py                    # fastapi 서버 메인 코드
│   └── services
│       ├── gcs_download_json.py       # GCS -> 로컬 다운로드
│       ├── gcs_upload_json.py         # 로컬 -> GCS 업로드
│       ├── news_crawler_etnews.py     # ETNEWS 뉴스 크롤러
│       ├── news_crawler_thelec.py     # 디일렉 뉴스 크롤러
│       ├── news_crawler_zdnet.py      # ZDNet Korea 뉴스 크롤러
│       ├── news_summarizer.py         # 뉴스 요약 (Gemini)
│       ├── send_mail.py               # 뉴스 요약 메일 발송
│       ├── send_mail_tweet.py         # Tweet 요약 메일 발송
│       ├── tweet_daily_dup_check.py   # 일자별 Tweet 중복 체크/정리
│       ├── tweet_image_url_backfill.py # (1회성) 과거 트윗 누적 파일 image_urls 보완 (공개 임베드 응답)
│       ├── tweet_scrap_one_post.py    # (수동 실행용) URL 목록으로 개별 게시글 수집
│       ├── tweet_scrapper_post.py     # Tweet 스크래퍼 (Selenium)
│       └── tweet_summarizer.py        # Tweet 번역/요약 (Gemini)
├── tests                          # 단위테스트 
└── requirements.txt    
```

