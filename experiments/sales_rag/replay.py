"""同一份客户录音按场景回放到 Seed 与启智浏览器协议，不写入正式通话表。"""

from __future__ import annotations

import argparse
import asyncio
import base64
import hashlib
import json
import os
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import date
from pathlib import Path
from time import monotonic
from typing import Any
from urllib.parse import urlsplit
from uuid import uuid4

from websockets.asyncio.client import ClientConnection, connect

from llmautotel.benchmark import pcm_rms, read_settings
from llmautotel.lead import LeadInfo, fallback_opening
from llmautotel.models import AppSettings
from llmautotel.openi import OpenIVoice
from llmautotel.remote_voice import remote_snapshot
from llmautotel.seed_realtime import ASR, MODEL, SeedRealtimeSession
from llmautotel.voice import VoiceCallbacks, realtime_prompt

Record = dict[str, Any]
FRAME = SeedRealtimeSession.packet_bytes
IDLE_SECONDS = 12


def encode(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def digest(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


def read_cases(path: Path) -> list[Record]:
    rows: list[Record] = json.loads(path.read_text())["cases"]
    seen: set[str] = set()
    for row in rows:
        key = row["id"]
        if not re.fullmatch(r"[a-zA-Z0-9_-]+", key) or key in seen:
            raise ValueError("场景编号无效或重复")
        seen.add(key)
        if not row["customer_lines"] or any(not t.strip() for t in row["customer_lines"]):
            raise ValueError(f"{key} 缺少客户台词")
    return rows


async def ignore(*args: object) -> None:
    pass


@asynccontextmanager
async def session(
    target: str, settings: AppSettings, profile: OpenIVoice, instructions: str
) -> AsyncIterator[ClientConnection]:
    if target == "seed":
        adapter = SeedRealtimeSession(None, settings, VoiceCallbacks(ignore, ignore, ignore))
        socket = await adapter.connect_provider()
        try:
            await socket.send(
                encode(
                    {
                        "type": "speech_text_buffer.commit",
                        "text": settings.active_conversation.opening,
                    }
                )
            )
            yield socket
        finally:
            await socket.close()
        return

    url = urlsplit(profile.base_url)
    if url.scheme != "https" or not url.hostname or url.username:
        raise ValueError("启智入口必须使用 HTTPS")
    origin = f"https://{url.netloc}"
    headers = {"Authorization": "Bearer " + profile.api_key.get_secret_value()}
    async with connect(
        f"wss://{url.netloc}{url.path.rstrip('/')}/browser",
        additional_headers=headers,
        proxy=None,
        compression=None,
        close_timeout=2,
    ) as control:
        await control.send(encode({"origin": origin}))
        ticket = json.loads(await asyncio.wait_for(control.recv(), 12))["ticket"]
        async with connect(
            f"wss://{url.netloc}/ui/voice",
            origin=origin,
            proxy=None,
            compression=None,
            close_timeout=2,
        ) as socket:
            await socket.send(encode({"ticket": ticket}))
            if json.loads(await asyncio.wait_for(control.recv(), 12))["type"] != "join":
                raise RuntimeError("join")
            snapshot = remote_snapshot(profile.apply(settings))
            await control.send(
                encode(
                    {
                        "type": "start",
                        "settings": snapshot,
                        "instructions": instructions,
                        "call_id": uuid4().hex,
                    }
                )
            )
            yield socket


async def stream(socket: ClientConnection, target: str, pcm: bytes, turn: Record) -> None:
    data = bytes(FRAME * 10) + pcm
    start = monotonic()
    offset = 0
    while True:
        await asyncio.sleep(max(0, start + (offset // FRAME + 1) * 0.02 - monotonic()))
        block = data[offset : offset + FRAME].ljust(FRAME, b"\0")
        if offset < len(data) <= offset + FRAME:
            turn["stop"] = monotonic()
        if target == "seed":
            await socket.send(
                encode(
                    {
                        "type": "input_audio_buffer.append",
                        "audio": base64.b64encode(block).decode("ascii"),
                    }
                )
            )
        else:
            await socket.send(block)
        offset += FRAME


async def read_reply(socket: ClientConnection, turn: Record) -> None:
    async for raw in socket:
        if isinstance(raw, bytes):
            audio = raw[4:]
        else:
            event = json.loads(raw)
            kind = event["type"]
            if kind in {"error", "ended", "session.closed"}:
                raise RuntimeError(kind)
            if kind == "drain":
                await socket.send(encode({**event, "type": "played"}))
            elif kind == "transcript":
                row = event["entry"]
                if row["role"] == "user":
                    turn["asr"].append(row["text"])
                elif row["interrupted"]:
                    turn["interruptions"] += 1
                else:
                    turn["reply"] = row["text"]
                    return
            elif kind == ASR + ".completed":
                turn["asr"].append(event.get("transcript") or event.get("text") or "")
            elif kind == "response.output_text.delta":
                turn["reply"] += event.get("delta", "")
            elif kind == "response.output_text.done" and event.get("text"):
                turn["reply"] = event["text"]
            elif kind == "response.canceled":
                turn["interruptions"] += 1
                turn["reply"] = ""
            elif kind == "response.output_audio.done":
                return
            if kind != "response.output_audio.delta":
                continue
            audio = base64.b64decode(event.get("delta") or event["audio"], validate=True)
        turn["audio_bytes"] += len(audio)
        if "first" not in turn and pcm_rms(audio) >= 100:
            turn["first"] = monotonic()
    raise ConnectionError("closed")


async def play(socket: ClientConnection, target: str, pcm: bytes, turn: Record) -> None:
    turn.update(asr=[], reply="", audio_bytes=0, interruptions=0)
    task = asyncio.create_task(stream(socket, target, pcm, turn)) if pcm else None
    reply = asyncio.create_task(read_reply(socket, turn))
    try:
        async with asyncio.timeout(45 + len(pcm) / 32000):
            if task:
                finished, _ = await asyncio.wait(
                    (reply, task),
                    timeout=IDLE_SECONDS + 0.2 + len(pcm) / 32000,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if task in finished:
                    await task
                if not finished and not (turn["reply"] or turn["audio_bytes"] or turn["asr"]):
                    # 没有触发有效回合时，保留原会话，让后续录音有机会继续。
                    turn["error"] = "no_reply"
                    return
            await reply
        if pcm and "stop" not in turn:
            turn["error"] = "early_response"
            while "stop" not in turn:
                if task and task.done():
                    await task
                await asyncio.sleep(0.02)
        if "first" not in turn:
            turn["error"] = "silent"
    finally:
        jobs = [reply, task] if task else [reply]
        for job in jobs:
            job.cancel()
        await asyncio.gather(*jobs, return_exceptions=True)
        first, stop = turn.pop("first", None), turn.pop("stop", None)
        if first and stop:
            turn["first_ms"] = round((first - stop) * 1000)


async def run_target(
    target: str,
    rows: list[Record],
    args: argparse.Namespace,
    settings: AppSettings,
    profile: OpenIVoice,
    instructions: str,
) -> None:
    output = args.run / f"{target}.jsonl"
    done = (
        {json.loads(s)["id"] for s in output.read_text().splitlines()} if output.exists() else set()
    )
    for row in rows:
        identity = row["id"]
        if identity in done:
            continue
        for attempt in range(3):
            result: Record = {"id": identity, "turns": [], "opening": {}, "attempt": attempt + 1}
            try:
                async with session(target, settings, profile, instructions) as socket:
                    await play(socket, target, b"", result["opening"])
                    if result["opening"].get("error"):
                        raise RuntimeError("opening")
                    for pos, text in enumerate(row["customer_lines"], 1):
                        pcm = (args.run / "pcm" / f"{identity}-{pos}.pcm").read_bytes()
                        turn: Record = {"customer": text, "sha256": digest(pcm)}
                        result["turns"].append(turn)
                        await play(socket, target, pcm, turn)
                break
            except Exception as exc:
                result["error"] = type(exc).__name__
                print("retry", target, identity, len(result["turns"]), result["error"], flush=True)
                with (args.run / "attempts.jsonl").open("a") as f:
                    print(encode({"target": target, **result}), file=f)
                if attempt < 2:
                    await asyncio.sleep(2 + 3 * attempt)
        with output.open("a") as f:
            print(encode(result), file=f)
        print(target, identity, len(result["turns"]), result.get("error", "ok"), flush=True)
        if result.get("error") and not result["turns"]:
            raise RuntimeError("连续三次无法开场，已暂停该链路")
        await asyncio.sleep(0.35)


async def main(args: argparse.Namespace) -> None:
    os.umask(0o077)
    settings = read_settings(args.data)
    profile = OpenIVoice.model_validate_json((args.data / "openi.json").read_bytes())
    settings.voice.pipeline = "seed_realtime"
    settings.voice.vad_stop_seconds = args.vad_stop
    settings.voice.ambient_noise_enabled = False
    settings.voice.gender_detection_enabled = False
    settings.voice.playback_speed = 1.0
    settings._knowledge_date = date.fromisoformat(args.day)
    settings.lead = None
    active = settings.active_conversation
    active.opening = active.opening.strip() or fallback_opening(settings, LeadInfo())
    instructions = realtime_prompt(settings)
    rows = read_cases(args.run / "cases.json")
    files = [
        args.run / "pcm" / f"{row['id']}-{i}.pcm"
        for row in rows
        for i in range(1, len(row["customer_lines"]) + 1)
    ]
    if not all(p.is_file() and p.stat().st_size and p.stat().st_size % 2 == 0 for p in files):
        raise ValueError("缺少客户音频")
    info = {
        "seed": MODEL,
        "gpu": [profile.asr_model, profile.llm_model, profile.service_tts_model],
        "day": args.day,
        "opening": active.opening,
        "prompt": digest(instructions.encode()),
        "cases": digest(encode(rows).encode()),
        "audio": [digest(p.read_bytes()) for p in files],
        "voice": remote_snapshot(settings)["voice"],
    }
    manifest = args.run / "manifest.json"
    if manifest.exists() and json.loads(manifest.read_text()) != info:
        raise ValueError("配置或录音已变化，请使用独立结果目录")
    if not manifest.exists():
        if any((args.run / f"{name}.jsonl").exists() for name in ("gpu", "seed")):
            raise ValueError("存在历史结果但缺少配置清单，请使用独立结果目录")
        manifest.write_text(encode(info))
    targets = ("gpu", "seed") if args.target == "both" else (args.target,)
    results = await asyncio.gather(
        *(
            run_target(t, rows[: args.limit], args, settings, profile, instructions)
            for t in targets
        ),
        return_exceptions=True,
    )
    for result in results:
        if isinstance(result, BaseException):
            raise result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run", type=Path)
    parser.add_argument("--data", type=Path, required=True)
    parser.add_argument("--day", default=date.today().isoformat())
    parser.add_argument("--target", choices=("gpu", "seed", "both"), default="both")
    parser.add_argument("--limit", type=int)
    parser.add_argument("--vad-stop", type=float, default=0.5)
    asyncio.run(main(parser.parse_args()))
