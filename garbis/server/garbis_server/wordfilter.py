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

Sections: a "# ---- name ----" line starts a section. Entries under the sections in config.MOD_SEVERE_SECTIONS
(slurs, hate, threats) are "severe": in auto-ban mode those get banned without asking (moderation.py).
Everything else (and anything in your own file before a section line) is "mild".
"""
import re
import threading
from pathlib import Path

from . import config

DEFAULT_LIST = Path(__file__).with_name("blocked_words.txt")
_LEET = str.maketrans("013457@$!8", "oieastasib")
_NEVER = re.compile(r"(?!)")
_lock = threading.Lock()
_cache: dict = {"key": None, "all": (_NEVER, _NEVER), "severe": (_NEVER, _NEVER)}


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


_SECTION = re.compile(r"^#\s*-{2,}\s*(.+?)\s*-{2,}\s*$")


def _entries(text: str) -> list[tuple[str, bool]]:
    """(entry, severe) for each line of a list file."""
    out, section = [], ""
    for line in text.splitlines():
        m = _SECTION.match(line.strip())
        if m:
            section = m.group(1).lower()
            continue
        entry = line.split("#", 1)[0].strip().lower()
        if entry:
            out.append((entry, section in config.MOD_SEVERE_SECTIONS))
    return out


def _patterns(which: str = "all"):
    key = tuple((p, p.stat().st_mtime) if p.exists() else (p, None) for p in _files())
    with _lock:
        if key != _cache["key"]:
            entries = []
            for path, mtime in key:
                if mtime is not None:
                    entries += _entries(path.read_text(encoding="utf-8"))
            _cache["all"] = _compile([e for e, _ in entries])
            _cache["severe"] = _compile([e for e, severe in entries if severe])
            _cache["key"] = key
        return _cache[which]


def _hit(text: str, which: str) -> bool:
    word, phrase = _patterns(which)
    tokens = _tokens(text)
    if any(word.fullmatch(t) for t in tokens):
        return True
    return bool(phrase.search(" ".join(tokens)))


def is_clean(text: str) -> bool:
    return not _hit(text, "all")


def is_severe(text: str) -> bool:
    """Slurs, hate or threats (the severe sections): bannable without asking in auto-ban mode."""
    return _hit(text, "severe")


def safe_name(name: str, fallback: str = "someone") -> str:
    """A viewer's name, ready to say out loud: `fallback` if it's offensive, underscores as spaces."""
    if not name or not is_clean(name) or not is_clean(name.replace("_", " ")):
        return fallback
    return name.replace("_", " ").strip() or fallback
