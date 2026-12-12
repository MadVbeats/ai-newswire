from __future__ import annotations

import json
import logging
import re
import time
from typing import Any

import httpx

log = logging.getLogger("newswire.llm")

ENDPOINT = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
_FENCE_RE = re.compile(r"^```(?:json)?\s*|\s*```$", re.MULTILINE)


class LLMError(RuntimeError):
    """LLM недоступна/отдала мусор. Отличаем лимиты от прочих ошибок."""


class LLMPoolExhausted(LLMError):
    """Выбран дневной лимит запросов — дальше просим не молоть, а деградировать."""


def extract_json(raw: str) -> Any:
    """Достаёт JSON из ответа модели: сносит код-блоки и текст вокруг."""
    text = _FENCE_RE.sub("", (raw or "").strip()).strip()
    try:
        return json.loads(text)
    except ValueError:
        pass
    for opener, closer in (("{", "}"), ("[", "]")):
        start = text.find(opener)
        end = text.rfind(closer)
        if start != -1 and end > start:
            try:
                return json.loads(text[start : end + 1])
            except ValueError:
                continue
    raise LLMError(f"ответ не JSON: {text[:200]!r}")


class Gemini:
    """Тонкий REST-клиент к Gemini: JSON-режим, ретраи, учёт запросов.

    SDK не тянем — endpoints и формат тела стабильны, а зависимостей в Actions меньше.
    """

    def __init__(
        self,
        api_key: str,
        *,
        score_model: str = "gemini-2.5-flash-lite",
        write_model: str = "gemini-2.5-flash",
        daily_cap: int = 400,
        retries: int = 3,
        backoff: tuple[int, ...] | list[int] = (10, 30, 90),
        timeout: float = 90.0,
        requests_used: int = 0,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.api_key = api_key
        self.score_model = score_model
        self.write_model = write_model
        self.daily_cap = daily_cap
        self.retries = max(1, retries)
        self.backoff = list(backoff) or [10]
        self.timeout = timeout
        self.requests_used = requests_used
        self.transport = transport
        self.prompt_tokens = 0
        self.output_tokens = 0

    @property
    def enabled(self) -> bool:
        return bool(self.api_key)

    def json(
        self,
        *,
        system: str,
        user: str,
        task: str = "score",
        temperature: float = 0.2,
        max_output_tokens: int = 4000,
    ) -> Any:
        if not self.enabled:
            raise LLMError("GOOGLE_API_KEY не задан")
        if self.requests_used >= self.daily_cap:
            raise LLMPoolExhausted(f"дневной лимит запросов ({self.daily_cap}) исчерпан")
        model = self.score_model if task == "score" else self.write_model
        payload = {
            "systemInstruction": {"parts": [{"text": system}]},
            "contents": [{"role": "user", "parts": [{"text": user}]}],
            "generationConfig": {
                "temperature": temperature,
                "maxOutputTokens": max_output_tokens,
                "responseMimeType": "application/json",
            },
        }
        url = ENDPOINT.format(model=model)
        last_error = "неизвестная ошибка"
        for attempt in range(self.retries):
            try:
                with httpx.Client(timeout=self.timeout, transport=self.transport) as client:
                    resp = client.post(url, params={"key": self.api_key}, json=payload)
            except httpx.HTTPError as exc:
                last_error = f"сеть: {exc}"
                self._sleep(attempt, resp=None)
                continue
            if resp.status_code == 429:
                last_error = "429 rate limit"
                self._sleep(attempt, resp=resp)
                continue
            if resp.status_code >= 500:
                last_error = f"{resp.status_code} на стороне Google"
                self._sleep(attempt, resp=resp)
                continue
            if resp.status_code >= 400:
                raise LLMError(f"Gemini {resp.status_code}: {resp.text[:300]}")
            self.requests_used += 1
            data = resp.json()
            return self._parse(data)
        raise LLMError(f"Gemini: не удалось получить ответ ({last_error})")

    def _sleep(self, attempt: int, resp: httpx.Response | None) -> None:
        delay = float(self.backoff[min(attempt, len(self.backoff) - 1)])
        if resp is not None:
            retry_after = resp.headers.get("retry-after")
            if retry_after:
                try:
                    delay = max(delay, float(retry_after))
                except ValueError:
                    pass
        log.warning("Gemini: пауза %.0f c перед ретраем #%d", delay, attempt + 1)
        time.sleep(min(delay, 120.0))

    def _parse(self, data: dict[str, Any]) -> Any:
        usage = data.get("usageMetadata") or {}
        self.prompt_tokens += int(usage.get("promptTokenCount") or 0)
        self.output_tokens += int(usage.get("candidatesTokenCount") or 0)
        if data.get("promptFeedback", {}).get("blockReason"):
            raise LLMError(f"запрос заблокирован фильтром: {data['promptFeedback']['blockReason']}")
        candidates = data.get("candidates") or []
        if not candidates:
            raise LLMError("пустой ответ: нет candidates")
        finish = candidates[0].get("finishReason")
        if finish and finish not in ("STOP", "MAX_TOKENS"):
            raise LLMError(f"finishReason={finish}")
        parts = (candidates[0].get("content") or {}).get("parts") or []
        text = "".join(part.get("text", "") for part in parts if isinstance(part, dict))
        if not text.strip():
            raise LLMError("пустой текст ответа")
        return extract_json(text)
