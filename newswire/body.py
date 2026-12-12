from __future__ import annotations

import logging
import re
from html import unescape
from typing import Any

import httpx

from .textutil import collapse_ws, strip_tags, truncate

log = logging.getLogger("newswire.body")
_IMG_META_RE = re.compile(r'<meta[^>]+(?:property|name)="og:image"[^>]+content="([^"]+)"', re.I)
_VIDEO_META_RE = re.compile(
    r'<meta[^>]+(?:property|name)="(?:og:video(?::secure_url)?|twitter:player:stream)"[^>]+content="([^"]+)"',
    re.I,
)
_VIDEO_TAG_RE = re.compile(r'<video[^>]+(?:src|data-src)="([^"]+)"', re.I)
_SOURCE_RE = re.compile(r'<source[^>]+src="([^"]+\.(?:mp4|webm|m4v)(?:\?[^"]*)?)"', re.I)
_P_RE = re.compile(r"(?is)<p[^>]*>(.*?)</p>")


def fetch_article(
    client: httpx.Client, url: str, *, max_chars: int = 6000, max_html: int = 900_000
) -> tuple[str, str, str]:
    """Возвращает (текст статьи, og:image, og:video). Пустой текст — норма для платных стендов."""
    try:
        resp = client.get(url, timeout=20)
        if resp.status_code >= 400:
            return "", "", ""
        if "html" not in resp.headers.get("content-type", ""):
            return "", "", ""
        html = resp.text[:max_html]
    except (httpx.HTTPError, OSError) as exc:
        log.debug("body %s: %s", url, exc)
        return "", "", ""
    return truncate(extract_body(html, url), max_chars), extract_image(html, url), extract_video(html, url)


def extract_video(html: str, url: str) -> str:
    """Прямая ссылка на ролик со страницы: og:video, <video src>, <source src="*.mp4">."""
    for pattern in (_VIDEO_META_RE, _SOURCE_RE, _VIDEO_TAG_RE):
        for match in pattern.finditer(html):
            href = absolutize(url, unescape(match.group(1)).strip())
            if href.startswith("http") and (pattern is not _VIDEO_TAG_RE or href.split("?")[0].endswith(
                (".mp4", ".webm", ".m4v", ".mov")
            )):
                return href
    return ""


def extract_body(html: str, url: str) -> str:
    try:
        import trafilatura
    except ImportError:
        return _fallback_body(html)
    try:
        text = trafilatura.extract(
            html, url=url, include_comments=False, include_tables=False, favor_recall=True
        )
    except Exception as exc:  # noqa: BLE001 — библиотека ломается на кривой вёрстке
        log.debug("trafilatura %s: %s", url, exc)
        return _fallback_body(html)
    if not text:
        return _fallback_body(html)
    return collapse_ws(text)


def extract_image(html: str, url: str) -> str:
    try:
        import trafilatura

        meta = trafilatura.extract_metadata(html, url=url)
        if meta is not None and getattr(meta, "image", None):
            return absolutize(url, str(meta.image))
    except Exception:  # noqa: BLE001
        pass
    match = _IMG_META_RE.search(html)
    return absolutize(url, match.group(1)) if match else ""


def absolutize(url: str, href: str) -> str:
    if href.startswith("//"):
        return "https:" + href
    if href.startswith("/"):
        base = re.match(r"https?://[^/]+", url)
        return (base.group(0) if base else "") + href
    return href if href.startswith("http") else ""


def _fallback_body(html: str) -> str:
    paragraphs = []
    for chunk in _P_RE.findall(html):
        text = collapse_ws(strip_tags(chunk))
        if len(text) > 80:
            paragraphs.append(text)
        if sum(len(p) for p in paragraphs) > 5000:
            break
    return truncate(" ".join(paragraphs), 6000)


def prepared_body(item: Any, limit: int) -> str:
    """Что отдаём модели на вход: полный текст, иначе аннотация, иначе заголовок."""
    return truncate(item.body or item.excerpt or item.title, limit)
