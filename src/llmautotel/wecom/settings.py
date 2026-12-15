"""企业微信（WeComPlease 网关）配置模型；令牌从不进入公开输出。"""

from __future__ import annotations

from typing import Any, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator, model_validator

WeComReplyPolicy = Literal["whitelist", "all"]


def _clean_name_list(values: list[str]) -> list[str]:
    result: list[str] = []
    seen: set[str] = set()
    for raw in values:
        item = raw.strip()
        if not item:
            continue
        key = item.casefold()
        if key in seen:
            continue
        seen.add(key)
        result.append(item)
    return result


class WeComSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    gateway_url: str = "http://127.0.0.1:8091"
    api_token: SecretStr | None = None
    timeout_seconds: float = Field(default=15.0, ge=2.0, le=120.0)
    auto_reply: bool = True
    reply_policy: WeComReplyPolicy = "whitelist"
    allowed_conversations: list[str] = Field(default_factory=list, max_length=200)
    blocked_conversations: list[str] = Field(default_factory=list, max_length=200)
    allow_groups: bool = False
    reply_on_mention_only: bool = True
    debounce_seconds: float = Field(default=2.0, ge=0.0, le=30.0)
    max_context_messages: int = Field(default=20, ge=2, le=100)
    auto_approve_friend_requests: bool = False
    welcome_message: str = Field(default="", max_length=2000)
    custom_instructions: str = Field(default="", max_length=8000)

    @model_validator(mode="before")
    @classmethod
    def drop_readonly_markers(cls, value: Any) -> Any:
        if isinstance(value, dict) and "api_token_set" in value:
            cleaned = dict(value)
            cleaned.pop("api_token_set", None)
            return cleaned
        return value

    @field_validator("gateway_url")
    @classmethod
    def validate_gateway_url(cls, value: str) -> str:
        value = value.strip().rstrip("/")
        if not value:
            return value
        parsed = urlsplit(value)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            raise ValueError("企微网关地址须使用 http 或 https")
        try:
            parsed.port
        except ValueError:
            raise ValueError("企微网关地址中的端口须为有效数字，范围为 0 至 65535") from None
        if parsed.username or parsed.password or parsed.query or parsed.fragment:
            raise ValueError("企微网关地址不能包含凭据、查询参数或片段；请单独填写 API 令牌")
        return value

    @field_validator("allowed_conversations", "blocked_conversations")
    @classmethod
    def normalize_conversations(cls, value: list[str]) -> list[str]:
        return _clean_name_list(value)

    def token_value(self) -> str:
        return self.api_token.get_secret_value().strip() if self.api_token is not None else ""

    def preserve_secrets(self, current: WeComSettings) -> None:
        if "api_token" not in self.model_fields_set:
            self.api_token = current.api_token

    def public(self) -> dict[str, Any]:
        result = self.model_dump(mode="json", exclude={"api_token"})
        result["api_token_set"] = bool(self.token_value())
        return result

    def private(self) -> dict[str, Any]:
        result = self.model_dump(mode="json")
        result["api_token"] = self.api_token.get_secret_value() if self.api_token else None
        return result

    def allows_conversation(
        self,
        *,
        conversation: str,
        conversation_id: str | None = None,
        extra_identifiers: list[str] | tuple[str, ...] = (),
        is_group: bool = False,
        mentioned_me: bool = False,
    ) -> tuple[bool, str]:
        """判断当前会话与消息是否允许自动回复。"""
        candidates = {
            item.strip().casefold()
            for item in (conversation, conversation_id or "", *extra_identifiers)
            if item and item.strip()
        }
        blocked = {item.casefold() for item in self.blocked_conversations}
        if candidates & blocked:
            return False, "blocked_conversation"
        if is_group:
            if not self.allow_groups:
                return False, "groups_disabled"
            if self.reply_on_mention_only and not mentioned_me:
                return False, "group_not_mentioned"
        if self.reply_policy == "whitelist":
            allowed = {item.casefold() for item in self.allowed_conversations}
            if not allowed:
                return False, "whitelist_empty"
            if not (candidates & allowed):
                return False, "not_in_whitelist"
        return True, "allowed"
