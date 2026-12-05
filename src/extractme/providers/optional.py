"""Optional wire adapters.

Kept in one module so the core install stays small.  Both adapters normalise
their streams into the same ``Delta`` objects as the OpenAI Chat adapter.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from typing import Any

import httpx

from ..config.schema import ProviderConfig
from .base import (
    Capabilities,
    ChatRequest,
    Delta,
    Provider,
    ProviderError,
    Usage,
    decode_tool_name,
    encode_tool_name,
    estimate_cost,
)


class OpenAIResponsesProvider:
    name = "openai-responses"

    def __init__(self, name: str, base_url: str, api_key: str | None, timeout_sec: int = 120):
        self.name = name
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.client = httpx.AsyncClient(timeout=httpx.Timeout(timeout_sec, connect=20.0))

    def _payload(self, req: ChatRequest) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "model": req.model,
            "input": [m.to_openai() for m in req.messages],
            "stream": True,
        }
        if req.tools:
            payload["tools"] = [
                {
                    "type": "function",
                    "name": encode_tool_name(t.name),
                    "description": t.description,
                    "parameters": t.parameters,
                }
                for t in req.tools
            ]
        if req.max_tokens:
            payload["max_output_tokens"] = req.max_tokens
        return payload

    async def stream(self, req: ChatRequest) -> AsyncIterator[Delta]:
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        calls: dict[str, dict[str, str]] = {}
        try:
            async with self.client.stream(
                "POST", f"{self.base_url}/responses", json=self._payload(req), headers=headers
            ) as response:
                if response.status_code >= 400:
                    body = (await response.aread()).decode("utf-8", "replace")[:1000]
                    raise ProviderError(f"HTTP {response.status_code}: {body}", status=response.status_code)
                async for line in response.aiter_lines():
                    if not line.startswith("data:"):
                        continue
                    raw = line[5:].strip()
                    if raw == "[DONE]":
                        break
                    try:
                        event = json.loads(raw)
                    except json.JSONDecodeError:
                        continue
                    etype = event.get("type", "")
                    if etype == "response.output_text.delta":
                        yield Delta(type="text", text=event.get("delta", ""))
                    elif etype == "response.reasoning_summary_text.delta":
                        yield Delta(type="reasoning", text=event.get("delta", ""))
                    elif etype == "response.output_item.added":
                        item = event.get("item") or {}
                        if item.get("type") == "function_call":
                            calls[item.get("id", "")] = {
                                "name": decode_tool_name(str(item.get("name", ""))),
                                "arguments": "",
                            }
                            yield Delta(
                                type="tool_call",
                                tool_index=len(calls) - 1,
                                tool_id=item.get("id", ""),
                                tool_name=decode_tool_name(str(item.get("name", ""))),
                            )
                    elif etype == "response.function_call_arguments.delta":
                        call_id = event.get("item_id", "")
                        args = event.get("delta", "")
                        if call_id in calls:
                            calls[call_id]["arguments"] += args
                            yield Delta(
                                type="tool_call",
                                tool_index=list(calls).index(call_id),
                                tool_id=call_id,
                                tool_args_delta=args,
                            )
                    elif etype == "response.completed":
                        resp = event.get("response") or {}
                        usage = resp.get("usage") or {}
                        pt = int(usage.get("input_tokens") or 0)
                        ct = int(usage.get("output_tokens") or 0)
                        yield Delta(
                            type="usage",
                            usage=Usage(pt, ct, pt + ct, estimate_cost(req.model, pt, ct)),
                        )
                        yield Delta(type="finish", finish_reason="stop")
        except httpx.HTTPError as exc:
            raise ProviderError(str(exc)) from exc

    async def capabilities(self, model: str | None = None) -> Capabilities:
        return Capabilities(model=model or "", responses_api=True, context_window=128_000)

    async def aclose(self) -> None:
        await self.client.aclose()


class AnthropicProvider:
    name = "anthropic"

    def __init__(self, name: str, base_url: str, api_key: str | None, timeout_sec: int = 120):
        self.name = name
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.client = httpx.AsyncClient(timeout=httpx.Timeout(timeout_sec, connect=20.0))

    def _payload(self, req: ChatRequest) -> dict[str, Any]:
        system = "\n\n".join(m.content for m in req.messages if m.role == "system")
        messages = []
        for message in req.messages:
            if message.role == "system":
                continue
            if message.role == "tool":
                messages.append(
                    {
                        "role": "user",
                        "content": [
                            {
                                "type": "tool_result",
                                "tool_use_id": message.tool_call_id,
                                "content": message.content,
                            }
                        ],
                    }
                )
            elif message.role == "assistant" and message.tool_calls:
                blocks: list[dict[str, Any]] = []
                if message.content:
                    blocks.append({"type": "text", "text": message.content})
                for call in message.tool_calls:
                    try:
                        args = json.loads(call.arguments or "{}")
                    except json.JSONDecodeError:
                        args = {}
                    blocks.append(
                        {
                            "type": "tool_use",
                            "id": call.id,
                            "name": encode_tool_name(call.name),
                            "input": args,
                        }
                    )
                messages.append({"role": "assistant", "content": blocks})
            else:
                messages.append({"role": message.role, "content": message.content})
        payload: dict[str, Any] = {
            "model": req.model,
            "messages": messages,
            "max_tokens": req.max_tokens or 4096,
            "stream": True,
        }
        if system:
            payload["system"] = system
        if req.tools:
            payload["tools"] = [
                {
                    "name": encode_tool_name(t.name),
                    "description": t.description,
                    "input_schema": t.parameters,
                }
                for t in req.tools
            ]
        return payload

    async def stream(self, req: ChatRequest) -> AsyncIterator[Delta]:
        headers = {
            "Content-Type": "application/json",
            "anthropic-version": "2023-06-01",
            "Accept": "text/event-stream",
        }
        if self.api_key:
            headers["x-api-key"] = self.api_key
        tool_blocks: dict[int, dict[str, Any]] = {}
        try:
            async with self.client.stream(
                "POST", f"{self.base_url}/messages", json=self._payload(req), headers=headers
            ) as response:
                if response.status_code >= 400:
                    body = (await response.aread()).decode("utf-8", "replace")[:1000]
                    raise ProviderError(f"HTTP {response.status_code}: {body}", status=response.status_code)
                async for line in response.aiter_lines():
                    if not line.startswith("data:"):
                        continue
                    try:
                        event = json.loads(line[5:].strip())
                    except json.JSONDecodeError:
                        continue
                    etype = event.get("type")
                    if etype == "content_block_start":
                        block = event.get("content_block") or {}
                        if block.get("type") == "tool_use":
                            idx = int(event.get("index", 0))
                            tool_blocks[idx] = {
                                "id": block.get("id", ""),
                                "name": decode_tool_name(str(block.get("name", ""))),
                            }
                            yield Delta(
                                type="tool_call",
                                tool_index=idx,
                                tool_id=block.get("id", ""),
                                tool_name=decode_tool_name(str(block.get("name", ""))),
                            )
                    elif etype == "content_block_delta":
                        delta = event.get("delta") or {}
                        if delta.get("type") == "text_delta":
                            yield Delta(type="text", text=delta.get("text", ""))
                        elif delta.get("type") == "input_json_delta":
                            idx = int(event.get("index", 0))
                            yield Delta(
                                type="tool_call",
                                tool_index=idx,
                                tool_id=tool_blocks.get(idx, {}).get("id", ""),
                                tool_args_delta=delta.get("partial_json", ""),
                            )
                    elif etype == "message_delta":
                        usage = event.get("usage") or {}
                        ct = int(usage.get("output_tokens") or 0)
                        pt = int(usage.get("input_tokens") or 0)
                        yield Delta(type="usage", usage=Usage(pt, ct, pt + ct, estimate_cost(req.model, pt, ct)))
                        yield Delta(type="finish", finish_reason="stop")
        except httpx.HTTPError as exc:
            raise ProviderError(str(exc)) from exc

    async def capabilities(self, model: str | None = None) -> Capabilities:
        return Capabilities(model=model or "", context_window=200_000)

    async def aclose(self) -> None:
        await self.client.aclose()


def build_optional_provider(name: str, cfg: ProviderConfig, api_key: str | None) -> Provider:
    if cfg.wire == "openai-responses":
        return OpenAIResponsesProvider(name, cfg.base_url, api_key, cfg.timeout_sec)
    return AnthropicProvider(name, cfg.base_url, api_key, cfg.timeout_sec)
