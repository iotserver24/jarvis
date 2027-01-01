# TAURI SPEC — Jarvis as a real background app (Tauri v2)

User decision (2027-01-01): replace the tkinter shell with a **Tauri v2 app**:
a real desktop app that runs in the background (tray), responds to a wake word
("jarvis"), auto-starts listening, and answers live. The M5b tkinter restyle is
CANCELLED — superseded by this spec. The committed M5 tkinter orb remains as a
fallback until T-phase 3 lands.

**Keep the verified Python engine. Rebuild only the shell.** The engine
(STT/TTS/LLM/MCP tools — all live-verified) becomes a headless sidecar the
Tauri app spawns and talks to over stdio.

## Environment (verified on this machine — nothing to install)

- rustc/cargo 1.98, `cargo-tauri` CLI at `~/.cargo/bin/cargo-tauri`
- Node 24, bun 1.4.4, pnpm, npm
- webkit2gtk4.1 2.54.5 + gtk3 (Tauri's Linux webview deps) installed
- Fedora 45 GNOME Wayland. Tray icons need the AppIndicator extension — check
  `gnome-extensions list | grep -i appindicator`; Fedora Workstation ships it,
  verify early in T1.

## Architecture

```
Tauri v2 app  (Rust core + webview UI, always running)
├── tray icon: summon, toggle listening, open chat, quit
├── global shortcut: Alt+Home (tauri-plugin-global-shortcut)
├── webview UI: orb + chat panel (HTML/CSS/JS — blur, glow, scale, spring)
└── sidecar: Python engine (existing verified jarvis package, headless)
    ├── TinyASR STT + mic capture (stt.py)
    ├── wake-word loop (openWakeWord, "hey jarvis" pretrained model)   [T3]
    ├── LLM client (llm.py), tools (tools.py), MCP desktop control
    └── Piper TTS (tts.py)
    ←→ JSON Lines over stdio (protocol below)
```

Why sidecar: the Python engine is verified end-to-end and depends on
PyPI-only wheels (tinyasr, piper_tts). Rewriting it in Rust is weeks of risk
for zero user-visible gain. Tauri's shell plugin spawns it as a child process.

## Protocol (JSON Lines, one object per line)

Engine → App (events):
```json
{"event":"state","name":"idle|listening|thinking|speaking"}
{"event":"level","rms":0.042}                      // ~10 Hz, drives orb rings
{"event":"partial","text":"what's my bat"}         // live STT hypothesis
{"event":"transcript","text":"what's my battery percentage?"}
{"event":"tool","name":"run_shell","detail":"exit=0"}
{"event":"answer","text":"Your battery is at 81%."}  // streamed chunks also ok
{"event":"wake"}                                    // wake word detected       [T3]
{"event":"error","message":"..."}
```
App → Engine (commands):
```json
{"cmd":"listen_start"}    // push-to-talk begins (mic on)
{"cmd":"listen_stop"}
{"cmd":"text","text":"open Firefox"}    // typed input
{"cmd":"stop_speaking"}   // barge-in: kill paplay
{"cmd":"shutdown"}
```
Rules: engine MUST flush after every line; unknown events ignored, not errors;
app never blocks the UI thread on engine I/O (Tauri async commands).

## Phases (each its own commit, same one-commit-per-milestone rule)

**T1 — App skeleton.** `cargo tauri init` inside the repo (suggest `app/` dir;
keep Python package at repo root untouched). Tray icon + menu, global
Alt+Home, spawn `.venv/bin/python -m jarvis.engine` as sidecar, bare orb window
bottom-right that slides in on hotkey. Acceptance: hotkey works system-wide on
Wayland, orb animates (CSS), engine process lifecycle managed (respawn on
crash, killed on app exit), tray menu functional.

**T2 — Engine headless mode + wiring.** New `jarvis/engine.py` (no changes to
verified modules beyond thin event hooks): reuses SpeechRecognizer/LLMClient/
ToolBox/Speaker, emits the protocol above, consumes commands. Wire full flow:
hotkey → listen_start → level+partial events → transcript → thinking → answer
stream → speaking (Piper) → idle. Acceptance: typed and spoken question
("battery percentage?") round-trips through the real stack and shows in the
webview chat; barge-in stops paplay < 100 ms.

**T3 — Wake word.** openWakeWord (pip `openwakeword`) with the pretrained
"hey_jarvis" model (verify availability on PyPI/HF; fallback: train/pick
another model). Always-on loop at low CPU (VAD-gated, ~1.3s chunks); on
detection emit `wake`, app summons orb and auto-starts listening. Acceptance:
says "jarvis, what's my battery" from across the room → orb wakes, question
transcribed, spoken answer; false wakes < ~1/hour in normal use; CPU idle
overhead acceptable (< 5% of one core).

**T4 — Chat panel + polish.** Proper chat panel in the webview (history,
markdown-ish styling, tool-line chips like the tkinter log), settings window
(edit config.json fields), autostart (`tauri-plugin-autostart`). Acceptance:
panel opens next to orb, history persists across summons, settings edits
survive restart.

**T5 — Packaging.** PyInstaller the engine to a onefile binary, `tauri.conf`
externalBin sidecar, icons, `.deb` build; document build in README. Acceptance:
`cargo tauri build` produces an installable artifact that runs on this machine
without the dev venv.

**T6 — Expressive TTS upgrade: KittenTTS 2 Mini (VERIFIED on this machine).**
Replace/augment Piper with `kittenml`'s KittenTTS 2 Mini — verified live
2027-01-01: 83 MB int8 ONNX, CPU RTF 0.23 warm (4× realtime), 118 voices,
emotion control via leading `[joyful] [excited] [stern] [sad] [nervous]
[surprised] [tender] [angry] [contemplative] [mundane]` tags, inline vocal
events `<laugh> <giggle> <gasp> <sigh> <growl> <gulp> <scoff> <sob> <um>
<pause>`, emphasis `(((word)))`. Voice: pick an English voice from
`m.available_voices["en"]` (test used "Eleanor"). Install needs
`pip install kittenml` PLUS `spacy` model `en_core_web_sm`
(`python -m spacy download` or the GitHub release wheel — the pip name
`en-core-web-sm` does not resolve), and `misaki[en]` (pulls num2words/spacy).
Default backend ONNX int8, no torch needed if installed with care
(`--no-deps` route is fragile; full `pip install kittenml` is reliable).
Emotion is beta: it steers, not guarantees. Let the LLM add tags naturally:
update the system prompt to sprinkle `<laugh>`/`[excited]` where fitting.
Acceptance: battery question answered aloud with the chosen voice, an
`[excited]` greeting and a `<laugh>` line demonstrably differ from flat Piper
output; Piper stays as `tts_engine: "piper" | "kitten" | "off"` fallback.

## Wayland/GNOME cautions

- Frameless + transparency: use Tauri `transparent: true`, `decorations: false`;
  on GNOME, webkit transparency composites fine, but verify early (T1), some
  compositors need `app-id`/layer tweaks.
- Global shortcut via the portal may show a one-time permission prompt — fine.
- Do NOT grab keyboard focus on summon; same rule as UI_SPEC.md §1.

## Working rules (unchanged)

- One commit per phase (`T1: ...`), never commit `config.json`/keys,
  screenshots ≤5 per phase, verify by running — no claims without execution.
- Python engine modules (`llm.py`, `stt.py`, `tts.py`, `tools.py`,
  `mcp_client.py`) are verified — touch them only to ADD thin event hooks;
  no renames, no behavior changes.
