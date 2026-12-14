from __future__ import annotations

import json
import logging
import time
from pathlib import Path
from typing import Any

import httpx

log = logging.getLogger("newswire.telegram")

MAX_MESSAGE_LEN = 1024
API = "https://api.telegram.org/bot"


class TelegramError(RuntimeError):
    pass


class Telegram:
    """Минимальный клиент Bot API: публикация постов и диагностика прав."""

    def __init__(self, token: str, *, timeout: float = 25.0) -> None:
        if not token:
            raise TelegramError("пустой BOT_TOKEN")
        self.token = token
        self.timeout = timeout

    def call(
        self,
        method: str,
        payload: dict[str, Any] | None = None,
        *,
        files: dict[str, tuple[str, bytes, str]] | None = None,
        attempts: int = 3,
    ) -> dict[str, Any]:
        url = f"{API}{self.token}/{method}"
        last: str = ""
        for attempt in range(attempts):
            try:
                with httpx.Client(timeout=self.timeout) as client:
                    resp = client.post(url, data=_form(payload or {}), files=files)
            except httpx.HTTPError as exc:
                last = f"сеть: {exc}"
                time.sleep(2 * (attempt + 1))
                continue
            try:
                data = resp.json()
            except ValueError:
                last = f"не JSON (HTTP {resp.status_code})"
                continue
            if data.get("ok"):
                return data.get("result") or {}
            description = str(data.get("description", ""))
            error_code = int(data.get("error_code") or resp.status_code)
            if error_code == 429:
                wait = float(((data.get("parameters") or {}).get("retry_after")) or 3)
                log.warning("telegram 429: спим %.0f c", wait)
                time.sleep(min(wait, 60.0))
                last = description
                continue
            if error_code >= 500:
                last = description or f"HTTP {error_code}"
                time.sleep(2 * (attempt + 1))
                continue
            raise TelegramError(f"{method}: {description} (code {error_code})")
        raise TelegramError(f"{method}: {last or 'неизвестная ошибка'}")

    def send(
        self,
        chat_id: str,
        text: str,
        *,
        media: Any | None = None,
        preview: bool = True,
    ) -> int:
        """Отправляет пост с видео, фото или текстом и возвращает id сообщения.

        media — newswire.media.Media: локальный файл идёт загрузкой (надёжнее), иначе — ссылкой,
        Bot API умеет сам забирать удалённые файлы. Любая осечка с медиа не роняет пост:
        уходит текст.
        """
        common: dict[str, Any] = {
            "chat_id": chat_id,
            "parse_mode": "HTML",
            "disable_web_page_preview": not preview,
        }
        if media is not None and getattr(media, "used", False):
            method, field = ("sendVideo", "video") if media.kind == "video" else ("sendPhoto", "photo")
            payload = {**common, "caption": text[:MAX_MESSAGE_LEN]}
            if method == "sendVideo":
                payload["supports_streaming"] = "true"
            files = _files(field, media)
            if files is None and media.url:
                payload[field] = media.url
            if files is not None or media.url:
                try:
                    result = self.call(method, payload, files=files)
                    return int(result.get("message_id") or 0)
                except TelegramError as exc:
                    log.warning("%s не удался (%s), шлю текстом", method, exc)
        result = self.call("sendMessage", {**common, "text": text[:MAX_MESSAGE_LEN]})
        return int(result.get("message_id") or 0)

    def send_poll(
        self,
        chat_id: str,
        question: str,
        options: list[str],
        *,
        correct_option_id: int | None = None,
        explanation: str = "",
        quiz: bool = False,
        duration_days: int = 2,
    ) -> int:
        """Опрос или квиз: Bot API принимает 2-10 вариантов и вопрос до 300 знаков."""
        payload: dict[str, Any] = {
            "chat_id": chat_id,
            "question": question[:300],
            "options": json.dumps([{"text": o[:100]} for o in options[:10]], ensure_ascii=False),
            "poll_type": "quiz" if quiz else "regular",
            "is_anonymous": "true",
        }
        if quiz and correct_option_id is not None:
            payload["correct_option_id"] = int(correct_option_id)
            if explanation:
                payload["explanation"] = explanation[:200]
                payload["explanation_parse_mode"] = "HTML"
        if not quiz and duration_days:
            payload["open_period"] = min(int(duration_days) * 86400, 604800)
        result = self.call("sendPoll", payload)
        return int(result.get("message_id") or 0)

    def get_me(self) -> dict[str, Any]:
        return self.call("getMe")

    def check_channel(self, chat_id: str) -> dict[str, Any]:
        """Проверка для doctor: бот видит канал и может в нём писать.

        getChat отдаёт can_send_message (Bot API 7.2+): "allowed" | "restricted".
        Поле can_post_messages есть только у ChatMember, у getChat его нет.
        """
        try:
            chat = self.call("getChat", {"chat_id": chat_id})
        except TelegramError as exc:
            raise TelegramError(f"канал {chat_id} недоступен боту: {exc}") from exc
        if str(chat.get("can_send_message") or "") == "restricted":
            raise TelegramError(
                f"бот не может постить в {chat_id}: добавь его админом с правом Post Messages"
            )
        return chat

    def ping(self, chat_id: str, text: str = "🔧 Проверка ai-newswire: этот пост сейчас удалится.") -> int:
        """Боевая проверка прав: публикует и тут же удаляет служебное сообщение."""
        message_id = self.send(chat_id, text, preview=False)
        self.delete_message(chat_id, message_id)
        return message_id

    def delete_message(self, chat_id: str, message_id: int) -> None:
        try:
            self.call("deleteMessage", {"chat_id": chat_id, "message_id": message_id})
        except TelegramError as exc:
            log.info("не удалось удалить %s: %s", message_id, exc)


def _form(payload: dict[str, Any]) -> dict[str, str]:
    return {key: str(value) for key, value in payload.items() if value is not None}


def _files(field: str, media: Any) -> dict[str, tuple[str, bytes, str]] | None:
    """Локальный файл -> multipart для Bot API; если файла нет, None (тогда пробуем ссылкой)."""
    if not getattr(media, "path", ""):
        return None
    path = Path(media.path)
    if not path.exists():
        log.info("медиафайл пропал: %s", media.path)
        return None
    return {field: (media.filename(), path.read_bytes(), media.mime())}
