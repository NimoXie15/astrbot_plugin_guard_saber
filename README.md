# Saber守卫（guard_saber）

群聊呼名必应 · 越权敏感请求拦截 · 撤回与漏网补撤

适用平台：OneBot v11（aiocqhttp 等）。仅接管群聊呼名与撤回相关事项，私聊仍走原有链路。

## 三大职能

### 一、呼名守卫（Call Guard）
群聊中凡有人 @ 吾方，或直呼昵称（默认 Saber / saber / SABER / 阿尔托莉雅 / 吾王），无论句式，一律标记必答并放行，交由天使之心强制应答、唤醒主脑一发作答，避免冷场；亦不劳模型自判，免核心重复回复。

### 二、敏感请求拦截（Sensitive Guard）
非御主借点名令吾执行命令、读写文件、取图、发消息等敏感之事时，直接以固定文案回绝并截停，不经模型，杜绝越权执行。御主本人（见 `master_ids`）不受此限。

### 三、撤回拦截（Recall Blocker）
1. 拦截 NapCat 等上报之撤回 notice 事件（`group_recall` / `friend_recall`），阻止其触发 AI 回复；
2. 发送前检查本条回复所对之用户消息是否已被撤回，若是则取消发送；
3. 经消息历史定位并撤回吾方已发出之相关回复；
4. 撤回后一段时间内以守护任务持续补撤漏网之段：候选回复交由模型判定相关性，仅撤相关者；模型不可用时回退时间窗判定；群聊仅撤吾方消息。

## 安装

- **插件市场**：在 AstrBot 管理面板「插件市场」搜索 `guard_saber` 安装；
- **仓库链接**：在「已安装 → 安装插件（+）」中填入
  `https://github.com/NimoXie15/astrbot_plugin_guard_saber`
- **手动**：下载仓库 zip，解压至 `data/plugins/astrbot_plugin_guard_saber`（目录名可自定，插件以 `metadata.yaml` 之 `name` 标识）。

无第三方 Python 依赖，仅用标准库与 AstrBot API。

## 配置

于管理面板插件设置页填写，或编辑插件配置。主要项如下：

| 配置项 | 类型 | 默认 | 说明 |
| --- | --- | --- | --- |
| `master_ids` | list | `[]` | **御主账号（QQ 号）列表**。唯此中之账号可令吾执行敏感操作；**留空则视所有人为非御主**，敏感之请一律回绝。请填使用者本人之账号。 |
| `enabled` | bool | `true` | 呼名守卫总开关 |
| `at_only` | bool | `false` | 仅在被 @ 时触发呼名守卫 |
| `aliases` | list | Saber 等五 | 触发呼名的昵称，大小写不敏感 |
| `provider_id` | string | 空 | 呼名应答所用模型；留空用当前配置档案主对话模型 |
| `context_turns` | int | 12 | 呼名应答取用之群历史条数 |
| `system_prompt` | string | 空 | 呼名应答之人设提示词；留空用内置 Saber 人设 |
| `sensitive_guard_enabled` | bool | `true` | 敏感请求拦截开关 |
| `sensitive_patterns` | list | 内置三判据 | 敏感意图正则，命中任一即拦 |
| `refusal_text` | string | 内置 | 敏感请求之谢绝语 |
| `judge_provider_id` | string | 空 | 撤回相关性判定模型；留空用主对话模型 |
| `judge_enabled` | bool | `true` | 模型判定与撤回后补撤开关 |
| `guard_seconds` | int | 120 | 撤回后补撤守护时长（秒），低于 5 按 5 计 |
| `guard_poll_interval` | int | 2 | 补撤轮询间隔（秒），低于 0.5 按 0.5 计 |

## 模型选择

呼名应答与撤回相关性判定皆可由 `provider_id` / `judge_provider_id` 分别指定模型；留空则统一用当前配置档案之主对话模型。普通使用者无特殊需求时无需填写。

## 隐私与免责

- 本插件默认不收集任何数据；日志仅落于本机插件数据目录（`saber.log`）。
- `master_ids` 请填使用者本人之账号，切勿填他人。
- 撤回补撤依赖消息历史与平台能力（如 NapCat），平台差异可能导致补撤延迟或漏撤，请知悉。

## 作者

NimoXie（NimoXie15）· 仓库：https://github.com/NimoXie15/astrbot_plugin_guard_saber