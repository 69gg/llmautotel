"""CRM 导出：档案与通话元数据的 JSONL/CSV 格式。"""

from __future__ import annotations

import json

from llmautotel.crm import CSV_COLUMNS, flatten, format_csv, format_jsonl
from llmautotel.models import CallRecord
from llmautotel.profile import extract_profile
from llmautotel.store import Store


def sample_profile() -> dict:
    return extract_profile(
        [{"role": "user", "text": "想买红旗H5，预算20万，我在朝阳区，可以加微信"}],
        models=["红旗H5"],
    ).to_output()


def test_flatten_keeps_profile_fields_and_meta() -> None:
    row = {
        "call_id": "c1",
        "started_at": "2026-12-02T04:00:00+00:00",
        "channel": "telephone",
        "direction": "outbound",
        "provider": "asterisk",
        "caller": "",
        "destination": "13800000000",
        "end_reason": "ai_hangup",
        "profile": sample_profile(),
    }
    flat = flatten(row)
    assert flat["lead_level"] == "very_high"
    assert flat["intended_model"] == "红旗H5"
    assert flat["needs_human"] == "false"
    assert set(CSV_COLUMNS) <= set(flat)


def test_jsonl_and_csv_formats() -> None:
    row = {"call_id": "c1", "profile": sample_profile()}
    line = format_jsonl([row])
    data = json.loads(line)
    assert data["call_id"] == "c1" and data["budget"] == "20万"

    text = format_csv([row])
    lines = text.splitlines()
    assert lines[0].startswith("call_id,started_at")
    assert "红旗H5" in text


async def test_store_lists_profiles_with_call_metadata(tmp_path) -> None:
    store = Store(tmp_path / "data")
    record = CallRecord(
        id="c1",
        started_at="2026-12-02T04:00:00+00:00",
        settings={},
        channel="telephone",
        direction="outbound",
        provider="asterisk",
        destination="13800000000",
        end_reason="ai_hangup",
    )
    await store.save_call(record)
    await store.save_profile("c1", sample_profile())

    rows = await store.list_profiles()
    assert len(rows) == 1
    assert rows[0]["call_id"] == "c1"
    assert rows[0]["destination"] == "13800000000"
    assert rows[0]["provider"] == "asterisk"
    assert rows[0]["profile"]["lead_level"] == "very_high"
