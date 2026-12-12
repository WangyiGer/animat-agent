"""向量记忆的离线检索、状态偏置与持久化测试。"""

import json
import sqlite3
import time

import numpy as np

from animat.attention_modulator import BodyState
from animat.embeddings import HashEmbedder
from animat.vector_memory import VectorMemoryStore


def test_hash_embedding_is_deterministic_and_normalized():
    embedder = HashEmbedder(dim=128)
    a = embedder.embed("电量低，想去客厅找充电器")
    b = embedder.embed("电量低，想去客厅找充电器")
    assert np.allclose(a, b)
    assert np.isclose(np.linalg.norm(a), 1.0, atol=1e-5)


def test_vector_memory_prefers_lexically_related_episode():
    embedder = HashEmbedder(dim=128)
    store = VectorMemoryStore(embedding_dim=128, embedder=embedder)

    store.store("充电器在客厅角落里，插头是黑色的", "充电器位置", category="knowledge")
    store.store("今天天气很好，阳光照进房间", "天气很好", category="knowledge")
    store.store("上次没电时突然关机了，很可怕", "关机恐惧", emotion="FEAR")

    results = store.search(query_text="电量低了，去哪里找充电器", limit=2)

    assert results
    assert "充电器" in results[0]["text"]
    assert results[0]["_semantic_score"] > results[1]["_semantic_score"]


def test_body_state_bias_changes_recall_order():
    embedder = HashEmbedder(dim=64)
    store = VectorMemoryStore(embedding_dim=64, embedder=embedder, body_state_dim=5)

    # 同样的文字，只有存储时的身体状态不同：一个低电量、一个高电量。
    store.store(
        "我现在的感觉",
        "低电量记忆",
        body_state_vector=np.array([1, 0, 0, 0, 0], dtype=np.float32),
        dedupe_threshold=2.0,
    )
    store.store(
        "我现在的感觉",
        "高电量记忆",
        body_state_vector=np.array([0, 1, 0, 0, 0], dtype=np.float32),
        dedupe_threshold=2.0,
    )

    results = store.search(
        query_text="我现在的感觉",
        body_state_vector=np.array([1, 0, 0, 0, 0], dtype=np.float32),
        limit=2,
        state_bias_weight=0.6,
    )

    assert results[0]["summary"] == "低电量记忆"
    assert results[0]["_body_match"] > results[1]["_body_match"]


def test_vector_memory_persists_across_reopen(tmp_path):
    path = tmp_path / "vector_memory.sqlite3"
    embedder = HashEmbedder(dim=64)

    store = VectorMemoryStore(embedding_dim=64, embedder=embedder, path=path)
    assert store.count() == 0
    store.store("我喜欢听窗外的雨声", "雨声", emotion="CARE")
    store.store("书架旁边有一盆绿植", "绿植", category="knowledge")
    store.close()

    reopened = VectorMemoryStore(embedding_dim=64, embedder=embedder, path=path)
    assert reopened.count() == 2
    results = reopened.search(query_text="下雨的声音", limit=2)
    assert results
    assert "雨声" in results[0]["text"]
    reopened.close()


def test_body_state_to_vector_is_five_normalized_components():
    state = BodyState(
        viability=0.2,
        integrity=0.9,
        affiliation=0.3,
        competence=0.7,
        exploration=0.4,
    )
    vector = state.to_vector()
    assert vector.shape == (5,)
    assert np.allclose(
        vector,
        np.array([0.2, 0.9, 0.3, 0.7, 0.4], dtype=np.float32),
    )


def test_near_duplicate_episode_is_merged():
    embedder = HashEmbedder(dim=64)
    store = VectorMemoryStore(embedding_dim=64, embedder=embedder)
    now = time.time()

    first = store.store("我又在收电路板，小明还没回来", "收电路板", emotion="PANIC", timestamp=now)
    second = store.store("我又在收电路板，小明还没回来", "收电路板", emotion="PANIC", timestamp=now + 2)

    assert first is False
    assert second is True
    assert store.count() == 1
    assert store.memories[0].access_count == 2


def test_decay_forgets_only_long_idle_low_salience_memory():
    embedder = HashEmbedder(dim=64)
    store = VectorMemoryStore(embedding_dim=64, embedder=embedder)
    now = time.time()

    store.store("很久以前的一件小事", "旧事", intensity=0.1, timestamp=now - 200 * 86400)
    store.store("刚刚发生的事", "新事", intensity=0.8, timestamp=now)

    result = store.decay(now=now, max_idle_days=120, min_salience=0.03)

    assert result["forgot"] == 1
    assert store.count() == 1
    assert "新事" in store.memories[0].summary


def test_recall_context_formats_associative_memories():
    embedder = HashEmbedder(dim=64)
    store = VectorMemoryStore(embedding_dim=64, embedder=embedder)
    store.store("充电器在客厅角落里，插头是黑色的", "充电器位置", category="knowledge")
    store.store("今天天气很好，阳光照进房间", "天气很好", category="knowledge")

    context = store.recall_context(query_text="电量低了，充电器在哪", limit=2)

    assert context.startswith("- [")
    assert "充电器" in context


def test_old_sqlite_schema_is_migrated(tmp_path):
    path = tmp_path / "old_vector_memory.sqlite3"
    conn = sqlite3.connect(path)
    conn.execute(
        """
        CREATE TABLE memories (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            text TEXT NOT NULL,
            summary TEXT NOT NULL,
            emotion TEXT NOT NULL,
            category TEXT NOT NULL,
            intensity REAL NOT NULL,
            timestamp REAL NOT NULL,
            embedding TEXT NOT NULL,
            body_vector TEXT NOT NULL
        )
        """
    )
    conn.execute(
        "INSERT INTO memories "
        "(text, summary, emotion, category, intensity, timestamp, embedding, body_vector) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "旧版本记忆",
            "旧版本",
            "neutral",
            "general",
            0.4,
            1000.0,
            json.dumps([0.0] * 64),
            json.dumps([0.0] * 5),
        ),
    )
    conn.commit()
    conn.close()

    store = VectorMemoryStore(
        embedding_dim=64,
        embedder=HashEmbedder(64),
        path=path,
    )
    assert store.count() == 1
    assert store.memories[0].last_access == 1000.0
    assert store.memories[0].access_count == 1
    store.close()
