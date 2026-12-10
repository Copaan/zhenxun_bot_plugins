from __future__ import annotations

import asyncio
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
import json
from typing import Any

import httpx

from zhenxun.services.log import logger

from .config import CACHE_DIR, CACHE_FILE, get_proxy, get_request_timeout

USER_AGENT = "zhenxun-plugin-airest/0.1 (+https://github.com/zhenxun-org/zhenxun_bot)"

CODEX_STATUS_URL = "https://codex-resets.com/api/v1/status"
CODEX_RESETS_URL = "https://codex-resets.com/api/v1/resets"
CLAUDE_RESETS_AGG_URL = "https://claude-resets.com/api/resets"
CLAUDE_STATUS_URL = "https://clauderesets.com/api/v1/status"
CLAUDE_RESETS_URL = "https://clauderesets.com/api/v1/resets"
AGY_STATUS_URL = "https://agyresets.com/api/v1/status"
AGY_RESETS_URL = "https://agyresets.com/api/v1/resets"

# 社区台账国内优先镜像链（先走国内可直连 CDN / 镜像，最后回退 GitHub raw）
GH_LEDGER_MIRRORS = (
    "https://cdn.jsdelivr.net/gh/chendaleiQ/codex-reset@main/data/{filename}",
    "https://fastly.jsdelivr.net/gh/chendaleiQ/codex-reset@main/data/{filename}",
    "https://gh-proxy.com/https://raw.githubusercontent.com/chendaleiQ/codex-reset/main/data/{filename}",
    "https://raw.githubusercontent.com/chendaleiQ/codex-reset/main/data/{filename}",
)


@dataclass
class ResetEvent:
    """单次 AI 额度重置记录"""

    event_id: str
    announced_at: str
    reset_type: str = "regular"
    author: str = ""
    scope: str = ""
    summary: str = ""
    source_url: str = ""
    usable_until: str | None = None


@dataclass
class ProviderRawData:
    """单家厂商抓取并归一化后的原始数据"""

    key: str
    name: str
    product: str
    tracker_handle: str
    source_name: str
    fetched_at: str
    events: list[ResetEvent] = field(default_factory=list)
    total_count: int | None = None
    api_avg_interval_days: float | None = None
    api_median_interval_days: float | None = None
    api_longest_gap_days: float | None = None
    scheduled_reset: dict[str, Any] | None = None
    active_watch: dict[str, Any] | None = None
    from_cache: bool = False
    error: str | None = None


def parse_iso_utc(raw: str | None) -> datetime | None:
    """解析 ISO8601 时间字符串为 UTC aware datetime"""
    if not raw or not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        try:
            dt = datetime.strptime(text[:10], "%Y-%m-%d")
        except ValueError:
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _normalize_reset_type(raw: str | None) -> str:
    value = (raw or "").strip().lower()
    if value in {"banked", "credit", "grant", "offer"}:
        return "banked"
    if value in {"scheduled", "announced"}:
        return "scheduled"
    if value in {"partial", "model", "plan"}:
        return "partial"
    if value in {"limit_change", "policy"}:
        return "policy"
    return "regular"


def _clean_text(text: str | None, max_len: int = 160) -> str:
    if not text:
        return ""
    cleaned = " ".join(str(text).split())
    if len(cleaned) <= max_len:
        return cleaned
    return cleaned[: max_len - 1].rstrip() + "…"


def _dedupe_and_sort_events(events: list[ResetEvent]) -> list[ResetEvent]:
    """按时间倒序排列并去重"""
    seen_ids: set[str] = set()
    valid: list[tuple[datetime, ResetEvent]] = []
    for ev in events:
        dt = parse_iso_utc(ev.announced_at)
        if dt is None:
            continue
        dedupe_key = ev.event_id or dt.isoformat()
        if dedupe_key in seen_ids:
            continue
        seen_ids.add(dedupe_key)
        valid.append((dt, ev))
    valid.sort(key=lambda item: item[0], reverse=True)
    return [item[1] for item in valid]


async def _get_json(
    client: httpx.AsyncClient, url: str, *, timeout: float | None = None
) -> dict[str, Any]:
    resp = await client.get(url, timeout=timeout) if timeout else await client.get(url)
    resp.raise_for_status()
    data = resp.json()
    if not isinstance(data, dict):
        raise ValueError(f"响应格式非 JSON 对象: {url}")
    return data


async def _fetch_ledger_with_mirrors(
    client: httpx.AsyncClient, filename: str
) -> tuple[dict[str, Any], str]:
    """按国内友好顺序依次尝试 CDN / 镜像拉取社区台账 JSON"""
    last_err: Exception | None = None
    for template in GH_LEDGER_MIRRORS:
        url = template.format(filename=filename)
        try:
            data = await _get_json(client, url)
            if "jsdelivr.net" in url:
                label = "jsDelivr 台账"
            elif "gh-proxy.com" in url:
                label = "镜像台账"
            else:
                label = "GitHub 台账"
            return data, label
        except Exception as e:
            last_err = e
            logger.debug(f"台账镜像不可用({url}): {e}", "airest")
    raise RuntimeError(f"所有台账镜像均不可用: {last_err}")


def _extract_agg_provider(
    agg_payload: dict[str, Any],
    agg_key: str,
    *,
    key: str,
    name: str,
    product: str,
    default_handle: str,
    fetched_at: str,
) -> ProviderRawData:
    providers = agg_payload.get("providers") or {}
    pdata = providers.get(agg_key)
    if not isinstance(pdata, dict):
        raise ValueError(f"聚合源缺少 {agg_key} 数据")
    default_account = str(pdata.get("account") or default_handle).lstrip("@")
    events: list[ResetEvent] = []
    for item in pdata.get("events") or []:
        if not isinstance(item, dict):
            continue
        announced = item.get("date") or item.get("announced_at")
        if not announced:
            continue
        author = str(item.get("account") or default_account).lstrip("@")
        scope = str(item.get("scope") or "").strip()
        rtype = _normalize_reset_type(item.get("resetType") or item.get("kind"))
        events.append(
            ResetEvent(
                event_id=str(item.get("id") or announced),
                announced_at=str(announced),
                reset_type=rtype,
                author=f"@{author}" if author else "",
                scope=scope,
                summary=_clean_text(item.get("note") or item.get("text")),
                source_url=str(item.get("url") or ""),
                usable_until=item.get("usableUntil"),
            )
        )
    sorted_events = _dedupe_and_sort_events(events)
    if not sorted_events:
        raise ValueError(f"聚合源 {agg_key} 无有效重置事件")
    return ProviderRawData(
        key=key,
        name=name,
        product=product,
        tracker_handle=f"@{default_account}" if default_account else default_handle,
        source_name="claude-resets.com",
        fetched_at=fetched_at,
        events=sorted_events,
        total_count=len(sorted_events),
    )


async def _fetch_gpt(
    client: httpx.AsyncClient,
    agg_payload: dict[str, Any] | None,
    fetched_at: str,
) -> ProviderRawData:
    # 主源：codex-resets.com v1 API
    try:
        status_json, resets_json = await asyncio.gather(
            _get_json(client, CODEX_STATUS_URL),
            _get_json(client, f"{CODEX_RESETS_URL}?limit=40"),
        )
        sdata = status_json.get("data") or {}
        stats = sdata.get("stats") or {}
        raw_events = resets_json.get("data") or []
        events: list[ResetEvent] = []
        for item in raw_events:
            if not isinstance(item, dict):
                continue
            src = item.get("source") or {}
            author = str(src.get("author") or "thsottiaux").lstrip("@")
            events.append(
                ResetEvent(
                    event_id=str(item.get("id") or item.get("announced_at") or ""),
                    announced_at=str(item.get("announced_at") or ""),
                    reset_type=_normalize_reset_type(item.get("reset_type")),
                    author=f"@{author}" if author else "@thsottiaux",
                    scope="Codex 订阅用户",
                    summary=_clean_text(item.get("text")),
                    source_url=str(src.get("url") or ""),
                )
            )
        latest = sdata.get("latest_reset")
        if isinstance(latest, dict) and latest.get("announced_at"):
            src = latest.get("source") or {}
            author = str(src.get("author") or "thsottiaux").lstrip("@")
            events.append(
                ResetEvent(
                    event_id=str(latest.get("id") or latest.get("announced_at")),
                    announced_at=str(latest.get("announced_at")),
                    reset_type=_normalize_reset_type(latest.get("reset_type")),
                    author=f"@{author}",
                    scope="Codex 订阅用户",
                    summary=_clean_text(latest.get("text")),
                    source_url=str(src.get("url") or ""),
                )
            )
        # 合并聚合源历史记录，补全最长空窗统计（主源单页通常只返回近 20 条）
        if agg_payload:
            try:
                agg_gpt = _extract_agg_provider(
                    agg_payload,
                    "codex",
                    key="gpt",
                    name="GPT / Codex",
                    product="OpenAI Codex",
                    default_handle="@thsottiaux (Tibo)",
                    fetched_at=fetched_at,
                )
                events.extend(agg_gpt.events)
            except Exception:
                pass
        sorted_events = _dedupe_and_sort_events(events)
        if sorted_events:
            return ProviderRawData(
                key="gpt",
                name="GPT / Codex",
                product="OpenAI Codex",
                tracker_handle="@thsottiaux (Tibo)",
                source_name="codex-resets.com",
                fetched_at=fetched_at,
                events=sorted_events,
                total_count=int(stats["total"]) if stats.get("total") else None,
                api_avg_interval_days=(
                    float(stats["avg_interval_days"])
                    if stats.get("avg_interval_days") is not None
                    else None
                ),
                scheduled_reset=sdata.get("scheduled_reset"),
                active_watch=sdata.get("active_watch"),
            )
    except Exception as e:
        logger.warning(f"主源 codex-resets.com 拉取失败，尝试备用源: {e}", "airest")

    # 备源 1：claude-resets.com 聚合接口
    if agg_payload:
        try:
            return _extract_agg_provider(
                agg_payload,
                "codex",
                key="gpt",
                name="GPT / Codex",
                product="OpenAI Codex",
                default_handle="@thsottiaux (Tibo)",
                fetched_at=fetched_at,
            )
        except Exception as e:
            logger.warning(f"备源1 codex 聚合解析失败: {e}", "airest")

    # 备源 2：国内优先 CDN / 镜像台账（chendaleiQ/codex-reset）
    ledger, source_label = await _fetch_ledger_with_mirrors(client, "ledger.json")
    events = []
    for item in ledger.get("events") or []:
        if not isinstance(item, dict):
            continue
        at = item.get("at") or item.get("announced_at")
        if not at:
            continue
        events.append(
            ResetEvent(
                event_id=str(item.get("id") or at),
                announced_at=str(at),
                reset_type=_normalize_reset_type(item.get("type") or item.get("kind")),
                author="@thsottiaux",
                scope="Codex 订阅用户",
                summary=_clean_text(item.get("quote") or item.get("note")),
                source_url=str(item.get("url") or ""),
            )
        )
    sorted_events = _dedupe_and_sort_events(events)
    if not sorted_events:
        raise ValueError("Codex 台账无有效事件")
    return ProviderRawData(
        key="gpt",
        name="GPT / Codex",
        product="OpenAI Codex",
        tracker_handle="@thsottiaux (Tibo)",
        source_name=source_label,
        fetched_at=fetched_at,
        events=sorted_events,
        total_count=len(sorted_events),
    )


def _merge_claude_offers(events: list[ResetEvent], status_data: dict[str, Any]) -> None:
    """将 clauderesets.com 的重置卡截止日期补充到聚合源事件中"""
    offers = status_data.get("reset_offers") or []
    if not isinstance(offers, list):
        return
    for item in offers:
        if not isinstance(item, dict):
            continue
        reset_offer = item.get("reset_offer") or {}
        expires_on = reset_offer.get("expires_on")
        if not expires_on or not isinstance(expires_on, str):
            continue
        title = str(item.get("title") or "")
        audience_stmt = str((item.get("audience") or {}).get("statement") or "")
        lower_meta = f"{title} {audience_stmt}".lower()
        if "waitlist" in lower_meta or "preview" in lower_meta:
            continue
        announced = str(item.get("announced_at") or item.get("announced_on") or "")
        utc_day = str(item.get("utc_day") or announced[:10])
        if not utc_day:
            continue
        expiry_iso = (
            expires_on if "T" in expires_on else f"{expires_on.strip()}T23:59:59Z"
        )
        for ev in events:
            if ev.reset_type != "banked":
                continue
            if ev.announced_at[:10] == utc_day and not ev.usable_until:
                ev.usable_until = expiry_iso
                break


async def _fetch_claude(
    client: httpx.AsyncClient,
    agg_payload: dict[str, Any] | None,
    fetched_at: str,
) -> ProviderRawData:
    # 可选拉取 clauderesets.com 状态（短超时，用于补充预告/观察信号或重置卡截止日）
    status_data: dict[str, Any] | None = None
    try:
        status_json = await _get_json(client, CLAUDE_STATUS_URL, timeout=6.0)
        if isinstance(status_json.get("data"), dict):
            status_data = status_json["data"]
    except Exception as e:
        logger.debug(f"clauderesets.com 状态查询失败（将跳过补充）: {e}", "airest")

    # 主源：claude-resets.com 聚合接口（完整覆盖常规重置与 banked 赠券）
    if agg_payload:
        try:
            raw = _extract_agg_provider(
                agg_payload,
                "claude",
                key="claude",
                name="Claude",
                product="Claude / Claude Code",
                default_handle="@ClaudeDevs",
                fetched_at=fetched_at,
            )
            if status_data:
                raw.scheduled_reset = status_data.get("announced_reset")
                raw.active_watch = status_data.get("active_watch")
                _merge_claude_offers(raw.events, status_data)
            return raw
        except Exception as e:
            logger.warning(
                f"主源 claude-resets.com 解析失败，尝试备用源: {e}", "airest"
            )

    # 备源 1：clauderesets.com v1 API
    try:
        if status_data is None:
            status_json = await _get_json(client, CLAUDE_STATUS_URL)
            status_data = status_json.get("data") or {}
        resets_json = await _get_json(client, CLAUDE_RESETS_URL)
        events: list[ResetEvent] = []
        combined = list(resets_json.get("data") or []) + list(
            (status_data or {}).get("reset_offers") or []
        )
        for item in combined:
            if not isinstance(item, dict):
                continue
            announced = item.get("announced_at") or item.get("announced_on")
            if not announced:
                continue
            title = str(item.get("title") or "")
            audience = item.get("audience") or {}
            audience_stmt = str(audience.get("statement") or "")
            lower_meta = f"{title} {audience_stmt}".lower()
            if "waitlist" in lower_meta or "preview" in lower_meta:
                continue
            plans = item.get("plans") or audience.get("plans") or []
            scope_parts = ["/".join(str(p) for p in plans)] if plans else []
            expires_on = (item.get("reset_offer") or {}).get("expires_on")
            usable_until = (
                (expires_on if "T" in expires_on else f"{expires_on.strip()}T23:59:59Z")
                if isinstance(expires_on, str) and expires_on.strip()
                else None
            )
            events.append(
                ResetEvent(
                    event_id=str(item.get("id") or announced),
                    announced_at=str(announced),
                    reset_type=_normalize_reset_type(item.get("kind")),
                    author="@ClaudeDevs",
                    scope=" · ".join(scope_parts),
                    summary=_clean_text(title or item.get("summary")),
                    source_url=str(item.get("source_url") or ""),
                    usable_until=usable_until,
                )
            )
        sorted_events = _dedupe_and_sort_events(events)
        stats = (status_data or {}).get("stats") or {}
        if sorted_events:
            return ProviderRawData(
                key="claude",
                name="Claude",
                product="Claude / Claude Code",
                tracker_handle="@ClaudeDevs",
                source_name="clauderesets.com",
                fetched_at=fetched_at,
                events=sorted_events,
                total_count=len(sorted_events),
                api_longest_gap_days=(
                    float(stats["longest_gap_days"])
                    if stats.get("longest_gap_days") is not None
                    else None
                ),
                scheduled_reset=(status_data or {}).get("announced_reset"),
                active_watch=(status_data or {}).get("active_watch"),
            )
    except Exception as e:
        logger.warning(f"备源1 clauderesets.com 拉取失败: {e}", "airest")

    # 备源 2：国内优先 CDN / 镜像台账（claude-ledger.json）
    ledger, source_label = await _fetch_ledger_with_mirrors(
        client, "claude-ledger.json"
    )
    events = []
    for item in ledger.get("resets") or []:
        if not isinstance(item, dict) or not item.get("announced_at"):
            continue
        events.append(
            ResetEvent(
                event_id=str(item.get("id") or item.get("announced_at")),
                announced_at=str(item.get("announced_at")),
                reset_type=_normalize_reset_type(
                    item.get("kind") or item.get("reset_type")
                ),
                author="@ClaudeDevs",
                scope="",
                summary=_clean_text(item.get("text") or item.get("note")),
                source_url=str(item.get("url") or ""),
            )
        )
    sorted_events = _dedupe_and_sort_events(events)
    if not sorted_events:
        raise ValueError("Claude 台账无有效事件")
    return ProviderRawData(
        key="claude",
        name="Claude",
        product="Claude / Claude Code",
        tracker_handle="@ClaudeDevs",
        source_name=source_label,
        fetched_at=fetched_at,
        events=sorted_events,
        total_count=len(sorted_events),
        scheduled_reset=ledger.get("scheduled_reset"),
        active_watch=ledger.get("active_watch"),
    )


def _format_agy_scope(models: Any, plans: Any) -> str:
    parts: list[str] = []
    if isinstance(models, list) and models:
        model_map = {"gemini": "Gemini", "claude": "Claude", "all": "全模型"}
        parts.append("/".join(model_map.get(str(m).lower(), str(m)) for m in models))
    if isinstance(plans, list) and plans:
        plan_map = {"all": "全部用户", "pro": "Pro", "ultra": "Ultra", "free": "Free"}
        parts.append("/".join(plan_map.get(str(p).lower(), str(p)) for p in plans))
    return " · ".join(parts)


async def _fetch_antigravity(
    client: httpx.AsyncClient,
    agg_payload: dict[str, Any] | None,
    fetched_at: str,
) -> ProviderRawData:
    # 主源：agyresets.com v1 API
    try:
        status_json, resets_json = await asyncio.gather(
            _get_json(client, AGY_STATUS_URL),
            _get_json(client, AGY_RESETS_URL),
        )
        sdata = status_json.get("data") or {}
        stats = sdata.get("stats") or {}
        events: list[ResetEvent] = []
        for item in resets_json.get("data") or []:
            if not isinstance(item, dict) or not item.get("announced_at"):
                continue
            src = item.get("source") or {}
            author = str(src.get("author") or "_mohansolo").lstrip("@")
            events.append(
                ResetEvent(
                    event_id=str(item.get("id") or item.get("announced_at")),
                    announced_at=str(item.get("announced_at")),
                    reset_type=_normalize_reset_type(item.get("kind")),
                    author=f"@{author}",
                    scope=_format_agy_scope(item.get("models"), item.get("plans")),
                    summary=_clean_text(item.get("note") or item.get("text")),
                    source_url=str(src.get("url") or ""),
                )
            )
        sorted_events = _dedupe_and_sort_events(events)
        if sorted_events:
            return ProviderRawData(
                key="antigravity",
                name="Antigravity",
                product="Google Antigravity",
                tracker_handle="@_mohansolo",
                source_name="agyresets.com",
                fetched_at=fetched_at,
                events=sorted_events,
                total_count=(
                    int(stats["total"]) if stats.get("total") else len(sorted_events)
                ),
                api_avg_interval_days=(
                    float(stats["avg_interval_days"])
                    if stats.get("avg_interval_days") is not None
                    else None
                ),
                api_median_interval_days=(
                    float(stats["median_interval_days"])
                    if stats.get("median_interval_days") is not None
                    else None
                ),
                api_longest_gap_days=(
                    float(stats["longest_gap_days"])
                    if stats.get("longest_gap_days") is not None
                    else None
                ),
                scheduled_reset=sdata.get("scheduled_reset"),
                active_watch=sdata.get("active_watch"),
            )
    except Exception as e:
        logger.warning(f"主源 agyresets.com 拉取失败，尝试备用源: {e}", "airest")

    # 备源 1：claude-resets.com 聚合接口
    if agg_payload:
        try:
            return _extract_agg_provider(
                agg_payload,
                "gemini",
                key="antigravity",
                name="Antigravity",
                product="Google Antigravity",
                default_handle="@_mohansolo",
                fetched_at=fetched_at,
            )
        except Exception as e:
            logger.warning(f"备源1 antigravity 聚合解析失败: {e}", "airest")

    # 备源 2：国内优先 CDN / 镜像台账（agy-ledger.json）
    ledger, source_label = await _fetch_ledger_with_mirrors(client, "agy-ledger.json")
    events = []
    for item in ledger.get("resets") or []:
        if not isinstance(item, dict) or not item.get("announced_at"):
            continue
        events.append(
            ResetEvent(
                event_id=str(item.get("id") or item.get("announced_at")),
                announced_at=str(item.get("announced_at")),
                reset_type=_normalize_reset_type(item.get("kind")),
                author="@_mohansolo",
                scope=_format_agy_scope(item.get("models"), item.get("plans")),
                summary=_clean_text(item.get("note") or item.get("text")),
                source_url=str(item.get("url") or ""),
            )
        )
    sorted_events = _dedupe_and_sort_events(events)
    if not sorted_events:
        raise ValueError("Antigravity 台账无有效事件")
    return ProviderRawData(
        key="antigravity",
        name="Antigravity",
        product="Google Antigravity",
        tracker_handle="@_mohansolo",
        source_name=source_label,
        fetched_at=fetched_at,
        events=sorted_events,
        total_count=len(sorted_events),
        scheduled_reset=ledger.get("scheduled_reset"),
        active_watch=ledger.get("active_watch"),
    )


def load_cached_providers() -> dict[str, ProviderRawData]:
    """从本地磁盘读取最近一次成功的抓取缓存"""
    if not CACHE_FILE.is_file():
        return {}
    try:
        payload = json.loads(CACHE_FILE.read_text(encoding="utf-8"))
        result: dict[str, ProviderRawData] = {}
        valid_fields = set(ResetEvent.__dataclass_fields__)
        for key, item in (payload.get("providers") or {}).items():
            events = [
                ResetEvent(**{k: v for k, v in ev.items() if k in valid_fields})
                for ev in item.get("events") or []
                if isinstance(ev, dict)
            ]
            raw = ProviderRawData(
                key=item["key"],
                name=item["name"],
                product=item["product"],
                tracker_handle=item.get("tracker_handle", ""),
                source_name=item.get("source_name", "本地缓存"),
                fetched_at=item.get("fetched_at", ""),
                events=events,
                total_count=item.get("total_count"),
                api_avg_interval_days=item.get("api_avg_interval_days"),
                api_median_interval_days=item.get("api_median_interval_days"),
                api_longest_gap_days=item.get("api_longest_gap_days"),
                scheduled_reset=item.get("scheduled_reset"),
                active_watch=item.get("active_watch"),
                from_cache=True,
            )
            result[key] = raw
        return result
    except Exception as e:
        logger.warning(f"读取本地缓存失败: {e}", "airest")
        return {}


def save_cached_providers(providers: dict[str, ProviderRawData]) -> None:
    """持久化最近一次成功的抓取数据"""
    try:
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        existing = load_cached_providers()
        merged = {k: asdict(v) for k, v in existing.items()}
        for key, item in providers.items():
            if not item.error and item.events:
                data = asdict(item)
                data["from_cache"] = False
                merged[key] = data
        CACHE_FILE.write_text(
            json.dumps(
                {
                    "updated_at": datetime.now(timezone.utc).isoformat(),
                    "providers": merged,
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
    except Exception as e:
        logger.warning(f"写入本地缓存失败: {e}", "airest")


async def fetch_all_providers(force: bool = False) -> list[ProviderRawData]:
    """并发获取 GPT / Claude / Antigravity 三家重置数据

    参数:
        force: 是否忽略短时缓存强制拉取最新数据

    返回:
        list[ProviderRawData]: 按固定顺序返回三家数据
    """
    cached = load_cached_providers()
    now_utc = datetime.now(timezone.utc)
    fetched_at = now_utc.isoformat()

    proxy = get_proxy()
    timeout_sec = get_request_timeout()
    client_timeout = httpx.Timeout(timeout_sec, connect=min(5.0, timeout_sec))

    async with httpx.AsyncClient(
        timeout=client_timeout,
        follow_redirects=True,
        proxy=proxy,
        headers={"User-Agent": USER_AGENT},
    ) as client:
        # 先拉取聚合源，既作为 Claude 主源也作为 Codex/Antigravity 零额外请求备源
        agg_payload: dict[str, Any] | None = None
        try:
            agg_payload = await _get_json(client, CLAUDE_RESETS_AGG_URL)
        except Exception as e:
            logger.debug(
                f"聚合源 claude-resets.com 拉取失败，各家将独立回退: {e}", "airest"
            )

        tasks = [
            _fetch_gpt(client, agg_payload, fetched_at),
            _fetch_claude(client, agg_payload, fetched_at),
            _fetch_antigravity(client, agg_payload, fetched_at),
        ]
        meta_defaults = [
            ("gpt", "GPT / Codex", "OpenAI Codex", "@thsottiaux (Tibo)"),
            ("claude", "Claude", "Claude / Claude Code", "@ClaudeDevs"),
            ("antigravity", "Antigravity", "Google Antigravity", "@_mohansolo"),
        ]
        results = await asyncio.gather(*tasks, return_exceptions=True)

    output: list[ProviderRawData] = []
    to_cache: dict[str, ProviderRawData] = {}
    for (key, name, product, handle), res in zip(meta_defaults, results, strict=True):
        if isinstance(res, ProviderRawData):
            output.append(res)
            to_cache[key] = res
        else:
            logger.error(f"拉取 {name} 重置数据全部失败: {res}", "airest")
            if key in cached and cached[key].events:
                fallback = cached[key]
                fallback.from_cache = True
                output.append(fallback)
            else:
                output.append(
                    ProviderRawData(
                        key=key,
                        name=name,
                        product=product,
                        tracker_handle=handle,
                        source_name="获取失败",
                        fetched_at=fetched_at,
                        error=str(res) or "网络请求失败",
                    )
                )
    if to_cache:
        save_cached_providers(to_cache)
    return output
