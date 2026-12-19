"""云厂商端到端语音 WebSocket，复用应用的音频传输和播放确认。"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import re
from datetime import UTC, datetime
from time import perf_counter, time
from typing import TYPE_CHECKING, Any
from urllib.parse import urlencode
from uuid import uuid4

from loguru import logger
from pipecat.audio.utils import create_stream_resampler
from pipecat.audio.vad.silero import SileroVADAnalyzer
from pipecat.audio.vad.vad_analyzer import VADParams, VADState
from pipecat.frames.frames import InterruptionFrame, TTSStartedFrame
from websockets.asyncio.client import ClientConnection, connect

from llmautotel.gender import gender_note
from llmautotel.models import AppSettings, CloudRealtimeProvider, LatencyPart, TurnLatency
from llmautotel.remote_voice import RemoteVoiceSession
from llmautotel.voice import VoiceCallbacks, conversation_prompt

if TYPE_CHECKING:
    from pipecat.transports.base_transport import BaseTransport
    from pipecat.transports.smallwebrtc.connection import SmallWebRTCConnection

PROVIDERS = {
    "qwen_realtime": ("阿里云 Qwen", "DASHSCOPE_API_KEY", "qwen3.8-omni-flash-realtime", "Tina"),
    "glm_realtime": ("智谱 GLM", "ZHIPUAI_API_KEY", "glm-realtime-flash", "tongtong"),
    "step_realtime": (
        "阶跃 StepAudio",
        "STEPFUN_API_KEY",
        "stepaudio-3-realtime-preview",
        "linjiajiejie",
    ),
    "baidu_realtime": ("百度端到端语音", "BAIDU_SPEECH_API_KEY", "audio-realtime-near", "8003"),
}
BAIDU_MODELS = {"audio-realtime-near", "audio-realtime-far"}
BAIDU_INSTRUCTIONS_LIMIT = 2500
OUTPUT_RATE = 24000
STEP_INPUT_RATE = 24000
# 不影响通话的可恢复错误：取消竞态（没有进行中的回复时 response.cancel 的回报）。
GLM_BENIGN_ERRORS = {"stop_task_error"}


def event_payload(provider: CloudRealtimeProvider, kind: str, **fields: Any) -> dict[str, Any]:
    event = {"type": kind, "event_id": uuid4().hex, **fields}
    if provider == "glm_realtime":
        event["client_timestamp"] = int(time() * 1000)
    return event


def connection_url(provider: CloudRealtimeProvider, model: str) -> str:
    query = "?" + urlencode({"model": model})
    if provider == "qwen_realtime":
        workspace = os.environ.get("QWEN_REALTIME_WORKSPACE_ID", "").strip()
        if not re.fullmatch(r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?", workspace):
            raise RealtimeConfigurationError("请在服务端设置有效的 QWEN_REALTIME_WORKSPACE_ID。")
        return f"wss://{workspace}.cn-beijing.maas.aliyuncs.com/api-ws/v1/realtime{query}"
    if provider == "glm_realtime":
        return "wss://open.bigmodel.cn/api/paas/v4/realtime"
    if provider == "step_realtime":
        return "wss://api.stepfun.com/v1/realtime" + query
    return "wss://aip.baidubce.com/ws/2.0/speech/v1/realtime" + query


class RealtimeConfigurationError(ValueError):
    """可以反馈给操作员的配置错误。"""


def session_options(
    settings: AppSettings,
    provider: CloudRealtimeProvider,
    model: str,
    voice: str,
    *,
    extra_instructions: str = "",
) -> dict[str, Any]:
    instructions = conversation_prompt(settings, auto_hangup=False)
    if extra_instructions:
        instructions = instructions + "\n" + extra_instructions
    opening = settings.active_conversation.opening.strip()
    silence_ms = round(settings.voice.vad_stop_seconds * 1000)
    vad: dict[str, Any] = {"type": "server_vad", "silence_duration_ms": silence_ms}
    session: dict[str, Any] = {
        "modalities": ["text", "audio"],
        "instructions": instructions,
        "voice": voice,
        "input_audio_format": "pcm16",
        "output_audio_format": "pcm16",
        "turn_detection": vad,
    }
    if provider == "qwen_realtime":
        if opening:
            session["instructions"] += (
                f"\n首次主动开场时，只说这句固定开场白：{opening}。用户已经发言时直接回答。"
            )
        vad["silence_duration_ms"] = max(200, silence_ms)
        return {
            "modalities": session["modalities"],
            "instructions": session["instructions"],
            "audio": {
                "input": {"format": {"type": "pcm", "sample_rate": RemoteVoiceSession.input_rate}},
                "output": {
                    "format": {"type": "pcm", "sample_rate": OUTPUT_RATE},
                    "voice": voice,
                },
            },
            "input_audio_transcription": {"model": "qwen3-asr-flash-realtime"},
            "turn_detection": vad,
            "enable_search": False,
        }
    if provider == "glm_realtime":
        if len(opening) > 1024:
            raise RealtimeConfigurationError("智谱 GLM 固定开场白最多支持 1024 个字符。")
        # GLM 服务端 VAD 不会输出停口事件（语音开始后永不结束），端点检测必须由
        # 本地 Silero VAD 完成：不传 turn_detection 即为官方默认的 client_vad 模式，
        # 停口时由业务端发送 commit 与 response.create。
        session.pop("turn_detection")
        session.update(
            model=model,
            output_audio_format="pcm",
            beta_fields={
                "chat_mode": "audio",
                "tts_source": "e2e",
                "auto_search": False,
                "greeting_config": {
                    "enable": True,
                    "content": opening or "您好，请问有什么可以帮您？",
                },
            },
        )
    elif provider == "baidu_realtime":
        if model not in BAIDU_MODELS:
            raise RealtimeConfigurationError("百度请选择支持业务提示词的端到端语音 Pro 型号。")
        if len(instructions) > BAIDU_INSTRUCTIONS_LIMIT:
            raise RealtimeConfigurationError(
                "百度端到端语音 Pro 的系统指令最多支持 2500 个字符，请缩短对话资料或话术。"
            )
        session.pop("modalities")  # 百度 UpdateSession 使用服务端默认的文本和音频模态。
        session["input_audio_transcription"] = {"model": "default"}
        session["turn_detection"] = {
            "type": "server_vad",
            "create_response": True,
            "interrupt_response": True,
        }
    return session


class CloudRealtimeSession(RemoteVoiceSession):
    output_rate = OUTPUT_RATE

    def __init__(
        self,
        connection: SmallWebRTCConnection | None,
        settings: AppSettings,
        callbacks: VoiceCallbacks,
        *,
        transport: BaseTransport | None = None,
    ) -> None:
        super().__init__(connection, settings, callbacks, transport=transport)
        provider = self.settings.voice.pipeline
        if provider in {"local", "gpu", "seed_realtime"}:
            raise ValueError("invalid_cloud_provider")
        self.provider = provider
        self.input_resampler = (
            create_stream_resampler(quality="QQ", clear_after_secs=None)
            if provider == "step_realtime"
            else None
        )
        self.opening_at: float | None = None
        self.user_speaking = False
        self.speech_stopped_at: float | None = None
        self.pending_replies: dict[str, str] = {}
        self.response_id: str | None = None
        self.item_ids: set[str] = set()
        self.reply_parts: list[str] = []
        self.reply_text = ""
        self.text_output = ""
        self.has_audio = False
        self.latency_sequence = 0
        self.responding_at: float | None = None
        self.is_opening = False
        self.cancel_event_id: str | None = None
        self.ready = asyncio.Event()
        # GLM 使用本地 Silero VAD 做端点检测；其余 provider 依赖服务端 VAD 事件。
        # SileroVADAnalyzer 构造不会初始化采样率，必须显式调用 set_sample_rate。
        self.vad = (
            SileroVADAnalyzer(
                params=VADParams(
                    confidence=settings.voice.vad_confidence,
                    start_secs=settings.voice.vad_start_seconds,
                    stop_secs=settings.voice.vad_stop_seconds,
                ),
            )
            if provider == "glm_realtime"
            else None
        )
        if self.vad is not None:
            self.vad.set_sample_rate(RemoteVoiceSession.input_rate)

    async def connect_provider(self) -> ClientConnection:
        provider = self.provider
        label, key_name, default_model, default_voice = PROVIDERS[provider]
        self.startup_error = f"{label} 实时语音连接失败，请检查密钥、模型权限和服务器连接。"
        config = self.settings.voice.realtime.get(provider)
        model = (config.model.strip() if config else "") or default_model
        voice = (config.voice.strip() if config else "") or default_voice
        try:
            options = session_options(self.settings, provider, model, voice)
            url = connection_url(provider, model)
            key = os.environ.get(key_name, "").strip()
            if not key:
                raise RealtimeConfigurationError(f"请在服务端设置 {key_name}。")
        except RealtimeConfigurationError as exc:
            self.startup_error = str(exc)
            raise

        async with asyncio.timeout(10):
            socket = await connect(
                url,
                additional_headers={"Authorization": f"Bearer {key}"},
                close_timeout=1,
                max_size=1024 * 1024,
                max_queue=16,
                compression=None,
                proxy=None,
            )
            try:
                if provider == "glm_realtime":
                    # GLM 连接后立即发送 heartbeat，协议中没有 session.created：直接发送会话配置。
                    self.opening_at = perf_counter()
                else:
                    if json.loads(await socket.recv())["type"] != "session.created":
                        raise ValueError("session_not_created")
                await socket.send(
                    json.dumps(event_payload(provider, "session.update", session=options))
                )
                while True:
                    event = json.loads(await socket.recv())
                    if event["type"] == "session.updated":
                        break
                    if event["type"] in {"error", "session.closed"}:
                        raise ValueError("session_rejected")
                    # heartbeat 等保活事件忽略，继续等待会话确认。
            except BaseException:
                await socket.close()
                raise
        return socket

    async def apply_customer_gender(self, gender: str) -> None:
        if self.socket is None or not self.initialized:
            return
        note = gender_note(gender)
        if not note:
            return
        config = self.settings.voice.realtime.get(self.provider)
        _label, _key, default_model, default_voice = PROVIDERS[self.provider]
        model = (config.model.strip() if config else "") or default_model
        voice = (config.voice.strip() if config else "") or default_voice
        try:
            options = session_options(
                self.settings, self.provider, model, voice, extra_instructions=note
            )
            await self.send(event_payload(self.provider, "session.update", session=options))
        except Exception:
            pass

    async def initialize(self, source: Any) -> None:
        if self.initialized or self.reason is not None:
            return
        await self.state("listening")
        if self.provider in {"qwen_realtime", "step_realtime"}:
            opening = self.settings.active_conversation.opening.strip()
            prompt = (
                f"请只说这句固定开场白：{opening}"
                if opening
                else "对话刚接通，请按系统指令简短开场。"
            )
            await self.send(
                event_payload(
                    self.provider,
                    "conversation.item.create",
                    item={
                        "type": "message",
                        "role": "user",
                        "content": [{"type": "input_text", "text": prompt}],
                    },
                )
            )
            self.opening_at = perf_counter()
            await self.send(event_payload(self.provider, "response.create"))
        self.initialized = True
        self.ready.set()

    async def send_audio(self, audio: bytes) -> None:
        try:
            if self.vad is not None:
                await self._send_local_vad_audio(audio)
                return
            if self.input_resampler is not None:
                audio = await self.input_resampler.resample(audio, self.input_rate, STEP_INPUT_RATE)
            if not audio:
                return
            await self.send(
                event_payload(
                    self.provider,
                    "input_audio_buffer.append",
                    audio=base64.b64encode(audio).decode("ascii"),
                )
            )
        except Exception:
            await self.fail("实时语音上行连接已断开。")

    async def _send_local_vad_audio(self, audio: bytes) -> None:
        """GLM client_vad：持续推流，本地 VAD 判定停口后提交并请求回答。"""
        assert self.vad is not None
        if not audio:
            return
        await self.send(
            event_payload(
                self.provider,
                "input_audio_buffer.append",
                audio=base64.b64encode(audio).decode("ascii"),
            )
        )
        state = await self.vad.analyze_audio(audio)
        if state == VADState.SPEAKING and not self.user_speaking:
            self.user_speaking = True
            cancel_response = self.response_id is not None
            await self.interrupt()
            if cancel_response:
                cancel = event_payload(self.provider, "response.cancel")
                self.cancel_event_id = cancel["event_id"]
                await self.send(cancel)
        elif state == VADState.QUIET and self.user_speaking:
            self.user_speaking = False
            self.speech_stopped_at = perf_counter()
            await self.send(event_payload(self.provider, "input_audio_buffer.commit"))
            await self.send(event_payload(self.provider, "response.create"))

    async def message(self, role: str, text: str, *, interrupted: bool = False) -> None:
        if text.strip() or interrupted:
            await self.transcript(
                {
                    "role": role,
                    "text": text,
                    "interrupted": interrupted,
                    "timestamp": datetime.now(UTC).isoformat(),
                }
            )

    async def played(self, marker: str, generation: int) -> None:
        if generation == self.generation and self.reason is None:
            if (text := self.pending_replies.pop(marker, None)) is not None:
                await self.message("assistant", text)
                if not self.pending_replies and not self.has_audio:
                    await self.state("listening")

    async def interrupt(self) -> None:
        audible = self.has_audio or bool(self.pending_replies)
        self.generation += 1
        self.response_id = None
        self.has_audio = False
        self.pending_replies.clear()
        self.opening_at = None
        self.speech_stopped_at = None
        await self.input.push_frame(InterruptionFrame())
        if audible:
            await self.message("assistant", "", interrupted=True)
        await self.state("listening")

    async def record_first_audio(self, received_at: float) -> None:
        if self.responding_at is None:
            return
        duration = round((received_at - self.responding_at) * 1000, 1)
        self.latency_sequence += 1
        entry = TurnLatency(
            sequence=self.latency_sequence,
            kind="opening" if self.is_opening else "reply",
            timestamp=datetime.now(UTC).isoformat(),
            total_ms=duration,
            target_ms=self.settings.voice.response_target_ms,
            parts=[LatencyPart(stage="realtime_first_pcm", duration_ms=duration)],
            basis="cloud_realtime",
        )
        if self.callbacks.on_latency is not None:
            await self.callbacks.on_latency(entry)
        await self.emit({"type": "latency", "entry": entry.model_dump(mode="json")})

    async def handle_event(self, event: dict[str, Any]) -> None:
        received_at = perf_counter()
        kind = event["type"]
        if kind == "input_audio_buffer.speech_started":
            self.user_speaking = True
            cancel_response = (
                self.provider in {"qwen_realtime", "step_realtime"} and self.response_id is not None
            )
            if self.response_id is not None or self.pending_replies or self.opening_at is not None:
                await self.interrupt()
            if cancel_response:
                cancel = event_payload(self.provider, "response.cancel")
                self.cancel_event_id = cancel["event_id"]
                await self.send(cancel)
            return
        if kind == "input_audio_buffer.speech_stopped":
            self.user_speaking = False
            self.speech_stopped_at = received_at
            return
        if kind == "conversation.item.input_audio_transcription.completed":
            await self.message("user", event.get("transcript") or "")
            return
        if not kind.startswith("response."):
            return
        response = event.get("response") or {}
        response_id = event.get("response_id") or response.get("id")
        if kind == "response.created":
            if response_id and not self.user_speaking:
                self.response_id = response_id
                self.item_ids.clear()
                self.reply_parts.clear()
                self.reply_text = ""
                self.text_output = ""
                self.has_audio = False
                self.is_opening = self.opening_at is not None
                self.responding_at = self.opening_at or self.speech_stopped_at or received_at
                self.opening_at = self.speech_stopped_at = None
            return
        item_id = event.get("item_id") or (event.get("item") or {}).get("id")
        if self.response_id is None:
            return
        if response_id is None:
            if item_id not in self.item_ids:
                return
        elif response_id != self.response_id:
            return
        if item_id:
            self.item_ids.add(item_id)

        if kind == "response.audio.delta":
            pcm = base64.b64decode(event["delta"], validate=True)
            if len(pcm) % 2:
                raise ValueError("invalid_pcm")
            if pcm:
                first_audio = not self.has_audio
                if first_audio:
                    self.has_audio = True
                    await self.state("speaking")
                    await self.input.push_frame(TTSStartedFrame())
                await self.push_tts_audio(pcm, self.output_rate)
                if first_audio:
                    await self.record_first_audio(received_at)
        elif kind == "response.audio_transcript.delta":
            self.reply_parts.append(event["delta"])
        elif kind == "response.audio_transcript.done":
            self.reply_text = event.get("transcript") or ""
        elif kind == "response.text.done":
            self.text_output = event.get("text") or ""
        elif kind in {"response.cancelled", "response.canceled"}:
            await self.interrupt()
        elif kind == "response.done":
            await self.emit_usage(response.get("usage") or event.get("usage"))
            status = response.get("status")
            if status == "failed":
                await self.fail("实时语音模型生成失败，请检查服务状态。")
            elif status in {"cancelled", "canceled"}:
                await self.interrupt()
            else:
                marker, self.response_id = self.response_id, None
                if self.has_audio:
                    self.has_audio = False
                    content = [
                        part
                        for item in response.get("output") or []
                        for part in item.get("content") or []
                    ]
                    self.pending_replies[marker] = (
                        self.reply_text
                        or "".join(self.reply_parts)
                        or "".join(part.get("transcript") or "" for part in content)
                        or self.text_output
                        or "".join(part.get("text") or "" for part in content)
                    )
                    await self.drain(marker)

    async def stop(self, reason: str = "user_hangup") -> None:
        if self.vad is not None:
            await self.vad.cleanup()
            self.vad = None
        await super().stop(reason)

    async def receive(self) -> None:
        assert self.socket is not None
        await self.ready.wait()
        try:
            async for packet in self.socket:
                event = json.loads(packet)
                if event["type"] == "error":
                    error = event.get("error") or {}
                    event_id = error.get("event_id") or event.get("event_id")
                    if self.cancel_event_id and event_id == self.cancel_event_id:
                        self.cancel_event_id = None
                        continue
                    code = str(error.get("code") or "")
                    if self.provider == "glm_realtime" and code in GLM_BENIGN_ERRORS:
                        self.cancel_event_id = None
                        logger.warning(
                            "智谱 GLM 可恢复错误，通话继续：%s",
                            json.dumps(event, ensure_ascii=False),
                        )
                        continue
                    logger.warning(
                        "实时语音服务返回错误：%s", json.dumps(event, ensure_ascii=False)
                    )
                    raise ValueError("provider_error")
                if event["type"] == "session.closed":
                    break
                await self.handle_event(event)
                if self.reason is not None:
                    return
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("实时语音接收循环异常")
            await self.fail("实时语音连接或响应协议异常。")
            return
        if self.reason is None:
            await self.fail("实时语音已断开，请重新开始通话。")
