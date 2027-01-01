"""Animated summon orb overlay (listening / thinking / speaking) using pure tkinter."""
from __future__ import annotations

import math
import queue
import threading
import time
import tkinter as tk
from typing import Callable

BG = "#12141a"
ACCENT = "#4f8cff"
TEXT_COLOR = "#cbd5e1"
ALPHA_TARGET = 0.92
TICK_MS = 33  # ~30 fps
SLIDE_IN_MS = 180.0
SLIDE_OUT_MS = 150.0
SLIDE_OFFSET_PX = 44

WIDTH = 220
HEIGHT = 104
MARGIN = 18
CENTER_X = WIDTH // 2
CENTER_Y = 40
BASE_CORE_R = 9.0
BASE_MID_R = 14.0
BASE_OUTER_R = 18.0
RING_MAX_SCALE = 2.2
ARC_R = 23.0

RMS_LOW = 0.01
RMS_HIGH = 0.15

STATES = frozenset({"hidden", "summoned", "listening", "thinking", "speaking", "done"})


def _lerp(a: float, b: float, t: float) -> float:
    return a + (b - a) * t


def _lerp_hex(c1: str, c2: str, t: float) -> str:
    t = max(0.0, min(1.0, t))
    r1, g1, b1 = int(c1[1:3], 16), int(c1[3:5], 16), int(c1[5:7], 16)
    r2, g2, b2 = int(c2[1:3], 16), int(c2[3:5], 16), int(c2[5:7], 16)
    r = int(_lerp(r1, r2, t))
    g = int(_lerp(g1, g2, t))
    b = int(_lerp(b1, b2, t))
    return f"#{r:02x}{g:02x}{b:02x}"


def _rms_to_norm(rms: float) -> float:
    """Map RMS ~0.01–0.15 to clamped [0.0, 1.0]."""
    if rms <= RMS_LOW:
        return 0.0
    if rms >= RMS_HIGH:
        return 1.0
    return (rms - RMS_LOW) / (RMS_HIGH - RMS_LOW)


class SummonOrb:
    """Frameless, topmost, semi-transparent animated orb window.

    Never steals keyboard focus (no focus_force). All canvas/widget mutations
    execute on the Tk main thread via a queue drained by the root.after loop.
    """

    def __init__(
        self,
        master: tk.Tk,
        on_dismiss: Callable[[], None] | None = None,
        on_expand: Callable[[], None] | None = None,
    ):
        self.master = master
        self.on_dismiss = on_dismiss or (lambda: None)
        self.on_expand = on_expand or (lambda: None)

        self.state = "hidden"
        self._closed = False
        self._target_amp = 0.0
        self._amp = 0.0
        self._arc_angle = 90.0
        self._arc_active = False
        self._state_started = time.monotonic()
        self._label_text = ""

        self._anim_id: str | None = None
        self._transition_id: str | None = None
        self._click_id: str | None = None
        self._queue: queue.Queue[Callable[[], None]] = queue.Queue()

        self.win = tk.Toplevel(master)
        self.win.title("Jarvis Orb")
        self.win.overrideredirect(True)
        self.win.attributes("-topmost", True)
        self.win.configure(bg=BG, takefocus=0)
        try:
            self.win.attributes("-alpha", 0.0)
        except tk.TclError:
            pass

        self._target_x, self._target_y = self._compute_position()
        self.win.geometry(f"{WIDTH}x{HEIGHT}+{self._target_x}+{self._target_y + SLIDE_OFFSET_PX}")

        self.canvas = tk.Canvas(
            self.win,
            width=WIDTH,
            height=HEIGHT,
            highlightthickness=0,
            bd=0,
            bg=BG,
            takefocus=0,
        )
        self.canvas.pack(fill="both", expand=True)

        # 3 concentric circles + orbiting thinking arc + status/partial text
        self._outer_id = self.canvas.create_oval(0, 0, 0, 0, fill="#1b263c", outline="")
        self._mid_id = self.canvas.create_oval(0, 0, 0, 0, fill="#2a4470", outline="")
        self._core_id = self.canvas.create_oval(0, 0, 0, 0, fill=ACCENT, outline="")
        self._arc_id = self.canvas.create_arc(
            CENTER_X - ARC_R,
            CENTER_Y - ARC_R,
            CENTER_X + ARC_R,
            CENTER_Y + ARC_R,
            start=self._arc_angle,
            extent=100,
            style="arc",
            width=2.5,
            outline=ACCENT,
            state="hidden",
        )
        self._text_id = self.canvas.create_text(
            CENTER_X,
            82,
            text="",
            fill=TEXT_COLOR,
            font=("Sans", 9),
            width=WIDTH - 16,
            justify="center",
        )

        self.canvas.bind("<Button-1>", self._on_click)
        self.canvas.bind("<Double-Button-1>", self._on_double_click)
        self.canvas.bind("<Button-3>", lambda _e: self._expand())

        self._redraw_circles(scale=1.0, brightness=0.0)
        self.win.withdraw()
        # Start a single lightweight queue poller on the main thread.
        self._ensure_queue_poll()

    def _compute_position(self) -> tuple[int, int]:
        sw = max(WIDTH + MARGIN, self.master.winfo_screenwidth())
        sh = max(HEIGHT + 96 + MARGIN, self.master.winfo_screenheight())
        return sw - WIDTH - MARGIN, sh - 96 - MARGIN

    def get_geometry(self) -> tuple[int, int, int, int]:
        return self._target_x, self._target_y, WIDTH, HEIGHT

    # --- thread-safe dispatch ---
    def after(self, delay_ms: int, fn: Callable, *args):
        """Thread-safe replacement for widget.after(0, fn, *args)."""
        if self._closed:
            return None
        if threading.current_thread() is threading.main_thread():
            if delay_ms <= 0:
                return self.master.after(0, lambda: None if self._closed else fn(*args))
            return self.master.after(delay_ms, lambda: None if self._closed else fn(*args))
        # Worker thread: never touch Tcl/Tk directly; enqueue for main-thread drain.
        if delay_ms <= 0:
            self._queue.put(lambda: fn(*args))
        else:
            self._queue.put(lambda: self.master.after(delay_ms, lambda: None if self._closed else fn(*args)))
        return None

    def _run_on_main(self, fn: Callable[[], None]) -> None:
        if self._closed:
            return
        if threading.current_thread() is threading.main_thread():
            fn()
        else:
            self._queue.put(fn)

    def _ensure_queue_poll(self) -> None:
        if self._closed or self._anim_id is not None:
            return
        self._anim_id = self.master.after(TICK_MS, self._tick)

    def _cancel_timers(self) -> None:
        if self._transition_id is not None:
            try:
                self.master.after_cancel(self._transition_id)
            except tk.TclError:
                pass
            self._transition_id = None
        if self._click_id is not None:
            try:
                self.master.after_cancel(self._click_id)
            except tk.TclError:
                pass
            self._click_id = None

    def _cancel_all_timers(self) -> None:
        self._cancel_timers()
        if self._anim_id is not None:
            try:
                self.master.after_cancel(self._anim_id)
            except tk.TclError:
                pass
            self._anim_id = None

    # --- public API ---
    def summon(self) -> None:
        """Slide and fade the orb in without stealing keyboard focus."""
        self.set_state("summoned")

    def dismiss(self) -> None:
        """Cancel active interaction and slide/fade the orb out."""
        self._run_on_main(self._dismiss_main)

    def _dismiss_main(self) -> None:
        self._cancel_timers()
        self.on_dismiss()
        if self.state != "hidden":
            self._set_state_main("done")

    def _expand(self) -> None:
        self._cancel_timers()
        self.on_expand()

    def _on_click(self, _event=None) -> None:
        # In speaking mode, stop audio immediately (0 ms delay for <100 ms requirement).
        if self.state == "speaking":
            self._dismiss_main()
            return
        if self._click_id is not None:
            try:
                self.master.after_cancel(self._click_id)
            except tk.TclError:
                pass
        # Short grace window so double-click can expand without accidentally cancelling.
        self._click_id = self.master.after(220, self._delayed_click_dismiss)

    def _delayed_click_dismiss(self) -> None:
        self._click_id = None
        self._dismiss_main()

    def _on_double_click(self, _event=None) -> None:
        if self._click_id is not None:
            try:
                self.master.after_cancel(self._click_id)
            except tk.TclError:
                pass
            self._click_id = None
        self._expand()

    def set_level(self, rms: float) -> None:
        """Update target mic amplitude (clamped). Called from main thread or worker."""
        self._target_amp = _rms_to_norm(float(rms))

    def on_audio_chunk(self, rms: float) -> None:
        """Convenience callback for stt.SpeechRecognizer.record_and_transcribe."""
        self.after(0, self.set_level, rms)

    def set_partial(self, text: str) -> None:
        """Show last ~40 chars of live transcript under the orb."""
        cleaned = " ".join(text.split())
        if len(cleaned) > 40:
            cleaned = "…" + cleaned[-39:]
        self._run_on_main(lambda: self._set_label(cleaned or "listening…"))

    def set_status(self, text: str) -> None:
        self._run_on_main(lambda: self._set_label(text))

    def _set_label(self, text: str) -> None:
        self._label_text = text
        if not self._closed:
            self.canvas.itemconfig(self._text_id, text=text)

    def stop_thinking_arc(self) -> None:
        """Stop the orbiting thinking arc (e.g. on first reply token)."""
        def apply():
            self._arc_active = False
            if not self._closed:
                self.canvas.itemconfig(self._arc_id, state="hidden")
        self._run_on_main(apply)

    def schedule_done(self, delay_ms: int = 10_000) -> None:
        """Fade out after delay_ms unless interrupted by a new state transition."""
        def apply():
            if self._transition_id is not None:
                try:
                    self.master.after_cancel(self._transition_id)
                except tk.TclError:
                    pass
            self._transition_id = self.master.after(delay_ms, self._auto_done)
        self._run_on_main(apply)

    def _auto_done(self) -> None:
        self._transition_id = None
        if self.state not in ("hidden", "listening", "summoned"):
            self._set_state_main("done")

    def set_state(self, name: str) -> None:
        if name not in STATES:
            raise ValueError(f"unknown orb state: {name!r}")
        self._run_on_main(lambda: self._set_state_main(name))

    def _set_state_main(self, name: str) -> None:
        if self._closed:
            return
        # Always cancel pending transition & animation timers first (interruptible).
        self._cancel_all_timers()

        self.state = name
        self._state_started = time.monotonic()

        if name == "hidden":
            self._arc_active = False
            self._amp = 0.0
            self._target_amp = 0.0
            self.canvas.itemconfig(self._arc_id, state="hidden")
            self._redraw_circles(scale=1.0, brightness=0.0)
            self._set_alpha(0.0)
            self.win.withdraw()
            self._ensure_queue_poll()
            return

        if name == "summoned":
            self._target_x, self._target_y = self._compute_position()
            self._arc_active = False
            self._amp = 0.0
            self._target_amp = 0.0
            self.canvas.itemconfig(self._arc_id, state="hidden")
            self._set_label("listening…")
            self._set_alpha(0.0)
            self.win.geometry(f"{WIDTH}x{HEIGHT}+{self._target_x}+{self._target_y + SLIDE_OFFSET_PX}")
            self.win.deiconify()
            self.win.lift()
            self._redraw_circles(scale=1.0, brightness=0.2)
            # Never call focus_force()!
        elif name == "listening":
            self._arc_active = False
            self.canvas.itemconfig(self._arc_id, state="hidden")
            if not self._label_text or self._label_text in ("thinking…", "speaking…"):
                self._set_label("listening…")
            self._ensure_visible()
        elif name == "thinking":
            self._target_amp = 0.0
            self._arc_active = True
            self.canvas.itemconfig(self._arc_id, state="normal")
            self._set_label("thinking…")
            self._ensure_visible()
        elif name == "speaking":
            self._arc_active = False
            self.canvas.itemconfig(self._arc_id, state="hidden")
            self._set_label("speaking…")
            self._ensure_visible()
        elif name == "done":
            self._arc_active = False
            self._target_amp = 0.0
            self.canvas.itemconfig(self._arc_id, state="hidden")
            self._set_label("")

        self._anim_id = self.master.after(TICK_MS, self._tick)

    def _ensure_visible(self) -> None:
        if self.win.state() == "withdrawn":
            self._target_x, self._target_y = self._compute_position()
            self.win.geometry(f"{WIDTH}x{HEIGHT}+{self._target_x}+{self._target_y}")
            self.win.deiconify()
            self.win.lift()
        self._set_alpha(ALPHA_TARGET)

    def _set_alpha(self, alpha: float) -> None:
        try:
            self.win.attributes("-alpha", max(0.0, min(1.0, alpha)))
        except tk.TclError:
            pass

    def _redraw_circles(self, scale: float, brightness: float) -> None:
        s = max(1.0, min(RING_MAX_SCALE, scale))
        b = max(0.0, min(1.0, brightness))

        # Outer & middle rings expand with amplitude; core grows subtly.
        outer_r = BASE_OUTER_R * s
        mid_r = BASE_MID_R * (1.0 + (s - 1.0) * 0.72)
        core_r = BASE_CORE_R * (1.0 + (s - 1.0) * 0.18)

        outer_col = _lerp_hex("#1b263c", "#2d4875", b)
        mid_col = _lerp_hex("#2a4470", "#4f7ec4", b)
        core_col = _lerp_hex("#2f5699", "#9ec4ff", 0.35 + 0.65 * b)

        self.canvas.coords(
            self._outer_id,
            CENTER_X - outer_r, CENTER_Y - outer_r,
            CENTER_X + outer_r, CENTER_Y + outer_r,
        )
        self.canvas.coords(
            self._mid_id,
            CENTER_X - mid_r, CENTER_Y - mid_r,
            CENTER_X + mid_r, CENTER_Y + mid_r,
        )
        self.canvas.coords(
            self._core_id,
            CENTER_X - core_r, CENTER_Y - core_r,
            CENTER_X + core_r, CENTER_Y + core_r,
        )
        self.canvas.itemconfig(self._outer_id, fill=outer_col)
        self.canvas.itemconfig(self._mid_id, fill=mid_col)
        self.canvas.itemconfig(self._core_id, fill=core_col)

    def _drain_queue(self) -> None:
        while True:
            try:
                fn = self._queue.get_nowait()
            except queue.Empty:
                break
            try:
                fn()
            except tk.TclError:
                if self._closed:
                    return

    def _tick(self) -> None:
        self._anim_id = None
        if self._closed:
            return

        self._drain_queue()
        if self._closed:
            return

        elapsed = time.monotonic() - self._state_started

        if self.state == "summoned":
            t = min(1.0, (elapsed * 1000.0) / SLIDE_IN_MS)
            eased = 1.0 - (1.0 - t) ** 3  # ease-out cubic
            y = int(self._target_y + SLIDE_OFFSET_PX * (1.0 - eased))
            self.win.geometry(f"{WIDTH}x{HEIGHT}+{self._target_x}+{y}")
            self._set_alpha(ALPHA_TARGET * eased)
            self._redraw_circles(scale=1.0 + 0.1 * (1.0 - eased), brightness=0.35 * eased)
            if t >= 1.0:
                self._set_state_main("listening")
                return

        elif self.state == "listening":
            # Smooth easing: instant jumps look jittery.
            self._amp += (self._target_amp - self._amp) * 0.25
            scale = 1.0 + self._amp * (RING_MAX_SCALE - 1.0)
            self._redraw_circles(scale=scale, brightness=self._amp)

        elif self.state == "thinking":
            self._amp += (0.0 - self._amp) * 0.35
            scale = 1.0 + self._amp * 0.4
            self._redraw_circles(scale=scale, brightness=0.4)
            if self._arc_active:
                self._arc_angle = (self._arc_angle - 12.0) % 360.0
                self.canvas.itemconfig(self._arc_id, start=self._arc_angle)

        elif self.state == "speaking":
            # Fixed 1.6 Hz sine pulse (no mic feed needed).
            wave = 0.5 + 0.5 * math.sin(2.0 * math.pi * 1.6 * elapsed)
            self._amp = wave
            scale = 1.0 + wave * 0.85
            self._redraw_circles(scale=scale, brightness=0.3 + 0.7 * wave)

        elif self.state == "done":
            t = min(1.0, (elapsed * 1000.0) / SLIDE_OUT_MS)
            eased = t * t
            y = int(self._target_y + SLIDE_OFFSET_PX * eased)
            self.win.geometry(f"{WIDTH}x{HEIGHT}+{self._target_x}+{y}")
            self._set_alpha(ALPHA_TARGET * (1.0 - eased))
            self._redraw_circles(scale=1.0, brightness=0.25 * (1.0 - eased))
            if t >= 1.0:
                self._set_state_main("hidden")
                return

        # Keep single 30 fps loop alive (even when hidden, for instant queue draining).
        self._anim_id = self.master.after(TICK_MS, self._tick)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._cancel_all_timers()
        try:
            self.win.destroy()
        except tk.TclError:
            pass
