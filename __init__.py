"""idle-compact — фоновое сжатие простаивающих сессий ДО истечения prompt-cache.

Логика:
- после каждого хода (хук on_session_end) ставим/сбрасываем таймер сессии:
  delay = min(TTL модели, TTL выселения) − 30 с (таблица TTL_BY_MODEL_SUBSTR);
- таймер сработал: сессия всё ещё тиха, источник не машинный, размер > гейта —
  сжимаем ядром (штатный путь) с warm-суммированием по кешу;
- гейт = цель x 2, цель = threshold_tokens x target_ratio
  (живой порог компрессора; без него — из config.yaml).
"""

from __future__ import annotations

import contextlib
import logging
import os
import sqlite3
import sys
import threading
import time
from pathlib import Path

logger = logging.getLogger(__name__)

try:  # POSIX: flock для файла состояния между процессами
    import fcntl
except ImportError:
    fcntl = None
try:  # Windows: msvcrt вместо fcntl
    import msvcrt
except ImportError:
    msvcrt = None


def _lock_fh(fh) -> None:
    """Эксклюзивная блокировка файла: fcntl на POSIX, msvcrt на Windows."""
    if fcntl is not None:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
    elif msvcrt is not None:
        fh.seek(0)
        msvcrt.locking(fh.fileno(), msvcrt.LK_LOCK, 1)
    # иначе нечем лочить — работаем без лока (однопроцессный режим)


def _unlock_fh(fh) -> None:
    if fcntl is not None:
        with contextlib.suppress(Exception):
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
    elif msvcrt is not None:
        with contextlib.suppress(Exception):
            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)

# ---------------------------------------------------------------------------
# Конфиг
# ---------------------------------------------------------------------------

DRY_RUN = False           # боевое: все human-сессии
WRITE_ENABLED = True      # боевое сжатие включено
# Пустой = все human-сессии; непустой = только перечисленные (тесты/откат)
ALLOWLIST: set[str] = set()

# Единственный источник правды о TTL — model_ttl.py (его же читает savings.py),
# числа политики — policy.py. Здесь литералов времени нет.
from .model_ttl import DEFAULT_TTL_SECONDS, TTL_BY_MODEL_SUBSTR, ttl_for_model
from . import policy

# Модели, для которых уже жаловались на обрезку таймера выселением (один раз за процесс).
_warned_evict_cap: set[str] = set()


def _test_settings(session_id: str | None = None) -> dict:
    """Тестовый режим без правки кода: <HERMES_HOME>/idle_compact_test.json.

    {"seconds": 300, "gate": 20000} — таймер и гейт для быстрой проверки.
    Поле "session" ограничивает режим одной сессией (префикс ID):
    {"seconds": 10, "gate": 150000, "session": "local-c11b24"} — остальные
    сессии работают штатно. Файла нет — обычный режим.
    """
    try:
        import json

        path = _home() / "idle_compact_test.json"
        if not path.exists():
            return {}
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return {}
        want = str(data.get("session") or "").strip()
        if want:
            have = str(session_id or "")
            if not have or not have.startswith(want):
                return {}
        return data
    except Exception:
        logger.debug("idle-compact: test settings read failed", exc_info=True)
        return {}
GATE_K = 2.0          # сжимаем только если контекст >= 2x цели сжатия
RESULT_FACTOR = 3.0   # пол гейта: вход должен быть не меньше 3x ожидаемого результата
THRESHOLD_TOKENS = 500_000   # запасной порог, если конфиг нечитаем
TARGET_RATIO = 0.2           # сверено: tokens_after ~0.2 x threshold
# Машинные источники сессий: сжимать их в фоне не надо. Всё остальное считаем
# человеческим — включая платформы, которых ещё нет (перевёрнутая логика:
# раньше белый список отставал от ядра и молча пропускал gui,
# discord, slack и др.). Состав сверен с ядром: hermes_state_local_migration
# (NOT_CLIENT_LABELS), gateway/session_policy (SURFACES), gateway/config
# (Platform). Кортеж фиксированного порядка — из него же строится SQL.
MACHINE_SOURCES = (
    "subagent", "oneshot", "tool", "cron", "kanban", "batch", "curator",
    "a2a", "api_server", "webhook", "msgraph_webhook", "bot_room",
    "webui", "import", "recovered", "unknown",
)


def _is_machine_source(source: object) -> bool:
    """Машинная ли сессия: такие не ставим на таймер и не сжимаем в фоне."""
    return str(source or "") in MACHINE_SOURCES


def _human_filter_sql() -> tuple[str, tuple]:
    """SQL-фильтр «только человеческие»: параметризованный NOT IN из MACHINE_SOURCES."""
    if not MACHINE_SOURCES:
        raise ValueError("MACHINE_SOURCES пуст")
    placeholders = ",".join(["?"] * len(MACHINE_SOURCES))
    return (
        f"AND COALESCE(source,'') NOT IN ({placeholders}) ",
        tuple(MACHINE_SOURCES),
    )

_HERMES_HOME_FALLBACK = Path.home() / ".hermes"


def _home() -> Path:
    """Дом Hermes той же лесенкой, что ядро: override → HERMES_HOME → платформа
    (Windows: %LOCALAPPDATA%\\hermes, иначе ~/.hermes)."""
    try:
        from hermes_constants import get_hermes_home
        h = get_hermes_home()
        if h:
            return Path(h)
    except Exception:
        pass
    env = os.environ.get("HERMES_HOME", "").strip()
    if env:
        return Path(os.path.expandvars(os.path.expanduser(env)))
    if sys.platform == "win32":
        local = os.environ.get("LOCALAPPDATA", "").strip()
        base = Path(local) if local else Path.home() / "AppData" / "Local"
        return base / "hermes"
    return _HERMES_HOME_FALLBACK


def _yaml_module():
    """YAML-модуль: сначала ядровый hermes_yaml, потом PyYAML.

    PyYAML не объявлен в зависимостях ядра и держится на чужой транзитивной
    зависимости, а на Python 3.14 у него вообще нет колеса. hermes_yaml
    (ядровый фасад над ruamel) есть всегда, раз стоит Hermes. Идея — PR #2
    от apoapostolov, спасибо.
    """
    for _name in ("hermes_yaml", "yaml"):
        try:
            mod = __import__(_name)
            if hasattr(mod, "safe_load"):
                return mod
        except Exception:
            continue
    raise ImportError("no YAML module with safe_load")


def _read_yaml_file(path):
    """Прочитать YAML-файл в dict. Никогда не бросает: ошибка → None.

    None означает «не прочитали» (нет файла, нет YAML-модуля, битый файл) —
    это отличается от {} («прочитали, пусто») и позволяет вызывающему
    честно сказать «конфиг нечитаем», а не считать дефолты молча.
    """
    try:
        yaml = _yaml_module()
        with open(str(path), "r", encoding="utf-8") as fh:
            data = yaml.safe_load(fh) or {}
        return data if isinstance(data, dict) else {}
    except Exception:
        logger.debug("idle-compact: yaml read failed for %s", path, exc_info=True)
        return None


def _read_config():
    """Весь config.yaml как dict. Никогда не бросает: ошибка → None."""
    return _read_yaml_file(_home() / "config.yaml")


def _state_db() -> str:
    return str(_home() / "state.db")

GATE_TOKENS = int(THRESHOLD_TOKENS * TARGET_RATIO * GATE_K)  # = 150000


_warned_no_config = False


def _live_threshold(window_tokens: int | None = None, cfg: dict | None = None) -> int | None:
    """Порог сжатия ядра в токенах. Нет данных — None.

    Тот же источник, что у цели (доля × фактическое окно / абсолютные
    токены / дефолт ядра), но без умножения на target_ratio: нужен шкале
    чипа как правая граница.
    """
    try:
        if cfg is None:
            cfg = _read_config()
        if cfg is None:
            raise ValueError("config.yaml unreadable")
        comp = cfg.get("compression") or {}
        thr = comp.get("threshold_tokens")
        if thr is None and comp.get("threshold") is not None:
            frac = float(comp.get("threshold"))
            if frac <= 1:
                if not window_tokens or window_tokens <= 0:
                    raise ValueError("threshold is a fraction, but model window is unknown")
                thr = int(frac * int(window_tokens))
            else:
                thr = int(frac)
        if thr is None and window_tokens and window_tokens > 0:
            # Дефолт ядра: 0.50 окна, пол 0.75 для окон <512К.
            frac = 0.75 if int(window_tokens) < 512 * 1024 else 0.50
            thr = int(frac * int(window_tokens))
        if thr is None:
            raise ValueError("no compression.threshold_tokens/threshold in config")
        return int(thr)
    except Exception:
        return None


def _live_target(window_tokens: int | None = None, cfg: dict | None = None) -> int | None:
    """Живая цель из config.yaml. Нет конфига — None (скип, не вшитое).

    Понимает оба вида порога: ``threshold_tokens`` (абсолютные токены) и
    ``threshold`` (доля окна 0..1). Долю умножаем только на ФАКТИЧЕСКОЕ окно
    модели (``window_tokens`` из живого компрессора); выдумывать окно нельзя —
    иначе для модели с окном 200К цель завышается впятеро.

    Без секции в конфиге — дефолты ядра (порог 0.50, для окон <512К пол 0.75),
    чтобы на чистой установке плагин работал, а не молчал.
    """
    global _warned_no_config
    try:
        if cfg is None:
            cfg = _read_config()
        if cfg is None:
            raise ValueError("config.yaml unreadable")
        thr = _live_threshold(window_tokens, cfg)
        if thr is None:
            raise ValueError("no compression.threshold_tokens/threshold in config")
        comp = cfg.get("compression") or {}
        ratio = comp.get("target_ratio")
        if ratio is None:
            ratio = TARGET_RATIO
        return int(int(thr) * float(ratio))
    except Exception as exc:
        if not _warned_no_config:
            _warned_no_config = True
            logger.warning(
                "idle-compact: гейт не посчитать (%s) — нет ни окна модели, ни порога в конфиге", exc
            )
        return None


def _plugin_cfg(cfg: dict | None = None) -> dict:
    """Секция plugins.idle_compact из config.yaml (или пустой словарь)."""
    try:
        if cfg is None:
            cfg = _read_config()
        return ((cfg.get("plugins") or {}).get("idle_compact") or {}) if isinstance(cfg, dict) else {}
    except Exception:
        return {}


def _hub_auto_ratio(cfg: dict | None = None) -> float:
    """Гейт из хаба настроек (`plugins.entries.*.settings`). Доля порога ядра."""
    try:
        if cfg is None:
            cfg = _read_config()
        cfg = cfg or {}
        entries = (cfg.get("plugins") or {}).get("entries") or {}
        if not isinstance(entries, dict):
            return 0.0
        ordered = []
        if isinstance(entries.get("idle-compact"), dict):
            ordered.append(entries["idle-compact"])
        ordered.extend(v for k, v in entries.items()
                       if k != "idle-compact" and isinstance(v, dict))
        for entry in ordered:
            settings = entry.get("settings")
            if not isinstance(settings, dict):
                continue
            val = settings.get("idle_gate_ratio")
            if val is not None and float(val) > 0:
                return float(val)
    except Exception:
        pass
    return 0.0


DEFAULT_GATE_RATIO = 0.5  # дефолт: половина порога сжатия ядра


def _gate_ratio(session_id: str | None = None, cfg: dict | None = None) -> tuple[float, str]:
    """Доля гейта автосжатия в простое + её база.

    Порядок: хаб настроек (``idle_gate_ratio`` — доля ПОРОГА ядра) →
    ``<HERMES_HOME>/idle_compact_test.json`` (поле ``idle_gate_ratio``) →
    ``plugins.idle_compact.idle_gate_ratio`` в config.yaml → дефолт 0.5
    от ПОРОГА ядра. Возвращает (доля, база), база всегда "threshold".
    """
    if cfg is None:
        cfg = _read_config()
    hub = _hub_auto_ratio(cfg)
    if hub > 0:
        return hub, "threshold"
    test = _test_settings(session_id)
    for src in (test.get("idle_gate_ratio"), _plugin_cfg(cfg).get("idle_gate_ratio")):
        try:
            if src is not None and float(src) > 0:
                return float(src), "threshold"
        except Exception:
            continue
    return DEFAULT_GATE_RATIO, "threshold"


def _live_gate(comp=None, session_id: str | None = None, cfg: dict | None = None,
               model: str | None = None) -> int | None:
    test = _test_settings(session_id)
    if test.get("gate"):
        try:
            return int(test["gate"])
        except Exception:
            pass
    if cfg is None:
        cfg = _read_config()
    window = int(getattr(comp, "context_length", 0) or 0)
    ratio, _base = _gate_ratio(session_id, cfg)
    # Доля порога сжатия ядра: следует за настройкой пользователя,
    # как половинный гейт простоя в самом ядре.
    thr = _live_threshold(window or None, cfg)
    if not thr:
        # Хук без движка: окна от компрессора нет, а порог — доля окна.
        # Берём замеренное ранее окно модели (idle_compact_windows.json),
        # иначе доля не считается вовсе и гейт молча пропадает.
        win = int(_cached_window(model or getattr(comp, "model", "") or "") or 0)
        thr = _live_threshold(win or None, cfg)
    if thr:
        gate = int(ratio * thr)
        if comp is not None:
            expected = _expected_result_tokens(comp)
            if expected > 0:
                gate = max(gate, int(RESULT_FACTOR * expected))
        return gate
    target = _live_target(cfg=cfg)
    return int(target * GATE_K) if target else None


def _ttl_for_model(model: str) -> int:
    """TTL модели из общего модуля model_ttl.py."""
    return policy.ttl_for(model)


def _evict_ttl(cfg: dict | None = None) -> float:
    """TTL выселения агента из кеша gateway: config agent.agent_cache.idle_ttl_secs.

    Дефолт — ``policy.AGENT_CACHE_IDLE_TTL_DEFAULT_S`` (значение ядра).
    Плагин агента только подглядывает, поэтому таймер обязан срабатывать
    раньше выселения — иначе «agent evicted/absent» и скип.
    """
    try:
        if cfg is None:
            cfg = _read_config()
        sec = ((cfg.get("agent") or {}).get("agent_cache") or {}) if isinstance(cfg, dict) else {}
        val = float(sec.get("idle_ttl_secs") or 0)
        if val > 0:
            return val
    except Exception:
        pass
    return policy.AGENT_CACHE_IDLE_TTL_DEFAULT_S


def _core_window_remaining(agent) -> float | None:
    """Сколько секунд осталось до конца окна prompt-cache по часам ядра.

    Именно это окно ядро проверяет перед своей чисткой tool-выхлопа, и именно
    оно ломает префикс. Берём только окно, которому можно верить: ``proven``
    или ``declared``. Приватный API ядра — любая поломка не ошибка плагина,
    а отсутствие границы: тогда работает старая формула (модель и выселение).
    """
    try:
        from agent.prompt_cache_clock import DECLARED, PROVEN, cache_window

        w = cache_window(agent)
        if w is None:
            return None
        if getattr(w, "confidence", None) not in (PROVEN, DECLARED):
            return None
        end = getattr(w, "estimated_until", None)
        if end is None:
            return None
        left = float(end) - time.time()
        if left > 0:
            return left
        # Запись устарела: её срок кончился раньше (в 17:30 в ней стояло
        # «кеш тёплый до 16:29»). Но срок, после которого ядро ломает кеш,
        # записан в той же записи и от времени не зависит — берём его.
        # Подставлять вместо него жизнь кеша модели и выселение нельзя:
        # таймер 59:30 приходится уже после поломки кеша.
        from agent.prompt_caching import TTL_SECONDS

        interval = TTL_SECONDS.get(str(getattr(w, "tier", "") or ""))
        if not interval:
            return None
        logger.info(
            "idle-compact: запись часов устарела (кеш был тёплый до %s) — "
            "беру срок ядра %s (%dс)",
            time.strftime("%H:%M:%S", time.localtime(float(end))),
            getattr(w, "tier", ""), int(interval),
        )
        return float(interval)
    except Exception:
        return None


# {session_id: (когда прочитали, сколько секунд осталось до конца окна ядра)}
_window_left: dict[str, tuple[float, float | None]] = {}


def _note_window_left(session_id: str, seconds: float | None) -> None:
    """Запомнить остаток окна кеша, прочитанный на текущем ходу."""
    _window_left[session_id] = (time.time(), seconds)


def _window_left_for(session_id: str) -> float | None:
    """Остаток окна кеша с этого хода; старше минуты — не верим."""
    rec = _window_left.get(session_id)
    if not rec:
        return None
    ts, seconds = rec
    if time.time() - ts > 60:
        _window_left.pop(session_id, None)
        return None
    return seconds


def _cache_warm_now(agent) -> bool:
    """Кеш гарантированно жив — только тогда тёплый проход имеет смысл.

    Холодное сжатие — работа ядра (его cache-edge compact), а не наша: без
    скидки в 15 раз плагин не нужен. Неизвестное окно считаем холодным.
    """
    try:
        from agent.prompt_cache_clock import cache_certainly_warm, cache_window

        w = cache_window(agent)
        return w is not None and bool(cache_certainly_warm(w))
    except Exception:
        return False


def _delay_for_model(model: str, session_id: str | None = None, cfg: dict | None = None,
                     window_s: float | None = None) -> float:
    test = _test_settings(session_id)
    if test.get("seconds"):
        try:
            return float(test["seconds"])
        except Exception:
            pass
    # Задержка = самый ранний из трёх сроков минус свой запас: сжатие идёт пока
    # живы И провайдерский кеш, И окно ядра, И агент в памяти gateway.
    model_ttl = _ttl_for_model(model)
    if cfg is None:
        cfg = _read_config()
    evict = _evict_ttl(cfg)
    if model not in _warned_evict_cap:
        _warned_evict_cap.add(model)
        delay = policy.schedule_delay_for(model, evict, window_s)
        # Таймер режет самый ранний из трёх сроков — и совет «поднимите TTL»
        # верен только тогда, когда режет именно выселение агента.
        by_window = window_s is not None and (
            window_s - policy.CORE_COMMIT_MARGIN_S
            <= min(model_ttl - policy.SCHEDULE_MARGIN_S, evict - policy.SCHEDULE_MARGIN_S)
        )
        if by_window:
            logger.info(
                "idle-compact: %s: таймер %dс ограничен окном кеша ядра (%dс минус запас); "
                "кеш модели %dс, выселение %dс",
                model, int(delay), int(window_s), model_ttl, int(evict),
            )
        elif model_ttl <= evict:
            logger.info(
                "idle-compact: %s: таймер %dс ограничен жизнью кеша модели (%dс); выселение %dс",
                model, int(delay), model_ttl, int(evict),
            )
        else:
            logger.warning(
                "idle-compact: %s: таймер %dс ограничен выселением агента (%dс), кеш модели %dс — "
                "поднимите agent.agent_cache.idle_ttl_secs, если нужен полный срок",
                model, int(delay), int(evict), model_ttl,
            )
    return policy.schedule_delay_for(model, evict, window_s)


def _rough_tokens(session_id: str) -> int:
    """Грубая оценка размера активного транскрипта (chars/4). Только чтение."""
    con = sqlite3.connect(f"file:{_state_db()}?mode=ro", uri=True)
    try:
        cur = con.execute(
            "SELECT COALESCE(SUM(LENGTH(content)), 0) FROM messages "
            "WHERE session_id = ? AND active = 1",
            (session_id,),
        )
        chars = cur.fetchone()[0] or 0
    finally:
        con.close()
    return int(chars // 4)


def _session_row(session_id: str) -> dict | None:
    con = sqlite3.connect(f"file:{_state_db()}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    try:
        cur = con.execute(
            "SELECT id, source, model, session_key, message_count, api_call_count, "
            "archived, ended_at, last_activity_at "
            "FROM sessions WHERE id = ?",
            (session_id,),
        )
        row = cur.fetchone()
        return dict(row) if row else None
    finally:
        con.close()


def scan_candidates() -> list[dict]:
    """Кандидаты прямо сейчас (для ручного dry-run): большие human-сессии."""
    con = sqlite3.connect(f"file:{_state_db()}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    try:
        _flt, _params = _human_filter_sql()
        cur = con.execute(
            "SELECT id, source, model, message_count, last_activity_at "
            "FROM sessions WHERE archived = 0 AND ended_at IS NULL "
            + _flt +
            "ORDER BY last_activity_at DESC LIMIT 50",
            _params,
        )
        rows = [dict(r) for r in cur.fetchall()]
    finally:
        con.close()
    out = []
    for r in rows:
        try:
            size = _rough_tokens(r["id"])
        except Exception:
            continue
        idle_min = (time.time() - (r["last_activity_at"] or 0)) / 60
        if size > GATE_TOKENS:
            out.append({**r, "rough_tokens": size, "idle_min": round(idle_min, 1)})
    return out


# ---------------------------------------------------------------------------
# Планировщик таймеров
# ---------------------------------------------------------------------------

_SCHED_KEY = "_idle_compact_scheduler"


class _Scheduler:
    """Состояние планировщика на процесс, а не на модуль.

    Хранится в `sys.modules`, поэтому переживает повторную загрузку плагина:
    иначе `_timers` создавался заново, а таймеры прошлого экземпляра жили дальше
    и стреляли по своим срокам (реальный случай: выстрел на 147 с раньше
    дедлайна, две загрузки за 27 с).
    """

    __slots__ = ("timers", "lock", "watchdog", "gen")

    def __init__(self) -> None:
        self.timers: dict[str, threading.Timer] = {}
        self.lock = threading.RLock()
        self.watchdog: threading.Thread | None = None
        self.gen = 0


def _sched() -> "_Scheduler":
    reg = sys.modules.get(_SCHED_KEY)
    if reg is None:
        reg = _Scheduler()
        sys.modules[_SCHED_KEY] = reg
    return reg  # type: ignore[return-value]


_scheduler = _sched()
_timers: dict[str, threading.Timer] = _scheduler.timers
_timers_lock = _scheduler.lock


def _reset_scheduler() -> None:
    """Погасить таймеры прошлого экземпляра модуля и поднять поколение.

    При повторной загрузке плагина таймеры старого экземпляра остаются жить и
    стреляют по своим срокам (реальный случай: выстрел на 147 с раньше текущего
    дедлайна после двух загрузок за 27 с). Сторож прошлого экземпляра увидит
    новое поколение и выйдет сам.
    """
    reg = _sched()
    with reg.lock:
        for sid, t in list(reg.timers.items()):
            try:
                t.cancel()
            except Exception:
                pass
        reg.timers.clear()
    reg.gen += 1
    logger.info("idle-compact: планировщик сброшен, экземпляр %d", reg.gen)

# ---------------------------------------------------------------------------
# Guard от двойного сжатия: ядро сжало — мы пропускаем
# ---------------------------------------------------------------------------

# Сколько секунд помним ядерное сжатие сессии — см. policy.py.
_CORE_COMPACTION_TTL_S = policy.CORE_COMPACTION_TTL_S

# {session_id: (когда ядро сжало, размер после)} — только в памяти:
# таймеры тоже не переживают рестарт, хранить на диске нечего.
_core_compactions: dict[str, tuple[float, int | None, str | None]] = {}
_core_compactions_lock = threading.Lock()


def _on_post_compaction(session_id=None, old_session_id=None, after_tokens=None,
                        reason=None, **kw) -> None:
    """Ядро сжало сессию: запоминаем, чтобы таймер её пропустил.

    Публичный хук ``post_compaction`` (см. VALID_HOOKS): reason несёт триггер
    (``cache_expiry`` — ядерное сжатие в простое), after_tokens — свежий размер.
    Пишем оба id: ядро иногда продолжает беседу в дочерней сессии.
    """
    try:
        now = time.time()
        after = int(after_tokens) if after_tokens is not None else None
    except Exception:
        return
    ids = [i for i in (session_id, old_session_id) if i]
    if not ids:
        return
    with _core_compactions_lock:
        for sid in ids:
            _core_compactions[str(sid)] = (now, after, str(reason or ""))
        # Чистка старья заодно: словарь не растёт без bound.
        cutoff = now - _CORE_COMPACTION_TTL_S
        for sid in [s for s, rec in _core_compactions.items() if rec[0] < cutoff]:
            del _core_compactions[sid]
    logger.info(
        "idle-compact: ядро сжало %s (reason=%s, after=%s) — %s",
        session_id, reason, after,
        "guard не держим: чистка выхлопа" if str(reason or "") in _NO_GUARD_REASONS
        else "guard взведён",
    )
    for sid in ids:
        try:
            _remember_last(str(sid), after)
            _TAIL_CACHE.pop(str(sid), None)
        except Exception:
            pass


def _core_record(session_id: str) -> tuple[float, int | None, str | None] | None:
    """Запись о ядерном сжатии сессии или None (протухшие стираем)."""
    with _core_compactions_lock:
        rec = _core_compactions.get(session_id)
        if rec is not None and time.time() - rec[0] > _CORE_COMPACTION_TTL_S:
            _core_compactions.pop(session_id, None)
            return None
        return rec


#: Причины, после которых guard не держим: ядро только вычистило выхлоп
#: инструментов, история почти та же, и новый кеш пишется первым же запросом.
#: От двойного сжатия плагина уже берегут порог и проверка тёплого кеша.
_NO_GUARD_REASONS = frozenset({"proactive_prune"})


def _core_guard_active(rec: tuple[float, int | None, str | None] | None) -> bool:
    """Держим ли guard по записи ядра: после чистки выхлопа — нет."""
    if rec is None:
        return False
    reason = rec[2] if len(rec) > 2 else ""
    return reason not in _NO_GUARD_REASONS


def _apply_core_size(session_id: str, size: int, seen_ts: float | None = None) -> int:
    """Свежий размер из записи ядра вместо протухшей оценки.

    ``last_prompt_tokens`` обновляется только на запросах, а ядерное сжатие
    запроса не делает — без этого таймер видел бы старый большой размер.

    Подменять можно только запись, которая СТАРШЕ сжатия: она описывает
    состояние до него. Если размер записан позже (``seen_ts`` > время записи
    ядра), он уже учитывает сжатие и рост после него — иначе чип на четыре
    часа прибивал бы «Used» к остатку после сжатия.
    """
    rec = _core_record(session_id)
    if rec is not None and rec[1] is not None:
        if seen_ts is None or float(seen_ts) <= float(rec[0]):
            return min(size, rec[1])
    return size


# Последняя чистка по сессии на диске: {session_id: {after, ts}}.
# `last_compression_rough_tokens` живёт в объекте компрессора и теряется при
# эвикции агента — без записи порог в чипе/панели не посчитать после простоя.
_LAST_FILE = "idle_compact_last.json"
_LAST_TTL_S = policy.LAST_RECORD_TTL_S

# {session_id: когда}: последнее сжатие не состоялось из-за чужого воркера
# или аборта. Только в памяти — чип должен уметь сказать «locked».
_lock_seen: dict[str, float] = {}
_LOCK_SEEN_TTL_S = policy.LOCK_SEEN_TTL_S


def _last_path() -> Path:
    return _home() / _LAST_FILE


def _remember_last(session_id: str, after: int | None) -> None:
    """Запомнить размер после последней чистки — переживает эвикцию агента."""
    try:
        import json

        after = int(after) if after is not None else 0
        if after <= 0:
            return
        path = _last_path()
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            data = data if isinstance(data, dict) else {}
        except Exception:
            data = {}
        data[str(session_id)] = {"after": after, "ts": time.time()}
        cutoff = time.time() - _LAST_TTL_S
        data = {k: v for k, v in data.items()
                if float((v or {}).get("ts") or 0) >= cutoff}
        path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    except Exception:
        logger.debug("idle-compact: last record write failed", exc_info=True)


def _known_last(session_id: str) -> int | None:
    """Размер после последней чистки из записи на диске (None — не знаем)."""
    try:
        import json

        rec = (json.loads(_last_path().read_text(encoding="utf-8")) or {}).get(str(session_id)) or {}
        val = int(rec.get("after") or 0)
        return val if val > 0 else None
    except Exception:
        return None


def _compaction_state(session_id, comp=None, agent=None, size=None, floor=None) -> dict:
    """Почему фон сейчас (не) сожмёт — состояние для чипа и панели.

    Приоритет: guard ядра → нет живого агента → cooldown → чужой воркер →
    холодный кеш → ниже порога → go. «Ready» выставляется только на go,
    иначе чип обещает сжатие, которого не будет.
    """
    rec = _core_record(session_id)
    if rec is not None and _core_guard_active(rec):
        left = max(0, int(rec[0] + _CORE_COMPACTION_TTL_S - time.time()))
        return {"state": "core-owns",
                "reason": f"core compacted it, guard {_fmt_dur(left)}"}
    if comp is None:
        return {"state": "no-agent",
                "reason": "no live agent (evicted or another process)"}
    cd = getattr(comp, "get_active_compression_failure_cooldown", None)
    try:
        if callable(cd) and cd():
            return {"state": "cooldown",
                    "reason": "cooldown after a failed attempt"}
    except Exception:
        pass
    locked = _lock_seen.get(session_id)
    if locked and time.time() - locked < _LOCK_SEEN_TTL_S:
        return {"state": "locked",
                "reason": "another worker holds the compression lock"}
    if agent is not None and not _cache_warm_now(agent):
        return {"state": "cold-cache",
                "reason": "prompt cache is cold — the core does it"}
    if size is not None and floor and size < floor:
        return {"state": "below-floor",
                "reason": f"need {_fmt_k(int(floor) - int(size))} more"}
    return {"state": "go", "reason": "will compact while idle"}

# Ожидающие таймеры переживают reload плагина: {session_id: {deadline, stamp, model}}
_PENDING_FILE = "idle_compact_pending.json"


def _pending_path() -> Path:
    return _home() / _PENDING_FILE


@contextlib.contextmanager
def _pending_guard():
    """Эксклюзивный доступ к файлу состояния между процессами.

    Без этого 89 загрузок плагина в сутки перетирали чужие записи: каждый
    процесс писал «только то, что восстановил он», и таймеры терялись.
    """
    path = _pending_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = path.with_suffix(".lock")
    fh = None
    try:
        fh = open(lock_path, "a+b")
        if msvcrt is not None and fcntl is None and fh.tell() == 0:
            fh.write(b"\x00")  # msvcrt лочит байт-диапазон: файл не должен быть пустым
            fh.flush()

        _lock_fh(fh)
    except Exception:
        logger.debug("idle-compact: pending lock unavailable", exc_info=True)
    try:
        yield
    finally:
        if fh is not None:
            try:
                _unlock_fh(fh)

            except Exception:
                pass
            try:
                fh.close()
            except Exception:
                pass


def _load_pending() -> dict[str, dict]:
    try:
        import json
        data = json.loads(_pending_path().read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except FileNotFoundError:
        return {}
    except Exception:
        logger.exception("idle-compact: pending state read failed")
        return {}


def _save_pending(state: dict[str, dict]) -> None:
    try:
        import json
        path = _pending_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        tmp.replace(path)
    except Exception:
        logger.exception("idle-compact: pending state write failed")


def _windows_path():
    return _home() / "idle_compact_windows.json"


def _note_window(model: str, window: int) -> None:
    """Запомнить фактическое окно модели (видели у живого компрессора).

    Окна не меняются со временем — перезаписываем без TTL. Нужно панели:
    порог в токенах = доля × окно, а живого компрессора под рукой может не быть.
    """
    try:
        window = int(window or 0)
        model = str(model or "").strip()
        if window <= 0 or not model:
            return
        import json

        path = _windows_path()
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            data = data if isinstance(data, dict) else {}
        except Exception:
            data = {}
        if data.get(model) == window:
            return
        data[model] = window
        path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    except Exception:
        logger.debug("idle-compact: window cache write failed", exc_info=True)


def _cached_window(model: str) -> int:
    """Окно модели из кеша. Не видели — 0. Только чтение."""
    try:
        import json

        data = json.loads(_windows_path().read_text(encoding="utf-8"))
        return int((data or {}).get(str(model or "")) or 0)
    except Exception:
        return 0


def _usage_path():
    return _home() / "idle_compact_usage.json"


# Последний замер по сессии в этом процессе: троттлинг записи файла.
_usage_last_write: dict[str, tuple[float, int]] = {}


def _note_usage(session_id: str, tokens: int) -> None:
    """Запомнить реальный размер промпта сессии (usage API, не оценка).

    Оценка по символам занижает в 2–3 раза и врёт даже сторону порога
    (129K против реальных 366K) — панели/чипу отдаём только замер.
    Записи старше 7 суток подчищаем тут же.

    Вызывается на каждый ответ модели (десятки за ход с инструментами),
    файл делят два процесса (gateway + serve) — поэтому троттлинг
    (не чаще ~10 с и при изменении от 1%) и атомарная запись.
    """
    try:
        tokens = int(tokens or 0)
        session_id = str(session_id or "")
        if tokens <= 0 or not session_id:
            return
        import json
        import time as _time

        now = _time.time()
        prev = _usage_last_write.get(session_id)
        if prev is not None:
            pts, ptok = prev
            if now - pts < 10.0 and abs(tokens - ptok) <= max(1, ptok // 100):
                return
        path = _usage_path()
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            data = data if isinstance(data, dict) else {}
        except Exception:
            data = {}
        data = {k: v for k, v in data.items()
                if now - float((v or {}).get("ts") or 0) < 7 * 86400}
        if (data.get(session_id) or {}).get("tokens") == tokens:
            _usage_last_write[session_id] = (now, tokens)
            return
        data[session_id] = {"tokens": tokens, "ts": now}
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, path)
        _usage_last_write[session_id] = (now, tokens)
    except Exception:
        logger.debug("idle-compact: usage cache write failed", exc_info=True)


def _cached_usage_entry(session_id: str) -> tuple[int, float]:
    """Размер сессии из кеша и когда он записан: ``(tokens, ts)``.

    Время нужно, чтобы отличить запись до ядерного сжатия от свежей.
    Не видели — ``(0, 0.0)``. Только чтение.
    """
    import json

    for _ in range(2):  # второй шанс при чтении в момент чужой записи
        try:
            data = json.loads(_usage_path().read_text(encoding="utf-8"))
            rec = (data or {}).get(str(session_id or "")) or {}
            return int(rec.get("tokens") or 0), float(rec.get("ts") or 0)
        except Exception:
            continue
    return 0, 0.0


def _cached_usage(session_id: str) -> int:
    """Реальный размер сессии из кеша. Не видели — 0. Только чтение."""
    return _cached_usage_entry(session_id)[0]


def _pid_alive(pid: int) -> bool:
    """Жив ли процесс-владелец дедлайна (POSIX и Windows)."""
    if pid <= 0:
        return False
    try:
        import os as _os
        if _os.name == "nt":
            import ctypes
            h = ctypes.windll.kernel32.OpenProcess(0x1000, False, pid)
            if not h:
                return False
            ctypes.windll.kernel32.CloseHandle(h)
            return True
        _os.kill(pid, 0)
        return True
    except Exception:
        return False


def _remember(session_id: str, deadline: float, stamp: float, model: str) -> None:
    """Запомнить дедлайн вместе с pid процесса-владельца.

    Пендинг общий для gateway и desktop. Без владельца чужой процесс забирал
    дедлайн, не находил агента, удалял запись и скипал — ожидание терялось
    навсегда (реальный случай 09:48).
    """
    with _pending_guard():
        state = _load_pending()
        state[session_id] = {"deadline": deadline, "stamp": stamp, "model": model,
                             "pid": os.getpid()}
        _save_pending(state)


def _forget(session_id: str, stamp: float | None = None) -> None:
    """Снять дедлайн из файла состояния.

    ``stamp`` — штамп выстрела, который просит снять. Запись новее штампа
    принадлежит более свежему взводу (другой ход, другой экземпляр модуля),
    её удалять нельзя: иначе протухший выстрел стирает актуальное ожидание.
    """
    with _pending_guard():
        state = _load_pending()
        entry = state.get(session_id)
        if entry is None:
            return
        if stamp is not None:
            try:
                mine = float(entry.get("stamp") or 0)
                if mine > float(stamp) + 0.5:
                    logger.info(
                        "idle-compact: дедлайн %s новее выстрела (%.0f > %.0f) — оставляю",
                        session_id, mine, float(stamp),
                    )
                    return
            except Exception:
                pass
        state.pop(session_id, None)
        _save_pending(state)


def _resident(session_id: str):
    """(agent, compressor, route, runner) живой сессии или None. Только чтение.

    Причину отсутствия пишем в лог (один раз за сессию): без неё диагностика
    «api_size=n/a» бесполезна — непонятно, нет runner, нет ключа или нет агента.

    ``runner`` возвращаем наружу: он нужен вызывающему, чтобы после сжатия
    вернуть агента в кеш. Раньше он терялся и eviction на обычном пути падал.
    """
    try:
        from gateway.run import _gateway_runner_ref
    except Exception as exc:
        _resident_reason(session_id, f"gateway import failed: {type(exc).__name__}")
        return None
    runner = None
    try:
        runner = _gateway_runner_ref()
    except Exception as exc:
        _resident_reason(session_id, f"runner_ref failed: {type(exc).__name__}")
        return None
    if runner is None:
        desktop = _resident_desktop(session_id)
        if desktop is not None:
            return desktop
        _resident_reason(session_id, "no gateway runner and no desktop session in this process")
        return None
    row = _session_row(session_id)
    route = (row.get("session_key") or "") if row else ""
    if not route:
        _resident_reason(session_id, "session has no session_key in db")
        return None
    try:
        from gateway.run import _cached_agent_for_hygiene
    except Exception as exc:
        _resident_reason(session_id, f"cache lookup import failed: {type(exc).__name__}")
        return None
    try:
        agent = _cached_agent_for_hygiene(runner, route)
    except Exception as exc:
        _resident_reason(session_id, f"cache lookup failed: {type(exc).__name__}")
        return None
    if agent is None:
        desktop = _resident_desktop(session_id)
        if desktop is not None:
            return desktop
        _resident_reason(session_id, f"agent evicted/absent (route={route[:40]})")
        return None
    comp = getattr(agent, "context_compressor", None)
    if comp is None:
        _resident_reason(session_id, "agent has no context_compressor")
        return None
    _resident_found(session_id)
    return agent, comp, route, runner


def _resident_desktop(session_id: str):
    """Живой агент desktop-сессии: tui_gateway держит его в своём реестре.

    В процессе ``hermes serve`` нет gateway-runner, поэтому единственный
    доступ к агенту — реестр ``tui_gateway.server._sessions``. Публичного
    API для этого нет; все обращения обёрнуты в try/except, чтобы смена
    внутренней структуры ломала только фоновое сжатие, а не сам агент.
    """
    try:
        from tui_gateway import server as tui
    except Exception as exc:
        _resident_reason(session_id, f"tui_gateway import failed: {type(exc).__name__}: {exc}")
        return None
    sessions = getattr(tui, "_sessions", None)
    if not isinstance(sessions, dict):
        _resident_reason(session_id, f"tui_gateway._sessions is {type(sessions).__name__}")
        return None
    # Подробный снимок реестра: без него не видно, почему сессия не находится.
    # В debug, а не INFO: этот вызов идёт на каждый опрос статуса, а построчный
    # INFO уходит в канал ошибок десктопа. На промахе ниже всё равно пишется
    # одноразовый INFO с ключами реестра.
    try:
        _snap = []
        for _k, _s in list(sessions.items())[:8]:
            _a = _s.get("agent") if isinstance(_s, dict) else None
            _snap.append(f"{str(_k)[:12]}→{getattr(_a, 'session_id', None)}")
        logger.debug(
            "idle-compact: реестр desktop — сессий=%d, ищем=%s, состав=%s",
            len(sessions), session_id[-12:], "; ".join(_snap) or "пусто",
        )
    except Exception:
        pass
    for _key, sess in list(sessions.items()):
        if not isinstance(sess, dict):
            continue
        agent = sess.get("agent")
        if agent is None:
            continue
        if getattr(agent, "session_id", None) == session_id or sess.get("session_key") == session_id:
            comp = getattr(agent, "context_compressor", None)
            if comp is None:
                _resident_reason(
                    session_id,
                    f"desktop agent has no context_compressor (dir has "
                    f"{sum(1 for a in dir(agent) if 'compress' in a.lower())} similar attrs)",
                )
                return None
            _resident_found(session_id)
            return agent, comp, str(sess.get("session_key") or session_id), None
    _resident_reason(
        session_id,
        f"desktop registry has no match (keys: {[str(k)[:10] for k in list(sessions)[:5]]})",
    )
    return None


def _ui_session_id(session_key: str) -> str | None:
    """Runtime id tui-сессии (uuid4 hex[:8]) — то, что десктоп зовёт activeSessionId.

    Агентский ключ (`20261115_181244_8773dc`) и runtime id (`7bf26255`) —
    разные пространства (ядро явно реджектит 8-hex как session_key).
    JS-фильтр сравнивает с activeSessionId, поэтому в payload кладём оба.
    Ищем в том же реестре, что `_resident_desktop`.
    """
    try:
        from tui_gateway import server as tui
    except Exception:
        return None
    try:
        sessions = getattr(tui, "_sessions", None)
        if not isinstance(sessions, dict):
            return None
        for key, sess in list(sessions.items()):
            if not isinstance(sess, dict):
                continue
            if sess.get("session_key") == session_key or getattr(
                    sess.get("agent"), "session_id", None) == session_key:
                return str(key)
    except Exception:
        return None
    return None


_warned_resident: set[str] = set()
_last_warm_usage: dict | None = None
_history_db = None


def _once_info(session_id: str, kind: str, msg: str, *args) -> None:
    """Один INFO на пару (сессия, вид), повторы — в debug.

    Построчный INFO из хуков (post_api идёт на каждый ход) уходит в канал
    ошибок десктопа и дальше мостом в Telegram. Ключ — статичный вид,
    а не полный текст: в текст попадают волатильные данные (состав реестра),
    и ключ из полного текста не срабатывал бы повторно.
    """
    key = (session_id, kind)
    if key in _warned_resident:
        logger.debug(msg, *args)
        return
    if len(_warned_resident) > 2000:
        _warned_resident.clear()
    _warned_resident.add(key)
    logger.info(msg, *args)


def _resident_reason(session_id: str, reason: str) -> None:
    """Причина отсутствия агента.

    Один INFO на пару (сессия, причина), повторы — в debug: построчный INFO
    при опросе статуса уходит в канал ошибок десктопа и дальше мостом
    в Telegram («нет живого агента» ×2 на каждый опрос чужой сессии).
    Разные причины видны все — каждая по разу; при появлении живого агента
    пометки сбрасываются (см. ``_resident_found``), следующий простой снова
    предупредит один раз. Волатильный хвост причины (состав реестра)
    в ключ не входит — только в текст строки.
    """
    kind = "resident:" + reason.split(" (keys:")[0]
    _once_info(
        session_id,
        kind,
        "idle-compact: нет живого агента для %s — %s",
        session_id,
        reason,
    )


def _resident_found(session_id: str) -> None:
    """Агент нашёлся: сбросить одноразовые пометки, чтобы следующий простой
    снова предупредил один раз, а не молчал вечно."""
    if _warned_resident:
        _warned_resident.difference_update(
            [k for k in list(_warned_resident) if k[0] == session_id]
        )


def _history_getter(comp):
    """Функция ``(session_id) -> messages``: публичный SessionDB, иначе приватный.

    Публичный ``hermes_state.SessionDB(read_only=True)`` — стабильный API;
    приватный ``comp._session_db`` оставляем запасным путём для сборок, где
    публичного чтения ещё нет.
    """
    global _history_db
    try:
        if _history_db is None:
            from hermes_state import SessionDB
            # Без явного пути: SessionDB сам берёт DEFAULT_DB_PATH и учитывает
            # переопределения (--db, профили), иначе читаем чужую базу.
            _history_db = SessionDB(read_only=True)
        fn = getattr(_history_db, "get_messages_as_conversation", None)
        if callable(fn):
            return fn
    except Exception:
        pass
    db = getattr(comp, "_session_db", None)
    fn = getattr(db, "get_messages_as_conversation", None)
    return fn if callable(fn) else None


def _estimate_history(comp, session_id: str) -> int | None:
    """Точная оценка ядра по истории из БД. None — не вышло."""
    try:
        get_conv = _history_getter(comp)
        if not callable(get_conv):
            return None
        history = get_conv(session_id)
        if not history:
            # Публичное чтение вернуло пусто (другая БД/профиль) — падаем на
            # приватный handle компрессора, чтобы не скипать сессию молча.
            fb = getattr(getattr(comp, "_session_db", None), "get_messages_as_conversation", None)
            if callable(fb):
                history = fb(session_id)
        messages = [m for m in history if m.get("role") in {"user", "assistant", "tool"}]
        from agent.model_metadata import estimate_messages_tokens_rough
        return int(estimate_messages_tokens_rough(messages))
    except Exception:
        return None


def _fire(session_id: str, stamp: float, model: str, ctx=None) -> None:
    # Диагностика: каждый выстрел виден целиком — с дедлайном и опозданием.
    entry = {}
    try:
        with _pending_guard():
            entry = (_load_pending() or {}).get(session_id) or {}
    except Exception:
        entry = {}
    try:
        deadline = float(entry.get("deadline") or 0)
    except Exception:
        deadline = 0.0
    logger.info(
        "idle-compact ВЫСТРЕЛ: session=%s pid=%s экземпляр=%s дедлайн=%s опоздание=%+.0fс",
        session_id, os.getpid(), _sched().gen,
        time.strftime("%H:%M:%S", time.localtime(deadline)) if deadline else "n/a",
        (time.time() - deadline) if deadline else 0.0,
    )
    if entry:
        try:
            entry_stamp = float(entry.get("stamp") or 0)
        except Exception:
            entry_stamp = 0.0
        # Протухший выстрел не имеет права ни гасить свежий таймер, ни стирать
        # свежий дедлайн: он принадлежит прошлому взводу.
        if entry_stamp and float(stamp or 0) + 0.5 < entry_stamp:
            logger.info(
                "idle-compact: выстрел устарел (штамп %.0f < свежий %.0f) — пропуск, ожидание сохранено",
                float(stamp or 0), entry_stamp,
            )
            return
        _owner = int(entry.get("pid") or 0)
        if _owner and _owner != os.getpid() and _pid_alive(_owner):
            logger.info("idle-compact: дедлайн держит чужой pid %s — пропуск", _owner)
            return
    with _timers_lock:
        _timers.pop(session_id, None)
    # Guard: ядро сжало сессию после взвода таймера — пропускаем, не глядя
    # на числа (наш гейт может быть ниже ядерного остатка).
    rec = _core_record(session_id)
    if rec is not None and rec[0] > stamp:
        logger.info("idle-compact: session %s compacted by core, skip", session_id)
        return
    _forget(session_id, stamp=stamp)
    try:
        row = _session_row(session_id)
        if not row:
            logger.info("idle-compact: session %s нет строки в БД — пропуск", session_id)
            return
        if _is_machine_source(row.get("source")):
            logger.info(
                "idle-compact: session %s source=%r машинный — пропуск",
                session_id, row.get("source"),
            )
            return
        last_ts = row.get("last_activity_at") or 0
        if last_ts > stamp:
            # Сессия жила после взвода. Ожидание не теряем: отсчитываем заново
            # от текущего момента, иначе после молчания дедлайна больше нет
            # (реальный случай: сессия осталась несжатой до следующего хода).
            try:
                delay = _delay_for_model(model, session_id, window_s=_window_left_for(session_id))
                _schedule(session_id, model, delay, ctx)
                logger.info(
                    "idle-compact: session %s active again — таймер перевзведён на %.0fс",
                    session_id, delay,
                )
            except Exception:
                logger.exception("idle-compact: перевзвод не удался для %s", session_id)
            return
        # Гейт: сначала живой порог компрессора (покрывает и ratio-only режим
        # без threshold_tokens), иначе грубая оценка по config.yaml.
        floor = None
        exact = None
        global _last_warm_usage
        _last_warm_usage = None
        comp = None
        res = _resident(session_id)
        agent_live = None
        route_live = ""
        runner_live = None
        if res is not None:
            agent_live, comp, route_live, runner_live = res
            _note_window(model, getattr(comp, "context_length", 0))
            floor = _compaction_floor(comp, session_id, _floor_messages(comp, session_id))
            if floor is not None:
                # Реальный размер последнего промпта из usage API: оценка по
                # символам занижает в 2–3 раза (JSON, tool_calls, system prompt).
                api_size = int(getattr(comp, "last_prompt_tokens", 0) or 0)
                _note_usage(session_id, api_size)
                est = _estimate_history(comp, session_id)
                exact = max(api_size, est or 0) or None
        if floor is None:
            gate = _live_gate(comp, session_id)
            if gate is None:
                logger.info("idle-compact: session %s no live gate, skip", session_id)
                return
            floor = gate
        size = exact if exact is not None else _rough_tokens(session_id)
        # Guard: свежий размер из записи ядра вместо протухшей оценки.
        size = _apply_core_size(session_id, size, _cached_usage_entry(session_id)[1])
        idle_min = (time.time() - last_ts) / 60 if last_ts else -1
        if size <= floor:
            logger.info(
                "idle-compact: session %s size ~%d <= floor %d, skip "
                "(api_size=%s estimate=%s)",
                session_id, size, floor,
                getattr(comp, "last_prompt_tokens", "n/a"),
                exact,
            )
            return
        # Только тёплым. Без скидки в 15 раз сжатие — работа ядра, а не наша:
        # после его чистки префикс другой и кеша на него нет.
        if not _cache_warm_now(agent_live):
            _wleft = _window_left_for(session_id)
            logger.info(
                "idle-compact: session %s кеш уже не тёплый — не сжимаю (это делает ядро); "
                "агент=%s size=%d floor=%d окно_ядра=%s",
                session_id, "найден" if agent_live is not None else "не найден",
                size, floor, f"{_wleft:.0f}с" if _wleft is not None else "n/a",
            )
            return
        if DRY_RUN or not WRITE_ENABLED or (ALLOWLIST and session_id not in ALLOWLIST):
            logger.info(
                "idle-compact dry-run: session %s model %s idle %.1fmin "
                "size ~%d > floor %d -> would compress (no writes)",
                session_id, model, idle_min, size, floor,
            )
            return
        # -- боевое сжатие: allowlist как опциональный ограничитель --
        if WRITE_ENABLED and (not ALLOWLIST or session_id in ALLOWLIST):
            _do_compress(session_id, model, size, ctx, agent=agent_live,
                         route=route_live, runner=runner_live, idle_since=stamp)
            return
        logger.info("idle-compact: write path not yet enabled, skip %s", session_id)
    except Exception:
        logger.exception("idle-compact: fire failed for %s", session_id)


_post_api_seen: set[str] = set()


def _push_status(session_id: str) -> None:
    """Отправить чип+панель событием на канал сессии.

    Session-события идут тем же каналом, что сообщения чата, — он точно
    доходит до десктопа, включая SSH (`serve`). Глобальный broadcast
    остаётся запасным путём (нет вьювера/authority — вернёт False).
    RPC (`host.request`) доходит только до gateway-маршрута.
    """
    try:
        from hermes_cli import plugin_events as _pe
    except Exception:
        return
    try:
        res = _rpc_status({"session_id": session_id}, _exact=False)
        if not isinstance(res, dict):
            return
        res = dict(res)
        res["ts"] = time.time()
        # Оба пространства id: runtime (activeSessionId в десктопе) и
        # агентский ключ. JS принимает событие при совпадении любого.
        res["session_id"] = _ui_session_id(session_id) or session_id
        res["session_key"] = res["agent_session_id"] = session_id
        try:
            sent = bool(_pe.emit_plugin_session_event(
                "idle-compact", session_id, "status", res))
        except Exception:
            sent = False
        if not sent:
            try:
                _pe.broadcast_plugin_event("idle-compact", "status", res)
            except Exception:
                logger.debug("idle-compact: status broadcast failed", exc_info=True)
    except Exception:
        logger.debug("idle-compact: status push failed", exc_info=True)


def _payload_prompt_tokens(kw: dict) -> int:
    """Свежий размер промпта из события post_api_request.

    Хук стреляет раньше, чем ядро записывает usage ответа, — читать
    ``comp.last_prompt_tokens`` здесь значит брать предыдущий запрос.
    В событии уже лежит usage текущего: готовое ``prompt_tokens``,
    иначе канон ядра (вход + чтение + запись кеша).
    """
    try:
        usage = kw.get("usage") or {}
        direct = int(usage.get("prompt_tokens") or 0)
        if direct > 0:
            return direct
        return (int(usage.get("input_tokens") or usage.get("input") or 0)
                + int(usage.get("cache_read_tokens") or usage.get("cache_read") or 0)
                + int(usage.get("cache_write_tokens") or usage.get("cache_write") or 0))
    except Exception:
        return 0


def _on_post_api(session_id: str = "", **kwargs) -> None:
    """Ставим/сдвигаем таймер после каждого ответа модели.

    Хук ``on_session_end`` в Desktop-процессе не вызывается вовсе (проверено:
    после перезапуска 12:56 таймеры перестали ставиться, хотя ходы шли).
    ``post_api_request`` приходит на каждый ход и в обоих процессах, поэтому
    ожидание держится на нём.
    """
    if not session_id:
        logger.info("idle-compact: post_api hook reached WITHOUT session_id")
        return
    if session_id not in _post_api_seen:
        _post_api_seen.add(session_id)
        logger.info("idle-compact: post_api hook reached %s", session_id)
    try:
        _note_usage(session_id, _payload_prompt_tokens(kwargs))
    except Exception:
        logger.debug("idle-compact: usage note failed", exc_info=True)
    try:
        _arm_engine(session_id)
    except Exception:
        logger.debug("idle-compact: engine arm failed", exc_info=True)
    try:
        _on_session_end(session_id=session_id)
    except Exception:
        logger.exception("idle-compact: timer hook failed for %s", session_id)
    try:
        _push_status(session_id)
    except Exception:
        logger.debug("idle-compact: status push hook failed", exc_info=True)


def _arm_engine(session_id: str) -> None:
    """Держим движок агента заряженным последним реальным запросом.

    Сжатие запускает не только наш таймер: ядро делает это само
    (``compression.prepare_ahead``, post-turn, inline при переполнении). Если у
    движка уже лежит свежий захват, любой из этих путей пойдёт по тёплому кешу
    без нашего участия — ровно то, что нужно для сокращения приватного кода.
    """
    cap = _capture_for(session_id)
    if not cap:
        _once_info(
            session_id, "arm:no-capture",
            "idle-compact: взвод пропущен — нет свежего захвата сессии %s", session_id[:24],
        )
        return
    ts = float(cap.get("ts") or 0)
    model = cap.get("model") or ""
    # Старше окна кеша повтор бессмыслен: префикса уже нет у провайдера.
    if not ts or time.time() - ts > policy.arm_window_for(model):
        _once_info(
            session_id, "arm:stale-capture",
            "idle-compact: взвод пропущен — захват старее окна (%.0fс > %.0fс) для %s",
            time.time() - ts, policy.arm_window_for(model), session_id[:24],
        )
        return
    found = _resident(session_id)
    if not found:
        _once_info(
            session_id, "arm:no-agent",
            "idle-compact: взвод пропущен — агент не найден в этом процессе (%s)", session_id[:24],
        )
        return
    agent, comp, _route, _runner = found
    # Окно кеша читаем здесь: живой агент уже в руках, второй поиск не нужен.
    try:
        _note_window_left(session_id, _core_window_remaining(agent))
    except Exception:
        pass
    begin = getattr(comp, "begin_warm", None)
    if not callable(begin):
        _once_info(
            session_id, "arm:no-begin",
            "idle-compact: взвод пропущен — у компрессора нет begin_warm (%s)",
            type(comp).__name__,
        )
        return
    _note_window(cap.get("model") or getattr(agent, "model", ""), getattr(comp, "context_length", 0))
    # Замер usage — из события post_api (см. _on_post_api): читать
    # comp.last_prompt_tokens здесь нельзя, хук стреляет раньше записи usage.
    route = {
        "api_mode": cap.get("api_mode") or getattr(agent, "api_mode", ""),
        "base_url": cap.get("base_url") or getattr(agent, "base_url", ""),
        "api_key": getattr(agent, "api_key", ""),
        "session_id": session_id,
        "provider": getattr(agent, "provider", ""),
        "model": cap.get("model") or getattr(agent, "model", ""),
        "_cap_ts": ts,
    }
    begin(cap, route)


def _warm_body(session_id: str):
    """Тело последнего реального запроса и маршрут. Нет захвата — (None, {}).

    Без тела префикс не совпадёт с кешем провайдера, поэтому тёплого сжатия не
    будет: вызывающая сторона обязана выйти, а не идти штатным холодным путём.
    """
    cfg = _capture_for(session_id)
    return (cfg or {}).get("body"), (cfg or {})


def _schedule(session_id: str, model: str, delay: float, ctx=None) -> float:
    """Поставить таймер сессии, заменив предыдущий. Возвращает штамп взвода.

    Один вход для всех взводов: новое сообщение, перевзвод после «active again»
    и ретрай после занятости. Старый таймер гасится здесь же, поэтому на сессию
    всегда один живой таймер в этом экземпляре.
    """
    stamp = time.time()
    delay = max(1.0, float(delay))
    with _timers_lock:
        old = _timers.pop(session_id, None)
        if old is not None:
            try:
                old.cancel()
            except Exception:
                pass
        t = threading.Timer(delay, _fire, args=(session_id, stamp, model, ctx))
        t.daemon = True
        _timers[session_id] = t
        t.start()
    _remember(session_id, stamp + delay, stamp, model)
    return stamp


def _on_session_end(session_id: str = "", **kwargs) -> None:
    if not session_id:
        return
    try:
        row = _session_row(session_id)
    except Exception:
        logger.exception("idle-compact: db read failed")
        return
    if not row or _is_machine_source(row.get("source")):
        logger.debug(
            "idle-compact: session %s source %r is machine, no timer",
            session_id, (row or {}).get("source"),
        )
        return
    model = row.get("model") or ""
    cfg = _read_config()  # один парс на вызов хука — дальше только проброс
    delay = _delay_for_model(model, session_id, cfg, window_s=_window_left_for(session_id))
    try:
        from contextvars import copy_context
        ctx = copy_context()  # секретный scope хода — нужен worker'у для API-ключей
    except Exception:
        ctx = None
    _schedule(session_id, model, delay, ctx)
    _window_s = _window_left_for(session_id)
    logger.info(
        "idle-compact: timer %.0fs for session %s model %s (test=%s ttl=%s window=%s)",
        delay, session_id, model,
        _test_settings(session_id) or "-", _ttl_for_model(model),
        f"{_window_s:.0f}s" if _window_s is not None else "n/a",
    )


def _expected_result_tokens(compressor, messages=None) -> int:
    """Сколько примерно останется после сжатия: голова + саммари + хвост.

    Все три слагаемых читаются с живого движка: саммари и хвост — его готовые
    бюджеты (в lean-режиме хвост считается своим алгоритмом, цель не участвует),
    голова — фактический размер system prompt и ``protect_first_n`` сообщений.
    Нули вместо значений не выдумываем: чего нет, того нет.
    """
    def _int(name: str) -> int:
        try:
            return max(0, int(getattr(compressor, name, 0) or 0))
        except Exception:
            return 0

    summary = _int("max_summary_tokens")
    tail = _int("tail_token_budget")
    head = 0
    n = _int("protect_first_n")
    if messages:
        try:
            from agent.model_metadata import estimate_messages_tokens_rough
            rows = list(messages)
            # system prompt идёт отдельным первым сообщением — он несжимаем.
            take = n + 1 if rows and (rows[0].get("role") == "system") else n
            if take > 0:
                head = int(estimate_messages_tokens_rough(rows[:take]))
        except Exception:
            head = 0
    return summary + tail + head


def _floor_messages(comp, session_id: str):
    """Сообщения для головы в пороге: None, если истории нет (голова = 0).

    Голова (система + ``protect_first_n``) входит в 3× остатка, поэтому без
    неё порог занижается на 3 × голова — именно это давало «Ready» в чипе
    при скипе на сжатии.
    """
    get_conv = _history_getter(comp)
    if not callable(get_conv):
        return None
    try:
        hist = get_conv(session_id) or []
    except Exception:
        return None
    rows = [m for m in hist if isinstance(m, dict) and m.get("role") in {"user", "assistant", "tool"}]
    return rows or None


def _compaction_floor(compressor, session_id: str | None = None, messages=None) -> int | None:
    """Единый порог фонового сжатия: max(доля × порог, 3 × остаток, last + target).

    Один расчёт обязан идти на взводе (``_fire``), перед сжатием
    (``_do_compress``) и в панели: три разных порога в одном решении давали
    «Ready» при фактическом скипе (08.12: 300 000 в чипе против 335 544 на
    сжатии — разница ровно 3 × голова). Anti-thrash считается ВСЕГДА, а не
    только в fallback-ветке: иначе он мёртв, и порог не растёт после ядровой
    чистки, хотя контекст уже меньше.
    """
    # Тестовый режим: явный гейт из файла имеет приоритет.
    test = _test_settings(session_id)
    if test.get("gate"):
        try:
            return int(test["gate"])
        except Exception:
            pass
    _gcfg = _read_config()  # один парс — дальше только проброс
    ratio, _base = _gate_ratio(session_id, _gcfg)
    window_now = int(getattr(compressor, "context_length", 0) or 0)
    thr_now = int(getattr(compressor, "threshold_tokens", 0) or 0)
    if not thr_now:
        thr_now = _live_threshold(window_now or None, _gcfg) or 0
    if not thr_now:
        # Компрессор без context_length (хук без движка) — берём замеренное окно.
        win_cached = _cached_window(getattr(compressor, "model", "") or "")
        thr_now = _live_threshold(win_cached or None, _gcfg) or 0
    expected = _expected_result_tokens(compressor, messages)
    if thr_now > 0:
        floor = int(ratio * thr_now)
        if expected > 0:
            floor = max(floor, int(RESULT_FACTOR * expected))
    else:
        target = _live_target(window_tokens=window_now or None, cfg=_gcfg)
        if target is None:
            return None
        floor = int(target * GATE_K)
        if expected > 0:
            floor = max(floor, int(RESULT_FACTOR * expected))
    # Anti-thrash: после последней чистки вход обязан подрасти на цель
    # (`порог × target_ratio`). Раньше эта ветка жила за `return` в главной
    # ветке и не срабатывала ни разу при живом пороге.
    try:
        target = int(thr_now * float(getattr(compressor, "summary_target_ratio", 0) or 0)) or 0
    except Exception:
        target = 0
    last = getattr(compressor, "last_compression_rough_tokens", 0)
    if isinstance(last, int) and not isinstance(last, bool) and last > 0 and target > 0:
        floor = max(floor, last + target)
    return floor


def _gate_floor(compressor, session_id: str | None = None, messages=None) -> int | None:
    """Совместимое имя единого порога — см. ``_compaction_floor``."""
    return _compaction_floor(compressor, session_id, messages)


def _do_compress(session_id: str, model: str, size: int, ctx, agent=None,
                 route: str = "", runner=None, idle_since: float | None = None) -> None:
    """Боевое сжатие через resident-агента: весь коммит делает ядро.

    ``agent`` приходит из ``_resident`` — он уже нашёл живого агента (в том
    числе через реестр Desktop-процесса). Искать его здесь заново нельзя:
    в ``hermes serve`` нет gateway-runner, и старая проверка скипала сессию,
    хотя агент был на руках.
    """
    if agent is None:
        try:
            from gateway.run import _gateway_runner_ref, _cached_agent_for_hygiene
        except Exception:
            logger.exception("idle-compact: gateway import failed")
            return
        runner = _gateway_runner_ref()
        if runner is None:
            logger.info("idle-compact: no gateway runner, skip %s", session_id)
            return
        row = _session_row(session_id)
        route = (row.get("session_key") or "") if row else ""
        if not route:
            logger.info("idle-compact: no route for %s", session_id)
            return
        try:
            agent = _cached_agent_for_hygiene(runner, route)
        except Exception:
            logger.exception("idle-compact: cached agent lookup failed")
            return
        if agent is None:
            logger.info("idle-compact: no resident agent for %s, skip", session_id)
            return
    if not getattr(agent, "compression_enabled", False):
        logger.info("idle-compact: session %s compression_enabled=0 — пропуск", session_id)
        return
    if getattr(agent, "api_mode", "") == "codex_app_server":
        logger.info("idle-compact: session %s api_mode=codex_app_server, skip", session_id)
        return
    if getattr(agent, "compression_checkpoint_required", False):
        logger.info("idle-compact: session %s checkpoint required, skip", session_id)
        return
    comp = getattr(agent, "context_compressor", None)
    if comp is None:
        logger.info("idle-compact: session %s нет context_compressor — пропуск", session_id)
        return
    if getattr(comp, "awaiting_real_usage_after_compression", False):
        logger.info(
            "idle-compact: session %s ждёт реального usage после сжатия — пропуск", session_id
        )
        return
    cd = getattr(comp, "get_active_compression_failure_cooldown", None)
    try:
        if callable(cd) and cd():
            logger.info(
                "idle-compact: session %s cooldown компрессора — повтор через 120с", session_id
            )
            _schedule(session_id, model, 120.0, ctx)
            return
    except Exception:
        logger.info("idle-compact: session %s cooldown check failed, skip", session_id)
        return
    get_conv = _history_getter(comp)
    if not callable(get_conv):
        logger.info("idle-compact: no db handle on compressor, skip %s", session_id)
        return
    try:
        history = get_conv(session_id)
        if not history:
            fb = getattr(getattr(comp, "_session_db", None), "get_messages_as_conversation", None)
            if callable(fb):
                history = fb(session_id)
    except Exception:
        logger.exception("idle-compact: history load failed")
        return
    messages = [m for m in history if m.get("role") in {"user", "assistant", "tool"}]
    try:
        from agent.model_metadata import estimate_messages_tokens_rough
        exact = int(estimate_messages_tokens_rough(messages))
    except Exception:
        exact = size
    floor = _gate_floor(comp, session_id, messages)
    if floor is None:
        logger.info("idle-compact: session %s no live floor, skip", session_id)
        return
    if exact <= floor:
        logger.info(
            "idle-compact: session %s exact ~%d <= floor %d, skip",
            session_id, exact, floor)
        return
    logger.info(
        "idle-compact COMPRESS START: session %s model %s exact ~%d",
        session_id, model, exact)
    try:
        from . import savings
        savings.begin_compaction(session_id, model, exact, idle_since=idle_since)
    except Exception:
        logger.exception("idle-compact: savings begin failed")

    did_compress = False

    def work() -> None:
        nonlocal did_compress
        try:
            fence = None
            try:
                from agent.conversation_compression import CompressionCommitFence
                fence = CompressionCommitFence()
            except Exception:
                # Ядро само создаёт fence, если плагин его не передал
                # (agent/compression_facade.py): без него сжатие всё равно
                # защищено, поэтому здесь не отказываемся от работы.
                fence = None
            kwargs: dict = {"approx_tokens": exact, "task_id": session_id,
                            "trigger": "idle_background"}
            if fence is not None:
                kwargs["commit_fence"] = fence

            def run() -> None:
                # nonlocal обязателен: без него присваивание создаёт локальную
                # переменную run(), и в work() флаг навсегда остаётся False —
                # тогда после успешного сжатия savings.end_compaction не зовётся
                # (леджер молчит), а агент не выселяется.
                nonlocal did_compress
                # Только тёплым: без захвата последнего реального запроса префикс
                # не совпадёт с кешем, и сжатие уйдёт в штатный aux за полную цену.
                engine = getattr(agent, "context_compressor", None)
                warm_on = False
                body, cfg = _warm_body(session_id)
                if not body or engine is None or not hasattr(engine, "begin_warm"):
                    logger.info(
                        "idle-compact: session %s нет захвата запроса — тёплый путь невозможен, не сжимаю",
                        session_id,
                    )
                    return
                try:
                    engine.begin_warm(
                        body,
                        {
                            "base_url": (cfg or {}).get("base_url") or getattr(agent, "base_url", ""),
                            "api_mode": (cfg or {}).get("api_mode") or getattr(agent, "api_mode", ""),
                            "api_key": getattr(agent, "api_key", ""),
                            "session_id": session_id,
                            "provider": getattr(agent, "provider", ""),
                        },
                    )
                    warm_on = True
                except Exception:
                    logger.debug("idle-compact: begin_warm failed", exc_info=True)
                try:
                    try:
                        agent._compress_context(messages, "", **kwargs)
                    except TypeError:
                        kwargs.pop("commit_fence", None)
                        agent._compress_context(messages, "", **kwargs)
                finally:
                    if warm_on and engine is not None:
                        try:
                            stats = engine.end_warm()
                            if stats:
                                global _last_warm_usage
                                _last_warm_usage = stats
                                logger.info(
                                    "idle-compact WARM: cache_read=%s свежий_вход=%s выход=%s",
                                    stats.get("cache_read"), stats.get("fresh_input"),
                                    stats.get("output_tokens"),
                                )
                        except Exception:
                            logger.debug("idle-compact: end_warm failed", exc_info=True)
                    # Сжатие могло не состояться: ядро держит лизинг (другой
                    # воркер уже сжимает) или прервало попытку. Тогда агент
                    # выселять нельзя — уничтожим тёплый кеш без сжатия.
                    comp_obj = getattr(agent, "context_compressor", None)
                    skipped = bool(getattr(comp_obj, "_compression_skipped_due_to_lock", False))
                    aborted = bool(getattr(agent, "_last_compress_aborted", False))
                    shrank = True
                    if not (skipped or aborted):
                        try:
                            from agent.model_metadata import estimate_messages_tokens_rough
                            _now = get_conv(session_id)
                            _rows = [m for m in (_now or []) if isinstance(m, dict)]
                            shrank = int(estimate_messages_tokens_rough(_rows)) < int(size)
                        except Exception:
                            shrank = True
                    did_compress = not (skipped or aborted) and shrank
                    if skipped or aborted:
                        # Чип должен сказать «locked», а не «Ready»: сжатие
                        # не состоялось, хотя порог мог быть пройден.
                        _lock_seen[session_id] = time.time()
                    elif did_compress:
                        _lock_seen.pop(session_id, None)
                    if not did_compress:
                        logger.info(
                            "idle-compact: сжатие не выполнено (lock=%s abort=%s shrank=%s) — агент не выселяем",
                            skipped, aborted, shrank,
                        )

            if ctx is not None:
                ctx.run(run)
            else:
                run()
            logger.info("idle-compact COMPRESS DONE: session %s", session_id)
            # Размер после сжатия — тем же оценщиком, что и до
            after = None
            try:
                from agent.model_metadata import estimate_messages_tokens_rough
                new_history = get_conv(session_id)
                _nh = new_history if isinstance(new_history, (list, tuple)) else []
                new_msgs = [m for m in _nh if isinstance(m, dict) and m.get("role") in {"user", "assistant", "tool"}]
                after = int(estimate_messages_tokens_rough(new_msgs))
            except Exception:
                after = None
            if did_compress:
                try:
                    from . import savings
                    savings.end_compaction(session_id, after, warm_usage=_last_warm_usage)
                    savings.log_summary(session_id)
                except Exception:
                    logger.exception("idle-compact: savings end failed")
            else:
                # Сжатия не было — в леджере ему тоже не место.
                try:
                    from . import savings
                    savings.abort_compaction(session_id)
                except Exception:
                    pass
        except Exception:
            logger.exception("idle-compact COMPRESS FAILED: %s", session_id)
            try:
                from . import savings
                savings.abort_compaction(session_id)
            except Exception:
                pass
        finally:
            # Выселяем агента только если сжатие реально шло (иначе выкинем
            # живой агент без причины) и только когда в кеше лежит тот же
            # объект. Проверка неатомарна — это best-effort, как и в ядре;
            # не смогли подтвердить совпадение — не трогаем.
            # (без return: return в finally глушит летящее исключение.)
            if did_compress and runner is not None:
                evict = getattr(runner, "_evict_cached_agent", None)
                if callable(evict):
                    try:
                        same = False
                        try:
                            from gateway.run import _cached_agent_for_hygiene
                            same = _cached_agent_for_hygiene(runner, route) is agent
                        except Exception:
                            same = False
                        if same:
                            evict(route)
                    except Exception:
                        pass

    th = threading.Thread(target=work, daemon=True, name=f"idle-compact-{session_id[:8]}")
    th.start()


def _restore_pending() -> None:
    """Восстанавливаем таймеры, пережившие reload: дожидаемся остатка срока.

    Файл под гардом только читается. Удаляются лишь записи, которые этот
    процесс счёл мусором, и только если их не пересоздали за это время:
    раньше рестор сохранял «только свои» таймеры и стирал дедлайны другого
    живого хоста (gateway/desktop).
    """
    with _pending_guard():
        state = _load_pending()
    if not state:
        return
    now = time.time()
    restored = dropped = skipped_foreign = 0
    drop: set[str] = set()
    for session_id, entry in list(state.items()):
        try:
            deadline = float(entry.get("deadline") or 0)
            stamp = float(entry.get("stamp") or 0)
            model = str(entry.get("model") or "")
        except Exception:
            drop.add(session_id)
            dropped += 1
            continue
        if deadline <= 0 or stamp <= 0:
            drop.add(session_id)
            dropped += 1
            continue
        owner = int(entry.get("pid") or 0)
        if owner and owner != os.getpid() and _pid_alive(owner):
            # Запись чужого живого процесса: свой таймер ей не нужен.
            skipped_foreign += 1
            continue
        row = _session_row(session_id)
        # Сессия исчезла/закрыта/не human — забываем
        if not row or _is_machine_source(row.get("source")) or row.get("ended_at"):
            drop.add(session_id)
            dropped += 1
            continue
        # Ход был после взвода: не теряем ожидание, а отсчитываем заново.
        if (row.get("last_activity_at") or 0) > stamp:
            try:
                delay = _delay_for_model(model, session_id)
                _schedule(session_id, model, delay, None)
                restored += 1
            except Exception:
                logger.exception("idle-compact: restore re-arm failed for %s", session_id)
            continue
        # Дедлайн просрочен настолько, что кеш всё равно мёртв (реальный случай:
        # рестарт через 2.5 часа после дедлайна, сжатие ушло холодным).
        # Сжимать по такой метке бессмысленно — это сделает ядро при возврате.
        ttl = max(0.0, deadline - stamp) if stamp else 0.0
        if now - deadline > policy.watchdog_grace(ttl):
            drop.add(session_id)
            dropped += 1
            continue
        delay = max(0.0, deadline - now)
        _schedule(session_id, model, delay, None)
        restored += 1
        logger.info(
            "idle-compact: restored timer %.0fs for session %s model %s",
            delay, session_id, model,
        )
    if drop:
        with _pending_guard():
            current = _load_pending()
            for sid in drop:
                cur = current.get(sid)
                if cur is None:
                    continue
                try:
                    if float(cur.get("stamp") or 0) > float((state.get(sid) or {}).get("stamp") or 0) + 0.5:
                        continue  # успели пересоздать — не наше дело
                except Exception:
                    pass
                current.pop(sid, None)
            _save_pending(current)
    logger.info(
        "idle-compact: pending restore done — restored %s, dropped %s, чужих %s",
        restored, dropped, skipped_foreign,
    )


# Захваченные запросы: session_id -> {"body": payload, "model", "base_url", "api_mode"}
_captures: dict[str, dict] = {}
# Поля запроса, которые живут только на стороне SDK и не должны уходить провайдеру.
_CLIENT_ONLY_KEYS = frozenset({
    "timeout", "http_client", "extra_headers", "extra_body", "extra_query",
    "max_retries", "stream", "stream_options",
})
_captures_lock = threading.Lock()
# Свой движок (если ядро его приняло)
_WARM_ENGINE = None


def _on_llm_execution(request=None, next_call=None, **kw) -> None:
    """Полный запрос к провайдеру — до всякой обрезки хуков.

    Хук ``pre_api_request`` урезает payload до 50 000 символов
    (``HERMES_PLUGIN_PAYLOAD_MAX_CHARS``), поэтому для реальной истории
    нужен middleware: он получает тот же dict, что уйдёт в провайдер.
    """
    try:
        sid = kw.get("session_id") or ""
        if sid and isinstance(request, dict):
            # Служебные поля SDK провайдер не принимает: "unknown parameter
            # `extra_headers`" — реальная ошибка 400 из логов.
            body = {
                k: v for k, v in request.items()
                if k not in _CLIENT_ONLY_KEYS
            }
            if body:
                with _captures_lock:
                    prev = _captures.get(sid)
                    _captures[sid] = {
                        "body": body,
                        "model": kw.get("model") or "",
                        "base_url": kw.get("base_url") or "",
                        "api_mode": kw.get("api_mode") or "",
                        "ts": time.time(),
                    }
                # Диагностика захвата: видно, что именно запомнили и насколько
                # это совпадает с реально отправленным запросом.
                # Диагностика захвата: те же метрики, что и у warm-запроса,
                # чтобы сверять построчно и видеть источник расхождения.
                _rows = body.get("input") or body.get("messages") or []
                _chars = 0
                for _r in _rows if isinstance(_rows, list) else []:
                    _c = _r.get("content") if isinstance(_r, dict) else None
                    if isinstance(_c, str):
                        _chars += len(_c)
                    elif isinstance(_c, list):
                        _chars += sum(len(str(_p.get("text") or "")) for _p in _c if isinstance(_p, dict))
                import json as _json
                _instr = body.get("instructions") or ""
                _tools = body.get("tools") or []
                try:
                    _tools_chars = len(_json.dumps(_tools, ensure_ascii=False))
                except Exception:
                    _tools_chars = -1
                logger.info(
                    "idle-compact: захват %s — строк=%d символов_истории=%d "
                    "instructions_символов=%d tools_символов=%d cache_key=%s",
                    sid, len(_rows) if isinstance(_rows, list) else 0, _chars,
                    len(_instr) if isinstance(_instr, str) else -1, _tools_chars,
                    body.get("prompt_cache_key"),
                )
    except Exception:
        logger.debug("idle-compact: middleware capture failed", exc_info=True)
    return next_call(request)


def _on_pre_api_request(**kw) -> None:
    """Запоминаем последний реальный запрос — он станет префиксом warm-сжатия.

    Хук отдаёт payload в обёртке ``{"method": "POST", "body": {...}}``
    (см. ``_api_request_payload_for_hook``), поэтому тело разворачиваем.
    """
    sid = kw.get("session_id") or ""
    raw = kw.get("request")
    if not sid or not isinstance(raw, dict):
        return
    body = raw.get("body") if isinstance(raw.get("body"), dict) else raw
    if not isinstance(body, dict) or not body:
        return
    try:
        import copy as _copy

        entry = {
            "body": _copy.deepcopy(body),
            "model": kw.get("model") or "",
            "base_url": kw.get("base_url") or "",
            "api_mode": kw.get("api_mode") or "",
            "ts": time.time(),
        }
    except Exception:
        logger.debug("idle-compact: capture copy failed", exc_info=True)
        return
    with _captures_lock:
        _captures[sid] = entry
    logger.debug("idle-compact: captured %s keys=%s mode=%s", sid, sorted(body)[:8], entry["api_mode"])


def _capture_for(session_id: str) -> dict | None:
    with _captures_lock:
        entry = _captures.get(session_id)
        if not entry:
            return None
        # Старше TTL кеша — префикс уже не тёплый, повтор бессмыслен.
        # Протухшую запись выбрасываем: иначе тело запроса висит в памяти
        # до следующего хода этой сессии или до смерти процесса.
        age = time.time() - float(entry.get("ts") or 0)
        if age > policy.capture_max_age_for(entry.get("model") or ""):
            _captures.pop(session_id, None)
            return None
        return entry


def _sweep_due() -> int:
    """Сработать по всем просроченным дедлайнам. Возвращает число запусков.

    Нужен потому, что одиночный threading.Timer живёт только в своём процессе:
    при reload/спавне он исчезает, и ожидание молча теряется.
    """
    now = time.time()
    with _pending_guard():
        state = _load_pending()
        mine = os.getpid()
        due = []
        for sid, e in state.items():
            if float(e.get("deadline") or 0) > now:
                continue
            owner = int(e.get("pid") or 0)
            if owner and owner != mine and _pid_alive(owner):
                continue  # чужой живой процесс сам разбудит своего агента
            due.append((sid, e))
    fired = 0
    for sid, entry in due:
        try:
            stamp = float(entry.get("stamp") or 0)
            model = str(entry.get("model") or "")
            deadline = float(entry.get("deadline") or 0)
            # Намеренная задержка уже записана (дедлайн минус штамп). Пересчёт
            # по текущей политике давал бы другое число и попутно съедал
            # одноразовое предупреждение на модель, которого никто не просил.
            ttl = max(0.0, deadline - stamp) if stamp else 0.0
            # Совсем старые дедлайны не трогаем: кеш давно мёртв, сожмёт ядро при возврате.
            if now - deadline > policy.watchdog_grace(ttl):
                _forget(sid)
                logger.info("idle-compact: дедлайн %s устарел, ожидание снято", sid)
                continue
            logger.info("idle-compact: часовой догоняет дедлайн сессии %s", sid)
            _fire(sid, stamp, model, None)
            fired += 1
        except Exception:
            logger.exception("idle-compact: sweep failed for %s", sid)
    return fired


def _watchdog() -> None:
    my_gen = _sched().gen
    while True:
        time.sleep(30)
        if _sched().gen != my_gen:
            logger.info("idle-compact: часовой прошлого экземпляра остановлен")
            return
        try:
            _sweep_due()
        except Exception:
            logger.exception("idle-compact: watchdog tick failed")


def _boot_async() -> None:
    """Тяжёлая инициализация в стороне от register(): иначе ядро ругается
    «load timed out after 10s» и плагин считается недогруженным."""

    def _run() -> None:
        time.sleep(2)
        # Раньше здесь требовался gateway-runner, и процесс без него (serve,
        # Desktop) не восстанавливал таймеры вовсе, хотя записи в pending писал.
        try:
            _restore_pending()
        except Exception:
            logger.exception("idle-compact: pending restore failed")
        try:
            _start_watchdog()
        except Exception:
            logger.exception("idle-compact: watchdog start failed")

    threading.Thread(target=_run, name="idle-compact-boot", daemon=True).start()


def _start_watchdog() -> None:
    reg = _sched()
    t = reg.watchdog
    if t is not None and t.is_alive():
        return
    t = threading.Thread(target=_watchdog, name="idle-compact-watchdog", daemon=True)
    reg.watchdog = t
    t.start()
    logger.info("idle-compact: часовой запущен (проверка раз в 30 сек)")


_STATUS_VERSION = "?"  # захватывается в register() из ctx.manifest.version


def _pending_live(now: float | None = None) -> tuple[list, int]:
    """Живые записи pending: pid владельца жив, дедлайн в будущем и сессия есть в БД.

    Только чтение. Фантомы (мёртвый pid, просроченный дедлайн, мусор
    ручных проб) в живые не попадают, но и не удаляются здесь.
    Проверка сессии в БД нужна, т.к. pid на Windows переиспользуются:
    мёртвый владелец + чужой свежий pid давали ложно-живые записи.
    """
    if now is None:
        now = time.time()
    try:
        state = _load_pending()
    except Exception:
        return [], 0
    live = []
    for sid, entry in state.items():
        try:
            if not _pid_alive(int((entry or {}).get("pid") or 0)):
                continue
            if float((entry or {}).get("deadline") or 0) <= now:
                continue
            if _session_row(sid) is None:
                continue
            live.append(sid)
        except Exception:
            continue
    return live, len(state)


def _ledger_stats() -> dict | None:
    """Агрегат леджера за всё время. Только чтение, O(размер файла).

    В зачёт идут события с измеренным расходом (facts ненулевые) и записанным
    ``baseline_usd``. Без расхода — «не в счёте» (экономия завышена на цену
    сжатия); без базлайна — прежняя формула (до бэкфилла), только в debug.
    Деньги знаковые: плюс — окупилось, минус — «зря».
    """
    try:
        import json

        from . import savings

        path = savings.ledger_path()
        text = path.read_text(encoding="utf-8") if path.exists() else ""
    except Exception:
        return None
    plus_n = waste_n = unmeasured_n = legacy_n = n = 0
    cold_n = warm_n = 0
    plus = waste = base = 0.0
    last_ts = 0.0
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            event = json.loads(line)
        except Exception:
            continue
        if not isinstance(event, dict):
            continue
        n += 1
        try:
            ts = float(event.get("ts") or 0)
        except Exception:
            ts = 0.0
        if ts > last_ts:
            last_ts = ts
        if (event.get("verdict") or "") == "кеш был бы тёплым":
            warm_n += 1
        else:
            cold_n += 1
        try:
            baseline = float(event.get("baseline_usd") or 0)
        except Exception:
            baseline = 0.0
        if baseline <= 0:
            legacy_n += 1
            continue
        facts = event.get("facts") or {}
        try:
            measured = (int(facts.get("input") or 0) > 0
                        or int(facts.get("cache_read") or 0) > 0
                        or int(facts.get("output") or 0) > 0)
        except Exception:
            measured = False
        if not measured:
            unmeasured_n += 1
            continue
        try:
            amount = float(event.get("saved_usd") or 0)
        except Exception:
            amount = 0.0
        base += baseline
        if amount > 0:
            plus_n += 1
            plus += amount
        elif amount < 0:
            waste_n += 1
            waste += amount
    return {
        "events": n, "plus_n": plus_n, "plus": plus,
        "waste_n": waste_n, "waste": waste, "net": plus + waste,
        "base": base, "unmeasured_n": unmeasured_n, "legacy_n": legacy_n,
        "cold_n": cold_n, "warm_n": warm_n, "last_ts": last_ts,
    }


def _fmt_k(tokens: int) -> str:
    """Токены коротко: 42245 → «~42K», 850 → «~850»."""
    try:
        tokens = int(tokens)
    except Exception:
        return "?"
    if tokens < 1000:
        return f"~{tokens}"
    return f"~{round(tokens / 1000)}K"


def _fmt_money(amount: float) -> str:
    """Деньги в центах со знаком: +$0.13, -$0.06."""
    try:
        value = float(amount)
        return f"{'+' if value >= 0 else '-'}${abs(value):.2f}"
    except Exception:
        return "?"


def _breakdown_size(session_id: str | None) -> int | None:
    """Точное число ядра (то же, что рисует его панель) или None.

    Только для клика: на большой истории вызов дорогой (~0.5 с),
    на каждый ход так нельзя — пуш идёт дешёвым usage.
    """
    if not session_id:
        return None
    try:
        found = _resident(session_id)
        if not found:
            return None
        from agent.context_breakdown import compute_session_context_breakdown

        bd = compute_session_context_breakdown(found[0])
        n = int((bd or {}).get("context_used") or 0)
        return n if n > 0 else None
    except Exception:
        return None


def _rpc_status(params=None, session_id: str | None = None, _exact: bool = True, **kwargs) -> dict:
    """RPC ``plugin.idle-compact.status`` для десктопной половины.

    Возвращает JSON: короткая строка чипа + полная панель тоста.
    Сессия — из params (активная вкладка) или из контекста вызова.
    ``_exact`` — точное число ядра вместо usage (клик/переключение чата);
    внутренний пуш зовёт с ``_exact=False`` (дешево, на каждый ход).
    """
    try:
        params = params or {}
        sid = params.get("session_id") or session_id
        exact = _breakdown_size(sid) if _exact else None
        # Живого агента ищем и на дешёвом пути: иначе состояние не с кем
        # сверить и чип врёт «агента нет» на каждом обходе. Это чтение одного
        # словаря шлюза (плюс строка из своей БД), а не дорогой расчёт ядра —
        # тот остаётся за кликом (``_breakdown_size``).
        live_comp = None
        if sid:
            try:
                found = _resident(sid)
                if found:
                    live_comp = found[1]
            except Exception:
                live_comp = None
        ti = _tail_info(sid, live=bool(sid), comp=live_comp)
        size = _panel_context(sid, exact=exact, comp=live_comp)
        gate = int((ti or {}).get("gate") or 0) or None
        st = (ti or {}).get("state") or ""
        if size is not None and gate and size < gate:
            chip = f"{_fmt_k(gate - size)} left"
        elif st == "go" and size is not None and gate:
            chip = "Ready"
        elif st == "core-owns":
            chip = "core owns"
        elif st == "no-agent":
            chip = "core"
        elif st == "cooldown":
            chip = "cooldown"
        elif st == "locked":
            chip = "locked"
        elif st == "cold-cache":
            chip = "cache cold"
        else:
            chip = "idle-compact"
        panel = _toast_panel(sid, exact=exact, tail=ti)
        return {"chip": chip, "panel": panel, "bar": _bar_numbers(sid, exact=exact, tail=ti)}
    except Exception as exc:
        return {"chip": "idle-compact", "panel": f"idle-compact: status failed ({exc})"}


_TAIL_CACHE: dict[str, tuple[float, dict]] = {}
_TAIL_CACHE_TTL = 300.0  # сек: режим хвоста не меняется от хода к ходу


def _tail_info(session_id: str | None = None, live: bool = True,
               comp=None) -> dict | None:
    """Режим хвоста и что останется после сжатия — для панели и тоста.

    Режим читается с ЖИВОГО движка (``comp.tail_mode``): конфиг может
    говорить одно, а движок считать по другому, если не пробросил ручку.
    ``live=False`` — дешёвый путь для пуша на каждом ходу: живой агент не
    ищется, берётся кэш прошлого клика, иначе считается по конфигу и
    помечается ``source='config'``, чтобы цифра не выдавалась за факт.

    Возвращает ``{mode, tail, summary, after, threshold, share, source}``
    или None, если хвост посчитать не из чего.
    """
    agent = None
    if comp is not None:
        pass
    elif session_id and live:
        try:
            found = _resident(session_id)
            if found:
                agent = found[0]
                comp = found[1]
        except Exception:
            comp = None
    elif session_id:
        hit = _TAIL_CACHE.get(session_id)
        if hit and time.time() - hit[0] < _TAIL_CACHE_TTL:
            return hit[1]
    try:
        cfg = _read_config()
    except Exception:
        cfg = None
    cfg = cfg or {}
    comp_cfg = cfg.get("compression") or {}
    window = int(getattr(comp, "context_length", 0) or 0)
    if not window and session_id:
        try:
            row = _session_row(session_id)
            model = (row or {}).get("model") or ""
            window = int(_cached_window(model) or 0) if model else 0
        except Exception:
            window = 0

    mode = str(getattr(comp, "tail_mode", "") or "").strip().lower() if comp is not None else ""
    tail = int(getattr(comp, "tail_token_budget", 0) or 0) if comp is not None else 0
    summary = int(getattr(comp, "max_summary_tokens", 0) or 0) if comp is not None else 0
    thr = int(getattr(comp, "threshold_tokens", 0) or 0) if comp is not None else 0
    source = "engine" if mode and tail else "config"

    if source == "config":
        mode = str(comp_cfg.get("tail_mode") or "lean").strip().lower()
        if mode not in ("legacy", "lean"):
            mode = "lean"
        try:
            thr = thr or int(_live_threshold(window or None, cfg) or 0)
        except Exception:
            thr = thr or 0
        if mode == "legacy":
            try:
                ratio = float(comp_cfg.get("target_ratio") or 0.2)
            except Exception:
                ratio = 0.2
            tail = int(thr * ratio) if thr else 0
        else:
            try:
                from agent.context_compressor_tail import lean_tail_budget

                tail = int(lean_tail_budget(window, thr)) if window and thr else 0
            except Exception:
                tail = 0
        if window:
            summary = min(int(window * 0.05), 10_000)
    if not tail:
        return None
    try:
        ratio, _base = _gate_ratio(session_id, cfg)
    except Exception:
        ratio = DEFAULT_GATE_RATIO
    share = int(ratio * thr) if thr else 0
    gate = 0
    gate_source = "config"
    last = 0
    if comp is not None:
        try:
            gate = int(_compaction_floor(comp, session_id, _floor_messages(comp, session_id or "")) or 0)
        except Exception:
            gate = 0
        if gate:
            gate_source = "engine"
        try:
            last = int(getattr(comp, "last_compression_rough_tokens", 0) or 0)
        except Exception:
            last = 0
    if not last and session_id:
        last = _known_last(session_id) or 0
    if not gate:
        # Без живого движка голова неизвестна: пол считаем по хвосту и
        # саммари плюс anti-thrash из записи на диске, и помечаем источник.
        gate = max(share, int(RESULT_FACTOR * (tail + summary)))
        if last and thr:
            try:
                tr = float(comp_cfg.get("target_ratio") or 0.2)
            except Exception:
                tr = 0.2
            gate = max(gate, last + int(thr * tr))
    try:
        tr = float(comp_cfg.get("target_ratio") or 0.2)
    except Exception:
        tr = 0.2
    target_tokens = int(thr * tr) if thr else 0
    state = _compaction_state(session_id, comp=comp, agent=agent,
                              size=None, floor=gate or None)
    info = {
        "mode": mode,
        "tail": tail,
        "summary": summary,
        "after": tail + summary,
        "threshold": thr,
        "share": share,
        "gate": gate,
        "gate_source": gate_source,
        "last": last,
        "target": target_tokens,
        "source": source,
        "state": state.get("state") or "",
        "reason": state.get("reason") or "",
    }
    if source == "engine" and session_id:
        _TAIL_CACHE[session_id] = (time.time(), info)
    return info


def _cmd_status(raw_args: str = "", session_id: str | None = None, _exact_size: int | None = None) -> str:
    """Хендлер ``/idle-compact``: панель статуса. Строго read-only.

    Порядок — от полезного к служебному: деньги → разбивка → контекст
    и порог → наблюдение → диагностика (только ``/idle-compact debug``).
    Нет данных — нет строки: «unknown» не показываем.
    """
    if str(raw_args or "").strip().lower() == "debug":
        return _cmd_debug(session_id=session_id)
    lines = [f"idle-compact {_STATUS_VERSION}"]
    stats = _ledger_stats()
    if stats is None or stats["events"] <= 0:
        lines.append("compactions counted: 0")
    else:
        money = f"saved: {_fmt_money(stats['net'])}"
        if stats["base"] > 0:
            pct = int(round(100 * stats["net"] / stats["base"]))
            money += f" — that's {pct}% of costs without the plugin"
        lines.append(money)
        brk = f"paid off {stats['plus_n']} · wasted {stats['waste_n']}"
        if stats["unmeasured_n"] > 0:
            brk += f" · {stats['unmeasured_n']} more not counted (cost not saved)"
        lines.append(brk)
        if stats["last_ts"] > 0:
            lines.append(f"last compaction: {_fmt_ts(stats['last_ts'])}")
    ti = _tail_info(session_id)
    size = _panel_context(session_id, exact=_exact_size)
    gate = int((ti or {}).get("gate") or 0) or None
    if size is not None:
        src = "core count" if _exact_size else "provider usage"
        ctx = f"current context: {_fmt_k(size)} ({src})"
        if gate:
            if size >= gate:
                ctx += f" · over the limit ({_fmt_k(gate)})"
            else:
                ctx += f" · {_fmt_k(gate - size)} left before compaction (limit {_fmt_k(gate)})"
        lines.append(ctx)
    if ti:
        rule = ("threshold × target_ratio" if ti["mode"] == "legacy"
                else "2.5% of window, 10–25k")
        lines.append(
            f"tail: {ti['mode']} · {_fmt_k(ti['tail'])} kept verbatim + summary "
            f"≤{_fmt_k(ti['summary'])} → {_fmt_k(ti['after'])} after compaction "
            f"(rule: {rule}; source: {ti['source']})"
        )
    if gate and ti and ti.get("threshold"):
        note = ""
        if ti.get("last"):
            note = (f" — anti-thrash: last compaction {_fmt_k(ti['last'])} "
                    f"+ target {_fmt_k(ti.get('target') or 0)}")
        if ti.get("share") and gate > ti["share"]:
            extra = f"3× result floor (share would be {_fmt_k(ti['share'])})"
            note = f" — raised by {extra}" if not note else f"{note}; raised by {extra}"
        lines.append(
            f"background: fires between {_fmt_k(gate)} and {_fmt_k(ti['threshold'])} "
            f"while idle{note}"
        )
    if ti and ti.get("state") and ti["state"] != "go":
        lines.append(f"state: {ti['state']} — {ti.get('reason') or ''}".rstrip(" —"))
    watch = _panel_watch(session_id)
    if watch:
        lines.append(watch)
    if stats is not None and stats["waste_n"] > 0:
        lines.append("“wasted” = did not pay off (usually: you came back before the cache died)")
    return "\n".join(lines)


def _fmt_ts(ts: float) -> str:
    try:
        from datetime import datetime

        return datetime.fromtimestamp(float(ts)).strftime("%d.%m %H:%M")
    except Exception:
        return "?"


def _fmt_dur(seconds: float) -> str:
    """Остаток таймера человеческим: ~8m / ~40s."""
    try:
        s = max(0, int(seconds))
    except Exception:
        return ""
    if s >= 90:
        return f"~{round(s / 60)}m"
    return f"~{s}s"


def _bar_numbers(session_id: str | None, exact: int | None = None,
                 tail: dict | None = None) -> dict | None:
    """Цифры шкалы чипа: {used, idle_gate, threshold} + режим хвоста.

    Шкала — от 0 до порога ядра (не до окна: окно показывает сам Hermes).
    JS только рисует, не считает. ``tail`` — готовый результат
    ``_tail_info``, чтобы опрос не искал живой агент второй раз.
    """
    if not session_id:
        return None
    try:
        ti = tail if tail is not None else _tail_info(session_id)
        size = _panel_context(session_id, exact=exact)
        gate = int((ti or {}).get("gate") or 0) or None
        if size is None or not gate:
            return None
        cfg = _read_config()
        model = ""
        try:
            row = _session_row(session_id)
            model = (row or {}).get("model") or ""
        except Exception:
            model = ""
        window = _cached_window(model) if model else 0
        thr = _live_threshold(window, cfg) if window > 0 else None
        if not thr:
            return None
        out = {"used": int(size), "idle_gate": int(gate), "threshold": int(thr)}
        try:
            from . import savings

            saved_me, n_me, saved_all, n_all = savings.ledger_totals(session_id)
            out.update({
                "saved_session": round(saved_me, 2), "n_session": int(n_me),
                "saved_total": round(saved_all, 2), "n_total": int(n_all),
            })
        except Exception:
            pass
        if ti:
            out.update({
                "tail_mode": ti["mode"],
                "tail": int(ti["tail"]),
                "after": int(ti["after"]),
                "tail_source": ti["source"],
                "gate_source": ti.get("gate_source") or ti["source"],
                "last": int(ti.get("last") or 0),
                "state": ti.get("state") or "",
                "reason": ti.get("reason") or "",
            })
        return out
    except Exception:
        return None


def _toast_panel(session_id: str | None, exact: int | None = None,
                 tail: dict | None = None) -> str:
    """Короткая панель тоста: состояние, режим хвоста, деньги.

    Контекст в цифрах не показываем: его показывает сам Hermes.
    ``tail`` — готовый результат ``_tail_info`` (не искать агент второй раз).
    """
    try:
        state = "No measurements yet"
        size = _panel_context(session_id, exact=exact)
        ti = tail if tail is not None else _tail_info(session_id)
        gate = int((ti or {}).get("gate") or 0) or None
        st = (ti or {}).get("state") or ""
        reason = (ti or {}).get("reason") or ""
        if size is not None:
            if st == "core-owns":
                state = f"Core owns it — {reason}"
            elif gate and size < gate:
                # Порог не пройден — ближайшая причина, даже если агента нет.
                state = f"Below gate — won't touch (need {_fmt_k(gate - size)} more)"
            elif st == "no-agent":
                state = "No live agent — cannot compact this chat"
            elif st == "cooldown":
                state = "Cooldown after a failed attempt"
            elif st == "locked":
                state = "Locked by another worker"
            elif st == "cold-cache":
                state = "Prompt cache is cold — the core will compact"
            elif gate:
                when = ""
                try:
                    entry = (_load_pending() or {}).get(session_id or "") or {}
                    left = float(entry.get("deadline") or 0) - time.time()
                    if left > 0:
                        when = f" after {_fmt_dur(left)} idle"
                except Exception:
                    when = ""
                state = f"Will compact{when} while idle" if when else "Will compact while idle"
        stats = _ledger_stats()
        money = ""
        if stats is not None and stats["events"] > 0:
            money = f"saved: {_fmt_money(stats['net'])}"
            if stats["base"] > 0:
                pct = int(round(100 * stats["net"] / stats["base"]))
                money += f" — that's {pct}%"
            money += f" · paid {stats['plus_n']} · wasted {stats['waste_n']}"
            if stats["unmeasured_n"] > 0:
                money += f" · {stats['unmeasured_n']} uncounted"
        lines = [state]
        if ti:
            row = (f"tail: {ti['mode']} · {_fmt_k(ti['tail'])} kept verbatim → "
                   f"{_fmt_k(ti['after'])} after compaction")
            if gate:
                row += f" · gate {_fmt_k(gate)} of {_fmt_k(ti['threshold'])}"
            lines.append(row)
        if money:
            lines.append(money)
        return "\n".join(lines)
    except Exception as exc:
        return f"idle-compact: status failed ({exc})"


def _panel_context(session_id: str | None, exact: int | None = None,
                   comp=None) -> int | None:
    """Текущий размер для панели. Порог — только из ``_tail_info``.

    Размер — максимум из замера usage и оценки ядра по истории: решение о
    сжатии (_fire, _do_compress) идёт по ``max(api_size, estimate)``, поэтому
    один только usage занижал панель на сотню тысяч токенов (скрин 09.12:
    чип 120K против 322.7k в баре приложения).
    """
    if not session_id:
        return None
    if exact:
        size, seen = exact, time.time()
    else:
        size, seen = _cached_usage_entry(session_id)
    if comp is not None:
        try:
            est = _estimate_history(comp, session_id)
            if est and int(est) > int(size or 0):
                size, seen = int(est), time.time()  # оценка посчитана сейчас
        except Exception:
            pass
    size = _apply_core_size(session_id, size or 0, seen)
    return size if size and size > 0 else None


def _panel_watch(session_id: str | None) -> str:
    """Строка наблюдения: для своей сессии — персонально, иначе — счётчик."""
    try:
        live, _total = _pending_live()
    except Exception:
        return ""
    if session_id:
        if session_id in live:
            return "this chat: will compact while idle"
        return "this chat: will not compact while idle"
    if live:
        return f"waiting for idle: {len(live)}"
    return ""


def _cmd_debug(session_id: str | None = None) -> str:
    """``/idle-compact debug``: внутренности для разбора полётов."""
    lines = [f"idle-compact {_STATUS_VERSION} · debug"]
    try:
        engine = "on" if _WARM_ENGINE is not None else "off"
    except Exception:
        engine = "?"
    try:
        with _timers_lock:
            timers = len(_timers)
    except Exception:
        timers = "?"
    lines.append(f"warm compaction: {engine} · process timers: {timers} (pid {os.getpid()})")
    try:
        cfg = _read_config()
        ratio, base = _gate_ratio(session_id, cfg)
    except Exception:
        ratio, base, cfg = DEFAULT_GATE_RATIO, "threshold", None
    model, window = "", 0
    if session_id:
        try:
            row = _session_row(session_id)
            model = (row or {}).get("model") or ""
        except Exception:
            model = ""
        if model:
            window = _cached_window(model)
    ti = _tail_info(session_id)
    _size = _panel_context(session_id)
    gate = int((ti or {}).get("gate") or 0) or None
    lines.append(
        f"gate: share {ratio:g} × {base} · window {model or '?'}={window or '?'} (cache) · "
        f"tokens {gate if gate else '?'}"
    )
    if ti:
        lines.append(
            f"tail: {ti['mode']} · budget {ti['tail']} · summary {ti['summary']} · "
            f"after {ti['after']} · source {ti['source']}"
        )
    stats = _ledger_stats()
    if stats is None:
        lines.append("ledger: unreadable")
    else:
        lines.append(
            f"verdicts: cold {stats['cold_n']} · warm {stats['warm_n']}"
        )
        lines.append(
            f"exact money: +${stats['plus']:.5f} ${stats['waste']:.5f} = "
            f"${stats['net']:+.5f} · baseline ${stats['base']:.5f}"
        )
        if stats["unmeasured_n"] > 0 or stats["legacy_n"] > 0:
            lines.append(
                f"out of count: no cost {stats['unmeasured_n']} · "
                f"old formula {stats['legacy_n']}"
            )
    return "\n".join(lines)


def _plugin_version() -> str:
    """Версия из plugin.yaml — единственное место, где она задана."""
    try:
        data = _read_yaml_file(Path(__file__).with_name("plugin.yaml")) or {}
        return str(data.get("version") or "?")
    except Exception:
        return "?"


def register(ctx) -> None:
    """Точка входа плагина: движок, хук конца хода и хук захвата запроса."""
    # Повторная загрузка плагина не должна оставлять таймеры прошлого экземпляра.
    try:
        _reset_scheduler()
    except Exception:
        logger.exception("idle-compact: scheduler reset failed")
    # Свой контекст-движок: штатный компрессор + warm-путь суммирования.
    # Если не удастся зарегистрировать — плагин продолжит работать как раньше (aux-путь).
    global _WARM_ENGINE, _STATUS_VERSION
    try:
        from .warm_engine import IdleWarmCompressor, signature_ok

        ok, why = signature_ok()
        if not ok:
            logger.warning("idle-compact: warm-движок отключён — %s", why)
        else:
            EngineClass = IdleWarmCompressor.build()
            # Цель и порог — из config.yaml: update_model() их не трогает,
            # поэтому дефолты конструктора (0.5/0.2) остались бы навсегда.
            eng_kwargs: dict = {"model": ""}
            try:
                _comp = (_read_config() or {}).get("compression") or {}
                if _comp.get("target_ratio") is not None:
                    eng_kwargs["summary_target_ratio"] = float(_comp["target_ratio"])
                if _comp.get("threshold") is not None and _comp.get("threshold_tokens") is None:
                    _frac = float(_comp["threshold"])
                    if _frac <= 1:
                        eng_kwargs["threshold_percent"] = _frac
                if _comp.get("threshold_tokens") is not None:
                    eng_kwargs["threshold_tokens_cap"] = int(_comp["threshold_tokens"])
                if _comp.get("tail_mode") is not None:
                    _tm = str(_comp["tail_mode"]).strip().lower()
                    if _tm in ("legacy", "lean"):
                        eng_kwargs["tail_mode"] = _tm
            except Exception:
                logger.debug("idle-compact: engine config unreadable, defaults", exc_info=True)
            engine = EngineClass(**eng_kwargs)
            if ctx.register_context_engine(engine) is not None:
                _WARM_ENGINE = engine
                logger.info("idle-compact: зарегистрирован свой контекст-движок (штатный компрессор + warm)")
            else:
                logger.warning("idle-compact: ядро не приняло контекст-движок — warm отключён")
    except Exception:
        logger.exception("idle-compact: регистрация warm-движка не удалась")

    try:
        from . import savings

        ctx.register_hook("pre_api_request", _on_pre_api_request)
        ctx.register_middleware("llm_execution", _on_llm_execution)
    except Exception:
        logger.exception("idle-compact: не удалось подписаться на захват запроса")

    ctx.register_hook("on_session_end", _on_session_end)
    ctx.register_hook("post_api_request", _on_post_api)
    ctx.register_hook("post_compaction", _on_post_compaction)
    try:
        from . import savings
        ctx.register_hook("post_api_request", savings.on_post_api_request)
    except Exception:
        logger.exception("idle-compact: savings hooks not registered")
    try:
        _STATUS_VERSION = str(getattr(getattr(ctx, "manifest", None), "version", "?") or "?")
        reg_cmd = getattr(ctx, "register_command", None)
        if callable(reg_cmd):
            reg_cmd("idle-compact", _cmd_status,
                    description="idle-compact: plugin status (read-only)")
    except Exception:
        logger.debug("idle-compact: command registration skipped", exc_info=True)
    try:
        reg_rpc = getattr(ctx, "register_rpc", None)
        if callable(reg_rpc):
            reg_rpc("status", _rpc_status)
    except Exception:
        logger.debug("idle-compact: rpc registration skipped", exc_info=True)
    logger.info(
        "idle-compact %s loaded: DRY_RUN=%s WRITE_ENABLED=%s gate=live-per-fire",
        _plugin_version(), DRY_RUN, WRITE_ENABLED,
    )
    try:
        _eng = (((_read_config() or {}).get("context") or {}).get("engine", ""))
        if str(_eng or "").strip().lower() not in ("idle_warm", "idle-warm"):
            logger.warning(
                "idle-compact: context.engine=%r — фон жмёт холодным aux без кеша; "
                "для тёплых саммари: hermes config set context.engine idle_warm",
                _eng or "compressor",
            )
    except Exception:
        pass
    try:
        _boot_async()
    except Exception:
        logger.exception("idle-compact: boot failed")


def unregister(ctx) -> None:
    with _timers_lock:
        for t in _timers.values():
            try:
                t.cancel()
            except Exception:
                pass
        _timers.clear()
    logger.info("idle-compact unloaded, timers cancelled")
