"""客户语音性别检测：采集前几秒有效语音，调用本地分类服务，供下一轮对话使用。"""

from __future__ import annotations

import array
import asyncio
import math
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING

import httpx
from pipecat.frames.frames import Frame, InputAudioRawFrame
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor

if TYPE_CHECKING:
    from llmautotel.models import VoiceSettings

VOICE_RMS_THRESHOLD = 120.0
SAMPLE_RATE = 16000
BYTES_PER_SECOND = SAMPLE_RATE * 2  # 16-bit mono


@dataclass(frozen=True)
class GenderResult:
    gender: str  # "male" | "female"
    confidence: float


def gender_note(gender: str) -> str:
    if gender == "female":
        return (
            "【客户性别】经语音分析，客户是女性。请用‘女士’称呼客户；"
            "此前‘不要称呼先生/女士’的限制在已获得该分析结果后不再适用。"
            "客户自己说明性别或称呼时以客户为准。"
        )
    if gender == "male":
        return (
            "【客户性别】经语音分析，客户是男性。请用‘先生’称呼客户；"
            "此前‘不要称呼先生/女士’的限制在已获得该分析结果后不再适用。"
            "客户自己说明性别或称呼时以客户为准。"
        )
    return ""


class GenderServiceClient:
    """调用本机 voice-gender 服务；失败时静默返回 None，不打断通话。"""

    def __init__(self, url: str, timeout: float = 8.0) -> None:
        self.url = url.rstrip("/") + "/classify"
        self.timeout = timeout

    async def classify(self, pcm: bytes) -> GenderResult | None:
        try:
            async with httpx.AsyncClient(timeout=self.timeout) as client:
                response = await client.post(
                    self.url,
                    content=pcm,
                    headers={"Content-Type": "application/octet-stream"},
                )
            if response.status_code != 200:
                return None
            payload = response.json()
        except Exception:
            return None
        gender = payload.get("gender")
        if gender not in {"male", "female"}:
            return None
        try:
            confidence = float(payload.get("confidence") or 0.0)
        except (TypeError, ValueError):
            confidence = 0.0
        return GenderResult(gender, confidence)


class GenderTap(FrameProcessor):
    """挂在输入音频之后：累计前 N 秒有效语音，异步识别一次性别。"""

    def __init__(
        self,
        settings: VoiceSettings,
        on_result: Callable[[GenderResult], Awaitable[None]],
        *,
        client: GenderServiceClient | None = None,
    ) -> None:
        super().__init__()
        self.enabled = bool(settings.gender_detection_enabled)
        self.sample_bytes = int(settings.gender_sample_seconds * BYTES_PER_SECOND)
        self.min_confidence = float(settings.gender_min_confidence)
        self.client = client or GenderServiceClient(settings.gender_service_url)
        self.on_result = on_result
        self._buffer = bytearray()
        self._started = False
        self._voiced_bytes = 0
        self._attempts = 0
        self._max_attempts = 3
        self._task: asyncio.Task[None] | None = None
        self._done = False

    @staticmethod
    def _voiced(audio: bytes) -> bool:
        usable = len(audio) - (len(audio) % 2)
        if usable <= 0:
            return False
        samples = array.array("h")
        samples.frombytes(audio[:usable])
        if not samples:
            return False
        rms = math.sqrt(sum(sample * sample for sample in samples) / len(samples))
        return rms >= VOICE_RMS_THRESHOLD

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)
        if (
            self.enabled
            and not self._done
            and self._task is None
            and isinstance(frame, InputAudioRawFrame)
            and frame.sample_rate == SAMPLE_RATE
            and frame.num_channels == 1
            and len(frame.audio) >= 2
        ):
            # 从第一次检测到人声开始，连续采集从开始说话起的前 N 秒音频。
            # 触发条件：累计 2 秒有声帧，或总窗口达到 4 秒且至少有 0.6 秒人声
            # （照顾短句/句间停顿，避免一直凑不满 2 秒）。
            voiced = self._voiced(frame.audio)
            if not self._started:
                if not voiced:
                    await self.push_frame(frame, direction)
                    return
                self._started = True
            self._buffer.extend(frame.audio)
            if voiced:
                self._voiced_bytes += len(frame.audio)
            total = len(self._buffer)
            enough_speech = self._voiced_bytes >= self.sample_bytes
            enough_window = (
                total >= self.sample_bytes * 2 and self._voiced_bytes >= int(0.6 * BYTES_PER_SECOND)
            )
            if enough_speech or enough_window:
                pcm = bytes(self._buffer[: self.sample_bytes])
                self._buffer.clear()
                self._voiced_bytes = 0
                self._started = False
                self._attempts += 1
                if self._attempts >= self._max_attempts:
                    self._done = True
                self._task = asyncio.create_task(self._classify(pcm))
        await self.push_frame(frame, direction)

    async def _classify(self, pcm: bytes) -> None:
        try:
            result = await self.client.classify(pcm)
        except Exception:
            result = None
        self._task = None
        if result is not None and result.confidence >= self.min_confidence:
            self._done = True
            try:
                await self.on_result(result)
            except Exception:
                pass
        elif self._attempts >= self._max_attempts:
            self._done = True

    async def stop(self) -> None:
        if self._task is not None and not self._task.done():
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)


async def classify_pcm(
    settings: VoiceSettings, pcm: bytes, *, client: GenderServiceClient | None = None
) -> GenderResult | None:
    """供测试或离线校验使用：直接分类一段 16k 单声道 s16le PCM。"""
    if not settings.gender_detection_enabled:
        return None
    classifier = client or GenderServiceClient(settings.gender_service_url)
    return await classifier.classify(pcm[: int(settings.gender_sample_seconds * BYTES_PER_SECOND)])
