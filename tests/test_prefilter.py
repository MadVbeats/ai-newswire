from __future__ import annotations

import time

from newswire.dedup import item_uid
from newswire.models import Item
from newswire.prefilter import gate_hits, heuristic, pick_category, prefilter, summarize_for_llm

RULES = {
    "max_age_hours": 36,
    "max_age_hours_official": 96,
    "gates": {
        "min_hits": 1,
        "groups": {
            "ai": ["нейросет", "llm", "model"],
            "it": ["cloud", "gpu", "уязвимост"],
            "dev": ["typescript", "compiler"],
        },
    },
    "hard_block": ["промокод", "вебинар", "airdrop"],
    "soft_block": ["топ-", "подборка"],
    "arxiv": {"require_any": ["llm"], "block_any": ["genome"]},
}
CFG = {"max_candidates_per_run": 100, "max_age_hours": 36, "max_age_hours_official": 96}


def mk(title: str, excerpt: str = "", *, age_h: float = 2.0, kind: str = "rss", **kw) -> Item:
    url = kw.pop("url", f"https://example.com/{abs(hash(title))}")
    now = time.time()
    item = Item(
        uid=item_uid(url),
        url=url,
        title=title,
        excerpt=excerpt,
        kind=kind,
        published_at=now - age_h * 3600,
        fetched_at=now,
        **kw,
    )
    return item


def test_prefilter_drops_offtopic():
    items = [mk("Как выбрать тур на Мальдивы", "отдых, пляж, цена путёвки")]
    kept, dropped = prefilter(items, RULES, CFG, time.time())
    assert kept == []
    assert dropped.get("off_topic") == 1


def test_prefilter_drops_promo():
    items = [mk("Промокод на скидку 50% в облако Mail.ru", "нейросети и облачные сервисы")]
    kept, dropped = prefilter(items, RULES, CFG, time.time())
    assert kept == []
    assert dropped.get("hard_block") == 1


def test_prefilter_drops_stale():
    items = [mk("Новая LLM от Meta вышла", "модель llama 5", age_h=120)]
    kept, dropped = prefilter(items, RULES, CFG, time.time())
    assert kept == []
    assert dropped.get("stale") == 1


def test_prefilter_keeps_topic_item_and_scores_it():
    items = [mk("Meta выпустила Llama 5 — модель стала компактнее", "новая llm, веса открыты", weight=1.2,
               engagement={"points": 900})]
    kept, _ = prefilter(items, RULES, CFG, time.time())
    assert len(kept) == 1
    assert kept[0].score is None
    assert kept[0].heuristic > 30
    assert kept[0].category == "models"


def test_prefilter_official_source_gets_longer_window():
    items = [mk("DeepMind опубликовал исследование по aligned llm", "нейросети", age_h=60, official=True)]
    kept, _ = prefilter(items, RULES, CFG, time.time())
    assert len(kept) == 1


def test_arxiv_gate():
    items = [
        mk("LLM reasoning benchmark для code generation", "abstract", kind="arxiv"),
        mk("Genome folding in plants", "abstract", kind="arxiv"),
    ]
    kept, dropped = prefilter(items, RULES, CFG, time.time())
    assert len(kept) == 1
    assert dropped.get("arxiv_gate") == 1


def test_soft_block_needs_two_groups():
    items = [mk("Топ-10 инструментов для llm", "подборка")]
    kept, dropped = prefilter(items, RULES, CFG, time.time())
    assert kept == []
    assert dropped.get("off_topic") == 1


def test_gate_hits_counts_groups():
    groups = RULES["gates"]["groups"]
    matched, names = gate_hits("новости про llm и cloud", groups)
    assert matched == 2
    assert set(names) == {"ai", "it"}


def test_heuristic_prefers_fresh_and_buzzy():
    now = time.time()
    fresh = mk("Свежая llm новость", "", age_h=1.0)
    stale = mk("Свежая llm новость", "", age_h=30.0)
    buzz = mk("Свежая llm новость", "", age_h=1.0)
    buzz.cluster_size = 4
    assert heuristic(fresh, now, 1) > heuristic(stale, now, 1)
    assert heuristic(buzz, now, 1) > heuristic(fresh, now, 1)


def test_pick_category_security():
    assert pick_category(["it"], mk("Обнаружена уязвимость в популярном cloud-провайдере", "")) == "security"


def test_summarize_for_llm_compact_shape():
    item = mk("OpenAI показала новую LLM", "текст" * 300, engagement={"points": 120, "groups": 1})
    row = summarize_for_llm([item], excerpt_chars=100, now=time.time())[0]
    assert row["i"] == 0
    assert len(row["x"]) <= 101
    assert row["e"] == {"points": 120}
    assert "groups" not in row["e"]
