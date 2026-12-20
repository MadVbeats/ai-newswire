from __future__ import annotations

import logging
import re
import time
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

log = logging.getLogger("newswire.schedule")

_WINDOW_RE = re.compile(r"^\s*(\d{1,2}):(\d{2})\s*[-–]\s*(\d{1,2}):(\d{2})\s*$")


def tz(name: str) -> ZoneInfo:
    try:
        return ZoneInfo(name or "Europe/Moscow")
    except Exception:  # noqa: BLE001 — нет tzdata в окружении: работаем в UTC
        log.warning("tz %s недоступна, беру UTC", name)
        return ZoneInfo("UTC")


def local_now(tz_name: str) -> datetime:
    return datetime.now(tz(tz_name))


def day_key(tz_name: str, now_ts: float | None = None) -> str:
    dt = datetime.fromtimestamp(now_ts or time.time(), tz(tz_name))
    return dt.strftime("%Y-%m-%d")


def parse_windows(specs: list[str]) -> list[tuple[int, int, int, int]]:
    windows = []
    for spec in specs or []:
        match = _WINDOW_RE.match(str(spec))
        if not match:
            log.warning("не понял окно публикации %r", spec)
            continue
        h1, m1, h2, m2 = (int(g) for g in match.groups())
        windows.append((h1, m1, h2, m2))
    return windows


def in_window(dt: datetime, windows: list[tuple[int, int, int, int]]) -> bool:
    if not windows:
        return True
    minutes = dt.hour * 60 + dt.minute
    for h1, m1, h2, m2 in windows:
        start, end = h1 * 60 + m1, h2 * 60 + m2
        if start <= end and start <= minutes <= end:
            return True
        if start > end and (minutes >= start or minutes <= end):
            return True
    return False


def publish_allowed(
    state_data: dict[str, Any], cfg: dict[str, Any], now_ts: float, *, check_gap: bool = True
) -> tuple[bool, str]:
    """Можно ли слать пост прямо сейчас: окно по времени, дневной лимит, пауза между постами.

    check_gap=False используется для второго и последующего поста внутри одного запуска: иначе
    собственная только что отправленная запись блокировала бы max_per_run > 1.
    """
    windows = parse_windows(list(cfg.get("windows", [])))
    dt = datetime.fromtimestamp(now_ts, tz(str(cfg.get("tz", "Europe/Moscow"))))
    if not in_window(dt, windows):
        return False, f"вне окна публикации ({cfg.get('windows')})"
    counters = state_data.get("counters") or {}
    today = day_key(str(cfg.get("tz", "Europe/Moscow")), now_ts)
    published_today = int(counters.get("published_today", 0)) if counters.get("day") == today else 0
    if published_today >= int(cfg.get("daily_max", 6)):
        return False, f"дневной лимит {cfg.get('daily_max', 6)} исчерпан"
    gap = float(cfg.get("min_gap_minutes", 90)) * 60
    since = now_ts - float(state_data.get("last_publish_ts", 0) or 0)
    if check_gap and since < gap:
        # gap и since в секундах: без деления статус вводит в заблуждение («пауза 1242 мин» вместо 21)
        return False, f"пауза {int((gap - since) / 60)} мин до следующего поста"
    return True, "ok"


def next_slot_hint(cfg: dict[str, Any], now_ts: float) -> str:
    windows = parse_windows(list(cfg.get("windows", [])))
    if not windows:
        return "без ограничений"
    h1, m1 = windows[0][0], windows[0][1]
    return f"следующее окно с {h1:02d}:{m1:02d} МСК"
