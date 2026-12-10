"""
Permanent memory (2026-12-10, BIG_UPDATE_PLAN.md §5): short facts Garbis keeps for good, next to the short-term
conversation memory (memory.py, 10 exchanges).

    data/longterm.json: [{"id": "f3", "kind": "person", "text": "Christy is my friend; she plays support",
                          "added": "2026-12-10", "source": "me"}, ...]

All facts go in the system prompt (brain.py), so every reply knows them. They change rarely, so the prompt cache
stays warm: a change costs one re-prime, like a short-term memory eviction. Facts are written in my words ("I",
"my" = the owner), like the rest of the system prompt.

Removing is one fact (or a few that match) at a time: there's no way to wipe it all by voice.
"""
import datetime
import logging
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Optional

from . import config, store

log = logging.getLogger(__name__)

KINDS = ("person", "game", "preference", "note")


@dataclass
class Fact:
    id: str
    kind: str        # KINDS
    text: str
    added: str       # YYYY-MM-DD
    source: str      # "me" (I asked), "voice" (learned a voice), "twitch" (set the game)


class LongTerm:
    def __init__(self, path: Path, max_facts: int = config.LONGTERM_MAX_FACTS):
        self.path = Path(path)
        self.max_facts = max_facts
        self.facts: list[Fact] = []
        self._next = 1

    def load(self):
        raw = store.read_json(self.path, [])
        self.facts = []
        for item in raw if isinstance(raw, list) else []:
            try:
                fact = Fact(str(item["id"]), str(item.get("kind", "note")), str(item["text"]).strip(),
                            str(item.get("added", "")), str(item.get("source", "me")))
            except (KeyError, TypeError):
                continue
            if fact.text:
                self.facts.append(fact)
        self._next = 1 + max((int(f.id[1:]) for f in self.facts if f.id[1:].isdigit()), default=0)
        log.info("permanent memory: %d fact(s)", len(self.facts))

    def save(self):
        store.write_json(self.path, [asdict(f) for f in self.facts])

    @property
    def full(self) -> bool:
        return len(self.facts) >= self.max_facts

    def find_same(self, text: str) -> Optional[Fact]:
        key = _key(text)
        return next((f for f in self.facts if _key(f.text) == key), None)

    def add(self, kind: str, text: str, source: str = "me") -> Optional[Fact]:
        """The new fact, the same one if it's already there, or None (empty, or memory full)."""
        text = " ".join(text.split()).strip()
        if not text:
            return None
        same = self.find_same(text)
        if same:
            return same
        if self.full:
            return None
        fact = Fact(f"f{self._next}", kind if kind in KINDS else "note", text,
                    datetime.date.today().isoformat(), source)
        self._next += 1
        self.facts.append(fact)
        self.save()
        log.info("permanent memory: + %s (%s)", fact.text, fact.kind)
        return fact

    def get(self, ids: list[str]) -> list[Fact]:
        return [f for f in self.facts if f.id in ids]

    def remove(self, ids: list[str]) -> list[Fact]:
        gone = self.get(ids)
        if gone:
            self.facts = [f for f in self.facts if f.id not in ids]
            self.save()
            for f in gone:
                log.info("permanent memory: - %s", f.text)
        return gone

    def prompt_block(self) -> str:
        """The part of the system prompt with the facts ("" when there are none)."""
        if not self.facts:
            return ""
        lines = "\n".join(f"- {f.text}" for f in self.facts)
        return config.LONGTERM_PROMPT.replace("{facts}", lines)

    def numbered(self) -> str:
        """For the brain to pick from when I ask to forget something: "1. ...", one per line."""
        return "\n".join(f"{i}. {f.text}" for i, f in enumerate(self.facts, 1))

    def as_list(self) -> list[dict]:
        return [asdict(f) for f in self.facts]


def _key(text: str) -> str:
    return " ".join("".join(c for c in text.lower() if c.isalnum() or c.isspace()).split())


_SWAP = {"i": "you", "me": "you", "my": "your", "mine": "yours", "myself": "yourself", "i'm": "you're",
         "im": "you're", "i've": "you've", "i'll": "you'll", "i'd": "you'd", "am": "are", "was": "were"}


def spoken_fact(text: str) -> str:
    """ "My favorite game is Fortnite" said back by Garbis: "your favorite game is Fortnite". "am" / "was" only
    change right after "I" ("I am" -> "you are")."""
    words, out = text.split(), []
    for i, w in enumerate(words):
        core = w.rstrip(".,!?;:")
        low = core.lower().replace("’", "'")
        swap = _SWAP.get(low)
        if low in ("am", "was") and not (i and words[i - 1].lower() in ("i",)):
            swap = None
        if swap:
            if core[:1].isupper() and i == 0:
                swap = swap.capitalize()
            w = swap + w[len(core):]
        out.append(w)
    return " ".join(out)
