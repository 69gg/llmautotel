"""火山 Seed-Realtime 与应用音频传输之间的适配器。"""

from __future__ import annotations

import asyncio
import base64
import json
import os
from datetime import UTC, datetime
from time import perf_counter
from typing import TYPE_CHECKING, Any

from pipecat.frames.frames import InterruptionFrame, TTSAudioRawFrame, TTSStartedFrame
from websockets.asyncio.client import ClientConnection, connect

from llmautotel.models import AppSettings, LatencyPart, TurnLatency
from llmautotel.remote_voice import RemoteVoiceSession
from llmautotel.voice import VoiceCallbacks, conversation_prompt

if TYPE_CHECKING:
    from pipecat.transports.base_transport import BaseTransport
    from pipecat.transports.smallwebrtc.connection import SmallWebRTCConnection

ENDPOINT = "wss://openspeech.bytedance.com/api/v3/realtime"
MODEL = "1.3.0.0"
ASR = "conversation.item.input_audio_transcription"

_SPOKEN_PROSODY = (
    "用平常打电话的说话声，语气亲切、放松，语速平稳。按意思轻停，"
    "只在关键信息上稍加重音，陈述句自然落下，问句随需要确认的重点自然起伏。"
    "保持发音清楚，字与字自然连起来。避免播音腔、逐字用力、拖长尾音和反复上扬。"
    "型号、金额和单位按常见口语读法读准，拿不准的名称先确认。"
)


def session_config(settings: AppSettings, input_rate: int, output_rate: int) -> dict[str, Any]:
    return {
        "model": MODEL,
        "instructions": (
            conversation_prompt(settings, auto_hangup=False)
            + f"\n\n{_SPOKEN_PROSODY}"
            + "\n仅在资料中有明确价格依据时，才可以确认车型符合客户预算。"
        ),
        "audio": {
            "input": {"format": {"type": "pcm", "rate": input_rate}},
            "output": {
                "format": {"type": "pcm_s16le", "rate": output_rate},
                "voice": settings.voice.seed_realtime_voice,
            },
        },
    }


class SeedRealtimeSession(RemoteVoiceSession):
    output_rate = 24000
    startup_error = "Seed-Realtime 启动失败，请检查火山语音密钥和服务器连接。"
    packet_bytes = RemoteVoiceSession.input_rate * 2 // 50

    def __init__(
        self,
        connection: SmallWebRTCConnection | None,
        settings: AppSettings,
        callbacks: VoiceCallbacks,
        *,
        transport: BaseTransport | None = None,
    ) -> None:
        super().__init__(connection, settings, callbacks, transport=transport)
        self.pending_pcm = bytearray()
        self.pending_replies: dict[str, str] = {}
        self.active_response: str | None = None
        self.audio_response: str | None = None
        self.reply_parts: list[str] = []
        self.audio_started = False
        self.opening = ""
        self.latency_sequence = 0
        self.opening_at: float | None = None
        self.response_at: float | None = None
        self.text_at: float | None = None
        self.synthesis_at: float | None = None
        self.asr_item: str | None = None
        self.asr_started_at: float | None = None
        self.asr_completed_at: float | None = None

    async def connect_provider(self) -> ClientConnection:
        key = os.environ.get("VOLCENGINE_SPEECH_API_KEY")
        if not key:
            raise ValueError("missing_api_key")
        async with asyncio.timeout(10):
            socket = await connect(
                ENDPOINT,
                additional_headers={"X-Api-Key": key},
                close_timeout=1,
                max_size=1024 * 1024,
                max_queue=16,
                compression=None,
                proxy=None,
            )
            try:
                await socket.send(
                    json.dumps(
                        {
                            "type": "session.create",
                            "session": session_config(
                                self.settings, self.input_rate, self.output_rate
                            ),
                        },
                        ensure_ascii=False,
                    )
                )
                if json.loads(await socket.recv())["type"] != "session.created":
                    raise ValueError("session_rejected")
            except BaseException:
                await socket.close()
                raise
        return socket

    async def initialize(self, source: Any) -> None:
        if self.initialized or self.reason is not None:
            return
        self.initialized = True
        self.opening = self.settings.active_conversation.opening.strip()
        await self.state("listening")
        if self.opening:
            self.opening_at = perf_counter()
            await self.send({"type": "speech_text_buffer.commit", "text": self.opening})

    async def send_audio(self, audio: bytes) -> None:
        if self.reason is not None:
            return
        try:
            self.pending_pcm.extend(audio)
            size = self.packet_bytes
            used = len(self.pending_pcm) // size * size
            for offset in range(0, used, size):
                packet = self.pending_pcm[offset : offset + size]
                await self.send(
                    {
                        "type": "input_audio_buffer.append",
                        "audio": base64.b64encode(packet).decode("ascii"),
                    }
                )
            del self.pending_pcm[:used]
        except Exception:
            await self.fail("Seed-Realtime 上行音频连接已断开。")

    async def message(self, role: str, value: str, *, interrupted: bool = False) -> None:
        if value.strip() or interrupted:
            await self.transcript(
                {
                    "role": role,
                    "text": value,
                    "interrupted": interrupted,
                    "timestamp": datetime.now(UTC).isoformat(),
                }
            )

    async def played(self, marker: str, generation: int) -> None:
        if generation != self.generation or self.reason is not None:
            return
        if (reply := self.pending_replies.pop(marker, None)) is not None:
            await self.message("assistant", reply)
            if not self.pending_replies and not self.audio_started:
                await self.state("listening")

    async def interrupt(self) -> None:
        interrupted = self.audio_started or bool(self.pending_replies) or bool(self.reply_parts)
        self.generation += 1
        self.active_response = None
        self.audio_response = None
        self.pending_replies.clear()
        self.reply_parts.clear()
        self.audio_started = False
        self.opening = ""
        self.opening_at = None
        self.response_at = None
        await self.input.push_frame(InterruptionFrame())
        if interrupted:
            await self.message("assistant", "", interrupted=True)
        await self.state("listening")

    async def record_first_pcm(self, received_at: float) -> None:
        opening = bool(self.opening)
        start = self.opening_at if opening else self.response_at
        if start is None:
            return
        self.opening_at = None
        self.response_at = None
        checkpoints: list[tuple[float, str]] = []
        for at, stage in (
            (self.text_at, "seed_first_text"),
            (self.synthesis_at, "seed_synthesis_started"),
        ):
            if at is not None and start <= at <= received_at:
                checkpoints.append((at, stage))
        parts: list[LatencyPart] = []
        elapsed_ms = 0.0
        checkpoints.sort()
        checkpoints.append((received_at, "seed_first_pcm"))
        for at, stage in checkpoints:
            offset_ms = round((at - start) * 1000, 1)
            parts.append(LatencyPart(stage=stage, duration_ms=round(offset_ms - elapsed_ms, 1)))
            elapsed_ms = offset_ms
        asr_ms = None
        if (
            not opening
            and self.asr_item == self.active_response
            and self.asr_started_at is not None
            and self.asr_completed_at is not None
        ):
            asr_ms = round((self.asr_completed_at - self.asr_started_at) * 1000, 1)
        self.latency_sequence += 1
        entry = TurnLatency(
            sequence=self.latency_sequence,
            kind="opening" if opening else "reply",
            timestamp=datetime.now(UTC).isoformat(),
            total_ms=elapsed_ms,
            target_ms=self.settings.voice.response_target_ms,
            parts=parts,
            basis="seed_realtime",
            streaming_asr_ms=asr_ms,
        )
        if self.callbacks.on_latency is not None:
            await self.callbacks.on_latency(entry)
        await self.emit({"type": "latency", "entry": entry.model_dump(mode="json")})

    async def handle_event(self, event: dict[str, Any]) -> None:
        received_at = perf_counter()
        kind = event["type"]
        question = event.get("question_id")
        if kind == "response.created":
            self.active_response = question
            self.response_at = received_at
            self.text_at = None
            self.synthesis_at = None
            self.audio_response = None
            self.reply_parts.clear()
            self.audio_started = False
        elif kind == "response.canceled":
            if question is None or question == self.active_response or self.opening:
                await self.interrupt()
        elif kind == f"{ASR}.started":
            self.asr_item = event.get("item_id")
            self.asr_started_at = received_at
            self.asr_completed_at = None
        elif kind == f"{ASR}.completed":
            if (
                self.asr_item
                and event.get("item_id") == self.asr_item
                and self.asr_completed_at is None
            ):
                self.asr_completed_at = received_at
            await self.message("user", event.get("transcript") or event.get("text") or "")
        elif kind == "response.output_audio.started":
            if self.opening and event.get("tts_type") == "chat_tts_text":
                # 固定开场的合成事件使用自己的 question_id。
                self.active_response = question
            if question and question == self.active_response:
                if event.get("tts_type") != "chat_tts_text":
                    self.opening = ""
                    self.opening_at = None
                self.audio_response = question
                if self.synthesis_at is None:
                    self.synthesis_at = received_at
        elif kind == "response.output_audio.delta":
            # 线上 PCM 分片可能省略 question_id，归属由相邻的音频开始和结束事件确定。
            if self.audio_response is None or question not in (None, self.audio_response):
                return
            audio = base64.b64decode(event.get("delta") or event["audio"], validate=True)
            if audio:
                first_pcm = not self.audio_started
                if first_pcm:
                    self.audio_started = True
                    await self.state("speaking")
                    await self.input.push_frame(TTSStartedFrame())
                await self.input.push_frame(TTSAudioRawFrame(audio, self.output_rate, 1))
                if first_pcm:
                    await self.record_first_pcm(received_at)
        elif kind.startswith("response.output_"):
            if not self.active_response or question != self.active_response:
                return
            if kind == "response.output_text.delta":
                if delta := event.get("delta"):
                    if self.text_at is None and delta.strip():
                        self.text_at = received_at
                    self.reply_parts.append(delta)
            elif kind == "response.output_text.done" and event.get("text"):
                self.reply_parts = [event["text"]]
                if self.text_at is None and event["text"].strip():
                    self.text_at = received_at
            elif kind == "response.output_audio.done":
                self.audio_response = None
                if self.audio_started:
                    marker = self.active_response
                    self.pending_replies[marker] = "".join(self.reply_parts) or self.opening
                    self.opening = ""
                    self.opening_at = None
                    self.audio_started = False
                    await self.drain(marker)

    async def receive(self) -> None:
        assert self.socket is not None
        try:
            async for packet in self.socket:
                event = json.loads(packet)
                if event["type"] in {"error", "session.closed"}:
                    break
                await self.handle_event(event)
        except asyncio.CancelledError:
            raise
        except Exception:
            await self.fail("Seed-Realtime 连接或响应协议异常。")
            return
        if self.reason is None:
            await self.fail("Seed-Realtime 已断开，请重新开始通话。")
