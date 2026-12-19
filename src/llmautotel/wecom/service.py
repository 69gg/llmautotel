"""企业微信（WeComPlease）后台事件监听、防抖合并与自动对话服务。"""

from __future__ import annotations

import asyncio
import re
from collections import deque
from copy import deepcopy
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from time import monotonic
from typing import Any
from uuid import uuid4

from loguru import logger
from openai import AsyncOpenAI

from llmautotel.dialogue import GUIDANCE_MARK, DialogueManager, wecom_sales_profile_text
from llmautotel.models import AppSettings, CallRecord, TokenUsage, TranscriptEntry
from llmautotel.profile import extract_profile, merge_profile, refresh_profile
from llmautotel.prompts import (
    WECOM_PRICE_QUESTION,
    check_wecom_contact_reply,
    check_wecom_price_reply,
    consultation_system_prompt,
    sales_system_prompt,
    wecom_contact_prompt,
    wecom_contact_topic,
)
from llmautotel.store import Store
from llmautotel.wecom.client import SwitchError, WeComGatewayClient, WeComGatewayError
from llmautotel.wecom.delivery import (
    MAX_ACTIVE_CHATS,
    MAX_AGE,
    MAX_PARALLEL,
    SLOW_SECONDS,
    Job,
    Journal,
    scope_for,
)
from llmautotel.wecom.llm import WeComLLMError, generate_wecom_reply
from llmautotel.wecom.settings import WeComSettings

_ECHO_WINDOW_SECONDS = 120.0


@dataclass(frozen=True)
class IncomingWeComMessage:
    event_id: int
    conversation: str
    conversation_id: str | None
    sender_id: str | None
    sender_name: str | None
    text: str
    is_group: bool
    mentioned_me: bool
    timestamp: str
    source: str
    native_delta: bool
    is_direct: bool = False
    extra_identifiers: tuple[str, ...] = ()


@dataclass
class _WeComSession:
    key: str
    conversation: str
    conversation_id: str | None
    record: CallRecord
    dialogue: DialogueManager
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    recent_sent: deque[tuple[float, str]] = field(default_factory=lambda: deque(maxlen=16))
    stopped_due_to_dnc: bool = False


@dataclass(frozen=True)
class _ConfirmedTarget:
    scope: str
    peer: str
    first: int
    title: str
    target: str
    submitted: float
    confirmed: float


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _extract_text_from_message(msg: dict[str, Any]) -> str:
    raw_text = str(msg.get("text") or "").strip()
    segments = msg.get("segments")
    if isinstance(segments, list) and segments:
        seg_types = [str(seg.get("type") or "") for seg in segments if isinstance(seg, dict)]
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
                elif seg_type in {"emoji", "face", "sticker"}:
                    parts.append("（客户发来一个表情）")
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
    # Native WeComPlease events can carry the conversation key solely in scope.
    scope = str(msg.get("scope") or "").strip()
    if not conversation_id and scope.startswith(("S:", "R:")):
        conversation_id = scope
    conversation = (
        str(fields.get("conversation_name") or "").strip() or scope or (conversation_id or "")
    )
    if not conversation:
        return None

    sender_id = (
        str(msg.get("user_id") or "").strip() or str(fields.get("sender_id") or "").strip() or None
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
        chat_type in {"group", "room"}
        or scope.startswith("R:")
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
        is_direct=not is_group
        and (
            (conversation_id or "").startswith("S:")
            or chat_type in {"private", "direct", "single", "p2p", "one_to_one"}
        ),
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


def _reply_parts(text: str) -> tuple[str, ...]:
    """Split a single completed answer at thought boundaries, never mid-token."""
    text = text.strip()
    if len(text) < 38 or "http://" in text or "https://" in text:
        return (text,)
    paragraphs = tuple(s.strip() for s in text.splitlines() if s.strip())
    if (
        len(paragraphs) in (2, 3)
        and min(map(len, paragraphs)) >= 8
        and all(p.endswith(("。", "！", "？", "?", "!")) for p in paragraphs[:-1])
    ):
        return paragraphs
    cuts = []
    quote = []
    pairs = {"“": "”", "（": "）", "「": "」", "(": ")"}
    for pos, char in enumerate(text, 1):
        if char in pairs:
            quote.append(pairs[char])
        elif quote and char == quote[-1]:
            quote.pop()
        if not quote and char in "。！？!?\n；，":
            cuts.append((pos, char))
    count = 3 if len(text) >= 110 else 2
    parts = []
    start = 0
    for left in range(count, 1, -1):
        best = None
        goal = start + (len(text) - start) / left
        for pos, char in cuts:
            if pos <= start or len(text[start:pos].strip()) < 10 or len(text[pos:].strip()) < 6:
                continue
            # Prefer the answer followed by its question, then a sentence
            # boundary. Allow a comma only for a long single sentence.
            if char == "，" and len(text) - start < 58:
                continue
            penalty = {"\n": -12, "，": 45, "；": 12, "？": 18, "?": 18}.get(char, 0)
            score = abs(pos - goal) + penalty
            if best is None or score < best[0]:
                best = (score, pos)
        if best is None:
            break
        pos = best[1]
        parts.append(text[start:pos].strip().rstrip("，；"))
        start = pos
    parts.append(text[start:].strip())
    return tuple(parts) if all(parts) else (text,)


def _delivery_parts(
    reply: str, settings: AppSettings, dialogue: DialogueManager
) -> tuple[str, ...]:
    if (
        settings.conversation.mode != "sales"
        or dialogue.do_not_call
        or dialogue.human_requested
        or dialogue.profile.confirmed_value("purchase_plan") == "already_bought"
    ):
        return (reply,)
    return _reply_parts(reply)


def _build_system_prompt(settings: AppSettings, *, wecom_text: str | None = None) -> str:
    if settings.conversation.mode == "consultation":
        return consultation_system_prompt(settings, auto_hangup=False, channel="wecom")
    return sales_system_prompt(settings, auto_hangup=False, channel="wecom", wecom_text=wecom_text)


def _strip_guessed_title(customer_text: str, reply: str) -> str:
    """Drop only a leading guessed form of address after a bare surname."""
    match = re.search(
        r"(?:^|[\s，,。！!])(?:我?姓|免贵姓)([\u4e00-\u9fff])(?=$|[\s，,。！!])",
        customer_text,
    )
    if not match or re.search(r"叫我|喊我|称呼我|先生|女士|老[\u4e00-\u9fff]就行", customer_text):
        return reply
    name = match[1]
    # A model may use the guessed title as the subject without a comma.
    # Limit this to direct address, preserving references to other people.
    titled = rf"^[老小]?{name}(?:先生|女士|总|哥|姐)"
    reply = re.sub(titled + r"(?=[您你])", "", reply, count=1)
    reply = re.sub(
        titled + r"(?=想|打算|准备|考虑|希望|平时|大概|这次|最在意|是想|看中)",
        "您",
        reply,
        count=1,
    )
    opening = (
        rf"^(?:好的|好嘞|行)?[，,\s]*[老小]?{name}(?:先生|女士|总|哥|姐)?"
        rf"(?:您好|你好|好)?(?:[，,。！!\s]+|$)"
    )
    return re.sub(opening, "", reply, count=1) or "您好"


_PERSONAL_VISIT = re.compile(
    r"我(?:到时(?:候)?|可以|来|会|亲自|能|就|再|在店里){0,3}"
    r"(?:(?:陪|带)[您你][^。？！!?\n]{0,16}(?:试驾|试车|试试|试一|看车|看实车|开一圈|转一圈)"
    r"|在店(?:里|门口)?等[您你]|现场接待[您你])"
)


def _strip_personal_visit_offer(reply: str) -> str:
    """Keep the useful advice if a draft also offers to be there in person."""
    if not _PERSONAL_VISIT.search(reply):
        return reply
    sentences = re.split(r"(?<=[。！？!?\n])", reply)
    kept = "".join(s for s in sentences if not _PERSONAL_VISIT.search(s)).strip()
    return kept or "我只能在线聊，现场接待得跟店里确认。"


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
        path = getattr(store, "path", None)
        self._journal = Journal(
            path.with_name("wecom-delivery.sqlite3") if isinstance(path, Path) else None
        )
        self._scope = ""
        self._switch_lock = asyncio.Lock()
        self._switching = bool(self._journal.switch_state()["active"])
        self._preview_owner: tuple[str, str, str] | None = None
        self._preview_until = 0.0
        self._desktop_lock = asyncio.Lock()
        self._wake = asyncio.Event()
        self._pump: asyncio.Task[None] | None = None
        self._workers: dict[str, asyncio.Task[str | None]] = {}
        self._draft_slots = asyncio.Semaphore(MAX_PARALLEL)
        self._phases: dict[str, str] = {}
        self._receipts: dict[str, asyncio.Event] = {}
        self._last_timings: dict[str, float] = {}
        self._last_submit = 0.0
        self._confirmed_target: _ConfirmedTarget | None = None
        self._alarm: str | None = None
        self._replay_until = 0
        self._sessions: dict[str, _WeComSession] = {}
        self._sim_sessions: dict[str, _WeComSession] = {}
        self._stats: dict[str, int] = {
            "received": 0,
            "replied": 0,
            "skipped": 0,
            "errors": 0,
        }

    def start(self) -> None:
        if self._switching:
            self._state = "switching"
            return
        if self._runner_task is not None and not self._runner_task.done():
            return
        self._stop_event.clear()
        self._runner_task = asyncio.create_task(self._supervise(), name="wecom-service")
        self._pump = asyncio.create_task(self._dispatch(), name="wecom-delivery")

    async def reconfigure(self) -> None:
        async with self._switch_lock:
            await self.close()
            self.start()

    def switch_status(self) -> dict[str, Any]:
        row = self._journal.switch_state()
        return {"active": bool(row["active"]), "revision": row["revision"]}

    async def switch_account(self, action: str, revision: str) -> dict[str, Any]:
        """Only explicit actions from the authenticated viewer may cross the pause barrier."""
        if self._switch_lock.locked() or self._desktop_lock.locked():
            raise SwitchError("busy")
        async with self._switch_lock, self._desktop_lock:
            row = self._journal.switch_state()
            if (
                row["revision"] != revision
                or action not in {"begin", "verify", "resume"}
                or (action == "begin") == bool(row["active"])
            ):
                raise SwitchError("stale")
            cfg = (await self._store.get_settings()).wecom
            gateway = scope_for(cfg.gateway_url, "")
            if action != "begin" and gateway != row["gateway"]:
                raise SwitchError("gateway_changed")
            client = WeComGatewayClient(cfg)
            try:
                await self._require_idle(client)
                if action == "begin":
                    self._journal.begin_switch(revision, self._scope, gateway)
                    self._switching = True
                    await self.close()
                    self._state = "switching"
                    self._alarm = self._last_error = None
                    self._preview_owner = None
                    return self.switch_status()
                if action == "verify":
                    self._preview_owner = None
                    self._journal.change_revision(revision)
                    owner = await client.current_owner()
                    self._preview_owner = owner
                    self._preview_until = monotonic() + 120
                    return {
                        **self.switch_status(),
                        "name": owner[2],
                        "suffix": owner[1][-4:],
                        "same": row["previous"] == scope_for(cfg.gateway_url, owner[1]),
                    }
                # Re-read identity after the operator has compared the preview to the desktop.
                if not self._preview_owner or monotonic() > self._preview_until:
                    raise SwitchError("expired")
                owner = self._preview_owner
                self._preview_owner = None
                if await client.current_owner() != owner:
                    raise SwitchError("changed")
                scope = scope_for(cfg.gateway_url, owner[1])
                changed = scope != row["previous"]
                if (self._journal.cursor(scope) or 0) > await client.message_head():
                    raise SwitchError("busy")
                active = await client.use_owner(owner, changed=changed)
                await self._require_idle(client)
                head = await client.message_head()
                self._journal.finish_switch(revision, scope, head, self._journal.clock())
                self._sessions.clear()
                self._sim_sessions.clear()
                self._last_timings.clear()
                if changed:
                    self._stats = dict.fromkeys(self._stats, 0)
                self._nickname = None
                self._apply_login_payload(active)
                self._bind(cfg.gateway_url)
                self._replay_until = head
                self._switching = False
                self._state = "connecting"
                self.start()
                return self.switch_status()
            except ValueError:
                raise SwitchError("busy") from None
            except WeComGatewayError:
                raise SwitchError("gateway") from None
            finally:
                await client.close()

    async def _require_idle(self, client: WeComGatewayClient) -> None:
        queue = await client.get_queue()
        if (
            queue.get("depth") != 0
            or queue.get("active")
            or self._workers
            or self._journal.any_outstanding()
        ):
            raise SwitchError("busy")

    async def close(self) -> None:
        self._stop_event.set()
        if self._runner_task is not None:
            self._runner_task.cancel()
            try:
                await self._runner_task
            except asyncio.CancelledError:
                pass
            self._runner_task = None
        tasks = list(self._workers.values())
        if self._pump is not None:
            tasks.append(self._pump)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self._pump = None
        self._workers.clear()
        self._phases.clear()
        self._receipts.clear()

    def _bind(self, url: str) -> None:
        active = scope_for(url, self._self_id or "")
        if self._scope and self._scope != active:
            self._confirmed_target = None
            self._sessions.clear()
            self._last_timings.clear()
            self._replay_until = 0
        self._scope = active
        self._last_event_id = self._journal.cursor(active) or 0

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
                    self._apply_login_payload(await client.get_login_info())
                    self._bind(wecom.gateway_url)
                    cursor = self._journal.cursor(self._scope)
                    stream_scope = self._scope
                    async for envelope in client.stream_events(after_message_id=cursor):
                        if self._stop_event.is_set():
                            break
                        if envelope.get("post_type") == "meta_event":
                            self._apply_login_payload(envelope.get("data") or {})
                        if scope_for(wecom.gateway_url, self._self_id or "") != stream_scope:
                            raise WeComGatewayError("登录身份已变化，重新读取对应的消息进度")
                        await self.handle_envelope(envelope, gateway=client)
                        if self._state != "connected":
                            self._state = "connected"
                            self._wake.set()
                            backoff = 2.0
                    self._state = "disconnected"
                    await self._wait_or_stop(backoff)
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

    def _apply_login_payload(self, info: dict[str, Any]) -> None:
        if "self_id" in info:
            self._self_id = str(info["self_id"]) if info["self_id"] else None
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
        if self._switching:
            return "switching"
        post_type = envelope.get("post_type")
        data = envelope.get("data") or {}
        if not isinstance(data, dict):
            return "ignored"
        if post_type == "meta_event":
            if envelope.get("sub_type") == "replay_error":
                raise WeComGatewayError("消息补读失败，未推进游标")
            self._apply_login_payload(data)
            head = data.get("message_head")
            if type(head) is int and head >= 0:
                settings = await self._store.get_settings()
                self._bind(settings.wecom.gateway_url)
                self._last_event_id = self._journal.initialize(self._scope, head)
                self._replay_until = head
                if self._last_event_id > head:
                    raise WeComGatewayError("消息进度超前，请核实网关实例")
            self._wake.set()
            return "meta_event"
        if post_type == "notice" and envelope.get("notice_type") == "task_update":
            if data.get("state") in {"submitted", "cancelled", "needs_review"}:
                rid = str(data.get("request_id") or "")
                if rid in self._receipts:
                    self._receipts[rid].set()
                self._journal.check_now(self._scope, rid)
                self._wake.set()
            return "notice"
        if post_type == "request":
            return await self._handle_friend_request_event(envelope, gateway=gateway)
        if post_type != "message":
            return "ignored"
        eid = data.get("event_id", envelope.get("event_id"))
        if type(eid) is not int or eid <= 0:
            logger.warning("WeCom event without a durable ID was excluded")
            return "invalid_event_id"
        settings = await self._store.get_settings()
        wecom = settings.wecom
        if self._switching:
            return "switching"
        self._bind(wecom.gateway_url)
        if eid <= self._last_event_id:
            return "duplicate"
        incoming = parse_incoming_message(envelope, self_id=self._self_id, nickname=self._nickname)
        reason = "ignored"
        key = ""
        if incoming:
            self._stats["received"] += 1
            key = self._session_key(incoming.conversation, incoming.conversation_id)
            session = self._sessions.get(key)
            reason = self._excluded(incoming, settings)
            if reason == "not_in_whitelist" and not self._safety_paused:
                # 入队前补查一次名片。恢复任务和发送前用最新名单复核。
                scope = self._scope
                identifiers = await self._lookup_profile_identifiers(
                    wecom=wecom,
                    gateway=gateway,
                    user_id=incoming.sender_id,
                    name=incoming.sender_name or incoming.conversation,
                )
                if self._switching or scope != self._scope:
                    return "switching"
                if eid <= self._last_event_id:
                    return "duplicate"
                if identifiers:
                    incoming = replace(
                        incoming,
                        extra_identifiers=(*incoming.extra_identifiers, *identifiers),
                    )
                    reason = self._excluded(incoming, settings)
            if session and self._is_recent_echo(session, incoming.text):
                reason = "echo"
            if self._journal.stopped(self._scope, key) or (session and session.stopped_due_to_dnc):
                reason = "do_not_call"
        old = False
        activated = self._journal.activated(self._scope)
        if incoming and not reason and activated and incoming.is_direct:
            expected = {self._self_id, incoming.sender_id}
            actual = set((incoming.conversation_id or "").removeprefix("S:").split("_"))
            if None in expected or len(expected) != 2 or actual != expected:
                reason = "different_account"
            elif not (data.get("message") or {}).get("sent_at"):
                reason = "missing_send_time"
        if incoming and not reason:
            try:
                stamp = datetime.fromisoformat(incoming.timestamp)
                if activated and (stamp.tzinfo is None or stamp.timestamp() < activated):
                    reason = "before_switch"
                if stamp.tzinfo is not None:
                    old = (datetime.now(UTC) - stamp).total_seconds() > MAX_AGE
            except ValueError:
                if activated:
                    reason = "missing_send_time"
                old = eid <= self._replay_until
        if reason == "before_switch":
            old = False
        attention = (
            "expired"
            if old
            else (reason if reason in {"safety_paused", "missing_send_time"} else "")
        )
        rid = self._journal.record(
            self._scope,
            eid,
            key,
            asdict(incoming) if incoming and (not reason or attention) else None,
            wecom.debounce_seconds,
            attention=attention,
        )
        self._last_event_id = eid
        self._wake.set()
        if attention:
            self._failure(attention, eid)
            return attention
        if reason:
            if incoming:
                self._stats["skipped"] += 1
            return reason
        # A follow-up should not have to wait behind other customers just to
        # discard an obsolete draft. Never cancel a running POST or a receipt.
        if self._phases.get(key) == "ready" and key in self._workers:
            self._workers[key].cancel()
        # Support explicit, non-streaming callers with no background runner.
        if self._pump is None and wecom.debounce_seconds <= 0:
            job = self._journal.get(rid)
            if job:
                while next_rid := await self._run_job(job, gateway):
                    rid = next_rid
                    job = self._journal.get(rid)
                    if not job:
                        return "not_submitted"
                final = self._journal.get(rid)
                return "replied" if final and final.state == "submitted" else "not_submitted"
        return "queued"

    def _excluded(self, item: IncomingWeComMessage, settings: AppSettings) -> str:
        if self._switching:
            return "switching"
        policy = settings.wecom
        if not policy.enabled or not policy.auto_reply:
            return "auto_reply_disabled"
        if (
            policy.reply_policy == "all"
            and not policy.allow_groups
            and not (item.is_group or item.is_direct)
        ):
            return "not_direct"
        allowed, reason = policy.allows_conversation(
            conversation=item.conversation,
            conversation_id=item.conversation_id,
            extra_identifiers=item.extra_identifiers,
            is_group=item.is_group,
            mentioned_me=item.mentioned_me,
        )
        if not allowed:
            return reason or "excluded"
        return "safety_paused" if self._safety_paused else ""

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
            async with self._desktop_lock:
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
        wecom: WeComSettings,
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
            if not isinstance(profile, dict):
                return []
            if user_id and profile.get("user_id") and str(profile["user_id"]) != user_id:
                return []
            if isinstance(fields, dict):
                if user_id and fields.get("id") and str(fields["id"]) != user_id:
                    return []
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

    def _failure(self, reason: str, event: int) -> None:
        self._stats["errors"] += 1
        self._last_error = f"企微消息 #{event} 需要核对 ({reason})"
        logger.warning("WeCom delivery requires attention event={} reason={}", event, reason)

    def _alert(self, value: str | None) -> None:
        if self._alarm != value:
            if value:
                logger.warning("WeCom delivery alert {}", value)
            elif self._alarm:
                logger.info("WeCom delivery alert cleared")
            self._alarm = value

    async def _dispatch(self) -> None:
        """Bound AI concurrency, serialize desktop work and use local timers when idle."""
        while not self._stop_event.is_set():
            self._wake.clear()
            delay = 15.0
            try:
                for key, task in list(self._workers.items()):
                    if task.done():
                        self._workers.pop(key)
                        self._phases.pop(key, None)
                        if not task.cancelled() and task.exception() is not None:
                            logger.error("WeCom worker error {}", type(task.exception()).__name__)
                online = (
                    self._state == "connected"
                    and self._login_state == "logged_in"
                    and self._self_id
                    and self._last_event_id >= self._replay_until
                )
                if self._scope and self._journal.has_work(self._scope):
                    if expired := self._journal.expire(self._scope):
                        self._stats["errors"] += expired
                        logger.warning(
                            "WeCom expired batches, manual follow-up required count={}", expired
                        )
                    if online and not self._safety_paused:
                        # Reserve a separate slot for receipt recovery, including
                        # when every normal chat is waiting for a busy desktop.
                        checking = sum(phase == "receipt" for phase in self._phases.values())
                        slots = MAX_ACTIVE_CHATS - (len(self._workers) - checking)
                        for receipts, limit in ((True, 1 - checking), (False, slots)):
                            for job in self._journal.candidates(
                                self._scope, set(self._workers), limit, receipts=receipts
                            ):
                                self._phases[job.peer] = "receipt" if receipts else "queued"
                                task = asyncio.create_task(self._run_job(job), name="wecom-reply")
                                self._workers[job.peer] = task
                                task.add_done_callback(lambda _: self._wake.set())
                        delay = 0.5
                    else:
                        delay = 3.0
                    review, age = self._journal.pressure(self._scope)
                    if review:
                        self._alert("receipt_review")
                    elif self._safety_paused or not online:
                        self._alert("offline_or_paused")
                    elif self._workers and self._alarm in {
                        "sending_disabled",
                        "gateway_needs_review",
                        "input_offline",
                        "admission_delayed",
                        "gateway_unavailable",
                    }:
                        pass
                    elif age >= SLOW_SECONDS:
                        self._alert("slow_queue")
                    elif not self._workers:
                        self._alert(None)
                else:
                    self._alert(
                        "offline_or_paused"
                        if self._state == "error"
                        or self._safety_paused
                        or (self._state == "connected" and self._login_state != "logged_in")
                        else None
                    )
            except Exception as exc:
                logger.error("WeCom dispatch failure {}", type(exc).__name__)
                self._alert("dispatch_error")
                delay = 5
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=delay)
            except TimeoutError:
                pass

    def _still_current(self, job: Job) -> bool:
        return (
            self._scope == job.scope
            and self._journal.current(job)
            and not self._stop_event.is_set()
            and (
                self._pump is None
                or (
                    self._state == "connected"
                    and self._self_id
                    and self._login_state == "logged_in"
                    and self._last_event_id >= self._replay_until
                )
            )
            and self._journal.clock() - job.created < MAX_AGE
        )

    async def _wait_turn(
        self, job: Job, latest: IncomingWeComMessage, client: WeComGatewayClient
    ) -> bool:
        """Read only gateway-local state. No repeated desktop captures, clicks or POSTs."""
        while self._still_current(job) and not self._safety_paused:
            try:
                queue = await client.get_queue()
                if queue.get("outbound_enabled") and queue.get("depth") == 0:
                    capabilities = await client.get_capabilities()
                    if capabilities.get("clipboard_ready"):
                        rate = await client.rate_status()
            except WeComGatewayError:
                # All three calls above are read-only and use gateway-local metadata.
                self._alert("gateway_unavailable")
                await asyncio.sleep(10)
                continue
            if not queue.get("outbound_enabled"):
                self._alert("sending_disabled")
                await asyncio.sleep(10)
                continue
            if queue.get("depth") != 0:
                state = (queue.get("active") or {}).get("state")
                blocked = state == "needs_review"
                self._alert("gateway_needs_review" if blocked else "gateway_busy")
                await asyncio.sleep(10 if blocked else 3)
                continue
            if not capabilities.get("clipboard_ready"):
                self._alert("input_offline")
                await asyncio.sleep(5)
                continue
            cfg = rate["config"]
            if cfg["enabled"]:
                quota = (
                    "id:" + latest.conversation_id
                    if latest.conversation_id
                    else latest.conversation
                )
                counts = rate["per_conversation_counts"]
                if rate["global_count"] >= cfg["global_per_minute"]:
                    self._alert("admission_delayed")
                    await asyncio.sleep(6)
                    continue
                if counts.get(quota, 0) >= cfg["per_conversation_per_minute"]:
                    self._journal.delay(job, "chat_quota", 15)
                    return False
                remaining = (
                    self._last_submit + float(cfg["min_interval_seconds"]) + 0.05 - monotonic()
                )
                if remaining > 0:
                    await asyncio.sleep(min(remaining, 6))
                    continue
            if self._alarm in {
                "gateway_busy",
                "sending_disabled",
                "gateway_needs_review",
                "input_offline",
                "admission_delayed",
                "gateway_unavailable",
            }:
                self._alert(None)
            return True
        return False

    def _attention(self, job: Job, reason: str, state: str = "attention") -> None:
        if self._journal.finish(job, state, reason):
            self._failure(reason, job.first)

    def _hold(self, job: Job, reason: str) -> None:
        if job.state != "review":
            self._failure(reason, job.first)
        # A late gateway event can wake this read-only check sooner.
        delay = min(600, 15 * 2 ** min(self._journal.attempts(job.rid), 6))
        self._journal.delay(job, reason, delay, review=True)
        self._alert("receipt_review")

    async def _run_job(self, job: Job, gateway: WeComGatewayClient | None = None) -> str | None:
        client = gateway
        try:
            settings = await self._store.get_settings()
            if job.scope != scope_for(settings.wecom.gateway_url, self._self_id or ""):
                return
            items = [IncomingWeComMessage(**data) for data in job.items]
            latest = items[-1]
            session = self._get_or_create_session(
                settings=settings,
                conversation=latest.conversation,
                conversation_id=latest.conversation_id,
                store_map=self._sessions,
            )
            async with session.lock:
                if job.state != "pending":
                    client = gateway or WeComGatewayClient(settings.wecom)
                    receipt = await client.get_receipt(job.rid)
                    result = receipt.get("state")
                    if result == "submitted":
                        return await self._accepted(job, session, items, job.reply, None)
                    elif result == "cancelled":
                        self._attention(job, "cancelled", "cancelled")
                    else:
                        self._hold(
                            job, "needs_review" if result == "needs_review" else "late_receipt"
                        )
                    return
                if not self._still_current(job):
                    return
                if (
                    self._excluded(latest, settings)
                    or self._journal.stopped(job.scope, job.peer)
                    or session.stopped_due_to_dnc
                    or self._is_recent_echo(session, latest.text)
                ):
                    self._journal.finish(job, "skipped", "policy")
                    self._stats["skipped"] += 1
                    return
                remaining = ()
                if job.reply:
                    # The prior receipt released an already generated part.
                    # Still pass it through all normal admission and target checks.
                    if settings.conversation.mode != "sales" or not latest.is_direct:
                        self._journal.finish(job, "skipped", "policy_changed")
                        return
                    reply, usage, stop = job.reply, None, False
                    started = drafted = monotonic()
                else:
                    # Never add stale drafts or unconfirmed text to live history.
                    preview = _WeComSession(
                        session.key,
                        session.conversation,
                        session.conversation_id,
                        session.record.model_copy(deep=True),
                        deepcopy(session.dialogue),
                    )
                    async with self._draft_slots:
                        if not self._still_current(job) or self._safety_paused:
                            return
                        self._phases[job.peer] = "drafting"
                        started = monotonic()
                        reply, usage = await self._generate_for_session(
                            session=preview,
                            settings=settings,
                            user_text_for_llm="\n".join(_format_user_turn(item) for item in items),
                            raw_customer_text="\n".join(item.text for item in items),
                            persist=False,
                        )
                        drafted = monotonic()
                    stop = preview.dialogue.do_not_call
                    if reply and latest.is_direct and not latest.is_group:
                        parts = _delivery_parts(reply, settings, preview.dialogue)
                        reply, remaining = parts[0], parts[1:]
                if not self._still_current(job):
                    return
                if not reply or not reply.strip():
                    self._attention(job, "empty_reply")
                    return
                self._phases[job.peer] = "ready"
                async with self._desktop_lock:
                    self._phases[job.peer] = "preparing"
                    if not self._still_current(job):
                        return
                    client = gateway or WeComGatewayClient(settings.wecom)
                    if not await self._wait_turn(job, latest, client):
                        return
                    if not self._still_current(job):
                        return
                    admitted = monotonic()
                    title, target = latest.conversation, None
                    prior, self._confirmed_target = self._confirmed_target, None
                    if latest.source == "native" and latest.is_direct:
                        cid, sender = latest.conversation_id or "", latest.sender_id or ""
                        if (
                            job.reply
                            and prior
                            and prior.scope == job.scope
                            and prior.peer == job.peer
                            and prior.first == job.first
                            and prior.submitted == self._last_submit
                            and admitted - prior.confirmed < 3.0
                            and admitted - prior.submitted < 20.0
                        ):
                            await client.confirm_continuation(
                                cid, sender, self._self_id or "", prior.title
                            )
                            title, target = prior.title, prior.target
                        else:
                            title, target = await client.direct_target(cid, sender)
                    current = await self._store.get_settings()
                    if (
                        self._scope != job.scope
                        or self._excluded(latest, current)
                        or current.conversation.mode != settings.conversation.mode
                        or job.scope != scope_for(current.wecom.gateway_url, self._self_id or "")
                        or self._sessions.get(job.peer) is not session
                        or self._is_recent_echo(session, latest.text)
                    ):
                        self._journal.finish(job, "skipped", "policy_changed")
                        return
                    if not self._still_current(job):
                        return
                    if not self._journal.begin(job, reply, stop=stop, remaining=remaining):
                        return
                    self._phases[job.peer] = "sending"
                    signal = self._receipts[job.rid] = asyncio.Event()
                    submitted = self._last_submit = monotonic()
                    try:
                        receipt = await client.send_message(
                            conversation=title,
                            conversation_id=latest.conversation_id,
                            target_id=target,
                            text=reply,
                            allow_search=target is None,
                            request_id=job.rid,
                        )
                    except WeComGatewayError as exc:
                        if exc.status_code == 429 and (
                            "Outbound rate limit exceeded" in str(exc)
                            or "Desktop queue full" in str(exc)
                        ):
                            self._attention(job, "gateway_rejected")
                            return
                        raise
                    result = await client.wait_receipt(job.rid, receipt, changed=signal)
                    if result == "submitted" and target and (remaining or job.reply):
                        self._confirmed_target = _ConfirmedTarget(
                            job.scope, job.peer, job.first, title, target, submitted, monotonic()
                        )
                # Final transcript persistence belongs to this conversation,
                # and must not occupy the only foreground desktop.
                self._phases[job.peer] = "saving"
                if result == "submitted":
                    if self._scope == job.scope:
                        self._last_timings = {
                            "draft": round(drafted - started, 2),
                            "wait": round(admitted - drafted, 2),
                            "verify": round(submitted - admitted, 2),
                            "receipt": round(monotonic() - submitted, 2),
                        }
                    return await self._accepted(job, session, items, reply, usage)
                elif result == "cancelled":
                    self._attention(job, "cancelled", "cancelled")
                else:
                    self._hold(job, "needs_review" if result == "needs_review" else "late_receipt")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            stored = self._journal.get(job.rid)
            if stored and stored.state in ("inflight", "review"):
                # The POST may already have reached the desktop, even on a network timeout.
                self._hold(job, "unknown_receipt")
            elif stored and stored.state == "pending":
                reason = (
                    "model_error"
                    if isinstance(exc, WeComLLMError)
                    else (
                        "target_unverified"
                        if isinstance(exc, WeComGatewayError)
                        else "preparation_error"
                    )
                )
                self._attention(job, reason)
            logger.warning(
                "WeCom delivery event={} step failed ({})", job.first, type(exc).__name__
            )
        finally:
            self._receipts.pop(job.rid, None)
            if job.peer not in self._workers:
                self._phases.pop(job.peer, None)
            if gateway is None and client is not None:
                await client.close()

    async def _accepted(
        self,
        job: Job,
        session: _WeComSession,
        items: list[IncomingWeComMessage],
        reply: str,
        usage: TokenUsage | None,
    ) -> str | None:
        accepted = self._journal.acknowledge(job)
        if accepted is None:
            return
        first, next_rid = accepted
        if first:
            text = "\n".join(item.text for item in items)
            session.record.transcript.append(
                TranscriptEntry(role="user", text=text, timestamp=items[-1].timestamp)
            )
            session.dialogue.observe("user", text)
            self._stats["replied"] += 1
        session.recent_sent.append((monotonic(), reply.strip()))
        self._record_assistant_turn(session, reply, usage)
        if session.dialogue.do_not_call:
            session.stopped_due_to_dnc = True
        self._last_error = None
        await self._persist_session(session)
        return next_rid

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

        max_ctx = settings.wecom.max_context_messages
        history_entries = session.record.transcript[-max_ctx:]
        active_sales = (
            settings.conversation.mode == "sales"
            and not session.dialogue.do_not_call
            and not session.dialogue.human_requested
            and session.dialogue.profile.confirmed_value("purchase_plan") != "already_bought"
        )
        contact = wecom_contact_topic(raw_customer_text) if active_sales else ""
        previous = next(
            (e.text for e in reversed(history_entries[:-1]) if e.role == "assistant"), ""
        )
        if contact:
            system_prompt = wecom_contact_prompt(settings, contact)
            if contact == "store" and not re.search(r"[?？]", previous):
                guidance = (
                    GUIDANCE_MARK + "\n先回答是什么店、在哪一带，再主动接一个轻松的小话题，"
                    "比如‘您之前去过那一带吗？’。一句就够，不问预算，不猜来过店。"
                )
            else:
                guidance = (
                    GUIDANCE_MARK + "\n只回眼前这句，像在微信里说话。一两句说完就停。"
                    "不反问，不问称呼，不推销，不给选项。前面介绍过自己就别重复，除非对方再问。"
                )
        else:
            system_prompt = _build_system_prompt(settings, wecom_text=raw_customer_text)
            guidance = session.dialogue.guidance()
        if active_sales and not contact:
            if raw_customer_text.strip() == "（客户发来一个表情）":
                guidance += "\n只收到表情，顺着前文轻松回应。初次打招呼只回“嗨👋”，不用提问。"
            elif not previous:
                guidance += (
                    "\n初次接话。有具体问题就先答。对方还没谈到车，不问称呼或买车需求。"
                    "不假设双方之前联系过。"
                )
            elif "？" in previous or "?" in previous:
                guidance += (
                    "\n省掉寒暄。对方主动谈起用车需求，"
                    "可以顺着细节再问一步，别跳到不相干的资料项。"
                    "如果客户已经把具体困难说清了，先给一条实用建议让他接话。"
                    "没接上个问题就别追着问，想结束就收住。"
                )
            else:
                guidance += (
                    "\n接着当前话题聊。对方愿意聊但话题快说完时，顺着刚聊的一个细节，"
                    "主动抛一个轻松、容易接的话题。比如问路时聊地标，聊通勤时问路况。"
                    "对方没兴趣、在质疑或要收尾就不另开话题。"
                )
            guidance += (
                "\n只聊眼前这一件事，日常一两句。长回复每个意思一段，用换行分开，不加编号。"
                "客户问车、问价就可以主动了解需求。只问身份、来意时先解释并停下。"
                "没问就不列配置、库存、优惠或金融方案。不承诺自己到场陪同或安排试驾。"
                "追问只问一件事。"
                "已经聊到用途或实际顾虑，就用这个细节建议怎么试车，合适时主动问哪天方便来试驾。"
                "对方没空或想缓缓就给他空间，不重复邀约。"
            )
            if WECOM_PRICE_QUESTION.search(raw_customer_text):
                guidance += (
                    "\n问价先报对应指导价，车系给起价。简短说有优惠、实际价格到店谈。"
                    "对方愿意聊，接着问一句‘您大概什么时候想用上车？’。"
                    "时间已知，顺着预算或用途聊；需求清楚就主动约一次针对性试驾。"
                    "别列车型表，不复述报价数字，不解释内部限制。明确只要价格或不想聊就不问。"
                )
                if previous and "指导价" in previous:
                    guidance += (
                        "\n刚报过指导价。如果仍在问同一款的优惠或落地价，不再报一遍。"
                        "如‘这款有优惠，具体能省多少得看当天的政策。’"
                        "已经邀请过到店就不用每轮都邀约。"
                    )
            else:
                guidance += (
                    "\n这轮没直接问价格。用客户的预算帮助判断选哪款，直接给理由，不复述金额、"
                    "不插入指导价或促销。比较车型时可以顺口问落地预算。"
                )
            if re.search(r"没时间|没空|不方便|不来|不去|来不了|去不了|改天再说", raw_customer_text):
                guidance += (
                    "\n对方暂时不方便，尊重他的安排。还有问题就先答；只是推迟见面，"
                    "随口应一句就够了，比如‘行，先忙哈’。不提改期、不换日期、不继续推荐。"
                )
            elif re.search(
                r"试驾|试车|试试|可以试|能试|约上|预约|有空|周[末六日天]|明天去", raw_customer_text
            ):
                guidance += (
                    "\n客户聊到试驾或到店，先看他愿不愿来。愿意就顺着问一个合适的时段。"
                    "如果问能否安排某天试驾，说明试驾车和时段还得跟店里确认，别说能安排或已预约。"
                    "说没时间就不催、不换个日期追问。"
                )
            if "姓" in raw_customer_text:
                guidance += (
                    "\n对方只给了姓，没指定称呼时，回复中完全省略姓氏。不加先生、女士、哥或总。"
                    "已经聊起车就直接接着聊，不再问好。"
                )
            if previous and re.fullmatch(
                r"(?:哦+|嗯+|噢+|好吧|这样啊|原来如此|是的|对啊|没去过|去过)[。！!~～\s]*",
                raw_customer_text.strip(),
            ):
                guidance += (
                    "\n对方简短接了一句。先看上文，回答了你的问题就接着那个答案聊。刚认识、"
                    "没有拒绝或想结束的意思时，主动找一个轻松的话题，别用‘有需要随时找我’把话聊死。"
                    "例如聊完门店，可以问‘您平时也喜欢看车吗？’。没接上一个问题就别再问同一个。"
                    "一个‘嗯’不代表答应试驾。刚提过没空、不感兴趣或不想聊，简短收住。"
                )
            guidance += (
                "\n按客户这句话的口气接。确认称呼、道谢、说忙或告别，没别的问题时，"
                "短短一句就够了，不用另起话题或问需求。若同时问了车或价格，先回答实际问题。"
                "称呼看客户自己怎么说，别把他喊你的称呼用回他身上。上句喊过了，这句就省掉。"
                "别把称呼和‘您’叠在一起。不要补‘随时找我’。"
            )
        messages: list[dict[str, str]] = [{"role": "system", "content": system_prompt}]
        if settings.conversation.mode == "sales":
            # Keep the turn-specific instruction in the same system message.
            messages[0]["content"] += "\n\n" + guidance
        else:
            messages.append({"role": "system", "content": guidance})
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
            if persist:
                self._stats["errors"] += 1
                self._last_error = str(exc)
                await self._persist_session(session)
            raise

        if settings.conversation.mode == "sales" and reply:
            if contact:
                reply = check_wecom_contact_reply(contact, reply)
            for entry in reversed(history_entries):
                if entry.role == "user" and re.search(r"姓|叫我|喊我|称呼我|别叫", entry.text):
                    if "姓" in entry.text:
                        reply = _strip_guessed_title(entry.text, reply)
                    break
            reply = _strip_personal_visit_offer(reply)
            if active_sales and not contact:
                reply = check_wecom_price_reply(settings, reply, raw_customer_text)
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
        transcript = session.record.transcript
        if settings.conversation.mode == "sales":
            # Use the same intent matching as the individual turns, without
            # changing the actual transcript saved or shown to the model.
            transcript = [
                e.model_copy(update={"text": wecom_sales_profile_text(e.text)})
                if e.role == "user"
                else e
                for e in transcript
            ]
        extracted = extract_profile(transcript, models=models, call_status="connected")
        merge_profile(session.dialogue.profile, extracted)
        session.dialogue.profile.wechat_intent.set("accepted", source="system", confirmed=True)
        refresh_profile(session.dialogue.profile)
        await self._store.save_call(session.record)
        await self._store.save_profile(session.record.id, session.dialogue.profile.to_output())

    async def delivery_status(self) -> dict[str, Any]:
        """Local metrics only. Never fetch the desktop or expose message contents."""
        cfg = (await self._store.get_settings()).wecom
        info = self._journal.summary(self._scope)
        info.update(
            account_switch=self.switch_status(),
            alert=self._alarm,
            workers=len(self._workers),
            active_chats=sum(p != "receipt" for p in self._phases.values()),
            chat_limit=MAX_ACTIVE_CHATS,
            draft_limit=MAX_PARALLEL,
            drafting=sum(p == "drafting" for p in self._phases.values()),
            ready=sum(p in {"ready", "preparing"} for p in self._phases.values()),
            last_seconds=self._last_timings.copy(),
            checkpoint=self._journal.cursor(self._scope),
            state=self._state,
            auto_reply=bool(cfg.enabled and cfg.auto_reply and not self._switching),
            running=bool(self._pump and not self._pump.done()),
        )
        return info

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
            "auto_reply": wecom.auto_reply and not self._switching,
            "delivery": await self.delivery_status(),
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
        if self._switching:
            raise WeComGatewayError("换号期间请从换号面板核验", status_code=409)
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
            async with self._desktop_lock:
                if self._switching:
                    raise WeComGatewayError("换号期间暂停发送", status_code=409)
                scope, through = self._scope, self._last_event_id
                result = await client.send_message(
                    conversation=conversation,
                    conversation_id=conversation_id,
                    text=text,
                    allow_search=True,
                    dry_run=dry_run,
                )
                if not dry_run and result.get("state") in {"queued", "processing", "submitted"}:
                    self._last_submit = monotonic()
                    self._journal.reset_peer(
                        scope, self._session_key(conversation, conversation_id), through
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
            parts = _delivery_parts(reply, settings, session.dialogue)
            for idx, part in enumerate(parts):
                self._record_assistant_turn(session, part, usage if idx == 0 else None)
            return {
                "conversation": conversation,
                "reply": reply,
                "parts": list(parts),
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
        self._journal.reset_peer(self._scope, key)
        session.record.status = "ended"
        session.record.state = "ended"
        session.record.ended_at = _now_iso()
        session.record.end_reason = "wecom_reset"
        await self._persist_session(session)
        return True
