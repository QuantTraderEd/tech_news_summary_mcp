import os
import site
import json
import logging
import pytest

src_path = os.path.dirname(__file__)
pjt_home_path = os.path.join(src_path, os.pardir)
pjt_home_path = os.path.abspath(pjt_home_path)
site.addsitedir(pjt_home_path)

from src.services import tweet_daily_dup_check as dup_check

# 실행: .venv/bin/python -m pytest tests/test_tweet_daily_dup_check.py -q
# 실제 GCS 에는 접근하지 않는다. 파일은 tmp_path 에만 쓴다. 글은 지어낸 글이다.

AGG_FILE = 'summarized_posts_agg.json'
YMD = '20261115'
PREV_YMD = '20261114'
NEXT_YMD = '20261116'


def make_post(n, created_at='2026-11-15T01:00:00Z', **fields):
    return {'url': f'https://x.com/u/status/{n}', 'id': str(n), 'created_at': created_at, 'text': f'원문 {n}', **fields}


class FakeAggGcs:
    """일자 -> 누적 파일 내용(게시물 목록 또는 bytes). 예외를 넣으면 읽을 때 그 예외를 올린다"""

    def __init__(self):
        self.files = {}
        self.reads = []

    def read(self, file_name, date_str=None, **kwargs):
        self.reads.append((date_str, file_name))
        content = self.files.get(date_str)
        if content is None:
            return None, 0
        if isinstance(content, Exception):
            raise content
        if not isinstance(content, bytes):
            content = json.dumps(content, ensure_ascii=False, indent=4).encode('utf-8')
        return content, 7


@pytest.fixture
def project_data(tmp_path, monkeypatch):
    """프로젝트 폴더를 tmp_path/project 로 바꾸고 그 안의 빈 data 폴더를 돌려준다"""
    folder = tmp_path / 'project' / 'data'
    folder.mkdir(parents=True)
    monkeypatch.setattr(dup_check, 'pjt_home_path', str(tmp_path / 'project'))
    return folder


@pytest.fixture
def work_dir(tmp_path):
    folder = tmp_path / 'work'
    folder.mkdir()
    return folder


@pytest.fixture
def gcs(monkeypatch, project_data):
    fake = FakeAggGcs()

    def forbidden(*args, **kwargs):
        raise AssertionError('누적 파일을 로컬 파일로 내려받으면 안 됩니다')

    monkeypatch.setattr(dup_check.gcs_download_json, 'download_bytes_with_generation', fake.read)
    monkeypatch.setattr(dup_check.gcs_download_json, 'download_gcs_to_local', forbidden)
    return fake


def load(folder):
    return json.loads((folder / 'summarized_posts.json').read_text(encoding='utf-8'))


# --- download_agg_json ---

def test_download_agg_json_reads_in_memory_without_local_file(gcs, project_data):
    posts = [make_post(1, title='제목 半導体 🚀')]
    gcs.files[YMD] = posts

    assert dup_check.download_agg_json(YMD) == posts

    assert gcs.reads == [(YMD, AGG_FILE)]
    assert os.listdir(project_data) == []


@pytest.mark.parametrize('content, level', [
    (None, logging.WARNING),
    (b'[{"url": "cut', logging.ERROR),
    (b'', logging.ERROR),
], ids=['missing', 'broken_json', 'empty_file'])
def test_download_agg_json_missing_or_broken_returns_empty_list(gcs, caplog, content, level):
    """파일이 없거나 JSON 으로 읽지 못하면 로그를 남기고 빈 목록을 돌려준다."""
    gcs.files[YMD] = content

    assert dup_check.download_agg_json(YMD) == []

    assert [r.levelno for r in caplog.records if YMD in r.getMessage() and r.levelno >= logging.WARNING] == [level]


# --- main ---

def test_default_mode_writes_tagged_mail_file_in_data_dir(gcs, project_data, work_dir):
    """전일 누적에 url 이 있는 글에 [중복] 태그를 붙여 최신순으로 data_dir 에 쓴다. 프로젝트 data 폴더에는 쓰지 않는다."""
    gcs.files[YMD] = [
        make_post(1, '2026-11-15T01:00:00Z', title='제목1', summary='요약1'),
        make_post(2, '2026-11-15T03:00:00Z', title='제목2', summary='요약2'),
        make_post(3, '2026-11-15T02:00:00Z', translated_text='번역3'),
    ]
    gcs.files[PREV_YMD] = [make_post(1, title='전일 제목1'), make_post(3, translated_text='전일 번역3')]

    dup_check.main(YMD, data_dir=str(work_dir))

    assert os.listdir(work_dir) == ['summarized_posts.json']
    saved = load(work_dir)
    assert [p['id'] for p in saved] == ['2', '3', '1']
    assert [p.get('title') or p.get('translated_text') for p in saved] == ['제목2', '[중복] 번역3', '[중복] 제목1']
    assert gcs.reads == [(YMD, AGG_FILE), (PREV_YMD, AGG_FILE)]
    assert os.listdir(project_data) == []


def test_mix_mode_reads_two_dates_without_mixing_contents(gcs, project_data, work_dir):
    """
    기준 일자와 다음 일자의 누적을 따로 읽어 합친다: 같은 url 은 기준 일자 것이 남고, 다음 일자 폴더에만 있는 글은
    기준 일자에 쓴 글만 들어간다.
    """
    gcs.files[YMD] = [make_post(1, '2026-11-15T01:00:00Z', title='기준 제목1')]
    gcs.files[NEXT_YMD] = [
        make_post(1, '2026-11-15T01:00:00Z', title='다음 제목1'),
        make_post(2, '2026-11-15T23:00:00Z', title='다음 제목2'),
        make_post(3, '2026-11-16T01:00:00Z', title='다음 제목3'),
    ]

    dup_check.main(YMD, 'mix', data_dir=str(work_dir))

    assert [p['title'] for p in load(work_dir)] == ['다음 제목2', '기준 제목1']
    assert gcs.reads == [(YMD, AGG_FILE), (NEXT_YMD, AGG_FILE)]
    assert os.listdir(work_dir) == ['summarized_posts.json']
    assert os.listdir(project_data) == []


@pytest.mark.parametrize('content', [None, [], b'{broken'], ids=['missing', 'empty_list', 'broken_json'])
@pytest.mark.parametrize('mode', ['default', 'mix'])
def test_missing_base_agg_exits_1(gcs, work_dir, mode, content):
    """기준 일자의 누적이 없거나 비었거나 깨졌으면 메일용 파일을 쓰지 않고 종료 코드 1 로 끝난다."""
    gcs.files[YMD] = content
    gcs.files[PREV_YMD] = [make_post(1)]
    gcs.files[NEXT_YMD] = [make_post(1)]

    with pytest.raises(SystemExit) as exc:
        dup_check.main(YMD, mode, data_dir=str(work_dir))

    assert exc.value.code == 1
    assert os.listdir(work_dir) == []


@pytest.mark.parametrize('mode', ['default', 'mix'])
def test_missing_other_date_agg_saves_base_posts_only(gcs, work_dir, mode):
    """비교할 일자(전일·다음 일자)의 누적이 없으면 태그 없이 기준 일자 글만 저장한다."""
    gcs.files[YMD] = [make_post(1, title='제목1')]

    dup_check.main(YMD, mode, data_dir=str(work_dir))

    assert [p['title'] for p in load(work_dir)] == ['제목1']


@pytest.mark.parametrize('mode, failing_ymd', [
    ('default', YMD), ('default', PREV_YMD), ('mix', YMD), ('mix', NEXT_YMD)])
def test_gcs_error_exits_1_without_writing_mail_file(gcs, work_dir, mode, failing_ymd):
    """GCS 예외는 '파일 없음'으로 보지 않는다: 어느 일자에서 나든 메일용 파일을 쓰지 않고 종료 코드 1 로 끝난다."""
    for ymd in (PREV_YMD, YMD, NEXT_YMD):
        gcs.files[ymd] = [make_post(1)]
    gcs.files[failing_ymd] = OSError('no access')

    with pytest.raises(SystemExit) as exc:
        dup_check.main(YMD, mode, data_dir=str(work_dir))

    assert exc.value.code == 1
    assert os.listdir(work_dir) == []


@pytest.mark.parametrize('args', [(YMD,), (YMD, 'default'), (YMD, 'mix')], ids=['no_mode', 'default', 'mix'])
def test_default_data_dir_follows_pjt_home_path_at_call_time(gcs, project_data, args):
    """data_dir 를 주지 않으면 부르는 시점의 {프로젝트}/data 에 쓴다 (명령줄 실행과 같은 호출 모양)."""
    gcs.files[YMD] = [make_post(1, title='제목1')]

    dup_check.main(*args)

    assert os.listdir(project_data) == ['summarized_posts.json']
    assert [p['title'] for p in load(project_data)] == ['제목1']
