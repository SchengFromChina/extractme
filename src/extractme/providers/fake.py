"""Deterministic fake provider for tests, demos and offline development.

A script is either a list of turns consumed in order, or a callback receiving
the request and returning a turn.  Streaming is chunked so the agent loop and
TUI exercise the same incremental path as a real provider.
"""

from __future__ import annotations

import json
import re
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from typing import Any

from .base import (
    Capabilities,
    ChatRequest,
    Delta,
    ToolCall,
    Usage,
    estimate_cost,
)


@dataclass(slots=True)
class FakeTurn:
    text: str = ""
    reasoning: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)
    finish_reason: str = "stop"
    usage: Usage | None = None


Responder = Callable[[ChatRequest], FakeTurn]


class FakeProvider:
    name = "fake"

    def __init__(
        self,
        script: list[FakeTurn] | None = None,
        *,
        responder: Responder | None = None,
        chunk_size: int = 24,
        context_window: int = 64_000,
    ):
        self.script = list(script or [])
        self.responder = responder
        self.chunk_size = chunk_size
        self.context_window = context_window
        self.calls: list[ChatRequest] = []

    def _next(self, req: ChatRequest) -> FakeTurn:
        if self.responder is not None:
            return self.responder(req)
        if self.script:
            return self.script.pop(0)
        return FakeTurn(text="分析完成。")

    async def stream(self, req: ChatRequest) -> AsyncIterator[Delta]:
        self.calls.append(req)
        turn = self._next(req)
        if turn.reasoning:
            for i in range(0, len(turn.reasoning), self.chunk_size):
                yield Delta(type="reasoning", text=turn.reasoning[i : i + self.chunk_size])
        if turn.text:
            for i in range(0, len(turn.text), self.chunk_size):
                yield Delta(type="text", text=turn.text[i : i + self.chunk_size])
        for index, call in enumerate(turn.tool_calls):
            yield Delta(
                type="tool_call",
                tool_index=index,
                tool_id=call.id or f"call_{index}",
                tool_name=call.name,
                tool_args_delta=call.arguments,
            )
        usage = turn.usage or Usage(
            prompt_tokens=max(1, sum(len(m.content) for m in req.messages) // 4),
            completion_tokens=max(1, (len(turn.text) + sum(len(c.arguments) for c in turn.tool_calls)) // 4),
        )
        usage.total_tokens = usage.prompt_tokens + usage.completion_tokens
        usage.cost_usd = estimate_cost(req.model, usage.prompt_tokens, usage.completion_tokens)
        yield Delta(type="usage", usage=usage)
        yield Delta(type="finish", finish_reason=turn.finish_reason)

    async def capabilities(self, model: str | None = None) -> Capabilities:
        return Capabilities(model=model or "fake", context_window=self.context_window)

    async def aclose(self) -> None:
        return None


class JsonResponder:
    """Convenience responder that routes on a marker in the system prompt."""

    def __init__(self, routes: dict[str, FakeTurn], default: FakeTurn | None = None):
        self.routes = routes
        self.default = default or FakeTurn(text="分析完成。")

    def __call__(self, req: ChatRequest) -> FakeTurn:
        system = req.messages[0].content if req.messages else ""
        for marker, turn in self.routes.items():
            if marker in system:
                return turn
        return self.default


def tool_turn(name: str, **arguments: Any) -> FakeTurn:
    return FakeTurn(
        tool_calls=[ToolCall(id=f"call_{name}", name=name, arguments=json.dumps(arguments, ensure_ascii=False))]
    )


def json_turn(payload: dict[str, Any]) -> FakeTurn:
    return FakeTurn(text=json.dumps(payload, ensure_ascii=False))


_JSON_BLOCK = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.DOTALL)


def extract_json(text: str) -> dict[str, Any] | None:
    match = _JSON_BLOCK.search(text)
    candidate = match.group(1) if match else text.strip()
    try:
        value = json.loads(candidate)
        return value if isinstance(value, dict) else None
    except json.JSONDecodeError:
        start = candidate.find("{")
        end = candidate.rfind("}")
        if start >= 0 and end > start:
            try:
                value = json.loads(candidate[start : end + 1])
                return value if isinstance(value, dict) else None
            except json.JSONDecodeError:
                return None
        return None
