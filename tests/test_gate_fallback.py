"""Гейт по доле порога, когда живого компрессора под рукой нет.

Порог в конфиге бывает долей окна (``threshold: 0.9``), а окно приходит от
живого движка. В хуках без движка окна нет — раньше гейт молча становился
``None`` (в логе «gate n/a»), хотя замеренное окно модели уже лежит в
``idle_compact_windows.json``.
"""
import importlib.util
import json
import sys
import tempfile
import types
import unittest
from pathlib import Path

PLUGIN_DIR = Path(__file__).resolve().parent.parent


def load_init():
    spec = importlib.util.spec_from_file_location("ic_gate_fallback", PLUGIN_DIR / "__init__.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["ic_gate_fallback"] = mod
    spec.loader.exec_module(mod)
    return mod


class TestGateWithoutCompressor(unittest.TestCase):
    def _mod(self, config: str, windows: dict[str, int]):
        mod = load_init()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        home = Path(tmp.name)
        (home / "config.yaml").write_text(config, encoding="utf-8")
        (home / "idle_compact_windows.json").write_text(json.dumps(windows), encoding="utf-8")
        mod._home = lambda: home  # type: ignore[attr-defined]
        return mod

    def test_timer_gate_uses_cached_window(self):
        mod = self._mod("compression:\n  threshold: 0.9\n", {"deepseek-v4.1-flash": 1000000})
        # comp=None: это строка таймера, живого движка там нет.
        self.assertEqual(mod._live_gate(None, model="deepseek-v4.1-flash"), 450000)

    def test_fire_floor_uses_cached_window(self):
        mod = self._mod("compression:\n  threshold: 0.9\n", {"deepseek-v4.1-flash": 1000000})
        comp = types.SimpleNamespace(context_length=0, model="deepseek-v4.1-flash")
        self.assertEqual(mod._gate_floor(comp), 450000)

    def test_live_window_wins_over_cache(self):
        mod = self._mod("compression:\n  threshold: 0.9\n", {"deepseek-v4.1-flash": 1000000})
        comp = types.SimpleNamespace(context_length=200000, model="deepseek-v4.1-flash")
        # Доля считается от фактического окна движка: 0.5 × 0.9 × 200 000.
        self.assertEqual(mod._gate_floor(comp), 90000)

    def test_unknown_model_stays_none(self):
        mod = self._mod("compression:\n  threshold: 0.9\n", {})
        self.assertIsNone(mod._live_gate(None, model="no-such-model"))


if __name__ == "__main__":
    unittest.main()
