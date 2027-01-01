"""Jarvis overlay UI: borderless always-on-top window, hotkey summon, thread-safe log."""
from __future__ import annotations

import queue
import threading
import tkinter as tk
from typing import Callable

from .config import Config
from .stt import SpeechRecognizer

HOTKEY = "<Alt-Home>"  # in-app binding when the window is focused
FG = "#e6e6e6"
BG = "#12141a"
ACCENT = "#4f8cff"
IDLE_STATUS = "Alt+Home: talk  •  type below  •  Esc hides"


class OverlayUI:
    """A single always-on-top frameless window showing conversation state.

    All public display methods are thread-safe (mutations dispatch through
    root.after when called from worker threads).
    """

    def __init__(
        self,
        cfg: Config,
        on_text: Callable[[str], None],
        on_stop: Callable[[], None] | None = None,
        on_close: Callable[[], None] | None = None,
        on_summon: Callable[[], None] | None = None,
    ):
        self.cfg = cfg
        self.on_text = on_text
        self.on_stop = on_stop or (lambda: None)
        self.on_close = on_close or (lambda: None)
        self.on_summon = on_summon
        self._listening = False
        self._stop_listening = threading.Event()
        self._recognizer = SpeechRecognizer(cfg)
        self._ui_queue: queue.Queue[Callable[[], None]] = queue.Queue()
        self._typewriter_id: str | None = None
        self._typewriter_remaining = ""
        self._has_partial = False
        self._closed = False
        self._dx = 0
        self._dy = 0

        self.root = tk.Tk()
        self.root.title("Jarvis")
        self.root.configure(bg=BG)
        self.root.attributes("-topmost", True)
        self.root.geometry("+60+60")
        self.root.minsize(420, 260)
        self.root.protocol("WM_DELETE_WINDOW", self.close)

        # frameless + always-on-top, draggable by the top bar chip
        self.root.overrideredirect(True)
        topbar = tk.Frame(self.root, bg=BG)
        topbar.pack(fill="x", padx=4, pady=4)
        topbar.bind("<Button-1>", self._start_move)
        topbar.bind("<B1-Motion>", self._do_move)

        close_btn = tk.Button(
            topbar,
            text="×",
            command=self.close,
            bg=BG,
            fg="#8a93a6",
            activebackground="#232733",
            activeforeground="#ffffff",
            bd=0,
            padx=6,
            font=("Sans", 11, "bold"),
        )
        close_btn.pack(side="right")

        chip = tk.Label(
            topbar,
            text=" JARVIS ",
            bg=ACCENT,
            fg="#ffffff",
            font=("Sans", 10, "bold"),
        )
        chip.pack(side="right", padx=(0, 4))
        chip.bind("<Button-1>", self._start_move)
        chip.bind("<B1-Motion>", self._do_move)

        self.status = tk.Label(
            self.root,
            text=IDLE_STATUS,
            bg=BG,
            fg="#8a93a6",
            font=("Sans", 10),
            anchor="w",
        )
        self.status.pack(fill="x", padx=12)

        self.log = tk.Text(
            self.root,
            bg=BG,
            fg=FG,
            bd=0,
            height=10,
            wrap="word",
            font=("Sans", 12),
            state="disabled",
        )
        self.log.pack(fill="both", expand=True, padx=12, pady=8)
        self.log.tag_config("user", foreground=ACCENT)
        self.log.tag_config("jarvis", foreground=FG)
        self.log.tag_config("muted", foreground="#6b7280")
        self.log.tag_config("partial", foreground="#6b7280")

        self.entry = tk.Entry(
            self.root,
            bg="#1a1d26",
            fg=FG,
            bd=0,
            font=("Sans", 12),
            insertbackground=FG,
        )
        self.entry.pack(fill="x", padx=12, pady=(0, 4))
        self.entry.bind("<Return>", self._submit)
        self.entry.bind("<Escape>", lambda _e: self.root.withdraw())

        btns = tk.Frame(self.root, bg=BG)
        btns.pack(fill="x", padx=12, pady=(0, 10))
        self.mic_btn = tk.Button(
            btns,
            text="🎙  Talk (Alt+Home or click)",
            command=self._toggle_listen,
            bg="#1a1d26",
            fg=FG,
            activebackground="#232733",
            bd=0,
            padx=10,
        )
        self.mic_btn.pack(side="left")

        self.root.bind_all(HOTKEY, lambda _e: self._toggle_listen())
        self.root.bind_all("<Alt-Up>", lambda _e: self.expand())

    # --- thread-safe dispatch ---
    def _on_ui(self, fn: Callable[[], None]) -> None:
        if self._closed:
            return
        if threading.current_thread() is threading.main_thread():
            fn()
        else:
            # Never call root.after() from worker threads — Tcl/Tk can silently drop
            # or corrupt callbacks across threads. Enqueue for the main loop to drain.
            self._ui_queue.put(fn)

    def _drain_ui_queue(self) -> None:
        if self._closed:
            return
        while True:
            try:
                fn = self._ui_queue.get_nowait()
            except queue.Empty:
                break
            try:
                fn()
            except tk.TclError:
                if self._closed:
                    return
        if not self._closed:
            try:
                self.root.after(30, self._drain_ui_queue)
            except tk.TclError:
                pass

    # --- window movement & lifecycle ---
    def _start_move(self, event):
        self._dx, self._dy = event.x, event.y

    def _do_move(self, event):
        self.root.geometry(f"+{event.x_root - self._dx}+{event.y_root - self._dy}")

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._stop_listening.set()
        if self._typewriter_id is not None:
            try:
                self.root.after_cancel(self._typewriter_id)
            except tk.TclError:
                pass
            self._typewriter_id = None
        try:
            self.on_close()
        finally:
            try:
                self.root.destroy()
            except tk.TclError:
                pass

    def expand(self) -> None:
        def apply():
            self.root.deiconify()
            self.root.lift()
        self._on_ui(apply)

    def show_near(self, orb_x: int, orb_y: int, orb_w: int, orb_h: int) -> None:
        """Open the chat panel adjacent to the orb (above it, clamped on-screen)."""
        def apply():
            self.root.update_idletasks()
            pw = max(420, self.root.winfo_width() or 420)
            ph = max(260, self.root.winfo_height() or 260)
            sw = self.root.winfo_screenwidth()
            sh = self.root.winfo_screenheight()
            x = max(12, min(orb_x + orb_w - pw, sw - pw - 12))
            y = orb_y - ph - 10
            if y < 12:
                y = max(12, min(orb_y + orb_h + 10, sh - ph - 12))
            self.root.geometry(f"+{x}+{y}")
            self.root.deiconify()
            self.root.lift()
        self._on_ui(apply)

    # --- conversation log (thread-safe) ---
    def _flush_typewriter(self) -> None:
        if self._typewriter_id is not None:
            try:
                self.root.after_cancel(self._typewriter_id)
            except tk.TclError:
                pass
            self._typewriter_id = None
        if self._typewriter_remaining:
            self.log.configure(state="normal")
            self.log.insert("end", self._typewriter_remaining + "\n", "jarvis")
            self.log.see("end")
            self.log.configure(state="disabled")
            self._typewriter_remaining = ""

    def _clear_partial_unlocked(self) -> None:
        if self._has_partial:
            ranges = self.log.tag_ranges("partial")
            if ranges:
                self.log.delete(ranges[0], ranges[-1])
            self._has_partial = False

    def _append(self, text: str, tag: str) -> None:
        def apply():
            self._flush_typewriter()
            self.log.configure(state="normal")
            self._clear_partial_unlocked()
            self.log.insert("end", text + "\n", tag)
            self.log.see("end")
            self.log.configure(state="disabled")
        self._on_ui(apply)

    def show_partial(self, text: str) -> None:
        """Show/update live partial STT text on a single muted line."""
        def apply():
            self.log.configure(state="normal")
            self._clear_partial_unlocked()
            if text.strip():
                self.log.insert("end", f"  … {text.strip()}\n", "partial")
                self._has_partial = True
                self.log.see("end")
            self.log.configure(state="disabled")
        self._on_ui(apply)

    def clear_partial(self) -> None:
        self.show_partial("")

    def typewriter(
        self,
        text: str,
        chars_per_tick: int = 3,
        on_done: Callable[[], None] | None = None,
    ) -> None:
        """Reveal a Jarvis reply at 2–4 chars per 33 ms tick."""
        step = max(1, min(6, chars_per_tick))

        def start():
            self._flush_typewriter()
            self.log.configure(state="normal")
            self._clear_partial_unlocked()
            self.log.insert("end", "jarvis: ", "jarvis")
            self.log.see("end")
            self.log.configure(state="disabled")
            self._typewriter_remaining = text

            def tick():
                self._typewriter_id = None
                if self._closed:
                    return
                chunk = self._typewriter_remaining[:step]
                self._typewriter_remaining = self._typewriter_remaining[step:]
                self.log.configure(state="normal")
                if chunk:
                    self.log.insert("end", chunk, "jarvis")
                if not self._typewriter_remaining:
                    self.log.insert("end", "\n", "jarvis")
                self.log.see("end")
                self.log.configure(state="disabled")
                if self._typewriter_remaining:
                    self._typewriter_id = self.root.after(33, tick)
                elif on_done:
                    on_done()

            self._typewriter_id = self.root.after(33, tick)

        self._on_ui(start)

    def show_user(self, text: str) -> None:
        self._append(f"you: {text}", "user")

    def show_jarvis(self, text: str) -> None:
        self._append(f"jarvis: {text}", "jarvis")

    def show_status(self, text: str) -> None:
        self._on_ui(lambda: self.status.configure(text=text))

    def set_listening_indicator(self, listening: bool) -> None:
        def apply():
            self._listening = listening
            if listening:
                self.mic_btn.configure(text="🔴  listening… (Alt+Home or click to stop)", fg="#ff6b6b")
            else:
                self.mic_btn.configure(text="🎙  Talk (Alt+Home or click)", fg=FG)
        self._on_ui(apply)

    def show_tool(self, name: str, detail: str = "") -> None:
        compact = " ".join(detail.split())[:80]
        line = f"  ⚙ {name}" + (f": {compact}" if compact else "")
        self._append(line, "muted")

    # --- text input ---
    def _submit(self, _event=None) -> None:
        text = self.entry.get().strip()
        if text:
            self.entry.delete(0, "end")
            self.show_user(text)
            self.on_text(text)

    # --- voice input ---
    def _toggle_listen(self) -> None:
        if self.on_summon is not None:
            self.on_summon()
            return
        if self._listening:
            self._stop_listening.set()
        else:
            self._start_listening()

    def _start_listening(self) -> None:
        if self._listening:
            return
        self._listening = True
        self._stop_listening.clear()
        self.mic_btn.configure(text="🔴  listening… (Alt+Home or click to stop)", fg="#ff6b6b")
        self.show_status("listening…")

        def worker():
            text = ""
            err: str | None = None
            try:
                result = self._recognizer.record_and_transcribe(self._stop_listening)
                text = result.text if result.ok else ""
            except Exception as e:
                err = str(e)

            def done():
                self._listening = False
                self.mic_btn.configure(text="🎙  Talk (Alt+Home or click)", fg=FG)
                if err:
                    self.show_status(f"mic/STT error: {err[:60]}")
                elif text:
                    self.show_status(IDLE_STATUS)
                    self.show_user(text)
                    self.on_text(text)
                else:
                    self.show_status("didn't catch that — try again")

            self._on_ui(done)

        threading.Thread(target=worker, daemon=True).start()

    def run(self) -> None:
        self.root.after(30, self._drain_ui_queue)
        self.root.mainloop()
