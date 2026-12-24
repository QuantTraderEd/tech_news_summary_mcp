import os
import sys
import site
import logging

from google.cloud import storage

src_path = os.path.dirname(__file__)
pjt_home_path = os.path.join(src_path, os.pardir, os.pardir)
pjt_home_path = os.path.abspath(pjt_home_path)
site.addsitedir(pjt_home_path)

# 로깅 설정
logger = logging.getLogger(__file__)
formatter = logging.Formatter('%(asctime)s [%(levelname)s] %(filename)s %(lineno)d: %(message)s', datefmt='%Y-%m-%d %H:%M:%S')
logger.setLevel(logging.INFO)
stream_log = logging.StreamHandler(sys.stdout)
stream_log.setFormatter(formatter)
logger.addHandler(stream_log)

from src.services import tweet_scrapper_post

def download_gcs_to_local(
    file_name: str,
    bucket_name: str ='gcs-private-pjt-data', 
    gcs_base_path: str ='news_data', 
    date_str: str ='20000101',
    local_file_path: str = f'{pjt_home_path}/data',
    missing_ok: bool = False):
    
    """
    Google Cloud Storage에서 파일을 로컬로 다운로드합니다.

    Args:
        file_name (str): 다운로드할 GCS 내의 파일 이름 (예: 'news_data.json').
        bucket_name (str): GCS 버킷 이름.
        gcs_base_path (str): GCS 버킷 내의 기본 경로 (예: 'news_data').
        date_str (str, optional): GCS 경로에 사용할 날짜 문자열 (YYYYMMDD 형식).
                                  지정하지 않으면 과거 날짜 (20000101) 를 사용합니다.
        local_file_path (str): 파일을 저장할 로컬 디렉토리 경로.
        missing_ok (bool): 파일이 없는 것이 정상인 호출이면 True. GCS에 파일이 없을 때 ERROR 대신 INFO 로 남깁니다 (반환값은 같음).

    Returns:
        int: 0: 성공, 1: GCS에 파일 없음, 2: GCS 접근 오류
    """
    storage_client = storage.Client()
    try:
        bucket = storage_client.bucket(bucket_name)
    except Exception as e:
        logger.error(f"bucket '{bucket_name}': can not access!! {e}")
        return 2

    gcs_source_path = f"{gcs_base_path}/{date_str}/{file_name}"
    blob = bucket.blob(gcs_source_path)

    if not blob.exists():
        log_level = logging.INFO if missing_ok else logging.ERROR
        logger.log(log_level, f"GCS file 'gs://{bucket_name}/{gcs_source_path}' does not exist!!")
        return 1

    # 로컬 저장 경로 확인 및 생성
    os.makedirs(local_file_path, exist_ok=True)
    destination_file_name = os.path.join(local_file_path, file_name)

    logger.info(f"start download 'gs://{bucket_name}/{gcs_source_path}' to '{destination_file_name}'...")

    try:
        blob.download_to_filename(destination_file_name)
        logger.info(f"finish to download '{file_name}' to '{destination_file_name}'!!!")
    except Exception as e:
        logger.error(f"'{file_name}' download fail!!! => {e}")
        raise

    return 0
    
def download_bytes_with_generation(
    file_name: str,
    bucket_name: str = 'gcs-private-pjt-data',
    gcs_base_path: str = 'news_data',
    date_str: str = '20000101') -> tuple:
    """
    GCS 파일을 로컬 파일을 거치지 않고 메모리로 읽어, 내용과 그 내용의 generation 을 함께 돌려줍니다.
    generation 은 gcs_upload_json.upload_bytes_if_generation_match 의 조건으로 쓰면, 읽은 뒤 다른 실행이 바꾼 파일을
    덮어쓰지 않습니다. 조회한 generation 을 조건으로 내려받으므로 내용과 generation 은 항상 같은 시점의 것입니다.

    Args:
        file_name (str): GCS 내의 파일 이름 (예: 'summarized_posts_agg.json').
        bucket_name (str): GCS 버킷 이름.
        gcs_base_path (str): GCS 버킷 내의 기본 경로 (예: 'news_data').
        date_str (str, optional): GCS 경로에 사용할 날짜 문자열 (YYYYMMDD 형식).
                                  지정하지 않으면 과거 날짜 (20000101) 를 사용합니다.

    Returns:
        tuple: (내용 bytes, generation int). 파일이 없으면 (None, 0)

    Raises:
        Exception: GCS 예외는 그대로 올립니다 (download_gcs_to_local 과 달리 정수 반환 코드로 바꾸지 않음).
    """
    gcs_source_path = f"{gcs_base_path}/{date_str}/{file_name}"

    try:
        blob = storage.Client().bucket(bucket_name).get_blob(gcs_source_path)
        if blob is None:
            logger.info(f"GCS file 'gs://{bucket_name}/{gcs_source_path}' does not exist.")
            return None, 0
        generation = blob.generation
        content = blob.download_as_bytes(if_generation_match=generation)
    except Exception as e:
        logger.error(f"'gs://{bucket_name}/{gcs_source_path}' read fail!!! => {e}")
        raise

    logger.info(f"finish to read 'gs://{bucket_name}/{gcs_source_path}' (generation {generation}, {len(content)} bytes)")
    return content, generation

def download_gcs_posts_json_to_local(target_user_list: list = None, target_date: str = '20000101',
                                     local_file_path: str = None) -> list:
    """
    GCS {target_date}/ 의 {user}_posts.json 파일을 로컬 디렉토리로 다운로드합니다.

    Args:
        target_user_list (list, optional): 대상 트위터 사용자 아이디 목록. 비어 있으면 TARGET_USERNAMES 를 사용합니다.
        target_date (str): GCS 경로에 사용할 날짜 문자열 (YYYYMMDD 형식).
        local_file_path (str, optional): 파일을 저장할 로컬 디렉토리 경로. 주지 않으면 download_gcs_to_local 의 기본값(data 디렉토리)을 씁니다.

    Returns:
        list: 실제로 다운로드한(download_gcs_to_local 반환값 0) 사용자 목록 (target_user_list 순서)
    """
    if not target_user_list:
        target_user_list = tweet_scrapper_post.TARGET_USERNAMES

    download_kwargs = {'local_file_path': local_file_path} if local_file_path else {}

    downloaded_users = []
    for target_user in target_user_list:
        file_name = f"{target_user}_posts.json"
        ret = download_gcs_to_local(file_name, date_str=target_date, **download_kwargs)
        logger.info(f"ret => {ret}")
        if ret == 0:
            downloaded_users.append(target_user)

    return downloaded_users


if __name__ == '__main__':
    download_gcs_posts_json_to_local(target_date='20250713')