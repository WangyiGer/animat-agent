"""Live body bridge: MQTT + Redis -> WebSocket -> 浏览器。

amqtt 只提供 TCP 1883，浏览器不能直接连 MQTT；这个小服务做三件事：
  1. 订阅 animat 的体征/思维/说话/环境，转成 JSON 推给页面；
  2. 收页面发来的说话与控制命令，代发到 MQTT；
  3. 每秒读一次 Redis 里的稳态哈希（homeostasis 模块只写 Redis，不广播）。
"""
from __future__ import annotations

import asyncio
import hmac
import json
import logging
import os
import re
import secrets
import subprocess
import sys
import time
import wave
from collections import deque
from pathlib import Path
from urllib.parse import urlsplit

import aiomqtt
import redis.asyncio as aioredis
from aiohttp import WSMsgType, web

from voice import (
    ASRUnavailable,
    DEFAULT_VOICE,
    EdgeTTS,
    SenseVoiceASR,
    VOICE_CATALOG,
)

ROOT = Path(__file__).parent
HOST = os.getenv("LIVE_HOST", "127.0.0.1")
PORT = int(os.getenv("LIVE_PORT", "8090"))
MQTT_HOST = os.getenv("MQTT_BROKER_HOST", "127.0.0.1")
MQTT_PORT = int(os.getenv("MQTT_BROKER_PORT", "1883"))
REDIS_HOST = os.getenv("REDIS_HOST", "127.0.0.1")
REDIS_PORT = int(os.getenv("REDIS_PORT", "6379"))
LAB = ROOT.parents[2]
AGENT_ROOT = ROOT.parents[1]
MEMORY_DB = AGENT_ROOT / "data" / "vector_memory.sqlite3"
MEMORY_THEME_OVERRIDES = AGENT_ROOT / "data" / "memory_theme_overrides.json"
DREAM_JOURNAL = AGENT_ROOT / "data" / "dream_journal.jsonl"
LIVE_AGENT_ID = os.getenv("ANIMAT_AGENT_ID", "animat-main")
MEMORY_THEMES_CACHE_SEC = 60.0
MEMORY_THEME_MEMBERS_CACHE_SEC = 60.0
_memory_themes_cache: dict[str, object] = {"at": 0.0, "payload": None}
_memory_themes_lock = asyncio.Lock()
_memory_theme_members_cache: dict[str, dict[str, object]] = {}
_memory_theme_members_lock = asyncio.Lock()
ASR_MODEL_DIR = Path(os.getenv("ASR_MODEL_DIR", str(LAB / "models" / "sensevoice-sherpa")))
ASR = SenseVoiceASR(ASR_MODEL_DIR)
TTS = EdgeTTS(ROOT / "cache" / "tts")

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("live")

# ── 本地控制面会话 ──
# 页面首次访问 / 时下发 HttpOnly + SameSite=Strict 会话 cookie；
# /ws、/api/asr、/api/tts 都要求该 cookie。这样跨站页面即使能向
# 127.0.0.1 发 WebSocket 握手，也拿不到会话。
SESSION_COOKIE = "animat_live_session"
SESSION_TOKEN = secrets.token_urlsafe(32)
SESSION_MAX_AGE = int(os.getenv("LIVE_SESSION_MAX_AGE", "86400"))
MAX_WS_MESSAGE_BYTES = 64 * 1024
MAX_SAY_CHARS = 1000
MAX_CONTROL_FIELD = 200
MAX_TTS_QUERY_CHARS = 1000
ASR_SEMAPHORE = asyncio.Semaphore(2)
_MEMORY_MODE_PREFIX = re.compile(r"^\[(?:aloud|mutter)\]\s*")


def _clean_memory_text(text: str) -> str:
    return _MEMORY_MODE_PREFIX.sub("", (text or "").strip()).replace("\n", " ").strip()


def _split_csv(value: str) -> set[str]:
    return {item.strip().rstrip("/") for item in value.split(",") if item.strip()}


DEFAULT_ORIGINS = {
    f"http://127.0.0.1:{PORT}",
    f"http://localhost:{PORT}",
    f"http://[::1]:{PORT}",
}
EXTRA_ORIGINS = _split_csv(os.getenv("LIVE_ALLOWED_ORIGINS", ""))
ALLOWED_ORIGINS = DEFAULT_ORIGINS | EXTRA_ORIGINS
ALLOWED_HOSTS = {
    f"127.0.0.1:{PORT}",
    f"localhost:{PORT}",
    f"[::1]:{PORT}",
}
for origin in EXTRA_ORIGINS:
    parsed = urlsplit(origin)
    if parsed.netloc:
        ALLOWED_HOSTS.add(parsed.netloc.lower())

CLIENTS: set[web.WebSocketResponse] = set()
LAST: dict[str, dict] = {}
# 最近一段意识流/对话：页面刷新或晚连上时，不该只剩一条念头
TIMELINE: deque[dict] = deque(maxlen=14)
TIMELINE_FILE = Path(os.getenv("LIVE_TIMELINE_FILE", str(ROOT / "cache" / "timeline.jsonl")))
_PERSIST_LAST_PROACTIVE: tuple[str, float] = ("", 0.0)
MQTT_CLIENT: aiomqtt.Client | None = None
PUBLISH_LOCK = asyncio.Lock()
EVER_SEEN_CLIENT = False
PAGE_WATCHDOG: asyncio.Task | None = None
SHUTTING_DOWN = False
PAGE_SHUTDOWN_GRACE = max(5.0, float(os.getenv("LIVE_PAGE_GRACE_SECONDS", "15")))


def _authorized(request: web.Request) -> bool:
    supplied = request.cookies.get(SESSION_COOKIE, "")
    return bool(supplied) and hmac.compare_digest(supplied, SESSION_TOKEN)


def _origin_allowed(request: web.Request) -> bool:
    """校验浏览器 Origin；非浏览器客户端没有 Origin，仍必须带会话 cookie。"""
    origin = request.headers.get("Origin")
    if not origin:
        return True

    normalized = origin.rstrip("/")
    if normalized in ALLOWED_ORIGINS:
        return True

    try:
        parsed = urlsplit(normalized)
    except ValueError:
        return False
    if parsed.scheme not in ("http", "https"):
        return False

    # 允许页面从本服务当前 host 打开（例如 LAN 地址），但仍受会话 cookie 约束。
    host = parsed.netloc.lower()
    return host == request.host.lower() and host in ALLOWED_HOSTS


def _attach_session_cookie(request: web.Request, response: web.StreamResponse) -> None:
    if _authorized(request):
        return
    response.set_cookie(
        SESSION_COOKIE,
        SESSION_TOKEN,
        max_age=SESSION_MAX_AGE,
        httponly=True,
        samesite="Strict",
        secure=request.secure,
        path="/",
    )


def _require_session(request: web.Request) -> None:
    if not _authorized(request):
        raise web.HTTPForbidden(text="missing or invalid live session")


def _same_site(request: web.Request) -> bool:
    """API 额外校验 Sec-Fetch-Site 与 Origin。

    老客户端没有 Sec-Fetch-Site 时仍依赖会话 cookie；但只要浏览器带了
    Origin，就必须是本服务允许的来源。否则一个拿到会话的跨站页面仍能
    直接调用语音接口。
    """
    fetch_site = request.headers.get("Sec-Fetch-Site")
    if fetch_site and fetch_site not in ("same-origin", "none"):
        return False
    return _origin_allowed(request)


def decode(raw: bytes) -> dict | None:
    try:
        data = json.loads(raw.decode("utf-8", "replace"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def _clean_thought_text(text: str) -> str:
    """把漏进正文的工具调用标记截掉，时间线里只留下正常那句话。"""
    markers = ("<｜DSML｜", "<|DSML|", "tool_call", "tool_calls", "<|invoke", "<invoke", "antml:invoke")
    cut = len(text)
    for marker in markers:
        idx = text.find(marker)
        if idx >= 0:
            cut = min(cut, idx)
    return text[:cut].replace("```", "").strip()


def _timeline_item(raw: str) -> dict | None:
    try:
        item = json.loads(raw)
    except Exception:
        return None
    if not isinstance(item, dict):
        return None
    if item.get("kind") not in ("user", "thought"):
        return None
    if not isinstance(item.get("data"), dict):
        return None
    if item["kind"] == "thought":
        text = _clean_thought_text(str(item["data"].get("text") or ""))
        if not text:
            return None
        item = {**item, "data": {**item["data"], "text": text}}
    return item


def _load_timeline() -> None:
    """把上次进程留下的对话读回来，只保留最近一段，文件顺便压实。"""
    try:
        if not TIMELINE_FILE.is_file():
            return
        lines = TIMELINE_FILE.read_text(encoding="utf-8").splitlines()
        valid = [(raw, _timeline_item(raw)) for raw in lines]
        valid = [(raw, item) for raw, item in valid if item is not None]
        # 同一句主动念头 30 秒内反复出现，多半是模型卡住了；历史里只留一条
        kept: list[tuple[str, dict]] = []
        prev_text, prev_ts = "", 0.0
        for raw, item in valid:
            is_proactive = item["kind"] == "thought" and (item["data"].get("utterance_type") != "response")
            text = str(item["data"].get("text") or "") if item["kind"] == "thought" else ""
            ts = float(item.get("ts") or 0)
            if is_proactive and text and text == prev_text and ts - prev_ts < 90:
                continue
            if is_proactive and text:
                prev_text, prev_ts = text, ts
            kept.append((raw, item))
        for _, item in kept[-40:]:
            TIMELINE.append(item)
        # 每次启动都按清洗后的内容重写一遍，顺手清掉工具调用残渣和重复句
        keep = kept[-80:]
        payload = "\n".join(json.dumps(item, ensure_ascii=False) for _, item in keep)
        TIMELINE_FILE.write_text(payload + ("\n" if payload else ""), encoding="utf-8")
        if TIMELINE:
            log.info("timeline restored: %d items", len(TIMELINE))
    except Exception as exc:
        log.warning("timeline restore failed: %s", exc)


def _persist_timeline(item: dict) -> None:
    """小步追加，失败不影响实时对话；文件膨胀由下次启动压实。"""
    global _PERSIST_LAST_PROACTIVE
    if item.get("kind") == "pc_result":
        data = item.get("data") or {}
        summary = _clean_thought_text(str(data.get("summary") or ""))
        if not summary:
            return
        item = {
            **item,
            "data": {
                "id": str(data.get("id") or "")[:16],
                "ok": bool(data.get("ok")),
                "stopped": bool(data.get("stopped")),
                "summary": summary[:200],
            },
        }
    if item.get("kind") == "thought":
        data = item.get("data") or {}
        text = _clean_thought_text(str(data.get("text") or ""))
        if not text:
            return
        item = {**item, "data": {**data, "text": text}}
        if data.get("utterance_type") != "response":
            ts = float(item.get("ts") or 0)
            last_text, last_ts = _PERSIST_LAST_PROACTIVE
            if text == last_text and ts - last_ts < 90:
                return
            _PERSIST_LAST_PROACTIVE = (text, ts)
    try:
        TIMELINE_FILE.parent.mkdir(parents=True, exist_ok=True)
        with TIMELINE_FILE.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(item, ensure_ascii=False) + "\n")
    except Exception as exc:
        log.warning("timeline persist failed: %s", exc)


_load_timeline()


async def broadcast(message: dict) -> None:
    if not CLIENTS:
        return
    payload = json.dumps(message, ensure_ascii=False)
    dead = []
    for ws in list(CLIENTS):
        try:
            await ws.send_str(payload)
        except Exception:
            dead.append(ws)
    for ws in dead:
        CLIENTS.discard(ws)


async def emit(kind: str, data: dict) -> None:
    LAST[kind] = data
    if kind in ("thought", "pc_result"):
        item = {"kind": kind, "data": data, "ts": time.time()}
        TIMELINE.append(item)
        _persist_timeline(item)
    await broadcast({"type": kind, "data": data, "ts": time.time()})


def topic_kind(topic: str) -> str | None:
    if topic == "animat/body/status":
        return "body"
    if topic == "animat/cortex/thought":
        return "thought"
    if topic == "animat/arbitration":
        return "emotion"
    if topic == "animat/env/status":
        return "space"
    if topic == "animat/motor":
        return "speech"
    # 电脑操作：提议 → 人点头 → 回报
    if topic == "animat/pc/proposal":
        return "pc_proposal"
    if topic == "animat/pc/progress":
        return "pc_progress"
    if topic == "animat/pc/result":
        return "pc_result"
    if topic == "animat/pc/decision":
        return "pc_decision"
    # 桌面在场感：她在看用户此刻用哪个软件
    if topic == "animat/context/desktop":
        return "desktop_context"
    # 同伴存在感：只转发主 Animat 自己发布的快照，避免对端状态把
    # 页面上的“附近”误显示成自己。
    if topic == "animat/peer/state":
        return "peer_state"
    return None


async def mqtt_loop() -> None:
    global MQTT_CLIENT
    while True:
        try:
            async with aiomqtt.Client(
                MQTT_HOST,
                MQTT_PORT,
                max_queued_incoming_messages=200,
                keepalive=30,
            ) as client:
                MQTT_CLIENT = client
                log.info("MQTT connected %s:%s", MQTT_HOST, MQTT_PORT)
                await client.subscribe("animat/#", qos=0)
                async for message in client.messages:
                    raw = message.payload
                    if isinstance(raw, (bytes, bytearray)):
                        data = decode(bytes(raw))
                    else:
                        data = decode(str(raw).encode("utf-8", "replace"))
                    if not data:
                        continue
                    topic = str(message.topic)
                    kind = topic_kind(topic)
                    if not kind:
                        continue
                    # 只有 speak 才推到语音层；其它 motor 指令不进前端
                    if topic == "animat/motor" and data.get("command") != "speak":
                        continue
                    if kind == "peer_state" and str(data.get("agent_id") or "") != LIVE_AGENT_ID:
                        continue
                    await emit(kind, data)
        except Exception as exc:
            MQTT_CLIENT = None
            log.warning("MQTT loop error: %s", exc)
            await asyncio.sleep(2)


async def vitals_loop() -> None:
    r = aioredis.Redis(host=REDIS_HOST, port=REDIS_PORT, decode_responses=True)
    while True:
        try:
            raw = await r.hgetall("animat:homeostasis")
            if raw:
                vitals = {}
                for key, value in raw.items():
                    try:
                        vitals[key] = round(float(value), 1)
                    except ValueError:
                        continue
                if vitals:
                    await broadcast({"type": "vitals", "data": vitals, "ts": time.time()})
        except Exception as exc:
            log.debug("vitals read failed: %s", exc)
        await asyncio.sleep(1)


async def publish(topic: str, payload: dict) -> bool:
    async with PUBLISH_LOCK:
        if MQTT_CLIENT is None:
            return False
        try:
            await MQTT_CLIENT.publish(topic, json.dumps(payload, ensure_ascii=False), qos=0)
            return True
        except Exception as exc:
            log.warning("publish %s failed: %s", topic, exc)
            return False


def _cancel_page_shutdown() -> None:
    global PAGE_WATCHDOG
    if PAGE_WATCHDOG is not None and not PAGE_WATCHDOG.done():
        PAGE_WATCHDOG.cancel()
    PAGE_WATCHDOG = None


async def _page_shutdown_after_grace() -> None:
    try:
        await asyncio.sleep(PAGE_SHUTDOWN_GRACE)
    except asyncio.CancelledError:
        return
    if CLIENTS or SHUTTING_DOWN:
        return
    await _stop_background_stack()


def _schedule_page_shutdown() -> None:
    global PAGE_WATCHDOG
    if not EVER_SEEN_CLIENT or CLIENTS or SHUTTING_DOWN:
        return
    _cancel_page_shutdown()
    PAGE_WATCHDOG = asyncio.create_task(_page_shutdown_after_grace())
    log.info("page closed; stack will sleep in %.0fs", PAGE_SHUTDOWN_GRACE)


async def _stop_background_stack() -> None:
    """Stop the workers from a normal child process, then exit LIVE.

    We deliberately do *not* detach a PowerShell process any more: on this
    machine detached pwsh exited before running the script.  This helper is a
    direct child of LIVE, so it can be awaited and its exit code checked.
    """
    global SHUTTING_DOWN
    if SHUTTING_DOWN:
        return
    helper = LAB / "_devstack" / "page_shutdown.py"
    if not helper.is_file():
        log.error("page shutdown helper missing: %s", helper)
        return
    SHUTTING_DOWN = True
    venv_py = LAB / "_devstack" / ".venv" / "Scripts" / "python.exe"
    exe = str(venv_py) if venv_py.is_file() else sys.executable
    log.warning("page closed; stopping background stack (live pid=%s)", os.getpid())
    try:
        result = await asyncio.to_thread(
            subprocess.run,
            [exe, str(helper), "--keep-live", str(os.getpid())],
            cwd=str(LAB),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=40,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            check=False,
        )
        output = (result.stdout or "").strip()
        if output:
            for line in output.splitlines()[-12:]:
                log.info("shutdown: %s", line)
        log.info("background stack stop finished (rc=%s)", result.returncode)
    except Exception:
        log.exception("failed to stop background stack")
    finally:
        # There is no page left to serve.  Exiting here also releases the port
        # and lets the venv launcher shim parent exit.
        os._exit(0)


async def ws_handler(request: web.Request) -> web.WebSocketResponse:
    # WebSocket 不受同源策略保护：必须在握手阶段同时校验会话与 Origin，
    # 否则任意网页都能读写本机的意识流/控制面。
    global EVER_SEEN_CLIENT
    _require_session(request)
    if not _origin_allowed(request):
        raise web.HTTPForbidden(text="origin not allowed")

    ws = web.WebSocketResponse(
        heartbeat=20,
        max_msg_size=MAX_WS_MESSAGE_BYTES,
    )
    await ws.prepare(request)
    EVER_SEEN_CLIENT = True
    _cancel_page_shutdown()
    CLIENTS.add(ws)
    log.info("client joined (%d)", len(CLIENTS))
    if TIMELINE:
        await ws.send_str(
            json.dumps(
                {"type": "timeline_history", "data": list(TIMELINE), "ts": time.time(), "snapshot": True},
                ensure_ascii=False,
            )
        )
    for kind, data in LAST.items():
        if kind == "thought" and TIMELINE:
            continue  # 最新一条已经在时间线里，别重复画
        await ws.send_str(
            json.dumps(
                {"type": kind, "data": data, "ts": time.time(), "snapshot": True},
                ensure_ascii=False,
            )
        )

    try:
        async for message in ws:
            if message.type == WSMsgType.ERROR:
                log.warning("websocket error: %s", ws.exception())
                break
            if message.type != WSMsgType.TEXT:
                continue
            if len(message.data) > MAX_WS_MESSAGE_BYTES // 2:
                await ws.send_str(json.dumps({"type": "error", "error": "消息过大"}))
                continue
            try:
                data = json.loads(message.data)
            except Exception:
                continue
            if not isinstance(data, dict):
                continue
            kind = data.get("type")

            if kind == "say":
                text = str(data.get("text", "")).strip()
                if len(text) > MAX_SAY_CHARS:
                    await ws.send_str(json.dumps({"type": "error", "error": "文本过长"}))
                    continue
                if text:
                    await publish("animat/external/speech", {"text": text})
                    item = {"kind": "user", "data": {"text": text}, "ts": time.time()}
                    TIMELINE.append(item)
                    _persist_timeline(item)
                    await broadcast({"type": "user_said", "data": item["data"], "ts": item["ts"]})

            elif kind == "control":
                target = data.get("target")
                cmd = str(data.get("cmd", ""))
                arg = str(data.get("arg", ""))
                if target not in ("body", "env"):
                    await ws.send_str(json.dumps({"type": "error", "error": "未知控制目标"}))
                    continue
                if not cmd or len(cmd) > 64 or len(arg) > MAX_CONTROL_FIELD:
                    await ws.send_str(json.dumps({"type": "error", "error": "控制参数非法"}))
                    continue
                if target == "body":
                    await publish("animat/body/control", {"cmd": cmd, "arg": arg})
                elif target == "env":
                    payload = {"cmd": cmd}
                    if data.get("arg") is not None:
                        payload["arg"] = arg
                    await publish("animat/env/control", payload)

            elif kind == "pc_abort":
                # 停下正在跑的 agent 任务；id 可以留空，表示最近一个
                aid = str(data.get("id", "")).strip()
                if aid and not (6 <= len(aid) <= 12):
                    await ws.send_str(json.dumps({"type": "error", "error": "任务编号非法"}))
                    continue
                await publish("animat/pc/abort", {"id": aid})

            elif kind == "pc_decision":
                # 电脑操作的确认回执。编号只允许十六进制短串，挡住畸形输入。
                aid = str(data.get("id", "")).strip()
                if not (6 <= len(aid) <= 12) or any(c not in "0123456789abcdef" for c in aid):
                    await ws.send_str(json.dumps({"type": "error", "error": "确认编号非法"}))
                    continue
                # scope=task 表示"这个软件先别问了"，后端只会对界面动作给放行窗口
                scope = "task" if str(data.get("scope", "")) == "task" else "once"
                await publish(
                    "animat/pc/decision",
                    {"id": aid, "allow": bool(data.get("allow")), "scope": scope},
                )

            elif kind == "ping":
                await ws.send_str(json.dumps({"type": "pong", "ts": time.time()}))
    finally:
        CLIENTS.discard(ws)
        log.info("client left (%d)", len(CLIENTS))
        if not CLIENTS:
            _schedule_page_shutdown()
    return ws


def _theme_overrides_store():
    if str(AGENT_ROOT) not in sys.path:
        sys.path.insert(0, str(AGENT_ROOT))
    from animat.memory_themes import MemoryThemeOverrides

    return MemoryThemeOverrides(MEMORY_THEME_OVERRIDES)


def _build_memory_themes_payload() -> dict:
    """Read the shared SQLite memory and condense it into themes.

    Runs in a worker thread so a page request never blocks the MQTT/WebSocket
    loop while the store loads and clusters.
    """
    if not MEMORY_DB.exists():
        return {"themes": [], "updated": int(time.time()), "can_undo": False}
    if str(AGENT_ROOT) not in sys.path:
        sys.path.insert(0, str(AGENT_ROOT))

    from animat.embeddings import HashEmbedder
    from animat.memory_themes import MemoryThemeBuilder
    from animat.vector_memory import VectorMemoryStore

    store = VectorMemoryStore(
        embedding_dim=512,
        embedder=HashEmbedder(512),
        path=str(MEMORY_DB),
    )
    try:
        overrides = _theme_overrides_store()
        themes = MemoryThemeBuilder(
            store,
            overrides=overrides,
        ).build(include_hidden=True)
        return {
            "themes": [theme.to_dict() for theme in themes],
            "updated": int(time.time()),
            "can_undo": overrides.history_depth() > 0,
        }
    finally:
        store.close()


def _build_memory_theme_members_payload(topic: str) -> dict | None:
    """给主题详情抽屉返回该主题下的完整记忆成员。"""
    if not MEMORY_DB.exists():
        return None
    if str(AGENT_ROOT) not in sys.path:
        sys.path.insert(0, str(AGENT_ROOT))

    from animat.embeddings import HashEmbedder
    from animat.memory_themes import MemoryThemeBuilder
    from animat.vector_memory import VectorMemoryStore

    store = VectorMemoryStore(
        embedding_dim=512,
        embedder=HashEmbedder(512),
        path=str(MEMORY_DB),
    )
    try:
        themes = MemoryThemeBuilder(
            store,
            overrides=_theme_overrides_store(),
        ).build(include_hidden=True)
        matches = [theme for theme in themes if theme.topic == topic]
        if not matches:
            return None
        members = [member for theme in matches for member in theme.members]
        members.sort(key=lambda member: member.timestamp, reverse=True)
        return {
            "topic": topic,
            "label": matches[0].label,
            "hidden": bool(matches[0].hidden),
            "total": len(members),
            "items": [
                {
                    "id": member.id,
                    "summary": _clean_memory_text(member.summary),
                    "text": _clean_memory_text(member.text),
                    "emotion": member.emotion,
                    "category": member.category,
                    "intensity": member.intensity,
                    "timestamp": member.timestamp,
                }
                for member in members
            ],
        }
    finally:
        store.close()


async def _get_memory_theme_members_payload(topic: str) -> tuple[dict | None, bool]:
    now = time.monotonic()
    cached = _memory_theme_members_cache.get(topic)
    if cached is not None and now - float(cached["at"] or 0.0) < MEMORY_THEME_MEMBERS_CACHE_SEC:
        return cached["payload"], True

    async with _memory_theme_members_lock:
        now = time.monotonic()
        cached = _memory_theme_members_cache.get(topic)
        if cached is not None and now - float(cached["at"] or 0.0) < MEMORY_THEME_MEMBERS_CACHE_SEC:
            return cached["payload"], True
        payload = await asyncio.to_thread(_build_memory_theme_members_payload, topic)
        if payload is not None:
            _memory_theme_members_cache[topic] = {
                "at": time.monotonic(),
                "payload": payload,
            }
        return payload, False


def _invalidate_memory_theme_caches() -> None:
    """主题被编辑后，主题摘要和完整成员都必须立刻失效。"""
    _memory_themes_cache["at"] = 0.0
    _memory_themes_cache["payload"] = None
    _memory_theme_members_cache.clear()


def _filter_memory_theme_members(
    payload: dict,
    *,
    query: str,
    emotion: str,
    sort: str,
    since: float | None = None,
) -> tuple[list[dict], int, list[dict]]:
    """Filter a cached theme stream without re-clustering or re-reading SQLite."""
    if str(AGENT_ROOT) not in sys.path:
        sys.path.insert(0, str(AGENT_ROOT))
    from animat.memory_search import (
        emotion_facets,
        filter_memory_items,
        filter_memory_items_since,
        rank_memory_items,
    )

    query_matches = filter_memory_items(payload["items"], query=query)
    query_matches = filter_memory_items_since(query_matches, since)
    facets = emotion_facets(query_matches)
    filtered = filter_memory_items(query_matches, emotion=emotion)
    if sort == "relevance" and query:
        filtered = rank_memory_items(filtered, query)
    return filtered, len(query_matches), facets


def _filter_global_memory_items(
    all_items: list[dict],
    *,
    query: str,
    emotion: str,
    sort: str,
    theme: str,
    since: float | None = None,
) -> tuple[list[dict], int, int, list[dict], list[dict], str]:
    """Apply query/emotion/theme/time-range filters to the merged memory list."""
    if str(AGENT_ROOT) not in sys.path:
        sys.path.insert(0, str(AGENT_ROOT))
    from animat.memory_search import (
        emotion_facets,
        filter_memory_items,
        filter_memory_items_by_theme,
        filter_memory_items_since,
        rank_memory_items,
        theme_facets,
    )

    query_matches = filter_memory_items(all_items, query=query)
    query_matches = filter_memory_items_since(query_matches, since)
    theme_scope = filter_memory_items_by_theme(query_matches, theme)
    emotions = emotion_facets(theme_scope)
    emotion_matches = filter_memory_items(query_matches, emotion=emotion)
    themes = theme_facets(emotion_matches)
    filtered = filter_memory_items_by_theme(emotion_matches, theme)
    if sort == "relevance" and query:
        filtered = rank_memory_items(filtered, query)
    theme_label = theme
    for item in all_items:
        if str(item.get("topic") or "") != theme:
            continue
        candidate = " ".join(str(item.get("theme_label") or "").split())
        if candidate:
            theme_label = candidate
            break
    return filtered, len(theme_scope), len(emotion_matches), emotions, themes, theme_label


async def api_memory_dreams(request: web.Request) -> web.Response:
    """Recent dream replays, newest first. Read-only journal for the LIVE page."""
    _require_session(request)
    if not _same_site(request):
        raise web.HTTPForbidden(text="cross-site request rejected")
    _cancel_page_shutdown()
    try:
        limit = int(request.query.get("limit", "20"))
    except (TypeError, ValueError):
        return web.json_response({"error": "limit 必须是整数"}, status=400)
    if limit < 1 or limit > 50:
        return web.json_response({"error": "limit 必须在 1-50 之间"}, status=400)
    try:
        if str(AGENT_ROOT) not in sys.path:
            sys.path.insert(0, str(AGENT_ROOT))
        from animat.dream_replay import read_dream_journal
        records = await asyncio.to_thread(read_dream_journal, DREAM_JOURNAL, limit)
    except Exception:
        log.warning("dream journal read failed", exc_info=True)
        return web.json_response({"error": "梦境日志读取失败"}, status=500)
    return web.json_response({
        "dreams": records,
        "total": len(records),
        "last_dream_at": records[0].get("created_at") if records else None,
    })


async def api_memory_themes(_: web.Request) -> web.Response:
    """Small, cached view of long-term themes for the LIVE page."""
    _cancel_page_shutdown()
    payload = await _get_memory_themes_payload()
    return web.json_response(payload)


async def api_memory_themes_refresh(request: web.Request) -> web.Response:
    """Force a rebuild when the user taps "整理" on the LIVE page."""
    _require_session(request)
    if not _same_site(request):
        raise web.HTTPForbidden(text="cross-site request rejected")
    _cancel_page_shutdown()
    _invalidate_memory_theme_caches()
    payload = await _get_memory_themes_payload(force=True)
    return web.json_response(payload)


async def api_memory_themes_undo(request: web.Request) -> web.Response:
    """Undo the most recent rename / pin / hide action."""
    _require_session(request)
    if not _same_site(request):
        raise web.HTTPForbidden(text="cross-site request rejected")
    _cancel_page_shutdown()
    overrides = _theme_overrides_store()
    try:
        entry = await asyncio.to_thread(overrides.undo_last)
    except OSError:
        log.warning("memory theme undo failed", exc_info=True)
        return web.json_response({"error": "撤销失败"}, status=500)
    if not entry:
        return web.json_response({"error": "没有可撤销的主题调整"}, status=409)

    _invalidate_memory_theme_caches()
    payload = await _get_memory_themes_payload(force=True)
    payload["undo"] = entry
    return web.json_response(payload)


async def api_memory_theme_update(request: web.Request) -> web.Response:
    """Rename / pin / hide one memory theme bucket."""
    _require_session(request)
    if not _same_site(request):
        raise web.HTTPForbidden(text="cross-site request rejected")
    topic = request.match_info.get("topic", "")
    if not re.fullmatch(r"[a-z_]{1,32}", topic):
        return web.json_response({"error": "非法的主题标识"}, status=400)
    declared = request.content_length
    if declared is not None and declared > 8 * 1024:
        return web.json_response({"error": "请求体太大"}, status=413)
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"error": "需要 JSON 请求体"}, status=400)
    if not isinstance(body, dict):
        return web.json_response({"error": "需要 JSON 对象"}, status=400)

    label = body.get("label")
    pinned = body.get("pinned")
    hidden = body.get("hidden")
    reset_raw = body.get("reset", False)
    if not isinstance(reset_raw, bool):
        return web.json_response({"error": "reset 必须是布尔值"}, status=400)
    reset = reset_raw
    if label is not None and not isinstance(label, str):
        return web.json_response({"error": "label 必须是字符串"}, status=400)
    if label is not None and len(label) > 64:
        return web.json_response({"error": "label 太长"}, status=400)
    if pinned is not None and not isinstance(pinned, bool):
        return web.json_response({"error": "pinned 必须是布尔值"}, status=400)
    if hidden is not None and not isinstance(hidden, bool):
        return web.json_response({"error": "hidden 必须是布尔值"}, status=400)
    if not reset and label is None and pinned is None and hidden is None:
        return web.json_response({"error": "没有可更新的字段"}, status=400)

    overrides = _theme_overrides_store()
    try:
        await asyncio.to_thread(
            overrides.update,
            topic,
            label=label,
            pinned=pinned,
            hidden=hidden,
            reset=reset,
        )
    except OSError:
        log.warning("memory theme override write failed", exc_info=True)
        return web.json_response({"error": "主题调整保存失败"}, status=500)

    _cancel_page_shutdown()
    _invalidate_memory_theme_caches()
    payload = await _get_memory_themes_payload(force=True)
    payload["edited"] = topic
    return web.json_response(payload)


def _parse_memory_stream_filters(request: web.Request) -> tuple[str, str, str, str | None]:
    """Parse q/emotion/sort shared by the page and export endpoints."""
    query = " ".join((request.query.get("q", "") or "").split())
    if len(query) > 80:
        return "", "", "time", "搜索词最多 80 个字符"
    emotion = (request.query.get("emotion", "") or "").strip().upper()
    if emotion and not re.fullmatch(r"[A-Z_]{1,24}", emotion):
        return "", "", "time", "非法的情绪筛选值"
    sort = (request.query.get("sort", "time") or "time").strip().lower()
    if sort not in {"time", "relevance"}:
        return "", "", "time", "sort 只能是 time 或 relevance"
    if sort == "relevance" and not query:
        return "", "", "time", "相关度排序需要搜索词"
    return query, emotion, sort, None


def _parse_memory_stream_pagination(request: web.Request) -> tuple[int, int, str | None]:
    try:
        limit = int(request.query.get("limit", "20"))
        offset = int(request.query.get("offset", "0"))
    except ValueError:
        return 0, 0, "limit/offset 必须是整数"
    if limit < 1 or limit > 50:
        return 0, 0, "limit 超出范围"
    if offset < 0 or offset > 10000:
        return 0, 0, "offset 超出范围"
    return limit, offset, None


_MEMORY_RANGES = {
    "24h": (86400.0, "24 小时"),
    "7d": (7 * 86400.0, "7 天"),
    "30d": (30 * 86400.0, "30 天"),
}


def _parse_memory_stream_range(
    request: web.Request,
) -> tuple[str, float | None, str, str | None]:
    value = (request.query.get("range", "all") or "all").strip().lower()
    if value in ("", "all"):
        return "all", None, "全部时间", None
    spec = _MEMORY_RANGES.get(value)
    if spec is None:
        return "all", None, "全部时间", "range 只能是 all、24h、7d 或 30d"
    seconds, label = spec
    return value, time.time() - seconds, label, None


def _parse_memory_theme_filter(request: web.Request) -> tuple[str, str | None]:
    theme = (request.query.get("theme", "") or "").strip()
    if theme and not re.fullmatch(r"[a-z_]{1,32}", theme):
        return "", "非法的主题筛选值"
    return theme, None


async def api_memory_theme_memories(request: web.Request) -> web.Response:
    """Paginated memory stream for one long-term theme."""
    _require_session(request)
    if not _same_site(request):
        raise web.HTTPForbidden(text="cross-site request rejected")
    topic = request.match_info.get("topic", "")
    if not re.fullmatch(r"[a-z_]{1,32}", topic):
        return web.json_response({"error": "非法的主题标识"}, status=400)
    limit, offset, pagination_error = _parse_memory_stream_pagination(request)
    if pagination_error:
        return web.json_response({"error": pagination_error}, status=400)

    query, emotion, sort, error = _parse_memory_stream_filters(request)
    if error:
        return web.json_response({"error": error}, status=400)
    range_value, since, range_label, range_error = _parse_memory_stream_range(request)
    if range_error:
        return web.json_response({"error": range_error}, status=400)

    try:
        payload, cached = await _get_memory_theme_members_payload(topic)
    except Exception:
        log.warning("memory theme members endpoint failed", exc_info=True)
        return web.json_response({"error": "主题记忆读取失败"}, status=500)
    if payload is None:
        return web.json_response({"error": "没有这个主题"}, status=404)

    items, query_total, emotions = _filter_memory_theme_members(
        payload,
        query=query,
        emotion=emotion,
        sort=sort,
        since=since,
    )
    total = len(items)
    page = items[offset : offset + limit]
    return web.json_response({
        "topic": payload["topic"],
        "label": payload["label"],
        "hidden": payload["hidden"],
        "total": total,
        "all_total": payload["total"],
        "query_total": query_total,
        "offset": offset,
        "limit": limit,
        "q": query,
        "emotion": emotion,
        "range": range_value,
        "range_label": range_label,
        "sort": sort,
        "has_filters": bool(query or emotion or range_value != "all"),
        "emotions": emotions,
        "items": page,
        "has_more": offset + len(page) < total,
        "cached": cached,
    })


async def api_memory_theme_memories_export(request: web.Request) -> web.Response:
    """Download every memory matching the current theme stream filters."""
    _require_session(request)
    if not _same_site(request):
        raise web.HTTPForbidden(text="cross-site request rejected")
    topic = request.match_info.get("topic", "")
    if not re.fullmatch(r"[a-z_]{1,32}", topic):
        return web.json_response({"error": "非法的主题标识"}, status=400)
    query, emotion, sort, error = _parse_memory_stream_filters(request)
    if error:
        return web.json_response({"error": error}, status=400)
    range_value, since, range_label, range_error = _parse_memory_stream_range(request)
    if range_error:
        return web.json_response({"error": range_error}, status=400)

    try:
        payload, _ = await _get_memory_theme_members_payload(topic)
    except Exception:
        log.warning("memory theme export endpoint failed", exc_info=True)
        return web.json_response({"error": "主题记忆读取失败"}, status=500)
    if payload is None:
        return web.json_response({"error": "没有这个主题"}, status=404)

    if str(AGENT_ROOT) not in sys.path:
        sys.path.insert(0, str(AGENT_ROOT))
    from animat.memory_export import export_filename, render_memory_markdown

    items, _, _ = _filter_memory_theme_members(
        payload,
        query=query,
        emotion=emotion,
        sort=sort,
        since=since,
    )
    markdown = render_memory_markdown(
        topic=payload["topic"],
        label=payload["label"],
        items=items,
        query=query,
        emotion=emotion,
        range_label=range_label if range_value != "all" else "",
        sort=sort,
        all_total=payload["total"],
    )
    return web.Response(
        text=markdown,
        content_type="text/markdown",
        charset="utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="{export_filename(topic)}"',
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )


async def _get_memory_themes_payload(*, force: bool = False) -> dict:
    now = time.monotonic()
    payload = _memory_themes_cache.get("payload")
    if (
        not force
        and payload is not None
        and now - float(_memory_themes_cache["at"] or 0.0) < MEMORY_THEMES_CACHE_SEC
    ):
        return payload

    async with _memory_themes_lock:
        # 等锁期间可能已有另一个请求完成刷新，重新检查一次缓存。
        now = time.monotonic()
        cached = _memory_themes_cache.get("payload")
        if (
            not force
            and cached is not None
            and now - float(_memory_themes_cache["at"] or 0.0) < MEMORY_THEMES_CACHE_SEC
        ):
            return cached
        try:
            payload = await asyncio.to_thread(_build_memory_themes_payload)
        except Exception:
            log.warning("memory theme endpoint failed", exc_info=True)
            payload = {"themes": [], "updated": int(time.time()), "error": True}

        _memory_themes_cache["at"] = time.monotonic()
        _memory_themes_cache["payload"] = payload
        return payload


async def _get_global_memory_items() -> tuple[list[dict], int]:
    """Merge every visible theme's cached member list for cross-theme search."""
    themes_payload = await _get_memory_themes_payload()
    items: list[dict] = []
    seen: set[object] = set()
    for theme in themes_payload.get("themes", []):
        topic = str(theme.get("topic") or "")
        if not topic or theme.get("hidden"):
            continue
        payload, _ = await _get_memory_theme_members_payload(topic)
        if payload is None:
            continue
        for item in payload["items"]:
            memory_id = item.get("id")
            if memory_id is not None:
                if memory_id in seen:
                    continue
                seen.add(memory_id)
            items.append({
                **item,
                "topic": payload["topic"],
                "theme_label": payload["label"],
            })
    items.sort(key=lambda item: float(item.get("timestamp") or 0), reverse=True)
    return items, len(items)


async def api_memory_search(request: web.Request) -> web.Response:
    """Paginated cross-theme search over all visible long-term memories."""
    _require_session(request)
    if not _same_site(request):
        raise web.HTTPForbidden(text="cross-site request rejected")
    limit, offset, pagination_error = _parse_memory_stream_pagination(request)
    if pagination_error:
        return web.json_response({"error": pagination_error}, status=400)
    query, emotion, sort, error = _parse_memory_stream_filters(request)
    if error:
        return web.json_response({"error": error}, status=400)
    theme, theme_error = _parse_memory_theme_filter(request)
    if theme_error:
        return web.json_response({"error": theme_error}, status=400)
    range_value, since, range_label, range_error = _parse_memory_stream_range(request)
    if range_error:
        return web.json_response({"error": range_error}, status=400)

    try:
        all_items, all_total = await _get_global_memory_items()
    except Exception:
        log.warning("global memory search failed", exc_info=True)
        return web.json_response({"error": "全局记忆读取失败"}, status=500)
    items, query_total, theme_total, emotions, themes, theme_label = _filter_global_memory_items(
        all_items,
        query=query,
        emotion=emotion,
        sort=sort,
        theme=theme,
        since=since,
    )
    total = len(items)
    page = items[offset : offset + limit]
    return web.json_response({
        "topic": "all",
        "label": "全部记忆",
        "hidden": False,
        "total": total,
        "all_total": all_total,
        "query_total": query_total,
        "theme_total": theme_total,
        "offset": offset,
        "limit": limit,
        "q": query,
        "emotion": emotion,
        "theme": theme,
        "theme_label": theme_label,
        "range": range_value,
        "range_label": range_label,
        "sort": sort,
        "has_filters": bool(query or emotion or theme or range_value != "all"),
        "emotions": emotions,
        "themes": themes,
        "items": page,
        "has_more": offset + len(page) < total,
    })


async def api_memory_search_export(request: web.Request) -> web.Response:
    """Download a filtered cross-theme memory stream as Markdown."""
    _require_session(request)
    if not _same_site(request):
        raise web.HTTPForbidden(text="cross-site request rejected")
    query, emotion, sort, error = _parse_memory_stream_filters(request)
    if error:
        return web.json_response({"error": error}, status=400)
    theme, theme_error = _parse_memory_theme_filter(request)
    if theme_error:
        return web.json_response({"error": theme_error}, status=400)
    range_value, since, range_label, range_error = _parse_memory_stream_range(request)
    if range_error:
        return web.json_response({"error": range_error}, status=400)

    try:
        all_items, all_total = await _get_global_memory_items()
    except Exception:
        log.warning("global memory export failed", exc_info=True)
        return web.json_response({"error": "全局记忆读取失败"}, status=500)
    items, _, _, _, _, theme_label = _filter_global_memory_items(
        all_items,
        query=query,
        emotion=emotion,
        sort=sort,
        theme=theme,
        since=since,
    )
    if str(AGENT_ROOT) not in sys.path:
        sys.path.insert(0, str(AGENT_ROOT))
    from animat.memory_export import export_filename, render_memory_markdown

    markdown = render_memory_markdown(
        topic="all",
        label="全部记忆",
        items=items,
        query=query,
        emotion=emotion,
        theme_filter=theme_label if theme else "",
        range_label=range_label if range_value != "all" else "",
        sort=sort,
        all_total=all_total,
    )
    return web.Response(
        text=markdown,
        content_type="text/markdown",
        charset="utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="{export_filename("all")}"',
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )


async def health(_: web.Request) -> web.Response:
    # A health probe is an explicit "keep the stage available" signal.  The
    # launcher probes this endpoint before opening the page; cancelling here
    # closes the small race where a previous tab's 15s grace expires between
    # the probe and the new page request.
    _cancel_page_shutdown()
    return web.json_response(
        {
            "ok": True,
            "mqtt": MQTT_CLIENT is not None,
            "clients": len(CLIENTS),
            "kinds": list(LAST),
            "asr": {"ready": ASR.ready, "available": ASR.available()},
            "tts": {"voices": len(VOICE_CATALOG), "default": DEFAULT_VOICE},
        }
    )


async def api_voices(_: web.Request) -> web.Response:
    return web.json_response({"voices": VOICE_CATALOG, "default": DEFAULT_VOICE})


async def api_asr(request: web.Request) -> web.Response:
    _require_session(request)
    if not _same_site(request):
        raise web.HTTPForbidden(text="cross-site request rejected")
    declared = request.content_length
    if declared is not None and declared > 14 * 1024 * 1024:
        return web.json_response({"error": "录音太大"}, status=413)
    body = await request.read()
    if len(body) < 1000:
        return web.json_response({"error": "录音太短"}, status=400)
    if len(body) > 14 * 1024 * 1024:
        return web.json_response({"error": "录音太大"}, status=413)
    try:
        async with ASR_SEMAPHORE:
            text = await ASR.transcribe(body)
    except ASRUnavailable as exc:
        log.warning("ASR unavailable: %s", exc)
        return web.json_response({"error": "ASR 模型还没准备好", "detail": str(exc)}, status=503)
    except (ValueError, wave.Error, EOFError) as exc:
        return web.json_response({"error": str(exc)}, status=400)
    except Exception as exc:
        log.exception("ASR failed")
        return web.json_response({"error": f"识别失败：{exc}"}, status=500)
    return web.json_response({"text": text, "engine": "sensevoice"})


async def api_tts(request: web.Request) -> web.Response:
    _require_session(request)
    if not _same_site(request):
        raise web.HTTPForbidden(text="cross-site request rejected")
    text = request.query.get("text", "")
    voice = request.query.get("voice", DEFAULT_VOICE)
    if len(text) > MAX_TTS_QUERY_CHARS:
        return web.json_response({"error": "文本过长"}, status=413)
    try:
        rate = float(request.query.get("rate", "1"))
        volume = float(request.query.get("volume", "0.8"))
    except ValueError:
        return web.json_response({"error": "rate/volume 必须是数字"}, status=400)
    try:
        path = await TTS.synth(text, voice, rate=rate, volume=volume)
    except ValueError as exc:
        return web.json_response({"error": str(exc)}, status=400)
    except Exception as exc:
        log.warning("TTS failed: %s", exc)
        return web.json_response({"error": f"语音合成失败：{exc}"}, status=502)
    return web.FileResponse(
        path,
        headers={
            "Content-Type": "audio/wav" if path.suffix.lower() == ".wav" else "audio/mpeg",
            "Cache-Control": "public, max-age=604800",
        },
    )


async def index(request: web.Request) -> web.Response:
    # A real page request means someone is opening the LIVE stage: cancel any
    # shutdown grace left over from the previous tab before its WebSocket
    # handshake has a chance to arrive.
    _cancel_page_shutdown()
    response = web.FileResponse(ROOT / "index.html")
    # 页面必须重新验证，否则服务重启后浏览器可能拿旧 HTML（不带新会话 cookie）。
    response.headers["Cache-Control"] = "no-store"
    _attach_session_cookie(request, response)
    return response


async def script(_: web.Request) -> web.FileResponse:
    # 前端迭代频繁，强制浏览器重新验证，避免旧 app.js 被缓存后页面“没反应”。
    return web.FileResponse(ROOT / "app.js", headers={"Cache-Control": "no-cache"})


async def stylesheet(_: web.Request) -> web.FileResponse:
    return web.FileResponse(ROOT / "style.css", headers={"Cache-Control": "no-cache"})


async def neural_stylesheet(_: web.Request) -> web.FileResponse:
    # 神经基质主视图的布局样式（webui/live/neural-panel.css）。
    # 少了这条路由，页面拿到 404，iframe 与底部体征会退回默认文档流。
    return web.FileResponse(ROOT / "neural-panel.css", headers={"Cache-Control": "no-cache"})


async def polish_stylesheet(_: web.Request) -> web.FileResponse:
    # 2026-12-16 LIVE 视觉精修层（webui/live/polish.css），最后加载并覆盖前序样式。
    return web.FileResponse(ROOT / "polish.css", headers={"Cache-Control": "no-cache"})


async def redesign_stylesheet(_: web.Request) -> web.FileResponse:
    # 2026-12-20 LIVE 视觉重塑层（webui/live/redesign.css），在 polish.css 之后加载。
    return web.FileResponse(ROOT / "redesign.css", headers={"Cache-Control": "no-cache"})


async def asset(request: web.Request) -> web.FileResponse:
    """Serve avatar models and bundled JS from webui/live/assets."""
    base = (ROOT / "assets").resolve()
    target = (base / request.match_info.get("path", "")).resolve()
    try:
        target.relative_to(base)
    except ValueError:
        raise web.HTTPNotFound()
    if not target.is_file():
        raise web.HTTPNotFound()
    # JS / HTML 必须每次重新验证：内嵌页 neural.html、architecture.html 更新频繁，
    # 24h 强缓存会让浏览器跑到旧版脚本（曾导致旧 neural.html 缓存残留 SyntaxError）。
    # VRM 模型体积大，才允许短缓存减少重复下载。
    cache = "no-cache" if target.suffix.lower() in (".js", ".html") else "public, max-age=86400"
    return web.FileResponse(target, headers={"Cache-Control": cache})


async def on_startup(app: web.Application) -> None:
    app["tasks"] = [
        asyncio.create_task(mqtt_loop()),
        asyncio.create_task(vitals_loop()),
        asyncio.create_task(ASR.warmup()),
    ]


async def on_cleanup(app: web.Application) -> None:
    tasks = app.get("tasks", [])
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


def build_app() -> web.Application:
    """组装 LIVE 页的 aiohttp 应用（路由 + 生命周期钩子），不启动监听。

    单独拆出来便于测试直接盘点路由（例如 /static/neural-panel.css）。
    """
    app = web.Application(client_max_size=16 * 1024 * 1024)
    app.router.add_get("/", index)
    app.router.add_get("/ws", ws_handler)
    app.router.add_get("/api/health", health)
    app.router.add_get("/api/memory/themes", api_memory_themes)
    app.router.add_get("/api/memory/dreams", api_memory_dreams)
    app.router.add_get("/api/voices", api_voices)
    app.router.add_post("/api/asr", api_asr)
    app.router.add_post("/api/memory/themes/refresh", api_memory_themes_refresh)
    app.router.add_post("/api/memory/themes/undo", api_memory_themes_undo)
    app.router.add_patch("/api/memory/themes/{topic}", api_memory_theme_update)
    app.router.add_get("/api/memory/search", api_memory_search)
    app.router.add_get("/api/memory/search/export", api_memory_search_export)
    app.router.add_get("/api/memory/themes/{topic}/memories", api_memory_theme_memories)
    app.router.add_get("/api/memory/themes/{topic}/memories/export", api_memory_theme_memories_export)
    app.router.add_get("/api/tts", api_tts)
    app.router.add_get("/static/app.js", script)
    app.router.add_get("/static/style.css", stylesheet)
    app.router.add_get("/static/neural-panel.css", neural_stylesheet)
    app.router.add_get("/static/polish.css", polish_stylesheet)
    app.router.add_get("/static/redesign.css", redesign_stylesheet)
    app.router.add_get("/static/assets/{path:.*}", asset)
    app.on_startup.append(on_startup)
    app.on_cleanup.append(on_cleanup)
    return app


def main() -> None:
    app = build_app()
    log.info("live bridge on http://%s:%s", HOST, PORT)
    web.run_app(app, host=HOST, port=PORT, access_log=None)


if __name__ == "__main__":
    main()
