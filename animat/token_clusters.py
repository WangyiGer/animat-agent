"""Token 语义聚类扩展。

注意力调制器原先只使用每个回路手写的少量种子词。这个模块用离线的
HashEmbedder 把候选词投射到同一向量空间，再按“与回路内某个种子词足够
接近”的规则，为每个回路补充相邻词。

默认候选词按回路分组，避免一个词因为偶然的字符重合被塞进完全无关的
回路；HashEmbedder 只负责过滤明显不相关的候选，不做跨类自由分配。
这套实现仍然完全离线，不调用云端 embedding，也不依赖模型词表。输入是
词而不是 token id，真正的 token id 由 AttentionModulator 用当前 tokenizer
生成，因此云端 SenseNova tokenizer 和本地 llama tokenizer 可以共用。
"""
from __future__ import annotations

from typing import Mapping, Sequence

import numpy as np

from animat.embeddings import HashEmbedder


# 候选词按注意力回路分组。分组是安全边界，不是最终结果；组内候选还要
# 通过 HashEmbedder 的相似度门槛才会真正进入 token 聚类。
DEFAULT_SEMANTIC_VOCAB: dict[str, tuple[str, ...]] = {
    "danger": (
        "充电器", "插座", "电源", "电池", "没电", "低电", "电量不足", "关机",
        "死机", "故障", "警报", "警报器", "危险品", "很危险", "危险了",
        "救命", "求救", "逃跑", "躲藏", "保护", "受伤", "疼痛", "撞到",
        "摔倒", "坏掉", "没反应", "黑屏", "重启", "紧急", "害怕", "恐慌",
    ),
    "social": (
        "打招呼", "聊天", "陪我", "陪伴", "说话", "朋友", "主人", "小明",
        "有人吗", "孤单", "孤独", "想你", "回来", "互动", "分享", "一起",
        "抱抱", "安慰", "注视", "看见", "开心", "亲近",
    ),
    "explore": (
        "看看", "探索", "好奇", "发现", "新东西", "走走", "逛逛", "房间",
        "客厅", "书架", "工作台", "窗外", "外面", "试试", "学习", "有趣",
        "好玩", "找找", "移动", "过去", "过去看看", "附近", "角落",
    ),
    "comfort": (
        "舒服", "很舒服", "舒适", "温柔", "温柔地", "安心", "平静",
        "放松", "休息", "安静", "安静地", "抚摸", "轻轻", "软", "阳光",
        "雨声", "充电完成", "整理", "整齐", "干净", "安全",
    ),
    "hostility": (
        "不要", "停下", "滚开", "讨厌", "生气", "愤怒", "攻击", "防御",
        "退后", "闭嘴", "别碰", "拒绝", "反抗", "威胁", "敌意", "走开",
        "别过来", "别靠近", "不许", "不准", "警告", "受够了", "烦人",
        "出去", "离开", "别烦我", "不要碰", "别动", "停手", "放手",
        "松手", "不喜欢", "排斥", "对抗", "反击", "戒备", "提防",
        "发火", "恼火", "怒气", "火大", "抗议", "禁止", "滚出去",
    ),
}


class TokenClusterExpander:
    """按词素/字符相似度为每个注意力回路补充候选词。"""

    def __init__(
        self,
        embedder=None,
        vocabulary: Mapping[str, Sequence[str]] | Sequence[str] | None = None,
        min_score: float = 0.34,
        grouped_min_score: float = 0.12,
        margin: float = 0.06,
        max_per_cluster: int = 16,
    ):
        self.embedder = embedder or HashEmbedder(dim=1024)
        self.vocabulary = self._prepare_vocabulary(vocabulary)
        self.min_score = float(min_score)
        self.grouped_min_score = float(grouped_min_score)
        self.margin = float(margin)
        self.max_per_cluster = max(0, int(max_per_cluster))

    @staticmethod
    def _dedupe(words: Sequence[str]) -> tuple[str, ...]:
        return tuple(dict.fromkeys(
            str(word).strip() for word in words if str(word).strip()
        ))

    def _prepare_vocabulary(self, vocabulary):
        if vocabulary is None:
            return DEFAULT_SEMANTIC_VOCAB
        if isinstance(vocabulary, Mapping):
            return {
                str(name): self._dedupe(words)
                for name, words in vocabulary.items()
            }
        return self._dedupe(vocabulary)

    @staticmethod
    def _normalize(vector: np.ndarray) -> np.ndarray:
        norm = float(np.linalg.norm(vector))
        if norm <= 1e-8:
            return np.zeros_like(vector, dtype=np.float32)
        return (vector / norm).astype(np.float32)

    def _profiles(self, seeds: Mapping[str, Sequence[str]]) -> dict[str, np.ndarray]:
        profiles: dict[str, np.ndarray] = {}
        for name, words in seeds.items():
            vectors = [
                self._normalize(np.asarray(self.embedder.embed(str(word)), dtype=np.float32))
                for word in words
                if str(word).strip()
            ]
            if vectors:
                profiles[str(name)] = np.stack(vectors)
        return profiles

    def expand(self, seeds: Mapping[str, Sequence[str]]) -> dict[str, list[str]]:
        """返回“原始种子词 + 自动补充词”；输入顺序保留，词不重复。"""
        seed_map = {
            str(name): list(self._dedupe(words))
            for name, words in seeds.items()
        }
        profiles = self._profiles(seed_map)
        if not profiles:
            return seed_map

        all_seeds = {word for words in seed_map.values() for word in words}
        original_counts = {name: len(words) for name, words in seed_map.items()}
        grouped = isinstance(self.vocabulary, Mapping)
        pool: list[tuple[str, float, str]] = []

        for name, profile in profiles.items():
            candidates = (
                self.vocabulary.get(name, ())
                if grouped
                else self.vocabulary
            )
            threshold = self.grouped_min_score if grouped else self.min_score
            for word in candidates:
                word = str(word).strip()
                if not word or word in all_seeds:
                    continue
                vector = self._normalize(np.asarray(self.embedder.embed(word), dtype=np.float32))
                if not np.any(vector):
                    continue
                best_score = float(np.max(profile @ vector))
                if best_score < threshold:
                    continue
                # 非分组词池保留跨类竞争，防止同一个词被多个回路同时吸收。
                if not grouped:
                    other_scores = [
                        float(np.max(other @ vector))
                        for other_name, other in profiles.items()
                        if other_name != name
                    ]
                    second_score = max(other_scores) if other_scores else 0.0
                    if best_score - second_score < self.margin:
                        continue
                pool.append((name, best_score, word))

        added_words: set[str] = set()
        for name, _score, word in sorted(pool, key=lambda item: item[1], reverse=True):
            if word in added_words:
                continue
            if len(seed_map[name]) >= original_counts[name] + self.max_per_cluster:
                continue
            seed_map[name].append(word)
            added_words.add(word)

        return seed_map


def expand_cluster_seeds(
    seeds: Mapping[str, Sequence[str]],
    *,
    vocabulary: Mapping[str, Sequence[str]] | Sequence[str] | None = None,
    max_per_cluster: int = 16,
) -> dict[str, list[str]]:
    """便捷入口：用默认 HashEmbedder 扩展一组种子词。"""
    return TokenClusterExpander(
        vocabulary=vocabulary,
        max_per_cluster=max_per_cluster,
    ).expand(seeds)
