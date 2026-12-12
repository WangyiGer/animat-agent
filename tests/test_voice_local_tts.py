"""本地离线 TTS 测试。

不联网、不播放声音；只让 Windows 自带 System.Speech 把一句话写成 wav，
然后检查文件头。非 Windows 环境跳过。
"""

import sys
import types
import wave

import pytest

from webui.live import voice


@pytest.mark.asyncio
async def test_windows_sapi_writes_valid_wav(tmp_path):
    if sys.platform != "win32":
        pytest.skip("SAPI 只在 Windows 上可用")
    tts = voice.WindowsSapiTTS(tmp_path)
    path = await tts.synth("你好，我是本地离线声音。", voice.LOCAL_VOICE)
    assert path.suffix == ".wav"
    assert path.stat().st_size > 1000
    with wave.open(str(path), "rb") as wf:
        assert wf.getnchannels() == 1
        assert wf.getnframes() > 0


@pytest.mark.asyncio
async def test_edge_tts_local_voice_uses_sapi_without_network(tmp_path):
    if sys.platform != "win32":
        pytest.skip("SAPI 只在 Windows 上可用")
    tts = voice.EdgeTTS(tmp_path)
    path = await tts.synth("离线音色测试。", voice.LOCAL_VOICE)
    assert path.suffix == ".wav"
    assert path.stat().st_size > 1000


@pytest.mark.asyncio
async def test_edge_tts_falls_back_to_sapi_when_network_fails(tmp_path, monkeypatch):
    if sys.platform != "win32":
        pytest.skip("SAPI 只在 Windows 上可用")

    class BoomCommunicate:
        def __init__(self, *args, **kwargs):
            raise RuntimeError("simulated network failure")

    fake_edge = types.SimpleNamespace(Communicate=BoomCommunicate)
    monkeypatch.setitem(sys.modules, "edge_tts", fake_edge)

    tts = voice.EdgeTTS(tmp_path)
    path = await tts.synth("断网回退测试。", "zh-CN-XiaoyiNeural")
    assert path.suffix == ".wav"
    assert path.stat().st_size > 1000

