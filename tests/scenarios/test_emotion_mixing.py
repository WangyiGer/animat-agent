"""场景级回归：同一时刻多种感受/驱力如何合成主导与次导情感。"""
from types import SimpleNamespace

import pytest

from animat.config import Topic
from animat.homeostasis import EmotionCircuit, HomeostasisEngine, Vital
from animat.perception import FeelingType


class RecordingNervous:
    def __init__(self):
        self.events = []

    async def fire(self, topic, payload):
        self.events.append((topic, payload))


def make_engine():
    return HomeostasisEngine(RecordingNervous(), SimpleNamespace(redis=None))


@pytest.mark.asyncio
async def test_low_battery_plus_caress_is_fear_with_care_secondary():
    """S7：电量危险时被抚摸，恐惧仍是主导，但关怀不能被吞掉。"""
    engine = make_engine()
    engine._vitals[Vital.VIABILITY] = 10
    engine._vitals[Vital.AFFILIATION] = 68

    await engine._on_feeling(Topic.FEELING, {"type": FeelingType.CARESS.value, "intensity": 0.8})

    dominant = engine.get_dominant_emotion()
    assert dominant is not None
    assert dominant.circuit == EmotionCircuit.FEAR
    circuits = [e.circuit for e in engine._active_emotions]
    assert EmotionCircuit.CARE in circuits
    care = next(e for e in engine._active_emotions if e.circuit == EmotionCircuit.CARE)
    assert 0.05 < care.intensity < 1.0


@pytest.mark.asyncio
async def test_pain_at_danger_level_escalates_to_rage():
    """S5：危险电量下再叠加疼痛，不应只是恐惧，而应升级为 RAGE。"""
    engine = make_engine()
    engine._vitals[Vital.VIABILITY] = 15
    engine._vitals[Vital.INTEGRITY] = 20

    await engine._on_feeling(Topic.FEELING, {"type": FeelingType.PAIN.value, "intensity": 0.6})

    dominant = engine.get_dominant_emotion()
    assert dominant is not None
    assert dominant.circuit == EmotionCircuit.RAGE
    assert dominant.intensity == pytest.approx(1.0)


@pytest.mark.asyncio
async def test_caress_in_safe_state_is_care_without_fear():
    """S6：电量正常时被抚摸，只应产生 CARE，不应凭记忆残留恐惧。"""
    engine = make_engine()
    engine._vitals[Vital.VIABILITY] = 80
    engine._vitals[Vital.INTEGRITY] = 90
    engine._vitals[Vital.AFFILIATION] = 70

    await engine._on_feeling(Topic.FEELING, {"type": FeelingType.CARESS.value, "intensity": 0.7})

    dominant = engine.get_dominant_emotion()
    assert dominant is not None
    assert dominant.circuit == EmotionCircuit.CARE
    assert all(e.circuit != EmotionCircuit.FEAR for e in engine._active_emotions)


@pytest.mark.asyncio
async def test_panic_outranks_play_when_lonely_and_bored():
    """S4：长期独处又无聊时，PANIC 优先于 PLAY，但 PLAY 仍保留为次导。"""
    engine = make_engine()
    engine._vitals[Vital.AFFILIATION] = 5
    engine._vitals[Vital.EXPLORATION] = 5

    await engine._on_feeling(Topic.FEELING, {"type": FeelingType.GAZE.value, "intensity": 0.0})

    dominant = engine.get_dominant_emotion()
    assert dominant is not None
    assert dominant.circuit == EmotionCircuit.PANIC
    circuits = [e.circuit for e in engine._active_emotions]
    assert EmotionCircuit.PLAY in circuits
    play = next(e for e in engine._active_emotions if e.circuit == EmotionCircuit.PLAY)
    assert play.intensity < dominant.intensity
