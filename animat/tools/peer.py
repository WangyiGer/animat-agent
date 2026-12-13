"""LLM tools for the peer link.

Only speech and a read-only peer list are exposed.  There is deliberately no
"peer_move" / "peer_run" tool: a peer can be socially noticed, but cannot
drive another Animat's motors through this channel.
"""

from __future__ import annotations

import logging

from animat.tools.registry import registry
from animat.tools.spec import ParamSpec, ParamType, ToolSpec

logger = logging.getLogger("animat.tools.peer")


def register_peer_tools(peer_link) -> None:
    """Register peer tools once, bound to the live PeerLink."""
    if registry.get("peer_say") is not None:
        return

    async def _peer_say(text: str, peer_id: str = "") -> str:
        return await peer_link.say(
            str(text or ""),
            recipient_id=str(peer_id or "*"),
            require_peer=True,
        )

    def _peer_list() -> str:
        return peer_link.peer_summary()

    registry.register(ToolSpec(
        name="peer_say",
        description=(
            "向附近的另一个数字生命体说一句话。只发送给同伴，不会朗读给人类；"
            "如果附近没有同伴，会返回提示而不是假装发出去。"
        ),
        params={
            "text": ParamSpec(
                type=ParamType.STRING,
                description="1-3 句自然的话，最多 500 字。",
            ),
            "peer_id": ParamSpec(
                type=ParamType.STRING,
                description="可选：指定同伴的 agent_id；留空表示发给附近所有同伴。",
                default="",
                required=False,
            ),
        },
        handler=_peer_say,
        cooldown_sec=2.0,
        timeout_sec=5.0,
        display=False,
    ))
    registry.register(ToolSpec(
        name="peer_list",
        description="查看附近有哪些其他数字生命体。只读，不会发送消息。",
        params={},
        handler=_peer_list,
        cooldown_sec=1.0,
        timeout_sec=3.0,
        display=False,
    ))
    logger.info("同伴工具已注册: peer_say, peer_list")
