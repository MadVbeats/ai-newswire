from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from newswire.llm import LLMError, extract_json
from newswire.render import render_post
from newswire.scheduler import day_key, in_window, parse_windows, publish_allowed
from newswire.state import State
from newswire.textutil import clean_title, cut_sentences, normalize_for_match, strip_tags, truncate


def test_extract_json_plain():
    assert extract_json('{"a": 1}') == {"a": 1}


def test_extract_json_with_fence_and_prose():
    raw = "Вот ответ:\n```json\n{\"items\": [{\"i\": 0, \"score\": 71}]}\n```\nГотово."
    assert extract_json(raw)["items"][0]["score"] == 71


def test_extract_json_garbage_raises():
    try:
        extract_json("извините, не могу")
    except LLMError:
        return
    raise AssertionError("ожидался LLMError")


def test_render_post_escapes_and_fits():
    text = render_post(
        title="GPT-6: <script>alert(1)</script>",
        paragraphs=["Короткий абзац.", "Ещё один абзац с & амперсандом."],
        url="https://example.com/a?b=1&c=2",
        source_name="TechCrunch",
        category="models",
    )
    assert "<script>" not in text
    assert "&lt;script&gt;" in text
    assert text.startswith("<b>")
    assert "#модели" in text
    assert len(text) <= 1024


def test_render_post_truncates_long_body_keeps_link():
    text = render_post(
        title="Заголовок",
        paragraphs=["Слово " * 400, "Второй абзац целиком."],
        url="https://example.com/very/long/link",
        source_name="Habr",
        category="dev",
    )
    assert len(text) <= 1000
    assert "https://example.com/very/long/link" in text
    assert text.count("<a href=") == 1


def test_render_post_cuts_at_sentence_boundary():
    long_paragraph = "Это первое предложение поста. " * 60
    text = render_post(
        title="Заголовок",
        paragraphs=[long_paragraph, "Второй абзац."],
        url="https://e.ru/a",
        source_name="E",
        category="dev",
    )
    body = text.split("\n\n")[1]
    assert body.endswith(".")
    assert "…" not in body


def test_render_post_drops_paragraph_that_does_not_fit():
    text = render_post(
        title="Тема",
        paragraphs=["Короткий первый абзац.", "Средний абзац. " * 60, "Финальный абзац."],
        url="https://e.ru/a",
        source_name="E",
        category="models",
    )
    assert "…" not in text
    assert "Короткий первый абзац." in text
    assert "Финальный абзац." not in text


def test_parse_windows_and_overnight():
    windows = parse_windows(["08:30-23:30", "bad spec"])
    assert windows == [(8, 30, 23, 30)]
    assert in_window(datetime(2026, 12, 12, 9, 0, tzinfo=ZoneInfo("UTC")), windows)
    assert not in_window(datetime(2026, 12, 12, 3, 0, tzinfo=ZoneInfo("UTC")), windows)
    night = parse_windows(["22:00-06:00"])
    assert in_window(datetime(2026, 12, 12, 23, 30, tzinfo=ZoneInfo("UTC")), night)
    assert in_window(datetime(2026, 12, 12, 5, 0, tzinfo=ZoneInfo("UTC")), night)
    assert not in_window(datetime(2026, 12, 12, 12, 0, tzinfo=ZoneInfo("UTC")), night)


def make_state(**overrides) -> dict:
    data = {
        "counters": {"day": day_key("Europe/Moscow"), "published_today": 0},
        "last_publish_ts": 0,
    }
    data.update(overrides)
    return data


CFG = {"tz": "Europe/Moscow", "windows": ["08:30-23:30"], "daily_max": 6, "min_gap_minutes": 90}


def test_publish_allowed_in_window():
    now = datetime(2026, 12, 12, 12, 0, tzinfo=ZoneInfo("Europe/Moscow")).timestamp()
    state = make_state(**{"counters": {"day": day_key("Europe/Moscow", now)}, "last_publish_ts": now - 7200})
    assert publish_allowed(state, CFG, now) == (True, "ok")


def test_publish_blocked_outside_window():
    now = datetime(2026, 12, 12, 4, 0, tzinfo=ZoneInfo("Europe/Moscow")).timestamp()
    state = make_state()
    state["counters"]["day"] = day_key("Europe/Moscow", now)
    allowed, reason = publish_allowed(state, CFG, now)
    assert not allowed
    assert "окна" in reason


def test_publish_blocked_by_daily_cap():
    now = datetime(2026, 12, 12, 12, 0, tzinfo=ZoneInfo("Europe/Moscow")).timestamp()
    state = make_state(**{"counters": {"day": day_key("Europe/Moscow", now), "published_today": 6}})
    allowed, reason = publish_allowed(state, CFG, now)
    assert not allowed
    assert "лимит" in reason


def test_publish_blocked_by_gap():
    now = datetime(2026, 12, 12, 12, 0, tzinfo=ZoneInfo("Europe/Moscow")).timestamp()
    state = make_state(**{"last_publish_ts": now - 300})
    state["counters"]["day"] = day_key("Europe/Moscow", now)
    allowed, reason = publish_allowed(state, CFG, now)
    assert not allowed
    assert "пауза" in reason


def test_gap_message_shows_minutes_not_seconds():
    """Осталось 60 из 90 минут — в статусе должно быть 60, а не 3600."""
    now = datetime(2026, 12, 12, 12, 0, tzinfo=ZoneInfo("Europe/Moscow")).timestamp()
    state = make_state(**{"last_publish_ts": now - 30 * 60})
    state["counters"]["day"] = day_key("Europe/Moscow", now)
    allowed, reason = publish_allowed(state, CFG, now)
    assert not allowed
    assert "пауза 60 мин" in reason


def test_day_key_uses_channel_timezone():
    now = datetime(2026, 12, 12, 0, 30, tzinfo=ZoneInfo("UTC")).timestamp()
    assert day_key("Europe/Moscow", now) == "2026-12-12"
    assert day_key("UTC", now) == "2026-12-12"


def test_state_roundtrip(tmp_path: Path):
    path = tmp_path / "state.json"
    state = State.load(path)
    state.mark_seen("abc123", 1_700_000_000)
    state.data["published"].append({"uid": "abc123", "title": "Пост", "ts": 1_700_000_000})
    state.save()
    reloaded = State.load(path)
    assert reloaded.seen["abc123"] == 1_700_000_000
    assert reloaded.published[0]["title"] == "Пост"


def test_state_prune_removes_old_seen(tmp_path: Path):
    state = State.load(tmp_path / "state.json")
    now = 1_700_000_000
    state.mark_seen("old", now - 100 * 86400)
    state.mark_seen("fresh", now - 3600)
    state.prune(now, ttl_days=30, cap=20000)
    assert "old" not in state.seen
    assert "fresh" in state.seen


def test_render_post_uses_gadgets_hashtag():
    from newswire.render import CATEGORY_TAGS

    assert CATEGORY_TAGS["gadgets"] == "#гаджеты"
    text = render_post(
        title="Смартфон с новой батареей",
        paragraphs=["Короткий абзац."],
        url="https://e.ru/1",
        source_name="3DNews",
        category="gadgets",
    )
    assert "#гаджеты" in text


def test_normalize_chat_accepts_username_and_numeric_id():
    from newswire.config import Settings, normalize_chat

    assert normalize_chat("neuronal_helper") == "@neuronal_helper"
    assert normalize_chat("@neuronal_helper") == "@neuronal_helper"
    assert normalize_chat("-1001234567890") == "-1001234567890"
    assert normalize_chat("  ") == ""
    assert Settings(env={"CHAT_ID": "neuronal_helper"}).chat_id == "@neuronal_helper"


def test_check_channel_blocks_restricted():
    from newswire.telegram_api import Telegram, TelegramError

    tg = Telegram("token")
    tg.call = lambda method, payload=None: {
        "type": "channel",
        "title": "К",
        "can_send_message": "restricted",
    }
    try:
        tg.check_channel("@c")
    except TelegramError:
        return
    raise AssertionError("ожидался TelegramError при restricted")


def test_source_label_prefers_article_domain_for_aggregators():
    from newswire.models import Item
    from newswire.writer import source_label

    hn_item = Item(
        uid="u1",
        url="https://posthog.com/blog/security-incident",
        title="PostHog got attacked",
        kind="hn",
        source_name="Hacker News",
    )
    assert source_label(hn_item) == "posthog.com"

    direct = Item(uid="u2", url="https://techcrunch.com/x", title="t", kind="rss", source_name="TechCrunch")
    assert source_label(direct) == "TechCrunch"

    discussion = Item(
        uid="u3",
        url="https://news.ycombinator.com/item?id=1",
        title="t",
        kind="hn",
        source_name="Hacker News",
    )
    assert source_label(discussion) == "Hacker News"


def test_strip_tags_and_clean_title():
    assert strip_tags("<p>Привет <b>мир</b></p>") == "Привет мир"
    assert clean_title("OpenAI выпустила Sora 3 - The Verge") == "OpenAI выпустила Sora 3"


def test_normalize_for_match_and_truncate():
    assert normalize_for_match("The new GPT-6 model is here!") == "gpt model here"
    assert truncate("абвгде ёжик", 8) == "абвгде…"
    assert cut_sentences("Первое предложение. Второе предложение.", 22) == "Первое предложение."


def test_state_queue_roundtrip_keeps_item_fields(tmp_path: Path):
    from newswire.models import Item

    state = State.load(tmp_path / "state.json")
    item = Item(uid="u1", url="https://x.ru/1", title="Заголовок", score=77, category="release", body="текст")
    state.set_queue([item])
    state.save()
    loaded = State.load(tmp_path / "state.json")
    assert loaded.queue[0].score == 77
    assert loaded.queue[0].category == "release"
    assert json.dumps(loaded.data["queue"], ensure_ascii=False)
