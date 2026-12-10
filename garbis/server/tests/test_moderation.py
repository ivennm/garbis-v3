"""Garbis watching chat for people to ban (moderation.py)."""
import asyncio
import time

import pytest

from garbis_server import commands, config, wordfilter
from garbis_server.moderation import Moderator, answer_of, verdict, worth_checking
from garbis_server.twitch import ChatMessage
from garbis_server.vad import SpeechEvent

from fakes import make_garbis
from test_conversation import idle, until


class FakeTwitch:
    def __init__(self, ok=True):
        self.ok = ok
        self.banned: list[str] = []
        self.unbanned: list[str] = []

    def ban(self, user_id, reason=""):
        if self.ok:
            self.banned.append(user_id)
        return self.ok

    def unban(self, user_id):
        self.unbanned.append(user_id)
        return True


@pytest.fixture(autouse=True)
def severe_words(tmp_path, monkeypatch):
    """A made-up severe word and a made-up mild one, in your own list file (data/blocked_words.txt)."""
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    (tmp_path / "blocked_words.txt").write_text("blorptoad\n# ---- slurs ----\nzorblax\n")
    monkeypatch.setattr(config, "MOD_ANSWER_S", 0.5)
    monkeypatch.setattr(config, "ANNOUNCE_GAP_S", 0)


def msg(text, uid="9", name="Viewer", trusted=False, at=None):
    return ChatMessage(uid, name.lower(), name, text, at or time.time(), trusted=trusted)


def setup(auto_ban=False, read_out=True, twitch=None):
    g, app, brain, voice = make_garbis()
    tw = twitch or FakeTwitch()
    changed = []
    mod = Moderator(tw, brain, g, auto_ban=auto_ban, read_out=read_out, on_settings_changed=lambda: changed.append(1))
    g.moderator = mod
    return g, app, brain, mod, tw, changed


def said(app):
    return [s["text"] for s in app.of("say")]


async def hear(g, text):
    await g._on_utterance(SpeechEvent("utterance", "mic", audio=text), time.monotonic())


async def tick(mod, g):
    await mod._tick()
    await idle(g)


# ---- pieces ----
def test_severe_vs_mild_words():
    assert wordfilter.is_severe("you zorblax") and not wordfilter.is_clean("you zorblax")
    assert not wordfilter.is_severe("you blorptoad") and not wordfilter.is_clean("you blorptoad")
    assert not wordfilter.is_severe("hello there")


@pytest.mark.parametrize("text,expected", [
    ("yes", True), ("Yeah.", True), ("ban them", True), ("garbis do it", True), ("yep ban him", True),
    ("no", False), ("nah leave them", False), ("don't ban them", False), ("Garbis, no.", False),
    ("what's the weather like today", None), ("okay", None), ("yeah so anyway I was saying the boss is hard", None),
])
def test_answer_of(text, expected):
    assert answer_of(text) is expected


@pytest.mark.parametrize("reply,label", [
    ("YES — spam", "spam"), ("YES, hate", "hate"), ("Yes. threat.", "threat"), ("YES", "other"),
    ("YES — rude", "other"), ("NO", None), ("No.", None), ("", None), ("I think yes", None),
])
def test_verdict(reply, label):
    assert verdict(reply) == label


def test_worth_checking():
    assert not worth_checking("pog") and not worth_checking("gg ez")
    assert worth_checking("you suck at this") and worth_checking("twitch.tv/x") and worth_checking("blorptoad")


@pytest.mark.parametrize("text,kind", [
    ("garbis auto ban on", "mod_auto_on"), ("Garbis, go on auto-ban mode.", "mod_auto_on"),
    ("garbis turn off auto ban", "mod_auto_off"), ("garbis autoban mode off", "mod_auto_off"),
    ("garbis read out loud mode off", "mod_read_off"), ("garbis turn on out loud mode", "mod_read_on"),
    ("garbis stop reading bans out loud", "mod_read_off"),
    ("garbis read the ban log", "mod_log"), ("garbis who got flagged", "mod_log"),
    ("garbis unban them", "mod_unban"),
    ("garbis lock in", "mode_high"), ("garbis read me a poem out loud", None), ("garbis I got flagged lol", None),
])
def test_commands(text, kind):
    assert commands.match(text) == kind


def test_sure_checks():
    _, _, _, mod, _, _ = setup()
    assert mod.sure_reason(msg("zorblax")) == "severe"
    assert mod.sure_reason(msg("blorptoad", uid="2")) is None                 # mild: left for the AI
    assert mod.sure_reason(msg("Best viewers on streamboo .com", uid="3")) == "spam"
    for _ in range(3):
        assert mod.sure_reason(msg("follow my channel please", uid="4")) is None
    assert mod.sure_reason(msg("Follow my channel, please!", uid="4")) == "spam"   # 4th time
    for _ in range(6):
        assert mod.sure_reason(msg("LUL", uid="5")) is None                    # short repeats are just chat
    assert mod.sure_reason(msg("look at https://a.example", uid="6")) is None
    assert mod.sure_reason(msg("and www.b.example", uid="6")) is None
    assert mod.sure_reason(msg("also c.com", uid="6")) == "links"


def test_trusted_never_flagged_and_one_flag_per_person():
    _, _, _, mod, _, _ = setup(read_out=False)
    mod.on_chat(msg("zorblax", uid="1", trusted=True))
    assert mod.flags == []
    mod.on_chat(msg("zorblax", uid="2"))
    mod.on_chat(msg("zorblax again", uid="2"))
    assert [f.user_id for f in mod.flags] == ["2"]


# ---- flows ----
async def test_asks_first_then_bans_on_yes():
    g, app, _, mod, tw, _ = setup()
    mod.on_chat(msg("zorblax", name="Troll"))
    await tick(mod, g)
    assert said(app) == ["Heads up, Troll said something hateful. Should I ban them?"]
    assert tw.banned == [] and mod.awaiting()

    await hear(g, "yeah")                             # no "garbis" needed
    await until(lambda: tw.banned)
    await idle(g)
    assert tw.banned == ["9"] and mod.flags[0].status == "banned" and mod.flags[0].by == "you"
    assert said(app)[-1] == "Done, banned."
    assert ("yeah", "answer") in app.heard()


async def test_no_leaves_them_alone_and_window_closes():
    g, app, _, mod, tw, _ = setup()
    mod.on_chat(msg("zorblax", name="Troll"))
    await tick(mod, g)
    await hear(g, "no leave them")
    await idle(g)
    assert tw.banned == [] and mod.flags[0].status == "dismissed"
    assert said(app)[-1] == "Okay, leaving them alone."

    mod.on_chat(msg("buy followers at x", uid="7", name="Bot"))
    await tick(mod, g)
    await asyncio.sleep(0.6)                          # answer window over
    await hear(g, "yes")
    await idle(g)
    assert tw.banned == []                            # a late "yes" is just talk now


async def test_auto_ban_bans_sure_cases_and_announces():
    g, app, _, mod, tw, _ = setup(auto_ban=True)
    mod.on_chat(msg("zorblax", name="Troll"))
    await until(lambda: tw.banned)
    await tick(mod, g)
    assert tw.banned == ["9"] and mod.flags[0].by == "auto"
    assert said(app) == ["Banned Troll for hate speech."]


async def test_auto_ban_still_asks_about_what_the_ai_suspects():
    g, app, brain, mod, tw, _ = setup(auto_ban=True)
    brain.mod_yes = {"worthless": "harassment"}
    mod.on_chat(msg("gg", uid="1", name="Nice"))                        # too short to need the AI
    mod.on_chat(msg("you're worthless, quit streaming", uid="2", name="Mean"))
    await tick(mod, g)
    assert len(brain.moderated) == 1 and '"you\'re worthless, quit streaming"' in brain.moderated[0]
    assert tw.banned == []
    assert said(app) == ["Heads up, Mean is harassing people. Should I ban them?"]


async def test_ai_says_no_means_nothing_happens():
    g, app, brain, mod, tw, _ = setup()
    mod.on_chat(msg("what headset is that", uid="4", name="Asker"))
    mod.on_chat(msg("you blorptoad", uid="3", name="Mild"))            # mild word: checked, AI says it's fine
    await tick(mod, g)
    assert len(brain.moderated) == 2 and mod.flags == [] and said(app) == []


async def test_checks_wait_while_garbis_is_needed():
    g, app, brain, mod, tw, _ = setup()
    mod.on_chat(msg("first long message here", uid="1"))
    mod.on_chat(msg("second long message here", uid="2"))
    g.mic_speaking = True                             # you're talking: no checks now
    await mod.check()
    assert brain.moderated == [] and len(mod._to_check) == 2
    g.mic_speaking = False
    await mod.check()
    assert len(brain.moderated) == 2 and not mod._to_check


async def test_quiet_mode_logs_then_read_the_log():
    g, app, _, mod, tw, _ = setup(read_out=False)
    mod.on_chat(msg("zorblax", uid="1", name="A"))
    mod.on_chat(msg("cheap viewers on example dot com", uid="2", name="B"))
    await tick(mod, g)
    assert said(app) == []                            # nothing said out loud

    await hear(g, "garbis read the ban log")
    await idle(g)
    assert said(app) == ["Heads up, 2 chatters look like trouble: A and B. Should I ban all of them?"]
    await hear(g, "yes ban them")
    await until(lambda: len(tw.banned) == 2)
    await idle(g)
    assert said(app)[-1] == "Done, banned."


async def test_quiet_auto_bans_are_listed_in_the_log():
    g, app, _, mod, tw, _ = setup(auto_ban=True, read_out=False)
    mod.on_chat(msg("zorblax", name="Troll"))
    await until(lambda: tw.banned)
    await tick(mod, g)
    assert said(app) == []
    await mod.command("mod_log")
    assert said(app) == ["Nobody's flagged right now.", "I also banned Troll on my own."]
    await mod.command("mod_log")
    assert said(app)[-1] == "Nobody's flagged right now."           # told once


async def test_switches_by_voice_are_saved():
    g, app, _, mod, _, changed = setup()
    await hear(g, "garbis auto ban on")
    await idle(g)
    await hear(g, "garbis read out loud mode off")
    await idle(g)
    assert mod.auto_ban is True and mod.read_out is False and len(changed) == 2
    assert said(app)[0].startswith("Auto ban on.")


async def test_guests_cant_flip_switches():
    g, app, _, mod, _, _ = setup()
    await g._on_utterance(SpeechEvent("utterance", "desktop", audio="garbis auto ban on"), time.monotonic())
    await idle(g)
    assert mod.auto_ban is False


async def test_unban_last():
    g, app, _, mod, tw, _ = setup(auto_ban=True, read_out=False)
    mod.on_chat(msg("zorblax", name="Oops"))
    await until(lambda: tw.banned)
    await mod.command("mod_unban")
    assert tw.unbanned == ["9"] and said(app) == ["Unbanned Oops."]


async def test_failed_ban_says_so():
    g, app, _, mod, tw, _ = setup(twitch=FakeTwitch(ok=False))
    mod.on_chat(msg("zorblax", name="Troll"))
    await tick(mod, g)
    await hear(g, "yes")
    await until(lambda: len(said(app)) == 2)
    assert said(app)[-1] == "Twitch wouldn't let me ban them. Am I still a mod?"
    assert mod.flags[0].status == "pending"


async def test_flags_survive_a_restart(tmp_path):
    g, _, brain, _ = make_garbis()
    path = tmp_path / "mod_flags.json"
    mod = Moderator(FakeTwitch(), brain, g, path=path, read_out=False)
    mod.on_chat(msg("zorblax", name="Troll"))
    await until(lambda: path.exists())
    again = Moderator(FakeTwitch(), brain, g, path=path)
    assert [(f.name, f.status) for f in again.flags] == [("Troll", "pending")]
