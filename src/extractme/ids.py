"""Monotonic-ish, sortable identifiers used across ExtractMe.

Node/evidence/checkpoint identifiers follow DESIGN.md §10.  Events use ULIDs
(time prefix + randomness, Crockford base32) so they sort lexicographically by
creation time across processes.
"""

from __future__ import annotations

import re
import secrets
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime

_CROCKFORD = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
_ulid_lock = threading.Lock()
_last_ms = -1
_last_rand = 0


def new_ulid() -> str:
    """Return a 26-character ULID (48-bit ms timestamp + 80-bit randomness)."""
    global _last_ms, _last_rand
    with _ulid_lock:
        now_ms = int(time.time() * 1000)
        if now_ms <= _last_ms:
            now_ms = _last_ms
            rand = _last_rand + 1
        else:
            _last_ms = now_ms
            rand = secrets.randbits(80)
        _last_rand = rand & ((1 << 80) - 1)
        value = ((now_ms & ((1 << 48) - 1)) << 80) | _last_rand
    chars = ["0"] * 26
    for i in range(25, -1, -1):
        chars[i] = _CROCKFORD[value & 31]
        value >>= 5
    return "".join(chars)


def utcnow() -> datetime:
    return datetime.now(UTC)


def utcnow_iso() -> str:
    return utcnow().isoformat(timespec="seconds").replace("+00:00", "Z")


def iso(dt: datetime) -> str:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


class IdSequence:
    """Allocate sequential IDs from a registry-backed counter.

    ``bump(key)`` must atomically increment the counter and return the new
    integer value.
    """

    def __init__(self, bump: Callable[[str], int]):
        self._bump = bump

    def node(self) -> str:
        return f"N{self._bump('node_seq'):03d}"

    def review(self) -> str:
        return f"R{self._bump('review_seq')}"

    def checkpoint(self) -> str:
        return f"ckpt-{self._bump('checkpoint_seq'):04d}"

    def evidence(self) -> str:
        return f"E{self._bump('evidence_seq'):03d}"


def branch_node_id(node_id: str, branch_index: int) -> str:
    """``N003`` + ``2`` -> ``N003-B2``."""
    return f"{node_id}-B{branch_index}"


def is_branch_id(value: str) -> bool:
    return bool(re.fullmatch(r"N\d{3,}-B\d+", value))
