"""The "let him decide" check (config.DECIDE_ROUTE_PROMPT, 2026-12-10): ANSWER / SEARCH / LOOK / HEARD for things
said to Garbis that no keyword caught. Phrases are real ones from logs/ plus "are you hearing this" asks.
Uses the live memory so the prompt prefix matches the running server and its cache stays warm. Run only in the
mode Garbis is in right now (other modes swap the model and slow live Garbis). Scores the real path: keyword
lists first, then brain.decide() for the rest; once as if something was overheard lately, once not.
2026-12-10 evening: with Fortnite looks in memory every remark about him went to LOOK (6-7 wrong); the "Anything about
YOU ... is ANSWER" sentence fixed it (44/44, 34/34).
Picked wording (2026-12-10, qwen3:4b-instruct) out of three tried: the plain one missed a quarter (0 wrong), one
with an example list per option sent 6 everyday remarks to LOOK/HEARD. Usage (from server/):
    .venv/bin/python ../bench/route_bench.py
"""
import asyncio, os, re, sys, time
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../server"))
from garbis_server import config, search
from garbis_server.brain import Brain
from garbis_server.conversation import wants_screen
from garbis_server.memory import Memory
from garbis_server.overheard import wants_heard

# (phrase, right answer). A wrong LOOK costs a 5-7 s look, a wrong SEARCH ~3 s, a wrong HEARD an odd reply;
# a wrong ANSWER just means the keyword lists need the phrase. So: count wrong non-ANSWERs hardest.
CASES = [
    # ---- ANSWER (from the logs unless marked) ----
    ("hey garbis, how are you feeling?", "ANSWER"),
    ("i blame you, garbis.", "ANSWER"),                       # 2026-12-10: both went to LOOK
    ("garbis do you wake up?", "ANSWER"),
    ("hey garbis, any other funny stories?", "ANSWER"),
    ("preh, you're funny garbis.", "ANSWER"),
    ("garbis give me some funny things giving facts.", "ANSWER"),
    ("hey garbis my hair is messy what to do.", "ANSWER"),
    ("hey garbis was 5 plus 5.", "ANSWER"),
    ("oh, garbis clipped that.", "ANSWER"),               # went to a look in the logs
    ("okay, garbis you are useless bro.", "ANSWER"),
    ("hey garbis, start rapping. i'll give you a beat.", "ANSWER"),
    ("hey garbis can you give me a summary of the short story of very old man with enormous wings?", "ANSWER"),
    ("hey garbis, what do you have to do?", "ANSWER"),
    ("i'm watching you, garbis.", "ANSWER"),               # went to a look in the logs
    ("garbis what's the capital of france", "ANSWER"),
    ("garbis why is that a problem", "ANSWER"),
    ("garbis that was funny", "ANSWER"),
    ("garbis tell me about that movie", "ANSWER"),
    ("garbis what should i eat tonight", "ANSWER"),
    ("garbis how old are you", "ANSWER"),
    # ---- LOOK ----
    ("hey garbis, how good would you do on this exam?", "LOOK"),
    ("here garbis, take a look. this is the exam right here.", "LOOK"),
    ("hey garbis what does it need mean in this context you can check my screen and see the context.", "LOOK"),
    ("garbis how do i beat this boss", "LOOK"),
    ("garbis what's he wearing", "LOOK"),
    ("garbis which tab should i close", "LOOK"),
    ("garbis what does that error say", "LOOK"),
    # ---- SEARCH ----
    ("garbis who won the game last night", "SEARCH"),
    ("hey garbis, how much is bitcoin?", "SEARCH"),
    ("garbis is the fortnite pirate token real", "SEARCH"),
    ("garbis when does the new spiderman movie come out", "SEARCH"),
    ("garbis who is the president of argentina right now", "SEARCH"),
    ("garbis how old is drake", "SEARCH"),
    ("garbis did the lakers win yesterday", "SEARCH"),
    # ---- HEARD (something just said near me / on the call) ----
    ("garbis are you hearing this", "HEARD"),
    ("garbis did you hear that", "HEARD"),
    ("garbis is she right", "HEARD"),
    ("garbis what do you think about what he just said", "HEARD"),
    ("garbis can you believe this guy", "HEARD"),
    ("garbis what did she just say", "HEARD"),
    ("garbis do you agree with him", "HEARD"),
    ("garbis he's lying right", "HEARD"),
    ("garbis back me up here", "HEARD"),
    ("garbis who's right, me or her", "HEARD"),
]



def keyword_route(text: str):
    """What the keyword lists catch before the check (conversation._mic_turn order)."""
    if wants_heard(text):
        return "HEARD"
    if search.wants_search(text):
        return "SEARCH"
    if wants_screen(text):
        return "LOOK"
    return None


async def main():
    memory = Memory(config.DATA_DIR / "memory.json", config.MEMORY_SIZE)
    memory.load()
    state = __import__("json").load(open(config.DATA_DIR / "state.json"))
    brain = Brain(memory, mode=state.get("mode", config.DEFAULT_MODE))
    print(f"mode {brain.mode} ({brain.model})")
    for heard in (True, False):                         # something overheard lately, or not
        right = bad = by_keyword = 0
        times = []
        cases = [(t, w) for t, w in CASES if heard or w != "HEARD"]
        for text, want in cases:
            got = keyword_route(text)
            if got:
                by_keyword += 1
            else:
                t = time.perf_counter()
                got = await brain.decide(text, "mic", heard=heard)
                times.append(time.perf_counter() - t)
            right += got == want
            if got != want:
                bad += got != "ANSWER"
                print(f"   want {want:6s} got {got:6s}  {text}")
        times.sort()
        print(f"something overheard={heard}: {right}/{len(cases)} right ({by_keyword} by keyword), "
              f"{bad} wrong non-ANSWER, check median {times[len(times) // 2]:.2f}s over {len(times)}")


asyncio.run(main())
