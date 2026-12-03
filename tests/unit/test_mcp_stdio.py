"""Unit tests for the MCP stdio client and ToolSpec proxy (no network)."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from extractme.case import CasePaths
from extractme.config.schema import AppConfig
from extractme.mcp import (
    McpError,
    McpProcessExited,
    McpStdioClient,
    McpTimeoutError,
    McpToolProxy,
    McpToolResult,
    ToolAcl,
    register_mcp_tools,
)
from extractme.mcp.proxy import MAX_RESULT_BYTES
from extractme.tools.base import ToolContext, ToolRegistry

FAKE_SERVER = Path(__file__).resolve().parents[1] / "fakes" / "mcp_echo_server.py"


def make_client(*, env: dict[str, str] | None = None, timeout_sec: float = 10.0) -> McpStdioClient:
    return McpStdioClient(
        sys.executable,
        [str(FAKE_SERVER)],
        env=env or {},
        timeout_sec=timeout_sec,
        server_name="fake",
    )


def make_context(tmp_path: Path) -> ToolContext:
    return ToolContext(
        paths=CasePaths(tmp_path),
        config=AppConfig(),
        workspace=cast(Any, None),
    )


@pytest.fixture
async def client():
    instance = make_client()
    await instance.start()
    try:
        yield instance
    finally:
        await instance.close()


async def test_initialize_handshake(client: McpStdioClient) -> None:
    assert client.initialized is True
    assert client.running is True
    assert client.protocol_version == "2025-06-18"
    assert client.server_info["name"] == "fake-echo"
    assert client.pid is not None


async def test_list_tools(client: McpStdioClient) -> None:
    tools = await client.list_tools()
    names = {tool["name"] for tool in tools}
    assert {"echo", "add", "fail", "slow", "write_note"} <= names
    echo = next(tool for tool in tools if tool["name"] == "echo")
    assert echo["inputSchema"]["properties"]["text"]["type"] == "string"


async def test_list_tools_pagination() -> None:
    client = make_client(env={"MCP_ECHO_PAGE_SIZE": "2"})
    await client.start()
    try:
        tools = await client.list_tools()
        assert [tool["name"] for tool in tools] == [
            "echo",
            "add",
            "fail",
            "slow",
            "write_note",
            "crash",
        ]
    finally:
        await client.close()


async def test_call_tool_structured_result(client: McpStdioClient) -> None:
    result = await client.call_tool("echo", {"text": "hello"})
    assert result.is_error is False
    assert result.text == "hello"
    assert result.structured_content == {"echo": "hello"}
    output = result.to_tool_output()
    assert output.data == {"echo": "hello"}

    added = await client.call_tool("add", {"a": 2, "b": 5})
    assert added.structured_content == {"sum": 7}


async def test_large_message(client: McpStdioClient) -> None:
    payload = "x" * 100_000
    result = await client.call_tool("echo", {"text": payload})
    assert result.text == payload
    assert result.structured_content == {"echo": payload}


async def test_tool_error_result(client: McpStdioClient) -> None:
    result = await client.call_tool("fail", {"message": "boom"})
    assert result.is_error is True
    assert "boom" in result.text


async def test_unknown_tool_is_jsonrpc_error(client: McpStdioClient) -> None:
    with pytest.raises(McpError) as info:
        await client.call_tool("does-not-exist", {})
    assert info.value.code == -32602


async def test_request_timeout() -> None:
    client = make_client(timeout_sec=0.5)
    await client.start()
    try:
        with pytest.raises(McpTimeoutError):
            await client.call_tool("slow", {"delay": 2.0})
        assert client.running is True
    finally:
        await client.close()


async def test_process_exit_fails_pending_call(client: McpStdioClient) -> None:
    with pytest.raises(McpProcessExited):
        await client.call_tool("crash", {})
    assert client.running is False


async def test_process_exit_fails_initialize() -> None:
    client = McpStdioClient(
        sys.executable,
        ["-c", "import sys; sys.exit(3)"],
        timeout_sec=2.0,
        server_name="exiter",
    )
    with pytest.raises(McpProcessExited):
        await client.start()
    await client.close()


async def test_close_is_idempotent(client: McpStdioClient) -> None:
    await client.close()
    assert client.running is False
    assert client.exit_code is not None
    await client.close()


async def test_stderr_is_collected() -> None:
    client = make_client(env={"MCP_ECHO_STDERR": "1"})
    await client.start()
    try:
        for _ in range(100):
            if "fake-echo ready" in client.stderr_text:
                break
            await asyncio.sleep(0.02)
        assert "fake-echo ready" in client.stderr_text
        assert client.stderr_lines
    finally:
        await client.close()


async def test_context_manager() -> None:
    async with make_client() as client:
        assert client.initialized is True
        assert (await client.list_tools())[0]["name"]


async def test_proxy_registration_and_execution(client: McpStdioClient, tmp_path: Path) -> None:
    registry = ToolRegistry()
    proxies = await register_mcp_tools(registry, client, "fake")
    names = {proxy.name for proxy in proxies}
    assert "mcp.fake.echo" in names
    assert "mcp.fake.write_note" in names
    spec = registry.get("mcp.fake.echo")
    assert spec is not None
    assert spec.read_only is True
    assert spec.pack == "mcp"
    properties = spec.params.model_json_schema()["properties"]
    assert properties["text"]["type"] == "string"

    envelope = await registry.execute("mcp.fake.echo", {"text": "via-proxy"}, make_context(tmp_path))
    assert envelope["ok"] is True
    assert envelope["data"] == {"echo": "via-proxy"}

    failed = await registry.execute("mcp.fake.fail", {}, make_context(tmp_path))
    assert failed["ok"] is False
    assert failed["error"]["code"] == "EXEC_FAILED"


async def test_proxy_acl_filters_write_tools(client: McpStdioClient) -> None:
    registry = ToolRegistry()
    proxies = await register_mcp_tools(registry, client, "fake", acl=ToolAcl(["read"]))
    names = {proxy.name for proxy in proxies}
    assert "mcp.fake.echo" in names
    assert "mcp.fake.write_note" not in names

    registry2 = ToolRegistry()
    proxies2 = await register_mcp_tools(
        registry2,
        client,
        "fake",
        acl=ToolAcl(["echo", "write_note"]),
    )
    names2 = {proxy.name for proxy in proxies2}
    assert names2 == {"mcp.fake.echo", "mcp.fake.write_note"}


def test_proxy_spills_oversized_result(tmp_path: Path) -> None:
    fake_client = cast(Any, SimpleNamespace(timeout_sec=5.0))
    proxy = McpToolProxy(fake_client, "fake", {"name": "big", "inputSchema": {}})
    ctx = make_context(tmp_path)

    small = McpToolResult(text="ok", structured_content={"ok": True})
    assert proxy._spill_if_needed(small, ctx) is None

    large = McpToolResult(
        text="x" * (MAX_RESULT_BYTES + 10),
        structured_content={"ok": False},
    )
    output = proxy._spill_if_needed(large, ctx)
    assert output is not None
    assert output.truncated is True
    assert output.full_output
    assert (tmp_path / output.full_output).exists()
    assert output.data["bytes"] > MAX_RESULT_BYTES
    assert len(output.data["preview"]) <= 8000


async def test_proxy_confirmation_required_for_write_tool(client: McpStdioClient, tmp_path: Path) -> None:
    registry = ToolRegistry()
    await register_mcp_tools(registry, client, "fake")
    spec = registry.get("mcp.fake.write_note")
    assert spec is not None
    assert spec.destructive is True
    assert spec.requires_confirm is True
    envelope = await registry.execute("mcp.fake.write_note", {"note": "x"}, make_context(tmp_path))
    assert envelope["ok"] is False
    assert envelope["error"]["code"] == "PERMISSION"
