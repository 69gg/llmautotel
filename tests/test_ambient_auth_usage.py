from __future__ import annotations

import base64
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import numpy as np
from fastapi.testclient import TestClient
from pipecat.frames.frames import EndFrame, MetricsFrame, TTSAudioRawFrame
from pipecat.metrics.metrics import LLMTokenUsage, LLMUsageMetricsData
from pipecat.processors.frame_processor import FrameDirection

from llmautotel.ambient import (
    AmbientNoiseGenerator,
    AmbientNoiseMixer,
    AmbientNoiseProcessor,
    attach_continuous_ambience,
    load_hall_ambience,
    synthesize_office_ambience,
)
from llmautotel.config import RuntimeConfig
from llmautotel.main import create_app
from llmautotel.models import AppSettings, CallRecord, TokenUsage, parse_usage_payload
from llmautotel.seed_realtime import SeedRealtimeSession
from llmautotel.store import Store
from llmautotel.voice import VoiceCallbacks, _UsageCapture


def _make_runtime(tmp_path: Path) -> RuntimeConfig:
    dist = tmp_path / "dist"
    dist.mkdir()
    (dist / "index.html").write_text("<html></html>", encoding="utf-8")
    return RuntimeConfig(
        host="127.0.0.1",
        port=8765,
        data_dir=tmp_path / "data",
        frontend_dir=dist,
        connection_timeout_seconds=30,
    )


def test_synthesize_office_ambience_and_mix() -> None:
    hall = load_hall_ambience(24000)
    assert hall.dtype == np.float32
    assert len(hall) >= 24000 * 150
    hall_rms = float(np.sqrt(np.mean(hall * hall)))
    assert 0.95 <= hall_rms <= 1.05
    # 远场交谈均衡：高频（>2kHz）占比极低，避免经 WebRTC 回声泄露触发误打断
    fft = np.abs(np.fft.rfft(hall[:240000]))
    freqs = np.fft.rfftfreq(240000, 1.0 / 24000)
    high_ratio = float(np.sum(fft[freqs >= 2000] ** 2) / (np.sum(fft**2) + 1e-12))
    assert high_ratio < 0.05

    loop = synthesize_office_ambience(24000)
    assert loop.dtype == np.float32
    assert len(loop) == 24000 * 12
    rms = float(np.sqrt(np.mean(loop * loop)))
    assert 0.95 <= rms <= 1.05

    silence = b"\x00\x00" * 4800
    gen = AmbientNoiseGenerator(enabled=True, level=0.014)
    mixed = gen.mix(silence, sample_rate=24000)
    assert len(mixed) == len(silence)
    samples = np.frombuffer(mixed, dtype=np.int16).astype(np.float64)
    mixed_rms = float(np.sqrt(np.mean(samples * samples)))
    assert 150.0 <= mixed_rms <= 1200.0

    disabled = AmbientNoiseGenerator(enabled=False, level=0.014)
    assert disabled.mix(silence, sample_rate=24000) == silence

    assert AppSettings().voice.ambient_noise_level == 0.014


async def test_continuous_webrtc_track_ambience() -> None:
    from pipecat.transports.smallwebrtc.transport import RawAudioTrack

    track = RawAudioTrack(sample_rate=24000, auto_silence=True)

    class FakeClient:
        def __init__(self) -> None:
            self._audio_output_track: RawAudioTrack | None = None

        async def _handle_client_connected(self) -> None:
            self._audio_output_track = track

    class FakeTransport:
        def __init__(self) -> None:
            self._client = FakeClient()

    transport = FakeTransport()
    attach_continuous_ambience(transport, enabled=True, level=0.015)
    await transport._client._handle_client_connected()
    # 即使没有 TTS 音频（队列为空），连续 5 帧 10ms 输出都应包含非零底噪
    for _ in range(5):
        frame = await track.recv()
        arr = frame.to_ndarray()
        assert arr.shape == (1, 240)
        assert int(np.max(np.abs(arr))) > 0


async def test_ambient_mixer_and_processor() -> None:
    mixer = AmbientNoiseMixer(enabled=True, level=0.02)
    await mixer.start(16000)
    mixed = await mixer.mix(b"\x00\x00" * 320)
    assert mixed != b"\x00\x00" * 320

    processor = AmbientNoiseProcessor(enabled=True, level=0.02)
    pushed: list[Any] = []

    async def capture(frame: Any, direction: FrameDirection = FrameDirection.DOWNSTREAM) -> None:
        pushed.append(frame)

    processor.push_frame = capture  # type: ignore[method-assign]
    frame = TTSAudioRawFrame(b"\x00\x00" * 320, 16000, 1)
    await processor.process_frame(frame, FrameDirection.DOWNSTREAM)
    assert isinstance(pushed[0], TTSAudioRawFrame)
    assert pushed[0].audio != b"\x00\x00" * 320


async def test_usage_capture_and_seed_realtime_usage() -> None:
    captured: list[TokenUsage] = []

    async def on_usage(usage: TokenUsage) -> None:
        captured.append(usage)

    processor = _UsageCapture(on_usage)
    pushed: list[Any] = []

    async def capture(frame: Any, direction: FrameDirection = FrameDirection.DOWNSTREAM) -> None:
        pushed.append(frame)

    processor.push_frame = capture  # type: ignore[method-assign]
    metric = LLMUsageMetricsData(
        processor="llm",
        value=LLMTokenUsage(prompt_tokens=120, completion_tokens=45, total_tokens=165),
    )
    await processor.process_frame(MetricsFrame(data=[metric]), FrameDirection.DOWNSTREAM)
    await processor.process_frame(EndFrame(), FrameDirection.DOWNSTREAM)
    assert len(captured) == 1
    assert captured[0] == TokenUsage(prompt_tokens=120, completion_tokens=45, total_tokens=165)
    assert isinstance(pushed[0], MetricsFrame)

    assert parse_usage_payload({"input_tokens": 30, "output_tokens": 12}) == TokenUsage(
        prompt_tokens=30, completion_tokens=12, total_tokens=42
    )

    seed_usage: list[TokenUsage] = []

    async def noop_state(state: str) -> None:
        return None

    async def noop_msg(role: str, text: str, interrupted: bool, ts: str) -> None:
        return None

    async def noop_err(message: str) -> None:
        return None

    async def on_seed_usage(usage: TokenUsage) -> None:
        seed_usage.append(usage)

    session = SeedRealtimeSession(
        None,
        AppSettings(),
        VoiceCallbacks(noop_state, noop_msg, noop_err, on_usage=on_seed_usage),
    )
    await session.handle_event(
        {
            "type": "response.done",
            "response": {"usage": {"input_tokens": 80, "output_tokens": 25, "total_tokens": 105}},
        }
    )
    session.record_audio_usage(input_bytes=32000, output_bytes=96000)
    await session.flush_audio_usage()
    assert seed_usage == [
        TokenUsage(prompt_tokens=80, completion_tokens=25, total_tokens=105),
        TokenUsage(audio_input_seconds=1.0, audio_output_seconds=2.0),
    ]


async def test_account_resolution_call_attribution_and_shared_usage_api(tmp_path: Path) -> None:
    runtime = _make_runtime(tmp_path)
    store = Store(runtime.data_dir)
    settings = AppSettings.model_validate(
        {
            "conversation": {"mode": "sales"},
            "voice": {"pipeline": "seed_realtime"},
            "sales": {"goal": "演示回访", "product_info": "旗舰车型介绍"},
        }
    )
    await store.save_settings(settings)

    t0 = datetime(2026, 12, 6, 10, 0, 0, tzinfo=UTC)
    await store.save_call(
        CallRecord(
            id="c-1",
            started_at=t0.isoformat(),
            ended_at=(t0 + timedelta(seconds=90)).isoformat(),
            status="ended",
            account="llmautotel",
            settings=settings.public(),
            usage=TokenUsage(prompt_tokens=100, completion_tokens=40, total_tokens=140),
        )
    )
    await store.save_call(
        CallRecord(
            id="c-2",
            started_at=(t0 + timedelta(minutes=5)).isoformat(),
            ended_at=(t0 + timedelta(minutes=5, seconds=30)).isoformat(),
            status="ended",
            account="showcase",
            settings=settings.public(),
            usage=TokenUsage(audio_input_seconds=4.5, audio_output_seconds=8.0),
        )
    )

    app = create_app(runtime)
    with TestClient(app) as client:
        assert client.get("/api/me").json() == {"username": "llmautotel"}
        assert client.get("/api/me", headers={"X-Auth-User": "showcase"}).json() == {
            "username": "showcase"
        }
        basic = base64.b64encode(b"showcase:secret").decode("ascii")
        assert (
            client.get("/api/me", headers={"Authorization": f"Basic {basic}"}).json()
            == {"username": "showcase"}
        )

        # 两个账号均可查看全账号汇总统计
        for headers in ({"X-Auth-User": "llmautotel"}, {"X-Auth-User": "showcase"}):
            res = client.get("/api/usage", headers=headers)
            assert res.status_code == 200
            data = res.json()
            assert data["totals"]["call_count"] == 2
            assert data["totals"]["total_duration_seconds"] == 120.0
            assert data["totals"]["total_tokens"] == 140
            assert data["totals"]["billable_minutes"] == 1
            assert data["totals"]["audio_input_seconds"] == 4.5
            assert data["totals"]["audio_output_seconds"] == 8.0
            by_name = {item["account"]: item for item in data["accounts"]}
            assert by_name["llmautotel"]["total_tokens"] == 140
            assert by_name["llmautotel"]["total_duration_seconds"] == 90.0
            assert by_name["showcase"]["total_tokens"] == 0
            assert by_name["showcase"]["billable_minutes"] == 1
            assert by_name["showcase"]["duration_call_count"] == 1
            assert by_name["showcase"]["total_duration_seconds"] == 30.0

        # 演示账号发起的通话记录归属到 showcase，且权限与主账号一致
        started = client.post("/api/calls", headers={"X-Auth-User": "showcase"})
        assert started.status_code == 201
        call_id = started.json()["call"]["id"]
        assert started.json()["call"]["account"] == "showcase"
        ended = client.post(
            f"/api/calls/{call_id}/end",
            headers={"X-Auth-User": "showcase"},
            json={"reason": "user_hangup"},
        )
        assert ended.status_code == 200
        assert ended.json()["account"] == "showcase"

        summary = client.get("/api/usage", headers={"X-Auth-User": "llmautotel"}).json()
        assert summary["totals"]["call_count"] == 3
        assert any(
            c["id"] == call_id and c["account"] == "showcase" for c in summary["recent_calls"]
        )
