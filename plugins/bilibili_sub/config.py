from datetime import datetime

from zhenxun.configs.config import Config
from zhenxun.configs.path_config import DATA_PATH
from zhenxun.configs.utils import RegisterConfig

MODULE = "bilibili_sub"
DATA_DIR = DATA_PATH / MODULE
CACHE_DIR = DATA_PATH / "cache" / MODULE
SETTINGS = {
    "CHECK_TIME": (15, "个人空间、投稿和番剧的核对间隔（分钟）"),
    "BATCH_SIZE": (8, "每轮最多处理的到期来源数，按最久未检查优先"),
    "LIVE_INTERVAL": (120, "直播状态批量检查间隔（秒，至少 60）"),
    "FEED_INTERVAL": (180, "Web 关注流检查间隔（秒，0 关闭）"),
    "APP_INTERVAL": (60, "已授权 DynSpace 对照间隔（分钟，0 关闭）"),
    "DELIVERY_LIMIT": (5, "每轮最多处理的投递条数，剩余内容留在队列"),
    "ENABLE_AT_ALL": (False, "允许有权限的 Bot 根据各目标设置 @全体"),
    "ENABLE_SLEEP_MODE": (True, "开启定时休眠"),
    "SLEEP_TIME_RANGE": ("01:00-07:30", "休眠时段，使用本机时间 HH:MM-HH:MM"),
    "COLLECT_DURING_SLEEP": (False, "休眠期间继续采集，仅暂停发送"),
    "ENABLE_AD_FILTER": (True, "过滤含推广标记和商品卡片的动态"),
    "ENABLE_DYNAMIC_IMAGE": (False, "在动态卡片中显示配图"),
    "DEFAULT_UP_PUSH_TYPES": (["dynamic", "video"], "新增 UP 订阅的默认类型"),
    "DEFAULT_LIVE_PUSH_TYPES": (["live"], "新增直播订阅的默认类型"),
    "CACHE_TTL_DAYS": (15, "卡片素材缓存保留天数"),
    "GROUP_BILIBILI_SUB_LEVEL": ("4", "群内管理 B 站订阅需要的权限等级"),
}

CONFIGS = [
    RegisterConfig(
        module=MODULE,
        key=key,
        value=value,
        default_value=value,
        help=help_text,
        type=list[str] if isinstance(value, list) else type(value),
    )
    for key, (value, help_text) in SETTINGS.items()
]


def setting(key: str):
    """按当前配置读取，未注册时使用同一份默认值。"""
    default = SETTINGS[key][0]
    value = Config.get_config(MODULE, key, default)
    return value if type(value) is type(default) else default


def limit(key: str, minimum: int, maximum: int) -> int:
    return max(minimum, min(maximum, setting(key)))


def sleeping() -> bool:
    """判断当前是否在休眠区间，支持跨午夜。"""
    if not setting("ENABLE_SLEEP_MODE"):
        return False
    try:
        start, stop = (
            datetime.strptime(t.strip(), "%H:%M").time()
            for t in setting("SLEEP_TIME_RANGE").split("-")
        )
    except ValueError:
        return False
    now = datetime.now().time()
    return (now >= start or now < stop) if start > stop else start <= now < stop
