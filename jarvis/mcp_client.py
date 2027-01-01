"""Minimal MCP stdio client: spawn a server, initialize, call tools.

Just enough JSON-RPC for computer-use-linux (see PLAN.md §3.6). Reused by the
ToolBox for screenshots; more desktop tools (click/type/windows) can ride the
same client.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import threading
from pathlib import Path


class MCPError(RuntimeError):
    pass


def _resolve_command(command: str | list[str] | None) -> list[str]:
    if command is None:
        cmd = ["computer-use-linux", "mcp"]
    elif isinstance(command, str):
        cmd = [command, "mcp"]
    else:
        cmd = list(command)
    exe = cmd[0]
    candidate = Path(exe).expanduser()
    if candidate.is_file() and os.access(candidate, os.X_OK):
        cmd[0] = str(candidate)
    elif found := shutil.which(exe):
        cmd[0] = found
    else:
        local_bin = Path.home() / ".local" / "bin" / exe
        if local_bin.is_file() and os.access(local_bin, os.X_OK):
            cmd[0] = str(local_bin)
    return cmd


class MCPStdioClient:
    def __init__(self, command: list[str], env: dict[str, str] | None = None):
        self.command = command
        self._env = env
        self._proc: subprocess.Popen | None = None
        self._lock = threading.RLock()  # reentrant: first request handshakes inside the lock
        self._next_id = 1
        self.server_info: dict = {}

    def _ensure_started(self) -> subprocess.Popen:
        if self._proc is None or self._proc.poll() is not None:
            self._proc = subprocess.Popen(
                self.command,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                env=self._env,
            )
            init = self._request("initialize", {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "jarvis", "version": "0.1"},
            })
            self.server_info = init.get("serverInfo") or {}
            self._notify("notifications/initialized")
        return self._proc

    def _send(self, payload: dict) -> None:
        proc = self._ensure_started()
        assert proc.stdin is not None
        proc.stdin.write((json.dumps(payload) + "\n").encode())
        proc.stdin.flush()

    def _read_message(self) -> dict:
        proc = self._ensure_started()
        assert proc.stdout is not None
        while True:
            line = proc.stdout.readline()
            if not line:
                raise MCPError("MCP server closed the pipe")
            try:
                msg = json.loads(line)
            except json.JSONDecodeError:
                continue
            if "id" in msg:  # skip server-initiated requests/notifications
                return msg

    def _notify(self, method: str, params: dict | None = None) -> None:
        payload: dict = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            payload["params"] = params
        self._send(payload)

    def _request(self, method: str, params: dict | None = None) -> dict:
        self._next_id += 1
        payload: dict = {"jsonrpc": "2.0", "id": self._next_id, "method": method}
        if params is not None:
            payload["params"] = params
        with self._lock:
            self._send(payload)
            while True:
                msg = self._read_message()
                if msg.get("id") == payload["id"]:
                    break
        if "error" in msg:
            raise MCPError(f"{method}: {msg['error']}")
        return msg.get("result", {})

    def call_tool(self, name: str, arguments: dict | None = None) -> list[dict]:
        """Call a tool; returns its content items (text/image/...)."""
        result = self._request("tools/call", {"name": name, "arguments": arguments or {}})
        if result.get("isError"):
            texts = [c.get("text", "") for c in result.get("content", []) if c.get("type") == "text"]
            raise MCPError(f"tool {name} failed: {' '.join(texts)[:300]}")
        return result.get("content", [])

    def close(self) -> None:
        if self._proc and self._proc.poll() is None:
            self._proc.terminate()
        self._proc = None


class MCPToolResult:
    """Flattened tool result for the ToolBox: text plus any images."""

    def __init__(self, content: list[dict]):
        self.text = " ".join(
            c.get("text", "") for c in content if c.get("type") == "text"
        ).strip()
        self.images = [
            {"data": c["data"], "mime_type": c.get("mimeType", "image/png")}
            for c in content
            if c.get("type") == "image" and "data" in c
        ]
        self.is_error = False


class MCPClient:
    """computer-use-linux wrapper the ToolBox talks to.

    Hides the raw protocol client and filters the tool list down to what
    an assistant needs (skip low-level internals like run_batch/setup_*).
    """

    HIDDEN = {"run_batch", "setup_accessibility", "setup_window_targeting",
              "guard_accessibility", "get_diagnostics"}

    def __init__(
        self,
        command: str | list[str] | None = None,
        persist_remote_desktop: bool = True,
    ):
        self._command = _resolve_command(command)
        self._env = os.environ.copy()
        if persist_remote_desktop:
            self._env["COMPUTER_USE_LINUX_PERSIST_REMOTE_DESKTOP"] = "1"
        self._client: MCPStdioClient | None = None
        self._tool_names: set[str] | None = None

    def _ensure(self) -> MCPStdioClient:
        if self._client is None:
            self._client = MCPStdioClient(self._command, env=self._env)
        return self._client

    @property
    def server_info(self) -> dict:
        if self._client is None:
            return {}
        return self._client.server_info

    @property
    def tool_names(self) -> set[str]:
        return {n for n in self._raw_names() if n not in self.HIDDEN}

    def start(self) -> None:
        self._ensure()._ensure_started()
        self._raw_names()

    def _raw_names(self) -> set[str]:
        if self._tool_names is None:
            result = self._ensure()._request("tools/list", {})
            self._tool_names = {t["name"] for t in result.get("tools", [])}
        return self._tool_names

    def has_tool(self, name: str) -> bool:
        return name in self._raw_names() and name not in self.HIDDEN

    def openai_tools(self) -> list[dict]:
        """MCP tools as OpenAI function schemas (minus hidden internals)."""
        result = self._ensure()._request("tools/list", {})
        return [
            {"type": "function", "function": {
                "name": t["name"],
                "description": t.get("description", ""),
                "parameters": t.get("inputSchema", {"type": "object", "properties": {}}),
            }}
            for t in result.get("tools", [])
            if t["name"] not in self.HIDDEN
        ]

    def call_tool(self, name: str, arguments: dict | None = None) -> MCPToolResult:
        return MCPToolResult(self._ensure().call_tool(name, arguments))

    def close(self) -> None:
        if self._client is not None:
            self._client.close()
            self._client = None
