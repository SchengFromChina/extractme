"""Report assembly and rendering (DESIGN.md §7.5)."""

from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from jinja2 import Environment, FileSystemLoader, select_autoescape

from ..audit.ledger import AuditLedger
from ..case import CasePaths
from ..config.schema import AppConfig, CaseMeta
from ..events import EventBus
from ..ids import utcnow_iso
from ..orchestration.tree import TreeService

TEMPLATE_DIR = Path(__file__).resolve().parent / "templates"
IOC_RE = re.compile(
    r"\b(?:\d{1,3}\.){3}\d{1,3}\b|"
    r"\b[a-fA-F0-9]{32}\b|\b[a-fA-F0-9]{40}\b|\b[a-fA-F0-9]{64}\b|"
    r"\b(?:[a-zA-Z0-9-]+\.)+[a-zA-Z]{2,}\b|"
    r"https?://[^\s\"'<>]+"
)
MITRE_RE = re.compile(r"\bT\d{4}(?:\.\d{3})?\b")


@dataclass(slots=True)
class Finding:
    title: str
    detail: str
    severity: str = "info"
    node_id: str = ""
    evidence_refs: list[dict[str, Any]] = field(default_factory=list)
    mitre: list[str] = field(default_factory=list)


@dataclass(slots=True)
class ReportData:
    case_id: str
    case_name: str
    examiner: str
    timezone: str
    goal: str
    generated_at: str
    summary: str
    evidence: list[dict[str, Any]] = field(default_factory=list)
    findings: list[Finding] = field(default_factory=list)
    iocs: list[dict[str, Any]] = field(default_factory=list)
    timeline: list[dict[str, Any]] = field(default_factory=list)
    tools: list[dict[str, Any]] = field(default_factory=list)
    mitre: list[str] = field(default_factory=list)
    limitations: list[str] = field(default_factory=list)
    audit: dict[str, Any] = field(default_factory=dict)
    tree: list[dict[str, Any]] = field(default_factory=list)
    stats: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["findings"] = [asdict(item) for item in self.findings]
        return data


def _severity(text: str) -> str:
    lowered = text.lower()
    if any(word in lowered for word in ("malfind", "注入", "c2", "backdoor", "ransom", "横向", "提权")):
        return "high"
    if any(word in lowered for word in ("可疑", "异常", "persistence", "持久化")):
        return "medium"
    return "info"


class ReportService:
    def __init__(
        self,
        paths: CasePaths,
        config: AppConfig,
        *,
        ledger: AuditLedger | None = None,
        bus: EventBus | None = None,
    ):
        self.paths = paths
        self.config = config
        self.ledger = ledger
        self.bus = bus
        self.env = Environment(
            loader=FileSystemLoader(str(TEMPLATE_DIR)),
            autoescape=select_autoescape(["html", "xml"]),
            trim_blocks=True,
            lstrip_blocks=True,
        )

    def build(
        self,
        case: CaseMeta,
        tree: TreeService,
        evidence: list[dict[str, Any]],
        *,
        summary: str | None = None,
        findings: list[Finding] | None = None,
        iocs: list[dict[str, Any]] | None = None,
    ) -> ReportData:
        nodes = list(tree.nodes.values())
        if findings is None:
            findings = []
            for node in nodes:
                if node.pruned or node.state not in {"committed", "superseded"}:
                    continue
                detail = node.final_text or node.action or node.title
                refs = list(node.artifacts[:6])
                if not refs:
                    refs = [
                        {"path": item.get("path"), "sha256": item.get("sha256"), "evidence_id": item.get("id")}
                        for item in evidence[:2]
                    ]
                mitre = sorted(set(MITRE_RE.findall(detail)) | set(MITRE_RE.findall(node.hypothesis)))
                findings.append(
                    Finding(
                        title=node.title,
                        detail=detail,
                        severity=_severity(detail),
                        node_id=node.id,
                        evidence_refs=refs,
                        mitre=mitre,
                    )
                )
        if iocs is None:
            iocs = self._collect_iocs(findings)
        timeline = [
            {
                "ts": node.ended_at or node.started_at or node.created_at,
                "node": node.id,
                "title": node.title,
                "state": node.state,
            }
            for node in nodes
            if node.started_at or node.ended_at
        ]
        timeline.sort(key=lambda item: item["ts"])
        tool_counts = self._tool_counts()
        mitre = sorted({code for finding in findings for code in finding.mitre})
        limitations = [
            "本报告由 ExtractMe 自动生成，必须由具备资质的检验人复核后使用。",
            "自动化结论不替代司法鉴定意见；证据原件与哈希清单为准。",
            "外部工具缺失或版本差异可能影响覆盖范围，详见工具清单。",
        ]
        failed = [node for node in nodes if node.state == "failed"]
        if failed:
            limitations.append(f"有 {len(failed)} 个节点失败，相关结论可能不完整。")
        if any(not finding.evidence_refs for finding in findings):
            limitations.append("部分发现未直接引用产物哈希，已标记为低置信度。")
        audit_info: dict[str, Any] = {}
        if self.ledger is not None:
            verify = self.ledger.verify()
            audit_info = {
                "records": verify.count,
                "chain_ok": verify.ok,
                "digest": self.ledger.digest(),
                "error": verify.error,
            }
        if summary is None:
            summary = (
                f"案件 {case.id} 共分析 {len(nodes)} 个节点，完成 "
                f"{len([n for n in nodes if n.state == 'committed'])} 个，失败 "
                f"{len(failed)} 个，产出 {len(findings)} 条发现、{len(iocs)} 个 IOC。"
            )
        return ReportData(
            case_id=case.id,
            case_name=case.name or case.id,
            examiner=case.examiner,
            timezone=case.timezone,
            goal=case.goal,
            generated_at=utcnow_iso(),
            summary=summary,
            evidence=evidence,
            findings=findings,
            iocs=iocs,
            timeline=timeline,
            tools=tool_counts,
            mitre=mitre,
            limitations=limitations,
            audit=audit_info,
            tree=[
                {
                    "id": node.id,
                    "title": node.title,
                    "state": node.state,
                    "score": node.score,
                    "branch": node.branch,
                    "checkpoint": node.checkpoint,
                }
                for node in nodes
            ],
            stats={
                "nodes": len(nodes),
                "committed": len([n for n in nodes if n.state == "committed"]),
                "failed": len(failed),
                "pruned": len([n for n in nodes if n.pruned]),
            },
        )

    def _tool_counts(self) -> list[dict[str, Any]]:
        if self.ledger is None:
            return []
        counts: dict[str, int] = {}
        for record in self.ledger.records():
            if record.get("action") == "tool.call":
                name = record.get("target", "unknown")
                counts[name] = counts.get(name, 0) + 1
        return [{"name": name, "calls": count} for name, count in sorted(counts.items())]

    def _collect_iocs(self, findings: list[Finding]) -> list[dict[str, Any]]:
        candidates: dict[str, dict[str, Any]] = {}
        for path in (self.paths.work / "artifacts" / "iocs.json", self.paths.work / "iocs.json"):
            if path.exists():
                try:
                    payload = json.loads(path.read_text(encoding="utf-8"))
                    if isinstance(payload, list):
                        items = payload
                    elif isinstance(payload, dict):
                        items = payload.get("iocs", [])
                    else:
                        items = []
                    for item in items:
                        if isinstance(item, dict) and item.get("value"):
                            candidates[str(item["value"])] = {
                                "value": str(item["value"]),
                                "type": item.get("type", "unknown"),
                                "source": item.get("source", path.name),
                            }
                        elif isinstance(item, str):
                            candidates[item] = {"value": item, "type": "unknown", "source": path.name}
                except (OSError, json.JSONDecodeError):
                    pass
        for finding in findings:
            for value in IOC_RE.findall(finding.detail):
                if value not in candidates:
                    candidates[value] = {"value": value, "type": "extracted", "source": finding.node_id}
        return list(candidates.values())[:200]

    def render_markdown(self, data: ReportData) -> str:
        template = self.env.get_template("report.md.j2")
        return template.render(report=data, findings=data.findings, findings_json=json.dumps(
            [asdict(f) for f in data.findings], ensure_ascii=False, indent=2
        ))

    def render_html(self, data: ReportData) -> str:
        template = self.env.get_template("report.html.j2")
        return template.render(report=data, findings=data.findings)

    def write(self, data: ReportData, *, formats: tuple[str, ...] = ("md", "html")) -> list[Path]:
        self.paths.reports.mkdir(parents=True, exist_ok=True)
        outputs: list[Path] = []
        if "md" in formats:
            path = self.paths.reports / f"{data.case_id}-report.md"
            path.write_text(self.render_markdown(data), encoding="utf-8")
            outputs.append(path)
        if "html" in formats:
            path = self.paths.reports / f"{data.case_id}-report.html"
            path.write_text(self.render_html(data), encoding="utf-8")
            outputs.append(path)
        if self.bus is not None:
            self.bus.emit(
                "report.rendered",
                {"case": data.case_id, "files": [p.name for p in outputs], "findings": len(data.findings)},
                actor={"type": "reporter", "id": "report"},
            )
        if self.ledger is not None:
            for path in outputs:
                import hashlib

                self.ledger.append(
                    "report.render",
                    path.relative_to(self.paths.root).as_posix(),
                    actor={"type": "reporter", "id": "report"},
                    after={"sha256": hashlib.sha256(path.read_bytes()).hexdigest()},
                    detail={"format": path.suffix.lstrip(".")},
                )
        return outputs
