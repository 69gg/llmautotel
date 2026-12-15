"""企业微信（WeComPlease）后台事件监听、防抖合并与自动对话服务。"""

from __future__ import annotations

import asyncio
from collections import deque
from dataclasses import dataclass, field
from datetime import UTC, datetime
from time import monotonic
from typing import Any
from uuid import uuid4

from loguru import logger
from openai import AsyncOpenAI

from llmautotel.dialogue import DialogueManager
from llmautotel.models import AppSettings, CallRecord, TokenUsage, TranscriptEntry
from llmautotel.profile import extract_profile, merge_profile, refresh_profile
from llmautotel.prompts import consultation_system_prompt, sales_system_prompt
from llmautotel.store import Store
from llmautotel.wecom.client import WeComGatewayClient, WeComGatewayError
from llmautotel.wecom.llm import WeComLLMError, generate_wecom_reply

_ECHO_WINDOW_SECONDS = 120.0
_RECENT_EVENT_MAX = 512


@dataclass(frozen=True)
class IncomingWeComMessage:
    event_id: int
    conversation: str
    conversation_id: str | None
    sender_id: str | None
    sender_name: str | None
    extra_identifiers: tuple[str, ...]
    text: str
    is_group: bool
    mentioned_me: bool
    timestamp: str
    source: str
    native_delta: bool


@dataclass
class _WeComSession:
    key: str
    conversation: str
    conversation_id: str | None
    record: CallRecord
    dialogue: DialogueManager
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    pending: list[IncomingWeComMessage] = field(default_factory=list)
    debounce_task: asyncio.Task[None] | None = None
    recent_sent: deque[tuple[float, str]] = field(default_factory=lambda: deque(maxlen=16))
    stopped_due_to_dnc: bool = False


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _extract_text_from_message(msg: dict[str, Any]) -> str:
    raw_text = str(msg.get("text") or "").strip()
    segments = msg.get("segments")
    if isinstance(segments, list) and segments:
        seg_types = [
            str(seg.get("type") or "")
            for seg in segments
            if isinstance(seg, dict)
        ]
        if seg_types and all(t == "system" for t in seg_types):
            return ""
        if not raw_text:
            parts: list[str] = []
            for seg in segments:
                if not isinstance(seg, dict):
                    continue
                seg_type = str(seg.get("type") or "")
                data = seg.get("data") if isinstance(seg.get("data"), dict) else {}
                if seg_type == "text":
                    piece = str(data.get("text") or "").strip()
                    if piece:
                        parts.append(piece)
                elif seg_type == "image":
                    parts.append("（客户发来一张图片）")
                elif seg_type == "voice":
                    parts.append("（客户发来一段语音）")
                elif seg_type == "video":
                    parts.append("（客户发来一段视频）")
                elif seg_type == "file":
                    fname = str(data.get("name") or data.get("filename") or "").strip()
                    parts.append(f"（客户发来文件：{fname}）" if fname else "（客户发来一个文件）")
                elif seg_type == "link":
                    title = str(data.get("title") or "").strip()
                    label = f"（客户分享链接：{title}）" if title else "（客户分享了一条链接）"
                    parts.append(label)
            raw_text = " ".join(parts).strip()
    return raw_text


def parse_incoming_message(
    envelope: dict[str, Any],
    *,
    self_id: str | None = None,
    nickname: str | None = None,
) -> IncomingWeComMessage | None:
    """将 WeComPlease `message` 事件解析为入站客户消息；非客户新消息返回 None。"""
    if envelope.get("post_type") != "message":
        return None
    data = envelope.get("data")
    if not isinstance(data, dict):
        return None
    change = str(data.get("change") or envelope.get("sub_type") or "")
    if change and change != "insert":
        return None
    msg = data.get("message")
    if not isinstance(msg, dict):
        return None
    source = str(msg.get("source") or "")
    if source == "submitted":
        return None
    native_delta = bool(data.get("native_delta", False))
    if source == "native" and not native_delta:
        return None

    fields = msg.get("fields") if isinstance(msg.get("fields"), dict) else {}
    conversation_id = str(fields.get("conversation_id") or "").strip() or None
    conversation = (
        str(fields.get("conversation_name") or "").strip()
        or str(msg.get("scope") or "").strip()
        or (conversation_id or "")
    )
    if not conversation:
        return None

    sender_id = (
        str(msg.get("user_id") or "").strip()
        or str(fields.get("sender_id") or "").strip()
        or None
    )
    sender_name = str(fields.get("sender_name") or "").strip() or None

    # 排除本账号自己发出的消息
    if self_id and sender_id and sender_id == self_id:
        return None
    if not self_id and nickname and sender_name and sender_name == nickname:
        return None
    if str(fields.get("is_self") or "").lower() in {"1", "true", "yes"}:
        return None

    text = _extract_text_from_message(msg)
    if not text:
        return None

    chat_type = str(fields.get("chat_type") or "").lower()
    group_type = str(fields.get("group_type") or "").lower()
    is_group = (
        chat_type == "group"
        or group_type in {"internal", "external"}
        or (conversation_id is not None and conversation_id.startswith("R:"))
    )

    mentioned_me = False
    segments = msg.get("segments")
    if isinstance(segments, list):
        for seg in segments:
            if not isinstance(seg, dict):
                continue
            if seg.get("type") in {"mention", "at"}:
                seg_data = seg.get("data") if isinstance(seg.get("data"), dict) else {}
                target_uid = str(seg_data.get("user_id") or seg_data.get("qq") or "").strip()
                target_name = str(seg_data.get("name") or "").strip()
                if self_id and target_uid and target_uid == self_id:
                    mentioned_me = True
                elif nickname and target_name and target_name == nickname:
                    mentioned_me = True
    if not mentioned_me and nickname and f"@{nickname}" in text:
        mentioned_me = True

    event_id_raw = data.get("event_id", envelope.get("event_id", 0))
    event_id = int(event_id_raw) if isinstance(event_id_raw, int) else 0
    timestamp = str(msg.get("sent_at") or msg.get("observed_at") or _now_iso())

    extra_ids = tuple(
        str(val).strip()
        for key in (
            "sender_id",
            "sender_name",
            "alias",
            "acctid",
            "wechat_id",
            "wxid",
            "remark",
            "nickname",
        )
        if (val := fields.get(key)) and str(val).strip()
    )
    if sender_id and sender_id not in extra_ids:
        extra_ids = (*extra_ids, sender_id)

    return IncomingWeComMessage(
        event_id=event_id,
        conversation=conversation,
        conversation_id=conversation_id,
        sender_id=sender_id,
        sender_name=sender_name,
        extra_identifiers=extra_ids,
        text=text,
        is_group=is_group,
        mentioned_me=mentioned_me,
        timestamp=timestamp,
        source=source,
        native_delta=native_delta,
    )


def _format_user_turn(item: IncomingWeComMessage) -> str:
    if item.is_group:
        sender = item.sender_name or item.sender_id or "群成员"
        ctx_id = item.conversation_id or item.conversation
        return f"{sender}在{item.conversation}(id:{ctx_id})于{item.timestamp}发送了：{item.text}"
    return item.text


def _build_system_prompt(settings: AppSettings) -> str:
    if settings.conversation.mode == "consultation":
        return consultation_system_prompt(settings, auto_hangup=False, channel="wecom")
    return sales_system_prompt(settings, auto_hangup=False, channel="wecom")


class WeComService:
    """管理 WeComPlease 长连接订阅、白名单过滤、防抖回复与会话落库。"""

    def __init__(
        self,
        store: Store,
        *,
        llm_client: AsyncOpenAI | None = None,
    ) -> None:
        self._store = store
        self._llm_client = llm_client
        self._runner_task: asyncio.Task[None] | None = None
        self._stop_event = asyncio.Event()
        self._state: str = "disabled"
        self._last_error: str | None = None
        self._last_event_id: int = 0
        self._self_id: str | None = None
        self._nickname: str | None = None
        self._login_state: str = "unknown"
        self._safety_paused: bool = False
        self._seen_events: deque[int] = deque(maxlen=_RECENT_EVENT_MAX)
        self._seen_event_set: set[int] = set()
        self._sessions: dict[str, _WeComSession] = {}
        self._sim_sessions: dict[str, _WeComSession] = {}
        self._stats: dict[str, int] = {
            "received": 0,
            "replied": 0,
            "skipped": 0,
            "errors": 0,
        }

    def start(self) -> None:
        if self._runner_task is not None and not self._runner_task.done():
            return
        self._stop_event.clear()
        self._runner_task = asyncio.create_task(self._supervise(), name="wecom-service")

    async def reconfigure(self) -> None:
        await self.close()
        self.start()

    async def close(self) -> None:
        self._stop_event.set()
        if self._runner_task is not None:
            self._runner_task.cancel()
            try:
                await self._runner_task
            except asyncio.CancelledError:
                pass
            self._runner_task = None
        for session in list(self._sessions.values()):
            if session.debounce_task is not None and not session.debounce_task.done():
                session.debounce_task.cancel()
                try:
                    await session.debounce_task
                except asyncio.CancelledError:
                    pass
                session.debounce_task = None

    def _remember_event(self, event_id: int) -> bool:
        if event_id <= 0:
            return True
        if event_id in self._seen_event_set:
            return False
        if len(self._seen_events) >= _RECENT_EVENT_MAX:
            oldest = self._seen_events.popleft()
            self._seen_event_set.discard(oldest)
        self._seen_events.append(event_id)
        self._seen_event_set.add(event_id)
        if event_id > self._last_event_id:
            self._last_event_id = event_id
        return True

    async def _supervise(self) -> None:
        backoff = 2.0
        while not self._stop_event.is_set():
            try:
                settings = await self._store.get_settings()
                wecom = settings.wecom
                if not wecom.enabled:
                    self._state = "disabled"
                    self._last_error = None
                    await self._wait_or_stop(5.0)
                    continue
                if not wecom.gateway_url or not wecom.token_value():
                    self._state = "incomplete"
                    self._last_error = "请填写企微网关地址和 API 令牌"
                    await self._wait_or_stop(5.0)
                    continue

                self._state = "connecting"
                self._last_error = None
                client = WeComGatewayClient(wecom)
                try:
                    await self._sync_login_snapshot(client)
                    # 首次连接不传 after_message_id，仅收实时消息；断线重连后带上上次已处理游标补发
                    cursor = self._last_event_id if self._last_event_id > 0 else None
                    async for envelope in client.stream_events(after_message_id=cursor):
                        if self._stop_event.is_set():
                            break
                        if self._state != "connected":
                            self._state = "connected"
                            backoff = 2.0
                        await self.handle_envelope(envelope, gateway=client)
                finally:
                    await client.close()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._state = "error"
                self._last_error = str(exc) or exc.__class__.__name__
                logger.warning("WeComPlease WS disconnected: {}", self._last_error)
            if not self._stop_event.is_set():
                await self._wait_or_stop(backoff)
                backoff = min(backoff * 1.8, 30.0)

    async def _wait_or_stop(self, seconds: float) -> None:
        try:
            await asyncio.wait_for(self._stop_event.wait(), timeout=seconds)
        except TimeoutError:
            pass

    async def _sync_login_snapshot(self, client: WeComGatewayClient) -> None:
        try:
            info = await client.get_login_info()
            self._apply_login_payload(info)
        except WeComGatewayError:
            pass

    def _apply_login_payload(self, info: dict[str, Any]) -> None:
        if info.get("self_id"):
            self._self_id = str(info["self_id"])
        if info.get("nickname"):
            self._nickname = str(info["nickname"])
        if info.get("login_state"):
            self._login_state = str(info["login_state"])
        if "safety_paused" in info:
            self._safety_paused = bool(info["safety_paused"])

    async def handle_envelope(
        self,
        envelope: dict[str, Any],
        *,
        gateway: WeComGatewayClient | None = None,
    ) -> str:
        """处理单条 WeComPlease 事件信封，返回处理结果标签（便于测试与观测）。"""
        post_type = str(envelope.get("post_type") or "")
        if post_type == "meta_event":
            data = envelope.get("data")
            if isinstance(data, dict):
                self._apply_login_payload(data)
                msg_head = data.get("message_head")
                if isinstance(msg_head, int) and msg_head > self._last_event_id:
                    self._last_event_id = msg_head
            return "meta_event"

        if post_type == "request":
            return await self._handle_friend_request_event(envelope, gateway=gateway)

        if post_type != "message":
            return "ignored"

        incoming = parse_incoming_message(
            envelope,
            self_id=self._self_id,
            nickname=self._nickname,
        )
        if incoming is None:
            return "ignored"
        if not self._remember_event(incoming.event_id):
            return "duplicate"

        self._stats["received"] += 1
        settings = await self._store.get_settings()
        wecom = settings.wecom
        if not wecom.auto_reply:
            self._stats["skipped"] += 1
            return "auto_reply_disabled"
        if self._safety_paused:
            self._stats["skipped"] += 1
            return "safety_paused"

        extra_ids = list(incoming.extra_identifiers)
        if (
            wecom.reply_policy == "whitelist"
            and not wecom.allows_conversation(
                conversation=incoming.conversation,
                conversation_id=incoming.conversation_id,
                extra_identifiers=extra_ids,
                is_group=incoming.is_group,
                mentioned_me=incoming.mentioned_me,
            )[0]
        ):
            # 尝试向 WeComPlease 缓存名片补查微信号/别名/备注，以支持按个微微信号配置白名单
            extra_ids.extend(
                await self._lookup_profile_identifiers(
                    wecom=wecom,
                    gateway=gateway,
                    user_id=incoming.sender_id,
                    name=incoming.sender_name or incoming.conversation,
                )
            )

        allowed, reason = wecom.allows_conversation(
            conversation=incoming.conversation,
            conversation_id=incoming.conversation_id,
            extra_identifiers=extra_ids,
            is_group=incoming.is_group,
            mentioned_me=incoming.mentioned_me,
        )
        if not allowed:
            self._stats["skipped"] += 1
            return reason

        session = self._get_or_create_session(
            settings=settings,
            conversation=incoming.conversation,
            conversation_id=incoming.conversation_id,
            store_map=self._sessions,
        )
        if self._is_recent_echo(session, incoming.text):
            self._stats["skipped"] += 1
            return "echo"
        if session.stopped_due_to_dnc:
            self._stats["skipped"] += 1
            return "do_not_call"

        session.pending.append(incoming)
        if wecom.debounce_seconds <= 0:
            await self._flush_session(session, gateway=gateway)
            return "replied"

        if session.debounce_task is not None and not session.debounce_task.done():
            session.debounce_task.cancel()
        session.debounce_task = asyncio.create_task(
            self._debounced_flush(session, wecom.debounce_seconds, gateway=gateway),
            name=f"wecom-flush-{session.key}",
        )
        return "queued"

    async def _handle_friend_request_event(
        self,
        envelope: dict[str, Any],
        *,
        gateway: WeComGatewayClient | None = None,
    ) -> str:
        settings = await self._store.get_settings()
        if not settings.wecom.auto_approve_friend_requests or self._safety_paused:
            return "request_ignored"
        data = envelope.get("data")
        if not isinstance(data, dict):
            return "request_ignored"
        flag = str(data.get("flag") or data.get("request_key") or "").strip() or None
        client = gateway or WeComGatewayClient(settings.wecom)
        owns_client = gateway is None
        try:
            await client.handle_friend_request(decision="approve", flag=flag)
            welcome = settings.wecom.welcome_message.strip()
            applicant = str(data.get("applicant") or data.get("name") or "").strip()
            if welcome and applicant:
                await client.send_message(conversation=applicant, text=welcome)
            return "request_approved"
        except WeComGatewayError as exc:
            self._stats["errors"] += 1
            self._last_error = str(exc)
            return "request_error"
        finally:
            if owns_client:
                await client.close()

    def _session_key(self, conversation: str, conversation_id: str | None) -> str:
        return (conversation_id or conversation).strip().casefold()

    def _get_or_create_session(
        self,
        *,
        settings: AppSettings,
        conversation: str,
        conversation_id: str | None,
        store_map: dict[str, _WeComSession],
    ) -> _WeComSession:
        key = self._session_key(conversation, conversation_id)
        existing = store_map.get(key)
        if existing is not None:
            existing.conversation = conversation
            if conversation_id:
                existing.conversation_id = conversation_id
            return existing
        record = CallRecord(
            id=f"wecom-{uuid4().hex[:12]}",
            started_at=_now_iso(),
            status="active",
            state="active",
            channel="wecom",
            direction="inbound",
            caller=conversation,
            provider="wecomplease",
            remote_id=conversation_id,
            settings=settings.public(),
        )
        session = _WeComSession(
            key=key,
            conversation=conversation,
            conversation_id=conversation_id,
            record=record,
            dialogue=DialogueManager(settings, channel="wecom"),
        )
        store_map[key] = session
        return session

    async def _lookup_profile_identifiers(
        self,
        *,
        wecom: Any,
        gateway: WeComGatewayClient | None,
        user_id: str | None,
        name: str | None,
    ) -> list[str]:
        if not user_id and not name:
            return []
        if gateway is None and (not wecom.gateway_url or not wecom.token_value()):
            return []
        client = gateway or WeComGatewayClient(wecom)
        if not hasattr(client, "get_cached_profile"):
            return []
        owns_client = gateway is None
        found: list[str] = []
        try:
            profile = await client.get_cached_profile(user_id=user_id, name=name)
            fields = profile.get("fields") if isinstance(profile, dict) else None
            if isinstance(fields, dict):
                for key in (
                    "alias",
                    "acctid",
                    "wechat_id",
                    "wxid",
                    "remark",
                    "nickname",
                    "name",
                    "微信号",
                    "备注",
                ):
                    val = fields.get(key)
                    if isinstance(val, str) and val.strip():
                        found.append(val.strip())
            if isinstance(profile, dict):
                for key in ("user_id", "name", "text"):
                    val = profile.get(key)
                    if isinstance(val, str) and val.strip():
                        found.append(val.strip())
        except WeComGatewayError:
            pass
        finally:
            if owns_client:
                await client.close()
        return found

    def _is_recent_echo(self, session: _WeComSession, text: str) -> bool:
        now = monotonic()
        normalized = text.strip()
        while session.recent_sent and now - session.recent_sent[0][0] > _ECHO_WINDOW_SECONDS:
            session.recent_sent.popleft()
        return any(sent == normalized for _, sent in session.recent_sent)

    async def _debounced_flush(
        self,
        session: _WeComSession,
        delay: float,
        *,
        gateway: WeComGatewayClient | None = None,
    ) -> None:
        try:
            await asyncio.sleep(delay)
            await self._flush_session(session, gateway=gateway)
        except asyncio.CancelledError:
            return

    async def _flush_session(
        self,
        session: _WeComSession,
        *,
        gateway: WeComGatewayClient | None = None,
    ) -> str | None:
        async with session.lock:
            if not session.pending:
                return None
            batch = list(session.pending)
            session.pending.clear()

            settings = await self._store.get_settings()
            combined_text = "\n".join(_format_user_turn(item) for item in batch)
            raw_customer_text = "\n".join(item.text for item in batch)
            reply, usage = await self._generate_for_session(
                session=session,
                settings=settings,
                user_text_for_llm=combined_text,
                raw_customer_text=raw_customer_text,
                persist=True,
            )
            if not reply:
                return None

            client = gateway or WeComGatewayClient(settings.wecom)
            owns_client = gateway is None
            try:
                await client.send_message(
                    conversation=session.conversation,
                    conversation_id=session.conversation_id,
                    text=reply,
                    allow_search=True,
                )
            except WeComGatewayError as exc:
                self._stats["errors"] += 1
                self._last_error = str(exc)
                logger.warning("Failed to send WeCom reply to {}: {}", session.conversation, exc)
                return None
            finally:
                if owns_client:
                    await client.close()

            session.recent_sent.append((monotonic(), reply.strip()))
            self._record_assistant_turn(session, reply, usage)
            if session.dialogue.do_not_call:
                session.stopped_due_to_dnc = True
            await self._persist_session(session)
            self._stats["replied"] += 1
            return reply

    async def _generate_for_session(
        self,
        *,
        session: _WeComSession,
        settings: AppSettings,
        user_text_for_llm: str,
        raw_customer_text: str,
        persist: bool,
    ) -> tuple[str, TokenUsage | None]:
        session.record.transcript.append(
            TranscriptEntry(role="user", text=raw_customer_text, timestamp=_now_iso())
        )
        session.dialogue.observe("user", raw_customer_text)
        session.record.settings = settings.public()

        system_prompt = _build_system_prompt(settings)
        guidance = session.dialogue.guidance()
        max_ctx = settings.wecom.max_context_messages
        history_entries = session.record.transcript[-max_ctx:]
        messages: list[dict[str, str]] = [
            {"role": "system", "content": system_prompt},
            {"role": "system", "content": guidance},
        ]
        for idx, entry in enumerate(history_entries):
            content = (
                user_text_for_llm
                if idx == len(history_entries) - 1 and entry.role == "user"
                else entry.text
            )
            messages.append({"role": entry.role, "content": content})

        try:
            reply, usage = await generate_wecom_reply(
                settings,
                messages,
                client=self._llm_client,
            )
        except WeComLLMError as exc:
            self._stats["errors"] += 1
            self._last_error = str(exc)
            if persist:
                await self._persist_session(session)
            raise

        return reply, usage

    def _record_assistant_turn(
        self,
        session: _WeComSession,
        reply: str,
        usage: TokenUsage | None,
    ) -> None:
        session.record.transcript.append(
            TranscriptEntry(role="assistant", text=reply, timestamp=_now_iso())
        )
        session.dialogue.observe("assistant", reply)
        if usage is not None:
            session.record.usage = session.record.usage.add(usage)

    async def _persist_session(self, session: _WeComSession) -> None:
        # 同步用完整转写刷新客户档案（保留企微已建立微信联系的特征）
        settings = await self._store.get_settings()
        models = [m.name for m in settings.knowledge.models if m.name.strip()]
        extracted = extract_profile(
            session.record.transcript, models=models, call_status="connected"
        )
        merge_profile(session.dialogue.profile, extracted)
        session.dialogue.profile.wechat_intent.set("accepted", source="system", confirmed=True)
        refresh_profile(session.dialogue.profile)
        await self._store.save_call(session.record)
        await self._store.save_profile(session.record.id, session.dialogue.profile.to_output())

    async def status(self) -> dict[str, Any]:
        settings = await self._store.get_settings()
        wecom = settings.wecom
        gateway_reachable = False
        login_info: dict[str, Any] | None = None
        capabilities: dict[str, Any] | None = None
        push_status: dict[str, Any] | None = None
        gateway_error: str | None = None

        if wecom.gateway_url and wecom.token_value():
            client = WeComGatewayClient(wecom)
            try:
                login_info = await client.get_login_info()
                self._apply_login_payload(login_info)
                gateway_reachable = True
                try:
                    capabilities = await client.get_capabilities()
                except WeComGatewayError:
                    capabilities = None
                try:
                    push_status = await client.get_push_status()
                except WeComGatewayError:
                    push_status = None
            except WeComGatewayError as exc:
                gateway_error = str(exc)
            finally:
                await client.close()

        return {
            "enabled": wecom.enabled,
            "auto_reply": wecom.auto_reply,
            "reply_policy": wecom.reply_policy,
            "state": self._state,
            "gateway_reachable": gateway_reachable,
            "gateway_error": gateway_error,
            "last_error": self._last_error,
            "last_event_id": self._last_event_id,
            "login_info": login_info,
            "capabilities": {
                "outbound_enabled": capabilities.get("outbound_enabled"),
                "clipboard_ready": capabilities.get("clipboard_ready"),
                "readonly_ready": capabilities.get("readonly_ready"),
                "console_backend": capabilities.get("console_backend"),
            }
            if isinstance(capabilities, dict)
            else None,
            "push_status": push_status,
            "active_conversations": [
                {
                    "conversation": s.conversation,
                    "conversation_id": s.conversation_id,
                    "record_id": s.record.id,
                    "message_count": len(s.record.transcript),
                    "stage": s.dialogue.stage.value,
                    "lead_level": s.dialogue.profile.lead_level,
                    "do_not_call": s.stopped_due_to_dnc,
                }
                for s in self._sessions.values()
            ],
            "stats": dict(self._stats),
        }

    async def list_conversations(self) -> dict[str, Any]:
        settings = await self._store.get_settings()
        wecom = settings.wecom
        visible: list[dict[str, Any]] = []
        cached: list[dict[str, Any]] = []
        error: str | None = None
        if wecom.gateway_url and wecom.token_value():
            client = WeComGatewayClient(wecom)
            try:
                try:
                    res = await client.get_conversations()
                    items = res.get("conversations") or res.get("items") or []
                    if isinstance(items, list):
                        visible = items
                except WeComGatewayError as exc:
                    error = str(exc)
                try:
                    res_cached = await client.get_cached_conversations(limit=50)
                    items_cached = res_cached.get("conversations") or res_cached.get("items") or []
                    if isinstance(items_cached, list):
                        cached = items_cached
                except WeComGatewayError:
                    pass
            finally:
                await client.close()
        return {
            "visible": visible,
            "cached": cached,
            "active_sessions": [s.conversation for s in self._sessions.values()],
            "error": error,
        }

    async def refresh_login(self, *, inspect_self_profile: bool = False) -> dict[str, Any]:
        settings = await self._store.get_settings()
        client = WeComGatewayClient(settings.wecom)
        try:
            info = await client.refresh_login_info(inspect_self_profile=inspect_self_profile)
            self._apply_login_payload(info)
            return info
        finally:
            await client.close()

    async def send_manual(
        self,
        *,
        conversation: str,
        text: str,
        conversation_id: str | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        settings = await self._store.get_settings()
        client = WeComGatewayClient(settings.wecom)
        try:
            result = await client.send_message(
                conversation=conversation,
                conversation_id=conversation_id,
                text=text,
                allow_search=True,
                dry_run=dry_run,
            )
        finally:
            await client.close()
        if not dry_run:
            session = self._get_or_create_session(
                settings=settings,
                conversation=conversation,
                conversation_id=conversation_id,
                store_map=self._sessions,
            )
            session.recent_sent.append((monotonic(), text.strip()))
        return result

    async def simulate_reply(
        self,
        *,
        conversation: str,
        text: str,
        reset: bool = False,
    ) -> dict[str, Any]:
        """离线模拟企微客户来信并调用文本 LLM 生成回复（不向真实企微发送）。"""
        settings = await self._store.get_settings()
        key = self._session_key(conversation, None)
        if reset:
            self._sim_sessions.pop(key, None)
        session = self._get_or_create_session(
            settings=settings,
            conversation=conversation,
            conversation_id=None,
            store_map=self._sim_sessions,
        )
        async with session.lock:
            reply, usage = await self._generate_for_session(
                session=session,
                settings=settings,
                user_text_for_llm=text,
                raw_customer_text=text,
                persist=False,
            )
            self._record_assistant_turn(session, reply, usage)
            return {
                "conversation": conversation,
                "reply": reply,
                "stage": session.dialogue.stage.value,
                "profile": session.dialogue.profile.to_output(),
                "usage": usage.model_dump(mode="json") if usage else None,
                "message_count": len(session.record.transcript),
            }

    async def reset_conversation(self, conversation: str) -> bool:
        key = self._session_key(conversation, None)
        session = self._sessions.pop(key, None)
        if session is None:
            return False
        if session.debounce_task is not None and not session.debounce_task.done():
            session.debounce_task.cancel()
        session.record.status = "ended"
        session.record.state = "ended"
        session.record.ended_at = _now_iso()
        session.record.end_reason = "wecom_reset"
        await self._persist_session(session)
        return True
