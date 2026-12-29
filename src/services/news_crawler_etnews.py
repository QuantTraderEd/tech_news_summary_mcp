import os
import sys
import site
import logging
import traceback
import json
import time
import random
import datetime as dt

from typing import List, Dict, Set, Tuple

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

# 목록을 읽는 최대 쪽수
ETNEWS_MAX_PAGES = 12
# 목록 쪽을 이만큼 이어서 읽지 못하면 목록 읽기를 멈춘다.
MAX_CONSECUTIVE_PAGE_FAILURES = 2

class NewsCrawlerEtnews:
    """
    etnews.com의 '전자', 'SW', 'IT' 섹션에서 뉴스 기사 목록과 본문을 수집하는 크롤러 클래스.
    - 지정된 섹션의 최신 뉴스 목록을 가져옵니다.
    - 제목이 '[포토]'로 시작하는 기사는 수집에서 제외합니다.
    - 각 기사의 상세 페이지에 접속하여 본문 내용을 수집합니다.
    """

    def __init__(self, base_url: str):
        self.base_url = base_url   
        # 랜덤 User-Agent 생성 (데스크톱만)
        self.ua = UserAgent(platforms=news_crawler_common.UA_PLATFORMS)
        self._update_headers()
        self._guard = news_crawler_common.FailureGuard()  # 요청의 연속 실패 차단 (목록 요청도 함께 센다)
        
        self.end_date = dt.datetime.now(kst_timezone)
        self.start_date = self.end_date - dt.timedelta(days=3)
        
        logger.info(f"ETNews NewsCrawler initialized for base URL: {self.base_url}")
        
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
        
    def _parse_date(self, datetime_str: str) -> dt.datetime:
        """
        날짜 문자열을 datetime 객체로 파싱합니다.
        ETNews 날짜 형식: YYYY-MM-DD HH:MM  (예: 2025-05-23 19:22)
        """
        try:
            return dt.datetime.strptime(datetime_str, "%Y-%m-%d %H:%M")
        except ValueError as e:
            logger.error(f"Failed to parse date string '{datetime_str}': {e}")
            return PARSE_FAILED_DATETIME  # 파싱 실패 시 매우 오래된 날짜 반환하여 필터링되도록 함

    def _fetch_html(self, url: str):
        """
        주어진 URL의 HTML 콘텐츠를 가져옵니다.
        요청마다 헤더를 새로 만들고(한 요청의 재시도는 같은 헤더), 결과를 연속 실패 차단 장치에 넣습니다.
        재시도까지 하고도 실패한 요청만 실패로 셉니다. 403·404 처럼 재시도하지 않는 오류는 곧바로 돌아와 세지 않습니다.
        개발 VM 에서는 보내기 직전에 잠시 쉽니다(재시도 사이에는 더하지 않는다). 운영에서는 쉬지 않습니다.
        :param url: HTML을 가져올 URL
        :return: 성공 시 HTML 문자열, 실패 시 None
        """
        news_crawler_common.wait_before_request()
        self._update_headers()
        try:
            response = news_crawler_common.get_with_retry(url, self.headers)
        except requests.exceptions.RequestException as e:
            logger.error(f"Error fetching URL {url}: {e}")
            was_blocked = self._guard.blocked
            self._guard.record(not news_crawler_common.is_retryable_failure(e))
            if self._guard.blocked and not was_blocked:
                logger.error(f"기사 요청이 {self._guard.limit}번 이어서 실패해 이 섹션의 남은 기사는 요청하지 않습니다: {self.base_url}")
            return None
        self._guard.record(True)
        response.encoding = 'utf-8' # 인코딩 설정
        return response.text
        
    def _extract_articles_from_page(self, article_list_ul) -> Tuple[List[Dict[str, str]], Set[str]]:
        """
        목록 화면의 기사 목록(ul.news_list)에서 수집 기간(start_date ~ end_date) 안의 기사를 뽑습니다.
        :return: (결과에 넣을 기사 목록, 수집 기간 안의 기사 주소). 주소에는 결과에 넣지 않는 '[포토]' 기사도 들어갑니다.
        """
        page_articles = []
        page_urls = set()

        for item in article_list_ul.find_all('li'):
            link_tag = item.find('a')
            div_text_tag = item.find('div', class_="text")
            if not link_tag or not div_text_tag:
                continue

            title_tag = div_text_tag.find('strong')
            date_tag = div_text_tag.find('span', class_='date')
            if not title_tag or not date_tag:
                continue            
            
            article_link = link_tag['href']
            # 상대 경로 URL을 절대 경로로 변환
            # base_url이 'https://etnews.com/news/section.html?id1=06' 이면
            # 'https://etnews.com' 부분만 추출하여 합칩니다.
            base_domain = self.base_url.split('/news')[0]
            article_url = base_domain + article_link
            
            title = title_tag.get_text(strip=True)
            article_datetime = date_tag.get_text(strip=True)
            
            # '[포토]'로 시작하는 제목은 결과에 넣지 않는다. 쪽 넘김을 이어 갈지 정할 때는 쓴다.
            is_photo = title.startswith('[포토]')
            
            if not is_photo:
                logger.info("=========================")
                logger.info(f'title: {title}')
                logger.info(f'link: {article_link}')
                logger.info(f'article_datetime: {article_datetime}')
                        
            published_datetime = self._parse_date(article_datetime)
            
            # Check if the article is within from start_date to end_date
            published_datetime = kst_timezone.localize(published_datetime)
            if published_datetime >= self.start_date and published_datetime <= self.end_date:            
                page_urls.add(article_url)
                if is_photo:
                    continue
                page_articles.append({
                    'title': title,
                    'url': article_url, 
                    "published_date": published_datetime.strftime('%Y-%m-%d'),                
                    "content": ""  # 내용은 fetch_article_content에서 채움               
                })
            else:
                logger.debug(f"Skipping old article: {title} ({published_datetime})")

        return page_articles, page_urls

    def fetch_articles(self, target_page_num: int = 1) -> List[Dict[str, str]]:
        """
        뉴스 목록을 1쪽부터 최대 target_page_num 쪽까지 읽어 설정된 일자 (디폴트 최근 3일) 이내 뉴스만 돌려줍니다.
        수집 기간 안의 새 기사가 없는 쪽을 만나면 거기서 멈춥니다. '[포토]' 기사는 결과에 넣지 않지만 이때는 함께 셉니다.
        읽지 못한 쪽(요청 실패, 목록 없음, 파싱 예외)은 건너뛰고(1쪽 포함), 이어서 MAX_CONSECUTIVE_PAGE_FAILURES 쪽을 읽지 못하면 멈춥니다.
        ETNews 의 HTML 구조에 맞춰져 있습니다.
        """
        news_list = []
        seen_urls = set()
        consecutive_failures = 0
        
        for page_num in range(1, target_page_num + 1):
            if consecutive_failures >= MAX_CONSECUTIVE_PAGE_FAILURES:
                break
            
            page_url = self.base_url + f'&page={page_num}'
            logger.info(f"Fetching articles from {page_url} published from {self.start_date} to {self.end_date}")
        
            html = self._fetch_html(page_url)
            if html is None:
                # 요청 실패 시 해당 페이지만 건너뛰고, 이미 수집한 기사는 유지한다.
                logger.warning(f"Skip page {page_num}: failed to fetch list page.")
                consecutive_failures += 1
                continue

            try:
                soup = BeautifulSoup(html, 'html.parser')
                
                # 데스크탑 페이지 구조: 기사 목록은 'div' 태그와 'class=list_news' 안에 'ul > li' 형태로 존재        
                article_list_ul = soup.find('ul', class_='news_list')
                if not article_list_ul:
                    # 해당 페이지만 건너뛴다. (return [] 로 이전 페이지 결과까지 버리지 않도록)
                    logger.warning(f"Skip page {page_num}: could not find 'ul' inside the news_list container.")
                    consecutive_failures += 1
                    continue
                page_articles, page_urls = self._extract_articles_from_page(article_list_ul)
            except Exception as e:
                # 파싱하다 예외가 나면 배치를 종료하지 않고, 그 쪽의 기사를 모두 버린 뒤 읽지 못한 쪽으로 센다.
                msg = traceback.format_exc()
                logger.error(msg)
                logger.error(f"Error parsing page {page_num}: {e}")
                consecutive_failures += 1
                continue

            consecutive_failures = 0
            news_list.extend(page_articles)

            # 기간 안의 기사가 없거나, 모두 앞 쪽에서 본 기사면(쪽 번호를 무시하는 목록 등) 더 읽지 않는다.
            if page_urls <= seen_urls:
                break
            seen_urls |= page_urls

            if page_num == target_page_num:
                logger.warning(f"쪽수 상한({target_page_num}쪽)에 닿았습니다. 수집 기간의 기사가 더 있을 수 있습니다: {page_url}")
            
        return news_crawler_common.dedupe_by_url(news_list)
    
    def fetch_article_content(self, article_url: str) -> str:
        """
        개별 기사 페이지를 가져와 본문 텍스트를 파싱합니다. 부제가 있으면 본문 앞에 붙입니다.
        요청이 이어서 실패해 차단된 뒤에는 요청하지 않습니다.
        (실패 문구를 바꾸면 news_summarizer.has_usable_content() 의 판별 값도 함께 바꿔야 한다)
        :param article_url: 기사 페이지 URL
        :return: 기사 본문 텍스트(부제 포함). 본문을 받지 못하면 그 이유를 적은 문구
        """
        if self._guard.blocked:
            return "Content not found. (request fail!!)"

        logger.info(f"Fetching content for article: {article_url}")
        
        html = self._fetch_html(article_url)
        if html is None:
            return "Content not found. (request fail!!)"
        
        soup = BeautifulSoup(html, 'html.parser')
        
        # 본문은 'div' 태그와 'article_body' 클래스에 포함되어 있음
        content_div = soup.find('div', class_='article_body')
        
        if content_div:
            # 기사 본문 내 불필요한 태그(광고, 관련기사 등) 제거
            for unwanted_tag in content_div.find_all(['figure', 'script', 'div', 'table']):
                unwanted_tag.decompose()
            
            # 텍스트 추출 및 공백 정리
            text = content_div.get_text(separator='\n', strip=True)

            # 데스크톱 화면은 부제가 본문 상자 밖, 그 앞의 형제 h3 에 있다.
            # 본문 앞에 붙여, 모바일 화면으로 받아 저장해 온 본문과 같은 형태(부제 줄 + 본문)를 지킨다.
            subtitle_tag = content_div.find_previous_sibling('h3')
            subtitle = subtitle_tag.get_text(separator='\n', strip=True) if subtitle_tag else ""
            return '\n'.join(part for part in (subtitle, text) if part)
        
        return "Content not found."


def main(target_section: str, base_ymd: str):
    """
    etnews 뉴스 수집 메인 배치 함수
    :param str target_section: 뉴스 수집 대상 색션 (전자, SW, IT)
    :param str base_ymd: 뉴스 수집 기준 일자 (yyyymmdd), 수집 기간은 전일 00:00 ~ 당일 24:00 (달력 2일)
    """
    
    section_url_dict = {
        "전자": "https://etnews.com/news/section.html?id1=06",
        "SW": "https://etnews.com/news/section.html?id1=04",
        "IT": "https://etnews.com/news/section.html?id1=03",
    }
    
    target_section_en_dict = {
        "전자": "electronics",
        "SW": "software",
        "IT": "it",
    }
    
    target_section_en = target_section_en_dict[target_section]
    
    ETNEWS_URL = section_url_dict[target_section]
    
    end_date = dt.datetime.strptime(base_ymd, "%Y%m%d")
    end_date = kst_timezone.localize(end_date) + dt.timedelta(hours=24)
    start_date = end_date - dt.timedelta(days=2)
    
    crawler = NewsCrawlerEtnews(ETNEWS_URL)
    crawler.set_target_date_range(start_date, end_date)
    
    if news_crawler_common.request_delay_enabled():
        min_delay, max_delay = news_crawler_common.DEV_VM_REQUEST_DELAY_RANGE_SEC
        logger.info(f"개발 VM 요청 대기: 요청마다 {min_delay:g}~{max_delay:g}초를 쉽니다 "
                    f"({news_crawler_common.REQUEST_DELAY_ENV} 로 끌 수 있음)")

    try:
        logger.info(f"--- Fetching recent articles from {ETNEWS_URL} ---")
        articles = crawler.fetch_articles(target_page_num=ETNEWS_MAX_PAGES)
        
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
                time.sleep(random.randint(1, 3))
                
        # 뉴스 데이터 json 파일로 저장 
        file_name = f'etnews_{target_section_en}_articles.json'
        with open(f'{pjt_home_path}/data/{file_name}', 'w', encoding='utf-8') as f:
            json.dump(articles, f, ensure_ascii=False, indent=2)
        logger.info(f"Articles saved to {file_name}")
        news_crawler_common.log_collect_summary(logger, file_name, articles)
        
    except Exception:
        msg = traceback.format_exc()
        logger.error(msg)
        sys.exit(1)    
    

if __name__ == '__main__':
    import argparse
    
    parser = argparse.ArgumentParser(
        description="ETNews 뉴스 수집 메인 배치 함수"
    )

    # target_section 인자 추가
    parser.add_argument(
        "target_section",
        type=str,        
        default="전자",
        choices=["전자", "SW", "IT",],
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