"""Round-trip tests for the Streamable HTTP MCP client against McpServer."""

from __future__ import annotations

from pathlib import Path
from typing import Any, cast

import pytest
from pydantic import BaseModel

from extractme.case import CasePaths
from extractme.config.schema import AppConfig
from extractme.mcp import McpError, McpHttpClient, McpServer
from extractme.tools.base import ToolContext, ToolOutput, ToolRegistry, ToolSpec


class EchoParams(BaseModel):
    text: str = "hello"


async def _echo(params: EchoParams, ctx: ToolContext) -> ToolOutput:
    del ctx
    return ToolOutput(data={"echo": params.text})


async def _write(params: EchoParams, ctx: ToolContext) -> ToolOutput:
    del ctx
    return ToolOutput(data={"wrote": params.text})


def _build_server(tmp_path: Path) -> McpServer:
    registry = ToolRegistry()
    registry.register(
        ToolSpec(
            name="demo.read",
            description="read",
            params=EchoParams,
            handler=_echo,
            read_only=True,
        )
    )
    registry.register(
        ToolSpec(
            name="demo.write",
            description="write",
            params=EchoParams,
            handler=_write,
            read_only=False,
        )
    )

    def factory() -> ToolContext:
        return ToolContext(
            paths=CasePaths(tmp_path),
            config=AppConfig(),
            workspace=cast(Any, None),
        )

    return McpServer(registry, factory, allow_write=False)


async def test_http_client_initialize_list_call(tmp_path: Path) -> None:
    server = _build_server(tmp_path)
    server.start_http_in_thread(port=0)
    assert server.http_url is not None
    try:
        async with McpHttpClient(
            f"{server.http_url}/mcp",
            timeout_sec=5.0,
            server_name="http-test",
        ) as client:
            assert client.initialized is True
            assert client.server_info["name"] == "extractme"
            assert client.session_id

            tools = await client.list_tools()
            names = {tool["name"] for tool in tools}
            assert "demo.read" in names
            assert "demo.write" not in names

            result = await client.call_tool("demo.read", {"text": "over-http"})
            assert result.is_error is False
            assert result.structured_content == {"echo": "over-http"}
            assert result.text

            with pytest.raises(McpError):
                await client.call_tool("demo.write", {"text": "denied"})
    finally:
        server.stop_http()


async def test_http_client_ping(tmp_path: Path) -> None:
    server = _build_server(tmp_path)
    server.start_http_in_thread(port=0)
    assert server.http_url is not None
    try:
        client = McpHttpClient(
            f"{server.http_url}/mcp",
            timeout_sec=5.0,
            headers={"Accept": "application/json"},
        )
        await client.start()
        try:
            assert await client.ping() == {}
        finally:
            await client.close()
    finally:
        server.stop_http()
