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

## 뉴스 수집·요약
- **수집·요약 대상**: ZDNet Korea(반도체·자동차·배터리·컴퓨팅), 디일렉(반도체·자동차·배터리), ETNEWS(전자·SW·IT) 3개 매체 10개 섹션입니다. 섹션마다 `data/{섹션}_articles.json` 에 저장하며(`{섹션}` 값은 `src/services/news_summarizer.py` 의 `NEWS_SOURCE_LIST`), 자동차·배터리 4개 섹션도 요약합니다.
- **결과 파일**: `summarized_news.json` 을 GCS `news_data/{yyyymmdd}/`(뉴스 기준 일자. 배치에서는 KST 당일)에 올립니다. 항목 키는 `title`, `date`, `url`, `summary` 4개입니다.
- **요약 재사용**: 요약 전에 GCS 의 당일·전일 `summarized_news.json` 을 읽어, 같은 URL 의 요약이 있으면 Gemini 를 부르지 않고 글자 그대로 다시 씁니다(당일 우선). 기사가 고쳐져도 URL 이 같으면 다시 요약하지 않습니다.
  - `요약 실패:` 로 시작하는 실패 문구, 불렛(`-`, `*`, `•` + 공백)으로 시작하지 않는 요약, 원문이 없다는 안내 문구가 든 요약은 재사용하지 않습니다.
  - 읽지 못한 일자의 파일은 없는 것으로 보고 계속합니다(배치는 멈추지 않음). 두 일자 모두 읽지 못하면 재사용 없이 전부 새로 요약합니다.
- **URL 중복 제거**: 한 실행에서 같은 URL 은 먼저 나온 항목 하나만 요약·저장합니다(본문이 없어 건너뛴 항목은 치지 않음).
- **본문 없는 기사**: 본문이 비었거나 크롤러의 수집 실패 문구면 Gemini 에 보내지 않습니다. 재사용할 요약이 있으면 그것을 쓰고, 없으면 그 기사는 `summarized_news.json` 에 넣지 않습니다.
- **집계 로그**: 실행 끝에 `뉴스 요약 집계 - 읽은 기사: N건, 중복 URL 제외: N건, 기존 요약 재사용: N건, 새로 요약: N건, 요약 실패: N건, 본문 없어 건너뜀: N건, Gemini 호출: N회` 한 줄을 남깁니다.
- **테스트**: `.venv/bin/python -m pytest tests/test_news_summarizer.py -q` (Gemini·GCS 에 실제로 접속하지 않으며 `config.json` 이 없어도 실행됩니다)

## 트위터 게시글 수집 (Selenium 스크래핑)
- **수집 대상**: `src/services/tweet_scrapper_post.py` 의 `TARGET_USERNAMES`, `TARGET_USERNAMES_2ND`
- **수집 항목**: 게시글마다 `url`, `id`, `created_at`, `text`, `image_urls` 를 작업 폴더의 `{username}_posts.json` 에 저장합니다.
  - `image_urls` 는 게시글에 첨부된 사진의 URL 목록입니다(`https://pbs.twimg.com/media/...`, 크기는 `name=large` 로 통일). 사진이 없으면 빈 목록(`[]`)이고, 인용한 게시글의 사진·동영상 썸네일·링크 카드 이미지는 넣지 않습니다.
  - 이 필드가 추가되기 전에 수집한 파일에는 `image_urls` 가 없으므로, 읽을 때는 `post.get('image_urls', [])` 를 씁니다.
  - 과거 일자는 1회성 보완 배치(아래)로 일자별 누적 파일(`summarized_posts_agg.json`)에만 `image_urls` 를 채웁니다. 보완 후에도 키가 없을 수 있으니 읽는 규칙은 같습니다.
- **작업 폴더**: 서버(`POST /execute-batch`)로 돌리는 트윗 배치(`tweet`, `tweet_2nd`, `tweet_rerun`, `tweet_single_user`, `tweet_daily_dup`)는 실행마다 새 임시 작업 폴더에 수집 파일과 결과 파일을 쓰고 끝나면 지웁니다. 그래서 결과가 `data/` 에 남지 않습니다.
  - 결과를 남기려면 환경 변수 `BATCH_WORK_DIR` 로 폴더를 지정합니다(예: `BATCH_WORK_DIR=data`. 상대 경로는 프로젝트 루트 기준). 이 값을 두면 겹쳐 도는 실행이 폴더를 같이 쓰게 되므로 로컬 확인용이며, 운영(Cloud Run)에는 두지 않습니다.
  - `tweet_scrapper_post.py`·`tweet_summarizer.py`·`tweet_daily_dup_check.py`·`send_mail_tweet.py` 를 직접 실행할 때와 `scripts/run_all_tweet_batch.sh` 는 `data/` 를 씁니다.
  - 계정 수집을 시작할 때 작업 폴더에 있는 그 계정의 예전 수집 파일을 지웁니다. 그래서 수집을 시도했지만 글이 0건이거나 실패한 계정의 예전 파일은 GCS 에 올라가지 않고 요약되지도 않습니다(쿠키 경로·폴백 공통). 예전 파일을 지우지 못한 계정은 실패로 세고 GCS 에 올리지 않지만, 파일은 폴더에 남습니다. 로그인 실패나 연속 실패로 수집이 중단되면 시도하지 않은 계정의 예전 파일은 폴더에 남습니다. 서버 배치는 임시 폴더라 남는 파일이 없고(`BATCH_WORK_DIR` 로 폴더를 지정했을 때는 예외), 수집이 중단되면 요약하지 않습니다. `data/` 를 쓰는 `scripts/run_all_tweet_batch.sh` 는 수집이나 요약이 실패하면 다음 단계를 돌리지 않고 멈춥니다.
  - 로그인 확인에 실패했을 때의 화면 소스(`login_error_page_*.html`)도 작업 폴더에 저장되어 임시 폴더와 함께 지워지므로, GCS `news_data/{base_ymd}/` 에 올라간 사본을 봅니다.
- **자동 번역 게시글의 원문**: 로그인한 화면은 외국어 게시글을 X 의 자동 번역문으로 보여 주므로, 사용자가 직접 확인해 지정한 일본어 계정(`SHOW_ORIGINAL_USERNAMES`: `semi_journal_jp`, `mems6934`)의 게시글은 "Show original" 버튼을 눌러 원문으로 바꾼 뒤 `text` 를 읽습니다(긴 글을 새 탭에서 읽을 때도 같음). 버튼을 눌러도 번역 상태가 남으면 그 글은 저장하지 않고 `[원문 보기 실패]` ERROR 로그를 남깁니다(다음 스크롤·다음 실행에서 다시 읽음). 저장할 본문을 읽은 화면(긴 글은 새 탭의 상세 화면)에서 "Show original"·"Show translation" 버튼을 하나도 찾지 못하면 그 글은 그대로 저장하되, 화면 언어나 버튼 문구가 바뀌어 번역문이 저장됐을 수 있으므로 게시글 url 과 본문 `lang` 값이 든 `[번역 버튼 없음]` WARNING 로그를 글마다 한 번 남깁니다. 다른 계정은 화면에 보이는 본문을 그대로 저장합니다. 과거 일자 범위 수집(아래)에도 같이 적용됩니다.
- **번역/요약**: 수집한 게시글을 Gemini API로 번역·요약합니다.
  - 원문이 한국어인 게시글(한글 비율 30% 이상)은 번역하지 않고 `translated_text` 를 빈 문자열로 둡니다. 읽을 때는 값이 비어 있으면 `text` 를 씁니다.
  - 요약 전에 당일·전일 누적 파일(`summarized_posts_agg.json`)을 받아, URL과 원문이 같은 게시글은 기존 번역·요약을 재사용합니다(API 실패 문구가 든 항목만 다시 요약).
  - 사용자 한 명을 처리할 때마다 당일 누적 파일을 GCS에 저장하므로, 중간에 끊겨도 그때까지의 요약이 남고 다음 실행이 나머지만 요약합니다.
  - 당일 누적 파일은 조건부로 저장합니다. 같은 일자를 처리하는 다른 실행이 먼저 파일을 바꿨으면 다시 읽어 합친 뒤 올립니다(모두 3번 시도하고, 그래도 충돌하면 배치를 중단합니다).
  - 전일 누적 파일에 있는 게시글에는 `summarized_posts.json`에서 `[중복]` 태그를 붙입니다.
  - `summarized_posts.json` 은 메일용 산출물입니다. 요약기(`tweet_summarizer.py`)가 쓴 파일에는 그 실행이 처리한 게시글만 들어 있습니다. 서버에서 메일을 보내는 `tweet_daily_dup` 배치는 중복 체크(`tweet_daily_dup_check.py`)가 기준 일자의 누적 파일로 이 파일을 새로 만듭니다. `default` 모드는 기준 일자 누적 파일의 게시글을 모두 넣고 전일 누적 파일에도 있는 게시글에 `[중복]` 태그를 붙이며, `mix` 모드는 기준 일자와 다음 일자의 누적 파일을 합쳐(같은 URL 은 기준 일자 것만) 작성 일자(UTC)가 기준 일자인 게시글만 넣고 태그는 붙이지 않습니다. 어느 쪽이든 작업 폴더에만 쓰고 GCS 에 올리지 않습니다. GCS 일자 폴더에는 이 변경이 배포되기 전에 올라간 파일만 남아 있으며 지우지 않습니다. GCS 에서 게시글을 읽을 때는 `summarized_posts_agg.json` 을 씁니다.

### 폴백 수집기 (`TWEET_COLLECTOR=fxtwitter`)
쿠키 경로가 막혔을 때(쿠키 만료·계정 제한 등) 환경 변수 하나로 일일 트윗 배치(`tweet`, `tweet_2nd`, `tweet_single_user`)의 수집기를 로그인 없는 FxTwitter 계정 글 목록(`https://api.fxtwitter.com/2/profile/<계정>/statuses?with_replies=1`)으로 바꿉니다. 코드: `src/services/tweet_collector.py`, 개발 계획서: `doc/plans/DEV_PLAN_TWEET_NOLOGIN_COLLECT_20261219.md` (3.4절)

| `TWEET_COLLECTOR` | 수집기 |
|---|---|
| 없음·빈 값·`cookie` | 쿠키 로그인 타임라인 수집(기본값). 지금과 같이 쿠키 파일을 내려받은 뒤 `tweet_scrapper_post.main` 을 부릅니다. 서버 배치는 기존 인자에 작업 폴더(`data_dir`)를 더해 부릅니다. 수집기를 고르는 단계에서 더 남기는 로그는 없습니다. |
| `fxtwitter` | 폴백. 쿠키 파일을 내려받지 않고 TweetScraper·브라우저·`config.json` 을 쓰지 않습니다. 배치를 시작할 때 `[폴백 수집기]` WARNING 을 남깁니다. |
| 그 밖의 값 | `[수집기 설정 오류]` ERROR 를 남기고 기본 수집기(`cookie`)로 수집합니다(설정 오타로 배치가 멈추지 않게). |

값의 앞뒤 공백·대소문자는 무시하고, 배치를 실행할 때마다 읽습니다. 쿠키 경로가 실패해도 자동으로 폴백으로 바뀌지 않습니다(쿠키 문제가 가려지지 않게 수동 전환만).

- **동작**: 수집 구간·저장 형식·업로드·실패 판정은 쿠키 경로와 같습니다. 지금 - 18시간 ~ 기준 일자 + 24시간(UTC, 양 끝 포함)의 글을 작업 폴더의 `{user}_posts.json` 에 쓰고(글이 있을 때만, 작성 시각 늦은 글부터. 계정 수집을 시작하기 직전에 그 계정의 예전 파일을 지움) GCS `news_data/{base_ymd}/` 에 올리며, 계정 3명 연속 실패·전원 실패·2명 이상인데 합계 0건이면 배치를 멈춥니다(요약하지 않음. 단일 계정 배치는 실패면 멈추고 0건은 정상). 조회기 하나로 모든 계정을 차례로 받아 요청 사이 3~5초 대기가 계정 사이에도 지켜집니다. 계정마다 1쪽부터 최대 5쪽까지 받고, 쪽의 마지막 글이 수집 구간 시작보다 이르면 더 받지 않습니다. 다만 1쪽에서 그 글이 맨 위에 오는 오래된 고정 글일 수 있으면(뒤가 모두 리포스트일 때) 멈추지 않고 다음 쪽을 받습니다. 1쪽 요청이 실패하면 그 계정은 실패이고, 5쪽에 닿거나 2쪽부터 요청 실패·빈 쪽·cursor 되풀이가 나오면 받은 데까지 쓰고 `[폴백 수집 일부]` WARNING 을 남깁니다. 본인 글과 자기 글에 단 답글만 넣고(아래 **받는 글 범위**), 검사에 걸린 글(작성 시각 불일치·글 id 형식 오류 등)·작성 시각을 알 수 없는 글·처리 중 예외가 난 글·같은 글 id 가 내용이 다르게 두 번 나온 글은 그 글만 건너뛰고 WARNING 에 건수와 사유를 남깁니다(본문은 로그에 넣지 않음). 예전 파일을 지우지 못했거나 파일을 쓰지 못한 계정도 실패로 셉니다. 끝에 `수집 결과: … 게시글 합계 N건 (폴백 FxTwitter, 구간 일부만 받은 계정 M명)` 한 줄을 남깁니다.
- **받는 글 범위**: 본인 글과 자기 글에 단 답글(스레드 이어 쓰기. `replying_to.screen_name` 이 수집 계정과 같은 글, 대소문자 무시)을 넣고, 다른 계정에 단 답글·계정 이름을 알 수 없는 답글·리포스트는 뺍니다. 기본 경로(프로필 Posts 탭)가 스레드 이어 쓰기도 받으므로 같은 글 집합에 맞춘 것입니다(2026-12-19 같은 날 7개 계정 비교에서 기본 경로에만 있던 2건이 1초 앞 본인 글의 이어 쓰기로 추정됨. FxTwitter 응답이 남아 있지 않아 답글 여부를 직접 확인하지는 못함). 계정마다 쪽 요약 로그에 `답글 N (그중 자기 답글 M)`, 고르기 요약에 `고른 글 N건 (자기 답글 M건 포함. …)` 을 남깁니다. 과거 일자 수집(`by-profile`)은 지금처럼 자기 답글도 뺍니다.
- **기본 경로와 본문 차이**: 같은 글이어도 `text` 가 글자까지 같지는 않습니다. 폴백은 이모지를 남기고, 기본 경로는 멘션·캐시태그 앞에 줄바꿈이 더 들어갑니다(2026-12-19 두 경로가 모두 받은 9건 비교: 4건 같음, 3건 줄바꿈만 다름, 2건 폴백에만 이모지. `url`·`created_at`·`image_urls`·키 순서는 9건 모두 같음). 요약 누적 파일(`summarized_posts_agg.json`)은 `url` 로 중복을 지우므로 경로를 바꿔도 본문 차이로 같은 글이 두 번 들어가지 않습니다(본문이 다르면 기존 번역·요약을 재사용하지 않고 다시 요약합니다).
- **전환·되돌리기** (사용자 승인 뒤. 배치 시간대 KST 00:40·07:40·11:40·13:40·18:00·19:40·21:40 를 피해서 바꿉니다. 환경 변수를 바꾸면 Cloud Run 새 리비전이 생겨 도는 배치가 끊길 수 있습니다):
  ```bash
  gcloud run services update tech-news-summarize --region=asia-northeast3 --update-env-vars TWEET_COLLECTOR=fxtwitter   # 켜기
  gcloud run services update tech-news-summarize --region=asia-northeast3 --remove-env-vars TWEET_COLLECTOR              # 되돌리기 (쿠키 경로)
  ```
  `cloudbuild.yml` 의 배포 단계는 환경 변수를 지정하지 않으므로, 서비스에 설정한 값은 다음 배포에도 남는 것으로 봅니다(추정). 쿠키 경로로 돌아갈 때는 꼭 되돌립니다.
- **로컬 확인** (실제 FxTwitter 요청을 하므로 사용자 승인 뒤 실행. GCS 에 올리지 않고, `--data-dir` 에 프로젝트 `data/` 자체는 쓸 수 없음): 전환 전에 2~3개 계정을 돌려 같은 시간대의 GCS 일일 파일과 url 을 비교합니다. 종료 코드는 정상 0, 수집 실패 1, 인자 오류 2 입니다. 일일 배치와 달리 `--data-dir` 에 이미 있는 `{user}_posts.json` 을 지우지 않고 글이 1건 이상일 때만 덮어쓰므로, 0건이거나 실패한 계정은 예전 파일이 그대로 남습니다.
  ```bash
  .venv/bin/python src/services/tweet_collector.py --base-ymd 20261219 --usernames semi_journal_jp,mems6934 --data-dir data/tweet_collector_check/20261219
  .venv/bin/python src/services/tweet_collector.py --base-ymd 20261219 --user-list 2nd --data-dir data/tweet_collector_check/20261219_2nd
  ```
- **한계**

| 항목 | 내용 |
|---|---|
| 본문 변환 검증 범위 | D.4 규칙은 일본어 두 계정 80건으로만 검증했다. 영어 계정의 링크·카드, 인용 글, 동영상 글, X Article 은 확인 전이다 |
| 포함 범위 차이 | 로그인 타임라인(Posts 탭)은 리포스트(다른 계정 원글 url)와 고정 글(구간 안일 때)도 포함한다. 폴백은 본인 글과 자기 글에 단 답글만 넣는다(자기 스레드 답글은 2026-12-19 비교 뒤 맞춤). 그래서 리포스트·고정 글이 있는 시간대에는 폴백 쪽 글 수가 적을 수 있다 |
| `with_replies=1` 필수 | 없으면 500(검토 문서 D.3). 답글이 많은 계정은 18시간을 덮는 데 쪽이 더 든다. 5쪽에서 끊기면 그 계정은 일부만 받는다 |
| 제3자 의존 | 개인·커뮤니티 운영 서비스다. 막히면 폴백도 멈추고 대체 경로가 없다(공식 API 는 쓰지 않기로 함) |
| 하루 요청 수 | 배치 한 번 = Σ(계정별 쪽 수). 계정 30명(16 + 14), 평균 1 ~ 2쪽, 트윗 배치 하루 6회(KST 00:40·07:40·11:40·13:40·19:40·21:40, 계정 목록 배분 확인 전)를 두 목록이 나눠 맡는다고 보면 하루 약 90 ~ 180회, 최악(모든 계정 5쪽) 약 450회(추정) |
| 실행 시간 | 계정 16명 × 1 ~ 2쪽 × 3 ~ 5초 ≈ 1 ~ 3분, 최악 16 × 5 × 5초 ≈ 7분(추정). 쿠키 경로는 2026-12-19 19:40 배치(16명, 요약 포함)가 6분 42초였다(`TWEET_HISTORY_COLLECTION_STATUS_20261212.md` 866행). 최악이면 수집만으로 그와 비슷해지므로, `tweet`·`tweet_2nd` 배치의 요청 30분 한도(아래 **배치 실행**)를 생각해 `FALLBACK_MAX_PAGES_PER_USER` 를 5 보다 키우지 않는다 |
| 전환 비용 | Cloud Run 환경 변수를 바꾸면 새 리비전이 생긴다. 배치가 도는 중에 바꾸면 그 배치가 끊길 수 있다(배치 시간대를 피해 바꾼다) |

- **검증 범위**: 2026-12-19 에 저장한 목록 응답(`semi_journal_jp` 6쪽, `mems6934` 2쪽)을 가짜 조회기로 재생해, 기준 일자 20261218(지금 12-18 12:00Z)에 `semi_journal_jp` 1쪽만 요청하고 구간 안 본인 글 4건을 고르며 그중 12-17 글 3건이 정답과 다섯 필드가 같음을 확인했습니다. 실제 FxTwitter 요청으로는 아직 돌려 보지 않았습니다.
- **테스트**: `.venv/bin/python -m pytest tests/test_tweet_collector.py tests/test_main.py -q` (실제로 요청하지 않습니다. `config.json` 이 없어도 실행됩니다)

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
GCS 일자별 누적 파일 `news_data/{yyyymmdd}/summarized_posts_agg.json` 을 일일 배치의 요약 규칙에 맞게 고칩니다. 요약은 일일 배치와 같은 `tweet_summarizer.process_posts()` 로 합니다(`summarize`·`resummarize` 만 모델과 프롬프트 끝의 지시가 다릅니다. 아래). Cloud Run 이 아니라 GCP 리눅스 VM 에서 실행합니다(VM 서비스 계정에 버킷 읽기·쓰기 권한 필요. Gemini 호출이 필요한 실행(`retry-errors`·`summarize`·`resummarize`·`restore-source --execute`)에서만 `config.json` 의 `GEMINI_API_KEY` 가 필요하며, `fix-korean`·`patch` 및 모든 미리보기에는 필요하지 않습니다). 개발 계획서: `doc/plans/DEV_PLAN_TWEET_SUMMARY_BACKFILL_20261216.md`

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
| `summarize` | `--start-ymd`, `--end-ymd`, `--execute`, `--usernames`(기본 `kakashiii111,mems6934,news2082680`) | `news_data/{yyyymmdd}/{user}_posts.json` 에 있고 같은 일자 누적 파일에 url 이 없는 게시글을 요약해 누적 파일 끝에 추가합니다. 일자 안에서는 계정 순서, 파일 안 순서대로 추가합니다. 결과는 용어 자동 교정과 품질 검사를 거칩니다(아래). |
| `resummarize` | `--targets <파일>`(필수), `--execute` | 대상 파일(한 줄에 `yyyymmdd url`, 빈 줄과 `#` 주석 무시, 같은 줄은 한 번만)로 지정한 게시글만 저장된 값을 재사용하지 않고 다시 요약해 그 자리의 `translated_text`·`title`·`summary` 를 바꿉니다. 일자는 파일에서 정해지므로 일자 범위·계정 옵션은 받지 않습니다. |
| `patch` | `--patches <파일>`(필수), `--execute` | 사람이 검토한 수정 목록(UTF-8 JSON 배열, 항목은 `{"ymd", "url", "field", "old", "new"}`)대로 지정한 글의 `translated_text`·`title`·`summary` 중 지정한 필드에서 `old` 부분만 `new` 로 바꿉니다. 다시 요약하지 않으므로 나머지 문장은 그대로이고 Gemini 를 호출하지 않습니다. 일자 범위·계정 옵션은 받지 않습니다. |
| `restore-source` | `--source-dir <폴더>`(필수), `--start-ymd`, `--end-ymd`, `--usernames`(기본: 입력 폴더의 계정 전부), `--reviewed-file <파일>`, `--execute` | 재수집 결과 폴더(`{yyyymmdd}/{user}_posts.json`, 과거 일자 수집기의 `--no-gcs` 결과)의 원문으로 GCS 에 저장된 글의 `text` 를 바꾸고 원문에서 다시 요약합니다. X 자동 번역문(영어)이 원문으로 저장된 일본어 계정 글을 복구하는 데 씁니다(2026-12-18). 일자 범위는 GCS 일자 폴더 기준입니다. `--reviewed-file` 을 주면 그 파일에 url 이 있는 대상 글은 Gemini 대신 사람이 검토한 값을 씁니다. |

- **실행 순서**: `fix-korean` → `retry-errors` → `summarize`. `retry-errors` 는 한국어 정리가 필요한 항목을 건너뛰므로 `fix-korean` 을 먼저 합니다. 각 `--execute` 전에 미리보기로 대상 수를 확인합니다.
- **미리보기**: `--execute` 가 없으면 대상만 세고 GCS 에 쓰지 않습니다. `summarize` 미리보기는 Gemini 를 부르지 않고 예상 호출 수를 셉니다.
- **대상 일자**: 일자 범위(양 끝 포함)를 주지 않으면 전체 일자를 처리합니다. UTC 기준 오늘·어제는 일일 배치가 쓰는 중일 수 있어 항상 제외합니다.
- **실패한 결과는 쓰지 않음**: 세 필드 중 하나라도 실패한 게시글은 추가하거나 바꾸지 않습니다. 누적 파일에 없거나 실패 문구가 남아 있는 것 자체가 "아직 안 함"이므로, 같은 명령을 다시 실행하면 남은 것만 처리합니다.
- **중단**: 요약에 실패했을 때 Gemini 쿨다운이 걸려 있거나, 20건 연속 실패하거나, 종료 신호를 받으면 처리 중인 일자에서 완성한 게시글까지 반영하고 멈춥니다. 같은 게시글들에서 계속 멈추면 `--start-ymd` 를 멈춘 일자로 옮겨 이어갑니다.
- **반영 전 검사**: 명령마다 정해진 변경(한국어 항목의 `translated_text` 비우기 / 실패 값 채우기 / 끝에 추가 / 지정한 항목의 세 필드 바꾸기 / 지정한 필드에 수정 목록 적용)만 있는지 검사하고, 아니면 그 일자는 올리지 않습니다. 읽은 뒤 누적 파일이 바뀌었으면(일일 배치·`tweet_rerun` 과 겹친 경우) 그 일자를 건너뛰며, 다시 실행하면 처리됩니다.
- **모델과 첫 요청의 지시(`summarize`·`resummarize`)**: 두 명령만 `gemini-helium`(생각 수준 `MINIMAL`)을 씁니다(2026-12-22, `tweet_summary_backfill.py` 의 `SUMMARIZE_MODEL`·`SUMMARIZE_THINKING_LEVEL`). 일일 배치와 `retry-errors`·`restore-source` 는 지금 모델(`gemini-3.5-flash-lite`)과 프롬프트 그대로입니다. 이 모델은 "한국어로만 쓰라"는 지시를 글자 그대로 따라 링크를 빼거나 한글로 적고(`산케이닷컴/아티클/202610`) 영문 약어도 한글로 적으므로(`에이아이`), 첫 요청부터 일일 배치의 프롬프트 끝에 그 예외를 영어로 덧붙입니다(`FIRST_REQUEST_INSTRUCTIONS`). 번역에는 웹 주소와 `@계정`을 원문 그대로 옮기고 영문 약어(`AI`, `HBM`, `SK` 등)를 영문으로 두라고, 제목·요약에는 약어와 `@계정`만 적습니다. 한국 언론이 한글로 쓰는 회사·제품·사람 이름은 원문이 영문이어도 한글로 쓰라고 함께 적습니다(`Samsung` → `삼성`, `SK hynix` → `SK하이닉스`). 제목·요약에는 계획·검토·추산·가능성을 확정된 사실로 쓰지 말고, `같은 기간 기준` 같은 조건을 빼지 않으며, 원문에 없는 내용을 더하지 말라고도 적습니다.
  - 원문에 그 표현이 있을 때만 붙는 지시(`first_request_instructions()`): 원문에 가나가 있을 때만 보고, 번역·제목·요약과 다시 요청할 때 모두 붙입니다. 전각 글자는 반각으로 바꿔 찾습니다.
    - `国内`·`国産`·`全国`: 한국 독자가 한국으로 읽지 않게 `일본 내`·`일본산`·`일본 전국`, 다른 나라 안의 일이면 그 나라로 쓰라고 합니다(`国産CPU` → `일본산 CPU`). 어느 나라인지는 그 문장만이 아니라 글 전체를 보고, 회사의 국적이 아니라 일이 벌어지는 곳으로 정하게 합니다. 나라가 이미 적힌 `米国内`·`中国産` 과 `国内総生産`(GDP)에는 붙이지 않습니다.
    - 시기 바로 뒤의 `にも`(`2027年度にも`, `今期中にも`, `年内にも`): 앞으로의 일이면 "~에도"가 아니라 "이르면 ~에"라고 알려 줍니다. `米国にも`·`ほかにも` 처럼 시기가 아닌 말과 `10年にも及ぶ` 같은 기간의 길이에는 붙이지 않습니다. 지난 일(`5月にも…と発表しており`)은 표현만으로 가릴 수 없어 지시가 붙습니다.
- **용어 자동 교정과 품질 검사(`summarize`·`resummarize`)**: 일본어 글을 옮기다 낱말 일부가 일본어로 남은 결과(`라피ダス`, `세라ミック`)를 저장하기 전에 고칩니다(2026-12-22). 일일 배치와 `patch`·`restore-source` 에는 적용하지 않습니다.
  - 흐름: 요약 → 용어 목록과 원문의 금액·약어·링크로 교정 → 품질 검사 → 걸린 필드만 다시 요청(통과한 필드는 그대로 둠) → 다시 교정·검사. 처음 포함 3회까지 합니다.
  - 다시 요청할 때의 지시: 두 번째 요청부터는 첫 요청의 지시 다음에 직전 답이 걸린 사유에 맞는 지시를 더 덧붙입니다(번역되지 않은 일본어였음 / 낱말 일부가 다른 문자로 남음 / 금액이 틀림 / 링크가 빠지거나 바뀜). 금액이 틀렸으면 원문의 금액과 한국어 표기(`1209億ドル = 1,209억 달러`)를, 링크가 빠졌으면 그 링크를 함께 줍니다.
  - 교정 규칙: 원문에 그 용어(일본어 표기, `en` 을 적은 용어는 영문 표기도)가 있고 앞뒤 한글 조각까지 맞을 때만 표준 표기로 바꾸고, 겹친 말(`브ロードコム(브로드コム)과` → `브로드컴과`)과 바로 뒤 조사를 정리합니다. 옆의 한글을 가장 적게 쓰는 용어로 고치므로 옆 낱말은 삼키거나 지우지 않고(`半導体 장비` → `반도체 장비`), 번역에 없던 말도 붙이지 않습니다(예외: 용어의 뒤쪽 일본어만 두 글자 이상 남으면 원문에 있는 용어로 채웁니다. 원문에 `半導体製造装置` 가 있을 때 `반도체 装置` → `반도체 제조 장비`). 어느 용어인지 갈리거나(`도쿄大学`: 도쿄대·도쿄과학대) 뒤에 붙은 한글이 용어의 남은 조각일 수 있으면(`半導体조 장비`) 그대로 둡니다. 괄호 안 원문 병기(`키옥시아(キオクシア)`), 한글이 없는 인용, 링크·`@계정`은 건드리지 않으며, 확실하지 않으면 바꾸지 않습니다.
  - 금액 대조(`src/services/tweet_amount_check.py`, 원문에 가나가 있을 때만): 원문에 값이 같은 금액이 한 통화로만 있고 통화만 다르면 바로 고칩니다(`70兆円` → `70조 원으로` 를 `70조 엔으로`. 달러처럼 받침이 달라지면 조사도 맞춤). 나라 이름 없는 `元` 은 위안·대만달러·홍콩달러 중 무엇인지 알 수 없어 셋 다 맞는 것으로 보고, 이것을 근거로 고치거나 표기를 안내하지는 않습니다(`3000億元` → `3000억 원` 은 다시 요청. `人民元`·`台湾元` 은 분명하므로 고침). 원문의 어떤 금액과도 맞지 않으면 다시 요청합니다(`1209億ドル` → `120억 달러`, 원문에 없는 환산 `54조원`). 마지막 자리에서 반올림하거나 버린 값은 차이가 10% 미만이면 맞는 것으로 봅니다(`1兆4942億` → `1조 5천억`). `수십억 엔`·`10억여 엔` 같은 어림수, `4원계`·`원가`·`원인` 처럼 통화가 아닌 말은 읽지 않고, 원문의 통화 없는 수(`3兆5000億→18兆8400億`)나 읽지 못하는 표기(`$49`, `一兆円`)와 견줘야 하는 금액은 틀렸다고 보지 않습니다. 대조는 "원문 어딘가에 있는 금액인가"만 보므로, 원문의 다른 금액과 뒤바뀐 것은 잡지 못합니다. 어림수의 통화 오류(`数十億円` → `수십억 원`)도 잡지 못합니다.
  - 링크 보존(`src/services/tweet_verbatim_check.py`, 번역에서만, 원문 언어와 관계없이): 원문의 링크(`https://…` 와 `nikkei.com/article/DGXZQO` 처럼 앞부분이 없는 `도메인/경로`)가 번역에 그대로 있는지 봅니다. `Amazon.com`(경로 없음), `3.5/4.0`, `node.js/React` 는 링크로 보지 않습니다. 원문의 끝 줄들이 링크·`…` 뿐이고 번역의 나머지 줄 수가 원문과 같으면, 빠지거나 한글로 바뀐 끝 줄을 원문 줄로 바로 되살립니다. 줄 수가 다르거나 링크가 글 중간에 있으면 고치지 않고 다시 요청합니다. 원문이 링크뿐인 글은 링크만 그대로 옮긴 번역을 맞는 것으로 봅니다(`non_korean` 으로 걸지 않음).
  - 약어(같은 파일, 원문에 가나가 있을 때만): 원문의 영문 약어를 한 글자씩 읽어 적은 것(`에이아이가` → `AI가`, `에스케이하이닉스` → `SK하이닉스`)을 원문 표기로 고칩니다. 읽기가 네 글자 이상이고 낱말의 처음부터 정확히 맞을 때만 고치며, 다른 낱말의 일부(`오픈에이아이`), 값에 영문 약어가 함께 있는 것(`에이엠디(AMD)`), 짧은 읽기(`이유` = EU, `아이디` = ID)는 그대로 둡니다.
  - 품질 검사: 한국어가 아님(`non_korean`), 다른 문자가 섞임(`mixed_script`), 인용·머리글 안에 일본어가 남음(`untranslated_quote`: `【…】`·따옴표 한 구간에 한글과 가나가 함께 있거나, 줄 처음의 머리글이 일본어뿐임), 일본어가 남음(`japanese_leftover`: 원문에 가나가 있을 때만 봄. 가나가 있거나 한자가 2글자 이상 이어짐), 원문과 맞지 않는 금액(`amount_mismatch`: 위의 금액 대조), 원문의 링크가 빠지거나 바뀜(`link_changed`: 번역만). 사유가 여럿이면 앞에 적은 것을 씁니다. 괄호 안 병기, 한글이 없는 인용(`'はる'`), 한 글자 한자 약칭(`美`, `日`)은 걸지 않습니다.
  - 끝까지 걸리면: `summarize` 는 가장 적게 걸린 값을 저장하고 보고서의 `quality_flagged` 에 남깁니다(종료 코드는 바꾸지 않음). 한국어가 아닌 값이 가장 나쁘고, 다음은 링크를 뺀 걸린 곳 수, 그다음이 빠진 링크 수입니다. 링크만 빠진 값은 금액이 틀리거나 낱말이 깨진 값보다 항상 먼저 고릅니다. 이 글들은 `reports/{YYYYmmdd_HHMMSS}_summarize_targets.txt` 로도 남으므로 `resummarize --targets` 에 그대로 넣거나, 보고서를 보고 `patch` 로 고칩니다. `resummarize` 는 쓰지 않고 기존 값을 둡니다.
  - 용어 목록: `src/services/tweet_terms_ja_ko.json`(UTF-8, 한 줄에 용어 하나). `ja`(일본어 표기들)와 `ko`(표준 표기)는 필수이고, `variants`(같은 용어의 다른 한국어 표기. 깨진 조각을 맞출 때만 씀), `en`(원문의 영문 표기. 원문에 이것만 있어도 용어가 있는 것으로 봄), `unify`(원문에 용어가 있으면 깨지지 않았어도 표준 표기로 통일할 표기)는 선택입니다. `en`·`unify` 는 지금 Rapidus 에만 적었습니다(`라피다스`·`라피두스`·`래피더스` 등 → `라피더스`). 일본어 표기로 찾을 수 없는 깨진 모양(`반导체`, `엔비디亚`)은 `broken_shapes` 에 정확한 모양으로 넣습니다(용어로 고치지 못한 곳에만 적용). 뜻이 문맥에 따라 갈리는 낱말과 다른 낱말의 일부가 되는 짧은 낱말은 넣지 마세요. 고친 뒤 `tests/test_tweet_term_fix.py` 를 실행합니다. 형식이 잘못되면 두 명령은 GCS 에 접속하기 전에 멈춥니다(종료 코드 2).
  - 보고서: 쓴 모델과 생각 수준(`model`, `thinking_level`. 시작 로그에도 남음), `auto_fixes`(용어·통화·링크·약어 교정. 일자·url·필드와 고친 낱말 주변의 이전·이후)와 건수 `auto_fix_count`, 다시 요청한 횟수 `retries`, (`summarize`) `quality_flagged`·`flagged_targets_file`. 올리지 못한 일자의 내역은 넣지 않습니다. `rejected_attempts` 에는 품질 검사에 걸린 시도마다 몇 번째였는지와 필드별 사유가 남습니다(다시 요청해 통과한 글과 올리지 못한 글도 포함).
- **`resummarize` 주의점**: 요약 필드 중 하나라도 한국어가 아닌 것으로 보이면(링크·`@`·`#`·`$티커`를 뺀 글자 중 가나·한자가 한글보다 많거나, 한글 없이 글자가 있음) 그 필드를 처음 포함 3회까지 다시 요청하고, 그래도 한국어가 아니면 쓰지 않고 기존 값을 둡니다. 고유명사만으로 된 결과처럼 한글이 없는 정상 결과도 실패로 남으니 실행 보고서의 `rejected` 값을 보고 판단합니다. 값 전체는 한국어여도 단어 일부가 다른 문자로 깨진 결과(`도쿄일렉ตร론`, `블룸버グ`, `전자显미경`, `네ocloud들은` 처럼 한글 바로 뒤에 붙은 가나·한자·로마자 소문자, 원문에 없는 문자 체계나 괄호·따옴표 밖의 한자어)도 원문과 대조해(전각과 반각은 같은 글자로 봄. 원문 `３ｐｐｍ` 과 `ppm`) 같은 방식으로 다시 시도하고, 끝내 섞이면 사유 `mixed_script` 로 남기며 걸린 글자는 로그와 실행 보고서의 `mixed_script` 에 남습니다. 누적 파일에 없거나 같은 url 이 둘 이상인 대상, 처리 제외 일자(UTC 오늘·어제), 한국어 원문, 15자 미만 글, 요약 실패는 실패로 남기고(종료 코드 1) 같은 일자의 나머지 대상은 반영합니다. 실행 보고서에는 바꾼 글의 이전 값과 새 값(`changed` 의 `old`·`new`)이 남고, 요약을 시도했지만 쓰지 않은 글은 이전 값(`failed` 의 `old`)이, 그중 결과가 있던 글은 그 결과(`rejected`)도 남습니다. 같은 파일로 다시 실행하면 이미 고친 글까지 모두 다시 요약해 값을 바꿉니다. 실패한 글만 다시 하거나 중단된 뒤 이어서 할 때는 실행 보고서의 `failed`·`pending` 에 있는 글만 남긴 대상 파일을 쓰세요.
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
  - 다시 요약(누적 파일): 저장된 요약 필드를 뺀 원문으로 일일 배치와 같은 `process_posts()` 를 부릅니다. 결과에 `title`·`summary` 가 있으면(원문이 제목·요약 대상) `translated_text`·`title`·`summary` 를 모두 바꾸고, 없으면 `translated_text` 만 바꾸며 저장된 `title`·`summary` 는 값과 키를 그대로 둡니다(사용자 결정, 2026-12-18. 일일 배치 규칙과 다름). 저장된 글에 없던 요약 필드는 기존 키 뒤에 붙습니다. 새 값은 품질 검사(`non_korean`, `mixed_script`)를 거치고 걸리면 처음 포함 3회까지 다시 요약합니다. 다시 만든 필드에 일본어가 남은 결과(가나가 한 글자라도 있거나 한자가 2글자 이상 이어짐)도 걸러 같은 방식으로 다시 시도하고, 끝내 남으면 사유 `japanese_leftover` 와 걸린 조각(실행 보고서 `failed` 의 `japanese_leftover`)을 남깁니다. 링크·`@`·`#`·`$티커`와 괄호·따옴표 안(`키옥시아(キオクシア)`, `「半導体」`), 한 글자 한자(`美`, `中`)는 세지 않습니다. 원문이 모두 일본어라 원문에 있는 낱말을 통과시키는 기존 검사만으로는 번역되지 않은 일본어를 거르지 못하기 때문입니다(`patch` 에는 적용하지 않음). 유지하는 `title`·`summary` 는 검사하지 않습니다. 요약에 실패하거나 끝내 걸린 글은 `text` 도 바꾸지 않습니다(본문과 번역이 어긋나지 않도록). 같은 글이 뒤 일자 폴더에 또 있으면 앞 일자에서 만든 값을 그대로 씁니다(`changed` 의 `reused`).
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
- **테스트**: `.venv/bin/python -m pytest tests/test_tweet_summary_backfill.py tests/test_tweet_term_fix.py tests/test_tweet_amount_check.py tests/test_tweet_verbatim_check.py -q` (Gemini 와 GCS 를 실제로 호출하지 않습니다).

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
| `--upload-only` | 없음 | 쿠키를 내려받지 않고 브라우저를 띄우지 않으며 검색하지 않습니다(아래 "로그인 없는 업로드"). `--execute` 가 없으면 GCS 를 쓰지 않는 업로드 미리보기입니다. `--no-gcs`·`--local-cookies` 와 함께 쓸 수 없습니다(종료 코드 1). |
| `--work-dir` | `data/tweet_history` | 상태 파일(`state/{username}.json`)과 로컬 수집 결과(`{yyyymmdd}/{username}_posts.json`)를 읽고 쓰는 작업 폴더. 모든 모드에서 쓸 수 있고, 이미 있는 폴더여야 합니다(없으면 종료 코드 1). 실행 스크립트의 잠금 파일·로그는 이 값과 관계없이 `data/tweet_history` 에 남습니다. |
| `--max-minutes` | 없음 | 실행 시간 한도(분). 넘으면 처리 중이던 유저·일자까지 저장하고 끝냅니다. |
| `--delay-min`, `--delay-max` | 4초, 8초 | 검색 화면 사이 대기 시간 |

- **수집 방식**: 유저·일자마다 검색 화면(`from:{유저} since:{일자} until:{다음 일자}`, 최신순)을 열어 끝까지 스크롤합니다. 검색 결과에는 다음 일자의 글과 다른 유저의 글(리포스트로 추정)이 섞여 나오므로, 작성 시각이 그 일자(UTC)이고 작성자가 그 유저인 게시글만 저장합니다. 리포스트는 저장하지 않습니다.
- **미리보기**: `--execute` 가 없으면 로컬에만 저장하고, GCS 의 같은 유저·일자 파일과 url 을 비교한 건수(공통·검색에만·기존 파일에만)를 로그로 남깁니다.
- **반영**: `--execute` 를 주면 일일 수집과 같은 위치인 `gs://gcs-private-pjt-data/news_data/{yyyymmdd}/{username}_posts.json` 에 올립니다. 같은 파일이 이미 있으면 기본(`skip`)은 검색하지 않고 건너뛰며, `--on-exists merge` 는 기존 항목을 그대로 둔 채 없는 url 만 추가합니다.
- **상태와 다시 실행**: 유저·일자마다 `ok`(1건 이상 수집), `empty`(게시글 없음), `incomplete`(스크롤 한도 30회에 닿음, 저장하지 않음), `error` 를 상태 파일에 기록합니다. 같은 명령을 다시 실행하면 `ok`·`empty` 는 건너뛰고 `incomplete`·`error` 만 다시 수집합니다. 미리보기로 수집한 건은 `--execute` 로 다시 실행하면 다시 검색하지 않고 로컬 파일을 올립니다.
- **로그인 없는 업로드 (`--upload-only`)**: `--upload-only` 가 없으면 상태 기록이 없거나 다시 수집할 건이 하나라도 있을 때 미리보기·`--no-gcs` 도 그 건을 검색하려고 쿠키 로그인을 합니다. `--upload-only` 는 쿠키 로그인 없이 이미 있는 로컬 파일만 GCS 에 올립니다. `tweet_source_fetch.py by-profile` 의 출력 폴더(다 받은 날만 `ok`·`empty`, GCS `none` 으로 적힘)를 `--work-dir` 로 주어 `./scripts/run_tweet_scrapper_history.sh --usernames semi_journal_jp --start-ymd 20260101 --end-ymd 20261128 --upload-only --work-dir <출력 폴더>` 로 먼저 미리보기(GCS 를 읽거나 쓰지 않고 올릴 건·받지 못할 건만 로그로 남김)한 뒤 `--execute` 를 붙여 올립니다. 상태가 `ok` 이고 로컬 파일이 있으며 GCS `none`(`--on-exists merge` 이면 `skipped` 도)인 건만 위 "반영" 과 같은 규칙으로 올리고 상태의 GCS 값을 바꿉니다(`source` 같은 다른 키는 남김). 수집이 필요한 건은 검색하지 않고 받지 못함으로 세어 요약 로그 끝에 `받지 못함 N건 (상태 없음 a, 미완료 b, 답글 설정 다름 c, 로컬 파일 없음 d)` 로 남기며(미리보기는 뒤에 `올릴 건 M건`), 상태 파일에는 적지 않습니다. 종료 코드는 종료 신호나 GCS 반영 실패가 있으면 1, 그 밖에는 0 입니다(받지 못한 건은 WARNING 만). `--usernames` 는 `by-profile` 의 `--user` 와 같은 대소문자 표기로 줍니다.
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
X 자동 번역 때문에 영어 본문으로 저장된 일본어 계정 글을 원문으로 바꾸려고, FxTwitter 공개 API(`https://api.fxtwitter.com/2/status/<글 id>`)로 글을 받아 `restore-source` 의 입력 폴더 형식(`{yyyymmdd}/{user}_posts.json`)으로 저장합니다. **`by-url`·`by-profile` 은 X(x.com)에 접속하지 않고, `verify-screen` 만 로그인하지 않은 브라우저로 X 글 화면을 엽니다. 세 하위 명령 모두 로그인·쿠키 파일을 쓰지 않고 GCS 에 쓰지 않습니다**(`config.json` 도 읽지 않음). 과거 일자 재적재에 쿠키 로그인을 쓰지 않기로 해(2026-12-19) 만든 경로입니다. 검토 문서: `doc/analysis/REVIEW_TWEET_RECOLLECT_WITHOUT_LOGIN_20261219.md`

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
- **테스트**: `.venv/bin/python -m pytest tests/test_tweet_source_fetch.py -q` (실제로 요청하지 않습니다)

### 계정 글 목록으로 기간 글 받기 (`by-profile`)
URL 을 모르는 과거 글(예: GCS 에 없는 기간)을 받으려고, FxTwitter 계정 글 목록(`https://api.fxtwitter.com/2/profile/<계정>/statuses?with_replies=1`)을 `cursor.bottom` 으로 넘겨 가며 지정 기간(UTC)의 본인 글을 `by-url` 과 같은 형식으로 저장합니다. `by-url` 과 같이 X 접속·로그인·쿠키·GCS 쓰기가 없고, 요청에는 쿼리 `with_replies=1`(없으면 HTTP 500)과 2쪽부터의 `cursor` 만 붙입니다. 빠짐없이 받은 날만 과거 일자 수집기 상태 파일 형식으로 적어, 과거 일자 수집기의 로그인 없는 업로드(`tweet_scrapper_history.py --upload-only --work-dir <출력 폴더>`, 위 "로그인 없는 업로드")가 그 날만 올릴 수 있게 합니다. 개발 계획서: `doc/plans/DEV_PLAN_TWEET_NOLOGIN_COLLECT_20261219.md`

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

### 로그인 없는 글 화면으로 표본 대조 (`verify-screen`)
FxTwitter 는 제3자 서비스라, `by-url`·`by-profile` 로 받은 본문이 X 의 실제 화면과 같은지 **소수 표본으로만** 확인하려고 만든 명령입니다. 표본 URL 을 쿠키 없는 새 임시 프로필(`--user-data-dir`, 닫을 때 지움)의 headless Chrome 으로 X 글 화면(`https://x.com/<계정>/status/<id>`)에서 열고, 화면의 본문·사진을 저장 형식으로 바꿔 `--source-dir` 의 저장 글과 비교합니다. **이 하위 명령만 X 에 접속합니다**(로그인·쿠키 파일·GCS 쓰기는 없음). 수집 경로로 쓰지 않습니다(사용자 결정 2026-12-19). 화면 읽기·브라우저·대조는 `src/services/tweet_screen_verify.py` 에 있고, 이 모듈은 로그인 수집기·과거 일자 수집기·GCS 모듈을 import 하지 않으며 `verify-screen` 을 실행할 때만 읽힙니다. 개발 계획서: `doc/plans/DEV_PLAN_TWEET_NOLOGIN_COLLECT_20261219.md` 3.3절

```bash
OUT=data/tweet_source_fetch/profile_semi_journal_jp_2026
./scripts/run_tweet_source_fetch.sh verify-screen --urls-file data/tweet_source_fetch/screen_samples_2026.txt --source-dir $OUT             # 미리보기 (브라우저 없음)
./scripts/run_tweet_source_fetch.sh verify-screen --urls-file data/tweet_source_fetch/screen_samples_2026.txt --source-dir $OUT --execute   # 화면 열어 대조
```

| 옵션 | 기본값 | 내용 |
|---|---|---|
| `--urls-file` | 필수 | `by-url` 과 같은 URL 파일. **10건을 넘으면 인자 오류**(종료 코드 2)이고 형식이 잘못된 줄이 있어도 인자 오류입니다. |
| `--source-dir` | 필수 | 저장 본문을 찾을 `by-url`·`by-profile` 출력 폴더. 없는 폴더는 인자 오류입니다. 보고서와 `--save-html` 화면을 이 폴더 안에 씁니다. |
| `--execute` | 없음 | 화면을 열어 대조합니다. 없으면 미리보기(브라우저를 띄우지 않고 아무것도 쓰지 않음. 표본별로 저장 본문을 찾았는지, 답글이라 건너뛸지, 지금이 배치 시간대인지를 로그로만 보여 줌, 종료 코드 0)입니다. |
| `--lang` | `en-US` | 브라우저 언어(`--lang`, `intl.accept_languages`). 언어 코드 형식(예: `ko-KR`)이 아니면 인자 오류입니다. |
| `--delay-min`, `--delay-max` | 20초, 30초 | 화면 사이 무작위 대기. `--delay-min` 은 20초보다 작게 줄 수 없고 `--delay-max` 는 3600초(실수로 몇 시간·며칠을 자는 실행 방지)보다 크게 줄 수 없습니다. 두 값은 유한한 수여야 하며(`nan`·`inf` 불가) 어기면 미리보기에서도 인자 오류(종료 코드 2)로 화면을 열기 전에 끝납니다. 첫 화면 전에는 기다리지 않습니다. |
| `--save-html` | 없음 | 연 화면을 `{source-dir}/screens/{글 id}.html` 로 저장합니다(사람이 볼 때. 글 본문이 들어 있음). UTF-8 로 쓸 수 없는 글자는 `\ud800` 같은 표기로 바꿔 저장하고, 저장에 실패하면 경고만 남기고 대조는 계속합니다(보고서 `saved_html` 은 저장에 성공했을 때만 경로가 적힘). |

- **표본 읽기**: 글 id 로 계산한 UTC 날짜 폴더의 `{user}_posts.json` 에서 같은 id 의 글을 찾습니다(파일 이름의 계정은 대소문자 무시. `by-url` 은 응답 표기, `by-profile` 은 `--user` 표기로 쓰기 때문). 답글 여부는 `raw/{글 id}.json` 또는 `profile/*/pages/*.json` 의 `replying_to` 로 판정합니다(원본이 없으면 모름으로 두고 엽니다). 저장 글이 없으면 `not_in_source`, 답글이면 `skipped_reply` 로 화면을 열지 않습니다(답글 화면은 원글이 위에 나와 이 규칙으로 대조할 수 없음).
- **화면 읽기 규칙**(2026-12-19 에 로그인 없이 연 화면 HTML 7건으로 정함): 본문은 `<html>` 을 뺀 첫 `lang` 속성 요소의 글자(`<br>` 은 줄바꿈), 사진은 본문 요소 뒤부터 본문의 부모가 닫히거나 다음 `lang` 요소·인용 글 틀이 열리는 곳까지의 `pbs.twimg.com/media/` 이미지입니다. 사진·동영상이 없으면 본문 끝 링크(카드로 보이는 링크)를 지우고, `…` 로 끝나는 링크 표시는 `…` 앞에서 줄을 바꾸고, `U+200B` 와 끝 공백을 지워 저장 형식 본문과 글자 단위로 비교합니다. 사진은 키 목록(순서 포함)을 비교합니다. 저장 HTML 7건에서 FxTwitter 변환과 7/7, 정답이 있는 5건과 5/5, 사진 키 7/7 이 같았습니다.
- **멈춤**(남은 표본은 열지 않고 `pending`, 자동으로 다시 시도하지 않음): 로그인 화면으로 넘어감(`login_wall`), 캡차(`captcha`), 기다린 뒤에도 본문 없음(`no_body`: 빈 화면·삭제된 글·오류 화면), 다른 글의 화면(`wrong_page`, canonical 기준), 번역문 표시 화면(`translated`, "Show original" 등), 브라우저 오류(`browser_error`), 종료 신호(`signal`). 이런 화면이 나오면 시간을 두고 사용자에게 알립니다.
- **배치 시간대 차단**: 시작할 때와 매 화면을 열기 직전에 일일 배치 시간대(KST 00:40·07:40·11:40·13:40·18:00·19:40·21:40 의 5분 전 ~ 20분 뒤)인지 확인하고, 시간대이면 브라우저를 띄우지 않고 멈춥니다(`batch_window`, 종료 코드 1). 경고가 아니라 차단이며 끄는 옵션은 없습니다. 표본 상한 10건과 대기 하한 20초도 옵션으로 풀 수 없습니다.
- **보고서**: `{source-dir}/reports/{UTC 시각}_verify-screen.json`(같은 이름이 있으면 `_2_` …). 표본마다 `result`(`same` 같음 / `text_different` 본문 다름 / `photos_different` 사진만 다름 / `not_in_source` / `skipped_reply` / `stopped` 중단, `stop_reason` 에 사유 / `pending` 미처리), `stored_file`, `is_reply`, `current_url`, `screen_length`·`stored_length`(글자 수), `first_diff`(첫 다른 위치)와 그 위치의 글자 한 개(`screen_char`·`stored_char`, `repr`), 사진 수·`photos_same` 이 남고, `totals`, `stop_reason`, `batch_window`, `exit_code` 가 남습니다. **보고서와 로그에는 글 본문을 넣지 않습니다**(다르면 `--save-html` 로 화면을 저장해 사람이 봅니다).
- **종료 코드**: 대조한 표본이 모두 `same` 이면 0. 본문·사진 다름, 멈춤(배치 시간대 포함), 미처리, `not_in_source` 가 하나라도 있으면 1. `skipped_reply` 는 반영하지 않습니다. 미리보기는 0, 인자 오류는 2 입니다.
- **확인 범위**: 화면 읽기 규칙은 저장 HTML 7건(일본어 두 계정, 영어·한국어 화면)으로만 확인했고, 실행부는 가짜 브라우저로만 시험했습니다(실제 브라우저로는 아직 실행하지 않음). 동영상 글·이모지 표시·삭제된 글·로그인 벽·캡차 화면의 실제 모양은 확인 전입니다.
- **테스트**: `.venv/bin/python -m pytest tests/test_tweet_screen_verify.py tests/test_tweet_source_fetch.py -q` (브라우저를 띄우지 않고 x.com 에 접속하지 않습니다)

## 트위터 단건 URL 일회성 수집·번역·요약 및 GCS 반영 (수동 실행)
특정 트위터(X) 게시글 URL 을 입력받아 로그인·쿠키·브라우저 없이 FxTwitter 공개 API 로 원문·메타데이터·사진 URL 을 수집하고, 일일 배치(`tweet_summarizer.py`)와 동일한 길이·언어 기준으로 한국어 번역 및 제목·3줄 요약을 수행한 뒤 **1차 데이터(`{계정명}_posts.json`)** 와 **2차 누적 데이터(`summarized_posts_agg.json`)** 를 로컬과 운영 GCS(`gs://gcs-private-pjt-data/news_data/{yyyymmdd}/`)에 안전하게 반영합니다. (`summarized_posts.json` 메일용 파일은 수정하지 않습니다. 마크다운 저장 없음.) 개발 계획서: `doc/plans/DEV_PLAN_TWEET_URL_SUMMARIZER_20261222.md`

```bash
# 1) 드라이 런 (명시적 --dry-run 또는 플래그 생략 모두 동일: 읽기 전용 계획 확인, 쓰기·FxTwitter·Gemini 0회)
./scripts/run_tweet_url_summarizer.sh --dry-run "https://x.com/semi_journal_jp/status/2128601723086491815"

# 2) 로컬에서만 수집·번역·요약 확인 (GCS 미접근, 로컬 {user}_posts.json·summarized_posts_agg.json 저장)
./scripts/run_tweet_url_summarizer.sh --local-only "https://x.com/semi_journal_jp/status/2128601723086491815"

# 3) 운영 GCS 반영 실행 (1차 {user}_posts.json + 2차 summarized_posts_agg.json 안전 반영)
./scripts/run_tweet_url_summarizer.sh --execute "https://x.com/semi_journal_jp/status/2128601723086491815"

# 4) 이미 GCS 에 있는 글을 다시 수집·요약해 제자리 교체
./scripts/run_tweet_url_summarizer.sh --execute --on-exists replace --refetch "https://x.com/user/status/1234567890"

# 5) 여러 URL 파일 입력 + JSON 표준 출력 (진행 로그는 stderr 로 분리)
./scripts/run_tweet_url_summarizer.sh --urls-file data/tweet_one_shot/urls.txt --dry-run --format json
```

| 옵션 | 기본값 | 내용 |
|---|---|---|
| `urls` / `--urls-file` | 둘 중 하나 필수 | 처리할 트위터(X) 글 URL (`x.com`·`twitter.com`·`/photo/N`·`/video/N`·`/i/web/status/<id>` 허용). 같은 글 id 는 첫 등장 순서를 유지해 중복 제거하고, 서로 다른 계정 충돌은 종료 코드 2 로 거부합니다. |
| `--dry-run` / `--local-only` / `--execute` | `--dry-run` | 상호 배타 실행 모드. `--dry-run`(기본)은 GCS 읽기 전용 상태 확인만 수행(FxTwitter·Gemini·쓰기 0회), `--local-only` 는 GCS 에 접근하지 않고 로컬 1차/2차 저장·출력만 수행, `--execute` 는 운영 GCS 1차·2차 반영 및 보고서 저장을 수행합니다. |
| `--on-exists` | `skip` | GCS 에 같은 글(`url` 또는 `post_id`)이 이미 있을 때 건너뛰기(`skip`, 1차·2차 모두 있으면 Gemini 0회) 또는 제자리 교체(`replace`, 중복 2건 이상이면 거부). |
| `--mode` | `quality` | `quality`(기본: `gemini-helium`·`MINIMAL` + 용어·금액·링크·약어 자동 교정·품질 검사·최대 3회 재요청) 또는 `daily`(`gemini-3.5-flash-lite`, 일일 배치 동일). |
| `--allow-flagged` | 꺼짐 | `quality` 모드 3회 시도 후에도 품질 경고가 남은 결과를 GCS 에 반영 허용합니다(기본은 로컬에만 저장하고 GCS 차단). |
| `--refetch` | 꺼짐 | `raw/{post_id}.json` 캐시를 무시하고 FxTwitter 에 다시 요청합니다. |
| `--work-dir` | `data/tweet_one_shot` | 로컬 1차/2차 JSON·`raw/`·`reports/` 저장 폴더. 프로젝트 루트 `data/` 자체와 `data/tweet_history`·`data/backfill_summary`·`data/backfill_image_urls`(및 하위)는 종료 코드 2 로 거부합니다. |
| `--format` | `text` | 표준 출력(`stdout`) 형식 (`text` 또는 `json`). 모든 진행 로그와 래퍼 안내는 `stderr` 로 분리됩니다. |
| `--max-requests` / `--delay-min` / `--delay-max` / `--timeout` | `20` / `3.0` / `5.0` / `15` | FxTwitter 요청 상한, 다건 요청 간 무작위 대기(하한 3초), 요청 타임아웃(초). |
| `--quiet` | 꺼짐 | 진행 INFO 로그를 생략하고 경고·오류만 `stderr` 로 출력합니다. |

- **요약 길이·언어 기준**: 일일 배치(`tweet_summarizer.py`)와 동일합니다(`>=250자` 비한국어는 번역·제목·3줄요약 / 한국어는 `translated_text=""`·제목·3줄요약, `15~249자` 비한국어는 번역만 / 한국어는 `translated_text=""`, `<15자` 생략).
- **GCS 안전장치 6종**: `--execute` 필수, 최초 원본 서버 측 백업(`news_data_backup/url_summarizer/{yyyymmdd}/`, 이미 있으면 보존), `if_generation_match` 조건부 쓰기(신규 `0` / 기존 `generation`), 반영 전 불변 검사·직렬화 왕복 검증·대소문자 충돌 파일(`case_conflict`) 및 파손 JSON 차단, UTC 오늘·어제 일자의 KST 일일 배치 시간대(`batch_window_at`) `--execute` 차단(과거 일자는 허용), 요약 완료 검증 후 1차→2차 순차 반영(2차 실패 뒤 재실행 시 1차 `already_exists` 멱등성).
- **백업과 되돌리기**:
  - 기존 파일에 추가·교체한 경우: `gs://gcs-private-pjt-data/news_data_backup/url_summarizer/{yyyymmdd}/` 의 원본(`{user}_posts.json`, `summarized_posts_agg.json`)을 `news_data/{yyyymmdd}/` 로 복사해 복원합니다.
  - 신규 생성한 파일인 경우: 실행 보고서(`data/tweet_one_shot/reports/{UTC 시각}_url_summarizer.json`)의 `primary_action`/`agg_action: "created"` 기록을 보고 해당 객체만 삭제합니다.
- **일일 배치 및 `tech_news_search` 주의 사항**:
  - 일일 배치 대상 계정(30개)의 UTC 오늘·어제 일자 `{user}_posts.json` 은 다음 일일 배치 실행 시 덮어쓰일 수 있으나, `summarized_posts_agg.json` 은 일일 요약기가 기존 누적 파일과 병합·재사용하므로 유지됩니다.
  - 일일 배치 대상 밖 계정(일회성 외부 계정)은 일일 배치가 건드리지 않으며, 추후 `tech_news_search` 동기화 시 `extra` 그룹으로 자동 색인됩니다(12개월 롤링 하한일 이전 과거 글은 검색 DB 동기화 시 롤링 정책 대상일 수 있음).
- **테스트**: `.venv/bin/python -m pytest tests/test_tweet_url_summarizer.py -q` (FxTwitter·Gemini·GCS 에 실제로 접속하지 않으며 `config.json` 이 없어도 실행됩니다)

## 배치 실행 (POST /execute-batch)
요청 본문: `{"batch_type": "<type>", "params": {...}}` — 실행 방식은 `batch_type` 에 따라 다릅니다. **끝난 뒤 응답**은 배치를 끝까지 돌린 뒤 결과를 돌려주고, **응답 뒤 백그라운드**는 바로 200(빈 본문)을 돌려준 뒤 배치를 실행합니다.

| batch_type | params | 실행 방식 | 내용 |
|---|---|---|---|
| `news` | - | 끝난 뒤 응답 | 뉴스 수집(ZDNet/디일렉/ETNEWS) → GCS 업로드 → 요약 (메일 발송은 임시 중단) |
| `tweet` | - | 끝난 뒤 응답 | `TARGET_USERNAMES` 게시글 수집 → 번역/요약 |
| `tweet_2nd` | - | 끝난 뒤 응답 | `TARGET_USERNAMES_2ND` 게시글 수집 → 번역/요약 |
| `tweet_rerun` | `base_ymd` | 응답 뒤 백그라운드 | `TARGET_USERNAMES`·`TARGET_USERNAMES_2ND` 중 해당 일자 GCS 에 posts.json 이 있는 사용자만 내려받아 번역/요약 재실행 (이미 요약된 게시글은 재사용하므로 남은 것만 요약) |
| `tweet_single_user` | `base_ymd`, `tweet_username` | 응답 뒤 백그라운드 | 한 사용자의 게시글만 수집 |
| `tweet_daily_dup` | `base_ymd`, `mode`(`default`/`mix`) | 응답 뒤 백그라운드 | 일자별 중복 정리 후 Tweet 요약 메일 발송 (일일 보고서 용도였으나 `tech_news_search` 로 대체돼 정기 스케줄을 쓰지 않음) |

- **`params`**:
  - `news`·`tweet`·`tweet_2nd`: 받는 값이 없습니다. 생략하거나 `{}` 로 보내며, 정의되지 않은 키가 있으면 422 입니다.
  - `tweet_rerun`·`tweet_single_user`·`tweet_daily_dup`: 내용을 검증하지 않으므로 키 이름을 잘못 써도 조용히 무시됩니다. `tweet_single_user` 에서 `tweet_username` 을 빼면 1차 목록(`TARGET_USERNAMES`) 전체를 수집합니다.

| 경우 | 코드 | 본문 |
|---|---|---|
| `news`·`tweet`·`tweet_2nd`: 배치가 끝까지 돎 | 200 | `{"batch_type": "tweet", "status": "completed", "elapsed_sec": 463.2}` |
| `news`·`tweet`·`tweet_2nd`: 배치 실패 | 500 | `{"batch_type": "tweet", "status": "failed", "elapsed_sec": 12.3, "error": "SystemExit: 1"}` |
| `tweet_rerun`·`tweet_single_user`·`tweet_daily_dup` | 200 | 빈 본문 |
| 요청 검증 실패 | 422 | FastAPI 기본 `{"detail": [...]}` |

- **200 의 뜻**: `news`·`tweet`·`tweet_2nd` 의 200 은 배치가 끝까지 돌았다는 뜻이고, 모든 계정·기사가 성공했다는 뜻은 아닙니다(일부 계정 수집 실패 등은 200). `tweet_rerun`·`tweet_single_user`·`tweet_daily_dup` 은 배치의 성공 여부를 응답으로 알 수 없습니다.
- **500 이 되는 경우**: 예외, 서비스의 `sys.exit(1)`, `tweet`·`tweet_2nd` 의 쿠키 파일 내려받기 실패. `error` 는 예외 이름과 메시지의 앞 200자이고, 전체 traceback 은 로그에만 남습니다.
- **422 가 되는 경우**: 모르는 `batch_type`(예전의 204 가 아님. 대문자나 앞뒤 공백이 있어도 다른 값으로 봄), `batch_type` 없음, `news`·`tweet`·`tweet_2nd` 의 정의되지 않은 키, `params` 가 객체가 아님(6종 모두), 본문이 객체가 아니거나 깨진 JSON·빈 본문, JSON 이 아닌 `Content-Type`. 드물게 UTF-8 이 아닌 바이트처럼 읽을 수 없는 본문은 400, 응답에 되돌려 적을 수 없는 값(`NaN` 등)이 든 거절 본문은 500 이 됩니다. 어느 경우든 배치는 실행되지 않습니다.
- **시간 한도**: `news`·`tweet`·`tweet_2nd` 는 요청 30분(Cloud Run 요청 타임아웃 1800초, Cloud Scheduler 응답 대기 1800초) 안에 끝나야 합니다. `tweet_rerun`·`tweet_single_user`·`tweet_daily_dup` 은 응답 뒤 약 15분의 유휴 인스턴스 한계를 받습니다. 실적 시즌에는 트윗 게시글이 늘어 배치가 길어집니다.
- **로그**: `news`·`tweet`·`tweet_2nd` 는 끝날 때 `[배치 종료] batch_type=… status=completed elapsed=…s`(INFO) 또는 `[배치 실패] …`(ERROR) 한 줄이 남습니다.
- **수동 호출**: `Content-Type: application/json` 헤더와 `--max-time 1800` 을 붙입니다. 서비스는 인증된 호출만 받으므로 호출 권한(`roles/run.invoker`)이 있는 계정의 ID 토큰을 `Authorization` 헤더로 보냅니다(지금은 Cloud Scheduler 용 서비스 계정에만 호출 권한이 있습니다). `news`·`tweet`·`tweet_2nd` 는 배치가 끝날 때 응답이 옵니다. 호출 쪽이 먼저 끊어도 배치는 끝까지 돌지만, 끊긴 순간부터 인스턴스는 유휴 상태가 됩니다.

  ```bash
  SERVICE_URL="https://<서비스 주소>"
  # 끝난 뒤 응답 (배치가 끝날 때 응답)
  curl -X POST "$SERVICE_URL/execute-batch" -H "Authorization: Bearer $(gcloud auth print-identity-token)" -H "Content-Type: application/json" --max-time 1800 -d '{"batch_type": "tweet"}'
  # 응답 뒤 백그라운드 (바로 200·빈 본문)
  curl -X POST "$SERVICE_URL/execute-batch" -H "Authorization: Bearer $(gcloud auth print-identity-token)" -H "Content-Type: application/json" --max-time 1800 -d '{"batch_type": "tweet_rerun", "params": {"base_ymd": "20261219"}}'
  ```

## GCP Cloud Run Service + Cloud Scheduler 활용
- Cloud Run Service (with Cloud Scheduler trigger):
    - 목적: HTTP 요청 처리.
    - 종료 조건: 요청 처리가 완료되고 일정 유휴 시간(Idle Timeout)이 지나면 인스턴스가 0으로 스케일 다운
    - 장점: 웹 서비스 및 배치 작업 겸용 가능. 기존 서비스 활용 가능.
    - 단점: 요청 처리 중에 도는 `news`·`tweet`·`tweet_2nd` 는 요청 30분 안에 끝나야 함(유휴 종료에는 해당하지 않음). 응답 뒤 백그라운드로 도는 `tweet_rerun`·`tweet_single_user`·`tweet_daily_dup` 은 배치 작업의 명확한 종료 시점을 파악하기 어렵고, 긴 작업의 경우 인스턴스가 종료될 위험 있음.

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
- **외부 접속 안전장치** (`tests/conftest.py`): 테스트는 실제 네트워크(루프백 제외)·브라우저(selenium·chromedriver)·운영 GCS 접속과 프로젝트 `data/` 쓰기를 막은 채 돕니다. 막힌 시도가 있으면 그 테스트는 실패로 표시됩니다(예외는 `tests/test_gemini_api_call.py` 하나). 변이 검사처럼 테스트를 별도 프로세스로 돌릴 때도 `tests/conftest.py` 가 적용되게 pytest 로 돌립니다(테스트가 띄우는 자식 파이썬 프로세스에는 적용되지 않습니다).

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
│   ├── run_tweet_url_summarizer.sh      # (수동 실행용) 트위터 단건 URL 일회성 수집·번역·요약·GCS 반영 실행 스크립트
│   ├── send_summary.sh            # news 요약 메일 발송 스크립트
│   └── start_batch.sh             # news 수집+GCS 업로드+요약 배치 스크립트
├── src
│   ├── main.py                    # fastapi 서버 메인 코드
│   └── services
│       ├── gcs_download_json.py       # GCS -> 로컬 다운로드
│       ├── gcs_upload_json.py         # 로컬 -> GCS 업로드
│       ├── gemini_config.py           # Gemini API 설정(config.json) 공통 로더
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
│       ├── tweet_summary_backfill.py  # (1회성) 과거 트윗 누적 파일 요약 보완 (한국어 정리, 실패분 재요약, 과거분 요약, 지정 게시글 재요약, 깨진 부분 수정, 재수집 원문으로 본문 교체)
│       └── tweet_url_summarizer.py    # (수동 실행용) 트위터 단건 URL 일회성 비로그인 수집·번역·요약 및 운영 GCS 반영 CLI
├── tests                          # 단위테스트 
├── requirements-dev.txt           # 개발·테스트 전용 의존성 (pytest, pytest-mock, httpx)
└── requirements.txt    
```

