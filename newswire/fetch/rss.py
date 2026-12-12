from __future__ import annotations

import calendar
import logging
import time
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import feedparser
import httpx

from ..textutil import clean_title, strip_tags, truncate
from .util import new_item

log = logging.getLogger("newswire.fetch.rss")


def _entry_time(entry: Any) -> float:
    for key in ("published_parsed", "updated_parsed", "created_parsed"):
        value = getattr(entry, key, None) or entry.get(key)
        if value:
            try:
                return float(calendar.timegm(value))
            except (TypeError, ValueError, OverflowError):
                continue
    return time.time()


def _entry_image(entry: Any) -> str:
    for media in getattr(entry, "media_content", []) or []:
        url = media.get("url") if isinstance(media, dict) else None
        if url and str(url).startswith("http"):
            return url
    for enclosure in entry.get("enclosures", []) or []:
        href = getattr(enclosure, "href", None) or (enclosure.get("href") if isinstance(enclosure, dict) else None)
        ctype = getattr(enclosure, "type", "") or ""
        if href and str(href).startswith("http") and "image" in str(ctype):
            return str(href)
    image = entry.get("image")
    if isinstance(image, dict) and image.get("href", "").startswith("http"):
        return image["href"]
    return ""


def _entry_video(entry: Any) -> str:
    """Прямая ссылка на ролик из фида: media:content с video/* или enclosure-видео."""
    for media in getattr(entry, "media_content", []) or []:
        if not isinstance(media, dict):
            continue
        href = str(media.get("url", ""))
        ctype = str(media.get("type", ""))
        medium = str(media.get("medium", ""))
        if href.startswith("http") and (ctype.startswith("video/") or medium == "video"):
            return href
    for enclosure in entry.get("enclosures", []) or []:
        href = getattr(enclosure, "href", None) or (enclosure.get("href") if isinstance(enclosure, dict) else None)
        ctype = str(getattr(enclosure, "type", "") or "")
        if href and str(href).startswith("http") and ctype.startswith("video/"):
            return str(href)
    return ""


def _absolutize(base: str, href: str) -> str:
    if href.startswith("http"):
        return href
    parts = urlsplit(base)
    return urlunsplit((parts.scheme, parts.netloc, href, "", ""))


def fetch_rss(client: httpx.Client, source: dict[str, Any], now: float | None = None) -> list[Any]:
    """Один RSS/Atom фид -> список Item. Ошибка одного фида не роняет запуск."""
    now = now or time.time()
    url = source.get("url", "")
    try:
        resp = client.get(url, timeout=float(source.get("timeout", 20)))
        feed = feedparser.parse(resp.content)
    except (httpx.HTTPError, OSError) as feed_exc:  # noqa: BLE001
        log.warning("rss %s: %s", source.get("id"), feed_exc)
        return []
    if not feed.entries:
        log.info("rss %s: 0 записей (возможно фид переехал)", source.get("id"))
        return []

    items = []
    limit = int(source.get("max_items", 40))
    for entry in feed.entries[: limit * 2]:
        link = (entry.get("link") or "").strip()
        if not link:
            continue
        if not link.startswith("http"):
            link = _absolutize(url, link)
        raw_summary = entry.get("summary") or entry.get("description") or ""
        excerpt = truncate(strip_tags(raw_summary), 700)
        tags = [t.get("term", "") for t in entry.get("tags", []) if isinstance(t, dict)]
        author = entry.get("author") or (entry.get("author_detail") or {}).get("name") or ""
        item = new_item(
            url=link,
            title=clean_title(entry.get("title", "")),
            kind="rss",
            source=source,
            now=now,
            excerpt=excerpt,
            tags=[tag for tag in tags if tag][:8],
            published_at=_entry_time(entry),
            image=_entry_image(entry),
            video=_entry_video(entry),
            author=str(author or ""),
            lang=source.get("lang"),
        )
        if item:
            items.append(item)
        if len(items) >= limit:
            break
    return items
