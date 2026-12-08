"""Плагин сжимает только тёплым; окно кеша читается у ядра.

Холодное сжатие — работа самого Hermes (его cache-edge compact). Если кеш уже
мёртв, плагину там делать нечего: без скидки в 15 раз он не нужен.
"""

import importlib.util
import sys
import time
import types
import unittest
from pathlib import Path

PLUGIN_DIR = Path(__file__).resolve().parent.parent


def load_init():
    spec = importlib.util.spec_from_file_location("ic_warm_only", PLUGIN_DIR / "__init__.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["ic_warm_only"] = mod
    spec.loader.exec_module(mod)
    return mod


def _window(confidence="declared", remaining=1700.0, tier="30m"):
    end = time.time() + remaining
    return types.SimpleNamespace(
        confidence=confidence,
        guaranteed_until=end,
        estimated_until=end,
        tier=tier,
    )


class TestWarmOnly(unittest.TestCase):
    def setUp(self):
        self.mod = load_init()
        pkg = sys.modules.setdefault("agent", types.ModuleType("agent"))
        self._saved = sys.modules.get("agent.prompt_cache_clock")
        self.addCleanup(self._restore, pkg)

    def _restore(self, pkg):
        if self._saved is None:
            sys.modules.pop("agent.prompt_cache_clock", None)
            if hasattr(pkg, "prompt_cache_clock"):
                delattr(pkg, "prompt_cache_clock")
        else:
            sys.modules["agent.prompt_cache_clock"] = self._saved
            pkg.prompt_cache_clock = self._saved

    def _install(self, window, warm):
        fake = types.ModuleType("agent.prompt_cache_clock")
        fake.PROVEN = "proven"
        fake.DECLARED = "declared"
        fake.cache_window = lambda agent: window
        fake.cache_certainly_warm = lambda w, now=None: bool(warm)
        sys.modules["agent.prompt_cache_clock"] = fake
        sys.modules["agent"].prompt_cache_clock = fake

    def test_window_remaining_reads_estimate(self):
        self._install(_window(remaining=1700.0), warm=True)
        left = self.mod._core_window_remaining(object())
        self.assertIsNotNone(left)
        self.assertAlmostEqual(left, 1700.0, delta=5)

    def test_window_remaining_past_end_uses_core_break_interval(self):
        # Устаревшая запись прошлого хода: остаток 0 -> срок ядра 30 минут.
        self._install(_window(remaining=-30.0, tier="30m"), warm=True)
        self.assertEqual(self.mod._core_window_remaining(object()), 1800.0)

    def test_window_remaining_past_end_without_tier_is_unknown(self):
        self._install(_window(remaining=-30.0, tier=None), warm=False)
        self.assertIsNone(self.mod._core_window_remaining(object()))

    def test_assumed_window_not_trusted(self):
        self._install(_window(confidence="assumed", remaining=1700.0), warm=True)
        self.assertIsNone(self.mod._core_window_remaining(object()))

    def test_no_window_means_no_bound(self):
        self._install(None, warm=False)
        self.assertIsNone(self.mod._core_window_remaining(object()))
        self.assertFalse(self.mod._cache_warm_now(object()))

    def test_warm_flag_decides(self):
        self._install(_window(), warm=True)
        self.assertTrue(self.mod._cache_warm_now(object()))
        self._install(_window(), warm=False)
        self.assertFalse(self.mod._cache_warm_now(object()))


if __name__ == "__main__":
    unittest.main()
