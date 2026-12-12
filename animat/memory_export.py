"""Render a theme's filtered memory stream as a portable Markdown file."""
from __future__ import annotations

from datetime import datetime
from typing import Any, Iterable, Mapping


def _format_timestamp(value: Any) -> str:
    try:
        stamp = float(value)
    except (TypeError, ValueError):
        return "--"
    if stamp <= 0:
        return "--"
    return datetime.fromtimestamp(stamp).strftime("%Y-%m-%d %H:%M:%S")


def _blockquote(text: str) -> str:
    cleaned = str(text or "").replace("\r", "").strip()
    if not cleaned:
        return "> （无文字记录）"
    return "\n".join(f"> {line}" if line else ">" for line in cleaned.split("\n"))


def render_memory_markdown(
    *,
    topic: str,
    label: str,
    items: Iterable[Mapping[str, Any]],
    query: str = "",
    emotion: str = "",
    theme_filter: str = "",
    range_label: str = "",
    sort: str = "time",
    all_total: int = 0,
    generated_at: datetime | None = None,
) -> str:
    """Build a Markdown export with metadata, filters and every filtered item."""
    now = generated_at or datetime.now()
    title = " ".join(str(label or topic or "长期记忆").split())
    lines = [
        f"# {title} · 长期记忆",
        "",
        f"- 导出时间：{now:%Y-%m-%d %H:%M:%S}",
        f"- 主题标识：`{topic}`",
        f"- 主题记忆总数：{int(all_total)} 条",
    ]
    if query:
        lines.append(f"- 搜索词：{query}")
    if emotion:
        lines.append(f"- 情绪筛选：{emotion}")
    if theme_filter:
        lines.append(f"- 主题筛选：{theme_filter}")
    if range_label:
        lines.append(f"- 时间范围：{range_label}")
    if sort == "relevance" and query:
        lines.append("- 排序：相关度（摘要命中 ×3，原文/分类 ×1）")
    else:
        lines.append("- 排序：时间倒序")
    entries = list(items)
    lines.extend([f"- 本次结果：{len(entries)} 条", "", "## 记忆", ""])

    if not entries:
        lines.extend(["> 没有匹配的记忆。", ""])
    for item in entries:
        timestamp = _format_timestamp(item.get("timestamp"))
        emotion_name = str(item.get("emotion") or "").strip() or "UNKNOWN"
        try:
            intensity = max(0.0, min(1.0, float(item.get("intensity") or 0)))
        except (TypeError, ValueError):
            intensity = 0.0
        summary = str(item.get("summary") or "").strip()
        raw = str(item.get("text") or "").strip()
        theme_name = " ".join(str(item.get("theme_label") or "").split())
        heading = f"### {timestamp} · {emotion_name} · 强度 {intensity:.2f}"
        if theme_name:
            heading += f" · {theme_name}"
        lines.extend([
            heading,
            "",
            _blockquote(summary or raw),
        ])
        if raw and raw != summary:
            lines.extend(["", _blockquote(raw)])
        lines.append("")

    lines.append(f"*由 Animat LIVE 导出 · {now:%Y-%m-%d %H:%M:%S}*")
    return "\n".join(lines).rstrip() + "\n"


def export_filename(topic: str, generated_at: datetime | None = None) -> str:
    now = generated_at or datetime.now()
    return f"animat-memory-{topic}-{now:%Y%m%d-%H%M}.md"
