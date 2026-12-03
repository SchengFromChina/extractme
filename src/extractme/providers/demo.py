"""Offline demo provider used by ``--fake`` and TUI smoke tests.

It follows the same streaming/tool-call path as a real model: the planner emits
a JSON plan, workers call ``ws_status`` once and then finish, and the reviewer
returns an empty op list.
"""

from __future__ import annotations

import json

from ..config.schema import AppConfig, ModelRoles
from .base import ChatRequest, ToolCall
from .fake import FakeProvider, FakeTurn
from .registry import ProviderRegistry


def demo_responder(req: ChatRequest) -> FakeTurn:
    system = req.messages[0].content if req.messages else ""
    last_role = req.messages[-1].role if req.messages else ""
    if "# ExtractMe Planner" in system:
        return FakeTurn(
            text=json.dumps(
                {
                    "nodes": [
                        {
                            "title": "证据与工作区检查",
                            "goal": "检查证据清单、工作区版本与可用工具。",
                            "acceptance": "输出证据清单与工作区状态。",
                            "skill": "chain-of-custody",
                            "tools": ["evidence.list", "ws_status", "read"],
                            "budget_tokens": 30000,
                        },
                        {
                            "title": "初筛与 IOC 提取",
                            "goal": "对可用证据做初筛，提取 IOC 与可疑线索。",
                            "acceptance": "形成可复核的发现列表。",
                            "skill": "disk-image-triage",
                            "tools": ["ws_status", "strings", "ioc.extract", "read"],
                            "budget_tokens": 40000,
                        },
                        {
                            "title": "时间线关联",
                            "goal": "合并工件时间线并标注矛盾。",
                            "acceptance": "时间线带证据引用。",
                            "skill": "timeline-correlation",
                            "tools": ["ws_status", "grep", "read"],
                            "budget_tokens": 30000,
                        },
                        {
                            "title": "报告汇总",
                            "goal": "汇总发现、IOC 与局限性。",
                            "acceptance": "报告含 evidence_ref。",
                            "skill": "report-writing",
                            "tools": ["read", "glob"],
                            "budget_tokens": 20000,
                        },
                    ]
                },
                ensure_ascii=False,
            )
        )
    if "# ExtractMe Reviewer" in system:
        return FakeTurn(
            text=json.dumps(
                {
                    "review_id": "",
                    "tree_revision": 0,
                    "summary": "离线演示：所有节点完成，未触发树操作。",
                    "evidence": [],
                    "scores": {},
                    "ops": [],
                },
                ensure_ascii=False,
            )
        )
    if last_role == "tool":
        return FakeTurn(
            text=(
                "<FINAL> 离线演示完成：已检查工作区状态。"
                "证据引用：work/notes/findings.md（示例，实际运行由工具产出）。"
            )
        )
    return FakeTurn(
        tool_calls=[
            ToolCall(
                id="call_ws_status",
                name="ws_status",
                arguments=json.dumps({"path": None}),
            )
        ]
    )


def demo_provider() -> FakeProvider:
    return FakeProvider(responder=demo_responder)


def demo_registry(config: AppConfig) -> tuple[AppConfig, ProviderRegistry]:
    fake_config = config.model_copy(
        update={
            "default": ModelRoles(
                planner="fake/fake",
                worker="fake/fake",
                reviewer="fake/fake",
                reporter="fake/fake",
            )
        }
    )
    return fake_config, ProviderRegistry(fake_config, providers={"fake": demo_provider()})
