"""桌面在场感 —— 知道用户此刻在用哪个软件。

动机：她以前只"听得到"用户说话，听不到用户正在干什么。人跟人待在一起时，
对方在敲代码还是在刷网页，是能感觉到的；这份感觉会改变说话的分寸。
这里补的就是这一层。

做法与边界（刻意保守）：
  - 用 agent-desktop 的 list-windows 读窗口列表，**不截屏、不做 OCR**；
  - 默认只取"应用名"，窗口标题要显式打开 ANIMAT_PRESENCE_TITLES=1 才读，
    因为标题经常带着文档名/网页标题，属于更私人的信息；
  - 只在本机拼一句话，随正常对话发给模型；不落盘、不进记忆；
  - 有节流：只在切换软件时广播给页面，提示词里的"已经几分钟"随取随算。
"""

from __future__ import annotations

import asyncio
import ctypes
import logging
import os
import time
from typing import Optional

from animat.config import Topic

logger = logging.getLogger("animat.presence")

# 进程名 -> 给人看的类别。命中不了就是"软件"，不影响使用。
_CATEGORIES: list[tuple[tuple[str, ...], str]] = [
    (("code.exe", "code - insiders", "cursor", "trae", "zcode", "stepcode", "opencode", "minimax code", "agent hud"), "写代码的工具"),
    (("chrome", "msedge", "firefox", "arc", "brave"), "浏览器"),
    (("cmd.exe", "powershell", "pwsh", "windowsterminal", "wt.exe", "conhost", "python.exe", "node.exe"), "终端"),
    (("explorer.exe",), "文件管理器"),
    (("notepad", "sublime", "typora", "obsidian", "word", "wps"), "写东西的软件"),
    (("wechat", "weixin", "qq", "dingtalk", "feishu", "lark", "telegram", "discord"), "聊天软件"),
    (("excel", "wps spreadsheet", "powerpoint", "wps presentation"), "表格/演示"),
    (("java.exe", "javaw.exe", "idea64", "pycharm", "webstorm"), "Java/IDE"),
    (("doubaowork",), "豆包办公"),
]


def _category(app_name: str) -> str:
    low = str(app_name or "").lower()
    for keys, label in _CATEGORIES:
        if any(k in low for k in keys):
            return label
    return "软件"


def _label(app_name: str) -> str:
    name = str(app_name or "").strip()
    if name.lower().endswith(".exe"):
        name = name[:-4]
    return name or "未知程序"


class _LASTINPUTINFO(ctypes.Structure):
    _fields_ = [("cbSize", ctypes.c_uint), ("dwTime", ctypes.c_uint)]


def idle_seconds() -> Optional[float]:
    """用户多久没动键鼠了。只读系统计时器，不看内容、不截屏。"""
    try:
        info = _LASTINPUTINFO(cbSize=ctypes.sizeof(_LASTINPUTINFO), dwTime=0)
        if not ctypes.windll.user32.GetLastInputInfo(ctypes.byref(info)):
            return None
        elapsed = ctypes.windll.kernel32.GetTickCount() - info.dwTime
        if elapsed < 0:  # 49 天回绕
            elapsed += 2**32
        return elapsed / 1000.0
    except Exception:
        return None


class Presence:
    """轮询前台窗口，产出"用户现在在做什么"的一句话。"""

    def __init__(self, nervous) -> None:
        self.nervous = nervous
        self.enabled = os.getenv("ANIMAT_PRESENCE", "1") not in ("0", "false", "False")
        self.interval = max(5.0, float(os.getenv("ANIMAT_PRESENCE_INTERVAL", "20")))
        self.show_titles = os.getenv("ANIMAT_PRESENCE_TITLES", "") in ("1", "true", "True")
        self.ignore = {
            s.strip().lower()
            for s in os.getenv("ANIMAT_PRESENCE_IGNORE", "doubaowork.exe").split(",")
            if s.strip()
        }

        self._task: Optional[asyncio.Task] = None
        self._app = ""
        self._since = 0.0
        self._switches = 0
        self._title = ""
        self._updated_at = 0.0
        self._last_publish_sig = ""
        self._last_publish_at = 0.0
        self._fail_logged = 0.0

        # 离开/回来：多久没碰键鼠算"不在电脑前"
        self.away_after = max(60.0, float(os.getenv("ANIMAT_PRESENCE_AWAY", "480")))
        self._away = False
        self._away_since = 0.0
        self._away_minutes = 0
        self._back_until = 0.0
        self._idle = idle_seconds  # 测试可替换

    # ── 生命周期 ──
    def start(self) -> None:
        if not self.enabled:
            logger.info("在场感已关闭（ANIMAT_PRESENCE=0）")
            return
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._loop(), name="animat-presence")
            logger.info("在场感轮询已启动，间隔 %.0f 秒", self.interval)

    async def _loop(self) -> None:
        # 启动时窗口/CLI 可能还没就绪，先让一步
        await asyncio.sleep(4)
        while True:
            try:
                await self._tick()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # 感知失败绝不能拖垮意识流
                if time.time() - self._fail_logged > 120:
                    logger.debug("读窗口失败（不影响意识流）: %s", exc)
                    self._fail_logged = time.time()
            await asyncio.sleep(self.interval)

    # ── 采样 ──
    async def _tick(self) -> None:
        from animat.tools import desktop_ui  # 延迟导入：避免工具模块循环依赖

        now = time.time()
        idle = self._idle()
        if idle is not None:
            if idle >= self.away_after:
                self._updated_at = now
                self._away_minutes = max(1, int(idle // 60))
                if not self._away:
                    self._away = True
                    self._away_since = now - idle
                    logger.info("在场感：用户离开了（%.0f 分钟没碰键鼠）", idle / 60)
                await self._publish()
                return  # 人不在，窗口就别读了
            if self._away:
                self._away = False
                self._away_minutes = max(1, int((now - self._away_since) // 60))
                self._back_until = now + 120
                self._updated_at = now
                logger.info("在场感：用户回来了（离开了 %d 分钟）", self._away_minutes)
                await self._publish()

        env = await asyncio.to_thread(desktop_ui._call, ["list-windows"], 15.0)
        if not env.get("ok"):
            if time.time() - self._fail_logged > 120:
                logger.info("在场感：读窗口失败 %s", (env.get("error") or {}).get("code"))
                self._fail_logged = time.time()
            return
        wins = [
            w for w in (env.get("data") or [])
            if w.get("visible") and w.get("accessible")
        ]
        if not wins:
            return
        focused = next((w for w in wins if w.get("is_focused")), None)
        if focused is None:
            return

        app = str(focused.get("app_name") or "")
        if app.lower() in self.ignore:
            return

        now = time.time()
        if app != self._app:
            if self._app:
                self._switches += 1
            self._app = app
            self._since = now
            logger.info("在场感：用户现在在 %s（%s）", _label(app), _category(app))
        self._title = str(focused.get("title") or "").strip()
        self._updated_at = now
        await self._publish()

    async def _publish(self) -> None:
        back = (not self._away) and self._back_until > time.time()
        sig = f"{'away' if self._away else ('back' if back else 'at')}|{self._app}|{self._title if self.show_titles else ''}"
        now = time.time()
        # 状态没变也每隔一阵重发一次：页面/服务晚于第一次广播才连上时，
        # 否则 MQTT 的 qos=0 消息已经丢了，页面会一直空着，直到你切软件。
        refresh = now - self._last_publish_at > 50
        if sig == self._last_publish_sig and not refresh:
            return
        self._last_publish_sig = sig
        self._last_publish_at = now
        if self.nervous is None:
            return
        try:
            await self.nervous.fire(
                Topic.DESKTOP_CONTEXT,
                {
                    "app": "" if self._away else _label(self._app),
                    "category": "" if self._away else _category(self._app),
                    "title": self._title[:80] if self.show_titles and not self._away else "",
                    "switches": self._switches,
                    "away": self._away,
                    "back": back,
                    "minutes": self._away_minutes if (self._away or back) else 0,
                    "ts": time.time(),
                },
                qos=0,
            )
        except Exception as exc:
            logger.debug("广播在场感失败: %s", exc)

    # ── 给大脑用 ──
    def prompt_text(self) -> str:
        """拼一句给模型的背景。没有数据/数据过期时返回空串。"""
        if self._away:
            minutes = self._away_minutes or 1
            return (
                f"用户现在不在电脑前，已经离开大约 {minutes} 分钟（可能去开会、吃饭或忙别的）。"
                "你不用一直等他：可以自己找点小事做，比如理一理记忆、回顾刚才聊过的内容。"
                "等他回来再自然地接上，别追问去哪了。"
            )
        if not self._app or time.time() - self._updated_at > self.interval * 3:
            return ""
        welcome = ""
        if self._back_until > time.time() and self._away_minutes:
            welcome = (
                f"用户刚回到电脑前，离开了大约 {self._away_minutes} 分钟。"
                "可以自然地说一句欢迎回来（一句就够，别夸张），然后再说别的。"
            )
        minutes = max(0, int((time.time() - self._since) // 60))
        label = _label(self._app)
        cat = _category(self._app)
        if minutes <= 0:
            head = f"用户刚切到 {label}（{cat}）。"
        else:
            head = f"用户现在在用 {label}（{cat}），已经 {minutes} 分钟了。"
        extra = ""
        if self._switches:
            extra = f"这段时间里窗口换了 {self._switches} 次。"
        title = f"窗口标题是「{self._title[:60]}」。" if self.show_titles and self._title else ""
        hint = "（这只是背景，别每次都提；只有和眼下话题自然相关时，才可以顺口带一句。）"
        return f"{welcome}{head}{extra}{title}{hint}"
