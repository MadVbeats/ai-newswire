from __future__ import annotations

import logging
from typing import Any

import httpx

from .models import Item, Post
from .net import request_bytes
from .state import State
from .telegram_api import Telegram

log = logging.getLogger("newswire.publish")


def resolve_photo(client: httpx.Client, post: Post, cfg: dict[str, Any]) -> tuple[str, bytes, str] | None:
    """Telegram сам не всегда успевает забрать картинку по ссылке — качаем байты сами."""
    if not cfg.get("attach_images", True) or not post.image:
        return None
    got = request_bytes(client, post.image, max_bytes=int(cfg.get("image_max_bytes", 2_500_000)))
    if not got:
        return None
    data, ctype = got
    if not ctype.startswith("image/") or ctype == "image/svg+xml" or len(data) < 800:
        return None
    ext = {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp", "image/gif": "gif"}.get(ctype, "jpg")
    return (f"cover.{ext}", data, ctype)


def publish_one(
    tg: Telegram,
    state: State,
    item: Item,
    post: Post,
    *,
    chat_id: str,
    photo: tuple[str, bytes, str] | None,
    now: float,
) -> int:
    """Отправляет пост и обновляет счётчики. Исключение выпадает наружу — запуск его увидит."""
    message_id = tg.send(chat_id, post.text, photo=photo, preview=photo is None)
    record: dict[str, Any] = {
        "uid": item.uid,
        "url": item.url,
        "title": (post.title or item.title)[:240],
        "source": item.source_name or item.source_id,
        "score": post.score or item.score or 0,
        "category": item.category,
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
    log.info("опубликовано: %s", record["title"])
    return message_id


def alert(tg: Telegram | None, admin_chat: str, text: str) -> None:
    """Служебное сообщение владельцу канала. Молчит, если ADMIN_CHAT_ID не настроен."""
    if not tg or not admin_chat:
        log.info("alert (без адресата): %s", text)
        return
    try:
        tg.send(admin_chat, text[:4096], preview=False)
    except Exception as exc:  # noqa: BLE001 — алерт не должен ронять запуск
        log.warning("не удалось отправить алерт: %s", exc)
