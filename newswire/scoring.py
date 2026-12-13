from __future__ import annotations

import json
import logging
from typing import Any

from .config import load_prompt
from .llm import Gemini, LLMError, LLMPoolExhausted
from .models import Item
from .prefilter import summarize_for_llm
from .textutil import truncate

log = logging.getLogger("newswire.score")

VALID_CATS = {
    "models", "release", "research", "chips", "gadgets", "security", "business", "dev", "policy",
    "tools", "other",
}


def _chunks(seq: list[Any], size: int) -> list[list[Any]]:
    return [seq[i : i + size] for i in range(0, len(seq), max(1, size))]


def score_items(
    llm: Gemini,
    items: list[Item],
    llm_cfg: dict[str, Any],
    pipeline_cfg: dict[str, Any],
    now: float,
    recent_titles: list[str] | None = None,
) -> tuple[list[Item], list[str]]:
    """Ставит балл 0..100 каждой теме пачками. Возвращает (отсортированные темы, ошибки LLM)."""
    errors: list[str] = []
    if not items:
        return [], errors
    system = load_prompt("score")
    prompt_items = summarize_for_llm(items, int(pipeline_cfg.get("excerpt_chars", 400)), now)
    scored: dict[int, dict[str, Any]] = {}
    failures = 0

    for batch in _chunks(list(enumerate(prompt_items)), int(llm_cfg.get("score_batch", 20))):
        user = json.dumps(
            {"recent": recent_titles or [], "items": [row for _, row in batch]},
            ensure_ascii=False,
            separators=(",", ":"),
        )
        try:
            data = llm.json(
                system=system,
                user=user,
                task="score",
                temperature=float(llm_cfg.get("temperature_score", 0.1)),
                max_output_tokens=int(llm_cfg.get("max_output_tokens_score", 4000)),
            )
        except LLMPoolExhausted as exc:
            errors.append(str(exc))
            log.warning("скоринг остановлен: %s", exc)
            break
        except LLMError as exc:
            errors.append(f"score: {exc}")
            failures += 1
            log.warning("пачка скоринга не получилась: %s", exc)
            if failures >= int(llm_cfg.get("max_batch_failures", 2)):
                errors.append(f"скоринг прерван: {failures} пачек подряд без ответа")
                log.warning("скоринг прерван после %d неудачных пачек", failures)
                break
            continue
        failures = 0
        rows = data.get("items") if isinstance(data, dict) else data
        if not isinstance(rows, list):
            errors.append("score: неверная форма ответа")
            continue
        for row in rows:
            if not isinstance(row, dict):
                continue
            try:
                index = int(row.get("i"))
            except (TypeError, ValueError):
                continue
            scored[index] = row

    for index, item in enumerate(items):
        row = scored.get(index)
        if row is None:
            continue
        item.score = _clamp(row.get("score"))
        category = str(row.get("cat") or "").strip().lower()
        if category in VALID_CATS:
            item.category = category
        item.why = str(row.get("why") or "")[:200]
        item.novel = bool(row.get("novel", True))
        if not item.novel:
            item.score = min(item.score or 0, 45)

    passed = [item for item in items if item.score is not None]
    passed.sort(key=lambda it: (-(it.score or 0), -it.heuristic))
    log.info("оценено %d/%d тем", len(passed), len(items))
    return passed, errors


def consolidate(llm: Gemini, items: list[Item], llm_cfg: dict[str, Any]) -> tuple[list[Item], list[Item]]:
    """Финальная чистка: один запрос на все отобранные темы — что из них пересказ одного сюжета.

    Нужно потому, что заголовки одного события в разных изданиях расходятся сильнее любого порога
    похожести, а повтор в ленте — главная болячка автоновостных каналов.
    """
    if len(items) < 2:
        return items, []
    payload = [
        {"i": index, "t": truncate(item.title, 160), "s": item.source_name, "c": item.score or 0}
        for index, item in enumerate(items)
    ]
    try:
        data = llm.json(
            system=load_prompt("dedup"),
            user=json.dumps({"items": payload}, ensure_ascii=False, separators=(",", ":")),
            task="dedup",
            temperature=0.0,
            max_output_tokens=int(llm_cfg.get("max_output_tokens_score", 4000)),
        )
    except LLMError as exc:
        log.warning("consolidate пропущен: %s", exc)
        return items, []
    groups = data.get("groups") if isinstance(data, dict) else None
    if not isinstance(groups, list):
        return items, []
    dropped: set[int] = set()
    for group in groups:
        if not isinstance(group, dict):
            continue
        keep = group.get("keep")
        if not isinstance(keep, int) or not 0 <= keep < len(items) or keep in dropped:
            continue
        for index in group.get("dup") or []:
            if isinstance(index, int) and 0 <= index < len(items) and index != keep and index not in dropped:
                dropped.add(index)
                items[keep].cluster_size += 1
    if not dropped:
        return items, []
    kept = [item for index, item in enumerate(items) if index not in dropped]
    removed = [item for index, item in enumerate(items) if index in dropped]
    log.info("снято повторов сюжета: %d", len(removed))
    return kept, removed


def _clamp(value: Any) -> int:
    try:
        number = int(round(float(value)))
    except (TypeError, ValueError):
        return 0
    return max(0, min(100, number))
