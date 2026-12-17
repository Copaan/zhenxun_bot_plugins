import asyncio

import nonebot
from nonebot.plugin import PluginMetadata
from nonebot_plugin_apscheduler import scheduler

from zhenxun.configs.utils import PluginExtraData
from zhenxun.services.log import logger
from zhenxun.services.startup import startup_coordinator

from . import commands as commands
from .config import CONFIGS
from .data_source import maintain, scan, scan_live
from .delivery import drain, prune
from .network import close_session
from .subscriptions import enabled_profile, migrate
from .utils import clear_cache

__plugin_meta__ = PluginMetadata(
    name="B站订阅",
    description=(
        "按会话订阅哔哩哔哩动态、投稿、直播和番剧，"
        "支持 Web 和 App 扫码、定时休眠与投递核验。"
    ),
    usage="""
## B站订阅

群管理员可管理本群，私聊仅限超级用户。订阅后自动推送，首次采集不推历史。

* 添加订阅 678612 或 添加订阅UP 678612：动态和视频投稿。
* 添加订阅直播 678612 -a：按主播 UID 订阅开播并提醒全体。
* 添加订阅番剧 葬送的芙莉莲：按番名或季号订阅更新。
* 添加订阅 <B站链接>：自动识别空间、动态、视频、直播间或番剧。
* 查看订阅：查看当前会话的订阅编号和推送类型。
* 删除订阅 1 3：按编号移除当前会话的订阅。

多个编号用空格分隔。添加时末尾加 -a 设置群内全体提醒，需开启总开关且 Bot 有权限。
""".strip(),
    extra=PluginExtraData(
        author="HibiKier",
        version="2.5.0",
        superuser_help=(
            "WebUI → 插件 → 外置插件 → B站订阅："
            "登录、批量管理、过滤、采集、定时休眠和投递核验。"
        ),
        configs=CONFIGS,
    ).to_dict(),
)


async def _panel(params: dict, session: str):
    from .panel import panel

    return await panel(params, session)


async def _action(params: dict, session: str):
    from .panel import action

    return await action(params, session)


__webui__ = {
    "version": 1,
    "name": "B站订阅",
    "icon": "tv",
    "selections": ("peers", "selection"),
    "panel": _panel,
    "action": _action,
}


async def _run(task):
    if not startup_coordinator.runtime_ready:
        return
    try:
        await task()
    except Exception as exc:
        logger.warning(f"B站订阅 {task.__name__} 未完成：{type(exc).__name__}")


@scheduler.scheduled_job("interval", seconds=15, coalesce=True, max_instances=1)
async def check_subscriptions():
    await _run(scan)


@scheduler.scheduled_job("interval", seconds=20, coalesce=True, max_instances=1)
async def check_broadcasts():
    await _run(scan_live)


@scheduler.scheduled_job("interval", seconds=8, coalesce=True, max_instances=1)
async def send_queued():
    await _run(drain)


async def _accounts():
    if await enabled_profile():
        await migrate()
        await maintain()


@scheduler.scheduled_job("interval", minutes=10, coalesce=True, max_instances=1)
async def maintain_accounts():
    await _run(_accounts)


@scheduler.scheduled_job("cron", hour=4, minute=0, coalesce=True, max_instances=1)
async def cleanup_bilibili_sub_cache():
    if startup_coordinator.runtime_ready:
        await _run(prune)
        await asyncio.to_thread(clear_cache)


@nonebot.get_driver().on_shutdown
async def _shutdown_bilibili_sub():
    await close_session()
