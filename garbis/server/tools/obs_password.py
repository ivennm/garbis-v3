#!/usr/bin/env python3
"""
Asks for the OBS WebSocket password, tries it on OBS, and saves it in server/.env only if OBS takes it.

    .venv/bin/python tools/obs_password.py

OBS: Tools > WebSocket Server Settings > Show Connect Info > Server Password.
"""
import asyncio
import getpass
import os
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from garbis_server import config  # noqa: E402
from garbis_server.obs import Obs, ObsError  # noqa: E402

ENV = config.SERVER_DIR / ".env"


async def attempt(password: str) -> list[str]:
    import websockets
    obs = Obs(password=password)
    try:
        async with websockets.connect(obs.url, open_timeout=5, proxy=None) as ws:
            task = asyncio.ensure_future(obs._session(ws))
            up = asyncio.ensure_future(obs.connected.wait())
            await asyncio.wait({task, up}, timeout=8, return_when=asyncio.FIRST_COMPLETED)
            up.cancel()
            if task.done():
                task.result()
            await obs.scene_list()
            task.cancel()
            return obs.scenes
    except websockets.ConnectionClosed as e:
        raise SystemExit("OBS says that's the wrong password. Nothing saved." if e.rcvd and e.rcvd.code == 4009
                         else f"OBS closed the connection ({e}). Nothing saved.")
    except (OSError, asyncio.TimeoutError, ObsError) as e:
        raise SystemExit(f"Can't reach OBS at {obs.url} ({type(e).__name__}). Is it open? Nothing saved.")


def save(password: str, env: Path = ENV):
    lines = [x for x in env.read_text().splitlines() if not re.match(r"\s*OBS_PASSWORD\s*=", x)]
    quoted = password.replace("\\", "\\\\").replace("'", "\\'")
    tmp = env.with_name(".env.new")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, env.stat().st_mode & 0o777)
    with os.fdopen(fd, "w") as f:
        f.write("\n".join(lines + [f"OBS_PASSWORD='{quoted}'"]) + "\n")
    tmp.replace(env)


if __name__ == "__main__":
    if not config.OBS_HOST:
        raise SystemExit("OBS_HOST isn't set in server/.env")
    pw = getpass.getpass("Password from OBS (nothing shows while you paste): ").strip()
    if not pw:
        raise SystemExit("Empty. Nothing saved.")
    scenes = asyncio.run(attempt(pw))
    save(pw)
    print(f"OBS took it. Saved. Your scenes: {', '.join(scenes)}\nNow run: sudo systemctl restart garbis")
