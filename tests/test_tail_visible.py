"""Режим хвоста виден в интерфейсе: живой движок, фолбэк конфига, панель.

Пользователь не должен читать логи, чтобы понять lean или legacy: панель
`/idle-compact`, тост по клику и подсказка чипа обязаны называть режим,
размер хвоста, ожидаемый остаток и полосу срабатывания фонового сжатия.
"""
import importlib.util
import sys
import types
import unittest
from pathlib import Path
from unittest import mock

PLUGIN_DIR = Path(__file__).resolve().parent.parent


def load_init():
    spec = importlib.util.spec_from_file_location("ic_tail_visible", PLUGIN_DIR / "__init__.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["ic_tail_visible"] = mod
    spec.loader.exec_module(mod)
    return mod


CFG = {
    "compression": {"threshold": 0.9, "target_ratio": 0.2, "tail_mode": "legacy"},
    "plugins": {"entries": {"idle-compact": {"settings": {"idle_gate_ratio": 0.3}}}},
}
RATIO = 0.3
WINDOW = 1048576
THRESHOLD = 943718


class TailVisibleTest(unittest.TestCase):
    def setUp(self):
        self.mod = load_init()

    def _engine(self, mode: str, tail: int):
        return types.SimpleNamespace(
            tail_mode=mode, tail_token_budget=tail, max_summary_tokens=10000,
            threshold_tokens=THRESHOLD, context_length=WINDOW,
        )

    def test_engine_mode_wins_over_config(self):
        comp = self._engine("lean", 25000)
        with mock.patch.object(self.mod, "_resident", return_value=(None, comp, "", None)), \
                mock.patch.object(self.mod, "_read_config", return_value=CFG):
            ti = self.mod._tail_info("sid")
        self.assertEqual(ti["mode"], "lean")
        self.assertEqual(ti["tail"], 25000)
        self.assertEqual(ti["after"], 35000)
        self.assertEqual(ti["source"], "engine")

    def test_config_legacy_fallback(self):
        with mock.patch.object(self.mod, "_resident", return_value=None), \
                mock.patch.object(self.mod, "_read_config", return_value=CFG), \
                mock.patch.object(self.mod, "_session_row",
                                  return_value={"model": "deepseek-v4.1-flash"}), \
                mock.patch.object(self.mod, "_cached_window", return_value=WINDOW):
            ti = self.mod._tail_info("sid")
        self.assertEqual(ti["mode"], "legacy")
        self.assertEqual(ti["tail"], int(THRESHOLD * 0.2))
        self.assertEqual(ti["source"], "config")
        self.assertEqual(ti["share"], int(RATIO * THRESHOLD))

    def test_status_prints_mode_and_firing_band(self):
        ti = {"mode": "legacy", "tail": 188743, "summary": 10000, "after": 198743,
              "threshold": THRESHOLD, "share": 283115, "source": "engine",
              "gate": 680000, "state": "", "reason": "", "gate_source": "engine"}
        with mock.patch.object(self.mod, "_tail_info", return_value=ti), \
                mock.patch.object(self.mod, "_panel_context", return_value=500000), \
                mock.patch.object(self.mod, "_ledger_stats", return_value=None), \
                mock.patch.object(self.mod, "_panel_watch", return_value=""), \
                mock.patch.object(self.mod, "_read_config", return_value=CFG):
            out = self.mod._cmd_status("", session_id="sid")
        self.assertIn("tail: legacy", out)
        self.assertIn("after compaction", out)
        self.assertIn("background: fires between", out)
        self.assertIn("3× result floor", out)

    def test_toast_and_bar_carry_the_mode(self):
        ti = {"mode": "lean", "tail": 25000, "summary": 10000, "after": 35000,
              "threshold": THRESHOLD, "share": 283115, "source": "engine",
              "gate": 283115, "state": "", "reason": "", "gate_source": "engine"}
        with mock.patch.object(self.mod, "_panel_context", return_value=400000), \
                mock.patch.object(self.mod, "_ledger_stats", return_value=None), \
                mock.patch.object(self.mod, "_read_config", return_value=CFG), \
                mock.patch.object(self.mod, "_session_row",
                                  return_value={"model": "deepseek-v4.1-flash"}), \
                mock.patch.object(self.mod, "_cached_window", return_value=WINDOW):
            panel = self.mod._toast_panel("sid", tail=ti)
            bar = self.mod._bar_numbers("sid", tail=ti)
        self.assertIn("tail: lean", panel)
        self.assertEqual(bar["tail_mode"], "lean")
        self.assertEqual(bar["tail"], 25000)
        self.assertEqual(bar["after"], 35000)


if __name__ == "__main__":
    unittest.main()
