import os
import sys
import site
import logging
import traceback
import datetime as dt
import re
import json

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
THELEC_MAX_PAGES = 3
# 목록 쪽 요청이 이만큼 이어서 실패하면 목록 읽기를 멈춘다.
MAX_CONSECUTIVE_PAGE_FAILURES = 2
# 요청 타임아웃(초)
THELEC_REQUEST_TIMEOUT_SEC = 15

class ThelecNewsCrawler:
    """
    디일렉(thelec.kr) 뉴스 웹사이트에서 기사를 크롤링하는 클래스.
    target_section 으로 지정한 섹션(기본값: 반도체)의 뉴스를 가져옵니다.
    """

    def __init__(self, base_url: str, target_section: str = "반도체"):
        self.base_url = base_url
        self.target_section = target_section  # 목록 화면이 이 섹션의 것인지 확인하는 데 쓴다
        self.ua = UserAgent(platforms=news_crawler_common.UA_PLATFORMS)
        self._update_headers()
        self._guard = news_crawler_common.FailureGuard()  # 기사 요청의 연속 실패 차단
        
        self.end_date = dt.datetime.now(kst_timezone)
        self.start_date = self.end_date - dt.timedelta(days=3)
        logger.info(f"ThelecNewsCrawler initialized for base URL: {self.base_url}")
        logger.info(f"Target section: {self.target_section}")
        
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
        디일렉 날짜 형식:YYYY-MM-DD HH:MM (예: 2025-05-29 08:52)
        """
        try:
            # 시간 정보가 포함된 경우
            if ':' in datetime_str:
                return dt.datetime.strptime(datetime_str.strip(), "%Y-%m-%d %H:%M")
            # 날짜만 있는 경우
            else:
                return dt.datetime.strptime(datetime_str.strip(), "%Y-%m-%d")
        except ValueError as e:
            logger.error(f"Failed to parse date string '{datetime_str}': {e}")
            return PARSE_FAILED_DATETIME  # 파싱 실패 시 매우 오래된 날짜 반환하여 필터링되도록 함

    def _resolve_list_datetime(self, text: str) -> dt.datetime | None:
        """
        목록에 적힌 게시 시각("MM-DD HH:MM", 예: "12-24 12:50")에 연도를 붙여 KST datetime 으로 바꿉니다.
        연도는 수집 기간 끝(end_date)의 해로 두고, 그 시각이 end_date + 1일보다 뒤면 한 해 앞으로 봅니다
        (1월 초에 12월 글을 읽는 경우). 형식이 다르거나 없는 날짜면 None 을 돌려줍니다.
        """
        text = text.strip()
        if not re.fullmatch(r'\d{2}-\d{2} \d{2}:\d{2}', text):
            return None

        for year in (self.end_date.year, self.end_date.year - 1):
            published_datetime = self._parse_date(f"{year}-{text}")
            if published_datetime == PARSE_FAILED_DATETIME:
                return None
            published_datetime = kst_timezone.localize(published_datetime)
            if published_datetime <= self.end_date + dt.timedelta(days=1):
                break
        return published_datetime

    def _is_requested_section(self, soup) -> bool:
        """
        목록 화면이 요청한 섹션의 것인지 화면 제목("반도체 < 기사목록 - 디일렉(THE ELEC)")으로 확인합니다.
        없는 섹션 코드 등에는 사이트가 "전체 < 기사목록" 화면을 주므로, 다른 섹션의 기사가 섞이지 않게 합니다.
        가운뎃점 표기("방산‧에너지")가 달라도 맞도록 글자·숫자만 남겨 견줍니다.
        """
        page_title = soup.title.get_text(strip=True) if soup.title else ""
        page_section = re.sub(r'[\W_]+', '', page_title.split('<', 1)[0])
        if page_section and page_section == re.sub(r'[\W_]+', '', self.target_section):
            return True

        logger.error(f"디일렉 목록이 요청한 섹션이 아닙니다: 요청 {self.target_section}, 응답 {page_title or '(제목 없음)'}")
        return False

    def _extract_section_from_page(self, soup, page_url: str | None = None) -> list[dict]:
        """
        목록 화면(#section-list)에서 수집 기간(start_date ~ end_date) 안의 기사를 뽑습니다.
        제목 링크나 게시 시각이 없는 항목은 건너뜁니다.
        :param page_url: 항목을 하나도 읽지 못했을 때 로그에 남길 주소 (없으면 base_url)
        """
        articles = []
        read_count = 0

        for element in soup.select('#section-list li.altlist-webzine-item'):
            title_link = element.select_one('h2.altlist-subject a')
            info_items = element.select('div.altlist-info-item')
            if not title_link or not info_items:
                continue

            title = ' '.join(title_link.get_text(separator=' ').split())
            if len(title) < 5:
                continue

            article_id_match = re.search(r'idxno=(\d+)', title_link.get('href', ''))
            if not article_id_match:
                continue
            article_url = f"https://www.thelec.kr/news/articleView.html?idxno={article_id_match.group(1)}"

            published_datetime = self._resolve_list_datetime(info_items[-1].get_text())
            if not published_datetime:
                logger.debug(f"Skipping article (no date found): {title}")
                continue

            read_count += 1
            if self.start_date <= published_datetime <= self.end_date:
                author = info_items[0].get_text() if len(info_items) > 1 else ""
                articles.append({
                    "title": title,
                    "url": article_url,
                    "published_date": published_datetime.strftime('%Y-%m-%d'),
                    "author": news_crawler_common.strip_reporter_suffix(author),
                    "content": ""
                })
                logger.info(f"Found target section article: {title}")
            else:
                logger.debug(f"Skipping old article: {title} ({published_datetime})")

        if read_count == 0:
            logger.warning(f"디일렉 목록에서 기사 항목을 찾지 못했습니다(화면 구조가 바뀌었을 수 있음): {page_url or self.base_url}")
        return articles

    def fetch_articles(self, pages: int = THELEC_MAX_PAGES) -> list[dict]:
        """
        뉴스 목록을 1쪽부터 최대 pages 쪽까지 읽어 수집 기간(start_date ~ end_date) 안의 기사를 돌려줍니다.
        수집 기간 안의 새 기사가 없는 쪽을 만나거나, 요청한 섹션의 화면이 아니면 거기서 멈춥니다.
        1쪽 요청이 실패하면 빈 목록을 돌려주고, 그 뒤의 쪽은 실패가 이어질 때만 멈춥니다.
        """
        news_list = []
        seen_urls = set()
        consecutive_failures = 0
        
        str_start_date = self.start_date.strftime('%Y-%m-%d')
        str_end_date = self.end_date.strftime('%Y-%m-%d')
        
        logger.info(f"Fetching articles from {self.base_url}")
        logger.info(f"Filtering for section: {self.target_section} published from {str_start_date} to {str_end_date}")

        for page in range(1, pages + 1):
            if 'page=' in self.base_url:
                url = re.sub(r'page=\d+', f'page={page}', self.base_url)
            else:
                url = self.base_url + (f"&page={page}" if "?" in self.base_url else f"?page={page}")

            logger.info(f"Fetching page {page}: {url}")
            try:
                self._update_headers()
                response = news_crawler_common.get_with_retry(url, self.headers, timeout=THELEC_REQUEST_TIMEOUT_SEC)
                response.encoding = 'utf-8'
                soup = BeautifulSoup(response.text, 'html.parser')

                if not self._is_requested_section(soup):
                    break
                page_articles = self._extract_section_from_page(soup, url)

            except Exception as e:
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

            if page == pages:
                logger.warning(f"쪽수 상한({pages}쪽)에 닿았습니다. 수집 기간의 기사가 더 있을 수 있습니다: {url}")

        unique_articles = news_crawler_common.dedupe_by_url(news_list)
        logger.info(f"Found {len(unique_articles)} unique articles in target section")
        return unique_articles

    def _request_article(self, article_url: str) -> requests.Response:
        """
        기사 화면을 요청하고 결과를 연속 실패 차단 장치에 넣습니다.
        재시도까지 하고도 실패한 요청만 실패로 셉니다. 403·404 처럼 재시도하지 않는 오류는 곧바로 돌아와 세지 않습니다.
        """
        self._update_headers()
        try:
            response = news_crawler_common.get_with_retry(article_url, self.headers, timeout=THELEC_REQUEST_TIMEOUT_SEC)
        except Exception as e:
            self._guard.record(not news_crawler_common.is_retryable_failure(e))
            if self._guard.blocked:
                logger.error(f"기사 요청이 {self._guard.limit}번 이어서 실패해 이 섹션의 남은 기사는 요청하지 않습니다: {self.target_section}")
            raise
        self._guard.record(True)
        return response

    def fetch_article_content(self, article_url: str) -> str:
        """
        개별 기사의 본문을 문단마다 한 줄로 가져옵니다.
        회원 전용 기사는 "" 를, 본문을 받지 못하면 그 이유를 적은 문구를 돌려줍니다.
        (문구를 바꾸면 news_summarizer.has_usable_content() 의 판별 값도 함께 바꿔야 한다)
        """
        if self._guard.blocked:
            return "네트워크 오류: 연속 실패로 요청을 건너뜀"

        logger.info(f"Fetching content for article: {article_url}")
        
        try:
            response = self._request_article(article_url)
            response.encoding = 'utf-8'
            soup = BeautifulSoup(response.text, 'html.parser')

            content_area = (soup.select_one('#article-view-content-div')
                            or soup.select_one('[itemprop="articleBody"]'))
            if not content_area:
                logger.warning(f"Could not find article content for {article_url}")
                return "기사 내용을 찾을 수 없습니다."

            for unwanted in content_area(["script", "style", "iframe", "figure", "figcaption"]):
                unwanted.extract()
            lines = news_crawler_common.extract_block_texts(content_area)

            has_login_link = content_area.select_one('a[href*="/member/login.html"]') is not None
            if has_login_link or (lines and lines[0].startswith("회원전용기사")):
                logger.info(f"회원 전용 기사라 본문을 받지 못했습니다: {article_url}")
                return ""

            logger.info(f"Successfully fetched content for {article_url}")
            return '\n'.join(lines)
                
        except requests.RequestException as e:
            msg = traceback.format_exc()
            logger.error(msg)
            logger.error(f"Network error fetching {article_url}: {e}")
            return f"네트워크 오류: {e}"
        except Exception as e:
            msg = traceback.format_exc()
            logger.error(msg)
            logger.error(f"Error parsing content from {article_url}: {e}")
            return f"파싱 오류: {e}"


def main(target_section: str, base_ymd: str):
    """
    thelec 뉴스 수집 메인 배치 함수
    :param str target_section: 뉴스 수집 대상 색션 (반도체, 배터리, 방산에너지)
    :param str base_ymd: 뉴스 수집 기준 일자 (yyyymmdd), 수집 기간은 전전일 00:00 ~ 당일 24:00 (달력 3일)
    """
    
    section_url_dict = {
       "반도체": "https://www.thelec.kr/news/articleList.html?sc_section_code=S1N2&view_type=sm",
       "배터리": "https://www.thelec.kr/news/articleList.html?sc_section_code=S1N9&view_type=sm", 
       "방산에너지": "https://www.thelec.kr/news/articleList.html?sc_section_code=S1N6&view_type=sm",
    }
    
    target_section_en_dict = {
        "반도체": "semiconductor",
        "배터리": "battery",
        "방산에너지": "defense_energy",
    }
    
    try:
        target_section_en = target_section_en_dict[target_section]
        
        THELEC_URL = section_url_dict[target_section]
        
        end_date = dt.datetime.strptime(base_ymd, "%Y%m%d")
        end_date = kst_timezone.localize(end_date) + dt.timedelta(hours=24)
        start_date = end_date - dt.timedelta(days=3)
        
        # 타겟 섹션만 크롤링하도록 설정
        crawler = ThelecNewsCrawler(THELEC_URL, target_section=target_section)
        crawler.set_target_date_range(start_date, end_date)

        logger.info(f"--- Fetching recent {target_section_en} articles from {THELEC_URL} ---")
        articles = crawler.fetch_articles(pages=THELEC_MAX_PAGES)

        if articles:
            logger.info(f"Found {len(articles)} recent {target_section_en} articles.")
            for i, article in enumerate(articles):
                logger.info(f"\n--- Article {i + 1} ---")
                logger.info(f"Title: {article['title']}")
                logger.info(f"URL: {article['url']}")
                logger.info(f"Published Date: {article['published_date']}")        
                
                content = crawler.fetch_article_content(article['url'])
                logger.info(f"Content Snippet (first 100 chars): {content[:100]}...")
                article['content'] = content
        
        # 뉴스 데이터 json 파일로 저장    
        file_name = f'thelec_{target_section_en}_articles.json'
        with open(f'{pjt_home_path}/data/{file_name}', 'w', encoding='utf-8') as f:
            json.dump(articles, f, ensure_ascii=False, indent=2)
        logger.info(f"Articles saved to {file_name}")
        news_crawler_common.log_collect_summary(logger, file_name, articles)
    
    except Exception:
        err_msg = traceback.format_exc()
        logger.error(err_msg)
        sys.exit(1)


if __name__ == "__main__":
    import argparse
    
    parser = argparse.ArgumentParser(
        description="thelec 뉴스 수집 메인 배치 함수"
    )

    # target_section 인자 추가
    parser.add_argument(
        "target_section",
        type=str,        
        default="반도체",
        choices=["반도체", "배터리", "방산에너지"],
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
    
