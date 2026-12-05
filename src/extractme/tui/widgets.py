"""TUI panels and modal screens (DESIGN.md §3.1, §3.5)."""

from __future__ import annotations

from collections import deque
from typing import Any

from rich.table import Table
from rich.text import Text
from textual import events
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical
from textual.message import Message
from textual.screen import ModalScreen
from textual.widget import Widget
from textual.widgets import Button, Input, OptionList, RichLog, Static, TabbedContent, TabPane
from textual.widgets.option_list import Option

from ..orchestration.tree import TreeNode
from ..workspace.service import WorkspaceService

EVENT_LABEL = {
    "tool.start": "工具",
    "tool.end": "工具",
    "file.write": "文件",
    "file.read": "文件",
    "file.conflict": "冲突",
    "file.external": "外部",
    "node.state": "分支",
    "node.created": "分支",
    "branch.pruned": "分支",
    "review.applied": "审查",
    "review.invalid": "审查",
    "agent.start": "Agent",
    "agent.finish": "Agent",
    "run.start": "运行",
    "run.finish": "运行",
    "report.ready": "报告",
    "report.rendered": "报告",
}


class HeaderBar(Static):
    def __init__(self, id: str | None = None):
        super().__init__("", id=id)

    def update_view(
        self,
        case_id: str,
        case_name: str,
        model: str,
        tokens: int,
        usd: float,
        branch: str,
        running: bool,
        warning: str = "",
    ) -> None:
        from ..ids import utcnow_iso

        text = Text()
        text.append(" ExtractMe ", style="bold white on #0f5c8c")
        text.append(f" {case_id} ", style="bold")
        if case_name and case_name != case_id:
            text.append(f"{case_name}  ", style="grey70")
        text.append(f"模型 {model}  ", style="cyan")
        text.append(f"tokens {tokens}  ", style="grey70")
        text.append(f"${usd:.4f}  ", style="grey70")
        text.append(f"分支 {branch or '-'}  ", style="green")
        text.append("● 运行中 " if running else "○ 空闲 ", style="bold yellow" if running else "grey58")
        text.append(utcnow_iso()[11:19] + " UTC", style="grey50")
        if warning:
            text.append("  ⚠ " + warning, style="bold red")
        self.update(text)


class StatusBar(Static):
    def __init__(self, id: str | None = None):
        super().__init__("", id=id)

    def update_view(self, pending: int, running: int, conflicts: int, mouse: bool, compact: bool) -> None:
        text = Text()
        text.append(" ↑↓←→ 选择  Enter 详情  a 加分支  x 中断  X 回退  p 暂停  f 聚焦  h 剪枝显示  P 进程树  / 命令  s 报告  q 退出 ", style="grey70")
        text.append(f"│ 队列 {pending} 运行 {running} ", style="cyan")
        text.append(f"│ 冲突 {conflicts} ", style="red" if conflicts else "grey58")
        text.append(f"│ 鼠标 {'开' if mouse else '关'} ", style="grey58")
        text.append(f"│ {'紧凑' if compact else '详细'}", style="grey58")
        self.update(text)


class Splitter(Widget):
    class Moved(Message):
        def __init__(self, dx: int, dy: int):
            super().__init__()
            self.dx = dx
            self.dy = dy

    def __init__(self, orientation: str = "vertical", id: str | None = None):
        super().__init__(id=id)
        self.orientation = orientation
        self._drag: tuple[int, int] | None = None

    def render(self) -> Text:
        return Text(" " * max(1, self.size.width))

    def on_mouse_down(self, event: events.MouseDown) -> None:
        if event.button == 1:
            self._drag = (int(event.screen_x), int(event.screen_y))
            self.capture_mouse()

    def on_mouse_move(self, event: events.MouseMove) -> None:
        if self._drag is None:
            return
        x, y = int(event.screen_x), int(event.screen_y)
        dx = x - self._drag[0]
        dy = y - self._drag[1]
        self._drag = (x, y)
        if self.orientation == "vertical" and dx:
            self.post_message(self.Moved(dx, 0))
        elif self.orientation == "horizontal" and dy:
            self.post_message(self.Moved(0, dy))

    def on_mouse_up(self, event: events.MouseUp) -> None:
        self._drag = None
        self.release_mouse()


class EventPane(Vertical):
    FILTERS = [
        ("all", "全部"),
        ("tool", "工具"),
        ("file", "文件"),
        ("branch", "分支"),
        ("error", "错误"),
    ]

    def __init__(self, id: str | None = None):
        super().__init__(id=id)
        self.filter = "all"
        self.search = ""
        self.events: deque[Any] = deque(maxlen=1000)

    def compose(self) -> ComposeResult:
        with Horizontal(id="event-filter"):
            for key, label in self.FILTERS:
                yield Button(label, id=f"filter-{key}", classes="filter-button")
        yield RichLog(id="event-log", max_lines=2000, wrap=True, markup=False, highlight=False)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id and event.button.id.startswith("filter-"):
            self.filter = event.button.id.removeprefix("filter-")
            self.rebuild()

    def _matches(self, event: Any) -> bool:
        if self.search and self.search.lower() not in str(event.payload).lower() and self.search.lower() not in event.type.lower():
            return False
        if self.filter == "all":
            return True
        if self.filter == "error":
            payload = getattr(event, "payload", {}) or {}
            return (
                event.level == "error"
                or "error" in event.type
                or "failed" in event.type
                or payload.get("state") == "failed"
                or (event.type == "tool.end" and payload.get("ok") is False)
            )
        if self.filter == "tool":
            return event.type.startswith("tool.")
        if self.filter == "file":
            return event.type.startswith("file.")
        if self.filter == "branch":
            return event.type.startswith(("node.", "branch.", "review.", "tree."))
        return True

    def append_event(self, event: Any) -> None:
        self.events.append(event)
        if self._matches(event):
            self._write(event)

    def _write(self, event: Any) -> None:
        log = self.query_one("#event-log", RichLog)
        label = EVENT_LABEL.get(event.type, event.type)
        style = {
            "error": "bold red",
            "warning": "yellow",
            "info": "grey70",
        }.get(event.level, "grey70")
        text = Text()
        text.append(event.ts[11:19], style="grey50")
        text.append(f" [{label}] ", style=style)
        text.append(event.type, style="cyan")
        payload = event.payload or {}
        if event.type.startswith("tool."):
            detail = f" {payload.get('tool', '')} {payload.get('duration_ms', '')}ms"
            if payload.get("error"):
                detail += f" {payload['error']}"
        elif event.type.startswith("file."):
            detail = f" {payload.get('path', '')} v{payload.get('version', '?')} {payload.get('branch', '')}"
        elif event.type.startswith(("node.", "branch.")):
            detail = f" {payload.get('node_id') or payload.get('node', '')} {payload.get('state') or payload.get('reason', '')}"
        elif event.type.startswith("review."):
            detail = f" {payload.get('review_id', '')} {payload.get('summary', '')}"
        else:
            detail = " " + str(payload)[:160]
        text.append(detail, style=style)
        log.write(text)

    def rebuild(self) -> None:
        log = self.query_one("#event-log", RichLog)
        log.clear()
        for event in list(self.events)[-500:]:
            if self._matches(event):
                self._write(event)

    def set_search(self, value: str) -> None:
        self.search = value
        self.rebuild()

    def clear_view(self) -> None:
        self.query_one("#event-log", RichLog).clear()


class Inspector(Vertical):
    TABS = [
        ("overview", "概览"),
        ("tools", "工具"),
        ("files", "文件"),
        ("leases", "租约"),
        ("scores", "评分"),
        ("logs", "日志"),
    ]

    def __init__(self, id: str | None = None):
        super().__init__(id=id)
        self.node_id: str | None = None
        self.orchestrator: Any = None
        self.events: list[Any] = []

    def compose(self) -> ComposeResult:
        with TabbedContent(initial="tab-overview"):
            for tab_id, title in self.TABS:
                with TabPane(title, id=f"tab-{tab_id}"):
                    yield Static("", id=f"inspect-{tab_id}")

    def set_context(self, orchestrator: Any, events: list[Any]) -> None:
        self.orchestrator = orchestrator
        self.events = events

    def show(self, node_id: str | None) -> None:
        self.node_id = node_id
        self.update_view()

    def update_view(self) -> None:
        if self.orchestrator is None or self.node_id is None:
            self._set("overview", Text("未选择节点。", style="grey58"))
            return
        tree = self.orchestrator.tree
        node = tree.nodes.get(self.node_id)
        if node is None:
            self._set("overview", Text("节点不存在。", style="grey58"))
            return
        self._set("overview", self._overview(node))
        self._set("tools", self._tools(node))
        self._set("files", self._files(node))
        self._set("leases", self._leases(node))
        self._set("scores", self._scores(node))
        self._set("logs", self._logs(node))

    def _set(self, tab: str, renderable: Any) -> None:
        try:
            self.query_one(f"#inspect-{tab}", Static).update(renderable)
        except Exception:
            pass

    def _overview(self, node: TreeNode) -> Table:
        table = Table.grid(padding=(0, 1))
        table.add_column(style="grey58", no_wrap=True)
        table.add_column(overflow="fold")
        table.add_row("节点", Text(f"{node.id} · {node.title}", style="bold"))
        table.add_row("状态", Text(node.state, style="cyan"))
        table.add_row("分支", Text(node.branch))
        table.add_row("动作", Text(node.action or "-"))
        table.add_row("目标", Text(node.goal or "-"))
        table.add_row("验收", Text(node.acceptance or "-"))
        table.add_row("假设", Text(node.hypothesis or "-"))
        table.add_row("检查点", Text(node.checkpoint or "-"))
        table.add_row("预算", Text(f"{node.spent_tokens}/{node.budget_tokens} tokens · ${node.usd:.6f}"))
        table.add_row("评分", Text(f"{node.score:.3f}" if node.score is not None else "-", style="green"))
        if node.error:
            table.add_row("错误", Text(node.error, style="red"))
        if node.final_text:
            table.add_row("结论", Text(node.final_text[:2000]))
        if node.artifacts:
            table.add_row("产物", Text("\n".join(str(a.get("path")) for a in node.artifacts[:8])))
        return table

    def _tools(self, node: TreeNode) -> Table:
        table = Table(show_header=True, header_style="bold")
        table.add_column("时间", width=8)
        table.add_column("工具")
        table.add_column("结果")
        table.add_column("耗时", justify="right")
        rows = [
            e for e in self.events
            if e.type in {"tool.start", "tool.end"} and e.payload.get("branch") == node.branch
        ][-30:]
        for event in rows:
            if event.type == "tool.end":
                table.add_row(
                    event.ts[11:19],
                    event.payload.get("tool", ""),
                    "✓" if event.payload.get("ok") else "✗",
                    f"{event.payload.get('duration_ms', 0)}ms",
                )
            else:
                table.add_row(event.ts[11:19], event.payload.get("tool", ""), "…", "")
        if not rows:
            table.add_row("-", "暂无工具调用", "", "")
        return table

    def _files(self, node: TreeNode) -> Table:
        ws: WorkspaceService = self.orchestrator.workspace
        table = Table(show_header=True, header_style="bold")
        table.add_column("路径")
        table.add_column("版本", justify="right")
        table.add_column("所有者")
        table.add_column("租约")
        seen = set()
        for row in ws.registry.all_files():
            if row["owner_branch"] not in {node.branch, "external"} and row["path"] not in seen:
                continue
            lease = ws.registry.active_lease(row["path"])
            table.add_row(
                row["path"],
                str(row["version"]),
                row["owner_branch"] or "-",
                lease["branch"] if lease else "-",
            )
            seen.add(row["path"])
        if not seen:
            table.add_row("-", "该分支尚无文件写入", "-", "-")
        return table

    def _leases(self, node: TreeNode) -> Table:
        ws: WorkspaceService = self.orchestrator.workspace
        table = Table(show_header=True, header_style="bold")
        table.add_column("资源")
        table.add_column("持有者")
        table.add_column("到期")
        for row in ws.registry.leases():
            table.add_row(row["path"], row["branch"], row["expires_at"][11:19])
        for row in ws.registry.resources():
            table.add_row(row["name"], row["branch"], "resource")
        for row in ws.registry.procs():
            table.add_row(f"pid:{row['pid']}", row["branch"], (row["argv"] or "")[:60])
        return table

    def _scores(self, node: TreeNode) -> Table:
        table = Table(show_header=True, header_style="bold")
        table.add_column("维度")
        table.add_column("值", justify="right")
        for key, value in (node.scores or {}).items():
            table.add_row(key, f"{value:.3f}")
        if node.score is not None:
            table.add_row("overall", f"{node.score:.3f}")
        siblings = self.orchestrator.tree.sibling_scores(node.id)
        for sibling, score in siblings.items():
            table.add_row(f"兄弟 {sibling}", f"{score:.3f}" if score is not None else "-")
        if not node.scores and node.score is None and not siblings:
            table.add_row("-", "暂无评分")
        return table

    def _logs(self, node: TreeNode) -> Text:
        lines = []
        for event in self.events[-200:]:
            payload = event.payload or {}
            if payload.get("node_id") == node.id or payload.get("branch") == node.branch:
                lines.append(f"{event.ts[11:19]} [{event.type}] {str(payload)[:300]}")
        return Text("\n".join(lines[-80:]) or "暂无事件。", style="grey70")


class ConfirmScreen(ModalScreen[bool]):
    BINDINGS = [("escape", "dismiss(False)", "取消"), ("enter", "dismiss(True)", "确认")]

    def __init__(self, title: str, message: str):
        super().__init__()
        self.heading = title
        self.message = message

    def compose(self) -> ComposeResult:
        with Vertical(classes="modal"):
            yield Static(self.heading, classes="modal-title")
            yield Static(self.message, classes="modal-body")
            with Horizontal(classes="modal-actions"):
                yield Button("确认", id="confirm-yes", variant="error")
                yield Button("取消", id="confirm-no")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        self.dismiss(event.button.id == "confirm-yes")


class PromptScreen(ModalScreen[str | None]):
    BINDINGS = [("escape", "dismiss(None)", "取消")]

    def __init__(self, title: str, placeholder: str = "", value: str = "", *, password: bool = False):
        super().__init__()
        self.heading = title
        self.placeholder = placeholder
        self.value = value
        self.password = password

    def compose(self) -> ComposeResult:
        with Vertical(classes="modal"):
            yield Static(self.heading, classes="modal-title")
            yield Input(value=self.value, placeholder=self.placeholder, password=self.password, id="prompt-input")
            with Horizontal(classes="modal-actions"):
                yield Button("确定", id="prompt-ok", variant="primary")
                yield Button("取消", id="prompt-cancel")

    def on_mount(self) -> None:
        self.query_one("#prompt-input", Input).focus()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        self.dismiss(event.value.strip() or None)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "prompt-ok":
            self.dismiss(self.query_one("#prompt-input", Input).value.strip() or None)
        else:
            self.dismiss(None)


class ContextMenu(ModalScreen[str | None]):
    BINDINGS = [("escape", "dismiss(None)", "取消")]

    OPTIONS = [
        ("details", "查看详情"),
        ("pause", "暂停/继续"),
        ("cancel", "中断"),
        ("rollback", "回退到此检查点"),
        ("add", "在此加分支"),
        ("prune", "剪枝此子树"),
        ("copy", "复制节点 ID"),
        ("focus", "聚焦"),
    ]

    def __init__(self, node_id: str):
        super().__init__()
        self.node_id = node_id

    def compose(self) -> ComposeResult:
        with Vertical(classes="context-menu"):
            yield Static(f"节点 {self.node_id}", classes="modal-title")
            options = OptionList(*[Option(label, id=key) for key, label in self.OPTIONS], id="context-options")
            yield options

    def on_mount(self) -> None:
        self.query_one("#context-options", OptionList).focus()

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        self.dismiss(event.option.id)


class CommandPalette(ModalScreen[str | None]):
    BINDINGS = [("escape", "dismiss(None)", "取消")]

    PALETTE_COMMANDS = [
        ("run", "运行分析目标"),
        ("review", "审查当前节点"),
        ("pause", "暂停/继续分支"),
        ("cancel", "中断分支"),
        ("rollback", "回退到检查点"),
        ("add", "在选中节点加分支"),
        ("prune", "剪枝选中子树"),
        ("focus", "聚焦节点"),
        ("pruned", "切换剪枝节点显示"),
        ("process", "切换 Agent/OS 进程树"),
        ("report", "生成报告"),
        ("search", "搜索事件"),
        ("clear", "清空事件视图"),
        ("help", "快捷键帮助"),
        ("quit", "退出"),
        ("home:case", "打开案件"),
        ("home:new", "新建案件"),
        ("home:mcp", "MCP 服务配置"),
        ("home:api", "API Key 与 Provider"),
        ("home:model", "Agents 与模型"),
        ("home:config", "配置与路径"),
        ("home:doctor", "环境检查"),
        ("home:audit", "校验审计链"),
    ]

    HOME_COMMANDS = [
        ("home:case", "打开案件"),
        ("home:new", "新建案件"),
        ("home:dir", "切换工作目录"),
        ("home:mcp", "MCP 服务配置"),
        ("home:api", "API Key 与 Provider"),
        ("home:model", "Agents 与模型"),
        ("home:config", "配置与路径"),
        ("home:doctor", "环境检查"),
        ("home:init", "初始化工作目录"),
        ("home:fake", "切换离线演示"),
        ("home:audit", "校验审计链"),
        ("home:report", "生成报告"),
        ("home:help", "快捷键与命令"),
        ("home:quit", "退出"),
    ]

    def __init__(self, commands: list[tuple[str, str]] | None = None):
        super().__init__()
        self.commands = list(commands or self.PALETTE_COMMANDS)

    def compose(self) -> ComposeResult:
        with Vertical(classes="palette"):
            yield Input(placeholder="输入命令…", id="palette-input")
            yield OptionList(id="palette-options")

    def on_mount(self) -> None:
        self._filter("")
        self.query_one("#palette-input", Input).focus()

    def _filter(self, query: str) -> None:
        options = self.query_one("#palette-options", OptionList)
        options.clear_options()
        for key, label in self.commands:
            if not query or query.lower() in label.lower() or query.lower() in key:
                options.add_option(Option(label, id=key))
        if options.option_count:
            options.highlighted = 0

    def on_input_changed(self, event: Input.Changed) -> None:
        self._filter(event.value)

    def on_input_submitted(self, event: Input.Submitted) -> None:
        options = self.query_one("#palette-options", OptionList)
        if options.highlighted is not None and options.highlighted < options.option_count:
            self.dismiss(options.get_option_at_index(options.highlighted).id)
        else:
            self.dismiss(None)

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        self.dismiss(event.option.id)


class HelpScreen(ModalScreen[None]):
    BINDINGS = [("escape", "dismiss(None)", "关闭"), ("q", "dismiss(None)", "关闭")]

    def __init__(self, *, home: bool = False):
        super().__init__()
        self.home = home

    def compose(self) -> ComposeResult:
        body = (
            "直接输入目标：自动打开最近案件，或新建案件并开始分析\n"
            "输入 / 查看命令补全；↑↓ 选择命令；Tab 补全；Enter 执行\n"
            "Ctrl+P 命令面板   Shift+Tab Agents 与模型   Esc 清空/收起\n\n"
            "常用命令：\n"
            "  /case 打开案件    /new 新建案件    /dir 切换工作目录\n"
            "  /mcp MCP 配置     /api API Key     /model 角色模型\n"
            "  /config 配置路径  /doctor 环境检查 /fake 离线演示\n"
            "  /audit 审计校验   /report 生成报告 /help 帮助    /quit 退出\n\n"
            "提示：未配置 API Key 时，先用 /api 设置，或输入 /fake 离线体验。"
        ) if self.home else (
            "↑↓←→ 移动选择   Enter 详情   Tab 面板切换\n"
            "a 加分支   p 暂停/继续   x 中断   X 回退\n"
            "f 聚焦 / Esc 返回   h 剪枝节点显示   P Agent/OS 进程树\n"
            "Ctrl+滚轮 紧凑/详细   Shift+滚轮 横向滚动\n"
            "/ 或 Ctrl+P 命令面板   Ctrl+F 搜索   Ctrl+L 清屏\n"
            "Shift+Tab Agents 与模型   s 生成报告   r 运行目标   q 退出\n\n"
            "鼠标：单击选择，双击 Focus，右键菜单，拖拽空白平移，拖拽节点到另一父节点重挂。"
        )
        with Vertical(classes="modal help"):
            yield Static("ExtractMe 首页" if self.home else "ExtractMe 快捷键", classes="modal-title")
            yield Static(body, classes="modal-body")
            yield Button("关闭", id="help-close", variant="primary")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        self.dismiss(None)
