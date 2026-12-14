from __future__ import annotations

import json
from typing import Any

from newswire import interactive
from newswire.interactive import load_tools, make_poll, render_tutorial
from newswire.telegram_api import Telegram

CFG = {"as_quiz": True, "show_checked_date": True, "referral_enabled": False}


class FakeLLM:
    enabled = True
    requests_used = 0

    def __init__(self, answer: Any) -> None:
        self.answer = answer

    def json(self, **_: Any) -> Any:
        return self.answer


TOOL = {
    "id": "elevenlabs",
    "name": "ElevenLabs",
    "url": "https://elevenlabs.io",
    "pricing": "https://elevenlabs.io/pricing",
    "does": "Генерация речи",
    "task": "Озвучить ролик",
    "checked": "2026-12-14",
    "ref": "",
}


def test_catalog_is_wellformed():
    tools = load_tools()
    assert len(tools) >= 8
    ids = [t["id"] for t in tools]
    assert len(ids) == len(set(ids))
    for tool in tools:
        assert tool.get("name") and tool.get("url") and tool.get("task"), tool
        assert tool["url"].startswith("https://")


def test_make_poll_quiz_with_valid_answer():
    llm = FakeLLM(
        {"question": "Что делает Groq?", "options": ["Ускоряет инференс", "Хранит данные", "Рисует"],
         "correct": 0, "explanation": "Groq отдаёт LPU для быстрой генерации"}
    )
    payload, refusal = make_poll(llm, CFG, topic="Groq")
    assert refusal == ""
    assert payload["quiz"] and payload["correct"] == 0 and len(payload["options"]) == 3


def test_make_poll_falls_back_to_regular_poll_when_answer_invalid():
    llm = FakeLLM({"question": "Вопрос?", "options": ["а", "б", "в"], "correct": 9, "explanation": ""})
    payload, _ = make_poll(llm, CFG, topic="тема")
    assert payload["quiz"] is False and payload["correct"] is None


def test_make_poll_refuses_when_too_few_options():
    llm = FakeLLM({"question": "Вопрос?", "options": ["а", "б"]})
    payload, refusal = make_poll(llm, CFG, topic="тема")
    assert payload == {} and "вариантов" in refusal


def test_make_poll_requires_context():
    payload, refusal = make_poll(FakeLLM({}), CFG)
    assert payload == {} and refusal


def test_render_tutorial_uses_given_limits_and_date():
    data = {
        "title": "Озвучить ролик за 6 минут",
        "why": "Голос без диктора.",
        "steps": ["зарегистрируйся", "выбери голос", "скачай mp3"],
        "result": "Готовая озвучка.",
    }
    text = render_tutorial(TOOL, data, "бесплатно ~10 минут генерации в месяц", CFG)
    assert "бесплатно ~10 минут" in text
    assert "проверено 2026-12-14" in text
    assert "#инструменты" in text
    assert "зарегистрируйся" in text


def test_render_tutorial_strips_and_escapes_model_markup():
    data = {"title": "Тест <script>x</script>", "why": "a & b", "steps": ["<b>шаг</b>"], "result": ""}
    text = render_tutorial(TOOL, data, "лимит есть", CFG)
    # заголовок проходит clean_title: теги (и их содержимое для script/style) вырезаются
    assert "script" not in text.lower() and "Тест" in text
    # тело экранируется: единственная живая разметка — обёртка заголовка
    assert text.count("<b>") == 1
    assert "&lt;b&gt;шаг&lt;/b&gt;" in text
    assert "a &amp; b" in text


def test_render_tutorial_referral_off_by_default():
    tool = {**TOOL, "ref": "https://partner.example/abc"}
    data = {"title": "Т", "why": "зачем", "steps": ["шаг"], "result": ""}
    plain = render_tutorial(tool, data, "лимит", CFG)
    assert "partner.example" not in plain
    with_ref = render_tutorial(tool, data, "лимит", {**CFG, "referral_enabled": True})
    assert "partner.example" in with_ref
    assert "Партнёрская ссылка" in with_ref


def test_send_poll_payload():
    captured: dict[str, Any] = {}
    tg = Telegram("token")

    def fake_call(method, payload=None, **kwargs):
        captured["method"] = method
        captured["payload"] = payload
        return {"message_id": 7}

    tg.call = fake_call
    message_id = tg.send_poll(
        "@c", "Вопрос?", ["а", "б", "в"], correct_option_id=1, explanation="потому что", quiz=True
    )
    assert message_id == 7
    assert captured["method"] == "sendPoll"
    body = captured["payload"]
    assert body["poll_type"] == "quiz"
    assert body["correct_option_id"] == 1
    assert json.loads(body["options"])[0]["text"] == "а"
    assert "open_period" not in body


def test_send_poll_regular_has_open_period_and_no_correct():
    captured: dict[str, Any] = {}
    tg = Telegram("token")
    tg.call = lambda method, payload=None, **kw: captured.update(payload) or {"message_id": 8}
    tg.send_poll("@c", "Вопрос?", ["а", "б"], quiz=False, duration_days=3)
    assert captured["poll_type"] == "regular"
    assert captured["open_period"] == 3 * 86400
    assert "correct_option_id" not in captured


def test_pricing_facts_empty_when_page_unreachable(monkeypatch):
    def boom(*_a, **_k):
        raise OSError("network down")

    monkeypatch.setattr(interactive.httpx, "Client", boom)
    assert interactive.pricing_facts(TOOL, FakeLLM({}), CFG) == ""
