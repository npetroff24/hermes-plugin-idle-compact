"""Единственное место, где заданы временные константы плагина.

Здесь и только здесь хранятся числа, отвечающие на вопрос «сколько живёт»:
запас до истечения кеша, срок хранения захвата запроса, таймаут HTTP,
сторожевой пол для восстановления дедлайнов. Остальные файлы плагина берут
значения отсюда и литералов не содержат — иначе цифры разъезжаются, и
вердикт «кеш был бы тёплым» начинает врать.

Таблица TTL по моделям живёт отдельно, в ``model_ttl.py``: это данные
провайдеров, а не политика плагина. Здесь — только вычисления над ними.
"""

from __future__ import annotations

from .model_ttl import DEFAULT_TTL_SECONDS, TTL_BY_MODEL_SUBSTR, ttl_for_model

__all__ = [
    "AGENT_CACHE_IDLE_TTL_DEFAULT_S",
    "CORE_COMMIT_MARGIN_S",
    "CORE_COMPACTION_TTL_S",
    "DEFAULT_TTL_SECONDS",
    "MIN_DELAY_S",
    "REQUEST_TIMEOUT_S",
    "SCHEDULE_MARGIN_S",
    "TTL_BY_MODEL_SUBSTR",
    "WATCHDOG_MIN_GRACE_S",
    "arm_window_for",
    "capture_max_age_for",
    "schedule_delay_for",
    "ttl_for",
    "watchdog_grace",
]

# Таймаут одного запроса суммаризации, секунды. Живое сжатие длится дольше
# дефолтных 5 с httpx, но не бесконечно.
REQUEST_TIMEOUT_S = 300.0

# Дефолт TTL выселения агента из кеша гейтвея — agent.agent_cache.idle_ttl_secs.
# Совпадает с ядровым _AGENT_CACHE_IDLE_TTL_SECS; читать приватную константу
# ядра плагину нельзя, поэтому значение задано здесь.
AGENT_CACHE_IDLE_TTL_DEFAULT_S = 3600.0

# Минимальный сторожевой запас при восстановлении/перепроверке дедлайнов:
# дедлайн, просроченный сильнее, не воскрешаем — кеш всё равно мёртв.
WATCHDOG_MIN_GRACE_S = 3600.0


# Сколько секунд помним ядерное сжатие сессии (guard от двойного сжатия).
# Таймеры живут до ~1 ч (deepseek: min(5100, выселение 3600) − 30 с),
# запас четырёхкратный.
CORE_COMPACTION_TTL_S = 4 * 3600.0


def ttl_for(model: str) -> int:
    """TTL prompt-cache модели, секунды."""
    return ttl_for_model(model)


def arm_window_for(model: str) -> float:
    """Сколько секунд захват годен для тёплого повтора.

    Ровно срок жизни кеша: пока префикс у провайдера тот же, повтор осмыслен.
    Запас до смерти кеша — не здесь, а в ``schedule_delay_for``: два запаса
    (доля TTL и абсолютные секунды) означали одно и то же и на коротких TTL
    убивали копию раньше выстрела.
    """
    return float(ttl_for_model(model))


def capture_max_age_for(model: str) -> float:
    """Сколько секунд хранить захват запроса: дольше кеша он бесполезен."""
    return float(ttl_for_model(model))


#: Запас таймера до смерти кеша, секунды: выстрел идёт за SCHEDULE_MARGIN_S
#: до истечения TTL. Абсолютный запас, а не доля: важен момент ПРИХОДА
#: replay-запроса (lookup кеша), а не финиш всего сжатия — 30 с покрывают
#: джиттер планировщика и сеть, а на коротких TTL не вырождаются в рулетку.
SCHEDULE_MARGIN_S = 30.0

#: Запас до конца окна кеша ядра: ядро почистит историю в первый служебный тик
#: после истечения окна, и наша работа обязана быть закоммичена до этого.
#: Это длительность саммари (по леджеру 15–150 с) плюс джиттер тика.
CORE_COMMIT_MARGIN_S = 180.0

#: Минимальная пауза: ниже некуда — бессмысленно ставить таймер раньше.
MIN_DELAY_S = 60.0


def schedule_delay_for(model: str, evict_ttl: float, window_s: float | None = None) -> float:
    """Пауза до фонового сжатия: самый ранний из трёх сроков минус его запас.

    ``window_s`` — сколько осталось до конца окна кеша по часам ядра. Именно
    ядро ломает префикс своей чисткой tool-выхлопа, поэтому до его тика нужен
    запас на сам коммит. Смерть кеша у провайдера и выселение агента — не
    события ядра: там достаточно 30 с, чтобы повторный запрос ушёл вовремя.
    """
    limits = [
        float(ttl_for_model(model)) - SCHEDULE_MARGIN_S,
        float(evict_ttl) - SCHEDULE_MARGIN_S,
    ]
    if window_s is not None and window_s > 0:
        limits.append(float(window_s) - CORE_COMMIT_MARGIN_S)
    return max(MIN_DELAY_S, min(limits))


def watchdog_grace(delay: float) -> float:
    """Допустимое опоздание дедлайна: двойная пауза, но не меньше пола."""
    return max(float(delay) * 2.0, WATCHDOG_MIN_GRACE_S)
