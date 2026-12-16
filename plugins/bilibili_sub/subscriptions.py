"""来源由所有目标共享；用户配置和投递只能作用于显式绑定的账号及会话。"""

import asyncio
from dataclasses import dataclass
import re
import secrets
import time

import nonebot
from tortoise.exceptions import IntegrityError
from tortoise.functions import Max
from tortoise.transactions import in_transaction

from zhenxun.models.bot_console import BotConsole
from zhenxun.models.bot_group_policy import BotGroupMembership
from zhenxun.models.group_console import GroupConsole
from zhenxun.models.plugin_info import PluginInfo
from zhenxun.services.plugin_host import plugin_host
from zhenxun.services.plugin_policy import plugin_policy_service
from zhenxun.utils.platform import PlatformUtils

from .channels import InvalidAction, picture, text
from .config import MODULE, setting
from .filter import FLAGS, RULES, options
from .model import (
    BiliBinding,
    BiliCursor,
    BiliDelivery,
    BiliEvent,
    BiliHint,
    BiliSub,
    BiliSubTarget,
)

TARGET = re.compile(r"qq_client:([1-9][0-9]{0,18}):(group|private):([1-9][0-9]{0,18})")
UPLOADS = {"dynamic": "动态", "video": "投稿", "live": "直播"}
CHANGED = "该订阅已变更，请刷新后核对。"
write_lock = asyncio.Lock()


@dataclass(frozen=True)
class Source:
    uid: int
    title: str = ""
    room: int | None = None
    image: str = ""
    live: bool = False

    @property
    def kind(self) -> str:
        if self.uid < 0:
            return "season"
        return "live" if self.room or self.live else "up"


def destination(target: str) -> tuple[str, str, str]:
    matched = TARGET.fullmatch(target)
    if not matched:
        raise InvalidAction("请指定 OneBot V11 账号和有效会话。")
    return matched[1], matched[2], matched[3]


def target_label(target: str) -> str:
    if target.startswith("pending:"):
        peer = target[8:].replace("group_", "群 ").replace("private_", "私聊 ")
        return f"待认领 · {peer}"
    bot, kind, peer = destination(target)
    return f"{'群' if kind == 'group' else '私聊'} {peer} · Bot {bot}"


def source_label(sub: BiliSub) -> str:
    return sub.uname or (f"UID {sub.uid}" if sub.uid > 0 else f"ss{-sub.uid}")


async def source_previews(ids: list[int]) -> dict[int, tuple[str, str]]:
    """从各来源最近的已核实事件中批量提取头像或番剧封面、最新集标题。"""
    if not ids:
        return {}
    latest = (
        await BiliEvent.filter(source_id__in=ids)
        .annotate(last=Max("published"))
        .group_by("source_id", "kind")
        .values_list("last", flat=True)
    )
    if not latest:
        return {}
    events = (
        await BiliEvent.filter(source_id__in=ids, published__in=list(latest))
        .order_by("published", "id")
        .only("source_id", "kind", "payload")
    )
    previews = {}
    for event in events:
        payload = event.payload
        if event.kind == "season":
            cover = payload.get("cover") or (payload.get("images") or [""])[0]
            previews[event.source_id] = (picture(cover), payload.get("title", ""))
        elif avatar := picture(payload.get("avatar")):
            previews[event.source_id] = (avatar, "")
    return previews


def push_tags(sub: BiliSub, row: BiliBinding) -> list[str]:
    """按会话列出已订阅的推送类型和各自的全体提醒。"""
    kinds = {"video": "剧集"} if sub.uid < 0 else UPLOADS
    return [
        label + (" @全体" if row.options.get("at_" + key) else "")
        for key, label in kinds.items()
        if row.options.get(key)
    ]


def is_paused(opts: dict) -> bool:
    """保留旧订阅所有推送开关均关闭时的停用状态。"""
    return bool(opts.get("paused")) or not any(opts.get(key) for key in UPLOADS)


def defaults(src: Source) -> dict:
    """按本次添加的入口确定推送范围，不受同一作者已绑定的房间影响。"""
    if src.kind == "season":
        types = ["video"]
    else:
        live = src.kind == "live"
        types = setting("DEFAULT_LIVE_PUSH_TYPES" if live else "DEFAULT_UP_PUSH_TYPES")
        if not any(key in types for key in UPLOADS):
            types = ["live"] if live else ["dynamic", "video"]
    return {key: key in types for key in UPLOADS}


def instance_active() -> bool:
    """卸载或热重载后，旧任务不能继续以新实例的名义写入。"""
    plugin = nonebot.get_plugin(MODULE)
    return bool(
        plugin
        and vars(plugin.module).get("enabled_profile") is enabled_profile
        and not plugin_host.is_parked(plugin.module_name)
        and plugin.module_name not in plugin_host.stopped
    )


async def enabled_profile():
    profile = await PluginInfo.get_or_none(module_path=__package__)
    if (
        not profile
        or profile.is_delete
        or not profile.load_status
        or not instance_active()
    ):
        return None
    scope = getattr(profile.block_type, "value", profile.block_type)
    return profile if profile.status or scope in ("GROUP", "PRIVATE") else None


async def allowed(target: str) -> bool:
    """主动投递不继承发起管理操作的超级用户豁免。"""
    bot_id, kind, peer = destination(target)
    profile = await enabled_profile()
    if not profile:
        return False
    bot = await BotConsole.get_or_none(bot_id=bot_id)
    if bot and not bot.status:
        return False
    group_id = peer if kind == "group" else None
    group = (
        await GroupConsole.filter(group_id=peer, channel_id=None).first()
        if group_id
        else None
    )
    if group and not group.status:
        return False
    return (
        plugin_policy_service.availability(
            profile,
            bot,
            group,
            bot_id=bot_id,
            platform_scope="qq_client",
            group_id=group_id,
            is_superuser=False,
        )
        is None
    )


async def peers(bot_id: str, mode: str) -> dict[str, str]:
    """一次查询指定账号的完整可选会话，离线时只使用已有的群归属。"""
    destination(f"qq_client:{bot_id}:{mode}:1")
    bot = nonebot.get_bots().get(bot_id)
    group = mode == "group"
    if bot is None and group:
        rows = await BotGroupMembership.filter(
            platform_scope="qq_client", bot_id=bot_id, channel_id=""
        ).only("group_id")
        ids = [row.group_id for row in rows]
        names = dict(
            await GroupConsole.filter(
                group_id__in=list(ids), channel_id=None
            ).values_list("group_id", "group_name")
        )
        return {
            peer: text(names.get(peer), 60)
            for peer in ids
            if re.fullmatch("[1-9][0-9]{0,18}", peer)
        }
    if bot is None or PlatformUtils.get_platform_scope(bot) != "qq_client":
        raise InvalidAction("请先连接对应的 Bot 再选择接收目标。")
    try:
        rows = await asyncio.wait_for(
            bot.get_group_list() if group else bot.get_friend_list(), 10
        )
        choices = {}
        for row in rows:
            peer = str(row["group_id" if group else "user_id"])
            if re.fullmatch("[1-9][0-9]{0,18}", peer):
                name = (
                    row.get("group_name")
                    if group
                    else (row.get("remark") or row.get("nickname"))
                )
                choices[peer] = text(name, 60)
        return choices
    except Exception:
        raise InvalidAction("账号暂时无法核对目标，请稍后重试。") from None


async def check_target(target: str):
    """认领必须核对原会话和所选 Bot 的真实归属。"""
    bot_id, kind, peer = destination(target)
    if not await allowed(target):
        raise InvalidAction("该账号或会话已停用此插件。")
    if peer not in await peers(bot_id, kind):
        raise InvalidAction("未找到该 Bot 的群或好友关系，请先确认目标归属。")


async def migrate():
    """幂等导入旧关系，保留原 ID 和配置，不用旧时间戳推断任何目标已经收件。"""
    marker = {"source_id": 0, "channel": "import_v1"}
    if await BiliCursor.filter(**marker).exists():
        return
    async with write_lock, in_transaction() as db:
        _, first = await BiliCursor.get_or_create(**marker, using_db=db)
        if not first:
            return
        rows = await BiliSubTarget.all().using_db(db).select_related("subscription")
        for old in rows:
            source = old.subscription
            previous = old.target_id
            if not re.fullmatch(r"(?:group|private)_[1-9][0-9]{0,18}", previous):
                previous = f"invalid_{old.id}"
            settings = {}
            for key in UPLOADS:
                settings[key] = getattr(source, f"push_{key}")
                settings["at_" + key] = getattr(source, f"at_all_{key}")
            await BiliBinding.create(
                source_id=source.id,
                target="pending:" + previous,
                generation=secrets.token_hex(16),
                pending=True,
                since=0,
                options=options(
                    settings, source.uid < 0, previous.startswith("private_")
                ),
                using_db=db,
            )


def _updated(row: BiliBinding, changes: dict, season: bool, *, paused=None):
    """保留各通道的时间边界，新增或恢复的推送仅从当前时间开始。"""
    base = {k: v for k, v in row.options.items() if k in FLAGS + RULES}
    opts = options(base | changes, season, ":private:" in row.target)
    was_paused = is_paused(row.options)
    if paused is None:
        paused = was_paused
    if paused:
        opts["paused"] = True
    after = dict(row.options.get("after", {}))
    for key in UPLOADS:
        if opts[key] and (not base.get(key) or (was_paused and not paused)):
            after[key] = int(time.time())
    if after:
        opts["after"] = after
    return opts


async def _save(db, row: BiliBinding, opts: dict, *, claim: str = "") -> bool:
    current = BiliBinding.filter(
        id=row.id, revision=row.revision, generation=row.generation
    ).using_db(db)
    if not claim and opts == row.options:
        if not await current.exists():
            raise InvalidAction(CHANGED)
        return False
    updated = await current.update(
        target=claim or row.target,
        pending=False,
        options=opts,
        since=int(time.time()) if claim else row.since,
        revision=row.revision + 1,
    )
    if not updated:
        raise InvalidAction(CHANGED)
    return True


async def subscribe(
    src: Source, target: str | list[str], settings: dict | None = None
) -> tuple[BiliSub, int]:
    """同一来源、同一会话只增补推送和提醒；多个目标一起提交或回滚。"""
    targets = [target] if isinstance(target, str) else list(dict.fromkeys(target))
    if not 1 <= len(targets) <= 40:
        raise InvalidAction("一次请选择 1 至 40 个接收目标。")
    bot_id, mode, _ = destination(targets[0])
    pending = []
    for item in targets:
        bot, kind, peer = destination(item)
        if (bot, kind) != (bot_id, mode) or not await allowed(item):
            raise InvalidAction("请核对接收账号、会话归属和插件启用状态。")
        pending.append(f"pending:{mode}_{peer}")
    opts = options(
        defaults(src) if settings is None else settings,
        src.uid < 0,
        mode == "private",
    )
    enabled = [k for k in UPLOADS if opts[k]]
    if not enabled:
        raise InvalidAction("请至少选择一种推送内容。")
    for k in UPLOADS:
        if not opts[k]:
            opts["at_" + k] = False
    additions = {k: True for k in enabled}
    additions.update({"at_" + k: True for k in enabled if opts["at_" + k]})
    await migrate()
    count = 0
    async with write_lock, in_transaction() as db:
        if not instance_active():
            raise InvalidAction("插件状态已变化，请刷新后重试。")
        sub, _ = await BiliSub.get_or_create(uid=src.uid, using_db=db)
        if src.room and sub.room_id and sub.room_id != src.room:
            raise InvalidAction("直播间与已保存的房间不一致，请核对账号。")
        if src.room or src.title:
            sub.room_id = src.room or sub.room_id
            sub.uname = src.title or sub.uname
            await sub.save(using_db=db, update_fields=["room_id", "uname"])
        if (
            await BiliBinding.filter(source_id=sub.id, target__in=pending)
            .using_db(db)
            .exists()
        ):
            raise InvalidAction("存在待认领的旧订阅，请先在管理页确认归属。")
        for item in targets:
            row, created = await BiliBinding.get_or_create(
                source_id=sub.id,
                target=item,
                using_db=db,
                defaults={
                    "generation": secrets.token_hex(16),
                    "since": int(time.time()),
                    "options": opts,
                },
            )
            if created or await _save(db, row, _updated(row, additions, src.uid < 0)):
                count += 1
    return sub, count


async def change(row: BiliBinding, changes: dict, *, claim: str = ""):
    """修改选定绑定的订阅设置，认领时限定原会话。"""
    if row.pending != bool(claim):
        raise InvalidAction("请先确认订阅归属。")
    _, kind, peer = destination(claim or row.target)
    if claim:
        if row.target != f"pending:{kind}_{peer}":
            raise InvalidAction("旧订阅只能绑定原会话。")
        await check_target(claim)
    elif not await allowed(row.target):
        raise InvalidAction("该账号或会话已停用此插件。")
    sub = await BiliSub.get(id=row.source_id)
    opts = _updated(row, changes, sub.uid < 0)
    if not claim and not any(opts[k] for k in UPLOADS):
        raise InvalidAction("请保留至少一种推送内容，临时停用请选择「暂停订阅」。")
    try:
        async with write_lock, in_transaction() as db:
            await _save(db, row, opts, claim=claim)
    except IntegrityError:
        raise InvalidAction("该账号下已有此订阅。") from None


async def _cancel_unsubmitted(db, rows: list[BiliBinding], reason: str):
    """撤销选中绑定中尚未提交的消息，不改变等待回执或待核验的记录。"""
    states = ["queued", "claimed", "retry", "blocked"]
    if reason == "removed":
        states.append("failed")
    await (
        BiliDelivery.filter(
            generation__in=[row.generation for row in rows], state__in=states
        )
        .using_db(db)
        .update(state="cancelled", reason=reason, owner="", updated=int(time.time()))
    )


async def pause(rows: list[BiliBinding], paused: bool):
    """按选中修订批量暂停或恢复，不改变原来的推送、过滤和提醒设置。"""
    if any(row.pending for row in rows):
        raise InvalidAction("请先认领旧订阅。")
    if not paused:
        for target in {row.target for row in rows}:
            if not await allowed(target):
                raise InvalidAction("存在已停用的目标，无法恢复订阅。")
    sources = {
        s.id: s for s in await BiliSub.filter(id__in=[r.source_id for r in rows])
    }
    count = 0
    async with write_lock, in_transaction() as db:
        for row in rows:
            sub = sources[row.source_id]
            changes = {}
            if not paused and not any(row.options.get(k) for k in UPLOADS):
                changes = defaults(Source(sub.uid, room=sub.room_id))
            opts = _updated(row, changes, sub.uid < 0, paused=paused)
            count += await _save(db, row, opts)
        if paused:
            await _cancel_unsubmitted(db, rows, "paused")
    return count


async def unsubscribe(rows: list[BiliBinding]):
    """只撤销确认时选定的绑定；已提交且未确认的记录保留以供核对。"""
    async with write_lock, in_transaction() as db:
        for row in rows:
            removed = (
                await BiliBinding.filter(
                    id=row.id,
                    generation=row.generation,
                    revision=row.revision,
                )
                .using_db(db)
                .delete()
            )
            if not removed:
                raise InvalidAction(CHANGED)
        await _cancel_unsubmitted(db, rows, "removed")
        # 最后一个接收方离开后不再续查旧分页。重新订阅时从当前内容建立基线。
        sources = {row.source_id for row in rows}
        active = (
            await BiliBinding.filter(source_id__in=list(sources), pending=False)
            .using_db(db)
            .only("source_id")
        )
        inactive = list(sources.difference(row.source_id for row in active))
        if inactive:
            await BiliCursor.filter(source_id__in=inactive).using_db(db).delete()
            await BiliHint.filter(source_id__in=inactive).using_db(db).delete()
