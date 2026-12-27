"""P1 运行时加固的回归测试。

覆盖：
- 低电量工具门控（BodyState 不是 dict；工具名是 move_to）
- 工具执行超时
- 传感器非法输入归一化
- abandon 事件每次"有人→无人"只发一次
- 云端 stream_complete 的 tool_calls / <tool_call> 解析
"""
import asyncio
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from animat.attention_modulator import BodyState
from animat.cloud_llm import CloudLLM, CloudLLMConfig
from animat.config import PerceptionConfig
from animat.homeostasis import HomeostasisEngine
from animat.perception import FeelingType, PerceptionLayer
from animat.sensor_window import SensorWindow
from animat.cloud_llm import CloudLLM, CloudLLMConfig
from animat.stream_cortex import StreamCortex, _LLM_PREEMPTED
from animat.tools.registry import ToolRegistry
from animat.tools.spec import ToolSpec


class _FakeRegistry:
    def names(self):
        return ["move_to", "set_led", "speak"]

    def openai_tools(self, enabled=None):
        return [{"type": "function", "function": {"name": n}} for n in enabled]


def _bare_cortex(viability: float) -> StreamCortex:
    cortex = object.__new__(StreamCortex)
    cortex._body_state = BodyState(viability=viability)
    return cortex


def test_low_battery_disables_move_and_led(monkeypatch):
    import animat.stream_cortex as sc

    monkeypatch.setattr(sc, "tools_enabled", lambda: True)
    monkeypatch.setattr(sc, "registry", _FakeRegistry())

    names = {
        t["function"]["name"]
        for t in _bare_cortex(0.10)._enabled_tools() or []
    }
    assert names == {"speak"}


def test_normal_battery_keeps_all_tools(monkeypatch):
    import animat.stream_cortex as sc

    monkeypatch.setattr(sc, "tools_enabled", lambda: True)
    monkeypatch.setattr(sc, "registry", _FakeRegistry())

    names = {
        t["function"]["name"]
        for t in _bare_cortex(0.80)._enabled_tools() or []
    }
    assert names == {"move_to", "set_led", "speak"}


def test_voice_api_rejects_cross_site_origin(monkeypatch):
    # server.py 以脚本方式启动，内部用 `from voice import ...`；
    # 测试导入时把 live 目录加进 sys.path，保持与运行时一致。
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "webui" / "live"))
    from webui.live import server

    class _Req:
        def __init__(self, headers):
            self.headers = headers
            self.host = "127.0.0.1:8090"

    assert server._same_site(_Req({})) is True
    assert server._same_site(_Req({"Origin": "http://127.0.0.1:8090"})) is True
    assert server._same_site(_Req({"Origin": "http://evil.example"})) is False
    assert server._same_site(_Req({"Sec-Fetch-Site": "cross-site"})) is False
    assert server._same_site(_Req({"Sec-Fetch-Site": "same-origin"})) is True



@pytest.mark.asyncio
async def test_tool_execution_timeout():
    async def slow_handler(**kwargs):
        await asyncio.sleep(0.2)
        return "late"

    registry = ToolRegistry()
    registry.register(ToolSpec(
        name="slow",
        description="",
        handler=slow_handler,
        timeout_sec=0.02,
    ))

    result = await registry.execute("slow", {})
    assert result.ok is False
    assert "超时" in result.detail


def test_sensor_window_normalizes_bad_values():
    window = SensorWindow()
    window.add_frame("touch", {"pressure": "not-a-number", "capacitance": None})
    text = window.get_recent("touch")[-1].to_text()
    assert "触摸" in text
    assert "not-a-number" not in text


@pytest.mark.asyncio
async def test_abandon_emits_once_per_absence(monkeypatch):
    memory = SimpleNamespace(redis=None)
    fired = []

    class FakeNervous:
        async def fire(self, topic, payload):
            fired.append(payload)

    perception = PerceptionLayer(FakeNervous(), memory)
    perception._last_human_detected = (
        time.time() - PerceptionConfig.VISION_ABANDON_TIME - 1
    )

    payload = {"face_detected": False, "distance_m": 3.0}
    await perception._on_vision("animat/sensor/vision", payload)
    await perception._on_vision("animat/sensor/vision", payload)

    abandon = [
        f for f in fired if f.get("type") == FeelingType.ABANDON.value
    ]
    assert len(abandon) == 1


class _FakeStream:
    def __init__(self, chunks):
        self._chunks = chunks

    def __iter__(self):
        return iter(self._chunks)


def _cloud_with_stream(chunks):
    cloud = object.__new__(CloudLLM)
    cloud.config = CloudLLMConfig()
    cloud._loaded = True
    cloud._client = SimpleNamespace(
        chat=SimpleNamespace(
            completions=SimpleNamespace(
                create=lambda **kwargs: _FakeStream(chunks)
            )
        )
    )
    return cloud


def _tool_chunk(index, call_id, name, arguments, finish=None):
    return SimpleNamespace(
        choices=[SimpleNamespace(
            delta=SimpleNamespace(
                content=None,
                tool_calls=[SimpleNamespace(
                    index=index,
                    id=call_id,
                    function=SimpleNamespace(name=name, arguments=arguments),
                )],
            ),
            finish_reason=finish,
        )]
    )


def test_cloud_stream_parses_native_tool_calls():
    cloud = _cloud_with_stream([
        _tool_chunk(0, "call_1", "speak", '{"text": "hi"}', finish="tool_calls"),
    ])

    chunks = list(cloud.stream_complete(
        [{"role": "user", "content": "hello"}],
        tools=[{"type": "function", "function": {"name": "speak"}}],
    ))
    assert chunks[-1].tool_calls
    assert chunks[-1].tool_calls[0]["function"]["name"] == "speak"


def test_cloud_stream_parses_text_tool_call():
    content = '<tool_call>{"name":"speak","arguments":{"text":"你好"}}</tool_call>'
    cloud = _cloud_with_stream([
        SimpleNamespace(choices=[SimpleNamespace(
            delta=SimpleNamespace(content=content, tool_calls=None),
            finish_reason="stop",
        )])
    ])

    chunks = list(cloud.stream_complete(
        [{"role": "user", "content": "hello"}],
        tools=[{"type": "function", "function": {"name": "speak"}}],
    ))
    assert chunks[-1].tool_calls
    assert chunks[-1].tool_calls[0]["function"]["name"] == "speak"


@pytest.mark.asyncio
async def test_llm_executor_serializes_calls():
    cortex = object.__new__(StreamCortex)
    cortex._llm_executor = ThreadPoolExecutor(max_workers=1)
    cortex.LLM_TIMEOUT_SEC = 1.0

    active = 0
    max_active = 0
    lock = threading.Lock()

    def job():
        nonlocal active, max_active
        with lock:
            active += 1
            max_active = max(max_active, active)
        time.sleep(0.05)
        with lock:
            active -= 1
        return "ok"

    try:
        results = await asyncio.gather(
            cortex._run_llm(job),
            cortex._run_llm(job),
        )
    finally:
        cortex._llm_executor.shutdown(wait=True)

    assert results == ["ok", "ok"]
    assert max_active == 1


@pytest.mark.asyncio
async def test_llm_executor_timeout():
    cortex = object.__new__(StreamCortex)
    cortex._llm_executor = ThreadPoolExecutor(max_workers=1)
    cortex.LLM_TIMEOUT_SEC = 0.02

    def slow():
        time.sleep(0.12)
        return "late"

    try:
        with pytest.raises(asyncio.TimeoutError):
            await cortex._run_llm(slow)
    finally:
        cortex._llm_executor.shutdown(wait=True)


@pytest.mark.asyncio
async def test_fact_extraction_uses_local_rules():
    memory = SimpleNamespace(
        recall_semantic=AsyncMock(return_value={}),
        store_semantic=AsyncMock(),
    )
    cortex = object.__new__(StreamCortex)
    cortex.memory = memory

    await cortex._maybe_remember_facts("我叫小明，我喜欢喝咖啡")

    stored = memory.store_semantic.await_args.args[1]
    assert stored["name"] == "小明"
    assert stored["喜欢"] == "喝咖啡"


def test_cloud_llm_disables_thinking_by_default():
    llm = CloudLLM(CloudLLMConfig(thinking="disabled"))
    assert llm._thinking_extra() == {"thinking": {"type": "disabled"}}


def test_blas_thread_defaults_bounded_in_subprocess():
    """新进程只 import animat 就应默认收敛 BLAS 线程，且尊重外部显式配置。"""
    import os
    import subprocess

    code = (
        "import os, animat; "
        "print(','.join(os.environ.get(k, '') for k in "
        "('OPENBLAS_NUM_THREADS', 'OMP_NUM_THREADS', 'MKL_NUM_THREADS', 'NUMEXPR_NUM_THREADS')))"
    )
    env = os.environ.copy()
    for key in ("OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS", "MKL_NUM_THREADS", "NUMEXPR_NUM_THREADS"):
        env.pop(key, None)
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env=env, timeout=30)
    assert r.returncode == 0, r.stderr
    assert r.stdout.strip() == "1,1,1,1"

    env["OPENBLAS_NUM_THREADS"] = "4"
    r2 = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env=env, timeout=30)
    assert r2.returncode == 0, r2.stderr
    assert r2.stdout.strip().split(",")[0] == "4"


def test_cloud_llm_can_enable_thinking():
    llm = CloudLLM(CloudLLMConfig(thinking="enabled"))
    assert llm._thinking_extra() == {"thinking": {"type": "enabled"}}


@pytest.mark.asyncio
async def test_llm_preempted_by_external_event():
    cortex = object.__new__(StreamCortex)
    cortex._llm_executor = ThreadPoolExecutor(max_workers=1)
    cortex.LLM_TIMEOUT_SEC = 5.0
    cortex._external_event = asyncio.Event()

    def slow():
        time.sleep(0.2)
        return "late"

    task = asyncio.create_task(cortex._run_llm_preemptible(slow))
    await asyncio.sleep(0.02)
    cortex._external_event.set()

    try:
        result = await task
    finally:
        cortex._llm_executor.shutdown(wait=True)

    assert result is _LLM_PREEMPTED


@pytest.mark.asyncio
async def test_decay_vitals_batches_redis_writes():
    redis = AsyncMock()
    engine = HomeostasisEngine(SimpleNamespace(), SimpleNamespace(redis=redis))

    await engine.decay_vitals(1.0)

    redis.hset.assert_awaited_once()
    mapping = redis.hset.await_args.kwargs.get("mapping")
    assert mapping
    assert "affiliation" in mapping and "exploration" in mapping


@pytest.mark.asyncio
async def test_tts_same_key_synthesizes_once(tmp_path, monkeypatch):
    """同一文本/声音的并发请求只能合成一次，且不能互相覆盖 .part 临时文件。"""
    from webui.live import voice

    save_calls = []

    class FakeCommunicate:
        def __init__(self, *args, **kwargs):
            pass

        async def save(self, path):
            save_calls.append(path)
            await asyncio.sleep(0.05)
            Path(path).write_bytes(b"fake-mp3")

    monkeypatch.setitem(
        sys.modules, "edge_tts", SimpleNamespace(Communicate=FakeCommunicate)
    )
    tts = voice.EdgeTTS(tmp_path)

    first, second = await asyncio.gather(
        tts.synth("你好", "zh-CN-XiaoyiNeural"),
        tts.synth("你好", "zh-CN-XiaoyiNeural"),
    )

    assert first == second
    assert len(save_calls) == 1
    assert first.is_file() and first.stat().st_size > 0

