from ..base import ToolContext, ToolError, ToolOutput, ToolRegistry, ToolSpec, spill_text
from . import files, search, shell, web, workspace


def register_core_tools(registry: ToolRegistry) -> None:
    files.register(registry)
    search.register(registry)
    shell.register(registry)
    web.register(registry)
    workspace.register(registry)


__all__ = [
    "ToolContext",
    "ToolError",
    "ToolOutput",
    "ToolRegistry",
    "ToolSpec",
    "register_core_tools",
    "spill_text",
]
