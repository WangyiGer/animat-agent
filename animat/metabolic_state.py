"""代谢状态 — Phase 2c：把身体状态映射成 LLM 采样参数。

ROADMAP Phase 2 的核心是"身体状态直接调制认知过程，而不是往 Prompt 里塞一句
情绪描述"。注意力调制器（attention_modulator.py）走的是 logit_bias 这条路，
改变"哪些念头更容易被想到"；代谢状态走另一条更底层的路，改变"思维本身有多
发散、节奏有多快"：

- temperature: 安全且探索欲旺盛时升高（更发散，更愿意试新想法）；
               恐惧/生存受威胁时降低（思维收窄，只盯着要紧的事）。
- top_p:       与 temperature 同向、幅度更小，作为候选面宽度的上限，
               防止两个参数同时放大把输出推向胡言乱语。
- repetition_penalty: 无聊越久（探索度越低）越要惩罚复读，打断原地打转的
               刻板行为。只对本地 llama.cpp 后端生效（云端 OpenAI 兼容接口
               没有这个参数，只用 temperature/top_p）。
- pace:        思维节拍系数（>1 更慢、<1 更快）。唤醒度/探索度越高思维转得
               越快，低唤醒、无聊时慢下来。由 StreamCortex 乘在自循环的
               等待间隔上。

所有结果都被夹在安全区间里，且是 BodyState 的确定性函数——同一身体状态永远
得到同一组采样参数，方便测试与复现。不调用 LLM，不产生任何文本 Prompt。
"""

from dataclasses import dataclass

from animat.attention_modulator import BodyState


def _clamp(value: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, value))


def _clamp01(value: float) -> float:
    return max(0.0, min(1.0, float(value)))


@dataclass
class MetabolicState:
    """当前代谢水平决定的一组推理采样参数。

    字段默认值对应一个平静、安全、略偏探索的生命体（BodyState 默认状态）。
    """

    # 安全区间：把采样限制在不会胡言乱语、也不会彻底死板的范围内
    TEMPERATURE_MIN = 0.45
    TEMPERATURE_MAX = 1.05
    TOP_P_MIN = 0.70
    TOP_P_MAX = 0.95
    REPETITION_PENALTY_MIN = 1.0
    REPETITION_PENALTY_MAX = 1.20
    PACE_MIN = 0.75
    PACE_MAX = 1.35

    temperature: float = 0.82
    top_p: float = 0.92
    repetition_penalty: float = 1.05
    pace: float = 1.0

    def update(self, body_state: BodyState) -> "MetabolicState":
        """按当前身体状态刷新采样参数，并返回自身方便链式调用。"""
        exploration = _clamp01(body_state.exploration)
        # fear_level 已综合 viability / integrity 两项生存威胁
        fear = _clamp01(body_state.fear_level)
        arousal = _clamp01(body_state.arousal)
        boredom = 1.0 - exploration

        # 安全且好奇 → 高温、宽候选面；恐惧/虚弱 → 低温、窄候选面。
        # 两个参数同向但幅度不同：top_p 变化更缓，作为温度之外的第二道闸。
        temperature = 0.55 + exploration * 0.55 - fear * 0.35
        top_p = 0.90 + exploration * 0.05 - fear * 0.18

        # 无聊越久越容易出现"原地复读同一句"的刻板行为，惩罚随之抬高。
        repetition_penalty = 1.0 + boredom * 0.20

        # 唤醒度高（危机或兴奋）→ 思维更快；探索低迷 → 节拍慢下来。
        pace = 1.15 - arousal * 0.35 - exploration * 0.10

        self.temperature = round(
            _clamp(temperature, self.TEMPERATURE_MIN, self.TEMPERATURE_MAX), 3
        )
        self.top_p = round(_clamp(top_p, self.TOP_P_MIN, self.TOP_P_MAX), 3)
        self.repetition_penalty = round(
            _clamp(repetition_penalty, self.REPETITION_PENALTY_MIN, self.REPETITION_PENALTY_MAX),
            3,
        )
        self.pace = round(_clamp(pace, self.PACE_MIN, self.PACE_MAX), 3)
        return self

    def to_dict(self) -> dict:
        return {
            "temperature": self.temperature,
            "top_p": self.top_p,
            "repetition_penalty": self.repetition_penalty,
            "pace": self.pace,
        }