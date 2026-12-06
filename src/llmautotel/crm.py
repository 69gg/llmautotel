"""客户档案导出：把通话记录与档案拼成 JSONL / CSV，便于 CRM 对接。"""

from __future__ import annotations

import csv
import io
import json
from typing import Any

CSV_COLUMNS = (
    "call_id", "started_at", "channel", "direction", "provider", "caller", "destination",
    "end_reason", "lead_level", "purchase_plan", "intended_model", "intended_trim", "budget",
    "trade_in", "payment_method", "customer_region", "wechat_intent", "conversation_summary",
    "follow_up_action", "needs_human", "do_not_call",
)


def flatten(row: dict[str, Any]) -> dict[str, Any]:
    """把 store.list_profiles() 的记录压平为导出行。"""
    profile = row.get("profile") or {}
    result: dict[str, Any] = {
        "call_id": row.get("call_id"),
        "started_at": row.get("started_at"),
        "channel": row.get("channel"),
        "direction": row.get("direction"),
        "provider": row.get("provider"),
        "caller": row.get("caller"),
        "destination": row.get("destination"),
        "end_reason": row.get("end_reason"),
    }
    for name in CSV_COLUMNS[8:]:
        value = profile.get(name)
        if value is None:
            result[name] = ""
        elif isinstance(value, bool):
            result[name] = "true" if value else "false"
        else:
            result[name] = value
    return result


def format_jsonl(rows: list[dict[str, Any]]) -> str:
    return "\n".join(json.dumps(flatten(row), ensure_ascii=False) for row in rows)


def format_csv(rows: list[dict[str, Any]]) -> str:
    buffer = io.StringIO()
    writer = csv.DictWriter(buffer, fieldnames=list(CSV_COLUMNS), extrasaction="ignore")
    writer.writeheader()
    for row in rows:
        writer.writerow(flatten(row))
    return buffer.getvalue()
