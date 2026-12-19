"""仅在 OpenI 中准备隔离的 Qwen3-TTS 环境和镜像权重。"""

from __future__ import annotations

import json
import os
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

if __package__:
    from .prepare_omni import download_asset
    from .prepare_worker import download_environment, image_python, image_requirements
else:
    from prepare_omni import download_asset
    from prepare_worker import download_environment, image_python, image_requirements


def prepare(root: Path, config: dict[str, Any], *, entry: str | None = None) -> None:
    selected = image_python(config)
    print('OPENI_EVENT:{"type":"status","phase":"preparing_qwen3_weights"}', flush=True)
    model = Path(config["qwen3_model_directory"])
    deadline = time.monotonic() + config["asset_prepare_timeout_seconds"]
    with ThreadPoolExecutor(max_workers=2) as pool:
        jobs = [
            pool.submit(
                download_asset,
                model,
                asset,
                config["asset_sources"],
                deadline,
                request_timeout=config["asset_request_timeout_seconds"],
                chunk_bytes=config["asset_download_chunk_bytes"],
                progress_interval=15,
            )
            for asset in config["qwen3_assets"]
        ]
        for job in jobs:
            job.result()
    environment = Path(config["worker_environment"])
    subprocess.run([selected, "-m", "venv", "--system-site-packages", str(environment)], check=True)
    python = environment / "bin/python"
    requirements = root / "requirements-qwen3-image.run.lock"
    requirements.write_text(image_requirements((root / "requirements-qwen3-tts.lock").read_text()))
    print('OPENI_EVENT:{"type":"status","phase":"installing_qwen3_dependencies"}', flush=True)
    subprocess.run(
        [str(python), "-m", "pip", "install", "--index-url", config["pip_index_url"], "uv==0.13.8"],
        check=True,
        timeout=config["dependency_prepare_timeout_seconds"],
        env=download_environment(),
    )
    subprocess.run(
        [
            str(environment / "bin/uv"),
            "pip",
            "install",
            "--python",
            str(python),
            "--index-url",
            config["pip_index_url"],
            "--no-deps",
            "-r",
            str(requirements),
        ],
        check=True,
        timeout=config["dependency_prepare_timeout_seconds"],
        env=download_environment(),
    )
    if config.get("serve_models") and config.get("service_llm_fla"):
        # 可选的纯 Python Triton 算子包，禁止替换共用的镜像 Torch 和 CUDA。
        try:
            subprocess.run(
                [
                    str(environment / "bin/uv"),
                    "pip",
                    "install",
                    "--python",
                    str(python),
                    "--index-url",
                    config["pip_index_url"],
                    "--no-deps",
                    "--only-binary",
                    ":all:",
                    "--require-hashes",
                    "-r",
                    str(root / "requirements-fla.lock"),
                ],
                check=True,
                timeout=config["asset_request_timeout_seconds"],
                env=download_environment(),
            )
        except subprocess.SubprocessError:
            print("Optional FLA unavailable, retaining native attention", flush=True)
    if config.get("serve_realtime", False):
        subprocess.run(
            [
                str(environment / "bin/uv"),
                "pip",
                "install",
                "--python",
                str(python),
                "--index-url",
                config["pip_index_url"],
                "--no-deps",
                "-r",
                str(root / "requirements-realtime.lock"),
            ],
            check=True,
            timeout=config["dependency_prepare_timeout_seconds"],
            env=download_environment(),
        )
        os.environ["PYTHONPATH"] = str(root / "app_src")
        # 在加载模型前检查整条业务链路的导入，及早暴露镜像 Python 差异。
        subprocess.run(
            [str(python), "-c", "from realtime_service import attach_realtime"],
            cwd=root,
            check=True,
            timeout=60,
        )
    os.environ.update(
        HF_HUB_OFFLINE="1",
        TRANSFORMERS_OFFLINE="1",
        OMP_NUM_THREADS="4",
        TOKENIZERS_PARALLELISM="false",
    )
    if entry is None:
        if config.get("serve_models", False):
            entry = "hybrid_api.py"
        elif config.get("model_backend") == "hybrid_qwen3":
            entry = "worker.py"
        else:
            entry = "qwen3_worker.py"
    os.execv(str(python), [str(python), "-u", str(root / entry)])


if __name__ == "__main__":
    folder = Path(__file__).resolve().parent
    prepare(folder, json.loads((folder / "settings.run.json").read_text()))
