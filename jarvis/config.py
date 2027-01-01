"""Configuration, loaded from config.json next to the package (or ~/.config/jarvis)."""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, fields
from pathlib import Path

DEFAULT_SYSTEM_PROMPT = (
    "You are Jarvis, a personal assistant running on the user's Linux laptop (Fedora GNOME Wayland). "
    "You can see and operate their desktop via computer-use tools (AT-SPI accessibility trees, "
    "windows, screenshots, clicks, typing, keys, scrolling), run shell commands, open applications, "
    "and manage files through the provided tools. Be concise and direct in spoken-style answers. "
    "When the user asks you to do something on the machine, use the tools rather than "
    "describing how. For GUI tasks, prefer listing windows or inspecting app state (AT-SPI) "
    "before blind clicks, and confirm destructive actions before running them."
)


@dataclass
class Config:
    # LLM (OpenAI-compatible)
    base_url: str = "https://api.openscale.so/v1"
    api_key: str = ""
    model: str = "deepseek/deepseek-v4.1-flash-abliterated"
    system_prompt: str = DEFAULT_SYSTEM_PROMPT
    history_messages: int = 20  # pairs of user/assistant kept in context
    max_tool_rounds: int = 12  # max sequential tool rounds per user turn

    # Voice
    stt_model: str = "en-es-it-pt"  # tinyasr model family id (covers English)
    stt_language: str = "en"
    tts_voice: str = "en_US-lessac-medium"
    mic_device: int | None = None  # sounddevice device index, None = default
    tts_enabled: bool = True
    stt_threads: int = 4

    # Computer use (MCP)
    computer_use_enabled: bool = True
    computer_use_bin: str = "computer-use-linux"
    persist_remote_desktop: bool = True

    # Behavior
    confirm_shell: bool = True  # show shell commands in UI when running

    @property
    def has_real_api_key(self) -> bool:
        key = self.api_key.strip()
        if not key:
            return False
        upper = key.upper()
        if "PASTE-YOUR-KEY" in upper or "YOUR-KEY-HERE" in upper or upper == "PLACEHOLDER":
            return False
        return True

    @classmethod
    def load(cls) -> "Config":
        candidates: list[Path] = []
        env_path = os.environ.get("JARVIS_CONFIG", "").strip()
        if env_path:
            candidates.append(Path(env_path).expanduser())
        candidates.extend([
            Path.home() / ".config" / "jarvis" / "config.json",
            Path(__file__).resolve().parent.parent / "config.json",
        ])
        valid = {f.name for f in fields(cls)}
        for path in candidates:
            if path.is_file():
                data = json.loads(path.read_text())
                filtered = {k: v for k, v in data.items() if k in valid}
                return cls(**filtered)
        return cls()
