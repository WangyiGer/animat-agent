"""桌面 UI 操作 —— 基于开源项目 vercel-labs/agent-desktop。

为什么用它的思路：它不截屏、不做像素匹配，而是读 Windows 的 UI Automation
可访问性树，每个元素带一个 ref，点按一律走语义动作（默认 headless，不移动
鼠标、不抢前台）。这跟本项目的硬约束一致：我们不做"截全屏 + 猜坐标"。

设计约束：
  - 只能碰 agent_apps.json 里 ui_allow 列出的软件，窗口 id 必须来自 list-windows
  - 只能操作"刚才 snapshot 过"的元素（ref 带快照 id，快照过期 CLI 会拒绝）
  - 会改变界面状态的动作（点击/输入/按键）都要人工确认；滚动不用
  - 所有阻塞调用丢线程，超时不拖垮意识流
  - 输出给模型的文本一律截断，避免整棵树塞爆上下文
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import platform
import re
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import Any, Optional

from animat.tools import pc as pc_tools
from animat.tools.registry import registry
from animat.tools.spec import ParamSpec, ParamType, ToolSpec

logger = logging.getLogger("animat.tools.desktop_ui")

IS_WINDOWS = sys.platform == "win32"
CREATE_NO_WINDOW = 0x08000000

# 本地安装的 agent-desktop（npm 包）；可用 ANIMAT_DESKTOP_CLI 指向自建/其他版本
DEFAULT_PKG_DIR = Path.home() / "NLB-work" / "tools" / "agent-desktop" / "node_modules" / "agent-desktop"
MAX_TREE_LINES = 45
MAX_TREE_CHARS = 1600
REF_RE = re.compile(r"^@([A-Za-z0-9]+):e\d+$")

_state: dict[str, Any] = {
    "snapshot_app": {},  # snapshot_id -> app_name
    "snapshot_window": {},  # snapshot_id -> window_id
    # app_id -> {"texts": set[str], "prompt": str, "at": float, "trusted": bool}
    "reply_baseline": {},
    # app_id -> 正在等回复的后台任务；同一软件只保留一个
    "reply_watchers": {},
    # app_id -> 最近一次已经读到的回复，避免 watcher 和主动读取重复播报
    "reply_last": {},
}

ACTIONS = ["click", "double-click", "right-click", "type", "set-value", "press", "scroll"]
CONFIRM_ACTIONS = {"click", "double-click", "right-click", "type", "set-value", "press"}

# 读 GUI agent 回复时，只认真正承载文字的角色。document 常常是代码编辑区，
# 不纳入，避免把整份源码当成“它说的话”。
TEXT_ROLES = {"statictext", "text", "paragraph", "richtext", "label", "listitem"}
UI_NOISE = {
    "chat", "send", "stop", "new chat", "settings", "copy", "insert", "retry",
    "undo", "redo", "accept", "reject", "ask", "agent", "edit", "file", "files",
    "problems", "output", "terminal", "debug console", "explorer", "search",
    "source control", "extensions", "run", "view", "help", "close", "minimize",
    "maximize", "thinking", "working", "generating", "loading",
    "对话", "发送", "停止", "新对话", "设置", "复制", "插入", "重试", "撤销",
    "接受", "拒绝", "提问", "智能体", "编辑", "文件", "终端", "输出", "搜索",
    "资源管理器", "扩展", "帮助", "关闭", "最小化", "最大化", "思考中", "生成中",
}

# 判断“它是不是还在跑”的信号。只在没有发送按钮、但出现停止按钮时才算，
# 避免把常驻的 Stop 菜单项误当成正在生成。
STOP_NAMES = {
    "stop", "stop generation", "cancel", "abort",
    "停止", "停止生成", "取消", "中止",
}
SEND_NAMES = {"send", "submit", "run", "发送", "提交", "运行"}
WORKING_PHRASES = (
    "thinking", "working", "generating", "running", "processing",
    "正在思考", "正在生成", "正在运行", "处理中", "生成中", "思考中",
)


# ─────────────────── CLI 调用 ───────────────────


def _cli_argv() -> list[str]:
    raw = os.environ.get("ANIMAT_DESKTOP_CLI")
    base = Path(raw) if raw else DEFAULT_PKG_DIR
    if base.is_dir():
        arch = "arm64" if platform.machine().lower() in ("arm64", "aarch64") else "x64"
        exe = base / "bin" / f"agent-desktop-win32-{arch}.exe"
        if exe.exists():
            return [str(exe)]
        return ["node", str(base / "bin" / "agent-desktop")]
    return [str(base)]


def _call(args: list[str], timeout: float = 25.0) -> dict:
    """跑一条 agent-desktop 命令，返回它的 JSON envelope。"""
    argv = _cli_argv() + args
    try:
        proc = subprocess.run(
            argv,
            capture_output=True,
            timeout=timeout,
            creationflags=CREATE_NO_WINDOW,
        )
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": {"code": "TIMEOUT", "message": f"超过 {timeout:.0f} 秒没有返回"}}
    except Exception as exc:  # CLI 不在、权限不足等
        return {"ok": False, "error": {"code": "LAUNCH_FAILED", "message": str(exc)}}

    out = pc_tools._decode(proc.stdout or b"")
    for line in out.splitlines():
        line = line.strip()
        if line.startswith("{"):
            try:
                return json.loads(line)
            except json.JSONDecodeError:
                continue
    err = pc_tools._decode(proc.stderr or b"").strip()[:300]
    return {"ok": False, "error": {"code": "NO_JSON", "message": err or out.strip()[:300] or "没有输出"}}


def _err_text(env: dict) -> str:
    err = env.get("error") or {}
    msg = str(err.get("message") or "未知错误")
    code = str(err.get("code") or "")
    text = f"{code}: {msg}" if code else msg
    details = err.get("details") or {}
    cands = details.get("candidates") or []
    if cands:
        brief = [f"{c.get('id')} \"{c.get('title')}\"" for c in cands[:4]]
        text += "；可选窗口：" + "，".join(brief)
    return text


def _ui_allow() -> list[str]:
    cfg = pc_tools._load_config()
    raw = cfg.get("ui_allow") or []
    return [str(x).strip().lower() for x in raw if str(x).strip()]


def _allowed(app_name: str) -> bool:
    return str(app_name or "").strip().lower() in _ui_allow()


# ─────────────────── 读界面 ───────────────────


async def _pc_ui_windows() -> str:
    env = await asyncio.to_thread(_call, ["list-windows"], 20.0)
    if not env.get("ok"):
        return f"读窗口列表失败（{_err_text(env)}）。"

    rows = [w for w in (env.get("data") or []) if w.get("visible") and w.get("accessible")]
    rows = [w for w in rows if _allowed(w.get("app_name") or "")]
    if not rows:
        allow = "、".join(_ui_allow()) or "（白名单是空的）"
        return f"现在白名单里的软件都没有可见窗口。白名单：{allow}"

    lines = []
    for w in rows[:10]:
        mark = "（当前前台）" if w.get("is_focused") else ""
        lines.append(f"· {w.get('app_name')} <{w.get('id')}> 「{w.get('title') or ''}」{mark}")
    more = f"\n（还有 {len(rows) - 10} 个没列出）" if len(rows) > 10 else ""
    return f"我能操作的窗口：\n" + "\n".join(lines) + more + "\n要对哪个窗口动手，先 snapshot 它。"


def _flatten(tree: dict, budget: list[int]) -> list[str]:
    """把可访问性树压成给模型看的行。budget[0] 是还能输出几行。"""
    out: list[str] = []

    def walk(node: dict, depth: int) -> None:
        if budget[0] <= 0:
            return
        ref = node.get("ref_id")
        if ref:
            name = (node.get("name") or "").strip()
            role = node.get("role") or "?"
            acts = "/".join((node.get("available_actions") or [])[:4])
            indent = "  " * min(depth, 3)
            label = f' "{name}"' if name else ""
            line = f"{indent}{ref} {role}{label}" + (f" [{acts}]" if acts else "")
            out.append(line)
            budget[0] -= 1
        for child in node.get("children") or []:
            walk(child, depth + 1)

    walk(tree, 0)
    return out


async def _pc_ui_snapshot(window: str) -> str:
    wid = str(window or "").strip()
    if not re.match(r"^w-\d+$", wid):
        return "窗口 id 不对。先调 pc_ui_windows 拿 w- 开头的 id。"

    env = await asyncio.to_thread(
        _call,
        ["snapshot", "--window-id", wid, "--compact", "--max-depth", "6", "-i"],
        30.0,
    )
    # 刚启动的窗口常有一瞬间不响应消息，隔一秒再看一次就够了
    if not env.get("ok") and (env.get("error") or {}).get("code") == "APP_UNRESPONSIVE":
        await asyncio.sleep(1.0)
        env = await asyncio.to_thread(
            _call,
            ["snapshot", "--window-id", wid, "--compact", "--max-depth", "6", "-i"],
            30.0,
        )
    if not env.get("ok"):
        return f"读不了这个窗口（{_err_text(env)}）。"

    data = env.get("data") or {}
    app = str(data.get("app") or "")
    if not _allowed(app):
        return f"{app} 不在我能操作的白名单里。"
    sid = str(data.get("snapshot_id") or "")
    if sid:
        _state["snapshot_app"][sid] = app
        _state["snapshot_window"][sid] = wid

    tree = data.get("tree") or {}
    budget = [MAX_TREE_LINES]
    lines = _flatten(tree, budget)
    text = f"{app} 窗口 {wid} 快照 {sid}，共 {data.get('ref_count')} 个可操作元素：\n" + "\n".join(lines)
    dropped = int(data.get("ref_count") or 0) - len(lines)
    if dropped > 0:
        text += f"\n（还有约 {dropped} 个没列出来，要更细可以让我单独看某个区域）"
    if len(text) > MAX_TREE_CHARS:
        text = text[:MAX_TREE_CHARS] + "\n…（截断）"
    return text


# ─────────────────── 动界面 ───────────────────


def _ref_owner(ref: str) -> tuple[Optional[str], Optional[str]]:
    m = REF_RE.match(ref or "")
    if not m:
        return None, None
    sid = m.group(1)
    return _state["snapshot_app"].get(sid), _state["snapshot_window"].get(sid)


def _build_args(ref: str, action: str, text: str, direction: str, amount: int, window: str) -> list[str]:
    if action == "click":
        return ["click", ref]
    if action == "double-click":
        return ["double-click", ref]
    if action == "right-click":
        return ["right-click", ref]
    if action == "type":
        return ["type", ref, text]
    if action == "set-value":
        return ["set-value", ref, text]
    if action == "scroll":
        return ["scroll", ref, "--direction", direction, "--amount", str(int(amount))]
    if action == "press":
        return ["press", text, "--window-id", window]
    return []


async def _pc_ui_act(ref: str, action: str, text: str = "", direction: str = "down", amount: int = 3) -> str:
    app, window = _ref_owner(ref)
    if not app:
        return "这个 ref 我不认识（可能快照过期了）。先 snapshot 窗口拿新的 ref。"
    if not _allowed(app):
        return f"{app} 不在我能操作的白名单里。"
    if action in ("type", "set-value", "press") and not str(text or "").strip():
        return "你没说要输入/按什么。"

    if action in CONFIRM_ACTIONS:
        meta = {"id": app, "label": app}
        allowed = await pc_tools._ask(
            "ui",
            meta,
            f"操作 {app}：{action}",
            f"ref {ref}" + (f"，内容：{text[:80]}" if text else ""),
        )
        if allowed is None:
            return f"你没点头，我就没动 {app}。"
        if not allowed:
            return f"好，{app} 我不碰。"

    args = _build_args(ref, action, str(text or ""), direction, amount, window or "")
    env = await asyncio.to_thread(_call, args, 35.0)
    if not env.get("ok"):
        return f"{app} 的 {action} 没成功（{_err_text(env)}）。要不再 snapshot 一次？"

    data = env.get("data") or {}
    changed = data.get("changed") or data.get("elements_changed")
    tail = f"，界面有 {changed} 处变化" if isinstance(changed, int) and changed else ""
    return f"{app} 的 {action} 做完了{tail}。想确认效果就再 snapshot 一次。"


async def _pc_ui_read(ref: str, property: str = "text") -> str:
    """读一个元素的内容（输入框里的字、按钮上的文案），只读不改。"""
    app, _ = _ref_owner(ref)
    if not app:
        return "这个 ref 我不认识（可能快照过期了）。先 snapshot 窗口拿新的 ref。"
    if not _allowed(app):
        return f"{app} 不在我能操作的白名单里。"
    env = await asyncio.to_thread(_call, ["get", ref, "--property", property], 20.0)
    if not env.get("ok"):
        return f"读不出来（{_err_text(env)}）。"
    data = env.get("data") or {}
    val = data.get(property)
    if val in (None, "", []):
        return f"{app} 这个元素没有 {property} 内容。"
    return f"{app} 的 {property}：{str(val)[:300]}"


# ─────────────────── 一句话派活（GUI agent） ───────────────────


def _norm_action(value: Any) -> str:
    return re.sub(r"[^a-z0-9]", "", str(value or "").lower())


def _norm_role(value: Any) -> str:
    return re.sub(r"[^a-z0-9]", "", str(value or "").lower())


def _node_area(node: dict) -> float:
    bounds = node.get("bounds") or {}
    if not isinstance(bounds, dict):
        return 0.0
    try:
        return max(0.0, float(bounds.get("width") or 0)) * max(0.0, float(bounds.get("height") or 0))
    except (TypeError, ValueError):
        return 0.0


def _pick_text_target(tree: dict) -> Optional[dict]:
    """从快照树里挑一个最像'对话框输入框'的元素。

    宁可找不到也不乱选：代码编辑区通常是 document，绝不往那里打字。
    """
    chat_hints = ("chat", "ask", "message", "prompt", "输入", "对话", "提问", "告诉", "指令", "问题", "发送")
    bad_hints = ("search", "find", "搜索", "查找", "url", "address", "地址栏", "terminal", "终端",
                 "output", "输出", "console", "调试", "debug")
    strong_roles = {"edit", "textbox", "textfield", "richtextbox", "textarea"}
    soft_roles = {"combobox", "searchbox", "document"}
    candidates: list[dict] = []

    def walk(node: dict, depth: int = 0, blocked: bool = False) -> None:
        if not isinstance(node, dict):
            return
        ref = str(node.get("ref_id") or "")
        role = _norm_role(node.get("role"))
        name = str(node.get("name") or "").strip()
        low_name = name.lower()
        chat_hit = any(h in low_name for h in chat_hints)
        bad_hit = any(h in low_name for h in bad_hints)
        if role == "document" and not chat_hit:
            # 代码编辑区也是 document；它和它的子树都不碰
            blocked = True
        if bad_hit and not chat_hit:
            # 搜索框、终端、输出面板整棵子树都不碰
            blocked = True
        if ref and not blocked:
            actions = {_norm_action(a) for a in (node.get("available_actions") or [])}
            interactive = "type" in actions or "setvalue" in actions
            if interactive and role in strong_roles:
                score = 8
            elif interactive and role in soft_roles:
                score = 4
            elif role in strong_roles:
                score = 5
            else:
                score = 0
            if "type" in actions:
                score += 5
            if "setvalue" in actions:
                score += 4
            if chat_hit:
                score += 6
            if bad_hit and not chat_hit:
                score -= 8
            if role == "document" and not chat_hit:
                score -= 6
            if not name:
                score += 1
            score += min(6.0, _node_area(node) / 50000.0)
            if score >= 8:
                candidates.append({
                    "ref": ref,
                    "role": role,
                    "name": name,
                    "actions": sorted(actions),
                    "score": round(score, 2),
                    "area": _node_area(node),
                    "depth": depth,
                })
        for child in node.get("children") or []:
            walk(child, depth + 1, blocked)

    walk(tree or {})
    if not candidates:
        return None
    candidates.sort(key=lambda c: (c["score"], c["area"], c["depth"]), reverse=True)
    return candidates[0]


# ─────────────────── 读 GUI agent 的回复 ───────────────────


def _reply_text(value: Any) -> str:
    """把可访问性节点里的文本压成一行，便于去重和对比。"""
    return re.sub(r"\s+", " ", str(value or "")).strip()


def _reply_candidates(matches: list[dict], baseline: set[str], prompt: str, limit: int = 20) -> list[str]:
    """从当前界面文字里挑出“这次新出现的、像回复的内容”。

    只做保守筛选：不认按钮/菜单/滚动条，不认已知 UI 文案，不认之前就存在的
    文字，不认用户刚发出去的那句话。宁可漏读，也不要把界面标题当成回复。
    """
    prompt_norm = _reply_text(prompt)
    out: list[str] = []
    for match in matches or []:
        if not isinstance(match, dict):
            continue
        role = _norm_role(match.get("role"))
        if role not in TEXT_ROLES:
            continue
        for raw in (match.get("name"), match.get("value")):
            text = _reply_text(raw)
            if len(text) < 6 or text.isdigit():
                continue
            if text.lower() in UI_NOISE:
                continue
            if text in baseline:
                continue
            if prompt_norm and (
                text == prompt_norm
                or (prompt_norm in text and len(text) <= len(prompt_norm) + 12)
            ):
                continue
            if text in out:
                continue
            out.append(text[:1200])
            if len(out) >= limit:
                return out
    return out


def _agent_is_working(matches: list[dict]) -> bool:
    """从可访问性树判断 GUI agent 现在是不是还在生成。

    保守规则：出现“停止/取消”按钮，并且没有“发送/提交”按钮时才算在跑；
    静态文案里的“正在生成/Thinking”也算强信号。常驻 Stop 菜单项不会误报。
    """
    stop = False
    send = False
    for match in matches or []:
        if not isinstance(match, dict):
            continue
        role = _norm_role(match.get("role"))
        name = _reply_text(match.get("name")).lower()
        value = _reply_text(match.get("value")).lower()
        if role == "button":
            if name in STOP_NAMES:
                stop = True
            elif name in SEND_NAMES:
                send = True
        if role in TEXT_ROLES:
            text = f"{name} {value}"
            if any(phrase in text for phrase in WORKING_PHRASES):
                return True
    return stop and not send


async def _find_matches(window: str) -> tuple[list[dict], dict]:
    """用 find 枚举窗口里的可访问性元素。只读，不移动焦点。"""
    env = await asyncio.to_thread(
        _call,
        ["find", "--window-id", window, "--limit", "0", "--timeout-ms", "8000"],
        35.0,
    )
    if not env.get("ok"):
        return [], env
    data = env.get("data") or {}
    rows = data.get("matches") or []
    return [row for row in rows if isinstance(row, dict)], env


async def _capture_reply_baseline(meta: dict, window: str, prompt: str) -> bool:
    """在发话之前记下界面里已有的文字，之后只读新出现的部分。"""
    matches, env = await _find_matches(window)
    app_id = str(meta.get("id") or "")
    if not env.get("ok"):
        _state["reply_baseline"][app_id] = {
            "texts": set(),
            "prompt": _reply_text(prompt),
            "at": time.time(),
            "trusted": False,
        }
        logger.warning("agent reply baseline failed: %s", _err_text(env))
        return False

    baseline: set[str] = set()
    for match in matches:
        for raw in (match.get("name"), match.get("value")):
            text = _reply_text(raw)
            if text:
                baseline.add(text)
    _state["reply_baseline"][app_id] = {
        "texts": baseline,
        "prompt": _reply_text(prompt),
        "at": time.time(),
        "trusted": True,
    }
    _state["reply_last"].pop(app_id, None)
    _cancel_agent_watch(app_id)
    return True


def _cancel_agent_watch(app_id: str) -> None:
    task = _state["reply_watchers"].pop(str(app_id), None)
    if task is not None and not task.done() and task is not asyncio.current_task():
        task.cancel()


def _start_agent_watch(meta: dict, window: str, prompt: str) -> None:
    """发完话后开一个静默 watcher，等它回话后主动报一张卡。

    不占着对话：模型可以继续聊天，watcher 在后台每 5 秒看一次，
    读到稳定回复后通过 pc_result 卡片+意识流备注交回来。
    """
    app_id = str(meta.get("id") or "")
    if not app_id:
        return
    _cancel_agent_watch(app_id)
    task = asyncio.create_task(_watch_agent_reply(meta, window, app_id, prompt))
    _state["reply_watchers"][app_id] = task


async def _watch_agent_reply(meta: dict, window: str, app_id: str, prompt: str) -> None:
    timeout = max(30, min(900, int(os.getenv("ANIMAT_AGENT_WATCH_SECONDS", "300"))))
    interval = max(0.2, min(30.0, float(os.getenv("ANIMAT_AGENT_WATCH_INTERVAL", "5"))))
    started = time.time()
    last_text = ""
    stable = 0
    saw_working = False
    idle_after_work = 0
    try:
        while time.time() - started < timeout:
            info = _state["reply_baseline"].get(app_id)
            if not isinstance(info, dict) or not info.get("trusted"):
                return
            matches, env = await _find_matches(window)
            if env.get("ok"):
                working = _agent_is_working(matches)
                if working:
                    saw_working = True
                    idle_after_work = 0
                elif saw_working:
                    idle_after_work += 1

                candidates = _reply_candidates(
                    matches,
                    set(info.get("texts") or set()),
                    str(info.get("prompt") or prompt),
                )
                text = "\n".join(candidates).strip()
                if len(text) >= 8:
                    if text == last_text:
                        stable += 1
                    else:
                        last_text = text
                        stable = 0
                    if stable >= 2:
                        break
                else:
                    last_text = ""
                    stable = 0
                    # 看到它跑过、又停了，但界面一直没给新文字：可能是报错/被中止。
                    if saw_working and idle_after_work >= 2:
                        break
            await asyncio.sleep(interval)

        if not last_text:
            if saw_working and idle_after_work >= 2:
                await pc_tools._report(
                    uuid.uuid4().hex[:8],
                    f"{meta.get('label')} 停了，但这段时间没读到它的新回复。",
                    True,
                    stopped=True,
                    announce_text=f"{meta.get('label')} 停了，我没读到回复。",
                )
            return
        _state["reply_last"][app_id] = last_text
        await pc_tools._report(
            uuid.uuid4().hex[:8],
            f"{meta.get('label')} 回复：{last_text[:180]}",
            True,
            announce_text=f"{meta.get('label')} 回你了。",
        )
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.warning("等待 %s 回复失败: %s", meta.get("id"), exc)
    finally:
        if _state["reply_watchers"].get(app_id) is asyncio.current_task():
            _state["reply_watchers"].pop(app_id, None)


async def _pc_agent_read(app: str, timeout: int = 25) -> str:
    """读完 GUI agent 刚才的回复。

    不靠截屏：把发话前的界面文字做基准，之后只挑新出现的静态文本。
    连续两次读到同一段内容就认为它说完了；超时就如实说没读到。
    """
    meta = pc_tools._app(app)
    if meta is None:
        return f"没有 {app} 这个软件。"
    if not _allowed(meta.get("image")):
        return f"{meta.get('label')} 不在我能操作界面的白名单里。"

    app_id = str(meta.get("id") or "")
    info = _state["reply_baseline"].get(app_id)
    if not isinstance(info, dict) or not info.get("trusted"):
        return f"我还没有 {meta.get('label')} 这次对话的文字基准。先用 pc_agent_prompt 发一句话，我才能只读它新回的内容。"

    cached = _state["reply_last"].get(app_id)
    if cached:
        return f"{meta.get('label')} 刚才回了：\n{cached[:1600]}"

    win = await _visible_window(meta)
    if not win:
        return f"现在没看到 {meta.get('label')} 的窗口，没法读回复。"
    wid = str(win.get("id") or "")
    if not re.match(r"^w-\d+$", wid):
        return f"{meta.get('label')} 的窗口 id 不对（{wid}）。"

    timeout = max(5, min(60, int(timeout or 25)))
    deadline = time.time() + timeout
    last_text = ""
    stable = 0
    last_err = ""
    last_working = False
    logged = False
    while True:
        matches, env = await _find_matches(wid)
        if not env.get("ok"):
            last_err = _err_text(env)
        else:
            last_working = _agent_is_working(matches)
            candidates = _reply_candidates(
                matches,
                set(info.get("texts") or set()),
                str(info.get("prompt") or ""),
            )
            text = "\n".join(candidates).strip()
            if len(text) >= 8:
                if text == last_text:
                    stable += 1
                else:
                    last_text = text
                    stable = 0
                if stable >= 2:
                    break
            else:
                last_text = ""
                stable = 0

        if time.time() >= deadline:
            break
        if not logged:
            await pc_tools._progress(f"正在等 {meta.get('label')} 回话…", True)
            logged = True
        await asyncio.sleep(1.5)

    if logged:
        await pc_tools._progress("", False)
    if last_text:
        _state["reply_last"][app_id] = last_text
        _cancel_agent_watch(app_id)
        suffix = "\n（内容太长，后面截掉了）" if len(last_text) > 1600 else ""
        return f"{meta.get('label')} 刚才回了：\n{last_text[:1600]}{suffix}"
    if last_err:
        return f"没读到 {meta.get('label')} 的新回复（{last_err}）。可能还在生成，或者它没把回复放进可访问性树。"
    if last_working:
        return (
            f"{meta.get('label')} 还在生成，这 {timeout} 秒里没给出最终回复。"
            "可以让它继续跑，后台会盯着；你也可以过一会儿再让我看。"
        )
    return (
        f"这 {timeout} 秒里没看到 {meta.get('label')} 的新回复，也没看到它在跑。"
        "它可能已经停了但没把回复暴露给可访问性树，或者还要你再等一下。"
    )


async def _pc_agent_state(app: str) -> str:
    """看一眼 GUI agent 现在是在跑、停了，还是刚说了点什么。只读，不等待。"""
    meta = pc_tools._app(app)
    if meta is None:
        return f"没有 {app} 这个软件。"
    if not _allowed(meta.get("image")):
        return f"{meta.get('label')} 不在我能操作界面的白名单里。"

    win = await _visible_window(meta)
    if not win:
        return f"现在没看到 {meta.get('label')} 的窗口。"
    wid = str(win.get("id") or "")
    if not re.match(r"^w-\d+$", wid):
        return f"{meta.get('label')} 的窗口 id 不对（{wid}）。"

    matches, env = await _find_matches(wid)
    if not env.get("ok"):
        return f"读不到 {meta.get('label')} 的界面（{_err_text(env)}）。"

    app_id = str(meta.get("id") or "")
    working = _agent_is_working(matches)
    cached = _state["reply_last"].get(app_id)
    info = _state["reply_baseline"].get(app_id)
    fresh = ""
    if isinstance(info, dict) and info.get("trusted"):
        fresh = "\n".join(
            _reply_candidates(
                matches,
                set(info.get("texts") or set()),
                str(info.get("prompt") or ""),
            )
        ).strip()

    if working:
        if fresh:
            return f"{meta.get('label')} 还在跑。它现在说到：\n{fresh[:1000]}"
        if cached:
            return f"{meta.get('label')} 还在跑。它上次说到：\n{cached[:1000]}"
        return f"{meta.get('label')} 还在跑，还没给出可读的回复。"

    if fresh:
        return f"{meta.get('label')} 看起来停了。最近说：\n{fresh[:1200]}"
    if cached:
        return f"{meta.get('label')} 看起来停了。上次回复：\n{cached[:1200]}"
    if not isinstance(info, dict) or not info.get("trusted"):
        return f"{meta.get('label')} 现在没在跑；我还没给这次对话建立文字基准。"
    return f"{meta.get('label')} 现在没在跑，但我还没读到它这次的新回复。"


async def _visible_window(meta: dict) -> Optional[dict]:
    env = await asyncio.to_thread(_call, ["list-windows"], 20.0)
    if not env.get("ok"):
        return None
    rows = [w for w in (env.get("data") or []) if isinstance(w, dict)]
    image = str(meta.get("image") or "").lower()
    label = str(meta.get("label") or "").lower()
    matches = []
    for row in rows:
        if not row.get("visible") or not row.get("accessible"):
            continue
        app_name = str(row.get("app_name") or "").lower()
        title = str(row.get("title") or "").lower()
        if app_name == image or (label and label in title):
            if _allowed(row.get("app_name") or ""):
                matches.append(row)
    if not matches:
        return None
    matches.sort(key=lambda w: bool(w.get("is_focused")), reverse=True)
    return matches[0]


async def _snapshot_window(window: str) -> tuple[Optional[dict], dict]:
    """给高层动作取一份快照；失败时把 envelope 带回来方便解释。"""
    env = await asyncio.to_thread(
        _call,
        ["snapshot", "--window-id", window, "--compact", "--max-depth", "6", "-i"],
        30.0,
    )
    if not env.get("ok") and (env.get("error") or {}).get("code") == "APP_UNRESPONSIVE":
        await asyncio.sleep(1.0)
        env = await asyncio.to_thread(
            _call,
            ["snapshot", "--window-id", window, "--compact", "--max-depth", "6", "-i"],
            30.0,
        )
    if not env.get("ok"):
        return None, env
    data = env.get("data") or {}
    app = str(data.get("app") or "")
    if not _allowed(app):
        return None, {"ok": False, "error": {"code": "NOT_ALLOWED", "message": f"{app} 不在白名单里"}}
    sid = str(data.get("snapshot_id") or "")
    if sid:
        _state["snapshot_app"][sid] = app
        _state["snapshot_window"][sid] = window
    return data, env


async def _open_app_for_prompt(meta: dict) -> tuple[Optional[dict], str]:
    """用户确认后，把软件打开并等它的窗口出现。返回 (窗口, 错误文本)。"""
    exe = str(meta.get("exe") or "")
    if not Path(exe).exists():
        return None, f"{meta.get('label')} 的程序文件不在了（{exe}）"
    try:
        await asyncio.to_thread(
            pc_tools._spawn,
            exe,
            str(meta.get("workdir") or ""),
            [],
        )
        await pc_tools._wait_pids(meta, timeout=10.0)
    except Exception as exc:
        return None, f"{meta.get('label')} 启动失败（{exc}）"
    for _ in range(24):
        win = await _visible_window(meta)
        if win:
            return win, ""
        await asyncio.sleep(0.5)
    return None, f"{meta.get('label')} 打开了，但一直没等到可见窗口"


async def _pc_agent_prompt(
    app: str,
    prompt: str,
    wait_reply: bool = False,
    reply_timeout: int = 20,
) -> str:
    """把一句话放进 GUI agent 的输入框并回车。

    窗口已经开着时，只做“填字 + 回车”，不点别的按钮；窗口没开时，先弹一次确认，
    得到允许才启动软件。找不到输入框就停手，避免把字打进代码编辑区。
    wait_reply=True 时发完立刻等它回话，适合对方明确说“等它回完再告诉我”。
    """
    meta = pc_tools._app(app)
    if meta is None:
        return f"没有 {app} 这个软件。"
    if not _allowed(meta.get("image")):
        return f"{meta.get('label')} 不在我能操作界面的白名单里。"
    text = str(prompt or "").strip()
    if not text:
        return "你没说要交给它什么。"
    if len(text) > 600:
        text = text[:600]

    win = await _visible_window(meta)
    if not win:
        # 刚打开的窗口可能要一两秒才出现在可访问性列表里
        for _ in range(8):
            await asyncio.sleep(0.5)
            win = await _visible_window(meta)
            if win:
                break

    opened = False
    if not win:
        allowed_open = await pc_tools._ask(
            "open",
            meta,
            f"{meta.get('label')} 现在没开，要我打开它并把这句话交给它吗？",
            f"指令：{text[:120]}",
        )
        if allowed_open is None:
            return f"你没点头，我就没打开 {meta.get('label')}。"
        if not allowed_open:
            return f"好，{meta.get('label')} 我不碰。"
        await pc_tools._progress(f"正在打开 {meta.get('label')}…", True)
        win, open_err = await _open_app_for_prompt(meta)
        if not win:
            return await pc_tools._done(open_err, False)
        opened = True

    wid = str(win.get("id") or "")
    if not re.match(r"^w-\d+$", wid):
        return f"{meta.get('label')} 的窗口 id 不对（{wid}）。"
    await pc_tools._progress(f"正在找 {meta.get('label')} 的输入框…", True)
    data, env = await _snapshot_window(wid)
    if not data:
        return await pc_tools._done(
            f"{meta.get('label')} 的界面读不出来（{_err_text(env)}），我没敢乱点。",
            False,
        )
    target = _pick_text_target(data.get("tree") or {})
    if not target:
        return await pc_tools._done(
            f"{meta.get('label')} 窗口里没找到像输入框的地方，我不会往代码区里打字。"
            "你可以先点一下它的对话框，或者让我用 pc_ui_snapshot 看一眼。",
            False,
        )

    allowed = True
    if not opened:
        allowed = await pc_tools._ask(
            "ui",
            meta,
            f"把一句话交给 {meta.get('label')}",
            f"指令：{text[:120]}",
        )
        if allowed is None:
            await pc_tools._progress("", False)
            return f"你没点头，我就没把话交给 {meta.get('label')}。"
        if not allowed:
            await pc_tools._progress("", False)
            return f"好，{meta.get('label')} 我不碰。"

    # 在输入之前记下界面已有的文字。之后 pc_agent_read 只挑新出现的回复，
    # 不会把旧消息、按钮文案或代码编辑区当成它说的话。
    baseline_ok = await _capture_reply_baseline(meta, wid, text)

    actions = set(target.get("actions") or [])
    ref = target["ref"]
    typed = False
    if "type" in actions:
        env = await asyncio.to_thread(_call, ["type", ref, text], 60.0)
        typed = bool(env.get("ok"))
    if not typed and "setvalue" in actions:
        env = await asyncio.to_thread(_call, ["set-value", ref, text], 35.0)
        typed = bool(env.get("ok"))
    if not typed:
        # 有些输入框只在聚焦后才接受输入：先 focus，再试一次 type/set-value
        env_focus = await asyncio.to_thread(_call, ["focus", ref], 20.0)
        if env_focus.get("ok"):
            if "type" in actions:
                env = await asyncio.to_thread(_call, ["type", ref, text], 60.0)
            else:
                env = await asyncio.to_thread(_call, ["set-value", ref, text], 35.0)
            typed = bool(env.get("ok"))
    if not typed:
        return await pc_tools._done(
            f"字没填进 {meta.get('label')} 的输入框（{_err_text(env)}）。"
            "窗口可能变了，先让我重新 snapshot 一下。",
            False,
        )

    env = await asyncio.to_thread(_call, ["press", "return", "--window-id", wid], 25.0)
    if not env.get("ok"):
        return await pc_tools._done(
            f"字已经放进 {meta.get('label')} 了，但回车没按下去（{_err_text(env)}）。"
            "你手边按一下回车就行。",
            False,
        )
    if baseline_ok:
        _start_agent_watch(meta, wid, text)

    if wait_reply and baseline_ok:
        reply = await _pc_agent_read(app, reply_timeout)
        if reply.startswith(f"{meta.get('label')} 刚才回了"):
            return await pc_tools._done(reply, True)
        return await pc_tools._done(
            f"话已经交给 {meta.get('label')} 并回车，但这次没等到回复。{reply}",
            True,
        )

    return await pc_tools._done(
        f"已经把这句话交给 {meta.get('label')} 并回车：{text[:100]}。"
        + ("它回话后我会主动告诉你。" if baseline_ok else "如果它回话了，我可以接着读回来。"),
        True,
        announce_text=f"话已经交给 {meta.get('label')} 了。",
    )




def register_desktop_ui_tools(nervous=None) -> None:
    if not IS_WINDOWS:
        logger.info("非 Windows 环境，跳过桌面 UI 工具")
        return
    if not _ui_allow():
        logger.warning("ui_allow 是空的，桌面 UI 工具不注册")
        return
    pc_tools._state["bus"] = nervous

    allow = set(_ui_allow())
    agent_ui_ids = sorted(
        app_id
        for app_id, meta in pc_tools.apps_by_id().items()
        if app_id not in ("notepad", "agent_hud")
        and str(meta.get("image") or "").lower() in allow
    )

    registry.register(ToolSpec(
        name="pc_ui_windows",
        description=(
            "看看白名单里的软件现在开着哪些窗口、窗口 id 是什么。"
            "要操作某个软件的界面之前先调它。"
        ),
        handler=_pc_ui_windows,
        params={},
        cooldown_sec=3.0,
        timeout_sec=25.0,
    ))

    registry.register(ToolSpec(
        name="pc_ui_snapshot",
        description=(
            "读某个窗口里有哪些按钮/输入框/列表，每个元素会带一个 ref。"
            "只读、不点不输入。拿到 ref 之后才能用 pc_ui_act 动手。"
        ),
        handler=_pc_ui_snapshot,
        params={
            "window": ParamSpec(type=ParamType.STRING, description="pc_ui_windows 给出的窗口 id，形如 w-123"),
        },
        cooldown_sec=2.0,
        timeout_sec=35.0,
    ))

    registry.register(ToolSpec(
        name="pc_ui_act",
        description=(
            "在某个窗口里做一次界面动作：点按钮、填输入框、按键、滚动。"
            "ref 必须是刚 snapshot 出来的；会改界面的动作要等用户在页面上点'允许'。"
            "一次只做一步，做完再看一眼结果。"
        ),
        handler=_pc_ui_act,
        params={
            "ref": ParamSpec(type=ParamType.STRING, description="snapshot 里的 @快照:元素 引用"),
            "action": ParamSpec(type=ParamType.ENUM, enum=ACTIONS, description="动作类型"),
            "text": ParamSpec(
                type=ParamType.STRING,
                description="type/set-value 要输入的内容；press 时是按键组合，如 ctrl+s",
                required=False,
                default="",
            ),
            "direction": ParamSpec(
                type=ParamType.ENUM,
                enum=["down", "up", "left", "right"],
                description="scroll 方向",
                required=False,
                default="down",
            ),
            "amount": ParamSpec(
                type=ParamType.INTEGER,
                description="scroll 滚多少格",
                minimum=1,
                maximum=20,
                required=False,
                default=3,
            ),
        },
        cooldown_sec=1.0,
        timeout_sec=45.0,
        display=True,
    ))

    registry.register(ToolSpec(
        name="pc_ui_read",
        description=(
            "读一个元素上写着什么（输入框里的内容、按钮文案）。只读不改，"
            "用来确认上一步动作有没有生效。"
        ),
        handler=_pc_ui_read,
        params={
            "ref": ParamSpec(type=ParamType.STRING, description="snapshot 里的 @快照:元素 引用"),
            "property": ParamSpec(
                type=ParamType.ENUM,
                enum=["text", "value", "title", "role", "states"],
                description="读哪个属性，默认 text",
                required=False,
                default="text",
            ),
        },
        cooldown_sec=1.0,
        timeout_sec=25.0,
    ))

    if agent_ui_ids:
        registry.register(ToolSpec(
            name="pc_agent_prompt",
            description=(
                "把一句话放进 GUI agent 软件（TRAE / MiniMax / StepCode / ZCode / "
                "VS Code / OpenCode 界面）的对话框，并回车。窗口已经开着时只填字+回车，不点别的按钮；"
                "窗口没开时会先弹一次确认再启动它。找不到输入框就停手，绝不往代码编辑区打字。"
                "发完话后后台会自动盯着它回话，读到后主动报一张卡；也可以立即用 pc_agent_read 等结果。"
                "只有对方明确说“等它回完再告诉我”时，才把 wait_reply 设为 true。"
            ),
            handler=_pc_agent_prompt,
            params={
                "app": ParamSpec(
                    type=ParamType.ENUM,
                    enum=agent_ui_ids,
                    description="已经有可见窗口的 GUI agent 软件 id",
                ),
                "prompt": ParamSpec(
                    type=ParamType.STRING,
                    description="要交给它的一句话，写成完整、可执行的指令",
                ),
                "wait_reply": ParamSpec(
                    type=ParamType.BOOLEAN,
                    description="发完就等它回话；会阻塞最多 reply_timeout 秒，普通派活不要开",
                    required=False,
                    default=False,
                ),
                "reply_timeout": ParamSpec(
                    type=ParamType.INTEGER,
                    description="wait_reply=true 时最多等多少秒，默认 20",
                    required=False,
                    default=20,
                    minimum=5,
                    maximum=60,
                ),
            },
            cooldown_sec=5.0,
            timeout_sec=240.0,
            display=True,
        ))

        registry.register(ToolSpec(
            name="pc_agent_read",
            description=(
                "读完 GUI agent 软件刚才的回复。pc_agent_prompt 发话时会先记下界面里已有的文字，"
                "这里只挑之后新出现的静态文本，不截屏、不认按钮文案。"
                "它还在生成时可以多等一会儿；读不到就如实说读不到。"
            ),
            handler=_pc_agent_read,
            params={
                "app": ParamSpec(
                    type=ParamType.ENUM,
                    enum=agent_ui_ids,
                    description="刚才用 pc_agent_prompt 发过话的 GUI agent 软件 id",
                ),
                "timeout": ParamSpec(
                    type=ParamType.INTEGER,
                    description="最多等多少秒，默认 25",
                    required=False,
                    default=25,
                    minimum=5,
                    maximum=60,
                ),
            },
            cooldown_sec=3.0,
            timeout_sec=70.0,
        ))

        registry.register(ToolSpec(
            name="pc_agent_state",
            description=(
                "看一眼 GUI agent 现在是在跑、停了，还是已经说了点什么。只读、不等待。"
                "对方问“它还在跑吗/干到哪了/停了吗”时先用它；要完整等回复再用 pc_agent_read。"
            ),
            handler=_pc_agent_state,
            params={
                "app": ParamSpec(
                    type=ParamType.ENUM,
                    enum=agent_ui_ids,
                    description="GUI agent 软件 id",
                ),
            },
            cooldown_sec=2.0,
            timeout_sec=35.0,
        ))

    logger.info(
        "桌面 UI 工具注册完成: pc_ui_windows, pc_ui_snapshot, pc_ui_act, pc_ui_read%s",
        ", pc_agent_prompt, pc_agent_read, pc_agent_state" if agent_ui_ids else "",
    )
