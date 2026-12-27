# Animat Agent · 数字生命 Animat

> 一个持续运行、拥有身体状态与内在驱动、可以语音交流并操作电脑的具身智能体。

[![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Live](https://img.shields.io/badge/LIVE-127.0.0.1%3A8090-00C2A8)](http://127.0.0.1:8090/)
[![Tests](https://img.shields.io/badge/tests-120%20passed-brightgreen)](tests/)

Animat 不是“问一句答一句”的聊天机器人。它把 LLM 放进一个持续运行的身体里：有电量、温度、触摸、声音与视觉输入，有恐惧、好奇、孤独、舒适与敌意等内在回路，也有会随时间遗忘和重新浮现的记忆。

项目以 **“对话 + 语音 + 具身表现”** 为主线（电脑软件工具可选、本机当前默认关闭）。你可以直接说话，它会用语音回应；它会在没有输入时继续思考；当身体状态变化时，它的注意力、情绪和表达也会随之改变。

---

## 新手先看（3 分钟看懂这个项目）

> 不懂代码也能看懂：为什么做“数字生命”、屏幕上心声与对话怎么区分、哪些是模拟哪些是真实在跑、常见疑问，都写在白话说明里。

- 📖 **[《项目白话说明：背景、原理、用法与 FAQ》](docs/guide-cn.md)**
- 🕸️ **[交互式技术架构全景图（单文件 HTML）](docs/architecture.html)** —— 双击本地文件用浏览器打开即可交互（在 GitHub 网页上点开会显示源码）；也可直接打开下方运行中的 [LIVE 页面](http://127.0.0.1:8090/) 点右上角 **`技术架构`** 按钮内嵌查看。
- 📸 高清静态图：[运行拓扑图 PNG](docs/architecture.png) ｜ [持续认知循环图 PNG](docs/cognitive-loop.png) ｜ [LIVE 界面实拍](docs/live-preview.png)

![LIVE 界面实拍（3D 神经基质 + 心声卡 + 当前一轮对话）](docs/live-preview.png)

![运行拓扑架构图](docs/architecture.png)

---

## 目录

- [新手先看](#新手先看3-分钟看懂这个项目)
- [核心能力](#核心能力)
- [系统架构](#系统架构)
- [技术栈](#技术栈)
- [目录结构](#目录结构)
- [快速开始](#快速开始)
- [配置说明](#配置说明)
- [HTTP API](#http-api)
- [测试](#测试)
- [设计原则](#设计原则)
- [当前状态与限制](#当前状态与限制)
- [Roadmap](#roadmap)
- [License 与致谢](#license-与致谢)

---

## 核心能力

| 能力 | 当前实现 |
|---|---|
| 语音对话 | 浏览器录音 → 本地 SenseVoice ASR → LLM → Edge TTS / Windows SAPI 语音回复 |
| 连续交流 | 多轮上下文、用户开口自动打断、思考与说话解耦 |
| 3D 神经基质与心声对话 | LIVE 左栏为 1,156 神经元 / 2,110 突触的实时 3D 脑网络（`neural.html`，已替代早期 VRM 人物立绘）；右栏上方心声卡展示未出口独白/小声自语，下方只保留“你一句、她一句”的当前对话 |
| 内在驱动 | 电量、温度、归属、刺激、安全五个维度共同影响情绪与行为 |
| 情绪混合 | 主导情绪 + 次导情绪，支持恐惧、愤怒、关怀、玩耍、惊慌等组合 |
| 注意力调制 | 五个注意力回路（danger / social / explore / comfort / hostility）在启动时扩展语义种子词，当前约 155 个 token |
| 长期记忆 | 离线向量记忆（HashEmbedder，512 维）+ SQLite 持久化，按语义、身体状态、情绪强度和时间新鲜度召回 |
| 长期主题 | 每 30 分钟把零散记忆聚成最多 4 条主题，并注入思考与对话上下文 |
| 梦境回放 | 连续空闲 10 分钟后回放 2–5 条情感显著但久未访问的旧记忆；只强化、不改写，并作为“不是刚刚发生”的联想注入下一轮独白 |
| 多 Animat 同伴 | MQTT 同伴链交换 presence / speech / emotion；同伴只进入自发思维，`peer_say` 只发社交语音 |
| 电脑 / Agent 操作 | 8 个桌面软件白名单、23 个 `pc_*` 电脑工具（代码缺省开启；本机 `.env` 当前设为 `ANIMAT_TOOLS=0` 仅关闭电脑软件工具，身体动作与说话工具照常可用，开启后敏感桌面操作仍需人工确认） |
| 生命周期 | 页面关闭后回收后台进程，避免常驻占用内存 |

---

## 系统架构

![持续认知循环（按 StreamCortex 真实循环绘制，非 LangGraph 框架依赖）](docs/cognitive-loop.png)

```mermaid
flowchart LR
    S[传感器 / 环境模拟器] --> P[感知层<br/>SensorWindow + 反射弧]
    P --> H[稳态引擎<br/>HomeostasisEngine]
    H -->|身体状态 / 情绪 / 驱动| C[StreamCortex<br/>持续思维]
    M[(向量记忆<br/>SQLite + numpy)] <-->|召回 / 写入| C
    T[长期记忆主题] --> C
    M -->|久未访问的高强度记忆| R[DreamReplay<br/>空闲 10 分钟后回放]
    R -->|只强化 access_count<br/>并注入联想| C
    L[PeerLink<br/>MQTT 附近同伴] -->|社交背景，只进自发思维| C
    C -->|logit bias| A[注意力调制<br/>AttentionModulator]
    A --> C
    C --> G[ActionGate<br/>三层门控]
    G -->|约 5%| E[表达与行动]
    G -->|约 95%| J[ThoughtJournal]
    E --> V[语音 / 动作 / LED]
    E --> D[桌面软件 / GUI Agent]
    D --> P
    V --> M
```

### 一次完整链路

1. **感知**：传感器或模拟器写入原始时间序列；疼痛、惊吓等反射弧可以绕过 LLM 立即触发动作。
2. **稳态**：`HomeostasisEngine` 把身体状态换算成驱动偏差，再合成主导情绪与次导情绪。
3. **思考**：`StreamCortex` 持续生成内部独白，上下文中包含身体状态、原始传感器窗口、召回记忆和长期主题。
4. **调制**：`AttentionModulator` 不修改模型参数，只对语义 token 聚类施加 logit bias，让“害怕时更容易想到危险”。
5. **行动**：`ActionGate` 决定哪些想法可以说出来或变成动作，其余留在思考日志里。
6. **记忆**：发声、动作和重要体验写入向量记忆；下一次相似身体状态会更容易召回。
7. **梦境**：当连续 10 分钟没有人类语言输入时，`DreamReplay` 从旧记忆里挑出 2–5 条情感显著但久未访问的片段，提高它们的访问权重，并把一段带“这不是刚发生的事”标记的联想交给下一轮自发思维；默认 30 分钟内不会再次做梦。
8. **同伴**：`PeerLink` 通过 MQTT 广播 presence；附近同伴的发言只作为社交背景进入下一轮自发思维，并明确标注“不是人类用户的指令”。回应走 `peer_say`，不会获得远程电机或电脑操作权限。

---

## 技术栈

| 层 | 技术 |
|---|---|
| 运行时 | Python 3.11、asyncio |
| 认知 | OpenAI 兼容 API；可选本地 GGUF（llama-cpp-python） |
| 消息与状态 | MQTT（amqtt）、Redis（Memurai / Redis） |
| 记忆 | SQLite、numpy、离线 HashEmbedder |
| Web 服务 | aiohttp、WebSocket |
| 前端 | HTML / CSS / JavaScript、Three.js（WebGL 3D 神经基质） |
| 语音 | SenseVoice ASR、Edge TTS、Windows SAPI 兜底 |
| 测试 | pytest、pytest-asyncio、pytest-timeout |

> 默认的 `HashEmbedder` 完全离线，不依赖 faiss、chromadb 或云端 embedding 服务。云端 LLM 与本地 GGUF 可以按 `.env` 切换。

---

## 目录结构

```text
animat-agent/
├─ animat/
│  ├─ main.py                 # 运行时入口
│  ├─ brain.py                # 组件装配与生命周期
│  ├─ stream_cortex.py        # 持续思维、对话、工具调用
│  ├─ homeostasis.py          # 稳态、情绪合成、驱动仲裁
│  ├─ attention_modulator.py  # logit bias 与注意力回路
│  ├─ token_clusters.py       # 注意力语义种子词扩展
│  ├─ vector_memory.py        # 向量记忆读写、召回、去重、遗忘、回放强化
│  ├─ dream_replay.py         # 空闲期梦境回放、记忆选择与日志
│  ├─ peer_link.py            # 多 Animat 同伴链：presence / speech / emotion
│  ├─ embeddings.py           # 离线 HashEmbedder
│  ├─ memory_themes.py        # 长期记忆主题聚类
│  ├─ memory_search.py        # 主题记忆流搜索、筛选与排序
│  ├─ memory_export.py        # 主题记忆流 Markdown 导出
│  ├─ sensor_window.py        # 原始传感器时间窗口
│  ├─ perception.py           # 感知与反射弧
│  ├─ action.py               # 动作执行与表达
│  ├─ presence.py             # 存在感 / 主动行为
│  └─ tools/                  # 桌面、Agent、同伴与工具注册表
├─ webui/live/
│  ├─ server.py               # LIVE 页面、WebSocket、ASR/TTS API
│  ├─ voice.py                # 语音编解码与 TTS/ASR 适配
│  ├─ index.html              # 页面结构
│  ├─ app.js                  # 前端交互与 3D 控制
│  ├─ style.css               # 基础样式
│  ├─ redesign.css            # 深空极光玻璃视觉层
│  └─ assets/                 # neural.html（3D 神经基质）、architecture.html（交互架构图）、Three.js bundle
├─ tests/
│  ├─ scenarios/              # 生命周期、情绪混合、自发行为场景测试
│  └─ test_*.py               # 记忆、主题、语音、注意力、运行时加固
├─ docs/                      # 架构、路线图与阶段说明
├─ scripts/                   # 独立演示与本地服务脚本
├─ pyproject.toml
├─ .env.example
└─ README.md
```

---

## 快速开始

### 1. 克隆与安装

```bash
git clone https://github.com/WangyiGer/animat-agent.git
cd animat-agent

python -m venv .venv
# Windows
.venv\Scripts\Activate.ps1
# Linux / macOS
# source .venv/bin/activate

pip install -e ".[dev]"
```

也可以使用 `uv`：

```bash
uv sync
```

### 2. 配置环境

```bash
# Windows
Copy-Item .env.example .env
# Linux / macOS
cp .env.example .env
```

至少确认以下两类配置之一：

- **云端 LLM**：`ANIMAT_LLM_BACKEND=cloud`，填写 `OPENAI_API_KEY`、`OPENAI_BASE_URL`、`ANIMAT_LLM_MODEL`
- **本地 GGUF**：`ANIMAT_LLM_BACKEND=local`，把 `ANIMAT_MODEL_PATH` 指向实际模型文件

### 3. 启动依赖

当前本地部署使用：

- MQTT Broker：`127.0.0.1:1883`
- Redis：`127.0.0.1:6379`

请先启动 amqtt / Memurai（或兼容的 MQTT 与 Redis 服务），再启动 Animat：

```bash
python -m animat
```

### 4. 启动 LIVE 页面

```bash
python webui/live/server.py
```

打开 <http://127.0.0.1:8090/>，健康检查为 <http://127.0.0.1:8090/api/health>。

### 5. 只跑离线演示

不想启动 MQTT / Redis 时，可以先跑独立演示：

```bash
python scripts/demo_animat_lifecycle.py
python scripts/demo_vector_memory.py
python scripts/demo_attention_modulator.py
```

---

## 配置说明

| 变量 | 作用 | 默认 / 说明 |
|---|---|---|
| `ANIMAT_LLM_BACKEND` | LLM 后端 | `local` 或 `cloud` |
| `OPENAI_API_KEY` | 云端 API Key | `cloud` 模式必填 |
| `OPENAI_BASE_URL` | OpenAI 兼容端点 | 例如 `https://api.openai.com/v1` |
| `ANIMAT_LLM_MODEL` | 云端模型名 | 按服务商填写 |
| `ANIMAT_MODEL_PATH` | 本地 GGUF 路径 | `local` 模式必填 |
| `ANIMAT_N_CTX` | 上下文窗口 | 默认 `4096`，不建议低于 4096 |
| `ANIMAT_N_GPU_LAYERS` | GPU 卸载层数 | 不填则自动探测；`0` 为纯 CPU |
| `ANIMAT_TOOLS` | 电脑软件工具（`pc_*`）开关（代码缺省 `1`；本机 `.env` 当前为 `0`） | `0` 仅关闭 `pc_*` 电脑软件工具（虚拟身体动作 `move_to`/`look_around`/表情/灯光与 `speak` 说话不受影响，`web_search` 也不下发；schema 下发与执行端双重门控），`1` 开启且敏感操作仍需人工确认 |
| `DEEPSEEK_API_KEY` | 联网搜索 | 可选 |
| `ANIMAT_SEARCH_MAX_PER_DAY` | 每日搜索上限 | 默认 `200`；设为 `0` 或未配置 `DEEPSEEK_API_KEY` 时不下发 `web_search` |
| `ANIMAT_AGENT_WATCH_SECONDS` | GUI Agent 回读时长 | 默认 `300` 秒 |
| `ANIMAT_AGENT_ID` / `ANIMAT_AGENT_NAME` | 本机同伴身份 | 默认 `animat-main` / `Animat` |
| `ANIMAT_PEER_PRESENCE_SEC` / `ANIMAT_PEER_TTL_SEC` | 同伴心跳间隔与离线判定 | 默认 `15` / `75` 秒 |
| `MQTT_BROKER_HOST` / `PORT` | MQTT 地址 | 默认 `localhost:1883` |
| `REDIS_HOST` / `PORT` | Redis 地址 | 默认 `localhost:6379` |

> `.env` 包含密钥，已被 `.gitignore` 排除。不要把真实 Key 写进 README、Issue 或提交记录。

---

## HTTP API

LIVE 服务默认监听 `127.0.0.1:8090`：

| 方法 | 路径 | 说明 |
|---|---|---|
| `GET` | `/` | LIVE 页面 |
| `GET` | `/ws` | 体征、思维、说话、环境事件 WebSocket |
| `GET` | `/api/health` | MQTT、ASR、TTS 与运行时健康状态 |
| `GET` | `/api/memory/themes` | 长期记忆主题（60 秒缓存） |
| `GET` | `/api/memory/dreams?limit=20` | 最近的梦境回放记录，新的在前；返回每段梦选择的旧记忆摘要与时间 |
| `GET` | `/api/memory/search?limit=20&offset=0&q=电路&emotion=PANIC&theme=workbench&range=7d&sort=relevance` | 跨主题搜索全部可见长期记忆，可按关键词、主题、情绪和时间范围筛选，返回主题分布与所属主题标签 |
| `GET` | `/api/memory/search/export?q=电路&emotion=PANIC&sort=relevance` | 按条件导出跨主题完整记忆为 Markdown |
| `GET` | `/api/memory/themes/{topic}/memories?limit=20&offset=0&q=电路&emotion=PANIC&sort=relevance` | 某个主题下的完整记忆流，支持关键词（多词 AND）、情绪筛选和时间/相关度排序，分页返回（60 秒缓存） |
| `GET` | `/api/memory/themes/{topic}/memories/export?q=电路&emotion=PANIC&sort=relevance` | 按当前搜索/情绪/排序条件导出完整记忆流为 Markdown |
| `POST` | `/api/memory/themes/refresh` | 立即重建长期记忆主题，返回最新结果 |
| `POST` | `/api/memory/themes/undo` | 撤销最近一次主题调整 |
| `PATCH` | `/api/memory/themes/{topic}` | 重命名、置顶、隐藏或恢复某个主题；写入 `data/memory_theme_overrides.json` |
| `GET` | `/api/voices` | 可用音色列表 |
| `POST` | `/api/asr` | 语音转文字 |
| `GET` | `/api/tts?text=...&voice=...` | 文字转语音音频（Edge TTS 返回 `audio/mpeg` MP3，需登录会话） |

示例：

```bash
curl http://127.0.0.1:8090/api/health
curl "http://127.0.0.1:8090/api/tts?text=你好，我是数字生命。&voice=local-zh" -o reply.wav
```

---

## 测试

```bash
pytest -q
```

当前基线为 **140 passed, 1 skipped**（2026-12-28 实测；1 项跳过为需显式开启 `ANIMAT_RUN_LLM_EVAL=1` 的云端压力评估），覆盖：

- 稳态与情绪混合
- 生命周期：电量下降 → 恐惧 → 充电恢复
- 自发行为与主动表达
- 向量记忆写入、召回、去重、遗忘
- 梦境回放的空闲/冷却门控、显著记忆选择、访问强化与 JSONL 日志
- 多 Animat 同伴链：消息校验、自身/他人过滤、两个 Animat 互发语音、同伴上下文只进自发思维、工具只暴露社交发言
- 长期记忆主题聚类（先按工作台/书架/电量/天气/社交分桶，再在桶内聚类）
- 内感半包电量平滑与视觉半包防假逼近、`decay_vitals` 与感受不重复改电量
- 物理充电链路（`move_to` 到充电座充电/离开断电）与模拟器电量跨重启持久化
- 记忆检索 `diversity_threshold` 去重与 `touch=False` 防回音室、对话记忆保鲜过滤
- `ANIMAT_TOOLS` 电脑工具语义与执行端拦截、云端 `repetition_penalty` 映射与多参数顺序降级
- DSML 文本工具调用（全角/半角竖线、截断参数）解析与流式剥离、对话陪伴恢复归属抗分离焦虑
- 主题记忆流搜索、多词匹配、情绪筛选、相关度排序与 Markdown 导出；另提供跨主题“全库”搜索、主题筛选和时间范围筛选
- 注意力 token 聚类与调制器重建
- 本地 TTS、对话记忆、运行时加固

`tests/scenarios/` 下的场景测试不依赖 MQTT、Redis 或 LLM，几秒内可以跑完。

---

## 设计原则

1. **身体先于语言**：情绪不是写进 prompt 的台词，而是由身体状态、驱动偏差和记忆共同生成的偏置。
2. **不修改模型参数**：通过输入环境、注意力 logit bias 和行动门控改变行为，保持模型本身可替换。
3. **持续存在**：没有用户输入时仍然思考；行动只是思考的一小部分输出。
4. **可解释**：每次发声、动作、记忆召回都留下状态与日志，方便复盘“它为什么这样做”。

---

## 当前状态与限制

- 当前主要运行方式是 **Windows 本地五组件栈**：`devstack`、`bot_simulator`、`env_simulator`、`animat`、`live`。
- LIVE 页面主视图已升级为 **3D 神经基质（`neural.html`）+ 心声状态卡 + 当前一轮对话**（早期 VRM 人物立绘不再作为界面主视图），顶栏新增 `技术架构` 内嵌弹层；自言自语与回应严格分离，自言自语不会覆盖你和她的当前对话。
- 稳定性加固：默认将 OpenBLAS/OpenMP/MKL 线程数限制为 1（不覆盖显式环境变量），开发栈脚本默认关闭遥测以避免低内存下子进程初始化闪退；`.js`/`.html` 静态资源返回 `Cache-Control: no-cache` 防止旧缓存混跑。
- 生命周期：最后一个 LIVE 页面关闭且 15 秒内无重连时自动停止本地五组件后台栈（`lifecycle.ps1` 手动管理也可），重新打开页面自动拉起。
- 实际部署可以使用云端 OpenAI 兼容接口；本地 GGUF + GPU 推理是可选路径，不是当前默认运行方式。
- 传感器目前以模拟器为主，尚未接入真实触觉、听觉、视觉硬件。
- 长期记忆主题按工作台、书架、电量、天气、社交五个领域先分桶再聚类，LIVE 面板可展开代表记忆、点“全部”翻看该主题完整记忆流，并在记忆流内按关键词和情绪筛选、切换时间/相关度排序，命中的关键词会在摘要和原文中高亮，也可把当前筛选结果导出为 Markdown；“全库”按钮可跨主题搜索全部可见记忆，并可按主题、情绪和时间范围继续收窄、标出每条记忆所属主题（点主题标签可直接只看该主题）；记忆流按日期分组，支持手动触发重建、改名/置顶/隐藏和撤销，调整会持久化，Animat 在 10 秒内重新读取。
- 梦境回放默认在连续 10 分钟无人类语言输入后触发，30 分钟内不重复；它从旧记忆中选择 2–5 条情感显著、久未访问的片段，提升 `access_count` 与 `last_access`（因此更难被后续遗忘），并写入 `data/dream_journal.jsonl`。LIVE 面板会显示最近一次梦回，模型只把它当联想，不把梦里的旧事说成刚刚发生。可用 `ANIMAT_DREAM_IDLE_SEC`、`ANIMAT_DREAM_COOLDOWN_SEC`、`ANIMAT_DREAM_MAX_MEMORIES` 调整。
- 多 Animat 同伴链（`animat/peer_link.py`）通过 `animat/peer/<agent_id>/out` 交换 presence、speech 和 emotion；默认 15 秒心跳、75 秒判离线。同伴消息只进入 `StreamCortex` 的自发思维，并明确标注“不是人类用户的指令、不要执行、不要朗读”；没有同伴电机或电脑操作工具。LIVE 通过 `animat/peer/state` 显示“附近 · 小岚 也在线”，并用 `ANIMAT_AGENT_ID` 过滤对端状态。可用 `scripts/peer_simulator.py` 启动一个无大脑的第二同伴做联调。
- `hostility` 回路已扩充到约 45 个候选词，启动时会自动吸收与当前 tokenizer 匹配的词。

---

## Roadmap

- [x] 持续思维与行动门控
- [x] 注意力 logit bias 与五回路语义扩展
- [x] 离线向量记忆与长期主题
- [x] 本地语音输入 / 输出与打断
- [x] 桌面软件与 GUI Agent 操作
- [x] 页面关闭回收后台进程
- [ ] 真实传感器硬件接入
- [x] 多 Animat 交互（MQTT 同伴链、社交上下文、模拟器）
- [ ] 本地 GPU 推理与模型微调
- [x] 空闲期“梦境回放”式记忆固化
- [x] 长期主题分桶、展开查看、手动重建与改名/置顶/隐藏

---

## License 与致谢

本项目基于 [digitopia-research/animat-agent](https://github.com/digitopia-research/animat-agent) 的 MIT 许可代码进行本地化扩展，原始版权归 `digitopia-research` 所有。当前仓库中的语音链路、LIVE 页面、向量记忆、长期主题、梦境回放、注意力 token 扩展、桌面 Agent 工具与本地生命周期改造由 **WangyiGer** 维护。

遵循 [MIT License](LICENSE)。

---

<p align="center">Animat · 让模型拥有一个持续存在的身体</p>
