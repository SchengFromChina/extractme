"""Text merge helpers: diff3 through git, unified diffs for reports."""

from __future__ import annotations

import difflib
import os
import shutil
import subprocess
import tempfile


def unified_diff(old: str, new: str, old_label: str = "base", new_label: str = "current", *, context: int = 3) -> str:
    return "".join(
        difflib.unified_diff(
            old.splitlines(keepends=True),
            new.splitlines(keepends=True),
            fromfile=old_label,
            tofile=new_label,
            n=context,
        )
    )


def diff_stats(old: str, new: str) -> tuple[int, int]:
    added = removed = 0
    for line in difflib.unified_diff(old.splitlines(), new.splitlines(), n=0):
        if line.startswith("+") and not line.startswith("+++"):
            added += 1
        elif line.startswith("-") and not line.startswith("---"):
            removed += 1
    return added, removed


def merge3(base: str, ours: str, theirs: str) -> tuple[bool, str]:
    """Three-way merge.  Returns ``(clean, text)``; conflict text has markers."""
    git = shutil.which("git")
    if not git:
        return False, ""
    with tempfile.TemporaryDirectory(prefix="extractme-merge-") as tmp:
        paths = []
        for name, content in (("ours", ours), ("base", base), ("theirs", theirs)):
            path = os.path.join(tmp, name)
            with open(path, "w", encoding="utf-8", newline="") as fh:
                fh.write(content)
            paths.append(path)
        proc = subprocess.run(
            [git, "merge-file", "-p", "--diff3", paths[0], paths[1], paths[2]],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
        )
        if proc.returncode == 0:
            return True, proc.stdout
        if proc.returncode == 1:
            return False, proc.stdout
        return False, ""
