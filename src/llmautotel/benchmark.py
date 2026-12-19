"""只读配置的真实语音链路基准；音频只在内存中，不连接电话或设备。"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import math
import sqlite3
import struct
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import date
from pathlib import Path
from statistics import median
from typing import Any

from loguru import logger
from pipecat.frames.frames import ErrorFrame, TTSAudioRawFrame

from llmautotel.lead import LeadInfo, fallback_opening
from llmautotel.models import AppSettings, TurnLatency
from llmautotel.providers import ProviderServices, create_tts_service
from llmautotel.telephony.base import MediaCallbacks
from llmautotel.telephony.transport import PhoneTransport
from llmautotel.voice import TranscriptRole, VoiceCallbacks, VoiceSession


class BenchmarkFailure(RuntimeError):
    """仅允许固定的错误代码进入基准输出。"""


def pcm_rms(audio: bytes) -> float:
    """PCM16LE 的实际幅度，零音频不构成有效首音。"""
    if len(audio) % 2:
        raise BenchmarkFailure("invalid_pcm")
    if not audio:
        return 0
    return math.sqrt(
        sum(value * value for (value,) in struct.iter_unpack("<h", audio)) / (len(audio) // 2)
    )


def trim_trailing_silence(audio: bytes, sample_rate: int, threshold: int) -> bytes:
    """保留至最后一个有效的 20 ms 块；与实时输入块保持同一计时精度。"""
    size = sample_rate // 50 * 2
    if not audio or len(audio) % 2 or size <= 0:
        raise BenchmarkFailure("invalid_question_audio")
    active_end = 0
    for offset in range(0, len(audio), size):
        if pcm_rms(audio[offset : offset + size]) >= threshold:
            active_end = offset + size
    if not active_end:
        raise BenchmarkFailure("silent_question_audio")
    return audio[:active_end].ljust(active_end, b"\0")


class SampleDriver:
    """复用电话媒体的真实排队和播放屏障，仅把线路替换成内存终端。"""

    def __init__(
        self, callbacks: MediaCallbacks, sample_rate: int, threshold: int,
        input_sample_rate: int | None = None,
    ) -> None:
        self.callbacks = callbacks
        self.sample_rate = sample_rate
        self.input_sample_rate = input_sample_rate or sample_rate
        self.threshold = threshold
        self.first_audio_at: float | None = None
        self.opening_audio_at: float | None = None
        self.armed = False
        self.audio_end = 0.0
        self.starvation_ms = 0.0
        self.starvation_events = 0

    async def start(self, number: str, call_id: str) -> None:
        await self.callbacks.on_ready()

    async def send_audio(self, audio: bytes) -> None:
        now = asyncio.get_running_loop().time()
        if self.armed and self.first_audio_at is not None and now - self.audio_end > 0.005:
            self.starvation_ms += (now - self.audio_end) * 1000
            self.starvation_events += 1
        play_at = max(now, self.audio_end)
        self.audio_end = play_at + len(audio) / (self.sample_rate * 2)
        if self.armed:
            if self.first_audio_at is None and pcm_rms(audio) >= self.threshold:
                self.first_audio_at = play_at
        elif self.opening_audio_at is None and pcm_rms(audio) >= self.threshold:
            self.opening_audio_at = play_at

    async def wait_played(self) -> None:
        await asyncio.sleep(max(0, self.audio_end - asyncio.get_running_loop().time()))

    async def flush(self) -> None:
        self.audio_end = 0

    async def hangup(self) -> None:
        pass

    async def close(self) -> None:
        pass


@dataclass
class SampleResult:
    sequence: int
    effective_audio_ms: float
    target_ms: int
    within_target: bool
    user_text: str
    assistant_text: str
    server_latency: dict[str, Any] | None
    starvation_ms: float = 0
    starvation_events: int = 0
    opening_effective_audio_ms: float | None = None
    opening_server_latency: dict[str, Any] | None = None
    reply_playback_complete_ms: float | None = None


async def synthesize_question(settings: AppSettings, question: str, threshold: int) -> bytes:
    service = create_tts_service(settings)
    chunks: list[bytes] = []
    try:
        async for frame in service.run_tts(question, "benchmark-question"):
            if isinstance(frame, ErrorFrame):
                raise BenchmarkFailure("question_synthesis_failed")
            if isinstance(frame, TTSAudioRawFrame):
                chunks.append(frame.audio)
    finally:
        await service.aclose()
    return trim_trailing_silence(b"".join(chunks), settings.tts.sample_rate, threshold)


async def measure_sample(
    settings: AppSettings,
    audio: bytes,
    *,
    sequence: int,
    threshold: int,
    timeout: float,
    services_factory: Callable[[AppSettings], ProviderServices] | None = None,
    pace_audio: bool = True,
    input_sample_rate: int | None = None,
) -> SampleResult:
    """停口至内存终端有效 PCM；包含 VAD、真实 ASR/LLM/TTS 和输出节奏。"""
    opening_done = asyncio.Event()
    reply_done = asyncio.Event()
    errors: list[str] = []
    user_texts: list[str] = []
    assistant_texts: list[str] = []
    latencies: list[TurnLatency] = []

    async def on_state(state: str) -> None:
        pass

    async def on_message(
        role: TranscriptRole, text: str, interrupted: bool, timestamp: str
    ) -> None:
        if role == "user":
            user_texts.append(text)
        elif not opening_done.is_set():
            opening_done.set()
        else:
            if not interrupted and text.strip():
                assistant_texts.append(text)
            reply_done.set()

    async def on_error(message: str) -> None:
        errors.append("pipeline_error")
        opening_done.set()
        reply_done.set()

    async def on_latency(entry: TurnLatency) -> None:
        latencies.append(entry)

    transport = PhoneTransport(
        lambda callbacks: SampleDriver(
            callbacks, settings.tts.sample_rate, threshold, input_sample_rate
        ),
        number="",
        call_id="benchmark",
        pace_audio=pace_audio,
    )
    driver = transport.driver
    assert isinstance(driver, SampleDriver)
    session = VoiceSession(
        None,
        settings.model_copy(deep=True),
        VoiceCallbacks(on_state, on_message, on_error, on_latency),
        transport=transport,
        services_factory=services_factory,
    )
    clock = asyncio.get_running_loop().time
    call_started = clock()
    task = asyncio.create_task(session.run())
    try:
        async with asyncio.timeout(timeout):
            await opening_done.wait()
            if errors:
                raise BenchmarkFailure("opening_failed")
            await driver.wait_played()
            driver.armed = True
            size = driver.input_sample_rate // 50 * 2
            speech = trim_trailing_silence(audio, driver.input_sample_rate, threshold)
            # 先送 200 ms 静音，再按实时 20 ms 采集节奏提交。
            prefix = b"\0" * (size * 10)
            payload = prefix + speech
            stopped_at: float | None = None
            start = clock()
            for offset in range(0, len(payload), size):
                due = start + (offset // size + 1) * 0.02
                await asyncio.sleep(max(0, due - clock()))
                if offset + size == len(payload):
                    stopped_at = clock()
                await driver.callbacks.on_audio(
                    payload[offset : offset + size], driver.input_sample_rate
                )
                if errors:
                    raise BenchmarkFailure("pipeline_failed")
            # 模拟麦克风继续送静音，避免按本机 VAD 阈值过早停止云端的输入流。
            silence = bytes(size)
            while not reply_done.is_set() and driver.first_audio_at is None:
                await asyncio.sleep(0.02)
                await driver.callbacks.on_audio(silence, driver.input_sample_rate)
            await reply_done.wait()
            await driver.wait_played()
            if errors:
                raise BenchmarkFailure("pipeline_failed")
            if len(user_texts) != 1 or not assistant_texts:
                raise BenchmarkFailure("incomplete_or_split_turn")
            if stopped_at is None or driver.first_audio_at is None:
                raise BenchmarkFailure("no_effective_reply_audio")
            elapsed_ms = round((driver.first_audio_at - stopped_at) * 1000, 1)
            if elapsed_ms < 0:
                raise BenchmarkFailure("reply_before_question_ended")
            replies = [entry for entry in latencies if entry.kind == "reply"]
            openings = [entry for entry in latencies if entry.kind == "opening"]
            target = settings.voice.response_target_ms
            return SampleResult(
                sequence,
                elapsed_ms,
                target,
                elapsed_ms <= target,
                user_texts[0],
                " ".join(assistant_texts),
                replies[-1].model_dump(mode="json") if replies else None,
                round(driver.starvation_ms, 1),
                driver.starvation_events,
                opening_effective_audio_ms=(
                    round((driver.opening_audio_at - call_started) * 1000, 1)
                    if driver.opening_audio_at is not None else None
                ),
                opening_server_latency=openings[-1].model_dump(mode="json") if openings else None,
                reply_playback_complete_ms=round((driver.audio_end - stopped_at) * 1000, 1),
            )
    finally:
        await session.stop("benchmark_complete")
        try:
            await asyncio.wait_for(task, 10)
        except TimeoutError:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


def read_settings(data_dir: Path) -> AppSettings:
    """不初始化或写入数据库，也不创建通话历史。"""
    database = (data_dir / "app.sqlite3").resolve()
    with sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True) as connection:
        row = connection.execute("SELECT body FROM settings WHERE id = 1").fetchone()
    if row is None:
        raise BenchmarkFailure("missing_configuration")
    return AppSettings.model_validate_json(row[0])


async def compare_pcm(settings: AppSettings, args: argparse.Namespace) -> int:
    """两条实时链路共用同一批次的业务资料和合成问句，仅输出计时与成败。"""
    from llmautotel.openi import resolve_voice_settings
    from llmautotel.seed_realtime import SeedRealtimeSession

    audio = args.compare_pcm.read_bytes()
    if audio.startswith(b"RIFF") and audio[8:12] == b"WAVE":
        raise BenchmarkFailure("requires_raw_pcm")
    rate = SeedRealtimeSession.input_rate
    trim_trailing_silence(audio, rate, args.threshold)  # 建立计费连接前检查音频。
    settings = settings.model_copy(deep=True)
    settings._knowledge_date = date.today()
    settings.lead = None
    settings.voice.ambient_noise_enabled = False
    active = settings.active_conversation
    active.opening = active.opening.strip() or fallback_opening(settings, LeadInfo())
    settings.voice.pipeline = "gpu"
    gpu = resolve_voice_settings(settings, args.data_dir)
    seed = settings.model_copy(deep=True)
    seed.voice.pipeline = "seed_realtime"
    seed.tts.sample_rate = SeedRealtimeSession.output_rate
    times: dict[str, list[float]] = {"gpu": [], "seed_realtime": []}
    target = settings.voice.response_target_ms
    for sequence in range(1, args.samples + 1):
        order = (gpu, seed) if sequence % 2 else (seed, gpu)
        for current in order:
            pipeline = current.voice.pipeline
            sample: dict[str, Any] = {"sequence": sequence, "pipeline": pipeline}
            try:
                result = await measure_sample(
                    current,
                    audio,
                    sequence=sequence,
                    threshold=args.threshold,
                    timeout=args.timeout,
                    input_sample_rate=rate,
                )
            except Exception as error:
                reason = "timeout" if isinstance(error, TimeoutError) else "sample_failed"
                if isinstance(error, BenchmarkFailure):
                    reason = str(error)
                sample.update(
                    ok=False,
                    error=reason,
                )
            else:
                times[pipeline].append(result.effective_audio_ms)
                sample.update(
                    ok=True,
                    effective_audio_ms=result.effective_audio_ms,
                    opening_effective_audio_ms=result.opening_effective_audio_ms,
                    within_target=result.within_target,
                )
            print(json.dumps({"sample": sample}), flush=True)
    summary = {
        name: {
            "successful": len(values),
            "failed": args.samples - len(values),
            "median_ms": median(values) if values else None,
            "within_target": sum(value <= target for value in values),
        }
        for name, values in times.items()
    }
    print(json.dumps({"summary": summary, "target_ms": target}), flush=True)
    if any(len(values) != args.samples for values in times.values()):
        return 2
    return 0 if all(max(values) <= target for values in times.values()) else 1


async def benchmark(args: argparse.Namespace) -> int:
    settings = read_settings(args.data_dir)
    voice = settings.voice.model_dump()
    if args.chunking is not None:
        voice["response_chunking"] = args.chunking
    if args.vad_stop is not None:
        voice["vad_stop_seconds"] = args.vad_stop
    settings.voice = type(settings.voice).model_validate(voice)
    compare = getattr(args, "compare_pcm", None) is not None
    if (
        not 1 <= args.samples <= 20
        or not 1 <= args.threshold <= 32767
        or (not compare and not args.question.strip())
        or not math.isfinite(args.timeout)
        or args.timeout <= 0
    ):
        raise BenchmarkFailure("invalid_benchmark_parameters")
    if compare:
        return await compare_pcm(settings, args)
    audio = await synthesize_question(settings, args.question, args.threshold)
    results: list[SampleResult] = []
    for sequence in range(1, args.samples + 1):
        result = await measure_sample(
            settings,
            audio,
            sequence=sequence,
            threshold=args.threshold,
            timeout=args.timeout,
        )
        results.append(result)
        print(json.dumps({"sample": asdict(result)}, ensure_ascii=False), flush=True)
    times = [result.effective_audio_ms for result in results]
    print(
        json.dumps(
            {
                "summary": {
                    "scope": "in_memory_terminal_not_browser_or_phone",
                    "semantic_check": "review_assistant_text_manually",
                    "models": {
                        stage: getattr(settings, stage).model for stage in ("asr", "llm", "tts")
                    },
                    "chunking": settings.voice.response_chunking,
                    "vad_stop_seconds": settings.voice.vad_stop_seconds,
                    "rms_threshold": args.threshold,
                    "samples": len(results),
                    "min_ms": min(times),
                    "median_ms": median(times),
                    "max_ms": max(times),
                    "within_target": sum(result.within_target for result in results),
                },
            },
            ensure_ascii=False,
        ),
        flush=True,
    )
    return 0 if all(result.within_target for result in results) else 1


def main() -> int:
    from llmautotel.config import RuntimeConfig

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, default=RuntimeConfig.from_environment().data_dir)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--question", help="合成的测试问题，不包含私人资料")
    source.add_argument(
        "--compare-pcm", type=Path, help="用 16 kHz 单声道 PCM16LE 对照两条实时链路"
    )
    parser.add_argument("--samples", type=int, default=3)
    parser.add_argument("--chunking", choices=("first_clause", "sentence"))
    parser.add_argument("--vad-stop", type=float)
    parser.add_argument("--threshold", type=int, default=300, help="有效音频块的 PCM16 RMS 下限")
    parser.add_argument("--timeout", type=float, default=90, help="每通测量的超时秒数")
    args = parser.parse_args()
    logger.remove()
    logging.disable(logging.CRITICAL)
    try:
        return asyncio.run(benchmark(args))
    except BenchmarkFailure as error:
        print(json.dumps({"error": str(error)}, ensure_ascii=False), flush=True)
        return 2
    except (Exception, KeyboardInterrupt):
        # 不输出模型异常、请求体、数据库内容或 traceback。
        print(
            json.dumps(
                {"error": "测量未完成，请检查模型配置、网络和测试参数。"}, ensure_ascii=False
            ),
            flush=True,
        )
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
