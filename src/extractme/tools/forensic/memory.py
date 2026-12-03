"""Volatility 3 memory tools (DESIGN.md §7.1)."""

from __future__ import annotations

import json
import re
import shutil
from pathlib import Path
from typing import Any

from pydantic import Field

from ...ids import new_ulid
from ..base import ToolContext, ToolError, ToolOutput, ToolRegistry, ToolSpec
from .common import (
    RefParams,
    configured_tool,
    module_available,
    pick_ref,
    python_executable,
    resolve_input,
    run_command,
    text_output,
)

PLUGIN_RE = re.compile(r"^[A-Za-z0-9_.]+$")


class MemRunParams(RefParams):
    plugin: str = Field(description="Volatility3 插件名，如 windows.pslist.PsList 或 pslist")
    args: list[str] = Field(default_factory=list, description="传给插件的额外参数")
    max_rows: int = Field(5000, ge=1, le=200000, description="最多返回结果行数")
    timeout_sec: int = Field(600, ge=1, le=3600)


class MemSymbolsParams(RefParams):
    os: str = Field("", description="目标系统提示：windows/linux/mac")
    timeout_sec: int = Field(300, ge=1, le=1800)


def _volatility_command(ctx: ToolContext) -> list[str]:
    configured = configured_tool(ctx, "volatility_path")
    if configured is not None:
        if configured.suffix.lower() == ".py":
            return [python_executable(), str(configured)]
        if configured.is_dir():
            for name in ("vol.py", "vol.exe", "vol", "volatility3.exe"):
                candidate = configured / name
                if candidate.is_file():
                    return [python_executable(), str(candidate)] if candidate.suffix == ".py" else [str(candidate)]
        return [str(configured)]
    raw = str(getattr(ctx.config.forensics, "volatility_path", "") or "").strip()
    if raw:
        candidate = Path(raw).expanduser()
        if candidate.is_dir():
            for name in ("vol.py", "vol.exe", "vol", "volatility3.exe"):
                found = candidate / name
                if found.is_file():
                    return [python_executable(), str(found)] if found.suffix == ".py" else [str(found)]
    for alias in ("vol", "vol.py", "volatility3", "volatility"):
        resolved = shutil.which(alias)
        if resolved:
            executable = Path(resolved)
            return (
                [python_executable(), str(executable)]
                if executable.suffix.lower() == ".py"
                else [str(executable)]
            )
    if module_available("volatility3"):
        return [python_executable(), "-m", "volatility3"]
    raise ToolError(
        "TOOL_MISSING",
        "安装建议：pip install volatility3，或在 config.forensics.volatility_path 指向 vol.py",
        dependency="volatility3",
    )


def _parse_json(text: str) -> Any | None:
    stripped = text.strip()
    if not stripped:
        return None
    try:
        return json.loads(stripped)
    except json.JSONDecodeError:
        pass
    for opener, closer in (("[", "]"), ("{", "}")):
        start = stripped.find(opener)
        end = stripped.rfind(closer)
        if start != -1 and end > start:
            try:
                return json.loads(stripped[start : end + 1])
            except json.JSONDecodeError:
                continue
    rows: list[Any] = []
    for line in stripped.splitlines():
        line = line.strip()
        if not line or line[0] not in "[{":
            continue
        try:
            rows.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return rows or None


def _normalise_rows(payload: Any) -> list[Any]:
    if payload is None:
        return []
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict):
        for key in ("rows", "data", "results", "result"):
            value = payload.get(key)
            if isinstance(value, list):
                return value
        return [payload]
    return [payload]


async def _run_volatility(
    ctx: ToolContext,
    path: Path,
    plugin: str,
    plugin_args: list[str],
    *,
    timeout_sec: int,
) -> tuple[list[Any], dict[str, Any]]:
    command = _volatility_command(ctx)
    outdir = ctx.workspace.tmpdir(ctx.branch) / f"vol-{plugin.replace('.', '_')}-{new_ulid()}"
    outdir.mkdir(parents=True, exist_ok=True)
    argv = [*command, "-r", "json", "-o", str(outdir), plugin, *plugin_args]
    result = await run_command(ctx, argv, timeout_sec=timeout_sec)
    if result.timed_out:
        raise ToolError("TIMEOUT", f"Volatility 插件 {plugin} 超时（{timeout_sec}s）")
    payload = _parse_json(result.stdout)
    rows = _normalise_rows(payload)
    if not rows and outdir.exists():
        for generated in sorted(outdir.glob("*.json")):
            try:
                rows.extend(_normalise_rows(json.loads(generated.read_text(encoding="utf-8", errors="replace"))))
            except (OSError, json.JSONDecodeError):
                continue
    if result.exit_code != 0 and not rows:
        raise ToolError(
            "EXEC_FAILED",
            f"Volatility 插件 {plugin} 失败（exit={result.exit_code}）: {result.stderr.strip()[:1000]}",
            exit_code=result.exit_code,
        )
    meta = {
        "plugin": plugin,
        "argv": result.argv,
        "exit_code": result.exit_code,
        "stdout": result.stdout,
        "stderr": result.stderr,
    }
    return rows, meta


async def mem_run(params: MemRunParams, ctx: ToolContext) -> ToolOutput:
    if not params.plugin or not PLUGIN_RE.fullmatch(params.plugin):
        raise ToolError("BAD_ARGS", "插件名只允许字母、数字、下划线与点")
    for arg in params.args:
        if "\x00" in arg:
            raise ToolError("BAD_ARGS", "插件参数包含 NUL 字符")
    _volatility_command(ctx)
    path, key = resolve_input(ctx, pick_ref(params.evidence_id, params.id, params.path))
    rows, meta = await _run_volatility(
        ctx, path, params.plugin, list(params.args), timeout_sec=params.timeout_sec
    )
    truncated = len(rows) > params.max_rows
    shown = rows[: params.max_rows]
    fields: list[str] = []
    for row in shown:
        if isinstance(row, dict):
            for field in row:
                if field not in fields:
                    fields.append(field)
    full_path, preview, spilled = text_output(
        ctx, "volatility", json.dumps(rows, ensure_ascii=False, default=str), threshold=20000
    )
    return ToolOutput(
        data={
            "image": key,
            "plugin": params.plugin,
            "rows": shown,
            "count": len(shown),
            "total": len(rows),
            "fields": fields,
            "exit_code": meta["exit_code"],
            "stdout": preview if not shown else "",
        },
        truncated=truncated or spilled,
        full_output=full_path,
        warnings=([f"结果超过 max_rows={params.max_rows}"] if truncated else [])
        + ([f"Volatility 警告: {meta['stderr'].strip()[:300]}"] if meta["stderr"].strip() else []),
    )


async def mem_symbols(params: MemSymbolsParams, ctx: ToolContext) -> ToolOutput:
    _volatility_command(ctx)
    path, key = resolve_input(ctx, pick_ref(params.evidence_id, params.id, params.path))
    target_os = (params.os or "").lower().strip()
    suggestions = {
        "windows": "windows.info.Info（先确认内核版本），再运行 windows.pslist.PsList",
        "linux": "banners.Banners，然后 linux.pslist.PsTree",
        "mac": "banners.Banners，然后 mac.pslist.PsList",
    }.get(target_os, "先运行 banners.Banners 确认操作系统，再选择对应 OS 插件")
    rows, meta = await _run_volatility(ctx, path, "banners.Banners", [], timeout_sec=params.timeout_sec)
    full_path, preview, spilled = text_output(
        ctx, "volatility-symbols", json.dumps(rows, ensure_ascii=False, default=str), threshold=12000
    )
    warnings = []
    if meta["exit_code"] != 0:
        warnings.append(f"banners 退出码 {meta['exit_code']}；可直接尝试符号表插件")
    if meta["stderr"].strip():
        warnings.append(f"Volatility 警告: {meta['stderr'].strip()[:300]}")
    return ToolOutput(
        data={
            "image": key,
            "plugin": "banners.Banners",
            "rows": rows[:200],
            "suggestions": suggestions,
            "stdout": preview if not rows else "",
        },
        truncated=spilled,
        full_output=full_path,
        warnings=warnings,
    )


def register(registry: ToolRegistry) -> None:
    registry.register(
        ToolSpec(
            name="mem.run",
            description="调用 Volatility3 插件分析内存镜像，JSON 输出并限制返回行数。",
            params=MemRunParams,
            handler=mem_run,
            read_only=True,
            pack="forensic",
            timeout_sec=1800,
        )
    )
    registry.register(
        ToolSpec(
            name="mem.symbols",
            description="运行 Volatility3 banners 获取内存镜像操作系统信息并给出符号/插件建议。",
            params=MemSymbolsParams,
            handler=mem_symbols,
            read_only=True,
            pack="forensic",
            timeout_sec=900,
        )
    )
