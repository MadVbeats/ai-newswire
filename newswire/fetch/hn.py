from __future__ import annotations

import calendar
import logging
import time
from typing import Any

import httpx

from ..textutil import clean_title, truncate
from .util import new_item

log = logging.getLogger("newswire.fetch.hn")
API = "https://hn.algolia.com/api/v1/"


def _parse_time(value: str | None) -> float:
    if not value:
        return time.time()
    try:
        return float(calendar.timegm(time.strptime(value[:19], "%Y-%m-%dT%H:%M:%S")))
    except (ValueError, OverflowError):
        return time.time()


def fetch_hn(client: httpx.Client, source: dict[str, Any], now: float | None = None) -> list[Any]:
    """Hacker News через Algolia: front_page + latest, с порогом по очкам/комментам."""
    now = now or time.time()
    min_points = int(source.get("min_points", 60))
    min_comments = int(source.get("min_comments", 15))
    max_items = int(source.get("max_items", 60))
    items: list[Any] = []
    seen_ids: set[str] = set()

    for query in source.get("queries", ["front_page", "latest"]):
        params: dict[str, Any] = {"hitsPerPage": max_items}
        if query == "latest":
            params["tags"] = "story"
            params["numericFilters"] = f"points>={min_points},num_comments>={min_comments}"
            endpoint = "search_by_date"
        else:
            params["tags"] = "front_page"
            endpoint = "search"
        try:
            resp = client.get(f"{API}{endpoint}", params=params, timeout=20)
            payload = resp.json()
        except (httpx.HTTPError, ValueError) as exc:
            log.warning("hn %s: %s", query, exc)
            continue
        for hit in payload.get("hits", []):
            object_id = str(hit.get("objectID", ""))
            if not object_id or object_id in seen_ids:
                continue
            points = int(hit.get("points") or 0)
            comments = int(hit.get("num_comments") or 0)
            if points < min_points or comments < min_comments:
                continue
            external = (hit.get("url") or "").strip()
            discussion = f"https://news.ycombinator.com/item?id={object_id}"
            item = new_item(
                url=external or discussion,
                title=clean_title(hit.get("title", "")),
                kind="hn",
                source=source,
                now=now,
                excerpt=truncate(hit.get("story_text") or "", 400),
                published_at=_parse_time(hit.get("created_at")),
                engagement={"points": points, "comments": comments, "rank": len(items) + 1},
            )
            if item:
                if external:
                    item.tags.append("hn-discussion:" + discussion)
                items.append(item)
                seen_ids.add(object_id)
    return items[:max_items]
