from __future__ import annotations

import logging
import math
import time
from typing import Any

from .models import Item
from .textutil import contains_any, truncate

log = logging.getLogger("newswire.prefilter")

# Для трендовых списков дата публикации карточки не важна: в топ репо/модель попал сегодня.
TRENDING_KINDS = {"github", "github_trending", "hf_model"}


def effective_age_hours(item: Item, now: float) -> float:
    return 0.0 if item.kind in TRENDING_KINDS else item.age_hours(now)


def gate_hits(haystack: str, groups: dict[str, list[str]]) -> tuple[int, list[str]]:
    """Сколько тематических групп задето и какие группы."""
    matched_groups = []
    for name, needles in (groups or {}).items():
        if contains_any(haystack, list(needles)):
            matched_groups.append(name)
    return len(matched_groups), matched_groups


def prefilter(
    items: list[Item], rules: dict[str, Any], cfg: dict[str, Any], now: float
) -> tuple[list[Item], dict[str, int]]:
    """Дешёвый отсев до LLM: возраст, стоп-слова, тематический гейт. Возвращает (кандидаты, счётчики)."""
    dropped: dict[str, int] = {}
    max_age = float(cfg.get("max_age_hours", 36))
    max_age_official = float(cfg.get("max_age_hours_official", 96))
    hard_block = list(rules.get("hard_block", []))
    groups = rules.get("gates", {}).get("groups", {})
    min_hits = int(rules.get("gates", {}).get("min_hits", 1))
    soft_block = list(rules.get("soft_block", []))
    arxiv_rules = rules.get("arxiv", {})
    limit = int(cfg.get("max_candidates_per_run", 120))

    kept: list[Item] = []
    for item in items:
        haystack = item.haystack()
        age = effective_age_hours(item, now)
        ceiling = max_age_official if item.official else max_age
        if not item.title or len(item.title) < 12:
            dropped["short_title"] = dropped.get("short_title", 0) + 1
            continue
        if age > ceiling:
            dropped["stale"] = dropped.get("stale", 0) + 1
            continue
        if contains_any(haystack, hard_block):
            dropped["hard_block"] = dropped.get("hard_block", 0) + 1
            continue
        if item.kind == "arxiv" and not _arxiv_gate(haystack, arxiv_rules):
            dropped["arxiv_gate"] = dropped.get("arxiv_gate", 0) + 1
            continue
        matched, matched_groups = gate_hits(haystack, groups)
        junk = bool(contains_any(item.title.lower(), soft_block))
        needed = min_hits
        if junk:
            needed = max(2, min_hits)
        if matched < needed:
            dropped["off_topic"] = dropped.get("off_topic", 0) + 1
            continue
        item.engagement["groups"] = float(len(matched_groups))
        item.heuristic = heuristic(item, now, len(matched_groups))
        if junk:
            # «как посмотреть», «я протестировал», обзоры и подборки: не выбрасываем, но не даём
            # вытеснять настоящие новости из пачки, которая уходит на скоринг
            item.heuristic -= float(cfg.get("junk_penalty", 18))
        item.category = pick_category(matched_groups, item)
        kept.append(item)

    kept.sort(key=lambda it: it.heuristic, reverse=True)
    if len(kept) > limit:
        dropped["over_limit"] = dropped.get("over_limit", 0) + len(kept) - limit
        kept = kept[:limit]
    return kept, dropped


def _arxiv_gate(haystack: str, arxiv_rules: dict[str, Any]) -> bool:
    if contains_any(haystack, list(arxiv_rules.get("block_any", []))):
        return False
    required = list(arxiv_rules.get("require_any", []))
    return bool(contains_any(haystack, required)) if required else True


def heuristic(item: Item, now: float, groups: int) -> float:
    """Эвристический приоритет: кто вообще достоин токенов Gemini и в каком порядке."""
    age = effective_age_hours(item, now)
    freshness = max(0.0, 22.0 - age * 0.9)
    engagement = 0.0
    for key in ("points", "score", "upvotes", "stars", "downloads", "likes"):
        value = float(item.engagement.get(key) or 0)
        if value > 0:
            engagement = max(engagement, min(18.0, 4.0 * math.log10(value + 1) * 1.6))
    comments = float(item.engagement.get("comments") or 0)
    discussion = min(8.0, 2.5 * math.log10(comments + 1) * 1.6)
    buzz = 7.0 * max(0, item.cluster_size - 1)
    return round(
        30.0 * item.weight + freshness + engagement + discussion + buzz + 4.0 * max(0, groups - 1),
        2,
    )


# Для рубрики список строже, чем для гейта: гейт только пропускает тему, а категория попадает в хэштег.
GADGET_WORDS = [
    # русские
    "смартфон", "телефон", "ноутбук", "ультрабук", "планшет", "моноблок", "нетбук", "наушник",
    "гарнитур", "колонк", "смарт-часы", "часы", "браслет", "носим", "консол", "приставк", "телевизор",
    "проектор", "очки", "шлем", "дрон", "квадрокоптер", "пылесос", "роутер", "складной", "раскладной",
    "электромобил", "электрокар", "аккумулятор", "монитор", "клавиатур", "робот",
    "электрич", "автомобил", "внедорожник", "кроссовер", "седан", "самокат", "электрофург",
    # английские — большинство устройство-источников англоязычные
    "smartphone", "phone", "laptop", "ultrabook", "tablet", "earbud", "earphone", "headphone", "headset",
    "speaker", "smartwatch", "watch os", "wearable", "console", "playstation", "xbox", "nintendo",
    "television", "tv ", "projector", "glasses", "goggle", "drone", "vacuum", "router", "keyboard",
    "e-reader", "power bank", "wireless charging", "foldable", "flip phone",
    # бренды и линейки устройств
    "iphone", "ipad", "macbook", "airpods", "apple watch", "vision pro", "galaxy", "pixel",
    "surface", "kindle", "switch 2", "quest",
]


def pick_category(matched_groups: list[str], item: Item) -> str:
    """Черновая категория до LLM — финальную назначает модель."""
    haystack = item.haystack()
    if contains_any(haystack, ["уязвимост", "breach", "ransomware", "vulnerabilit", "exploit", "утечк"]):
        return "security"
    if contains_any(item.title.lower(), GADGET_WORDS):
        # ищем только в заголовке: устройство называется именно там, а случайное «часы» или
        # «аккумулятор» в аннотации не должно превращать ИИ-статью в пост про гаджеты
        return "gadgets"
    if contains_any(haystack, ["gpu", "чип", "chip", "процессор", "tsmc", "nvidia", "datacenter"]):
        return "chips"
    if contains_any(haystack, ["funding", "инвестици", "acquisition", "купил", "ipo", "valuation"]):
        return "business"
    if item.kind in ("arxiv", "hf_papers"):
        return "research"
    if "research" in matched_groups:
        return "research"
    if "dev" in matched_groups:
        return "dev"
    if "ai" in matched_groups:
        return "models"
    return "other"


def summarize_for_llm(items: list[Item], excerpt_chars: int = 400, now: float | None = None) -> list[dict[str, Any]]:
    """Компактное представление пачки для скоринга: только то, что реально экономит токены."""
    now = now or time.time()
    payload = []
    for index, item in enumerate(items):
        row = {
            "i": index,
            "t": truncate(item.title, 200),
            "x": truncate(item.excerpt or item.body, excerpt_chars),
            "s": item.source_name,
            "k": item.kind,
            "h": round(effective_age_hours(item, now), 1),
        }
        eng = {
            key: value
            for key, value in item.engagement.items()
            if key in ("points", "comments", "score", "upvotes", "downloads", "likes", "stars")
            and float(value or 0) > 0
        }
        if eng:
            row["e"] = {key: int(float(value)) for key, value in eng.items()}
        if item.cluster_size > 1:
            row["dup"] = item.cluster_size
        if item.official:
            row["official"] = True
        payload.append(row)
    return payload
