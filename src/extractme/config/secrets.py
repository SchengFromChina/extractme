"""Secret resolution and persistence.

Priority: environment variable > OS keychain > user-level ``secrets.toml``.
The file fallback exists because ``keyring`` is optional; it lives in the user
config directory (never inside a case), is written with ``0600`` where the
platform supports it, and is only used when no keychain backend is available.
"""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass
from pathlib import Path

import platformdirs
import tomli_w

from .schema import ProviderConfig

SERVICE = "extractme"


@dataclass(slots=True)
class SecretStatus:
    provider: str
    env_name: str
    present: bool
    source: str = ""


def secrets_path() -> Path:
    return Path(platformdirs.user_config_dir("extractme")) / "secrets.toml"


def _keyring():  # pragma: no cover - optional dependency
    try:
        import keyring

        return keyring
    except Exception:
        return None


def _read_file(path: Path | None = None) -> dict[str, str]:
    target = path or secrets_path()
    if not target.exists():
        return {}
    try:
        data = tomllib.loads(target.read_text(encoding="utf-8"))
    except Exception:
        return {}
    raw = data.get("keys", data)
    if not isinstance(raw, dict):
        return {}
    return {str(key): str(value) for key, value in raw.items() if isinstance(value, str)}


def _write_file(keys: dict[str, str], path: Path | None = None) -> Path:
    target = path or secrets_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(tomli_w.dumps({"keys": keys}), encoding="utf-8")
    try:
        os.chmod(target, 0o600)
    except OSError:
        pass
    return target


def _keyring_key(provider_name: str) -> str | None:
    keyring = _keyring()
    if keyring is None:
        return None
    try:
        value = keyring.get_password(SERVICE, provider_name)
    except Exception:
        return None
    return value.strip() if value else None


def resolve_api_key(
    provider_name: str,
    provider: ProviderConfig,
    *,
    secrets_file: Path | None = None,
) -> str | None:
    if provider.api_key_env and (value := os.environ.get(provider.api_key_env)):
        return value.strip()
    value = _keyring_key(provider_name)
    if value:
        return value
    value = _read_file(secrets_file).get(provider_name)
    return value.strip() if value else None


def secret_source(
    provider_name: str,
    provider: ProviderConfig,
    *,
    secrets_file: Path | None = None,
) -> str:
    """Return ``env``, ``keyring``, ``file`` or an empty string."""
    if provider.api_key_env and os.environ.get(provider.api_key_env):
        return "env"
    if _keyring_key(provider_name):
        return "keyring"
    if _read_file(secrets_file).get(provider_name):
        return "file"
    return ""


def set_key(provider_name: str, value: str, *, secrets_file: Path | None = None) -> bool:
    """Persist a key in the keychain, falling back to the user secrets file."""
    value = value.strip()
    if not value:
        return False
    keyring = _keyring()
    if keyring is not None:
        try:
            keyring.set_password(SERVICE, provider_name, value)
            # Drop any stale file copy so the keychain is authoritative.
            keys = _read_file(secrets_file)
            if keys.pop(provider_name, None) is not None:
                _write_file(keys, secrets_file)
            return True
        except Exception:
            pass
    keys = _read_file(secrets_file)
    keys[provider_name] = value
    try:
        _write_file(keys, secrets_file)
    except OSError:
        return False
    return True


def delete_key(provider_name: str, *, secrets_file: Path | None = None) -> bool:
    changed = False
    keyring = _keyring()
    if keyring is not None:
        try:
            keyring.delete_password(SERVICE, provider_name)
            changed = True
        except Exception:
            pass
    keys = _read_file(secrets_file)
    if keys.pop(provider_name, None) is not None:
        try:
            _write_file(keys, secrets_file)
            changed = True
        except OSError:
            pass
    return changed


def mask(secret: str | None) -> str:
    if not secret:
        return "***"
    if len(secret) <= 8:
        return "***"
    return f"{secret[:4]}…{secret[-4:]}"


def secret_statuses(config, *, secrets_file: Path | None = None) -> list[SecretStatus]:
    return [
        SecretStatus(
            name,
            cfg.api_key_env,
            bool(resolve_api_key(name, cfg, secrets_file=secrets_file)),
            secret_source(name, cfg, secrets_file=secrets_file),
        )
        for name, cfg in config.providers.items()
    ]


def redact(text: str, secret: str | None) -> str:
    if secret and len(secret) >= 8:
        return text.replace(secret, mask(secret))
    return text
