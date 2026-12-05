"""End-to-end orchestration: plan → schedule → worker → review → report."""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..agent.context import ContextBuilder, PromptLibrary
from ..agent.loop import AgentResult, AgentRunner
from ..agent.reporter import Reporter
from ..agent.roles import Planner, Reviewer
from ..audit.ledger import AuditLedger
from ..case import CasePaths
from ..config.loader import load_case
from ..config.schema import AppConfig, CaseMeta
from ..events import EventBus
from ..evidence.service import EvidenceService
from ..providers.base import encode_tool_name
from ..providers.registry import ProviderRegistry
from ..report.service import ReportService
from ..tools.base import ConfirmFn, ToolContext, ToolRegistry
from ..tools.core import register_core_tools
from ..workspace.registry import Registry
from ..workspace.service import WorkspaceService
from .scoring import heuristic_score
from .tree import TreeNode, TreeService
from .tree_ops import AddOp, PruneOp, ReviewPayload, RollbackOp, TreeOpError, TreeOpsService

PROMPT_DIR = Path(__file__).resolve().parent.parent / "prompts"


@dataclass(slots=True)
class RunResult:
    case_id: str
    goal: str
    nodes_total: int = 0
    committed: int = 0
    failed: int = 0
    pruned: int = 0
    tokens: int = 0
    cost_usd: float = 0.0
    report_paths: list[str] = field(default_factory=list)
    error: str | None = None
    cancelled: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "case_id": self.case_id,
            "goal": self.goal,
            "nodes_total": self.nodes_total,
            "committed": self.committed,
            "failed": self.failed,
            "pruned": self.pruned,
            "tokens": self.tokens,
            "cost_usd": self.cost_usd,
            "report_paths": self.report_paths,
            "error": self.error,
            "cancelled": self.cancelled,
        }


class Orchestrator:
    def __init__(
        self,
        case_dir: Path,
        *,
        config: AppConfig | None = None,
        providers: ProviderRegistry | None = None,
        bus: EventBus | None = None,
        confirm: ConfirmFn | None = None,
        tools: ToolRegistry | None = None,
        auto_confirm: bool = False,
    ):
        self.paths = CasePaths.open(case_dir)
        self.case_config, loaded_config = load_case(self.paths.root)
        self.case: CaseMeta = self.case_config.case
        self.config = config or loaded_config
        self.bus = bus or EventBus(self.paths.events_jsonl, self.case.id)
        self.ledger = AuditLedger(self.paths.ledger, self.case.id, full_content=self.config.audit.full_content)
        self.registry = Registry(self.paths.registry_db)
        self.workspace = WorkspaceService(self.paths, self.config, bus=self.bus, ledger=self.ledger, registry=self.registry)
        self.evidence = EvidenceService(self.paths, registry=self.registry, ledger=self.ledger, bus=self.bus)
        self.tree = TreeService(
            self.paths,
            self.case.id,
            self.config,
            bus=self.bus,
            ledger=self.ledger,
            registry=self.registry,
        )
        self.tree.ensure_root(goal=self.case.goal)
        self.providers = providers or ProviderRegistry(self.config)
        self.tools = tools or self._build_tools()
        self._register_report_tool()
        self.prompts = PromptLibrary(PROMPT_DIR)
        skills = None
        try:
            from ..skills.loader import SkillLoader

            skills = SkillLoader()
        except Exception:
            skills = None
        self.context_builder = ContextBuilder(
            self.paths,
            self.config,
            self.workspace,
            self.tree,
            prompts=self.prompts,
            skills=skills,
            available_tools=self.tools.names(),
        )
        self.context_builder.tool_catalog = self._tool_catalog()
        self.runtime = AgentRunner(
            self.providers,
            self.tools,
            self.config,
            bus=self.bus,
            ledger=self.ledger,
            context_builder=self.context_builder,
        )
        self.planner = Planner(self.runtime, self.prompts, self.config)
        self.reviewer = Reviewer(self.runtime, self.prompts, self.config, self.tree, bus=self.bus)
        self.reporter = Reporter(self.runtime, self.prompts, self.config)
        self.ops = TreeOpsService(self.tree, self.workspace, self.config, bus=self.bus, ledger=self.ledger)
        self.report = ReportService(self.paths, self.config, ledger=self.ledger, bus=self.bus)
        self.auto_confirm = auto_confirm
        self.confirm: ConfirmFn = confirm or self._default_confirm
        self._cancel_events: dict[str, asyncio.Event] = {}
        self._running = False
        self.mcp_manager = None
        self._mcp_started = False
        if self.config.mcp.enabled:
            try:
                from ..mcp.manager import McpManager

                self.mcp_manager = McpManager(self.config, registry=self.tools)
            except Exception:
                self.mcp_manager = None

    def _tool_catalog(self) -> str:
        """Render the catalog with the same names sent to OpenAI-compatible APIs."""

        return "\n".join(
            f"- {encode_tool_name(spec.name)} (read_only={spec.read_only}): {spec.description}"
            for spec in self.tools.specs()
        )

    async def ensure_mcp(self) -> None:
        if self.mcp_manager is None or self._mcp_started:
            return
        self._mcp_started = True
        try:
            proxies = await self.mcp_manager.start_all()
            if proxies:
                self.context_builder.available_tools = self.tools.names()
                self.context_builder.tool_catalog = self._tool_catalog()
                self.bus.emit(
                    "mcp.started",
                    {"tools": [proxy.name for proxy in proxies]},
                    actor={"type": "mcp", "id": "mcp"},
                )
            for state in self.mcp_manager.describe():
                if state.get("status") == "degraded":
                    self.bus.emit(
                        "mcp.degraded",
                        {"server": state.get("name"), "error": state.get("error")},
                        level="warning",
                        actor={"type": "mcp", "id": "mcp"},
                    )
        except Exception as exc:
            self.bus.emit(
                "mcp.error",
                {"error": str(exc)},
                level="warning",
                actor={"type": "mcp", "id": "mcp"},
            )

    async def aclose(self) -> None:
        if self.mcp_manager is not None:
            try:
                await self.mcp_manager.close()
            except Exception:
                pass
        try:
            await self.providers.aclose()
        except Exception:
            pass
        self.close()

    async def _default_confirm(self, action: str, detail: dict[str, Any]) -> bool:
        return self.auto_confirm

    def _build_tools(self) -> ToolRegistry:
        registry = ToolRegistry()
        register_core_tools(registry)
        try:
            from ..tools.forensic import register_forensic_tools

            register_forensic_tools(registry)
        except ImportError:
            pass
        except Exception as exc:
            self.bus.emit(
                "tool.pack.error",
                {"pack": "forensic", "error": str(exc)},
                level="warning",
            )
        return registry

    def _register_report_tool(self) -> None:
        from typing import Literal

        from pydantic import BaseModel, Field

        from ..tools.base import ToolOutput, ToolSpec

        class ReportParams(BaseModel):
            format: Literal["md", "html", "both"] = Field("md", description="md | html | both")
            summary: str | None = None

        async def report_tool(params: ReportParams, ctx: ToolContext) -> ToolOutput:
            formats = ("md", "html") if params.format == "both" else (params.format,)
            paths = await self.generate_report(confirm=False, summary=params.summary, formats=formats)
            return ToolOutput(
                data={"files": [p.relative_to(self.paths.root).as_posix() for p in paths]},
                artifacts=[
                    {
                        "path": p.relative_to(self.paths.root).as_posix(),
                        "sha256": __import__("hashlib").sha256(p.read_bytes()).hexdigest(),
                        "size": p.stat().st_size,
                    }
                    for p in paths
                ],
            )

        self.tools.register(
            ToolSpec(
                name="report.render",
                description="生成 Markdown/HTML 取证报告（最终报告需人工确认）。",
                params=ReportParams,
                handler=report_tool,
                read_only=False,
                destructive=False,
                pack="report",
                requires_confirm=True,
                confirm_action="final_report",
            )
        )

    # ------------------------------------------------------------- planning
    async def ensure_plan(self, goal: str) -> None:
        root = self.tree.get(self.tree.root or "")
        if root.children:
            active = any(
                child.state in {"pending", "running", "paused", "evaluating", "waiting_input"}
                for child in self.tree.children_of(root.id)
            )
            same_goal = (root.goal or self.case.goal) == goal and root.state == "committed"
            if active or same_goal:
                return
        evidence = [record.to_dict() for record in self.evidence.list()]
        if root.state in {"pending", "interrupted", "cancelled"}:
            self.tree.set_state(root.id, "running", action="生成分析计划")
        else:
            self.tree.update(root.id, action="生成分析计划", goal=goal)
        plan, raw = await self.planner.plan(self.case, evidence, goal)
        # A plan is a time-ordered pipeline: chain each step under the previous
        # one.  Alternatives are added as sibling branches later by the Reviewer.
        # Keeping all steps under the root made a sequential plan look like N
        # parallel branches and caused offset-dependent steps to run too early.
        parent_id = root.id
        for item in plan:
            title = re.sub(r"^N\d+\s+", "", item.title).strip() or item.title
            child = self.tree.add_task(
                parent_id,
                title=title,
                goal=item.goal,
                acceptance=item.acceptance,
                skill=item.skill,
                tool_names=item.tools,
                budget_tokens=item.budget_tokens,
                kind="report" if item.skill == "report-writing" else "task",
            )
            parent_id = child.id
        planned_budget = sum(item.budget_tokens for item in plan)
        self.tree.update(
            root.id,
            action=f"已生成 {len(plan)} 个节点",
            budget_tokens=max(planned_budget + 20_000, int(planned_budget * 1.1)),
        )
        self.bus.emit(
            "plan.ready",
            {"nodes": len(plan), "summary": raw[:500]},
            actor={"type": "planner", "id": root.id},
        )

    # ------------------------------------------------------------- running
    def missing_evidence(self) -> list[str]:
        missing: list[str] = []
        for record in self.evidence.list():
            try:
                path = self.evidence.path_of(record.id)
            except Exception as exc:  # pragma: no cover - defensive
                missing.append(f"{record.id}: {exc}")
                continue
            if not path.is_file():
                missing.append(f"{record.id}: {record.path} (读取路径 {path})")
        return missing

    def _node_context(self, node: TreeNode) -> ToolContext:
        cancel = self._cancel_events.setdefault(node.id, asyncio.Event())
        return ToolContext(
            paths=self.paths,
            config=self.config,
            workspace=self.workspace,
            branch=node.branch,
            role=node.role,
            bus=self.bus,
            ledger=self.ledger,
            evidence=self.evidence,
            confirm=self.confirm,
            cancel=cancel,
            extra={
                "node": node,
                "case": self.case,
                "orchestrator": self,
                "report_service": self.report,
            },
        )

    async def run_node(self, node: TreeNode) -> AgentResult:
        ctx = self._node_context(node)
        self.tree.set_state(node.id, "running", action="开始执行")
        evidence = [record.to_dict() for record in self.evidence.list()]
        try:
            result = await self.runtime.run_worker(
                node,
                ctx,
                case=self.case,
                evidence=evidence,
                goal=node.goal,
                tool_names=node.tool_names or None,
            )
        except asyncio.CancelledError:
            self.tree.set_state(node.id, "cancelled", action="已取消")
            raise
        except Exception as exc:
            result = AgentResult(node_id=node.id, ok=False, error=f"ORCHESTRATOR: {exc}")
            self.bus.emit(
                "node.error",
                {"node_id": node.id, "error": str(exc)},
                level="error",
                actor={"type": "scheduler", "id": "scheduler"},
            )
        try:
            ckpt = self.workspace.checkpoint(
                node.branch,
                f"{node.id} {'complete' if result.ok else 'failed'}",
                tree_revision=self.tree.revision,
            )
            node.checkpoint = ckpt.id
        except Exception:
            pass
        if result.cancelled:
            self.tree.set_state(node.id, "cancelled", action="已取消")
        elif result.ok:
            self.tree.set_state(
                node.id,
                "committed",
                action=(result.final_text or "完成")[:120],
                final_text=result.final_text,
            )
        else:
            self.tree.set_state(
                node.id,
                "failed",
                action=(result.error or "失败")[:120],
                error=result.error or "unknown",
                final_text=result.final_text,
            )
        self.tree.update(
            node.id,
            steps=result.steps,
            spent_tokens=node.spent_tokens,
            usd=round(node.usd, 6),
            score=heuristic_score(
                node,
                tool_ok=result.tool_ok,
                tool_fail=result.tool_fail,
                artifacts=len(node.artifacts),
            ),
        )
        self.workspace.release_branch(node.branch)
        return result

    async def run(
        self,
        goal: str | None = None,
        *,
        max_nodes: int = 24,
        auto_report: bool = True,
        formats: tuple[str, ...] = ("md", "html"),
    ) -> RunResult:
        goal = goal or self.case.goal
        result = RunResult(case_id=self.case.id, goal=goal)
        if not goal:
            result.error = "缺少分析目标（case.toml [case].goal 或 --goal）"
            return result
        self._running = True
        self.bus.emit("run.start", {"goal": goal}, actor={"type": "scheduler", "id": "scheduler"})
        try:
            missing = self.missing_evidence()
            if missing:
                result.error = "EVIDENCE_MISSING: " + "; ".join(missing)
                self.bus.emit(
                    "evidence.missing",
                    {"missing": missing},
                    level="error",
                    actor={"type": "scheduler", "id": "scheduler"},
                )
                return result
            await self.ensure_mcp()
            await self.ensure_plan(goal)
            root = self.tree.get(self.tree.root or "")
            if root.state in {"pending", "running"}:
                self.tree.set_state(root.id, "running", action="协调分支")
            processed = 0
            while processed < max_nodes:
                pending = [node for node in self.tree.runnable() if True]
                if not pending:
                    break
                batch = pending[: self.config.branches.max_live]
                processed += len(batch)
                tasks = [asyncio.create_task(self.run_node(node)) for node in batch]
                outcomes = await asyncio.gather(*tasks, return_exceptions=True)
                results: list[AgentResult] = []
                for outcome in outcomes:
                    if isinstance(outcome, AgentResult):
                        results.append(outcome)
                    elif isinstance(outcome, Exception):
                        self.bus.emit(
                            "node.error",
                            {"error": str(outcome)},
                            level="error",
                            actor={"type": "scheduler", "id": "scheduler"},
                        )
                scores = {
                    node.id: node.score
                    for node in self.tree.nodes.values()
                    if node.score is not None and not node.pruned
                }
                trigger = "node_failed" if any(not r.ok for r in results) else "node_complete"
                if results:
                    try:
                        review = await self.reviewer.review(
                            self.case,
                            [record.to_dict() for record in self.evidence.list()],
                            trigger=trigger,
                            scores=scores,
                        )
                        await self._apply_review(review)
                    except Exception as exc:
                        self.bus.emit(
                            "review.error",
                            {"error": str(exc)},
                            level="warning",
                            actor={"type": "reviewer", "id": "reviewer"},
                        )
                if self.tree.completed():
                    break
            if not self.tree.completed():
                root = self.tree.get(self.tree.root or "")
                if root.state == "running":
                    self.tree.set_state(root.id, "committed", action="分析流程结束")
            if auto_report:
                paths = await self.generate_report(confirm=True, formats=formats)
                result.report_paths = [p.relative_to(self.paths.root).as_posix() for p in paths]
        except asyncio.CancelledError:
            result.cancelled = True
            self.bus.emit("run.cancelled", {}, level="warning", actor={"type": "scheduler", "id": "scheduler"})
        except Exception as exc:
            result.error = f"{type(exc).__name__}: {exc}"
            self.bus.emit(
                "run.error",
                {"error": result.error},
                level="error",
                actor={"type": "scheduler", "id": "scheduler"},
            )
        finally:
            self._running = False
        nodes = list(self.tree.nodes.values())
        result.nodes_total = len(nodes)
        result.committed = len([n for n in nodes if n.state == "committed"])
        result.failed = len([n for n in nodes if n.state == "failed"])
        result.pruned = len([n for n in nodes if n.pruned])
        result.tokens = sum(n.spent_tokens for n in nodes)
        result.cost_usd = round(sum(n.usd for n in nodes), 6)
        self.bus.emit(
            "run.finish",
            result.to_dict(),
            actor={"type": "scheduler", "id": "scheduler"},
            level="info" if not result.error else "error",
        )
        return result

    async def _apply_review(self, review: ReviewPayload) -> None:
        ops = []
        for op in review.ops:
            if isinstance(op, AddOp) and not self.config.branches.auto_add:
                continue
            if isinstance(op, PruneOp) and not self.config.branches.auto_prune:
                self.bus.emit(
                    "review.op.deferred",
                    {"op": "prune", "node": op.node, "reason": "auto_prune=false，需人工确认"},
                    level="warning",
                    actor={"type": "reviewer", "id": review.review_id},
                )
                continue
            if isinstance(op, RollbackOp):
                approved = await self.confirm("rollback", {"node": op.node, "to": op.to})
                if not approved:
                    continue
            ops.append(op)
        if not ops:
            return
        review.ops = ops
        try:
            self.ops.apply(review)
        except TreeOpError as exc:
            self.bus.emit(
                "review.invalid",
                {"review_id": review.review_id, "errors": exc.errors},
                level="warning",
                actor={"type": "reviewer", "id": review.review_id},
            )

    async def generate_report(
        self,
        *,
        confirm: bool = True,
        summary: str | None = None,
        formats: tuple[str, ...] = ("md", "html"),
    ) -> list[Path]:
        if confirm and not await self.confirm("final_report", {"case": self.case.id}):
            self.bus.emit(
                "report.deferred",
                {"reason": "等待人工确认"},
                level="warning",
                actor={"type": "reporter", "id": "report"},
            )
            return []
        evidence = [record.to_dict() for record in self.evidence.list()]
        data = self.report.build(self.case, self.tree, evidence, summary=summary)
        if summary is None:
            try:
                generated = await self.reporter.summarize(self.case, self.tree, data)
                if generated:
                    data.summary = generated
            except Exception:
                pass
        paths = self.report.write(data, formats=formats)
        self.bus.emit(
            "report.ready",
            {"files": [p.name for p in paths], "findings": len(data.findings)},
            actor={"type": "reporter", "id": "report"},
        )
        return paths

    def cancel(self, node_id: str | None = None) -> None:
        if node_id:
            event = self._cancel_events.get(node_id)
            if event:
                event.set()
            return
        for event in self._cancel_events.values():
            event.set()

    def close(self) -> None:
        self.workspace.close()


def create_orchestrator(
    case_dir: Path | str,
    *,
    providers: ProviderRegistry | None = None,
    confirm: ConfirmFn | None = None,
    auto_confirm: bool = False,
    config: AppConfig | None = None,
) -> Orchestrator:
    return Orchestrator(
        Path(case_dir),
        providers=providers,
        confirm=confirm,
        auto_confirm=auto_confirm,
        config=config,
    )
