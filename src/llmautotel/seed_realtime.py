"""火山 Seed-Realtime 与应用音频传输之间的适配器。"""

from __future__ import annotations

import asyncio
import base64
import json
import os
from datetime import UTC, datetime
from time import perf_counter
from typing import TYPE_CHECKING, Any

from pipecat.frames.frames import InterruptionFrame, TTSStartedFrame
from websockets.asyncio.client import ClientConnection, connect

from llmautotel.dialogue import DialogueManager
from llmautotel.gender import gender_note
from llmautotel.models import AppSettings, LatencyPart, TurnLatency
from llmautotel.remote_voice import RemoteVoiceSession
from llmautotel.sales_turn import sales_closing
from llmautotel.voice import VoiceCallbacks, realtime_prompt

if TYPE_CHECKING:
    from pipecat.transports.base_transport import BaseTransport
    from pipecat.transports.smallwebrtc.connection import SmallWebRTCConnection

ENDPOINT = "wss://openspeech.bytedance.com/api/v3/realtime"
MODEL = "1.3.0.0"
ASR = "conversation.item.input_audio_transcription"


def session_config(settings: AppSettings, input_rate: int, output_rate: int) -> dict[str, Any]:
    return {
        "model": MODEL,
        "instructions": realtime_prompt(settings),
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
        self.closing = ""
        self._closing_timeout: asyncio.TimerHandle | None = None
        self.latency_sequence = 0
        self.opening_at: float | None = None
        self.response_at: float | None = None
        self.text_at: float | None = None
        self.synthesis_at: float | None = None
        self.asr_item: str | None = None
        self._pending_close = False
        self._held_audio = bytearray()
        self.asr_started_at: float | None = None
        self.asr_completed_at: float | None = None
        self.history: list[tuple[str, str]] = []
        self._dialogue = DialogueManager(self.settings)
        self._pending_gender_note = ""
        self._restarting = False
        self._restart_task: asyncio.Task[None] | None = None
        self._restart_audio = bytearray()
        self._restart_attempts = 0
        self._response_active = False

    async def _open_socket(self, instructions: str) -> ClientConnection:
        key = os.environ.get("VOLCENGINE_SPEECH_API_KEY")
        if not key:
            raise ValueError("missing_api_key")
        config = session_config(self.settings, self.input_rate, self.output_rate)
        config["instructions"] = instructions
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
                        {"type": "session.create", "session": config},
                        ensure_ascii=False,
                    )
                )
                if json.loads(await socket.recv())["type"] != "session.created":
                    raise ValueError("session_rejected")
            except BaseException:
                await socket.close()
                raise
        return socket

    async def connect_provider(self) -> ClientConnection:
        return await self._open_socket(
            session_config(self.settings, self.input_rate, self.output_rate)["instructions"]
        )

    async def initialize(self, source: Any) -> None:
        if self.initialized or self.reason is not None:
            return
        self.initialized = True
        self.opening = self.settings.active_conversation.opening.strip()
        await self.state("listening")
        if self.opening:
            self.opening_at = perf_counter()
            await self.send({"type": "speech_text_buffer.commit", "text": self.opening})

    async def apply_customer_gender(self, gender: str) -> None:
        """性别结果通过"新开一个 Seed 会话"生效。

        Seed-Realtime 会忽略通话中途的 session.update / conversation.item.create，
        但在全新会话的初始 instructions 里写入性别与历史对话会被采纳。因此等当前回复
        播放完（空闲）后，新开一条连接并把【此前通话记录 + 性别】写进初始 instructions，
        再把重连期间缓冲的客户音频补发过去；新会话失败则回退到原连接继续通话。
        """
        if self.socket is None or not self.initialized or self.reason is not None:
            return
        note = gender_note(gender)
        if not note:
            return
        self._pending_gender_note = note
        self._maybe_restart()

    def _idle_for_restart(self) -> bool:
        return (
            not self._restarting
            and not self.opening
            and not self.closing
            and not self._response_active
            and not self.audio_started
            and not self.pending_replies
        )

    def _maybe_restart(self) -> None:
        if (
            not self._pending_gender_note
            or not self._idle_for_restart()
            or self._restart_task is not None
            or self.reason is not None
            or self.socket is None
            or self._restart_attempts >= 2
        ):
            return
        self._restart_attempts += 1
        self._restarting = True
        self._restart_audio.clear()
        self._restart_task = asyncio.create_task(
            self._restart_with_gender(self._pending_gender_note)
        )

    def _restart_instructions(self, note: str) -> str:
        base = session_config(self.settings, self.input_rate, self.output_rate)["instructions"]
        parts = [base]
        lines: list[str] = []
        for role, text in self.history:
            if not text.strip():
                continue
            speaker = "客户" if role == "user" else "你"
            lines.append(f"{speaker}：{text.strip()[:800]}")
        if lines:
            parts.append(
                "【此前通话记录】下面是你已经和客户说过的内容（按时间顺序，仅用于承接对话）：\n"
                + "\n".join(lines[-12:])
                + "\n请接着这段对话继续，不要重复开场白，也不要把这份记录念给客户。"
            )
        if self.settings.conversation.mode == "sales":
            try:
                progress = self._dialogue.guidance()
            except Exception:
                progress = ""
            resume = (
                "【会话恢复】本会话是你上一段通话的延续（原会话因系统重开而恢复）。"
                "上面的【此前通话记录】是你和客户已经说过的话：请从中断的位置继续，"
                "不要重新念开场白，不要重复已经完成的步骤，不要退回最初的线索获客，"
                "而是按下面的当前进度与下一步建议推进。\n"
            )
            parts.append(resume + (progress or ""))
        parts.append(note)
        return "\n".join(parts)

    async def _restart_with_gender(self, note: str) -> None:
        old_socket = self.socket
        old_reader = self.reader
        new_socket: ClientConnection | None = None
        try:
            if old_reader is not None:
                old_reader.cancel()
                await asyncio.gather(old_reader, return_exceptions=True)
            new_socket = await self._open_socket(self._restart_instructions(note))
            if self.reason is not None:
                await new_socket.close()
                return
            self.generation += 1
            self.active_response = None
            self._response_active = False
            self.audio_response = None
            self.pending_replies.clear()
            self.reply_parts.clear()
            self.audio_started = False
            self.opening = ""
            self.opening_at = None
            self.response_at = None
            self.text_at = None
            self.synthesis_at = None
            self._pending_close = False
            self._held_audio.clear()
            self.asr_item = None
            self.asr_started_at = None
            self.asr_completed_at = None
            self.socket = new_socket
            new_socket = None
            if old_socket is not None:
                await old_socket.close()
            self.reader = asyncio.create_task(self.receive())
            self._pending_gender_note = ""
            self._restarting = False
            await self.state("listening")
            buffered = bytes(self._restart_audio)
            self._restart_audio.clear()
            if buffered:
                await self.send_audio(buffered)
        except asyncio.CancelledError:
            if new_socket is not None:
                await new_socket.close()
            raise
        except Exception:
            if new_socket is not None:
                await new_socket.close()
            # 新会话没建立成功：回到原连接继续通话（性别暂不生效，下次空闲再试）。
            self._restarting = False
            self._restart_audio.clear()
            if self.reason is None and old_socket is not None:
                self.socket = old_socket
                if self.reader is None or self.reader.done():
                    self.reader = asyncio.create_task(self.receive())
        finally:
            self._restart_task = None

    async def send_audio(self, audio: bytes) -> None:
        if self.reason is not None or self.closing:
            return
        if self._restarting:
            # 重连期间先缓冲客户音频，新会话就绪后补发，避免丢话。
            self._restart_audio.extend(audio)
            if len(self._restart_audio) > RemoteVoiceSession.input_rate * 2 * 10:
                del self._restart_audio[
                    : len(self._restart_audio) - RemoteVoiceSession.input_rate * 20
                ]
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
        if value.strip():
            self.history.append((role, value))
            try:
                self._dialogue.observe(role, value)
            except Exception:
                pass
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
            if self.closing:
                await self.finish("ai_hangup")
                return
            if not self.pending_replies and not self.audio_started:
                await self.state("listening")
                self._maybe_restart()

    async def interrupt(self) -> None:
        interrupted = self.audio_started or bool(self.pending_replies) or bool(self.reply_parts)
        self.generation += 1
        self._pending_close = False
        self._held_audio.clear()
        self.active_response = None
        self._response_active = False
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
        self._maybe_restart()

    async def _close_sale(self, text: str) -> None:
        self.closing = text
        await self.interrupt()
        # 复用开场的固定语音合成，屏蔽同轮自动生成的销售回复。
        self._closing_timeout = asyncio.get_running_loop().call_later(
            self.settings.tts.timeout_seconds,
            lambda: asyncio.create_task(self.finish("ai_hangup")),
        )
        await self.send({"type": "speech_text_buffer.commit", "text": text})

    def _clear_timer(self) -> None:
        if self._closing_timeout:
            self._closing_timeout.cancel()
            self._closing_timeout = None

    async def finish(self, reason: str) -> None:
        self._clear_timer()
        await super().finish(reason)

    async def stop(self, reason: str = "user_hangup") -> None:
        self._clear_timer()
        task = self._restart_task
        self._restart_task = None
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await super().stop(reason)
        if self.socket is not None:
            await self.socket.close()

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

    async def _play_pcm(self, audio: bytes, received_at: float) -> None:
        if not audio:
            return
        first_pcm = not self.audio_started
        if first_pcm:
            self.audio_started = True
            await self.state("speaking")
            await self.input.push_frame(TTSStartedFrame())
        await self.push_tts_audio(audio, self.output_rate)
        if first_pcm:
            await self.record_first_pcm(received_at)

    async def _release_audio(self, received_at: float) -> None:
        self._pending_close = False
        if self._held_audio:
            audio = bytes(self._held_audio)
            self._held_audio.clear()
            await self._play_pcm(audio, received_at)

    async def handle_event(self, event: dict[str, Any]) -> None:
        received_at = perf_counter()
        kind = event["type"]
        question = event.get("question_id")
        if self.reason is not None:
            return
        if self.closing:
            if kind == "response.output_audio.started":
                if event.get("tts_type") != "chat_tts_text":
                    self.audio_response = None
                    return
                self.active_response = question
                self.reply_parts = [self.closing]
            elif kind not in ("response.output_audio.delta", "response.output_audio.done"):
                return
        if kind == "response.created":
            self.active_response = question
            self._response_active = True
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
            self._pending_close = False
            self._held_audio.clear()
            self.asr_item = event.get("item_id")
            self.asr_started_at = received_at
            self.asr_completed_at = None
        elif kind == f"{ASR}.delta":
            # Seed 的 delta 是累计草稿，可能先于回复，也可能再次修正。
            if (
                self.settings.conversation.mode == "sales"
                and self.asr_item
                and self.asr_item == event.get("item_id")
                and self.asr_completed_at is None
                and not self._pending_close
                and event.get("delta")
            ):
                lines = [line for role, line in self.history if role == "user"]
                lines.append(event.get("delta") or "")
                self._pending_close = bool(sales_closing(lines, self.settings.knowledge.store))
        elif kind == f"{ASR}.completed":
            item = event.get("item_id")
            text = event.get("transcript") or event.get("text") or ""
            if item and self.asr_item and self.asr_item != item and self.asr_started_at is not None:
                # 保留迟到的字幕和禁呼意愿，不能用它覆盖正在识别的新发言。
                await self.message("user", text)
                return
            if item and self.asr_item == item and self.asr_completed_at is not None:
                return
            if item and item != self.asr_item:
                self.asr_item = item
                self.asr_started_at = None
            self.asr_completed_at = received_at
            await self.message("user", text)
            if text.strip() and self.settings.conversation.mode == "sales":
                lines = [line for role, line in self.history if role == "user"]
                if closing := sales_closing(lines, self.settings.knowledge.store):
                    await self._close_sale(closing)
                    return
            await self._release_audio(received_at)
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
            if self._pending_close and self.audio_response == self.asr_item:
                self._held_audio.extend(audio)
                # 最终字幕缺失时，最多暂存一个首音目标时长。草稿不能单独触发禁呼。
                if len(self._held_audio) * 1000 >= (
                    self.output_rate * 2 * self.settings.voice.response_target_ms
                ):
                    await self._release_audio(received_at)
            else:
                await self._play_pcm(audio, received_at)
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
                await self._release_audio(received_at)
                self.audio_response = None
                if self.audio_started:
                    self._clear_timer()
                    marker = self.active_response
                    self.pending_replies[marker] = "".join(self.reply_parts) or self.opening
                    self.opening = ""
                    self.opening_at = None
                    self.audio_started = False
                    await self.drain(marker)
                # 音频已生成完毕；播放完成后 played() 会把状态切回 listening。
                self._response_active = False
        elif kind == "response.done":
            if question is not None and question == self.active_response:
                self._response_active = False
            self._maybe_restart()
        if usage := (event.get("usage") or (event.get("response") or {}).get("usage")):
            await self.emit_usage(usage)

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
