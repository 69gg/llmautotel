"""同一份客户录音按场景回放到 Seed 与启智浏览器协议，不写入正式通话表。"""

from __future__ import annotations

import argparse
import asyncio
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
from llmautotel.sales_turn import played_closing, sales_closing
from llmautotel.seed_realtime import MODEL, SeedRealtimeSession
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


def record_pcm(turn: Record, audio: bytes) -> None:
    turn["audio_bytes"] += len(audio)
    if "first" not in turn and pcm_rms(audio) >= 100:
        turn["first"] = monotonic()


class ReplaySeed(SeedRealtimeSession):
    """复用线上分包、事件过滤和挂断，仅把扬声器换成内存。"""

    turn: Record

    def __init__(self, settings: AppSettings) -> None:
        super().__init__(None, settings, VoiceCallbacks(ignore, ignore, ignore))
        self.input.push_frame = ignore

    async def push_tts_audio(self, audio: bytes, sample_rate: int) -> None:
        record_pcm(self.turn, audio)

    async def drain(self, marker: str) -> None:
        await self.played(marker, self.generation)

    async def message(self, role: str, value: str, *, interrupted: bool = False) -> None:
        await super().message(role, value, interrupted=interrupted)
        if role == "user":
            self.turn["asr"].append(value)
        elif interrupted:
            self.turn["interruptions"] += 1
        else:
            self.turn["reply"] = value

    async def read(self, turn: Record) -> None:
        self.turn = turn
        assert self.socket is not None
        async for packet in self.socket:
            event = json.loads(packet)
            if event["type"] in {"error", "session.closed"}:
                raise RuntimeError(event["type"])
            await self.handle_event(event)
            if self.reason or turn["reply"]:
                if self.reason:
                    turn["ended"] = self.reason
                return
        raise ConnectionError("closed")


@asynccontextmanager
async def consume_control(control: ClientConnection) -> AsyncIterator[None]:
    # 控制连接也接收状态和字幕副本。持续读取，避免接收队列积满后暂停处理心跳。
    async def read() -> None:
        async for _ in control:
            pass

    reader = asyncio.create_task(read())
    try:
        yield
    finally:
        reader.cancel()
        await asyncio.gather(reader, return_exceptions=True)


@asynccontextmanager
async def session(
    target: str, settings: AppSettings, profile: OpenIVoice, instructions: str
) -> AsyncIterator[ClientConnection | ReplaySeed]:
    if target == "seed":
        adapter = ReplaySeed(settings)
        adapter.socket = await adapter.connect_provider()
        try:
            await adapter.initialize(None)
            yield adapter
        finally:
            await adapter.stop()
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
            async with consume_control(control):
                yield socket


async def stream(
    socket: ClientConnection | ReplaySeed, target: str, pcm: bytes, turn: Record
) -> None:
    data = bytes(FRAME * 10) + pcm
    start = monotonic()
    offset = 0
    while True:
        await asyncio.sleep(max(0, start + (offset // FRAME + 1) * 0.02 - monotonic()))
        block = data[offset : offset + FRAME].ljust(FRAME, b"\0")
        if offset < len(data) <= offset + FRAME:
            turn["stop"] = monotonic()
        if isinstance(socket, ReplaySeed):
            await socket.send_audio(block)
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
            continue
        record_pcm(turn, audio)
    raise ConnectionError("closed")


async def play(
    socket: ClientConnection | ReplaySeed, target: str, pcm: bytes, turn: Record
) -> None:
    turn.update(asr=[], reply="", audio_bytes=0, interruptions=0)
    task = asyncio.create_task(stream(socket, target, pcm, turn)) if pcm else None
    reply = asyncio.create_task(
        socket.read(turn) if isinstance(socket, ReplaySeed) else read_reply(socket, turn)
    )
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
                    heard: list[str] = []
                    for pos, text in enumerate(row["customer_lines"], 1):
                        pcm = (args.run / "pcm" / f"{identity}-{pos}.pcm").read_bytes()
                        turn: Record = {"customer": text, "sha256": digest(pcm)}
                        result["turns"].append(turn)
                        await play(socket, target, pcm, turn)
                        heard.extend(turn["asr"])
                        if (
                            not isinstance(socket, ReplaySeed)
                            and settings.conversation.mode == "sales"
                            and played_closing(
                                sales_closing(heard, settings.knowledge.store), turn["reply"]
                            )
                        ):
                            # 等待实际结束事件，不能从告别措辞推断已挂断。
                            try:
                                async with asyncio.timeout(3):
                                    async for raw in socket:
                                        if isinstance(raw, str):
                                            event = json.loads(raw)
                                            if event.get("type") == "ended":
                                                turn["ended"] = event["reason"]
                                                break
                            except TimeoutError:
                                turn["error"] = "end_unconfirmed"
                        if turn.get("ended"):
                            break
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
    if args.only:
        selected = set(args.only.split(","))
        rows = [row for row in rows if row["id"] in selected]
        if len(rows) != len(selected):
            raise ValueError("指定了不存在的题目")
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
    parser.add_argument("--only", help="仅运行以逗号分隔的场景编号，沿用完整清单")
    parser.add_argument("--vad-stop", type=float, default=0.5)
    asyncio.run(main(parser.parse_args()))
