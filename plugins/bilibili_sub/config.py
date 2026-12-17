from datetime import datetime, timedelta
from hashlib import sha256
import re

from zhenxun.configs.config import Config
from zhenxun.configs.path_config import DATA_PATH
from zhenxun.configs.utils import RegisterConfig

from .channels import InvalidAction

MODULE = "bilibili_sub"
DATA_DIR = DATA_PATH / MODULE
CACHE_DIR = DATA_PATH / "cache" / MODULE
SETTINGS = {
    "CHECK_TIME": (15, "个人空间、投稿和番剧的核对间隔（分钟）"),
    "BATCH_SIZE": (8, "每轮最多处理的到期来源数，按最久未检查优先"),
    "LIVE_INTERVAL": (120, "直播状态批量检查间隔（秒，至少 60）"),
    "FEED_INTERVAL": (180, "Web 关注流检查间隔（秒，至少 60，0 关闭）"),
    "APP_INTERVAL": (60, "App 动态、公开投稿和番剧对照间隔（分钟，0 关闭）"),
    "ENABLE_APP_DETAIL_FALLBACK": (
        False,
        "Web 核对异常时尝试公开 App 动态详情，受上游限制时同域采集将冷却",
    ),
    "DELIVERY_LIMIT": (5, "每轮最多处理的投递条数，剩余内容留在队列"),
    "ENABLE_AT_ALL": (False, "允许有权限的 Bot 根据各目标设置 @全体"),
    "ENABLE_SLEEP_MODE": (False, "开启定时休眠，结束后每个会话首轮超过 3 条合并发送"),
    "SLEEP_TIME_RANGE": ("01:00-07:30", "休眠时段，使用本机时间 HH:MM-HH:MM"),
    "COLLECT_DURING_SLEEP": (False, "休眠期间继续采集，仅暂停发送"),
    "ENABLE_AD_FILTER": (True, "过滤含推广标记和商品卡片的动态"),
    "ENABLE_DYNAMIC_IMAGE": (True, "在动态、转发和合并摘要中显示动态配图"),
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


def sleep_times() -> tuple[str, str]:
    """读取本地时间段；无效配置不触发休眠。"""
    try:
        start, stop = (
            datetime.strptime(t.strip(), "%H:%M").strftime("%H:%M")
            for t in setting("SLEEP_TIME_RANGE").split("-")
        )
    except ValueError:
        return "", ""
    return start, stop


def sleep_window(now: datetime | None = None) -> tuple[int, int] | None:
    """返回当前休眠的起止秒数，包含开始、不包含结束，支持跨午夜。"""
    if not setting("ENABLE_SLEEP_MODE"):
        return None
    start, stop = sleep_times()
    if not start or start == stop:
        return None
    now = now or datetime.now()
    begin = now.replace(
        hour=int(start[:2]), minute=int(start[3:]), second=0, microsecond=0
    )
    end = now.replace(hour=int(stop[:2]), minute=int(stop[3:]), second=0, microsecond=0)
    if begin > end:
        if now < end:
            begin -= timedelta(days=1)
        else:
            end += timedelta(days=1)
    if begin <= now < end:
        return int(begin.timestamp()), int(end.timestamp())
    return None


def sleeping() -> bool:
    return sleep_window() is not None


def sleep_revision() -> str:
    """用三个全局选项的快照拒绝过期的表单。"""
    values = (
        setting("ENABLE_SLEEP_MODE"),
        setting("SLEEP_TIME_RANGE"),
        setting("COLLECT_DURING_SLEEP"),
    )
    return sha256(repr(values).encode()).hexdigest()[:24]


def save_sleep(fields: dict, revision: str):
    """校验并保存插件全局的休眠设置。"""
    if revision != sleep_revision():
        raise InvalidAction("休眠设置已变化，请刷新后再操作。")
    if (
        set(fields) != {"start", "end", "enabled", "collect"}
        or type(fields["enabled"]) is not bool
        or type(fields["collect"]) is not bool
    ):
        raise InvalidAction("请检查休眠设置。")
    start, end = fields["start"], fields["end"]
    for value in (start, end):
        if not isinstance(value, str) or not re.fullmatch(
            r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", value
        ):
            raise InvalidAction("请按 24 小时制填写时间，例如 23:30。")
    if start == end:
        raise InvalidAction("开始和结束时间不能相同。")
    updates = {
        "ENABLE_SLEEP_MODE": fields["enabled"],
        "SLEEP_TIME_RANGE": f"{start}-{end}",
        "COLLECT_DURING_SLEEP": fields["collect"],
    }
    previous = {key: setting(key) for key in updates}
    Config.get(MODULE)
    try:
        for key, value in updates.items():
            Config.set_config(MODULE, key, value)
        Config.save(save_simple_data=True)
    except Exception:
        for key, value in previous.items():
            Config.set_config(MODULE, key, value)
        raise InvalidAction("保存休眠设置失败，请检查配置目录。") from None
