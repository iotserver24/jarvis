"""Tools the LLM can call: shell, apps, screen vision, files, plus MCP computer-use."""
from __future__ import annotations

import base64
import json
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import requests

from .config import Config
from .mcp_client import MCPStdioClient

# --- built-in tool schemas (OpenAI function-calling format) -----------------

TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "run_shell",
            "description": "Run a shell command on the user's laptop and return stdout/stderr. "
                           "Working directory is the user's home. Ask before destructive actions.",
            "parameters": {
                "type": "object",
                "properties": {
                    "command": {"type": "string", "description": "The bash command to run"},
                    "timeout_sec": {"type": "integer", "description": "Timeout in seconds (default 30, max 300)"},
                },
                "required": ["command"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "open_app",
            "description": "Open a desktop application by name (e.g. 'firefox', 'code', 'spotify').",
            "parameters": {
                "type": "object",
                "properties": {"name": {"type": "string"}},
                "required": ["name"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "look_at_screen",
            "description": "Take a screenshot and answer a question about what is currently on the user's screen.",
            "parameters": {
                "type": "object",
                "properties": {
                    "question": {"type": "string", "description": "What to look for or answer about the screen"},
                },
                "required": ["question"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_file",
            "description": "Read a text file (max ~50 KB).",
            "parameters": {
                "type": "object",
                "properties": {"path": {"type": "string"}},
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "write_file",
            "description": "Create or overwrite a text file with content.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "content": {"type": "string"},
                },
                "required": ["path", "content"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_dir",
            "description": "List a directory's contents.",
            "parameters": {
                "type": "object",
                "properties": {"path": {"type": "string", "description": "Defaults to home"}},
                "required": [],
            },
        },
    },
]

BUILTIN_NAMES = frozenset(t["function"]["name"] for t in TOOLS)

# --- implementations ---------------------------------------------------------

MAX_OUTPUT = 8000


def _clip(text: str, limit: int = MAX_OUTPUT) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n... [truncated, {len(text)} chars total]"


@dataclass
class ToolResult:
    text: str
    needs_confirmation: bool = False
    images: list[dict[str, str]] = field(default_factory=list)


class ToolBox:
    def __init__(self, cfg: Config, mcp: MCPClient | None = None):
        self.cfg = cfg
        self.mcp = mcp
        self.last_shell_command: str | None = None

    def all_schemas(self) -> list[dict[str, Any]]:
        schemas = list(TOOLS)
        if self.mcp is not None:
            for tool in self.mcp.openai_tools():
                name = tool["function"]["name"]
                if name not in BUILTIN_NAMES:
                    schemas.append(tool)
        return schemas

    def execute(self, name: str, arguments: str) -> ToolResult:
        """Run a built-in or MCP tool call."""
        try:
            args = json.loads(arguments) if arguments.strip() else {}
        except json.JSONDecodeError:
            return ToolResult("error: arguments were not valid JSON")

        if name == "run_shell":
            return ToolResult(self.run_shell(args.get("command", ""), int(args.get("timeout_sec", 30))), True)
        if name == "open_app":
            return ToolResult(self.open_app(args.get("name", "")), True)
        if name == "look_at_screen":
            return ToolResult(self.look_at_screen(args.get("question", "describe the screen")))
        if name == "read_file":
            return ToolResult(self.read_file(args.get("path", "")))
        if name == "write_file":
            return ToolResult(self.write_file(args.get("path", ""), args.get("content", "")), True)
        if name == "list_dir":
            return ToolResult(self.list_dir(args.get("path") or str(Path.home())))

        if self.mcp is not None and self.mcp.has_tool(name):
            try:
                res = self.mcp.call_tool(name, args)
                prefix = "error: " if res.is_error else ""
                return ToolResult(
                    text=_clip(prefix + res.text),
                    needs_confirmation=name in {"click", "drag", "type_text", "press_key", "run_batch"},
                    images=res.images,
                )
            except Exception as e:
                return ToolResult(f"error: MCP tool '{name}' failed: {e}")

        return ToolResult(f"error: unknown tool {name}")

    def run_shell(self, command: str, timeout_sec: int = 30) -> str:
        self.last_shell_command = command
        timeout = max(1, min(timeout_sec, 300))
        try:
            proc = subprocess.run(
                ["bash", "-lc", command],
                capture_output=True,
                text=True,
                timeout=timeout,
                cwd=str(Path.home()),
            )
            out = f"exit={proc.returncode}\nstdout:\n{_clip(proc.stdout)}"
            if proc.stderr:
                out += f"\nstderr:\n{_clip(proc.stderr, 1500)}"
            return out
        except subprocess.TimeoutExpired:
            return f"error: command timed out after {timeout}s"
        except Exception as e:
            return f"error: {e}"

    def open_app(self, name: str) -> str:
        exe = shutil.which(name)
        if exe is None:
            return f"error: '{name}' not found on PATH"
        subprocess.Popen([exe], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return f"opened {name}"

    def _capture_screenshot_b64(self) -> tuple[str | None, str | None, str | None]:
        """Return (base64_data, mime_type, error)."""
        # Primary: computer-use-linux MCP (verified on GNOME Shell 51.2 via portal/shell).
        if self.mcp is not None and self.mcp.has_tool("screenshot"):
            try:
                res = self.mcp.call_tool("screenshot", {})
                if res.images:
                    return res.images[0]["data"], res.images[0].get("mime_type", "image/png"), None
            except Exception:
                pass  # fall through to CLI screenshot fallbacks

        # Fallbacks: grim (Wayland), gnome-screenshot (if installed).
        candidates = [
            ["grim", "-"],
            ["gnome-screenshot", "-f", "-"],
        ]
        tried: list[str] = []
        for cmd in candidates:
            if shutil.which(cmd[0]) is None:
                continue
            tried.append(cmd[0])
            try:
                proc = subprocess.run(cmd, capture_output=True, timeout=15)
                if proc.returncode == 0 and proc.stdout:
                    return base64.b64encode(proc.stdout).decode(), "image/png", None
            except Exception:
                continue
        return None, None, f"error: could not capture screen (tried MCP screenshot, {', '.join(tried) or 'no CLI fallback installed'})"

    def look_at_screen(self, question: str) -> str:
        b64, mime, err = self._capture_screenshot_b64()
        if err or not b64:
            return err or "error: screenshot failed"
        try:
            resp = requests.post(
                self.cfg.base_url.rstrip("/") + "/chat/completions",
                headers={
                    "Authorization": f"Bearer {self.cfg.api_key}",
                    "Content-Type": "application/json",
                },
                json={
                    "model": self.cfg.model,
                    "messages": [
                        {"role": "user", "content": [
                            {"type": "text", "text": question},
                            {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}},
                        ]},
                    ],
                    # vision prompts run long on this model: give the reasoning
                    # phase room, else finish_reason=length cuts it off empty
                    "max_tokens": 2000,
                },
                timeout=120,
            )
            resp.raise_for_status()
            msg = resp.json()["choices"][0]["message"]
            # this model can put the whole vision answer in reasoning with
            # content empty — fall back rather than reporting "(no answer)"
            answer = msg.get("content") or msg.get("reasoning") or msg.get("reasoning_content") or "(no answer)"
            return _clip(answer)
        except Exception as e:
            return f"error: vision request failed: {e}"

    def read_file(self, path: str) -> str:
        try:
            p = Path(path).expanduser()
            text = p.read_text(errors="replace")
            return _clip(text)
        except Exception as e:
            return f"error: {e}"

    def write_file(self, path: str, content: str) -> str:
        try:
            p = Path(path).expanduser()
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(content)
            return f"wrote {p} ({len(content)} chars)"
        except Exception as e:
            return f"error: {e}"

    def list_dir(self, path: str) -> str:
        try:
            p = Path(path).expanduser()
            entries = sorted(p.iterdir(), key=lambda e: (e.is_file(), e.name.lower()))
            lines = [f"{e.name}/" if e.is_dir() else e.name for e in entries[:200]]
            return "\n".join(lines) or "(empty)"
        except Exception as e:
            return f"error: {e}"
