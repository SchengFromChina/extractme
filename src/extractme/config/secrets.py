"""Secret resolution.  Keys live in environment variables or the OS keychain.

The default path is environment-only so tests and CI never touch user
credentials.  If ``keyring`` happens to be installed, ``set_key`` can persist a
key in the Windows Credential Manager / macOS Keychain / Secret Service.
"""

from __future__ import annotations

import os
from dataclasses import dataclass

from .schema import ProviderConfig

SERVICE = "extractme"


@dataclass(slots=True)
class SecretStatus:
    provider: str
    env_name: str
    present: bool


def _keyring():  # pragma: no cover - optional dependency
    try:
        import keyring

        return keyring
    except Exception:
        return None


def resolve_api_key(provider_name: str, provider: ProviderConfig) -> str | None:
    if provider.api_key_env and (value := os.environ.get(provider.api_key_env)):
        return value.strip()
    keyring = _keyring()
    if keyring is not None:
        try:
            value = keyring.get_password(SERVICE, provider_name)
            if value:
                return value
        except Exception:
            return None
    return None


def set_key(provider_name: str, value: str) -> bool:
    keyring = _keyring()
    if keyring is None:
        return False
    try:
        keyring.set_password(SERVICE, provider_name, value)
        return True
    except Exception:
        return False


def mask(secret: str | None) -> str:
    if not secret:
        return "***"
    if len(secret) <= 8:
        return "***"
    return f"{secret[:4]}…{secret[-4:]}"


def secret_statuses(config) -> list[SecretStatus]:
    return [
        SecretStatus(name, cfg.api_key_env, bool(resolve_api_key(name, cfg)))
        for name, cfg in config.providers.items()
    ]


def redact(text: str, secret: str | None) -> str:
    if secret and len(secret) >= 8:
        return text.replace(secret, mask(secret))
    return text
