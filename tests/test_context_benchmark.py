from __future__ import annotations

import io
import queue
from types import SimpleNamespace

from experiments.openi_latency.context_benchmark import VoxProcess, history_messages


def test_context_history_preserves_alternating_roles_and_current_question_is_separate() -> None:
    history = history_messages({"history": [["旧问题", "旧回答"]]}, 2)
    assert [message["role"] for message in history] == ["user", "assistant"] * 2
    assert [message["content"] for message in history] == ["旧问题", "旧回答"] * 2


def test_cancelled_vox_segment_drains_pcm_before_next_request() -> None:
    worker = VoxProcess.__new__(VoxProcess)
    stdin = io.StringIO()
    worker.process = SimpleNamespace(stdin=stdin)
    worker.events = queue.Queue()
    worker.receive_timeout = 0.1
    for item in ("pcm:AAA=", "pcm:AQA=", "done", "pcm:AgA=", "done"):
        worker.events.put(item)
    previous = worker.speech("previous")
    assert next(previous) == b"\0\0"
    previous.close()
    assert list(worker.speech("new")) == [b"\2\0"]
    assert stdin.getvalue().count("\n") == 2
