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
- **자동 번역 게시글의 원문**: 로그인한 화면은 외국어 게시글을 X 의 자동 번역문으로 보여 주므로, 사용자가 직접 확인해 지정한 일본어 계정(`SHOW_ORIGINAL_USERNAMES`: `semi_journal_jp`, `mems6934`)의 게시글은 "Show original" 버튼을 눌러 원문으로 바꾼 뒤 `text` 를 읽습니다(긴 글을 새 탭에서 읽을 때도 같음). 버튼을 눌러도 번역 상태가 남으면 그 글은 저장하지 않고 `[원문 보기 실패]` ERROR 로그를 남깁니다(다음 스크롤·다음 실행에서 다시 읽음). 저장할 본문을 읽은 화면(긴 글은 새 탭의 상세 화면)에서 "Show original"·"Show translation" 버튼을 하나도 찾지 못하면 그 글은 그대로 저장하되, 화면 언어나 버튼 문구가 바뀌어 번역문이 저장됐을 수 있으므로 게시글 url 과 본문 `lang` 값이 든 `[번역 버튼 없음]` WARNING 로그를 글마다 한 번 남깁니다. 다른 계정은 화면에 보이는 본문을 그대로 저장합니다. 과거 일자 범위 수집(아래)에도 같이 적용됩니다.
- **번역/요약**: 수집한 게시글을 Gemini API로 번역·요약합니다.
  - 원문이 한국어인 게시글(한글 비율 30% 이상)은 번역하지 않고 `translated_text` 를 빈 문자열로 둡니다. 읽을 때는 값이 비어 있으면 `text` 를 씁니다.
  - 요약 전에 당일·전일 누적 파일(`summarized_posts_agg.json`)을 받아, URL과 원문이 같은 게시글은 기존 번역·요약을 재사용합니다(API 실패 문구가 든 항목만 다시 요약).
  - 사용자 한 명을 처리할 때마다 당일 누적 파일을 GCS에 저장하므로, 중간에 끊겨도 그때까지의 요약이 남고 다음 실행이 나머지만 요약합니다.
  - 전일 누적 파일에 있는 게시글에는 `summarized_posts.json`에서 `[중복]` 태그를 붙입니다.

## 과거 트윗 image_urls 보완 (1회성 배치)
GCS 일자별 누적 파일 `news_data/{yyyymmdd}/summarized_posts_agg.json` 에서 `image_urls` 키가 없는 게시글을 X 의 공개 임베드 응답으로 조회해 채웁니다. Cloud Run 이 아니라 별도 GCP 리눅스 VM 에서 실행합니다(Chrome·X 쿠키·`config.json` 불필요, VM 서비스 계정에 버킷 읽기·쓰기 권한 필요). 개발 계획서: `doc/plans/DEV_PLAN_TWEET_IMAGE_URL_BACKFILL_20261206.md`

```bash
./scripts/run_tweet_image_url_backfill.sh inventory                                   # 대상 파악 (조회 없음, 완료 후 검증에도 사용)
./scripts/run_tweet_image_url_backfill.sh pilot                                       # 운영 배치가 저장한 값과 대조해 조회 방식 검증
./scripts/run_tweet_image_url_backfill.sh run --start-ymd 20251001 --end-ymd 20251003 # 미리보기 (GCS 에 쓰지 않음)
nohup ./scripts/run_tweet_image_url_backfill.sh run --execute > /dev/null 2>&1 &      # 반영 (오래된 일자부터)
```

| 명령 | 옵션 | 내용 |
|---|---|---|
| `inventory` | `--start-ymd`, `--end-ymd` | 일자별로 키 있음·키 없음·조회 대상 수를 집계합니다. X 는 조회하지 않습니다. |
| `pilot` | `--sample-size`(기본 300), `--delay-min`, `--delay-max` | 일일 수집이 이미 `image_urls` 를 넣어 저장한 게시글을 조회해 저장된 값과 비교합니다. 누적 파일은 바꾸지 않습니다. |
| `run` | `--start-ymd`, `--end-ymd`, `--execute`, `--max-posts`, `--max-minutes`, `--delay-min`(기본 0.8초), `--delay-max`(기본 1.5초) | 오래된 일자부터 조회·복사합니다. `--execute` 가 없으면 미리보기라 GCS 에 쓰지 않습니다. |

- **대상 일자**: 일자 범위(`--start-ymd`, `--end-ymd`, 양 끝 포함)를 주지 않으면 전체 일자를 처리합니다. UTC 기준 오늘·어제는 일일 배치가 쓰는 중일 수 있어 항상 제외합니다. 이미 `image_urls` 키가 있는 게시글은 건드리지 않습니다.
- **전일자 중복**: 전일자 누적 파일(`news_data/{전일자}/summarized_posts_agg.json`)에 같은 url 이 있는 게시글은 다시 조회하지 않고 전일자 항목의 `image_urls` 값을 복사합니다. 여러 일자에 이어 나오는 게시글은 처음 나온 일자에서 조회한 값이 다음 일자들로 이어 복사됩니다. 그래서 `run` 은 항상 오래된 일자부터 처리합니다.
  - 전일자 항목에도 값이 없으면 그 게시글은 키 없이 남습니다. 전일자가 조회 오류였던 경우는 다시 실행하면 채워지고, 조회 불가(삭제·공개 범위 제한)였던 경우는 계속 키 없이 남습니다.
- **채우는 값**: 게시글에 첨부된 사진의 URL 목록을 일일 수집과 같은 형식으로 넣습니다(사진이 없으면 `[]`). 인용한 게시글의 사진과 동영상·GIF 는 넣지 않습니다. 키는 `text` 바로 뒤에 들어갑니다.
- **조회 불가**: 삭제·공개 범위 제한(구독자 전용 포함) 등으로 조회되지 않는 게시글은 키 없이 남고, 사유는 `gs://gcs-private-pjt-data/news_data_backfill/image_urls/report/{yyyymmdd}.json` 에 남습니다. 한 번 조회 불가로 기록된 게시글은 다음 실행부터 조회하지 않습니다.
- **조회 오류**: 빈 응답, 알 수 없는 응답 형식, 네트워크 오류 등으로 결과를 믿을 수 없는 게시글도 키 없이 남고 같은 보고서에 기록됩니다. 오류였던 게시글은 다음 실행 때 다시 조회합니다.
  - 리포스트(본문이 `RT @` 로 시작하는 게시글)는 임베드 응답이 원본 게시글을 돌려주어 ID 불일치 오류가 됩니다. 다시 실행해도 채워지지 않습니다.
- **백업과 롤백**: 덮어쓰기 전 원본은 `gs://gcs-private-pjt-data/news_data_backup/image_urls_backfill/{yyyymmdd}/` 에 한 번만 복사됩니다. 롤백은 이 사본을 원래 위치로 복사합니다. 값이 잘못돼 되돌릴 때는 그 값이 복사된 이후 일자(연속으로 겹친 마지막 일자까지)도 함께 복원합니다.
- **반영 전 검사**: 반영 직전에 `image_urls` 추가 외에 달라진 것이 없는지 검사하고, 다르면 그 일자는 올리지 않습니다. 읽은 뒤 누적 파일이 바뀌었으면(일일 배치·`tweet_rerun` 과 겹친 경우) 그 일자를 건너뛰며, 다시 실행하면 처리됩니다.
- **재시도와 중단**: 429·5xx·네트워크 오류는 게시글마다 3회까지 시도합니다. 조회 오류가 10건 연속되면 차단이나 응답 형식 변경으로 보고 중단합니다. `--max-posts`(조회 건수)·`--max-minutes`(분) 한도나 종료 신호에 걸리면 처리 중이던 일자의 조회분까지 반영하고 끝냅니다.
- **다시 실행**: 중단되면 같은 명령을 다시 실행하면 남은 것만 조회합니다. 실행 스크립트는 같은 VM 에서 겹쳐 실행되지 않게 막습니다.
- **`tweet_rerun` 과의 관계**: 과거 일자를 `tweet_rerun` 하면 그 일자의 보완분 일부가 사라지므로, 재실행 뒤 `run --execute --start-ymd <일자> --end-ymd <일자>` 로 다시 채웁니다.
- **산출물**: 로그(`logs/`), 미리보기 결과(`preview/{yyyymmdd}.json`), inventory·pilot 결과는 VM 의 `data/backfill_image_urls/` 에 남습니다. inventory·pilot 결과는 `gs://gcs-private-pjt-data/news_data_backfill/image_urls/` 에도 저장됩니다.
- **테스트**: `.venv/bin/python -m pytest tests/test_tweet_image_url_backfill.py -q` (X 와 GCS 를 실제로 호출하지 않습니다). 조회 방식을 처음 시험한 프로토타입은 `proto_type/tweet_image_url_embed.py` 입니다.

## 과거 트윗 요약 보완 (1회성 배치)
GCS 일자별 누적 파일 `news_data/{yyyymmdd}/summarized_posts_agg.json` 을 일일 배치의 요약 규칙에 맞게 고칩니다. 요약은 일일 배치와 같은 `tweet_summarizer.process_posts()` 로 합니다. Cloud Run 이 아니라 GCP 리눅스 VM 에서 실행합니다(`config.json` 의 Gemini API 키 필요, VM 서비스 계정에 버킷 읽기·쓰기 권한 필요). 개발 계획서: `doc/plans/DEV_PLAN_TWEET_SUMMARY_BACKFILL_20261216.md`

```bash
./scripts/run_tweet_summary_backfill.sh fix-korean                                       # 미리보기 (GCS 에 쓰지 않음)
./scripts/run_tweet_summary_backfill.sh fix-korean --execute                             # 반영
./scripts/run_tweet_summary_backfill.sh retry-errors --start-ymd 20260604 --end-ymd 20260604 --execute
nohup ./scripts/run_tweet_summary_backfill.sh summarize --end-ymd 20261214 --execute > /dev/null 2>&1 &
./scripts/run_tweet_summary_backfill.sh resummarize --targets data/backfill_summary/fix18/targets18.txt   # 미리보기
./scripts/run_tweet_summary_backfill.sh patch --patches data/backfill_summary/fix18/patches37_final.json       # 미리보기
./scripts/run_tweet_summary_backfill.sh restore-source --source-dir data/tweet_history_recollect_20261218 --start-ymd 20261201 --end-ymd 20261216   # 미리보기
./scripts/run_tweet_summary_backfill.sh restore-source --source-dir data/tweet_history_recollect_20261218 --reviewed-file data/backfill_summary/restore/reviewed.json   # 검토 값 미리보기
```

| 명령 | 옵션 | 내용 |
|---|---|---|
| `fix-korean` | `--start-ymd`, `--end-ymd`, `--execute` | 원문이 15자 이상인 한국어 게시글(`is_korean_text()`)의 `translated_text` 를 `""` 로 바꿉니다. 키가 없으면 만들지 않습니다. Gemini 를 호출하지 않습니다. |
| `retry-errors` | `--start-ymd`, `--end-ymd`, `--execute` | `translated_text`·`title`·`summary` 중 값이 `Error during API call.` 인 것만 다시 요약해 그 자리에서 채웁니다. 다른 값과 항목 순서는 그대로입니다. |
| `summarize` | `--start-ymd`, `--end-ymd`, `--execute`, `--usernames`(기본 `kakashiii111,mems6934,news2082680`) | `news_data/{yyyymmdd}/{user}_posts.json` 에 있고 같은 일자 누적 파일에 url 이 없는 게시글을 요약해 누적 파일 끝에 추가합니다. 일자 안에서는 계정 순서, 파일 안 순서대로 추가합니다. |
| `resummarize` | `--targets <파일>`(필수), `--execute` | 대상 파일(한 줄에 `yyyymmdd url`, 빈 줄과 `#` 주석 무시, 같은 줄은 한 번만)로 지정한 게시글만 저장된 값을 재사용하지 않고 다시 요약해 그 자리의 `translated_text`·`title`·`summary` 를 바꿉니다. 일자는 파일에서 정해지므로 일자 범위·계정 옵션은 받지 않습니다. |
| `patch` | `--patches <파일>`(필수), `--execute` | 사람이 검토한 수정 목록(UTF-8 JSON 배열, 항목은 `{"ymd", "url", "field", "old", "new"}`)대로 지정한 글의 `translated_text`·`title`·`summary` 중 지정한 필드에서 `old` 부분만 `new` 로 바꿉니다. 다시 요약하지 않으므로 나머지 문장은 그대로이고 Gemini 를 호출하지 않습니다. 일자 범위·계정 옵션은 받지 않습니다. |
| `restore-source` | `--source-dir <폴더>`(필수), `--start-ymd`, `--end-ymd`, `--usernames`(기본: 입력 폴더의 계정 전부), `--reviewed-file <파일>`, `--execute` | 재수집 결과 폴더(`{yyyymmdd}/{user}_posts.json`, 과거 일자 수집기의 `--no-gcs` 결과)의 원문으로 GCS 에 저장된 글의 `text` 를 바꾸고 원문에서 다시 요약합니다. X 자동 번역문(영어)이 원문으로 저장된 일본어 계정 글을 복구하는 데 씁니다(2026-12-18). 일자 범위는 GCS 일자 폴더 기준입니다. `--reviewed-file` 을 주면 그 파일에 url 이 있는 대상 글은 Gemini 대신 사람이 검토한 값을 씁니다. |

- **실행 순서**: `fix-korean` → `retry-errors` → `summarize`. `retry-errors` 는 한국어 정리가 필요한 항목을 건너뛰므로 `fix-korean` 을 먼저 합니다. 각 `--execute` 전에 미리보기로 대상 수를 확인합니다.
- **미리보기**: `--execute` 가 없으면 대상만 세고 GCS 에 쓰지 않습니다. `summarize` 미리보기는 Gemini 를 부르지 않고 예상 호출 수를 셉니다.
- **대상 일자**: 일자 범위(양 끝 포함)를 주지 않으면 전체 일자를 처리합니다. UTC 기준 오늘·어제는 일일 배치가 쓰는 중일 수 있어 항상 제외합니다.
- **실패한 결과는 쓰지 않음**: 세 필드 중 하나라도 실패한 게시글은 추가하거나 바꾸지 않습니다. 누적 파일에 없거나 실패 문구가 남아 있는 것 자체가 "아직 안 함"이므로, 같은 명령을 다시 실행하면 남은 것만 처리합니다.
- **중단**: 요약에 실패했을 때 Gemini 쿨다운이 걸려 있거나, 20건 연속 실패하거나, 종료 신호를 받으면 처리 중인 일자에서 완성한 게시글까지 반영하고 멈춥니다. 같은 게시글들에서 계속 멈추면 `--start-ymd` 를 멈춘 일자로 옮겨 이어갑니다.
- **반영 전 검사**: 명령마다 정해진 변경(한국어 항목의 `translated_text` 비우기 / 실패 값 채우기 / 끝에 추가 / 지정한 항목의 세 필드 바꾸기 / 지정한 필드에 수정 목록 적용)만 있는지 검사하고, 아니면 그 일자는 올리지 않습니다. 읽은 뒤 누적 파일이 바뀌었으면(일일 배치·`tweet_rerun` 과 겹친 경우) 그 일자를 건너뛰며, 다시 실행하면 처리됩니다.
- **`resummarize` 주의점**: 요약 필드 중 하나라도 한국어가 아닌 것으로 보이면(링크·`@`·`#`·`$티커`를 뺀 글자 중 가나·한자가 한글보다 많거나, 한글 없이 글자가 있음) 그 글을 처음 포함 3회까지 다시 요약하고, 그래도 한국어가 아니면 쓰지 않고 기존 값을 둡니다. 고유명사만으로 된 결과처럼 한글이 없는 정상 결과도 실패로 남으니 실행 보고서의 `rejected` 값을 보고 판단합니다. 값 전체는 한국어여도 단어 일부가 다른 문자로 깨진 결과(`도쿄일렉ตร론`, `블룸버グ`, `전자显미경`, `네ocloud들은` 처럼 한글 바로 뒤에 붙은 가나·한자·로마자 소문자, 원문에 없는 문자 체계나 괄호·따옴표 밖의 한자어)도 원문과 대조해 같은 방식으로 다시 시도하고, 끝내 섞이면 사유 `mixed_script` 로 남기며 걸린 글자는 로그와 실행 보고서의 `mixed_script` 에 남습니다. 누적 파일에 없거나 같은 url 이 둘 이상인 대상, 처리 제외 일자(UTC 오늘·어제), 한국어 원문, 15자 미만 글, 요약 실패는 실패로 남기고(종료 코드 1) 같은 일자의 나머지 대상은 반영합니다. 실행 보고서에는 바꾼 글의 이전 값과 새 값(`changed` 의 `old`·`new`)이 남고, 요약을 시도했지만 쓰지 않은 글은 이전 값(`failed` 의 `old`)이, 그중 결과가 있던 글은 그 결과(`rejected`)도 남습니다. 같은 파일로 다시 실행하면 이미 고친 글까지 모두 다시 요약해 값을 바꿉니다. 실패한 글만 다시 하거나 중단된 뒤 이어서 할 때는 실행 보고서의 `failed`·`pending` 에 있는 글만 남긴 대상 파일을 쓰세요.
- **`patch` 주의점**:
  - 수정 목록: 다섯 키는 모두 문자열이고 `new` 만 빈 문자열(문구 지우기)을 허용합니다. 그 밖의 키(`source`, `note`, `confidence` 등)는 무시합니다. `field` 는 `translated_text`·`title`·`summary` 중 하나, `url` 은 `http(s)://` 로 시작해야 합니다. 형식 오류, 잘못된 일자, 빈 목록, `old` 와 `new` 가 같은 항목, 완전히 같은 항목의 중복은 GCS 에 접속하기 전에 인자 오류(종료 코드 2)로 거부합니다.
  - 적용 규칙: `old` 는 지금 값의 그 필드에 정확히 한 번 나와야 합니다(겹쳐 나오는 것도 셉니다). 같은 필드의 수정이 여러 개면 모두 원래 값에서 위치를 찾으므로 앞 수정의 결과에 뒤 수정이 걸리지 않고, 바꿀 구간이 겹치면 거부합니다. 한 글의 수정은 전부 적용하거나 전부 적용하지 않습니다. 하나라도 맞지 않으면 그 글은 그대로 두고 실패로 남기며, 같은 일자의 다른 글은 반영합니다.
  - 결과 검사: 바꾼 필드만 `resummarize` 와 같은 기준(빈 값·실패 문구, 한국어가 아님, 다른 문자가 섞임)으로 검사하고 걸리면 쓰지 않습니다. 같은 필드에 다른 깨진 곳이 남아 있어도 걸리므로, 한 필드의 깨진 곳은 모두 수정 목록에 넣습니다.
  - 다시 실행: 모든 수정에서 `old` 가 없고 `new` 가 있는 글은 "이미 적용됨"(`already_applied`)으로 남기고 실패로 치지 않습니다. 이미 적용됐는지 판단할 수 없는 다음 경우는 실패로 남깁니다.
    - 지우는 수정(`new` 가 `""`)에서 `old` 가 없음: 지운 뒤에는 흔적이 없습니다 (`old_not_found`)
    - `new` 안에 `old` 가 들어 있는 수정(`장비` → `극저온 장비`)에서 값에 `new` 가 이미 있음: 다시 바꾸면 두 번 바뀝니다 (`ambiguous_applied`)
    - 한 글의 수정 중 일부만 이미 적용된 것처럼 보임: 수정 목록을 만든 뒤 값이 바뀐 것입니다 (이미 적용된 것처럼 보이는 수정을 `old_not_found` 로)
  - 실패 사유: `excluded_date`(UTC 오늘·어제), `no_agg_file`, `bad_agg_file`, `not_found`, `duplicate_url`, `no_field`(필드가 없거나 문자열이 아님), `old_not_found`, `old_multiple`, `overlap`, `ambiguous_applied`, `check_failed`. 글 단위 실패에는 수정마다의 판정(`patches[].result`)과 이전 값(`old`)이, `check_failed` 에는 적용했지만 쓰지 않은 값(`rejected`)과 걸린 곳(`detail`)이 남습니다.
  - 미리보기: 글마다 필드와 수정 전후를 앞뒤 20자 문맥과 함께 로그에 보여 주고(바꾸는 부분은 `⟦ ⟧`, 줄바꿈은 `\n`), 실패할 글과 사유도 보여 줍니다. 실행 보고서의 `planned` 에 바꿀 글의 이전 값·새 값이 남습니다. 실패할 글이 있으면 종료 코드 1 입니다.
  - 실행 보고서에는 바꾼 글의 이전 값과 새 값(`changed` 의 `old`·`new`, 바꾼 필드는 `fields`)이 남습니다.
- **`restore-source` 주의점**:
  - 대상 찾기: 입력 폴더의 8자리 일자 폴더만 읽고(`state/`, `logs/` 같은 폴더는 무시) url → 원문 표를 만듭니다. 같은 url 이 원문이 다르게 둘 이상 있으면 그 글은 바꾸지 않습니다(`source_conflict`). 형식이 잘못된 파일이 있으면(쓰는 중인 파일일 수 있음) GCS 에 접속하기 전에 인자 오류(종료 코드 2)로 멈춥니다. 일일 배치는 배치를 돌린 일자 폴더에 저장하므로 GCS 의 일자는 작성일과 어긋나거나 같은 글이 이틀 치 폴더에 있을 수 있어, 범위 안의 모든 일자 폴더에서 url 로 찾고 글이 든 모든 폴더에서 바꿉니다.
  - 분류: 저장된 `text` 가 원문과 같으면 건너뛰고(`already_source`), 공백류(공백·줄바꿈·폭 없는 공백)만 다르면 바꾸지 않고 셉니다(`whitespace_only`). 원문이 비었거나 15자 미만(`nothing_to_summarize`), 가나가 한 글자도 없음(`no_kana`, 재수집이 번역문을 읽었을 가능성), 한국어 원문(`korean_post`), 파일 안에서 url 이 겹침(`duplicate_url`)이면 바꾸지 않고 실행 보고서의 `skipped` 에 사유를 남깁니다. `skipped` 는 종료 코드에 반영하지 않습니다.
  - 다시 요약(누적 파일): 저장된 요약 필드를 뺀 원문으로 일일 배치와 같은 `process_posts()` 를 부릅니다. 결과에 `title`·`summary` 가 있으면(원문이 제목·요약 대상) `translated_text`·`title`·`summary` 를 모두 바꾸고, 없으면 `translated_text` 만 바꾸며 저장된 `title`·`summary` 는 값과 키를 그대로 둡니다(사용자 결정, 2026-12-18. 일일 배치 규칙과 다름). 저장된 글에 없던 요약 필드는 기존 키 뒤에 붙습니다. 새 값은 `resummarize` 와 같은 품질 검사를 거치고 걸리면 처음 포함 3회까지 다시 요약합니다. 이 명령에서는 다시 만든 필드에 일본어가 남은 결과(가나가 한 글자라도 있거나 한자가 2글자 이상 이어짐)도 걸러 같은 방식으로 다시 시도하고, 끝내 남으면 사유 `japanese_leftover` 와 걸린 조각(실행 보고서 `failed` 의 `japanese_leftover`)을 남깁니다. 링크·`@`·`#`·`$티커`와 괄호·따옴표 안(`키옥시아(キオクシア)`, `「半導体」`), 한 글자 한자(`美`, `中`)는 세지 않습니다. 원문이 모두 일본어라 원문에 있는 낱말을 통과시키는 기존 검사만으로는 번역되지 않은 일본어를 거르지 못하기 때문입니다(다른 명령에는 적용하지 않음). 유지하는 `title`·`summary` 는 검사하지 않습니다. 요약에 실패하거나 끝내 걸린 글은 `text` 도 바꾸지 않습니다(본문과 번역이 어긋나지 않도록). 같은 글이 뒤 일자 폴더에 또 있으면 앞 일자에서 만든 값을 그대로 씁니다(`changed` 의 `reused`).
  - 사용자별 파일(`{user}_posts.json`): 같은 일자의 누적 파일을 반영한 뒤 `text` 만 바꿉니다. 그 일자 누적 파일에 그 글의 원문이 들어 있거나(이번 실행·이전 실행) 그 글이 아예 없을 때만 바꾸고, 누적 파일 쪽이 실패·보류된 글은 그대로 둡니다(`waiting_agg`). 다시 실행하면 함께 처리됩니다.
  - 백업: `summary_backfill` 이 아니라 `gs://gcs-private-pjt-data/news_data_backup/source_restore/{yyyymmdd}/` 에 누적 파일과 사용자별 파일을 처음 덮어쓰기 전에 복사합니다(이미 있으면 덮어쓰지 않음). `summary_backfill` 백업은 대상 일자 대부분에 지난 작업 것이 이미 있어 이 작업 직전 상태가 남지 않기 때문입니다. 한 일자에 누적 파일과 그 일자에서 바꾼 사용자별 파일(계정마다 하나)이 백업되므로, 되돌릴 때는 이 경로의 누적 파일과 사용자별 파일을 각각 원래 위치로 복사합니다.
  - 미리보기: Gemini 를 부르지 않고 일자별·합계로 대상 글 수(원문에서 번역·제목·요약 `target_long` / 번역만 `target_short`), 이미 원문, 공백류만 다름, 사유별로 건너뛴 글(`skipped_<사유>`), 바꿀 사용자별 파일 글(`user_targets`), 예상 Gemini 호출 수(`expected_calls`)를 셉니다. 실행 보고서의 `items` 에 글별로 일자·파일·url·저장된 길이·원문 길이·분류가 남고(본문은 넣지 않음), `url_totals`·`multi_date_urls`·`not_found` 에 범위 안에서 찾은 url 집계가 남습니다.
  - 검토 값(`--reviewed-file`): 같은 곳에서 품질 검사에 계속 걸려 넣지 못한 글을 사람이 검토한 한국어 값으로 넣을 때 씁니다. 파일은 UTF-8 JSON 배열이고 항목은 `{"url", "translated_text", "title", "summary"}` 입니다(`url`·`translated_text` 필수, 그 밖의 키 `note` 등은 무시). 배열이 아님, 빈 배열, 항목이 객체가 아님, `url`·`translated_text` 가 없거나 빈 문자열, 값이 문자열이 아님, 같은 url 이 두 번 나옴, JSON 형식 오류는 GCS 에 접속하기 전에 인자 오류(종료 코드 2)로 거부합니다.
    - 쓰는 곳: 이번 실행에서 본문을 바꿀 대상 글(`target_long`·`target_short`)에만 씁니다. 그 글은 Gemini 를 부르지 않고(미리보기의 `expected_calls` 에서도 뺌), 같은 글이 두 일자 폴더에 있으면 두 곳 모두 같은 검토 값을 씁니다. 파일에 없는 글은 지금처럼 Gemini 로 만듭니다. 사용자별 파일은 기존 규칙 그대로입니다.
    - 쓰는 필드: 번역만 글은 `translated_text` 만 씁니다. 파일에 `title`·`summary` 가 있어도 적용하지 않고 저장된 값을 그대로 두며, 실행 보고서 `reviewed.unapplied_fields` 에 남깁니다. 모두 다시 글은 세 필드가 모두 있어야 하고, 하나라도 없으면 Gemini 로 대신 만들지 않고 실패(`reviewed_incomplete`, 빠진 필드는 `missing_fields`)로 남깁니다.
    - 검사: 검토 값도 Gemini 결과와 같은 품질 검사(`non_korean`, `mixed_script`, `japanese_leftover`)와 반영 전 검사(`check_failed`: 저장된 값과 같음, 빈 값 등)를 그대로 거칩니다. 걸리면 다시 시도하지 않고 실패로 남기며 `text` 도 바꾸지 않습니다(실행 보고서 `failed` 에 `source: "reviewed"`, 쓰려던 값 `rejected`, 걸린 곳). 검사를 건너뛰는 방법은 없으니 걸린 값은 고쳐서 다시 실행합니다. 검토 값으로 인한 실패는 중단 규칙(연속 실패·쿨다운)에 넣지 않습니다.
    - 쓰지 않는 경우: 이미 원문인 글, 공백류만 다른 글, 건너뛴 글(`no_kana` 등), 입력 폴더나 `--usernames` 밖의 url(`not_in_source`), 범위 안 누적 파일에 없는 url(`not_found_in_agg`)에는 쓰지 않고 `reviewed.unused` 에 url 과 사유를 남깁니다. `unused` 는 어느 일자 폴더에서도 쓰이지 않은 검토 값만 담으므로, 한 폴더에서라도 대상 글에 쓰인 url 은 다른 폴더의 사본(이미 원문, 공백류만 다름, 건너뜀)이 있어도 넣지 않습니다(그 사본의 분류는 `items`·`skipped` 에 그대로 남습니다). 이미 원문인 글의 번역은 검토 값으로 덮어쓰지 않습니다(그건 `patch` 의 일).
    - 보고: 검토 값을 쓴 글은 `items`·`changed`·`failed` 에 `source: "reviewed"` 가 붙고, `items` 에는 검사 결과(`review_check`: `ok` 또는 사유)도 남습니다. `reviewed.checks` 에 대상마다의 검사 결과(실행이면 처리 결과 `result`), `reviewed.totals` 에 검토 값 수·대상 수·검사 통과/걸림·반영 수·적용하지 않은 필드·쓰지 않은 검토 값 수가 남습니다. 미리보기도 GCS 에 쓰지 않고 Gemini 도 부르지 않은 채 검사까지 해 보므로, 검토 값을 쓸 글·검사에 걸릴 글과 사유·쓰지 않을 검토 값을 미리 확인할 수 있습니다(미리보기에서 걸린 글은 종료 코드에 반영하지 않고, 그 글의 사용자별 파일은 `waiting_agg` 로 셉니다).

    ```json
    [
      {"url": "https://x.com/semi_journal_jp/status/1", "translated_text": "보쉬의 …", "note": "번역만 글"},
      {"url": "https://x.com/semi_journal_jp/status/2", "translated_text": "…", "title": "…", "summary": "…"}
    ]
    ```
- **백업**: 처음 덮어쓰기 전에 원본을 `gs://gcs-private-pjt-data/news_data_backup/summary_backfill/{yyyymmdd}/summarized_posts_agg.json` 으로 복사합니다. 이미 있으면 덮어쓰지 않으므로 어느 명령을 먼저 하든 이 배치를 하기 전 상태가 남습니다.
- **롤백**: 해당 일자의 백업을 원래 위치로 복사합니다. 다섯 명령의 변경이 모두 되돌아가므로, 일부만 되돌리려면 복사한 뒤 남길 명령을 그 일자에 위 실행 순서대로 다시 실행합니다(`fix-korean` 이 항상 먼저, `resummarize` 는 대상 파일에서 그 일자의 줄만 남겨 그 뒤에, `patch` 는 수정 목록에서 그 일자의 항목만 남겨 맨 나중에. `resummarize` 를 다시 하면 값이 바뀌므로 그 글의 `patch` 수정 목록은 새 값에 맞게 다시 만들어야 합니다).

  ```bash
  gcloud storage cp gs://gcs-private-pjt-data/news_data_backup/summary_backfill/{yyyymmdd}/summarized_posts_agg.json \
    gs://gcs-private-pjt-data/news_data/{yyyymmdd}/summarized_posts_agg.json
  ```
- **종료 코드**: 모두 처리했으면 0, 중간에 멈췄거나 실패한 게시글·건너뛴 일자·형식이 잘못된 파일이 하나라도 있거나 예외가 나면 1 입니다.
- **산출물**: 로그(`logs/`)와 실행 보고서(`reports/{YYYYmmdd_HHMMSS}_{명령}.json`: 일자별 건수, 바꾸거나 추가한 url, 실패한 url)는 VM 의 `data/backfill_summary/` 에만 남습니다. 실행 스크립트는 같은 VM 에서 겹쳐 실행되지 않게 막습니다.
- **테스트**: `.venv/bin/python -m pytest tests/test_tweet_summary_backfill.py -q` (Gemini 와 GCS 를 실제로 호출하지 않습니다. `config.json` 이 없으면 건너뜁니다).

## 트위터 유저별 과거 일자 범위 수집 (수동 배치)
지정한 유저의 과거 일자(UTC) 범위 게시글을 X 검색 화면에서 하루치씩 수집해, 일일 수집과 같은 형식의 `{username}_posts.json` 으로 저장합니다. 일일 수집이 빠진 날이나 새로 추가한 유저의 과거 게시글을 채울 때 씁니다. Cloud Run 이 아니라 Chrome 이 있는 장비에서 직접 실행합니다(X 쿠키 `tweet_cookies.json` 사용, `config.json` 불필요, GCS 버킷 읽기·쓰기 권한 필요. `--no-gcs` 미리보기는 GCS 권한 불필요). 개발 계획서: `doc/plans/DEV_PLAN_TWEET_SCRAPPER_HISTORY_20261211.md`

```bash
./scripts/run_tweet_scrapper_history.sh --usernames kakashiii111 --start-ymd 20261201 --end-ymd 20261203   # 미리보기 (GCS 에 쓰지 않음)
nohup ./scripts/run_tweet_scrapper_history.sh --usernames kakashiii111 --start-ymd 20261101 --end-ymd 20261130 --execute > /dev/null 2>&1 &   # 반영
./scripts/run_tweet_scrapper_history.sh --user-list 2nd --start-ymd 20261205 --end-ymd 20261207 --execute  # 기존 목록 전체
./scripts/run_tweet_scrapper_history.sh --usernames kakashiii111 --start-ymd 20261201 --end-ymd 20261203 --no-gcs   # GCS 없이 미리보기 (GCS 인증 없는 장비)
```

| 옵션 | 기본값 | 내용 |
|---|---|---|
| `--usernames` | - | 쉼표로 구분한 유저 아이디. `--user-list` 와 둘 중 하나는 필수입니다. |
| `--user-list` | - | 기존 목록: `1st`(`TARGET_USERNAMES`), `2nd`(`TARGET_USERNAMES_2ND`), `all`(둘 다) |
| `--start-ymd`, `--end-ymd` | 필수 | 수집할 일자 범위(yyyymmdd, 양 끝 포함, UTC). UTC 오늘과 그 이후는 받지 않습니다. |
| `--execute` | 없음 | GCS 에 반영합니다. 없으면 미리보기입니다. |
| `--on-exists` | `skip` | GCS 에 같은 유저·일자 파일이 있을 때의 처리. `skip` 은 그대로 두고, `merge` 는 없는 url 만 뒤에 추가합니다. |
| `--include-replies` | 없음 | 답글도 수집합니다(기본은 답글 제외). |
| `--local-cookies` | 없음 | GCS 에서 쿠키를 내려받지 않고 로컬 `tweet_cookies.json` 을 씁니다. |
| `--no-gcs` | 없음 | GCS 를 읽지도 쓰지도 않는 미리보기입니다(GCS 인증 불필요). `--local-cookies` 를 자동으로 켜고 GCS 기존 파일 비교를 생략합니다. `--execute` 와 함께 쓸 수 없습니다. 수집한 `data/tweet_history` 를 GCS 를 쓸 수 있는 장비로 옮겨 같은 범위를 `--execute` 로 실행하면 `ok` 건은 다시 검색하지 않고 올립니다. |
| `--max-minutes` | 없음 | 실행 시간 한도(분). 넘으면 처리 중이던 유저·일자까지 저장하고 끝냅니다. |
| `--delay-min`, `--delay-max` | 4초, 8초 | 검색 화면 사이 대기 시간 |

- **수집 방식**: 유저·일자마다 검색 화면(`from:{유저} since:{일자} until:{다음 일자}`, 최신순)을 열어 끝까지 스크롤합니다. 검색 결과에는 다음 일자의 글과 다른 유저의 글(리포스트로 추정)이 섞여 나오므로, 작성 시각이 그 일자(UTC)이고 작성자가 그 유저인 게시글만 저장합니다. 리포스트는 저장하지 않습니다.
- **미리보기**: `--execute` 가 없으면 로컬에만 저장하고, GCS 의 같은 유저·일자 파일과 url 을 비교한 건수(공통·검색에만·기존 파일에만)를 로그로 남깁니다.
- **반영**: `--execute` 를 주면 일일 수집과 같은 위치인 `gs://gcs-private-pjt-data/news_data/{yyyymmdd}/{username}_posts.json` 에 올립니다. 같은 파일이 이미 있으면 기본(`skip`)은 검색하지 않고 건너뛰며, `--on-exists merge` 는 기존 항목을 그대로 둔 채 없는 url 만 추가합니다.
- **상태와 다시 실행**: 유저·일자마다 `ok`(1건 이상 수집), `empty`(게시글 없음), `incomplete`(스크롤 한도 30회에 닿음, 저장하지 않음), `error` 를 상태 파일에 기록합니다. 같은 명령을 다시 실행하면 `ok`·`empty` 는 건너뛰고 `incomplete`·`error` 만 다시 수집합니다. 미리보기로 수집한 건은 `--execute` 로 다시 실행하면 다시 검색하지 않고 로컬 파일을 올립니다.
- **중단**: 쿠키 다운로드·로그인에 실패하거나 수집이 3건 연속 실패하면 종료 코드 1 로 끝냅니다. 시간 한도나 종료 신호에 걸리면 처리 중이던 유저·일자까지 저장하고 끝냅니다. 실행 스크립트는 같은 장비에서 겹쳐 실행되지 않게 막습니다.
- **실행 시간대**: 일일 배치와 같은 X 계정 쿠키를 쓰므로 일일 배치(`tweet`, `tweet_2nd`)가 도는 시간대는 피해 실행합니다.
- **요약 연동**: 요약·메일 발송은 하지 않습니다. 수집한 일자를 요약하려면 `tweet_rerun` 배치를 일자별로 호출합니다. `tweet_rerun` 은 `TARGET_USERNAMES`·`TARGET_USERNAMES_2ND` 에 있는 유저만 요약합니다.
- **산출물**: 수집 결과(`{yyyymmdd}/{username}_posts.json`), 상태(`state/{username}.json`), 로그(`logs/`)는 `data/tweet_history/` 에 남습니다.
- **검증 범위**: 2026-12-11 에 유저 1명·3일을 미리보기로 실행해 로그인·검색·읽기·저장을 확인했습니다. 검색 결과가 아예 없는 화면의 판정, 게시글이 많은 날의 스크롤, GCS 반영(`--execute`)은 실제 환경에서 아직 실행해 보지 않았습니다.
- **테스트**: `.venv/bin/python -m pytest tests/test_tweet_scrapper_history.py -q` (X 와 GCS 를 실제로 호출하지 않습니다)

### 다른 장비에서 수집한 결과 가져오기
GCS 인증이 없는 장비(예: 맥북)에서 `--no-gcs` 로 수집한 결과를 서버의 `data/tweet_history` 에 합친 뒤 서버에서 `--execute` 로 올립니다. 상태 파일을 복사해 덮어쓰면 서버에서 수집한 기록이 사라지므로, `src/services/tweet_history_import.py` 로 유저·일자별로 합칩니다.

```bash
# 1. 맥북: state/ 와 일자 폴더만 묶기 (logs 제외. COPYFILE_DISABLE=1 은 macOS 의 ._* 파일을 넣지 않게 함)
(cd data/tweet_history && COPYFILE_DISABLE=1 tar czf ~/tweet_history_mac_20261212.tgz state 2026*)
# 2. 서버(프로젝트 루트): 작업 폴더가 아닌 별도 폴더에 풀기
mkdir -p data/tweet_history_import_20261212 && tar xzf ~/tweet_history_mac_20261212.tgz -C data/tweet_history_import_20261212
# 3. 미리보기 (아무것도 쓰지 않고 유저별 채택·변화 없음·충돌·건너뜀 건수만 로그로 남김)
.venv/bin/python3 src/services/tweet_history_import.py --source data/tweet_history_import_20261212 --usernames kakashiii111,mems6934
# 4. 합치기 (상태 파일 백업 -> 게시글 파일 복사 -> 상태 파일 저장)
.venv/bin/python3 src/services/tweet_history_import.py --source data/tweet_history_import_20261212 --usernames kakashiii111,mems6934 --execute
# 5. GCS 반영 (ok 날은 다시 검색하지 않고 로컬 파일을 올림)
./scripts/run_tweet_scrapper_history.sh --usernames kakashiii111,mems6934 --start-ymd 20260101 --end-ymd 20261211 --execute
```

- **옵션**: `--source`(필수, 가져올 폴더), `--target`(기본 `data/tweet_history`), `--usernames`(없으면 가져올 폴더 `state/` 의 모든 유저), `--execute`(없으면 미리보기)
- **합치는 규칙**: 서버에 그 일자 기록이 없으면 가져온 기록을 채택합니다. 둘 다 있으면 더 끝난 쪽(GCS 반영함 > `ok`·`empty` > `incomplete`·`error`)을 채택하고, 같은 단계인데 내용(상태·건수·답글 포함 여부·GCS)이 다르거나 답글 포함 여부가 다르면 충돌로 보고 서버 기록을 그대로 둡니다.
- **게시글 파일**: `ok` 를 채택하면 게시글 파일도 복사합니다. 가져온 파일이 없거나 깨졌으면 그 일자는 상태도 채택하지 않고(건너뜀), 서버에 내용이 다른 파일이 있으면 충돌로 보고 덮어쓰지 않습니다.
- **쓰기**: `--execute` 일 때만 씁니다. 바꾸기 전 서버 상태 파일을 `state/{username}.json.bak_{UTC 시각}` 으로 백업합니다(배치는 이 파일을 읽지 않음). 배치와 같은 잠금 파일(`data/tweet_history/run.lock`)을 잡으므로 배치가 도는 중이면 "이미 실행 중" 으로 끝납니다.
- **종료 코드**: 충돌·오류가 하나라도 있으면 1 입니다. 이때도 충돌·건너뜀이 아닌 일자는 반영되므로 로그의 충돌·건너뜀 줄만 확인합니다. 다시 실행하면 이미 합친 일자는 변화 없음으로 나옵니다.
- **테스트**: `.venv/bin/python -m pytest tests/test_tweet_history_import.py -q`

## X 글 원문을 로그인 없이 받기 (수동 실행)
X 자동 번역 때문에 영어 본문으로 저장된 일본어 계정 글을 원문으로 바꾸려고, FxTwitter 공개 API(`https://api.fxtwitter.com/2/status/<글 id>`)로 글을 받아 `restore-source` 의 입력 폴더 형식(`{yyyymmdd}/{user}_posts.json`)으로 저장합니다. **X(x.com)에 접속하지 않고, 로그인·쿠키 파일을 쓰지 않으며, GCS 에 쓰지 않습니다**(`config.json` 도 읽지 않음). 과거 일자 재적재에 쿠키 로그인을 쓰지 않기로 해(2026-12-19) 만든 경로입니다. 검토 문서: `doc/analysis/REVIEW_TWEET_RECOLLECT_WITHOUT_LOGIN_20261219.md`

```bash
./scripts/run_tweet_source_fetch.sh by-url --urls-file data/tweet_source_fetch/urls.txt --out-dir data/tweet_source_fetch/out             # 미리보기 (요청·쓰기 없음)
./scripts/run_tweet_source_fetch.sh by-url --urls-file data/tweet_source_fetch/urls.txt --out-dir data/tweet_source_fetch/out --execute   # 받기
./scripts/run_tweet_summary_backfill.sh restore-source --source-dir data/tweet_source_fetch/out   # 받은 원문을 GCS 에 반영 (미리보기)
```

| 옵션 | 기본값 | 내용 |
|---|---|---|
| `--urls-file` | 필수 | 한 줄에 글 URL 하나(`https://x.com/<계정>/status/<id>`, `twitter.com` 도 허용, 끝의 `/` 와 `?s=20` 같은 쿼리 허용). 빈 줄과 `#` 로 시작하는 줄은 무시하고 같은 글은 한 번만 받습니다. 형식이 잘못된 줄(같은 글 id 가 다른 계정으로 나온 줄 포함)이 하나라도 있으면 요청하기 전에 인자 오류(종료 코드 2)로 멈춥니다. |
| `--out-dir` | 필수 | 출력 폴더 (아래 구조) |
| `--execute` | 없음 | 요청하고 파일을 씁니다. 없으면 미리보기(대상 수, 원본이 있어 요청하지 않을 글, 받을 글, 요청 한도를 넘는 글을 로그로만 보여 주고 아무것도 쓰지 않음)입니다. |
| `--refetch` | 없음 | 원본(`raw/`)이 있는 글도 다시 요청합니다. |
| `--max-requests` | 100 | 한 번 실행의 최대 요청 수. 넘는 글은 미처리로 남기고 종료 코드 0 으로 끝납니다. |
| `--max-consecutive-not-found` | 3 | 글 없음(삭제·비공개로 보이는 응답)이 이만큼 이어지면 멈춥니다. |
| `--delay-min`, `--delay-max` | 3초, 5초 | 요청 사이 무작위 대기. `--delay-min` 은 3초보다 작게 줄 수 없습니다. |
| `--timeout` | 15초 | 요청 한 번의 응답 대기 시간 |

- **출력 폴더**
  - `{yyyymmdd}/{user}_posts.json`: 과거 일자 수집기와 같은 형식(`{"data": [{url, id, created_at, text, image_urls}]}`, `id` 는 문자열, `created_at` 은 `YYYY-MM-DDTHH:MM:SS.000Z`). 일자는 작성 시각의 UTC 날짜, 계정과 `url` 의 계정 표기는 응답의 작성자 계정 이름입니다. 파일이 이미 있으면 url 기준으로 합칩니다(같은 url 은 새 값으로 바꾸고 나머지 글은 그대로, 작성 시각이 늦은 글부터 정렬).
  - `raw/{글 id}.json`: 받은 응답 원본. 다시 실행하면 원본이 있는 글은 요청하지 않고 원본에서 다시 만듭니다. 글 없음·요청 실패는 원본을 남기지 않으므로 다시 실행하면 다시 요청합니다.
  - `reports/{UTC 시각}_by-url.json`: 실행 보고서. 같은 이름이 이미 있으면(같은 초에 끝난 실행) 덮어쓰지 않고 `{UTC 시각}_2_by-url.json`, `_3_` … 으로 씁니다. `posts` 에 글마다 `result`(`fetched` 받음 / `not_found` 없음 / `error` 오류 / `check_failed` 검사에 걸림 / `pending` 미처리), `source`(`request`·`cache`), `http_status`, `lang`, `lang_not_ja`, `is_note_tweet`, `is_reply`, `has_video`, `text_length`(본문 글자 수, 본문은 넣지 않음), `created_at`, `image_count`, `reasons`(걸린 사유), `detail`, `file` 이 남고, `totals` 에 결과별 건수·요청 수·원본에서 만든 수·`lang_not_ja` 수, `stop_reason`, `exit_code` 가 남습니다.
  - `restore-source` 는 8자리 일자 이름이 아닌 폴더를 무시하므로 `raw/`, `reports/` 는 읽지 않습니다.
- **본문 변환**: 응답의 `text` 는 링크를 원래 주소로 펼쳐 저장 형식과 다르므로 `raw_text` 에서 만듭니다(검토 문서 D.4, 2026-12 정답 80건과 본문·`created_at`·`image_urls` 가 글자까지 같음). 사진·동영상이 없는 글의 끝 링크는 지우고(로그인 화면에서 카드로 보이는 링크), 나머지 링크는 화면 표시(`example.com/abc…` 는 `…` 앞에서 줄을 바꿈)로, 미디어 링크와 끝에 남은 `t.co` 는 지우고, HTML 표기를 풀고, 폭 없는 공백 `U+200B` 와 끝 공백을 지웁니다. 사진은 `media.photos` 를 `https://pbs.twimg.com/media/<키>?format=<확장자>&name=large` 로 바꾸며 동영상과 인용한 글의 사진은 넣지 않습니다.
- **검사**: 응답의 글 id 가 요청한 id 와 다르거나, 작성자가 URL 의 계정과 다르거나(대소문자 무시), 변환한 본문이 비었거나, `created_timestamp` 와 글 id 로 계산한 작성 시각이 1초 넘게 어긋나거나, 변환에 실패하면 그 글은 쓰지 않고 `check_failed` 로 남깁니다(원본은 남김). `lang` 이 `ja` 가 아닌 글은 쓰되 로그(WARNING)와 보고서(`lang_not_ja`)에 표시하므로, 원문인지 사람이 확인합니다.
- **중단**: 요청 실패(HTTP 5xx·429·3xx 리디렉트·그 밖의 예상하지 않은 응답, 시간 초과, 연결 오류, JSON 이 아닌 응답)가 2번 이어지거나 글 없음이 `--max-consecutive-not-found` 번 이어지면 그 자리에서 멈추고 종료 코드 1 로 끝냅니다. **기다렸다 다시 요청하지 않습니다.** 멈춰도 그때까지 받은 글은 남으므로, 서비스 상태를 확인한 뒤 같은 명령으로 이어서 받습니다.
- **요청 내용**: 주소의 글 id 와 일반 헤더(`User-Agent`, `Accept`, HTTP 라이브러리 기본 헤더 `Accept-Encoding`·`Connection`)만 보내고, 쿠키·인증 정보·쿼리는 보내지 않습니다(`by-profile` 은 아래처럼 목록 쿼리 `with_replies`·`cursor` 만 붙입니다). 리디렉트(3xx)는 따라가지 않고 요청 실패로 셉니다(보고서 `detail` 에 `HTTP 302 리디렉트 (따라가지 않음)` 처럼 남음). 환경 변수 프록시(`HTTPS_PROXY` 등)와 `~/.netrc` 는 쓰지 않습니다. 실행 스크립트는 같은 장비에서 겹쳐 실행되지 않게 막습니다.
- **종료 코드**: 모두 받았으면 0. 연속 실패·연속 글 없음·종료 신호로 멈췄거나 `error`·`check_failed` 글이 있으면 1. 글 없음, `lang` 이 `ja` 가 아닌 글, 요청 한도에 닿은 것은 종료 코드에 반영하지 않습니다.
- **산출물**: 로그는 `data/tweet_source_fetch/logs/` 에 남습니다.
- **테스트**: `.venv/bin/python -m pytest tests/test_tweet_source_fetch.py -q` (실제로 요청하지 않습니다. `restore-source` 입력 읽기 확인 테스트는 `config.json` 이 없으면 건너뜁니다)

### 계정 글 목록으로 기간 글 받기 (`by-profile`)
URL 을 모르는 과거 글(예: GCS 에 없는 기간)을 받으려고, FxTwitter 계정 글 목록(`https://api.fxtwitter.com/2/profile/<계정>/statuses?with_replies=1`)을 `cursor.bottom` 으로 넘겨 가며 지정 기간(UTC)의 본인 글을 `by-url` 과 같은 형식으로 저장합니다. `by-url` 과 같이 X 접속·로그인·쿠키·GCS 쓰기가 없고, 요청에는 쿼리 `with_replies=1`(없으면 HTTP 500)과 2쪽부터의 `cursor` 만 붙입니다. 빠짐없이 받은 날만 과거 일자 수집기 상태 파일 형식으로 적어, 과거 일자 수집기의 로그인 없는 업로드 경로(다음 단계)가 그 날만 올릴 수 있게 합니다. 개발 계획서: `doc/plans/DEV_PLAN_TWEET_NOLOGIN_COLLECT_20261219.md`

```bash
OUT=data/tweet_source_fetch/profile_semi_journal_jp_2026
./scripts/run_tweet_source_fetch.sh by-profile --user semi_journal_jp --start-ymd 20261201 --end-ymd 20261217 --out-dir $OUT --expect-lang ja             # 미리보기 (요청·쓰기 없음)
./scripts/run_tweet_source_fetch.sh by-profile --user semi_journal_jp --start-ymd 20261201 --end-ymd 20261217 --out-dir $OUT --expect-lang ja --execute   # 받기
```

| 옵션 | 기본값 | 내용 |
|---|---|---|
| `--user` | 필수 | 계정 하나(영문·숫자·밑줄 1~15자). 일자 파일·상태 파일·쪽 폴더 이름에 이 표기를 그대로 쓰고(글의 `url` 은 응답의 계정 표기로 만듦), 그래서 같은 계정은 늘 같은 대소문자 표기로 실행해야 합니다(다르게 주면 쪽 묶음·상태가 따로 생겨 처음부터 다시 받습니다). 업로드 때 `--usernames` 도 같은 표기로 줍니다. |
| `--start-ymd`, `--end-ymd` | 필수 | 받을 기간(yyyymmdd, UTC, 양 끝 포함). 종료일은 UTC 어제까지입니다(오늘과 그 이후는 인자 오류). |
| `--out-dir` | 필수 | 출력 폴더(아래 구조). 계정·용도마다 새 폴더를 권합니다. 과거 일자 수집기 작업 폴더 `data/tweet_history` 와 그 안쪽은 쓸 수 없습니다(인자 오류, 종료 코드 2). |
| `--execute` | 없음 | 요청하고 파일을 씁니다. 없으면 미리보기(조회기를 만들지 않고 출력 폴더도 만들지 않음. 저장한 쪽이 있으면 지금 완료 경계·다 받은 날·더 받아야 하는지·남은 쪽 추정·최대 요청 수를 로그로만 보여 줌)입니다. 미리보기도 출력 폴더 문제(답글 설정 다름, 쪽 묶음 손상, 쪽은 있는데 `meta.json` 없음)가 있으면 실행했을 때와 같이 종료 코드 1 로 끝납니다. |
| `--include-replies` | 없음 | 답글(자기 글에 단 답글 포함)도 넣습니다. 기본은 과거 일자 수집기(`-filter:replies`)처럼 뺍니다. 일자 파일이 url 병합이라 **출력 폴더마다 고정**이며, 폴더의 설정과 다르면 요청하지 않고 종료 코드 1 로 멈춥니다. |
| `--expect-lang` | 없음 | 주면 이 `lang` 이 아닌 글을 쓰되 로그(WARNING)와 보고서 `lang_unexpected` 에 표시합니다. 없으면 보고서에 `lang` 분포만 남깁니다. |
| `--restart` | 없음 | 저장한 쪽을 `profile/<계정>/archived/{UTC 시각}/` 으로 옮기고 1쪽부터 새로 받습니다. 일자 파일·상태 파일은 그대로 둡니다. `--execute` 와 함께만 쓸 수 있습니다. |
| `--max-requests` | 100 | 한 번 실행의 최대 요청 수. 닿으면 종료 코드 0 으로 멈추고, 같은 명령을 다시 실행하면 이어 받습니다. |
| `--delay-min`, `--delay-max`, `--timeout` | 3초, 5초, 15초 | `by-url` 과 같습니다(`--delay-min` 은 3초 이상). |

- **출력 폴더**
  - `{yyyymmdd}/{user}_posts.json`: `by-url` 과 같은 형식. 기간 안의 고른 글을 기존 파일과 url 기준으로 합쳐 씁니다(다 받은 날이 아니어도 씀. `restore-source` 입력으로도 쓸 수 있음).
  - `state/{user}.json`: 과거 일자 수집기 상태 파일 형식. **다 받은 날만** `ok`(파일의 글 수)·`empty`, `gcs none`, `include_replies`, `source: fx_profile` 로 적습니다. 상태의 `gcs` 가 `none` 이 아닌 날(이미 GCS 에 올린 날)은 일자 파일·상태를 바꾸지 않고, 그 파일에 없는 글이 나오면 `[반영 뒤 새 글]` WARNING 을 남깁니다. 검사에 걸린 글이 있는 날의 예전 `gcs none` 항목은 지웁니다.
  - `profile/{user}/meta.json`(답글 설정, 1쪽 받은 시각, `--restart` 기록), `profile/{user}/pages/p0001.json` …(받은 쪽 응답 원본. 받자마자 저장하므로 멈춰도 남음), `profile/{user}/archived/`(`--restart` 로 옮긴 쪽). **쪽 파일은 있는데 `meta.json` 이 없으면** 예전 일자 파일에 답글이 들어 있는지 알 수 없으므로 요청·쓰기 없이 종료 코드 1 로 멈추며(미리보기·`--restart` 도 마찬가지), 다른 `--out-dir` 을 써야 합니다. 쪽도 `meta.json` 도 없는 새 폴더(또는 `by-url` 이 쓴 폴더)는 `meta.json` 을 새로 만듭니다.
  - `reports/{UTC 시각}_by-profile.json`: 실행 보고서(본문은 넣지 않음). `out_dir`(출력 폴더), `stop_reason`, `exit_code`, `requests`, `pages`, `coverage`(완료 경계, 1쪽 받은 시각, 다 받은 날 수·첫날·끝날), `not_covered`(받지 못한 구간과 사유 `below_bound` 경계보다 오래됨 / `after_chain_top` 1쪽 받은 뒤에 끝나는 날 / `blocked` 검사에 걸림 / `unknown_time`), `days`(일자별 글 수·다 받음 여부·상태·파일·`blocked`·`note`, `error` 일자 파일을 읽거나 쓰지 못한 오류 문구, `new_after_reflect` GCS 에 이미 반영한 날에 새로 나온 글의 url 목록), `totals`(고르기 단계별 건수와 `lang` 분포), `check_failed`(검사에 걸린 글. 사유는 `by-url` 과 같고, 기간 안 본인 글의 목록 응답 `id` 가 숫자 형식이 아니면 `url` 이 `null` 이고 사유가 `invalid_id`), `duplicate_conflicts`(같은 글 id 가 내용이 다르게 두 번 나온 글의 `url`·`post_id`·`ymd`), `processing_errors`(글 하나를 처리하다 예상하지 못한 예외가 난 글의 묶음. 항목은 `error` 예외 이름·`message` 메시지 앞부분(100자까지, 글 본문은 없음)·`count` 건수·`post_ids` 글 id 표본이고, 건수는 `totals.processing_error` 에도 있음. 평소에는 빈 목록), `lang_unexpected`, `warnings`(안전망에 걸린 글이 있으면 `processing_error:` 로 시작하는 항목).
  - `restore-source` 와 과거 일자 수집기는 8자리 일자 폴더와 `state/` 만 읽으므로 `profile/`, `reports/` 는 읽지 않습니다.
- **고르는 글**: 쪽 순서대로 이어 붙인 목록에서 리포스트(`reposted_by`)를 빼고, 같은 글 id 는 처음 나온 것만 쓰며(뒤의 것과 내용이 다르면 그 날을 막음), 작성자가 `--user` 가 아닌 글(대화 묶음의 다른 계정 원글 등)과 답글을 빼고, 기간 안의 글만 `by-url` 과 같은 검사·본문 변환을 거쳐 씁니다. 사진·동영상만 있어 본문이 빈 글은 건너뛰고 그 날을 막지 않습니다. 검사에 걸린 글은 쓰지 않고 그 날을 다 받은 날로 보지 않습니다. 목록 응답의 글 `id` 가 숫자 형식이 아닌 글(없음·`null` 포함)은 같은 글 id 판정에 넣지 않으며, 그런 글이 기간 안 본인 글이면 저장할 수 없으므로 `check_failed`(사유 `invalid_id`)로 남기고 그 날을 막습니다(종료 코드 1). `created_timestamp` 가 시각으로 바꿀 수 없을 만큼 큰 값(밀리초로 온 값 등, `9999-12-31T23:59:59Z` 의 epoch 초 `253402300799` 초과)이면 쓰지 않고 글 id 로 계산한 시각을 쓰며, 그 글은 `by-url` 검사의 `time_mismatch` 로 걸려 그 날이 막힙니다. 작성 시각은 `created_timestamp` 와 글 id 로 계산한 시각을 서로 대조합니다. 쓸 수 있는 `created_timestamp` 와 글 id 시각이 1초 넘게 어긋나는 글은 `created_timestamp` 만 믿고 기간 밖으로 빼지 않습니다. 두 시각 가운데 기간 안에 드는 것이 없으면 기간 밖으로 건너뛰고, 하나라도 있으면 그 글을 검사에 걸린 글(`time_mismatch`)로 남기고 기간 안에 드는 시각의 날을 모두 막습니다(종료 코드 1). 같은 글 id 의 내용이 다른 두 응답은 두 응답의 두 시각 가운데 날짜로 바꿀 수 있는 것의 날을 모두 막습니다. 작성자 필드가 없거나 형식이 다른 항목은 삭제된 원글 같은 자리 표시일 가능성이 커서 다른 계정 글로 건너뜁니다. `reposted_by`·`replying_to` 는 비어 있지 않은 객체일 때만 리포스트·답글로 보고, 문자열·숫자처럼 형이 이상한 값은 본인 글이 조용히 빠지지 않도록 리포스트·답글로 보지 않습니다. 글 하나를 처리하다 위에서 예상하지 못한 예외가 나면(안전망) 그 글만 `unknown_time` 처럼 다뤄 이번 실행은 다 받은 날을 하나도 인정하지 않고 종료 코드 1 로 끝내며, 다른 글은 계속 처리합니다. 그런 글은 `totals.processing_error`, 보고서 `processing_errors`·`warnings` 와 WARNING 로그에 예외 이름·메시지 앞부분·건수로 남습니다.
- **다 받은 날 판정**: 목록은 "대화 묶음의 가장 늦은 글" 기준 최신순이고 `cursor` 는 그 정렬 위치를 가리키므로, 아직 받지 않은 쪽의 글은 이미 받은 각 쪽의 (리포스트가 아닌 글 중) 가장 늦은 시각보다 이릅니다. 각 쪽의 가장 늦은 시각은 `created_timestamp` 와 글 id 로 계산한 시각 가운데 늦은 쪽으로 잡으므로, 어긋난 작은 `created_timestamp`(예: 123)가 경계를 낮추지 못하고 어긋난 큰 값은 경계를 높여 정렬 가정이 깨진 것(`order_violation`)으로 멈춥니다. 그 최솟값을 **완료 경계**로 보고, 일자 시작(00:00Z)이 완료 경계보다 늦고, 1쪽을 받은 시각 전에 끝난 날이며, 검사에 걸린 글이 없는 날만 다 받은 날로 적습니다(쪽의 마지막 글이 아니라 쪽 안의 가장 늦은 글로 잡아 한 쪽만큼 보수적이고, 1쪽 맨 앞에 오래된 고정 글이 있어도 경계가 달라지지 않습니다). 완료 경계가 시작일보다 이르면 더 요청하지 않습니다(`reached_start`). 목록이 끝나도(`end_of_list`) 경계 아래를 다 받았다고 보지 않습니다. 작성 시각을 알 수 없는 글(글 처리 중 예외가 난 글 포함)이 하나라도 있으면 그 실행은 다 받은 날을 인정하지 않습니다.
- **중단과 이어 받기**: 요청 전에 종료 신호 → 정렬 가정 깨짐(`order_violation`, 어떤 쪽의 가장 늦은 글이 앞 쪽들의 완료 경계보다 늦음. 1쪽으로 돌아간 응답 포함)·빈 쪽 2번 연속(`consecutive_empty`) → 목록 끝 → 이미 쓴 cursor 되풀이(`cursor_repeat`) → 시작일 도달 → 요청 한도 순서로 확인합니다. 요청 실패(`request_failed`)·계정 없음(`account_not_found`, 401·404·410)은 **같은 cursor 를 다시 요청하지 않고** 바로 멈춥니다. 어떻게 멈추든 그때까지 저장한 쪽으로 일자 파일·상태 파일·보고서를 만들고, 같은 명령을 다시 실행하면 저장한 쪽은 요청하지 않고 마지막 쪽의 `cursor` 부터 받습니다. 쪽 번호가 빠졌거나 `cursor` 가 이어지지 않는 쪽 묶음은 요청하지 않고 종료 코드 1 로 멈춥니다(파일을 확인하거나 `--restart`). cursor 만료로 보이는 멈춤(`order_violation`·`consecutive_empty`·`request_failed`)도 자동으로 1쪽부터 다시 받지 않으므로, 확인한 뒤 `--restart` 여부를 정합니다.
- **종료 코드**: `reached_start`·`end_of_list`·`max_requests` 로 멈추고 검사에 걸린 글·같은 글 내용 다름·작성 시각을 알 수 없는 글·글 처리 중 예외가 난 글·일자 파일 오류가 없으면 0, 아니면 1(`request_failed`·`account_not_found`·`consecutive_empty`·`cursor_repeat`·`order_violation`·종료 신호, 출력 폴더 문제 포함). 다 받지 못한 날이 남으면 종료 코드와 별개로 WARNING 을 남깁니다. 인자 오류는 종료 코드 2 입니다.
- **검증 범위**: 2026-12-19 에 저장한 목록 응답(`semi_journal_jp` 6쪽, `mems6934` 2쪽)을 가짜 조회기로 재생해 12월 정답 80건과 url·id·created_at·text·image_urls 가 모두 같음을 확인했습니다. 실제 요청으로 2026-01-01 까지 이어지는지, cursor 만료 모양, 목록의 리포스트 모양, 일본어가 아닌 계정의 본문 변환은 확인 전입니다.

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

## 실행 환경 및 테스트

- **런타임**: Python 3.14 (운영 컨테이너: `python:3.14-slim-trixie`, 로컬 가상환경: `.venv`)
- **로컬 가상환경 설치** (운영 의존성 + 테스트 도구 `pytest`, `pytest-mock`, `httpx`):
  ```bash
  python3.14 -m venv .venv
  .venv/bin/python -m pip install --upgrade pip -r requirements-dev.txt
  ```
  - Ubuntu 24.04 등 기본 Python 이 3.12 인 별도 GCP VM 에서는 `uv python install 3.14 && uv venv --python 3.14 .venv` (또는 `deadsnakes` PPA 의 `python3.14-venv`)로 격리 가상환경을 생성합니다. 시스템 패키지 혼입 방지를 위해 `--system-site-packages` 는 사용하지 않습니다.
- **전체 단위 테스트** (실제 Gemini API 를 호출하는 `test_gemini_api_call.py` 제외):
  ```bash
  .venv/bin/python -m pytest tests --ignore=tests/test_gemini_api_call.py -q
  ```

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
│   ├── run_tweet_summary_backfill.sh    # (1회성, GCP VM) 과거 트윗 요약 보완 배치 실행 스크립트
│   ├── run_tweet_scrapper_history.sh    # (수동 실행용) 트위터 유저별 과거 일자 범위 수집 배치 실행 스크립트
│   ├── run_tweet_source_fetch.sh        # (수동 실행용) X 글 원문을 로그인 없이 받기 실행 스크립트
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
│       ├── tweet_history_import.py    # (수동 실행용) 다른 장비의 과거 수집 결과를 작업 폴더에 합치기
│       ├── tweet_image_url_backfill.py # (1회성) 과거 트윗 누적 파일 image_urls 보완 (공개 임베드 응답)
│       ├── tweet_scrap_one_post.py    # (수동 실행용) URL 목록으로 개별 게시글 수집
│       ├── tweet_scrapper_history.py  # (수동 실행용) 유저별 과거 일자 범위 게시글 수집 (X 검색 화면)
│       ├── tweet_scrapper_post.py     # Tweet 스크래퍼 (Selenium)
│       ├── tweet_source_fetch.py      # (수동 실행용) X 글 원문을 로그인 없이 받아 restore-source 입력 형식으로 저장 (FxTwitter 공개 API)
│       ├── tweet_summarizer.py        # Tweet 번역/요약 (Gemini)
│       └── tweet_summary_backfill.py  # (1회성) 과거 트윗 누적 파일 요약 보완 (한국어 정리, 실패분 재요약, 과거분 요약, 지정 게시글 재요약, 깨진 부분 수정, 재수집 원문으로 본문 교체)
├── tests                          # 단위테스트 
├── requirements-dev.txt           # 개발·테스트 전용 의존성 (pytest, pytest-mock, httpx)
└── requirements.txt    
```

