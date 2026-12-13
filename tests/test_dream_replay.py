"""Dream replay gating, selection, reinforcement, and journal tests."""

import json
import random
import time

from animat.dream_replay import DreamReplayEngine, read_dream_journal
from animat.embeddings import HashEmbedder
from animat.vector_memory import VectorMemoryStore


def _store() -> VectorMemoryStore:
    return VectorMemoryStore(embedding_dim=64, embedder=HashEmbedder(dim=64))


def _seed(store: VectorMemoryStore, now: float) -> None:
    store.store(
        "工作台上的电路板还亮着一排小灯",
        "工作台上的灯",
        category="workbench",
        emotion="SEEKING",
        intensity=0.95,
        timestamp=now - 3 * 86400,
        dedupe_threshold=2.0,
    )
    store.store(
        "窗外下了很久的雨，屋里很安静",
        "窗外下雨",
        category="weather",
        emotion="CARE",
        intensity=0.88,
        timestamp=now - 5 * 86400,
        dedupe_threshold=2.0,
    )
    store.store(
        "书架第二层有一本没读完的书",
        "没读完的书",
        category="bookshelf",
        emotion="PLAY",
        intensity=0.18,
        timestamp=now - 9 * 86400,
        dedupe_threshold=2.0,
    )
    store.store(
        "充电器被放在了客厅角落",
        "充电器的位置",
        category="power",
        emotion="FEAR",
        intensity=0.06,
        timestamp=now - 20 * 86400,
        dedupe_threshold=2.0,
    )


def test_force_replay_prefers_salient_memories_and_reinforces_them():
    now = 1_000_000.0
    store = _store()
    _seed(store, now)
    for memory in store.memories:
        memory.last_access = now - 14 * 86400
        memory.access_count = 1

    engine = DreamReplayEngine(
        idle_sec=60,
        cooldown_sec=600,
        max_memories=2,
        min_memories=2,
        rng=random.Random(7),
    )
    dream = engine.maybe_replay(store, idle_sec=3600, now=now, force=True)

    assert dream is not None
    assert {memory.category for memory in dream.memories} == {"workbench", "weather"}
    assert "不是刚刚发生" in dream.to_context()

    selected_ids = {id(memory) for memory in store.memories if memory.category in {"workbench", "weather"}}
    for memory in store.memories:
        if id(memory) in selected_ids:
            assert memory.access_count == 2
            assert memory.last_access == now
        else:
            assert memory.access_count == 1
            assert memory.last_access == now - 14 * 86400


def test_idle_and_cooldown_gates_block_immediate_replay():
    now = 2_000_000.0
    store = _store()
    _seed(store, now)
    engine = DreamReplayEngine(
        idle_sec=120,
        cooldown_sec=600,
        max_memories=3,
        min_memories=2,
        rng=random.Random(3),
    )

    assert engine.maybe_replay(store, idle_sec=30, now=now) is None
    first = engine.maybe_replay(store, idle_sec=121, now=now)
    assert first is not None
    assert engine.maybe_replay(store, idle_sec=130, now=now + 1) is None
    forced = engine.maybe_replay(store, idle_sec=130, now=now + 1, force=True)
    assert forced is not None


def test_dream_journal_records_newest_first(tmp_path):
    now = 3_000_000.0
    store = _store()
    _seed(store, now)
    journal = tmp_path / "dream_journal.jsonl"
    engine = DreamReplayEngine(
        idle_sec=10,
        cooldown_sec=20,
        max_memories=3,
        journal_path=journal,
        rng=random.Random(11),
    )

    first = engine.maybe_replay(store, idle_sec=100, now=now, force=True)
    second = engine.maybe_replay(store, idle_sec=120, now=now + 2, force=True)
    assert first is not None and second is not None

    records = read_dream_journal(journal, limit=1)
    assert len(records) == 1
    assert records[0]["created_at"] == now + 2
    assert records[0]["count"] == len(second.memories)

    raw_lines = journal.read_text(encoding="utf-8").splitlines()
    assert len(raw_lines) == 2
    assert json.loads(raw_lines[0])["created_at"] == now
