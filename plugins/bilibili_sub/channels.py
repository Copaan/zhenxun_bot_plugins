"""只把身份、公开状态和发布时间可核实的卡片交给订阅层。"""

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import re
import time
from urllib.parse import urlsplit

CST = timezone(timedelta(hours=8))
CLOCK_SKEW = 120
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
    "verifying": "正在核验 Web 登录",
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
    "not_public": "公开接口需授权",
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

    def __init__(
        self,
        reason: str,
        wait: int = 0,
        *,
        status: int | None = None,
        code: int | None = None,
    ):
        self.reason = reason
        self.wait = wait
        self.status = status
        self.code = code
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
    require(1_200_000_000 <= ts <= now + CLOCK_SKEW, "timestamp")
    return min(ts, now)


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


def restricted_video(video: dict) -> bool:
    """各入口一致排除明确标为专属或付费的稿件。"""
    rights = video.get("rights")
    return bool(
        video.get("is_only_fans")
        or video.get("is_upower_exclusive")
        or video.get("is_charging_arc")
        or video.get("is_pay")
        or video.get("is_pugv")
        or video.get("is_ugcpay")
        or video.get("ugc_pay")
        or (
            isinstance(rights, dict)
            and any(
                rights.get(k) for k in ("pay", "arc_pay", "ugc_pay", "ugc_pay_preview")
            )
        )
    )


def visible(card: dict, *, strict=False) -> bool:
    """详情核对时区分明确受限与信息不足，后者保留在线索队列。"""
    basic = card.get("basic") or {}
    mods = card.get("modules") or {}
    major = (mods.get("module_dynamic") or {}).get("major") or {}
    if (
        basic.get("is_only_fans") is True
        or mods.get("module_blocked") is not None
        or major.get("type") in ("MAJOR_TYPE_BLOCKED", "MAJOR_TYPE_NONE_BLOCKED")
        or major.get("blocked") not in (None, False)
        or (major.get("opus") or {}).get("paywall") not in (None, False)
        or restricted_video(major.get("archive") or {})
        or (card.get("visible") is False and basic.get("in_audit") is False)
    ):
        return False
    public = (
        card.get("visible") is True
        and basic.get("is_only_fans") is False
        and basic.get("in_audit") is False
        and mods.get("module_fold") is None
        and mods.get("module_item_null") is None
    )
    if strict:
        require(public, "unverified")
    return public


def _count(value) -> str:
    """只展示上游提供的非负计数，保留已格式化的万、亿单位。"""
    raw = str(value).strip() if type(value) in (str, int) else ""
    if re.fullmatch(r"\d{1,9}(?:\.\d{1,2})?[万亿]", raw):
        return raw
    if not re.fullmatch(r"[0-9]{1,18}", raw):
        return ""
    n = int(raw)
    for base, unit in ((100_000_000, "亿"), (10_000, "万")):
        if n >= base:
            return f"{n / base:.1f}".removesuffix(".0") + unit
    return str(n)


def video_info(video: dict) -> dict:
    """统一投稿列表的秒数、动态中的时长文本与公开播放数据。"""
    duration = (
        video.get("duration_text") or video.get("duration") or video.get("length")
    )
    stamp = str(duration).strip() if type(duration) in (str, int) else ""
    if re.fullmatch("[0-9]{1,7}", stamp) and int(stamp):
        hours, rest = divmod(int(stamp), 3600)
        stamp = (f"{hours:02}:" if hours else "") + f"{rest // 60:02}:{rest % 60:02}"
    elif not re.fullmatch(r"(?:[0-9]{1,4}:)?[0-9]{1,2}:[0-5][0-9]", stamp):
        stamp = ""
    info = {"duration": stamp}
    stat = video.get("stat")
    if video.get("stat_hidden") in (True, "1") or (
        isinstance(stat, dict) and stat.get("hidden")
    ):
        return info
    for key, alias in (("play", "view"), ("danmaku", "video_review")):
        for source in (stat, video):
            if isinstance(source, dict) and (
                value := _count(source.get(key)) or _count(source.get(alias))
            ):
                info[key] = value
                break
    return info


def _rich_runs(desc: dict, body: str) -> list[dict]:
    """仅保留与过滤正文一致的富文本片段，不存跳转地址和原始节点。"""
    nodes = desc.get("rich_text_nodes")
    if not nodes and isinstance(raw := desc.get("text"), str) and "\n" in raw:
        nodes = [{"text": raw}]
    if not body or not isinstance(nodes, list) or len(nodes) > 80:
        return []
    runs = []
    size = 0
    for node in nodes:
        if not isinstance(node, dict):
            return []
        content = node.get("text") or node.get("orig_text")
        if not isinstance(content, str):
            return []
        size += len(content)
        if size > 1800:
            return []
        run: dict = {"text": content}
        kind = node.get("type")
        if kind == "RICH_TEXT_NODE_TYPE_EMOJI":
            emoji = node.get("emoji")
            if isinstance(emoji, dict) and (icon := picture(emoji.get("icon_url"))):
                run["icon"] = icon
        elif kind in (
            "RICH_TEXT_NODE_TYPE_AT",
            "RICH_TEXT_NODE_TYPE_TOPIC",
            "RICH_TEXT_NODE_TYPE_WEB",
            "RICH_TEXT_NODE_TYPE_BV",
            "RICH_TEXT_NODE_TYPE_LOTTERY",
        ):
            run["link"] = True
        runs.append(run)
    if not any(len(run) > 1 or "\n" in run["text"] for run in runs):
        return []
    if text("".join(r["text"] for r in runs), 1800) != body:
        return []
    return runs


def _summary(mods: dict) -> dict:
    dynamic = mods.get("module_dynamic") or {}
    major = dynamic.get("major") or {}
    opus = major.get("opus") or {}
    media = major.get("archive") or major.get("article") or major.get("common") or {}
    desc = dynamic.get("desc") or {}
    if not desc.get("text"):
        desc = opus.get("summary") or {}
    body = text(desc.get("text") or media.get("desc"), 1800)
    covers = [media.get("cover"), *(media.get("covers") or [])]
    drawings = (major.get("draw") or {}).get("items") or []
    covers.extend(p.get("url") for p in (opus.get("pics") or []) if isinstance(p, dict))
    covers.extend(p.get("src") for p in drawings if isinstance(p, dict))
    result = {
        "title": text(opus.get("title") or media.get("title")),
        "body": body,
        "images": [url for p in covers[:10] if (url := picture(p))][:9],
    }
    if runs := _rich_runs(desc, body):
        result["runs"] = runs
    if major.get("archive"):
        result["video"] = video_info(media)
    return result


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


def add_quote(payload: dict, quote: dict, name: str):
    """只展示参与当前目标过滤的原文部分。"""
    payload["comment"] = payload["body"]
    prefix = f"{payload['comment']}\n转发 @{name}：{quote['title']} ".lstrip()
    payload["body"] = (prefix + quote["body"]).strip()[:1800]
    available = 1800 - len(prefix)
    if available >= 0:
        if len(quote["body"]) > available:
            quote["body"] = quote["body"][:available]
            quote.pop("runs", None)
        payload["quote"] = dict(quote, author=name)


def web_item(card: dict, uid: int, now: int, *, strict=False) -> Item | None:
    """转发使用外层动态 ID。只有作者和稿件可对齐的直接投稿才与投稿列表合并。"""
    if not visible(card, strict=strict):
        return None
    tag = (card.get("type") or "").removeprefix("DYNAMIC_TYPE_")
    if tag not in DYNAMIC_TYPES:
        require(not strict, "unverified")
        return None
    mods = card["modules"]
    author = mods["module_author"]
    require(
        author.get("type") == "AUTHOR_TYPE_NORMAL" and number(author.get("mid")) == uid,
        "wrong_owner",
    )
    did = str(number(card["id_str"]))
    require(author.get("pub_ts") is not None, "timestamp")
    published = timestamp(author["pub_ts"], now)
    pinned = (mods.get("module_tag") or {}).get("text") == "置顶" or author.get(
        "is_top"
    ) is True
    payload = {
        **_summary(mods),
        "label": DYNAMIC_TYPES[tag],
        "author": text(author.get("name"), 80),
        "avatar": picture(author.get("face")),
        "url": f"https://t.bilibili.com/{did}",
        "ad": _promoted(mods),
    }
    stats = mods.get("module_stat")
    if isinstance(stats, dict) and not stats.get("hidden"):
        payload["stats"] = {
            key: value
            for key in ("like", "comment", "forward")
            if isinstance(entry := stats.get(key), dict)
            and not entry.get("hidden")
            and (value := _count(entry.get("count")))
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
        require(orig or not strict, "unverified")
        if not orig or not visible(orig, strict=strict):
            return None
        original = orig["modules"]
        quote = _summary(original)
        require(
            not strict or any(quote.get(k) for k in ("title", "body", "images")),
            "unverified",
        )
        name = text((original.get("module_author") or {}).get("name"), 80)
        add_quote(payload, quote, name)
        payload["ad"] |= _promoted(original)
    if strict:
        require(payload["title"] or payload["body"] or payload["images"], "unverified")
    return Item(uid, f"dyn:{did}", key, kind, published, payload, pinned)


def web_page(data: dict, uids: set[int], *, feed=False) -> Page:
    """关注流只投影已订阅的作者，单条异常卡片不拖死整页。"""
    cards = data.get("items")
    if cards == [] and data.get("has_more") is False:
        return Page([], state="empty")
    if not isinstance(cards, list) or not cards:
        raise Unavailable("empty")
    require(len(cards) <= 100)
    items = []
    now = int(time.time())
    authors = {str(uid) for uid in uids}
    eligible = 0
    errors = 0
    last_reason = "unverified"
    for card in cards:
        if not isinstance(card, dict):
            continue
        if card.get("type") in ("DYNAMIC_TYPE_AD", "DYNAMIC_TYPE_BANNER"):
            continue
        author = (card.get("modules") or {}).get("module_author") or {}
        if feed and str(author.get("mid")) not in authors:
            continue
        eligible += 1
        try:
            uid = number(author.get("mid"))
            require(uid in uids, "wrong_owner")
            if item := web_item(card, uid, now):
                items.append(item)
        except Unavailable as exc:
            errors += 1
            if exc.reason != "unverified":
                last_reason = exc.reason
    if eligible and not items and errors == eligible:
        raise Unavailable(last_reason)
    more = data.get("has_more")
    require(type(more) is bool, "paging")
    cursor = data.get("offset") if more else ""
    if not isinstance(cursor, str) or (
        more and not re.fullmatch(r"[!-~]{1,256}", cursor)
    ):
        raise Unavailable("paging")
    return Page(items, cursor)


def video_item(row: dict, uid: int, now: int) -> Item | None:
    """核对单条稿件及其作者，统一 Web 投稿与 App 详情的内容身份。"""
    owners = [row[k] for k in ("upMid", "mid") if k in row]
    if "owner" in row:
        owners.append(row["owner"]["mid"])
    require(owners and all(number(n) == uid for n in owners), "wrong_owner")
    state = row.get("state", 0)
    if (
        (type(state) is int and state != 0)
        or (type(state) is bool and state)
        or type(state) not in (int, bool)
        or restricted_video(row)
        or row.get("in_audit")
        or row.get("visible") is False
    ):
        return None
    aid = number(row["aid"])
    published = timestamp(row.get("pubdate", row.get("created")), now)
    cover = picture(row.get("pic") or row.get("cover"))
    payload = {
        "label": "投稿",
        "title": text(row.get("title")),
        "body": text(row.get("desc", row.get("description")), 1200),
        "author": text(
            row.get("upName")
            or row.get("author")
            or (row.get("owner") or {}).get("name"),
            80,
        ),
        "avatar": picture(
            row.get("upFace") or (row.get("owner") or {}).get("face") or row.get("face")
        ),
        "url": f"https://www.bilibili.com/video/av{aid}",
        "images": [cover] if cover else [],
        "video": video_info(row),
    }
    return Item(
        uid,
        f"av:{aid}",
        f"av:{uid}:{aid}",
        "video",
        published,
        payload,
        bool(row.get("is_top")),
    )


def video_page(data: dict, uid: int, page: int) -> Page:
    """兼容 WBI 空间投稿与旧结构，单条异常不阻断整页。"""
    meta = data.get("page")
    if not isinstance(meta, dict):
        raise Unavailable("paging")
    if "list" in data and isinstance(data["list"], dict):
        size, total, num = meta.get("ps"), meta.get("count"), meta.get("pn")
        rows = data["list"].get("vlist")
    else:
        size, total, num = meta.get("size"), meta.get("total"), meta.get("num")
        rows = data.get("archives")
    require(
        type(size) is int
        and type(total) is int
        and 0 < size <= 100
        and total >= 0
        and type(num) is int
        and num == page,
        "paging",
    )
    if total == 0 and page == 1 and rows in ([], None):
        return Page([])
    require(isinstance(rows, list) and 0 < len(rows) <= size, "empty")
    require((page - 1) * size + len(rows) <= total, "paging")
    now = int(time.time())
    items = []
    errors = 0
    for row in rows:
        if not isinstance(row, dict):
            errors += 1
            continue
        try:
            if item := video_item(row, uid, now):
                items.append(item)
        except Unavailable:
            errors += 1
    if not items and errors == len(rows):
        raise Unavailable("unverified")
    return Page(items, str(page + 1) if page * size < total else "")


def live_start(value) -> int:
    if isinstance(value, str) and "-" in value:
        try:
            dt = datetime.strptime(value, "%Y-%m-%d %H:%M:%S")
            value = int(dt.replace(tzinfo=CST).timestamp())
        except ValueError:
            raise Unavailable("live_time") from None
    return timestamp(value, int(time.time()))


def live_info(room: dict) -> dict:
    """提取房间详情及批量开播信息中可用的展示字段。"""
    area = text(room.get("area_name") or room.get("area_v2_name"), 40)
    parent = text(room.get("parent_area_name") or room.get("area_v2_parent_name"), 40)
    return {
        "title": text(room.get("title")),
        "author": text(room.get("uname"), 80),
        "avatar": picture(room.get("face")),
        "area": " · ".join(dict.fromkeys(filter(None, [parent, area]))),
        "images": [
            url
            for key in ("user_cover", "cover_from_user", "cover", "keyframe")
            if (url := picture(room.get(key)))
        ][:1],
    }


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
            **live_info(room),
            "room": str(rid),
            "url": f"https://live.bilibili.com/{rid}",
        },
    )
    return Page([item], state="live", room=rid)


def season_page(data: dict, sid: int) -> Page:
    """只收录当前季正片列表里已经发布的剧集，单集异常不阻断整季更新。"""
    require(number(data["season_id"]) == sid, "wrong_season")
    now = int(time.time())
    items = []
    for row in data["episodes"]:
        if not isinstance(row, dict):
            continue
        try:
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
            if pub > now + CLOCK_SKEW:
                continue
            if row.get("status") not in (2, 13):
                continue
            key = f"ep:{sid}:{eid}"
            index = row.get("show_title") or row.get("title")
            episode = text(str(index) if type(index) is int else index)
            subtitle = text(row.get("long_title"))
            cover = picture(row.get("cover") or data.get("cover"))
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
                        "title": f"{episode} {subtitle}".strip(),
                        "episode": episode,
                        "subtitle": subtitle,
                        "images": [cover] if cover else [],
                        "cover": picture(data.get("cover")),
                        "url": f"https://www.bilibili.com/bangumi/play/ep{eid}",
                    },
                )
            )
        except Unavailable:
            continue
    require(items or (data.get("publish") or {}).get("is_started") == 0, "unverified")
    return Page(sorted(items, key=lambda x: -x.published))
