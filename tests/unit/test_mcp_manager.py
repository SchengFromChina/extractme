"""Unit tests for config loading and failure isolation in McpManager."""

from __future__ import annotations

import sys
from pathlib import Path

from extractme.config.schema import AppConfig, McpSection, McpServerConfig
from extractme.mcp import McpManager, load_servers
from extractme.tools.base import ToolRegistry

FAKE_SERVER = Path(__file__).resolve().parents[1] / "fakes" / "mcp_echo_server.py"


def _config(*servers: McpServerConfig) -> AppConfig:
    return AppConfig(mcp=McpSection(servers=list(servers)))


def _fake(name: str = "fake", *, enabled: bool = True, acl: list[str] | None = None) -> McpServerConfig:
    return McpServerConfig(
        name=name,
        transport="stdio",
        command=sys.executable,
        args=[str(FAKE_SERVER)],
        enabled=enabled,
        acl=acl or [],
        timeout_sec=10,
    )


def test_load_servers_filters_disabled() -> None:
    config = _config(_fake("on"), _fake("off", enabled=False))
    loaded = load_servers(config)
    assert [server.name for server in loaded] == ["on"]
    assert load_servers(config.mcp) == loaded
    assert load_servers(_fake("single")) == [_fake("single")]


def test_load_servers_respects_master_switch() -> None:
    config = _config(_fake("on"))
    config.mcp.enabled = False
    assert load_servers(config) == []
    assert load_servers(config.mcp) == []


async def test_manager_starts_and_registers() -> None:
    registry = ToolRegistry()
    manager = McpManager(_config(_fake()), registry=registry)
    try:
        proxies = await manager.start_all()
        assert "mcp.fake.echo" in {proxy.name for proxy in proxies}
        assert registry.get("mcp.fake.echo") is not None
        state = next(item for item in manager.describe() if item["name"] == "fake")
        assert state["status"] == "running"
        assert state["error"] is None
        assert "mcp.fake.echo" in state["tools"]
        assert manager.degraded() == []
    finally:
        await manager.close()
    assert manager.describe()[0]["status"] == "stopped"
    assert manager.proxies == []


async def test_manager_acl_filters_proxies() -> None:
    registry = ToolRegistry()
    manager = McpManager(_config(_fake(acl=["read"])), registry=registry)
    try:
        proxies = await manager.start_all()
        names = {proxy.name for proxy in proxies}
        assert "mcp.fake.echo" in names
        assert "mcp.fake.write_note" not in names
        assert registry.get("mcp.fake.write_note") is None
    finally:
        await manager.close()


async def test_manager_isolates_failures() -> None:
    broken = McpServerConfig(
        name="broken",
        transport="stdio",
        command=sys.executable,
        args=["-c", "import sys; sys.exit(7)"],
        enabled=True,
        timeout_sec=3,
    )
    registry = ToolRegistry()
    manager = McpManager(_config(_fake("good"), broken), registry=registry)
    try:
        proxies = await manager.start_all()
        names = {proxy.name for proxy in proxies}
        assert "mcp.good.echo" in names
        assert manager.degraded() == ["broken"]
        states = {item["name"]: item for item in manager.describe()}
        assert states["good"]["status"] == "running"
        assert states["broken"]["status"] == "degraded"
        assert states["broken"]["error"]
        assert registry.get("mcp.broken.echo") is None
    finally:
        await manager.close()


def test_create_client_respects_transport() -> None:
    from extractme.mcp import create_client

    with_http = McpServerConfig(name="h", transport="http", url="http://127.0.0.1:1/mcp", enabled=True)
    client = create_client(with_http)
    assert client.server_name == "h"
    assert client.__class__.__name__ == "McpHttpClient"
