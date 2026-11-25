"""记忆向量补同步司职之离线桩测（不碰线上知识库）。

以假 p_memory、假提供商与临时数据目录跑通：就位注册、补齐触发、冷却、
回调与异常降级。直接以 python 运行即可，无需 pytest。
"""

from __future__ import annotations

import asyncio
import json
import sys
import tempfile
import types
from pathlib import Path

PLUGIN_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PLUGIN_DIR))

import memory_sync  # noqa: E402
from memory_sync import MemorySyncManager  # noqa: E402


class FakeEmbeddings:
    def __init__(self, kb) -> None:
        self._kb = kb
        self.registered: list[tuple[str, object]] = []
        self.sync_calls: list[str] = []

    def spaces(self):
        return [{"id": "angel-fake-8", "model": "fake", "dimension": 8}]

    def register_embedder(self, space_id, callback, **kwargs):
        self.registered.append((space_id, callback))

    def sync(self, space_id):
        self.sync_calls.append(space_id)
        self._kb.synced = True
        return {"value": {"scanned": 3, "written": 1}}


class FakeKB:
    def __init__(self, data_dir: str) -> None:
        self.data_dir = data_dir
        self.embeddings = FakeEmbeddings(self)
        self.synced = False


class FakeProvider:
    def __init__(self) -> None:
        self.calls: list[list[str]] = []

    async def get_embeddings(self, texts):
        self.calls.append(list(texts))
        return [[0.0] * 8 for _ in texts]

    def get_model_info(self):
        return {"provider_id": "Fake/Embed", "model_name": "fake-embed"}


class FakeContext:
    def __init__(self, provider) -> None:
        self._provider = provider

    def set_provider(self, provider) -> None:
        self._provider = provider

    async def get_provider_by_id(self, provider_id):
        return self._provider if provider_id == "Fake/Embed" else None


def _install_fake_pmemory(monkey_kb: FakeKB):
    module = types.ModuleType("p_memory")
    module.KnowledgeBase = lambda data_dir: monkey_kb
    sys.modules["p_memory"] = module


def _write_angel_config(data_root: Path, provider_id: str) -> None:
    config_dir = data_root / "config"
    config_dir.mkdir(parents=True, exist_ok=True)
    (config_dir / "astrbot_plugin_angel_memory_config.json").write_text(
        json.dumps({"retrieval": {"embedding_provider_id": provider_id}}),
        encoding="utf-8",
    )


def run() -> None:
    checks = 0

    # --- 场景一：就位与启动补齐 ---
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        data_dir = root / "plugin_data" / "astrbot_plugin_angel_memory" / "pmemory"
        data_dir.mkdir(parents=True)
        _write_angel_config(root, "Fake/Embed")

        provider = FakeProvider()
        kb = FakeKB(str(data_dir))
        _install_fake_pmemory(kb)

        manager = MemorySyncManager(
            FakeContext(provider),
            {
                "memory_sync_enabled": True,
                "memory_sync_startup_delay_seconds": 0,
                "memory_sync_interval_seconds": 60,
                "memory_sync_cooldown_seconds": 0,
                "memory_sync_embedding_provider_id": "",
            },
            root,
            "astrbot_plugin_guard_saber",
        )
        asyncio.run(manager.start())
        assert manager.enabled and manager._ready, "应就位"
        assert manager._space_id == "angel-fake-8", "空间选取错误"
        assert len(kb.embeddings.registered) == 1, "应注册一次嵌入回调"

        asyncio.run(manager.trigger("startup"))
        assert kb.embeddings.sync_calls, "启动补齐未执行"
        assert all(call == "angel-fake-8" for call in kb.embeddings.sync_calls)

        # 回调本体：向量化批文本
        callback = kb.embeddings.registered[0][1]
        vectors = callback(["甲", "乙"])
        assert len(vectors) == 2 and len(vectors[0]) == 8, "回调返回形状错误"
        assert provider.calls == [["甲", "乙"]], "回调未调用提供商"

        asyncio.run(manager.stop())
        checks += 1

    # --- 场景二：冷却约束 ---
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        data_dir = root.joinpath(*memory_sync.DEFAULT_DATA_DIR)
        data_dir.mkdir(parents=True)
        _write_angel_config(root, "Fake/Embed")
        provider = FakeProvider()
        kb = FakeKB(str(data_dir))
        _install_fake_pmemory(kb)
        manager = MemorySyncManager(
            FakeContext(provider),
            {"memory_sync_cooldown_seconds": 120},
            root,
            "x",
        )
        asyncio.run(manager.start())
        assert asyncio.run(manager.trigger("a")) is True
        assert asyncio.run(manager.trigger("b")) is False, "冷却内不应重复补齐"
        assert len(kb.embeddings.sync_calls) == 1
        asyncio.run(manager.stop())
        checks += 1

    # --- 场景三：数据目录缺失则停用，不抛异常 ---
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        manager = MemorySyncManager(
            FakeContext(FakeProvider()), {}, root, "x"
        )
        asyncio.run(manager.start())
        assert manager.enabled is False, "缺目录应停用"
        assert asyncio.run(manager.trigger("x")) is False
        checks += 1

    # --- 场景四：提供商不可得则停用 ---
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        data_dir = root.joinpath(*memory_sync.DEFAULT_DATA_DIR)
        data_dir.mkdir(parents=True)
        manager = MemorySyncManager(
            FakeContext(FakeProvider()),
            {"memory_sync_embedding_provider_id": "Missing/Provider"},
            root,
            "x",
        )
        asyncio.run(manager.start())
        assert manager.enabled is True and manager._ready is False, "提供商缺失应留待下轮重试"
        checks += 1

    # --- 场景五：插件早于提供商就绪，后续触发应补上就位 ---
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        data_dir = root.joinpath(*memory_sync.DEFAULT_DATA_DIR)
        data_dir.mkdir(parents=True)
        _write_angel_config(root, "Fake/Embed")
        ctx = FakeContext(None)
        kb = FakeKB(str(data_dir))
        _install_fake_pmemory(kb)
        manager = MemorySyncManager(
            ctx,
            {
                "memory_sync_enabled": True,
                "memory_sync_startup_delay_seconds": 0,
                "memory_sync_interval_seconds": 60,
                "memory_sync_cooldown_seconds": 0,
            },
            root,
            "x",
        )
        asyncio.run(manager.start())
        assert manager._ready is False, "提供商未就绪时不应就位"
        ctx.set_provider(FakeProvider())
        assert asyncio.run(manager.trigger("manual")) is True, "重试后就位并补齐"
        assert manager._ready and kb.embeddings.sync_calls, "重试后就位"
        asyncio.run(manager.stop())
        checks += 1

    # --- 场景六：未就位时并发多次触发，不得自锁死 ---
    _saved_attempts = memory_sync.PROVIDER_RETRY_ATTEMPTS
    _saved_interval = memory_sync.PROVIDER_RETRY_INTERVAL
    memory_sync.PROVIDER_RETRY_ATTEMPTS = 1
    memory_sync.PROVIDER_RETRY_INTERVAL = 0.01
    try:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root.joinpath(*memory_sync.DEFAULT_DATA_DIR)
            data_dir.mkdir(parents=True)
            _write_angel_config(root, "Fake/Embed")
            ctx = FakeContext(None)
            kb = FakeKB(str(data_dir))
            _install_fake_pmemory(kb)
            manager = MemorySyncManager(
                ctx,
                {
                    "memory_sync_enabled": True,
                    "memory_sync_startup_delay_seconds": 0,
                    "memory_sync_interval_seconds": 60,
                    "memory_sync_cooldown_seconds": 0,
                },
                root,
                "x",
            )
            asyncio.run(manager.start())
            assert manager._ready is False

            async def _concurrent():
                return await asyncio.wait_for(
                    asyncio.gather(
                        manager.trigger("a"), manager.trigger("b"), manager.trigger("c")
                    ),
                    timeout=5,
                )

            results = asyncio.run(_concurrent())
            assert all(item is False for item in results), "提供商未就绪时应全数失败"
            assert len(kb.embeddings.sync_calls) == 0

            ctx.set_provider(FakeProvider())
            async def _retry():
                return await asyncio.wait_for(manager.trigger("manual"), timeout=5)

            assert asyncio.run(_retry()) is True, "重试后就位并补齐"
            assert manager._ready and len(kb.embeddings.sync_calls) == 1
            asyncio.run(manager.stop())
            checks += 1
    finally:
        memory_sync.PROVIDER_RETRY_ATTEMPTS = _saved_attempts
        memory_sync.PROVIDER_RETRY_INTERVAL = _saved_interval

    print(f"memory_sync 桩测通过：{checks} 个场景")


if __name__ == "__main__":
    run()
