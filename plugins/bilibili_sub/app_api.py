"""App 公开资料。列表只提供投稿线索，详情和剧集按原有内容身份入队。"""

import time

from .auth import signed_params
from .channels import (
    InvalidAction,
    Item,
    Page,
    Unavailable,
    number,
    picture,
    require,
    restricted_video,
    season_page,
    text,
    video_item,
)
from .network import API, APP, request
from .subscriptions import Source

VIDEO = "app_video"
SEASON = "app_season"
PROTOCOL = {"platform": "android", "mobi_app": "android_hd", "build": 1450000}


async def _public(path: str, **params) -> dict:
    """固定只读地址，不使用 Web Cookie、App 令牌或用户提供的 URL。"""
    try:
        query = signed_params(**PROTOCOL, **params)
    except InvalidAction:
        raise Unavailable("credential") from None
    base = API if path == "/pgc/view/v2/app/season" else APP
    try:
        doc, _ = await request(base + path, params=query)
    except Unavailable as exc:
        if exc.reason == "login":
            raise Unavailable("not_public") from None
        raise
    data = doc.get("data")
    if not isinstance(data, dict):
        raise Unavailable("schema")
    return data


async def profile(uid: int, *, live=False) -> Source:
    """以空间卡片的 UID 核实名片，直播间只用长号，不据此判定开播。"""
    data = await _public("/x/v2/space", vmid=uid)
    card = data.get("card")
    if not isinstance(card, dict):
        raise Unavailable("empty")
    require(number(card.get("mid")) == uid, "wrong_owner")
    name = text(card.get("name"), 80)
    require(name, "unverified")
    room = None
    if live:
        info = data.get("live") or {}
        require(
            isinstance(info, dict) and number(info.get("uid", uid)) == uid,
            "wrong_owner",
        )
        require(
            type(info.get("roomStatus")) is int
            and info["roomStatus"] == 1
            and info.get("roomid"),
            "missing_room",
        )
        room = number(info["roomid"])
    return Source(uid, name, room, picture(card.get("face")))


async def videos(uid: int, cursor: str) -> Page:
    """使用原始列表最后一项的 AID 翻页，不用作者昵称和 ctime 推断投稿归属。"""
    aid = number(cursor) if cursor else 0
    data = await _public(
        "/x/v2/space/archive/cursor",
        vmid=uid,
        aid=aid,
        ps=20,
        order="pubdate",
        keyword="",
    )
    rows, more = data.get("item"), data.get("has_next")
    require(type(more) is bool and type(data.get("count")) is int, "paging")
    if not cursor and data["count"] == 0 and rows in ([], None) and not more:
        return Page([])
    if not isinstance(rows, list) or not 0 < len(rows) <= 20:
        raise Unavailable("empty")
    require(data["count"] >= len(rows), "paging")
    items = []
    for row in rows:
        require(isinstance(row, dict))
        if (
            row.get("goto") != "av"
            or row.get("state")
            or row.get("is_fold")
            or row.get("is_pgc")
            or restricted_video(row)
            or row.get("in_audit")
            or row.get("visible") is False
        ):
            continue
        ident = number(row.get("param"))
        items.append(
            Item(
                uid,
                f"av:{ident}",
                f"av:{uid}:{ident}",
                "hint",
                0,
                {},
                bool(row.get("is_top")),
            )
        )
    require(items, "unverified")
    offset = ""
    if more:
        require(rows[-1].get("goto") == "av", "paging")
        offset = str(number(rows[-1].get("param")))
        require(offset != cursor, "paging")
    return Page(items, offset)


async def video_detail(uid: int, marker: str) -> Item | None:
    """核实公开稿件的 AID、作者、发布时间与付费限制。"""
    aid = number(marker.removeprefix("av:"))
    row = await _public("/x/v2/view", aid=aid)
    require(number(row.get("aid")) == aid, "conflict")
    owner = row.get("owner") or {}
    require(isinstance(owner, dict) and number(owner.get("mid")) == uid, "wrong_owner")
    if restricted_video(row):
        return None
    rights = row.get("rights")
    if not isinstance(rights, dict) or type(rights.get("ugc_pay")) is not int:
        raise Unavailable("unverified")
    require(
        type(row.get("state")) is int
        and row["state"] == 0
        and not row.get("in_audit")
        and not row.get("redirect_url"),
        "unverified",
    )
    if row.get("visible") is False:
        return None
    require(row.get("pubdate") and text(row.get("title")), "unverified")
    return video_item(row, uid, int(time.time()))


async def season(sid: int) -> Page:
    """只接收明确标记为正片的分组，不从相关推荐、PV 或花絮发现剧集。"""
    data = await _public("/pgc/view/v2/app/season", season_id=sid)
    require(number(data.get("season_id")) == sid, "wrong_season")
    modules = data.get("modules")
    if not isinstance(modules, list) or not all(isinstance(m, dict) for m in modules):
        raise Unavailable("unverified")
    groups = [m.get("data") for m in modules if m.get("style") == "positive"]
    require(len(groups) == 1 and isinstance(groups[0], dict), "unverified")
    rows = groups[0].get("episodes")
    require(isinstance(rows, list), "unverified")
    return season_page({**data, "episodes": rows}, sid)
