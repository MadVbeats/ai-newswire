from __future__ import annotations

import json
import logging
from typing import Any

import httpx

from .body import extract_body
from .config import CONFIG_DIR, load_prompt
from .llm import Gemini, LLMError
from .render import MAX_POST_LEN, render_post
from .textutil import clean_title, collapse_ws, truncate

log = logging.getLogger("newswire.interactive")

MAX_OPTIONS = 10


def load_tools() -> list[dict[str, Any]]:
    import yaml

    path = CONFIG_DIR / "tools.yaml"
    if not path.exists():
        return []
    return [t for t in (yaml.safe_load(path.read_text(encoding="utf-8")) or {}).get("tools", []) if t.get("id")]


def find_tool(tool_id: str) -> dict[str, Any] | None:
    return next((t for t in load_tools() if t.get("id") == tool_id), None)


def pricing_facts(tool: dict[str, Any], llm: Gemini, cfg: dict[str, Any], timeout: float = 25.0) -> str:
    """Что сервис реально даёт бесплатно — вытаскивается со страницы тарифов, а не из памяти модели.

    Бесплатные лимиты меняются каждые несколько недель, и соврать про них в мастер-классе
    хуже, чем не выложить пост. Поэтому источник правды — живой текст страницы.
    """
    url = str(tool.get("pricing") or tool.get("url") or "")
    if not url:
        return ""
    try:
        with httpx.Client(timeout=timeout, follow_redirects=True) as client:
            resp = client.get(url)
            if resp.status_code >= 400 or "html" not in resp.headers.get("content-type", ""):
                return ""
            text = extract_body(resp.text[:800_000], url)
    except (httpx.HTTPError, OSError) as exc:
        log.info("страница тарифов %s недоступна: %s", url, exc)
        return ""
    if len(text) < 200:
        return ""
    try:
        data = llm.json(
            system=load_prompt("pricing"),
            user=json.dumps({"service": tool.get("name"), "page": truncate(text, 6000)}, ensure_ascii=False),
            task="score",
            temperature=0.1,
            max_output_tokens=700,
        )
    except LLMError as exc:
        log.info("не удалось разобрать страницу тарифов: %s", exc)
        return ""
    if not isinstance(data, dict) or not data.get("found"):
        return ""
    bits = [str(x).strip() for x in (data.get("free") or []) if str(x).strip()]
    return "; ".join(bits)[:400]


def make_poll(
    llm: Gemini,
    cfg: dict[str, Any],
    *,
    topic: str = "",
    tool: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], str]:
    """Квиз-вопрос по теме или сервису. Возвращает (payload для sendPoll, причину отказа)."""
    context = topic or (f"{tool.get('name')}: {tool.get('does')}" if tool else "")
    if not context:
        return {}, "нужна тема или сервис"
    try:
        data = llm.json(
            system=load_prompt("poll"),
            user=json.dumps({"topic": context[:600]}, ensure_ascii=False),
            task="score",
            temperature=float(cfg.get("temperature", 0.6)),
            max_output_tokens=700,
        )
    except LLMError as exc:
        return {}, f"llm: {exc}"
    if not isinstance(data, dict):
        return {}, "модель вернула не объект"
    question = clean_title(str(data.get("question") or ""))[:280]
    options = [str(o).strip()[:120] for o in (data.get("options") or []) if str(o).strip()]
    if not question or len(options) < 3:
        return {}, "мало вариантов или нет вопроса"
    options = options[:MAX_OPTIONS]
    correct = data.get("correct")
    payload: dict[str, Any] = {
        "question": question,
        "options": options,
        "explanation": str(data.get("explanation") or "").strip()[:360],
        "quiz": bool(cfg.get("as_quiz", True)),
        "correct": None,
    }
    if payload["quiz"]:
        try:
            index = int(correct)
        except (TypeError, ValueError):
            index = -1
        if 0 <= index < len(options):
            payload["correct"] = index
        else:
            # квиз без корректного ответа Telegram не примет — превращаем в обычный опрос
            payload["quiz"] = False
    return payload, ""


def render_tutorial(tool: dict[str, Any], data: dict[str, Any], limits: str, cfg: dict[str, Any]) -> str:
    """HTML мастер-класса: заголовок, зачем, шаги, честная сноска про лимит и дату проверки."""
    title = clean_title(str(data.get("title") or f"{tool.get('name')}: {tool.get('task')}"))
    paragraphs: list[str] = []
    why = str(data.get("why") or "").strip()
    if why:
        paragraphs.append(why)
    steps = [str(s).strip() for s in (data.get("steps") or []) if str(s).strip()]
    if steps:
        paragraphs.append(" → ".join(steps[:6]))
    result = str(data.get("result") or "").strip()
    if result:
        paragraphs.append(result)
    note = limits or str(tool.get("note") or "")
    footer_bits = [f"Бесплатно: {note}" if note else "Лимиты тарифа — на странице сервиса"]
    if cfg.get("show_checked_date", True) and tool.get("checked"):
        footer_bits.append(f"проверено {tool['checked']}")
    if cfg.get("referral_enabled") and tool.get("ref"):
        paragraphs.append(f"Регистрация: {tool['ref']}")
        paragraphs.append("Партнёрская ссылка: переход и регистрация дают каналу вознаграждение.")
    return render_post(
        title=title,
        paragraphs=paragraphs,
        url=tool.get("ref") if (cfg.get("referral_enabled") and tool.get("ref")) else tool.get("url", ""),
        source_name=tool.get("name", "Сервис"),
        category="tools",
        footer=" · ".join(footer_bits),
    )


def make_tutorial(
    llm: Gemini, tool: dict[str, Any], cfg: dict[str, Any], *, limits: str = ""
) -> tuple[str, str]:
    """Черновик мастер-класса. limits — факты со страницы тарифов; без них пост не собираем."""
    if not limits:
        return "", "не удалось прочитать условия бесплатного тарифа — нужен человек"
    try:
        data = llm.json(
            system=load_prompt("tutorial"),
            user=json.dumps(
                {
                    "service": tool.get("name"),
                    "does": tool.get("does"),
                    "task": tool.get("task"),
                    "free_tier": limits,
                    "url": tool.get("url"),
                },
                ensure_ascii=False,
            ),
            task="write",
            temperature=float(cfg.get("temperature", 0.6)),
            max_output_tokens=1400,
        )
    except LLMError as exc:
        return "", f"llm: {exc}"
    if not isinstance(data, dict):
        return "", "модель вернула не объект"
    text = render_tutorial(tool, data, limits, cfg)
    if len(text) > MAX_POST_LEN:
        return collapse_ws(text)[:MAX_POST_LEN], ""
    return text, ""
