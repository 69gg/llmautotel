"""Isolated scheduler tests with temporary SQLite databases and no live clients."""

from __future__ import annotations

import asyncio
import unittest
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from unittest.mock import AsyncMock, patch

from llmautotel.wecom import client, delivery, service
from llmautotel.wecom.delivery_admin import act


def event(n: int, peer: int, text: str = "hello", **kw: Any) -> dict[str, Any]:
    message = dict(
        scope=kw.pop("scope", f"S:101_{peer}"),
        source="native",
        fields={"sender_id": str(peer)},
        text=text,
        **kw,
    )
    return {
        "post_type": "message",
        "data": {"event_id": n, "native_delta": True, "message": message},
    }


async def until(check: Callable[[], bool]) -> None:
    async with asyncio.timeout(6):
        while not check():
            await asyncio.sleep(0.005)


class Gateway:
    def __init__(self) -> None:
        self.sent = []
        self.receipts = []
        self.outcome = "submitted"
        self.error = None
        self.active = self.peak = 0
        self.quota = {}
        self.blocked = False
        self.full_checks = 0
        self.part_checks = 0

    async def close(self) -> None:
        pass

    async def get_queue(self) -> dict[str, Any]:
        return dict(
            depth=int(self.blocked), outbound_enabled=True, active={"state": "needs_review"}
        )

    async def get_capabilities(self) -> dict[str, bool]:
        return {"clipboard_ready": True}

    async def rate_status(self) -> dict[str, Any]:
        return {
            "config": {
                "enabled": True,
                "global_per_minute": 30,
                "per_conversation_per_minute": 6,
                "min_interval_seconds": 0,
            },
            "global_count": 0,
            "per_conversation_counts": self.quota,
        }

    async def direct_target(self, cid: str, sender: str) -> tuple[str, str]:
        assert cid == "S:101_" + sender
        self.full_checks += 1
        return "mock-" + sender, "target-" + sender

    async def confirm_continuation(self, cid: str, sender: str, owner: str, title: str) -> None:
        assert cid == "S:101_" + sender and owner == "101" and title == "mock-" + sender
        self.part_checks += 1

    async def send_message(self, **args: Any) -> dict[str, str]:
        self.sent.append(args)
        if self.error:
            raise self.error
        return {"state": "queued", "request_id": args["request_id"]}

    async def wait_receipt(
        self, rid: str, receipt: dict[str, Any], *, changed: asyncio.Event | None = None
    ) -> str:
        self.active += 1
        self.peak = max(self.peak, self.active)
        await asyncio.sleep(0.012)
        self.active -= 1
        return self.outcome

    async def get_receipt(self, rid: str) -> dict[str, str]:
        self.receipts.append(rid)
        return {"state": self.outcome, "request_id": rid}


class QueueTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = AsyncMock()
        self.store.path = Path(tmp.name) / "app.sqlite3"
        self.cfg = service.AppSettings()
        w = self.cfg.wecom
        w.gateway_url = "https://gateway.invalid"
        w.enabled, w.auto_reply, w.reply_policy, w.debounce_seconds = True, True, "all", 0
        self.store.get_settings.return_value = self.cfg
        self.gw = Gateway()
        stub = patch.object(service, "WeComGatewayClient", return_value=self.gw)
        stub.start()
        self.addCleanup(stub.stop)
        self.generating = self.peak = 0
        self.h = None
        await self.boot()

    async def boot(self, head: int = 0) -> None:
        if self.h:
            await self.h.close()
            self.h._journal.db.close()
        h = self.h = service.WeComService(self.store)
        h._state = "connected"
        h._persist_session = AsyncMock()
        h._generate_for_session = self.generate
        await h.handle_envelope(
            {
                "post_type": "meta_event",
                "data": {"self_id": "101", "login_state": "logged_in", "message_head": head},
            }
        )
        h._pump = asyncio.create_task(h._dispatch())

    async def asyncTearDown(self) -> None:
        await self.h.close()
        self.h._journal.db.close()

    async def generate(self, **kw: Any) -> tuple[str, None]:
        self.generating += 1
        self.peak = max(self.peak, self.generating)
        await asyncio.sleep(0.012)
        self.generating -= 1
        return "reply " + kw["raw_customer_text"], None

    def count(self, key: str) -> int:
        return self.h._journal.summary(self.h._scope)[key]

    async def burst(self, n: int) -> None:
        for i in range(1, n + 1):
            e = event(i, 200 + i, str(i))
            self.assertEqual(await self.h.handle_envelope(e), "queued")
            self.assertEqual(await self.h.handle_envelope(e), "duplicate")
        await until(lambda: self.count("submitted_24h") == n)
        self.assertEqual(len(self.gw.sent), n)
        self.assertEqual(len(set(w["request_id"] for w in self.gw.sent)), n)
        self.assertEqual(
            {(w["target_id"], w["text"]) for w in self.gw.sent},
            {(f"target-{200 + i}", f"reply {i}") for i in range(1, n + 1)},
        )
        self.assertEqual((self.peak, self.gw.peak), (5, 1))
        self.assertEqual(
            self.h._journal.db.execute(
                "SELECT count(*) FROM jobs WHERE items IS NOT NULL OR reply IS NOT NULL"
            ).fetchone()[0],
            0,
        )

    async def test_sender_and_cached_alias_survive_restart(self) -> None:
        policy = self.cfg.wecom
        policy.reply_policy = "whitelist"
        policy.allowed_conversations = ["201", "external-alias"]
        self.gw.get_cached_profile = AsyncMock(
            return_value={"fields": {"id": "202", "alias": "External-Alias"}}
        )
        self.h._state = "disconnected"
        self.assertEqual(await self.h.handle_envelope(event(1, 201), gateway=self.gw), "queued")
        self.gw.get_cached_profile.assert_not_called()
        self.assertEqual(await self.h.handle_envelope(event(2, 202), gateway=self.gw), "queued")
        await self.boot(head=2)
        await until(lambda: self.count("submitted_24h") == 2)
        self.gw.get_cached_profile.assert_awaited_once()
        self.assertEqual({item["target_id"] for item in self.gw.sent}, {"target-201", "target-202"})

    async def test_mismatched_card_and_revoked_alias_never_send(self) -> None:
        policy = self.cfg.wecom
        policy.reply_policy = "whitelist"
        policy.allowed_conversations = ["customer"]
        self.gw.get_cached_profile = AsyncMock(
            return_value={"fields": {"id": "201", "alias": "customer"}}
        )
        self.assertEqual(
            await self.h.handle_envelope(event(1, 202), gateway=self.gw), "not_in_whitelist"
        )
        self.h._state = "disconnected"
        self.assertEqual(await self.h.handle_envelope(event(2, 201), gateway=self.gw), "queued")
        policy.allowed_conversations.clear()
        await self.boot(head=2)
        await until(lambda: self.count("pending") == 0)
        self.assertFalse(self.gw.sent)

    async def test_five_chats(self) -> None:
        await self.burst(5)

    def split_fixture(self) -> list[str]:
        self.cfg.conversation.mode = "sales"
        parts = [
            "接孩子的话，我建议您重点试试后排装上安全座椅之后，抱孩子上下车方不方便。",
            "您周末方便带着孩子平时用的座椅来试试吗？",
        ]
        self.h._generate_for_session = AsyncMock(return_value=("\n".join(parts), None))
        return parts

    async def test_two_receipts_for_one_draft(self) -> None:
        parts = self.split_fixture()
        await self.h.handle_envelope(event(1, 201, "后排有点挤"))
        await until(lambda: self.count("submitted_24h") == 1)
        self.assertEqual([x["text"] for x in self.gw.sent], parts)
        self.assertEqual(len({x["request_id"] for x in self.gw.sent}), 2)
        self.assertEqual([x["target_id"] for x in self.gw.sent], ["target-201"] * 2)
        self.assertEqual((self.gw.full_checks, self.gw.part_checks), (1, 1))
        self.h._generate_for_session.assert_awaited_once()
        session = self.h._sessions["s:101_201"]
        self.assertEqual([e.text for e in session.record.transcript], ["后排有点挤", *parts])
        self.assertEqual(self.h._stats["replied"], 1)
        self.assertFalse(self.h._journal.db.execute("SELECT 1 FROM reply_parts").fetchone())
        self.assertEqual(await self.h.handle_envelope(event(1, 201)), "duplicate")

    async def test_three_contiguous_parts_are_independently_confirmed(self) -> None:
        parts = self.split_fixture()
        parts.insert(1, "带着家里经常一起出门的人坐一坐，让他自己试试扣安全带的地方会不会被挡住。")
        self.h._generate_for_session.return_value = ("\n".join(parts), None)
        await self.h.handle_envelope(event(1, 201))
        await until(lambda: self.count("submitted_24h") == 1)
        self.assertEqual([x["text"] for x in self.gw.sent], parts)
        self.assertEqual(len({x["request_id"] for x in self.gw.sent}), 3)
        self.assertEqual((self.gw.full_checks, self.gw.part_checks), (1, 2))
        self.h._generate_for_session.assert_awaited_once()

    async def test_changed_account_or_title_prevents_continuation(self) -> None:
        parts = self.split_fixture()
        self.gw.confirm_continuation = AsyncMock(side_effect=client.WeComGatewayError("changed"))
        await self.h.handle_envelope(event(1, 201))
        await until(lambda: self.count("attention_24h") == 1)
        self.assertEqual([x["text"] for x in self.gw.sent], parts[:1])
        self.assertFalse(self.h._journal.db.execute("SELECT 1 FROM reply_parts").fetchone())

    async def test_continuation_checks_profile_and_owner(self) -> None:
        gateway = AsyncMock()
        gateway.get_login_info.return_value = {"login_state": "logged_in", "self_id": "101"}
        gateway._request.return_value = {"user_id": "201"}
        gateway._check_unique_title = client.WeComGatewayClient._check_unique_title.__get__(gateway)
        check = client.WeComGatewayClient.confirm_continuation
        await check(gateway, "S:101_201", "201", "101", "expected")
        gateway._request.assert_awaited_once_with(
            "GET", "/v1/history/profile", params={"source": "native", "name": "expected"}
        )
        gateway._request.return_value = {"user_id": "999"}
        with self.assertRaises(client.WeComGatewayError):
            await check(gateway, "S:101_201", "201", "101", "changed")
        gateway._request.return_value = {"user_id": "201"}
        gateway.get_login_info.return_value["self_id"] = "202"
        with self.assertRaises(client.WeComGatewayError):
            await check(gateway, "S:101_201", "201", "101", "expected")

    async def test_new_question_while_first_is_sending_discards_remainder(self) -> None:
        parts = self.split_fixture()
        pause = asyncio.Event()

        async def hold(*a: Any, **kw: Any) -> str:
            await pause.wait()
            return "submitted"

        self.gw.wait_receipt = hold
        await self.h.handle_envelope(event(1, 201, "后排挤"))
        await until(lambda: len(self.gw.sent) == 1)
        self.h._generate_for_session.return_value = ("好，先忙您的。", None)
        await self.h.handle_envelope(event(2, 201, "今天先不聊了"))
        pause.set()
        await until(lambda: self.count("submitted_24h") == 2)
        self.assertEqual([x["text"] for x in self.gw.sent], [parts[0], "好，先忙您的。"])
        self.assertFalse(self.h._journal.db.execute("SELECT 1 FROM reply_parts").fetchone())
        self.assertEqual(
            [e.text for e in self.h._sessions["s:101_201"].record.transcript],
            ["后排挤", parts[0], "今天先不聊了", "好，先忙您的。"],
        )

    async def test_new_question_after_first_receipt_cancels_pending_part(self) -> None:
        parts = self.split_fixture()
        self.h._state = "disconnected"
        await self.h.handle_envelope(event(1, 201, "第一问"))
        journal = self.h._journal
        job = journal.candidates(self.h._scope, set(), 1)[0]
        self.assertTrue(journal.begin(job, parts[0], remaining=(parts[1],)))
        first, next_rid = journal.acknowledge(job)
        self.assertTrue(first)
        self.assertIsNone(journal.acknowledge(job))
        self.assertEqual(journal.get(next_rid).reply, parts[1])
        await self.h.handle_envelope(event(2, 201, "第二问"))
        self.assertFalse(journal.get(next_rid).reply)
        self.assertFalse(journal.db.execute("SELECT 1 FROM reply_parts").fetchone())
        fresh = journal.candidates(self.h._scope, set(), 1)[0]
        self.assertEqual([item["text"] for item in fresh.items], ["第二问"])

    async def test_uncertain_second_receipt_is_not_resent_after_restart(self) -> None:
        parts = self.split_fixture()

        async def receipt(*a: Any, **kw: Any) -> str:
            return "submitted" if len(self.gw.sent) == 1 else "timeout"

        self.gw.wait_receipt = receipt
        await self.h.handle_envelope(event(1, 201))
        await until(lambda: self.count("review") == 1)
        self.assertEqual([x["text"] for x in self.gw.sent], parts)
        second = self.gw.sent[1]["request_id"]
        await self.boot(head=1)
        self.h._journal.check_now(self.h._scope, second)
        self.h._wake.set()
        await until(lambda: self.count("submitted_24h") == 1)
        self.assertEqual(self.gw.receipts, [second])
        self.assertEqual(len(self.gw.sent), 2)
        self.assertFalse(self.h._journal.db.execute("SELECT 1 FROM reply_parts").fetchone())

    async def test_first_receipt_recovery_continues_without_resending_first(self) -> None:
        parts = self.split_fixture()
        self.h._state = "disconnected"
        await self.h.handle_envelope(event(1, 201))
        j = self.h._journal
        job = j.candidates(self.h._scope, set(), 1)[0]
        self.assertTrue(j.begin(job, parts[0], remaining=(parts[1],)))
        await self.boot(head=1)
        await until(lambda: self.count("submitted_24h") == 1)
        self.assertEqual(self.gw.receipts, [job.rid])
        self.assertEqual([x["text"] for x in self.gw.sent], [parts[1]])
        self.assertNotEqual(job.rid, self.gw.sent[0]["request_id"])

    async def test_ten_chats(self) -> None:
        await self.burst(10)

    async def test_pipeline_fills_while_first_receipt_is_delayed(self) -> None:
        release = asyncio.Event()
        original = self.gw.wait_receipt

        async def hold(*args: Any, **kwargs: Any) -> str:
            await release.wait()
            return await original(*args, **kwargs)

        self.gw.wait_receipt = hold
        for n in range(1, 21):
            await self.h.handle_envelope(event(n, 200 + n, str(n)))
        await until(lambda: list(self.h._phases.values()).count("ready") == 9)
        status = await self.h.delivery_status()
        self.assertEqual((status["active_chats"], status["drafting"], status["ready"]), (10, 0, 9))
        self.assertEqual((status["pending"], status["inflight"]), (19, 1))
        self.assertEqual(len(self.gw.sent), 1)
        self.assertEqual(self.peak, 5)
        release.set()
        await until(lambda: self.count("submitted_24h") == 20)
        self.assertEqual(len(self.gw.sent), 20)
        for send in self.gw.sent:
            peer = int(send["target_id"].split("-")[1])
            self.assertEqual(send["text"], "reply " + str(peer - 200))
        self.assertEqual(len({s["request_id"] for s in self.gw.sent}), 20)
        self.assertEqual(
            set((await self.h.delivery_status())["last_seconds"]),
            {"draft", "wait", "verify", "receipt"},
        )

    async def test_revise_waiting_draft_and_keep_inflight_post(self) -> None:
        release = asyncio.Event()
        generated = []

        async def record(**kw: Any) -> tuple[str, None]:
            result = await self.generate(**kw)
            generated.append(result[0])
            return result

        async def hold(*args: Any, **kwargs: Any) -> str:
            await release.wait()
            return "submitted"

        self.h._generate_for_session = record
        self.gw.wait_receipt = hold
        await self.h.handle_envelope(event(1, 201, "a"))
        await until(lambda: len(self.gw.sent) == 1)
        await self.h.handle_envelope(event(2, 202, "b"))
        await until(lambda: self.h._phases.get("s:101_202") == "ready")
        await self.h.handle_envelope(event(3, 202, "c"))
        await self.h.handle_envelope(event(4, 201, "d"))
        await until(lambda: "reply b\nc" in generated)
        self.assertEqual([x["text"] for x in self.gw.sent], ["reply a"])
        self.assertNotIn("reply d", generated)
        release.set()
        await until(lambda: self.count("submitted_24h") == 3)
        self.assertEqual([x["text"] for x in self.gw.sent], ["reply a", "reply b\nc", "reply d"])

    async def test_review_can_recover_with_ten_chats_waiting(self) -> None:
        self.gw.error = client.WeComGatewayError("timeout")
        await self.h.handle_envelope(event(1, 201))
        await until(lambda: self.count("review") == 1)
        rid = self.gw.sent[0]["request_id"]
        self.gw.error = None
        async with self.h._desktop_lock:
            for n in range(2, 12):
                await self.h.handle_envelope(event(n, 200 + n))
            await until(lambda: list(self.h._phases.values()).count("ready") == 10)
            await self.h.handle_envelope(
                {
                    "post_type": "notice",
                    "notice_type": "task_update",
                    "data": {"request_id": rid, "state": "submitted"},
                }
            )
            await until(lambda: self.count("submitted_24h") == 1)
            self.assertEqual(self.gw.receipts, [rid])
            self.assertEqual(len(self.gw.sent), 1)

    async def test_notice_only_wakes_matching_receipt(self) -> None:
        original = client.WeComGatewayClient.wait_receipt
        started = asyncio.Event()

        async def wait(rid: str, receipt: dict[str, Any], *, changed: asyncio.Event) -> str:
            started.set()
            return await original(self.gw, rid, receipt, changed=changed, timeout=0.4)

        self.gw.wait_receipt = wait
        await self.h.handle_envelope(event(1, 201))
        await asyncio.wait_for(started.wait(), 3)
        rid = self.gw.sent[0]["request_id"]
        for key in ["unrelated", rid]:
            await self.h.handle_envelope(
                {
                    "post_type": "notice",
                    "notice_type": "task_update",
                    "data": {"request_id": key, "state": "cancelled"},
                }
            )
            if key != rid:
                self.assertFalse(self.h._receipts[rid].is_set())
        await until(lambda: self.count("submitted_24h") == 1)
        self.assertEqual(self.gw.receipts, [rid])
        self.assertEqual(len(self.gw.sent), 1)
        self.assertFalse(self.h._receipts)

    async def test_post_response_race_cannot_miss_terminal_notice(self) -> None:
        send = self.gw.send_message

        async def early(**kw: Any) -> dict[str, str]:
            receipt = await send(**kw)
            await self.h.handle_envelope(
                {
                    "post_type": "notice",
                    "notice_type": "task_update",
                    "data": {"request_id": kw["request_id"], "state": "submitted"},
                }
            )
            return receipt

        async def wait(rid: str, receipt: dict[str, Any], *, changed: asyncio.Event) -> str:
            self.assertTrue(changed.is_set())
            return await client.WeComGatewayClient.wait_receipt(
                self.gw, rid, receipt, changed=changed, timeout=0.25
            )

        self.gw.send_message = early
        self.gw.wait_receipt = wait
        self.gw.outcome = "cancelled"
        await self.h.handle_envelope(event(1, 201))
        await until(lambda: self.count("cancelled_24h") == 1)
        self.assertEqual(self.count("submitted_24h"), 0)
        self.assertEqual(len(self.gw.sent), 1)

    async def test_persistence_off_desktop_lock(self) -> None:
        done = asyncio.Event()

        async def save(session: service._WeComSession) -> None:
            if session.key == "s:101_201":
                await done.wait()

        self.h._persist_session = save
        await self.h.handle_envelope(event(1, 201))
        await until(lambda: self.count("submitted_24h") == 1)
        await self.h.handle_envelope(event(2, 202))
        await until(lambda: self.count("submitted_24h") == 2)
        self.assertEqual(self.h._phases["s:101_201"], "saving")
        done.set()

    async def test_target_checks_overlap_only_after_identity(self) -> None:
        gateway = client.WeComGatewayClient(self.cfg.wecom, http_client=AsyncMock())
        waiting = asyncio.Event()
        reading = asyncio.Event()
        gateway.refresh_login_info = AsyncMock(
            return_value={"self_id": "101", "login_state": "logged_in"}
        )

        async def title(*args: str) -> str:
            waiting.set()
            await reading.wait()
            return "Customer"

        async def visible() -> dict[str, Any]:
            reading.set()
            await waiting.wait()
            return {"items": [{"title": "Customer", "target_id": "target", "confidence": 90}]}

        gateway._verified_title = title
        gateway.get_conversations = visible
        with self.assertRaises(client.WeComGatewayError):
            await gateway.direct_target("S:999_201", "201")
        self.assertFalse(waiting.is_set() or reading.is_set())
        pair = await asyncio.wait_for(gateway.direct_target("S:101_201", "201"), 1)
        self.assertEqual(pair, ("Customer", "target"))

    async def test_missing_notice_uses_read_only_fallback(self) -> None:
        state = await client.WeComGatewayClient.wait_receipt(
            self.gw,
            "test",
            {"request_id": "test", "state": "processing"},
            changed=asyncio.Event(),
            timeout=2,
        )
        self.assertEqual(state, "submitted")
        self.assertEqual(self.gw.receipts, ["test"])
        self.assertFalse(self.gw.sent)

    async def test_followup_during_generation(self) -> None:
        started = asyncio.Event()
        release = asyncio.Event()

        async def hold(**kw: Any) -> tuple[str, None]:
            started.set()
            await release.wait()
            return await self.generate(**kw)

        self.h._generate_for_session = hold
        await self.h.handle_envelope(event(1, 201, "first"))
        await asyncio.wait_for(started.wait(), 2)
        await self.h.handle_envelope(event(2, 201, "second"))
        release.set()
        await until(lambda: self.count("submitted_24h") == 1)
        self.assertEqual([x["text"] for x in self.gw.sent], ["reply first\nsecond"])
        self.assertEqual(self.count("merged"), 1)

    async def test_cold_restart_and_replay_barrier(self) -> None:
        self.h._state = "disconnected"
        await self.h.handle_envelope(event(1, 201, "first"))
        await self.boot(head=3)
        self.assertEqual(self.h._last_event_id, 1)
        await self.h.handle_envelope(event(2, 201, "second"))
        await asyncio.sleep(0.08)
        self.assertFalse(self.gw.sent)
        await self.h.handle_envelope(event(3, 101))
        await until(lambda: self.count("submitted_24h") == 1)
        self.assertEqual(self.gw.sent[0]["text"], "reply first\nsecond")

    async def test_ambiguous_post_restart_and_late_receipt(self) -> None:
        self.gw.error = client.WeComGatewayError("timeout")
        await self.h.handle_envelope(event(1, 201))
        await until(lambda: self.count("review") == 1)
        rid = self.gw.sent[0]["request_id"]
        await self.boot(head=1)
        self.gw.error = None
        await self.h.handle_envelope(event(2, 201, "later"))
        await self.h.handle_envelope(event(3, 202, "other"))
        await until(lambda: self.count("submitted_24h") == 1)
        self.assertEqual(self.gw.sent[-1]["text"], "reply other")
        await self.h.handle_envelope(
            {
                "post_type": "notice",
                "notice_type": "task_update",
                "data": {"request_id": rid, "state": "submitted"},
            }
        )
        await until(lambda: self.count("submitted_24h") == 3)
        self.assertEqual(self.gw.receipts, [rid])
        self.assertEqual(len(self.gw.sent), 3)
        self.assertEqual(self.gw.sent[-1]["text"], "reply later")

    async def test_crash_inflight_never_repost(self) -> None:
        self.h._state = "disconnected"
        await self.h.handle_envelope(event(1, 201))
        j = self.h._journal
        job = j.candidates(self.h._scope, set(), 1)[0]
        self.assertTrue(j.begin(job, "one"))
        await self.boot(head=1)
        await until(lambda: self.count("submitted_24h") == 1)
        self.assertEqual(self.gw.receipts, [job.rid])
        self.assertFalse(self.gw.sent)

    async def test_blocked_gateway(self) -> None:
        self.gw.blocked = True
        await self.h.handle_envelope(event(1, 201))
        await until(lambda: self.h._alarm == "gateway_needs_review")
        self.assertEqual(self.count("pending"), 1)
        self.assertFalse(self.gw.sent)

    async def test_limits_do_not_block_other_chats(self) -> None:
        self.gw.quota = {"id:S:101_201": 6}
        await self.h.handle_envelope(event(1, 201))
        await self.h.handle_envelope(event(2, 202))
        await until(lambda: self.count("submitted_24h") == 1)
        self.assertEqual(self.gw.sent[0]["target_id"], "target-202")
        self.assertEqual(self.count("pending"), 1)

    async def test_expired_paused_group(self) -> None:
        self.assertEqual(
            await self.h.handle_envelope(event(1, 201, sent_at="2001-01-01T10:00:00+00:00")),
            "expired",
        )
        self.h._safety_paused = True
        self.assertEqual(await self.h.handle_envelope(event(2, 201)), "safety_paused")
        await self.h.handle_envelope(event(3, 201, scope="R:20"))
        self.assertEqual(self.count("attention_24h"), 2)
        self.assertEqual(self.count("pending"), 0)
        self.assertFalse(self.gw.sent)

    async def test_real_generation_path_mock_model(self) -> None:
        self.h._generate_for_session = service.WeComService._generate_for_session.__get__(self.h)
        with patch.object(service, "generate_wecom_reply", AsyncMock(return_value=("ok", None))):
            await self.h.handle_envelope(event(1, 201, "hi"))
            await until(lambda: self.count("submitted_24h") == 1)
        self.assertEqual(self.gw.sent[0]["text"], "ok")
        self.assertEqual(len(self.h._sessions["s:101_201"].record.transcript), 2)

    async def test_rejection_not_treated_as_outstanding_receipt(self) -> None:
        self.gw.error = client.WeComGatewayError("Desktop queue full", status_code=429)
        await self.h.handle_envelope(event(1, 201))
        await until(lambda: self.count("attention_24h") == 1)
        self.assertEqual(self.count("review"), 0)
        self.assertEqual(len(self.gw.sent), 1)

    async def test_supervisor_restores_zero_cursor_before_replay(self) -> None:
        await self.h.close()
        from pydantic import SecretStr

        self.cfg.wecom.api_token = SecretStr("test-only")
        self.gw.get_login_info = AsyncMock(
            return_value={"self_id": "101", "login_state": "logged_in"}
        )
        cursors = []

        async def stream(*, after_message_id: int) -> AsyncIterator[dict[str, Any]]:
            cursors.append(after_message_id)
            yield {
                "post_type": "meta_event",
                "sub_type": "connect",
                "data": {"message_head": 2, "self_id": "101", "login_state": "logged_in"},
            }
            yield event(1, 201, "a")
            yield event(2, 201, "b")
            await asyncio.Event().wait()

        self.gw.stream_events = stream
        self.h.start()
        await until(lambda: self.count("submitted_24h") == 1)
        self.assertEqual(cursors, [0])
        self.assertEqual(self.gw.sent[0]["text"], "reply a\nb")
        status = await self.h.delivery_status()
        self.assertEqual(status["checkpoint"], 2)
        self.assertTrue(status["running"])

    async def test_handoff_during_draft_rejects_stale_version(self) -> None:
        j = self.h._journal
        self.h._state = "disconnected"
        await self.h.handle_envelope(event(1, 201))
        job = j.candidates(self.h._scope, set(), 1)[0]
        await self.h.handle_envelope(event(2, 201))
        with self.assertRaises(ValueError):
            act(j.db, "handoff", job.rid, 1)
        latest = j.get(job.rid)
        self.assertEqual(act(j.db, "handoff", job.rid, 2), "attention")
        self.assertFalse(j.begin(latest, "discarded"))
        self.assertEqual(act(j.db, "done", job.rid, 2), "handled")
        self.assertFalse(self.gw.sent)

    async def test_handoff_cannot_override_receipt(self) -> None:
        j = self.h._journal
        self.h._state = "disconnected"
        await self.h.handle_envelope(event(1, 201))
        job = j.candidates(self.h._scope, set(), 1)[0]
        self.assertTrue(j.begin(job, "reply"))
        with self.assertRaises(ValueError):
            act(j.db, "handoff", job.rid, 1)
        j.delay(job, "unknown_receipt", 15, review=True)
        await self.h.handle_envelope(event(2, 201))
        rid2 = j.db.execute("SELECT rid FROM jobs WHERE first=2").fetchone()[0]
        with self.assertRaises(ValueError):
            act(j.db, "handoff", rid2, 2)
        with self.assertRaises(ValueError):
            act(j.db, "verified-missing", job.rid, 1)
        with j.db:
            j.db.execute("UPDATE jobs SET created=created-200 WHERE first=1")
            j.db.execute("CREATE TABLE outbox(request_id TEXT)")
            j.db.execute("INSERT INTO outbox VALUES (?)", (job.rid,))
        path = self.store.path.with_name("wecom-delivery.sqlite3")
        with self.assertRaises(ValueError):
            act(j.db, "verified-missing", job.rid, 1, path)
        with j.db:
            j.db.execute("DELETE FROM outbox")
        self.assertEqual(act(j.db, "verified-missing", job.rid, 1, path), "attention")
        self.assertFalse(self.gw.sent)

    async def test_500_simulated_chats_journal(self) -> None:
        j = delivery.Journal(None)
        for i in range(1, 501):
            j.record("s", i, str(i), {"text": "x"})
            self.assertEqual(j.record("s", i, str(i), {"text": "x"}), "duplicate")
        for i in range(1, 501):
            job = j.candidates("s", set(), 1)[0]
            self.assertEqual(job.first, i)
            self.assertTrue(j.begin(job, "reply"))
            self.assertFalse(j.begin(job, "duplicate"))
            self.assertTrue(j.finish(job, "submitted"))
        self.assertEqual(j.summary("s")["submitted_24h"], 500)
        j.db.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
