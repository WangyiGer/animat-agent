"""电脑操作层 —— 让数字生命按用户的话操作本机软件。

和 `effector.py` 的差别在于：效应器改的是"它自己的身体"（LED、表情、走动），
这里改的是"用户真实的 Windows 桌面"——打开软件、切到前台、关掉、让 agent 干活。

几条硬约束（都是踩过坑才写下来的）：

1. **不做屏幕坐标点按，也不截屏。** 分辨率一变就点错，点错可能就是删文件。
   能用命令行就用命令行，能用窗口消息就用窗口消息。
2. **白名单。** 只认 `agent_apps.json` 里的程序，模型编不出别的 exe 路径。
3. **分两档。** 启动/切前台可以直接做；关闭、以及让 agent 真去跑任务，会先发一条
   提议到 MQTT，由前端弹确认。用户不点头就不执行，并把"没点头"回报给模型。
   这不是流程洁癖：agent 跑一轮任务真的会改文件，不能只凭模型一句"她让我做的"。
4. **阻塞不能拖死意识流。** 所有 subprocess/窗口枚举都丢进线程；等待确认最多
   `ANIMAT_PC_CONFIRM_SECONDS`（默认 20 秒）。
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import subprocess
import time
import uuid
from pathlib import Path
from typing import Any, Optional

from animat.config import Topic
from animat.tools.registry import registry
from animat.tools.spec import ParamSpec, ParamType, ToolSpec

logger = logging.getLogger("animat.tools.pc")

IS_WINDOWS = os.name == "nt"
CONFIG_PATH = Path(__file__).resolve().parents[1] / "agent_apps.json"

CREATE_NO_WINDOW = 0x08000000
DETACHED = 0x00000008
NEW_GROUP = 0x00000200
SW_RESTORE = 9
WM_CLOSE = 0x0010
PROCESS_TERMINATE = 0x0001

CONFIRM_TIMEOUT = max(6.0, float(os.getenv("ANIMAT_PC_CONFIRM_SECONDS", "20")))
# 调试/无人值守时可以把确认关掉；默认必须有人点头
AUTO_CONFIRM = os.getenv("ANIMAT_PC_AUTO_CONFIRM", "") not in ("", "0", "false", "False")
# 用户在确认条上选"这个软件先别问了"之后，这段放行有效期（秒）。
# 只对界面类动作（kind=ui）生效；关闭软件/派活这类一次性高危动作永远单独问。
GRANT_SECONDS = max(30, int(os.getenv("ANIMAT_PC_GRANT_SECONDS", "300")))

try:  # psutil 不是硬依赖，没有就走 tasklist
    import psutil  # type: ignore

    _HAS_PSUTIL = True
except Exception:  # pragma: no cover - 取决于环境
    psutil = None  # type: ignore
    _HAS_PSUTIL = False


# ─────────────────── 配置 ───────────────────


_cache: dict[str, Any] = {"mtime": -1.0, "config": {}}


def _load_config() -> dict:
    """读白名单。带 mtime 缓存：改 json 不用重启进程。"""
    path = Path(os.getenv("ANIMAT_AGENT_APPS", str(CONFIG_PATH)))
    try:
        mtime = path.stat().st_mtime
    except OSError:
        logger.warning("找不到软件白名单: %s", path)
        return {"apps": [], "allowed_task_dirs": []}
    if mtime != _cache["mtime"] or not _cache["config"]:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:
            logger.error("软件白名单读不出来（保持上一次的配置）: %s", exc)
            return _cache["config"] or {"apps": [], "allowed_task_dirs": []}
        _cache["mtime"] = mtime
        _cache["config"] = data if isinstance(data, dict) else {}
    return _cache["config"]


def apps_by_id() -> dict[str, dict]:
    out: dict[str, dict] = {}
    for app in _load_config().get("apps") or []:
        if isinstance(app, dict) and app.get("id"):
            out[str(app["id"])] = app
    return out


def _app(app_id: str) -> Optional[dict]:
    return apps_by_id().get(str(app_id or "").strip())


# ─────────────────── 进程 / 窗口 ───────────────────


def _decode(raw: bytes) -> str:
    # tasklist 在不同代码页上输出不同；中文系统多半是 GBK
    for enc in ("utf-8", "gbk", "cp936"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", "replace")


def _pids_of(image: str) -> list[int]:
    """按可执行文件名找 pid。只匹配 image 名，不匹路径。"""
    if not image:
        return []
    image_l = image.lower()
    if _HAS_PSUTIL:
        try:
            pids: list[int] = []
            for proc in psutil.process_iter(["pid", "name"]):
                name = (proc.info.get("name") or "").lower()
                if name == image_l:
                    pids.append(int(proc.info["pid"]))
            return pids
        except Exception as exc:  # psutil 抽风时退回 tasklist
            logger.debug("psutil 查询失败: %s", exc)
    try:
        raw = subprocess.run(
            ["tasklist", "/FO", "CSV", "/NH"],
            capture_output=True,
            timeout=8,
            creationflags=CREATE_NO_WINDOW,
        ).stdout
        pids = []
        for line in _decode(raw).splitlines():
            parts = [p.strip().strip('"') for p in line.split('","')]
            if len(parts) >= 2 and parts[0].lower() == image_l:
                try:
                    pids.append(int(parts[1]))
                except ValueError:
                    continue
        return pids
    except Exception as exc:
        logger.warning("tasklist 查进程失败: %s", exc)
        return []


def _windows_of(pids: set[int]) -> list[int]:
    """找这些进程的可见顶层窗口。不截屏，只问系统要句柄。"""
    if not IS_WINDOWS or not pids:
        return []
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    # 必须声明 argtypes/restype：HWND 是指针宽度，不声明的话 ctypes 会按
    # 32 位 int 传参，64 位句柄被截断，调用静默失败（实测 TerminateProcess
    # 也是这样被坑的：返回 False 但进程还在）。
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user32.GetWindowThreadProcessId.restype = wintypes.DWORD
    user32.IsWindowVisible.argtypes = [wintypes.HWND]
    user32.IsWindowVisible.restype = wintypes.BOOL
    user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
    user32.GetWindowTextLengthW.restype = ctypes.c_int
    user32.EnumWindows.restype = wintypes.BOOL

    found: list[int] = []
    proto = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    def _cb(hwnd, _lparam):
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if (
            pid.value in pids
            and user32.IsWindowVisible(hwnd)
            and user32.GetWindowTextLengthW(hwnd) > 0
        ):
            found.append(int(hwnd))
        return True

    callback = proto(_cb)
    user32.EnumWindows(callback, 0)
    return found


def _focus_window(hwnd: int) -> bool:
    if not IS_WINDOWS:
        return False
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    for name, argtypes in (
        ("ShowWindow", [wintypes.HWND, ctypes.c_int]),
        ("BringWindowToTop", [wintypes.HWND]),
        ("SetForegroundWindow", [wintypes.HWND]),
    ):
        fn = getattr(user32, name)
        fn.argtypes = argtypes
        fn.restype = wintypes.BOOL
    user32.GetForegroundWindow.restype = wintypes.HWND

    user32.ShowWindow(hwnd, SW_RESTORE)
    user32.BringWindowToTop(hwnd)
    ok = bool(user32.SetForegroundWindow(hwnd))
    # Windows 有前台锁：切换可能被拒。只要它已经在前台也算成功。
    return ok or int(user32.GetForegroundWindow() or 0) == int(hwnd)


def _post_close(hwnd: int) -> None:
    if not IS_WINDOWS:
        return
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    user32.PostMessageW.restype = wintypes.BOOL
    user32.PostMessageW(hwnd, WM_CLOSE, 0, 0)


def _terminate(pid: int) -> bool:
    if not IS_WINDOWS:
        return False
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
    kernel32.TerminateProcess.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL

    handle = kernel32.OpenProcess(PROCESS_TERMINATE, False, int(pid))
    if not handle:
        logger.debug("OpenProcess(%s) 失败: %s", pid, ctypes.get_last_error())
        return False
    try:
        return bool(kernel32.TerminateProcess(handle, 1))
    finally:
        kernel32.CloseHandle(handle)


def _spawn(exe: str, workdir: str, extra_args: Optional[list[str]] = None) -> int:
    """原生启动。不经过 shell，参数不会被二次解释。"""
    args = [exe] + list(extra_args or [])
    proc = subprocess.Popen(
        args,
        cwd=workdir or None,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        close_fds=True,
        creationflags=DETACHED | NEW_GROUP,
    )
    return int(proc.pid)


async def _wait_pids(app: dict, timeout: float = 8.0) -> list[int]:
    t0 = time.monotonic()
    while time.monotonic() - t0 < timeout:
        pids = await asyncio.to_thread(_pids_of, str(app.get("image") or ""))
        if pids:
            return pids
        await asyncio.sleep(0.35)
    return []


# ─────────────────── 确认门 ───────────────────

_state: dict[str, Any] = {
    "bus": None,
    "listener": None,
    "pending": {},   # id -> proposal
    "events": {},    # id -> asyncio.Event
    "answers": {},   # id -> (allow, scope)
    "grants": {},    # "kind:app" -> 到期时间戳
    "last_ask_id": "",  # 最近一次确认请求的 id，用来把执行结果配对回页面
    "tasks": {},       # task_id -> 正在后台跑的 agent 任务
    "job_tasks": set(),  # asyncio 任务强引用，防止被 GC
    "last_task_id": "",
    "last_task": "",   # 最近一次任务的结果摘要，供 pc_task_status 回忆
    "abort_listener": None,
    "result_observers": [],  # 后台结果也交给意识流，下一轮对话能接着说
}


def _grant_key(kind: str, app_id: Any) -> str:
    return f"{kind}:{str(app_id or '').strip()}"


def _grant_left(kind: str, app_id: Any) -> float:
    """这个软件这类动作还有多少秒放行时间，0 表示没放行。"""
    if kind != "ui":  # 只对界面动作放行，其它类型永远一问一答
        return 0.0
    left = _state["grants"].get(_grant_key(kind, app_id), 0.0) - time.time()
    return max(0.0, left)


async def _on_decision(topic: str, payload: Any) -> None:
    data = payload if isinstance(payload, dict) else {}
    aid = str(data.get("id") or "").strip()
    if not aid or aid not in _state["events"]:
        return
    allow = bool(data.get("allow"))
    scope = str(data.get("scope") or "once").strip().lower()
    _state["answers"][aid] = (allow, scope)
    _state["events"][aid].set()
    logger.info(
        "电脑操作 %s 收到人工决定: %s（范围 %s）",
        aid,
        "允许" if allow else "拒绝",
        scope,
    )

    # "这个软件先别问了"：给同类动作开一段放行窗口
    if allow and scope == "task":
        pending = _state["pending"].get(aid) or {}
        kind = str(pending.get("kind") or "")
        app_id = pending.get("app")
        if kind and app_id and kind == "ui":
            _state["grants"][_grant_key(kind, app_id)] = time.time() + GRANT_SECONDS
            logger.info("已放行 %s 的界面操作 %d 秒", app_id, GRANT_SECONDS)


async def _ensure_listener() -> None:
    bus = _state["bus"]
    if bus is None:
        return
    task = _state["listener"]
    if task is None or task.done():
        _state["listener"] = asyncio.create_task(_listen_loop(bus))
    task = _state["abort_listener"]
    if task is None or task.done():
        _state["abort_listener"] = asyncio.create_task(_listen_abort(bus))


async def _listen_loop(bus) -> None:
    try:
        await bus.listen(Topic.PC_DECISION, _on_decision, qos=0)
    except Exception as exc:
        logger.warning("订阅电脑操作确认失败（下次再试）: %s", exc)
        _state["listener"] = None


async def _ask(kind: str, app: dict, title: str, detail: str) -> Optional[bool]:
    """发一条提议等人点头。返回 True/False；没人理返回 None。"""
    _state["last_ask_id"] = ""
    if AUTO_CONFIRM:
        return True
    left = _grant_left(kind, app.get("id"))
    if left > 0:
        logger.info("%s 还在放行期内（剩 %d 秒），这次不问了", app.get("label"), int(left))
        return True
    bus = _state["bus"]
    if bus is None:
        return None
    await _ensure_listener()

    aid = uuid.uuid4().hex[:8]
    _state["last_ask_id"] = aid
    event = asyncio.Event()
    _state["events"][aid] = event
    _state["pending"][aid] = {"kind": kind, "app": app.get("id"), "title": title}
    scopeable = kind == "ui"
    payload = {
        "id": aid,
        "kind": kind,
        "app": app.get("id"),
        "label": app.get("label"),
        "title": title,
        "detail": detail,
        "expires": int(CONFIRM_TIMEOUT),
        "scopeable": scopeable,
        "grant_seconds": GRANT_SECONDS,
    }
    try:
        await bus.fire(Topic.PC_PROPOSAL, payload, qos=0)
    except Exception as exc:
        logger.warning("发确认请求失败: %s", exc)
        _state["events"].pop(aid, None)
        _state["pending"].pop(aid, None)
        return None

    try:
        await asyncio.wait_for(event.wait(), timeout=CONFIRM_TIMEOUT)
        answer = _state["answers"].pop(aid, (False, "once"))
        return bool(answer[0]) if isinstance(answer, tuple) else bool(answer)
    except asyncio.TimeoutError:
        logger.info("电脑操作 %s 等确认超时（%ss），不执行", aid, CONFIRM_TIMEOUT)
        return None
    finally:
        _state["events"].pop(aid, None)
        _state["pending"].pop(aid, None)


def register_result_observer(fn) -> None:
    """让意识流订阅后台任务结果，这样下一轮对话能接着聊。"""
    if callable(fn) and fn not in _state["result_observers"]:
        _state["result_observers"].append(fn)


def _notify_result(payload: dict) -> None:
    for fn in list(_state["result_observers"]):
        try:
            fn(payload)
        except Exception as exc:
            logger.debug("结果观察者失败: %s", exc)


async def _report(
    aid: str,
    summary: str,
    ok: bool,
    stopped: bool = False,
    announce_text: str = "",
) -> None:
    payload = {
        "id": aid,
        "ok": ok,
        "stopped": bool(stopped),
        "announce_text": str(announce_text or "")[:180],
        "summary": summary[:200],
        "ts": time.time(),
    }
    bus = _state["bus"]
    if bus is not None:
        try:
            await bus.fire(Topic.PC_RESULT, payload, qos=0)
        except Exception as exc:
            logger.debug("回报执行结果失败: %s", exc)
    _notify_result(payload)


async def _progress(summary: str, busy: bool = True, task_id: str = "", abortable: bool = False) -> None:
    """告诉页面"我正在动手/我收工了"，长任务不至于一直静悄悄。"""
    bus = _state["bus"]
    if bus is None:
        return
    try:
        await bus.fire(
            Topic.PC_PROGRESS,
            {
                "busy": bool(busy),
                "summary": str(summary or "")[:120],
                "id": str(task_id or ""),
                "abortable": bool(abortable),
                "ts": time.time(),
            },
            qos=0,
        )
    except Exception as exc:
        logger.debug("回报执行进度失败: %s", exc)


async def _done(
    text: str,
    ok: bool = True,
    aid: str = "",
    stopped: bool = False,
    announce_text: str = "",
) -> str:
    """把这次电脑操作的结果同时回报给页面，让意识流里留下一张卡。"""
    await _progress("", False)
    await _report(
        aid or _state.get("last_ask_id") or uuid.uuid4().hex[:8],
        text,
        ok,
        stopped,
        announce_text,
    )
    return text


# ─────────────────── 后台 agent 任务 ───────────────────


def _terminate_tree(proc: subprocess.Popen) -> None:
    """杀掉 agent 进程和它拉起的子进程。优先用 psutil 整棵树收。"""
    if _HAS_PSUTIL:
        try:
            parent = psutil.Process(proc.pid)
            children = parent.children(recursive=True)
            for child in children:
                try:
                    child.terminate()
                except Exception:
                    pass
            try:
                parent.terminate()
            except Exception:
                pass
            gone, alive = psutil.wait_procs(children + [parent], timeout=3)
            for item in alive:
                try:
                    item.kill()
                except Exception:
                    pass
            return
        except Exception as exc:
            logger.debug("psutil 杀任务树失败，回退到 taskkill: %s", exc)
    if IS_WINDOWS:
        try:
            subprocess.run(
                ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                capture_output=True,
                timeout=8,
                creationflags=CREATE_NO_WINDOW,
            )
            return
        except Exception as exc:
            logger.debug("taskkill 杀任务树失败，回退到 proc.kill: %s", exc)
    try:
        proc.terminate()
        proc.wait(timeout=3)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


def _collect_agent_output(proc: subprocess.Popen, timeout: float) -> tuple[bytes, bytes, bool]:
    """在线程里等进程结束；超时就杀树并收尸。返回 (stdout, stderr, 是否超时)。"""
    try:
        out, err = proc.communicate(timeout=timeout)
        return out or b"", err or b"", False
    except subprocess.TimeoutExpired:
        _terminate_tree(proc)
        try:
            out, err = proc.communicate(timeout=5)
        except Exception:
            out, err = b"", b""
        return out or b"", err or b"", True


def _active_agent_tasks() -> list[tuple[str, dict]]:
    rows = []
    for tid, task in _state["tasks"].items():
        proc = task.get("proc")
        if task.get("status") == "running" and proc is not None and proc.poll() is None:
            rows.append((tid, task))
    return rows


async def _run_agent_job(
    task_id: str,
    proc: subprocess.Popen,
    meta: dict,
    cfg: dict,
    workdir: str,
    timeout: float,
) -> None:
    """后台守着一个 agent 任务，结束后把结果写成一张意识流卡片。"""
    task = _state["tasks"].get(task_id) or {}
    try:
        stdout, stderr, timed_out = await asyncio.to_thread(_collect_agent_output, proc, timeout)
    except Exception as exc:
        logger.warning("后台 agent 任务等待失败 %s: %s", task_id, exc)
        await _done(f"{meta.get('label')} 的后台任务出了点问题：{exc}", False, task_id)
        return

    aborted = bool(task.get("aborted"))
    parser = PARSERS.get(str(cfg.get("parser") or ""))
    body = parser(_decode(stdout)) if parser else _decode(stdout).strip()
    if not body:
        err = _decode(stderr).strip()[:200]
        body = err or f"没有任何输出（退出码 {proc.returncode}）"
    if len(body) > 900:
        body = body[:900] + "…(截断)"
    duration = max(0, int(time.time() - float(task.get("started") or time.time())))

    if aborted:
        summary = f"{meta.get('label')} 已经按你的要求停下了（跑了 {duration} 秒）。"
        ok, stopped = False, True
        announce = "好，停了。"
    elif timed_out:
        summary = f"{meta.get('label')} 跑了超过 {int(timeout)} 秒还没结束，我把它停下了。"
        ok, stopped = False, False
        announce = "那个任务超时了，我先停下来了。"
    else:
        summary = (
            f"{meta.get('label')} 在 {workdir} 跑完了"
            f"（退出码 {proc.returncode}，用时 {duration} 秒）：\n{body}"
        )
        ok, stopped = proc.returncode == 0 and not body.startswith("失败"), False
        announce = "弄完了，结果我放在意识流里了。" if ok else "这次没办成，原因我放旁边了。"

    task["status"] = "done"
    task["summary"] = summary
    task["finished"] = time.time()
    _state["last_task"] = summary[:1200]
    logger.info(
        "pc_agent_task %s done: rc=%s aborted=%s timeout=%s len=%d",
        task_id, proc.returncode, aborted, timed_out, len(body),
    )
    await _done(summary, ok, task_id, stopped=stopped, announce_text=announce)


async def _abort_task(task_id: str = "") -> str:
    """停下正在跑的 agent 任务；id 为空就停最近一个。"""
    tid = str(task_id or "").strip() or str(_state.get("last_task_id") or "")
    task = _state["tasks"].get(tid)
    if not task:
        return "现在没有正在跑的 agent 任务。"
    proc = task.get("proc")
    if proc is None or proc.poll() is not None:
        return "这个任务已经跑完了。"
    if task.get("aborted"):
        return "已经在停了，稍等一下。"
    task["aborted"] = True
    await asyncio.to_thread(_terminate_tree, proc)
    logger.info("pc_agent_task %s 被用户停下", tid)
    return f"已经让 {task.get('label') or '它'} 停下了。"


async def _on_abort(_topic: str, payload: Any) -> None:
    data = payload if isinstance(payload, dict) else {}
    tid = str(data.get("id") or "").strip()
    result = await _abort_task(tid)
    logger.info("收到停止请求 %s: %s", tid or "(最近一个)", result)


async def _listen_abort(bus) -> None:
    try:
        await bus.listen(Topic.PC_ABORT, _on_abort, qos=0)
    except Exception as exc:
        logger.warning("订阅任务停止失败（下次再试）: %s", exc)
        _state["abort_listener"] = None


async def _pc_stop_task() -> str:
    """用嘴停下正在跑的 agent 任务。"""
    result = await _abort_task("")
    if result.startswith("已经让"):
        await _progress("", False)
    return result


async def _pc_task_status() -> str:
    active = _active_agent_tasks()
    if active:
        lines = []
        for tid, task in active[:3]:
            elapsed = max(0, int(time.time() - float(task.get("started") or time.time())))
            lines.append(f"· {task.get('label')} 还在跑（{elapsed} 秒，任务 {tid}）")
        return "正在后台干活：\n" + "\n".join(lines) + "\n可以让我停下。"
    last = str(_state.get("last_task") or "").strip()
    if last:
        return "最近一次的任务结果：\n" + last[:600]
    return "还没有让 agent 干过活。"


# ─────────────────── 工具实现 ───────────────────


def _running_summary() -> list[tuple[dict, list[int]]]:
    rows = []
    for app in apps_by_id().values():
        pids = _pids_of(str(app.get("image") or ""))
        rows.append((app, pids))
    return rows


async def _pc_list_apps() -> str:
    if not IS_WINDOWS:
        return "这台机器不是 Windows，暂时只能看着。"
    rows = await asyncio.to_thread(_running_summary)
    if not rows:
        return "白名单是空的，我连该开哪个软件都不知道。"
    lines = []
    for app, pids in rows:
        state = f"运行中（{len(pids)} 个进程）" if pids else "没开"
        can_task = "，能直接吩咐它干活" if app.get("cli") else ""
        can_path = "，能直接打开项目目录" if app.get("open_args") else ""
        lines.append(f"· {app.get('label')}（{app.get('id')}）：{state}{can_task}{can_path}")
    return "我能碰的软件：\n" + "\n".join(lines)


async def _pc_open_app(app: str, path: str = "") -> str:
    meta = _app(app)
    if meta is None:
        return f"没有 {app} 这个软件，先在白名单里加上它。"
    if not IS_WINDOWS:
        return "这台机器不是 Windows，打不开桌面软件。"
    exe = str(meta.get("exe") or "")
    if not Path(exe).exists():
        return f"{meta.get('label')} 的程序文件不在了（{exe}），要不要我更新白名单？"

    # 想直接打开某个项目目录：只允许白名单里的工作区，软件得支持目录参数
    target = ""
    launch_args: list[str] = []
    path_note = ""
    raw_path = str(path or "").strip()
    if raw_path:
        try:
            target = _safe_cwd(raw_path)
        except ValueError as exc:
            return str(exc)
        if not Path(target).exists():
            return f"目录 {target} 不存在。"
        templates = meta.get("open_args") or []
        if templates:
            launch_args = [str(a).replace("{path}", target) for a in templates]
        else:
            path_note = "它不能直接吃目录参数，项目你在窗口里自己选。"

    pids = await asyncio.to_thread(_pids_of, str(meta.get("image") or ""))
    if pids and not launch_args:
        hwnds = await asyncio.to_thread(_windows_of, set(pids))
        focused = False
        for hwnd in hwnds:
            if await asyncio.to_thread(_focus_window, hwnd):
                focused = True
                break
        base = f"{meta.get('label')} 本来就在跑" + ("，已经切到前面。" if focused else "，窗口没抢到前台，你手动点一下。")
        return await _done(base + (f"（{path_note}）" if path_note else ""), focused)

    await asyncio.to_thread(_spawn, exe, str(meta.get("workdir") or ""), launch_args)
    fresh = await _wait_pids(meta, timeout=10.0)
    if launch_args:
        if fresh:
            return await _done(f"在 {meta.get('label')} 里打开了 {Path(target).name}（{target}）。")
        return await _done(f"{meta.get('label')} 我点了启动，但没看到进程起来，可能它还在初始化。", False)
    if fresh:
        return await _done(f"{meta.get('label')} 打开了。" + (f"（{path_note}）" if path_note else ""))
    return await _done(f"{meta.get('label')} 我点了启动，但没看到进程起来，可能它还在初始化。", False)


async def _pc_focus_app(app: str) -> str:
    meta = _app(app)
    if meta is None:
        return f"没有 {app} 这个软件。"
    if not IS_WINDOWS:
        return "这台机器不是 Windows。"
    pids = await asyncio.to_thread(_pids_of, str(meta.get("image") or ""))
    if not pids:
        return f"{meta.get('label')} 现在没开。要打开它吗？"
    hwnds = await asyncio.to_thread(_windows_of, set(pids))
    if not hwnds:
        return f"{meta.get('label')} 在跑，但没有可见窗口（可能最小化到托盘了）。"
    for hwnd in hwnds:
        if await asyncio.to_thread(_focus_window, hwnd):
            return await _done(f"切到 {meta.get('label')} 了。")
    return await _done(f"{meta.get('label')} 的窗口没抢到前台，你自己点一下任务栏。", False)


async def _pc_close_app(app: str) -> str:
    meta = _app(app)
    if meta is None:
        return f"没有 {app} 这个软件。"
    if not IS_WINDOWS:
        return "这台机器不是 Windows。"

    pids = await asyncio.to_thread(_pids_of, str(meta.get("image") or ""))
    if not pids:
        return f"{meta.get('label')} 本来就没开。"

    allowed = await _ask(
        "close",
        meta,
        f"关闭 {meta.get('label')}",
        f"会结束 {len(pids)} 个进程。它可能有没保存的东西。",
    )
    if allowed is None:
        return f"你没点头，我就没关 {meta.get('label')}。"
    if not allowed:
        return f"好，{meta.get('label')} 留着。"

    await _progress(f"正在关闭 {meta.get('label')}…")
    hwnds = await asyncio.to_thread(_windows_of, set(pids))
    for hwnd in hwnds:
        await asyncio.to_thread(_post_close, hwnd)
    # 给它两秒自己退；不退再强杀
    for _ in range(10):
        await asyncio.sleep(0.2)
        left = await asyncio.to_thread(_pids_of, str(meta.get("image") or ""))
        if not left:
            return await _done(f"{meta.get('label')} 关掉了。")
    left = await asyncio.to_thread(_pids_of, str(meta.get("image") or ""))
    for pid in left:
        await asyncio.to_thread(_terminate, pid)
    still = await asyncio.to_thread(_pids_of, str(meta.get("image") or ""))
    if still:
        return await _done(f"{meta.get('label')} 关不掉，可能它拦住了关闭请求。", False)
    return await _done(f"{meta.get('label')} 关掉了（它没自己退，我强关的）。")


def _safe_cwd(raw: str) -> str:
    roots = [Path(p).resolve() for p in (_load_config().get("allowed_task_dirs") or [])]
    if not raw:
        return str(roots[0]) if roots else str(Path.home())
    target = Path(raw).expanduser().resolve()
    for root in roots:
        if target == root or root in target.parents:
            return str(target)
    raise ValueError("这个目录不在允许范围里")


def _parse_opencode_json(text: str) -> str:
    parts: list[str] = []
    errors: list[str] = []
    for line in text.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        kind = obj.get("type")
        if kind == "text":
            body = (obj.get("part") or {}).get("text")
            if body:
                parts.append(str(body))
        elif kind == "error":
            err = obj.get("error") or {}
            errors.append(str(err.get("message") or err))
    if parts:
        return "\n".join(parts).strip()
    if errors:
        return "失败：" + "；".join(errors[:2])
    return ""


PARSERS = {"opencode-json": _parse_opencode_json}


async def _pc_agent_task(app: str, prompt: str, cwd: str = "") -> str:
    meta = _app(app)
    if meta is None:
        return f"没有 {app} 这个软件。"
    cfg = meta.get("cli")
    if not isinstance(cfg, dict) or not cfg.get("exe"):
        return (
            f"{meta.get('label')} 我只能帮你打开它，它没有我能直接调用的命令行。"
            "要让它自己干活，得在它的窗口里说。"
        )
    if not IS_WINDOWS:
        return "这台机器不是 Windows。"

    text = (prompt or "").strip()
    if not text:
        return "你没说要让它做什么。"
    if len(text) > 600:
        text = text[:600]

    try:
        workdir = await asyncio.to_thread(_safe_cwd, cwd)
    except ValueError as exc:
        return str(exc)
    if not Path(workdir).exists():
        return f"目录 {workdir} 不存在。"

    active = _active_agent_tasks()
    if active:
        tid, task = active[0]
        elapsed = max(0, int(time.time() - float(task.get("started") or time.time())))
        return (
            f"{task.get('label')} 还在跑（任务 {tid}，已经 {elapsed} 秒）。"
            "先等它结束，或者对我说“停下”，再派新的活。"
        )

    allowed = await _ask(
        "task",
        meta,
        f"让 {meta.get('label')} 在 {Path(workdir).name} 里干活",
        f"指令：{text[:120]}",
    )
    if allowed is None:
        return f"你没点头，我就没让 {meta.get('label')} 动手。"
    if not allowed:
        return f"好，不打扰 {meta.get('label')}。"

    exe = str(cfg["exe"])
    if not Path(exe).exists():
        return f"{meta.get('label')} 的命令行不在了（{exe}）。"
    args = [str(a).replace("{prompt}", text) for a in (cfg.get("args") or [])]
    timeout = float(cfg.get("timeout_sec") or 120)
    task_id = str(_state.get("last_ask_id") or uuid.uuid4().hex[:8])

    try:
        proc = subprocess.Popen(
            [exe] + args,
            cwd=workdir,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            close_fds=True,
            creationflags=CREATE_NO_WINDOW,
        )
    except Exception as exc:
        return await _done(f"{meta.get('label')} 启动失败了：{exc}", False, task_id)

    task = {
        "id": task_id,
        "label": meta.get("label"),
        "app": app,
        "proc": proc,
        "workdir": workdir,
        "prompt": text,
        "status": "running",
        "aborted": False,
        "summary": "",
        "started": time.time(),
        "finished": 0.0,
    }
    _state["tasks"][task_id] = task
    _state["last_task_id"] = task_id
    _state["last_task"] = ""
    await _ensure_listener()

    await _progress(f"正在让 {meta.get('label')} 干活：{text[:36]}", True, task_id, True)
    job = asyncio.create_task(_run_agent_job(task_id, proc, meta, cfg, workdir, timeout))
    _state["job_tasks"].add(job)
    job.add_done_callback(_state["job_tasks"].discard)
    logger.info("pc_agent_task %s 已在后台启动: %s", task_id, exe)

    return (
        f"{meta.get('label')} 已经在 {workdir} 开始跑了，我在后台盯着。"
        f"跑完会把结果放进意识流；想停就说一声，或点顶栏的“停下”。"
    )


# ─────────────────── 注册 ───────────────────


def register_pc_tools(nervous=None) -> None:
    """注册电脑操作工具。nervous 用于跨进程确认与回报。"""
    _state["bus"] = nervous
    if not IS_WINDOWS:
        logger.info("非 Windows 环境，跳过电脑操作工具")
        return

    app_ids = sorted(apps_by_id().keys())
    cli_ids = sorted(a for a, v in apps_by_id().items() if isinstance(v.get("cli"), dict))
    if not app_ids:
        logger.warning("软件白名单是空的，电脑操作工具不注册")
        return

    registry.register(ToolSpec(
        name="pc_list_apps",
        description=(
            "看看这台电脑上有哪些软件是我能开的、现在开着没有。"
            "用户问'你能开什么'、或者你不确定软件名字时先看一眼。"
        ),
        handler=_pc_list_apps,
        cooldown_sec=3.0,
        timeout_sec=20.0,
        params={},
    ))

    registry.register(ToolSpec(
        name="pc_open_app",
        description=(
            "打开（或切到）用户电脑上的某个 agent 软件。"
            "如果软件支持（VS Code / TRAE），可以带一个项目目录直接打开。"
            "只有用户明确让你打开/启动某个软件、或在里面打开某个项目时才用；不要自己随手开程序。"
        ),
        handler=_pc_open_app,
        cooldown_sec=2.0,
        timeout_sec=30.0,
        params={
            "app": ParamSpec(
                type=ParamType.ENUM,
                enum=app_ids,
                description="软件 id。不知道有哪些就先调 pc_list_apps",
            ),
            "path": ParamSpec(
                type=ParamType.STRING,
                default="",
                required=False,
                description="（可选）想直接打开的项目目录，必须在允许目录里。不填就只打开软件。",
            ),
        },
    ))

    registry.register(ToolSpec(
        name="pc_focus_app",
        description="把已经在运行的软件窗口切到前台，让用户看得见。",
        handler=_pc_focus_app,
        cooldown_sec=1.0,
        timeout_sec=20.0,
        params={
            "app": ParamSpec(type=ParamType.ENUM, enum=app_ids, description="软件 id"),
        },
    ))

    registry.register(ToolSpec(
        name="pc_close_app",
        description=(
            "关掉某个软件。属于会丢东西的动作：必须等用户在页面上点'允许'，"
            "用户不点就不关。只有用户明确说'关掉它'时才用。"
        ),
        handler=_pc_close_app,
        cooldown_sec=2.0,
        timeout_sec=CONFIRM_TIMEOUT + 10,
        params={
            "app": ParamSpec(type=ParamType.ENUM, enum=app_ids, description="软件 id"),
        },
    ))

    if cli_ids:
        registry.register(ToolSpec(
            name="pc_agent_task",
            description=(
                "把一句话交给有命令行的 agent 软件（目前是 OpenCode），让它在指定目录里真的干活。"
                "会改文件，所以必须等用户在页面上点'允许'。"
                "任务会在后台跑，工具马上返回；跑完的结果会进意识流，页面顶栏也能看到进度和'停下'。"
                "同一时间只跑一个：如果上一个还在跑，会拒绝新的派活。"
                "只有用户明确说'让 XX 去做这件事/替我改这个项目'时才用。"
            ),
            handler=_pc_agent_task,
            cooldown_sec=5.0,
            timeout_sec=CONFIRM_TIMEOUT + 15,
            params={
                "app": ParamSpec(
                    type=ParamType.ENUM, enum=cli_ids,
                    description="支持命令行的软件 id",
                ),
                "prompt": ParamSpec(
                    type=ParamType.STRING,
                    description="要交给它做的事，写成一句完整、可执行的中文或英文指令",
                ),
                "cwd": ParamSpec(
                    type=ParamType.STRING, default="", required=False,
                    description="在哪个目录里做。不给就用默认工作目录（allowed_task_dirs 的首个目录）",
                ),
            },
        ))

        registry.register(ToolSpec(
            name="pc_task_status",
            description=(
                "看看刚才让 agent 干的活还在不在跑、最近一次结果是什么。"
                "用户问'干完了吗/跑到哪了'时用它；不要为了催促反复轮询。"
            ),
            handler=_pc_task_status,
            cooldown_sec=2.0,
            timeout_sec=20.0,
            params={},
        ))

        registry.register(ToolSpec(
            name="pc_stop_task",
            description=(
                "停下正在后台跑的 agent 任务。只有用户明确说'停下/别做了/取消'时才用；"
                "不要因为任务慢就自己停。"
            ),
            handler=_pc_stop_task,
            cooldown_sec=1.0,
            timeout_sec=20.0,
            params={},
        ))

    logger.info("电脑操作工具注册完成: %s", ", ".join(
        n for n in registry.names() if n.startswith("pc_")
    ))


__all__ = ["register_pc_tools", "register_result_observer", "apps_by_id"]
