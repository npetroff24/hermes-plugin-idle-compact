"""Регрессия 0.9.71: флаг did_compress доходит из run() в work().

Без ``nonlocal did_compress`` в run() присваивание делало did_compress
локальной переменной run(), а work() видел False. Тогда после успешного
тёплого сжатия savings.end_compaction не звался (леджер молчал), а агент
не выселялся (версии 0.9.55–0.9.70).
"""

from __future__ import annotations

import importlib
import importlib.util
import sys
import threading
import time
import types
import unittest
from pathlib import Path
from unittest import mock

from _bootstrap import AGENT_HOME  # noqa: E402,F401  (кладёт исходники ядра в sys.path)

PLUGIN_DIR = Path(__file__).resolve().parent.parent
_MOD_NAME = "ic_did_compress"


def load_init():
    spec = importlib.util.spec_from_file_location(_MOD_NAME, PLUGIN_DIR / "__init__.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[_MOD_NAME] = mod
    spec.loader.exec_module(mod)
    return mod


class FakeComp:
    awaiting_real_usage_after_compression = False
    _compression_skipped_due_to_lock = False

    def __init__(self):
        self.warm_started = False

    def get_active_compression_failure_cooldown(self):
        return False

    def begin_warm(self, body, cfg):
        self.warm_started = True

    def end_warm(self):
        return {"cache_read": 500000, "fresh_input": 10, "output_tokens": 500}


class FakeAgent:
    compression_enabled = True
    api_mode = "chat_completions"
    compression_checkpoint_required = False
    base_url = "http://test"
    api_key = "k"
    provider = "test"
    _last_compress_aborted = False

    def __init__(self, comp, holder):
        self.context_compressor = comp
        self._holder = holder

    def _compress_context(self, messages, *a, **kw):
        # Сжатая история — маленькая: шринк налицо.
        self._holder["msgs"] = [{"role": "user", "content": "summary"}]


class FakeCtx:
    def run(self, fn):
        fn()


class FakeRunner:
    def __init__(self):
        self.evicted = []

    def _evict_cached_agent(self, route):
        self.evicted.append(route)


def _join_thread(name_prefix: str, timeout: float = 10.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        for th in threading.enumerate():
            if th.name == name_prefix:
                th.join(timeout=max(0.05, deadline - time.time()))
                return True
        time.sleep(0.01)
    return False


class TestDidCompressFlag(unittest.TestCase):
    def setUp(self):
        self.mod = load_init()
        self.sv = importlib.import_module(f"{_MOD_NAME}.savings")

    def _run_compress(self):
        holder = {
            "msgs": [
                {"role": "user" if i % 2 == 0 else "assistant", "content": "x" * 400}
                for i in range(200)
            ]
        }
        comp = FakeComp()
        agent = FakeAgent(comp, holder)
        runner = FakeRunner()
        session_id = "sess-didflag-0001"

        gw = types.ModuleType("gateway")
        gw.__path__ = []  # type: ignore[attr-defined]
        gw_run = types.ModuleType("gateway.run")
        gw_run._cached_agent_for_hygiene = lambda r, route: agent  # type: ignore[attr-defined]

        with mock.patch.object(self.mod, "_history_getter",
                               lambda c: (lambda sid: holder["msgs"])), \
             mock.patch.object(self.mod, "_warm_body",
                               lambda sid: ({"messages": []}, {"base_url": "http://test",
                                                               "api_mode": "chat_completions"})), \
             mock.patch.object(self.mod, "_gate_floor", lambda *a, **k: 1000), \
             mock.patch.dict(sys.modules, {"gateway": gw, "gateway.run": gw_run}), \
             mock.patch.object(self.sv, "begin_compaction") as begin, \
             mock.patch.object(self.sv, "end_compaction") as end, \
             mock.patch.object(self.sv, "log_summary") as summ, \
             mock.patch.object(self.sv, "abort_compaction") as abort:
            self.mod._do_compress(
                session_id, "deepseek-v4.1-flash", 100000, FakeCtx(),
                agent=agent, route="route-1", runner=runner,
                idle_since=time.time() - 2000,
            )
            joined = _join_thread(f"idle-compact-{session_id[:8]}")
            return {
                "joined": joined, "begin": begin, "end": end, "summ": summ,
                "abort": abort, "runner": runner, "comp": comp,
            }

    def test_successful_compaction_calls_end_compaction(self):
        res = self._run_compress()
        self.assertTrue(res["joined"], "поток сжатия не завершился")
        self.assertTrue(res["begin"].called)
        res["end"].assert_called_once()
        res["summ"].assert_called_once()
        res["abort"].assert_not_called()

    def test_successful_compaction_evicts_agent(self):
        res = self._run_compress()
        self.assertEqual(res["runner"].evicted, ["route-1"])


if __name__ == "__main__":
    unittest.main()
