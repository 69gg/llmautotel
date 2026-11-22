"""Run the one-GPU benchmark phases as isolated OpenI subprocesses."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import traceback
from collections.abc import Callable
from pathlib import Path

from gpu_concurrency import Json, emit, read
from prepare_worker import download_environment, image_python, prepare_source

ROOT = Path(__file__).resolve().parent


def download_model(python: Path, repository: str, cache: Path, timeout: int) -> str:
    command = (
        "import sys; from modelscope import snapshot_download; "
        "print('WEIGHTS:'+snapshot_download(sys.argv[1], cache_dir=sys.argv[2]), flush=True)"
    )
    result = subprocess.run(
        [str(python), "-u", "-c", command, repository, str(cache)],
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
        env=download_environment(),
    )
    print(result.stdout[-3500:], flush=True)
    if result.returncode:
        raise RuntimeError(result.stderr[-1200:])
    return next(
        row.removeprefix("WEIGHTS:")
        for row in result.stdout.splitlines()
        if row.startswith("WEIGHTS:")
    )


def phase_entry(phase: str, matrix: Json, config: Json) -> None:
    if phase in {"core", "sales_qwen", "sales_vox"}:
        from prepare_hybrid import prepare

        prepare(ROOT, config, entry="gpu_concurrency.py")
    elif phase == "omni":
        from prepare_omni import prepare

        prepare(ROOT, read(matrix["omni"]), entry="gpu_concurrency.py")
    else:
        raise ValueError("invalid_preparation_phase")


def main() -> None:
    os.chdir(ROOT)
    config = read("settings.run.json")
    matrix = read("settings.gpu-concurrency.json")
    if len(sys.argv) == 2:
        phase_entry(sys.argv[1], matrix, config)
        return
    selected = Path(image_python(config))
    if Path(sys.executable) != selected:
        os.execv(str(selected), [str(selected), "-u", str(Path(__file__).resolve())])

    from c2net.context import prepare, upload_output
    from context_benchmark import prepare_vox_weights
    from tts_autotest import prepare_cached_environment, prepare_voxcpm

    context = prepare()
    output = Path(context.output_path)
    output.mkdir(parents=True, exist_ok=True)
    pretrain = Path(context.pretrain_model_path)
    tts = read("settings.compare.json")
    bench = read("settings.context-benchmark.json")
    runtime = dict(
        os.environ,
        PYTHONPATH=os.pathsep.join(
            str(path)
            for path in [
                ROOT / "app_src",
                ROOT / "CosyVoice",
                ROOT / "CosyVoice/third_party/Matcha-TTS",
            ]
        ),
        TORCH_FORCE_NO_WEIGHTS_ONLY_LOAD="1",
        TOKENIZERS_PARALLELISM="false",
        VOICE_GPU_OUTPUT=str(output),
    )
    reference = str(ROOT / bench["reference_member"])
    candidates = {
        "cosyvoice3": {
            "name": tts["tts_model"],
            "model_path": str(pretrain / tts["mounted_models"]["tts"]),
            "reference_audio": reference,
            "reference_text": tts["prompt_text"],
            "poll_interval_seconds": 0.005,
            "fp16": True,
            "load_vllm": False,
        },
        "voxcpm15": {
            "name": "VoxCPM-1.5-compiled",
            "model_path": bench["vox_model_directory"],
            "reference_audio": reference,
            "reference_text": bench["reference_text"],
            "inference_timesteps": bench["vox_inference_timesteps"],
            "optimize": True,
        },
    }
    (ROOT / "tts-concurrency.run.json").write_text(json.dumps(candidates))
    tts_env = Path(bench["vox_worker_environment"])
    asr_env = Path(config["asr_worker_environment"])
    qwen_env = Path(config["worker_environment"])
    paths: dict[str, str] = {}

    def legacy_model(phase: str, python: Path) -> None:
        role = phase.removeprefix("legacy_")
        repository = read(matrix[phase])[f"{role}_model"]
        paths[phase] = download_model(
            asr_env / "bin/python",
            repository,
            Path("/tmp") / matrix["runtime_directory"],
            matrix["download_timeout_seconds"],
        )
        (ROOT / "legacy-paths.run.json").write_text(json.dumps(paths))
        launch(phase, python, "gpu_concurrency.py")

    def launch(phase: str, python: Path, script: str, *args: str) -> None:
        subprocess.run(
            [str(python), "-u", str(ROOT / script), *args],
            cwd=ROOT,
            check=True,
            env=runtime | {"VOICE_GPU_PHASE": phase},
            timeout=matrix["phase_timeout_seconds"],
        )

    def cosy() -> None:
        prepare_cached_environment(ROOT, tts_env, "requirements-worker.lock")
        launch("cosyvoice3", tts_env / "bin/python", "gpu_concurrency.py")

    def prepare_vox() -> None:
        prepare_voxcpm(ROOT, tts_env)
        prepare_vox_weights(
            config | {"asset_prepare_timeout_seconds": matrix["download_timeout_seconds"]}, bench
        )

    def vox() -> None:
        prepare_vox()
        launch("voxcpm15", tts_env / "bin/python", "gpu_concurrency.py")

    def sales(phase: str) -> None:
        if phase == "sales_vox":
            prepare_vox()
        launch(phase, selected, "gpu_concurrency_start.py", phase)

    phases: dict[str, Callable[[], None]] = {
        "core": lambda: launch("core", selected, "gpu_concurrency_start.py", "core"),
        "cosyvoice3": cosy,
        "omni": lambda: launch("omni", selected, "gpu_concurrency_start.py", "omni"),
        "voxcpm15": vox,
        "legacy_asr": lambda: legacy_model("legacy_asr", asr_env / "bin/python"),
        "legacy_llm": lambda: legacy_model("legacy_llm", qwen_env / "bin/python"),
        "sales_qwen": lambda: sales("sales_qwen"),
        "sales_vox": lambda: sales("sales_vox"),
    }
    selected_phases = matrix.get("phases", list(phases))
    if not selected_phases or len(set(selected_phases)) != len(selected_phases):
        raise ValueError("select_unique_benchmark_phases")
    runs = {phase: phases[phase] for phase in selected_phases}
    prepare_source(ROOT, tts)
    try:
        with (output / "manifest.jsonl").open("x", buffering=1, encoding="utf-8") as log:
            for phase, run in runs.items():
                emit(log, "phase_start", phase=phase)
                try:
                    run()
                except Exception as error:
                    traceback.print_exc()
                    emit(
                        log,
                        "phase_end",
                        phase=phase,
                        ok=False,
                        error=type(error).__name__,
                        detail=str(error)[:500],
                    )
                else:
                    emit(log, "phase_end", phase=phase, ok=True)
    finally:
        upload_output()


if __name__ == "__main__":
    main()
