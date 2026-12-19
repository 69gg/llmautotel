"""企微网关的回执、歧义目标与重复消息测试。"""

import json
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest

from llmautotel.wecom import client, service


@pytest.mark.parametrize(
    ("outcome", "sender", "source", "duplicate", "kind"),
    [
        *(
            (state, "201", "S:101_201", False, "emoji")
            for state in ("submitted", "cancelled", "needs_review", "timeout", "wrong_id")
        ),
        ("submitted", "201", "S:101_201", False, "text"),
        ("submitted", "101", "S:101_201", False, "emoji"),
        ("submitted", "201", "R:102", False, "emoji"),
        ("submitted", "201", "S:101_201", True, "emoji"),
    ],
)
async def test_receipt(outcome: str, sender: str, source: str, duplicate: bool, kind: str) -> None:
    settings = service.AppSettings()
    w = settings.wecom
    w.gateway_url = "https://gateway.invalid"
    w.enabled, w.auto_reply, w.reply_policy, w.debounce_seconds = True, True, "all", 0
    store = AsyncMock()
    store.get_settings.return_value = settings
    handler = service.WeComService(store)
    handler._self_id = "101"
    handler._generate_for_session = AsyncMock(return_value=("fixture", None))
    handler._persist_session = AsyncMock()
    writes = []
    rid = str(uuid4())

    def respond(request: httpx.Request) -> httpx.Response:
        nonlocal rid
        path = request.url.path
        if path == "/v1/login/refresh":
            assert json.loads(request.content) == {"inspect_self_profile": False}
            body = {"login_state": "logged_in", "self_id": "101"}
        elif path == "/v1/queue":
            body = {"outbound_enabled": True, "depth": 0}
        elif path == "/v1/capabilities":
            body = {"clipboard_ready": True}
        elif path == "/v1/guardrails/status":
            body = {"rate_limit": {"config": {"enabled": False}}}
        elif path == "/v1/records":
            body = {"items": [{"identity": "201", "record": {"text": "Test"}}]}
        elif path == "/v1/history/profile":
            body = {"fields": {"id": "201"}}
        elif path == "/v1/conversations":
            body = {
                "items": [{"title": "Test", "confidence": 96, "target_id": "chat_" + "a" * 24}]
                * (2 if duplicate else 1)
            }
        elif path == "/v1/messages/send":
            assert request.method == "POST"
            writes.append(json.loads(request.content))
            rid = writes[-1]["request_id"]
            body = {"request_id": rid, "state": "queued"}
        elif path == "/v1/tasks/" + rid:
            if outcome == "timeout":
                raise httpx.ReadTimeout("fixture")
            body = {"request_id": str(uuid4()) if outcome == "wrong_id" else rid, "state": outcome}
        else:
            raise AssertionError(path)
        return httpx.Response(200, json=body)

    message = {
        "source": "native",
        "scope": source,
        "fields": {"sender_id": sender},
        "segments": [{"type": kind, "data": {"text": "fixture"} if kind == "text" else {}}],
    }
    evt = {
        "post_type": "message",
        "data": {"native_delta": True, "event_id": 1, "message": message},
    }
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        gateway = client.WeComGatewayClient(w, http_client=http)
        state = await handler.handle_envelope(evt, gateway=gateway)
        await handler.handle_envelope(evt, gateway=gateway)
    expected = not duplicate and sender == "201" and source == "S:101_201"
    assert len(writes) == int(expected)
    if writes:
        payload = writes[0]
        assert payload["conversation"] == "Test" and payload["conversation_id"] == source
        assert payload["target_id"].startswith("chat_") and not payload["allow_search"]
    submitted = outcome == "submitted" and expected
    assert (state == "replied") == submitted
    assert handler._stats["replied"] == int(submitted)
    assert handler._persist_session.await_count == int(submitted)
    assert handler._stats["errors"] == int(duplicate or expected and not submitted)
    await handler.close()
