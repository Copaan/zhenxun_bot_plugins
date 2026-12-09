# zhenxun_plugin_airest

绪山真寻 Bot（Zhenxun Bot）被动推送插件：每日自动追踪并推送 **GPT / Codex**、**Claude**、**Antigravity** 三家官方公开额度重置动态，结合历史重置间隔推算近期窗口与等待进度，以真寻风格（支持昼夜自动切换）卡片图片发出。

## 安装方式

将整个 `zhenxun_plugin_airest` 目录放到真寻的插件目录下（例如 `zhenxun/plugins/zhenxun_plugin_airest`），重启真寻即可自动加载。

## 使用说明

### 被动推送（按群开关）

- 开启被动推送：`开启 AI重置推送`（或在 WebUI 被动任务管理中开启）
- 关闭被动推送：`关闭 AI重置推送`
- 每日默认 `10:00` 自动拉取最新数据并向已开启的群聊推送日报卡片（昼夜配色随时间段自动切换）

### 手动指令

| 指令 | 权限 | 说明 |
| --- | --- | --- |
| `ai重置` / `AI重置` / `重置日报` | 所有人 | 立即查看最新三家 AI 额度重置日报（数据缓存 5 分钟，昼夜模式自动切换） |
| `推送ai重置` | SUPERUSER | 立即向所有已开启被动的群聊推送一次日报 |

## 数据来源（国内网络优先 + 多源容错 + 本地缓存）

主接口均走国内可直连的 Cloudflare 节点，社区台账回退链优先走 **jsDelivr (`cdn.jsdelivr.net` / `fastly.jsdelivr.net`) → `gh-proxy.com` → `raw.githubusercontent.com`**，国内无代理环境亦可稳定获取：

| 订阅项 | 主源 | 备用源 |
| --- | --- | --- |
| **GPT / Codex** (`@thsottiaux`) | `codex-resets.com/api/v1/{status,resets}` | `claude-resets.com/api/resets` → jsDelivr / 镜像社区台账 |
| **Claude** (`@ClaudeDevs`) | `claude-resets.com/api/resets` + `clauderesets.com/api/v1/status` | `clauderesets.com/api/v1/resets` → jsDelivr / 镜像社区台账 |
| **Antigravity** (`@_mohansolo`) | `agyresets.com/api/v1/{status,resets}` | `claude-resets.com/api/resets` → jsDelivr / 镜像社区台账 |

任意单家全部源不可达时自动回退至本地最近一次成功缓存，不影响其余两家正常出图。

## 配置项（`config.yaml` → `zhenxun_plugin_airest`）

| 配置项 | 默认值 | 说明 |
| --- | --- | --- |
| `PUSH_TIME` | `"10:00"` | 每日被动推送时间（`HH:MM`） |
| `REQUEST_TIMEOUT` | `10` | 接口请求超时（秒） |
| `PROXY` | `null` | 单独代理地址；留空继承真寻 `SYSTEM_PROXY` |
| `CACHE_TTL` | `300` | 手动查询内存缓存有效期（秒） |
| `RECENT_WINDOW` | `8` | 推算近期重置节奏时参考的最近间隔数 |
| `CUSTOM_FIGURE_DIR` | `null` | 自定义立绘目录（支持 `day`/`night` 子目录；留空默认使用内置 `ui/mahiro` 昼夜立绘） |
