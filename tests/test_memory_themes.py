"""长期记忆主题聚类的行为测试。

目标不是精确匹配标签字符串，而是确认：
- 不同话题能被分开，不会全部糊成一团；
- 同一话题的重复表达能收敛成一条主题；
- 主题提示行干净、带次数，不带 [aloud]/[mutter] 这类模式前缀。
"""
from animat.embeddings import HashEmbedder
from animat.memory_themes import MemoryThemeBuilder, MemoryThemeOverrides, build_theme_context
from animat.vector_memory import VectorMemoryStore


def _store():
    embedder = HashEmbedder(128)
    return VectorMemoryStore(embedding_dim=128, embedder=embedder)


def test_distinct_topics_do_not_collapse_into_one():
    store = _store()
    try:
        for text in (
            "充电器在客厅角落里，插头是黑色的",
            "电量只剩百分之二十，我得去找充电器",
            "电池快没电了，客厅的充电器在哪",
            "我要去客厅充电，电量很低",
            "工作台上散落着电路板，我要收拾一下",
            "螺丝刀和电路板摊在桌上，帮小明整理",
            "我站在工作台边，把电路板归拢",
            "今天天气很好，阳光照进房间",
            "窗外下雨了，雨声很轻",
            "天气变冷了，窗户外面有风",
            "阳光很好，我想去窗边晒太阳",
        ):
            store.store(text, text)

        themes = MemoryThemeBuilder(store).build()
        labels = " ".join(theme.label for theme in themes)

        assert len(themes) >= 2, [t.label for t in themes]
        assert "充电器" in labels
        assert "电路板" in labels
        assert "天气" in labels
    finally:
        store.close()


def test_same_topic_repetition_becomes_one_theme():
    store = _store()
    try:
        for text in (
            "工作台上散落着电路板，我要收拾一下",
            "螺丝刀和电路板摊在桌上，帮小明整理",
            "我站在工作台边，把电路板归拢",
            "工作台的电路板和工具需要整理",
        ):
            store.store(text, text)

        themes = MemoryThemeBuilder(store).build()
        assert len(themes) == 1
        assert themes[0].count == 4
        assert "电路板" in themes[0].label
        assert "工作台" in themes[0].label
    finally:
        store.close()


def test_prompt_line_is_clean_and_has_count():
    store = _store()
    try:
        for text, summary in (
            ("我又在收电路板了，小明还没有回来", "[aloud] 我又在收电路板了，小明还没有回来"),
            ("工作台上的电路板散着，我有点想他", "[aloud] 工作台上的电路板散着，我有点想他"),
            ("电路板收好了，工作台空了，心里也空", "[mutter] 电路板收好了，工作台空了，心里也空"),
        ):
            store.store(text, summary, emotion="PANIC", intensity=0.7)

        themes = MemoryThemeBuilder(store).build()
        assert len(themes) == 1
        line = themes[0].to_prompt_line(now=themes[0].last_ts + 30)
        assert "[aloud]" not in line
        assert "[mutter]" not in line
        assert "3 次" in line
        assert "电路板" in line
    finally:
        store.close()


def test_context_limits_number_of_lines():
    store = _store()
    try:
        for text in (
            "充电器在客厅角落里，插头是黑色的",
            "电量只剩百分之二十，我得去找充电器",
            "工作台上散落着电路板，我要收拾一下",
            "螺丝刀和电路板摊在桌上，帮小明整理",
            "今天天气很好，阳光照进房间",
            "窗外下雨了，雨声很轻",
        ):
            store.store(text, text)

        themes = MemoryThemeBuilder(store).build()
        context = build_theme_context(themes, limit=2)
        lines = [line for line in context.splitlines() if line.strip()]
        assert len(lines) <= 2
    finally:
        store.close()


def test_too_few_memories_produce_no_theme():
    store = _store()
    try:
        store.store("只有一条记忆", "只有一条记忆")
        store.store("也只有一条", "也只有一条")
        builder = MemoryThemeBuilder(store, min_cluster_size=3)
        assert builder.build() == []
    finally:
        store.close()


def test_domain_buckets_split_workbench_from_bookshelf():
    """即使两段经历都提到同一个人，也不该被揉成同一个主题。"""
    store = _store()
    try:
        for text in (
            "工作台上散着电路板，小明还没有回来，我先收拾一下",
            "我站在工作台边，把电路板和螺丝刀归拢",
            "工作台的焊点凉了，小明不在，我整理这些板子",
            "电路板摊在工作台上，我拿盒子把它们收起来",
            "书架上的书还是老样子，小明不在，我翻一翻",
            "我走到书架边，看看这些书，让自己静一静",
            "书架就在手边，我抽出书本，一页页看",
            "书架边的阅读让我慢慢平静下来，小明还没回来",
        ):
            store.store(text, text)

        themes = MemoryThemeBuilder(store).build()
        topics = {theme.topic for theme in themes}
        labels = " ".join(theme.label for theme in themes)

        assert "workbench" in topics
        assert "bookshelf" in topics
        assert "电路板" in labels
        assert "书架" in labels
    finally:
        store.close()


def test_theme_overrides_rename_pin_and_hide(tmp_path):
    store = _store()
    try:
        for text in (
            "工作台上散着电路板，我要收拾一下",
            "我站在工作台边，把电路板和螺丝刀归拢",
            "工作台的焊点凉了，我整理这些板子",
            "电路板摊在工作台上，我拿盒子把它们收起来",
            "书架上的书还是老样子，我翻一翻",
            "我走到书架边，看看这些书",
            "书架就在手边，我抽出书本，一页页看",
            "书架边的阅读让我慢慢平静下来",
        ):
            store.store(text, text)

        path = tmp_path / "memory_theme_overrides.json"
        overrides = MemoryThemeOverrides(path)
        overrides.update("workbench", label="  我的\n工作台  ", pinned=True)
        overrides.update("bookshelf", hidden=True)

        builder = MemoryThemeBuilder(store, overrides=overrides)
        visible = builder.build()
        assert [theme.topic for theme in visible] == ["workbench"]
        assert visible[0].label == "我的 工作台"
        assert visible[0].custom_label is True
        assert visible[0].pinned is True
        assert visible[0].to_dict()["pinned"] is True

        every = builder.build(include_hidden=True)
        hidden = next(theme for theme in every if theme.topic == "bookshelf")
        assert hidden.hidden is True
        assert hidden.label == "书架与阅读"
    finally:
        store.close()


def test_theme_override_can_reset_label_and_pin(tmp_path):
    path = tmp_path / "memory_theme_overrides.json"
    overrides = MemoryThemeOverrides(path)
    overrides.update("workbench", label="x" * 40, pinned=True)
    saved = overrides.load()
    assert len(saved["themes"]["workbench"]["label"]) == MemoryThemeOverrides.MAX_LABEL
    assert saved["themes"]["workbench"]["pinned"] is True

    overrides.update("workbench", label="", pinned=False)
    saved = overrides.load()
    assert "label" not in saved["themes"]["workbench"]
    assert saved["themes"]["workbench"]["pinned"] is False

    overrides.update("workbench", reset=True)
    assert overrides.load()["themes"] == {}


def test_theme_override_history_and_undo(tmp_path):
    path = tmp_path / "memory_theme_overrides.json"
    overrides = MemoryThemeOverrides(path)
    assert overrides.history_depth() == 0

    overrides.update("workbench", label="第一次命名", pinned=True)
    overrides.update("workbench", label="第二次命名")
    assert overrides.history_depth() == 2

    # 同样的值再写一次不应制造一条空历史。
    overrides.update("workbench", label="第二次命名")
    assert overrides.history_depth() == 2

    entry = overrides.undo_last()
    assert entry["topic"] == "workbench"
    record = overrides.load()["themes"]["workbench"]
    assert record["label"] == "第一次命名"
    assert record["pinned"] is True
    assert overrides.history_depth() == 1

    overrides.undo_last()
    assert "workbench" not in overrides.load()["themes"]
    assert overrides.history_depth() == 0
    assert overrides.undo_last() is None
