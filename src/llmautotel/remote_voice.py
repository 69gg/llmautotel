"""业务服务器编译通话指令、处理媒体，常驻 GPU 执行语音模型管线。"""

from __future__ import annotations

import asyncio
import json
import struct
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit, urlunsplit

from pipecat.frames.frames import (
    EndFrame,
    Frame,
    InputAudioRawFrame,
    InterruptionFrame,
    TTSAudioRawFrame,
    TTSStartedFrame,
    TTSStoppedFrame,
    TTSTextFrame,
)
from pipecat.pipeline.pipeline import Pipeline
from pipecat.pipeline.worker import PipelineParams, PipelineWorker
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor
from pipecat.processors.frameworks.rtvi import RTVIObserverParams
from pipecat.transports.base_transport import BaseTransport, TransportParams
from pipecat.workers.runner import WorkerRunner
from websockets.asyncio.client import ClientConnection, connect

from llmautotel.ambient import AmbientNoiseProcessor, attach_continuous_ambience
from llmautotel.gender import GenderResult, GenderTap, gender_note
from llmautotel.models import AppSettings, TokenUsage, TurnLatency, parse_usage_payload
from llmautotel.playback import SpeechPlaybackSpeed
from llmautotel.voice import VoiceCallbacks, realtime_prompt

if TYPE_CHECKING:
    from pipecat.transports.smallwebrtc.connection import SmallWebRTCConnection


def remote_url(settings: AppSettings) -> str:
    parsed = urlsplit(settings.llm.base_url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ValueError("GPU 管线需要有效的文本模型 API 根地址")
    return urlunsplit(
        (
            "wss" if parsed.scheme == "https" else "ws",
            parsed.netloc,
            parsed.path.rstrip("/") + "/realtime",
            "",
            "",
        )
    )


def remote_snapshot(settings: AppSettings) -> dict[str, Any]:
    """仅传 GPU 管线需要的参数。已发布的业务资料通过同帧 instructions 传递。"""
    result = settings.model_dump(
        mode="json",
        include={
            "conversation": True,
            settings.conversation.mode: {"opening"},
            # 性别结果生效时，进度提取需要与业务服务器相同的车型名称。
            "knowledge": {
                "models": {"__all__": {"name"}},
                "store": {"store_name", "dealer_name", "phone"},
            },
            "asr": {"model", "timeout_seconds"},
            "llm": {"model", "timeout_seconds"},
            "tts": {"model", "timeout_seconds", "voice", "sample_rate", "instructions"},
            "voice": {
                "vad_start_seconds",
                "vad_stop_seconds",
                "vad_confidence",
                "response_chunking",
                "first_clause_min_chars",
                "response_target_ms",
            },
        },
    )
    result["voice"].update(
        pipeline="local", ambient_noise_enabled=False, gender_detection_enabled=False
    )
    return result


class _RelayInput(FrameProcessor):
    def __init__(self, owner: RemoteVoiceSession) -> None:
        super().__init__()
        self.owner = owner

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)
        if isinstance(frame, InputAudioRawFrame):
            if self.owner.initialized:
                if frame.sample_rate != self.owner.input_rate or frame.num_channels != 1:
                    await self.owner.fail("实时管线输入音频格式无效。")
                else:
                    self.owner.record_audio_usage(input_bytes=len(frame.audio))
                    await self.owner.send_audio(frame.audio)
            return
        await self.push_frame(frame, direction)


class _RelayOutput(FrameProcessor):
    def __init__(self, owner: RemoteVoiceSession) -> None:
        super().__init__()
        self.owner = owner

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)
        if isinstance(frame, TTSTextFrame) and "gpu_drain" in frame.metadata:
            generation = frame.metadata["gpu_generation"]
            if generation == self.owner.generation:
                await self.owner.played(frame.metadata["gpu_drain"], generation)
        await self.push_frame(frame, direction)


class RemoteVoiceSession:
    """一通会话一条鉴权 WebSocket，音频沿用原传输的排队和打断。"""

    input_rate = 16000

    def __init__(
        self,
        connection: SmallWebRTCConnection | None,
        settings: AppSettings,
        callbacks: VoiceCallbacks,
        *,
        transport: BaseTransport | None = None,
    ) -> None:
        self.connection, self.settings, self.callbacks = connection, settings, callbacks
        self.transport = transport
        self.worker: PipelineWorker | None = None
        self.socket: ClientConnection | None = None
        self.reader: asyncio.Task[None] | None = None
        self.sender = asyncio.Lock()
        self.initialized = False
        self.generation = 0
        self.reason: str | None = None
        self.input = _RelayInput(self)
        self._gender_tap = GenderTap(self.settings.voice, self._handle_gender)
        self._pending_gender = ""
        self._pending_in_audio_bytes = 0
        self._pending_out_audio_bytes = 0

    async def send(self, message: bytes | dict[str, Any]) -> None:
        if self.socket is not None:
            async with self.sender:
                await self.socket.send(
                    message if isinstance(message, bytes) else json.dumps(message)
                )

    @property
    def output_rate(self) -> int:
        return self.settings.tts.sample_rate

    async def send_audio(self, audio: bytes) -> None:
        await self.send(audio)

    async def played(self, marker: str, generation: int) -> None:
        await self.send({"type": "played", "id": marker, "generation": generation})

    async def emit(self, event: dict[str, Any]) -> None:
        if self.worker is not None:
            await self.worker.rtvi.send_server_message(event)

    async def emit_usage(self, payload: Mapping[str, Any] | None) -> None:
        usage = parse_usage_payload(payload)
        if usage is not None and self.callbacks.on_usage is not None:
            await self.callbacks.on_usage(usage)

    def record_audio_usage(self, *, input_bytes: int = 0, output_bytes: int = 0) -> None:
        if input_bytes > 0:
            self._pending_in_audio_bytes += input_bytes
        if output_bytes > 0:
            self._pending_out_audio_bytes += output_bytes

    async def flush_audio_usage(self) -> None:
        if self.callbacks.on_usage is None:
            self._pending_in_audio_bytes = 0
            self._pending_out_audio_bytes = 0
            return
        in_bps = max(1, self.input_rate * 2)
        out_bps = max(1, self.output_rate * 2)
        in_secs = round(self._pending_in_audio_bytes / in_bps, 1)
        out_secs = round(self._pending_out_audio_bytes / out_bps, 1)
        if in_secs <= 0 and out_secs <= 0:
            return
        self._pending_in_audio_bytes = max(
            0, self._pending_in_audio_bytes - int(round(in_secs * in_bps))
        )
        self._pending_out_audio_bytes = max(
            0, self._pending_out_audio_bytes - int(round(out_secs * out_bps))
        )
        await self.callbacks.on_usage(
            TokenUsage(audio_input_seconds=in_secs, audio_output_seconds=out_secs)
        )

    async def push_tts_audio(self, audio: bytes, sample_rate: int) -> None:
        self.record_audio_usage(output_bytes=len(audio))
        await self.input.push_frame(TTSAudioRawFrame(audio, sample_rate, 1))

    async def state(self, state: str) -> None:
        await self.callbacks.on_state(state)
        await self.emit({"type": "state", "state": state})

    async def transcript(self, entry: dict[str, Any]) -> None:
        await self.callbacks.on_message(
            entry["role"], entry["text"], entry["interrupted"], entry["timestamp"]
        )
        await self.emit({"type": "transcript", "entry": entry})

    async def drain(self, marker: str) -> None:
        await self.flush_audio_usage()
        await self.input.push_frame(TTSStoppedFrame())
        frame = TTSTextFrame("", aggregated_by="sentence")
        frame.metadata.update(gpu_drain=marker, gpu_generation=self.generation)
        await self.input.push_frame(frame)

    async def initialize(self, source: Any) -> None:
        if self.initialized or self.reason is not None:
            return
        await self.send(
            {
                "type": "start",
                "settings": remote_snapshot(self.settings),
                "instructions": realtime_prompt(self.settings),
            }
        )
        self.initialized = True
        if self._pending_gender:
            await self.apply_customer_gender(self._pending_gender)

    async def _handle_gender(self, result: GenderResult) -> None:
        if self.callbacks.on_gender is not None:
            await self.callbacks.on_gender(result.gender, result.confidence)
        await self.apply_customer_gender(result.gender)

    async def apply_customer_gender(self, gender: str) -> None:
        """GPU 仅接收已通过业务端置信度检查的分类值。"""
        if self.reason is not None or not gender_note(gender):
            return
        if not self.initialized:
            self._pending_gender = gender
            return
        self._pending_gender = ""
        await self.send({"type": "customer_gender", "gender": gender})

    async def finish(self, reason: str) -> None:
        if self.reason is not None:
            return
        self.reason = reason
        if reason == "ai_hangup":
            await self.callbacks.on_state("ending")
        await self.emit({"type": "call-ended", "reason": reason})
        if self.worker is not None:
            await self.worker.queue_frame(EndFrame(reason=reason))

    async def fail(self, message: str) -> None:
        if self.reason is not None:
            return
        await self.callbacks.on_error(message)
        if self.worker is not None:
            await self.worker.rtvi.send_server_message({"type": "error", "message": message})
        await self.stop("model_error")

    async def receive(self) -> None:
        assert self.socket is not None
        try:
            async for packet in self.socket:
                if isinstance(packet, bytes):
                    if len(packet) < 6 or len(packet) % 2:
                        raise ValueError("invalid_audio")
                    generation = struct.unpack("!I", packet[:4])[0]
                    if generation == self.generation:
                        await self.push_tts_audio(packet[4:], self.settings.tts.sample_rate)
                    continue
                event = json.loads(packet)
                kind = event["type"]
                if kind == "flush":
                    self.generation = event["generation"]
                    await self.input.push_frame(InterruptionFrame())
                elif kind == "drain":
                    if event["generation"] == self.generation:
                        await self.drain(event["id"])
                elif kind == "audio-start":
                    if event["generation"] == self.generation:
                        await self.input.push_frame(TTSStartedFrame())
                elif kind == "state":
                    await self.state(event["state"])
                elif kind == "transcript":
                    await self.transcript(event["entry"])
                elif kind == "latency":
                    entry = TurnLatency.model_validate(event["entry"])
                    if self.callbacks.on_latency is not None:
                        await self.callbacks.on_latency(entry)
                    if self.worker is not None:
                        await self.worker.rtvi.send_server_message(event)
                elif kind == "usage":
                    await self.emit_usage(event.get("usage"))
                elif kind == "ended":
                    await self.finish(event["reason"])
                    return
                elif kind == "error":
                    await self.fail(event["message"])
                    return
            if self.reason is None:
                await self.fail("GPU 长连接已断开，请重新开始通话。")
        except asyncio.CancelledError:
            raise
        except Exception:
            await self.fail("GPU 语音管线连接或协议失败，请检查服务。")

    async def connect_provider(self) -> ClientConnection:
        key = self.settings.llm.api_key
        return await connect(
            remote_url(self.settings),
            additional_headers={
                "Authorization": "Bearer " + (key.get_secret_value() if key else "")
            },
            open_timeout=self.settings.llm.timeout_seconds,
            max_size=1024 * 1024,
            max_queue=16,
            compression=None,
            proxy=None,
        )

    startup_error = "GPU 语音管线启动失败，请检查地址、令牌和服务状态。"

    async def run(self) -> str:
        try:
            self.socket = await self.connect_provider()
            if self.reason is not None:
                return self.reason
            custom_transport = self.transport is not None
            ambient_on = (
                self.settings.voice.ambient_noise_enabled
                and self.settings.voice.ambient_noise_level > 0
            )
            if self.transport is None:
                if self.connection is None:
                    raise ValueError("missing_transport")
                from pipecat.transports.smallwebrtc.transport import SmallWebRTCTransport

                self.transport = SmallWebRTCTransport(
                    self.connection,
                    params=TransportParams(audio_in_enabled=True, audio_out_enabled=True),
                )
                attach_continuous_ambience(
                    self.transport,
                    enabled=self.settings.voice.ambient_noise_enabled,
                    level=self.settings.voice.ambient_noise_level,
                )
            phone_ambient = (
                [
                    AmbientNoiseProcessor(
                        enabled=self.settings.voice.ambient_noise_enabled,
                        level=self.settings.voice.ambient_noise_level,
                    )
                ]
                if custom_transport and ambient_on
                else []
            )
            pipeline = Pipeline(
                [
                    self.transport.input(),
                    self._gender_tap,
                    self.input,
                    SpeechPlaybackSpeed(self.settings.voice.playback_speed),
                    *phone_ambient,
                    self.transport.output(),
                    _RelayOutput(self),
                ]
            )
            self.worker = PipelineWorker(
                pipeline,
                params=PipelineParams(
                    audio_in_sample_rate=self.input_rate, audio_out_sample_rate=self.output_rate
                ),
                rtvi_observer_params=RTVIObserverParams(
                    user_llm_enabled=False, system_logs_enabled=False, metrics_enabled=False
                ),
                idle_timeout_secs=None,
            )
            if self.connection is not None:
                self.worker.rtvi.add_event_handler("on_client_ready", self.initialize)
            else:
                self.transport.add_event_handler("on_client_connected", self.initialize)

            @self.transport.event_handler("on_client_disconnected")
            async def disconnected(source: Any, detail: Any = None) -> None:
                await self.stop("disconnected")

            @self.transport.event_handler("on_error")
            async def transport_error(source: Any, message: str) -> None:
                await self.fail(message)

            self.reader = asyncio.create_task(self.receive())
            runner = WorkerRunner(handle_sigint=False, handle_sigterm=False)
            await runner.add_workers(self.worker)
            await runner.run()
        except asyncio.CancelledError:
            raise
        except Exception:
            await self.fail(self.startup_error)
        finally:
            try:
                await self.flush_audio_usage()
            except Exception:
                pass
            if self.socket is not None:
                await self.socket.close()
            if self.reader is not None:
                self.reader.cancel()
                await asyncio.gather(self.reader, return_exceptions=True)
            if self.transport is not None:
                await self.transport.cleanup()
        return self.reason or "disconnected"

    async def stop(self, reason: str = "user_hangup") -> None:
        if self.reason is None:
            self.reason = reason
        await self._gender_tap.stop()
        if self.socket is not None:
            await self.socket.close()
        if self.worker is not None:
            await self.worker.cancel(reason=self.reason)
