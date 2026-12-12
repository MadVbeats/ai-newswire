from __future__ import annotations

import logging
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from typing import Any

from ..config import Sources
from ..net import make_client
from .arxiv import fetch_arxiv
from .github import fetch_github_trending
from .hn import fetch_hn
from .huggingface import fetch_daily_papers, fetch_models
from .reddit import fetch_reddit
from .rss import fetch_rss
from .telegram import fetch_telegram

log = logging.getLogger("newswire.fetch")


@dataclass
class CollectResult:
    items: list[Any] = field(default_factory=list)
    errors: dict[str, str] = field(default_factory=dict)
    empty: list[str] = field(default_factory=list)
    tg_client: Any = field(default=None, repr=False)


def collect(
    sources: Sources,
    env: dict[str, str],
    *,
    workers: int = 8,
    timeout: float = 25.0,
    kinds: list[str] | None = None,
    cursors: dict[str, float] | None = None,
    only: set[str] | None = None,
) -> CollectResult:
    """Опрашивает включённые источники параллельно. Один упавший источник не роняет запуск."""
    result = CollectResult()
    jobs: list[tuple[str, dict[str, Any]]] = [("rss", source) for source in sources.rss]
    enabled = set(kinds or sources.enabled_kinds())

    for source in sources.hn:
        if "hn" in enabled:
            jobs.append(("hn", source))
    for source in sources.reddit:
        if "reddit" in enabled:
            jobs.extend(_reddit_jobs(source, env))
    if "arxiv" in enabled and sources.arxiv:
        jobs.append(("arxiv", sources.arxiv))
    if "huggingface" in enabled:
        hf = sources.huggingface
        if hf.get("daily_papers"):
            jobs.append(("hf_papers", hf["daily_papers"]))
        if hf.get("models"):
            jobs.append(("hf_models", hf["models"]))
    if "github_trending" in enabled and sources.github_trending:
        jobs.append(("github", sources.github_trending))
    if "telegram" in enabled and sources.telegram.get("enabled"):
        client = _connect_telegram(env, result.errors)
        if client is not None:
            jobs.append(("telegram", {"id": "telegram"}))
        result.tg_client = client

    if only:
        jobs = [job for job in jobs if _job_key(job) in only]

    def run(job: tuple[str, dict[str, Any]]) -> list[Any]:
        kind, source = job
        if kind == "telegram":
            return fetch_telegram(result.tg_client, sources.telegram, cursors or {})
        fetcher = {
            "rss": fetch_rss,
            "hn": fetch_hn,
            "reddit": fetch_reddit,
            "reddit_rss": fetch_reddit,
            "arxiv": fetch_arxiv,
            "hf_papers": fetch_daily_papers,
            "hf_models": fetch_models,
            "github": fetch_github_trending,
        }[kind]
        with make_client(timeout) as client:
            return fetcher(client, source)

    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {pool.submit(run, job): job for job in jobs}
        for future in as_completed(futures):
            job = futures[future]
            key = _job_key(job)
            try:
                got = future.result()
            except Exception as exc:  # noqa: BLE001 — источник не должен ронять запуск
                log.warning("источник %s упал: %s", key, exc)
                result.errors[key] = f"{type(exc).__name__}: {exc}"[:200]
                continue
            if not got:
                result.empty.append(key)
            result.items.extend(got)

    client = result.tg_client
    if client is not None:
        try:
            client.disconnect()
        except Exception:  # noqa: BLE001
            pass
    log.info(
        "собрано %d тем из %d источников (ошибок %d, пустых %d)",
        len(result.items),
        len(jobs),
        len(result.errors),
        len(result.empty),
    )
    return result


def _reddit_jobs(source: dict[str, Any], env: dict[str, str]) -> list[tuple[str, dict[str, Any]]]:
    merged = dict(source)
    if env.get("REDDIT_CLIENT_ID"):
        merged["_client_id"] = env["REDDIT_CLIENT_ID"]
        merged["_client_secret"] = env.get("REDDIT_CLIENT_SECRET", "")
        return [("reddit", merged)]
    return [("reddit_rss", merged)]


def _job_key(job: tuple[str, dict[str, Any]]) -> str:
    kind, source = job
    return f"{kind}:{source.get('id', '?')}"


def _connect_telegram(env: dict[str, str], errors: dict[str, str]) -> Any | None:
    if not (
        env.get("TELEGRAM_API_ID") and env.get("TELEGRAM_API_HASH") and env.get("TELEGRAM_SESSION")
    ):
        errors["telegram"] = "нет TELEGRAM_API_ID/HASH/SESSION"
        return None
    try:
        from telethon import TelegramClient
        from telethon.sessions import StringSession
    except ImportError:
        errors["telegram"] = "telethon не установлен"
        return None
    try:
        client = TelegramClient(
            StringSession(env["TELEGRAM_SESSION"]),
            int(env["TELEGRAM_API_ID"]),
            env["TELEGRAM_API_HASH"],
        )
        client.start(password=env.get("TELEGRAM_PASSWORD") or None)
        return client
    except Exception as exc:  # noqa: BLE001
        log.warning("telegram connect: %s", exc)
        errors["telegram"] = f"connect: {exc}"[:200]
        return None
