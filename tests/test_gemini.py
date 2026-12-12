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
        index = len(calls) - 1
        status = (statuses or [200] * len(payloads))[index]
        payload = payloads[index]
        if status == 200:
            return httpx.Response(status, json=payload)
        return httpx.Response(status, json=payload if isinstance(payload, dict) else {"error": payload})

    client = Gemini("SECRET_KEY", transport=httpx.MockTransport(handler), **kwargs)
    return client, calls


def test_json_call_returns_parsed_object():
    client, calls = make([body('{"items": [{"i": 0, "score": 81}]}')])
    result = client.json(system="s", user="u", task="score")
    assert result["items"][0]["score"] == 81
    assert client.requests_used == 1
    assert client.prompt_tokens == 120 and client.output_tokens == 40
    url = str(calls[0].url)
    assert "generativelanguage.googleapis.com" in url
    assert "gemini-2.5-flash-lite" in url
    assert calls[0].url.params["key"] == "SECRET_KEY"


def test_write_task_uses_write_model():
    client, calls = make([body('{"title": "x"}')])
    client.json(system="s", user="u", task="write")
    assert "models/gemini-2.5-flash:generateContent" in str(calls[0].url)
    assert "flash-lite" not in str(calls[0].url)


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
