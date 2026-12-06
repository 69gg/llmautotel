"""拟真环境底噪加载、混音与 WebRTC 连续播放接入。

底噪素材来源于 Wikimedia Commons CC0 授权的真实大厅人群交谈录音
（360703_eguobyte_large-crowd-medium-distance-stereo.wav 裁剪交叉淡入淡出循环版）。
"""

from __future__ import annotations

import math
from functools import lru_cache
from pathlib import Path
from typing import Any

import av
import numpy as np
from pipecat.audio.mixers.base_audio_mixer import BaseAudioMixer
from pipecat.frames.frames import Frame, MixerControlFrame, MixerEnableFrame, TTSAudioRawFrame
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor

_LOOP_SECONDS = 12
_CROSSFADE_SECONDS = 0.5
_INT16_SCALE = 32767.0
_ASSET_PATH = Path(__file__).resolve().parent / "assets" / "hall_ambience.ogg"


def _apply_loop_crossfade(signal: np.ndarray, sample_rate: int, fade_secs: float) -> np.ndarray:
    fade = min(max(1, int(sample_rate * fade_secs)), len(signal) // 4)
    if fade <= 1 or len(signal) <= fade * 2:
        rms = float(np.sqrt(np.mean(signal * signal))) or 1.0
        return (signal / rms).astype(np.float32)
    loop_len = len(signal) - fade
    head = signal[:loop_len].copy()
    tail = signal[loop_len:]
    angle = np.linspace(0.0, math.pi / 2.0, fade, dtype=np.float64)
    head[:fade] = head[:fade] * np.sin(angle) + tail * np.cos(angle)
    rms = float(np.sqrt(np.mean(head * head))) or 1.0
    return (head / rms).astype(np.float32)


def synthesize_office_ambience(sample_rate: int, *, seed: int = 20261206) -> np.ndarray:
    """回退合成轻度办公环境声（仅当内置真实大厅音频文件不可用时启用）。"""
    if sample_rate <= 0:
        raise ValueError("sample_rate must be positive")
    rng = np.random.default_rng(seed)
    fade_samples = max(1, int(sample_rate * _CROSSFADE_SECONDS))
    total_samples = max(fade_samples * 4, sample_rate * _LOOP_SECONDS)
    raw_len = total_samples + fade_samples

    freqs = np.fft.rfftfreq(raw_len, d=1.0 / sample_rate)
    room_spec = rng.normal(size=freqs.shape) + 1j * rng.normal(size=freqs.shape)
    pink_weight = 1.0 / np.sqrt(freqs + 60.0)
    high_rolloff = 1.0 / (1.0 + (freqs / 3200.0) ** 2)
    low_cut = (freqs / 45.0) ** 2 / (1.0 + (freqs / 45.0) ** 2)
    room = np.fft.irfft(room_spec * pink_weight * high_rolloff * low_cut, n=raw_len)
    room_rms = float(np.sqrt(np.mean(room * room))) or 1.0
    return _apply_loop_crossfade(room / room_rms, sample_rate, _CROSSFADE_SECONDS)


@lru_cache(maxsize=4)
def load_hall_ambience(sample_rate: int) -> np.ndarray:
    """加载并重采样内置 CC0 真实大厅交谈底噪为可无缝循环的单位 RMS 波形。"""
    if sample_rate <= 0:
        raise ValueError("sample_rate must be positive")
    if not _ASSET_PATH.is_file():
        return synthesize_office_ambience(sample_rate)

    resampler = av.AudioResampler(format="s16", layout="mono", rate=sample_rate)
    chunks: list[np.ndarray] = []
    with av.open(str(_ASSET_PATH)) as container:
        for frame in container.decode(audio=0):
            for out in resampler.resample(frame):
                chunks.append(out.to_ndarray().reshape(-1).astype(np.float64))
        for out in resampler.resample(None):
            chunks.append(out.to_ndarray().reshape(-1).astype(np.float64))

    if not chunks:
        return synthesize_office_ambience(sample_rate)
    decoded = np.concatenate(chunks) / 32768.0
    # 跳过 Opus 编解码首尾约 100ms 预填充静音，保留完整大厅人声循环段
    trim = min(int(sample_rate * 0.1), len(decoded) // 8)
    if len(decoded) > trim * 3:
        decoded = decoded[trim:-trim]
    return _apply_loop_crossfade(decoded, sample_rate, 0.5)


class AmbientNoiseGenerator:
    """循环大厅底噪生成器与 16-bit PCM 混音器。"""

    def __init__(self, *, enabled: bool = True, level: float = 0.015) -> None:
        self.enabled = enabled
        self.level = max(0.0, min(0.2, float(level)))
        self._sample_rate = 0
        self._loop: np.ndarray | None = None
        self._cursor = 0

    def configure(self, sample_rate: int) -> None:
        if sample_rate <= 0:
            return
        if self._loop is None or self._sample_rate != sample_rate:
            self._sample_rate = sample_rate
            self._loop = load_hall_ambience(sample_rate)
            self._cursor = 0

    def mix(self, audio: bytes, sample_rate: int | None = None, num_channels: int = 1) -> bytes:
        if not self.enabled or self.level <= 0 or len(audio) < 2:
            return audio
        if sample_rate is not None and sample_rate != self._sample_rate:
            self.configure(sample_rate)
        if self._loop is None:
            return audio

        channels = max(1, num_channels)
        sample_count = len(audio) // 2
        frames = sample_count // channels
        if frames <= 0:
            return audio
        usable_samples = frames * channels
        usable_bytes = usable_samples * 2

        loop = self._loop
        loop_len = len(loop)
        pos = self._cursor
        end = pos + frames
        if end <= loop_len:
            noise_mono = loop[pos:end]
        else:
            first = loop_len - pos
            chunks = [loop[pos:]]
            remaining = frames - first
            while remaining >= loop_len:
                chunks.append(loop)
                remaining -= loop_len
            if remaining > 0:
                chunks.append(loop[:remaining])
            noise_mono = np.concatenate(chunks)
        self._cursor = end % loop_len

        noise = noise_mono if channels == 1 else np.repeat(noise_mono, channels)
        base = np.frombuffer(audio[:usable_bytes], dtype=np.int16).astype(np.float32)
        scaled = base + noise * (self.level * _INT16_SCALE)
        mixed = np.clip(scaled, -32768.0, 32767.0).astype(np.int16)
        if usable_bytes == len(audio):
            return mixed.tobytes()
        return mixed.tobytes() + audio[usable_bytes:]


def _wrap_audio_track(track: Any, generator: AmbientNoiseGenerator) -> None:
    """在 SmallWebRTC RawAudioTrack.recv 出口连续混音，保证打断与静默期不断音。"""
    if getattr(track, "_llmautotel_ambience_wrapped", False):
        return
    sample_rate = getattr(track, "_sample_rate", 24000)
    generator.configure(sample_rate)
    original_recv = track.recv

    async def recv_with_ambience() -> av.AudioFrame:
        frame = await original_recv()
        if not generator.enabled or generator.level <= 0:
            return frame
        pcm = frame.to_ndarray().astype(np.int16).tobytes()
        mixed = generator.mix(pcm, frame.sample_rate or sample_rate, 1)
        if mixed == pcm:
            return frame
        samples = np.frombuffer(mixed, dtype=np.int16)
        out = av.AudioFrame.from_ndarray(samples[None, :], layout="mono")
        out.sample_rate = frame.sample_rate
        out.pts = frame.pts
        out.time_base = frame.time_base
        return out

    track.recv = recv_with_ambience
    track._llmautotel_ambience_wrapped = True


def attach_continuous_ambience(
    transport: Any, *, enabled: bool = True, level: float = 0.015
) -> None:
    """为 SmallWebRTCTransport 挂接连续背景底噪，不受队列打断或静默空帧影响。"""
    if not enabled or level <= 0:
        return
    client = getattr(transport, "_client", None)
    if client is None or not hasattr(client, "_handle_client_connected"):
        return

    generator = AmbientNoiseGenerator(enabled=enabled, level=level)
    if getattr(client, "_audio_output_track", None) is not None:
        _wrap_audio_track(client._audio_output_track, generator)

    if getattr(client, "_llmautotel_ambience_hooked", False):
        return
    original_connected = client._handle_client_connected

    async def connected_with_ambience() -> None:
        await original_connected()
        track = getattr(client, "_audio_output_track", None)
        if track is not None:
            _wrap_audio_track(track, generator)

    client._handle_client_connected = connected_with_ambience
    client._llmautotel_ambience_hooked = True


class AmbientNoiseMixer(BaseAudioMixer):
    """兼容 Pipecat OutputTransport 的连续背景音混音器。"""

    def __init__(self, *, enabled: bool = True, level: float = 0.015) -> None:
        self._generator = AmbientNoiseGenerator(enabled=enabled, level=level)

    async def start(self, sample_rate: int) -> None:
        self._generator.configure(sample_rate)

    async def stop(self) -> None:
        return None

    async def process_frame(self, frame: MixerControlFrame) -> None:
        if isinstance(frame, MixerEnableFrame):
            self._generator.enabled = frame.enable

    async def mix(self, audio: bytes) -> bytes:
        return self._generator.mix(audio)


class AmbientNoiseProcessor(FrameProcessor):
    """在电话媒体输出前为 TTS 音频帧混入轻度背景声（避免在静默期触发外呼缓冲）。"""

    def __init__(self, *, enabled: bool = True, level: float = 0.015) -> None:
        super().__init__()
        self._generator = AmbientNoiseGenerator(enabled=enabled, level=level)

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)
        if (
            direction == FrameDirection.DOWNSTREAM
            and isinstance(frame, TTSAudioRawFrame)
            and self._generator.enabled
            and self._generator.level > 0
        ):
            mixed = self._generator.mix(frame.audio, frame.sample_rate, frame.num_channels)
            if mixed is not frame.audio:
                await self.push_frame(
                    TTSAudioRawFrame(mixed, frame.sample_rate, frame.num_channels), direction
                )
                return
        await self.push_frame(frame, direction)
