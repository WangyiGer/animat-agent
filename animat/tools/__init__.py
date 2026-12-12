"""LLM 可调用工具集。

所有执行器类工具都通过 MQTT 话题发布，执行器订阅后执行
—— 模拟器与真实硬件可互换，LLM 侧不需要任何改动。
"""

from __future__ import annotations

import logging
import os

from animat.tools.registry import ToolRegistry, ToolResult, registry
from animat.tools.spec import ParamSpec, ParamType, ToolSpec

logger = logging.getLogger("animat.tools")

_initialized = False


def init_tools(nervous=None) -> ToolRegistry:
    """注册全部工具（幂等）。

    nervous 是可选的：电脑操作要跨进程请人确认（提议走 MQTT 到前端），
    没有总线时这些工具仍会注册，只是"要确认的动作"会直接说明做不了。
    """
    global _initialized
    if _initialized:
        if nervous is not None:
            # 进程可能先初始化工具再连上总线，补一次总线引用
            try:
                from animat.tools import desktop_ui, pc

                pc._state["bus"] = nervous
                desktop_ui._state["bus"] = nervous
            except Exception:
                pass
        return registry

    from animat.tools.desktop_ui import register_desktop_ui_tools
    from animat.tools.effector import register_effector_tools
    from animat.tools.knowledge import register_knowledge_tools
    from animat.tools.pc import register_pc_tools

    register_effector_tools()
    register_knowledge_tools()
    register_pc_tools(nervous=nervous)
    register_desktop_ui_tools(nervous=nervous)

    _initialized = True
    logger.info("工具初始化完成，共 %d 个: %s", len(registry.names()), ", ".join(registry.names()))
    return registry


def tools_enabled() -> bool:
    """工具调用总开关，可用 ANIMAT_TOOLS=0 关闭。"""
    return os.getenv("ANIMAT_TOOLS", "1") not in ("0", "false", "False")


__all__ = [
    "ToolRegistry",
    "ToolResult",
    "ToolSpec",
    "ParamSpec",
    "ParamType",
    "registry",
    "init_tools",
    "tools_enabled",
]
