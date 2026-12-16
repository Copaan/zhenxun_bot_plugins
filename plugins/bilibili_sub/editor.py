"""管理页的来源识别、目标选择和订阅编辑。确认前只保留短时会话草稿。"""

import asyncio
from dataclasses import dataclass
import re
import secrets
import time

import nonebot
from tortoise.expressions import Subquery

from zhenxun.models.bot_group_policy import BotGroupMembership
from zhenxun.utils.platform import PlatformUtils

from .channels import InvalidAction, Unavailable, picture
from .client import resolve, rooms
from .config import setting
from .filter import FLAGS, RULES
from .model import BiliBinding, BiliSub
from .subscriptions import (
    Source,
    defaults,
    is_paused,
    peers,
    push_tags,
    source_label,
    source_previews,
    subscribe,
    target_label,
)
from .utils import portraits

PAUSE_NOTE = "将撤销尚未提交的消息，恢复后只自动推送新内容。"
_image_retry: dict[tuple[int, str], float] = {}


def op(action, label, ref: str | int = "", revision: str | int = "", **extra):
    return dict(
        action=action, label=label, ref=str(ref), revision=str(revision), **extra
    )


def field(key, label, value: str | bool | list[str] = "", kind="text", **extra):
    return dict(key=key, label=label, type=kind, value=value, **extra)


def choice(key, title, **extra):
    return {"value": key, "label": title, **extra}


def _segments(key, label, values, **when):
    return field(
        key,
        label,
        next(iter(values)),
        "segments",
        choices=[choice(k, v) for k, v in values.items()],
        when=when,
    )


async def bots():
    memberships = (
        await BotGroupMembership.filter(platform_scope="qq_client", channel_id="")
        .distinct()
        .only("bot_id")
    )
    ids = {row.bot_id for row in memberships}
    online = {
        str(b.self_id)
        for b in nonebot.get_bots().values()
        if PlatformUtils.get_platform_scope(b) == "qq_client"
    }
    return [
        choice(key, f"Bot {key}" + (" · 在线" if key in online else " · 离线"))
        for key in sorted(ids | online)
        if re.fullmatch(r"[1-9][0-9]{0,18}", key)
    ]


def bot_field(choices):
    return field(
        "bot",
        "接收机器人",
        choices[0]["value"] if len(choices) == 1 else "",
        "select",
        choices=choices,
        required=True,
        placeholder="选择账号" if choices else "请先连接 Bot",
    )


def content_fields(values, season: bool, *, private=False, creating=False):
    """添加和编辑共用通道设置；私聊没有全体提醒。"""
    kinds = (
        {"video": "剧集"}
        if season
        else {"dynamic": "动态", "video": "视频投稿", "live": "直播提醒"}
    )
    fields = []
    for key, label in kinds.items():
        fields.append(field(key, label, values.get(key, False), "switch"))
        if not private:
            fields.append(
                field(
                    "at_" + key,
                    label + " @全体",
                    values.get("at_" + key, False),
                    "switch",
                    requires=key,
                    when={"mode": "group"} if creating else {},
                )
            )
    if not season:
        fields.append(
            field(
                "forward",
                "包含转发",
                values.get("forward", True),
                "switch",
                requires="dynamic",
                advanced=True,
            )
        )
    for key, label in zip(RULES, ("包含规则", "排除规则")):
        fields.append(
            field(
                key,
                label,
                values.get(key, ""),
                "textarea",
                limit=1000,
                placeholder="每行一条正则，可加 title: 或 body:",
                advanced=True,
            )
        )
    return fields


async def binding_images(subs: dict[int, BiliSub], active: set[int]) -> dict[int, str]:
    """优先读取本页缩略图。缺图时复用已核实的事件，仅批查一次缺资料的 UP。"""
    images = await portraits({sub.uid: "" for sub in subs.values()})
    missing = [
        sid for sid, sub in subs.items() if sid in active and not images.get(sub.uid)
    ]
    if not missing:
        return images
    previews = await source_previews(missing)
    now = time.monotonic()
    for key, deadline in list(_image_retry.items()):
        if deadline <= now:
            del _image_retry[key]
    # 同一张图短时内不重复请求，新采集到的头像可立即使用。
    urls = {}
    for sid in missing:
        uid, url = subs[sid].uid, previews.get(sid, ("", ""))[0]
        if (url or uid > 0) and (uid, url) not in _image_retry:
            _image_retry[uid, url] = now + 300
            urls[uid] = url
    uids = [uid for uid, url in urls.items() if uid > 0 and not url]
    if uids:
        try:
            rows = await asyncio.wait_for(rooms(uids), timeout=1.5)
        except (Unavailable, asyncio.TimeoutError):
            rows = {}
        for uid in uids:
            row = rows.get(str(uid))
            if isinstance(row, dict) and str(row.get("uid")) == str(uid):
                urls[uid] = picture(row.get("face"))
    available = {uid: url for uid, url in urls.items() if url}
    if available:
        images.update(await portraits(available, timeout=2))
    return images


def binding(row: BiliBinding, sub: BiliSub, choices: list, image: str = ""):
    """生成订阅详情、可用操作和对应的设置表单。"""
    target = target_label(row.target)
    season = sub.uid < 0
    title = source_label(sub)
    ident = f"ss{-sub.uid}" if season else f"UID {sub.uid}"
    tags = push_tags(sub, row)
    args = (row.generation, row.revision)
    actions = []
    facts = [["来源编号", f"#{sub.id} · {ident}"]]
    if sub.room_id:
        facts.append(["直播间", str(sub.room_id)])
    form = None
    hint = ""
    if row.pending:
        state, tone = "待认领", "warn"
        hint = "旧记录缺少 Bot 归属。认领前不会发送，只能绑定到原会话。"
        if not row.target.startswith("pending:invalid_"):
            actions.append(
                op(
                    "claim",
                    "认领订阅",
                    *args,
                    primary=True,
                    fields=[bot_field(choices)],
                    note=f"为 {title} 的 {target} 选择接收账号，核对后开始采集。",
                    submit="确认绑定",
                )
            )
    else:
        paused = is_paused(row.options)
        state, tone = ("已暂停", "muted") if paused else ("已订阅", "good")
        fields = content_fields(row.options, season, private=":private:" in row.target)
        if ":group:" in row.target and not setting("ENABLE_AT_ALL"):
            hint = "@全体总开关未开启，保存的提醒设置暂不生效。"
        form = op(
            "save",
            "保存设置",
            *args,
            fields=fields,
            disclosure="高级设置",
            primary=True,
            note="每组最多 8 条。包含任一且不命中排除项才发送；直播不匹配正则。",
        )
        if paused:
            actions.append(op("resume", "恢复订阅", *args))
        else:
            actions.append(
                op(
                    "pause",
                    "暂停订阅",
                    *args,
                    confirm=f"暂停 {title} → {target}？{PAUSE_NOTE}",
                )
            )
            actions.append(op("check", "提前检查", *args))
            actions.append(
                op(
                    "replay",
                    "补发",
                    *args,
                    confirm=(
                        f"向 {target} 补发 {title} "
                        "每个已启用类型的最近一条已核实内容？"
                    ),
                )
            )
    actions.append(
        op(
            "remove",
            "移除",
            *args,
            danger=True,
            confirm=f"移除 {title} → {target} 的订阅？该目标未提交的消息也会撤销。",
        )
    )
    return {
        "id": row.generation,
        "selection": f"{row.generation}:{row.revision}",
        "title": title,
        "subtitle": target,
        "tags": tags,
        "caption": f"#{sub.id}",
        "state": state,
        "tone": tone,
        "icon": "book" if season else "tv",
        "image": image,
        "imageShape": "cover" if season else "avatar",
        "shade": "gold" if season else "sky",
        "facts": facts,
        "form": form,
        "actions": actions,
        "hint": hint,
    }


def create():
    """按识别方式提供明确的编号语义，只有当前显示的字段参与提交。"""
    manual = {"method": "manual"}
    live = dict(manual, kind="live")
    season = dict(manual, kind="season")
    return op(
        "identify",
        "添加订阅",
        submit="识别来源",
        fields=[
            _segments("method", "添加方式", {"link": "智能识别", "manual": "手动添加"}),
            field(
                "link",
                "B站链接或分享文本",
                "",
                "textarea",
                required=True,
                limit=2048,
                when={"method": "link"},
                placeholder="粘贴个人空间、动态、视频、直播间或番剧链接，支持 b23.tv",
            ),
            _segments(
                "kind",
                "订阅类型",
                {"up": "UP 主", "live": "直播", "season": "番剧"},
                **manual,
            ),
            field(
                "uid",
                "UP 主 UID",
                required=True,
                limit=19,
                placeholder="例如 678612",
                when=dict(manual, kind="up"),
            ),
            _segments(
                "live_by", "查找方式", {"live": "主播 UID", "room": "直播间号"}, **live
            ),
            field(
                "live",
                "主播 UID",
                required=True,
                limit=19,
                when=dict(live, live_by="live"),
            ),
            field(
                "room",
                "直播间号",
                required=True,
                limit=19,
                when=dict(live, live_by="room"),
            ),
            _segments(
                "season_by",
                "查找方式",
                {"season": "番名或季号", "episode": "剧集编号"},
                **season,
            ),
            field(
                "season",
                "番名或季度编号",
                required=True,
                limit=80,
                placeholder="输入番名、季号或 ss 编号",
                when=dict(season, season_by="season"),
            ),
            field(
                "episode",
                "剧集编号",
                required=True,
                limit=21,
                placeholder="输入数字或 ep 编号",
                when=dict(season, season_by="episode"),
            ),
        ],
        note="核对来源和接收会话后才会添加。首次采集不会推送历史内容。",
    )


@dataclass
class Draft:
    session: str
    expires: float
    sources: list[Source]
    cached: tuple[str, str, float, dict[str, str]] | None = None
    submitting: bool = False


_drafts: dict[str, Draft] = {}


def _remember(session: str, sources: list[Source]) -> str:
    now = time.monotonic()
    for key, draft in list(_drafts.items()):
        if draft.expires <= now:
            del _drafts[key]
    if len(_drafts) >= 64:
        del _drafts[next(iter(_drafts))]
    key = secrets.token_hex(16)
    _drafts[key] = Draft(session, now + 600, sources)
    return key


def _draft(session, ref):
    draft = _drafts.get(ref)
    if not draft or draft.session != session or draft.expires <= time.monotonic():
        raise InvalidAction("来源预览已失效，请返回上一步重新识别。")
    return draft


async def _confirm(session: str, src: Source):
    images = await portraits({src.uid: src.image})
    ident = f"UID {src.uid}" if src.uid > 0 else f"ss{-src.uid}"
    label = {"up": "UP 主", "live": "直播", "season": "番剧"}[src.kind]
    if src.room:
        ident += f" · 房间 {src.room}"
    fields = [
        bot_field(await bots()),
        _segments("mode", "接收方式", {"group": "群聊", "private": "好友私聊"}),
        field(
            "peers",
            "接收目标",
            [],
            "multiple",
            required=True,
            lookup="targets",
            depends=["bot", "mode"],
            placeholder="搜索群名、好友名或号码，可多选",
        ),
        *content_fields(defaults(src), src.uid < 0, creating=True),
    ]
    hint = "已有订阅只追加勾选的推送和提醒，不更改过滤规则或暂停状态。"
    if not setting("ENABLE_AT_ALL"):
        hint += "全体提醒总开关未开启，保存后暂为普通推送。"
    else:
        hint += "全体提醒需 Bot 具备群管理权限。"
    return op(
        "add",
        "确认订阅",
        _remember(session, [src]),
        submit="确认添加",
        preview={
            "title": src.title or ident,
            "subtitle": f"{label} · {ident}",
            "image": images.get(src.uid, ""),
        },
        fields=fields,
        disclosure="高级设置",
        note=hint,
    )


async def _identify(fields, session):
    if not all(isinstance(v, str) for v in fields.values()):
        raise InvalidAction("请检查输入的来源。")
    kind = fields.get("method")
    expected = {"method", "link"}
    key = "link"
    if kind == "manual":
        kind = fields.get("kind")
        if kind == "up":
            key = "uid"
            expected = {"method", "kind", key}
        elif kind in ("live", "season"):
            by = kind + "_by"
            valid = ("live", "room") if kind == "live" else ("season", "episode")
            key = fields.get(by)
            if key not in valid:
                raise InvalidAction("请选择编号类型。")
            kind = key
            expected = {"method", "kind", by, key}
        else:
            raise InvalidAction("请选择订阅类型。")
    elif kind != "link":
        raise InvalidAction("请选择添加方式。")
    if set(fields) != expected:
        raise InvalidAction("请填写对应类型的来源。")
    value = fields[key].strip()
    if kind == "episode":
        value = re.sub("^ep", "", value, flags=re.I)
    sources = await resolve(value, kind, verify=True)
    if len(sources) == 1:
        return await _confirm(session, sources[0])
    images = await portraits({src.uid: src.image for src in sources})
    return op(
        "pick",
        "选择番剧",
        _remember(session, sources),
        submit="下一步",
        fields=[
            field(
                "sid",
                "匹配结果",
                "",
                "cards",
                required=True,
                choices=[
                    choice(
                        str(-src.uid),
                        src.title,
                        subtitle=f"ss{-src.uid}",
                        image=images.get(src.uid, ""),
                    )
                    for src in sources
                ],
            )
        ],
    )


async def _targets(draft: Draft, fields):
    if set(fields) != {"bot", "mode", "q"} or not all(
        isinstance(v, str) for v in fields.values()
    ):
        raise InvalidAction("请选择接收机器人和会话类型。")
    bot, mode = fields["bot"], fields["mode"]
    query = fields["q"].strip().casefold()
    cache = draft.cached
    if not cache or cache[:2] != (bot, mode) or cache[2] < time.monotonic():
        names = await peers(bot, mode)
        draft.cached = bot, mode, time.monotonic() + 60, names
    else:
        names = cache[3]
    prefix = f"qq_client:{bot}:{mode}:"
    pending = f"pending:{mode}_"
    sid = Subquery(BiliSub.filter(uid=draft.sources[0].uid).values("id"))
    existing = set(
        await BiliBinding.filter(source_id__in=sid).values_list("target", flat=True)
    )
    choices = []
    for ident, name in names.items():
        if query and query not in ident and query not in name.casefold():
            continue
        label = f"{name} · {ident}" if name else ident
        disabled = pending + ident in existing
        if disabled:
            label += " · 待认领"
        elif prefix + ident in existing:
            label += " · 已订阅"
        choices.append(choice(ident, label, disabled=disabled))
        if len(choices) > 80:
            break
    return {"choices": choices[:80], "more": len(choices) > 80}


async def _add(session, ref, draft: Draft, fields):
    selected = fields.get("peers")
    bot, mode = fields.get("bot"), fields.get("mode")
    if (
        not isinstance(bot, str)
        or mode not in ("group", "private")
        or not isinstance(selected, list)
        or not 1 <= len(selected) <= 40
        or not all(isinstance(x, str) for x in selected)
        or len(set(selected)) != len(selected)
    ):
        raise InvalidAction("请选择机器人和 1 至 40 个接收目标。")
    src = draft.sources[0]
    changes = {k: v for k, v in fields.items() if k not in ("bot", "mode", "peers")}
    permitted = {
        f["key"] for f in content_fields({}, src.uid < 0, private=mode == "private")
    }
    if set(changes) != permitted or changes.keys() - set(FLAGS + RULES):
        raise InvalidAction("请检查推送设置。")
    available = await peers(bot, mode)
    if not all(ident in available for ident in selected):
        draft.cached = None
        raise InvalidAction("部分接收目标已变更，请重新选择该 Bot 的群聊或好友。")
    if _draft(session, ref) is not draft:
        raise InvalidAction("请重新核对订阅。")
    targets = [f"qq_client:{bot}:{mode}:{ident}" for ident in selected]
    sub, count = await subscribe(src, targets, changes)
    _drafts.pop(ref, None)
    message = (
        f"#{sub.id} 已添加或更新 {count} 个目标。"
        if count
        else "已订阅，保留原有设置。"
    )
    return {"message": message, "tab": "bindings"}


async def edit(action, ref, fields, session):
    """草稿绑定管理会话和已核实来源，不接受浏览器传入的名称、头像或账号归属。"""
    if action == "identify":
        return {"next": await _identify(fields, session)}
    draft = _draft(session, ref)
    if len(draft.sources) > 1:
        if (
            action != "pick"
            or set(fields) != {"sid"}
            or not any(fields["sid"] == str(-s.uid) for s in draft.sources)
        ):
            raise InvalidAction("请从搜索结果中选择要订阅的季度。")
        src = (await resolve(fields["sid"], "season", verify=True))[0]
        return {"next": await _confirm(session, src)}
    if action == "targets":
        return await _targets(draft, fields)
    if action == "add":
        if draft.submitting:
            raise InvalidAction("这份订阅正在提交，请勿重复操作。")
        draft.submitting = True
        try:
            return await _add(session, ref, draft, fields)
        finally:
            draft.submitting = False
    raise InvalidAction("请重新选择来源。")
