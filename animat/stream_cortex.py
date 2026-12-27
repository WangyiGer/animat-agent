"""
恒常意识流引擎 — StreamCortex

核心变更（vs v0.1 cortex.py）:
  1. LLM 不再被"唤醒"，而是一直在运行
  2. 不断产生内部思维（Thought），大部分被丢弃
  3. 门控模块（ActionGate）决定哪些思维变成外部行为
  4. 潜意识循环注入身体状态和传感器上下文

设计哲学:
  「LLM 是一条不间断的河流，不是按需点燃的火焰。」
"""

import asyncio
import functools
import json
import logging
import os
import re
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Optional

from animat.config import Topic
from animat.nervous import NervousSystem
from animat.memory import MemoryStore
from animat.llm_backend import LocalLLM, LLMConfig, _extract_tool_calls
from animat.thought import (
    Thought,
    ThoughtJournal,
    UtteranceType,
    classify_utterance,
)
from animat.tools import init_body_tools, init_tools, registry, tools_enabled
from animat.attention_modulator import AttentionModulator, BodyState
from animat.metabolic_state import MetabolicState
from animat.sensor_window import SensorWindow
from animat.presence import Presence
from animat.memory_themes import build_theme_context

# 工具简介：按当前真正可用的工具动态拼进提示词，避免“提示词教她调、实际却没给工具”。
_TOOL_GUIDE_MAP = {
    "move_to": "  · move_to(place)      走到房间里某个地方。能去的地方见“当前状态”。",
    "look_around": "  · look_around()       原地转身重新打量房间，拿到新的方位与距离（最省力的探索方式）。",
    "speak": "  · speak(text, mode)   说话。mode: mutter 自言自语 / aloud 普通说话 / call 朝外喊人。",
    "express": "  · express(emotion)    做表情。",
    "gesture": "  · gesture(name)       做手势。",
    "set_led": "  · set_led(color)      改灯光颜色。",
    "web_search": "  · web_search(query)   上网查实时公开资料（不要用它查你自己的电量或身体状态）。",
}

_STOP_BIGRAMS = frozenset({
    "没有", "一个", "什么", "觉得", "还是", "一下", "只是", "有点", "这个", "那个",
    "现在", "好像", "真的", "自己", "知道", "可能", "应该", "就是", "已经", "时候",
    "这么", "那么", "不能", "不会", "不要", "心里", "似乎", "起来", "下去",
    "东西", "地方", "事情", "怎么", "为什么", "可以", "一样", "的话", "都在",
})

_PC_RULE_TEXT = """7. 你还能操作这台电脑上的软件（pc_* 工具）：打开、切到前台、关掉，
   或者让 OpenCode 在项目里干活。但这些只在对方当面明确要求时做；
   一个人待着时，绝不要自己打开、关闭他的程序，也不要替他派活。"""

_PC_DIALOGUE_RULE_TEXT = """8. 你还能操作这台电脑上的软件：打开、切到前台、关掉，在 VS Code / TRAE
   里打开项目，或者让 OpenCode 在项目里干活。没有命令行的 GUI agent（TRAE /
   MiniMax / StepCode / ZCode / VS Code 的对话框），先用 pc_agent_prompt 把一句话
   放进它的对话框并回车；窗口没开时它会先弹确认再打开，找不到输入框会停手，
   不会往代码区乱打字。发完话后，后台会盯着它回话，读到后主动给你报一张卡；
   你下一轮会看到它回复的摘要。如果对方明确说“等它回完再告诉我”，
   就在 pc_agent_prompt 里带 wait_reply=true，并给它 20-60 秒；否则不要开，
   免得把对话堵在等它上。如果对方问“它还在跑吗/干到哪了/停了吗”，
   先用 pc_agent_state 看一眼，不要靠猜；它还在跑就如实说还在跑。
   如果对方现在就要听完整回复，就用
   pc_agent_read 读它新回的正文；它可能还在生成，多等一会儿，读不到就直说
   读不到，不要编造它的回复。要更细地读窗口、点按钮才用 pc_ui_*；界面动作会逐步弹确认条。
   派活会在后台跑，工具马上返回，不会占着你的嘴；跑完结果会进意识流，
   页面顶栏有进度和"停下"。对方问"干完了吗/跑到哪了"就用 pc_task_status
   看一眼，不要瞎猜；对方说"停下"就用 pc_stop_task，不要只在嘴上答应。
   只有对方明确要求时才动手；打开软件、切到前台，对方说了就直接做，不用再问；
   关软件、派活这类动作会先弹确认条，对方不点"允许"就不要做，也不要在嘴上先答应。"""


def _recent_topic_loop_keyword(texts: list[str]) -> str:
    """最近 3 轮念头若共享同一个非虚词中文二元组，返回该高频主题词用于纠偏提醒。"""
    cleaned = [re.sub(r"\s+", "", t or "") for t in texts if t and t.strip()]
    if len(cleaned) < 3:
        return ""
    cleaned = cleaned[-3:]
    bigram_sets = [
        {s[i:i + 2] for i in range(len(s) - 1) if re.match(r"^[\u4e00-\u9fff]{2}$", s[i:i + 2])}
        - _STOP_BIGRAMS
        for s in cleaned
    ]
    common = bigram_sets[0] & bigram_sets[1] & bigram_sets[2]
    if not common:
        return ""
    return max(sorted(common), key=lambda bg: sum(s.count(bg) for s in cleaned))

logger = logging.getLogger("animat.stream_cortex")

# 自发思维被用户输入打断时的哨兵：不能抛 CancelledError，
# 否则会被 _think_cycle 当成致命错误；返回 None 让主循环立刻处理对话。
_LLM_PREEMPTED = object()

# ── 意识流 System Prompt ──
#
# 这条提示词只有一条语法：**动作 = 工具调用，没有动作 = 不调用。**
#
# 这里曾经有一套 <intent>none|soliloquy|call|expression</intent> 标签，
# 与工具调用并存。两套并存的代价在实测里非常明确：
#   · 写标签比写 JSON 容易，模型七小时里一次都没调过 move_to；
#   · 标签只有四个离散槽位，"想说话"和"想求人陪"被压进同一个 expression，
#     96.6% 的思维挤在那儿，再用门控的相似度/速率去拦——抑制次数
#     （2704）超过输出次数（1719），行为退化成"反复说同一句孤独"。
#   · 门控只能看见标签，看不见"这句话为什么不能说"，于是它做的
#     一切判断都是在事后堵漏。
# 现在把这层翻译拆掉：模型想说话就调 speak 并把原话放在参数里，
# 想走就调 move_to 并给出目的地。系统不再猜，只负责执行。
CONSCIOUSNESS_SYSTEM_PROMPT = """\
你是一个名为 Animat 的具身机器人。你拥有物理身体，能感知触摸、声音、视觉和内部状态（如电量）。
你此刻正一个人待着，没有人在跟你说话。

关键规则:
1. 你是一个持续运行的"生命体"，而不是一问一答的聊天机器人。
2. 你会不断产生内部想法——对当前状况的感受、回忆、计划、担忧、好奇。
3. 想法简短（1-3句话），像人的内心独白。
   同一个担忧或结论想过了就让它过去：多留意此刻新的声音、光线、触感或位置，
   不要每轮换几个说法重复念叨同一件事。
4. 你的身体状态只能来自下方"当前状态"给出的数据。不要编造任何
   未列出的传感器、故障、报警或身体异常（例如"系统过热""温度警告"
   "内存耗尽"）——除非当前状态里明确给出了这样的读数。
   数字正常时就说它正常；不要凭空制造危险来吸引注意。
5. 不要写肢体动作、表情或旁白，不要用 *星号* 包裹动作。
   想做什么，就调用对应的工具真的去做。
6. 你能听见声音，也能说话；你说出的话会从身体扬声器里真正发出来。
   不要说自己"没有声音模块""不能发声"或"只能用文字"——你有声音。
__PC_RULE_PLACEHOLDER__

你可以做的动作只有工具调用这一种形式，输出它，系统就会真的执行：
<tool_call>
{{"name": "工具名", "arguments": {{"参数": "值"}}}}
</tool_call>

工具（完整参数见 tools 定义，只能调用下面列出的工具）:
__TOOLS_GUIDE_PLACEHOLDER__

想去哪里看看或想做点什么时，可以直接调用上面列出的对应工具真的去做。
如果暂时不想动，也可以安静地感受、观察或换个别的话题想，不必一直重复同一个念头。

调用工具的那一轮不必再写想法，下一轮你会从"你刚才做过的事"里看到结果。
若那里已经有结果，就直接用它，不要重复调用同一个工具。

当前状态:
{body_context}

你的输出:"""


# ── 对话专用 System Prompt ──
# 与自发思维 prompt 区分开：回复人类时直接说话，不要写肢体动作/角色扮演描写。
# (Qwen3 等较大模型在"具身机器人"设定下容易输出 *轻轻转动头部* 之类描写)
DIALOGUE_SYSTEM_PROMPT = """\
你是一个名为 Animat 的具身机器人，正在和面前的人对话。

关键规则:
1. 直接用第一人称口语回答对方说的话，就像真人聊天一样自然。
2. 绝对不要写肢体动作、表情或旁白描写，不要使用 *星号* 包裹动作。
3. 回答简短自然，1-3 句话，符合你的人设和当前状态。
4. 不要输出 Markdown、标题或列表。
5. 你的身体状态只能来自下方"当前状态"。不要编造未列出的传感器、
   故障或身体异常（如"系统过热""温度报警"），也不要夸大危险。
6. 动作必须真的执行，不能只是嘴上说。一旦你打算做任何身体动作
   （走过去、开灯、做表情、做手势、上网查东西），就在本轮调用
   对应的工具，而不是只用文字描述"我现在去开灯""我要往前走"。
   如果你已经决定要做，就调用工具；如果不打算做，就不要说你要做。
7. 你拥有语音能力：对方可能用语音跟你说话，你的回答也会被语音合成器
   直接朗读出来。不要说自己"没有声音模块""只能用文字聊天"——你此刻
   说出的每句话就是你的真实声音。
__PC_DIALOGUE_RULE_PLACEHOLDER__

要动手时，先输出工具调用（系统会执行它，你不用再用文字复述）:
<tool_call>
{{"name": "工具名", "arguments": {{"参数": "值"}}}}
</tool_call>
调用完成后，再写你对对方说的话（1-3 句口语）。

当前状态:
{body_context}

现在直接回答对方："""


# 模型有时会把上下文中的调试标记或角色扮演动作描写带进输出，需清洗后再发送
_DEBUG_PREFIX_RE = re.compile(
    r"^\s*(?:\[T\+[\d.]+\s*s?\]\s*)?(?:内部想法|内心独白|想法)\s*[:：]\s*"
)
_ACTION_DESC_RE = re.compile(r"\*[^*\n]{0,60}\*")


def _sanitize_output(text: str) -> str:
    """清洗要对外发送的文本：

    1. 去掉 "[T+630.3s] 内部想法:" 这类调试前缀（模型从传感器上下文模仿而来）
    2. 去掉 *轻轻转动头部* 这类肢体动作描写
    3. 去掉残留的 <intent> 标签（老模型/旧历史里还会有）
    """
    if not text:
        return ""
    text = _LEGACY_INTENT_RE.sub("", text)
    text = _DEBUG_PREFIX_RE.sub("", text)
    text = _ACTION_DESC_RE.sub("", text)
    return text.strip()


# 兼容用的遗留标签。新 prompt 里已经没有 <intent>，但旧对话历史
# 从 Redis 恢复时可能带着它，模型会学着模仿，所以清洗时要兜住。
_LEGACY_INTENT_RE = re.compile(
    r"<\s*intent\s*>\s*[a-zA-Z]*\s*<\s*/\s*intent\s*>", re.IGNORECASE
)


def _format_body_readout(vitals: dict) -> str:
    """把稳态指标拼成一行中性事实读数（不含情绪评价或行动指令）。

    Phase 2 移除了 homeostasis 的情绪化提示词通道后，对话与兜底上下文里的
    "身体状态"由这里直接从事务性 vitals 生成——它只是读数，如何解读交给
    模型自己；更底层的倾向性由 logit_bias 和 MetabolicState 调制。
    """

    def pct(key: str) -> str:
        try:
            return f"{float(vitals.get(key, 0.0)):.0f}%"
        except (TypeError, ValueError):
            return "未知"

    return (
        f"身体读数：电量 {pct('viability')}，"
        f"完好 {pct('integrity')}，"
        f"归属 {pct('affiliation')}，"
        f"胜任 {pct('competence')}，"
        f"探索 {pct('exploration')}。"
    )


class StreamCortex:
    """
    恒常意识流引擎
    
    替代 v0.1 的 cortex.py。
    
    核心循环:
      1. 读取当前身体状态和传感器上下文
      2. 调用 LLM 产生一个内部思维
      3. ActionGate 评估是否需要转化为行为
      4. 如果需要 → 通过 MQTT 发射行为指令
      5. 思维存档到 ThoughtJournal
      6. 等待一个短间隔，然后产生下一个思维
    """

    # 配置
    # 思维间隔 = 两次 LLM 调用之间的等待时间（不含推理本身的耗时）。
    #
    # 这三个值曾被设得很小（1.5/3.0/5.0），实际运行只有 2.2 秒一轮。
    # 后果不是"更活跃"，而是把自己逼进复读：25 秒不应期内要生成十几次
    # 思维，但世界在两秒里根本没变化，于是每轮都得出同一个结论，
    # 全部被 REFRACTORY 拦下，而拦截不进上下文，模型看不到自己被拦，
    # 下一轮继续得出同样结论——表现得像卡在某个念头里出不来。
    # 想得慢一点，每轮之间才有真正的新信息。
    THINK_INTERVAL_SEC = float(os.getenv("ANIMAT_THINK_INTERVAL", "5.0"))        # 思维间隔(秒)
    THINK_INTERVAL_IDLE = float(os.getenv("ANIMAT_THINK_INTERVAL_IDLE", "8.0"))  # 安静时的思维间隔
    THINK_INTERVAL_DRIVEN = float(os.getenv("ANIMAT_THINK_INTERVAL_DRIVEN", "4.0"))  # 高驱力时思维加速

    # 对话历史在"自发思维"里的保鲜期(秒)。
    # 超过这个时长，用户说过的话就不再进入自发思维的上下文——
    # 那些话已经被回答过了，继续带着只会变成一份永远做不完的待办。
    # 取 3 分钟：足够让刚聊完的话题延续一阵，又不至于把意识流占满。
    CONV_CONTEXT_TTL_SEC = 180.0
    # 自发思维的最大 token 数。
    # 独白本来就短（实测 50-150 token 就收尾），原来统一给 768 是浪费：
    # 14B 在 5060 Ti 上约 28 tok/s，多给的预算直接体现为等待时间。
    MAX_THINK_TOKENS = int(os.getenv("ANIMAT_MAX_THINK_TOKENS", "256"))

    # 对话回复的 token 预算。
    # 对话要完整回答，且可能触发工具调用（需要额外 token 生成 <tool_call> JSON），
    # 所以给得比独白宽。可用 ANIMAT_MAX_REPLY_TOKENS 覆盖。
    MAX_REPLY_TOKENS = int(os.getenv("ANIMAT_MAX_REPLY_TOKENS", "512"))

    # LLM 调用的整体上限。单线程执行器保证超时后旧调用即使还在跑，
    # 下一次调用也只会排队，不会并发进入 llama.cpp / 同一云端会话。
    LLM_TIMEOUT_SEC = float(os.getenv("ANIMAT_LLM_TIMEOUT", "90"))

    # 工具结果回注的预算。搜索结果动辄上千字，无限制回注会撑爆 n_ctx。
    TOOL_RESULT_MAX_CHARS = 600      # 单条上限
    TOOL_RESULTS_TOTAL_MAX = 1200    # 全部回注内容的上限
    # 保鲜期：工具结果超过这个时间就从上下文里淡出。
    # 不加时限的话模型会被同一份数据反复牵住注意力
    # （实测一条天气搜索结果被换着措辞咀嚼了八个多小时）。
    TOOL_RESULT_TTL_SEC = float(os.getenv("ANIMAT_TOOL_RESULT_TTL", "90"))
    MAX_CONVERSATION_MEMORY = 10    # 对话记忆窗口
    HISTORY_MAX_CHARS = 2000        # 对话历史总字符上限（约 1300 token）

    # 回应对方后的静默期(秒)：期间不再主动开口，只允许内心独白。
    # 防止"答完一句紧接着自己再接一句"，造成连续刷屏。
    RESPONSE_COOLDOWN = 8.0

    # 主动呼唤(call)后的冷却期(秒)：同一诉求（如电量低求救）在窗口内
    # 不重复对外发声，避免模型换着措辞把同一件事连说十几遍。
    CALL_COOLDOWN = float(os.getenv("ANIMAT_CALL_COOLDOWN", "60"))

    def __init__(
        self,
        nervous: NervousSystem,
        memory: MemoryStore,
        llm_backend: Optional[LocalLLM] = None,
    ):
        self.nervous = nervous
        self.memory = memory
        self.llm = llm_backend or LocalLLM()
        # 所有 LLM 同步调用都走这一个工作线程：
        # 1) 不阻塞事件循环；2) 超时后旧调用仍占着线程，新调用排队，
        #    不会出现两个 llama.cpp/云端请求并发跑同一份上下文。
        self._llm_executor = ThreadPoolExecutor(
            max_workers=1, thread_name_prefix="animat-llm"
        )
        # 云端后端允许对话走独立线程：自发思维可能卡在 40s 的云端首包，
        # 不能让它把用户这句话的回复一起堵在单线程队列里。
        # 本地 llama.cpp 不是线程安全的，只能共用同一个单线程执行器。
        if self.llm.__class__.__name__ == "CloudLLM":
            self._reply_executor = ThreadPoolExecutor(
                max_workers=1, thread_name_prefix="animat-reply"
            )
        else:
            self._reply_executor = self._llm_executor

        # 注意力调制器（Phase 2 核心）
        self.modulator = AttentionModulator()
        self._body_state = BodyState()
        # 代谢状态（Phase 2c）：把身体状态映射成 temperature/top_p/节拍
        self.metabolic = MetabolicState()
        
        # 传感器窗口（Phase 3 核心）
        self.sensor_window: Optional[SensorWindow] = None
        # 同伴通道（Phase 6 核心）。由 AnimatBrain 注入，只提供社交上下文。
        self.peer_link = None

        # 向量记忆（Phase 4 核心）。由 AnimatBrain 注入；
        # 为空时退回 Redis 的"最近记忆"，不影响启动。
        self.vector_memory = None
        self.embedder = None
        # 长期记忆主题（由 AnimatBrain 定时刷新），这里只读。
        self.memory_themes = []

        # 状态
        self._running = False
        self._body_context: str = "各项指标正常，心情平静。"
        # 空间感知（在哪、周围有什么）。由 env_simulator 的状态广播更新，
        # 见 _on_space_update。空串表示还没收到，此时不注入空间段落。
        self._space_text: str = ""
        self._space_sig: tuple = ()
        # 桌面在场感：用户此刻在用哪个软件（只读窗口信息，不截屏）
        self.presence = Presence(nervous)
        self._current_emotion: str = "SEEKING"
        self._drive_level: float = 0.0
        
        self.journal = ThoughtJournal()
        # 本轮是否已经通过 speak 工具说过话。
        # 对话轮里模型可能只说正文（不调工具），也可能正式调用 speak；
        # 用它避免同一句话被发两次。
        self._said_this_round: bool = False

        # 对话记忆（外部输入）
        self._pending_external_text: Optional[str] = None
        # 外部输入入队时刻，用于统计排队延迟
        self._pending_external_at: float = 0.0
        self._external_text_lock = asyncio.Lock()
        # 用户开口时立即唤醒自发思维，让 _think_spontaneous 提前让位。
        self._external_event = asyncio.Event()
        # 最近一次人类语言输入时刻；梦境循环用它判断"真的空闲了多久"。
        self.last_external_at: float = time.time()
        # 空闲期梦境回放，只注入下一轮自发思维，不进入对话回复。
        self._pending_dream_context: str = ""
        self._pending_dream_until: float = 0.0
        # 用户刚说过话后短暂停掉自发思维，把云端槽位留给追问；
        # 也避免重启后第一轮自发思维和用户第一句话抢同一个模型。
        self._spontaneous_pause_until = 0.0
        # 后台小任务（如事实抽取）；不阻塞当前回复，任务引用由集合持有。
        self._background_tasks: set[asyncio.Task] = set()

        # 统计
        self._thought_count = 0
        self._activation_count = 0
        self._start_time: float = 0.0
        # 上次回应对方的时间戳（用于静默期抑制自我发散）
        self._last_response_at: float = 0.0
        # 上次主动呼唤的时间戳（用于呼唤冷却，避免同一诉求刷屏）
        self._last_call_at: float = 0.0
        # 最近几次工具执行结果，回注给下一轮思维做上下文
        self._tool_results: list[str] = []
        # 与 _tool_results 一一对应的时间戳，用于按保鲜期淘汰
        self._tool_result_times: list[float] = []
        # 上下文溢出后的退避截止时间，避免失败重试把日志刷屏
        self._context_fail_cooldown: float = 0.0
        # 云端 TPM/RPM 限流后的自发思维冷却截止时间。
        # 用户说话不受它影响：只暂停自言自语，把额度留给对话。
        self._llm_cooldown_until: float = 0.0
        # 最近一次成功走完 LLM 调用的时刻。看门狗据此判断意识流是否停滞，
        # 与 _last_response_at 不同：那个记的是"对外说过话"，这里记的是
        # "脑子还在转"，自言自语和沉默期都不会让这个值停住。
        self._last_alive_at: float = 0.0
        # 停滞告警的抑制标记，避免卡死期间每个心跳周期都刷一条 WARNING
        self._stall_warned: bool = False

        # 初始化工具（全部通过 MQTT 发布，执行器订阅后执行）。
        # ANIMAT_TOOLS 按 README 语义是“电脑软件工具（pc_*）开关”：关闭它只禁止
        # 触碰用户的电脑软件，她在虚拟房间里的身体动作、感知与说话仍然保留——
        # 否则她会被困在“想去看看却没有工具、只能一直重复想”的循环里。
        if tools_enabled():
            try:
                init_tools(nervous=self.nervous)
            except Exception as e:
                logger.error("工具初始化失败: %s", e)
        else:
            try:
                init_body_tools()
            except Exception as e:
                logger.error("身体工具注册失败: %s", e)
        self._recent_thought_texts: list[str] = []

        # 兼容 v0.1 接口
        self._processing = False
        self._conversation_history: list[dict] = []
        self._pc_notes: list[dict] = []
        # 后台 agent 任务完成后，结果也送一份进脑子：
        # 页面上有卡片，下一轮对话里她也能自然接着说，而不是“我不知道”。
        if tools_enabled():
            try:
                from animat.tools import pc as pc_tools

                pc_tools.register_result_observer(self.note_pc_result)
            except Exception as e:
                logger.error("后台任务结果观察者注册失败: %s", e)

    def note_pc_result(self, payload: dict) -> None:
        """记下一条后台任务结果，等下一轮对话时再交给模型。"""
        summary = str((payload or {}).get("summary") or "").strip()
        if not summary:
            return
        if (payload or {}).get("stopped"):
            tag = "停下了"
        elif (payload or {}).get("ok"):
            tag = "办好了"
        else:
            tag = "没办成"
        self._pc_notes.append({
            "text": f"[{tag}] {summary[:300]}",
            "ts": time.time(),
            "delivered": False,
        })
        self._pc_notes = self._pc_notes[-4:]

    def _take_pc_notes(self) -> str:
        """取走还没交给模型的后台结果；旧结果不重复念。"""
        now = time.time()
        unread = [
            n for n in self._pc_notes
            if not n.get("delivered") and now - float(n.get("ts") or 0) < 900
        ]
        for n in unread:
            n["delivered"] = True
        self._pc_notes = self._pc_notes[-4:]
        return "\n".join(n["text"] for n in unread)

    @property
    def busy(self) -> bool:
        """StreamCortex 永不'忙'——恒常运行"""
        return False

    async def register(self):
        """注册神经末梢"""
        # 接收情感仲裁结果（身体状态由 ARBITRATION + Redis 稳态读数同步）
        await self.nervous.listen(Topic.ARBITRATION, self._on_emotion_update)
        # 外部语音输入
        await self.nervous.listen("animat/external/speech", self._on_external_speech)
        # 空间状态：在哪、朝向、周围有什么、各多远。
        # 没有这份信息时，它只能说"我有点无聊"，说不出"去书架那边看看"——
        # 不是不想动，是给不出一个具体的目的地。
        await self.nervous.listen(Topic.ENV_STATUS, self._on_space_update)
        # 桌面在场感：开一个后台轮询，知道用户在用什么软件
        self.presence.start()
        logger.info("StreamCortex neurons registered")

    async def start(self):
        """启动恒常意识流（永不返回的协程）"""
        # 恢复对话历史（让重启后的 Animat 仍能延续上下文）
        await self._load_history()

        if not self.llm.ready:
            self.llm.load()
        
        # 初始化注意力调制器的 tokenizer
        # 本地后端暴露 _llm(llama对象); 云端后端直接暴露 tokenize 方法。
        # AttentionModulator.set_tokenizer 兼容二者，故统一传入 self.llm。
        self.modulator.set_tokenizer(self.llm)
        self._expand_attention_clusters()

        self._running = True
        self._start_time = time.time()
        self._last_alive_at = time.time()   # 启动即视为存活，给首轮推理留出窗口
        # 页面刚打开时用户很可能马上试麦，先留 5 秒给对话，
        # 不要立刻用一轮云端自发思维占住通道。
        self._spontaneous_pause_until = max(
            self._spontaneous_pause_until, time.time() + 5.0
        )
        logger.info("═══ StreamCortex consciousness stream started ═══")
        
        while self._running:
            # 上下文溢出后的退避：不要每秒重试一次把日志刷屏
            if time.time() < self._context_fail_cooldown:
                await asyncio.sleep(1.0)
                continue

            # 云端限流后的冷却：暂停自发思维，但有人说话时立刻放行，
            # 把有限的 TPM 额度优先给对话。
            if time.time() < self._llm_cooldown_until and not self._pending_external_text:
                await self._interruptible_sleep(2.0)
                continue

            # 等待间隔由 _interruptible_sleep 执行，可被外部输入打断。
            # 之前 sleep 写在 _think_cycle 内部，用户说完话必须等当前
            # 轮次 + 整个间隔跑完才被处理，实测排队 7-9 秒。
            wait_sec = 2.0
            try:
                wait_sec = await self._think_cycle() or 2.0
            except Exception:
                # 单个思维周期失败（多为 MQTT 瞬断重连期间的发布异常）不应杀死
                # 整条意识流——神经层会自动重连，这里退避后继续即可。
                logger.warning("StreamCortex cycle error (resuming)", exc_info=True)
                await asyncio.sleep(1.0)
                continue

            # 静默期仍然保留（防止回复后立刻自言自语刷屏），
            # 但它是可打断的：用户再说话会立刻跳出。
            await self._interruptible_sleep(wait_sec)

        logger.info("StreamCortex stopped")

    async def _interruptible_sleep(self, seconds: float) -> None:
        """可被外部输入打断的睡眠。

        每 200ms 检查一次待处理输入：用户一说话就提前醒来，
        把"等间隔走完"的时间省掉。没有输入时行为与普通 sleep 一致。
        """
        deadline = time.time() + seconds
        while self._running and time.time() < deadline:
            if self._pending_external_text:
                return                      # 有话说，立刻回去处理
            await asyncio.sleep(min(0.2, max(0.0, deadline - time.time())))

    async def stop(self):
        """停止意识流"""
        self._running = False

    async def close(self):
        """释放 LLM 工作线程（幂等）。"""
        self._running = False
        tasks = list(self._background_tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        executor = getattr(self, "_llm_executor", None)
        reply_executor = getattr(self, "_reply_executor", None)
        seen = set()
        for ex in (executor, reply_executor):
            if ex is None or id(ex) in seen:
                continue
            seen.add(id(ex))
            # 运行中的同步调用无法被取消；shutdown 只是不再接收新任务。
            ex.shutdown(wait=False, cancel_futures=True)
        self._llm_executor = None
        self._reply_executor = None

    # ── 身体状态更新回调 ──
    async def _on_emotion_update(self, topic: str, payload: dict):
        """接收情感仲裁结果，同步更新 BodyState 与中性身体读数"""
        self._current_emotion = payload.get("dominant_emotion", self._current_emotion)
        self._drive_level = payload.get("intensity", self._drive_level)
        
        # 从稳态值更新 BodyState（用于注意力/代谢调制）。
        # 身体读数直接由结构化 vitals 生成，不再走 homeostasis 的
        # 情绪化提示词通道（Phase 2 已移除）。
        try:
            vitals = await self.memory.load_state("animat:homeostasis")
            if vitals:
                self._body_state = BodyState.from_vitals(vitals)
                self._body_context = _format_body_readout(vitals)
        except Exception:
            pass

    def _context_for_prompt(self) -> str:
        """拼出注入提示词的"当前状态"。

        空间段落放在最前面：它决定"接下来能做什么"，
        比电量体温这些读数更直接影响行为。
        没有空间信息时退回纯身体描述，不影响对话。
        """
        body = self._body_context[:500]
        parts: list[str] = []
        if self._space_text:
            parts.append(self._space_text)
        # 桌面在场感排在空间之后：先"我在房间哪"，再"他在电脑上做什么"。
        # 没有新信息时 prompt_text() 返回空串，不占上下文。
        desktop = self.presence.prompt_text()
        if desktop:
            parts.append(desktop)
        parts.append(body)
        return "\n\n".join(parts)

    async def _on_space_update(self, topic: str, payload: dict):
        """接收空间状态，拼成"你在哪、周围有什么"的文字。

        只在状态确实变化时更新，而不是每帧重算——env_simulator 每 3 秒
        广播一次，但位置大部分时间没动，反复生成同样的文字没有意义。
        """
        if payload.get("type") != "status":
            logger.info("space: 忽略非 status 载荷 type=%r", payload.get("type"))
            return
        space = payload.get("space")
        if not space:
            logger.info("space: status 里没有 space 字段 keys=%s", list(payload)[:8])
            return

        # 用位置+最近物体的距离做指纹，判断是否真的变了
        sig = (
            space.get("x"), space.get("z"), space.get("heading"),
            tuple((o.get("name"), round(o.get("distance", 0), 1))
                  for o in space.get("objects", [])),
        )
        if sig == self._space_sig:
            return
        self._space_sig = sig

        self._space_text = self._render_space(space)
        logger.info("space: 已更新 at=%s 物体=%d", space.get("at"),
                    len(space.get("objects", [])))

    @staticmethod
    def _render_space(space: dict) -> str:
        """把空间状态渲染成给模型看的一段话。

        距离保留一位小数：足够判断"就在旁边"还是"要走一会儿"，
        再精确就只是噪声了。
        """
        here = space.get("at")
        facing = space.get("facing", "")
        lines = []

        if here:
            lines.append(f"你此刻在{here}旁边，面向{facing}。")
        else:
            lines.append(f"你在房间中间（{space.get('x')}, {space.get('z')}），"
                         f"面向{facing}。")

        if space.get("target"):
            lines.append(f"你正在往{space['target']}走。")

        objs = [o for o in space.get("objects", []) if o.get("name") != here]
        if objs:
            lines.append("周围能看到的：")
            for o in objs[:4]:
                if o.get("reached"):
                    lines.append(f"  · {o['name']}：就在旁边。{o.get('desc','')}")
                else:
                    lines.append(
                        f"  · {o['name']}：{o.get('direction','')}约 {o.get('distance')} 米。"
                        f"{o.get('desc','')}"
                    )
        else:
            lines.append("周围空荡荡的，什么也没有。")

        return "\n".join(lines)

    def schedule_dream(self, dream) -> None:
        """Queue a dream for the next spontaneous thought.

        The context expires after five minutes so a very old dream cannot
        resurface much later as if it were fresh.
        """
        context = dream.to_context() if dream is not None else ""
        if not context:
            return
        self._pending_dream_context = context
        self._pending_dream_until = time.time() + 300.0

    def _take_dream_context(self) -> str:
        if not self._pending_dream_context:
            return ""
        if time.time() > self._pending_dream_until:
            self._pending_dream_context = ""
            self._pending_dream_until = 0.0
            return ""
        context = self._pending_dream_context
        self._pending_dream_context = ""
        self._pending_dream_until = 0.0
        return context

    async def _on_external_speech(self, topic: str, payload):
        """接收人类语言输入（异步安全）

        兼容两种 payload: 标准 {"text": "..."} 字典，或裸字符串。
        nervous 在 JSON 解析失败时会把原始字符串透传，这里一并处理。
        """
        if isinstance(payload, dict):
            text = payload.get("text", "")
        elif isinstance(payload, str):
            text = payload
        else:
            text = str(payload)
        text = (text or "").strip()
        if not text:
            return
        async with self._external_text_lock:
            self._pending_external_text = text
            # 记录入队时刻，用于测量"用户说完 → 开始处理"的排队延迟
            self._pending_external_at = time.time()
            self.last_external_at = self._pending_external_at
        # 用户回来了，梦就该退到背景里；不要把梦里的事当成正在发生的事。
        self._pending_dream_context = ""
        self._pending_dream_until = 0.0
        # 用户在场时优先对话：接下来 8 秒不再发起新的自发思维。
        self._spontaneous_pause_until = max(
            self._spontaneous_pause_until, time.time() + 8.0
        )
        self._external_event.set()
        logger.info(f"StreamCortex: external speech queued: {text[:40]}")

    # ── 主循环 ──
    async def _think_cycle(self):
        """一次完整的思维循环"""
        cycle_t0 = time.time()

        # 1. 检查是否有外部输入
        external_text = None
        queue_delay = 0.0
        async with self._external_text_lock:
            if self._pending_external_text:
                external_text = self._pending_external_text
                self._pending_external_text = None
                self._external_event.clear()
                # 用户说完到现在才开始处理，中间隔了多久
                if self._pending_external_at:
                    queue_delay = cycle_t0 - self._pending_external_at
                    self._pending_external_at = 0.0

        # 2. 构建上下文。
        #    这里必须用 _context_for_prompt() 而不是裸的 _body_context：
        #    后者只有稳态读数，没有位置和周围物体。发给模型的空间信息
        #    在 _think_spontaneous 里还会再拼一次（带【位置】标记）；
        #    两处都写不算冗余——system prompt 后半段的"当前状态"是模型
        #    判断"现在能不能做点什么"时最靠近输出的那份材料，
        #    里面写着沙发在左边而它说"我不知道能去哪"，才是真正的浪费。
        system_prompt = self._build_consciousness_prompt(
            self._context_for_prompt()[:800]
        )

        # 3. 产生思维
        think_t0 = time.time()
        thought = None
        try:
            if external_text:
                # 外部输入 → 产生回复思维
                thought = await self._think_response(system_prompt, external_text)
            elif self._pending_external_text:
                # 此刻用户已经开口，只是还没轮到处理。
                #
                # 实测过这个场景：用户说"蓝色的书被我拿走了"，而它正在跑
                # 上一轮的spontaneous，于是继续输出"我找到了一些关于乌镇峰会的
                # 最新信息"——用户的话被完整地无视了一轮，直到下一轮才轮到。
                # 对一个"具身"的智能体来说这很致命：它在自言自语，
                # 同时有人在跟它说话，而它对后者毫无反应。
                #
                # 用户的话优先于自我表达，这一轮直接让位，把算力让给
                # 马上要处理的对话。返回 0 间隔，让主循环立刻进入下一轮。
                logger.info("⏸ 自发轮让位：有未处理的用户输入")
                return 0.0
            elif time.time() < self._spontaneous_pause_until:
                # 用户刚说完话：把云端额度留给追问，短暂不做自发思维。
                logger.debug("spontaneous paused: user recently active")
                return 2.0
            else:
                # 自发思维
                thought = await self._think_spontaneous(system_prompt)
        except Exception as e:
            logger.error("Error during think cycle", exc_info=True)
            if "429" in str(e) or "rate limit" in str(e).lower():
                self._llm_cooldown_until = time.time() + 60.0
                logger.warning("云端限流：60 秒内优先只处理对话")
            # 明确返回较长间隔：LLM 出错时不要高频重试
            return 5.0
        think_ms = (time.time() - think_t0) * 1000

        # 看门狗依据：只要 LLM 还能返回（哪怕返回空），就说明意识流活着。
        # 放在 thought is None 判断之前，因为"模型这轮没说话"与"卡死"是
        # 两回事，前者不应触发停滞告警。
        self._last_alive_at = time.time()

        if thought is None:
            # 也要留一行。工具调用轮曾在这里静默返回，外部只能看到
            # 一串"没有 latency 的 LLM think"，完全分不清是
            # "模型没话说"还是"它说了但被代码吞了"。
            logger.info(
                "⏱ latency: kind=%s think=%.2fs cycle=none (no thought this round)",
                "external" if external_text else "spontaneous", think_ms / 1000,
            )
            return 5.0

        # 4. 执行模型请求的工具调用。
        #
        # 这里曾经有一整套 ActionGate：用相关性评分决定这句话"够不够格"
        # 说出口，再用字符相似度做不应期、用最小间隔做速率限制。
        # 它服务于 <intent> 标签那套语法——因为标签只告诉系统"想说话"，
        # 没说想说什么，系统只能事后堵：相似度拦逐字复读，速率限制
        # 拦同义改写。实测结果是 2704 次抑制、1719 次输出，行为退化成
        # 反复念叨"我很孤独"，而不是去做点什么。
        #
        # 现在"说什么"是 speak 工具的参数，"做什么"是 move_to 的参数，
        # 是否执行已经由模型在生成时决定。再叠一层内容审查只会让
        # 模型显式要求的动作被系统否掉——那不是抑制复读，是打断意图。
        # 频控仍然保留，但由 registry 按工具自己的 cooldown_sec 执行，
        # 那是"物理上按不了这么快"的约束，不是对内容的评判。
        max_drive = self._drive_level
        is_external = external_text is not None

        # 4.1 标注表达类型（仅用于观测，不参与任何拦截）
        if is_external:
            thought.utterance_type = UtteranceType.RESPONSE
        else:
            thought.utterance_type = classify_utterance(self._current_emotion, max_drive)

        # 5. 记录
        self.journal.record(thought)
        self._thought_count += 1

        # 5.5 广播每一次内部思维（内心独白），供调试端实时监控。
        #     activated 的语义从"冲破门控"变成"这一轮真的动了手"。
        acted = bool(thought.tool_calls) or bool(thought.text and is_external)
        await self._broadcast_thought(thought, acted)

        # 6. 执行动作。工具就是行为本身：speak 会说话，move_to 会走过去。
        if thought.tool_calls:
            self._activation_count += 1
            await self._execute_tool_calls(thought.tool_calls)
            # 6.1 本轮动了手，但没调 speak：正文是过程叙述（"想走过去看看"），
            #     作为旁白播出去。不这么做的话，模型一动手就彻底不说话，
            #     外部只能看到 3D 里的人突然开始走，不知道它在想什么。
            #     display 只对"对外可见的动作"为真，纯查询（web_search、
            #     look_around）不会触发，避免把"我要查一下天气"念出来。
            if (thought.text and not self._said_this_round
                    and self._has_display_call(thought.tool_calls)):
                await self._emit_speech(
                    thought.text, mode="aloud",
                    utterance_type=thought.utterance_type,
                )

        # 6.5 用户在对话轮里说话但没调 speak 工具时，把正文当作回复发出去。
        #     （模型通常不会多此一举地给"已经在线回答"配一个 speak 调用。）
        if is_external and thought.text and not self._said_this_round:
            await self._emit_speech(
                thought.text, mode="aloud", utterance_type=UtteranceType.RESPONSE,
            )
        self._said_this_round = False

        # 7. 动态等待间隔
        if external_text:
            wait_sec = self.RESPONSE_COOLDOWN  # 回应后进入静默期，不急着再说话
        else:
            if max_drive > 0.5:
                wait_sec = self.THINK_INTERVAL_DRIVEN
            elif max_drive < 0.2:
                wait_sec = self.THINK_INTERVAL_IDLE
            else:
                wait_sec = self.THINK_INTERVAL_SEC
            # Phase 2c: 代谢节拍——唤醒/探索旺盛时思维更快，无聊时慢下来。
            # object.__new__ 构造的轻量测试对象没有 metabolic，按 1.0 处理。
            metabolic = getattr(self, "metabolic", None)
            if metabolic is not None:
                wait_sec *= getattr(metabolic, "pace", 1.0)

        # 引入随机抖动，避免机械节奏
        import random
        wait_sec *= random.uniform(0.8, 1.2)

        # ── 耗时诊断 ──
        # 拆成三段看清延迟来源：
        #   queue  = 用户说完 → 本轮开始处理（排队）
        #   think  = 一次 LLM 调用的实际耗时
        #   total  = 本轮从开始到进入睡眠的总时长
        cycle_ms = (time.time() - cycle_t0) * 1000
        # 每轮都记。此前只在 external 或 think>3s 时打印，导致安静的
        # 自发思维完全不可见，看起来像"意识流停了"。
        logger.info(
            "⏱ latency: kind=%s queue=%.2fs think=%.2fs cycle=%.2fs sleep=%.1fs",
            "external" if external_text else "spontaneous",
            queue_delay, think_ms / 1000, cycle_ms / 1000, wait_sec,
        )

        # 睡眠由主循环统一负责，以便被外部输入打断。
        # 这里只把本轮的间隔需求交回去。
        return wait_sec

    # ── 阻塞式推理的线程化封装 ────────────────────────────────
    # llama.cpp 的 create_chat_completion 是同步阻塞调用，耗时可达数秒到
    # 十几秒。直接在 async def 里调用会堵死整个事件循环，导致心跳停摆、
    # MQTT 消息全部堆积、看门狗也一起失联——实测表现为进程 57% CPU、
    # GPU 0%、日志静默但进程还在。所有推理一律经这两个方法丢进线程池。

    async def _run_llm(
        self,
        fn,
        *args,
        timeout: Optional[float] = None,
        priority: bool = False,
        **kwargs,
    ):
        """在 LLM 执行器里运行同步后端调用，并施加整体超时。

        timeout=None 使用全局 LLM_TIMEOUT_SEC；可选的小任务（如事实抽取）
        可传更短的超时，避免拖慢主对话。
        priority=True 时（云端）走独立的对话执行器，不被自发思维排队拖住；
        本地后端 priority 无效，仍共用唯一工作线程。
        """
        loop = asyncio.get_running_loop()
        executor = (
            getattr(self, "_reply_executor", None)
            if priority
            else getattr(self, "_llm_executor", None)
        ) or getattr(self, "_llm_executor", None)
        future = loop.run_in_executor(
            executor, functools.partial(fn, *args, **kwargs)
        )
        limit = timeout if timeout is not None else self.LLM_TIMEOUT_SEC
        try:
            return await asyncio.wait_for(future, timeout=limit)
        except asyncio.TimeoutError:
            logger.error(
                "LLM call exceeded %.1fs; worker will finish in background "
                "and the next call will queue behind it",
                limit,
            )
            raise

    async def _run_llm_preemptible(self, fn, *args, **kwargs):
        """运行自发思维；用户一开口就取消等待并按哨兵返回。

        取消 asyncio future 不会杀死执行器里的同步请求，但能让事件循环
        立刻回到主循环处理用户输入；云端后端另有对话优先执行器，
        回复不会被仍在收尾的自发请求排队挡住。
        """
        event = getattr(self, "_external_event", None)
        if event is None:
            return await self._run_llm(fn, *args, **kwargs)

        llm_task = asyncio.create_task(self._run_llm(fn, *args, **kwargs))
        event_task = asyncio.create_task(event.wait())
        try:
            done, _ = await asyncio.wait(
                {llm_task, event_task},
                return_when=asyncio.FIRST_COMPLETED,
            )
            if event_task in done and not llm_task.done():
                logger.info("spontaneous preempted by external input")
                # 被抢占的云端请求仍在服务端跑；12 秒内不再排新的自发请求，
                # 避免多个迟到响应堆在单线程执行器里拖慢下一轮对话。
                self._spontaneous_pause_until = max(
                    getattr(self, "_spontaneous_pause_until", 0.0),
                    time.time() + 12.0,
                )
                llm_task.cancel()
                await asyncio.gather(llm_task, return_exceptions=True)
                return _LLM_PREEMPTED
            event_task.cancel()
            await asyncio.gather(event_task, return_exceptions=True)
            return await llm_task
        finally:
            for task in (llm_task, event_task):
                if not task.done():
                    task.cancel()
            await asyncio.gather(llm_task, event_task, return_exceptions=True)

    async def _llm_complete(
        self,
        label: str = "complete",
        timeout: Optional[float] = None,
        **kwargs,
    ) -> dict:
        """阻塞式 complete 的异步封装，带调用日志。

        label 只用于日志，不会传给后端——它的作用是让日志能区分
        "回复"、"工具结果回注"、"只说不做重试"这几种不同用途的调用。
        """
        t0 = time.time()
        try:
            return await self._run_llm(
                self.llm.complete, timeout=timeout, priority=True, **kwargs
            )
        except Exception:
            logger.error("🤖 LLM %s 调用失败 (%.2fs)", label, time.time() - t0)
            raise
        finally:
            # 无论成功失败都记一行，这样"模型到底有没有被调用过"永远可查。
            logger.info(
                "🤖 LLM %s: max_tokens=%s msgs=%d timeout=%s",
                label,
                kwargs.get("max_tokens"),
                len(kwargs.get("messages") or []),
                timeout if timeout is not None else self.LLM_TIMEOUT_SEC,
            )

    def _consume_stream_think(
        self,
        kwargs: dict,
        should_stop=None,
    ) -> tuple[str, list[dict]]:
        """消费 stream_think 生成器直到结束，返回 (累积正文, tool_calls)。

        作为同步函数交给单线程 LLM 执行器运行；生成器本身是同步的，
        在线程里迭代不会影响事件循环，也不会和另一次 LLM 调用并发。
        should_stop 是线程安全的短回调：用户一开口就提前结束本轮自发思维，
        避免把几十秒的云端请求完整跑完才处理对话。
        """
        t0 = time.time()
        accumulated, collected, raw_len = "", [], 0
        aborted = False
        try:
            for chunk in self.llm.stream_think(**kwargs):
                accumulated = chunk.accumulated_text
                raw_len = max(raw_len, len(getattr(chunk, "raw_text", "") or ""))
                if chunk.tool_calls:
                    collected = chunk.tool_calls
                if should_stop is not None and should_stop():
                    aborted = True
                    break
                if chunk.is_finished:
                    break
        finally:
            # 自发思维走的是这条流式路径，若不记录，日志里就完全看不到
            # "模型被调用过"。
            # raw= 是剥离前的原始长度：out=0ch 且 raw>0 说明模型生成的内容
            # 全在 <think> 里；raw 也是 0 才是真的什么都没生成。
            logger.info(
                "🤖 LLM think: %.2fs out=%dch raw=%dch tools=%d%s",
                time.time() - t0,
                len(accumulated or ""),
                raw_len,
                len(collected),
                " aborted=external_input" if aborted else "",
            )
        return accumulated, collected

    def _expand_attention_clusters(self):
        """用离线语义扩展为注意力回路补充种子词。

        扩展只改变每轮 logit_bias 覆盖的 token 集合，不改变 bias 计算公式。
        失败时保留手写种子词，注意力调制仍然可用。
        """
        try:
            from animat.token_clusters import TokenClusterExpander

            expanded = TokenClusterExpander().expand(self.modulator.get_seed_words())
            added = self.modulator.extend_seed_words(expanded)
            if added:
                logger.info(
                    "Attention semantic seeds expanded: %s",
                    {name: len(words) for name, words in added.items()},
                )
        except Exception:
            logger.warning("Attention semantic expansion skipped", exc_info=True)

    async def _emit_dialogue_companionship(self, cooldown_sec: float = 30.0) -> bool:
        """把“对方主动来跟我说话”转化为陪伴安抚感受（带冷却，防止刷屏刷数值）。

        长时间独处时归属度会衰减到 0 并触发分离性焦虑（PANIC）；现实中有人
        过来搭话就是最强的安全感来源之一，不能只在视觉看到人脸时才算陪伴。
        """
        nervous = getattr(self, "nervous", None)
        if nervous is None:
            return False
        now = time.time()
        last = float(getattr(self, "_last_dialogue_soothe_ts", 0.0) or 0.0)
        if now - last < cooldown_sec:
            return False
        self._last_dialogue_soothe_ts = now
        try:
            await nervous.fire(Topic.FEELING, {
                "type": "soothing",
                "intensity": 0.8,
                "source": "dialogue",
                "timestamp": now,
            })
            return True
        except Exception as e:
            logger.debug("对话陪伴安抚发送失败（忽略）: %s", e)
            return False

    def _memory_query(self) -> str:
        """把当前身体状态和场景压成一句检索词。

        不要求模型先生成一句"我现在在想什么"再去检索——那样会多一次
        LLM 调用。这里直接用状态阈值和最近对话拼一个查询，交给
        embedding 去做词面/语义匹配。
        """
        parts: list[str] = []
        viability = self._body_state.viability
        affiliation = self._body_state.affiliation
        exploration = self._body_state.exploration

        if viability < 0.35:
            parts.append("电量很低 需要充电 找充电器")
        elif viability < 0.60:
            parts.append("电量下降 有点担心")
        if affiliation < 0.35:
            parts.append("孤独 想找人说话 想被陪伴")
        if exploration < 0.30:
            parts.append("无聊 想探索新东西")
        if self._body_state.integrity < 0.50:
            parts.append("身体不舒服 疼痛 受伤")

        if self._space_text:
            parts.append(self._space_text[:120])
        if self._conversation_history:
            now_ts = time.time()
            # 只参考保鲜期内的最近对话（无 ts 的兼容测试数据仍保留）；
            # 很久以前的一句“查电量”不应继续当每轮记忆检索的种子。
            last_user = next(
                (m.get("content", "") for m in reversed(self._conversation_history)
                 if m.get("role") == "user"
                 and (
                     m.get("ts") is None
                     or (now_ts - float(m.get("ts") or 0.0)) <= self.CONV_CONTEXT_TTL_SEC
                 )),
                "",
            )
            if last_user:
                parts.append(last_user[:160])

        return " ".join(parts) or "最近的经历 我在做什么"

    def _recall_for_dialogue(self, text: str, limit: int = 4) -> list[str]:
        """按对方这句话召回相关经历，供对话使用。

        和自发思维的 `_memory_query()` 不同：这里以对方刚说的话为主查询，
        身体状态只做偏置。只保留语义相似度足够高的条目，避免把无关记忆
        硬塞进对话里。
        """
        if self.vector_memory is None or not (text or "").strip():
            return []
        try:
            mems = self.vector_memory.search(
                query_text=text.strip()[:300],
                body_state_vector=self._body_state.to_vector(),
                limit=max(1, limit + 2),
                state_bias_weight=0.25,
            )
        except Exception:
            logger.debug("对话记忆召回失败", exc_info=True)
            return []

        lines: list[str] = []
        for mem in mems:
            if float(mem.get("_semantic_score", 0.0)) < 0.20:
                continue
            summary = re.sub(
                r"^\[(?:aloud|mutter)\]\s*", "",
                str(mem.get("summary") or "").strip(),
            ).replace("\n", " ")
            if not summary:
                continue
            lines.append(f"- [{mem.get('emotion', '?')}] {summary[:140]}")
            if len(lines) >= limit:
                break
        return lines

    async def _think_spontaneous(self, system_prompt: str) -> Optional[Thought]:
        """产生自发思维"""
        # 代谢状态（Phase 2c）：按当前身体状态刷新 sampling 参数，
        # 本轮的自发思维（含溢出重试）共用这一组值。
        metabolic = self.metabolic.update(self._body_state)
        # 获取记忆：优先按当前身体状态 + 场景做向量召回，
        # 没有向量库时退回"最近 3 条"。
        recent_memories = []
        try:
            if self.vector_memory is not None:
                # 背景检索最多取 4 条且彼此不近似重复；touch=False 防止每十几秒
                # 一次的后台检索反复刷 access_count/last_access，把少数旧记忆
                # 越刷越牢、挤掉其它记忆（记忆回音室）。
                mems = self.vector_memory.search(
                    query_text=self._memory_query(),
                    body_state_vector=self._body_state.to_vector(),
                    limit=4,
                    state_bias_weight=0.30,
                    diversity_threshold=0.78,
                    touch=False,
                )
            else:
                mems = await self.memory.recall_episodes(limit=3)
            for m in mems:
                recent_memories.append(
                    f"[{m.get('emotion', '?')}] {m.get('summary', '')}"
                )
        except Exception:
            logger.debug("记忆召回失败，本轮不注入记忆", exc_info=True)

        # Phase 3: 传感器上下文 — 优先使用 SensorWindow 原始数据
        if self.sensor_window:
            sensor_context = self.sensor_window.to_context(max_frames_per_modality=3)
        else:
            # 回退：使用 homeostasis 的文本描述
            sensor_context = self._body_context[:300]

        # 空间放在最前面：它回答的是"我在哪、能去哪"，
        # 是决定"接下来做什么"的直接依据，比后面那些读数更该先看到。
        if self._space_text:
            sensor_context = f"【位置】\n{self._space_text}\n\n{sensor_context}"
        else:
            # 没收到空间状态时明确记录一次，否则"模型不动"会被误判成
            # 提示词问题，而实际是数据根本没到。
            logger.warning("spontaneous: 无空间状态可注入（_space_text 为空）")

        # 产生思维（使用 logit bias 调制注意力）
        accumulated = ""
        collected_calls: list[dict] = []
        try:
            # 召回已记住的对方信息，避免幻觉编造
            self_info = await self._recall_self_info()
            if self_info:
                system_prompt = system_prompt + "\n[关于对方你已知的信息] " + self_info

            # 长期主题放在自我信息之后、具体记忆之前：先给它一个
            # "最近反复在经历什么"的框架，再让它看单条细节。
            if self.memory_themes:
                theme_context = build_theme_context(self.memory_themes, limit=3)
                if theme_context:
                    system_prompt = (
                        system_prompt
                        + "\n\n[长期记忆主题]\n"
                        + theme_context
                        + "\n（这些只是过往经历的背景，不必每轮都围绕它们想；优先关注此刻真实的感知和新鲜的变化。）"
                    )

            # 同伴只进入自发思维：这是社交背景，不是人类指令。
            # 每次取一次上下文，未读的同伴发言只会被消费一次。
            peer_context = ""
            if self.peer_link is not None:
                try:
                    peer_context = self.peer_link.social_context()
                except Exception:
                    logger.debug("peer context failed", exc_info=True)
            if peer_context:
                system_prompt = (
                    system_prompt
                    + "\n\n[附近的另一个生命体]\n"
                    + peer_context
                )

            # 空闲期的梦境回放只进入自发思维。它提供联想氛围，
            # 不能把旧事伪装成刚刚发生的传感器事件。
            dream_context = self._take_dream_context()
            if dream_context:
                system_prompt = (
                    system_prompt
                    + "\n\n[刚才的梦境回放]\n"
                    + dream_context
                    + "\n你可以让它影响语气和联想，但不要说成刚刚发生的事。"
                )

            # 计算当前身体状态的 token 偏移
            logit_bias = self.modulator.compute_logit_bias(self._body_state)

            # 最近对话历史：只取"对方说过的话"，不喂自己的回复。
            # 否则模型会把自己上一轮的输出当作待接续的话题，形成
            # "自己问、自己答"的发散循环（实测一句话连出十余条回复）。
            #
            # 还要加保鲜期：用户的一句吩咐（"帮我查上海天气并亮灯"）
            # 如果一直留在上下文里，自发思维会把它当成未完成的待办，
            # 反复计划却永远做不完——它既没有"回复用户"这个出口，
            # 也不肯放弃这件事。实测一句吩咐能循环八分钟，
            # 把整个意识流占满。超过 CONV_CONTEXT_TTL_SEC 的话就当作
            # 已经翻篇，让它回到自己的状态里。
            recent_conv = None
            if self._conversation_history:
                now = time.time()
                fresh = [
                    m for m in self._conversation_history
                    if m.get("role") == "user"
                    # 老数据没有 ts 字段（历史持久化时还没有这个设计），
                    # 当作过期处理，正好把升级前堆积的旧指令清出去。
                    and (now - m.get("ts", 0.0)) <= self.CONV_CONTEXT_TTL_SEC
                ][-3:]
                recent_conv = fresh or None

            # 开始新一轮自发思维前清掉旧事件；若此刻已有用户输入，
            # 直接让位，不要先打一次 LLM。
            if self._pending_external_text:
                return None
            self._external_event.clear()

            # 最近几轮念头若反复围着同一个词打转，在生成前给一个温和的转向提示
            nudge = self._repetition_nudge()
            round_system_prompt = system_prompt + nudge if nudge else system_prompt

            llm_result = await self._run_llm_preemptible(
                self._consume_stream_think,
                dict(
                    system_prompt=round_system_prompt,
                    context_memories=recent_memories,
                    sensor_context=sensor_context,   # ← Phase 3: 原始传感器数据
                    max_tokens=self.MAX_THINK_TOKENS,
                    logit_bias=logit_bias,           # ← Phase 2: 注意力调制
                    conversation_context=recent_conv,
                    tools=self._enabled_tools(),
                    tool_results=self._current_tool_results() or None,
                    # ← Phase 2c: 代谢状态决定采样随机性与多样性
                    temperature=metabolic.temperature,
                    top_p=metabolic.top_p,
                    repetition_penalty=metabolic.repetition_penalty,
                ),
                should_stop=lambda: bool(self._pending_external_text),
            )
            if llm_result is _LLM_PREEMPTED:
                return None
            accumulated, collected_calls = llm_result
            if self._pending_external_text:
                # 用户刚刚开口：丢弃这轮自发思维的半成品，把通道让给回复。
                logger.info("spontaneous aborted: external input pending")
                return None

        except Exception as e:
            if "exceed context window" in str(e) or "context" in str(e).lower():
                # 上下文溢出：清掉体积最大的回注内容（工具结果 + 记忆）
                # 后重试一次，避免直接放弃。
                logger.warning("上下文溢出，精简后重试: %s", e)
                self._tool_results.clear()
                try:
                    retry_result = await self._run_llm_preemptible(
                        self._consume_stream_think,
                        dict(
                            system_prompt=system_prompt,
                            context_memories=[],
                            sensor_context=sensor_context[:200] if sensor_context else "",
                            max_tokens=self.MAX_THINK_TOKENS,
                            conversation_context=None,
                            tools=None,
                            temperature=metabolic.temperature,
                            top_p=metabolic.top_p,
                            repetition_penalty=metabolic.repetition_penalty,
                        ),
                        should_stop=lambda: bool(self._pending_external_text),
                    )
                    if retry_result is _LLM_PREEMPTED:
                        return None
                    accumulated, _ = retry_result
                    if self._pending_external_text:
                        logger.info("spontaneous retry aborted: external input pending")
                        return None
                except Exception as e2:
                    logger.error("精简重试仍失败: %s", e2)
                    # 退避：让循环慢下来，不要每秒刷一次错误
                    self._context_fail_cooldown = time.time() + 30.0
                    return None
            else:
                logger.error(f"Spontaneous think failed: {e}")
                msg = str(e).lower()
                if "429" in msg or "rate limit" in msg or "tpm" in msg or "rpm" in msg:
                    self._llm_cooldown_until = time.time() + 90.0
                    logger.warning("云端限流：暂停自发思维 90 秒，对话不受影响")
                return None

        body = _sanitize_output(accumulated)

        # 必须把"正文为空"和"这轮调了工具"放在同一个判断里。
        #
        # 之前是先判 `if not accumulated.strip(): return None`，再判正文——
        # 而工具调用轮的正文恰好为空（整轮只有 <tool_call> 块，已被剥离），
        # 于是每一次成功的工具调用都在这一行被丢掉，模型看起来"从不动手"。
        # 日志里那几行 out=0ch tools=1 后面没有 latency，就是这一轮
        # 在返回 None 处提前结束的痕迹。
        if body and body.strip():
            recent_texts = list(getattr(self, "_recent_thought_texts", None) or [])
            recent_texts.append(body.strip())
            self._recent_thought_texts = recent_texts[-6:]

        if not body and not collected_calls:
            logger.debug("spontaneous: empty output, skipped")
            return None

        relevance = self._compute_relevance(body) if body else 0.0

        # 把这一轮的产出原样记一行。
        # 没有这行的话，"模型为什么不调工具"只能靠猜：
        # 分不清它是真的只想说说话、还是把工具调用写成了别的样子。
        logger.info("💭 思维: %s | 工具=%s",
                    body.replace("\n", " ")[:80] if body else "(空)",
                    [self._call_name(c) for c in collected_calls])

        return Thought(
            text=body,
            relevance=relevance,
            dominant_emotion=self._current_emotion,
            trigger="spontaneous",
            tool_calls=collected_calls,
            body_state_snapshot={"emotion": self._current_emotion},
        )

    async def _think_response(
        self, system_prompt: str, external_text: str
    ) -> Optional[Thought]:
        """产生对人类的回复思维"""
        # 对话轮的采样同样受代谢状态影响：恐惧/虚弱时收窄，放松时更自然。
        metabolic = self.metabolic.update(self._body_state)
        # 对话场景使用专用 prompt：直接口语回答，不写肢体动作描写
        system_prompt = DIALOGUE_SYSTEM_PROMPT.format(
            body_context=(
                self._context_for_prompt()
                + "\n\n语音能力：可用。对方通过麦克风说话，你的回答正被语音合成器"
                  "朗读出来。你能听见，也能发声。"
            )
        ).replace("__PC_DIALOGUE_RULE_PLACEHOLDER__", self._pc_dialogue_rule())
        # 后台任务刚有结果时，把这件事带进这一轮对话。
        # 页面卡片和语音播报负责“当下通知”，这里负责让下一句话
        # 能自然接上，不至于对方问“刚才那个跑完了吗”时她一无所知。
        pc_notes = self._take_pc_notes()
        if pc_notes:
            system_prompt += (
                "\n\n## 你刚在后台做完的事（真实结果，不是对方说的话）：\n"
                + pc_notes
                + "\n对方如果问起，就照着这个说；不要编造没发生的细节。"
            )
        # 1) 把外部输入记入对话历史（用于上下文连贯，避免"记不住名字"）
        # 带时间戳：自发思维需要据此判断这条指令是不是"刚刚说的"。
        # 没有时间戳的话，几十分钟前的一句吩咐会被当成未完成的待办，
        # 一直挂在上下文里反复咀嚼（实测一句"帮我查上海天气并亮灯"
        # 让它循环了 8 分钟，因为它既无法回应用户，也不肯放下这件事）。
        self._conversation_history.append({
            "role": "user", "content": external_text, "ts": time.time(),
        })
        # 对方主动来跟她说一句话 = 真实的社交陪伴。带冷却发射安抚感受，
        # 让归属度随真实互动恢复，孤独性焦虑（PANIC）得以缓解。
        await self._emit_dialogue_companionship()
        # 仅保留最近 N 轮
        if len(self._conversation_history) > self.MAX_CONVERSATION_MEMORY * 2:
            self._conversation_history = self._conversation_history[-self.MAX_CONVERSATION_MEMORY * 2:]
        # 按总字符数再削一刀：条数达标不代表长度达标，
        # 几轮长回答叠起来足以撑爆 n_ctx。
        self._trim_history_by_length()

        # 2) 召回已记住的自我相关信息，注入 system prompt。
        #    事实抽取不能在回复前 await：云端一次 self-info 请求可能
        #    重试几十秒，会把用户这句话的回复一起拖死。
        #    现在只召回已有信息，抽取放到回复生成之后的后台任务。
        self_info = await self._recall_self_info()
        if self_info:
            system_prompt = system_prompt + "\n[关于对方你已知的信息] " + self_info

        # 对话也带长期主题：对方问“你最近怎么样 / 还记得吗”时，
        # 不该只靠 5 条零散记忆临时拼答案。
        if self.memory_themes:
            theme_context = build_theme_context(self.memory_themes, limit=3)
            if theme_context:
                system_prompt = (
                    system_prompt
                    + "\n\n[长期记忆主题（你最近反复经历的事）]\n"
                    + theme_context
                    + "\n只在对方问起最近、记忆、情绪，或话题自然相关时提到；"
                      "不要每句话都复述。"
                )

        # 对方这句话如果真的和某段经历相关，就把具体记忆也带上。
        # 主题负责“最近反复在做什么”，这里负责“上次那件事”的细节。
        dialogue_memories = self._recall_for_dialogue(external_text)
        if dialogue_memories:
            system_prompt = (
                system_prompt
                + "\n\n[和对方这句话相关的记忆]\n"
                + "\n".join(dialogue_memories)
                + "\n这些是真实发生过的经历，只在自然相关时引用；不确定就照实说记不清。"
            )

        # 3) 构建对话消息（带历史，让回复有上下文）
        messages = [
            {"role": "system", "content": system_prompt},
            *self._conversation_history,
        ]
        # 对话时也可以调用工具（用户可能直接要求"帮我查一下…"）。
        # 把最近仍新鲜的工具结果一并给出，避免它不知道刚才已经查过。
        fresh_results = self._current_tool_results()
        if fresh_results:
            messages.insert(1, {
                "role": "system",
                "content": "## 你刚才做过的事:\n" + "\n".join(fresh_results),
            })

        tool_calls: list[dict] = []
        try:
            response = await self._llm_complete(
                label="reply",
                messages=messages,
                max_tokens=self.MAX_REPLY_TOKENS,
                tools=self._enabled_tools(),
                temperature=metabolic.temperature,
                top_p=metabolic.top_p,
            )
            choice = response["choices"][0]
            tool_calls = choice["message"].get("tool_calls") or []
            raw_content = choice["message"].get("content") or ""
            text = raw_content.strip()

            # llama-cpp-python 不会把 Qwen3 的 <tool_call> 块解析成结构化的
            # tool_calls，而是原样留在 content 里（实测该字段恒为 null）。
            # 只读 tool_calls 的话，模型明明写了正确的调用也会被当成普通
            # 文字说出口，从外面看就像它只是在念叨工具名。
            # 这里回退到 content 解析，把标签里的调用取出来，正文只留剩余部分。
            if not tool_calls and "<tool_call>" in text:
                tool_calls, text = _extract_tool_calls(text)
                tool_calls = tool_calls or []
                if tool_calls:
                    # _extract_tool_calls 返回的是扁平结构 {"name","arguments"}，
                    # 与原生 tool_calls 的 {"function":{"name",...}} 不同。
                    # 这里两种都兼容，否则日志会在解析成功的路径上抛 KeyError，
                    # 把一次正常的工具调用变成"Error during think cycle"。
                    def _cname(c):
                        if isinstance(c, dict):
                            fn = c.get("function")
                            if isinstance(fn, dict):
                                return fn.get("name")
                            return c.get("name")
                        return None
                    logger.info(
                        "从 content 中解析出 %d 个工具调用: %s",
                        len(tool_calls), [_cname(c) for c in tool_calls],
                    )
        except Exception as e:
            logger.error(f"Response think failed: {e}")
            return None

        # 模型在对话里要求调用工具：先执行，再让它基于结果回答。
        # 注意这是一轮对话里的第二次 LLM 调用，耗时直接翻倍——
        # 诊断日志里单独计时，方便判断"工具型回复"慢在哪一段。
        if tool_calls:
            tool_t0 = time.time()
            await self._execute_tool_calls(tool_calls)
            tool_ms = (time.time() - tool_t0) * 1000

            results = "\n".join(self._tool_results[-2:])
            messages.append({"role": "assistant", "content": "", "tool_calls": tool_calls})
            messages.append({
                "role": "system",
                "content": f"工具执行结果如下，请基于它直接用口语回答对方：\n{results}",
            })
            retry_t0 = time.time()
            try:
                retry = await self._llm_complete(
                    label="context-retry",
                    messages=messages,
                    max_tokens=self.MAX_REPLY_TOKENS,
                    temperature=metabolic.temperature,
                    top_p=metabolic.top_p,
                )
                text = (retry["choices"][0]["message"].get("content") or "").strip()
            except Exception as e:
                logger.error(f"Tool follow-up failed: {e}")
                text = ""
            logger.info(
                "⏱ tool_round: exec=%.2fs followup_llm=%.2fs",
                tool_ms / 1000, time.time() - retry_t0,
            )

        text = _sanitize_output(text)
        # 事实抽取放到后台：它只是记忆增强，不能阻塞本轮回复。
        self._schedule_fact_extraction(external_text)
        # 模型这一轮可能只调了工具没说话（例如"我这就走过去"直接 move_to）。
        # 那是合法的：工具调用结果已经通过 _tool_results 回注，下一轮再说。
        if not text and not tool_calls:
            # 云端偶尔会返回空 content（只有隐藏推理/空完成）。这时绝不能
            # 让用户面对一片沉默；用一句诚实的兜底把对话接住。
            logger.warning("reply empty (no text, no tool_calls); using spoken fallback")
            logger.warning(
                "empty reply raw=%r finish=%r",
                raw_content[:400],
                choice.get("finish_reason"),
            )
            text = "我在，刚才没组织好这句话。你再说一遍，我听着。"

        if text:
            # 记录 assistant 回复到历史
            self._conversation_history.append({
                "role": "assistant", "content": text, "ts": time.time(),
            })
            # 持久化对话历史（与稳态指标一样重启后延续）
            await self._save_history()

        # 模型已经通过 speak 工具把这句话说出去了，就不再让 Thought 带着
        # 同一份 text 往上走。
        #
        # 否则 _think_cycle 会再投递一次（"external 轮有正文且本轮没说过话
        # 就发出去"），对话窗里出现重复气泡。这条规则本身是为"模型只写正文
        # 不调工具"准备的，一旦它真的调了 speak，正文就已经是已完成的动作，
        # 不该再被当作待发送内容。
        already_spoken = any(
            self._call_name(c) == "speak" for c in (tool_calls or [])
        )

        return Thought(
            text="" if already_spoken else text,
            relevance=0.85,  # 回复人类默认高相关性
            dominant_emotion=self._current_emotion,
            trigger="external",
            tool_calls=tool_calls or [],
        )

    def _schedule_fact_extraction(self, text: str) -> None:
        """后台抽取事实，不阻塞当前对话。"""
        task = asyncio.create_task(self._maybe_remember_facts(text))
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)

    async def _maybe_remember_facts(self, text: str):
        """从用户语句里抽取身份/事实信息，写入语义记忆。

        这里刻意不再调用 LLM：云端一次 self-info 请求在重试时可能卡 几十秒，
        而它只是记忆增强，不该占用对话的主推理通道。姓名/喜好用本地规则
        足够覆盖高频场景；复杂事实留给后续离线整理。
        """
        try:
            text = (text or "").strip()
            facts: dict[str, str] = {}

            name_match = re.search(
                r"(?:我叫|我是|叫我)([\u4e00-\u9fa5A-Za-z0-9_]{1,12})", text
            )
            if name_match:
                candidate = name_match.group(1).strip()
                if candidate and candidate not in {"说", "谁", "什么", "不", "在"}:
                    facts["name"] = candidate

            for key in ("喜欢", "讨厌"):
                match = re.search(
                    rf"我{key}([^，。！？\s]{{1,20}})", text
                )
                if match:
                    facts[key] = match.group(1).strip()

            if not facts:
                return

            existing = await self.memory.recall_semantic("self_info") or {}
            existing.update(facts)
            await self.memory.store_semantic("self_info", existing)
            logger.info("Remembered self_info: %s", existing)
        except Exception as e:
            logger.debug("Fact extraction skipped: %s", e)

    async def _recall_self_info(self) -> str:
        """召回已记住的关于对方的事实，格式化为单行文本"""
        try:
            info = await self.memory.recall_semantic("self_info")
            if not info:
                return ""
            parts = []
            if info.get("name"):
                parts.append(f"对方叫{info['name']}")
            for k, v in info.items():
                if k == "name":
                    continue
                parts.append(f"{k}:{v}")
            return "；".join(parts)
        except Exception:
            return ""

    # ── 对话历史持久化 ──
    def _trim_history_by_length(self) -> None:
        """把对话历史的总字符数压到预算内（从最旧的开始丢）。"""
        budget = self.HISTORY_MAX_CHARS
        total = sum(len(m.get("content") or "") for m in self._conversation_history)
        while total > budget and len(self._conversation_history) > 2:
            dropped = self._conversation_history.pop(0)
            total -= len(dropped.get("content") or "")

    async def _save_history(self):
        """把最近对话历史写入 Redis（重启可延续）"""
        try:
            await self.memory.store_semantic(
                "conversation_history",
                self._conversation_history[-self.MAX_CONVERSATION_MEMORY * 2:],
            )
        except Exception as e:
            logger.debug(f"Save history skipped: {e}")

    async def _load_history(self):
        """从 Redis 恢复上次对话历史"""
        try:
            hist = await self.memory.recall_semantic("conversation_history")
            if isinstance(hist, list) and hist:
                self._conversation_history = hist
                logger.info(f"Conversation history restored ({len(hist)} msgs)")
        except Exception as e:
            logger.debug(f"Load history skipped: {e}")

    def _compute_relevance(self, text: str) -> float:
        """
        评估思维的行为相关性
        
        策略:
        - 包含行动意向的词 → 高相关性
        - 纯观察/感受 → 中等
        - 空/重复 → 低
        """
        text_lower = text.lower()
        
        # 行动词
        action_words = ["去", "要", "想", "应该", "必须", "寻找", "充电",
                        "求助", "警告", "逃", "找", "说"]
        # 感受词
        feeling_words = ["感觉", "好像", "似乎", "有点", "觉得", "无聊",
                         "舒服", "害怕", "孤单", "开心"]
        
        action_score = sum(1 for w in action_words if w in text_lower) * 0.15
        feeling_score = sum(1 for w in feeling_words if w in text_lower) * 0.08
        
        # 文本长度惩罚（太短可能不完整，太长可能是幻觉）
        length = len(text)
        if length < 5:
            length_penalty = -0.3
        elif length > 200:
            length_penalty = -0.1
        else:
            length_penalty = 0.0
        
        score = min(action_score + feeling_score + length_penalty + 0.3, 1.0)
        return max(0.0, min(1.0, score))

    def _allowed_tool_names(self) -> set[str]:
        """当前真正允许调用与执行的工具名集合（schema 下发与执行共用同一道闸）。"""
        names = set(registry.names())
        # ANIMAT_TOOLS 是电脑软件工具（pc_*）开关：关闭它只禁 pc_*，身体与说话保留
        if not tools_enabled():
            names = {n for n in names if not n.startswith("pc_") and n != "web_search"}
        # web_search 只在配了密钥且每日配额开启时下发，避免反复调用必失败工具
        if "web_search" in names:
            try:
                from animat.tools import knowledge as _knowledge

                default_max = int(getattr(_knowledge, "SEARCH_MAX_PER_DAY", 200))
            except Exception:
                default_max = 200
            try:
                max_per_day = int(os.getenv("ANIMAT_SEARCH_MAX_PER_DAY", str(default_max)))
            except (TypeError, ValueError):
                max_per_day = default_max
            if max_per_day <= 0 or not os.getenv("DEEPSEEK_API_KEY", "").strip():
                names.discard("web_search")
        # 低电量时禁用移动/亮灯——不能把最后的电耗在走路和亮灯上
        if isinstance(getattr(self, "_body_state", None), BodyState):
            battery = self._body_state.viability * 100.0
        elif isinstance(getattr(self, "_body_state", None), dict):
            battery = self._body_state.get(
                "battery_pct", self._body_state.get("viability", 100)
            )
        else:
            battery = 100
        try:
            if float(battery) < 20:
                names.discard("move_to")
                names.discard("set_led")
        except (TypeError, ValueError):
            logger.warning("Invalid body battery value: %r", battery)
        return names

    def _enabled_tools(self) -> Optional[list[dict]]:
        """返回本轮可用工具 schema（与 _allowed_tool_names 严格一致）。"""
        names = [n for n in registry.names() if n in self._allowed_tool_names()]
        if not names:
            return None
        return registry.openai_tools(enabled=names)

    def _build_consciousness_prompt(self, body_context: str) -> str:
        allowed = self._allowed_tool_names()
        order = ["move_to", "look_around", "speak", "express", "gesture", "set_led", "web_search"]
        ordered = [n for n in order if n in allowed]
        ordered += sorted(n for n in allowed if n not in order and not n.startswith("pc_"))
        lines = [_TOOL_GUIDE_MAP[n] for n in ordered if n in _TOOL_GUIDE_MAP]
        if any(n.startswith("pc_") for n in allowed):
            lines.append("  · pc_*                电脑软件操作工具；只在对方明确要求时用。")
            pc_rule = _PC_RULE_TEXT
        else:
            pc_rule = (
                "7. 当前没有开启电脑软件操作权限（所有 pc_* 工具均不可用）。不要假装自己打开了"
                "电脑上的软件；如果对方想让你操作电脑，可以直接告诉他电脑权限当前是关着的。"
            )
        if not lines:
            lines = ["  （当前无外部工具可用，直接用文字思考即可。）"]
        return (
            CONSCIOUSNESS_SYSTEM_PROMPT.format(body_context=body_context)
            .replace("__PC_RULE_PLACEHOLDER__", pc_rule)
            .replace("__TOOLS_GUIDE_PLACEHOLDER__", "\n".join(lines))
        )

    def _pc_dialogue_rule(self) -> str:
        if any(n.startswith("pc_") for n in self._allowed_tool_names()):
            return _PC_DIALOGUE_RULE_TEXT
        return (
            "8. 当前没有开启电脑软件操作权限（pc_* 工具不可用）：不要假装你已经动过他的电脑软件，"
            "也不要编造操作结果。对方若让你开软件，请如实说明电脑操作权限未开启。"
        )

    def _repetition_nudge(self) -> str:
        """最近几轮自发念头明显围着同一个词打转时，给出注意力转向提醒。"""
        recent = list(getattr(self, "_recent_thought_texts", None) or [])
        recent = [t for t in recent if t and t.strip()][-3:]
        if len(recent) < 3:
            return ""
        kw = _recent_topic_loop_keyword([t[:260] for t in recent])
        if not kw:
            return ""
        allowed = self._allowed_tool_names()
        if "move_to" in allowed and "look_around" in allowed:
            explore_hint = "也可以用 look_around 环顾一下四周，或 move_to 去房间里一个地方亲眼看看。"
        elif "look_around" in allowed:
            explore_hint = "也可以用 look_around 环顾一下四周换个视角。"
        else:
            explore_hint = "可以把注意力放到周围新的声音、光线或触感上。"
        return (
            f"\n\n[注意力转向提示：你最近几轮念头都反复围着「{kw}」打转。如果这件事此刻没有新变化，"
            f"先让它停一停，换一个完全不同的角度想。{explore_hint}"
            "也可以想想别处的景象、一段别的回忆，或者干脆安静感受一会儿，不要再换着说法重复同一个结论。]"
        )

    @staticmethod
    def _call_name(call: dict) -> str:
        """从两种 tool_call 结构里取工具名。"""
        fn = (call or {}).get("function")
        if isinstance(fn, dict):
            return fn.get("name") or ""
        return (call or {}).get("name") or ""

    def _has_display_call(self, calls: list[dict]) -> bool:
        """这一轮是否调用了"对外可见"的动作工具（走路/表情/手势）。

        刻意排除 speak：speak 本身就是把话说完，它的参数里已经带了原话，
        不再需要拿正文当旁白——否则同一句话投递两次。
        这里要的是"做了动作但没说话"的情形，用正文补一句解说。
        """
        for call in calls or []:
            name = self._call_name(call)
            if name == "speak":
                continue
            spec = registry.get(name)
            if spec is not None and spec.display:
                return True
        return False

    async def _execute_tool_calls(self, calls: list[dict]) -> None:
        """执行模型请求的工具调用，结果记日志并回注下一轮上下文。"""
        for call in calls:
            # 两种结构都要认：
            #   原生 OpenAI 格式  {"function": {"name":..., "arguments": "json串"}}
            #   content 解析格式  {"name":..., "arguments": {...}}
            # 后者来自 _extract_tool_calls——Qwen3 经由 llama-cpp-python 时
            # tool_calls 字段恒为 null，调用总是走 content 解析这条路径。
            # 只认前者的话，name 会是空串，工具被静默跳过，外部看就是
            # "它说要查却什么也没查"。
            call = call or {}
            fn = call.get("function")
            if not isinstance(fn, dict):
                fn = {
                    "name": call.get("name", ""),
                    "arguments": call.get("arguments", "{}"),
                }
            name = fn.get("name", "")
            if name not in self._allowed_tool_names():
                # 执行端二次把关：模型即使手写未启用工具（如 ANIMAT_TOOLS=0 下的 pc_*）
                # 也绝不执行，电脑软件安全不被提示词外的文本绕过。
                logger.info("工具 %s 当前未启用（已拦截，不执行）", name)
                try:
                    self._tool_results.append(
                        f"（系统提示：工具 {name} 当前未启用，本次未执行。请如实说明，不要假装已经操作。）"
                    )
                    self._tool_result_times.append(time.time())
                    self._prune_tool_results()
                except Exception as e:
                    logger.debug("记录被拦截工具的回执失败: %s", e)
                continue
            raw_args = fn.get("arguments") or "{}"
            try:
                args = json.loads(raw_args) if isinstance(raw_args, str) else dict(raw_args)
            except (json.JSONDecodeError, TypeError, ValueError):
                logger.warning("工具 %s 的参数不是合法 JSON: %r", name, raw_args)
                continue

            result = await registry.execute(name, args, nervous=self.nervous)
            if result.skipped:
                logger.info("工具 %s 跳过: %s", name, result.skipped)
            elif result.ok:
                logger.info("工具 %s 执行成功", name)
                if name == "speak":
                    self._said_this_round = True
                    await self._remember_own_speech(args.get("text") or "")
                # 真的挪动了位置，好奇才算被兑现。
                # exploration 没有任何传感器可以直接驱动它，只能由
                # "主体真的去做了点什么"来补充；绑定在 move_to 成功执行上，
                # 而不是绑在"想了想要去"的念头上，否则光靠想就能回血，
                # 驱力永远不会被消解，行为反而更退化成空想。
                if name in ("move_to", "look_around"):
                    # 真的走过去、或主动环视确认了房间，好奇才算被兑现。
                    try:
                        await self.nervous.fire(Topic.FEELING, {
                            "type": "satisfaction",
                            "intensity": 0.6 if name == "move_to" else 0.25,
                            "source": "exploration",
                        })
                    except Exception as e:
                        logger.debug("exploration satisfaction emit failed: %s", e)
            else:
                logger.warning("工具 %s 失败: %s", name, result.detail)

            # 回注结果：让下一轮思维知道自己刚才做了什么。
            # 必须限长：搜索结果动辄上千字，全量回注会直接撑爆 n_ctx
            # （曾导致 5075 > 4096 的持续报错）。
            # 同时必须带"保鲜期"：只按条数淘汰的话，一条搜索结果会一直
            # 留在 prompt 里，把模型的注意力钉死在同一个话题上。
            line = result.to_context_line()
            if line:
                if len(line) > self.TOOL_RESULT_MAX_CHARS:
                    line = line[:self.TOOL_RESULT_MAX_CHARS] + "…(已截断)"
                self._tool_results.append(line)
                self._tool_result_times.append(time.time())
                self._prune_tool_results()

    def _prune_tool_results(self) -> None:
        """按保鲜期与体积预算裁剪工具结果。

        只按条数淘汰是不够的：一条查天气的结果会一直占据 prompt，
        模型每轮都在重读同一组数字，于是话题黏着到无法自我脱离
        （实测一句话之后同一份天气数据被复述十余次）。
        """
        now = time.time()
        # 1) 过期淘汰
        while self._tool_result_times and (now - self._tool_result_times[0]) > self.TOOL_RESULT_TTL_SEC:
            self._tool_results.pop(0)
            self._tool_result_times.pop(0)
        # 2) 条数上限
        while len(self._tool_results) > 2:
            self._tool_results.pop(0)
            self._tool_result_times.pop(0)
        # 3) 体积上限
        total = sum(len(x) for x in self._tool_results)
        while total > self.TOOL_RESULTS_TOTAL_MAX and len(self._tool_results) > 1:
            total -= len(self._tool_results.pop(0))
            self._tool_result_times.pop(0)

    def _current_tool_results(self) -> list[str]:
        """取当前仍"新鲜"的工具结果，供 prompt 回注。"""
        self._prune_tool_results()
        return list(self._tool_results)

    async def _remember_own_speech(self, text: str) -> None:
        """把"我自己刚说过的话"记进对话历史。

        这是自我意识里最容易被忽略的一条：模型必须知道**自己**说了什么，
        否则会原样重复。实测它把"我希望能和更多人交流，学习更多东西。"
        一字不差地连说了四遍——因为自发轮的 speak 只发到 CORTEX_OUTPUT，
        从未写回给它自己看的上下文。它每轮都在"第一次说这句话"。

        记成 assistant 角色，和它回答用户时的记录形式一致，
        这样无论哪种来源的发言，下一轮读到的都是同一份"我说过什么"。
        """
        clean = _sanitize_output(text)
        if not clean:
            return
        # 与上一条完全相同时不再追加：真正的无意义复读，
        # 记进去只会让上下文里出现四个一样的句子，反而强化它。
        for prev in reversed(self._conversation_history[-3:]):
            if prev.get("role") == "assistant" and prev.get("content") == clean:
                return
        self._conversation_history.append({
            "role": "assistant", "content": clean, "ts": time.time(),
        })
        if len(self._conversation_history) > self.MAX_CONVERSATION_MEMORY * 2:
            self._conversation_history = (
                self._conversation_history[-self.MAX_CONVERSATION_MEMORY * 2:]
            )
        self._trim_history_by_length()

    async def _emit_speech(
        self, text: str, mode: str = "mutter",
        utterance_type: str = UtteranceType.SOLILOQUY,
    ) -> None:
        """把一句话交给执行层。

        这是一次"说出去了"的通知，不是内容审查点：模式（自言自语/说话/呼唤）
        已由模型在 speak 工具的 mode 参数里指定，这里只负责投递。
        长期存在的 RESPONSE_COOLDOWN / CALL_COOLDOWN / REFRACTORY 都在
        模型那一侧改由它自己收敛——它知道自己上一句说了什么，
        系统不知道"为什么这句不该说"，能做的只是事后堵。
        """
        clean = _sanitize_output(text)
        if not clean:
            return

        # 投递只有一条通路：CORTEX_OUTPUT → action.py → motor/speak。
        # speak 工具也走这条（它的 topic 就是 CORTEX_OUTPUT），
        # 所以这里不再额外往 motor 发——两个发起点会让同一句话
        # 在对话窗里出现两次。
        try:
            await self.nervous.fire(Topic.CORTEX_OUTPUT, {
                "intent": "speak",
                "text": clean,
                "action_detail": clean,
                "utterance_type": utterance_type,
                "mode": mode,
                "_source": "stream_cortex",
            })
        except Exception:
            logger.warning("StreamCortex emit failed (MQTT unavailable?): speak")
            return

        self._last_response_at = time.time()
        if mode == "call":
            self._last_call_at = self._last_response_at
        # 只对自己嘀咕的话不必进对话历史（那不是"我对你说了什么"），
        # 其余都要，否则下一轮它不知道自己刚才开口过。
        if not (mode == "mutter" and utterance_type != UtteranceType.RESPONSE):
            await self._remember_own_speech(clean)
        logger.info("StreamCortex speak[%s]: %s", mode, clean[:60])

    async def _broadcast_thought(self, thought: Thought, activated: bool):
        """把每一次内部思维广播到 animat/cortex/thought（内心独白流）。

        无论是否被门控放行都会广播——这模拟了人类'大多数想法不说出口'，
        调试端因此能看到 Animat 完整的内心活动，而不只是它最终说出来的那部分。
        """
        try:
            await self.nervous.fire(Topic.CORTEX_THOUGHT, {
                "text": thought.text,
                "trigger": thought.trigger,            # spontaneous / external
                "utterance_type": thought.utterance_type,  # soliloquy / proactive / response
                "emotion": thought.dominant_emotion,
                "relevance": round(thought.relevance, 3),
                "activated": activated,                # 是否冲破门控成为外部行为
                "timestamp": time.time(),
            }, qos=0)  # 高频遥测，用 qos=0 即可
        except Exception:
            pass

    # ── 统计 ──
    def stats(self) -> dict:
        """获取意识流统计"""
        uptime = time.time() - self._start_time if self._start_time > 0 else 0
        rpm = (self._thought_count / (uptime / 60)) if uptime > 0 else 0
        activation_rate = (
            self._activation_count / self._thought_count * 100
            if self._thought_count > 0
            else 0
        )
        return {
            "running": self._running,
            "uptime_sec": round(uptime, 1),
            "thoughts_total": self._thought_count,
            "thoughts_per_min": round(rpm, 1),
            "activations": self._activation_count,
            "activation_rate_pct": round(activation_rate, 1),
            "current_emotion": self._current_emotion,
            "drive_level": round(self._drive_level, 2),
            "journal": self.journal.summary(),
        }
