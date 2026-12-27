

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
