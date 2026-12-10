"""The locked-in "does this need the internet?" check (config.SEARCH_ROUTE_PROMPT) on phrases that reach it
(a SEARCH_HINTS word, no SEARCH_PHRASES). Uses the live memory so the prompt prefix matches the running server
and its cache stays warm. Run only in the mode Garbis is in right now. Usage (from server/):
    .venv/bin/python ../bench/search_bench.py
"""
import asyncio, os, sys, time
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../server"))
from garbis_server import config, search
from garbis_server.brain import Brain
from garbis_server.memory import Memory

CASES = [  # (phrase, should search)
    ("garbis is elon musk still the ceo of tesla", True),
    ("garbis who is the president right now", True),
    ("garbis when does the new fortnite season start", True),
    ("garbis did the chiefs win yesterday", True),
    ("garbis what happened with the new gta trailer", True),
    ("garbis how old is keanu reeves", True),
    ("garbis is there a new patch for valorant", True),
    ("garbis what's the newest iphone", True),
    ("garbis when did minecraft 1.22 release", True),
    ("garbis who's winning the election", True),
    ("garbis what should i eat tonight", False),
    ("garbis i'm so tired today", False),
    ("garbis tell me something new", False),
    ("garbis do you still love me", False),
    ("garbis who is the best robot", False),
    ("garbis how old are you", False),
    ("garbis i won the match", False),
    ("garbis what happened in the last thing you said", False),
    ("garbis write me a new poem", False),
    ("garbis how was your day today", False),
    # held out: added after the wording was picked
    ("garbis who's the ceo of microsoft now", True),
    ("garbis did the lakers win last night", True),
    ("garbis when is the next call of duty release", True),
    ("garbis is the new zelda update out yet", True),
    ("garbis i lost again today", False),
    ("garbis are you still there", False),
    ("garbis who is your favorite person", False),
    ("garbis make up a new word", False),
]

async def main():
    mem = Memory(config.DATA_DIR / "memory.json", config.MEMORY_SIZE)
    mem.load()
    brain = Brain(mem, mode="high")
    right, wrong_search, missed, times = 0, [], [], []
    for text, want in CASES:
        assert search.might_need_search(text) and not search.wants_search(text), text
        t = time.perf_counter()
        got = await brain.should_search(text, "mic")
        times.append(time.perf_counter() - t)
        right += got == want
        (wrong_search if got and not want else missed if want and not got else []).append(text)
        print(f"{'ok ' if got == want else 'BAD'} {'YES' if got else 'NO '} {times[-1]:.2f}s  {text}")
    print(f"\n{right}/{len(CASES)} right; searched wrongly: {len(wrong_search)}; missed: {len(missed)}; "
          f"avg {sum(times)/len(times):.2f}s")

asyncio.run(main())
