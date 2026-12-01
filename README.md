# Saber 守卫（guard_saber）

群聊呼名必应 · 越权敏感请求拦截 · 撤回与漏网补撤 · 记忆向量补同步

适用平台：OneBot v11（aiocqhttp 等）。呼名守卫仅接管群聊；撤回拦截（含补撤守护）私聊与群聊皆生效。

## 四大职能

### 一、呼名守卫（Call Guard）
群聊中凡有人 @ 本账号，或呼称本账号之昵称（昵称由配置项 aliases 指定，用者按自身情况填写，留空则仅认 @），无论句式，一律标记必答并放行，交由天使之心强制应答、唤醒主脑一发作答，避免冷场；亦不劳模型自判，免核心重复回复。

### 二、敏感请求拦截（Sensitive Guard）
非管理员借点名令执行命令、读写文件、取图、发消息等敏感之事时，直接以固定文案回绝并截停，不经模型，杜绝越权执行。管理员（见 `master_ids`）不受此限。

### 三、撤回拦截（Recall Blocker）
1. 拦截 NapCat 等上报之撤回 notice 事件（`group_recall` / `friend_recall`），阻止其触发 AI 回复；
2. 发送前检查本条回复所对之用户消息是否已被撤回，若是则取消发送；
3. 经消息历史定位并撤回本账号已发出之相关回复；
4. 撤回后一段时间内以守护任务持续补撤漏网之段：候选回复交由模型判定相关性，仅撤相关者；模型不可用时回退时间窗判定；私聊与群聊皆仅撤本账号消息。

### 四、记忆向量补同步（Memory Sync）
天使记忆（p-memory）库内无后台线程，仅在启动时同步一次，运行期新写的记忆会长时间缺向量、语义检索取不到。本司职以同一数据目录打开该库（同进程共享句柄），注册嵌入回调后，于应答后与定时调用其 `embeddings.sync()` 补齐向量；不改任何第三方插件代码，仅调用其依赖库公开接口。库或提供商缺失时一律降级停用，不影响其余职能。

## 安装

- **插件市场**：在 AstrBot 管理面板「插件市场」搜索 `guard_saber` 安装；
- **仓库链接**：在「已安装 → 安装插件（+）」中填入
  `https://github.com/NimoXie15/astrbot_plugin_guard_saber`
- **手动**：下载仓库 zip，解压至 `data/plugins/astrbot_plugin_guard_saber`（目录名可自定，插件以 `metadata.yaml` 之 `name` 标识）。

除标准库与 AstrBot API 外，记忆向量补同步司职需天使记忆插件（angel_memory）的 p-memory 库；未安装或不可用时该司职自动停用，其余职能不受影响。

## 配置

于管理面板插件设置页填写，或编辑插件配置。主要项如下：

| 配置项 | 类型 | 默认 | 说明 |
| --- | --- | --- | --- |
| `master_ids` | list | `[]` | **管理员账号（QQ 号）列表**。唯此中之账号可执行敏感操作；**留空则视所有人为非管理员**，敏感之请一律回绝。请填使用者本人之账号。 |
| `enabled` | bool | `true` | 呼名守卫总开关 |
| `at_only` | bool | `false` | 仅在被 @ 时触发呼名守卫 |
| `aliases` | list | 空 | 触发呼名的昵称，大小写不敏感；请填使用者自身之昵称，留空则仅认 @ |
| `provider_id` | string | 空 | 呼名应答所用模型；留空用当前配置档案主对话模型 |
| `context_turns` | int | 12 | 呼名应答取用之群历史条数 |
| `system_prompt` | string | 空 | 呼名应答之人设提示词；留空用内置中性提示词（不指定角色） |
| `sensitive_guard_enabled` | bool | `true` | 非管理员敏感请求拦截开关 |
| `sensitive_patterns` | list | 内置三判据 | 敏感意图正则，命中任一即拦 |
| `refusal_text` | string | 内置 | 敏感请求之谢绝语 |
| `judge_provider_id` | string | 空 | 撤回相关性判定模型；留空用主对话模型 |
| `judge_enabled` | bool | `true` | 模型判定与撤回后补撤开关 |
| `guard_seconds` | int | 120 | 撤回后补撤守护时长（秒），低于 5 按 5 计 |
| `guard_poll_interval` | int | 2 | 补撤轮询间隔（秒），低于 0.5 按 0.5 计 |
| `memory_sync_enabled` | bool | `true` | 记忆向量补同步总开关 |
| `memory_sync_on_reply` | bool | `true` | 应答后触发一次补齐（受冷却约束） |
| `memory_sync_interval_seconds` | int | 900 | 定时补齐间隔（秒），低于 60 按 60 计 |
| `memory_sync_startup_delay_seconds` | int | 60 | 启动后首次补齐延迟（秒），0 为立即 |
| `memory_sync_cooldown_seconds` | int | 120 | 两次补齐的最小间隔（秒），0 为不冷却 |
| `memory_sync_embedding_provider_id` | string | 空 | 嵌入提供商 ID；留空读天使记忆配置，须一致 |
| `memory_sync_data_dir` | string | 空 | p-memory 数据目录；留空用默认 |
| `memory_sync_space_id` | string | 空 | 向量空间 ID；留空取库中现存空间 |

## 模型选择

呼名应答与撤回相关性判定皆可由 `provider_id` / `judge_provider_id` 分别指定模型；留空则统一用当前配置档案之主对话模型。普通使用者无特殊需求时无需填写。

## 隐私与免责

- 本插件默认不收集任何数据；日志仅落于本机插件数据目录（`saber.log`）。
- `master_ids` 请填使用者本人之账号，切勿填他人。
- 撤回补撤依赖消息历史与平台能力（如 NapCat），平台差异可能导致补撤延迟或漏撤，请知悉。
- 记忆向量补同步仅调用 p-memory 之公开接口，不改第三方插件代码；未装天使记忆时该司职静默停用。
- 本插件不内置任何特定人格；呼名应答之人设由 `system_prompt` 决定，留空则用内置中性提示词。名称与示例仅为作者喜好，供参考。

## 作者

NimoXie（NimoXie15）· 仓库：https://github.com/NimoXie15/astrbot_plugin_guard_saber