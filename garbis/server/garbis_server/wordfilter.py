"""
Word filter for anything from Twitch that Garbis might say out loud (v3): chat messages for the recap,
and viewer names in thank-yous.

Lists: garbis_server/blocked_words.txt (defaults) + data/blocked_words.txt (your own additions, optional).
Both are re-read when they change, so edits apply without a restart.

Matching ignores case, stretched letters ("stuuupid"), leetspeak ("1d10t") and punctuation inside a word
("s.t.u.p.i.d"). Entry forms:
    word        the whole word only
    word*       the word and anything starting with it ("retard*" also catches "retarded")
    *word*      anywhere, even inside other words and usernames (only for words that never appear
                inside normal words)
    two words   that phrase, word for word
"""
import re
import threading
from pathlib import Path

from . import config

DEFAULT_LIST = Path(__file__).with_name("blocked_words.txt")
_LEET = str.maketrans("013457@$!8", "oieastasib")
_NEVER = re.compile(r"(?!)")
_lock = threading.Lock()
_cache: dict = {"key": None, "word": _NEVER, "phrase": _NEVER}


def _norm_word(w: str) -> str:
    """Lowercase, leetspeak -> letters, letters only. Repeats are kept (the patterns allow them)."""
    return re.sub(r"[^a-z]", "", w.lower().translate(_LEET))


def _tokens(text: str) -> list[str]:
    return [t for t in (_norm_word(w) for w in text.split()) if t]


def _letters(w: str) -> str:
    # every letter may repeat: "stupid" also matches "stuuupid", but "nigg" never matches "night"
    return "".join(re.escape(c) + "+" for c in w)


def _files() -> list[Path]:
    return [DEFAULT_LIST, config.DATA_DIR / "blocked_words.txt"]


def _compile(entries: list[str]):
    word_parts, phrase_parts = [], []
    for entry in entries:
        if " " in entry:
            toks = _tokens(entry)
            if toks:
                phrase_parts.append(" ".join(_letters(t) for t in toks))
            continue
        anywhere = entry.startswith("*") and entry.endswith("*")
        prefix = entry.endswith("*") and not anywhere
        w = _norm_word(entry)
        if not w:
            continue
        if anywhere:
            word_parts.append(f"[a-z]*{_letters(w)}[a-z]*")
        elif prefix:
            word_parts.append(f"{_letters(w)}[a-z]*")
        else:
            word_parts.append(_letters(w))
    word = re.compile("(?:" + "|".join(word_parts) + ")") if word_parts else _NEVER
    phrase = re.compile(r"(?<![a-z])(?:" + "|".join(phrase_parts) + r")(?![a-z])") if phrase_parts else _NEVER
    return word, phrase


def _patterns():
    key = tuple((p, p.stat().st_mtime) if p.exists() else (p, None) for p in _files())
    with _lock:
        if key != _cache["key"]:
            entries = []
            for path, mtime in key:
                if mtime is not None:
                    entries += [e for e in (line.split("#", 1)[0].strip().lower()
                                            for line in path.read_text(encoding="utf-8").splitlines()) if e]
            _cache["word"], _cache["phrase"] = _compile(entries)
            _cache["key"] = key
        return _cache["word"], _cache["phrase"]


def is_clean(text: str) -> bool:
    word, phrase = _patterns()
    tokens = _tokens(text)
    if any(word.fullmatch(t) for t in tokens):
        return False
    return not phrase.search(" ".join(tokens))


def safe_name(name: str, fallback: str = "someone") -> str:
    """A viewer's name, ready to say out loud: `fallback` if it's offensive, underscores as spaces."""
    if not name or not is_clean(name) or not is_clean(name.replace("_", " ")):
        return fallback
    return name.replace("_", " ").strip() or fallback
