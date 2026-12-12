"""GUI agent 回复读取的纯函数测试。

这些测试不启动任何桌面软件，也不截屏；只验证把可访问性节点过滤成
“这次新出现的回复”的规则。真实窗口行为仍要在本机手动验证。
"""

import pytest

from animat.tools import desktop_ui


def _match(role: str, name: str = "", value: str | None = None) -> dict:
    return {"role": role, "name": name, "value": value}


def test_reply_candidates_keeps_new_dialogue_and_drops_noise():
    baseline = {"旧消息：项目已经初始化。", "Chat", "Send"}
    matches = [
        _match("statictext", "Chat"),
        _match("button", "Stop"),
        _match("statictext", "旧消息：项目已经初始化。"),
        _match("statictext", "好的，我来检查这个项目。"),
        _match("statictext", "好的，我来检查这个项目。"),
        _match("statictext", "测试全部通过，修改了三个文件。"),
        _match("statictext", "帮我修一下这个 bug。"),
        _match("statictext", "OK"),
        _match("statictext", "1"),
        _match("document", "def broken_function():\n    pass"),
        _match("paragraph", value="最后一步已经完成。"),
    ]

    got = desktop_ui._reply_candidates(
        matches, baseline, "帮我修一下这个 bug。"
    )

    assert got == [
        "好的，我来检查这个项目。",
        "测试全部通过，修改了三个文件。",
        "最后一步已经完成。",
    ]


def test_reply_candidates_respects_limit():
    baseline: set[str] = set()
    matches = [_match("statictext", f"第 {i} 条回复内容足够长") for i in range(30)]

    got = desktop_ui._reply_candidates(matches, baseline, "继续", limit=3)

    assert len(got) == 3
    assert got[0] == "第 0 条回复内容足够长"


def test_reply_text_normalizes_whitespace():
    assert desktop_ui._reply_text("  第一行\n\n第二行\t  ") == "第一行 第二行"


def test_prompt_supports_optional_wait_reply():
    """发话工具应支持“发完就等回复”，但默认不阻塞。"""
    import inspect

    sig = inspect.signature(desktop_ui._pc_agent_prompt)
    assert sig.parameters["wait_reply"].default is False
    assert sig.parameters["reply_timeout"].default == 20


def test_agent_is_working_requires_stop_without_send():
    assert desktop_ui._agent_is_working(
        [_match("button", "Stop"), _match("statictext", "Chat")]
    ) is True

    # 同时有发送按钮时，Stop 更像常驻菜单项，不判为正在生成
    assert desktop_ui._agent_is_working(
        [_match("button", "Stop"), _match("button", "Send")]
    ) is False

    assert desktop_ui._agent_is_working(
        [_match("statictext", "Thinking about the task...")]
    ) is True
    assert desktop_ui._agent_is_working(
        [_match("statictext", "改好了，两个测试通过。")]
    ) is False



@pytest.mark.asyncio
async def test_watch_agent_reply_reports_when_text_is_stable(monkeypatch):
    """后台 watcher 读到稳定新文本后只报一次，并把结果留给主动读取。"""
    monkeypatch.setenv("ANIMAT_AGENT_WATCH_INTERVAL", "0.2")
    monkeypatch.setenv("ANIMAT_AGENT_WATCH_SECONDS", "30")

    matches = [
        _match("statictext", "Chat"),
        _match("statictext", "旧消息：已经初始化。"),
        _match("statictext", "改好了，三个测试都通过。"),
    ]

    async def fake_find(_window: str):
        return matches, {"ok": True}

    reports: list[tuple] = []

    async def fake_report(aid, summary, ok, stopped=False, announce_text=""):
        reports.append((aid, summary, ok, stopped, announce_text))

    monkeypatch.setattr(desktop_ui, "_find_matches", fake_find)
    monkeypatch.setattr(desktop_ui.pc_tools, "_report", fake_report)

    app_id = "trae"
    desktop_ui._state["reply_baseline"][app_id] = {
        "texts": {"Chat", "旧消息：已经初始化。"},
        "prompt": "修一下测试",
        "at": 0,
        "trusted": True,
    }
    desktop_ui._state["reply_last"].pop(app_id, None)
    try:
        await desktop_ui._watch_agent_reply(
            {"id": app_id, "label": "Trae"}, "w-1", app_id, "修一下测试"
        )
    finally:
        desktop_ui._state["reply_baseline"].pop(app_id, None)
        desktop_ui._state["reply_last"].pop(app_id, None)

    assert len(reports) == 1
    assert "改好了" in reports[0][1]
    assert reports[0][2] is True
    assert reports[0][4] == "Trae 回你了。"


@pytest.mark.asyncio
async def test_watch_agent_reply_reports_stop_without_text(monkeypatch):
    """看到跑过又停了、却一直没有新文字时，报“停了但没读到”。"""
    monkeypatch.setenv("ANIMAT_AGENT_WATCH_INTERVAL", "0.2")
    monkeypatch.setenv("ANIMAT_AGENT_WATCH_SECONDS", "30")

    calls = {"n": 0}

    async def fake_find(_window: str):
        calls["n"] += 1
        if calls["n"] == 1:
            return [_match("button", "Stop")], {"ok": True}
        return [_match("statictext", "Chat")], {"ok": True}

    reports: list[tuple] = []

    async def fake_report(aid, summary, ok, stopped=False, announce_text=""):
        reports.append((aid, summary, ok, stopped, announce_text))

    monkeypatch.setattr(desktop_ui, "_find_matches", fake_find)
    monkeypatch.setattr(desktop_ui.pc_tools, "_report", fake_report)

    app_id = "trae"
    desktop_ui._state["reply_baseline"][app_id] = {
        "texts": {"Chat"},
        "prompt": "跑一下测试",
        "at": 0,
        "trusted": True,
    }
    desktop_ui._state["reply_last"].pop(app_id, None)
    try:
        await desktop_ui._watch_agent_reply(
            {"id": app_id, "label": "Trae"}, "w-1", app_id, "跑一下测试"
        )
    finally:
        desktop_ui._state["reply_baseline"].pop(app_id, None)
        desktop_ui._state["reply_last"].pop(app_id, None)

    assert len(reports) == 1
    assert "没读到" in reports[0][1]
    assert reports[0][3] is True
    assert reports[0][4] == "Trae 停了，我没读到回复。"


