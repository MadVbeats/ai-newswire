from __future__ import annotations

import html
import json
import time
from pathlib import Path
from typing import Any

from .render import CATEGORY_TAGS
from .state import State

PREVIEW_DIR = Path(__file__).resolve().parent.parent / "preview"


def preview_html(report: dict[str, Any], queue: list[dict[str, Any]], published: list[dict[str, Any]]) -> str:
    """Локальный предпросмотр запуска: очередь, черновики постов, статистика отсева."""
    created = time.strftime("%Y-%m-%d %H:%M", time.localtime(report.get("ts", time.time())))
    drafts = "".join(
        f'<article class="post"><pre>{html.escape(text)}</pre></article>' for text in report.get("drafts", [])
    ) or '<p class="muted">Черновиков нет — бюджет публикации не выбран или темы ниже порога.</p>'
    rows = "".join(
        "<tr><td>{score}</td><td>{cat}</td><td><a href=\"{url}\">{title}</a></td><td>{src}</td><td>{age}</td></tr>".format(
            score=item.get("score") if item.get("score") is not None else "-",
            cat=CATEGORY_TAGS.get(item.get("category", "other"), "#ит"),
            url=html.escape(item.get("url", "")),
            title=html.escape(item.get("title", "")[:120]),
            src=html.escape(item.get("source_name", "")),
            age=f"{(time.time() - float(item.get('published_at') or 0)) / 3600:.1f} ч",
        )
        for item in queue
    )
    pub = "".join(
        f"<li>{html.escape(str(row.get('title', '')))} <span class='muted'>{row.get('score', '')}</span></li>"
        for row in published
    ) or "<li class='muted'>пусто</li>"
    dropped = "".join(
        f"<tr><td>{html.escape(key)}</td><td>{value}</td></tr>"
        for key, value in sorted(report.get("dropped", {}).items(), key=lambda kv: -kv[1])
    )
    errors = "".join(
        f"<li><code>{html.escape(key)}</code> — {html.escape(str(value))}</li>"
        for key, value in report.get("errors", {}).items()
    ) or "<li class='muted'>ошибок нет</li>"
    media_stats = report.get("media") or {}
    media_notes = "".join(
        f"<li>{html.escape(note)}</li>" for note in report.get("media_note", [])
    ) or "<li class='muted'>заметок нет</li>"
    stats = {
        "собрали": report.get("fetched", 0),
        "уникальных": report.get("novel", 0),
        "кандидатов": report.get("candidates", 0),
        "с текстом": report.get("bodies", 0),
        "оценено": report.get("scored", 0),
        "в очереди": report.get("queued", 0),
        "с медиа": sum(value for key, value in media_stats.items() if key != "text"),
        "опубликовано": len(published),
    }
    cards = "".join(
        f'<div class="card"><span>{html.escape(key)}</span><b>{value}</b></div>' for key, value in stats.items()
    )
    return f"""<!doctype html>
<meta charset="utf-8">
<title>ai-newswire · запуск {created}</title>
<style>
:root {{ color-scheme: dark; }}
body {{ margin:0; padding:32px; background:#12141a; color:#e8ebf2; font:15px/1.6 -apple-system,"Segoe UI",Roboto,sans-serif; }}
h1 {{ font-size:22px; margin:0 0 4px; }} h2 {{ font-size:16px; margin:32px 0 12px; color:#9fb0d0; }}
.muted {{ color:#7f8aa3; }} .wrap {{ max-width:1080px; margin:0 auto; }}
.cards {{ display:flex; flex-wrap:wrap; gap:12px; margin:20px 0; }}
.card {{ background:#191d27; border:1px solid #262c3b; border-radius:12px; padding:14px 18px; min-width:120px; }}
.card span {{ display:block; font-size:12px; color:#8b97b3; text-transform:uppercase; letter-spacing:.04em; }}
.card b {{ font-size:24px; }}
table {{ width:100%; border-collapse:collapse; font-size:14px; }}
th,td {{ text-align:left; padding:8px 10px; border-bottom:1px solid #242a38; }}
a {{ color:#74a8ff; text-decoration:none; }}
.post {{ background:#191d27; border:1px solid #262c3b; border-radius:14px; padding:6px 18px; margin:12px 0; }}
pre {{ white-space:pre-wrap; font:14px/1.55 ui-monospace,"Cascadia Mono",Consolas,monospace; margin:12px 0; }}
ul {{ padding-left:20px; }}
</style>
<div class="wrap">
<h1>ai-newswire · запуск {created}</h1>
<p class="muted">Отчёт автоматического пайплайна новостного Telegram-канала.</p>
<div class="cards">{cards}</div>
<h2>Очередь тем</h2>
<table><thead><tr><th>балл</th><th>кат.</th><th>тема</th><th>источник</th><th>возраст</th></tr></thead>
<tbody>{rows or '<tr><td colspan="5" class="muted">очередь пуста</td></tr>'}</tbody></table>
<h2>Черновики постов</h2>
{drafts}
<h2>Опубликовано в этом запуске</h2>
<ul>{pub}</ul>
<h2>Медиа в постах</h2>
<p class="muted">{html.escape(", ".join(f"{key}: {value}" for key, value in media_stats.items()) or "медиа не подбиралось")}</p>
<ul>{media_notes}</ul>
<h2>Отсев</h2>
<table><tbody>{dropped or '<tr><td class="muted">нет данных</td></tr>'}</tbody></table>
<h2>Ошибки</h2>
<ul>{errors}</ul>
</div>
"""


def write_preview(report: dict[str, Any], state: State) -> Path:
    PREVIEW_DIR.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M", time.localtime(report.get("ts", time.time())))
    path = PREVIEW_DIR / f"run-{stamp}.html"
    path.write_text(
        preview_html(report, state.data.get("queue", []), report.get("published", [])), encoding="utf-8"
    )
    return path


def status_text(state: State, report: dict[str, Any]) -> str:
    """Короткий текстовый статус для логов и служебных сообщений в личку."""
    counters = state.data.get("counters", {})
    llm = state.data.get("llm", {})
    last = state.published[-1] if state.published else None
    lines = [
        "ai-newswire: статус",
        f"  в очереди: {len(state.data.get('queue', []))}",
        f"  сегодня опубликовано: {counters.get('published_today', 0)}",
        f"  Gemini запросов за сутки: {llm.get('requests', 0)}",
        f"  последний пост: {last['title'][:70] if last else 'нет'}",
        f"  запуск: собрано {report.get('fetched', 0)}, уникальных {report.get('novel', 0)}, "
        f"оценено {report.get('scored', 0)}, опубликовано {len(report.get('published', []))}",
    ]
    if report.get("deferred"):
        lines.append(f"  отложено: {report['deferred']}")
    errors = report.get("errors") or {}
    if errors:
        lines.append("  ошибки:")
        lines.extend(f"    {key}: {json.dumps(value, ensure_ascii=False) if not isinstance(value, str) else value}" for key, value in list(errors.items())[:6])
    return "\n".join(lines)
