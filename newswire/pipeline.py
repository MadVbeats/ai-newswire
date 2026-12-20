from __future__ import annotations

import logging
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from typing import Any

import httpx

from .body import fetch_article
from .config import Sources, load_rules, load_sources
from .dedup import Deduper
from .fetch import collect
from .llm import Gemini
from .media import Media
from .models import Item
from .prefilter import prefilter
from .publish import prepare_media, prune_media, publish_one
from .scheduler import day_key, publish_allowed
from .scoring import consolidate, score_items
from .state import State
from .telegram_api import Telegram
from .writer import write_post

log = logging.getLogger("newswire.pipeline")

NO_BODY_KINDS = {"arxiv", "hf_papers", "hf_model", "telegram"}


@dataclass
class RunReport:
    ts: float = field(default_factory=time.time)
    fetched: int = 0
    novel: int = 0
    candidates: int = 0
    bodies: int = 0
    scored: int = 0
    queued: int = 0
    duplicates: int = 0
    media: dict[str, int] = field(default_factory=dict)
    media_note: list[str] = field(default_factory=list)
    published: list[dict[str, Any]] = field(default_factory=list)
    drafts: list[str] = field(default_factory=list)
    skipped: list[list[str]] = field(default_factory=list)
    dropped: dict[str, int] = field(default_factory=dict)
    errors: dict[str, str] = field(default_factory=dict)
    # отсрочка по бюджету (окно/лимит/пауза) — штатная ситуация, а не ошибка запуска
    deferred: str = ""
    empty_sources: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def enrich_bodies(items: list[Item], cfg: dict[str, Any]) -> int:
    """Дозагружает текст статей только кандидатам: это самые дорогие запросы пайплайна."""
    if not cfg.get("article_body", True):
        return 0
    targets = [
        item
        for item in items[: int(cfg.get("max_candidates_per_run", 120))]
        if item.kind not in NO_BODY_KINDS and len(item.body) < 220
    ]
    timeout = float(cfg.get("fetch_timeout", 25))

    def fill(item: Item) -> bool:
        with httpx.Client(timeout=timeout, follow_redirects=True) as client:
            text, image, video = fetch_article(client, item.url, max_chars=int(cfg.get("body_chars", 6000)))
        item.body = text or item.body
        item.image = item.image or image
        item.video = item.video or video
        return bool(text)

    with ThreadPoolExecutor(max_workers=int(cfg.get("fetch_workers", 8))) as pool:
        filled = sum(1 for ok in pool.map(fill, targets) if ok)
    log.info("тексты статей получены для %d/%d тем", filled, len(targets))
    return filled


def run(
    state: State,
    settings: Any,
    *,
    llm: Gemini | None = None,
    tg: Telegram | None = None,
    chat_id: str = "",
    dry_run: bool = False,
    kinds: list[str] | None = None,
    force_publish: bool = False,
    now: float | None = None,
) -> RunReport:
    """Цикл: собрать -> снять повторы -> грубый фильтр -> тексты -> скоринг -> очередь -> публикация."""
    now = now or time.time()
    report = RunReport()
    pipeline_cfg = settings.section("pipeline")
    llm_cfg = settings.section("llm")
    publish_cfg = settings.section("publishing")
    rules = load_rules()
    sources: Sources = load_sources()

    collected = collect(
        sources,
        settings.env,
        workers=int(pipeline_cfg.get("fetch_workers", 8)),
        timeout=float(pipeline_cfg.get("fetch_timeout", 25)),
        kinds=kinds,
        cursors=state.cursors,
    )
    items = collected.items
    report.fetched = len(items)
    report.empty_sources = collected.empty
    for key, value in collected.errors.items():
        report.errors[f"fetch:{key}"] = value

    deduper = Deduper(
        state.clusters,
        state.seen,
        window_hours=float(settings.get("dedup.cluster_window_hours", 72)),
        title_similarity=float(settings.get("dedup.title_similarity", 52)),
        slug_similarity=float(settings.get("dedup.slug_similarity", 0.7)),
        keep_clusters=int(settings.get("dedup.clusters_keep", 600)),
    )
    novel = deduper.process(items, now)
    report.novel = len(novel)
    report.dropped.update(deduper.dropped)
    for item in novel:
        state.mark_seen(item.uid, now)

    candidates, dropped = prefilter(novel, rules, pipeline_cfg, now)
    report.dropped.update({f"prefilter_{key}": value for key, value in dropped.items()})
    report.candidates = len(candidates)
    report.bodies = enrich_bodies(candidates, pipeline_cfg)

    if llm is not None and llm.enabled:
        scored, llm_errors = score_items(
            llm, candidates, llm_cfg, pipeline_cfg, now, recent_titles=_recent_titles(state, now)
        )
        report.scored = len(scored)
        for index, error in enumerate(llm_errors):
            report.errors[f"llm:{index}"] = error
            log.warning("llm: %s", error)
    else:
        scored = sorted(candidates, key=lambda it: it.heuristic, reverse=True)
        report.errors["llm"] = "GOOGLE_API_KEY не задан — скоринг пропущен"

    report.duplicates = _drop_duplicate_stories(scored, llm, llm_cfg, pipeline_cfg, report)
    state.set_queue(_merge_queue(state, scored, pipeline_cfg))
    report.queued = len(state.queue)
    _roll_day(state, publish_cfg, now)

    can_fallback = bool(settings.get("fallback.publish_without_llm", False))
    if (llm is None or not llm.enabled) and not can_fallback:
        report.errors["publish"] = "нет LLM-ключа: темы остались в очереди, публикация отменена"
    else:
        _drain_queue(
            state,
            llm=llm,
            tg=tg,
            chat_id=chat_id,
            publish_cfg=publish_cfg,
            llm_cfg=llm_cfg,
            pipeline_cfg=pipeline_cfg,
            media_cfg=settings.section("media"),
            settings=settings,
            report=report,
            dry_run=dry_run,
            force=force_publish,
            now=now,
        )

    deduper.prune(now, float(pipeline_cfg.get("state_seen_ttl_days", 30)))
    state.prune(now, float(pipeline_cfg.get("state_seen_ttl_days", 30)), int(pipeline_cfg.get("state_seen_max", 20000)))
    state.data["last_success_ts"] = now
    if not dry_run:
        prune_media(float(settings.get("media.keep_days", 3)))
    _sync_llm_usage(state, llm, now)
    return report


def _recent_titles(state: State, now: float, hours: float = 72.0, limit: int = 30) -> list[str]:
    """Опубликованное за 72 ч + то, что уже ждёт своей очереди.

    Дедупликация по URL и заголовку не ловит пересказ того же сюжета другими словами, а выходит так
    почти всегда: у темы два-три источника с разными заголовками. Список recent даёт модели шанс
    сказать novel=false и не пустить одну новость в канал дважды.
    """
    since = now - hours * 3600
    done = [str(row.get("title", ""))[:140] for row in state.published if row.get("ts", 0) >= since]
    queued = [str(item.title)[:140] for item in state.queue]
    return (list(reversed(done)) + queued)[:limit]


def _drop_duplicate_stories(
    scored: list[Item], llm: Gemini | None, llm_cfg: dict[str, Any], pipeline_cfg: dict[str, Any],
    report: RunReport,
) -> int:
    """Снимает пересказы одного сюжета среди финалистов — до того, как они попадут в очередь."""
    if llm is None or not llm.enabled:
        return 0
    threshold = int(pipeline_cfg.get("publish_score_min", 62))
    finalists = [item for item in scored if (item.score or 0) >= threshold]
    if len(finalists) < 2:
        return 0
    _, removed = consolidate(llm, finalists, llm_cfg)
    if not removed:
        return 0
    blocked = {item.uid for item in removed}
    scored[:] = [item for item in scored if item.uid not in blocked]
    for item in removed:
        report.skipped.append([item.title[:120], "повтор сюжета, который уже есть среди отобранных"])
    return len(removed)


def _merge_queue(state: State, scored: list[Item], cfg: dict[str, Any]) -> list[Item]:
    """Порог важности + актуальная очередь: не больше queue_max тем, лучшие сверху."""
    threshold = int(cfg.get("publish_score_min", 62))
    known = {item.uid for item in state.queue} | {row.get("uid", "") for row in state.published}
    fresh = [
        item for item in scored if (item.score or 0) >= threshold and item.uid not in known and item.novel
    ]
    for item in fresh:
        item.body = item.body[: int(cfg.get("body_chars", 6000))]
    merged = state.queue + fresh
    merged.sort(key=lambda it: (-(it.score or 0), -it.heuristic, -it.published_at))
    return merged[: int(cfg.get("queue_max", 25))]


def _roll_day(state: State, publish_cfg: dict[str, Any], now: float) -> None:
    today = day_key(str(publish_cfg.get("tz", "Europe/Moscow")), now)
    counters = state.data["counters"]
    if counters.get("day") != today:
        counters["day"] = today
        counters["published_today"] = 0


def _drain_queue(
    state: State,
    *,
    llm: Gemini | None,
    tg: Telegram | None,
    chat_id: str,
    publish_cfg: dict[str, Any],
    llm_cfg: dict[str, Any],
    pipeline_cfg: dict[str, Any],
    media_cfg: dict[str, Any],
    settings: Any,
    report: RunReport,
    dry_run: bool,
    force: bool,
    now: float,
) -> None:
    """Берём из очереди ровно столько тем, сколько позволяет бюджет публикаций."""
    queue = state.queue
    budget = int(publish_cfg.get("max_per_run", 1))
    drafts_limit = 3 if dry_run else budget
    gap_checked = False
    while queue and len(report.published) < budget and len(report.drafts) < drafts_limit:
        if not force and not dry_run:
            # пауза проверяется один раз за запуск: иначе первый же пост заблокировал бы второй
            allowed, reason = publish_allowed(state.data, publish_cfg, now, check_gap=not gap_checked)
            if not allowed:
                report.deferred = reason
                log.info("публикация отложена: %s", reason)
                break
            gap_checked = True
        item = queue.pop(0)
        post, refusal = write_post(llm, item, llm_cfg, pipeline_cfg, footer=str(publish_cfg.get("footer", "")))
        if post is None:
            report.skipped.append([item.title[:120], refusal])
            log.info("тема пропущена: %s — %s", item.title[:80], refusal)
            if refusal.startswith("llm:"):
                report.errors["llm_write"] = refusal
                queue.insert(0, item)  # тема живая, модели нет: вернуть в начало очереди, а не потерять
                break
            continue
        report.drafts.append(post.text)
        if dry_run:
            # в предпросмотре генерацию по умолчанию не включаем: на локальной GPU она минут десять
            preview_cfg = {
                **media_cfg,
                "image": {**(media_cfg.get("image") or {}), "generate": bool(media_cfg.get("dry_generate"))},
            }
            media = _try_media(item, preview_cfg, llm, settings)
            kind = media.kind if media.used else "text"
            report.media[kind] = report.media.get(kind, 0) + 1
            report.media_note.append(f"{item.title[:60]} → {kind}: {media.note}")
            continue
        if tg is None or not chat_id:
            report.errors["publish"] = "BOT_TOKEN/CHAT_ID не заданы — пост остался в очереди"
            queue.insert(0, item)
            break
        media = _try_media(item, media_cfg, llm, settings)
        sent_at = time.time()
        message_id = publish_one(tg, state, item, post, chat_id=chat_id, media=media, now=sent_at)
        kind = media.kind if media and media.used else "text"
        report.media[kind] = report.media.get(kind, 0) + 1
        report.published.append(
            {
                "uid": item.uid,
                "url": item.url,
                "title": post.title,
                "score": post.score,
                "media": kind,
                "message_id": message_id,
                "ts": sent_at,
            }
        )
        now = sent_at + 1
        if len(report.published) < budget and queue:
            # два поста за запуск должны расходиться по времени в ленте, а не идти с одной минуты
            gap_seconds = float(publish_cfg.get("intra_run_gap_seconds", 120))
            if gap_seconds > 0:
                log.info("пауза %.0f с перед следующим постом", gap_seconds)
                time.sleep(gap_seconds)
    state.set_queue(queue)


def _try_media(item: Item, media_cfg: dict[str, Any], llm: Gemini | None, settings: Any) -> Media:
    try:
        return prepare_media(item, media_cfg, llm, settings)
    except Exception as exc:  # noqa: BLE001 — картинка не повод ронять пост
        log.warning("медиа: %s", exc)
        return Media(note=f"ошибка медиа: {exc}"[:120])


def _sync_llm_usage(state: State, llm: Gemini | None, now: float) -> None:
    """Считаем запросы Gemini на сутки: без этого дневной лимит бесплатного тарифа не срабатывает.

    Сброс на новый день не должен «съедать» счётчик текущего запуска — иначе requests всегда 0 и
    daily_request_cap никогда не наступает.
    """
    if llm is None:
        return
    day = day_key("UTC", now)
    usage = state.llm_usage
    if usage.get("day") != day:
        state.data["llm"] = {"day": day, "requests": 0, "prompt_tokens": 0, "output_tokens": 0}
        usage = state.llm_usage
    usage["requests"] = int(usage.get("requests", 0)) + llm.run_requests
    usage["prompt_tokens"] = int(usage.get("prompt_tokens", 0)) + llm.prompt_tokens
    usage["output_tokens"] = int(usage.get("output_tokens", 0)) + llm.output_tokens


def missing_config(settings: Any) -> list[str]:
    problems = []
    if not settings.bot_token:
        problems.append("BOT_TOKEN")
    if not settings.chat_id:
        problems.append("CHAT_ID")
    if not settings.api_key:
        problems.append("GOOGLE_API_KEY")
    return problems
