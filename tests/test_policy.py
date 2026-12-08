"""Страж «единого источника»: времена заданы в policy.py, а не по файлам.

Тест читает исходники как AST (не как текст): числа в докстрингах, тестовых
данных и версии плагина не считаются, в отличие от литералов в коде.
"""

from __future__ import annotations

import ast
import importlib
import sys
import types
import unittest
from pathlib import Path

PLUGIN_DIR = Path(__file__).resolve().parents[1]

# Значения времени жизни: жить они должны только в policy.py и model_ttl.py.
BANNED = {600, 7200, 3600, 600.0, 7200.0, 3600.0}
ALLOWED_FILES = {"policy.py", "model_ttl.py"}


def _policy():
    """Загрузить policy.py как часть синтетического пакета (нужны relative imports)."""
    name = "idle_compact_pkg"
    if name not in sys.modules:
        pkg = types.ModuleType(name)
        pkg.__path__ = [str(PLUGIN_DIR)]  # type: ignore[attr-defined]
        sys.modules[name] = pkg
    return importlib.import_module(f"{name}.policy")


class TestNoScatteredTimeLiterals(unittest.TestCase):
    def test_time_literals_only_in_policy(self):
        offenders: list[str] = []
        for path in sorted(PLUGIN_DIR.glob("*.py")):
            if path.name in ALLOWED_FILES:
                continue
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, ast.Constant) and not isinstance(node.value, bool):
                    if isinstance(node.value, (int, float)) and node.value in BANNED:
                        offenders.append(f"{path.name}:{node.lineno} = {node.value!r}")
        self.assertEqual(offenders, [], "литералы времени вне policy.py: " + ", ".join(offenders))

    def test_client_has_no_module_timeout_constant(self):
        """Таймаут приходит параметром из policy, а не константой клиента."""
        src = (PLUGIN_DIR / "warm_client.py").read_text(encoding="utf-8")
        tree = ast.parse(src)
        assigned = {
            t.id
            for node in tree.body if isinstance(node, ast.Assign)
            for t in node.targets if isinstance(t, ast.Name)
        }
        self.assertNotIn("TIMEOUT", assigned)


class TestPolicyValues(unittest.TestCase):
    def test_arm_window_equals_provider_ttl(self):
        p = _policy()
        # Один запас на всё: копия живёт ровно столько, сколько кеш.
        self.assertAlmostEqual(p.arm_window_for("deepseek-v4.1-flash"), 5100)
        self.assertAlmostEqual(p.arm_window_for("claude-sonnet"), 300)

    def test_capture_age_matches_provider_ttl(self):
        p = _policy()
        self.assertEqual(p.capture_max_age_for("deepseek-v4.1-flash"), 5100.0)
        self.assertEqual(p.capture_max_age_for("muse-spark-1.3-contributor"), 600.0)

    def test_schedule_delay_is_capped_by_eviction(self):
        p = _policy()
        # Окно известно и больше выселения — режет выселение (3600 - 30).
        self.assertAlmostEqual(p.schedule_delay_for("deepseek-v4.1-flash", 3600.0, 5000.0),
                               3600.0 - p.SCHEDULE_MARGIN_S)
        self.assertAlmostEqual(p.schedule_delay_for("claude-sonnet", 3600.0, 5000.0),
                               300 - p.SCHEDULE_MARGIN_S)

    def test_unknown_window_falls_back_to_assumed_core_window(self):
        p = _policy()
        # Окно неизвестно (None) или уже кончилось (0) — считаем 30 минут.
        for window in (None, 0.0, -5.0):
            self.assertAlmostEqual(
                p.schedule_delay_for("deepseek-v4.1-flash", 3600.0, window),
                1800.0 - p.CORE_COMMIT_MARGIN_S,
                msg=f"window={window!r}",
            )

    def test_short_eviction_still_binds_before_assumed_window(self):
        p = _policy()
        # Выселение через 15 минут короче допущения — оно и режет.
        self.assertAlmostEqual(
            p.schedule_delay_for("deepseek-v4.1-flash", 900.0, None),
            900.0 - p.SCHEDULE_MARGIN_S)

    def test_schedule_delay_is_capped_by_core_window(self):
        p = _policy()
        # Окно ядра 1800 -> запас на коммит, а не 30 с.
        self.assertAlmostEqual(p.schedule_delay_for("deepseek-v4.1-flash", 3600.0, 1800.0),
                               1800.0 - p.CORE_COMMIT_MARGIN_S)
        # Короткий TTL модели всё равно раньше: spark 600 - 30 = 570.
        self.assertAlmostEqual(p.schedule_delay_for("muse-spark-1.3-contributor", 3600.0, 1800.0), 570.0)

    def test_unknown_model_not_capped_by_table(self):
        p = _policy()
        self.assertAlmostEqual(p.schedule_delay_for("my-model-x", 3600.0, 1800.0),
                               1800.0 - p.CORE_COMMIT_MARGIN_S)

    def test_schedule_margin_is_absolute(self):
        p = _policy()
        # Короткий TTL: запас 30 с, а не доля; ниже MIN_DELAY не опускаемся.
        self.assertAlmostEqual(p.schedule_delay_for("claude-sonnet", 60.0), p.MIN_DELAY_S)

    def test_watchdog_grace_has_named_floor(self):
        p = _policy()
        self.assertEqual(p.watchdog_grace(10.0), p.WATCHDOG_MIN_GRACE_S)
        self.assertAlmostEqual(p.watchdog_grace(5000.0), 10000.0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
