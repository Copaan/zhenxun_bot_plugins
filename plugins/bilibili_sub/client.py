"""独立的元数据读取入口。关注流和空间不共享游标，投稿与直播不依赖登录。"""

from dataclasses import replace
import re
import time
from urllib.parse import urlsplit

from . import app_api
from .auth import app_configured, web
from .channels import (
    InvalidAction,
    Unavailable,
    live_page,
    number,
    picture,
    require,
    season_page,
    text,
    video_page,
    visible,
    web_item,
    web_page,
)
from .config import setting
from .network import API, expand_short, lookup, request
from .subscriptions import Source

DYNAMIC = "/x/polymer/web-dynamic/v1/"
FEATURES = "itemOpusStyle,listOnlyfans,opusBigCover,onlyfansVote"
ROOM = "/room/v1/Room/"


async def _web_lookup(path: str, params: dict, *, required=False, wbi=False):
    user = web.current
    require(user or not required, "login")

    def valid():
        return not user or user is web.current

    try:
        result = await lookup(
            path, params, cookies=user.get("cookies"), valid=valid, wbi=wbi
        )
    except Unavailable as exc:
        if exc.reason == "login":
            web.invalidate(user)
        raise
    require(valid(), "account_changed")
    return result


async def web_dynamics(uids: set[int], cursor="", *, feed=False):
    params = {
        "offset": cursor,
        "timezone_offset": "-480",
        "features": FEATURES,
        "platform": "web",
        "web_location": "333.999",
    }
    if feed:
        params["type"] = "all"
    else:
        params["host_mid"] = str(next(iter(uids)))
    data = await _web_lookup(
        DYNAMIC + ("feed/all" if feed else "feed/space"),
        params,
        required=True,
        wbi=True,
    )
    return web_page(data, uids, feed=feed)


async def detail(uid: int, marker: str, *, prefer_app: bool = False):
    """优先核实 Web 秒级时间；Web 冷却或异常时可自动降级至 App 公开详情。"""
    from .dynspace import detail as app_detail

    did = marker.removeprefix("dyn:")
    fallback = setting("ENABLE_APP_DETAIL_FALLBACK") and setting("APP_INTERVAL") > 0
    if prefer_app:
        return await app_detail(uid, marker)
    try:
        data = await _web_lookup(DYNAMIC + "detail", {"id": did, "features": FEATURES})
    except Unavailable as exc:
        if not fallback or exc.reason not in ("network", "empty", "denied", "paused"):
            raise
        return await app_detail(uid, marker)
    item = data.get("item")
    if not isinstance(item, dict):
        raise Unavailable("unverified")
    require(item.get("id_str") == did, "conflict")
    author = (item.get("modules") or {}).get("module_author") or {}
    if "mid" in author:
        require(number(author["mid"]) == uid, "wrong_owner")
    if not fallback or author.get("pub_ts") is not None:
        return web_item(item, uid, int(time.time()), strict=True)
    if not visible(item, strict=True):
        return None
    require(
        "mid" in author and author.get("type") == "AUTHOR_TYPE_NORMAL", "wrong_owner"
    )
    if item.get("type") == "DYNAMIC_TYPE_FORWARD":
        require(item.get("orig"), "unverified")
        if not visible(item["orig"], strict=True):
            return None
    other = await app_detail(uid, marker)
    if not other:
        return None
    modules = {
        **item["modules"],
        "module_author": {**author, "pub_ts": other.published},
    }
    result = web_item({**item, "modules": modules}, uid, int(time.time()), strict=True)
    if result:
        require(
            result.key == other.key
            and result.payload["label"] == other.payload["label"],
            "conflict",
        )
        result.payload["precision"] = other.payload.get("precision", 1)
        result.payload["ad"] |= other.payload.get("ad", False)
    return result


async def videos(uid: int, cursor: str):
    """使用登录态与 WBI 签名查询空间投稿，作为 App 投稿不可用时的备源。"""
    page = number(cursor or "1")
    data = await _web_lookup(
        "/x/space/wbi/arc/search",
        {
            "mid": str(uid),
            "pn": str(page),
            "ps": "20",
            "order": "pubdate",
            "web_location": "1550101",
        },
        required=True,
        wbi=True,
    )
    return video_page(data, uid, page)


async def rooms(uids: list[int]) -> dict:
    return await lookup(
        ROOM + "get_status_info_by_uids",
        [("uids[]", str(uid)) for uid in uids],
        live=True,
    )


async def room_info(room_id: int, uid: int | None = None):
    data = await lookup(ROOM + "get_info", {"room_id": str(room_id)}, live=True)
    owner = uid or number(data["uid"])
    return data, live_page(data, owner, room_id)


async def season(sid: int):
    try:
        data = await lookup("/pgc/view/web/season", {"season_id": str(sid)})
        return season_page(data, sid)
    except Unavailable as exc:
        if (
            exc.reason in ("network", "empty", "schema")
            and setting("APP_INTERVAL") > 0
            and app_configured()
        ):
            return await app_api.season(sid)
        raise


async def calendar() -> dict[int, int]:
    """只用于提前安排核实，不从日历生成更新事件。"""
    doc, _ = await request(
        API + "/pgc/web/timeline", params={"types": "1", "before": "0", "after": "6"}
    )
    days = doc.get("result")
    if not isinstance(days, list):
        raise Unavailable("schema")
    now = int(time.time())
    times = {}
    for day in days:
        for ep in day.get("episodes") or []:
            ts = ep.get("pub_ts")
            if type(ts) is int and now < ts < now + 7 * 86400:
                sid = number(ep["season_id"])
                times[sid] = min(ts, times.get(sid, ts))
    return times


SHARE = re.compile(
    r"(?:https?://|(?<!\S)(?:(?:[a-z]+\.){0,2}bilibili\.com|b23\.tv)/)"
    r"""[^\s<>"'，。！？、【】（）]+""",
    re.I,
)
SERIES = re.compile(r"(ss|ep)([1-9][0-9]{0,18})", re.I)
ID = re.compile("[1-9][0-9]{0,18}")


def identifier(value: str) -> int:
    """校验用户输入的编号，限制在有符号大整数范围内。"""
    if not ID.fullmatch(value) or int(value) >= 2**63:
        raise InvalidAction("请输入有效的正整数编号。")
    return int(value)


async def _user(uid: int, live: bool, verify: bool) -> Source:
    """聊天直接按 UID 绑定，管理页在确认前额外核对资料。"""
    if not verify:
        return Source(uid, live=live)
    extra = setting("APP_INTERVAL") > 0 and app_configured()
    src = Source(uid)
    try:
        if live:
            record = (await rooms([uid])).get(str(uid))
            if not isinstance(record, dict):
                raise Unavailable("missing_room")
            require(number(record.get("uid", uid)) == uid, "wrong_owner")
            require(record.get("room_id"), "missing_room")
            src = Source(
                uid,
                text(record.get("uname"), 80),
                number(record["room_id"]),
                picture(record.get("face")),
            )
        if not src.title:
            data = await _web_lookup(
                "/x/web-interface/card", {"mid": str(uid)}, wbi=True
            )
            card = data.get("card")
            if not isinstance(card, dict):
                raise Unavailable("empty")
            require(number(card.get("mid")) == uid, "wrong_owner")
            name = text(card.get("name"), 80)
            require(name, "unverified")
            src = replace(src, title=name, image=src.image or picture(card.get("face")))
    except Unavailable as exc:
        if (
            extra
            and not exc.wait
            and exc.reason in ("network", "empty", "missing_room", "unverified")
        ):
            other = await app_api.profile(uid, live=live)
            require(not src.room or src.room == other.room, "wrong_room")
            return other
        raise
    if not src.image and extra:
        try:
            return replace(src, image=(await app_api.profile(uid)).image)
        except Unavailable:
            pass
    return src


async def _room(rid: int, verify: bool) -> Source:
    info, page = await room_info(rid)
    uid = number(info["uid"])
    name = text(info.get("uname"), 80)
    if not name and verify:
        user = await _user(uid, False, True)
        return Source(uid, user.title, page.room, user.image)
    return Source(uid, name, page.room, picture(info.get("face")))


async def _series(tag: str, ident: int) -> Source:
    param = "ep_id" if tag == "ep" else "season_id"
    data = await lookup("/pgc/view/web/season", {param: str(ident)})
    sid = number(data["season_id"])
    if tag == "ep":
        require(
            any(
                str(r.get("id", r.get("ep_id"))) == str(ident) for r in data["episodes"]
            ),
            "wrong_season",
        )
    else:
        require(ident == sid, "wrong_season")
    title = text(data.get("title"))
    require(title, "unverified")
    return Source(-sid, title, image=picture(data.get("cover")))


async def _search(title: str) -> list[Source]:
    if len(title) > 80:
        raise InvalidAction("番剧名称不能超过 80 个字。")
    results = await _web_lookup(
        "/x/web-interface/search/type",
        {"search_type": "media_bangumi", "keyword": title},
        wbi=True,
    )
    entries = {}
    for row in (results.get("result") or [])[:10]:
        if not isinstance(row, dict):
            continue
        try:
            sid = number(row.get("season_id"))
        except Unavailable:
            continue
        name = re.sub("<[^>]+>", "", text(row.get("title"))).strip()
        if name:
            entries[sid] = Source(-sid, name, image=picture(row.get("cover")))
    if not entries:
        raise InvalidAction("未找到番剧，请换个关键词或输入季度编号。")
    return list(entries.values())


async def _video(code: str) -> Source:
    if code.startswith("BV"):
        params = {"bvid": code}
    else:
        params = {"aid": str(identifier(code[2:]))}
    data = await _web_lookup("/x/web-interface/view", params)
    require(all(str(data.get(k)) == v for k, v in params.items()), "bad_id")
    owner = data["owner"]
    return Source(
        number(owner["mid"]),
        text(owner.get("name"), 80),
        image=picture(owner.get("face")),
    )


async def _post(ident: str) -> Source:
    data = await _web_lookup(DYNAMIC + "detail", {"id": ident, "features": FEATURES})
    item = data["item"]
    require(item["id_str"] == ident and visible(item), "unverified")
    author = item["modules"]["module_author"]
    require(author.get("type") == "AUTHOR_TYPE_NORMAL", "wrong_owner")
    return Source(
        number(author["mid"]),
        text(author.get("name"), 80),
        image=picture(author.get("face")),
    )


def _parts(link: str) -> tuple[str, str]:
    try:
        parts = urlsplit(link)
    except ValueError:
        raise InvalidAction("链接格式不正确。") from None
    if parts.scheme not in ("http", "https") or "\\" in link:
        raise InvalidAction("只支持 B 站网页链接。")
    return parts.netloc.lower(), parts.path.rstrip("/")


async def _link(link: str, verify: bool) -> Source:
    """只提取白名单路径中的编号。分享参数、跳转目标和原始网址不交给请求层。"""
    host, path = _parts(link.rstrip(".,;!?)】"))
    if host == "b23.tv" and re.fullmatch("/[A-Za-z0-9_-]{1,64}", path):
        host, path = _parts(await expand_short(path[1:]))
    if host == "space.bilibili.com":
        if match := re.fullmatch(
            r"/([0-9]+)(?:/(?:dynamic|video|upload/video))?", path
        ):
            return await _user(identifier(match[1]), False, verify)
    elif host in ("live.bilibili.com", "m.live.bilibili.com"):
        if match := re.fullmatch(r"/(?:blanc/|h5/)?([0-9]+)", path):
            return await _room(identifier(match[1]), verify)
    elif host == "t.bilibili.com" and path.startswith("/"):
        return await _post(str(identifier(path[1:])))
    elif host in ("www.bilibili.com", "bilibili.com", "m.bilibili.com"):
        if match := re.fullmatch(r"/space/([0-9]+)(?:/dynamic)?", path):
            return await _user(identifier(match[1]), False, verify)
        if match := re.fullmatch(r"/(?:opus|dynamic)/([0-9]+)", path):
            return await _post(str(identifier(match[1])))
        if match := re.fullmatch(r"/video/(BV[A-Za-z0-9]{10}|av[0-9]+)", path):
            return await _video(match[1])
        if match := re.fullmatch(r"/bangumi/play/(ss|ep)([0-9]+)", path):
            return await _series(match[1], identifier(match[2]))
        if match := re.fullmatch(r"/bangumi/media/md([0-9]+)", path):
            mid = identifier(match[1])
            review = await lookup("/pgc/review/user", {"media_id": str(mid)})
            media = review["media"]
            require(number(media["media_id"]) == mid, "wrong_season")
            return await _series("ss", number(media["season_id"]))
    raise InvalidAction("请使用 B 站个人空间、动态、视频、直播间或番剧链接。")


async def resolve(value: str, kind: str = "auto", *, verify=False) -> list[Source]:
    """聊天和管理页使用相同的链接识别与编号规则，房间号不会被当作 UID 猜测。"""
    value = value.strip()
    if not value or len(value) > 2048:
        raise InvalidAction("请填写来源，最多 2048 个字符。")
    if kind not in ("auto", "link", "up", "live", "room", "season", "episode"):
        raise InvalidAction("未知订阅类型。")
    try:
        links = SHARE.findall(value)
        if links:
            if len(links) != 1:
                raise InvalidAction("每次分享请只保留一个链接。")
            link = links[0]
            if not link.lower().startswith(("http://", "https://")):
                link = "https://" + link
            source = await _link(link, verify)
            if kind not in ("auto", "link", source.kind):
                raise InvalidAction(
                    "链接与指定类型不符，请使用「添加订阅」直接加链接。"
                )
            return [source]
        if kind == "link" or "://" in value:
            raise InvalidAction("请粘贴完整的 B 站链接或分享文本。")
        if kind == "room":
            return [await _room(identifier(value), verify)]
        if kind == "episode":
            return [await _series("ep", identifier(value))]
        if kind in ("auto", "season") and (match := SERIES.fullmatch(value)):
            return [await _series(match[1].lower(), identifier(match[2]))]
        if kind == "season":
            if value.isdecimal():
                return [await _series("ss", identifier(value))]
            if re.fullmatch(r"(?:ss|ep|\+|-)\s*\d*", value, re.I):
                raise InvalidAction("请检查番剧编号。")
            return await _search(value)
        return [await _user(identifier(value), kind == "live", verify)]
    except Unavailable as exc:
        if exc.reason == "missing_room":
            raise InvalidAction(
                "该 UID 暂无可核对的直播间，请确认主播 UID 或改用房间号。"
            ) from None
        raise
    except (KeyError, IndexError, TypeError, AttributeError):
        raise Unavailable("schema") from None
