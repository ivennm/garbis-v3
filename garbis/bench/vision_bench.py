"""
GPU check for constant watch (BIG_UPDATE_PLAN.md phase 4): how fast is a "scene look" on the brain PC, and what does
swapping between the talking model and the vision model cost?

    cd garbis/server && .venv/bin/python ../bench/vision_bench.py shot1.jpg [shot2.jpg ...]

Each image is resized to 768 / 1280 / 1920 px wide (ffmpeg) and looked at 3 times warm. Run it only while nobody's
using Garbis: it unloads his talking model, then loads it back at the end.
"""
import asyncio
import pathlib
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "server"))

import ollama  # noqa: E402

from garbis_server import config  # noqa: E402

SCENE_PROMPT = ("In under 12 words, what's going on in this game right now? (lobby, menu, fighting, building, "
                "driving, looting, in the storm, spectating, victory...)")
WIDTHS = (768, 1280, 1920)
RUNS = 3


def resized(src: pathlib.Path, width: int, out: pathlib.Path) -> bytes:
    dst = out / f"{src.stem}_{width}.jpg"
    subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-i", str(src), "-vf", f"scale={width}:-2", "-q:v", "4",
                    str(dst)], check=True)
    return dst.read_bytes()


async def look(client, image: bytes) -> dict:
    t = time.monotonic()
    r = await client.chat(model=config.VISION_MODEL, think=False, stream=False, keep_alive=config.OLLAMA_KEEP_ALIVE,
                          options=dict(config.VISION_OPTIONS, num_predict=30),
                          messages=[{"role": "user", "content": SCENE_PROMPT, "images": [image]}])
    return {"s": time.monotonic() - t, "load": r.get("load_duration", 0) / 1e9,
            "in": r.get("prompt_eval_count", 0), "in_s": r.get("prompt_eval_duration", 0) / 1e9,
            "out": r.get("eval_count", 0), "text": r["message"]["content"].strip().replace("\n", " ")}


async def talk_first_word(client, model: str) -> tuple[float, float]:
    """(seconds to the first streamed token, load seconds) for a short question to the talking model."""
    t = time.monotonic()
    stream = await client.chat(model=model, stream=True, think=False, keep_alive=config.OLLAMA_KEEP_ALIVE,
                               options={"num_ctx": 4096, "num_predict": 20, "num_gpu": config.OLLAMA_NUM_GPU},
                               messages=[{"role": "user", "content": "Say hi in five words."}])
    first, load = None, 0.0
    async for part in stream:
        if first is None and part["message"]["content"]:
            first = time.monotonic() - t
        if part.get("done"):
            load = part.get("load_duration", 0) / 1e9
    return first or 0.0, load


async def loaded(client) -> str:
    ps = await client.ps()
    return ", ".join(f"{m.model} {m.size_vram / 1e9:.2f} GB" for m in ps.models) or "nothing"


async def main(paths: list[str]):
    talk = config.MODES["high"]["model"]
    client = ollama.AsyncClient(host=config.OLLAMA_HOST)
    out = pathlib.Path(tempfile.mkdtemp())
    print(f"brain {config.OLLAMA_HOST}; loaded: {await loaded(client)}")

    first = resized(pathlib.Path(paths[0]), WIDTHS[0], out)
    r = await look(client, first)
    print(f"swap to {config.VISION_MODEL} + first look: {r['s']:.2f} s (load {r['load']:.2f} s); "
          f"loaded: {await loaded(client)}")

    for path in paths:
        for width in WIDTHS:
            image = resized(pathlib.Path(path), width, out)
            runs = [await look(client, image) for _ in range(RUNS)]
            avg = sum(x["s"] for x in runs) / RUNS
            x = runs[-1]
            print(f"{pathlib.Path(path).name} {width:>4} px: {avg:.2f} s avg ({x['in']} image+prompt tokens in "
                  f"{x['in_s']:.2f} s, {x['out']} out) -> {x['text'][:90]!r}")

    first_word, load = await talk_first_word(client, talk)
    print(f"swap back to {talk}: first word {first_word:.2f} s (load {load:.2f} s); loaded: {await loaded(client)}")
    first_word, _ = await talk_first_word(client, talk)
    print(f"{talk} warm: first word {first_word:.2f} s")


if __name__ == "__main__":
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    asyncio.run(main(sys.argv[1:]))
