"""weibo_sso 自检：离线逻辑 + 实际生成一次二维码（不扫码、不续期，不会改动 Cookie）。

docker cp tests/check_sso.py astrbot:/tmp/check_sso.py && \
docker exec -w /tmp -e PYTHONPATH=/AstrBot/data/plugins astrbot python /tmp/check_sso.py
"""
import asyncio
import json
import tempfile
from pathlib import Path

import httpx

from astrbot_plugin_weibo_monitor.weibo_sso import WeiboSSO, _trusted

results = []


def check(name, cond):
    results.append(cond)
    print(("PASS" if cond else "FAIL"), name)


async def main():
    check("trusted passport.sina.cn", _trusted("https://passport.sina.cn/sso/crossdomain"))
    check("trusted m.weibo.cn", _trusted("https://m.weibo.cn/"))
    check("reject http", not _trusted("http://m.weibo.cn/"))
    check("reject lookalike", not _trusted("https://evilweibo.cn/"))
    check("reject other", not _trusted("https://example.com/"))

    with tempfile.TemporaryDirectory() as d:
        sso = WeiboSSO(Path(d) / "jar.json")
        check("no jar → no session", not sso.has_session())
        jar = httpx.Cookies()
        jar.set("SUB", "a", domain=".weibo.cn")
        jar.set("SUB", "b", domain=".weibo.com")
        jar.set("MLOGIN", "1", domain=".weibo.cn")
        jar.set("XSRF-TOKEN", "x", domain=".m.weibo.cn")
        sso._save(jar)
        check("jar without ALC → no session", not sso.has_session())
        jar.set("ALC", "c", domain=".login.sina.com.cn")
        sso._save(jar)
        check("jar with ALC → session", sso.has_session())
        check("jar mode 600", (sso.jar_path.stat().st_mode & 0o777) == 0o600)
        header = WeiboSSO.cookie_header(sso._load())
        check("header only weibo.cn domains", header == "SUB=a; MLOGIN=1; XSRF-TOKEN=x")

        qr = await sso.start_qr()
        try:
            check("qr content is passport link", qr.qr_content.startswith("https://passport.weibo.cn/"))
            status, _ = await sso.poll_qr(qr)
            check(f"qr poll waiting ({status})", status in (50114001, 50114008))
        finally:
            await qr.client.aclose()

    print(f"{sum(results)}/{len(results)} passed")


asyncio.run(main())
