from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any


@dataclass
class Item:
    """Одна тема на входе пайплайна: от источника до готового поста."""

    uid: str
    url: str
    title: str
    excerpt: str = ""
    body: str = ""
    image: str = ""
    video: str = ""
    kind: str = "rss"
    source_id: str = ""
    source_name: str = ""
    weight: float = 1.0
    official: bool = False
    lang: str = "en"
    author: str = ""
    tags: list[str] = field(default_factory=list)
    engagement: dict[str, float] = field(default_factory=dict)
    published_at: float = 0.0
    fetched_at: float = 0.0
    # поля, которые заполняет пайплайн
    cluster: str = ""
    cluster_size: int = 1
    score: int | None = None
    category: str = "other"
    why: str = ""
    novel: bool = True
    heuristic: float = 0.0

    def age_hours(self, now: float) -> float:
        ts = self.published_at or self.fetched_at
        if not ts:
            return 0.0
        return max(0.0, (now - ts) / 3600.0)

    def haystack(self) -> str:
        return " ".join([self.title, self.excerpt, self.body[:800], " ".join(self.tags)]).lower()

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Item:
        known = set(cls.__dataclass_fields__)
        return cls(**{k: v for k, v in data.items() if k in known})


@dataclass
class Post:
    """Отформатированный пост, готовый к отправке в Telegram."""

    uid: str
    url: str
    title: str
    text: str
    category: str = "other"
    score: int = 0
    image: str = ""
    video: str = ""
    # что реально приложено к посту: "photo" | "video" | "" (текст без картинки)
    media_kind: str = ""
    # локальный файл (сгенерированный или скачанный) — приоритетнее удалённой ссылки
    media_path: str = ""
    media_note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def make_record(item: Item, message_id: int | None, ts: float) -> dict[str, Any]:
    """Сжатая запись о опубликованном посте для истории в state."""
    return {
        "uid": item.uid,
        "url": item.url,
        "title": item.title[:240],
        "source": item.source_name or item.source_id,
        "score": item.score or 0,
        "category": item.category,
        "message_id": message_id,
        "ts": ts,
    }
