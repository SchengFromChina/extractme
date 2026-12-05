"""ExtractMe Textual application (DESIGN.md §3)."""

from __future__ import annotations

import asyncio
import os
import shlex
import subprocess
import sys
from collections import deque
from pathlib import Path
from typing import Any

from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal
from textual.geometry import Offset
from textual.screen import Screen
from textual.widget import Widget
from textual.widgets import Input

from .. import __version__
from ..case import CASE_ID_RE, create_case, list_cases, next_case_id
from ..config.loader import init_user_config, load_config, user_config_path, write_config
from ..config.schema import AppConfig
from ..config.secrets import resolve_api_key, secrets_path
from ..mcp.manager import McpManager
from ..orchestration.orchestrator import Orchestrator, RunResult
from ..orchestration.tree_ops import PruneOp, ReviewPayload, TreeOpError
from .canvas import TreeCanvas
from .home import CasePickerScreen, HomeInput, HomeView
from .settings import AgentsScreen, ConfigScreen, DoctorScreen, McpServersScreen, ProviderScreen
from .widgets import (
    CommandPalette,
    ConfirmScreen,
    ContextMenu,
    EventPane,
    HeaderBar,
    HelpScreen,
    Inspector,
    PromptScreen,
    Splitter,
    StatusBar,
)


class ExtractMeScreen(Screen[None]):
    """Default screen that ignores stale compositor hits.

    ``App.recompose`` (used when a case is opened) detaches the home widgets,
    but Textual's compositor keeps the old hit-test map until the next layout.
    A mouse-down in that window makes ``Screen._forward_event`` start a text
    selection on an already detached widget and dereference its ``None``
    parent, crashing the app.  Returning no hit for detached widgets keeps
    those stale mouse events harmless.  See Textualize/textual#6643.
    """

    def get_widget_and_offset_at(self, x: int, y: int) -> tuple[Widget | None, Offset | None]:
        widget, offset = super().get_widget_and_offset_at(x, y)
        if widget is not None and not widget.is_attached:
            return None, None
        return widget, offset


class ExtractMeApp(App[None]):
    CSS_PATH = "app.tcss"
    TITLE = "ExtractMe"
    SUB_TITLE = "电子取证智能体"
    ENABLE_COMMAND_PALETTE = False
    BINDINGS = [
        Binding("up", "move_up", "上移", show=False),
        Binding("down", "move_down", "下移", show=False),
        Binding("left", "move_left", "左移", show=False),
        Binding("right", "move_right", "右移", show=False),
        Binding("enter", "inspect", "详情", show=False),
        Binding("a", "add_branch", "加分支", show=False),
        Binding("x", "cancel_branch", "中断", show=False),
        Binding("X", "rollback", "回退", show=False),
        Binding("p", "pause", "暂停", show=False),
        Binding("f", "focus_node", "聚焦", show=False),
        Binding("h", "toggle_pruned", "剪枝显示", show=False),
        Binding("H", "toggle_pruned", "剪枝显示", show=False),
        Binding("P", "toggle_process", "进程树", show=False),
        Binding("tab", "cycle_panel", "面板", show=False),
        Binding("slash", "palette", "命令", show=False),
        Binding("ctrl+p", "palette", "命令", show=False),
        Binding("shift+tab", "agents", "Agents", show=False, priority=True),
        Binding("ctrl+f", "search", "搜索", show=False),
        Binding("ctrl+l", "clear_events", "清屏", show=False),
        Binding("s", "report", "报告", show=False),
        Binding("r", "run_goal", "运行", show=False),
        Binding("q", "quit", "退出", show=False),
        Binding("escape", "go_back", "返回", show=False),
        Binding("question_mark", "help", "帮助", show=False),
    ]

    def __init__(
        self,
        case_dir: Path | str | None = None,
        *,
        goal: str = "",
        fake: bool = False,
        home_dir: Path | str | None = None,
        user_path: Path | str | None = None,
        secrets_file: Path | str | None = None,
    ):
        super().__init__()
        self.case_dir = Path(case_dir).expanduser().resolve() if case_dir else None
        self.goal = goal
        self.fake = fake or bool(os.environ.get("EXTRACTME_FAKE"))
        self.user_path = Path(user_path).expanduser().resolve() if user_path else user_config_path()
        self.secrets_file = (
            Path(secrets_file).expanduser().resolve() if secrets_file else secrets_path()
        )
        self.home_dir = Path(home_dir).expanduser().resolve() if home_dir else Path.cwd().resolve()
        if self.home_dir.is_file():
            self.home_dir = self.home_dir.parent
        self._home_config: AppConfig | None = None
        self._load_home_config(explicit_home=home_dir is not None)
        self.orchestrator: Orchestrator | None = None
        self.error: str | None = None
        self.auto_confirm = False
        self._last_seq = 0
        self._events: deque[Any] = deque(maxlen=2000)
        self._tick = 0
        self._run_task: asyncio.Task[RunResult | None] | None = None
        self._pending_run: str | None = goal or None
        self._pending_home_prompt: str | None = None
        self.canvas: TreeCanvas | None = None
        self.inspector: Inspector | None = None
        self.events_pane: EventPane | None = None
        if self.case_dir:
            try:
                self.orchestrator = self._make_orchestrator(self.case_dir)
            except Exception as exc:
                self.error = f"{type(exc).__name__}: {exc}"

    def _load_home_config(self, *, explicit_home: bool = False) -> None:
        try:
            config = load_config(user_path=self.user_path)
        except Exception:
            config = AppConfig()
        self._home_config = config
        if not explicit_home:
            cwd = Path.cwd().resolve()
            looks_like_project = (cwd / "cases").exists() or (cwd / "case.toml").exists()
            raw = config.app.last_dir
            if raw and not looks_like_project:
                candidate = Path(raw).expanduser()
                if candidate.is_dir():
                    self.home_dir = candidate.resolve()
            else:
                self.home_dir = cwd

    def _user_config(self) -> AppConfig:
        try:
            config = load_config(user_path=self.user_path)
        except Exception:
            config = self._home_config or AppConfig()
        self._home_config = config
        return config

    def _current_config(self) -> AppConfig:
        if self.orchestrator is not None:
            return self.orchestrator.config
        return self._home_config or AppConfig()

    def _make_orchestrator(self, case_dir: Path) -> Orchestrator:
        config = load_config(case_dir, user_path=self.user_path)
        if self.fake:
            from ..providers.demo import demo_registry

            fake_config, providers = demo_registry(config)
            return Orchestrator(case_dir, config=fake_config, providers=providers, confirm=self._confirm_async)
        return Orchestrator(case_dir, config=config, confirm=self._confirm_async)

    def get_default_screen(self) -> Screen[None]:
        return ExtractMeScreen(id="_default")

    # ------------------------------------------------------------- compose
    def compose(self) -> ComposeResult:
        if self.orchestrator is None:
            yield HomeView(id="home")
            return
        yield HeaderBar(id="header")
        with Horizontal(id="main"):
            yield TreeCanvas(
                self.orchestrator.tree,
                config=self.orchestrator.config,
                compact=self.orchestrator.config.tui.compact,
                show_pruned=self.orchestrator.config.tui.show_pruned,
                id="canvas",
            )
            yield Splitter("vertical", id="vsplit")
            yield Inspector(id="inspector")
        yield Splitter("horizontal", id="hsplit")
        yield EventPane(id="events")
        yield StatusBar(id="status")

    def on_mount(self) -> None:
        try:
            self.theme = "textual-dark"
        except Exception:
            pass
        self.set_interval(0.1, self._poll)
        if self.orchestrator is not None:
            self._after_load()
        else:
            if self.error:
                self.notify(f"打开案件失败: {self.error}", severity="error")
            self._refresh_home()
            try:
                self.query_one("#home-input", HomeInput).focus()
            except Exception:
                pass
            if self.goal:
                goal = self.goal
                self.goal = ""
                asyncio.create_task(self.submit_home_prompt(goal))

    def _after_load(self) -> None:
        if self.orchestrator is None:
            return
        self.canvas = self.query_one("#canvas", TreeCanvas)
        self.inspector = self.query_one("#inspector", Inspector)
        self.events_pane = self.query_one("#events", EventPane)
        self.canvas.attach(self.orchestrator.tree)
        self.inspector.set_context(self.orchestrator, list(self._events))
        root = self.orchestrator.tree.root
        if root:
            self.canvas.select(root)
            self.inspector.show(root)
        self._last_seq = max(0, self.orchestrator.bus.seq - 20)
        seeded = self.orchestrator.bus.since(self._last_seq)
        if not seeded and self.orchestrator.paths.events_jsonl.exists():
            from ..audit.events import read_events

            seeded = read_events(self.orchestrator.paths.events_jsonl)[-60:]
        for event in seeded:
            self._events.append(event)
            self.events_pane.append_event(event)
        self.inspector.styles.width = self.orchestrator.config.tui.inspector_width
        self.events_pane.styles.height = self.orchestrator.config.tui.event_pane_height
        self._update_chrome()
        if self._pending_run:
            goal = self._pending_run
            self._pending_run = None
            self._run_task = asyncio.create_task(self._run_goal(goal))

    def _refresh_home(self) -> None:
        try:
            home = self.query_one("#home", HomeView)
        except Exception:
            return
        config = self._current_config()
        provider, model = config.model_for("worker")
        warning = "" if self.fake or self._provider_ready() else "未配置 Key"
        home.set_status(
            version=__version__,
            provider=provider,
            model=model,
            cwd=self.home_dir,
            fake=self.fake,
            warning=warning,
        )

    def _focus_home_input(self) -> None:
        if self.orchestrator is not None:
            return
        try:
            self.query_one("#home-input", HomeInput).focus()
        except Exception:
            pass

    # -------------------------------------------------------------- polling
    def _poll(self) -> None:
        if self.orchestrator is None:
            return
        try:
            new = self.orchestrator.bus.since(self._last_seq)
        except Exception:
            return
        if not new:
            self._tick += 1
            if self._tick % 5 == 0 and self.canvas is not None:
                try:
                    self.canvas.tick = self._tick // 5
                    self.canvas.refresh()
                except Exception:
                    pass
            return
        self._last_seq = new[-1].seq
        for event in new:
            self._events.append(event)
            try:
                if self.events_pane is not None:
                    self.events_pane.append_event(event)
            except Exception:
                pass
        try:
            if self.canvas is not None:
                self.canvas.refresh_data()
            if self.inspector is not None:
                self.inspector.set_context(self.orchestrator, list(self._events))
                if self.canvas is not None and self.canvas.selected:
                    self.inspector.show(self.canvas.selected)
            self._update_chrome()
        except Exception:
            pass

    def _update_chrome(self) -> None:
        if self.orchestrator is None:
            return
        tree = self.orchestrator.tree
        nodes = list(tree.nodes.values())
        selected = tree.nodes.get(self.canvas.selected or "") if self.canvas is not None else None
        tokens = sum(node.spent_tokens for node in nodes)
        usd = sum(node.usd for node in nodes)
        running = any(node.state in {"running", "evaluating"} for node in nodes)
        _provider, model = self.orchestrator.config.model_for("worker")
        warning = self._provider_warning()
        self.query_one("#header", HeaderBar).update_view(
            self.orchestrator.case.id,
            self.orchestrator.case.name or "",
            model,
            tokens,
            usd,
            selected.branch if selected else "-",
            running,
            warning,
        )
        conflicts = len([e for e in self._events if e.type == "file.conflict"])
        self.query_one("#status", StatusBar).update_view(
            len([n for n in nodes if n.state == "pending"]),
            len([n for n in nodes if n.state == "running"]),
            conflicts,
            self.orchestrator.config.tui.mouse,
            self.canvas.compact if self.canvas is not None else False,
        )

    def _provider_warning(self) -> str:
        if self.orchestrator is None or self.fake:
            return ""
        provider_name, _model = self.orchestrator.config.model_for("worker")
        if provider_name == "fake":
            return ""
        try:
            provider = self.orchestrator.config.provider(provider_name)
        except KeyError:
            return f"Provider {provider_name} 未配置"
        if resolve_api_key(provider_name, provider, secrets_file=self.secrets_file):
            return ""
        if "127.0.0.1" in provider.base_url or "localhost" in provider.base_url:
            return ""
        return f"{provider_name} 缺少 {provider.api_key_env or 'API Key'}"

    # ------------------------------------------------------------- modals
    async def _confirm_async(self, action: str, detail: dict[str, Any]) -> bool:
        if self.auto_confirm:
            return True
        future: asyncio.Future[bool] = asyncio.get_running_loop().create_future()

        def done(result: bool | None) -> None:
            if not future.done():
                future.set_result(bool(result))

        self.push_screen(ConfirmScreen(f"确认操作：{action}", str(detail)[:500]), done)
        return await future

    async def _prompt_async(self, title: str, placeholder: str = "", value: str = "") -> str | None:
        future: asyncio.Future[str | None] = asyncio.get_running_loop().create_future()

        def done(result: str | None) -> None:
            if not future.done():
                future.set_result(result)

        self.push_screen(PromptScreen(title, placeholder, value), done)
        return await future

    # ------------------------------------------------------------ actions
    def _focused_input(self) -> bool:
        return isinstance(self.focused, Input)

    def action_move_up(self) -> None:
        if len(self.screen_stack) > 1:
            return
        if self.orchestrator is None:
            try:
                self.query_one("#home", HomeView)._move_suggestion(-1)
            except Exception:
                pass
            return
        if not self._focused_input() and self.canvas is not None:
            self.canvas.move_selection(0, -1)

    def action_move_down(self) -> None:
        if len(self.screen_stack) > 1:
            return
        if self.orchestrator is None:
            try:
                self.query_one("#home", HomeView)._move_suggestion(1)
            except Exception:
                pass
            return
        if not self._focused_input() and self.canvas is not None:
            self.canvas.move_selection(0, 1)

    def action_move_left(self) -> None:
        if len(self.screen_stack) > 1:
            return
        if not self._focused_input() and self.canvas is not None:
            self.canvas.move_selection(-1, 0)

    def action_move_right(self) -> None:
        if len(self.screen_stack) > 1:
            return
        if not self._focused_input() and self.canvas is not None:
            self.canvas.move_selection(1, 0)

    def action_inspect(self) -> None:
        if len(self.screen_stack) > 1:
            return
        if self.inspector is None:
            return
        self.inspector.focus()
        self.inspector.show(self.canvas.selected if self.canvas else None)

    def action_cycle_panel(self) -> None:
        if len(self.screen_stack) > 1:
            return
        if self.canvas is None or self.inspector is None or self.events_pane is None:
            return
        order = [self.canvas, self.inspector, self.events_pane]
        try:
            current = order.index(self.focused) if self.focused in order else -1
        except Exception:
            current = -1
        order[(current + 1) % len(order)].focus()

    def action_focus_node(self) -> None:
        if len(self.screen_stack) > 1:
            return
        if self.canvas is not None:
            self.canvas.action_focus()
            self._update_chrome()

    def action_go_back(self) -> None:
        if len(self.screen_stack) > 1:
            return
        if self.orchestrator is None:
            try:
                self.query_one("#home", HomeView)._dismiss_suggestions_or_clear()
            except Exception:
                pass
            return
        if self.canvas is not None:
            self.canvas.action_unfocus()
        self._update_chrome()

    def action_toggle_pruned(self) -> None:
        if len(self.screen_stack) > 1:
            return
        if self.canvas is not None:
            self.canvas.action_toggle_pruned()

    def action_toggle_process(self) -> None:
        if len(self.screen_stack) > 1:
            return
        if self.canvas is not None:
            self.canvas.action_toggle_process()

    def _selected_node(self):
        if self.canvas is None:
            return None
        return self.canvas.node(self.canvas.selected)

    async def action_add_branch(self) -> None:
        if len(self.screen_stack) > 1:
            return
        node = self._selected_node()
        if node is None or self.orchestrator is None:
            return
        hypothesis = await self._prompt_async("新分支假设", "例如：检查 VAD 隐藏模块", "")
        if not hypothesis:
            return
        parent = node.id
        remaining = node.budget_tokens - node.spent_tokens
        budget = max(20_000, min(40_000, remaining))
        try:
            child = self.orchestrator.tree.add_branch(parent, hypothesis=hypothesis, budget_tokens=budget)
            self.orchestrator.ledger.append(
                "branch.user_add",
                child.id,
                actor={"type": "user", "id": "tui"},
                detail={"hypothesis": hypothesis},
            )
            self.canvas.refresh_data()
            self.canvas.select(child.id)
            self.notify(f"已添加分支 {child.id}")
        except Exception as exc:
            self.notify(f"加分支失败: {exc}", severity="error")

    async def action_cancel_branch(self) -> None:
        if len(self.screen_stack) > 1:
            return
        node = self._selected_node()
        if node is None or self.orchestrator is None:
            return
        if not await self._confirm_async("cancel", {"node": node.id, "title": node.title}):
            return
        self.orchestrator.cancel(node.id)
        if node.state not in {"running", "paused"}:
            try:
                self.orchestrator.tree.set_state(node.id, "cancelled", action="用户中断")
            except Exception:
                pass
        else:
            self.orchestrator.tree.update(node.id, action="已请求中断")
        self.canvas.refresh_data()
        self.notify(f"{node.id} 已请求中断")

    async def action_rollback(self) -> None:
        if len(self.screen_stack) > 1:
            return
        node = self._selected_node()
        if node is None or self.orchestrator is None:
            return
        ckpts = self.orchestrator.workspace.registry.checkpoints(node.branch)
        if not ckpts:
            self.notify("该分支没有检查点", severity="warning")
            return
        ckpt = ckpts[0]
        if not await self._confirm_async("rollback", {"node": node.id, "checkpoint": ckpt["id"]}):
            return
        try:
            self.orchestrator.cancel(node.id)
            report = self.orchestrator.workspace.restore(node.branch, ckpt["id"])
            if node.state in {"running", "paused"}:
                self.orchestrator.tree.update(node.id, action=f"回退已执行，等待任务取消（{ckpt['id']}）")
            else:
                self.orchestrator.tree.set_state(node.id, "rolled_back", action=f"回退到 {ckpt['id']}")
            self.notify(
                f"回退 {ckpt['id']}：恢复 {len(report.restored)}，隔离 {len(report.quarantined)}",
                severity="warning" if report.quarantined else "information",
            )
        except Exception as exc:
            self.notify(f"回退失败: {exc}", severity="error")
        self.canvas.refresh_data()

    async def action_pause(self) -> None:
        if len(self.screen_stack) > 1:
            return
        node = self._selected_node()
        if node is None or self.orchestrator is None:
            return
        if node.state == "running":
            self.orchestrator.tree.set_state(node.id, "paused", action="UI 暂停（工具返回后生效）")
            self.notify("已标记暂停；运行中的工具调用会先返回")
        elif node.state == "paused":
            self.orchestrator.tree.set_state(node.id, "running", action="继续")
            self.notify("已继续")
        self.canvas.refresh_data()

    async def action_prune(self) -> None:
        if len(self.screen_stack) > 1:
            return
        node = self._selected_node()
        if node is None or self.orchestrator is None:
            return
        if not await self._confirm_async("prune", {"node": node.id, "title": node.title}):
            return
        review = ReviewPayload(
            review_id=self.orchestrator.tree.next_review_id(),
            tree_revision=self.orchestrator.tree.revision,
            summary="用户剪枝",
            ops=[PruneOp(node=node.id, reason="用户确认剪枝", keep_artifacts=True)],
        )
        try:
            self.orchestrator.ops.apply(review)
            self.notify(f"{node.id} 已剪枝，产物保留")
        except TreeOpError as exc:
            self.notify("剪枝被拒绝: " + "; ".join(exc.errors), severity="error")
        self.canvas.refresh_data()

    async def action_review(self) -> None:
        if len(self.screen_stack) > 1:
            return
        if self.orchestrator is None:
            return
        try:
            evidence = [record.to_dict() for record in self.orchestrator.evidence.list()]
            scores = {
                node.id: node.score
                for node in self.orchestrator.tree.nodes.values()
                if node.score is not None and not node.pruned
            }
            review = await self.orchestrator.reviewer.review(
                self.orchestrator.case, evidence, trigger="manual", scores=scores
            )
            await self.orchestrator._apply_review(review)
            self.notify(f"评审完成 {review.review_id}: {review.summary[:80]}")
            self.canvas.refresh_data()
        except Exception as exc:
            self.notify(f"评审失败: {exc}", severity="error")

    async def action_report(self) -> None:
        if len(self.screen_stack) > 1:
            return
        if self.orchestrator is None:
            return
        if not await self._confirm_async("final_report", {"case": self.orchestrator.case.id}):
            return
        try:
            paths = await self.orchestrator.generate_report(confirm=False, formats=("md", "html"))
            if paths:
                self.notify("报告已生成: " + ", ".join(p.name for p in paths))
            else:
                self.notify("报告未生成", severity="warning")
        except Exception as exc:
            self.notify(f"报告生成失败: {exc}", severity="error")

    async def action_run_goal(self) -> None:
        if len(self.screen_stack) > 1:
            return
        if self.orchestrator is None:
            self.notify("请先打开案件", severity="warning")
            return
        if self._run_task and not self._run_task.done():
            self.notify("分析正在运行", severity="warning")
            return
        goal = await self._prompt_async("运行分析目标", "输入目标，例如：找出入侵痕迹并出时间线", self.orchestrator.case.goal)
        if goal:
            self._run_task = asyncio.create_task(self._run_goal(goal))

    async def _run_goal(self, goal: str) -> RunResult | None:
        if self.orchestrator is None:
            return None
        self.notify("开始分析…")
        try:
            result = await self.orchestrator.run(goal, auto_report=False)
            if result.error:
                self.notify(f"运行结束但有错误: {result.error}", severity="error")
            else:
                self.notify(
                    f"运行完成：{result.committed} 完成 / {result.failed} 失败；按 s 生成报告"
                )
            if self.canvas is not None:
                self.canvas.refresh_data()
            return result
        except Exception as exc:
            self.notify(f"运行失败: {exc}", severity="error")
            return None

    def action_palette(self) -> None:
        if len(self.screen_stack) > 1:
            return
        commands = CommandPalette.HOME_COMMANDS if self.orchestrator is None else None

        def done(command: str | None) -> None:
            if command:
                asyncio.create_task(self._run_command(command))
            else:
                self._focus_home_input()

        self.push_screen(CommandPalette(commands), done)

    async def _run_command(self, command: str) -> None:
        if command.startswith("home:"):
            await self._run_home_command(command.removeprefix("home:"), [])
            return
        mapping = {
            "run": self.action_run_goal,
            "review": self.action_review,
            "pause": self.action_pause,
            "cancel": self.action_cancel_branch,
            "rollback": self.action_rollback,
            "add": self.action_add_branch,
            "prune": self.action_prune,
            "focus": self.action_focus_node,
            "pruned": self.action_toggle_pruned,
            "process": self.action_toggle_process,
            "report": self.action_report,
            "search": self.action_search,
            "clear": self.action_clear_events,
            "help": self.action_help,
            "quit": self.action_quit,
        }
        action = mapping.get(command)
        if action:
            result = action()
            if asyncio.iscoroutine(result):
                await result

    def action_agents(self) -> None:
        if len(self.screen_stack) > 1:
            return

        def done(result: tuple[str, str] | None) -> None:
            self._focus_home_input()
            if result:
                asyncio.create_task(self._apply_model_choice(*result))

        self.push_screen(AgentsScreen(self._user_config()), done)

    async def _apply_model_choice(self, role: str, value: str) -> None:
        config = self._user_config()
        setattr(config.default, role, value)
        try:
            write_config(config, self.user_path)
        except Exception as exc:
            self.notify(f"保存模型配置失败: {exc}", severity="error")
            return
        self._home_config = config
        await self._apply_config_to_session()
        self.notify(f"{role} 模型已保存为 {value}（用户配置）")

    async def _run_home_command(self, name: str, args: list[str]) -> None:
        aliases = {
            "open": "case",
            "cd": "dir",
            "key": "api",
            "keys": "api",
            "auth": "api",
            "login": "api",
            "connect": "api",
            "provider": "api",
            "providers": "api",
            "models": "model",
            "agents": "model",
            "?": "help",
        }
        name = aliases.get(name, name)
        if name == "help":
            self.action_help()
            return
        if name == "version":
            self.notify(f"ExtractMe {__version__}")
            return
        if name == "clear":
            try:
                self.query_one("#home-input", HomeInput).value = ""
            except Exception:
                pass
            return
        if name == "quit":
            await self.action_quit()
            return
        if name == "case":
            if args:
                target = self._find_case(args[0])
                if target is None:
                    self.notify(f"找不到案件：{args[0]}", severity="error")
                    return
                await self._load_case(target)
                return

            def picked(result: str | None) -> None:
                self._focus_home_input()
                if result == "__new__":
                    asyncio.create_task(self._new_case_interactive())
                elif result:
                    asyncio.create_task(self._load_case(Path(result)))

            config = self._user_config()
            self.push_screen(
                CasePickerScreen(self._cases_base(), recent=config.app.recent_cases),
                picked,
            )
            return
        if name == "new":
            case_id: str | None
            if args:
                case_id = args[0]
                goal = " ".join(args[1:]).strip()
            else:
                case_id = await self._prompt_async(
                    "新建案件", "案件 ID，例如 CASE-2026-001", next_case_id(self._cases_base())
                )
                goal = ""
            if not case_id:
                self._focus_home_input()
                return
            try:
                paths = create_case(self._cases_base(), case_id, goal=goal)
            except Exception as exc:
                self.notify(f"创建失败: {exc}", severity="error")
                self._focus_home_input()
                return
            self.notify(f"已创建案件 {case_id}")
            await self._load_case(paths.root, goal=goal)
            return
        if name == "dir":
            raw = args[0] if args else await self._prompt_async(
                "切换工作目录", "目录路径，例如 D:\\cases 或 .", str(self.home_dir)
            )
            if not raw:
                self._focus_home_input()
                return
            target = Path(raw).expanduser()
            if target.is_file():
                target = target.parent
            try:
                target = target.resolve()
            except OSError:
                pass
            if not target.is_dir():
                self.notify(f"目录不存在：{target}", severity="error")
                self._focus_home_input()
                return
            if (target / "case.toml").exists():
                await self._load_case(target)
                return
            self.home_dir = target
            self._persist_home_dir()
            self._refresh_home()
            self._focus_home_input()
            self.notify(f"工作目录: {target}")
            return
        if name == "init":
            try:
                self._cases_base().mkdir(parents=True, exist_ok=True)
                path = init_user_config(self.user_path)
            except Exception as exc:
                self.notify(f"初始化失败: {exc}", severity="error")
                return
            self._home_config = self._user_config()
            self._refresh_home()
            self._focus_home_input()
            self.notify(f"已初始化 {self.home_dir}；用户配置 {path}")
            return
        if name == "fake":
            if self.orchestrator is not None:
                self.notify("案件已打开；离线演示开关仅对首页新会话生效", severity="warning")
                return
            self.fake = not self.fake
            self._refresh_home()
            self._focus_home_input()
            self.notify("已切换为离线演示（无需 API Key）" if self.fake else "已切换为真实模型")
            return
        if name == "model":
            self.action_agents()
            return
        if name == "api":
            def providers_changed(changed: bool | None) -> None:
                self._focus_home_input()
                if changed:
                    asyncio.create_task(self._after_settings_change("providers"))

            self.push_screen(
                ProviderScreen(
                    self._user_config(),
                    user_path=self.user_path,
                    secrets_file=self.secrets_file,
                    focus=args[0] if args else None,
                ),
                providers_changed,
            )
            return
        if name == "mcp":
            def mcp_changed(changed: bool | None) -> None:
                self._focus_home_input()
                if changed:
                    asyncio.create_task(self._after_settings_change("mcp"))

            statuses = self.orchestrator.mcp_manager.describe() if self.orchestrator and self.orchestrator.mcp_manager else []
            self.push_screen(
                McpServersScreen(
                    self._user_config(),
                    user_path=self.user_path,
                    statuses=statuses,
                ),
                mcp_changed,
            )
            return
        if name == "config":
            def config_done(result: str | None) -> None:
                self._focus_home_input()
                if result == "reload":
                    asyncio.create_task(self._after_settings_change("reload"))
                elif result == "edit":
                    asyncio.create_task(self._edit_user_config())

            self.push_screen(
                ConfigScreen(
                    self._current_config(),
                    user_path=self.user_path,
                    secrets_file=self.secrets_file,
                    case_dir=self.case_dir,
                    home_dir=self.home_dir,
                    fake=self.fake,
                ),
                config_done,
            )
            return
        if name == "doctor":
            self.push_screen(
                DoctorScreen(self._current_config(), case_dir=self.case_dir),
                lambda _result: self._focus_home_input(),
            )
            return
        if name == "audit":
            if self.orchestrator is None:
                self.notify("请先打开案件", severity="warning")
                return
            result = self.orchestrator.ledger.verify()
            if result.ok:
                self.notify(f"审计链校验通过：{result.count} 条记录")
            else:
                self.notify(f"审计链校验失败：seq={result.error_seq} {result.error}", severity="error")
            return
        if name == "report":
            if self.orchestrator is None:
                self.notify("请先打开案件", severity="warning")
                return
            await self.action_report()
            return
        self.notify(f"未知命令 /{name}；输入 /help 查看可用命令", severity="error")

    async def submit_home_prompt(self, text: str) -> None:
        if self.orchestrator is not None:
            if self._run_task and not self._run_task.done():
                self.notify("分析正在运行", severity="warning")
                return
            self._run_task = asyncio.create_task(self._run_goal(text))
            return
        if not self._provider_ready():
            self._pending_home_prompt = text
            self.notify("尚未配置 API Key：请用 /api 设置，或输入 /fake 使用离线演示", severity="warning")
            await self._run_home_command("api", [])
            return
        if (self.home_dir / "case.toml").exists():
            target: Path | None = self.home_dir
        else:
            cases = list_cases(self._cases_base())
            if len(cases) > 1:
                self._pending_home_prompt = text
                self._choose_case_for_prompt(text)
                return
            target = cases[0].root if cases else self._recent_case()
        if target is None:
            target = self._create_case_for_goal(text)
        if target is not None:
            self._pending_home_prompt = None
            await self._load_case(target, goal=text)

    def _choose_case_for_prompt(self, text: str) -> None:
        def picked(result: str | None) -> None:
            if result == "__new__":
                target = self._create_case_for_goal(text)
                if target is not None:
                    self._pending_home_prompt = None
                    asyncio.create_task(self._load_case(target, goal=text))
            elif result:
                self._pending_home_prompt = None
                asyncio.create_task(self._load_case(Path(result), goal=text))
            else:
                self._pending_home_prompt = None

        config = self._user_config()
        self.push_screen(
            CasePickerScreen(self._cases_base(), recent=config.app.recent_cases),
            picked,
        )

    def _recent_case(self) -> Path | None:
        for raw in self._user_config().app.recent_cases:
            candidate = Path(raw).expanduser()
            if (candidate / "case.toml").exists():
                return candidate.resolve()
        return None

    def _provider_ready(self) -> bool:
        """Whether the worker model (the one shown on the home screen) can run.

        The reviewer/reporter roles are optional at runtime: review failures
        degrade to a warning and the report summary falls back to the
        deterministic template.  Requiring keys for every role here would
        keep the home screen saying "未配置 Key" even after the user
        configured the provider they actually selected for work.
        """
        if self.fake:
            return True
        config = self._current_config()
        provider_name, _model = config.model_for("worker")
        try:
            provider = config.provider(provider_name)
        except KeyError:
            return False
        if not provider.enabled:
            return False
        if resolve_api_key(provider_name, provider, secrets_file=self.secrets_file):
            return True
        return "127.0.0.1" in provider.base_url or "localhost" in provider.base_url

    def _cases_base(self) -> Path:
        if self.home_dir.name.lower() == "cases":
            return self.home_dir
        return self.home_dir / "cases"

    def _find_case(self, raw: str) -> Path | None:
        path = Path(raw).expanduser()
        if path.exists():
            path = path.resolve()
            if path.is_file():
                path = path.parent
            if (path / "case.toml").exists():
                return path
        if CASE_ID_RE.match(raw):
            for candidate in (self._cases_base() / raw,):
                if (candidate / "case.toml").exists():
                    return candidate.resolve()
            for recent in self._user_config().app.recent_cases:
                candidate = Path(recent).expanduser()
                if candidate.name == raw and (candidate / "case.toml").exists():
                    return candidate.resolve()
        return None

    def _create_case_for_goal(self, goal: str) -> Path | None:
        base = self._cases_base()
        try:
            base.mkdir(parents=True, exist_ok=True)
            case_id = next_case_id(base)
            paths = create_case(base, case_id, goal=goal)
        except Exception as exc:
            self.notify(f"创建案件失败: {exc}", severity="error")
            return None
        self.notify(f"已创建案件 {case_id}，开始分析")
        return paths.root

    async def _new_case_interactive(self) -> None:
        case_id = await self._prompt_async(
            "新建案件", "案件 ID，例如 CASE-2026-001", next_case_id(self._cases_base())
        )
        if not case_id:
            self._focus_home_input()
            return
        try:
            paths = create_case(self._cases_base(), case_id)
        except Exception as exc:
            self.notify(f"创建失败: {exc}", severity="error")
            self._focus_home_input()
            return
        await self._load_case(paths.root)

    async def _load_case(self, case_dir: Path | str, goal: str = "") -> bool:
        target = Path(case_dir).expanduser().resolve()
        try:
            orchestrator = self._make_orchestrator(target)
        except Exception as exc:
            self.notify(f"打开失败: {exc}", severity="error")
            return False
        old = self.orchestrator
        self.orchestrator = orchestrator
        self.case_dir = target
        self.home_dir = self._project_root_for_case(target)
        self.error = None
        self._pending_run = goal or None
        self._run_task = None
        self._events.clear()
        self._last_seq = 0
        self._pending_home_prompt = None
        try:
            await self.recompose()
            self._after_load()
        except Exception as exc:
            self.notify(f"加载案件失败: {exc}", severity="error")
            self.orchestrator = old
            self.case_dir = old.paths.root if old is not None else None
            try:
                await self.recompose()
                if old is not None:
                    self._after_load()
            except Exception:
                pass
            return False
        self._record_recent_case(target)
        if old is not None and old is not orchestrator:
            try:
                old.cancel()
                await old.aclose()
            except Exception:
                pass
        return True

    def _project_root_for_case(self, case_dir: Path) -> Path:
        parent = case_dir.parent
        if parent.name.lower() == "cases":
            return parent.parent
        return parent

    def _record_recent_case(self, case_dir: Path) -> None:
        config = self._user_config()
        root = str(case_dir)
        recent = [root] + [item for item in config.app.recent_cases if item != root]
        config.app.recent_cases = recent[:10]
        config.app.last_dir = str(self._project_root_for_case(case_dir))
        try:
            write_config(config, self.user_path)
        except Exception:
            pass
        self._home_config = config

    def _persist_home_dir(self) -> None:
        config = self._user_config()
        config.app.last_dir = str(self.home_dir)
        try:
            write_config(config, self.user_path)
        except Exception:
            pass
        self._home_config = config

    async def _apply_config_to_session(self) -> None:
        if self.orchestrator is None:
            self._refresh_home()
            return
        config = self.orchestrator.config
        try:
            merged = (
                load_config(self.case_dir, user_path=self.user_path)
                if self.case_dir is not None
                else (self._home_config or self._user_config())
            )
        except Exception:
            merged = self._home_config or self._user_config()
        for field in ("default", "providers", "mcp", "forensics", "security", "tui", "budget", "branches", "audit"):
            try:
                setattr(config, field, getattr(merged, field))
            except Exception:
                pass
        old_manager = self.orchestrator.mcp_manager
        if old_manager is not None:
            try:
                await old_manager.close()
            except Exception:
                pass
        try:
            self.orchestrator.mcp_manager = (
                McpManager(config, registry=self.orchestrator.tools) if config.mcp.enabled else None
            )
        except Exception:
            self.orchestrator.mcp_manager = None
        self.orchestrator._mcp_started = False
        if not (self._run_task and not self._run_task.done()):
            try:
                await self.orchestrator.providers.aclose()
            except Exception:
                pass
        self._refresh_home()
        try:
            if self.canvas is not None:
                self.canvas.refresh_data()
            self._update_chrome()
        except Exception:
            pass

    async def _after_settings_change(self, kind: str = "") -> None:
        self._home_config = self._user_config()
        await self._apply_config_to_session()
        if kind:
            self.notify("配置已更新")
        if kind in {"providers", "mcp", "reload"} and self._run_task and not self._run_task.done():
            self.notify("分析运行中；新配置将在下次运行生效", severity="warning")
        if (
            kind == "providers"
            and self._pending_home_prompt
            and self.orchestrator is None
            and self._provider_ready()
        ):
            text = self._pending_home_prompt
            self._pending_home_prompt = None
            await self.submit_home_prompt(text)

    async def _edit_user_config(self) -> None:
        try:
            init_user_config(self.user_path)
        except Exception as exc:
            self.notify(f"无法创建配置: {exc}", severity="error")
            return
        editor = os.environ.get("VISUAL") or os.environ.get("EDITOR")
        if not editor:
            editor = "notepad.exe" if sys.platform == "win32" else "nano"
        try:
            command = [*shlex.split(editor, posix=False), str(self.user_path)]
            with self.suspend():
                subprocess.run(command, check=False)
        except Exception as exc:
            self.notify(f"打开编辑器失败: {exc}", severity="error")
            return
        await self._after_settings_change("edit")

    async def action_search(self) -> None:
        if len(self.screen_stack) > 1:
            return
        if self.events_pane is None:
            return
        query = await self._prompt_async("搜索事件", "输入关键字", self.events_pane.search)
        if query is not None:
            self.events_pane.set_search(query)

    def action_clear_events(self) -> None:
        if len(self.screen_stack) > 1:
            return
        if self.events_pane is not None:
            self.events_pane.clear_view()

    def action_help(self) -> None:
        if len(self.screen_stack) > 1:
            return
        self.push_screen(
            HelpScreen(home=self.orchestrator is None),
            lambda _result: self._focus_home_input(),
        )

    async def action_quit(self) -> None:
        if len(self.screen_stack) > 1:
            return
        if self._run_task and not self._run_task.done():
            if not await self._confirm_async("quit", {"running": True}):
                return
            if self.orchestrator:
                self.orchestrator.cancel()
        self.exit()

    # ------------------------------------------------------------ messages
    def on_tree_canvas_node_selected(self, message: TreeCanvas.NodeSelected) -> None:
        if self.inspector is not None and self.orchestrator is not None and message.node_id in self.orchestrator.tree.nodes:
            self.inspector.show(message.node_id)

    def on_tree_canvas_node_action(self, message: TreeCanvas.NodeAction) -> None:
        if message.action == "pause":
            asyncio.create_task(self.action_pause())
        elif message.action == "cancel":
            asyncio.create_task(self.action_cancel_branch())
        elif message.action == "add":
            asyncio.create_task(self.action_add_branch())
        elif message.action == "rollback":
            asyncio.create_task(self.action_rollback())
        elif message.action == "collapse" and self.canvas is not None:
            self.canvas.select(message.node_id)
            self.canvas.action_toggle_collapse()

    def on_tree_canvas_context_requested(self, message: TreeCanvas.ContextRequested) -> None:
        def done(action: str | None) -> None:
            if action:
                asyncio.create_task(self._context_action(action, message.node_id))

        self.push_screen(ContextMenu(message.node_id), done)

    async def _context_action(self, action: str, node_id: str) -> None:
        self.canvas.select(node_id)
        if action == "details":
            self.action_inspect()
        elif action == "pause":
            await self.action_pause()
        elif action == "cancel":
            await self.action_cancel_branch()
        elif action == "rollback":
            await self.action_rollback()
        elif action == "add":
            await self.action_add_branch()
        elif action == "prune":
            await self.action_prune()
        elif action == "copy":
            self.copy_to_clipboard(node_id)
            self.notify(f"已复制 {node_id}")
        elif action == "focus":
            self.canvas.action_focus()

    def on_tree_canvas_node_dropped(self, message: TreeCanvas.NodeDropped) -> None:
        asyncio.create_task(self._reattach(message.source, message.target))

    async def _reattach(self, source_id: str, target_id: str) -> None:
        if self.orchestrator is None:
            return
        tree = self.orchestrator.tree
        source = tree.nodes.get(source_id)
        target = tree.nodes.get(target_id)
        if source is None or target is None or source.parent is None:
            return
        if target_id in [node.id for node in tree.descendants(source_id)]:
            self.notify("不能挂到自己的子孙节点", severity="error")
            return
        if len(target.children) >= self.orchestrator.config.branches.max_fanout:
            self.notify("目标父节点已达扇出上限", severity="error")
            return
        subtree_depth = max(
            [tree.depth_of(node.id) for node in tree.descendants(source_id)] + [tree.depth_of(source_id)]
        ) - tree.depth_of(source_id)
        if tree.depth_of(target_id) + 1 + subtree_depth > self.orchestrator.config.branches.max_depth:
            self.notify("重挂后超过最大深度", severity="error")
            return
        if not await self._confirm_async("reattach", {"source": source_id, "target": target_id}):
            return
        old_parent = tree.nodes.get(source.parent)
        if old_parent and source_id in old_parent.children:
            old_parent.children.remove(source_id)
        source.parent = target_id
        if source_id not in target.children:
            target.children.append(source_id)
        tree.edges.append({"from": target_id, "to": source_id, "kind": "reattach", "state": "active"})
        tree.save()
        self.orchestrator.ledger.append(
            "tree.reattach",
            source_id,
            actor={"type": "user", "id": "tui"},
            detail={"from": old_parent.id if old_parent else None, "to": target_id},
        )
        self.canvas.refresh_data()
        self.notify(f"{source_id} 已重挂到 {target_id}")

    def on_splitter_moved(self, message: Splitter.Moved) -> None:
        if message.dx:
            current = self.inspector.size.width if self.inspector else 42
            self.inspector.styles.width = max(30, min(64, current + message.dx))
        if message.dy:
            current = self.events_pane.size.height if self.events_pane else 10
            self.events_pane.styles.height = max(5, min(20, current + message.dy))

    def on_home_view_submitted(self, message: HomeView.Submitted) -> None:
        asyncio.create_task(self.submit_home_prompt(message.text))

    def on_home_view_command(self, message: HomeView.Command) -> None:
        asyncio.create_task(self._run_home_command(message.name, message.args))

    def on_home_view_open_case(self, message: HomeView.OpenCase) -> None:
        asyncio.create_task(self._run_home_command("case", []))

    def on_home_view_new_case(self, message: HomeView.NewCase) -> None:
        asyncio.create_task(self._run_home_command("new", []))

    def on_unmount(self) -> None:
        if self.orchestrator is not None:
            try:
                self.orchestrator.cancel()
                try:
                    asyncio.create_task(self.orchestrator.aclose())
                except RuntimeError:
                    self.orchestrator.close()
            except Exception:
                pass


def run(
    case_dir: Path | str | None = None,
    goal: str = "",
    fake: bool = False,
    *,
    home_dir: Path | str | None = None,
) -> None:
    ExtractMeApp(case_dir, goal=goal, fake=fake, home_dir=home_dir).run()
