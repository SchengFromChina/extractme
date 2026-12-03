"""stdio transport for MCP servers.

Owns the child process, its stdin/stdout pipes and a bounded stderr tail.  The
client layer implements JSON-RPC framing; this module only moves bytes and
tracks process lifecycle.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import shutil
from collections import deque
from pathlib import Path
from typing import Any


class StdioProcessError(RuntimeError):
    """The child process could not be started or is no longer usable."""


def _command_prefix(command: str) -> tuple[str, list[str]]:
    """Resolve a command, wrapping Windows ``.cmd``/``.bat`` shims in cmd.exe.

    ``asyncio.create_subprocess_exec`` cannot execute batch files directly on
    Windows, which matters for common MCP launchers such as ``npx`` and
    ``uvx`` installed through shims.
    """
    if os.name != "nt":
        return command, []
    resolved = shutil.which(command)
    if resolved and resolved.lower().endswith((".cmd", ".bat")):
        return os.environ.get("COMSPEC", "cmd.exe"), ["/c", resolved]
    return resolved or command, []


class StdioTransport:
    def __init__(
        self,
        command: str,
        args: list[str] | None = None,
        *,
        env: dict[str, str] | None = None,
        cwd: str | Path | None = None,
        stderr_limit: int = 200,
        stream_limit: int = 4 * 1024 * 1024,
    ):
        if not command:
            raise ValueError("MCP stdio command 不能为空")
        self.command = command
        self.args = list(args or [])
        self.env = dict(env or {})
        self.cwd = str(cwd) if cwd is not None else None
        self.stderr_limit = stderr_limit
        self.stream_limit = max(64 * 1024, int(stream_limit))
        self.process: asyncio.subprocess.Process | None = None
        self.stderr_lines: deque[str] = deque(maxlen=stderr_limit)
        self._stderr_task: asyncio.Task[None] | None = None
        self._write_lock = asyncio.Lock()

    @property
    def running(self) -> bool:
        return self.process is not None and self.process.returncode is None

    @property
    def pid(self) -> int | None:
        return self.process.pid if self.process is not None else None

    @property
    def stderr_text(self) -> str:
        return "\n".join(self.stderr_lines)

    async def start(self) -> None:
        if self.process is not None:
            if self.running:
                return
            raise StdioProcessError("MCP stdio 进程已退出, 需重新创建 transport")
        executable, prefix = _command_prefix(self.command)
        full_env = dict(os.environ)
        full_env.update(self.env)
        try:
            self.process = await asyncio.create_subprocess_exec(
                executable,
                *prefix,
                *self.args,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=full_env,
                cwd=self.cwd,
                limit=self.stream_limit,
            )
        except (OSError, ValueError) as exc:
            raise StdioProcessError(f"无法启动 MCP stdio 服务 {self.command!r}: {exc}") from exc
        self._stderr_task = asyncio.create_task(
            self._read_stderr(), name=f"mcp-stderr-{self.pid or 'unknown'}"
        )

    async def send_line(self, line: str) -> None:
        process = self.process
        if process is None or process.stdin is None or process.returncode is not None:
            raise StdioProcessError("MCP stdio 进程未运行")
        data = (line.rstrip("\n") + "\n").encode("utf-8")
        async with self._write_lock:
            try:
                process.stdin.write(data)
                await process.stdin.drain()
            except (BrokenPipeError, ConnectionResetError, RuntimeError) as exc:
                raise StdioProcessError(f"MCP stdio 写入失败: {exc}") from exc

    async def readline(self) -> bytes:
        process = self.process
        if process is None or process.stdout is None:
            return b""
        try:
            return await process.stdout.readline()
        except (ConnectionResetError, RuntimeError):
            return b""

    async def _read_stderr(self) -> None:
        process = self.process
        if process is None or process.stderr is None:
            return
        while True:
            try:
                line = await process.stderr.readline()
            except (ConnectionResetError, RuntimeError):
                break
            if not line:
                break
            text = line.decode("utf-8", errors="replace").rstrip("\r\n")
            if text:
                self.stderr_lines.append(text)

    async def wait(self) -> int | None:
        if self.process is None:
            return None
        return await self.process.wait()

    async def terminate(self, grace_sec: float = 3.0) -> int | None:
        process = self.process
        if process is None:
            return None
        if process.returncode is None:
            with contextlib.suppress(ProcessLookupError, OSError):
                process.terminate()
            try:
                await asyncio.wait_for(process.wait(), timeout=grace_sec)
            except TimeoutError:
                with contextlib.suppress(ProcessLookupError, OSError):
                    process.kill()
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(process.wait(), timeout=grace_sec)
        if process.stdin is not None:
            with contextlib.suppress(Exception):
                process.stdin.close()
                await process.stdin.wait_closed()
        if self._stderr_task is not None:
            try:
                await asyncio.wait_for(self._stderr_task, timeout=0.5)
            except TimeoutError:
                pass
        return process.returncode

    def stderr_snapshot(self, limit: int | None = None) -> list[str]:
        if limit is None:
            return list(self.stderr_lines)
        return list(self.stderr_lines)[-limit:]

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        state: Any = "stopped"
        if self.process is not None:
            state = "running" if self.running else f"exited({self.process.returncode})"
        return f"StdioTransport(command={self.command!r}, args={self.args!r}, state={state})"
