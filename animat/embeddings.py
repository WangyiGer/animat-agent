"""
轻量文本向量化 — 离线可用的本地 embedding

设计目标:
  1. 不依赖云端 embedding API，也不额外加载一个亿级参数的小模型；
  2. 在当前只有 15GB 内存的本机上，保持常驻开销接近 0；
  3. 先让记忆检索从"按时间倒序"变成"按语义相关 + 身体状态相关"。

实现:
  字符/词片段 -> 稳定哈希 -> 固定维度稀疏向量 -> L2 归一化。
  这不是 bge 级别的深度语义向量，但对"充电器/电量/客厅"这类
  同一场景里的词面重叠已经足够；后续可以把 `Embedder` 换成
  bge-small-zh 或云端 embedding，VectorMemoryStore 不用改。
"""

from __future__ import annotations

import hashlib
import re
from typing import Iterable

import numpy as np

_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
_WORD_RE = re.compile(r"[a-z0-9_]+")
_SPACE_RE = re.compile(r"\s+")


class Embedder:
    """向量化接口。任何实现只要提供 dim 和 embed(text) 就能替换本地哈希版。"""

    dim: int

    def embed(self, text: str) -> np.ndarray:
        raise NotImplementedError


class HashEmbedder(Embedder):
    """稳定的本地哈希 embedding。

    - 中文：单字 + 相邻双字，保留"充电""电池"这类组合信息；
    - 英文/数字：单词 + 相邻词；
    - 每个片段用 blake2b 固定映射到维度，避免 Python hash 的进程随机化；
    - 输出 L2 归一化，内积即余弦相似度。
    """

    def __init__(self, dim: int = 512):
        if dim <= 0:
            raise ValueError("dim must be positive")
        self.dim = dim

    def embed(self, text: str) -> np.ndarray:
        vec = np.zeros(self.dim, dtype=np.float32)
        for token, weight in self._tokens(text or ""):
            digest = hashlib.blake2b(token.encode("utf-8"), digest_size=8).digest()
            index = int.from_bytes(digest[:4], "little") % self.dim
            sign = 1.0 if digest[4] & 1 else -1.0
            vec[index] += sign * weight
        norm = float(np.linalg.norm(vec))
        if norm > 0:
            vec /= norm
        return vec

    def _tokens(self, text: str) -> Iterable[tuple[str, float]]:
        lowered = text.lower()
        words = _WORD_RE.findall(lowered)
        chars = _CJK_RE.findall(lowered)

        for word in words:
            yield word, 1.0
        for i in range(len(words) - 1):
            yield f"{words[i]}\u0001{words[i + 1]}", 1.5

        for char in chars:
            yield char, 1.0
        for i in range(len(chars) - 1):
            yield f"{chars[i]}{chars[i + 1]}", 1.5


def cosine(a: np.ndarray, b: np.ndarray) -> float:
    """两个已归一化向量的余弦相似度。"""
    if a is None or b is None or a.size == 0 or b.size == 0:
        return 0.0
    return float(np.dot(a, b))
