"""Skill discovery and progressive loading (DESIGN.md §8.4).

Skills are Markdown files with a YAML front-matter block.  The loader reads the
built-in catalogue and optional user directories, tolerating malformed files:
every problem is collected in :attr:`SkillLoader.warnings` instead of raising.
"""

from __future__ import annotations

import builtins
import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path

import yaml

__all__ = ["DEFAULT_BUILTIN_DIR", "Skill", "SkillLoader"]

DEFAULT_BUILTIN_DIR = Path(__file__).resolve().parent / "builtin"

_FRONTMATTER_RE = re.compile(r"\A---[ \t]*\r?\n(.*?)\r?\n---[ \t]*(?:\r?\n|\Z)", re.DOTALL)
_VARIABLE_RE = re.compile(r"\{\{\s*([A-Za-z_][\w.-]*)\s*\}\}")
_TOKEN_RE = re.compile(r"[a-z0-9][a-z0-9_.+-]*|[\u4e00-\u9fff]{2,}")
_REQUIRED_HEADINGS = ("适用条件", "步骤", "输出", "证据引用要求", "失败处理")


@dataclass(slots=True)
class Skill:
    """One loaded skill.  ``path`` points at the source ``SKILL.md``."""

    name: str
    description: str
    version: str
    requires_tools: list[str] = field(default_factory=list)
    requires_mcp: list[str] = field(default_factory=list)
    applies_to: list[str] = field(default_factory=list)
    outputs: list[str] = field(default_factory=list)
    body: str = ""
    path: Path | None = None


def _as_list(value: object) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        value = value.strip()
        return [value] if value else []
    if isinstance(value, (list, tuple)):
        items: list[str] = []
        for item in value:
            text = str(item).strip()
            if text and text not in items:
                items.append(text)
        return items
    text = str(value).strip()
    return [text] if text else []


def _as_version(value: object) -> str:
    if value is None or value == "":
        return "1"
    return str(value).strip()


class SkillLoader:
    """Load built-in and user skills, with later user directories overriding.

    ``user_dirs`` defaults to ``~/.config/extractme/skills``.  Pass ``[]`` for a
    purely built-in catalogue (useful in tests).
    """

    def __init__(self, builtin_dir: Path | None = None, user_dirs: list[Path] | None = None):
        self.builtin_dir = Path(builtin_dir) if builtin_dir is not None else DEFAULT_BUILTIN_DIR
        if user_dirs is None:
            user_dirs = [Path.home() / ".config" / "extractme" / "skills"]
        self.user_dirs = [Path(item) for item in user_dirs]
        self.warnings: list[str] = []
        self._skills: dict[str, Skill] = {}
        self._load()

    # ------------------------------------------------------------------ loading
    def _load(self) -> None:
        self._skills = {}
        self.warnings = []
        self._load_dir(self.builtin_dir, source="builtin")
        for directory in self.user_dirs:
            self._load_dir(directory, source="user")

    def _load_dir(self, directory: Path, *, source: str) -> None:
        if not directory.exists():
            if source == "user":
                return
            self.warnings.append(f"skill dir missing: {directory}")
            return
        if not directory.is_dir():
            self.warnings.append(f"skill path is not a directory: {directory}")
            return
        for entry in sorted(directory.iterdir(), key=lambda p: p.name):
            if not entry.is_dir() or entry.name.startswith("."):
                continue
            skill_file = entry / "SKILL.md"
            if not skill_file.is_file():
                self.warnings.append(f"SKILL.md missing: {entry}")
                continue
            skill = self._parse(skill_file, source=source)
            if skill is not None:
                self._skills[skill.name] = skill

    def _parse(self, path: Path, *, source: str) -> Skill | None:
        try:
            text = path.read_text(encoding="utf-8-sig")
        except OSError as exc:
            self.warnings.append(f"cannot read {path}: {exc}")
            return None

        match = _FRONTMATTER_RE.match(text)
        if match is None:
            self.warnings.append(f"missing YAML front-matter: {path}")
            return None

        try:
            meta = yaml.safe_load(match.group(1))
        except yaml.YAMLError as exc:
            self.warnings.append(f"invalid YAML in {path}: {exc}")
            return None

        if not isinstance(meta, dict):
            self.warnings.append(f"front-matter is not a mapping: {path}")
            return None

        name = str(meta.get("name") or "").strip()
        description = str(meta.get("description") or "").strip()
        if not name:
            self.warnings.append(f"missing skill name: {path}")
            return None
        if not description:
            self.warnings.append(f"missing skill description: {path}")
            return None

        body = text[match.end() :].strip()
        if not body:
            self.warnings.append(f"empty skill body: {path}")
            return None

        skill = Skill(
            name=name,
            description=description,
            version=_as_version(meta.get("version")),
            requires_tools=_as_list(meta.get("requires_tools")),
            requires_mcp=_as_list(meta.get("requires_mcp")),
            applies_to=_as_list(meta.get("applies_to")),
            outputs=_as_list(meta.get("outputs")),
            body=body,
            path=path,
        )

        if source == "builtin":
            missing = [heading for heading in _REQUIRED_HEADINGS if f"## {heading}" not in body]
            if missing:
                self.warnings.append(f"missing sections {missing} in {path}")
        return skill

    # --------------------------------------------------------------------- API
    def list(self) -> Sequence[Skill]:
        """Return every loaded skill, sorted by name."""
        return sorted(self._skills.values(), key=lambda item: item.name)

    def get(self, name: str) -> Skill | None:
        """Look up a skill by name (case-insensitive)."""
        key = name.strip().casefold()
        for skill in self._skills.values():
            if skill.name.casefold() == key:
                return skill
        return None

    def match(self, applies_to: Sequence[str] | str, text: str = "", limit: int = 3) -> Sequence[Skill]:
        """Rank skills by ``applies_to`` tags plus keywords in ``text``.

        Tag hits weigh more than keyword hits; ties are resolved by skill name so
        results are deterministic.
        """
        if limit <= 0:
            return []
        tags = {applies_to.strip().lower()} if isinstance(applies_to, str) else {
            str(tag).strip().lower() for tag in applies_to if str(tag).strip()
        }
        needle = text.strip().lower()
        tokens = _TOKEN_RE.findall(needle) if needle else []

        scored: builtins.list[tuple[int, str, Skill]] = []
        for skill in self._skills.values():
            score = 0
            skill_tags = {tag.lower() for tag in skill.applies_to}
            score += 5 * len(tags & skill_tags)

            haystack = " ".join([skill.name, skill.description, *skill.applies_to]).lower()
            if needle:
                if skill.name.lower() in needle:
                    score += 4
                for token in tokens:
                    if token in haystack:
                        score += 1
            if score > 0:
                scored.append((score, skill.name, skill))

        scored.sort(key=lambda row: (-row[0], row[1]))
        return [skill for _, _, skill in scored[:limit]]

    def render(self, name_or_skill: str | Skill, variables: dict[str, str] | None = None) -> str:
        """Render a skill body, replacing ``{{variable}}`` placeholders.

        Unknown placeholders are left untouched so callers can spot missing
        context instead of silently producing an empty section.
        """
        skill = name_or_skill if isinstance(name_or_skill, Skill) else self.get(name_or_skill)
        if skill is None:
            raise KeyError(f"unknown skill: {name_or_skill}")
        values = {str(key): str(value) for key, value in (variables or {}).items()}

        def replace(match: re.Match[str]) -> str:
            key = match.group(1)
            return values.get(key, match.group(0))

        return _VARIABLE_RE.sub(replace, skill.body)

    def missing_tools(self, skill: Skill, available: Sequence[str]) -> builtins.list[str]:
        """Return the skill's required tools that are absent from ``available``."""
        have = {str(name).strip() for name in available}
        missing: builtins.list[str] = []
        for tool in skill.requires_tools:
            if tool not in have and tool not in missing:
                missing.append(tool)
        return missing

    def reload(self) -> Sequence[Skill]:
        """Re-scan all directories and return the refreshed catalogue."""
        self._load()
        return self.list()
