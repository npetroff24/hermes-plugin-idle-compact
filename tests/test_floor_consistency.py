"""Единый порог фонового сжатия: anti-thrash при живом пороге, голова, запись last.

Раньше anti-thrash `last + target` жил за `return` в ветке живого порога и не
срабатывал ни разу; панель считала порог без головы (`3 × остаток`), поэтому
чип показывал «Ready» там, где сжатие скипалось (08.12: 300 000 против 335 544).
Эти тесты держат три инварианта: одна формула, голова в ней, last на диске.
"""
import importlib.util
import json
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

PLUGIN_DIR = Path(__file__).resolve().parent.parent


def load_init():
    spec = importlib.util.spec_from_file_location("ic_floor", PLUGIN_DIR / "__init__.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["ic_floor"] = mod
    spec.loader.exec_module(mod)
    return mod


CFG = {
    "compression": {"threshold": 0.9, "target_ratio": 0.1, "tail_mode": "legacy"},
    "plugins": {"entries": {"idle-compact": {"settings": {"idle_gate_ratio": 0.3}}}},
}


def make_comp(thr=900000, tail=90000, summary=10000, last=0, window=1000000, protect=3):
    return types.SimpleNamespace(
        threshold_tokens=thr,
        tail_token_budget=tail,
        max_summary_tokens=summary,
        last_compression_rough_tokens=last,
        summary_target_ratio=0.1,
        tail_mode="legacy",
        context_length=window,
        protect_first_n=protect,
        model="deepseek-v4.1-flash",
    )


class CompactionFloorTest(unittest.TestCase):
    def setUp(self):
        self.mod = load_init()

    def _floor(self, comp, messages=None):
        with mock.patch.object(self.mod, "_read_config", return_value=CFG), \
                mock.patch.object(self.mod, "_test_settings", return_value={}):
            return self.mod._compaction_floor(comp, "sid", messages)

    def test_antithrash_runs_with_live_threshold(self):
        # доля 270000, 3×(90000+10000+0)=300000, last+target=292928+90000=382928
        self.assertEqual(self._floor(make_comp(last=292928)), 382928)

    def test_without_last_the_3x_floor_wins(self):
        self.assertEqual(self._floor(make_comp(last=0)), 300000)

    def test_head_is_counted_when_messages_given(self):
        msgs = [
            {"role": "user", "content": "x" * 4000},
            {"role": "assistant", "content": "y" * 4000},
            {"role": "tool", "content": "z" * 4000},
        ]
        plain = self._floor(make_comp(last=0))
        with_head = self._floor(make_comp(last=0), msgs)
        self.assertGreater(with_head, plain)
        self.assertGreaterEqual(with_head - plain, 3 * 500)

    def test_test_gate_overrides_everything(self):
        with mock.patch.object(self.mod, "_read_config", return_value=CFG), \
                mock.patch.object(self.mod, "_test_settings",
                                  return_value={"gate": 12345}):
            self.assertEqual(self.mod._compaction_floor(make_comp(last=292928), "sid"), 12345)

    def test_gate_floor_is_the_same_function(self):
        comp = make_comp(last=292928)
        with mock.patch.object(self.mod, "_read_config", return_value=CFG), \
                mock.patch.object(self.mod, "_test_settings", return_value={}):
            self.assertEqual(self.mod._gate_floor(comp, "sid"),
                             self.mod._compaction_floor(comp, "sid"))


class LastRecordTest(unittest.TestCase):
    def setUp(self):
        self.mod = load_init()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)

    def test_last_survives_agent_eviction(self):
        with mock.patch.object(self.mod, "_home", return_value=self.home):
            self.mod._remember_last("s1", 292928)
            self.assertEqual(self.mod._known_last("s1"), 292928)
            data = json.loads((self.home / "idle_compact_last.json").read_text(encoding="utf-8"))
            self.assertIn("s1", data)
            self.assertEqual(data["s1"]["after"], 292928)

    def test_unknown_session_returns_none(self):
        with mock.patch.object(self.mod, "_home", return_value=self.home):
            self.assertIsNone(self.mod._known_last("nope"))


class StateTest(unittest.TestCase):
    def setUp(self):
        self.mod = load_init()

    def _state(self, comp, size, floor):
        with mock.patch.object(self.mod, "_core_record", return_value=None):
            return self.mod._compaction_state("sid", comp=comp, size=size, floor=floor)

    def test_below_floor(self):
        st = self._state(make_comp(), size=300000, floor=382928)
        self.assertEqual(st["state"], "below-floor")

    def test_go_at_or_above_floor(self):
        st = self._state(make_comp(), size=400000, floor=382928)
        self.assertEqual(st["state"], "go")

    def test_no_agent(self):
        with mock.patch.object(self.mod, "_core_record", return_value=None):
            st = self.mod._compaction_state("sid", comp=None)
        self.assertEqual(st["state"], "no-agent")


class PanelSizeTest(unittest.TestCase):
    """Размер в панели = max(usage, оценка истории), как в _fire/_do_compress."""

    def setUp(self):
        self.mod = load_init()

    def _panel(self, comp, usage=120000, est=322700, seen=0.0):
        with mock.patch.object(self.mod, "_cached_usage_entry", return_value=(usage, seen)), \
                mock.patch.object(self.mod, "_estimate_history", return_value=est), \
                mock.patch.object(self.mod, "_apply_core_size",
                                  side_effect=lambda sid, s, ts=None: s):
            return self.mod._panel_context("sid", comp=comp)

    def test_estimate_wins_over_stale_usage(self):
        # Скрин 09.12: чип 120K, бар приложения 322.7k — берём большее.
        self.assertEqual(self._panel(types.SimpleNamespace(context_length=1000000)), 322700)

    def test_usage_wins_when_estimate_smaller(self):
        self.assertEqual(
            self._panel(types.SimpleNamespace(context_length=1000000),
                        usage=500000, est=200000), 500000)

    def test_without_comp_only_usage(self):
        with mock.patch.object(self.mod, "_cached_usage_entry", return_value=(120000, 0.0)), \
                mock.patch.object(self.mod, "_apply_core_size",
                                  side_effect=lambda sid, s, ts=None: s):
            self.assertEqual(self.mod._panel_context("sid"), 120000)


if __name__ == "__main__":
    unittest.main()
