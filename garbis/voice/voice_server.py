"""Garbis's locked-in voice: an F5-TTS clone of Ryan, served over HTTP on the LAN.

Runs on whichever machine has the GPU for it (the RTX 3060 PC, or mc-server's 1650 with fewer steps).
The model and the reference clip are local files, so the voice never changes unless we change it.

    POST /tts     {"text": "...", "steps": 32, "pad": 0.3}   -> audio/mpeg (24 kHz mono, 48 kbit/s CBR, like edge-tts)
    GET  /health                                  -> {"ok": true, "steps": 32, ...}

One request at a time (the GPU does one sentence at a time anyway); others wait their turn.
Settings come from the environment: VOICE_BIND, VOICE_PORT, VOICE_STEPS, VOICE_SPEED, VOICE_REF, VOICE_DEVICE, VOICE_MODEL_DIR,
VOICE_HALF (1 = fp16 model: 2.2x faster on the RTX 3060; keep 0 on the GTX 1650, where fp16 is 4x slower).

The model files are local (VOICE_MODEL_DIR, default ./models), never fetched at startup:
    models/model_1250000.safetensors           from hf://SWivid/F5-TTS/F5TTS_v1_Base/
    models/vocos/config.yaml, pytorch_model.bin from hf://charactr/vocos-mel-24khz
"""
import json
import logging
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import lameenc
import numpy as np
import soundfile as sf
import torch
import torchaudio
from f5_tts.api import F5TTS


def _load_wav(path, *a, **kw):
    """torchaudio.load without torchcodec: newer torchaudio decodes through torchcodec, which needs FFmpeg
    DLLs that Windows doesn't have (2026-12-14, on the 3060 PC). F5 only reads the reference wav with it."""
    data, sr = sf.read(str(path), dtype="float32", always_2d=True)
    return torch.from_numpy(data.T.copy()), sr


torchaudio.load = _load_wav

HERE = Path(__file__).resolve().parent
# 2026-12-28: "less sped up". ryan-ref.wav is Ryan at +70% (~25 chars/s) and F5 copies its pace; ryan-ref-calm.wav is the
# same clip at 75% speed, same pitch (ffmpeg atempo=0.75). Don't use VOICE_SPEED for this: the extra room at 0.72 made
# him add words from the clip ("Not you. You're far ahead..."). VOICE_REF=ryan-ref.wav brings the old voice back.
REF_AUDIO = str(HERE / os.getenv("VOICE_REF", "ryan-ref-calm.wav"))
# What Ryan says in the clip (F5 needs the words of the reference clip).
REF_TEXT = ("Right, so the quickest fix is to restart the router, then check if the lights come back. "
            "If that doesn't work, it's probably your ISP, not you.")
PORT = int(os.getenv("VOICE_PORT", "8770"))
BIND = os.getenv("VOICE_BIND", "0.0.0.0")           # 127.0.0.1 when Garbis is on the same machine
STEPS = int(os.getenv("VOICE_STEPS", "32"))        # 2026-12-14: 32 = the sample the user picked
SPEED = float(os.getenv("VOICE_SPEED", "1.0"))
DEVICE = os.getenv("VOICE_DEVICE", "cuda")
HALF = os.getenv("VOICE_HALF", "0") == "1"
MODEL_DIR = Path(os.getenv("VOICE_MODEL_DIR", str(HERE / "models")))
# 2026-12-19: F5 sizes a line from its length against REF_TEXT, so "I'm here." / "Still here." got ~0.35 s and came
# out silent (any steps, fp16 or fp32). Lines that would be shorter than this get this much room instead.
MIN_GEN_S = float(os.getenv("VOICE_MIN_S", "0.6"))   # 1.0 drew short lines out slow and low
# 2026-12-22: sized by REF_TEXT alone (Ryan reads it at ~25 chars/s), short and mid lines lost their last word:
# "I call you Iven." got 0.62 s and said only "You". Every line gets this much more room on top.
PAD_S = float(os.getenv("VOICE_PAD_S", "0.3"))
REF_S = sf.info(REF_AUDIO).duration
MAX_CHARS = 400                                    # one sentence; longer is a mistake upstream
BITRATE_KBPS = 48                                  # Garbis estimates clip length from this (config.TTS_BITRATE)

log = logging.getLogger("voice")
lock = threading.Lock()
model: F5TTS | None = None


def load() -> F5TTS:
    t = time.time()
    m = F5TTS(model="F5TTS_v1_Base", ckpt_file=str(MODEL_DIR / "model_1250000.safetensors"),
              vocoder_local_path=str(MODEL_DIR / "vocos"), device=DEVICE)
    # 2026-12-14: the 1650 has no fast fp16 (4x slower), the 3060 does (2.2x faster). The vocoder stays fp32.
    m.ema_model.half() if HALF else m.ema_model.float()
    m.vocoder.float()
    log.info("loaded in %.1f s", time.time() - t)
    return m


def synth(text: str, steps: int, pad: float = PAD_S) -> tuple[bytes, float, float]:
    """mp3 bytes, seconds of audio, seconds it took."""
    t = time.time()
    est = REF_S * len(text.encode()) / len(REF_TEXT.encode()) / SPEED     # what F5 would give it
    fix = REF_S + max(MIN_GEN_S, est + pad)
    with lock:
        wav, sr, _ = model.infer(REF_AUDIO, REF_TEXT, text, nfe_step=steps, speed=SPEED, fix_duration=fix,
                                 show_info=lambda *a: None, progress=None)
    took = time.time() - t
    pcm = (np.clip(np.asarray(wav, dtype=np.float32), -1, 1) * 32767).astype(np.int16)
    enc = lameenc.Encoder()
    enc.set_bit_rate(BITRATE_KBPS)
    enc.set_in_sample_rate(sr)
    enc.set_channels(1)
    enc.set_quality(2)
    mp3 = enc.encode(pcm.tobytes()) + enc.flush()
    return bytes(mp3), len(pcm) / sr, took


class Handler(BaseHTTPRequestHandler):
    def _send(self, code: int, body: bytes, ctype: str = "application/json"):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _json(self, code: int, obj: dict):
        self._send(code, json.dumps(obj).encode())

    def do_GET(self):
        if self.path == "/health":
            self._json(200, {"ok": model is not None, "steps": STEPS, "half": HALF, "speed": SPEED, "ref": Path(REF_AUDIO).name, "pad": PAD_S,
                             "device": DEVICE, "busy": lock.locked()})
        else:
            self._json(404, {"error": "not found"})

    def do_POST(self):
        if self.path != "/tts":
            return self._json(404, {"error": "not found"})
        try:
            req = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
            text = str(req.get("text", "")).strip()
            steps = int(req.get("steps") or STEPS)
            pad = float(req.get("pad", PAD_S))
        except (ValueError, TypeError):
            return self._json(400, {"error": "bad json"})
        if not text or len(text) > MAX_CHARS or not 1 <= steps <= 64 or not 0 <= pad <= 3:
            return self._json(400, {"error": "text must be 1-%d chars, steps 1-64, pad 0-3" % MAX_CHARS})
        try:
            mp3, secs, took = synth(text, steps, pad)
        except Exception as e:                       # keep serving; Garbis falls back to edge-tts
            log.exception("synth failed")
            return self._json(500, {"error": str(e)})
        log.info("%.2f s for %.2f s of audio (%d steps): %r", took, secs, steps, text[:60])
        self._send(200, mp3, "audio/mpeg")

    def log_message(self, *a):                       # per-request lines come from do_POST instead
        pass


def main():
    global model
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    model = load()
    _, secs, took = synth("Ready when you are.", STEPS)          # first run compiles kernels
    log.info("warm: %.2f s for %.2f s of audio", took, secs)
    if DEVICE.startswith("cuda"):
        log.info("VRAM peak %.2f GB", torch.cuda.max_memory_allocated() / 1e9)
    srv = ThreadingHTTPServer((BIND, PORT), Handler)
    log.info("listening on :%d, %d steps, %s", PORT, STEPS, "fp16" if HALF else "fp32")
    srv.serve_forever()


if __name__ == "__main__":
    main()
