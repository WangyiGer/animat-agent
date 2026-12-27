"""内感半包方波、物理充电持久化、记忆回音室、工具门控与防复读根因修复测试。

全部离线运行（不依赖 MQTT / Redis 服务 / 真实云端 API）。
"""

import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import numpy as np
import pytest

from animat.attention_modulator import BodyState
from animat.cloud_llm import CloudLLM, CloudLLMConfig
from animat.config import Topic
from animat.embeddings import HashEmbedder
from animat.homeostasis import HomeostasisEngine, Vital
from animat.perception import FeelingType, PerceptionLayer
from animat.sensor_window import SensorWindow
from animat.simulators.bot_simulator import BodySimulator
from animat.stream_cortex import StreamCortex, _recent_topic_loop_keyword
from animat.vector_memory import VectorMemoryStore


# ---------------------------------------------------------------------------
# 1. 内感半包不再把电量顶回 100，也不再触发假 RECHARGING
# ---------------------------------------------------------------------------

def test_intero_half_packet_keeps_last_real_battery_in_window():
    win = SensorWindow(window_sec=60)
    win.add_frame("intero", {
        "battery_pct": 89.4, "temperature": 37.1, "imu_tilt_deg": 2.0, "charging": False,
    })
    # 环境内感半包：只有环境/事件字段，没有 battery_pct / charging
    win.add_frame("intero", {
        "ambient_light": 0.02, "quiet": True, "event_text": "夜里很安静",
    })

    latest = win.get_latest("intero").values
    assert latest["battery_pct"] == pytest.approx(89.4)
    assert latest["charging"] is False

    # 上下文窗口里相邻行不再交替出现 100% 与 89%
    context_text = win.to_context()
    assert "电量=100%" not in context_text
    assert "电量100%" not in context_text
    assert "89%" in context_text


@pytest.mark.asyncio
async def test_perception_env_only_intero_does_not_write_100_or_emit_recharging():
    nervous = MagicMock()
    nervous.fire = AsyncMock()
    memory = SimpleNamespace(redis=SimpleNamespace(hset=AsyncMock()))
    p = PerceptionLayer(nervous, memory, sensor_window=SensorWindow(window_sec=60))

    await p._on_interoception(Topic.SENSOR_INTERO, {
        "battery_pct": 89.5, "charging": False, "temperature": 37.0, "imu_tilt_deg": 1.0,
    })
    assert memory.redis.hset.await_count == 1
    assert p._prev_battery == pytest.approx(89.5)

    memory.redis.hset.reset_mock()
    nervous.fire.reset_mock()
    for _ in range(4):
        await p._on_interoception(Topic.SENSOR_INTERO, {
            "ambient_light": 0.02, "quiet": True, "noise_db": 25.0,
        })

    memory.redis.hset.assert_not_awaited()
    feelings = [c.args[1] for c in nervous.fire.await_args_list if c.args[0] == Topic.FEELING]
    recharging = [f for f in feelings if f.get("type") == FeelingType.RECHARGING.value]
    fatigue = [f for f in feelings if f.get("type") == FeelingType.FATIGUE.value]
    assert recharging == []
    assert fatigue == []
    assert p._prev_battery == pytest.approx(89.5)
    assert p.sensor_window.get_latest("intero").values["battery_pct"] == pytest.approx(89.5)


@pytest.mark.asyncio
async def test_vision_spatial_event_does_not_fabricate_face_loss_or_approach():
    nervous = MagicMock()
    nervous.fire = AsyncMock()
    memory = SimpleNamespace(redis=None)
    p = PerceptionLayer(nervous, memory, sensor_window=SensorWindow(window_sec=60))

    await p._on_vision(Topic.SENSOR_VISION, {
        "face_detected": True, "distance_m": 1.5, "gaze_seconds": 2.0,
    })
    nervous.fire.reset_mock()

    # 环视后的空间帧（不含 distance_m / face_detected）
    await p._on_vision(Topic.SENSOR_VISION, {
        "event": "looked", "event_text": "转身看到了书架",
    })

    latest_v = p.sensor_window.get_latest("vision").values
    assert latest_v["distance_m"] == pytest.approx(1.5)
    assert latest_v["face_detected"] is True
    context_text = p.sensor_window.to_context()
    assert "1.5" in context_text


@pytest.mark.asyncio
async def test_homeostasis_decay_and_feelings_never_overwrite_real_battery():
    memory = SimpleNamespace(redis=SimpleNamespace(hset=AsyncMock()))
    hm = HomeostasisEngine(MagicMock(), memory)

    hm._vitals[Vital.VIABILITY] = 60.0
    hm._vitals[Vital.INTEGRITY] = 70.0
    await hm.decay_vitals(1.0)
    mapping = memory.redis.hset.await_args.kwargs.get("mapping") or memory.redis.hset.await_args.args[1]
    assert "viability" not in {k.value if hasattr(k, "value") else k for k in mapping}
    assert hm._vitals[Vital.VIABILITY] == pytest.approx(60.0)

    # FATIGUE 不再额外扣 VIABILITY；RECHARGING 不再额外加 VIABILITY（避免与真实充电双重计数）
    with patch.object(hm, "_generate_somatic_markers", new=AsyncMock()):
        await hm._on_feeling(Topic.FEELING, {
            "type": FeelingType.FATIGUE.value, "intensity": 1.0, "source": "interoception",
        })
        assert hm._vitals[Vital.VIABILITY] == pytest.approx(60.0)

        await hm._on_feeling(Topic.FEELING, {
            "type": FeelingType.RECHARGING.value, "intensity": 1.0, "source": "interoception",
        })
        assert hm._vitals[Vital.VIABILITY] == pytest.approx(60.0)


# ---------------------------------------------------------------------------
# 2. 物理充电断链修复 + 电量状态持久化（重启不跳回 100）
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_body_simulator_move_to_charger_starts_and_leaves_stops(tmp_path, monkeypatch):
    monkeypatch.delenv("ANIMAT_SIM_BATTERY", raising=False)
    state_file = tmp_path / "sim_state.json"
    monkeypatch.setenv("ANIMAT_SIM_STATE_FILE", str(state_file))

    b = BodySimulator()
    b._battery = 45.0
    b._charging = False

    # 现行工具 move_to 发出的顶层 place 字段
    await b._on_motor({"command": "move_to", "place": "充电座"})
    assert b.charging is True
    assert state_file.exists()

    # 去别的地点则断电
    await b._on_motor({"command": "move_to", "place": "书架"})
    assert b.charging is False

    # 旧版 command=move + params.direction 也继续兼容
    await b._on_motor({"command": "move", "params": {"direction": "charger"}})
    assert b.charging is True

    # params 里的 place 以及含“充电”的地点别名同样识别
    b.charging = False
    await b._on_motor({"command": "move_to", "params": {"place": "角落的充电位"}})
    assert b.charging is True
    await b._on_motor({"command": "move_to", "place": "书桌旁"})
    assert b.charging is False


def test_body_simulator_restores_battery_across_restart(tmp_path, monkeypatch):
    monkeypatch.delenv("ANIMAT_SIM_BATTERY", raising=False)
    state_file = tmp_path / "sim_state.json"
    monkeypatch.setenv("ANIMAT_SIM_STATE_FILE", str(state_file))

    b1 = BodySimulator()
    b1._battery = 62.34
    b1._charging = False
    b1._save_state(force=True)

    b2 = BodySimulator()
    b2._battery = 100.0
    b2._restore_state()
    assert b2._battery == pytest.approx(62.34, abs=0.02)
    assert b2._charging is False

    # 显式指定 ANIMAT_SIM_BATTERY 时以环境变量为准，不被旧存档覆盖
    monkeypatch.setenv("ANIMAT_SIM_BATTERY", "30")
    b3 = BodySimulator()
    b3._battery = 30.0
    b3._restore_state()
    assert b3._battery == pytest.approx(30.0)


# ---------------------------------------------------------------------------
# 3. 记忆回音室修复：近似去重 + touch=False 不刷访问次数
# ---------------------------------------------------------------------------

def test_vector_memory_diversity_skips_near_duplicates():
    store = VectorMemoryStore(embedding_dim=4, embedder=HashEmbedder(dim=4))
    for text in ("电量又乱跳了", "传感器读数不对劲", "窗外的雨下得好大"):
        store.store(text, text, category="knowledge")

    # 用精确可控的向量替代默认 hash 向量，方便精确验证余弦阈值语义
    v0 = np.array([1.0, 0.0, 0.0, 0.0], dtype=np.float32)
    v1 = np.array([0.999, 0.0447, 0.0, 0.0], dtype=np.float32)
    v1 = v1 / np.linalg.norm(v1)
    v2 = np.array([0.0, 1.0, 0.0, 0.0], dtype=np.float32)
    store._embeddings = np.vstack([v0, v1, v2])

    plain = store.search(query_text="电量", limit=3, diversity_threshold=None, touch=False)
    assert len(plain) == 3

    dedup = store.search(query_text="电量", limit=3, diversity_threshold=0.99, touch=False)
    assert len(dedup) == 2  # v1 与 v0 余弦 ~0.999 被去重，只保留一个代表


def test_vector_memory_touch_false_prevents_background_recall_inflation(tmp_path):
    store = VectorMemoryStore(
        path=str(tmp_path / "vm.sqlite3"),
        embedding_dim=64,
        embedder=HashEmbedder(dim=64),
    )
    store.store("第一次看到书架上的蓝色盒子", "蓝色盒子", category="episodic")

    base_count = store.memories[0].access_count
    base_last = store.memories[0].last_access
    time.sleep(0.01)

    for _ in range(5):
        hits = store.search(query_text="蓝色盒子", limit=1, touch=False)
        assert len(hits) == 1

    assert store.memories[0].access_count == base_count
    assert store.memories[0].last_access == base_last

    # 默认参数保持旧行为：不显式传 touch 时仍照常记录真实召回
    store.search(query_text="蓝色盒子", limit=1)
    assert store.memories[0].access_count == base_count + 1
    if hasattr(store, "close"):
        store.close()


def test_recent_topic_loop_keyword_detects_repeated_focus():
    texts = [
        "电量读数又乱跳了，传感器是不是坏了",
        "我老觉得电量在乱跳，可能是接触不良",
        "还是电量乱跳这件事让我心里发紧",
    ]
    assert _recent_topic_loop_keyword(texts) in ("电量", "乱跳")
    assert _recent_topic_loop_keyword(["今天阳光很好", "书架上有灰尘", "想听一首慢歌"]) == ""
    assert _recent_topic_loop_keyword(["只有一句", "才两句"]) == ""


# ---------------------------------------------------------------------------
# 4. 工具语义与执行端门控：ANIMAT_TOOLS=0 关电脑工具、保留身体与说话
# ---------------------------------------------------------------------------

class _FakeRegistry:
    def __init__(self, names):
        self._names = list(names)
        self.executed = []

    def names(self):
        return list(self._names)

    def openai_tools(self, enabled=None):
        allowed = set(enabled) if enabled is not None else set(self._names)
        return [
            {"type": "function", "function": {"name": n, "parameters": {"type": "object", "properties": {}}}}
            for n in self._names if n in allowed
        ]

    def get(self, name):
        return object()

    async def execute(self, name, args, nervous=None, **kwargs):
        self.executed.append((name, args))
        return SimpleNamespace(
            ok=True, skipped=None, detail="",
            to_context_line=lambda: f"{name} 已执行",
        )


def _bare_cortex_for_tools(registry, monkeypatch, battery=0.8):
    monkeypatch.setattr("animat.stream_cortex.registry", registry)
    c = object.__new__(StreamCortex)
    c._body_state = BodyState(viability=battery)
    c.nervous = SimpleNamespace(fire=AsyncMock())
    c._tool_results = []
    c._tool_result_times = []
    c._said_this_round = False
    return c


@pytest.mark.asyncio
async def test_tools_disabled_keeps_body_tools_and_blocks_pc_execution(monkeypatch):
    fake_reg = _FakeRegistry(["move_to", "look_around", "speak", "set_led", "pc_open_app", "web_search"])
    c = _bare_cortex_for_tools(fake_reg, monkeypatch)
    monkeypatch.setenv("ANIMAT_TOOLS", "0")
    monkeypatch.setenv("ANIMAT_SEARCH_MAX_PER_DAY", "200")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "dummy-key")

    schemas = c._enabled_tools()
    enabled_names = {t["function"]["name"] for t in schemas}
    assert "move_to" in enabled_names
    assert "look_around" in enabled_names
    assert "speak" in enabled_names
    assert not any(n.startswith("pc_") for n in enabled_names)
    assert "web_search" not in enabled_names

    await c._execute_tool_calls([
        {"name": "pc_open_app", "arguments": '{"app_name":"notepad"}'},
        {"name": "move_to", "arguments": '{"place":"充电座"}'},
    ])
    executed_names = [n for n, _ in fake_reg.executed]
    assert "pc_open_app" not in executed_names
    assert "move_to" in executed_names
    # 被拦截的工具未执行，但回执里诚实说明“未启用、未执行”，防止模型谎称已打开软件
    feedback_text = "\n".join(c._tool_results)
    assert "pc_open_app 当前未启用" in feedback_text
    assert "move_to 已执行" in feedback_text
    fire_types = [call.args[1].get("type") for call in c.nervous.fire.await_args_list]
    assert "satisfaction" in fire_types

    prompt = c._build_consciousness_prompt("电量 80%")
    assert "pc_agent_prompt" not in prompt
    assert "没有开启电脑软件操作权限" in prompt
    assert "那样的念头会一直重复下去" not in prompt


def test_web_search_only_advertised_when_quota_and_key_present(monkeypatch):
    fake_reg = _FakeRegistry(["speak", "web_search"])
    c = _bare_cortex_for_tools(fake_reg, monkeypatch)
    monkeypatch.setenv("ANIMAT_TOOLS", "1")

    monkeypatch.setenv("ANIMAT_SEARCH_MAX_PER_DAY", "0")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "k")
    assert "web_search" not in c._allowed_tool_names()

    monkeypatch.setenv("ANIMAT_SEARCH_MAX_PER_DAY", "200")
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    assert "web_search" not in c._allowed_tool_names()

    monkeypatch.setenv("DEEPSEEK_API_KEY", "k")
    assert "web_search" in c._allowed_tool_names()


def test_memory_query_ignores_stale_user_turn():
    c = object.__new__(StreamCortex)
    c._body_state = BodyState(viability=0.8, affiliation=0.7, exploration=0.6, integrity=0.9)
    c._space_text = ""
    now = time.time()
    c._conversation_history = [
        {"role": "user", "content": "帮我看看现在电量多少", "ts": now - 3600},
        {"role": "assistant", "content": "刚才是 90%", "ts": now - 3590},
    ]
    assert "帮我看看现在电量多少" not in c._memory_query()

    c._conversation_history.append({"role": "user", "content": "窗外好像下雨了", "ts": now - 5})
    assert "窗外好像下雨了" in c._memory_query()


# ---------------------------------------------------------------------------
# 5. 云端 repetition_penalty 映射与多参数同时拒绝时的顺序降级
# ---------------------------------------------------------------------------

def _text_chunk(text, finish=None):
    return SimpleNamespace(
        choices=[SimpleNamespace(
            delta=SimpleNamespace(content=text, tool_calls=None),
            finish_reason=finish,
        )]
    )


class _FakeStream:
    def __init__(self, chunks):
        self._chunks = chunks

    def __iter__(self):
        return iter(self._chunks)


def _cloud_with_fake_create(side_effect):
    cloud = object.__new__(CloudLLM)
    cloud.config = CloudLLMConfig()
    cloud._loaded = True
    create_mock = MagicMock(side_effect=side_effect)
    cloud._client = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=create_mock))
    )
    return cloud, create_mock


def test_cloud_stream_maps_repetition_penalty_to_openai_penalties():
    cloud, create_mock = _cloud_with_fake_create(
        lambda **kw: _FakeStream([_text_chunk("好", "stop")])
    )
    msgs = [{"role": "user", "content": "hi"}]
    out = list(cloud.stream_complete(msgs, repetition_penalty=1.2))
    assert any(st.accumulated_text for st in out)
    sent = create_mock.call_args_list[0].kwargs
    assert sent["presence_penalty"] == pytest.approx(0.6)
    assert sent["frequency_penalty"] == pytest.approx(0.4)


def test_cloud_stream_degrades_extra_body_then_penalty_then_tools():
    # 模拟网关同时不支持 thinking(extra_body)、penalty、tools：三次 400 后第 4 次成功。
    calls = []

    def fake_create(**kw):
        calls.append(dict(kw))
        if len(calls) <= 3:
            raise RuntimeError("400 Bad Request: parameter not supported")
        return _FakeStream([_text_chunk("恢复", "stop")])

    cloud, _ = _cloud_with_fake_create(fake_create)
    msgs = [{"role": "user", "content": "hi"}]
    tools = [{"type": "function", "function": {"name": "speak", "parameters": {"type": "object"}}}]
    out = list(cloud.stream_complete(msgs, repetition_penalty=1.2, tools=tools))
    assert any("恢复" in st.accumulated_text for st in out)
    assert len(calls) == 4
    last = calls[-1]
    assert "extra_body" not in last
    assert "presence_penalty" not in last
    assert "frequency_penalty" not in last
    assert "tools" not in last


# ---------------------------------------------------------------------------
# 6. DSML 文本工具调用解析与流式剥离（DeepSeek / 商汤全角竖线格式）
# ---------------------------------------------------------------------------

from animat.llm_backend import _extract_tool_calls, _strip_tool_call_partial


def test_dsml_full_block_extracts_and_strips_cleanly():
    text = (
        "夜深了，我想去窗边看看。\n\n"
        "<｜DSML｜tool_call>\n"
        "<｜DSML｜invoke name=\"move_to\">\n"
        "<｜DSML｜parameter name=\"place\" string=\"true\">窗户</｜DSML｜parameter>\n"
        "</｜DSML｜invoke>\n"
        "</｜DSML｜tool_call>"
    )
    calls, cleaned = _extract_tool_calls(text)
    assert len(calls) == 1
    assert calls[0]["function"]["name"] == "move_to"
    import json as _json
    assert _json.loads(calls[0]["function"]["arguments"]) == {"place": "窗户"}
    assert cleaned == "夜深了，我想去窗边看看。"
    assert "DSML" not in cleaned


def test_dsml_truncated_mid_parameter_recovers_name_and_clean_value():
    text = (
        "我走到窗户边看看外面的灯火吧。\n\n"
        "<｜DSML｜tool_call>\n"
        "<｜DSML｜invoke name=\"move_to\">\n"
        "<｜DSML｜parameter name=\"place\" string=\"true\">窗户<"
    )
    calls, cleaned = _extract_tool_calls(text)
    assert len(calls) == 1
    import json as _json
    assert calls[0]["function"]["name"] == "move_to"
    assert _json.loads(calls[0]["function"]["arguments"]) == {"place": "窗户"}
    assert cleaned == "我走到窗户边看看外面的灯火吧。"
    assert "<" not in cleaned


def test_dsml_without_outer_wrapper_and_ascii_pipes():
    text = (
        "随便看看"
        "<|DSML|invoke name=\"look_around\">"
        "</|DSML|invoke>"
    )
    calls, cleaned = _extract_tool_calls(text)
    assert len(calls) == 1
    assert calls[0]["function"]["name"] == "look_around"
    assert cleaned == "随便看看"


def test_cloud_stream_dsml_never_leaks_tags_into_final_body():
    full = (
        "看看窗外吧。\n<｜DSML｜tool_call>\n<｜DSML｜invoke name=\"move_to\">\n"
        "<｜DSML｜parameter name=\"place\" string=\"true\">窗户</｜DSML｜parameter>"
    )
    # 模拟逐字流式切分，确保任何时刻都不会把半截 DSML 当成正文发出去
    chunks = [_text_chunk(ch) for ch in full]
    chunks[-1].choices[0].finish_reason = "stop"
    cloud, _ = _cloud_with_fake_create(lambda **kw: _FakeStream(chunks))
    out = list(cloud.stream_complete([{"role": "user", "content": "hi"}]))
    assert out[-1].is_finished is True
    assert out[-1].tool_calls
    assert out[-1].tool_calls[0]["function"]["name"] == "move_to"
    assert "DSML" not in out[-1].accumulated_text
    assert "tool_call" not in out[-1].accumulated_text
    # 每一个中间态正文片段都不含标签片段
    for st in out:
        assert "DSML" not in st.accumulated_text


# ---------------------------------------------------------------------------
# 7. 对话陪伴归属恢复：人来搭话能缓解长期独处的分离焦虑，且带冷却防刷分
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_dialogue_soothing_restores_affiliation_and_relieves_panic():
    from animat.homeostasis import EmotionCircuit

    hm = HomeostasisEngine(MagicMock(), SimpleNamespace(redis=None))
    hm._vitals[Vital.AFFILIATION] = 0.0

    with patch.object(hm, "_generate_somatic_markers", new=AsyncMock()):
        await hm._on_feeling(Topic.FEELING, {
            "type": "soothing", "intensity": 0.3, "source": "audio",
        })
        # 环境白噪音安抚仍是原权重 +1.5，不被放大
        assert hm._vitals[Vital.AFFILIATION] == pytest.approx(1.5)

        # 两轮真人对话安抚后，归属从 ~1.5 → ~21.5 → ~41.5，脱离 PANIC 重度区间 (deviation<0.65)
        await hm._on_feeling(Topic.FEELING, {
            "type": "soothing", "intensity": 0.8, "source": "dialogue",
        })
        assert hm._vitals[Vital.AFFILIATION] == pytest.approx(21.5)
        drives = hm._compute_drives()
        aff_drive = next(d for d in drives if d.vital == Vital.AFFILIATION)
        assert aff_drive.deviation > 0.65  # 第一轮后仍低于理想很多

        await hm._on_feeling(Topic.FEELING, {
            "type": "soothing", "intensity": 0.8, "source": "dialogue",
        })
        assert hm._vitals[Vital.AFFILIATION] == pytest.approx(41.5)
        drives = hm._compute_drives()
        aff_drive = next(d for d in drives if d.vital == Vital.AFFILIATION)
        assert aff_drive.deviation < 0.65
        emotions = hm._synthesize_emotions(drives)
        assert not any(e.circuit == EmotionCircuit.PANIC for e in emotions)


@pytest.mark.asyncio
async def test_emit_dialogue_companionship_respects_cooldown():
    c = object.__new__(StreamCortex)
    c.nervous = SimpleNamespace(fire=AsyncMock())
    assert await c._emit_dialogue_companionship() is True
    assert await c._emit_dialogue_companionship() is False  # 冷却期内第二次不再重复触发
    assert c.nervous.fire.await_count == 1
    topic, payload = c.nervous.fire.await_args.args
    assert topic == Topic.FEELING
    assert payload["type"] == "soothing"
    assert payload["source"] == "dialogue"
