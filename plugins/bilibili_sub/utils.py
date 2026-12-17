"""消息素材仅在提交前生成，不让浏览器请求用户提供的任意地址。"""

import asyncio
import base64
from datetime import datetime
from hashlib import sha256
from io import BytesIO
from pathlib import Path
import re
import time

import aiohttp
from PIL import Image

from zhenxun import ui
from zhenxun.services.help_service import is_night_mode
from zhenxun.services.network_proxy import proxy_runtime

from .channels import CST, picture
from .config import CACHE_DIR, MODULE, limit, setting
from .network import USER_AGENT

TEMPLATE = Path(__file__).parent / "templates" / "dynamic_card.html"
_resize_slots = asyncio.Semaphore(3)


def _compact(data: bytes, path: Path, size: int = 960) -> bytes:
    with Image.open(BytesIO(data), formats=("JPEG", "WEBP", "PNG", "GIF")) as pic:
        if pic.width * pic.height > 16_000_000:
            return b""
        pic.thumbnail((size, size))
        out = BytesIO()
        if path.suffix == ".png":
            pic.convert("RGBA").save(out, format="PNG")
        else:
            pic.convert("RGB").save(out, format="JPEG", quality=85)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(out.getvalue())
    return out.getvalue()


async def _cached(session, url: str, uid: int = 0, *, emoji=False) -> str:
    safe = picture(url)
    if uid:
        path = CACHE_DIR / ("avatars" if uid > 0 else "covers") / f"{abs(uid)}.jpg"
    elif safe:
        ext = ".png" if emoji else ".jpg"
        path = CACHE_DIR / "cards" / (sha256(safe.encode()).hexdigest() + ext)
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
                size = 64 if emoji else 112 if uid else 960
                async with _resize_slots:
                    data = await asyncio.to_thread(_compact, bytes(body), path, size)
        if uid and len(data) >= 24000:
            return ""
        if not data:
            return ""
        mime = "png" if emoji else "jpeg"
        return f"data:image/{mime};base64," + base64.b64encode(data).decode()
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
                headers={
                    "User-Agent": USER_AGENT,
                    "Referer": "https://www.bilibili.com/",
                },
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
    context = {
        "groups": groups,
        "page": page,
        "total": total,
        "night": is_night_mode(),
    }
    return await ui.render(
        ui.template(TEMPLATE.with_name("subscriptions.html"), data=context),
        viewport={"width": 720, "height": 10},
    )


async def _media(
    urls: list[str], icons: list[str], *, avatar_uid: int = 0, avatar_url: str = ""
) -> tuple[dict[str, str], str]:
    """同批素材去重后并发读取，只把本地图片交给渲染器；顺手复用并维护 UP 头像缓存。"""
    emojis = list(dict.fromkeys(filter(None, icons)))[:8]
    wanted = dict.fromkeys(filter(None, [*urls, *emojis]))
    face_data = ""
    if not wanted and not avatar_uid:
        return {}, ""
    if not wanted and not avatar_url and avatar_uid:
        return {}, await _cached(None, "", avatar_uid)
    async with (
        proxy_runtime.request_scope(owner=MODULE),
        aiohttp.ClientSession(
            cookie_jar=aiohttp.DummyCookieJar(),
            timeout=aiohttp.ClientTimeout(total=12, connect=5),
            headers={
                "User-Agent": USER_AGENT,
                "Referer": "https://www.bilibili.com/",
            },
            connector=aiohttp.TCPConnector(limit=4),
        ) as session,
    ):
        tasks = [_cached(session, url, emoji=url in emojis) for url in wanted]
        if avatar_uid:
            tasks.append(_cached(session, avatar_url, avatar_uid))
        results = await asyncio.gather(*tasks)
    if avatar_uid:
        face_data = results[-1]
        results = results[:-1]
    return dict(zip(wanted, results)), face_data


def _short(value: str, limit: int) -> str:
    return value if len(value) <= limit else value[: limit - 1].rstrip() + "…"


def _runs(data: dict, limit: int) -> list[dict]:
    """按整段正文限制行数和长度，保留表情的文字替代内容。"""
    plain = data.get("comment", data.get("body", ""))
    runs = data.get("runs") or [{"text": plain}]
    result = []
    breaks = 8
    for run in runs:
        value = re.sub(
            r"[\x00-\x09\x0b-\x1f\x7f]", " ", run["text"].replace("\r\n", "\n")
        )
        value = re.sub(r"\n{3,}", "\n\n", value)
        lines = value.split("\n", breaks)
        lines[-1] = lines[-1].replace("\n", " ")
        breaks -= len(lines) - 1
        value = "\n".join(lines)
        if value:
            result.append(dict(run, text=_short(value, limit)))
            limit -= len(value)
            if limit <= 0:
                break
    return result


def _pictures(event, data: dict) -> list[str]:
    if event.kind == "dynamic" and not setting("ENABLE_DYNAMIC_IMAGE"):
        return []
    return [url for url in data.get("images", [])[:9] if url]


async def render(event, name: str, *, uid: int = 0) -> bytes:
    """按内容类型渲染，不把接收会话和全体提醒写入共享卡片。"""
    data = event.payload
    quote = data.get("quote") or {}
    runs = _runs(data, 140 if event.kind == "video" else 750)
    quoted = _runs(quote, 150 if quote.get("video") else 420)
    images = _pictures(event, data)
    originals = _pictures(event, quote)[: 9 - len(images)]
    face = data.get("avatar", "")
    poster = data.get("cover", "") if event.kind == "season" else ""
    avatar_uid = uid if event.kind != "season" and uid > 0 else 0
    media, cached_face = await _media(
        [poster, *images, *originals]
        if avatar_uid
        else [face, poster, *images, *originals],
        [r["icon"] for r in runs + quoted if "icon" in r],
        avatar_uid=avatar_uid,
        avatar_url=face,
    )
    for run in runs + quoted:
        run["icon"] = media.get(run.get("icon", ""))
    pictures = [media[url] for url in images if media[url] and url != poster]
    episode = data.get("episode", "")
    if re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", episode):
        episode = f"第 {episode} 话"
    context = {
        "kind": event.kind,
        "night": is_night_mode(),
        "author": data.get("author") or name,
        "time": datetime.fromtimestamp(event.published, CST).strftime("%Y-%m-%d %H:%M"),
        "label": data["label"],
        "title": data.get("title", ""),
        "runs": runs,
        "face": cached_face or media.get(face),
        "pictures": pictures,
        "stats": data.get("stats") or {},
        "quote": quote
        and {
            "author": quote.get("author", ""),
            "title": quote.get("title", ""),
            "runs": quoted,
            "pictures": [media[url] for url in originals if media[url]],
            "video": quote.get("video"),
        },
        "video": data.get("video") or {},
        "area": data.get("area", ""),
        "room": data.get("room", ""),
        "poster": media.get(poster),
        "episode": episode,
        "subtitle": data.get("subtitle", "") if episode else data.get("title", ""),
    }
    return await ui.render(
        ui.template(TEMPLATE, data=context), viewport={"width": 680, "height": 10}
    )


def _digest_line(data: dict) -> str:
    """优先用标题或正文摘要，纯图片动态提示查看原图。"""
    value = data.get("title") or data.get("body") or ""
    if not value and data.get("label") == "图文" and data.get("images"):
        return "打开原文查看图片"
    return _short(" ".join(value.split()), 100)


async def render_digests(entries: list[tuple]) -> dict[int, bytes]:
    """为合并转发生成每条最多一张缩略图的短卡，单条失败不影响其他节点。"""
    cards = {}
    urls = {}
    fallback_uids: dict[int, int] = {}
    night = is_night_mode()
    for entry in entries:
        event = entry[0]
        uid = entry[2] if len(entry) > 2 else 0
        data = event.payload
        images = _pictures(event, data) or _pictures(event, data.get("quote") or {})
        url = images[0] if images else data.get("cover") or data.get("avatar", "")
        urls[event.id] = url
        if not url and uid > 0 and event.kind != "season":
            fallback_uids[event.id] = uid
    media, _ = await _media(list(urls.values()), [])
    cached_faces = (
        await portraits({uid: "" for uid in set(fallback_uids.values())})
        if fallback_uids
        else {}
    )
    for entry in entries:
        event, name = entry[0], entry[1]
        data = event.payload
        url = urls[event.id]
        thumb = media.get(url)
        portrait = url == data.get("avatar")
        if not thumb and event.id in fallback_uids:
            thumb = cached_faces.get(fallback_uids[event.id], "")
            portrait = bool(thumb)
        context = {
            "digest": True,
            "night": night,
            "kind": event.kind,
            "label": data["label"],
            "author": data.get("author") or name,
            "time": datetime.fromtimestamp(event.published, CST).strftime(
                "%m-%d %H:%M"
            ),
            "summary": _digest_line(data),
            "thumb": thumb,
            "portrait": portrait,
        }
        try:
            cards[event.id] = await ui.render(
                ui.template(TEMPLATE, data=context),
                viewport={"width": 560, "height": 10},
                device_scale_factor=1.25,
                quality=82,
            )
        except Exception:
            continue
    return cards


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
