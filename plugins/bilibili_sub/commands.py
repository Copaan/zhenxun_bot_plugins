"""聊天仅管理当前会话的添加、查看和删除；详细设置及账号授权在管理页处理。"""

from arclet.alconna import CommandMeta
from nonebot.adapters import Bot, Event
from nonebot.adapters.onebot.v11 import MessageSegment
from nonebot.permission import SUPERUSER
from nonebot_plugin_alconna import (
    Alconna,
    Args,
    Arparma,
    MultiVar,
    UniMessage,
    on_alconna,
)
from nonebot_plugin_session import EventSession
from nonebot_plugin_waiter import prompt
from tortoise.functions import Max

from zhenxun.services.log import logger
from zhenxun.utils.platform import PlatformUtils
from zhenxun.utils.rules import admin_check

from .channels import InvalidAction, Unavailable
from .client import ID, SERIES, SHARE, identifier, resolve
from .config import MODULE, setting
from .delivery import can_mention
from .model import BiliBinding, BiliEvent, BiliSub
from .subscriptions import (
    Source,
    defaults,
    destination,
    is_paused,
    migrate,
    push_tags,
    source_label,
    subscribe,
    unsubscribe,
)
from .utils import render_list

ADD = Alconna(
    "添加订阅", Args["items", MultiVar(str, "*")], meta=CommandMeta(compact=True)
)
REMOVE = Alconna("删除订阅", Args["items", MultiVar(str, "*")])
SHOW = Alconna("查看订阅")
MANAGE = admin_check(MODULE, "GROUP_BILIBILI_SUB_LEVEL")
_choosing: set[tuple[str, str]] = set()
HELP = (
    "添加订阅 [UID或链接] [-a]\n添加订阅UP [UID] [-a]\n"
    "添加订阅直播 [主播UID] [-a]\n添加订阅番剧 [番名或季号] [-a]\n"
    "多个编号用空格分隔，末尾加 -a 启用群内全体提醒。"
)


def _parse(items: tuple[str, ...]) -> tuple[str, list[str], bool]:
    """只将末尾独立的 -a 作为提醒参数。批量编号先整组校验。"""
    parts = list(items)
    mention = parts[-1:] == ["-a"]
    if mention:
        parts.pop()
    categories = {"UP": "up", "直播": "live", "番剧": "season"}
    kind = "auto"
    if parts and parts[0].upper() in categories:
        kind = categories[parts.pop(0).upper()]
    if not parts or any(part.startswith(("-", "+")) for part in parts):
        raise InvalidAction(HELP)
    value = " ".join(parts)
    if SHARE.search(value):
        return kind, [value], mention
    for part in parts:
        if ID.fullmatch(part):
            identifier(part)
        elif kind in ("auto", "season") and (series := SERIES.fullmatch(part)):
            identifier(series[2])
        elif kind == "season":
            return kind, [value], mention
        else:
            raise InvalidAction(HELP)
    if len(parts) > 40:
        raise InvalidAction("每次最多添加 40 个来源。")
    return kind, list(dict.fromkeys(parts)), mention


async def _choose(
    candidates: list[Source], origin: Bot, key: tuple[str, str]
) -> Source:
    """仅接受原账号、原会话中发起者的序号，不拦截其他聊天。"""
    if len(candidates) == 1:
        return candidates[0]
    if key in _choosing:
        raise InvalidAction("请先选择上一条番剧，或回复“取消”。")
    choices = "\n".join(
        f"{i}. {s.title} (ss{-s.uid})" for i, s in enumerate(candidates, 1)
    )
    answers = {"取消", *map(str, range(1, len(candidates) + 1))}

    async def valid(bot: Bot, event: Event) -> bool:
        return bot is origin and event.get_plaintext().strip() in answers

    _choosing.add(key)
    try:
        selection = await prompt(
            MessageSegment.text(f"{choices}\n60 秒内回复番剧序号，回复“取消”退出。"),
            timeout=60,
            rule=MANAGE & valid,
        )
    finally:
        _choosing.discard(key)
    if not selection:
        raise InvalidAction("选择超时，未添加订阅。")
    answer = selection.extract_plain_text().strip()
    if answer == "取消":
        raise InvalidAction("已取消选择。")
    return candidates[int(answer) - 1]


async def _add(bot: Bot, target: str, user: str, items: tuple[str, ...]) -> str:
    kind, values, mention = _parse(items)
    _, mode, peer = destination(target)
    results = []
    has_dynamic = False
    added = False
    for index, value in enumerate(values, 1):
        prefix = f"{index}. " if len(values) > 1 else ""
        try:
            src = await _choose(await resolve(value, kind), bot, (target, user))
            settings = defaults(src)
            if mention and mode == "group":
                settings.update({"at_" + k: v for k, v in settings.items()})
            sub, changed = await subscribe(src, target, settings)
            row = await BiliBinding.get(source_id=sub.id, target=target)
            status = "已添加或更新" if changed else "已订阅"
            if is_paused(row.options):
                status += "（已暂停，请在管理页恢复）"
            has_dynamic |= settings["dynamic"]
            added = True
            tags = " / ".join(push_tags(sub, row))
            results.append(f"{prefix}{status} #{sub.id} {source_label(sub)} · {tags}")
        except InvalidAction as exc:
            results.append(prefix + str(exc))
        except Unavailable as exc:
            results.append(f"{prefix}无法核实来源：{exc.label}，请稍后重试。")
    if mention and added:
        if mode != "group":
            results.append("私聊仅普通推送，未启用全体提醒。")
        elif not setting("ENABLE_AT_ALL"):
            results.append("已保存提醒设置，但全体提醒总开关未开启，暂为普通推送。")
        elif not await can_mention(bot, peer):
            results.append("已保存提醒设置，但未核实 Bot 的群管理权限，暂为普通推送。")
        else:
            results.append("本次订阅类型已开启全体提醒。")
    if has_dynamic:
        from .auth import web

        if not web.current:
            results.append("请在 WebUI 登录 B 站以启用网页动态采集。")
    return "\n".join(results)


async def _entries(rows: list[BiliBinding]) -> list[dict]:
    """从本地已核实事件中读取头像、封面和最近一集，不逐个查询 B 站。"""
    ids = [r.source_id for r in rows]
    sources = {s.id: s for s in await BiliSub.filter(id__in=ids)}
    latest = (
        await BiliEvent.filter(
            source_id__in=ids, kind__in=["season", "dynamic", "video"]
        )
        .annotate(last=Max("published"))
        .group_by("source_id", "kind")
        .values_list("last", flat=True)
    )
    metadata = {}
    if latest:
        events = (
            await BiliEvent.filter(source_id__in=ids, published__in=list(latest))
            .order_by("published", "id")
            .only("source_id", "kind", "payload")
        )
        for event in events:
            if event.kind == "season" or event.payload.get("avatar"):
                metadata[event.source_id] = event.payload
    entries = []
    for row in rows:
        sub = sources[row.source_id]
        payload = metadata.get(sub.id, {})
        if sub.uid < 0:
            title = payload.get("title", "")
            if title.isdigit():
                title = f"第 {title} 话"
            note = f"ss{-sub.uid}" + (f" · 更新至 {title}" if title else "")
            image = (payload.get("images") or [""])[0]
        else:
            note = f"UID {sub.uid}" + (f" · 房间 {sub.room_id}" if sub.room_id else "")
            image = payload.get("avatar", "")
        tags = ["已暂停"] if is_paused(row.options) else push_tags(sub, row)
        entries.append(
            {
                "id": sub.id,
                "uid": sub.uid,
                "name": source_label(sub),
                "note": note,
                "tags": tags,
                "image": image,
            }
        )
    return sorted(entries, key=lambda r: (r["uid"] < 0, r["id"]))


async def _list(rows: list[BiliBinding]) -> list[UniMessage]:
    entries = await _entries(rows)
    pages = []
    for pos in range(0, len(entries), 12):
        chunk = entries[pos : pos + 12]
        try:
            image = await render_list(chunk, pos // 12 + 1, len(entries))
            pages.append(UniMessage.image(raw=image))
        except Exception as exc:
            logger.warning(f"B站订阅列表使用文字展示：{type(exc).__name__}")
            lines = [
                f"#{e['id']} {e['name'][:70]} · {e['note'][:42]} · "
                f"{' / '.join(e['tags'])}"
                for e in chunk
            ]
            pages.append(UniMessage.text("\n".join(lines)))
    return pages


async def dispatch(
    bot: Bot, event: Event, session: EventSession, arp: Arparma
) -> str | list[UniMessage]:
    """只接受当前 Bot 和当前会话，不从参数推导接收方。"""
    if PlatformUtils.get_platform_scope(bot) != "qq_client":
        raise InvalidAction("目前仅支持 OneBot V11。")
    if not session.id2 and not await SUPERUSER(bot, event):
        raise InvalidAction("私聊管理订阅仅限超级用户。")
    peer = f"group:{session.id2}" if session.id2 else f"private:{session.id1}"
    target = f"qq_client:{bot.self_id}:{peer}"
    destination(target)
    items = arp.main_args.get("items", ())
    if arp.source is ADD:
        return await _add(bot, target, str(session.id1), items)
    await migrate()
    query = BiliBinding.filter(target=target, pending=False)
    if arp.source is SHOW:
        rows = await query.order_by("source_id")
        return await _list(rows) if rows else "当前会话还没有订阅。"
    if (
        arp.source is not REMOVE
        or not 1 <= len(items) <= 40
        or not all(ID.fullmatch(x) and int(x) < 2**31 for x in items)
    ):
        raise InvalidAction("请发送「删除订阅 编号」，多个编号用空格分隔。")
    ids = list(dict.fromkeys(map(int, items)))
    rows = await query.filter(source_id__in=ids)
    if len(rows) != len(ids):
        raise InvalidAction(
            "当前会话存在未找到的编号，未删除。请发送「查看订阅」核对。"
        )
    await unsubscribe(rows)
    return "已删除订阅：" + "、".join(f"#{n}" for n in ids)


async def handle(bot: Bot, event: Event, session: EventSession, arp: Arparma):
    try:
        message = await dispatch(bot, event, session, arp)
    except InvalidAction as exc:
        message = str(exc)
    except Unavailable as exc:
        message = f"B 站订阅：{exc.label}，请稍后重试。"
    except Exception as exc:
        logger.warning(f"B站订阅操作未完成：{type(exc).__name__}")
        message = "操作未完成，请刷新列表后核对。"
    if isinstance(message, str):
        for pos in range(0, len(message), 1800):
            await UniMessage.text(message[pos : pos + 1800]).send()
    else:
        for page in message:
            await page.send()


for command in (ADD, REMOVE, SHOW):
    on_alconna(
        command, rule=MANAGE, priority=5, block=True, auto_send_output=False
    ).handle()(handle)
