"""ExtractMe Textual application (DESIGN.md §3)."""

from __future__ import annotations

import asyncio
from collections import deque
from pathlib import Path
from typing import Any

from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal
from textual.widgets import Input

from ..case import create_case
from ..config.loader import load_case
from ..config.secrets import resolve_api_key
from ..orchestration.orchestrator import Orchestrator, RunResult
from ..orchestration.tree_ops import PruneOp, ReviewPayload, TreeOpError
from .canvas import TreeCanvas
from .widgets import (
    CommandPalette,
    ConfirmScreen,
    ContextMenu,
    EmptyState,
    EventPane,
    HeaderBar,
    HelpScreen,
    Inspector,
    PromptScreen,
    Splitter,
    StatusBar,
)


class ExtractMeApp(App[None]):
    CSS_PATH = "app.tcss"
    TITLE = "ExtractMe"
    SUB_TITLE = "电子取证智能体"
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
        Binding("ctrl+f", "search", "搜索", show=False),
        Binding("ctrl+l", "clear_events", "清屏", show=False),
        Binding("s", "report", "报告", show=False),
        Binding("r", "run_goal", "运行", show=False),
        Binding("q", "quit", "退出", show=False),
        Binding("escape", "go_back", "返回", show=False),
        Binding("question_mark", "help", "帮助", show=False),
    ]

    def __init__(self, case_dir: Path | str | None = None, *, goal: str = "", fake: bool = False):
        super().__init__()
        self.case_dir = Path(case_dir).expanduser().resolve() if case_dir else None
        self.goal = goal
        self.fake = fake or bool(__import__("os").environ.get("EXTRACTME_FAKE"))
        self.orchestrator: Orchestrator | None = None
        self.error: str | None = None
        self.auto_confirm = False
        self._last_seq = 0
        self._events: deque[Any] = deque(maxlen=2000)
        self._tick = 0
        self._run_task: asyncio.Task[RunResult | None] | None = None
        self._pending_run: str | None = goal or None
        self.canvas: TreeCanvas | None = None
        self.inspector: Inspector | None = None
        self.events_pane: EventPane | None = None
        if self.case_dir:
            try:
                self.orchestrator = self._make_orchestrator(self.case_dir)
            except Exception as exc:
                self.error = f"{type(exc).__name__}: {exc}"

    def _make_orchestrator(self, case_dir: Path) -> Orchestrator:
        if self.fake:
            from ..providers.demo import demo_registry

            _, config = load_case(case_dir)
            fake_config, providers = demo_registry(config)
            return Orchestrator(case_dir, config=fake_config, providers=providers, confirm=self._confirm_async)
        return Orchestrator(case_dir, confirm=self._confirm_async)

    # ------------------------------------------------------------- compose
    def compose(self) -> ComposeResult:
        yield HeaderBar(id="header")
        if self.orchestrator is None:
            yield EmptyState(id="empty")
        else:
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
        self.set_interval(0.1, self._poll)
        if self.orchestrator is not None:
            self._after_load()
        else:
            self.query_one("#header", HeaderBar).update_view(
                "CASE-—", "未打开案件", "-", 0, 0.0, "-", False, self.error or "请打开案件"
            )
            self.query_one("#status", StatusBar).update_view(0, 0, 0, True, False)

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
        if resolve_api_key(provider_name, provider):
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
        if not self._focused_input() and self.canvas is not None:
            self.canvas.move_selection(0, -1)

    def action_move_down(self) -> None:
        if not self._focused_input() and self.canvas is not None:
            self.canvas.move_selection(0, 1)

    def action_move_left(self) -> None:
        if not self._focused_input() and self.canvas is not None:
            self.canvas.move_selection(-1, 0)

    def action_move_right(self) -> None:
        if not self._focused_input() and self.canvas is not None:
            self.canvas.move_selection(1, 0)

    def action_inspect(self) -> None:
        if self.inspector is None:
            return
        self.inspector.focus()
        self.inspector.show(self.canvas.selected if self.canvas else None)

    def action_cycle_panel(self) -> None:
        if self.canvas is None or self.inspector is None or self.events_pane is None:
            return
        order = [self.canvas, self.inspector, self.events_pane]
        try:
            current = order.index(self.focused) if self.focused in order else -1
        except Exception:
            current = -1
        order[(current + 1) % len(order)].focus()

    def action_focus_node(self) -> None:
        if self.canvas is not None:
            self.canvas.action_focus()
            self._update_chrome()

    def action_go_back(self) -> None:
        if isinstance(self.screen, (ConfirmScreen, PromptScreen, ContextMenu, CommandPalette, HelpScreen)):
            return
        if self.canvas is not None:
            self.canvas.action_unfocus()
        self._update_chrome()

    def action_toggle_pruned(self) -> None:
        if self.canvas is not None:
            self.canvas.action_toggle_pruned()

    def action_toggle_process(self) -> None:
        if self.canvas is not None:
            self.canvas.action_toggle_process()

    def _selected_node(self):
        if self.canvas is None:
            return None
        return self.canvas.node(self.canvas.selected)

    async def action_add_branch(self) -> None:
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
        def done(command: str | None) -> None:
            if command:
                asyncio.create_task(self._run_command(command))

        self.push_screen(CommandPalette(), done)

    async def _run_command(self, command: str) -> None:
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

    async def action_search(self) -> None:
        if self.events_pane is None:
            return
        query = await self._prompt_async("搜索事件", "输入关键字", self.events_pane.search)
        if query is not None:
            self.events_pane.set_search(query)

    def action_clear_events(self) -> None:
        if self.events_pane is not None:
            self.events_pane.clear_view()

    def action_help(self) -> None:
        self.push_screen(HelpScreen())

    async def action_quit(self) -> None:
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

    def on_empty_state_open_case(self, message: EmptyState.OpenCase) -> None:
        asyncio.create_task(self._open_case())

    def on_empty_state_new_case(self, message: EmptyState.NewCase) -> None:
        asyncio.create_task(self._new_case())

    async def _open_case(self) -> None:
        path = await self._prompt_async("打开案件", "案件目录路径，例如 cases/CASE-2026-001", "")
        if not path:
            return
        try:
            self.orchestrator = self._make_orchestrator(Path(path).expanduser().resolve())
            self.error = None
            await self.recompose()
            self._after_load()
            self.notify("案件已打开")
        except Exception as exc:
            self.notify(f"打开失败: {exc}", severity="error")

    async def _new_case(self) -> None:
        case_id = await self._prompt_async("新建案件", "案件 ID，例如 CASE-2026-001", "CASE-2026-001")
        if not case_id:
            return
        try:
            paths = create_case(Path.cwd() / "cases", case_id)
            self.orchestrator = self._make_orchestrator(paths.root)
            self.error = None
            await self.recompose()
            self._after_load()
            self.notify(f"案件已创建: {paths.root}")
        except Exception as exc:
            self.notify(f"创建失败: {exc}", severity="error")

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


def run(case_dir: Path | str | None = None, goal: str = "", fake: bool = False) -> None:
    ExtractMeApp(case_dir, goal=goal, fake=fake).run()
