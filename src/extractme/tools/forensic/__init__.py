"""ExtractMe forensic tool pack (DESIGN.md §7)."""

from __future__ import annotations

from ..base import ToolRegistry
from . import disk, evidence, intel, memory, pcap, reverse, scanning, windows


def register_forensic_tools(registry: ToolRegistry) -> None:
    """Register every forensic module on the shared registry.

    Tool names intentionally match DESIGN.md §7.1 (for example
    ``evidence.add``, ``disk.partitions``, ``win.evtx``, ``hash.file``).
    """

    evidence.register(registry)
    disk.register(registry)
    memory.register(registry)
    windows.register(registry)
    pcap.register(registry)
    scanning.register(registry)
    reverse.register(registry)
    intel.register(registry)


__all__ = ["register_forensic_tools"]
