"""grep / glob over the shared workspace."""

from __future__ import annotations

import fnmatch
import re

from pydantic import BaseModel, Field

from ...workspace.paths import resolve_work
from ..base import ToolContext, ToolError, ToolOutput, ToolRegistry, ToolSpec

IGNORE_DIRS = {".extractme", ".tool-output", ".conflicts", ".pruned", ".git", "__pycache__"}


class GrepParams(BaseModel):
    pattern: str = Field(min_length=1)
    path: str = "."
    glob: str = "*"
    case_sensitive: bool = False
    max_results: int = Field(200, ge=1, le=5000)
    max_file_mb: float = Field(4.0, ge=0.1, le=64.0)


async def grep_tool(params: GrepParams, ctx: ToolContext) -> ToolOutput:
    root, _ = resolve_work(ctx.paths.root, params.path or ".")
    if not root.exists():
        raise ToolError("NOT_FOUND", f"路径不存在: {params.path}")
    try:
        regex = re.compile(params.pattern, 0 if params.case_sensitive else re.IGNORECASE)
    except re.error as exc:
        raise ToolError("BAD_ARGS", f"正则表达式无效: {exc}") from exc
    matches: list[dict[str, object]] = []
    files = [root] if root.is_file() else sorted(root.rglob("*"))
    for file in files:
        if len(matches) >= params.max_results:
            break
        if not file.is_file() or any(part in IGNORE_DIRS for part in file.parts):
            continue
        if not fnmatch.fnmatch(file.name, params.glob):
            continue
        try:
            if file.stat().st_size > params.max_file_mb * 1024 * 1024:
                continue
            raw = file.read_bytes()
        except OSError:
            continue
        if b"\x00" in raw[:4096]:
            continue
        text = raw.decode("utf-8", "replace")
        for lineno, line in enumerate(text.splitlines(), start=1):
            if regex.search(line):
                matches.append(
                    {
                        "path": file.relative_to(ctx.paths.root).as_posix(),
                        "line": lineno,
                        "text": line[:300],
                    }
                )
                if len(matches) >= params.max_results:
                    break
    return ToolOutput(data={"matches": matches, "count": len(matches)}, truncated=len(matches) >= params.max_results)


class GlobParams(BaseModel):
    pattern: str = Field(min_length=1, description="glob，如 **/*.evtx")
    path: str = "."
    include_dirs: bool = False
    max_results: int = Field(500, ge=1, le=5000)


async def glob_tool(params: GlobParams, ctx: ToolContext) -> ToolOutput:
    root, _ = resolve_work(ctx.paths.root, params.path or ".")
    if not root.exists():
        raise ToolError("NOT_FOUND", f"路径不存在: {params.path}")
    results: list[str] = []
    for path in root.glob(params.pattern):
        if not params.include_dirs and not path.is_file():
            continue
        if any(part in IGNORE_DIRS for part in path.parts):
            continue
        results.append(path.relative_to(ctx.paths.root).as_posix())
        if len(results) >= params.max_results:
            break
    results.sort()
    return ToolOutput(data={"paths": results, "count": len(results)}, truncated=len(results) >= params.max_results)


def register(registry: ToolRegistry) -> None:
    registry.register(
        ToolSpec(
            name="grep",
            description="在工作区递归搜索正则，返回 path/line/text。",
            params=GrepParams,
            handler=grep_tool,
            read_only=True,
            pack="core",
        )
    )
    registry.register(
        ToolSpec(
            name="glob",
            description="按 glob 列出工作区文件（如 **/*.evtx）。",
            params=GlobParams,
            handler=glob_tool,
            read_only=True,
            pack="core",
        )
    )
