import nonebot
from nonebot.adapters import Bot
from nonebot.permission import SUPERUSER
from nonebot.plugin import PluginMetadata
from nonebot_plugin_alconna import Alconna, Arparma, on_alconna
from nonebot_plugin_apscheduler import scheduler
from nonebot_plugin_uninfo import Uninfo

from zhenxun.configs.utils import Command, PluginExtraData, RegisterConfig, Task
from zhenxun.services.log import logger
from zhenxun.utils.common_utils import CommonUtils
from zhenxun.utils.message import MessageUtils
from zhenxun.utils.platform import broadcast_group

from ._data_source import AiResetManager
from .config import CONFIG_MODULE, TASK_MODULE, TASK_NAME, get_push_time

__plugin_meta__ = PluginMetadata(
    name="AI重置推送",
    description="每日追踪并推送 GPT / Claude / Antigravity 官方额度重置动态与节奏推算",
    usage="""
    被动推送：
        开启 AI重置推送 / 关闭 AI重置推送
        开启后每日定时自动推送三家 AI 额度重置日报图片（昼夜样式随时间自动切换）

    手动查询：
        ai重置
        直接查询最新重置情况（结果缓存 5 分钟）
    """.strip(),
    extra=PluginExtraData(
        author="zhenxun",
        version="0.1.1",
        menu_type="订阅",
        commands=[
            Command(command="ai重置"),
            Command(command="推送ai重置"),
        ],
        tasks=[
            Task(
                module=TASK_MODULE,
                name=TASK_NAME,
                status=True,
                create_status=False,
                default_status=False,
            )
        ],
        configs=[
            RegisterConfig(
                module=CONFIG_MODULE,
                key="PUSH_TIME",
                value="10:00",
                help="每日被动推送时间，24小时制 HH:MM（如 10:00）",
                default_value="10:00",
                type=str,
            ),
            RegisterConfig(
                module=CONFIG_MODULE,
                key="REQUEST_TIMEOUT",
                value=10,
                help="拉取重置追踪接口的超时时间（秒）",
                default_value=10,
                type=int,
            ),
            RegisterConfig(
                module=CONFIG_MODULE,
                key="PROXY",
                value=None,
                help=(
                    "请求外部追踪站时使用的代理地址（留空则继承真寻全局 SYSTEM_PROXY）"
                ),
                default_value=None,
                type=str,
            ),
            RegisterConfig(
                module=CONFIG_MODULE,
                key="CACHE_TTL",
                value=300,
                help="手动查询时的内存缓存有效期（秒），定时推送固定强制刷新",
                default_value=300,
                type=int,
            ),
            RegisterConfig(
                module=CONFIG_MODULE,
                key="RECENT_WINDOW",
                value=8,
                help="推算近期重置节奏时参考的最近间隔样本数",
                default_value=8,
                type=int,
            ),
            RegisterConfig(
                module=CONFIG_MODULE,
                key="CUSTOM_FIGURE_DIR",
                value=None,
                help=(
                    "自定义立绘目录（可选，支持 day/night 子目录；"
                    "留空则使用内置真寻立绘）"
                ),
                default_value=None,
                type=str,
            ),
        ],
    ).to_dict(),
)

driver = nonebot.get_driver()

_query_matcher = on_alconna(
    Alconna("ai重置"),
    aliases={"AI重置", "重置日报", "ai重置日报"},
    priority=5,
    block=True,
)

_push_matcher = on_alconna(
    Alconna("推送ai重置"),
    aliases={"推送AI重置"},
    priority=5,
    block=True,
    permission=SUPERUSER,
)


async def _check_group(bot: Bot, group_id: str) -> bool:
    """检查群组是否开启了 AI重置推送 被动技能"""
    return not await CommonUtils.task_is_block(bot, TASK_MODULE, group_id)


async def push_daily_report(*, force: bool = True) -> None:
    """生成并向所有开启被动任务的群组推送每日 AI 重置日报"""
    try:
        image_bytes = await AiResetManager.render_report_image(force=force)
        message = MessageUtils.build_message(image_bytes)
        await broadcast_group(
            message,
            log_cmd=TASK_NAME,
            check_func=_check_group,
        )
        logger.info("每日 AI 重置日报推送完成", TASK_MODULE)
    except Exception as e:
        logger.error("每日 AI 重置日报推送失败", TASK_MODULE, e=e)


def _schedule_daily_job() -> None:
    """按当前配置注册或更新每日被动推送定时任务"""
    hour, minute = get_push_time()
    scheduler.add_job(
        push_daily_report,
        trigger="cron",
        hour=hour,
        minute=minute,
        id="zhenxun_plugin_airest_daily",
        replace_existing=True,
    )
    logger.info(
        f"已注册每日 AI 重置推送任务：{hour:02d}:{minute:02d}",
        TASK_MODULE,
    )


@driver.on_startup
async def _register_daily_job() -> None:
    """启动时按配置注册每日被动推送定时任务"""
    _schedule_daily_job()


if getattr(scheduler, "running", False):
    _schedule_daily_job()


@_query_matcher.handle()
async def _(session: Uninfo, arparma: Arparma):
    try:
        image_bytes = await AiResetManager.render_report_image(force=False)
        await MessageUtils.build_message(image_bytes).send()
        logger.info("查看 AI 重置日报", arparma.header_result, session=session)
    except Exception as e:
        logger.error(
            "生成 AI 重置日报失败", arparma.header_result, session=session, e=e
        )
        await MessageUtils.build_message(
            "AI 重置日报生成失败，请稍后重试或检查网络/代理配置。"
        ).send()


@_push_matcher.handle()
async def _(session: Uninfo, arparma: Arparma):
    await MessageUtils.build_message("正在拉取最新数据并推送 AI 重置日报...").send()
    await push_daily_report(force=True)
    logger.info("手动触发 AI 重置日报群推", arparma.header_result, session=session)
    await MessageUtils.build_message("AI 重置日报推送已完成。").send()
