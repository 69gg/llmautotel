"""OpenI 训练任务入口。复用生产环境准备，测试完即退出。"""

from __future__ import annotations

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
    subprocess.run(
        ["tar", "-xzf", "cosyvoice-source.tar.gz", benchmark["reference_member"]],
        check=True,
        timeout=30,
    )
    prepare(root, config, entry="context_benchmark.py")


if __name__ == "__main__":
    main()
