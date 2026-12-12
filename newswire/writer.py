from __future__ import annotations

import json
import logging
from typing import Any
from urllib.parse import urlsplit

from .body import prepared_body
from .config import load_prompt
from .llm import Gemini, LLMError
from .models import Item, Post
from .render import render_post
from .textutil import clean_title, escape_html, truncate

log = logging.getLogger("newswire.writer")

MIN_CONFIDENCE = 0.6
MAX_LEN = 1000
AGGREGATOR_KINDS = {"hn", "reddit"}
AGGREGATOR_HOSTS = {"news.ycombinator.com", "reddit.com", "old.reddit.com", "lobste.rs", "t.me"}


def source_label(item: Item) -> str:
    """Тема из агрегатора ведёт на чужой сайт — подписываем домен статьи, а не «Hacker News»."""
    if item.kind in AGGREGATOR_KINDS or item.source_name in ("Hacker News", "Reddit", "Lobsters"):
        host = urlsplit(item.url).netloc.lower().removeprefix("www.")
        if host and host not in AGGREGATOR_HOSTS:
            return host
    return item.source_name or "Источник"


def write_post(
    llm: Gemini,
    item: Item,
    llm_cfg: dict[str, Any],
    pipeline_cfg: dict[str, Any],
    *,
    footer: str = "",
) -> tuple[Post | None, str]:
    """Пишет пост по теме. Возвращает (post, причина_отказа) — молча не роняем ничего."""
    system = load_prompt("write")
    user = json.dumps(
        {
            "title": item.title,
            "source": item.source_name,
            "url": item.url,
            "kind": item.kind,
            "category": item.category,
            "editor_note": item.why,
            "material": prepared_body(item, int(pipeline_cfg.get("body_chars", 6000))),
        },
        ensure_ascii=False,
    )
    try:
        data = llm.json(
            system=system,
            user=user,
            task="write",
            temperature=float(llm_cfg.get("temperature_write", 0.6)),
            max_output_tokens=int(llm_cfg.get("max_output_tokens_write", 1200)),
        )
    except LLMError as exc:
        return None, f"llm: {exc}"
    if not isinstance(data, dict):
        return None, "llm вернул не объект"
    try:
        confidence = float(data.get("confidence", 1.0))
    except (TypeError, ValueError):
        confidence = 1.0
    title = clean_title(str(data.get("title") or item.title))
    raw_paragraphs = data.get("paragraphs")
    if isinstance(raw_paragraphs, str):
        raw_paragraphs = [chunk for chunk in raw_paragraphs.split("\n") if chunk.strip()]
    paragraphs = [str(chunk) for chunk in (raw_paragraphs or []) if str(chunk).strip()]
    if not title or not paragraphs:
        return None, "пустой пост от модели"
    if confidence < MIN_CONFIDENCE:
        return None, f"мало материала (confidence {confidence:.2f})"
    text = render_post(
        title=title,
        paragraphs=paragraphs,
        url=item.url,
        source_name=source_label(item),
        category=item.category,
        footer=footer,
    )
    return (
        Post(
            uid=item.uid,
            url=item.url,
            title=title,
            text=text,
            category=item.category,
            score=int(item.score or 0),
            image=item.image,
        ),
        "",
    )


def write_digest(llm: Gemini, records: list[dict[str, Any]], day: str, llm_cfg: dict[str, Any]) -> str:
    """Дайджест суток по уже опубликованным темам: HTML-строка для одного сообщения."""
    system = load_prompt("digest")
    payload = json.dumps(
        {
            "day": day,
            "items": [
                {
                    "t": row.get("title", ""),
                    "s": row.get("source", ""),
                    "u": row.get("url", ""),
                    "score": row.get("score", 0),
                }
                for row in records
            ],
        },
        ensure_ascii=False,
    )
    data = llm.json(
        system=system,
        user=payload,
        task="write",
        temperature=float(llm_cfg.get("temperature_write", 0.6)),
        max_output_tokens=1600,
    )
    if not isinstance(data, dict):
        raise LLMError("дайджест: неверная форма ответа")
    title = str(data.get("title") or f"Дайджест за {day}")
    blocks = data.get("blocks") or []
    lines = [f"<b>{escape_html(truncate(title, 120))}</b>", ""]
    for block in blocks:
        if not isinstance(block, dict):
            continue
        header = str(block.get("header") or "").strip()
        if header:
            lines.append(f"<b>{escape_html(header)}</b>")
        for row in block.get("lines") or []:
            if not isinstance(row, dict):
                continue
            text = " ".join(str(row.get("text") or "").split())
            url = str(row.get("url") or "").strip()
            if not text:
                continue
            lines.append(f'• <a href="{escape_html(url)}">{escape_html(text)}</a>' if url else f"• {escape_html(text)}")
        lines.append("")
    body = "\n".join(lines).strip()
    if len(body) > MAX_LEN:
        raise LLMError(f"дайджест не влезает в лимит Telegram ({len(body)} знаков)")
    return body
