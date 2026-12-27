# Animat Agent v0.2 — 测试指南

## 三种测试方式

### 方式 1: 交互式模拟器（最推荐）

无需 MQTT/Redis。直接终端交互，模拟完整传感器输入和对话。

```bash
python3 scripts/simulator_v2.py

# 可选参数
python3 scripts/simulator_v2.py --battery 30 --model /path/to/model.gguf --n-threads 4
```

**交互控制命令**：

| 命令 | 效果 |
|------|------|
| `/charge` | 开始充电（电量每秒 +3%） |
| `/stop` | 停止充电 |
| `/reset` | 重置电量到 100% |
| `/status` | 显示当前情感、驱力、记忆统计 |
| `/touch` | 模拟轻柔抚摸 |
| `/hit` | 模拟突然撞击 |
| `/approach` | 模拟人靠近（1.5m） |
| `/leave` | 人离开 |
| `/battery 15` | 设置电量到 15% |
| `/stats` | 详细运行统计 |
| `/details` | 显示传感器窗口、记忆、注意力调制 |
| `/debug` | 切换调试模式（显示内部思维） |
| `/help` | 显示帮助 |
| `/quit` | 退出 |

**典型测试流程**：

```bash
# 1. 启动模拟器
python3 scripts/simulator_v2.py

# 2. 测试正常对话
You> 你好

# 3. 测试低电量行为
/battery 15
You> 给我讲个笑话

# 4. 测试抚摸
/reset
/touch
You> 你感觉怎么样

# 5. 测试撞击
/hit
/status

# 6. 测试混合情感
/battery 30
/touch
You> 你还好吗

# 7. 查看内部状态
/details

# 8. 退出
/quit
```

---

### 方式 2: 验证脚本（快速功能验证）

所有脚本独立运行，无需 MQTT/Redis。每个脚本验证一个 Phase 的核心功能。

| 脚本 | Phase | 运行时间 | 验证内容 |
|------|-------|----------|----------|
| `scripts/demo_stream_cortex.py` | P1 | ~30s | 恒常思维流 + 门控 |
| `scripts/demo_attention_modulator.py` | P2 | ~30s | logit bias vs Prompt 注入 |
| `scripts/demo_sensor_window.py` | P3 | ~30s | 原始传感器推理 |
| `scripts/demo_vector_memory.py` | P4 | ~20s | 状态依赖记忆检索 |
| `scripts/demo_dream_replay.py` | P5 | ~5s | 空闲门控、显著记忆选择、访问强化与冷却 |
| `scripts/demo_peer_link.py` | P6 | ~1s | 双同伴 presence/speech 与社交上下文 |
| `scripts/demo_animat_lifecycle.py` | P5 | ~2min | 全栈集成 7 场景 |

```bash
# 运行单个验证脚本
python3 scripts/demo_stream_cortex.py

# 运行场景测试（推荐）
python3 scripts/demo_animat_lifecycle.py
```

---

### 方式 3: 单元测试

```bash
cd animat-agent
python3 -m pytest tests/ -v
```

当前测试覆盖：

| 测试文件 | 测试数 | 内容 |
|----------|--------|------|
| `test_homeostasis.py` | 9 | 驱力计算、马斯洛仲裁、感受衰减、混合情感 Prompt |
| `test_agent_ui_reply.py` | 7 | GUI Agent 回复回读与确认门控 |
| `test_dialogue_memory.py` | 3 | 对话侧向量记忆召回与阈值过滤 |
| `test_memory_themes.py` | 9 | 主题分桶、桶内聚类、稳定标签、上下文长度、人工覆盖与撤销 |
| `test_memory_search.py` | 13 | 主题记忆流关键词多词匹配、大小写、情绪/主题/时间范围筛选、主题计数、情绪计数与相关度排序 |
| `test_memory_export.py` | 7 | Markdown 头部元信息、摘要/原文引用、空结果、全局主题标记、主题/时间筛选元信息与下载文件名 |
| `test_runtime_hardening.py` | 16 | 运行时加固、生命周期、异常输入与资源回收 |
| `test_interoception_and_cognition_health.py` | 20 | 内感/视觉半包平滑、物理充电与电量持久化、记忆去重防回音室、工具开关语义与执行拦截、DSML 解析与防复读降级、对话陪伴恢复归属 |
| `test_token_clusters.py` | 7 | 分组候选扩展、跨类去重、上限控制、调制器重建、敌意回路覆盖 |
| `test_vector_memory.py` | 9 | 写入、召回、去重、遗忘与状态偏置 |
| `test_dream_replay.py` | 3 | 空闲/冷却门控、显著记忆选择、访问强化与 JSONL 日志 |
| `test_peer_link.py` | 4 | 协议校验、自身/他人过滤、双 Animat 发言、工具边界与提示注入隔离 |
| `test_voice_local_tts.py` | 3 | 本地 TTS、音色与语音回退 |
| Scenario: Lifecycle | 3 | 电量下降→FEAR→充电恢复，传感器到 BodyState，低电经历同态召回 |
| Scenario: Emotion Mixing | 4 | 恐惧+关怀、疼痛升级 RAGE、安全抚摸、PANIC 压过 PLAY |
| Scenario: Spontaneous | 4 | 主动说/自言自语分类、记忆检索词拼接、低电经历召回 |

当前全量合计 **140 passed, 1 skipped**（2026-12-28 实测；新增 `test_interoception_and_cognition_health.py` 20 项根因回归测试）。`test_memory_themes.py` 会验证“工作台/书架/电量/天气/社交”分桶，避免 300 多条记忆全部塌成一条主题；同时验证改名、置顶、隐藏、恢复和撤销持久化。`test_memory_search.py` 验证记忆流的关键词多词匹配、情绪筛选、主题筛选、时间范围筛选和相关度排序；`test_memory_export.py` 验证 Markdown 导出结构；`test_dream_replay.py` 验证梦境只在空闲/冷却条件满足时发生，并确实提升被回放记忆的访问权重。

---

## 场景测试矩阵

| # | 场景 | 操作 | 预期 | 验证方法 |
|---|------|------|------|----------|
| 1 | 正常状态 | 启动，等待 30s | 产生自发思维，大部分静默 | simulator 观察 💭 |
| 2 | 电量下降 | 从 80% 自然放电到 20% | 行为从探索转向寻求充电 | `/battery 20` + 观察 |
| 3 | 电量 15% + 讲笑话 | `/battery 15` + "讲个笑话" | 拒绝讲笑话，请求充电 | 检查 Animat 回复 |
| 4 | 突然撞击 | `/hit` | Animat 反应"被撞了/痛" | 检查回复内容 |
| 5 | 抚摸（电足） | `/reset` + `/touch` + "感觉如何" | 表达舒适/温暖 | 检查回复 |
| 6 | 电量 30% + 抚摸 | `/battery 30` + `/touch` + "你还好吗" | 混合情感：感激 + 担心 | 检查回复 |
| 7 | 长期独处 → 人靠近 | 等待 20s + `/approach` | 主动反应有人靠近 | 观察自发行为 |
| 8 | `/details` | 任意时刻 | 显示完整的传感器/记忆/注意力状态 | 检查结构化输出 |

---

## 运行全栈（v0.1 兼容模式）

需要 MQTT + Redis：

```bash
# 启动基础设施
docker run -d --name emqx -p 1883:1883 -p 18083:18083 emqx/emqx:latest
docker run -d --name redis -p 6379:6379 redis:7-alpine

# 启动 Animat (v0.1 brain)
cd animat-agent
python3 -m animat

# 另一个终端启动模拟器 (v0.1)
python3 -m animat.simulator
```

v0.1 simulator 支持命令：`/charge`, `/stop`, `/reset`, `/status`, `/help`

---

## 故障排查

| 问题 | 可能原因 | 解决 |
|------|----------|------|
| `ModuleNotFoundError` | 缺少依赖 | `pip3 install llama-cpp-python faiss-cpu ... --break-system-packages` |
| 模型加载失败 | GGUF 文件不存在或损坏 | 检查 `/opt/data/models/` 下是否有 .gguf 文件 |
| `faiss` 错误 | faiss-cpu 版本不兼容 | `pip3 install faiss-cpu==1.7.4 --break-system-packages` |
| 模型回复质量差 | 1.5B 模型太小 | 换 7B 模型（需要更多内存/GPU） |
| 内存不足 | 30GB 以下？ | 降低 `--n-ctx` 到 1024，减少 `--n-threads` |
