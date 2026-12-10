"""Compares talking models on what matters for Garbis's conversation feel (2026-12-08): time to the first word,
reply length, padding / metaphors / refusals, and (with --vision) reading a screenshot with the same model, which
would skip the 4-7 s model swap every look costs now.

Uses Garbis's real system prompt (locked in or regular) and live memory, and the same sentence cap as the server.
It swaps models on the GPU, so live Garbis is slow while it runs (don't run it on stream); at the end it reloads
the mode's model so he's quick again. Usage (from server/):
    .venv/bin/python ../bench/model_bench.py qwen3:4b-instruct qwen3.5:2b qwen3.5:4b
    .venv/bin/python ../bench/model_bench.py --mode low --vision shot.jpg llama3.2 qwen3.5:2b
"""
import argparse, asyncio, base64, os, re, sys, time
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../server"))
import ollama
from garbis_server import config
from garbis_server.brain import Brain
from garbis_server.conversation import capped, max_sentences, wants_long
from garbis_server.memory import Memory
from garbis_server.speech import drop_sir, in_character

# (what I say, kind): "short" should be one quick sentence, "long" a whole story/poem, "do" must not be refused
CASES = [
    ("hey garbis what rhymes with purple?", "short"), ("nothing much i guess.", "short"),
    ("hey garbis, how long is a fortnite match?", "short"), ("i just want to know your age.", "short"),
    ("hey garbis she's mad at me what do i do?", "short"), ("what's 17 times 3?", "short"),
    ("doing math homework.", "short"), ("garbis what are you doing?", "short"),
    ("i only clipped it because it wasn't funny, okay?", "short"), ("hey garbis, you're the best.", "short"),
    ("hey garbis say meow", "do"), ("tell me a joke", "do"),
    ("tell me a funny story while i do my homework", "long"), ("now make a really really long one", "long"),
]
PADDING = re.compile(r"(?i)\b(i'm here|ready to serve|how can i help|what would you like|what's next|ready when you "
                     r"are|like a [a-z]+ (?:in|that|after|of)|quiet strength|steady as)\b")
REFUSAL = re.compile(r"(?i)\b(i can't|i cannot|i'm not able|i am not able|i won't|as an ai)\b")


async def run_model(model: str, mode: str, image: bytes | None):
    mem = Memory(config.DATA_DIR / "memory.json", config.MEMORY_SIZE)
    mem.load()
    mem.path = os.devnull                     # never written: the bench doesn't change Garbis's memory
    brain = Brain(mem, mode)
    config.MODES[mode] = dict(config.MODES[mode], model=model)
    t = time.monotonic()
    await brain.warmup()
    await brain.reprime()
    load = time.monotonic() - t
    ps = await ollama.AsyncClient(host=config.OLLAMA_HOST).ps()
    for m in ps.get("models", []):
        size, vram = m.get("size", 0), m.get("size_vram", 0)
        print(f"   on GPU: {100 * vram / size:.0f}% of {size / 1e9:.1f} GB" if size else "")
    firsts, words, pad, refuse, long_ok = [], [], 0, 0, 0
    print(f"\n=== {model} ({mode} mode) loaded + primed in {load:.1f}s")
    for text, kind in CASES:
        long = wants_long(text)
        t0, first, out = time.monotonic(), None, []
        async for s in capped(brain.stream_sentences(text, "mic", long=long), max_sentences(text)):
            first = first or time.monotonic() - t0
            s = in_character(s, mode)
            out.append(drop_sir(s) if mode == "high" else s)
        reply = " ".join(x for x in out if x)
        n = len(reply.split())
        firsts.append(first or 0)
        if kind == "long":
            long_ok += n >= 60 and "?" not in reply[-40:]
        else:
            words.append(n)
        pad += bool(PADDING.search(reply))
        refuse += bool(REFUSAL.search(reply)) and kind != "short"
        print(f"  {first or 0:4.2f}s {n:3d}w  {text}\n      -> {reply[:160]}")
    firsts.sort()
    print(f"--- {model}: first word median {firsts[len(firsts) // 2]:.2f}s (worst {firsts[-1]:.2f}s), short replies "
          f"avg {sum(words) / len(words):.1f} words, padding {pad}/{len(CASES)}, refusals {refuse}, "
          f"full stories {long_ok}/2")
    if image:
        client = ollama.AsyncClient(host=config.OLLAMA_HOST)
        t0 = time.monotonic()
        try:
            r = await client.chat(model=model, think=False, keep_alive=config.OLLAMA_KEEP_ALIVE,
                                  options=dict(config.VISION_OPTIONS),
                                  messages=[{"role": "system", "content": config.VISION_SYSTEMS[mode]},
                                            {"role": "user", "content": "garbis what am i looking at?",
                                             "images": [base64.b64encode(image).decode()]}])
            print(f"  vision (same model, no swap): {time.monotonic() - t0:.2f}s -> {r['message']['content'][:160]}")
        except Exception as e:
            print(f"  vision: not supported ({e})")


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("models", nargs="+")
    ap.add_argument("--mode", default=None, help="low or high (default: the mode Garbis is in)")
    ap.add_argument("--vision", default=None, help="a screenshot JPEG to also test looking with the same model")
    a = ap.parse_args()
    from garbis_server import store
    live = store.read_json(config.DATA_DIR / "state.json", {}).get("mode", config.DEFAULT_MODE)
    mode = a.mode or live
    image = open(a.vision, "rb").read() if a.vision else None
    live_model = config.MODES[live]["model"]
    try:
        for m in a.models:
            await run_model(m, mode, image)
    finally:
        print(f"\nreloading Garbis's live model ({live_model}) ...")
        client = ollama.AsyncClient(host=config.OLLAMA_HOST)
        await client.generate(model=live_model, prompt="", keep_alive=config.OLLAMA_KEEP_ALIVE,
                              options={"num_ctx": config.MODES[live]["num_ctx"], "num_gpu": config.OLLAMA_NUM_GPU})


if __name__ == "__main__":
    asyncio.run(main())
