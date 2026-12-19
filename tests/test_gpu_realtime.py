"""GPU 本地模型适配、鉴权和实际播放提交回归；不运行模型。"""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import threading
import wave
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pipecat.processors.aggregators.llm_context import LLMContext
from starlette.websockets import WebSocketDisconnect

from experiments.openi_latency.realtime_service import GPUDriver, attach_realtime, local_services
from llmautotel.gender import GenderResult
from llmautotel.knowledge import Brochure, ModelInfo, Offer
from llmautotel.lead import LeadInfo
from llmautotel.models import AppSettings, ConversationMode
from llmautotel.remote_voice import RemoteVoiceSession, remote_snapshot, remote_url
from llmautotel.seed_realtime import session_config
from llmautotel.telephony.base import MediaCallbacks
from llmautotel.voice import VoiceCallbacks


def configuration() -> tuple[AppSettings, dict[str, Any]]:
    cfg = json.loads(Path("experiments/openi_latency/settings.service.json").read_text())
    cfg["token_sha256"] = hashlib.sha256(b"test-key").hexdigest()
    settings = AppSettings()
    for stage, model in [("asr", "asr_model"), ("llm", "llm_model"), ("tts", "service_tts_model")]:
        provider = getattr(settings, stage)
        provider.base_url = "https://gpu.example/v1"
        provider.model = cfg[model]
    settings.tts.voice = cfg["service_voice"]
    settings.tts.instructions = ""
    return settings, cfg


def test_snapshot_removes_all_keys_and_telephony_and_prevents_relay_recursion() -> None:
    settings, _ = configuration()
    from pydantic import SecretStr

    for stage in ("asr", "llm", "tts"):
        getattr(settings, stage).api_key = SecretStr("private-test-credential")
    settings.voice.pipeline = "gpu"
    snapshot = remote_snapshot(settings)
    assert "private-test-credential" not in json.dumps(snapshot)
    assert "telephony" not in snapshot
    assert snapshot["voice"]["pipeline"] == "local"
    assert remote_url(settings) == "wss://gpu.example/v1/realtime"
    assert AppSettings.model_validate(snapshot).consultation == settings.consultation


@pytest.mark.parametrize("mode", ["sales", "consultation"])
async def test_gpu_sends_the_same_instructions_as_seed_and_only_required_settings(
    mode: ConversationMode,
) -> None:
    settings, _ = configuration()
    settings.conversation.mode = mode
    settings.voice.pipeline = "gpu"
    settings.voice.playback_speed = 1.25
    settings.voice.gender_service_url = "http://private-classifier.invalid"
    settings.sales.instructions = "先问到店时间"
    settings.sales.phone_prompts.contact = "客户不方便时询问回访时间"
    settings.consultation.instructions = "先解答问题"
    settings.active_conversation.opening = "您好，欢迎咨询。"
    settings.active_conversation.product_info = "周日营业"
    settings.wecom.allowed_conversations = ["企微测试名单"]
    settings.sop.nodes[0].script = "未发布的新文案"
    settings.knowledge.store.dealer_name = "甲乙车行"
    settings.knowledge.models = [ModelInfo(name="星光", guide_price="十八万")]
    settings.knowledge.brochures = [Brochure(text="支持座椅加热")]
    settings.knowledge.promotions = [Offer(name="过期优惠", valid_to="2000-01-01")]
    settings.lead = LeadInfo(customer_info="周女士", phone="13800000001")
    callbacks = VoiceCallbacks(AsyncMock(), AsyncMock(), AsyncMock(), on_gender=AsyncMock())
    relay = RemoteVoiceSession(None, settings, callbacks)
    send = AsyncMock()
    relay.send = send

    await relay._handle_gender(GenderResult("female", 0.95))
    send.assert_not_awaited()
    await relay.initialize(None)
    await relay.initialize(None)
    start, update = [call.args[0] for call in send.await_args_list]
    assert update == {"type": "customer_gender", "gender": "female"}
    assert start["type"] == "start"
    seed = settings.model_copy(deep=True)
    seed.voice.pipeline = "seed_realtime"
    instructions = session_config(seed, relay.input_rate, relay.output_rate)["instructions"]
    assert start["instructions"] == instructions
    if mode == "sales":
        role = instructions.split("。", 1)[0]
        assert "甲乙车行" in role and "AI 电话机器人" in role
        assert settings.sales.phone_prompts.contact in instructions
    else:
        assert settings.sales.phone_prompts.contact not in instructions
    for fact in ("周日营业", "甲乙车行", "星光", "十八万", "支持座椅加热", "手动挂断"):
        assert fact in instructions
    assert ("周女士" in instructions) == (mode == "sales")
    assert ("先问到店时间" in instructions) == (mode == "sales")
    assert ("先解答问题" in instructions) == (mode == "consultation")
    packet = json.dumps(start, ensure_ascii=False)
    for private in (
        "13800000001",
        "企微测试名单",
        "未发布的新文案",
        "过期优惠",
        "private-classifier",
        "gpu.example",
        "telephony",
        "wecom",
        "api_key",
        "outbound",
        "gender_service_url",
    ):
        assert private not in packet
    gpu = AppSettings.model_validate(start["settings"])
    assert gpu.active_conversation.opening == seed.active_conversation.opening
    assert gpu.knowledge.models == [ModelInfo(name="星光")]
    assert gpu.voice.playback_speed == 1 and settings.voice.playback_speed == 1.25
    assert not gpu.voice.gender_detection_enabled and settings.voice.gender_detection_enabled
    assert not gpu.voice.ambient_noise_enabled and settings.voice.ambient_noise_enabled


async def test_memory_services_preserve_real_llm_tools_and_wav_pcm() -> None:
    settings, _ = configuration()
    settings.active_conversation.opening = "每月99元。"
    received: list[dict[str, Any]] = []
    warmed = threading.Event()

    class Backend:
        def transcribe(self, audio: bytes, stop: threading.Event) -> Iterator[str]:
            assert audio == b"\x01\x02" * 320
            yield "价格多少？"

        def chat(
            self, body: dict[str, Any], stop: threading.Event, instructions: str | None
        ) -> Iterator[dict[str, Any]]:
            assert instructions == "销售指令"
            received.append(body)
            yield {"content": "每月99元。"}
            yield {"_finish": "stop"}

        def speech(self, text: str, stop: threading.Event) -> Iterator[bytes]:
            assert text == "每月99元。"
            yield b"\x03\x04" * 200

        def warm_system(self, instructions: str) -> None:
            assert instructions == "销售指令"
            warmed.set()

    services = local_services(settings, Backend(), "销售指令")
    try:
        data = io.BytesIO()
        with wave.open(data, "wb") as target:
            target.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
            target.writeframes(b"\x01\x02" * 320)
        assert (await services.stt._transcribe(data.getvalue())).text == "价格多少？"
        context = LLMContext([{"role": "user", "content": "价格多少？"}])
        stream = await services.llm.get_chat_completions(context)
        assert [c.choices[0].delta.content async for c in stream] == ["每月99元。", None]
        await stream.close()
        assert received[0]["messages"] == [{"role": "user", "content": "价格多少？"}]
        assert (
            b"".join([pcm async for pcm in services.tts._audio_chunks("每月99元。")])
            == b"\x03\x04" * 200
        )
        assert await asyncio.to_thread(warmed.wait, 1)
    finally:
        await services.aclose()


class Socket:
    def __init__(self) -> None:
        self.events: list[Any] = []

    async def send_json(self, event: Any) -> None:
        self.events.append(event)

    async def send_bytes(self, data: bytes) -> None:
        self.events.append(data)


async def test_gpu_flush_cannot_relabel_old_pcm_as_the_new_generation() -> None:
    async def noop(*args: Any) -> None:
        pass

    starting, release = asyncio.Event(), asyncio.Event()

    class PausedSocket(Socket):
        async def send_json(self, event: Any) -> None:
            await super().send_json(event)
            if event["type"] == "audio-start" and event["generation"] == 0:
                starting.set()
                await release.wait()

    socket = PausedSocket()
    driver = GPUDriver(MediaCallbacks(noop, noop, noop, noop), socket, 24000)  # type: ignore[arg-type]
    sending = asyncio.create_task(driver.send_audio(b"\x11\x11" * 480))
    await asyncio.wait_for(starting.wait(), 1)
    flushing = asyncio.create_task(driver.flush())
    await asyncio.sleep(0)
    release.set()
    await asyncio.gather(sending, flushing)
    assert not any(isinstance(item, bytes) for item in socket.events)
    await driver.send_audio(b"\x22\x22" * 480)
    assert socket.events[-1] == b"\x00\x00\x00\x01" + b"\x22\x22" * 480
    await driver.close()


async def test_gpu_skips_redundant_playback_roundtrips_but_waits_for_new_pcm() -> None:
    async def noop(*args: Any) -> None:
        pass

    socket = Socket()
    driver = GPUDriver(MediaCallbacks(noop, noop, noop, noop), socket, 24000)  # type: ignore[arg-type]
    await asyncio.wait_for(driver.wait_played(), 0.1)
    assert socket.events == []
    await driver.send_audio(b"\x01\x02" * 480)
    waiting = asyncio.create_task(driver.wait_played())
    await asyncio.sleep(0)
    driver.played(socket.events[-1])
    await asyncio.wait_for(waiting, 1)
    count = len(socket.events)
    await asyncio.wait_for(driver.wait_played(), 0.1)
    assert len(socket.events) == count
    await driver.send_audio(b"\x03\x04" * 480)
    waiting = asyncio.create_task(driver.wait_played())
    await asyncio.sleep(0)
    assert not waiting.done()
    driver.played(socket.events[-1])
    await asyncio.wait_for(waiting, 1)
    await driver.close()


async def test_actual_playback_ack_and_old_generation_cannot_commit() -> None:
    async def noop(*args: Any) -> None:
        pass

    socket = Socket()
    driver = GPUDriver(MediaCallbacks(noop, noop, noop, noop), socket, 24000)  # type: ignore[arg-type]
    await driver.send_audio(b"\x01\x02")
    assert socket.events[1][:4] == b"\x00\x00\x00\x00"
    first = asyncio.create_task(driver.wait_played())
    await asyncio.sleep(0)
    checkpoint = socket.events[-1]
    driver.played({**checkpoint, "generation": 5})
    assert not first.done()
    await driver.flush()
    with pytest.raises(asyncio.CancelledError):
        await first
    await driver.send_audio(b"\x03\x04")
    second = asyncio.create_task(driver.wait_played())
    await asyncio.sleep(0)
    driver.played(checkpoint)
    assert not second.done()
    driver.played(socket.events[-1])
    await asyncio.wait_for(second, 1)
    await driver.close()


def test_websocket_rejects_missing_auth_credentials_and_wrong_model() -> None:
    settings, cfg = configuration()
    app = FastAPI()
    attach_realtime(app, cfg, object())
    with TestClient(app) as client:
        with pytest.raises(WebSocketDisconnect):
            with client.websocket_connect("/v1/realtime"):
                pass
        for mutation in ({"llm": {"model": "wrong"}}, {"asr": {"api_key": "must-not-send"}}):
            snapshot = remote_snapshot(settings)
            for stage, fields in mutation.items():
                snapshot[stage].update(fields)
            with client.websocket_connect(
                "/v1/realtime", headers={"Authorization": "Bearer test-key"}
            ) as ws:
                ws.send_json({"type": "start", "settings": snapshot})
                assert ws.receive_json()["type"] == "error"


def test_real_pipeline_opening_waits_for_playback_and_releases_slot() -> None:
    settings, cfg = configuration()
    settings.consultation.opening = "您好，请问有什么可以帮您？"
    synthesized: list[str] = []

    class Backend:
        def speech(self, text: str, stop: threading.Event) -> Iterator[bytes]:
            synthesized.append(text)
            yield b"\x01\x10" * 2400

    app = FastAPI()
    attach_realtime(app, cfg, Backend())
    with TestClient(app) as client:
        for with_instructions in (False, True):
            with client.websocket_connect(
                "/v1/realtime", headers={"Authorization": "Bearer test-key"}
            ) as ws:
                start = {"type": "start", "settings": remote_snapshot(settings)}
                if with_instructions:
                    start["instructions"] = session_config(settings, 16000, 24000)["instructions"]
                ws.send_json(start)
                if with_instructions:
                    ws.send_json({"type": "customer_gender", "gender": "female"})
                heard = False
                while True:
                    packet = ws.receive()
                    if packet.get("bytes"):
                        assert packet["bytes"][:4] == b"\x00\x00\x00\x00"
                        heard = True
                        continue
                    event = json.loads(packet["text"])
                    assert event["type"] != "error", event
                    if event["type"] == "drain":
                        assert heard
                        ws.send_json({**event, "type": "played"})
                    elif event["type"] == "transcript":
                        assert event["entry"]["text"] == settings.consultation.opening
                        break
    assert len(synthesized) == 2


async def test_server_relay_uses_output_queue_discards_stale_audio_and_forwards_history() -> None:
    import struct

    from websockets.asyncio.server import serve

    from llmautotel.telephony.transport import PhoneTransport

    settings, _ = configuration()
    errors: list[str] = []
    history: list[Any] = []
    played: list[bytes] = []
    acknowledgements: list[dict[str, Any]] = []

    class Driver:
        sample_rate = 24000

        def __init__(self, callbacks: MediaCallbacks) -> None:
            self.callbacks = callbacks

        async def start(self, number: str, call_id: str) -> None:
            await self.callbacks.on_ready()

        async def send_audio(self, audio: bytes) -> None:
            played.append(audio)

        async def wait_played(self) -> None:
            await asyncio.sleep(0.02)

        async def flush(self) -> None:
            pass

        async def hangup(self) -> None:
            pass

        async def close(self) -> None:
            pass

    async def peer(socket: Any) -> None:
        initial = json.loads(await socket.recv())
        assert initial["settings"]["voice"]["pipeline"] == "local"
        assert "telephony" not in initial["settings"]
        await socket.send(json.dumps({"type": "flush", "generation": 1}))
        await socket.send(struct.pack("!I", 0) + b"\x22\x22" * 480)
        await socket.send(json.dumps({"type": "audio-start", "generation": 1}))
        await socket.send(struct.pack("!I", 1) + b"\x11\x11" * 480)
        await socket.send(json.dumps({"type": "drain", "generation": 1, "id": "sentence"}))
        ack = json.loads(await socket.recv())
        assert played and b"\x22\x22" not in b"".join(played)
        acknowledgements.append(ack)
        await socket.send(
            json.dumps(
                {
                    "type": "transcript",
                    "entry": {
                        "role": "assistant",
                        "text": "当前回答。",
                        "interrupted": False,
                        "timestamp": "test",
                    },
                }
            )
        )
        await socket.send(json.dumps({"type": "ended", "reason": "assistant_hangup"}))

    async def state(value: str) -> None:
        pass

    async def message(*args: Any) -> None:
        history.append(args)

    async def error(value: str) -> None:
        errors.append(value)

    async with serve(peer, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        settings.llm.base_url = f"http://127.0.0.1:{port}/v1"
        transport = PhoneTransport(Driver, number="", call_id="relay")
        session = RemoteVoiceSession(
            None, settings, VoiceCallbacks(state, message, error), transport=transport
        )
        assert await asyncio.wait_for(session.run(), 5) == "assistant_hangup"
    assert not errors
    assert history[0][:3] == ("assistant", "当前回答。", False)
    assert acknowledgements == [{"type": "played", "id": "sentence", "generation": 1}]
    assert transport.closed


def test_browser_ticket_binds_direct_media_to_one_origin_and_one_call(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from experiments.openi_latency import browser_site

    monkeypatch.setattr(browser_site, "__file__", str(tmp_path / "browser_site.py"))
    (tmp_path / "browser_dist").mkdir()
    settings, cfg = configuration()
    cfg["browser_primary_url"] = "https://seed.example"
    settings.consultation.opening = "欢迎来电。"

    class Backend:
        def speech(self, text: str, stop: threading.Event) -> Iterator[bytes]:
            yield b"\x01\x10" * 2400

    app = FastAPI()
    attach_realtime(app, cfg, Backend())
    with (
        TestClient(app) as client,
        client.websocket_connect(
            "/v1/browser", headers={"Authorization": "Bearer test-key"}
        ) as control,
    ):
        origin = "https://gpu.example"
        control.send_json({"origin": origin})
        ticket = control.receive_json()
        with client.websocket_connect("/ui/voice", headers={"origin": "https://wrong.test"}) as ws:
            ws.send_json(ticket)
            assert ws.receive_json()["type"] == "error"
        with client.websocket_connect("/ui/voice", headers={"origin": origin}) as ws:
            ws.send_json(ticket)
            assert control.receive_json()["type"] == "join"
            control.send_json(
                {"type": "start", "call_id": "one", "settings": remote_snapshot(settings)}
            )
            assert ws.receive_json() == {
                "type": "ready", "call_id": "one", "tts_model": settings.tts.model
            }
            heard = False
            while True:
                packet = ws.receive()
                if packet.get("bytes"):
                    heard = True
                    continue
                event = json.loads(packet["text"])
                assert event["type"] != "error", event
                if event["type"] == "drain":
                    assert heard
                    ws.send_json({**event, "type": "played"})
                elif event["type"] == "transcript":
                    break
            while (record := control.receive_json())["type"] != "transcript":
                assert record["type"] in ("state", "latency")
            assert record == event
        with client.websocket_connect("/ui/voice", headers={"origin": origin}) as reused:
            reused.send_json(ticket)
            assert reused.receive_json()["type"] == "error"


async def test_local_llm_closes_repeated_refusal_without_calling_model() -> None:
    settings, _ = configuration()
    settings.conversation.mode = "sales"
    services = local_services(settings, object())
    try:
        context = LLMContext(
            [
                {"role": "user", "content": "最近没打算买车"},
                {"role": "assistant", "content": "近期有置换活动，需要了解吗？"},
                {"role": "user", "content": "不了，真没打算"},
            ]
        )
        stream = await services.llm.get_chat_completions(context)
        assert [c.choices[0].delta.content async for c in stream] == [services.llm.closing, None]
        assert services.llm.closing
        await stream.close()
    finally:
        await services.aclose()


def test_asr_context_keeps_original_and_does_not_invent_numbers() -> None:
    from experiments.openi_latency.realtime_service import listening_hint, sales_messages

    assert not listening_hint(["我住山西。"])
    assert not listening_hint(["我们拿了金牌。"])
    assert "京牌" in listening_hint(["北京买车能上金牌吗"])
    assert not listening_hint(["北京买车能上金牌吗"], confirm=True)
    assert "三系曜夜版" in listening_hint(["三西药业板有现车吗"], confirm=True)
    assert "范围" in listening_hint(["续航7800"], confirm=True)
    assert "连读" in listening_hint(["续航五百公里", "人家都7800了"])
    settings, _ = configuration()
    settings.conversation.mode = "sales"
    history = [
        {"role": "system", "content": "本次通话指令"},
        {"role": "user", "content": "三系还是五系"},
        {"role": "system", "content": "被打断的内容"},
        {"role": "user", "content": "山西。"},
    ]
    projected = sales_messages(history, settings)
    assert [m["role"] for m in projected] == ["system", "user", "user"]
    assert "山西可能指三系" in projected[0]["content"]
    assert projected[-1]["content"] == "山西。"
    assert history[0]["content"] == "本次通话指令"
