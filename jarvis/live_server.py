"""Local HTTP + SSE backend driving continuous live voice, LLM streaming, tools, and TTS."""
from __future__ import annotations

import json
import queue
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from .config import Config
from .llm import LLMClient
from .mcp_client import MCPClient
from .stt import SpeechRecognizer
from .tools import ToolBox
from .tts import Speaker

WEB_DIR = Path(__file__).resolve().parent / "web"


class EventHub:
    """Broadcast JSON events to all connected SSE clients."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._clients: list[queue.Queue[dict[str, Any]]] = []
        self.state = "listening"
        self.live_enabled = True
        self.status_text = "Starting…"

    def subscribe(self) -> queue.Queue[dict[str, Any]]:
        q: queue.Queue[dict[str, Any]] = queue.Queue(maxsize=256)
        with self._lock:
            self._clients.append(q)
        q.put({"type": "live", "enabled": self.live_enabled})
        q.put({"type": "state", "state": self.state})
        q.put({"type": "status", "text": self.status_text})
        return q

    def unsubscribe(self, q: queue.Queue[dict[str, Any]]) -> None:
        with self._lock:
            if q in self._clients:
                self._clients.remove(q)

    def publish(self, event: dict[str, Any]) -> None:
        etype = event.get("type")
        if etype == "state":
            if event["state"] == self.state:
                return
            self.state = event["state"]
        elif etype == "live":
            self.live_enabled = bool(event["enabled"])
        elif etype == "status":
            self.status_text = event["text"]
        with self._lock:
            dead: list[queue.Queue[dict[str, Any]]] = []
            for q in self._clients:
                try:
                    q.put_nowait(event)
                except queue.Full:
                    # Drop oldest level/partial frame if a client lags.
                    try:
                        q.get_nowait()
                        q.put_nowait(event)
                    except queue.Empty:
                        dead.append(q)
            for q in dead:
                if q in self._clients:
                    self._clients.remove(q)


class LiveCore:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.hub = EventHub()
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
        self.stt = SpeechRecognizer(cfg)
        self.speaker = Speaker(
            cfg,
            on_start=self._on_tts_start,
            on_end=self._on_tts_end,
        )

        self._shutdown_ev = threading.Event()
        self._pause_mic_ev = threading.Event()
        self._stop_stream_ev = threading.Event()
        self._turn_lock = threading.Lock()
        self._busy_talking = threading.Event()
        self._live_enabled = True
        self._speaking_active = threading.Event()
        self._last_level_ts = 0.0

        threading.Thread(target=self._warmup, daemon=True).start()
        threading.Thread(target=self._voice_loop, daemon=True).start()

    def _warmup(self) -> None:
        parts: list[str] = []
        if self.mcp is not None:
            try:
                self.mcp.start()
                ver = self.mcp.server_info.get("version", "?")
                parts.append(f"desktop v{ver} ({len(self.mcp.tool_names)} tools)")
            except Exception as e:
                parts.append(f"desktop off ({e})")
        try:
            self.stt._load_model()
            parts.append("mic live")
        except Exception as e:
            parts.append(f"mic err ({e})")
        if not self.cfg.has_real_api_key:
            parts.append("missing api_key")
        self.hub.publish({"type": "status", "text": " · ".join(parts) or "ready"})

    def _on_tts_start(self) -> None:
        self._speaking_active.set()
        self._stop_stream_ev.set()
        self.hub.publish({"type": "state", "state": "speaking"})
        self.hub.publish({"type": "partial", "text": ""})

    def _on_tts_end(self) -> None:
        self._speaking_active.clear()
        self.hub.publish({"type": "state", "state": "listening" if self._live_enabled else "idle"})

    def set_live(self, enabled: bool) -> None:
        self._live_enabled = enabled
        self.hub.publish({"type": "live", "enabled": enabled})
        if enabled:
            self._pause_mic_ev.clear()
            if not self._busy_talking.is_set() and not self._speaking_active.is_set():
                self.hub.publish({"type": "state", "state": "listening"})
        else:
            self._pause_mic_ev.set()
            self._stop_stream_ev.set()
            self.hub.publish({"type": "partial", "text": ""})
            if not self._busy_talking.is_set() and not self._speaking_active.is_set():
                self.hub.publish({"type": "state", "state": "paused"})

    def stop_current(self) -> None:
        """Interrupt active TTS playback immediately."""
        self.speaker.stop()
        self._speaking_active.clear()
        self.hub.publish({"type": "partial", "text": ""})
        self.hub.publish({"type": "state", "state": "listening" if self._live_enabled else "idle"})

    def _on_chunk(self, rms: float) -> None:
        now = time.monotonic()
        if now - self._last_level_ts < 0.045:
            return
        self._last_level_ts = now
        self.hub.publish({"type": "level", "rms": round(rms, 5)})

    def _voice_loop(self) -> None:
        while not self._shutdown_ev.is_set():
            if not self._live_enabled or self._pause_mic_ev.is_set() or self._busy_talking.is_set() or self._speaking_active.is_set():
                time.sleep(0.08)
                continue

            self._stop_stream_ev = threading.Event()
            self.hub.publish({"type": "state", "state": "listening"})
            try:
                res = self.stt.stream_utterance(
                    self._stop_stream_ev,
                    on_chunk=self._on_chunk,
                    on_partial=lambda txt: self.hub.publish({"type": "partial", "text": txt}),
                )
            except Exception as e:
                self.hub.publish({"type": "status", "text": f"mic error: {e}"})
                time.sleep(1.5)
                continue

            if self._shutdown_ev.is_set() or not self._live_enabled:
                continue
            if self._busy_talking.is_set() or self._speaking_active.is_set():
                continue
            if res.ok:
                self.hub.publish({"type": "partial", "text": ""})
                self.submit_text(res.text)
                # Give submit_text worker a beat to acquire _busy_talking so we don't double-trigger.
                time.sleep(0.15)

    def _collect_tools(self) -> list[dict[str, Any]]:
        try:
            return self.tools.all_schemas()
        except Exception as e:
            self.hub.publish({"type": "status", "text": f"desktop off ({e})"})
            self.tools.mcp = None
            return self.tools.all_schemas()

    def submit_text(self, text: str) -> None:
        cleaned = text.strip()
        if not cleaned:
            return

        def worker() -> None:
            # Interrupt any ongoing speech when user sends a new turn.
            self.speaker.stop()
            self._speaking_active.clear()
            self._stop_stream_ev.set()

            if not self._turn_lock.acquire(blocking=False):
                self.hub.publish({"type": "status", "text": "still answering previous turn…"})
                return
            self._busy_talking.set()
            try:
                self.hub.publish({"type": "partial", "text": ""})
                self.hub.publish({"type": "user", "text": cleaned})

                if not self.cfg.has_real_api_key:
                    msg = "Please paste your API key into config.json first."
                    self.hub.publish({"type": "assistant_start"})
                    self.hub.publish({"type": "assistant_delta", "text": msg})
                    self.hub.publish({"type": "assistant_done", "text": msg})
                    return

                self.hub.publish({"type": "state", "state": "thinking"})
                tools = self._collect_tools()

                started_stream = False

                def on_delta(chunk: str) -> None:
                    nonlocal started_stream
                    if not started_stream:
                        started_stream = True
                        self.hub.publish({"type": "assistant_start"})
                    self.hub.publish({"type": "assistant_delta", "text": chunk})

                turn = self.llm.stream_turn(cleaned, tools=tools, on_delta=on_delta)

                for _ in range(max(1, self.cfg.max_tool_rounds)):
                    if not turn.wants_tools:
                        break
                    started_stream = False
                    self.hub.publish({"type": "state", "state": "thinking"})
                    pending_images: list[dict[str, str]] = []
                    for call in turn.tool_calls:
                        res = self.tools.execute(call.name, call.arguments)
                        detail = " ".join(res.text.split())[:90]
                        self.hub.publish({"type": "tool", "name": call.name, "detail": detail})
                        self.llm.add_tool_result(call, res.text)
                        if res.images:
                            pending_images.extend(res.images)
                    if pending_images:
                        self.llm.add_image_message(pending_images)
                    turn = self.llm.stream_turn(None, tools=tools, on_delta=on_delta)

                answer = turn.content.strip() or "(no answer)"
                if not started_stream:
                    self.hub.publish({"type": "assistant_start"})
                    self.hub.publish({"type": "assistant_delta", "text": answer})
                self.hub.publish({"type": "assistant_done", "text": answer})

                if self.cfg.tts_enabled:
                    # Hold mic paused across Piper synthesis so we don't flicker back to listening.
                    self._speaking_active.set()
                    self.hub.publish({"type": "state", "state": "speaking"})
                    self.speaker.speak(answer)
                else:
                    self.hub.publish({"type": "state", "state": "listening" if self._live_enabled else "idle"})
            except Exception as e:
                err = f"Error: {e}"
                self.hub.publish({"type": "assistant_start"})
                self.hub.publish({"type": "assistant_delta", "text": err})
                self.hub.publish({"type": "assistant_done", "text": err})
                self.hub.publish({"type": "state", "state": "error"})
            finally:
                self._busy_talking.clear()
                self._turn_lock.release()

        threading.Thread(target=worker, daemon=True).start()

    def shutdown(self) -> None:
        self._shutdown_ev.set()
        self._stop_stream_ev.set()
        self.speaker.stop()
        if self.mcp is not None:
            self.mcp.close()


def _make_handler(core: LiveCore):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, _fmt: str, *_args: Any) -> None:
            return

        def _json(self, code: int, payload: dict[str, Any]) -> None:
            raw = json.dumps(payload).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:
            if self.path in ("/", "/index.html"):
                html = (WEB_DIR / "index.html").read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(html)))
                self.end_headers()
                self.wfile.write(html)
                return

            if self.path == "/events":
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "keep-alive")
                self.end_headers()
                q = core.hub.subscribe()
                try:
                    while not core._shutdown_ev.is_set():
                        try:
                            ev = q.get(timeout=15)
                            data = f"data: {json.dumps(ev)}\n\n".encode("utf-8")
                        except queue.Empty:
                            data = b": ping\n\n"
                        self.wfile.write(data)
                        self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, OSError):
                    pass
                finally:
                    core.hub.unsubscribe(q)
                return

            if self.path == "/health":
                self._json(200, {"ok": True, "state": core.hub.state, "live": core.hub.live_enabled})
                return

            self.send_response(404)
            self.end_headers()

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or "0")
            body = json.loads(self.rfile.read(length).decode("utf-8") or "{}") if length > 0 else {}
            if self.path == "/api/chat":
                core.submit_text(str(body.get("text", "")))
                self._json(200, {"ok": True})
                return
            if self.path == "/api/live":
                core.set_live(bool(body.get("enabled", True)))
                self._json(200, {"ok": True, "live": core.hub.live_enabled})
                return
            if self.path == "/api/stop":
                core.stop_current()
                self._json(200, {"ok": True})
                return
            if self.path == "/api/shutdown":
                self._json(200, {"ok": True})
                threading.Thread(target=lambda: (time.sleep(0.05), core.shutdown(), self.server.shutdown()), daemon=True).start()
                return
            self.send_response(404)
            self.end_headers()

    return Handler


def main() -> None:
    cfg = Config.load()
    core = LiveCore(cfg)
    server = ThreadingHTTPServer(("127.0.0.1", 0), _make_handler(core))
    port = server.server_address[1]
    print(f"READY http://127.0.0.1:{port}/", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        core.shutdown()
        server.server_close()


if __name__ == "__main__":
    main()
