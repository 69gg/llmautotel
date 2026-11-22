"""Paired GPU voice pipeline benchmark with an in-memory media terminal."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import os
import queue
import secrets
import socket
import subprocess
import sys
import threading
import time
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, closing
from dataclasses import asdict
from importlib import import_module
from pathlib import Path
from typing import TYPE_CHECKING, Any, TextIO

if TYPE_CHECKING:
    from llmautotel.models import AppSettings

ROOT = Path(__file__).resolve().parent


def vox_worker(config: dict[str, Any]) -> None:
    from tts_candidates import CandidatePCM

    model = CandidatePCM(
        "voxcpm15",
        {
            "model_path": config["vox_model_directory"],
            "reference_audio": str(ROOT / config["reference_member"]),
            "reference_text": config["reference_text"],
            "optimize": True,
            "inference_timesteps": config["vox_inference_timesteps"],
        },
    )
    tts = model.model.tts_model
    targets = (
        tts.base_lm.forward_step, tts.residual_lm.forward_step,
        tts.feat_encoder, tts.feat_decoder.estimator,
    )
    if not all(
        hasattr(target, "_torchdynamo_orig_callable") or hasattr(target, "_orig_mod")
        for target in targets
    ):
        raise RuntimeError("voxcpm_compile_not_enabled")
    print("VOX:ready", flush=True)
    logged_error = False
    for line in sys.stdin:
        request = json.loads(line)
        try:
            for pcm in model.generate(request["text"]):
                print("VOX:pcm:" + base64.b64encode(pcm).decode(), flush=True)
            print("VOX:done", flush=True)
        except Exception as exc:
            if not logged_error:
                logging.exception("VoxCPM speech generation failed")
                logged_error = True
            print("VOX:error:" + type(exc).__name__, flush=True)


class VoxProcess:
    def __init__(self, config: dict[str, Any]) -> None:
        self.events: queue.Queue[str | None] = queue.Queue()
        self.receive_timeout = config["vox_segment_timeout_seconds"]
        self.process = subprocess.Popen(
            [str(Path(config["vox_worker_environment"]) / "bin/python"), "-u", __file__, "vox"],
            cwd=ROOT,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
        )
        threading.Thread(target=self.read_stdout, daemon=True).start()
        try:
            if self.receive(config["vox_start_timeout_seconds"]) != "ready":
                raise RuntimeError("voxcpm_start_failed")
        except BaseException:
            self.close()
            raise

    def read_stdout(self) -> None:
        assert self.process.stdout is not None
        for line in self.process.stdout:
            if line.startswith("VOX:"):
                self.events.put(line.removeprefix("VOX:").strip())
            else:
                print(line.rstrip(), flush=True)
        self.events.put(None)

    def receive(self, timeout: float) -> str:
        try:
            event = self.events.get(timeout=max(0.0, timeout))
        except queue.Empty:
            self.close()
            raise TimeoutError("voxcpm_receive_timeout") from None
        if event is None:
            raise RuntimeError("voxcpm_process_exited")
        return event

    def speech(self, text: str) -> Iterator[bytes]:
        assert self.process.stdin is not None
        self.process.stdin.write(json.dumps({"text": text}) + "\n")
        self.process.stdin.flush()
        deadline = time.monotonic() + self.receive_timeout
        event = ""
        try:
            while (event := self.receive(deadline - time.monotonic())).startswith("pcm:"):
                yield base64.b64decode(event.removeprefix("pcm:"), validate=True)
            if event != "done":
                raise RuntimeError(event)
        finally:
            # ModelAPI holds the TTS lock until this generator leaves.
            while event.startswith("pcm:"):
                event = self.receive(deadline - time.monotonic())

    def close(self) -> None:
        if self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait()
        if self.process.stdin is not None:
            self.process.stdin.close()
        # The reader owns stdout until EOF.


def history_messages(config: dict[str, Any], pairs: int) -> list[dict[str, str]]:
    history = config["history"]
    return [
        {"role": role, "content": content}
        for index in range(pairs)
        for role, content in zip(
            ("user", "assistant"), history[index % len(history)], strict=True
        )
    ]


class MeasuredBackend:
    def __init__(
        self, base: Any, vox: VoxProcess | None, history: list[dict[str, str]], threshold: int
    ) -> None:
        self.base, self.vox, self.history = base, vox, history
        self.trace: dict[str, Any] = {"tts_segments": []}
        self.threshold = threshold
        self.chat_body: dict[str, Any] | None = None

    def transcribe(self, audio: bytes, stop: Any) -> Iterator[str]:
        started = time.perf_counter()
        for word in self.base.transcribe(audio, stop):
            self.trace["asr_request_ms"] = elapsed(started)
            yield word

    def chat(self, body: dict[str, Any], stop: Any) -> Iterator[dict[str, Any]]:
        messages = body["messages"]
        # Keep the production system prompt and latest ASR transcript in place.
        body = body | {"messages": [*messages[:-1], *self.history, messages[-1]]}
        self.chat_body = body
        started = time.perf_counter()
        self.trace["llm_started"] = started
        text: list[str] = []
        for delta in self.base.chat(body, stop):
            if piece := delta.get("content"):
                if not text:
                    self.trace["llm_first_text_ms"] = elapsed(started)
                text.append(piece)
            yield delta
        self.trace["llm_generation_ms"] = elapsed(started)
        self.trace["generated_text"] = "".join(text)

    def input_tokens(self) -> int | None:
        if self.chat_body is None:
            return None
        body = self.chat_body
        tokenizer = self.base.models.tokenizer
        prompt = tokenizer.apply_chat_template(
            body["messages"],
            tools=body.get("tools") if body.get("tool_choice") != "none" else None,
            tokenize=False,
            add_generation_prompt=True,
            enable_thinking=False,
        )
        return len(tokenizer([prompt])["input_ids"][0])

    def speech(self, text: str, stop: Any) -> Iterator[bytes]:
        from llmautotel.benchmark import pcm_rms

        if __package__:
            from .hybrid_api import acquired
        else:
            from hybrid_api import acquired

        segment: dict[str, Any] = {
            "text": text,
            "phase": "reply" if self.chat_body is not None else "opening",
        }
        self.trace["tts_segments"].append(segment)
        started = time.perf_counter()
        llm_started = self.trace.get("llm_started")
        if llm_started is not None:
            segment["request_after_llm_start_ms"] = elapsed(llm_started)
        byte_count = 0
        chunks = 0
        probe = b""
        block_bytes = self.base.models.sample_rate // 50 * 2

        def audio_stream() -> Iterator[bytes]:
            if self.vox is None:
                yield from self.base.speech(text, stop)
                return
            with acquired(self.base.locks["tts"], stop), self.base.first_audio.hold() as release:
                with closing(self.vox.speech(text)) as source:
                    for pcm in source:
                        if stop.is_set():
                            break
                        release()
                        yield pcm

        try:
            with closing(audio_stream()) as source:
                for pcm in source:
                    if not pcm:
                        continue
                    if chunks == 0:
                        segment["first_pcm_ms"] = elapsed(started)
                    if "first_effective_pcm_ms" not in segment:
                        probe += pcm
                        while len(probe) >= block_bytes:
                            frame, probe = probe[:block_bytes], probe[block_bytes:]
                            if pcm_rms(frame) >= self.threshold:
                                segment["first_effective_pcm_ms"] = elapsed(started)
                                break
                    chunks += 1
                    byte_count += len(pcm)
                    yield pcm
            segment["completed"] = not stop.is_set()
        finally:
            segment.update(
                total_ms=elapsed(started), chunks=chunks,
                audio_ms=round(byte_count * 500 / self.base.models.sample_rate, 1),
            )
            if segment["audio_ms"]:
                segment["rtf"] = round(segment["total_ms"] / segment["audio_ms"], 3)


def elapsed(start: float) -> float:
    return round((time.perf_counter() - start) * 1000, 1)


def emit(output: TextIO, kind: str, data: dict[str, Any]) -> None:
    line = json.dumps({"kind": kind, **data}, ensure_ascii=False)
    print("CONTEXT_BENCHMARK:" + line, flush=True)
    output.write(line + "\n")
    output.flush()


def prepare_vox_weights(config: dict[str, Any], bench: dict[str, Any]) -> None:
    print("CONTEXT_PHASE:downloading_vox_weights", flush=True)
    subprocess.run(
        [
            str(Path(bench["vox_worker_environment"]) / "bin/python"), "-u", "-c",
            "import sys; from modelscope import snapshot_download; "
            "snapshot_download(sys.argv[1], revision=sys.argv[3], local_dir=sys.argv[2])",
            bench["vox_repository"], bench["vox_model_directory"], bench["vox_revision"],
        ],
        check=True,
        timeout=config["asset_prepare_timeout_seconds"],
        env=os.environ | {
            "HF_HUB_OFFLINE": "0", "HF_HUB_DOWNLOAD_TIMEOUT": "600", "HF_HUB_ETAG_TIMEOUT": "120",
        },
    )
    weights = Path(bench["vox_model_directory"]) / "model.safetensors"
    with weights.open("rb") as model:
        if hashlib.file_digest(model, "sha256").hexdigest() != bench["vox_weights_sha256"]:
            raise RuntimeError("voxcpm_weights_do_not_match_manifest")


@asynccontextmanager
async def loopback_service(
    settings: AppSettings, config: dict[str, Any], backend: Any
) -> AsyncIterator[AppSettings]:
    import uvicorn
    from fastapi import FastAPI
    from pydantic import SecretStr

    if __package__:
        from .realtime_service import attach_realtime
    else:
        from realtime_service import attach_realtime

    token = secrets.token_urlsafe(32)
    app = FastAPI()
    auth_config = config | {"token_sha256": hashlib.sha256(token.encode()).hexdigest()}
    attach_realtime(app, auth_config, backend)
    host = "127.0.0.1"
    with socket.socket() as sock:
        sock.bind((host, 0))
        server = uvicorn.Server(uvicorn.Config(app, log_level="error", access_log=False))
        client = settings.model_copy(deep=True)
        client.voice.pipeline = "gpu"
        client.llm.base_url = f"http://{host}:{sock.getsockname()[1]}/v1"
        client.llm.api_key = SecretStr(token)
        task = asyncio.create_task(server.serve(sockets=[sock]))
        try:
            async with asyncio.timeout(10):
                while not server.started:
                    if task.done():
                        await task
                        raise RuntimeError("loopback_server_start_failed")
                    await asyncio.sleep(0.01)
            yield client
        finally:
            server.should_exit = True
            try:
                await asyncio.wait_for(task, 10)
            except TimeoutError:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)


def benchmark_settings(config: dict[str, Any], bench: dict[str, Any]) -> AppSettings:
    from llmautotel.models import AppSettings

    default = AppSettings()
    default.conversation.mode = bench.get("mode", "consultation")
    conversation = default.active_conversation
    conversation.product_info = bench["product"]
    conversation.instructions = bench["instructions"]
    conversation.opening = bench["opening"]
    default.voice.playback_speed = bench.get("playback_speed", default.voice.playback_speed)
    default.voice.vad_stop_seconds = config["endpoint_wait_ms"] / 1000
    default.voice.first_clause_min_chars = config["tts_clause_min_chars"]
    default.asr.model = config["asr_model"]
    default.llm.model = config["llm_model"]
    default.tts.model = config["service_tts_model"]
    default.tts.voice = config["service_voice"]
    return default


async def run(config: dict[str, Any], bench: dict[str, Any], output: TextIO) -> None:
    import numpy as np
    import torch
    from hybrid_api import ModelAPI
    from hybrid_worker import HybridModels

    from llmautotel.benchmark import measure_sample, trim_trailing_silence

    if torch.cuda.device_count() != 1:
        raise RuntimeError("benchmark_requires_one_visible_cuda_device")
    import_module("llmautotel.remote_voice")
    print("CONTEXT_PHASE:realtime_imports_ready", flush=True)
    threshold = bench["signal_threshold"]
    default = benchmark_settings(config, bench)
    print("CONTEXT_PHASE:loading_production_models", flush=True)
    config = config | {"qwen3_reference_audio": str(ROOT / bench["reference_member"])}
    models = HybridModels(config)
    vox: VoxProcess | None = None
    try:
        base = ModelAPI(models, config)
        fixture_pcm: list[bytes] = []
        for question in bench["questions"]:
            pcm = b"".join(models.synthesize(question))
            values = models.torch.from_numpy(np.frombuffer(pcm, "<i2").copy()).float() / 32768
            speech = models.torchaudio.functional.resample(values, models.sample_rate, 16000)
            audio = trim_trailing_silence(
                (speech.numpy() * 32767).astype("<i2").tobytes(), 16000, threshold
            )
            fixture_pcm.append(audio)
            list(base.transcribe(audio, models.cancel))
        print("CONTEXT_PHASE:checking_qwen_loopback", flush=True)
        preflight = MeasuredBackend(base, None, [], threshold)
        async with loopback_service(default, config, preflight) as client:
            smoke = await measure_sample(
                client, fixture_pcm[0], sequence=0, threshold=threshold,
                timeout=bench["sample_timeout_seconds"], input_sample_rate=16000,
            )
        if smoke.server_latency is None or smoke.opening_effective_audio_ms is None:
            raise RuntimeError("incomplete_qwen_loopback_preflight")
        emit(output, "preflight", asdict(smoke))
        prepare_vox_weights(config, bench)
        print("CONTEXT_PHASE:compiling_vox", flush=True)
        started = time.perf_counter()
        vox = VoxProcess(bench)
        for text in [default.active_conversation.opening, config["qwen3_warmup_text"]]:
            if not sum(map(len, vox.speech(text))):
                raise RuntimeError("silent_vox_warmup")
        emit(output, "manifest", {
            **models.manifest,
            "vox_compile_and_warmup_ms": elapsed(started),
            "vox_version": "1.5.0",
            "vox_weights_sha256": bench["vox_weights_sha256"],
            "scope": "single_gpu_production_websocket_loopback_memory_terminal",
            "visible_gpu_count": torch.cuda.device_count(),
            "gpu_vram_bytes": torch.cuda.get_device_properties(0).total_memory,
            "shared_reference_sha256": hashlib.sha256(
                (ROOT / bench["reference_member"]).read_bytes()
            ).hexdigest(),
            "fixture_source": "same_synthetic_questions_for_both_engines",
            "fixture_sample_rate": 16000,
            "fixtures_sha256": [hashlib.sha256(pcm).hexdigest() for pcm in fixture_pcm],
            "matrix": bench,
            "voice": default.voice.model_dump(mode="json") | {"pipeline": "gpu"},
            "conversation_mode": default.conversation.mode,
        })
        sequence = 0
        for repeat in range(bench["repeats"]):
            for pairs in bench["history_pairs"]:
                history = history_messages(bench, pairs)
                for index, question in enumerate(bench["questions"]):
                    engines = [("qwen3_graph4", None), ("voxcpm15_compiled", vox)]
                    if (repeat + index) % 2:
                        engines.reverse()
                    for engine, candidate in engines:
                        sequence += 1
                        backend = MeasuredBackend(base, candidate, history, threshold)
                        row = {
                            "sequence": sequence, "repeat": repeat + 1, "engine": engine,
                            "history_pairs": pairs, "question_index": index, "question": question,
                        }
                        try:
                            async with loopback_service(default, config, backend) as client:
                                sample = await measure_sample(
                                    client, fixture_pcm[index], sequence=sequence,
                                    threshold=threshold, timeout=bench["sample_timeout_seconds"],
                                    input_sample_rate=16000,
                                )
                            row.update(ok=True, **asdict(sample))
                            row["stage_metrics_complete"] = sample.server_latency is not None
                        except Exception as exc:
                            row.update(ok=False, error=type(exc).__name__, detail=str(exc)[:200])
                        trace = backend.trace
                        trace.pop("llm_started", None)
                        row["input_tokens"] = backend.input_tokens()
                        row.update(trace)
                        emit(output, "sample", row)
        emit(output, "complete", {"attempted": sequence})
    finally:
        if vox is not None:
            vox.close()
        if models.asr.process.poll() is None:
            models.asr.process.terminate()
            models.asr.process.wait(timeout=10)


def main() -> None:
    bench = json.loads((ROOT / "settings.context-benchmark.json").read_text())
    if sys.argv[1:] == ["vox"]:
        vox_worker(bench)
        return
    from loguru import logger

    logger.remove()
    logging.disable(logging.CRITICAL)
    config = json.loads((ROOT / "settings.run.json").read_text())
    from c2net.context import prepare, upload_output

    output = Path(prepare().output_path)
    output.mkdir(parents=True, exist_ok=True)
    try:
        with (output / "context-benchmark.jsonl").open("w", encoding="utf-8") as report:
            asyncio.run(run(config, bench, report))
    finally:
        print("CONTEXT_PHASE:uploading_results", flush=True)
        upload_output()


if __name__ == "__main__":
    main()
