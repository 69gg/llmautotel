"""将已有业务管线部署到模型进程；所有模型调用在内存中完成。"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import io
import json
import re
import struct
import uuid
import wave
from collections.abc import AsyncGenerator, AsyncIterator
from pathlib import Path
from typing import Any, cast

from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from openai import AsyncStream
from openai.types.audio import Transcription
from openai.types.chat import ChatCompletionChunk
from pipecat.processors.aggregators.llm_context import LLMContext
from pipecat.utils.types import assert_given

from llmautotel.dialogue import ELEMENT_LABELS, DialogueManager
from llmautotel.models import AppSettings
from llmautotel.providers import (
    CompatibleLLMService,
    CompatibleSTTService,
    CompatibleTTSService,
    ProviderServices,
)
from llmautotel.sales_turn import sales_closing
from llmautotel.telephony.base import MediaCallbacks
from llmautotel.telephony.transport import PhoneTransport
from llmautotel.voice import VoiceCallbacks, VoiceSession, realtime_prompt

try:
    from .browser_site import BrowserLink, attach_browser
    from .hybrid_api import bridge, synthesize
except ImportError:
    from browser_site import BrowserLink, attach_browser
    from hybrid_api import bridge, synthesize


SALES_TERMS = json.loads(Path(__file__).with_name("sales_terms.json").read_text())


def listening_hint(lines: list[str], *, confirm: bool = False) -> str:
    """保留原始转写，只在同一话题内提示同音候选和待确认的数字。"""
    if not lines:
        return ""
    context = "".join(lines[-2:])
    latest = lines[-1]
    candidates = {
        heard: term
        for group in SALES_TERMS
        if not confirm or group.get("confirm")
        if any(word in context for word in group["context"])
        for heard, term in group["terms"].items()
        if heard in latest
    }
    if candidates:
        if confirm:
            return "我怕听错了，您说的是" + "".join(candidates.values()) + "吗？"
        hints = "、".join(f"{k}可能指{v}" for k, v in candidates.items())
        return f"识别待核对：{hints}。先简短确认，未确认前不据此报价或判断库存。"
    if ("续航" in context and re.search(r"(?<!\d)\d{4,}(?!\d)", latest)) or re.fullmatch(
        r"\d{2,}年[吧啊左右。！ ]*", latest
    ):
        if confirm:
            return "刚才那个数字我没听准，您说的是一个范围吗？"
        return "数字可能连读。先确认是一个数还是范围和单位，不自行拆分、换算或承诺。"
    return ""


def sales_messages(messages: list[dict[str, Any]], settings: AppSettings) -> list[dict[str, Any]]:
    """只改本轮推理副本。聚合系统说明，避免给对话模板插入中途的系统角色。"""
    dialogue = DialogueManager(settings)
    system: list[str] = []
    turns: list[dict[str, Any]] = []
    lines: list[str] = []
    for message in messages:
        role, text = message.get("role"), message.get("content")
        if role == "system" and isinstance(text, str):
            system.append(text)
            continue
        turns.append(message)
        if role in {"assistant", "user"} and isinstance(text, str):
            dialogue.observe(role, text)
            if role == "user":
                lines.append(text)
    confirmed = [
        f"{label}={value}"
        for key, label in ELEMENT_LABELS.items()
        if (value := dialogue.profile.confirmed_value(key))
    ]
    if confirmed:
        system.append(
            "之前提到过的内容（有更正以最新一句为准，不重复盘问）：" + "、".join(confirmed)
        )
    if dialogue.wechat_asked or dialogue.wechat_declined:
        system.append("已提过微信，不再主动邀约加微信。")
    if hint := listening_hint(lines):
        system.append(hint)
    system.append("先回答最新问题，不复读上一轮。只输出本次要说的短句。")
    return [{"role": "system", "content": "\n".join(system)}, *turns]


class LocalStream:
    def __init__(self, iterator: AsyncIterator[ChatCompletionChunk]) -> None:
        self.iterator = iterator

    def __aiter__(self) -> AsyncIterator[ChatCompletionChunk]:
        return self.iterator

    async def close(self) -> None:
        await self.iterator.aclose()  # type: ignore[attr-defined]


def local_services(
    settings: AppSettings, backend: Any, instructions: str | None = None
) -> ProviderServices:
    """保留现有上下文投影、工具处理及句级播放提交，只替换模型IO。"""

    class LocalSTT(CompatibleSTTService):
        async def _transcribe(self, audio: bytes) -> Transcription:
            with wave.open(io.BytesIO(audio), "rb") as source:
                if source.getframerate() != 16000 or source.getnchannels() != 1:
                    raise ValueError("invalid_asr_format")
                pcm = source.readframes(source.getnframes())
            text = ""
            async for item in bridge(lambda stop: backend.transcribe(pcm, stop)):
                text = item
            return Transcription(text=text)

    class LocalLLM(CompatibleLLMService):
        async def get_chat_completions(
            self, context: LLMContext
        ) -> AsyncStream[ChatCompletionChunk]:
            adapter = self.get_llm_adapter()
            params = self.build_chat_completion_params(
                adapter.get_llm_invocation_params(
                    context,
                    system_instruction=assert_given(self._settings.system_instruction),
                    convert_developer_to_user=not self.supports_developer_role,
                )
            )
            body = {"messages": params["messages"]}
            if isinstance(params.get("tools"), list):
                body["tools"] = params["tools"]
            if isinstance(params.get("tool_choice"), (dict, str)):
                body["tool_choice"] = params["tool_choice"]

            self.closing = ""
            fixed = ""
            if settings.conversation.mode == "sales":
                lines = [
                    m["content"]
                    for m in body["messages"]
                    if m.get("role") == "user" and isinstance(m.get("content"), str)
                ]
                self.closing = sales_closing(lines, settings.knowledge.store)
                fixed = self.closing or listening_hint(lines, confirm=True)
                if not fixed:
                    body["messages"] = sales_messages(body["messages"], settings)

            async def responses() -> AsyncIterator[dict[str, Any]]:
                if fixed:
                    yield {"content": fixed}
                    yield {"_finish": "stop"}
                else:
                    async for delta in bridge(lambda stop: backend.chat(body, stop, instructions)):
                        yield delta

            async def chunks() -> AsyncIterator[ChatCompletionChunk]:
                async for delta in responses():
                    finish = delta.get("_finish")
                    yield ChatCompletionChunk(
                        id="chatcmpl-local",
                        created=0,
                        model=settings.llm.model,
                        object="chat.completion.chunk",
                        choices=[
                            {"index": 0, "delta": {} if finish else delta, "finish_reason": finish}
                        ],
                    )

            return cast(AsyncStream[ChatCompletionChunk], LocalStream(chunks()))

    class LocalTTS(CompatibleTTSService):
        _warmup: asyncio.Task[None] | None = None

        async def _audio_chunks(self, text: str) -> AsyncGenerator[bytes, None]:
            async for pcm in bridge(
                lambda stop: synthesize(backend, settings.tts.model, text, stop)
            ):
                yield pcm
            if (
                instructions
                and self._warmup is None
                and text.strip() == settings.active_conversation.opening.strip()
                and (warm := getattr(backend, "warm_system", None))
            ):
                self._warmup = asyncio.create_task(asyncio.to_thread(warm, instructions))

    return ProviderServices(LocalSTT(settings.asr), LocalLLM(settings.llm), LocalTTS(settings.tts))


class GPUDriver:
    """输出按代次标记；句子只有在服务器实际输出确认后才提交上下文。"""

    input_sample_rate = 16000

    def __init__(self, callbacks: MediaCallbacks, websocket: WebSocket, sample_rate: int) -> None:
        self.callbacks, self.websocket, self.sample_rate = callbacks, websocket, sample_rate
        self.generation = 0
        self.pending: dict[str, tuple[int, asyncio.Future[None]]] = {}
        self.lock = asyncio.Lock()
        self.started = False
        self.closed = False
        self.link: BrowserLink | None = None
        self._sent_audio = 0
        self._played_audio = 0

    async def send(self, event: dict[str, Any] | bytes) -> None:
        async with self.lock:
            if isinstance(event, bytes):
                await self.websocket.send_bytes(event)
            else:
                await self.websocket.send_json(event)
                if self.link and event["type"] in {"transcript", "latency", "state", "error"}:
                    await self.link.control.send_json(event)

    async def start(self, number: str, call_id: str) -> None:
        await self.callbacks.on_ready()

    async def send_audio(self, audio: bytes) -> None:
        generation = self.generation
        if self.closed or not audio:
            return
        async with self.lock:
            if self.closed or generation != self.generation:
                return
            if not self.started:
                await self.websocket.send_json({"type": "audio-start", "generation": generation})
                if self.closed or generation != self.generation:
                    return
                self.started = True
            # 在 await 之前锁定代次，flush 不能把旧 PCM 重新归入新回复。
            await self.websocket.send_bytes(struct.pack("!I", generation) + audio)
            if generation == self.generation:
                self._sent_audio += 1

    async def wait_played(self) -> None:
        generation, sequence = self.generation, self._sent_audio
        if self.closed or sequence <= self._played_audio:
            return
        identity = uuid.uuid4().hex
        future = asyncio.get_running_loop().create_future()
        self.pending[identity] = generation, future
        try:
            await self.send({"type": "drain", "generation": generation, "id": identity})
            await asyncio.wait_for(future, 30)
            if generation == self.generation:
                self._played_audio = max(self._played_audio, sequence)
        finally:
            self.pending.pop(identity, None)
            if generation == self.generation and sequence == self._sent_audio:
                self.started = False

    def played(self, event: dict[str, Any]) -> None:
        pending = self.pending.get(event.get("id"))
        if pending is not None:
            generation, future = pending
            if generation == event.get("generation") == self.generation and not future.done():
                future.set_result(None)

    async def flush(self) -> None:
        self.generation += 1
        self.started = False
        self._sent_audio = self._played_audio = 0
        for _, future in list(self.pending.values()):
            if not future.done():
                future.cancel()
        if not self.closed:
            await self.send({"type": "flush", "generation": self.generation})

    async def hangup(self) -> None:
        pass

    async def close(self) -> None:
        self.closed = True
        for _, future in list(self.pending.values()):
            if not future.done():
                future.cancel()


def attach_realtime(app: FastAPI, config: dict[str, Any], backend: Any) -> None:
    active = asyncio.Lock()

    def authorized(websocket: WebSocket) -> bool:
        supplied = websocket.headers.get("authorization", "").removeprefix("Bearer ")
        return bool(config.get("token_sha256")) and hmac.compare_digest(
            hashlib.sha256(supplied.encode()).hexdigest(), config["token_sha256"]
        )

    @app.websocket("/v1/realtime")
    async def realtime(websocket: WebSocket) -> None:
        if not authorized(websocket) or config.get("browser_primary_url"):
            await websocket.close(code=1008)
            return
        await websocket.accept()
        await serve(websocket)

    async def serve(
        websocket: WebSocket, link: BrowserLink | None = None, setup: dict[str, Any] | None = None
    ) -> None:
        if active.locked():
            await websocket.send_json({"type": "error", "message": "GPU 已有一通会话。"})
            await websocket.close(code=1013)
            return
        async with active:
            session: VoiceSession | None = None
            task: asyncio.Task[str] | None = None
            driver: GPUDriver | None = None
            try:
                event = setup or await asyncio.wait_for(websocket.receive_json(), 15)
                if event.get("type") != "start":
                    raise ValueError("requires_start")
                settings = AppSettings.model_validate(event["settings"])
                if settings.voice.pipeline != "local" or settings.tts.sample_rate != 24000:
                    raise ValueError("invalid_remote_configuration")
                for stage in ("asr", "llm", "tts"):
                    if getattr(settings, stage).api_key is not None:
                        raise ValueError("unexpected_provider_credential")
                # 独立服务的模型音色由镜像确定，不能静默接受不匹配模型。
                expected = {
                    "asr": config["asr_model"],
                    "llm": config["llm_model"],
                }
                if any(
                    getattr(settings, stage).model != model for stage, model in expected.items()
                ):
                    raise ValueError("model_mismatch")
                if settings.tts.model not in getattr(
                    backend, "tts_models", (config["service_tts_model"],)
                ):
                    raise ValueError("model_mismatch")
                if settings.tts.voice != config["service_voice"] or settings.tts.instructions:
                    raise ValueError("unsupported_voice")
                # 旧客户端发送完整业务配置，新客户端在业务端统一编译两条链路的指令。
                instructions = event.get("instructions")
                if instructions is None:
                    instructions = realtime_prompt(settings)
                elif not isinstance(instructions, str) or not instructions.strip():
                    raise ValueError("invalid_instructions")
                if link is None:
                    settings.voice.playback_speed = 1.0
                    settings.voice.ambient_noise_enabled = False
                    settings.voice.gender_detection_enabled = False

                def factory(callbacks: MediaCallbacks) -> GPUDriver:
                    nonlocal driver
                    driver = GPUDriver(callbacks, websocket, settings.tts.sample_rate)
                    driver.link = link
                    return driver

                transport = PhoneTransport(
                    factory, number="", call_id=uuid.uuid4().hex, pace_audio=False
                )
                assert driver is not None

                async def state(value: str) -> None:
                    await driver.send({"type": "state", "state": value})

                async def message(role: str, text: str, interrupted: bool, timestamp: str) -> None:
                    await driver.send(
                        {
                            "type": "transcript",
                            "entry": {
                                "role": role,
                                "text": text,
                                "interrupted": interrupted,
                                "timestamp": timestamp,
                            },
                        }
                    )

                async def error(value: str) -> None:
                    await driver.send({"type": "error", "message": value})

                async def latency(entry: Any) -> None:
                    await driver.send({"type": "latency", "entry": entry.model_dump(mode="json")})

                session = VoiceSession(
                    None,
                    settings,
                    VoiceCallbacks(state, message, error, latency),
                    transport=transport,
                    services_factory=lambda current: local_services(current, backend, instructions),
                    realtime_instructions=instructions,
                    gender_client=link,
                )

                async def run() -> str:
                    reason = await session.run()
                    if link is not None:
                        link.reason = reason
                    await driver.send({"type": "ended", "reason": reason})
                    await websocket.close()
                    return reason

                task = asyncio.create_task(run())
                while True:
                    packet = await websocket.receive()
                    if packet["type"] == "websocket.disconnect":
                        break
                    if packet.get("bytes") is not None:
                        audio = packet["bytes"]
                        if len(audio) > 32000 or len(audio) % 2:
                            raise ValueError("invalid_audio_packet")
                        await driver.callbacks.on_audio(audio, driver.input_sample_rate)
                    elif packet.get("text") is not None:
                        event = json.loads(packet["text"])
                        if event.get("type") == "played":
                            driver.played(event)
                        elif link is None and event.get("type") == "customer_gender":
                            gender = event.get("gender")
                            if gender not in ("male", "female"):
                                raise ValueError("invalid_customer_gender")
                            session.apply_customer_gender(gender)
                        else:
                            raise ValueError("unexpected_event")
            except (WebSocketDisconnect, RuntimeError):
                pass
            except Exception:
                try:
                    await websocket.send_json(
                        {"type": "error", "message": "GPU 语音管线请求无效或失败。"}
                    )
                except Exception:
                    pass
            finally:
                if driver is not None:
                    driver.closed = True
                if session is not None:
                    await session.stop("disconnected")
                if task is not None:
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)

    if primary := config.get("browser_primary_url"):
        attach_browser(app, primary, authorized, serve, config["llm_model"])
