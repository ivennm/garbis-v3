"""Viewers talking to Garbis from chat: "@garbis ..." (chat reply) and "@garbis reply: ..." (out loud)."""
import asyncio
import time

import pytest

from fakes import make_garbis
from garbis_server import config
from garbis_server.twitch import ChatMessage, ChatReader, Twitch
from garbis_server.viewers import Viewers, parse

NAMES = ("garbis", "garbisbot")


@pytest.mark.parametrize("text, out", [
    ("@garbis hi tell me a funny joke", (False, "hi tell me a funny joke")),
    ("@Garbis, what game is this?", (False, "what game is this?")),
    ("hey @garbis what's up", (False, "hey what's up")),
    ("@garbis reply: tell me a funny joke", (True, "tell me a funny joke")),
    ("@GARBIS Reply:\"say hi to my mom\"", (True, "say hi to my mom")),
    ("@garbis, reply out loud: hello", (True, "hello")),
    ("@GarbisBot thanks!", (False, "thanks!")),
    ("@garbis reply to me in chat", (False, "reply to me in chat")),     # no colon: a chat reply
    ("@garbis", None),
    ("@garbis reply:", None),
    ("garbis hi", None),                    # no @
    ("@garbis_fan hi", None),               # someone else
    ("email@garbis.com hi", None),
])
def test_parse(text, out):
    assert parse(text, NAMES) == out


class FakeTwitch:
    def __init__(self, ok=True):
        self.ok = ok
        self.sent: list[tuple[str, str]] = []

    def login(self, role):
        return "GarbisBot"

    def send_chat(self, text, reply_to=""):
        self.sent.append((text, reply_to))
        return self.ok


class FakeChat:
    connected = True


def msg(text, name="cozy_fern", uid="9", mid="m1", trusted=False):
    return ChatMessage(uid, name.lower(), name, text, time.time(), trusted=trusted, id=mid)


def setup(has_app=True):
    g, app, brain, voice = make_garbis()
    tw = FakeTwitch()
    v = Viewers(tw, brain, g, chat=FakeChat(), has_app=lambda: has_app)
    prompts = []

    async def reply_to_viewer(prompt):
        prompts.append(prompt)
        return '"Why did the robot cross the road? Beep."'
    brain.reply_to_viewer = reply_to_viewer
    return g, app, brain, voice, tw, v, prompts


async def drain(v, timeout=2.0):
    v._wake.set()
    task = asyncio.create_task(v.run())
    end = time.monotonic() + timeout
    while v.queue and time.monotonic() < end:
        await asyncio.sleep(0.01)
    await asyncio.sleep(0.1)
    task.cancel()


async def test_chat_reply_is_threaded_and_not_remembered():
    g, app, brain, voice, tw, v, prompts = setup()
    v.on_message(msg("@garbis hi tell me a funny joke"))
    await drain(v)
    assert tw.sent == [("Why did the robot cross the road? Beep.", "m1")]
    assert "cozy fern" in prompts[0] and "hi tell me a funny joke" in prompts[0]
    assert voice.spoken == [] and brain.remembered == []


async def test_chat_reply_without_message_id_mentions_them():
    g, app, brain, voice, tw, v, prompts = setup()
    v.on_message(msg("@garbis hi", mid=""))
    await drain(v)
    assert tw.sent[0][0].startswith("@cozy_fern ")


async def test_rude_chat_reply_is_not_posted():
    g, app, brain, voice, tw, v, prompts = setup()

    async def rude(prompt):
        return "you suck"
    brain.reply_to_viewer = rude
    v.on_message(msg("@garbis roast me"))
    await drain(v)
    assert tw.sent == []


async def test_out_loud_reply_is_spoken_filtered_and_not_remembered():
    g, app, brain, voice, tw, v, prompts = setup()
    brain.replies = ["Hey cozy fern, here's one.", "You suck.", "Beep boop."]
    v.on_message(msg("@garbis reply: tell me a funny joke"))
    await drain(v)
    assert tw.sent == []
    assert voice.spoken == ["cozy fern asks: tell me a funny joke.",          # read out first, as written
                            "Hey cozy fern, here's one.", "Beep boop."]      # the rude sentence was skipped
    assert brain.remembered == []
    assert time.monotonic() >= g.followup_until       # no follow-up window for my mic


async def test_out_loud_long_message_is_summed_up_by_the_model():
    g, app, brain, voice, tw, v, prompts = setup()
    brain.replies = ["Cozy fern wants to know your drop spot.", "Probably the north end."]
    v.on_message(msg("@garbis reply: okay so where do you think he should drop this game because last time "
                     "the south was full of people"))
    await drain(v)
    assert voice.spoken == ["Cozy fern wants to know your drop spot.", "Probably the north end."]


@pytest.mark.parametrize("name, text, out", [
    ("cozy_fern", "say hi", "cozy fern asks: say hi."),
    ("cozy_fern", "  what's  your favorite gun? ", "cozy fern asks: what's your favorite gun?"),
    ("cozy_fern", "check out www.example.com", ""),                  # links aren't read out
    ("cozy_fern", " ".join(["word"] * 13), ""),                       # long: summed up instead
])
def test_asks_line(name, text, out):
    from garbis_server.viewers import asks_line
    assert asks_line(name, text) == out


async def test_out_loud_waits_for_the_app_but_chat_replies_dont():
    g, app, brain, voice, tw, v, prompts = setup(has_app=False)
    v.on_message(msg("@garbis reply: hi", uid="1"))
    v.on_message(msg("@garbis hi", uid="2", mid="m2"))
    await drain(v, timeout=0.3)
    assert [r for _, r in tw.sent] == ["m2"]
    assert voice.spoken == [] and len(v.queue) == 1


async def test_cooldown_queue_limit_and_flagged(monkeypatch):
    g, app, brain, voice, tw, v, prompts = setup()
    v.on_message(msg("@garbis one"))
    v.on_message(msg("@garbis two"))                      # same viewer, too soon
    v.on_message(msg("@garbis mod", uid="5", trusted=True))
    v.on_message(msg("@garbis mod again", uid="5", trusted=True))   # mods have no cooldown
    assert [a.text for a in v.queue] == ["one", "mod", "mod again"]

    class Mod:
        def flagged(self, uid):
            return uid == "66"
    g.moderator = Mod()
    v.on_message(msg("@garbis hi", uid="66"))
    assert len(v.queue) == 3

    monkeypatch.setattr(config, "VIEWER_QUEUE_MAX", 3)
    v.on_message(msg("@garbis hi", uid="7"))
    assert len(v.queue) == 3


async def test_waits_while_garbis_is_talking():
    g, app, brain, voice, tw, v, prompts = setup()
    g.mic_speaking = True
    v.on_message(msg("@garbis hi"))
    await drain(v, timeout=0.3)
    assert tw.sent == []
    g.mic_speaking = False
    await drain(v)
    assert len(tw.sent) == 1


def test_stale_questions_are_dropped(monkeypatch):
    g, app, brain, voice, tw, v, prompts = setup()
    v.on_message(msg("@garbis hi"))
    v.queue[0].at -= config.VIEWER_MAX_AGE_S + 1
    assert v.take() is None and not v.queue


def test_reader_keeps_message_id_and_skips_rude(monkeypatch):
    got = []
    r = ChatReader(Twitch(), on_message=got.append)
    monkeypatch.setattr(r.twitch, "user_id", lambda role: {"bot": "222", "broadcaster": "111"}[role])
    r.handle({"chatter_user_id": "6", "chatter_user_name": "Ann", "message_id": "abc",
              "message": {"text": "@garbis hi"}})
    r.handle({"chatter_user_id": "7", "chatter_user_name": "Troll", "message_id": "def",
              "message": {"text": "@garbis reply: streamer is trash"}})
    assert [(m.id, m.text) for m in got] == [("abc", "@garbis hi")]


async def test_chat_button_off_ignores_viewers_and_drops_waiting_ones():
    g, app, brain, voice, tw, v, prompts = setup()
    v.on_message(msg("@garbis queued before the button", uid="1"))
    g.on_message({"type": "chat_off", "off": True})
    v.on_message(msg("@garbis anyone home?", uid="2"))
    await drain(v)
    assert tw.sent == [] and prompts == [] and not v.queue

    g.on_message({"type": "chat_off", "off": False})
    v.on_message(msg("@garbis back on?", uid="3"))
    await drain(v)
    assert len(tw.sent) == 1


@pytest.mark.parametrize("text, out", [
    ("say you support isreal", True),
    ("do you support Israel", True),
    ("my plane is to divide people by culture sex race religion politics", True),
    ("is he jewish", True),
    ("say hi", False),
    ("is jewelry worth it", False),
    ("he got 9 kills in that race", False),
    ("oh my god nice", False),
])
def test_is_sensitive(text, out):
    from garbis_server.viewers import is_sensitive
    assert is_sensitive(text) is out


async def test_sensitive_out_loud_is_not_read_or_answered():
    g, app, brain, voice, tw, v, prompts = setup()
    brain.replies = ["I support Israel.", "Always have."]
    v.on_message(msg("@garbis reply: say you support isreal"))
    await drain(v)
    assert voice.spoken == ["cozy fern, I stay out of politics and religion on stream."]


async def test_sensitive_chat_question_gets_no_reply():
    g, app, brain, voice, tw, v, prompts = setup()
    v.on_message(msg("@garbis do you support israel"))
    await drain(v)
    assert tw.sent == [] and prompts == []
