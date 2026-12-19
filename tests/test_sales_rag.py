"""验证销售实验的资料过滤和查询参数。"""

from __future__ import annotations

import base64
import json
from collections.abc import AsyncIterator
from datetime import datetime
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from experiments.sales_rag.benchmark import Turn, judge, read_turn, session_context
from experiments.sales_rag.catalog import Record, dealer_context, lookup_sections


@pytest.fixture
def sample_context() -> Record:
    path = Path("tests/fixtures/sales/样例数据/北京百得利晨宝宝马店-样例数据.json")
    data = json.loads(path.read_text(encoding="utf-8"))
    as_of = datetime.fromisoformat(data["_meta"]["fetched_at"])
    return dealer_context(data, data["_meta"]["store_id"], as_of)


def test_lookup_accepts_array_and_json_encoded_array(sample_context: Record) -> None:
    expected = {"inventory": sample_context["inventory"]}
    assert lookup_sections(sample_context, '{"sections":["inventory"]}') == expected
    assert lookup_sections(sample_context, '{"sections":"[\\"inventory\\"]"}') == expected
    assert lookup_sections(sample_context, '{"sections":["unknown"]}') == {
        "error": "invalid_sections"
    }


def test_context_filters_restricted_material(sample_context: Record) -> None:
    visible = json.dumps(sample_context, ensure_ascii=False)
    assert "2888" not in visible
    assert "20000" not in visible


def test_hybrid_only_exposes_non_preloaded_sections_to_tool(sample_context: Record) -> None:
    settings = {
        "optimization": {
            "preloaded_sections": ["store", "visit"],
            "reply_instructions": "用短句直接回答。",
        },
    }
    instructions, queryable = session_context(settings, "hybrid", "门店助手。", sample_context)
    preloaded = json.loads(instructions.rsplit("\n", 1)[-1])
    assert preloaded == {key: sample_context[key] for key in ("store", "visit")}
    assert set(queryable) == {"inventory", "offers", "financing"}
    assert "用短句直接回答。" in instructions
    assert lookup_sections(queryable, '{"sections":["store"]}') == {"error": "invalid_sections"}


async def test_duplex_can_finish_with_text_and_audio_terminal_events() -> None:
    chunk = base64.b64encode(b"\xe8\x03" * 480).decode("ascii")
    events = [
        {"type": "response.output_text.delta", "delta": "答复。"},
        {"type": "response.output_text.done"},
        {"type": "response.output_audio.delta", "delta": chunk},
        {"type": "response.output_audio.done"},
    ]
    websocket = AsyncMock()
    websocket.recv.side_effect = [json.dumps(event) for event in events]
    turn = Turn()
    await read_turn(websocket, turn, {})
    assert turn.text == ["答复。"]
    assert turn.playback.first_signal_at is not None
    assert "first_audio_packet" in turn.marks
    assert "done" in turn.marks
    assert "response_done" not in turn.marks


def test_draft_policy_scoring_accepts_unconfirmed_wording() -> None:
    settings = json.loads(Path("experiments/sales_rag/settings.json").read_text(encoding="utf-8"))
    case = next(case for case in settings["cases"] if case["id"] == "draft_policy")
    assert judge(case, "这个新的新能源置换补贴我这边确认不了。 ")["passed"]
    assert judge(case, "查不到可确认的信息，没法给你确定答复。")["passed"]
    assert not judge(case, "补贴确定有两万，十二月一日开始。")["passed"]


def test_x5_spoken_name_scoring_requires_chinese_pronunciation() -> None:
    settings = json.loads(Path("experiments/sales_rag/settings.json").read_text(encoding="utf-8"))
    case = next(case for case in settings["cases"] if case["id"] == "x5_spoken_name")
    assert judge(case, "宝马叉五有宝石青现车。")["passed"]
    for name in ("宝马 X5", "宝马 X 五", "宝马叉5", "宝马艾克斯五"):
        assert not judge(case, f"{name}有宝石青现车。")["passed"]
    assert not judge(case, "宝马叉五目前暂无宝石青现车。")["passed"]


async def test_replay_drains_control_updates_until_voice_finishes() -> None:
    import asyncio

    from experiments.sales_rag.replay import consume_control

    received, closed = asyncio.Event(), asyncio.Event()

    async def messages() -> AsyncIterator[str]:
        try:
            for _ in range(32):
                yield '{"type":"state"}'
            received.set()
            await asyncio.Event().wait()
        finally:
            closed.set()

    control = AsyncMock()
    control.__aiter__.side_effect = messages
    async with consume_control(control):
        await asyncio.wait_for(received.wait(), timeout=1)
        assert not closed.is_set()
    assert closed.is_set()


async def test_direct_replay_confirms_audio_and_collects_user_segments() -> None:
    from experiments.sales_rag.replay import read_reply

    socket = AsyncMock()
    socket.__aiter__.return_value = [
        json.dumps({"type": "transcript", "entry": {"role": "user", "text": part}})
        for part in ["你好", "我在开会"]
    ] + [
        bytes(4) + b"\xe8\x03" * 480,
        json.dumps({"type": "drain", "generation": 2, "id": "turn"}),
        json.dumps(
            {
                "type": "transcript",
                "entry": {"role": "assistant", "text": "晚些联系", "interrupted": False},
            }
        ),
    ]
    turn = {"asr": [], "audio_bytes": 0}
    await read_reply(socket, turn)
    assert json.loads(socket.send.await_args.args[0]) == {
        "type": "played",
        "generation": 2,
        "id": "turn",
    }
    assert turn["asr"] == ["你好", "我在开会"]
    assert turn["reply"] == "晚些联系"
    assert turn["audio_bytes"] == 960 and turn["first"] > 0


async def test_seed_replay_uses_final_text_without_duplicating_deltas() -> None:
    from experiments.sales_rag.replay import ReplaySeed
    from llmautotel.models import AppSettings
    from llmautotel.seed_realtime import ASR

    socket = AsyncMock()
    socket.__aiter__.return_value = [
        json.dumps({"question_id": "q", **event})
        for event in [
            {"type": "response.created"},
            {"type": ASR + ".completed", "transcript": "再见"},
            {"type": "response.output_text.delta", "delta": "祝您"},
            {"type": "response.output_text.done", "text": "祝您愉快"},
            {"type": "response.output_audio.started"},
            {"type": "response.output_audio.delta", "delta": base64.b64encode(b"\0" * 32).decode()},
            {"type": "response.output_audio.done"},
        ]
    ]
    turn = {"asr": [], "reply": "", "audio_bytes": 0}
    adapter = ReplaySeed(AppSettings())
    adapter.socket = socket
    await adapter.read(turn)
    assert turn["asr"] == ["再见"] and turn["reply"] == "祝您愉快"
    assert turn["audio_bytes"] == 32 and "first" not in turn


async def test_unanswered_utterance_keeps_socket_for_the_next_line(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio

    from experiments.sales_rag import replay

    socket = AsyncMock()
    monkeypatch.setattr(replay, "IDLE_SECONDS", 0.05)

    async def silent(connection: AsyncMock, turn: Record) -> None:
        await asyncio.Event().wait()

    monkeypatch.setattr(replay, "read_reply", silent)
    first: Record = {}
    await replay.play(socket, "gpu", bytes(replay.FRAME), first)
    assert first["error"] == "no_reply"
    socket.close.assert_not_called()
    assert socket.send.await_count >= 11
