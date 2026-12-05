"""OpenAI Chat Completions adapter (works for DeepSeek, OpenCode Zen, OpenAI,
Ollama and arbitrary compatible gateways)."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from typing import Any

import httpx

from .base import (
    Capabilities,
    ChatRequest,
    Delta,
    ProviderError,
    Usage,
    decode_tool_name,
    estimate_cost,
)


class OpenAICompatibleProvider:
    def __init__(
        self,
        name: str,
        base_url: str,
        *,
        api_key: str | None = None,
        timeout_sec: int = 120,
        headers: dict[str, str] | None = None,
        client: httpx.AsyncClient | None = None,
    ):
        self.name = name
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.timeout = timeout_sec
        self.headers = dict(headers or {})
        self._owns_client = client is None
        self.client = client or httpx.AsyncClient(timeout=httpx.Timeout(timeout_sec, connect=20.0))

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json", "Accept": "text/event-stream"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        headers.update(self.headers)
        return headers

    def _payload(self, req: ChatRequest) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "model": req.model,
            "messages": [message.to_openai() for message in req.messages],
            "stream": True,
            "stream_options": {"include_usage": True},
        }
        if req.tools:
            payload["tools"] = [tool.to_openai() for tool in req.tools]
            payload["tool_choice"] = "auto"
        if req.temperature is not None:
            payload["temperature"] = req.temperature
        if req.max_tokens is not None:
            payload["max_tokens"] = req.max_tokens
        if req.response_format is not None:
            payload["response_format"] = req.response_format
        payload.update(req.extra)
        return payload

    async def stream(self, req: ChatRequest) -> AsyncIterator[Delta]:
        url = f"{self.base_url}/chat/completions"
        attempt = 0
        while True:
            emitted = False
            try:
                async for delta in self._stream_once(url, req):
                    emitted = True
                    yield delta
                return
            except ProviderError as exc:
                if not exc.retryable or emitted or attempt >= 4:
                    raise
                delay = min(8.0, 0.5 * (2**attempt))
                attempt += 1
                await asyncio.sleep(delay)
            except httpx.TimeoutException as exc:
                if emitted or attempt >= 4:
                    raise ProviderError(f"Provider 超时: {exc}", retryable=True) from exc
                attempt += 1
                await asyncio.sleep(min(8.0, 0.5 * (2**attempt)))
            except httpx.HTTPError as exc:
                if emitted:
                    raise ProviderError(f"Provider 连接失败: {exc}") from exc
                if attempt >= 4:
                    raise ProviderError(f"Provider 连接失败: {exc}", retryable=True) from exc
                attempt += 1
                await asyncio.sleep(min(8.0, 0.5 * (2**attempt)))

    async def _stream_once(self, url: str, req: ChatRequest) -> AsyncIterator[Delta]:
        try:
            async with self.client.stream(
                "POST", url, json=self._payload(req), headers=self._headers()
            ) as response:
                if response.status_code >= 400:
                    body = (await response.aread()).decode("utf-8", "replace")[:2000]
                    retryable = response.status_code == 429 or response.status_code >= 500
                    raise ProviderError(
                        f"HTTP {response.status_code}: {body}",
                        status=response.status_code,
                        retryable=retryable,
                    )
                async for line in response.aiter_lines():
                    line = line.strip()
                    if not line or line.startswith(":") or line.startswith("event:"):
                        continue
                    if not line.startswith("data:"):
                        continue
                    data = line[5:].strip()
                    if data == "[DONE]":
                        break
                    try:
                        obj = json.loads(data)
                    except json.JSONDecodeError:
                        continue
                    if obj.get("error"):
                        err = obj["error"]
                        message = err.get("message") if isinstance(err, dict) else str(err)
                        raise ProviderError(f"Provider 返回错误: {message}")
                    usage = obj.get("usage")
                    if usage:
                        pt = int(usage.get("prompt_tokens") or 0)
                        ct = int(usage.get("completion_tokens") or 0)
                        total = int(usage.get("total_tokens") or pt + ct)
                        yield Delta(
                            type="usage",
                            usage=Usage(
                                prompt_tokens=pt,
                                completion_tokens=ct,
                                total_tokens=total,
                                cost_usd=estimate_cost(req.model, pt, ct),
                            ),
                        )
                    for choice in obj.get("choices") or []:
                        delta = choice.get("delta") or {}
                        reasoning = delta.get("reasoning_content") or delta.get("reasoning")
                        if reasoning:
                            yield Delta(type="reasoning", text=str(reasoning))
                        content = delta.get("content")
                        if content:
                            yield Delta(type="text", text=str(content))
                        for call in delta.get("tool_calls") or []:
                            index = int(call.get("index", 0))
                            fn = call.get("function") or {}
                            yield Delta(
                                type="tool_call",
                                tool_index=index,
                                tool_id=str(call.get("id") or ""),
                                tool_name=decode_tool_name(str(fn.get("name") or "")),
                                tool_args_delta=str(fn.get("arguments") or ""),
                            )
                        if choice.get("finish_reason"):
                            yield Delta(type="finish", finish_reason=str(choice["finish_reason"]))
        except httpx.HTTPStatusError as exc:
            raise ProviderError(str(exc), status=exc.response.status_code) from exc

    async def capabilities(self, model: str | None = None) -> Capabilities:
        return Capabilities(model=model or "", context_window=128_000)

    async def aclose(self) -> None:
        if self._owns_client:
            await self.client.aclose()
