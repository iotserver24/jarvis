"""Minimal MCP stdio client: spawn a server, initialize, call tools.

Just enough JSON-RPC for computer-use-linux (see PLAN.md §3.6). Reused by the
ToolBox for screenshots; more desktop tools (click/type/windows) can ride the
same client.
"""
from __future__ import annotations

import json
import subprocess
import threading


class MCPError(RuntimeError):
    pass


class MCPStdioClient:
    def __init__(self, command: list[str]):
        self.command = command
        self._proc: subprocess.Popen | None = None
        self._lock = threading.Lock()  # one request at a time on the pipe
        self._next_id = 1

    def _ensure_started(self) -> subprocess.Popen:
        if self._proc is None or self._proc.poll() is not None:
            self._proc = subprocess.Popen(
                self.command,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
            )
            self._request("initialize", {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "jarvis", "version": "0.1"},
            })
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
            msg = json.loads(line)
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
