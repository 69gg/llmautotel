"""Local voice gender classifier service.

Wraps JaesungHuh/voice-gender-classifier (ECAPA-TDNN) behind a small HTTP API
for the llmautotel voice pipeline:

  GET  /health   -> {"status": "ok", "model_loaded": bool}
  POST /classify -> raw 16 kHz mono s16le PCM (2 seconds recommended)
                    -> {"gender": "male"|"female", "confidence": 0.0-1.0}

Environment: VOICE_GENDER_HOST (default 127.0.0.1), VOICE_GENDER_PORT (8766),
HF_HOME for the Hugging Face cache.  Weights are loaded once at startup.
"""

from __future__ import annotations

import json
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import numpy as np
import torch
from model import ECAPA_gender

HOST = os.environ.get("VOICE_GENDER_HOST", "127.0.0.1")
PORT = int(os.environ.get("VOICE_GENDER_PORT", "8766"))
MODEL_ID = os.environ.get("VOICE_GENDER_MODEL", "JaesungHuh/voice-gender-classifier")
MAX_SECONDS = 8.0
MAX_BYTES = int(MAX_SECONDS * 32000) + 4096

# CPU 推理：尽量用满可用核，减少单次识别耗时（ECAPA-TDNN 在 8 核约 1 秒级）。
torch.set_num_threads(max(1, min(8, os.cpu_count() or 1)))

_lock = threading.Lock()
_model: ECAPA_gender | None = None


def load_model() -> ECAPA_gender:
    global _model
    if _model is not None:
        return _model

    try:
        model = ECAPA_gender.from_pretrained(MODEL_ID)
    except Exception:
        model = ECAPA_gender.from_pretrained(MODEL_ID, local_files_only=True)
    model.eval()
    model.to(torch.device("cpu"))
    _model = model
    return model


def classify(pcm: bytes) -> dict[str, str | float]:
    if len(pcm) < 6400:  # 0.2 seconds
        raise ValueError("audio too short")
    pcm = pcm[: int(MAX_SECONDS * 32000)]
    usable = len(pcm) - (len(pcm) % 2)
    samples = np.frombuffer(pcm[:usable], dtype="<i2").astype("float32") / 32768.0
    model = load_model()
    audio = torch.from_numpy(samples).unsqueeze(0)
    with _lock, torch.no_grad():
        probabilities = torch.softmax(model(audio), dim=1)[0]
    female = float(probabilities[1].item())
    male = float(probabilities[0].item())
    gender = "female" if female >= male else "male"
    return {
        "gender": gender,
        "confidence": round(max(female, male), 4),
        "female": round(female, 4),
        "male": round(male, 4),
        "seconds": round(len(samples) / 16000, 2),
    }


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args: object) -> None:
        return

    def _json(self, code: int, body: dict[str, object]) -> None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self) -> None:  # noqa: N802
        if self.path == "/health":
            self._json(
                200,
                {"status": "ok", "model_loaded": _model is not None, "model": MODEL_ID},
            )
        else:
            self._json(404, {"error": "not found"})

    def do_POST(self) -> None:  # noqa: N802
        if self.path != "/classify":
            self._json(404, {"error": "not found"})
            return
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0 or length > MAX_BYTES:
            self._json(413, {"error": "bad length"})
            return
        pcm = self.rfile.read(length)
        try:
            started = time.time()
            result = classify(pcm)
            result["elapsed_ms"] = round((time.time() - started) * 1000, 1)
        except Exception as exc:  # noqa: BLE001 - report as JSON
            self._json(400, {"error": str(exc)})
            return
        self._json(200, result)


if __name__ == "__main__":
    print("loading model...", flush=True)
    load_model()
    print(f"listening on {HOST}:{PORT}", flush=True)
    ThreadingHTTPServer((HOST, PORT), Handler).serve_forever()
