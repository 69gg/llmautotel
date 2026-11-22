"""Measure staged requests on one GPU with the current single-replica schedulers."""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
import os
import socket
import statistics
import threading
import time
from collections.abc import Callable, Iterable, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, TextIO

if __package__:
    from .protocol import PlaybackClock
else:
    from protocol import PlaybackClock

if TYPE_CHECKING:
    from llmautotel.models import AppSettings

    from .context_benchmark import VoxProcess
    from .hybrid_api import ModelAPI

ROOT = Path(__file__).resolve().parent
Json = dict[str, Any]
Work = Callable[["Case", float, float], Json]


def read(name: str) -> Json:
    return json.loads((ROOT / name).read_text())


def emit(output: TextIO, kind: str, **data: Any) -> None:
    line = json.dumps({"kind": kind, **data}, ensure_ascii=False, allow_nan=False)
    print("GPU_BENCHMARK:" + line, flush=True)
    print(line, file=output, flush=True)


def ms(seconds: float) -> float:
    return round(seconds * 1000, 3)


@dataclass(frozen=True)
class Case:
    index: int
    text: str
    pcm: bytes = b""
    history: int = 0

    def identity(self) -> Json:
        return {
            "case": self.index,
            "text": self.text,
            "history_pairs": self.history,
            "input_audio_ms": ms(len(self.pcm) / 32000),
            "input_pcm_sha256": hashlib.sha256(self.pcm).hexdigest() if self.pcm else None,
        }


def run_wave(
    work: Work, cases: Sequence[Case], gate: Any, pool: ThreadPoolExecutor
) -> tuple[list[Json], float]:
    started = 0.0

    def release() -> None:
        nonlocal started
        started = time.perf_counter()

    barrier = threading.Barrier(len(cases), action=release)

    def run(case: Case) -> Json:
        barrier.wait(timeout=10)
        with gate:
            admitted = time.perf_counter()
            try:
                result = work(case, started, admitted)
                result.setdefault("ok", True)
            except Exception as error:
                result = {"ok": False, "error": type(error).__name__, "detail": str(error)[:450]}
            done = time.perf_counter()
        return {
            **case.identity(),
            **result,
            "queue_ms": ms(admitted - started),
            "service_ms": ms(done - admitted),
            "request_ms": ms(done - started),
        }

    futures = [pool.submit(run, case) for case in cases]
    rows = [future.result() for future in futures]
    return rows, max(row["request_ms"] for row in rows)


def percentiles(values: Sequence[float]) -> list[float] | None:
    if not values:
        return None
    ordered = sorted(values)
    return [round(statistics.median(ordered), 3), ordered[math.ceil(0.95 * len(ordered)) - 1]]


def run_candidate(
    output: TextIO,
    config: Json,
    torch: Any,
    name: str,
    stage: str,
    cases: Sequence[Case],
    work: Work,
    **metadata: Any,
) -> None:
    sizes: list[int] = config["concurrency"]
    count: int = config["requests_per_level"]
    gate = threading.Lock()
    common = {"model": name, "stage": stage}
    with ThreadPoolExecutor(max_workers=max(sizes)) as pool:
        for index in range(config["warmup_requests"]):
            warmup, _ = run_wave(work, [cases[index % len(cases)]], gate, pool)
            emit(output, "warmup", **common, repeat=index + 1, **warmup[0])
        emit(output, "candidate", **common, scheduler="one_replica_serial_admission", **metadata)
        for width in sizes:
            if count % width or count % len(cases):
                raise ValueError("sample_count_must_cover_equal_case_counts_and_complete_waves")
            results: list[Json] = []
            duration = 0.0
            torch.cuda.synchronize()
            torch.cuda.reset_peak_memory_stats()
            for offset in range(0, count, width):
                workload = [cases[(index + offset) % len(cases)] for index in range(width)]
                rows, wall = run_wave(work, workload, gate, pool)
                for lane, row in enumerate(rows):
                    emit(
                        output,
                        "sample",
                        **common,
                        concurrency=width,
                        wave=offset // width + 1,
                        lane=lane,
                        **row,
                    )
                results.extend(rows)
                duration += wall
            successful = [row for row in results if row["ok"]]
            stats = {
                key: percentiles([r[key] for r in successful if r.get(key) is not None])
                for key in (
                    "primary_ms",
                    "model_first_ms",
                    "queue_ms",
                    "request_ms",
                    "service_ms",
                    "first_text_ms",
                    "first_pcm_ms",
                    "effective_audio_ms",
                    "after_stop_complete_ms",
                    "playback_gap_ms",
                )
            }
            emit(
                output,
                "summary",
                **common,
                concurrency=width,
                attempted=len(results),
                successful=len(successful),
                stats=stats,
                wall_ms=round(duration, 3),
                successful_requests_per_second=round(1000 * len(successful) / duration, 4),
                process_peak_cuda_allocated_bytes=torch.cuda.max_memory_allocated(),
                process_peak_cuda_reserved_bytes=torch.cuda.max_memory_reserved(),
            )


def normalize(text: str) -> str:
    return "".join(c for c in text if c.isalnum())


def asr_result(case: Case, started: float, text: str, **data: Any) -> Json:
    if not text.strip():
        raise ValueError("missing_asr_text")
    return {
        "primary_ms": ms(time.perf_counter() - started),
        "transcript": text,
        "exact_match": normalize(text) == normalize(case.text),
        **data,
    }


def audio_result(chunks: Iterable[bytes], started: float, admitted: float) -> Json:
    clock = PlaybackClock()
    size = count = 0
    first = None
    try:
        for pcm in chunks:
            if pcm:
                now = time.perf_counter()
                first = first or now
                clock.feed(pcm, 24000, now)
                count += 1
                size += len(pcm)
    finally:
        close = getattr(chunks, "close", None)
        if close:
            close()
    if first is None or clock.first_signal_at is None:
        raise ValueError("missing_effective_audio")
    return {
        "primary_ms": ms(clock.first_signal_at - started),
        "model_first_ms": ms(clock.first_signal_at - admitted),
        "first_pcm_ms": ms(first - started),
        "effective_audio_ms": ms(clock.first_signal_at - started),
        "playback_gap_ms": ms(clock.starvation_seconds),
        "playback_gap_count": clock.starvation_events,
        "audio_ms": ms(size / 48000),
        "chunks": count,
    }


def text_work(api: Any, bench: Json) -> Work:
    from context_benchmark import history_messages

    def work(case: Case, started: float, admitted: float) -> Json:
        messages = [
            {"role": "system", "content": bench["product"] + "\n" + bench["instructions"]},
            *history_messages(bench, case.history),
            {"role": "user", "content": case.text},
        ]
        parts: list[str] = []
        first = None
        for event in api.chat({"messages": messages}, threading.Event()):
            if piece := event.get("content"):
                first = first or time.perf_counter()
                parts.append(piece)
        if first is None:
            raise ValueError("missing_llm_text")
        return {
            "primary_ms": ms(first - started),
            "model_first_ms": ms(first - admitted),
            "first_text_ms": ms(first - started),
            "answer": "".join(parts),
        }

    return work


def core(output: TextIO, matrix: Json, torch: Any, audio: list[Case], texts: list[Case]) -> None:
    from hybrid_api import ModelAPI
    from hybrid_worker import HybridModels

    config = read("settings.run.json")
    bench = read("settings.context-benchmark.json")
    config["qwen3_reference_audio"] = str(ROOT / bench["reference_member"])
    models = HybridModels(config)
    api = ModelAPI(models, config)

    def recognize(case: Case, started: float, admitted: float) -> Json:
        result = asr_result(case, started, "".join(api.transcribe(case.pcm, threading.Event())))
        return result | {"model_first_ms": ms(time.perf_counter() - admitted)}

    run_candidate(
        output, matrix, torch, config["asr_model"], "asr", audio, recognize, runtime=models.manifest
    )
    llm_cases = [
        Case(case.index, case.text, history=h) for h in bench["history_pairs"] for case in audio
    ]
    run_candidate(
        output, matrix, torch, config["llm_model"], "llm", llm_cases, text_work(api, bench)
    )
    for chunk in matrix["tts_chunks"]:
        config["tts_chunk_size"] = chunk

        def speak(case: Case, started: float, admitted: float) -> Json:
            return audio_result(api.speech(case.text, threading.Event()), started, admitted)

        run_candidate(output, matrix, torch, f"Qwen3-TTS-0.6B-Graph{chunk}", "tts", texts, speak)
    models.asr.process.terminate()
    models.asr.process.wait(timeout=10)


def tts(output: TextIO, matrix: Json, torch: Any, texts: list[Case], engine: str) -> None:
    config = read("tts-concurrency.run.json")[engine]
    with ExitStack() as resources:
        if engine == "voxcpm15":
            if __package__:
                from .context_benchmark import VoxProcess
            else:
                from context_benchmark import VoxProcess

            worker = VoxProcess(read("settings.context-benchmark.json"))
            resources.callback(worker.close)
            generate = worker.speech
            transport = "local_pipe"
        else:
            from tts_candidates import CandidatePCM

            generate = CandidatePCM(engine, config).generate
            transport = "in_process"

        def speak(case: Case, started: float, admitted: float) -> Json:
            return audio_result(generate(case.text), started, admitted)

        run_candidate(
            output, matrix, torch, config["name"], "tts", texts, speak,
            options=config, transport=transport,
        )


def omni(output: TextIO, matrix: Json, torch: Any, audio: list[Case]) -> None:
    from omni_optimizations import OptimizedMiniCPMModels

    config = read(matrix["omni"])
    model = OptimizedMiniCPMModels(config)

    def spoken(case: Case, started: float, admitted: float) -> Json:
        model.cancel.clear()
        model.asr.reset()
        model.generation += 1
        stopped = started + len(case.pcm) / 32000
        for offset in range(0, len(case.pcm), 640):
            end = min(offset + 640, len(case.pcm))
            time.sleep(max(0, started + end / 32000 - time.perf_counter()))
            model.asr.feed(case.pcm[offset:end])
        stop_confirmed = stopped + config["endpoint_wait_ms"] / 1000
        time.sleep(max(0, stop_confirmed - time.perf_counter()))
        model.asr.feed(b"", final=True)
        parts: list[str] = []

        def output_pcm() -> Iterable[bytes]:
            for pcm, part in model.generate():
                parts.append(part)
                yield pcm

        result = audio_result(output_pcm(), stopped, max(admitted, stopped))
        return result | {
            "after_stop_complete_ms": ms(time.perf_counter() - stopped),
            "answer": "".join(parts),
            "input_audio_buffered_ms": ms(min(admitted - started, stopped - started)),
            "input_prefill_ms": ms(model.asr.compute_seconds),
            "endpoint_wait_ms": config["endpoint_wait_ms"],
        }

    for name in matrix["omni_variants"]:
        options = model.select_variant(name)
        run_candidate(
            output,
            matrix,
            torch,
            f"MiniCPM-o-4.5-{name}",
            "omni",
            audio,
            spoken,
            options=options,
            runtime=model.manifest,
        )


def legacy(output: TextIO, matrix: Json, torch: Any, audio: list[Case], phase: str) -> None:
    config = read(matrix[phase])
    path = json.loads((ROOT / "legacy-paths.run.json").read_text())[phase]
    role = phase.removeprefix("legacy_")
    name = config[f"{role}_model"]
    if role == "asr":
        import numpy
        from funasr import AutoModel
        from worker import ASRStream

        model = AutoModel(model=path, device="cuda:0", disable_update=True, disable_pbar=True)

        def recognize(case: Case, started: float, admitted: float) -> Json:
            stream = ASRStream(model, config["asr_chunk"], numpy)
            result = asr_result(case, started, stream.feed(case.pcm, final=True))
            return result | {"model_first_ms": ms(time.perf_counter() - admitted)}

        run_candidate(
            output, matrix, torch, name, "asr", audio, recognize, input="complete_pcm_at_admission"
        )
    else:
        from types import SimpleNamespace

        from hybrid_api import ModelAPI
        from transformers import AutoModelForCausalLM, AutoTokenizer

        bench = read("settings.context-benchmark.json")
        api_config = read("settings.run.json")
        models = SimpleNamespace(
            torch=torch,
            tokenizer=AutoTokenizer.from_pretrained(path, local_files_only=True),
            llm=AutoModelForCausalLM.from_pretrained(
                path,
                dtype=torch.bfloat16,
                attn_implementation="sdpa",
                local_files_only=True,
            )
            .to("cuda:0")
            .eval(),
        )
        cases = [
            Case(case.index, case.text, history=h) for h in bench["history_pairs"] for case in audio
        ]
        run_candidate(
            output,
            matrix,
            torch,
            name,
            "llm",
            cases,
            text_work(ModelAPI(models, api_config), bench),
        )


async def sales_sample(
    api: ModelAPI,
    vox: VoxProcess | None,
    case: Case,
    settings: AppSettings,
    bench: Json,
    sequence: int,
) -> Json:
    from llmautotel.benchmark import measure_sample

    if __package__:
        from .context_benchmark import MeasuredBackend, history_messages
        from .realtime_service import local_services
    else:
        from context_benchmark import MeasuredBackend, history_messages
        from realtime_service import local_services

    backend = MeasuredBackend(
        api, vox, history_messages(bench, case.history), bench["signal_threshold"]
    )
    started = time.perf_counter()
    row = case.identity() | {"sequence": sequence}
    try:
        result = await measure_sample(
            settings,
            case.pcm,
            sequence=sequence,
            threshold=bench["signal_threshold"],
            timeout=bench["sample_timeout_seconds"],
            input_sample_rate=16000,
            services_factory=lambda current: local_services(current, backend),
        )
    except Exception as error:
        row.update(ok=False, error=type(error).__name__, detail=str(error)[:450])
    else:
        row.update(
            ok=True,
            exact_match=normalize(result.user_text) == normalize(case.text),
            **asdict(result),
        )
    trace = backend.trace.copy()
    trace.pop("llm_started", None)
    return row | {"session_ms": ms(time.perf_counter() - started), "trace": trace}


async def sales(
    output: TextIO, matrix: Json, torch: Any, audio: list[Case], phase: str,
) -> None:
    from context_benchmark import VoxProcess, benchmark_settings
    from hybrid_api import ModelAPI
    from hybrid_worker import HybridModels

    bench = read("settings.context-benchmark.json")
    config = read("settings.run.json") | {
        "endpoint_wait_ms": matrix["sales_endpoint_wait_ms"],
        "qwen3_reference_audio": str(ROOT / bench["reference_member"]),
    }
    settings = benchmark_settings(config, bench)
    cases = [
        Case(case.index, case.text, case.pcm, history)
        for history in bench["history_pairs"]
        for case in audio
    ]
    count, widths = matrix["requests_per_level"], matrix["concurrency"]
    if count % len(cases) or any(count % width for width in widths):
        raise ValueError("sample_count_must_cover_equal_case_counts_and_complete_waves")
    models = HybridModels(config)
    api = ModelAPI(models, config)
    vox = None
    try:
        is_vox = phase == "sales_vox"
        if is_vox:
            vox = VoxProcess(bench)
        suffix = "VoxCPM-1.5-compiled" if is_vox else f"Qwen3-TTS-Graph{config['tts_chunk_size']}"
        common = {"model": f"SenseVoiceSmall + Qwen3-1.7B + {suffix}", "stage": "sales"}
        emit(
            output, "candidate", **common, scheduler="concurrent_sessions_shared_stage_locks",
            vad_stop_ms=config["endpoint_wait_ms"], runtime=models.manifest,
        )
        for index in range(matrix["warmup_requests"]):
            row = await sales_sample(api, vox, audio[index % len(audio)], settings, bench, index)
            emit(output, "warmup", **common, repeat=index + 1, **row)
        for width in widths:
            rows: list[Json] = []
            duration = 0.0
            torch.cuda.synchronize()
            torch.cuda.reset_peak_memory_stats()
            for offset in range(0, count, width):
                started = time.perf_counter()
                wave = await asyncio.gather(*(
                    sales_sample(api, vox, cases[i % len(cases)], settings, bench, i + 1)
                    for i in range(offset, offset + width)
                ))
                duration += time.perf_counter() - started
                for lane, row in enumerate(wave):
                    emit(
                        output, "sample", **common, concurrency=width,
                        wave=offset // width + 1, lane=lane, **row,
                    )
                rows.extend(wave)
            successful = [row for row in rows if row["ok"]]
            emit(
                output, "summary", **common, concurrency=width, attempted=count,
                successful=len(successful),
                exact_asr=sum(row["exact_match"] for row in successful),
                within_target=sum(row["within_target"] for row in successful),
                stats={
                    key: percentiles([row[key] for row in successful if row[key] is not None])
                    for key in (
                        "effective_audio_ms", "opening_effective_audio_ms",
                        "reply_playback_complete_ms", "starvation_ms", "session_ms",
                    )
                },
                wall_ms=ms(duration),
                successful_requests_per_second=round(len(successful) / duration, 4),
                process_peak_cuda_allocated_bytes=torch.cuda.max_memory_allocated(),
                process_peak_cuda_reserved_bytes=torch.cuda.max_memory_reserved(),
            )
    finally:
        if vox is not None:
            vox.close()
        if models.asr.process.poll() is None:
            models.asr.process.terminate()
            models.asr.process.wait(timeout=10)


def main() -> None:
    import torch

    torch.set_num_threads(4)
    if torch.cuda.device_count() != 1:
        raise RuntimeError("exactly_one_cuda_device_required")
    torch.ones(1, device="cuda").sum().item()
    phase = os.environ["VOICE_GPU_PHASE"]
    matrix = read("settings.gpu-concurrency.json")
    bench = read("settings.context-benchmark.json")
    audio = [
        Case(index, text, (ROOT / "concurrency-fixtures" / f"question-{index}.pcm").read_bytes())
        for index, text in enumerate(bench["questions"])
    ]
    texts = [
        Case(index, text)
        for index, text in enumerate(read("settings.compare.json")["tts_benchmark_texts"])
    ]
    path = Path(os.environ["VOICE_GPU_OUTPUT"]) / f"{phase}.jsonl"
    with path.open("x", encoding="utf-8", buffering=1) as output:
        emit(
            output,
            "runtime",
            phase=phase,
            host=socket.gethostname(),
            timestamp_utc=datetime.now(UTC).isoformat(),
            gpu=torch.cuda.get_device_name(0),
            total_cuda_bytes=torch.cuda.get_device_properties(0).total_memory,
            torch_version=torch.__version__,
            cuda_version=torch.version.cuda,
            geography="in_process_without_socket",
        )
        if phase == "core":
            core(output, matrix, torch, audio, texts)
        elif phase.startswith("sales_"):
            asyncio.run(sales(output, matrix, torch, audio, phase))
        elif phase == "omni":
            omni(output, matrix, torch, audio)
        elif phase.startswith("legacy_"):
            legacy(output, matrix, torch, audio, phase)
        else:
            tts(output, matrix, torch, texts, phase)


if __name__ == "__main__":
    main()
