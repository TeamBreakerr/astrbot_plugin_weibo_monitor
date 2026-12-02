"""Retweet feature check. Run inside the astrbot container (uses the live config/cookie):

docker cp tests/check_retweet.py astrbot:/tmp/check_retweet.py
docker exec -w /tmp -e PYTHONPATH=/AstrBot:/AstrBot/data/plugins astrbot python /tmp/check_retweet.py
"""
import asyncio
import json

import httpx

from astrbot_plugin_weibo_monitor.main import WeiboMonitor, DEFAULT_MESSAGE_TEMPLATE

CONF = "/AstrBot/data/config/astrbot_plugin_weibo_monitor_config.json"


def make(show_retweet=True):
    m = WeiboMonitor.__new__(WeiboMonitor)
    cfg = json.loads(open(CONF, encoding="utf-8-sig").read())
    cfg["content_settings"]["show_retweet_content"] = show_retweet
    m.config = cfg
    m.client = httpx.AsyncClient(timeout=40, transport=httpx.AsyncHTTPTransport(retries=3))
    m._request_semaphore = asyncio.Semaphore(1)  # 1 = would deadlock on re-entry
    return m


def synthetic(rt):
    return {"id": 2, "bid": "B", "text": "转发理由", "retweeted_status": rt}


async def main():
    fails = 0

    def check(name, cond):
        nonlocal fails
        print(("PASS " if cond else "FAIL ") + name)
        fails += 0 if cond else 1

    # --- synthetic cases -------------------------------------------------
    m = make()
    posts = await m._collect_new_posts(
        "1",
        [synthetic({"bid": "O", "text": "原文<br/>第二行", "user": {"id": 9, "screen_name": "原作者"},
                    "pics": [{"large": {"url": "https://wx1.sinaimg.cn/large/a.jpg"}}]})],
        0, True, "转发者")
    p = posts[0]
    txt = m._format_post_text(p, DEFAULT_MESSAGE_TEMPLATE)
    print(txt)
    check("retweet block present", "↪ 转发 @原作者：原文\n第二行" in txt)
    check("own text kept", "转发理由" in txt)
    check("retweet pics merged", p["image_urls"] == ["https://wx1.sinaimg.cn/large/a.jpg"])
    check("retweet link", p["retweet"]["link"] == "https://weibo.com/9/O")
    check("image_urls popped from retweet dict", "image_urls" not in p["retweet"])

    posts = await m._collect_new_posts(
        "1", [synthetic({"text": "抱歉，此微博已被作者删除。", "user": None})], 0, True, "转发者")
    txt = m._format_post_text(posts[0], DEFAULT_MESSAGE_TEMPLATE)
    check("deleted original handled", "↪ 转发：抱歉，此微博已被作者删除。" in txt)

    posts = await make(False)._collect_new_posts(
        "1", [synthetic({"text": "原文", "user": {"screen_name": "x"}})], 0, True, "转发者")
    check("switch off -> no retweet", "retweet" not in posts[0]
          and "↪" not in m._format_post_text(posts[0], DEFAULT_MESSAGE_TEMPLATE))

    orig = {"id": 3, "bid": "C", "text": "原创", "pics": []}
    posts = await m._collect_new_posts("1", [orig], 0, True, "a")
    check("original post unchanged", m._format_post_text(posts[0], "{weibo}") == "原创")

    # legacy pending delivery without 'retweet' key still formats
    check("legacy post dict formats", m._format_post_text(
        {"text": "x", "link": "l", "username": "u"}, "{weibo}") == "x")

    # --- live: Nana7mi repost RtZbfxPEa (repost of her own 4-pic post) ---
    post = await asyncio.wait_for(m._fetch_single_weibo("RtZbfxPEa"), 120)
    if post is None:
        print("SKIP live fetch (network)")
    else:
        print(m._format_post_text(post, DEFAULT_MESSAGE_TEMPLATE))
        print("images:", len(post["image_urls"]))
        check("live retweet block", "↪ 转发 @七海Nana7mi：哦对的对的" in m._format_post_text(post, "{weibo}"))
        check("live 4 retweet images", len(post["image_urls"]) == 4)
    print("FAILURES:", fails)


asyncio.run(main())
