"""B站订阅管理页。只返回界面所需的文本和操作描述，不向浏览器传递平台凭据。"""

import base64
from collections import defaultdict
from datetime import datetime
import re
import time

from tortoise.expressions import Q, Subquery
from tortoise.functions import Count

from zhenxun.models.group_console import GroupConsole

from . import app_api, editor
from .auth import accounts, app_configured
from .channels import CHANNEL_STATUS, InvalidAction, Unavailable
from .config import (
    limit,
    save_sleep,
    setting,
    sleep_revision,
    sleep_times,
    sleeping,
)
from .data_source import _time_factor, prioritize
from .editor import choice, op
from .filter import FLAGS, RULES
from .ledger import replay, resolve_delivery, restart_boundary
from .model import BiliBinding, BiliCursor, BiliDelivery, BiliEvent, BiliHint, BiliSub
from .network import Cooldown, auth_cooldowns, budget_available, cooldowns, slow_start
from .subscriptions import (
    CHANGED,
    change,
    enabled_profile,
    is_paused,
    migrate,
    pause,
    source_label,
    target_label,
    unsubscribe,
)

SIZE = 10
TABS = {
    "bindings": ("订阅", "名称、UID、群号或 Bot"),
    "accounts": ("登录", ""),
    "sources": ("采集", "搜索名称或 UID"),
    "deliveries": ("投递", "名称、UID、群号或 Bot"),
    "sleep": ("休眠", ""),
}
CHANNEL = {
    "web": "Web 空间",
    "app": "App DynSpace（备源）",
    "video": "Web 投稿（备源）",
    app_api.VIDEO: "App 投稿",
    "live": "直播",
    "season": "番剧",
    "calendar": "番剧日历",
    "feed": "关注流",
}
STATES = {
    "queued": "待发送",
    "claimed": "准备中",
    "submitted": "等待回执",
    "retry": "等待重试",
    "confirmed": "已确认",
    "blocked": "策略暂停",
    "failed": "失败",
    "unknown": "待核验",
    "expired": "已过期",
    "cancelled": "已撤销",
}
REASONS = {
    "policy": "账号、群或插件已禁用",
    "paused": "暂停订阅时撤销",
    "removed": "已退订或推送条件变化",
    "interrupted": "提交前中断",
    "offline": "指定 Bot 未连接",
    "rejected": "平台明确拒绝",
    "prepare": "提交前准备失败",
    "no_receipt": "已提交，未取得有效回执",
    "stale_live": "等待核实直播场次",
    "ended": "直播已结束或换场",
    "changed": "订阅设置变更",
    "quiet": "休眠时段",
    "verified": "人工确认收到",
    "not_received": "人工确认未收到",
    "manual": "手动重排",
}
NEED_CHECK = ("unknown", "failed", "blocked")
IN_QUEUE = ("queued", "claimed", "submitted", "retry")


def _date(value):
    return datetime.fromtimestamp(value).strftime("%m-%d %H:%M") if value else "—"


def _resume_time(wait: int) -> str:
    """以管理页其余时间相同的服务器时区显示可重试时间。"""
    end = datetime.fromtimestamp(int(time.time()) + wait).astimezone()
    return end.strftime("%m-%d %H:%M:%S UTC%z")


def _credentials(waits: dict[str, Cooldown]):
    rows = []
    for kind, account in accounts.items():
        meta = account.status()
        verify = waits.get("verify") if kind == "web" else None
        passport = waits.get("login" if kind == "web" else "tv")
        limits = [item for item in (passport, verify) if item]
        scan_wait = max(passport.wait if passport else 0, meta["start_wait"])
        name = "Web 登录" if kind == "web" else "App 登录"
        desc = "个人空间与关注流" if kind == "web" else "DynSpace 动态对照"
        state = meta["state"]
        label, tone = {
            "missing": ("未登录", "muted"),
            "valid": ("已授权", "good"),
            "expired": ("已失效", "alert"),
            "storage": ("读取失败", "alert"),
            "changed": ("需重新扫码", "warn"),
        }[state]
        if kind == "web":
            hint = "登录后逐个核对空间，关注流仅用于加速，不会自动关注。"
            if state == "valid":
                hint += "关闭页面后仍会定期核验。"
        else:
            hint = "扫码时请核对电视端登录提示。App 投稿、番剧和用户资料无需登录。"
        actions = []
        if meta["available"]:
            login_label = "重新扫码" if state == "valid" else "扫码登录"
            actions.append(
                op(
                    "login",
                    login_label,
                    kind,
                    account.revision,
                    primary=True,
                    retry_after=scan_wait,
                    confirm=(
                        f"开始 {name}？请核对手机上的设备与账号。"
                        "授权不只限于读取动态，确认后将在本机加密保存。"
                    ),
                )
            )
        else:
            label, tone = "暂不可用", "warn"
            hint = "请检查电视端登录组件和客户端配置。Web 登录不受影响。"
        if state == "changed" and meta["available"]:
            hint = "App 客户端已变化，请恢复原配置或重新扫码。"
        if meta["last_issue"] and state == "valid":
            hint += f" 最近核验：{meta['last_issue']}，已保留本机登录。"
            tone = "warn"
        if state != "missing":
            actions.append(
                op(
                    "logout",
                    "清除登录",
                    kind,
                    account.revision,
                    danger=True,
                    confirm=(
                        f"清除 {name} {meta['account']} 的本机凭据？"
                        "此操作不会撤销平台授权。"
                    ),
                )
            )
        facts = [["账号", meta["account"] or "—"]]
        if limits and meta["available"]:
            hint = "B 站要求暂缓请求，倒计时结束后可重试。"
            if state == "valid":
                hint += "已保留本机登录，无需清除。"
            for item in limits:
                prefix = ""
                if len(limits) > 1:
                    prefix = "扫码" if item is passport else "核验"
                facts.append([prefix + "限制来源", item.detail])
                facts.append([prefix + item.label + "至", _resume_time(item.wait)])
        if state == "valid":
            facts.append(["登录时间", _date(meta["authorized_at"])])
            if kind == "web":
                facts.append(["最近核验", _date(meta["verified_at"])])
                actions.append(
                    op(
                        "verify",
                        "核验登录",
                        kind,
                        account.revision,
                        retry_after=max(
                            verify.wait if verify else 0, meta["verify_wait"]
                        ),
                    )
                )
            facts.append(["续期", "自动续期" if meta["refreshable"] else "需扫码"])
            if meta["renewed_at"]:
                facts.append(["最近续期", _date(meta["renewed_at"])])
        if kind == "app" and meta["expires"]:
            facts.append(["到期时间", _date(meta["expires"])])
        if kind == "app" and setting("APP_INTERVAL") > 0:
            fallback = setting("ENABLE_APP_DETAIL_FALLBACK")
            facts.append(["动态详情", "Web 优先，App 备用" if fallback else "仅 Web"])
        rows.append(
            {
                "id": kind,
                "title": name,
                "subtitle": desc,
                "tags": [meta["account"]] if meta["account"] else [],
                "caption": "",
                "state": label,
                "tone": tone,
                "icon": "tv" if kind == "web" else "bot",
                "shade": "sky" if kind == "web" else "rose",
                "hint": hint,
                "facts": facts,
                "actions": actions,
            }
        )
    return rows


def _sleep_settings():
    """管理此插件下所有 Bot 和会话共用的休眠时间。"""
    enabled = setting("ENABLE_SLEEP_MODE")
    start, end = sleep_times()
    local = datetime.now().astimezone()
    offset = local.strftime("%z")
    invalid = not start or start == end
    active = sleeping()
    state = "休眠中" if active else "已启用" if enabled else "已关闭"
    return {
        "id": "sleep",
        "title": "定时休眠",
        "subtitle": "全部 Bot 和会话",
        "tags": [],
        "caption": "" if invalid else f"{start} - {end}",
        "state": "时间无效" if invalid else state,
        "tone": "warn" if active or invalid else "good" if enabled else "muted",
        "icon": "clock",
        "shade": "lilac",
        "hint": "按真寻所在设备的本地时间执行，支持跨午夜。休眠期间不发消息。",
        "facts": [["本机时间", f"{local:%H:%M} (UTC{offset[:3]}:{offset[3:]})"]],
        "form": op(
            "save_sleep",
            "保存休眠设置",
            "sleep",
            sleep_revision(),
            fields=[
                editor.field(
                    "start",
                    "开始时间",
                    start,
                    placeholder="23:00",
                    limit=5,
                    required=True,
                ),
                editor.field(
                    "end", "结束时间", end, placeholder="07:30", limit=5, required=True
                ),
                editor.field("enabled", "启用定时休眠", enabled, "switch"),
                editor.field(
                    "collect",
                    "休眠期间继续采集",
                    setting("COLLECT_DURING_SLEEP"),
                    "switch",
                    requires="enabled",
                ),
            ],
            note="格式 HH:MM。休眠结束后，同一 Bot 在同一会话首轮超过 3 条时"
            "合并转发，不另发 @全体。",
        ),
        "actions": [],
    }


def _source(cur, sub, waiting, standby: set[tuple[int, str]]):
    kind = CHANNEL[cur.channel]
    state = CHANNEL_STATUS.get(cur.state, "暂不可用")
    tone = "warn" if cur.failures else "good" if cur.verified else "info"
    actions = []
    hint = "检查失败不会覆盖上次已核实的进度。" if cur.failures else ""
    if cur.state == "paging" and not cur.failures:
        state = "续查分页"
    interval = {
        "app": "APP_INTERVAL",
        app_api.VIDEO: "APP_INTERVAL",
        "feed": "FEED_INTERVAL",
    }.get(cur.channel)
    if interval and setting(interval) <= 0:
        state, tone = "已关闭", "muted"
    elif cur.channel == app_api.VIDEO and not app_configured():
        state, tone = "签名不可用", "warn"
    elif (
        cur.channel in ("web", "video", "feed", "app")
        and not accounts["app" if cur.channel == "app" else "web"].current
    ):
        state, tone = "需登录", "warn"
    elif (cur.source_id, cur.channel) in standby and not cur.failures:
        state, tone = "备源待命", "info"
        hint = (
            "Web 主源运行正常，备源待命中；主源异常或冷却时自动接管。"
            if cur.channel == "app"
            else "App 投稿主源运行正常，Web 备源待命中；主源异常或关闭时自动接管。"
        )
    elif cur.channel == "feed" and cur.state == "empty" and not cur.failures:
        tone = "info"
        hint = "本次关注流为空，保留上次核实时间，按正常间隔再查。"
    elif sub and cur.state == "gap":
        tone = "warn"
        hint = "未接上旧进度，保留原边界重试。仅在接受可能漏推时重建基线。"
        if cur.channel == "web":
            hint += "完整单页中晚于上次核实的新动态仍会按订阅设置处理。"
        actions.append(
            op(
                "rebase",
                "重建基线",
                cur.id,
                cur.revision,
                danger=True,
                confirm=f"为 {source_label(sub)} 的{kind}重新建立基线？"
                "该来源的所有目标都会跳过缺口，下一次成功读取的历史内容不再自动推送。"
                "其他入口和已入队消息不受影响。",
            )
        )
    reasons = (
        waiting.get((cur.source_id, cur.identity), {})
        if cur.channel in ("app", app_api.VIDEO)
        else {}
    )
    count = sum(reasons.values())
    if count and state == "已核实":
        state, tone = "待核详情", "warn"
        hints = [
            f"{CHANNEL_STATUS.get(k, '待核实')} {v} 条" for k, v in reasons.items() if k
        ]
        hint = "详情核对：" + "、".join(hints) if hints else "核实发布时间后再入队。"
    return {
        "id": str(cur.id),
        "title": source_label(sub) if sub else kind,
        "subtitle": kind if sub else "账号级检查",
        "tags": [f"失败 {cur.failures} 次"] if cur.failures else [],
        "caption": _date(cur.checked),
        "state": state,
        "tone": tone,
        "icon": "chart",
        "shade": "mint",
        "facts": [
            ["上次检查", _date(cur.checked)],
            ["上次核实", _date(cur.verified)],
            ["下次计划", _date(cur.due)],
            ["连续失败", str(cur.failures)],
            ["待核对详情", str(count)],
        ],
        "hint": hint,
        "actions": actions,
    }


def _delivery(job, event):
    args = (job.id, f"{job.state}:{job.attempts}:{job.updated}")
    actions = []
    target = target_label(job.target)
    name = (
        event.payload.get("title")
        or event.payload.get("body")
        or event.payload.get("author")
        or event.key
    )[:70]
    hint = REASONS.get(job.reason.rsplit(":", 1)[-1], "")
    if job.state == "unknown":
        hint = "已提交但回执不明，系统不会自动重发。请先在接收会话中核对。"
        actions = [
            op(
                "received",
                "已收到",
                *args,
                primary=True,
                confirm=f"确认 {target} 已收到这条消息？",
            ),
            op(
                "not_received",
                "未收到",
                *args,
                confirm=f"确认 {target} 未收到？标记后仍需手动重排。",
            ),
        ]
    elif job.state in ("failed", "retry", "blocked"):
        actions.append(
            op(
                "retry",
                "重新入队",
                *args,
                primary=True,
                confirm=f"重新向 {target} 投递该消息？",
            )
        )
    tone = (
        "good"
        if job.state == "confirmed"
        else "alert"
        if job.state in NEED_CHECK
        else "info"
        if job.state in IN_QUEUE
        else "muted"
    )
    return {
        "id": str(job.id),
        "title": name,
        "subtitle": target,
        "tags": [event.payload["label"]],
        "caption": _date(job.updated),
        "state": STATES[job.state],
        "tone": tone,
        "icon": "msg",
        "shade": "rose",
        "hint": hint,
        "actions": actions,
        "facts": [
            ["内容标识", event.key],
            ["接收目标", target],
            ["来源", "手动补发" if job.replay else "订阅更新"],
            ["发布时间", _date(event.published)],
            ["上次处理", _date(job.updated)],
            ["处理次数", str(job.attempts)],
            ["回执编号", job.receipt or "—"],
        ],
    }


async def _page(query, page):
    count = await query.count()
    page = max(1, min(page, (count + SIZE - 1) // SIZE))
    return await query.offset((page - 1) * SIZE).limit(SIZE), page, count


async def _facets(params):
    """只列出已有订阅的账号和群，按群号精确筛选。"""
    targets = await BiliBinding.all().distinct().values_list("target")
    bots, groups = set(), set()
    for (target,) in targets:
        if target.startswith("pending:group_") and not params.get("by_bot"):
            groups.add(target.removeprefix("pending:group_"))
        elif not target.startswith("pending:"):
            _, bot, mode, peer = target.split(":")
            bots.add(bot)
            if mode == "group" and (
                not params.get("by_bot") or bot == params["by_bot"]
            ):
                groups.add(peer)
    ids = sorted(groups)[:1000]
    names = dict(
        await GroupConsole.filter(group_id__in=ids, channel_id=None).values_list(
            "group_id", "group_name"
        )
    )
    return [
        {
            "key": "bot",
            "label": "全部机器人",
            "choices": [choice(k, f"Bot {k}") for k in sorted(bots)],
        },
        {
            "key": "group",
            "depends": "bot",
            "label": "全部群聊",
            "choices": [
                choice(k, f"{names[k][:36]} · {k}" if names.get(k) else k) for k in ids
            ],
            "custom": len(groups) > len(ids),
        },
        {
            "key": "type",
            "label": "全部类型",
            "choices": [
                choice("up", "UP 主"),
                choice("live", "直播"),
                choice("season", "番剧"),
                choice("paused", "已暂停"),
            ],
        },
    ]


async def _bindings(query, params, page):
    bot = params.get("by_bot")
    group = params.get("by_group")
    kind = params.get("by_type")
    if bot:
        query = query.filter(target__startswith=f"qq_client:{bot}:")
    if group:
        query = query.filter(
            Q(target__endswith=f":group:{group}") | Q(target=f"pending:group_{group}")
        )
    if kind in ("up", "season", "live"):
        sources = (
            BiliSub.filter(uid__lt=0) if kind == "season" else BiliSub.filter(uid__gt=0)
        )
        query = query.filter(source_id__in=Subquery(sources.values("id")))
    query = query.order_by("-pending", "-id")
    if kind not in ("up", "live", "paused"):
        return await _page(query, page)
    # 三种数据库的 JSON 过滤语义不同，仅在筛选类型时读取开关。
    ids = []
    for key, opts in await query.values_list("id", "options"):
        if kind == "up":
            matches = opts.get("dynamic") or opts.get("video")
        elif kind == "live":
            matches = opts.get("live")
        else:
            matches = is_paused(opts)
        if matches:
            ids.append(key)
    count = len(ids)
    page = max(1, min(page, (count + SIZE - 1) // SIZE))
    entries = await query.filter(id__in=ids[(page - 1) * SIZE : page * SIZE])
    return entries, page, count


async def _rows(tab, page, q, flag, bots, params, *, enabled):
    if tab == "accounts":
        return _credentials(auth_cooldowns("login", "tv", "verify")), 1, 2
    if tab == "sleep":
        return [_sleep_settings()], 1, 1
    match = BiliSub.filter(uname__icontains=q)
    if ident := re.fullmatch(r"(?i)(?:ss|uid)?\s*([0-9]{1,18})", q):
        n = int(ident[1])
        match = BiliSub.filter(
            Q(uname__icontains=q) | Q(uid__in=[n, -n]) | Q(room_id=n)
        )
    ids = Subquery(match.values("id"))
    if tab == "deliveries":
        query = BiliDelivery.all()
        if flag in ("issues", "queued"):
            query = query.filter(state__in=NEED_CHECK if flag == "issues" else IN_QUEUE)
        if q:
            events = BiliEvent.filter(source_id__in=ids).values("id")
            query = query.filter(
                Q(event_id__in=Subquery(events)) | Q(target__icontains=q)
            )
        jobs, page, count = await _page(query.order_by("-updated", "-id"), page)
        events = {
            e.id: e for e in await BiliEvent.filter(id__in=[j.event_id for j in jobs])
        }
        return (
            [_delivery(j, events[j.event_id]) for j in jobs if j.event_id in events],
            page,
            count,
        )
    if tab == "bindings":
        query = BiliBinding.all()
        if flag == "pending":
            query = query.filter(pending=True)
        if q:
            query = query.filter(Q(source_id__in=ids) | Q(target__icontains=q))
        entries, page, count = await _bindings(query, params, page)
    else:
        active = BiliBinding.filter(pending=False).values("source_id")
        query = BiliCursor.filter(
            Q(source_id=0) | Q(source_id__in=Subquery(active)),
            channel__in=list(CHANNEL),
        )
        if q:
            query = query.filter(source_id__in=ids)
        entries, page, count = await _page(
            query.order_by("-failures", "-checked", "id"), page
        )
    subs = {
        s.id: s for s in await BiliSub.filter(id__in=[row.source_id for row in entries])
    }
    if tab == "bindings":
        active = {
            r.source_id
            for r in entries
            if enabled and not r.pending and not is_paused(r.options)
        }
        images = await editor.binding_images(subs, active)
        return (
            [
                editor.binding(r, sub, bots, images.get(sub.uid, ""))
                for r in entries
                if (sub := subs.get(r.source_id))
            ],
            page,
            count,
        )
    app_ids = [r.source_id for r in entries if r.channel in ("app", app_api.VIDEO)]
    waiting = defaultdict(dict)
    if app_ids:
        fields = ("source_id", "identity", "reason")
        grouped = BiliHint.filter(source_id__in=app_ids).annotate(amount=Count("id"))
        for sid, identity, reason, n in await grouped.group_by(*fields).values_list(
            *fields, "amount"
        ):
            waiting[sid, identity][reason] = n
    standby: set[tuple[int, str]] = set()
    backup_ids = list(
        {r.source_id for r in entries if r.channel in ("app", "video") and r.source_id}
    )
    if backup_ids:
        now = int(time.time())
        period = limit("CHECK_TIME", 1, 1440) * 60
        fresh_window = max(int(period * _time_factor() * 4), 3600)
        primaries = await BiliCursor.filter(
            source_id__in=backup_ids, channel__in=["web", app_api.VIDEO]
        ).only("source_id", "channel", "verified", "failures")
        for p in primaries:
            if not p.verified or p.failures or now - p.verified >= fresh_window:
                continue
            if p.channel == "web" and accounts["web"].current:
                standby.add((p.source_id, "app"))
            elif (
                p.channel == app_api.VIDEO
                and setting("APP_INTERVAL") > 0
                and app_configured()
            ):
                standby.add((p.source_id, "video"))
    return (
        [_source(r, subs.get(r.source_id), waiting, standby) for r in entries],
        page,
        count,
    )


def _metric(label, value, tab, icon, shade, flag=""):
    return {
        "label": label,
        "value": value,
        "tab": tab,
        "icon": icon,
        "shade": shade,
        "filter": flag,
    }


async def panel(params: dict, session: str):
    """按页读取订阅、授权状态、采集进度和可靠投递记录。"""
    enabled = await enabled_profile()
    if enabled:
        await migrate()
    bots = await editor.bots()
    tab = params.get("tab") or "bindings"
    if tab not in TABS:
        return {"error": "未知页面。"}
    page = params.get("page", "1")
    rows, page, total = await _rows(
        tab,
        int(page) if re.fullmatch("[0-9]{1,7}", page) else 1,
        params.get("q", "").strip(),
        params.get("filter", ""),
        bots,
        params,
        enabled=bool(enabled),
    )
    pending = await BiliBinding.filter(pending=True).count()
    queued = await BiliDelivery.filter(state__in=IN_QUEUE).count()
    issues = await BiliDelivery.filter(state__in=NEED_CHECK).count()
    valid = sum(bool(account.current) for account in accounts.values())
    notices = []
    if sleeping():
        notices.append(
            "休眠中，仅暂停发送。"
            if setting("COLLECT_DURING_SLEEP")
            else "休眠中，暂停采集与发送。"
        )
    if not accounts["web"].current:
        notices.append("登录 Web 后可核对空间动态并启用关注流。")
    if tab == "sources":
        domains = {"api": "Web API", "app": "App", "live": "直播"}
        waits = await cooldowns(*domains)
        for group, pause in waits.items():
            notices.append(
                f"{domains[group]} 采集暂缓至 {_resume_time(pause.wait)}"
                f"（{pause.label} · {pause.detail}）。"
            )
        for group in ("api", "app"):
            if group in waits:
                continue
            if slow_start(group):
                notices.append(f"{domains[group]} 冷却恢复探路中，每轮仅放行 1 条。")
            elif not budget_available(group):
                notices.append(f"{domains[group]} 已达本轮速率上限，剩余任务自动顺延。")
        if "api" not in waits and accounts["web"].verifying:
            notices.append("正在核验 Web 登录，同域采集暂缓。")

    return {
        "badge": "OneBot V11",
        "banner": " ".join(notices),
        "stats": [
            _metric(
                "订阅目标", await BiliBinding.all().count(), "bindings", "tv", "sky"
            ),
            _metric("已登录", f"{valid} / 2", "accounts", "people", "mint"),
            _metric("待投递", queued, "deliveries", "clock", "gold", "queued"),
            _metric("需核对", issues, "deliveries", "warn", "rose", "issues"),
        ],
        "sections": [
            {"key": k, "name": n, "placeholder": p} for k, (n, p) in TABS.items()
        ],
        "filters": [{"key": "pending", "name": f"待认领 {pending}"}]
        if pending and tab == "bindings"
        else [],
        "tab": tab,
        "rows": rows,
        "page": page,
        "total": total,
        "size": SIZE,
        "create": editor.create(),
        "facets": await _facets(params) if tab == "bindings" else [],
        "bulk": [
            op("pause", "暂停", confirm=editor.PAUSE_NOTE),
            op("resume", "恢复"),
            op(
                "remove",
                "删除",
                danger=True,
                confirm="将撤销所选订阅及尚未提交的消息，此操作无法撤销。",
            ),
        ]
        if tab == "bindings"
        else [],
    }


async def _bulk(action, tokens):
    """仅以明确选中且修订一致的绑定为单位执行批量操作。"""
    if not isinstance(tokens, list) or not 1 <= len(tokens) <= 40:
        raise InvalidAction("每次请选择 1 至 40 条订阅。")
    wanted = {}
    for token in tokens:
        if not isinstance(token, str) or not re.fullmatch(
            "[a-f0-9]{32}:[0-9]{1,10}", token
        ):
            raise InvalidAction("请重新选择订阅。")
        key, revision = token.split(":")
        wanted[key] = int(revision)
    rows = await BiliBinding.filter(generation__in=list(wanted))
    if len(rows) != len(tokens) or any(
        r.revision != wanted[r.generation] for r in rows
    ):
        raise InvalidAction(CHANGED)
    if action == "remove":
        await unsubscribe(rows)
        return {"message": f"已删除 {len(rows)} 条订阅。"}
    paused = action == "pause"
    count = await pause(rows, paused)
    label = "暂停" if paused else "恢复"
    return {"message": f"已{label} {count} 条订阅。"}


async def _execute(params, session):
    op = params.get("action")
    ref = params.get("ref", "")
    revision = params.get("revision", "")
    fields = params.get("fields", {})
    if op == "save_sleep" and ref == "sleep":
        save_sleep(fields, revision)
        return {"message": "已保存休眠设置。"}
    if op in ("identify", "pick", "targets", "add"):
        return await editor.edit(op, ref, fields, session)
    if op in ("pause", "resume", "remove") and not ref and set(fields) == {"selection"}:
        return await _bulk(op, fields["selection"])
    if op in ("login", "poll", "cancel", "logout", "verify") and ref in accounts:
        account = accounts[ref]
        nonce = params.get("nonce", "")
        if op == "cancel":
            account.cancel(session, nonce)
            return {"state": "expired"}
        if op == "poll":
            return await account.poll(
                session, nonce, manual=fields.get("manual") is True
            )
        if account.revision != revision:
            raise InvalidAction("登录信息已变化，请刷新后再操作。")
        if op == "verify":
            await account.verify()
            return {"message": "已核验，Web 登录有效。"}
        if op == "logout":
            account.clear()
            return {"message": "已清除本机登录。"}
        nonce, png, ttl = await account.start(session)
        return {
            "qr": {
                "nonce": nonce,
                "image": base64.b64encode(png).decode("ascii"),
                "ttl": ttl,
                "poll": "poll",
                "cancel": "cancel",
                "recheck": True,
                "title": "Web 登录" if ref == "web" else "App 登录",
                "note": (
                    "请用哔哩哔哩扫码，勿转发二维码。若提示异地登录，"
                    "请核对账号、设备和服务器所在地，确认是本人操作再继续。"
                )
                if ref == "web"
                else (
                    "请用哔哩哔哩扫码，勿转发二维码。"
                    "请核对电视端登录的账号和设备，确认是本人操作再继续。"
                ),
            }
        }
    if op in ("retry", "received", "not_received") and re.fullmatch(
        "[1-9][0-9]{0,9}", ref
    ):
        await resolve_delivery(int(ref), op, revision, "web:" + session[:16])
        return {"message": "投递状态已更新。"}
    if op == "rebase" and re.fullmatch("[1-9][0-9]{0,9}", ref):
        await restart_boundary(int(ref), revision, "web:" + session[:16])
        return {"message": "已安排重新建立基线。"}
    if op not in ("remove", "claim", "save", "check", "replay", "pause", "resume"):
        raise InvalidAction("不支持的操作。")
    row = await BiliBinding.get_or_none(generation=ref)
    if not row or revision != str(row.revision):
        raise InvalidAction(CHANGED)
    if op == "remove":
        await unsubscribe([row])
        return {"message": "已移除订阅。", "tab": "bindings"}
    if op in ("pause", "resume"):
        await pause([row], op == "pause")
        return {"message": "订阅已暂停。" if op == "pause" else "订阅已恢复。"}
    if op == "claim" and row.pending and set(fields) == {"bot"}:
        target = f"qq_client:{fields['bot']}:" + row.target[8:].replace("_", ":")
        await change(row, {}, claim=target)
        return {"message": "已认领旧订阅。", "tab": "bindings"}
    if row.pending:
        raise InvalidAction("请先认领旧订阅。")
    if op == "save" and fields and not fields.keys() - set(FLAGS + RULES):
        await change(row, fields)
        return {"message": "订阅设置已保存。"}
    if is_paused(row.options):
        raise InvalidAction("请先恢复订阅。")
    if op == "check":
        await prioritize([row])
        return {"message": "已安排下一轮核对，休眠和上游冷却仍然有效。"}
    if op == "replay":
        count = await replay([row], "web:" + session[:16])
        return {
            "message": f"已补发入队 {count} 条。"
            if count
            else "暂无可补发内容，请核对投递记录和采集状态。"
        }
    raise InvalidAction("请检查提交内容。")


async def action(params: dict, session: str):
    """校验管理操作可用性，错误不透传上游响应。"""
    try:
        if not await enabled_profile():
            raise InvalidAction("插件已停用。")
        return await _execute(params, session)
    except InvalidAction as exc:
        return {"error": str(exc)}
    except Unavailable as exc:
        return {"error": exc.label + "，请稍后再试。"}
