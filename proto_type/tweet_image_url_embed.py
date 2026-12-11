"""
[프로토타입] 공개 임베드 응답으로 게시글의 사진 URL(image_urls) 추출

data/summarized_posts_agg.json 의 게시글마다 X 의 공개 임베드 응답
(https://cdn.syndication.twimg.com/tweet-result)을 받아 첨부 사진 URL 을 뽑습니다.
로그인·브라우저가 필요 없습니다.

- 입력 파일은 바꾸지 않고, 결과는 별도 파일(기본: data/summarized_posts_agg_image_urls.json)에 씁니다.
- URL 형식은 일일 수집(tweet_scrapper_post)과 같게 맞춥니다.
  (응답: .../media/AbC.jpg  ->  저장: .../media/AbC?format=jpg&name=large)
- 게시글에 이미 image_urls 가 있으면(일일 수집이 저장한 값) 조회 결과와 비교해 일치 여부를 함께 남깁니다.
- 비공식 엔드포인트라 응답 형식이 예고 없이 바뀔 수 있습니다. 운영 코드에 쓰기 전에 결과를 검증하세요.

사용 예:
    python3 proto_type/tweet_image_url_embed.py --limit 10
    python3 proto_type/tweet_image_url_embed.py --input data/summarized_posts_agg.json --output data/out.json
"""
import os
import re
import sys
import site
import json
import math
import time
import random
import logging
import argparse
from collections import Counter
from urllib.parse import urlparse

import requests

src_path = os.path.dirname(__file__)
pjt_home_path = os.path.join(src_path, os.pardir)
pjt_home_path = os.path.abspath(pjt_home_path)

site.addsitedir(pjt_home_path)

from src.services.tweet_scrapper_post import normalize_image_url

# 로깅 설정
logger = logging.getLogger(__file__)
formatter = logging.Formatter('%(asctime)s [%(levelname)s] %(filename)s %(lineno)d: %(message)s',
                              datefmt='%Y-%m-%d %H:%M:%S')
logger.setLevel(logging.INFO)
stream_log = logging.StreamHandler(sys.stdout)
stream_log.setFormatter(formatter)
logger.addHandler(stream_log)

# --- 설정 ---
EMBED_URL = "https://cdn.syndication.twimg.com/tweet-result"
REQUEST_TIMEOUT = 10            # 요청 한 번의 응답 대기 시간(초)
REQUEST_DELAY_RANGE = (0.8, 1.5)  # 요청 사이 대기 시간(초) 범위
MAX_RETRIES = 3                 # 429·5xx·네트워크 오류 시 재시도 횟수
RETRY_BASE_DELAY = 5.0          # 재시도 대기 시간(초). 2배씩 증가 (5, 10, 20)
MAX_CONSECUTIVE_ERRORS = 10     # 연속 오류가 이만큼이면 중단 (차단·응답 형식 변경으로 판단)
USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/141.0.0.0 Safari/537.36"

DEFAULT_INPUT = os.path.join(pjt_home_path, 'data', 'summarized_posts_agg.json')
DEFAULT_OUTPUT = os.path.join(pjt_home_path, 'data', 'summarized_posts_agg_image_urls.json')

STATUS_ID_PATTERN = re.compile(r"/status/(\d+)")
MEDIA_URL_PATTERN = re.compile(r"^https://pbs\.twimg\.com/media/([A-Za-z0-9_-]+)\.([A-Za-z0-9]+)$")
_BASE36_DIGITS = "0123456789abcdefghijklmnopqrstuvwxyz"


def extract_post_id(post_url: str):
    """게시글 url(https://x.com/{user}/status/{id})에서 게시글 ID 를 꺼냅니다. 없으면 None."""
    match = STATUS_ID_PATTERN.search(urlparse(post_url or "").path)
    return match.group(1) if match else None


def make_embed_token(post_id: str) -> str:
    """
    임베드 요청의 token 값을 만듭니다.
    공개 임베드 위젯의 계산식 ((id / 1e15) * PI).toString(36) 에서 '0' 과 '.' 을 뺀 값을 근사합니다.
    2026-12-06 확인 시 비어 있지 않은 아무 값이나 통과했고, 빈 값이면 {} 가 왔습니다.
    """
    num = (int(post_id) / 1e15) * math.pi
    int_part, frac = int(num), num - int(num)
    digits = ""
    while True:
        int_part, r = divmod(int_part, 36)
        digits = _BASE36_DIGITS[r] + digits
        if int_part == 0:
            break
    frac_digits = ""
    while frac > 0 and len(frac_digits) < 11:
        frac *= 36
        d = int(frac)
        frac_digits += _BASE36_DIGITS[d]
        frac -= d
    return re.sub(r"(0+|\.)", "", f"{digits}.{frac_digits}") or "a"


def to_scraper_image_url(media_url: str):
    """
    임베드 응답의 사진 URL 을 일일 수집과 같은 형식으로 바꿉니다.
    https://pbs.twimg.com/media/AbC.jpg -> https://pbs.twimg.com/media/AbC?format=jpg&name=large
    형식이 다르면 None 을 반환합니다.
    """
    match = MEDIA_URL_PATTERN.match(media_url or "")
    if not match:
        return None
    media_key, ext = match.groups()
    return normalize_image_url(f"https://pbs.twimg.com/media/{media_key}?format={ext}&name=large")


def parse_embed_response(post_id: str, body) -> dict:
    """
    임베드 응답(JSON)을 해석합니다.
    :return: {"status": "ok"|"unavailable"|"error", "image_urls": list|None, "detail": str|None}
      - ok: 게시글을 받음. 최상위 mediaDetails 중 type == "photo" 만 사용 (인용 게시글 quoted_tweet 아래는 보지 않음)
      - unavailable: 삭제 등으로 볼 수 없는 게시글 (TweetTombstone 등)
      - error: 빈 응답, 알 수 없는 형식, ID 불일치, 사진 URL 변환 실패 -> "사진 없음"으로 보면 안 됨
    """
    if not isinstance(body, dict) or not body:
        return {"status": "error", "image_urls": None, "detail": "빈 응답 또는 형식 오류"}

    typename = body.get("__typename")
    if typename is None:
        return {"status": "error", "image_urls": None, "detail": "__typename 없음"}
    if typename != "Tweet":
        tombstone_text = ((body.get("tombstone") or {}).get("text") or {}).get("text")
        return {"status": "unavailable", "image_urls": None, "detail": f"{typename}: {tombstone_text}"}
    if body.get("id_str") != post_id:
        return {"status": "error", "image_urls": None, "detail": f"ID 불일치 (응답 id_str={body.get('id_str')})"}

    image_urls = []
    for media in body.get("mediaDetails") or []:
        if not isinstance(media, dict) or media.get("type") != "photo":
            continue  # video, animated_gif 등은 제외
        image_url = to_scraper_image_url(media.get("media_url_https"))
        if image_url is None:
            return {"status": "error", "image_urls": None,
                    "detail": f"사진 URL 변환 실패: {media.get('media_url_https')}"}
        if image_url not in image_urls:
            image_urls.append(image_url)

    return {"status": "ok", "image_urls": image_urls, "detail": None}


def fetch_embed(session: requests.Session, post_id: str) -> dict:
    """게시글 ID 로 임베드 응답을 받아 parse_embed_response 결과를 반환합니다. 429·5xx·네트워크 오류는 재시도합니다."""
    params = {"id": post_id, "token": make_embed_token(post_id), "lang": "en"}
    last_detail = None

    for attempt in range(1, MAX_RETRIES + 1):
        try:
            resp = session.get(EMBED_URL, params=params, timeout=REQUEST_TIMEOUT)
        except requests.RequestException as e:
            last_detail = f"{type(e).__name__}: {e}"
        else:
            if resp.status_code == 404:
                return {"status": "unavailable", "image_urls": None, "detail": "HTTP 404"}
            if resp.status_code == 200:
                try:
                    body = resp.json()
                except ValueError:
                    return {"status": "error", "image_urls": None, "detail": "JSON 이 아닌 응답"}
                return parse_embed_response(post_id, body)
            last_detail = f"HTTP {resp.status_code}"
            if resp.status_code != 429 and resp.status_code < 500:
                return {"status": "error", "image_urls": None, "detail": last_detail}

        if attempt < MAX_RETRIES:
            delay = RETRY_BASE_DELAY * (2 ** (attempt - 1))
            logger.warning(f"  - {last_detail}. {delay:.0f}초 후 재시도합니다. ({attempt}/{MAX_RETRIES})")
            time.sleep(delay)

    return {"status": "error", "image_urls": None, "detail": f"재시도 후 실패: {last_detail}"}


def main(input_path: str, output_path: str, limit: int = None, only_missing: bool = False):
    logger.info(f"load posts from {input_path} ...")
    with open(input_path, 'r', encoding='utf-8') as f:
        posts = json.load(f)
    if isinstance(posts, dict):  # {user}_posts.json 형식도 받음
        posts = posts.get('data', [])
    logger.info(f"posts cnt => {len(posts)}")

    if only_missing:
        posts = [post for post in posts if 'image_urls' not in post]
        logger.info(f"image_urls 가 없는 게시글만 처리 => {len(posts)}건")
    if limit:
        posts = posts[:limit]

    session = requests.Session()
    session.headers.update({"User-Agent": USER_AGENT})

    results = []
    stats = Counter()
    consecutive_errors = 0

    for i, post in enumerate(posts, start=1):
        post_url = post.get('url')
        post_id = extract_post_id(post_url)
        if post_id is None:
            logger.warning(f"[{i}/{len(posts)}] 게시글 ID 를 얻을 수 없는 url 이라 건너뜁니다: {post_url}")
            stats['invalid_url'] += 1
            continue

        result = fetch_embed(session, post_id)
        stats[result['status']] += 1

        record = {"url": post_url, "id": post_id, **result}

        # 일일 수집이 이미 저장한 값이 있으면 비교
        if 'image_urls' in post and result['status'] == 'ok':
            record['scraped_image_urls'] = post['image_urls']
            record['matched'] = post['image_urls'] == result['image_urls']
            stats['compared'] += 1
            stats['matched' if record['matched'] else 'mismatched'] += 1

        results.append(record)

        msg = f"[{i}/{len(posts)}] {result['status']} {post_url} 사진 {len(result['image_urls'] or [])}장"
        if result['detail']:
            msg += f" ({result['detail']})"
        if record.get('matched') is False:
            msg += " [기존 수집값과 다름]"
        logger.info(msg)

        if result['status'] == 'error':
            consecutive_errors += 1
            if consecutive_errors >= MAX_CONSECUTIVE_ERRORS:
                logger.error(f"연속 오류 {consecutive_errors}건이라 중단합니다. 차단이나 응답 형식 변경을 확인하세요.")
                break
        else:
            consecutive_errors = 0

        if i < len(posts):
            time.sleep(random.uniform(*REQUEST_DELAY_RANGE))

    with open(output_path, 'w', encoding='utf-8') as f:
        json.dump(results, f, ensure_ascii=False, indent=4)

    with_photos = sum(1 for r in results if r['status'] == 'ok' and r['image_urls'])
    logger.info("=" * 50)
    logger.info(f"처리 {len(results)}건: ok {stats['ok']} (사진 있음 {with_photos}), "
                f"unavailable {stats['unavailable']}, error {stats['error']}, url 불량 {stats['invalid_url']}")
    if stats['compared']:
        logger.info(f"기존 수집값 비교 {stats['compared']}건: 일치 {stats['matched']}, 불일치 {stats['mismatched']}")
    logger.info(f"결과 파일: {output_path}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="[프로토타입] 공개 임베드 응답으로 게시글 사진 URL 추출")
    parser.add_argument("--input", default=DEFAULT_INPUT, help="입력 파일 (기본: data/summarized_posts_agg.json)")
    parser.add_argument("--output", default=DEFAULT_OUTPUT,
                        help="결과 파일 (기본: data/summarized_posts_agg_image_urls.json)")
    parser.add_argument("--limit", type=int, default=None, help="앞에서부터 처리할 최대 게시글 수")
    parser.add_argument("--only-missing", action="store_true", help="image_urls 키가 없는 게시글만 처리")
    args = parser.parse_args()

    if os.path.abspath(args.output) == os.path.abspath(args.input):
        parser.error("결과 파일은 입력 파일과 달라야 합니다. (입력 파일은 바꾸지 않습니다)")

    main(args.input, args.output, limit=args.limit, only_missing=args.only_missing)
