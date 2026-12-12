from animat.memory_search import (
    emotion_facets,
    filter_memory_items,
    filter_memory_items_by_theme,
    filter_memory_items_since,
    normalize_query,
    rank_memory_items,
    theme_facets,
)


ITEMS = [
    {"id": 1, "summary": "在工作台焊电路板", "text": "焊台灯亮着", "emotion": "PANIC", "category": "work", "topic": "workbench", "theme_label": "工作台与电路板"},
    {"id": 2, "summary": "翻开一本书", "text": "书架第二层", "emotion": "SEEKING", "category": "read", "topic": "bookshelf", "theme_label": "书架与阅读"},
    {"id": 3, "summary": "充电器指示灯变绿", "text": "电量回到 82%", "emotion": "PANIC", "category": "power", "topic": "power", "theme_label": "充电器与电量"},
]


def test_normalize_query_collapses_whitespace():
    assert normalize_query("  电路   工作台 \n") == "电路 工作台"


def test_filter_searches_summary_and_text_case_insensitively():
    assert [item["id"] for item in filter_memory_items(ITEMS, query="焊台")] == [1]
    assert [item["id"] for item in filter_memory_items(ITEMS, query="书架")] == [2]
    assert [item["id"] for item in filter_memory_items(ITEMS, query="82%")] == [3]


def test_filter_requires_all_terms():
    assert [item["id"] for item in filter_memory_items(ITEMS, query="工作台 电路")] == [1]
    assert filter_memory_items(ITEMS, query="工作台 书架") == []


def test_filter_by_emotion_is_exact():
    assert [item["id"] for item in filter_memory_items(ITEMS, emotion="panic")] == [1, 3]
    assert [item["id"] for item in filter_memory_items(ITEMS, emotion="SEEKING")] == [2]
    assert filter_memory_items(ITEMS, emotion="RAGE") == []


def test_emotion_facets_sort_by_count_then_name():
    facets = emotion_facets(ITEMS)
    assert facets == [
        {"name": "PANIC", "count": 2},
        {"name": "SEEKING", "count": 1},
    ]


def test_empty_filters_keep_every_item():
    assert filter_memory_items(ITEMS) == ITEMS


def test_rank_prioritizes_more_hits_over_newer_timestamp():
    items = [
        {"id": "newer", "summary": "电路板", "text": "", "timestamp": 200},
        {"id": "older", "summary": "电路板电路板", "text": "电路板", "timestamp": 100},
    ]
    assert [item["id"] for item in rank_memory_items(items, "电路板")] == ["older", "newer"]


def test_rank_uses_newest_as_tie_breaker():
    items = [
        {"id": "old", "summary": "电路板", "text": "", "timestamp": 100},
        {"id": "new", "summary": "电路板", "text": "", "timestamp": 200},
    ]
    assert [item["id"] for item in rank_memory_items(items, "电路板")] == ["new", "old"]


def test_rank_without_query_keeps_input_order():
    assert rank_memory_items(ITEMS, "") == ITEMS


def test_filter_by_theme_keeps_only_that_topic():
    assert [item["id"] for item in filter_memory_items_by_theme(ITEMS, "workbench")] == [1]
    assert filter_memory_items_by_theme(ITEMS, "missing") == []
    assert filter_memory_items_by_theme(ITEMS, "") == ITEMS


def test_theme_facets_count_by_topic_with_labels():
    items = [ITEMS[0], {**ITEMS[0], "id": 4}, ITEMS[1]]
    assert theme_facets(items) == [
        {"topic": "workbench", "label": "工作台与电路板", "count": 2},
        {"topic": "bookshelf", "label": "书架与阅读", "count": 1},
    ]


def test_filter_since_keeps_recent_items_and_skips_bad_timestamps():
    items = [
        {"id": "old", "timestamp": 100},
        {"id": "new", "timestamp": 200},
        {"id": "bad", "timestamp": "not-a-number"},
    ]
    assert [item["id"] for item in filter_memory_items_since(items, 150)] == ["new"]
    assert filter_memory_items_since(items, None) == items


def test_filter_since_accepts_numeric_strings_and_zero_cutoff():
    items = [{"id": "one", "timestamp": "1700000000"}]
    assert [item["id"] for item in filter_memory_items_since(items, 0)] == ["one"]
