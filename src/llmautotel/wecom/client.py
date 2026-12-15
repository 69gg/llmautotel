"""WeComPlease 宿主机网关的异步 HTTP 与 WebSocket 客户端。"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from typing import Any
from urllib.parse import urlencode, urlsplit, urlunsplit
from uuid import uuid4

import httpx
import websockets

from llmautotel.wecom.settings import WeComSettings


class WeComGatewayError(RuntimeError):
    """不向外部泄露网关令牌的受控错误。"""

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


class WeComGatewayClient:
    """对接 WeComPlease `/v1/*` REST 与 `/v1/ws` 实时推送。"""

    def __init__(
        self,
        settings: WeComSettings,
        *,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self._base_url = settings.gateway_url.rstrip("/")
        self._token = settings.token_value()
        self._timeout = settings.timeout_seconds
        self._owns_client = http_client is None
        self._client = http_client or httpx.AsyncClient(
            timeout=self._timeout,
            trust_env=False,
        )

    async def close(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    def _headers(self) -> dict[str, str]:
        headers = {"Accept": "application/json"}
        if self._token:
            headers["Authorization"] = f"Bearer {self._token}"
        return headers

    def ws_url(self, *, after_message_id: int | None = None, heartbeat_ms: int = 30_000) -> str:
        parsed = urlsplit(self._base_url)
        scheme = "wss" if parsed.scheme == "https" else "ws"
        base_path = parsed.path.rstrip("/")
        params: dict[str, str] = {"heartbeat_ms": str(heartbeat_ms)}
        if after_message_id is not None and after_message_id >= 0:
            params["after_message_id"] = str(after_message_id)
        return urlunsplit((scheme, parsed.netloc, f"{base_path}/v1/ws", urlencode(params), ""))

    async def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if not self._base_url:
            raise WeComGatewayError("未配置企微网关地址")
        url = f"{self._base_url}{path}"
        try:
            response = await self._client.request(
                method,
                url,
                headers=self._headers(),
                params=params,
                json=json_body,
            )
        except httpx.TimeoutException as exc:
            raise WeComGatewayError("企微网关请求超时") from exc
        except httpx.HTTPError as exc:
            raise WeComGatewayError(f"无法连接企微网关：{exc.__class__.__name__}") from exc

        if response.status_code >= 400:
            detail = ""
            try:
                payload = response.json()
                if isinstance(payload, dict):
                    detail = str(payload.get("detail") or payload.get("message") or "").strip()
            except ValueError:
                detail = ""
            suffix = f"：{detail}" if detail else ""
            raise WeComGatewayError(
                f"企微网关返回 HTTP {response.status_code}{suffix}",
                status_code=response.status_code,
            )
        try:
            data = response.json()
        except ValueError as exc:
            raise WeComGatewayError("企微网关返回了非 JSON 响应") from exc
        if not isinstance(data, dict):
            raise WeComGatewayError("企微网关返回结构异常")
        return data

    async def get_version(self) -> dict[str, Any]:
        return await self._request("GET", "/v1/version")

    async def get_login_info(self) -> dict[str, Any]:
        return await self._request("GET", "/v1/login/info")

    async def refresh_login_info(self, *, inspect_self_profile: bool = False) -> dict[str, Any]:
        return await self._request(
            "POST",
            "/v1/login/refresh",
            json_body={"inspect_self_profile": inspect_self_profile},
        )

    async def get_capabilities(self) -> dict[str, Any]:
        return await self._request("GET", "/v1/capabilities")

    async def get_push_status(self) -> dict[str, Any]:
        return await self._request("GET", "/v1/push/status")

    async def get_conversations(self, *, q: str | None = None) -> dict[str, Any]:
        params = {"q": q} if q else None
        return await self._request("GET", "/v1/conversations", params=params)

    async def get_cached_conversations(self, *, limit: int = 30) -> dict[str, Any]:
        return await self._request(
            "GET",
            "/v1/history/conversations",
            params={"limit": max(1, min(limit, 100))},
        )

    async def get_cached_profile(
        self, *, user_id: str | None = None, name: str | None = None
    ) -> dict[str, Any]:
        params: dict[str, str] = {}
        if user_id:
            params["user_id"] = user_id
        elif name:
            params["name"] = name
        else:
            raise WeComGatewayError("缺少名片查询标识")
        return await self._request("GET", "/v1/history/profile", params=params)

    async def send_message(
        self,
        *,
        conversation: str,
        text: str,
        conversation_id: str | None = None,
        target_id: str | None = None,
        allow_search: bool = True,
        dry_run: bool = False,
        request_id: str | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "request_id": request_id or str(uuid4()),
            "conversation": conversation,
            "text": text,
            "allow_search": allow_search,
            "dry_run": dry_run,
        }
        if conversation_id:
            body["conversation_id"] = conversation_id
        if target_id:
            body["target_id"] = target_id
        return await self._request("POST", "/v1/messages/send", json_body=body)

    async def handle_friend_request(
        self,
        *,
        decision: str,
        flag: str | None = None,
        remark: str | None = None,
        dry_run: bool = False,
        request_id: str | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "request_id": request_id or str(uuid4()),
            "decision": decision,
            "dry_run": dry_run,
        }
        if flag:
            body["flag"] = flag
        if remark:
            body["remark"] = remark
        return await self._request("POST", "/v1/friends/requests/handle", json_body=body)

    async def stream_events(
        self,
        *,
        after_message_id: int | None = None,
        heartbeat_ms: int = 30_000,
    ) -> AsyncIterator[dict[str, Any]]:
        url = self.ws_url(after_message_id=after_message_id, heartbeat_ms=heartbeat_ms)
        headers = {}
        if self._token:
            headers["Authorization"] = f"Bearer {self._token}"
        async with websockets.connect(
            url,
            additional_headers=headers,
            open_timeout=self._timeout,
            ping_interval=25,
            ping_timeout=20,
            max_size=4 * 1024 * 1024,
        ) as ws:
            async for raw in ws:
                if isinstance(raw, bytes):
                    raw = raw.decode("utf-8", errors="replace")
                try:
                    envelope = json.loads(raw)
                except ValueError:
                    continue
                if isinstance(envelope, dict):
                    yield envelope
