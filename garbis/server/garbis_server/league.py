"""
League of Legends: Wreck the Nexus on Roblox (2026-12-25), read for commentary (watch.py).

Asked to describe a fight, the vision model makes things up ("Yasuo vs. Onecchi, 2/3 damage"), but it copies the
game's own text right (9 of my screenshots, 1920 x 804). So Garbis only looks at the places where the game writes
what happened, and everything he says comes from there.
The score has its own fast way (SCORE_BOXES, score_call): called out about a second after a kill, even mid-sentence.

    left feed        "Turret destroyed", "Triple Kill"
    bottom middle    "Respawning in 2.5 seconds"
    results screen   "VICTORY / ARAM / 10:51"
    top middle       21 [08:20] 20 : kills, match clock, kills
    bottom right     GOLD 271
    player cards     my champion and place (K/D/A came out garbled: not used)
"""
import io
import re
from dataclasses import dataclass, field
from typing import Optional

_W, _H = 1920, 804
_TEXT = ((0, 240, 420, 400), (790, 745, 1130, 795), (800, 625, 1120, 672), (760, 20, 1160, 160))
_SCORE = ((880, 20, 920, 50), (945, 20, 995, 50), (1002, 20, 1040, 50))
_GOLD = (1805, 742, 1862, 785)
_CARDS = ((148, 495, 362, 655), (510, 495, 724, 655), (872, 495, 1130, 655), (1278, 495, 1492, 655),
          (1638, 495, 1852, 655))
_CHAT = (0, 58, 240, 132)

TEXT_PROMPT = ('Copy every line of text in this picture, top to bottom, separated by " / ". '
               "If there is no text, answer NONE.")
WHICH_PROMPT = ("Is this Fortnite, or League of Legends (Wreck the Nexus: big-headed cartoon champions, stone lane seen "
                "from above, champion / rune / score / mastery screens)? Answer FORTNITE, LEAGUE or NEITHER only.")

_EVENTS = (                                             # feed text -> what he's told
    # not who: the feed only shows a face, and "a triple kill" alone became "Iven got a triple kill!"
    (r"penta ?kill", "somebody in the match got a penta kill"),
    (r"quadra ?kill", "somebody in the match got a quadra kill"),
    (r"triple ?kill", "somebody in the match got a triple kill"),
    (r"double ?kill", "somebody in the match got a double kill"),
    (r"turret destroyed", "a turret just fell"),
)


def _crop(img, box):
    w, h = img.size
    return img.crop((round(box[0] * w / _W), round(box[1] * h / _H), round(box[2] * w / _W), round(box[3] * h / _H)))


def _open(jpeg: bytes):
    from PIL import Image
    img = Image.open(io.BytesIO(jpeg)).convert("RGB")
    return img


def _jpeg(img) -> bytes:
    out = io.BytesIO()
    img.save(out, "JPEG", quality=90)
    return out.getvalue()


def text_image(jpeg: bytes) -> bytes:
    """Every place with text on one small picture, so one quick look reads it all: the score (enlarged), my gold, then
    the kill feed, the respawn timer, the result and the title."""
    from PIL import Image
    img = _open(jpeg)
    tiles = [p.resize((p.width * 4, p.height * 4), Image.LANCZOS) for p in (_crop(img, b) for b in _SCORE)]
    top = Image.new("RGB", (sum(p.width + 40 for p in tiles), max(p.height for p in tiles)))
    x = 0
    for p in tiles:
        top.paste(p, (x, 0))
        x += p.width + 40
    gold = _crop(img, _GOLD)
    parts = [top, gold.resize((gold.width * 2, gold.height * 2))] + [_crop(img, b) for b in _TEXT]
    sheet = Image.new("RGB", (max(p.width for p in parts) + 20, sum(p.height + 10 for p in parts)))
    y = 0
    for p in parts:
        sheet.paste(p, (0, y))
        y += p.height + 10
    return _jpeg(sheet)


def blue_left(jpeg: bytes) -> bool:
    """Which colour the left number is (I've only seen red there, on the Red team)."""
    from PIL import ImageStat
    r, _, b = ImageStat.Stat(_crop(_open(jpeg), (880, 24, 920, 46))).median
    return b > r


def enemies_near(jpeg: bytes) -> int:
    """How many wide red health bars (champions; minions' are a third as wide) are on screen. Rough: 2+ = a fight."""
    img = _open(jpeg)
    if img.width != _W:
        img = img.resize((_W, round(img.height * _W / img.width)))
    px, found = img.load(), []
    for y in range(60, min(img.height, 700), 5):              # a bar is ~13 px high
        run = 0
        for x in range(0, img.width, 2):
            r, g, b = px[x, y]
            if r > 150 and g < 90 and b < 110:
                run += 2
                continue
            if 0 < run and x + 4 < img.width and px[x + 2, y][0] > 150 and px[x + 2, y][1] < 90:
                run += 2                                       # the thin line between two segments
                continue
            if 60 <= run <= 112 and not any(abs(x - fx) < 20 and abs(y - fy) < 20 for fx, fy in found):
                found.append((x, y))
            run = 0
    return len(found) if len(found) <= 5 else 0                # more than a team: a red explosion, not health bars


def card_images(jpeg: bytes) -> list[bytes]:
    img = _open(jpeg)
    return [_jpeg(_crop(img, b)) for b in _CARDS]


def chat_image(jpeg: bytes) -> bytes:
    """Three times bigger: at its own size "Red Team" was read as "Robot Team"."""
    from PIL import Image
    chat = _crop(_open(jpeg), _CHAT)
    return _jpeg(chat.resize((chat.width * 3, chat.height * 3), Image.LANCZOS))


@dataclass
class Read:
    state: str = ""                  # MENU, PLAYING, DEAD, WIN, LOSS, SCORES; "" = nothing of this game on screen
    red: Optional[int] = None        # kills
    blue: Optional[int] = None
    clock: Optional[int] = None      # seconds into the match
    gold: Optional[int] = None
    enemies: int = 0                 # enemy champions on screen (enemies_near)
    feed: list[str] = field(default_factory=list)


_SCORE_LINE = re.compile(r"^\W*(\d{1,3})\s*/\s*(\d{1,2}):(\d{2})\s*/\s*(\d{1,3})\s*/\s*gold\W*(\d{1,5})?")


def parse(text: str, swapped: bool = False) -> Read:
    """`swapped`: the left number is the blue team's (blue_left)."""
    low = " ".join(text.lower().split())
    r = Read()
    # number / clock / number / GOLD, right at the start: nothing else I've had on screen reads like that
    m = _SCORE_LINE.match(low)
    if m and int(m[3]) < 60:
        left, right = int(m[1]), int(m[4])
        r.red, r.blue = (right, left) if swapped else (left, right)
        r.clock, r.gold = int(m[2]) * 60 + int(m[3]), int(m[5]) if m[5] else None
        r.state = "PLAYING"
        r.feed = [say for pattern, say in _EVENTS if re.search(pattern, low)]
    if "respawning in" in low:
        r.state = "DEAD"
    elif re.search(r"\bvictory\b.*\baram\b", low):
        r.state = "WIN"
    elif re.search(r"\bdefeat\b.*\baram\b", low):
        r.state = "LOSS"
    elif "choose your champion" in low or "choose a rune" in low:
        r.state = "MENU"
    elif not m and re.search(r"\bmvp\b", low) and re.search(r"\d", low):
        r.state = "SCORES"
    return r


_WORDS = {w: str(n) for n, w in enumerate(
    "two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen twenty thirty".split(), 2)}
_WORDS.update(twenty="20", thirty="30")


def invents_number(line: str, known: str) -> bool:
    """A number he wasn't told ("Respawn in 10", with no timer read). "One" is just a word ("one more fight")."""
    def numbers(s: str) -> set:
        return {_WORDS.get(w, w) for w in re.findall(r"[a-z]+|\d+", s.lower()) if w.isdigit() or w in _WORDS}
    return bool(numbers(line) - numbers(known) - {"1"})


def parse_team(raw: str) -> str:
    """ "You are now on the 'Red Team' team." -> "red"."""
    m = re.search(r"now on the\W+(red|blue)\b", raw.lower())
    return m[1] if m else ""


def parse_card(raw: str, player: str) -> Optional[tuple[str, int]]:
    """ "Yasuo / puffyiven / 2ND / ..." -> ("Yasuo", 2) when it's my card."""
    at = raw.lower().find(player.lower()) if player else -1
    place = re.search(r"\b([1-5])\s*(?:st|nd|rd|th)\b", raw[at:], re.I) if at >= 0 else None
    champion = re.sub(r"[^A-Za-z' ]+", " ", raw[:at]).strip() if at >= 0 else ""
    return (champion, int(place[1])) if place and champion else None


def score_line(r: Read, team: str = "") -> str:
    """The match in words. "We" only when he knows my team (he read it in the chat): never a guess."""
    if r.red is None or r.blue is None or r.clock is None:
        return ""
    when = f"{r.clock // 60} minutes in" if r.clock >= 60 else "the match just started"
    if team:
        mine, theirs = (r.red, r.blue) if team == "red" else (r.blue, r.red)
        how = "tied" if mine == theirs else "my team is ahead" if mine > theirs else "my team is behind"
        return f"{how}, kills {mine} to {theirs}, {when}"
    how = ("tied" if r.red == r.blue else "a close game" if abs(r.red - r.blue) <= 3
           else f"the {'red' if r.red > r.blue else 'blue'} team is ahead")
    return f"{how}, red team {r.red} kills, blue team {r.blue} kills, {when}"


def standing(r: Read, team: str = "") -> str:
    """The match without the kill numbers, for his chatter: by the time he has said a number it can be old (the score
    has its own calls, score_call)."""
    if r.red is None or r.blue is None or r.clock is None:
        return ""
    when = f"{r.clock // 60} minutes in" if r.clock >= 60 else "the match just started"
    mine, theirs = (r.blue, r.red) if team == "blue" else (r.red, r.blue)
    if mine == theirs:
        return f"it's tied, {when}"
    much = {True: "far ", False: ""}[abs(mine - theirs) >= 8]
    who = "my team" if team else "the red team"
    return f"{who} is {much}{'ahead' if mine > theirs else 'behind'}, {when}"


# =========================================================
# The score, live (2026-12-28): the app sends just these three little boxes twice a second
# =========================================================
SCORE_BOXES = [{"id": i, "x": b[0] / _W, "y": b[1] / _H, "w": (b[2] - b[0]) / _W, "h": (b[3] - b[1]) / _H}
               for i, b in zip(("score_l", "score_clock", "score_r"), _SCORE)]
_KEY = (40, 30)


def score_key(crops: dict[str, bytes]) -> Optional[bytes]:
    """What the two numbers look like, to notice a change without any model. None: the score isn't on screen (its
    plate is dark with a few bright strokes; menus and the result screen aren't)."""
    from PIL import Image, ImageChops
    key = b""
    for box in ("score_l", "score_r"):
        if box not in crops:
            return None
        r, g, b = Image.open(io.BytesIO(crops[box])).convert("RGB").split()
        cells = ImageChops.lighter(ImageChops.lighter(r, g), b).resize(_KEY, Image.BOX).tobytes()
        bright = sum(c > 130 for c in cells) / len(cells)
        if sorted(cells)[len(cells) // 2] > 110 or not 0.008 < bright < 0.45:
            return None
        key += cells
    return key


def score_changed(a: Optional[bytes], b: bytes) -> bool:
    return a is None or sum(abs(x - y) > 60 for x, y in zip(a, b)) >= 6


def score_image(crops: dict[str, bytes]) -> bytes:
    """The three boxes side by side, the numbers as big as in text_image."""
    from PIL import Image
    tiles = [Image.open(io.BytesIO(crops[i])).convert("RGB") for i in ("score_l", "score_clock", "score_r")]
    tiles = [p.resize((round(p.width * 120 / p.height), 120), Image.LANCZOS) for p in tiles]
    row = Image.new("RGB", (sum(p.width + 40 for p in tiles), 120))
    x = 0
    for p in tiles:
        row.paste(p, (x, 0))
        x += p.width + 40
    return _jpeg(row)


def blue_crop(crop: bytes) -> bool:
    from PIL import ImageStat
    r, _, b = ImageStat.Stat(_open(crop)).median
    return b > r


def parse_score(text: str, swapped: bool = False) -> Optional[tuple[int, int, int]]:
    """ "21 / 08:20 / 20" -> (red, blue, clock seconds). None: anything else."""
    m = re.match(r"^\W*(\d{1,2})\s*/\s*(\d{1,2}):(\d{2})\s*/\s*(\d{1,2})\W*$", " ".join(text.split()))
    if not m or int(m[3]) > 59:
        return None
    left, right = int(m[1]), int(m[4])
    return (right, left, int(m[2]) * 60 + int(m[3])) if swapped else (left, right, int(m[2]) * 60 + int(m[3]))


_COUNT = {2: "Two", 3: "Three", 4: "Four", 5: "Five", 6: "Six"}


def score_words(mine: int, theirs: int) -> str:
    return f"It's {mine} to {theirs}."


def score_call(old: tuple[int, int], new: tuple[int, int], team: str = "") -> tuple[str, str]:
    """(which opener in config.LEAGUE_CALLS, "It's 26 to 16.") for (red, blue) then and now. My team's number comes
    first; red's when he doesn't know my team."""
    if team == "blue":
        old, new = old[::-1], new[::-1]
    mine, theirs = new[0] - old[0], new[1] - old[1]
    side = "" if team else "red_"
    lead, was = new[0] - new[1], old[0] - old[1]
    if not sum(old) and mine + theirs == 1:
        kind = "first_mine" if mine else "first_theirs"
    elif not lead:
        kind = "tied"
    elif lead * was <= 0 and sum(old):
        kind = "lead_mine" if lead > 0 else "lead_theirs"
    elif mine + theirs >= 4:
        return "fight", score_words(*new)
    elif mine and theirs:
        return "trade", score_words(*new)
    elif mine:
        kind = "mine" if mine == 1 else f"mine_{mine}"
    else:
        kind = "theirs" if theirs == 1 else f"theirs_{theirs}"
    return (kind if kind == "tied" else side + kind), score_words(*new)


# What he may only say when it's in what he was told: the small model kept repeating "Turret just fell." from its own
# earlier lines, 14 times in one match, and "We did it." a minute after the win (2026-12-28).
_CLAIMS = (
    (re.compile(r"\bturret\W?s?\b.{0,20}\b(?:fell|falls|down|destroyed|gone)\b|\b(?:took|take|taken|takes)\b.{0,12}\bturret\b.*\bdown\b|"
                r"\b(?:took|takes|destroyed) (?:down )?(?:a|the|another|their|our) turret\b", re.I), "turret just fell"),
    (re.compile(r"\b(?:we|they|team|i|you) (?:just )?(?:got|get|landed|picked up) (?:a|another|two|three|the) kills?\b|"
                r"\bfirst blood\b", re.I), "kill"),
    (re.compile(r"\bvictory\b|\bwe (?:did it|won)\b|\b(?:the|that) win\b", re.I), "VICTORY"),
)


def claims(line: str, known: str) -> bool:
    """Says something happened that he wasn't told."""
    return any(p.search(line) and fact not in known for p, fact in _CLAIMS)


def said_before(line: str, recent: list[str]) -> bool:
    """The very same words as in one of his last lines (too short for the "words in a row" check)."""
    def norm(s: str) -> str:
        return f" {' '.join(re.findall(r'[a-z0-9]+', s.lower().replace(chr(8217), '').replace(chr(39), '')))} "
    return len(norm(line).split()) > 1 and any(norm(line) in norm(r) for r in recent)
