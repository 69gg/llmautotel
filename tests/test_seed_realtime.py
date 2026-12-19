import asyncio
import base64
import json
from unittest.mock import AsyncMock, patch

import pytest
from pipecat.frames.frames import InterruptionFrame, TTSAudioRawFrame

from llmautotel.models import AppSettings
from llmautotel.seed_realtime import ASR, SeedRealtimeSession, session_config
from llmautotel.voice import VoiceCallbacks


def session() -> SeedRealtimeSession:
    settings = AppSettings()
    settings.conversation.mode = "sales"
    settings.sales.goal = "邀请到店"
    settings.sales.product_info = "示例门店位于金港汽车公园。"
    settings.voice.pipeline = "seed_realtime"
    return SeedRealtimeSession(
        None,
        settings,
        VoiceCallbacks(
            on_state=AsyncMock(),
            on_message=AsyncMock(),
            on_error=AsyncMock(),
            on_latency=AsyncMock(),
        ),
    )


def test_seed_realtime_preloads_facts_without_independent_model_settings() -> None:
    adapter = session()
    assert adapter.settings.missing_call_fields() == []
    config = session_config(adapter.settings, adapter.input_rate, adapter.output_rate)
    assert "金港汽车公园" in config["instructions"]
    assert "首句尽量在 10 到 20 个汉字内给出与当前问题相关的有效答案" in config["instructions"]
    assert "多用接地气的口语短句" in config["instructions"]
    assert "避免书面腔、播音腔" in config["instructions"]
    assert "手动挂断" in config["instructions"]
    assert "hang_up_call" not in config["instructions"]
    assert config["audio"]["output"]["format"]["rate"] == 24000
    assert config["audio"]["output"]["voice"] == adapter.settings.voice.seed_realtime_voice


async def test_fixed_opening_still_sends_configured_words_verbatim() -> None:
    adapter = session()
    adapter.settings.sales.opening = "您好，我是门店顾问。现在方便聊两句吗？"
    adapter.send = AsyncMock()

    await adapter.initialize(None)

    adapter.send.assert_awaited_once_with(
        {"type": "speech_text_buffer.commit", "text": adapter.settings.sales.opening}
    )


async def test_input_keeps_partial_pcm_for_the_next_packet() -> None:
    adapter = session()
    send = AsyncMock()
    adapter.send = send
    size = adapter.packet_bytes
    await adapter.send_audio(b"a" * (size - 2))
    send.assert_not_awaited()
    await adapter.send_audio(b"bbcc")
    assert base64.b64decode(send.await_args.args[0]["audio"]) == b"a" * (size - 2) + b"bb"
    assert adapter.pending_pcm == b"cc"


async def test_opening_accepts_untagged_pcm_only_between_audio_markers() -> None:
    adapter = session()
    adapter.opening = "您好，欢迎咨询。"
    push = AsyncMock()
    adapter.input.push_frame = push
    delta = {"type": "response.output_audio.delta", "delta": "AQI="}
    await adapter.handle_event({"type": "response.created", "question_id": "created"})
    await adapter.handle_event(delta)
    push.assert_not_awaited()
    await adapter.handle_event(
        {
            "type": "response.output_audio.started",
            "question_id": "opening",
            "tts_type": "chat_tts_text",
        }
    )
    await adapter.handle_event({**delta, "question_id": "old"})
    push.assert_not_awaited()
    await adapter.handle_event(delta)
    assert isinstance(push.await_args.args[0], TTSAudioRawFrame)
    assert push.await_args.args[0].audio == b"\x01\x02"
    await adapter.handle_event({"type": "response.output_audio.done", "question_id": "opening"})
    push.reset_mock()
    await adapter.handle_event(delta)
    push.assert_not_awaited()
    await adapter.played("opening", 0)
    assert adapter.callbacks.on_message.await_args.args[:3] == (
        "assistant",
        "您好，欢迎咨询。",
        False,
    )


async def test_interruption_discards_stale_audio_and_playback_confirmation() -> None:
    adapter = session()
    push = AsyncMock()
    adapter.input.push_frame = push

    async def speak(question: str) -> None:
        await adapter.handle_event({"type": "response.created", "question_id": question})
        await adapter.handle_event(
            {"type": "response.output_text.done", "question_id": question, "text": question}
        )
        await adapter.handle_event(
            {"type": "response.output_audio.started", "question_id": question}
        )
        await adapter.handle_event({"type": "response.output_audio.delta", "delta": "AQI="})
        await adapter.handle_event({"type": "response.output_audio.done", "question_id": question})

    await speak("old")
    await adapter.handle_event({"type": "response.canceled", "question_id": "old"})
    assert isinstance(push.await_args.args[0], InterruptionFrame)
    push.reset_mock()
    await adapter.handle_event({"type": "response.output_audio.delta", "delta": "AQI="})
    push.assert_not_awaited()
    await adapter.played("old", 0)
    await speak("new")
    assert any(isinstance(call.args[0], TTSAudioRawFrame) for call in push.await_args_list)
    await adapter.played("new", 1)
    assert [
        (call.args[1], call.args[2]) for call in adapter.callbacks.on_message.await_args_list
    ] == [("", True), ("new", False)]


async def test_reply_latency_uses_cloud_events_and_reports_asr_separately() -> None:
    adapter = session()
    adapter.input.push_frame = AsyncMock()
    adapter.emit = AsyncMock()

    async def receive(at: float, kind: str, **payload: str) -> None:
        with patch("llmautotel.seed_realtime.perf_counter", return_value=at):
            await adapter.handle_event({"type": kind, **payload})

    await receive(1.0, f"{ASR}.started", item_id="turn")
    await receive(2.0, "response.created", question_id="turn")
    await receive(2.1, "response.output_text.delta", question_id="turn", delta="您好")
    await receive(2.2, f"{ASR}.completed", item_id="turn", transcript="你好")
    await receive(2.3, "response.output_audio.started", question_id="turn")
    await receive(2.4, "response.output_audio.delta", question_id="stale", delta="AQI=")
    adapter.callbacks.on_latency.assert_not_awaited()
    await receive(2.6, "response.output_audio.delta", delta="AQI=")
    await receive(2.7, "response.output_audio.delta", delta="AQI=")
    adapter.callbacks.on_latency.assert_awaited_once()
    entry = adapter.callbacks.on_latency.await_args.args[0]
    assert (entry.basis, entry.kind, entry.sequence) == ("seed_realtime", "reply", 1)
    assert entry.streaming_asr_ms == 1200.0
    assert entry.total_ms == 600.0
    assert [(part.stage, part.duration_ms) for part in entry.parts] == [
        ("seed_first_text", 100.0),
        ("seed_synthesis_started", 200.0),
        ("seed_first_pcm", 300.0),
    ]
    adapter.emit.assert_any_await({"type": "latency", "entry": entry.model_dump(mode="json")})


async def test_opening_latency_starts_when_request_is_sent() -> None:
    adapter = session()
    adapter.settings.sales.opening = "欢迎咨询。"
    adapter.send = AsyncMock()
    adapter.input.push_frame = AsyncMock()
    with patch("llmautotel.seed_realtime.perf_counter", side_effect=[1.0, 1.1, 1.2, 1.5]):
        await adapter.initialize(None)
        await adapter.handle_event({"type": "response.created", "question_id": "created"})
        await adapter.handle_event(
            {
                "type": "response.output_audio.started",
                "question_id": "tts",
                "tts_type": "chat_tts_text",
            }
        )
        await adapter.handle_event({"type": "response.output_audio.delta", "delta": "AQI="})
    adapter.callbacks.on_latency.assert_awaited_once()
    entry = adapter.callbacks.on_latency.await_args.args[0]
    assert entry.kind == "opening"
    assert entry.total_ms == 500.0
    assert entry.streaming_asr_ms is None
    assert [(part.stage, part.duration_ms) for part in entry.parts] == [
        ("seed_synthesis_started", 200.0),
        ("seed_first_pcm", 300.0),
    ]


class FakeSocket:
    def __init__(self, incoming: list[str] | None = None) -> None:
        self.sent: list[str] = []
        self.closed = False
        self.incoming = list(incoming or [])

    async def send(self, data: str) -> None:
        self.sent.append(data)

    async def recv(self) -> str:
        return self.incoming.pop(0)

    async def close(self) -> None:
        self.closed = True

    def __aiter__(self) -> "FakeSocket":
        return self

    async def __anext__(self) -> str:
        await asyncio.sleep(3600)
        raise StopAsyncIteration


async def test_gender_restart_opens_new_session_with_gender_and_history(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    adapter = session()
    monkeypatch.setenv("VOLCENGINE_SPEECH_API_KEY", "test-key")
    adapter.initialized = True
    old_socket = FakeSocket()
    new_socket = FakeSocket([json.dumps({"type": "session.created"})])
    adapter.socket = old_socket
    adapter.reader = asyncio.create_task(asyncio.sleep(60))
    adapter.history = [
        ("assistant", "王先生您好，我是晨宝金港店的销售顾问。"),
        ("user", "你好"),
        ("assistant", "您好，请问有什么可以帮您？"),
    ]

    async def fake_connect(*args: object, **kwargs: object) -> FakeSocket:
        return new_socket

    async def fake_receive() -> None:
        await asyncio.Event().wait()

    monkeypatch.setattr("llmautotel.seed_realtime.connect", fake_connect)
    adapter.receive = fake_receive  # type: ignore[method-assign]

    await adapter.apply_customer_gender("female")
    task = adapter._restart_task
    assert task is not None
    await task

    assert adapter.socket is new_socket
    assert old_socket.closed is True
    config = json.loads(new_socket.sent[0])
    assert config["type"] == "session.create"
    instructions = config["session"]["instructions"]
    assert "【客户性别】" in instructions and "女士" in instructions
    assert "【此前通话记录】" in instructions
    assert "【会话恢复】" in instructions
    assert "当前阶段" in instructions
    assert "不要重新念开场白" in instructions
    assert "王先生您好" in instructions and "客户：你好" in instructions
    assert "不要称呼先生、女士" in instructions  # 原系统提示仍在，性别说明覆盖它。
    assert adapter._pending_gender_note == ""
    assert adapter.reader is not None and not adapter.reader.done()
    adapter.reader.cancel()
    await asyncio.gather(adapter.reader, return_exceptions=True)


async def test_seed_restart_instructions_carry_sop_progress() -> None:
    adapter = session()
    await adapter.message("assistant", "您好，我是晨宝金港店的销售顾问，想问下您近期有购车计划吗？")
    await adapter.message("user", "我想买宝马3系，预算50万左右")
    await adapter.message("assistant", "好的，宝马3系落地大概三十多万。")
    text = adapter._restart_instructions("【客户性别】经语音分析，客户是女性。")
    assert "【会话恢复】" in text
    assert "【此前通话记录】" in text
    assert "当前阶段：置换需求识别" in text
    assert "购车计划=yes" in text and "预算=50万" in text
    assert "下一步建议" in text
    assert "【客户性别】" in text


async def test_gender_waits_for_idle_before_restart() -> None:
    adapter = session()
    adapter.initialized = True
    adapter.socket = FakeSocket()
    adapter.opening = "您好，我是门店顾问。"
    await adapter.apply_customer_gender("male")
    assert adapter._restart_task is None
    assert "先生" in adapter._pending_gender_note


async def test_audio_is_buffered_while_seed_session_restarts() -> None:
    adapter = session()
    adapter.socket = FakeSocket()
    adapter._restarting = True
    await adapter.send_audio(b"x" * 640)
    assert bytes(adapter._restart_audio) == b"x" * 640
    assert adapter.socket.sent == []


async def test_seed_stops_model_sales_and_waits_for_goodbye_playback() -> None:
    adapter = session()
    adapter.input.push_frame = AsyncMock()
    adapter.send = AsyncMock()
    await adapter.handle_event({"type": "response.created", "question_id": "running"})
    await adapter.handle_event(
        {"type": f"{ASR}.completed", "item_id": "running", "transcript": "不要再联系"}
    )
    assert adapter.closing
    adapter.send.assert_awaited_once_with(
        {"type": "speech_text_buffer.commit", "text": adapter.closing}
    )
    start = {"type": "response.output_audio.started", "question_id": "running"}
    pcm = {"type": "response.output_audio.delta", "delta": "AQI="}
    await adapter.handle_event(start)
    await adapter.handle_event(pcm)
    assert not adapter.audio_started
    await adapter.handle_event({**start, "question_id": "end", "tts_type": "chat_tts_text"})
    await adapter.handle_event(pcm)
    await adapter.handle_event({"type": "response.output_audio.done", "question_id": "end"})
    await adapter.played("end", adapter.generation - 1)
    assert adapter.reason is None
    await adapter.played("end", adapter.generation)
    assert adapter.reason == "ai_hangup"
    assert adapter.history[-1] == ("assistant", adapter.closing)


@pytest.mark.parametrize("confirmed", [True, False])
async def test_partial_refusal_holds_pcm_until_final_words(confirmed: bool) -> None:
    adapter = session()
    adapter.send = AsyncMock()
    adapter.input.push_frame = AsyncMock()
    adapter.push_tts_audio = AsyncMock()
    await adapter.handle_event({"type": f"{ASR}.started", "item_id": "q"})
    await adapter.handle_event({"type": f"{ASR}.delta", "item_id": "q", "delta": "我开车"})
    await adapter.handle_event({"type": "response.created", "question_id": "q"})
    await adapter.handle_event({"type": "response.output_audio.started", "question_id": "q"})
    await adapter.handle_event({"type": "response.output_audio.delta", "delta": "AQI="})
    adapter.push_tts_audio.assert_not_awaited()
    assert not adapter.closing and not adapter.history
    final = "我开车呢" if confirmed else "我开车去店里要多久"
    await adapter.handle_event({"type": f"{ASR}.completed", "item_id": "q", "text": final})
    if confirmed:
        adapter.push_tts_audio.assert_not_awaited()
        assert adapter.closing
    else:
        adapter.push_tts_audio.assert_awaited_once_with(b"\x01\x02", adapter.output_rate)
        assert not adapter.closing
    await adapter.stop()
