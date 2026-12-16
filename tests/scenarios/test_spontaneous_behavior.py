"""场景级回归：自发思维的触发、检索词和表达分类。"""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from animat.attention_modulator import BodyState
from animat.embeddings import HashEmbedder
from animat.stream_cortex import StreamCortex
from animat.thought import Thought, ThoughtJournal, UtteranceType, classify_utterance
from animat.vector_memory import VectorMemoryStore


def test_high_arousal_emotions_are_proactive_but_seeking_is_soliloquy():
    """S3/S4：只有危机/高唤醒情绪才主动对外说，平静渴望只是自言自语。"""
    assert classify_utterance("PANIC", 0.2) == UtteranceType.PROACTIVE
    assert classify_utterance("FEAR", 0.1) == UtteranceType.PROACTIVE
    assert classify_utterance("RAGE", 0.9) == UtteranceType.PROACTIVE
    assert classify_utterance("SEEKING", 1.0) == UtteranceType.SOLILOQUY
    assert classify_utterance("CARE", 0.8) == UtteranceType.SOLILOQUY
    assert classify_utterance("PLAY", 0.8) == UtteranceType.SOLILOQUY


def test_memory_query_combines_body_state_space_and_last_user_turn():
    cortex = object.__new__(StreamCortex)
    cortex._body_state = BodyState(
        viability=0.10,
        integrity=0.40,
        affiliation=0.20,
        competence=0.70,
        exploration=0.20,
    )
    cortex._space_text = "客厅 工作台 充电器在角落"
    cortex._conversation_history = [
        {"role": "assistant", "content": "我在。"},
        {"role": "user", "content": "你还记得上次没电吗"},
    ]

    query = cortex._memory_query()
    for token in ("电量很低", "需要充电", "孤独", "无聊", "身体不舒服", "客厅"):
        assert token in query
    assert "你还记得上次没电吗" in query


def test_memory_query_falls_back_when_body_and_scene_are_calm():
    cortex = object.__new__(StreamCortex)
    cortex._body_state = BodyState()
    cortex._space_text = ""
    cortex._conversation_history = []
    cortex.vector_memory = None
    assert cortex._memory_query() == "最近的经历 我在做什么"
    assert cortex._recall_for_dialogue("") == []


def test_low_battery_spontaneous_query_recalls_the_matching_experience():
    """S2：自发思维在低电+孤独时，检索词应召回低电找充电的真实经历。"""
    store = VectorMemoryStore(64, embedder=HashEmbedder(64))
    cortex = object.__new__(StreamCortex)
    cortex._body_state = BodyState(
        viability=0.08,
        integrity=0.90,
        affiliation=0.25,
        competence=0.70,
        exploration=0.20,
    )
    cortex._space_text = "客厅"
    cortex._conversation_history = []
    cortex.vector_memory = store
    try:
        store.store(
            "上次电量很低的时候，我爬到客厅角落找到了充电器",
            "低电去客厅找充电器",
            body_state_vector=cortex._body_state.to_vector(),
            emotion="FEAR",
            dedupe_threshold=2.0,
        )
        store.store(
            "下午在书架边整理书",
            "整理书架",
            body_state_vector=BodyState().to_vector(),
            emotion="CARE",
            dedupe_threshold=2.0,
        )
        results = store.search(
            query_text=cortex._memory_query(),
            body_state_vector=cortex._body_state.to_vector(),
            limit=2,
            state_bias_weight=0.30,
        )
        assert results
        assert "充电" in results[0]["text"]
    finally:
        store.close()


@pytest.mark.asyncio
async def test_consciousness_stream_keeps_producing_thoughts_without_external_input():
    """Phase 1 验收：没有外部语言输入时，意识流仍一轮接一轮地产生自发思维。"""
    cortex = object.__new__(StreamCortex)
    cortex._external_text_lock = asyncio.Lock()
    cortex._pending_external_text = None
    cortex._external_event = asyncio.Event()
    cortex._pending_external_at = 0.0
    cortex._spontaneous_pause_until = 0.0
    cortex._body_context = "各项指标正常，心情平静。"
    cortex._space_text = ""
    cortex.presence = SimpleNamespace(prompt_text=lambda: "")
    cortex._last_alive_at = 0.0
    cortex._drive_level = 0.1
    cortex._current_emotion = "SEEKING"
    cortex.journal = ThoughtJournal()
    cortex._thought_count = 0
    cortex._said_this_round = False

    prompts: list[str] = []

    async def fake_spontaneous(system_prompt: str) -> Thought:
        prompts.append(system_prompt)
        return Thought(text=f"第 {len(prompts)} 个念头", trigger="spontaneous")

    cortex._think_spontaneous = fake_spontaneous
    cortex._broadcast_thought = AsyncMock()

    intervals = [await cortex._think_cycle() for _ in range(3)]

    assert len(prompts) == 3, "无外部输入时每轮都该走自发思维"
    assert cortex._pending_external_text is None
    assert cortex._thought_count == 3
    assert [t.text for t in cortex.journal.recent(3)] == [
        "第 1 个念头", "第 2 个念头", "第 3 个念头",
    ]
    assert all(0 < wait < 120 for wait in intervals)
