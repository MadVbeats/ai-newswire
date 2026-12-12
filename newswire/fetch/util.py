from __future__ import annotations

import time
from typing import Any

from ..dedup import item_uid
from ..models import Item

CYRILLIC = "абвгдеёжзийклмнопрстуфхцчшщъыьэюя"


def detect_lang(text: str) -> str:
    sample = (text or "").lower()[:400]
    if not sample:
        return "und"
    cyr = sum(1 for ch in sample if ch in CYRILLIC)
    lat = sum(1 for ch in sample if "a" <= ch <= "z")
    if cyr > lat and cyr > 5:
        return "ru"
    if lat > 5:
        return "en"
    return "und"


def new_item(
    *,
    url: str,
    title: str,
    kind: str,
    source: dict[str, Any],
    now: float | None = None,
    excerpt: str = "",
    body: str = "",
    tags: list[str] | None = None,
    published_at: float | None = None,
    engagement: dict[str, float] | None = None,
    image: str = "",
    video: str = "",
    author: str = "",
    lang: str | None = None,
) -> Item | None:
    """Собирает Item со стабильным uid; возвращает None для мусора без заголовка/ссылки."""
    title = (title or "").strip()
    url = (url or "").strip()
    if not title or not url.startswith("http"):
        return None
    now = now or time.time()
    return Item(
        uid=item_uid(url),
        url=url,
        title=title,
        excerpt=excerpt.strip(),
        body=body,
        image=image,
        video=video,
        kind=kind,
        source_id=str(source.get("id", kind)),
        source_name=str(source.get("name", source.get("id", kind))),
        weight=float(source.get("weight", 1.0)),
        official=bool(source.get("official", False)),
        lang=lang or detect_lang(f"{title} {excerpt}"),
        author=author,
        tags=tags or [],
        engagement=engagement or {},
        published_at=published_at or 0.0,
        fetched_at=now,
    )
