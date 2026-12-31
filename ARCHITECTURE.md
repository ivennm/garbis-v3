# Garbis v3: Architecture

This describes how Garbis v3 works. The build order (`APP_PLAN.md`) and the background decisions and benchmarks (`../PLAN.md`) are local notes, not part of the repo.

Decided 2026-11-19.

---

## 1. The big picture

```
 Mac / Windows                                   Linux server (mc-server, GTX 1650 4 GB)
┌──────────────────────────────┐               ┌────────────────────────────────────────────┐
│ Garbis app (Electron + React)│   WebSocket   │ garbis-server (Python, FastAPI, one process)│
│                              │  ws://…:8765  │                                            │
│  mic ──► AudioWorklet 16 kHz ├──── 0x01 ────►│ VAD (mic) ─┐                               │
│  desktop loopback ──► 16 kHz ├──── 0x02 ────►│ VAD (desk) ┴► whisper ► Conversation       │
│                              │               │                  base.en      │  (turn logic)│
│  face · status · transcript ◄├── JSON ───────┤ state / heard / say / mode    ▼             │
│  player (Web Audio)         ◄├──── 0x10 ─────┤ edge-tts ◄── sentences ◄── Brain ──► Ollama │
│        └─ clip_started/ended ├──── JSON ────►│ RemotePlayer (waits for clip reports)  :11434│
└──────────────────────────────┘               │ Memory (data/memory.json)                   │
                                               └────────────────────────────────────────────┘
```

**The app is only the face, ears and mouth.** It captures audio, plays audio, and draws the face. Everything that decides anything runs on the server: speech detection, transcription, turn-taking, interruptions, the LLM, memory, TTS and commands. Changing Garbis's behavior never requires reinstalling the app.

**Only one app is active at a time.** The most recently connected app takes over. The others show "Garbis is active on <device>" and a "Use here" button.

---

## 2. Repository layout

```
garbis-v3/
├── ARCHITECTURE.md · README.md · .gitignore   (APP_PLAN.md: local only, git-ignored)
└── garbis/                     all the code
    ├── bench/                      step 0 benchmarks (done)
    ├── server/
    │   ├── requirements.txt · .env.example · garbis.service
    │   ├── garbis_server/
    │   │   ├── main.py             FastAPI app: startup order, /ws, /health, /test
    │   │   ├── config.py           every setting, personalities, MODES (+ .env)
    │   │   ├── protocol.py         message names, binary frame types, (de)serializers
    │   │   ├── session.py          SessionManager: one active connection, takeover
    │   │   ├── conversation.py     v2 turn engine, ported (see §6)
    │   │   ├── remote.py           RemotePlayer, RemoteUI: the app seen as a player and a face
    │   │   ├── vad.py              v2, unchanged
    │   │   ├── stt.py              faster-whisper on the GPU (int8), CPU fallback
    │   │   ├── brain.py            Ollama streaming, modes, cache-friendly prompts, re-priming
    │   │   ├── memory.py           chat-message memory, saved to disk
    │   │   ├── speech.py           SentenceSplitter + text cleanup for TTS (emoji, markdown, math)
    │   │   ├── tts.py              edge-tts → mp3 bytes
    │   │   ├── commands.py         "clip that", mode switching, moderation switches, title / game
    │   │   ├── moderation.py       watches chat for people to ban: checks, asking, auto ban (see §8b)
    │   │   ├── search.py           internet search through SearXNG: query, results, context (see §8c)
    │   │   └── transcript.py       daily conversation logs (logs/YYYY-MM-DD.log)
    │   ├── static/test.html        browser test page (mic in, voice out, no Electron)
    │   ├── static/web/             the app built for browsers (npm run build:web, git-ignored), served at /
    │   ├── data/                   memory.json, state.json, mod_flags.json (git-ignored)
    │   ├── logs/                   one file per day: what you said, his replies, flags and bans (git-ignored)
    │   └── tests/                  pytest
    └── app/
        ├── package.json · electron.vite.config.ts · electron-builder.yml · tsconfig*.json
        ├── resources/              icon.png / icon.icns / icon.ico, tray icons
        └── src/
            ├── main/               Electron main process
            │   ├── index.ts        window, tray, lifecycle, single-instance lock
            │   ├── desktopAudio.ts setDisplayMediaRequestHandler (loopback audio)
            │   ├── settings.ts     settings.json in userData
            │   └── permissions.ts  macOS mic / system-audio permission prompts
            ├── preload/index.ts    contextBridge: settings, app info, window controls
            ├── shared/types.ts     types shared by main, preload and renderer
            └── renderer/           React (index.html + src/)
                ├── App.tsx
                ├── components/     Face.tsx, StatusLine.tsx, ModeBadge.tsx, Transcript.tsx,
                │                   Settings.tsx, InactiveBanner.tsx
                ├── audio/          mic.ts, desktop.ts, pcm16k.worklet.ts, player.ts, levels.ts
                ├── net/            socket.ts (reconnecting WS), protocol.ts (mirrors protocol.py)
                └── state/store.ts  app state (zustand)
```

---

## 3. Server

### 3.1 Process and threads
A single `uvicorn` process with one asyncio loop:

| Work | Where it runs | Notes |
|---|---|---|
| WebSocket I/O, VAD, turn logic, Ollama streaming, edge-tts | asyncio loop | VAD costs under 1 ms per 32 ms frame |
| whisper | one-thread executor | Mic phrases get priority. Desktop phrases are skipped while whisper is busy (same as v2) |
| Saving memory and state to disk | `asyncio.to_thread` | Atomic write: temp file, then rename |

### 3.2 Startup order (matters because of GPU memory)
1. Load whisper `base.en` on the **GPU in int8** and transcribe 1 s of silence to warm it up. If the GPU load fails, fall back to the CPU (int8, 4 threads, about 0.6 s per phrase) and log a warning.
2. Load `data/memory.json` and `data/state.json`, which hold the last mode.
3. Warm up the current mode's model (`keep_alive: 60m`), then **re-prime** it: send the full prompt with `num_predict: 1` so Ollama caches it. If Ollama is down, the server starts anyway, and Garbis says his brain isn't answering until it's back.
4. Start accepting WebSocket connections. `/health` reports `ready` from here on.

Whisper must load before Ollama loads a model. Otherwise the 8B fallback can take all the video memory (PLAN.md §8).

### 3.3 Endpoints
| Path | Purpose |
|---|---|
| `GET /health` | `{ready, mode, model, stt_device, active_device, version}` |
| `WS /ws` | the app protocol (§5) |
| `GET /` · `/web/*` | the app in a browser (§3.7) |
| `GET /test` | browser test page (§3.6) |

The server binds to `0.0.0.0:8765`, which is only reachable on the LAN or over Tailscale and never port-forwarded. The `hello` message must carry `GARBIS_TOKEN` from the server's `.env`. It's a shared secret that stops anything else on the network from driving Garbis. If `GARBIS_TOKEN` is empty, any device on the network can connect, and the server logs a warning at startup.

### 3.4 Sessions (one active app)
`SessionManager` keeps every open connection, but only one is **active**:
- When a new app connects and sends `hello`, it becomes active. The previously active app gets `session {active: false, active_device}`.
- An inactive app can send `take_over` to become active again.
- Audio from inactive connections is dropped. Only the active app gets `state`, `heard`, `say`, audio and `mode` messages. Inactive apps get `session` updates only.
- If the active app disconnects, any running turn is cancelled and the state goes to idle. **The most recently connected remaining app becomes active by itself.** If no app is left, nobody is active until one connects. (Changed 2026-11-19: otherwise a lone app kept saying "active on another device".)

### 3.5 Remote proxies
v2's `conversation.py` talks to a `ui` and a `player`. v3 keeps that shape and puts the network behind it:

- **`RemoteUI.set_state(state, source)`** sends `state` to the active app.
- **`RemotePlayer`** replaces pygame. Its API:
  - `enqueue(turn_id, seq, text, mp3, on_start)` sends `say` and then the binary clip straight away, without waiting for the previous clip to finish. The app queues clips, so there's no network gap between sentences.
  - `on_start` fires when the app reports `clip_started` for that `(turn_id, seq)`. That's when the sentence counts as "said" for memory, same as v2.
  - `finish(turn_id)` sends `turn_end` and waits until the app reports `clip_ended` for the last clip.
  - `stop(turn_id)` sends `stop_audio`. Cancelling the turn task calls it.
  - `active` is true from the first `enqueue` until the last `clip_ended` or `stop`. `last_audio_end` keeps v2's meaning.
  - **Safety timeout:** if a `clip_ended` never arrives, the clip is treated as ended at its mp3 duration + 3 s. edge-tts mp3 is 48 kbit/s, so duration = bytes × 8 / 48000. A lost message can't freeze Garbis.

### 3.6 Browser test page
`static/test.html` is a single file with no build step. It does mic capture (same AudioWorklet idea as the app), plays clips, and shows state and transcript. It exists so the server can be built and tested before the Electron app.

### 3.7 The app in a browser (2026-12-10)
For the phone and laptop without installing anything. `app/vite.web.config.mts` builds the same React renderer with `src/renderer/web.html` → `src/web.tsx`, which puts a browser version of `window.garbis` in place (`src/web/bridge.ts`): settings in localStorage, the server is the page's own origin, no tray, updates, desktop audio or screen vision (those controls are hidden via `IS_WEB`). A "Tap to start" screen comes first because browsers keep audio suspended until a tap; every AudioContext is resumed on later taps too. Echo cancellation defaults to on (phone speakers). The token is asked for once (or given as `/#token=…`) and kept in the browser.

Browsers only allow the mic on HTTPS, so it is reached through `tailscale serve --https=10000` (tailnet only, never Funnel): `https://mc-server.tailc7ae2e.ts.net:10000`. Opening it makes that browser the active device, like any app.

Browsers only allow the mic on a **secure origin**. Open it through an SSH tunnel (`ssh -L 8765:localhost:8765 mc-server`, then `http://localhost:8765/test`) or through `tailscale serve` over HTTPS.

---

## 4. App

### 4.1 Stack
- **Electron + electron-vite + React + TypeScript**, with electron-builder for packaging. Exact versions are pinned when the project is created.
- **Development:** the code lives on the server (edited over SSH). Node is installed there for type-checking, unit tests and builds. **Electron itself runs on the Mac or the PC** (`npm run dev` in a checkout), because the server has no screen.

### 4.2 Processes
| Process | Does |
|---|---|
| **main** | One window (default 500×180, resizable, background `#1e1e2f`, native title bar) with three layouts: face, face + transcript, settings. **Closing it hides it; Garbis keeps listening.** Tray icon: status, show/hide, mode, mute mic, desktop audio, transcript, start in the tray, quit. Single-instance lock. Settings file. Desktop-audio request handler. macOS permission prompts. |
| **preload** | `window.garbis` = `{appInfo, getSettings, setSettings, setLayout, setTrayState, onTrayAction, onSettingsChanged}` through `contextBridge`. `contextIsolation: true`, `nodeIntegration: false`, `sandbox: true`. The renderer owns the socket and audio, so tray clicks are sent to it as actions, and it pushes the state the tray menu shows. |
| **renderer** | Everything else: WebSocket, audio capture and playback, face, settings screen, transcript. |

Set `backgroundThrottling: false` on the window. Garbis has to keep listening and talking while the window is minimized or hidden in the tray.

### 4.3 Audio in
**Mic:** `getUserMedia({audio: {deviceId, echoCancellation, noiseSuppression, autoGainControl, channelCount: 1}})` feeds an `AudioContext({sampleRate: 16000})`. Chromium resamples the input itself, then the `pcm16k` AudioWorklet runs:
- It collects 320 samples (20 ms), converts them to int16, and posts them to the renderer.
- The renderer sends each 20 ms block as binary frame `0x01`.
- Defaults: echo cancellation **off** (like v2; use headphones), noise suppression on, auto gain **off**. All three are settings. *Changed 2026-11-19:* in testing, Chromium's echo canceller swallowed "garbis, stop" while Garbis was talking (it suppresses your voice while the far end plays). With it off, the same phrase stopped him at once.

**Desktop:** the main process registers `session.setDisplayMediaRequestHandler`, which answers with the primary screen plus `audio: 'loopback'`. The renderer calls `getDisplayMedia({audio: true, video: true})`, stops the video track at once, and sends the audio through the same worklet as frame `0x02`. There's no picker or prompt each session.
- **Windows:** WASAPI loopback. Expected to work.
- **macOS:** since Electron 39, Chromium's **CoreAudio Tap** does loopback by default on macOS 14.2+ (the Mac is on 26), with no feature flags. It needs `NSAudioCaptureUsageDescription` in Info.plist and the System Audio Recording permission. If the permission is missing, the audio track arrives already "ended" and is silent, with no error; the app checks for that. Under `npm run dev`, macOS asks on behalf of Terminal or VS Code, which lack the key, so it only works reliably in the packaged app. This is the least proven part. **Fallback:** a "desktop audio device" setting that captures a BlackHole input with `getUserMedia` instead.

**Echo gating in the app:** the app knows exactly when it's playing Garbis's voice, so it **doesn't send desktop frames while a clip is playing or for `DESKTOP_TAIL_S` afterwards**. That keeps Garbis from hearing his own voice through loopback. The server keeps v2's mute rule as a backup.

**Mic mute** (tray, or a button on the window): the app stops sending `0x01`. The face shows a muted marker.

### 4.4 Audio out
`player.ts` uses its own `AudioContext` at the default rate, with an optional output device through `setSinkId`.
- **Queue per turn:** on each binary `0x10` clip it decodes the mp3 with `decodeAudioData` and plays clips in `seq` order, one after another.
- It sends `clip_started` when a clip actually begins and `clip_ended` when it finishes, with `interrupted: true` if it was cut.
- **`stop_audio {turn_id}`** stops the current source at once and drops queued clips for that turn. **`turn_end`** tells it no more clips are coming.
- There's a volume setting (gain node).

### 4.5 Face and window
- **The face matches v2** (see `../refrences/` for the screenshot): the same glyph faces drawn as **SVG**, so they stay sharp at any size, with the same colors and the same blink (30% chance every 3–6 s, 120 ms, in idle or speak).

| State | Face | Color | Status text |
|---|---|---|---|
| idle | `( ⚆ _ ⚆ )` | `#00ccff` | Idle |
| listen | `( ◉ ‿ ◉ )` | `#00ff99` | Listening (mic / desktop) |
| think | `( ◔ _ ◔ )` | `#ffff66` | Thinking... |
| speak | `( ⚆ _ ⚆ )` | `#00ccff` | Speaking |
| blink | `( ◕ ‿ ◕ )` | current color | |
| **new:** disconnected | `( - _ - )` | grey | Can't reach the server, retrying… |
| **new:** inactive | `( ⚆ _ ⚆ )` dimmed | grey | Active on <device> · **Use here** |
| **new:** switching mode | think face | `#ffff66` | Switching brains… |

- **Small extras that don't change the look:** a LOW/HIGH badge in a corner (click it to switch), a connection dot, and a mic-muted icon.
- **Transcript panel:** hidden by default. A toggle grows the window downward. It shows what was heard (source, text, and what Garbis did with it), what Garbis said, and the timing line per reply.
- **Settings screen:** server address, token, mic, desktop audio (on/off, plus a source: system audio or an input device such as BlackHole), output device, volume, the three mic processing switches, always on top (start in the tray comes in M4). There's also a desktop-audio toggle among the corner controls. Settings are stored as `settings.json` in Electron's `userData` folder.

### 4.6 Connection
- **`socket.ts`** reconnects with backoff (0.5 s, doubling up to 5 s). On each connect it sends `hello`. While offline it doesn't send audio and shows the disconnected face.
- **Default server address:** `ws://mc-server:8765/ws`, using the Tailscale MagicDNS name. That works on the LAN and away from home.

---

## 5. Protocol

**One WebSocket per app.** JSON messages are text frames shaped like `{"type": "...", ...}`. Audio uses binary frames that start with a 1-byte type.

### 5.1 Binary frames
| Type | Direction | Layout | Notes |
|---|---|---|---|
| `0x01` | app → server | `u8 type, int16 LE samples` | mic, 16 kHz mono, 320 samples (20 ms) per frame |
| `0x02` | app → server | same | desktop audio |
| `0x03` | app → server | `u8 type, u32 LE request_id, JPEG` | screenshot of the main monitor (768 px wide); `request_id` 0 = the regular one every 5 s |
| `0x10` | server → app | `u8 type, u32 LE turn_id, u16 LE seq, mp3 bytes` | one TTS clip (one sentence) |

Audio upstream is about 32 KB/s per source.

### 5.2 App → server
| Message | Fields | When |
|---|---|---|
| `hello` | `token, device_name, os, app_version, protocol: 1` | first message on every connection |
| `take_over` | | an inactive app clicks "Use here" |
| `set_mode` | `mode: "low" \| "high"` | badge click or tray menu |
| `clip_started` | `turn_id, seq` | a clip begins playing |
| `clip_ended` | `turn_id, seq, interrupted` | a clip finished or was cut |
| `mic_muted` | `muted` | so the server doesn't wait on a muted mic |
| `chat_off` | `off` | the chat button: no "what's chat saying" recaps, no answers to viewers' `@garbis` messages; sent on welcome and on every change |
| `set_switch` | `name: "constant_watch" \| "chatty", on` | a mode button (corner, tray, settings); the server answers every app with `switches` |
| `longterm_get` | | sent on `welcome`; the server answers with `longterm` |
| `longterm_delete` | `id` | Settings > Memory: forget one fact (the panel asks first); the server answers with `longterm` |
| `screen_unavailable` | `request_id, reason` | screen vision is off, or the capture failed (e.g. no macOS permission) |

### 5.3 Server → app
| Message | Fields | Notes |
|---|---|---|
| `welcome` | `server_version, protocol, mode, mode_status` | reply to a valid `hello` |
| `session` | `active, active_device` | sent on connect and whenever the active app changes |
| `state` | `state: idle\|listen\|think\|speak, source?` | drives the face |
| `heard` | `source, text, action` | `action`: `reply`, `ignored`, `stop`, `merged`, `command`, `followup`, `mentioned`, `ended` |
| `say` | `turn_id, seq, text` | sent just before the `0x10` clip with the same ids |
| `turn_end` | `turn_id` | no more clips for this turn |
| `stop_audio` | `turn_id` | cut playback now |
| `mode` | `mode, status: loading\|ready, model` | |
| `chat_off` | `off` | "garbis, turn off / on chat commands" flipped the chat switch: the app saves it and updates the button |
| `timing` | `turn_id, heard_s, first_text_s, first_audio_s, total_s` | first-audio time comes from `clip_started` |
| `error` | `code, message` | e.g. `bad_token` (then the server closes), `brain_down` |
| `switches` | `constant_watch, chatty, chatty_auto` | stackable modes (§8g), also inside `welcome`; `chatty_auto`: Garbis turned chatty on himself |
| `longterm` | `facts: [{id, kind, text, added, source}], max` | permanent memory (§8h), on `longterm_get` and on every change |
| `capture_screen` | `request_id` | send a fresh screenshot now (a screen question came in) |

`protocol` is a version number. The app shows "update the app" if the server's version is newer than it understands.

---

## 6. Conversation engine (ported from v2)

**This behavior doesn't change** (v2 `conversation.py`, CHANGELOG v2.2):
- **Wake word:** "garbis", with fuzzy fixes for mishearings plus "Garbies" / "Garby's".
- **Conversation mode / follow-up window (2026-12-08):** after he answers, you can keep talking from the mic with no wake word: 8 s (`FOLLOWUP_SECONDS`), 12 s if his reply ended with a question, 3 s after a fixed line like "Clip made!". Counted from when you *start* your next phrase, and every reply re-opens it, so a back-and-forth can run on. It only opens if Garbis actually said something. In the window, "thanks" / "nothing" / "that's all" (`CONVO_END_PHRASES`, also with "garbis") close it with no reply (action `ended`), and a bare reaction ("haha", "epic", "oh my god", `REACTION_WORDS`) is ignored unless he just asked a question.
- **Reply length cap:** spoken replies are cut off in code after 2 sentences (`REPLY_MAX_SENTENCES`), 3 for searches / chat recaps, 10 when you ask for a story, explanation, steps... (`LONG_ASKS`, and follow-ups to a story stay long; those get `LONG_REMINDER` instead of `BRIEF_REMINDER`). A repeated sentence ends the reply (stuck loops), and tacked-on filler ("Thanks. Got it.", `FILLER_PIECES`) is dropped. The per-turn reminder is ~10 tokens (each uncached token costs ~6.5 ms on the GTX 1650; the old ~60-token reminders were 0.35 s of every first word). Every request sends `num_gpu: 99` (`OLLAMA_NUM_GPU`): Ollama 0.40 otherwise put 14% of qwen3:4b-instruct on the CPU with 1.4 GB of VRAM free. `bench/model_bench.py` compares talking models on first-word time, length, padding, refusals and stories. The Ollama stream is closed at the cap, so generation stops too.
- **In a conversation** (follow-up window open), "garbis" anywhere counts as talking to him, so does "garbis, ...?" any time, and the "let him decide" check is skipped (it turned "why is that a problem?" into looks). Locked in keeps "sir" in at most one reply in `SIR_EVERY_TURNS`.
- **Addressed vs. mentioned (v3, 2026-11-20):** "garbis" in the first 3 or last 2 words (or in a short phrase) means you're talking *to* him, so he answers. "garbis" mid-sentence means he was mentioned in passing: a quick YES/NO check with the same prompt prefix (so the cache holds, about 0.2 s) decides whether to chime in (funny, or a question he can answer). On NO he stays silent: no thinking face, no memory, no follow-up window. The `heard` action is `mentioned`. Low mode uses a rubric prompt; high mode a stricter one (qwen was too eager with the rubric).
- **Stop phrases** cut Garbis off. **Anything else said while he talks is ignored.**
- **Merging:** "garbis" … "what's 5+5" becomes one question if he hasn't started speaking yet.
- **Desktop audio** always needs the wake word and never interrupts Garbis.
- **One turn is one cancellable task** with three workers: brain → TTS (up to 2 sentences ahead) → player. Cancelling the turn closes the Ollama stream, drops TTS work and sends `stop_audio`.

**What changes in v3:**
| Area | v2 | v3 |
|---|---|---|
| Player | pygame `play()` blocks per clip | `RemotePlayer.enqueue()` per clip, then `finish()` (§3.5) |
| UI | tkinter queue | `RemoteUI` → `state` messages |
| Prompt | personality + `str(memory dict)` in the system prompt | one fixed system prompt + memory as chat messages (§7) |
| Model | one model | `low` / `high` modes (§8) |
| Text → TTS | basic emoji/markdown strip | plus spoken math and symbols (§9) |
| Logging | `print` | `logging`, same `[timing]` line |
| New | | `heard.action` and `timing` messages for the transcript panel |
| Wake word | anywhere in the phrase | addressed → answer; mentioned mid-sentence → he decides whether to chime in |
| Text → TTS | | roleplay actions like `*whirs and beeps*` are dropped, not read out |
| Screen vision | none | §8a |
| Hearing "garbis" | junk filter + mishearing list | plus any 5–8 letter "garb…" word, and whisper is primed with `initial_prompt` "Talking to Garbis the robot." (weak-mic test: name kept 4/4 instead of 0/4, no false wake-ups) |

---

## 7. Prompt and memory

Ollama can reuse its cache only if **the start of the prompt doesn't change** between turns (measured in PLAN.md §5: 0.3 s vs 2.4 s to first word).

**One system prompt for both sources.** v2 switched personalities between mic and desktop, which would throw away the cache every time a guest spoke. v3 uses one system prompt per mode:

```
[Garbis base personality: the shared parts of PERSONALITY_MIC / _DESKTOP]
Messages starting with "[guest]" come from desktop audio: someone else (a video, stream, call or game).
Treat them as a guest and be politely playful. All other messages are your owner,
Supreme Master Leader Sama, talking through the microphone.
[mode suffix]
```

The "make up a number" sentence is **only in low mode** (PLAN.md §5).

**Memory is chat messages:** `[system, user, assistant, user, assistant, …, new user]`.
- Desktop questions are stored as `"[guest] …"`.
- An interrupted reply is stored as what was actually said, plus ` ... [you got interrupted here]`, same as v2.
- **The list is only ever appended to.** When it goes over `MEMORY_SIZE` exchanges (20), or `MEMORY_MAX_CHARS` (6000, so a few long stories can't push the system prompt out of the 4096-token context), the oldest are dropped in one go (half the exchanges, or down to `MEMORY_KEEP_CHARS`), and the cache is re-primed in the background as soon as Garbis is idle.
- **Saved to `data/memory.json`** after every turn, and reloaded and re-primed at startup.
- **Memory is shared across modes.** A mode switch rebuilds the system prompt, which is a cache miss anyway because the model changes.
- **Permanent memory** (§8h) is a block at the end of the system prompt. It changes rarely; a change re-primes the cache once, like an eviction.

---

## 8. Modes and models

| Mode | Model | `num_ctx` | Temperature | `num_predict` | Notes |
|---|---|---|---|---|---|
| low | `llama3.2` (the 3B) | 4096 | 0.9 | 250 | keeps "make up a number" |
| high | `qwen3:4b-instruct` | 4096 | 0.5 | 400 | high-mode suffix (accuracy, spoken style, one step of working for math) |

- **Every request uses `think: false` and `keep_alive: 60m`.** Only instruct builds are allowed (PLAN.md §5).
- **Switching** happens from the badge, the tray, or the mic only ("garbis think hard" / "garbis high mode" for high, "garbis chill" / "garbis low mode" for low):
  1. Send `mode {status: loading}` and say "switching brains, beep boop".
  2. Load the new model with an empty request. `brain.only_loaded` unloads the old one first (2026-12-10: unless both fit under `VRAM_BUDGET_GB`, e.g. locked in + vision on the RTX 3060, which then stay loaded together), and the swap takes 2–5 s.
  3. Re-prime memory with the new system prompt, then send `mode {status: ready}`.
  4. Save the mode to `data/state.json`.
- **A question asked during the switch** just waits for the model to finish loading. Nothing else is needed.

---

## 8a. Screen vision (added 2026-11-20)

- **Always watching, looking on demand.** With screen vision on (default; the eye icon in the corner, settings, the tray), the app sends a 768 px JPEG of the **main monitor** every 5 s. The server keeps only the latest one, in RAM, never on disk, and drops it when the active device changes.
- **Screen questions** (`SCREEN_PHRASES`: "screen", "look at", "what am I looking at", "this game", …) when addressed or in the follow-up window:
  1. The `heard` action is `look`.
  2. Garbis says **"Ooh, let me look, beep boop."** right away.
  3. The server asks for a fresh shot (`capture_screen`; waits 2 s, then falls back to the latest one if under 30 s old).
  4. **qwen3.5:2b** (qwen3-vl:2b-instruct until 2026-12-08: ~15 s a look on Ollama 0.40, vs 5.1 s) answers with its own short prompt and no memory. The answer still goes into memory.
  5. Once Garbis is idle, the mode's model reloads and re-primes in the background.
- **Measured (GTX 1650):** the look line plays about 0.3 s after you stop talking, and the answer comes about 7–8 s after (model swap + reading the image). The next normal answer is back to about 1.4 s.
- **Why not a vision model all the time:** as the everyday low-mode model, qwen3-vl:2b parroted its memory, joked worse and chimed in wrongly (5/8), and a screenshot on every reply added about 4 s per answer. qwen3-vl:4b came back empty (thinking model), qwen2.5vl:3b timed out, and moondream was vague.
- **When he can't look,** the line matches the reason: screen vision off, the macOS Screen Recording permission missing, or the capture failed.

## 8b. Chat moderation (added 2026-11-23)

Every chat message (the word filter's hidden ones too) goes to `Moderator.on_chat` through `ChatReader.on_any`. The broadcaster, mods, VIPs and staff (from the message's badges) are skipped.

- **Sure** (right away): a word from the **severe** sections of the word list (slurs, hate, self-harm / threats; `MOD_SEVERE_SECTIONS`), a viewer-bot ad (`MOD_SPAM_PHRASES`, exact bot wording only), the same message 4 times in 60 s (12+ characters), or 3 messages with links in 60 s.
- **Suspected** (AI): while Garbis is free (no turn, you're not talking), each other message of 3+ words, with a link, or with a mild word gets a YES/NO + reason question (`MOD_CONFIRM_PROMPT`). It uses the same prefix as a real turn, so the prompt cache holds. It runs one message at a time and stops as soon as you talk.
- **Two switches** in `state.json`: **auto ban** (off by default) bans sure cases on its own. Suspected ones are always asked: the small model alone never bans anyone. **Read out loud** (on by default) asks right away ("Heads up, X is spamming. Should I ban them?"). A short yes/no in the next 15 s counts without "garbis", and stream-event thank-yous wait until it's answered. With it off, flags wait in `data/mod_flags.json` until "garbis, read the ban log".
- **Bans** are permanent Helix bans as the bot (`moderator:manage:banned_users`); "garbis, unban them" undoes the last one. Everything is also written to the day's log in `logs/`.
- **Measured (qwen3:4b, GTX 1650):** about 1 s per checked message. 34/34 right on the test set: threats, spam links, sexual and hate caught; "pog", "you suck at this lol" and "worst stream ever" left alone. Asking about a numbered list of messages at once was faster but picked near-random numbers, so it was dropped. Regular mode (llama3.2) is untested.

## 8c. Internet search (added 2026-11-26)

- **SearXNG** runs in Docker on mc-server (`server/searxng/`: compose file, settings, and a gitignored `.env` with its secret key), on `127.0.0.1:8888` only, with JSON output on. The server asks `GET /search?q=…&format=json` through `search.Searcher` (httpx, 3 s timeout).
- **When he searches (mic):** `SEARCH_PHRASES` ("look up", "search", "google", "weather", "score", "news", "price of", "who won", "release date", "come out", …) search right away in both modes, checked before the screen phrases. In locked in, anything else can still become a search through the "let him decide" check (§8f). Regular mode has no check.
- **Guests** (desktop audio) never search on their own. A guest question with a search phrase makes him ask "should I look that up?". A short yes/no from the mic in the next 15 s counts without "garbis". Yes: he searches and answers it as the guest's question. No: "Okay, skipping that one.", and he doesn't answer from memory either.
- **The turn:** a filler line (`SEARCH_LINES`) plays while it searches. `search_query()` strips the wake word and lead-ins ("can you look up …") and turns "this year" into the year. The top 3 results (answers and infoboxes first, 160 characters each, word-filtered, no links) and today's date go in as that turn's context (`SEARCH_CONTEXT`), so memory and the prompt cache are untouched. He's told to answer only from them and to say when they don't have it, which overrides regular mode's "make up a number". If the search fails or finds nothing, he says so without calling the model.
- **Measured (qwen3:4b, GTX 1650, 2026-11-26):** the search takes ~0.75 s. Reading the results costs ~1.5 s more prompt time (~6.5 ms per token on this GPU, which is why the context is kept short), so the first answer sentence comes ~3 s after you stop talking, with the filler line playing meanwhile. The SEARCH / CHAT check of the time: 27/28 with none searched wrongly, ~0.8 s (replaced by §8f on 2026-12-10). YES/NO wordings leaned hard to NO (10–13/20). Regular mode's answers from results are untested.

## 8d. Who's talking (added 2026-12-10)

- **`voices.py`:** TitaNet-small (NeMo, ONNX) through `sherpa-onnx` on the CPU, ~20 ms a phrase, run alongside whisper so it adds no wait. `tools/get_voice_model.sh` puts the 40 MB model in `data/models/`; voiceprints are in `data/voices.json`. With no model, or before my voice is learned, everything works as before.
- **Learning:** "garbis, learn my voice" / "garbis, learn Christy's voice" / "this is Sam, remember his voice": Garbis asks for ~20 s of talking (`VOICE_LEARN_S`); while learning, every mic phrase goes to it and nothing else (his own voice is skipped). "stop" cancels; it gives up after 90 s. Learning again on another device **adds** a voiceprint (each mic sounds different); a phrase is scored against all of them. "forget Sam's voice" removes one. "garbis, whose voice is this?" says who it thinks and the score (to tune the thresholds on real audio).
- **Scores** (cosine): `VOICE_MATCH` 0.40 = that person; under `VOICE_NOT_OWNER` 0.25 on a phrase of at least `VOICE_MIN_S` 1 s = sure it isn't me. Shorter or in between = unsure, which counts as me, so "garbis stop" always works. LibriSpeech dev-clean (20 speakers, 20 s enrolment): 0.9% equal error at 1 s phrases, 0% at 2 s; through the real class, me never refused, friend and stranger refused 8/8 at 1.5 s. Clean audiobook speech: room mics, phones and Discord will score lower.
- **Commands only in my voice** (`OWNER_ONLY_COMMANDS`): once my voice is learned, everything `commands.match()` finds (modes, clips, title, bans, chat posts, voice learning...) is refused for a voice that's surely not mine or that matches someone else, and for desktop audio. Said to him while he's free: "Only my owner can do that." Yes/no answers (bans, guest searches) only count from me. Anyone can still stop him and ask questions.
- **People in the room:** someone else on my mic is sent to the brain as `[in the room: Christy] …` (or `[in the room] …` when unknown), and the system prompt says that's not me. Memory keeps the tag; the daily log and the app's transcript show the name.

## 8e. Overheard (added 2026-12-10)

- **`overheard.py`:** every phrase whisper writes down that isn't for Garbis (`ignored`), from the mic and desktop audio, stays in RAM for `OVERHEARD_REMEMBER_S` (10 min, 150 lines), labelled "Me", "Christy (in the room)", "Someone else in the room", "On the call / desktop audio", or "Near my mic" without voices. So do mentions he decided not to answer, and his own callouts and watch comments ("You (Garbis), out loud": they aren't in memory). An ask about it ("are you hearing this?") gets the last `OVERHEARD_KEEP_S` (90 s). A normal message that refers back gets the lines it means in front of it, for that turn only (`overheard.relevant`, `REFERENCE_ASIDE`): "what was I saying earlier?" gets the last 8, "is that true?" the last few from the past minute, and any line sharing a word with the message ("sushi") comes along. Nothing matches: nothing is added. Never on disk; cleared when the active device changes and by "forget everything".
- **Asks:** `HEARD_PHRASES` ("are you hearing this", "did you hear that", "is she right", "is he lying", "back me up", "fact check", …; not "can you hear me") go first, before search and screen. The lines go in as that turn's context (`OVERHEARD_PROMPT`: react like a friend who heard it too). With a search word too ("look up if she's right", `HEARD_SEARCH_WORDS`), the brain writes a 3–8 word query from the lines (`HEARD_QUERY_PROMPT`, ~0.5 s), then answers from the results and the lines (`HEARD_SEARCH_CONTEXT`). Nothing overheard lately: "I didn't catch anything just now."
- **Logs:** asks are tagged `[heard]`, `[heard + search]`, `[heard (decided)]` (the check picked it, so the wording belongs in `HEARD_PHRASES`) and `[heard (nothing)]`.
- **Measured (qwen3:4b-instruct, RTX 3060):** an answer from overheard lines starts ~0.5 s after the ask; it corrected "the Great Wall is visible from space" and named the friend it was answering.

## 8f. Let him decide (added 2026-12-10)

- Everything said to him from the mic that no keyword caught, and that's more than a greeting, gets one check (`DECIDE_ROUTE_PROMPT`, same prefix as a real turn): ANSWER, SEARCH, LOOK or HEARD. It replaces the LOOK / ANSWER check (`ROUTE_HINTS`) and the SEARCH / CHAT check (`SEARCH_HINTS`), which only ran on hint words because each cost ~1 s on the GTX 1650; on the RTX 3060 it's ~0.16 s. Skipped mid-conversation, like before. Locked in only (`"route"` per mode); regular mode (llama3.1:8b) is untested.
- HEARD is always offered and counts as ANSWER when nothing was overheard: without it the model sent "garbis clipped that" to LOOK.
- **`bench/route_bench.py`** (42 phrases, mostly from the logs; keywords first like the real path): 40/42 with something overheard, 30/32 without, 1 wrong non-ANSWER each ("i'm watching you, garbis" → LOOK). An example list per option scored 34/42 with 6 wrong.

## 8g. Stackable modes (added 2026-12-10)

- The brain is one mode at a time (regular / locked in: different models). On top of it, **switches** that stack with anything: `constant_watch` and `chatty` (`config.SWITCHES`). What they do comes in later phases of the big update (local `BIG_UPDATE_PLAN.md`); for now they're state you can flip and see.
- **Garbis's own state**, not per device: `Garbis.switches`, saved in `state.json` (`switches`), sent in `welcome` and as `switches` to every app on each change. Buttons: corner controls (monitor = constant watch, two bubbles = chatty, with a yellow dot when Garbis turned it on himself), tray checkboxes, a Modes section in settings (instant, not Apply).
- **By voice:** "garbis, constant watch on/off", "garbis, chatty mode (on/off)" (`SWITCH_PHRASES`; mic, "garbis", my voice), with a short spoken line. Buttons are silent.
- **Auto (chatty):** `set_switch(..., by="auto")` turns it on/off without a word; after I flip it myself he leaves it alone for `CHATTY_MANUAL_HOLD_S` (10 min).
- Constant watch turns screen vision on in the desktop app if it was off, and switches the brain to locked in (`WATCH_MODE`; its model and the vision model fit together on the 3060). Turning it off goes back to the mode it took over from; locking out while it's on turns it off ("Constant watch needs locked in").

## 8i. Constant watch and chatty, phase 6-7 (added 2026-12-10)

- `watch.py` `Watcher` runs in the background (main.py). With constant watch on, an app connected, locked in and a screenshot under `SCENE_MAX_AGE_S` old, every `SCENE_EVERY_S` (15 s; 10 s in chatty) it shrinks the latest screenshot to 1280 px (Pillow) and asks the vision model (`brain.scene`, `SCENE_PROMPT`, ~1.2 s) for `STATE | what's happening`: MENU, PLAYING, FIGHT, WIN, DEAD or OTHER. Only when `brain.vision_fits()`, so a look never unloads the talking model.
- **Comments** (`Garbis.watch_comment`: an event turn, not remembered, no follow-up window, logged as `callout`, max 2 sentences, through the talking model with `WATCH_COMMENT_PROMPT`):
  - **Events** skip the cooldown: going from PLAYING/FIGHT to WIN or DEAD (`WATCH_EVENT_PROMPTS`). They wait at most `WATCH_EVENT_WAIT_S` for a quiet moment, then they're stale.
  - **Filler** waits `FILLER_MIN_S`–`FILLER_MAX_S` (1–10 min, random) or `FILLER_CHATTY_S` (20 s) in chatty. A fight that just ended brings the next one closer. Never on MENU/OTHER.
  - Never while I talk, while he talks, inside a follow-up window, while a yes/no is pending or a voice is being learned.
- **Quiet**: "garbis, quiet" / "garbis, shh" / "garbis stop" while watching (`commands.watch_quiet`), or stopping a comment, pauses comments for `WATCH_QUIET_S` (5 min). Watch stays on.
- **Chatty by himself**: `CHATTY_FIGHT_LOOKS` (3) FIGHT looks in a row turn it on (`by="auto"`, silent, not within 10 min of my own off). "garbis, I need help here" (`CHATTY_HELP_PHRASES`) turns it on even then (`by="help"`) and he answers the question. Either kind goes off by itself after `CHATTY_CALM_S` (3 min) without a fight or a help ask. "garbis, chill out" (`CHATTY_CALM_PHRASES`) turns it off like the switch. Chatty also makes follow-up windows 1.5× longer.
- Not yet: the Fortnite HUD reader (health, shield, heals, storm: phases 3/5) and teammates (phase 8).

## 8h. Permanent memory (added 2026-12-10)

- `longterm.py`: `data/longterm.json`, short facts `{id, kind (person|game|preference|note), text, added, source (me|voice|twitch)}`, written as me ("My favorite game is Fortnite"). Max `LONGTERM_MAX_FACTS` (40); full means new ones are refused, never pushed out.
- `Brain.system_prompt()` adds them to the mode's system prompt (and to the vision prompt) as `LONGTERM_PROMPT`. Every change posts `longterm` and calls `on_memory_changed(True)` → re-prime when idle.
- **Remember** (`lt_remember`: "garbis, remember that ...", "don't forget that ...", "add that to your memory"; mic, "garbis", my voice): `brain.longterm_fact()` (JSON, ~0.4 s on qwen3:4b) writes one fact with a kind; "that" can mean what we just said, since it sees the conversation. He says it back with I/my swapped (`spoken_fact`).
- **Forget** (`lt_forget`: "garbis, forget that I play Valorant", "remove Christy from your memory"): `brain.longterm_match()` picks fact numbers from a numbered list (JSON, ~0.2 s; 8/8 on the test set where "numbers or NONE" was 3/8). He reads them back, "Forget this: ...?", and only my yes within `LONGTERM_ANSWER_S` removes them. Over `LONGTERM_FORGET_MAX` (3) matches: "be more specific". "forget it" / "forget about it" are not commands.
- **Never everything**: "forget everything" / "clear your memory" stay short-term only (`FORGET_LINE` says permanent memory is kept). No voice command or button wipes it all.
- **Facts he adds himself** (quietly, never when full): learning a friend's voice (`LONGTERM_VOICE_FACT`, removed again by "forget Christy's voice") and setting the Twitch game (`LONGTERM_GAME_FACT`).
- **App**: Settings > Memory lists them; Delete → Forget it / Keep, one at a time.

## 8j. Reminders (added 2026-12-19)

`reminders.py`: "garbis, in 5 minutes remind me to drink water" -> "Okay, I'll remind you in 5 minutes.", then
"Reminder: drink water." Plain parsing (no model) of the raw text, since `commands._phrase()` drops digits: "in N
seconds/minutes/hours", "in an hour", "in half an hour", "at 10:30 pm" (no am/pm: the next one). "my" becomes "your".
"What are my reminders?", "cancel that reminder" (the last one set), "cancel all my reminders". From the mic, with
"garbis", owner-only like the other commands; checked first in `commands.match()`, so "remind me to clip that" isn't
a clip. Saved in `data/reminders.json`; one that came due while the server was off is still said up to
`REMINDER_LATE_MAX_S` late. Said at a free moment (not over me, not over his answer); after `REMINDER_WAIT_S` only his
own answer is waited for. No app connected: it waits for one.

## 8k. Dynamic commands (added 2026-12-20)

`tasks.py`: standing orders in my own words. "garbis, every time you hear 'what the dog doing', say woof woof" /
"when Kristi talks, tell her I'm gonna pee" / "every time someone says gg, roast them" / "in 5 seconds say something
funny". A few cue words spot one (`tasks.command`, no model); `brain.parse_task` turns the sentence into JSON
(trigger phrase / person / time, exact `say` words or a `do` instruction, repeat) with its own short prompt
(`TASK_PARSE_PROMPT`, ~0.7 s), and he says back what he understood. If it doesn't read as an order he just answers it.

- **Phrase** triggers match anything heard (mic or call), fuzzily for 2+ words (`TASK_PHRASE_MATCH`: whisper wrote
  "what's a dog doing"). A match takes the phrase: no reply, no routing. Echo guard: his own "bro" right after
  "say bro" doesn't set it off again.
- **Person** triggers fire on their voiceprint (`voices.py`) or when I say "Kristi's back". Unknown voice: he says how
  to teach it. Cooldown `TASK_PERSON_COOLDOWN_S` for "every time".
- **Time** goes into `reminders.py` (a reminder with `say`/`do`); so does "remind me to do X".
- `say` plays at once (fixed line); `do` is an event turn with `TASK_DO_PROMPT`: a new line every time, not remembered.
- "what are your commands", "stop the woof woof one" (by words, else the last), "clear all your commands".
  Saved in `data/tasks.json`.

## 8l. OBS (added 2026-12-28)

`obs.py`, `CONTROL_PLAN.md` step 1. The server connects to OBS's own WebSocket server (obs-websocket 5, port 4455) on
the streaming PC; set `OBS_HOST` / `OBS_PASSWORD` in `server/.env`. No app involved. OBS closed: it retries every 15 s
and nothing else changes. `/health` has `obs`: true / false / null (not set up).

- **Scenes by voice** (mine only, with "garbis"): "switch to BRB", "go back to the last scene", "what scene am I on?",
  "what scenes do I have?". No model: `parse()` spots it, `find()` matches the name to OBS's own list, read again for
  every command. Without the word "scene" / "OBS" the name must really be one of the scenes. Two fit: "Which one?", and
  the answer needs no "garbis".
- **Start / end the stream:** "start the stream", "go live", "end the stream". Needs surely my voice, then he asks
  ("Go live on stream starting?", and says so if my mic is muted) and only a plain "yes" within 12 s does it. My
  starting scene goes up before going live; when ending, my "stream over" scene shows for 10 s first, and "garbis,
  wait" calls it off (`OBS_START_SCENES` / `OBS_END_SCENES`; none like that: the scene stays as it is). OBS accepts
  the request before Twitch answers, so he says "we're live" only once OBS reports it (15 s at most).
- **Muted-mic warning** (`MicGuard`): live, every mic in OBS muted, and 6 s of my talk within a minute that wasn't for
  him. Once per mute (again after 10 min). Never on a BRB / starting / ending scene. The mic is every microphone
  source in OBS (one open is enough) unless `OBS_MIC_INPUT` names one.

## 8m. Ready before the first question (added 2026-12-28)

`ready.py` checks Ollama every 5 s until the talking model is loaded, then every 30 s. The brain PC coming on, or an app
opening, loads the model and the prompt at once; with an app open he then says "I'm online" (pre-written, not in memory).

## 8n. PC control (added 2026-12-28)

`pc.py` + the app's `main/pc.ts` and `main/soundpad.ts`, `CONTROL_PLAN.md` step 2. Windows app only (0.1.10 on), and off
until "Let Garbis control this PC" is turned on in its tray menu or settings. `/health` has `pc`: true when it can be used.

- **Protocol:** the app sends `pc_status` (allowed, Start menu apps, Soundpad sounds; on connecting, then once a minute
  if it changed). The server sends `pc_action` `{id, action, args}` and gets `pc_result` `{id, ok, reason}`. These work
  from a connected app that isn't the active one too, so I can ask from my phone.
- **Actions:** `open_app`, `open_url` (https only), `media` (pause, play, next, previous, volume up/down), `sound`,
  `stop_sound`, `status`. None for raw commands, typing, clicking or files. The app checks the switch and looks up every
  app and sound itself; terminals, system tools, uninstallers and password managers are never on the list. No fake key
  presses (anti-cheat): Windows media sessions, a volume message to the taskbar, Soundpad's named pipe.
- **Spotting a request:** `parse()`, no model, against the real lists. Looser wording ("get me some music on my pc")
  goes to the talking model (`Brain.pc_request`, ~0.25 s), which can only pick a known action; code checks its answer,
  and "none" means he answers normally.
- **Videos:** SearXNG's YouTube engine; the first result is opened after pausing what's playing. "Not that one" within
  3 min: the next result.
- **New tab:** a Google page in the default browser; starting Chrome itself can show its profile picker.
- **Sounds:** a name he doesn't know refreshes the list first (sounds get renamed). Played on the speakers and the mic (Soundpad does both), with no words. Until it ends (20 s at most) he
  ignores everything he hears except "stop" (which also stops the sound) and "garbis ..." surely from me.
- **Who:** my learned voice, positively matched; "maybe you" isn't enough here. Never the call, chat or guests.

## 8o. My camera (added 2026-12-28)

- `camera.py`: "garbis, watch my camera" / "stop watching my camera" flips the `camera` switch (off by default, saved, only my voice; no app button yet). Needs OBS (§8l) and `tools/get_face_model.sh`.
- **The picture** comes from OBS (`GetSourceScreenshot` of the webcam source, 960 px, once a second), so the app needs nothing new. `OBS_CAMERA`, else the video device with "cam" in its name. Not in the scene that's up: he sees nothing. RAM only, never saved.
- **The mood** is MediaPipe Face Landmarker on mc-server's CPU (~20-60 ms) + `Mood`, plain rules over time: eyes shut 5 s, a 2 s yawn (two in 10 min = sleepy), eyes under 75% of my own normal for 90 s, laughing, frowning. Head tilted down (keyboard, phone), talking and blinks don't count. He needs about 2 minutes of my face to know my normal.
- **Comments** go through `Watcher.comment`: a lull, "garbis, quiet", not remembered. At most one per 3 min; sleepy once per 20 min.
- **Questions** ("how do I look?", "what am I doing on camera?"): one look by the vision model + the mood, answered by the talking model. In regular mode only the mood (the vision model doesn't fit next to it).

## 8p. Second graphics card (added 2026-12-29)

Off unless `GARBIS_SIDE_OLLAMA_HOST` is set. The main card keeps talking and the voice; a second Ollama pinned to the
other card (`server/ollama-side.service`) takes the jobs in `GARBIS_SIDE_JOBS`:

- `vision`: scene looks, the League score. The talking model is never unloaded for them.
- `questions`: off by default. My questions about the screen. Without it the main card keeps its own copy of the vision
  model for them (`brain.keep_eyes`) while it fits next to the talking model and the voice is up; otherwise the second
  card answers. Measured 2026-12-30 with 3 frames: first words in 1.5 s on the 3060, 9.2 s on the 1660 Super.
- `viewers`: off by default. Replies in Twitch chat, with a short prompt and none of the memory (`SIDE_CHAT_SYSTEM`).
- `moderation`: off by default. Turn it on only if `tools/second_card_check.py` shows it judges as well as the main model.

Chat uses the vision model unless `GARBIS_SIDE_CHAT_MODEL` says otherwise, so one loaded copy does everything. If the
card fails, the main card does questions and chat until its models are loaded again (`brain.run_side`, every 30 s), and
background looks are skipped unless they fit there. Whisper: leave `GARBIS_STT_URL` empty and set `GARBIS_STT_GPU` to the card's id.

| Card | `.env` |
|---|---|
| 1660 Super (6 GB) | `vision` + whisper (`GARBIS_STT_GPU`). qwen3.5:2b there: 2.9 s a look (over the 1.5 s goal), 8 of 8 harmless messages called bannable, vague chat replies |
| 1650 (4 GB) | whisper only (`GARBIS_STT_GPU`), no second Ollama. qwen3.5:2b there: 4.5 s a look, 8 of 8 harmless messages called bannable, vague chat replies |

Since 2026-12-30 both cards are in mc-server: `server/ollama-main-gpu.conf` pins the main Ollama to the 3060,
`voice/garbis-voice.service` runs the voice there. `tools/setup_bench.py` compares ways to split the work.

## 9. Text for speech

`speech.py` runs on every chunk from the sentence splitter, before edge-tts:
- Strips emojis, markdown (`*_`#~`, list markers like `1.` and `-`) and extra whitespace (from v2).
- **Spoken symbols:** `≈` → "about", `=` → "equals", `+` → "plus", `×` or `*` between numbers → "times", `/` between numbers → "divided by", `%` → "percent", `$0.05` → "5 cents", `$1.10` → "1 dollar 10".
- A chunk with no letters or digits left is skipped.

The text in `say` is the spoken version, so the transcript shows what Garbis actually said.

---

## 10. Configuration

| Where | What |
|---|---|
| `server/garbis_server/config.py` | Everything about behavior: VAD timings, stop phrases, mishearings, voice, personalities, modes, memory size, port |
| `server/.env` (git-ignored; `.env.example` has placeholders) | `GARBIS_TOKEN`, `OLLAMA_HOST` (default `http://127.0.0.1:11434`), Twitch IDs and token |
| App `settings.json` (per device) | Server address, token, devices, volume, window options |

---

## 11. Security
- The server is reachable only over the LAN or Tailscale, never port-forwarded. Every connection needs the token.
- Secrets live only in `server/.env`, never in the app or in git. PLAN.md §9 lists the old secrets to rotate.
- **Electron hardening:** `contextIsolation`, no `nodeIntegration`, a narrow preload API, a CSP that only allows the app's own files plus `ws:`/`wss:` to the configured server, and `setWindowOpenHandler` denies new windows.

---

## 12. Decision log

| Date | Decision | Why |
|---|---|---|
| 2026-11-18 | Electron (not Tauri), brain on the server | Same Chromium audio stack on Mac and Windows; no reinstall for behavior changes |
| 2026-11-18 | VAD + whisper on the server | Reuses v2's code; raw audio is only about 64 KB/s |
| 2026-11-19 | whisper `base.en`, GPU, int8, loaded first | PLAN.md §7: fast, and leaves room for the LLM |
| 2026-11-19 | High mode = `qwen3:4b-instruct` | PLAN.md §7: 44 tok/s, fully on the GPU, accurate with the high-mode prompt |
| 2026-11-19 | One active app at a time, newest takes over | One conversation and one memory; no GPU contention |
| 2026-11-19 | Memory saved to disk, as chat messages | Survives restarts; cache-friendly |
| 2026-11-19 | One system prompt for mic and desktop, `[guest]` tag | Keeps Ollama's prompt cache when guests speak |
| 2026-11-19 | Clips sent ahead, app queues them | No network gap between sentences |
| 2026-11-19 | App gates desktop audio during playback | The app knows exact playback times; the server can only see them after network delay |
| 2026-11-19 | Code lives on the server; Electron runs on the Mac or PC from a checkout | The server has no screen; you SSH in to edit |
| 2026-11-23 | Daily conversation logs in `server/logs/` | One file per day of what you said and his replies, readable without journalctl |
| 2026-11-23 | Auto ban only for sure cases; AI suspicions are always asked | A 4B model misreads jokes; a wrong permanent ban costs a real viewer |
| 2026-11-23 | Game names go through the AI before the Twitch search | Twitch's search for whisper's "eldon ring" doesn't even list Elden Ring; the AI's fix got 14/14 (~0.5 s) |
| 2026-11-23 | AI checks one message at a time (YES/NO + reason) | The whole-list prompt flagged "pog" and missed a threat; per message was 34/34 |
| 2026-12-10 | Voices with TitaNet-small on the CPU; unsure counts as me | No PyTorch, ~20 ms, best of three on short phrases; a refused "garbis stop" is worse than a friend's clip |
| 2026-12-10 | Overheard lines in RAM only, 90 s | "Are you hearing this" needs the last minute, not a recording of the room |
| 2026-12-11 | Overheard kept 10 min (RAM), referenced lines go in per turn, memory 20 exchanges | "Is that true?" / "what was I saying earlier?" / arguing with a callout need what he heard; still never on disk |
| 2026-12-10 | One decide check on every question (locked in) | ~0.16 s on the RTX 3060, and one 4-way check misroutes less than two 2-way ones |
| 2026-12-19 | An app connecting loads the talking model if it unloaded (brain.wake) | After an hour with no app, keep_alive unloads it and the first "hey garbis" waited 7.7 s for the load |
| 2026-12-19 | F5 voice at 16 steps on the 3060 (VOICE_STEPS in D:\voice\start-voice.bat) | ~1.1 s a line instead of ~2 s, same TitaNet match to Ryan as 32 steps |
| 2026-12-19 | Short lines get at least 0.6 s of F5 time (VOICE_MIN_S, fix_duration; 1.0 s sounded slow and low) | F5 sizes a line by its text length against the reference: "I'm here." got 0.35 s and came out silent at any steps or precision |
| 2026-12-19 | Reminders parsed with regexes, not the model | Times have to be exact, and a command needs no model round trip; a sentence without a time makes him ask when instead of guessing |
| 2026-12-20 | Dynamic commands read by the talking model, spotted by cue words | Orders are worded differently every time; a regex can't read "tell her I'm gonna pee when you hear her voice", but cue words keep the model call off ordinary talk |
| 2026-12-20 | Constant watch on qwen3.5:2b (budget 5.6 GB) | 4b vision + talking model + F5 voice didn't fit the 3060: no scene looks (so no comments or callouts) since 12-14 |
| 2026-12-28 | `ready.py` keeps trying to load the model; "I'm online" is a fixed line said after it | The app connected while the brain PC booted, the only load tried failed, and the first reply took 17 s |
| 2026-12-28 | Our own small OBS client on `websockets`, not `simpleobsws` | Four message types are enough, and `websockets` was already installed |
| 2026-12-28 | League's score comes from three small boxes twice a second, and kills get ready-made lines | From full screenshots (one per 5 s), the model and a new voice clip, a kill was called 3-8 s late, sometimes with the score before it |
| 2026-12-28 | PC control is a fixed list of actions, enforced in the app, off by default | A misheard sentence or a wrong model answer can then only open a listed app or an https page, or play a sound |
| 2026-12-28 | Sleepiness is measured (face landmarks over time), not asked of the vision model | On 75 labelled faces qwen3.5:2b called nearly everyone SLEEPY, smiling ones too; landmarks put shut eyes at 0.02-0.06 and awake ones at 0.23-0.45, without the GPU |
| 2026-12-29 | The second card gets its own Ollama and separate jobs, not half of one big model | Split models take turns; separate jobs keep looks and chat out of the way of his replies |
