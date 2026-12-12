from __future__ import annotations

import html
import re
import unicodedata

_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")
_PUNCT_RE = re.compile(r"[^0-9a-z\u0400-\u04ff\s]+")

# Хвосты названий сайтов в заголовках фидов: "Заголовок / Хабр", "Заголовок - The Verge"
_SUFFIX_RE = re.compile(
    r"\s*[\|/–—-]\s*(the verge|techcrunch|ars technica|habr|хабр|vc\.ru|cnews|3dnews|the register|"
    r"venturebeat|wired|mit tech review|the decoder|lobsters|reddit|kommersant)\s*$",
    re.IGNORECASE,
)

STOPWORDS = {
    # en
    "the", "a", "an", "and", "or", "of", "in", "on", "for", "to", "with", "is", "are", "be", "as",
    "by", "at", "from", "it", "its", "this", "that", "new", "how", "why", "what", "will", "can",
    "has", "have", "was", "were", "not", "but", "all", "more", "most", "after", "over", "into",
    "says", "said", "get", "makes", "make", "your", "you", "our", "we", "they", "their", "up",
    "out", "about", "just", "now", "do", "does",
    # ru
    "и", "в", "во", "не", "что", "он", "на", "я", "с", "со", "как", "а", "все", "то", "ее", "мне",
    "бы", "когда", "же", "вы", "ней", "для", "это", "ей", "по", "моя", "был", "так", "его",
    "но", "да", "или", "до", "над", "быть", "уже", "к", "от", "из", "при", "об", "за", "про",
    "было", "есть", "может", "были", "тоже", "если", "теперь", "после", "перед", "самом",


}


def strip_tags(raw: str) -> str:
    """Убирает HTML-разметку из текста фида и декодирует сущности."""
    if not raw:
        return ""
    text = re.sub(r"(?is)<(script|style)[^>]*>.*?</\1>", " ", raw)
    text = re.sub(r"(?i)<br\s*/?>|</p>|</div>|</li>|</h[1-6]>", "\n", text)
    text = _TAG_RE.sub(" ", text)
    text = html.unescape(text)
    text = unicodedata.normalize("NFKC", text)
    return collapse_ws(text, newlines=True)


def collapse_ws(text: str, newlines: bool = False) -> str:
    if newlines:
        lines = [_WS_RE.sub(" ", line).strip() for line in text.splitlines()]
        return "\n".join(line for line in lines if line)
    return _WS_RE.sub(" ", text).strip()


def clean_title(raw: str) -> str:
    title = strip_tags(raw or "").strip()
    title = _SUFFIX_RE.sub("", title)
    return collapse_ws(title)


def truncate(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    cut = text[: limit - 1]
    # режем по границе слова, чтобы не рвать посимвольно
    if " " in cut[-40:]:
        cut = cut[: cut.rfind(" ")]
    return cut.rstrip(" ,;:-") + "…"


def cut_sentences(text: str, limit: int) -> str:
    """Усекает по границе предложения — для постов в Telegram."""
    if len(text) <= limit:
        return text
    head = text[:limit]
    for sep in (".\n", "!\n", "?\n", ". ", "! ", "? "):
        idx = head.rfind(sep)
        if idx > limit * 0.5:
            return head[: idx + 1].strip()
    return truncate(text, limit)


def normalize_for_match(text: str) -> str:
    """Нижний регистр, без пунктуации и стоп-слов — для сравнения заголовков."""
    lowered = strip_tags(text).lower()
    cleaned = _PUNCT_RE.sub(" ", lowered)
    tokens = [t for t in cleaned.split() if len(t) > 2 and t not in STOPWORDS]
    return " ".join(tokens)


_ENTITY_RE = re.compile(r"[a-z][a-z0-9._+\-]*|\d+(?:[.,]\d+)?", re.IGNORECASE)


def entity_tokens(text: str) -> set[str]:
    """Названия продуктов/версий из заголовка: GPT-6, Claude Opus, 4.5, Kubernetes.

    Нужны, чтобы не склеивать в одну тему разные продукты одной компании.
    """
    lowered = strip_tags(text).lower()
    out = set()
    for match in _ENTITY_RE.finditer(lowered):
        token = match.group(0).strip(".,-+ ")
        if len(token) >= 1 and token not in STOPWORDS:
            out.add(token)
    return out


def token_set(text: str) -> set[str]:
    normalized = normalize_for_match(text)
    return set(normalized.split())


def contains_any(haystack: str, needles: list[str]) -> list[str]:
    """Возвращает список подстрок, которые встретились в haystack."""
    hits = []
    for needle in needles:
        if needle and needle.lower() in haystack:
            hits.append(needle)
    return hits


def word_count(text: str) -> int:
    return len([w for w in text.split() if w])


def escape_html(text: str) -> str:
    return html.escape(text, quote=False)
