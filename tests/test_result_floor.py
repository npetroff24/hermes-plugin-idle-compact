"""Пол гейта от ожидаемого результата сжатия.

Гейт не может быть меньше, чем втрое больше того, что останется после сжатия:
иначе плагин лезет в сессию, где выигрыш нулевой, и тратит событие зря.
Результат = голова (system prompt + protect_first_n) + потолок саммари + хвост,
и все три читаются с живого движка, а не из цели сжатия.
"""
import importlib.util
import sys
import tempfile
import types
import unittest
from pathlib import Path

PLUGIN_DIR = Path(__file__).resolve().parent.parent


def load_init():
    spec = importlib.util.spec_from_file_location("ic_result_floor", PLUGIN_DIR / "__init__.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["ic_result_floor"] = mod
    spec.loader.exec_module(mod)
    return mod


def _config(ratio: float) -> str:
    return (
        "compression:\n  threshold: 0.9\n"
        "plugins:\n  entries:\n    idle-compact:\n      settings:\n"
        f"        idle_gate_ratio: {ratio}\n"
    )


def _comp(**kw):
    base = dict(threshold_tokens=900000, context_length=1000000, max_summary_tokens=10000,
                tail_token_budget=25000, protect_first_n=3, summary_target_ratio=0.2)
    base.update(kw)
    return types.SimpleNamespace(**base)


class TestResultFloor(unittest.TestCase):
    def _mod(self, ratio: float):
        mod = load_init()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        home = Path(tmp.name)
        (home / "config.yaml").write_text(_config(ratio), encoding="utf-8")
        mod._home = lambda: home  # type: ignore[attr-defined]
        return mod

    def test_small_k_is_lifted_to_three_results(self):
        mod = self._mod(0.1)
        # 0.1 × 900 000 = 90 000, но результат ~35 000 → пол 105 000.
        self.assertEqual(mod._gate_floor(_comp()), 105000)

    def test_big_k_still_wins(self):
        mod = self._mod(0.3)
        # 0.3 × 900 000 = 270 000 — выше пола 105 000, значит действует он.
        self.assertEqual(mod._gate_floor(_comp()), 270000)

    def test_small_window_result_floor(self):
        mod = self._mod(0.3)
        comp = _comp(threshold_tokens=150000, context_length=200000, tail_token_budget=10000)
        # 0.3 × 150 000 = 45 000 против 3 × (10 000 + 10 000) = 60 000.
        self.assertEqual(mod._gate_floor(comp), 60000)

    def test_legacy_tail_raises_the_floor(self):
        mod = self._mod(0.3)
        comp = _comp(tail_token_budget=180000)
        # legacy-хвост равен 20% порога: 3 × (10 000 + 180 000) = 570 000.
        self.assertEqual(mod._gate_floor(comp), 570000)

    def test_head_is_counted_from_messages(self):
        mod = self._mod(0.1)
        messages = [
            {"role": "system", "content": "s" * 40000},
            {"role": "user", "content": "u" * 4000},
            {"role": "assistant", "content": "a" * 4000},
        ]
        head_only = mod._gate_floor(_comp())
        with_head = mod._gate_floor(_comp(), messages=messages)
        self.assertGreater(with_head, head_only)


if __name__ == "__main__":
    unittest.main()
