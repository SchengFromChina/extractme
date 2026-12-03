"""Typed event bus with an in-memory ring buffer and JSONL persistence.

The bus is intentionally synchronous: every publisher (agent loop, scheduler,
tool registry, TUI command) calls :meth:`EventBus.emit` after the state change
has been committed.  Subscribers are notified in-process; the TUI polls
:meth:`EventBus.since` from its refresh timer, which keeps the UI thread
decoupled from worker tasks.
"""

from __future__ import annotations

import json
import threading
from collections import deque
from collections.abc import Callable, Iterable
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from .ids import new_ulid, utcnow_iso


@dataclass(slots=True)
class Event:
    type: str
    payload: dict[str, Any] = field(default_factory=dict)
    actor: dict[str, Any] = field(default_factory=lambda: {"type": "system", "id": "extractme"})
    level: str = "info"
    case: str | None = None
    id: str = field(default_factory=new_ulid)
    ts: str = field(default_factory=utcnow_iso)
    seq: int = 0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Event:
        allowed = {f for f in cls.__dataclass_fields__}
        return cls(**{k: v for k, v in data.items() if k in allowed})


Listener = Callable[[Event], None]


class EventBus:
    def __init__(self, sink: Path | None = None, case: str | None = None, capacity: int = 4000):
        self._ring: deque[Event] = deque(maxlen=capacity)
        self._listeners: list[Listener] = []
        self._lock = threading.RLock()
        self._seq = 0
        self._sink = sink
        self.case = case
        if sink is not None:
            sink.parent.mkdir(parents=True, exist_ok=True)
            self._sink = sink

    # ---------------------------------------------------------------- emit
    def emit(
        self,
        event_type: str,
        payload: dict[str, Any] | None = None,
        *,
        actor: dict[str, Any] | None = None,
        level: str = "info",
        event: Event | None = None,
    ) -> Event:
        with self._lock:
            self._seq += 1
            if event is None:
                event = Event(
                    type=event_type,
                    payload=payload or {},
                    actor=actor or {"type": "system", "id": "extractme"},
                    level=level,
                    case=self.case,
                )
            event.seq = self._seq
            if event.case is None:
                event.case = self.case
            self._ring.append(event)
            listeners = list(self._listeners)
            if self._sink is not None:
                try:
                    with self._sink.open("a", encoding="utf-8", newline="\n") as fh:
                        fh.write(json.dumps(event.to_dict(), ensure_ascii=False, separators=(",", ":")))
                        fh.write("\n")
                except OSError:
                    pass
        for listener in listeners:
            try:
                listener(event)
            except Exception:  # listeners must never break the producer
                continue
        return event

    # ------------------------------------------------------------ subscribe
    def subscribe(self, listener: Listener) -> Callable[[], None]:
        with self._lock:
            self._listeners.append(listener)

        def _unsubscribe() -> None:
            with self._lock:
                if listener in self._listeners:
                    self._listeners.remove(listener)

        return _unsubscribe

    # --------------------------------------------------------------- query
    def recent(self, n: int = 50, types: Iterable[str] | None = None) -> list[Event]:
        with self._lock:
            events = list(self._ring)
        if types is None:
            return events[-n:]
        prefix = tuple(types)
        return [e for e in events if e.type.startswith(prefix)][-n:]

    def since(self, seq: int, limit: int = 500) -> list[Event]:
        with self._lock:
            return [e for e in self._ring if e.seq > seq][:limit]

    @property
    def seq(self) -> int:
        with self._lock:
            return self._seq

    def __len__(self) -> int:
        return len(self._ring)
