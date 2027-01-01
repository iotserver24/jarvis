# Jarvis alt

A local-first voice assistant for Linux, in the spirit of Jarvis. Talk or type,
it answers out loud — and it can actually *do* things on your machine: run
commands, open apps, read your screen, manage files.

Built for **Fedora + GNOME on Wayland** (tested on GNOME Shell 51 / Fedora 45),
but the stack is desktop-agnostic.

## Highlights

- 🎙 **Voice in, voice out** — TinyASR (Telegram's INT4 Zipformer ASR, ~35 MB)
  for speech-to-text and Piper for natural text-to-speech. Fully local, no
  per-request cloud cost.
- 🧠 **Cloud brain** — any OpenAI-compatible chat API (tested with DeepSeek via
  openscale.so). Streaming replies, multi-round tool calling.
- 🖥 **Real desktop control** — screenshots, AT-SPI element targeting, click /
  type / key injection and window management through the
  [`computer-use-linux`](https://github.com/) MCP bridge (stdio JSON-RPC).
- 🛡 **Local-first** — audio never leaves the machine; only your prompt text
  goes to the LLM. The API key lives in a local gitignored config.
- 🪶 **Light** — tkinter overlay UI, no Electron, no browser engine.

## How it works

```
mic (sounddevice) ──► TinyASR ──► your text ─┐
  typed text ────────────────────────────────┤
                                             ▼
                          LLM (OpenAI-compatible, streamed, tool calls)
                                             │
             run_shell / open_app / look_at_screen / read_file /
                    write_file / list_dir / computer-use (MCP)
                                             │
                              final answer ─┬─► overlay UI (tkinter)
                                            └─► Piper TTS ──► paplay
```

## Install

Requirements: Python ≥ 3.12, Linux with PipeWire/PulseAudio, `uv` (or pip).

```bash
git clone https://github.com/iotserver24/jarvis.git
cd jarvis
uv venv --python 3.12 .venv
uv pip install -e .

# first run downloads the STT model pack (~35 MB) and TTS voice (~65 MB)
cp config.example.json config.json
$EDITOR config.json        # paste your OpenAI-compatible API key
.venv/bin/jarvis           # or: python -m jarvis
```

## Usage

| Action | How |
|---|---|
| Summon / push-to-talk | `Alt+Home` (in-app), click the mic button |
| Talk | hold the button state: speak, press `Alt+Home` again to stop |
| Type | just type in the overlay and press Enter |
| Ask about the screen | "what's on my screen?" — it screenshots and looks |
| Control the desktop | "open Firefox and search for X" — via computer-use MCP |
| Hide the overlay | `Esc` |

Configuration lives in `config.json` (see `config.example.json`):
`base_url`, `api_key`, `model`, `stt_model`, `stt_language`, `tts_voice`,
`mic_device`, `tts_enabled`.

## Project layout

```
jarvis/
├── app.py          wiring: UI events → LLM → tools → TTS
├── config.py       config loading
├── llm.py          streaming OpenAI-compatible client + history
├── stt.py          mic capture + TinyASR
├── tts.py          Piper voice + paplay playback
├── tools.py        tool schemas + implementations
├── ui.py           tkinter overlay
└── mcp_client.py   minimal MCP stdio client for computer-use-linux
PLAN.md             full build plan, verified stack notes, milestones
UI_SPEC.md          spec for the animated summon orb UI
```

## Status

v0.1 — core loop (chat, tools, vision, voice) verified live; animated summon
UI specified in `UI_SPEC.md`, in progress. See `PLAN.md` for the milestone log.

## Security notes

- `config.json` holds your API key — it is gitignored; never commit it.
- The assistant can run shell commands on your machine. Destructive commands
  are surfaced in the UI before running; review `jarvis/tools.py` if you want
  a stricter policy.

## License

MIT — see [LICENSE](LICENSE).
