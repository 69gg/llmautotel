"""拟真环境底噪合成与混音：为通话下行注入柔和的办公室/话务环境声。"""

from __future__ import annotations

import math

import numpy as np
from pipecat.audio.mixers.base_audio_mixer import BaseAudioMixer
from pipecat.frames.frames import Frame, MixerControlFrame, MixerEnableFrame, TTSAudioRawFrame
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor

_LOOP_SECONDS = 12
_CROSSFADE_SECONDS = 0.5
_INT16_SCALE = 32767.0


def synthesize_office_ambience(sample_rate: int, *, seed: int = 20261206) -> np.ndarray:
    """合成可无缝循环的轻度办公室/呼叫中心环境声（单位 RMS 浮点波形）。

    组合三层要素以接近真实房间与办公环境：
    1. 1/f 暖色房间底噪（带高频滚降，避免白噪声刺耳嘶声）；
    2. 3 组慢包络调制的 280-1500 Hz 远场人声底噪（模拟远处同事轻声交谈）；
    3. 极轻的平滑室内微动声（避免纯稳态声过于机械）。
    """
    if sample_rate <= 0:
        raise ValueError("sample_rate must be positive")
    rng = np.random.default_rng(seed)
    fade_samples = max(1, int(sample_rate * _CROSSFADE_SECONDS))
    total_samples = max(fade_samples * 4, sample_rate * _LOOP_SECONDS)
    raw_len = total_samples + fade_samples

    freqs = np.fft.rfftfreq(raw_len, d=1.0 / sample_rate)
    # 1. 房间低频/中频暖底噪：1 / sqrt(f + 60) + 3.5kHz 以上柔和滚降
    room_spec = rng.normal(size=freqs.shape) + 1j * rng.normal(size=freqs.shape)
    pink_weight = 1.0 / np.sqrt(freqs + 60.0)
    high_rolloff = 1.0 / (1.0 + (freqs / 3200.0) ** 2)
    low_cut = (freqs / 45.0) ** 2 / (1.0 + (freqs / 45.0) ** 2)
    room = np.fft.irfft(room_spec * pink_weight * high_rolloff * low_cut, n=raw_len)

    # 2. 远场轻声交谈感（中频共振带 + 慢随机包络调制）
    babble_band = np.exp(-0.5 * ((freqs - 720.0) / 360.0) ** 2) + 0.55 * np.exp(
        -0.5 * ((freqs - 1350.0) / 320.0) ** 2
    )
    murmur = np.zeros(raw_len, dtype=np.float64)
    t = np.arange(raw_len, dtype=np.float64) / sample_rate
    for idx in range(3):
        voice_spec = (
            rng.normal(size=freqs.shape) + 1j * rng.normal(size=freqs.shape)
        ) * babble_band
        carrier = np.fft.irfft(voice_spec, n=raw_len)
        carrier_rms = float(np.sqrt(np.mean(carrier * carrier))) or 1.0
        carrier /= carrier_rms
        # 1.1~2.4 Hz 平滑多音节起伏包络
        f1 = 1.1 + 0.55 * idx
        f2 = 1.7 + 0.43 * idx
        p1, p2 = rng.uniform(0, 2 * math.pi, size=2)
        wave = 0.45 + 0.35 * np.sin(2 * math.pi * f1 * t + p1)
        wave = wave + 0.25 * np.sin(2 * math.pi * f2 * t + p2)
        env = np.clip(wave, 0.05, 1.0)
        murmur += carrier * env

    room_rms = float(np.sqrt(np.mean(room * room))) or 1.0
    murmur_rms = float(np.sqrt(np.mean(murmur * murmur))) or 1.0
    combined = 0.65 * (room / room_rms) + 0.35 * (murmur / murmur_rms)

    # 首尾等功率交叉淡入淡出，消除循环接缝爆音
    head = combined[:total_samples].copy()
    tail = combined[total_samples:]
    angle = np.linspace(0.0, math.pi / 2.0, fade_samples, dtype=np.float64)
    head[:fade_samples] = head[:fade_samples] * np.sin(angle) + tail * np.cos(angle)

    rms = float(np.sqrt(np.mean(head * head))) or 1.0
    normalized = (head / rms).astype(np.float32)
    return normalized


class AmbientNoiseGenerator:
    """线程/协程安全的循环底噪生成器与 16-bit PCM 混音器。"""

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
            self._loop = synthesize_office_ambience(sample_rate)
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


class AmbientNoiseMixer(BaseAudioMixer):
    """接入 Pipecat OutputTransport 的连续背景音混音器（适用于浏览器 WebRTC）。"""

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
