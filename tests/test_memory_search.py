from animat.memory_search import emotion_facets, filter_memory_items, normalize_query


ITEMS = [
    {"id": 1, "summary": "在工作台焊电路板", "text": "焊台灯亮着", "emotion": "PANIC", "category": "work"},
    {"id": 2, "summary": "翻开一本书", "text": "书架第二层", "emotion": "SEEKING", "category": "read"},
    {"id": 3, "summary": "充电器指示灯变绿", "text": "电量回到 82%", "emotion": "PANIC", "category": "power"},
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
