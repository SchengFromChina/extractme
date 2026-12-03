"""MCP clients: stdio subprocess and Streamable HTTP.

Both clients implement the same small surface::

    await client.start()            # spawn / connect + initialize handshake
    tools = await client.list_tools()
    result = await client.call_tool("echo", {"text": "hi"})
    await client.close()

``start()`` performs ``initialize`` and then sends
``notifications/initialized``.  Requests carry monotonic integer ids; the
stdio reader loop resolves the matching pending future, while the HTTP client
accepts either ``application/json`` or ``text/event-stream`` responses.

MCP results are normalised into :class:`McpToolResult`: text items are joined
into ``text``, ``structuredContent`` is preserved, and ``isError`` is surfaced
to callers.
"""

from __future__ import annotations

import asyncio
import itertools
import json
import logging
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable

import httpx

from .jsonrpc import (
    CLIENT_CLOSED,
    INTERNAL_ERROR,
    REQUEST_TIMEOUT,
    SERVER_ERROR,
    make_notification,
    make_request,
)
from .transport import StdioProcessError, StdioTransport

logger = logging.getLogger("extractme.mcp.client")

PROTOCOL_VERSION = "2025-06-18"
SUPPORTED_PROTOCOL_VERSIONS = ("2025-06-18", "2024-11-05")
CLIENT_NAME = "extractme"
CLIENT_VERSION = "0.1.0"

_MISSING = object()


class McpError(RuntimeError):
    def __init__(self, message: str, *, code: int = SERVER_ERROR, data: Any = None):
        super().__init__(message)
        self.code = code
        self.data = data


class McpTimeoutError(McpError):
    def __init__(self, message: str, *, data: Any = None):
        super().__init__(message, code=REQUEST_TIMEOUT, data=data)


class McpProtocolError(McpError):
    pass


class McpTransportError(McpError):
    def __init__(self, message: str, *, data: Any = None):
        super().__init__(message, code=SERVER_ERROR, data=data)


class McpProcessExited(McpTransportError):
    pass


@dataclass(slots=True)
class McpToolResult:
    content: list[dict[str, Any]] = field(default_factory=list)
    structured_content: Any = None
    is_error: bool = False
    text: str = ""
    raw: dict[str, Any] = field(default_factory=dict)

    @property
    def data(self) -> Any:
        return self.structured_content

    def to_dict(self) -> dict[str, Any]:
        return {
            "content": list(self.content),
            "structuredContent": self.structured_content,
            "isError": self.is_error,
            "text": self.text,
        }

    def __getitem__(self, key: str) -> Any:
        if key in ("content",):
            return self.content
        if key in ("structuredContent", "structured_content", "data"):
            return self.structured_content
        if key in ("isError", "is_error"):
            return self.is_error
        if key == "text":
            return self.text
        if key == "raw":
            return self.raw
        raise KeyError(key)

    def get(self, key: str, default: Any = None) -> Any:
        try:
            return self[key]
        except KeyError:
            return default

    def to_tool_output(self) -> Any:
        """Convert to :class:`extractme.tools.base.ToolOutput`."""
        from ..tools.base import ToolOutput

        data: Any = self.structured_content
        if data is None:
            data = {"content": self.content, "text": self.text} if self.content else {"result": self.raw}
        elif not isinstance(data, dict):
            data = {"value": data, "text": self.text}
        warnings = [self.text] if self.is_error and self.text else []
        return ToolOutput(data=data, warnings=warnings)


def normalize_tool_result(result: dict[str, Any]) -> McpToolResult:
    content_raw = result.get("content")
    content: list[dict[str, Any]] = []
    if isinstance(content_raw, list):
        content = [
            item if isinstance(item, dict) else {"type": "text", "text": str(item)}
            for item in content_raw
        ]
    elif content_raw is not None:
        content = [{"type": "text", "text": str(content_raw)}]
    text_parts = [
        str(item.get("text", ""))
        for item in content
        if item.get("type") == "text" and item.get("text") is not None
    ]
    structured = result.get("structuredContent")
    return McpToolResult(
        content=content,
        structured_content=structured,
        is_error=bool(result.get("isError", False)),
        text="\n".join(part for part in text_parts if part),
        raw=result,
    )


@runtime_checkable
class McpClient(Protocol):
    server_name: str
    timeout_sec: float

    async def start(self) -> dict[str, Any]: ...

    async def list_tools(self) -> list[dict[str, Any]]: ...

    async def call_tool(self, name: str, arguments: dict[str, Any] | None = None) -> McpToolResult: ...

    async def close(self) -> None: ...


def initialize_params() -> dict[str, Any]:
    return {
        "protocolVersion": PROTOCOL_VERSION,
        "capabilities": {},
        "clientInfo": {"name": CLIENT_NAME, "version": CLIENT_VERSION},
    }


class _InitializableClient:
    server_name: str
    timeout_sec: float
    protocol_version: str | None = None
    server_info: dict[str, Any]
    server_capabilities: dict[str, Any]
    initialized: bool

    def _init_state(self, server_name: str, timeout_sec: float) -> None:
        self.server_name = server_name
        self.timeout_sec = float(timeout_sec)
        self.protocol_version = None
        self.server_info = {}
        self.server_capabilities = {}
        self.initialized = False

    async def _initialize_handshake(self) -> dict[str, Any]:
        result = await self._request("initialize", initialize_params(), timeout=self.timeout_sec)
        if not isinstance(result, dict):
            raise McpProtocolError("initialize 返回结果不是对象")
        self.protocol_version = str(result.get("protocolVersion") or PROTOCOL_VERSION)
        self.server_info = dict(result.get("serverInfo") or {})
        self.server_capabilities = dict(result.get("capabilities") or {})
        await self._notify("notifications/initialized")
        self.initialized = True
        return result

    async def _request(self, method: str, params: Any = None, *, timeout: float | None = None) -> Any:
        raise NotImplementedError

    async def _notify(self, method: str, params: Any = None) -> None:
        raise NotImplementedError


class McpStdioClient(_InitializableClient):
    """JSON-RPC over a child process' stdin/stdout.

    ``env`` is merged over the current environment.  ``stderr`` is drained in
    the background into a bounded deque; it is included in process-exit errors
    and exposed through :attr:`stderr_text`.
    """

    def __init__(
        self,
        command: str,
        args: list[str] | None = None,
        *,
        env: dict[str, str] | None = None,
        timeout_sec: float = 120.0,
        cwd: str | None = None,
        server_name: str = "stdio",
        stderr_limit: int = 200,
        stream_limit: int = 4 * 1024 * 1024,
    ):
        self._init_state(server_name, timeout_sec)
        self.transport = StdioTransport(
            command,
            args,
            env=env,
            cwd=cwd,
            stderr_limit=stderr_limit,
            stream_limit=stream_limit,
        )
        self._pending: dict[int, asyncio.Future[dict[str, Any]]] = {}
        self._ids = itertools.count(1)
        self._reader_task: asyncio.Task[None] | None = None
        self._started = False
        self._closing = False
        self._dead = False
        self.exit_code: int | None = None

    # ------------------------------------------------------------- lifecycle
    async def start(self) -> dict[str, Any]:
        if self._started:
            return self.server_info
        if self._dead:
            raise McpProcessExited(f"MCP stdio 服务 {self.server_name!r} 已退出, 不能复用客户端")
        self._closing = False
        await self.transport.start()
        self._reader_task = asyncio.create_task(
            self._read_loop(), name=f"mcp-reader-{self.server_name}"
        )
        try:
            await self._initialize_handshake()
        except BaseException:
            await self.close()
            raise
        self._started = True
        return self.server_info

    async def close(self) -> None:
        if self._closing:
            return
        self._closing = True
        self._fail_pending(McpError("MCP 客户端已关闭", code=CLIENT_CLOSED))
        if self._reader_task is not None:
            self._reader_task.cancel()
            await asyncio.gather(self._reader_task, return_exceptions=True)
            self._reader_task = None
        await self.transport.terminate()
        self.exit_code = self.transport.process.returncode if self.transport.process else None
        self._started = False
        self.initialized = False

    async def __aenter__(self) -> McpStdioClient:
        await self.start()
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        await self.close()

    # --------------------------------------------------------------- requests
    async def list_tools(self) -> list[dict[str, Any]]:
        tools: list[dict[str, Any]] = []
        cursor: str | None = None
        seen_cursors: set[str] = set()
        while True:
            params: dict[str, Any] = {} if cursor is None else {"cursor": cursor}
            result = await self._request("tools/list", params, timeout=self.timeout_sec)
            if not isinstance(result, dict):
                raise McpProtocolError("tools/list 返回结果不是对象")
            page = result.get("tools", [])
            if not isinstance(page, list):
                raise McpProtocolError("tools/list tools 字段不是数组")
            tools.extend(tool for tool in page if isinstance(tool, dict))
            next_cursor = result.get("nextCursor")
            if not next_cursor:
                break
            cursor = str(next_cursor)
            if cursor in seen_cursors:
                raise McpProtocolError(f"tools/list 返回重复 cursor: {cursor}")
            seen_cursors.add(cursor)
        return tools

    async def call_tool(self, name: str, arguments: dict[str, Any] | None = None) -> McpToolResult:
        result = await self._request(
            "tools/call",
            {"name": name, "arguments": dict(arguments or {})},
            timeout=self.timeout_sec,
        )
        if not isinstance(result, dict):
            raise McpProtocolError("tools/call 返回结果不是对象")
        return normalize_tool_result(result)

    async def ping(self) -> dict[str, Any]:
        result = await self._request("ping", {}, timeout=self.timeout_sec)
        return result if isinstance(result, dict) else {}

    # ------------------------------------------------------------- internals
    @property
    def stderr_lines(self) -> list[str]:
        return self.transport.stderr_snapshot()

    @property
    def stderr(self) -> list[str]:
        return self.stderr_lines

    @property
    def stderr_text(self) -> str:
        return self.transport.stderr_text

    @property
    def pid(self) -> int | None:
        return self.transport.pid

    @property
    def process(self) -> Any:
        return self.transport.process

    @property
    def command(self) -> str:
        return self.transport.command

    @property
    def args(self) -> list[str]:
        return self.transport.args

    @property
    def running(self) -> bool:
        return self._started and self.transport.running and not self._dead

    def _ensure_ready(self) -> None:
        if self._dead or not self.transport.running:
            raise McpProcessExited(
                f"MCP stdio 服务 {self.server_name!r} 未运行",
                data={"exit_code": self.exit_code, "stderr": self.stderr_text[-2000:]},
            )

    async def _request(self, method: str, params: Any = None, *, timeout: float | None = None) -> Any:
        self._ensure_ready()
        request_id = next(self._ids)
        payload = make_request(request_id, method, params)
        future: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._pending[request_id] = future
        try:
            await self.transport.send_line(json.dumps(payload, ensure_ascii=True, separators=(",", ":")))
            effective = self.timeout_sec if timeout is None else timeout
            message = await asyncio.wait_for(future, timeout=effective)
        except TimeoutError as exc:
            raise McpTimeoutError(
                f"MCP 请求超时: {method} ({timeout if timeout is not None else self.timeout_sec}s)",
                data={"method": method, "server": self.server_name},
            ) from exc
        except StdioProcessError as exc:
            raise McpProcessExited(str(exc), data={"stderr": self.stderr_text[-2000:]}) from exc
        finally:
            self._pending.pop(request_id, None)
            if not future.done():
                future.cancel()
        return self._extract_result(message, method)

    async def _notify(self, method: str, params: Any = None) -> None:
        self._ensure_ready()
        payload = make_notification(method, params)
        try:
            await self.transport.send_line(json.dumps(payload, ensure_ascii=True, separators=(",", ":")))
        except StdioProcessError as exc:
            raise McpProcessExited(str(exc), data={"stderr": self.stderr_text[-2000:]}) from exc

    def _extract_result(self, message: dict[str, Any], method: str) -> Any:
        error = message.get("error")
        if isinstance(error, dict):
            code = int(error.get("code", INTERNAL_ERROR))
            text = str(error.get("message", f"{method} 调用失败"))
            raise McpError(text, code=code, data=error.get("data"))
        if "result" not in message:
            raise McpProtocolError(f"{method} 响应缺少 result/error")
        return message["result"]

    async def _read_loop(self) -> None:
        reason = "stdout 已关闭"
        try:
            while True:
                line = await self.transport.readline()
                if not line:
                    break
                text = line.decode("utf-8", errors="replace").strip()
                if not text:
                    continue
                try:
                    payload = json.loads(text)
                except json.JSONDecodeError:
                    logger.warning("MCP stdio 服务 %s 输出非 JSON 行: %.200s", self.server_name, text)
                    continue
                await self._dispatch(payload)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            reason = f"读取循环异常: {type(exc).__name__}: {exc}"
            logger.debug("MCP stdio reader 结束: %s", reason)
        finally:
            self._dead = True
            process = self.transport.process
            self.exit_code = process.returncode if process is not None else None
            detail = {
                "exit_code": self.exit_code,
                "stderr": self.stderr_text[-2000:],
                "reason": reason,
            }
            suffix = f" (exit code {self.exit_code})" if self.exit_code is not None else ""
            self._fail_pending(
                McpProcessExited(
                    f"MCP stdio 服务 {self.server_name!r} 已断开{suffix}",
                    data=detail,
                )
            )

    async def _dispatch(self, payload: Any) -> None:
        if isinstance(payload, list):
            for item in payload:
                await self._dispatch(item)
            return
        if not isinstance(payload, dict):
            return
        if "method" in payload:
            if "id" in payload:
                error = {
                    "jsonrpc": "2.0",
                    "id": payload.get("id"),
                    "error": {"code": -32601, "message": "客户端不支持服务端发起的请求"},
                }
                await self.transport.send_line(json.dumps(error, ensure_ascii=True, separators=(",", ":")))
            return
        request_id = payload.get("id")
        if not isinstance(request_id, int) or isinstance(request_id, bool):
            return
        future = self._pending.get(request_id)
        if future is None or future.done():
            logger.debug("MCP stdio 忽略未知响应 id=%s", request_id)
            return
        future.set_result(payload)

    def _fail_pending(self, exc: Exception) -> None:
        for future in list(self._pending.values()):
            if not future.done():
                future.set_exception(exc)
        self._pending.clear()


class McpHttpClient(_InitializableClient):
    """Streamable HTTP JSON-RPC client.

    Accepts ``application/json`` and ``text/event-stream`` responses.  The
    ``Mcp-Session-Id`` response header is captured during initialize and sent
    on every subsequent request.
    """

    def __init__(
        self,
        url: str,
        *,
        timeout_sec: float = 120.0,
        headers: dict[str, str] | None = None,
        server_name: str = "http",
        session_id: str | None = None,
    ):
        if not url:
            raise ValueError("MCP HTTP url 不能为空")
        self._init_state(server_name, timeout_sec)
        self.url = url
        self.headers = dict(headers or {})
        self.session_id = session_id
        self._http: httpx.AsyncClient | None = None
        self._ids = itertools.count(1)
        self._started = False
        self._closing = False

    async def start(self) -> dict[str, Any]:
        if self._started:
            return self.server_info
        self._closing = False
        self._http = httpx.AsyncClient(timeout=httpx.Timeout(self.timeout_sec))
        try:
            await self._initialize_handshake()
        except BaseException:
            await self.close()
            raise
        self._started = True
        return self.server_info

    async def close(self) -> None:
        if self._closing:
            return
        self._closing = True
        if self._http is not None:
            await self._http.aclose()
            self._http = None
        self._started = False
        self.initialized = False

    async def __aenter__(self) -> McpHttpClient:
        await self.start()
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        await self.close()

    async def list_tools(self) -> list[dict[str, Any]]:
        tools: list[dict[str, Any]] = []
        cursor: str | None = None
        seen_cursors: set[str] = set()
        while True:
            params: dict[str, Any] = {} if cursor is None else {"cursor": cursor}
            result = await self._request("tools/list", params, timeout=self.timeout_sec)
            if not isinstance(result, dict):
                raise McpProtocolError("tools/list 返回结果不是对象")
            page = result.get("tools", [])
            if not isinstance(page, list):
                raise McpProtocolError("tools/list tools 字段不是数组")
            tools.extend(tool for tool in page if isinstance(tool, dict))
            next_cursor = result.get("nextCursor")
            if not next_cursor:
                break
            cursor = str(next_cursor)
            if cursor in seen_cursors:
                raise McpProtocolError(f"tools/list 返回重复 cursor: {cursor}")
            seen_cursors.add(cursor)
        return tools

    async def call_tool(self, name: str, arguments: dict[str, Any] | None = None) -> McpToolResult:
        result = await self._request(
            "tools/call",
            {"name": name, "arguments": dict(arguments or {})},
            timeout=self.timeout_sec,
        )
        if not isinstance(result, dict):
            raise McpProtocolError("tools/call 返回结果不是对象")
        return normalize_tool_result(result)

    async def ping(self) -> dict[str, Any]:
        result = await self._request("ping", {}, timeout=self.timeout_sec)
        return result if isinstance(result, dict) else {}

    # ------------------------------------------------------------- internals
    def _ensure_client(self) -> httpx.AsyncClient:
        if self._http is None:
            raise McpError("MCP HTTP 客户端未启动", code=CLIENT_CLOSED)
        return self._http

    def _headers(self) -> dict[str, str]:
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            **self.headers,
        }
        if self.session_id:
            headers["Mcp-Session-Id"] = self.session_id
        if self.protocol_version:
            headers["MCP-Protocol-Version"] = self.protocol_version
        return headers

    def _capture_session(self, headers: httpx.Headers) -> None:
        value = headers.get("mcp-session-id")
        if value:
            self.session_id = value

    async def _request(self, method: str, params: Any = None, *, timeout: float | None = None) -> Any:
        request_id = next(self._ids)
        payload = make_request(request_id, method, params)
        try:
            message = await self._post(payload, request_id, timeout=timeout)
        except httpx.TimeoutException as exc:
            raise McpTimeoutError(
                f"MCP HTTP 请求超时: {method} ({timeout if timeout is not None else self.timeout_sec}s)",
                data={"method": method, "url": self.url},
            ) from exc
        except httpx.HTTPError as exc:
            raise McpTransportError(f"MCP HTTP 传输失败: {exc}", data={"url": self.url}) from exc
        if message is _MISSING or message is None:
            raise McpProtocolError(f"{method} 未收到匹配 id={request_id} 的响应")
        return self._extract_result(message, method)

    async def _notify(self, method: str, params: Any = None) -> None:
        payload = make_notification(method, params)
        try:
            await self._post(payload, None, timeout=self.timeout_sec)
        except httpx.TimeoutException as exc:
            raise McpTimeoutError(f"MCP HTTP 通知超时: {method}") from exc
        except httpx.HTTPError as exc:
            raise McpTransportError(f"MCP HTTP 传输失败: {exc}", data={"url": self.url}) from exc

    async def _post(self, payload: dict[str, Any], request_id: int | None, *, timeout: float | None) -> Any:
        client = self._ensure_client()
        effective = self.timeout_sec if timeout is None else timeout
        async with client.stream(
            "POST",
            self.url,
            content=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers=self._headers(),
            timeout=httpx.Timeout(effective),
        ) as response:
            self._capture_session(response.headers)
            if response.status_code >= 400:
                body = (await response.aread()).decode("utf-8", errors="replace")
                raise McpTransportError(
                    f"MCP HTTP {response.status_code}: {body[:500]}",
                    data={"status": response.status_code, "body": body[:2000]},
                )
            if request_id is None:
                await response.aread()
                return None
            content_type = response.headers.get("content-type", "")
            if "text/event-stream" in content_type.lower():
                return await self._read_sse(response, request_id)
            raw_body = await response.aread()
            if not raw_body.strip():
                return _MISSING
            try:
                parsed = json.loads(raw_body)
            except json.JSONDecodeError as exc:
                raise McpProtocolError(f"MCP HTTP 响应不是 JSON: {raw_body[:200]!r}") from exc
            return self._pick_response(parsed, request_id)

    async def _read_sse(self, response: httpx.Response, request_id: int) -> Any:
        data_lines: list[str] = []
        async for line in response.aiter_lines():
            if line == "":
                if not data_lines:
                    continue
                chunk = "\n".join(data_lines)
                data_lines = []
                found = self._parse_event(chunk, request_id)
                if found is not _MISSING:
                    return found
                continue
            if line.startswith(":"):
                continue
            field, _, value = line.partition(":")
            if field == "data":
                data_lines.append(value[1:] if value.startswith(" ") else value)
        if data_lines:
            return self._parse_event("\n".join(data_lines), request_id)
        return _MISSING

    def _parse_event(self, chunk: str, request_id: int) -> Any:
        try:
            parsed = json.loads(chunk)
        except json.JSONDecodeError:
            logger.warning("MCP SSE 事件不是 JSON: %.200s", chunk)
            return _MISSING
        return self._pick_response(parsed, request_id)

    def _pick_response(self, parsed: Any, request_id: int) -> Any:
        if isinstance(parsed, list):
            for item in parsed:
                if isinstance(item, dict) and item.get("id") == request_id:
                    return item
            return _MISSING
        if not isinstance(parsed, dict):
            return _MISSING
        if "id" not in parsed:
            return _MISSING
        if parsed.get("id") != request_id:
            if parsed.get("id") is None and isinstance(parsed.get("error"), dict):
                return parsed
            raise McpProtocolError(
                f"MCP 响应 id 不匹配: 期望 {request_id}, 收到 {parsed.get('id')!r}"
            )
        return parsed

    def _extract_result(self, message: dict[str, Any], method: str) -> Any:
        error = message.get("error")
        if isinstance(error, dict):
            code = int(error.get("code", INTERNAL_ERROR))
            text = str(error.get("message", f"{method} 调用失败"))
            raise McpError(text, code=code, data=error.get("data"))
        if "result" not in message:
            raise McpProtocolError(f"{method} 响应缺少 result/error")
        return message["result"]


async def iter_sse_messages(response: httpx.Response) -> AsyncIterator[dict[str, Any]]:
    """Yield JSON messages from an SSE response (utility for custom clients)."""
    data_lines: list[str] = []
    async for line in response.aiter_lines():
        if line == "":
            if data_lines:
                try:
                    parsed = json.loads("\n".join(data_lines))
                except json.JSONDecodeError:
                    pass
                else:
                    if isinstance(parsed, dict):
                        yield parsed
            data_lines = []
            continue
        if line.startswith(":"):
            continue
        field, _, value = line.partition(":")
        if field == "data":
            data_lines.append(value[1:] if value.startswith(" ") else value)
    if data_lines:
        try:
            parsed = json.loads("\n".join(data_lines))
        except json.JSONDecodeError:
            return
        if isinstance(parsed, dict):
            yield parsed
