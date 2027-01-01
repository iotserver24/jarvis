# UI SPEC — Animated "summon" popup (the Jarvis feel)

User requirement (2027-01-01): when Jarvis is summoned — hotkey or, later, wake
word — a polished animated popup must appear showing that it is LISTENING, with
distinct visual states for listening / thinking / speaking. This replaces the
flat utility look of the current overlay for the summon moment, while keeping
conversation history available.

Implementer: whoever picks this up next (Antigravity agent owns code while M1–M3
run; this file is the contract). Tkinter only — no new dependencies.

## 1. Component: `jarvis/orb.py` — class `SummonOrb`

A frameless, topmost, semi-transparent tkinter window drawn on a `tk.Canvas`.
It is the summon surface AND the listening indicator; it expands into the
existing chat panel (`ui.OverlayUI`) on demand.

### Window setup (techniques that work on GNOME Wayland)
```python
root.overrideredirect(True)          # frameless
root.attributes("-topmost", True)
root.attributes("-alpha", 0.92)      # global translucency (fine on this stack)
root.geometry("...+x+y")             # bottom-right: screen_h - 96 - margin
root.configure(bg="#12141a")
canvas = tk.Canvas(..., highlightthickness=0, bg="#12141a")
```
- No per-pixel transparency is needed; global `-alpha` + dark bg reads as glass.
- Click-through is NOT required (clicking the orb = dismiss/expand is a feature).
- Never grab keyboard focus on summon: `root.focus_force()` is forbidden; the
  user must be able to keep typing elsewhere. The chat panel takes focus only
  when the user clicks it / presses the expand hotkey.

### The orb (canvas-drawn, no images)
- 3 concentric circles: core dot + 2 rings. Colors: core `#4f8cff` (accent),
  rings `#4f8cff` at 40%/15% alpha simulated via dimmed hex colors.
- Idle: rings collapsed close to the core, all dim, small (56 px window).
- Animate with `root.after(33, tick)` (~30 fps). Never `time.sleep` on the UI
  thread; never touch widgets from worker threads — route through
  `root.after(0, fn)` (same rule as the rest of the app).

## 2. States and animation (one state machine, `set_state(name)`)

| State | Trigger | Orb behavior | Extra UI |
|---|---|---|---|
| `hidden` | Esc / dismiss / 10 s idle after answer | window withdrawn | — |
| `summoned` | hotkey pressed (M5 wake word later) | window slides up from behind the taskbar edge + alpha 0→0.92 over ~180 ms (ease-out); rings settle | status label "listening…" under orb |
| `listening` | after slide-in completes | rings PULSE with live mic RMS (see §3); on speech the core brightens | live partial transcript (last ~40 chars) under the orb |
| `thinking` | STT done, LLM request in flight | rings collapse; a highlight arc orbits the core (rotation via `canvas.itemconfig(arc, start=)` per tick) | status "thinking…" |
| `speaking` | TTS playback starts (hook `Speaker.speak`) | orb pulses at a fixed 1.6 Hz, amplitude follows a slow sine (no mic feed needed) | reply text typewriters into the chat panel (2–4 chars/tick) |
| `done` | TTS finished (or 10 s if TTS off) | orb dims, slides down + fades out over ~150 ms → `hidden` | — |

Transitions must be interruptible: a new summon during `thinking`/`speaking`
cancels the pending timers (`after_cancel`) before restarting the state machine.

## 3. Mic-reactive pulsing (the "it hears me" effect)

`stt.SpeechRecognizer.record_and_transcribe` already gets raw float chunks.
Add an optional `on_chunk(rms: float)` callback (it currently only has
`on_level` at the end — extend, don't replace):
- Compute RMS per ~100 ms chunk in the recorder thread.
- Hand it to the orb thread-safely: `orb.after(0, orb.set_level, rms)`.
- `set_level` stores the value; the 30 fps tick eases displayed amplitude
  toward it (`amp += (target - amp) * 0.25`) — instant jumps look bad.
- Map RMS ~0.01–0.15 → ring radius 1.0–2.2× and core brightness. Clamp hard;
  puffs of breath must not blow the orb up.

## 4. Summon / dismiss wiring

- In-app: existing `Alt+Home` binding now calls `orb.summon()` instead of
  directly starting the listener. Second press = stop listening (existing
  `_stop_listening` event, unchanged).
- Dismiss: click the orb (cancels recording + stops TTS via `Speaker.stop()` —
  add a stop flag checked by the playback thread), or Esc when panel focused.
- Expand: double-click orb (or `Alt+Up`) opens the full `OverlayUI` chat panel
  positioned adjacent to the orb; single file `ui.py` keeps ownership of that.

## 5. Integration points (current code, do not rename across)

- `ui.OverlayUI` — chat panel; gains `.show_partial(text)` for live STT text
  (muted tag) and `.typewriter(text)` for streamed/Jarvis replies.
- `stt.SpeechRecognizer.record_and_transcribe(stop_event, on_chunk=None, on_level=None)`
- `tts.Speaker.speak` — publish speaking start/end so the orb can react
  (simplest: `Speaker` takes an optional `on_start`/`on_end` callback pair).
- `app.App` owns the orb instance; `handle_text` flips `thinking` →
  `speaking`/`done` at the right points.

## 6. Acceptance checks (all must pass before committing "M5: animated UI")

1. Summon: orb slides+fades in within 200 ms of Alt+Home, no focus steal —
   typing in another window continues uninterrupted.
2. Speaking at the mic visibly drives the rings; silence stills them.
3. Thinking arc appears during a real LLM call and stops on first reply token.
4. Reply arrives: typewriter text + orb pulses; paplay audio audible.
5. Dismiss mid-listening: recording stops (no transcript submitted), orb exits.
6. Dismiss mid-speaking: audio stops within ~100 ms.
7. Two rapid Alt+Home toggles never duplicate recorder threads or after-timers.
8. `python -m jarvis` still runs the M1–M3 flows unchanged.

Commit as `M5: animated summon orb (listening/thinking/speaking)` after all 8.
