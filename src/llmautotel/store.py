"""受限权限 SQLite 存储，公开记录不包含模型密钥。"""

import asyncio
import json
import math
import os
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from llmautotel.lead import LeadInfo, normalize_phone
from llmautotel.models import AppSettings, CallRecord


class Store:
    def __init__(self, data_dir: Path) -> None:
        data_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        data_dir.chmod(0o700)
        self.path = data_dir / "app.sqlite3"
        descriptor = os.open(self.path, os.O_CREAT | os.O_WRONLY, 0o600)
        os.close(descriptor)
        self.path.chmod(0o600)
        with self._connect() as connection:
            connection.executescript("""
                CREATE TABLE IF NOT EXISTS settings (
                    id INTEGER PRIMARY KEY CHECK (id = 1), body TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS calls (
                    id TEXT PRIMARY KEY, started_at TEXT NOT NULL, body TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS profiles (
                    call_id TEXT PRIMARY KEY, body TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS contacts (
                    number TEXT PRIMARY KEY,
                    attempts INTEGER NOT NULL DEFAULT 0,
                    last_status TEXT NOT NULL DEFAULT '',
                    last_attempt_at TEXT NOT NULL DEFAULT '',
                    do_not_call INTEGER NOT NULL DEFAULT 0,
                    do_not_call_reason TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL DEFAULT ''
                );
                CREATE TABLE IF NOT EXISTS leads (
                    phone TEXT PRIMARY KEY,
                    body TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
            """)

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.path, timeout=30.0)
        # DELETE journal avoids persistent WAL files containing old credentials.
        connection.execute("PRAGMA busy_timeout=30000")
        connection.execute("PRAGMA journal_mode=DELETE")
        connection.execute("PRAGMA secure_delete=ON")
        return connection

    async def get_settings(self) -> AppSettings:
        def read() -> AppSettings:
            with self._connect() as connection:
                row = connection.execute("SELECT body FROM settings WHERE id = 1").fetchone()
            if row is None:
                return AppSettings()
            body: dict[str, Any] = json.loads(row[0])
            if "conversation" not in body:
                # 旧销售资料仍完整保留；升级后的新会话切到咨询，避免继承推销话术。
                body["conversation"] = {"mode": "consultation"}
                body.setdefault(
                    "consultation", {"product_info": body.get("sales", {}).get("product_info", "")}
                )
            sop = body.get("sop")
            if not isinstance(sop, dict) or not sop.get("nodes"):
                from llmautotel.sop import dealer_sop_graph

                body["sop"] = dealer_sop_graph().model_dump(mode="json")
            return AppSettings.model_validate(body)

        return await asyncio.to_thread(read)

    async def save_settings(self, settings: AppSettings) -> AppSettings:
        # Calls are serialized by the API lock, so omitted credentials cannot race.
        current = await self.get_settings()
        for section in ("conversation", "consultation", "sales"):
            if section not in settings.model_fields_set:
                setattr(settings, section, getattr(current, section).model_copy(deep=True))
        if "telephony" not in settings.model_fields_set:
            settings.telephony = current.telephony.model_copy(deep=True)
        else:
            settings.telephony.preserve_secrets(current.telephony)
        if "wecom" not in settings.model_fields_set:
            settings.wecom = current.wecom.model_copy(deep=True)
        else:
            settings.wecom.preserve_secrets(current.wecom)
        if "knowledge" not in settings.model_fields_set:
            settings.knowledge = current.knowledge.model_copy(deep=True)
        if "outbound" not in settings.model_fields_set:
            settings.outbound = current.outbound.model_copy(deep=True)
        if "sop" not in settings.model_fields_set:
            settings.sop = current.sop.model_copy(deep=True)
        for stage in ("asr", "llm", "tts"):
            incoming = getattr(settings, stage)
            if "api_key" not in incoming.model_fields_set:
                incoming.api_key = getattr(current, stage).api_key

        def write() -> None:
            with self._connect() as connection:
                connection.execute(
                    "INSERT OR REPLACE INTO settings (id, body) VALUES (1, ?)",
                    (json.dumps(settings.private(), ensure_ascii=False),),
                )

        await asyncio.to_thread(write)
        return settings

    async def save_call(self, call: CallRecord) -> None:
        def write() -> None:
            with self._connect() as connection:
                connection.execute(
                    "INSERT OR REPLACE INTO calls (id, started_at, body) VALUES (?, ?, ?)",
                    (call.id, call.started_at, call.model_dump_json()),
                )

        await asyncio.to_thread(write)

    async def save_profile(self, call_id: str, profile: dict[str, Any]) -> None:
        def write() -> None:
            with self._connect() as connection:
                connection.execute(
                    "INSERT OR REPLACE INTO profiles (call_id, body) VALUES (?, ?)",
                    (call_id, json.dumps(profile, ensure_ascii=False)),
                )

        await asyncio.to_thread(write)

    async def get_profile(self, call_id: str) -> dict[str, Any] | None:
        def read() -> dict[str, Any] | None:
            with self._connect() as connection:
                row = connection.execute(
                    "SELECT body FROM profiles WHERE call_id = ?", (call_id,)
                ).fetchone()
            return json.loads(row[0]) if row else None

        return await asyncio.to_thread(read)

    async def contact_state(self, number: str) -> dict[str, Any]:
        def read() -> dict[str, Any]:
            with self._connect() as connection:
                row = connection.execute(
                    "SELECT attempts, last_status, last_attempt_at, do_not_call, do_not_call_reason"
                    " FROM contacts WHERE number = ?",
                    (number,),
                ).fetchone()
            if row is None:
                return {
                    "attempts": 0,
                    "last_status": "",
                    "last_attempt_at": "",
                    "do_not_call": False,
                }
            return {
                "attempts": row[0],
                "last_status": row[1],
                "last_attempt_at": row[2],
                "do_not_call": bool(row[3]),
                "do_not_call_reason": row[4],
            }

        return await asyncio.to_thread(read)

    async def begin_attempt(self, number: str) -> None:
        stamp = datetime.now(UTC).isoformat()

        def write() -> None:
            with self._connect() as connection:
                connection.execute(
                    "INSERT INTO contacts"
                    " (number, attempts, last_status, last_attempt_at, updated_at)"
                    " VALUES (?, 1, 'dialing', ?, ?)"
                    " ON CONFLICT(number) DO UPDATE SET attempts = attempts + 1,"
                    " last_status = 'dialing', last_attempt_at = excluded.last_attempt_at,"
                    " updated_at = excluded.updated_at",
                    (number, stamp, stamp),
                )

        await asyncio.to_thread(write)

    async def finish_attempt(self, number: str, status: str) -> None:
        stamp = datetime.now(UTC).isoformat()

        def write() -> None:
            with self._connect() as connection:
                connection.execute(
                    "UPDATE contacts SET last_status = ?, updated_at = ? WHERE number = ?",
                    (status, stamp, number),
                )

        await asyncio.to_thread(write)

    async def set_do_not_call(self, number: str, enabled: bool, reason: str = "") -> None:
        stamp = datetime.now(UTC).isoformat()
        flag = 1 if enabled else 0

        def write() -> None:
            with self._connect() as connection:
                connection.execute(
                    "INSERT INTO contacts (number, do_not_call, do_not_call_reason, updated_at)"
                    " VALUES (?, ?, ?, ?)"
                    " ON CONFLICT(number) DO UPDATE SET do_not_call = excluded.do_not_call,"
                    " do_not_call_reason = excluded.do_not_call_reason,"
                    " updated_at = excluded.updated_at",
                    (number, flag, reason if enabled else "", stamp),
                )

        await asyncio.to_thread(write)

    async def list_contacts(self) -> list[dict[str, Any]]:
        def read() -> list[dict[str, Any]]:
            with self._connect() as connection:
                rows = connection.execute(
                    "SELECT number, attempts, last_status, last_attempt_at, do_not_call,"
                    " do_not_call_reason, updated_at FROM contacts ORDER BY updated_at DESC"
                ).fetchall()
            return [
                {
                    "number": row[0],
                    "attempts": row[1],
                    "last_status": row[2],
                    "last_attempt_at": row[3],
                    "do_not_call": bool(row[4]),
                    "do_not_call_reason": row[5],
                    "updated_at": row[6],
                }
                for row in rows
            ]

        return await asyncio.to_thread(read)

    async def save_lead(self, lead: LeadInfo) -> None:
        if not lead.phone:
            raise ValueError("线索缺少手机号码")

        stamp = datetime.now(UTC).isoformat()
        body = lead.model_dump_json()

        def write() -> None:
            with self._connect() as connection:
                connection.execute(
                    "INSERT INTO leads(phone, body, updated_at) VALUES(?,?,?)"
                    " ON CONFLICT(phone) DO UPDATE SET body = excluded.body,"
                    " updated_at = excluded.updated_at",
                    (lead.phone, body, stamp),
                )

        await asyncio.to_thread(write)

    async def import_leads(self, leads: list[LeadInfo]) -> int:
        unique = {lead.phone: lead for lead in leads if lead.phone}
        stamp = datetime.now(UTC).isoformat()

        def write() -> None:
            with self._connect() as connection:
                connection.executemany(
                    "INSERT INTO leads(phone, body, updated_at) VALUES(?,?,?)"
                    " ON CONFLICT(phone) DO UPDATE SET body = excluded.body,"
                    " updated_at = excluded.updated_at",
                    [(phone, lead.model_dump_json(), stamp) for phone, lead in unique.items()],
                )

        await asyncio.to_thread(write)
        return len(unique)

    async def get_lead(self, phone: str) -> LeadInfo | None:
        key = normalize_phone(phone)
        if not key:
            return None

        def read() -> LeadInfo | None:
            with self._connect() as connection:
                row = connection.execute(
                    "SELECT body FROM leads WHERE phone = ?", (key,)
                ).fetchone()
            return LeadInfo.model_validate_json(row[0]) if row else None

        return await asyncio.to_thread(read)

    async def random_lead(self) -> LeadInfo | None:
        """浏览器试呼等没有号码的场景：随机挑一条已导入线索来生成开场白。"""

        def read() -> LeadInfo | None:
            with self._connect() as connection:
                row = connection.execute(
                    "SELECT body FROM leads ORDER BY RANDOM() LIMIT 1"
                ).fetchone()
            return LeadInfo.model_validate_json(row[0]) if row else None

        return await asyncio.to_thread(read)

    async def list_leads(self) -> list[LeadInfo]:
        def read() -> list[LeadInfo]:
            with self._connect() as connection:
                rows = connection.execute(
                    "SELECT body FROM leads ORDER BY updated_at DESC"
                ).fetchall()
            return [LeadInfo.model_validate_json(row[0]) for row in rows]

        return await asyncio.to_thread(read)

    async def delete_lead(self, phone: str) -> bool:
        key = normalize_phone(phone)

        def delete() -> bool:
            with self._connect() as connection:
                cursor = connection.execute("DELETE FROM leads WHERE phone = ?", (key,))
                return cursor.rowcount > 0

        return await asyncio.to_thread(delete)

    async def get_call(self, call_id: str) -> CallRecord | None:
        def read() -> CallRecord | None:
            with self._connect() as connection:
                row = connection.execute(
                    "SELECT body FROM calls WHERE id = ?", (call_id,)
                ).fetchone()
            return CallRecord.model_validate_json(row[0]) if row else None

        return await asyncio.to_thread(read)

    async def list_calls(self) -> list[dict[str, Any]]:
        def read() -> list[dict[str, Any]]:
            with self._connect() as connection:
                rows = connection.execute(
                    "SELECT body FROM calls ORDER BY started_at DESC"
                ).fetchall()
            records = [CallRecord.model_validate_json(row[0]) for row in rows]
            return [
                record.model_dump(mode="json", exclude={"transcript", "settings"})
                | {
                    "pipeline": record.settings.get("voice", {}).get("pipeline"),
                    "can_compare": record.can_compare,
                    "goal": (
                        "产品咨询"
                        if record.settings.get("conversation", {}).get("mode") == "consultation"
                        else record.settings.get("sales", {}).get("goal", "")
                    ),
                    "conversation_mode": record.settings.get("conversation", {}).get(
                        "mode", "sales"
                    ),
                    "message_count": len(record.transcript),
                }
                for record in records
            ]

        return await asyncio.to_thread(read)

    async def get_phone_call(
        self,
        provider: str,
        local_id: str | None,
        remote_id: str,
    ) -> CallRecord | None:
        """回执只能匹配已创建电话，不能借外部输入新建历史。"""

        def read() -> CallRecord | None:
            with self._connect() as connection:
                if local_id:
                    row = connection.execute(
                        "SELECT body FROM calls WHERE id = ?", (local_id,)
                    ).fetchone()
                else:
                    row = connection.execute(
                        "SELECT body FROM calls WHERE json_extract(body, '$.remote_id') = ? "
                        "AND json_extract(body, '$.provider') = ?",
                        (remote_id, provider),
                    ).fetchone()
            if not row:
                return None
            record = CallRecord.model_validate_json(row[0])
            if record.channel != "telephone" or record.provider != provider:
                return None
            if record.remote_id is not None and record.remote_id != remote_id:
                return None
            return record

        return await asyncio.to_thread(read)

    async def delete_call(self, call_id: str) -> bool:
        def delete() -> bool:
            with self._connect() as connection:
                connection.execute("DELETE FROM profiles WHERE call_id = ?", (call_id,))
                cursor = connection.execute("DELETE FROM calls WHERE id = ?", (call_id,))
                return cursor.rowcount > 0

        return await asyncio.to_thread(delete)

    async def list_profiles(self) -> list[dict[str, Any]]:
        """档案与对应通话元数据，供 CRM 导出。"""

        def read() -> list[dict[str, Any]]:
            with self._connect() as connection:
                rows = connection.execute(
                    "SELECT p.call_id, p.body, c.body FROM profiles p"
                    " LEFT JOIN calls c ON c.id = p.call_id"
                    " ORDER BY p.call_id"
                ).fetchall()
            result: list[dict[str, Any]] = []
            for call_id, profile_body, call_body in rows:
                entry: dict[str, Any] = {
                    "call_id": call_id,
                    "started_at": "",
                    "channel": "",
                    "direction": "",
                    "provider": "",
                    "caller": "",
                    "destination": "",
                    "end_reason": "",
                    "profile": json.loads(profile_body),
                }
                if call_body:
                    record = CallRecord.model_validate_json(call_body)
                    entry.update(
                        started_at=record.started_at,
                        channel=record.channel,
                        direction=record.direction or "",
                        provider=record.provider or "",
                        caller=record.caller or "",
                        destination=record.destination or "",
                        end_reason=record.end_reason or "",
                    )
                result.append(entry)
            return result

        return await asyncio.to_thread(read)

    async def finalize_unfinished_calls(self) -> None:
        """进程意外终止后，旧会话不能继续显示为通话中。"""

        def finalize() -> None:
            with self._connect() as connection:
                rows = connection.execute("SELECT id, body FROM calls").fetchall()
                for call_id, body in rows:
                    record = CallRecord.model_validate_json(body)
                    if record.ended_at is None:
                        record.status = "failed"
                        record.state = "failed"
                        record.ended_at = datetime.now(UTC).isoformat()
                        record.end_reason = "server_restarted"
                        connection.execute(
                            "UPDATE calls SET body = ? WHERE id = ?",
                            (record.model_dump_json(), call_id),
                        )

        await asyncio.to_thread(finalize)

    async def usage_summary(self, known_accounts: list[str] | None = None) -> dict[str, Any]:
        """汇总所有账号的通话次数、通话时长与 token 用量，全账号可见。"""

        def read() -> dict[str, Any]:
            with self._connect() as connection:
                rows = connection.execute(
                    "SELECT body FROM calls ORDER BY started_at DESC"
                ).fetchall()
            records = [CallRecord.model_validate_json(row[0]) for row in rows]
            now_dt = datetime.now(UTC)

            def empty_bucket(name: str) -> dict[str, Any]:
                return {
                    "account": name,
                    "call_count": 0,
                    "active_count": 0,
                    "total_duration_seconds": 0.0,
                    "duration_call_count": 0,
                    "token_call_count": 0,
                    "realtime_duration_seconds": 0.0,
                    "billable_minutes": 0,
                    "audio_input_seconds": 0.0,
                    "audio_output_seconds": 0.0,
                    "prompt_tokens": 0,
                    "completion_tokens": 0,
                    "total_tokens": 0,
                    "last_call_at": None,
                }

            buckets: dict[str, dict[str, Any]] = {}
            for account in known_accounts or []:
                if account and account not in buckets:
                    buckets[account] = empty_bucket(account)

            totals = empty_bucket("all")
            recent_calls: list[dict[str, Any]] = []

            for record in records:
                account_key = record.account.strip() or "未归属"
                bucket = buckets.setdefault(account_key, empty_bucket(account_key))
                duration = _call_duration_seconds(record.started_at, record.ended_at, now_dt)
                pipeline = record.settings.get("voice", {}).get("pipeline", "local")
                billing_mode = _call_billing_mode(record, pipeline)
                billable_minutes = _billable_minutes(duration) if billing_mode == "duration" else 0
                for target in (bucket, totals):
                    target["call_count"] += 1
                    if record.ended_at is None:
                        target["active_count"] += 1
                    target["total_duration_seconds"] = round(
                        target["total_duration_seconds"] + duration, 1
                    )
                    if billing_mode == "duration":
                        target["duration_call_count"] += 1
                        target["realtime_duration_seconds"] = round(
                            target["realtime_duration_seconds"] + duration, 1
                        )
                        target["billable_minutes"] += billable_minutes
                    else:
                        target["token_call_count"] += 1
                    target["audio_input_seconds"] = round(
                        target["audio_input_seconds"] + record.usage.audio_input_seconds, 1
                    )
                    target["audio_output_seconds"] = round(
                        target["audio_output_seconds"] + record.usage.audio_output_seconds, 1
                    )
                    target["prompt_tokens"] += record.usage.prompt_tokens
                    target["completion_tokens"] += record.usage.completion_tokens
                    target["total_tokens"] += record.usage.total_tokens
                    if target["last_call_at"] is None or record.started_at > target["last_call_at"]:
                        target["last_call_at"] = record.started_at
                if len(recent_calls) < 30:
                    recent_calls.append(
                        {
                            "id": record.id,
                            "account": account_key,
                            "started_at": record.started_at,
                            "ended_at": record.ended_at,
                            "status": record.status,
                            "channel": record.channel,
                            "pipeline": pipeline,
                            "billing_mode": billing_mode,
                            "duration_seconds": duration,
                            "billable_minutes": billable_minutes,
                            "usage": record.usage.model_dump(mode="json"),
                        }
                    )

            known_order = {name: idx for idx, name in enumerate(known_accounts or [])}
            accounts = sorted(
                buckets.values(),
                key=lambda item: (
                    1 if item["account"] == "未归属" else 0,
                    known_order.get(item["account"], len(known_order)),
                    item["account"],
                ),
            )
            return {"totals": totals, "accounts": accounts, "recent_calls": recent_calls}

        return await asyncio.to_thread(read)


def _call_billing_mode(record: CallRecord, pipeline: str) -> Literal["tokens", "duration"]:
    if (
        record.channel == "wecom"
        or record.usage.total_tokens > 0
        or record.usage.prompt_tokens > 0
        or record.usage.completion_tokens > 0
        or pipeline in {"local", "gpu"}
    ):
        return "tokens"
    return "duration"


def _billable_minutes(duration_seconds: float) -> int:
    if duration_seconds <= 0:
        return 0
    return max(1, math.ceil(duration_seconds / 60.0))


def _call_duration_seconds(started_at: str, ended_at: str | None, fallback_end: datetime) -> float:
    try:
        start = datetime.fromisoformat(started_at)
        end = datetime.fromisoformat(ended_at) if ended_at else fallback_end
    except ValueError:
        return 0.0
    if start.tzinfo is None:
        start = start.replace(tzinfo=UTC)
    if end.tzinfo is None:
        end = end.replace(tzinfo=UTC)
    return round(max(0.0, (end - start).total_seconds()), 1)
