"""Shell execution with process registration, cancellation and external-write
reconciliation (DESIGN.md §4.5, §6.5)."""

from __future__ import annotations

import asyncio
import os
import re
import signal
import subprocess
import sys
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from ..base import ToolContext, ToolError, ToolOutput, ToolRegistry, ToolSpec, spill_text

DEFAULT_TIMEOUT = 300
STRICT_ALLOW = {
    "python", "python3", "py", "uv", "git", "dir", "type", "find", "findstr", "grep", "rg",
    "cat", "head", "tail", "wc", "sort", "uniq", "sha256sum", "certutil", "7z", "strings",
    "vol", "vol.py", "volatility3", "tshark", "capinfos", "yara", "fls", "icat", "mmls",
    "fsstat", "qemu-img", "java", "rizin", "rabin2", "ghidraRun", "analyzeHeadless",
}
BLOCKED_PATTERNS = [
    re.compile(r"\b(diskpart|format\s+[a-z]:|shutdown|bcdedit|reg\s+delete|net\s+user\s+.*\s+/add)\b", re.I),
]
EVIDENCE_WRITE_HINTS = re.compile(
    r"(?:>>?|set-content|out-file|add-content|remove-item|del\s+|erase\s+|rm\s+|rmdir\s+|move\s+)[^\n]*\bevidence\b",
    re.I,
)


class BashParams(BaseModel):
    command: str = Field(min_length=1)
    timeout_sec: int = Field(DEFAULT_TIMEOUT, ge=1, le=3600)
    cwd: str = Field("", description="工作区内的目录；默认 work/")
    env: dict[str, str] = Field(default_factory=dict)


def _check_command(command: str, ctx: ToolContext) -> None:
    for pattern in BLOCKED_PATTERNS:
        if pattern.search(command):
            raise ToolError("PERMISSION", "命令包含被禁止的破坏性操作")
    if ctx.config.security.evidence_readonly:
        evidence_abs = str(ctx.paths.evidence).replace("\\", "/").lower()
        lowered = command.replace("\\", "/").lower()
        if EVIDENCE_WRITE_HINTS.search(command) or (
            evidence_abs in lowered and EVIDENCE_WRITE_HINTS.search(lowered.replace(evidence_abs, "evidence"))
        ):
            raise ToolError("PERMISSION", "证据目录只读：命令疑似写入 evidence/")
    if ctx.config.security.bash_mode == "strict":
        first = command.strip().split()[0].lower()
        first = Path(first).name
        if first not in STRICT_ALLOW and not first.startswith("python"):
            raise ToolError("PERMISSION", f"strict 模式不允许命令: {first}")


async def _kill_tree(pid: int) -> None:
    if sys.platform == "win32":
        proc = await asyncio.create_subprocess_exec(
            "taskkill", "/T", "/F", "/PID", str(pid),
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        await proc.wait()
    else:
        try:
            os.killpg(os.getpgid(pid), signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass


async def bash_tool(params: BashParams, ctx: ToolContext) -> ToolOutput:
    _check_command(params.command, ctx)
    cwd = ctx.workspace.resolve(params.cwd or ".")[0]
    if not cwd.is_dir():
        raise ToolError("BAD_ARGS", f"cwd 不是目录: {params.cwd}")
    tmp = ctx.workspace.tmpdir(ctx.branch)
    port = ctx.workspace.allocate_port(ctx.branch)
    env = os.environ.copy()
    env.update(
        {
            "EXTRACTME_BRANCH": ctx.branch,
            "EXTRACTME_CASE": ctx.paths.root.name,
            "EXTRACTME_EVIDENCE_READONLY": "1",
            "TMPDIR": str(tmp),
            "TEMP": str(tmp),
            "TMP": str(tmp),
            "PORT": str(port),
            "PYTHONIOENCODING": "utf-8",
            "PYTHONUTF8": "1",
        }
    )
    env.update({str(k): str(v) for k, v in params.env.items()})
    before = ctx.workspace.snapshot()
    kwargs: dict[str, Any] = {}
    if sys.platform == "win32":
        kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        kwargs["start_new_session"] = True
    proc = await asyncio.create_subprocess_shell(
        params.command,
        cwd=str(cwd),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=env,
        **kwargs,
    )
    ctx.workspace.register_proc(ctx.branch, proc.pid or 0, params.command)
    timed_out = False
    try:
        try:
            stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=params.timeout_sec)
        except TimeoutError:
            timed_out = True
            await _kill_tree(proc.pid)
            try:
                stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=5)
            except TimeoutError:
                stdout_b, stderr_b = b"", b""
    finally:
        if proc.pid:
            ctx.workspace.unregister_proc(proc.pid)
    stdout = stdout_b.decode("utf-8", "replace")
    stderr = stderr_b.decode("utf-8", "replace")
    combined = stdout
    if stderr:
        combined += ("\n" if combined else "") + "[stderr]\n" + stderr
    full_path, preview = spill_text(ctx, "bash", combined, threshold=16000)
    external = ctx.workspace.reconcile_external(ctx.branch, before)
    warnings = [f"外部写入: {item['path']} v{item['version']}" for item in external]
    if timed_out:
        warnings.append(f"命令超时（{params.timeout_sec}s），已终止进程树")
    exit_code = proc.returncode if proc.returncode is not None else -1
    if exit_code not in (0, None) and not timed_out:
        warnings.append(f"命令退出码 {exit_code}")
    data = {
        "command": params.command,
        "cwd": cwd.relative_to(ctx.paths.root).as_posix(),
        "exit_code": exit_code,
        "stdout": preview,
        "stderr": "",
        "timed_out": timed_out,
        "external_changes": external,
    }
    return ToolOutput(data=data, warnings=warnings, truncated=full_path is not None, full_output=full_path)


def register(registry: ToolRegistry) -> None:
    registry.register(
        ToolSpec(
            name="bash",
            description=(
                "在工作区执行 shell 命令。默认 cwd=work/，注入 EXTRACTME_BRANCH/CASE/TMPDIR/PORT。"
                "运行后自动归因外部写入。"
            ),
            params=BashParams,
            handler=bash_tool,
            read_only=False,
            destructive=True,
            pack="core",
            timeout_sec=3600,
        )
    )
