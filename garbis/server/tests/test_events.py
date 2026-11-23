"""Word filter, stream event parsing and the announcer (v3)."""
import asyncio
import time

import pytest

from garbis_server import announcer as ann
from garbis_server import config
from garbis_server.twitch import ChatReader, StreamEvent, Twitch, parse_notification
from garbis_server.wordfilter import is_clean, safe_name


@pytest.mark.parametrize("text", [
    "good night chat", "trip to nigeria", "spicy food", "raccoon city", "pakistan", "this cocktail slaps",
    "scunthorpe", "dumbledore", "killing it today", "the trashcan", "shut up and take my money", "gg",
])
def test_clean_text_passes(text):
    assert is_clean(text)


@pytest.mark.parametrize("text", [
    "streamer is TRASH", "stuuupid boss", "1d10t", "s.t.u.p.i.d", "kill yourself", "KYS", "you SUCK",
    "ur so r3tarded",
])
def test_rude_text_is_caught(text):
    assert not is_clean(text)


def test_user_list_adds_words(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    assert is_clean("you absolute walnut")
    (tmp_path / "blocked_words.txt").write_text("# mine\nwalnut*\n")
    assert not is_clean("you absolute walnuts")


def test_safe_name():
    assert safe_name("cozy_fern") == "cozy fern"
    assert safe_name("Trash_Panda") == "someone"
    assert safe_name("") == "someone"


def _reader():
    return ChatReader(Twitch(), on_event=None)


def test_parse_notifications():
    sub = parse_notification({"notice_type": "sub", "chatter_user_name": "Ann", "sub": {"sub_tier": "1000"}})
    assert (sub.kind, sub.name, sub.tier) == ("sub", "Ann", "Tier 1")
    resub = parse_notification({"notice_type": "resub", "chatter_user_name": "Bo",
                                "resub": {"cumulative_months": 7, "is_prime": True}})
    assert (resub.kind, resub.amount, resub.tier) == ("resub", 7, "Prime")
    gift = parse_notification({"notice_type": "sub_gift", "chatter_is_anonymous": True, "chatter_user_name": "x",
                               "sub_gift": {"recipient_user_name": "Cy", "sub_tier": "1000"}})
    assert (gift.kind, gift.name, gift.recipient) == ("gift", "", "Cy")
    assert parse_notification({"notice_type": "sub_gift", "sub_gift": {"community_gift_id": "c1"}}) is None
    bomb = parse_notification({"notice_type": "community_sub_gift", "chatter_user_name": "Dee",
                               "community_sub_gift": {"total": 20}})
    assert (bomb.kind, bomb.amount) == ("community_gift", 20)
    raid = parse_notification({"notice_type": "raid", "chatter_user_name": "Eve",
                               "raid": {"user_name": "Eve", "viewer_count": 42}})
    assert (raid.kind, raid.name, raid.amount) == ("raid", "Eve", 42)
    assert parse_notification({"notice_type": "announcement"}) is None
    assert parse_notification({"notice_type": "shared_chat_sub"}) is None


def test_reader_events_follows_once_and_bits(monkeypatch):
    got = []
    r = ChatReader(Twitch(), on_event=got.append)
    monkeypatch.setattr(r.twitch, "user_id", lambda role: {"bot": "222", "broadcaster": "111"}[role])
    r.dispatch("channel.follow", {"user_id": "5", "user_name": "Fan"}, "m1")
    r.dispatch("channel.follow", {"user_id": "5", "user_name": "Fan"}, "m2")       # refollow
    r.dispatch("channel.chat.message", {"chatter_user_id": "6", "chatter_user_name": "Rich",
                                        "message": {"text": "cheer100 nice"}, "cheer": {"bits": 100}}, "m3")
    assert [(e.kind, e.name, e.amount) for e in got] == [("follow", "Fan", 0), ("bits", "Rich", 100)]


def test_reader_hides_rude_messages(monkeypatch):
    r = ChatReader(Twitch())
    monkeypatch.setattr(r.twitch, "user_id", lambda role: "222")
    r.handle({"chatter_user_id": "7", "chatter_user_name": "Troll", "message": {"text": "streamer is trash"}})
    r.handle({"chatter_user_id": "8", "chatter_user_name": "Nice", "message": {"text": "gg"}})
    assert [m.text for m in r.recent] == ["gg"] and r.hidden_since(60) == 1


def test_describe():
    p = ann.describe([StreamEvent("raid", "Eve_Streams", amount=42)])
    assert "Eve Streams just raided the channel with 42 viewers" in p and "welcome the raiders" in p
    p = ann.describe([StreamEvent("gift", "", recipient="Cy")])
    assert "an anonymous viewer gifted a sub to Cy" in p
    p = ann.describe([StreamEvent("follow", n) for n in ("A", "B", "Trash_Panda", "D", "E")])
    assert "A, B, someone and 2 others just followed" in p
    assert "1 month" in ann.describe([StreamEvent("resub", "Bo", amount=1)])


class FakeGarbis:
    def __init__(self):
        self.turn = None
        self.mic_speaking = False
        self.mode_status = "ready"
        self.last_turn_end = 0.0
        self.said: list[str] = []

    async def announce(self, prompt):
        self.said.append(prompt)


def test_take_batches_follows_and_drops_stale(monkeypatch):
    a = ann.Announcer(FakeGarbis(), has_app=lambda: True)
    now = time.time()
    a.push(StreamEvent("sub", "Old", at=now - 999))
    a.push(StreamEvent("follow", "A", at=now))
    a.push(StreamEvent("raid", "R", amount=5, at=now))
    a.push(StreamEvent("follow", "B", at=now))
    assert [e.name for e in a.take()] == ["A", "B"]
    assert [e.name for e in a.take()] == ["R"]
    assert a.take() == []


def test_disabled_and_small_events_are_skipped(monkeypatch):
    monkeypatch.setitem(config.ANNOUNCE, "bits", False)
    monkeypatch.setattr(config, "ANNOUNCE_MIN_RAIDERS", 3)
    a = ann.Announcer(FakeGarbis(), has_app=lambda: True)
    a.push(StreamEvent("bits", "X", amount=500))
    a.push(StreamEvent("raid", "Y", amount=2))
    assert not a.queue


async def test_run_waits_until_garbis_is_free(monkeypatch):
    monkeypatch.setattr(config, "ANNOUNCE_BATCH_S", 0)
    monkeypatch.setattr(config, "ANNOUNCE_GAP_S", 0)
    g = FakeGarbis()
    g.mic_speaking = True
    a = ann.Announcer(g, has_app=lambda: True)
    task = asyncio.ensure_future(a.run())
    a.push(StreamEvent("sub", "Ann"))
    await asyncio.sleep(0.4)
    assert g.said == []                       # you're talking
    g.mic_speaking = False
    await asyncio.sleep(0.4)
    task.cancel()
    assert len(g.said) == 1 and "Ann just subscribed" in g.said[0]
