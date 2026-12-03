"""Provider-neutral chat protocol (DESIGN.md §4.6)."""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol, runtime_checkable

Role = Literal["system", "user", "assistant", "tool"]


@dataclass(slots=True)
class ToolCall:
    id: str
    name: str
    arguments: str = "{}"

    def to_openai(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "type": "function",
            "function": {"name": self.name, "arguments": self.arguments},
        }


@dataclass(slots=True)
class ChatMessage:
    role: Role
    content: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)
    tool_call_id: str | None = None
    name: str | None = None
    reasoning: str = ""

    def to_openai(self) -> dict[str, Any]:
        data: dict[str, Any] = {"role": self.role}
        if self.role == "assistant" and self.tool_calls:
            data["content"] = self.content or None
            data["tool_calls"] = [call.to_openai() for call in self.tool_calls]
        elif self.role == "tool":
            data["content"] = self.content
            data["tool_call_id"] = self.tool_call_id or ""
        else:
            data["content"] = self.content
        if self.name:
            data["name"] = self.name
        return data


@dataclass(slots=True)
class ToolSchema:
    name: str
    description: str
    parameters: dict[str, Any]

    def to_openai(self) -> dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.parameters,
            },
        }


@dataclass(slots=True)
class Usage:
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    cost_usd: float = 0.0

    def add(self, other: Usage) -> None:
        self.prompt_tokens += other.prompt_tokens
        self.completion_tokens += other.completion_tokens
        self.total_tokens += other.total_tokens
        self.cost_usd += other.cost_usd


@dataclass(slots=True)
class ChatRequest:
    model: str
    messages: list[ChatMessage]
    tools: list[ToolSchema] = field(default_factory=list)
    temperature: float | None = None
    max_tokens: int | None = None
    response_format: dict[str, Any] | None = None
    extra: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class Delta:
    type: Literal[
        "text",
        "reasoning",
        "tool_call",
        "usage",
        "finish",
        "error",
    ]
    text: str = ""
    tool_index: int = 0
    tool_id: str = ""
    tool_name: str = ""
    tool_args_delta: str = ""
    usage: Usage | None = None
    finish_reason: str = ""
    error: str = ""


@dataclass(slots=True)
class Capabilities:
    streaming: bool = True
    tools: bool = True
    reasoning: bool = False
    responses_api: bool = False
    context_window: int = 128_000
    max_output: int = 8_192
    model: str = ""


@runtime_checkable
class Provider(Protocol):
    name: str

    def stream(self, req: ChatRequest) -> AsyncIterator[Delta]: ...

    async def capabilities(self, model: str | None = None) -> Capabilities: ...

    async def aclose(self) -> None: ...


class ProviderError(RuntimeError):
    def __init__(self, message: str, *, status: int | None = None, retryable: bool = False):
        super().__init__(message)
        self.status = status
        self.retryable = retryable


# Rough USD per 1M tokens (prompt, completion).  Unknown models cost 0 and are
# surfaced as a warning by the budget tracker.
PRICES: dict[str, tuple[float, float]] = {
    "deepseek-chat": (0.27, 1.10),
    "deepseek-reasoner": (0.55, 2.19),
    "deepseek-v4.1-flash": (0.10, 0.30),
    "gpt-4o": (2.50, 10.00),
    "gpt-4o-mini": (0.15, 0.60),
    "gpt-5": (1.25, 10.00),
}


def estimate_cost(model: str, prompt_tokens: int, completion_tokens: int) -> float:
    short = model.split("/")[-1].lower()
    for key, (pin, pout) in PRICES.items():
        if short.startswith(key):
            return round((prompt_tokens * pin + completion_tokens * pout) / 1_000_000, 6)
    return 0.0
