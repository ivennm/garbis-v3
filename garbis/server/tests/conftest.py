import pytest

from garbis_server import config


@pytest.fixture(autouse=True)
def _no_wait_for_a_second_frame(monkeypatch):
    """A look waits LOOK_AFTER_S for one more frame (2026-12-14); the tests that aren't about that don't wait."""
    monkeypatch.setattr(config, "LOOK_AFTER_S", 0.0)


@pytest.fixture(autouse=True)
def no_second_card(monkeypatch):
    """server/.env may name one; tests must never reach it."""
    monkeypatch.setattr(config, "SIDE_OLLAMA_HOST", "")
