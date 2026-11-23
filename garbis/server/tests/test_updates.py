"""The /updates/ folder the apps update from (2026-11-20). No `with TestClient`: no whisper startup needed."""
import pytest
from fastapi.testclient import TestClient

from garbis_server import config
from garbis_server.main import app


@pytest.fixture
def updates(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(config, "GARBIS_TOKEN", "secret")
    folder = tmp_path / "updates"
    folder.mkdir()
    (folder / "latest.yml").write_text("version: 0.2.0\n")
    (folder / "Garbis-Setup-0.2.0.exe").write_bytes(b"MZ" + b"x" * 100)
    (tmp_path / "memory.json").write_text("{}")                      # outside the folder: never served
    return TestClient(app)


AUTH = {"Authorization": "Bearer secret"}


def test_serves_update_files_with_the_token(updates):
    r = updates.get("/updates/latest.yml?noCache=123", headers=AUTH)
    assert r.status_code == 200 and r.text == "version: 0.2.0\n"
    assert r.headers["cache-control"] == "no-store"
    r = updates.get("/updates/Garbis-Setup-0.2.0.exe", headers={**AUTH, "Range": "bytes=0-1"})
    assert r.status_code == 206 and r.content == b"MZ"               # the updater's partial downloads


def test_needs_the_token(updates):
    assert updates.get("/updates/latest.yml").status_code == 401
    assert updates.get("/updates/latest.yml", headers={"Authorization": "Bearer nope"}).status_code == 401


@pytest.mark.parametrize("path", ["/updates/..%2Fmemory.json", "/updates/../memory.json", "/updates/.hidden",
                                  "/updates/missing.yml", "/updates/%5C..%5Cmemory.json"])
def test_only_files_in_the_folder(updates, path):
    assert updates.get(path, headers=AUTH).status_code == 404
