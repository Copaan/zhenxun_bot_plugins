"""固定站点的只读访问和授权请求。冷却时间与内容进度分开保存。"""

import asyncio
from collections import defaultdict
from email.utils import parsedate_to_datetime
import json
import re
import time
from typing import Literal, overload
from urllib.parse import urlsplit

import aiohttp

from zhenxun.services.network_proxy import ProxyPolicyError, proxy_runtime

from .channels import Unavailable, require
from .config import MODULE
from .model import BiliCursor
from .subscriptions import enabled_profile

API = "https://api.bilibili.com"
APP = "https://app.bilibili.com"
LIVE = "https://api.live.bilibili.com"
PASSPORT = "https://passport.bilibili.com"
SITE = "https://www.bilibili.com"
SHORT = "https://b23.tv"
MAX_BYTES = 3 * 1024 * 1024
COOKIES = ("SESSDATA", "DedeUserID", "bili_jct", "buvid3", "buvid4")
_locks = defaultdict(asyncio.Lock)
_next = {}


def retry_after(value: str) -> int:
    try:
        if value.isdecimal():
            return min(int(value), 2**31 - 1)
        return max(0, int(parsedate_to_datetime(value).timestamp() - time.time()))
    except (TypeError, ValueError, OverflowError):
        return 0


def check_code(code, retry=0, *, http=False):
    if code in (412, 429, 403, -352, -412, -509, -403):
        raise Unavailable("denied", max(1800, retry))
    if code in (401, -101, -111, -4001):
        raise Unavailable("login")
    if code not in ((200,) if http else (0,)):
        raise Unavailable("upstream", retry)


async def guarded(group, operation):
    """按访问域串行检查冷却，不因重启或手工检查跳过服务端拒绝。"""
    async with _locks[group]:
        channel = f"pause_{group}"
        row = await BiliCursor.get_or_none(source_id=0, channel=channel)
        if row and row.due > time.time():
            raise Unavailable("paused", row.due - int(time.time()))
        delay = _next.get(group, 0) - time.monotonic()
        if delay > 0:
            await asyncio.sleep(delay)
        if not await enabled_profile():
            raise Unavailable("disabled")
        _next[group] = time.monotonic() + 0.8
        try:
            async with proxy_runtime.request_scope(owner=MODULE):
                return await asyncio.wait_for(operation(), 18)
        except Unavailable as error:
            if error.wait:
                await BiliCursor.update_or_create(
                    source_id=0,
                    channel=channel,
                    defaults={
                        "due": int(time.time()) + error.wait,
                        "state": error.reason,
                    },
                )
            raise
        except ProxyPolicyError:
            raise Unavailable("proxy") from None
        except (asyncio.TimeoutError, aiohttp.ClientError, OSError):
            raise Unavailable("network") from None


async def expand_short(code: str) -> str:
    """只向 b23.tv 请求一次跳转位置，不附带登录信息，也不访问返回的地址。"""
    require(re.fullmatch("[A-Za-z0-9_-]{1,64}", code), "bad_id")

    async def read():
        async with (
            aiohttp.ClientSession(
                cookie_jar=aiohttp.DummyCookieJar(),
                timeout=aiohttp.ClientTimeout(total=8),
            ) as session,
            session.get(f"{SHORT}/{code}", allow_redirects=False) as response,
        ):
            if response.status not in (301, 302, 303, 307, 308):
                check_code(
                    response.status,
                    retry_after(response.headers.get("Retry-After", "")),
                    http=True,
                )
                raise Unavailable("unverified")
            location = response.headers.get("Location", "")
            require(0 < len(location) <= 4096, "unverified")
            return location

    return await guarded("short", read)


@overload
async def request(
    url: str, *, cookies: dict, html: Literal[True], valid=None
) -> tuple[str, dict]: ...


@overload
async def request(
    url: str,
    *,
    params=None,
    cookies=None,
    post=False,
    form=None,
    accepted=(),
    valid=None,
) -> tuple[dict, dict]: ...


async def request(
    url: str,
    *,
    params=None,
    cookies=None,
    post=False,
    form=None,
    accepted=(),
    html=False,
    valid=None,
) -> tuple[dict | str, dict]:
    """凭据仅发给预定站点，不跟随重定向，不与其他会话共享 Cookie。"""
    parsed = urlsplit(url)
    groups = {API: "api", APP: "app", LIVE: "live", PASSPORT: "login", SITE: "login"}
    origin = f"{parsed.scheme}://{parsed.netloc}"
    require(origin in groups and not parsed.query and not parsed.fragment)
    if origin == APP:
        require(not (cookies or post or form or html), "credential")
    headers = {
        "User-Agent": "Mozilla/5.0 (compatible; ZhenxunSubscription/2.0)",
        "Referer": "https://space.bilibili.com/" if origin == API else SITE + "/",
        "Accept-Encoding": "identity",
    }

    async def read():
        # 同域请求可能已经排队数秒；实际发出前再核实授权没有被清除或替换。
        if valid is not None and not valid():
            raise Unavailable("account_changed")
        async with (
            aiohttp.ClientSession(
                cookie_jar=aiohttp.DummyCookieJar(),
                headers=headers,
                trust_env=False,
                timeout=aiohttp.ClientTimeout(total=15, connect=6),
            ) as session,
            session.request(
                "POST" if post else "GET",
                url,
                params=params,
                data=form,
                allow_redirects=False,
                cookies=cookies or {},
            ) as response,
        ):
            wait = retry_after(response.headers.get("Retry-After", ""))
            check_code(response.status, wait, http=True)
            updated = {k: v.value for k, v in response.cookies.items() if k in COOKIES}
            body = bytearray()
            async for part in response.content.iter_chunked(65536):
                require(len(body) + len(part) <= MAX_BYTES, "too_large")
                body.extend(part)
            if html:
                return body.decode("utf-8", "replace"), updated
            try:
                doc = json.loads(body)
            except (ValueError, RecursionError, UnicodeError):
                raise Unavailable("schema") from None
            require(isinstance(doc, dict) and type(doc.get("code")) is int)
            if doc["code"] not in accepted:
                check_code(doc["code"], wait)
            return doc, updated

    return await guarded(groups[origin], read)


async def lookup(
    path: str,
    params: dict | list[tuple[str, str]],
    *,
    cookies=None,
    live=False,
    valid=None,
) -> dict:
    doc, _ = await request(
        (LIVE if live else API) + path, params=params, cookies=cookies, valid=valid
    )
    result = doc.get("data", doc.get("result"))
    if live and result == []:
        return {}
    if not isinstance(result, dict):
        raise Unavailable("schema")
    return result
