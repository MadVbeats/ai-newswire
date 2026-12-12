from __future__ import annotations

import logging
import re
import time
from typing import Any

import httpx

from ..textutil import clean_title, collapse_ws, truncate
from .util import new_item

log = logging.getLogger("newswire.fetch.github")
URL = "https://github.com/trending"
# Ссылка на звёзды всегда ведёт на /владелец/репо/stargazers — это надёжнее, чем ловить первый href.
_REPO_RE = re.compile(r'href="/(?P<repo>[\w.-]+/[\w.-]+)/stargazers"')
_DESC_RE = re.compile(r'<p class="col-9[^"]*">(?P<desc>.*?)</p>', re.S)
_STARS_RE = re.compile(r'stargazers"[^>]*>.*?([\d,]+)', re.S)
_LANG_RE = re.compile(r'itemprop="programmingLanguage">([^<]+)<')


def fetch_github_trending(
    client: httpx.Client, source: dict[str, Any], now: float | None = None
) -> list[Any]:
    """GitHub Trending: новые тулзы и прорывные репозитории. Скрейпинг — ломается, но деградирует тихо."""
    now = now or time.time()
    params = {"since": source.get("since", "daily")}
    if source.get("language"):
        params["language"] = source["language"]
    try:
        html = client.get(URL, params=params, timeout=25).text
    except (httpx.HTTPError, OSError) as exc:
        log.warning("github trending: %s", exc)
        return []

    items = []
    for block in html.split('<article class="Box-row">')[1:]:
        match = _REPO_RE.search(block)
        if not match:
            continue
        repo = match.group("repo")
        desc = _DESC_RE.search(block)
        stars = _STARS_RE.search(block)
        lang = _LANG_RE.search(block)
        excerpt = truncate(collapse_ws(clean_title(desc.group("desc"))) if desc else "", 400)
        if not excerpt:
            continue
        item = new_item(
            url=f"https://github.com/{repo}",
            title=f"{repo}: {excerpt[:70]}",
            kind="github",
            source=source,
            now=now,
            excerpt=excerpt,
            tags=[lang.group(1)] if lang else [],
            published_at=now,
            engagement={"stars": float(re.sub(r"[^\d]", "", stars.group(1)) if stars else 0)},
        )
        if item:
            items.append(item)
        if len(items) >= int(source.get("max_items", 25)):
            break
    return items
