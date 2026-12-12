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

import re
import time
from collections import Counter
from dataclasses import dataclass, field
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
    centroid: Optional[np.ndarray] = None
    members: list[VectorMemory] = field(default_factory=list, repr=False)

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


class MemoryThemeBuilder:
    """从 VectorMemoryStore 构建主题，不修改原始记忆。"""

    def __init__(
        self,
        store: VectorMemoryStore,
        similarity_threshold: float = 0.18,
        min_cluster_size: int = 2,
        max_themes: int = 4,
        merge_threshold: float = 0.65,
    ):
        self.store = store
        self.similarity_threshold = similarity_threshold
        self.min_cluster_size = min_cluster_size
        self.max_themes = max_themes
        self.merge_threshold = merge_threshold

    def build(self) -> list[MemoryTheme]:
        memories = [m for m in self.store.memories if m.text.strip()]
        if len(memories) < self.min_cluster_size:
            return []

        clusters: list[dict] = []
        for mem in sorted(memories, key=lambda m: m.timestamp):
            vec = mem.embedding
            best_index = -1
            best_score = -1.0
            for i, cluster in enumerate(clusters):
                score = float(np.dot(cluster["centroid"], vec))
                if score > best_score:
                    best_score = score
                    best_index = i
            if best_index >= 0 and best_score >= self.similarity_threshold:
                cluster = clusters[best_index]
                cluster["members"].append(mem)
                cluster["centroid"] = _update_centroid(cluster["centroid"], vec)
            else:
                clusters.append({"centroid": vec.copy(), "members": [mem]})

        themes = [self._theme(cluster["members"]) for cluster in clusters]
        # 先把小簇也放进来合并，再按最小簇大小过滤。否则一个只出现
        # 一次的近义说法会在合并前被丢掉，主题永远收不全。
        themes = self._merge_similar(themes)
        themes = [t for t in themes if t.count >= self.min_cluster_size]
        themes.sort(
            key=lambda t: (t.count, t.avg_intensity, t.last_ts),
            reverse=True,
        )
        return themes[: self.max_themes]

    def _merge_similar(self, themes: list[MemoryTheme]) -> list[MemoryTheme]:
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
                    if similarity >= self.merge_threshold:
                        members = themes[i].members + themes[j].members
                        themes = [
                            t for k, t in enumerate(themes) if k not in (i, j)
                        ]
                        themes.append(self._theme(members))
                        merged = True
                        break
                if merged:
                    break
        return themes

    def _theme(self, members: list[VectorMemory]) -> MemoryTheme:
        emotion_counts = Counter(m.emotion for m in members)
        dominant_emotion = emotion_counts.most_common(1)[0][0]
        representatives = [
            m.summary or m.text
            for m in sorted(
                members,
                key=lambda m: (m.intensity, m.last_access, m.timestamp),
                reverse=True,
            )
        ]
        keywords = _extract_keywords(m.text for m in members)
        label = "、".join(keywords[:3]) if keywords else _clip(representatives[0], 18)
        return MemoryTheme(
            label=label,
            count=len(members),
            dominant_emotion=dominant_emotion,
            representatives=representatives[:3],
            first_ts=min(m.timestamp for m in members),
            last_ts=max(m.timestamp for m in members),
            keywords=keywords,
            avg_intensity=sum(m.intensity for m in members) / len(members),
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


def _extract_keywords(texts, top_k: int = 4) -> list[str]:
    texts = [t or "" for t in texts]
    selected: list[str] = []

    # 先认领域词。这个房间里的"电路板/工作台/充电器"比通用 n-gram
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
