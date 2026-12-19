"""HTTP 服务和同源前端。"""

import asyncio
import hmac
import json
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Literal
from uuid import uuid4

import uvicorn
from fastapi import FastAPI, HTTPException, Request, Response, UploadFile
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, RedirectResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from loguru import logger
from pydantic import BaseModel, Field

from llmautotel.auth import configured_accounts, resolve_account
from llmautotel.brochure import BrochureError, extract_brochure
from llmautotel.config import RuntimeConfig
from llmautotel.knowledge import Brochure, touch
from llmautotel.lead import LeadInfo
from llmautotel.models import AppSettings, CallRecord, ComparisonPipeline
from llmautotel.openi_page import OpenIEntries
from llmautotel.sessions import SessionManager
from llmautotel.sop import SopError, SopPublish, SopWorkbench, compile_sop
from llmautotel.sop_publish import apply_publish
from llmautotel.store import Store
from llmautotel.telephony.catalog import provider_catalog
from llmautotel.telephony.service import IncomingService
from llmautotel.telephony.settings import TelephonyProviderName
from llmautotel.wecom.client import SwitchError, WeComGatewayError
from llmautotel.wecom.llm import WeComLLMError
from llmautotel.wecom.service import WeComService


def create_app(runtime: RuntimeConfig | None = None) -> FastAPI:
    config = runtime or RuntimeConfig.from_environment()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        app.state.store = Store(config.data_dir)
        await app.state.store.finalize_unfinished_calls()
        app.state.settings_lock = asyncio.Lock()
        app.state.sessions = SessionManager(
            app.state.store,
            connection_timeout_seconds=config.connection_timeout_seconds,
            ice_servers=config.ice_servers,
            seed_primary=config.seed_primary,
        )
        app.state.openi = OpenIEntries(config.data_dir, app.state.sessions)
        app.state.incoming = IncomingService(app.state.store, app.state.sessions)
        app.state.incoming.start()
        app.state.wecom = WeComService(app.state.store)
        app.state.wecom.start()
        try:
            yield
        finally:
            await app.state.wecom.close()
            app.state.incoming.pause()
            await app.state.openi.close()
            await app.state.sessions.close()
            await app.state.incoming.close()

    app = FastAPI(title="LLMAutoTel", lifespan=lifespan)

    @app.exception_handler(RequestValidationError)
    async def invalid_request(request: Request, error: RequestValidationError) -> JSONResponse:
        # FastAPI's default errors echo input values, which may include API keys.
        issues = [
            {"loc": item["loc"], "msg": item["msg"], "type": item["type"]}
            for item in error.errors()
        ]
        return JSONResponse(status_code=422, content={"detail": issues})

    @app.get("/api/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/api/me")
    async def current_user(request: Request) -> dict[str, str]:
        if config.seed_primary:
            return {"username": resolve_account(request), "site": "seed"}
        return {"username": resolve_account(request)}

    @app.get("/api/openi/launch")
    async def launch_openi(request: Request, compare_with: str | None = None) -> RedirectResponse:
        if not config.seed_primary:
            raise HTTPException(404, "未启用独立启智页面")
        if compare_with is not None and not 1 <= len(compare_with) <= 128:
            raise HTTPException(422, "无效的对照通话")
        return await request.app.state.openi.launch(resolve_account(request), compare_with)

    @app.get("/api/usage")
    async def usage_summary(request: Request) -> dict[str, Any]:
        return await request.app.state.store.usage_summary(known_accounts=configured_accounts())

    @app.get("/api/settings")
    async def get_settings(request: Request) -> dict[str, Any]:
        return (await request.app.state.store.get_settings()).public()

    @app.put("/api/settings")
    async def put_settings(settings: AppSettings, request: Request) -> dict[str, Any]:
        if config.seed_primary and settings.voice.pipeline != "seed_realtime":
            raise HTTPException(422, "主站固定使用 Seed-Realtime，请从启智页面使用自部署模型。")
        async with request.app.state.settings_lock:
            saved = await request.app.state.store.save_settings(settings)
        await request.app.state.wecom.reconfigure()
        return saved.public()

    @app.post("/api/sop/preview")
    async def preview_sop(
        graph: SopWorkbench, channel: Literal["phone", "wecom"] = "phone"
    ) -> dict[str, str]:
        try:
            instructions, opening = compile_sop(graph, channel=channel)
        except SopError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"instructions": instructions, "opening": opening}

    @app.post("/api/sop/publish")
    async def publish_sop(body: SopPublish, request: Request) -> dict[str, Any]:
        async with request.app.state.settings_lock:
            current = await request.app.state.store.get_settings()
            try:
                updated = apply_publish(current, body)
            except SopError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            saved = await request.app.state.store.save_settings(updated)
        return saved.public()

    @app.post("/api/knowledge/brochures")
    async def upload_brochure(file: UploadFile, request: Request) -> dict[str, Any]:
        filename = Path(file.filename or "销售册").name
        if not filename or filename in {".", ".."}:
            raise HTTPException(status_code=400, detail="请选择要上传的销售册")
        raw = await file.read(8 * 1024 * 1024 + 1)
        if len(raw) > 8 * 1024 * 1024:
            raise HTTPException(status_code=413, detail="销售册不能超过 8MB")
        try:
            text = extract_brochure(filename, raw)
        except BrochureError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        async with request.app.state.settings_lock:
            current = await request.app.state.store.get_settings()
            knowledge = current.knowledge.model_copy(deep=True)
            if len(knowledge.brochures) >= 12:
                raise HTTPException(status_code=400, detail="最多保留 12 份销售册，请先删除旧文件")
            knowledge.brochures.append(
                Brochure(
                    id=uuid4().hex[:12],
                    filename=filename[:180],
                    text=text,
                    uploaded_at=datetime.now().isoformat(timespec="seconds"),
                )
            )
            current.knowledge = touch(knowledge)
            saved = await request.app.state.store.save_settings(current)
        return saved.public()

    @app.delete("/api/knowledge/brochures/{brochure_id}")
    async def delete_brochure(brochure_id: str, request: Request) -> dict[str, Any]:
        async with request.app.state.settings_lock:
            current = await request.app.state.store.get_settings()
            knowledge = current.knowledge.model_copy(deep=True)
            kept = [item for item in knowledge.brochures if item.id != brochure_id]
            if len(kept) == len(knowledge.brochures):
                raise HTTPException(status_code=404, detail="找不到这份销售册")
            knowledge.brochures = kept
            current.knowledge = touch(knowledge)
            saved = await request.app.state.store.save_settings(current)
        return saved.public()

    @app.get("/api/telephony/providers")
    async def telephone_providers(request: Request) -> list[dict[str, Any]]:
        settings = await request.app.state.store.get_settings()
        return provider_catalog(settings.telephony)

    @app.get("/api/telephony/inbound")
    async def incoming_status(request: Request) -> list[dict[str, Any]]:
        return await request.app.state.incoming.status()

    @app.get("/api/wecom/status")
    async def wecom_status(request: Request) -> dict[str, Any]:
        return await request.app.state.wecom.status()

    @app.get("/api/wecom/delivery")
    async def wecom_delivery(request: Request) -> dict[str, Any]:
        return await request.app.state.wecom.delivery_status()

    @app.post("/api/wecom/account-switch")
    async def wecom_switch(request: Request) -> Response:
        if not request.client or request.client.host not in ("127.0.0.1", "::1"):
            raise HTTPException(403)
        raw = await request.body()
        token = (await request.app.state.store.get_settings()).wecom.token_value()
        signature = request.headers.get("x-switch-signature", "").encode()
        if (
            not token
            or len(raw) > 256
            or not hmac.compare_digest(
                signature,
                hmac.new(token.encode(), b"switch-v1\0" + raw, "sha256").hexdigest().encode(),
            )
        ):
            raise HTTPException(403)
        try:
            body = json.loads(raw)
            if (
                not isinstance(body, dict)
                or set(body) != {"action", "revision"}
                or not all(isinstance(v, str) for v in body.values())
            ):
                raise ValueError
        except ValueError:
            raise HTTPException(400) from None
        headers = {"Cache-Control": "no-store"}
        try:
            return JSONResponse(
                await request.app.state.wecom.switch_account(**body), headers=headers
            )
        except SwitchError as exc:
            return JSONResponse({"error": str(exc)}, status_code=409, headers=headers)

    @app.get("/api/wecom/conversations")
    async def wecom_conversations(request: Request) -> dict[str, Any]:
        return await request.app.state.wecom.list_conversations()

    @app.post("/api/wecom/refresh-login")
    async def wecom_refresh_login(
        request: Request, body: WeComRefreshRequest | None = None
    ) -> dict[str, Any]:
        try:
            return await request.app.state.wecom.refresh_login(
                inspect_self_profile=body.inspect_self_profile if body else False
            )
        except WeComGatewayError as exc:
            raise HTTPException(exc.status_code or 503, str(exc)) from None

    @app.post("/api/wecom/send")
    async def wecom_send(body: WeComSendRequest, request: Request) -> dict[str, Any]:
        try:
            return await request.app.state.wecom.send_manual(
                conversation=body.conversation,
                conversation_id=body.conversation_id,
                text=body.text,
                dry_run=body.dry_run,
            )
        except WeComGatewayError as exc:
            raise HTTPException(exc.status_code or 503, str(exc)) from None

    @app.post("/api/wecom/simulate")
    async def wecom_simulate(body: WeComSimulateRequest, request: Request) -> dict[str, Any]:
        try:
            return await request.app.state.wecom.simulate_reply(
                conversation=body.conversation,
                text=body.text,
                reset=body.reset,
            )
        except WeComLLMError as exc:
            raise HTTPException(502, str(exc)) from None

    @app.post("/api/wecom/conversations/{conversation}/reset")
    async def wecom_reset(conversation: str, request: Request) -> dict[str, Any]:
        reset = await request.app.state.wecom.reset_conversation(conversation)
        return {"conversation": conversation, "reset": reset}

    @app.post("/api/telephony/{provider}/inbound")
    async def incoming_cloud(
        provider: Literal["aliyun", "tencent"],
        request: Request,
        body: dict[str, Any],
        token: str | None = None,
    ) -> dict[str, Any]:
        from llmautotel.telephony.base import TelephonyError
        from llmautotel.telephony.cloud import AliyunCallClient, TencentCallClient
        from llmautotel.telephony.cloud_inbound import (
            authenticate_cloud_inbound,
            cloud_inbound_response,
            parse_cloud_inbound,
            reject_aliyun_inbound,
        )
        from llmautotel.telephony.incoming import IncomingCall

        settings = await request.app.state.store.get_settings()
        config = getattr(settings.telephony, provider)
        if not authenticate_cloud_inbound(
            provider,
            config,
            body,
            token,
            timestamp=request.headers.get("timestamp"),
            auth=request.headers.get("auth"),
        ):
            raise HTTPException(401, "来电接入未启用或鉴权失败")
        call = parse_cloud_inbound(provider, body)

        async def hangup(reason: str) -> None:
            client = AliyunCallClient(config) if provider == "aliyun" else TencentCallClient(config)
            try:
                await client.hangup(call.remote_id)
            finally:
                await client.close()

        incoming = IncomingCall(provider, call.remote_id, call.caller, call.callee, hangup=hangup)
        try:
            record = await request.app.state.sessions.accept_incoming(
                incoming, listener_settings=settings
            )
        except HTTPException:
            if provider == "tencent":
                return {"CallInBound": {}}
            try:
                await reject_aliyun_inbound(config, call.remote_id)
            except TelephonyError:
                raise HTTPException(503, "来电拒接失败，请检查云平台状态") from None
            raise HTTPException(409, "当前无法接听此来电，已请求挂断") from None
        response_config = config
        if provider == "tencent":
            response_config = config.model_copy(
                update={
                    "inbound_ai_agent_id": record.settings["telephony"]["tencent"][
                        "inbound_ai_agent_id"
                    ]
                }
            )
        return cloud_inbound_response(provider, response_config, record.id)

    @app.post("/api/calls", status_code=201)
    async def start_call(request: Request, body: StartCallRequest | None = None) -> dict[str, Any]:
        options = body or StartCallRequest()
        return await request.app.state.sessions.start(
            account=resolve_account(request),
            lead=options.lead,
            pipeline=options.pipeline,
            compare_with=options.compare_with,
        )

    @app.post("/api/telephony/calls", status_code=201)
    async def start_phone(body: PhoneRequest, request: Request) -> dict[str, Any]:
        return await request.app.state.sessions.start_phone(
            body.provider, body.destination, account=resolve_account(request), lead=body.lead
        )

    async def cloud_completion(
        provider: Literal["aliyun", "tencent"],
        body: dict[str, Any],
        request: Request,
    ) -> Response:
        from llmautotel.telephony.base import TelephonyError

        try:
            voice = await request.app.state.sessions.phone_runtime(provider)
        except HTTPException as error:
            if (
                error.status_code != 409
                or await request.app.state.sessions.active_record() is not None
            ):
                raise
            from llmautotel.telephony.cloud_inbound import authenticated_gateway_probe

            settings = await request.app.state.store.get_settings()
            # 读取配置会让出执行权，期间可能已有浏览器或电话占用同一槽位。
            if await request.app.state.sessions.active_record() is not None:
                raise
            probe = authenticated_gateway_probe(
                settings, provider, body, request.headers.get("authorization")
            )
            if probe is None:
                raise
            if isinstance(probe, dict):
                return JSONResponse(probe, headers={"Cache-Control": "no-store"})
            return StreamingResponse(
                iter(probe),
                media_type="text/event-stream",
                headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
            )
        if not voice.authenticate(request.headers.get("authorization")):
            raise HTTPException(401, "模型网关鉴权失败")
        try:
            voice.validate_gateway(body)
        except TelephonyError as error:
            raise HTTPException(422, str(error)) from None
        return StreamingResponse(
            voice.cloud_gateway(body),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
        )

    @app.post("/api/telephony/aliyun/llm")
    async def aliyun_llm(body: dict[str, Any], request: Request) -> Response:
        return await cloud_completion("aliyun", body, request)

    @app.post("/api/telephony/tencent/llm/chat/completions")
    async def tencent_llm(body: dict[str, Any], request: Request) -> Response:
        return await cloud_completion("tencent", body, request)

    @app.post("/api/telephony/{provider}/events")
    async def phone_events(
        provider: Literal["aliyun", "tencent"],
        request: Request,
        body: dict[str, Any] | list[dict[str, Any]],
        token: str | None = None,
    ) -> dict[str, Any]:
        from dataclasses import replace

        from llmautotel.telephony.base import TelephonyError
        from llmautotel.telephony.cloud import (
            TencentCallClient,
            authenticate_cloud_event,
            parse_cloud_reports,
        )

        settings = await request.app.state.store.get_settings()
        provider_config = getattr(settings.telephony, provider)
        authorization = request.headers.get("authorization")
        try:
            voice = await request.app.state.sessions.phone_runtime(provider, allow_closing=True)
        except HTTPException:
            voice = None
        authorized = (
            voice.authenticate_event(token, authorization)
            if voice is not None
            else authenticate_cloud_event(provider_config, token, authorization)
        )
        if not authorized:
            raise HTTPException(401, "电话回执鉴权失败")
        consumed = await voice.handle_event(body) if voice is not None else False
        for report in parse_cloud_reports(provider, body):
            if consumed and report.remote_id == voice.remote_id:
                continue
            record = await request.app.state.store.get_phone_call(
                provider,
                report.local_id,
                report.remote_id,
            )
            if record is None or record.ended_at is None:
                continue
            if provider == "tencent":
                expected_app = record.settings["telephony"]["tencent"]["sdk_app_id"]
                if not isinstance(body, dict) or body.get("SdkAppId") != expected_app:
                    raise HTTPException(422, "电话回执应用标识不匹配")
            if provider == "tencent" and provider_config.enabled:
                client = TencentCallClient(provider_config)
                try:
                    report = replace(
                        report, transcript=await client.fetch_transcript(report.remote_id)
                    )
                except TelephonyError:
                    raise HTTPException(503, "云平台文字记录暂不可用，请重试回执") from None
                finally:
                    await client.close()
            await request.app.state.sessions.update_cloud_history(provider, report)
        return {"code": 0, "msg": "成功"} if provider == "aliyun" else {"ErrCode": 0, "ErrMsg": ""}

    @app.get("/api/calls/active")
    async def active_call(request: Request) -> CallRecord | None:
        return await request.app.state.sessions.active_record()

    @app.get("/api/calls/active/list")
    async def active_calls(request: Request) -> list[CallRecord]:
        return await request.app.state.sessions.active_records()

    @app.get("/api/calls")
    async def list_calls(request: Request) -> list[dict[str, Any]]:
        return await request.app.state.store.list_calls()

    @app.get("/api/calls/{call_id}")
    async def get_call(call_id: str, request: Request) -> CallRecord:
        record = await request.app.state.store.get_call(call_id)
        if record is None:
            raise HTTPException(404, "通话记录不存在")
        return record

    @app.get("/api/calls/{call_id}/profile")
    async def call_profile(call_id: str, request: Request) -> dict[str, Any]:
        profile = await request.app.state.store.get_profile(call_id)
        if profile is None:
            if await request.app.state.store.get_call(call_id) is None:
                raise HTTPException(404, "通话记录不存在")
            raise HTTPException(404, "该通话没有客户档案")
        return profile

    @app.get("/api/crm/exports")
    async def crm_export(request: Request, format: Literal["csv", "jsonl"] = "jsonl") -> Response:
        from llmautotel.crm import format_csv, format_jsonl

        rows = await request.app.state.store.list_profiles()
        if format == "csv":
            content = format_csv(rows)
            media_type = "text/csv; charset=utf-8"
            filename = "llmautotel-profiles.csv"
        else:
            content = format_jsonl(rows)
            media_type = "application/x-ndjson; charset=utf-8"
            filename = "llmautotel-profiles.jsonl"
        return Response(
            content=content,
            media_type=media_type,
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )

    class DoNotCallRequest(BaseModel):
        enabled: bool = True
        reason: str = Field(default="", max_length=200)

    @app.get("/api/outbound/contacts")
    async def outbound_contacts(request: Request) -> list[dict[str, Any]]:
        return await request.app.state.store.list_contacts()

    @app.post("/api/outbound/contacts/{number}/do-not-call")
    async def outbound_do_not_call(
        number: str, body: DoNotCallRequest, request: Request
    ) -> dict[str, Any]:
        if not number.isdigit() or not (3 <= len(number) <= 20):
            raise HTTPException(422, "号码须为 3 至 20 位数字")
        await request.app.state.store.set_do_not_call(number, body.enabled, body.reason)
        return {"number": number, "do_not_call": body.enabled}

    class LeadImportRequest(BaseModel):
        leads: list[LeadInfo] = Field(default_factory=list)

    @app.get("/api/leads")
    async def list_leads(request: Request) -> list[dict[str, Any]]:
        return [lead.model_dump(mode="json") for lead in await request.app.state.store.list_leads()]

    @app.post("/api/leads/import")
    async def import_leads(body: LeadImportRequest, request: Request) -> dict[str, Any]:
        count = await request.app.state.store.import_leads(body.leads)
        return {"imported": count}

    @app.post("/api/leads")
    async def save_lead(body: LeadInfo, request: Request) -> dict[str, Any]:
        if not body.phone:
            raise HTTPException(422, "线索缺少手机号码")
        await request.app.state.store.save_lead(body)
        return {"phone": body.phone, "saved": True}

    @app.delete("/api/leads/{phone}")
    async def delete_lead(phone: str, request: Request) -> dict[str, Any]:
        return {"phone": phone, "deleted": await request.app.state.store.delete_lead(phone)}

    @app.post("/api/calls/{call_id}/end")
    async def end_call(
        call_id: str, request: Request, body: EndRequest | None = None
    ) -> CallRecord:
        return await request.app.state.sessions.end(call_id, body.reason if body else "user_hangup")

    @app.delete("/api/calls/{call_id}", status_code=204)
    async def delete_call(call_id: str, request: Request) -> Response:
        await request.app.state.sessions.delete(call_id)
        return Response(status_code=204)

    @app.post("/api/offer")
    async def offer(body: OfferRequest, call_id: str, request: Request) -> dict[str, str]:
        return await request.app.state.sessions.offer(call_id, body.model_dump(exclude_none=True))

    @app.patch("/api/offer")
    async def patch(body: PatchRequest, call_id: str, request: Request) -> dict[str, str]:
        await request.app.state.sessions.patch(call_id, body.model_dump())
        return {"status": "ok"}

    if config.frontend_dir.exists():
        app.mount("/", StaticFiles(directory=config.frontend_dir, html=True), name="frontend")
    return app


def run() -> None:
    config = RuntimeConfig.from_environment()
    logger.remove()
    logger.add(sys.stderr, level="WARNING")
    uvicorn.run(create_app(config), host=config.host, port=config.port, log_level="warning")


class EndRequest(BaseModel):
    reason: Literal["user_hangup", "connection_lost"] = "user_hangup"


class PhoneRequest(BaseModel):
    provider: TelephonyProviderName
    destination: str = Field(min_length=7, max_length=16, pattern=r"^\+?[0-9]{7,15}$")
    lead: LeadInfo | None = None


class StartCallRequest(BaseModel):
    lead: LeadInfo | None = None
    pipeline: ComparisonPipeline | None = None
    compare_with: str | None = Field(default=None, min_length=1, max_length=128)


class OfferRequest(BaseModel):
    sdp: str = Field(min_length=1, max_length=100000)
    type: Literal["offer"]
    pc_id: str | None = None
    restart_pc: bool = False
    request_data: dict[str, Any] | None = None


class CandidateRequest(BaseModel):
    candidate: str
    sdp_mid: str
    sdp_mline_index: int


class PatchRequest(BaseModel):
    pc_id: str
    candidates: list[CandidateRequest]


class WeComRefreshRequest(BaseModel):
    inspect_self_profile: bool = False


class WeComSendRequest(BaseModel):
    conversation: str = Field(min_length=1, max_length=200)
    text: str = Field(min_length=1, max_length=4000)
    conversation_id: str | None = Field(default=None, max_length=200)
    dry_run: bool = False


class WeComSimulateRequest(BaseModel):
    conversation: str = Field(default="模拟测试客户", min_length=1, max_length=200)
    text: str = Field(min_length=1, max_length=4000)
    reset: bool = False
