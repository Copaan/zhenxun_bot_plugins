"""固定站点的只读访问和授权请求。冷却时间与内容进度分开保存。"""

import asyncio
from collections import defaultdict, deque
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
from hashlib import md5
import json
from math import ceil
from pathlib import Path
import random
import re
import time
from typing import Literal, overload
from urllib.parse import urlencode, urlsplit

import aiohttp

from zhenxun.services.log import logger
from zhenxun.services.network_proxy import ProxyPolicyError, proxy_runtime

from .channels import Unavailable, require
from .config import DATA_DIR, MODULE
from .model import BiliCursor
from .subscriptions import enabled_profile

API = "https://api.bilibili.com"
APP = "https://app.bilibili.com"
LIVE = "https://api.live.bilibili.com"
PASSPORT = "https://passport.bilibili.com"
SITE = "https://www.bilibili.com"
SHORT = "https://b23.tv"
MAX_BYTES = 3 * 1024 * 1024
LOCAL_DELAYS = (300, 900, 1800)
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)
# 登录与核验仅保留内存态平台等待，不写入采集域的持久化本地退避。
_AUTH_SCOPES = ("login", "tv", "verify")
_DOMAINS = {"verify": "api", "tv": "login"}
_BUDGETS = {"api": (10, 220), "app": (15, 360)}
_SLOW_START_SECONDS = 300
_BUVID_TTL = 7 * 86400
COOKIES = ("SESSDATA", "DedeUserID", "bili_jct", "buvid3", "buvid4")
_locks = defaultdict(asyncio.Lock)
_next: dict[str, float] = {}
_history: dict[str, deque[float]] = defaultdict(deque)
_slow_until: dict[str, float] = {}
_slow_ok: dict[str, int] = defaultdict(int)
_auth_waits: dict[str, tuple[float, str]] = {}
_buvid: dict[str, str] = {}
_buvid_until = 0.0
_buvid_fetched_at = 0.0
_buvid_lock = asyncio.Lock()
_session: aiohttp.ClientSession | None = None
_session_key: tuple = ()
_session_lock = asyncio.Lock()
_MIXIN_KEY_ENC_TAB = (
    46,
    47,
    18,
    2,
    53,
    8,
    23,
    32,
    15,
    50,
    10,
    31,
    58,
    3,
    45,
    35,
    27,
    43,
    5,
    49,
    33,
    9,
    42,
    19,
    29,
    28,
    14,
    39,
    12,
    38,
    41,
    13,
    37,
    48,
    7,
    16,
    24,
    55,
    40,
    61,
    26,
    17,
    0,
    1,
    60,
    51,
    30,
    4,
    22,
    25,
    54,
    21,
    56,
    59,
    6,
    63,
    57,
    62,
    11,
    36,
    20,
    34,
    44,
    52,
)
_wbi_key = ""
_wbi_until = 0.0
_wbi_lock = asyncio.Lock()
_SOURCES = {
    "/x/polymer/web-dynamic/v1/feed/all": "关注流",
    "/x/polymer/web-dynamic/v1/feed/space": "Web 空间",
    "/x/polymer/web-dynamic/v1/detail": "动态详情",
    "/x/space/wbi/arc/search": "Web 投稿",
    "/x/web-interface/nav": "Web 账号核验",
    "/x/web-interface/card": "用户资料",
    "/x/web-interface/search/type": "番剧搜索",
    "/x/web-interface/view": "视频详情",
    "/pgc/view/web/season": "Web 番剧",
    "/pgc/view/v2/app/season": "App 番剧",
    "/pgc/review/user": "番剧资料",
    "/pgc/web/timeline": "番剧日历",
    "/x/v2/space/archive/cursor": "App 投稿",
    "/x/v2/space": "App 资料",
    "/x/v2/view": "App 稿件详情",
    "/room/v1/Room/get_status_info_by_uids": "直播批查",
    "/room/v1/Room/get_info": "直播间资料",
    "/x/passport-login/web/qrcode/generate": "Web 申请二维码",
    "/x/passport-login/web/qrcode/poll": "Web 扫码查询",
    "/x/passport-tv-login/qrcode/auth_code": "App 申请二维码",
    "/x/passport-tv-login/qrcode/poll": "App 扫码查询",
}


def retry_after(value: str) -> int:
    try:
        seconds = (
            int(value)
            if value.isdecimal()
            else ceil(parsedate_to_datetime(value).timestamp() - time.time())
        )
        return max(0, min(seconds, 2**31 - 1))
    except (TypeError, ValueError, OverflowError, OSError):
        return 0


def check_code(code, retry=0, *, http=False, scan=False):
    if code == (200 if http else 0):
        return
    if code in (412, 429, 403, -352, -412, -509, -403):
        reason = "denied"
    elif code in (401, -101, -111, -4001):
        reason = "login"
    elif scan and code > 0 and not retry:
        # 扫码中间态交给会话处理，拒绝、负错误码和冷却仍在域锁内生效。
        return
    else:
        reason = "upstream"
    raise Unavailable(
        reason, retry, status=code if http else 200, code=None if http else code
    )


def _qr_code(value) -> int:
    """只允许扫码接口返回规范十进制状态码，不做布尔值或浮点数转换。"""
    if type(value) is int and abs(value) < 10**9:
        return value
    if isinstance(value, str) and re.fullmatch(r"0|-?[1-9][0-9]{0,8}", value):
        return int(value)
    raise Unavailable("schema", status=200)


def _login_trace(valid) -> aiohttp.TraceConfig:
    """登录请求由会话统一退避，阻止 HTTP 客户端在断连时立即重发 GET。"""
    trace = aiohttp.TraceConfig()

    async def sending(_session, ctx, params):
        if params.method == "CONNECT":
            return
        require(not getattr(ctx, "sent", False), "network")
        require(valid is None or valid(), "account_changed")
        ctx.sent = True

    trace.on_request_headers_sent.append(sending)
    return trace


@dataclass(frozen=True)
class Cooldown:
    """本轮等待时间与可展示的限制原因。"""

    wait: int
    label: str
    detail: str


def _headers(origin: str) -> dict[str, str]:
    """按目标域组装常规浏览器请求头。"""
    base = {
        "User-Agent": USER_AGENT,
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "zh-CN,zh;q=0.9",
        "Referer": "https://space.bilibili.com/" if origin == API else SITE + "/",
    }
    if origin == API:
        base.update(
            {
                "Origin": "https://space.bilibili.com",
                "Sec-Fetch-Site": "same-site",
                "Sec-Fetch-Mode": "cors",
                "Sec-Fetch-Dest": "empty",
            }
        )
    return base


async def _get_session() -> aiohttp.ClientSession:
    """复用标准连接池以保持长连接，代理策略或事件循环变化时自动重建。"""
    global _session, _session_key
    policy = proxy_runtime.policy_snapshot()
    key = (
        id(asyncio.get_running_loop()),
        policy.mode,
        policy.proxy,
        policy.bypass,
    )
    if _session is not None and not _session.closed and _session_key == key:
        return _session
    async with _session_lock:
        if _session is not None and not _session.closed and _session_key == key:
            return _session
        old = _session
        _session = aiohttp.ClientSession(
            cookie_jar=aiohttp.DummyCookieJar(),
            trust_env=False,
            connector=aiohttp.TCPConnector(limit=8, ttl_dns_cache=300),
            timeout=aiohttp.ClientTimeout(total=15, connect=6),
        )
        _session_key = key
        if old is not None and not old.closed:
            await old.close()
        return _session


async def close_session():
    """关闭复用的 HTTP 会话连接池。"""
    global _session, _session_key
    async with _session_lock:
        old = _session
        _session = None
        _session_key = ()
        if old is not None and not old.closed:
            await old.close()


def _load_disk_buvid() -> dict[str, str]:
    path = DATA_DIR / "buvid.json"
    try:
        if not path.is_file():
            return {}
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return {}
        updated = data.get("updated", 0)
        if not isinstance(updated, int | float) or time.time() - updated > _BUVID_TTL:
            return {}
        found = {}
        for key in ("buvid3", "buvid4"):
            val = data.get(key)
            if (
                isinstance(val, str)
                and 0 < len(val) <= 256
                and val.isascii()
                and val.isprintable()
            ):
                found[key] = val
        return found
    except Exception:
        return {}


def _save_disk_buvid(values: dict[str, str]):
    try:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        path = DATA_DIR / "buvid.json"
        payload = json.dumps({**values, "updated": int(time.time())})
        path.write_text(payload, encoding="utf-8")
    except Exception:
        pass


async def _ensure_buvid() -> dict[str, str]:
    """按需加载并持久化公开设备指纹 Cookie，重启后保持稳定，失败时静默降级。"""
    global _buvid, _buvid_until, _buvid_fetched_at
    now = time.monotonic()
    if now < _buvid_until:
        return _buvid
    async with _buvid_lock:
        now = time.monotonic()
        if now < _buvid_until:
            return _buvid
        if not _buvid and (cached := _load_disk_buvid()):
            _buvid = cached
            _buvid_until = now + 86400
            _buvid_fetched_at = now
            return _buvid
        try:
            async with proxy_runtime.request_scope(owner=MODULE):
                session = await _get_session()
                async with session.get(
                    API + "/x/frontend/finger/spi",
                    headers=_headers(SITE),
                    allow_redirects=False,
                    timeout=aiohttp.ClientTimeout(total=8, connect=4),
                ) as response:
                    if response.status == 200:
                        doc = await response.json(content_type=None)
                        data = doc.get("data") if isinstance(doc, dict) else None
                        if isinstance(data, dict):
                            found = {}
                            for key, field in (("buvid3", "b_3"), ("buvid4", "b_4")):
                                val = data.get(field)
                                if (
                                    isinstance(val, str)
                                    and 0 < len(val) <= 256
                                    and val.isascii()
                                    and val.isprintable()
                                ):
                                    found[key] = val
                            if found:
                                _buvid = found
                                _buvid_until = time.monotonic() + 86400
                                _buvid_fetched_at = time.monotonic()
                                _save_disk_buvid(found)
                                return _buvid
        except Exception:
            pass
        _buvid_until = time.monotonic() + 300
        return _buvid


def _invalidate_wbi():
    """遇到 -352 风控时主动失效 WBI 密钥缓存，必要时一并刷新设备指纹。"""
    global _wbi_until, _buvid_until
    _wbi_until = 0.0
    if time.monotonic() - _buvid_fetched_at > 600:
        _buvid_until = 0.0


def budget_available(scope: str) -> bool:
    """检查采集域的每分钟和每小时软预算，超限时自然延后而不报错。"""
    limits = _BUDGETS.get(scope)
    if not limits:
        return True
    per_min, per_hour = limits
    now = time.monotonic()
    bucket = _history[scope]
    while bucket and now - bucket[0] > 3600:
        bucket.popleft()
    if len(bucket) >= per_hour:
        return False
    recent = sum(1 for ts in reversed(bucket) if now - ts <= 60)
    return recent < per_min


def _record_hit(scope: str):
    if scope not in _BUDGETS:
        return
    now = time.monotonic()
    bucket = _history[scope]
    while bucket and now - bucket[0] > 3600:
        bucket.popleft()
    bucket.append(now)


def slow_start(scope: str) -> bool:
    """检查采集域是否处于冷却恢复后的慢启动观察期。"""
    until = _slow_until.get(scope, 0.0)
    if until and time.monotonic() >= until:
        _slow_until.pop(scope, None)
        _slow_ok.pop(scope, None)
        return False
    return bool(until)


def _pace(scope: str, group: str) -> float:
    """采集请求使用随机间隔避免固定节拍，登录交互保持低延迟。"""
    if scope in _AUTH_SCOPES:
        return random.uniform(0.6, 1.0)
    if group == "api":
        return random.uniform(1.8, 3.8)
    if group in ("app", "live"):
        return random.uniform(1.0, 2.2)
    return random.uniform(0.8, 1.5)


async def buvid_cookies() -> dict[str, str]:
    """返回当前缓存的公开设备指纹 Cookie。"""
    return dict(await _ensure_buvid())


async def _ensure_wbi_key(*, cookies=None) -> str:
    """获取并缓存 Web WBI 签名密钥，失败时静默降级。"""
    global _wbi_key, _wbi_until
    now = time.monotonic()
    if now < _wbi_until and _wbi_key:
        return _wbi_key
    if now < _wbi_until:
        return ""
    async with _wbi_lock:
        now = time.monotonic()
        if now < _wbi_until:
            return _wbi_key
        sent = dict(cookies) if cookies else {}
        if "buvid3" not in sent:
            for k, v in (await _ensure_buvid()).items():
                sent.setdefault(k, v)
        try:
            async with proxy_runtime.request_scope(owner=MODULE):
                session = await _get_session()
                async with session.get(
                    API + "/x/web-interface/nav",
                    headers=_headers(SITE),
                    cookies=sent,
                    allow_redirects=False,
                    timeout=aiohttp.ClientTimeout(total=8, connect=4),
                ) as response:
                    if response.status == 200:
                        doc = await response.json(content_type=None)
                        wbi = (
                            ((doc.get("data") or {}).get("wbi_img"))
                            if isinstance(doc, dict)
                            else None
                        )
                        if isinstance(wbi, dict):
                            img = wbi.get("img_url")
                            sub = wbi.get("sub_url")
                            if isinstance(img, str) and isinstance(sub, str):
                                raw = (
                                    Path(urlsplit(img).path).stem
                                    + Path(urlsplit(sub).path).stem
                                )
                                if len(raw) >= 64:
                                    _wbi_key = "".join(
                                        raw[i] for i in _MIXIN_KEY_ENC_TAB
                                    )[:32]
                                    _wbi_until = time.monotonic() + 21600
                                    return _wbi_key
        except Exception:
            pass
        _wbi_until = time.monotonic() + 300
        return _wbi_key


async def wbi_params(params: dict, *, cookies=None) -> dict:
    """为 Web API 参数附加 wts 和 w_rid 签名。"""
    key = await _ensure_wbi_key(cookies=cookies)
    if not key:
        return dict(params)
    cleaned = {}
    for k, v in sorted({**params, "wts": str(int(time.time()))}.items()):
        text_val = re.sub(r"[!'()*]", "", str(v))
        cleaned[k] = text_val
    query = urlencode(cleaned)
    cleaned["w_rid"] = md5((query + key).encode(), usedforsecurity=False).hexdigest()
    return cleaned


async def _limits(*scopes: str) -> dict[str, BiliCursor]:
    channels = {f"pause_{_DOMAINS.get(scope, scope)}" for scope in scopes}
    channels.update(f"backoff_{scope}" for scope in scopes)
    rows = await BiliCursor.filter(source_id=0, channel__in=list(channels)).only(
        "id", "channel", "checked", "due", "failures", "revision", "draft"
    )
    return {row.channel: row for row in rows}


def _cooldown(rows: dict[str, BiliCursor], scope: str) -> Cooldown | None:
    """采集域的平台时限与本地退避。"""
    now = int(time.time())
    shared = rows.get(f"pause_{_DOMAINS.get(scope, scope)}")
    local = rows.get(f"backoff_{scope}")
    hard = shared.due - now if shared else 0
    soft = local.due - now if local else 0
    if shared and hard > 0 and hard >= soft:
        if not shared.draft.get("detail"):
            return Cooldown(hard, "旧版共享冷却", "未记录触发接口，按原时间结束")
        return Cooldown(hard, "平台指定等待", shared.draft["detail"])
    if not local or soft <= 0:
        return None
    return Cooldown(soft, "本地保护", local.draft.get("detail", "当前接口"))


async def cooldowns(*scopes: str) -> dict[str, Cooldown]:
    """批量读取采集域的持久化冷却状态。"""
    rows = await _limits(*scopes)
    return {scope: pause for scope in scopes if (pause := _cooldown(rows, scope))}


def auth_cooldowns(*scopes: str) -> dict[str, Cooldown]:
    """读取登录与核验接口的内存态平台等待状态。"""
    now = time.monotonic()
    active: dict[str, Cooldown] = {}
    for scope in scopes:
        entry = _auth_waits.get(scope)
        if not entry:
            continue
        until, detail = entry
        wait = ceil(until - now)
        if wait <= 0:
            _auth_waits.pop(scope, None)
            continue
        active[scope] = Cooldown(wait, "平台指定等待", detail)
    return active


def _detail_text(source: str, fallback: str, error: Unavailable) -> str:
    detail = [source or fallback]
    if error.status is not None:
        detail.append(f"HTTP {error.status}")
    if type(error.code) is int and abs(error.code) < 10**9:
        detail.append(f"业务码 {error.code}")
    return " · ".join(detail)


def _record_auth_limit(scope: str, source: str, error: Unavailable):
    """仅在平台明确返回 Retry-After 时短时暂缓同用途登录请求。"""
    if not error.wait:
        return
    text = _detail_text(source, scope, error)
    _auth_waits[scope] = (time.monotonic() + error.wait, text)
    logger.warning(
        f"B站订阅 {scope} 平台指定等待 {error.wait} 秒，"
        f"来源：{text}，原因：{error.label}"
    )


async def _record_limit(
    scope: str, source: str, error: Unavailable, local: BiliCursor | None
):
    """只持久化固定接口名和规范状态码。明确的 Retry-After 不另加本地时长。"""
    now = time.time()
    group = _DOMAINS.get(scope, scope)
    failures = 0
    if error.wait:
        channel = f"pause_{group}"
        due = ceil(now) + error.wait
        label = f"{group} 域平台指定等待"
    else:
        channel = f"backoff_{scope}"
        previous = local.failures if local and now < local.due + 3600 else 0
        failures = min(previous + 1, len(LOCAL_DELAYS))
        error.wait = LOCAL_DELAYS[failures - 1]
        due = int(now) + error.wait
        label = f"{scope} 本地保护（第 {failures} 档）"
    text = _detail_text(source, group, error)
    await BiliCursor.update_or_create(
        source_id=0,
        channel=channel,
        defaults={
            "checked": int(now),
            "due": due,
            "state": error.reason,
            "failures": failures,
            "revision": 0,
            "draft": {"detail": text},
        },
    )
    if local and not failures:
        await BiliCursor.filter(id=local.id, due=local.due).delete()
    _slow_until[scope] = time.monotonic() + error.wait + _SLOW_START_SECONDS
    _slow_ok[scope] = 0
    logger.warning(
        f"B站订阅 {label} {error.wait} 秒，来源：{text}，原因：{error.label}"
    )


async def guarded(scope: str, operation, *, source: str = "", background: bool = False):
    """按访问域串行限速。采集域保留持久化冷却与慢启动，登录域仅遵守平台等待。"""
    group = _DOMAINS.get(scope, scope)
    auth_scope = scope in _AUTH_SCOPES
    async with _locks[group]:
        local = None
        if auth_scope:
            if not background and (pause := auth_cooldowns(scope).get(scope)):
                raise Unavailable("paused", pause.wait)
        else:
            rows = await _limits(scope)
            local = rows.get(f"backoff_{scope}")
            if pause := _cooldown(rows, scope):
                raise Unavailable("paused", pause.wait)
        delay = _next.get(group, 0) - time.monotonic()
        if delay > 0:
            await asyncio.sleep(delay)
        if not await enabled_profile():
            raise Unavailable("disabled")
        _next[group] = time.monotonic() + _pace(scope, group)
        if not auth_scope:
            _record_hit(scope)
        try:
            async with proxy_runtime.request_scope(owner=MODULE):
                result = await asyncio.wait_for(operation(), 18)
        except Unavailable as error:
            if error.code == -352:
                _invalidate_wbi()
            if auth_scope:
                if not background and error.wait:
                    _record_auth_limit(scope, source, error)
            elif error.wait or error.reason == "denied":
                await _record_limit(scope, source, error, local)
            raise
        except ProxyPolicyError:
            raise Unavailable("proxy") from None
        except (asyncio.TimeoutError, aiohttp.ClientError, OSError):
            raise Unavailable("network") from None
        if auth_scope:
            if not background:
                _auth_waits.pop(scope, None)
        else:
            if local:
                await BiliCursor.filter(id=local.id, due=local.due).delete()
            if slow_start(scope):
                _slow_ok[scope] += 1
                if _slow_ok[scope] >= 2:
                    _slow_until.pop(scope, None)
                    _slow_ok.pop(scope, None)
        return result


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

    return await guarded("short", read, source="短链解析")


@overload
async def request(
    url: str,
    *,
    cookies: dict,
    html: Literal[True],
    valid=None,
    background: bool = False,
) -> tuple[str, dict]: ...


@overload
async def request(
    url: str,
    *,
    params=None,
    cookies=None,
    post=False,
    form=None,
    qr: Literal["generate", "web", "app", "verify"] | None = None,
    valid=None,
    background: bool = False,
) -> tuple[dict, dict]: ...


async def request(
    url: str,
    *,
    params=None,
    cookies=None,
    post=False,
    form=None,
    qr=None,
    html=False,
    valid=None,
    background: bool = False,
) -> tuple[dict | str, dict]:
    """凭据仅发给预定站点，不跟随重定向，不与其他会话共享 Cookie。"""
    parsed = urlsplit(url)
    groups = {API: "api", APP: "app", LIVE: "live", PASSPORT: "login", SITE: "login"}
    origin = f"{parsed.scheme}://{parsed.netloc}"
    require(origin in groups and not parsed.query and not parsed.fragment)
    if origin == APP:
        require(not (cookies or post or form or html), "credential")
    headers = _headers(origin)
    sent_cookies = dict(cookies) if cookies else {}
    if origin in (API, PASSPORT, SITE) and "buvid3" not in sent_cookies:
        for key, value in (await _ensure_buvid()).items():
            sent_cookies.setdefault(key, value)

    async def handle(response):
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
            raise Unavailable("schema", status=200) from None
        if not isinstance(doc, dict):
            raise Unavailable("schema", status=200)
        if qr:
            doc["code"] = _qr_code(doc.get("code"))
        elif type(doc.get("code")) is not int:
            raise Unavailable("schema", status=200)
        check_code(doc["code"], wait, scan=qr == "app")
        if qr == "web":
            data = doc.get("data")
            if not isinstance(data, dict):
                raise Unavailable("schema", status=200)
            data["code"] = _qr_code(data.get("code"))
            check_code(data["code"], wait, scan=True)
        return doc, updated

    async def read():
        # 同域请求可能已经排队数秒；实际发出前再核实授权没有被清除或替换。
        if valid is not None and not valid():
            raise Unavailable("account_changed")
        method = "POST" if post else "GET"
        if qr:
            async with (
                aiohttp.ClientSession(
                    cookie_jar=aiohttp.DummyCookieJar(),
                    trust_env=False,
                    trace_configs=[_login_trace(valid)],
                    timeout=aiohttp.ClientTimeout(total=15, connect=6),
                ) as session,
                session.request(
                    method,
                    url,
                    params=params,
                    data=form,
                    headers=headers,
                    allow_redirects=False,
                    cookies=sent_cookies,
                ) as response,
            ):
                return await handle(response)
        session = await _get_session()
        async with session.request(
            method,
            url,
            params=params,
            data=form,
            headers=headers,
            allow_redirects=False,
            cookies=sent_cookies,
        ) as response:
            return await handle(response)

    # 仅记录固定的接口类别，路径中可能包含续期材料。
    group = groups[origin]
    source = _SOURCES.get(parsed.path, "授权维护" if group == "login" else "")
    if group == "api" and parsed.path == "/x/web-interface/nav":
        group = "verify"
    elif group == "login" and parsed.path.startswith(
        ("/x/passport-tv-login/", "/api/v2/oauth2/")
    ):
        group = "tv"
    return await guarded(group, read, source=source, background=background)


async def lookup(
    path: str,
    params: dict | list[tuple[str, str]],
    *,
    cookies=None,
    live=False,
    valid=None,
    verify_login=False,
    background: bool = False,
    wbi: bool = False,
) -> dict:
    if wbi and isinstance(params, dict):
        params = await wbi_params(params, cookies=cookies)
    doc, _ = await request(
        (LIVE if live else API) + path,
        params=params,
        cookies=cookies,
        valid=valid,
        qr="verify" if verify_login else None,
        background=background,
    )
    result = doc.get("data", doc.get("result"))
    if live and result == []:
        return {}
    if not isinstance(result, dict):
        raise Unavailable("schema", status=200, code=0)
    return result
