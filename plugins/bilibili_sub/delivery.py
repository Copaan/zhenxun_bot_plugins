"""投递状态机：认领后尚可重试，跨过平台提交点后必须核验回执。"""

import asyncio
import re
import secrets
import time

from nonebot.adapters.onebot.v11 import Bot
from nonebot.adapters.onebot.v11.exception import ActionFailed
from nonebot_plugin_alconna import UniMessage

from zhenxun.services.log import logger
from zhenxun.utils.platform import PlatformUtils

from .config import limit, setting, sleeping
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
from .utils import render

_drain = asyncio.Lock()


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
            cache[event.id] = await asyncio.wait_for(render(event, name), 18)
        except Exception:
            cache[event.id] = None
    if cached := cache[event.id]:
        return UniMessage.image(raw=cached) + "\n" + payload["url"]
    lines = [
        f"【{payload['label']}】{name}",
        payload.get("title"),
        payload.get("body", "")[:900],
        payload["url"],
    ]
    return UniMessage.text("\n".join(filter(None, lines)))


async def _prepare(job, cache):
    row = await BiliBinding.get_or_none(
        id=job.binding_id, generation=job.generation, target=job.target
    )
    event = await BiliEvent.get_or_none(id=job.event_id)
    if (
        not row
        or not event
        or row.source_id != event.source_id
        or not wanted(row, event, replay=bool(job.replay))
    ):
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
            if not cur or event.key not in cur.anchors:
                return await _settle(job, "expired", "ended")
            if (
                cur.state != "live"
                or time.time() - cur.verified > limit("LIVE_INTERVAL", 60, 86400) + 30
            ):
                return await _settle(job, "retry", "stale_live")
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

    if not instance_active():
        return await _settle(job, "retry", "changed")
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
        return await _settle(job, "retry", "rejected")
    except Exception:
        return await _settle(job, "unknown", "no_receipt")
    mid = receipt_id(result)
    if not mid:
        return await _settle(job, "unknown", "no_receipt")
    return await _settle(job, "confirmed", receipt=mid)


async def deliver(job: BiliDelivery, cache: dict) -> str:
    now = int(time.time())
    owner = secrets.token_hex(16)
    if not await BiliDelivery.filter(
        id=job.id,
        state__in=["queued", "retry", "blocked"],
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


async def drain() -> int:
    """只限制出队次数，处理不完的保留到下轮。"""
    if _drain.locked() or sleeping():
        return 0
    async with _drain:
        if not await enabled_profile():
            return 0
        await recover()
        jobs = (
            await BiliDelivery.filter(
                state__in=["queued", "retry", "blocked"],
                due__lte=int(time.time()),
            )
            .order_by("due", "id")
            .limit(limit("DELIVERY_LIMIT", 1, 40))
        )
        cache = {}
        sent = 0
        for job in jobs:
            if sleeping():
                break
            if await deliver(job, cache) == "confirmed":
                sent += 1
        return sent
