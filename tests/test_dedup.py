from __future__ import annotations

import time

from newswire.dedup import Deduper, canonical_url, item_uid, slug_tokens
from newswire.models import Item


def test_slug_tokens_ignore_boilerplate():
    assert "news" not in slug_tokens("https://habr.com/ru/news/12345/")
    assert "openai" in slug_tokens("https://habr.com/ru/news/openai-gpt-6/")


def make_item(title: str, url: str, **kwargs) -> Item:
    item = Item(uid=item_uid(url), url=url, title=title, **kwargs)
    item.fetched_at = time.time()
    item.published_at = kwargs.get("published_at", item.fetched_at)
    return item


def test_canonical_url_drops_tracking_params():
    assert canonical_url("https://techcrunch.com/2026/12/12/x/?utm_source=nl&fbclid=abc") == (
        "https://techcrunch.com/2026/12/12/x"
    )


def test_canonical_url_drops_www_and_trailing_slash():
    assert canonical_url("https://WWW.Habr.com/ru/news/post/") == "https://habr.com/ru/news/post"


def test_canonical_url_arxiv_version():
    a = canonical_url("https://arxiv.org/abs/2401.01234v2")
    b = canonical_url("https://arxiv.org/abs/2401.01234")
    assert a == b


def test_canonical_url_youtube():
    assert canonical_url("https://youtu.be/dQw4w9WgXcQ?si=abc") == canonical_url(
        "https://www.youtube.com/watch?v=dQw4w9WgXcQ&feature=share"
    )


def test_same_url_same_uid():
    assert item_uid("https://a.ru/x?utm_source=t") == item_uid("https://www.a.ru/x")


def test_dedup_drops_exact_seen_url():
    now = time.time()
    dedup = Deduper({}, {make_item("Первый пост", "https://a.ru/1").uid: now})
    kept = dedup.process([make_item("Первый пост", "https://a.ru/1?fbclid=z")], now)
    assert kept == []
    assert dedup.dropped.get("seen") == 1


def test_dedup_clusters_same_story_from_two_sources():
    now = time.time()
    items = [
        make_item("OpenAI выпустила GPT-6 с контекстом 2M токенов", "https://techcrunch.com/gpt-6"),
        make_item("OpenAI представила GPT-6 с контекстом в 2 млн токенов", "https://theverge.com/gpt-6-news"),
    ]
    dedup = Deduper({}, {})
    kept = dedup.process(items, now)
    assert len(kept) == 1
    assert kept[0].cluster_size == 1
    assert dedup.dropped.get("same_story") == 1


def test_dedup_keeps_different_stories():
    now = time.time()
    items = [
        make_item("Nvidia представила ускоритель B300", "https://nvidia.com/news/1"),
        make_item("Firefox 141 ускорил запуска профиля", "https://moz.org/news/2"),
    ]
    dedup = Deduper({}, {})
    assert len(dedup.process(items, now)) == 2


def test_published_cluster_blocks_repost():
    now = time.time()
    item = make_item("Google обновила Gemini до версии 3.1", "https://blog.google/gemini-3-1")
    dedup = Deduper({}, {})
    dedup.process([item], now)
    dedup.mark_published(item.uid)
    again = make_item("Google Gemini 3.1 вышел официально", "https://blog.google/gemini-3-1")
    assert dedup.process([again], now) == []
    assert dedup.dropped.get("published") == 1 or dedup.dropped.get("seen") == 1


def test_dedup_keeps_different_products_of_one_company():
    now = time.time()
    items = [
        make_item("OpenAI выпустила Sora 3", "https://a.ru/sora-3"),
        make_item("OpenAI выпустила GPT-6", "https://b.ru/gpt-6"),
    ]
    assert len(Deduper({}, {}).process(items, now)) == 2


def test_dedup_merges_same_slug_from_different_outlets():
    now = time.time()
    items = [
        make_item("Anthropic обучает модели дольше думать", "https://techcrunch.com/2026/12/10/anthropic-claude-thinking/"),
        make_item("Claude научился рассуждать в два раза дольше", "https://theverge.com/2026/12/11/anthropic-claude-thinking-mode"),
    ]
    kept = Deduper({}, {}).process(items, now)
    assert len(kept) == 1


def test_dedup_keeps_unrelated_titles():
    now = time.time()
    items = [
        make_item("Nvidia представила ускоритель B300 для дата-центров", "https://a.ru/nvidia-b300"),
        make_item("Firefox 141 ускорил запуск профиля на Linux", "https://b.ru/firefox-141"),
    ]
    assert len(Deduper({}, {}).process(items, now)) == 2


def test_old_clusters_are_ignored():
    old = time.time() - 400 * 3600
    item = make_item("Давняя новость про квантовый чип IBM", "https://ibm.com/quantum-chip-old")
    dedup = Deduper({}, {}, window_hours=72)
    dedup.process([item], old)
    new = make_item("Давняя новость про квантовый чип IBM", "https://ibm.com/quantum-chip-old")
    # url тот же, но кластер выпал из окна -> тема снова считается новой
    assert len(dedup.process([new], time.time())) == 1
