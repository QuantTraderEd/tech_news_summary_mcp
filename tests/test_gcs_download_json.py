import os
import site
import logging
import pytest

from unittest.mock import MagicMock, call

from google.api_core.exceptions import Forbidden, PreconditionFailed

src_path = os.path.dirname(__file__)
pjt_home_path = os.path.join(src_path, os.pardir)
pjt_home_path = os.path.abspath(pjt_home_path)
site.addsitedir(pjt_home_path)

from src.services import gcs_download_json

# 실행: .venv/bin/python -m pytest tests/test_gcs_download_json.py -q
# 실제 GCS 에는 접근하지 않는다. 다운로드한 파일은 tmp_path 에만 쓴다.


# --- download_gcs_posts_json_to_local ---

def test_posts_download_returns_only_downloaded_users_in_input_order(mocker):
    """반환값이 0 인 사용자만, 입력 순서대로 반환한다 (1: GCS 에 파일 없음, 2: 접근 오류 는 제외)."""
    returns = {'a_posts.json': 0, 'b_posts.json': 1, 'c_posts.json': 0, 'd_posts.json': 2, 'e_posts.json': 0}
    mock_download = mocker.patch.object(gcs_download_json, 'download_gcs_to_local',
                                        side_effect=lambda file_name, date_str=None, **kw: returns[file_name])

    result = gcs_download_json.download_gcs_posts_json_to_local(target_user_list=['e', 'b', 'a', 'd', 'c'],
                                                                target_date='20261115')

    assert result == ['e', 'a', 'c']
    assert [c.args[0] for c in mock_download.call_args_list] == [
        'e_posts.json', 'b_posts.json', 'a_posts.json', 'd_posts.json', 'c_posts.json']
    assert all(c.kwargs['date_str'] == '20261115' for c in mock_download.call_args_list)


def test_posts_download_returns_empty_list_when_nothing_downloaded(mocker):
    mocker.patch.object(gcs_download_json, 'download_gcs_to_local', return_value=1)

    assert gcs_download_json.download_gcs_posts_json_to_local(target_user_list=['a', 'b'], target_date='20261115') == []


@pytest.mark.parametrize("empty_list", [None, []])
def test_posts_download_defaults_to_target_usernames(mocker, empty_list):
    """대상 목록이 없으면(None 또는 빈 목록) TARGET_USERNAMES 를 쓰고, 반환값은 내려받은 사용자만이다."""
    mocker.patch.object(gcs_download_json.tweet_scrapper_post, 'TARGET_USERNAMES', ['x', 'y', 'z'])
    mock_download = mocker.patch.object(gcs_download_json, 'download_gcs_to_local',
                                        side_effect=lambda file_name, **kw: 0 if file_name != 'y_posts.json' else 1)

    result = gcs_download_json.download_gcs_posts_json_to_local(target_user_list=empty_list, target_date='20261115')

    assert result == ['x', 'z']
    assert mock_download.call_count == 3


def test_download_posts_json_passes_local_file_path_only_when_given(mocker):
    """받을 폴더를 주면 사용자마다 그대로 넘기고, 주지 않으면 지금의 호출 모양 그대로 부른다 (기본 폴더는 download_gcs_to_local 이 정함)."""
    mock_download = mocker.patch.object(gcs_download_json, 'download_gcs_to_local', return_value=0)

    assert gcs_download_json.download_gcs_posts_json_to_local(['a', 'b'], '20261115') == ['a', 'b']
    assert mock_download.call_args_list == [call('a_posts.json', date_str='20261115'),
                                            call('b_posts.json', date_str='20261115')]

    mock_download.reset_mock()
    assert gcs_download_json.download_gcs_posts_json_to_local(['a', 'b'], '20261115', local_file_path='/work') == ['a', 'b']
    assert mock_download.call_args_list == [call('a_posts.json', date_str='20261115', local_file_path='/work'),
                                            call('b_posts.json', date_str='20261115', local_file_path='/work')]


# --- download_gcs_to_local (storage.Client 를 목 처리, 저장 위치는 tmp_path) ---

@pytest.fixture
def mock_storage(mocker):
    client = MagicMock()
    mocker.patch.object(gcs_download_json.storage, 'Client', return_value=client)
    return client


def test_download_returns_0_and_saves_file_under_given_directory(mock_storage, tmp_path):
    blob = mock_storage.bucket.return_value.blob.return_value
    blob.exists.return_value = True
    target_dir = tmp_path / "data"

    ret = gcs_download_json.download_gcs_to_local('u_posts.json', date_str='20261115', local_file_path=str(target_dir))

    assert ret == 0
    mock_storage.bucket.return_value.blob.assert_called_once_with('news_data/20261115/u_posts.json')
    blob.download_to_filename.assert_called_once_with(os.path.join(str(target_dir), 'u_posts.json'))
    assert target_dir.is_dir()


def test_download_returns_1_when_blob_missing(mock_storage, tmp_path):
    blob = mock_storage.bucket.return_value.blob.return_value
    blob.exists.return_value = False

    ret = gcs_download_json.download_gcs_to_local('u_posts.json', date_str='20261115', local_file_path=str(tmp_path))

    assert ret == 1
    blob.download_to_filename.assert_not_called()


def test_download_returns_2_when_bucket_access_fails(mock_storage, tmp_path):
    mock_storage.bucket.side_effect = Exception("no access")

    ret = gcs_download_json.download_gcs_to_local('u_posts.json', date_str='20261115', local_file_path=str(tmp_path))

    assert ret == 2


def test_download_reraises_when_download_fails(mock_storage, tmp_path):
    blob = mock_storage.bucket.return_value.blob.return_value
    blob.exists.return_value = True
    blob.download_to_filename.side_effect = OSError("disk error")

    with pytest.raises(OSError):
        gcs_download_json.download_gcs_to_local('u_posts.json', date_str='20261115', local_file_path=str(tmp_path))


# --- download_gcs_to_local: missing_ok (파일이 없는 것이 정상인 호출) ---

MISSING_MESSAGE = "GCS file 'gs://gcs-private-pjt-data/news_data/20261115/u_posts.json' does not exist!!"


def _logged(caplog):
    """이 모듈 로거의 (등급, 메시지) 목록"""
    return [(r.levelno, r.getMessage()) for r in caplog.records if r.name == gcs_download_json.logger.name]


def test_download_missing_blob_logs_info_without_error_when_missing_ok(mock_storage, tmp_path, caplog):
    """missing_ok=True 이고 파일이 없으면 1 을 돌려주고, ERROR 이상 기록 없이 INFO 기록만 남긴다."""
    blob = mock_storage.bucket.return_value.blob.return_value
    blob.exists.return_value = False
    caplog.set_level(logging.INFO, logger=gcs_download_json.logger.name)

    ret = gcs_download_json.download_gcs_to_local('u_posts.json', date_str='20261115', local_file_path=str(tmp_path),
                                                  missing_ok=True)

    assert ret == 1
    blob.download_to_filename.assert_not_called()
    assert _logged(caplog) == [(logging.INFO, MISSING_MESSAGE)]


@pytest.mark.parametrize("kwargs", [{}, {"missing_ok": False}], ids=["default", "false"])
def test_download_missing_blob_logs_error_unless_missing_ok(mock_storage, tmp_path, caplog, kwargs):
    """missing_ok 를 주지 않거나 False 이면 파일이 없을 때 지금처럼 ERROR 를 남긴다."""
    mock_storage.bucket.return_value.blob.return_value.exists.return_value = False
    caplog.set_level(logging.INFO, logger=gcs_download_json.logger.name)

    ret = gcs_download_json.download_gcs_to_local('u_posts.json', date_str='20261115', local_file_path=str(tmp_path),
                                                  **kwargs)

    assert ret == 1
    assert _logged(caplog) == [(logging.ERROR, MISSING_MESSAGE)]


@pytest.mark.parametrize("missing_ok", [False, True])
def test_download_success_is_the_same_regardless_of_missing_ok(mock_storage, tmp_path, caplog, missing_ok):
    blob = mock_storage.bucket.return_value.blob.return_value
    blob.exists.return_value = True
    caplog.set_level(logging.INFO, logger=gcs_download_json.logger.name)

    ret = gcs_download_json.download_gcs_to_local('u_posts.json', date_str='20261115', local_file_path=str(tmp_path),
                                                  missing_ok=missing_ok)

    assert ret == 0
    blob.download_to_filename.assert_called_once_with(os.path.join(str(tmp_path), 'u_posts.json'))
    assert [level for level, _ in _logged(caplog)] == [logging.INFO, logging.INFO]


@pytest.mark.parametrize("missing_ok", [False, True])
def test_download_bucket_access_error_is_the_same_regardless_of_missing_ok(mock_storage, tmp_path, caplog,
                                                                           missing_ok):
    """버킷 접근 오류는 파일 없음이 아니므로 missing_ok=True 여도 2 와 ERROR 다."""
    mock_storage.bucket.side_effect = Exception("no access")
    caplog.set_level(logging.INFO, logger=gcs_download_json.logger.name)

    ret = gcs_download_json.download_gcs_to_local('u_posts.json', date_str='20261115', local_file_path=str(tmp_path),
                                                  missing_ok=missing_ok)

    assert ret == 2
    assert [level for level, _ in _logged(caplog)] == [logging.ERROR]


@pytest.mark.parametrize("missing_ok", [False, True])
def test_download_failure_is_reraised_regardless_of_missing_ok(mock_storage, tmp_path, caplog, missing_ok):
    """내려받기 예외는 missing_ok=True 여도 ERROR 를 남기고 그대로 올린다."""
    blob = mock_storage.bucket.return_value.blob.return_value
    blob.exists.return_value = True
    blob.download_to_filename.side_effect = OSError("disk error")
    caplog.set_level(logging.INFO, logger=gcs_download_json.logger.name)

    with pytest.raises(OSError, match="disk error"):
        gcs_download_json.download_gcs_to_local('u_posts.json', date_str='20261115', local_file_path=str(tmp_path),
                                                missing_ok=missing_ok)

    assert [level for level, _ in _logged(caplog)] == [logging.INFO, logging.ERROR]


# --- download_bytes_with_generation (로컬 파일 없이 내용과 generation 을 함께 읽기) ---

def test_download_bytes_with_generation_returns_bytes_and_generation(mock_storage):
    """조회한 generation 을 조건으로 내려받아, 내용과 generation 이 같은 시점의 것이 되게 한다."""
    bucket = mock_storage.bucket.return_value
    blob = bucket.get_blob.return_value
    blob.generation = 7
    blob.download_as_bytes.return_value = "[\"한글 🚀\"]".encode("utf-8")

    result = gcs_download_json.download_bytes_with_generation('summarized_posts_agg.json', date_str='20261115')

    assert result == ("[\"한글 🚀\"]".encode("utf-8"), 7)
    mock_storage.bucket.assert_called_once_with('gcs-private-pjt-data')
    bucket.get_blob.assert_called_once_with('news_data/20261115/summarized_posts_agg.json')
    blob.download_as_bytes.assert_called_once_with(if_generation_match=7)
    blob.download_to_filename.assert_not_called()


def test_download_bytes_with_generation_missing_returns_none_and_zero(mock_storage):
    mock_storage.bucket.return_value.get_blob.return_value = None

    assert gcs_download_json.download_bytes_with_generation(
        'x.json', bucket_name='b', gcs_base_path='base', date_str='20261115') == (None, 0)
    mock_storage.bucket.assert_called_once_with('b')
    mock_storage.bucket.return_value.get_blob.assert_called_once_with('base/20261115/x.json')


@pytest.mark.parametrize("failing_step", ["bucket", "get_blob", "download"])
def test_download_bytes_with_generation_propagates_gcs_errors(mock_storage, failing_step):
    """GCS 예외는 반환 코드나 '파일 없음'으로 바꾸지 않고 그대로 올린다 (읽는 사이 파일이 바뀐 412 도 마찬가지)."""
    bucket = mock_storage.bucket.return_value
    blob = bucket.get_blob.return_value
    blob.generation = 7
    error = Forbidden("no access")
    if failing_step == "bucket":
        mock_storage.bucket.side_effect = error
    elif failing_step == "get_blob":
        bucket.get_blob.side_effect = error
    else:
        error = PreconditionFailed("changed while reading")
        blob.download_as_bytes.side_effect = error

    with pytest.raises(type(error)) as exc_info:
        gcs_download_json.download_bytes_with_generation('x.json', date_str='20261115')

    assert exc_info.value is error
