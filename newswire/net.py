from __future__ import annotations

import logging
import time
from typing import Any

import httpx

log = logging.getLogger("newswire.net")

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36 ai-newswire/0.1 (+https://github.com/)"
)

DEFAULT_TIMEOUT = 25.0


def make_client(timeout: float = DEFAULT_TIMEOUT, base_url: str | None = None) -> httpx.Client:
    return httpx.Client(
        headers={"User-Agent": USER_AGENT, "Accept-Language": "en-US,en;q=0.9,ru;q=0.8"},
        timeout=timeout,
        follow_redirects=True,
        base_url=base_url or "",
    )


def request_json(
    client: httpx.Client, url: str, *, params: dict[str, Any] | None = None, attempts: int = 2
) -> Any | None:
    for attempt in range(attempts):
        try:
            resp = client.get(url, params=params)
            if resp.status_code == 200:
                return resp.json()
            if resp.status_code in (429, 500, 502, 503, 504) and attempt + 1 < attempts:
                time.sleep(2.0 * (attempt + 1))
                continue
            log.debug("GET %s -> %s", url, resp.status_code)
            return None
        except (httpx.HTTPError, ValueError) as exc:
            if attempt + 1 < attempts:
                time.sleep(1.5)
                continue
            log.debug("GET %s failed: %s", url, exc)
    return None


def request_bytes(
    client: httpx.Client, url: str, *, max_bytes: int = 2_500_000
) -> tuple[bytes, str] | None:
    """Скачивает файл целиком (для картинок), ограничивая размер."""
    try:
        with client.stream("GET", url) as resp:
            if resp.status_code != 200:
                return None
            ctype = resp.headers.get("content-type", "").split(";")[0].strip().lower()
            chunks: list[bytes] = []
            total = 0
            for chunk in resp.iter_bytes(chunk_size=65536):
                chunks.append(chunk)
                total += len(chunk)
                if total > max_bytes:
                    return None
            return b"".join(chunks), ctype
    except httpx.HTTPError as exc:
        log.debug("download %s failed: %s", url, exc)
        return None
