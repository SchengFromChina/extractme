"""Opencode-style home screen, slash commands and the case picker."""

from __future__ import annotations

import shlex
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from rich.text import Text
from textual import events
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.message import Message
from textual.screen import ModalScreen
from textual.widgets import Button, Input, OptionList, Static
from textual.widgets.option_list import Option

from ..case import CasePaths, list_cases


@dataclass(frozen=True, slots=True)
class CommandSpec:
    name: str
    usage: str
    description: str


HOME_COMMANDS: tuple[CommandSpec, ...] = (
    CommandSpec("case", "/case [路径|编号]", "打开案件或浏览案件列表"),
    CommandSpec("new", "/new [CASE-YYYY-NNN]", "在当前目录新建案件"),
    CommandSpec("dir", "/dir [路径]", "切换工作目录"),
    CommandSpec("mcp", "/mcp", "配置 MCP 服务（stdio / HTTP）"),
    CommandSpec("api", "/api [provider]", "设置 API Key、Base URL 与 Provider"),
    CommandSpec("model", "/model", "查看和切换 Planner/Worker/Reviewer/Reporter 模型"),
    CommandSpec("config", "/config", "查看配置路径与当前设置"),
    CommandSpec("doctor", "/doctor", "检查 Python、工具链、Key 与终端环境"),
    CommandSpec("init", "/init", "初始化工作目录和用户配置"),
    CommandSpec("fake", "/fake", "切换离线演示（无需 API Key）"),
    CommandSpec("audit", "/audit", "校验当前案件审计哈希链"),
    CommandSpec("report", "/report", "为当前案件生成报告"),
    CommandSpec("clear", "/clear", "清空输入框"),
    CommandSpec("help", "/help", "查看快捷键和命令"),
    CommandSpec("quit", "/quit", "退出 ExtractMe"),
)


def parse_slash(text: str) -> tuple[str, list[str]]:
    """Parse ``/name arg...`` into a command name and shell-like arguments."""
    raw = text.strip().lstrip("/")
    if not raw:
        return "", []
    try:
        parts = shlex.split(raw, posix=False)
    except ValueError:
        parts = raw.split()
    if not parts:
        return "", []
    name = parts[0].lower()
    args = [part.strip('"') for part in parts[1:]]
    return name, args


# 5-row block font. Each glyph is five strings of width five.
_GLYPHS_5 = {
    "E": ("█████", "█    ", "████ ", "█    ", "█████"),
    "X": ("█   █", " █ █ ", "  █  ", " █ █ ", "█   █"),
    "T": ("█████", "  █  ", "  █  ", "  █  ", "  █  "),
    "R": ("████ ", "█   █", "████ ", "█  █ ", "█   █"),
    "A": (" ███ ", "█   █", "█████", "█   █", "█   █"),
    "C": (" ████", "█    ", "█    ", "█    ", " ████"),
    "M": ("█   █", "██ ██", "█ █ █", "█   █", "█   █"),
}
_GLYPHS_3 = {
    "E": ("███", "██ ", "███"),
    "X": ("█ █", " █ ", "█ █"),
    "T": ("███", " █ ", " █ "),
    "R": ("██ ", "██ ", "█ █"),
    "A": (" █ ", "█ █", "███"),
    "C": ("███", "█  ", "███"),
    "M": ("█ █", "███", "█ █"),
}


def render_logo(*, compact: bool = False) -> Text:
    """Render the ``EXTRACTME`` wordmark as block glyphs."""
    glyphs = _GLYPHS_3 if compact else _GLYPHS_5
    height = 3 if compact else 5
    word = "EXTRACTME"
    rows: list[Text] = []
    for line in range(height):
        row = Text()
        for index, char in enumerate(word):
            if index:
                row.append(" ")
            style = "bold #f8fafc" if index >= 7 else "bold #6b7280"
            row.append(glyphs[char][line], style=style)
        rows.append(row)
    out = Text()
    for index, row in enumerate(rows):
        if index:
            out.append("\n")
        out.append(row)
    return out


class HomeInput(Input):
    """Input with priority bindings so slash navigation works while typing."""

    BINDINGS = [
        Binding("up", "navigate(-1)", "上一条命令", show=False, priority=True),
        Binding("down", "navigate(1)", "下一条命令", show=False, priority=True),
        Binding("tab", "complete", "补全命令", show=False, priority=True),
        Binding("escape", "dismiss_suggest", "收起命令", show=False, priority=True),
    ]

    class Navigate(Message):
        def __init__(self, delta: int):
            super().__init__()
            self.delta = delta

    class Complete(Message):
        pass

    class DismissSuggest(Message):
        pass

    def action_navigate(self, delta: str) -> None:
        self.post_message(self.Navigate(int(delta)))

    def action_complete(self) -> None:
        self.post_message(self.Complete())

    def action_dismiss_suggest(self) -> None:
        self.post_message(self.DismissSuggest())


class HomeView(Vertical):
    """The landing screen shown by ``extractme`` with no case open."""

    class Submitted(Message):
        def __init__(self, text: str):
            super().__init__()
            self.text = text

    class Command(Message):
        def __init__(self, name: str, args: list[str]):
            super().__init__()
            self.name = name
            self.args = args

    class OpenCase(Message):
        pass

    class NewCase(Message):
        pass

    def __init__(self, *args: Any, **kwargs: Any):
        super().__init__(*args, **kwargs)
        self._status_values: dict[str, Any] | None = None

    def compose(self) -> ComposeResult:
        with Vertical(id="home-body"):
            yield Static("", id="home-logo")
            yield Static("电子取证智能体 · 可审计 · 可回退", id="home-subtitle")
            with Vertical(id="home-prompt"):
                yield HomeInput(
                    placeholder='询问任何取证问题… 例如 "分析这块磁盘的入侵痕迹，定位 C2 并生成时间线"',
                    id="home-input",
                )
                yield Static("", id="home-build")
            yield OptionList(id="home-suggestions")
            with Horizontal(id="home-quick-actions"):
                yield Button("打开案件", id="home-open", classes="home-action")
                yield Button("新建案件", id="home-new", classes="home-action")
        with Horizontal(id="home-footer"):
            yield Static("", id="home-cwd")
            yield Static("", id="home-keys")

    def on_mount(self) -> None:
        self._render_logo(self.size.width)
        self._hide_suggestions()
        self.query_one("#home-input", HomeInput).focus()

    def on_resize(self, event: events.Resize) -> None:
        self._render_logo(event.size.width)
        self._render_status(event.size.width)
        try:
            value = self.query_one("#home-input", HomeInput).value
            if value.startswith("/") and " " not in value:
                self._update_suggestions(value)
        except Exception:
            pass

    def _render_logo(self, width: int) -> None:
        try:
            logo = self.query_one("#home-logo", Static)
        except Exception:
            return
        logo.update(render_logo(compact=width < 68))

    def set_status(
        self,
        *,
        version: str,
        provider: str,
        model: str,
        cwd: Path,
        fake: bool,
        case: str | None = None,
        warning: str = "",
    ) -> None:
        self._status_values = {
            "version": version,
            "provider": provider,
            "model": model,
            "cwd": cwd,
            "fake": fake,
            "case": case,
            "warning": warning,
        }
        self._render_status(self.size.width)

    def _render_status(self, width: int) -> None:
        if not self._status_values:
            return
        values = self._status_values
        fake = bool(values["fake"])
        mode = "离线演示" if fake else "真实模型"
        build = Text()
        build.append("Build ", style="bold #7aa2f7")
        build.append(f"v{values['version']}", style="#e5e7eb")
        build.append("  ·  ", style="#4b5563")
        build.append(f"{values['provider']}/{values['model']}", style="#c4b5fd")
        build.append("  ·  ", style="#4b5563")
        build.append(mode, style="#fbbf24" if fake else "#34d399")
        if values.get("warning"):
            build.append(f"  ·  {values['warning']}", style="bold #f87171")
        if values.get("case"):
            build.append(f"  ·  {values['case']}", style="#93c5fd")
        try:
            self.query_one("#home-build", Static).update(build)
            self.query_one("#home-cwd", Static).update(Text(str(values["cwd"]), style="#6b7280"))
            keys = Text()
            if width < 50:
                keys.append("ctrl+p", style="bold #e5e7eb")
                keys.append(" commands", style="#6b7280")
            else:
                keys.append("shift+tab", style="bold #e5e7eb")
                keys.append(" agents   ", style="#6b7280")
                keys.append("ctrl+p", style="bold #e5e7eb")
                keys.append(" commands", style="#6b7280")
            if width >= 88:
                keys.append("   ", style="#6b7280")
                keys.append("/", style="bold #7aa2f7")
                keys.append(" 命令   ", style="#6b7280")
                keys.append("?", style="bold #e5e7eb")
                keys.append(" 帮助", style="#6b7280")
            self.query_one("#home-keys", Static).update(keys)
        except Exception:
            pass

    # ---------------------------------------------------------- suggestions
    def _hide_suggestions(self) -> None:
        try:
            suggestions = self.query_one("#home-suggestions", OptionList)
            suggestions.display = False
            suggestions.clear_options()
        except Exception:
            pass
        try:
            self.query_one("#home-quick-actions").display = True
        except Exception:
            pass

    def _visible_suggestions(self) -> bool:
        try:
            return bool(self.query_one("#home-suggestions", OptionList).display)
        except Exception:
            return False

    def _update_suggestions(self, text: str) -> None:
        if not text.startswith("/") or " " in text:
            self._hide_suggestions()
            return
        query = text[1:].lower()
        matches = [
            command
            for command in HOME_COMMANDS
            if not query or command.name.startswith(query) or query in command.description.lower()
        ]
        suggestions = self.query_one("#home-suggestions", OptionList)
        suggestions.clear_options()
        if not matches:
            self._hide_suggestions()
            return
        for command in matches:
            label = Text()
            label.append(command.usage, style="bold #7aa2f7")
            label.append(f"  {command.description}", style="#6b7280")
            suggestions.add_option(Option(label, id=command.name))
        suggestions.styles.max_height = max(3, min(9, self.size.height - 10))
        suggestions.display = True
        suggestions.highlighted = 0
        try:
            self.query_one("#home-quick-actions").display = False
        except Exception:
            pass

    def _move_suggestion(self, delta: int) -> None:
        if not self._visible_suggestions():
            return
        suggestions = self.query_one("#home-suggestions", OptionList)
        count = suggestions.option_count
        if not count:
            return
        current = suggestions.highlighted if suggestions.highlighted is not None else 0
        suggestions.highlighted = (current + delta) % count

    def _complete_suggestion(self) -> None:
        if not self._visible_suggestions():
            return
        suggestions = self.query_one("#home-suggestions", OptionList)
        if suggestions.highlighted is None or suggestions.highlighted >= suggestions.option_count:
            return
        option = suggestions.get_option_at_index(suggestions.highlighted)
        if option.id:
            input_widget = self.query_one("#home-input", HomeInput)
            input_widget.value = f"/{option.id} "
            input_widget.cursor_position = len(input_widget.value)
            input_widget.focus()
            self._hide_suggestions()

    def _dismiss_suggestions_or_clear(self) -> None:
        if self._visible_suggestions():
            self._hide_suggestions()
            return
        input_widget = self.query_one("#home-input", HomeInput)
        if input_widget.value:
            input_widget.value = ""

    def _submit(self) -> None:
        input_widget = self.query_one("#home-input", HomeInput)
        text = input_widget.value.strip()
        if not text:
            return
        self._hide_suggestions()
        if text == "?":
            input_widget.value = ""
            self.post_message(self.Command("help", []))
            return
        if text.startswith("/"):
            if " " not in text and self._visible_suggestions():
                suggestions = self.query_one("#home-suggestions", OptionList)
                if suggestions.highlighted is not None and suggestions.highlighted < suggestions.option_count:
                    option = suggestions.get_option_at_index(suggestions.highlighted)
                    if option.id:
                        input_widget.value = ""
                        self.post_message(self.Command(option.id, []))
                        return
            input_widget.value = ""
            name, args = parse_slash(text)
            if name:
                self.post_message(self.Command(name, args))
            return
        self.post_message(self.Submitted(text))

    # --------------------------------------------------------------- events
    def on_input_changed(self, event: Input.Changed) -> None:
        if event.input.id == "home-input":
            self._update_suggestions(event.value)

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id == "home-input":
            self._submit()

    def on_home_input_navigate(self, message: HomeInput.Navigate) -> None:
        self._move_suggestion(message.delta)
        message.stop()

    def on_home_input_complete(self, message: HomeInput.Complete) -> None:
        self._complete_suggestion()
        message.stop()

    def on_home_input_dismiss_suggest(self, message: HomeInput.DismissSuggest) -> None:
        self._dismiss_suggestions_or_clear()
        message.stop()

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        if event.option_list.id == "home-suggestions" and event.option.id:
            name = event.option.id
            self.query_one("#home-input", HomeInput).value = ""
            self._hide_suggestions()
            self.post_message(self.Command(name, []))
            self.focus_input()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "home-open":
            self.post_message(self.OpenCase())
        elif event.button.id == "home-new":
            self.post_message(self.NewCase())

    def focus_input(self) -> None:
        self.query_one("#home-input", HomeInput).focus()


class CasePickerScreen(ModalScreen[str | None]):
    """Pick a case from ``base`` or from recent case roots."""

    BINDINGS = [("escape", "dismiss(None)", "取消")]

    def __init__(self, base: Path, *, recent: list[str] | None = None):
        super().__init__()
        self.base = Path(base)
        self.recent = list(recent or [])
        self._paths: list[CasePaths] = []

    def compose(self) -> ComposeResult:
        with Vertical(classes="case-picker"):
            yield Static("打开案件", classes="modal-title")
            yield Input(placeholder="搜索案件编号、名称或路径…", id="case-search")
            yield OptionList(id="case-options")
            yield Static("", id="case-hint", classes="modal-hint")
            with Horizontal(classes="modal-actions"):
                yield Button("打开", id="case-open", variant="primary")
                yield Button("新建案件", id="case-new")
                yield Button("取消", id="case-cancel")

    def on_mount(self) -> None:
        self._reload("")
        self.query_one("#case-search", Input).focus()

    def _all_paths(self) -> list[CasePaths]:
        found: dict[Path, CasePaths] = {}
        for paths in list_cases(self.base):
            found[paths.root] = paths
        for raw in self.recent:
            root = Path(raw).expanduser()
            if root.is_dir() and (root / "case.toml").exists():
                found[root.resolve()] = CasePaths(root.resolve())
        return sorted(found.values(), key=lambda item: item.root.name, reverse=True)

    def _reload(self, query: str) -> None:
        self._paths = self._all_paths()
        query = query.strip().lower()
        options = self.query_one("#case-options", OptionList)
        options.clear_options()
        shown = 0
        for paths in self._paths:
            label = paths.root.name
            try:
                from ..config.loader import load_case

                meta = load_case(paths.root)[0].case
                label = f"{meta.id}  {meta.name or ''}".strip()
            except Exception:
                pass
            haystack = f"{label} {paths.root}".lower()
            if query and query not in haystack:
                continue
            option = Text()
            option.append(label, style="bold #e5e7eb")
            option.append(f"  {paths.root}", style="#6b7280")
            options.add_option(Option(option, id=str(paths.root)))
            shown += 1
        if shown:
            options.highlighted = 0
            self.query_one("#case-hint", Static).update(f"共 {shown} 个案件 · 回车打开")
        else:
            self.query_one("#case-hint", Static).update(
                f"在 {self.base} 没有找到案件；可以新建，或先切换工作目录。"
            )

    def on_input_changed(self, event: Input.Changed) -> None:
        if event.input.id == "case-search":
            self._reload(event.value)

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id != "case-search":
            return
        options = self.query_one("#case-options", OptionList)
        if options.highlighted is not None and options.option_count:
            self.dismiss(str(options.get_option_at_index(options.highlighted).id))
            return
        raw = event.value.strip()
        if raw:
            candidate = Path(raw).expanduser()
            if candidate.is_file():
                candidate = candidate.parent
            if candidate.is_dir():
                self.dismiss(str(candidate.resolve()))

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        if event.option.id:
            self.dismiss(event.option.id)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "case-open":
            options = self.query_one("#case-options", OptionList)
            if options.highlighted is not None and options.option_count:
                self.dismiss(str(options.get_option_at_index(options.highlighted).id))
        elif event.button.id == "case-new":
            self.dismiss("__new__")
        else:
            self.dismiss(None)
