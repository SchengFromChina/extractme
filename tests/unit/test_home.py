from __future__ import annotations

from pathlib import Path

import pytest

from extractme.case import create_case, next_case_id
from extractme.config.loader import load_config
from extractme.config.schema import AppConfig, McpServerConfig
from extractme.config.secrets import delete_key, resolve_api_key, set_key
from extractme.mcp.manager import remove_server, set_server_enabled, upsert_server
from extractme.tui.app import ExtractMeApp
from extractme.tui.home import parse_slash
from extractme.tui.settings import AgentsScreen
from extractme.tui.widgets import HelpScreen


def test_next_case_id(tmp_path):
    assert next_case_id(tmp_path, year=2026) == "CASE-2026-001"
    create_case(tmp_path, "CASE-2026-001")
    create_case(tmp_path, "CASE-2026-007")
    assert next_case_id(tmp_path, year=2026) == "CASE-2026-008"


def test_parse_slash():
    assert parse_slash("/help") == ("help", [])
    assert parse_slash("/dir C:/cases") == ("dir", ["C:/cases"])
    assert parse_slash('  /new CASE-2026-002 "分析 内存"  ') == ("new", ["CASE-2026-002", "分析 内存"])


def test_cli_no_args_prints_help_without_tty(monkeypatch, capsys):
    from extractme.cli import main

    monkeypatch.setenv("EXTRACTME_NO_TUI", "1")
    assert main([]) == 0
    assert "usage: extractme" in capsys.readouterr().out


def test_cli_home_parser():
    from extractme.cli import build_parser

    args = build_parser().parse_args(["home", "--dir", ".", "--fake"])
    assert args.command == "home"
    assert args.dir == "."
    assert args.fake is True


def test_secret_file_fallback(tmp_path, monkeypatch):
    from extractme.config import secrets

    monkeypatch.setattr(secrets, "_keyring", lambda: None)
    path = tmp_path / "secrets.toml"
    provider = AppConfig().providers["deepseek"]
    monkeypatch.delenv(provider.api_key_env, raising=False)
    assert set_key("deepseek", "sk-1234567890", secrets_file=path)
    assert resolve_api_key("deepseek", provider, secrets_file=path) == "sk-1234567890"
    assert delete_key("deepseek", secrets_file=path)
    assert resolve_api_key("deepseek", provider, secrets_file=path) is None


def test_mcp_config_helpers():
    config = AppConfig()
    server = McpServerConfig(name="filesystem", transport="stdio", command="npx", args=["-y", "pkg"], enabled=True)
    upsert_server(config, server)
    assert [item.name for item in config.mcp.servers] == ["filesystem"]
    assert set_server_enabled(config, "filesystem", False)
    assert config.mcp.servers[0].enabled is False
    assert remove_server(config, "filesystem")
    assert config.mcp.servers == []


@pytest.mark.asyncio
async def test_home_screen_and_slash_commands(tmp_path):
    app = ExtractMeApp(
        None,
        fake=True,
        home_dir=tmp_path,
        user_path=tmp_path / "config.toml",
        secrets_file=tmp_path / "secrets.toml",
    )
    async with app.run_test(size=(100, 32)) as pilot:
        await pilot.pause()
        assert app.orchestrator is None
        assert app.query_one("#home")
        assert app.query_one("#home-input")
        svg = app.export_screenshot()
        assert "shift+tab" in svg
        assert "ctrl+p" in svg

        app.query_one("#home-input").value = "/help"
        await pilot.pause()
        assert app.query_one("#home-suggestions").display is True
        await pilot.press("enter")
        await pilot.pause()
        assert isinstance(app.screen, HelpScreen)
        await pilot.press("escape")
        await pilot.pause()

        await pilot.press("shift+tab")
        await pilot.pause()
        assert isinstance(app.screen, AgentsScreen)
        await pilot.press("escape")
        await pilot.pause()

        await pilot.press("ctrl+p")
        await pilot.pause()
        assert app.screen.__class__.__module__ == "extractme.tui.widgets"
        await pilot.press("escape")
        await pilot.pause()

        project = tmp_path / "project"
        project.mkdir()
        await app._run_home_command("dir", [str(project)])
        await pilot.pause()
        assert app.home_dir == project
        saved = load_config(user_path=tmp_path / "config.toml")
        assert saved.app.last_dir == str(project)


@pytest.mark.asyncio
async def test_home_settings_screens_mount(tmp_path):
    app = ExtractMeApp(
        None,
        fake=True,
        home_dir=tmp_path,
        user_path=tmp_path / "config.toml",
        secrets_file=tmp_path / "secrets.toml",
    )
    async with app.run_test(size=(80, 24)) as pilot:
        await pilot.pause()
        expected = {
            "mcp": "McpServersScreen",
            "api": "ProviderScreen",
            "config": "ConfigScreen",
            "doctor": "DoctorScreen",
            "model": "AgentsScreen",
            "case": "CasePickerScreen",
        }
        for command, screen_name in expected.items():
            await app._run_home_command(command, [])
            await pilot.pause()
            assert app.screen.__class__.__name__ == screen_name
            await pilot.press("escape")
            await pilot.pause()
    if app.orchestrator:
        await app.orchestrator.aclose()


@pytest.mark.asyncio
async def test_home_prompt_creates_case_and_runs(tmp_path):
    app = ExtractMeApp(
        None,
        fake=True,
        home_dir=tmp_path,
        user_path=tmp_path / "config.toml",
        secrets_file=tmp_path / "secrets.toml",
    )
    async with app.run_test(size=(110, 36)) as pilot:
        await pilot.pause()
        await app.submit_home_prompt("find artifacts")
        assert app.orchestrator is not None
        assert app.case_dir is not None and app.case_dir.parent.name == "cases"
        assert app._run_task is not None
        result = await app._run_task
        await pilot.pause()
        assert result is not None and result.committed >= 1
        assert len(app.orchestrator.tree.nodes) >= 3
        saved = load_config(user_path=tmp_path / "config.toml")
        assert str(app.case_dir) in saved.app.recent_cases
    if app.orchestrator:
        await app.orchestrator.aclose()


def test_provider_key_roundtrip(tmp_path, monkeypatch):
    from extractme.config import secrets

    monkeypatch.setattr(secrets, "_keyring", lambda: None)
    path = tmp_path / "secrets.toml"
    provider = AppConfig().providers["opencode"]
    monkeypatch.delenv(provider.api_key_env, raising=False)
    assert set_key("opencode", "test-key-abcdef", secrets_file=path)
    assert path.exists()
    assert resolve_api_key("opencode", provider, secrets_file=path) == "test-key-abcdef"


@pytest.mark.asyncio
async def test_home_status_clears_after_worker_key(tmp_path, monkeypatch):
    """Only the worker provider (shown on the home screen) gates readiness.

    The default reviewer points at another provider; a missing key there must
    not keep the home footer stuck on "未配置 Key" after /api was used.
    """
    from extractme.config import secrets

    monkeypatch.setattr(secrets, "_keyring", lambda: None)
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    app = ExtractMeApp(
        None,
        home_dir=tmp_path,
        user_path=tmp_path / "config.toml",
        secrets_file=tmp_path / "secrets.toml",
    )
    async with app.run_test(size=(100, 32)) as pilot:
        await pilot.pause()
        assert app._provider_ready() is False
        assert "未配置 Key" in str(app.query_one("#home-build").content)

        assert set_key("deepseek", "sk-test-1234567890", secrets_file=app.secrets_file)
        await app._after_settings_change("providers")
        await pilot.pause()

        assert app._provider_ready() is True
        assert "未配置 Key" not in str(app.query_one("#home-build").content)


@pytest.mark.asyncio
async def test_stale_mouse_down_on_detached_home_does_not_crash(tmp_path):
    """Textual may hit-test removed widgets for one frame (textual#6643)."""
    from textual import events

    app = ExtractMeApp(
        None,
        fake=True,
        home_dir=tmp_path,
        user_path=tmp_path / "config.toml",
        secrets_file=tmp_path / "secrets.toml",
    )
    async with app.run_test(size=(88, 52)) as pilot:
        await pilot.pause()
        home = app.query_one("#home")
        await home.remove()
        event = events.MouseDown(
            None, 35, 15, 0, 0, 1, False, False, False, screen_x=35, screen_y=15
        )
        app.screen._forward_event(event)


def test_case_path_creation_for_home(tmp_path):
    paths = create_case(tmp_path / "cases", "CASE-2026-001", goal="demo")
    assert paths.root.exists()
    assert (tmp_path / "cases" / "CASE-2026-001" / "case.toml").exists()
    assert Path(paths.root).name == "CASE-2026-001"
