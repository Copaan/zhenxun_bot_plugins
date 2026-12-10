import asyncio
from datetime import date, datetime
import hashlib
from pathlib import Path
import re
from typing import Any
import xml.etree.ElementTree as ET

from zhdate import ZhDate

from zhenxun import ui
from zhenxun.configs.config import BotConfig, Config
from zhenxun.services.help_service import is_night_mode
from zhenxun.services.log import logger
from zhenxun.utils.http_utils import AsyncHttpx

from .config import REPORT_PATH, Anime, Hitokoto, SixData
from .date import get_festivals_dates

_LEADING_INDEX_RE = re.compile(r"^\s*\d+\s*[\.、\)）]\s*")
_RES_DIR = Path(__file__).parent / "mahiro_report" / "res"


def _clean_news_item(text: str | None) -> str:
    """去除新闻条目开头的重复序号与多余空白"""
    if not text:
        return ""
    cleaned = " ".join(str(text).split())
    return _LEADING_INDEX_RE.sub("", cleaned).strip() or cleaned


def _asset_uri(path: Path) -> str:
    return path.resolve().as_uri() if path.is_file() else ""


def _is_valid_image_bytes(data: bytes) -> bool:
    """校验下载内容是否为常见图片二进制，避免把 HTML 重定向/错误页写入封面缓存"""
    if len(data) < 12:
        return False
    return data.startswith(
        (b"\xff\xd8\xff", b"\x89PNG\r\n\x1a\n", b"GIF87a", b"GIF89a")
    ) or (data.startswith(b"RIFF") and data[8:12] == b"WEBP")


class Report:
    hitokoto_url = "https://v1.hitokoto.cn/?c=a"
    alapi_url = "https://v3.alapi.cn/api/zaobao"
    six_url = "https://60s.viki.moe/v2/60s"  # 如域名无法访问，可使用公共实例: https://docs.60s-api.viki.moe/7306811m0
    bili_url = "https://s.search.bilibili.com/main/hotword"
    it_url = "https://www.ithome.com/rss/"
    anime_url = "https://api.bgm.tv/calendar"
    cover_path = REPORT_PATH / "covers"

    week = {  # noqa: RUF012
        0: "一",
        1: "二",
        2: "三",
        3: "四",
        4: "五",
        5: "六",
        6: "日",
    }
    _lock = asyncio.Lock()
    _daily_cache: tuple[date, dict[str, Any]] | None = None

    @classmethod
    def reset_today_cache(cls) -> bool:
        """清除今日真寻日报的图片与数据缓存

        返回:
            bool: 是否清除了至少一个缓存文件或内存缓存
        """
        today = datetime.now().date()
        removed = False
        if cls._daily_cache is not None:
            cls._daily_cache = None
            removed = True
        for pattern in (f"{today}*.jpg", f"{today}*.png"):
            for path in REPORT_PATH.glob(pattern):
                if path.is_file():
                    path.unlink(missing_ok=True)
                    removed = True
        return removed

    @classmethod
    def _get_cover_cache_file(cls, url: str) -> Path:
        suffix = Path(url.split("?", 1)[0]).suffix.lower()
        if suffix not in {".jpg", ".jpeg", ".png", ".webp", ".gif"}:
            suffix = ".jpg"
        digest = hashlib.sha1(url.encode("utf-8")).hexdigest()
        return cls.cover_path / f"{digest}{suffix}"

    @classmethod
    async def _cache_anime_cover(cls, title: str, url: str) -> str:
        if not url:
            return ""
        if url.startswith("http://"):
            url = "https://" + url[len("http://") :]
        local_file = cls._get_cover_cache_file(url)
        if local_file.exists():
            if _is_valid_image_bytes(local_file.read_bytes()):
                return local_file.resolve().as_uri()
            local_file.unlink(missing_ok=True)
        try:
            cls.cover_path.mkdir(parents=True, exist_ok=True)
            image_bytes = await AsyncHttpx.get_content(
                url,
                headers={
                    "Referer": "https://bgm.tv/",
                    "User-Agent": "Mozilla/5.0",
                },
                timeout=20,
            )
            if not image_bytes or not _is_valid_image_bytes(image_bytes):
                return ""
            local_file.write_bytes(image_bytes)
            return local_file.resolve().as_uri()
        except Exception as e:
            logger.warning(f"缓存新番封面失败: {title} -> {url}: {e}")
            return ""

    @classmethod
    def _build_static_assets(cls) -> dict[str, Any]:
        icon_dir = _RES_DIR / "icon"
        return {
            "font_fangtang_uri": _asset_uri(_RES_DIR / "font" / "SSFangTangTi.ttf"),
            "icons": {
                "fish": _asset_uri(icon_dir / "fish.png"),
                "bilibili": _asset_uri(icon_dir / "bilibili.png"),
                "bgm": _asset_uri(icon_dir / "bgm.png"),
                "six": _asset_uri(icon_dir / "60.png"),
                "it": _asset_uri(icon_dir / "it.png"),
                "hitokoto": _asset_uri(icon_dir / "hitokoto.png"),
            },
        }

    @classmethod
    def build_template_data(
        cls,
        payload: dict[str, Any],
        *,
        night: bool,
        full_show: bool,
    ) -> dict[str, Any]:
        """组装传给真寻日报模板的完整渲染上下文

        参数:
            payload: 原始抓取数据字典
            night: 是否使用夜间模式
            full_show: 是否完整换行展示资讯内容

        返回:
            dict[str, Any]: 模板上下文数据
        """
        festivals = payload.get("data_festival") or []
        next_festival = festivals[0] if festivals else None
        other_festivals = festivals[1:] if len(festivals) > 1 else []

        bili_items = [
            str(item).strip()
            for item in (payload.get("data_bili") or [])
            if str(item).strip()
        ][:10]
        six_items = [
            cleaned
            for item in (payload.get("data_six") or [])
            if (cleaned := _clean_news_item(item))
        ]
        it_items = [
            cleaned
            for item in (payload.get("data_it") or [])
            if (cleaned := _clean_news_item(item))
        ]
        anime_items = [
            {"title": str(title).strip(), "image": str(image or "")}
            for title, image in (payload.get("data_anime") or [])
            if str(title).strip()
        ][:8]

        stats = [
            {
                "num": f"{next_festival[0]} 天" if next_festival else "--",
                "label": f"距{next_festival[1]}" if next_festival else "摸鱼日历",
            },
            {"num": f"{len(anime_items)} 部", "label": "今日新番"},
            {"num": f"{len(bili_items)} 条", "label": "B站热点"},
        ]
        assets = cls._build_static_assets()
        return {
            "night": night,
            "bot_nickname": BotConfig.self_nickname,
            "week": payload["week"],
            "date": str(payload["date"]),
            "zh_date": payload["zh_date"],
            "full_show": full_show,
            "stats": stats,
            "next_festival": (
                {"days": next_festival[0], "name": next_festival[1]}
                if next_festival
                else None
            ),
            "other_festivals": [
                {"days": item[0], "name": item[1]} for item in other_festivals
            ],
            "bili_items": bili_items,
            "anime_items": anime_items,
            "six_items": six_items,
            "it_items": it_items,
            "hitokoto": str(payload.get("data_hitokoto") or "").strip(),
            "hitokoto_from": str(payload.get("data_hitokoto_from") or "").strip(),
            **assets,
        }

    @classmethod
    async def _fetch_daily_payload(cls, now: datetime) -> dict[str, Any]:
        today = now.date()
        if cls._daily_cache is not None and cls._daily_cache[0] == today:
            return cls._daily_cache[1]

        zhdata = ZhDate.from_datetime(now)
        hitokoto_res, bili, six, it, anime = await asyncio.gather(
            cls.get_hitokoto(),
            cls.get_bili(),
            cls.get_six(),
            cls.get_it(),
            cls.get_anime(),
        )
        hitokoto_text, hitokoto_from = hitokoto_res
        payload = {
            "data_festival": get_festivals_dates(),
            "data_hitokoto": hitokoto_text,
            "data_hitokoto_from": hitokoto_from,
            "data_bili": bili,
            "data_six": six,
            "data_anime": anime,
            "data_it": it,
            "week": cls.week[now.weekday()],
            "date": today,
            "zh_date": zhdata.chinese().split()[0][5:],
        }
        cls._daily_cache = (today, payload)
        return payload

    @classmethod
    async def render_from_payload(
        cls,
        payload: dict[str, Any],
        *,
        night_override: bool | None = None,
        full_show_override: bool | None = None,
    ) -> bytes:
        """根据给定数据直接渲染日报图片字节"""
        night = is_night_mode() if night_override is None else night_override
        if full_show_override is None:
            full_show = Config.get_config("mahiro_report", "FULL_SHOW")
            if full_show is None:
                full_show = Config.get_config("mahiro_report", "full_show")
            full_show_flag = bool(full_show)
        else:
            full_show_flag = full_show_override

        data = cls.build_template_data(payload, night=night, full_show=full_show_flag)
        template_path = Path(__file__).parent / "mahiro_report" / "main.html"
        return await ui.render_template(
            template_path,
            data=data,
            clip_selector=".page",
            clip_padding=0,
            disable_animations=True,
            viewport={"width": 800, "height": 1600},
        )

    @classmethod
    async def get_report_image(cls, *, night_override: bool | None = None) -> Path:
        """获取今日真寻日报图片文件路径（按昼夜分别缓存）

        参数:
            night_override: 可选覆盖昼夜模式（None 时自动跟随真寻昼夜配置）

        返回:
            Path: 渲染好的图片路径
        """
        now = datetime.now()
        today = now.date()
        night = is_night_mode() if night_override is None else night_override
        theme_key = "night" if night else "day"
        file = REPORT_PATH / f"{today}_{theme_key}.jpg"
        if file.exists():
            return file

        async with cls._lock:
            if file.exists():
                return file

            for old_file in (*REPORT_PATH.glob("*.png"), *REPORT_PATH.glob("*.jpg")):
                if old_file.is_file() and not old_file.name.startswith(f"{today}_"):
                    old_file.unlink(missing_ok=True)

            payload = await cls._fetch_daily_payload(now)
            image_bytes = await cls.render_from_payload(payload, night_override=night)
            temp_file = REPORT_PATH / f".{today}_{theme_key}.jpg.tmp"
            temp_file.write_bytes(image_bytes)
            temp_file.replace(file)
            return file

    @classmethod
    async def get_hitokoto(cls) -> tuple[str, str]:
        """获取今日一言及出处"""
        try:
            res = await AsyncHttpx.get(cls.hitokoto_url)
            raw = res.json()
            data = Hitokoto(**raw)
            source = str(raw.get("from") or data.from_who or "").strip()
            return data.hitokoto, source
        except Exception as e:
            logger.error(f"获取今日一言失败: {e}")
            return "获取今日一言失败 QAQ", ""

    @classmethod
    async def get_bili(cls) -> list[str]:
        """获取B站热点"""
        try:
            res = await AsyncHttpx.get(cls.bili_url)
            data = res.json()
            return [item["keyword"] for item in data["list"]]
        except Exception as e:
            logger.error(f"获取B站热点失败: {e}")
            return ["获取B站热点失败 QAQ"]

    @classmethod
    async def get_alapi_data(cls) -> list[str]:
        """获取alapi数据"""
        token = Config.get_config("alapi", "ALAPI_TOKEN")
        payload = {"token": token, "format": "json"}
        headers = {"Content-Type": "application/x-www-form-urlencoded"}
        try:
            res = await AsyncHttpx.post(cls.alapi_url, data=payload, headers=headers)
            if res.status_code != 200:
                return ["Error: Unable to fetch data"]
            data = res.json()
            news_items = data.get("data", {}).get("news", [])
            return news_items[:11] if len(news_items) > 11 else news_items
        except Exception as e:
            logger.error(f"获取alapi数据失败: {e}")
            return ["获取alapi数据失败 QAQ"]

    @classmethod
    async def get_six(cls) -> list[str]:
        """获取60S读世界"""
        if Config.get_config("alapi", "ALAPI_TOKEN"):
            return await cls.get_alapi_data()
        try:
            res = await AsyncHttpx.get(cls.six_url)
            data = SixData(**res.json())
            return data.data.news[:11] if len(data.data.news) > 11 else data.data.news
        except Exception as e:
            logger.error(f"获取60S读世界失败: {e}")
            return ["获取60S读世界失败 QAQ"]

    @classmethod
    async def get_it(cls) -> list[str]:
        """获取IT资讯"""
        try:
            res = await AsyncHttpx.get(cls.it_url)
            root = ET.fromstring(res.text)
            titles = []
            for item in root.findall("./channel/item"):
                title_element = item.find("title")
                if title_element is not None and title_element.text:
                    titles.append(title_element.text)
            return titles[:11] if len(titles) > 11 else titles
        except Exception as e:
            logger.error(f"获取IT资讯失败: {e}")
            return ["获取IT资讯失败 QAQ"]

    @classmethod
    async def get_anime(cls) -> list[tuple[str, str]]:
        """获取今日新番"""
        try:
            res = await AsyncHttpx.get(cls.anime_url)
            data_list = []
            payload = res.json()
            target_weekday_id = datetime.now().weekday() + 1
            anime_raw = next(
                (
                    item
                    for item in payload
                    if item.get("weekday", {}).get("id") == target_weekday_id
                ),
                payload[-1] if payload else None,
            )
            if not anime_raw:
                return [("获取今日新番失败 QAQ", "")]
            anime = Anime(**anime_raw)
            anime_items = anime.items[:8]
            titles = [data.name_cn or data.name for data in anime_items]
            images = await asyncio.gather(
                *[
                    cls._cache_anime_cover(title, data.image)
                    for title, data in zip(titles, anime_items, strict=True)
                ]
            )
            data_list.extend(zip(titles, images, strict=True))
            return data_list
        except Exception as e:
            logger.error(f"获取今日新番失败: {e}")
            return [("获取今日新番失败 QAQ", "")]
