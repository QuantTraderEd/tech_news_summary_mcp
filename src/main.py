import os
import sys
import site
import logging
import json
import time
import tempfile
import contextlib
import datetime as dt

import pytz
import pandas as pd

from fastapi import FastAPI, Request, Response
from fastapi import BackgroundTasks
from fastapi.exceptions import RequestValidationError
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.responses import JSONResponse

src_path = os.path.dirname(__file__)
pjt_home_path = os.path.join(src_path, os.pardir)
pjt_home_path = os.path.abspath(pjt_home_path)
site.addsitedir(pjt_home_path)

from src.batch_request import BACKGROUND_BATCH_TYPES, BatchRequest

from src.services import gcs_upload_json
from src.services import gcs_download_json

from src.services import news_crawler_thelec
from src.services import news_crawler_zdnet
from src.services import news_crawler_etnews

from src.services import news_summarizer
from src.services import send_mail

from src.services import tweet_scrapper_post
from src.services import tweet_collector
from src.services import tweet_summarizer
from src.services import tweet_daily_dup_check
from src.services import send_mail_tweet

from src.services import batch_alert
from src.services.tweet_collect_report import ABORT_COOKIE_DOWNLOAD

kst_timezone = pytz.timezone('Asia/Seoul')

# 로깅 설정
logger = logging.getLogger(__file__)
formatter = logging.Formatter('%(asctime)s [%(levelname)s] %(filename)s %(lineno)d: %(message)s', datefmt='%Y-%m-%d %H:%M:%S')
logger.setLevel(logging.INFO)
stream_log = logging.StreamHandler(sys.stdout)
stream_log.setFormatter(formatter)
logger.addHandler(stream_log)

app = FastAPI(
    title="Tech News Summary Notifier",
    description="",
    version="1.0.0"
)

@app.exception_handler(RequestValidationError)
async def handle_invalid_batch_request(request: Request, exc: RequestValidationError):
    """
    요청 본문이 요청 모델(src/batch_request.py)에 맞지 않을 때 원인을 로그에 남기고, FastAPI 기본 응답(422)을 그대로 돌려준다.
    로그에는 오류마다 종류와 위치만 적는다. (요청이 보낸 값은 옮기지 않는다)
    """
    errors = ", ".join(f"type={error['type']} loc={error['loc']}" for error in exc.errors())
    logger.warning(f"[배치 요청 거부] {errors}")
    return await request_validation_exception_handler(request, exc)

@app.get("/")
async def health_check():
    return "Tech News Summary (FASTAPI) Good!!"

# 실패 응답의 error 에 담는 오류 문구의 최대 글자 수 (전체 traceback 은 로그에만 남긴다)
ERROR_TEXT_MAX = 200

class BatchFailed(Exception):
    """배치를 끝까지 돌리지 못했음을 배치 함수가 알리는 예외"""

def run_batch_and_respond(batch_type: str, batch_func):
    """
    배치 함수를 그 자리에서 끝까지 실행하고 결과를 응답으로 만듭니다.
      - 정상으로 돌아오거나 SystemExit 의 code 가 0·None 이면: 200, status=completed
      - 예외(BatchFailed 포함)나 그 밖의 SystemExit 면: 500, status=failed (서비스 모듈은 실패를 sys.exit(1) 로 알린다)
    200 은 배치가 끝까지 돌았다는 뜻이고, 모든 계정·기사가 성공했다는 뜻은 아닙니다.
    KeyboardInterrupt 등 그 밖의 BaseException 은 잡지 않습니다.
    완료와 실패를 가르는 규칙은 src/services/batch_alert.py 의 describe_run 에도 있습니다 (한쪽을 바꾸면 다른 쪽도 바꿀 것).
    :param str batch_type: 배치 종류 (응답과 로그에 씀)
    :param batch_func: 인자 없이 부르는 배치 함수
    :return: JSONResponse
    """
    started = time.monotonic()
    failure = None
    try:
        batch_func()
    except SystemExit as e:
        if e.code not in (0, None):
            failure = e
    except Exception as e:
        failure = e
    elapsed_sec = round(time.monotonic() - started, 1)

    if failure is not None:
        # UTF-8 로 쓸 수 없는 문자(짝 없는 서로게이트)가 있으면 응답 본문도 로그도 나가지 않으므로 역슬래시 표기로 바꾼다.
        # 바꾸면 길어지므로 자르기 전에 바꾼다.
        error = f"{type(failure).__name__}: {failure}".encode("utf-8", "backslashreplace").decode("utf-8")[:ERROR_TEXT_MAX]
        message = f"[배치 실패] batch_type={batch_type} elapsed={elapsed_sec}s error={error}"
        # 같은 문자가 traceback 에도 들어 있다 (error 에서 잘린 뒷부분이나 원인 예외에만 있을 수도 있음)
        trace = formatter.formatException((type(failure), failure, failure.__traceback__))
        writable_trace = trace.encode("utf-8", "backslashreplace").decode("utf-8")
        if writable_trace == trace:
            logger.error(message, exc_info=failure)
        else:
            # exc_info 로 넘기면 핸들러가 원래 문자로 traceback 을 다시 만들므로, 바꾼 traceback 을 메시지에 붙인다
            logger.error(f"{message}\n{writable_trace}")
        return JSONResponse(status_code=500, content={"batch_type": batch_type, "status": "failed",
                                                      "elapsed_sec": elapsed_sec, "error": error})

    logger.info(f"[배치 종료] batch_type={batch_type} status=completed elapsed={elapsed_sec}s")
    return JSONResponse(status_code=200, content={"batch_type": batch_type, "status": "completed",
                                                  "elapsed_sec": elapsed_sec})

# async def 로 바꾸지 않는다: 배치가 이벤트 루프를 막아 GET / (활성 검사)가 답하지 못하면 컨테이너가 재시작된다.
# (def 엔드포인트는 스레드 풀에서 돈다)
@app.post("/execute-batch")
def execute_batch(payload: BatchRequest, backgroundtasks: BackgroundTasks):
    """
    워커 엔드포인트.
    정기 배치(news, tweet, tweet_2nd)는 응답 전에 끝까지 실행하고, 끝나면 200·실패하면 500 을 JSON 본문으로 돌려준다.
    나머지(BACKGROUND_BATCH_TYPES)는 background 로 넘기고 바로 200(빈 본문)을 돌려준다.
    모르는 batch_type 이나 정기 배치에 정의되지 않은 키는 본문 검증에서 422 가 되어 여기까지 오지 않는다.
    """
    
    batch_type = payload.batch_type
    is_background = batch_type in BACKGROUND_BATCH_TYPES
    params = payload.params if is_background else payload.params.model_dump()
    logger.info(f"Worker received task for batch_type: {batch_type} with params: {params}")
    
    if is_background:
        if batch_type == 'tweet_rerun':
            base_ymd = params.get('base_ymd', None)
            backgroundtasks.add_task(run_tweet_rerun_batch, base_ymd)
        elif batch_type == "tweet_single_user":
            base_ymd = params.get('base_ymd', None)
            tweet_username = params.get('tweet_username', None)
            backgroundtasks.add_task(run_tweet_single_user_batch, base_ymd, tweet_username)
        elif batch_type == "tweet_daily_dup":
            base_ymd = params.get('base_ymd', None)
            mode = params.get('mode', 'default')
            backgroundtasks.add_task(run_tweet_daily_dup_batch, base_ymd, mode)

        logger.info(f"Successfully run batch.. batch will run background..: {batch_type}")
        return Response(status_code=200) # background 로 넘겼으면 200 OK (배치의 성공 여부는 알 수 없음)

    if batch_type == 'news':
        batch_func = run_news_batch
    elif batch_type == 'tweet':
        batch_func = run_tweet_batch
    elif batch_type == 'tweet_2nd':
        batch_func = run_tweet_2nd_batch
    return run_batch_and_respond(batch_type, batch_func)

def run_news_batch():
    base_ymd = dt.datetime.now(kst_timezone).strftime("%Y%m%d")
    
    news_crawler_zdnet.main('반도체', base_ymd)
    news_crawler_zdnet.main('자동차', base_ymd)
    news_crawler_zdnet.main('배터리', base_ymd)
    news_crawler_zdnet.main('컴퓨팅', base_ymd)
    
    news_crawler_thelec.main('반도체', base_ymd)
    news_crawler_thelec.main('배터리', base_ymd)
    news_crawler_thelec.main('방산에너지', base_ymd)
    
    news_crawler_etnews.main('전자', base_ymd)
    news_crawler_etnews.main('SW', base_ymd)
    news_crawler_etnews.main('IT', base_ymd)
    
    gcs_upload_json.main('zdnet', base_ymd)
    gcs_upload_json.main('thelec', base_ymd)
    gcs_upload_json.main('etnews', base_ymd)
    
    news_summarizer.main(base_ymd)
    
    # 임시 메일링 중단
    # pwd = os.environ.get('NVR_MAIL_PWD')
    # send_mail.main(pwd)
    
# 트윗 배치의 작업 폴더를 고정할 때 쓰는 환경 변수 (batch_work_dir 참고)
BATCH_WORK_DIR_ENV = "BATCH_WORK_DIR"

@contextlib.contextmanager
def batch_work_dir(batch_name: str):
    """
    배치 한 번이 수집 파일·요약 결과·메일 파일을 둘 작업 폴더를 내줍니다. 폴더는 블록에 들어갈 때 이미 만들어져 있습니다.
    같은 인스턴스에서 겹쳐 돌거나 이어서 도는 다른 실행의 파일을 읽지 않게, 실행마다 다른 폴더를 씁니다.
      - 환경 변수 BATCH_WORK_DIR 가 없거나 공백뿐이면: 새 임시 폴더. 블록을 나갈 때(예외·SystemExit 포함) 지웁니다.
      - 값이 있으면: 그 폴더 (상대 경로는 프로젝트 루트 기준, 없으면 만듦). 지우지 않습니다.
        로컬에서 결과 파일을 확인할 때 쓰는 값으로, 겹쳐 도는 실행끼리 폴더를 같이 쓰게 되므로 운영에서는 두지 않습니다.
    환경 변수는 import 할 때가 아니라 이 함수를 쓸 때 읽습니다.
    :param str batch_name: 배치 이름 (임시 폴더 이름의 앞부분과 로그에 씀)
    :return: 작업 폴더의 절대 경로를 내주는 컨텍스트 매니저
    """
    fixed_dir = os.environ.get(BATCH_WORK_DIR_ENV, "").strip()
    if fixed_dir:
        work_dir = os.path.abspath(os.path.join(pjt_home_path, fixed_dir))
        os.makedirs(work_dir, exist_ok=True)
        logger.info(f"[{batch_name}] 작업 폴더: {work_dir} ({BATCH_WORK_DIR_ENV} 지정, 배치가 끝나도 지우지 않음)")
        yield work_dir
        return

    with tempfile.TemporaryDirectory(prefix=f"{batch_name}_") as work_dir:
        logger.info(f"[{batch_name}] 작업 폴더: {work_dir} (임시 폴더, 배치가 끝나면 지움)")
        yield work_dir

def download_tweet_cookies() -> bool:
    """
    X(트위터) 로그인에 사용할 쿠키 파일을 GCS 에서 프로젝트 루트로 내려받습니다.
    :return: 성공하면 True, 실패하면(반환값이 0 이 아니거나 예외 발생) False
    """
    try:
        ret = gcs_download_json.download_gcs_to_local(file_name='tweet_cookies.json',
                                                      bucket_name='gcs-private-pjt-data',
                                                      gcs_base_path='config',
                                                      date_str='20000101',
                                                      local_file_path=pjt_home_path)
    except Exception as e:
        logger.error(f"tweet_cookies.json 다운로드 중 오류 발생: {e}", exc_info=True)
        return False

    if ret != 0:
        logger.error(f"tweet_cookies.json 다운로드 실패 (반환값: {ret}, 1: GCS 에 파일 없음, 2: 버킷 접근 오류)")
        return False

    return True

def prepare_tweet_collector():
    """
    환경 변수 TWEET_COLLECTOR 로 수집기를 고르고, 쿠키가 필요한 수집기면 쿠키 파일을 내려받습니다.
    (기본값은 쿠키 로그인 수집기라 지금과 같이 쿠키를 내려받은 뒤 tweet_scrapper_post.main 을 부른다. src/services/tweet_collector.py 참고)
    :return: 수집기, 쿠키를 내려받지 못했으면 None (배치 중단)
    """
    collector = tweet_collector.select_collector()
    if collector.needs_cookies and not download_tweet_cookies():
        logger.error("[쿠키 파일 오류] GCS 에서 tweet_cookies.json 을 내려받지 못해 배치를 중단합니다.")
        return None
    return collector

def run_tweet_batch():
    base_ymd = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%d")  # 기본값은 현재 날짜 (UTC 기준)

    # 배치가 어떻게 끝나든 작업 폴더를 지운 뒤에 알림을 처리하도록 감시기를 바깥에 둔다 (웹훅 설정이 없으면 아무것도 하지 않는다)
    with batch_alert.watch_batch("tweet") as watch:
        with batch_work_dir("tweet") as work_dir:
            collector = prepare_tweet_collector()
            if collector is None:
                watch.aborted(ABORT_COOKIE_DOWNLOAD, "쿠키 파일(tweet_cookies.json)을 내려받지 못했습니다")
                raise BatchFailed("쿠키 파일(tweet_cookies.json)을 내려받지 못해 트윗을 수집하지 못했습니다.")

            watch.collect_report = collector.collect(base_ymd, True, data_dir=work_dir)
            tweet_summarizer.main(base_ymd, data_dir=work_dir)

            # 임시 메일링 중단
            # pwd = os.environ.get('NVR_MAIL_PWD')
            # send_mail_tweet.main(pwd, base_ymd, data_dir=work_dir)

            count_tweet_posts(data_dir=work_dir)

def run_tweet_2nd_batch():
    base_ymd = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%d")  # 기본값은 현재 날짜 (UTC 기준)

    with batch_alert.watch_batch("tweet_2nd") as watch:
        with batch_work_dir("tweet_2nd") as work_dir:
            collector = prepare_tweet_collector()
            if collector is None:
                watch.aborted(ABORT_COOKIE_DOWNLOAD, "쿠키 파일(tweet_cookies.json)을 내려받지 못했습니다")
                raise BatchFailed("쿠키 파일(tweet_cookies.json)을 내려받지 못해 트윗을 수집하지 못했습니다.")

            watch.collect_report = collector.collect(base_ymd, True, tweet_usernames=tweet_scrapper_post.TARGET_USERNAMES_2ND, data_dir=work_dir)
            tweet_summarizer.main(base_ymd, tweet_usernames=tweet_scrapper_post.TARGET_USERNAMES_2ND, data_dir=work_dir)

            # 임시 메일링 중단
            # pwd = os.environ.get('NVR_MAIL_PWD')
            # send_mail_tweet.main(pwd, base_ymd, data_dir=work_dir)

            count_tweet_posts(tweet_usernames=tweet_scrapper_post.TARGET_USERNAMES_2ND, data_dir=work_dir)
    
def run_tweet_rerun_batch(base_ymd=None):

    if not base_ymd:
        base_ymd = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%d")  # 기본값은 현재 날짜 (UTC 기준)

    # 두 목록(TARGET_USERNAMES, TARGET_USERNAMES_2ND) 모두를 대상으로 하되, 해당 일자에 GCS 에 수집 파일이 있는 사용자만 요약한다.
    # (GCS 에 파일이 없는 사용자는 작업 폴더에 예전 실행의 {user}_posts.json 이 남아 있어도 처리하지 않는다)
    # 이미 요약한 게시물은 tweet_summarizer 가 누적 파일에서 재사용하므로 남은 것만 Gemini API 를 호출한다.
    target_usernames = list(dict.fromkeys(tweet_scrapper_post.TARGET_USERNAMES + tweet_scrapper_post.TARGET_USERNAMES_2ND))
    with batch_work_dir("tweet_rerun") as work_dir:
        tweet_usernames = gcs_download_json.download_gcs_posts_json_to_local(target_user_list=target_usernames,
                                                                             target_date=base_ymd,
                                                                             local_file_path=work_dir)

        if not tweet_usernames:
            logger.warning(f"GCS 에 {base_ymd} 일자 수집 파일(posts.json)이 있는 사용자가 없어 요약을 건너뜁니다.")
            return

        logger.info(f"tweet_rerun 대상 사용자 ({len(tweet_usernames)}/{len(target_usernames)}명): {tweet_usernames}")
        tweet_summarizer.main(base_ymd, tweet_usernames=tweet_usernames, data_dir=work_dir)

        # 임시 메일링 중단
        # pwd = os.environ.get('NVR_MAIL_PWD')
        # send_mail_tweet.main(pwd, base_ymd, data_dir=work_dir)

        count_tweet_posts(tweet_usernames=tweet_usernames, data_dir=work_dir)

def run_tweet_single_user_batch(base_ymd=None, tweet_username=None):
    
    if not base_ymd:
        base_ymd = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%d")  # 기본값은 현재 날짜 (UTC 기준)
        
    with batch_work_dir("tweet_single_user") as work_dir:
        collector = prepare_tweet_collector()
        if collector is None:
            return

        collector.collect(base_ymd, True, tweet_username, data_dir=work_dir)
    
def run_tweet_daily_dup_batch(base_ymd=None, mode='default'):
    
    if not base_ymd:
        base_ymd = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=1)).strftime("%Y%m%d")  # 기본값은 현재 날짜 - 1 day  (UTC 기준)
        
    with batch_work_dir("tweet_daily_dup") as work_dir:
        tweet_daily_dup_check.main(base_ymd, mode, data_dir=work_dir)

        pwd = os.environ.get('NVR_MAIL_PWD')
        send_mail_tweet.main(pwd, base_ymd, data_dir=work_dir)

    logger.info(f"tweet_daily_dup_batch for {base_ymd} Done!!")


def count_tweet_posts(tweet_usernames: list = None, data_dir: str = None):
    """
    작업 폴더에 저장된 수집 파일을 기준으로 카운트합니다.
    :param list tweet_usernames: 수집 대상 트위터 사용자 아이디 목록
    :param str data_dir: 수집 파일({user}_posts.json)이 있는 폴더. None 이면 {프로젝트}/data
    """

    # 데이터가 저장된 경로를 설정합니다.
    data_path = data_dir or os.path.join(pjt_home_path, 'data')

    # tweet_scrapper_post 모듈에서 타겟 사용자 리스트를 가져옵니다.
    if tweet_usernames is None:
        target_users = tweet_scrapper_post.TARGET_USERNAMES
    else:
        target_users = tweet_usernames

    post_counts = {}
    logger.info("Counting tweet posts...")

    for username in target_users:
        file_path = os.path.join(data_path, f"{username}_posts.json")
        try:
            with open(file_path, 'r', encoding='utf-8') as f:
                posts = json.load(f)
                # JSON 파일 안의 리스트 길이를 세어 게시글 수를 계산합니다.
                post_counts[username] = len(posts['data'])
                logger.info(f"Found {len(posts['data'])} posts for user '{username}' in {file_path}")
        except FileNotFoundError:
            logger.warning(f"File not found for user '{username}': {file_path}")
            post_counts[username] = 0  # 파일이 없으면 0개로 처리
        except json.JSONDecodeError:
            logger.error(f"Error decoding JSON for user '{username}': {file_path}")
            post_counts[username] = "Error: Invalid JSON file"
        except Exception as e:
            logger.error(f"An unexpected error occurred for user '{username}': {e}", exc_info=True)
            post_counts[username] = f"Error: {e}"

    df_post_cnt = pd.DataFrame([post_counts]).T
    df_post_cnt.columns = ['cnt']
    logger.info(f"post_counts ==> \n {df_post_cnt.to_markdown()}")

    return df_post_cnt
    
if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8080)
