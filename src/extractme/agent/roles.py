"""Planner / Reviewer / Reporter role implementations (DESIGN.md §4.1, §5.3–5.9)."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

from ..config.schema import AppConfig, CaseMeta
from ..events import EventBus
from ..orchestration.scoring import choose_winner, heuristic_score
from ..orchestration.tree import TreeNode, TreeService
from ..orchestration.tree_ops import AddOp, PruneOp, ReviewPayload, SwitchOp
from ..providers.base import ChatMessage, decode_tool_name
from .context import PromptLibrary
from .loop import AgentRunner


@dataclass(slots=True)
class PlanNode:
    title: str
    goal: str
    acceptance: str = ""
    skill: str = ""
    tools: list[str] = field(default_factory=list)
    budget_tokens: int = 160_000


class Planner:
    def __init__(self, runtime: AgentRunner, prompts: PromptLibrary, config: AppConfig):
        self.runtime = runtime
        self.prompts = prompts
        self.config = config

    def heuristic(self, case: CaseMeta, evidence: list[dict[str, Any]]) -> list[PlanNode]:
        kinds = {str(item.get("kind", "")).lower() for item in evidence}
        nodes: list[PlanNode] = []
        if not evidence:
            nodes.append(
                PlanNode(
                    title="证据登记与校验",
                    goal="登记案件证据，计算 SHA-256，验证格式与完整性。",
                    acceptance="每条证据有 ID、路径、哈希与大小；验证通过。",
                    skill="chain-of-custody",
                    tools=["evidence.add", "evidence.list", "evidence.verify", "hash.file"],
                )
            )
        else:
            nodes.append(
                PlanNode(
                    title="证据完整性校验",
                    goal="校验全部证据的哈希与大小，建立证据基线。",
                    acceptance="evidence.verify 全部通过，异常有记录。",
                    skill="chain-of-custody",
                    tools=["evidence.list", "evidence.verify", "hash.file"],
                )
            )
        if "memory" in kinds:
            nodes.append(
                PlanNode(
                    title="内存初筛",
                    goal="识别内存镜像 OS/符号，运行 pslist/pstree/netscan/malfind 初筛。",
                    acceptance="进程/网络/注入区域表已产出，可疑 PID 有证据引用。",
                    skill="memory-triage",
                    tools=["mem.run", "mem.symbols", "strings", "yara.scan"],
                )
            )
        if kinds & {"raw", "ewf", "vmdk", "vhd"}:
            nodes.append(
                PlanNode(
                    title="磁盘镜像初筛",
                    goal="枚举分区与文件系统，列出目录并提取关键工件，生成时间线。",
                    acceptance="分区表、文件系统、关键目录与时间线已产出。",
                    skill="disk-image-triage",
                    tools=["disk.partitions", "disk.fsstat", "disk.ls", "disk.extract", "disk.timeline"],
                )
            )
        if kinds & {"pcap", "pcapng"}:
            nodes.append(
                PlanNode(
                    title="PCAP 初筛",
                    goal="统计会话/DNS/HTTP，导出对象并定位可疑 C2。",
                    acceptance="会话表、DNS/HTTP 对象与可疑连接有证据引用。",
                    skill="pcap-triage",
                    tools=["pcap.summary", "pcap.flows", "pcap.objects", "ioc.extract"],
                )
            )
        if kinds & {"evtx", "registry", "pe", "elf"}:
            nodes.append(
                PlanNode(
                    title="Windows/恶意样本工件分析",
                    goal="解析 EVTX/注册表/PE，提取 IOC 并做 YARA 扫描。",
                    acceptance="关键事件、IOC 与 YARA 命中已产出并引用。",
                    skill="windows-artifacts" if "pe" not in kinds else "malware-static-triage",
                    tools=["win.evtx", "win.registry", "yara.scan", "ioc.extract", "rev.analyze"],
                )
            )
        nodes.append(
            PlanNode(
                title="关联分析与时间线",
                goal="合并多源时间线，检查矛盾，关联进程/网络/文件工件。",
                acceptance="时间线与关联结论有证据引用，矛盾已标注。",
                skill="timeline-correlation",
                tools=["read", "grep", "glob", "ws_status"],
            )
        )
        nodes.append(
            PlanNode(
                title="报告生成",
                goal="汇总发现、IOC、时间线、MITRE 映射与局限性，生成报告。",
                acceptance="报告每条结论有 evidence_ref，已通过人工确认。",
                skill="report-writing",
                tools=["read", "glob", "report.render"],
                budget_tokens=30_000,
            )
        )
        return nodes[:7]

    async def plan(
        self,
        case: CaseMeta,
        evidence: list[dict[str, Any]],
        goal: str,
    ) -> tuple[list[PlanNode], str]:
        evidence_manifest = "\n".join(
            f"- {item.get('id')} {item.get('path')} {item.get('sha256', '')[:16]} {item.get('kind')}"
            for item in evidence
        ) or "（无证据）"
        variables = {
            "case_id": case.id,
            "case_title": case.name or case.id,
            "goal": goal or case.goal,
            "case_brief": (
                f"案件 {case.id} / {case.name}；目标：{goal or case.goal}；"
                f"证据 {len(evidence)} 项；时区 {case.timezone}"
            ),
            "evidence_manifest": evidence_manifest,
            "evidence_count": len(evidence),
            "evidence_kinds": ", ".join(sorted({str(e.get("kind", "")) for e in evidence})),
            "tool_catalog": "（见系统工具列表）",
            "skills": "（按证据类型匹配）",
            "max_nodes": 7,
            "max_depth": self.config.branches.max_depth,
        }
        system = self.prompts.render("planner", variables)
        user = (
            f"案件目标：{goal or case.goal}\n"
            f"证据：\n"
            + "\n".join(f"- {e.get('id')} {e.get('path')} ({e.get('kind')})" for e in evidence)
            + "\n请输出节点计划 JSON。"
        )
        messages = [
            ChatMessage(role="system", content=system),
            ChatMessage(role="user", content=user),
        ]
        try:
            parsed, completion = await self.runtime.complete_json(
                role="planner",
                messages=messages,
                schema_hint='{"nodes":[{"title":"...","goal":"...","acceptance":"...","skill":"...","tools":["..."],"budget_tokens":160000}]}',
            )
        except Exception as exc:
            self.runtime._emit(
                "planner.fallback",
                {"error": f"{type(exc).__name__}: {exc}"},
                level="warning",
            )
            return self.heuristic(case, evidence), ""
        if not parsed or not isinstance(parsed.get("nodes"), list):
            return self.heuristic(case, evidence), completion.text
        nodes: list[PlanNode] = []
        for raw in parsed["nodes"][:7]:
            if not isinstance(raw, dict) or not raw.get("title"):
                continue
            tools = [
                decode_tool_name(str(t))
                for t in (raw.get("tools") or [])
                if isinstance(t, str)
            ]
            # A disk worker must be able to re-derive partition offsets from
            # the image itself; otherwise chained nodes are forced to guess.
            if any(tool.startswith("disk.") for tool in tools):
                for required in ("disk.partitions", "disk.fsstat", "disk.ls"):
                    if required not in tools:
                        tools.append(required)
            nodes.append(
                PlanNode(
                    title=str(raw.get("title"))[:80],
                    goal=str(raw.get("goal") or raw.get("title"))[:1000],
                    acceptance=str(raw.get("acceptance") or "")[:1000],
                    skill=str(raw.get("skill") or ""),
                    tools=tools[:12],
                    budget_tokens=max(160_000, min(240_000, int(raw.get("budget_tokens") or 160_000))),
                )
            )
        if len(nodes) < 2:
            return self.heuristic(case, evidence), completion.text
        return nodes, completion.text


class Reviewer:
    def __init__(
        self,
        runtime: AgentRunner,
        prompts: PromptLibrary,
        config: AppConfig,
        tree: TreeService,
        *,
        bus: EventBus | None = None,
    ):
        self.runtime = runtime
        self.prompts = prompts
        self.config = config
        self.tree = tree
        self.bus = bus

    async def review(
        self,
        case: CaseMeta,
        evidence: list[dict[str, Any]],
        *,
        trigger: str = "node_complete",
        scores: dict[str, float] | None = None,
    ) -> ReviewPayload:
        current_scores = scores or {
            node.id: heuristic_score(node) for node in self.tree.nodes.values() if not node.pruned
        }
        evidence_index = "\n".join(
            f"- {item.get('id')} {item.get('path')} {item.get('sha256', '')[:16]}"
            for item in evidence
        ) or "（无证据）"
        remaining = max(
            0,
            sum(node.budget_tokens - node.spent_tokens for node in self.tree.nodes.values() if not node.pruned),
        )
        variables = {
            "case_id": case.id,
            "tree_revision": self.tree.revision,
            "tree_summary": self.tree.summary(),
            "scores_json": json.dumps(current_scores, ensure_ascii=False),
            "trigger": trigger,
            "review_id": "待分配",
            "evidence_index": evidence_index,
            "budget_remaining": remaining,
            "max_fanout": self.config.branches.max_fanout,
            "max_live": self.config.branches.max_live,
            "max_depth": self.config.branches.max_depth,
            "max_switches": self.config.branches.max_switches,
            "switch_margin": self.config.branches.switch_margin,
        }
        system = self.prompts.render("reviewer", variables)
        user = (
            f"触发原因: {trigger}\n"
            f"tree_revision: {self.tree.revision}\n"
            f"评分（候选）: {json.dumps(current_scores, ensure_ascii=False)}\n"
            f"树摘要:\n{self.tree.summary()}\n"
            f"证据引用（必须来自真实产物）:\n"
            + "\n".join(
                f"- {item.get('id')} {item.get('path')} {str(item.get('sha256', ''))[:16]}"
                for item in evidence
            )
            + "\n请输出 review JSON（add/prune/rollback/switch/note）。"
        )
        try:
            parsed, _completion = await self.runtime.complete_json(
                role="reviewer",
                messages=[ChatMessage(role="system", content=system), ChatMessage(role="user", content=user)],
                schema_hint='{"review_id":"R1","tree_revision":0,"summary":"","evidence":[],"scores":{},"ops":[]}',
            )
        except Exception as exc:
            self.runtime._emit(
                "reviewer.fallback",
                {"error": f"{type(exc).__name__}: {exc}"},
                level="warning",
            )
            return self.heuristic_review(case, evidence, current_scores, trigger)
        if parsed:
            try:
                parsed.setdefault("review_id", self.tree.next_review_id())
                parsed["tree_revision"] = self.tree.revision
                payload = ReviewPayload.model_validate(parsed)
                if payload.scores:
                    current_scores.update(payload.scores)
                return payload
            except Exception:
                pass
        return self.heuristic_review(case, evidence, current_scores, trigger)

    def heuristic_review(
        self,
        case: CaseMeta,
        evidence: list[dict[str, Any]],
        scores: dict[str, float],
        trigger: str,
    ) -> ReviewPayload:
        ops: list[Any] = []
        live = [node for node in self.tree.nodes.values() if not node.pruned]
        failed = [node for node in live if node.state == "failed"]
        if failed and self.config.branches.auto_add:
            target = failed[0]
            parent = target.id if target.id != self.tree.root else self.tree.root
            if parent:
                parent_node = self.tree.nodes.get(parent)
                remaining = (
                    parent_node.budget_tokens - parent_node.spent_tokens if parent_node else 0
                )
                if remaining >= 20_000:
                    ops.append(
                        AddOp(
                            parent=parent,
                            count=1,
                            hypothesis=f"替代路径：{target.title} 失败后补充证据与工具链",
                            budget_tokens=min(40_000, remaining),
                        )
                    )
        if self.config.branches.auto_prune:
            for node in failed:
                if not self.tree.unique_live(node.id):
                    ops.append(PruneOp(node=node.id, reason="节点失败且已有替代分支", keep_artifacts=True))
        siblings = [node for node in live if node.parent and node.score is not None]
        if siblings:
            grouped: dict[str, list[TreeNode]] = {}
            for node in siblings:
                grouped.setdefault(node.parent or "", []).append(node)
            for _parent_id, group in grouped.items():
                group_scores = {node.id: node.score or 0.0 for node in group}
                winner = choose_winner(group_scores, margin=self.config.branches.switch_margin)
                if winner:
                    for node in group:
                        if node.id != winner and node.state == "committed":
                            ops.append(
                                SwitchOp.model_validate(
                                    {
                                        "from": node.id,
                                        "to": winner,
                                        "reason": "评分领先超过阈值",
                                    }
                                )
                            )
                            break
        return ReviewPayload(
            review_id=self.tree.next_review_id(),
            tree_revision=self.tree.revision,
            summary=f"启发式评审（{trigger}）：{len(live)} 个存活节点，{len(failed)} 个失败。",
            evidence=[f"{item.get('id')}:{item.get('sha256', '')[:16]}" for item in evidence[:10]],
            scores=scores,
            ops=ops,
        )
