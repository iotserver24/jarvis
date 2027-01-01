#!/usr/bin/python3
"""Native GTK4 + WebKitGTK 6.0 translucent glass shell for Jarvis Live."""
from __future__ import annotations

import os
import signal
import subprocess
import sys
from pathlib import Path

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
gi.require_version("WebKit", "6.0")
from gi.repository import Gdk, GLib, Gtk, WebKit  # noqa: E402

PROJECT_ROOT = Path(__file__).resolve().parent.parent
VENV_PYTHON = PROJECT_ROOT / ".venv" / "bin" / "python"


class JarvisShell(Gtk.Application):
    def __init__(self, url: str, backend_proc: subprocess.Popen | None = None):
        super().__init__(application_id="dev.jarvis.live")
        self.url = url
        self.backend_proc = backend_proc
        self.win: Gtk.ApplicationWindow | None = None

    def do_activate(self) -> None:
        if self.win is not None:
            self.win.present()
            return

        css = Gtk.CssProvider()
        css.load_from_data(b"window, window.background { background: transparent; }")
        Gtk.StyleContext.add_provider_for_display(
            Gdk.Display.get_default(),
            css,
            Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION,
        )

        win = Gtk.ApplicationWindow(application=self)
        win.set_title("Jarvis")
        win.set_decorated(False)
        win.set_default_size(400, 560)
        win.set_resizable(True)
        self.win = win

        content_mgr = WebKit.UserContentManager()
        content_mgr.register_script_message_handler("win")
        content_mgr.connect("script-message-received::win", self._on_win_msg)

        settings = WebKit.Settings()
        settings.set_enable_developer_extras(False)

        web = WebKit.WebView(user_content_manager=content_mgr, settings=settings)
        rgba = Gdk.RGBA()
        rgba.red = rgba.green = rgba.blue = rgba.alpha = 0.0
        web.set_background_color(rgba)
        web.load_uri(self.url)

        win.set_child(web)
        win.connect("close-request", self._on_close)
        win.present()

    def _on_win_msg(self, _mgr, value) -> None:
        msg = value.to_string() if hasattr(value, "to_string") else str(value)
        if self.win is None:
            return
        if msg == "close":
            self._cleanup()
            self.quit()
        elif msg == "hide":
            self.win.minimize()
        elif msg == "drag":
            surface = self.win.get_surface()
            if surface is not None and hasattr(surface, "begin_move"):
                # Best-effort drag on Wayland compositors that accept surface move.
                display = Gdk.Display.get_default()
                seat = display.get_default_seat() if display else None
                pointer = seat.get_pointer() if seat else None
                if pointer is not None:
                    try:
                        surface.begin_move(pointer, 1, 0, 0, Gdk.CURRENT_TIME)
                    except Exception:
                        pass

    def _on_close(self, _win) -> bool:
        self._cleanup()
        return False

    def _cleanup(self) -> None:
        if self.backend_proc is not None and self.backend_proc.poll() is None:
            try:
                self.backend_proc.terminate()
                self.backend_proc.wait(timeout=2)
            except Exception:
                try:
                    self.backend_proc.kill()
                except Exception:
                    pass


def main() -> None:
    if len(sys.argv) > 1 and sys.argv[1].startswith("http"):
        app = JarvisShell(sys.argv[1])
        app.run(None)
        return

    env = os.environ.copy()
    backend = subprocess.Popen(
        [str(VENV_PYTHON), "-m", "jarvis.live_server"],
        stdout=subprocess.PIPE,
        stderr=sys.stderr,
        text=True,
        cwd=str(PROJECT_ROOT),
        env=env,
    )
    url = None
    assert backend.stdout is not None
    for line in backend.stdout:
        line = line.strip()
        if line.startswith("READY "):
            url = line[len("READY "):].strip()
            break
    if not url:
        backend.terminate()
        print("Failed to start jarvis.live_server", file=sys.stderr)
        sys.exit(1)

    app = JarvisShell(url, backend_proc=backend)
    signal.signal(signal.SIGINT, lambda *_: (app._cleanup(), app.quit()))
    try:
        app.run(None)
    finally:
        app._cleanup()


if __name__ == "__main__":
    main()
