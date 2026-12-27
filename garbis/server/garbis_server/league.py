"""
League of Legends: Wreck the Nexus on Roblox (2026-12-25), read for commentary (watch.py).

Asked to describe a fight, the vision model makes things up ("Yasuo vs. Onecchi, 2/3 damage"), but it copies the
game's own text right (9 of my screenshots, 1920 x 804). So Garbis only looks at the places where the game writes
what happened, and everything he says comes from there:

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


def _side(colour: str, team: str) -> str:
    return f"the {colour} team" if not team else "my team" if colour == team else "the enemy team"


def news(last: Read, r: Read, team: str = "") -> list[str]:
    """What changed since the last read with a score, biggest first."""
    if None in (last.red, last.blue, r.red, r.blue):
        return []
    out = []
    red, blue = r.red - last.red, r.blue - last.blue
    if red < 0 or blue < 0 or red + blue > 15:                  # a misread number
        return []
    if red + blue >= 4:
        out.append(f"a huge team fight just happened, {red + blue} kills at once")
    if last.red + last.blue == 0 and red + blue:
        out.append("first blood")
    for colour, n in (("red", red), ("blue", blue)):
        if n:
            out.append(f"{_side(colour, team)} just got {'a kill' if n == 1 else f'{n} kills'}")
    before, after = last.red - last.blue, r.red - r.blue
    if after and before * after <= 0 and last.red + last.blue:
        out.append(f"{_side('red' if after > 0 else 'blue', team)} just took the lead")
    elif before and not after:
        out.append("it's all tied up now")
    return out
