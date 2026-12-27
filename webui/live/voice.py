"""本地语音层：SenseVoice 识别 + Edge TTS 合成。

- ASR：sherpa-onnx 跑 SenseVoiceSmall int8，完全离线，接收浏览器录的 16k 单声道 WAV。
- TTS：edge-tts 调微软神经网络声音，按文本哈希缓存 mp3。
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import logging
import os
import re
import subprocess
import sys
import time
import uuid
import wave
import weakref
from pathlib import Path

# 必须在导入 numpy / sherpa-onnx 前限制数值库线程数：默认按满核开 OpenBLAS 缓冲，
# 本机其它模型（如 Ollama）临时占满虚拟内存时会在初始化阶段直接 abort。
for _thread_env in ("OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS", "MKL_NUM_THREADS", "NUMEXPR_NUM_THREADS"):
    os.environ.setdefault(_thread_env, "1")

import numpy as np

logger = logging.getLogger("live.voice")

ASR_SAMPLE_RATE = 16000
MAX_ASR_SECONDS = 30
MAX_TTS_CHARS = 400

_TAG_RE = re.compile(r"<\|[^|]*\|>")


class ASRUnavailable(RuntimeError):
    pass


def _read_wav(data: bytes) -> np.ndarray:
    with wave.open(io.BytesIO(data), "rb") as wf:
        if wf.getnchannels() != 1:
            raise ValueError("只接受单声道 WAV")
        if wf.getsampwidth() != 2:
            raise ValueError("只接受 16-bit PCM WAV")
        rate = wf.getframerate()
        frames = wf.readframes(wf.getnframes())
    samples = np.frombuffer(frames, dtype=np.int16).astype(np.float32) / 32768.0
    if rate != ASR_SAMPLE_RATE:
        if len(samples) == 0:
            return samples
        target_len = int(round(len(samples) * ASR_SAMPLE_RATE / rate))
        x_old = np.linspace(0.0, 1.0, num=len(samples), endpoint=False)
        x_new = np.linspace(0.0, 1.0, num=target_len, endpoint=False)
        samples = np.interp(x_new, x_old, samples).astype(np.float32)
    if len(samples) > ASR_SAMPLE_RATE * MAX_ASR_SECONDS:
        raise ValueError(f"录音超过 {MAX_ASR_SECONDS} 秒")
    return samples


class SenseVoiceASR:
    """懒加载 SenseVoice；首次请求时加载模型，避免拖慢页面启动。"""

    def __init__(self, model_dir: Path) -> None:
        self.model = model_dir / "model.int8.onnx"
        self.tokens = model_dir / "tokens.txt"
        self._recognizer = None
        self._load_lock = asyncio.Lock()
        self._decode_lock = asyncio.Lock()

    @property
    def ready(self) -> bool:
        return self._recognizer is not None

    def available(self) -> bool:
        return self.model.is_file() and self.tokens.is_file()

    def _load_sync(self):
        import sherpa_onnx

        logger.info("Loading SenseVoice: %s", self.model)
        t0 = time.time()
        recognizer = sherpa_onnx.OfflineRecognizer.from_sense_voice(
            model=str(self.model),
            tokens=str(self.tokens),
            num_threads=2,
            use_itn=True,
            language="zh",
            provider="cpu",
        )
        logger.info("SenseVoice loaded in %.1fs", time.time() - t0)
        return recognizer

    async def _ensure(self):
        if self._recognizer is not None:
            return self._recognizer
        if not self.available():
            raise ASRUnavailable(f"ASR 模型未下载：{self.model}")
        async with self._load_lock:
            if self._recognizer is None:
                self._recognizer = await asyncio.to_thread(self._load_sync)
        return self._recognizer

    async def warmup(self) -> None:
        """启动时预加载，避免第一次说话等模型。"""
        if not self.available():
            logger.warning("ASR model missing: %s", self.model)
            return
        try:
            await self._ensure()
        except Exception as exc:
            logger.warning("ASR warmup failed: %s", exc)

    async def transcribe(self, wav_bytes: bytes) -> str:
        samples = _read_wav(wav_bytes)
        if len(samples) < ASR_SAMPLE_RATE * 0.2:
            return ""
        recognizer = await self._ensure()

        def run() -> str:
            stream = recognizer.create_stream()
            stream.accept_waveform(ASR_SAMPLE_RATE, samples)
            recognizer.decode_stream(stream)
            text = getattr(stream.result, "text", "") or ""
            return _TAG_RE.sub("", text).strip()

        async with self._decode_lock:
            return await asyncio.to_thread(run)


VOICE_CATALOG = [
    {"id": "zh-CN-XiaoyiNeural", "name": "晓伊 · 甜美活泼女声", "gender": "女"},
    {"id": "zh-CN-XiaoxiaoNeural", "name": "晓晓 · 温暖女声", "gender": "女"},
    {"id": "zh-TW-HsiaoChenNeural", "name": "晓臻 · 甜美女声（台湾腔）", "gender": "女"},
    {"id": "zh-CN-YunxiNeural", "name": "云希 · 阳光男声", "gender": "男"},
    {"id": "zh-CN-YunyangNeural", "name": "云扬 · 沉稳男声", "gender": "男"},
    {"id": "zh-CN-YunjianNeural", "name": "云健 · 激昂男声", "gender": "男"},
    {"id": "zh-CN-liaoning-XiaobeiNeural", "name": "晓北 · 东北话", "gender": "女"},
    {"id": "local-zh", "name": "本地离线 · 瑶瑶", "gender": "女"},
]
VOICE_IDS = {v["id"] for v in VOICE_CATALOG}
VOICE_GENDER = {v["id"]: v["gender"] for v in VOICE_CATALOG}
DEFAULT_VOICE = "zh-CN-XiaoyiNeural"
LOCAL_VOICE = "local-zh"

_MD_RE = re.compile(r"[*_`#>]+")


def _edge_rate(value: float) -> str:
    pct = int(round((max(0.5, min(2.0, value)) - 1.0) * 100))
    return f"{pct:+d}%"


class WindowsSapiTTS:
    """Windows 自带 System.Speech 离线合成，输出 wav。

    只在 Windows 上可用；不弹控制台窗口（CREATE_NO_WINDOW），不播放声音，
    只写文件。作为 Edge TTS 断网时的兜底，也可以由用户显式选择 local-zh。
    """

    def __init__(self, cache_dir: Path) -> None:
        self.cache_dir = cache_dir
        self.cache_dir.mkdir(parents=True, exist_ok=True)

    def available(self) -> bool:
        return sys.platform == "win32"

    @staticmethod
    def _powershell() -> str:
        exe = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
        return str(exe) if exe.is_file() else "powershell.exe"

    @staticmethod
    def _voice_candidates(voice: str) -> list[str]:
        gender = VOICE_GENDER.get(voice, "女")
        if voice == LOCAL_VOICE or gender == "女":
            return ["Microsoft Yaoyao", "Microsoft Huihui", "Microsoft Kangkang"]
        return ["Microsoft Kangkang", "Microsoft Huihui", "Microsoft Yaoyao"]

    @staticmethod
    def _build_script(path: Path, text_b64: str, candidates: list[str], rate: float, volume: float) -> str:
        names = ",".join("'" + name.replace("'", "''") + "'" for name in candidates)
        out = str(path).replace("'", "''")
        rate_clamped = max(0.5, min(2.0, rate))
        sapi_rate = max(-6, min(6, int(round((rate_clamped - 1.0) * 5))))
        sapi_volume = max(10, min(100, int(round(max(0.1, min(1.0, volume)) * 100))))
        return f"""$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Speech
$text = [System.Text.Encoding]::UTF8.GetString([System.Convert]::FromBase64String('{text_b64}'))
$s = New-Object System.Speech.Synthesis.SpeechSynthesizer
$s.SetOutputToWaveFile('{out}')
$s.Rate = {sapi_rate}
$s.Volume = {sapi_volume}
foreach ($name in @({names})) {{
  try {{ $s.SelectVoice($name); break }} catch {{}}
}}
try {{ $s.Speak($text) }} finally {{ $s.Dispose() }}
"""

    def _synth_sync(self, text: str, voice: str, rate: float, volume: float, path: Path) -> None:
        text_b64 = base64.b64encode(text.encode("utf-8")).decode("ascii")
        script = self._build_script(path, text_b64, self._voice_candidates(voice), rate, volume)
        encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
        cmd = [
            self._powershell(),
            "-NoProfile",
            "-NonInteractive",
            "-WindowStyle", "Hidden",
            "-EncodedCommand", encoded,
        ]
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if proc.returncode != 0 or not path.is_file() or path.stat().st_size == 0:
            detail = (proc.stderr or proc.stdout or "").strip()[-300:]
            raise RuntimeError(f"本地 TTS 失败（code={proc.returncode}）：{detail}")

    async def synth(self, text: str, voice: str, rate: float = 1.0, volume: float = 0.8) -> Path:
        voice = voice if voice in VOICE_IDS else LOCAL_VOICE
        key = hashlib.sha1(
            f"sapi|{voice}|{rate:.2f}|{volume:.2f}|{text}".encode("utf-8")
        ).hexdigest()[:20]
        path = self.cache_dir / f"{key}.wav"
        if path.is_file() and path.stat().st_size > 0:
            return path
        tmp = path.with_name(f"{path.name}.{uuid.uuid4().hex}.part")
        try:
            await asyncio.to_thread(self._synth_sync, text, voice, rate, volume, tmp)
            tmp.replace(path)
        finally:
            tmp.unlink(missing_ok=True)
        logger.info("本地 TTS %s -> %s (%d chars)", voice, path.name, len(text))
        return path


class EdgeTTS:
    def __init__(self, cache_dir: Path) -> None:
        self.cache_dir = cache_dir
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.sapi = WindowsSapiTTS(cache_dir)
        self._sem = asyncio.Semaphore(2)
        # 同一 key 的合成必须串行；否则两个请求会写同一个 .part 临时文件。
        # 弱引用字典：请求结束后锁可被回收，长期运行不会按文本无限增长。
        self._key_locks: weakref.WeakValueDictionary[str, asyncio.Lock] = (
            weakref.WeakValueDictionary()
        )
        self._key_locks_guard = asyncio.Lock()

    async def _lock_for(self, key: str) -> asyncio.Lock:
        async with self._key_locks_guard:
            return self._key_locks.setdefault(key, asyncio.Lock())

    @staticmethod
    def clean(text: str) -> str:
        text = _MD_RE.sub("", text or "").strip()
        text = re.sub(r"\s+", " ", text)
        if len(text) > MAX_TTS_CHARS:
            cut = max(text.rfind("。", 0, MAX_TTS_CHARS), text.rfind("！", 0, MAX_TTS_CHARS),
                      text.rfind("？", 0, MAX_TTS_CHARS), text.rfind(".", 0, MAX_TTS_CHARS))
            text = text[: cut + 1] if cut > 80 else text[:MAX_TTS_CHARS]
        return text

    async def synth(self, text: str, voice: str, rate: float = 1.0, volume: float = 0.8) -> Path:
        text = self.clean(text)
        if not text:
            raise ValueError("空文本")
        if voice not in VOICE_IDS:
            voice = DEFAULT_VOICE
        volume = max(0.1, min(1.0, volume))

        # 显式选本地离线：不碰网络，直接用 Windows 自带声音。
        if voice == LOCAL_VOICE and self.sapi.available():
            return await self.sapi.synth(text, voice, rate=rate, volume=volume)

        import edge_tts

        key = hashlib.sha1(f"{voice}|{rate:.2f}|{volume:.2f}|{text}".encode("utf-8")).hexdigest()[:20]
        path = self.cache_dir / f"{key}.mp3"
        if path.is_file() and path.stat().st_size > 0:
            return path

        lock = await self._lock_for(key)
        async with lock:
            # 拿到同 key 锁后再查一次：另一个请求可能刚刚完成并落盘。
            if path.is_file() and path.stat().st_size > 0:
                return path

            # 同 key 已经串行；这里的 semaphore 只限制不同 key 的并发合成数。
            async with self._sem:
                tmp = path.with_name(f"{path.name}.{uuid.uuid4().hex}.part")
                try:
                    communicate = edge_tts.Communicate(
                        text,
                        voice,
                        rate=_edge_rate(rate),
                        volume=f"{int(round((volume - 1.0) * 100)):+d}%",
                    )
                    await communicate.save(str(tmp))
                    tmp.replace(path)
                except Exception as exc:
                    # 断网/微软接口失败时退回本机 SAPI，保证声音不至于完全消失。
                    if self.sapi.available():
                        logger.warning("Edge TTS 失败，回退本地 SAPI: %s", exc)
                        return await self.sapi.synth(text, voice, rate=rate, volume=volume)
                    raise
                finally:
                    tmp.unlink(missing_ok=True)

        logger.info("TTS %s -> %s (%d chars)", voice, path.name, len(text))
        return path
