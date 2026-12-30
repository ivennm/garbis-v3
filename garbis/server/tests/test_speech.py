

def test_figurative_lines_from_constant_watch():
    from garbis_server.speech import continues_dropped, is_figurative
    for s in ("You’re not just playing—you’re carving a legacy in the snow.",
              "You’re not looting ammo—you’re looting legacy.",
              "You’re not looting—",                                   # the splitter's first half
              "It's not just a game, it's a lifestyle.",
              "That’s not a skin — that’s a statement."):
        assert is_figurative(s), s
    for s in ("Not bad, sir.", "You're not low, you're fine.", "That was not my fault — I swear.",
              "Not yet; storm closes in 30.", "No, it's not raining, it's sunny.", "Not now — it's storm time."):
        assert not is_figurative(s), s
    assert continues_dropped("you’re claiming pieces of the game like they’re heirlooms.")
    assert not continues_dropped("Storm's closing in.")


def test_similes_from_constant_watch():
    from garbis_server.speech import is_simile
    for s in ("You’re looting like you know where the drops are.", "like you’ve got a map in your head.",
              "You’re picking a skin like it’s your second skin.", "You’re dodging like you’ve been shot before.",
              "You move like a ghost.", "Gliding through Weeping Waters, smooth as glass.", "You're as quiet as a mouse.",
              "You drive as if the road's yours."):
        assert is_simile(s), s
    for s in ("That looks like a chest.", "Would you like a shield?", "I'd like a turn.", "I like the barn.", "Do it like that.",
              "Smooth as ever.", "Go as fast as you can.", "Do you like the snow?", "Reload as soon as the storm moves.",
              "Sounds like a plan.", "Nice one."):
        assert not is_simile(s), s


def test_reading_the_scene_back_isnt_a_comment():
    from garbis_server.speech import reads_out
    assert reads_out("I'm gliding over ruins in Weeping Waters.", "gliding over ruins in Weeping Waters")
    assert not reads_out("Land on the ruins, there's always a chest.", "gliding over ruins in Weeping Waters")
    assert not reads_out("Healing in the bathroom?", "healing in the bathroom")
    assert not reads_out("Healing.", "healing in the bathroom")
