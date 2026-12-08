"""Планировщик: свежий дедлайн не должен страдать от протухших выстрелов.

Реальные случаи, которые эти тесты закрывают:
- выстрел пришёл на 147 с раньше текущего дедлайна (жили таймеры двух
  загрузок модуля);
- протухший выстрел удалял актуальный дедлайн из файла состояния, и после
  молчания сессия больше не сжималась;
- повторная загрузка плагина создавала второй набор таймеров и второй сторож.
"""
import importlib.util
import json
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path

PLUGIN_DIR = Path(__file__).resolve().parent.parent
SID = "local-" + "a" * 64


def load_init(name: str = "ic_sched"):
    spec = importlib.util.spec_from_file_location(name, PLUGIN_DIR / "__init__.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


class TestDeadlineSafety(unittest.TestCase):
    def _mod(self):
        mod = load_init("ic_sched_" + str(id(self)))
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        mod._home = lambda: self.home  # type: ignore[attr-defined]
        return mod

    def _write_pending(self, mod, deadline: float, stamp: float) -> None:
        (self.home / "idle_compact_pending.json").write_text(
            json.dumps({SID: {"deadline": deadline, "stamp": stamp,
                              "model": "deepseek-v4.1-flash", "pid": 123456}}),
            encoding="utf-8",
        )

    def _read_pending(self) -> dict:
        return json.loads((self.home / "idle_compact_pending.json").read_text(encoding="utf-8"))

    def test_forget_keeps_newer_deadline(self):
        mod = self._mod()
        now = time.time()
        self._write_pending(mod, deadline=now + 900, stamp=now + 300)
        mod._forget(SID, stamp=now)  # протухший выстрел
        self.assertIn(SID, self._read_pending())

    def test_forget_removes_own_deadline(self):
        mod = self._mod()
        now = time.time()
        self._write_pending(mod, deadline=now + 900, stamp=now)
        mod._forget(SID, stamp=now + 1)
        self.assertNotIn(SID, self._read_pending())

    def test_stale_fire_leaves_deadline_and_timer(self):
        mod = self._mod()
        now = time.time()
        self._write_pending(mod, deadline=now + 900, stamp=now + 300)
        mod._fire(SID, now, "deepseek-v4.1-flash")  # старый штамп
        self.assertIn(SID, self._read_pending())

    def test_timers_shared_after_reload(self):
        first = load_init("ic_sched_reload_a")
        second = load_init("ic_sched_reload_b")
        # Реестр живёт в sys.modules, поэтому второй экземпляр видит те же таймеры
        # и может их погасить: иначе старые стреляли бы по своим срокам.
        self.assertIs(first._timers, second._timers)

    def test_reset_scheduler_cancels_timers(self):
        mod = self._mod()
        holder = {}

        def fake_timer(*a, **kw):
            t = types.SimpleNamespace(cancelled=False)
            t.cancel = lambda: holder.__setitem__("cancelled", True)
            return t

        orig = mod.threading.Timer
        mod.threading.Timer = fake_timer
        self.addCleanup(setattr, mod.threading, "Timer", orig)
        mod._timers[SID] = fake_timer()
        mod._reset_scheduler()
        self.assertTrue(holder.get("cancelled"))
        self.assertNotIn(SID, mod._timers)

    def test_watchdog_grace_comes_from_record_not_recompute(self):
        # Дедлайн просрочен на 3 часа при намеренной задержке 27 минут.
        # Проверка просрочки обязана считать от этой задержки, иначе она
        # пересчитывает политику заново и попутно пишет ложное предупреждение
        # «поднимите idle_ttl_secs» (реальный случай 18:30:27).
        mod = self._mod()
        now = time.time()
        stamp = now - 3 * 3600 - 1620
        self._write_pending(mod, deadline=stamp + 1620, stamp=stamp)
        with self.assertLogs("ic_sched_" + str(id(self)), level="INFO") as logs:
            mod._sweep_due()
        self.assertFalse(
            any("idle_ttl_secs" in line for line in logs.output),
            logs.output,
        )
        self.assertNotIn(SID, self._read_pending())

    def test_warm_body_requires_capture(self):
        mod = self._mod()
        mod._capture_for = lambda sid: {}  # type: ignore[attr-defined]
        self.assertEqual(mod._warm_body(SID)[0], None)
        mod._capture_for = lambda sid: {"body": {"model": "x"}}  # type: ignore[attr-defined]
        body, cfg = mod._warm_body(SID)
        self.assertEqual(body, {"model": "x"})
        self.assertEqual(cfg.get("body"), {"model": "x"})


if __name__ == "__main__":
    unittest.main()
