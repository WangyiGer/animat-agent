"""
向量记忆存储 — VectorMemoryStore

替换 v0.1 的 Redis sorted set 情景记忆。
核心思想:
  记忆检索基于 embedding 语义相似度，而非字符串标签 + score 加权。
  身体状态不是记忆存储时的分类标签，而是作为检索时的"状态上下文"——
  相似身体状态下形成的记忆，在相似状态下更容易被检索到。

技术选型（本机版）:
  - numpy 矩阵乘法做余弦检索，1000 条以内足够快；
  - SQLite 做持久化，重启后记忆不丢；
  - 不依赖 faiss / chromadb，不额外占几百 MB 内存；
  - embedding 由 animat.embeddings.HashEmbedder 提供，本地零依赖。
"""

from __future__ import annotations

import json
import logging
import sqlite3
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

import numpy as np

from animat.embeddings import Embedder

logger = logging.getLogger("animat.vector_memory")


@dataclass
class VectorMemory:
    """一条向量记忆"""
    text: str
    summary: str
    embedding: np.ndarray
    body_state_vector: np.ndarray
    emotion: str = "neutral"
    category: str = "general"
    intensity: float = 0.5
    timestamp: float = field(default_factory=time.time)
    id: int = 0
    last_access: float = field(default_factory=time.time)
    access_count: int = 1

    def to_dict(self) -> dict:
        return {
            "summary": self.summary,
            "text": self.text,
            "emotion": self.emotion,
            "category": self.category,
            "intensity": self.intensity,
            "timestamp": self.timestamp,
            "last_access": self.last_access,
            "access_count": self.access_count,
        }


class VectorMemoryStore:
    """向量记忆存储，支持 SQLite 持久化。"""

    def __init__(
        self,
        embedding_dim: int = 512,
        body_state_dim: int = 5,
        max_entries: int = 1000,
        path: Optional[str | Path] = None,
        embedder: Optional[Embedder] = None,
    ):
        self.embedder = embedder
        self.embedding_dim = int(getattr(embedder, "dim", embedding_dim))
        self.body_state_dim = body_state_dim
        self.max_entries = max_entries
        self.path = str(path) if path is not None else None

        self.memories: list[VectorMemory] = []
        self._embeddings = np.zeros((0, self.embedding_dim), dtype=np.float32)
        self._body_vectors = np.zeros((0, self.body_state_dim), dtype=np.float32)
        self._conn: Optional[sqlite3.Connection] = None

        if self.path:
            self._open(self.path)

    # ─────────────── 持久化 ───────────────
    def _open(self, path: str):
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(path)
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS memories (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                text TEXT NOT NULL,
                summary TEXT NOT NULL,
                emotion TEXT NOT NULL,
                category TEXT NOT NULL,
                intensity REAL NOT NULL,
                timestamp REAL NOT NULL,
                embedding TEXT NOT NULL,
                body_vector TEXT NOT NULL,
                last_access REAL NOT NULL DEFAULT 0,
                access_count INTEGER NOT NULL DEFAULT 1
            )
            """
        )
        self._migrate_schema()
        self._conn.commit()
        rows = self._conn.execute(
            "SELECT id, text, summary, emotion, category, intensity, timestamp, "
            "embedding, body_vector, last_access, access_count "
            "FROM memories ORDER BY timestamp ASC, id ASC"
        ).fetchall()
        for row in rows:
            try:
                embedding = np.asarray(json.loads(row[7]), dtype=np.float32)
                body_vector = np.asarray(json.loads(row[8]), dtype=np.float32)
            except (TypeError, ValueError):
                logger.warning("跳过损坏的记忆行")
                continue
            if embedding.shape[0] != self.embedding_dim:
                logger.warning(
                    "跳过维度不匹配的记忆: got %s expected %s",
                    embedding.shape[0],
                    self.embedding_dim,
                )
                continue
            if body_vector.shape[0] != self.body_state_dim:
                body_vector = np.zeros(self.body_state_dim, dtype=np.float32)
            timestamp = float(row[6])
            last_access = float(row[9]) or timestamp
            self._append(VectorMemory(
                id=int(row[0]),
                text=row[1],
                summary=row[2],
                embedding=_normalize(embedding),
                body_state_vector=_normalize(body_vector),
                emotion=row[3],
                category=row[4],
                intensity=float(row[5]),
                timestamp=timestamp,
                last_access=last_access,
                access_count=max(1, int(row[10] or 1)),
            ))
        if len(self.memories) > self.max_entries:
            self._prune()
        logger.info("Vector memory loaded: %d entries from %s", len(self.memories), path)

    def _migrate_schema(self):
        """给早期版本的表补列，避免升级后旧记忆直接丢失。"""
        if self._conn is None:
            return
        columns = {
            row[1] for row in self._conn.execute("PRAGMA table_info(memories)").fetchall()
        }
        if "last_access" not in columns:
            self._conn.execute(
                "ALTER TABLE memories ADD COLUMN last_access REAL NOT NULL DEFAULT 0"
            )
            self._conn.execute("UPDATE memories SET last_access = timestamp WHERE last_access = 0")
        if "access_count" not in columns:
            self._conn.execute(
                "ALTER TABLE memories ADD COLUMN access_count INTEGER NOT NULL DEFAULT 1"
            )

    def close(self):
        if self._conn is not None:
            self._conn.commit()
            self._conn.close()
            self._conn = None

    # ─────────────── 写入 ───────────────
    def store(
        self,
        text: str,
        summary: str,
        embedding: Optional[np.ndarray] = None,
        body_state_vector: Optional[np.ndarray] = None,
        emotion: str = "neutral",
        category: str = "general",
        intensity: float = 0.5,
        timestamp: Optional[float] = None,
        dedupe_threshold: float = 0.90,
        dedupe_window_sec: float = 600.0,
    ) -> bool:
        """存储一条记忆。

        返回 True 表示合并进了已有记忆，False 表示新建了一条。
        同一情绪、同一类别、10 分钟内高度相似的重复经历会被合并，
        避免一句"又在收电路板"被记成十条独立记忆。
        """
        if embedding is None:
            if self.embedder is None:
                raise ValueError("embedding is required when no embedder is configured")
            embedding = self.embedder.embed(text)
        embedding = _normalize(np.asarray(embedding, dtype=np.float32))
        if embedding.shape[0] != self.embedding_dim:
            raise ValueError(
                f"embedding dim {embedding.shape[0]} != store dim {self.embedding_dim}"
            )

        if body_state_vector is None:
            body_state_vector = np.zeros(self.body_state_dim, dtype=np.float32)
        body_state_vector = _normalize(np.asarray(body_state_vector, dtype=np.float32))
        if body_state_vector.shape[0] != self.body_state_dim:
            raise ValueError(
                f"body vector dim {body_state_vector.shape[0]} != {self.body_state_dim}"
            )

        now = time.time() if timestamp is None else float(timestamp)
        merge_index = self._find_duplicate(
            embedding, emotion, category, now, dedupe_threshold, dedupe_window_sec
        )
        if merge_index is not None:
            self._merge(
                merge_index,
                text=text,
                summary=summary,
                embedding=embedding,
                body_state_vector=body_state_vector,
                emotion=emotion,
                category=category,
                intensity=intensity,
                timestamp=now,
            )
            return True

        mem = VectorMemory(
            text=text,
            summary=summary,
            embedding=embedding,
            body_state_vector=body_state_vector,
            emotion=emotion,
            category=category,
            intensity=float(intensity),
            timestamp=now,
            last_access=now,
            access_count=1,
        )
        self._append(mem)
        if self._conn is not None:
            cursor = self._conn.execute(
                "INSERT INTO memories "
                "(text, summary, emotion, category, intensity, timestamp, embedding, "
                "body_vector, last_access, access_count) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    mem.text,
                    mem.summary,
                    mem.emotion,
                    mem.category,
                    mem.intensity,
                    mem.timestamp,
                    json.dumps([float(x) for x in mem.embedding]),
                    json.dumps([float(x) for x in mem.body_state_vector]),
                    mem.last_access,
                    mem.access_count,
                ),
            )
            mem.id = int(cursor.lastrowid)
            self._conn.commit()

        if len(self.memories) > self.max_entries:
            self._prune()

        logger.debug(
            "Memory stored: [%s] %s (total=%d)",
            emotion,
            summary[:40],
            len(self.memories),
        )
        return False

    def _find_duplicate(
        self,
        embedding: np.ndarray,
        emotion: str,
        category: str,
        now: float,
        threshold: float,
        window_sec: float,
    ) -> Optional[int]:
        if not self.memories:
            return None
        candidates = [
            i for i, m in enumerate(self.memories)
            if m.emotion == emotion
            and m.category == category
            and abs(now - m.timestamp) <= window_sec
        ]
        if not candidates:
            return None
        scores = self._embeddings[candidates] @ embedding
        best_pos = int(np.argmax(scores))
        best_score = float(scores[best_pos])
        if best_score >= threshold:
            return candidates[best_pos]
        return None

    def _merge(
        self,
        index: int,
        *,
        text: str,
        summary: str,
        embedding: np.ndarray,
        body_state_vector: np.ndarray,
        emotion: str,
        category: str,
        intensity: float,
        timestamp: float,
    ):
        mem = self.memories[index]
        mem.text = text
        mem.summary = summary
        mem.embedding = embedding
        mem.body_state_vector = body_state_vector
        mem.emotion = emotion
        mem.category = category
        mem.intensity = max(mem.intensity, float(intensity))
        mem.timestamp = timestamp
        mem.last_access = timestamp
        mem.access_count += 1
        self._embeddings[index] = embedding
        self._body_vectors[index] = body_state_vector
        if self._conn is not None and mem.id:
            self._conn.execute(
                "UPDATE memories SET text=?, summary=?, emotion=?, category=?, "
                "intensity=?, timestamp=?, embedding=?, body_vector=?, "
                "last_access=?, access_count=? WHERE id=?",
                (
                    mem.text,
                    mem.summary,
                    mem.emotion,
                    mem.category,
                    mem.intensity,
                    mem.timestamp,
                    json.dumps([float(x) for x in mem.embedding]),
                    json.dumps([float(x) for x in mem.body_state_vector]),
                    mem.last_access,
                    mem.access_count,
                    mem.id,
                ),
            )
            self._conn.commit()
        logger.debug("Memory merged: [%s] %s (access=%d)", emotion, summary[:40], mem.access_count)

    def _append(self, mem: VectorMemory):
        self.memories.append(mem)
        self._embeddings = (
            mem.embedding.reshape(1, -1)
            if self._embeddings.size == 0
            else np.vstack([self._embeddings, mem.embedding.reshape(1, -1)])
        )
        self._body_vectors = (
            mem.body_state_vector.reshape(1, -1)
            if self._body_vectors.size == 0
            else np.vstack([self._body_vectors, mem.body_state_vector.reshape(1, -1)])
        )

    # ─────────────── 检索 ───────────────
    def search(
        self,
        query_embedding: Optional[np.ndarray] = None,
        body_state_vector: Optional[np.ndarray] = None,
        limit: int = 5,
        state_bias_weight: float = 0.3,
        query_text: Optional[str] = None,
        emotion_filter: Optional[str] = None,
        category_filter: Optional[str] = None,
        recency_weight: float = 0.15,
        half_life_days: float = 14.0,
        diversity_threshold: Optional[float] = None,
        touch: bool = True,
    ) -> list[dict]:
        """检索相关记忆。

        综合评分 = (1 - state_bias_weight) * 语义相似度
                 + state_bias_weight * 身体状态相似度
                 + 情感强度 * 0.1
                 + recency_weight * 时间新鲜度

        时间新鲜度按半衰期衰减：两周前的高相似记忆仍然能被检索到，
        但同等相关的新记忆会排在前面。

        diversity_threshold 非空时做近似去重：与已选记忆向量余弦相似度达到
        阈值的条目跳过，避免一次召回 5 条几乎一样的旧话。
        touch=False 时只读取不调用 _touch（不刷 access_count / last_access），
        防止每十几秒一次的后台检索把少数旧记忆越刷越“新鲜”、永不遗忘。
        """
        if not self.memories:
            return []
        if query_embedding is None:
            if query_text is None or self.embedder is None:
                raise ValueError("query_embedding or (query_text + embedder) is required")
            query_embedding = self.embedder.embed(query_text)
        query_embedding = _normalize(np.asarray(query_embedding, dtype=np.float32))
        if query_embedding.shape[0] != self.embedding_dim:
            raise ValueError(
                f"query dim {query_embedding.shape[0]} != store dim {self.embedding_dim}"
            )

        semantic_scores = self._embeddings @ query_embedding

        if body_state_vector is not None and self._body_vectors.size:
            body_query = _normalize(np.asarray(body_state_vector, dtype=np.float32))
            if body_query.shape[0] == self.body_state_dim:
                body_scores = self._body_vectors @ body_query
            else:
                body_scores = np.zeros(len(self.memories), dtype=np.float32)
        else:
            body_scores = np.zeros(len(self.memories), dtype=np.float32)

        intensity_scores = np.asarray(
            [m.intensity * 0.1 for m in self.memories], dtype=np.float32
        )
        now = time.time()
        half_life_sec = max(1.0, float(half_life_days) * 86400.0)
        recency_scores = np.asarray(
            [
                0.5 ** (max(0.0, now - m.timestamp) / half_life_sec)
                for m in self.memories
            ],
            dtype=np.float32,
        )
        combined = (
            (1.0 - float(state_bias_weight)) * semantic_scores
            + float(state_bias_weight) * body_scores
            + intensity_scores
            + float(recency_weight) * recency_scores
        )

        results = []
        selected: list[int] = []
        for idx in np.argsort(-combined):
            idx = int(idx)
            mem = self.memories[idx]
            if emotion_filter and mem.emotion != emotion_filter:
                continue
            if category_filter and mem.category != category_filter:
                continue
            if diversity_threshold is not None and selected:
                is_redundant = False
                for prev_idx in selected:
                    sim = float(np.dot(self._embeddings[idx], self._embeddings[prev_idx]))
                    if sim >= diversity_threshold:
                        is_redundant = True
                        break
                if is_redundant:
                    continue
            results.append({
                **mem.to_dict(),
                "_score": round(float(combined[idx]), 4),
                "_semantic_score": round(float(semantic_scores[idx]), 4),
                "_body_match": round(float(body_scores[idx]), 4),
                "_recency": round(float(recency_scores[idx]), 4),
            })
            selected.append(idx)
            if len(results) >= limit:
                break
        if selected and touch:
            self._touch(selected, now)
        return results

    def _touch(self, indices: list[int], now: float):
        """记录被召回的记忆：最近访问时间 + 次数。

        访问次数不是装饰性的统计，它会在 decay() 里形成"常用记忆更不容易
        被遗忘"的轻微加成。
        """
        touched = []
        for idx in indices:
            if idx < 0 or idx >= len(self.memories):
                continue
            mem = self.memories[idx]
            mem.last_access = now
            mem.access_count += 1
            touched.append((now, mem.access_count, mem.id))
        if self._conn is not None and touched:
            self._conn.executemany(
                "UPDATE memories SET last_access=?, access_count=? WHERE id=?",
                touched,
            )
            self._conn.commit()

    def recall_context(
        self,
        query_text: Optional[str] = None,
        body_state_vector: Optional[np.ndarray] = None,
        limit: int = 5,
        **kwargs,
    ) -> str:
        """把召回结果整理成可直接放进 Prompt 的联想链摘要。"""
        results = self.search(
            query_text=query_text,
            body_state_vector=body_state_vector,
            limit=limit,
            **kwargs,
        )
        if not results:
            return ""
        return "\n".join(
            f"- [{r.get('emotion', '?')}] {r.get('summary', '')}"
            for r in results
        )

    # ─────────────── 维护 ───────────────
    def decay(
        self,
        now: Optional[float] = None,
        half_life_days: float = 14.0,
        max_idle_days: float = 120.0,
        min_salience: float = 0.03,
        dry_run: bool = False,
    ) -> dict:
        """遗忘衰减：长期没被访问、且重要性已经很低的记忆会被移除。

        高情感强度的记忆衰减更慢；被检索过的记忆有访问加成。默认 120 天
        没有访问才可能被遗忘，不会把昨天的事删掉。
        """
        now = time.time() if now is None else float(now)
        half_life_sec = max(1.0, float(half_life_days) * 86400.0)
        checked = len(self.memories)
        stale_indices: list[int] = []
        for i, mem in enumerate(self.memories):
            idle_days = max(0.0, now - max(mem.timestamp, mem.last_access)) / 86400.0
            if idle_days < max_idle_days:
                continue
            recency = 0.5 ** (max(0.0, now - mem.timestamp) / half_life_sec)
            access_boost = min(0.20, 0.02 * mem.access_count)
            salience = mem.intensity * recency + access_boost
            if salience < min_salience:
                stale_indices.append(i)
        if stale_indices and not dry_run:
            self._remove_indices(stale_indices)
        return {
            "checked": checked,
            "forgot": len(stale_indices),
            "kept": len(self.memories),
        }

    def _remove_indices(self, indices: list[int]):
        if not indices:
            return
        drop_ids = [
            self.memories[i].id
            for i in indices
            if 0 <= i < len(self.memories) and self.memories[i].id
        ]
        drop_set = set(indices)
        keep = [
            mem for i, mem in enumerate(self.memories)
            if i not in drop_set
        ]
        self.memories = keep
        if keep:
            self._embeddings = np.vstack([m.embedding.reshape(1, -1) for m in keep])
            self._body_vectors = np.vstack([
                m.body_state_vector.reshape(1, -1) for m in keep
            ])
        else:
            self._embeddings = np.zeros((0, self.embedding_dim), dtype=np.float32)
            self._body_vectors = np.zeros((0, self.body_state_dim), dtype=np.float32)
        if self._conn is not None and drop_ids:
            placeholders = ",".join("?" for _ in drop_ids)
            self._conn.execute(
                f"DELETE FROM memories WHERE id IN ({placeholders})", drop_ids
            )
            self._conn.commit()

    def _prune(self):
        excess = len(self.memories) - self.max_entries
        if excess <= 0:
            return
        self.memories = self.memories[excess:]
        self._embeddings = self._embeddings[excess:]
        self._body_vectors = self._body_vectors[excess:]
        if self._conn is not None:
            self._conn.execute(
                "DELETE FROM memories WHERE id IN "
                "(SELECT id FROM memories ORDER BY timestamp ASC, id ASC LIMIT ?)",
                (excess,),
            )
            self._conn.commit()

    def recent(self, n: int = 5) -> list[dict]:
        return [m.to_dict() for m in reversed(self.memories[-n:])]

    def reinforce_memories(self, memories: list["VectorMemory"], now: Optional[float] = None) -> int:
        """Rehearse specific memory objects, including non-persistent stores.

        In-memory stores do not have SQLite ids, so identity is the only
        reliable way to say "these exact entries were replayed".
        """
        wanted = {id(memory) for memory in memories}
        if not wanted:
            return 0
        indices = [
            index for index, memory in enumerate(self.memories)
            if id(memory) in wanted
        ]
        self._touch(indices, time.time() if now is None else float(now))
        return len(indices)

    def reinforce(self, memory_ids: list[int], now: Optional[float] = None) -> int:
        """Rehearse memories by SQLite id (for callers that only keep ids)."""
        wanted = {int(memory_id) for memory_id in memory_ids if memory_id}
        if not wanted:
            return 0
        indices = [
            index for index, memory in enumerate(self.memories)
            if memory.id in wanted
        ]
        self._touch(indices, time.time() if now is None else float(now))
        return len(indices)

    def count(self) -> int:
        return len(self.memories)

    def stats(self) -> dict:
        if not self.memories:
            return {"total": 0}
        emotions: dict[str, int] = {}
        for m in self.memories:
            emotions[m.emotion] = emotions.get(m.emotion, 0) + 1
        return {
            "total": len(self.memories),
            "emotions": emotions,
            "avg_intensity": sum(m.intensity for m in self.memories) / len(self.memories),
            "oldest_ts": self.memories[0].timestamp,
            "newest_ts": self.memories[-1].timestamp,
            "path": self.path,
        }


def _normalize(v: np.ndarray) -> np.ndarray:
    norm = float(np.linalg.norm(v))
    if norm > 0:
        return v / norm
    return v


def normalize_vector(v: np.ndarray) -> np.ndarray:
    """L2 归一化（保留旧接口）。"""
    return _normalize(np.asarray(v, dtype=np.float32))
