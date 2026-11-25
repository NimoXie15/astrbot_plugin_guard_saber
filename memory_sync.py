"""记忆向量补同步司职（guard_saber 第四司）。

缘由：p-memory 库内没有后台线程，向量补齐须由使用方主动调用；天使记忆仅在
启动时调一次 sync，故运行期新写入的记忆长时间缺向量，语义检索取不到。

本模块在自建插件侧补上「按需补齐」：以同一数据目录打开 p-memory 库（0.4.0
起同进程共享句柄），注册嵌入回调（沿用既有嵌入提供商），随后在应答后／定时
调用 embeddings.sync()。不修改任何第三方插件代码，仅调用其依赖库之公开接口。

失败皆降级：库缺失、提供商缺失、注册失败、同步异常——一律记日志后保持
停用或重试，绝不抛出影响守卫其余职能。
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import json
import threading
import time
from pathlib import Path
from typing import Any, Callable

from astrbot.api import logger as aplogger
from p_memory.errors import EmbedCallbackError

DEFAULT_DATA_DIR = ("plugin_data", "astrbot_plugin_angel_memory", "pmemory")
DEFAULT_CONFIG_PATH = ("config", "astrbot_plugin_angel_memory_config.json")
DEFAULT_INTERVAL = 900
DEFAULT_STARTUP_DELAY = 60
DEFAULT_COOLDOWN = 120
SYNC_TIMEOUT = 300.0
PROVIDER_RETRY_ATTEMPTS = 5
PROVIDER_RETRY_INTERVAL = 2.0
PROVIDER_WARN_THROTTLE = 300.0

_TOO_LARGE_HINTS = ("too large", "too long", "context length", "max tokens", "payload")
_RATE_LIMIT_HINTS = ("rate limit", "rate_limit", "429", "too many requests")


def _classify(message: str) -> EmbedCallbackError:
    """把嵌入异常按库可识别的类别上报，供其减半重试或退避。"""
    text = str(message or "").lower()
    if any(hint in text for hint in _TOO_LARGE_HINTS):
        return EmbedCallbackError.too_large(message)
    if any(hint in text for hint in _RATE_LIMIT_HINTS):
        return EmbedCallbackError.rate_limited(message)
    return EmbedCallbackError.other(message)


class _FallbackLoop:
    """回调所在线程与提供商事件循环不同时，备用的一条常驻循环。"""

    def __init__(self, name: str) -> None:
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(
            target=self._loop.run_forever, daemon=True, name=name
        )
        self._thread.start()
        self._closed = False

    def run(self, coro, timeout: float | None):
        if self._closed:
            raise RuntimeError("备用回调循环已关闭")
        future = asyncio.run_coroutine_threadsafe(coro, self._loop)
        return future.result(timeout=timeout)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        with contextlib.suppress(Exception):
            self._loop.call_soon_threadsafe(self._loop.stop)
        self._thread.join(timeout=2)


class MemorySyncManager:
    """按需补齐 p-memory 记忆向量。"""

    def __init__(
        self,
        context: Any,
        config: dict,
        data_root: Path,
        plugin_data_dir: str,
    ) -> None:
        self._context = context
        self._config = config or {}
        self._data_root = Path(data_root)
        self._plugin_data_dir = plugin_data_dir

        self.enabled = bool(self._config.get("memory_sync_enabled", True))
        self.on_reply = bool(self._config.get("memory_sync_on_reply", True))
        try:
            self.interval = max(60, int(self._config.get("memory_sync_interval_seconds", DEFAULT_INTERVAL)))
        except (TypeError, ValueError):
            self.interval = DEFAULT_INTERVAL
        try:
            self.startup_delay = max(0, int(self._config.get("memory_sync_startup_delay_seconds", DEFAULT_STARTUP_DELAY)))
        except (TypeError, ValueError):
            self.startup_delay = DEFAULT_STARTUP_DELAY
        try:
            self.cooldown = max(0, int(self._config.get("memory_sync_cooldown_seconds", DEFAULT_COOLDOWN)))
        except (TypeError, ValueError):
            self.cooldown = DEFAULT_COOLDOWN
        self._provider_id = str(
            self._config.get("memory_sync_embedding_provider_id", "") or ""
        ).strip()
        self._data_dir_override = str(
            self._config.get("memory_sync_data_dir", "") or ""
        ).strip()
        self._space_override = str(
            self._config.get("memory_sync_space_id", "") or ""
        ).strip()

        self._kb: Any = None
        self._space_id: str | None = None
        self._provider: Any = None
        self._owner_loop: asyncio.AbstractEventLoop | None = None
        self._fallback: _FallbackLoop | None = None
        self._lock = threading.Lock()
        # 初始化在协程内跨 await 持锁，须用异步锁：若误用线程锁，别的协程取锁时
        # 会阻塞整个事件循环，反令持锁者永无机会释放（自锁死）。
        self._init_lock = asyncio.Lock()
        self._last_provider_warn = 0.0
        self._syncing = False
        self._last_sync = 0.0
        self._last_sync_wall= 0.0
        self._started = False
        self._ready = False
        self._tasks: set[asyncio.Task] = set()
        self._stopping = False

    # ------------------------------------------------------------------
    # 生命周期
    # ------------------------------------------------------------------

    async def start(self) -> None:
        if not self.enabled:
            aplogger.info("Saber-MemorySync: 未启用，跳过")
            return
        if self._started:
            return
        self._started = True
        await self._lazy_init()
        self._schedule_tasks()

    async def _lazy_init(self) -> bool:
        """延迟初始化：插件加载或早于 ProviderManager，故取提供商可稍后重试。"""
        if self._ready or not self.enabled:
            return self._ready
        async with self._init_lock:
            if self._ready or not self.enabled:
                return self._ready
            try:
                from p_memory import KnowledgeBase  # 延迟导入：依赖缺失不影响守卫

                data_dir = self._resolve_data_dir()
                if data_dir is None:
                    aplogger.warning(
                        "Saber-MemorySync: 记忆数据目录不存在，停用本司职（路径=%s）",
                        self._describe_data_dir(),
                    )
                    self.enabled = False
                    return False

                provider = None
                for attempt in range(PROVIDER_RETRY_ATTEMPTS):
                    provider = await self._resolve_provider()
                    if provider is not None:
                        break
                    if attempt == 0:
                        aplogger.info(
                            "Saber-MemorySync: 嵌入提供商暂未就绪（请求 ID=%s），稍候重试",
                            self._provider_id
                            or self._read_angel_embedding_provider_id()
                            or "(自动)",
                        )
                    await asyncio.sleep(PROVIDER_RETRY_INTERVAL)
                if provider is None:
                    now = time.monotonic()
                    if now - self._last_provider_warn >= PROVIDER_WARN_THROTTLE:
                        self._last_provider_warn = now
                        aplogger.warning(
                            "Saber-MemorySync: 嵌入提供商仍不可得，待下轮再试（provider_id=%s）",
                            self._provider_id or "(自动)",
                        )
                    return False

                try:
                    self._owner_loop = asyncio.get_running_loop()
                    self._owner_thread = threading.get_ident()
                except RuntimeError:
                    self._owner_loop = None
                    self._owner_thread = None

                self._kb = KnowledgeBase(str(data_dir))
                spaces = self._list_spaces()
                space_id = self._pick_space(spaces)
                if not space_id:
                    aplogger.warning(
                        "Saber-MemorySync: 库中无可用向量空间，停用本司职（目录=%s）",
                        data_dir,
                    )
                    self.enabled = False
                    return False
                self._space_id = space_id
                self._provider = provider
                self._kb.embeddings.register_embedder(
                    space_id, self._embed_callback, max_batch=32, max_tokens_per_text=1024
                )
                self._ready = True
                aplogger.info(
                    "Saber-MemorySync: 已就位；目录=%s，空间=%s，提供商=%s，"
                    "定时间隔=%ss，启动延迟=%ss，冷却=%ss",
                    data_dir,
                    space_id,
                    self._provider_id or "(自动)",
                    self.interval,
                    self.startup_delay,
                    self.cooldown,
                )
                return True
            except Exception as exc:  # 意外则留待下轮重试，不拖累守卫
                aplogger.warning("Saber-MemorySync: 初始化未成，留待下轮：%s", exc, exc_info=True)
                return False

    def _schedule_tasks(self) -> None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        startup = loop.create_task(self._startup_sync(), name="saber-memory-sync-startup")
        periodic = loop.create_task(self._periodic_sync(), name="saber-memory-sync-periodic")
        self._tasks.update({startup, periodic})
        startup.add_done_callback(self._tasks.discard)
        periodic.add_done_callback(self._tasks.discard)

    async def _startup_sync(self) -> None:
        if self.startup_delay:
            await asyncio.sleep(self.startup_delay)
        await self.trigger("startup")

    async def _periodic_sync(self) -> None:
        while not self._stopping:
            await asyncio.sleep(self.interval)
            if self._stopping:
                return
            await self.trigger("periodic")

    async def stop(self) -> None:
        self._stopping = True
        for task in list(self._tasks):
            task.cancel()
        self._tasks.clear()
        if self._fallback is not None:
            self._fallback.close()
            self._fallback = None
        aplogger.info(
            "Saber-MemorySync: 已停止（最后一次成功补齐时刻=%s）",
            self._format_time(self._last_sync_wall),
        )

    # ------------------------------------------------------------------
    # 触发与执行
    # ------------------------------------------------------------------

    async def trigger(self, reason: str = "manual") -> bool:
        """请求一次补齐；受冷却与单飞约束。返回本次是否补齐成功。"""
        if not self.enabled:
            return False
        if not self._ready and not await self._lazy_init():
            return False
        now = time.monotonic()
        with self._lock:
            if self._syncing:
                aplogger.debug("Saber-MemorySync: 上次补齐未毕，略过（%s）", reason)
                return False
            if self.cooldown and now - self._last_sync < self.cooldown:
                aplogger.debug("Saber-MemorySync: 冷却未过，略过（%s）", reason)
                return False
            self._syncing = True
        try:
            loop = asyncio.get_running_loop()
            return bool(await loop.run_in_executor(None, self._sync_blocking))
        finally:
            with self._lock:
                self._syncing = False

    def _sync_blocking(self) -> bool:
        """同步执行补齐；返回是否成功（异常一律吞掉，不拖累守卫）。"""
        if self._kb is None or not self._space_id:
            return False
        started = time.time()
        try:
            report = self._kb.embeddings.sync(self._space_id)
            self._last_sync = time.monotonic()
            self._last_sync_wall = time.time()
            value = report.get("value") if isinstance(report, dict) else None
            if isinstance(value, dict):
                aplogger.info(
                    "Saber-MemorySync: 补齐完成（耗时 %.1fs，扫描=%s，写入=%s）",
                    time.time() - started,
                    value.get("scanned"),
                    value.get("written"),
                )
            else:
                aplogger.info("Saber-MemorySync: 补齐完成（耗时 %.1fs）", time.time() - started)
            return True
        except Exception as exc:
            aplogger.warning("Saber-MemorySync: 补齐失败：%s", exc, exc_info=True)
            return False

    # ------------------------------------------------------------------
    # 嵌入回调
    # ------------------------------------------------------------------

    def _embed_callback(self, texts: list[str]) -> list[list[float]]:
        """库在调用线程上同步执行本回调；此处把协程送回提供商所属循环。"""
        if not texts:
            return []
        if self._stopping:
            raise EmbedCallbackError.other("记忆补同步正在停止")
        coro = self._embed_coro(list(texts))
        timeout = SYNC_TIMEOUT
        loop = self._owner_loop
        try:
            if loop is not None and loop.is_running() and threading.get_ident() != getattr(
                self, "_owner_thread", None
            ):
                future = asyncio.run_coroutine_threadsafe(coro, loop)
                return future.result(timeout=timeout)
        except TimeoutError as exc:
            raise EmbedCallbackError.other(f"嵌入超时 timeout={timeout}s") from exc
        except EmbedCallbackError:
            raise
        except Exception as exc:
            raise _classify(str(exc)) from exc
        # 兜底：与提供商循环无关联（或已在其上）时，走自备循环
        if self._fallback is None:
            self._fallback = _FallbackLoop("saber-memory-sync-embed")
        try:
            return self._fallback.run(coro, timeout)
        except TimeoutError as exc:
            raise EmbedCallbackError.other(f"嵌入超时 timeout={timeout}s") from exc
        except EmbedCallbackError:
            raise
        except Exception as exc:
            raise _classify(str(exc)) from exc

    async def _embed_coro(self, texts: list[str]):
        provider = self._provider
        if provider is None:
            raise EmbedCallbackError.other("嵌入提供商缺失")
        embed = getattr(provider, "get_embeddings", None)
        if callable(embed):
            result = await embed(texts)
        else:
            documents = getattr(provider, "embed_documents", None)
            if not callable(documents):
                raise EmbedCallbackError.other("嵌入提供商不支持批量嵌入")
            result = await documents(texts)
        if not isinstance(result, list):
            raise EmbedCallbackError.other("嵌入返回格式非法")
        if len(result) != len(texts):
            raise EmbedCallbackError.other(
                f"嵌入返回条数不符（期望 {len(texts)}，实得 {len(result)}）"
            )
        return result

    # ------------------------------------------------------------------
    # 路径与提供商解析
    # ------------------------------------------------------------------

    def _describe_data_dir(self) -> str:
        if self._data_dir_override:
            return self._data_dir_override
        return str(self._data_root.joinpath(*DEFAULT_DATA_DIR))

    def _resolve_data_dir(self) -> Path | None:
        raw = self._data_dir_override
        candidate = Path(raw) if raw else self._data_root.joinpath(*DEFAULT_DATA_DIR)
        if not candidate.is_dir():
            return None
        return candidate

    async def _resolve_provider(self) -> Any:
        """取嵌入提供商；优先用配置指定者，留空则读天使记忆之配置。"""
        provider_id = self._provider_id or self._read_angel_embedding_provider_id()

        def _match(provider: Any) -> bool:
            if not provider_id or provider is None:
                return False
            pid = ""
            with contextlib.suppress(Exception):
                meta = provider.meta()
                pid = str(getattr(meta, "id", "") or "")
            if not pid:
                pid = str(
                    (getattr(provider, "provider_config", None) or {}).get("id", "") or ""
                )
            model = str(getattr(provider, "model_name", "") or "")
            info = None
            with contextlib.suppress(Exception):
                info = provider.get_model_info()
            if isinstance(info, dict):
                if not pid:
                    pid = str(info.get("provider_id", "") or "")
                if not model:
                    model = str(info.get("model_name", "") or "")
            return provider_id in (pid, model)

        # 一、按 ID 直取（context.get_provider_by_id 为同步方法）
        get_by_id = getattr(self._context, "get_provider_by_id", None)
        if callable(get_by_id) and provider_id:
            with contextlib.suppress(Exception):
                provider = get_by_id(provider_id)
                if inspect.isawaitable(provider):
                    provider = await provider
                if _match(provider):
                    return provider

        # 二、兜底：遍历嵌入／文本提供商名单，按 meta.id 或配置 id 匹配；
        #      未指定 ID 时，首个可用嵌入提供商即作「自动」之选。
        for getter_name in ("get_all_embedding_providers", "get_all_providers"):
            getter = getattr(self._context, getter_name, None)
            if not callable(getter):
                continue
            try:
                providers = getter() or []
            except Exception:
                continue
            if callable(getattr(providers, "values", None)):
                providers = list(providers.values())
            candidates = list(providers)
            for provider in candidates:
                if _match(provider):
                    return provider
            if not provider_id and getter_name == "get_all_embedding_providers":
                for provider in candidates:
                    if provider is not None:
                        return provider
        try:
            emb_n = len(self._context.get_all_embedding_providers() or [])
        except Exception:
            emb_n = -1
        aplogger.warning(
            "Saber-MemorySync: 未取到嵌入提供商（请求 ID=%r，可用嵌入数=%d）",
            provider_id,
            emb_n,
        )
        return None

    def _read_angel_embedding_provider_id(self) -> str:
        path = self._data_root.joinpath(*DEFAULT_CONFIG_PATH)
        try:
            with path.open("r", encoding="utf-8-sig") as handle:
                data = json.load(handle)
            retrieval = data.get("retrieval") or {}
            return str(retrieval.get("embedding_provider_id", "") or "").strip()
        except Exception:
            return ""

    def _list_spaces(self) -> list[dict]:
        try:
            spaces = self._kb.embeddings.spaces() or []
        except Exception as exc:
            aplogger.warning("Saber-MemorySync: 取向量空间失败：%s", exc)
            return []
        result: list[dict] = []
        for item in spaces:
            if isinstance(item, dict):
                result.append(item)
            else:
                with contextlib.suppress(Exception):
                    result.append(dict(item))
        return result

    def _pick_space(self, spaces: list[dict]) -> str | None:
        if self._space_override:
            for space in spaces:
                if str(space.get("id", "")) == self._space_override:
                    return self._space_override
            aplogger.warning(
                "Saber-MemorySync: 指定空间 %s 不在库中，改取现有空间", self._space_override
            )
        if not spaces:
            return None
        return str(spaces[0].get("id") or "") or None

    @staticmethod
    def _format_time(ts: float) -> str:
        if not ts:
            return "从未"
        return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts))


__all__ = ["MemorySyncManager", "DEFAULT_DATA_DIR"]
