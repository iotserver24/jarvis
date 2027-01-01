"""App wiring: UI events -> LLM + built-in/MCP tools, with TTS responses."""
from __future__ import annotations

import threading

from .config import Config
from .llm import LLMClient
from .mcp_client import MCPClient
from .tools import ToolBox
from .tts import Speaker
from .ui import OverlayUI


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
        self.speaker = Speaker(cfg)
        self._turn_lock = threading.Lock()
        self.ui = OverlayUI(
            cfg,
            on_text=self.handle_text,
            on_stop=lambda: None,
            on_close=self.shutdown,
        )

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

    def shutdown(self) -> None:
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
                    return

                self.ui.show_status("thinking…")
                tools = self._collect_tools()
                turn = self.llm.stream_turn(
                    text,
                    tools=tools,
                    on_delta=None,
                )

                for _ in range(max(1, self.cfg.max_tool_rounds)):
                    if not turn.wants_tools:
                        break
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
                    turn = self.llm.stream_turn(None, tools=tools)

                answer = turn.content.strip() or "(no answer)"
                self.ui.show_jarvis(answer)
                self.ui.show_status("Alt+Home: talk  •  type below  •  Esc hides")
                self.speaker.speak(answer)
            except Exception as e:
                self.ui.show_jarvis(f"error: {e}")
                self.ui.show_status("error — check connection/config")
            finally:
                self._turn_lock.release()

        threading.Thread(target=worker, daemon=True).start()


def main() -> None:
    cfg = Config.load()
    app = App(cfg)
    app.ui.run()


if __name__ == "__main__":
    main()
