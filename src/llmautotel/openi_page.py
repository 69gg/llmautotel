"""Seed 主站负责账号、业务快照和历史，GPU 网页自行采集和播放音频。"""

from __future__ import annotations

import asyncio
import json
from contextlib import suppress
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import urlencode, urlsplit

from fastapi import HTTPException
from fastapi.responses import RedirectResponse
from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import ConnectionClosed

from llmautotel.models import AppSettings, TranscriptEntry, TurnLatency
from llmautotel.openi import OpenIVoice

if TYPE_CHECKING:
    from llmautotel.sessions import SessionManager
    from llmautotel.voice import VoiceCallbacks


class OpenIEntries:
    """入口只预约一次页面跳转。用户在 GPU 页面点击通话后才选线索并占槽。"""

    def __init__(self, data_dir: Path, sessions: SessionManager) -> None:
        self.data_dir = data_dir
        self.sessions = sessions
        self.waiting: set[asyncio.Task[None]] = set()

    async def launch(self, account: str, compare_with: str | None) -> RedirectResponse:
        socket: ClientConnection | None = None
        try:
            profile = OpenIVoice.model_validate_json((self.data_dir / "openi.json").read_bytes())
            url = urlsplit(profile.base_url)
            if url.scheme != "https" or not url.hostname or url.username or url.password:
                raise ValueError("invalid origin")
            origin = f"https://{url.netloc}"
            async with asyncio.timeout(12):
                socket = await connect(
                    f"wss://{url.netloc}{url.path.rstrip('/')}/browser",
                    additional_headers={
                        "Authorization": "Bearer " + profile.api_key.get_secret_value()
                    },
                    proxy=None,
                    compression=None,
                    max_size=256 * 1024,
                    close_timeout=2,
                )
                await socket.send(json.dumps({"origin": origin}))
                response = json.loads(await socket.recv())
                key = response["ticket"]
                if response["type"] != "ticket" or not isinstance(key, str) or not key:
                    raise ValueError("invalid ticket")
        except Exception:
            if socket is not None:
                await socket.close()
            raise HTTPException(503, "启智页面暂时不可用，请稍后从主站重试。") from None
        task = asyncio.create_task(self._wait(socket, account, compare_with))
        self.waiting.add(task)
        task.add_done_callback(self.waiting.discard)
        query = "?" + urlencode({"compare_with": compare_with}) if compare_with else ""
        return RedirectResponse(
            f"{origin}/ui/{query}#{key}",
            status_code=303,
            headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"},
        )

    async def _wait(self, socket: ClientConnection, account: str, compare_with: str | None) -> None:
        transferred = False
        try:
            event = json.loads(await asyncio.wait_for(socket.recv(), 185))
            if event.get("type") != "join":
                return
            await self.sessions.start(
                account=account, pipeline="gpu", compare_with=compare_with, direct=socket
            )
            transferred = True
        except (TimeoutError, ConnectionClosed):
            pass
        except Exception as exc:
            message = exc.detail if isinstance(exc, HTTPException) else "启动启智通话失败。"
            with suppress(ConnectionClosed):
                await socket.send(json.dumps({"type": "error", "message": message}))
        finally:
            if not transferred:
                await socket.close()

    async def close(self) -> None:
        tasks = list(self.waiting)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


class DirectCall:
    """只同步事件及可选的短语音分类样本，不转发通话的上下行音频流。"""

    def __init__(
        self,
        socket: ClientConnection,
        call_id: str,
        settings: AppSettings,
        callbacks: VoiceCallbacks,
    ) -> None:
        self.socket = socket
        self.call_id = call_id
        self.settings = settings
        self.callbacks = callbacks

    async def _classify(self, pcm: bytes) -> None:
        from llmautotel.gender import classify_pcm

        result = await classify_pcm(self.settings.voice, pcm)
        usable = (
            result is not None and result.confidence >= self.settings.voice.gender_min_confidence
        )
        if usable and result and self.callbacks.on_gender:
            await self.callbacks.on_gender(result.gender, result.confidence)
        with suppress(ConnectionClosed):
            await self.socket.send(
                json.dumps(
                    {
                        "type": "classification",
                        "gender": result.gender if result and usable else "",
                        "confidence": result.confidence if result else 0,
                    }
                )
            )

    async def run(self) -> str:
        from llmautotel.remote_voice import remote_snapshot
        from llmautotel.voice import realtime_prompt

        snapshot = remote_snapshot(self.settings)
        snapshot["voice"].update(
            self.settings.voice.model_dump(
                include={
                    "playback_speed",
                    "ambient_noise_enabled",
                    "ambient_noise_level",
                    "gender_detection_enabled",
                    "gender_sample_seconds",
                    "gender_min_confidence",
                }
            )
        )
        classification: asyncio.Task[None] | None = None
        try:
            await self.socket.send(
                json.dumps(
                    {
                        "type": "start",
                        "call_id": self.call_id,
                        "settings": snapshot,
                        "instructions": realtime_prompt(self.settings),
                    },
                    ensure_ascii=False,
                )
            )
            async for packet in self.socket:
                if isinstance(packet, bytes):
                    if classification is None or classification.done():
                        classification = asyncio.create_task(self._classify(packet))
                    continue
                event = json.loads(packet)
                kind = event["type"]
                if kind == "state":
                    await self.callbacks.on_state(event["state"])
                elif kind == "transcript":
                    row = TranscriptEntry.model_validate(event["entry"])
                    await self.callbacks.on_message(
                        row.role, row.text, row.interrupted, row.timestamp
                    )
                elif kind == "latency" and self.callbacks.on_latency:
                    await self.callbacks.on_latency(TurnLatency.model_validate(event["entry"]))
                elif kind == "error":
                    await self.callbacks.on_error("启智语音会话失败。")
                elif kind == "ended":
                    return event["reason"]
            return "disconnected"
        finally:
            if classification:
                classification.cancel()
                await asyncio.gather(classification, return_exceptions=True)
            await self.socket.close()

    async def stop(self, reason: str = "user_hangup") -> None:
        await self.socket.close()
