from __future__ import annotations

import logging
import time
from pathlib import Path
from typing import Any

from .config import REPO_ROOT
from .llm import Gemini
from .media import Media, pick_media
from .models import Item, Post
from .state import State
from .telegram_api import Telegram

log = logging.getLogger("newswire.publish")


def media_dir(settings: Any) -> Path:
    configured = settings.env.get("MEDIA_DIR") if hasattr(settings, "env") else None
    return Path(configured) if configured else REPO_ROOT / "media"


def prepare_media(item: Item, cfg: dict[str, Any], llm: Gemini | None, settings: Any) -> Media:
    """Выбирает обложку поста: видео из источника > фото из источника > генерация > ничего."""
    if not cfg.get("attach_media", True):
        return Media(note="медиа выключено в конфиге")
    return pick_media(item, cfg, llm=llm, out_dir=media_dir(settings))


def publish_one(
    tg: Telegram,
    state: State,
    item: Item,
    post: Post,
    *,
    chat_id: str,
    media: Media | None = None,
    now: float,
) -> int:
    """Отправляет пост и обновляет счётчики. Исключение выпадает наружу — запуск его увидит."""
    message_id = tg.send(chat_id, post.text, media=media, preview=not (media and media.used))
    record: dict[str, Any] = {
        "uid": item.uid,
        "url": item.url,
        "title": (post.title or item.title)[:240],
        "source": item.source_name or item.source_id,
        "score": post.score or item.score or 0,
        "category": item.category,
        "media": media.kind if media and media.used else "text",
        "media_note": (media.note if media else "")[:160],
        "message_id": message_id,
        "ts": now,
    }
    state.data["published"].append(record)
    state.data["published"] = state.data["published"][-1000:]
    state.data["last_publish_ts"] = now
    counters = state.data["counters"]
    counters["published_today"] = int(counters.get("published_today", 0)) + 1
    cluster = state.clusters.get(item.cluster) or state.clusters.get(item.uid)
    if cluster:
        cluster["published"] = True
    log.info("опубликовано (%s): %s", record["media"], record["title"])
    return message_id


def prune_media(keep_days: float = 3.0) -> int:
    """Удалённые и загруженные картинки копятся гигабайтами — чистим старые файлы."""
    folder = REPO_ROOT / "media"
    if not folder.exists():
        return 0
    cutoff = time.time() - keep_days * 86400
    removed = 0
    for path in folder.iterdir():
        if path.is_file() and path.stat().st_mtime < cutoff:
            try:
                path.unlink()
                removed += 1
            except OSError:
                pass
    if removed:
        log.info("медиа: удалено старых файлов %d", removed)
    return removed


def alert(tg: Telegram | None, admin_chat: str, text: str) -> None:
    """Служебное сообщение владельцу канала. Молчит, если ADMIN_CHAT_ID не настроен."""
    if not tg or not admin_chat:
        log.info("alert (без адресата): %s", text)
        return
    try:
        tg.send(admin_chat, text[:4096], preview=False)
    except Exception as exc:  # noqa: BLE001 — алерт не должен ронять запуск
        log.warning("не удалось отправить алерт: %s", exc)
