import base64
from unittest.mock import AsyncMock, patch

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
    assert "首句先给当前问题的有效答案" in config["instructions"]
    assert "陈述句自然落下" in config["instructions"]
    assert "避免播音腔" in config["instructions"]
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
