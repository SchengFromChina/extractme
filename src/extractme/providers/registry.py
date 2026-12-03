"""Provider registry with role routing and capability caching."""

from __future__ import annotations

import time
from dataclasses import dataclass

from ..config.schema import AppConfig
from ..config.secrets import resolve_api_key
from .base import Capabilities, Provider
from .openai_chat import OpenAICompatibleProvider


@dataclass(slots=True)
class CapabilityEntry:
    capabilities: Capabilities
    fetched_at: float


class ProviderRegistry:
    def __init__(self, config: AppConfig, *, providers: dict[str, Provider] | None = None):
        self.config = config
        self._providers: dict[str, Provider] = dict(providers or {})
        self._caps: dict[tuple[str, str], CapabilityEntry] = {}

    def get(self, name: str) -> Provider:
        if name in self._providers:
            return self._providers[name]
        cfg = self.config.provider(name)
        if not cfg.enabled:
            raise KeyError(f"Provider 已禁用: {name}")
        if cfg.wire in ("openai-responses", "anthropic"):
            # Both are optional wires.  They are implemented lazily to keep the
            # core dependency-free; see providers/optional.py.
            from .optional import build_optional_provider

            provider = build_optional_provider(name, cfg, resolve_api_key(name, cfg))
        else:
            provider = OpenAICompatibleProvider(
                name,
                cfg.base_url,
                api_key=resolve_api_key(name, cfg),
                timeout_sec=cfg.timeout_sec,
                headers=cfg.headers,
            )
        self._providers[name] = provider
        return provider

    def register(self, name: str, provider: Provider) -> None:
        self._providers[name] = provider

    def for_role(self, role: str) -> tuple[Provider, str]:
        provider_name, model = self.config.model_for(role)
        return self.get(provider_name), model

    async def capabilities(self, provider_name: str, model: str) -> Capabilities:
        key = (provider_name, model)
        cached = self._caps.get(key)
        if cached and time.time() - cached.fetched_at < 24 * 3600:
            return cached.capabilities
        provider = self.get(provider_name)
        try:
            caps = await provider.capabilities(model)
        except Exception:
            caps = Capabilities(model=model)
        self._caps[key] = CapabilityEntry(caps, time.time())
        return caps

    async def aclose(self) -> None:
        for provider in self._providers.values():
            try:
                await provider.aclose()
            except Exception:
                continue
        self._providers.clear()
