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

        repetition_penalty 仅为与 LocalLLM 保持同一调用签名而接受：
        OpenAI 兼容接口没有 repeat_penalty 这一概念，云端的复读抑制
        交给 frequency/presence penalty 的网关默认值，这里不发送。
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
        if logit_bias:
            kwargs["logit_bias"] = {str(k): v for k, v in logit_bias.items()}
        if tools:
            kwargs["tools"] = tools
            kwargs["tool_choice"] = "auto"
        thinking_extra = self._thinking_extra()
        if thinking_extra:
            kwargs["extra_body"] = thinking_extra
        try:
            stream = self._client.chat.completions.create(**kwargs)
        except Exception as e:
            if kwargs.get("extra_body") and (
                "thinking" in str(e).lower() or "400" in str(e)
            ):
                logger.warning("云端 API 不接受 thinking 开关，已退回默认模式: %s", e)
                kwargs.pop("extra_body", None)
                stream = self._client.chat.completions.create(**kwargs)
            elif logit_bias and ("logit_bias" in str(e).lower() or "400" in str(e)):
                logger.warning("云端 API 不支持 logit_bias，已降级为无偏置采样")
                kwargs.pop("logit_bias", None)
                stream = self._client.chat.completions.create(**kwargs)
            elif tools and ("tool" in str(e).lower() or "400" in str(e)):
                # 模型/网关不支持 tools 时退回纯文本，不要整轮失败。
                logger.warning("云端 API 不支持 tools，本轮退化为纯文本输出: %s", e)
                kwargs.pop("tools", None)
                kwargs.pop("tool_choice", None)
                stream = self._client.chat.completions.create(**kwargs)
            else:
                raise

        accumulated = ""
        last_stripped = ""
        yielded_any = False
        pending_calls: dict[int, dict] = {}
        for chunk in stream:
            if not chunk.choices:
                continue
            choice = chunk.choices[0]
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
            finish_reason = choice.finish_reason
            yielded_any = True
            yield StreamThought(
                token_text=new_part,
                token_id=-1,
                accumulated_text=stripped,
                is_finished=finish_reason is not None,
                finish_reason=finish_reason,
            )

        # 汇总工具调用：原生分片优先，content 里的 <tool_call> 兜底。
        if not pending_calls and "<tool_call>" in accumulated:
            text_calls, _ = _extract_tool_calls(accumulated)
            for i, call in enumerate(text_calls):
                pending_calls[i] = call

        if pending_calls:
            final_text = _extract_tool_calls(_strip_thinking(accumulated))[1]
            yield StreamThought(
                token_text="",
                token_id=-1,
                accumulated_text=final_text,
                is_finished=True,
                finish_reason="tool_calls",
                tool_calls=[pending_calls[i] for i in sorted(pending_calls)],
            )
            return

        # 整轮都被 <think> 吃掉时，调用方需要知道"确实生成了但没有正文"。
        if not yielded_any:
            yield StreamThought(
                token_text="",
                token_id=-1,
                accumulated_text=_strip_tool_call_partial(_strip_thinking(accumulated)),
                is_finished=True,
                finish_reason="stop",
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
