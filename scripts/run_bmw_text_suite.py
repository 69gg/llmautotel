"""用清洗后的客户转写，按当前电话 SOP 逐句请求文本模型并记录回复。

火山 Seed 实时接口只在收到音频后开口，提交文字客户轮次不会生成回复。
本脚本把同一套电话 SOP 系统提示词交给线上文本模型，模拟「转写文本进入模型」这一步。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sqlite3
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]


def load_key(database: Path) -> tuple[str, str, str]:
    body = json.loads(sqlite3.connect(database).execute("select body from settings where id=1").fetchone()[0])
    llm = body["llm"]
    key = (llm.get("api_key") or "").strip()
    if not key:
        raise SystemExit("文本模型密钥为空")
    return key, llm.get("base_url") or "https://api.deepseek.com", llm.get("model") or "deepseek-flash"


def messages_for(prompt: str, opening: str, history: list[tuple[str, str]], customer: str) -> list[dict[str, str]]:
    messages = [{"role": "system", "content": prompt}]
    if opening.strip():
        messages.append({"role": "assistant", "content": opening.strip()})
    for role, text in history:
        messages.append({"role": role, "content": text})
    messages.append({"role": "user", "content": customer})
    return messages


async def complete(client: httpx.AsyncClient, url: str, model: str, messages: list[dict[str, str]]) -> str:
    payload = {"model": model, "messages": messages, "stream": False, "reasoning_effort": "low"}
    response = await client.post(url, json=payload)
    if response.status_code == 400 and "reasoning_effort" in response.text:
        payload.pop("reasoning_effort")
        response = await client.post(url, json=payload)
    response.raise_for_status()
    data = response.json()
    content = data["choices"][0]["message"].get("content") or ""
    return content.strip()


async def run_case(
    client: httpx.AsyncClient,
    url: str,
    model: str,
    prompt: str,
    opening: str,
    case: dict,
    semaphore: asyncio.Semaphore,
    write_lock: asyncio.Lock,
    out_path: Path,
) -> dict:
    async with semaphore:
        history: list[tuple[str, str]] = []
        turns = []
        for index, customer in enumerate(case["customer_lines"], start=1):
            try:
                reply = await complete(
                    client,
                    url,
                    model,
                    messages_for(prompt, opening, history, customer),
                )
                error = ""
            except Exception as exc:
                reply = ""
                error = f"{type(exc).__name__}: {exc}"[:300]
            turns.append({"index": index, "customer": customer, "reply": reply, "error": error})
            history.append(("user", customer))
            if reply:
                history.append(("assistant", reply))
            print(f"{case['id']}.{index} {'ERR' if error else 'OK'}", flush=True)
        result = {
            "id": case["id"],
            "title": case["title"],
            "category": case["category"],
            "standard": case["standard"],
            "turns": turns,
        }
        async with write_lock:
            with out_path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(result, ensure_ascii=False) + "\n")
        return result


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--cases", type=Path, default=ROOT / "tests" / "fixtures" / "sales" / "bmw-text-cases.json")
    parser.add_argument("--prompt", type=Path, required=True)
    parser.add_argument("--opening", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--database", type=Path, default=None)
    parser.add_argument("--concurrency", type=int, default=4)
    args = parser.parse_args()
    if args.database is None:
        raise SystemExit("需要 --database 指向线上配置库，脚本自行读取密钥，不接受命令行密钥")
    key, base_url, model = load_key(args.database)
    url = base_url.rstrip("/") + "/chat/completions"
    prompt = args.prompt.read_text(encoding="utf-8")
    opening = args.opening.read_text(encoding="utf-8")
    cases = json.loads(args.cases.read_text(encoding="utf-8"))["cases"]
    done: set[str] = set()
    if args.out.exists():
        for line in args.out.read_text(encoding="utf-8").splitlines():
            if line.strip():
                done.add(json.loads(line)["id"])
    cases = [case for case in cases if case["id"] not in done]
    semaphore = asyncio.Semaphore(args.concurrency)
    write_lock = asyncio.Lock()
    async with httpx.AsyncClient(
        timeout=90,
        headers={"Authorization": f"Bearer {key}"},
    ) as client:
        results = await asyncio.gather(
            *[
                run_case(client, url, model, prompt, opening, case, semaphore, write_lock, args.out)
                for case in cases
            ]
        )
    failed = sum(1 for case in results for turn in case["turns"] if turn["error"])
    print(f"cases={len(results)} failed_turns={failed} model={model}")


if __name__ == "__main__":
    asyncio.run(main())
