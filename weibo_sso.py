"""微博扫码登录与 SSO 续期（TeamBreakerr fork）。

m.weibo.cn 的 SUB 只有 7 天有效期（从 SSOLoginState 起算），复制浏览器 Cookie
撑不过一周。扫码登录后把 passport/login.sina.com.cn 等多个域的完整 Cookie 保存
下来，之后用 login.sina.com.cn 的 SSO 长期凭据（ALC/tgc）走一遍跨域登录，
即可换出新的 m.weibo.cn SUB，7 天有效期重新计算。

流程（2026-12-14 实测）：
  passport.weibo.com/sso/signin → /sso/v2/qrcode/image → 轮询 /sso/v2/qrcode/check
  → 跟随 data.url；随后 login.sina.com.cn/sso/login.php?url=m.weibo.cn
  → passport.weibo.com / passport.sina.cn / passport.weibo.cn 的 crossdomain → m.weibo.cn

Cookie 值只写入权限 600 的 jar 文件，不写日志。
"""

import asyncio
import json
import os
import time
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import parse_qs, quote, urljoin, urlsplit

import httpx

PASSPORT = "https://passport.weibo.com"
M_WEIBO = "https://m.weibo.cn/"
UA = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) AppleWebKit/605.1.15 "
    "(KHTML, like Gecko) Version/18.0 Mobile/15E148 Safari/604.1"
)
# 跨域登录只会经过这些域；其他域名的跳转一律丢弃。
TRUSTED_HOSTS = ("weibo.cn", "weibo.com", "sina.com.cn", "sina.cn")
QR_ENTRY = "wapsso"
QR_SOURCE = "wapssowb"
QR_CHECK_VER = "20250520"

QR_WAITING = 50114001
QR_SCANNED = 50114002
QR_EXPIRED = (50114003, 50114004)
QR_SUCCESS = 20000000


class WeiboSSOError(Exception):
    pass


def _trusted(url: str) -> bool:
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    return parts.scheme == "https" and any(
        host == t or host.endswith("." + t) for t in TRUSTED_HOSTS
    )


@dataclass
class QRSession:
    client: httpx.AsyncClient
    qrid: str
    qr_content: str  # 二维码里编码的登录链接，用于本地生成二维码图片
    image_url: str  # 微博官方二维码图片地址（v2.qr.weibo.cn，偶尔连不上）
    headers: dict = field(default_factory=dict)
    last_status: int | None = None


class WeiboSSO:
    def __init__(self, jar_path: Path | str, timeout: float = 40):
        self.jar_path = Path(jar_path)
        self.timeout = timeout

    # ---------- jar ----------
    def has_session(self) -> bool:
        """是否保存过扫码登录得到的 SSO 长期凭据。"""
        try:
            data = json.loads(self.jar_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return False
        return any(
            c.get("name") in ("ALC", "tgc")
            and str(c.get("domain", "")).lstrip(".").endswith("sina.com.cn")
            for c in data
            if isinstance(c, dict)
        )

    def _load(self) -> httpx.Cookies:
        jar = httpx.Cookies()
        data = json.loads(self.jar_path.read_text(encoding="utf-8"))
        for c in data:
            jar.set(c["name"], c["value"], domain=c["domain"], path=c.get("path") or "/")
        return jar

    def _save(self, jar: httpx.Cookies):
        out = [
            {
                "name": c.name,
                "value": c.value,
                "domain": c.domain,
                "path": c.path,
                "expires": c.expires,
            }
            for c in jar.jar
        ]
        self.jar_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.jar_path.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(out, f)
        os.replace(tmp, self.jar_path)

    @staticmethod
    def cookie_header(jar: httpx.Cookies) -> str:
        """拼出 m.weibo.cn 请求使用的 Cookie 头（.weibo.cn 与 m.weibo.cn 域）。"""
        seen = {}
        for c in jar.jar:
            if c.domain.lstrip(".") in ("weibo.cn", "m.weibo.cn"):
                seen[c.name] = c.value
        return "; ".join(f"{k}={v}" for k, v in seen.items())

    @staticmethod
    def _get_cookie(jar: httpx.Cookies, name: str, domain_suffix: str) -> str:
        for c in jar.jar:
            if c.name == name and c.domain.lstrip(".").endswith(domain_suffix):
                return c.value
        return ""

    def _client(self, jar: httpx.Cookies | None = None) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            timeout=self.timeout,
            transport=httpx.AsyncHTTPTransport(retries=2),
            headers={"User-Agent": UA},
            cookies=jar,
            follow_redirects=False,
        )

    # ---------- HTTP helpers ----------
    async def _follow(self, cl: httpx.AsyncClient, url: str, limit: int = 12):
        """手动跟随跳转，只走可信域名。"""
        for _ in range(limit):
            resp = await cl.get(
                url, headers={"Referer": M_WEIBO, "Accept": "text/html,*/*"}
            )
            loc = resp.headers.get("location")
            if not (300 <= resp.status_code < 400 and loc):
                return resp
            nxt = urljoin(url, loc)
            if not _trusted(nxt):
                return resp
            url = nxt
        return None

    async def _check_login(self, cl: httpx.AsyncClient) -> tuple[bool | None, str]:
        resp = await cl.get(
            M_WEIBO + "api/config",
            headers={
                "Referer": M_WEIBO,
                "Accept": "application/json",
                "X-Requested-With": "XMLHttpRequest",
            },
        )
        data = (resp.json() or {}).get("data") or {}
        return data.get("login"), str(data.get("uid") or "")

    async def _sso_to_m_weibo(self, cl: httpx.AsyncClient):
        """用 login.sina.com.cn 的 SSO 凭据换取 .weibo.cn 的新登录。"""
        url = (
            "https://login.sina.com.cn/sso/login.php?url="
            f"{quote(M_WEIBO)}&_rand={time.time():.3f}&gateway=1&service=sinawap"
            "&entry=wapsso&useticket=1&returntype=META"
        )
        await self._follow(cl, url)

    # ---------- 续期 ----------
    async def renew(self, attempts: int = 3, retry_delay: float = 20) -> dict:
        """走一遍 SSO 换出新的 m.weibo.cn Cookie。

        成功返回 {"cookie", "uid", "login_state"}；凭据失效抛 WeiboSSOError；
        网络错误在重试用尽后抛原异常。
        """
        if not self.has_session():
            raise WeiboSSOError("没有保存的扫码登录凭据")
        last_error: Exception | None = None
        for i in range(attempts):
            jar = self._load()
            try:
                async with self._client(jar) as cl:
                    await self._sso_to_m_weibo(cl)
                    login, uid = await self._check_login(cl)
                    if login is True:
                        self._save(cl.cookies)
                        return {
                            "cookie": self.cookie_header(cl.cookies),
                            "uid": uid,
                            "login_state": self._get_cookie(
                                cl.cookies, "SSOLoginState", "weibo.cn"
                            ),
                        }
                    if login is False:
                        raise WeiboSSOError("SSO 凭据已失效，需要重新扫码登录")
                    last_error = WeiboSSOError("登录状态未知")
            except WeiboSSOError:
                raise
            except (httpx.HTTPError, ValueError) as e:
                last_error = e
            if i + 1 < attempts:
                await asyncio.sleep(retry_delay)
        raise last_error or WeiboSSOError("续期失败")

    # ---------- 扫码登录 ----------
    async def start_qr(self) -> QRSession:
        cl = self._client()
        try:
            await cl.get(
                f"{PASSPORT}/sso/signin",
                params={"entry": QR_ENTRY, "source": QR_SOURCE, "url": M_WEIBO},
            )
            csrf = cl.cookies.get("X-CSRF-TOKEN")
            if not csrf:
                raise WeiboSSOError("未获取到 passport X-CSRF-TOKEN")
            headers = {
                "x-csrf-token": csrf,
                "Referer": f"{PASSPORT}/sso/signin?entry={QR_ENTRY}&source={QR_SOURCE}"
                f"&url={quote(M_WEIBO)}",
                "Accept": "application/json",
            }
            resp = await cl.get(
                f"{PASSPORT}/sso/v2/qrcode/image",
                params={"entry": QR_ENTRY, "size": "180"},
                headers=headers,
            )
            data = resp.json()
            if data.get("retcode") != QR_SUCCESS:
                raise WeiboSSOError(
                    f"生成二维码失败: {data.get('retcode')} {data.get('msg')}"
                )
            qrid = data["data"]["qrid"]
            image_url = data["data"]["image"]
            content = parse_qs(urlsplit(image_url).query).get("data", [""])[0]
            if not content:
                raise WeiboSSOError("二维码地址里没有登录链接")
            return QRSession(cl, qrid, content, image_url, headers)
        except Exception:
            await cl.aclose()
            raise

    async def poll_qr(self, qr: QRSession) -> tuple[int | None, dict]:
        resp = await qr.client.get(
            f"{PASSPORT}/sso/v2/qrcode/check",
            params={
                "entry": QR_ENTRY,
                "source": QR_SOURCE,
                "url": M_WEIBO,
                "qrid": qr.qrid,
                "rid": "",
                "ver": QR_CHECK_VER,
            },
            headers=qr.headers,
        )
        data = resp.json()
        qr.last_status = data.get("retcode")
        return qr.last_status, data.get("data") or {}

    async def wait_qr(
        self, qr: QRSession, timeout: float = 180, interval: float = 3, on_scanned=None
    ) -> dict:
        """轮询直到扫码确认，完成跨域登录并保存 jar。返回同 renew()。"""
        try:
            deadline = time.monotonic() + timeout
            scanned_notified = False
            data: dict = {}
            while True:
                if time.monotonic() > deadline:
                    raise WeiboSSOError("二维码已过期（等待超时）")
                await asyncio.sleep(interval)
                try:
                    status, data = await self.poll_qr(qr)
                except (httpx.HTTPError, ValueError):
                    continue
                if status == QR_SUCCESS:
                    break
                if status in QR_EXPIRED:
                    raise WeiboSSOError("二维码已过期")
                if status == QR_SCANNED and not scanned_notified and on_scanned:
                    scanned_notified = True
                    await on_scanned()
            cl = qr.client
            if data.get("url"):
                await self._follow(cl, urljoin(PASSPORT, data["url"]))
            login, uid = await self._check_login(cl)
            if login is not True:
                await self._sso_to_m_weibo(cl)
                login, uid = await self._check_login(cl)
            if login is not True:
                raise WeiboSSOError("扫码成功，但没能登录 m.weibo.cn")
            self._save(cl.cookies)
            return {
                "cookie": self.cookie_header(cl.cookies),
                "uid": uid,
                "login_state": self._get_cookie(cl.cookies, "SSOLoginState", "weibo.cn"),
            }
        finally:
            await qr.client.aclose()
