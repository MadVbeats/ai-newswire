from __future__ import annotations

import logging
import re
import shutil
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx

from .llm import Gemini, LLMError
from .models import Item
from .net import request_bytes
from .textutil import truncate

log = logging.getLogger("newswire.media")

VIDEO_EXTS = (".mp4", ".webm", ".mov", ".m4v")
IMAGE_EXTS = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp"}
_SAVED_RE = re.compile(r"saved\s+(?P<path>\S+\.(?:png|jpe?g|webp))", re.IGNORECASE)


@dataclass
class Media:
    """Что приложено к посту: локальный файл надёжнее ссылки (Telegram сам не всегда успевает скачать)."""

    kind: str = ""  # photo | video
    path: str = ""
    url: str = ""
    note: str = ""

    @property
    def used(self) -> bool:
        return bool(self.path or self.url)

    def filename(self) -> str:
        if self.path:
            return Path(self.path).name
        tail = urlsplit(self.url).path.rsplit("/", 1)[-1]
        return tail or ("clip.mp4" if self.kind == "video" else "cover.jpg")

    def mime(self) -> str:
        suffix = Path(self.filename()).suffix.lower()
        if self.kind == "video":
            return {".mp4": "video/mp4", ".m4v": "video/mp4", ".webm": "video/webm", ".mov": "video/quicktime"}.get(
                suffix, "video/mp4"
            )
        return IMAGE_EXTS.get(suffix, "image/jpeg")


def looks_like_video(url: str) -> bool:
    clean = (url or "").split("?")[0].lower()
    return clean.endswith(VIDEO_EXTS)


def gateway_alive(base_url: str, timeout: float = 5.0) -> bool:
    """Жив ли локальный бэкенд Freefield (ComfyUI + гейтвей)."""
    if not base_url:
        return False
    try:
        with httpx.Client(timeout=timeout) as client:
            return client.get(f"{base_url.rstrip('/')}/health").status_code == 200
    except (httpx.HTTPError, OSError):
        return False


def image_prompt(item: Item, cfg: dict[str, Any], llm: Gemini | None = None) -> str:
    """Английский промпт для генератора: модель описывает сцену, без текста на картинке и логотипов."""
    style = str(cfg.get("style", "")).strip()
    fallback = f"{style}. News subject: {item.title[:160]}. No text, no letters, no logos, no watermark."
    if llm is None or not llm.enabled or not cfg.get("use_llm_prompt", True):
        return truncate(fallback, 900)
    try:
        data = llm.json(
            system=(Path(__file__).resolve().parent.parent / "config" / "prompts" / "image.md").read_text(
                encoding="utf-8"
            ),
            user=f"Заголовок: {item.title}\nКатегория: {item.category}\nФрагмент: {item.excerpt[:400]}",
            task="score",
            temperature=0.7,
            max_output_tokens=400,
        )
    except (LLMError, OSError, ValueError) as exc:
        log.info("prompt для картинки по шаблону: %s", exc)
        return truncate(fallback, 900)
    prompt = str((data or {}).get("prompt", "")).strip() if isinstance(data, dict) else ""
    if not prompt:
        return truncate(fallback, 900)
    return truncate(f"{prompt}. {style}. No text, no letters, no logos, no watermark.", 900)


def generate_image(prompt: str, cfg: dict[str, Any], out_dir: Path, item_uid: str) -> tuple[str, str]:
    """Зовёт Freefield через его CLI. Возвращает (путь к файлу, ошибку).

    Приложение — npm-скрипт в директории Freefield: `npm run app -- <app> --set prompt=... --out <dir>`.
    Секреты гейтвея он читает из своего .env, нам нужен только запущенный local_backend.
    """
    project = Path(str(cfg.get("freefield_dir", "")))
    app = str(cfg.get("app", "z-image"))
    if not project.is_dir():
        return "", f"каталог Freefield не найден: {project}"
    npm = shutil.which("npm") or shutil.which("npm.cmd")
    if not npm:
        return "", "npm не найден в PATH"
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = time.time()
    args = [
        npm,
        "run",
        "app",
        "--",
        app,
        "--set",
        f"prompt={prompt}",
        "--set",
        f"width={int(cfg.get('width', 1280))}",
        "--set",
        f"height={int(cfg.get('height', 768))}",
        "--set",
        f"steps={int(cfg.get('steps', 8))}",
        "--out",
        str(out_dir),
    ]
    try:
        done = subprocess.run(  # noqa: S603 — команда своя, аргументы из конфига
            args,
            cwd=str(project),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=float(cfg.get("timeout", 900)),
            shell=False,
        )
    except subprocess.TimeoutExpired:
        return "", f"Freefield молчит {cfg.get('timeout', 900)} с — генерация отменена"
    except OSError as exc:
        return "", f"не удалось запустить Freefield: {exc}"
    output = (done.stdout or "") + (done.stderr or "")
    if done.returncode != 0:
        tail = " ".join(output.strip().splitlines()[-3:])
        return "", f"Freefield завершился с кодом {done.returncode}: {tail[:260]}"
    match = _SAVED_RE.search(output)
    candidate = Path(match.group("path")) if match else None
    if candidate is None or not candidate.exists():
        fresh = [
            path
            for path in out_dir.glob("*")
            if path.suffix.lower() in IMAGE_EXTS and path.stat().st_mtime >= stamp - 1
        ]
        if not fresh:
            return "", "Freefield не вернул путь к файлу"
        candidate = max(fresh, key=lambda path: path.stat().st_mtime)
    target = out_dir / f"{item_uid}{candidate.suffix.lower()}"
    try:
        candidate.replace(target)
    except OSError:
        target = candidate
    return str(target), ""


def download_media(url: str, cfg: dict[str, Any], out_dir: Path, kind: str) -> tuple[str, str]:
    """Скачивает фото/видео источника в файл: Telegram ходит по чужим ссылкам нестабильно."""
    limit = int(cfg.get("image_max_bytes", 2_500_000)) if kind == "photo" else int(
        cfg.get("video_max_bytes", 45_000_000)
    )
    with httpx.Client(timeout=float(cfg.get("timeout_http", 30)), follow_redirects=True) as client:
        got = request_bytes(client, url, max_bytes=limit)
    if not got:
        return "", "скачать не удалось (лимит размера или сеть)"
    data, ctype = got
    ext = ".mp4" if kind == "video" else (".jpg" if "jpeg" in ctype else ".png" if "png" in ctype else ".webp")
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"{abs(hash(url)) % 10**10:010d}{ext}"
    path.write_bytes(data)
    return str(path), ""


def pick_media(
    item: Item,
    cfg: dict[str, Any],
    *,
    llm: Gemini | None = None,
    out_dir: Path | None = None,
    now: float | None = None,
) -> Media:
    """Порядок: видео из источника > фото из источника > сгенерированная картинка > ничего."""
    now = now or time.time()
    out_dir = out_dir or Path(__file__).resolve().parent.parent / "media"
    prefer = str(cfg.get("prefer", "video"))
    notes: list[str] = []

    if prefer != "none" and cfg.get("use_source_video", True) and item.video and looks_like_video(item.video):
        path, error = _try(lambda: download_media(item.video, cfg, out_dir, "video"))
        if path:
            return Media(kind="video", path=path, note="видео из источника")
        notes.append(f"видео не скачалось: {error}")
        return Media(kind="video", url=item.video, note="; ".join(notes))

    if cfg.get("use_source_photo", True) and item.image:
        path, error = _try(lambda: download_media(item.image, cfg, out_dir, "photo"))
        if path:
            return Media(kind="photo", path=path, note="фото из источника")
        notes.append(f"фото не скачалось: {error}")
        return Media(kind="photo", url=item.image, note="; ".join(notes))

    image_cfg = cfg.get("image") or {}
    if image_cfg.get("generate") and not item.image:
        if not gateway_alive(str(image_cfg.get("base_url", ""))):
            notes.append("генерация выключена: бэкенд Freefield не отвечает")
            return Media(note="; ".join(notes))
        prompt = image_prompt(item, image_cfg, llm)
        path, error = _try(lambda: generate_image(prompt, image_cfg, out_dir, item.uid))
        if path:
            return Media(kind="photo", path=path, note=f"изображение сгенерировано ({image_cfg.get('app', 'z-image')})")
        notes.append(f"генерация: {error}")
    return Media(note="; ".join(notes))


def _try(func: Any) -> tuple[str, str]:
    try:
        return func()
    except Exception as exc:  # noqa: BLE001 — медиа не должно ронять публикацию
        log.info("медиа: %s", exc)
        return "", f"{type(exc).__name__}: {str(exc)[:120]}"
