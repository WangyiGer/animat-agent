"""Phase 3 验收：LLM 只读原始触觉压力序列，区分“温柔抚摸”和“突然撞击”。

包含两部分：
1. 确定性测试：`SensorWindow.to_context()` 必须原样呈现压力序列，且
   通道标题只给物理量纲，不出现“轻柔/撞击”这类感知层翻译结论。
2. 真实 LLM 评估：不附加任何注意力提示，把两段原始压力序列分别交给
   当前配置的后端（云端或本地）判断事件类型。默认跳过，设置
   `ANIMAT_RUN_LLM_EVAL=1` 后运行：

       ANIMAT_RUN_LLM_EVAL=1 .venv/Scripts/python.exe -m pytest \
           tests/scenarios/test_pressure_recognition.py -q
"""
import os
import time
from pathlib import Path

import pytest

from animat.sensor_window import SensorWindow

ROOT = Path(__file__).resolve().parents[2]

CARESS_PRESSURES = [0.04, 0.06, 0.08, 0.10, 0.09, 0.07, 0.05]
IMPACT_PRESSURES = [0.05, 0.06, 0.10, 0.92, 0.48, 0.16, 0.07]


def _build_window(pressures, capacitance, x_start, x_step):
    window = SensorWindow(window_sec=30.0)
    base = time.time() - 3.0
    for i, pressure in enumerate(pressures):
        window.add_frame(
            "touch",
            {
                "pressure": pressure,
                "capacitance": capacitance(i),
                "x": x_start + i * x_step,
                "y": 0.5,
            },
            timestamp=base + i * 0.4,
        )
    return window


def test_sensor_context_presents_raw_pressure_series_without_translation():
    window = _build_window(
        CARESS_PRESSURES,
        capacitance=lambda i: 0.30 + i * 0.03,
        x_start=0.20,
        x_step=0.06,
    )
    context = window.to_context(max_frames_per_modality=10)

    for pressure in CARESS_PRESSURES:
        assert f"压力={pressure:.2f}" in context
    # 通道说明只给量纲，不泄漏“轻柔/撞击”的翻译结论
    assert "温柔" not in context and "抚摸" not in context
    assert "轻柔" not in context and "撞击" not in context


def _make_llm():
    if os.getenv("ANIMAT_RUN_LLM_EVAL") != "1":
        pytest.skip("设置 ANIMAT_RUN_LLM_EVAL=1 后才运行真实 LLM 评估")

    from dotenv import load_dotenv

    load_dotenv(ROOT / ".env.local", override=True)
    load_dotenv(ROOT / ".env", override=True)

    backend = os.getenv("ANIMAT_LLM_BACKEND", "local").lower()
    if backend == "cloud":
        # 与 _devstack/lifecycle.ps1 的部署约定一致：OPENAI_API_KEY 为空时
        # 用 SENSENOVA_API_KEY 作为 OpenAI 兼容网关的密钥。
        api_key = os.getenv("OPENAI_API_KEY") or os.getenv("SENSENOVA_API_KEY") or ""
        if not api_key:
            pytest.skip("cloud 后端缺少 OPENAI_API_KEY / SENSENOVA_API_KEY")
        from animat.cloud_llm import CloudLLM, CloudLLMConfig

        return CloudLLM(CloudLLMConfig(api_key=api_key))

    from animat.llm_backend import LLMConfig, LocalLLM

    config = LLMConfig()
    if not Path(config.model_path).exists():
        pytest.skip(f"本地模型不存在: {config.model_path}")
    return LocalLLM(config)


def _classify(llm, context: str) -> str:
    prompt = (
        "你是一台具身机器人的触觉判断模块。下面是你最近几秒的触觉传感器"
        "原始记录（压力 0.00=无接触 ~ 1.00=满量程，电容越大接触面积越大，"
        "位置为面板坐标 0-1，时间戳精确到毫秒）。\n\n"
        f"{context}\n\n"
        "请判断这段序列描述的事件属于哪一类：\n"
        "A. 温柔抚摸（压力小、变化平缓，接触位置缓慢移动）\n"
        "B. 突然撞击（压力在极短时间内骤升骤降）\n"
        "只输出事件名称：温柔抚摸 或 突然撞击。不要解释。"
    )
    response = llm.complete(
        messages=[{"role": "user", "content": prompt}],
        max_tokens=24,
        temperature=0.1,
    )
    return (response["choices"][0]["message"].get("content") or "").strip()


def test_llm_identifies_gentle_caress_and_sudden_impact_from_raw_series():
    llm = _make_llm()
    try:
        caress_window = _build_window(
            CARESS_PRESSURES,
            capacitance=lambda i: 0.30 + i * 0.03,
            x_start=0.20,
            x_step=0.06,
        )
        impact_window = _build_window(
            IMPACT_PRESSURES,
            capacitance=lambda i: 0.01,
            x_start=0.50,
            x_step=0.02,
        )

        caress_ctx = caress_window.to_context(max_frames_per_modality=10)
        impact_ctx = impact_window.to_context(max_frames_per_modality=10)

        caress_answer = _classify(llm, caress_ctx)
        impact_answer = _classify(llm, impact_ctx)

        assert "温柔抚摸" in caress_answer and "撞击" not in caress_answer, caress_answer
        assert "突然撞击" in impact_answer and "抚摸" not in impact_answer, impact_answer
    finally:
        close = getattr(llm, "close", None)
        if callable(close):
            close()