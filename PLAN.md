# JARVIS ALT — Build Plan & Handoff

Personal voice assistant for Linux, in the style of Jarvis. This document is the
single source of truth for building it. It is written so another AI agent (or a
human) can continue the work without prior context.

**Status when this plan was written:** partial implementation exists and the two
local voice engines are verified working at the library level (see
[Current state](#current-state)). The app has **never been run end-to-end** and
the LLM call is **untested with a real key**.

---

## 1. Product definition (decided by the user, 2027-01-01)

- **Form:** Linux **desktop app** — a frameless always-on-top overlay window with
  a tray-style feel; user talks or types, Jarvis answers by voice and acts on
  the machine.
- **v1 capabilities — ALL of these:**
  1. Voice in (local STT) and voice out (local TTS)
  2. Chat + real tool use on the PC: run shell commands, open apps, manage files
  3. Vision: screenshot analysis ("what's on my screen?")
  4. Home/room automation hooks (stub/interface only in v1; integrations later)
- **LLM brain:** cloud, OpenAI-compatible API (key lives in local config, never committed).
- **STT:** **TinyASR** (Telegram's release) — user's explicit choice.
- **TTS:** **Piper**, local — recommended and accepted.

Non-goals for v1: wake word, mobile/Android client, multi-device sync.

---

## 2. Environment facts (verified on this machine, 2027-01-01)

- Fedora 45, GNOME on **Wayland** (`WAYLAND_DISPLAY=wayland-0`, Xwayland `:0` present).
- Laptop: ASUS TUF Gaming A15 FA506NCR.
- `python3` is 3.15; several CPython versions exist. Project venv is **Python 3.12**
  (some wheels don't build for 3.15 yet) at `.venv/`, created with **uv**
  (`~/.local/bin/uv`).
- Audio playback works with **`paplay`** (PipeWire/PipeWire-pulse).
- Screen capture & computer use: **`computer-use-linux` v0.7.81** (Rust MCP server
  at `~/.local/bin/computer-use-linux`) + enabled GNOME Shell extension
  `computer-use-linux@avifenesh.dev` on **GNOME Shell 51.2**. `toolkit-accessibility`
  is `true`. `gnome-screenshot` is not installed; `grim` and `wl-copy`/`wl-paste` are.
  Verified working: `doctor` (`blockers: []`), `windows`, `apps`, `screenshot`
  (311 KB PNG via `xdg-desktop-portal`), and `mcp` stdio handshake (21 tools).
- Workspace root: `/mnt/main-ssd/home-data/codes/jarvis`.

---

## 3. Verified tech stack (with the gotchas that cost us time)

### 3.1 STT — TinyASR (user's pick; verified working)

- Project: https://github.com/dkaraush/tinyasr — Apache-2.0, Rust engine + INT4
  Zipformer models, ~30–38 MiB per language pack, 75 languages, Silero VAD and
  end-of-turn detection built in. Models: https://huggingface.co/TelegramMessenger/TinyASR
- **Python bindings used here:** PyPI package **`tinyasr`** (v0.3.0, bindings by
  yshalsager — GPL-3.0; the engine itself is Apache-2.0). Linux x86-64 wheels,
  Python ≥3.12, no Rust toolchain needed. Alternative Apache-2.0 bindings exist:
  `pytinyasr` (RafayethRafi, Python ≥3.11) — switch to it if GPL bindings matter.
- **API as installed (verified by running it):**
  ```python
  from tinyasr import Model
  m = Model("en-es-it-pt", threads=4)     # model FAMILY id, NOT a bare ISO code!
  r = m.transcribe("/path/file.wav", language="en")   # needs a real file path
  r.text          # transcription
  r.words, r.pieces, r.language
  # streaming (not used in v1 push-to-talk, but available):
  with m.stream(language="en") as s:      # Stream
      events = s.push(raw_pcm_bytes)      # ≤1 s of 16 kHz mono s16le PCM per push
      events = s.finish()                 # event types: Partial / Commit / Language
  ```
- **Gotchas learned:**
  - Model IDs are language-family pack names (`en-es-it-pt`, `en-fa`, `en-ru-uk`,
    `hi-mr-ur`, …). `Model("en")` raises `ValueError`. Full list is in the error message.
  - `Model.transcribe()` accepts a **file path only** (no remote URLs, no arrays) —
    feed mic audio through a temp WAV (16 kHz mono s16le).
  - First `Model(...)` call downloads the pack from HuggingFace (~35 MiB) — needs network.
  - Streaming `push()` rejects >1 s chunks and >5 min per session.

### 3.2 TTS — Piper (verified working)

- PyPI: **`piper-tts`** (v1.9.3, from OHF-Voice/piper1-gpl, GPL-3.0). Since 1.9.0 the
  importable module is **`piper_tts`** (`import piper` is deprecated, removed in 2.0).
- Voice used: `en_US-lessac-medium` (~65 MiB). Download to a project dir:
  ```bash
  python -m piper_tts.download_voices en_US-lessac-medium --data-dir <dir>
  ```
- API (verified by running it):
  ```python
  from piper_tts import PiperVoice
  voice = PiperVoice.load("/path/en_US-lessac-medium.onnx")
  import wave
  with wave.open("out.wav", "wb") as f:
      voice.synthesize_wav("Hello", f)      # SynthesisConfig for rate/volume
  ```
- Play the wav with `paplay` (PipeWire). onnxruntime is pulled in automatically.

### 3.3 LLM — OpenAI-compatible cloud endpoint

- `base_url`: `https://api.openscale.so/v1`, model id:
  `deepseek/deepseek-v4.1-flash-abliterated` (user's current model).
- **SSE streaming** `POST /chat/completions` with `"stream": true`; parse
  `data: {...}` lines until `data: [DONE]`. Accumulate `delta.content`,
  `delta.tool_calls[].function.arguments` (arguments arrive split across deltas,
  keyed by `index`), and optional `delta.reasoning`/`reasoning_content`.
- Tool calling: standard OpenAI function-calling JSON schema; after a tool call,
  append the assistant turn **and** a `role:"tool"` message with `tool_call_id`,
  then re-request **without** adding an empty user message (empty-string user
  content can also break some providers — send no user message at all on
  follow-up rounds).
- Vision: send screenshots as `{"type":"image_url","image_url":{"url":"data:image/png;base64,..."}}`
  on the same endpoint. **VERIFIED working on this key with DeepSeek** (read text off
  a synthetic image and described the real desktop). Quirk: on desktop-sized
  screenshots this model can put the whole answer in `reasoning`/`reasoning_content`
  with `content` empty (finish_reason=length if max_tokens too low) — vision calls
  use max_tokens 2000 and fall back to the reasoning field (handled in `tools.py`).

### 3.4 Screenshot capture on this Wayland session (tested 2027-01-01)

- `gnome-screenshot` produces no file; `grim` fails ("compositor doesn't support
  the screen capture protocol"). Both are DEAD ends here.
- The working path is **computer-use-linux's `screenshot` tool** (GNOME Shell
  extension / xdg-desktop-portal backend) — verified live, full-desktop capture.
- Screen capture and desktop control are the same MCP server (§3.6).

### 3.4 Mic capture — sounddevice

- `sounddevice` 0.5.6, `sd.InputStream(samplerate=16000, channels=1, dtype="float32",
  blocksize=1600, callback=...)`. Callback runs on PortAudio's thread — only copy
  into a `queue.Queue` there. Record a ~0.25 s lead-in before the trigger so the
  first word isn't clipped.

### 3.5 UI — tkinter overlay (deliberately boring, zero extra deps)

- Frameless always-on-top window: `overrideredirect(True)` + `-topmost`.
  Draggable via a small title chip (`Button-1`/`B1-Motion`).
- **tkinter is not thread-safe:** every UI mutation from the STT/LLM worker
  threads must go through `root.after(0, fn)`. Known issue in the current code:
  `App.handle_text` calls `ui.show_tool(...)` directly from a worker thread —
  fix by routing through a thread-safe proxy method.
- Push-to-talk in-app: `Alt+Home` via `bind_all`. A **global** hotkey (window
  unfocused) is NOT solved yet — on GNOME/Wayland the clean way is a GNOME
  custom keybinding that runs `jarvis --toggle-listen` (add CLI flag, talk to the
  running instance over a small unix socket or `dbus`); `pynput`/X11 grabs are
  unreliable on Wayland.

### 3.6 Desktop control — computer-use-linux (verified installed and working)

- The machine ALREADY has `computer-use-linux` at `~/.local/bin/computer-use-linux`,
  with its GNOME Shell extension backend active. Verified 2027-01-01 by listing real
  windows (titles, bounds, workspaces, focus, PIDs, `client_type: wayland`).
- `org.gnome.desktop.interface toolkit-accessibility` is already `true`; at-spi2-core
  and pyatspi are installed. No setup needed.
- It is an **MCP server** (JSON-RPC over stdio): tools include `get_app_state`
  (screenshot + AT-SPI tree), `list_windows`, `list_apps`, click/type/key input,
  `set_value`, `setup_accessibility`. Register it with `claude mcp add computer-use -- computer-use-linux`
  or point any MCP client at the binary.
- **Jarvis integration path:** do NOT reimplement input injection or screen reading.
  Add a minimal MCP stdio client (~80 lines: `initialize` → `tools/list` →
  `tools/call`) in `jarvis/mcp_client.py`, launch/attach
  `computer-use-linux`, and surface its tools through `ToolBox`. Expose the
  higher-level actions Jarvis needs (click element by role/name, type into app,
  list/focus windows) rather than raw AT-SPI.
- Do not install a second desktop-control MCP alongside it (gnome-desktop-mcp
  variants): overlapping Shell extensions add crash risk for no new capability.

### 3.6 Computer Use — `computer-use-linux` v0.7.81 (chosen & verified)

Evaluated `computer-use-linux` (agent-sh / avifenesh, Rust), `wayland-computer-use-mcp`
(Niklas Ehrenfried, Python/FastMCP), `gnome-desktop-mcp` (gitbilelx, Python), and
`gnome-desktop-mcp` (sbuysse, Python + extension).

- **Winner: `computer-use-linux` v0.7.81** (updated from `0.5.0`; SHA-256 verified):
  - Native Rust binary, zero extra Python system deps (unlike GI/GTK4/libadwaita stacks).
  - Companion GNOME Shell extension `computer-use-linux@avifenesh.dev` is already
    enabled and returning live Wayland windows on GNOME Shell 51.2 (whereas sbuysse
    targets GNOME 45–49).
  - Full hybrid model: AT-SPI semantic tree + actions (`get_app_state`,
    `get_tree_page`, `perform_action`, `set_value`), window control
    (`list_windows`, `focused_window`, `activate_window`, `move_window`,
    `resize_window`), input (`click`, `drag`, `scroll`, `type_text`, `press_key`,
    `run_batch`), and screenshots (`screenshot` via `xdg-desktop-portal`/`gnome_shell`).
  - No forced per-session share dialog (unlike gitbilelx's consent-gated MCP).
  - Sets `COMPUTER_USE_LINUX_PERSIST_REMOTE_DESKTOP=1` so GNOME remembers
    `RemoteDesktop` portal approval via a restore token.
- **Integration:** Lightweight stdlib stdio JSON-RPC MCP client (`jarvis/mcp_client.py`)
  spawns `computer-use-linux mcp`, filters out setup/meta tools (`setup_accessibility`,
  `setup_window_targeting`, `doctor`, `reset_portal_session`), exposes the remaining
  17 tools alongside `ToolBox` in OpenAI function-calling format, and feeds returned
  MCP images into the LLM follow-up round (or vision analysis).
- **Optional fallback note:** `ydotoold` currently runs with a root-owned socket at
  `/tmp/.ydotool_socket` (permission denied for user). Not a blocker today because
  `abs_pointer` and `portal` are available.

## 4. Architecture

```
mic (sounddevice) ──► temp wav ──► TinyASR ──► user text
                                                │
 user text / typed text ──────────────► LLMClient (OpenAI-compatible, streaming)
                                                │ tool_calls?
                                                ▼
                              ToolBox: run_shell, open_app, look_at_screen,
                                       read_file, write_file, list_dir
                              MCPClient (stdio) ──► computer-use-linux v0.7.81
                                       (17 GUI/AT-SPI/window/screenshot tools)
                                                │ results appended as role:"tool"
                                                │ (+ user image msg if tool returned PNG)
                                                ▼
                              follow-up LLM round (max 12 tool rounds)
                                                │
                                                ▼
                              final answer text ──► Overlay UI (tkinter, thread-safe)
                                                └──► Piper TTS ──► paplay
```

- Conversation history: last ~20 user/assistant pairs, kept in `LLMClient`.
- Destructive-action guard: `ToolBox.execute` returns `needs_confirmation`; v1
  only *displays* shell commands in the UI (`confirm_shell` config), a later
  milestone can gate them behind an explicit approval click.
- Home automation: v1 ships only the pattern — add tools with the same
  schema + `execute` dispatch (e.g. an MQTT/HA-bridge tool later).

## 5. Files (current layout)

```
jarvis/
├── PLAN.md              ← this file
├── .gitignore           ← ignores config.json, .venv, caches, temp media
├── config.example.json  ← safe template for config.json
├── pyproject.toml       ← project metadata, `jarvis` entry point
├── config.json          ← local config (API key placeholder) — gitignored
└── jarvis/
    ├── __init__.py
    ├── __main__.py      ← `python -m jarvis`
    ├── app.py           ← App wiring: UI events → LLM → tools/MCP → TTS
    ├── config.py        ← Config dataclass, loads config.json
    ├── llm.py           ← SSE streaming chat client + history + multimodal msgs
    ├── mcp_client.py    ← stdio JSON-RPC MCP client (computer-use-linux)
    ├── stt.py           ← mic capture + TinyASR
    ├── tts.py           ← Piper + paplay playback
    ├── tools.py         ← tool schemas + implementations + MCP routing
    └── ui.py            ← thread-safe tkinter overlay, push-to-talk
```

## 6. Config format (`config.json`, or `~/.config/jarvis/config.json`)

```json
{
  "base_url": "https://api.openscale.so/v1",
  "api_key": "PASTE-YOUR-KEY-HERE",
  "model": "deepseek/deepseek-v4.1-flash-abliterated",
  "stt_model": "en-es-it-pt",
  "stt_language": "en",
  "tts_voice": "en_US-lessac-medium",
  "tts_enabled": true,
  "stt_threads": 4,
  "confirm_shell": true,
  "history_messages": 20,
  "max_tool_rounds": 12,
  "computer_use_enabled": true,
  "computer_use_bin": "computer-use-linux",
  "persist_remote_desktop": true
}
```
Optional: `"mic_device": <int>` (index from `python -c "import sounddevice as sd; print(sd.query_devices())"`).

## 7. Current state — what exists and what's verified

| Piece | State |
|---|---|
| venv `.venv` (py3.12) with sounddevice, requests, piper-tts 1.9.3, tinyasr 0.3.0 | ✅ installed & up to date |
| TinyASR: model load + transcribe | ✅ verified (loads `en-es-it-pt`, transcribes a wav) |
| Piper: voice download + `synthesize_wav` | ✅ verified (87 KB wav from text) |
| `computer-use-linux` v0.7.81 + GNOME extension | ✅ updated, checksum-verified; `doctor`, `windows`, `apps`, `screenshot`, `mcp` verified |
| `mcp_client.py` stdio bridge | ✅ built & verified live against `computer-use-linux mcp` |
| `llm.py` streaming + tool-call parsing | ✅ verified vs live API (chat stream, tool round-trip with `None` follow-up, vision) |
| `tools.py` (shell/apps/vision/files + MCP) | ✅ shell + vision verified live; vision needs `max_tokens≥2000` + reasoning-field fallback (this model answers vision in `reasoning`) |
| `ui.py` overlay + push-to-talk | ✅ verified live (508×260 viewable); fixed silent `root.after` cross-thread bug with main-thread `queue.Queue`; reuses `SpeechRecognizer`, guards STT errors |
| `app.py` loop | ✅ verified live (M1 + M2: MCP warmup, typed turn, `run_shell` tool round, TTS, `max_tool_rounds=12`) |
| `config.json` | ✅ real API key in place (gitignored; committed template is `config.example.json`) |
| End-to-end LLM run | ✅ M1 (overlay → stream → Piper/`paplay` exit 0, 56 KB wav) + M2 (`run_shell` battery `81%`, no empty user follow-up, `paplay` exit 0) verified live in-app; Alt+Home mic test pending user voice check |
| Git | ✅ local repo `main`; commit after every milestone (M0 `485ad32`, M4 `768efc4`, M1 `4304479`, M2 below) |
| Global hotkey, streaming partials in UI, wake word, home automation | ❌ not started (by design, v1) |

## 8. Remaining milestones (executing agent: commit after each!)

> **House rule (user, 2027-01-01): commit to the local git repo after every
> milestone so work is never lost. Remote repo comes later.**

0. **M0 — done** (commit `485ad32`): scaffold + verified voice stack + plan.
4. **M4 — done** (commit `768efc4`): MCP desktop control + live-verified vision.
1. **M1 — Make it run (REMAINING: the app itself).** API key is already in
   `config.json`; the LLM/vision/tool paths are all verified at library level.
   What remains: run `python -m jarvis`, verify the overlay renders, typed
   message → streamed reply in UI → paplay speaks it, then Alt+Home voice round.
2. **M2 — Tool rounds in the app.** Ask for something needing `run_shell`
   ("what's my battery percentage?") and confirm the tool line in the UI plus
   the spoken answer; confirm no empty user message on follow-up rounds (§3.3).
3. **M3 — Vision in the app.** "What's on my screen?" through the overlay;
   capture path already verified (§3.4: MCP only — gnome-screenshot/grim fail).
4. **M4 — Desktop control via MCP.** Write `jarvis/mcp_client.py` (stdio
   JSON-RPC: initialize → tools/list → tools/call) and surface
   computer-use-linux's tools in `ToolBox` (see §3.6). Verify by voice:
   "open Brave and type X into the search bar" — confirm the AT-SPI-targeted
   click/type landed, and a window-list query reads real windows.
5. **M5 — Polish.** Streaming deltas into the UI (optional), mic level meter,
   error toasts, `--toggle-listen` CLI + GNOME custom keybinding for global
   Alt+Home, `.desktop` file, gitignore `config.json` (keep `config.example.json`).
6. **M6 — Later:** wake word (openWakeWord), home-automation tools, notifications.

## 9. Verification rules for whoever builds this

- Desktop app — no browser verification applies; verify by **running the app**
  and exercising each feature like a user (talk, type, submit, let it run a
  shell command, ask about the screen).
- After UI changes, check the overlay still behaves when: empty transcript,
  API error, mic missing/denied, very long reply.
- Keep screenshots minimal (user preference: ≤5 per task); prefer logs,
  exit codes, and paplay/exit-status checks as evidence.
- Never claim a feature works without having triggered it in the running app.

## 10. House rules

- The API key must never be committed or echoed into logs; config.json is local.
- The two local engines (TinyASR, Piper) must never require network at request
  time (first-run model download is the only exception).
- TTS and STT failures must degrade to text-only, never crash the app.
