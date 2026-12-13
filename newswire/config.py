from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from .models import Item  # noqa: F401  (реэкспорт для удобства импорта из других модулей)

REPO_ROOT = Path(__file__).resolve().parent.parent
CONFIG_DIR = REPO_ROOT / "config"
STATE_DIR = REPO_ROOT / "state"
PROMPTS_DIR = CONFIG_DIR / "prompts"


def _deep_get(data: dict[str, Any], path: str, default: Any = None) -> Any:
    cur: Any = data
    for key in path.split("."):
        if not isinstance(cur, dict) or key not in cur:
            return default
        cur = cur[key]
    return cur


def _merge(base: dict[str, Any], extra: dict[str, Any]) -> dict[str, Any]:
    out = dict(base)
    for key, value in extra.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _merge(out[key], value)
        else:
            out[key] = value
    return out


def load_dotenv(path: Path | None = None) -> None:
    """Минимальный .env загрузчик: не перетирает уже выставленные переменные окружения."""
    env_path = path or REPO_ROOT / ".env"
    if not env_path.exists():
        return
    for line in env_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key, value = key.strip(), value.strip().strip('"').strip("'")
        if key and key not in os.environ and value:
            os.environ[key] = value


def normalize_chat(value: str) -> str:
    """Bot API ждёт канал как @username или как число (-100xxxxxxxxxx). Учимся обоим вариантам."""
    value = (value or "").strip()
    if not value:
        return ""
    if value.startswith("@") or value.lstrip("-").isdigit():
        return value
    return "@" + value


@dataclass
class Settings:
    """Доступ к settings.yaml + переменные окружения."""

    raw: dict[str, Any] = field(default_factory=dict)
    env: dict[str, str] = field(default_factory=dict)

    def get(self, path: str, default: Any = None) -> Any:
        value = _deep_get(self.raw, path, default)
        return default if value is None else value

    def section(self, name: str) -> dict[str, Any]:
        return dict(_deep_get(self.raw, name, {}) or {})

    @property
    def bot_token(self) -> str:
        return self.env.get("BOT_TOKEN", "")

    @property
    def chat_id(self) -> str:
        return normalize_chat(self.env.get("CHAT_ID", ""))

    @property
    def admin_chat_id(self) -> str:
        return normalize_chat(self.env.get("ADMIN_CHAT_ID", ""))

    @property
    def api_key(self) -> str:
        return self.env.get("GOOGLE_API_KEY", "") or self.env.get("GEMINI_API_KEY", "")


@dataclass
class Sources:
    rss: list[dict[str, Any]] = field(default_factory=list)
    hn: list[dict[str, Any]] = field(default_factory=list)
    reddit: list[dict[str, Any]] = field(default_factory=list)
    arxiv: dict[str, Any] = field(default_factory=dict)
    huggingface: dict[str, Any] = field(default_factory=dict)
    github_trending: dict[str, Any] = field(default_factory=dict)
    telegram: dict[str, Any] = field(default_factory=dict)

    def enabled_kinds(self) -> list[str]:
        out = []
        if self.rss:
            out.append("rss")
        if self.hn:
            out.append("hn")
        if self.reddit:
            out.append("reddit")
        if self.arxiv:
            out.append("arxiv")
        if self.huggingface:
            out.append("huggingface")
        if self.github_trending:
            out.append("github_trending")
        if self.telegram.get("enabled"):
            out.append("telegram")
        return out


def load_sources() -> Sources:
    path = CONFIG_DIR / "sources.yaml"
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    rss = [s for s in (data.get("rss") or []) if s and s.get("enabled", True)]
    return Sources(
        rss=rss,
        hn=[s for s in (data.get("hn") or []) if s.get("enabled", True)],
        reddit=[s for s in (data.get("reddit") or []) if s.get("enabled", True)],
        arxiv=data.get("arxiv") or {},
        huggingface=data.get("huggingface") or {},
        github_trending=data.get("github_trending") or {},
        telegram=data.get("telegram") or {},
    )


def _clean_keyword_lists(data: Any, path: str = "") -> Any:
    """Списки ключевых слов должны состоять из строк.

    Строка вида `- review:` парсится YAML'ом как словарь, и падение происходит глубоко в фильтре,
    где непонятно, что виноват конфиг. Здесь убираем такое и говорим, где именно ошибка.
    """
    if isinstance(data, dict):
        return {key: _clean_keyword_lists(value, f"{path}.{key}" if path else key) for key, value in data.items()}
    if isinstance(data, list):
        clean = []
        for value in data:
            if isinstance(value, str):
                clean.append(value)
            else:
                logging.getLogger("newswire.config").warning(
                    "rules.yaml: в секции %s не строка (%r) — элемент пропущен", path or "?", value
                )
        return clean
    return data


def load_rules() -> dict[str, Any]:
    path = CONFIG_DIR / "rules.yaml"
    return _clean_keyword_lists(yaml.safe_load(path.read_text(encoding="utf-8")) or {})


def load_settings() -> Settings:
    load_dotenv()
    data = yaml.safe_load((CONFIG_DIR / "settings.yaml").read_text(encoding="utf-8")) or {}
    local = CONFIG_DIR / "settings.local.yaml"
    if local.exists():
        data = _merge(data, yaml.safe_load(local.read_text(encoding="utf-8")) or {})
    env = {k: v for k, v in os.environ.items() if v}
    return Settings(raw=data, env=env)


def load_prompt(name: str) -> str:
    path = PROMPTS_DIR / f"{name}.md"
    return path.read_text(encoding="utf-8").strip()
