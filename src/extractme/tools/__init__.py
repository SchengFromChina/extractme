"""Tool pack registry."""

from __future__ import annotations

from .base import ToolContext, ToolError, ToolOutput, ToolRegistry, ToolSpec
from .core import register_core_tools


def build_registry(*, include_forensic: bool = True) -> ToolRegistry:
    registry = ToolRegistry()
    register_core_tools(registry)
    if include_forensic:
        try:
            from .forensic import register_forensic_tools

            register_forensic_tools(registry)
        except ImportError:
            pass
    return registry


__all__ = [
    "ToolContext",
    "ToolError",
    "ToolOutput",
    "ToolRegistry",
    "ToolSpec",
    "build_registry",
    "register_core_tools",
]
