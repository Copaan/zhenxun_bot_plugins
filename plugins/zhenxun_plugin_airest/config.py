from pathlib import Path

from zhenxun.configs.config import Config
from zhenxun.configs.path_config import DATA_PATH

PLUGIN_DIR = Path(__file__).parent
TEMPLATE_PATH = PLUGIN_DIR / "templates" / "main.html"
CACHE_DIR = DATA_PATH / "airest"
CACHE_FILE = CACHE_DIR / "reset_cache.json"

TASK_MODULE = "airest"
TASK_NAME = "AI重置推送"
CONFIG_MODULE = "zhenxun_plugin_airest"

DEFAULT_PROVIDERS = ["gpt", "claude", "antigravity"]


def get_push_time() -> tuple[int, int]:
    """获取每日推送的小时与分钟

    返回:
        tuple[int, int]: (小时, 分钟)
    """
    raw = str(Config.get_config(CONFIG_MODULE, "PUSH_TIME", "10:00") or "10:00").strip()
    try:
        hour_str, minute_str = raw.split(":", 1)
        hour = max(0, min(23, int(hour_str)))
        minute = max(0, min(59, int(minute_str)))
        return hour, minute
    except (ValueError, TypeError):
        return 10, 0


def get_request_timeout() -> float:
    """获取接口请求超时时间（秒）"""
    value = Config.get_config(CONFIG_MODULE, "REQUEST_TIMEOUT", 10)
    try:
        return max(3.0, float(value))
    except (ValueError, TypeError):
        return 10.0


def get_proxy() -> str | None:
    """获取网络代理配置，未单独配置时回退到全局代理"""
    proxy = Config.get_config(CONFIG_MODULE, "PROXY", None)
    if proxy:
        return str(proxy).strip()
    global_proxy = Config.get_config("zhenxun", "SYSTEM_PROXY", None)
    return str(global_proxy).strip() if global_proxy else None


def get_cache_ttl() -> int:
    """获取手动查询时的内存/磁盘缓存有效期（秒）"""
    value = Config.get_config(CONFIG_MODULE, "CACHE_TTL", 300)
    try:
        return max(0, int(value))
    except (ValueError, TypeError):
        return 300


def get_recent_window() -> int:
    """获取用于推算近期节奏的历史样本间隔数"""
    value = Config.get_config(CONFIG_MODULE, "RECENT_WINDOW", 8)
    try:
        return max(3, min(20, int(value)))
    except (ValueError, TypeError):
        return 8


def get_custom_figure_dir() -> Path | None:
    """获取自定义立绘目录（可选，空则使用真寻内置 mahiro 立绘）"""
    raw = Config.get_config(CONFIG_MODULE, "CUSTOM_FIGURE_DIR", None)
    if not raw:
        return None
    path = Path(str(raw).strip())
    return path if path.is_dir() else None
