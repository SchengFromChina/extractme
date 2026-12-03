"""MCP client/server subsystem (DESIGN.md §8.1, §8.2).

Public API::

    from extractme.mcp import McpServer, McpStdioClient, McpHttpClient
    from extractme.mcp import McpManager, McpToolProxy, ToolAcl

    async with McpStdioClient("uvx", ["mcp-dfir"]) as client:
        tools = await client.list_tools()
        result = await client.call_tool(tools[0]["name"], {})

    server = McpServer(registry, context_factory)
    await server.serve_stdio()
    server.start_http_in_thread(port=8765)
"""

from __future__ import annotations

from .acl import ToolAcl
from .client import (
    CLIENT_NAME,
    PROTOCOL_VERSION,
    SUPPORTED_PROTOCOL_VERSIONS,
    McpClient,
    McpError,
    McpHttpClient,
    McpProcessExited,
    McpProtocolError,
    McpStdioClient,
    McpTimeoutError,
    McpToolResult,
    McpTransportError,
    normalize_tool_result,
)
from .jsonrpc import (
    INTERNAL_ERROR,
    INVALID_PARAMS,
    INVALID_REQUEST,
    METHOD_NOT_FOUND,
    PARSE_ERROR,
    PERMISSION_DENIED,
    REQUEST_TIMEOUT,
    TOOL_MISSING,
    JsonRpcError,
    make_error,
    make_notification,
    make_request,
    make_response,
)
from .manager import McpManager, McpServerState, create_client, load_servers
from .proxy import (
    GenericMcpParams,
    McpToolProxy,
    acl_allows_proxy,
    build_params_model,
    register_mcp_tools,
    tool_destructive,
    tool_read_only,
)
from .server import CATALOG_TOOL_NAME, McpServer
from .transport import StdioProcessError, StdioTransport

__all__ = [
    "CATALOG_TOOL_NAME",
    "CLIENT_NAME",
    "INTERNAL_ERROR",
    "INVALID_PARAMS",
    "INVALID_REQUEST",
    "METHOD_NOT_FOUND",
    "PARSE_ERROR",
    "PERMISSION_DENIED",
    "PROTOCOL_VERSION",
    "REQUEST_TIMEOUT",
    "SUPPORTED_PROTOCOL_VERSIONS",
    "TOOL_MISSING",
    "GenericMcpParams",
    "JsonRpcError",
    "McpClient",
    "McpError",
    "McpHttpClient",
    "McpManager",
    "McpProcessExited",
    "McpProtocolError",
    "McpServer",
    "McpServerState",
    "McpStdioClient",
    "McpTimeoutError",
    "McpToolProxy",
    "McpToolResult",
    "McpTransportError",
    "StdioProcessError",
    "StdioTransport",
    "ToolAcl",
    "acl_allows_proxy",
    "build_params_model",
    "create_client",
    "load_servers",
    "make_error",
    "make_notification",
    "make_request",
    "make_response",
    "normalize_tool_result",
    "register_mcp_tools",
    "tool_destructive",
    "tool_read_only",
]
