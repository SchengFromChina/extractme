"""Tool specification, context, result envelope and execution registry."""

from __future__ import annotations

import asyncio
import hashlib
import time
import traceback
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, TypeVar

from pydantic import BaseModel, ValidationError

from ..case import CasePaths
from ..config.schema import AppConfig
from ..events import EventBus
from ..ids import new_ulid
from ..providers.base import ToolSchema
from ..workspace.errors import WorkspaceError

if False:  # pragma: no cover - typing only
    from ..audit.ledger import AuditLedger
    from ..evidence.service import EvidenceService
    from ..workspace.service import WorkspaceService


class ToolError(RuntimeError):
    def __init__(self, code: str, message: str, **detail: Any):
        super().__init__(message)
        self.code = code
        self.detail = detail


@dataclass(slots=True)
class ToolOutput:
    data: Any = field(default_factory=dict)
    artifacts: list[dict[str, Any]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    truncated: bool = False
    full_output: str | None = None


ConfirmFn = Callable[[str, dict[str, Any]], Awaitable[bool]]


async def _deny(action: str, detail: dict[str, Any]) -> bool:
    return False


@dataclass(slots=True)
class ToolContext:
    paths: CasePaths
    config: AppConfig
    workspace: WorkspaceService
    branch: str = "B0"
    role: str = "worker"
    bus: EventBus | None = None
    ledger: AuditLedger | None = None
    evidence: EvidenceService | None = None
    confirm: ConfirmFn = _deny
    cancel: asyncio.Event = field(default_factory=asyncio.Event)
    extra: dict[str, Any] = field(default_factory=dict)


ParamsT = TypeVar("ParamsT", bound=BaseModel)
Handler = Callable[[Any, ToolContext], Awaitable[ToolOutput | dict[str, Any]]]


@dataclass(slots=True)
class ToolSpec:
    name: str
    description: str
    params: type[BaseModel]
    handler: Handler
    read_only: bool = True
    destructive: bool = False
    pack: str = "core"
    timeout_sec: float = 300.0
    needs_network: bool = False
    requires_confirm: bool = False
    confirm_action: str | None = None

    def schema(self) -> ToolSchema:
        return ToolSchema(
            name=self.name,
            description=self.description,
            parameters=self.params.model_json_schema(),
        )


def _truncate_args(value: Any, limit: int = 2000) -> Any:
    if isinstance(value, str) and len(value) > limit:
        return value[:limit] + f"…<{len(value) - limit} chars>"
    if isinstance(value, dict):
        return {k: _truncate_args(v, limit) for k, v in value.items()}
    if isinstance(value, list):
        return [_truncate_args(v, limit) for v in value[:50]]
    return value


def spill_text(ctx: ToolContext, name: str, text: str, *, threshold: int = 8000) -> tuple[str | None, str]:
    """Persist large output under ``work/.tool-output``; return (rel_path, preview)."""
    if len(text) <= threshold:
        return None, text
    target = ctx.paths.tool_output / f"{new_ulid()}-{name}.txt"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")
    hashlib.sha256(text.encode("utf-8")).hexdigest()
    rel = target.relative_to(ctx.paths.root).as_posix()
    preview = text[:threshold]
    return rel, preview


def jsonable(value: Any) -> Any:
    if isinstance(value, BaseModel):
        return value.model_dump(mode="json")
    if isinstance(value, Path):
        return value.as_posix()
    if isinstance(value, bytes):
        return f"<{len(value)} bytes>"
    if isinstance(value, dict):
        return {str(k): jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [jsonable(v) for v in value]
    return value


class ToolRegistry:
    def __init__(self) -> None:
        self._tools: dict[str, ToolSpec] = {}

    def register(self, spec: ToolSpec) -> None:
        if spec.name in self._tools:
            raise ValueError(f"重复注册工具: {spec.name}")
        self._tools[spec.name] = spec

    def get(self, name: str) -> ToolSpec | None:
        return self._tools.get(name)

    def names(self) -> list[str]:
        return sorted(self._tools)

    def specs(self, names: list[str] | None = None, packs: list[str] | None = None) -> list[ToolSpec]:
        wanted = set(names) if names is not None else None
        allowed = set(packs) if packs is not None else None
        specs = []
        for name in sorted(self._tools):
            if wanted is not None and name not in wanted:
                continue
            spec = self._tools[name]
            if allowed is not None and spec.pack not in allowed:
                continue
            specs.append(spec)
        return specs

    def schemas(self, names: list[str] | None = None, packs: list[str] | None = None) -> list[ToolSchema]:
        return [spec.schema() for spec in self.specs(names, packs)]

    def describe(self) -> list[dict[str, Any]]:
        return [
            {
                "name": spec.name,
                "description": spec.description,
                "read_only": spec.read_only,
                "destructive": spec.destructive,
                "pack": spec.pack,
                "timeout_sec": spec.timeout_sec,
            }
            for spec in self.specs()
        ]

    async def execute(self, name: str, arguments: str | dict[str, Any] | BaseModel, ctx: ToolContext) -> dict[str, Any]:
        started = time.perf_counter()
        spec = self._tools.get(name)
        if spec is None:
            return self._error("TOOL_MISSING", f"未知工具: {name}", started)
        if ctx.cancel.is_set():
            return self._error("CANCELLED", "分支已取消", started)
        try:
            if isinstance(arguments, spec.params):
                params = arguments
            elif isinstance(arguments, BaseModel):
                params = spec.params.model_validate(arguments.model_dump())
            elif isinstance(arguments, str):
                params = spec.params.model_validate_json(arguments or "{}")
            else:
                params = spec.params.model_validate(arguments)
        except ValidationError as exc:
            return self._error(
                "BAD_ARGS",
                "工具参数校验失败",
                started,
                issues=[
                    {"loc": ".".join(str(p) for p in issue["loc"]), "msg": issue["msg"]}
                    for issue in exc.errors()
                ],
            )
        action = spec.confirm_action or name
        if spec.requires_confirm or action in ctx.config.security.require_confirm:
            try:
                approved = await ctx.confirm(action, jsonable(params))
            except Exception:
                approved = False
            if not approved:
                return self._error("PERMISSION", f"操作需要人工确认: {action}", started)
        if spec.needs_network and ctx.config.security.network == "deny":
            return self._error("PERMISSION", "网络已被 security.network=deny 禁用", started)
        actor = {"type": "branch", "id": ctx.branch, "role": ctx.role}
        if ctx.bus is not None:
            ctx.bus.emit(
                "tool.start",
                {"tool": name, "args": _truncate_args(jsonable(params), 500), "branch": ctx.branch},
                actor=actor,
            )
        try:
            result = await asyncio.wait_for(spec.handler(params, ctx), timeout=spec.timeout_sec)
            if isinstance(result, dict):
                result = ToolOutput(data=result)
            envelope = {
                "ok": True,
                "data": jsonable(result.data),
                "artifacts": jsonable(result.artifacts),
                "truncated": result.truncated,
                "full_output": result.full_output,
                "duration_ms": int((time.perf_counter() - started) * 1000),
                "warnings": result.warnings,
            }
        except asyncio.CancelledError:
            envelope = self._error("CANCELLED", "工具调用已取消", started)
        except TimeoutError:
            envelope = self._error("TIMEOUT", f"工具超时（{spec.timeout_sec}s）", started)
        except ToolError as exc:
            envelope = self._error(exc.code, str(exc), started, **exc.detail)
        except WorkspaceError as exc:
            envelope = self._error(exc.code, str(exc), started, **exc.detail)
        except FileNotFoundError as exc:
            envelope = self._error("NOT_FOUND", str(exc), started)
        except PermissionError as exc:
            envelope = self._error("PERMISSION", str(exc), started)
        except Exception as exc:
            tb = traceback.format_exc(limit=5)
            envelope = self._error(
                "EXEC_FAILED",
                f"{type(exc).__name__}: {exc}",
                started,
                traceback=tb[-2000:],
            )
        if ctx.bus is not None:
            ctx.bus.emit(
                "tool.end",
                {
                    "tool": name,
                    "ok": envelope["ok"],
                    "duration_ms": envelope["duration_ms"],
                    "branch": ctx.branch,
                    "error": envelope.get("error", {}).get("code") if not envelope["ok"] else None,
                },
                actor=actor,
                level="info" if envelope["ok"] else "error",
            )
        if ctx.ledger is not None:
            ctx.ledger.append(
                "tool.call",
                name,
                actor=actor,
                after={
                    "ok": envelope["ok"],
                    "duration_ms": envelope["duration_ms"],
                    "artifacts": len(envelope["artifacts"]),
                },
                detail={
                    "args": _truncate_args(jsonable(params), 1000),
                    "error": envelope.get("error", {}).get("code") if not envelope["ok"] else None,
                    "tool": name,
                },
            )
        return envelope

    @staticmethod
    def _error(code: str, message: str, started: float, **detail: Any) -> dict[str, Any]:
        return {
            "ok": False,
            "error": {"code": code, "message": message, **jsonable(detail)},
            "data": {},
            "artifacts": [],
            "truncated": False,
            "full_output": None,
            "duration_ms": int((time.perf_counter() - started) * 1000),
            "warnings": [],
        }
