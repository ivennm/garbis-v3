"""
Dynamic commands (2026-12-19): standing orders I give him in my own words, carried out when something happens.

    "garbis, every time you hear 'what the dog doing', say woof woof"     phrase -> exact words, every time
    "garbis, when Kristi talks, tell her I'm gonna pee"                   person -> a line he makes up, once
    "garbis, every time someone says gg, say something funny"            phrase -> a new line each time
    "garbis, in 5 seconds say something funny"                            time   -> (kept by reminders.py)

is_definition() spots one with a few cue words (no model); brain.parse_task() turns the sentence into a Task (the
talking model, JSON out), and he says back what he understood. "say" lines are exact words, played at once; "do"
lines are an instruction the brain carries out each time (different every time), with what was just said as context.

A person trigger fires on their voice (voices.py, once their voice is learned) or when I say they're back
("Kristi's back"). Phrase triggers match what anyone near him says, mic or call, a little fuzzily (whisper writes
"what's a dog doing" for "what the dog doing"). A match takes the phrase: it isn't also answered or routed.

"what are your commands?", "stop the woof woof one", "clear all your commands". Kept in data/tasks.json.
"""
import difflib
import json
import logging
import re
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Optional

from . import config, store

log = logging.getLogger(__name__)

_WORDS = re.compile(r"[a-z0-9']+")
_WAKE = re.compile(rf"^\W*(?:(?:hey|yo|okay|ok)\W+)?{config.WAKE_WORD}\W*|\W*\b{config.WAKE_WORD}\W*$", re.I)


def _norm(text: str) -> str:
    return " ".join(_WORDS.findall(text.lower().replace("’", "'").replace("'", "")))


# ---- spotting one (no model) ----
_WHEN = r"(?:every ?time|whenever|each time|any ?time|next time|the next time|if|when|once|as soon as)"
_EVENT = (r"(?:you hear|u hear|hear (?:someone|anyone|somebody|her|him|them)|someone says|anyone says|somebody says|"
          r"anybody says|i say|he says|she says|they say|people say|\w+ says|\w+ talks|\w+ speaks|"
          r"(?:\w+ )?(?:is|s|comes|gets|got) back|(?:\w+ )?joins|(?:\w+ )?is here|you see)")
_DEFINE = [
    # no "do" / "go" / "answer": "when you hear me laugh, what do you think?" is a question
    re.compile(rf"\b{_WHEN}\b.*\b{_EVENT}\b.*\b(?:say|tell|ask|roast|sing|bark|yell|scream|compliment|greet|"
               rf"welcome|play)\b(?! you\b)"),
    re.compile(rf"\b(?:say|tell|ask|roast|sing|bark|yell|greet|welcome)\b(?! you\b).*\b{_WHEN}\b.*\b{_EVENT}\b"),
    re.compile(r"\b(?:tell|ask|let|remind|greet|welcome) (?!me\b|us\b|chat\b|the chat\b)\w+\b.*\bwhen\b.*"
               r"\b(?:back|hear (?:her|his|their) voice|talks|speaks|joins|here|returns|comes)\b"),
]
# "in 5 seconds, say something funny" (not "remind me": that's reminders.py)
_TIMED = re.compile(r"^(?:in|after)\s+(?:\d+|a|an|one|two|three|four|five|ten|fifteen|twenty|thirty|a few|half an)"
                    r"\s+(?:\w+\s+)?(?:seconds?|secs?|minutes?|mins?|hours?)\b.*\b(?:say|tell|do|sing|roast|make|"
                    r"give|ask|yell|bark)\b")
_NOUN = r"(?:commands?|tasks?|rules?|triggers?|orders?|things?|ones?)"
_LIST = re.compile(rf"\b(?:what|which|list|read|tell me|any|how many)\b.*\b(?:dynamic |standing |your |the )*"
                   rf"(?:commands|tasks|rules|triggers|orders)\b")
_CANCEL = re.compile(rf"\b(?:stop|cancel|delete|remove|clear|forget|drop|scrap|end|quit|no more)\b.*\b{_NOUN}\b")
_ALL = re.compile(r"\b(?:all|every|everything)\b")


def is_definition(text: str) -> bool:
    t = _norm(_WAKE.sub("", text))
    if re.search(r"\bremind (?:me|us)\b", t):
        return False                                         # reminders.py
    return bool(_TIMED.search(t) or any(p.search(t) for p in _DEFINE))


def command(text: str, has_tasks: bool = True) -> Optional[str]:
    """ "task_set" / "task_list" / "task_cancel" or None. Cancel and list only count when there's something to
    cancel or list (has_tasks), so "stop that thing" with no commands isn't one."""
    t = _norm(_WAKE.sub("", text))
    if re.search(r"\b(?:chat|bot|twitch|stream|mod|streamelements|nightbot) (?:commands?|rules?)\b", t):
        return None                                          # "what are the chat commands": Twitch's, not his
    if has_tasks and _CANCEL.search(t):
        return "task_cancel"
    if _LIST.search(t) and re.search(r"\b(?:commands|tasks|rules|triggers|orders)\b", t):
        return "task_list"
    if is_definition(text):
        return "task_set"
    return None


# ---- the orders ----
@dataclass
class Task:
    trigger: str                  # "phrase" | "person"
    phrase: str = ""              # what to listen for (trigger "phrase")
    person: str = ""              # whose voice / who's back (trigger "person")
    say: str = ""                 # exact words to say ...
    do: str = ""                  # ... or an instruction for the brain, carried out fresh each time
    repeat: bool = True
    said: str = ""                # how I said it (for "what are your commands" and cancelling by words)
    set_at: float = 0.0
    fired: int = 0
    last_fired: float = field(default=0.0, compare=False)


def from_parsed(d: dict, said: str) -> Optional[tuple[str, object]]:
    """The brain's JSON -> ("task", Task) / ("timed", (seconds, say, do)) / None if it doesn't hold together."""
    if not isinstance(d, dict):
        return None
    trig = str(d.get("trigger", "")).lower().strip()
    say = str(d.get("say") or "").strip().strip('"“”')
    do = str(d.get("do") or "").strip().strip('"“”')
    if not (say or do):
        return None
    if say:
        say = _my_words(say, said, str(d.get("phrase") or ""))
    # the model sometimes files a description or a message as exact words (2026-12-19, live): "say something funny"
    # -> say "something funny"; "tell her I went to get food" -> say "I went to get food" (as if HE went)
    if say and not do:
        if _DESCRIBES.search(_norm(say)):
            say, do = "", f"say {say}"
        elif re.search(r"\b(?:tell|let \w+ know|ask)\b", _norm(said)):
            who = str(d.get("person") or "them").strip() or "them"
            say, do = "", f'tell {who}: "{say}"'

    repeat = d.get("repeat")
    repeat = repeat if isinstance(repeat, bool) else str(repeat).lower() in ("true", "yes", "1")
    if trig == "time":
        try:
            secs = float(d.get("seconds") or 0)
        except (TypeError, ValueError):
            return None
        if not 0 < secs <= config.REMINDER_MAX_S:
            return None
        return "timed", (secs, say, do)
    if trig == "phrase":
        phrase = _norm(str(d.get("phrase") or ""))
        if not phrase or phrase in ("garbis",):
            return None
        return "task", Task("phrase", phrase=phrase, say=say, do=do, repeat=repeat, said=said)
    if trig == "person":
        person = _norm(str(d.get("person") or "")).split(" ")[0]
        if not person or person in ("someone", "anyone", "somebody", "me", "you", "i"):
            return None
        return "task", Task("person", person=person, say=say, do=do, repeat=repeat, said=said)
    return None


_DESCRIBES = re.compile(r"^(?:something|anything|whatever|some|a|an|smth|stuff)\b|\b(?:joke|funny|roast|compliment|"
                        r"greeting|shout ?out|random)\b")


def _my_words(say: str, said: str, phrase: str = "") -> str:
    """Exact words come from my own sentence, not the model's copy of them: qwen3:4b turns "woof woof" into
    "woof wo's" / "woof wo" every time (2026-12-20), however it's asked. The stretch of my sentence closest to its
    version (not the trigger phrase) is what he says."""
    words = re.findall(r"[A-Za-z0-9']+", said or "")
    target = _norm(say)
    if not words or not target or f" {target} " in f" {_norm(said)} ":
        return say
    n = len(target.split())
    best, score = say, 0.0
    for size in range(max(1, n - 1), n + 3):
        for i in range(0, len(words) - size + 1):
            cand = " ".join(words[i:i + size])
            if phrase and _norm(cand) and _norm(cand) in _norm(phrase):
                continue
            sc = _similar(_norm(cand), target)
            if sc > score:
                best, score = cand, sc
    return best if score >= 0.6 else say


def _say_you(text: str) -> str:
    """ "tell her I'm gonna pee" said back to me: "tell her you're gonna pee"."""
    swap = {"i": "you", "me": "you", "my": "your", "mine": "yours", "i'm": "you're", "im": "you're",
            "myself": "yourself", "i'll": "you'll", "i've": "you've", "am": "are"}
    return " ".join(swap.get(w.lower(), w) for w in text.split())


def confirm_line(t: Task) -> str:
    if t.trigger == "phrase":
        when = f'{"Every time" if t.repeat else "Next time"} I hear "{t.phrase}"'
    else:
        when = f"{'Every time' if t.repeat else 'When'} {t.person.title()} talks"
    what = f'I\'ll say "{t.say}"' if t.say else f"I'll {_say_you(t.do)}"
    return f"Got it. {when}, {what}."


def describe(t: Task) -> str:
    trig = f'"{t.phrase}"' if t.trigger == "phrase" else t.person.title()
    return f'{trig}: {t.say and chr(34) + t.say + chr(34) or _say_you(t.do)}'


def _similar(a: str, b: str) -> float:
    return difflib.SequenceMatcher(None, a, b).ratio()


def phrase_in(phrase: str, heard: str) -> bool:
    """Exact words anywhere, or close enough over the same number of words (whisper's spelling of slang)."""
    p, h = _norm(phrase), _norm(heard)
    if not p or not h:
        return False
    if f" {p} " in f" {h} ":
        return True
    pw, hw = p.split(), h.split()
    if len(pw) < 2:
        return False                                        # one word: exact only
    for n in {len(pw) - 1, len(pw), len(pw) + 1}:
        for i in range(0, max(1, len(hw) - n + 1)):
            if _similar(p, " ".join(hw[i:i + n])) >= config.TASK_PHRASE_MATCH:
                return True
    return False


def name_matches(person: str, name: str) -> bool:
    """ "kristi" ~ "kristy" / "christy" / "kristika" (whisper spells names every way)."""
    a, b = _norm(person), _norm(name)
    if not a or not b:
        return False
    a, b = a.replace("ch", "k").replace("c", "k"), b.replace("ch", "k").replace("c", "k")
    short, long_ = sorted((a, b), key=len)
    return a == b or _similar(a, b) > 0.8 or (len(short) >= 5 and long_.startswith(short))   # not "chris"


_BACK = re.compile(r"\b(?P<n>[a-z]+)(?:s| is| has| just)? (?:back|here|home|joined|returned|came back|is back)\b")


def back_name(text: str) -> Optional[str]:
    """ "kristi's back" / "kristi is here" -> "kristi"."""
    m = _BACK.search(_norm(text))
    return m.group("n") if m and m.group("n") not in ("i", "im", "were", "youre", "hes", "shes", "theyre",
                                                         "we", "you", "he", "she", "they", "its", "it", "thats") else None


class Tasks:
    def __init__(self, path: Optional[Path] = None, clock=time.time):
        self.path = Path(path) if path else None
        self.clock = clock
        self.items: list[Task] = []

    def load(self):
        if self.path is None:
            return
        raw = store.read_json(self.path, [])
        names = Task.__dataclass_fields__
        self.items = [Task(**{k: v for k, v in r.items() if k in names and k != "last_fired"})
                      for r in raw if isinstance(r, dict) and r.get("trigger") in ("phrase", "person")]
        for t in self.items:                       # saved before _my_words (12-20: "woof wo"): heal from my sentence
            if t.say and t.said:
                t.say = _my_words(t.say, t.said, t.phrase)
        if self.items:
            log.info("tasks: %d standing orders", len(self.items))

    def _save(self):
        if self.path is not None:
            store.write_json(self.path, [asdict(t) for t in self.items])

    def add(self, t: Task) -> bool:
        if len(self.items) >= config.TASK_MAX:
            return False
        t.set_at = self.clock()
        # the same trigger again replaces the old order ("every time you hear gg say ez" after "... say gg")
        self.items = [x for x in self.items if not (x.trigger == t.trigger and x.phrase == t.phrase
                                                    and x.person == t.person)] + [t]
        self._save()
        log.info("tasks: added %s", describe(t))
        return True

    def cancel(self, text: str) -> list[Task]:
        """ "stop the woof woof one" -> the order whose words were mentioned; else the last one set. "all" -> all."""
        if not self.items:
            return []
        t = _norm(_WAKE.sub("", text))
        if _ALL.search(t):
            gone = list(self.items)
        else:
            words = set(t.split()) - _STOP_WORDS
            scored = [(len(words & set(_norm(f"{x.phrase} {x.person} {x.say} {x.do}").split())), x.set_at, x)
                      for x in self.items]
            best = max(scored, key=lambda s: (s[0], s[1]))
            gone = [best[2]]
        self.items = [x for x in self.items if x not in gone]
        self._save()
        return gone

    def summary(self) -> str:
        if not self.items:
            return "No commands right now."
        parts = [describe(t) for t in self.items[:5]]
        head = "One command: " if len(self.items) == 1 else f"{len(self.items)} commands: "
        return head + "; ".join(parts) + "."

    def fired(self, t: Task):
        t.fired += 1
        t.last_fired = time.monotonic()
        if not t.repeat:
            self.items = [x for x in self.items if x is not t]
        self._save()

    def match(self, text: str, who_name: str = "", owner: bool = False) -> Optional[tuple[Task, str]]:
        """The order this phrase sets off, with why ("phrase" / "voice" / "back"), or None."""
        now = time.monotonic()
        for t in self.items:
            gap = config.TASK_PHRASE_COOLDOWN_S if t.trigger == "phrase" else config.TASK_PERSON_COOLDOWN_S
            if t.fired and now - t.last_fired < gap:
                continue
            if t.trigger == "phrase" and phrase_in(t.phrase, text):
                return t, "phrase"
            if t.trigger == "person":
                if who_name and name_matches(t.person, who_name):
                    return t, "voice"
                back = back_name(text) if owner else None
                if back and name_matches(t.person, back):
                    return t, "back"
        return None


_STOP_WORDS = {"stop", "cancel", "delete", "remove", "clear", "forget", "drop", "the", "that", "this", "one",
               "thing", "command", "commands", "task", "tasks", "rule", "rules", "trigger", "triggers", "your",
               "my", "a", "an", "about", "with", "order", "orders", "please", "doing", "saying", "no", "more"}


def parse_reply(content: str) -> Optional[dict]:
    """The brain's answer to config.TASK_PARSE_PROMPT: the first {...} in it, as JSON."""
    m = re.search(r"\{.*\}", content or "", re.S)
    if not m:
        return None
    try:
        return json.loads(m.group(0))
    except ValueError:
        return None
