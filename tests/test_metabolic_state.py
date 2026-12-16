"""Phase 2c：代谢状态 → LLM 采样参数（temperature / top_p / 节拍）。

验证三件事：
1. 映射方向正确：安全+好奇 → 高温宽候选面；恐惧/虚弱 → 低温窄候选面；
   无聊越久 → 复读惩罚越高；唤醒度越高 → 节拍越快。
2. 参数始终落在安全区间内，且同一身体状态得到同一组结果。
3. 管线接通：StreamCortex 把代谢参数传进 stream_think，两个 LLM 后端
   把 temperature / top_p / repeat_penalty 转发到真正的推理调用。
"""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from animat.attention_modulator import AttentionModulator, BodyState
from animat.cloud_llm import CloudLLM, CloudLLMConfig
from animat.llm_backend import LLMConfig, LocalLLM
from animat.metabolic_state import MetabolicState
from animat.stream_cortex import StreamCortex
from animat.thought import Thought, ThoughtJournal


def test_safe_and_curious_runs_hotter_than_fearful():
    calm = MetabolicState().update(
        BodyState(viability=1.0, integrity=1.0, affiliation=0.8,
                  competence=0.8, exploration=0.9)
    )
    afraid = MetabolicState().update(
        BodyState(viability=0.08, integrity=0.5, affiliation=0.5,
                  competence=0.5, exploration=0.1)
    )

    assert calm.temperature > afraid.temperature
    assert calm.top_p > afraid.top_p
    assert afraid.temperature < 0.7, "恐惧时思维应该收窄到更保守的温度"


def test_boredom_raises_repetition_penalty():
    bored = MetabolicState().update(BodyState(exploration=0.0))
    curious = MetabolicState().update(BodyState(exploration=1.0))

    assert bored.repetition_penalty > curious.repetition_penalty
    assert curious.repetition_penalty == pytest.approx(1.0, abs=0.001)
    assert bored.repetition_penalty == pytest.approx(1.2, abs=0.001)


def test_high_arousal_makes_thinking_faster():
    relaxed = MetabolicState().update(
        BodyState(viability=1.0, integrity=1.0, affiliation=0.9,
                  competence=0.9, exploration=0.5)
    )
    alarmed = MetabolicState().update(
        BodyState(viability=0.08, integrity=0.3, affiliation=0.5,
                  competence=0.5, exploration=0.5)
    )

    assert alarmed.pace < relaxed.pace
    assert alarmed.pace < 1.0


def test_params_stay_in_safe_bounds_and_are_deterministic():
    m = MetabolicState()
    for state in (
        BodyState(0.0, 0.0, 0.0, 0.0, 0.0),
        BodyState(1.0, 1.0, 1.0, 1.0, 1.0),
        BodyState(viability=0.0, exploration=1.0),
        BodyState(viability=1.0, exploration=0.0),
    ):
        m.update(state)
        assert m.TEMPERATURE_MIN <= m.temperature <= m.TEMPERATURE_MAX
        assert m.TOP_P_MIN <= m.top_p <= m.TOP_P_MAX
        assert (
            m.REPETITION_PENALTY_MIN
            <= m.repetition_penalty
            <= m.REPETITION_PENALTY_MAX
        )
        assert m.PACE_MIN <= m.pace <= m.PACE_MAX
        first = m.to_dict()
        second = m.update(state).to_dict()
        assert first == second


def test_local_stream_think_forwards_metabolic_sampling_params():
    llm = LocalLLM(LLMConfig())
    captured = {}

    def fake_stream_complete(**kwargs):
        captured.update(kwargs)
        return iter(())

    llm.stream_complete = fake_stream_complete
    list(llm.stream_think(
        system_prompt="sys",
        context_memories=[],
        sensor_context="电量 20%",
        temperature=0.66,
        top_p=0.81,
        repetition_penalty=1.12,
    ))

    assert captured["temperature"] == 0.66
    assert captured["top_p"] == 0.81
    assert captured["repetition_penalty"] == 1.12


def test_local_stream_think_without_metabolic_keeps_old_default():
    llm = LocalLLM(LLMConfig(temperature=0.7))
    captured = {}

    def fake_stream_complete(**kwargs):
        captured.update(kwargs)
        return iter(())

    llm.stream_complete = fake_stream_complete
    list(llm.stream_think(
        system_prompt="sys", context_memories=[], sensor_context="",
    ))

    assert captured["temperature"] == pytest.approx(0.84)  # 0.7 * 1.2
    assert captured["top_p"] is None


def test_local_stream_complete_sends_repeat_penalty_to_llama():
    llm = LocalLLM(LLMConfig())
    captured = {}

    def fake_create(**kwargs):
        captured.update(kwargs)
        return iter([])

    llm._loaded = True
    llm._create_chat_completion = fake_create
    list(llm.stream_complete(
        messages=[{"role": "user", "content": "hi"}],
        max_tokens=16,
        temperature=0.6,
        top_p=0.8,
        repetition_penalty=1.15,
    ))

    assert captured["temperature"] == 0.6
    assert captured["top_p"] == 0.8
    assert captured["repeat_penalty"] == 1.15


def test_cloud_stream_think_forwards_temperature_and_top_p():
    llm = CloudLLM(CloudLLMConfig(api_key="test", thinking="disabled"))
    captured = {}

    def fake_stream_complete(**kwargs):
        captured.update(kwargs)
        return iter(())

    llm.stream_complete = fake_stream_complete
    list(llm.stream_think(
        system_prompt="sys",
        context_memories=[],
        sensor_context="电量 20%",
        temperature=0.58,
        top_p=0.76,
        repetition_penalty=1.12,
    ))

    assert captured["temperature"] == 0.58
    assert captured["top_p"] == 0.76
    # 云端 OpenAI 兼容接口没有 repeat_penalty，参数被接受但不发送
    assert "repeat_penalty" not in captured


@pytest.mark.asyncio
async def test_spontaneous_think_passes_metabolic_params_into_llm_call():
    cortex = object.__new__(StreamCortex)
    cortex.metabolic = MetabolicState()
    cortex._body_state = BodyState(
        viability=0.08, integrity=0.4, affiliation=0.4,
        competence=0.5, exploration=0.1,
    )
    cortex.vector_memory = None
    cortex.memory = SimpleNamespace(recall_episodes=AsyncMock(return_value=[]))
    cortex.sensor_window = None
    cortex._body_context = "电量很低"
    cortex._space_text = "客厅"
    cortex._pending_dream_context = ""
    cortex._pending_dream_until = 0.0
    cortex.memory_themes = []
    cortex.peer_link = None
    cortex.modulator = AttentionModulator()
    cortex.modulator.set_tokenizer(lambda text, add_bos=False: list(text)[:4])
    cortex._conversation_history = []
    cortex._pending_external_text = None
    cortex._external_event = asyncio.Event()
    cortex._recall_self_info = AsyncMock(return_value="")
    cortex._tool_results = []
    cortex._tool_result_times = []
    cortex._current_emotion = "FEAR"

    captured = {}

    async def fake_preemptible(fn, kwargs, should_stop=None):
        captured.update(kwargs)
        return ("我得赶紧找充电的地方", [])

    cortex._run_llm_preemptible = fake_preemptible

    thought = await cortex._think_spontaneous("system prompt")

    assert isinstance(thought, Thought)
    expected = cortex.metabolic.to_dict()
    assert captured["temperature"] == expected["temperature"]
    assert captured["top_p"] == expected["top_p"]
    assert captured["repetition_penalty"] == expected["repetition_penalty"]
    # 低电+探索低，温度应当明显低于安全状态
    assert captured["temperature"] < MetabolicState().temperature


@pytest.mark.asyncio
async def test_think_cycle_scales_wait_by_metabolic_pace():
    def make_cortex(pace: float) -> StreamCortex:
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
        cortex.metabolic = MetabolicState(pace=pace)
        cortex.THINK_INTERVAL_IDLE = 10.0

        async def fake_spontaneous(system_prompt: str) -> Thought:
            return Thought(text="发呆", trigger="spontaneous")

        cortex._think_spontaneous = fake_spontaneous
        cortex._broadcast_thought = AsyncMock()
        return cortex

    fast = make_cortex(pace=0.8)
    slow = make_cortex(pace=1.3)
    fast_waits = [await fast._think_cycle() for _ in range(20)]
    slow_waits = [await slow._think_cycle() for _ in range(20)]
    # 抖动 0.8~1.2：fast ∈ [6.4, 9.6]，slow ∈ [10.4, 15.6]
    assert all(6.4 <= w <= 9.6 for w in fast_waits)
    assert all(10.4 <= w <= 15.6 for w in slow_waits)


@pytest.mark.asyncio
async def test_emotion_update_builds_factual_body_readout():
    """移除情绪化 Prompt 通道后，身体读数仍随仲裁事件更新为中性事实。"""
    from animat.config import Topic

    cortex = object.__new__(StreamCortex)
    cortex._current_emotion = "SEEKING"
    cortex._drive_level = 0.0
    cortex._body_state = BodyState()
    cortex._body_context = "各项指标正常，心情平静。"
    cortex.memory = SimpleNamespace(load_state=AsyncMock(return_value={
        "viability": 18.0,
        "integrity": 90.0,
        "affiliation": 40.0,
        "competence": 70.0,
        "exploration": 20.0,
    }))

    await cortex._on_emotion_update(Topic.ARBITRATION, {
        "dominant_emotion": "FEAR", "intensity": 0.92,
    })

    assert cortex._current_emotion == "FEAR"
    assert cortex._body_state.viability == pytest.approx(0.18)
    assert "电量 18%" in cortex._body_context
    assert "完好 90%" in cortex._body_context
    # 只有事实读数：不再写入情绪名称或"必须/危险"这类指令性评价
    assert "FEAR" not in cortex._body_context
    assert "危险" not in cortex._body_context
    assert "必须" not in cortex._body_context