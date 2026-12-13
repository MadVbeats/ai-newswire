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


def test_pick_category_gadgets():
    assert pick_category(["gadgets"], mk("Samsung показала новый складной смартфон", "Galaxy Z")) == "gadgets"
    assert pick_category(["gadgets"], mk("Nintendo готовит новую консоль", "приставка")) == "gadgets"
    # устройство важнее компонента в том же заголовке
    assert pick_category(["it"], mk("Apple выпустила MacBook Air на чипе M5", "ноутбук")) == "gadgets"
    assert pick_category(["it"], mk("TSMC наращивает выпуск чипов", "процессор для дата-центров")) == "chips"


def test_real_rules_pass_device_news():
    """Регресс на боевой гейт: раньше эти заголовки отсеивались как off_topic."""
    from newswire.config import load_rules, load_settings
    from newswire.dedup import item_uid

    rules = load_rules()
    cfg = load_settings().section("pipeline")
    now = time.time()
    titles = [
        ("Sony представила наушники WH-1000XM6 с шумоподавлением", "гарнитура поступит в продажу"),
        ("PlayStation 6 официально анонсирована", "консоль Sony выходит в 2028 году"),
        ("Xiaomi представила часы Watch S5 Pro", "носимая электроника с новым чипом"),
        ("Bose показала колонку с пространственным звуком", "акустика для дома"),
        ("Mercedes представил электрический внедорожник", "электромобиль с ИИ-салоном"),
        ("Dyson выпустил робота-пылесос с манипулятором", "бытовая техника"),
    ]
    items = []
    for index, (title, excerpt) in enumerate(titles):
        url = f"https://3dnews.ru/news/device-{index}"
        items.append(
            Item(
                uid=item_uid(url),
                url=url,
                title=title,
                excerpt=excerpt,
                kind="rss",
                source_name="3DNews",
                weight=0.85,
                published_at=now - 3600,
                fetched_at=now,
            )
        )
    kept, dropped = prefilter(items, rules, cfg, now)
    assert len(kept) == len(titles), dropped
    assert {item.category for item in kept} == {"gadgets"}


def test_real_rules_reject_lifestyle_junk():
    """TechRadar/XDA приносят «как посмотреть» и скидки — это отсекается до LLM."""
    from newswire.config import load_rules, load_settings
    from newswire.dedup import item_uid

    rules = load_rules()
    cfg = load_settings().section("pipeline")
    now = time.time()
    titles = [
        "How to watch UFC 335: Oliveira vs Lopes live stream and start time",
        "AirPods 5 with wireless charging case hits $104 low price on Amazon",
    ]
    items = []
    for index, title in enumerate(titles):
        url = f"https://techradar.com/article/{index}"
        items.append(
            Item(
                uid=item_uid(url),
                url=url,
                title=title,
                excerpt="гаджет android смартфон наушники",
                kind="rss",
                source_name="TechRadar",
                weight=0.7,
                published_at=now - 3600,
                fetched_at=now,
            )
        )
    kept, dropped = prefilter(items, rules, cfg, now)
    assert kept == []
    assert dropped.get("hard_block") == len(titles)


def test_junk_penalty_lowers_priority_without_dropping():
    from newswire.config import load_rules, load_settings
    from newswire.dedup import item_uid

    rules = load_rules()
    cfg = {**load_settings().section("pipeline"), "junk_penalty": 25}
    now = time.time()

    def build(title: str, slug: str) -> Item:
        url = f"https://xda.ru/{slug}"
        return Item(
            uid=item_uid(url),
            url=url,
            title=title,
            excerpt="новый android смартфон с чипом Snapdragon",
            kind="rss",
            source_name="XDA Developers",
            weight=0.75,
            published_at=now - 3600,
            fetched_at=now,
        )

    news = build("Samsung выпустила смартфон Galaxy S27 с новым чипом", "news")
    review = build("I tested the new Samsung Galaxy S27 smartphone for a week", "review")
    kept, _ = prefilter([news, review], rules, cfg, now)
    assert len(kept) == 2
    by_slug = {item.url.rsplit("/", 1)[-1]: item for item in kept}
    assert by_slug["news"].heuristic > by_slug["review"].heuristic


def test_summarize_for_llm_compact_shape():
    item = mk("OpenAI показала новую LLM", "текст" * 300, engagement={"points": 120, "groups": 1})
    row = summarize_for_llm([item], excerpt_chars=100, now=time.time())[0]
    assert row["i"] == 0
    assert len(row["x"]) <= 101
    assert row["e"] == {"points": 120}
    assert "groups" not in row["e"]
