"""VoxCPM 1.5 的常驻推理进程。基准和实时服务共用音色缓存和 24 kHz 流。"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import queue
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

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
    if warmup := config.get("warmup_text"):
        if not sum(len(chunk) for chunk in model.generate(warmup)):
            raise RuntimeError("voxcpm_empty_warmup")
    # 仅主线程加载并使用编译模型，读线程可在生成中途响应取消。
    requests: queue.Queue[str | None] = queue.Queue()

    def read() -> None:
        for line in sys.stdin:
            command = json.loads(line)
            if command.get("cancel"):
                model.cancel.set()
            else:
                model.cancel.clear()
                requests.put(command["text"])
        model.cancel.set()
        requests.put(None)

    threading.Thread(target=read, daemon=True).start()
    print("VOX:ready", flush=True)
    logged_error = False
    while (text := requests.get()) is not None:
        try:
            for pcm in model.generate(text):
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
            [str(Path(config["vox_worker_environment"]) / "bin/python"), "-u", __file__],
            cwd=ROOT,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
        )
        threading.Thread(target=self.read_stdout, daemon=True).start()
        try:
            self.send(config)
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

    def send(self, message: dict[str, Any]) -> None:
        assert self.process.stdin is not None
        self.process.stdin.write(json.dumps(message) + "\n")
        self.process.stdin.flush()

    def speech(self, text: str) -> Iterator[bytes]:
        self.send({"text": text})
        deadline = time.monotonic() + self.receive_timeout
        event = ""
        try:
            while (event := self.receive(deadline - time.monotonic())).startswith("pcm:"):
                yield base64.b64decode(event.removeprefix("pcm:"), validate=True)
            if event != "done":
                raise RuntimeError(event)
        finally:
            # 取消并清空剩余 PCM 后才允许下一句进入。
            if event.startswith("pcm:") and self.process.poll() is None:
                self.send({"cancel": True})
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


class VoxService:
    """可选的同卡语音模型。预热完成前，模型目录只公布已就绪的引擎。"""

    def __init__(self, config: dict[str, Any], reference: str) -> None:
        self.config = config
        self.options = config.get("service_vox", {})
        self.reference = self.options.get("reference_text") or reference
        self.worker: VoxProcess | None = None
        self.state = "disabled"
        self.lock = threading.Lock()
        self.closed = threading.Event()

    def start(self) -> None:
        if self.options and self.state == "disabled":
            self.state = "preparing"
            threading.Thread(target=self._prepare, daemon=True).start()

    def _prepare(self) -> None:
        try:
            if __package__:
                from .tts_autotest import prepare_voxcpm
            else:
                from tts_autotest import prepare_voxcpm
            if not self.reference.strip():
                raise ValueError("missing_voice_reference_text")
            options = self.options | {
                "reference_member": self.config["qwen3_reference_audio"],
                "reference_text": self.reference,
                "warmup_text": self.config["qwen3_warmup_text"],
            }
            prepare_voxcpm(ROOT, Path(options["vox_worker_environment"]))
            if self.closed.is_set():
                return
            self.state = "weights"
            prepare_vox_weights(self.config, options)
            if self.closed.is_set():
                return
            self.state = "warming"
            worker = VoxProcess(options)
            with self.lock:
                if self.closed.is_set():
                    worker.close()
                    return
                self.worker = worker
                self.state = "ready"
        except Exception as exc:
            self.state = f"failed:{self.state}:{type(exc).__name__}"
            logging.exception("VoxCPM 启动失败，保留基础语音模型")

    @property
    def model(self) -> str | None:
        if self.worker is not None and self.worker.process.poll() is None:
            return self.options["vox_repository"]
        return None

    def close(self) -> None:
        self.closed.set()
        with self.lock:
            self.state = "closed"
            if self.worker is not None:
                self.worker.close()
                self.worker = None


if __name__ == "__main__":
    vox_worker(json.loads(sys.stdin.readline()))
