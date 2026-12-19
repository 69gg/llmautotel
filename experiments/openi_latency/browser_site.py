"""通过一次性入口配对业务服务器和 GPU 网页。音频和播放确认在网页与 GPU 间传输。"""

from __future__ import annotations

import asyncio
import secrets
from collections.abc import Awaitable, Callable
from contextlib import suppress
from pathlib import Path
from typing import Any

from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.responses import RedirectResponse
from fastapi.staticfiles import StaticFiles

from llmautotel.gender import GenderResult, GenderServiceClient


class BrowserLink(GenderServiceClient):
    """一个账号一次试呼。仅异步分类时向主站发短样本，不等待分类结果再播放。"""

    def __init__(self, control: WebSocket, origin: str) -> None:
        self.control = control
        self.reason = "user_hangup"
        self.origin = origin
        self.claimed = asyncio.Event()
        self.started: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self.result: asyncio.Future[GenderResult | None] | None = None
        self.call: asyncio.Task[None] | None = None

    async def classify(self, pcm: bytes) -> GenderResult | None:
        self.result = asyncio.get_running_loop().create_future()
        await self.control.send_bytes(pcm)
        return await asyncio.wait_for(self.result, 12)

    async def listen(self) -> None:
        await self.control.send_json({"type": "join"})
        setup = await asyncio.wait_for(self.control.receive_json(), 30)
        self.started.set_result(setup)
        if setup.get("type") != "start":
            return
        while True:
            event = await self.control.receive_json()
            if event.get("type") != "classification":
                return
            if self.result is not None and not self.result.done():
                gender = event.get("gender")
                self.result.set_result(
                    GenderResult(gender, float(event["confidence"]))
                    if gender in ("male", "female")
                    else None
                )


def attach_browser(
    app: FastAPI,
    primary: str,
    authorized: Callable[[WebSocket], bool],
    serve: Callable[[WebSocket, BrowserLink, dict[str, Any]], Awaitable[None]],
    llm_model: str,
) -> None:
    pending: dict[str, BrowserLink] = {}

    @app.websocket("/v1/browser")
    async def prepare(control: WebSocket) -> None:
        if not authorized(control) or len(pending) >= 64:
            await control.close(code=1008)
            return
        await control.accept()
        key = secrets.token_urlsafe(32)
        try:
            request = await asyncio.wait_for(control.receive_json(), 10)
            origin = request.get("origin", "")
            if not origin.startswith("https://"):
                await control.close(code=1008)
                return
        except (WebSocketDisconnect, TimeoutError, ValueError):
            return
        link = pending[key] = BrowserLink(control, origin)
        try:
            await control.send_json({"type": "ticket", "ticket": key})
            await asyncio.wait_for(link.claimed.wait(), 180)
            await link.listen()
        except (TimeoutError, RuntimeError, WebSocketDisconnect, ValueError):
            pass
        finally:
            pending.pop(key, None)
            if not link.started.done():
                link.started.cancel()
            if link.call and not link.call.done():
                link.call.cancel()
            with suppress(RuntimeError, WebSocketDisconnect):
                await control.close()

    @app.websocket("/ui/voice")
    async def browser(socket: WebSocket) -> None:
        await socket.accept()
        link: BrowserLink | None = None
        try:
            request = await asyncio.wait_for(socket.receive_json(), 10)
            key = request.get("ticket") if isinstance(request, dict) else None
            candidate = pending.get(key) if isinstance(key, str) else None
            if not candidate or socket.headers.get("origin") != candidate.origin:
                await socket.send_json({"type": "error", "message": "入口已失效，请重新进入。"})
                return
            link = pending.pop(key)
            link.claimed.set()
            setup = await link.started
            if setup.get("type") != "start":
                await socket.send_json(
                    {"type": "error", "message": setup.get("message", "启动失败")}
                )
                return
            await socket.send_json(
                {
                    "type": "ready",
                    "call_id": setup["call_id"],
                    "tts_model": setup["settings"]["tts"]["model"],
                }
            )
            link.call = asyncio.create_task(serve(socket, link, setup))
            await link.call
        except (TimeoutError, RuntimeError, WebSocketDisconnect, ValueError):
            pass
        finally:
            if link is not None:
                with suppress(RuntimeError, WebSocketDisconnect):
                    await link.control.send_json({"type": "ended", "reason": link.reason})
            with suppress(RuntimeError, WebSocketDisconnect):
                await socket.close()

    @app.get("/")
    async def home() -> RedirectResponse:
        return RedirectResponse("/ui/")

    @app.get("/ui/site.json")
    async def site() -> dict[str, str]:
        return {"primary": primary, "llm": llm_model.rsplit("/", 1)[-1]}

    app.mount("/ui", StaticFiles(directory=Path(__file__).with_name("browser_dist"), html=True))
