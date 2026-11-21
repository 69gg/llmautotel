"""OpenI 训练任务入口。复用生产环境准备，测试完即退出。"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
from pathlib import Path

if __package__:
    from .prepare_hybrid import prepare
    from .tts_autotest import prepare_voxcpm
else:
    from prepare_hybrid import prepare
    from tts_autotest import prepare_voxcpm


def main() -> None:
    root = Path(__file__).resolve().parent
    os.chdir(root)
    config = json.loads((root / "settings.run.json").read_text())
    benchmark = json.loads((root / "settings.context-benchmark.json").read_text())
    environment = Path(benchmark["vox_worker_environment"])
    prepare_voxcpm(root, environment)
    print("CONTEXT_PHASE:downloading_vox_weights", flush=True)
    subprocess.run(
        [
            str(environment / "bin/python"), "-u", "-c",
            "import sys; from modelscope import snapshot_download; "
            "snapshot_download(sys.argv[1], revision=sys.argv[3], local_dir=sys.argv[2])",
            benchmark["vox_repository"], benchmark["vox_model_directory"],
            benchmark["vox_revision"],
        ],
        check=True,
        timeout=config["asset_prepare_timeout_seconds"],
        env=os.environ | {"HF_HUB_DOWNLOAD_TIMEOUT": "600", "HF_HUB_ETAG_TIMEOUT": "120"},
    )
    weights = Path(benchmark["vox_model_directory"]) / "model.safetensors"
    with weights.open("rb") as model:
        if hashlib.file_digest(model, "sha256").hexdigest() != benchmark["vox_weights_sha256"]:
            raise RuntimeError("voxcpm_weights_do_not_match_manifest")
    subprocess.run(
        ["tar", "-xzf", "cosyvoice-source.tar.gz", benchmark["reference_member"]],
        check=True,
        timeout=30,
    )
    prepare(root, config, entry="context_benchmark.py")


if __name__ == "__main__":
    main()
