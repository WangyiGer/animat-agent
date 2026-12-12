"""Long-term memory stream search helpers.

The LIVE drawer keeps one cached, unfiltered member list per theme.  Search
and emotion filtering happen on that list, so typing in the drawer never
re-runs clustering or touches SQLite again.
"""
from __future__ import annotations

from collections import Counter
from typing import Any, Iterable, Mapping

_SEARCH_FIELDS = ("summary", "text", "category")


def normalize_query(query: str | None) -> str:
    """Collapse whitespace so " 电路   工作台 " and "电路 工作台" match alike."""
    return " ".join(str(query or "").split())


def _haystack(item: Mapping[str, Any]) -> str:
    return " ".join(str(item.get(field) or "") for field in _SEARCH_FIELDS).casefold()


def filter_memory_items(
    items: Iterable[Mapping[str, Any]],
    *,
    query: str = "",
    emotion: str = "",
) -> list[Mapping[str, Any]]:
    """Filter by all query terms (AND) and an optional exact emotion label."""
    normalized = normalize_query(query)
    terms = [term.casefold() for term in normalized.split()]
    expected_emotion = str(emotion or "").strip().upper()
    result: list[Mapping[str, Any]] = []
    for item in items:
        item_emotion = str(item.get("emotion") or "").strip().upper()
        if expected_emotion and item_emotion != expected_emotion:
            continue
        if terms:
            blob = _haystack(item)
            if any(term not in blob for term in terms):
                continue
        result.append(item)
    return result


def emotion_facets(items: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Count emotion labels, highest first, with a stable name tie-breaker."""
    counter: Counter[str] = Counter()
    for item in items:
        name = str(item.get("emotion") or "").strip().upper()
        if name:
            counter[name] += 1
    return [
        {"name": name, "count": count}
        for name, count in sorted(counter.items(), key=lambda pair: (-pair[1], pair[0]))
    ]


def filter_memory_items_by_theme(
    items: Iterable[Mapping[str, Any]],
    theme: str = "",
) -> list[Mapping[str, Any]]:
    """Keep only memories belonging to one theme; an empty theme means all."""
    expected = str(theme or "").strip()
    if not expected:
        return list(items)
    return [item for item in items if str(item.get("topic") or "") == expected]


def filter_memory_items_since(
    items: Iterable[Mapping[str, Any]],
    since: float | None,
) -> list[Mapping[str, Any]]:
    """Keep memories at or after a timestamp; None means no time limit."""
    if since is None:
        return list(items)
    kept: list[Mapping[str, Any]] = []
    for item in items:
        try:
            timestamp = float(item.get("timestamp") or 0)
        except (TypeError, ValueError):
            continue
        if timestamp >= since:
            kept.append(item)
    return kept


def theme_facets(items: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Count themes by memory volume, highest first, with a stable tie-breaker."""
    labels: dict[str, str] = {}
    counter: Counter[str] = Counter()
    for item in items:
        topic = str(item.get("topic") or "").strip()
        if not topic:
            continue
        counter[topic] += 1
        if topic not in labels:
            labels[topic] = " ".join(str(item.get("theme_label") or topic).split())
    return [
        {"topic": topic, "label": labels[topic], "count": count}
        for topic, count in sorted(counter.items(), key=lambda pair: (-pair[1], pair[0]))
    ]


def _term_score(item: Mapping[str, Any], terms: list[str]) -> int:
    summary = str(item.get("summary") or "").casefold()
    text = str(item.get("text") or "").casefold()
    category = str(item.get("category") or "").casefold()
    score = 0
    for term in terms:
        # 摘要是压缩后的主线，命中权重高于原文和分类。
        score += summary.count(term) * 3
        score += text.count(term)
        score += category.count(term)
    return score


def rank_memory_items(items: Iterable[Mapping[str, Any]], query: str) -> list[Mapping[str, Any]]:
    """Sort search matches by relevance, newest first inside equal scores."""
    terms = [term.casefold() for term in normalize_query(query).split()]
    if not terms:
        return list(items)

    def sort_key(item: Mapping[str, Any]) -> tuple[int, float]:
        try:
            timestamp = float(item.get("timestamp") or 0)
        except (TypeError, ValueError):
            timestamp = 0.0
        return -_term_score(item, terms), -timestamp

    return sorted(items, key=sort_key)
