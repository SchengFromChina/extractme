"""Configuration loading: defaults < user config < case.toml < CLI overrides."""

from __future__ import annotations

import copy
import os
import tomllib
from pathlib import Path
from typing import Any

import platformdirs
import tomli_w

from .schema import AppConfig, CaseConfig, CaseMeta

SECTION_KEYS = (
    "app",
    "default",
    "providers",
    "tui",
    "workspace",
    "branches",
    "budget",
    "security",
    "audit",
    "forensics",
    "mcp",
)


def user_config_path() -> Path:
    return Path(platformdirs.user_config_dir("extractme")) / "config.toml"


def deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    out = copy.deepcopy(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = deep_merge(out[key], value)
        else:
            out[key] = copy.deepcopy(value)
    return out


def _read_toml(path: Path) -> dict[str, Any]:
    with path.open("rb") as fh:
        return tomllib.load(fh)


def read_case_meta(case_dir: Path) -> CaseMeta:
    path = case_dir / "case.toml"
    if not path.exists():
        raise FileNotFoundError(f"未找到案件配置: {path}")
    data = _read_toml(path)
    meta = data.get("case")
    if not isinstance(meta, dict):
        raise ValueError(f"{path} 缺少 [case] 段")
    return CaseMeta.model_validate(meta)


def load_config(
    case_dir: Path | None = None,
    *,
    user_path: Path | None = None,
    overrides: dict[str, Any] | None = None,
) -> AppConfig:
    merged: dict[str, Any] = {}
    up = user_path if user_path is not None else user_config_path()
    if up.exists():
        merged = deep_merge(merged, _read_toml(up))
    if case_dir is not None:
        case_file = case_dir / "case.toml"
        if case_file.exists():
            raw = _read_toml(case_file)
            case_sections = {k: v for k, v in raw.items() if k in SECTION_KEYS}
            merged = deep_merge(merged, case_sections)
    if overrides:
        merged = deep_merge(merged, overrides)
    cfg = AppConfig.model_validate(merged)
    # ``~`` in forensic paths is expanded at use time, but normalise here too.
    return cfg


def load_case(case_dir: Path) -> tuple[CaseConfig, AppConfig]:
    read_case_meta(case_dir)
    cfg = load_config(case_dir)
    raw = _read_toml(case_dir / "case.toml")
    case = CaseConfig.model_validate(raw)
    return case, cfg


def write_config(config: AppConfig, path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    data = config.model_dump(mode="json", exclude_none=True)
    with path.open("wb") as fh:
        tomli_w.dump(data, fh)
    return path


def save_user_config(config: AppConfig, path: Path | None = None) -> Path:
    """Persist an ``AppConfig`` to the user config file (or an explicit path)."""
    return write_config(config, path or user_config_path())


def load_user_config(path: Path | None = None) -> AppConfig:
    """Load only the user config layer (no case overrides)."""
    return load_config(user_path=path)


def update_user_config(path: Path | None = None, **sections: Any) -> AppConfig:
    """Merge sections into the user config and persist it.

    Example: ``update_user_config(default={"worker": "local/qwen2.5"})``.
    """
    target = path or user_config_path()
    config = load_user_config(target)
    data = config.model_dump(mode="python")
    for key, value in sections.items():
        if isinstance(value, dict) and isinstance(data.get(key), dict):
            data[key] = deep_merge(data[key], value)
        else:
            data[key] = value
    updated = AppConfig.model_validate(data)
    save_user_config(updated, target)
    return updated


def init_user_config(path: Path | None = None, *, force: bool = False) -> Path:
    target = path or user_config_path()
    if target.exists() and not force:
        return target
    write_config(AppConfig(), target)
    return target


def apply_env_overrides(config: AppConfig) -> AppConfig:
    """Small set of operational environment overrides (never secrets)."""
    data = config.model_dump(mode="python")
    if base := os.environ.get("EXTRACTME_PROVIDER_BASE_URL"):
        name = os.environ.get("EXTRACTME_PROVIDER", "deepseek")
        data.setdefault("providers", {}).setdefault(name, {})["base_url"] = base
    if model := os.environ.get("EXTRACTME_WORKER_MODEL"):
        data.setdefault("default", {})["worker"] = model
    return AppConfig.model_validate(data)


def ensure_default_config() -> Path:
    path = user_config_path()
    if not path.exists():
        init_user_config(path)
    return path
