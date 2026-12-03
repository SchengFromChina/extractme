#!/usr/bin/env python3
"""Tiny stdlib-only MCP stdio server used by the unit tests.

Tools
-----
``echo``        text -> text / structuredContent {"echo": text}
``add``         a, b -> {"sum": a + b}
``fail``        returns an ``isError`` tool result
``slow``        sleeps ``delay`` seconds (timeout tests)
``write_note``  non-read-only tool (ACL tests)

Environment
-----------
``MCP_ECHO_STDERR``          any value -> emit a startup line on stderr
``MCP_ECHO_STDERR=verbose``  also log every handled method
``MCP_ECHO_PAGE_SIZE``       positive int -> paginate ``tools/list`` with cursor
"""

from __future__ import annotations

import json
import os
import sys
import time
from typing import Any

PROTOCOL_VERSIONS = ("2025-06-18", "2024-11-05")
SERVER_INFO = {"name": "fake-echo", "version": "0.1.0"}

TOOLS: list[dict[str, Any]] = [
    {
        "name": "echo",
        "description": "Echo the supplied text.",
        "inputSchema": {
            "type": "object",
            "properties": {"text": {"type": "string", "description": "text to echo"}},
            "required": ["text"],
        },
        "annotations": {"readOnlyHint": True},
    },
    {
        "name": "add",
        "description": "Add two integers.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "a": {"type": "integer"},
                "b": {"type": "integer"},
            },
            "required": ["a", "b"],
        },
        "annotations": {"readOnlyHint": True},
    },
    {
        "name": "fail",
        "description": "Always returns a tool-level error.",
        "inputSchema": {
            "type": "object",
            "properties": {"message": {"type": "string"}},
        },
        "annotations": {"readOnlyHint": True},
    },
    {
        "name": "slow",
        "description": "Sleep for delay seconds.",
        "inputSchema": {
            "type": "object",
            "properties": {"delay": {"type": "number", "default": 1.0}},
        },
        "annotations": {"readOnlyHint": True},
    },
    {
        "name": "write_note",
        "description": "Pretend to save a note (non read-only).",
        "inputSchema": {
            "type": "object",
            "properties": {"note": {"type": "string"}},
            "required": ["note"],
        },
        "annotations": {"readOnlyHint": False, "destructiveHint": True},
    },
    {
        "name": "crash",
        "description": "Exit the server without responding (process-exit test).",
        "inputSchema": {"type": "object", "properties": {}},
        "annotations": {"readOnlyHint": True},
    },
]


def log(message: str) -> None:
    sys.stderr.write(message + "\n")
    sys.stderr.flush()


def result_text(text: str, structured: Any = None, *, is_error: bool = False) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "content": [{"type": "text", "text": text}],
        "isError": is_error,
    }
    if structured is not None:
        payload["structuredContent"] = structured
    return payload


def handle_tool_call(params: dict[str, Any]) -> dict[str, Any]:
    name = params.get("name")
    arguments = params.get("arguments") or {}
    if not isinstance(arguments, dict):
        return error(-32602, "arguments must be an object")
    if name == "echo":
        text = str(arguments.get("text", ""))
        return result_text(text, {"echo": text})
    if name == "add":
        total = int(arguments.get("a", 0)) + int(arguments.get("b", 0))
        return result_text(str(total), {"sum": total})
    if name == "fail":
        return result_text(str(arguments.get("message", "intentional failure")), is_error=True)
    if name == "slow":
        time.sleep(float(arguments.get("delay", 1.0)))
        return result_text("done", {"slept": arguments.get("delay", 1.0)})
    if name == "write_note":
        note = str(arguments.get("note", ""))
        return result_text("saved", {"saved": note})
    if name == "crash":
        # Leave without a JSON-RPC response so the client sees EOF.
        raise SystemExit(9)
    return error(
        -32602,
        f"unknown tool: {name}",
        {"code": "TOOL_MISSING", "tool": name},
    )


def handle_tools_list(params: dict[str, Any]) -> dict[str, Any]:
    try:
        page_size = int(os.environ.get("MCP_ECHO_PAGE_SIZE", "0"))
    except ValueError:
        page_size = 0
    cursor = params.get("cursor")
    offset = 0
    if cursor is not None:
        try:
            offset = int(cursor)
        except (TypeError, ValueError):
            return error(-32602, f"invalid cursor: {cursor!r}")
    if offset < 0 or offset > len(TOOLS):
        return error(-32602, f"invalid cursor: {cursor!r}")
    page = TOOLS[offset:] if page_size <= 0 else TOOLS[offset : offset + page_size]
    payload: dict[str, Any] = {"tools": page}
    next_offset = offset + len(page)
    if page_size > 0 and next_offset < len(TOOLS):
        payload["nextCursor"] = str(next_offset)
    return payload


def error(code: int, message: str, data: Any = None) -> dict[str, Any]:
    payload: dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        payload["data"] = data
    return payload


def handle(payload: Any) -> dict[str, Any] | None:
    if not isinstance(payload, dict):
        return {"jsonrpc": "2.0", "id": None, "error": error(-32600, "invalid request")}
    request_id = payload.get("id")
    if payload.get("jsonrpc") != "2.0" or not isinstance(payload.get("method"), str):
        return {"jsonrpc": "2.0", "id": request_id, "error": error(-32600, "invalid request")}
    method = payload["method"]
    params = payload.get("params") or {}
    if not isinstance(params, dict):
        params = {}
    if os.environ.get("MCP_ECHO_STDERR") == "verbose":
        log(f"[fake-echo] method={method}")
    if method.startswith("notifications/"):
        return None
    if method == "initialize":
        requested = params.get("protocolVersion")
        protocol = requested if requested in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0]
        return {
            "jsonrpc": "2.0",
            "id": request_id,
            "result": {
                "protocolVersion": protocol,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": SERVER_INFO,
            },
        }
    if method == "ping":
        return {"jsonrpc": "2.0", "id": request_id, "result": {}}
    if method == "tools/list":
        listed = handle_tools_list(params)
        if "tools" in listed:
            return {"jsonrpc": "2.0", "id": request_id, "result": listed}
        return {"jsonrpc": "2.0", "id": request_id, "error": listed}
    if method == "tools/call":
        called = handle_tool_call(params)
        if "content" in called:
            return {"jsonrpc": "2.0", "id": request_id, "result": called}
        return {"jsonrpc": "2.0", "id": request_id, "error": called}
    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "error": error(-32601, f"method not found: {method}"),
    }


def write_message(message: Any) -> None:
    data = json.dumps(message, ensure_ascii=True, separators=(",", ":"))
    sys.stdout.write(data + "\n")
    sys.stdout.flush()


def main() -> int:
    if os.environ.get("MCP_ECHO_STDERR"):
        log("fake-echo ready")
    for raw in sys.stdin.buffer:
        text = raw.decode("utf-8", errors="replace").strip()
        if not text:
            continue
        try:
            payload = json.loads(text)
        except json.JSONDecodeError as exc:
            write_message(
                {
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": error(-32700, f"parse error: {exc}"),
                }
            )
            continue
        if isinstance(payload, list):
            if not payload:
                write_message(
                    {
                        "jsonrpc": "2.0",
                        "id": None,
                        "error": error(-32600, "empty batch"),
                    }
                )
                continue
            responses = [response for item in payload if (response := handle(item)) is not None]
            if responses:
                write_message(responses)
            continue
        response = handle(payload)
        if response is not None:
            write_message(response)
    return 0


if __name__ == "__main__":
    sys.exit(main())
