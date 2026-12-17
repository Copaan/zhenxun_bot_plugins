"""按订阅通道独立调度。网络读取在事务之外，所有路径复用同一套入队逻辑。"""

import asyncio
from contextlib import suppress
from datetime import datetime
from hashlib import sha256
import time

from tortoise.functions import Max
from tortoise.transactions import in_transaction

from zhenxun.services.log import logger

from . import app_api, client, ledger
from .auth import accounts, app, app_configured, web
from .channels import Page, Unavailable, live_info, live_start, number, require
from .config import limit, setting, sleep_window, sleeping
from .model import (
    BiliBinding,
    BiliCursor,
    BiliDelivery,
    BiliEvent,
    BiliHint,
    BiliSub,
)
from .network import budget_available, cooldowns, slow_start
from .subscriptions import (
    UPLOADS,
    enabled_profile,
    instance_active,
    is_paused,
    migrate,
    write_lock,
)

_scan = asyncio.Lock()
_broadcast = asyncio.Lock()
_quiet_start: int | None = None


def _identity(data):
    return sha256(str(data["uid"]).encode()).hexdigest()


def _time_factor(now: datetime | None = None) -> float:
    """按本机自然时段返回间隔系数：高峰 1.0、平峰 1.5、夜间低谷 3.0。"""
    current = now or datetime.now()
    minutes = current.hour * 60 + current.minute
    if 60 <= minutes < 450:
        return 3.0
    if 660 <= minutes < 840 or minutes >= 1020 or minutes < 60:
        return 1.0
    return 1.5


async def _activity_tiers(source_ids: list[int], now: int) -> dict[int, float]:
    """按各 UP 最近一次更新距今时间自动分档：7天内 1x、30天内 2x、超过30天 4x。"""
    unique = list(dict.fromkeys(source_ids))
    if not unique:
        return {}
    rows = (
        await BiliEvent.filter(source_id__in=unique)
        .annotate(last=Max("published"))
        .group_by("source_id")
        .values_list("source_id", "last")
    )
    tiers: dict[int, float] = {}
    for sid, last in rows:
        if not last:
            continue
        age = now - int(last)
        if age > 30 * 86400:
            tiers[sid] = 4.0
        elif age > 7 * 86400:
            tiers[sid] = 2.0
        else:
            tiers[sid] = 1.0
    return tiers


def _season_delay(schedule, sid: int, now: int, period: int, factor: float) -> int:
    """结合番剧日历动态调频：开播前后高频盯防，非更新日拉长至 2 小时。"""
    if not schedule or not schedule.verified:
        return min(7200, int(period * factor))
    at = schedule.draft.get(str(sid), 0)
    if at and now < at + 10 < now + 1800:
        return max(30, at + 10 - now)
    if at and at <= now <= at + 1800:
        return 120
    if at and now < at <= now + 86400:
        return min(period, max(120, at + 10 - now))
    return max(period, 7200)


async def _demands() -> dict[int, set[str]]:
    demands = {}
    for sid, opts in await BiliBinding.filter(pending=False).values_list(
        "source_id", "options"
    ):
        if is_paused(opts):
            continue
        kinds = demands.setdefault(sid, set())
        kinds.update(k for k in UPLOADS if opts.get(k))
    return demands


async def _cursors(channel: str, ids, identity="") -> list[BiliCursor]:
    if not ids:
        return []
    rows = await BiliCursor.filter(channel=channel, source_id__in=list(ids))
    indexed = {row.source_id: row for row in rows}
    for sid in ids:
        cur = indexed.get(sid)
        if not cur:
            cur, _ = await BiliCursor.get_or_create(
                channel=channel,
                source_id=sid,
                defaults={"identity": identity},
            )
            rows.append(cur)
        if cur.identity != identity:
            # 更换账号只重新建立对应入口的观察范围，不复用旧账号的游标。
            modified = await BiliCursor.filter(id=cur.id, revision=cur.revision).update(
                revision=cur.revision + 1,
                identity=identity,
                started=0,
                verified=0,
                checked=0,
                due=0,
                anchors=[],
                pins=[],
                draft={},
                failures=0,
                state="initial",
            )
            if modified:
                await cur.refresh_from_db()
        elif identity and cur.state == "login":
            # 已获新的有效授权时只恢复登录失败项，不改变上游拒绝的冷却。
            cur.due = 0
    return rows


async def _error(cur: BiliCursor, error: Exception):
    issue = error if isinstance(error, Unavailable) else Unavailable("schema")
    if issue.reason in ("paused", "verifying"):
        return
    if not isinstance(error, Unavailable):
        logger.warning(
            f"B站订阅 {cur.channel} #{cur.source_id} 检查异常：{type(error).__name__}"
        )
    await ledger.failed(cur, issue)


async def _page(cur: BiliCursor, sub: BiliSub, interval: int) -> int:
    uid = sub.uid
    channel = cur.channel
    if (
        cur.draft.get("cursor")
        and time.time() - cur.draft.get("created", 0) > ledger.DRAFT_TTL
    ):
        cur.draft = {}
    offset = cur.draft.get("cursor", "")
    account = {"web": web, "video": web, "app": app}.get(channel)
    auth = account.current if account else {}
    try:
        if account:
            require(auth and _identity(auth) == cur.identity, "account_changed")
        if channel == "web":
            page = await client.web_dynamics({uid}, offset)
        elif channel == "app":
            from .dynspace import dynspace

            page = await dynspace(uid, offset, auth)
        elif channel == "video":
            page = await client.videos(uid, offset)
        elif channel == app_api.VIDEO:
            page = await app_api.videos(uid, offset)
        else:
            require(channel == "season")
            page = await client.season(-uid)
        if account:
            require(auth is account.current, "account_changed")
        return await ledger.accept(cur, sub, page, interval)
    except Exception as exc:
        if isinstance(exc, Unavailable) and exc.reason == "login" and account:
            account.invalidate(auth)
        await _error(cur, exc)
        return 0


async def _verify(hint, sub, *, prefer_app: bool = False):
    """独立核对 App 线索，单条被删除或核对失败不影响列表继续发现。"""
    try:
        if hint.identity == app_api.VIDEO:
            require(hint.marker.startswith("av:"), "conflict")
            item = await app_api.video_detail(sub.uid, hint.marker)
        else:
            auth = app.current
            require(auth and _identity(auth) == hint.identity, "account_changed")
            require(hint.marker.startswith("dyn:"), "conflict")
            item = await client.detail(sub.uid, hint.marker, prefer_app=prefer_app)
            require(auth is app.current, "account_changed")
        return await ledger.confirm_hint(hint, sub, item)
    except Exception as exc:
        issue = exc if isinstance(exc, Unavailable) else Unavailable("schema")
        if issue.reason in ("paused", "verifying"):
            # Web 详情可能还需 App 核对。等待备用域恢复时不反复请求 Web。
            if issue.wait:
                await BiliHint.filter(id=hint.id, failures=hint.failures).update(
                    due=int(time.time()) + issue.wait,
                )
            return 0
        delay = max(issue.wait, min(21600, 90 * 2 ** min(8, hint.failures)))
        await BiliHint.filter(id=hint.id, failures=hint.failures).update(
            reason=issue.reason,
            failures=hint.failures + 1,
            due=int(time.time()) + delay,
        )
        return 0


async def _pending(sources, ids, identity, now, *, prefer_app: bool = False):
    """按入口限制到期核验量，让动态和投稿分别消化积压。"""
    hints = (
        await BiliHint.filter(identity=identity, source_id__in=ids, due__lte=now)
        .order_by("due", "id")
        .limit(2)
    )
    return [
        _verify(hint, sources[hint.source_id], prefer_app=prefer_app) for hint in hints
    ]


async def _check_feed(cur, sources, delay, space_interval: int = 0):
    old = web.current
    try:
        page = await client.web_dynamics(set(sources), feed=True)
        require(
            old is web.current and _identity(old) == cur.identity, "account_changed"
        )
        return await ledger.accept_feed(
            cur, sources, page, delay, space_interval=space_interval
        )
    except Exception as exc:
        if isinstance(exc, Unavailable) and exc.reason == "login":
            web.invalidate(old)
        await _error(cur, exc)
        return 0


async def _calendar(cur: BiliCursor, seasons: list[BiliCursor], sources: dict):
    now = int(time.time())
    try:
        times = await client.calendar()
        for season in seasons:
            at = times.get(-sources[season.source_id].uid)
            if at and not season.failures:
                await BiliCursor.filter(
                    id=season.id, due__gt=at + 10, revision=season.revision
                ).update(
                    due=at + 10,
                )
        subscribed = {-sources[season.source_id].uid for season in seasons}
        await BiliCursor.filter(id=cur.id).update(
            draft={str(sid): at for sid, at in times.items() if sid in subscribed},
            due=now + 21600,
            checked=now,
            verified=now,
            state="ok",
            failures=0,
        )
    except Exception as exc:
        await _error(cur, exc)


async def scan() -> int:
    """依实际到期时间挑选，批次只影响调度，不截断已发现的内容。"""
    if _scan.locked() or (sleeping() and not setting("COLLECT_DURING_SLEEP")):
        return 0
    async with _scan:
        if not await enabled_profile():
            return 0
        await migrate()
        needs = await _demands()
        if not needs:
            return 0
        sources = {x.id: x for x in await BiliSub.filter(id__in=list(needs))}
        up = {
            s.uid: s for s in sources.values() if s.uid > 0 and "dynamic" in needs[s.id]
        }
        videos = [
            s.id for s in sources.values() if s.uid > 0 and "video" in needs[s.id]
        ]
        seasons = [
            s.id for s in sources.values() if s.uid < 0 and "video" in needs[s.id]
        ]
        period = limit("CHECK_TIME", 1, 1440) * 60
        app_period = limit("APP_INTERVAL", 0, 1440) * 60
        feed_period = limit("FEED_INTERVAL", 0, 86400)
        paused = await cooldowns("api", "app")
        api_cooled = "api" in paused
        app_cooled = "app" in paused
        api_ready = not api_cooled and not web.verifying and budget_available("api")
        app_ready = not app_cooled and budget_available("app")
        api_slow = slow_start("api")
        app_slow = slow_start("app")
        now = int(time.time())
        tf = _time_factor()
        fresh_window = max(int(period * tf * 4), 3600)
        candidates = []
        tasks = []

        # 番剧：Web 番剧 + 日历为主，单次异常时由 client.season 自动降级到 App 番剧。
        episodes = await _cursors("season", seasons) if api_ready else []
        candidates.extend(episodes)

        # 投稿：优先走独立 App 公开投稿域（直接出事件）；
        # App 不可用或单源失败时由 Web WBI 投稿接管。
        app_video_healthy: set[int] = set()
        if videos and app_period and app_configured():
            app_video_cursors = await _cursors(app_api.VIDEO, videos, app_api.VIDEO)
            if app_ready:
                candidates.extend(app_video_cursors)
                tasks.extend(await _pending(sources, videos, app_api.VIDEO, now))
            if not app_cooled:
                app_video_healthy = {
                    c.source_id
                    for c in app_video_cursors
                    if c.verified
                    and c.failures == 0
                    and now - c.verified < fresh_window
                }
        if api_ready and videos and web.current:
            need_web_video = [sid for sid in videos if sid not in app_video_healthy]
            if need_web_video:
                candidates.extend(
                    await _cursors("video", need_web_video, _identity(web.current))
                )

        # 动态：Web 空间 + 关注流为主；
        # Web 未登录、api 冷却或单 UP 空间异常时由 App DynSpace 接管。
        web_healthy: set[int] = set()
        if up and web.current:
            identity = _identity(web.current)
            web_cursors = await _cursors("web", [s.id for s in up.values()], identity)
            if api_ready:
                candidates.extend(web_cursors)
            if not api_cooled:
                web_healthy = {
                    c.source_id
                    for c in web_cursors
                    if c.verified
                    and c.failures == 0
                    and now - c.verified < fresh_window
                }
            if api_ready and not api_slow and feed_period:
                flow = (await _cursors("feed", [0], identity))[0]
                if flow.due <= now:
                    feed_delay = min(1800, int(max(feed_period, 60) * tf))
                    tasks.append(_check_feed(flow, up, feed_delay, period))
        if up and app_period and app.current:
            identity = _identity(app.current)
            all_up_ids = [s.id for s in up.values()]
            fallback_detail = setting("ENABLE_APP_DETAIL_FALLBACK")
            if app_ready:
                need_app_ids = [sid for sid in all_up_ids if sid not in web_healthy]
                if need_app_ids:
                    candidates.extend(await _cursors("app", need_app_ids, identity))
            if (api_ready and not api_slow) or (
                fallback_detail and app_ready and not app_slow
            ):
                tasks.extend(
                    await _pending(
                        sources,
                        all_up_ids,
                        identity,
                        now,
                        prefer_app=not api_ready,
                    )
                )

        schedule = (await _cursors("calendar", [0]))[0] if episodes else None
        if schedule and not api_slow and schedule.due <= now:
            await _calendar(schedule, episodes, sources)
            await schedule.refresh_from_db()
        due = sorted(
            (row for row in candidates if row.due <= now),
            key=lambda row: (row.due != 0, row.checked, row.due, row.id),
        )
        selected = []
        batch_cap = limit("BATCH_SIZE", 1, 32)
        api_taken = 0
        app_taken = 0
        for row in due:
            if len(selected) >= batch_cap:
                break
            is_app = row.channel in ("app", app_api.VIDEO)
            if is_app and app_slow and app_taken >= 1:
                continue
            if not is_app and api_slow and api_taken >= 1:
                continue
            selected.append(row)
            if is_app:
                app_taken += 1
            else:
                api_taken += 1

        tiers = await _activity_tiers(
            [r.source_id for r in selected if r.channel != "season"], now
        )
        for row in selected:
            sub = sources[row.source_id]
            if row.channel == "season":
                delay = _season_delay(schedule, -sub.uid, now, period, tf)
            else:
                base = app_period if row.channel == "app" else period
                tier = tiers.get(row.source_id, 1.0)
                delay = min(14400, int(base * tf * tier))
            tasks.append(_page(row, sub, delay))
        results = await asyncio.gather(*tasks, return_exceptions=True)
        return _counts(results)


def _counts(results):
    for result in results:
        if isinstance(result, Exception):
            logger.warning(f"B站订阅任务未完成：{type(result).__name__}")
    return sum(n for n in results if type(n) is int)


async def _room(cur, sub, row, interval):
    try:
        require(isinstance(row, dict) and row, "missing_room")
        require(number(row.get("uid", sub.uid)) == sub.uid, "wrong_owner")
        rid = number(row.get("room_id"))
        require(not sub.room_id or rid == sub.room_id, "wrong_room")
        state = row.get("live_status")
        require(type(state) is int and state in (0, 1, 2), "live_state")
        start = 0
        if state == 1:
            with suppress(Unavailable):
                start = live_start(row.get("live_time"))
            if start and cur.state == "live" and cur.anchors == [f"live:{rid}:{start}"]:
                await BiliCursor.filter(id=cur.id, revision=cur.revision).update(
                    checked=int(time.time()),
                    verified=int(time.time()),
                    due=int(time.time()) + interval,
                    revision=cur.revision + 1,
                    failures=0,
                )
                return 0
        if state == 1 or cur.anchors:
            _, page = await client.room_info(rid, sub.uid)
            if state == 1 and page.items and page.room == rid:
                item = page.items[0]
                for key, value in live_info(row).items():
                    if not item.payload.get(key) and (
                        key in ("author", "avatar") or item.published == start
                    ):
                        item.payload[key] = value
        else:
            page = Page([], state="loop" if state == 2 else "offline", room=rid)
        return await ledger.accept(cur, sub, page, interval)
    except Exception as exc:
        await _error(cur, exc)
        return 0


async def scan_live() -> int:
    """独立批查在播状态。缺项不算下播，可能换场时单独核实房间。"""
    if _broadcast.locked() or (sleeping() and not setting("COLLECT_DURING_SLEEP")):
        return 0
    async with _broadcast:
        if not await enabled_profile() or await cooldowns("live"):
            return 0
        await migrate()
        live_ids = [k for k, opts in (await _demands()).items() if "live" in opts]
        if not live_ids:
            return 0
        sources = {s.id: s for s in await BiliSub.filter(id__in=live_ids, uid__gt=0)}
        cursors = await _cursors("live", list(sources))
        now = int(time.time())
        due = sorted(
            (c for c in cursors if c.due <= now),
            key=lambda c: (c.due != 0, c.checked, c.id),
        )
        count = 0
        for i in range(0, min(len(due), 100), 25):
            batch = due[i : i + 25]
            try:
                rows = await client.rooms([sources[c.source_id].uid for c in batch])
            except Exception as exc:
                if isinstance(exc, Unavailable) and exc.reason == "network":
                    break
                for cur in batch:
                    await _error(cur, exc)
                break
            live_base = limit("LIVE_INTERVAL", 60, 86400)
            live_idle = min(600, int(live_base * _time_factor()))
            results = await asyncio.gather(
                *(
                    _room(
                        c,
                        sources[c.source_id],
                        rows.get(str(sources[c.source_id].uid)),
                        live_base if c.state == "live" else live_idle,
                    )
                    for c in batch
                ),
                return_exceptions=True,
            )
            count += _counts(results)
        return count


async def ready_to_deliver() -> bool:
    """休眠后等两路首轮检查结束，再一次性圈定待合并的自动投递。"""
    global _quiet_start
    marker = {"source_id": 0, "channel": "sleep"}
    if window := sleep_window():
        start, end = window
        if _quiet_start != start:
            await BiliCursor.update_or_create(
                **marker, defaults={"started": start, "due": end, "state": "quiet"}
            )
            _quiet_start = start
        return False
    if _quiet_start is None:
        pending = await BiliCursor.get_or_none(**marker)
        _quiet_start = pending.started if pending else 0
    if not _quiet_start:
        return True
    if _scan.locked() or _broadcast.locked():
        return False
    await asyncio.gather(scan(), scan_live())
    if (
        _scan.locked()
        or _broadcast.locked()
        or sleeping()
        or not await enabled_profile()
    ):
        return False
    async with write_lock, in_transaction() as db:
        if not instance_active() or sleeping():
            return False
        if (
            await BiliCursor.filter(**marker, started=_quiet_start)
            .using_db(db)
            .delete()
        ):
            await (
                BiliDelivery.filter(
                    state="queued",
                    attempts=0,
                    replay="",
                    operator="",
                    updated__gte=_quiet_start,
                    reason="",
                )
                .using_db(db)
                .update(reason=f"wake:{_quiet_start}:")
            )
    _quiet_start = 0
    return True


async def prioritize(rows: list[BiliBinding]):
    """把选中来源调到下一轮，手工检查不清除冷却或分页断点。"""
    ids = {r.source_id for r in rows if not r.pending and not is_paused(r.options)}
    if ids:
        async with write_lock, in_transaction() as db:
            await (
                BiliCursor.filter(source_id__in=list(ids), failures=0)
                .using_db(db)
                .update(
                    due=0,
                )
            )
    return len(ids)


async def maintain():
    for account in accounts.values():
        try:
            await account.maintain()
        except Unavailable as exc:
            if exc.reason != "paused":
                logger.warning(f"B站订阅 {account.kind} 授权维护未完成：{exc.label}")
        except Exception as exc:
            logger.warning(
                f"B站订阅 {account.kind} 授权维护未完成：{type(exc).__name__}"
            )
