from __future__ import annotations

import json
import logging
import time
from pathlib import Path
from typing import Any

from .models import Item

log = logging.getLogger("newswire.state")

DEFAULT: dict[str, Any] = {
    "version": 1,
    "updated_at": 0,
    "seen": {},
    "clusters": {},
    "queue": [],
    "published": [],
    "counters": {"day": "", "published_today": 0},
    "last_publish_ts": 0,
    "last_success_ts": 0,
    "llm": {"day": "", "requests": 0, "prompt_tokens": 0, "output_tokens": 0},
    "cursors": {},
    "runs": [],
}


class State:
    """JSON-состояние пайплайна: что уже видели, что в очереди, что отправили.

    Хранится файлом в репозитории и коммитится workflow'ом — persistent volume в Actions нет.
    """

    def __init__(self, data: dict[str, Any], path: Path) -> None:
        self.path = path
        self.data: dict[str, Any] = {**json.loads(json.dumps(DEFAULT)), **data}

    @classmethod
    def load(cls, path: Path) -> State:
        if path.exists():
            try:
                return cls(json.loads(path.read_text(encoding="utf-8")), path)
            except (ValueError, OSError) as exc:
                log.warning("state повреждён (%s), начинаем с чистого", exc)
        return cls({}, path)

    def save(self) -> None:
        self.data["updated_at"] = time.time()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
        tmp.replace(self.path)

    # --- удобные геттеры ---
    @property
    def seen(self) -> dict[str, float]:
        return self.data["seen"]

    @property
    def clusters(self) -> dict[str, dict[str, Any]]:
        return self.data["clusters"]

    @property
    def queue(self) -> list[Item]:
        return [Item.from_dict(row) for row in self.data["queue"]]

    def set_queue(self, items: list[Item]) -> None:
        self.data["queue"] = [item.to_dict() for item in items]

    @property
    def published(self) -> list[dict[str, Any]]:
        return self.data["published"]

    @property
    def counters(self) -> dict[str, Any]:
        return self.data["counters"]

    @property
    def cursors(self) -> dict[str, float]:
        return self.data["cursors"]

    @property
    def llm_usage(self) -> dict[str, Any]:
        return self.data["llm"]

    @property
    def runs(self) -> list[dict[str, Any]]:
        return self.data["runs"]

    def add_run(self, report: dict[str, Any], history: int = 40) -> None:
        self.data["runs"] = (self.data["runs"] + [report])[-history:]

    def mark_seen(self, uid: str, now: float) -> None:
        self.seen[uid] = now

    def prune(self, now: float, ttl_days: float = 30.0, cap: int = 20000) -> None:
        cutoff = now - ttl_days * 86400
        self.data["seen"] = {uid: ts for uid, ts in self.seen.items() if ts >= cutoff}
        if len(self.data["seen"]) > cap:
            ordered = sorted(self.data["seen"].items(), key=lambda kv: kv[1])
            self.data["seen"] = dict(ordered[len(self.data["seen"]) - cap :])
        self.data["published"] = [p for p in self.published if p.get("ts", 0) >= cutoff][:1000]
