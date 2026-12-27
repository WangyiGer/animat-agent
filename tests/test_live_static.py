"""回归：LIVE 页 HTML 里引用的 /static 资源必须都能被 server.py 路由到。

2026-12-16：neural-panel.css 随神经基质主视图一起提交，但 server.py 忘了
注册 /static/neural-panel.css 路由，页面拿到 404，iframe 与底部体征退回
默认文档流。这里起一个不跑启动钩子的测试 server，逐个请求 index.html 中
出现的静态资源并确认返回 200。
"""
import re
from pathlib import Path

import pytest
from aiohttp import test_utils

LIVE_DIR = Path(__file__).resolve().parents[1] / "webui" / "live"


@pytest.fixture()
def live_app(monkeypatch):
    monkeypatch.syspath_prepend(str(LIVE_DIR))
    from webui.live import server

    app = server.build_app()
    # 测试里不启动 MQTT / vitals / ASR 预热等后台任务
    app.on_startup.clear()
    app.on_cleanup.clear()
    return app


@pytest.mark.asyncio
async def test_index_static_assets_are_served(live_app):
    index = (LIVE_DIR / "index.html").read_text(encoding="utf-8")
    linked = sorted(set(re.findall(r'(?:href|src)="/static/([^"?]+)', index)))
    assert "neural-panel.css" in linked, "index.html 应当引用神经基质样式"
    assert "polish.css" in linked, "index.html 应当引用 LIVE 视觉精修层"
    assert "redesign.css" in linked, "index.html 应当引用 LIVE 重塑视觉层"
    assert "dialogueThread" in index and "当前对话" in index, "右栏应当只展示当前对话"
    assert 'id="streamWeather"' not in index, "右栏不再展示天气卡"
    assert 'id="innerCard"' in index and 'id="innerThoughtText"' in index, "右栏应当有未出口心声卡"
    assert 'id="archBtn"' in index, "顶栏应当提供技术架构入口"

    async with test_utils.TestClient(test_utils.TestServer(live_app)) as client:
        for name in linked:
            resp = await client.get(f"/static/{name}")
            assert resp.status == 200, f"/static/{name} -> {resp.status}"
            body = await resp.text()
            assert body, f"/static/{name} 返回空内容"

        resp = await client.get("/static/neural-panel.css")
        css = await resp.text()
        assert ".neural-view iframe" in css
        assert "Cache-Control" in resp.headers

        resp = await client.get("/static/polish.css")
        polish = await resp.text()
        assert ".stream-weather" in polish and "flex: 0 0 auto" in polish
        assert ".dialogue-thread" in polish and ".turn-user" in polish, "当前对话布局样式应当存在"
        assert "Cache-Control" in resp.headers

        resp = await client.get("/static/redesign.css")
        redesign = await resp.text()
        assert "Cache-Control" in resp.headers
        assert ".dialogue-thread::after" in redesign, "当前对话应当有呼吸感背景装饰"
        assert ".memory-dream-text" in redesign and ".memory-tools" in redesign
        assert "body[data-mood" in redesign, "情绪色温联动样式应当存在"


@pytest.mark.asyncio
async def test_unknown_static_file_is_404(live_app):
    async with test_utils.TestClient(test_utils.TestServer(live_app)) as client:
        resp = await client.get("/static/nope.css")
        assert resp.status == 404

@pytest.mark.asyncio
async def test_architecture_and_html_cache_headers(live_app):
    """HTML 不得强缓存 24h（避免旧 JS 报错）；架构页可通过 /static/assets 访问。"""
    app_js = (LIVE_DIR / "app.js").read_text(encoding="utf-8")
    assert "她在呼吸" in app_js and "它在呼吸" not in app_js

    async with test_utils.TestClient(test_utils.TestServer(live_app)) as client:
        for path in ("/static/assets/architecture.html", "/static/assets/neural.html"):
            resp = await client.get(path)
            assert resp.status == 200, f"{path} -> {resp.status}"
            cc = resp.headers.get("Cache-Control", "")
            assert "no-cache" in cc, f"{path} 不应强缓存: {cc}"

        resp = await client.get("/static/assets/architecture.html")
        html = await resp.text()
        assert "认知循环图" in html and "大白话与背景" in html
        assert "cdn." not in html and "fonts.googleapis" not in html



def test_dialogue_only_holds_user_responses():
    app = (LIVE_DIR / "app.js").read_text(encoding="utf-8")
    css = (LIVE_DIR / "redesign.css").read_text(encoding="utf-8")
    # 自言自语不得写入当前对话气泡，只能更新心声卡并如实标为小声自语
    assert 'setDialogueHer(text, Date.now() / 1000, { response: snapshot ? true : isResponse });' not in app
    assert "if (isResponse) {" in app
    assert 'innerState.kind = "murmur";' in app
    assert "小声自语" in app
    # 刷新恢复历史时，没有真实回应就不拿独白冒充对话气泡
    assert "dialogueState.her = { text: latestAny.text" not in app
    assert "dialogueState.her = latestAny" not in app
    # 窄屏使用标准窗口滚动
    assert "height: auto;" in css


def test_inner_and_reply_strip_model_prefix_tags():
    app = (LIVE_DIR / "app.js").read_text(encoding="utf-8")
    assert "function cleanThoughtText(raw)" in app
    assert "const text = innerState.text ? cleanThoughtText(innerState.text)" in app
