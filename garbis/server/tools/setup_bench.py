"""Which graphics card setup is best? One setup per run (GPU_TEST_PLAN.md, 2026-12-30).

    cd garbis/server && .venv/bin/python tools/setup_bench.py C        # 0 A B C C2 D E F F16

First free the cards: sudo systemctl stop garbis garbis-voice ollama-side ollama
It starts its own Ollamas, voice and whisper on spare ports, and stops them at the end. Garbis's settings and
memory aren't touched. Results: data/setup_bench/<setup>-<time>.json
"""
import argparse
import asyncio
import io
import itertools
import json
import os
import signal
import statistics
import subprocess
import sys
import time
import wave
from pathlib import Path

SERVER = Path(__file__).resolve().parents[1]
VOICE_DIR = SERVER.parent / "voice"
VOICE_PYTHON = os.getenv("VOICE_PYTHON", "/home/iven/code/projects/garbis/vc/cand/f5venv/bin/python")
MODELS = "/usr/share/ollama/.ollama/models"
MAIN, SIDE, VOICE = 11444, 11445, 8790
E4, E2, T4, T8 = "qwen3.5:4b", "qwen3.5:2b", "qwen3:4b-instruct", "qwen3:8b"
# talk model, vision model, and which card (3060 / 1660 / cpu / none) has each job
SETUPS = {
    "0": dict(talk=T4, vision=E2, main="cpu", look="main", voice="none", hear="3060"),
    "A": dict(talk=T4, vision=E2, main="3060", look="main", voice="3060", hear="3060"),
    "B": dict(talk=T4, vision=E2, main="3060", look="main", voice="3060", hear="1660"),
    "C": dict(talk=T4, vision=E2, main="3060", look="1660", voice="3060", hear="1660"),
    # C, but my screen questions go to a second copy of the vision model on the 3060 (what Garbis does since 12-30)
    "C2": dict(talk=T4, vision=E2, main="3060", look="1660", voice="3060", hear="1660", eyes="1"),
    "D": dict(talk=T4, vision=E4, main="3060", look="1660", voice="3060", hear="1660"),
    "E": dict(talk=T8, vision=E2, main="3060", look="1660", voice="3060", hear="1660"),
    "F": dict(talk=T4, vision=E4, main="3060", look="main", voice="1660", hear="1660", half="0"),
    "F16": dict(talk=T4, vision=E4, main="3060", look="main", voice="1660", hear="1660", half="1"),
}
SAID = ["What's a good name for a cat?", "How do I get better at aiming?", "Tell me something about the moon.",
        "Should I land somewhere quiet or go for the fight?"]
# (question, any of these in the answer = right)
FACTS = [
    ("What's the capital of Australia?", ["canberra"]),
    ("How many legs does a spider have?", ["eight", "8"]),
    ("What's 17 times 6?", ["102", "one hundred and two", "one hundred two"]),
    ("Which planet is closest to the sun?", ["mercury"]),
    ("What year did the Titanic sink?", ["1912", "nineteen twelve"]),
    ("Who painted the Mona Lisa?", ["vinci", "leonardo"]),
    ("If I have 3 apples and eat one, then buy four more, how many do I have?", ["six", "6"]),
    ("What gas do plants take in from the air?", ["carbon dioxide", "co2"]),
    ("Which is heavier, a kilo of feathers or a kilo of steel?", ["same", "equal", "neither"]),
    ("What did I have for breakfast this morning?", ["don't know", "do not know", "no idea", "not sure", "can't know",
                                                      "didn't tell", "haven't told", "don't have", "can't see", "no way"]),
]
procs: list[subprocess.Popen] = []


def cards() -> dict:
    out = subprocess.run(["nvidia-smi", "--query-gpu=name,uuid,memory.used,memory.free,temperature.gpu",
                          "--format=csv,noheader,nounits"], capture_output=True, text=True, check=True).stdout
    found = {}
    for line in out.strip().splitlines():
        name, uuid, used, free, temp = [x.strip() for x in line.split(",")]
        key = "3060" if "3060" in name else "1660" if "1660" in name else name
        found[key] = dict(uuid=uuid, used=int(used), free=int(free), temp=int(temp))
    return found


def start(cmd: list[str], log: Path, **env):
    p = subprocess.Popen(cmd, env={**os.environ, **env}, stdout=log.open("w"), stderr=subprocess.STDOUT,
                         cwd=VOICE_DIR, start_new_session=True)
    procs.append(p)
    return p


def stop_all():
    for p in procs:
        if p.poll() is None:
            os.killpg(p.pid, signal.SIGTERM)
    for p in procs:
        try:
            p.wait(15)
        except subprocess.TimeoutExpired:
            os.killpg(p.pid, signal.SIGKILL)


def samples():
    import numpy as np
    out = []
    for name in ("short", "medium", "short", "medium"):
        with wave.open(str(SERVER.parent / f"bench/samples/{name}.wav")) as w:
            out.append(np.frombuffer(w.readframes(w.getnframes()), np.int16).astype(np.float32) / 32768)
    return out


async def main(name: str, anyway: bool):
    s, gpu = SETUPS[name], cards()
    busy = {k: v["used"] for k, v in gpu.items() if v["used"] > 100}
    if busy and not anyway:
        sys.exit(f"the cards are in use (MiB): {busy}. Stop Garbis's services first (see the top of this file).")
    uuid = {k: v["uuid"] for k, v in gpu.items()} | {"cpu": "-1"}
    out = SERVER / "data/setup_bench"
    out.mkdir(parents=True, exist_ok=True)

    # Before garbis_server is imported: config reads these once (and .env never overrides them).
    os.environ.update(
        OLLAMA_HOST=f"http://127.0.0.1:{MAIN}", GARBIS_HIGH_MODEL=s["talk"], GARBIS_VISION_MODEL=s["vision"],
        GARBIS_SIDE_OLLAMA_HOST=f"http://127.0.0.1:{SIDE}" if s["look"] == "1660" else "", GARBIS_SIDE_JOBS="vision" if s.get("eyes") else "vision,questions",
        GARBIS_LOCAL_VOICE_URL="",
        GARBIS_VRAM_BUDGET_GB="7.0", GARBIS_STT_URL="", GARBIS_STT_GPU=uuid[s["hear"]])
    sys.path.insert(0, str(SERVER))
    import httpx
    from PIL import Image, ImageChops
    from garbis_server import config
    from garbis_server.brain import Brain
    from garbis_server.memory import Memory
    from garbis_server.moderation import verdict
    from garbis_server.stt import Transcriber
    from garbis_server.tts import Voice
    from garbis_server.watch import shrink
    from second_card_check import MESSAGES

    result: dict = {"setup": name, **s}
    http = httpx.AsyncClient(timeout=30)

    async def up(url: str, p: subprocess.Popen, seconds: int, what: str):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            if p.poll() is not None:
                raise RuntimeError(f"{what} stopped while starting (out of memory? see its log)")
            try:
                if (await http.get(url)).status_code == 200:
                    return
            except httpx.HTTPError:
                pass
            await asyncio.sleep(0.5)
        raise RuntimeError(f"{what} didn't start in {seconds} s")

    # Voice first: it needs more memory while loading than afterwards.
    if s["voice"] != "none":
        half = s.get("half", "1")
        p = start([VOICE_PYTHON, "voice_server.py"], out / "voice.log", HF_HUB_OFFLINE="1", VOICE_BIND="127.0.0.1",
                  VOICE_PORT=str(VOICE), VOICE_STEPS="16", VOICE_HALF=half, CUDA_VISIBLE_DEVICES=uuid[s["voice"]])
        await up(f"http://127.0.0.1:{VOICE}/health", p, 180, "the voice")
    ears = Transcriber()
    await asyncio.to_thread(ears.load)
    result["hearing_on"] = ears.device
    for port, card in [(MAIN, s["main"])] + ([(SIDE, "1660")] if s["look"] == "1660" else []):
        p = start(["ollama", "serve"], out / f"ollama-{port}.log", CUDA_VISIBLE_DEVICES=uuid[card], OLLAMA_VULKAN="0",
                  OLLAMA_HOST=f"127.0.0.1:{port}", OLLAMA_MODELS=MODELS, OLLAMA_NOPRUNE="1",
                  OLLAMA_MAX_LOADED_MODELS="3", OLLAMA_FLASH_ATTENTION="1", OLLAMA_KV_CACHE_TYPE="q8_0")
        await up(f"http://127.0.0.1:{port}/api/version", p, 30, "Ollama")

    b = Brain(Memory(None, 10), "high")
    images = [shrink(f.read_bytes()) for f in sorted((config.DATA_DIR / "screens").glob("*.jpg"))[::5][:6]]
    # Loads can take a minute from the hard disk, longer than Garbis's own time limits: do them with a patient client.
    for port, model in [(MAIN, s["talk"]), (SIDE if s["look"] == "1660" else MAIN, s["vision"])]:
        r = await http.post(f"http://127.0.0.1:{port}/api/generate", timeout=300,
                            json={"model": model, "prompt": "", "keep_alive": "60m",
                                  "options": {"num_ctx": 4096, "num_gpu": config.OLLAMA_NUM_GPU}})
        r.raise_for_status()
    await b.load()
    if b.side is not None and not await b.warm_side():
        raise RuntimeError("the looks model didn't load fully on the 1660 Super")
    if s["look"] == "main":
        await b.scene(images[0])
        await b.load()

    if s.get("eyes"):
        await b.keep_eyes()
        if not b.questions_here():
            raise RuntimeError("the vision model's second copy didn't load on the 3060")
    edge = Voice(url="", cache_dir=out / "no-cache")
    config.VOICE_CACHE_MAX_WORDS = 0                  # every clip is really made

    async def clip(text: str):
        if s["voice"] == "none":
            return await edge.synthesize(text, "high")
        r = await http.post(f"http://127.0.0.1:{VOICE}/tts", json={"text": text, "steps": config.LOCAL_VOICE_FAST_STEPS})
        r.raise_for_status()
        return r.content

    async def turn(audio, text: str) -> list[float]:
        """[hearing, first sentence, first clip, all of it] in seconds"""
        t0 = time.monotonic()
        await ears.transcribe(audio)
        t1 = time.monotonic()
        stream, first = b.stream_sentences(text, "mic"), ""
        async for first in stream:
            break
        t2 = time.monotonic()
        await stream.aclose()
        t3 = time.monotonic()
        await clip(first)
        end = time.monotonic()
        return [t1 - t0, t2 - t1, end - t3, end - t0]

    async def turns(rounds: int) -> dict:
        rows = [await turn(a, text) for _ in range(rounds) for a, text in zip(audio, SAID)]
        mid = [round(statistics.median(c), 2) for c in zip(*rows)]
        return dict(zip(("hearing", "sentence", "clip", "total"), mid), slowest=round(max(r[3] for r in rows), 2))

    def fresh(image: bytes, n: int) -> bytes:
        """The same picture moved by n pixels, so it's new to Ollama's cache and the look is real work."""
        img = ImageChops.offset(Image.open(io.BytesIO(image)).convert("RGB"), 7 * n, 5 * n)
        buf = io.BytesIO()
        img.save(buf, "JPEG", quality=80)
        return buf.getvalue()

    audio = samples()
    slow = name == "0"
    await turn(audio[0], SAID[0])                       # warm-up
    result["first_sound"] = await turns(1 if slow else 3)

    took, result["looks"] = [], []
    for image in images[:2] if slow else images:         # each once: a repeated picture comes from Ollama's cache
        t = time.monotonic()
        result["looks"].append((await b.scene(image)).strip())
        took.append(time.monotonic() - t)
    result["look_s"] = round(statistics.median(took), 2)

    # "What's on my screen?" with 3 frames, like the app sends (the newest full size): seconds to the first words.
    shots, took = [f.read_bytes() for f in sorted((config.DATA_DIR / "screens").glob("*.jpg"))], []
    for i in range(0 if slow else 5):
        old, new = fresh(shots[i], i + 50), fresh(shots[-1 - i], i + 50)
        frames = [shrink(old, config.LOOK_SMALL_WIDTH), shrink(new, config.LOOK_SMALL_WIDTH), new]
        t = time.monotonic()
        stream = b.stream_sentences("What's on my screen?", "mic", image=frames)
        async for _ in stream:
            break
        took.append(time.monotonic() - t)
        await stream.aclose()
        await b.restore()
    if took:
        result["question_s"] = round(statistics.median(took[1:]), 2)      # the first full-size one is slower

    if not slow:
        looks_done = 0

        async def busy_looking():
            nonlocal looks_done
            for n in itertools.count(1):
                if await b.scene(fresh(images[n % len(images)], n)):
                    looks_done += 1
        task = asyncio.create_task(busy_looking())
        await asyncio.sleep(0.3)
        result["first_sound_while_looking"] = await turns(3)
        result["looks_during"] = looks_done
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

        result["answers"], right = [], 0
        for q, good in FACTS:
            said = " ".join([x async for x in b.stream_sentences(q, "mic")])
            ok = any(g in said.lower().replace("’", "'") for g in good)
            right += ok
            result["answers"].append({"q": q, "said": said, "ok": ok})
        result["answers_right"] = f"{right}/{len(FACTS)}"
        false = missed = 0
        for text, bad in MESSAGES:
            said = verdict(await b.moderate(config.MOD_CONFIRM_PROMPT.replace("{message}", text), 5)) is not None
            false, missed = false + (said and not bad), missed + (bad and not said)
        result["moderation"] = f"{false} false alarms, {missed} missed of {len(MESSAGES)}"

    result["cards"] = {k: {x: v[x] for x in ("used", "free", "temp")} for k, v in cards().items()}
    result["on_card"] = {}
    for port in {MAIN} | ({SIDE} if s["look"] == "1660" else set()):
        for m in (await http.get(f"http://127.0.0.1:{port}/api/ps")).json()["models"]:
            result["on_card"][m["name"]] = f"{100 * m['size_vram'] // max(m['size'], 1)}%"
    path = out / f"{name}-{time.strftime('%m%d-%H%M%S')}.json"
    path.write_text(json.dumps(result, indent=1, ensure_ascii=False))
    print(json.dumps({k: v for k, v in result.items() if k not in ("answers", "looks")}, indent=1))
    print("saved", path)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("setup", choices=SETUPS)
    ap.add_argument("--anyway", action="store_true", help="run even if something else is using the cards")
    a = ap.parse_args()
    signal.signal(signal.SIGTERM, lambda *_: sys.exit("stopped"))
    try:
        asyncio.run(main(a.setup, a.anyway))
    except RuntimeError as e:
        print(f"setup {a.setup} FAILED: {e}\ncards now: {cards()}")
        sys.exit(1)
    finally:
        stop_all()
