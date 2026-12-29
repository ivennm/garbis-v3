"""2026-12-25: commentary on League of Legends: Wreck the Nexus (league.py, watch.py). The strings are what
qwen3.5:2b answered for my real screenshots."""
import asyncio
import io
import time

import pytest
from PIL import Image

from garbis_server import commands, config, league
from garbis_server.watch import Watcher

from fakes import FakeBrain, make_garbis

FIGHT = "0 / 00:25/ 0 / GOLD60 / T I R F O E Z"
DEAD = "21 / 08:20 / 20 / GOLD / 271 / Turret destroyed / Triple Kill / Turret under attack / Respawning in 2.5 seconds / 21 / 08:20 / 20"
WIN = "You have 2 rewards waiting for you / VICTORY ARAM 10:51"


def shot() -> bytes:
    out = io.BytesIO()
    img = Image.new("RGB", (1920, 804), (120, 90, 80))       # the left score number: reddish, as on my screenshots
    img.save(out, "JPEG")
    return out.getvalue()


def watching(**kw):
    brain = FakeBrain(replies=["What a play."] * 9)
    brain.mode = "high"
    g, app, _, voice = make_garbis(brain, switches={"constant_watch": True, "chatty": False}, **kw)
    g.screenshot, g.screenshot_at = shot(), time.monotonic()
    w = Watcher(g, has_app=lambda: True)
    w.next_filler_at = time.monotonic() + 500
    brain.in_fortnite = "NO"
    said = []

    async def comment(prompt, scene="", repeat=3):
        said.append(scene)
    g.watch_comment = comment
    calls = g.calls = []

    async def callout(*lines):
        calls.append(lines[-1])
    g.callout = callout
    return g, brain, w, said


def play(red, blue, clock, gold=100, extra=""):
    return f"{red} / {clock} / {blue} / GOLD {gold} / {extra}"


@pytest.mark.parametrize("text, state", [
    (FIGHT, "PLAYING"), (DEAD, "DEAD"), (WIN, "WIN"), ("DEFEAT / ARAM / 09:12", "LOSS"), ("CHOOSE A RUNE! /", "MENU"),
    ("1 TRIPLE KILL  Ride or Die   17 ASSISTS    MVP      Lone Wanderer", "SCORES"), ("NONE", ""),
    ("AIM / USE / NW 30 NE 60 75/214m", ""), ("BATTLE / COMPETE CAREER", ""), ("120/ 156937:18S E S 105 120", ""),
    ("y Terminal I / oe - 10:51 - Subscriptions / Edit View", ""), ("1 / 08:75 / 2 / GOLD 5", ""),
])
def test_states(text, state):
    assert league.parse(text).state == state


def test_score_and_gold():
    r = league.parse(DEAD)
    assert (r.red, r.clock, r.blue, r.gold) == (21, 500, 20, 271)
    r = league.parse(DEAD, swapped=True)                          # blue on the left
    assert (r.red, r.blue) == (20, 21)


def test_my_card_only():
    assert league.parse_card("Yasuo puffyiven 1ST D/A/7/14 DAMAGE 18.K", "puffyiven") == ("Yasuo", 1)
    assert league.parse_card("Yasuo puffyiven 2ND DAMAGE 18.4K / / A / 5 / 17", "puffyiven") == ("Yasuo", 2)
    assert league.parse_card("Sona / ChinchaChristy / 2ND / D A 1/27", "puffyiven") is None


def test_my_team_is_only_named_when_he_read_it():
    r = league.parse(DEAD.replace("20 / GOLD", "14 / GOLD"))
    assert league.score_line(r) == "the red team is ahead, red team 21 kills, blue team 14 kills, 8 minutes in"
    assert league.score_line(r, "blue") == "my team is behind, kills 14 to 21, 8 minutes in"
    assert league.parse_team("Say hi! / You are now on the 'Red Team' team.") == "red"


async def look(g, brain, w, text):
    brain.league_reads = [text]
    w.last_look, g.screenshot_at = -1e9, time.monotonic()
    await w.tick()


@pytest.mark.parametrize("old, new, team, kind, words", [
    ((25, 16), (26, 16), "red", "mine", "It's 26 to 16."), ((16, 25), (16, 26), "blue", "mine", "It's 26 to 16."),
    ((25, 16), (25, 17), "red", "theirs", "It's 25 to 17."), ((22, 16), (25, 16), "red", "mine_3", "It's 25 to 16."),
    ((9, 5), (10, 6), "red", "trade", "It's 10 to 6."), ((9, 5), (12, 7), "red", "fight", "It's 12 to 7."),
    ((0, 0), (1, 0), "red", "first_mine", "It's 1 to 0."), ((0, 0), (0, 1), "red", "first_theirs", "It's 0 to 1."),
    ((4, 5), (5, 5), "red", "tied", "It's 5 to 5."), ((5, 5), (6, 5), "red", "lead_mine", "It's 6 to 5."),
    ((5, 5), (6, 5), "blue", "lead_theirs", "It's 5 to 6."), ((3, 1), (4, 1), "", "red_mine", "It's 4 to 1."),
])
def test_score_calls(old, new, team, kind, words):
    assert league.score_call(old, new, team) == (kind, words)


def test_every_call_has_a_line():
    for team in ("red", "blue", ""):
        for a in range(4):
            for b in range(4):
                for old in ((0, 0), (5, 2), (2, 5), (4, 4)):
                    if a + b:
                        kind, _ = league.score_call(old, (old[0] + a, old[1] + b), team)
                        assert config.LEAGUE_CALLS[kind]["high"]


def test_his_chatter_has_no_kill_numbers():
    r = league.parse(DEAD.replace("20 / GOLD", "9 / GOLD"))
    assert league.standing(r, "red") == "my team is far ahead, 8 minutes in"
    assert league.standing(r, "blue") == "my team is far behind, 8 minutes in"
    assert league.standing(league.parse(DEAD)) == "the red team is ahead, 8 minutes in"


def test_old_news_is_dropped():
    """The match of 2026-12-28 20:13: "Turret just fell." 14 times, copied from his own last lines."""
    known = "my team is ahead, 7 minutes in"
    for line in ("Turret just fell.", "Turret down.", "Turret\u2019s down!", "Enemy team just took down a turret.",
                 "We just got a kill.", "We did it.", "Team just pulled off the win."):
        assert league.claims(line, known), line
    for line in ("Push for the turret now!", "Stay together, the next fight decides it.", "Who's winning this one?"):
        assert not league.claims(line, known), line
    assert not league.claims("Turret just fell!", "a turret just fell; " + known)
    assert not league.claims("We did it!", "VICTORY, my team just won the match")
    assert league.said_before("We\u2019re ahead.", ["Nice. We're ahead."]) and not league.said_before("Go!", ["Go!"])


def test_no_made_up_numbers():
    known = "my team is ahead, kills 5 to 4, 3 minutes in"
    assert not league.invents_number("Five to four, three minutes in. One more fight!", known)
    assert league.invents_number("Respawn in 10, here we go.", known)
    assert league.invents_number("Nine kills already!", known)


async def test_a_made_up_number_is_never_spoken():
    brain = FakeBrain(replies=["Respawn in 10.", "Hold the line!"])
    brain.mode = "high"
    g, app, _, voice = make_garbis(brain)
    await g.watch_comment("[x]", "I'm dead, waiting to respawn", config.LEAGUE_REPEAT_WORDS)
    assert voice.spoken == ["Hold the line!"]


async def test_a_match_call_by_call():
    g, brain, w, said = watching()
    await look(g, brain, w, FIGHT)
    assert w.in_league() and said == [] and brain.game_checks == [] and w.game_notes()
    await look(g, brain, w, play(2, 0, "00:50"))                  # kills have their own calls, not the model
    assert said == []
    await look(g, brain, w, play(2, 1, "00:58", 510))
    assert "510 gold" in said[-1] and "kill" not in said[-1]
    await look(g, brain, w, play(2, 1, "01:04", 520))             # nothing new, too soon to chat
    assert len(said) == 1
    w.next_filler_at = -1e9
    await look(g, brain, w, play(2, 1, "01:10", 520))
    assert len(said) == 2 and w.next_filler_at < time.monotonic() + 10       # and again in a few seconds
    await look(g, brain, w, DEAD)
    await look(g, brain, w, DEAD.replace("08:20", "08:25"))       # the same death and feed: once
    assert len(said) == 3 and "I just died" in said[-1] and "triple kill" in said[-1]
    await look(g, brain, w, play(21, 20, "08:31"))
    assert "respawned" in said[-1]
    await look(g, brain, w, WIN)
    await look(g, brain, w, WIN)
    assert said[4:] == ["VICTORY, my team just won the match"]
    assert brain.scene_images == []                               # no made-up scene descriptions


async def test_each_screenshot_is_read_once():
    g, brain, w, said = watching()
    await look(g, brain, w, FIGHT)
    brain.league_reads, w.last_look = [play(5, 0, "01:00")], -1e9
    await w.tick()
    assert brain.league_reads and said == []


async def test_unreadable_text_mid_match_doesnt_silence_him():
    """The match of 23:20: no score read, so no commentary at all."""
    g, brain, w, said = watching()
    await look(g, brain, w, "CHOOSE A RUNE! /")
    brain.which_game, w.next_filler_at = "LEAGUE", -1e9
    await look(g, brain, w, "NONE")
    assert said == []                                             # still loading: "We did it." again (2026-12-28)
    w.league_menu_at -= config.LEAGUE_NO_SCORE_S
    await look(g, brain, w, "NONE")
    assert said == ["the match is going on"]
    brain.which_game, w.next_filler_at = "NEITHER", -1e9          # tabbed out
    await look(g, brain, w, "NONE")
    assert len(said) == 1


async def test_every_filler_line_has_another_angle():
    g, brain, w, said = watching()
    prompts = []

    async def comment(prompt, scene="", repeat=3):
        prompts.append(prompt)
    g.watch_comment = comment
    await look(g, brain, w, FIGHT)
    for s in range(3):
        w.next_filler_at = -1e9
        await look(g, brain, w, play(0, 0, f"00:3{s}"))
    assert [a in p for a, p in zip(config.LEAGUE_ANGLES, prompts)] == [True] * 3


def test_enemy_bars():
    img = Image.new("RGB", (1920, 804), (120, 110, 100))
    for x, y in ((500, 200), (900, 300)):
        for k in range(8):
            img.paste((190, 40, 60), (x + k * 12, y, x + k * 12 + 11, y + 13))
    img.paste((190, 40, 60), (300, 400, 330, 405))                # a minion
    out = io.BytesIO()
    img.save(out, "PNG")
    assert league.enemies_near(out.getvalue()) == 2


async def test_other_screens_are_not_league():
    g, brain, w, said = watching()
    await look(g, brain, w, "Match stats / MVP 12")               # a website: no match before it
    assert not w.in_league() and w.game_notes() == "" and len(brain.game_checks) == 1


async def test_asking_for_commentary_starts_right_away():
    g, brain, w, said = watching()
    g.comment_now = True
    await look(g, brain, w, FIGHT)
    assert len(said) == 1 and not g.comment_now


@pytest.mark.parametrize("text, want", [
    ("hey garbis do commentary on my gameplay.", "commentary_on"), ("garbis, commentate my game", "commentary_on"),
    ("garbis why don't you commentate this", "commentary_on"), ("garbis be my commentator", "commentary_on"),
    ("garbis, stop commentating", "commentary_off"), ("garbis no more commentary", "commentary_off"),
    ("garbis was that commentary any good?", None),
])
def test_commentary_command(text, want):
    assert commands.match(text) == want


async def test_commentary_command_turns_the_watch_on():
    brain = FakeBrain()
    brain.mode = "high"
    g, app, _, voice = make_garbis(brain)
    g.watch_quiet_until = time.monotonic() + 100
    await g._run_command("commentary_on", "garbis do commentary")
    assert g.switches["constant_watch"] and g.comment_now and g.watch_quiet_until == 0
    assert voice.spoken == [config.COMMENTARY_LINES[True]["high"]]
    await g._run_command("commentary_off", "garbis stop commentating")
    assert not g.switches["constant_watch"]


async def test_he_knows_the_game_when_i_ask():
    g, brain, w, said = watching()

    class T:
        event, text = False, "how do i get better at yasuo"
    assert "Last Breath" in g._aside(T)
    T.text = "what's the weather"
    assert g._aside(T) == ""


# ---- the score, live ----
def number(n, colour, plate) -> bytes:
    from PIL import ImageDraw, ImageFont
    img = Image.new("RGB", (72, 54), plate)
    ImageDraw.Draw(img).text((12, 4), str(n), colour, ImageFont.load_default(38))
    out = io.BytesIO()
    img.save(out, "PNG")
    return out.getvalue()


def boxes(left, right) -> dict:
    return {"score_l": number(left, (200, 85, 95), (40, 10, 20)), "score_clock": number(8, "white", (60, 50, 20)),
            "score_r": number(right, (95, 165, 220), (10, 25, 45))}


def test_a_changed_number_is_noticed_without_the_model():
    keys = [league.score_key(boxes(n, 16)) for n in range(40)]
    assert all(league.score_changed(a, b) for a, b in zip(keys, keys[1:]))
    assert not league.score_changed(keys[5], league.score_key(boxes(5, 16)))
    menu = {i: number(3, (250, 250, 250), (180, 160, 200)) for i in ("score_l", "score_clock", "score_r")}
    assert league.score_key(menu) is None
    assert Image.open(io.BytesIO(league.score_image(boxes(5, 16)))).height == 120


@pytest.mark.parametrize("text, swapped, want", [
    ("21 / 08:20 / 20", False, (21, 20, 500)), ("21/08:20/ 20", True, (20, 21, 500)), ("0 / 00:25/ 0", False, (0, 0, 25)),
    ("0/25 0/1876439999999", False, None), ("21 / 08:75 / 20", False, None), ("NONE", False, None),
])
def test_parse_score(text, swapped, want):
    assert league.parse_score(text, swapped) == want


async def in_match(red=25, blue=16):
    g, brain, w, said = watching()
    w.league_team = "red"
    await look(g, brain, w, play(red, blue, "08:00"))
    assert w.wants_score() and g.calls == []                      # the first look at a match: nothing to call
    return g, brain, w, said


async def crop(brain, w, red, blue, clock="08:05"):
    brain.league_reads = [f"{red} / {clock} / {blue}"]
    await w.on_score_crops(boxes(red, blue))
    await asyncio.sleep(0.02)


async def test_a_kill_is_called_from_the_little_boxes():
    g, brain, w, said = await in_match()
    await crop(brain, w, 26, 16)
    assert g.calls == ["It's 26 to 16."] and said == []
    brain.league_reads = ["99 / 08:06 / 99"]
    await w.on_score_crops(boxes(26, 16))                         # looks the same: not even read
    assert brain.league_reads and len(g.calls) == 1
    await look(g, brain, w, play(25, 16, "08:01"))                # a screenshot from before the kill
    await look(g, brain, w, play(26, 16, "08:07"))
    assert g.calls == ["It's 26 to 16."] and w.score == (26, 16)


async def test_without_boxes_the_screenshots_still_call_kills():
    g, brain, w, said = await in_match()
    await look(g, brain, w, play(27, 16, "08:07"))
    await asyncio.sleep(0.02)
    assert g.calls == ["It's 27 to 16."]


async def test_a_misread_score_is_read_again():
    g, brain, w, said = await in_match()
    await crop(brain, w, 86, 16)
    assert g.calls == [] and w.score == (25, 16)
    await crop(brain, w, 26, 16)                                  # still looks new, so it's read again
    assert g.calls == ["It's 26 to 16."]
    await crop(brain, w, 28, 16)                                  # small misread (27), then the truth twice
    for _ in range(2):
        await look(g, brain, w, play(27, 16, "08:20"))
    await crop(brain, w, 28, 16, "08:30")
    assert g.calls == ["It's 26 to 16.", "It's 28 to 16."] or g.calls[-1] == "It's 28 to 16."


async def test_the_next_match_starts_over():
    g, brain, w, said = await in_match()
    await look(g, brain, w, WIN)
    assert not w.wants_score()
    await look(g, brain, w, "CHOOSE A RUNE! /")
    await look(g, brain, w, play(0, 0, "00:20"))
    assert w.score == (0, 0) and g.calls == []
    await crop(brain, w, 1, 0, "00:40")
    assert g.calls == ["It's 1 to 0."]


async def test_never_over_me_and_old_scores_are_dropped(monkeypatch):
    monkeypatch.setattr(config, "LEAGUE_SCORE_WAIT_S", 0.1)
    g, brain, w, said = await in_match()
    g.mic_speaking = True
    await crop(brain, w, 26, 16)
    await crop(brain, w, 27, 16)
    assert g.calls == []
    g.mic_speaking = False
    await asyncio.sleep(0.08)
    assert g.calls == ["It's 27 to 16."]                          # one call with the newest score
    g.mic_speaking = True
    await crop(brain, w, 28, 16)
    await asyncio.sleep(0.15)
    g.mic_speaking = False
    await asyncio.sleep(0.08)
    assert len(g.calls) == 1
    await crop(brain, w, 29, 16)
    assert g.calls[-1] == "It's 29 to 16."


async def test_a_kill_cuts_off_his_chatter_but_not_an_answer_to_me():
    g, brain, w, said = await in_match()
    del g.callout, g.watch_comment                                # the real ones
    spoken = []
    g.player.left = lambda turn_id: 3.0
    started = asyncio.Event()

    async def forever(text, *a, **k):
        started.set()
        await asyncio.sleep(60)
        yield "never"
    brain.stream_sentences, normal = forever, brain.stream_sentences
    chatter = asyncio.create_task(g.watch_comment("[x]", "my team is ahead", config.LEAGUE_REPEAT_WORDS))
    await started.wait()
    await crop(brain, w, 26, 16)
    await asyncio.wait_for(chatter, 1)
    for _ in range(50):
        await asyncio.sleep(0.01)
        if g.voice.spoken[-1:] == ["It's 26 to 16."]:
            break
    assert g.voice.spoken[-2] in config.LEAGUE_CALLS["mine"]["high"] and g.voice.spoken[-1] == "It's 26 to 16."
    started.clear()
    while g.turn is not None:
        await asyncio.sleep(0.01)
    turn = g._start_turn("how do i beat zed", "mic")
    await started.wait()
    await crop(brain, w, 27, 16)
    assert g.turn is turn
    await g._cancel_turn()


async def test_the_app_is_asked_for_the_score_boxes_in_a_match():
    g, brain, w, said = watching()
    sent = []
    g.post = sent.append
    g.hud_league = w.wants_score
    await look(g, brain, w, FIGHT)
    w.sync_hud()
    w.sync_hud()
    asked = [m for m in sent if isinstance(m, dict) and m.get("type") == "hud_crops"]
    assert len(asked) == 1 and asked[0]["every_ms"] == config.LEAGUE_SCORE_MS
    assert [b["id"] for b in asked[0]["boxes"]] == ["score_l", "score_clock", "score_r"]
    await look(g, brain, w, WIN)
    w.sync_hud()
    assert sent[-1]["type"] == "hud_crops" and all(b["id"] != "score_l" for b in sent[-1]["boxes"])
    got = []

    async def crops(c):
        got.append(c)
    g.on_score_crops = crops
    g.on_hud(boxes(1, 2))
    await asyncio.sleep(0)
    assert len(got) == 1


async def test_the_same_turret_in_the_feed_is_one_event():
    g, brain, w, said = await in_match()
    for i, extra in enumerate(("Turret destroyed", "", "Turret destroyed", "Turret destroyed")):
        await look(g, brain, w, play(25, 16, f"08:1{i}", extra=extra))
    assert len(said) == 1 and said[0].startswith("a turret just fell")
