"""投递状态机：认领后尚可重试，跨过平台提交点后必须核验回执。"""

import asyncio
from datetime import datetime
import re
import secrets
import time

from nonebot.adapters.onebot.v11 import Bot
from nonebot.adapters.onebot.v11.exception import ActionFailed
from nonebot_plugin_alconna import UniMessage
from tortoise.expressions import F
from tortoise.transactions import in_transaction

from zhenxun.services.log import logger
from zhenxun.utils.message import MessageUtils
from zhenxun.utils.platform import PlatformUtils

from .channels import CST
from .config import limit, setting, sleeping
from .data_source import ready_to_deliver
from .ledger import wanted
from .model import BiliBinding, BiliCursor, BiliDelivery, BiliEvent, BiliSub
from .subscriptions import (
    allowed,
    destination,
    enabled_profile,
    instance_active,
    source_label,
    write_lock,
)
from .utils import render, render_digests

_drain = asyncio.Lock()
_PENDING = ("queued", "retry", "blocked")
_MAX_NODES = 50


def receipt_id(result) -> str:
    """只确认 OneBot 的单条有效消息回执，不能把布尔值或空对象当消息号。"""
    ids = getattr(result, "msg_ids", None)
    if not isinstance(ids, list) or len(ids) != 1 or not isinstance(ids[0], dict):
        return ""
    mid = ids[0].get("message_id")
    return (
        str(mid)
        if type(mid) in (int, str) and re.fullmatch(r"-?[1-9][0-9]{0,30}", str(mid))
        else ""
    )


async def prune():
    """分批回收已结束的投递明细，保留事件去重键、人工核验及未决记录。"""
    done = BiliDelivery.filter(
        state__in=["confirmed", "cancelled", "expired"],
        operator="",
        updated__lt=int(time.time()) - 90 * 86400,
    )
    ids = await done.order_by("id").limit(500).values_list("id", flat=True)
    if ids:
        await done.filter(id__in=list(ids)).delete()


async def recover():
    """进程中断时区分提交前超期与提交后未收到确认。"""
    now = int(time.time())
    await BiliDelivery.filter(state="claimed", due__lte=now).update(
        state="retry",
        updated=now,
        owner="",
        reason="interrupted",
    )
    await BiliDelivery.filter(state="submitted", due__lte=now).update(
        state="unknown",
        updated=now,
        owner="",
        reason="no_receipt",
    )


async def _settle(job, state, reason="", receipt=""):
    now = int(time.time())
    delay = 0
    if state == "retry":
        if job.attempts >= 6 and reason not in ("offline", "stale_live", "quiet"):
            state = "failed"
        else:
            delay = min(900, 30 * 2 ** min(5, job.attempts - 1))
    if state == "blocked":
        delay = 300
    if state in ("blocked", "retry") and job.reason.startswith("wake:"):
        reason = job.reason.rpartition(":")[0] + ":" + reason
    await BiliDelivery.filter(id=job.id, state=job.state, owner=job.owner).update(
        state=state,
        reason=reason,
        receipt=receipt,
        updated=now,
        due=now + delay,
        owner="",
    )
    return state


async def can_mention(bot, group_id: str) -> bool:
    """按当前群的实际身份核对全体提醒权限。"""
    try:
        data = await asyncio.wait_for(
            bot.get_group_member_info(
                group_id=int(group_id),
                user_id=int(bot.self_id),
                no_cache=True,
            ),
            5,
        )
        return data["role"] in ("admin", "owner")
    except Exception:
        return False


async def _content(event, sub, cache) -> UniMessage:
    payload = event.payload
    name = payload.get("author") or source_label(sub)
    if event.id not in cache:
        try:
            cache[event.id] = await asyncio.wait_for(
                render(event, name, uid=sub.uid), 18
            )
        except Exception:
            cache[event.id] = None
    return _message(event, name, cache[event.id])


def _message(event, name: str, image: bytes | None, *, digest=False) -> UniMessage:
    """图片与原文链接分段发送，出图失败时用纯文本，不解析正文中的平台控制码。"""
    payload = event.payload
    if image:
        return UniMessage.image(raw=image) + "\n" + payload["url"]
    stamp = (
        datetime.fromtimestamp(event.published, CST).strftime(" · %m-%d %H:%M")
        if digest
        else ""
    )
    lines = [
        f"【{payload['label']}】{name}{stamp}",
        payload.get("title"),
        payload.get("body", "")[: 300 if digest else 900],
        payload["url"],
    ]
    return UniMessage.text("\n".join(filter(None, lines)))


def _eligible(job: BiliDelivery, row: BiliBinding, event: BiliEvent) -> bool:
    return (
        row.generation == job.generation
        and row.target == job.target
        and row.source_id == event.source_id
        and wanted(row, event, replay=bool(job.replay))
    )


def _live_issue(event, cur):
    if not cur or event.key not in cur.anchors:
        return "expired", "ended"
    if (
        cur.state != "live"
        or time.time() - cur.verified > limit("LIVE_INTERVAL", 60, 86400) + 30
    ):
        return "retry", "stale_live"
    return None


async def _prepare(job, cache):
    row = await BiliBinding.get_or_none(id=job.binding_id)
    event = await BiliEvent.get_or_none(id=job.event_id)
    if not row or not event or not _eligible(job, row, event):
        return await _settle(job, "cancelled", "removed")
    bot_id, mode, peer = destination(job.target)
    if not await allowed(job.target):
        return await _settle(job, "blocked", "policy")
    bot = PlatformUtils.resolve_bot(bot_id, "qq_client")
    if not isinstance(bot, Bot) or str(bot.self_id) != bot_id:
        return await _settle(job, "retry", "offline")
    sub = await BiliSub.get(id=row.source_id)
    group = peer if mode == "group" else None
    msg = await _content(event, sub, cache)
    option = "at_" + ("video" if event.kind == "season" else event.kind)
    if (
        group
        and row.options.get(option)
        and setting("ENABLE_AT_ALL")
        and await can_mention(bot, group)
    ):
        msg = UniMessage.at_all() + "\n" + msg

    async with write_lock:
        if not await BiliBinding.filter(
            id=row.id,
            generation=job.generation,
            revision=row.revision,
            target=job.target,
        ).exists():
            return await _settle(job, "retry", "changed")
        if sleeping():
            return await _settle(job, "retry", "quiet")
        if not await allowed(job.target):
            return await _settle(job, "blocked", "policy")
        if event.kind == "live":
            cur = await BiliCursor.get_or_none(source_id=sub.id, channel="live")
            if issue := _live_issue(event, cur):
                return await _settle(job, *issue)
        now = int(time.time())
        if not await BiliDelivery.filter(
            id=job.id, owner=job.owner, state="claimed", due__gt=now
        ).update(
            state="submitted",
            updated=now,
            due=now + 90,
        ):
            return "lost"
        job.state = "submitted"

    return await _settle(job, *await _send(bot, group, peer, msg))


async def _send(bot, group, peer, msg) -> tuple[str, str, str]:
    """单发和合并使用相同的提交边界；不把回执缺失当作可重发。"""
    if not instance_active():
        return "retry", "changed", ""
    if sleeping():
        return "retry", "quiet", ""
    try:
        result = await asyncio.wait_for(
            PlatformUtils.send_message(
                bot,
                user_id=None if group else peer,
                group_id=group,
                message=msg,
            ),
            timeout=35,
        )
    except ActionFailed:
        return "retry", "rejected", ""
    except Exception:
        return "unknown", "no_receipt", ""
    mid = receipt_id(result)
    if not mid:
        return "unknown", "no_receipt", ""
    return "confirmed", "", mid


async def deliver(job: BiliDelivery, cache: dict) -> str:
    now = int(time.time())
    owner = secrets.token_hex(16)
    if not await BiliDelivery.filter(
        id=job.id,
        state__in=_PENDING,
        due__lte=now,
        attempts=job.attempts,
    ).update(
        owner=owner,
        state="claimed",
        updated=now,
        due=now + 90,
        attempts=job.attempts + 1,
    ):
        return "lost"
    job.owner, job.state = owner, "claimed"
    job.attempts += 1
    try:
        return await _prepare(job, cache)
    except Exception as exc:
        logger.warning(f"B站订阅投递 #{job.id} 异常：{type(exc).__name__}")
        if job.state == "submitted":
            return await _settle(job, "unknown", "no_receipt")
        return await _settle(job, "retry", "prepare")


async def _wake_entries(jobs):
    """按当前订阅、过滤及场次复核，失效项留给单条状态机结算。"""
    rows = {
        r.id: r for r in await BiliBinding.filter(id__in=[j.binding_id for j in jobs])
    }
    events = {
        e.id: e for e in await BiliEvent.filter(id__in=[j.event_id for j in jobs])
    }
    sources = {e.source_id for e in events.values()}
    subs = {s.id: s for s in await BiliSub.filter(id__in=list(sources))}
    live = {
        c.source_id: c
        for c in await BiliCursor.filter(channel="live", source_id__in=list(sources))
    }
    pairs = []
    for job in jobs:
        row = rows.get(job.binding_id)
        event = events.get(job.event_id)
        if not row or not event or not _eligible(job, row, event):
            continue
        if event.kind == "live" and _live_issue(event, live.get(event.source_id)):
            continue
        sub = subs.get(event.source_id)
        if sub:
            pairs.append((job, event, sub))
    return pairs


async def _wake_batch(pending):
    """按可发送条数而非队列行数分包，过期场次和撤销项不占名额。"""
    pairs = []
    after = 0
    size = _MAX_NODES + 4
    while len(pairs) < size:
        jobs = await pending.filter(id__gt=after).order_by("id").limit(size)
        if len(jobs) + len(pairs) <= 3:
            return []
        if not jobs:
            break
        pairs.extend(await _wake_entries(jobs))
        if len(jobs) < size:
            break
        after = jobs[-1].id
    if len(pairs) <= 3:
        return []
    # 避免分包最后仅余 1 至 3 条退化成刷屏。
    size = len(pairs)
    if size > _MAX_NODES:
        size = min(_MAX_NODES, size - 4)
    return sorted(pairs[:size], key=lambda p: (p[1].published, p[0].id))


async def _forward(seed, digests: dict) -> tuple[set[int], int]:
    """同一休眠批次和目标共享一条合并转发；提交前后分别原子更新状态。"""
    prefix = seed.reason.rpartition(":")[0] + ":"
    now = int(time.time())
    bot_id, mode, peer = destination(seed.target)
    group = peer if mode == "group" else None
    pending = BiliDelivery.filter(
        target=seed.target,
        reason__startswith=prefix,
        state__in=_PENDING,
        replay="",
        operator="",
        due__lte=now,
    )
    entries = await _wake_batch(pending)
    if not entries:
        return set(), 0
    bot = PlatformUtils.resolve_bot(bot_id, "qq_client")
    missing = [
        (event, source_label(sub), sub.uid)
        for _, event, sub in entries
        if event.id not in digests
    ]
    if (
        missing
        and isinstance(bot, Bot)
        and str(bot.self_id) == bot_id
        and await allowed(seed.target)
    ):
        try:
            digests.update(await asyncio.wait_for(render_digests(missing), 18))
        except Exception as exc:
            logger.warning(f"B站订阅摘要出图失败：{type(exc).__name__}")

    # 下载与出图期间不持有写锁。提交前重新核对可发送条目、直播场次及目标策略。
    async with write_lock, in_transaction() as db:
        now = int(time.time())
        pending = pending.using_db(db)
        entries = await _wake_batch(pending.select_for_update())
        if not entries:
            return set(), 0
        batch = [job for job, _, _ in entries]
        ids = {j.id for j in batch}
        selected = pending.filter(id__in=list(ids))
        if not await allowed(seed.target):
            await selected.update(
                state="blocked", due=now + 300, updated=now, reason=prefix + "policy"
            )
            return ids, 0
        bot = PlatformUtils.resolve_bot(bot_id, "qq_client")
        if not isinstance(bot, Bot) or str(bot.self_id) != bot_id:
            await selected.update(
                state="retry", due=now + 60, updated=now, reason=prefix + "offline"
            )
            return ids, 0
        try:
            nodes = [
                _message(
                    event,
                    event.payload.get("author") or source_label(sub),
                    digests.get(event.id),
                    digest=True,
                )
                for _, event, sub in entries
            ]
            msg = MessageUtils.alc_forward_msg(nodes, bot_id, "B站订阅")
        except Exception as exc:
            logger.warning(f"B站订阅合并转发准备失败：{type(exc).__name__}")
            await selected.update(attempts=F("attempts") + 1)
            for job in batch:
                job.attempts += 1
                await _settle(job, "retry", "prepare")
            return ids, 0
        if not instance_active() or sleeping():
            return ids, 0
        owner = secrets.token_hex(16)
        changed = await selected.update(
            owner=owner,
            state="submitted",
            attempts=F("attempts") + 1,
            updated=now,
            due=now + 90,
        )
        if changed != len(batch):
            raise RuntimeError("合并批次已变化")
    result = await _send(bot, group, peer, msg)
    async with in_transaction():
        for job in batch:
            job.owner, job.state = owner, "submitted"
            job.attempts += 1
            await _settle(job, *result)
    return ids, int(result[0] == "confirmed")


async def drain() -> int:
    """按目标处理休眠首轮积压，日常消息仍按投递限额单发。"""
    if _drain.locked():
        return 0
    async with _drain:
        if not await enabled_profile() or not await ready_to_deliver() or sleeping():
            return 0
        await recover()
        jobs = (
            await BiliDelivery.filter(
                state__in=_PENDING,
                due__lte=int(time.time()),
            )
            .order_by("due", "id")
            .limit(limit("DELIVERY_LIMIT", 1, 40))
        )
        cache = {}
        digests = {}
        sent = 0
        handled = set()
        for job in jobs:
            if sleeping():
                break
            if job.id in handled:
                continue
            if job.reason.startswith("wake:"):
                ids, count = await _forward(job, digests)
                handled.update(ids)
                sent += count
                if job.id in handled:
                    continue
            if await deliver(job, cache) == "confirmed":
                sent += 1
        return sent
