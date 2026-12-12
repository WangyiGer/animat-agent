"""场景级回归：电量—社交—记忆的连续生命周期。

这些用例不启动 MQTT/Redis/LLM，只把真实运行时用到的纯逻辑组件
串起来，验证一次“从正常到低电、再到充电恢复”的行为链不会断裂。
"""
import time
from types import SimpleNamespace

import pytest

from animat.attention_modulator import BodyState
from animat.embeddings import HashEmbedder
from animat.config import Topic
from animat.homeostasis import EmotionCircuit, HomeostasisEngine, Vital
from animat.perception import FeelingType
from animat.sensor_window import SensorWindow
from animat.vector_memory import VectorMemoryStore


class RecordingNervous:
    """记录所有被激活的神经事件，不连接真实 MQTT。"""

    def __init__(self):
        self.events = []

    async def fire(self, topic, payload):
        self.events.append((topic, payload))


def make_engine():
    return HomeostasisEngine(RecordingNervous(), SimpleNamespace(redis=None))


@pytest.mark.asyncio
async def test_battery_lifecycle_fear_then_recovery():
    """S2/S3：电量从充足掉到危险区会恐惧，充电后恐惧必须解除。"""
    engine = make_engine()
    await engine.update_vital(Vital.VIABILITY, 100)
    await engine._on_feeling(Topic.FEELING, {"type": FeelingType.APPROACH.value, "intensity": 0.3})
    assert engine.get_dominant_emotion() is None

    await engine.update_vital(Vital.VIABILITY, 12)
    await engine._on_feeling(Topic.FEELING, {"type": FeelingType.FATIGUE.value, "intensity": 0.7})
    dominant = engine.get_dominant_emotion()
    assert dominant is not None
    assert dominant.circuit == EmotionCircuit.FEAR
    assert "viability" in dominant.drives

    await engine.update_vital(Vital.VIABILITY, 95)
    await engine._on_feeling(Topic.FEELING, {"type": FeelingType.RECHARGING.value, "intensity": 0.9})
    dominant = engine.get_dominant_emotion()
    assert dominant is None or dominant.circuit != EmotionCircuit.FEAR


@pytest.mark.asyncio
async def test_sensor_window_feeds_a_coherent_body_state():
    """S5：低电、被压、有人靠近，三种传感器数据能落到同一个身体状态。"""
    window = SensorWindow(window_sec=5.0)
    window.add_frame("intero", {
        "battery_pct": 18,
        "temperature": 39.0,
        "imu_tilt_deg": 12.0,
    })
    window.add_frame("touch", {"pressure": 0.9, "capacitance": 0.01})
    window.add_frame("vision", {
        "distance_m": 1.2,
        "face_detected": True,
        "gaze_seconds": 2.0,
    })

    intero = window.get_latest("intero").values
    touch = max(f.values["pressure"] for f in window.get_recent("touch", 3))
    vision = window.get_latest("vision").values

    vitals = {
        "viability": intero["battery_pct"],
        "integrity": max(0, 100 - touch * 30 - abs(intero["imu_tilt_deg"])),
        "affiliation": 85 if vision["face_detected"] else 40,
        "competence": 70,
        "exploration": 35,
    }
    body = BodyState.from_vitals(vitals)

    assert body.viability == pytest.approx(0.18)
    assert body.integrity < 0.82
    assert body.affiliation == pytest.approx(0.85)
    assert all(0.0 <= v <= 1.0 for v in body.to_vector())


def test_experience_formed_under_low_battery_is_recalled_in_same_state(tmp_path):
    """S2：低电时形成的经历，在相同身体状态下应优先被召回。"""
    store = VectorMemoryStore(
        embedding_dim=64,
        embedder=HashEmbedder(64),
        path=tmp_path / "vector_memory.sqlite3",
    )
    low = BodyState(
        viability=0.08,
        integrity=0.90,
        affiliation=0.30,
        competence=0.70,
        exploration=0.20,
    )
    calm = BodyState(
        viability=0.90,
        integrity=0.95,
        affiliation=0.85,
        competence=0.80,
        exploration=0.70,
    )
    now = time.time()
    try:
        store.store(
            "上次电量很低的时候，我爬到客厅角落找到了充电器",
            "低电去客厅找充电器",
            body_state_vector=low.to_vector(),
            emotion="FEAR",
            timestamp=now,
            dedupe_threshold=2.0,
        )
        store.store(
            "下午在书架边整理书，阳光很好",
            "整理书架",
            body_state_vector=calm.to_vector(),
            emotion="CARE",
            timestamp=now + 1,
            dedupe_threshold=2.0,
        )

        results = store.search(
            query_text="电量很低 需要充电 找充电器",
            body_state_vector=low.to_vector(),
            limit=2,
            state_bias_weight=0.35,
        )
        assert results
        assert "充电" in results[0]["text"]
        assert results[0]["_body_match"] > results[1]["_body_match"]
    finally:
        store.close()
