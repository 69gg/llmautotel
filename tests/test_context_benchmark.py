from __future__ import annotations

import asyncio
import io
import json
import queue
import struct
import subprocess
import sys
import threading
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from pipecat.audio.vad.silero import SileroVADAnalyzer
from pipecat.audio.vad.vad_analyzer import VADParams

import llmautotel.voice as voice_module
from experiments.openi_latency import context_benchmark, gpu_concurrency
from experiments.openi_latency.context_benchmark import (
    VoxProcess,
    history_messages,
    loopback_service,
)
from experiments.openi_latency.gpu_concurrency import Case, sales_sample
from experiments.openi_latency.hybrid_api import ModelAPI
from llmautotel.benchmark import measure_sample, pcm_rms
from llmautotel.models import AppSettings


def test_loopback_imports_without_aiortc() -> None:
    subprocess.run(
        [sys.executable, "-c", (
            "import sys; sys.modules['aiortc'] = None; "
            "from llmautotel.benchmark import measure_sample; "
            "from llmautotel.remote_voice import RemoteVoiceSession; "
            "from experiments.openi_latency.realtime_service import attach_realtime"
        )],
        check=True,
        timeout=30,
        capture_output=True,
    )


def test_context_history_preserves_alternating_roles_and_current_question_is_separate() -> None:
    history = history_messages({"history": [["旧问题", "旧回答"]]}, 2)
    assert [message["role"] for message in history] == ["user", "assistant"] * 2
    assert [message["content"] for message in history] == ["旧问题", "旧回答"] * 2


def test_cancelled_vox_segment_drains_pcm_before_next_request() -> None:
    worker = VoxProcess.__new__(VoxProcess)
    stdin = io.StringIO()
    worker.process = SimpleNamespace(stdin=stdin, poll=lambda: None)
    worker.events = queue.Queue()
    worker.receive_timeout = 0.1
    for item in ("pcm:AAA=", "pcm:AQA=", "done", "pcm:AgA=", "done"):
        worker.events.put(item)
    previous = worker.speech("previous")
    assert next(previous) == b"\0\0"
    previous.close()
    assert list(worker.speech("new")) == [b"\2\0"]
    assert [json.loads(line) for line in stdin.getvalue().splitlines()] == [
        {"text": "previous"}, {"cancel": True}, {"text": "new"}
    ]


def test_vox_component_serializes_requests_to_existing_worker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []
    closed: list[bool] = []

    class Worker:
        def __init__(self, config: dict[str, Any]) -> None:
            assert config["vox_inference_timesteps"] == 10

        def speech(self, text: str) -> Iterator[bytes]:
            calls.append(text)
            yield b"\xb8\x0b" * 480

        def close(self) -> None:
            closed.append(True)

    configs = {
        "tts-concurrency.run.json": {"voxcpm15": {"name": "VoxCPM"}},
        "settings.context-benchmark.json": {"vox_inference_timesteps": 10},
    }
    monkeypatch.setattr(gpu_concurrency, "read", configs.__getitem__)
    monkeypatch.setattr(context_benchmark, "VoxProcess", Worker)
    cuda = SimpleNamespace(
        synchronize=lambda: None,
        reset_peak_memory_stats=lambda: None,
        max_memory_allocated=lambda: 0,
        max_memory_reserved=lambda: 0,
    )
    output = io.StringIO()
    gpu_concurrency.tts(
        output, {"warmup_requests": 1, "concurrency": [2], "requests_per_level": 2},
        SimpleNamespace(cuda=cuda), [Case(0, "第一句"), Case(1, "第二句")], "voxcpm15",
    )
    rows = [json.loads(line) for line in output.getvalue().splitlines()]
    assert sorted(calls) == ["第一句", "第一句", "第二句"]
    assert closed == [True]
    assert next(row for row in rows if row["kind"] == "candidate")["transport"] == "local_pipe"
    assert next(row for row in rows if row["kind"] == "summary")["successful"] == 2


async def test_loopback_uses_production_relay_and_playback(monkeypatch: pytest.MonkeyPatch) -> None:
    class FixtureVAD(SileroVADAnalyzer):
        def __init__(self, *, params: VADParams) -> None:
            params.min_volume = 0
            super().__init__(params=params)

        def voice_confidence(self, buffer: bytes) -> float:
            return float(pcm_rms(buffer) > 300)

    pcm = (3000).to_bytes(2, "little")
    requests: list[str] = []

    class Backend:
        def transcribe(self, audio: bytes, stop: threading.Event) -> Iterator[str]:
            assert len(audio) >= 16000
            requests.append("asr")
            yield "多少钱？"

        def chat(self, body: dict[str, Any], stop: threading.Event) -> Iterator[dict[str, Any]]:
            assert "99元" in body["messages"][0]["content"]
            assert "多少钱" in body["messages"][-1]["content"]
            requests.append("llm")
            yield {"content": "订阅每个月只需九十九元。"}
            yield {"_finish": "stop"}

        def speech(self, text: str, stop: threading.Event) -> Iterator[bytes]:
            requests.append(text)
            yield b"\0\0" * 480
            yield pcm * 4800

    config = json.loads(Path("experiments/openi_latency/settings.service.json").read_text())
    settings = AppSettings.model_validate({
        "conversation": {"mode": "sales"},
        "sales": {"opening": "您好。", "product_info": "每月99元。"},
        "asr": {"model": config["asr_model"]},
        "llm": {"model": config["llm_model"]},
        "tts": {"model": config["service_tts_model"], "voice": config["service_voice"]},
        "voice": {"vad_stop_seconds": 0.1},
    })
    monkeypatch.setattr(voice_module, "SileroVADAnalyzer", FixtureVAD)
    async with loopback_service(settings, config, Backend()) as client:
        result = await measure_sample(
            client, pcm * 16000, sequence=1, threshold=300, timeout=8, input_sample_rate=16000
        )

    assert settings.voice.pipeline == "local"
    assert requests == ["您好。", "asr", "llm", "订阅每个月只需九十九元。"]
    assert result.user_text == "多少钱？"
    assert result.assistant_text == "订阅每个月只需九十九元。"
    assert result.opening_effective_audio_ms is not None
    assert result.server_latency is not None
    assert result.reply_playback_complete_ms is not None
    assert result.reply_playback_complete_ms - result.effective_audio_ms >= 190


async def test_parallel_sales_samples_keep_each_session_trace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class FixtureVAD(SileroVADAnalyzer):
        def __init__(self, *, params: VADParams) -> None:
            params.min_volume = 0
            super().__init__(params=params)

        def voice_confidence(self, buffer: bytes) -> float:
            return float(pcm_rms(buffer) > 300)

    channels = {3000: "想了解产品价格。", 5000: "我想了解产品功能。"}

    class Backend(ModelAPI):
        def transcribe(self, audio: bytes, stop: threading.Event) -> Iterator[str]:
            peak = max(sample for (sample,) in struct.iter_unpack("<h", audio))
            yield channels[peak]

        def chat(self, body: dict[str, Any], stop: threading.Event) -> Iterator[dict[str, Any]]:
            yield {"content": f"收到，{body['messages'][-1]['content']}"}
            yield {"_finish": "stop"}

        def speech(self, text: str, stop: threading.Event) -> Iterator[bytes]:
            yield b"\xb8\x0b" * 4800

    def case(index: int, amplitude: int, question: str) -> Case:
        return Case(index, question, amplitude.to_bytes(2, "little") * 12000)

    settings = AppSettings()
    settings.conversation.mode = "sales"
    settings.sales.opening = "您好，欢迎咨询。"
    settings.voice.vad_stop_seconds = 0.1
    bench = {"history": [], "signal_threshold": 300, "sample_timeout_seconds": 10}
    api = Backend(SimpleNamespace(sample_rate=24000), {})
    monkeypatch.setattr(voice_module, "SileroVADAnalyzer", FixtureVAD)
    rows = await asyncio.gather(*(
        sales_sample(api, None, case(index, value, question), settings, bench, index)
        for index, (value, question) in enumerate(channels.items(), 1)
    ))

    for row, question in zip(rows, channels.values(), strict=True):
        assert row["ok"], row
        assert row["user_text"] == question
        assert row["exact_match"] is True
        assert row["assistant_text"] == f"收到，{question}"
        assert row["trace"]["generated_text"] == row["assistant_text"]
        phases = [segment["phase"] for segment in row["trace"]["tts_segments"]]
        assert phases == ["opening", "reply"]
