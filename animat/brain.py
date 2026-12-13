"""
双进程脑 v2 — 适配恒常意识流

核心变更（vs v0.1 brain.py）:
  1. StreamCortex 恒常运行（不唤醒/沉睡）
  2. 潜意识循环职责简化：只有稳态衰减 + 传感器同步
  3. 心跳循环保留：广播身体状态
  4. 无聊/驱力检测不再唤醒 LLM，而是调整 _drive_level
     （StreamCortex 自己根据驱力水平决定思维频率和内容）
"""

import asyncio
import logging
import time
from pathlib import Path

from animat.config import BrainConfig, Topic, RedisKeys
from animat.nervous import NervousSystem
from animat.memory import MemoryStore
from animat.perception import PerceptionLayer
from animat.homeostasis import HomeostasisEngine, Vital
from animat.stream_cortex import StreamCortex
from animat.action import ActionExecutor
from animat.llm_backend import LocalLLM, create_llm
from animat.sensor_window import SensorWindow
from animat.embeddings import HashEmbedder
from animat.vector_memory import VectorMemoryStore
from animat.memory_themes import MemoryThemeBuilder, MemoryThemeOverrides
from animat.dream_replay import DreamReplayEngine
from animat.peer_link import PeerIdentity, PeerLink
from animat.tools.peer import register_peer_tools

logger = logging.getLogger("animat.brain")


class AnimatBrain:
    """
    Animat 双进程脑 v2 — 核心控制器

    ┌─────────────────────────────────────────┐
    │  恒常意识流 (StreamCortex)               │
    │  · LLM 永不停止                          │
    │  · 持续产生思维                          │
    │  · 门控决定哪些变成行为                   │
    ├─────────────────────────────────────────┤
    │  潜意识循环 (100ms tick)                 │
    │  · 稳态自然衰减                          │
    │  · 传感器 → 身体状态 同步                │
    │  · 驱力水平同步到 StreamCortex           │
    └─────────────────────────────────────────┘
    """

    def __init__(
        self,
        nervous: NervousSystem,
        memory: MemoryStore,
        llm_backend: LocalLLM = None,
    ):
        self.nervous = nervous
        self.memory = memory

        # 初始化各层
        self.llm = llm_backend or create_llm()
        self.sensor_window = SensorWindow()
        self.perception = PerceptionLayer(nervous, memory, self.sensor_window)
        self.homeostasis = HomeostasisEngine(nervous, memory)
        self.stream_cortex = StreamCortex(nervous, memory, self.llm)
        self.stream_cortex.sensor_window = self.sensor_window  # Phase 3: 传感器直通
        self.action = ActionExecutor(nervous, memory)

        # 多 Animat：只交换社交信号，不共享身体、记忆或动作权限。
        self.peer_link = PeerLink(
            PeerIdentity.from_env(),
            nervous=self.nervous,
            emotion_provider=lambda: self.stream_cortex._current_emotion,
            publish_state=True,
        )
        self.stream_cortex.peer_link = self.peer_link
        try:
            register_peer_tools(self.peer_link)
        except Exception:
            logger.warning("peer tools registration failed", exc_info=True)

        # Phase 4: 向量记忆。离线哈希 embedding + SQLite 持久化，
        # 重启后仍能按语义和身体状态召回过去的经历。
        self.embedder = HashEmbedder(dim=512)
        self.vector_memory = VectorMemoryStore(
            embedding_dim=self.embedder.dim,
            embedder=self.embedder,
            max_entries=1000,
            path=Path(__file__).resolve().parent.parent / "data" / "vector_memory.sqlite3",
        )
        self.stream_cortex.vector_memory = self.vector_memory
        self.stream_cortex.embedder = self.embedder
        self.action.vector_memory = self.vector_memory
        self.action.embedder = self.embedder
        # 空闲期梦境回放：只强化少量旧记忆，并把它们作为联想注入
        # 下一轮自发思维。门槛与冷却由环境变量控制。
        self.dream_engine = DreamReplayEngine(
            journal_path=Path(__file__).resolve().parent.parent / "data" / "dream_journal.jsonl",
        )
        self.memory_themes = []
        self.stream_cortex.memory_themes = self.memory_themes
        self.memory_theme_overrides = MemoryThemeOverrides(
            Path(__file__).resolve().parent.parent / "data" / "memory_theme_overrides.json"
        )
        self._theme_overrides_mtime = self._theme_overrides_mtime_ns()

        self._running = False
        self._shutdown_done = False
        self._tick_count = 0
        # 意识流看门狗状态（见 _check_cortex_stall）
        self._cortex_stalled = False

    def _theme_overrides_mtime_ns(self) -> int:
        path = self.memory_theme_overrides.path
        if path is None:
            return 0
        try:
            return path.stat().st_mtime_ns
        except OSError:
            return 0

    async def boot(self):
        """启动 Animat 大脑 v2"""
        logger.info("═══ Animat Agent v2 Booting ═══")

        # 连接神经系统
        logger.info(f"Connecting to MQTT broker ({self.nervous.host}:{self.nervous.port})...")
        try:
            await self.nervous.start()
        except Exception as e:
            logger.error(f"MQTT connection failed: {e}")
            raise
        logger.info("MQTT broker connected ✓")

        # 连接记忆系统
        logger.info(f"Connecting to Redis ({self.memory.host}:{self.memory.port})...")
        try:
            await self.memory.connect()
        except Exception as e:
            logger.error(f"Redis connection failed: {e}")
            raise
        logger.info("Redis connected ✓")

        # 向量记忆在构造时已从 SQLite 恢复；这里只把规模写进日志，
        # 避免“它到底记不记得昨天”只能靠猜。
        logger.info(
            "Vector memory ready: %d entries (dim=%d)",
            self.vector_memory.count(),
            self.vector_memory.embedding_dim,
        )
        # 启动时做一次遗忘衰减：只清掉长期没访问、重要性已经很低的记忆。
        # 最近说过的话和刚发生过的事不会被删。
        decayed = self.vector_memory.decay()
        if decayed.get("forgot"):
            logger.info("Vector memory decay: forgot=%d kept=%d",
                        decayed["forgot"], decayed["kept"])

        # 长期记忆主题：把最近反复出现的经历收敛成几条摘要，
        # 让它记得"最近总在做什么"，而不是只记得某一句原话。
        try:
            self.memory_themes = MemoryThemeBuilder(
                self.vector_memory,
                overrides=self.memory_theme_overrides,
            ).build()
            self.stream_cortex.memory_themes = self.memory_themes
            self._theme_overrides_mtime = self._theme_overrides_mtime_ns()
            logger.info(
                "Memory themes: %d%s",
                len(self.memory_themes),
                " | " + "; ".join(
                    f"{t.label}({t.count})" for t in self.memory_themes[:3]
                ) if self.memory_themes else "",
            )
        except Exception:
            logger.warning("Memory theme build failed", exc_info=True)

        # 加载 LLM
        if not self.llm.ready:
            self.llm.load()

        # 从 Redis 恢复状态
        await self._restore_state()

        # 注册各层神经末梢
        await self.perception.register()
        await self.homeostasis.register()
        await self.stream_cortex.register()
        await self.action.register()

        # 同伴通道在总线连上之后才能订阅；失败不能阻断主体对话。
        try:
            await self.peer_link.start()
            logger.info(
                "Peer link ready: %s (%s)",
                self.peer_link.identity.display_name,
                self.peer_link.identity.agent_id,
            )
        except Exception:
            logger.warning("Peer link start failed", exc_info=True)

        self._running = True
        logger.info("═══ Animat Agent v2 Online ═══")

        # 启动四个后台循环。每个循环都由 supervisor 包住：单个循环意外退出时
        # 记录、退避并重启，而不是让 gather 静默留下孤儿任务。
        loops = [
            asyncio.create_task(
                self._supervise_loop("stream_cortex", self.stream_cortex.start),
                name="animat-loop-stream-cortex",
            ),
            asyncio.create_task(
                self._supervise_loop("subconscious", self._subconscious_loop),
                name="animat-loop-subconscious",
            ),
            asyncio.create_task(
                self._supervise_loop("dream_replay", self._dream_loop),
                name="animat-loop-dream-replay",
            ),
            asyncio.create_task(
                self._supervise_loop("heartbeat", self._heartbeat_loop),
                name="animat-loop-heartbeat",
            ),
        ]
        try:
            await asyncio.gather(*loops)
        finally:
            # 任一 supervisor 失败或外层被取消时，确保另外两个 loop
            # 不会变成孤儿；否则 main 退出后还会看到 pending task 警告。
            for task in loops:
                task.cancel()
            await asyncio.gather(*loops, return_exceptions=True)

    async def _supervise_loop(self, name: str, loop_fn):
        """运行一个长时间循环，并在异常/意外返回时按退避重启。

        `stream_cortex.start()` 自己会吞掉单轮 LLM 异常；这里主要兜住
        启动阶段失败、以及循环边界上的编程错误。连续失败达到阈值时
        向上抛出，让 `main.py` 能 fail-fast，而不是无限重启刷日志。
        """
        failures = 0
        window_start = time.time()

        while self._running:
            try:
                await loop_fn()
                if not self._running:
                    return
                logger.error("%s loop exited unexpectedly; restarting", name)
            except asyncio.CancelledError:
                raise
            except Exception:
                failures += 1
                logger.exception(
                    "%s loop crashed (failure %d); restarting", name, failures
                )

            if time.time() - window_start > 60.0:
                failures = 0
                window_start = time.time()
            if failures >= 5:
                raise RuntimeError(f"{name} loop crashed 5 times within 60s")

            delay = min(10.0, 2.0 ** min(failures, 3))
            logger.warning("%s loop restart in %.1fs", name, delay)
            await asyncio.sleep(delay)

    async def shutdown(self):
        """关闭 Animat 大脑（幂等）。"""
        if self._shutdown_done:
            return
        self._shutdown_done = True
        self._running = False

        # 每个清理步骤独立兜底：MQTT 失败不应阻止 Redis 关闭，反之亦然。
        for name, action in (
            ("stream_cortex.stop", self.stream_cortex.stop),
            ("stream_cortex.close", self.stream_cortex.close),
            ("peer_link.close", self.peer_link.close),
            ("save_state", self._save_state),
            ("nervous.stop", self.nervous.stop),
            ("memory.close", self.memory.close),
            ("vector_memory.close", self.vector_memory.close),
        ):
            try:
                await action()
            except Exception:
                logger.exception("shutdown step failed: %s", name)

        logger.info("═══ Animat Agent v2 Offline ═══")

    # ── 潜意识循环 ──
    async def _subconscious_loop(self):
        """
        潜意识进程 — 高频运行 (100ms)
        职责简化：只做稳态衰减和传感器同步
        
        StreamCortex 自己管理思维产生节奏，
        潜意识不再负责"决定是否唤醒"。
        """
        logger.info("Subconscious loop v2 started")
        while self._running:
            try:
                tick_start = time.time()
                self._tick_count += 1

                # 1. 同步传感器直通稳态值
                await self._sync_sensor_driven_vitals()

                # 2. 稳态自然衰减
                dt = BrainConfig.SUBCONSCIOUS_TICK_MS / 1000.0
                await self.homeostasis.decay_vitals(dt)

                # 3. 同步驱力水平到 StreamCortex（用于思维频率调节）
                max_drive = self.homeostasis.get_max_drive()
                self.stream_cortex._drive_level = max_drive

                # 4. 周期性状态保存
                if self._tick_count % 100 == 0:
                    await self._save_state()

                # 每 10 分钟做一次遗忘衰减。100ms tick × 6000。
                # 只处理长期未访问的低重要性记忆，计算量 O(n)。
                if self._tick_count % 6000 == 0:
                    try:
                        self.vector_memory.decay()
                    except Exception:
                        logger.debug("vector memory decay failed", exc_info=True)

                # 用户在前端改名/置顶/隐藏后，文件会被原子替换。这里
                # 每 10 秒看一次 mtime，让下一轮思维就能用上新标签，
                # 而不是等 30 分钟的主题重建。
                if self._tick_count % 100 == 0:
                    mtime = self._theme_overrides_mtime_ns()
                    if mtime != self._theme_overrides_mtime:
                        self._theme_overrides_mtime = mtime
                        try:
                            self.memory_themes = MemoryThemeBuilder(
                                self.vector_memory,
                                overrides=self.memory_theme_overrides,
                            ).build()
                            self.stream_cortex.memory_themes = self.memory_themes
                            logger.info("Memory themes updated from overrides: %d", len(self.memory_themes))
                        except Exception:
                            logger.debug("memory theme override refresh failed", exc_info=True)

                # 每 30 分钟重建一次主题。只读记忆，不写回原始条目。
                if self._tick_count % 18000 == 0:
                    try:
                        self.memory_themes = MemoryThemeBuilder(
                            self.vector_memory,
                            overrides=self.memory_theme_overrides,
                        ).build()
                        self.stream_cortex.memory_themes = self.memory_themes
                        logger.info("Memory themes refreshed: %d", len(self.memory_themes))
                    except Exception:
                        logger.debug("memory theme refresh failed", exc_info=True)

                # 控制循环频率
                elapsed = (time.time() - tick_start) * 1000
                sleep_ms = max(0, BrainConfig.SUBCONSCIOUS_TICK_MS - elapsed)
                await asyncio.sleep(sleep_ms / 1000.0)
            except asyncio.CancelledError:
                raise
            except Exception:
                # Redis/MQTT 瞬断不能杀死 100ms 循环；退避一 tick 后继续。
                # supervisor 只负责循环边界，这里是 per-tick 的最后一道防线。
                logger.warning("Subconscious tick failed (will retry)", exc_info=True)
                await asyncio.sleep(BrainConfig.SUBCONSCIOUS_TICK_MS / 1000.0)

    # ── 梦境回放循环 ──
    async def _dream_loop(self):
        """A slow loop that rehearses old memories after genuine silence.

        This is deliberately not part of the 100ms subconscious tick: dreams
        should feel rare. The engine enforces the idle window and cooldown;
        the loop only supplies the current wall-clock and idle duration.
        """
        logger.info(
            "Dream replay loop started (idle>=%.0fs, cooldown>=%.0fs)",
            self.dream_engine.idle_sec,
            self.dream_engine.cooldown_sec,
        )
        while self._running:
            await asyncio.sleep(30.0)
            if not self._running:
                return
            try:
                if self.stream_cortex._pending_external_text:
                    continue
                now = time.time()
                idle = max(0.0, now - self.stream_cortex.last_external_at)
                dream = self.dream_engine.maybe_replay(
                    self.vector_memory,
                    idle_sec=idle,
                    now=now,
                )
                if dream is None:
                    continue
                self.stream_cortex.schedule_dream(dream)
                try:
                    await self.nervous.fire(Topic.CORTEX_DREAM, dream.to_dict(), qos=0)
                except Exception:
                    logger.debug("Dream broadcast failed", exc_info=True)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.warning("Dream replay tick failed (will retry)", exc_info=True)

    # ── 心跳循环 ──
    async def _heartbeat_loop(self):
        """心跳 — 广播完整内部状态（稳态 / 情感 / 记忆 / 意识流统计）

        一次性把所有可观测的内部状态打包到 animat/state，
        调试端（网页/模拟器）订阅后就能实时监控 Animat 的"身心"。
        """
        logger.info("Heartbeat loop v2 started")
        while self._running:
            # 意识流看门狗：LLM 调用是阻塞的，一旦卡住，进程看起来还活着
            # （CPU 在烧、显存占着）却不再产生任何思维，从外部完全无法区分
            # "安静地思考"和"已经死了"。这里用推理完成时间戳做判断，
            # 超过阈值就明确告警，并写进 state 让监控台能显示出来。
            self._check_cortex_stall()

            # 状态广播属于"尽力而为"的遥测：任何一步失败都不应终止整个
            # 心跳循环。此前没有 try/except，一次异常就让 state 永久停播，
            # 前端表现为"左侧一直未连接，右侧独白照常刷新"。
            try:
                # ── 稳态五大指标 ──
                vitals = {
                    v.value: round(self.homeostasis._vitals[v], 1)
                    for v in Vital
                }

                # ── 情感（主导 + 次导 + 强度 + 原因）──
                dominant = self.homeostasis.get_dominant_emotion()
                all_emotions = getattr(self.homeostasis, "_active_emotions", []) or []
                emotion_payload = {
                    "dominant": dominant.circuit.value if dominant else "SEEKING",
                    "intensity": round(dominant.intensity, 2) if dominant else 0.0,
                    "cause": dominant.cause if dominant else "",
                    "all": [
                        {"circuit": e.circuit.value, "intensity": round(e.intensity, 2),
                         "cause": e.cause}
                        for e in all_emotions
                    ],
                }

                # ── 意识流统计 ──
                stats = self.stream_cortex.stats()

                # ── 记忆摘要 ──
                try:
                    self_info = await self.memory.recall_semantic("self_info") or {}
                except Exception:
                    self_info = {}
                recent_conv = self.stream_cortex._conversation_history[-6:]

                # ── 打包广播 ──
                await self.nervous.fire("animat/state", {
                    "tick": self._tick_count,
                    "viability": vitals[Vital.VIABILITY.value],
                    "vitals": vitals,
                    "emotion": emotion_payload,
                    "drive_level": self.stream_cortex._drive_level,
                    "thoughts": stats["thoughts_total"],
                    "activations": stats["activations"],
                    "activation_rate_pct": stats["activation_rate_pct"],
                    "thoughts_per_min": stats["thoughts_per_min"],
                    "conversation_history": recent_conv,
                    "self_info": self_info,
                    # 附近的其他数字生命体：只给展示层，不参与工具权限。
                    "peers": self.peer_link.stats(),
                    # 意识流健康度：网页可据此显示"思考中 Ns"或"停滞"
                    "cortex": {
                        "alive": not self._cortex_stalled,
                        "since_last_think_sec": round(
                            time.time() - self.stream_cortex._last_alive_at, 1
                        ),
                    },
                    "timestamp": time.time(),
                })
            except Exception:
                logger.warning("heartbeat broadcast failed (will retry)", exc_info=True)

            await asyncio.sleep(1.0)

    # ── 意识流看门狗 ──
    CORTEX_STALL_SEC = 120.0     # 超过这个时长没有完成任何推理，视为停滞

    def _check_cortex_stall(self):
        """检查意识流是否停滞。

        阈值取 120 秒：正常一轮自发思维最长约 20-30 秒（512 token 预算 +
        排队），留出四倍余量，避免把"正在写一段长独白"误判成卡死。
        卡死期间只告警一次，恢复后再重置，防止每秒刷屏。
        """
        last = getattr(self.stream_cortex, "_last_alive_at", 0.0)
        if not last:
            return

        idle = time.time() - last
        stalled = idle > self.CORTEX_STALL_SEC

        if stalled and not self._cortex_stalled:
            logger.error(
                "⚠ 意识流停滞: 已有 %.0fs 未完成任何推理。进程可能卡在 LLM 调用中。",
                idle,
            )
            self._cortex_stalled = True
        elif not stalled and self._cortex_stalled:
            logger.info("意识流已恢复（停滞 %.0fs 后重新产出）", idle)
            self._cortex_stalled = False

    # ── 传感器同步 ──
    async def _sync_sensor_driven_vitals(self):
        """从 Redis 同步传感器直通稳态值"""
        if self.memory.healthy and self.memory.redis:
            try:
                raw = await self.memory._safe_execute(
                    "sync_vitals",
                    self.memory.redis.hget(RedisKeys.STATE_HOMEOSTASIS, Vital.VIABILITY.value)
                )
                if raw is not None:
                    self.homeostasis._vitals[Vital.VIABILITY] = float(raw)
            except (TypeError, ValueError):
                logger.warning("Invalid sensor-driven viability from Redis", exc_info=True)
            except Exception:
                # 这是 100ms 高频路径，Redis 瞬断不应打断稳态衰减。
                logger.warning("Sensor vitals sync failed", exc_info=True)

    async def _save_state(self):
        """保存当前状态到 Redis（Redis 不在线时静默跳过）。"""
        if self.memory.redis is None:
            return
        vitals = {v.value: val for v, val in self.homeostasis._vitals.items()}
        try:
            await self.memory.save_state(RedisKeys.STATE_HOMEOSTASIS, vitals)
        except Exception:
            logger.warning("State save failed", exc_info=True)

    async def _restore_state(self):
        """从 Redis 恢复状态"""
        state = await self.memory.load_state(RedisKeys.STATE_HOMEOSTASIS)
        if state:
            for vital_name, value in state.items():
                try:
                    vital = Vital(vital_name)
                    self.homeostasis._vitals[vital] = float(value)
                except (ValueError, TypeError):
                    pass
            logger.info(f"State restored: {self.homeostasis._vitals}")
