# Garbis v3

Garbis as a desktop app (Electron, Mac + Windows) with the brain on the home server.
How it works: [ARCHITECTURE.md](ARCHITECTURE.md). The build order (`APP_PLAN.md`) and background (`../PLAN.md`) are local notes, not in the repo.

```
garbis/server/   Python: speech detection, whisper, Ollama, edge-tts, turn logic. Runs on mc-server.
garbis/app/      Electron + React: face, mic, desktop audio, playback. Runs on the Mac / Windows PC.
garbis/bench/    Step 0 benchmarks.
```
All code lives in `garbis/`. In the docs, paths like `server/.env` or `app/dist/` mean `garbis/server/.env` and `garbis/app/dist/`.

---

## 1. Install the server (mc-server, once)

```bash
cd ~/code/projects/garbis/garbis-v3/garbis/server
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
cp .env.example .env
python3 -c "import secrets; print(secrets.token_urlsafe(24))"   # paste this as GARBIS_TOKEN in .env
```

Run it as a service so Garbis starts with the server:
```bash
sudo cp garbis.service /etc/systemd/system/garbis.service
sudo systemctl daemon-reload
sudo systemctl enable --now garbis
curl localhost:8765/health        # {"ready": true, "stt_device": "cuda", ...}
```
The unit runs as `iven` from the venv, after Ollama, and restarts on failure. If the code moves, edit the paths in `garbis.service`.

Internet search (SearXNG in Docker, reachable from mc-server only):
```bash
cd ~/code/projects/garbis/garbis-v3/garbis/server/searxng
echo "SEARXNG_SECRET=$(openssl rand -hex 32)" > .env && chmod 600 .env
docker compose up -d
curl -s 'http://127.0.0.1:8888/search?q=test&format=json' | head -c 200
```
`GARBIS_SEARCH=0` in `server/.env` turns search off.

## 2. Install the app (Mac and Windows)

**Easiest: download the installers from GitHub.** Pushing a version tag makes GitHub build both installers and put them on a **draft** release:
```bash
git tag v0.1.0 && git push origin v0.1.0
```
Wait about 10 minutes (Actions tab), then open **Releases**, find the draft "Garbis v0.1.0", and download the `.dmg` / `.exe`.
- Drafts are only visible to you (people with push access), even on a public repo. **Don't click Publish**, or anyone could download them.
- Next version: tag `v0.1.1` and so on. The tag sets the app version.
- Mac: the first launch of a downloaded, un-notarized app is blocked. Go to System Settings → Privacy & Security → **Open Anyway**. If macOS says the app is "damaged", run `xattr -dr com.apple.quarantine /Applications/Garbis.app`.
- Windows: SmartScreen → More info → **Run anyway**.

**Updates (from 0.1.2 on).** Once an app with the updater is installed, new versions come from the Garbis server, not GitHub:
```bash
git tag v0.1.3 && git push origin v0.1.3        # wait for the GitHub build to finish, then on mc-server:
garbis/server/tools/pull_release.sh v0.1.3       # once: sudo apt install gh && gh auth login
```
- **Windows** checks 30 s after launch and every 4 h, downloads quietly, and installs when Garbis quits. Tray → **Restart to update** does it now.
- **Mac** shows a "Garbis update" notice (and a tray item). Click it: the `.dmg` downloads and opens, then drag Garbis to Applications and reopen it. It can't install by itself without a paid Apple Developer ID.
- The files live in `garbis/server/data/updates/`, served at `http://mc-server:8765/updates/` with the same token as the app (Tailscale only).
- Server-only changes (brain, voice, hearing, vision) never need an app update: `sudo systemctl restart garbis`.

**Or build it yourself** on each machine:

You need Node 26 LTS (nodejs.org) on the machine. From a checkout of the repo:

| | Mac | Windows |
|---|---|---|
| Build | `cd garbis-v3/garbis/app && npm install && npm run dist:mac` | `cd garbis-v3\garbis\app && npm install && npm run dist:win` |
| Result | `garbis/app/dist/Garbis-0.1.0-arm64.dmg` (Apple Silicon; `-x64` on Intel): open it, drag Garbis to Applications | `garbis\app\dist\Garbis-Setup-0.1.0.exe`: run it |
| First launch | Built locally, so no download warning. If macOS still blocks it: right-click → Open | SmartScreen may warn ("unknown publisher"): More info → Run anyway |

The Mac build is ad-hoc signed (no Apple certificate), so macOS may ask for the mic and system-audio permissions again after a rebuild.

**First run:**
1. Click the **gear** (top right). Set **Address** to `ws://mc-server:8765/ws` (that's the default; it works at home and over Tailscale) and **Token** to the `GARBIS_TOKEN` from `server/.env`.
2. Allow the **microphone** when asked.
3. Mac: allow **System Audio Recording** (guests) and **Screen Recording** (screen vision) when asked. If one is blocked, its corner icon (speaker / eye) turns red and settings say where to allow it.
4. Use **headphones**. Echo cancellation is off by default because it swallowed "stop" while Garbis talked; turn it on only if you use speakers.

**Day to day:**
- **Closing the window doesn't quit Garbis.** He keeps listening from the tray / menu bar icon. Quit from its menu, or Cmd+Q on the Mac. "Start in the tray" is in the same menu.
- Corner controls: connection dot, **REGULAR/LOCKED IN** mode, mute mic, desktop audio (guests), transcript, settings.
- Voice: "hey garbis …", "garbis, stop", "garbis lock in" (locked in mode), "garbis lock out" (regular mode), "garbis clip that".
- **Two modes:** *Regular* (llama3.2: quick, funny, "beep boop", calls you Supreme Master Leader Sama, US voice) and *Locked in* (qwen3:4b: calm butler-like wit, calls you "sir", no robot sounds, deeper British voice). Locked in changes his tone, not what he can do: poems, jokes and silly requests still work. While switching, the window shows "Locking in…" / "Locking out…".
- Say "garbis" at the start or end to talk **to** him. If his name just comes up mid-sentence, he decides whether to chime in (a joke, or a question he can answer) and otherwise stays quiet; the transcript marks it **mentioned**.
- After he answers, keep talking without saying "garbis": you have 8 s to start your reply (12 s if he asked you something). Say "thanks" or "that's all" to end it. "garbis, forget everything" wipes his conversation memory.
- **Constant watch** (the monitor button, or "garbis, constant watch on"): he switches to locked in and keeps an eye on your game through screen vision, with a quick comment every 1–10 minutes, right away when you win or get eliminated, never in menus. "garbis, quiet" pauses him for 5 minutes. **Chatty mode** makes that about every 20 s; he turns it on himself in a long fight or when you say "garbis, I need help here", and off again once it's calm ("garbis, chill out" turns it off too).
- **Permanent memory:** "garbis, remember that my favorite game is Fortnite" (or "don't forget that ...") keeps it for good, across restarts. "garbis, forget that I play Valorant" reads the match back and forgets it after your "yes". Settings > Memory lists everything he remembers, with a delete button on each. Nothing wipes it all at once, on purpose.
- **Screen vision:** ask "garbis, what am I looking at?", "can you see my screen?", "garbis, is this game any good?". He says a quick "let me take a look…" line (different ones in regular and locked in mode), adds a "hmm, this appears to be…" if the answer is slow, then answers about your **main monitor** about 7 s after you asked. The eye icon (corner, settings, tray) turns it on or off. While it's on, the app sends a small screenshot every 5 s; the server keeps only the latest one, in memory, and only looks when you ask.
- **He works out when to look:** you don't need the exact phrases. "This" pointing at a thing ("is this skin rare?", "who made this?", "how do I fix this code?") and words like "my outfit", "rate this", "browser" or "going on here" make him look right away. In locked in mode, vaguer ones ("what's that guy doing?") get a quick (~0.9 s) check first. "This song", "this week" and "that was hilarious" don't trigger a look. Chat and clips work the same way: "garbis, what are the viewers up to?", "did anyone say anything?", "garbis, record that" / "save that moment" (these need "garbis"; "clip that" works on its own).
- **Internet search:** "garbis, who won the game last night?", "garbis, look up the price of bitcoin", "garbis, when does the new season come out?". He says "let me look that up…", searches (SearXNG on mc-server, about 3 s to the answer) and answers from the top results, or says he couldn't find it instead of making something up. In locked in mode, vaguer questions ("is he still the CEO?") get a quick check first. Guests can't make him search: he asks you "should I look that up?" and a plain yes or no decides.
- **Posting in chat:** "garbis, say hi to chat", "garbis, type something funny in the chat", "garbis, ask chat what I should play next", "garbis, type in chat gg everyone". With type / write / post / send and your own words ("type test in the chat") he posts exactly those words; when you describe it ("something funny") or use say / tell / ask, he writes it. He posts it as the bot account and just says "Done." (the message is in chat). Needs "garbis" every time, mic only (guests can't), goes through the word filter, no links, 200 characters max, one post per 5 s.
- **Stream title and game:** "garbis, change the title to Elden Ring blind run" sets exactly your words. "garbis, make the title something funny" means he writes it. "garbis, change the game to Elden Ring" fixes misheard names first ("gta five" → Grand Theft Auto V), then picks the Twitch category. "garbis, what's my title?" reads the title and game. Needs "garbis", mic only. Titles go through the word filter and lose links; 140 characters max. He says what he set, so you can hear if it's wrong.
- **Banning chatters:** he watches chat and flags slurs, hate, threats and spam right away, and while he's free the AI checks the rest one message at a time. He asks "Heads up, X is spamming. Should I ban them?" and you just say "yes" or "no" (no "garbis" needed for 15 s). Switches (need "garbis", mic only, remembered across restarts): "garbis, auto ban on / off" (on: slurs, hate, threats and obvious spam get banned without asking; what only the AI suspects is still asked), "garbis, read out loud mode off / on" (off: flags go quietly into the log). "garbis, read the ban log" asks about everyone waiting, "garbis, unban them" undoes the last ban. Mods, VIPs and you are never flagged. The bot account must be a mod in your channel.
- **Chat commands on/off:** "garbis, turn off chat commands" / "garbis, turn on chat commands" (mic only, needs "garbis"), or the chat bubble button / tray checkbox. Off: viewers' `@garbis` messages get no answer (in chat or out loud) and "what's chat saying" is refused. Posting to chat yourself, moderation and stream thank-yous keep working.
- Open on a second device: it takes over (the first shows **Use here**). Close it, and the first takes back over by itself.
- **His voice recognition:** "garbis, learn my voice", then talk for about 20 seconds. Do it once on each device you use (desktop app, phone, laptop): every mic sounds different. After that, commands (modes, clips, title, bans, chat posts...) only work in your voice. Friends: "garbis, learn Christy's voice" (she talks), "garbis, forget Christy's voice". "garbis, whose voice is this?" tells you who he thinks is talking and how sure he is. Someone else on your mic is "in the room" to him, not you.
- **"Are you hearing this?"** He keeps the last minute and a half of what's said around him (not to him) in memory only: your room, your phone's mic, a Discord call. "garbis, are you hearing this?", "is she right?", "back me up here", "garbis, look up if he's right" (searches it).
- **Modes that stack:** two new corner buttons (also in the tray and settings): **constant watch** (the monitor) and **chatty** (two bubbles). Any can be on with Regular or Locked in, and with each other. By voice: "garbis, constant watch on", "garbis, chatty mode off". Chatty shows a yellow dot when Garbis turned it on himself. They're switches only for now: the watching and the extra talking come in the next updates.
- **He decides (locked in):** anything you ask that no keyword catches, he checks first whether it needs a search, a look at your screen, or what he overheard (~0.2 s).

**Desktop audio fallback (Mac):** if system audio capture won't work, install [BlackHole](https://existential.audio/blackhole/) (2ch). Make a Multi-Output Device in Audio MIDI Setup (your speakers/headphones + BlackHole) and use it as the system output. Then pick **BlackHole 2ch** as the desktop audio **Source** in Garbis's settings.

## 2b. Use Garbis from a browser (phone, laptop)

No install: open **https://mc-server.tailc7ae2e.ts.net:10000** on any device signed in to Tailscale, tap **Tap to start Garbis**, allow the mic, and enter the token (`GARBIS_TOKEN` from `server/.env`) once. On a phone, Share → **Add to Home Screen** makes it open like an app. It takes over from the desktop app like any other device. Desktop audio and screen vision only work in the desktop app.

Setup on mc-server (once):
```bash
cd garbis/app && npm install && npm run build:web     # builds into server/static/web/
sudo tailscale serve --bg --https=10000 http://127.0.0.1:8765   # tailnet only; 443 is Memories, 8443 is Crafty
```
After changing anything in `garbis/app/src/renderer`, run `npm run build:web` again (no server restart needed).

## 3. Troubleshooting

| Problem | Check |
|---|---|
| Face is grey, "Can't reach the server" | `systemctl status garbis`; `curl mc-server:8765/health` from that machine; `tailscale ping mc-server` |
| "wrong token" | The app's token must match `GARBIS_TOKEN` in `server/.env` (restart the service after changing it) |
| Garbis says "My brain server isn't answering" | `systemctl status ollama`; `ollama ps` |
| Slow first answer after a long break | Normal: the model unloads after 60 min idle and takes a few seconds to load again |
| He mishears "garbis" | Add the mishearing to `MISHEARD_GARBIS` in `server/garbis_server/config.py` (see the transcript or the logs) |
| "stop" doesn't stop him | Headphones, and echo cancellation **off** (settings) |
| Logs | `journalctl -u garbis -f` (every heard phrase, the action, and a `[timing]` line per reply). What you said and what he answered, plus flags and bans: `server/logs/YYYY-MM-DD.log`, one file per day |
| He flagged someone who was fine | Say "no". For something he keeps getting wrong, tune `MOD_CONFIRM_PROMPT` in `config.py`; for a word that shouldn't count as severe, move it out of the slurs / hate / threats sections of the word list |
| Reset Garbis's memory | `sudo systemctl stop garbis`, delete `server/data/memory.json` (and `state.json` for the mode), start it again |

`/health` shows `ready`, `mode`, `model`, `stt_device` (`cuda`, or `cpu` if the GPU load failed), the active device, and the memory size.

---

## Development

### Server
```bash
cd garbis-v3/garbis/server
.venv/bin/python -m garbis_server        # in the foreground, instead of the service (stop the service first)
.venv/bin/python -m pytest -q            # tests
```
- **Browser test page (no app):** on the Mac, run `ssh -L 8765:localhost:8765 mc-server` and open `http://localhost:8765/test`. The mic only works on localhost or HTTPS, which is why it goes through the tunnel.
- **Smoke test with recorded speech:** `.venv/bin/python tools/talk.py ../bench/samples/short.wav`. Also try `--source desktop`, `--mode high`, or `--stop-after 1 ../bench/samples/long.wav ../bench/samples/stop.wav`.
- **Don't touch real memory while testing:** set `GARBIS_DATA_DIR=/tmp/garbis-test`.
- Whisper runs on the GPU in int8 and must load before Ollama loads a model; the server does this at startup. It loads from the local cache, so booting without internet is fine.

### App
On the server (type-check, tests, build; Electron can't show a window here):
```bash
cd garbis-v3/garbis/app
npm install
npm run typecheck && npm test && npm run build
```
Node comes from nvm (`~/.nvm`, Node 26 LTS). In a new shell, run `source ~/.nvm/nvm.sh` if `node` isn't found.

On the Mac or PC: `npm install && npm run dev`. Give each machine its own `node_modules`; never copy them between OSes.
- **Desktop audio under `npm run dev` on the Mac** usually doesn't work: macOS asks on behalf of Terminal/VS Code. Test it with the packaged app, or with BlackHole as the source.
- If `npm run dev` fails with "bad option", the terminal has `ELECTRON_RUN_AS_NODE=1` set. Run `env -u ELECTRON_RUN_AS_NODE npm run dev`.

**Headless check on the server** (no screen; a WAV file acts as the mic; saves a screenshot every second):
```bash
cd garbis-v3/garbis/app && npm run build
env -u ELECTRON_RUN_AS_NODE GARBIS_SCREENSHOT_DIR=/tmp/garbis-shots ./node_modules/electron/dist/electron \
  --ozone-platform=headless --ozone-override-screen-size=1440,900 --no-sandbox --disable-gpu \
  --use-fake-ui-for-media-stream --use-fake-device-for-media-stream \
  "--use-file-for-fake-audio-capture=../bench/samples/short.wav%noloop" .
```
- `GARBIS_SCREENSHOT_CLICK="2:Show transcript"` clicks the button with that title at screenshot 2 (also `Settings`).
- The screenshot hook only exists in unpackaged builds, and the tray is skipped when headless.
- `npx electron-builder --linux dir` builds a packaged copy in `dist/linux-unpacked/` to run the same way. That's the only way to test packaged-only paths here.

Icons are drawn by `garbis/app/scripts/make_icons.py` (needs Pillow). Rerun it after changing the look.
