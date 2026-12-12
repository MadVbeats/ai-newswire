from __future__ import annotations

import calendar
import logging
import time
from typing import Any

import httpx

from ..textutil import clean_title, collapse_ws, truncate
from .util import new_item

log = logging.getLogger("newswire.fetch.hf")


def fetch_daily_papers(client: httpx.Client, source: dict[str, Any], now: float | None = None) -> list[Any]:
    """Hugging Face Daily Papers — отборные статьи, уже отфильтрованные сообществом."""
    now = now or time.time()
    try:
        payload = client.get(source.get("url", "https://huggingface.co/api/daily_papers"), timeout=25).json()
    except (httpx.HTTPError, ValueError) as exc:
        log.warning("hf daily papers: %s", exc)
        return []
    items = []
    for entry in (payload or [])[: int(source.get("max_items", 30))]:
        paper = entry.get("paper") or {}
        pid = paper.get("id") or ""
        title = clean_title(paper.get("title") or entry.get("title") or "")
        item = new_item(
            url=f"https://huggingface.co/papers/{pid}" if pid else "",
            title=title,
            kind="hf_papers",
            source=source,
            now=now,
            excerpt=truncate(collapse_ws(paper.get("summary", "")), 900),
            body=truncate(collapse_ws(paper.get("summary", "")), 3000),
            published_at=_parse(entry.get("publishedAt") or paper.get("publishedAt")),
            engagement={"upvotes": float(paper.get("upvotes") or entry.get("upvotes") or 0)},
            image=f"https://huggingface.co{paper['thumbnail']}" if paper.get("thumbnail") else "",
        )
        if item:
            items.append(item)
    return items


def fetch_models(client: httpx.Client, source: dict[str, Any], now: float | None = None) -> list[Any]:
    """Трендовые модели на HF: новый чекпойнт иногда важнее любой новости."""
    now = now or time.time()
    params = {
        "sort": source.get("sort", "trendingScore"),
        "direction": -1,
        "limit": int(source.get("max_items", 25)),
        "full": "true",
    }
    try:
        payload = client.get(source.get("url", "https://huggingface.co/api/models"), params=params, timeout=25).json()
    except (httpx.HTTPError, ValueError) as exc:
        log.warning("hf models: %s", exc)
        return []
    items = []
    for entry in payload or []:
        model_id = entry.get("id") or entry.get("modelId") or ""
        if not model_id:
            continue
        card = entry.get("cardData") or {}
        pretty = entry.get("name") or model_id.split("/")[-1]
        tags = [str(t) for t in (entry.get("tags") or []) if t][:8]
        item = new_item(
            url=f"https://huggingface.co/{model_id}",
            title=f"Модель {pretty}",
            kind="hf_model",
            source=source,
            now=now,
            excerpt=truncate(collapse_ws(card.get("license", "") + " " + " ".join(tags)), 400),
            tags=tags,
            published_at=_parse(entry.get("createdAt") or entry.get("lastModified")),
            engagement={
                "downloads": float(entry.get("downloads") or 0),
                "likes": float(entry.get("likes") or 0),
            },
        )
        if item:
            items.append(item)
    return items


def _parse(value: str | None) -> float:
    if not value:
        return time.time()
    text = str(value)
    for fmt, size in (("%Y-%m-%dT%H:%M:%S.%fZ", 26), ("%Y-%m-%dT%H:%M:%SZ", 20), ("%Y-%m-%d", 10)):
        try:
            return float(calendar.timegm(time.strptime(text[:size], fmt)))
        except ValueError:
            continue
    return time.time()
