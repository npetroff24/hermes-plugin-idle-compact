"""Задержка таймера = min(TTL модели, TTL выселения агента) минус 30 с."""
import importlib.util
import sys
import tempfile
import unittest
from pathlib import Path

PLUGIN_DIR = Path(__file__).resolve().parent.parent


def load_init():
    spec = importlib.util.spec_from_file_location("ic_under_test", PLUGIN_DIR / "__init__.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["ic_under_test"] = mod
    spec.loader.exec_module(mod)
    return mod


class TestEvictCap(unittest.TestCase):
    """Планировщик упирается в выселение агента раньше TTL провайдера."""

    def _mod_with_config(self, text: str):
        mod = load_init()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        (Path(tmp.name) / "config.yaml").write_text(text, encoding="utf-8")
        mod._home = lambda: Path(tmp.name)  # type: ignore[attr-defined]
        return mod

    def test_unknown_window_caps_at_assumed_30_minutes(self):
        mod = self._mod_with_config("compression:\n  threshold_tokens: 100000\n")
        self.assertEqual(mod._evict_ttl(), 3600.0)
        # Окно ядра неизвестно -> считаем 30 минут: 1800 - 180 = 1620.
        # Режет и TTL провайдера (5070), и выселение (3570): выстрел дальше
        # 27 минут попадает в уже холодный кеш (реальный случай 59:30).
        self.assertAlmostEqual(mod._delay_for_model("deepseek-v4.1-flash"), 1620.0)

    def test_zero_window_is_treated_as_unknown(self):
        mod = self._mod_with_config("compression:\n  threshold_tokens: 100000\n")
        # 0 значит «окно ядра кончилось»: планировать по нему нельзя.
        self.assertAlmostEqual(
            mod._delay_for_model("deepseek-v4.1-flash", window_s=0.0), 1620.0)

    def test_raised_evict_unlocks_deepseek_with_known_window(self):
        mod = self._mod_with_config("agent:\n  agent_cache:\n    idle_ttl_secs: 5400\n")
        self.assertEqual(mod._evict_ttl(), 5400.0)
        # Окно известно и большое: min(5100, 5400, 5400) - 30 = 5070.
        self.assertAlmostEqual(
            mod._delay_for_model("deepseek-v4.1-flash", window_s=5400.0), 5070.0)

    def test_short_models_unaffected(self):
        mod = self._mod_with_config("agent:\n  agent_cache:\n    idle_ttl_secs: 5400\n")
        # min(600, 5400) - 30 = 570.
        self.assertAlmostEqual(mod._delay_for_model("muse-spark-1.3-contributor"), 570.0)

    def test_core_window_caps_delay(self):
        mod = self._mod_with_config("compression:\n  threshold_tokens: 100000\n")
        # Окно ядра 1800 -> 1800 - 180 = 1620: успеваем закоммитить до его тика.
        self.assertAlmostEqual(
            mod._delay_for_model("deepseek-v4.1-flash", window_s=1800.0), 1620.0)

    def test_core_window_does_not_delay_short_model(self):
        mod = self._mod_with_config("compression:\n  threshold_tokens: 100000\n")
        # Своя смерть кеша (600 - 30) раньше окна ядра.
        self.assertAlmostEqual(
            mod._delay_for_model("muse-spark-1.3-contributor", window_s=1800.0), 570.0)

    def test_broken_config_falls_back(self):
        mod = self._mod_with_config("agent: [unclosed\n")
        self.assertEqual(mod._evict_ttl(), 3600.0)

    def test_evict_cap_warns_once(self):
        mod = self._mod_with_config("compression:\n  threshold_tokens: 100000\n")
        # Окно известно и больше выселения: режет именно выселение (3570).
        with self.assertLogs("ic_under_test", level="WARNING") as logs:
            mod._delay_for_model("deepseek-v4.1-flash", window_s=5000.0)
        self.assertTrue(
            any("idle_ttl_secs" in line for line in logs.output),
            logs.output,
        )
        # Второй вызов молчит — подсказка одноразовая.
        with self.assertNoLogs("ic_under_test", level="WARNING"):
            mod._delay_for_model("deepseek-v4.1-flash", window_s=5000.0)


if __name__ == "__main__":
    unittest.main()
