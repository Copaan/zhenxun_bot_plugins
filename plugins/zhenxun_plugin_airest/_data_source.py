from __future__ import annotations

from datetime import datetime, timedelta, timezone
import random
from statistics import median
import time
from typing import Any

from zhenxun import ui
from zhenxun.configs.config import BotConfig
from zhenxun.services.help_service import is_night_mode

from ._providers import ProviderRawData, ResetEvent, fetch_all_providers, parse_iso_utc
from .config import (
    TEMPLATE_PATH,
    get_cache_ttl,
    get_custom_figure_dir,
    get_recent_window,
)

CN_TZ = timezone(timedelta(hours=8))
WEEKDAYS_CN = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")

RESET_TYPE_LABEL = {
    "regular": "常规重置",
    "banked": "备用重置券",
    "scheduled": "预告重置",
    "partial": "部分重置",
    "policy": "额度调整",
}

PROVIDER_ACCENT = {
    "gpt": {"badge": "CODEX", "accent": "gpt"},
    "claude": {"badge": "CLAUDE", "accent": "claude"},
    "antigravity": {"badge": "AGY", "accent": "agy"},
}


def _fmt_duration(days: float) -> str:
    """将天数格式化为直观的中文时长"""
    if days < 0:
        return "刚刚"
    if days < 1 / 24:
        minutes = max(1, round(days * 24 * 60))
        return f"{minutes} 分钟"
    if days < 1.0:
        hours = max(1, round(days * 24))
        return f"{hours} 小时"
    if days < 10.0:
        return f"{days:.1f} 天"
    return f"{round(days)} 天"


def _fmt_days_short(days: float) -> str:
    """用于标签与胶囊的紧凑天数显示"""
    if days < 1.0:
        return f"{max(1, round(days * 24))}h"
    if days < 10.0:
        return f"{days:.1f}d"
    return f"{round(days)}d"


def _fmt_cn_dt(dt: datetime, *, with_year: bool = False) -> str:
    local = dt.astimezone(CN_TZ)
    return (
        local.strftime("%Y-%m-%d %H:%M") if with_year else local.strftime("%m-%d %H:%M")
    )


def _fmt_cn_date(dt: datetime) -> str:
    local = dt.astimezone(CN_TZ)
    return f"{local.month}月{local.day}日"


def _extract_scheduled_text(scheduled: dict[str, Any] | None) -> str | None:
    if not isinstance(scheduled, dict):
        return None
    target = (
        scheduled.get("scheduled_for")
        or scheduled.get("scheduled_at")
        or scheduled.get("effective_at")
        or scheduled.get("announced_at")
    )
    dt = parse_iso_utc(target) if isinstance(target, str) else None
    note = str(scheduled.get("text") or scheduled.get("note") or "").strip()
    if dt:
        return f"预告时间 {_fmt_cn_dt(dt)}"
    if note:
        return note[:60]
    return "官方已发布重置预告"


def _extract_watch_text(watch: dict[str, Any] | None) -> str | None:
    if not isinstance(watch, dict):
        return None
    note = str(
        watch.get("text") or watch.get("note") or watch.get("reason") or ""
    ).strip()
    if note:
        return note[:60]
    return "检测到官方暗示信号，近期可能触发重置"


def _compute_gaps(
    events: list[ResetEvent],
) -> list[tuple[datetime, ResetEvent, float | None]]:
    """计算按时间倒序排列事件之间的有效间隔天数"""
    parsed: list[tuple[datetime, ResetEvent]] = []
    for ev in events:
        dt = parse_iso_utc(ev.announced_at)
        if dt is not None:
            parsed.append((dt, ev))
    if not parsed:
        return []

    rows: list[tuple[datetime, ResetEvent, float | None]] = []
    for idx, (dt, ev) in enumerate(parsed):
        gap: float | None = None
        if idx + 1 < len(parsed):
            delta = (dt - parsed[idx + 1][0]).total_seconds() / 86400
            if delta >= 0.25:
                gap = round(delta, 2)
        rows.append((dt, ev, gap))
    return rows


def _build_provider_card(raw: ProviderRawData, now_utc: datetime) -> dict[str, Any]:
    """根据单家厂商原始记录推算重置状态与预测窗口"""
    style_meta = PROVIDER_ACCENT.get(
        raw.key, {"badge": raw.key.upper(), "accent": "gpt"}
    )
    recent_window = get_recent_window()

    if raw.error or not raw.events:
        return {
            "key": raw.key,
            "name": raw.name,
            "product": raw.product,
            "badge": style_meta["badge"],
            "accent": style_meta["accent"],
            "handle": raw.tracker_handle,
            "source_name": raw.source_name,
            "from_cache": raw.from_cache,
            "has_error": True,
            "error_text": raw.error or "暂未获取到公开重置记录",
            "status_key": "error",
            "status_label": "拉取异常",
            "progress": 0,
            "days_since_num": "--",
            "days_since_unit": "",
            "last_reset_time": "暂无记录",
            "last_reset_type": "",
            "prediction_headline": "等待下次网络恢复后自动更新",
            "prediction_window": "--",
            "metrics": [],
            "latest_summary": "",
            "latest_scope": "",
            "usable_until_badge": None,
            "alert_banner": None,
            "recent_items": [],
        }

    event_rows = _compute_gaps(raw.events)
    latest_dt, latest_ev, _ = event_rows[0]
    days_since = max(0.0, (now_utc - latest_dt).total_seconds() / 86400)

    valid_gaps = [gap for _, _, gap in event_rows if gap is not None]
    recent_gaps = valid_gaps[:recent_window]

    calc_avg = sum(valid_gaps) / len(valid_gaps) if valid_gaps else None
    avg_days = (
        raw.api_avg_interval_days if raw.api_avg_interval_days is not None else calc_avg
    )
    recent_median = (
        median(recent_gaps)
        if recent_gaps
        else (raw.api_median_interval_days or avg_days or 7.0)
    )
    recent_avg = (
        sum(recent_gaps) / len(recent_gaps)
        if recent_gaps
        else (avg_days or recent_median)
    )
    longest_gap = (
        raw.api_longest_gap_days
        if raw.api_longest_gap_days is not None
        else (max(valid_gaps) if valid_gaps else None)
    )

    # 结合近期中位数与均值计算参考重置周期，降低单次异常长空窗期的偏移
    if len(recent_gaps) >= 3:
        reference_days = round(0.6 * recent_median + 0.4 * recent_avg, 1)
    elif avg_days:
        reference_days = round(avg_days, 1)
    else:
        reference_days = round(recent_median, 1)
    reference_days = max(1.0, reference_days)

    ratio = days_since / reference_days
    progress_pct = max(4, min(100, round(ratio * 100)))

    scheduled_text = _extract_scheduled_text(raw.scheduled_reset)
    watch_text = _extract_watch_text(raw.active_watch)

    win_low_days = max(1.0, min(recent_median, reference_days) * 0.85)
    win_high_days = max(recent_median, reference_days, avg_days or reference_days) * 1.2
    pred_center_dt = latest_dt + timedelta(days=reference_days)
    win_low_dt = latest_dt + timedelta(days=win_low_days)
    win_high_dt = latest_dt + timedelta(days=win_high_days)

    alert_banner: str | None = None
    if scheduled_text:
        status_key = "scheduled"
        status_label = "已官宣预告"
        prediction_headline = scheduled_text
        prediction_window = "以官方预告为准"
        alert_banner = scheduled_text
        progress_pct = 100
    elif watch_text:
        status_key = "watch"
        status_label = "风声预警"
        prediction_headline = "官方出现重置线索，建议留意动态"
        prediction_window = f"参考 {_fmt_cn_date(pred_center_dt)} 前后"
        alert_banner = watch_text
        progress_pct = max(progress_pct, 88)
    elif days_since < 1.0:
        status_key = "fresh"
        status_label = "刚刚重置"
        prediction_headline = (
            f"刚刚发放完额度 · 约 {_fmt_cn_date(pred_center_dt)} 进入下轮参考期"
        )
        prediction_window = f"{_fmt_cn_date(win_low_dt)} ~ {_fmt_cn_date(win_high_dt)}"
    elif ratio < 0.7:
        remain = max(0.1, reference_days - days_since)
        status_key = "cooling"
        status_label = "蓄力冷却中"
        prediction_headline = (
            f"距参考节奏约还剩 {_fmt_duration(remain)}"
            f"（预计 {_fmt_cn_date(pred_center_dt)} 前后）"
        )
        prediction_window = f"{_fmt_cn_date(win_low_dt)} ~ {_fmt_cn_date(win_high_dt)}"
    elif ratio < 1.05:
        status_key = "due"
        status_label = "临近重置窗口"
        prediction_headline = (
            f"已进入常规重置窗口 · 参考日期 {_fmt_cn_date(pred_center_dt)} 前后"
        )
        prediction_window = f"{_fmt_cn_date(win_low_dt)} ~ {_fmt_cn_date(win_high_dt)}"
    else:
        over = days_since - reference_days
        status_key = "overdue"
        status_label = "已超均期"
        prediction_headline = f"已超出近期均期 +{_fmt_duration(over)} · 随时可能发放"
        prediction_window = (
            f"参考均期 {reference_days:.1f} 天（已达 {round(ratio * 100)}%）"
        )

    # 赠券 / 备用重置券有效期提示（如 Claude 11-10 全量重置券）
    usable_until_badge: str | None = None
    if latest_ev.usable_until:
        usable_dt = parse_iso_utc(latest_ev.usable_until)
        if usable_dt is not None:
            left_days = (usable_dt - now_utc).total_seconds() / 86400
            if left_days > 0:
                usable_until_badge = (
                    f"赠券有效至 {_fmt_cn_dt(usable_dt)}"
                    f"（剩 {_fmt_duration(left_days)}）"
                )
            else:
                usable_until_badge = f"赠券已于 {_fmt_cn_dt(usable_dt)} 截止"

    if days_since < 1.0:
        days_since_num = str(max(1, round(days_since * 24)))
        days_since_unit = "小时前"
    elif days_since < 10.0:
        days_since_num = f"{days_since:.1f}"
        days_since_unit = "天前"
    else:
        days_since_num = str(round(days_since))
        days_since_unit = "天前"

    total_display = raw.total_count if raw.total_count is not None else len(event_rows)
    metrics = [
        {"label": "累计重置", "value": f"{total_display} 次"},
        {
            "label": "近期中位",
            "value": f"{recent_median:.1f} 天" if recent_gaps else "--",
        },
        {
            "label": "历史均期",
            "value": f"{avg_days:.1f} 天" if avg_days is not None else "--",
        },
        {
            "label": "最长空窗",
            "value": f"{round(longest_gap)} 天" if longest_gap is not None else "--",
        },
    ]

    # 最近 5 次重置节奏胶囊
    recent_items = []
    for dt, ev, gap in event_rows[:5]:
        local = dt.astimezone(CN_TZ)
        recent_items.append(
            {
                "date": local.strftime("%m-%d"),
                "type_key": ev.reset_type,
                "type_label": RESET_TYPE_LABEL.get(ev.reset_type, "常规重置"),
                "gap": _fmt_days_short(gap) if gap is not None else None,
            }
        )

    return {
        "key": raw.key,
        "name": raw.name,
        "product": raw.product,
        "badge": style_meta["badge"],
        "accent": style_meta["accent"],
        "handle": raw.tracker_handle,
        "source_name": raw.source_name,
        "from_cache": raw.from_cache,
        "has_error": False,
        "error_text": None,
        "status_key": status_key,
        "status_label": status_label,
        "progress": progress_pct,
        "ratio_pct": round(ratio * 100),
        "days_since_raw": days_since,
        "days_since_num": days_since_num,
        "days_since_unit": days_since_unit,
        "last_reset_time": _fmt_cn_dt(latest_dt, with_year=True),
        "last_reset_type": RESET_TYPE_LABEL.get(latest_ev.reset_type, "常规重置"),
        "prediction_headline": prediction_headline,
        "prediction_window": prediction_window,
        "reference_days": f"{reference_days:.1f} 天",
        "metrics": metrics,
        "latest_summary": latest_ev.summary,
        "latest_scope": latest_ev.scope,
        "latest_author": latest_ev.author or raw.tracker_handle,
        "usable_until_badge": usable_until_badge,
        "alert_banner": alert_banner,
        "recent_items": recent_items,
    }


def _pick_custom_figure(night: bool) -> str | None:
    """当用户配置了自定义立绘目录时，按昼夜随机挑选一张本地图片 URI"""
    custom_dir = get_custom_figure_dir()
    if not custom_dir:
        return None
    sub_dir = custom_dir / ("night" if night else "day")
    target_dir = sub_dir if sub_dir.is_dir() else custom_dir
    exts = {".webp", ".png", ".jpg", ".jpeg"}
    candidates = [
        p for p in target_dir.iterdir() if p.is_file() and p.suffix.lower() in exts
    ]
    if not candidates:
        return None
    return random.choice(candidates).absolute().as_uri()


class AiResetManager:
    """AI 重置日报数据聚合、预测与渲染管理器"""

    _memory_cache: tuple[float, list[ProviderRawData]] | None = None

    @classmethod
    async def get_providers(cls, *, force: bool = False) -> list[ProviderRawData]:
        """获取三家重置数据（支持短时内存缓存）

        参数:
            force: 是否跳过内存缓存直接拉取最新数据

        返回:
            list[ProviderRawData]: 三家原始重置数据
        """
        ttl = get_cache_ttl()
        now_ts = time.monotonic()
        if (
            not force
            and ttl > 0
            and cls._memory_cache is not None
            and now_ts - cls._memory_cache[0] < ttl
        ):
            return cls._memory_cache[1]

        providers = await fetch_all_providers(force=force)
        cls._memory_cache = (now_ts, providers)
        return providers

    @classmethod
    async def build_render_data(
        cls,
        *,
        force: bool = False,
        night_override: bool | None = None,
    ) -> dict[str, Any]:
        """构建传给 Jinja2 模板的完整上下文数据

        参数:
            force: 是否强制刷新线上数据
            night_override: 可选覆盖昼夜模式（None 时自动跟随真寻昼夜配置）

        返回:
            dict[str, Any]: 模板数据字典
        """
        providers = await cls.get_providers(force=force)
        now_utc = datetime.now(timezone.utc)
        now_cn = now_utc.astimezone(CN_TZ)
        night = is_night_mode() if night_override is None else night_override

        cards = [_build_provider_card(p, now_utc) for p in providers]

        active_alert_count = sum(
            1
            for c in cards
            if c["status_key"] in {"scheduled", "watch", "due", "overdue"}
        )
        fresh_count = sum(1 for c in cards if c["status_key"] == "fresh")
        valid_days = [c["days_since_raw"] for c in cards if not c["has_error"]]
        nearest_recent = _fmt_duration(min(valid_days)) if valid_days else "--"
        any_cache = any(c["from_cache"] for c in cards)

        weekday = WEEKDAYS_CN[now_cn.weekday()]
        sync_chip = (
            "数据含本地缓存兜底"
            if any_cache
            else f"同步于 {now_cn.strftime('%H:%M')} (UTC+8)"
        )
        chips = [
            f"{now_cn.strftime('%Y-%m-%d')} {weekday}",
            "订阅：GPT · Claude · Antigravity",
            sync_chip,
        ]

        return {
            "night": night,
            "bot_nickname": BotConfig.self_nickname,
            "title": "AI 额度重置日报",
            "eyebrow": f"{BotConfig.self_nickname} · AI RESET RADAR",
            "chips": chips,
            "stats": [
                {"num": str(len(cards)), "label": "监测厂商"},
                {
                    "num": (
                        str(fresh_count) if fresh_count > 0 else str(active_alert_count)
                    ),
                    "label": "今日新重置" if fresh_count > 0 else "进入窗口/超期",
                },
                {"num": nearest_recent, "label": "最近一次重置"},
            ],
            "cards": cards,
            "custom_figure": _pick_custom_figure(night),
            "footnote": (
                "预测窗口基于公开重置历史节奏推算，仅供参考；"
                "具体发放以各官方公告为准。"
            ),
        }

    @classmethod
    async def render_report_image(
        cls,
        *,
        force: bool = False,
        night_override: bool | None = None,
    ) -> bytes:
        """渲染 AI 重置日报卡片图片

        参数:
            force: 是否强制拉取最新数据
            night_override: 可选覆盖昼夜模式

        返回:
            bytes: JPEG 图片二进制数据
        """
        data = await cls.build_render_data(
            force=force,
            night_override=night_override,
        )
        return await ui.render_template(
            TEMPLATE_PATH,
            data=data,
            clip_selector=".page",
            clip_padding=0,
            disable_animations=True,
            viewport={"width": 960, "height": 1200},
        )
