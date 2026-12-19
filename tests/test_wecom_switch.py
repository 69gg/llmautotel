"""Use a fake gateway for every switch action. No production accounts or clients."""

from __future__ import annotations

import json
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from unittest.mock import AsyncMock, patch

import httpx
from test_wecom_queue import event

from llmautotel.wecom import client, delivery, service


class SwitchTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = AsyncMock()
        self.store.path = Path(tmp.name) / "app.sqlite3"
        self.cfg = service.AppSettings()
        w = self.cfg.wecom
        w.gateway_url = "https://gateway.invalid"
        w.enabled, w.auto_reply, w.reply_policy = True, True, "all"
        w.debounce_seconds = 2
        self.store.get_settings.return_value = self.cfg
        self.h = service.WeComService(self.store)
        self.h._apply_login_payload({"self_id": "101", "login_state": "logged_in"})
        self.h._bind(w.gateway_url)
        self.h._journal.initialize(self.h._scope, 10)
        self.old = self.h._scope
        self.h._state = "connected"
        self.identity = "202"
        self.cache = {
            "instance_id": "fixture",
            "self_id": "101",
            "nickname": "old",
            "login_state": "logged_in",
            "safety_paused": False,
            "verified": True,
            "self_id_source": "native_conversations",
        }
        self.queue = {"depth": 0, "active": None}
        self.paths = []
        self.ambiguous = False
        self.partial = False
        self.bad_profile = False
        self.http = httpx.AsyncClient(transport=httpx.MockTransport(self.respond))
        stub = patch.object(
            service,
            "WeComGatewayClient",
            side_effect=lambda w: client.WeComGatewayClient(w, http_client=self.http),
        )
        stub.start()
        self.addCleanup(stub.stop)

    def respond(self, r: httpx.Request) -> httpx.Response:
        path = r.url.path
        self.paths.append(path)
        if path == "/v1/queue":
            body = self.queue
        elif path in ("/v1/login/refresh", "/v1/login/info"):
            body = self.cache
        elif path == "/v1/records":
            section = r.url.params["section"]
            uid = self.identity
            if section == "profiles":
                assert r.url.params["record_id"] == uid
                rows = [
                    dict(
                        section=section,
                        scope="user_table",
                        identity=uid,
                        record={
                            "text": "user-" + uid,
                            "fields": {"id": "888" if self.bad_profile else uid},
                        },
                    )
                ]
            elif section == "conversations":
                pairs = [f"S:{uid}_301", f"S:302_{uid}"]
                if self.ambiguous or self.partial:
                    pairs = pairs[:1]
                rows = [
                    dict(section=section, scope="conversation_table", identity=k) for k in pairs
                ]
            else:
                scope = f"S:{uid}_301" if self.ambiguous else f"S:302_{uid}"
                rows = [dict(section=section, scope=scope, identity="1")]
            body = {"section": section, "items": rows}
        elif path == "/v1/login/profile":
            update = json.loads(r.content)
            if update.get("clear"):
                self.cache.update(self_id=None, nickname=None)
            else:
                self.cache.update(update)
            body = self.cache
        elif path == "/v1/events/messages":
            body = {"until": 42}
        else:
            raise AssertionError(path)
        return httpx.Response(200, json=body)

    async def asyncTearDown(self) -> None:
        await self.h.close()
        self.h._journal.db.close()
        await self.http.aclose()
        self.assertNotIn("/v1/messages/send", self.paths)

    async def act(self, action: str) -> dict[str, Any]:
        return await self.h.switch_account(action, self.h.switch_status()["revision"])

    async def resume(self) -> None:
        with patch.object(self.h, "start") as start:
            result = await self.act("resume")
            start.assert_called_once()
        self.assertFalse(result["active"])

    async def test_switch_new_account_ignores_cached_identity_and_delayed_history(self) -> None:
        self.h._sessions["old"] = object()
        self.h._sim_sessions["old"] = object()
        await self.act("begin")
        self.assertEqual(self.paths, ["/v1/queue"])
        self.assertEqual(await self.h.handle_envelope(event(11, 201)), "switching")
        with self.assertRaises(client.WeComGatewayError):
            await self.h.send_manual(conversation="fake", text="do not send")
        verified = await self.act("verify")
        self.assertFalse(verified["same"])
        self.assertEqual(verified["name"], "user-202")
        self.assertEqual(self.cache["self_id"], "101")
        await self.resume()
        self.assertEqual(self.cache["self_id"], "202")
        self.assertNotEqual(self.old, self.h._scope)
        self.assertFalse(self.h._sessions or self.h._sim_sessions)
        self.assertEqual(self.h._journal.cursor(self.old), 10)
        self.assertEqual(self.h._journal.cursor(self.h._scope), 42)
        self.assertEqual(await self.h.handle_envelope(event(42, 301)), "duplicate")
        now = datetime.now(UTC)

        def direct(n: int, delta: int) -> dict[str, Any]:
            return event(
                n, 301, scope="S:202_301", sent_at=(now + timedelta(seconds=delta)).isoformat()
            )

        self.assertEqual(
            await self.h.handle_envelope(event(43, 301, sent_at=now.isoformat())),
            "different_account",
        )
        self.assertEqual(await self.h.handle_envelope(direct(44, -5)), "before_switch")
        self.assertEqual(await self.h.handle_envelope(direct(45, 1)), "queued")

    async def test_same_account_can_resume(self) -> None:
        self.identity = "101"
        self.cache["nickname"] = "user-101"
        await self.act("begin")
        self.assertTrue((await self.act("verify"))["same"])
        await self.resume()
        self.assertEqual(self.old, self.h._scope)
        self.assertNotIn("/v1/login/profile", self.paths)

    async def test_ambiguous_owner_stays_paused(self) -> None:
        await self.act("begin")
        self.ambiguous = True
        with self.assertRaisesRegex(client.SwitchError, "identity"):
            await self.act("verify")
        self.assertTrue(self.h.switch_status()["active"])
        self.assertNotIn("/v1/login/profile", self.paths)

    async def test_missing_dialogue_uses_second_live_source(self) -> None:
        await self.act("begin")
        self.partial = True
        self.assertEqual((await self.act("verify"))["suffix"], "202")

    async def test_bad_profile_cannot_enable(self) -> None:
        await self.act("begin")
        self.bad_profile = True
        with self.assertRaisesRegex(client.SwitchError, "identity"):
            await self.act("verify")

    async def test_queue_and_outstanding_block(self) -> None:
        self.queue = {"depth": 1, "active": {"state": "needs_review"}}
        with self.assertRaisesRegex(client.SwitchError, "busy"):
            await self.act("begin")
        self.queue = {"depth": 0}
        self.h._journal.record(self.old, 11, "a", {"text": "x"})
        with self.assertRaisesRegex(client.SwitchError, "busy"):
            await self.act("begin")
        self.assertFalse(self.h.switch_status()["active"])

    async def test_paused_after_restart_and_preview_is_ephemeral(self) -> None:
        await self.act("begin")
        await self.act("verify")
        self.h._journal.db.close()
        self.h = service.WeComService(self.store)
        self.h.start()
        self.assertTrue(self.h.switch_status()["active"])
        self.assertEqual(self.h._state, "switching")
        self.assertIsNone(self.h._pump)
        with self.assertRaisesRegex(client.SwitchError, "expired"):
            await self.act("resume")
        await self.act("verify")
        await self.resume()

    async def test_stale_tab_cannot_complete_switch(self) -> None:
        first = await self.act("begin")
        await self.act("verify")
        with self.assertRaisesRegex(client.SwitchError, "stale"):
            await self.h.switch_account("resume", first["revision"])

    async def test_changed_user_requires_fresh_verification(self) -> None:
        await self.act("begin")
        await self.act("verify")
        self.identity = "203"
        with self.assertRaisesRegex(client.SwitchError, "changed"):
            await self.act("resume")
        self.assertTrue(self.h.switch_status()["active"])
        self.assertNotIn("/v1/login/profile", self.paths)

    async def test_challenge_and_expiry(self) -> None:
        await self.act("begin")
        self.cache["safety_paused"] = True
        with self.assertRaisesRegex(client.SwitchError, "login"):
            await self.act("verify")
        self.assertNotIn("/v1/records", self.paths)
        self.cache["safety_paused"] = False
        await self.act("verify")
        self.h._preview_until = 0
        with self.assertRaisesRegex(client.SwitchError, "expired"):
            await self.act("resume")

    async def test_activation_rolls_back_if_checkpoint_would_rewind(self) -> None:
        self.h._journal.initialize(delivery.scope_for(self.cfg.wecom.gateway_url, "202"), 200)
        await self.act("begin")
        await self.act("verify")
        with self.assertRaisesRegex(client.SwitchError, "busy"):
            await self.act("resume")
        self.assertTrue(self.h.switch_status()["active"])
        self.assertNotIn("/v1/login/profile", self.paths)
        self.assertEqual(self.h._journal.cursor(self.old), 10)


if __name__ == "__main__":
    unittest.main(verbosity=2)
