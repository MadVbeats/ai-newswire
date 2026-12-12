from __future__ import annotations

import logging
import time
from typing import Any

from ..textutil import collapse_ws, truncate
from .util import new_item

log = logging.getLogger("newswire.fetch.telegram")


def fetch_telegram(
    client: Any, source: dict[str, Any], cursors: dict[str, float], now: float | None = None
) -> list[Any]:
    """Чужие Telegram-каналы через Telethon (личный аккаунт, не бот).

    `client` — уже подключённый telethon.TelegramClient. Курсор на канал хранится в state,
    чтобы при каждом запуске не перечитывать историю.
    """
    now = now or time.time()
    if client is None:
        log.info("telegram: нет TELEGRAM_SESSION — источники этого типа пропускаются")
        return []
    items = []
    for channel in source.get("channels", []):
        if not channel.get("enabled", True):
            continue
        username = str(channel.get("username", "")).lstrip("@")
        since = cursors.get(f"telegram:{username}", now - float(source.get("check_hours", 6)) * 3600)
        try:
            messages = list(client.iter_messages(username, limit=50))
        except Exception as exc:  # noqa: BLE001 — Telethon сыплет конкретными типами, нам всё равно жаловаться
            log.warning("telegram %s: %s", username, exc)
            continue
        newest = since
        for message in messages:
            ts = float(message.date.timestamp()) if message.date else now
            if ts <= since or message.text is None:
                continue
            text = collapse_ws(str(message.text))
            if len(text) < 60:
                continue
            link = f"https://t.me/{username}/{message.id}"
            merged = dict(channel)
            merged.setdefault("name", channel.get("name", username))
            item = new_item(
                url=link,
                title=truncate(text.split("\n")[0], 160),
                kind="telegram",
                source=merged,
                now=now,
                excerpt=truncate(text, 900),
                body=truncate(text, 3000),
                published_at=ts,
            )
            if item:
                item.tags.append(f"tg:{username}")
                items.append(item)
            newest = max(newest, ts)
        cursors[f"telegram:{username}"] = newest
    return items
