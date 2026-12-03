"""Unit tests for the built-in MCP server (direct handler + local HTTP)."""

from __future__ import annotations

import io
import json
from pathlib import Path
from typing import Any, cast

import httpx
from pydantic import BaseModel

from extractme.case import CasePaths
from extractme.config.schema import AppConfig
from extractme.mcp import (
    CATALOG_TOOL_NAME,
    INTERNAL_ERROR,
    INVALID_PARAMS,
    INVALID_REQUEST,
    METHOD_NOT_FOUND,
    PARSE_ERROR,
    PERMISSION_DENIED,
    McpServer,
    ToolAcl,
)
from extractme.tools.base import ToolContext, ToolOutput, ToolRegistry, ToolSpec


class TextParams(BaseModel):
    text: str = "hello"


async def _read_handler(params: TextParams, ctx: ToolContext) -> ToolOutput:
    del ctx
    return ToolOutput(data={"echo": params.text, "read_only": True})


async def _write_handler(params: TextParams, ctx: ToolContext) -> ToolOutput:
    del ctx
    return ToolOutput(data={"wrote": params.text})


def build_registry() -> ToolRegistry:
    registry = ToolRegistry()
    registry.register(
        ToolSpec(
            name="demo.read",
            description="demo read tool",
            params=TextParams,
            handler=_read_handler,
            read_only=True,
            pack="test",
        )
    )
    registry.register(
        ToolSpec(
            name="demo.write",
            description="demo write tool",
            params=TextParams,
            handler=_write_handler,
            read_only=False,
            pack="test",
        )
    )
    registry.register(
        ToolSpec(
            name="other.read",
            description="other read tool",
            params=TextParams,
            handler=_read_handler,
            read_only=True,
            pack="test",
        )
    )
    registry.register(
        ToolSpec(
            name="other.write",
            description="other write tool",
            params=TextParams,
            handler=_write_handler,
            read_only=False,
            pack="test",
        )
    )
    return registry


def build_server(
    tmp_path: Path,
    *,
    allow_write: bool = False,
    acl: list[str] | None = None,
    page_size: int = 100,
) -> McpServer:
    def factory() -> ToolContext:
        return ToolContext(
            paths=CasePaths(tmp_path),
            config=AppConfig(),
            workspace=cast(Any, None),
        )

    return McpServer(
        build_registry(),
        factory,
        allow_write=allow_write,
        acl=acl,
        page_size=page_size,
    )


def tool_names(response: dict[str, Any]) -> set[str]:
    return {tool["name"] for tool in response["result"]["tools"]}


async def test_initialize(tmp_path: Path) -> None:
    server = build_server(tmp_path)
    response = await server.handle_request(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "tester", "version": "0"},
            },
        }
    )
    assert response["id"] == 1
    result = response["result"]
    assert result["protocolVersion"] == "2024-11-05"
    assert result["serverInfo"]["name"] == "extractme"
    assert "tools" in result["capabilities"]


async def test_tools_list_read_only_by_default(tmp_path: Path) -> None:
    server = build_server(tmp_path)
    response = await server.handle_request({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    names = tool_names(response)
    assert {"demo.read", "other.read", CATALOG_TOOL_NAME} <= names
    assert "demo.write" not in names
    assert "other.write" not in names


async def test_tools_list_pagination(tmp_path: Path) -> None:
    server = build_server(tmp_path, page_size=2)
    first = await server.handle_request({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert len(first["result"]["tools"]) == 2
    assert first["result"]["nextCursor"] == "2"
    second = await server.handle_request(
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {"cursor": "2"}}
    )
    assert len(second["result"]["tools"]) == 1
    assert "nextCursor" not in second["result"]


async def test_tools_call_read(tmp_path: Path) -> None:
    server = build_server(tmp_path)
    response = await server.handle_request(
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": "demo.read", "arguments": {"text": "abc"}},
        }
    )
    result = response["result"]
    assert result["isError"] is False
    assert result["structuredContent"] == {"echo": "abc", "read_only": True}
    assert result["content"][0]["type"] == "text"


async def test_tools_call_write_denied(tmp_path: Path) -> None:
    server = build_server(tmp_path)
    response = await server.handle_request(
        {
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {"name": "demo.write", "arguments": {"text": "nope"}},
        }
    )
    assert response["error"]["code"] == PERMISSION_DENIED
    assert response["error"]["data"]["code"] == "PERMISSION"


async def test_allow_write(tmp_path: Path) -> None:
    server = build_server(tmp_path, allow_write=True)
    listed = await server.handle_request({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert "demo.write" in tool_names(listed)
    called = await server.handle_request(
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": "demo.write", "arguments": {"text": "yes"}},
        }
    )
    assert called["result"]["structuredContent"] == {"wrote": "yes"}


async def test_acl_grants_and_default_deny(tmp_path: Path) -> None:
    server = build_server(tmp_path, allow_write=True, acl=["read", "demo.*"])
    listed = await server.handle_request({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    names = tool_names(listed)
    assert {"demo.read", "demo.write", "other.read", CATALOG_TOOL_NAME} <= names
    assert "other.write" not in names

    denied = await server.handle_request(
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": "other.write", "arguments": {"text": "x"}},
        }
    )
    assert denied["error"]["code"] == PERMISSION_DENIED


async def test_acl_cannot_bypass_allow_write_false(tmp_path: Path) -> None:
    server = build_server(tmp_path, allow_write=False, acl=["demo.*"])
    listed = await server.handle_request({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    names = tool_names(listed)
    assert "demo.read" in names
    assert "demo.write" not in names
    assert "other.read" not in names

    denied = await server.handle_request(
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": "demo.write", "arguments": {"text": "x"}},
        }
    )
    assert denied["error"]["code"] == PERMISSION_DENIED


async def test_describe_tool_catalog_method_and_tool(tmp_path: Path) -> None:
    server = build_server(tmp_path, allow_write=False, acl=["read"])
    catalog = server.describe_tool_catalog()
    assert catalog["server"] == "extractme"
    assert catalog["acl"]["patterns"] == ["read"]
    entries = {entry["name"]: entry for entry in catalog["tools"]}
    assert entries["demo.read"]["allowed"] is True
    assert entries["demo.write"]["allowed"] is False

    called = await server.handle_request(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": CATALOG_TOOL_NAME, "arguments": {}},
        }
    )
    assert called["result"]["structuredContent"]["server"] == "extractme"


async def test_tool_execution_error_is_iserror(tmp_path: Path) -> None:
    registry = build_registry()

    async def boom(params: TextParams, ctx: ToolContext) -> ToolOutput:
        del params, ctx
        raise RuntimeError("kaboom")

    registry.register(
        ToolSpec(
            name="demo.boom",
            description="boom",
            params=TextParams,
            handler=boom,
            read_only=True,
        )
    )
    server = McpServer(registry, lambda: ToolContext(CasePaths(tmp_path), AppConfig(), cast(Any, None)))
    response = await server.handle_request(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "demo.boom", "arguments": {}},
        }
    )
    result = response["result"]
    assert result["isError"] is True
    assert "EXEC_FAILED" in result["content"][0]["text"]


async def test_jsonrpc_errors_and_batches(tmp_path: Path) -> None:
    server = build_server(tmp_path)

    parse_error = await server.handle_request("{not json")
    assert parse_error["error"]["code"] == PARSE_ERROR

    invalid = await server.handle_request({"jsonrpc": "2.0", "id": 1})
    assert invalid["error"]["code"] == INVALID_REQUEST

    unknown = await server.handle_request(
        {"jsonrpc": "2.0", "id": 2, "method": "nope"}
    )
    assert unknown["error"]["code"] == METHOD_NOT_FOUND

    bad_params = await server.handle_request(
        {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {}}
    )
    assert bad_params["error"]["code"] == INVALID_PARAMS

    batch = await server.handle_request(
        [
            {"jsonrpc": "2.0", "id": 10, "method": "ping"},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
        ]
    )
    assert len(batch) == 1
    assert batch[0]["id"] == 10

    empty_batch = await server.handle_request([])
    assert empty_batch["error"]["code"] == INVALID_REQUEST

    notification = await server.handle_request({"jsonrpc": "2.0", "method": "ping"})
    assert notification is None

    invalid_id = await server.handle_request({"jsonrpc": "2.0", "id": True, "method": "ping"})
    assert invalid_id["error"]["code"] == INVALID_REQUEST


async def test_internal_error_is_reported(tmp_path: Path) -> None:
    def broken_factory() -> ToolContext:
        raise RuntimeError("no context")

    registry = build_registry()
    server = McpServer(registry, broken_factory)
    response = await server.handle_request(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "demo.read", "arguments": {}},
        }
    )
    assert response["error"]["code"] == INTERNAL_ERROR


async def test_serve_stdio_loop(tmp_path: Path) -> None:
    server = build_server(tmp_path)
    requests = [
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {"protocolVersion": "2025-06-18"},
        },
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": "demo.read", "arguments": {"text": "stdio"}},
        },
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
    ]
    body = "".join(json.dumps(item) + "\n" for item in requests).encode("utf-8")
    reader = io.BytesIO(body)
    writer = io.BytesIO()
    await server.serve_stdio(reader, writer)
    lines = [line for line in writer.getvalue().decode("utf-8").splitlines() if line]
    assert len(lines) == 2
    assert json.loads(lines[0])["id"] == 1
    called = json.loads(lines[1])
    assert called["result"]["structuredContent"]["echo"] == "stdio"


async def test_http_json_sse_and_health(tmp_path: Path) -> None:
    server = build_server(tmp_path)
    httpd = server.start_http_in_thread(port=0)
    assert server.http_url is not None
    base = server.http_url
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            health = await client.get(f"{base}/health")
            assert health.status_code == 200
            assert health.json()["status"] == "ok"

            init = await client.post(
                f"{base}/mcp",
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {"protocolVersion": "2025-06-18"},
                },
                headers={"Accept": "application/json"},
            )
            assert init.status_code == 200
            session_id = init.headers.get("mcp-session-id")
            assert session_id
            assert init.json()["result"]["serverInfo"]["name"] == "extractme"

            called = await client.post(
                f"{base}/mcp",
                json={
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {"name": "demo.read", "arguments": {"text": "http"}},
                },
                headers={"Mcp-Session-Id": session_id},
            )
            assert called.status_code == 200
            assert called.json()["result"]["structuredContent"]["echo"] == "http"

            sse = await client.post(
                f"{base}/mcp",
                json={"jsonrpc": "2.0", "id": 3, "method": "ping"},
                headers={"Accept": "text/event-stream"},
            )
            assert sse.status_code == 200
            assert "text/event-stream" in sse.headers["content-type"]
            data_lines = [
                line[5:].strip() for line in sse.text.splitlines() if line.startswith("data:")
            ]
            assert data_lines
            assert json.loads(data_lines[0])["id"] == 3
    finally:
        server.stop_http()
    assert httpd is not None


async def test_http_permission_error(tmp_path: Path) -> None:
    server = build_server(tmp_path)
    server.start_http_in_thread(port=0)
    assert server.http_url is not None
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            response = await client.post(
                f"{server.http_url}/mcp",
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": "demo.write", "arguments": {"text": "x"}},
                },
            )
            assert response.status_code == 200
            assert response.json()["error"]["code"] == PERMISSION_DENIED
    finally:
        server.stop_http()


def test_tool_acl_unit() -> None:
    acl = ToolAcl(["read", "forensic.*", "mcp.server.tool"])
    assert acl.allows("forensic.disk", read_only=True)
    assert acl.allows("forensic.disk", read_only=False)
    assert acl.allows("mcp.server.tool", read_only=False)
    assert acl.allows("anything", read_only=True)
    assert not acl.allows("anything", read_only=False)
    assert not ToolAcl(["forensic.*"]).allows("forensicx.disk", read_only=True)
    assert ToolAcl(["!forensic.*", "read"]).allows("forensic.disk", read_only=True) is False
    assert ToolAcl(["!forensic.secret", "read"]).allows("forensic.disk", read_only=True)
    assert ToolAcl(["!forensic.secret", "forensic.*"]).allows("forensic.disk", read_only=True)
