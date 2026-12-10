from __future__ import annotations

from datetime import datetime, timedelta, timezone
import random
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
)

CN_TZ = timezone(timedelta(hours=8))
WEEKDAYS_CN = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")
CYCLE_DAYS = 7.0
ANCHOR_MAX_DAYS = 30.0

PROVIDER_ACCENT = {
    "gpt": {"badge": "CODEX", "accent": "gpt"},
    "claude": {"badge": "CLAUDE", "accent": "claude"},
    "antigravity": {"badge": "AGY", "accent": "agy"},
}


def _fmt_duration_compact(days: float) -> tuple[str, str]:
    """将剩余天数格式化为 (主数字, 单位)"""
    if days < 1 / 24:
        minutes = max(1, round(days * 24 * 60))
        return str(minutes), "分钟"
    if days < 1.0:
        hours = days * 24
        if hours < 10:
            return f"{hours:.1f}", "小时"
        return str(round(hours)), "小时"
    if days < 10.0:
        return f"{days:.1f}", "天"
    return str(round(days)), "天"


def _fmt_duration_text(days: float) -> str:
    num, unit = _fmt_duration_compact(days)
    return f"{num} {unit}"


def _fmt_cn_dt(dt: datetime, *, with_year: bool = False) -> str:
    local = dt.astimezone(CN_TZ)
    return (
        local.strftime("%Y-%m-%d %H:%M") if with_year else local.strftime("%m-%d %H:%M")
    )


def _fmt_friendly_cn_dt(dt: datetime, now_cn: datetime) -> str:
    local = dt.astimezone(CN_TZ)
    day_diff = (local.date() - now_cn.date()).days
    if day_diff == 0:
        return f"今日 {local.strftime('%H:%M')}"
    if day_diff == 1:
        return f"明日 {local.strftime('%H:%M')}"
    return local.strftime("%m-%d %H:%M")


def _is_global_regular_reset(ev: ResetEvent, provider_key: str) -> bool:
    """判断是否为可用于推算 7 天周期的全体常规重置"""
    if ev.reset_type != "regular":
        return False
    scope_low = (ev.scope or "").strip().lower()
    summary_low = (ev.summary or "").strip().lower()
    if provider_key == "antigravity":
        return not scope_low or "全部用户" in ev.scope or "all" in scope_low
    if provider_key == "claude":
        if not scope_low:
            return True
        if "all" in scope_low or "paid" in scope_low:
            return True
        return "pro" in scope_low and "max" in scope_low
    if provider_key == "gpt":
        narrow = ("business team", "enterprise only", "for business")
        return not any(token in summary_low or token in scope_low for token in narrow)
    return True


def _is_broad_banked_card(ev: ResetEvent) -> bool:
    """过滤极小众内测/单企业重置卡，只展示面向主流订阅的重置卡"""
    if ev.reset_type != "banked":
        return False
    meta = f"{ev.scope} {ev.summary}".lower()
    excluded = ("waitlist", "preview", "business team", "enterprise only")
    return not any(token in meta for token in excluded)


def _infer_card_name(ev: ResetEvent) -> str:
    """根据重置卡元数据生成简短中文名"""
    text = f"{ev.scope} {ev.summary}".lower()
    if "fable" in text:
        return "Fable 重置卡"
    if "full reset" in text or "all models" in text:
        return "全量重置卡"
    if "opus" in text:
        return "Opus 重置卡"
    return "备用重置卡"


def _extract_scheduled_dts(
    scheduled: Any,
    parsed_events: list[tuple[datetime, ResetEvent]],
    now_utc: datetime,
) -> tuple[list[datetime], bool]:
    """提取所有未来预告重置时间点（按升序去重），并标记是否存在无精确时间的预告"""
    candidates: list[datetime] = []
    has_undated_scheduled = False

    raw_items: list[dict[str, Any]] = []
    if isinstance(scheduled, dict):
        raw_items.append(scheduled)
    elif isinstance(scheduled, list):
        raw_items.extend(item for item in scheduled if isinstance(item, dict))

    for item in raw_items:
        target = (
            item.get("scheduled_for")
            or item.get("scheduled_at")
            or item.get("effective_at")
            or item.get("announced_at")
        )
        dt = parse_iso_utc(target) if isinstance(target, str) else None
        if dt is not None:
            if dt > now_utc:
                candidates.append(dt)
        else:
            has_undated_scheduled = True

    for dt, ev in parsed_events:
        if ev.reset_type == "scheduled" and dt > now_utc:
            candidates.append(dt)

    candidates.sort()
    deduped: list[datetime] = []
    for dt in candidates:
        if not deduped or (dt - deduped[-1]).total_seconds() >= 1800:
            deduped.append(dt)
    return deduped[:3], has_undated_scheduled and not deduped


def _compute_elastic_widths(durations: list[float]) -> list[float]:
    """计算带最小可视宽度的弹性段宽百分比，防止相邻刻度重叠"""
    count = len(durations)
    if count <= 1:
        return [100.0] * count

    min_w = 28.0 if count == 2 else max(20.0, round(82.0 / count, 1))
    safe_d = [max(1.0, d) for d in durations]
    widths = [0.0] * count
    fixed: set[int] = set()

    while True:
        remaining_pct = 100.0 - len(fixed) * min_w
        free_indices = [i for i in range(count) if i not in fixed]
        if not free_indices:
            break
        free_total = sum(safe_d[i] for i in free_indices)
        newly_fixed = False
        for i in free_indices:
            w = remaining_pct * (safe_d[i] / free_total)
            if w < min_w:
                widths[i] = min_w
                fixed.add(i)
                newly_fixed = True
            else:
                widths[i] = w
        if not newly_fixed:
            break

    rounded = [round(w, 2) for w in widths]
    diff = round(100.0 - sum(rounded), 2)
    if rounded:
        max_idx = max(range(count), key=lambda i: rounded[i])
        rounded[max_idx] = round(rounded[max_idx] + diff, 2)
    return rounded


def _build_timeline(
    *,
    cycle_start: datetime,
    natural_end: datetime,
    scheduled_dts: list[datetime],
    now_utc: datetime,
    is_stale: bool,
    cycle_soon: bool,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], bool]:
    """构建单段或多段拼接时间轴及底部对齐刻度"""
    nodes: list[tuple[datetime, str]] = [(cycle_start, "start")]
    if not scheduled_dts:
        nodes.append((natural_end, "natural"))
    else:
        # 若首个预告晚于本轮自然结束，先插入自然结束点，再顺次衔接预告与末轮 +7d
        if scheduled_dts[0] > natural_end and (
            (scheduled_dts[0] - natural_end).total_seconds() >= 1800
        ):
            nodes.append((natural_end, "natural"))
        for sdt in scheduled_dts:
            if sdt > nodes[-1][0]:
                nodes.append((sdt, "scheduled"))
        nodes.append((scheduled_dts[-1] + timedelta(days=CYCLE_DAYS), "end"))

    durations = [
        max(1.0, (nodes[i + 1][0] - nodes[i][0]).total_seconds())
        for i in range(len(nodes) - 1)
    ]
    widths = _compute_elastic_widths(durations)
    is_multi = len(widths) > 1

    segments: list[dict[str, Any]] = []
    for i, width_pct in enumerate(widths):
        seg_start, _ = nodes[i]
        seg_end, end_kind = nodes[i + 1]
        span = max(1.0, (seg_end - seg_start).total_seconds())
        if i == 0:
            passed = max(0.0, (now_utc - seg_start).total_seconds())
            fill_pct = max(4, min(98, round(passed / span * 100)))
            if is_stale:
                seg_kind = "stale"
            elif end_kind == "scheduled":
                seg_kind = "current-sched"
            elif cycle_soon:
                seg_kind = "current-soon"
            else:
                seg_kind = "current"
            segments.append(
                {
                    "width_pct": width_pct,
                    "kind": seg_kind,
                    "is_current": True,
                    "fill_pct": fill_pct,
                    "show_day_ticks": not is_multi,
                }
            )
        else:
            seg_kind = "bonus" if end_kind == "scheduled" else "next"
            segments.append(
                {
                    "width_pct": width_pct,
                    "kind": seg_kind,
                    "is_current": False,
                    "fill_pct": 0,
                    "show_day_ticks": False,
                }
            )

    ticks: list[dict[str, Any]] = []
    pos = 0.0
    total_nodes = len(nodes)
    for idx, (dt, kind) in enumerate(nodes):
        if idx == 0:
            pos = 0.0
            align = "left"
        elif idx == total_nodes - 1:
            pos = 100.0
            align = "right"
        else:
            pos = round(pos + widths[idx - 1], 2)
            align = "center"
        local = dt.astimezone(CN_TZ)
        tag = ""
        if is_multi:
            if kind == "scheduled":
                tag = "预告"
            elif kind == "natural":
                tag = "刷新"
            elif kind == "end":
                tag = "+7d"
        ticks.append(
            {
                "pos_pct": pos,
                "align": align,
                "kind": kind,
                "date": local.strftime("%m-%d"),
                "time": local.strftime("%H:%M"),
                "full": local.strftime("%m-%d %H:%M"),
                "tag": tag,
            }
        )

    return segments, ticks, is_multi


def _collect_active_cards(
    parsed_events: list[tuple[datetime, ResetEvent]],
    now_utc: datetime,
    now_cn: datetime,
) -> list[dict[str, Any]]:
    """收集未过期重置卡（及近 30 天未标截止日的备用重置卡）"""
    dated_cards: list[tuple[datetime, dict[str, Any]]] = []
    undated_card: dict[str, Any] | None = None

    for dt, ev in parsed_events:
        if not _is_broad_banked_card(ev):
            continue
        card_name = _infer_card_name(ev)
        if ev.usable_until:
            usable_dt = parse_iso_utc(ev.usable_until)
            if usable_dt is None or usable_dt <= now_utc:
                continue
            left_days = (usable_dt - now_utc).total_seconds() / 86400
            is_date_only = ev.usable_until.endswith("T23:59:59Z")
            if is_date_only:
                deadline_short = ev.usable_until[:10]
                deadline_text = f"有效至 {deadline_short}"
            else:
                deadline_short = _fmt_friendly_cn_dt(usable_dt, now_cn)
                deadline_text = f"有效至 {_fmt_cn_dt(usable_dt)}"
            urgent = left_days <= 2.0
            left_num, left_unit = _fmt_duration_compact(left_days)
            dated_cards.append(
                (
                    usable_dt,
                    {
                        "name": card_name,
                        "deadline_short": deadline_short,
                        "deadline_text": deadline_text,
                        "left_days": left_days,
                        "left_num": left_num,
                        "left_unit": left_unit,
                        "left_text": f"剩 {_fmt_duration_text(left_days)}",
                        "urgent": urgent,
                        "undated": False,
                        "tag": "临期重置卡" if urgent else "重置卡有效",
                    },
                )
            )
        elif undated_card is None:
            age_days = (now_utc - dt).total_seconds() / 86400
            if 0 <= age_days <= ANCHOR_MAX_DAYS:
                issued = dt.astimezone(CN_TZ).strftime("%m-%d")
                undated_card = {
                    "name": card_name,
                    "deadline_short": "未标截止日",
                    "deadline_text": f"{issued} 发放 · 官方未标截止日",
                    "left_days": None,
                    "left_num": None,
                    "left_unit": None,
                    "left_text": "可按需兑换",
                    "urgent": False,
                    "undated": True,
                    "tag": "备用重置卡",
                }

    dated_cards.sort(key=lambda item: item[0])
    result = [item[1] for item in dated_cards[:2]]
    if not result and undated_card is not None:
        result.append(undated_card)
    return result


def _build_provider_card(
    raw: ProviderRawData, now_utc: datetime, now_cn: datetime
) -> dict[str, Any]:
    """构建单家厂商的统一周期时间轴、预告与重置卡视图数据"""
    style_meta = PROVIDER_ACCENT.get(
        raw.key, {"badge": raw.key.upper(), "accent": "gpt"}
    )

    if raw.error or not raw.events:
        return {
            "key": raw.key,
            "name": raw.name,
            "badge": style_meta["badge"],
            "from_cache": raw.from_cache,
            "has_error": True,
            "error_text": raw.error or "暂未获取到公开重置记录",
            "status_key": "error",
            "status_label": "拉取异常",
            "metric_is_text": True,
            "metric_num": "异常",
            "metric_unit": "",
            "metric_sub": "稍后自动重试",
            "has_timeline": False,
            "is_stale": False,
            "is_multi": False,
            "cycle_soon": False,
            "has_forecast": False,
            "dated_card_count": 0,
            "has_urgent_card": False,
            "cycle_label": "",
            "cycle_sub": "",
            "timeline_segments": [],
            "timeline_ticks": [],
            "stale_hint": "",
            "fallback_notice": None,
            "active_cards": [],
        }

    parsed_events: list[tuple[datetime, ResetEvent]] = []
    for ev in raw.events:
        dt = parse_iso_utc(ev.announced_at)
        if dt is not None:
            parsed_events.append((dt, ev))

    # 查找历史最近一次全体常规重置（不限制 30 天，但 >30 天标记为弱参考）
    anchor_dt: datetime | None = None
    for dt, ev in parsed_events:
        if _is_global_regular_reset(ev, raw.key) and dt <= now_utc:
            anchor_dt = dt
            break

    scheduled_dts, has_undated_scheduled = _extract_scheduled_dts(
        raw.scheduled_reset, parsed_events, now_utc
    )
    has_watch = (
        isinstance(raw.active_watch, dict)
        and not scheduled_dts
        and not has_undated_scheduled
    )

    active_cards = _collect_active_cards(parsed_events, now_utc, now_cn)
    dated_cards = [c for c in active_cards if not c["undated"]]
    has_urgent_card = any(c["urgent"] for c in dated_cards)

    has_timeline = False
    is_stale = False
    is_multi = False
    cycle_soon = False
    cycle_label = ""
    cycle_sub = ""
    timeline_segments: list[dict[str, Any]] = []
    timeline_ticks: list[dict[str, Any]] = []
    stale_hint = ""
    in_cycle_days = 0.0

    if anchor_dt is not None:
        age_days = max(0.0, (now_utc - anchor_dt).total_seconds() / 86400)
        is_stale = age_days > ANCHOR_MAX_DAYS
        cycle_index = int(age_days // CYCLE_DAYS) + 1
        in_cycle_days = age_days - (cycle_index - 1) * CYCLE_DAYS
        cycle_start = anchor_dt + timedelta(days=(cycle_index - 1) * CYCLE_DAYS)
        natural_end = anchor_dt + timedelta(days=cycle_index * CYCLE_DAYS)

        next_target_dt = (
            scheduled_dts[0]
            if scheduled_dts and scheduled_dts[0] < natural_end
            else natural_end
        )
        remain_days = max(0.0, (next_target_dt - now_utc).total_seconds() / 86400)
        cycle_soon = (not is_stale) and (remain_days <= 1.0)

        timeline_segments, timeline_ticks, is_multi = _build_timeline(
            cycle_start=cycle_start,
            natural_end=natural_end,
            scheduled_dts=scheduled_dts,
            now_utc=now_utc,
            is_stale=is_stale,
            cycle_soon=cycle_soon,
        )
        has_timeline = True

        if scheduled_dts:
            cycle_label = (
                f"可用周期 · 含 {len(scheduled_dts)} 次预告重置"
                if len(scheduled_dts) > 1
                else "可用周期 · 含预告重置"
            )
            cycle_sub = f"下轮延至 {_fmt_cn_dt(scheduled_dts[-1] + timedelta(days=7))}"
        elif is_stale:
            cycle_label = "推算周期（弱参考）"
            cycle_sub = f"基准 {anchor_dt.astimezone(CN_TZ).strftime('%m-%d')} 全体重置"
            stale_hint = "近 30 天无全体重置，推算周期仅供参考，请以个人账号为准"
        else:
            cycle_label = "可用周期" if cycle_index == 1 else "可用周期（7d 顺延）"
            cycle_sub = f"第 {min(7, int(in_cycle_days) + 1)} / 7 天"

        # 右上角主倒计时
        if scheduled_dts:
            first_sched_days = max(
                0.0, (scheduled_dts[0] - now_utc).total_seconds() / 86400
            )
            metric_num, metric_unit = _fmt_duration_compact(first_sched_days)
            metric_unit = f"{metric_unit}后重置"
            metric_sub = f"预告 {_fmt_cn_dt(scheduled_dts[0])}"
            metric_is_text = False
        elif is_stale and dated_cards:
            top_card = dated_cards[0]
            metric_num = top_card["left_num"]
            metric_unit = f"{top_card['left_unit']}后截止"
            metric_sub = f"{top_card['name']} · {top_card['deadline_short']}"
            metric_is_text = False
        else:
            metric_num, metric_unit = _fmt_duration_compact(remain_days)
            metric_unit = f"{metric_unit}后刷新"
            metric_sub = (
                f"参考 {_fmt_cn_dt(natural_end)}"
                if is_stale
                else f"刷新 {_fmt_cn_dt(natural_end)}"
            )
            metric_is_text = False
    else:
        stale_hint = "暂无公开全体重置基准，请以个人账号周期为准"
        if dated_cards:
            top_card = dated_cards[0]
            metric_num = top_card["left_num"]
            metric_unit = f"{top_card['left_unit']}后截止"
            metric_sub = f"{top_card['name']} · {top_card['deadline_short']}"
            metric_is_text = False
        else:
            metric_num = "个人周期"
            metric_unit = ""
            metric_sub = "暂无全体重置基准"
            metric_is_text = True

    fallback_notice: dict[str, str] | None = None
    if has_undated_scheduled:
        fallback_notice = {
            "kind": "scheduled",
            "tag": "预告重置",
            "text": "官方已发布重置预告，具体时间待公布",
        }
    elif has_watch:
        fallback_notice = {
            "kind": "watch",
            "tag": "风声预警",
            "text": "官方出现重置线索，近期可能触发重置",
        }

    # 行动导向状态胶囊
    if scheduled_dts or has_undated_scheduled:
        status_key = "scheduled"
        status_label = "预告前可刷完" if scheduled_dts else "有预告重置"
    elif has_watch:
        status_key = "watch"
        status_label = "风声预警"
    elif has_urgent_card:
        status_key = "urgent"
        status_label = "重置卡临期 · 记得用"
    elif has_timeline and cycle_soon:
        status_key = "soon"
        status_label = "即将刷新 · 可放开用"
    elif has_timeline and (not is_stale) and in_cycle_days < 1.0:
        status_key = "fresh"
        status_label = "刚刷新 · 满血开用"
    elif has_timeline and not is_stale:
        status_key = "active"
        status_label = f"周期第 {min(7, int(in_cycle_days) + 1)} 天"
    elif dated_cards:
        status_key = "card"
        status_label = "有可用重置卡"
    else:
        status_key = "personal"
        status_label = "超 30 天 · 参考周期"

    return {
        "key": raw.key,
        "name": raw.name,
        "badge": style_meta["badge"],
        "from_cache": raw.from_cache,
        "has_error": False,
        "error_text": None,
        "status_key": status_key,
        "status_label": status_label,
        "metric_is_text": metric_is_text,
        "metric_num": metric_num,
        "metric_unit": metric_unit,
        "metric_sub": metric_sub,
        "has_timeline": has_timeline,
        "is_stale": is_stale,
        "is_multi": is_multi,
        "cycle_soon": cycle_soon,
        "has_forecast": bool(scheduled_dts) or has_undated_scheduled or has_watch,
        "dated_card_count": len(dated_cards),
        "has_urgent_card": has_urgent_card,
        "cycle_label": cycle_label,
        "cycle_sub": cycle_sub,
        "timeline_segments": timeline_segments,
        "timeline_ticks": timeline_ticks,
        "stale_hint": stale_hint,
        "fallback_notice": fallback_notice,
        "active_cards": active_cards,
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
    """AI 额度周期日报数据聚合与渲染管理器"""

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

        cards = [_build_provider_card(p, now_utc, now_cn) for p in providers]

        soon_count = sum(1 for c in cards if c["cycle_soon"])
        forecast_count = sum(1 for c in cards if c["has_forecast"])
        urgent_card_total = sum(
            1 for c in cards for item in c["active_cards"] if item["urgent"]
        )
        dated_card_total = sum(c["dated_card_count"] for c in cards)
        any_urgent_card = urgent_card_total > 0
        any_cache = any(c["from_cache"] for c in cards)

        weekday = WEEKDAYS_CN[now_cn.weekday()]
        sync_chip = "含缓存兜底" if any_cache else f"{now_cn.strftime('%H:%M')} 同步"
        chips = [
            f"{now_cn.strftime('%Y-%m-%d')} {weekday}",
            sync_chip,
        ]

        return {
            "night": night,
            "bot_nickname": BotConfig.self_nickname,
            "title": "AI 额度周期日报",
            "eyebrow": f"{BotConfig.self_nickname} · AI RESET",
            "chips": chips,
            "stats": [
                {
                    "num": f"{soon_count} 家",
                    "label": "24h 内刷新",
                    "highlight": soon_count > 0,
                },
                {
                    "num": f"{forecast_count} 条",
                    "label": "重置预告",
                    "highlight": forecast_count > 0,
                },
                {
                    "num": f"{dated_card_total} 张",
                    "label": (
                        f"有效重置卡 · {urgent_card_total} 临期"
                        if any_urgent_card
                        else "有效重置卡"
                    ),
                    "highlight": any_urgent_card,
                },
            ],
            "cards": cards,
            "custom_figure": _pick_custom_figure(night),
            "footnote": (
                "7 天周期按最近一次全体重置顺延推算，实际刷新以各账号页面为准"
            ),
        }

    @classmethod
    async def render_report_image(
        cls,
        *,
        force: bool = False,
        night_override: bool | None = None,
    ) -> bytes:
        """渲染 AI 额度周期日报图片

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
            viewport={"width": 800, "height": 1100},
        )
