from __future__ import annotations

from pathlib import Path

from newswire import media as media_mod
from newswire.body import extract_video
from newswire.media import Media, looks_like_video, pick_media
from newswire.models import Item

CFG = {
    "prefer": "video",
    "use_source_video": True,
    "use_source_photo": True,
    "image": {"generate": False, "base_url": "http://127.0.0.1:9", "freefield_dir": "D:\\nope"},
}


def item(**kw) -> Item:
    base = {"uid": "u1", "url": "https://x.ru/a", "title": "Тема новости про модель"}
    base.update(kw)
    return Item(**base)


def test_looks_like_video_only_direct_files():
    assert looks_like_video("https://cdn.x.ru/clip.mp4?t=1")
    assert looks_like_video("https://x.ru/a.webm")
    assert not looks_like_video("https://youtube.com/watch?v=abc")
    assert not looks_like_video("https://x.ru/poster.jpg")


def test_media_filename_and_mime():
    photo = Media(kind="photo", path="C:/tmp/abc.png")
    assert photo.filename() == "abc.png" and photo.mime() == "image/png"
    video = Media(kind="video", url="https://cdn.x.ru/clip.mp4?t=3")
    assert video.filename() == "clip.mp4" and video.mime() == "video/mp4"
    assert Media().used is False


def test_extract_video_from_markup():
    html = """
    <meta property="og:video" content="/videos/launch.mp4">
    <video src="clips/intro.webm"></video>
    <source src="https://cdn.x.ru/hd.mp4?raw=1" type="video/mp4">
    """
    assert extract_video(html, "https://site.ru/news/1") == "https://site.ru/videos/launch.mp4"
    only_tag = '<video src="https://site.ru/a/mov.mp4"></video>'
    assert extract_video(only_tag, "https://site.ru/news/1") == "https://site.ru/a/mov.mp4"
    assert extract_video("<p>нет видео</p>", "https://site.ru/news/1") == ""


def test_pick_media_prefers_source_video(monkeypatch, tmp_path: Path):
    monkeypatch.setattr(media_mod, "download_media", lambda url, cfg, out, kind: ("/tmp/c.mp4", ""))
    got = pick_media(item(video="https://cdn.x.ru/c.mp4"), CFG, out_dir=tmp_path)
    assert got.kind == "video" and got.path == "/tmp/c.mp4"


def test_pick_media_falls_back_to_photo_then_link(monkeypatch, tmp_path: Path):
    monkeypatch.setattr(media_mod, "download_media", lambda url, cfg, out, kind: ("", "403"))
    got = pick_media(item(image="https://cdn.x.ru/p.jpg"), CFG, out_dir=tmp_path)
    assert got.kind == "photo" and got.url == "https://cdn.x.ru/p.jpg"
    assert "403" in got.note


def test_pick_media_skips_html_video_links(monkeypatch, tmp_path: Path):
    monkeypatch.setattr(media_mod, "download_media", lambda *a: ("", "не скачается"))
    got = pick_media(item(video="https://youtube.com/watch?v=abc", image=""), CFG, out_dir=tmp_path)
    assert got.kind == ""


def test_pick_media_generates_only_when_no_source_photo(monkeypatch, tmp_path: Path):
    calls: list[str] = []
    monkeypatch.setattr(media_mod, "gateway_alive", lambda base: True)
    monkeypatch.setattr(
        media_mod, "generate_image", lambda prompt, cfg, out, uid: calls.append(prompt) or ("/tmp/g.png", "")
    )
    cfg = {**CFG, "image": {**CFG["image"], "generate": True, "use_llm_prompt": False}}
    got = pick_media(item(image=""), cfg, out_dir=tmp_path)
    assert got.kind == "photo" and got.path == "/tmp/g.png" and calls
    # а при наличии фото источника генерация не вызывается
    calls.clear()
    monkeypatch.setattr(media_mod, "download_media", lambda url, c, o, k: ("/tmp/s.jpg", ""))
    picked = pick_media(item(image="https://cdn/x.jpg"), cfg, out_dir=tmp_path)
    assert picked.path == "/tmp/s.jpg" and calls == []


def test_pick_media_without_backend_returns_empty(monkeypatch, tmp_path: Path):
    monkeypatch.setattr(media_mod, "gateway_alive", lambda base: False)
    cfg = {**CFG, "image": {**CFG["image"], "generate": True}}
    got = pick_media(item(image=""), cfg, out_dir=tmp_path)
    assert got.kind == "" and "Freefield" in got.note


def test_generate_image_reports_missing_project(tmp_path: Path):
    path, error = media_mod.generate_image("prompt", {"freefield_dir": str(tmp_path / "нет")}, tmp_path, "u")
    assert path == "" and "не найден" in error


def test_image_prompt_falls_back_to_template_without_llm():
    prompt = media_mod.image_prompt(item(title="Вышла модель X"), {"style": "editorial illustration"})
    assert prompt.startswith("editorial illustration")
    assert "no text" in prompt.lower()
    assert "Вышла модель X" in prompt
