"""用同一批客户音频对比火山实时语音的门店问答策略。"""

from __future__ import annotations

import argparse
import asyncio
import base64
import hashlib
import json
import os
import re
import uuid
import wave
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from time import perf_counter
from typing import BinaryIO

from dotenv import dotenv_values
from pipecat.audio.utils import create_file_resampler
from websockets.asyncio.client import ClientConnection, connect

from experiments.openi_latency.protocol import PlaybackClock, trim_silence
from experiments.sales_rag.catalog import SECTIONS, Record, dealer_context, lookup_sections
from llmautotel.benchmark import read_settings, synthesize_question

INPUT_RATE = 16000
OUTPUT_RATE = 24000
CHUNK_BYTES = INPUT_RATE * 2 // 50
ASR = "conversation.item.input_audio_transcription"
TOOL = "lookup_store_facts"
ROUTES = ("preload", "tool", "short_preload", "hybrid")


def encode(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


@dataclass
class Turn:
    marks: dict[str, float] = field(default_factory=dict)
    playback: PlaybackClock = field(default_factory=PlaybackClock)
    audio: bytearray = field(default_factory=bytearray)
    text: list[str] = field(default_factory=list)
    transcripts: list[str] = field(default_factory=list)
    lookups: list[Record] = field(default_factory=list)

    def metrics(self) -> Record:
        stop = self.marks.get("stop")
        stamps = self.marks | {"effective_audio": self.playback.first_signal_at}
        return {
            **{
                name + "_ms": round((at - stop) * 1000, 2)
                for name, at in stamps.items()
                if at is not None and stop is not None and name != "stop"
            },
            "playback_gap_ms": round(self.playback.starvation_seconds * 1000, 2),
            "transcripts": self.transcripts,
            "answer": "".join(self.text),
            "tool_calls": self.lookups,
        }


class ProtocolError(RuntimeError):
    """记录协议事件或错误码，不包含请求、响应正文或密钥。"""


async def send(ws: ClientConnection, kind: str, **body: object) -> None:
    await ws.send(encode({"type": kind, **body}))


async def receive(ws: ClientConnection) -> Record:
    event: Record = json.loads(await ws.recv())
    if event.get("type") == "error" or event.get("error"):
        error = event.get("error")
        fields = error if isinstance(error, dict) else event
        code = fields.get("code", fields.get("status_code"))
        raise ProtocolError(str(code)[:64])
    return event


def tool_definition(facts: Record) -> Record:
    return {
        "type": "function",
        "name": TOOL,
        "description": "查询当前电话绑定门店的可告知资料。"
        + " ".join(f"{name}表示{SECTIONS[name]}。" for name in facts),
        "parameters": {
            "type": "object",
            "properties": {
                "sections": {"type": "array", "items": {"type": "string", "enum": list(facts)}}
            },
            "required": ["sections"],
            "additionalProperties": False,
        },
    }


async def stream_question(ws: ClientConnection, pcm: bytes, turn: Turn) -> None:
    if "stop" in turn.marks:
        raise ValueError("reused turn")
    started = perf_counter()
    for offset in range(0, len(pcm), CHUNK_BYTES):
        packet = pcm[offset : offset + CHUNK_BYTES].ljust(CHUNK_BYTES, b"\0")
        due = started + (offset + CHUNK_BYTES) / (INPUT_RATE * 2)
        await asyncio.sleep(max(0.0, due - perf_counter()))
        if offset + CHUNK_BYTES >= len(pcm):
            turn.marks["stop"] = perf_counter()
        await send(ws, "input_audio_buffer.append", audio=base64.b64encode(packet).decode("ascii"))
    await send(ws, "input_audio_buffer.commit")
    await send(ws, "input_audio_mute.commit")


async def send_tool_results(ws: ClientConnection, event: Record, turn: Turn, facts: Record) -> None:
    turn.marks.setdefault("tool_request", perf_counter())
    items: list[Record] = []
    for item in event["items"]:
        started = perf_counter()
        result = (
            lookup_sections(facts, item["arguments"])
            if item["name"] == TOOL
            else {"error": "unknown_tool"}
        )
        items.append(
            {
                "call_id": item["call_id"],
                "role": "tool",
                "content": [{"type": "input_text", "text": encode(result)}],
            }
        )
        turn.lookups.append(
            {
                "name": item["name"],
                "sections": [] if "error" in result else list(result),
                "error": result.get("error"),
                "lookup_ms": round((perf_counter() - started) * 1000, 4),
            }
        )
    await send(ws, "conversation.item.create", items=items)
    turn.marks.setdefault("tool_result", perf_counter())


async def read_turn(ws: ClientConnection, turn: Turn, facts: Record) -> None:
    while True:
        event = await receive(ws)
        kind = event["type"]
        received = perf_counter()
        if kind == f"{ASR}.delta":
            turn.marks.setdefault("first_asr_delta", received)
        elif kind == f"{ASR}.completed":
            turn.transcripts.append(event.get("transcript") or event.get("text") or "")
            turn.marks.setdefault("final_asr", received)
        elif kind == "response.function_call_arguments.done":
            await send_tool_results(ws, event, turn, facts)
        elif kind == "response.output_text.delta":
            if delta := event.get("delta"):
                turn.marks.setdefault("first_text", received)
                turn.text.append(delta)
        elif kind == "response.output_text.done":
            turn.marks["text_done"] = received
        elif kind == "response.output_audio.delta":
            chunk = base64.b64decode(event.get("delta") or event["audio"], validate=True)
            if chunk:
                turn.marks.setdefault("first_audio_packet", received)
            turn.audio.extend(chunk)
            turn.playback.feed(chunk, OUTPUT_RATE, received)
        elif kind == "response.output_audio.done":
            turn.marks["audio_done"] = received
        elif kind == "response.done":
            turn.marks["response_done"] = received
        elif kind in ("response.canceled", "session.closed"):
            raise ProtocolError(kind)
        if turn.playback.first_signal_at is not None and (
            "response_done" in turn.marks or {"text_done", "audio_done"} <= turn.marks.keys()
        ):
            turn.marks["done"] = received
            return


def judge(case: Record, answer: str) -> Record:
    missing = [pattern for pattern in case.get("expected", []) if not re.search(pattern, answer)]
    forbidden = [pattern for pattern in case.get("forbidden", []) if re.search(pattern, answer)]
    return {
        "missing": missing,
        "forbidden": forbidden,
        "passed": bool(answer) and not (missing or forbidden),
    }


def session_context(
    config: Record,
    route: str,
    instructions: str,
    facts: Record,
) -> tuple[str, Record]:
    preloaded = facts
    queryable: Record = {}
    if route in ("short_preload", "hybrid"):
        instructions += "\n" + config["optimization"]["reply_instructions"]
    if route == "tool":
        preloaded, queryable = {}, facts
        instructions += (
            f"\n客户询问门店事实时，先调用 {TOOL} 取齐相关类别，再开始回答。"
            "普通寒暄、需求采集和结束对话可以直接回答。"
        )
    elif route == "hybrid":
        preloaded = {name: facts[name] for name in config["optimization"]["preloaded_sections"]}
        queryable = {name: value for name, value in facts.items() if name not in preloaded}
        if queryable:
            instructions += (
                f"\n用下方资料回答已覆盖的问题。只有客户问到工具所列类别时，才调用 {TOOL}"
                "查询相关类别，拿到结果后再答。"
            )
    if preloaded:
        instructions += "\n当前门店可告知的资料如下。\n" + encode(preloaded)
    return instructions, queryable


async def sample(
    config: Record,
    model: Record,
    key: str,
    route: str,
    instructions: str,
    facts: Record,
    pcm: bytes,
    trial: Turn,
) -> Record:
    instructions, queryable = session_context(config, route, instructions, facts)
    session = {
        "model": model["version"],
        "instructions": instructions,
        "audio": {
            "input": {"format": {"type": "pcm", "rate": INPUT_RATE}},
            "output": {
                "format": {"type": "pcm_s16le", "rate": OUTPUT_RATE},
                "voice": config["voice"],
            },
        },
    }
    if queryable:
        session["tools"] = [tool_definition(queryable)]

    started = perf_counter()
    async with connect(
        model["endpoint"], additional_headers={"X-Api-Key": key}, proxy=None, close_timeout=1
    ) as ws:
        await send(ws, "session.create", session=session)
        ready = await receive(ws)
        if ready["type"] != "session.created":
            raise ProtocolError(ready["type"])
        ready_ms = (perf_counter() - started) * 1000
        async with asyncio.TaskGroup() as group:
            group.create_task(stream_question(ws, pcm, trial))
            await read_turn(ws, trial, queryable)
        await send(ws, "session.close")
    return {"session_ready_ms": round(ready_ms, 2), "prompt_chars": len(instructions)}


async def question_audio(case: Record, folder: Path, data_dir: Path) -> bytes:
    settings = read_settings(data_dir)
    tts = settings.tts
    identity = encode([case["question"], tts.protocol, tts.model, tts.voice, tts.instructions])
    digest = hashlib.sha256(identity.encode()).hexdigest()[:16]
    file = folder / (digest + ".pcm")
    if file.is_file():
        return file.read_bytes()
    pcm = await synthesize_question(settings, case["question"], threshold=100)
    pcm = await create_file_resampler().resample(pcm, tts.sample_rate, INPUT_RATE)
    pcm = trim_silence(pcm, INPUT_RATE)
    file.write_bytes(pcm)
    return pcm


def save_wav(file: BinaryIO, audio: bytearray) -> None:
    with wave.open(file, "wb") as writer:
        writer.setparams((1, 2, OUTPUT_RATE, 0, "NONE", ""))
        writer.writeframes(audio)


async def benchmark(args: argparse.Namespace) -> None:
    key = os.environ.get("VOLCENGINE_SPEECH_API_KEY") or dotenv_values(args.env_file).get(
        "VOLCENGINE_SPEECH_API_KEY"
    )
    if not key:
        raise SystemExit("需要配置 VOLCENGINE_SPEECH_API_KEY")
    config: Record = json.loads(args.settings.read_text())
    base = args.settings.parent
    data = json.loads((base / config["catalog"]).read_text())
    instructions = (base / config["instructions"]).read_text()
    cases = [case for case in config["cases"] if not args.case or case["id"] in args.case]
    if not cases:
        raise SystemExit("没有匹配的测试用例")
    models = args.model or ["realtime"]
    routes = args.route or list(ROUTES)
    args.output.mkdir(parents=True, exist_ok=False)
    fixtures = args.output.parent / "questions"
    fixtures.mkdir(exist_ok=True)
    run_id = uuid.uuid4().hex
    with (args.output / "rounds.jsonl").open("x", encoding="utf-8", buffering=1) as results:
        print(f"run={run_id} cases={len(cases)} repeats={args.repeats}", flush=True)
        for repeat in range(args.repeats):
            for index, case in enumerate(cases):
                pcm = await question_audio(case, fixtures, args.data_dir)
                as_of = datetime.fromisoformat(case.get("as_of", data["_meta"]["fetched_at"]))
                facts = dealer_context(
                    data, config.get("store_id", data["_meta"]["store_id"]), as_of
                )
                pivot = (repeat + index) % len(routes)
                model_pivot = (repeat + index) % len(models)
                for model_name in models[model_pivot:] + models[:model_pivot]:
                    for route in routes[pivot:] + routes[:pivot]:
                        turn = Turn()
                        record = {
                            "run_id": run_id,
                            "timestamp": datetime.now(UTC).isoformat(),
                            "model": model_name,
                            "model_version": config["models"][model_name]["version"],
                            "route": route,
                            "case": case["id"],
                            "repeat": repeat + 1,
                            "question": case["question"],
                            "as_of": as_of.isoformat(),
                            "input_sha256": hashlib.sha256(pcm).hexdigest(),
                        }
                        try:
                            async with asyncio.timeout(args.timeout):
                                record.update(
                                    await sample(
                                        config,
                                        config["models"][model_name],
                                        key,
                                        route,
                                        instructions,
                                        facts,
                                        pcm,
                                        turn,
                                    )
                                )
                        except Exception as exc:
                            record["error"] = type(exc).__name__
                            if isinstance(exc, ProtocolError):
                                record["error_code"] = str(exc)
                            if isinstance(exc, ExceptionGroup):
                                record["causes"] = [
                                    str(error)
                                    if isinstance(error, ProtocolError)
                                    else type(error).__name__
                                    for error in exc.exceptions
                                ]
                        record.update(turn.metrics())
                        record["judge"] = judge(case, record["answer"])
                        record["expected_lookup"] = (
                            route == "tool" and case["requires_lookup"]
                        ) or (
                            route == "hybrid"
                            and case.get("lookup_section") is not None
                            and case["lookup_section"]
                            not in config["optimization"]["preloaded_sections"]
                        )
                        record["completed"] = "done" in turn.marks and "error" not in record
                        record["lookup_succeeded"] = any(not call["error"] for call in turn.lookups)
                        if turn.audio:
                            wav = (
                                args.output / f"{model_name}-{route}-{case['id']}-{repeat + 1}.wav"
                            )
                            with wav.open("wb") as handle:
                                save_wav(handle, turn.audio)
                        print(encode(record), file=results)
                        print(
                            case["id"],
                            model_name,
                            route,
                            repeat + 1,
                            record.get("effective_audio_ms"),
                            record["judge"]["passed"],
                            record.get("error", ""),
                            flush=True,
                        )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--settings", type=Path, default=Path(__file__).with_name("settings.json"))
    parser.add_argument("--env-file", type=Path, default=Path(".env.volcengine"))
    parser.add_argument("--data-dir", type=Path, default=Path("data"))
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--model", choices=("realtime", "duplex"), action="append")
    parser.add_argument("--route", choices=ROUTES, action="append")
    parser.add_argument("--case", action="append")
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--timeout", type=float, default=18.0)
    args = parser.parse_args()
    if args.repeats < 1 or args.timeout <= 0:
        parser.error("--repeats and --timeout must be positive")
    os.umask(0o077)
    asyncio.run(benchmark(args))


if __name__ == "__main__":
    main()
