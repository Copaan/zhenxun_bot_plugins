"""消息素材仅在提交前生成，不让浏览器请求用户提供的任意地址。"""

import asyncio
import base64
from datetime import datetime
from hashlib import sha256
from io import BytesIO
from pathlib import Path
import time

import aiohttp
from PIL import Image

from zhenxun import ui
from zhenxun.services.network_proxy import proxy_runtime

from .channels import CST, picture
from .config import CACHE_DIR, MODULE, limit, setting

TEMPLATE = Path(__file__).parent / "templates" / "dynamic_card.html"


def _compact(data: bytes, path: Path, size: int = 960) -> bytes:
    with Image.open(BytesIO(data), formats=("JPEG", "WEBP", "PNG", "GIF")) as pic:
        if pic.width * pic.height > 16_000_000:
            return b""
        pic.thumbnail((size, size))
        out = BytesIO()
        pic.convert("RGB").save(out, format="JPEG", quality=85)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(out.getvalue())
    return out.getvalue()


async def _cached(session, url: str, uid: int = 0) -> str:
    safe = picture(url)
    if uid:
        path = CACHE_DIR / ("avatars" if uid > 0 else "covers") / f"{abs(uid)}.jpg"
    elif safe:
        path = CACHE_DIR / "cards" / (sha256(safe.encode()).hexdigest() + ".jpg")
    else:
        return ""
    try:
        if path.is_symlink():
            return ""
        data = b""
        if (
            path.is_file()
            and (not uid or path.stat().st_size < 24000)
            and time.time() - path.stat().st_mtime
            < limit("CACHE_TTL_DAYS", 1, 365) * 86400
        ):
            data = await asyncio.to_thread(path.read_bytes)
            if uid and not (
                data.startswith(b"\xff\xd8\xff") and data.endswith(b"\xff\xd9")
            ):
                data = b""
        if not data and safe:
            async with session.get(safe, allow_redirects=False) as response:
                if response.status != 200 or not response.content_type.startswith(
                    "image/"
                ):
                    return ""
                body = bytearray()
                async for chunk in response.content.iter_chunked(65536):
                    if len(body) + len(chunk) > 4 * 1024 * 1024:
                        return ""
                    body.extend(chunk)
                data = await asyncio.to_thread(
                    _compact, bytes(body), path, 112 if uid else 960
                )
        if uid and len(data) >= 24000:
            return ""
        return (
            "data:image/jpeg;base64," + base64.b64encode(data).decode() if data else ""
        )
    except Exception:
        return ""


async def portraits(sources: dict[int, str], *, timeout: float = 4) -> dict[int, str]:
    """为来源预览和订阅列表提供小尺寸本机缩略图，缺图时使用文字占位。"""
    if not sources:
        return {}

    async def load(session):
        images = await asyncio.gather(
            *(_cached(session, url, uid) for uid, url in sources.items())
        )
        return dict(zip(sources, images))

    if not any(sources.values()):
        return await load(None)
    try:
        async with (
            proxy_runtime.request_scope(owner=MODULE),
            aiohttp.ClientSession(
                cookie_jar=aiohttp.DummyCookieJar(),
                timeout=aiohttp.ClientTimeout(total=timeout),
                headers={"Referer": "https://www.bilibili.com/"},
                connector=aiohttp.TCPConnector(limit=4),
            ) as session,
        ):
            return await load(session)
    except Exception:
        return {}


async def render_list(entries: list[dict], page: int, total: int) -> bytes:
    """按来源分类渲染本会话的一页订阅，所有图片均为本地数据。"""
    images = await portraits({entry["uid"]: entry["image"] for entry in entries})
    groups = {}
    for entry in entries:
        uid = entry["uid"]
        groups.setdefault("UP 主" if uid > 0 else "番剧", []).append(
            dict(entry, face=images.get(uid))
        )
    context = {"groups": groups, "page": page, "total": total}
    return await ui.render(
        ui.template(TEMPLATE.with_name("subscriptions.html"), data=context),
        viewport={"width": 720, "height": 10},
    )


async def render(event, name: str) -> bytes:
    """只复用不带目标信息或 @ 的内容卡。"""
    data = event.payload
    urls = (
        data.get("images", [])
        if event.kind != "dynamic" or setting("ENABLE_DYNAMIC_IMAGE")
        else []
    )
    async with (
        proxy_runtime.request_scope(owner=MODULE),
        aiohttp.ClientSession(
            cookie_jar=aiohttp.DummyCookieJar(),
            timeout=aiohttp.ClientTimeout(total=5),
            headers={"Referer": "https://www.bilibili.com/"},
            connector=aiohttp.TCPConnector(limit=4),
        ) as session,
    ):
        face, *pictures = await asyncio.gather(
            _cached(session, data.get("avatar", "")),
            *(_cached(session, url) for url in urls[:9]),
        )
    context = {
        "author": data.get("author") or name,
        "time": datetime.fromtimestamp(event.published, CST).strftime("%Y-%m-%d %H:%M"),
        "label": data["label"],
        "title": data.get("title", ""),
        "body": data.get("body", "")[:750],
        "face": face,
        "pictures": [p for p in pictures if p],
    }
    return await ui.render(
        ui.template(TEMPLATE, data=context), viewport={"width": 640, "height": 10}
    )


def clear_cache():
    """定期删除插件生成的过期卡片素材。"""
    cutoff = time.time() - limit("CACHE_TTL_DAYS", 1, 365) * 86400
    for folder in ("cards", "avatars", "covers"):
        for path in (CACHE_DIR / folder).glob("*"):
            try:
                if (
                    path.is_file()
                    and not path.is_symlink()
                    and path.stat().st_mtime < cutoff
                ):
                    path.unlink()
            except OSError:
                continue
