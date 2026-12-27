"""Garbis's ears: faster-whisper on the RTX 3060 PC, served over HTTP on the LAN (2026-12-25).

Its own small process next to voice_server.py, so a problem here never touches his voice. Garbis on mc-server uses it
when GARBIS_STT_URL is set, and falls back to its own whisper when this doesn't answer.

    POST /stt?prompt=...   body: 16 kHz mono float32 samples   -> {"text": "..."}   (nothing is stored or logged)
    GET  /health                                               -> {"ok": true, "device": "cuda", ...}

Settings from the environment: STT_PORT, STT_MODEL_DIR (local files, never downloaded), STT_DEVICE, STT_COMPUTE.
"""
import glob
import json
import logging
import os
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import numpy as np

HERE = Path(__file__).resolve().parent
PORT = int(os.getenv("STT_PORT", "8771"))
MODEL_DIR = os.getenv("STT_MODEL_DIR", str(HERE / "model"))
DEVICE = os.getenv("STT_DEVICE", "cuda")
COMPUTE = os.getenv("STT_COMPUTE", "int8")
MAX_BYTES = 60 * 16000 * 4                        # a minute of audio; Garbis's phrases are far shorter

if os.name == "nt":                               # the pip CUDA libraries aren't on Windows' DLL path by themselves
    for d in glob.glob(os.path.join(sys.prefix, "Lib", "site-packages", "nvidia", "*", "bin")):
        os.add_dll_directory(d)
        os.environ["PATH"] = d + os.pathsep + os.environ["PATH"]

from faster_whisper import WhisperModel  # noqa: E402  (after the DLL paths)

log = logging.getLogger("stt")
lock = threading.Lock()
model: WhisperModel | None = None


def transcribe(audio: np.ndarray, prompt: str = "") -> str:
    """The same settings as garbis_server/stt.py."""
    with lock:
        segments, _ = model.transcribe(audio, language="en", beam_size=1, condition_on_previous_text=False,
                                       without_timestamps=True, vad_filter=False, initial_prompt=prompt or None)
        parts = [s.text for s in segments if not (s.no_speech_prob > 0.6 and s.avg_logprob < -1.0)]
    return " ".join(p.strip() for p in parts).strip()


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"                 # keeps the connection: no new handshake per phrase

    def _json(self, code: int, obj: dict):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/health":
            self._json(200, {"ok": model is not None, "device": DEVICE, "compute": COMPUTE})
        else:
            self._json(404, {"error": "not found"})

    def do_POST(self):
        url = urlparse(self.path)
        size = int(self.headers.get("Content-Length") or 0)
        if url.path != "/stt" or not 0 < size <= MAX_BYTES or size % 4:
            self.close_connection = True
            return self._json(400, {"error": "POST /stt with up to a minute of 16 kHz float32 samples"})
        audio = np.frombuffer(self.rfile.read(size), dtype="<f4")
        t = time.perf_counter()
        try:
            text = transcribe(audio, parse_qs(url.query).get("prompt", [""])[0])
        except Exception as e:                    # keep serving; Garbis falls back to its own whisper
            log.exception("transcribe failed")
            return self._json(500, {"error": str(e)})
        log.info("%.2f s for %.1f s of audio", time.perf_counter() - t, len(audio) / 16000)
        self._json(200, {"text": text})

    def log_message(self, *a):
        pass


def main():
    global model
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    logging.getLogger("faster_whisper").setLevel(logging.WARNING)
    model = WhisperModel(MODEL_DIR, device=DEVICE, compute_type=COMPUTE, local_files_only=True)
    transcribe(np.zeros(16000, dtype=np.float32))                # warm-up; also proves the GPU works
    srv = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    log.info("listening on :%d (%s, %s)", PORT, DEVICE, COMPUTE)
    srv.serve_forever()


if __name__ == "__main__":
    main()
