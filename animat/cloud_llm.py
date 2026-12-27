"""
云端 LLM 后端 — 基于 OpenAI 兼容 API (DeepSeek / 阿里云百炼 / OpenAI 等)

设计目标:
  - 接口与 LocalLLM 完全对齐，可无缝替换
  - 支持 logit_bias（Phase 2 注意力调制器核心，前提是云端 API 开放该参数）
  - 提供 tokenize 方法，供 AttentionModulator 把种子词切成 token_id
    （云端无本地 llama 对象，需用 tiktoken 或对应模型的 tokenizer）

注意:
  - logit_bias 的 token_id 必须与目标模型 tokenizer 一致。
    若云端 API 屏蔽了 logit_bias，则 Phase 2 失效，需退回 v0.1 的 prompt 注入。
  - tokenize 默认用 tiktoken (cl100k_base)，与 GPT 系列一致；DeepSeek 也用同套 BPE。
    对于非 GPT 系模型（如 Qwen），可在 CloudLLMConfig 中指定 tokenizer 库。
"""

import os
import logging
from typing import Optional
from dataclasses import dataclass

from animat.llm_backend import (
    StreamThought,
    _extract_tool_calls,
    _strip_thinking,
    _strip_tool_call_partial,
)

logger = logging.getLogger("animat.cloud_llm")


@dataclass
class CloudLLMConfig:
    api_key: str = os.getenv("OPENAI_API_KEY", "")
    base_url: str = os.getenv("OPENAI_BASE_URL", "https://api.openai.com/v1")
    model: str = os.getenv("ANIMAT_LLM_MODEL", "gpt-4o-mini")
    temperature: float = 0.7
    top_p: float = 0.9
    timeout: float = 60.0
    # tokenize 方案: "tiktoken" (默认, GPT/DeepSeek 系) 或 "auto"
    # 若模型非 GPT 系且需要精确 token_id，可后续扩展为本地 tokenizer 库
    tokenizer: str = "tiktoken"
    tokenizer_encoding: str = os.getenv("ANIMAT_TOKENIZER_ENCODING", "cl100k_base")
    # SenseNova 6.8 等推理模型默认开启深度思考；思考 token 会先吃掉
    # max_tokens，正文可能为空（finish_reason=length）。语音对话优先低延迟，
    # 默认显式关闭；需要推理时可设 ANIMAT_CLOUD_THINKING=enabled。
    thinking: str = os.getenv("ANIMAT_CLOUD_THINKING", "disabled").lower()


def _require_openai():
    try:
        from openai import OpenAI
        return OpenAI
    except ImportError:
        raise ImportError(
            "使用 CloudLLM 需要安装 openai: pip install openai>=1.0.0"
        )


def _require_tiktoken():
    try:
        import tiktoken
        return tiktoken
    except ImportError:
        raise ImportError(
            "CloudLLM 的 tokenize 需要 tiktoken（用于把种子词切成 token_id 以应用 logit_bias）。"
            "请安装: pip install tiktoken  或  uv add tiktoken"
        )


class CloudLLM:
    """
    云端 LLM 后端封装（OpenAI 兼容）

    与 LocalLLM 的差异:
      - 推理走 HTTP（openai 客户端），非本地加载
      - 无 KV cache 概念（由 API 服务端管理）
      - tokenize 通过 tiktoken（或模型 tokenizer）离线完成
      - logit_bias 若 API 不支持则静默忽略（降级为无偏置）
    """

    def __init__(self, config: Optional[CloudLLMConfig] = None):
        self.config = config or CloudLLMConfig()
        self._client = None
        self._loaded = False
        self._tokenizer = None  # tiktoken Encoding 实例

    def _thinking_extra(self) -> Optional[dict]:
        mode = (self.config.thinking or "disabled").strip().lower()
        if mode in ("disabled", "off", "false", "0", "none"):
            return {"thinking": {"type": "disabled"}}
        if mode in ("enabled", "on", "true", "1"):
            return {"thinking": {"type": "enabled"}}
        return None

    def load(self):
        """初始化 openai 客户端与 tokenizer（轻量，无模型下载）"""
        if self._loaded:
            return
        OpenAI = _require_openai()
        self._client = OpenAI(
            api_key=self.config.api_key,
            base_url=self.config.base_url,
            timeout=self.config.timeout,
            max_retries=3,
        )
        # 初始化 tokenizer
        if self.config.tokenizer == "tiktoken":
            tk = _require_tiktoken()
            try:
                self._tokenizer = tk.get_encoding(self.config.tokenizer_encoding)
            except Exception:
                self._tokenizer = tk.get_encoding("cl100k_base")
        self._loaded = True
        logger.info(
            f"Cloud LLM ready: model={self.config.model} base_url={self.config.base_url}"
        )

    def unload(self):
        self._client = None
        self._tokenizer = None
        self._loaded = False

    @property
    def ready(self) -> bool:
        return self._loaded and self._client is not None

    def tokenize(self, text: bytes, add_bos: bool = False) -> list[int]:
        """
        把文本切成 token_id，供 AttentionModulator 使用。

        llama-cpp-python 的 tokenize 接受 bytes；这里兼容该签名。
        tiktoken 接受 str，故做 bytes→str 转换。
        """
        if self._tokenizer is None:
            raise RuntimeError("CloudLLM tokenizer 未初始化，请先调用 load()")
        text_str = text.decode("utf-8") if isinstance(text, (bytes, bytearray)) else str(text)
        # tiktoken 不区分 BOS；add_bos 仅作兼容占位
        return self._tokenizer.encode_ordinary(text_str)

    def complete(
        self,
        messages: list[dict],
        max_tokens: int = 200,
        temperature: Optional[float] = None,
        top_p: Optional[float] = None,
        logit_bias: Optional[dict[int, float]] = None,
        conversation_context: Optional[list[dict]] = None,
        tools: Optional[list[dict]] = None,
        tool_results: Optional[list[str]] = None,
    ) -> dict:
        """
        非流式推理（OpenAI Chat Completions 格式）

        Returns: 与 LocalLLM.complete 相同结构的 dict
        """
        self._ensure_loaded()
        kwargs = dict(
            model=self.config.model,
            messages=messages,
            max_tokens=max_tokens,
            temperature=temperature or self.config.temperature,
            top_p=self.config.top_p if top_p is None else top_p,
        )
        if logit_bias:
            kwargs["logit_bias"] = {str(k): v for k, v in logit_bias.items()}
        thinking_extra = self._thinking_extra()
        if thinking_extra:
            kwargs["extra_body"] = thinking_extra
        try:
            resp = self._client.chat.completions.create(**kwargs)
        except Exception as e:
            # 网关不认识 thinking 时退化为默认思考模式，不要整轮失败。
            if kwargs.get("extra_body") and (
                "thinking" in str(e).lower() or "400" in str(e)
            ):
                logger.warning("云端 API 不接受 thinking 开关，已退回默认模式: %s", e)
                kwargs.pop("extra_body", None)
                resp = self._client.chat.completions.create(**kwargs)
            # 若 API 不支持 logit_bias，降级重试一次（去掉 logit_bias）
            elif logit_bias and ("logit_bias" in str(e).lower() or "400" in str(e)):
                logger.warning("云端 API 不支持 logit_bias，已降级为无偏置采样")
                kwargs.pop("logit_bias", None)
                resp = self._client.chat.completions.create(**kwargs)
            else:
                raise
        # 转换为与 LocalLLM 兼容的字典结构
        return {
            "choices": [{
                "message": {"role": "assistant", "content": resp.choices[0].message.content},
                "finish_reason": resp.choices[0].finish_reason,
            }],
            "usage": resp.usage.model_dump() if resp.usage else None,
        }

    def stream_complete(
        self,
        messages: list[dict],
        max_tokens: int = 200,
        temperature: Optional[float] = None,
        top_p: Optional[float] = None,
        logit_bias: Optional[dict[int, float]] = None,
        tools: Optional[list[dict]] = None,
        repetition_penalty: Optional[float] = None,
    ):
        """
        流式推理 — 兼容 LocalLLM 的 StreamThought 产出。

        tools 会原样交给 OpenAI 兼容接口；模型返回的 delta.tool_calls
        在流结束时汇总成一个 StreamThought.tool_calls，交给上层执行。
        部分模型仍会把调用写在 content 的 <tool_call> 标签里，这里同样兜底解析。

        repetition_penalty 会映射为 OpenAI 兼容接口支持的防复读参数
        （frequency_penalty 与 presence_penalty）；若网关不接受，下方会
        自动去掉这两个参数降级重试，不会导致整轮失败。
        """
        self._ensure_loaded()
        kwargs = dict(
            model=self.config.model,
            messages=messages,
            max_tokens=max_tokens,
            temperature=temperature or self.config.temperature,
            top_p=self.config.top_p if top_p is None else top_p,
            stream=True,
        )
        if repetition_penalty is not None and float(repetition_penalty) > 1.0:
            excess = min(0.8, max(0.0, float(repetition_penalty) - 1.0))
            kwargs["presence_penalty"] = round(min(0.6, excess * 3.0), 3)
            kwargs["frequency_penalty"] = round(min(0.4, excess * 2.0), 3)
        if logit_bias:
            kwargs["logit_bias"] = {str(k): v for k, v in logit_bias.items()}
        if tools:
            kwargs["tools"] = tools
            kwargs["tool_choice"] = "auto"
        thinking_extra = self._thinking_extra()
        if thinking_extra:
            kwargs["extra_body"] = thinking_extra
        # 顺序降级网关可能不认识的参数（thinking -> logit_bias -> penalty -> tools）。
        # 用循环而不是在 except 分支里嵌套重试：若网关同时拒绝 thinking 和 penalty，
        # 弹掉 extra_body 后重试再次报 400 时，还能继续命中 penalty 分支，不会把
        # 第二次 400 直接漏给上层。每轮都至少 pop 掉一个参数，必然终止。
        while True:
            try:
                stream = self._client.chat.completions.create(**kwargs)
                break
            except Exception as e:
                msg = str(e).lower()
                if kwargs.get("extra_body") and ("thinking" in msg or "400" in msg):
                    logger.warning("云端 API 不接受 thinking 开关，已退回默认模式: %s", e)
                    kwargs.pop("extra_body", None)
                    continue
                if logit_bias and ("logit_bias" in msg or "400" in msg):
                    logger.warning("云端 API 不支持 logit_bias，已降级为无偏置采样")
                    kwargs.pop("logit_bias", None)
                    continue
                if (
                    ("frequency_penalty" in kwargs or "presence_penalty" in kwargs)
                    and ("penalty" in msg or "400" in msg)
                ):
                    logger.warning("云端 API 不接受 penalty 参数，已降级为普通采样重试")
                    kwargs.pop("frequency_penalty", None)
                    kwargs.pop("presence_penalty", None)
                    continue
                if tools and ("tool" in msg or "400" in msg):
                    # 模型/网关不支持 tools 时退回纯文本，不要整轮失败。
                    logger.warning("云端 API 不支持 tools，本轮退化为纯文本输出: %s", e)
                    kwargs.pop("tools", None)
                    kwargs.pop("tool_choice", None)
                    continue
                raise

        accumulated = ""
        last_stripped = ""
        yielded_any = False
        last_finish_reason = "stop"
        pending_calls: dict[int, dict] = {}
        for chunk in stream:
            if not chunk.choices:
                continue
            choice = chunk.choices[0]
            if getattr(choice, "finish_reason", None):
                last_finish_reason = choice.finish_reason
            delta = getattr(choice, "delta", None)
            if delta is None:
                continue

            # OpenAI 流式 tool_calls 按 index 分片到达：name 可能只在首片，
            # arguments 会被切成多片；必须按 index 累积，不能覆盖。
            for tc in getattr(delta, "tool_calls", None) or []:
                idx = getattr(tc, "index", 0)
                slot = pending_calls.setdefault(
                    idx,
                    {
                        "id": getattr(tc, "id", None) or f"call_{idx}",
                        "type": "function",
                        "function": {"name": "", "arguments": ""},
                    },
                )
                fn = getattr(tc, "function", None)
                if fn is not None:
                    if getattr(fn, "name", None):
                        slot["function"]["name"] += fn.name
                    if getattr(fn, "arguments", None):
                        slot["function"]["arguments"] += fn.arguments

            content = getattr(delta, "content", None) or ""
            if not content:
                continue
            accumulated += content
            stripped = _strip_tool_call_partial(_strip_thinking(accumulated))
            new_part = stripped[len(last_stripped):]
            last_stripped = stripped
            if not new_part:
                continue
            # 中间片段一律标 is_finished=False；统一在循环结束后发唯一一帧
            # is_finished=True，把剥离完所有（含截断半截）标签的最终正文交给上层。
            yield StreamThought(
                token_text=new_part,
                token_id=-1,
                accumulated_text=stripped,
                is_finished=False,
                finish_reason=None,
            )
            yielded_any = True

        # 汇总工具调用：原生 delta.tool_calls 优先；否则解析正文里的
        # <tool_call>{json}</tool_call> 或 <｜DSML｜tool_call>... 兜底。
        if not pending_calls:
            text_calls, final_text = _extract_tool_calls(_strip_thinking(accumulated))
            for i, call in enumerate(text_calls):
                pending_calls[i] = call
            final_clean = final_text
        else:
            # 有原生调用时也要把正文里可能夹杂的标签剥干净
            final_clean = _strip_tool_call_partial(_strip_thinking(accumulated))

        if pending_calls:
            ordered = [pending_calls[i] for i in sorted(pending_calls)]
            yield StreamThought(
                token_text="",
                token_id=-1,
                accumulated_text=final_clean,
                is_finished=True,
                finish_reason="tool_calls",
                tool_calls=ordered,
                raw_text=accumulated,
            )
            return

        # 无论中途是否吐过正文，都发一个 is_finished=True 的最终帧；
        # 防止上层 _run_llm_preemptible 因最后一帧是中间片段而漏掉收尾清洗。
        yield StreamThought(
            token_text="",
            token_id=-1,
            accumulated_text=_strip_tool_call_partial(_strip_thinking(accumulated)),
            is_finished=True,
            finish_reason=last_finish_reason or "stop",
            raw_text=accumulated,
        )

    def stream_think(
        self,
        system_prompt: str,
        context_memories: list[str],
        sensor_context: str,
        max_tokens: int = 100,
        logit_bias: Optional[dict[int, float]] = None,
        conversation_context: Optional[list[dict]] = None,
        tools: Optional[list[dict]] = None,
        tool_results: Optional[list[str]] = None,
        temperature: Optional[float] = None,
        top_p: Optional[float] = None,
        repetition_penalty: Optional[float] = None,
    ):
        """
        恒常意识流核心方法: 产生一个"思维"（与 LocalLLM 同签名）。

        tools 会随请求下发；原生 delta.tool_calls 与 content 里的
        <tool_call> 标签都会在 stream_complete 结束时汇总成结构化调用。
        最近对话与工具结果也会拼进上下文，避免内心独白和刚发生的事割裂。
        """
        messages = [{"role": "system", "content": system_prompt}]

        # 最近的对话历史：让自发思维接得上刚才聊过什么
        if conversation_context:
            messages.extend(conversation_context[-6:])

        context_parts = []
        if context_memories:
            context_parts.append("## 最近的记忆:\n" + "\n".join(f"- {m}" for m in context_memories))
        if sensor_context:
            context_parts.append("## 身体感觉:\n" + sensor_context)
        if tool_results:
            context_parts.append("## 刚才做过的事:\n" + "\n".join(f"- {r}" for r in tool_results))

        # 结尾指令与本地后端保持一致：只有两种出口——写想法，或调用工具。
        # （这里曾要求"先 <intent> 标签，再写想法"，那套标签已整体移除，
        # 两套语法并存会让模型挑省事的那条，而不是真的去动。）
        if tools:
            tail = (
                "\n\n现在产生一个简短的内部想法。只想要点什么就写一两句；"
                "真想动手去做，就输出 <tool_call> 调用工具，本轮不必再写想法："
            )
        else:
            # 没有可用工具时必须明确禁止，否则模型会反复吐 <tool_call> 空转
            tail = (
                "\n\n现在产生一个简短的内部想法，用一两句写下来。"
                "本轮没有任何可用工具，不要输出 <tool_call>："
            )
        if context_parts:
            messages.append({
                "role": "user",
                "content": "\n\n".join(context_parts) + tail
            })
        else:
            messages.append({
                "role": "user",
                "content": tail.strip()
            })

        return self.stream_complete(
            messages=messages,
            max_tokens=max_tokens,
            # Phase 2c: 代谢状态传入的 temperature 优先；未传时维持旧默认。
            temperature=(
                self.config.temperature * 1.2
                if temperature is None
                else temperature
            ),
            top_p=top_p,
            repetition_penalty=repetition_penalty,
            # 云端 API 不支持 token 级 logit_bias，传了只会 400 再重试，白白多一轮
            logit_bias=None,
            tools=tools,
        )

    def _ensure_loaded(self):
        if not self._loaded:
            self.load()
