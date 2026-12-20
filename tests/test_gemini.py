from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from newswire.llm import Gemini, LLMError, LLMPoolExhausted


def body(text: str, **extra: Any) -> dict[str, Any]:
    payload = {
        "candidates": [{"content": {"parts": [{"text": text}]}, "finishReason": "STOP"}],
        "usageMetadata": {"promptTokenCount": 120, "candidatesTokenCount": 40},
    }
    payload.update(extra)
    return payload


def make(payloads: list[Any], statuses: list[int] | None = None, **kwargs: Any):
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        index = min(len(calls) - 1, len(payloads) - 1)
        status = (statuses or [200] * len(payloads))[index]
        payload = payloads[index]
        if status == 200:
            return httpx.Response(status, json=payload)
        return httpx.Response(status, json=payload if isinstance(payload, dict) else {"error": payload})

    defaults: dict[str, Any] = {
        "score_model": "gemini-test-lite",
        "write_model": "gemini-test",
    }
    defaults.update(kwargs)
    client = Gemini("SECRET_KEY", transport=httpx.MockTransport(handler), **defaults)
    return client, calls


def test_json_call_returns_parsed_object():
    client, calls = make([body('{"items": [{"i": 0, "score": 81}]}')])
    result = client.json(system="s", user="u", task="score")
    assert result["items"][0]["score"] == 81
    assert client.requests_used == 1
    assert client.prompt_tokens == 120 and client.output_tokens == 40
    url = str(calls[0].url)
    assert "generativelanguage.googleapis.com" in url
    assert "models/gemini-test-lite:generateContent" in url
    assert calls[0].url.params["key"] == "SECRET_KEY"


def test_write_task_uses_write_model():
    client, calls = make([body('{"title": "x"}')])
    client.json(system="s", user="u", task="write")
    assert "models/gemini-test:generateContent" in str(calls[0].url)
    assert "lite" not in str(calls[0].url)


def test_payload_carries_system_instruction_and_json_mime():
    client, calls = make([body('{"ok": true}')])
    client.json(system="СИСТЕМА", user="ЗАПРОС", task="score", temperature=0.3, max_output_tokens=512)
    sent = json.loads(calls[0].content)
    assert sent["systemInstruction"]["parts"][0]["text"] == "СИСТЕМА"
    assert sent["contents"][0]["parts"][0]["text"] == "ЗАПРОС"
    assert sent["generationConfig"]["responseMimeType"] == "application/json"
    assert sent["generationConfig"]["temperature"] == 0.3
    assert sent["generationConfig"]["maxOutputTokens"] == 512


def test_strips_markdown_fence_and_prose():
    client, _ = make([body('Держи:\n```json\n{"items": []}\n```\n')])
    assert client.json(system="s", user="u") == {"items": []}


def test_retries_on_429(monkeypatch):
    slept: list[float] = []
    monkeypatch.setattr("newswire.llm.time.sleep", lambda value: slept.append(value))
    client, calls = make([{"description": "Resource Exhausted"}, body('{"items": [1]}')], statuses=[429, 200])
    assert client.json(system="s", user="u") == {"items": [1]}
    assert len(calls) == 2
    assert slept == [10.0]


def test_raises_on_400():
    client, _ = make([{"error": {"message": "API key not valid"}}], statuses=[400])
    with pytest.raises(LLMError, match="400"):
        client.json(system="s", user="u")


def test_raises_when_blocked_by_safety():
    client, _ = make([body("", promptFeedback={"blockReason": "SAFETY"})])
    with pytest.raises(LLMError, match="SAFETY"):
        client.json(system="s", user="u")


def test_raises_when_answer_is_not_json():
    client, _ = make([body("извините, я не могу помочь с этим")])
    with pytest.raises(LLMError):
        client.json(system="s", user="u")


def test_daily_cap_stops_requests():
    client, calls = make([body('{"items": []}')], daily_cap=2, requests_used=2)
    with pytest.raises(LLMPoolExhausted):
        client.json(system="s", user="u")
    assert calls == []


def test_falls_back_to_next_model_on_404():
    client, calls = make(
        [{"error": {"message": "This model is no longer available to new users"}}, body('{"items": []}')],
        statuses=[404, 200],
        fallbacks={"score": ["gemini-backup"]},
    )
    assert client.json(system="s", user="u", task="score") == {"items": []}
    assert "gemini-test-lite" in str(calls[0].url)
    assert "gemini-backup" in str(calls[1].url)
    assert client.active_model["score"] == "gemini-backup"


def test_drops_thinking_config_when_rejected():
    client, calls = make(
        [{"error": {"message": "Request contains an invalid argument"}}, body('{"items": []}')],
        statuses=[400, 200],
        thinking={"score": {"thinkingBudget": 0}},
    )
    assert client.json(system="s", user="u", task="score") == {"items": []}
    assert "thinkingConfig" in json.loads(calls[0].content)["generationConfig"]
    assert "thinkingConfig" not in json.loads(calls[1].content)["generationConfig"]


def test_remembers_working_model_between_calls():
    client, calls = make(
        [{"error": {"message": "gone"}}, body('{"a": 1}'), body('{"a": 2}')],
        statuses=[404, 200, 200],
        fallbacks={"score": ["gemini-backup"]},
    )
    assert client.json(system="s", user="u", task="score") == {"a": 1}
    assert client.json(system="s", user="u", task="score") == {"a": 2}
    assert "gemini-backup" in str(calls[1].url)
    assert "gemini-backup" in str(calls[2].url)


def test_network_error_is_surfaced_with_reason():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("[SSL: UNEXPECTED_EOF_WHILE_READING] EOF occurred in violation of protocol")

    client = Gemini(
        "K",
        transport=httpx.MockTransport(handler),
        fallbacks={"score": []},
        retries=2,
    )
    with pytest.raises(LLMError, match="ConnectError"):
        client.json(system="s", user="u", task="score")


def test_call_budget_stops_the_chain(monkeypatch):
    monkeypatch.setattr("newswire.llm.time.sleep", lambda value: None)
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(503, json={"error": {"message": "boom"}})

    client = Gemini(
        "K",
        transport=httpx.MockTransport(handler),
        call_budget=0,
        fallbacks={"score": ["gemini-backup"]},
    )
    with pytest.raises(LLMError, match="бюджет времени"):
        client.json(system="s", user="u", task="score")
    assert calls == []


def test_run_requests_counts_only_this_process():
    """requests_used.seed'ется счётчиком суток, поэтому дельта процесса считается отдельно."""
    client, _ = make([body('{"items": []}')], requests_used=40)
    client.json(system="s", user="u", task="score")
    assert client.requests_used == 41
    assert client.run_requests == 1


def test_write_task_gets_its_own_budget():
    """Скоринг падает быстро, запись поста ждёт дольше: таких запросов один за цикл."""
    client, calls = make([body('{"items": []}')], call_budget=0, write_call_budget=300)
    with pytest.raises(LLMError, match="бюджет времени 0 с"):
        client.json(system="s", user="u", task="score")
    assert client.json(system="s", user="u", task="write") == {"items": []}
    assert len(calls) == 1


def test_quota_exhausted_switches_model_without_sleeping(monkeypatch):
    """Суточная квота бесплатного тарифа не лечится паузой — уходим на следующую модель сразу."""
    slept: list[float] = []
    monkeypatch.setattr("newswire.llm.time.sleep", lambda value: slept.append(value))
    quota = {"error": {"message": "You exceeded your current quota, please check your plan and billing details."}}
    client, calls = make(
        [quota, body('{"title": "x"}')],
        statuses=[429, 200],
        fallbacks={"write": ["gemini-backup"]},
    )
    assert client.json(system="s", user="u", task="write") == {"title": "x"}
    assert len(calls) == 2
    assert slept == []


def test_rate_limit_still_retries_same_model(monkeypatch):
    slept: list[float] = []
    monkeypatch.setattr("newswire.llm.time.sleep", lambda value: slept.append(value))
    client, calls = make(
        [{"error": {"message": "Resource exhausted, please retry"}}, body('{"items": []}')],
        statuses=[429, 200],
    )
    assert client.json(system="s", user="u", task="score") == {"items": []}
    assert len(calls) == 2 and slept


def test_overloaded_model_switches_immediately(monkeypatch):
    """«experiencing high demand» приходит то 429, то 503 — ждать на той же модели бессмысленно."""
    slept: list[float] = []
    monkeypatch.setattr("newswire.llm.time.sleep", lambda value: slept.append(value))
    overload = {"error": {"message": "This model is currently experiencing high demand."}}
    client, calls = make(
        [overload, body('{"title": "x"}')],
        statuses=[503, 200],
        fallbacks={"write": ["gemini-backup"]},
    )
    assert client.json(system="s", user="u", task="write") == {"title": "x"}
    assert len(calls) == 2 and slept == []


def test_sleep_is_clamped_to_remaining_budget(monkeypatch):
    """Пауза не имеет права съедать бюджет: при 3 с остатка спать 10 с нельзя."""
    slept: list[float] = []
    monkeypatch.setattr("newswire.llm.time.sleep", lambda value: slept.append(value))
    client, _ = make(
        [{"error": {"message": "transient"}}, body('{"items": []}')],
        statuses=[503, 200],
        call_budget=3,
        backoff=[10, 30, 90],
    )
    client.json(system="s", user="u", task="score")
    assert slept and slept[0] <= 3


def test_missing_key_disables_client():
    client = Gemini("")
    assert client.enabled is False
    with pytest.raises(LLMError, match="GOOGLE_API_KEY"):
        client.json(system="s", user="u")


def test_gives_up_after_retries(monkeypatch):
    monkeypatch.setattr("newswire.llm.time.sleep", lambda value: None)
    client, calls = make(
        [{"description": "boom"}, {"description": "boom"}, {"description": "boom"}],
        statuses=[503, 503, 503],
        retries=3,
    )
    with pytest.raises(LLMError, match="не удалось получить ответ"):
        client.json(system="s", user="u")
    assert len(calls) == 3
