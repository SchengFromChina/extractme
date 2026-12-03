"""Tool ACL for MCP servers and proxies.

Patterns are matched with :func:`fnmatch.fnmatchcase`; a trailing ``.*`` is
therefore a prefix wildcard (``forensic.*`` matches ``forensic.disk`` but not
``forensic``).  Plain strings match exactly.

Special tokens
--------------
``read`` / ``readonly`` / ``ro``
    Grant every tool whose ``read_only`` hint is true.
``write`` / ``all`` / ``*``
    Grant every tool, including write tools.
``!pattern``
    Explicit deny; evaluated before grants and wins over any positive match.

Anything not granted is denied by default (``default_allow=False``).
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from fnmatch import fnmatchcase
from typing import Any

READ_TOKENS = frozenset({"read", "readonly", "read-only", "ro"})
WRITE_TOKENS = frozenset({"write", "all", "write-all", "*"})


@dataclass(slots=True)
class ToolAcl:
    patterns: list[str] = field(default_factory=list)
    default_allow: bool = False

    def __init__(self, patterns: Iterable[str] | None = None, *, default_allow: bool = False):
        cleaned: list[str] = []
        for raw in patterns or ():
            value = str(raw).strip()
            if value:
                cleaned.append(value)
        self.patterns = cleaned
        self.default_allow = default_allow

    def _name_patterns(self) -> list[str]:
        return [p for p in self.patterns if not p.startswith("!")]

    def deny_patterns(self) -> list[str]:
        return [p[1:] for p in self.patterns if p.startswith("!") and len(p) > 1]

    @property
    def grants_read(self) -> bool:
        if self.default_allow:
            return True
        return any(p in READ_TOKENS or p in WRITE_TOKENS or _has_glob(p) for p in self.patterns)

    @property
    def grants_write(self) -> bool:
        if self.default_allow:
            return True
        return any(p in WRITE_TOKENS for p in self.patterns)

    def allows(self, tool_name: str, *, read_only: bool = False) -> bool:
        name = tool_name.strip()
        if not name:
            return False
        for pattern in self.deny_patterns():
            if _matches(pattern, name, read_only=read_only):
                return False
        if self.default_allow:
            return True
        return any(
            _matches(pattern, name, read_only=read_only) for pattern in self._name_patterns()
        )

    def filter_specs(self, specs: Iterable[Any]) -> list[Any]:
        """Filter ToolSpec-like objects by ``name`` and ``read_only``."""
        return [spec for spec in specs if self.allows(spec.name, read_only=bool(spec.read_only))]

    def filter_tools(
        self,
        tools: Iterable[dict[str, Any]],
        *,
        name_getter: Callable[[dict[str, Any]], str] = lambda tool: str(tool.get("name", "")),
        read_only_getter: Callable[[dict[str, Any]], bool] = lambda tool: bool(
            tool.get("annotations", {}).get("readOnlyHint", False)
        ),
    ) -> list[dict[str, Any]]:
        return [
            tool
            for tool in tools
            if self.allows(name_getter(tool), read_only=read_only_getter(tool))
        ]

    def describe(self) -> dict[str, Any]:
        return {
            "patterns": list(self.patterns),
            "default_allow": self.default_allow,
            "grants_read": self.grants_read,
            "grants_write": self.grants_write,
        }


def _has_glob(pattern: str) -> bool:
    return any(ch in pattern for ch in "*?[")


def _matches(pattern: str, name: str, *, read_only: bool) -> bool:
    if pattern in READ_TOKENS:
        return read_only
    if pattern in WRITE_TOKENS:
        return True
    return fnmatchcase(name, pattern)
