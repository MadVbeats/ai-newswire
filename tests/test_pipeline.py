from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import pytest

from newswire import pipeline
from newswire.fetch import CollectResult
from newswire.media import Media
from newswire.models import Item
from newswire.state import State

TITLES = [
    "OpenAI выпустила GPT-6 с контекстом в 2 млн токенов",
    "Google представила Gemini 3 для агентов",
    "Обнаружена критическая уязвимость в популярном cloud-провайдере",
]


class FakeGemini:
    """Подменяет Gemini: скоринг ставит баллы по порядку, райтер отдаёт готовый пост."""

    enabled = True
    requests_used = 0
    run_requests = 0
    prompt_tokens = 0
    output_tokens = 0

    def __init__(self, scores: list[int] | None = None, dups: bool = False, fail_write: bool = False) -> None:
        self.scores = scores or [92, 70, 55]
        self.dups = dups
        self.fail_write = fail_write

    def json(self, *, system: str, user: str, task: str = "score", **_: Any) -> Any:
        self.requests_used = int(self.requests_used) + 1
        self.run_requests = int(getattr(self, "run_requests", 0)) + 1
        payload = json.loads(user)
        if task == "score":
            rows = payload["items"]
            return {
                "items": [
                    {
                        "i": row["i"],
                        "score": self.scores[row["i"] % len(self.scores)],
                        "cat": "models",
                        "novel": True,
                        "why": "тест",
                    }
                    for row in rows
                ]
            }
        if task == "dedup":
            rows = payload["items"]
            if not self.dups or len(rows) < 2:
                return {"groups": []}
            return {"groups": [{"keep": rows[0]["i"], "dup": [rows[1]["i"]]}]}
        if self.fail_write:
            from newswire.llm import LLMError

            raise LLMError("дневной лимит запросов (400) исчерпан")
        return {
            "title": payload["title"][:60],
            "paragraphs": ["Первый абзац поста.", "Второй абзац поста."],
            "tags": ["#модели"],
            "confidence": 0.9,
        }


class FakeTelegram:
    def __init__(self) -> None:
        self.sent: list[tuple[str, str]] = []

    def send(self, chat_id: str, text: str, *, photo=None, preview=True) -> int:
        self.sent.append((chat_id, text))
        return 100 + len(self.sent)


def make_items(now: float) -> list[Item]:
    from newswire.dedup import item_uid

    items = []
    for index, title in enumerate(TITLES):
        url = f"https://techcrunch.com/2026/12/12/story-{index}"
        items.append(
            Item(
                uid=item_uid(url),
                url=url,
                title=title,
                excerpt="Новая веха для отрасли: названы цифры и сроки.",
                kind="rss",
                source_id="techcrunch",
                source_name="TechCrunch",
                weight=1.2,
                published_at=now - index * 600,
                fetched_at=now,
            )
        )
    return items


@pytest.fixture
def patched(monkeypatch, tmp_path: Path):
    # Полдень по МСК: иначе тесты зависят от времени суток (окна публикации 08:30-23:30).
    from datetime import datetime
    from zoneinfo import ZoneInfo

    now = datetime(2026, 12, 12, 12, 0, tzinfo=ZoneInfo("Europe/Moscow")).timestamp()
    monkeypatch.setattr(pipeline, "collect", lambda *a, **k: CollectResult(items=make_items(now)))
    monkeypatch.setattr(pipeline, "enrich_bodies", lambda *a, **k: 3)
    monkeypatch.setattr(pipeline, "_try_media", lambda item, cfg, llm, settings: Media())
    state = State.load(tmp_path / "state.json")
    state.data["tz"] = "Europe/Moscow"
    return state, now


def make_settings() -> Any:
    import yaml

    from newswire.config import CONFIG_DIR, Settings

    return Settings(
        raw=yaml.safe_load((CONFIG_DIR / "settings.yaml").read_text(encoding="utf-8")),
        env={"TZ_NAME": "Europe/Moscow"},
    )


def test_dry_run_builds_queue_and_drafts(patched) -> None:
    state, now = patched
    report = pipeline.run(state, make_settings(), llm=FakeGemini(), dry_run=True, now=now)
    assert report.fetched == 3
    assert report.candidates == 3
    assert report.scored == 3
    assert report.queued == 2  # 55-балльная тема ниже порога publish_score_min
    assert report.drafts and "<b>" in report.drafts[0]
    assert report.published == []


def test_publishes_one_post_and_updates_state(patched, monkeypatch) -> None:
    state, now = patched
    calls: list[dict[str, Any]] = []

    def fake_publish_one(tg, st, item, post, *, chat_id, media, now):  # noqa: ARG001
        calls.append({"uid": item.uid, "chat": chat_id, "title": post.title})
        st.data["published"].append({"uid": item.uid, "url": item.url, "title": post.title, "ts": now, "score": 92})
        st.data["last_publish_ts"] = now
        st.data["counters"]["published_today"] = st.data["counters"].get("published_today", 0) + 1
        return 7

    monkeypatch.setattr(pipeline, "publish_one", lambda *a, **k: fake_publish_one(*a, **k))
    monkeypatch.setattr(pipeline.time, "sleep", lambda value: None)
    today_key = pipeline.day_key("Europe/Moscow", now)
    state.data["counters"] = {"day": today_key, "published_today": 0}
    settings = make_settings()
    settings.raw["publishing"]["max_per_run"] = 1  # этот тест — про одиночный пост и обновление состояния
    report = pipeline.run(
        state,
        settings,
        llm=FakeGemini(),
        tg=FakeTelegram(),
        chat_id="@chan",
        now=now,
    )
    assert len(report.published) == 1
    assert calls and calls[0]["chat"] == "@chan"
    assert state.data["counters"]["published_today"] == 1
    assert len(state.queue) == 1  # одна тема осталась ждать следующего окна


def test_daily_cap_blocks_publishing(patched, monkeypatch) -> None:
    state, now = patched
    monkeypatch.setattr(pipeline, "publish_one", lambda *a, **k: 1)
    state.data["counters"] = {"day": pipeline.day_key("Europe/Moscow", now), "published_today": 6}
    report = pipeline.run(state, make_settings(), llm=FakeGemini(), tg=FakeTelegram(), chat_id="@c", now=now)
    assert report.published == []
    assert "лимит" in report.deferred


def test_gap_between_posts_blocks_publishing(patched, monkeypatch) -> None:
    state, now = patched
    monkeypatch.setattr(pipeline, "publish_one", lambda *a, **k: 1)
    state.data["counters"] = {"day": pipeline.day_key("Europe/Moscow", now), "published_today": 1}
    state.data["last_publish_ts"] = now - 60
    report = pipeline.run(state, make_settings(), llm=FakeGemini(), tg=FakeTelegram(), chat_id="@c", now=now)
    assert report.published == []
    assert "пауза" in report.deferred
    assert "publish" not in report.errors  # отсрочка по бюджету — не ошибка запуска


def test_second_run_suppresses_seen_topics(patched) -> None:
    state, now = patched
    settings = make_settings()
    pipeline.run(state, settings, llm=FakeGemini(), dry_run=True, now=now)
    seen_uids = dict(state.seen)
    report = pipeline.run(state, settings, llm=FakeGemini(), dry_run=True, now=now + 60)
    assert report.novel == 0
    assert report.dropped.get("seen") == 3
    assert set(seen_uids) <= set(state.seen)


def test_consolidate_removes_same_story_from_queue(patched) -> None:
    """Две ссылки на одно событие не должны встать в очередь рядом — их снимает финальный проход."""
    state, now = patched
    report = pipeline.run(
        state, make_settings(), llm=FakeGemini(dups=True), dry_run=True, now=now
    )
    assert report.duplicates == 1
    assert report.queued == 1  # без финального прохода в очереди было бы две темы об одном и том же
    assert report.skipped and report.skipped[-1][1].startswith("повтор сюжета")


def test_scoring_stops_after_repeated_failures() -> None:
    """Когда модели нет (сбой прокси/лимита), цикл не должен молоть все пачки по кругу."""
    from newswire.llm import LLMError
    from newswire.scoring import score_items

    class BrokenGemini:
        enabled = True
        requests_used = 0
        prompt_tokens = 0
        output_tokens = 0

        def json(self, **_: Any) -> Any:
            raise LLMError("сеть: ConnectError: [SSL: UNEXPECTED_EOF_WHILE_READING]")

    now = time.time()
    items = make_items(now) * 20
    kept, errors = score_items(
        BrokenGemini(), items, {"score_batch": 20, "max_batch_failures": 2}, {}, now
    )
    assert kept == []
    assert any("скоринг прерван" in error for error in errors)
    assert sum("score:" in error for error in errors) == 2


def test_max_per_run_publishes_several_posts(patched, monkeypatch) -> None:
    """Пауза проверяется один раз за запуск, иначе max_per_run>1 молча не работал бы."""
    state, now = patched
    sent: list[str] = []
    slept: list[float] = []
    monkeypatch.setattr(pipeline.time, "sleep", lambda value: slept.append(value))

    def fake_publish_one(tg, st, item, post, *, chat_id, media, now):  # noqa: ARG001
        sent.append(item.uid)
        st.data["counters"]["published_today"] = st.data["counters"].get("published_today", 0) + 1
        st.data["last_publish_ts"] = now
        return len(sent)

    monkeypatch.setattr(pipeline, "publish_one", fake_publish_one)
    state.data["counters"] = {"day": pipeline.day_key("Europe/Moscow", now), "published_today": 0}
    settings = make_settings()
    settings.raw["publishing"]["max_per_run"] = 2
    settings.raw["publishing"]["intra_run_gap_seconds"] = 120
    report = pipeline.run(state, settings, llm=FakeGemini(), tg=FakeTelegram(), chat_id="@c", now=now)
    assert len(sent) == 2 and len(set(sent)) == 2  # два разных сюжета за один запуск
    assert len(report.published) == 2
    assert state.data["counters"]["published_today"] == 2
    assert slept == [120]  # между постами одного запуска есть разнеска по времени


def test_llm_usage_counter_accumulates(patched) -> None:
    """Без счётчика дневный лимит запросов Gemini никогда не наступает."""
    state, now = patched
    pipeline.run(state, make_settings(), llm=FakeGemini(), dry_run=True, now=now)
    usage = state.llm_usage
    assert usage["day"]
    assert usage["requests"] >= 1


def test_llm_counter_adds_delta_not_seed(patched) -> None:
    """Клиент стартует с итоговым счётчиком суток — в state должно попадать приращение, а не сумма."""
    state, now = patched
    llm = FakeGemini()
    llm.requests_used = 40
    llm.run_requests = 3
    state.data["llm"] = {"day": pipeline.day_key("UTC", now), "requests": 37, "prompt_tokens": 0, "output_tokens": 0}
    pipeline._sync_llm_usage(state, llm, now)
    assert state.llm_usage["requests"] == 40


def test_queue_item_survives_llm_failure(patched, monkeypatch) -> None:
    """Если модель недоступна, тема должна остаться в очереди, а не исчезнуть из неё."""
    state, now = patched
    monkeypatch.setattr(pipeline, "publish_one", lambda *a, **k: 1)
    state.data["counters"] = {"day": pipeline.day_key("Europe/Moscow", now), "published_today": 0}
    report = pipeline.run(
        state, make_settings(), llm=FakeGemini(fail_write=True), tg=FakeTelegram(), chat_id="@c", now=now
    )
    assert report.published == []
    assert "llm_write" in report.errors
    assert len(state.queue) == report.queued


def test_no_llm_keeps_queue_and_skips_publish(patched) -> None:
    state, now = patched
    report = pipeline.run(state, make_settings(), llm=None, dry_run=True, now=now)
    assert report.errors.get("llm")
    assert report.published == []
