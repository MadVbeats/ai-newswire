from __future__ import annotations

import argparse
import logging
import sys
import time
from pathlib import Path
from typing import Any

from .config import STATE_DIR, load_rules, load_settings, load_sources
from .dedup import Deduper
from .fetch import collect
from .llm import Gemini
from .media import gateway_alive, generate_image, image_prompt
from .pipeline import missing_config, run
from .prefilter import prefilter
from .publish import alert, media_dir, publish_one
from .report import status_text, write_preview
from .scheduler import day_key
from .state import State
from .telegram_api import Telegram, TelegramError
from .writer import write_digest, write_post

log = logging.getLogger("newswire.cli")


def _force_utf8_output() -> None:
    """Посты содержат эмодзи, а консоль Windows при перенаправлении в файл живёт в cp1251.

    Без этого print черновика падает с UnicodeEncodeError — на Linux-раннере Actions такого нет.
    """
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError, OSError):
            pass


def _setup_logging(level: str) -> None:
    _force_utf8_output()
    logging.basicConfig(
        level=getattr(logging, (level or "INFO").upper(), logging.INFO),
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        stream=sys.stderr,
    )
    # httpx пишет каждую строку "HTTP Request: GET ..." — с 40 источниками это засоряет лог Actions
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)


def _state(settings: Any) -> State:
    path = Path(settings.env.get("STATE_PATH", "")) if settings.env.get("STATE_PATH") else STATE_DIR / "state.json"
    return State.load(path)


def _gemini(settings: Any, state: State) -> Gemini:
    llm_cfg = settings.section("llm")
    usage = state.llm_usage
    return Gemini(
        settings.api_key,
        score_model=str(llm_cfg.get("score_model", "gemini-3.5-flash-lite")),
        write_model=str(llm_cfg.get("write_model", "gemini-3.5-flash")),
        fallbacks={key: list(value or []) for key, value in (llm_cfg.get("model_fallbacks") or {}).items()},
        thinking=dict(llm_cfg.get("thinking") or {}),
        daily_cap=int(llm_cfg.get("daily_request_cap", 400)),
        retries=int(llm_cfg.get("retries", 3)),
        call_budget=float(llm_cfg.get("call_budget", 150)),
        write_call_budget=float(llm_cfg.get("write_call_budget", 300)),
        backoff=list(llm_cfg.get("retry_backoff", [10, 30, 90])),
        requests_used=int(usage.get("requests", 0)) if usage.get("day") == day_key("UTC") else 0,
    )


def _tg(settings: Any) -> Telegram | None:
    return Telegram(settings.bot_token) if settings.bot_token else None


def cmd_run(args: argparse.Namespace) -> int:
    settings = load_settings()
    state = _state(settings)
    report = run(
        state,
        settings,
        llm=_gemini(settings, state) if not args.no_llm else None,
        tg=None if args.no_publish else _tg(settings),
        chat_id="" if args.no_publish else settings.chat_id,
        dry_run=args.dry_run,
        kinds=args.kinds.split(",") if args.kinds else None,
        force_publish=args.force,
    )
    payload = report.to_dict()
    if not args.no_save:
        state.add_run(payload, int(settings.get("logging.runs_history", 40)))
        if not args.dry_run:
            state.save()
    print(status_text(state, payload))
    if report.media or report.media_note:
        print("медиа:", report.media or {})
        for note in report.media_note[:6]:
            print("  ·", note)
    for draft in report.drafts:
        print("\n----- черновик -----\n" + draft)
    if args.preview:
        path = write_preview(payload, state)
        print(f"\nпредпросмотр: {path}")
    critical = [key for key in report.errors if key.startswith(("fetch:", "llm", "publish"))]
    _maybe_stale_alert(settings, state, report.errors)
    return 1 if critical and not args.dry_run else 0


def _maybe_stale_alert(settings: Any, state: State, errors: dict[str, str]) -> None:
    hours = float(settings.get("fallback.alert_after_hours", 12))
    last = float(state.data.get("last_publish_ts", 0) or 0)
    if last and time.time() - last > hours * 3600:
        alert(_tg(settings), settings.admin_chat_id, f"⚠️ канал молчит {int((time.time() - last) / 3600)} ч")


def cmd_fetch(args: argparse.Namespace) -> int:
    """Только сбор и грубая фильтрация — показывает, что реально приходит с источников."""
    settings = load_settings()
    state = _state(settings)
    collected = collect(
        load_sources(),
        settings.env,
        kinds=args.kinds.split(",") if args.kinds else None,
        only=set(args.only.split(",")) if args.only else None,
        cursors=state.cursors,
        timeout=float(settings.get("pipeline.fetch_timeout", 25)),
        workers=int(settings.get("pipeline.fetch_workers", 8)),
    )
    items = collected.items
    deduped = Deduper(state.clusters, state.seen, window_hours=72).process(items, time.time())
    kept, dropped = prefilter(deduped, load_rules(), settings.section("pipeline"), time.time())
    print(f"собрано {len(items)}, уникальных {len(deduped)}, кандидатов {len(kept)}")
    for index, item in enumerate(kept[: args.top], start=1):
        age = item.age_hours(time.time())
        print(f"{index:2}. [{item.heuristic:6.1f}] {age:5.1f}ч {item.source_name[:18]:18} {item.title[:96]}")
    if dropped:
        print("отсев:", dropped)
    if collected.empty:
        print("пустые источники:", ", ".join(collected.empty))
    if collected.errors:
        print("ошибки:", collected.errors)
    return 0


def cmd_doctor(args: argparse.Namespace) -> int:
    """Проверка окружения перед первым запуском: ключи, канал, Gemini, источники."""
    settings = load_settings()
    problems = missing_config(settings)
    print("ai-newswire doctor")
    print(f"  BOT_TOKEN: {'ok' if settings.bot_token else 'нет'}")
    print(f"  CHAT_ID:   {settings.chat_id or 'нет'}")
    print(f"  GOOGLE_API_KEY: {'ok' if settings.api_key else 'нет'}")
    sources = load_sources()
    print(f"  источники: {sources.enabled_kinds()} rss={len(sources.rss)} hn={len(sources.hn)} reddit={len(sources.reddit)}")
    media_cfg = settings.section("media")
    image_cfg = media_cfg.get("image") or {}
    base = str(image_cfg.get("base_url", ""))
    if media_cfg.get("attach_media", True) and image_cfg.get("generate"):
        alive = gateway_alive(base)
        print(f"  freefield: {base} — {'готов' if alive else 'не отвечает (генерация будет пропущена)'}")
        if not alive:
            print(f"    запуск: python tools/local_backend.py serve D:\\AI\\freefield-comfy --port "
                  f"{base.rsplit(':', 1)[-1]} -- --lowvram")
    if settings.bot_token:
        try:
            tg = Telegram(settings.bot_token)
            me = tg.get_me()
            print(f"  бот: @{me.get('username')}")
            if settings.chat_id:
                chat = tg.check_channel(settings.chat_id)
                allowed = chat.get("can_send_message") or "getChat не отдаёт права — нужен --test-post"
                print(f"  канал: {chat.get('title')} (тип {chat.get('type')}, публикация: {allowed})")
                if args.test_post:
                    tg.ping(settings.chat_id)
                    print("  тест-пост: опубликован и удалён — права подтверждены")
        except TelegramError as exc:
            problems.append(f"telegram: {exc}")
            print(f"  telegram: ОШИБКА {exc}")
    if settings.api_key:
        state = _state(settings)
        try:
            data = _gemini(settings, state).json(
                system="Отвечай строго JSON.", user='{"q":"1+1"}', task="score", max_output_tokens=64
            )
            print(f"  gemini: ok, ответ {data}")
        except Exception as exc:  # noqa: BLE001
            problems.append(f"gemini: {exc}")
            print(f"  gemini: ОШИБКА {exc}")
    print("  проблемы:", problems or "нет")
    return 1 if problems else 0


def cmd_publish(args: argparse.Namespace) -> int:
    """Принудительно отдать одну тему из очереди прямо сейчас (мимо окон и пауз)."""
    settings = load_settings()
    state = _state(settings)
    if not state.queue:
        print("очередь пуста — сначала выполни run")
        return 1
    queue = state.queue
    item = next((row for row in queue if row.uid == args.uid), queue[0]) if args.uid else queue[0]
    llm = _gemini(settings, state)
    media_cfg = settings.section("media")
    if args.no_media:
        media_cfg = {**media_cfg, "attach_media": False}
    post, refusal = write_post(llm, item, settings.section("llm"), settings.section("pipeline"))
    if post is None:
        print(f"не получилось: {refusal}")
        return 1
    print(post.text)
    if args.dry_run:
        media = _try_media_safe(item, media_cfg, llm, settings)
        print(f"\nмедиа: {media.kind or 'текст без картинки'} — {media.note or 'без замечаний'}")
        _sync(state, llm)
        return 0
    tg = _tg(settings)
    if tg is None or not settings.chat_id:
        print("нет BOT_TOKEN/CHAT_ID")
        return 1
    media = _try_media_safe(item, media_cfg, llm, settings)
    publish_one(tg, state, item, post, chat_id=settings.chat_id, media=media, now=time.time())
    state.set_queue([row for row in queue if row.uid != item.uid])
    _sync(state, llm)
    print(f"опубликовано ({media.kind or 'текст'})")
    return 0


def _try_media_safe(item: Any, media_cfg: dict[str, Any], llm: Any, settings: Any) -> Any:
    from .media import Media
    from .publish import prepare_media

    try:
        return prepare_media(item, media_cfg, llm, settings)
    except Exception as exc:  # noqa: BLE001
        print(f"медиа не получилось: {exc}")
        return Media(note=f"ошибка: {exc}"[:120])


def cmd_image(args: argparse.Namespace) -> int:
    """Проверка генератора одной командой: картинку по промпту или под тему из очереди."""
    settings = load_settings()
    media_cfg = settings.section("media")
    image_cfg = media_cfg.get("image") or {}
    base = str(image_cfg.get("base_url", ""))
    print(f"Freefield: {base} — {'доступен' if gateway_alive(base) else 'НЕ отвечает'}")
    if not gateway_alive(base):
        print(
            "запусти бэкенд: python tools/local_backend.py serve D:\\AI\\freefield-comfy "
            f"--port {base.rsplit(':', 1)[-1]} -- --lowvram"
        )
        return 1
    state = _state(settings)
    llm = _gemini(settings, state)
    if args.topic:
        item = next((row for row in state.queue if row.uid.startswith(args.topic)), None)
        if item is None:
            print("тема с таким uid не найдена в очереди (newswire status -v)")
            return 1
        prompt = image_prompt(item, image_cfg, llm)
    else:
        prompt = args.prompt or str(image_cfg.get("style", ""))
    print(f"промпт: {prompt[:200]}")
    started = time.time()
    path, error = generate_image(prompt, image_cfg, media_dir(settings), "test")
    if error:
        print(f"ошибка: {error}")
        return 1
    print(f"готово за {time.time() - started:.0f} с → {path}")
    _sync(state, llm)
    return 0


def cmd_digest(args: argparse.Namespace) -> int:
    """Ежедневный дайджест по опубликованным за сутки темам."""
    settings = load_settings()
    state = _state(settings)
    since = time.time() - float(args.hours) * 3600
    records = [row for row in state.published if float(row.get("ts", 0)) >= since]
    if len(records) < 3:
        print(f"за {args.hours} ч всего {len(records)} постов — дайджест не делаем")
        return 0
    llm = _gemini(settings, state)
    try:
        text = write_digest(llm, records, day_key(str(settings.get("publishing.tz", "Europe/Moscow"))), settings.section("llm"))
    except Exception as exc:  # noqa: BLE001
        print(f"дайджест не собран: {exc}")
        _sync(state, llm)
        return 1
    print(text)
    if not args.dry_run:
        tg = _tg(settings)
        if tg and settings.chat_id:
            tg.send(settings.chat_id, text, preview=False)
            print("опубликовано")
    _sync(state, llm)
    return 0


def _sync(state: State, llm: Gemini) -> None:
    """Плюсуем расход Gemini к счётчику суток (с переносом на новый день)."""
    from .pipeline import _sync_llm_usage

    _sync_llm_usage(state, llm, time.time())
    state.save()


def cmd_tools(args: argparse.Namespace) -> int:
    """Каталог сервисов для мастер-классов и проверка условий бесплатного тарифа."""
    from .interactive import find_tool, load_tools, pricing_facts

    settings = load_settings()
    cfg = settings.section("interactive")
    tools = load_tools()
    if not args.tool:
        print(f"сервисов в каталоге: {len(tools)}")
        for tool in tools:
            print(f"  {tool['id']:14} {str(tool.get('level','')):11} {str(tool.get('task',''))[:64]}")
        return 0
    tool = find_tool(args.tool)
    if tool is None:
        print(f"нет сервиса {args.tool} (newswire tools)")
        return 1
    state = _state(settings)
    limits = pricing_facts(tool, _gemini(settings, state), cfg)
    print(f"{tool['name']}: {'прочитано со страницы тарифов' if limits else 'ЛИМИТ НЕ ПОЛУЧЕН'}")
    print(f"  {limits or tool.get('url')}")
    _sync(state, _gemini(settings, state))
    return 0 if limits else 1


def cmd_poll(args: argparse.Namespace) -> int:
    """Квиз по теме или сервису из каталога."""
    from .interactive import find_tool, make_poll

    settings = load_settings()
    cfg = settings.section("interactive")
    state = _state(settings)
    llm = _gemini(settings, state)
    tool = find_tool(args.tool) if args.tool else None
    if args.tool and tool is None:
        print(f"нет сервиса {args.tool} (newswire tools)")
        return 1
    topic = args.topic
    if not topic and not tool:
        queue = state.queue
        if not queue:
            print("нужна --topic или --tool, либо сначала наполни очередь (newswire run)")
            return 1
        topic = queue[0].title
        print(f"тема взята из очереди: {topic[:80]}")
    payload, refusal = make_poll(llm, cfg, topic=topic, tool=tool)
    if not payload:
        print(f"квиз не собран: {refusal}")
        return 1
    print(f"вопрос: {payload['question']}")
    for index, option in enumerate(payload["options"]):
        print(f"   {index}) {option}")
    print(f"режим: {'квиз' if payload['quiz'] else 'опрос'} | пояснение: {payload['explanation'][:120]}")
    if args.dry_run:
        _sync(state, llm)
        return 0
    tg = _tg(settings)
    if tg is None or not settings.chat_id:
        print("нет BOT_TOKEN/CHAT_ID")
        return 1
    message_id = tg.send_poll(
        settings.chat_id,
        payload["question"],
        payload["options"],
        correct_option_id=payload.get("correct"),
        explanation=payload["explanation"],
        quiz=payload["quiz"],
        duration_days=int(cfg.get("poll_days", 2)),
    )
    print(f"опубликовано: message_id={message_id}")
    _sync(state, llm)
    return 0


def cmd_tutorial(args: argparse.Namespace) -> int:
    """Мастер-класс по сервису из каталога: лимиты берутся со страницы тарифов, не из памяти модели."""
    from .interactive import find_tool, make_tutorial, pricing_facts

    settings = load_settings()
    cfg = settings.section("interactive")
    tool = find_tool(args.tool)
    if tool is None:
        print(f"нет сервиса {args.tool} (newswire tools)")
        return 1
    state = _state(settings)
    llm = _gemini(settings, state)
    limits = pricing_facts(tool, llm, cfg)
    if not limits and not args.force_limits:
        print("условия бесплатного тарифа не прочитаны — пост не публикуем (см. newswire tools --tool ...)")
        return 1
    text, refusal = make_tutorial(llm, tool, cfg, limits=limits)
    if not text:
        print(f"мастер-класс не собран: {refusal}")
        return 1
    print(text)
    if args.dry_run:
        _sync(state, llm)
        return 0
    tg = _tg(settings)
    if tg is None or not settings.chat_id:
        print("нет BOT_TOKEN/CHAT_ID")
        return 1
    message_id = tg.send(settings.chat_id, text, preview=True)
    print(f"опубликовано: message_id={message_id}")
    _sync(state, llm)
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    settings = load_settings()
    state = _state(settings)
    last = state.runs[-1] if state.runs else {}
    print(status_text(state, last))
    if args.verbose:
        for item in state.queue:
            print(f"  [{item.score}] {item.title[:100]} · {item.source_name}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="newswire", description="Автоматический новостной канал в Telegram")
    parser.add_argument("--log-level", default=None)
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_run = sub.add_parser("run", help="полный цикл")
    p_run.add_argument("--dry-run", action="store_true", help="не публиковать и не писать state")
    p_run.add_argument("--force", action="store_true", help="игнорировать окна и паузы")
    p_run.add_argument("--no-publish", action="store_true", help="только сбор и скоринг")
    p_run.add_argument("--no-llm", action="store_true", help="без Gemini (эвристика)")
    p_run.add_argument("--no-save", action="store_true")
    p_run.add_argument("--kinds", default="", help="rss,hn,reddit,arxiv,huggingface,github_trending")
    p_run.add_argument("--preview", action="store_true", help="сохранить HTML-отчёт запуска")
    p_run.set_defaults(func=cmd_run)

    p_fetch = sub.add_parser("fetch", help="только источники")
    p_fetch.add_argument("--kinds", default="")
    p_fetch.add_argument("--only", default="", help="rss:habr-news,hn:hn-algolia")
    p_fetch.add_argument("--top", type=int, default=25)
    p_fetch.set_defaults(func=cmd_fetch)

    p_doctor = sub.add_parser("doctor", help="проверка ключей и канала")
    p_doctor.add_argument(
        "--test-post", action="store_true", help="опубликовать и сразу удалить служебное сообщение в канал"
    )
    p_doctor.set_defaults(func=cmd_doctor)

    p_publish = sub.add_parser("publish", help="отдать одну тему из очереди")
    p_publish.add_argument("--uid", default="")
    p_publish.add_argument("--dry-run", action="store_true")
    p_publish.add_argument("--no-media", action="store_true", help="не подбирать фото/видео")
    p_publish.set_defaults(func=cmd_publish)

    p_image = sub.add_parser("image", help="проверить генератор картинки")
    p_image.add_argument("--prompt", default="", help="свой промпт на английском")
    p_image.add_argument("--topic", default="", help="префикс uid темы из очереди — промпт соберёт модель")
    p_image.set_defaults(func=cmd_image)

    p_digest = sub.add_parser("digest", help="дайджест за сутки")
    p_digest.add_argument("--hours", type=float, default=24)
    p_digest.add_argument("--dry-run", action="store_true")
    p_digest.set_defaults(func=cmd_digest)

    p_tools = sub.add_parser("tools", help="каталог сервисов для мастер-классов")
    p_tools.add_argument("--tool", default="", help="id сервиса — проверить его бесплатный лимит")
    p_tools.set_defaults(func=cmd_tools)

    p_poll = sub.add_parser("poll", help="опрос или квиз в канал")
    p_poll.add_argument("--topic", default="", help="тема вопроса (по умолчанию — верх очереди)")
    p_poll.add_argument("--tool", default="", help="id сервиса из каталога")
    p_poll.add_argument("--dry-run", action="store_true", help="не публиковать")
    p_poll.set_defaults(func=cmd_poll)

    p_tutorial = sub.add_parser("tutorial", help="мастер-класс по сервису из каталога")
    p_tutorial.add_argument("--tool", required=True, help="id сервиса (newswire tools)")
    p_tutorial.add_argument("--dry-run", action="store_true", help="не публиковать")
    p_tutorial.add_argument(
        "--force-limits", action="store_true", help="писать и без прочитанной страницы тарифов (осторожно)"
    )
    p_tutorial.set_defaults(func=cmd_tutorial)

    p_status = sub.add_parser("status", help="состояние и статистика")
    p_status.add_argument("-v", "--verbose", action="store_true")
    p_status.set_defaults(func=cmd_status)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    settings = load_settings()
    _setup_logging(args.log_level or settings.env.get("LOG_LEVEL", "INFO"))
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
