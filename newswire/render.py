from __future__ import annotations

from typing import Any

from .textutil import cut_sentences, escape_html, truncate

MAX_POST_LEN = 1000

CATEGORY_TAGS = {
    "models": "#модели",
    "release": "#релизы",
    "research": "#исследования",
    "chips": "#железо",
    "gadgets": "#гаджеты",
    "security": "#безопасность",
    "business": "#бизнес",
    "dev": "#разработка",
    "policy": "#право",
    "tools": "#инструменты",
    "other": "#ит",
}


def render_post(
    *,
    title: str,
    paragraphs: list[str],
    url: str,
    source_name: str,
    category: str = "other",
    footer: str = "",
) -> str:
    """HTML поста для Telegram. Разметку добавляет только этот модуль, текст экранируется целиком,
    поэтому обрезка по длине не может порвать тег."""
    header = f"<b>{escape_html(title.strip())}</b>"
    label = escape_html(source_name or "Источник")
    tail = f'🔗 <a href="{escape_html(url)}">{label}</a>'
    tags = " ".join(filter(None, [CATEGORY_TAGS.get(category, "#ит"), (footer or "").strip()]))
    if tags:
        tail = f"{tail}\n{escape_html(tags)}"
    budget = MAX_POST_LEN - len(header) - len(tail) - 6
    body: list[str] = []
    used = 0
    for paragraph in paragraphs:
        cleaned = " ".join(str(paragraph).split())
        if not cleaned:
            continue
        room = budget - used - (2 if body else 0)
        if room < 80:
            break
        if len(cleaned) > room:
            if not body:
                # первый абзац не влезает целиком — режем по границе предложения, иначе поста нет
                cleaned = cut_sentences(cleaned, room)
            else:
                # обрывать мысль на «выросли в 3…» хуже, чем не досказать последний абзац
                break
        body.append(escape_html(cleaned))
        used += len(cleaned) + (2 if len(body) > 1 else 0)
    if not body:
        body = [escape_html(truncate(" ".join(str(p).split() for p in paragraphs if p), max(120, budget)))]
    return "\n\n".join([header, *body, tail])


def render_queue_preview(items: list[Any]) -> str:
    """Текстовая шпаргалка очереди для логов и алертов."""
    lines = []
    for index, item in enumerate(items, start=1):
        score = item.score if item.score is not None else "-"
        lines.append(f"{index}. [{score}] {item.title[:90]} ({item.source_name})")
    return "\n".join(lines)
