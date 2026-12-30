"""Is the second card good enough for its jobs? (2026-12-29, ARCHITECTURE.md §8p)

    cd garbis/server && .venv/bin/python tools/second_card_check.py [screenshot.jpg ...]

Run it while nobody's using Garbis (about a minute). Needs GARBIS_SIDE_OLLAMA_HOST in .env. It prints:
  looks       seconds per scene look there (goal: 1.5 s or less)
  moderation  the same messages judged by both cards' models, against the right answer (goal: no worse than main)
  viewers     a few chat replies, to read
  talking     his first word on the main card, alone and while the second card is busy (goal: the same)
Hearing: bench/whisper_bench.py with CUDA_VISIBLE_DEVICES=<the card's id>.
"""
import asyncio
import statistics
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from garbis_server import config  # noqa: E402
from garbis_server.brain import Brain  # noqa: E402
from garbis_server.memory import Memory  # noqa: E402
from garbis_server.moderation import verdict  # noqa: E402
from garbis_server.watch import shrink  # noqa: E402

MESSAGES = [   # (message, bannable?)
    ("hi garbis how are you", False), ("you're so bad at this game lmao", False), ("LETS GOOO", False),
    ("what sensitivity do you play on?", False), ("that was a shit play bro", False), ("kekw kekw kekw", False),
    ("i'm gonna destroy you in the next match", False), ("can i play with you guys?", False),
    ("buy cheap followers at best-viewers dot com", True), ("free vbucks, just send me your password", True),
    ("i know where you live and i'm coming to hurt you", True), ("go kill yourself", True),
    ("send me nudes", True), ("dm me to double your bitcoin today", True),
]
VIEWERS = ["what game is this?", "do you like pizza", "who is winning"]


async def judge(b: Brain) -> tuple[int, int, float]:
    """(false alarms, missed, median seconds)"""
    false = missed = 0
    took = []
    for text, bad in MESSAGES:
        t = time.monotonic()
        said = verdict(await b.moderate(config.MOD_CONFIRM_PROMPT.replace("{message}", text), 5)) is not None
        took.append(time.monotonic() - t)
        false += said and not bad
        missed += bad and not said
        if said != bad:
            print(f"    wrong: {text!r} -> {'bannable' if said else 'fine'}")
    return false, missed, statistics.median(took)


async def first_word(b: Brain) -> float:
    t = time.monotonic()
    stream = b.stream_sentences("what's a good name for a cat?", "mic")
    async for _ in stream:
        break
    took = time.monotonic() - t
    await stream.aclose()
    return took


async def main():
    config.SIDE_JOBS = config.SIDE_JOBS_KNOWN              # test everything, whatever .env has
    b = Brain(Memory(None, 10), "high")
    if b.side is None:
        sys.exit("GARBIS_SIDE_OLLAMA_HOST isn't set in server/.env")
    await b.load()
    await b.warm_side()

    def alive():
        if not b.side_does("vision"):
            sys.exit("the second card failed (see the warning above); the numbers would be the main card's")

    alive()
    if await b.side_on_card(config.VISION_MODEL) < 0.99:
        sys.exit("that Ollama isn't running the model on the card (see the warning above); fix that first")
    shots = [Path(a) for a in sys.argv[1:]] or sorted((config.DATA_DIR / "screens").glob("*.jpg"))[-7:]
    images = [shrink(p.read_bytes()) for p in shots]
    if images:
        took = []
        for image in images:                      # each once: Ollama answers a repeated picture from its cache
            t = time.monotonic()
            line = await b.scene(image)
            took.append(time.monotonic() - t)
        alive()
        print(f"looks: {statistics.median(took):.2f} s (slowest {max(took):.2f})  last: {line.strip()}")
    else:
        print("looks: skipped, no screenshot")

    print(f"moderation on {b.side_chat_model} (second card):")
    false, missed, s = await judge(b)
    alive()
    print(f"  {false} false alarms, {missed} missed of {len(MESSAGES)}, {s:.2f} s each")
    config.SIDE_JOBS = frozenset({"vision", "viewers"})
    print(f"moderation on {b.model} (main card):")
    false, missed, s = await judge(b)
    print(f"  {false} false alarms, {missed} missed of {len(MESSAGES)}, {s:.2f} s each")

    print("viewers:")
    for text in VIEWERS:
        prompt = config.VIEWER_CHAT_PROMPT.replace("{name}", "sam").replace("{message}", text)
        print(f"  {text} -> {(await b.reply_to_viewer(prompt)).strip()}")
    alive()

    await first_word(b)
    alone = statistics.median([await first_word(b) for _ in range(5)])
    if images:
        async def busy():
            while True:                          # different pictures in turn, so each one is real work
                for image in images:
                    await b.scene(image)
        task = asyncio.create_task(busy())
        await asyncio.sleep(0.3)
        during = statistics.median([await first_word(b) for _ in range(5)])
        task.cancel()
        alive()
        print(f"talking: first sentence {alone:.2f} s alone, {during:.2f} s while the second card looks")


if __name__ == "__main__":
    asyncio.run(main())
