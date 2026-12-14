"""Guard от двойного сжатия: ядро сжало — таймер пропускает."""
import importlib.util
import sys
import time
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


class TestPostCompactionGuard(unittest.TestCase):
    def setUp(self):
        self.mod = load_init()
        with self.mod._core_compactions_lock:
            self.mod._core_compactions.clear()

    def test_handler_records_session(self):
        self.mod._on_post_compaction(session_id="s1", after_tokens=50000,
                                     reason="cache_expiry")
        rec = self.mod._core_record("s1")
        self.assertIsNotNone(rec)
        assert rec is not None
        self.assertLess(abs(rec[0] - time.time()), 5)
        self.assertEqual(rec[1], 50000)

    def test_handler_records_old_session_too(self):
        self.mod._on_post_compaction(session_id="child", old_session_id="parent",
                                     after_tokens=1000, reason="threshold")
        self.assertIsNotNone(self.mod._core_record("child"))
        self.assertIsNotNone(self.mod._core_record("parent"))

    def test_handler_ignores_empty(self):
        self.mod._on_post_compaction()
        self.mod._on_post_compaction(session_id=None, old_session_id="")
        with self.mod._core_compactions_lock:
            self.assertEqual(self.mod._core_compactions, {})

    def test_stale_record_dropped(self):
        with self.mod._core_compactions_lock:
            self.mod._core_compactions["old"] = (
                time.time() - self.mod._CORE_COMPACTION_TTL_S - 1, 10)
        self.assertIsNone(self.mod._core_record("old"))
        with self.mod._core_compactions_lock:
            self.assertNotIn("old", self.mod._core_compactions)

    def test_apply_core_size_takes_min(self):
        self.mod._on_post_compaction(session_id="s2", after_tokens=10000)
        self.assertEqual(self.mod._apply_core_size("s2", 100000), 10000)

    def test_apply_core_size_keeps_fresh_size_after_core_compaction(self):
        """Размер, записанный позже сжатия, уже учитывает рост — не подменяем."""
        self.mod._on_post_compaction(session_id="s4", after_tokens=160000)
        rec = self.mod._core_record("s4")
        assert rec is not None
        self.assertEqual(self.mod._apply_core_size("s4", 282500, rec[0] + 60), 282500)
        # запись старше сжатия описывает состояние до него — подменяем как раньше
        self.assertEqual(self.mod._apply_core_size("s4", 282500, rec[0] - 60), 160000)

    def test_panel_context_not_pinned_to_post_compaction_size(self):
        """Чип не должен четыре часа показывать остаток после сжатия ядра."""
        import json
        import tempfile
        home = Path(tempfile.mkdtemp())
        self.mod._home = lambda: home  # type: ignore[assignment]
        self.mod._on_post_compaction(session_id="s5", after_tokens=160000)
        usage = home / "idle_compact_usage.json"
        usage.write_text(json.dumps({"s5": {"tokens": 282500, "ts": time.time()}}),
                         encoding="utf-8")
        self.assertEqual(self.mod._panel_context("s5"), 282500)
        # протухшая запись размера (до сжатия) — по-прежнему режем до остатка
        usage.write_text(json.dumps({"s5": {"tokens": 282500, "ts": 1.0}}), encoding="utf-8")
        self.assertEqual(self.mod._panel_context("s5"), 160000)

    def test_apply_core_size_no_record(self):
        self.assertEqual(self.mod._apply_core_size("nope", 100000), 100000)

    def test_guard_not_held_after_proactive_prune(self):
        """Чистка выхлопа при смене модели — не повод держать плагина 4 часа."""
        self.mod._on_post_compaction(session_id="s6", after_tokens=31301,
                                     reason="proactive_prune")
        rec = self.mod._core_record("s6")
        self.assertFalse(self.mod._core_guard_active(rec))
        st = self.mod._compaction_state("s6")
        self.assertNotEqual(st["state"], "core-owns")

    def test_guard_held_after_real_compaction(self):
        self.mod._on_post_compaction(session_id="s7", after_tokens=159882,
                                     reason="threshold")
        rec = self.mod._core_record("s7")
        self.assertTrue(self.mod._core_guard_active(rec))
        st = self.mod._compaction_state("s7")
        self.assertEqual(st["state"], "core-owns")

    def test_fire_skips_when_core_compacted_after_arm(self):
        calls = []
        self.mod._session_row = lambda sid: calls.append(sid) or {"id": sid}  # type: ignore[attr-defined]
        stamp = time.time() - 10
        self.mod._on_post_compaction(session_id="s3", after_tokens=1000)
        self.mod._fire("s3", stamp, "m")
        self.assertEqual(calls, [])

    def test_fire_proceeds_when_record_older_than_stamp(self):
        calls = []
        self.mod._session_row = lambda sid: calls.append(sid) or None  # type: ignore[attr-defined]
        self.mod._on_post_compaction(session_id="s4", after_tokens=1000)
        time.sleep(0.01)
        self.mod._fire("s4", time.time(), "m")
        self.assertEqual(calls, ["s4"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
