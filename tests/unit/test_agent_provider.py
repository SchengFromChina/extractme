from __future__ import annotations

import json

import httpx
import pytest
from pydantic import BaseModel

from extractme.agent.context import ContextBuilder
from extractme.agent.loop import AgentRunner
from extractme.config.schema import AppConfig, ModelRoles
from extractme.orchestration.tree import TreeService
from extractme.providers.base import (
    ChatMessage,
    ChatRequest,
    ToolCall,
    ToolSchema,
    decode_tool_name,
    encode_tool_name,
)
from extractme.providers.fake import FakeProvider, FakeTurn
from extractme.providers.openai_chat import OpenAICompatibleProvider
from extractme.providers.registry import ProviderRegistry
from extractme.tools.base import ToolContext, ToolOutput, ToolRegistry, ToolSpec


class EchoParams(BaseModel):
    text: str = "hi"


async def echo_handler(params: EchoParams, ctx: ToolContext) -> ToolOutput:
    return ToolOutput(data={"echo": params.text, "branch": ctx.branch})


def _config() -> AppConfig:
    cfg = AppConfig()
    cfg.default = ModelRoles(planner="fake/fake", worker="fake/fake", reviewer="fake/fake", reporter="fake/fake")
    return cfg


@pytest.mark.asyncio
async def test_agent_tool_loop(case_env):
    cfg = _config()
    provider = FakeProvider(
        script=[
            FakeTurn(tool_calls=[ToolCall(id="c1", name="echo", arguments='{"text":"hello"}')]),
            FakeTurn(text="<FINAL> done"),
        ]
    )
    providers = ProviderRegistry(cfg, providers={"fake": provider})
    tools = ToolRegistry()
    tools.register(ToolSpec(name="echo", description="echo", params=EchoParams, handler=echo_handler, read_only=True))
    tree = TreeService(case_env.paths, case_env.meta.id, cfg, bus=case_env.bus, ledger=case_env.ledger, registry=case_env.registry)
    root = tree.ensure_root(goal="test")
    node = tree.add_task(root.id, title="Echo", goal="echo", tool_names=["echo"], budget_tokens=20000)
    tree.set_state(root.id, "running")
    tree.set_state(node.id, "running")
    ctx = ToolContext(
        paths=case_env.paths,
        config=cfg,
        workspace=case_env.workspace,
        branch=node.branch,
        bus=case_env.bus,
        ledger=case_env.ledger,
        evidence=case_env.evidence,
    )
    builder = ContextBuilder(case_env.paths, cfg, case_env.workspace, tree, skills=None)
    runner = AgentRunner(providers, tools, cfg, bus=case_env.bus, ledger=case_env.ledger, context_builder=builder)
    result = await runner.run_worker(node, ctx, case=case_env.meta, evidence=[], goal="echo", tool_names=["echo"])
    assert result.ok, result.error
    assert result.steps == 2
    assert result.tool_ok == 1
    assert node.spent_tokens > 0
    assert "done" in result.final_text


def test_openai_chat_sse_stream():
    chunks = [
        'data: {"choices":[{"delta":{"content":"Hel"}}]}\n\n',
        'data: {"choices":[{"delta":{"content":"lo"}}]}\n\n',
        'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"id":"c1","function":{"name":"read","arguments":"{\\"pa"}}]}}]}\n\n',
        'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"function":{"arguments":"th\\":\\"x\\"}"}}]}}]}\n\n',
        'data: {"choices":[{"delta":{},"finish_reason":"tool_calls"}]}\n\n',
        'data: {"usage":{"prompt_tokens":10,"completion_tokens":5,"total_tokens":15}}\n\n',
        "data: [DONE]\n\n",
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        assert body["model"] == "deepseek-chat"
        assert body["stream"] is True
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content="".join(chunks).encode())

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    provider = OpenAICompatibleProvider("test", "https://example.invalid/v1", api_key="x", client=client)

    async def run():
        req = ChatRequest(model="deepseek-chat", messages=[ChatMessage(role="user", content="hi")])
        events = [event async for event in provider.stream(req)]
        await client.aclose()
        return events

    import asyncio

    events = asyncio.run(run())
    text = "".join(event.text for event in events if event.type == "text")
    calls = [event for event in events if event.type == "tool_call"]
    usage = [event for event in events if event.type == "usage"]
    assert text == "Hello"
    assert calls and calls[0].tool_name == "read"
    assert "".join(call.tool_args_delta for call in calls) == '{"path":"x"}'
    assert usage and usage[0].usage.total_tokens == 15


def test_tool_name_codec_roundtrip():
    for name in ("evidence.add", "disk.ls", "ws_status", "mcp.server.tool", "a__b"):
        encoded = encode_tool_name(name)
        assert decode_tool_name(encoded) == name
        assert all(ch.isalnum() or ch in "_-" for ch in encoded)


def test_openai_chat_sanitizes_tool_names():
    seen: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        seen["tools"] = body["tools"]
        seen["messages"] = body["messages"]
        chunks = [
            'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"id":"c1",'
            '"function":{"name":"evidence__add","arguments":"{}"}}]}}]}\n\n',
            "data: [DONE]\n\n",
        ]
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content="".join(chunks).encode(),
        )

    async def run():
        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        provider = OpenAICompatibleProvider("test", "https://example.invalid/v1", client=client)
        req = ChatRequest(
            model="deepseek-chat",
            messages=[
                ChatMessage(
                    role="assistant",
                    tool_calls=[ToolCall(id="old", name="evidence.add", arguments="{}")],
                ),
                ChatMessage(role="tool", content="{}", tool_call_id="old", name="evidence.add"),
            ],
            tools=[
                ToolSchema(
                    name="evidence.add",
                    description="add",
                    parameters={"type": "object", "properties": {}},
                )
            ],
        )
        events = [event async for event in provider.stream(req)]
        await client.aclose()
        return events

    import asyncio

    events = asyncio.run(run())
    tools = seen["tools"]
    assert isinstance(tools, list)
    assert tools[0]["function"]["name"] == "evidence__add"
    messages = seen["messages"]
    assert isinstance(messages, list)
    assert messages[0]["tool_calls"][0]["function"]["name"] == "evidence__add"
    assert messages[1]["name"] == "evidence__add"
    calls = [event for event in events if event.type == "tool_call"]
    assert calls and calls[0].tool_name == "evidence.add"


def test_openai_chat_retry_5xx():
    attempts = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        attempts["n"] += 1
        if attempts["n"] < 3:
            return httpx.Response(500, content=b"boom")
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=b'data: {"choices":[{"delta":{"content":"ok"}}]}\n\ndata: [DONE]\n\n')

    async def run():
        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        provider = OpenAICompatibleProvider("test", "https://example.invalid/v1", client=client)
        events = [event async for event in provider.stream(ChatRequest(model="m", messages=[ChatMessage(role="user", content="x")]))]
        await client.aclose()
        return events

    import asyncio

    events = asyncio.run(run())
    assert attempts["n"] == 3
    assert any(event.type == "text" and event.text == "ok" for event in events)
