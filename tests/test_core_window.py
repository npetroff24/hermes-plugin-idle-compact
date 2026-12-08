"""Остаток окна кеша по часам ядра: 0 — это протухшая запись, а не «окна нет».

Реальный случай 17:30:02: после перезапуска gateway агент создан заново,
часы ядра ещё держали запись прошлого хода, остаток вышел 0. Планировщик
отбросил ноль и ушёл на выселение — таймер 59:30, то есть за пределы
30 минут, после которых ядро ломает кеш. Правильно: взять этот срок из
записи самого ядра, он от времени не зависит.
"""
import importlib.util
import sys
import time
import types
import unittest
from pathlib import Path

PLUGIN_DIR = Path(__file__).resolve().parent.parent


def load_init():
    spec = importlib.util.spec_from_file_location("ic_core_window", PLUGIN_DIR / "__init__.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["ic_core_window"] = mod
    spec.loader.exec_module(mod)
    return mod


class TestCoreWindowRemaining(unittest.TestCase):
    def _mod(self):
        return load_init()

    def _set_window(self, mod, window):
        from agent import prompt_cache_clock as clock

        mod_patch = types.SimpleNamespace(cache_window=lambda agent: window)
        self._orig = (clock.cache_window,)
        clock.cache_window = mod_patch.cache_window
        self.addCleanup(setattr, clock, "cache_window", self._orig[0])
        return mod

    def _window(self, end, tier="30m", confidence=None):
        from agent.prompt_cache_clock import PROVEN

        return types.SimpleNamespace(
            estimated_until=end, guaranteed_until=end,
            tier=tier, confidence=confidence or PROVEN,
        )

    def test_future_window_returns_remaining(self):
        mod = self._mod()
        self._set_window(mod, self._window(time.time() + 900))
        left = mod._core_window_remaining(object())
        self.assertTrue(880 <= left <= 900, left)

    def test_stale_window_uses_core_break_interval(self):
        mod = self._mod()
        # Запись прошлого хода: остаток 0, срок ядра 30 минут -> берём 1800.
        self._set_window(mod, self._window(time.time() - 3600, tier="30m"))
        self.assertEqual(mod._core_window_remaining(object()), 1800.0)

    def test_stale_window_with_other_interval(self):
        mod = self._mod()
        self._set_window(mod, self._window(time.time() - 60, tier="1h"))
        self.assertEqual(mod._core_window_remaining(object()), 3600.0)

    def test_stale_window_without_interval_is_unknown(self):
        mod = self._mod()
        self._set_window(mod, self._window(time.time() - 60, tier=None))
        self.assertIsNone(mod._core_window_remaining(object()))

    def test_no_estimate_is_unknown(self):
        mod = self._mod()
        self._set_window(mod, self._window(None))
        self.assertIsNone(mod._core_window_remaining(object()))

    def test_unproven_confidence_is_unknown(self):
        mod = self._mod()
        self._set_window(mod, self._window(time.time() + 600, confidence="guessed"))
        self.assertIsNone(mod._core_window_remaining(object()))


if __name__ == "__main__":
    unittest.main()
