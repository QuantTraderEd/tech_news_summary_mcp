"""
일일 트윗 배치의 수집기 선택 (쿠키 로그인 기본 수집기 / FxTwitter 폴백 수집기)

일일 배치(src/main.py 의 run_tweet_batch, run_tweet_2nd_batch, run_tweet_single_user_batch)는 select_collector() 로
수집기를 고른 뒤 collect() 를 부릅니다. 환경 변수 TWEET_COLLECTOR 는 import 할 때가 아니라 select_collector() 를 부를 때 읽습니다.
  - 없음·빈 값·cookie : 쿠키 로그인 타임라인 수집 (tweet_scrapper_post.main 을 받은 인자 모양 그대로 부름. 서버 배치는 작업 폴더를
                        data_dir= 로 더해 부름. 기본값, 로그 없음)
  - fxtwitter         : FxTwitter 계정 글 목록 폴백 (로그인·쿠키·브라우저 없음. 쿠키 파일도 내려받지 않음)
  - 그 밖의 값        : [수집기 설정 오류] ERROR 로그를 남기고 기본 수집기(cookie)로 수집 (설정 오타로 배치가 멈추지 않게)
  앞뒤 공백과 대소문자는 무시합니다. 쿠키 실패 때 자동으로 폴백으로 바꾸지 않습니다(쿠키 문제가 가려지지 않게 수동 전환만).
개발 계획서: doc/plans/DEV_PLAN_TWEET_NOLOGIN_COLLECT_20261219.md (3.4절)

폴백 수집 (FxProfileTweetCollector.collect)
  - 수집 구간은 tweet_scrapper_post.main 과 같습니다: 지금 - 18시간 ~ 기준 일자 00:00Z + 24시간 (UTC, 양 끝 포함).
  - 조회기 하나(tweet_source_fetch.FxProfileClient)로 모든 계정을 처리합니다(요청 사이 3~5초 대기가 계정 사이에도 지켜짐).
    요청에는 쿠키·인증 정보를 넣지 않고, 쿼리는 with_replies=1 과 (2쪽부터) cursor 만 넣습니다.
  - 계정마다 1쪽부터 최대 FALLBACK_MAX_PAGES_PER_USER 쪽까지 받습니다. 쪽의 마지막(목록 순서) 리포스트가 아닌 글의 시각이
    수집 구간 시작보다 이르면 더 요청하지 않습니다(목록은 대화 묶음의 가장 늦은 글 기준 최신순이고 cursor 는 그 정렬 위치를 가리킴).
    고정 글은 시각과 관계없이 1쪽 맨 위에 오므로, 1쪽에서 그 글이 맨 위 고정 글(묶음)일 수 있으면(뒤가 모두 리포스트일 때.
    first_page_tail_may_be_pinned) 그 시각으로 멈추지 않고 다음 쪽을 받습니다(INFO 로그 한 줄).
    1쪽 요청이 실패하면 그 계정은 실패입니다. 2쪽부터의 요청 실패·빈 쪽·cursor 되풀이와 최대 쪽 수 도달은 받은 데까지 쓰고
    [폴백 수집 일부] WARNING 을 남깁니다. 목록 끝(cursor 없음)은 더 받을 글이 없는 것으로 봅니다.
  - 글 고르기는 by-profile 과 같은 select_posts 에 include_self_replies=True 를 더해 부릅니다: 본인 글과 자기 글에 단 답글
    (스레드 이어 쓰기. replying_to.screen_name 이 수집 계정과 같음, 대소문자 무시)을 넣고, 다른 계정에 단 답글·계정 이름을
    알 수 없는 답글·리포스트·다른 계정 글은 뺍니다. 쿠키 경로(프로필 Posts 탭)는 스레드 이어 쓰기도 받으므로 같은 글 집합에
    맞춘 것입니다(2026-12-19 같은 날 7개 계정 비교에서 쿠키 경로에만 있던 2건이 1초 앞 본인 글의 이어 쓰기로 추정됨).
    by-profile(과거 일자 수집)은 이 인자를 넘기지 않아 자기 답글도 빼는 기본값 그대로입니다.
    FxProfileTweetCollector(include_self_replies=False) 로 만들면 예전처럼 자기 답글도 뺍니다(환경 변수로는 바꾸지 않음).
    검사에 걸린 글(check_failed: id·작성자·시각 불일치, 변환 오류, invalid_id 등), 작성 시각을 알 수 없는 글(unknown_time),
    글 처리 중 예외가 난 글(processing_errors), 같은 글 id 가 내용이 다르게 두 번 나온 글(duplicate_conflicts)은
    그 글만 건너뛰고 WARNING 에 건수와 사유를 남깁니다(일일 수집의 POST_STATUS_ERROR 와 같은 취급. 로그에 글 본문은 넣지 않음).
    사진·동영상만 있어 본문이 빈 글은 건너뜁니다(POST_STATUS_NO_TEXT 와 같음).
  - 저장·업로드·실패 판정은 쿠키 경로와 같습니다: 작업 폴더의 {user}_posts.json ({"data": [...]}, ensure_ascii=False, indent=4,
    작성 시각 늦은 글부터, 글이 있을 때만 씀), posts_json_upload 이면 성공한 계정의 로컬 파일을 GCS 에 올림.
    작업 폴더는 collect(data_dir=) 로 받은 폴더이고(서버 배치는 실행마다 새 임시 폴더를 넘김), 주지 않으면 생성자의 data_dir,
    그것도 없으면 {프로젝트}/data 입니다.
    계정 하나의 수집을 시작하기 직전에 그 계정의 예전 파일을 지우므로(tweet_scrapper_post.remove_stale_posts_file),
    0건이거나 실패한 계정은 파일이 남지 않고 올라가지도 않습니다(로컬 확인 CLI 는 지우지 않음. 아래).
    계정 실패 3명 연속·전원 실패·2명 이상인데 합계 0건이면 SystemExit(1), 단일 계정 모드는 실패면 SystemExit(1)(0건은 정상).
    계정 하나의 처리에서 난 예상 밖 예외는 그 계정의 실패로 세고 다음 계정으로 갑니다. 예전 파일을 지우지 못했거나 파일을
    쓰지 못한 계정도 실패로 셉니다(예전 파일을 이번 결과처럼 올리지 않게).
  - TweetScraper·쿠키 파일·config.json·브라우저에 닿지 않습니다.
  - FxTwitter 조회 모듈(tweet_source_fetch)은 폴백을 쓸 때만 불러옵니다. 기본 경로(src.main 의 import)에는 이 모듈과
    그것이 불러오는 tweet_scrapper_history·tweet_image_url_backfill 이 딸려 오지 않습니다.

로컬 확인 (실제 FxTwitter 요청을 하므로 사용자 승인 뒤 운영 절차에서만 실행. GCS 에 올리지 않음)
  .venv/bin/python src/services/tweet_collector.py --base-ymd <yyyymmdd> (--usernames a,b | --user-list 1st|2nd) --data-dir <폴더>
  --data-dir 는 필수이고 프로젝트의 data/ 자체는 쓸 수 없습니다(일일 배치 파일을 덮어쓰지 않게). 종료 코드: 정상 0, 수집 실패 1, 인자 오류 2.
  일일 배치와 달리 --data-dir 에 이미 있는 {user}_posts.json 을 지우지 않고(remove_stale_files=False), 글이 1건 이상일 때만
  덮어씁니다. 0건이거나 실패한 계정은 기존 파일이 그대로 남습니다.
"""
import os
import sys
import site
import math
import logging
import argparse
import datetime as dt
from collections import Counter
from dataclasses import dataclass, field

src_path = os.path.dirname(__file__)
pjt_home_path = os.path.join(src_path, os.pardir, os.pardir)
pjt_home_path = os.path.abspath(pjt_home_path)
site.addsitedir(pjt_home_path)

# 앞의 두 모듈은 src.main 이 이미 import 하는 모듈이고, tweet_collect_report 는 표준 라이브러리만 쓰는 자료형 모듈이다
# (기본 경로의 import 를 늘리지 않음)
from src.services import tweet_scrapper_post
from src.services import gcs_upload_json
from src.services.tweet_collect_report import (ABORT_ALL_FAILED,
                                               ABORT_CONSECUTIVE,
                                               ABORT_SINGLE_USER,
                                               ABORT_UNEXPECTED,
                                               ABORT_ZERO_POSTS,
                                               AccountFailure,
                                               CollectAbort,
                                               CollectAborted,
                                               CollectReport)

# --- 로거 설정 ---
logger = logging.getLogger(__file__)
formatter = logging.Formatter('%(asctime)s [%(levelname)s] %(filename)s %(lineno)d: %(message)s', datefmt='%Y-%m-%d %H:%M:%S')
logger.setLevel(logging.INFO)
stream_log = logging.StreamHandler(sys.stdout)
stream_log.setFormatter(formatter)
logger.addHandler(stream_log)

# --- 수집기 선택 ---
TWEET_COLLECTOR_ENV = "TWEET_COLLECTOR"
COLLECTOR_COOKIE = "cookie"          # 기본값. 쿠키 로그인 타임라인 수집 (tweet_scrapper_post.main)
COLLECTOR_FXTWITTER = "fxtwitter"    # 폴백. FxTwitter 계정 글 목록 (로그인·쿠키·브라우저 없음)

# --- 폴백 수집 ---
# 계정 하나에 받는 최대 쪽 수 (배치 시간 상한). 최악이면 16명 x 5쪽 x 5초 ≈ 7분이라 Cloud Run 유휴 종료를 생각해 더 키우지 않는다
FALLBACK_MAX_PAGES_PER_USER = 5
FALLBACK_LOOKBACK_HOURS = 18         # tweet_scrapper_post.main 의 start = 지금 - 18h 와 같은 값
FALLBACK_TAG = "[폴백 수집기]"
FALLBACK_PARTIAL_TAG = "[폴백 수집 일부]"
FALLBACK_SERVICE_HINT = "FxTwitter 서비스 상태를 확인해 주세요."
DETAIL_LIMIT = 300                   # 로그에 남기는 실패 사유 글자 수
SAMPLE_LIMIT = 5                     # WARNING 에 남기는 글 url 표본 수

# --- 계정별 멈춘 이유 (UserFallbackResult.stop_reason) ---
STOP_COVERED = "covered"                     # 쪽의 마지막 글이 수집 구간 시작보다 이름 (구간 시작까지 받음)
STOP_END_OF_LIST = "end_of_list"             # 목록 끝 (cursor 없음. 더 받을 글이 없음)
STOP_MAX_PAGES = "max_pages"                 # 최대 쪽 수에 닿음 (일부만 받음)
STOP_EMPTY_PAGE = "empty_page"               # 빈 쪽 (일부만 받음)
STOP_CURSOR_REPEAT = "cursor_repeat"         # 다음 cursor 가 앞에서 쓴 cursor 와 같음 (일부만 받음)
STOP_REQUEST_FAILED = "request_failed"       # 요청 실패 (1쪽이면 계정 실패, 2쪽부터는 일부만 받음)
STOP_ACCOUNT_NOT_FOUND = "account_not_found" # 401·404·410 (1쪽이면 계정 실패, 2쪽부터는 일부만 받음)
STOP_UNEXPECTED_ERROR = "unexpected_error"   # 계정 처리 중 예상 밖 예외 (계정 실패)
COVERED_STOPS = (STOP_COVERED, STOP_END_OF_LIST)

# CookieTweetCollector.collect 에서 인자를 넘겼는지(None 을 넘긴 것 포함) 구별하는 표시
_NOT_GIVEN = object()


def _load_fx():
    """
    FxTwitter 조회·글 고르기 모듈(tweet_source_fetch)을 불러옵니다. 폴백 수집에서만 부릅니다.
    기본 경로(쿠키)에서는 부르지 않으므로 src.main 이 import 할 때 tweet_source_fetch 와 그것이 불러오는
    tweet_scrapper_history·tweet_image_url_backfill 이 늘지 않습니다.
    """
    from src.services import tweet_source_fetch
    return tweet_source_fetch


# ============================================================
# 수집기 인터페이스와 두 구현
# ============================================================

class TweetCollector:
    """
    일일 배치 수집 인터페이스.
    collect(base_ymd, posts_json_upload=False, tweet_username=None, tweet_usernames=None, data_dir=None) -> CollectReport
      입력: tweet_scrapper_post.main 과 같은 의미 (기준 일자 UTC yyyymmdd, GCS 업로드 여부, 단일 계정, 계정 목록,
            수집 파일을 쓸 폴더. None 이면 수집기의 기본 폴더 {프로젝트}/data)
      산출: 계정마다 {data_dir}/{user}_posts.json ({"data": [{url,id,created_at,text,image_urls}]}, 글이 있을 때만 씀.
            수집을 시작할 때 예전 파일을 지우므로 파일이 있으면 이번 실행이 쓴 것.
            FxProfileTweetCollector(remove_stale_files=False) 만 예외),
            posts_json_upload 이면 gs://gcs-private-pjt-data/news_data/{base_ymd}/{user}_posts.json 업로드
      반환: 수집 보고 CollectReport (대상·성공·실패한 계정과 사유, 게시글 합계). 계정 일부만 실패하면 정상 종료다
      실패: 배치를 멈춰야 하는 실패는 CollectAborted (SystemExit 하위, code 1. 중단 종류·사유와 그때까지의 결과는 report 속성.
            tweet_scrapper_post.main 과 같음)
    name: 수집기 이름 (TWEET_COLLECTOR 값), needs_cookies: 수집 전에 쿠키 파일을 내려받아야 하는지
    """
    name = None
    needs_cookies = False

    def collect(self, base_ymd: str, posts_json_upload: bool = False, tweet_username: str = None,
                tweet_usernames: list = None, data_dir: str = None) -> CollectReport:
        raise NotImplementedError


class CookieTweetCollector(TweetCollector):
    """
    쿠키 로그인 타임라인 수집기 (기본값). tweet_scrapper_post.main 을 받은 인자 모양 그대로 부릅니다.
    TweetScraper 가 아니라 main 함수 단위로 감쌉니다.
    tweet_scrapper_post.main 은 부를 때 모듈 속성으로 찾습니다(테스트가 patch 로 가로챔).
      collect(base_ymd, upload)                           -> tweet_scrapper_post.main(base_ymd, upload)
      collect(base_ymd, upload, tweet_usernames=목록)      -> tweet_scrapper_post.main(base_ymd, upload, tweet_usernames=목록)
      collect(base_ymd, upload, tweet_username)           -> tweet_scrapper_post.main(base_ymd, upload, tweet_username)
    tweet_username 을 None 으로 넘겨도 넘긴 것으로 보고 그대로 전달합니다 (지금 run_tweet_single_user_batch 의 호출 모양 유지).
    data_dir 는 None 이 아닐 때만 키워드 인자 data_dir= 로 덧붙입니다. main 의 반환값(CollectReport)을 그대로 돌려줍니다.
    """
    name = COLLECTOR_COOKIE
    needs_cookies = True

    def collect(self, base_ymd: str, posts_json_upload: bool = False, tweet_username=_NOT_GIVEN,
                tweet_usernames=_NOT_GIVEN, data_dir: str = None) -> CollectReport:
        args = [base_ymd, posts_json_upload]
        kwargs = {}
        if tweet_username is not _NOT_GIVEN:
            args.append(tweet_username)
        if tweet_usernames is not _NOT_GIVEN:
            kwargs["tweet_usernames"] = tweet_usernames
        if data_dir is not None:
            kwargs["data_dir"] = data_dir
        return tweet_scrapper_post.main(*args, **kwargs)


@dataclass
class UserFallbackResult:
    user: str
    ok: bool             # 1쪽을 받았고 처리를 마쳤는지 (False 면 실패한 계정)
    posts: list          # 저장 형식 글 (작성 시각 늦은 순)
    pages: int           # 받은 쪽 수
    covered: bool        # 수집 구간 시작까지(또는 목록 끝까지) 받았는지. False 인 성공 계정은 "구간 일부만 받은 계정"
    stop_reason: str
    detail: str = None   # 실패·일부만 받은 사유
    requests: int = 0    # 요청 수
    skipped: Counter = field(default_factory=Counter)   # 건너뛴 글 (check_failed, unknown_time, processing_error, duplicate_conflict)


class FxProfileTweetCollector(TweetCollector):
    """
    FxTwitter 계정 글 목록 폴백 수집기 (로그인·쿠키·브라우저 없음). 동작은 모듈 설명의 "폴백 수집" 참고.
    :param client_factory: () -> 조회기(fetch_page(handle, cursor) 를 가진 객체). None 이면 FxProfileClient() (대기 3~5초)
    :param data_dir: {user}_posts.json 을 쓸 폴더. None 이면 {프로젝트}/data (쿠키 경로와 같음). collect(data_dir=) 를 주면
                     그 호출에서는 그 폴더를 쓴다
    :param now: () -> 현재 시각(UTC datetime). None 이면 dt.datetime.now(UTC)
    :param max_pages: 계정 하나에 받는 최대 쪽 수 (1 이상)
    :param include_self_replies: 자기 글에 단 답글(스레드 이어 쓰기)을 본인 글과 같이 넣을지 (bool, 기본 True: 쿠키 경로와 같은
                                 글 집합). False 면 예전처럼 자기 답글도 뺀다
    :param remove_stale_files: 계정 수집을 시작하기 직전에 그 계정의 예전 {user}_posts.json 을 지울지 (bool, 기본 True: 일일 배치).
                               False 면 기존 파일을 지우지 않고 글이 1건 이상일 때만 덮어쓴다. 0건·실패 계정의 예전 파일이
                               남으므로 GCS 에 올리지 않는 확인용(로컬 확인 CLI)으로만 쓴다
    """
    name = COLLECTOR_FXTWITTER
    needs_cookies = False

    def __init__(self, client_factory=None, data_dir: str = None, now=None,
                 max_pages: int = FALLBACK_MAX_PAGES_PER_USER, include_self_replies: bool = True,
                 remove_stale_files: bool = True):
        if not isinstance(max_pages, int) or isinstance(max_pages, bool) or max_pages < 1:
            raise ValueError(f"max_pages 는 1 이상의 정수여야 합니다: {max_pages}")
        if not isinstance(include_self_replies, bool):
            raise ValueError(f"include_self_replies 는 True 또는 False 여야 합니다: {include_self_replies!r}")
        if not isinstance(remove_stale_files, bool):
            raise ValueError(f"remove_stale_files 는 True 또는 False 여야 합니다: {remove_stale_files!r}")
        self.client_factory = client_factory or _default_client_factory
        self.data_dir = data_dir or os.path.join(pjt_home_path, "data")
        self.now = now or (lambda: dt.datetime.now(dt.timezone.utc))
        self.max_pages = max_pages
        self.include_self_replies = include_self_replies
        self.remove_stale_files = remove_stale_files

    def collect(self, base_ymd: str, posts_json_upload: bool = False, tweet_username: str = None,
                tweet_usernames: list = None, data_dir: str = None) -> CollectReport:
        data_dir = data_dir or self.data_dir
        logger.info(f"{FALLBACK_TAG} ==== input param ====")
        logger.info(f"{FALLBACK_TAG} base_ymd => {base_ymd}")
        logger.info(f"{FALLBACK_TAG} posts_json_upload => {posts_json_upload}")
        logger.info(f"{FALLBACK_TAG} tweet_username => {tweet_username}")
        logger.info(f"{FALLBACK_TAG} tweet_usernames => {tweet_usernames}")
        logger.info(f"{FALLBACK_TAG} =====================")

        try:
            start, end = daily_window(base_ymd, self.now())
        except (TypeError, ValueError) as e:
            logger.error(f"{FALLBACK_TAG} 기준 일자(base_ymd)가 yyyymmdd 형식이 아닙니다: {base_ymd!r} ({e})")
            raise _collect_aborted(ABORT_UNEXPECTED, "기준 일자(base_ymd)가 yyyymmdd 형식이 아닙니다")
        if start > end:
            logger.error(f"{FALLBACK_TAG} 수집 구간 시작({_fmt_dt(start)})이 끝({_fmt_dt(end)})보다 늦습니다. "
                         f"base_ymd 를 확인해 주세요.")
            raise _collect_aborted(ABORT_UNEXPECTED, "수집 구간 시작이 끝보다 늦습니다")

        # tweet_scrapper_post.main 과 같이 tweet_username 이 있으면 그 계정만, 없으면 목록(기본 TARGET_USERNAMES)
        single = bool(tweet_username)
        if single:
            users = [tweet_username]
        elif tweet_usernames is not None:
            users = list(tweet_usernames)
        else:
            users = list(tweet_scrapper_post.TARGET_USERNAMES)
        logger.info(f"{FALLBACK_TAG} 수집 구간 (UTC, 양 끝 포함) {_fmt_dt(start)} ~ {_fmt_dt(end)}, "
                    f"대상 {len(users)}명, 계정당 최대 {self.max_pages}쪽, "
                    f"자기 답글 {'포함' if self.include_self_replies else '제외'}, 저장 폴더 {data_dir}")
        report = CollectReport(collector=COLLECTOR_FXTWITTER, targets=list(users))

        try:
            client = self.client_factory()
        except Exception as e:   # noqa: BLE001 - 조회기를 못 만들면 아무 계정도 받을 수 없다
            logger.error(f"{FALLBACK_TAG} FxTwitter 조회기를 만들지 못했습니다: {e}", exc_info=True)
            raise _collect_aborted(ABORT_UNEXPECTED, f"FxTwitter 조회기를 만들지 못했습니다 ({type(e).__name__})", report)

        succeeded, failed, partial = [], [], []
        total_posts = 0
        consecutive_failures = 0
        max_failures = tweet_scrapper_post.MAX_CONSECUTIVE_SCRAPE_FAILURES

        for user in users:
            logger.info("-" * 40)
            logger.info(f"{FALLBACK_TAG} [{user}] 님의 계정 글 목록을 받습니다...")
            try:
                if self.remove_stale_files:
                    # 0건이거나 실패해도 예전 파일이 이번 결과처럼 올라가지 않게 먼저 지운다 (지우지 못하면 이 계정은 실패)
                    tweet_scrapper_post.remove_stale_posts_file(data_dir, user)
                result = collect_user_recent(client, user, start, end, self.max_pages,
                                             include_self_replies=self.include_self_replies)
                if result.ok:
                    path = save_user_posts(data_dir, user, result.posts)
                    if path:
                        logger.info(f"-> 게시글 {len(result.posts)}건을 '{path}' 파일로 저장했습니다.")
                    else:
                        logger.warning(f"[{user}] 님의 게시글을 수집하지 못했습니다. (수집 구간 안의 글 0건, 파일을 쓰지 않음)")
            except Exception as e:   # noqa: BLE001 - 계정 하나의 예상 밖 예외는 그 계정의 실패로 세고 다음 계정으로 간다
                logger.error(f"{FALLBACK_TAG} [{user}] 님의 처리 중 예상하지 못한 오류가 발생했습니다: {e}", exc_info=True)
                result = UserFallbackResult(user=user, ok=False, posts=[], pages=0, covered=False,
                                            stop_reason=STOP_UNEXPECTED_ERROR,
                                            detail=f"{type(e).__name__}: {e}"[:DETAIL_LIMIT])

            if not result.ok:
                failed.append(user)
                report.failed.append(AccountFailure(user, f"{result.stop_reason} {result.detail or ''}".rstrip()))
                consecutive_failures += 1
                logger.error(f"[{user}] 님의 게시글 수집이 실패해 건너뜁니다. (연속 실패 {consecutive_failures}/{max_failures}, "
                             f"폴백 FxTwitter): {result.stop_reason} {result.detail or ''}".rstrip())
                if single:
                    _log_summary(users, succeeded, failed, total_posts, partial)
                    _abort("[폴백 수집 실패]", f"[{user}] 님의 게시글 수집이 실패했습니다 ({result.stop_reason})",
                           report, ABORT_SINGLE_USER)
                if consecutive_failures >= max_failures:
                    _log_summary(users, succeeded, failed, total_posts, partial)
                    _abort("[폴백 수집 연속 실패]", f"연속 {consecutive_failures}명의 게시글 수집이 실패했습니다",
                           report, ABORT_CONSECUTIVE)
                continue

            consecutive_failures = 0
            succeeded.append(user)
            report.succeeded.append(user)
            total_posts += len(result.posts)
            report.total_posts = total_posts
            if not result.covered:
                partial.append(user)
                report.partial.append(user)
            if posts_json_upload:
                upload_user_posts(data_dir, user, base_ymd)

        _log_summary(users, succeeded, failed, total_posts, partial)
        requests = getattr(client, "request_count", None)
        if requests is not None:
            logger.info(f"{FALLBACK_TAG} FxTwitter 요청 {requests}회")

        # 전원 실패를 먼저 판정하고, 해당하지 않을 때만 게시글 합계 0건을 판정 (tweet_scrapper_post 와 같음)
        if users and not succeeded:
            _abort("[폴백 수집 전원 실패]", f"대상 {len(users)}명 전원의 게시글 수집이 실패했습니다", report, ABORT_ALL_FAILED)
        elif len(users) >= 2 and total_posts == 0:
            _abort("[폴백 수집 게시글 0건]", f"대상 {len(users)}명에서 수집된 게시글이 0건입니다", report, ABORT_ZERO_POSTS)

        return report


def _default_client_factory():
    """기본 조회기: FxProfileClient (대기 3~5초, 시간 초과 15초, trust_env=False, 쿠키·인증 없음). 부를 때 모듈 속성으로 찾는다"""
    return _load_fx().FxProfileClient()


def resolve_collector_name(value) -> tuple:
    """
    환경 변수 값을 수집기 이름으로 바꿉니다. 앞뒤 공백·대소문자는 무시합니다.
    :return: (이름, 값이 올바른지). None·빈 값·공백만 있는 값은 (cookie, True), 알 수 없는 값은 (cookie, False)
    """
    if value is None:
        return COLLECTOR_COOKIE, True
    normalized = str(value).strip().lower()
    if normalized == "":
        return COLLECTOR_COOKIE, True
    if normalized in (COLLECTOR_COOKIE, COLLECTOR_FXTWITTER):
        return normalized, True
    return COLLECTOR_COOKIE, False


def select_collector(environ=None) -> TweetCollector:
    """
    환경 변수 TWEET_COLLECTOR 로 수집기를 고릅니다. 부를 때 환경 변수를 읽습니다(import 할 때 읽지 않음).
    - 없음·빈 값·cookie -> CookieTweetCollector (로그 없음: 기본 경로의 로그를 바꾸지 않는다)
    - fxtwitter -> FxProfileTweetCollector, [폴백 수집기] WARNING
    - 그 밖 -> [수집기 설정 오류] ERROR 후 CookieTweetCollector
    :param environ: 환경 변수 dict (None 이면 os.environ)
    """
    environ = os.environ if environ is None else environ
    value = environ.get(TWEET_COLLECTOR_ENV)
    name, valid = resolve_collector_name(value)
    if not valid:
        logger.error(f"[수집기 설정 오류] {TWEET_COLLECTOR_ENV} 값 '{value}' 를 알 수 없어 기본 수집기(cookie)로 수집합니다.")
        return CookieTweetCollector()
    if name == COLLECTOR_FXTWITTER:
        logger.warning(f"{FALLBACK_TAG} {TWEET_COLLECTOR_ENV}=fxtwitter: 쿠키 로그인 없이 FxTwitter 계정 글 목록으로 "
                       f"수집합니다. (쿠키 다운로드 생략, 자기 글에 단 답글 포함, 다른 계정에 단 답글·리포스트 제외)")
        return FxProfileTweetCollector()
    return CookieTweetCollector()


# ============================================================
# 폴백 수집 (순수 함수와 계정 하나 처리)
# ============================================================

def daily_window(base_ymd: str, now: dt.datetime) -> tuple:
    """
    일일 수집 구간 (start, end) = (now - 18h, base_ymd 00:00Z + 24h). tweet_scrapper_post.main 과 같은 계산이며
    양 끝을 포함합니다(start ≤ 작성 시각 ≤ end). now 에 tz 가 없으면 UTC 로 봅니다.
    :raise ValueError: base_ymd 가 yyyymmdd 형식이 아닐 때
    """
    end = dt.datetime.strptime(base_ymd, "%Y%m%d").replace(tzinfo=dt.timezone.utc) + dt.timedelta(hours=24)
    if now.tzinfo is None:
        now = now.replace(tzinfo=dt.timezone.utc)
    start = (now - dt.timedelta(hours=FALLBACK_LOOKBACK_HOURS)).astimezone(dt.timezone.utc)
    return start, end


def page_tail_bound(results: list):
    """
    쪽의 마지막(목록 순서) 리포스트가 아닌 글의 시각(status_bound_time: created_timestamp 와 글 id 시각 중 늦은 값).
    그런 글이 없거나 그 글의 시각을 알 수 없으면 None (멈추지 않고 다음 쪽을 받는다).
    정렬 규칙상 마지막 글 = 마지막 대화 묶음의 가장 늦은 글 = cursor.bottom 의 정렬 위치이므로 다음 쪽부터는 이보다 늦은 글이 없다.
    - 리포스트 여부는 by-profile 의 경계 계산(page_upper_bound)과 같은 기준(_has_marker: 비어 있지 않은 dict 만 있음)으로 본다.
      리포스트는 시각이 원글 시각이라 정렬 위치보다 이를 수 있어 뺀다. dict 가 아닌 항목도 건너뛴다.
    - 늦은 값을 쓰므로 created_timestamp 가 잘못 작은 값이어도 일찍 멈춰 글을 놓치지 않는다(더 받는 쪽으로만 틀린다).
    - 마지막 글의 시각을 알 수 없을 때 앞의 글로 넘어가지 않는다(앞의 글은 그 대화 묶음의 가장 늦은 글이 아닐 수 있음).
    - 정렬 규칙의 예외인 1쪽 맨 위의 고정 글은 여기서 가리지 않는다. 1쪽이면 부르는 쪽이 first_page_tail_may_be_pinned 를 함께 본다.
    """
    fx = _load_fx()
    for status in reversed(results):
        if _is_skipped_for_tail(fx, status):
            continue
        return fx.status_bound_time(status)
    return None


def _is_skipped_for_tail(fx, status) -> bool:
    """쪽의 마지막 글을 찾을 때 건너뛰는 항목인지 (리포스트, dict 가 아닌 항목)"""
    return not isinstance(status, dict) or fx._has_marker(status, "reposted_by")


def first_page_tail_may_be_pinned(results: list) -> bool:
    """
    1쪽에서 page_tail_bound 가 고른 글이 맨 위 고정 글(또는 고정 글과 그 이어 쓴 답글 묶음)일 수 있는지. 1쪽에만 부릅니다.
    고정 글은 시각과 관계없이 1쪽 맨 위에 오고 응답에 고정 글 표시가 없으므로, 그 시각은 쪽의 끝(정렬 위치)이 아닐 수 있다.
    아래를 모두 만족하면 True 입니다.
    - 고른 글 뒤에 건너뛴 항목(리포스트 등)이 있다. 없으면 그 글이 실제로 쪽의 마지막 항목이다.
    - 쪽의 맨 앞부터 고른 글까지 건너뛴 항목 없이 이어진다. 앞에 리포스트가 있으면 맨 위 묶음이 아니다.
    - 그 글들의 시각이 앞에서 뒤로 갈수록 같거나 늦어진다. 대화 묶음 안은 오래된 글이 먼저, 묶음끼리는 최신순이므로 시각이
      줄어드는 곳이 있으면 고른 글은 맨 위 묶음이 아니다. 시각을 알 수 없는 글이 있으면 판단할 수 없어 True (더 받는 쪽).
    고정 글이 아닌 본인 글 하나(묶음)뿐이거나 고정 글 뒤에 더 늦은 본인 글 하나가 오고 나머지가 모두 리포스트인 1쪽과는
    구별하지 못한다(그때도 다음 쪽을 받는다).
    """
    fx = _load_fx()
    skipped = [_is_skipped_for_tail(fx, status) for status in results]
    head_size = skipped.index(True) if True in skipped else len(results)
    if head_size == 0 or head_size == len(results) or not all(skipped[head_size:]):
        return False
    times = [fx.status_bound_time(status) for status in results[:head_size]]
    return None in times or all(before <= after for before, after in zip(times, times[1:]))


def _fmt_dt(value: dt.datetime) -> str:
    return value.astimezone(dt.timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _fmt_ts(timestamp, fmt: str = "%m-%d %H:%M"):
    """로그용 시각 글자. None 이면 "-", 바꿀 수 없는 값이면 "?" """
    if timestamp is None:
        return "-"
    try:
        return dt.datetime.fromtimestamp(timestamp, tz=dt.timezone.utc).strftime(fmt)
    except (ValueError, OverflowError, OSError, TypeError):
        return "?"


def _log_page(user: str, number: int, results: list, tail, tail_ignored: bool = False):
    """
    쪽 요약 한 줄. 답글 건수 뒤의 "그중 자기 답글"은 자기 글에 단 답글(is_self_reply) 수다(수집 구간·중복과 관계없는 분류 건수.
    실제로 넣은 건수는 고르기 요약에 남김)
    :param tail_ignored: 쪽의 마지막 글이 맨 위 고정 글일 수 있어 그 시각을 멈춤 판정에 쓰지 않았는지 (시각 뒤에 적음)
    """
    fx = _load_fx()
    statuses = [status for status in results if isinstance(status, dict)]
    odd = len(results) - len(statuses)
    kinds = Counter(fx.classify_status(status, user) for status in statuses)
    self_replies = sum(1 for status in statuses if fx.is_self_reply(status, user))
    times = [fx.status_bound_time(status) for status in statuses]
    times = [timestamp for timestamp in times if timestamp is not None]
    span = f" {_fmt_ts(min(times))} ~ {_fmt_ts(max(times))}" if times else ""
    odd_text = f", 형식이 다른 항목 {odd}" if odd else ""
    tail_note = " (맨 위 고정 글일 수 있어 멈춤 판정에 쓰지 않음)" if tail_ignored else ""
    logger.info(f"[{user}] p{number} 받음 {len(results)}건 (본인 글 {kinds[fx.KIND_OWN]}, 답글 {kinds[fx.KIND_REPLY]} "
                f"(그중 자기 답글 {self_replies}), 다른 계정 {kinds[fx.KIND_OTHER_AUTHOR]}, "
                f"리포스트 {kinds[fx.KIND_REPOST]}{odd_text}){span}, 쪽의 마지막 글 {_fmt_ts(tail, '%m-%d %H:%M:%SZ')}{tail_note}")


def _bottom_cursor(body: dict):
    """다음 쪽 cursor (body.cursor.bottom). 없거나 빈 문자열이면 None (ProfilePage.bottom_cursor 와 같은 규칙)"""
    cursor = body["cursor"].get("bottom")
    return cursor if isinstance(cursor, str) and cursor else None


def collect_user_recent(client, user: str, start: dt.datetime, end: dt.datetime,
                        max_pages: int = FALLBACK_MAX_PAGES_PER_USER,
                        include_self_replies: bool = True) -> UserFallbackResult:
    """
    계정 하나의 최근 글을 받아 수집 구간 [start, end] (양 끝 포함)의 본인 글(과 자기 답글)을 고릅니다. 파일은 쓰지 않습니다.
    - 1쪽부터 max_pages 까지 받는다. 1쪽이 FETCH_ERROR·FETCH_NOT_FOUND 면 실패(ok=False).
    - 쪽마다 page_tail_bound 가 start 보다 이르면 멈춘다(covered). 목록 끝(cursor 없음)도 더 받을 글이 없어 covered 로 본다.
      1쪽에서 그 글이 맨 위 고정 글일 수 있으면(first_page_tail_may_be_pinned) 그 시각으로 멈추지 않고 INFO 로그를 남긴다.
    - 2쪽부터의 요청 실패·계정 없음, 빈 쪽, cursor 되풀이, max_pages 도달은 받은 데까지 쓰고 [폴백 수집 일부] WARNING.
    - 글 고르기는 select_posts(statuses, user, ceil(start), end + 1초, include_replies=False,
      include_self_replies=include_self_replies). select_posts 는 [시작, 끝) 이므로
      tweet_scrapper_post 의 양 끝 포함(start ≤ 작성 시각 ≤ end)에 맞게 시작은 올림, 끝은 1초 늘린다.
      include_self_replies 가 True(기본)면 자기 글에 단 답글도 본인 글과 같이 넣는다(같은 글 id 중복 제거·정렬은 그대로).
    - check_failed·unknown_time·processing_errors·duplicate_conflicts 는 그 글만 건너뛰고 WARNING (본문은 넣지 않음).
    예외는 처리하지 않는다 (호출하는 쪽이 그 계정의 실패로 센다).
    """
    fx = _load_fx()
    start_ts = math.ceil(start.timestamp())
    end_ts = int(end.timestamp()) + 1
    statuses = []
    pages = 0
    requests = 0
    cursor = None
    used_cursors = {None}
    stop_reason = None
    detail = None

    while True:
        if pages >= max_pages:
            stop_reason = STOP_MAX_PAGES
            detail = f"계정당 최대 {max_pages}쪽에 닿았지만 수집 구간 시작까지 받지 못했습니다"
            break
        result = client.fetch_page(user, cursor)
        requests += 1
        if result.kind != fx.FETCH_OK:
            stop_reason = STOP_ACCOUNT_NOT_FOUND if result.kind == fx.FETCH_NOT_FOUND else STOP_REQUEST_FAILED
            label = "계정 없음으로 보이는 응답" if stop_reason == STOP_ACCOUNT_NOT_FOUND else "요청 실패"
            detail = f"{pages + 1}쪽 {label} ({result.detail})"[:DETAIL_LIMIT]
            if pages == 0:
                return UserFallbackResult(user=user, ok=False, posts=[], pages=0, covered=False,
                                          stop_reason=stop_reason, detail=detail, requests=requests)
            break
        pages += 1
        results = result.body["results"]
        statuses.extend(results)
        tail = page_tail_bound(results)
        tail_before_start = tail is not None and tail < start_ts
        # 고정 글은 1쪽 맨 위에만 온다. 2쪽부터는 마지막 글의 시각을 그대로 믿는다
        tail_ignored = tail_before_start and pages == 1 and first_page_tail_may_be_pinned(results)
        _log_page(user, pages, results, tail, tail_ignored)
        bottom = _bottom_cursor(result.body)
        if tail_before_start and not tail_ignored:
            stop_reason = STOP_COVERED
            break
        if bottom is None:
            stop_reason = STOP_END_OF_LIST
            break
        if tail_ignored:
            logger.info(f"[{user}] 1쪽의 마지막 글이 맨 위 고정 글일 수 있어 그 시각으로 멈추지 않습니다. (뒤가 모두 리포스트)")
        if not results:
            stop_reason = STOP_EMPTY_PAGE
            detail = f"{pages}쪽이 빈 쪽입니다"
            break
        if bottom in used_cursors:
            stop_reason = STOP_CURSOR_REPEAT
            detail = f"{pages}쪽의 다음 cursor 가 앞에서 쓴 cursor 와 같습니다"
            break
        used_cursors.add(bottom)
        cursor = bottom

    covered = stop_reason in COVERED_STOPS
    if covered:
        reason_text = ("쪽의 마지막 글이 수집 구간 시작보다 일러 더 요청하지 않습니다" if stop_reason == STOP_COVERED
                       else "목록 끝(cursor 없음)에 닿았습니다")
        logger.info(f"[{user}] {reason_text}. (쪽 {pages}, 요청 {requests}회)")
    else:
        logger.warning(f"{FALLBACK_PARTIAL_TAG} [{user}] {detail}. 받은 데까지 씁니다. (쪽 {pages}, 요청 {requests}회, "
                       f"사유 {stop_reason})")

    selection = fx.select_posts(statuses, user, start_ts, end_ts, include_replies=False,
                                include_self_replies=include_self_replies)
    posts, skipped = _usable_posts(user, selection)
    counts = selection.counts
    if include_self_replies:
        # 저장할 글 가운데 자기 답글 (_usable_posts 가 duplicate_conflict 로 뺀 글은 세지 않는다)
        self_replies = sum(1 for post in posts if post["id"] in selection.self_reply_ids)
        self_reply_text = f"자기 답글 {self_replies}건 포함"
    else:
        self_reply_text = "자기 답글 제외"
    # 목록 뒤의 건수는 뺀 글이다. "답글"은 뺀 답글(다른 계정에 단 답글, 계정 이름을 알 수 없는 답글. 자기 답글 제외면 자기 답글도)
    logger.info(f"[{user}] 고른 글 {len(posts)}건 ({self_reply_text}. 목록 {counts['statuses']}건: "
                f"구간 밖 {counts['out_of_range']}, 답글 {counts['reply']}, 리포스트 {counts['repost']}, "
                f"다른 계정 {counts['other_author']}, 같은 글 {counts['duplicate']}, 본문 없음 {counts['no_text']}, "
                f"건너뜀 {sum(skipped.values())})")
    return UserFallbackResult(user=user, ok=True, posts=posts, pages=pages, covered=covered, stop_reason=stop_reason,
                              detail=detail, requests=requests, skipped=skipped)


def _usable_posts(user: str, selection) -> tuple:
    """
    select_posts 결과에서 저장할 글과 건너뛴 글의 건수를 정하고 WARNING 을 남깁니다 (글 본문은 로그에 넣지 않음).
    - check_failed (사유: id_mismatch·author_mismatch·time_mismatch·no_timestamp·conversion_error·invalid_id 등): 이미 posts 에 없음
    - unknown_time (작성 시각을 알 수 없는 글): 이미 posts 에 없음. by-profile 처럼 실행 전체를 막지 않는다 (다 받은 날을 기록하지 않음)
    - processing_errors (글 처리 중 예상하지 못한 예외, 안전망): 이미 posts 에 없음
    - duplicate_conflicts (같은 글 id 가 내용이 다르게 두 번 나옴): select_posts 는 처음 나온 것을 posts 에 넣지만,
      어느 쪽이 맞는지 알 수 없으므로 폴백은 그 글을 쓰지 않는다
    :return: (저장할 글 목록, Counter(건너뛴 사유 -> 건수))
    """
    skipped = Counter()
    if selection.check_failed:
        skipped["check_failed"] = len(selection.check_failed)
        reasons = Counter(reason for item in selection.check_failed for reason in item["reasons"])
        samples = [item["url"] or f"(글 id 형식이 잘못됨: {item['post_id']})" for item in selection.check_failed]
        logger.warning(f"  [{user}] 검사에 걸린 글 {len(selection.check_failed)}건을 건너뜁니다. 사유 {dict(reasons)}, "
                       f"글 {samples[:SAMPLE_LIMIT]}")
    if selection.counts["unknown_time"]:
        skipped["unknown_time"] = selection.counts["unknown_time"]
        logger.warning(f"  [{user}] 작성 시각을 알 수 없는 글 {selection.counts['unknown_time']}건을 건너뜁니다.")
    if selection.processing_errors:
        skipped["processing_error"] = selection.counts["processing_error"]
        texts = [f"{item['error']}: {item['message']} ({item['count']}건"
                 + (f", 글 id {item['post_ids']}" if item["post_ids"] else "") + ")"
                 for item in selection.processing_errors]
        logger.warning(f"  [{user}] 글 처리 중 예상하지 못한 예외가 난 글 {selection.counts['processing_error']}건을 "
                       f"건너뜁니다. {texts}")
    posts = selection.posts
    if selection.duplicate_conflicts:
        conflict_ids = {item["post_id"] for item in selection.duplicate_conflicts}
        kept = [post for post in posts if post["id"] not in conflict_ids]
        skipped["duplicate_conflict"] = len(posts) - len(kept)
        logger.warning(f"  [{user}] 같은 글 id 가 내용이 다르게 두 번 나온 글 {len(selection.duplicate_conflicts)}건 "
                       f"(그중 쓰지 않은 본인 글 {len(posts) - len(kept)}건): "
                       f"{[item['url'] for item in selection.duplicate_conflicts][:SAMPLE_LIMIT]}")
        posts = kept
    return posts, skipped


def save_user_posts(data_dir: str, user: str, posts: list) -> str:
    """
    글이 있으면 {data_dir}/{user}_posts.json 에 {"data": posts} 를 쓰고(ensure_ascii=False, indent=4. 쿠키 경로와 같은 형식,
    임시 파일에 쓴 뒤 교체) 경로를 돌려줍니다. 0건이면 쓰지 않고 None 입니다(쿠키 경로와 같음).
    :raise OSError: 파일을 쓰지 못했을 때 (호출하는 쪽이 그 계정의 실패로 센다)
    """
    if not posts:
        return None
    from src.services.tweet_scrapper_history import write_json_atomic   # 폴백에서만 불러온다 (_load_fx 설명 참고)
    path = os.path.join(data_dir, f"{user}_posts.json")
    write_json_atomic(path, {"data": posts})
    return path


def upload_user_posts(data_dir: str, user: str, base_ymd: str):
    """
    TweetScraper.upload_posts_json_to_gcs 와 같은 동작: 로컬 파일이 있으면 gcs_upload_json.upload_local_file_to_gcs(경로,
    date_str=base_ymd), 없으면 WARNING, 예외는 ERROR 로그만 남기고 넘어간다.
    """
    filename = f"{user}_posts.json"
    local_file_path = os.path.join(data_dir, filename)

    if not os.path.exists(local_file_path):
        logger.warning(f"{filename} 파일이 없습니다!")
        return

    try:
        gcs_upload_json.upload_local_file_to_gcs(local_file_path, date_str=base_ymd)
    except Exception as e:
        logger.error(f"{filename} 업로드 중 오류 발생: {e}", exc_info=True)


def _log_summary(users: list, succeeded: list, failed: list, total_posts: int, partial: list):
    """수집 결과 한 줄 (tweet_scrapper_post._log_scrape_summary 와 같은 앞부분에 폴백 정보를 덧붙임). 실패가 있으면 WARNING"""
    not_attempted = len(users) - len(succeeded) - len(failed)
    msg = (f"수집 결과: 대상 {len(users)}명, 성공 {len(succeeded)}명, "
           f"실패 {len(failed)}명 (실패한 사용자: {', '.join(failed) if failed else '없음'}), "
           f"게시글 합계 {total_posts}건 (폴백 FxTwitter, 구간 일부만 받은 계정 {len(partial)}명"
           f"{': ' + ', '.join(partial) if partial else ''})")
    if not_attempted > 0:
        msg += f", 중단으로 미수집 {not_attempted}명"
    if failed:
        logger.warning(msg)
    else:
        logger.info(msg)


def _collect_aborted(kind: str, reason: str, report: CollectReport = None) -> CollectAborted:
    """
    보고에 중단 종류(ABORT_*)와 사유를 채워 올릴 예외를 만듭니다 (로그는 부르는 쪽이 남김). SystemExit 하위 예외라 종료 코드는 1 입니다.
    :param report: 그때까지의 수집 보고. None 이면 대상이 빈 보고를 만들어 쓴다 (대상 계정을 정하기 전의 중단)
    """
    if report is None:
        report = CollectReport(collector=COLLECTOR_FXTWITTER, targets=[])
    report.abort = CollectAbort(kind, reason)
    return CollectAborted(report)


def _abort(tag: str, reason: str, report: CollectReport = None, kind: str = ABORT_UNEXPECTED):
    """배치를 멈춰야 하는 실패: ERROR 로그 후 보고를 실은 CollectAborted (tweet_scrapper_post.main 의 중단과 같은 결과)"""
    logger.error(f"{tag} {reason}. {FALLBACK_SERVICE_HINT}")
    raise _collect_aborted(kind, reason, report)


# ============================================================
# 로컬 확인 CLI
# ============================================================

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="일일 배치 폴백 수집기(FxTwitter 계정 글 목록)를 로컬에서 돌려 확인합니다. "
                    "실제 FxTwitter 요청을 합니다(사용자 승인 뒤 실행). GCS 에 올리지 않습니다. 쿠키 경로는 이 명령으로 실행할 수 없습니다.",
        epilog="예: .venv/bin/python src/services/tweet_collector.py --base-ymd 20261219 "
               "--usernames semi_journal_jp,mems6934 --data-dir data/tweet_collector_check/20261219",
    )
    parser.add_argument("--base-ymd", required=True, help="수집 기준 일자 (yyyymmdd, UTC). 구간은 지금 - 18시간 ~ 이 날 + 24시간")
    users = parser.add_mutually_exclusive_group(required=True)
    users.add_argument("--usernames", help="쉼표로 구분한 계정 목록 (예: semi_journal_jp,mems6934)")
    users.add_argument("--user-list", choices=("1st", "2nd"),
                       help="1st: TARGET_USERNAMES, 2nd: TARGET_USERNAMES_2ND")
    parser.add_argument("--data-dir", required=True,
                        help="{user}_posts.json 을 쓸 폴더 (프로젝트 data/ 자체는 쓸 수 없음). 이미 있는 {user}_posts.json 은 "
                             "지우지 않고, 글이 1건 이상일 때만 덮어씀")
    return parser


def main(argv=None, client_factory=None, now=None) -> int:
    """
    로컬 확인 CLI. 폴백 수집기만 돌리고 GCS 에 올리지 않는다(posts_json_upload=False 고정).
    --data-dir 의 기존 {user}_posts.json 은 지우지 않고(remove_stale_files=False), 글이 1건 이상일 때만 덮어쓴다.
    :return: 종료 코드 (정상 0, 수집 실패 1). 인자 오류는 parser.error 로 SystemExit(2)
    """
    from src.services.tweet_scrapper_history import USERNAME_PATTERN   # 폴백에서만 불러온다 (_load_fx 설명 참고)

    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        dt.datetime.strptime(args.base_ymd, "%Y%m%d")
    except ValueError:
        parser.error(f"잘못된 날짜 형식입니다: {args.base_ymd}. yyyymmdd 형식으로 입력해주세요.")

    if args.usernames is not None:
        users = [name.strip() for name in args.usernames.split(",") if name.strip()]
        if not users:
            parser.error("--usernames 에 계정이 없습니다.")
        bad = [name for name in users if not USERNAME_PATTERN.match(name)]
        if bad:
            parser.error(f"계정 이름 형식이 아닙니다: {bad}")
    else:
        users = list(tweet_scrapper_post.TARGET_USERNAMES if args.user_list == "1st"
                     else tweet_scrapper_post.TARGET_USERNAMES_2ND)

    data_dir = os.path.abspath(args.data_dir)
    if os.path.realpath(data_dir) == os.path.realpath(os.path.join(pjt_home_path, "data")):
        parser.error("--data-dir 에 프로젝트 data/ 를 쓸 수 없습니다 (일일 배치 파일을 덮어쓰지 않게). 다른 폴더를 주세요.")

    logger.info(f"{FALLBACK_TAG} 로컬 확인 실행: GCS 에 올리지 않습니다 (posts_json_upload=False). 저장 폴더 {data_dir}")
    collector = FxProfileTweetCollector(client_factory=client_factory, data_dir=data_dir, now=now, remove_stale_files=False)
    try:
        collector.collect(args.base_ymd, posts_json_upload=False, tweet_usernames=users)
    except SystemExit as e:
        return 1 if e.code else 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
