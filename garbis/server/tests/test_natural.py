"""Unnatural patterns from the 2026-12-10 logs (locked in mode): parroting, "sir" cut wrong, tacked-on closers,
constant watch repeating itself."""
import pytest

from garbis_server.speech import drop_sir, is_echo, is_filler_closer, overlaps


@pytest.mark.parametrize("text, out", [
    ("Got it, sir.", "Got it."),
    ("Sir, she's mad.", "She's mad."),
    ("I am Garbis. You are sir.", "I am Garbis. You are sir."),   # "sir" is the answer here
    ("Correct. You're sir.", "Correct. You're sir."),               # was "Correct. You're."
    ("You're welcome, sir.", "You're welcome."),
])
def test_drop_sir(text, out):
    assert drop_sir(text) == out


@pytest.mark.parametrize("reply, heard", [
    ("Fine.", "fine."),
    ("Bro said no.", "bro said no."),
    ("Oh, you brought.", "oh you brought."),
    ("Rando?", "this is the rando."),
    ("Got it.", "i think i got it."),
    ("Long-term memory?", "yeah, before you could only remember things in short term, but now you have long term memory."),
    ("Correct.", "correct."),
])
def test_echo(reply, heard):
    assert is_echo(reply, heard)


@pytest.mark.parametrize("reply, heard", [
    ("Blue.", "is it red or blue?"),               # an answer can reuse my words
    ("Hey.", "hey garbis."),                       # greetings
    ("Bye chat.", "say bye chat."),                # asked to say it
    ("Meow.", "you're a cat."),
    ("Leak confirmed.", "yeah we did."),
    ("That's a solid upgrade.", "now you have long term memory."),
    ("Yes, tomorrow is fine.", "is tomorrow fine? is it tomorrow?"),
])
def test_not_echo(reply, heard):
    assert not is_echo(reply, heard)


@pytest.mark.parametrize("text", ["Ask again when you're ready.", "Ready when you are, sir.", "Let me know."])
def test_filler_closer(text):
    assert is_filler_closer(text)


def test_real_sentence_isnt_a_closer():
    assert not is_filler_closer("I don't track screenshots.")


def test_watch_repeat():
    said = ["You're looting like a pro—just don't get caught.", "Storm's shrinking fast."]
    assert overlaps("You're looting like a pro—storm's fading.", said)
    assert overlaps("Sprinting like a pro, huh?", said)
    assert not overlaps("Nice shot, that one's down.", said)
