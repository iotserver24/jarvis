"""OpenAI-compatible chat client with streaming, tool-calling, and image follow-ups."""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Callable

import requests

from .config import Config


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: str  # raw JSON string, may arrive split across deltas


@dataclass
class AssistantTurn:
    content: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)
    reasoning: str = ""  # reasoning models may emit this separately

    @property
    def wants_tools(self) -> bool:
        return bool(self.tool_calls)


@dataclass
class Message:
    role: str
    content: str | list[dict[str, Any]] | None = None
    tool_calls: list[ToolCall] | None = None
    tool_call_id: str | None = None  # for role="tool"

    def to_api(self) -> dict[str, Any]:
        out: dict[str, Any] = {"role": self.role}
        if self.content is not None:
            out["content"] = self.content
        if self.tool_calls:
            out["tool_calls"] = [
                {
                    "id": c.id,
                    "type": "function",
                    "function": {"name": c.name, "arguments": c.arguments},
                }
                for c in self.tool_calls
            ]
        if self.tool_call_id is not None:
            out["tool_call_id"] = self.tool_call_id
        return out


class LLMClient:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.history: list[Message] = []

    def _payload(self, user_text: str | None, tools: list[dict]) -> dict[str, Any]:
        messages: list[dict[str, Any]] = [
            {"role": "system", "content": self.cfg.system_prompt}
        ]
        messages += [m.to_api() for m in self.history]
        if user_text:  # None on tool-result follow-up rounds
            messages.append({"role": "user", "content": user_text})
        payload: dict[str, Any] = {
            "model": self.cfg.model,
            "messages": messages,
            "stream": True,
        }
        if tools:
            payload["tools"] = tools
        return payload

    def stream_turn(
        self,
        user_text: str | None,
        tools: list[dict],
        on_delta: Callable[[str], None] | None = None,
    ) -> AssistantTurn:
        """Send user_text (None after tool results), stream the reply. Calls on_delta with each text piece."""
        turn = AssistantTurn()
        partial_calls: dict[int, dict[str, str]] = {}

        with requests.post(
            self.cfg.base_url.rstrip("/") + "/chat/completions",
            headers={
                "Authorization": f"Bearer {self.cfg.api_key}",
                "Content-Type": "application/json",
            },
            json=self._payload(user_text, tools),
            stream=True,
            timeout=(10, 300),
        ) as resp:
            resp.raise_for_status()
            for line in resp.iter_lines():
                if not line:
                    continue
                line = line.decode("utf-8", errors="replace")
                if not line.startswith("data: "):
                    continue
                data = line[len("data: "):]
                if data.strip() == "[DONE]":
                    break
                try:
                    chunk = json.loads(data)
                except json.JSONDecodeError:
                    continue
                choices = chunk.get("choices") or []
                if not choices:
                    continue
                delta = choices[0].get("delta") or {}
                if text := delta.get("content"):
                    turn.content += text
                    if on_delta:
                        on_delta(text)
                if reasoning := delta.get("reasoning") or delta.get("reasoning_content"):
                    turn.reasoning += reasoning
                for tc in delta.get("tool_calls") or []:
                    idx = tc.get("index", 0)
                    slot = partial_calls.setdefault(idx, {"id": "", "name": "", "arguments": ""})
                    if tc_id := tc.get("id"):
                        slot["id"] = tc_id
                    fn = tc.get("function") or {}
                    if name := fn.get("name"):
                        slot["name"] = name
                    if args := fn.get("arguments"):
                        slot["arguments"] += args

        for idx in sorted(partial_calls):
            slot = partial_calls[idx]
            if slot["name"]:
                turn.tool_calls.append(
                    ToolCall(
                        id=slot["id"] or f"call_{idx}",
                        name=slot["name"],
                        arguments=slot["arguments"],
                    )
                )

        self._remember(user_text, turn)
        return turn

    def _trim_history(self) -> None:
        max_msgs = max(2, self.cfg.history_messages * 2)
        if len(self.history) <= max_msgs:
            return
        # Trim at a user-message boundary so we never leave orphaned role="tool" messages.
        cut = len(self.history) - max_msgs
        for i in range(cut, len(self.history)):
            if self.history[i].role == "user":
                self.history = self.history[i:]
                return
        self.history = self.history[-max_msgs:]

    def _remember(self, user_text: str | None, turn: AssistantTurn) -> None:
        if user_text:
            self.history.append(Message(role="user", content=user_text))
        self.history.append(
            Message(
                role="assistant",
                content=turn.content or None,
                tool_calls=turn.tool_calls or None,
            )
        )
        self._trim_history()

    def add_tool_result(self, call: ToolCall, result: str) -> None:
        self.history.append(Message(role="tool", content=result, tool_call_id=call.id))

    def add_image_message(self, images: list[dict[str, str]], note: str = "Here are the screenshot(s) returned by the tool call(s).") -> None:
        """Append a multimodal user message after tool results so strict OpenAI providers accept images."""
        if not images:
            return
        parts: list[dict[str, Any]] = [{"type": "text", "text": note}]
        for img in images:
            mime = img.get("mime_type", "image/png")
            data = img.get("data", "")
            if data:
                parts.append({
                    "type": "image_url",
                    "image_url": {"url": f"data:{mime};base64,{data}"},
                })
        if len(parts) > 1:
            self.history.append(Message(role="user", content=parts))
            self._trim_history()
