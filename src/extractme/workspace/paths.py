"""Path jail and normalisation (DESIGN.md §6.1).

All paths crossing the tool boundary are POSIX-style, relative to the case
root, and must resolve inside the case's ``work/`` directory.  Evidence reads
use a separate resolver that only allows ``evidence/``.
"""

from __future__ import annotations

import os
import re
from pathlib import Path, PurePosixPath

from .errors import PathViolation

_WINDOWS_RESERVED = {
    "CON",
    "PRN",
    "AUX",
    "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}
_DRIVE_RE = re.compile(r"^[A-Za-z]:")


def normalize_rel(value: str) -> str:
    raw = value.replace("\\", "/").strip()
    if not raw:
        raise PathViolation("路径为空")
    if raw.startswith("/") or _DRIVE_RE.match(raw):
        raise PathViolation(f"禁止绝对路径: {value}")
    if "\x00" in raw:
        raise PathViolation("路径包含 NUL 字符")
    parts: list[str] = []
    for part in raw.split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            raise PathViolation(f"禁止路径穿越: {value}")
        if part.endswith(" ") or part.endswith("."):
            raise PathViolation(f"Windows 不允许组件以空格/点结尾: {part}")
        stem = part.split(".")[0].upper()
        if stem in _WINDOWS_RESERVED:
            raise PathViolation(f"Windows 保留名: {part}")
        parts.append(part)
    if not parts:
        raise PathViolation(f"无效路径: {value}")
    rel = "/".join(parts)
    if len(rel) > 240:
        raise PathViolation("路径过长")
    return rel


def work_rel(value: str) -> str:
    """Accept ``notes/x.md`` or ``work/notes/x.md`` and return ``work/notes/x.md``."""
    rel = normalize_rel(value)
    if rel == "work" or rel.startswith("work/"):
        return rel
    return f"work/{rel}"


def _inside(path: Path, root: Path) -> bool:
    try:
        return path == root or path.is_relative_to(root)
    except ValueError:
        return False


def resolve_work(case_root: Path, value: str, *, must_exist: bool = False) -> tuple[Path, str]:
    root = (Path(case_root) / "work").resolve()
    rel = work_rel(value)
    target = (Path(case_root) / rel).resolve(strict=False)
    if not _inside(target, root):
        raise PathViolation(f"路径逃逸出工作区: {value}")
    if must_exist and not target.exists():
        from .errors import NotFound

        raise NotFound(f"文件不存在: {rel}")
    return target, rel


def resolve_evidence(case_root: Path, value: str, *, must_exist: bool = True) -> tuple[Path, str]:
    root = (Path(case_root) / "evidence").resolve()
    raw = value.replace("\\", "/")
    if raw.startswith("evidence/"):
        raw = raw[len("evidence/") :]
    rel = normalize_rel(raw)
    target = (Path(case_root) / "evidence" / rel).resolve(strict=False)
    if not _inside(target, root):
        raise PathViolation(f"路径逃逸出证据目录: {value}")
    if must_exist and not target.exists():
        from .errors import NotFound

        raise NotFound(f"证据文件不存在: evidence/{rel}")
    return target, f"evidence/{rel}"


def is_evidence_reference(case_root: Path, value: str) -> bool:
    text = value.replace("\\", "/").lower()
    root = str(Path(case_root).resolve()).replace("\\", "/").lower()
    return "evidence/" in text or text.startswith(root + "/evidence")


def assert_not_evidence(case_root: Path, target: Path) -> None:
    evidence = (Path(case_root) / "evidence").resolve()
    resolved = Path(target).resolve(strict=False)
    if _inside(resolved, evidence):
        raise PathViolation("证据目录只读，拒绝写入")


def path_key(case_root: Path, target: Path) -> str:
    return Path(target).resolve(strict=False).relative_to(Path(case_root).resolve()).as_posix()


def ensure_relative_key(key: str) -> str:
    return PurePosixPath(normalize_rel(key)).as_posix()


def snapshot_tree(root: Path, *, ignore: tuple[str, ...] = (".extractme", ".tool-output", ".conflicts", ".pruned")) -> dict[str, tuple[int, int]]:
    """Cheap snapshot of ``root``: relative path -> (size, mtime_ns)."""
    out: dict[str, tuple[int, int]] = {}
    root = Path(root)
    if not root.exists():
        return out
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in ignore]
        for name in filenames:
            if name in ignore:
                continue
            full = Path(dirpath) / name
            try:
                st = full.stat()
            except OSError:
                continue
            if not full.is_file():
                continue
            out[full.relative_to(root).as_posix()] = (st.st_size, st.st_mtime_ns)
    return out
