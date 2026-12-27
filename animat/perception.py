"""
感知运动层 v2 — 外周神经系统

核心变更（vs v0.1）:
  1. 保留反射弧：突发危险 → 绕过 LLM 的快速响应（不变，这是对的）
  2. 感受器映射降级为"注意力提示"：不再做 pain/caress 的定性判断，
     而是告诉 LLM "注意看某通道有个急变"，让 LLM 自己从原始序列判断
  3. 传感器原始数据写入 SensorWindow → 直接暴露给 LLM
  4. 导数计算保留（供反射弧和注意力提示使用）

与 v0.1 的区别:
  v0.1:   压力值 → dP/dt > 0.8 → 发射 "pain" 事件 → 边缘系统处理
  v0.2:   压力值 → 写入 SensorWindow → 同时
             ├→ 反射弧检查（保留）：dP/dt > 0.8 → 直接缩回
             └→ 注意力提示：发送 AttentionHint 到 LLM上下文
           LLM 自己从 [T+0.0, touch: P=0.05], [T+0.1, touch: P=0.88], ...
           读取原始序列，自己判断"这是个撞击"

订阅: animat/sensor/*
发布: animat/reflex (保留), animat/feeling (保留)
新增: sensor_window 写入
"""

import time
import logging
from dataclasses import dataclass
from enum import Enum
from typing import Optional

from animat.config import Topic, PerceptionConfig, RedisKeys
from animat.nervous import NervousSystem
from animat.memory import MemoryStore
from animat.sensor_window import SensorWindow, AttentionHint, _as_float, _as_bool

logger = logging.getLogger("animat.perception")


# ─────────────── 感受质定义（保留，用于反射弧和注意力提示）───────────────
class FeelingType(str, Enum):
    PAIN       = "pain"
    CARESS     = "caress"
    PRESSURE   = "pressure"
    STARTLE    = "startle"
    HOSTILE    = "hostile"
    SOOTHING   = "soothing"
    APPROACH   = "approach"
    GAZE       = "gaze"
    ABANDON    = "abandon"
    FATIGUE    = "fatigue"
    RECHARGING = "recharging"
    IMBALANCE  = "imbalance"
    # 好奇心被满足。由意识层在真正执行了移动后发出——
    # exploration 是唯一没有天然"补充源"的稳态指标，
    # 它的满足只能来自主体自己真的去做了点什么。
    SATISFACTION = "satisfaction"


@dataclass
class Feeling:
    """一个感受事件（保留，用于边缘系统兼容）"""
    type: FeelingType
    intensity: float
    source: str
    raw_data: dict
    timestamp: float

    def to_dict(self) -> dict:
        return {
            "type": self.type.value,
            "intensity": self.intensity,
            "source": self.source,
            "raw_data": self.raw_data,
            "timestamp": self.timestamp,
        }


class PerceptionLayer:
    """
    感知运动层 v2
    
    职责:
      1. 写入传感器原始数据到 SensorWindow
      2. 生成注意力提示（供 LLM 参考，不替代 LLM 的判断）
      3. 反射弧（突发危险快速响应，不变）
      4. 向边缘系统发射感受事件（保留，homeostasis 仍需要）
    """

    def __init__(
        self,
        nervous: NervousSystem,
        memory: MemoryStore,
        sensor_window: Optional[SensorWindow] = None,
    ):
        self.nervous = nervous
        self.memory = memory
        self.sensor_window = sensor_window or SensorWindow()
        self._prev_sensor_data: dict[str, dict] = {}
        self._last_human_detected: Optional[float] = None
        self._prev_battery: float = 100.0
        # 感受日志的最后打印时刻（按类型），用于抑制重复刷屏
        self._feeling_log_at: dict[str, float] = {}
        # 重复事件的抑制时刻；与日志去重分开，日志去重不能改变行为。
        self._last_event_at: dict[str, float] = {}
        # 是否已经为"本次无人"发过 abandon；检测到人脸时复位。
        self._abandoned: bool = False

    async def register(self):
        """注册所有感觉神经末梢"""
        await self.nervous.listen(Topic.SENSOR_TOUCH, self._on_touch)
        await self.nervous.listen(Topic.SENSOR_AUDIO, self._on_audio)
        await self.nervous.listen(Topic.SENSOR_VISION, self._on_vision)
        await self.nervous.listen(Topic.SENSOR_INTERO, self._on_interoception)
        logger.info("Perception layer v2 neurons registered")

    # ── 导数计算（保留）──
    async def _compute_derivative(self, key: str, current: float) -> float:
        # 感知是热路径；Redis 断开时不能把整条传感器订阅打断。
        if self.memory.redis is None:
            return 0.0
        try:
            prev_data = await self.memory.redis.hget(RedisKeys.SENSOR_DERIVATIVES, key)
            prev_val = float(prev_data) if prev_data else current
            derivative = current - prev_val
            await self.memory.redis.hset(
                RedisKeys.SENSOR_DERIVATIVES, key, str(current)
            )
            return derivative
        except (TypeError, ValueError, AttributeError) as e:
            logger.warning("Sensor derivative skipped for %s: %s", key, e)
            return 0.0
        except Exception as e:
            logger.warning("Sensor derivative Redis error for %s: %s", key, e)
            return 0.0

    def _cooldown_ok(self, key: str, seconds: float) -> bool:
        """同一类感受在 seconds 内只发一次，避免每帧重复触发。"""
        now = time.time()
        last = self._last_event_at.get(key, 0.0)
        if now - last < seconds:
            return False
        self._last_event_at[key] = now
        return True

    # ── 发布感受（保留，边缘系统仍需要）──
    # 日志去重：同一种感受在短时间内重复触发时不再打印。
    # 内感每 2 秒上报一次，充电期间每帧电量都在涨，"recharging" 会
    # 每 2 秒刷一条，把意识流日志整个淹掉——排查思维问题时根本看不到
    # 下面的内容。这里只抑制日志， Feeling 本身照常发布，
    # 边缘系统与情感仲裁的行为完全不变。
    _FEELING_LOG_INTERVAL = 30.0

    async def _emit_feeling(self, feeling: Feeling):
        now = time.time()
        key = feeling.type.value
        last = self._feeling_log_at.get(key, 0.0)
        if now - last >= self._FEELING_LOG_INTERVAL:
            self._feeling_log_at[key] = now
            logger.info(
                "Feeling: %s @ %.2f from %s",
                key, feeling.intensity, feeling.source,
            )
        # 感受是"尽力而为"的遥测：MQTT 瞬时拥堵/超时不应让上游传感器
        # handler 整体报错（否则内感/视觉等订阅会因一次 publish 失败而中断）。
        try:
            await self.nervous.fire(Topic.FEELING, feeling.to_dict())
        except Exception as e:
            logger.debug("emit feeling skipped (MQTT unavailable): %s", e)

    # ── 触觉处理 ──
    async def _on_touch(self, topic: str, payload: dict):
        """触觉：写入 SensorWindow + 注意力提示 + 反射弧"""
        if not isinstance(payload, dict):
            logger.warning("Ignoring non-dict touch payload: %r", payload)
            return
        pressure = _as_float(payload.get("pressure", 0))
        capacitance = _as_float(payload.get("capacitance", 0))
        now = time.time()

        # v0.2: 原始数据直接写入 SensorWindow
        self.sensor_window.add_frame("touch", payload)

        dp_dt = await self._compute_derivative("touch_pressure", pressure)

        # ── 反射弧（保留）──
        if dp_dt > PerceptionConfig.TOUCH_PAIN_THRESHOLD:
            # 注意力提示（供 LLM 参考，不替代 LLM 判断）
            self.sensor_window.add_attention_hint(AttentionHint(
                modality="touch",
                hint_type="pain",
                confidence=min(dp_dt / 2.0, 1.0),
                description="触觉急变（可能撞击）",
            ))
            # 仍发射感受事件（边缘系统需要）
            await self._emit_feeling(Feeling(
                type=FeelingType.PAIN,
                intensity=min(dp_dt, 1.0),
                source="touch",
                raw_data=payload,
                timestamp=now,
            ))
            # 反射弧：绕过 LLM 缩回
            try:
                await self.nervous.reflex_fire(Topic.REFLEX, {
                    "action": "withdraw",
                    "intensity": min(dp_dt, 1.0),
                    "timestamp": now,
                })
            except Exception:
                logger.error("Reflex 'withdraw' failed", exc_info=True)
            return

        # 低压 + 电容 → 可能抚摸（注意力提示）
        if pressure < PerceptionConfig.TOUCH_CARE_THRESHOLD and capacitance > 0.1:
            self.sensor_window.add_attention_hint(AttentionHint(
                modality="touch",
                hint_type="caress",
                confidence=capacitance,
                description="轻柔接触（可能抚摸）",
            ))
            await self._emit_feeling(Feeling(
                type=FeelingType.CARESS,
                intensity=capacitance,
                source="touch",
                raw_data=payload,
                timestamp=now,
            ))
            return

        # 持续高压
        if pressure > 0.7:
            await self._emit_feeling(Feeling(
                type=FeelingType.PRESSURE,
                intensity=pressure,
                source="touch",
                raw_data=payload,
                timestamp=now,
            ))

    # ── 听觉处理 ──
    async def _on_audio(self, topic: str, payload: dict):
        """听觉：写入 SensorWindow + 注意力提示 + 反射弧"""
        if not isinstance(payload, dict):
            logger.warning("Ignoring non-dict audio payload: %r", payload)
            return
        db = _as_float(payload.get("volume_db", 0))
        freq = _as_float(payload.get("fundamental_freq", 0))
        now = time.time()

        # v0.2: 原始数据直写
        self.sensor_window.add_frame("audio", payload)

        d_db = await self._compute_derivative("audio_db", db)

        # 反射弧：巨响 → 防御
        if d_db > PerceptionConfig.AUDIO_STARTLE_DB:
            self.sensor_window.add_attention_hint(AttentionHint(
                modality="audio",
                hint_type="startle",
                confidence=min(d_db / 100, 1.0),
                description="音量突变（可能巨响）",
            ))
            await self._emit_feeling(Feeling(
                type=FeelingType.STARTLE,
                intensity=min(d_db / 100, 1.0),
                source="audio",
                raw_data=payload,
                timestamp=now,
            ))
            try:
                await self.nervous.reflex_fire(Topic.REFLEX, {
                    "action": "flinch",
                    "intensity": min(d_db / 100, 1.0),
                    "timestamp": now,
                })
            except Exception:
                logger.error("Reflex 'flinch' failed", exc_info=True)
            return

        # 高频尖叫
        if freq > PerceptionConfig.AUDIO_HOSTILE_FREQ and db > 70:
            if self._cooldown_ok("hostile", 5.0):
                await self._emit_feeling(Feeling(
                    type=FeelingType.HOSTILE,
                    intensity=min((freq / 1000 + db / 100) / 2, 1.0),
                    source="audio",
                    raw_data=payload,
                    timestamp=now,
                ))
            return

        # 低频安抚
        if db < PerceptionConfig.AUDIO_SOOTHING_DB and freq < 300:
            if self._cooldown_ok("soothing", 10.0):
                await self._emit_feeling(Feeling(
                    type=FeelingType.SOOTHING,
                    intensity=0.3,
                    source="audio",
                    raw_data=payload,
                    timestamp=now,
                ))

    # ── 视觉处理 ──
    async def _on_vision(self, topic: str, payload: dict):
        """视觉：写入 SensorWindow + 注意力提示"""
        if not isinstance(payload, dict):
            logger.warning("Ignoring non-dict vision payload: %r", payload)
            return
        self.sensor_window.add_frame("vision", payload)
        # 空间反馈帧（event=moved/walking/looked）只带位置/朝向/事件文本，
        # 不含人脸或测距信息：不能按默认值当成“10 米外且没有人脸”，
        # 否则会在前后真人帧之间算出 10m↔1.5m 的假距离导数（假逼近感受）。
        has_range_or_face = (
            ("distance_m" in payload and payload.get("distance_m") is not None)
            or ("face_detected" in payload and payload.get("face_detected") is not None)
        )
        if not has_range_or_face:
            return
        latest = self.sensor_window.get_latest("vision")
        prev_values = (latest.values if latest else {}) or {}
        distance = _as_float(
            payload.get("distance_m", prev_values.get("distance_m", 10)),
            prev_values.get("distance_m", 10.0),
        )
        face = _as_bool(
            payload.get("face_detected", prev_values.get("face_detected", False))
        )
        gaze = _as_float(payload.get("gaze_seconds", 0))
        now = time.time()

        d_dist = await self._compute_derivative("vision_distance", distance)

        # 逼近
        if d_dist < -PerceptionConfig.VISION_APPROACH_SPEED:
            if self._cooldown_ok("approach", 3.0):
                self.sensor_window.add_attention_hint(AttentionHint(
                    modality="vision",
                    hint_type="approach",
                    confidence=min(abs(d_dist) / 2, 1.0),
                    description="物体快速逼近",
                ))
                await self._emit_feeling(Feeling(
                    type=FeelingType.APPROACH,
                    intensity=min(abs(d_dist) / 2, 1.0),
                    source="vision",
                    raw_data=payload,
                    timestamp=now,
                ))

        # 凝视：持续凝视每帧都成立，必须节流，否则感受事件会刷屏。
        if face and gaze > PerceptionConfig.VISION_GAZE_DURATION:
            if self._cooldown_ok("gaze", 30.0):
                await self._emit_feeling(Feeling(
                    type=FeelingType.GAZE,
                    intensity=min(gaze / 5, 1.0),
                    source="vision",
                    raw_data=payload,
                    timestamp=now,
                ))

        # 遗弃：每次"有人 → 无人"只发一次，不按帧重复。
        if face:
            self._last_human_detected = now
            self._abandoned = False
        elif self._last_human_detected:
            elapsed = now - self._last_human_detected
            if elapsed > PerceptionConfig.VISION_ABANDON_TIME and not self._abandoned:
                self._abandoned = True
                self.sensor_window.add_attention_hint(AttentionHint(
                    modality="vision",
                    hint_type="abandon",
                    confidence=min(elapsed / 600, 1.0),
                    description=f"长时间({elapsed:.0f}s)无人",
                ))
                await self._emit_feeling(Feeling(
                    type=FeelingType.ABANDON,
                    intensity=min(elapsed / 600, 1.0),
                    source="vision",
                    raw_data=payload,
                    timestamp=now,
                ))

    # ── 内感处理 ──
    async def _on_interoception(self, topic: str, payload: dict):
        """内感：写入 SensorWindow + 直通稳态"""
        if not isinstance(payload, dict):
            logger.warning("Ignoring non-dict intero payload: %r", payload)
            return
        tilt = _as_float(payload.get("imu_tilt_deg", 0))
        now = time.time()

        self.sensor_window.add_frame("intero", payload)

        # env_simulator 的环境内感包不含 battery_pct。只有收到真实身体电量帧时
        # 才能更新 Redis 稳态值、_prev_battery 和充电/低电判定；缺失字段一律跳过，
        # 绝不能用默认值 100% 覆盖真实电量（否则会假触发 recharging 并让模型看到跳变）。
        has_battery = (
            "battery_pct" in payload and payload.get("battery_pct") is not None
        )
        if has_battery:
            battery = max(0.0, min(100.0, _as_float(payload["battery_pct"], self._prev_battery)))
            # 直通同步：电量 → 生存度（唯一权威写入方）。Redis 断开时不能打断感知订阅。
            from animat.homeostasis import Vital
            if self.memory.redis is not None:
                try:
                    await self.memory.redis.hset(
                        RedisKeys.STATE_HOMEOSTASIS, Vital.VIABILITY.value, str(battery)
                    )
                except Exception as e:
                    logger.warning("Interoception vitals sync skipped: %s", e)

            # 充电检测
            if battery > self._prev_battery + 0.5:
                delta = battery - self._prev_battery
                if self._cooldown_ok("recharging", 10.0):
                    await self._emit_feeling(Feeling(
                        type=FeelingType.RECHARGING,
                        intensity=min(delta / 5.0, 1.0),
                        source="interoception",
                        raw_data=payload,
                        timestamp=now,
                    ))
            elif battery < PerceptionConfig.INTERO_LOW_BATTERY:
                if self._cooldown_ok("fatigue", 30.0):
                    await self._emit_feeling(Feeling(
                        type=FeelingType.FATIGUE,
                        intensity=1.0 - (battery / PerceptionConfig.INTERO_LOW_BATTERY),
                        source="interoception",
                        raw_data=payload,
                        timestamp=now,
                    ))

            self._prev_battery = battery

        # 失衡
        if tilt > PerceptionConfig.INTERO_IMU_TILT:
            if not self._cooldown_ok("imbalance", 5.0):
                return
            self.sensor_window.add_attention_hint(AttentionHint(
                modality="intero",
                hint_type="imbalance",
                confidence=min(tilt / 90, 1.0),
                description="身体失衡",
            ))
            await self._emit_feeling(Feeling(
                type=FeelingType.IMBALANCE,
                intensity=min(tilt / 90, 1.0),
                source="interoception",
                raw_data=payload,
                timestamp=now,
            ))
            try:
                await self.nervous.reflex_fire(Topic.REFLEX, {
                    "action": "stabilize",
                    "intensity": min(tilt / 90, 1.0),
                    "timestamp": now,
                })
            except Exception:
                logger.error("Reflex 'stabilize' failed", exc_info=True)
