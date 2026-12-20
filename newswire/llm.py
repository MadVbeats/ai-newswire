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
    Google регулярно закрывает старые модели для новых ключей (404 "no longer available"),
    поэтому на каждую задачу есть цепочка запасных моделей.
    """

    def __init__(
        self,
        api_key: str,
        *,
        score_model: str = "gemini-3.5-flash-lite",
        write_model: str = "gemini-3.5-flash",
        fallbacks: dict[str, list[str]] | None = None,
        thinking: dict[str, dict[str, Any] | None] | None = None,
        daily_cap: int = 400,
        retries: int = 3,
        backoff: tuple[int, ...] | list[int] = (10, 30, 90),
        timeout: float = 90.0,
        call_budget: float = 150.0,
        write_call_budget: float = 300.0,
        requests_used: int = 0,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.api_key = api_key
        self.score_model = score_model
        self.write_model = write_model
        self.fallbacks = {key: list(value or []) for key, value in (fallbacks or {}).items()}
        self.thinking = {key: value for key, value in (thinking or {}).items() if value}
        self.daily_cap = daily_cap
        self.retries = max(1, retries)
        self.backoff = list(backoff) or [10]
        self.timeout = timeout
        self.call_budget = call_budget
        self.write_call_budget = write_call_budget or call_budget
        self.requests_used = requests_used
        # запросы этого процесса: requests_usedseed'ится итоговым счётчиком суток из state,
        # поэтому прибавлять к state надо дельту, иначе счётчик удваивается каждый запуск.
        self.run_requests = 0
        self.transport = transport
        self.prompt_tokens = 0
        self.output_tokens = 0
        self.active_model: dict[str, str] = {}

    @property
    def enabled(self) -> bool:
        return bool(self.api_key)

    def _candidates(self, task: str) -> list[str]:
        primary = self.score_model if task == "score" else self.write_model
        order = [self.active_model.get(task, ""), primary] + self.fallbacks.get(task, [])
        return list(dict.fromkeys(model for model in order if model))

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
        last_error = "неизвестная ошибка"
        kind = "score" if task in ("score", "dedup") else "write"
        budget = self.write_call_budget if kind == "write" else self.call_budget
        deadline = time.monotonic() + budget
        for model in self._candidates(kind):
            if time.monotonic() >= deadline:
                last_error = f"бюджет времени {budget:.0f} с исчерпан"
                break
            result, action, last_error = self._try_model(
                model, kind, system, user, temperature, max_output_tokens, last_error, deadline
            )
            if action == "ok":
                self.active_model[kind] = model
                return result
            if action == "next":
                log.warning("Gemini: %s не подходит (%s) — беру следующую модель", model, last_error[:120])
        raise LLMError(f"Gemini: не удалось получить ответ ({last_error})")

    def _try_model(
        self,
        model: str,
        task: str,
        system: str,
        user: str,
        temperature: float,
        max_output_tokens: int,
        last_error: str,
        deadline: float,
    ) -> tuple[Any, str, str]:
        config: dict[str, Any] = {
            "temperature": temperature,
            "maxOutputTokens": max_output_tokens,
            "responseMimeType": "application/json",
        }
        thinking = dict(self.thinking.get(task) or {})
        attempt = 0
        while attempt < self.retries:
            if time.monotonic() >= deadline:
                return None, "next", f"бюджет времени на запрос исчерпан ({self.call_budget:.0f} с)"
            payload = {
                "systemInstruction": {"parts": [{"text": system}]},
                "contents": [{"role": "user", "parts": [{"text": user}]}],
                "generationConfig": {**config, **({"thinkingConfig": thinking} if thinking else {})},
            }
            resp, net_error = self._request(model, payload)
            if resp is None:
                last_error = f"сеть: {net_error}"
                log.info("Gemini %s: %s", model, last_error[:160])
                self._sleep(min(attempt, 1), resp=None, cap=5.0)
                attempt += 1
                continue
            if resp.status_code == 200:
                self.requests_used += 1
                self.run_requests += 1
                try:
                    return self._parse(resp.json()), "ok", last_error
                except LLMError as exc:
                    # обрезанный/не-JSON ответ — поведение модели, повтор того же запроса ничего
                    # не даст: сразу пробуем следующую модель из цепочки
                    return None, "next", str(exc)
            if resp.status_code == 404:
                return None, "next", self._detail(resp) or f"модель {model} недоступна"
            if resp.status_code == 429 and self._quota_exhausted(resp):
                # «exceeded your current quota / check your plan» — суточный лимит модели на
                # бесплатном тарифе. Пауза тут не помогает: уходим на следующую модель сразу.
                return None, "next", self._detail(resp) or "квота модели исчерпана"
            if resp.status_code in (429, 503) and self._overloaded(resp):
                # «This model is currently experiencing high demand» — перегрузка у Google.
                # Ждать 10+30+90 с на той же модели бессмысленно: сразу пробуем следующую.
                return None, "next", self._detail(resp) or "модель перегружена"
            if resp.status_code == 400 and thinking:
                # часть моделей (например lite) не принимает thinkingBudget — повторяем без него
                log.info("Gemini %s: thinkingConfig отклонён, пробую без него", model)
                thinking = {}
                continue
            if resp.status_code == 429 or resp.status_code >= 500:
                last_error = self._detail(resp) or f"HTTP {resp.status_code}"
                # спать дольше оставшегося бюджета нельзя, иначе deadline обходится самой паузой
                self._sleep(attempt, resp=resp, cap=max(1.0, deadline - time.monotonic()))
                attempt += 1
                continue
            raise LLMError(f"Gemini {resp.status_code}: {resp.text[:300]}")
        return None, "next", last_error

    def _request(self, model: str, payload: dict[str, Any]) -> tuple[httpx.Response | None, str]:
        url = ENDPOINT.format(model=model)
        try:
            with httpx.Client(timeout=self.timeout, transport=self.transport) as client:
                return client.post(url, params={"key": self.api_key}, json=payload), ""
        except httpx.HTTPError as exc:
            # настоящую причину (сброс TLS, DNS, таймаут) обязательно видно в ошибке — иначе
            # при блокировке прокси/сети оператор увидит бесполезное «сеть недоступна»
            return None, f"{type(exc).__name__}: {str(exc)[:160]}"

    @staticmethod
    def _detail(resp: httpx.Response) -> str:
        try:
            return str((resp.json().get("error") or {}).get("message", ""))[:200]
        except ValueError:
            return resp.text[:200]

    @classmethod
    def _quota_exhausted(cls, resp: httpx.Response) -> bool:
        """Отличаем суточную квоту бесплатного тарифа от короткого rate limit."""
        text = cls._detail(resp).lower()
        return "exceeded your current quota" in text or "check your plan and billing" in text

    @classmethod
    def _overloaded(cls, resp: httpx.Response) -> bool:
        """Перегрузка модели: ответ приходит то 429, то 503, и повтор на той же модели его не лечит."""
        text = cls._detail(resp).lower()
        return any(
            marker in text
            for marker in ("experiencing high demand", "is currently overloaded", "high demand", "capacity")
        )

    def _sleep(self, attempt: int, resp: httpx.Response | None, cap: float = 120.0) -> None:
        delay = float(self.backoff[min(attempt, len(self.backoff) - 1)])
        if resp is not None:
            retry_after = resp.headers.get("retry-after")
            if retry_after:
                try:
                    delay = max(delay, float(retry_after))
                except ValueError:
                    pass
        delay = min(delay, cap)
        log.warning("Gemini: пауза %.0f c перед ретраем #%d", delay, attempt + 1)
        time.sleep(delay)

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
