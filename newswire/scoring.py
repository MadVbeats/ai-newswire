from __future__ import annotations

import json
import logging
from typing import Any

from .config import load_prompt
from .llm import Gemini, LLMError, LLMPoolExhausted
from .models import Item
from .prefilter import summarize_for_llm

log = logging.getLogger("newswire.score")

VALID_CATS = {
    "models", "release", "research", "chips", "security", "business", "dev", "policy", "tools", "other"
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
            log.warning("пачка скоринга не получилась: %s", exc)
            continue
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


def _clamp(value: Any) -> int:
    try:
        number = int(round(float(value)))
    except (TypeError, ValueError):
        return 0
    return max(0, min(100, number))
