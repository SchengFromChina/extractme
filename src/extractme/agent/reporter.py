"""Reporter role: turn structured findings into an executive summary.

The report body itself is rendered deterministically from evidence and tree
state; the LLM is only allowed to write the summary paragraph.  If the model
fails or returns no text, the template summary is kept.
"""

from __future__ import annotations

from ..config.schema import AppConfig, CaseMeta
from ..orchestration.tree import TreeService
from ..providers.base import ChatMessage
from ..report.service import ReportData
from .context import PromptLibrary
from .loop import AgentRunner


class Reporter:
    def __init__(self, runtime: AgentRunner, prompts: PromptLibrary, config: AppConfig):
        self.runtime = runtime
        self.prompts = prompts
        self.config = config

    async def summarize(self, case: CaseMeta, tree: TreeService, data: ReportData) -> str | None:
        import json

        variables = {
            "case_id": case.id,
            "case_title": case.name or case.id,
            "timezone": case.timezone,
            "generated_at": data.generated_at,
            "analyst": case.examiner or "未填写",
            "evidence_manifest": json.dumps(data.evidence[:20], ensure_ascii=False),
            "findings": json.dumps(
                [
                    {
                        "title": item.title,
                        "severity": item.severity,
                        "detail": item.detail[:1200],
                        "mitre": item.mitre,
                        "refs": item.evidence_refs[:4],
                    }
                    for item in data.findings
                ],
                ensure_ascii=False,
            ),
            "timeline": json.dumps(data.timeline[-30:], ensure_ascii=False),
            "iocs": json.dumps(data.iocs[:50], ensure_ascii=False),
            "tool_versions": json.dumps(data.tools, ensure_ascii=False),
            "limitations": "\n".join(data.limitations),
            "audit_summary": json.dumps(data.audit, ensure_ascii=False),
        }
        system = self.prompts.render("reporter", variables)
        user = (
            f"请为案件 {case.id} 写 120–250 字的执行摘要。只依据给定结构化数据，"
            "不要新增未出现的证据或结论；引用证据时保留路径/哈希摘要。"
        )
        try:
            completion = await self.runtime.complete(
                role="reporter",
                messages=[
                    ChatMessage(role="system", content=system),
                    ChatMessage(role="user", content=user),
                ],
                max_tokens=800,
                temperature=0.1,
            )
        except Exception:
            return None
        text = completion.text.strip()
        if not text:
            return None
        return text[:2000]
