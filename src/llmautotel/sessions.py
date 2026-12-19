"""多会话并发管理、WebRTC 协商和记录生命周期。"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from copy import deepcopy
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime
from functools import partial
from typing import TYPE_CHECKING, Any, Literal, Protocol
from uuid import uuid4

from aiortc import RTCIceServer
from fastapi import HTTPException

from llmautotel.knowledge import knowledge_models
from llmautotel.lead import LeadInfo, fallback_opening, generate_opening
from llmautotel.models import (
    COMPARISON_FIELDS,
    AppSettings,
    CallRecord,
    ComparisonPipeline,
    TokenUsage,
    TranscriptEntry,
    TurnLatency,
)
from llmautotel.openi import resolve_voice_settings
from llmautotel.outbound import check_dial_allowed, outcome_from_record
from llmautotel.profile import extract_profile, requests_no_contact
from llmautotel.store import Store
from llmautotel.telephony.incoming import IncomingCall
from llmautotel.telephony.settings import TelephonyProviderName

if TYPE_CHECKING:
    from pipecat.transports.smallwebrtc.connection import SmallWebRTCConnection
    from pipecat.transports.smallwebrtc.request_handler import SmallWebRTCRequestHandler
    from websockets.asyncio.client import ClientConnection

    from llmautotel.telephony.cloud import CloudReport
    from llmautotel.voice import VoiceCallbacks


def now() -> str:
    return datetime.now(UTC).isoformat()


class VoiceRuntime(Protocol):
    async def run(self) -> str: ...

    async def stop(self, reason: str = "user_hangup") -> None: ...


VoiceFactory = Callable[["SmallWebRTCConnection", AppSettings, "VoiceCallbacks"], VoiceRuntime]
PhoneFactory = Callable[
    [TelephonyProviderName, str, str, AppSettings, "VoiceCallbacks"], VoiceRuntime
]
IncomingFactory = Callable[[IncomingCall, str, AppSettings, "VoiceCallbacks"], VoiceRuntime]


def default_incoming_factory(
    incoming: IncomingCall,
    call_id: str,
    settings: AppSettings,
    callbacks: VoiceCallbacks,
) -> VoiceRuntime:
    from llmautotel.telephony.factory import create_incoming_session

    return create_incoming_session(incoming, call_id, settings, callbacks)


def default_phone_factory(
    provider: TelephonyProviderName,
    number: str,
    call_id: str,
    settings: AppSettings,
    callbacks: VoiceCallbacks,
) -> VoiceRuntime:
    from llmautotel.telephony.factory import create_phone_session

    return create_phone_session(provider, number, call_id, settings, callbacks)


def default_voice_factory(
    connection: SmallWebRTCConnection, settings: AppSettings, callbacks: VoiceCallbacks
) -> VoiceRuntime:
    from llmautotel.voice import VoiceSession

    return VoiceSession(connection, settings, callbacks)


def default_handler_factory(
    ice_servers: list[RTCIceServer] | None = None,
) -> SmallWebRTCRequestHandler:
    from pipecat.transports.smallwebrtc.request_handler import (
        ConnectionMode,
        SmallWebRTCRequestHandler,
    )

    return SmallWebRTCRequestHandler(
        connection_mode=ConnectionMode.SINGLE, ice_servers=ice_servers or []
    )


@dataclass
class ActiveCall:
    record: CallRecord
    settings: AppSettings
    handler: SmallWebRTCRequestHandler | None = None
    connection: SmallWebRTCConnection | None = None
    voice: VoiceRuntime | None = None
    task: asyncio.Task[None] | None = None
    watchdog: asyncio.Task[None] | None = None
    negotiating: bool = False
    closing: bool = False
    requested_reason: str | None = None
    error: str | None = None
    incoming: IncomingCall | None = None
    direct: ClientConnection | None = None


class SessionManager:
    def __init__(
        self,
        store: Store,
        *,
        connection_timeout_seconds: float = 30,
        max_concurrent_calls: int = 20,
        voice_factory: VoiceFactory = default_voice_factory,
        phone_factory: PhoneFactory = default_phone_factory,
        incoming_factory: IncomingFactory = default_incoming_factory,
        handler_factory: Callable[[], SmallWebRTCRequestHandler] | None = None,
        ice_servers: list[RTCIceServer] | None = None,
        seed_primary: bool = False,
    ) -> None:
        self.store = store
        self.seed_primary = seed_primary
        self._calls: dict[str, ActiveCall] = {}
        self._lock = asyncio.Lock()
        self._max_concurrent_calls = max(1, max_concurrent_calls)
        self._voice_factory = voice_factory
        self._phone_factory = phone_factory
        self._incoming_factory = incoming_factory
        self._ice_servers = deepcopy(ice_servers or [])
        self._handler_factory = handler_factory or partial(
            default_handler_factory, ice_servers=self._ice_servers
        )
        self._connection_timeout = connection_timeout_seconds

    @property
    def _active(self) -> ActiveCall | None:
        return next(reversed(self._calls.values()), None)

    def _phone_active_for(self, provider: str) -> ActiveCall | None:
        for active in reversed(self._calls.values()):
            if active.record.channel == "telephone" and active.record.provider == provider:
                return active
        return None

    def _voice_settings(self, settings: AppSettings, *, direct: bool = False) -> AppSettings:
        if self.seed_primary and not direct and settings.voice.pipeline != "seed_realtime":
            raise HTTPException(409, "主站仅提供 Seed-Realtime，请从启智页面开始自部署通话。")
        if settings.voice.pipeline == "gpu" and any(
            call.settings.voice.pipeline == "gpu"
            and call.record.provider not in {"aliyun", "tencent"}
            for call in self._calls.values()
        ):
            raise HTTPException(409, "启智 GPU 正在通话，请稍后再试或选择 Seed。")
        try:
            return resolve_voice_settings(settings, self.store.path.parent)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None

    async def _comparison(self, settings: AppSettings, account: str, call_id: str) -> AppSettings:
        source = await self.store.get_call(call_id)
        if source is None or source.account != account or source.channel != "browser":
            raise HTTPException(404, "找不到可对照的浏览器通话")
        if not source.ended_at or source.status != "ended":
            raise HTTPException(409, "请选择正常结束的通话进行对照")
        # 只还原业务和语音参数。端点、密钥、线路及企微配置始终来自当前服务器。
        if not source.can_compare:
            raise HTTPException(422, "请选择具备完整业务快照的启智或 Seed 通话")
        try:
            snapshot = AppSettings.model_validate(
                {k: source.settings[k] for k in COMPARISON_FIELDS}
            )
            day = (
                source.knowledge_date
                or datetime.fromisoformat(source.started_at).astimezone().date()
            )
        except (KeyError, ValueError):
            raise HTTPException(422, "原通话缺少完整业务快照，请重新试呼") from None
        snapshot.voice.gender_service_url = settings.voice.gender_service_url
        result = settings.model_copy(update={k: getattr(snapshot, k) for k in COMPARISON_FIELDS})
        result._knowledge_date = day
        return result

    async def start(
        self,
        *,
        account: str = "",
        lead: LeadInfo | None = None,
        pipeline: ComparisonPipeline | None = None,
        compare_with: str | None = None,
        direct: ClientConnection | None = None,
    ) -> dict[str, Any]:
        async with self._lock:
            if len(self._calls) >= self._max_concurrent_calls:
                raise HTTPException(409, "当前并发通话数已达上限，请稍后再试")
            business = await self.store.get_settings()
            if compare_with:
                if lead is not None:
                    raise HTTPException(422, "对照通话复用原线索，不能另传线索")
                business = await self._comparison(business, account, compare_with)
                if pipeline is None:
                    pipeline = (
                        "gpu" if business.voice.pipeline == "seed_realtime" else "seed_realtime"
                    )
            else:
                business._knowledge_date = date.today()
            if pipeline is not None:
                business.voice.pipeline = pipeline
            settings = self._voice_settings(business, direct=direct is not None)
            missing = settings.missing_call_fields()
            if missing:
                raise HTTPException(422, "请先配置：" + "、".join(missing))
            if not compare_with:
                if lead is None:
                    lead = await self.store.random_lead()
                settings = await self._with_lead(settings, lead, business=business)
            record = CallRecord(
                id=str(uuid4()),
                compare_with=compare_with,
                knowledge_date=settings._knowledge_date,
                started_at=now(),
                account=account,
                settings=settings.public(),
            )
            active = ActiveCall(
                record,
                settings.model_copy(deep=True),
                handler=self._handler_factory() if direct is None else None,
                direct=direct,
            )
            await self.store.save_call(record)
            self._calls[record.id] = active
            if direct is not None:
                active.task = asyncio.create_task(self._run_voice(active))
                return {"call": record.model_dump(mode="json")}
            active.watchdog = asyncio.create_task(self._watch_connection(active))
            return {
                "call": record.model_dump(mode="json"),
                "connection": {
                    "webrtcRequestParams": {"endpoint": f"/api/offer?call_id={record.id}"},
                    "iceConfig": {
                        "iceServers": [
                            {
                                key: value
                                for key, value in asdict(server).items()
                                if value is not None
                            }
                            for server in self._ice_servers
                        ]
                    },
                },
            }

    async def _with_lead(
        self, settings: AppSettings, lead: LeadInfo | None, *, business: AppSettings | None = None
    ) -> AppSettings:
        """两条语音链路都用同一个业务文本服务生成开场。"""
        target = lead if lead is not None else LeadInfo()
        generated = await generate_opening(business or settings, target)
        opening = generated or fallback_opening(settings, target)
        updates: dict[str, object] = {}
        if lead is not None:
            updates["lead"] = lead
        if settings.conversation.mode == "sales":
            updates["sales"] = settings.sales.model_copy(update={"opening": opening})
        else:
            updates["consultation"] = settings.consultation.model_copy(update={"opening": opening})
        return settings.model_copy(update=updates)

    async def start_phone(
        self,
        provider: TelephonyProviderName,
        number: str,
        *,
        account: str = "",
        lead: LeadInfo | None = None,
    ) -> dict[str, Any]:
        """按电话线路独立占槽，支持与浏览器多路语音通话并发。"""
        from llmautotel.telephony.factory import missing_phone_fields

        async with self._lock:
            if self._phone_active_for(provider) is not None:
                raise HTTPException(409, "当前电话线路已有通话进行中，请先挂断")
            if len(self._calls) >= self._max_concurrent_calls:
                raise HTTPException(409, "当前并发通话数已达上限，请稍后再试")
            business = await self.store.get_settings()
            settings = (
                self._voice_settings(business)
                if provider in {"asterisk", "freeswitch"}
                else business
            )
            if lead is None:
                lead = await self.store.get_lead(number)
            # 电话不随机猜测来电人身份：号码匹配不到线索时使用通用开场白。
            settings = await self._with_lead(settings, lead, business=business)
            if not getattr(settings.telephony, provider).enabled:
                raise HTTPException(422, "所选电话 provider 未启用")
            missing = missing_phone_fields(settings, provider)
            if missing:
                raise HTTPException(422, "请先配置：" + "、".join(missing))
            allowed, reason = check_dial_allowed(
                settings.outbound, await self.store.contact_state(number)
            )
            if not allowed:
                raise HTTPException(422, reason)
            if settings.outbound.enabled:
                await self.store.begin_attempt(number)
            record = CallRecord(
                id=str(uuid4()),
                started_at=now(),
                account=account,
                settings=settings.public(),
                channel="telephone",
                direction="outbound",
                provider=provider,
                destination=number,
                state="dialing",
            )
            active = ActiveCall(record, settings.model_copy(deep=True))
            await self.store.save_call(record)
            self._calls[record.id] = active
            active.task = asyncio.create_task(self._run_voice(active))
            return {"call": record.model_dump(mode="json")}

    async def accept_incoming(
        self,
        incoming: IncomingCall,
        *,
        listener_settings: AppSettings | None = None,
    ) -> CallRecord:
        """远端重试幂等；按电话线路独立占槽，可与浏览器通话并发。"""
        from llmautotel.telephony.factory import missing_phone_fields

        async with self._lock:
            settings = await self.store.get_settings()
            config = getattr(settings.telephony, incoming.provider)
            if not config.enabled or not config.inbound_enabled:
                raise HTTPException(403, "所选电话 provider 未启用来电接听")
            if listener_settings is not None and config != getattr(
                listener_settings.telephony, incoming.provider
            ):
                raise HTTPException(409, "线路配置正在更新，请稍后重试")
            existing = await self.store.get_phone_call(incoming.provider, None, incoming.remote_id)
            if existing is not None:
                if (
                    existing.direction != "inbound"
                    or existing.caller != incoming.caller
                    or existing.destination != incoming.destination
                ):
                    raise HTTPException(409, "来电会话标识不匹配")
                return existing
            if self._phone_active_for(incoming.provider) is not None:
                raise HTTPException(409, "当前电话线路已有通话进行中，请先挂断")
            if len(self._calls) >= self._max_concurrent_calls:
                raise HTTPException(409, "当前并发通话数已达上限，请稍后再试")
            if incoming.provider in {"asterisk", "freeswitch"}:
                settings = self._voice_settings(settings)
            missing = missing_phone_fields(settings, incoming.provider, direction="inbound")
            if missing:
                raise HTTPException(422, "请先配置：" + "、".join(missing))
            record = CallRecord(
                id=str(uuid4()),
                started_at=now(),
                account="inbound",
                settings=settings.public(),
                channel="telephone",
                direction="inbound",
                provider=incoming.provider,
                caller=incoming.caller,
                destination=incoming.destination,
                remote_id=incoming.remote_id,
                state="connecting",
            )
            active = ActiveCall(record, settings.model_copy(deep=True), incoming=incoming)
            await self.store.save_call(record)
            self._calls[record.id] = active
            active.task = asyncio.create_task(self._run_voice(active))
            return record.model_copy(deep=True)

    async def phone_runtime(self, provider: str, *, allow_closing: bool = False) -> VoiceRuntime:
        """暴露对应线路当前电话运行时；其网关自行认证并核对本通标识。"""
        async with self._lock:
            active = self._phone_active_for(provider)
            if active is None or (active.closing and not allow_closing):
                raise HTTPException(409, "此通电话已结束或已失效")
            if active.voice is None:
                raise HTTPException(503, "电话服务正在启动，请重试")
            return active.voice

    async def active_records(self) -> list[CallRecord]:
        async with self._lock:
            return [active.record.model_copy(deep=True) for active in self._calls.values()]

    async def active_record(self) -> CallRecord | None:
        async with self._lock:
            for active in reversed(self._calls.values()):
                if active.record.channel == "telephone":
                    return active.record.model_copy(deep=True)
            latest = self._active
            return latest.record.model_copy(deep=True) if latest else None

    async def _watch_connection(self, active: ActiveCall) -> None:
        await asyncio.sleep(self._connection_timeout)
        async with self._lock:
            expired = (
                self._calls.get(active.record.id) is active and active.record.status == "connecting"
            )
            if expired:
                active.error = "连接超时，请重新开始"
        if expired:
            await self.end(active.record.id, "connection_timeout")

    def _require_active(self, call_id: str) -> ActiveCall:
        active = self._calls.get(call_id)
        if active is None or active.closing:
            raise HTTPException(409, "此通对话已结束或已失效，请重新开始")
        return active

    async def offer(self, call_id: str, payload: dict[str, Any]) -> dict[str, str]:
        from pipecat.transports.smallwebrtc.request_handler import SmallWebRTCRequest

        async with self._lock:
            active = self._require_active(call_id)
            if active.handler is None:
                raise HTTPException(409, "电话通话不使用浏览器音频协商")
            if active.negotiating:
                raise HTTPException(409, "连接正在协商，请稍候")
            if active.connection and payload.get("pc_id") != active.connection.pc_id:
                raise HTTPException(409, "已有连接，请勿重复开始")
            if not active.connection and payload.get("pc_id"):
                raise HTTPException(400, "连接标识已失效")
            active.negotiating = True

        async def connected(connection: SmallWebRTCConnection) -> None:
            async with self._lock:
                if self._calls.get(active.record.id) is not active or active.closing:
                    await connection.disconnect()
                    return
                active.connection = connection
                active.task = asyncio.create_task(self._run_voice(active))

        try:
            answer = await active.handler.handle_web_request(
                SmallWebRTCRequest.from_dict(payload), connected
            )
            async with self._lock:
                valid = self._calls.get(active.record.id) is active and not active.closing
            if not valid:
                await active.handler.close()
                raise HTTPException(409, "对话已结束")
            if answer is None:
                raise RuntimeError("Missing WebRTC answer")
            return answer
        except HTTPException:
            raise
        except Exception:
            active.error = "连接协商失败，请重新开始"
            await self.end(call_id, "connection_failed")
            raise HTTPException(400, "连接协商失败，请重新开始") from None
        finally:
            active.negotiating = False

    async def patch(self, call_id: str, payload: dict[str, Any]) -> None:
        from pipecat.transports.smallwebrtc.request_handler import (
            IceCandidate,
            SmallWebRTCPatchRequest,
        )

        async with self._lock:
            active = self._require_active(call_id)
            if (
                active.handler is None
                or active.connection is None
                or payload["pc_id"] != active.connection.pc_id
            ):
                raise HTTPException(404, "连接不存在")
        try:
            await active.handler.handle_patch_request(
                SmallWebRTCPatchRequest(
                    pc_id=payload["pc_id"],
                    candidates=[IceCandidate(**candidate) for candidate in payload["candidates"]],
                )
            )
        except HTTPException:
            raise
        except Exception:
            active.error = "连接候选地址无效，请重新开始"
            await self.end(call_id, "connection_failed")
            raise HTTPException(400, "连接候选地址无效") from None

    async def _run_voice(self, active: ActiveCall) -> None:
        from llmautotel.voice import VoiceCallbacks

        async def on_state(state: str) -> None:
            async with self._lock:
                if self._calls.get(active.record.id) is not active:
                    return
                if not active.closing or state in {"ending", "ended"}:
                    active.record.state = state
                remote_id = getattr(active.voice, "remote_id", None)
                if isinstance(remote_id, str) and remote_id:
                    active.record.remote_id = remote_id
                if state == "ending":
                    active.closing = True
                    active.requested_reason = active.requested_reason or "ai_hangup"
                elif not active.closing and state != "ended":
                    if state not in {"connecting", "dialing", "ringing"}:
                        active.record.status = "active"
                await self.store.save_call(active.record)

        async def on_message(
            role: Literal["user", "assistant"], text: str, interrupted: bool, timestamp: str
        ) -> None:
            async with self._lock:
                if self._calls.get(active.record.id) is not active:
                    return
                active.record.transcript.append(
                    TranscriptEntry(
                        role=role, text=text, interrupted=interrupted, timestamp=timestamp
                    )
                )
                await self.store.save_call(active.record)
                if (
                    role == "user"
                    and active.record.channel == "telephone"
                    and active.record.direction == "outbound"
                    and active.record.destination
                    and requests_no_contact(text)
                ):
                    await self.store.set_do_not_call(
                        active.record.destination, True, "通话中客户要求停止联系"
                    )

        async def on_error(message: str) -> None:
            active.error = message

        async def on_latency(entry: TurnLatency) -> None:
            async with self._lock:
                if self._calls.get(active.record.id) is not active:
                    return
                active.record.latencies.append(entry)
                await self.store.save_call(active.record)

        async def on_usage(delta: TokenUsage) -> None:
            async with self._lock:
                if self._calls.get(active.record.id) is not active:
                    return
                active.record.usage = active.record.usage.add(delta)
                await self.store.save_call(active.record)

        async def on_gender(gender: str, confidence: float) -> None:
            async with self._lock:
                if self._calls.get(active.record.id) is not active:
                    return
                active.record.customer_gender = gender
                await self.store.save_call(active.record)

        reason = "disconnected"
        try:
            async with self._lock:
                if self._calls.get(active.record.id) is not active or active.closing:
                    return
            callbacks = VoiceCallbacks(
                on_state, on_message, on_error, on_latency, on_usage, on_gender
            )
            if active.direct is not None:
                from llmautotel.openi_page import DirectCall

                active.voice = DirectCall(
                    active.direct, active.record.id, active.settings, callbacks
                )
            elif active.incoming is not None:
                active.voice = self._incoming_factory(
                    active.incoming, active.record.id, active.settings, callbacks
                )
            elif active.record.channel == "telephone":
                assert active.record.provider is not None and active.record.destination is not None
                active.voice = self._phone_factory(
                    active.record.provider,
                    active.record.destination,
                    active.record.id,
                    active.settings,
                    callbacks,
                )
            else:
                assert active.connection is not None
                active.voice = self._voice_factory(active.connection, active.settings, callbacks)
            reason = await active.voice.run()
        except asyncio.CancelledError:
            reason = active.requested_reason or "server_shutdown"
        except Exception:
            active.error = active.error or "语音会话异常，请重新开始"
            reason = "internal_error"
        finally:
            try:
                if active.incoming is not None:
                    try:
                        if active.voice is None:
                            await active.incoming.close()
                        else:
                            active.incoming.release()
                    except Exception:
                        active.error = active.error or "来电资源清理失败，请确认远端状态"
            finally:
                # 远端清理完成后重抛取消，也必须持久化结束并释放单会话槽。
                await self._finish(active, active.requested_reason or reason)

    async def _finish(self, active: ActiveCall, reason: str) -> None:
        async with self._lock:
            if self._calls.get(active.record.id) is not active:
                return
            active.closing = True
        try:
            if active.handler is not None:
                await active.handler.close()
            if active.direct is not None:
                await active.direct.close()
        except Exception:
            active.error = active.error or "连接清理失败，请确认远端状态"
        finally:
            async with self._lock:
                if self._calls.get(active.record.id) is not active:
                    return
                active.record.ended_at = now()
                active.record.status = "failed" if active.error else "ended"
                active.record.state = active.record.status
                active.record.end_reason = active.error or active.requested_reason or reason
                await self.store.save_call(active.record)
                await self._persist_profile(active)
                if (
                    active.record.channel == "telephone"
                    and active.record.direction == "outbound"
                    and active.record.destination
                ):
                    try:
                        await self.store.finish_attempt(
                            active.record.destination, outcome_from_record(active.record)
                        )
                    except Exception:
                        pass
                self._calls.pop(active.record.id, None)
                if active.watchdog and active.watchdog is not asyncio.current_task():
                    active.watchdog.cancel()

    async def _persist_profile(self, active: ActiveCall) -> None:
        """通话结束后生成结构化客户档案；派生数据失败不影响收尾。"""
        try:
            profile = extract_profile(
                active.record.transcript,
                models=knowledge_models(active.settings.knowledge),
                call_status=_profile_call_status(active.record),
            )
            output = profile.to_output()
            await self.store.save_profile(active.record.id, output)
            # 客户明确要求停止联系时自动进入禁止营销名单。
            if (
                output.get("do_not_call")
                and active.record.channel == "telephone"
                and active.record.direction == "outbound"
                and active.record.destination
            ):
                await self.store.set_do_not_call(
                    active.record.destination, True, "通话中客户要求停止联系"
                )
        except Exception:
            # 档案生成不能覆盖已确认的通话结束状态。
            return

    async def end(self, call_id: str, reason: str = "user_hangup") -> CallRecord:
        async with self._lock:
            active = self._calls.get(call_id)
            if active is None:
                existing = await self.store.get_call(call_id)
                if existing is None:
                    raise HTTPException(404, "通话记录不存在")
                return existing
            active.closing = True
            active.requested_reason = active.requested_reason or reason
            active.record.state = "ending"
            await self.store.save_call(active.record)
        if active.voice:
            try:
                await active.voice.stop(reason)
            except Exception:
                # 停止失败仍须释放后台任务和槽位，不能把原始供应商异常写入记录。
                active.error = "停止通话失败，请确认远端电话或连接状态"
                if active.task and active.task is not asyncio.current_task():
                    active.task.cancel()
                    await asyncio.gather(active.task, return_exceptions=True)
        elif active.task:
            # 挂断可能发生在 SDP 返回后、语音任务首次运行之前。
            try:
                active.task.cancel()
                await asyncio.gather(active.task, return_exceptions=True)
            finally:
                if active.incoming is not None and active.voice is None:
                    try:
                        await active.incoming.close()
                    except Exception:
                        active.error = active.error or "来电资源清理失败，请确认远端状态"
                    finally:
                        await self._finish(active, reason)
        if active.handler is not None:
            try:
                await active.handler.close()
            except Exception:
                active.error = active.error or "连接清理失败，请确认远端状态"
        if active.task and not active.task.done() and active.task is not asyncio.current_task():
            if active.record.channel == "telephone":
                # 已被远端接受的创建请求可能迟到；电话 provider 自带请求和清理预算。
                # 收尾结束前保持槽位，不能用网页连接的5秒兜底截断远端回收。
                await asyncio.shield(active.task)
            else:
                try:
                    await asyncio.wait_for(asyncio.shield(active.task), timeout=5)
                except TimeoutError:
                    active.task.cancel()
                    await asyncio.gather(active.task, return_exceptions=True)
        await self._finish(active, reason)
        return active.record.model_copy(deep=True)

    async def delete(self, call_id: str) -> None:
        async with self._lock:
            if call_id in self._calls:
                raise HTTPException(409, "请先结束通话再删除记录")
            if not await self.store.delete_call(call_id):
                raise HTTPException(404, "通话记录不存在")

    async def update_cloud_history(self, provider: str, report: CloudReport) -> bool:
        """迟到最终回执只更新已有记录，保留本机先确定的结束原因。"""
        async with self._lock:
            record = await self.store.get_phone_call(provider, report.local_id, report.remote_id)
            if record is None or record.ended_at is None:
                return False
            if report.transcript:
                record.transcript = report.transcript
            record.remote_id = report.remote_id
            await self.store.save_call(record)
            return True

    async def close(self) -> None:
        records = await self.active_records()
        if records:
            await asyncio.gather(
                *(self.end(record.id, "server_shutdown") for record in records),
                return_exceptions=True,
            )


def _profile_call_status(record: CallRecord) -> str:
    """按是否有用户发言与外呼结果推断接通状态。"""
    if any(entry.role == "user" for entry in record.transcript):
        return "connected"
    if record.channel == "browser":
        return "connected"
    reason = (record.end_reason or "").lower()
    if reason in {"no_answer", "unanswered", "busy", "ring_timeout", "not_connected"}:
        return "not_connected"
    if reason in {"rejected", "declined"}:
        return "rejected"
    if reason in {"invalid_number", "number_error", "invalid"}:
        return "invalid"
    return "unknown"
