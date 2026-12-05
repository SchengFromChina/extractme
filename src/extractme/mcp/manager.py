"""Configuration-driven MCP client lifecycle with failure isolation."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any

from ..config.schema import AppConfig, McpSection, McpServerConfig
from ..tools.base import ToolRegistry
from .acl import ToolAcl
from .client import McpClient, McpHttpClient, McpStdioClient
from .proxy import McpToolProxy, register_mcp_tools

logger = logging.getLogger("extractme.mcp.manager")


def load_servers(
    config: AppConfig
    | McpSection
    | McpServerConfig
    | list[McpServerConfig]
    | tuple[McpServerConfig, ...],
) -> list[McpServerConfig]:
    """Return enabled MCP server configs from an AppConfig / McpSection / list."""
    if isinstance(config, AppConfig):
        if not config.mcp.enabled:
            return []
        servers = list(config.mcp.servers)
    elif isinstance(config, McpSection):
        if not config.enabled:
            return []
        servers = list(config.servers)
    elif isinstance(config, McpServerConfig):
        servers = [config]
    else:
        servers = list(config)
    return [server for server in servers if server.enabled]


def create_client(config: McpServerConfig) -> McpClient:
    if config.transport == "stdio":
        if not config.command:
            raise ValueError(f"MCP 服务 {config.name!r} 缺少 command")
        return McpStdioClient(
            config.command,
            list(config.args),
            env=dict(config.env),
            timeout_sec=float(config.timeout_sec),
            server_name=config.name,
        )
    if config.transport == "http":
        if not config.url:
            raise ValueError(f"MCP 服务 {config.name!r} 缺少 url")
        return McpHttpClient(
            config.url,
            timeout_sec=float(config.timeout_sec),
            server_name=config.name,
        )
    raise ValueError(f"未知 MCP transport: {config.transport!r}")


def upsert_server(config: AppConfig, server: McpServerConfig) -> AppConfig:
    """Insert or replace a server by name in ``config.mcp.servers``."""
    servers = [item for item in config.mcp.servers if item.name != server.name]
    servers.append(server)
    config.mcp.servers = servers
    return config


def remove_server(config: AppConfig, name: str) -> bool:
    before = len(config.mcp.servers)
    config.mcp.servers = [item for item in config.mcp.servers if item.name != name]
    return len(config.mcp.servers) != before


def set_server_enabled(config: AppConfig, name: str, enabled: bool) -> bool:
    for server in config.mcp.servers:
        if server.name == name:
            server.enabled = enabled
            return True
    return False


async def probe_server(server: McpServerConfig) -> tuple[bool, str]:
    """Start one server, list its tools and close it again.

    Returns ``(ok, detail)``; failures are isolated and reported as text.
    """
    candidate = server.model_copy(update={"enabled": True})
    manager = McpManager(candidate)
    try:
        proxies = await manager.start_all()
        state = manager.states.get(candidate.name)
        if state is not None and state.status == "running":
            return True, f"连接成功，发现 {len(proxies)} 个工具"
        error = state.error if state is not None else "服务未启动"
        return False, error or "未知错误"
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"
    finally:
        await manager.close()


@dataclass(slots=True)
class McpServerState:
    config: McpServerConfig
    status: str = "disabled"
    client: McpClient | None = None
    error: str | None = None
    tools: list[str] = field(default_factory=list)

    @property
    def name(self) -> str:
        return self.config.name

    @property
    def degraded(self) -> bool:
        return self.status == "degraded"

    @property
    def running(self) -> bool:
        return self.status == "running"

    def describe(self) -> dict[str, Any]:
        return {
            "name": self.config.name,
            "transport": self.config.transport,
            "status": self.status,
            "error": self.error,
            "tools": list(self.tools),
            "acl": list(self.config.acl),
        }


class McpManager:
    """Start enabled MCP clients and register their tools into a registry.

    A broken server never aborts ``start_all``: it is marked ``degraded`` with
    the exception text, its client is closed, and the remaining servers keep
    working.
    """

    def __init__(
        self,
        config: AppConfig | McpSection | McpServerConfig | list[McpServerConfig],
        *,
        registry: ToolRegistry | None = None,
    ):
        self.registry = registry
        self.states: dict[str, McpServerState] = {}
        self.proxies: list[McpToolProxy] = []
        for server in load_servers(config):
            if server.name in self.states:
                logger.warning("忽略重复的 MCP 服务名: %s", server.name)
                continue
            self.states[server.name] = McpServerState(
                config=server,
                status="stopped" if server.enabled else "disabled",
            )

    @classmethod
    def from_config(
        cls,
        config: AppConfig | McpSection | McpServerConfig | list[McpServerConfig],
        *,
        registry: ToolRegistry | None = None,
    ) -> McpManager:
        return cls(config, registry=registry)

    @property
    def servers(self) -> dict[str, McpServerState]:
        return self.states

    async def start(self, name: str | None = None) -> list[McpToolProxy]:
        if name is None:
            return await self.start_all()
        state = self.states.get(name)
        if state is None:
            raise KeyError(f"未配置 MCP 服务: {name}")
        if state.status == "running" and state.client is not None:
            return [proxy for proxy in self.proxies if proxy.server_name == name]
        client: McpClient | None = None
        try:
            client = create_client(state.config)
            await client.start()
            acl = ToolAcl(state.config.acl) if state.config.acl else None
            if self.registry is not None:
                proxies = await register_mcp_tools(
                    self.registry, client, state.config.name, acl=acl
                )
            else:
                tools = await client.list_tools()
                proxies = [
                    McpToolProxy.from_tool(client, state.config.name, tool)
                    for tool in tools
                    if isinstance(tool, dict) and str(tool.get("name", "")).strip()
                ]
                if acl is not None:
                    from .proxy import acl_allows_proxy

                    proxies = [proxy for proxy in proxies if acl_allows_proxy(acl, proxy)]
            self.proxies = [p for p in self.proxies if p.server_name != name] + proxies
            state.client = client
            state.status = "running"
            state.error = None
            state.tools = [proxy.name for proxy in proxies]
            logger.info("MCP 服务 %s 就绪, 工具 %d 个", name, len(proxies))
            return proxies
        except Exception as exc:
            state.status = "degraded"
            state.error = f"{type(exc).__name__}: {exc}"
            state.tools = []
            state.client = None
            logger.warning("MCP 服务 %s 启动失败, 已降级: %s", name, state.error)
            if client is not None:
                try:
                    await client.close()
                except Exception as close_exc:
                    logger.debug("关闭失败的 MCP 客户端 %s 时出错: %s", name, close_exc)
            return []

    async def start_all(self) -> list[McpToolProxy]:
        started: list[McpToolProxy] = []
        for name in list(self.states):
            if self.states[name].config.enabled:
                started.extend(await self.start(name))
        return started

    async def close(self) -> None:
        for state in self.states.values():
            client = state.client
            state.client = None
            if client is not None:
                try:
                    await client.close()
                except Exception as exc:
                    logger.debug("关闭 MCP 客户端 %s 时出错: %s", state.config.name, exc)
            if state.status == "running":
                state.status = "stopped"
        self.proxies.clear()

    def describe(self) -> list[dict[str, Any]]:
        return [state.describe() for state in self.states.values()]

    def degraded(self) -> list[str]:
        return [name for name, state in self.states.items() if state.status == "degraded"]

    async def __aenter__(self) -> McpManager:
        await self.start_all()
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        await self.close()
