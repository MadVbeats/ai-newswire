from __future__ import annotations

import calendar
import logging
import time
from typing import Any

import feedparser
import httpx

from ..textutil import clean_title, strip_tags, truncate
from .util import new_item

log = logging.getLogger("newswire.fetch.reddit")
UA_JSON = "web:ai-newswire:v0.1 (telegram news pipeline)"


def _oauth_headers(client: httpx.Client, source: dict[str, Any]) -> dict[str, str] | None:
    client_id = source.get("_client_id") or ""
    secret = source.get("_client_secret") or ""
    if not client_id or not secret:
        return None
    try:
        resp = client.post(
            "https://www.reddit.com/api/v1/access_token",
            data={"grant_type": "client_credentials"},
            headers={"User-Agent": UA_JSON},
            auth=(client_id, secret),
            timeout=15,
        )
        token = (resp.json() or {}).get("access_token")
        if not token:
            return None
        return {"User-Agent": UA_JSON, "Authorization": f"Bearer {token}"}
    except (httpx.HTTPError, ValueError) as exc:
        log.warning("reddit oauth: %s", exc)
        return None


def _from_json(client: httpx.Client, source: dict[str, Any], headers: dict[str, str], now: float):
    subreddit = source["subreddit"]
    sort = source.get("sort", "hot")
    params = {"limit": int(source.get("max_items", 25)), "raw_json": 1, "t": "day"}
    if sort == "top":
        params["t"] = "day"
    url = f"https://oauth.reddit.com/r/{subreddit}/{sort}"
    try:
        payload = client.get(url, params=params, headers=headers, timeout=20).json()
    except (httpx.HTTPError, ValueError) as exc:
        log.warning("reddit %s json: %s", subreddit, exc)
        return None
    children = ((payload.get("data") or {}).get("children")) or []
    items = []
    for child in children:
        post = child.get("data") or {}
        if post.get("stickied") or post.get("pinned"):
            continue
        permalink = post.get("permalink") or ""
        url_ = f"https://www.reddit.com{permalink}" if permalink else post.get("url", "")
        flair = [str(tag) for tag in ([post.get("link_flair_text")] if post.get("link_flair_text") else [])]
        item = new_item(
            url=url_,
            title=clean_title(post.get("title", "")),
            kind="reddit",
            source=source,
            now=now,
            excerpt=truncate(strip_tags(post.get("selftext") or ""), 500),
            tags=flair,
            published_at=float(post.get("created_utc") or time.time()),
            engagement={
                "score": float(post.get("score") or 0),
                "comments": float(post.get("num_comments") or 0),
                "ratio": float(post.get("upvote_ratio") or 0),
            },
        )
        if item:
            items.append(item)
    return items


def _from_rss(client: httpx.Client, source: dict[str, Any], now: float):
    subreddit = source["subreddit"]
    sort = source.get("sort", "hot")
    url = f"https://www.reddit.com/r/{subreddit}/{sort}.rss?limit={int(source.get('max_items', 25))}"
    try:
        feed = feedparser.parse(client.get(url, timeout=20).content)
    except (httpx.HTTPError, OSError) as exc:
        log.warning("reddit %s rss: %s", subreddit, exc)
        return []
    items = []
    for entry in feed.entries:
        link = entry.get("link") or ""
        item = new_item(
            url=link,
            title=clean_title(entry.get("title", "")),
            kind="reddit",
            source=source,
            now=now,
            excerpt=truncate(strip_tags(entry.get("description", "")), 400),
            published_at=float(calendar.timegm(entry.get("published_parsed") or time.gmtime())),
            tags=[t.get("term", "") for t in entry.get("tags", []) if isinstance(t, dict)][:5],
        )
        if item:
            items.append(item)
    return items


def fetch_reddit(client: httpx.Client, source: dict[str, Any], now: float | None = None) -> list[Any]:
    """Reddit: официальный API при наличии ключей, иначе публичный RSS (может отдавать 403)."""
    now = now or time.time()
    headers = _oauth_headers(client, source)
    if headers:
        items = _from_json(client, source, headers, now)
        if items:
            return items
    return _from_rss(client, source, now)
