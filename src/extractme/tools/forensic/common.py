"""Shared helpers for the forensic tool pack.

All forensic tools resolve evidence references through :func:`resolve_input`,
write products through :func:`write_export` (never directly into ``work/``)
and invoke optional binaries through :func:`run_command`.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import shutil
import subprocess
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime
from enum import Enum
from importlib.util import find_spec
from pathlib import Path, PurePosixPath
from typing import Any

from pydantic import BaseModel

from ...ids import new_ulid
from ...workspace.errors import StaleWrite
from ..base import ToolContext, ToolError, spill_text


class RefParams(BaseModel):
    """Common evidence selector.

    ``evidence_id`` is the registered identifier (``E001``); ``id`` is kept as
    a DESIGN-compatible alias; ``path`` accepts ``evidence/xxx``, ``work/xxx``
    or a workspace-relative path.  Exactly one should be supplied.
    """

    evidence_id: str = ""
    id: str = ""
    path: str = ""


def pick_ref(*refs: str | None) -> str:
    for ref in refs:
        if ref and str(ref).strip():
            return str(ref).strip()
    raise ToolError("BAD_ARGS", "必须提供 evidence_id、id 或 path 之一")


def _inside(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
    except ValueError:
        return False
    return True


def _record_path(ctx: ToolContext, ref: str) -> tuple[Path, str] | None:
    if ctx.evidence is None:
        return None
    try:
        record = ctx.evidence.get(ref)
    except KeyError:
        return None
    raw = record.access_path or record.path
    candidate = Path(raw)
    if candidate.is_absolute():
        # External evidence is registered explicitly (never copied) and is
        # still opened read-only.  The registry record is the authorization.
        # Keep the registered access path (an ASCII junction on Windows)
        # unresolved so libewf never receives the original non-ASCII path.
        return candidate, record.path
    path = (ctx.paths.root / raw).resolve(strict=False)
    evidence_root = ctx.paths.evidence.resolve(strict=False)
    if not _inside(path, evidence_root):
        raise ToolError("PERMISSION", f"证据记录路径越界: {record.path}")
    return path, record.path


def resolve_input(ctx: ToolContext, ref: str) -> tuple[Path, str]:
    """Resolve an evidence/workspace reference to ``(absolute_path, key)``.

    Lookup order: registered evidence id -> ``evidence/`` path -> ``work/``
    path.  The resolved path must stay inside the case's evidence or work
    directories; evidence is never written by this helper.
    """

    raw = str(ref or "").strip().strip('"')
    if not raw:
        raise ToolError("BAD_ARGS", "输入引用为空")
    resolved_record = _record_path(ctx, raw)
    if resolved_record is not None:
        path, key = resolved_record
        if not path.is_file():
            raise ToolError("NOT_FOUND", f"证据文件不存在: {key}")
        return path, key

    normalized = raw.replace("\\", "/")
    while normalized.startswith("./"):
        normalized = normalized[2:]
    if normalized.startswith("evidence/"):
        rest = normalized[len("evidence/") :]
        candidate = (ctx.paths.evidence / rest).resolve(strict=False)
        evidence_root = ctx.paths.evidence.resolve(strict=False)
        if not _inside(candidate, evidence_root):
            raise ToolError("PERMISSION", f"路径逃逸出证据目录: {ref}")
        if candidate.is_file():
            return candidate, candidate.relative_to(ctx.paths.root.resolve()).as_posix()
        raise ToolError("NOT_FOUND", f"证据文件不存在: {normalized}")

    # Absolute paths are accepted only when already inside the case jail.
    absolute = Path(raw).expanduser()
    if absolute.is_absolute():
        candidate = absolute.resolve(strict=False)
        root = ctx.paths.root.resolve(strict=False)
        if not _inside(candidate, root):
            raise ToolError("PERMISSION", f"路径不在案件目录内: {ref}")
        allowed = _inside(candidate, ctx.paths.work.resolve(strict=False)) or _inside(
            candidate, ctx.paths.evidence.resolve(strict=False)
        )
        if not allowed:
            raise ToolError("PERMISSION", f"仅允许读取 evidence/ 或 work/ 下的文件: {ref}")
        if not candidate.is_file():
            raise ToolError("NOT_FOUND", f"文件不存在: {ref}")
        return candidate, candidate.relative_to(root).as_posix()

    work_rel = normalized if normalized == "work" or normalized.startswith("work/") else f"work/{normalized}"
    candidate = (ctx.paths.root / work_rel).resolve(strict=False)
    work_root = ctx.paths.work.resolve(strict=False)
    if not _inside(candidate, work_root):
        raise ToolError("PERMISSION", f"路径逃逸出工作区: {ref}")
    if candidate.is_file():
        return candidate, candidate.relative_to(ctx.paths.root.resolve()).as_posix()

    raise ToolError("NOT_FOUND", f"输入不存在（已尝试 evidence/ 与 work/）: {ref}")


def resolve_work_path(ctx: ToolContext, ref: str, *, must_exist: bool = False) -> Path:
    """Resolve a non-evidence path under ``work/`` (used for rule folders)."""

    raw = str(ref or "").strip().strip('"')
    if not raw:
        raise ToolError("BAD_ARGS", "路径为空")
    path = Path(raw).expanduser()
    if path.is_absolute():
        target = path.resolve(strict=False)
        work_root = ctx.paths.work.resolve(strict=False)
        if not _inside(target, work_root):
            raise ToolError("PERMISSION", f"仅允许 work/ 下的路径: {ref}")
    else:
        normalized = raw.replace("\\", "/")
        if normalized.startswith("work/"):
            target = (ctx.paths.root / normalized).resolve(strict=False)
        else:
            target = (ctx.paths.work / normalized).resolve(strict=False)
        if not _inside(target, ctx.paths.work.resolve(strict=False)):
            raise ToolError("PERMISSION", f"路径逃逸出工作区: {ref}")
    if must_exist and not target.exists():
        raise ToolError("NOT_FOUND", f"路径不存在: {ref}")
    return target


def _safe_relpath(value: str) -> str:
    raw = str(value or "").replace("\\", "/").strip().lstrip("/")
    parts: list[str] = []
    for part in raw.split("/"):
        if part in ("", "."):
            continue
        if part == ".." or "\x00" in part:
            raise ToolError("BAD_ARGS", f"非法产物路径: {value}")
        cleaned = "".join("_" if (ord(char) < 32 or char in '<>:"|?*') else char for char in part)
        cleaned = cleaned.rstrip(" .")
        if not cleaned:
            continue
        parts.append(cleaned)
    if not parts:
        raise ToolError("BAD_ARGS", "产物路径为空")
    return "/".join(parts)


def _unique_export_rel(ctx: ToolContext, rel: str) -> str:
    target = ctx.paths.work / rel
    if not target.exists():
        return rel
    pure = PurePosixPath(rel)
    stem = pure.stem[:80]
    parent = str(pure.parent)
    suffix = pure.suffix
    candidate = f"{parent}/{stem}-{new_ulid()}{suffix}" if parent not in ("", ".") else f"{stem}-{new_ulid()}{suffix}"
    return candidate


def write_export(
    ctx: ToolContext,
    name: str,
    data: bytes,
    *,
    intent: str,
    subdir: str = "",
) -> dict[str, Any]:
    """Write a derived product under ``exports/<branch>/`` and return metadata."""

    safe_name = _safe_relpath(name)
    safe_subdir = _safe_relpath(subdir) if subdir else ""
    rel = f"exports/{ctx.branch}/{safe_subdir}/{safe_name}" if safe_subdir else f"exports/{ctx.branch}/{safe_name}"
    rel = _unique_export_rel(ctx, rel)
    try:
        result = ctx.workspace.write_bytes(ctx.branch, rel, data, intent=intent)
    except StaleWrite:
        row = ctx.workspace.registry.file_row(f"work/{rel}")
        if row is None:
            raise
        result = ctx.workspace.write_bytes(
            ctx.branch,
            rel,
            data,
            base_version=int(row["version"]),
            intent=intent,
        )
    return {
        "path": result.path,
        "sha256": result.sha256,
        "size": len(data),
    }


def write_text_export(
    ctx: ToolContext,
    name: str,
    text: str,
    *,
    intent: str,
    subdir: str = "",
) -> dict[str, Any]:
    return write_export(ctx, name, text.encode("utf-8"), intent=intent, subdir=subdir)


def json_bytes(value: Any, *, indent: int = 2) -> bytes:
    return json.dumps(jsonable(value), ensure_ascii=False, indent=indent, default=str).encode("utf-8")


def jsonable(value: Any) -> Any:
    """Convert forensic objects (bytes, datetimes, enums, models) to JSON data."""

    if isinstance(value, BaseModel):
        return value.model_dump(mode="json")
    if isinstance(value, Path):
        return value.as_posix()
    if isinstance(value, bytes):
        return value.hex()
    if isinstance(value, bytearray):
        return bytes(value).hex()
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, dict):
        return {str(k): jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [jsonable(v) for v in value]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


def text_output(
    ctx: ToolContext,
    name: str,
    text: str,
    *,
    threshold: int = 12000,
) -> tuple[str | None, str, bool]:
    """Return ``(full_output_path, preview, truncated)`` using core spill_text."""

    full_path, preview = spill_text(ctx, name, text, threshold=threshold)
    return full_path, preview, full_path is not None


def hashlib_file(path: Path, algorithms: Sequence[str]) -> dict[str, str]:
    hashers = {name: hashlib.new(name) for name in algorithms}
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            for hasher in hashers.values():
                hasher.update(chunk)
    return {name: hasher.hexdigest() for name, hasher in hashers.items()}


@dataclass(slots=True)
class CommandResult:
    argv: list[str]
    exit_code: int
    stdout: str
    stderr: str
    timed_out: bool = False

    def combined(self, limit: int = 20000) -> str:
        text = self.stdout
        if self.stderr:
            text += ("\n" if text else "") + "[stderr]\n" + self.stderr
        return text[:limit]


async def _kill_tree(pid: int) -> None:
    if not pid:
        return
    if sys.platform == "win32":
        proc = await asyncio.create_subprocess_exec(
            "taskkill",
            "/T",
            "/F",
            "/PID",
            str(pid),
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        await proc.wait()
    else:
        try:
            os.killpg(os.getpgid(pid), 9)
        except (ProcessLookupError, PermissionError, OSError):
            pass


async def run_command(
    ctx: ToolContext,
    argv: list[str],
    *,
    timeout_sec: float = 120.0,
    cwd: Path | None = None,
    env_extra: dict[str, str] | None = None,
) -> CommandResult:
    """Run an external binary with process registration and tree-kill on timeout."""

    if not argv:
        raise ToolError("BAD_ARGS", "命令为空")
    env = os.environ.copy()
    env.update({"PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1"})
    if env_extra:
        env.update({str(k): str(v) for k, v in env_extra.items()})
    kwargs: dict[str, Any] = {}
    if sys.platform == "win32":
        kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        kwargs["start_new_session"] = True
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv,
            cwd=str(cwd) if cwd is not None else None,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
            **kwargs,
        )
    except FileNotFoundError as exc:
        raise ToolError("TOOL_MISSING", f"外部程序不存在: {argv[0]}", argv=argv) from exc
    except OSError as exc:
        raise ToolError("EXEC_FAILED", f"无法启动外部程序: {exc}", argv=argv) from exc
    ctx.workspace.register_proc(ctx.branch, proc.pid or 0, " ".join(argv))
    timed_out = False
    try:
        try:
            stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=timeout_sec)
        except TimeoutError:
            timed_out = True
            await _kill_tree(proc.pid)
            try:
                stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=5)
            except TimeoutError:
                stdout_b, stderr_b = b"", b""
    except asyncio.CancelledError:
        await _kill_tree(proc.pid)
        raise
    finally:
        if proc.pid:
            ctx.workspace.unregister_proc(proc.pid)
    return CommandResult(
        argv=argv,
        exit_code=int(proc.returncode if proc.returncode is not None else -1),
        stdout=stdout_b.decode("utf-8", "replace"),
        stderr=stderr_b.decode("utf-8", "replace"),
        timed_out=timed_out,
    )


def _config_value(ctx: ToolContext, key: str) -> str:
    value = getattr(ctx.config.forensics, key, "")
    if not value:
        extra = getattr(ctx.config.forensics, "model_extra", None) or {}
        value = extra.get(key, "")
    return str(value or "").strip()


def configured_tool(ctx: ToolContext, key: str) -> Path | None:
    value = _config_value(ctx, key)
    if not value:
        return None
    raw = Path(value).expanduser()
    if raw.is_file():
        return raw
    return None


def find_tool(ctx: ToolContext, key: str, *aliases: str) -> Path | None:
    """Resolve ``config.forensics.<key>`` first, then ``shutil.which`` aliases."""

    configured = configured_tool(ctx, key)
    if configured is not None:
        return configured
    for alias in aliases:
        found = shutil.which(alias)
        if found:
            return Path(found)
    return None


def require_tool(ctx: ToolContext, key: str, aliases: tuple[str, ...], hint: str) -> Path:
    found = find_tool(ctx, key, *aliases)
    if found is not None:
        return found
    raise ToolError("TOOL_MISSING", f"未找到外部工具。安装建议：{hint}", config_key=key)


def sibling_tool(primary: Path, name: str) -> Path | None:
    for suffix in ("", ".exe"):
        candidate = primary.with_name(name + suffix)
        if candidate.is_file():
            return candidate
    found = shutil.which(name)
    return Path(found) if found else None


def module_available(name: str) -> bool:
    try:
        return find_spec(name) is not None
    except (ImportError, ModuleNotFoundError, ValueError):
        return False


def python_executable() -> str:
    return sys.executable or "python"


__all__ = [
    "CommandResult",
    "RefParams",
    "configured_tool",
    "find_tool",
    "hashlib_file",
    "json_bytes",
    "jsonable",
    "module_available",
    "pick_ref",
    "python_executable",
    "require_tool",
    "resolve_input",
    "resolve_work_path",
    "run_command",
    "sibling_tool",
    "text_output",
    "write_export",
    "write_text_export",
]
