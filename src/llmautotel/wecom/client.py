"""WeComPlease 宿主机网关的异步 HTTP 与 WebSocket 客户端。"""

from __future__ import annotations

import asyncio
import json
import re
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


class SwitchError(RuntimeError):
    """Public reason code only. Never include remote error details or chat data."""


def _live_owner(rows: list[dict[str, Any]]) -> str | None:
    """Match the gateway's requirement of one common user across distinct direct chats."""
    common = None
    for row in rows:
        cid = str(
            row.get("identity") if row.get("section") == "conversations" else row.get("scope")
        )
        match = re.fullmatch(r"S:([1-9][0-9]{0,19})_([1-9][0-9]{0,19})", cid)
        if not match:
            continue
        pair = set(match.groups())
        if len(pair) != 2 or any(int(part) >= 2**64 for part in pair):
            continue
        common = pair if common is None else common & pair
        if not common:
            raise SwitchError("identity")
    return next(iter(common)) if common and len(common) == 1 else None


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

    async def get_queue(self) -> dict[str, Any]:
        return await self._request("GET", "/v1/queue")

    async def current_owner(self) -> tuple[str, str, str]:
        # A previous account can still be present in /login/info and local history.
        # Ask the currently logged-in client, never the history cache, for evidence.
        login = await self.refresh_login_info(inspect_self_profile=False)
        if (
            login.get("login_state") != "logged_in"
            or login.get("safety_paused")
            or not login.get("verified")
        ):
            raise SwitchError("login")
        instance = login.get("instance_id")
        if not instance:
            raise SwitchError("identity")
        rows = []
        for section in ("conversations", "messages"):
            query: dict[str, Any] = {"section": section, "limit": 100}
            if section == "messages":
                query.update(order="desc", on_unsupported="metadata")
            page = await self._request("GET", "/v1/records", params=query)
            if page.get("section") != section:
                raise SwitchError("identity")
            # Only keep conversation keys, never use message bodies to identify the account.
            rows.extend(
                {"section": section, "identity": r.get("identity"), "scope": r.get("scope")}
                for r in page.get("items", [])
                if r.get("section") == section
            )
            del page
            uid = _live_owner(rows)
            if uid:
                break
        if not uid:
            raise SwitchError("identity")
        page = await self._request(
            "GET", "/v1/records", params={"section": "profiles", "record_id": uid, "limit": 1}
        )
        found = page.get("items") or []
        if (
            len(found) != 1
            or found[0].get("identity") != uid
            or found[0].get("scope") != "user_table"
        ):
            raise SwitchError("identity")
        record = found[0].get("record") or {}
        fields = record.get("fields") or {}
        nickname = str(record.get("text") or "").strip()
        if (
            str(record.get("user_id") or fields.get("id") or fields.get("vid") or "") != uid
            or not nickname
            or not nickname.isprintable()
            or len(nickname) > 128
        ):
            raise SwitchError("identity")
        return str(instance), uid, nickname

    async def use_owner(self, owner: tuple[str, str, str], *, changed: bool) -> dict[str, Any]:
        instance, uid, nickname = owner
        active = await self.get_login_info()
        if (
            active.get("instance_id") != instance
            or active.get("login_state") != "logged_in"
            or active.get("safety_paused")
        ):
            raise SwitchError("changed")
        if (
            str(active.get("self_id")) != uid
            or active.get("nickname") != nickname
            or (changed and active.get("self_id_source") != "profile")
        ):
            # Do not let a previous profile's company or alias carry over.
            if active.get("self_id_source") in {"profile", "profile_card"} or active.get(
                "corp_name"
            ):
                await self._request("POST", "/v1/login/profile", json_body={"clear": True})
            active = await self._request(
                "POST", "/v1/login/profile", json_body={"self_id": uid, "nickname": nickname}
            )
        if (
            active.get("instance_id") != instance
            or active.get("login_state") != "logged_in"
            or active.get("safety_paused")
            or str(active.get("self_id")) != uid
            or active.get("nickname") != nickname
        ):
            raise SwitchError("changed")
        return active

    async def message_head(self) -> int:
        page = await self._request("GET", "/v1/events/messages", params={"limit": 1})
        head = page.get("until")
        if type(head) is not int or head < 0:
            raise SwitchError("gateway")
        return head

    async def rate_status(self) -> dict[str, Any]:
        return (await self._request("GET", "/v1/guardrails/status"))["rate_limit"]

    async def get_receipt(self, request_id: str) -> dict[str, Any]:
        receipt = await self._request("GET", f"/v1/tasks/{request_id}")
        if receipt.get("request_id") != request_id:
            raise WeComGatewayError("企微回执编号不符，未确认提交")
        return receipt

    async def wait_receipt(
        self,
        rid: str,
        receipt: dict[str, Any],
        *,
        timeout: float = 90,
        changed: asyncio.Event | None = None,
    ) -> str:
        """Only read gateway task metadata, never resubmit on timeout."""
        if receipt.get("request_id") != rid:
            raise WeComGatewayError("企微回执编号不符，未确认提交")
        delay = 0.6
        try:
            async with asyncio.timeout(timeout):
                while receipt.get("state") in {"queued", "processing"}:
                    if changed is None:
                        await asyncio.sleep(delay)
                    else:
                        # The WS notice is only a wakeup. A matching HTTP receipt is authoritative.
                        try:
                            await asyncio.wait_for(changed.wait(), timeout=delay)
                        except TimeoutError:
                            pass
                        changed.clear()
                    receipt = await self.get_receipt(rid)
                    delay = min(3, delay * 1.6)
        except TimeoutError:
            return "timeout"
        return str(receipt.get("state") or "unknown")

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

    async def direct_target(self, cid: str, sender: str) -> tuple[str, str]:
        """Resolve a native direct chat to one visible title and avatar, never by row order."""
        # /conversations reads the last in-memory frame. The viewer can be
        # closed, so observe once for this incoming chat without opening a card.
        login = await self.refresh_login_info(inspect_self_profile=False)
        own = str(login.get("self_id") or "")
        pair = re.fullmatch(r"S:([0-9]+)_([0-9]+)", cid)
        if (
            not pair
            or not own
            or own == sender
            or set(pair.groups()) != {own, sender}
            or login.get("safety_paused")
            or login.get("login_state") != "logged_in"
        ):
            raise WeComGatewayError("无法核实私聊双方或当前登录状态，未发送")

        # The gateway reads the visible list from the frame just captured above.
        # The profile lookup does not use this frame. Finish both before moving on.
        title, visible = await asyncio.gather(
            self._verified_title(cid, sender), self.get_conversations(), return_exceptions=True
        )
        if isinstance(title, BaseException):
            raise title
        if isinstance(visible, BaseException):
            raise visible
        matches = [r for r in visible.get("items", []) if r.get("title") == title]
        if (
            len(matches) != 1
            or not matches[0].get("target_id")
            or float(matches[0].get("confidence") or 0) < 70
        ):
            raise WeComGatewayError("未找到可唯一核实的私聊窗口，未发送")
        return title, matches[0]["target_id"]

    async def confirm_continuation(self, cid: str, sender: str, owner: str, title: str) -> None:
        """Check account and unique contact again for an already pinned visible chat.

        The desktop still matches the pinned title, avatar and editor before
        and after submitting each individual part.
        """
        login = await self.get_login_info()
        pair = re.fullmatch(r"S:([0-9]+)_([0-9]+)", cid)
        if (
            not owner
            or not sender
            or owner == sender
            or not pair
            or set(pair.groups()) != {owner, sender}
            or str(login.get("self_id") or "") != owner
            or login.get("login_state") != "logged_in"
            or login.get("safety_paused")
        ):
            raise WeComGatewayError("续发时登录身份已变化，未发送")
        # The first part already refreshed the native profile. Read the
        # gateway's uniqueness index instead of extracting that profile twice.
        await self._check_unique_title(title, sender)

    async def _verified_title(self, cid: str, sender: str) -> str:
        # A native direct chat's own title may be just its S: identifier.
        # Fetch only the sender's profile; never search for an internal ID in the UI.
        page = await self._request(
            "GET",
            "/v1/records",
            params={"section": "profiles", "record_id": sender, "limit": 1},
        )
        rows = page.get("items") or []
        if len(rows) != 1 or rows[0].get("identity") != sender:
            raise WeComGatewayError("发送人资料不唯一，未发送")
        # The profile endpoint also caches the exact record. Reject stale aliases
        # or known duplicate names instead of choosing the first matching row.
        profile = rows[0].get("record") or {}
        title = str(profile.get("text") or "").strip()
        if not title or title in (sender, cid) or title.endswith(("...", "…")):
            raise WeComGatewayError("私聊标题不完整，未发送")
        await self._check_unique_title(title, sender)
        return title

    async def _check_unique_title(self, title: str, sender: str) -> None:
        unique = await self._request(
            "GET",
            "/v1/history/profile",
            params={"source": "native", "name": title},
        )
        if str(unique.get("user_id") or (unique.get("fields") or {}).get("id") or "") != sender:
            raise WeComGatewayError("私聊名称与发送人不符，未发送")

    async def confirm_submission(self, receipt: dict[str, Any]) -> None:
        """Read the same task's receipt; an uncertain result must never cause a resend."""
        rid = str(receipt.get("request_id") or "")
        if not re.fullmatch(r"[a-fA-F0-9]{8}(?:-[a-fA-F0-9]{4}){3}-[a-fA-F0-9]{12}", rid):
            raise WeComGatewayError("企微回执缺少有效任务编号，未确认提交")
        state = await self.wait_receipt(rid, receipt)
        if state != "submitted":
            raise WeComGatewayError(
                {
                    "cancelled": "企微客户端取消发送",
                    "needs_review": "企微提交结果待人工核实",
                    "timeout": "企微任务回执超时，需核对发送状态",
                }.get(state, "企微任务未确认提交")
            )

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
