"""
长期记忆主题 — 把零散情景收敛成可复用的经历

单条情景记忆回答的是"刚才发生了什么"；主题回答的是"最近我反复
在经历什么"。后者更适合进入意识流：它不会因为某一句原话被重复
召回，而把模型重新拉回同一个小细节。

实现是确定性的，不额外调用 LLM：
  1. 对已有记忆的 embedding 做贪心聚类（余弦相似度）；
  2. 每个簇统计出现次数、主导情绪、时间范围；
  3. 用高频片段生成主题标签，并挑代表性原话；
  4. 输出可直接放进 system prompt 的短摘要。
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

import numpy as np

from animat.vector_memory import VectorMemory, VectorMemoryStore, normalize_vector

_CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]{2,}")
_STOPWORDS = {
    "我们", "你们", "他们", "自己", "这个", "那个", "这些", "那些",
    "的", "了", "着", "过", "是", "在", "有", "和", "与", "就", "也",
    "都", "还", "又", "不", "没", "很", "太", "更", "最", "一", "个",
    "上", "下", "里", "外", "到", "从", "把", "被", "让", "给", "对",
    "为", "因为", "所以", "但是", "如果", "然后", "现在", "已经",
    "可以", "应该", "还是", "就是", "什么", "怎么", "这样", "那样",
    "一点", "有些", "有点", "觉得", "知道", "看见", "看到", "起来",
    "出来", "过去", "回来", "一个", "一边", "没有", "只是", "还是",
    "不会", "不能", "可能", "真的", "好像", "应该", "地方", "时候",
}
_DOMAIN_KEYWORDS = (
    "电路板", "工作台", "书架", "螺丝刀", "焊点", "工具", "盒子",
    "充电器", "充电", "电量", "电池", "客厅", "房间", "桌子", "门",
    "窗", "灯", "雨", "天气", "电脑", "软件", "任务", "声音",
    "小明", "主人", "陪伴", "孤独", "害怕", "焦虑", "平静", "开心",
    "收拾", "整理", "探索",
)

# 主题域。向量相似度只能回答“这两句话像不像”，回答不了“它们是不
# 是同一类经历”。中文记忆里“小明/工作台/电路板”经常同时出现，单纯
# 靠 512 维字符哈希会把书架、充电、天气也吸进同一条主题。先按领域词
# 分桶，再在桶内聚类，可以让“工作台上的电路板”和“书架边的等待”各
# 自成为主题，同时保留对未知文本的纯向量兜底。
_TOPIC_BUCKETS: dict[str, tuple[str, ...]] = {
    "workbench": (
        "工作台", "电路板", "螺丝刀", "焊点", "工具", "盒子",
        "收拾", "整理", "拆装", "焊接",
    ),
    "bookshelf": (
        "书架", "翻书", "看书", "阅读", "书页", "书本",
    ),
    "power": (
        "充电器", "充电", "电量", "电池", "插座", "电源", "没电",
        "低电", "关机", "续航",
    ),
    "weather": (
        "天气", "阳光", "下雨", "雨声", "风", "窗外", "窗边", "冷",
        "暖", "晒",
    ),
    "social": (
        "小明", "主人", "陪伴", "聊天", "说话", "朋友",
        "孤独", "想他", "想你", "对话",
    ),
}

# 领域锚点。一个场景词（电路板/书架/充电器）比“回来/说话”这类通用
# 社交词更能说明这段经历属于哪里，计分时给更高权重。
_TOPIC_STRONG: dict[str, tuple[str, ...]] = {
    "workbench": ("工作台", "电路板", "螺丝刀", "焊点", "焊接"),
    "bookshelf": ("书架", "看书", "阅读", "书本"),
    "power": ("充电器", "充电", "电量", "电池", "插座", "没电"),
    "weather": ("天气", "阳光", "下雨", "雨声", "窗外"),
    "social": ("小明", "主人", "陪伴", "聊天", "孤独"),
}

# 主题标签优先使用的词。标签只取 3 个词，先保证场景词不被“电量”
# 这种顺带出现的词挤掉。
_TOPIC_PREFERRED: dict[str, tuple[str, ...]] = {
    "workbench": ("工作台", "电路板", "螺丝刀"),
    "bookshelf": ("书架", "阅读", "书本"),
    "power": ("充电器", "电量", "充电"),
    "weather": ("天气", "阳光", "雨"),
    "social": ("小明", "陪伴", "聊天"),
}

# 主题的稳定短标签。比“书架、小明、电量”这种关键词串更清楚，也
# 不会因为某条代表性记忆顺带提到电量就把主题带偏。
_TOPIC_LABELS: dict[str, str] = {
    "workbench": "工作台与电路板",
    "bookshelf": "书架与阅读",
    "power": "充电器与电量",
    "weather": "天气与窗外",
    "social": "小明与陪伴",
}


@dataclass
class MemoryTheme:
    """一个长期记忆主题。"""
    label: str
    count: int
    dominant_emotion: str
    representatives: list[str]
    first_ts: float
    last_ts: float
    keywords: list[str] = field(default_factory=list)
    avg_intensity: float = 0.5
    topic: str = ""
    centroid: Optional[np.ndarray] = None
    members: list[VectorMemory] = field(default_factory=list, repr=False)
    pinned: bool = False
    hidden: bool = False
    custom_label: bool = False

    def to_dict(self) -> dict:
        return {
            "label": self.label,
            "count": self.count,
            "dominant_emotion": self.dominant_emotion,
            "representatives": list(self.representatives),
            "first_ts": self.first_ts,
            "last_ts": self.last_ts,
            "keywords": list(self.keywords),
            "avg_intensity": self.avg_intensity,
            "topic": self.topic,
            "pinned": self.pinned,
            "hidden": self.hidden,
            "custom_label": self.custom_label,
            "summary": "；".join(
                _clip(_clean_summary(r), 80) for r in self.representatives[:2]
            ),
        }

    def to_prompt_line(self, now: Optional[float] = None) -> str:
        now = time.time() if now is None else now
        age = _age_text(max(0.0, now - self.last_ts))
        reps = "；".join(_clip(_clean_summary(r), 56) for r in self.representatives[:2])
        return (
            f"- {self.label}（{self.count} 次，主导情绪 {self.dominant_emotion}，"
            f"最近 {age}）：{reps}"
        )


class MemoryThemeOverrides:
    """用户对长期主题的人工调整，按 topic 持久化。

    主题本身每次从数据库重新聚类，不能把 ``MemoryTheme`` 对象直接存下来；
    这里只保存“工作台这个桶叫什么、是否置顶、是否隐藏”。没有覆盖记录
    的主题继续使用自动生成的标签。写入采用临时文件 + 原子替换，避免
    进程在写到一半时留下半个 JSON。最近 20 次调整会保留 before/after
    快照，支持一步撤销。
    """

    MAX_LABEL = 24
    MAX_HISTORY = 20

    def __init__(self, path: str | Path | None):
        self.path = Path(path) if path else None
        self._lock = threading.RLock()

    def load(self) -> dict:
        with self._lock:
            return self._read()

    def history_depth(self) -> int:
        with self._lock:
            return len(self._read().get("history", []))

    def last_action(self) -> dict | None:
        with self._lock:
            history = self._read().get("history", [])
            return history[-1] if history else None

    def update(
        self,
        topic: str,
        *,
        label: str | None = None,
        pinned: bool | None = None,
        hidden: bool | None = None,
        reset: bool = False,
    ) -> dict | None:
        """更新一个主题桶；``label=""`` 表示恢复自动标签。"""
        with self._lock:
            data = self._read()
            themes = data.setdefault("themes", {}) if isinstance(data, dict) else {}
            before = themes.get(topic)
            before_copy = dict(before) if isinstance(before, dict) else None
            if reset:
                themes.pop(topic, None)
            else:
                record = themes.get(topic)
                if not isinstance(record, dict):
                    record = {}
                if label is not None:
                    cleaned = self._clean_label(label)
                    if cleaned:
                        record["label"] = cleaned
                    else:
                        record.pop("label", None)
                if pinned is not None:
                    record["pinned"] = bool(pinned)
                if hidden is not None:
                    record["hidden"] = bool(hidden)
                if record:
                    themes[topic] = record
                else:
                    themes.pop(topic, None)
            after = themes.get(topic)
            after_copy = dict(after) if isinstance(after, dict) else None
            if before_copy == after_copy:
                return after
            history = data.setdefault("history", [])
            history.append({
                "at": int(time.time()),
                "topic": topic,
                "before": before_copy,
                "after": after_copy,
            })
            if len(history) > self.MAX_HISTORY:
                data["history"] = history[-self.MAX_HISTORY:]
            self._write(data)
            return after

    def undo_last(self) -> dict | None:
        """撤回最近一次主题调整，返回被撤回的 history 条目。"""
        with self._lock:
            data = self._read()
            history = data.get("history", [])
            if not history:
                return None
            entry = history.pop()
            themes = data.setdefault("themes", {})
            topic = entry.get("topic")
            before = entry.get("before")
            if isinstance(topic, str):
                if isinstance(before, dict) and before:
                    themes[topic] = dict(before)
                else:
                    themes.pop(topic, None)
            self._write(data)
            return entry

    def apply(self, themes: list[MemoryTheme]) -> list[MemoryTheme]:
        """把持久化调整套到刚构建出来的主题上。"""
        data = self.load()
        records = data.get("themes", {}) if isinstance(data, dict) else {}
        for theme in themes:
            record = records.get(theme.topic)
            if not isinstance(record, dict):
                continue
            if isinstance(record.get("label"), str) and record["label"]:
                theme.label = record["label"]
                theme.custom_label = True
            if isinstance(record.get("pinned"), bool):
                theme.pinned = record["pinned"]
            if isinstance(record.get("hidden"), bool):
                theme.hidden = record["hidden"]
        return themes

    def _read(self) -> dict:
        if self.path is None or not self.path.exists():
            return {"version": 1, "themes": {}, "history": []}
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {"version": 1, "themes": {}, "history": []}
        if not isinstance(raw, dict):
            return {"version": 1, "themes": {}, "history": []}
        records = raw.get("themes")
        if not isinstance(records, dict):
            records = {}
        clean: dict[str, dict] = {}
        for topic, record in records.items():
            if not isinstance(topic, str) or not isinstance(record, dict):
                continue
            item = self._clean_record(record)
            if item:
                clean[topic] = item

        history: list[dict] = []
        for entry in raw.get("history", []):
            if not isinstance(entry, dict) or not isinstance(entry.get("topic"), str):
                continue
            before = entry.get("before")
            after = entry.get("after")
            history.append({
                "at": int(entry.get("at") or 0),
                "topic": entry["topic"],
                "before": self._clean_record(before) if isinstance(before, dict) else None,
                "after": self._clean_record(after) if isinstance(after, dict) else None,
            })
        if len(history) > self.MAX_HISTORY:
            history = history[-self.MAX_HISTORY:]
        return {"version": 1, "themes": clean, "history": history}

    def _write(self, data: dict) -> None:
        if self.path is None:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        text = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
        tmp = self.path.with_name(
            f"{self.path.name}.{os.getpid()}.{threading.get_ident()}.tmp"
        )
        tmp.write_text(text, encoding="utf-8")
        try:
            # Windows 上另一个进程正好在读旧文件时，ReplaceFile 可能短暂
            # 返回 sharing violation；重试几次比把用户改动作废更稳。
            last_error: OSError | None = None
            for attempt in range(5):
                try:
                    os.replace(tmp, self.path)
                    return
                except OSError as exc:
                    last_error = exc
                    time.sleep(0.03 * (attempt + 1))
            raise last_error if last_error else OSError("theme override write failed")
        finally:
            if tmp.exists():
                try:
                    tmp.unlink()
                except OSError:
                    pass

    @classmethod
    def _clean_record(cls, record: dict) -> dict:
        item: dict = {}
        if isinstance(record.get("label"), str):
            label = cls._clean_label(record["label"])
            if label:
                item["label"] = label
        if isinstance(record.get("pinned"), bool):
            item["pinned"] = record["pinned"]
        if isinstance(record.get("hidden"), bool):
            item["hidden"] = record["hidden"]
        return item

    @classmethod
    def _clean_label(cls, label: str) -> str:
        if not isinstance(label, str):
            return ""
        cleaned = re.sub(r"\s+", " ", label).strip()
        return cleaned[: cls.MAX_LABEL]


class MemoryThemeBuilder:
    """从 VectorMemoryStore 构建主题，不修改原始记忆。"""

    def __init__(
        self,
        store: VectorMemoryStore,
        similarity_threshold: float = 0.18,
        min_cluster_size: int = 2,
        max_themes: int = 4,
        merge_threshold: float = 0.65,
        bucket_similarity_threshold: float = 0.10,
        bucket_merge_threshold: float = 0.45,
        overrides: MemoryThemeOverrides | None = None,
    ):
        self.store = store
        self.similarity_threshold = similarity_threshold
        self.min_cluster_size = min_cluster_size
        self.max_themes = max_themes
        self.merge_threshold = merge_threshold
        # 领域桶已经做了第一层语义约束，桶内可以放宽向量门槛：同一
        # 个书架场景里的不同说法相似度可能只有 0.1~0.2，用全局 0.18
        # 会把它们拆成一堆单条簇，最后被最小簇大小过滤掉。
        self.bucket_similarity_threshold = bucket_similarity_threshold
        self.bucket_merge_threshold = bucket_merge_threshold
        self.overrides = overrides

    def build(self, *, include_hidden: bool = False) -> list[MemoryTheme]:
        memories = [m for m in self.store.memories if m.text.strip()]
        if len(memories) < self.min_cluster_size:
            return []

        grouped: dict[str, list[VectorMemory]] = {}
        unmatched: list[VectorMemory] = []
        for mem in sorted(memories, key=lambda m: m.timestamp):
            topic = self._match_topic(mem.text)
            if topic:
                grouped.setdefault(topic, []).append(mem)
            else:
                unmatched.append(mem)

        themes: list[MemoryTheme] = []
        for topic, members in grouped.items():
            if len(members) >= self.min_cluster_size:
                themes.extend(self._themes_from_members(
                    members,
                    topic,
                    similarity_threshold=self.bucket_similarity_threshold,
                    merge_threshold=self.bucket_merge_threshold,
                ))
        # 没有命中任何领域词的记忆仍然走纯向量聚类，避免新话题被丢掉。
        if len(unmatched) >= self.min_cluster_size:
            themes.extend(self._themes_from_members(
                unmatched,
                "other",
                similarity_threshold=self.similarity_threshold,
                merge_threshold=self.merge_threshold,
            ))

        if self.overrides is not None:
            self.overrides.apply(themes)
        themes.sort(
            key=lambda t: (
                0 if t.pinned else 1,
                -t.count,
                -t.avg_intensity,
                -t.last_ts,
            ),
        )
        visible = [t for t in themes if not t.hidden][: self.max_themes]
        if not include_hidden:
            return visible
        hidden = [t for t in themes if t.hidden]
        return visible + hidden

    @staticmethod
    def _match_topic(text: str) -> str:
        """按领域词把记忆分到最贴近的经历桶。

        计分同时考虑出现次数和词长：``工作台`` 比 ``整理`` 更能定义
        一个场景，避免一句“整理一下”把无关记忆吸进工作台。
        """
        best_topic = ""
        best_score = 0.0
        for topic, keywords in _TOPIC_BUCKETS.items():
            strong = _TOPIC_STRONG.get(topic, ())
            score = 0.0
            for keyword in keywords:
                count = text.count(keyword)
                if count:
                    weight = 2.5 if keyword in strong else 1.0
                    score += count * weight * (1.0 + len(keyword) / 4.0)
            if score > best_score:
                best_topic = topic
                best_score = score
        return best_topic

    def _themes_from_members(
        self,
        members: list[VectorMemory],
        topic: str,
        *,
        similarity_threshold: float,
        merge_threshold: float,
    ) -> list[MemoryTheme]:
        clusters: list[dict] = []
        for mem in members:
            vec = mem.embedding
            best_index = -1
            best_score = -1.0
            for i, cluster in enumerate(clusters):
                score = float(np.dot(cluster["centroid"], vec))
                if score > best_score:
                    best_score = score
                    best_index = i
            if best_index >= 0 and best_score >= similarity_threshold:
                cluster = clusters[best_index]
                cluster["members"].append(mem)
                cluster["centroid"] = _update_centroid(cluster["centroid"], vec)
            else:
                clusters.append({"centroid": vec.copy(), "members": [mem]})

        themes = [
            self._theme(cluster["members"], topic=topic)
            for cluster in clusters
        ]
        # 先把小簇也放进来合并，再按最小簇大小过滤。否则一个只出现
        # 一次的近义说法会在合并前被丢掉，主题永远收不全。
        themes = self._merge_similar(themes, threshold=merge_threshold)
        return [t for t in themes if t.count >= self.min_cluster_size]

    def _merge_similar(
        self,
        themes: list[MemoryTheme],
        *,
        threshold: float | None = None,
    ) -> list[MemoryTheme]:
        """合并被贪心聚类切开的同一主题。

        贪心分配有一个已知问题：先形成的大簇会把质心拉宽，后面语义
        相近但用词更偏的记忆可能落到第二个簇。这里按质心再做一轮
        合并，避免出现"电路板（48 次）"和"小明+电路板（11 次）"
        两个其实是一件事的主题。
        """
        merged = True
        while merged and len(themes) > 1:
            merged = False
            for i in range(len(themes)):
                for j in range(i + 1, len(themes)):
                    if themes[i].centroid is None or themes[j].centroid is None:
                        continue
                    similarity = float(np.dot(themes[i].centroid, themes[j].centroid))
                    merge_at = self.merge_threshold if threshold is None else threshold
                    if similarity >= merge_at:
                        members = themes[i].members + themes[j].members
                        topic = themes[i].topic
                        themes = [
                            t for k, t in enumerate(themes) if k not in (i, j)
                        ]
                        themes.append(self._theme(members, topic=topic))
                        merged = True
                        break
                if merged:
                    break
        return themes

    def _theme(self, members: list[VectorMemory], topic: str = "") -> MemoryTheme:
        emotion_counts = Counter(m.emotion for m in members)
        dominant_emotion = emotion_counts.most_common(1)[0][0]
        representatives = [
            m.summary or m.text
            for m in sorted(
                members,
                # 代表原句按事件本身的强度与发生时间挑，不按被动刷新的 last_access
                key=lambda m: (m.intensity, m.timestamp),
                reverse=True,
            )
        ]
        keywords = _extract_keywords(
            (m.text for m in members),
            preferred_terms=_TOPIC_PREFERRED.get(topic, ()),
        )
        label = _TOPIC_LABELS.get(topic) or (
            "、".join(keywords[:3]) if keywords else _clip(representatives[0], 18)
        )
        return MemoryTheme(
            label=label,
            count=len(members),
            dominant_emotion=dominant_emotion,
            representatives=representatives[:3],
            first_ts=min(m.timestamp for m in members),
            last_ts=max(m.timestamp for m in members),
            keywords=keywords,
            avg_intensity=sum(m.intensity for m in members) / len(members),
            topic=topic,
            centroid=_cluster_centroid(members),
            members=list(members),
        )


def build_theme_context(themes: list[MemoryTheme], limit: int = 3) -> str:
    """把主题格式化成一段不超过 3 条的短上下文。"""
    if not themes:
        return ""
    now = time.time()
    return "\n".join(t.to_prompt_line(now=now) for t in themes[:limit])


def _update_centroid(centroid: np.ndarray, vec: np.ndarray) -> np.ndarray:
    return normalize_vector(centroid + vec)


def _cluster_centroid(members: list[VectorMemory]) -> np.ndarray:
    if not members:
        return np.zeros(1, dtype=np.float32)
    total = np.sum([m.embedding for m in members], axis=0)
    return normalize_vector(total)


def _is_redundant(term: str, existing_terms: list[str]) -> bool:
    """判断候选词是否和已选词重复或只差半个词。"""
    for existing in existing_terms:
        if term in existing or existing in term:
            return True
        # 共享任意一个二字片段就视为半截重复，例如"作台上的"
        # 和"工作台"共享"作台"。
        if any(term[i:i + 2] in existing for i in range(max(0, len(term) - 1))):
            return True
    return False


def _extract_keywords(
    texts,
    top_k: int = 4,
    preferred_terms: tuple[str, ...] = (),
) -> list[str]:
    texts = [t or "" for t in texts]
    selected: list[str] = []

    # 先放当前主题域的锚点词，避免“电量”这类顺带出现的词把场景词
    # 挤到第 4 位之后。
    for term in preferred_terms:
        if any(term in text for text in texts) and not _is_redundant(term, selected):
            selected.append(term)
            if len(selected) >= top_k:
                return selected

    # 再认领域词。这个房间里的"电路板/工作台/充电器"比通用 n-gram
    # 更能说明主题，也不会切出"些电路板"这种半截词。
    domain_counts: Counter[str] = Counter()
    for text in texts:
        for keyword in _DOMAIN_KEYWORDS:
            count = text.count(keyword)
            if count:
                domain_counts[keyword] += count
    for term, _count in sorted(
        domain_counts.items(),
        key=lambda item: (item[1] * len(item[0]), len(item[0])),
        reverse=True,
    ):
        if _is_redundant(term, selected):
            continue
        selected.append(term)
        if len(selected) >= top_k:
            return selected

    # 领域词不够时，用 2~4 字片段兜底。
    counts: Counter[str] = Counter()
    for text in texts:
        for run in _CJK_RUN_RE.findall(text):
            # 2~4 字片段；长片段权重更高，避免只挑到"工作"这种半截词。
            for size in (2, 3, 4):
                for i in range(0, max(0, len(run) - size + 1)):
                    term = run[i:i + size]
                    if term in _STOPWORDS:
                        continue
                    if any(stop in term for stop in ("我的", "他的", "她的")):
                        continue
                    counts[term] += 1
    ranked = sorted(
        counts.items(),
        key=lambda item: (item[1] * len(item[0]), item[1], len(item[0])),
        reverse=True,
    )
    for term, _count in ranked:
        if _is_redundant(term, selected):
            continue
        selected.append(term)
        if len(selected) >= top_k:
            break
    return selected


def _clean_summary(text: str) -> str:
    text = re.sub(r"^\[(?:aloud|mutter)\]\s*", "", (text or "").strip())
    return text.replace("\n", " ").strip()


def _age_text(seconds: float) -> str:
    if seconds < 60:
        return "刚刚"
    if seconds < 3600:
        return f"{int(seconds // 60)} 分钟前"
    if seconds < 86400:
        return f"{int(seconds // 3600)} 小时前"
    return f"{int(seconds // 86400)} 天前"


def _clip(text: str, limit: int) -> str:
    text = (text or "").replace("\n", " ").strip()
    return text if len(text) <= limit else text[: limit - 1] + "…"
