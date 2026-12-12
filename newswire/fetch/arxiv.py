from __future__ import annotations

import calendar
import logging
import time
from typing import Any

import feedparser
import httpx

from ..textutil import clean_title, collapse_ws, truncate
from .util import new_item

log = logging.getLogger("newswire.fetch.arxiv")
API = "https://export.arxiv.org/api/query"


def build_query(categories: list[str], since: float, until: float) -> str:
    query = " OR ".join(f"cat:{cat}" for cat in categories)
    lo = time.strftime("%Y%m%d%H%M", time.gmtime(since))
    hi = time.strftime("%Y%m%d%H%M", time.gmtime(until))
    return f"({query}) AND lastUpdatedDate:[{lo} TO {hi}]"


def _get_with_backoff(client: httpx.Client, params: dict[str, Any]) -> httpx.Response | None:
    """arXiv отвечает 429 на частые запросы и долго считает большие выборки — повторяем с паузами."""
    resp: httpx.Response | None = None
    for delay in (0, 6, 15):
        if delay:
            time.sleep(delay)
        try:
            resp = client.get(API, params=params, timeout=45)
        except (httpx.HTTPError, OSError) as exc:
            log.info("arxiv: %s, повтор", exc)
            continue
        if resp.status_code == 200:
            return resp
        log.info("arxiv: HTTP %s, повтор", resp.status_code)
    return resp


def fetch_arxiv(client: httpx.Client, source: dict[str, Any], now: float | None = None) -> list[Any]:
    """Свежие статьи arXiv по списку категорий; сортировка по дате подачи."""
    now = now or time.time()
    categories = source.get("categories", ["cs.AI", "cs.CL", "cs.LG"])
    params = {
        "search_query": build_query(categories, now - 48 * 3600, now),
        "sortBy": "submittedDate",
        "sortOrder": "descending",
        "start": 0,
        "max_results": int(source.get("max_results", 120)),
    }
    resp = _get_with_backoff(client, params)
    if resp is None:
        log.warning("arxiv: источник не ответил")
        return []
    feed = feedparser.parse(resp.content)

    items = []
    for entry in feed.entries:
        link = (entry.get("link") or "").strip()
        abstract = collapse_ws(entry.get("summary", ""))
        published = entry.get("published_parsed") or entry.get("updated_parsed")
        item = new_item(
            url=link,
            title=clean_title(entry.get("title", "")),
            kind="arxiv",
            source=source,
            now=now,
            excerpt=truncate(abstract, 900),
            body=truncate(abstract, 3000),
            tags=[c.get("term", "") for c in entry.get("tags", []) if isinstance(c, dict)][:6],
            published_at=float(calendar.timegm(published)) if published else now,
        )
        if item:
            item.engagement = {"authors": float(len(entry.get("authors", []) or []))}
            items.append(item)
    return items
