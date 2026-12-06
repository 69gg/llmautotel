"""外呼策略：时间窗、次数、间隔、重试开关、禁呼名单与存储。"""

from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
from pydantic import ValidationError

from llmautotel.models import AppSettings
from llmautotel.outbound import OutboundSettings, check_dial_allowed, outcome_from_record
from llmautotel.store import Store


def policy(**kwargs: object) -> OutboundSettings:
    base: dict[str, object] = {
        "enabled": True,
        "timezone": "Asia/Shanghai",
        "call_window_start": "09:00",
        "call_window_end": "20:00",
        "max_attempts_per_contact": 3,
        "retry_interval_minutes": 120,
    }
    base.update(kwargs)
    return OutboundSettings(**base)  # type: ignore[arg-type]


def moment(year: int, month: int, day: int, hour: int, minute: int) -> datetime:
    return datetime(year, month, day, hour, minute, tzinfo=ZoneInfo("Asia/Shanghai"))


def test_disabled_policy_keeps_manual_dial() -> None:
    allowed, _ = check_dial_allowed(OutboundSettings(), {})
    assert allowed is True


def test_time_window_and_weekday() -> None:
    settings = policy()
    assert check_dial_allowed(settings, {}, moment(2026, 12, 2, 10, 0))[0] is True
    blocked, reason = check_dial_allowed(settings, {}, moment(2026, 12, 2, 21, 0))
    assert blocked is False and "时间段" in reason
    workdays = policy(weekdays=[1, 2, 3, 4, 5])
    blocked, reason = check_dial_allowed(workdays, {}, moment(2026, 12, 5, 10, 0))
    assert blocked is False and "工作日" in reason


def test_do_not_call_blocks() -> None:
    blocked, reason = check_dial_allowed(
        policy(), {"do_not_call": True}, moment(2026, 12, 2, 10, 0)
    )
    assert blocked is False and "禁止" in reason


def test_attempt_limit() -> None:
    blocked, reason = check_dial_allowed(
        policy(max_attempts_per_contact=2),
        {"attempts": 2},
        moment(2026, 12, 2, 10, 0),
    )
    assert blocked is False and "次数" in reason


def test_retry_interval() -> None:
    settings = policy(retry_interval_minutes=60)
    state = {
        "attempts": 1,
        "last_status": "no_answer",
        "last_attempt_at": moment(2026, 12, 2, 9, 30).isoformat(),
    }
    blocked, reason = check_dial_allowed(settings, state, moment(2026, 12, 2, 10, 0))
    assert blocked is False and "不足" in reason
    assert check_dial_allowed(settings, state, moment(2026, 12, 2, 10, 45))[0] is True


def test_retry_flags() -> None:
    rejected = {"attempts": 1, "last_attempt_at": "", "last_status": "rejected"}
    blocked, reason = check_dial_allowed(policy(), rejected, moment(2026, 12, 2, 10, 0))
    assert blocked is False and "拒接" in reason
    assert check_dial_allowed(
        policy(retry_on_rejected=True), rejected, moment(2026, 12, 2, 10, 0)
    )[0] is True

    invalid = {"attempts": 1, "last_status": "invalid"}
    assert check_dial_allowed(policy(), invalid, moment(2026, 12, 2, 10, 0))[0] is False
    no_answer = {"attempts": 1, "last_status": "no_answer"}
    assert (
        check_dial_allowed(
            policy(retry_on_no_answer=False), no_answer, moment(2026, 12, 2, 10, 0)
        )[0]
        is False
    )


def test_outcome_mapping() -> None:
    def record(**kwargs: object) -> SimpleNamespace:
        base: dict[str, object] = {
            "channel": "telephone",
            "status": "failed",
            "end_reason": "",
            "transcript": [],
        }
        base.update(kwargs)
        return SimpleNamespace(**base)

    assert outcome_from_record(
        record(transcript=[SimpleNamespace(role="user")])
    ) == "connected"
    assert outcome_from_record(record(end_reason="no_answer")) == "no_answer"
    assert outcome_from_record(record(end_reason="rejected")) == "rejected"
    assert outcome_from_record(record(end_reason="invalid_number")) == "invalid"
    assert outcome_from_record(record(status="ended")) == "connected"
    assert outcome_from_record(record()) == "not_connected"
    assert outcome_from_record(record(channel="browser")) == "connected"


def test_settings_validation() -> None:
    with pytest.raises(ValidationError):
        OutboundSettings(call_window_start="21:00", call_window_end="09:00")
    with pytest.raises(ValidationError):
        OutboundSettings(timezone="Mars/Base")
    with pytest.raises(ValidationError):
        OutboundSettings(weekdays=[0])
    with pytest.raises(ValidationError):
        OutboundSettings(call_window_start="9:00")


async def test_contact_store_roundtrip(tmp_path) -> None:
    store = Store(tmp_path / "data")
    state = await store.contact_state("13800000000")
    assert state["attempts"] == 0 and state["do_not_call"] is False

    await store.begin_attempt("13800000000")
    await store.begin_attempt("13800000000")
    await store.finish_attempt("13800000000", "no_answer")
    state = await store.contact_state("13800000000")
    assert state["attempts"] == 2 and state["last_status"] == "no_answer"

    await store.set_do_not_call("13800000000", True, "客户要求停止联系")
    state = await store.contact_state("13800000000")
    assert state["do_not_call"] is True and state["do_not_call_reason"] == "客户要求停止联系"

    contacts = await store.list_contacts()
    assert contacts[0]["number"] == "13800000000" and contacts[0]["do_not_call"] is True


async def test_settings_preserve_outbound_when_omitted(tmp_path) -> None:
    store = Store(tmp_path / "data")
    first = AppSettings.model_validate({"outbound": {"enabled": True}})
    await store.save_settings(first)

    second = AppSettings.model_validate({"sales": {"goal": "测试目标"}})
    saved = await store.save_settings(second)
    assert saved.outbound.enabled is True
