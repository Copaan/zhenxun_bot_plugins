"""在同一事务中确认采集边界、去重事件和各目标的待发送记录。"""

from dataclasses import asdict
import random
import secrets
import time

from tortoise.transactions import in_transaction

from zhenxun.services.log import logger

from . import app_api
from .channels import InvalidAction, Item, Page, Unavailable, require
from .filter import matches
from .model import BiliBinding, BiliCursor, BiliDelivery, BiliEvent, BiliHint, BiliSub
from .subscriptions import allowed, instance_active, is_paused, write_lock

MAX_PAGES = 6
ANCHORS = 32
DRAFT_TTL = 3600
PAGED = ("web", "video", "app", app_api.VIDEO)


def wanted(row: BiliBinding, event: BiliEvent, *, replay=False) -> bool:
    if (
        row.pending
        or row.options.get("paused")
        or not matches(row.options, event.kind, event.payload)
    ):
        return False
    name = "video" if event.kind == "season" else event.kind
    after = row.options.get("after", {}).get(name, 0)
    return replay or event.published >= max(row.since, after)


async def _queue(db, event: BiliEvent, row: BiliBinding, replay="", operator="") -> int:
    if not wanted(row, event, replay=bool(replay)):
        return 0
    _, created = await BiliDelivery.get_or_create(
        event_id=event.id,
        generation=row.generation,
        replay=replay,
        using_db=db,
        defaults={
            "binding_id": row.id,
            "target": row.target,
            "operator": operator,
            "updated": int(time.time()),
        },
    )
    return int(created)


async def _record(db, sub: BiliSub, items: list[Item], started: int, now: int) -> int:
    """跨入口共享内容身份，后加入的入口建基线不能吞掉其他入口的新增。"""
    if not items:
        return 0
    keys = {it.key for it in items}
    existing = {
        event.key: event
        for event in await BiliEvent.filter(
            source_id=sub.id,
            key__in=list(keys),
        )
        .using_db(db)
        .only("id", "key", "baseline", "discovered", "published")
    }
    targets = await BiliBinding.filter(source_id=sub.id, pending=False).using_db(db)
    count = 0
    for item in sorted(items, key=lambda it: it.published):
        require(
            item.uid == sub.uid and item.kind in ("dynamic", "video", "season", "live")
        )
        if item.payload.get("precision") == 60:
            # 分钟内恰好新增或恢复订阅时，必须等精确时间，不能提前排除某个目标。
            bounds = [started] + [
                max(row.since, row.options.get("after", {}).get(item.kind, 0))
                for row in targets
                if row.options.get(item.kind) and not is_paused(row.options)
            ]
            require(
                not any(item.published < t < item.published + 60 for t in bounds),
                "timestamp",
            )
        prior = existing.get(item.key)
        if prior:
            if not (
                started
                and prior.baseline
                and prior.discovered > started
                and item.published >= started
            ):
                continue
            event = await BiliEvent.get(id=prior.id, using_db=db)
            event.baseline = False
            event.payload = item.payload
            event.published = item.published
            await event.save(
                using_db=db, update_fields=["baseline", "payload", "published"]
            )
        else:
            event = await BiliEvent.create(
                source_id=sub.id,
                key=item.key,
                kind=item.kind,
                published=item.published,
                payload=item.payload,
                discovered=now,
                baseline=not started,
                using_db=db,
            )
        existing[item.key] = event
        if started:
            for row in targets:
                count += await _queue(db, event, row)
    # 其他入口的基线不能取消仍需核实的 App 新增线索。
    confirmed = [key for key, event in existing.items() if not event.baseline]
    if confirmed:
        await BiliHint.filter(source_id=sub.id, key__in=confirmed).using_db(db).delete()
    return count


def _join(cursor: BiliCursor, page: Page):
    """扫描整页并跨页寻找旧锚点，命中任一非置顶旧锚点即可衔接。"""
    draft = cursor.draft
    if not page.items:
        if not page.cursor and not draft:
            return list(cursor.anchors), list(cursor.pins), []
        if not draft:
            require(
                cursor.channel in ("video", app_api.VIDEO)
                and not cursor.anchors
                and not cursor.pins,
                "empty",
            )
            return [], [], []
    previous = set(cursor.anchors)
    items = {obj["marker"]: Item(**obj) for obj in draft.get("items", [])}
    for item in page.items:
        if item.marker in items:
            old = items[item.marker]
            require(old.key == item.key and old.published == item.published, "conflict")
        items[item.marker] = item
    ordinary = [it.marker for it in items.values() if not it.pinned]
    pins = [it.marker for it in items.values() if it.pinned]
    matches_at = [i for i, key in enumerate(ordinary) if key in previous]
    # 置顶单独记忆，不能用它在首页提前截断翻页。只有到末页才允许旧记录全部转为置顶。
    need_more = not matches_at if previous else not ordinary
    if (page.cursor and need_more) or (
        previous and not matches_at and previous.isdisjoint(pins)
    ):
        steps = draft.get("steps", [])
        if not page.cursor or page.cursor in steps or len(steps) >= MAX_PAGES - 1:
            raise Unavailable("gap")
        cursor.draft = {
            "items": [asdict(it) for it in items.values()],
            "cursor": page.cursor,
            "steps": [*steps, page.cursor],
            "created": draft.get("created", int(time.time())),
        }
        return None
    anchors = ordinary[:ANCHORS]
    if not cursor.verified:
        return anchors, pins, list(items.values())
    # 已知记录之间也可能插入迟到内容。App 线索无绝对时间，只查已接上的区间。
    seen = previous.union(cursor.pins)
    overlap = matches_at[-1] if matches_at else len(ordinary)
    candidates = []
    for index, marker in enumerate(ordinary):
        item = items[marker]
        if marker not in seen and (
            item.published >= cursor.started or index <= overlap
        ):
            candidates.append(item)
    for marker in pins:
        item = items[marker]
        if marker not in seen and (
            item.kind == "hint" or item.published >= cursor.started
        ):
            candidates.append(item)
    return anchors, pins, candidates


async def _advance(db, cursor, now, delay, **values):
    require(instance_active(), "conflict")
    if delay >= 60:
        span = min(60, delay // 10)
        delay = max(30, delay + random.randint(-span, span))
    updated = (
        await BiliCursor.filter(id=cursor.id, revision=cursor.revision)
        .using_db(db)
        .update(
            checked=now,
            due=now + delay,
            revision=cursor.revision + 1,
            started=cursor.started or (now if values.get("verified") else 0),
            **values,
        )
    )
    if not updated:
        raise Unavailable("conflict")


async def accept(cursor: BiliCursor, sub: BiliSub, page: Page, interval: int) -> int:
    """只在有效结果已落库时更新核实时间。App 动态线索还需详情验证发布时间。"""
    now = int(time.time())
    async with write_lock, in_transaction() as db:
        baseline = not cursor.verified
        channel = cursor.channel
        if channel in PAGED:
            try:
                joined = _join(cursor, page)
            except Unavailable as exc:
                # 带绝对时间的入口在跨度过大或旧动态被删时，
                # 按上次核实时间安全收敛并重置锚点，避免永久分页缺口和反复翻页。
                if (
                    exc.reason != "gap"
                    or channel not in ("web", "video", app_api.VIDEO)
                    or baseline
                    or not cursor.started
                    or not cursor.verified
                ):
                    raise
                merged = {
                    obj["marker"]: Item(**obj) for obj in cursor.draft.get("items", [])
                }
                for it in page.items:
                    merged[it.marker] = it
                all_items = list(merged.values())
                fresh = [it for it in all_items if it.published > cursor.verified]
                anchors = [it.marker for it in all_items if not it.pinned][:ANCHORS]
                pins = [it.marker for it in all_items if it.pinned]
                count = await _record(db, sub, fresh, cursor.started, now)
                await _advance(
                    db,
                    cursor,
                    now,
                    interval,
                    verified=now,
                    anchors=anchors or list(cursor.anchors),
                    pins=pins,
                    draft={},
                    state="ok",
                    failures=0,
                )
                logger.warning(
                    f"B站订阅 {channel} #{sub.uid} 分页跨度较大，已按核实时间自动衔接"
                )
                return count
            if joined is None:
                await _advance(
                    db, cursor, now, 15, draft=cursor.draft, state="paging", failures=0
                )
                return 0
            anchors, pins, items = joined
        else:
            pins = []
            items = page.items
            anchors = [it.marker for it in items][:ANCHORS]
        if channel == "app":
            if not baseline and items:
                known = set(
                    await BiliEvent.filter(
                        source_id=sub.id,
                        key__in=[it.key for it in items],
                        baseline=False,
                    )
                    .using_db(db)
                    .values_list("key", flat=True)
                )
                for hint in reversed(items):
                    require(hint.uid == sub.uid and hint.kind == "hint")
                    if hint.key not in known:
                        await BiliHint.get_or_create(
                            source_id=sub.id,
                            marker=hint.marker,
                            identity=cursor.identity,
                            using_db=db,
                            defaults={"key": hint.key, "started": cursor.started},
                        )
            items = []
        if page.room:
            require(not sub.room_id or page.room == sub.room_id, "wrong_room")
        if items or page.room:
            updates = {}
            if page.room and not sub.room_id:
                updates["room_id"] = page.room
            if items and (name := items[0].payload.get("author")) and name != sub.uname:
                updates["uname"] = name
            if updates:
                await BiliSub.filter(id=sub.id).using_db(db).update(**updates)
        count = await _record(db, sub, items, cursor.started, now)
        await _advance(
            db,
            cursor,
            now,
            interval,
            verified=now,
            anchors=anchors,
            pins=pins,
            draft={},
            state=page.state,
            failures=0,
        )
        return count


async def confirm_hint(hint: BiliHint, sub: BiliSub, item: Item | None) -> int:
    """受限条目只丢弃线索，详情与线索冲突则不提交。"""
    async with write_lock, in_transaction() as db:
        require(instance_active() and hint.source_id == sub.id, "conflict")
        if (
            not await BiliHint.filter(id=hint.id, identity=hint.identity)
            .using_db(db)
            .delete()
        ):
            return 0
        if not item:
            return 0
        require(
            item.marker == hint.marker and item.key == hint.key and item.uid == sub.uid,
            "conflict",
        )
        if item.published + item.payload.get("precision", 1) <= hint.started:
            return 0
        if not sub.uname and (name := item.payload.get("author")):
            await (
                BiliSub.filter(id=sub.id, uname=sub.uname)
                .using_db(db)
                .update(uname=name)
            )
        return await _record(db, sub, [item], hint.started, int(time.time()))


async def accept_feed(
    cursor,
    sources: dict[int, BiliSub],
    page: Page,
    interval: int,
    *,
    space_interval: int = 0,
) -> int:
    """聚合流用于加速并顺延命中 UP 的空间轮询；连续无命中时自动拉长间隔。"""
    now = int(time.time())
    count = 0
    grouped: dict[int, list[Item]] = {}
    for item in page.items:
        grouped.setdefault(item.uid, []).append(item)
    misses = int(cursor.draft.get("misses", 0))
    async with write_lock, in_transaction() as db:
        if page.state == "empty" or not grouped:
            misses = min(misses + 1, 10)
            delay = max(interval, 900) if misses >= 3 else interval
            await _advance(
                db,
                cursor,
                now,
                delay,
                draft={"misses": misses},
                state="empty" if page.state == "empty" else "ok",
                verified=cursor.verified if page.state == "empty" else now,
                failures=0,
            )
            return 0
        hit_ids = []
        for uid, items in grouped.items():
            sub = sources[uid]
            started = cursor.started
            if not started:
                space = await BiliCursor.get_or_none(
                    source_id=sub.id,
                    channel="web",
                    identity=cursor.identity,
                    using_db=db,
                )
                started = space.started if space else 0
            count += await _record(db, sub, items, started, now)
            hit_ids.append(sub.id)
        if hit_ids and space_interval >= 120:
            defer_to = now + space_interval // 2
            await (
                BiliCursor.filter(
                    source_id__in=hit_ids,
                    channel="web",
                    identity=cursor.identity,
                    verified__gt=0,
                    failures=0,
                    due__lt=defer_to,
                )
                .using_db(db)
                .update(due=defer_to)
            )
        await _advance(
            db, cursor, now, interval, draft={}, state="ok", verified=now, failures=0
        )
    return count


async def failed(cursor: BiliCursor, exc: Unavailable):
    """保留最近一次可信时间。分页缺口大幅拉长退避，避免反复翻页冲击上游。"""
    now = int(time.time())
    if exc.reason == "gap":
        delay = max(exc.wait, 21600)
    else:
        delay = max(exc.wait, min(1800, 60 * 2 ** min(cursor.failures, 5)))
    changes = {"draft": {}} if exc.reason in ("gap", "paging") else {}
    await BiliCursor.filter(id=cursor.id, revision=cursor.revision).update(
        checked=now,
        state=exc.reason,
        failures=cursor.failures + 1,
        due=now + delay,
        revision=cursor.revision + 1,
        **changes,
    )


async def restart_boundary(cur_id: int, revision: str, operator: str):
    """仅允许管理员对无法衔接的单个入口重新建基线，不修改其他来源和投递。"""
    cur = await BiliCursor.get_or_none(id=cur_id, state="gap", channel__in=PAGED)
    if not cur or revision != str(cur.revision):
        raise InvalidAction("采集进度已变化，请刷新后核对。")
    changed = await BiliCursor.filter(
        id=cur.id, revision=cur.revision, state="gap"
    ).update(
        started=0,
        verified=0,
        state="initial",
        anchors=[],
        pins=[],
        draft={},
        failures=0,
        due=0,
        revision=cur.revision + 1,
    )
    if not changed:
        raise InvalidAction("采集进度已变化，请刷新后核对。")
    logger.info(f"B站订阅 {operator} 确认重建 {cur.channel} #{cur.source_id} 采集基线")


async def replay(rows: list[BiliBinding], operator: str) -> int:
    """按选定目标补发每个已启用类型的最近一条，未核验或仍待发送的不重复排队。"""
    batch = secrets.token_hex(16)
    count = 0
    for row in rows:
        if row.pending or not await allowed(row.target):
            continue
        async with write_lock, in_transaction() as db:
            if (
                not await BiliBinding.filter(
                    id=row.id,
                    generation=row.generation,
                    revision=row.revision,
                )
                .using_db(db)
                .exists()
            ):
                continue
            for kind in ("dynamic", "video", "season", "live"):
                event = (
                    await BiliEvent.filter(
                        source_id=row.source_id,
                        kind=kind,
                    )
                    .using_db(db)
                    .order_by("-published", "-id")
                    .first()
                )
                if not event or not wanted(row, event, replay=True):
                    continue
                if kind == "live":
                    live = await BiliCursor.get_or_none(
                        source_id=row.source_id, channel="live", using_db=db
                    )
                    if not live or event.key not in live.anchors:
                        continue
                if (
                    await BiliDelivery.filter(
                        event_id=event.id,
                        generation=row.generation,
                        state__in=[
                            "queued",
                            "retry",
                            "unknown",
                            "submitted",
                            "claimed",
                            "failed",
                            "blocked",
                        ],
                    )
                    .using_db(db)
                    .exists()
                ):
                    continue
                count += await _queue(db, event, row, batch, operator)
    return count


async def resolve_delivery(job_id: int, action: str, revision: str, operator: str):
    """只重排明确未送达的记录。回执不明需要人工核对，确认未送达后才允许重排。"""
    states = {
        "retry": (["blocked", "failed", "retry"], "queued", "manual"),
        "received": (["unknown"], "confirmed", "verified"),
        "not_received": (["unknown"], "failed", "not_received"),
    }
    old, state, reason = states[action]
    job = await BiliDelivery.get_or_none(id=job_id, state__in=old)
    if not job or revision != f"{job.state}:{job.attempts}:{job.updated}":
        raise InvalidAction("投递状态已变化，请刷新后核对。")
    async with write_lock:
        if state != "confirmed":
            bound = await BiliBinding.get_or_none(
                id=job.binding_id, generation=job.generation
            )
            if state == "queued":
                if not bound or not await allowed(job.target):
                    raise InvalidAction("原目标已经移除或被停用。")
                if is_paused(bound.options):
                    raise InvalidAction("请先恢复订阅，再重新入队。")
            if not bound:
                state, reason = "cancelled", "removed"
        if not await BiliDelivery.filter(
            id=job_id,
            state=job.state,
            attempts=job.attempts,
            updated=job.updated,
        ).update(
            state=state,
            reason=reason,
            operator=operator,
            due=0,
            updated=int(time.time()),
            owner="",
        ):
            raise InvalidAction("投递状态已变化，请刷新后核对。")
