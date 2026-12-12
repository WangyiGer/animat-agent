from datetime import datetime

from animat.memory_export import export_filename, render_memory_markdown


ITEMS = [
    {
        "id": 1,
        "summary": "在工作台焊电路板",
        "text": "焊台灯亮着\n电路板还没理完",
        "emotion": "PANIC",
        "intensity": 0.82,
        "timestamp": 1797100240.76,
    }
]


def test_markdown_header_includes_filters_and_counts():
    text = render_memory_markdown(
        topic="workbench",
        label="工作台与电路板",
        items=ITEMS * 2,
        query="电路板",
        emotion="PANIC",
        sort="relevance",
        all_total=351,
        generated_at=datetime(2026, 12, 13, 3, 30),
    )
    assert "工作台与电路板 · 长期记忆" in text
    assert "- 搜索词：电路板" in text
    assert "- 情绪筛选：PANIC" in text
    assert "相关度" in text
    assert "- 本次结果：2 条" in text


def test_markdown_quotes_summary_and_raw_text():
    text = render_memory_markdown(
        topic="workbench",
        label="工作台与电路板",
        items=ITEMS,
        all_total=1,
    )
    assert "> 在工作台焊电路板" in text
    assert "> 焊台灯亮着" in text
    assert "> 电路板还没理完" in text
    assert "强度 0.82" in text


def test_markdown_empty_result_has_explicit_note():
    text = render_memory_markdown(
        topic="bookshelf",
        label="书架与阅读",
        items=[],
        query="不存在",
        all_total=27,
    )
    assert "> 没有匹配的记忆。" in text
    assert "本次结果：0 条" in text


def test_export_filename_is_ascii_and_timestamped():
    assert export_filename("workbench", datetime(2026, 12, 13, 3, 30)) == (
        "animat-memory-workbench-20261213-0330.md"
    )


def test_global_export_marks_each_memorys_theme():
    item = {**ITEMS[0], "theme_label": "工作台与电路板"}
    text = render_memory_markdown(
        topic="all",
        label="全部记忆",
        items=[item],
        all_total=364,
    )
    assert text.startswith("# 全部记忆 · 长期记忆")
    assert "· 工作台与电路板" in text


def test_global_export_records_the_selected_theme_filter():
    text = render_memory_markdown(
        topic="all",
        label="全部记忆",
        items=ITEMS[:1],
        query="电路",
        theme_filter="工作台与电路板",
        all_total=364,
    )
    assert "- 主题筛选：工作台与电路板" in text
    assert "- 搜索词：电路" in text


def test_global_export_records_the_time_range():
    text = render_memory_markdown(
        topic="all",
        label="全部记忆",
        items=ITEMS[:1],
        range_label="7 天",
        all_total=364,
    )
    assert "- 时间范围：7 天" in text
