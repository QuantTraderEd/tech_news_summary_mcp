import os
import sys
import site
import logging
import traceback
import re
import json
import time  # 재시도 대기는 news_crawler_common 이 한다. 테스트가 이 모듈 이름으로 time.sleep 을 바꾸므로 남겨 둔다.
import datetime as dt

from http.cookiejar import DefaultCookiePolicy
from typing import List, Dict

import pytz
import requests
from bs4 import BeautifulSoup
from fake_useragent import UserAgent

src_path = os.path.dirname(__file__)
pjt_home_path = os.path.join(src_path, os.pardir, os.pardir)
pjt_home_path = os.path.abspath(pjt_home_path)

site.addsitedir(pjt_home_path)
from src.services import news_crawler_common

# 로깅 설정
logger = logging.getLogger(__file__)
formatter = logging.Formatter('%(asctime)s [%(levelname)s] %(filename)s %(lineno)d: %(message)s', datefmt='%Y-%m-%d %H:%M:%S')
logger.setLevel(logging.INFO)
stream_log = logging.StreamHandler(sys.stdout)
stream_log.setFormatter(formatter)
logger.addHandler(stream_log)

kst_timezone = pytz.timezone('Asia/Seoul')

# 날짜 파싱 실패 시 반환하는 값. 충분히 오래된 날짜라 수집 기간 필터에서 제외된다.
# (dt.datetime.min 은 kst_timezone.localize() 에서 OverflowError 를 일으켜 사용할 수 없음)
PARSE_FAILED_DATETIME = dt.datetime(1970, 1, 1)

# HTTP 요청 설정. 값은 공통 모듈에 있고, 이 모듈 이름으로도 쓸 수 있게 내보낸다.
REQUEST_TIMEOUT_SEC = news_crawler_common.REQUEST_TIMEOUT_SEC
MAX_REQUEST_ATTEMPTS = news_crawler_common.MAX_REQUEST_ATTEMPTS
RETRY_BACKOFF_SEC = news_crawler_common.RETRY_BACKOFF_SEC

# 목록을 읽는 최대 쪽수
ZDNET_MAX_PAGES = 8
# 목록 쪽 요청이 이만큼 이어서 실패하면 목록 읽기를 멈춘다.
MAX_CONSECUTIVE_PAGE_FAILURES = 2

class NewsCrawler_ZDNet:
    """
    지정된 뉴스 웹사이트에서 기사를 크롤링하는 클래스.
    현재 ZDNet Korea의 반도체 뉴스 섹션에 맞춰져 있습니다.

    요청은 모두 세션 하나로 보내 접속을 다시 씁니다. 다 쓴 뒤에는 close() 로 닫습니다.
    요청마다 접속을 새로 열면 사이트가 막는다. 2026-12-24 실제 확인에서 두 번 모두 약 120초 동안 접속 64번 뒤에
    ConnectTimeout 이 이어졌고, 요청 사이를 0.5초 띄워도 같았다(관찰한 것이고 사이트 설정을 확인한 것은 아니다).
    """

    def __init__(self, base_url: str):
        self.base_url = base_url
        # 랜덤 User-Agent 생성 (데스크톱만)
        self.ua = UserAgent(platforms=news_crawler_common.UA_PLATFORMS)
        self._update_headers()
        self._guard = news_crawler_common.FailureGuard()  # 기사 요청의 연속 실패 차단

        # 접속만 다시 쓴다. 받은 쿠키가 다음 요청에 실리지 않게 모든 도메인의 쿠키를 받지 않는다.
        self.session = requests.Session()
        self.session.cookies.set_policy(DefaultCookiePolicy(allowed_domains=[]))
        
        self.end_date = dt.datetime.now(kst_timezone)
        self.start_date = self.end_date - dt.timedelta(days=3)
        
        logger.info(f"ZDNet NewsCrawler initialized for base URL: {self.base_url}")
        
    def close(self):
        """세션을 닫아 열어 둔 접속을 정리합니다."""
        self.session.close()

    def set_target_date_range(self, start_date: dt.datetime, end_date: dt.datetime):
        """
        뉴스 기사 필터링 일자 설정 함수
        """
        self.start_date = start_date
        self.end_date = end_date
        logger.info(f"start_date=> {start_date}")
        logger.info(f"end_date=> {end_date}")
        
    def _update_headers(self):
        """랜덤한 데스크톱 User-Agent를 사용하여 헤더를 업데이트합니다."""
        self.headers = news_crawler_common.build_headers(
            news_crawler_common.pick_desktop_user_agent(self.ua))

    def _get_with_retry(self, url: str) -> requests.Response:
        """
        헤더를 새로 만들어 크롤러의 세션으로 GET 요청을 보냅니다. 한 요청의 재시도는 같은 헤더로 합니다.
        재시도 대상과 실패 시 던지는 예외는 news_crawler_common.get_with_retry() 를 따릅니다.
        """
        self._update_headers()
        return news_crawler_common.get_with_retry(url, self.headers, session=self.session)

    def _parse_date(self, datetime_str: str) -> dt.datetime:
        """
        날짜 문자열을 datetime 객체로 파싱합니다.
        ZDNet 날짜 형식: YYYY.MM.DD AM HH:MM  (예: 2025.05.23 AM 11:22)
        """
        try:
            return dt.datetime.strptime(datetime_str, "%Y.%m.%d %p %I:%M")
        except ValueError as e:
            logger.error(f"Failed to parse date string '{datetime_str}': {e}")
            return PARSE_FAILED_DATETIME  # 파싱 실패 시 매우 오래된 날짜 반환하여 필터링되도록 함
        
    def _parse_date_from_link(self, article_link: str):
        # 정규 표현식을 사용하여 숫자 부분 추출
        match = re.search(r'no=(\d+)', article_link)

        if match:
            # 추출된 숫자 문자열
            datetime_str = match.group(1)
            # datetime 객체로 파싱
            # %Y: 년도 (4자리), %m: 월 (2자리), %d: 일 (2자리)
            # %H: 시 (24시간 형식), %M: 분 (2자리), %S: 초 (2자리)
            try:
                return dt.datetime.strptime(datetime_str, '%Y%m%d%H%M%S')
            except ValueError as e:
                logger.error(f"Failed to parse article_link: '{article_link}': {e}")
                return PARSE_FAILED_DATETIME
        else:
            logger.error(f"Failed to parse article_link: '{article_link}' ....")
            return PARSE_FAILED_DATETIME  # 파싱 실패 시 매우 오래된 날짜 반환하여 필터링되도록 함

    def _page_url(self, page: int) -> str:
        """
        목록의 쪽 주소를 만듭니다. 1쪽은 base_url 그대로이고,
        2쪽부터는 주소의 page=숫자 를 바꾸거나 없으면 &page=<쪽> 을 붙입니다.
        """
        if page == 1:
            return self.base_url
        url, replaced = re.subn(r'([?&]page=)\d+', rf'\g<1>{page}', self.base_url)
        return url if replaced else f"{self.base_url}&page={page}"

    def _extract_articles_from_page(self, soup, page: int) -> List[Dict[str, str]]:
        """
        목록 화면에서 수집 기간(start_date ~ end_date) 안의 기사를 뽑습니다.
        sub_news·top_news 는 모바일 화면에만 있는 영역이고 1쪽에서만 읽습니다.
        1쪽의 회전 목록(div.featured-carousel)도 읽습니다. newskey 화면은 가장 새 기사를 여기에만 싣습니다.
        """
        page_articles = []

        # ZDNet 뉴스 목록 컨테이너
        news_posts = soup.find_all('div', class_='newsPost')
        sub_news = soup.find_all('div', class_='sub_news') if page == 1 else []
        top_news = soup.find_all('div', class_='top_news') if page == 1 else []

        if page == 1 and (not news_posts) and (not sub_news):
            logger.warning("Not Found both news_posts and sub_news")
            logger.warning(f"No news items found on {self.base_url}")
            return page_articles

        # 상대 경로 URL을 절대 경로로 바꿀 때 앞에 붙일 주소
        # base_url이 'https://zdnet.co.kr/news/?lstcode=0050' 이면 'https://zdnet.co.kr' 부분만 쓴다.
        base_domain = self.base_url.split('/news')[0]

        # news_post 클래스에서 검색된 뉴스 기사 목록
        for post in news_posts:

            article_link = post.select_one('a').get('href')  # 기사 제목과 URL을 포함하는 <a> 태그
            title_tag = post.find("div", class_="assetText").find('h3')
            title = title_tag.get_text(strip=True) if title_tag else None
            date_tag = post.find("p", class_="byline")
            span_tag = date_tag.find("span") if date_tag else None
            article_datetime = span_tag.get_text(strip=True) if span_tag else None

            logger.info("=========================")
            logger.info(f'title: {title}')
            logger.info(f'link: {article_link}')
            logger.info(f'article_datetime: {article_datetime}')

            if title is None or article_datetime is None:
                logger.debug(f"news item: {post.prettify()}")
                # 데스크톱 목록의 옆 칸 항목이 쪽마다 여기에 걸리므로 WARNING 으로 남기지 않는다.
                logger.info("skip article post...")
                continue

            # byline 은 "<span>날짜</span>이기종 기자" 형태라 날짜를 떼어 낸 나머지가 기자 이름이다.
            span_tag.extract()
            author = date_tag.get_text()

            published_datetime = self._parse_date(article_datetime)

            # Check if the article is within from start_date to end_date
            published_datetime = kst_timezone.localize(published_datetime)
            if published_datetime >= self.start_date and published_datetime <= self.end_date:
                page_articles.append({
                    "title": title,
                    "url": base_domain + article_link,
                    "published_date": published_datetime.strftime('%Y-%m-%d'),
                    "author": news_crawler_common.strip_reporter_suffix(author),
                    "content": ""  # 내용은 fetch_article_content에서 채움
                })
            else:
                logger.debug(f"Skipping old article: {title} ({published_datetime})")

        # sub_news, top_news 클래스에서 검색된 뉴스 기사 목록 (두 영역은 구조와 처리 방식이 동일)
        for news_item in list(sub_news) + list(top_news):
            article_link = news_item.select_one('a').get('href')  # 기사 제목과 URL을 포함하는 <a> 태그
            # 항목 전체 글에는 제목이 두 번 나오고 기자·시간까지 붙으므로 제목 요소의 글만 쓴다.
            title_tag = news_item.select_one('div.txt h2')
            title = (title_tag or news_item).get_text(strip=True)
            author_tag = news_item.select_one('div.txt p span')
            author = author_tag.get_text() if author_tag else ""
            article_datetime = self._parse_date_from_link(article_link)

            logger.info("=========================")
            logger.info(f'title: {title}')
            logger.info(f'link: {article_link}')
            logger.info(f'article_datetime: {article_datetime}')
            
            # Check if the article is within from start_date to end_date
            published_datetime = kst_timezone.localize(article_datetime)
            if published_datetime >= self.start_date and published_datetime <= self.end_date:
                page_articles.append({
                    "title": title,
                    "url": base_domain + article_link,
                    "published_date": published_datetime.strftime('%Y-%m-%d'),
                    "author": news_crawler_common.strip_reporter_suffix(author),
                    "content": ""  # 내용은 fetch_article_content에서 채움
                })
            else:
                logger.debug(f"Skipping old article: {title} ({published_datetime})")

        # 1쪽 맨 위의 회전 목록. 같은 URL 이면 dedupe_by_url 이 바이라인 날짜를 쓴 newsPost 항목을 남기도록 맨 뒤에 붙인다.
        carousel_items = soup.select('div.featured-carousel div.item') if page == 1 else []
        for item in carousel_items:
            link_tag = item.select_one('a.story-link[href]') or item.select_one('a[href]')
            article_link = link_tag.get('href') if link_tag else None
            title_tag = item.find('h3')
            title = title_tag.get_text(strip=True) if title_tag else None
            author_tag = item.select_one('p.top_reporter')
            author = author_tag.get_text() if author_tag else ""
            # 회전 목록에는 날짜 글이 없어 주소의 no= 에서 읽는다.
            article_datetime = self._parse_date_from_link(article_link) if article_link else None

            logger.info("=========================")
            logger.info(f'title: {title}')
            logger.info(f'link: {article_link}')
            logger.info(f'article_datetime: {article_datetime}')

            if not title or not article_link:
                logger.debug(f"news item: {item.prettify()}")
                logger.info("skip article post...")
                continue

            # Check if the article is within from start_date to end_date
            published_datetime = kst_timezone.localize(article_datetime)
            if published_datetime >= self.start_date and published_datetime <= self.end_date:
                page_articles.append({
                    "title": title,
                    "url": base_domain + article_link,
                    "published_date": published_datetime.strftime('%Y-%m-%d'),
                    "author": news_crawler_common.strip_reporter_suffix(author),
                    "content": ""  # 내용은 fetch_article_content에서 채움
                })
            else:
                logger.debug(f"Skipping old article: {title} ({published_datetime})")

        return page_articles

    def fetch_articles(self, max_pages: int = ZDNET_MAX_PAGES) -> List[Dict[str, str]]:
        """
        뉴스 목록을 1쪽부터 최대 max_pages 쪽까지 읽어 설정된 일자 (디폴트 최근 3일) 이내 뉴스만 돌려줍니다.
        수집 기간 안의 새 기사가 없는 쪽을 만나면 거기서 멈춥니다.
        1쪽 요청이 실패하면 빈 목록을 돌려주고, 그 뒤의 쪽은 실패가 이어질 때만 멈춥니다.
        ZDNet Korea의 HTML 구조에 맞춰져 있습니다.
        """
        news_list = []
        seen_urls = set()
        consecutive_failures = 0
        
        str_start_date = self.start_date.strftime('%Y-%m-%d')
        str_end_date = self.end_date.strftime('%Y-%m-%d')
        
        logger.info(f"Fetching articles from {self.base_url} published from {str_start_date} to {str_end_date}")

        for page in range(1, max_pages + 1):
            url = self._page_url(page)
            logger.info(f"Fetching page {page}: {url}")
            try:
                response = self._get_with_retry(url)
                soup = BeautifulSoup(response.text, 'html.parser')
                page_articles = self._extract_articles_from_page(soup, page)
            except Exception as e:
                # 재시도 후에도 1쪽을 못 가져오면 배치를 종료하지 않고 이 섹션을 건너뛴다.
                msg = traceback.format_exc()
                logger.error(msg)
                logger.error(f"Error fetching page {page}: {e}")
                consecutive_failures += 1
                if page == 1 or consecutive_failures >= MAX_CONSECUTIVE_PAGE_FAILURES:
                    break
                continue

            consecutive_failures = 0
            news_list.extend(page_articles)

            # 기간 안의 기사가 없거나, 모두 앞 쪽에서 본 기사면(쪽 번호를 무시하는 목록 등) 더 읽지 않는다.
            page_urls = {article['url'] for article in page_articles}
            if page_urls <= seen_urls:
                break
            seen_urls |= page_urls

            if page == max_pages:
                logger.warning(f"쪽수 상한({max_pages}쪽)에 닿았습니다. 수집 기간의 기사가 더 있을 수 있습니다: {url}")

        return news_crawler_common.dedupe_by_url(news_list)

    def _request_article(self, article_url: str) -> requests.Response:
        """
        기사 화면을 요청하고 결과를 연속 실패 차단 장치에 넣습니다.
        재시도까지 하고도 실패한 요청만 실패로 셉니다. 403·404 처럼 재시도하지 않는 오류는 곧바로 돌아와 세지 않습니다.
        """
        try:
            response = self._get_with_retry(article_url)
        except Exception as e:
            self._guard.record(not news_crawler_common.is_retryable_failure(e))
            if self._guard.blocked:
                logger.error(f"기사 요청이 {self._guard.limit}번 이어서 실패해 이 섹션의 남은 기사는 요청하지 않습니다: {self.base_url}")
            raise
        self._guard.record(True)
        return response

    def fetch_article_content(self, article_url: str) -> str:
        """
        개별 기사의 본문을 문단마다 한 줄로 가져옵니다. 본문을 받지 못하면 그 이유를 적은 문구를 돌려줍니다.
        (문구를 바꾸면 news_summarizer.has_usable_content() 의 판별 값도 함께 바꿔야 한다)
        ZDNet Korea의 HTML 구조에 맞춰져 있습니다.
        """
        if self._guard.blocked:
            return "요청 오류로 기사 내용을 찾을 수 없습니다."

        logger.info(f"Fetching content for article: {article_url}")
        try:
            response = self._request_article(article_url)
        except requests.exceptions.Timeout:
            logger.warning(f"Timeout occurred while fetching content for {article_url}")
            return "타임아웃으로 기사 내용을 찾을 수 없습니다."
        except requests.exceptions.RequestException as e:
            # 반환값은 기사 본문으로 저장되어 요약·메일까지 가므로 예외 메시지는 넣지 않고 로그에만 남긴다.
            logger.error(f"Request error occurred while fetching content for {article_url}: {e}")
            return "요청 오류로 기사 내용을 찾을 수 없습니다."
        
        soup = BeautifulSoup(response.text, 'html.parser')

        # 데스크톱 화면은 #articleBody, 모바일 화면은 div.sub_view_cont 가 본문 영역이다.
        content_div = soup.select_one('#articleBody')
        if content_div is None: content_div = soup.find('div', class_='sub_view_cont')  # content 없는 경우 추가 탐색

        if content_div:
            # 광고, 사진 설명, 관련 기사 상자, 기자 소개 칸처럼 본문이 아닌 요소 제거
            for unwanted in content_div(["script", "style", "iframe", "figure", "figcaption"]):
                unwanted.extract()
            for unwanted in content_div.select(
                    'div.view_ad, div.mt_bn_box, div.news_box, div.reporter_list, div.like_box, div.img'):
                unwanted.extract()

            # "관련기사" 제목은 그 요소만 제거한다. 뒤에 기사 문단이 이어지므로 형제 요소는 남긴다.
            for heading in content_div.find_all(['h2', 'h3']):
                if re.sub(r'\s+', '', heading.get_text()) == '관련기사':
                    heading.extract()

            content = "\n".join(news_crawler_common.extract_block_texts(content_div))
            logger.info(f"Successfully fetched content for {article_url}")
            return content
        else:
            logger.warning(
                f"Could not find article content with selector '#articleBody' or 'div.sub_view_cont' for {article_url}")
            return "기사 내용을 찾을 수 없습니다."
        
def main(target_section: str, base_ymd: str):
    """
    zdnet 뉴스 수집 메인 배치 함수
    :param str target_section: 뉴스 수집 대상 색션 (반도체, 자동차, 배터리, 인공지능, 컴퓨팅)
    :param str base_ymd: 뉴스 수집 기준 일자 (yyyymmdd), 수집 기간은 전전일 00:00 ~ 당일 24:00 (달력 3일)
    """
    
    section_url_dict = {
        "반도체": "https://zdnet.co.kr/news/?lstcode=0050",
        "자동차": "https://zdnet.co.kr/news/?lstcode=0057&page=1",
        "배터리": "https://zdnet.co.kr/newskey/?lstcode=%EB%B0%B0%ED%84%B0%EB%A6%AC",
        "인공지능": "https://zdnet.co.kr/newskey/?lstcode=%EC%9D%B8%EA%B3%B5%EC%A7%80%EB%8A%A5",
        "컴퓨팅": "https://zdnet.co.kr/news/?lstcode=0020&page=1",
    }
    
    target_section_en_dict = {
        "반도체": "semiconductor",
        "자동차": "automotive",
        "배터리": "battery",
        "인공지능": "ai",
        "컴퓨팅": "computing",
    }
    
    target_section_en = target_section_en_dict[target_section]
    
    ZDNET_URL = section_url_dict[target_section]
    
    end_date = dt.datetime.strptime(base_ymd, "%Y%m%d")
    end_date = kst_timezone.localize(end_date) + dt.timedelta(hours=24)
    start_date = end_date - dt.timedelta(days=3)
    
    crawler = NewsCrawler_ZDNet(ZDNET_URL)
    crawler.set_target_date_range(start_date, end_date)
    
    try:
        logger.info(f"--- Fetching recent articles from {ZDNET_URL} ---")
        articles = crawler.fetch_articles()

        if articles:
            logger.info(f"Found {len(articles)} recent articles.")
            for i, article in enumerate(articles):
                logger.info(f"\n--- Article {i + 1} ---")
                logger.info(f"Title: {article['title']}")
                logger.info(f"URL: {article['url']}")
                logger.info(f"Published Date: {article['published_date']}")
        
                content = crawler.fetch_article_content(article['url'])
                logger.info(f"Content Snippet (first 100 chars): {content[:100]}...")
                article['content'] = content
                
        # 뉴스 데이터 json 파일로 저장 
        file_name = f'zdnet_{target_section_en}_articles.json'
        with open(f'{pjt_home_path}/data/{file_name}', 'w', encoding='utf-8') as f:
            json.dump(articles, f, ensure_ascii=False, indent=2)
        logger.info(f"Articles saved to {file_name}")
        news_crawler_common.log_collect_summary(logger, file_name, articles)
        
    except Exception:
        msg = traceback.format_exc()
        logger.error(msg)
        sys.exit(1)

    finally:
        crawler.close()


if __name__ == "__main__":
    import argparse
    
    parser = argparse.ArgumentParser(
        description="zdnet 뉴스 수집 메인 배치 함수"
    )

    # target_section 인자 추가
    parser.add_argument(
        "target_section",
        type=str,        
        default="반도체",
        choices=["반도체", "자동차", "배터리", "인공지능", "컴퓨팅"],
        help="뉴스 수집 대상 색션 [%(choices)s] default=[%(default)s]",
        metavar='target_section',
        nargs='?'
    )

    # base_ymd 인자 추가
    parser.add_argument(
        "base_ymd",
        type=str,
        default=dt.datetime.now(kst_timezone).strftime("%Y%m%d"), # 기본값은 현재 날짜
        help="뉴스 수집 기준 일자 (yyyymmdd), 미입력 시 현재 날짜가 기본값",
        nargs='?'
    )

    args = parser.parse_args()

    # base_ymd 유효성 검증
    try:
        dt.datetime.strptime(args.base_ymd, "%Y%m%d")
    except ValueError:
        parser.error(f"잘못된 날짜 형식입니다: {args.base_ymd}. yyyymmdd 형식으로 입력해주세요.")

    main(target_section=args.target_section, base_ymd=args.base_ymd)
