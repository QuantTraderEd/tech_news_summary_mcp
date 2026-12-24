import os
import site
import json
import logging
import pytest

from bs4 import BeautifulSoup

src_path = os.path.dirname(__file__)
pjt_home_path = os.path.join(src_path, os.pardir)
pjt_home_path = os.path.abspath(pjt_home_path)

site.addsitedir(pjt_home_path)

from src.services import send_mail_tweet

# 로깅 설정
logger = logging.getLogger(__file__)

# 단위테스트 실행 커멘드
# pytest -vs tests/test_send_mail_tweet.py
# create_email_body 는 순수 함수라 네트워크·파일·config.json 이 필요 없다.
# main 은 수신자 설정·메일 발송·GCS 업로드를 가짜로 바꾸고 tmp_path 의 파일로만 확인한다.

# HTML 에서 특수한 의미를 갖는 문자가 모두 들어 있는 값 (앞뒤 공백 없음)
NASTY = 'a<b & "q" \'s\' <think> </div>'
ISO = '2024-05-03T10:20:30Z'
ISO_DATE = '24.5.3'


def make_post(**overrides):
    post = {
        'url': 'https://example.com/status/1',
        'created_at': ISO,
        'text': '평범한 원문 텍스트입니다 정말로',
        'title': '평범한 제목',
        'summary': '* 첫째\n* 둘째',
        'translated_text': None,
    }
    post.update(overrides)
    return post


def parse(posts):
    html = send_mail_tweet.create_email_body(posts)
    return BeautifulSoup(html, 'html.parser')


def original_of(post_div):
    """'원문:' 레이블 뒤의 텍스트를 복원한다."""
    div = post_div.select_one('div.post-text')
    strong = div.find('strong')
    assert strong.get_text() == '원문:'
    text = ''.join(
        str(s) for s in strong.next_siblings if isinstance(s, str)
    )
    assert text.startswith(' ')
    return text[1:]


def summary_text_of(post_div):
    """요약 블록에서 '요약:' 레이블과 첫 <br> 이후를 복원한다. 실제 <br> 요소는 \\n 으로 바꾼다."""
    div = post_div.select_one('div.post-summary')
    parts = []
    seen_label_br = False
    for child in div.contents:
        if getattr(child, 'name', None) == 'strong':
            continue
        if getattr(child, 'name', None) == 'br':
            if not seen_label_br:
                seen_label_br = True
                continue
            parts.append('\n')
        elif getattr(child, 'name', None) is None:
            parts.append(str(child))
    return ''.join(parts).strip()


# ------------------------------------------------------------- 왕복 검증

def test_roundtrip_all_fields_bullet_summary():
    posts = [
        make_post(
            url='https://e.com/?a="1"&b=<2>',
            created_at=ISO,
            text='원문 ' + NASTY + ' 1',
            title='제목 ' + NASTY,
            summary=f'* 항목1 {NASTY}\n* 항목2 <script>alert(1)</script>\n* 항목3 &amp; 그대로',
        ),
        make_post(
            url="https://e.com/'x'?y=1&z=2",
            text='원문 ' + NASTY + ' 2',
            title='<h1>제목2</h1>',
            summary='* 단일 항목 a<b',
        ),
    ]
    soup = parse(posts)

    blocks = soup.select('div.post')
    assert len(blocks) == len(posts)
    for block, post in zip(blocks, posts):
        assert original_of(block) == post['text']
        assert block.select_one('h3.post-title').get_text() == f"{post['title']} ({ISO_DATE})"
        expected_items = [i.strip().lstrip('*').strip() for i in post['summary'].strip().split('\n*')]
        assert [li.get_text() for li in block.select('div.post-summary ul > li')] == expected_items
        link = block.select_one('a.post-link')
        assert link['href'] == post['url']
        assert link.get_text() == post['url']
        assert block.select_one('div.post-header').get_text() == f"게시일시: {post['created_at']}"


def test_roundtrip_non_bullet_summary():
    summary = f'첫줄 {NASTY}\n둘째줄 x<br>y\n셋째줄'
    soup = parse([make_post(summary=summary)])
    block = soup.select_one('div.post')
    assert summary_text_of(block) == summary
    # 코드가 만든 줄바꿈은 실제 <br> 요소이고, 줄바꿈이 2개이므로 요약 블록 안 <br> 은 레이블용 1개 + 2개
    assert len(block.select('div.post-summary br')) == 3
    assert block.select('div.post-summary ul') == []


def test_non_bullet_summary_br_is_real_element_not_text():
    html = send_mail_tweet.create_email_body([make_post(summary='줄1\n줄2')])
    assert '&lt;br&gt;' not in html
    soup = BeautifulSoup(html, 'html.parser')
    assert len(soup.select('div.post-summary br')) == 2  # 레이블 뒤 1개 + 줄바꿈 1개


def test_bullet_summary_is_real_ul_li():
    html = send_mail_tweet.create_email_body([make_post(summary='* 하나\n* 둘\n* 셋')])
    assert '&lt;ul&gt;' not in html and '&lt;li&gt;' not in html
    soup = BeautifulSoup(html, 'html.parser')
    assert [li.get_text() for li in soup.select('div.post-summary ul > li')] == ['하나', '둘', '셋']


def test_header_with_non_iso_created_at_roundtrip():
    created = '<b>2024 & "x"'
    soup = parse([make_post(created_at=created)])
    assert soup.select_one('div.post-header').get_text() == f'게시일시: {created}'
    # 날짜 파싱에 실패하면 제목 뒤 날짜는 비어 있다
    assert soup.select_one('h3.post-title').get_text() == '평범한 제목 ()'
    assert len(soup.select('div.post')) == 1


def test_iso_created_at_gives_date_in_title():
    soup = parse([make_post(created_at='2024-12-25T00:00:00+00:00')])
    assert soup.select_one('h3.post-title').get_text() == '평범한 제목 (24.12.25)'
    soup = parse([make_post(created_at=ISO)])
    assert soup.select_one('h3.post-title').get_text() == f'평범한 제목 ({ISO_DATE})'


# ---------------------------------------------------------- 번역문 전용

def test_translated_only_roundtrip():
    translated = '번역 a<b & "q"\n둘째줄 <script>alert(1)</script> 끝'
    soup = parse([make_post(summary=None, title=None, translated_text=translated)])
    block = soup.select_one('div.post')
    divs = block.select('div.post-text')
    assert len(divs) == 2  # 원문 + 번역문
    trans = divs[1]
    assert trans.find('strong').get_text() == '번역문:'
    assert trans.get_text().replace('번역문:', '', 1).strip() == translated.replace('\n', '') + f' ({ISO_DATE})'
    assert soup.find('script') is None
    assert block.select('div.post-summary') == []


def test_translated_literal_br_is_shown_as_text():
    """번역문에 든 리터럴 <br> 은 이제 태그가 아니라 글자로 보이는 것이 의도된 동작이다."""
    html = send_mail_tweet.create_email_body(
        [make_post(summary=None, title=None, translated_text='앞<br>뒤\n끝')])
    soup = BeautifulSoup(html, 'html.parser')
    trans = soup.select('div.post-text')[1]
    assert trans.get_text().replace('번역문:', '', 1).strip() == f'앞<br>뒤끝 ({ISO_DATE})'
    # 번역문 블록의 <br> 요소는 레이블 뒤 1개뿐
    assert len(trans.select('br')) == 1


def test_summary_takes_priority_over_translation():
    soup = parse([make_post(translated_text='번역문 내용')])
    block = soup.select_one('div.post')
    assert len(block.select('div.post-text')) == 1
    assert block.select_one('div.post-summary') is not None


def test_empty_translation_shows_only_original():
    """한국어 게시글은 번역문이 빈 문자열이므로 원문만 표시한다."""
    soup = parse([make_post(summary=None, title=None, translated_text='')])
    block = soup.select_one('div.post')
    assert len(block.select('div.post-text')) == 1
    assert '번역문:' not in block.get_text()


# ------------------------------------------------------------ 주입 방어

def test_script_injection_creates_no_script_element():
    payload = '<script>alert(1)</script></div></div>'
    posts = [
        make_post(url=payload, created_at=payload, text='원문 ' + payload, title=payload,
                  summary=f'* {payload}\n* x{payload}'),
        make_post(summary=f'비불릿 {payload}'),
        make_post(summary=None, title=None, translated_text=payload),
    ]
    soup = parse(posts)
    assert soup.find('script') is None
    assert len(soup.select('div.post')) == 3
    # </div> 주입으로 container 밖으로 구조가 깨지지 않았는지
    assert len(soup.select('div.container > div.post')) == 3


def test_href_attribute_escape_blocked():
    url = 'https://e.com/" onclick="alert(1)" data-x="'
    soup = parse([make_post(url=url)])
    a = soup.select_one('a.post-link')
    assert a['href'] == url
    assert set(a.attrs.keys()) == {'href', 'class'}
    assert a.get('onclick') is None
    assert a.get_text() == url


def test_url_with_ampersand_roundtrip():
    url = 'https://example.com/a?x=1&y=2'
    a = parse([make_post(url=url)]).select_one('a.post-link')
    assert a['href'] == url
    assert a.get_text() == url


# ------------------------------------------- 길이 검사는 원래 값 기준

def test_short_text_is_excluded_by_original_length():
    # 13자: 이스케이프하면 '&lt;' 로 길어져 15자를 넘지만, 원래 값 기준이라 제외돼야 한다
    short = '<' * 13
    assert len(short) < 15
    soup = parse([make_post(text=short), make_post(text='충분히 길고 평범한 원문 텍스트입니다')])
    blocks = soup.select('div.post')
    assert len(blocks) == 1
    assert original_of(blocks[0]) == '충분히 길고 평범한 원문 텍스트입니다'


def test_length_boundary_14_excluded_15_included():
    t14, t15 = '<' * 14, '<' * 15
    soup = parse([make_post(text=t14), make_post(text=t15)])
    blocks = soup.select('div.post')
    assert len(blocks) == 1
    assert original_of(blocks[0]) == t15


# ------------------------------------------------------------ 평범한 입력

def test_plain_input_text_unchanged():
    post = make_post()
    html = send_mail_tweet.create_email_body([post])
    soup = BeautifulSoup(html, 'html.parser')
    block = soup.select_one('div.post')
    assert original_of(block) == post['text']
    assert block.select_one('h3.post-title').get_text() == f"평범한 제목 ({ISO_DATE})"
    assert [li.get_text() for li in block.select('li')] == ['첫째', '둘째']
    assert block.select_one('a.post-link')['href'] == post['url']
    assert '&amp;' not in html.split('<body>')[1] and '&lt;' not in html.split('<body>')[1]


def test_empty_posts_returns_notice():
    assert send_mail_tweet.create_email_body([]) == "<p>표시할 게시물 데이터가 없습니다.</p>"


def test_missing_optional_fields_use_defaults():
    # url, created_at 이 없으면 기본값('#', '날짜 정보 없음')이 쓰이고 예외가 없어야 한다
    soup = parse([{'text': '충분히 긴 원문 텍스트 a<b 입니다', 'translated_text': '번역 <i>'}])
    block = soup.select_one('div.post')
    assert block.select_one('div.post-header').get_text() == '게시일시: 날짜 정보 없음'
    assert block.select_one('a.post-link')['href'] == '#'
    assert original_of(block) == '충분히 긴 원문 텍스트 a<b 입니다'


def test_block_count_matches_input_with_many_special_posts():
    posts = [make_post(text=f'원문 <{i}> & "q" 충분히 긴 텍스트', title=f'<h{i}>') for i in range(6)]
    soup = parse(posts)
    assert len(soup.select('div.post')) == 6
    assert [h.get_text() for h in soup.select('h3.post-title')] == [f'<h{i}> ({ISO_DATE})' for i in range(6)]


# ------------------------------------------------- image_urls 는 메일에 영향 없음

IMAGE_URLS = ['https://pbs.twimg.com/media/AbC123?format=jpg&name=large',
              'https://pbs.twimg.com/media/XyZ789?format=png&name=large']


@pytest.mark.parametrize("overrides", [
    {},  # 요약이 있는 게시글
    {'summary': None, 'title': None, 'translated_text': '번역문만 있는 게시글입니다'},  # 번역문만 있는 게시글
], ids=["with_summary", "translated_only"])
def test_image_urls_do_not_change_email_html(overrides):
    """게시글에 image_urls 가 있어도 메일 HTML 은 없을 때와 같고, URL 문자열은 HTML 에 들어가지 않는다."""
    without_field = [make_post(**overrides)]
    with_field = [make_post(image_urls=list(IMAGE_URLS), **overrides)]

    html_without = send_mail_tweet.create_email_body(without_field)
    html_with = send_mail_tweet.create_email_body(with_field)

    assert html_with == html_without
    assert 'pbs.twimg.com' not in html_with
    for url in IMAGE_URLS:
        assert url not in html_with
        assert url.replace('&', '&amp;') not in html_with
    assert BeautifulSoup(html_with, 'html.parser').select('img') == []


def test_image_urls_empty_list_does_not_change_email_html():
    """image_urls 가 빈 목록이어도 메일 HTML 은 필드가 없을 때와 같다."""
    assert (send_mail_tweet.create_email_body([make_post(image_urls=[])])
            == send_mail_tweet.create_email_body([make_post()]))


# ------------------------------------------------- main 의 작업 폴더 (data_dir)

@pytest.fixture
def mail_env(tmp_path, monkeypatch, mocker):
    """
    수신자 설정(config.json)·메일 발송·GCS 업로드를 가짜로 바꾸고, 프로젝트 폴더를 tmp_path/project 로 바꾼다.
    프로젝트 data 폴더와 작업 폴더(work)에는 서로 다른 메일용 파일을 둔다.
    """
    project_data, work = tmp_path / 'project' / 'data', tmp_path / 'work'
    for folder, title in ((project_data, '프로젝트 폴더 글'), (work, '작업 폴더 글')):
        folder.mkdir(parents=True)
        (folder / 'summarized_posts.json').write_text(json.dumps([make_post(title=title)]), encoding='utf-8')
    monkeypatch.setattr(send_mail_tweet, 'pjt_home_path', str(tmp_path / 'project'))
    monkeypatch.setattr(send_mail_tweet.send_mail, 'load_recv_emails_from_config', lambda: ['a@example.com'])
    return {
        'project_data': project_data, 'work': work,
        'send': mocker.patch.object(send_mail_tweet, 'send_email_with_tweet'),
        'upload': mocker.patch.object(send_mail_tweet.gcs_upload_json, 'upload_local_file_to_gcs', return_value=0),
    }


def _assert_mailed_from(env, folder, other, title, other_title):
    """folder 의 메일용 파일로 만든 HTML 을 folder 에 쓰고, 그 파일을 올리고, 같은 본문을 보냈는지 확인한다."""
    html_files = [name for name in os.listdir(folder) if name != 'summarized_posts.json']
    assert len(html_files) == 1
    assert html_files[0].startswith('summarized_posts_') and html_files[0].endswith('_20261115.html')
    html_path = folder / html_files[0]
    body = html_path.read_text(encoding='utf-8')
    assert title in body and other_title not in body
    env['upload'].assert_called_once_with(str(html_path), date_str='20261115')
    env['send'].assert_called_once()
    assert env['send'].call_args.args[-1] == body
    assert os.listdir(other) == ['summarized_posts.json']


def test_main_reads_mail_file_and_writes_html_in_data_dir(mail_env):
    send_mail_tweet.main('fake-pwd', '20261115', data_dir=str(mail_env['work']))

    _assert_mailed_from(mail_env, mail_env['work'], mail_env['project_data'], '작업 폴더 글', '프로젝트 폴더 글')


def test_main_default_data_dir_follows_pjt_home_path_at_call_time(mail_env):
    """data_dir 를 주지 않으면 부르는 시점의 {프로젝트}/data 에서 읽고 쓴다 (명령줄 실행과 같은 호출 모양)."""
    send_mail_tweet.main('fake-pwd', '20261115')

    _assert_mailed_from(mail_env, mail_env['project_data'], mail_env['work'], '프로젝트 폴더 글', '작업 폴더 글')


def test_main_missing_mail_file_in_data_dir_exits_1_without_using_project_data(mail_env):
    """작업 폴더에 메일용 파일이 없으면 프로젝트 data 폴더의 (예전) 파일로 대신하지 않고 종료 코드 1 로 끝난다."""
    (mail_env['work'] / 'summarized_posts.json').unlink()

    with pytest.raises(SystemExit) as exc:
        send_mail_tweet.main('fake-pwd', '20261115', data_dir=str(mail_env['work']))

    assert exc.value.code == 1
    mail_env['send'].assert_not_called()
    mail_env['upload'].assert_not_called()
    assert os.listdir(mail_env['work']) == []
