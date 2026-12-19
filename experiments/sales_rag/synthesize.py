"""将同一组客户台词合成为可重复使用的 16 kHz 单声道 PCM。"""

from __future__ import annotations

import argparse
import asyncio
from pathlib import Path

from experiments.sales_rag.benchmark import question_audio
from experiments.sales_rag.replay import read_cases


async def prepare(cases: Path, folder: Path, data: Path, jobs: int) -> None:
    rows = read_cases(cases)
    if jobs < 1:
        raise ValueError("合成并发数必须大于零")
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    limit = asyncio.Semaphore(jobs)
    cache: dict[str, bytes] = {}

    async def synthesize(text: str) -> None:
        async with limit:
            for attempt in range(3):
                try:
                    cache[text] = await question_audio({"question": text}, folder, data)
                    print(len(cache), len(cache[text]), flush=True)
                    return
                except Exception as exc:
                    print("TTS", type(exc).__name__, attempt + 1, flush=True)
                    await asyncio.sleep(2 ** (attempt + 1))
            raise RuntimeError("客户语音合成失败")

    lines = dict.fromkeys(text for row in rows for text in row["customer_lines"])
    await asyncio.gather(*(synthesize(text) for text in lines))
    for row in rows:
        for pos, text in enumerate(row["customer_lines"], 1):
            (folder / f"{row['id']}-{pos}.pcm").write_bytes(cache[text])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("cases", type=Path)
    parser.add_argument("folder", type=Path)
    parser.add_argument("--data", type=Path, default=Path("data"))
    parser.add_argument("--jobs", type=int, default=3)
    args = parser.parse_args()
    asyncio.run(prepare(args.cases, args.folder, args.data, args.jobs))
