"""只把身份、公开状态和发布时间可核实的卡片交给订阅层。"""

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import re
import time
from urllib.parse import urlsplit

CST = timezone(timedelta(hours=8))
CHANNEL_STATUS = {
    "disabled": "插件已停用",
    "too_large": "数据过大",
    "bad_id": "编号不符",
    "refresh": "续期校验失败",
    "initial": "等待首次检查",
    "ok": "已核实",
    "live": "直播中",
    "offline": "未开播",
    "loop": "轮播",
    "empty": "返回空页",
    "gap": "分页缺口",
    "denied": "上游拒绝",
    "paused": "冷却中",
    "login": "登录失效",
    "proxy": "代理不兼容",
    "network": "网络异常",
    "missing_room": "缺少房间",
    "account_changed": "账号变更",
    "wrong_owner": "作者不符",
    "wrong_season": "番剧不符",
    "wrong_room": "房间不符",
    "live_time": "开播时间异常",
    "live_state": "直播状态异常",
    "episode_state": "剧集状态异常",
    "timestamp": "发布时间异常",
    "schema": "数据格式异常",
    "paging": "分页异常",
    "rpc": "App 通信异常",
    "upstream": "上游异常",
    "credential": "授权校验失败",
    "qr": "登录码无效",
    "unverified": "未核实",
    "conflict": "数据冲突",
}
DYNAMIC_TYPES = {
    "WORD": "文字",
    "DRAW": "图文",
    "ARTICLE": "专栏",
    "FORWARD": "转发",
    "AV": "投稿",
    "MUSIC": "音频",
    "COMMON_SQUARE": "动态",
    "COMMON_VERTICAL": "动态",
    "MEDIALIST": "播单",
    "UGC_SEASON": "合集",
}


class Unavailable(Exception):
    """可安全记录的上游失败类别，不保存远端正文、请求地址或凭据。"""

    def __init__(self, reason: str, wait: int = 0):
        self.reason = reason
        self.wait = wait
        super().__init__(reason)

    @property
    def label(self) -> str:
        return CHANNEL_STATUS.get(self.reason, "暂时无法核实")


class InvalidAction(ValueError):
    """可直接向管理员展示的业务校验提示。"""


def require(ok, reason="schema"):
    if not ok:
        raise Unavailable(reason)


def number(value) -> int:
    require(
        type(value) in (str, int)
        and re.fullmatch(r"[1-9][0-9]{0,18}", str(value))
        and int(value) < 2**63,
        "bad_id",
    )
    return int(value)


def timestamp(value, now: int) -> int:
    ts = number(value)
    require(1_200_000_000 <= ts <= now, "timestamp")
    return ts


def text(value, size=140) -> str:
    if not isinstance(value, str):
        return ""
    return re.sub(r"[\x00-\x1f\x7f]+", " ", value[:size]).strip()


def picture(value) -> str:
    """只保留公开图片 CDN 的普通素材路径，不携带查询参数。"""
    if not isinstance(value, str) or len(value) > 512:
        return ""
    try:
        parts = urlsplit(value)
    except ValueError:
        return ""
    if (
        parts.scheme in ("https", "http", "")
        and re.fullmatch(r"i[0-9]+\.hdslb\.com", parts.netloc)
        and re.fullmatch(r"/bfs/[-A-Za-z0-9_./@]+", parts.path)
        and ".." not in parts.path
    ):
        return f"https://{parts.netloc}{parts.path}"
    return ""


@dataclass(frozen=True)
class Item:
    uid: int
    marker: str
    key: str
    kind: str
    published: int
    payload: dict
    pinned: bool = False


@dataclass(frozen=True)
class Page:
    items: list[Item]
    cursor: str = ""
    state: str = "ok"
    room: int | None = None


def visible(card: dict) -> bool:
    basic = card.get("basic") or {}
    mods = card.get("modules") or {}
    major = (mods.get("module_dynamic") or {}).get("major") or {}
    return (
        card.get("visible") is True
        and basic.get("is_only_fans") is False
        and basic.get("in_audit") is False
        and not any(
            mods.get(k) is not None
            for k in (
                "module_fold",
                "module_blocked",
                "module_item_null",
            )
        )
        and major.get("type") not in ("MAJOR_TYPE_BLOCKED", "MAJOR_TYPE_NONE_BLOCKED")
        and not major.get("blocked")
        and not (major.get("opus") or {}).get("paywall")
    )


def _summary(mods: dict) -> tuple[str, str, list[str]]:
    dynamic = mods.get("module_dynamic") or {}
    major = dynamic.get("major") or {}
    opus = major.get("opus") or {}
    media = major.get("archive") or major.get("article") or major.get("common") or {}
    body = (
        (dynamic.get("desc") or {}).get("text")
        or (opus.get("summary") or {}).get("text")
        or media.get("desc")
    )
    covers = [media.get("cover"), *(media.get("covers") or [])]
    covers.extend(p.get("url") for p in (opus.get("pics") or []))
    covers.extend(p.get("src") for p in ((major.get("draw") or {}).get("items") or []))
    return (
        text(opus.get("title") or media.get("title")),
        text(body, 1800),
        [url for p in covers[:10] if (url := picture(p))][:9],
    )


def _promoted(mods: dict) -> bool:
    extra = (mods.get("module_dynamic") or {}).get("additional") or {}
    return bool(
        mods.get("module_ad")
        or extra.get("goods")
        or extra.get("type")
        in (
            "ADDITIONAL_TYPE_GOODS",
            "ADDITIONAL_TYPE_UP_RCMD",
            "ADDITIONAL_TYPE_UPOWER_LOTTERY",
        )
    )


def web_item(card: dict, uid: int, now: int) -> Item | None:
    """转发使用外层动态 ID。只有作者和稿件可对齐的直接投稿才与投稿列表合并。"""
    if not visible(card):
        return None
    tag = (card.get("type") or "").removeprefix("DYNAMIC_TYPE_")
    if tag not in DYNAMIC_TYPES:
        return None
    mods = card["modules"]
    author = mods["module_author"]
    require(
        author.get("type") == "AUTHOR_TYPE_NORMAL" and number(author.get("mid")) == uid,
        "wrong_owner",
    )
    did = str(number(card["id_str"]))
    published = timestamp(author["pub_ts"], now)
    pinned = (mods.get("module_tag") or {}).get("text") == "置顶" or author.get(
        "is_top"
    ) is True
    title, body, images = _summary(mods)
    payload = {
        "label": DYNAMIC_TYPES[tag],
        "author": text(author.get("name"), 80),
        "title": title,
        "body": body,
        "images": images,
        "avatar": picture(author.get("face")),
        "url": f"https://t.bilibili.com/{did}",
        "ad": _promoted(mods),
    }
    kind, key = "dynamic", f"dyn:{did}"
    if tag == "AV":
        major = mods["module_dynamic"]["major"]
        require(major.get("type") == "MAJOR_TYPE_ARCHIVE", "schema")
        video = major["archive"]
        if "owner" in video:
            require(number(video["owner"]["mid"]) == uid, "wrong_owner")
        aid = number(video["aid"])
        kind, key = "video", f"av:{uid}:{aid}"
        payload["url"] = f"https://www.bilibili.com/video/av{aid}"
    elif tag == "FORWARD":
        orig = card.get("orig")
        if not orig or not visible(orig):
            return None
        original = orig["modules"]
        title2, body2, pictures = _summary(original)
        name = text((original.get("module_author") or {}).get("name"), 80)
        payload["body"] = f"{body}\n转发 @{name}：{title2} {body2}".strip()[:1800]
        payload["images"] = images or pictures
        payload["ad"] |= _promoted(original)
    return Item(uid, f"dyn:{did}", key, kind, published, payload, pinned)


def web_page(data: dict, uids: set[int], *, feed=False) -> Page:
    """关注流只投影已订阅的作者，不把其他关注内容落盘。"""
    cards = data.get("items")
    if feed and cards == [] and data.get("has_more") is False:
        return Page([], state="empty")
    if not isinstance(cards, list) or not cards:
        raise Unavailable("empty")
    require(len(cards) <= 100)
    items = []
    now = int(time.time())
    authors = {str(uid) for uid in uids}
    for card in cards:
        if card.get("type") in ("DYNAMIC_TYPE_AD", "DYNAMIC_TYPE_BANNER"):
            continue
        author = (card.get("modules") or {}).get("module_author") or {}
        if feed and str(author.get("mid")) not in authors:
            continue
        uid = number(author.get("mid"))
        require(uid in uids, "wrong_owner")
        if item := web_item(card, uid, now):
            items.append(item)
    require(items or feed, "unverified")
    more = data.get("has_more")
    require(type(more) is bool, "paging")
    cursor = data.get("offset") if more else ""
    if not isinstance(cursor, str) or (
        more and not re.fullmatch(r"[!-~]{1,256}", cursor)
    ):
        raise Unavailable("paging")
    return Page(items, cursor)


def video_page(data: dict, uid: int, page: int) -> Page:
    """投稿页可能不足一页，是否继续以页号和总数为准。"""
    meta = data["page"]
    size, total = meta["size"], meta["total"]
    require(
        type(size) is int
        and type(total) is int
        and 0 < size <= 100
        and total >= 0
        and type(meta.get("num")) is int
        and meta["num"] == page,
        "paging",
    )
    rows = data["archives"]
    if total == 0 and page == 1 and rows in ([], None):
        return Page([])
    require(isinstance(rows, list) and 0 < len(rows) <= size, "empty")
    require((page - 1) * size + len(rows) <= total, "paging")
    items = []
    now = int(time.time())
    for row in rows:
        owners = [row[k] for k in ("upMid", "mid") if k in row]
        if "owner" in row:
            owners.append(row["owner"]["mid"])
        require(owners and all(number(n) == uid for n in owners), "wrong_owner")
        if (
            type(row.get("state", 0)) is not int
            or row.get("state", 0) != 0
            or row.get("is_only_fans")
            or row.get("in_audit")
            or row.get("is_upower_exclusive")
            or row.get("visible") is False
        ):
            continue
        aid = number(row["aid"])
        require(row.get("is_top", False) in (0, 1), "schema")
        published = timestamp(row.get("pubdate", row.get("created")), now)
        payload = {
            "label": "投稿",
            "title": text(row.get("title")),
            "body": text(row.get("desc", row.get("description")), 1200),
            "author": text(row.get("upName", row.get("author")), 80),
            "avatar": picture(
                row.get("upFace") or (row.get("owner") or {}).get("face")
            ),
            "url": f"https://www.bilibili.com/video/av{aid}",
            "images": [picture(row.get("pic") or row.get("cover"))],
        }
        items.append(
            Item(
                uid,
                f"av:{aid}",
                f"av:{uid}:{aid}",
                "video",
                published,
                payload,
                bool(row.get("is_top")),
            )
        )
    require(items, "unverified")
    return Page(items, str(page + 1) if page * size < total else "")


def live_start(value) -> int:
    if isinstance(value, str) and "-" in value:
        try:
            dt = datetime.strptime(value, "%Y-%m-%d %H:%M:%S")
            value = int(dt.replace(tzinfo=CST).timestamp())
        except ValueError:
            raise Unavailable("live_time") from None
    return timestamp(value, int(time.time()))


def live_page(room: dict, uid: int, room_id: int) -> Page:
    """长房间号与实际开播时间共同标识一场直播，轮播不算开播。"""
    require(number(room.get("uid")) == uid, "wrong_owner")
    rid = number(room.get("room_id"))
    require(rid == room_id or str(room.get("short_id")) == str(room_id), "wrong_room")
    state = room.get("live_status")
    require(type(state) is int and state in (0, 1, 2), "live_state")
    if state != 1:
        return Page([], state="loop" if state == 2 else "offline", room=rid)
    ts = live_start(room.get("live_time"))
    key = f"live:{rid}:{ts}"
    item = Item(
        uid,
        key,
        key,
        "live",
        ts,
        {
            "label": "开播",
            "title": text(room.get("title")),
            "author": text(room.get("uname"), 80),
            "avatar": picture(room.get("face")),
            "room": str(rid),
            "images": [picture(room.get("user_cover") or room.get("keyframe"))],
            "url": f"https://live.bilibili.com/{rid}",
        },
    )
    return Page([item], state="live", room=rid)


def season_page(data: dict, sid: int) -> Page:
    """只收录当前季正片列表里已经发布的剧集，不拼接预告或附加分组。"""
    require(number(data["season_id"]) == sid, "wrong_season")
    now = int(time.time())
    items = []
    for row in data["episodes"]:
        if "season_id" in row:
            require(number(row["season_id"]) == sid, "wrong_season")
        if (
            row.get("is_preview")
            or row.get("pv")
            or row.get("section_type")
            or row.get("is_view_hide")
            or row.get("badge") in ("预告", "花絮", "PV")
        ):
            continue
        eid = number(row.get("id", row.get("ep_id")))
        require(number(row.get("ep_id", eid)) == eid, "wrong_season")
        pub = number(row.get("pub_time"))
        if pub > now:
            continue
        require(row.get("status") in (2, 13), "episode_state")
        key = f"ep:{sid}:{eid}"
        items.append(
            Item(
                -sid,
                key,
                key,
                "season",
                timestamp(pub, now),
                {
                    "label": "番剧更新",
                    "author": text(data.get("title")),
                    "title": " ".join(
                        filter(
                            None,
                            (
                                text(row.get("show_title") or row.get("title")),
                                text(row.get("long_title")),
                            ),
                        )
                    ),
                    "images": [picture(row.get("cover") or data.get("cover"))],
                    "cover": picture(data.get("cover")),
                    "url": f"https://www.bilibili.com/bangumi/play/ep{eid}",
                },
            )
        )
    require(items or (data.get("publish") or {}).get("is_started") == 0, "unverified")
    return Page(sorted(items, key=lambda x: -x.published))
