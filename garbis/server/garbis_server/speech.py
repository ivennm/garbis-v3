"""
Text for speech (ARCHITECTURE.md §9).

SentenceSplitter: v2's streaming splitter (garbis-v2/brain.py). The first chunk may be cut
at a comma so the first audio starts sooner.

speakable(): v2's emoji/markdown strip plus v3's spoken symbols, because models still write
"(3 + 12) / 7 ≈ 2.14" and emojis even when told not to (PLAN.md §7).
"""
import re

from . import config

_SENTENCE_END = re.compile(r"[.!?…]+[\"')\]]*\s+")
_CLAUSE_END = re.compile(r"[,;:—–]\s+")
_EMOJI = re.compile("[\U0001F000-\U0001FAFF☀-➿️‍]+")

_LIST_MARKER = re.compile(r"(?m)^\s*(?:\d+[.)]|[-*•])\s+")
_ACTION = re.compile(r"\*+([^*\d]*\s[^*\d]*)\*+")
_MONEY = re.compile(r"\$(\d{1,3}(?:,\d{3})+|\d+)(?:\.(\d{1,2}))?\b")   # $5, $4.99, $60,624.91
_MONEY_BIG = re.compile(r"(?i)\$(\d+(?:\.\d+)?)\s*(thousand|million|billion|trillion)\b")   # $1.22 trillion
_NUM_L = r"(?<=[\d)])"            # a number or closing bracket on the left
_NUM_R = r"(?=\s*[\d(])"          # a number or opening bracket on the right


def _money(m: re.Match) -> str:
    dollars = int(m.group(1).replace(",", ""))
    cents = int((m.group(2) or "0").ljust(2, "0"))
    if dollars == 0 and cents:
        return f"{cents} cent" + ("s" if cents != 1 else "")
    word = "dollar" if dollars == 1 else "dollars"
    amount = f"{dollars:,}"                       # edge-tts reads "60,624" as sixty thousand ...
    return f"{amount} {word} {cents}" if cents else f"{amount} {word}"


def speakable(text: str) -> str:
    text = _EMOJI.sub("", text)
    text = _LIST_MARKER.sub("", text)
    text = _MONEY_BIG.sub(r"\1 \2 dollars", text)     # before _MONEY: not "1 dollar 22 trillion"
    text = _MONEY.sub(_money, text)
    # math, before markdown stripping eats the '*'
    text = re.sub(r"\s*≈\s*", " is about ", text)
    text = re.sub(r"(?<=\d)\s*%", " percent", text)
    for symbol, word in ((r"[×*]", " times "), (r"/", " divided by "), (r"\+", " plus ")):
        text = re.sub(_NUM_L + r"\s*" + symbol + _NUM_R, word, text)                 # 15/7, (3 + 12)
        text = re.sub(r"(?<=[\w)])\s+" + symbol + r"\s+(?=[\w(])", word, text)      # kills + assists (spaced only, so and/or stays)
    text = re.sub(_NUM_L + r"\s+-\s+" + r"(?=[\d(])", " minus ", text)     # only spaced, so 2-3 stays a range
    text = re.sub(r"(?<=[\w)])\s*=\s*(?=[\w($-])", " equals ", text)
    # roleplay actions like *whirs and beeps*: drop them instead of reading them out
    # (several words, no digits; single-word emphasis like *x* and numbers like **2.14** stay)
    text = _ACTION.sub(" ", text)
    # markdown and brackets
    text = re.sub(r"[*_`#~]", "", text)
    text = text.replace("(", "").replace(")", "")
    # whitespace and punctuation spacing
    text = re.sub(r"\s+", " ", text)
    return re.sub(r"\s+([.,!?])", r"\1", text).strip()


class BracketDropper:
    """Drops [square bracket] notes from a streamed reply, even when they span chunks. The models copy memory's
    "[posted in chat]" and make up "[chat update: ...]" lines (llama3.2, 2026-11-27); neither should be spoken."""

    def __init__(self):
        self.depth = 0

    def push(self, text: str) -> str:
        out = []
        for ch in text:
            if ch == "\n":
                self.depth = 0           # an unclosed "[" never eats more than its own line
            if ch == "[":
                self.depth += 1
            elif ch == "]" and self.depth:
                self.depth -= 1
            elif not self.depth:
                out.append(ch)
        return "".join(out)


def has_words(text: str) -> bool:
    return any(ch.isalnum() for ch in text)


class SentenceSplitter:
    """Cuts streamed tokens into speakable chunks (same idea as LocalAIVtuber2's cut5)."""

    # 2026-12-08: first piece cut sooner (was 30 / 15 chars). edge-tts sends nothing until the whole clip is made,
    # so a long first sentence was up to 2.2 s of silence in the [timing] logs.
    def __init__(self, first_clause_min: int = 20, max_len: int = 220, first_clause_end: int = 12):
        self.buf = ""
        self.first = True
        self.first_clause_min = first_clause_min
        self.max_len = max_len
        self.first_clause_end = first_clause_end

    def push(self, text: str) -> list[str]:
        self.buf += text
        out = []
        while True:
            cut = None
            m = _SENTENCE_END.search(self.buf)
            if m:
                cut = m.end()
            elif "\n" in self.buf:
                cut = self.buf.index("\n") + 1
            elif self.first and len(self.buf) >= self.first_clause_min:
                c = None
                for c in _CLAUSE_END.finditer(self.buf):
                    pass
                if c and c.end() >= self.first_clause_end:
                    cut = c.end()
            if cut is None and len(self.buf) > self.max_len:
                space = self.buf.rfind(" ", 0, self.max_len)
                cut = space + 1 if space > 0 else self.max_len
            if cut is None:
                break
            piece, self.buf = self.buf[:cut], self.buf[cut:]
            piece = speakable(piece)
            if has_words(piece):
                out.append(piece)
                self.first = False
        return out

    def flush(self) -> list[str]:
        piece = speakable(self.buf)
        self.buf = ""
        return [piece] if has_words(piece) else []


_BEEPS = re.compile(r"(?i)[\s,]*\b(?:beep|boop|bleep|bloop)(?:[\s,-]+(?:beep|boop|bleep|bloop))*s?\b[\s,]*")
_OWNER = None


def in_character(text: str, mode: str, chat: bool = False) -> str:
    """Locked in mode: no "beep boop" and "sir" instead of the long title, whatever the model or a fixed
    line said (v3, 2026-11-22). Regular mode is unchanged. Can return "" (the sentence was only beeps).
    `chat`: a chat post -- beeps go, but names stay ("sir" means nothing to viewers) and so does lowercase."""
    if mode != "high":
        return text
    global _OWNER
    if _OWNER is None:
        _OWNER = re.compile(r"(?i)\b" + r"\s+".join(map(re.escape, config.OWNER_NAME.split())) + r"\b")
    # a piece cut at a comma ("short, sweet, and ...") goes on lowercase; only a sentence start gets a capital
    continues = text[:1].islower() and not _BEEPS.match(text)
    if not chat:
        text = _OWNER.sub("sir", text)

    def cut(m: re.Match) -> str:
        before, after = m.string[:m.start()], m.string[m.end():]
        if not before.strip() or not after.strip() or after.lstrip()[:1] in ".!?…":
            return ""                    # start/end of the sentence, or right before its punctuation
        return ", " if "," in m.group(0) else " "

    text = _BEEPS.sub(cut, text).strip()
    text = re.sub(r"\s+([,.!?…])", r"\1", text)
    text = re.sub(r"^[,.!?…\s]+", "", text)
    text = re.sub(r",\s*([.!?…])", r"\1", text)
    text = re.sub(r"(?<![.])([.!?])\.(?![.])", r"\1", text)    # "minutes. Beep." -> "minutes." (keeps "...")
    if text and text[0].islower() and not chat and not continues:
        text = text[0].upper() + text[1:]
    return "" if not re.search(r"\w", text) else text


_SIR_ALONE = re.compile(r"(?i)^\W*sir\W*$")
_SIR_LEAD = re.compile(r"(?i)^(\W*)sir\s*[,.!]\s*")
_SIR_TAIL = re.compile(r"(?i)[,.]?\s+sir(?=\s*[.!?…]|\s*$)")


_FILLER_QUESTION = re.compile(
    r"(?i)^(?:so,?\s+|okay,?\s+|now,?\s+)?(?:what(?:'s|’s| is)?\s+(?:next|now|new|up|the next (?:move|play|step)|"
    r"the move|on your mind)|what next|anything else|what else)(?:,?\s+sir)?\s*\?$")


def is_filler_question(text: str) -> bool:
    """ "What's next?" / "What now?" / "What's on your mind?" tacked onto a reply (locked in mode did it on most
    replies, 2026-12-09). Asks nothing real, and a reply ending in "?" keeps the conversation open longer."""
    return bool(_FILLER_QUESTION.match(text.strip()))


def overlaps(text: str, said: list[str], n: int = 3) -> bool:
    """Shares a run of n words with something already said: constant watch's "You're looting like a pro—..." came
    back 8 times in one evening (2026-12-10) although its prompt listed the last five comments."""
    def grams(s: str) -> set:
        w = [x.replace("’", "'") for x in _WORD.findall(s.lower())]
        return {tuple(w[i:i + n]) for i in range(len(w) - n + 1)}
    mine = grams(text)
    return any(mine & grams(s) for s in said)


def has_sir(text: str) -> bool:
    return re.search(r"(?i)\bsir\b", text) is not None


def drop_sir(text: str) -> str:
    """ "Got it, sir." -> "Got it." / "Sir, she's mad." -> "She's mad." / "Sir." -> "" (locked in mode said "sir" in
    nearly every reply even when told not to; conversation.py keeps it in only now and then).
    "You're sir." stays: there "sir" is the answer, and dropping it said "Correct. You're." (2026-12-10)."""
    if _SIR_ALONE.match(text):
        return ""
    lead = _SIR_LEAD.match(text)
    if lead:
        rest = text[lead.end():]
        text = lead.group(1) + rest[:1].upper() + rest[1:]
    return _SIR_TAIL.sub(lambda m: m.group(0) if _SIR_NAMED.search(m.string[:m.start()]) else "", text).strip()


_SIR_NAMED = re.compile(r"(?i)\b(?:you're|you’re|you are|i'm|i’m|i am|are|am|is|call you|called|named)\s*$")


# Tacked onto a reply that's already said its piece (2026-12-10: "I don't track screenshots. Ask again when you're
# ready."): the Twitch rule's "ask again" leaked into everything. Dropped like is_filler_question.
_FILLER_CLOSER = re.compile(
    r"(?i)^(?:ask (?:me )?again (?:when|once|if) you(?:'re|’re| are) ready|ready when you are|"
    r"(?:just )?let me know(?: if you need anything)?|i'?m here(?: if you need me)?)(?:,?\s+sir)?\s*[.!]?$")


def is_filler_closer(text: str) -> bool:
    return bool(_FILLER_CLOSER.match(text.strip()))


_WORD = re.compile(r"[a-z0-9]+(?:['’][a-z]+)?")
_ECHO_SKIP = {"sir", "oh", "ah", "yeah", "yes", "well", "so", "okay", "ok", "right", "the", "a", "an", "again"}
_GREETING = re.compile(r"(?i)^\W*(?:hey|hi|hello|yo|sup|morning|bye|goodbye|goodnight|night|see you|later|"
                       r"good (?:morning|night|evening))\b")
_ASKS_TO_SAY = re.compile(r"(?i)\b(?:say|repeat|tell|spell|read)\b")


def is_echo(reply: str, heard: str) -> bool:
    """The reply's first sentence only parrots what I just said (locked in, 2026-12-10 logs): "fine." -> "Fine.",
    "bro said no." -> "Bro said no.", "oh you brought." -> "Oh, you brought.", "this is the rando" -> "Rando?".
    Not for a question (its answer can reuse my words: "red or blue?" -> "Blue."), a greeting, or "say X"."""
    if "?" in heard or re.search(r"(?i)\bor\b", heard) or _GREETING.match(heard) or _ASKS_TO_SAY.search(heard):
        return False
    words = [w.replace("’", "'") for w in _WORD.findall(reply.lower())]
    mine = {w.replace("’", "'") for w in _WORD.findall(heard.lower())}
    content = [w for w in words if w not in _ECHO_SKIP]
    return bool(content) and len(words) <= 5 and all(w in mine for w in content)


# 2026-12-22: constant watch said nothing but "You're not just playing—you're carving a legacy in the snow." (the
# system prompt's "no metaphors" didn't hold, and his last lines, fed back as "you already said", taught the shape).
# The splitter can cut it in two: "You're not looting—" + "you're claiming pieces of the game like heirlooms."
_SUBJ = r"(?:you|it|this|that|they|we)(?:['’]re|['’]s| are| is)\b"
_NOT_X_BUT_Y = re.compile(r"(?i)\b" + _SUBJ + r" not (?:just |only |simply )?[^—–;:.!?,]{1,40}?\s*(?:—|–|--)\s*"
                          + _SUBJ + r"|\bnot (?:just|only|simply) [^—–;:.!?,]{1,40}?\s*[,;]\s*" + _SUBJ)
_NOT_X_DASH = re.compile(r"(?i)^\W*(?:you|it|this|that|they|we)(?:['’]re|['’]s| are| is) not (?:just |only )?"
                         r"[^—–;:.!?]{1,40}?\s*(?:—|–|--)\s*$")


def is_figurative(text: str) -> bool:
    """ "You're not just playing—you're building a legacy." (or its first half, cut off at the dash)."""
    return bool(_NOT_X_BUT_Y.search(text) or _NOT_X_DASH.match(text))


def leans_on_previous(text: str) -> bool:
    """ "And you're already on it.": makes no sense when the sentence before it was dropped."""
    return continues_dropped(text) or bool(re.match(r"(?i)\W*(?:and|but|so|because|or|like)\b", text))


def continues_dropped(text: str) -> bool:
    """The second half of a sentence the splitter cut, after the first half was dropped: starts in lowercase."""
    s = text.lstrip(" \"'“‘—–-")
    return bool(s) and s[0].islower()


# 2026-12-29: "You're looting like you know where the drops are.", "...like it's your second skin", "smooth as glass":
# nearly every Fortnite comment was a simile. Not "looks like a chest", "I'd like a turn", "do it like that".
_SIMILE = re.compile(
    r"(?i)(?<!look )(?<!looks )(?<!looked )(?<!looking )(?<!sound )(?<!sounds )(?<!seem )(?<!seems )(?<!would )(?<!'d )"
    r"(?<!’d )(?<!don't )(?<!don’t )(?<!\byou )(?<!\bi )"
    r"\blike (?:you|it|he|she|they|we|i|there|a|an|the|some|someone|nobody|my|your|his|her|their)(?:['’]\w+)?\b(?!\s*[.!?…]*$)"
    r"|\bas (?:if|though)\b|\blike (?:glass|butter|crazy|magic|lightning|clockwork)\b"
    r"|\bas (?!soon|long|far|well|much|many)\w+ as (?:a|an|the)\b"
    r"|\b(?:smooth|cold|cool|calm|quick|fast|sharp|clean|clear|quiet|silent|steady|solid|light|easy|slow|hard|tough|slick)"
    r" as (?!ever\b|usual\b|always\b|before\b|possible\b|you\b|i\b|we\b|they\b|it\b|that\b|last\b)\w+")


def is_simile(text: str) -> bool:
    """Compares with "like ..." / "as ... as a ..." (config.SIMILE_EVERY: comments hardly ever may)."""
    return bool(_SIMILE.search(text))


_READ_OUT_SKIP = {"i'm", "you're", "i", "you", "am", "are", "is", "the", "a", "an", "in", "on", "at", "of", "over", "near",
                  "with", "by", "and", "to", "while", "being", "right", "now", "still", "just"}


def reads_out(text: str, scene: str) -> bool:
    """Only reads the scene back ("I'm being shot at by an enemy near the farm."): nothing of his own in it. A question
    isn't. One word in common ("Healing.") isn't enough to tell."""
    if "?" in text:
        return False
    words = [w for x in _WORD.findall(text.lower()) if (w := x.replace("’", "'")) not in _READ_OUT_SKIP]
    seen = {x.replace("’", "'") for x in _WORD.findall(scene.lower())}
    return len(words) >= 2 and all(w in seen for w in words)
