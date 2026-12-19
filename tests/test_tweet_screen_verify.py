import os
import ast
import sys
import json
import site
import tempfile
import subprocess
import datetime as dt

import pytest

src_path = os.path.dirname(__file__)
pjt_home_path = os.path.abspath(os.path.join(src_path, os.pardir))
site.addsitedir(pjt_home_path)

from src.services import tweet_screen_verify as tsv
from src.services import tweet_source_fetch as sf


# ------------------------------------------------------------------ 고정 입력
# 본문은 모두 지어낸 글이다. 태그·속성 구조만 2026-12-19 에 로그인 없이 연 글 화면 HTML(s1·s3·s4·s5)과 같게 줄여 만든다:
# <link rel="canonical">, 본문 div[lang][dir=auto](whitespace-pre-wrap) 안의 span·a[href^="https://t.co/"]·글자 줄바꿈,
# 본문 뒤 형제 div 의 img[src^="https://pbs.twimg.com/media/"], 인용 글 틀(data-slot="embedded-tweet-frame" > article),
# 본문 앞의 "Show translation" 버튼, 정상 화면에도 있는 "Log in or sign up for X" 등의 글자, Google 로그인 버튼 iframe.

USER = "sample_user"
TWITTER_EPOCH_MS = 1288834974657
KST = dt.timezone(dt.timedelta(hours=9))
UTC = dt.timezone.utc


def id_for(when: dt.datetime, seq: int = 0) -> str:
    ms = int(when.timestamp() * 1000)
    return str(((ms - TWITTER_EPOCH_MS) << 22) + seq)


PID = id_for(dt.datetime(2026, 12, 5, 9, 30, 15, tzinfo=UTC))
PID2 = id_for(dt.datetime(2026, 12, 5, 11, 0, 0, tzinfo=UTC))
PID3 = id_for(dt.datetime(2026, 12, 6, 1, 2, 3, tzinfo=UTC))
PID4 = id_for(dt.datetime(2026, 12, 6, 4, 5, 6, tzinfo=UTC))
QUIET = dt.datetime(2026, 12, 19, 3, 0, 0, tzinfo=KST).astimezone(UTC)   # 배치 시간대가 아닌 시각

SHOW_TRANSLATION = ('<div class="flex items-center gap-1"><span class="text-secondary"><svg viewBox="0 0 24 24">'
                    '<path d="m9 15 8-6"></path></svg></span><button class="flex min-h-[1lh] cursor-pointer items-center '
                    'bg-transparent hover:underline" type="button"><span class="max-w-full text-subtext2 font-normal '
                    'text-brand">Show translation</span></button></div>')
GSI_IFRAMES = ('<iframe src="https://accounts.google.com/gsi/button?theme=outline&amp;size=large&amp;shape=pill'
               '&amp;client_id=1-abc.apps.googleusercontent.com&amp;iframe_id=gsi_1_2&amp;hl=en" '
               'class="L5Fo6c-PQbLGe"></iframe><iframe style="display: none;"></iframe>')


def span(text, bold=False):
    weight = "font-bold" if bold else "font-[weight:inherit]"
    return f'<span class="max-w-full text-[length:inherit] {weight} text-[color:inherit]">{text}</span>'


def tco(code, shown, title="https://www.example.com/jp/ja/knowledge/column/vol1.html"):
    return ('<span class="max-w-full text-[length:inherit] font-[weight:inherit] text-[color:inherit]">'
            f'<a href="https://t.co/{code}" class="rounded-xs disabled:cursor-not-allowed x-link hover:underline '
            f'max-w-full text-brand" rel="noopener noreferrer nofollow" target="_blank" title="{title}">{shown}</a></span>')


def body_div(inner, lang="ja"):
    return ('<div class="max-w-full text-lead font-normal text-primary whitespace-pre-wrap letterforms-chirp '
            f'wrap-anywhere" dir="auto" lang="{lang}">{inner}</div>')


def photo_imgs(*keys, user=USER, pid=PID, ext="jpg"):
    blocks = []
    for number, key in enumerate(keys, start=1):
        blocks.append(
            '<div class="relative overflow-hidden rounded-md" style="aspect-ratio: 1.33333 / 1;">'
            '<div class="relative h-full w-full"><div class="relative h-full w-full"><div inert="" class="h-full w-full">'
            '<div data-slot="xds-context-menu-trigger" class="h-full w-full">'
            f'<img fetchpriority="high" height="2250" width="3000" alt="Image" class="w-full" decoding="async" '
            f'srcset="https://pbs.twimg.com/media/{key}?format={ext}&amp;name=small 680w, '
            f'https://pbs.twimg.com/media/{key}?format={ext}&amp;name=large 2048w" '
            f'src="https://pbs.twimg.com/media/{key}?format={ext}&amp;name=large"></div></div>'
            f'<a class="absolute inset-0 z-10" href="/{user}/status/{pid}/photo/{number}"><span class="sr-only">View media'
            '</span></a></div></div></div>')
    return "".join(blocks)


def media(inner):
    """본문 바로 뒤 형제 요소 (사진·카드·인용 글 틀이 들어감)"""
    return f'<div class="flex flex-col gap-3 empty:hidden">{inner}</div>'


def card(code="CardLink01"):
    return ('<div class="flex flex-col gap-1">'
            f'<a href="https://t.co/{code}" class="x-link max-w-full relative block overflow-hidden rounded-md border" '
            'rel="noopener noreferrer" target="_blank"><div class="x-image-shimmer relative w-full overflow-hidden" '
            'style="aspect-ratio: 1.91 / 1;"><img fetchpriority="high" alt="Card image" class="h-full w-full object-cover" '
            'src="https://pbs.twimg.com/card_img/1234567890123456789/AbCdEfGh?format=jpg&amp;name=medium"></div>'
            '<div class="absolute bottom-3"><div class="inline-flex"><div class="text-white" dir="auto">カードの見出し例</div>'
            f'</div></div></a><a href="https://t.co/{code}" class="x-link block w-fit" rel="noopener noreferrer" '
            'target="_blank"><div class="max-w-full text-subtext2 text-secondary line-clamp-1">From example.com</div></a></div>')


def quote_frame(text="引用された文の例です。", key=None, quoted="quoted_user", qid="2120000000000000009"):
    text_div = ('<div class="max-w-full text-body font-normal text-primary line-clamp-5 whitespace-pre-wrap letterforms-chirp '
                f'wrap-anywhere" dir="auto" lang="ja">{span(text)}</div>') if text is not None else ""
    photo = (f'<div class="mt-2"><img alt="Image" src="https://pbs.twimg.com/media/{key}?format=jpg&amp;name=small"></div>'
             if key else "")
    return (f'<div data-slot="embedded-tweet-frame" role="link" tabindex="0" class="relative embedded-tweet cursor-pointer" '
            f'data-href="/{quoted}/status/{qid}"><a aria-hidden="true" class="absolute inset-0 pointer-events-none" '
            f'href="/{quoted}/status/{qid}" tabindex="-1"></a><article><div class="flex flex-col gap-1 p-3">'
            f'<div class="flex min-w-0 items-center gap-1"><img alt="@{quoted}" class="size-full object-cover" '
            f'src="https://pbs.twimg.com/profile_images/1/abc_normal.jpg"><span dir="ltr">@{quoted}</span></div>'
            f'{text_div}{photo}</div></article></div>')


def reply_article(text="返信の例です。", key=None, lang="ko"):
    """s1·s6 처럼 본문 글 뒤에 나오는 답글 (lang 요소, Show more 버튼, 답글 사진)"""
    photo = (f'<div class="mt-2"><img alt="Image" src="https://pbs.twimg.com/media/{key}?format=jpg&amp;name=small"></div>'
             if key else "")
    return ('<div class="border-b"><article><div class="flex flex-col gap-1">'
            '<div class="max-w-full text-body font-normal text-primary whitespace-pre-wrap letterforms-chirp wrap-anywhere" '
            f'dir="auto" lang="{lang}"><span id="_r_4e_-text">{span(text)}</span> '
            '<button class="max-w-full text-brand hover:underline" lang="en" type="button">Show more</button></div>'
            f'{photo}</div></article></div>')


def page(body_inner, media_html="", after="", user=USER, pid=PID, lang="ja", canonical=None, header_extra=SHOW_TRANSLATION,
         tail="", head_extra=""):
    """로그인 없이 연 글 화면 (본문 글 article 안에서 본문 div 의 부모가 머리·본문·사진·시각 div 를 담음)"""
    canonical = f"https://x.com/{user}/status/{pid}" if canonical is None else canonical
    canonical_tag = f'<link rel="canonical" href="{canonical}">' if canonical else ""
    body = body_div(body_inner, lang) if body_inner is not None else ""
    return ('<html lang="en" dir="ltr" style="color-scheme: light;"><head><meta charset="utf-8">'
            f'<meta property="og:url" content="https://x.com/{user}/status/{pid}">'
            f'<link rel="sitemap" type="application/xml" href="https://x.com/sitemap.xml">{canonical_tag}'
            '<title>Sample on X: "見出し" / X</title><style>.x-link{color:blue}</style>'
            f'<script>window.__STATE__ = {{"a": 1}};</script>{head_extra}</head>'
            '<body><div id="react-root"><main><div class="flex flex-col"><article><div class="flex flex-col gap-3 px-4">'
            f'<div class="flex items-center gap-1"><a href="/{user}"><span>Sample</span></a>'
            '<button aria-label="More" type="button"><svg viewBox="0 0 24 24"><use href="#icon-more-dots-hor"></use></svg>'
            f'</button></div>{header_extra}{body}{media_html}'
            f'<div class="text-secondary flex shrink items-center"><a href="/{user}/status/{pid}" aria-current="page">'
            '<time>10:16 PM · Dec 1, 2026</time></a><span aria-hidden="true">·</span><div>17.5K</div><div>Views</div></div>'
            f'</div></article>{after}'
            '<div class="flex flex-col"><span>Log in or sign up for X</span><a href="/i/flow/login"><span>Continue to X</span>'
            f'</a><button type="button"><span>See all the replies</span></button>{GSI_IFRAMES}</div>{tail}'
            '</div></main></div></body></html>')


# s3 형태: 링크 생략표 + 사진
S3_BODY = (span("【見出しの例】", bold=True) + span("\n\n各項目の説明文です\n\n出典：テスト社\n")
           + tco("Abc123XyZ0", "example.com/jp/ja/knowled…"))
S3_SAVED = "【見出しの例】\n\n各項目の説明文です\n\n出典：テスト社\nexample.com/jp/ja/knowled\n…"
# s4 형태: 사진 없는 끝 링크 + 카드
S4_BODY = (span("【ニュースの見出し例\u3000第2報】", bold=True) + span("\n\n出典：テスト新聞\n")
           + tco("JoH1UtL1jo", "news.example.com/article/DGXZQO…"))
S4_SAVED = "【ニュースの見出し例\u3000第2報】\n\n出典：テスト新聞"


def capture(url, html_text):
    return tsv.ScreenCapture(current_url=url, page_source=html_text)


def status_url(pid, user=USER):
    return f"https://x.com/{user}/status/{pid}"


# ------------------------------------------------------------------ 1. 본문

def test_body_is_first_lang_element_after_html_with_spans_joined_and_newlines_kept():
    inner = (span("一行目です", bold=True) + span("\n\n二行目です<br>三行目です\n")
             + "<br>" + span("四行目です"))
    read = tsv.parse_screen_html(page(inner, after=reply_article("返信の文です。")))
    assert read.body_text == "一行目です\n\n二行目です\n三行目です\n\n四行目です"
    assert read.body_lang == "ja"
    assert read.lang_element_count == 3            # 본문, 답글 div, 답글의 Show more 버튼 (<html lang> 은 세지 않음)
    assert "返信の文" not in read.body_text
    assert "Show translation" not in read.body_text  # 본문 앞의 버튼은 본문이 아님


def test_long_body_with_literal_newlines_and_following_reply_lang_element_like_s1():
    lines = [f"第{n}段落の文章です。" for n in range(1, 40)]
    inner = span("\n\n".join(lines))
    read = tsv.parse_screen_html(page(inner, media(photo_imgs("LongKeyAAA1")),
                                      after=reply_article("返信", key="ReplyKeyZZ9")))
    assert read.body_text == "\n\n".join(lines)
    assert tsv.screen_saved_text(read) == "\n\n".join(lines)
    assert read.photo_keys == ["LongKeyAAA1"]


def test_html_entities_in_body_are_decoded():
    read = tsv.parse_screen_html(page(span("A &amp; B &lt;テスト&gt; &quot;引用&quot;")))
    assert read.body_text == 'A & B <テスト> "引用"'


# ------------------------------------------------------------------ 2. 링크 생략표

def test_link_shown_with_ellipsis_gets_newline_before_it_and_other_links_unchanged():
    inner = (span("前の文 ") + tco("Link000001", "example.com/a/b/c…") + span(" 中の文 ")
             + tco("Link000002", "example.org") + span(" 後ろの文"))
    read = tsv.parse_screen_html(page(inner, media(photo_imgs("PhotoKey01"))))
    assert read.links == [(4, "example.com/a/b/c…"), (27, "example.org")]
    assert tsv.screen_saved_text(read) == "前の文 example.com/a/b/c\n… 中の文 example.org 後ろの文"


def test_two_ellipsis_links_are_both_split_without_shifting_positions():
    inner = tco("Link000001", "a.example/x…") + span("と") + tco("Link000002", "b.example/y…") + span("。")
    read = tsv.parse_screen_html(page(inner, media(photo_imgs("PhotoKey01"))))
    assert tsv.screen_saved_text(read) == "a.example/x\n…とb.example/y\n…。"


# ------------------------------------------------------------------ 3·4. 끝 링크

def test_trailing_link_removed_when_no_photo_or_video_like_s4_card():
    read = tsv.parse_screen_html(page(S4_BODY, media(card())))
    assert read.photo_keys == [] and not read.has_video
    assert tsv.screen_saved_text(read) == S4_SAVED


def test_trailing_link_kept_with_ellipsis_newline_when_photo_like_s3():
    read = tsv.parse_screen_html(page(S3_BODY, media(photo_imgs("HYfTestKey0", ext="png"))))
    assert read.photo_keys == ["HYfTestKey0"]
    assert tsv.screen_saved_text(read) == S3_SAVED


def test_link_in_middle_is_not_removed_without_media():
    inner = span("前 ") + tco("Link000001", "example.com/x") + span(" 後")
    read = tsv.parse_screen_html(page(inner))
    assert tsv.screen_saved_text(read) == "前 example.com/x 後"


@pytest.mark.parametrize("video_html", [
    '<div class="relative"><video preload="none" poster="https://pbs.twimg.com/amplify_video_thumb/1/img/a.jpg">'
    '<source src="blob:https://x.com/abc" type="video/mp4"></video></div>',
    '<div class="relative"><img alt="Embedded video" src="https://pbs.twimg.com/ext_tw_video_thumb/1/pu/img/b.jpg"></div>',
])
def test_trailing_link_kept_when_video(video_html):
    read = tsv.parse_screen_html(page(S4_BODY, media(video_html)))
    assert read.has_video is True
    assert read.photo_keys == []
    assert tsv.screen_saved_text(read) == S4_SAVED + "\nnews.example.com/article/DGXZQO\n…"


# ------------------------------------------------------------------ 5. 사진 영역

def test_photo_keys_exclude_quote_photos_after_next_lang_element_like_s5():
    read = tsv.parse_screen_html(page(span("本文です。"), media(photo_imgs("OwnKeyAAA01") + quote_frame(key="QuoteKey001"))))
    assert read.photo_keys == ["OwnKeyAAA01"]
    assert read.lang_element_count == 2


def test_photo_keys_stop_at_next_lang_element_inside_same_parent():
    sibling = ('<div dir="auto" lang="ja">' + span("別の文") + '</div>'
               '<div><img alt="Image" src="https://pbs.twimg.com/media/AfterLang01?format=jpg&amp;name=small"></div>')
    read = tsv.parse_screen_html(page(span("本文です。"), sibling))
    assert read.photo_keys == []


def test_photo_keys_stop_when_parent_of_body_closes():
    sidebar = '<aside><img alt="Image" src="https://pbs.twimg.com/media/SideBar0001?format=jpg&amp;name=small"></aside>'
    read = tsv.parse_screen_html(page(span("本文です。"), after=sidebar, tail=sidebar))
    assert read.photo_keys == []


def test_photo_keys_exclude_media_only_quote_frame_without_lang_element():
    read = tsv.parse_screen_html(page(span("本文です。"), media(photo_imgs("OwnKeyAAA01") + quote_frame(text=None, key="QuoteKey002"))))
    assert read.photo_keys == ["OwnKeyAAA01"]


def test_photo_keys_keep_order_and_drop_duplicates():
    read = tsv.parse_screen_html(page(span("本文です。"), media(photo_imgs("KeyB000002", "KeyA000001", "KeyB000002"))))
    assert read.photo_keys == ["KeyB000002", "KeyA000001"]


def test_card_image_and_profile_image_are_not_photos():
    read = tsv.parse_screen_html(page(span("本文 ") + tco("CardLink01", "example.com"), media(card())))
    assert read.photo_keys == []


# ------------------------------------------------------------------ 6. 폭 없는 공백·끝 공백

def test_zero_width_space_and_trailing_spaces_removed():
    read = tsv.parse_screen_html(page(span("前\u200bの文\u200b\u3000中\n後ろ  \n\n")))
    assert tsv.screen_saved_text(read) == "前の文\u3000中\n後ろ"


def test_saved_text_of_missing_body_is_empty_string():
    assert tsv.screen_saved_text(tsv.ScreenRead()) == ""


# ------------------------------------------------------------------ 7. 판정

LOGIN_HTML = ('<html lang="en"><head><title>Log in to X / X</title></head><body><div id="react-root"><h1>Sign in to X</h1>'
              '<input name="text"></div></body></html>')


@pytest.mark.parametrize("current_url", [
    "https://x.com/i/flow/login?redirect_after_login=%2Fsample_user%2Fstatus%2F1",
    "https://x.com/login",
    "https://x.com/login/",
    "https://twitter.com/i/flow/login",
])
def test_judge_login_url_is_login_wall(current_url):
    assert tsv.judge_screen(tsv.parse_screen_html(LOGIN_HTML), current_url, PID, USER) == tsv.STOP_LOGIN_WALL
    # 본문이 보이는 화면이어도 로그인 경로면 로그인 벽이 먼저다
    assert tsv.judge_screen(tsv.parse_screen_html(page(span("本文"))), current_url, PID, USER) == tsv.STOP_LOGIN_WALL


def test_account_name_starting_with_login_is_not_login_wall():
    read = tsv.parse_screen_html(page(span("本文"), user="loginbot"))
    assert tsv.judge_screen(read, status_url(PID, "loginbot"), PID, "loginbot") is None


@pytest.mark.parametrize("src", ["https://client-api.arkoselabs.com/fc/gc/?token=abc",
                                 "https://x.com/i/CAPTCHA/frame", "https://example.com/challenge?id=1"])
def test_judge_captcha_iframe(src):
    html_text = page(None, tail=f'<iframe src="{src}"></iframe>')
    read = tsv.parse_screen_html(html_text)
    assert read.has_captcha is True
    assert tsv.judge_screen(read, status_url(PID), PID, USER) == tsv.STOP_CAPTCHA


def test_judge_no_lang_element_is_no_body():
    read = tsv.parse_screen_html(page(None))
    assert read.body_text is None
    assert tsv.judge_screen(read, status_url(PID), PID, USER) == tsv.STOP_NO_BODY
    assert tsv.judge_screen(tsv.parse_screen_html(""), status_url(PID), PID, USER) == tsv.STOP_NO_BODY


@pytest.mark.parametrize("canonical", [
    f"https://x.com/{USER}/status/{PID2}",          # 다른 글
    f"https://x.com/other_user/status/{PID}",       # 다른 계정
    f"https://x.com/{USER}",                         # 글이 아닌 화면
    f"https://x.com/{USER}/status/{PID}/photo/1",
    "",                                              # canonical 없음
])
def test_judge_canonical_of_other_page_is_wrong_page(canonical):
    read = tsv.parse_screen_html(page(span("本文"), canonical=canonical))
    assert tsv.judge_screen(read, status_url(PID), PID, USER) == tsv.STOP_WRONG_PAGE


def test_judge_canonical_account_case_and_trailing_slash_are_ignored():
    read = tsv.parse_screen_html(page(span("本文"), canonical=f"https://x.com/Sample_User/status/{PID}/"))
    assert tsv.judge_screen(read, status_url(PID), PID, USER) is None


@pytest.mark.parametrize("extra", [
    '<div><button type="button"><span>Show original</span></button></div>',
    '<div><button type="button"><span>원문 보기</span></button></div>',
    '<div><button type="button"><span>原文を表示</span></button></div>',
    '<div><button aria-label="Show original" type="button"><svg viewBox="0 0 24 24"></svg></button></div>',
])
def test_judge_show_original_text_is_translated(extra):
    read = tsv.parse_screen_html(page(span("Translated text"), header_extra=extra))
    assert read.has_show_original is True
    assert tsv.judge_screen(read, status_url(PID), PID, USER) == tsv.STOP_TRANSLATED


def test_judge_normal_screen_is_none_even_with_login_prompts_and_show_translation():
    html_text = page(S3_BODY, media(photo_imgs("HYfTestKey0")),
                     head_extra='<script>var label = "Show original";</script>')   # script 안의 글자는 보지 않는다
    read = tsv.parse_screen_html(html_text)
    assert read.has_captcha is False and read.has_show_original is False
    assert read.canonical_url == status_url(PID)
    assert tsv.judge_screen(read, status_url(PID), PID, USER) is None
    assert tsv.judge_screen(read, status_url(PID), PID) is None      # 계정을 주지 않으면 글 id 만 본다


# ------------------------------------------------------------------ 8. 대조

def stored_post(text, image_urls=(), pid=PID, user=USER):
    return {"url": status_url(pid, user), "id": pid, "created_at": "2026-12-05T09:30:15.000Z", "text": text,
            "image_urls": list(image_urls)}


def large(key, ext="jpg"):
    return f"https://pbs.twimg.com/media/{key}?format={ext}&name=large"


def test_compare_same():
    read = tsv.parse_screen_html(page(S3_BODY, media(photo_imgs("HYfTestKey0", ext="png"))))
    result = tsv.compare_with_stored(read, stored_post(S3_SAVED, [large("HYfTestKey0", "png")]))
    assert result["result"] == tsv.RESULT_SAME
    assert result["first_diff"] is None and result["photos_same"] is True
    assert result["screen_length"] == result["stored_length"] == len(S3_SAVED)
    assert (result["screen_photo_count"], result["stored_photo_count"]) == (1, 1)


def test_compare_text_different_reports_position_lengths_and_one_char_but_no_text():
    read = tsv.parse_screen_html(page(S3_BODY, media(photo_imgs("HYfTestKey0"))))
    changed = S3_SAVED.replace("説明文", "説明分")
    result = tsv.compare_with_stored(read, stored_post(changed, [large("HYfTestKey0")]))
    assert result["result"] == tsv.RESULT_TEXT_DIFFERENT
    assert result["first_diff"] == S3_SAVED.index("説明文") + 2
    assert (result["screen_char"], result["stored_char"]) == (repr("文"), repr("分"))
    assert result["screen_length"] == len(S3_SAVED) and result["stored_length"] == len(changed)
    dumped = json.dumps(result, ensure_ascii=False)
    assert "各項目" not in dumped and "出典" not in dumped


def test_compare_text_prefix_difference_points_at_shorter_length():
    read = tsv.parse_screen_html(page(span("あいうえお"), media(photo_imgs("PhotoKey01"))))
    result = tsv.compare_with_stored(read, stored_post("あいうえおかき", [large("PhotoKey01")]))
    assert result["result"] == tsv.RESULT_TEXT_DIFFERENT
    assert result["first_diff"] == 5 and result["screen_char"] is None and result["stored_char"] == repr("か")


@pytest.mark.parametrize("image_urls", [[], [large("OtherKey01")], [large("PhotoKey02"), large("PhotoKey01")],
                                        [large("PhotoKey01")]])
def test_compare_photos_different_when_only_photos_differ(image_urls):
    read = tsv.parse_screen_html(page(span("本文"), media(photo_imgs("PhotoKey01", "PhotoKey02"))))
    result = tsv.compare_with_stored(read, stored_post("本文", image_urls))
    assert result["result"] == tsv.RESULT_PHOTOS_DIFFERENT
    assert result["first_diff"] is None and result["photos_same"] is False


def test_compare_photo_key_ignores_extension_and_size_query():
    read = tsv.parse_screen_html(page(span("本文"), media(photo_imgs("PhotoKey01"))))
    stored = stored_post("本文", ["https://pbs.twimg.com/media/PhotoKey01.jpg?name=orig"])
    assert tsv.compare_with_stored(read, stored)["result"] == tsv.RESULT_SAME


def test_compare_stored_without_text_is_text_different():
    read = tsv.parse_screen_html(page(span("本文")))
    result = tsv.compare_with_stored(read, {"id": PID, "image_urls": []})
    assert result["result"] == tsv.RESULT_TEXT_DIFFERENT and result["stored_length"] is None


# ------------------------------------------------------------------ 9. 배치 시간대

def kst(y, mo, d, h, mi, s=0):
    return dt.datetime(y, mo, d, h, mi, s, tzinfo=KST).astimezone(UTC)


@pytest.mark.parametrize("when, expected", [
    (kst(2026, 12, 19, 19, 35), "19:40"),
    (kst(2026, 12, 19, 19, 40), "19:40"),
    (kst(2026, 12, 19, 20, 0), "19:40"),
    (kst(2026, 12, 19, 19, 34), None),
    (kst(2026, 12, 19, 20, 1), None),
    (kst(2026, 12, 19, 17, 55), "18:00"),
    (kst(2026, 12, 19, 18, 20), "18:00"),
    (kst(2026, 12, 19, 17, 54), None),
    (kst(2026, 12, 19, 18, 21), None),
    (kst(2026, 12, 20, 0, 35), "00:40"),
    (kst(2026, 12, 20, 1, 0), "00:40"),
    (kst(2026, 12, 20, 0, 34), None),
    (kst(2026, 12, 20, 1, 1), None),
    (kst(2026, 12, 19, 23, 59), None),
    (kst(2026, 12, 19, 21, 45), "21:40"),
    (kst(2026, 12, 19, 7, 40), "07:40"),
    (kst(2026, 12, 19, 11, 30), None),
    (kst(2026, 12, 19, 13, 59), "13:40"),
    (kst(2026, 12, 19, 3, 0), None),
])
def test_batch_window_at_kst_times(when, expected):
    assert tsv.batch_window_at(when) == expected


def test_batch_window_at_converts_utc_across_midnight():
    # UTC 12-19 15:40 = KST 12-20 00:40 (UTC 날짜와 KST 날짜가 다름)
    assert tsv.batch_window_at(dt.datetime(2026, 12, 19, 15, 40, tzinfo=UTC)) == "00:40"
    assert tsv.batch_window_at(dt.datetime(2026, 12, 19, 15, 34, tzinfo=UTC)) is None
    # UTC 23:59 = KST 다음 날 08:59 (07:40 시간대는 08:00 에 끝남)
    assert tsv.batch_window_at(dt.datetime(2026, 12, 19, 23, 59, tzinfo=UTC)) is None
    # UTC 22:40 = KST 다음 날 07:40
    assert tsv.batch_window_at(dt.datetime(2026, 12, 19, 22, 40, tzinfo=UTC)) == "07:40"
    # 시각대가 없는 시각은 UTC 로 본다 (10:40Z = KST 19:40)
    assert tsv.batch_window_at(dt.datetime(2026, 12, 19, 10, 40)) == "19:40"


# ------------------------------------------------------------------ 실행 (가짜 브라우저, 가짜 시계)

class Clock:
    def __init__(self, start=QUIET):
        self.t = start
        self.sleeps = []

    def now(self):
        return self.t

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.t += dt.timedelta(seconds=seconds)


class FakeBrowser:
    def __init__(self, lab):
        self.lab = lab
        self.opened = []
        self.closed = 0
        lab.browsers.append(self)

    def open(self, url):
        self.opened.append(url)
        self.lab.opened.append(url)
        result = self.lab.pages[url]
        if isinstance(result, Exception):
            raise result
        return result

    def close(self):
        self.closed += 1


class Lab:
    """browser_factory 자리. 부를 때마다 새 FakeBrowser 를 만든다."""

    def __init__(self, pages=None):
        self.pages = pages or {}
        self.browsers = []
        self.opened = []

    def factory(self):
        return FakeBrowser(self)


def sample(pid, text="本文です。", image_urls=(), user=USER, stored=True, is_reply=False):
    return tsv.ScreenSample(url=status_url(pid, user), post_id=pid, user=user,
                            stored=stored_post(text, image_urls, pid, user) if stored else None,
                            stored_file=f"20261205/{user}_posts.json" if stored else None, is_reply=is_reply)


def same_page(pid, text="本文です。", user=USER):
    return capture(status_url(pid, user), page(span(text), pid=pid, user=user))


def run(samples, lab, tmp_path, clock=None, uniform=lambda low, high: low, **kwargs):
    clock = clock or Clock()
    return tsv.run_verify_screen(samples, str(tmp_path / "reports"), lab.factory, execute=True, now=clock.now,
                                 sleep=clock.sleep, uniform=uniform, **kwargs)


def results_of(summary):
    return [item["result"] for item in summary.report["samples"]]


# 10. 미리보기

def test_preview_never_calls_browser_factory_and_writes_nothing(tmp_path, caplog):
    def factory():
        raise AssertionError("미리보기에서 브라우저를 만들면 안 된다")
    samples = [sample(PID), sample(PID2, stored=False), sample(PID3, is_reply=True)]
    summary = tsv.run_verify_screen(samples, str(tmp_path / "reports"), factory, execute=False, now=lambda: QUIET)
    assert summary.exit_code == 0
    assert [item["plan"] for item in summary.report["samples"]] == ["open", "not_in_source", "skipped_reply"]
    assert summary.report["batch_window"] is None
    assert not (tmp_path / "reports").exists()


def test_preview_tells_batch_window_but_exit_code_zero(tmp_path, caplog):
    summary = tsv.run_verify_screen([sample(PID)], str(tmp_path / "r"), None, execute=False,
                                    now=lambda: kst(2026, 12, 19, 19, 40))
    assert summary.exit_code == 0 and summary.batch_window == "19:40"
    assert "배치 시간대" in caplog.text


# 11. 대기

def test_wait_between_screens_is_at_least_20_seconds_and_none_before_first(tmp_path):
    pids = [PID, PID2, PID3]
    lab = Lab({status_url(p): same_page(p) for p in pids})
    clock = Clock()
    ranges = []

    def uniform(low, high):
        ranges.append((low, high))
        return low

    summary = run([sample(p) for p in pids], lab, tmp_path, clock=clock, uniform=uniform)
    assert summary.exit_code == 0
    assert clock.sleeps == [20.0, 20.0]            # 화면 3개 사이 2번, 첫 화면 전에는 없음
    assert ranges == [tsv.DEFAULT_SCREEN_DELAY_RANGE] * 2


def test_no_wait_before_first_opened_screen_even_after_skipped_samples(tmp_path):
    lab = Lab({status_url(PID3): same_page(PID3)})
    clock = Clock()
    summary = run([sample(PID, stored=False), sample(PID2, is_reply=True), sample(PID3)], lab, tmp_path, clock=clock)
    assert clock.sleeps == []
    assert results_of(summary) == ["not_in_source", "skipped_reply", "same"]


@pytest.mark.parametrize("delay_range", [(10.0, 30.0), (19.9, 30.0), (25.0, 21.0)])
def test_run_rejects_delay_below_20_seconds(tmp_path, delay_range):
    lab = Lab({status_url(PID): same_page(PID)})
    with pytest.raises(ValueError):
        run([sample(PID)], lab, tmp_path, delay_range=delay_range)
    assert lab.browsers == []


def write_source(tmp_path, posts, user=USER):
    """--source-dir: 글 id 의 UTC 날짜 폴더에 {user}_posts.json"""
    source = tmp_path / "source"
    by_day = {}
    for post in posts:
        ymd = sf.created_at_from_post_id(post["id"]).strftime("%Y%m%d")
        by_day.setdefault(ymd, []).append(post)
    for ymd, day_posts in by_day.items():
        (source / ymd).mkdir(parents=True, exist_ok=True)
        (source / ymd / f"{user}_posts.json").write_text(json.dumps({"data": day_posts}, ensure_ascii=False),
                                                       encoding="utf-8")
    source.mkdir(exist_ok=True)
    return source


def write_urls(tmp_path, pids, user=USER):
    path = tmp_path / "urls.txt"
    path.write_text("".join(f"{status_url(p, user)}\n" for p in pids), encoding="utf-8")
    return path


@pytest.mark.parametrize("extra", [["--delay-min", "10"], ["--delay-min", "19.5", "--delay-max", "30"],
                                   ["--delay-min", "25", "--delay-max", "21"]])
def test_main_delay_below_20_seconds_is_argument_error(tmp_path, extra):
    source = write_source(tmp_path, [stored_post("本文です。")])
    lab = Lab()
    with pytest.raises(SystemExit) as exc:
        sf.main(["verify-screen", "--urls-file", str(write_urls(tmp_path, [PID])), "--source-dir", str(source),
                 "--execute", *extra], browser_factory=lab.factory)
    assert exc.value.code == 2
    assert lab.browsers == []


# 12. 표본 상한

def test_main_eleven_urls_is_argument_error_and_no_browser(tmp_path):
    pids = [id_for(dt.datetime(2026, 12, 5, 9, 0, n, tzinfo=UTC)) for n in range(11)]
    source = write_source(tmp_path, [stored_post("本文", pid=p) for p in pids])
    lab = Lab()
    for extra in ([], ["--execute"]):
        with pytest.raises(SystemExit) as exc:
            sf.main(["verify-screen", "--urls-file", str(write_urls(tmp_path, pids)), "--source-dir", str(source), *extra],
                    browser_factory=lab.factory)
        assert exc.value.code == 2
    assert lab.browsers == []
    assert not (source / "reports").exists()


def test_run_rejects_more_than_ten_samples(tmp_path):
    lab = Lab()
    with pytest.raises(ValueError):
        run([sample(id_for(dt.datetime(2026, 12, 5, 9, 0, n, tzinfo=UTC))) for n in range(11)], lab, tmp_path)
    assert lab.browsers == []


@pytest.mark.parametrize("extra", [["--lang", "en-US --remote-debugging-port=1"], ["--lang", ""]])
def test_main_bad_lang_is_argument_error(tmp_path, extra):
    source = write_source(tmp_path, [stored_post("本文です。")])
    with pytest.raises(SystemExit) as exc:
        sf.main(["verify-screen", "--urls-file", str(write_urls(tmp_path, [PID])), "--source-dir", str(source), *extra])
    assert exc.value.code == 2


def test_main_missing_source_dir_is_argument_error(tmp_path):
    with pytest.raises(SystemExit) as exc:
        sf.main(["verify-screen", "--urls-file", str(write_urls(tmp_path, [PID])), "--source-dir", str(tmp_path / "none")])
    assert exc.value.code == 2


# 13. 브라우저는 표본마다 새로, 예외가 나도 닫음

def test_new_browser_per_screen_and_each_closed_once(tmp_path):
    pids = [PID, PID2, PID3]
    lab = Lab({status_url(p): same_page(p) for p in pids})
    summary = run([sample(p) for p in pids], lab, tmp_path)
    assert len(lab.browsers) == 3
    assert len({id(b) for b in lab.browsers}) == 3
    assert [b.opened for b in lab.browsers] == [[status_url(p)] for p in pids]
    assert [b.closed for b in lab.browsers] == [1, 1, 1]
    assert summary.report["totals"]["opened"] == 3


def test_open_exception_still_closes_browser_and_stops_with_browser_error(tmp_path, caplog):
    lab = Lab({status_url(PID): same_page(PID), status_url(PID2): RuntimeError("chrome crashed"),
               status_url(PID3): same_page(PID3)})
    summary = run([sample(PID), sample(PID2), sample(PID3)], lab, tmp_path)
    assert [b.closed for b in lab.browsers] == [1, 1]
    assert summary.stop_reason == tsv.STOP_BROWSER_ERROR and summary.exit_code == 1
    assert results_of(summary) == ["same", "stopped", "pending"]
    assert summary.report["samples"][1]["detail"] == "RuntimeError: chrome crashed"
    assert status_url(PID3) not in lab.opened


def test_browser_factory_exception_is_browser_error(tmp_path):
    def factory():
        raise OSError("no chromedriver")
    summary = tsv.run_verify_screen([sample(PID)], str(tmp_path / "r"), factory, execute=True, now=lambda: QUIET,
                                    sleep=lambda s: None)
    assert summary.stop_reason == tsv.STOP_BROWSER_ERROR and summary.exit_code == 1


def test_close_exception_is_logged_and_result_kept(tmp_path, caplog):
    class BadClose(FakeBrowser):
        def close(self):
            super().close()
            raise RuntimeError("quit failed")
    lab = Lab({status_url(PID): same_page(PID)})
    summary = tsv.run_verify_screen([sample(PID)], str(tmp_path / "r"), lambda: BadClose(lab), execute=True,
                                    now=lambda: QUIET, sleep=lambda s: None)
    assert results_of(summary) == ["same"] and summary.exit_code == 0
    assert "브라우저를 닫다가 오류" in caplog.text


# 14. 중단 사유 뒤 표본은 열지 않음

LOGIN_URL = "https://x.com/i/flow/login?redirect_after_login=%2Fsample_user"


@pytest.mark.parametrize("bad_capture, reason", [
    (lambda pid: capture(LOGIN_URL, LOGIN_HTML), tsv.STOP_LOGIN_WALL),
    (lambda pid: capture(status_url(pid), page(None, pid=pid, tail='<iframe src="https://arkoselabs.com/x"></iframe>')),
     tsv.STOP_CAPTCHA),
    (lambda pid: capture(status_url(pid), page(None, pid=pid)), tsv.STOP_NO_BODY),
    (lambda pid: capture(status_url(pid), page(span("本文です。"), pid=pid, canonical=status_url(PID4))), tsv.STOP_WRONG_PAGE),
    (lambda pid: capture(status_url(pid), page(span("Translated."), pid=pid,
                                               header_extra="<button><span>Show original</span></button>")),
     tsv.STOP_TRANSLATED),
])
def test_stop_reason_leaves_rest_pending_and_unopened(tmp_path, bad_capture, reason):
    lab = Lab({status_url(PID): same_page(PID), status_url(PID2): bad_capture(PID2), status_url(PID3): same_page(PID3)})
    summary = run([sample(PID), sample(PID2), sample(PID3)], lab, tmp_path)
    assert summary.stop_reason == reason and summary.exit_code == 1
    assert results_of(summary) == ["same", "stopped", "pending"]
    assert summary.report["samples"][1]["stop_reason"] == reason
    assert summary.report["samples"][2]["detail"] == reason
    assert lab.opened == [status_url(PID), status_url(PID2)]
    report = json.loads(open(summary.report_path, encoding="utf-8").read())
    assert report["stop_reason"] == reason and report["exit_code"] == 1


def test_signal_stops_before_next_screen(tmp_path):
    lab = Lab({status_url(p): same_page(p) for p in (PID, PID2)})
    calls = {"n": 0}

    def stop_requested():
        calls["n"] += 1
        return calls["n"] > 2      # 첫 표본 전(1), 두 번째 표본 전(2), 대기 뒤(3)에서 멈춤
    summary = run([sample(PID), sample(PID2)], lab, tmp_path, stop_requested=stop_requested)
    assert summary.stop_reason == tsv.STOP_SIGNAL and summary.exit_code == 1
    assert results_of(summary) == ["same", "pending"]
    assert lab.opened == [status_url(PID)]


# 15. 배치 시간대

def test_start_in_batch_window_opens_no_browser_and_exit_code_one(tmp_path, caplog):
    lab = Lab({status_url(PID): same_page(PID)})
    summary = run([sample(PID), sample(PID2, stored=False)], lab, tmp_path, clock=Clock(kst(2026, 12, 19, 19, 38)))
    assert lab.browsers == []
    assert summary.stop_reason == tsv.STOP_BATCH_WINDOW and summary.batch_window == "19:40"
    assert summary.exit_code == 1
    assert results_of(summary) == ["pending", "pending"]
    assert summary.report["batch_window"] == "19:40"
    assert "배치 시간대" in caplog.text


def test_entering_batch_window_before_second_screen_stops_there(tmp_path):
    pids = [PID, PID2, PID3]
    lab = Lab({status_url(p): same_page(p) for p in pids})
    clock = Clock(kst(2026, 12, 19, 19, 34, 50))      # 시작은 시간대 밖, 20초 기다린 뒤 19:35:10 은 시간대
    summary = run([sample(p) for p in pids], lab, tmp_path, clock=clock)
    assert lab.opened == [status_url(PID)]
    assert summary.stop_reason == tsv.STOP_BATCH_WINDOW and summary.exit_code == 1
    assert results_of(summary) == ["same", "pending", "pending"]


# 16. 저장 본문 없음·답글

def test_not_in_source_is_not_opened_and_exit_code_one(tmp_path):
    lab = Lab({status_url(PID2): same_page(PID2)})
    summary = run([sample(PID, stored=False), sample(PID2)], lab, tmp_path)
    assert lab.opened == [status_url(PID2)]
    assert results_of(summary) == ["not_in_source", "same"]
    assert summary.stop_reason is None and summary.exit_code == 1


def test_reply_is_skipped_unopened_and_not_counted_in_exit_code(tmp_path):
    lab = Lab({status_url(PID2): same_page(PID2)})
    summary = run([sample(PID, is_reply=True), sample(PID2)], lab, tmp_path)
    assert lab.opened == [status_url(PID2)]
    assert results_of(summary) == ["skipped_reply", "same"]
    assert summary.exit_code == 0


def test_unknown_reply_state_is_opened(tmp_path):
    lab = Lab({status_url(PID): same_page(PID)})
    summary = run([sample(PID, is_reply=None)], lab, tmp_path)
    assert lab.opened == [status_url(PID)] and summary.exit_code == 0


# 17. 모두 같음·보고서

def test_all_same_exit_code_zero_and_report_name(tmp_path, caplog):
    lab = Lab({status_url(PID): capture(status_url(PID), page(S3_BODY, media(photo_imgs("HYfTestKey0", ext="png")))),
               status_url(PID2): capture(status_url(PID2), page(S4_BODY, media(card()), pid=PID2))})
    samples = [sample(PID, S3_SAVED, [large("HYfTestKey0", "png")]), sample(PID2, S4_SAVED)]
    summary = run(samples, lab, tmp_path, args={"command": "verify-screen"})
    assert summary.exit_code == 0 and summary.stop_reason is None
    assert results_of(summary) == ["same", "same"]
    assert os.path.dirname(summary.report_path) == str(tmp_path / "reports")
    assert os.path.basename(summary.report_path).endswith("_verify-screen.json")
    report = json.loads(open(summary.report_path, encoding="utf-8").read())
    assert report["mode"] == "execute" and report["exit_code"] == 0
    assert report["totals"]["same"] == 2 and report["totals"]["opened"] == 2
    assert report["args"] == {"command": "verify-screen"}
    assert "[1/2] 같음" in caplog.text
    assert f"화면 본문 {len(S3_SAVED)}자, 저장 본문 {len(S3_SAVED)}자, 사진 1/1" in caplog.text


def test_report_name_gets_number_when_same_second(tmp_path):
    lab = Lab({status_url(PID): same_page(PID)})
    first = run([sample(PID)], lab, tmp_path)
    second = run([sample(PID)], lab, tmp_path)
    assert os.path.basename(first.report_path).endswith("_verify-screen.json")
    assert os.path.basename(second.report_path).endswith("_2_verify-screen.json")


def test_text_different_report_and_log_have_no_body_text(tmp_path, caplog):
    secret = "ここは本文の中身なので保存してはいけない文章です"
    lab = Lab({status_url(PID): capture(status_url(PID), page(span(secret + "A")))})
    summary = run([sample(PID, secret + "B")], lab, tmp_path)
    assert results_of(summary) == ["text_different"] and summary.exit_code == 1
    item = summary.report["samples"][0]
    assert item["first_diff"] == len(secret)
    assert (item["screen_char"], item["stored_char"]) == ("'A'", "'B'")
    raw = open(summary.report_path, encoding="utf-8").read()
    assert secret not in raw and secret[:8] not in raw
    assert secret[:8] not in caplog.text


def test_photos_different_exit_code_one(tmp_path):
    lab = Lab({status_url(PID): capture(status_url(PID), page(span("本文"), media(photo_imgs("PhotoKey01"))))})
    summary = run([sample(PID, "本文", [large("PhotoKey09")])], lab, tmp_path)
    assert results_of(summary) == ["photos_different"] and summary.exit_code == 1


def test_save_html_writes_screen_per_post_id(tmp_path):
    lab = Lab({status_url(PID): same_page(PID)})
    summary = run([sample(PID)], lab, tmp_path, save_html_dir=str(tmp_path / "screens"))
    saved = tmp_path / "screens" / f"{PID}.html"
    assert saved.read_text(encoding="utf-8") == lab.pages[status_url(PID)].page_source
    assert summary.report["samples"][0]["saved_html"] == str(saved)


def test_main_execute_single_sample_end_to_end(tmp_path, monkeypatch):
    monkeypatch.setattr(tsv, "_utc_now", lambda: QUIET)
    post = stored_post(S3_SAVED, [large("HYfTestKey0", "png")])
    source = write_source(tmp_path, [post])
    lab = Lab({status_url(PID): capture(status_url(PID), page(S3_BODY, media(photo_imgs("HYfTestKey0", ext="png"))))})
    code = sf.main(["verify-screen", "--urls-file", str(write_urls(tmp_path, [PID])), "--source-dir", str(source),
                    "--execute", "--save-html"], browser_factory=lab.factory)
    assert code == 0
    reports = list((source / "reports").glob("*_verify-screen.json"))
    assert len(reports) == 1
    report = json.loads(reports[0].read_text(encoding="utf-8"))
    assert report["samples"][0]["result"] == "same"
    assert report["samples"][0]["stored_file"] == os.path.join("20261205", f"{USER}_posts.json")
    assert (source / "screens" / f"{PID}.html").exists()


def test_main_execute_in_batch_window_exit_code_one_without_browser(tmp_path, monkeypatch):
    monkeypatch.setattr(tsv, "_utc_now", lambda: kst(2026, 12, 19, 13, 45))
    source = write_source(tmp_path, [stored_post("本文です。")])
    lab = Lab({status_url(PID): same_page(PID)})
    code = sf.main(["verify-screen", "--urls-file", str(write_urls(tmp_path, [PID])), "--source-dir", str(source),
                    "--execute"], browser_factory=lab.factory)
    assert code == 1 and lab.browsers == []


def test_main_preview_does_not_call_browser_or_create_reports(tmp_path):
    source = write_source(tmp_path, [stored_post("本文です。")])

    def factory():
        raise AssertionError("미리보기에서 브라우저를 만들면 안 된다")
    code = sf.main(["verify-screen", "--urls-file", str(write_urls(tmp_path, [PID, PID2])), "--source-dir", str(source)],
                   browser_factory=factory)
    assert code == 0
    assert not (source / "reports").exists()


# ------------------------------------------------------------------ 18 ~ 20. 구조 보장 (로그인 정보에 닿지 않음)

BANNED_IMPORTS = ("tweet_scrapper_post", "tweet_scrapper_history", "gcs_", "tweet_source_fetch")


def _imports(node):
    names = []
    for child in ast.walk(node):
        if isinstance(child, ast.Import):
            names.extend(alias.name for alias in child.names)
        elif isinstance(child, ast.ImportFrom):
            names.append(child.module or "")
            names.extend(f"{child.module}.{alias.name}" for alias in child.names)
    return names


def test_screen_module_source_has_no_login_modules_or_cookie_words():
    with open(tsv.__file__, encoding="utf-8") as f:
        source = f.read()
    tree = ast.parse(source)
    names = _imports(tree)
    for banned in BANNED_IMPORTS:
        assert not [name for name in names if banned in name], banned
    assert "cookie" not in source.lower()
    assert "add_cookie" not in source and "login_with_cookies" not in source


def test_screen_module_top_level_imports_are_stdlib_and_selenium_only_inside_start():
    with open(tsv.__file__, encoding="utf-8") as f:
        tree = ast.parse(f.read())
    top_level = [node for node in tree.body if isinstance(node, (ast.Import, ast.ImportFrom))]
    for node in top_level:
        modules = [alias.name for alias in node.names] if isinstance(node, ast.Import) else [node.module]
        for module in modules:
            assert module.split(".")[0] in sys.stdlib_module_names, module
    # 표준 라이브러리가 아닌 import 는 NoLoginBrowser.start 안에만 있다
    outside = []
    for cls in [n for n in tree.body if isinstance(n, ast.ClassDef)] + [tree]:
        for func in ast.walk(cls):
            if isinstance(func, (ast.FunctionDef, ast.AsyncFunctionDef)):
                for name in _imports(func):
                    if name.split(".")[0] not in sys.stdlib_module_names:
                        outside.append((func.name, name.split(".")[0]))
    assert set(outside) == {("start", "selenium"), ("start", "webdriver_manager")}


class FakeDriverManager:
    def install(self):
        return "/fake/chromedriver"


@pytest.fixture
def fake_selenium(monkeypatch):
    """webdriver.Chrome·Service·ChromeDriverManager 를 가짜로 바꾼다 (실제 브라우저·드라이버 내려받기 없음)"""
    import selenium.webdriver as webdriver_module
    import selenium.webdriver.chrome.service as service_module
    import webdriver_manager.chrome as wdm_chrome

    state = {"drivers": [], "fail": False, "ready_after": 0, "current_url": None,
             "page_source": page(span("本文です。"))}

    class FakeDriver:
        def __init__(self, service=None, options=None):
            if state["fail"]:
                raise RuntimeError("cannot start chrome")
            self.service = service
            self.options = options
            self.calls = []
            self.polls = 0
            profile = [a for a in options.arguments if a.startswith("--user-data-dir=")]
            self.profile = profile[0].split("=", 1)[1] if profile else None
            self.profile_existed = bool(self.profile) and os.path.isdir(self.profile)
            self._url = None
            state["drivers"].append(self)

        def set_page_load_timeout(self, seconds):
            self.calls.append(("set_page_load_timeout", seconds))

        def get(self, url):
            self.calls.append("get")
            self._url = url

        @property
        def current_url(self):
            return state["current_url"] or self._url

        @property
        def page_source(self):
            return state["page_source"]

        def find_elements(self, by, value):
            self.calls.append("find_elements")
            assert by == "css selector" and "body [lang]" in value
            self.polls += 1
            return [object()] if self.polls > state["ready_after"] else []

        def quit(self):
            self.calls.append("quit")

        def __getattr__(self, name):      # add_cookie·delete_all_cookies 등 그 밖의 호출은 실패
            raise AssertionError(f"예상하지 않은 드라이버 호출: {name}")

    monkeypatch.setattr(webdriver_module, "Chrome", FakeDriver)
    monkeypatch.setattr(service_module, "Service", lambda path: ("service", path))
    monkeypatch.setattr(wdm_chrome, "ChromeDriverManager", FakeDriverManager)
    return state


def test_no_login_browser_uses_new_temp_profile_per_browser_and_removes_it(fake_selenium):
    sleeps = []
    first = tsv.NoLoginBrowser(lang="ko-KR", sleep=sleeps.append)
    second = tsv.NoLoginBrowser(sleep=sleeps.append)
    shot = first.open(status_url(PID))
    second.open(status_url(PID2))
    d1, d2 = fake_selenium["drivers"]
    assert d1.profile != d2.profile
    for driver in (d1, d2):
        assert driver.profile_existed
        assert os.path.basename(driver.profile).startswith(tsv.PROFILE_DIR_PREFIX)
        assert os.path.dirname(driver.profile) == tempfile.gettempdir()
        assert "--headless=new" in driver.options.arguments
        assert driver.service == ("service", "/fake/chromedriver")
    assert "--lang=ko-KR" in d1.options.arguments
    assert d1.options.experimental_options["prefs"] == {"intl.accept_languages": "ko-KR"}
    assert "--lang=en-US" in d2.options.arguments
    assert shot.current_url == status_url(PID) and "本文です。" in shot.page_source
    assert sleeps == [tsv.SCREEN_SETTLE_SECONDS, tsv.SCREEN_SETTLE_SECONDS]
    first.close()
    second.close()
    second.close()                                   # 두 번 불러도 됨
    assert not os.path.exists(d1.profile) and not os.path.exists(d2.profile)
    assert d1.calls == [("set_page_load_timeout", tsv.PAGE_LOAD_TIMEOUT_SECONDS), "get", "find_elements", "quit"]


def test_no_login_browser_waits_for_body_then_settles(fake_selenium):
    fake_selenium["ready_after"] = 3
    sleeps = []
    browser = tsv.NoLoginBrowser(sleep=sleeps.append)
    try:
        browser.open(status_url(PID))
    finally:
        browser.close()
    assert sleeps == [tsv.SCREEN_POLL_SECONDS] * 3 + [tsv.SCREEN_SETTLE_SECONDS]


def test_no_login_browser_gives_up_after_wait_seconds_without_settle(fake_selenium):
    fake_selenium["ready_after"] = 10 ** 6
    fake_selenium["page_source"] = page(None)
    sleeps = []
    browser = tsv.NoLoginBrowser(wait_seconds=5, sleep=sleeps.append)
    try:
        shot = browser.open(status_url(PID))
    finally:
        browser.close()
    assert sleeps == [tsv.SCREEN_POLL_SECONDS] * 5
    assert tsv.judge_screen(tsv.parse_screen_html(shot.page_source), shot.current_url, PID, USER) == tsv.STOP_NO_BODY


def test_no_login_browser_login_redirect_returns_without_settle(fake_selenium):
    fake_selenium["ready_after"] = 10 ** 6
    fake_selenium["current_url"] = LOGIN_URL
    sleeps = []
    browser = tsv.NoLoginBrowser(sleep=sleeps.append)
    try:
        shot = browser.open(status_url(PID))
    finally:
        browser.close()
    assert sleeps == [] and shot.current_url == LOGIN_URL


def test_no_login_browser_start_failure_still_removes_profile_on_close(fake_selenium):
    fake_selenium["fail"] = True
    browser = tsv.NoLoginBrowser(sleep=lambda s: None)
    with pytest.raises(RuntimeError):
        browser.open(status_url(PID))
    profile = browser.profile_dir
    assert profile and os.path.isdir(profile)
    browser.close()
    assert not os.path.exists(profile)


@pytest.mark.parametrize("lang", ["", "en_US", "en-US --x", None])
def test_no_login_browser_rejects_bad_lang(lang):
    with pytest.raises(ValueError):
        tsv.NoLoginBrowser(lang=lang)


def _run_python(code: str):
    out = subprocess.run([sys.executable, "-c", code], cwd=pjt_home_path, capture_output=True, text=True, timeout=120)
    assert out.returncode == 0, out.stderr[-2000:]
    return out.stdout


def test_importing_tweet_source_fetch_does_not_load_screen_module():
    stdout = _run_python("import sys\nimport src.services.tweet_source_fetch\n"
                         "print('TSV_LOADED', 'src.services.tweet_screen_verify' in sys.modules)")
    assert "TSV_LOADED False" in stdout


def test_by_url_and_by_profile_previews_do_not_load_screen_module(tmp_path):
    urls = write_urls(tmp_path, [PID])
    code = ("import sys\nfrom src.services import tweet_source_fetch as sf\n"
            f"assert sf.main(['by-url', '--urls-file', {str(urls)!r}, '--out-dir', {str(tmp_path / 'o1')!r}]) == 0\n"
            f"assert sf.main(['by-profile', '--user', 'sample_user', '--start-ymd', '20261201', '--end-ymd', '20261202', "
            f"'--out-dir', {str(tmp_path / 'o2')!r}]) == 0\n"
            "print('TSV_LOADED', 'src.services.tweet_screen_verify' in sys.modules)")
    assert "TSV_LOADED False" in _run_python(code)


def test_importing_screen_module_does_not_load_selenium():
    stdout = _run_python("import sys\nimport src.services.tweet_screen_verify\n"
                         "print('BROWSER_LOADED', any(m.split('.')[0] in ('selenium', 'webdriver_manager') "
                         "for m in sys.modules))")
    assert "BROWSER_LOADED False" in stdout


def test_option_copies_in_tweet_source_fetch_match_screen_module():
    assert sf.VERIFY_SCREEN_MAX_URLS == tsv.SCREEN_MAX_URLS
    assert sf.VERIFY_SCREEN_DELAY_RANGE == tsv.DEFAULT_SCREEN_DELAY_RANGE
    assert sf.VERIFY_SCREEN_DELAY_RANGE[0] == tsv.SCREEN_MIN_DELAY_SECONDS
    assert sf.VERIFY_SCREEN_LANG == tsv.DEFAULT_BROWSER_LANG
    args = sf.build_parser().parse_args(["verify-screen", "--urls-file", "u", "--source-dir", "s"])
    assert (args.delay_min, args.delay_max, args.lang, args.execute, args.save_html) == (20.0, 30.0, "en-US", False, False)


# ------------------------------------------------------------------ 독립 검증이 더한 테스트 (변이 검사에서 살아남은 틈, 인자 값 검사)
# 모두 가짜 브라우저·가짜 시계만 쓴다. 네트워크·실제 브라우저에 닿지 않는다.

def test_wait_is_kept_between_opened_screens_even_when_unopened_samples_are_between(tmp_path):
    # not_in_source·skipped_reply 는 화면을 열지 않으므로, 그 앞뒤로 열린 두 화면 사이에도 대기가 있어야 한다
    pids = [id_for(dt.datetime(2026, 12, 5, 9, 0, n, tzinfo=UTC)) for n in range(5)]
    lab = Lab({status_url(p): same_page(p) for p in pids})
    clock = Clock()
    samples = [sample(pids[0]), sample(pids[1], stored=False), sample(pids[2]), sample(pids[3], is_reply=True),
               sample(pids[4])]
    summary = run(samples, lab, tmp_path, clock=clock)
    assert results_of(summary) == ["same", "not_in_source", "same", "skipped_reply", "same"]
    assert clock.sleeps == [20.0, 20.0]
    assert len(lab.browsers) == 3


def test_custom_delay_range_is_used_and_every_wait_stays_inside_it(tmp_path):
    pids = [id_for(dt.datetime(2026, 12, 5, 9, 0, n, tzinfo=UTC)) for n in range(4)]
    lab = Lab({status_url(p): same_page(p) for p in pids})
    clock = Clock()
    summary = tsv.run_verify_screen([sample(p) for p in pids], str(tmp_path / "r"), lab.factory, execute=True,
                                    delay_range=(40.0, 50.0), now=clock.now, sleep=clock.sleep)   # 진짜 random.uniform
    assert summary.exit_code == 0
    assert len(clock.sleeps) == 3 and all(40.0 <= seconds <= 50.0 for seconds in clock.sleeps)


@pytest.mark.parametrize("hhmm", ["00:40", "07:40", "11:40", "13:40", "18:00", "19:40", "21:40"])
def test_batch_window_each_time_covers_5_minutes_before_to_20_minutes_after_and_not_one_minute_beyond(hhmm):
    hour, minute = (int(part) for part in hhmm.split(":"))
    batch = dt.datetime(2026, 12, 19, hour, minute, tzinfo=KST)
    for offset in (-5, 0, 10, 20):
        assert tsv.batch_window_at(batch + dt.timedelta(minutes=offset)) == hhmm, offset
    assert tsv.batch_window_at(batch + dt.timedelta(minutes=-5, seconds=-1)) is None
    assert tsv.batch_window_at(batch + dt.timedelta(minutes=20, seconds=1)) is None


def test_batch_window_at_matches_simple_minute_calculation_for_a_whole_day():
    times = [(int(t[:2]) * 60 + int(t[3:]), t) for t in tsv.DAILY_BATCH_TIMES_KST]
    assert [t for _, t in times] == ["00:40", "07:40", "11:40", "13:40", "18:00", "19:40", "21:40"]
    midnight = dt.datetime(2026, 12, 19, 0, 0, tzinfo=KST)
    for minute_of_day in range(1440):
        expected = next((t for start, t in times if start - 5 <= minute_of_day <= start + 20), None)
        assert tsv.batch_window_at(midnight + dt.timedelta(minutes=minute_of_day)) == expected, minute_of_day


def test_judge_order_login_wall_before_captcha_and_wrong_page_before_translated():
    both = tsv.ScreenRead(body_text="本文", canonical_url=status_url(PID), has_captcha=True)
    assert tsv.judge_screen(both, LOGIN_URL, PID, USER) == tsv.STOP_LOGIN_WALL
    other_and_translated = tsv.ScreenRead(body_text="本文", canonical_url=status_url(PID2), has_show_original=True)
    assert tsv.judge_screen(other_and_translated, status_url(PID), PID, USER) == tsv.STOP_WRONG_PAGE
    only_translated = tsv.ScreenRead(body_text="本文", canonical_url=status_url(PID), has_show_original=True)
    assert tsv.judge_screen(only_translated, status_url(PID), PID, USER) == tsv.STOP_TRANSLATED


def test_saved_text_keeps_leading_whitespace_and_only_trims_the_end():
    read = tsv.ScreenRead(body_text="\n\u3000先頭に空白と改行がある文\n\n  ")
    assert tsv.screen_saved_text(read) == "\n\u3000先頭に空白と改行がある文"


def test_photo_region_ends_at_quote_frame_by_article_alone_and_by_data_slot_alone():
    frame = quote_frame(text=None, key="QuoteKey003")
    article_only = frame.replace(' data-slot="embedded-tweet-frame"', "")
    slot_only = frame.replace("<article>", "<div>").replace("</article>", "</div>")
    assert "data-slot" not in article_only and "<article>" in article_only
    assert "data-slot" in slot_only and "<article>" not in slot_only
    for variant in (article_only, slot_only):
        read = tsv.parse_screen_html(page(span("本文です。"), media(photo_imgs("OwnKeyAAA02") + variant)))
        assert read.photo_keys == ["OwnKeyAAA02"]


def test_quit_exception_in_close_still_removes_profile_folder(fake_selenium):
    browser = tsv.NoLoginBrowser(sleep=lambda s: None)
    browser.open(status_url(PID))
    profile = browser.profile_dir
    assert os.path.isdir(profile)

    def failing_quit():
        raise RuntimeError("quit failed")
    fake_selenium["drivers"][0].quit = failing_quit
    with pytest.raises(RuntimeError, match="quit failed"):
        browser.close()
    assert not os.path.exists(profile)
    browser.close()                                   # 다시 불러도 오류 없음


def test_runner_closes_real_browser_object_and_removes_profile_after_normal_run(fake_selenium, tmp_path):
    # run_verify_screen -> _open_and_compare 가 NoLoginBrowser 를 close 해 임시 프로필까지 지운다 (가짜 selenium)
    fake_selenium["page_source"] = same_page(PID).page_source
    summary = tsv.run_verify_screen([sample(PID)], str(tmp_path / "r"), lambda: tsv.NoLoginBrowser(sleep=lambda s: None),
                                    execute=True, now=lambda: QUIET, sleep=lambda s: None)
    assert results_of(summary) == ["same"]
    profile = fake_selenium["drivers"][0].profile
    assert profile and not os.path.exists(profile)
    assert "quit" in fake_selenium["drivers"][0].calls


def _runs_of(text, size=5):
    return {text[i:i + size] for i in range(len(text) - size + 1)}


def _scan_for_body_runs(texts, *blobs):
    found = set()
    for text in texts:
        for run_text in _runs_of(text):
            if any(run_text in blob for blob in blobs):
                found.add(run_text)
    return found


SECRET_SCREEN = "量子計算機の新しい研究成果について詳しく解説する長めの文章です。続きの説明もここに入ります。"
SECRET_STORED = "量子計算機の新しい研究成果について詳しく解説する長めの文章です。続きの説明もここに入ります！"


@pytest.mark.parametrize("scenario", ["same", "text_different", "login_wall", "wrong_page", "translated"])
def test_report_and_log_never_contain_five_consecutive_body_characters(tmp_path, caplog, scenario):
    first = PID
    second = PID2
    stored_text = SECRET_SCREEN if scenario == "same" else SECRET_STORED
    translated = page(span(SECRET_SCREEN), pid=first).replace("</article>", "<button>Show original</button></article>", 1)
    pages = {
        "same": capture(status_url(first), page(span(SECRET_SCREEN), pid=first)),
        "text_different": capture(status_url(first), page(span(SECRET_SCREEN), pid=first)),
        "login_wall": capture(LOGIN_URL, page(span(SECRET_SCREEN), pid=first)),
        "wrong_page": capture(status_url(first), page(span(SECRET_SCREEN), pid=PID3)),
        "translated": capture(status_url(first), translated),
    }
    lab = Lab({status_url(first): pages[scenario], status_url(second): same_page(second, SECRET_STORED)})
    caplog.set_level("DEBUG")
    summary = run([sample(first, text=stored_text), sample(second, text=SECRET_STORED)], lab, tmp_path)
    report_text = open(summary.report_path, encoding="utf-8").read()
    assert _scan_for_body_runs([SECRET_SCREEN, SECRET_STORED], report_text, caplog.text, json.dumps(summary.report,
                                                                                                    ensure_ascii=False)) == set()
    item = summary.report["samples"][0]
    expected = {"same": "same", "text_different": "text_different"}.get(scenario, "stopped")
    assert item["result"] == expected
    for key in ("screen_char", "stored_char"):
        value = item.get(key)
        if value is not None:
            assert len(eval(value)) == 1          # repr 로 남긴 글자 한 개


def test_main_without_save_html_creates_no_screens_folder_and_leaves_stored_files_untouched(tmp_path, monkeypatch):
    monkeypatch.setattr(tsv, "_utc_now", lambda: QUIET)
    source = write_source(tmp_path, [stored_post("本文です。")])
    before = {str(p.relative_to(source)): p.read_bytes() for p in source.rglob("*") if p.is_file()}
    lab = Lab({status_url(PID): same_page(PID)})
    code = sf.main(["verify-screen", "--urls-file", str(write_urls(tmp_path, [PID])), "--source-dir", str(source),
                    "--execute"], browser_factory=lab.factory)
    assert code == 0
    assert not (source / "screens").exists()
    after = {str(p.relative_to(source)): p.read_bytes() for p in source.rglob("*") if p.is_file()}
    assert {k: v for k, v in after.items() if not k.startswith("reports")} == before
    assert [k for k in after if k.startswith("reports")] and all(k.endswith("_verify-screen.json") for k in after if k.startswith("reports"))


@pytest.mark.parametrize("extra", [["--delay-min", "nan"], ["--delay-max", "nan"], ["--delay-min", "inf", "--delay-max", "inf"],
                                   ["--delay-max", "inf"]])
def test_main_nan_or_inf_delay_is_argument_error_before_any_screen_is_opened(tmp_path, monkeypatch, extra):
    monkeypatch.setattr(tsv, "_utc_now", lambda: QUIET)
    source = write_source(tmp_path, [stored_post("本文です。", pid=PID), stored_post("本文です。", pid=PID2)])
    lab = Lab({status_url(PID): same_page(PID), status_url(PID2): same_page(PID2)})
    with pytest.raises(SystemExit) as exc:
        sf.main(["verify-screen", "--urls-file", str(write_urls(tmp_path, [PID, PID2])), "--source-dir", str(source),
                 "--execute", *extra], browser_factory=lab.factory)
    assert exc.value.code == 2
    assert lab.browsers == []


@pytest.mark.parametrize("delay_range", [(float("nan"), float("nan")), (20.0, float("nan")), (float("inf"), float("inf")),
                                          (20.0, float("inf"))])
def test_run_rejects_nan_or_inf_delay_before_opening_any_screen(tmp_path, delay_range):
    lab = Lab({status_url(PID): same_page(PID), status_url(PID2): same_page(PID2)})
    with pytest.raises(ValueError):
        tsv.run_verify_screen([sample(PID), sample(PID2)], str(tmp_path / "r"), lab.factory, execute=True,
                              delay_range=delay_range, now=lambda: QUIET)
    assert lab.browsers == []


def test_start_inside_batch_window_stops_before_any_sample_even_if_none_would_be_opened(tmp_path):
    # 시작할 때의 배치 시간대 확인: 열 화면이 없는 표본(답글·저장 본문 없음)만 있어도 시간대이면 멈춘다
    lab = Lab()
    summary = run([sample(PID, is_reply=True)], lab, tmp_path, clock=Clock(kst(2026, 12, 19, 19, 40)))
    assert summary.stop_reason == tsv.STOP_BATCH_WINDOW and summary.batch_window == "19:40"
    assert summary.exit_code == 1
    assert results_of(summary) == ["pending"] and lab.browsers == []


# ------------------------------------------------------------------ 독립 검증 지적 수정 (대기 값 검사, 방어 한 겹, 화면 저장 실패)
# 모두 가짜 브라우저·가짜 시계만 쓴다. 네트워크·실제 브라우저에 닿지 않는다.

@pytest.fixture
def no_real_sleep(monkeypatch):
    """sf.main 경로의 run_verify_screen 이 진짜 time.sleep 으로 자지 않게 한다 (검사가 깨져도 테스트가 몇 시간씩 멈추지 않도록)"""
    real_run = tsv.run_verify_screen

    def run_without_real_sleep(*args, **kwargs):
        kwargs.setdefault("sleep", lambda seconds: None)
        return real_run(*args, **kwargs)
    monkeypatch.setattr(tsv, "run_verify_screen", run_without_real_sleep)


BAD_DELAY_ARGS = [["--delay-min", "nan"], ["--delay-max", "nan"], ["--delay-min", "inf", "--delay-max", "inf"],
                  ["--delay-max", "inf"], ["--delay-max", "-inf"], ["--delay-min", "-inf"],
                  ["--delay-max", "1e400"],                                    # float() 가 inf 로 읽는 값
                  ["--delay-max", "3600.5"], ["--delay-min", "3601", "--delay-max", "3601"]]


@pytest.mark.parametrize("extra", BAD_DELAY_ARGS)
@pytest.mark.parametrize("execute", [False, True])
def test_main_bad_delay_values_are_argument_error_in_preview_and_execute_without_any_browser(tmp_path, monkeypatch,
                                                                                            no_real_sleep, extra, execute):
    monkeypatch.setattr(tsv, "_utc_now", lambda: QUIET)
    source = write_source(tmp_path, [stored_post("本文です。", pid=PID), stored_post("本文です。", pid=PID2)])
    lab = Lab({status_url(PID): same_page(PID), status_url(PID2): same_page(PID2)})
    argv = ["verify-screen", "--urls-file", str(write_urls(tmp_path, [PID, PID2])), "--source-dir", str(source), *extra]
    with pytest.raises(SystemExit) as exc:
        sf.main(argv + (["--execute"] if execute else []), browser_factory=lab.factory)
    assert exc.value.code == 2
    assert lab.browsers == []
    assert not (source / "reports").exists() and not (source / "screens").exists()


@pytest.mark.parametrize("extra", [[], ["--delay-max", "3600"], ["--delay-min", "3600", "--delay-max", "3600"],
                                   ["--delay-min", "20", "--delay-max", "20"]])
def test_main_preview_accepts_delay_values_at_the_limits(tmp_path, extra):
    source = write_source(tmp_path, [stored_post("本文です。")])
    code = sf.main(["verify-screen", "--urls-file", str(write_urls(tmp_path, [PID])), "--source-dir", str(source), *extra],
                   browser_factory=Lab().factory)
    assert code == 0


BAD_DELAY_RANGES = [(float("nan"), float("nan")), (20.0, float("nan")), (float("nan"), 30.0), (float("inf"), float("inf")),
                    (20.0, float("inf")), (float("-inf"), 30.0), (20.0, float("-inf")),
                    (20.0, 3600.5), (3601.0, 3601.0), (20.0, 10 ** 400), (10 ** 400, 10 ** 400),
                    (True, 30.0), (20.0, True), ("20", "30"), (20.0, "30"), (None, 30.0), (20.0, None), (b"20", b"30"),
                    (20.0,), (20.0, 25.0, 30.0), (), None, 25.0, "ab"]


def _bad_range_id(value):
    return repr(value)[:40]


@pytest.mark.parametrize("delay_range", BAD_DELAY_RANGES, ids=_bad_range_id)
def test_preview_and_run_reject_bad_delay_range_before_anything_happens(tmp_path, delay_range):
    lab = Lab({status_url(PID): same_page(PID)})
    samples = [sample(PID)]
    with pytest.raises(ValueError):
        tsv.preview_verify_screen(samples, now=lambda: QUIET, delay_range=delay_range)
    for execute in (False, True):
        with pytest.raises(ValueError):
            tsv.run_verify_screen(samples, str(tmp_path / "r"), lab.factory, execute=execute, delay_range=delay_range,
                                  now=lambda: QUIET, sleep=lambda s: None)
    assert lab.browsers == []
    assert not (tmp_path / "r").exists()


@pytest.mark.parametrize("delay_range", [(20.0, 20.0), (20, 30), (20.0, 3600.0), (3600.0, 3600.0), [25.0, 40.0]])
def test_preview_and_run_accept_delay_range_inside_the_limits(tmp_path, delay_range):
    assert tsv.preview_verify_screen([sample(PID)], now=lambda: QUIET, delay_range=delay_range).exit_code == 0
    assert tsv.run_verify_screen([sample(PID)], str(tmp_path / "r"), None, execute=False, delay_range=delay_range,
                                 now=lambda: QUIET).exit_code == 0
    tsv.validate_delay_range(delay_range)


def test_delay_max_limit_copy_in_tweet_source_fetch_matches_screen_module():
    assert tsv.SCREEN_MAX_DELAY_SECONDS == 3600.0
    assert sf.VERIFY_SCREEN_MAX_DELAY_SECONDS == tsv.SCREEN_MAX_DELAY_SECONDS


@pytest.mark.parametrize("bad", [5.0, 19.99, 0, -3.0, float("nan"), float("inf"), float("-inf"), 10 ** 400, "x", None, True, [30.0]],
                         ids=_bad_range_id)
def test_sleep_between_screens_is_raised_to_the_floor_when_uniform_returns_a_bad_value(tmp_path, bad):
    pids = [PID, PID2, PID3]
    lab = Lab({status_url(p): same_page(p) for p in pids})
    clock = Clock()
    summary = run([sample(p) for p in pids], lab, tmp_path, clock=clock, uniform=lambda low, high: bad)
    assert summary.exit_code == 0
    assert clock.sleeps == [20.0, 20.0]
    assert all(type(seconds) is float for seconds in clock.sleeps)


def test_sleep_between_screens_keeps_a_good_value_from_uniform(tmp_path):
    pids = [PID, PID2, PID3]
    lab = Lab({status_url(p): same_page(p) for p in pids})
    clock = Clock()
    values = iter([25.5, 20.0])
    run([sample(p) for p in pids], lab, tmp_path, clock=clock, uniform=lambda low, high: next(values))
    assert clock.sleeps == [25.5, 20.0]


LONE_SURROGATE_TEXT = "本文です。\ud800"


def _only_html_files(folder):
    return sorted(os.listdir(folder)) if os.path.isdir(folder) else []


def test_save_html_with_lone_surrogate_in_page_source_is_saved_escaped_and_comparison_continues(tmp_path):
    broken = capture(status_url(PID), page(span(LONE_SURROGATE_TEXT)))
    lab = Lab({status_url(PID): broken, status_url(PID2): same_page(PID2)})
    summary = run([sample(PID), sample(PID2)], lab, tmp_path, save_html_dir=str(tmp_path / "screens"))
    assert results_of(summary) == ["text_different", "same"]          # 대조됨 (pending 으로 남지 않음)
    assert summary.stop_reason is None and summary.exit_code == 1
    saved = tmp_path / "screens" / f"{PID}.html"
    assert summary.report["samples"][0]["saved_html"] == str(saved)
    content = saved.read_text(encoding="utf-8")
    assert content and "\\ud800" in content and "本文です。" in content   # 짝 없는 글자는 \ud800 표기로 남음
    assert _only_html_files(tmp_path / "screens") == sorted([f"{PID}.html", f"{PID2}.html"])
    assert all(os.path.getsize(tmp_path / "screens" / name) > 0 for name in os.listdir(tmp_path / "screens"))
    json.loads(open(summary.report_path, encoding="utf-8").read())    # 보고서도 정상으로 써짐


@pytest.mark.parametrize("scenario", ["html_path_is_a_folder", "save_dir_is_a_file"])
def test_save_html_failure_only_warns_and_comparison_continues_without_empty_files(tmp_path, caplog, scenario):
    screens = tmp_path / "screens"
    if scenario == "html_path_is_a_folder":
        (screens / f"{PID}.html").mkdir(parents=True)                # 이 자리에 파일을 놓을 수 없다
    else:
        screens.write_text("폴더가 아니라 파일", encoding="utf-8")
    secret = "ここは本文の中身なので保存してはいけない文章です"
    lab = Lab({status_url(PID): capture(status_url(PID), page(span(secret))), status_url(PID2): same_page(PID2)})
    summary = run([sample(PID, secret), sample(PID2)], lab, tmp_path, save_html_dir=str(screens))
    assert results_of(summary) == ["same", "same"] and summary.exit_code == 0
    assert summary.report["samples"][0]["saved_html"] is None
    assert "화면을 저장하지 못했습니다" in caplog.text
    assert secret[:8] not in caplog.text
    if scenario == "html_path_is_a_folder":
        assert sorted(os.listdir(screens)) == [f"{PID}.html", f"{PID2}.html"]    # 임시 파일이 남지 않음
        assert os.path.isdir(screens / f"{PID}.html")
        assert summary.report["samples"][1]["saved_html"] == str(screens / f"{PID2}.html")
    else:
        assert screens.read_text(encoding="utf-8") == "폴더가 아니라 파일"
        assert summary.report["samples"][1]["saved_html"] is None


def test_save_html_failure_keeps_the_previous_file_untouched(tmp_path, monkeypatch):
    screens = tmp_path / "screens"
    screens.mkdir()
    (screens / f"{PID}.html").write_text("이전에 저장한 화면", encoding="utf-8")
    real_replace = os.replace

    def failing_replace(src, dst, *args, **kwargs):
        if str(dst).endswith(f"{PID}.html"):
            raise OSError("disk full")
        return real_replace(src, dst, *args, **kwargs)
    monkeypatch.setattr(tsv.os, "replace", failing_replace)
    lab = Lab({status_url(PID): same_page(PID)})
    summary = run([sample(PID)], lab, tmp_path, save_html_dir=str(screens))
    assert results_of(summary) == ["same"] and summary.report["samples"][0]["saved_html"] is None
    assert (screens / f"{PID}.html").read_text(encoding="utf-8") == "이전에 저장한 화면"
    assert os.listdir(screens) == [f"{PID}.html"]
