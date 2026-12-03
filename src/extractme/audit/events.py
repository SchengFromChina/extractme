"""Event replay helpers (DESIGN.md §5.11, §11)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from ..events import Event


def read_events(path: Path) -> list[Event]:
    events: list[Event] = []
    if not path.exists():
        return events
    with path.open("r", encoding="utf-8", errors="replace") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                events.append(Event.from_dict(json.loads(line)))
            except (json.JSONDecodeError, TypeError):
                continue
    return events


def replay_summary(path: Path) -> dict[str, Any]:
    events = read_events(path)
    by_type: dict[str, int] = {}
    for event in events:
        by_type[event.type] = by_type.get(event.type, 0) + 1
    return {
        "count": len(events),
        "first": events[0].ts if events else None,
        "last": events[-1].ts if events else None,
        "types": dict(sorted(by_type.items())),
    }


def filter_events(events: list[Event], *, types: list[str] | None = None, level: str | None = None) -> list[Event]:
    out = events
    if types:
        prefixes = tuple(types)
        out = [e for e in out if e.type.startswith(prefixes)]
    if level:
        out = [e for e in out if e.level == level]
    return out
