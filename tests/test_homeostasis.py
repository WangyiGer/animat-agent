"""内稳态引擎核心逻辑测试"""
import pytest

from animat.homeostasis import (
    HomeostasisEngine,
    Vital,
    Drive,
    EmotionCircuit,
    EmotionalState,
    VITAL_CONFIGS,
)
from animat.config import HomeostasisConfig, EmotionConfig, Topic
from animat.perception import FeelingType


class TestDriveComputation:
    """驱力计算测试"""

    def test_all_ideal_returns_zero_deviation(self, mock_nervous, mock_memory):
        """所有指标在理想值时，驱力偏差为 0"""
        engine = HomeostasisEngine(mock_nervous, mock_memory)
        drives = engine._compute_drives()
        for d in drives:
            assert d.deviation == pytest.approx(0.0, abs=0.01), f"{d.vital} should be 0 at ideal"

    def test_viability_danger(self, mock_nervous, mock_memory):
        """生存度降至危险阈值以下"""
        engine = HomeostasisEngine(mock_nervous, mock_memory)
        engine._vitals[Vital.VIABILITY] = 10.0
        drives = engine._compute_drives()
        viability_drive = next(d for d in drives if d.vital == Vital.VIABILITY)
        assert viability_drive.is_danger is True
        assert viability_drive.deviation > 0.5

    def test_drives_sorted_by_deviation(self, mock_nervous, mock_memory):
        """驱力按偏差降序排列"""
        engine = HomeostasisEngine(mock_nervous, mock_memory)
        engine._vitals[Vital.EXPLORATION] = 0.0  # 最大偏差
        engine._vitals[Vital.AFFILIATION] = 40.0  # 中等偏差
        engine._vitals[Vital.VIABILITY] = 80.0  # 零偏差
        drives = engine._compute_drives()
        deviations = [d.deviation for d in drives]
        for i in range(len(deviations) - 1):
            assert deviations[i] >= deviations[i + 1], "Drives should be sorted descending"


class TestMaslowArbitration:
    """马斯洛仲裁测试"""

    def test_survival_overrides_social(self, mock_nervous, mock_memory):
        """生存恐惧应压制社交需求"""
        emotions = [
            EmotionalState(
                circuit=EmotionCircuit.PLAY, intensity=0.8,
                cause="boredom", drives=["exploration"], feelings=[]
            ),
            EmotionalState(
                circuit=EmotionCircuit.FEAR, intensity=0.9,
                cause="low battery", drives=["viability"], feelings=[]
            ),
        ]
        engine = HomeostasisEngine(mock_nervous, mock_memory)
        dominant, all_emotions = engine._maslow_arbitrate(emotions)
        assert dominant.circuit == EmotionCircuit.FEAR

    def test_secondary_emotions_preserved(self, mock_nervous, mock_memory):
        """混合情感应保留次导情感"""
        emotions = [
            EmotionalState(
                circuit=EmotionCircuit.FEAR, intensity=0.9,
                cause="charging", drives=["viability"], feelings=[]
            ),
            EmotionalState(
                circuit=EmotionCircuit.CARE, intensity=0.5,
                cause="caress", drives=["affiliation"], feelings=[]
            ),
        ]
        engine = HomeostasisEngine(mock_nervous, mock_memory)
        dominant, all_emotions = engine._maslow_arbitrate(emotions)
        assert len(all_emotions) > 1, "Secondary emotions should be preserved"
        assert all_emotions[0].circuit == EmotionCircuit.FEAR
        # CARE 优先级低一级，强度应衰减
        assert all_emotions[1].intensity < 0.5

    def test_empty_emotions(self, mock_nervous, mock_memory):
        engine = HomeostasisEngine(mock_nervous, mock_memory)
        dominant, all_emotions = engine._maslow_arbitrate([])
        assert dominant is None
        assert all_emotions == []


class TestFeelingDecay:
    """感受时效性衰减测试"""

    def test_decay_basic(self, mock_nervous, mock_memory):
        """基本时效性衰减"""
        import time
        engine = HomeostasisEngine(mock_nervous, mock_memory)
        now = time.time()
        engine._current_feelings = [
            {"type": "caress", "intensity": 0.8, "timestamp": now},
            {"type": "caress", "intensity": 0.8, "timestamp": now - 6.0},  # 2个半衰期
        ]
        weights = engine._get_time_decayed_feelings()
        # 应该有2条感受
        assert len(weights) == 2
        # 按权重降序排列：第一条（刚发生的）> 第二条（6秒前）
        sorted_by_time = sorted(weights, key=lambda x: x[1], reverse=True)
        assert sorted_by_time[0][1] > sorted_by_time[-1][1]


class TestSomaticMarkers:
    """Phase 2：旧的情绪 Prompt / 意图约束通道已移除，只保留记忆偏向与仲裁广播"""

    @pytest.mark.asyncio
    async def test_somatic_markers_skip_removed_prompt_and_intent_channels(
        self, mock_nervous, mock_memory
    ):
        engine = HomeostasisEngine(mock_nervous, mock_memory)
        engine._vitals[Vital.VIABILITY] = 10.0
        dominant = EmotionalState(
            circuit=EmotionCircuit.FEAR, intensity=0.8,
            cause="电量极低", drives=["viability"], feelings=[]
        )
        secondary = EmotionalState(
            circuit=EmotionCircuit.CARE, intensity=0.2,
            cause="被温柔对待", drives=["affiliation"], feelings=[]
        )

        await engine._generate_somatic_markers(dominant, [dominant, secondary])

        topics = [call.args[0] for call in mock_nervous.fire.await_args_list]
        assert Topic.SOMATIC_MEMORY in topics
        assert Topic.ARBITRATION in topics
        # v0.1 的文本提示词通道和意图白名单不再发布
        assert "animat/cortex/prompt" not in topics
        assert "animat/cortex/intents" not in topics

        arbitration = next(
            call.args[1] for call in mock_nervous.fire.await_args_list
            if call.args[0] == Topic.ARBITRATION
        )
        assert arbitration["dominant_emotion"] == "FEAR"
        assert arbitration["all_emotions"][1][0] == "CARE"

    def test_legacy_prompt_and_intent_map_are_removed(self):
        import animat.homeostasis as homeostasis

        assert not hasattr(homeostasis, "EMOTION_INTENT_MAP")
        assert not hasattr(homeostasis, "Intent")
        assert not hasattr(HomeostasisEngine, "_build_emotional_prompt")
