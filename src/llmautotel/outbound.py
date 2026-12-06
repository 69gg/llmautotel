"""外呼策略：拨打时间段、累计次数、重拨间隔、接通状态与禁止营销名单。"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

CallOutcome = Literal[
    "dialing", "connected", "not_connected", "busy", "rejected", "invalid", "no_answer", "unknown"
]

OUTCOME_LABELS = {
    "dialing": "拨打中",
    "connected": "已接通",
    "not_connected": "未接通",
    "busy": "忙线",
    "rejected": "拒接",
    "invalid": "号码无效",
    "no_answer": "无人接听",
    "unknown": "未知",
}

_TIME_RE = r"^([01][0-9]|2[0-3]):[0-5][0-9]$"


class OutboundSettings(BaseModel):
    """外呼管理配置；默认关闭，关闭时保持原有手动外呼能力。"""

    model_config = ConfigDict(extra="forbid")
    enabled: bool = False
    timezone: str = "Asia/Shanghai"
    call_window_start: str = "09:00"
    call_window_end: str = "20:00"
    weekdays: list[int] = Field(default_factory=lambda: [1, 2, 3, 4, 5, 6, 7])
    max_attempts_per_contact: int = Field(default=3, ge=1, le=20)
    retry_interval_minutes: int = Field(default=240, ge=0, le=10080)
    retry_on_no_answer: bool = True
    retry_on_rejected: bool = False
    retry_on_invalid: bool = False

    @field_validator("timezone")
    @classmethod
    def validate_timezone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except Exception:
            raise ValueError("时区无效，例如 Asia/Shanghai") from None
        return value

    @field_validator("call_window_start", "call_window_end")
    @classmethod
    def validate_clock(cls, value: str) -> str:
        import re

        if not re.fullmatch(_TIME_RE, value):
            raise ValueError("拨打时间须为 HH:MM 格式")
        return value

    @field_validator("weekdays")
    @classmethod
    def validate_weekdays(cls, value: list[int]) -> list[int]:
        if not value or any(day < 1 or day > 7 for day in value):
            raise ValueError("工作日须为 1-7 的列表（1=周一）")
        return sorted(set(value))

    @model_validator(mode="after")
    def validate_window_order(self) -> "OutboundSettings":
        if self.call_window_start >= self.call_window_end:
            raise ValueError("拨打开始时间必须早于结束时间")
        return self


def now_local(policy: OutboundSettings, moment: datetime | None = None) -> datetime:
    return moment or datetime.now(ZoneInfo(policy.timezone))


def check_dial_allowed(
    policy: OutboundSettings,
    state: dict[str, Any],
    moment: datetime | None = None,
) -> tuple[bool, str]:
    """返回 (是否允许拨打, 拒绝原因)。未启用策略时保持手动外呼可用。"""
    if not policy.enabled:
        return True, ""
    now = now_local(policy, moment)
    if state.get("do_not_call"):
        return False, "该号码已登记禁止营销联系"
    if now.isoweekday() not in policy.weekdays:
        return False, "今天不在允许外呼的工作日"
    clock = now.strftime("%H:%M")
    if not (policy.call_window_start <= clock < policy.call_window_end):
        return False, f"不在允许拨打的时间段（{policy.call_window_start}-{policy.call_window_end}）"
    attempts = int(state.get("attempts") or 0)
    if attempts >= policy.max_attempts_per_contact:
        return False, "该号码已达累计拨打次数上限"
    last_at = state.get("last_attempt_at") or ""
    if last_at:
        try:
            last = datetime.fromisoformat(last_at)
        except ValueError:
            last = None
        if last is not None:
            if last.tzinfo is None:
                last = last.replace(tzinfo=now.tzinfo)
            elapsed_minutes = (now - last).total_seconds() / 60
            if policy.retry_interval_minutes and elapsed_minutes < policy.retry_interval_minutes:
                return False, f"距上次拨打不足 {policy.retry_interval_minutes} 分钟"
    status = str(state.get("last_status") or "")
    if status == "rejected" and not policy.retry_on_rejected:
        return False, "上次客户拒接，按策略不再外呼"
    if status == "invalid" and not policy.retry_on_invalid:
        return False, "号码无效，按策略不再外呼"
    if status == "no_answer" and not policy.retry_on_no_answer:
        return False, "上次无人接听，按策略不再外呼"
    return True, ""


def outcome_from_record(record: Any) -> CallOutcome:
    """把通话记录映射为外呼结果状态。"""
    transcript = getattr(record, "transcript", []) or []
    if any(getattr(entry, "role", "") == "user" for entry in transcript):
        return "connected"
    reason = str(getattr(record, "end_reason", "") or "").lower()
    status = str(getattr(record, "status", "") or "")
    if getattr(record, "channel", "browser") == "browser":
        return "connected"
    if reason in {"no_answer", "unanswered", "ring_timeout", "noanswer", "timeout"}:
        return "no_answer"
    if reason in {"busy"}:
        return "busy"
    if reason in {"rejected", "declined"}:
        return "rejected"
    if reason in {"invalid_number", "number_error", "invalid"}:
        return "invalid"
    if reason in {"connected", "active", "user_hangup", "ai_hangup"} or status == "ended":
        return "connected"
    if status == "failed":
        return "not_connected"
    return "unknown"
