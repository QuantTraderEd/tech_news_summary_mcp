import os
import sys
import logging
import traceback
import datetime as dt

import pytz
from google.api_core.exceptions import PreconditionFailed
from google.cloud import storage

src_path = os.path.dirname(__file__)
pjt_home_path = os.path.join(src_path, os.pardir, os.pardir)
pjt_home_path = os.path.abspath(pjt_home_path)

# 로깅 설정
logger = logging.getLogger(__file__)
formatter = logging.Formatter('%(asctime)s [%(levelname)s] %(filename)s %(lineno)d: %(message)s', datefmt='%Y-%m-%d %H:%M:%S')
logger.setLevel(logging.INFO)
stream_log = logging.StreamHandler(sys.stdout)
stream_log.setFormatter(formatter)
logger.addHandler(stream_log)

kst_timezone = pytz.timezone('Asia/Seoul')

class GcsGenerationConflict(Exception):
    """조건부 쓰기의 generation 조건이 맞지 않아(읽은 뒤 다른 실행이 파일을 바꾸거나 만들어) 올리지 않았을 때의 예외"""

def upload_local_file_to_gcs(local_file_path: str, 
                             bucket_name: str ='gcs-private-pjt-data', 
                             gcs_base_path: str ='news_data', 
                             date_str: str ='20000101'):
    """
    로컬 파일을 Google Cloud Storage로 업로드합니다.

    Args:
        local_file_path (str): JSON 경로 + 파일이름 (예: '/data/news_data.json').
        bucket_name (str): GCS 버킷 이름.
        gcs_base_path (str): GCS 버킷 내의 기본 경로 (예: 'news_data').
        date_str (str, optional): GCS 경로에 사용할 날짜 문자열 (YYYYMMDD 형식).
                                  지정하지 않으면 과거 날짜 (20000101) 를 사용합니다.
    Returns:
        int: 0: 성공, 1: 로컬파일 없음, 2: gcs 접근 애러
    """
    if not os.path.exists(local_file_path):
        logger.error(f"local data file '{local_file_path}' doesn't exist!!")
        return 1

    storage_client = storage.Client()
    try:
        bucket = storage_client.bucket(bucket_name)
    except Exception as e:
        logger.error(f"bucket '{bucket_name}': can not access!! {e}")
        return 2

    gcs_destination_path = f"{gcs_base_path}/{date_str}/"

    logger.info(f"start upload '{local_file_path}' file to 'gs://{bucket_name}/{gcs_destination_path}'...")
        
    filename = os.path.basename(local_file_path)
    blob_name = f"{gcs_destination_path}{filename}"
    blob = bucket.blob(blob_name)

    try:
        blob.upload_from_filename(local_file_path)
        logger.info(f"finish to upload '{filename}' to 'gs://{bucket_name}/{blob_name}'!!!")
    except Exception as e:
        logger.error(f"'{filename}' upload fail!!! => {e}")
        raise
    
    return 0
            
def upload_bytes_if_generation_match(content: bytes,
                                     file_name: str,
                                     generation: int,
                                     bucket_name: str = 'gcs-private-pjt-data',
                                     gcs_base_path: str = 'news_data',
                                     date_str: str = '20000101',
                                     content_type: str = 'application/json') -> int:
    """
    GCS 파일의 지금 generation 이 읽을 때와 같을 때만 내용을 올립니다. (다른 실행의 변경을 덮어쓰지 않는 조건부 쓰기)

    Args:
        content (bytes): 올릴 내용.
        file_name (str): GCS 내의 파일 이름 (예: 'summarized_posts_agg.json').
        generation (int): 읽을 때의 generation (gcs_download_json.download_bytes_with_generation 의 반환값, 또는 이 함수가
                          직전에 돌려준 값). 0 은 "파일이 없을 때만 만든다"입니다.
        bucket_name (str): GCS 버킷 이름.
        gcs_base_path (str): GCS 버킷 내의 기본 경로 (예: 'news_data').
        date_str (str, optional): GCS 경로에 사용할 날짜 문자열 (YYYYMMDD 형식).
                                  지정하지 않으면 과거 날짜 (20000101) 를 사용합니다.
        content_type (str): 올릴 파일의 content type.

    Returns:
        int: 올린 파일의 새 generation (이어서 다시 쓸 때의 조건)

    Raises:
        GcsGenerationConflict: 조건이 맞지 않아 올리지 않았을 때
        Exception: 그 밖의 GCS 예외는 그대로 올립니다.
    """
    blob_name = f"{gcs_base_path}/{date_str}/{file_name}"

    try:
        blob = storage.Client().bucket(bucket_name).blob(blob_name)
        blob.upload_from_string(content, content_type=content_type, if_generation_match=generation)
    except PreconditionFailed as e:
        raise GcsGenerationConflict(f"'gs://{bucket_name}/{blob_name}' 이 읽은 뒤 바뀌어 올리지 않았습니다 "
                                    f"(조건 generation {generation})") from e
    except Exception as e:
        logger.error(f"'{file_name}' upload fail!!! => {e}")
        raise

    logger.info(f"finish to upload '{file_name}' to 'gs://{bucket_name}/{blob_name}' "
                f"(generation {generation} -> {blob.generation})")
    return blob.generation

def main(target_news_site: str, base_ymd: str):
    """
    articles.json 파일 GCS 업로드 메인 배치
    :param str target_news_site: 뉴스 수집 사이트 이름 (zdnet, thelec, etnews)
    :param str base_ymd: GCS 업로드 날짜 (yyyymmdd)  
    :return: None
    """
    
    local_data_dir=f'{pjt_home_path}/data'
    try:
        for filename in os.listdir(local_data_dir):
            if filename.endswith('.json') and filename.startswith(target_news_site):
                local_file_path = os.path.join(local_data_dir, filename)
                upload_local_file_to_gcs(local_file_path, date_str=base_ymd)
            else:
                logger.info(f"skip target file...: '{filename}'")
    except Exception:
        err_msg = traceback.format_exc()
        logger.error(err_msg)
        sys.exit(1)

if __name__ == "__main__":
    import argparse
    
    parser = argparse.ArgumentParser('articles.json 파일 GCS 업로드')
    
    # target_news_site 인자 추가
    parser.add_argument(
        "target_news_site",
        type=str,        
        default="zdnet",
        choices=["zdnet", "thelec", "etnews"],
        help="뉴스 수집 사이트 [%(choices)s] default=[%(default)s]",
        metavar='target_news_site',
        nargs='?'
    )
    
    # base_ymd 인자 추가
    parser.add_argument(
        "base_ymd",
        type=str,
        default=dt.datetime.now(kst_timezone).strftime("%Y%m%d"), # 기본값은 현재 날짜
        help="뉴스 데이터 기준 일자 (yyyymmdd), 미입력 시 현재 날짜가 기본값",
        nargs='?'
    )
    
    args = parser.parse_args()

    # base_ymd 유효성 검증
    try:
        dt.datetime.strptime(args.base_ymd, "%Y%m%d")
    except ValueError:
        parser.error(f"잘못된 날짜 형식입니다: {args.base_ymd}. yyyymmdd 형식으로 입력해주세요.")

    main(target_news_site=args.target_news_site, base_ymd=args.base_ymd)
    