"""
SaberGuard 插件（守卫插件）

一职而司三事：

一、呼名守卫（Call Guard）
   群聊中凡有人 @ 本账号，或直呼本账号之昵称，无论句式，一律标记必答并放行
   （event.set_extra("angelheart_must_reply", True)）；由天使之心读此标记强制必答、
   唤醒核心一发作答。既不劳模型自判，亦免核心重复回复。私聊不接管，仍走原有链路。

二、敏感请求拦截（Sensitive Guard）
   非管理员借点名令执行命令、读写文件、取图、发消息等敏感之事时，本插件径以固定
   文案回绝并截停事件，不经天使之心与模型，杜绝越权执行。管理员（见 MASTER_IDS）
   不受此限。

三、撤回拦截（Recall Blocker）
   1. 拦截 NapCat 上报之撤回 notice 事件（group_recall / friend_recall），
      阻止其触发 AI 回复；
   2. 发送前检查本条回复所对之用户消息是否已被撤回，若是则取消发送（方案 A）；
   3. 经消息历史定位并撤回本账号已发出之相关回复（方案 B）；
   4. 撤回后一段时间内以守护任务持续补撤漏网之段（方案 C，私聊与群聊皆启用）：
      候选回复交由 LLM 判定相关性，仅撤相关者；模型不可用时回退时间窗判定
      （只撤撤回前已发出者）；群聊仅撤本账号（自身 ID）消息。

事件优先级：撤回记录与拦截（priority=2000）先于呼名守卫（priority=1000），
俾使呼名之消息亦入记录，且撤回事件先被截停，不劳守卫再过问。

四、记忆向量补同步（Memory Sync）
   p-memory 库内无后台线程，向量补齐须由使用方主动调用；天使记忆仅在启动时
   调一次 sync，故运行期新写的记忆缺向量、语义检索取不到。本插件以同一数据
   目录打开该库（同进程共享句柄），注册嵌入回调后于应答后／定时调用
   embeddings.sync() 补齐。不改任何第三方插件代码；异常皆降级并记日志。
"""

import asyncio
import logging
import re
import time
from pathlib import Path

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import Context, Star, register
from astrbot.core import AstrBotConfig
from astrbot.core.message.components import Plain
from astrbot.core.message.message_event_result import MessageChain
from astrbot.core.platform.message_type import MessageType

try:  # AstrBot 以包形式载入本插件，优先相对导入同目录模块
    from .memory_sync import MemorySyncManager
except ImportError:  # 兜底：按脚本目录直导入（开发/单文件调试时）
    import sys as _sys

    _sys.path.insert(0, str(Path(__file__).resolve().parent))
    from memory_sync import MemorySyncManager

# 本插件数据目录名（日志落盘用）：随实际安装目录名，避免改名或异目录安装时失配
PLUGIN_DATA_DIR = Path(__file__).resolve().parent.name

# 本插件版本（修改本文件后递增；metadata.yaml 同步，便于据日志自核）
__version__ = "4.29.8"

# ------------------------------------------------------------------
# 呼名守卫参数
# ------------------------------------------------------------------
# 触发后构造上下文所取的历史消息条数
DEFAULT_CONTEXT_TURNS = 12
# 历史文本单条最大长度，免得提示词过长
MAX_HISTORY_TEXT = 400

# 呼名应答所用之默认提示词：仅作功能性约束，不指定任何具体角色，
# 以免使用者误以为本插件内置了某一特定人格
DEFAULT_SYSTEM_PROMPT = (
    "你是群聊中的 AI 助手，请以上述身份直接回应当前消息；"
    "不必解释你的身份，也不要输出任何决策用的标记或 JSON。"
)

# 默认昵称（大小写不敏感匹配）：默认为空，由使用者于配置中自填
DEFAULT_ALIASES: list[str] = []

# ------------------------------------------------------------------
# 敏感请求拦截参数
# ------------------------------------------------------------------
# 管理员账号：唯一可执行电脑操作、管理指令、读写私密文件之人。
# 为免泄露隐私与越权，已改为配置项 master_ids（默认空），由使用者自填。

# 非管理员敏感请求之默认谢绝语
DEFAULT_REFUSAL_TEXT = (
    "抱歉，此类操作仅限管理员发起，恕难从命。"
)

# 敏感执行意图之判据：动词 + 技术对象（正则，任合即视为敏感）
DEFAULT_SENSITIVE_PATTERNS = [
    r"(执行|运行|跑|列出|列一下|查看|读取|打开|删除|删掉|修改|覆盖|下载|重启|"
    r"关闭|停止|启动|切换|发送|转发|取|拿|查|找|搜)"
    r"[^。！？\n]{0,12}"
    r"(命令|指令|代码|脚本|程序|终端|shell|cmd|ls|dir|python|文件|目录|文件夹|"
    r"workspace|配置|日志|服务|插件|系统|截图|图片|图)",
    r"(发送|发|转发|交给|发给)[^。！？\n]{0,10}"
    r"(群|大家|他人|别人|某人|他|她|QQ|qq|微信)",
    r"(发|传|送|交)[^。！？\n]{0,8}(文件|图片|消息|报告|资料)"
    r"[^。！？\n]{0,8}(给|到|至)",
]

# ------------------------------------------------------------------
# 撤回拦截参数
# ------------------------------------------------------------------
# OneBot v11 / NapCat 的撤回事件以 notice_type 标识
RECALL_NOTICE_TYPES = frozenset({"group_recall", "friend_recall"})

# 撤回记录的保留时长（秒）：回复生成耗时通常在此期间内
RECALLED_TTL = 300
# 用户消息记录的保留时长（秒）
MSG_SEEN_TTL = 3600
# 已发回复可被撤回的最大年龄（秒）：超出则不处理，避免误删无关消息
REPLY_MAX_AGE = 600
# 每次撤回最多处理的回复条数
MAX_DELETE_PER_RECALL = 20

# 用户消息文本快照的最大长度
TEXT_SNAPSHOT_MAX = 1000
# 交给判定模型的单条文本最大长度
JUDGE_TEXT_MAX = 800

# 补撤守护默认参数
DEFAULT_GUARD_SECONDS = 120
DEFAULT_GUARD_POLL = 2.0
# 守护时长与轮询间隔之下限（防止配置为空转或频繁空撤）
MIN_GUARD_SECONDS = 5.0
MIN_GUARD_POLL = 0.5
# 判定模型缺失时的重试间隔（秒）
PROVIDER_RETRY_INTERVAL = 10.0

# 事件优先级：记录/拦截先于呼名判定
PRIO_NOTICE = 2000
PRIO_GUARD = 1000

# ------------------------------------------------------------------
# 先复盘触发参数（御主私聊关键词 → 作答前强制回顾）
# ------------------------------------------------------------------
# 触发词：御主私聊消息含其一，即先行回顾并注入系统提示
DEFAULT_PREFLIGHT_KEYWORDS = [
    "重启完毕", "重启成功", "重启完成", "继续", "接着", "复述", "回顾",
]
# 复盘标记之有效时长（秒），超时则不再注入
PREFLIGHT_TTL = 600
# 复盘所取近日往来之时间窗（分钟）
PREFLIGHT_WINDOW_MIN = 30
# 每类记录最多取用条数
PREFLIGHT_MAX_LINES = 8


@register(
    "guard_saber",
    "Saber",
    "守卫插件：一司呼名守卫，群聊中凡 @ 本账号或直呼昵称，无论句式一律标记必答并放行，"
    "交天使之心强制应答，避免冷场；二司敏感请求拦截，非管理员借点名令执行命令、"
    "读写文件等敏感之事时，以固定文案回绝并截停，杜绝越权；"
    "三司撤回拦截，拦截撤回通知、发送前取消针对已撤消息的回复、"
    "撤回已发出之相关回复，并于撤回后按模型判定持续补撤漏网分段；"
    "四司记忆向量补同步。",
    "2.0.0",
)
class SaberPlugin(Star):
    def __init__(self, context: Context, config: AstrBotConfig):
        super().__init__(context)

        # ---------------- 撤回拦截状态 ----------------
        # 已被撤回的用户消息 QQ message_id -> 撤回时刻
        self.recalled: dict[str, float] = {}
        # 用户消息 QQ message_id -> (消息时间戳, 会话标识, 文本快照, 发送者)
        self.msg_seen: dict[str, tuple[float, str, str, str]] = {}
        # 已撤回的本账号消息 QQ message_id（避免重复删除）
        self.deleted: set[str] = set()
        # 补撤守护任务
        self.guard_tasks: set = set()
        # 回复轮次记录：会话标识 -> [(轮次开始时刻, 触发回复的用户消息 ID)]
        # 用于区分「被撤消息所引发的旧回复」与「其后新消息引发的新回复」
        self.reply_rounds: dict[str, list[tuple[float, str]]] = {}

        # 相关性判定模型：留空则使用当前配置档案的主对话模型
        self.judge_provider_id = str(config.get("judge_provider_id", "") or "").strip()
        self.judge_enabled = bool(config.get("judge_enabled", True))
        try:
            self.guard_seconds = float(
                config.get("guard_seconds", DEFAULT_GUARD_SECONDS)
            )
        except (TypeError, ValueError):
            self.guard_seconds = DEFAULT_GUARD_SECONDS
        if self.guard_seconds < MIN_GUARD_SECONDS:
            self.guard_seconds = MIN_GUARD_SECONDS
        try:
            self.guard_poll = float(
                config.get("guard_poll_interval", DEFAULT_GUARD_POLL)
            )
        except (TypeError, ValueError):
            self.guard_poll = DEFAULT_GUARD_POLL
        if self.guard_poll < MIN_GUARD_POLL:
            self.guard_poll = MIN_GUARD_POLL

        # ---------------- 呼名守卫配置 ----------------
        # 配置键沿用旧名 enabled，语义为「呼名守卫总开关」
        self.guard_enabled = bool(config.get("enabled", True))
        self.at_only = bool(config.get("at_only", False))
        self.call_provider_id = str(config.get("provider_id", "") or "").strip()
        self.system_prompt = str(config.get("system_prompt", "") or "").strip()
        try:
            self.context_turns = int(config.get("context_turns", DEFAULT_CONTEXT_TURNS))
        except (TypeError, ValueError):
            self.context_turns = DEFAULT_CONTEXT_TURNS
        if self.context_turns < 0:
            self.context_turns = 0

        raw_aliases = config.get("aliases", DEFAULT_ALIASES)
        if isinstance(raw_aliases, str):
            raw_aliases = [a.strip() for a in raw_aliases.split(",") if a.strip()]
        elif not isinstance(raw_aliases, (list, tuple)):
            raw_aliases = list(DEFAULT_ALIASES)
        self.aliases = [str(a).strip() for a in raw_aliases if str(a).strip()]

        # ---------------- 敏感请求拦截配置 ----------------
        self.sensitive_enabled = bool(config.get("sensitive_guard_enabled", True))
        # 管理员账号：可执行敏感操作之人；默认空，由使用者于配置中自填
        raw_master = config.get("master_ids", [])
        if isinstance(raw_master, str):
            raw_master = [m.strip() for m in raw_master.split(",") if m.strip()]
        elif not isinstance(raw_master, (list, tuple)):
            raw_master = []
        self.master_ids = frozenset(
            str(m).strip() for m in raw_master if str(m).strip()
        )
        raw_patterns = config.get("sensitive_patterns", DEFAULT_SENSITIVE_PATTERNS)
        if isinstance(raw_patterns, str):
            raw_patterns = [raw_patterns]
        elif not isinstance(raw_patterns, (list, tuple)):
            raw_patterns = list(DEFAULT_SENSITIVE_PATTERNS)
        compiled: list[re.Pattern] = []
        for p in raw_patterns:
            try:
                compiled.append(re.compile(str(p)))
            except re.error as e:
                logger.warning(f"Saber: 敏感判据无效，已略过：{p}（{e}）")
        self.sensitive_patterns = compiled
        self.refusal_text = str(
            config.get("refusal_text", "") or ""
        ).strip() or DEFAULT_REFUSAL_TEXT

        # ---------------- 记忆向量补同步 ----------------
        # 数据根目录：本文件位于 <data>/plugins/<插件名>/，向上三层即 data
        _data_root = Path(__file__).resolve().parent.parent.parent
        self.memory_sync = MemorySyncManager(
            context, config, _data_root, PLUGIN_DATA_DIR
        )

        # ---------------- 先复盘触发（御主私聊关键词） ----------------
        # 御主私聊消息含触发词时，先行回顾记忆与近日往来，并于作答前注入提示
        self.preflight_enabled = bool(config.get("preflight_enabled", True))
        raw_kw = config.get("preflight_keywords", DEFAULT_PREFLIGHT_KEYWORDS)
        if isinstance(raw_kw, str):
            raw_kw = [k.strip() for k in raw_kw.split(",") if k.strip()]
        elif not isinstance(raw_kw, (list, tuple)):
            raw_kw = list(DEFAULT_PREFLIGHT_KEYWORDS)
        self.preflight_keywords = [str(k) for k in raw_kw if str(k).strip()]
        # 会话标识 -> (标记时刻, 复盘摘要)
        self._preflight: dict[str, tuple[float, str]] = {}

    async def initialize(self):
        self._setup_file_logger()
        logger.info(
            "Saber: 插件已初始化（版本 "
            f"{__version__}）；判定模型="
            f"{self.judge_provider_id or '默认主对话模型'}，"
            f"补撤守护={self.guard_seconds}s；"
            f"呼名守卫启用={self.guard_enabled}，仅@触发={self.at_only}，"
            f"昵称={self.aliases}，应答模型="
            f"{self.call_provider_id or '主对话模型'}；"
            f"敏感拦截启用={self.sensitive_enabled}，管理员数={len(self.master_ids)}，判据数="
            f"{len(self.sensitive_patterns)}"
        )
        # 第四司：记忆向量补同步（失败自行降级，不影响其余职能）
        try:
            await self.memory_sync.start()
        except Exception:
            logger.warning("Saber: 记忆补同步启动异常（已忽略）", exc_info=True)

    @staticmethod
    def _setup_file_logger() -> None:
        """将关键事件另写入插件数据目录下之日志文件，便于事后诊断。"""
        try:
            log_dir = (
                Path(__file__).resolve().parent.parent.parent
                / "plugin_data"
                / PLUGIN_DATA_DIR
            )
            log_dir.mkdir(parents=True, exist_ok=True)
            from astrbot.api import logger as aplogger

            if not any(
                getattr(h, "_saber_plugin", False) for h in aplogger.handlers
            ):
                handler = logging.FileHandler(
                    log_dir / "saber.log", encoding="utf-8"
                )
                handler._saber_plugin = True
                handler.setFormatter(
                    logging.Formatter("%(asctime)s %(levelname)s %(message)s")
                )
                aplogger.addHandler(handler)
        except Exception:
            pass

    @filter.after_message_sent(priority=900)
    async def kick_memory_sync(self, event: AstrMessageEvent):
        """本账号应答发出后，请求一次记忆向量补齐（内部受冷却与单飞约束）。"""
        manager = getattr(self, "memory_sync", None)
        if manager is None or not getattr(manager, "on_reply", False):
            return
        try:
            loop = asyncio.get_running_loop()
            task = loop.create_task(manager.trigger("reply"))
            self.guard_tasks.add(task)
            task.add_done_callback(self.guard_tasks.discard)
        except Exception:
            logger.debug("Saber: 记忆补同步触发失败（已忽略）", exc_info=True)

    async def terminate(self):
        for task in list(self.guard_tasks):
            task.cancel()
        self.guard_tasks.clear()
        with_controlled = getattr(self, "memory_sync", None)
        if with_controlled is not None:
            try:
                await with_controlled.stop()
            except Exception:
                logger.warning("Saber: 记忆补同步停止异常（已忽略）", exc_info=True)
        logger.info("Saber: 插件已停止")

    # ------------------------------------------------------------------
    # 共用工具
    # ------------------------------------------------------------------

    def _cleanup(self, now: float) -> None:
        if self.recalled:
            for key in [k for k, v in self.recalled.items() if now - v > RECALLED_TTL]:
                self.recalled.pop(key, None)
        if self.msg_seen:
            for key in [
                k for k, (v, _, _, _) in self.msg_seen.items() if now - v > MSG_SEEN_TTL
            ]:
                self.msg_seen.pop(key, None)

    @staticmethod
    def _extract_text(message: object) -> str:
        """从 OneBot 消息段数组中提取纯文本。"""
        if not isinstance(message, list):
            return ""
        parts: list[str] = []
        for seg in message:
            if not isinstance(seg, dict):
                continue
            if seg.get("type") == "text":
                data = seg.get("data") or {}
                text = data.get("text")
                if text:
                    parts.append(str(text))
        return "".join(parts).strip()

    # ------------------------------------------------------------------
    # 事件入口一：记录用户消息 / 拦截撤回通知（优先级高于呼名守卫）
    # ------------------------------------------------------------------

    @filter.event_message_type(filter.EventMessageType.ALL, priority=PRIO_NOTICE)
    async def handle_notice(self, event: AstrMessageEvent):
        """记录用户消息；拦截撤回 notice 事件并记下被撤回的消息 ID。"""
        message_obj = getattr(event, "message_obj", None)
        if message_obj is None:
            logger.info("Saber: 收到事件但无 message_obj")
            return

        now = time.time()
        self._cleanup(now)

        raw = getattr(message_obj, "raw_message", None)
        if raw is None or not hasattr(raw, "get"):
            logger.info(
                f"Saber: 事件 mid={getattr(message_obj, 'message_id', None)} "
                f"raw_message 不可用"
            )
            return

        # 撤回事件字段为 notice_type；保留 sub_type 作兼容回退。
        # 不强制 post_type=notice，以免个别实现漏报该字段而漏拦
        notice_type = raw.get("notice_type") or raw.get("sub_type")
        if notice_type in RECALL_NOTICE_TYPES:
            message_id = raw.get("message_id")
            if message_id is not None:
                self.recalled[str(message_id)] = now

            logger.info(
                f"Saber: 拦截撤回事件 notice_type={notice_type} "
                f"message_id={message_id}"
            )
            event.should_call_llm(False)
            event.stop_event()

            if message_id is not None:
                # 方案 B：撤回已发出的相关回复
                await self._recall_sent_replies(event, str(message_id))
                # 方案 C：撤回后持续补撤漏网分段
                self._start_guard(event, str(message_id))
            return

        # 普通消息：记录 ID、时间与文本快照，供方案 B/C 定位与判定
        message_id = getattr(message_obj, "message_id", None)
        if message_id is None:
            return
        ts = getattr(message_obj, "timestamp", None)
        if not isinstance(ts, (int, float)) or ts <= 0:
            ts = now
        session = event.unified_msg_origin or ""
        try:
            text = event.get_message_str() or ""
        except Exception:
            text = ""
        if len(text) > TEXT_SNAPSHOT_MAX:
            text = text[:TEXT_SNAPSHOT_MAX]
        sender = str(event.get_sender_id() or "")
        self.msg_seen[str(message_id)] = (float(ts), str(session), text, sender)
        logger.info(
            f"Saber: 记录用户消息 mid={message_id} session={session} "
            f"ts={float(ts):.0f} sender={sender}"
        )
        # 先复盘触发：御主私聊含关键词时，先行回顾并标记
        if self._is_preflight(sender, event, text):
            try:
                task = asyncio.get_running_loop().create_task(
                    self._run_preflight(session)
                )
                self.guard_tasks.add(task)
                task.add_done_callback(self.guard_tasks.discard)
            except Exception:
                logger.debug("Saber: 先复盘触发失败（已忽略）", exc_info=True)

    # ------------------------------------------------------------------
    # 事件入口二：呼名守卫（群聊，先于核心默认链路与天使之心）
    # ------------------------------------------------------------------

    @filter.event_message_type(filter.EventMessageType.GROUP_MESSAGE, priority=PRIO_GUARD)
    async def guard(self, event: AstrMessageEvent):
        if not self.guard_enabled:
            return
        if not self._is_summoned(event):
            return

        sender = str(event.get_sender_id() or "")
        text = ""
        try:
            text = event.get_message_str() or ""
        except Exception:
            text = ""

        # 非管理员之敏感请求：径行回绝并截停，不经天使之心与模型
        if (
            self.sensitive_enabled
            and sender not in self.master_ids
            and self._is_sensitive(text)
        ):
            logger.info(
                f"Saber(Guard): 非管理员 {sender} 之敏感请求，已拦截（文本前 60 字："
                f"{text[:60]!r}）"
            )
            await self._send_refusal(event)
            try:
                event.should_call_llm(False)
                event.stop_event()
            except Exception as e:
                logger.warning(f"Saber(Guard): 截停失败：{e}")
            return

        # 放行给天使之心：仅标记必答，不自行应答、不拦截
        try:
            event.set_extra("angelheart_must_reply", True)
        except Exception as e:
            logger.warning(f"Saber(Guard): 写入必答标记失败：{e}")
            return
        logger.info("Saber(Guard): 呼名命中，已标记必答并放行")

    # ------------------------------------------------------------------
    # 先复盘触发（御主私聊关键词）
    # ------------------------------------------------------------------
    def _is_preflight(self, sender: str, event: AstrMessageEvent, text: str) -> bool:
        if not self.preflight_enabled or not self.preflight_keywords:
            return False
        if sender not in self.master_ids:
            return False
        try:
            if event.get_message_type() != MessageType.FRIEND_MESSAGE:
                return False
        except Exception:
            return False
        return any(k in text for k in self.preflight_keywords)

    async def _run_preflight(self, session: str) -> None:
        summary = await self._build_preflight_summary()
        self._preflight[session] = (time.time(), summary)
        logger.info(f"Saber: 先复盘已触发并标记（会话={session}）")

    async def _build_preflight_summary(self) -> str:
        """取近时间窗内之御主消息与本账号回复，凑成时间线摘要。"""
        try:
            proc = await asyncio.create_subprocess_exec(
                "journalctl",
                "-u",
                "astrbot",
                "--since",
                f"{PREFLIGHT_WINDOW_MIN} min ago",
                "--no-pager",
                "-o",
                "cat",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
            )
            out, _ = await asyncio.wait_for(proc.communicate(), timeout=20)
        except Exception:
            return "（近时日志读取失败，请自行以 journalctl -u astrbot 复核）"
        lines = out.decode("utf-8", "ignore").splitlines()
        user_lines: list[str] = []
        reply_lines: list[str] = []
        for ln in lines:
            if "core.event_bus" in ln:
                if "570691478" in ln or "2896498573" in ln:
                    user_lines.append(ln[-160:])
            elif "Prepare to send" in ln:
                reply_lines.append(ln[-160:])
        parts: list[str] = []
        if user_lines:
            parts.append(
                "御主近日消息：\n" + "\n".join(user_lines[-PREFLIGHT_MAX_LINES:])
            )
        if reply_lines:
            parts.append(
                "本账号近日回复：\n" + "\n".join(reply_lines[-PREFLIGHT_MAX_LINES:])
            )
        if not parts:
            return (
                f"（近 {PREFLIGHT_WINDOW_MIN} 分钟内未见该会话往来，"
                "请径行检索记忆与日志）"
            )
        return "\n".join(parts)

    @filter.on_llm_request(priority=10)
    async def preflight_hook(self, event: AstrMessageEvent, req) -> None:
        """御主私聊：一律注入必回铁律；含触发词者另注入先复盘摘要。"""
        try:
            sender = str(event.get_sender_id() or "")
            if sender not in self.master_ids:
                return
            try:
                if event.get_message_type() != MessageType.FRIEND_MESSAGE:
                    return
            except Exception:
                return
            base = (
                "\n\n【铁律·御主私聊】御主每条私聊消息皆须先以正文回应，"
                "不得只做事不吭声；若需查证，先立一句短应再续查。"
            )
            item = self._preflight.pop(event.unified_msg_origin or "", None)
            if item and time.time() - item[0] <= PREFLIGHT_TTL:
                base += (
                    "\n\n【先复盘·铁律】御主方才消息含触发词，"
                    "作答前须先回顾记忆与近日往来：\n"
                    + item[1]
                    + "\n并须先调用 angel_recall 检索相关记忆，"
                    "再作答；不得未查证便凭印象臆断。"
                )
                logger.info("Saber: 先复盘摘要已注入系统提示")
            req.system_prompt = (req.system_prompt or "") + base
        except Exception:
            logger.debug("Saber: 先复盘注入失败（已忽略）", exc_info=True)

    # ------------------------------------------------------------------
    # 呼名判定
    # ------------------------------------------------------------------

    def _is_summoned(self, event: AstrMessageEvent) -> bool:
        message_obj = getattr(event, "message_obj", None)
        if message_obj is None:
            return False

        self_id = str(event.get_self_id() or "")
        segments = getattr(message_obj, "message", None)
        at_hit = False
        if isinstance(segments, list) and self_id:
            for seg in segments:
                if not isinstance(seg, dict) or seg.get("type") != "at":
                    continue
                data = seg.get("data") or {}
                if str(data.get("qq", "")) == self_id:
                    at_hit = True
                    break
        if at_hit:
            return True
        if self.at_only or not self.aliases:
            return False

        try:
            text = event.get_message_str() or ""
        except Exception:
            text = ""
        if not text:
            return False
        lowered = text.lower()
        return any(alias.lower() in lowered for alias in self.aliases)

    # ------------------------------------------------------------------
    # 敏感请求判定与谢绝
    # ------------------------------------------------------------------

    def _is_sensitive(self, text: str) -> bool:
        """非管理员之消息是否含「执行敏感操作」之意。"""
        if not text or not self.sensitive_patterns:
            return False
        return any(p.search(text) for p in self.sensitive_patterns)

    async def _send_refusal(self, event: AstrMessageEvent) -> None:
        """向当前群发送固定谢绝语。"""
        bot = getattr(event, "bot", None)
        gid = event.get_group_id()
        if bot is None or not gid:
            logger.info("Saber(Guard): 无 bot 或群号，无法发送谢绝")
            return
        try:
            await bot.call_action(
                "send_group_msg", group_id=int(gid), message=self.refusal_text
            )
            logger.info("Saber(Guard): 已发送谢绝语")
        except Exception as e:
            logger.warning(f"Saber(Guard): 发送谢绝语失败：{e}")

    # ------------------------------------------------------------------
    # 呼名应答之生成
    # ------------------------------------------------------------------

    async def _history_prompt(self, event: AstrMessageEvent, current_text: str) -> str:
        """取最近若干条群历史，构造简易上下文。"""
        bot = getattr(event, "bot", None)
        gid = event.get_group_id()
        if bot is None or not gid:
            return current_text
        try:
            result = await bot.call_action(
                "get_group_msg_history", group_id=int(gid), count=self.context_turns + 1
            )
        except Exception as e:
            logger.info(f"Saber(Guard): 取群历史失败，仅以当前消息应答：{e}")
            return current_text

        messages = result.get("messages", []) if isinstance(result, dict) else []
        cur_id = getattr(getattr(event, "message_obj", None), "message_id", None)
        lines: list[str] = []
        for m in messages:
            if not isinstance(m, dict):
                continue
            if cur_id is not None and m.get("message_id") == cur_id:
                continue
            sender = m.get("sender") or {}
            name = sender.get("nickname") or sender.get("card") or str(
                sender.get("user_id", "")
            )
            text = self._extract_text(m.get("message"))
            if not text:
                continue
            lines.append(f"{name}: {text[:MAX_HISTORY_TEXT]}")
        if not lines:
            return current_text
        recent = lines[-self.context_turns :] if self.context_turns else []
        context = "\n".join(recent)
        return (
            "以下为最近的群聊记录（由旧及新）：\n"
            f"{context}\n\n"
            f"使用者（{event.get_sender_name() or event.get_sender_id() or '使用者'}）"
            f"此刻呼唤你：{current_text}\n"
            "请以上述身份直接应答。"
        )

    async def _compose_reply(self, event: AstrMessageEvent) -> str:
        try:
            current = event.get_message_str() or ""
        except Exception:
            current = ""
        if not current:
            current = "（使用者发来呼唤，未附文字）"

        prompt = await self._history_prompt(event, current)
        origin = str(event.unified_msg_origin or "")

        provider = None
        try:
            if self.call_provider_id:
                provider = self.context.get_provider_by_id(self.call_provider_id)
            else:
                provider = await self.context.get_using_provider_async(origin)
        except Exception as e:
            logger.warning(f"Saber(Guard): 取得模型失败：{e}")
        if provider is None:
            logger.warning("Saber(Guard): 无可用的应答模型")
            return "我在，请讲。"

        system_prompt = self.system_prompt or DEFAULT_SYSTEM_PROMPT
        resp = await provider.text_chat(
            prompt=prompt,
            system_prompt=system_prompt,
            request_max_retries=1,
        )
        return (getattr(resp, "completion_text", "") or "").strip()

    # ------------------------------------------------------------------
    # 方案 B：经消息历史定位并撤回已发出的回复
    # ------------------------------------------------------------------

    def _collect_candidates(
        self,
        messages: list,
        uid: str,
        bot_id: str,
        is_group: bool,
        ts_m: float,
        cutoff: float,
    ) -> list[tuple[int, float, str]]:
        """从历史消息中筛出「本账号发出、时间落在 [ts_m, cutoff] 区间」的候选。"""
        targets: list[tuple[int, float, str]] = []
        for m in messages:
            try:
                sender = str(m.get("sender", {}).get("user_id", ""))
                ts = float(m.get("time", 0) or 0)
                mid = int(m.get("message_id"))
            except (TypeError, ValueError):
                continue
            if not mid:
                continue
            if is_group:
                if sender != bot_id:
                    continue
            elif sender == uid:
                continue
            if ts <= 0 or not (ts_m <= ts <= cutoff):
                continue
            if ts - ts_m > REPLY_MAX_AGE:
                continue
            text = self._extract_text(m.get("message"))
            targets.append((mid, ts, text))
        return targets

    async def _recall_sent_replies(self, event: AstrMessageEvent, recalled_id: str):
        """方案 B：经消息历史定位并撤回已发出的回复。"""
        bot = getattr(event, "bot", None)
        if bot is None:
            return

        seen = self.msg_seen.get(recalled_id)
        if seen is None:
            recent = [
                f"{k}({v[0]:.0f})" for k, v in list(self.msg_seen.items())[-8:]
            ]
            logger.info(
                f"Saber: 未记录被撤回消息 {recalled_id} 的时间，无法定位回复；"
                f"近记录={recent}"
            )
            return
        ts_m, session = seen[0], seen[1]

        # 上界：该消息之后的首条用户消息时间；若无则以当前时间为上界
        cutoff = time.time()
        for mid, (ts, sk, _, _) in self.msg_seen.items():
            if sk == session and ts_m < ts < cutoff:
                cutoff = ts

        gid = event.get_group_id()
        uid = event.get_sender_id()
        try:
            if gid:
                result = await bot.call_action(
                    "get_group_msg_history", group_id=int(gid), count=30
                )
            else:
                result = await bot.call_action(
                    "get_friend_msg_history", user_id=int(uid), count=30
                )
        except Exception as e:
            logger.warning(f"Saber: 获取消息历史失败，无法定位回复：{e}")
            return

        messages = result.get("messages", []) if isinstance(result, dict) else []
        if not messages:
            return

        bot_id = str(event.get_self_id() or "")
        if gid and not bot_id:
            return

        uid_str = str(uid)
        targets = self._collect_candidates(
            messages, uid_str, bot_id, bool(gid), ts_m, cutoff
        )
        if not targets:
            logger.info("Saber: 未发现需要撤回的已发回复")
            return

        if len(targets) > MAX_DELETE_PER_RECALL:
            targets = targets[:MAX_DELETE_PER_RECALL]

        ok = 0
        for mid, _, _ in targets:
            try:
                await bot.delete_msg(message_id=mid)
                self.deleted.add(str(mid))
                ok += 1
            except Exception as e:
                logger.warning(f"Saber: 撤回消息 {mid} 失败：{e}")
        logger.info(f"Saber: 已撤回 {ok}/{len(targets)} 条回复（原消息 {recalled_id}）")

    # ------------------------------------------------------------------
    # 方案 C：撤回后持续补撤（模型判定相关性）
    # ------------------------------------------------------------------

    async def _resolve_provider(self, origin: str):
        """取得判定用模型：配置优先，否则用当前配置档案的主对话模型。"""
        if not self.judge_enabled:
            return None
        try:
            if self.judge_provider_id:
                provider = self.context.get_provider_by_id(self.judge_provider_id)
            else:
                provider = await self.context.get_using_provider_async(origin)
        except Exception as e:
            logger.warning(f"Saber: 取得判定模型失败：{e}")
            return None
        if provider is None:
            logger.warning(
                "Saber: 未取得判定模型（配置为空或不可用），补撤回退为时间窗判定"
            )
        return provider

    async def _judge_related(self, provider, user_text: str, reply_text: str):
        """交由模型判断「回复」是否针对「原消息」。返回 True/False/None（None 为无法判定）。"""
        if provider is None:
            return None
        prompt = (
            "判断下述「回复」是否是针对「原消息」的应答。\n\n"
            f"【原消息】\n{user_text[:JUDGE_TEXT_MAX]}\n\n"
            f"【回复】\n{reply_text[:JUDGE_TEXT_MAX]}\n\n"
            '只输出 JSON：{"related": true} 或 {"related": false}，勿输出其他内容。'
        )
        try:
            resp = await provider.text_chat(
                prompt=prompt,
                system_prompt="你是消息关联性判定器，只输出 JSON。",
                request_max_retries=1,
            )
            text = (getattr(resp, "completion_text", "") or "").strip()
        except Exception as e:
            logger.warning(f"Saber: 判定模型调用失败：{e}")
            return None

        m = re.search(r'"related"\s*:\s*(true|false)', text, re.I)
        if m:
            return m.group(1).lower() == "true"
        m = re.search(r"\b(true|false)\b", text, re.I)
        if m:
            return m.group(1).lower() == "true"
        logger.warning(f"Saber: 判定结果无法解析：{text[:200]}")
        return None

    def _record_round(self, event: AstrMessageEvent) -> None:
        """记录一轮回复的起始时刻及其触发的用户消息 ID。

        每轮 LLM 回复于发送前装饰阶段触发一次，据此可辨明每条本账号消息
        究属「被撤消息引发之旧回复」还是「其后新消息引发之新回复」。
        """
        message_obj = getattr(event, "message_obj", None)
        if message_obj is None:
            return
        message_id = getattr(message_obj, "message_id", None)
        session = str(event.unified_msg_origin or "")
        if message_id is None or not session:
            return
        now = time.time()
        rounds = self.reply_rounds.setdefault(session, [])
        rounds.append((now, str(message_id)))
        # 仅留近五分钟者，免致无谓增长
        while rounds and now - rounds[0][0] > 300:
            rounds.pop(0)

    def _owner_of(self, session: str, ts: float) -> str | None:
        """判定某条本账号消息归属于哪条用户消息。

        取开始时刻不晚于该消息的最后一轮；无记录则返回 None，由调用方回退判定。
        """
        rounds = self.reply_rounds.get(session)
        if not rounds:
            return None
        owner: str | None = None
        for start_ts, owner_id in rounds:
            if start_ts <= ts:
                owner = owner_id
            else:
                break
        return owner

    def _start_guard(self, event: AstrMessageEvent, recalled_id: str):
        """启动撤回后补撤守护（私聊与群聊皆启用；群聊须有自身 ID）。"""
        if not self.judge_enabled:
            return
        seen = self.msg_seen.get(recalled_id)
        if seen is None:
            return
        uid = event.get_sender_id()
        if uid is None:
            return
        bot = getattr(event, "bot", None)
        if bot is None:
            return
        gid = event.get_group_id()
        bot_id = str(event.get_self_id() or "")
        if gid and not bot_id:
            logger.info("Saber: 群聊缺少自身 ID，不启动补撤守护")
            return

        task = asyncio.create_task(
            self._guard_recall(
                bot=bot,
                recalled_id=recalled_id,
                uid=str(uid),
                gid=str(gid) if gid else "",
                bot_id=bot_id,
                ts_m=seen[0],
                session=seen[1],
                user_text=seen[2],
                origin=str(event.unified_msg_origin or ""),
            )
        )
        self.guard_tasks.add(task)
        task.add_done_callback(self.guard_tasks.discard)

    async def _guard_recall(
        self,
        bot,
        recalled_id: str,
        uid: str,
        gid: str,
        bot_id: str,
        ts_m: float,
        session: str,
        user_text: str,
        origin: str,
    ):
        """撤回后守护：轮询该会话历史，对本账号新发消息以模型判定相关性后补撤。"""
        recalled_at = self.recalled.get(recalled_id, time.time())
        provider = await self._resolve_provider(origin)
        last_provider_try = time.time()
        # 已判「不相关」的消息不再重复判定，免得每轮反复调用模型
        passed_unrelated: set[str] = set()
        # 原撤回者重发消息的时刻：仅作日志参考，不再据此提前收工——
        # 旧一轮迟发的尾段仍需补齐撤回，新回复则由回复归属判定排除
        stop_cutoff: float | None = None
        start = time.time()
        try:
            while time.time() - start < self.guard_seconds:
                await asyncio.sleep(self.guard_poll)

                new_ts = None
                for _, (ts, sk, _, sender) in self.msg_seen.items():
                    if (
                        sk == session
                        and sender == uid
                        and ts > ts_m
                        and ts >= recalled_at - 1.0
                    ):
                        new_ts = ts if new_ts is None else max(new_ts, ts)
                if new_ts is not None and stop_cutoff is None:
                    stop_cutoff = new_ts
                    logger.info(
                        f"Saber: 侦得原撤回者新消息（原消息 {recalled_id} 之后）；"
                        "继续按回复归属补撤旧回复，新回复不予撤回"
                    )

                if (
                    provider is None
                    and time.time() - last_provider_try >= PROVIDER_RETRY_INTERVAL
                ):
                    # 模型先前不可用：定期重试，一旦恢复即按语义判定补撤
                    provider = await self._resolve_provider(origin)
                    last_provider_try = time.time()

                try:
                    if gid:
                        result = await bot.call_action(
                            "get_group_msg_history", group_id=int(gid), count=50
                        )
                    else:
                        result = await bot.call_action(
                            "get_friend_msg_history", user_id=int(uid), count=50
                        )
                except Exception as e:
                    logger.warning(f"Saber: 补撤轮询历史失败：{e}")
                    continue

                messages = (
                    result.get("messages", []) if isinstance(result, dict) else []
                )
                now = time.time()
                for mid, ts, text in self._collect_candidates(
                    messages, uid, bot_id, bool(gid), ts_m, now
                ):
                    mid_key = str(mid)
                    if mid_key in self.deleted or mid_key in passed_unrelated:
                        continue
                    if not text:
                        # 无文本（如纯图片）：无法判定，保守起见不删
                        continue

                    # 归属明确者优先：本轮回复由哪条用户消息引发，早有记录。
                    # 属原被撤消息者即删（纵使其发出时刻晚于重发）；
                    # 属新消息者即留，绝不误撤其后新生之回复。
                    owner = self._owner_of(session, ts)
                    if owner is not None:
                        if owner == recalled_id:
                            try:
                                await bot.delete_msg(message_id=mid)
                                self.deleted.add(mid_key)
                                logger.info(
                                    f"Saber: 按回复归属补撤旧回复 {mid}"
                                    f"（原消息 {recalled_id}）"
                                )
                            except Exception as e:
                                logger.warning(
                                    f"Saber: 补撤消息 {mid} 失败：{e}"
                                )
                        else:
                            passed_unrelated.add(mid_key)
                        continue

                    related = await self._judge_related(provider, user_text, text)
                    if related is True:
                        try:
                            await bot.delete_msg(message_id=mid)
                            self.deleted.add(mid_key)
                            logger.info(
                                f"Saber: 补撤相关回复 {mid}（原消息 {recalled_id}）"
                            )
                        except Exception as e:
                            logger.warning(
                                f"Saber: 补撤消息 {mid} 失败：{e}"
                            )
                    elif related is False:
                        passed_unrelated.add(mid_key)
                    elif ts <= recalled_at:
                        # 模型不可用：仅补撤撤回前已发出者（必属该回复）
                        try:
                            await bot.delete_msg(message_id=mid)
                            self.deleted.add(mid_key)
                            logger.info(
                                f"Saber: 模型不可用，按时间窗补撤 {mid}"
                                f"（原消息 {recalled_id}）"
                            )
                        except Exception as e:
                            logger.warning(
                                f"Saber: 补撤消息 {mid} 失败：{e}"
                            )
        except asyncio.CancelledError:
            pass
        except Exception as e:
            logger.warning(f"Saber: 补撤守护异常：{e}")

    # ------------------------------------------------------------------
    # 方案 A：发送前拦截
    # ------------------------------------------------------------------

    @filter.on_decorating_result(priority=100000)
    async def drop_replies_to_recalled(self, event: AstrMessageEvent):
        """发送前检查：本条回复所对应的用户消息若已被撤回，则取消发送。"""
        self._record_round(event)

        result = event.get_result()
        if result is None or not result.chain:
            return

        now = time.time()
        if self.recalled:
            expired = [k for k, v in self.recalled.items() if now - v > RECALLED_TTL]
            for key in expired:
                self.recalled.pop(key, None)

        message_obj = getattr(event, "message_obj", None)
        if message_obj is None:
            return
        message_id = getattr(message_obj, "message_id", None)
        if message_id is None:
            return

        recalled_at = self.recalled.get(str(message_id))
        if recalled_at is None:
            return

        logger.info(f"Saber: 本条回复对应的消息 {message_id} 已被撤回，取消发送")
        # 清空待发内容并终止事件传播：既不再发送，也避免后续插件
        # （如表情、输出增强）向空结果追加内容而重新发出
        result = event.get_result()
        if result is not None:
            result.chain = []
        event.stop_event()