"""Built-in MCP server exposing an ExtractMe ToolRegistry.

Supports a stdio line loop and a threaded Streamable HTTP endpoint:

* ``POST /mcp`` — JSON-RPC; returns ``application/json`` normally, or one
  ``text/event-stream`` event when the request ``Accept`` header asks for SSE.
* ``GET /health`` — liveness JSON (never exposes tool arguments or secrets).

Only protocol JSON is written to stdout in stdio mode; diagnostics go to
stderr through :mod:`logging`.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import inspect
import json
import logging
import sys
import threading
import traceback
import uuid
from collections.abc import Awaitable, Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, BinaryIO
from urllib.parse import urlsplit

from .. import __version__
from ..tools.base import ToolContext, ToolRegistry, ToolSpec
from .acl import ToolAcl
from .jsonrpc import (
    INTERNAL_ERROR,
    INVALID_PARAMS,
    INVALID_REQUEST,
    METHOD_NOT_FOUND,
    PARSE_ERROR,
    PERMISSION_DENIED,
    REQUEST_TIMEOUT,
    JsonRpcError,
    dumps,
    is_valid_id,
    loads,
    make_error,
    make_response,
)

logger = logging.getLogger("extractme.mcp.server")

ContextFactory = Callable[[], ToolContext | Awaitable[ToolContext]]

CATALOG_TOOL_NAME = "describe_tool_catalog"


class McpServer:
    """JSON-RPC MCP server backed by a :class:`ToolRegistry`."""

    def __init__(
        self,
        registry: ToolRegistry,
        context_factory: ContextFactory,
        server_name: str = "extractme",
        allow_write: bool = False,
        acl: ToolAcl | list[str] | None = None,
        *,
        version: str | None = None,
        page_size: int = 100,
        http_timeout_sec: float = 300.0,
    ):
        if not callable(context_factory):
            raise TypeError("context_factory 必须可调用")
        self.registry = registry
        self.context_factory = context_factory
        self.server_name = server_name
        self.allow_write = allow_write
        if acl is None:
            self.acl: ToolAcl | None = None
        elif isinstance(acl, ToolAcl):
            self.acl = acl
        else:
            self.acl = ToolAcl(acl)
        self.version = version or __version__
        self.page_size = max(1, int(page_size))
        self.http_timeout_sec = float(http_timeout_sec)
        self._http_server: _McpHTTPServer | None = None
        self._http_thread: threading.Thread | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._loop_thread: threading.Thread | None = None

    # -------------------------------------------------------------- policy
    def tool_allowed(self, spec: ToolSpec) -> bool:
        if not self.allow_write and not spec.read_only:
            return False
        if self.acl is None:
            return True
        return self.acl.allows(spec.name, read_only=spec.read_only)

    def _visible_specs(self) -> list[ToolSpec]:
        return [spec for spec in self.registry.specs() if self.tool_allowed(spec)]

    def describe_tool_catalog(self) -> dict[str, Any]:
        tools: list[dict[str, Any]] = []
        for spec in self.registry.specs():
            allowed = self.tool_allowed(spec)
            tools.append(
                {
                    "name": spec.name,
                    "description": spec.description,
                    "read_only": spec.read_only,
                    "destructive": spec.destructive,
                    "pack": spec.pack,
                    "allowed": allowed,
                }
            )
        tools.append(
            {
                "name": CATALOG_TOOL_NAME,
                "description": "返回本 MCP 服务的工具清单与权限。",
                "read_only": True,
                "destructive": False,
                "pack": "mcp",
                "allowed": True,
            }
        )
        return {
            "server": self.server_name,
            "version": self.version,
            "allow_write": self.allow_write,
            "acl": self.acl.describe() if self.acl is not None else None,
            "tools": tools,
        }

    # ----------------------------------------------------------- JSON-RPC
    async def handle_request(self, payload: dict[str, Any] | list[Any] | str | bytes) -> Any:
        """Process one JSON-RPC message or batch and return the response.

        Returns ``None`` for notifications (or an all-notification batch).
        Invalid JSON produces a ``-32700`` error object instead of raising.
        """
        if isinstance(payload, (str, bytes)):
            try:
                decoded = loads(payload)
            except (json.JSONDecodeError, UnicodeDecodeError) as exc:
                return make_error(None, PARSE_ERROR, f"JSON 解析失败: {exc}")
        else:
            decoded = payload
        if isinstance(decoded, list):
            if not decoded:
                return make_error(None, INVALID_REQUEST, "空批量请求")
            responses = []
            for item in decoded:
                response = await self._handle_single(item)
                if response is not None:
                    responses.append(response)
            return responses or None
        return await self._handle_single(decoded)

    async def _handle_single(self, payload: Any) -> dict[str, Any] | None:
        if not isinstance(payload, dict):
            return make_error(None, INVALID_REQUEST, "请求必须是 JSON 对象")
        request_id = payload.get("id")
        if "id" in payload and not is_valid_id(request_id):
            return make_error(None, INVALID_REQUEST, "无效的请求 id")
        if payload.get("jsonrpc") != "2.0":
            return make_error(request_id, INVALID_REQUEST, "jsonrpc 必须为 '2.0'")
        method = payload.get("method")
        if not isinstance(method, str) or not method:
            return make_error(request_id, INVALID_REQUEST, "缺少 method")
        notification = "id" not in payload
        params = payload.get("params", {})
        if params is None:
            params = {}
        if not isinstance(params, (dict, list)):
            if notification:
                return None
            return make_error(request_id, INVALID_PARAMS, "params 必须是对象或数组")
        try:
            result = await self._dispatch(method, params)
        except JsonRpcError as exc:
            if notification:
                logger.warning("MCP 通知 %s 失败: %s", method, exc.message)
                return None
            return exc.to_response(request_id)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.error("MCP 请求 %s 异常: %s\n%s", method, exc, traceback.format_exc(limit=5))
            if notification:
                return None
            return make_error(
                request_id,
                INTERNAL_ERROR,
                f"{type(exc).__name__}: {exc}",
                {"traceback": traceback.format_exc(limit=5)[-2000:]},
            )
        if notification:
            return None
        return make_response(request_id, result)

    async def _dispatch(self, method: str, params: dict[str, Any] | list[Any]) -> Any:
        if method == "initialize":
            return self._initialize(params)
        if method in ("notifications/initialized", "notifications/cancelled"):
            return {}
        if method == "ping":
            return {}
        if method == "tools/list":
            return self._list_tools(params)
        if method == "tools/call":
            return await self._call_tool(params)
        if method == "resources/list":
            return {"resources": []}
        if method == "prompts/list":
            return {"prompts": []}
        if method == "logging/setLevel":
            return {}
        raise JsonRpcError(METHOD_NOT_FOUND, f"未实现的方法: {method}")

    def _initialize(self, params: dict[str, Any] | list[Any]) -> dict[str, Any]:
        requested = params.get("protocolVersion") if isinstance(params, dict) else None
        from .client import PROTOCOL_VERSION, SUPPORTED_PROTOCOL_VERSIONS

        protocol = str(requested) if requested in SUPPORTED_PROTOCOL_VERSIONS else PROTOCOL_VERSION
        return {
            "protocolVersion": protocol,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": self.server_name, "version": self.version},
            "instructions": (
                "ExtractMe 取证工具服务。工具默认只读; 写工具需服务端显式开启, "
                "部分工具还需人工确认。"
            ),
        }

    def _tool_definition(self, spec: ToolSpec) -> dict[str, Any]:
        return {
            "name": spec.name,
            "description": spec.description,
            "inputSchema": spec.params.model_json_schema(),
            "annotations": {
                "readOnlyHint": spec.read_only,
                "destructiveHint": spec.destructive,
            },
        }

    def _catalog_definition(self) -> dict[str, Any]:
        return {
            "name": CATALOG_TOOL_NAME,
            "description": "返回本 MCP 服务的工具清单、只读标记与当前 ACL 决策。",
            "inputSchema": {"type": "object", "properties": {}},
            "annotations": {"readOnlyHint": True, "destructiveHint": False},
        }

    def _list_tools(self, params: dict[str, Any] | list[Any]) -> dict[str, Any]:
        if not isinstance(params, dict):
            raise JsonRpcError(INVALID_PARAMS, "tools/list params 必须是对象")
        cursor = params.get("cursor")
        offset = 0
        if cursor is not None:
            try:
                offset = int(cursor)
            except (TypeError, ValueError) as exc:
                raise JsonRpcError(INVALID_PARAMS, f"无效 cursor: {cursor!r}") from exc
            if offset < 0:
                raise JsonRpcError(INVALID_PARAMS, f"无效 cursor: {cursor!r}")
        tools = [self._tool_definition(spec) for spec in self._visible_specs()]
        tools.append(self._catalog_definition())
        page = tools[offset : offset + self.page_size]
        result: dict[str, Any] = {"tools": page}
        next_offset = offset + self.page_size
        if next_offset < len(tools):
            result["nextCursor"] = str(next_offset)
        return result

    async def _call_tool(self, params: dict[str, Any] | list[Any]) -> dict[str, Any]:
        if not isinstance(params, dict):
            raise JsonRpcError(INVALID_PARAMS, "tools/call params 必须是对象")
        name = params.get("name")
        if not isinstance(name, str) or not name.strip():
            raise JsonRpcError(INVALID_PARAMS, "tools/call 缺少工具名 name")
        arguments = params.get("arguments")
        if arguments is None:
            arguments = {}
        if not isinstance(arguments, dict):
            raise JsonRpcError(INVALID_PARAMS, "arguments 必须是对象")
        if name == CATALOG_TOOL_NAME:
            catalog = self.describe_tool_catalog()
            return {
                "content": [{"type": "text", "text": json.dumps(catalog, ensure_ascii=False)}],
                "structuredContent": catalog,
                "isError": False,
            }
        spec = self.registry.get(name)
        if spec is None:
            raise JsonRpcError(
                INVALID_PARAMS,
                f"未知工具: {name}",
                {"code": "TOOL_MISSING", "tool": name},
            )
        if not self.tool_allowed(spec):
            reason = "服务端未开启写工具" if not spec.read_only and not self.allow_write else "ACL 未授权"
            raise JsonRpcError(
                PERMISSION_DENIED,
                f"PERMISSION: 工具 {name} 未授权 ({reason})",
                {"code": "PERMISSION", "tool": name, "read_only": spec.read_only},
            )
        context = await self._make_context()
        envelope = await self.registry.execute(name, arguments, context)
        return self._envelope_to_result(envelope)

    async def _make_context(self) -> ToolContext:
        context = self.context_factory()
        if inspect.isawaitable(context):
            context = await context
        return context

    @staticmethod
    def _envelope_to_result(envelope: dict[str, Any]) -> dict[str, Any]:
        if envelope.get("ok"):
            data = envelope.get("data")
            if data is None:
                data = {}
            structured = data if isinstance(data, dict) else {"data": data}
            text = json.dumps(data, ensure_ascii=False, default=str) if data else "ok"
            result: dict[str, Any] = {
                "content": [{"type": "text", "text": text}],
                "structuredContent": structured,
                "isError": False,
            }
            if envelope.get("warnings"):
                result["_meta"] = {"warnings": envelope["warnings"]}
            return result
        error = envelope.get("error") or {}
        code = error.get("code", "EXEC_FAILED")
        message = error.get("message", "工具执行失败")
        return {
            "content": [{"type": "text", "text": f"{code}: {message}"}],
            "isError": True,
            "_meta": {"error": error},
        }

    # ------------------------------------------------------------- stdio
    async def serve_stdio(
        self,
        reader: BinaryIO | None = None,
        writer: BinaryIO | None = None,
    ) -> None:
        """Serve newline-delimited JSON-RPC until EOF.

        ``stdout`` receives only protocol JSON; all logging uses the
        ``extractme.mcp.server`` logger (stderr by default).
        """
        input_stream = reader if reader is not None else sys.stdin.buffer
        output_stream = writer if writer is not None else sys.stdout.buffer
        logger.info("MCP stdio server %s 启动 (allow_write=%s)", self.server_name, self.allow_write)
        while True:
            line = await asyncio.to_thread(input_stream.readline)
            if not line:
                break
            if isinstance(line, str):
                line = line.encode("utf-8")
            if not line.strip():
                continue
            response = await self.handle_request(line)
            if response is None:
                continue
            try:
                output_stream.write((dumps(response, ascii_only=True) + "\n").encode("utf-8"))
                output_stream.flush()
            except (BrokenPipeError, OSError):
                logger.warning("MCP stdio stdout 已关闭, 停止服务")
                break
        logger.info("MCP stdio server %s 退出", self.server_name)

    def serve_stdio_sync(self) -> None:
        asyncio.run(self.serve_stdio())

    # -------------------------------------------------------------- HTTP
    def health(self) -> dict[str, Any]:
        return {
            "status": "ok",
            "server": self.server_name,
            "version": self.version,
            "tools": len(self.registry.names()),
            "visible_tools": len(self._visible_specs()),
            "allow_write": self.allow_write,
        }

    @property
    def http_url(self) -> str | None:
        if self._http_server is None:
            return None
        host, port = self._http_server.server_address[:2]
        host_text = host.decode("ascii", "replace") if isinstance(host, bytes) else str(host)
        if host_text in ("0.0.0.0", "::", ""):
            host_text = "127.0.0.1"
        return f"http://{host_text}:{port}"

    def _ensure_http_loop(self) -> asyncio.AbstractEventLoop:
        if self._loop is not None and not self._loop.is_closed():
            return self._loop
        loop = asyncio.new_event_loop()
        self._loop = loop

        def run() -> None:
            asyncio.set_event_loop(loop)
            loop.run_forever()

        self._loop_thread = threading.Thread(
            target=run, name=f"extractme-mcp-{self.server_name}", daemon=True
        )
        self._loop_thread.start()
        return loop

    def _handle_in_loop(self, payload: Any) -> Any:
        loop = self._ensure_http_loop()
        future = asyncio.run_coroutine_threadsafe(self.handle_request(payload), loop)
        try:
            return future.result(timeout=self.http_timeout_sec)
        except concurrent.futures.TimeoutError:
            future.cancel()
            raise

    def _new_http_server(self, host: str, port: int) -> _McpHTTPServer:
        return _McpHTTPServer((host, port), self)

    def start_http_in_thread(self, host: str = "127.0.0.1", port: int = 0) -> ThreadingHTTPServer:
        """Start ``POST /mcp`` + ``GET /health`` in daemon threads; return the server."""
        if self._http_server is not None:
            return self._http_server
        self._ensure_http_loop()
        httpd = self._new_http_server(host, port)
        self._http_server = httpd
        thread = threading.Thread(
            target=httpd.serve_forever,
            name=f"extractme-mcp-http-{self.server_name}",
            daemon=True,
        )
        self._http_thread = thread
        thread.start()
        logger.info("MCP HTTP server 监听 %s", self.http_url)
        return httpd

    def serve_http(self, host: str = "127.0.0.1", port: int = 8000, block: bool = True) -> ThreadingHTTPServer:
        """Serve HTTP; ``block=True`` runs ``serve_forever`` in the caller thread."""
        if not block:
            return self.start_http_in_thread(host, port)
        if self._http_server is not None:
            raise RuntimeError("MCP HTTP server 已在运行")
        self._ensure_http_loop()
        httpd = self._new_http_server(host, port)
        self._http_server = httpd
        logger.info("MCP HTTP server 监听 %s", self.http_url)
        try:
            httpd.serve_forever()
        finally:
            httpd.server_close()
            if self._http_server is httpd:
                self._http_server = None
            self._stop_http_loop()
        return httpd

    def stop_http(self) -> None:
        httpd = self._http_server
        self._http_server = None
        if httpd is not None:
            httpd.shutdown()
            httpd.server_close()
        thread = self._http_thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=5)
        self._http_thread = None
        self._stop_http_loop()

    def _stop_http_loop(self) -> None:
        loop = self._loop
        thread = self._loop_thread
        if loop is None:
            return
        self._loop = None
        self._loop_thread = None
        if loop.is_running():
            loop.call_soon_threadsafe(loop.stop)
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=5)
        if not loop.is_running():
            loop.close()

    async def serve(
        self,
        transport: str = "stdio",
        *,
        host: str = "127.0.0.1",
        port: int = 8000,
    ) -> None:
        if transport == "stdio":
            await self.serve_stdio()
            return
        if transport == "http":
            await asyncio.to_thread(self.serve_http, host, port, True)
            return
        raise ValueError(f"未知 MCP transport: {transport}")


class _McpHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address: tuple[str, int], mcp: McpServer):
        self.mcp = mcp
        super().__init__(address, _McpHTTPHandler)


class _McpHTTPHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server: _McpHTTPServer

    def log_message(self, format: str, *args: Any) -> None:
        logger.debug("MCP HTTP %s - %s", self.address_string(), format % args)

    def do_GET(self) -> None:
        path = urlsplit(self.path).path
        if path == "/health":
            self._send_json(200, self.server.mcp.health())
            return
        if path == "/mcp":
            self._send_json(
                405,
                make_error(None, INVALID_REQUEST, "GET /mcp 不支持长连接; 请使用 POST"),
                {"Allow": "POST"},
            )
            return
        self._send_json(404, {"error": "not found", "path": path})

    def do_POST(self) -> None:
        path = urlsplit(self.path).path
        if path != "/mcp":
            self._send_json(404, {"error": "not found", "path": path})
            return
        try:
            length = int(self.headers.get("Content-Length", "0") or "0")
        except ValueError:
            length = 0
        body = self.rfile.read(length) if length > 0 else b""
        try:
            payload = json.loads(body.decode("utf-8")) if body else None
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            self._send_json(
                400,
                make_error(None, PARSE_ERROR, f"JSON 解析失败: {exc}"),
            )
            return
        if payload is None:
            self._send_json(400, make_error(None, PARSE_ERROR, "空请求体"))
            return
        session_id = self.headers.get("Mcp-Session-Id") if hasattr(self.headers, "get") else None
        if not session_id and self._contains_initialize(payload):
            session_id = uuid.uuid4().hex
        try:
            response = self.server.mcp._handle_in_loop(payload)
        except concurrent.futures.TimeoutError:
            self._send_json(
                504,
                make_error(None, REQUEST_TIMEOUT, "MCP 请求超时"),
                session_id=session_id,
            )
            return
        except Exception as exc:
            logger.error("MCP HTTP 处理异常: %s\n%s", exc, traceback.format_exc(limit=5))
            self._send_json(
                500,
                make_error(None, INTERNAL_ERROR, f"{type(exc).__name__}: {exc}"),
                session_id=session_id,
            )
            return
        if response is None:
            self._send(202, b"", "application/json", session_id=session_id)
            return
        accept = self.headers.get("Accept", "")
        if "text/event-stream" in accept.lower():
            body_text = f"event: message\ndata: {dumps(response)}\n\n".encode()
            self._send(200, body_text, "text/event-stream", session_id=session_id)
            return
        self._send_json(200, response, session_id=session_id)

    @staticmethod
    def _contains_initialize(payload: Any) -> bool:
        items = payload if isinstance(payload, list) else [payload]
        return any(isinstance(item, dict) and item.get("method") == "initialize" for item in items)

    def _send_json(
        self,
        status: int,
        payload: Any,
        headers: dict[str, str] | None = None,
        *,
        session_id: str | None = None,
    ) -> None:
        body = dumps(payload, ascii_only=False).encode("utf-8")
        self._send(status, body, "application/json", headers=headers, session_id=session_id)

    def _send(
        self,
        status: int,
        body: bytes,
        content_type: str,
        headers: dict[str, str] | None = None,
        *,
        session_id: str | None = None,
    ) -> None:
        try:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            if session_id:
                self.send_header("Mcp-Session-Id", session_id)
            for key, value in (headers or {}).items():
                self.send_header(key, value)
            self.end_headers()
            if body:
                self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            logger.debug("MCP HTTP 客户端提前断开")


__all__ = ["CATALOG_TOOL_NAME", "McpServer"]
