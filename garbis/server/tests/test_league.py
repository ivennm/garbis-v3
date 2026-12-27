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


def test_news():
    def r(red, blue): return league.Read("PLAYING", red, blue, 60)
    assert league.news(r(0, 0), r(1, 0), "red") == ["first blood", "my team just got a kill"]
    assert league.news(r(3, 3), r(3, 5), "red") == ["the enemy team just got 2 kills", "the enemy team just took the lead"]
    assert league.news(r(4, 5), r(6, 5)) == ["the red team just got 2 kills", "the red team just took the lead"]
    assert league.news(r(4, 5), r(5, 5), "blue")[-1] == "it's all tied up now"
    assert league.news(r(9, 5), r(12, 7))[0] == "a huge team fight just happened, 5 kills at once"
    assert league.news(r(21, 5), r(2, 5)) == [] == league.news(r(5, 5), r(5, 5))     # a misread / nothing new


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
    await look(g, brain, w, play(2, 0, "00:50"))
    assert said[-1].startswith("first blood; the red team just got 2 kills")
    await look(g, brain, w, play(2, 1, "00:58", 510))
    assert "the blue team just got a kill" in said[-1] and "510 gold" in said[-1]
    await look(g, brain, w, play(2, 1, "01:04", 520))             # nothing new, too soon to chat
    assert len(said) == 2
    w.next_filler_at = -1e9
    await look(g, brain, w, play(2, 1, "01:10", 520))
    assert len(said) == 3 and w.next_filler_at < time.monotonic() + 10       # and again in a few seconds
    await look(g, brain, w, DEAD)
    await look(g, brain, w, DEAD.replace("08:20", "08:25"))       # the same death and feed: once
    assert len(said) == 4 and "I just died" in said[-1] and "triple kill" in said[-1]
    await look(g, brain, w, play(21, 20, "08:31"))
    assert "respawned" in said[-1]
    await look(g, brain, w, WIN)
    await look(g, brain, w, WIN)
    assert said[5:] == ["VICTORY, my team just won the match"]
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
