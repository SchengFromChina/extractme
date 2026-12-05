"""Settings modals: providers/API keys, models, MCP, config and doctor."""

from __future__ import annotations

import asyncio
import re
import shlex
from pathlib import Path
from typing import Any, Literal, cast

from rich.table import Table
from rich.text import Text
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Button, Checkbox, Input, OptionList, Select, Static
from textual.widgets.option_list import Option

from .. import __version__
from ..config.loader import write_config
from ..config.schema import AppConfig, McpServerConfig, ProviderConfig
from ..config.secrets import delete_key, mask, secret_source, secrets_path, set_key
from ..diagnostics import Diagnostic, collect_diagnostics
from ..mcp.manager import probe_server, remove_server, set_server_enabled, upsert_server
from .widgets import ConfirmScreen, PromptScreen

WIRE_OPTIONS = [
    ("openai-chat", "openai-chat"),
    ("openai-responses", "openai-responses"),
    ("anthropic", "anthropic"),
]
TRANSPORT_OPTIONS = [("stdio", "stdio"), ("http", "http")]


def _status_style(status: str) -> str:
    return {
        "running": "bold #34d399",
        "degraded": "bold #f87171",
        "stopped": "#fbbf24",
        "disabled": "#6b7280",
    }.get(status, "#6b7280")


class AgentsScreen(ModalScreen[tuple[str, str] | None]):
    """Inspect and edit the model assigned to each agent role."""

    BINDINGS = [("escape", "dismiss(None)", "取消")]

    ROLES = [
        ("planner", "Planner · 规划"),
        ("worker", "Worker · 执行"),
        ("reviewer", "Reviewer · 评审"),
        ("reporter", "Reporter · 报告"),
    ]

    def __init__(self, config: AppConfig):
        super().__init__()
        self.config = config
        self.role = "planner"

    def compose(self) -> ComposeResult:
        with Vertical(classes="settings"):
            yield Static("Agents 与模型", classes="modal-title")
            with VerticalScroll(classes="settings-body"):
                yield Static(
                    "为每个角色选择模型。格式：provider/model；Provider 与 API Key 用 /api 配置。"
                    "保存写入用户配置，案件 case.toml 中的 default 覆盖优先。",
                    classes="modal-body",
                )
                yield OptionList(id="agent-roles")
                yield Static("模型引用", classes="form-label")
                yield Input(placeholder="例如 deepseek/deepseek-chat", id="agent-model")
                yield Static("", id="agent-hint", classes="modal-hint")
            with Horizontal(classes="modal-actions"):
                yield Button("保存", id="agent-save", variant="primary")
                yield Button("取消", id="agent-cancel")

    def on_mount(self) -> None:
        options = self.query_one("#agent-roles", OptionList)
        for role, label in self.ROLES:
            provider, model = self.config.model_for(role)
            text = Text()
            text.append(label, style="bold #e5e7eb")
            text.append(f"  {provider}/{model}", style="#93c5fd")
            if provider in self.config.providers:
                cfg = self.config.provider(provider)
                source = secret_source(provider, cfg)
                local = "127.0.0.1" in cfg.base_url or "localhost" in cfg.base_url
            else:
                source, local = "", False
            text.append("  ✓" if source or local else "  ⚠", style="#34d399" if source or local else "#fbbf24")
            options.add_option(Option(text, id=role))
        options.highlighted = 0
        self._set_role("planner")

    def _set_role(self, role: str) -> None:
        self.role = role
        provider, model = self.config.model_for(role)
        self.query_one("#agent-model", Input).value = f"{provider}/{model}"

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        if event.option.id:
            self._set_role(event.option.id)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "agent-cancel":
            self.dismiss(None)
            return
        if event.button.id != "agent-save":
            return
        value = self.query_one("#agent-model", Input).value.strip()
        if not value:
            self.query_one("#agent-hint", Static).update("模型不能为空。")
            return
        if "/" not in value:
            value = f"deepseek/{value}"
        provider, _, model = value.partition("/")
        if provider not in self.config.providers:
            self.query_one("#agent-hint", Static).update(f"未配置 Provider：{provider}。请先用 /api 添加。")
            return
        if not model:
            self.query_one("#agent-hint", Static).update("模型名不能为空。")
            return
        self.dismiss((self.role, value))


class ProviderScreen(ModalScreen[bool | None]):
    """Manage provider endpoints and API keys."""

    BINDINGS = [("escape", "close", "取消")]

    def __init__(
        self,
        config: AppConfig,
        *,
        user_path: Path,
        secrets_file: Path | None = None,
        focus: str | None = None,
    ):
        super().__init__()
        self.config = config
        self.user_path = user_path
        self.secrets_file = secrets_file
        self.focus_provider = focus
        self.changed = False

    def compose(self) -> ComposeResult:
        with Vertical(classes="settings"):
            yield Static("API Key 与 Provider", classes="modal-title")
            with VerticalScroll(classes="settings-body"):
                yield Static(
                    "Key 优先从环境变量读取；未安装系统钥匙串时保存到用户级 secrets.toml（不在案件目录）。",
                    classes="modal-body",
                )
                yield OptionList(id="provider-list")
                yield Static("", id="provider-hint", classes="modal-hint")
            with Horizontal(classes="modal-actions"):
                yield Button("设置 Key", id="provider-key", variant="primary")
                yield Button("Base URL", id="provider-url")
                yield Button("关闭", id="provider-close")
            with Horizontal(classes="modal-actions"):
                yield Button("清除 Key", id="provider-clear")
                yield Button("添加 Provider", id="provider-add")

    def on_mount(self) -> None:
        self._reload()
        if self.focus_provider:
            self._highlight(self.focus_provider)

    def _reload(self) -> None:
        options = self.query_one("#provider-list", OptionList)
        options.clear_options()
        for name, provider in self.config.providers.items():
            source = secret_source(name, provider, secrets_file=self.secrets_file)
            text = Text()
            text.append(name, style="bold #e5e7eb")
            text.append(f"  {provider.base_url}", style="#93c5fd")
            text.append(f"  {provider.wire}", style="#6b7280")
            local = "127.0.0.1" in provider.base_url or "localhost" in provider.base_url
            if source:
                text.append(f"  ✓ {source}", style="bold #34d399")
            elif local:
                text.append("  ✓ 本地", style="bold #34d399")
            else:
                text.append(f"  ⚠ {provider.api_key_env or '未设置 Key'}", style="bold #fbbf24")
            options.add_option(Option(text, id=name))
        if options.option_count:
            options.highlighted = 0
        self.query_one("#provider-hint", Static).update(
            f"配置文件：{self.user_path} · Key 文件：{self.secrets_file or secrets_path()}"
        )

    def _highlight(self, name: str) -> None:
        options = self.query_one("#provider-list", OptionList)
        for index in range(options.option_count):
            if options.get_option_at_index(index).id == name:
                options.highlighted = index
                return

    def _selected(self) -> tuple[str, ProviderConfig] | None:
        options = self.query_one("#provider-list", OptionList)
        if options.highlighted is None or options.highlighted >= options.option_count:
            return None
        name = options.get_option_at_index(options.highlighted).id
        if not name:
            return None
        return name, self.config.providers[name]

    def _save(self) -> None:
        try:
            write_config(self.config, self.user_path)
            self.changed = True
        except Exception as exc:
            self.notify(f"保存配置失败: {exc}", severity="error")

    def _ask_key(self, name: str) -> None:
        def done(value: str | None) -> None:
            if not value:
                return
            if set_key(name, value, secrets_file=self.secrets_file):
                self.changed = True
                self._reload()
                self.notify(f"{name} API Key 已保存（{mask(value)}）")
            else:
                self.notify("API Key 保存失败", severity="error")

        self.app.push_screen(PromptScreen(f"{name} API Key", "sk-…", "", password=True), done)

    def action_close(self) -> None:
        self.dismiss(self.changed)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        button = event.button.id
        if button == "provider-close":
            self.dismiss(self.changed)
            return
        if button == "provider-add":
            def added(result: tuple[str, ProviderConfig] | None) -> None:
                if not result:
                    return
                name, provider = result
                self.config.providers[name] = provider
                self._save()
                self._reload()
                self._highlight(name)
                self.notify(f"Provider {name} 已保存")

            self.app.push_screen(ProviderFormScreen(), added)
            return
        selected = self._selected()
        if selected is None:
            self.notify("请先选择一个 Provider", severity="warning")
            return
        name, provider = selected
        if button == "provider-key":
            self._ask_key(name)
        elif button == "provider-clear":
            if delete_key(name, secrets_file=self.secrets_file):
                self.changed = True
                self._reload()
                self.notify(f"{name} API Key 已清除")
            else:
                self.notify(f"{name} 没有可清除的 Key", severity="warning")
        elif button == "provider-url":
            def done(value: str | None) -> None:
                if not value:
                    return
                if not value.startswith(("http://", "https://")):
                    self.notify("Base URL 必须以 http:// 或 https:// 开头", severity="error")
                    return
                provider.base_url = value
                self._save()
                self._reload()
                self._highlight(name)
                self.notify(f"{name} Base URL 已更新")

            self.app.push_screen(PromptScreen(f"{name} Base URL", "https://…", provider.base_url), done)


class ProviderFormScreen(ModalScreen[tuple[str, ProviderConfig] | None]):
    BINDINGS = [("escape", "dismiss(None)", "取消")]

    def compose(self) -> ComposeResult:
        with Vertical(classes="settings form"):
            yield Static("添加 Provider", classes="modal-title")
            with VerticalScroll(classes="scroll-body"):
                yield Static("名称", classes="form-label")
                yield Input(placeholder="例如 local", id="provider-name")
                yield Static("Base URL", classes="form-label")
                yield Input(placeholder="https://api.example.com/v1", id="provider-base")
                yield Static("API Key 环境变量（可选）", classes="form-label")
                yield Input(placeholder="EXAMPLE_API_KEY", id="provider-env")
                yield Static("协议", classes="form-label")
                yield Select(WIRE_OPTIONS, value="openai-chat", id="provider-wire", allow_blank=False)
            yield Static("", id="provider-form-hint", classes="modal-hint")
            with Horizontal(classes="modal-actions"):
                yield Button("保存", id="provider-form-save", variant="primary")
                yield Button("取消", id="provider-form-cancel")

    def on_mount(self) -> None:
        self.query_one("#provider-name", Input).focus()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "provider-form-cancel":
            self.dismiss(None)
            return
        if event.button.id != "provider-form-save":
            return
        name = self.query_one("#provider-name", Input).value.strip()
        base_url = self.query_one("#provider-base", Input).value.strip()
        env_name = self.query_one("#provider-env", Input).value.strip()
        wire = self.query_one("#provider-wire", Select).value
        if not re.fullmatch(r"[A-Za-z0-9_-]+", name):
            self.query_one("#provider-form-hint", Static).update("名称只能包含字母、数字、_ 和 -。")
            return
        if not base_url.startswith(("http://", "https://")):
            self.query_one("#provider-form-hint", Static).update("Base URL 必须以 http:// 或 https:// 开头。")
            return
        provider = ProviderConfig(
            base_url=base_url,
            api_key_env=env_name,
            wire=cast(
                Literal["openai-chat", "openai-responses", "anthropic"],
                wire if isinstance(wire, str) else "openai-chat",
            ),
        )
        self.dismiss((name, provider))


class McpServersScreen(ModalScreen[bool | None]):
    BINDINGS = [("escape", "close", "取消")]

    def __init__(
        self,
        config: AppConfig,
        *,
        user_path: Path,
        statuses: list[dict[str, Any]] | None = None,
    ):
        super().__init__()
        self.config = config
        self.user_path = user_path
        self.statuses = {str(item.get("name")): item for item in statuses or []}
        self.changed = False

    def compose(self) -> ComposeResult:
        with Vertical(classes="settings"):
            yield Static("MCP 服务", classes="modal-title")
            with VerticalScroll(classes="settings-body"):
                yield Static(
                    "支持 stdio 与 Streamable HTTP。工具以 mcp.<server>.<tool> 注册；保存后下次运行生效。",
                    classes="modal-body",
                )
                yield OptionList(id="mcp-list")
                yield Static("", id="mcp-hint", classes="modal-hint")
            with Horizontal(classes="modal-actions"):
                yield Button("新增 stdio", id="mcp-add-stdio", variant="primary")
                yield Button("新增 HTTP", id="mcp-add-http")
                yield Button("关闭", id="mcp-close")
            with Horizontal(classes="modal-actions"):
                yield Button("启用/禁用", id="mcp-toggle")
                yield Button("测试", id="mcp-test")
                yield Button("删除", id="mcp-delete")

    def on_mount(self) -> None:
        self._reload()

    def _reload(self) -> None:
        options = self.query_one("#mcp-list", OptionList)
        options.clear_options()
        for server in self.config.mcp.servers:
            state = self.statuses.get(server.name, {})
            status = "disabled" if not server.enabled else str(state.get("status") or "stopped")
            text = Text()
            text.append(server.name, style="bold #e5e7eb")
            text.append(f"  {server.transport}", style="#93c5fd")
            text.append(f"  {status}", style=_status_style(status))
            target = server.command if server.transport == "stdio" else server.url
            if server.args and server.transport == "stdio":
                target = f"{target} {' '.join(server.args)}"
            text.append(f"  {target}", style="#6b7280")
            if state.get("error"):
                text.append(f"  {state['error']}", style="#f87171")
            options.add_option(Option(text, id=server.name))
        if options.option_count:
            options.highlighted = 0
        self.query_one("#mcp-hint", Static).update(
            f"配置文件：{self.user_path} · 共 {len(self.config.mcp.servers)} 个服务"
        )

    def _selected(self) -> McpServerConfig | None:
        options = self.query_one("#mcp-list", OptionList)
        if options.highlighted is None or options.highlighted >= options.option_count:
            return None
        name = options.get_option_at_index(options.highlighted).id
        return next((server for server in self.config.mcp.servers if server.name == name), None)

    def _save(self) -> None:
        try:
            write_config(self.config, self.user_path)
            self.changed = True
        except Exception as exc:
            self.notify(f"保存 MCP 配置失败: {exc}", severity="error")

    def _add(self, transport: str) -> None:
        def done(server: McpServerConfig | None) -> None:
            if not server:
                return
            upsert_server(self.config, server)
            self._save()
            self._reload()
            self.notify(f"MCP 服务 {server.name} 已保存")

        self.app.push_screen(McpServerFormScreen(transport=transport), done)

    async def _test(self, server: McpServerConfig) -> None:
        self.notify(f"测试 MCP 服务 {server.name}…")
        ok, detail = await probe_server(server)
        self.notify(
            f"{server.name}: {detail}",
            severity="information" if ok else "error",
            timeout=8,
        )

    def action_close(self) -> None:
        self.dismiss(self.changed)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        button = event.button.id
        if button == "mcp-close":
            self.dismiss(self.changed)
            return
        if button == "mcp-add-stdio":
            self._add("stdio")
            return
        if button == "mcp-add-http":
            self._add("http")
            return
        server = self._selected()
        if server is None:
            self.notify("请先选择一个 MCP 服务", severity="warning")
            return
        if button == "mcp-toggle":
            set_server_enabled(self.config, server.name, not server.enabled)
            self._save()
            self._reload()
        elif button == "mcp-test":
            asyncio.create_task(self._test(server))
        elif button == "mcp-delete":
            def done(confirmed: bool | None) -> None:
                if confirmed:
                    remove_server(self.config, server.name)
                    self._save()
                    self._reload()
                    self.notify(f"MCP 服务 {server.name} 已删除")

            self.app.push_screen(ConfirmScreen("删除 MCP 服务", f"确认删除 {server.name}？"), done)


class McpServerFormScreen(ModalScreen[McpServerConfig | None]):
    BINDINGS = [("escape", "dismiss(None)", "取消")]

    def __init__(self, *, transport: str = "stdio"):
        super().__init__()
        self.transport = transport

    def compose(self) -> ComposeResult:
        with Vertical(classes="settings form"):
            yield Static("添加 MCP 服务", classes="modal-title")
            with VerticalScroll(classes="scroll-body"):
                yield Static("名称", classes="form-label")
                yield Input(placeholder="例如 filesystem", id="mcp-name")
                yield Static("传输", classes="form-label")
                yield Select(TRANSPORT_OPTIONS, value=self.transport, id="mcp-transport", allow_blank=False)
                yield Static("命令（stdio）", classes="form-label")
                yield Input(placeholder="npx", id="mcp-command")
                yield Static("参数（stdio，空格分隔）", classes="form-label")
                yield Input(placeholder="-y @modelcontextprotocol/server-filesystem .", id="mcp-args")
                yield Static("URL（http）", classes="form-label")
                yield Input(placeholder="http://127.0.0.1:8765/mcp", id="mcp-url")
                yield Static("ACL（逗号分隔，留空允许全部只读工具）", classes="form-label")
                yield Input(placeholder="read, forensic.*", id="mcp-acl")
                yield Static("超时秒数", classes="form-label")
                yield Input(value="120", id="mcp-timeout")
                yield Checkbox("启用", value=True, id="mcp-enabled")
            yield Static("", id="mcp-form-hint", classes="modal-hint")
            with Horizontal(classes="modal-actions"):
                yield Button("保存", id="mcp-form-save", variant="primary")
                yield Button("取消", id="mcp-form-cancel")

    def on_mount(self) -> None:
        self.query_one("#mcp-name", Input).focus()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "mcp-form-cancel":
            self.dismiss(None)
            return
        if event.button.id != "mcp-form-save":
            return
        name = self.query_one("#mcp-name", Input).value.strip()
        transport_value = self.query_one("#mcp-transport", Select).value
        transport = str(transport_value) if isinstance(transport_value, str) else self.transport
        command = self.query_one("#mcp-command", Input).value.strip()
        args_text = self.query_one("#mcp-args", Input).value.strip()
        url = self.query_one("#mcp-url", Input).value.strip()
        acl_text = self.query_one("#mcp-acl", Input).value.strip()
        timeout_text = self.query_one("#mcp-timeout", Input).value.strip() or "120"
        enabled = bool(self.query_one("#mcp-enabled", Checkbox).value)
        if not re.fullmatch(r"[A-Za-z0-9_.-]+", name):
            self.query_one("#mcp-form-hint", Static).update("名称只能包含字母、数字、_、. 和 -。")
            return
        if transport == "stdio" and not command:
            self.query_one("#mcp-form-hint", Static).update("stdio 服务需要命令。")
            return
        if transport == "http" and not url.startswith(("http://", "https://")):
            self.query_one("#mcp-form-hint", Static).update("HTTP 服务需要 http(s) URL。")
            return
        try:
            timeout = max(1, int(timeout_text))
        except ValueError:
            self.query_one("#mcp-form-hint", Static).update("超时必须是整数秒。")
            return
        try:
            args = shlex.split(args_text, posix=False) if args_text else []
        except ValueError:
            args = args_text.split()
        args = [part.strip('"') for part in args]
        acl = [part for part in re.split(r"[,\s]+", acl_text) if part]
        server = McpServerConfig(
            name=name,
            transport=transport,  # type: ignore[arg-type]
            command=command if transport == "stdio" else "",
            args=args if transport == "stdio" else [],
            url=url if transport == "http" else "",
            enabled=enabled,
            acl=acl,
            timeout_sec=timeout,
        )
        self.dismiss(server)


class ConfigScreen(ModalScreen[str | None]):
    BINDINGS = [("escape", "dismiss(None)", "取消")]

    def __init__(
        self,
        config: AppConfig,
        *,
        user_path: Path,
        secrets_file: Path | None = None,
        case_dir: Path | None = None,
        home_dir: Path | None = None,
        fake: bool = False,
    ):
        super().__init__()
        self.config = config
        self.user_path = user_path
        self.secrets_file = secrets_file or secrets_path()
        self.case_dir = case_dir
        self.home_dir = home_dir
        self.fake = fake

    def compose(self) -> ComposeResult:
        with Vertical(classes="settings"):
            yield Static("配置", classes="modal-title")
            with VerticalScroll(classes="settings-body"):
                yield Static(self._table(), id="config-table")
                yield Static(
                    "修改配置文件后可用“重新加载”应用；API Key 由 /api 管理，不写入案件目录。",
                    classes="modal-hint",
                )
            with Horizontal(classes="modal-actions"):
                yield Button("重新加载", id="config-reload", variant="primary")
                yield Button("编辑配置文件", id="config-edit")
                yield Button("关闭", id="config-close")

    def _table(self) -> Table:
        provider, model = self.config.model_for("worker")
        table = Table.grid(padding=(0, 1))
        table.add_column(style="#6b7280", no_wrap=True)
        table.add_column(overflow="fold")
        table.add_row("工作目录", str(self.home_dir or Path.cwd()))
        table.add_row("当前案件", str(self.case_dir or "未打开"))
        table.add_row("用户配置", str(self.user_path))
        table.add_row("密钥文件", str(self.secrets_file))
        table.add_row("数据目录", str(self.config.resolved_data_dir()))
        table.add_row("Worker 模型", f"{provider}/{model}")
        table.add_row("Provider 数", str(len(self.config.providers)))
        table.add_row("MCP 服务", str(len(self.config.mcp.servers)))
        table.add_row("离线演示", "是" if self.fake else "否")
        table.add_row("版本", __version__)
        return table

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "config-reload":
            self.dismiss("reload")
        elif event.button.id == "config-edit":
            self.dismiss("edit")
        else:
            self.dismiss(None)


class DoctorScreen(ModalScreen[None]):
    BINDINGS = [("escape", "dismiss(None)", "关闭")]

    def __init__(self, config: AppConfig | None = None, *, case_dir: Path | None = None):
        super().__init__()
        self.config = config
        self.case_dir = case_dir
        self.rows: list[Diagnostic] = []

    def compose(self) -> ComposeResult:
        with Vertical(classes="settings doctor"):
            yield Static("环境检查", classes="modal-title")
            yield VerticalScroll(Static(self._table(), id="doctor-table"), classes="settings-body")
            with Horizontal(classes="modal-actions"):
                yield Button("关闭", id="doctor-close", variant="primary")

    def _table(self) -> Table:
        self.rows = collect_diagnostics(self.config, case_dir=self.case_dir, tty=True)
        table = Table(show_header=True, header_style="bold", expand=True)
        table.add_column("状态", width=4)
        table.add_column("项目", no_wrap=True)
        table.add_column("详情", overflow="fold")
        for row in self.rows:
            style = {"✓": "#34d399", "✗": "#f87171", "⚠": "#fbbf24"}.get(row.status, "#e5e7eb")
            table.add_row(Text(row.status, style=f"bold {style}"), row.name, row.detail)
        return table

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "doctor-close":
            self.dismiss(None)
