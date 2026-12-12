from __future__ import annotations

import hashlib
import re
from typing import Any
from urllib.parse import parse_qsl, quote, unquote, urlencode, urlsplit, urlunsplit

from rapidfuzz import fuzz

from .models import Item
from .textutil import entity_tokens, normalize_for_match

TRACK_PARAMS = {
    "utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content", "utm_id",
    "fbclid", "gclid", "dclid", "msclkid", "twclid", "igshid", "mc_cid", "mc_eid",
    "cmp", "share", "sharing", "ref_src", "ref", "source", "si", "feature", "srcid", "s_cid",
    "ncat", "nsm", "abg",
}
_ARXIV_VERSION = re.compile(r"(v\d+)$", re.IGNORECASE)


def canonical_url(url: str) -> str:
    """Приводит ссылку к каноничному виду, чтобы один и тот же материал не считался новым."""
    raw = (url or "").strip()
    if not raw:
        return ""
    parts = urlsplit(raw)
    host = parts.netloc.lower()
    if host.startswith("www."):
        host = host[4:]
    path = unquote(parts.path)
    if path.endswith("/"):
        path = path.rstrip("/") or "/"

    query = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True)]
    if host in ("youtube.com", "m.youtube.com", "youtu.be"):
        vid = next((v for k, v in query if k == "v"), "")
        if not vid and host == "youtu.be" and path.strip("/"):
            vid = path.strip("/").split("/")[0]
        if vid:
            return f"https://youtube.com/watch?v={vid}"
        host = "youtube.com"
    elif host.endswith("arxiv.org"):
        path = _ARXIV_VERSION.sub("", path)
        query = [(k, v) for k, v in query if k == "id"]
    else:
        keep_keys = {"reddit.com": {"context"}}.get(host, set())
        query = [(k, v) for k, v in query if k.lower() not in TRACK_PARAMS or k.lower() in keep_keys]

    return urlunsplit(("https", host, quote(path, safe="/-_.~%@&="), urlencode(query), ""))


def item_uid(url: str) -> str:
    return hashlib.sha1(canonical_url(url).encode("utf-8")).hexdigest()[:16]


def slug_tokens(url: str) -> set[str]:
    parts = urlsplit(canonical_url(url))
    words = re.split(r"[-_/?=&.]+", parts.path.lower())
    return {w for w in words if len(w) > 3 and not w.isdigit() and w not in {"news", "article", "post"}}


def title_similarity(norm_a: str, tokens_a: set[str], norm_b: str, tokens_b: set[str]) -> float:
    """Комбинированная метрика заголовков: порядок слов + пересечение содержательных токенов.

    token_sort_ratio сам по себе не ловит перепечатки одного сюжета разными изданиями
    ("выпустила" vs "представила"), поэтому добавлена доля общих токенов.
    """
    union = tokens_a | tokens_b
    if not union:
        return 0.0
    jaccard = len(tokens_a & tokens_b) / len(union)
    blended = 0.55 * fuzz.token_set_ratio(norm_a, norm_b) + 45.0 * jaccard
    return max(fuzz.token_sort_ratio(norm_a, norm_b), blended)


def _entity_conflict(entities_a: set[str], entities_b: set[str]) -> bool:
    """У каждой темы своё название продукта (Sora 3 vs GPT-6) — это разные сюжеты."""
    return bool(entities_a - entities_b) and bool(entities_b - entities_a)


class Deduper:
    """Кластеризует повторы: один сюжет из разных источников = одна тема + сигнал значимости."""

    def __init__(
        self,
        clusters: dict[str, dict[str, Any]],
        seen: dict[str, float],
        *,
        window_hours: float = 72.0,
        title_similarity: float = 52.0,
        slug_similarity: float = 0.7,
        keep_clusters: int = 600,
    ) -> None:
        self.clusters = clusters
        self.seen = seen
        self.window_s = window_hours * 3600
        self.threshold = title_similarity
        self.slug_threshold = slug_similarity
        self.keep_clusters = keep_clusters
        self.dropped: dict[str, int] = {}
        self._recent: list[dict[str, Any]] = []
        self._index: dict[str, list[int]] = {}

    # --- индекс по токенам, чтобы не перебирать все кластеры для каждой темы ---
    def _reindex(self, now: float) -> None:
        recent = [c for c in self.clusters.values() if now - c.get("first_ts", 0) <= self.window_s]
        recent.sort(key=lambda c: c.get("first_ts", 0), reverse=True)
        self._recent = recent[: self.keep_clusters]
        self._index = {}
        for position, cluster in enumerate(self._recent):
            for token in cluster.get("tokens", []):
                self._index.setdefault(token, []).append(position)

    def _register(self, cluster: dict[str, Any]) -> None:
        position = len(self._recent)
        self._recent.append(cluster)
        for token in cluster.get("tokens", []):
            self._index.setdefault(token, []).append(position)

    def process(self, items: list[Item], now: float) -> list[Item]:
        kept: list[Item] = []
        self._reindex(now)
        for item in sorted(items, key=lambda it: -(it.published_at or it.fetched_at)):
            if item.uid in self.seen:
                self._drop("seen")
                continue
            norm = normalize_for_match(item.title)
            tokens = set(norm.split())
            entities = entity_tokens(item.title)
            match = (
                self._match_url(item)
                or self._match_title(norm, tokens, entities)
                or self._match_slug(item)
            )
            if match is not None:
                match["count"] = int(match.get("count", 1)) + 1
                match.setdefault("uids", []).append(item.uid)
                self.seen[item.uid] = now
                item.cluster = match["cid"]
                item.cluster_size = int(match["count"])
                self._drop("published" if match.get("published") else "same_story")
                continue
            cid = item.uid
            cluster = {
                "cid": cid,
                "uid": cid,
                "url": canonical_url(item.url),
                "title": item.title[:200],
                "title_norm": norm,
                "tokens": sorted(tokens),
                "entities": sorted(entities),
                "first_ts": now,
                "count": 1,
                "published": False,
                "uids": [cid],
            }
            self.clusters[cid] = cluster
            self._register(cluster)
            item.cluster = cid
            item.cluster_size = 1
            kept.append(item)
        return kept

    def _drop(self, reason: str) -> None:
        self.dropped[reason] = self.dropped.get(reason, 0) + 1

    def _match_url(self, item: Item) -> dict[str, Any] | None:
        target = canonical_url(item.url)
        for cluster in self._recent:
            if cluster.get("url") == target:
                return cluster
        return None

    def _match_title(self, norm: str, tokens: set[str], entities: set[str]) -> dict[str, Any] | None:
        if len(norm) < 12 or len(tokens) < 3:
            return None
        shared: dict[int, int] = {}
        for token in tokens:
            for position in self._index.get(token, ()):
                shared[position] = shared.get(position, 0) + 1
        best: tuple[float, dict[str, Any]] | None = None
        for position, overlap in shared.items():
            if overlap < 2 and len(tokens) > 3:
                continue
            cluster = self._recent[position]
            other = set(cluster.get("tokens", []))
            if _entity_conflict(entities, set(cluster.get("entities", []))):
                continue
            score = title_similarity(norm, tokens, cluster.get("title_norm", ""), other)
            if score >= self.threshold and (best is None or score > best[0]):
                best = (score, cluster)
        return best[1] if best else None

    def _match_slug(self, item: Item) -> dict[str, Any] | None:
        """Один и тот же слаг у нескольких изданий — почти всегда один сюжет."""
        mine = slug_tokens(item.url)
        if len(mine) < 3:
            return None
        for cluster in self._recent:
            theirs = slug_tokens(cluster.get("url", ""))
            if len(theirs) < 3:
                continue
            if len(mine & theirs) / max(1, len(mine | theirs)) >= self.slug_threshold:
                return cluster
        return None

    def mark_published(self, uid: str) -> None:
        cluster = self.clusters.get(uid)
        if cluster:
            cluster["published"] = True

    def prune(self, now: float, horizon_days: float = 30.0) -> None:
        cutoff = now - horizon_days * 86400
        for cid in [cid for cid, value in self.clusters.items() if value.get("first_ts", 0) < cutoff]:
            del self.clusters[cid]
        if len(self.clusters) > self.keep_clusters:
            ordered = sorted(self.clusters.items(), key=lambda kv: kv[1].get("first_ts", 0))
            for cid, _ in ordered[: len(self.clusters) - self.keep_clusters]:
                del self.clusters[cid]
