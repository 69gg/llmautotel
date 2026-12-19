"""常驻 GPU 的兼容模型接口；复用实验模型，不承接或改写业务对话。"""

from __future__ import annotations

import asyncio
import copy
import hashlib
import hmac
import io
import json
import logging
import os
import threading
import time
import uuid
import wave
from collections.abc import AsyncIterator, Callable, Iterator
from concurrent.futures import CancelledError as FutureCancelledError
from contextlib import asynccontextmanager, closing, contextmanager
from email import policy
from email.parser import BytesParser
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse

if __package__:
    from .qwen_inference import SystemPrefix, capture_decoder, enable_fla, warm_long_prompt
    from .vox_worker import VoxService
else:
    from qwen_inference import SystemPrefix, capture_decoder, enable_fla, warm_long_prompt
    from vox_worker import VoxService


class ToolDecoder:
    """增量分离 Qwen 工具标签，绝不将工具 JSON 送入 TTS。"""

    opening = "<tool_call>"
    closing = "</tool_call>"

    def __init__(self, allowed: set[str]) -> None:
        self.allowed = allowed
        self.pending = ""
        self.in_tool = False
        self.calls = 0

    def feed(self, text: str, *, final: bool = False) -> Iterator[dict[str, Any]]:
        self.pending += text
        while self.pending:
            if self.in_tool:
                end = self.pending.find(self.closing)
                if end < 0:
                    if len(self.pending) > 16384 or final:
                        raise ValueError("incomplete_tool_call")
                    return
                call = json.loads(self.pending[:end])
                if call.get("name") not in self.allowed or not isinstance(
                    call.get("arguments"), dict
                ):
                    raise ValueError("invalid_tool_call")
                yield {
                    "tool_calls": [
                        {
                            "index": self.calls,
                            "id": "call_" + uuid.uuid4().hex,
                            "type": "function",
                            "function": {
                                "name": call["name"],
                                "arguments": json.dumps(call["arguments"], ensure_ascii=False),
                            },
                        }
                    ]
                }
                self.calls += 1
                self.pending = self.pending[end + len(self.closing) :]
                self.in_tool = False
                continue
            start = self.pending.find(self.opening)
            if start >= 0:
                if start:
                    yield {"content": self.pending[:start]}
                self.pending = self.pending[start + len(self.opening) :]
                self.in_tool = True
                continue
            keep = 0
            for size in range(1, min(len(self.opening), len(self.pending)) + 1):
                if self.opening.startswith(self.pending[-size:]):
                    keep = size
            if final and keep:
                raise ValueError("incomplete_tool_marker")
            count = len(self.pending) - keep
            if count:
                yield {"content": self.pending[:count]}
                self.pending = self.pending[count:]
            return
        if final and self.in_tool:
            raise ValueError("incomplete_tool_call")


@contextmanager
def acquired(lock: threading.Lock, cancelled: threading.Event) -> Iterator[None]:
    while not lock.acquire(timeout=0.1):
        if cancelled.is_set():
            raise InterruptedError("cancelled_before_inference")
    try:
        if cancelled.is_set():
            raise InterruptedError("cancelled_before_inference")
        yield
    finally:
        lock.release()


async def bridge(
    factory: Callable[[threading.Event], Iterator[Any]],
) -> AsyncIterator[Any]:
    """推理只在拥有生成器的线程结束；断连设置独立取消标记并丢弃迟到结果。"""
    cancelled = threading.Event()
    events: asyncio.Queue[tuple[str, Any]] = asyncio.Queue(maxsize=8)
    loop = asyncio.get_running_loop()

    def put(kind: str, value: Any) -> None:
        if cancelled.is_set():
            return
        delivery = events.put((kind, value))
        try:
            pending = asyncio.run_coroutine_threadsafe(delivery, loop)
        except RuntimeError:
            delivery.close()
            return
        try:
            while not cancelled.is_set():
                try:
                    pending.result(timeout=0.1)
                    return
                except TimeoutError:
                    continue
                except FutureCancelledError:
                    return
        finally:
            pending.cancel()

    def run() -> None:
        try:
            iterator = factory(cancelled)
            try:
                for value in iterator:
                    if cancelled.is_set():
                        break
                    put("item", value)
            finally:
                if close := getattr(iterator, "close", None):
                    close()
        except Exception as exc:
            put("error", exc)
        finally:
            put("done", None)

    threading.Thread(target=run, daemon=True).start()
    try:
        while True:
            kind, value = await events.get()
            if kind == "done":
                return
            if kind == "error":
                raise RuntimeError("model_inference_failed") from value
            yield value
    finally:
        cancelled.set()


class FirstAudioPriority:
    """只在首块音频合成期间暂停后续文本解码，不抢占已运行的 GPU 算子。"""

    def __init__(self, enabled: bool) -> None:
        self.enabled = enabled
        self._condition = threading.Condition()
        self._pending = 0

    @contextmanager
    def hold(self) -> Iterator[Callable[[], None]]:
        released = False

        def release() -> None:
            nonlocal released
            with self._condition:
                if not released:
                    released = True
                    self._pending -= 1
                    self._condition.notify_all()

        with self._condition:
            self._pending += 1
        try:
            yield release
        finally:
            release()

    def wait(self, stopped: Callable[[], bool]) -> bool:
        """返回是否应停止生成；轮询取消与原请求截止时间。"""
        with self._condition:
            while self.enabled and self._pending:
                if stopped():
                    return True
                self._condition.wait(timeout=0.02)
            return stopped()


class ModelAPI:
    def __init__(self, models: Any, config: dict[str, Any]) -> None:
        self.models, self.config = models, config
        self.locks = {stage: threading.Lock() for stage in ("asr", "llm", "tts")}
        self.first_audio = FirstAudioPriority(config.get("service_tts_first_audio_priority", False))
        self.prefix = SystemPrefix(config.get("service_llm_prefix_min_tokens", 0))
        self.fla = enable_fla(models, config)
        if self.fla:
            warm_long_prompt(models, config)
        self.decoder = capture_decoder(models, config)
        self.last_generation: dict[str, int | float] = {}
        self.last_asr: dict[str, float] = {}
        self.vox = VoxService(config, getattr(models, "reference_text", ""))
        self.last_tts: dict[str, Any] = {}

    def transcribe(self, pcm: bytes, cancelled: threading.Event) -> Iterator[str]:
        with acquired(self.locks["asr"], cancelled):
            started = time.monotonic()
            result = self.models.asr.recognize(pcm)
            self.last_asr = {
                "request_ms": round((time.monotonic() - started) * 1000, 1),
                "model_ms": round(self.models.asr.compute_seconds * 1000, 1),
            }
            if not cancelled.is_set():
                yield result

    @property
    def tts_models(self) -> tuple[str, ...]:
        base = (self.config["service_tts_model"],)
        return (*base, model) if (model := self.vox.model) else base

    def speech(
        self, text: str, cancelled: threading.Event, *, model: str | None = None
    ) -> Iterator[bytes]:
        if __package__:
            from .hybrid_worker import QwenPCM
        else:
            from hybrid_worker import QwenPCM
        with acquired(self.locks["tts"], cancelled):
            if model is None or model == self.config["service_tts_model"]:
                source = QwenPCM(self.models.tts, self.config, cancelled).generate(text)
            elif model == self.vox.model and self.vox.worker is not None:
                source = self.vox.worker.speech(text)
            else:
                raise ValueError("tts_model_unavailable")
            started = time.monotonic()
            first = True
            with self.first_audio.hold() as release, closing(source):
                for pcm in source:
                    if cancelled.is_set():
                        return
                    if pcm and first:
                        first = False
                        release()
                        self.last_tts = {
                            "model": model or self.config.get("service_tts_model"),
                            "first_pcm_ms": round((time.monotonic() - started) * 1000, 1),
                        }
                    if pcm:
                        yield pcm

    def _encode(
        self, messages: list[dict[str, Any]], tools: list[Any], instructions: str | None
    ) -> tuple[Any, list[int]]:
        prompt = self.models.tokenizer.apply_chat_template(
            messages,
            tools=tools or None,
            tokenize=False,
            add_generation_prompt=True,
            enable_thinking=False,
        )
        system = messages[0].get("content") if messages[0]["role"] == "system" else None
        cacheable = bool(
            self.prefix.minimum
            and not tools
            and isinstance(system, str)
            and system.startswith(instructions or "")
            and self.models.tokenizer.is_fast
        )
        inputs = self.models.tokenizer(
            [prompt], return_tensors="pt", return_offsets_mapping=cacheable
        )
        if inputs["input_ids"].shape[-1] > self.config["service_max_input_tokens"]:
            raise ValueError("context_budget_exceeded")
        prefix = []
        if cacheable:
            prefix = self.prefix.select(
                prompt,
                (instructions or system).strip(),
                inputs["input_ids"][0].tolist(),
                inputs.pop("offset_mapping")[0].tolist(),
            )
        return inputs.to("cuda:0"), prefix

    def warm_system(self, instructions: str) -> None:
        """开场白合成结束后准备首次回答。有正在生成的请求时直接跳过。"""
        lock = self.locks["llm"]
        if not self.prefix.minimum or not lock.acquire(blocking=False):
            return
        try:
            messages = [
                {"role": "system", "content": instructions},
                {"role": "user", "content": self.config["llm_warmup_text"]},
            ]
            inputs, prefix = self._encode(messages, [], instructions)
            if prefix and prefix != self.prefix.ids:
                with self.models.torch.inference_mode():
                    self.prefix.prepare(self.models.llm, inputs["input_ids"], prefix, warm=True)
        except Exception:
            logging.getLogger(__name__).exception("跳过本轮系统指令预热")
        finally:
            lock.release()

    def chat(
        self, body: dict[str, Any], cancelled: threading.Event, instructions: str | None = None
    ) -> Iterator[dict[str, Any]]:
        from transformers import StoppingCriteria, StoppingCriteriaList, TextIteratorStreamer

        messages = copy.deepcopy(body["messages"])
        tools = body.get("tools", []) if body.get("tool_choice") != "none" else []
        for message in messages:
            for call in message.get("tool_calls", []):
                arguments = call.get("function", {}).get("arguments")
                if isinstance(arguments, str):
                    call["function"]["arguments"] = json.loads(arguments)
        decoder = ToolDecoder({tool["function"]["name"] for tool in tools})
        with acquired(self.locks["llm"], cancelled):
            inputs, prefix = self._encode(messages, tools, instructions)
            deadline = time.monotonic() + self.config["generation_timeout_seconds"]
            generation_stop = threading.Event()
            priority = self.first_audio

            def stopped() -> bool:
                return (
                    cancelled.is_set() or generation_stop.is_set() or time.monotonic() >= deadline
                )

            class Stop(StoppingCriteria):
                def __call__(self, input_ids: Any, scores: Any, **kwargs: Any) -> bool:
                    return priority.wait(stopped)

            class TimedStreamer(TextIteratorStreamer):
                first = last = 0.0
                count = 0

                def put(self, value: Any) -> None:
                    if not self.next_tokens_are_prompt:
                        self.last = time.monotonic()
                        self.first = self.first or self.last
                        self.count += value.numel()
                    super().put(value)

            streamer = TimedStreamer(
                self.models.tokenizer,
                skip_prompt=True,
                skip_special_tokens=True,
                timeout=self.config["generation_timeout_seconds"],
            )
            errors: list[Exception] = []

            def generate() -> None:
                try:
                    with self.models.torch.inference_mode():
                        past = self.prefix.prepare(self.models.llm, inputs["input_ids"], prefix)
                        limit = self.config["service_max_output_tokens"]
                        if self.decoder is not None:
                            streamer.put(inputs["input_ids"].cpu())
                            for token in self.decoder.tokens(
                                inputs["input_ids"], past, limit, lambda: priority.wait(stopped)
                            ):
                                streamer.put(token)
                            streamer.end()
                            return
                        self.models.llm.generate(
                            **inputs,
                            past_key_values=past,
                            streamer=streamer,
                            do_sample=False,
                            max_new_tokens=limit,
                            stopping_criteria=StoppingCriteriaList([Stop()]),
                        )
                except Exception as exc:
                    errors.append(exc)
                    streamer.end()

            started = time.monotonic()
            worker = threading.Thread(target=generate, daemon=True)
            worker.start()
            try:
                for text in streamer:
                    if cancelled.is_set():
                        return
                    yield from decoder.feed(text)
                if errors:
                    raise RuntimeError("llm_generation_failed") from errors[0]
                if time.monotonic() >= deadline:
                    raise TimeoutError("llm_generation_deadline")
                yield from decoder.feed("", final=True)
                if streamer.count:
                    elapsed = streamer.last - streamer.first
                    self.last_generation = {
                        "input_tokens": inputs["input_ids"].shape[1],
                        "output_tokens": streamer.count,
                        "first_token_ms": round((streamer.first - started) * 1000, 1),
                        "decode_tokens_per_second": (
                            round((streamer.count - 1) / elapsed, 2) if elapsed else 0.0
                        ),
                    }
                yield {"_finish": "tool_calls" if decoder.calls else "stop"}
            finally:
                generation_stop.set()
                worker.join(self.config["generation_timeout_seconds"] + 2)
                if worker.is_alive():
                    # 不释放模型锁供新请求复用仍在生成的同一模型。
                    os._exit(70)


def synthesize(
    backend: Any, model: str, text: str, cancelled: threading.Event
) -> Iterator[bytes]:
    """HTTP 和实时管线共用模型选择，保留单引擎实验后端的调用方式。"""
    if hasattr(backend, "tts_models"):
        return backend.speech(text, cancelled, model=model)
    return backend.speech(text, cancelled)


def wav_pcm(data: bytes, max_seconds: float) -> bytes:
    try:
        with wave.open(io.BytesIO(data), "rb") as source:
            if (source.getnchannels(), source.getsampwidth(), source.getframerate()) != (
                1,
                2,
                16000,
            ):
                raise ValueError("requires_mono_16bit_16000hz_wav")
            frames = source.getnframes()
            if not 0 < frames <= max_seconds * 16000:
                raise ValueError("invalid_audio_duration")
            pcm = source.readframes(frames)
            if len(pcm) != frames * 2:
                raise ValueError("truncated_wav")
            return pcm
    except (wave.Error, EOFError) as exc:
        raise ValueError("invalid_wav") from exc


def create_app(config: dict[str, Any], backend: Any) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        if isinstance(backend, ModelAPI):
            backend.vox.start()
        try:
            yield
        finally:
            if isinstance(backend, ModelAPI):
                await asyncio.to_thread(backend.vox.close)
            asr = getattr(getattr(backend, "models", None), "asr", None)
            process = getattr(asr, "process", None)
            if process is not None and process.poll() is None:
                process.terminate()
                await asyncio.to_thread(process.wait, 10)

    app = FastAPI(title="LLMAutoTel GPU models", lifespan=lifespan, docs_url=None, redoc_url=None)
    if config.get("serve_realtime", False):
        if __package__:
            from .realtime_service import attach_realtime
        else:
            from realtime_service import attach_realtime
        attach_realtime(app, config, backend)
    ids = {
        "asr": config["asr_model"],
        "llm": config["llm_model"],
        "tts": config["service_tts_model"],
    }

    @app.middleware("http")
    async def authenticate(request: Request, call_next: Any) -> Any:
        public_site = config.get("browser_primary_url") and (
            request.url.path == "/" or request.url.path.startswith("/ui/")
        )
        if request.url.path != "/health" and not public_site:
            supplied = request.headers.get("authorization", "").removeprefix("Bearer ")
            digest = hashlib.sha256(supplied.encode()).hexdigest()
            if not config.get("token_sha256") or not hmac.compare_digest(
                digest, config["token_sha256"]
            ):
                return JSONResponse({"error": {"message": "unauthorized"}}, status_code=401)
        response = await call_next(request)
        if public_site:
            response.headers["Referrer-Policy"] = "no-referrer"
            response.headers["X-Frame-Options"] = "DENY"
            response.headers["Cache-Control"] = "no-store"
        return response

    async def payload(request: Request) -> bytes:
        result = bytearray()
        async for chunk in request.stream():
            result.extend(chunk)
            if len(result) > config["service_max_request_bytes"]:
                raise HTTPException(413, "request_too_large")
        return bytes(result)

    async def json_body(request: Request) -> dict[str, Any]:
        try:
            body = json.loads(await payload(request))
            if not isinstance(body, dict):
                raise ValueError
            return body
        except (ValueError, TypeError):
            raise HTTPException(422, "invalid_json_body") from None

    def model_check(value: Any, stage: str) -> None:
        if stage == "tts" and value in getattr(backend, "tts_models", ()):
            return
        if value != ids[stage]:
            raise HTTPException(404, "model_not_available")

    @app.get("/health")
    async def health() -> dict[str, Any]:
        return {"status": "ready", "service": "llmautotel-gpu-models", "models": ids}

    @app.get("/v1/models")
    async def catalog() -> dict[str, Any]:
        available = [ids["asr"], ids["llm"], *getattr(backend, "tts_models", (ids["tts"],))]
        catalog = {
            "object": "list",
            "data": [
                {"id": value, "object": "model", "owned_by": "local"} for value in available
            ],
        }
        if isinstance(backend, ModelAPI):
            catalog["inference"] = {
                "fla": backend.fla,
                "cuda_graph": backend.decoder is not None,
                "grouped_decode": bool(backend.decoder and backend.decoder.grouped),
                "attention": backend.decoder.mode if backend.decoder else "eager",
                "warmup_step_ms": backend.decoder.step_ms if backend.decoder else {},
                "prefix_tokens": len(backend.prefix.ids),
                "prefix_hits": backend.prefix.hits,
                "prefix_builds": backend.prefix.builds,
                "last_generation": backend.last_generation,
                "last_asr": backend.last_asr,
                "last_tts": backend.last_tts,
                "voxcpm": backend.vox.state,
            }
        return catalog

    @app.post("/v1/audio/transcriptions")
    async def transcribe(request: Request) -> dict[str, str]:
        content_type = request.headers.get("content-type", "")
        if not content_type.startswith("multipart/form-data"):
            raise HTTPException(415, "requires_multipart_wav")
        # 完全在内存解析，不使用 UploadFile 的磁盘溢出缓存。
        form = BytesParser(policy=policy.default).parsebytes(
            b"Content-Type: "
            + content_type.encode()
            + b"\r\nMIME-Version: 1.0\r\n\r\n"
            + await payload(request)
        )
        fields = {
            part.get_param("name", header="content-disposition"): part.get_payload(decode=True)
            for part in form.iter_parts()
        }
        model_check(fields.get("model", b"").decode(errors="replace"), "asr")
        try:
            pcm = wav_pcm(fields.get("file", b""), config["max_audio_seconds"])
        except ValueError:
            raise HTTPException(422, "requires_valid_mono_16bit_16000hz_wav") from None
        result = ""
        async for text in bridge(lambda stop: backend.transcribe(pcm, stop)):
            result = text
        return {"text": result}

    @app.post("/v1/audio/speech")
    async def speech(request: Request) -> StreamingResponse:
        body = await json_body(request)
        model_check(body.get("model"), "tts")
        text = body.get("input")
        if (
            not isinstance(text, str)
            or not text.strip()
            or len(text) > config["service_max_tts_chars"]
            or body.get("response_format", "pcm") != "pcm"
            or body.get("voice") != config["service_voice"]
            or body.get("instructions")
        ):
            raise HTTPException(422, "requires_pcm_reference_voice_and_nonempty_text")
        return StreamingResponse(
            bridge(lambda stop: synthesize(backend, body["model"], text, stop)),
            media_type="audio/pcm",
            headers={"X-Accel-Buffering": "no"},
        )

    @app.post("/v1/chat/completions")
    async def chat(request: Request) -> Any:
        body = await json_body(request)
        model_check(body.get("model"), "llm")
        messages = body.get("messages")
        if (
            not isinstance(messages, list)
            or not messages
            or not all(
                isinstance(m, dict) and m.get("role") in {"system", "user", "assistant", "tool"}
                for m in messages
            )
            or len(messages) > config["service_max_messages"]
        ):
            raise HTTPException(422, "invalid_messages")
        tools = body.get("tools", [])
        if not isinstance(tools, list) or any(
            not isinstance(t, dict)
            or t.get("type") != "function"
            or not isinstance(t.get("function"), dict)
            or not isinstance(t["function"].get("name"), str)
            for t in tools
        ):
            raise HTTPException(422, "invalid_tools")
        completion_id, created = "chatcmpl-" + uuid.uuid4().hex, int(time.time())

        def chunk(delta: dict[str, Any], finish: str | None = None) -> dict[str, Any]:
            return {
                "id": completion_id,
                "object": "chat.completion.chunk",
                "created": created,
                "model": ids["llm"],
                "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
            }

        async def stream() -> AsyncIterator[str]:
            yield "data: " + json.dumps(chunk({"role": "assistant"})) + "\n\n"
            async for delta in bridge(lambda stop: backend.chat(body, stop)):
                finish = delta.get("_finish")
                item = chunk({} if finish else delta, finish)
                yield "data: " + json.dumps(item, ensure_ascii=False) + "\n\n"
            yield "data: [DONE]\n\n"

        if body.get("stream", False):
            return StreamingResponse(
                stream(),
                media_type="text/event-stream",
                headers={"X-Accel-Buffering": "no", "Cache-Control": "no-cache"},
            )
        message: dict[str, Any] = {"role": "assistant", "content": ""}
        finish = "stop"
        async for delta in bridge(lambda stop: backend.chat(body, stop)):
            message["content"] += delta.get("content", "")
            if "tool_calls" in delta:
                calls = message.setdefault("tool_calls", [])
                calls.extend(
                    {k: v for k, v in call.items() if k != "index"} for call in delta["tool_calls"]
                )
            finish = delta.get("_finish", finish)
        return {
            "id": completion_id,
            "object": "chat.completion",
            "created": created,
            "model": ids["llm"],
            "choices": [{"index": 0, "message": message, "finish_reason": finish}],
        }

    return app


def main() -> None:
    import uvicorn
    from hybrid_worker import HybridModels

    config = json.loads(Path(__file__).with_name("settings.run.json").read_text())
    models = HybridModels(config)
    uvicorn.run(
        create_app(config, ModelAPI(models, config)),
        host="0.0.0.0",
        port=int(os.environ["OPENI_SELF_PORT"]),
        access_log=False,
    )


if __name__ == "__main__":
    main()
