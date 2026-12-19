import asyncio
import base64
import json
import struct
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any
from unittest.mock import AsyncMock

import pytest
from pipecat.frames.frames import Frame, InterruptionFrame, TTSAudioRawFrame, TTSTextFrame
from websockets.asyncio.server import ServerConnection, serve

from llmautotel import cloud_realtime
from llmautotel.cloud_realtime import CloudRealtimeSession, RealtimeConfigurationError
from llmautotel.models import AppSettings, CloudRealtimeProvider
from llmautotel.remote_voice import remote_snapshot
from llmautotel.voice import VoiceCallbacks


def make_session(provider: CloudRealtimeProvider) -> CloudRealtimeSession:
    settings = AppSettings()
    settings.sales.goal = "介绍会员订阅"
    settings.sales.product_info = "会员可查看课程回放。"
    settings.sales.opening = "您好，欢迎咨询。"
    if provider == "baidu_realtime":
        # 百度的系统指令上限为 2500 字符，销售 SOP 提示词超限；改用咨询模式验证协议。
        settings.conversation.mode = "consultation"
        settings.consultation.product_info = "会员可查看课程回放。"
        settings.consultation.opening = "您好，欢迎咨询。"
    else:
        settings.conversation.mode = "sales"
    settings.voice.pipeline = provider
    return CloudRealtimeSession(
        None,
        settings,
        VoiceCallbacks(AsyncMock(), AsyncMock(), AsyncMock(), AsyncMock()),
    )


@asynccontextmanager
async def provider_socket() -> AsyncIterator[tuple[str, asyncio.Queue[ServerConnection]]]:
    connections: asyncio.Queue[ServerConnection] = asyncio.Queue()

    async def handler(socket: ServerConnection) -> None:
        await connections.put(socket)
        await socket.wait_closed()

    async with serve(handler, "127.0.0.1", 0) as server:
        yield f"ws://127.0.0.1:{server.sockets[0].getsockname()[1]}", connections


async def send_event(socket: ServerConnection, kind: str, **fields: Any) -> None:
    await socket.send(json.dumps({"type": kind, **fields}))


@pytest.mark.parametrize(
    ("provider", "key", "model", "voice", "url"),
    [
        (
            "qwen_realtime",
            "DASHSCOPE_API_KEY",
            "qwen3.8-omni-flash-realtime",
            "Tina",
            "wss://ws-demo.cn-beijing.maas.aliyuncs.com/api-ws/v1/realtime?model=qwen3.8-omni-flash-realtime",
        ),
        (
            "glm_realtime",
            "ZHIPUAI_API_KEY",
            "glm-realtime-flash",
            "tongtong",
            "wss://open.bigmodel.cn/api/paas/v4/realtime",
        ),
        (
            "step_realtime",
            "STEPFUN_API_KEY",
            "stepaudio-3-realtime-preview",
            "linjiajiejie",
            "wss://api.stepfun.com/v1/realtime?model=stepaudio-3-realtime-preview",
        ),
        (
            "baidu_realtime",
            "BAIDU_SPEECH_API_KEY",
            "audio-realtime-near",
            "8003",
            "wss://aip.baidubce.com/ws/2.0/speech/v1/realtime?model=audio-realtime-near",
        ),
    ],
)
async def test_websocket_audio_and_playback_confirmation(
    provider: CloudRealtimeProvider,
    key: str,
    model: str,
    voice: str,
    url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("QWEN_REALTIME_WORKSPACE_ID", "ws-demo")
    monkeypatch.setenv(key, "test-key")
    assert cloud_realtime.connection_url(provider, model) == url
    session = make_session(provider)
    assert session.settings.missing_call_fields() == []
    assert session.input_rate == 16000
    drain: asyncio.Future[TTSTextFrame] = asyncio.get_running_loop().create_future()
    frames: list[Frame] = []

    async def push(frame: Frame) -> None:
        frames.append(frame)
        if isinstance(frame, TTSTextFrame):
            drain.set_result(frame)

    monkeypatch.setattr(session.input, "push_frame", push)
    async with provider_socket() as (local_url, connections), asyncio.timeout(5):
        monkeypatch.setattr(cloud_realtime, "connection_url", lambda _provider, _model: local_url)
        connecting = asyncio.create_task(session.connect_provider())
        server = await connections.get()
        try:
            assert server.request.headers["Authorization"] == "Bearer test-key"
            await send_event(server, "session.created")
            update = json.loads(await server.recv())
            assert update["type"] == "session.update"
            options = update["session"]
            assert "会员可查看课程回放" in options["instructions"]
            if provider == "glm_realtime":
                assert "turn_detection" not in options
            else:
                assert options["turn_detection"]["type"] == "server_vad"
            if provider == "qwen_realtime":
                assert options["audio"]["input"]["format"]["sample_rate"] == 16000
                assert options["audio"]["output"]["voice"] == voice
                assert "您好，欢迎咨询" in options["instructions"]
            else:
                assert options["voice"] == voice
            if provider == "glm_realtime":
                assert options["model"] == model
                assert options["beta_fields"]["greeting_config"]["content"] == "您好，欢迎咨询。"
                assert isinstance(update["client_timestamp"], int)
            await send_event(server, "session.updated")
            session.socket = await connecting
            session.reader = asyncio.create_task(session.receive())
            await session.initialize(None)
            if provider in {"qwen_realtime", "step_realtime"}:
                item = json.loads(await server.recv())
                assert item["type"] == "conversation.item.create"
                assert item["item"] == {
                    "type": "message",
                    "role": "user",
                    "content": [
                        {"type": "input_text", "text": "请只说这句固定开场白：您好，欢迎咨询。"}
                    ],
                }
                assert json.loads(await server.recv())["type"] == "response.create"

            upstream = bytes(640)
            await session.send_audio(upstream)
            audio = json.loads(await server.recv())
            assert audio["type"] == "input_audio_buffer.append"
            pcm = base64.b64decode(audio["audio"])
            if provider == "step_realtime":
                # 流式滤波启动会暂存少量样本，后续帧按 3:2 比例输出。
                assert 940 <= len(pcm) <= 960
                assert all(abs(value) <= 1 for (value,) in struct.iter_unpack("<h", pcm))
                await session.send_audio(upstream)
                next_audio = json.loads(await server.recv())
                assert len(base64.b64decode(next_audio["audio"])) == 960
            else:
                assert pcm == upstream

            if provider == "baidu_realtime":
                await send_event(server, "input_audio_buffer.speech_started")
                await send_event(server, "input_audio_buffer.speech_stopped")
                await send_event(
                    server,
                    "conversation.item.input_audio_transcription.completed",
                    transcript="你好",
                )
            await send_event(server, "response.created", response={"id": "reply"})
            await send_event(
                server, "response.output_item.added", response_id="reply", item={"id": "msg"}
            )
            await send_event(server, "response.audio.delta", item_id="msg", delta="AQI=")
            await send_event(server, "response.text.done", response_id="reply", text="文字版本")
            await send_event(
                server, "response.audio_transcript.delta", response_id="reply", delta="您好"
            )
            await send_event(
                server, "response.done", response={"id": "reply", "status": "completed"}
            )
            marker = await drain
            assert not any(
                args.args[0] == "assistant" for args in session.callbacks.on_message.await_args_list
            )
            samples = [frame for frame in frames if isinstance(frame, TTSAudioRawFrame)]
            assert [(frame.audio, frame.sample_rate, frame.num_channels) for frame in samples] == [
                (b"\x01\x02", 24000, 1)
            ]
            entry = session.callbacks.on_latency.await_args.args[0]
            assert entry.basis == "cloud_realtime"
            assert entry.kind == ("reply" if provider == "baidu_realtime" else "opening")
            assert entry.parts[0].stage == "realtime_first_pcm"
            await session.played(marker.metadata["gpu_drain"], marker.metadata["gpu_generation"])
            assert session.callbacks.on_message.await_args.args[:3] == ("assistant", "您好", False)
            session.callbacks.on_error.assert_not_awaited()
        finally:
            connecting.cancel()
            await asyncio.gather(connecting, return_exceptions=True)
            await session.stop()
            if session.reader is not None:
                await session.reader


async def test_interruption_discarding_stale_item_audio_and_playback() -> None:
    session = make_session("step_realtime")
    session.input.push_frame = AsyncMock()
    session.send = AsyncMock()

    async def event(kind: str, **fields: Any) -> None:
        await session.handle_event({"type": kind, **fields})

    async def start_reply(identifier: str) -> None:
        await event("response.created", response={"id": identifier})
        await event("response.output_item.added", response_id=identifier, item={"id": identifier})
        await event("response.audio.delta", item_id=identifier, delta="AQI=")

    await start_reply("queued")
    await event("response.done", response={"id": "queued", "status": "completed"})
    await start_reply("generating")
    await event("input_audio_buffer.speech_started")
    assert isinstance(session.input.push_frame.await_args.args[0], InterruptionFrame)
    assert session.send.await_args.args[0]["type"] == "response.cancel"
    await session.played("queued", 0)
    await event("input_audio_buffer.speech_stopped")
    await start_reply("current")
    session.input.push_frame.reset_mock()
    await event("response.audio.delta", item_id="generating", delta="AwQ=")
    await event("response.done", response={"id": "generating", "status": "cancelled"})
    session.input.push_frame.assert_not_awaited()
    await event(
        "response.done",
        response={
            "id": "current",
            "output": [{"content": [{"type": "audio", "transcript": "当前回复"}]}],
        },
    )
    await session.played("current", 1)
    assert [call.args[:3] for call in session.callbacks.on_message.await_args_list] == [
        ("assistant", "", True),
        ("assistant", "当前回复", False),
    ]


async def test_provider_configuration_errors_before_connecting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("QWEN_REALTIME_WORKSPACE_ID", "ws.example.org/x")
    qwen = make_session("qwen_realtime")
    with pytest.raises(RealtimeConfigurationError, match="QWEN_REALTIME_WORKSPACE_ID"):
        await qwen.connect_provider()
    monkeypatch.delenv("BAIDU_SPEECH_API_KEY", raising=False)
    baidu = make_session("baidu_realtime")
    with pytest.raises(RealtimeConfigurationError, match="BAIDU_SPEECH_API_KEY"):
        await baidu.connect_provider()
    baidu.settings.conversation.mode = "sales"
    baidu.settings.sales.product_info = "长" * 2501
    with pytest.raises(RealtimeConfigurationError, match="2500"):
        await baidu.connect_provider()


def test_current_settings_keep_model_overrides_out_of_old_gpu_snapshot() -> None:
    settings = AppSettings.model_validate(
        {
            "voice": {
                "pipeline": "glm_realtime",
                "realtime": {
                    "glm_realtime": {"model": "glm-realtime-air", "voice": "xiaochen"},
                },
            }
        }
    )
    assert settings.public()["voice"]["realtime"]["glm_realtime"]["model"] == "glm-realtime-air"
    snapshot = remote_snapshot(settings)
    assert snapshot["voice"]["pipeline"] == "local"
    assert "realtime" not in snapshot["voice"]
