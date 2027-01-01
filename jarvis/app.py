"""App wiring: summon orb + chat UI -> LLM + built-in/MCP tools, with TTS responses."""
from __future__ import annotations

import threading

from .config import Config
from .llm import LLMClient
from .mcp_client import MCPClient
from .orb import SummonOrb
from .tools import ToolBox
from .tts import Speaker
from .ui import IDLE_STATUS, OverlayUI


class App:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.llm = LLMClient(cfg)
        self.mcp: MCPClient | None = (
            MCPClient(
                command=cfg.computer_use_bin,
                persist_remote_desktop=cfg.persist_remote_desktop,
            )
            if cfg.computer_use_enabled
            else None
        )
        self.tools = ToolBox(cfg, mcp=self.mcp)
        self.speaker = Speaker(
            cfg,
            on_start=self._on_tts_start,
            on_end=self._on_tts_end,
        )
        self._turn_lock = threading.Lock()
        self._listen_lock = threading.Lock()
        self._recorder_thread: threading.Thread | None = None
        self._stop_listening = threading.Event()
        self._cancel_listening = threading.Event()
        self._listening = False

        self.ui = OverlayUI(
            cfg,
            on_text=self.handle_text,
            on_stop=self.dismiss,
            on_close=self.shutdown,
            on_summon=self.summon_toggle,
            on_expand=self.expand_chat,
        )
        self.orb = SummonOrb(
            self.ui.root,
            on_dismiss=self.dismiss,
            on_expand=self.expand_chat,
        )
        self.orb.win.bind("<Alt-Up>", lambda _e: self.expand_chat())

        if self.mcp is not None:
            threading.Thread(target=self._warmup_mcp, daemon=True).start()
        if not cfg.has_real_api_key:
            self.ui.show_status("set api_key in config.json to enable LLM replies")

    def _warmup_mcp(self) -> None:
        if self.mcp is None:
            return
        try:
            self.mcp.start()
            count = len(self.mcp.tool_names)
            ver = self.mcp.server_info.get("version", "?")
            self.ui.show_tool("computer-use", f"ready (v{ver}, {count} tools)")
        except Exception as e:
            self.ui.show_tool("computer-use", f"unavailable ({e})")

    def _on_tts_start(self) -> None:
        self.orb.set_state("speaking")

    def _on_tts_end(self) -> None:
        self.orb.after(
            0,
            lambda: self.orb.set_state("done") if self.orb.state == "speaking" else None,
        )

    def expand_chat(self) -> None:
        self.ui.show_near(*self.orb.get_geometry())

    def summon_toggle(self) -> None:
        """Toggle voice summon via orb. Never spawns duplicate recorder threads."""
        with self._listen_lock:
            if self._listening:
                self._stop_listening.set()
                return
            if self._recorder_thread is not None and self._recorder_thread.is_alive():
                # Previous recorder is still unwinding; don't duplicate threads.
                self._stop_listening.set()
                return
            self._listening = True
            self._stop_listening = threading.Event()
            self._cancel_listening = threading.Event()
            stop_ev = self._stop_listening
            cancel_ev = self._cancel_listening

        self.speaker.stop()
        self.ui.set_listening_indicator(True)
        self.ui.show_status("listening…")
        self.orb.summon()

        def worker():
            text = ""
            err: str | None = None
            cancelled = False
            try:
                result = self.ui._recognizer.record_and_transcribe(
                    stop_ev,
                    on_chunk=self.orb.on_audio_chunk,
                    cancel_event=cancel_ev,
                )
                cancelled = cancel_ev.is_set()
                text = result.text if (result.ok and not cancelled) else ""
            except Exception as e:
                cancelled = cancel_ev.is_set()
                err = str(e)
            finally:
                with self._listen_lock:
                    self._listening = False
                    self._recorder_thread = None

            self.ui.set_listening_indicator(False)
            self.ui.clear_partial()
            if cancelled:
                self.ui.show_status(IDLE_STATUS)
                return
            if err:
                self.ui.show_status(f"mic/STT error: {err[:60]}")
                self.orb.set_state("done")
            elif text:
                self.orb.set_partial(text)
                self.ui.show_status(IDLE_STATUS)
                self.ui.show_user(text)
                self.handle_text(text)
            else:
                self.ui.show_status("didn't catch that — try again")
                self.orb.set_state("done")

        thread = threading.Thread(target=worker, daemon=True)
        with self._listen_lock:
            self._recorder_thread = thread
        thread.start()

    def dismiss(self) -> None:
        """Stop recording (without submitting) and halt TTS immediately."""
        self._cancel_listening.set()
        self._stop_listening.set()
        self.speaker.stop()
        self.ui.set_listening_indicator(False)
        self.ui.clear_partial()
        self.ui.show_status(IDLE_STATUS)

    def shutdown(self) -> None:
        self.dismiss()
        self.orb.close()
        if self.mcp is not None:
            self.mcp.close()

    def _collect_tools(self) -> list[dict]:
        try:
            return self.tools.all_schemas()
        except Exception as e:
            self.ui.show_tool("computer-use", f"unavailable ({e})")
            self.tools.mcp = None
            return self.tools.all_schemas()

    def handle_text(self, text: str) -> None:
        """Dispatch one user turn on a worker thread; stream the reply."""
        def worker():
            if not self._turn_lock.acquire(blocking=False):
                self.ui.show_status("busy — wait for current reply")
                return
            try:
                if not self.cfg.has_real_api_key:
                    self.ui.show_jarvis("Please paste your API key into config.json first.")
                    self.orb.schedule_done(10_000)
                    return

                self.ui.show_status("thinking…")
                self.orb.set_state("thinking")
                tools = self._collect_tools()

                arc_stopped = False

                def on_delta(_chunk: str) -> None:
                    nonlocal arc_stopped
                    if not arc_stopped:
                        arc_stopped = True
                        self.orb.stop_thinking_arc()
                        self.expand_chat()

                turn = self.llm.stream_turn(
                    text,
                    tools=tools,
                    on_delta=on_delta,
                )

                for _ in range(max(1, self.cfg.max_tool_rounds)):
                    if not turn.wants_tools:
                        break
                    # Restart thinking arc while tools + follow-up execute.
                    arc_stopped = False
                    self.orb.set_state("thinking")
                    pending_images: list[dict[str, str]] = []
                    for call in turn.tool_calls:
                        self.ui.show_status(f"running {call.name}…")
                        res = self.tools.execute(call.name, call.arguments)
                        self.ui.show_tool(call.name, res.text)
                        self.llm.add_tool_result(call, res.text)
                        if res.images:
                            pending_images.extend(res.images)
                    if pending_images:
                        self.llm.add_image_message(pending_images)
                    self.ui.show_status("thinking…")
                    turn = self.llm.stream_turn(None, tools=tools, on_delta=on_delta)

                answer = turn.content.strip() or "(no answer)"
                self.orb.stop_thinking_arc()
                self.expand_chat()
                self.ui.typewriter(answer)
                self.ui.show_status(IDLE_STATUS)
                if self.cfg.tts_enabled:
                    self.speaker.speak(answer)
                else:
                    self.orb.schedule_done(10_000)
            except Exception as e:
                self.ui.show_jarvis(f"error: {e}")
                self.ui.show_status("error — check connection/config")
                self.orb.set_state("done")
            finally:
                self._turn_lock.release()

        threading.Thread(target=worker, daemon=True).start()


def main() -> None:
    import os
    import shutil
    import subprocess
    import sys
    from pathlib import Path

    if "--legacy" not in sys.argv:
        sys_py = shutil.which("python3", path="/usr/bin") or "/usr/bin/python3"
        shell = Path(__file__).resolve().parent / "gtk_shell.py"
        if Path(sys_py).is_file() and shell.is_file():
            check = subprocess.run(
                [sys_py, "-c", "import gi; gi.require_version('Gtk','4.0'); gi.require_version('WebKit','6.0')"],
                capture_output=True,
            )
            if check.returncode == 0:
                os.execv(sys_py, [sys_py, str(shell)])

    cfg = Config.load()
    app = App(cfg)
    app.ui.run()


if __name__ == "__main__":
    main()
