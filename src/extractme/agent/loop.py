"""Agent execution loop: stream → tool calls → policy → execute → budget (DESIGN §4.2)."""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field
from typing import Any

from ..config.schema import AppConfig, CaseMeta
from ..events import EventBus
from ..ids import new_ulid
from ..orchestration.budget import BudgetState
from ..orchestration.tree import TreeNode
from ..providers.base import (
    ChatMessage,
    ChatRequest,
    ProviderError,
    ToolCall,
    ToolSchema,
    Usage,
    estimate_cost,
)
from ..providers.fake import extract_json
from ..providers.registry import ProviderRegistry
from ..tools.base import ToolContext, ToolRegistry
from .context import ContextBuilder


@dataclass(slots=True)
class Completion:
    text: str
    reasoning: str = ""
    usage: Usage = field(default_factory=Usage)
    model: str = ""
    finish_reason: str = ""


@dataclass(slots=True)
class AgentResult:
    node_id: str
    ok: bool = False
    final_text: str = ""
    steps: int = 0
    usage: Usage = field(default_factory=Usage)
    error: str | None = None
    review_requested: bool = False
    tool_ok: int = 0
    tool_fail: int = 0
    history: list[ChatMessage] = field(default_factory=list)
    cancelled: bool = False


class AgentRunner:
    def __init__(
        self,
        providers: ProviderRegistry,
        tools: ToolRegistry,
        config: AppConfig,
        *,
        bus: EventBus | None = None,
        ledger: Any = None,
        context_builder: ContextBuilder | None = None,
    ):
        self.providers = providers
        self.tools = tools
        self.config = config
        self.bus = bus
        self.ledger = ledger
        self.context_builder = context_builder

    def _emit(self, event_type: str, payload: dict[str, Any], *, level: str = "info") -> None:
        if self.bus is not None:
            self.bus.emit(
                event_type,
                payload,
                actor={"type": "branch", "id": payload.get("branch", "")},
                level=level,
            )

    async def run_worker(
        self,
        node: TreeNode,
        ctx: ToolContext,
        *,
        case: CaseMeta,
        evidence: list[dict[str, Any]],
        goal: str = "",
        tool_names: list[str] | None = None,
        max_steps: int | None = None,
        history: list[ChatMessage] | None = None,
    ) -> AgentResult:
        if self.context_builder is None:
            raise RuntimeError("ContextBuilder 未配置")
        provider, model = self.providers.for_role("worker")
        names = tool_names or node.tool_names or None
        schemas = self.tools.schemas(names)
        budget = BudgetState(
            tokens=node.budget_tokens or self.config.budget.default_tokens,
            usd=self.config.budget.default_usd,
            warn_at=self.config.budget.warn_at,
        )
        bundle = self.context_builder.build(
            role="worker",
            node=node,
            case=case,
            evidence=evidence,
            history=history,
        )
        messages = bundle.messages
        messages.append(ChatMessage(role="user", content=f"请开始执行节点 {node.id}：{node.title}。"))
        result = AgentResult(node_id=node.id, history=messages)
        steps = max_steps or 40
        self._emit(
            "agent.start",
            {"node_id": node.id, "branch": node.branch, "model": model, "steps": steps},
        )
        for step in range(1, steps + 1):
            if ctx.cancel.is_set():
                result.error = "CANCELLED"
                result.cancelled = True
                break
            if budget.exhausted:
                result.error = "BUDGET_EXCEEDED"
                break
            if budget.warning:
                self._emit(
                    "budget.warning",
                    {"branch": node.branch, "ratio": round(budget.ratio, 3), "node_id": node.id},
                    level="warning",
                )
            self._emit("agent.step", {"node_id": node.id, "branch": node.branch, "step": step})
            request = ChatRequest(
                model=model,
                messages=messages,
                tools=schemas,
                temperature=0.2,
                max_tokens=4096,
            )
            text_parts: list[str] = []
            reasoning_parts: list[str] = []
            calls: dict[int, dict[str, str]] = {}
            usage = Usage()
            finish = ""
            try:
                async for delta in provider.stream(request):
                    if delta.type == "text":
                        text_parts.append(delta.text)
                        self._emit(
                            "agent.delta",
                            {"node_id": node.id, "branch": node.branch, "text": delta.text},
                        )
                    elif delta.type == "reasoning":
                        reasoning_parts.append(delta.text)
                    elif delta.type == "tool_call":
                        slot = calls.setdefault(
                            delta.tool_index,
                            {"id": "", "name": "", "arguments": ""},
                        )
                        if delta.tool_id and not slot["id"]:
                            slot["id"] = delta.tool_id
                        if delta.tool_name and not slot["name"]:
                            slot["name"] = delta.tool_name
                        slot["arguments"] += delta.tool_args_delta
                    elif delta.type == "usage" and delta.usage:
                        usage = delta.usage
                    elif delta.type == "finish":
                        finish = delta.finish_reason
            except ProviderError as exc:
                result.error = f"PROVIDER: {exc}"
                self._emit(
                    "agent.error",
                    {"node_id": node.id, "branch": node.branch, "error": str(exc)},
                    level="error",
                )
                break
            if usage.total_tokens == 0:
                usage = Usage(
                    prompt_tokens=max(1, sum(len(m.content) for m in messages) // 4),
                    completion_tokens=max(1, (sum(len(p) for p in text_parts) + 1) // 4),
                )
                usage.total_tokens = usage.prompt_tokens + usage.completion_tokens
                usage.cost_usd = estimate_cost(model, usage.prompt_tokens, usage.completion_tokens)
            result.usage.add(usage)
            budget.add(usage)
            node.spent_tokens += usage.total_tokens
            node.usd += usage.cost_usd
            text = "".join(text_parts)
            tool_calls = [
                ToolCall(
                    id=slot["id"] or f"call_{step}_{index}",
                    name=slot["name"],
                    arguments=slot["arguments"] or "{}",
                )
                for index, slot in sorted(calls.items())
                if slot["name"]
            ]
            messages.append(
                ChatMessage(
                    role="assistant",
                    content=text,
                    tool_calls=tool_calls,
                    reasoning="".join(reasoning_parts),
                )
            )
            result.steps = step
            if not tool_calls:
                final_text = text.strip()
                if "<FINAL>" in final_text:
                    final_text = final_text.split("<FINAL>", 1)[1].strip()
                result.final_text = final_text
                result.ok = bool(result.final_text)
                if not result.ok:
                    result.error = "EMPTY_RESPONSE"
                break
            if step % max(1, self.config.branches.review_every_steps) == 0:
                result.review_requested = True
            tool_messages = await self._execute_tool_calls(tool_calls, ctx, node, result)
            messages.extend(tool_messages)
            self._emit(
                "agent.step.done",
                {
                    "node_id": node.id,
                    "branch": node.branch,
                    "step": step,
                    "tool_calls": len(tool_calls),
                    "tokens": usage.total_tokens,
                },
            )
            if finish == "length":
                result.error = "MAX_TOKENS"
        else:
            result.error = "MAX_STEPS"
        if result.error and not result.final_text:
            result.ok = False
        # A worker that never managed to execute a single tool has not
        # produced evidence, even if the model wrote a plausible summary.
        if result.ok and result.tool_fail > 0 and result.tool_ok == 0:
            result.ok = False
            result.error = "TOOL_FAILED"
        self._emit(
            "agent.finish",
            {
                "node_id": node.id,
                "branch": node.branch,
                "ok": result.ok,
                "steps": result.steps,
                "error": result.error,
                "tokens": result.usage.total_tokens,
                "cost_usd": result.usage.cost_usd,
            },
            level="info" if result.ok else "warning",
        )
        result.history = messages
        return result

    async def _execute_tool_calls(
        self,
        calls: list[ToolCall],
        ctx: ToolContext,
        node: TreeNode,
        result: AgentResult,
    ) -> list[ChatMessage]:
        prepared: list[tuple[int, ToolCall, Any]] = []
        for index, call in enumerate(calls):
            spec = self.tools.get(call.name)
            prepared.append((index, call, spec))
        read_only = [(i, c, s) for i, c, s in prepared if s is not None and s.read_only]
        writes = [(i, c, s) for i, c, s in prepared if s is None or not s.read_only]
        outputs: dict[int, dict[str, Any]] = {}

        async def run_one(index: int, call: ToolCall, spec: Any) -> None:
            if ctx.cancel.is_set():
                outputs[index] = {
                    "ok": False,
                    "error": {"code": "CANCELLED", "message": "分支已取消"},
                    "data": {},
                    "artifacts": [],
                    "warnings": [],
                }
                return
            outputs[index] = await self.tools.execute(call.name, call.arguments, ctx)
            if outputs[index]["ok"]:
                result.tool_ok += 1
            else:
                result.tool_fail += 1

        if read_only:
            semaphore = asyncio.Semaphore(4)

            async def limited(item: tuple[int, ToolCall, Any]) -> None:
                async with semaphore:
                    await run_one(*item)

            await asyncio.gather(*(limited(item) for item in read_only))
        for item in writes:
            await run_one(*item)
        messages: list[ChatMessage] = []
        for index, call, _ in prepared:
            envelope = outputs.get(
                index,
                {
                    "ok": False,
                    "error": {"code": "EXEC_FAILED", "message": "工具未执行"},
                    "data": {},
                    "artifacts": [],
                    "warnings": [],
                },
            )
            content = self._compact_result(ctx, call.name, envelope)
            messages.append(
                ChatMessage(
                    role="tool",
                    content=content,
                    tool_call_id=call.id,
                    name=call.name,
                )
            )
            for artifact in envelope.get("artifacts", []):
                if artifact not in node.artifacts:
                    node.artifacts.append(artifact)
        return messages

    @staticmethod
    def _compact_result(ctx: ToolContext, name: str, envelope: dict[str, Any]) -> str:
        raw = json.dumps(envelope, ensure_ascii=False)
        if len(raw) <= 8000:
            return raw
        path = ctx.paths.tool_output / f"{new_ulid()}-{name}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(raw, encoding="utf-8")
        rel = path.relative_to(ctx.paths.root).as_posix()
        preview = raw[:2000]
        compact = {
            "ok": envelope.get("ok", False),
            "summary": f"输出 {len(raw)} 字符，已落盘",
            "full_output": rel,
            "preview": preview,
            "artifacts": envelope.get("artifacts", []),
            "warnings": envelope.get("warnings", []),
        }
        return json.dumps(compact, ensure_ascii=False)

    # ---------------------------------------------------------- one-shot
    async def complete(
        self,
        *,
        role: str,
        messages: list[ChatMessage],
        tools: list[ToolSchema] | None = None,
        max_tokens: int = 4096,
        temperature: float = 0.1,
        response_format: dict[str, Any] | None = None,
    ) -> Completion:
        provider, model = self.providers.for_role(role)
        request = ChatRequest(
            model=model,
            messages=messages,
            tools=tools or [],
            temperature=temperature,
            max_tokens=max_tokens,
            response_format=response_format,
        )
        text: list[str] = []
        reasoning: list[str] = []
        usage = Usage()
        finish = ""
        async for delta in provider.stream(request):
            if delta.type == "text":
                text.append(delta.text)
            elif delta.type == "reasoning":
                reasoning.append(delta.text)
            elif delta.type == "usage" and delta.usage:
                usage = delta.usage
            elif delta.type == "finish":
                finish = delta.finish_reason
        return Completion(
            text="".join(text),
            reasoning="".join(reasoning),
            usage=usage,
            model=model,
            finish_reason=finish,
        )

    async def complete_json(
        self,
        *,
        role: str,
        messages: list[ChatMessage],
        schema_hint: str,
        retries: int = 1,
        max_tokens: int = 4096,
    ) -> tuple[dict[str, Any] | None, Completion]:
        completion = await self.complete(
            role=role,
            messages=messages,
            max_tokens=max_tokens,
            response_format={"type": "json_object"},
        )
        parsed = extract_json(completion.text)
        attempt = 0
        while parsed is None and attempt < retries:
            attempt += 1
            messages = [
                *messages,
                ChatMessage(role="assistant", content=completion.text),
                ChatMessage(
                    role="user",
                    content=(
                        "上一条输出不是合法 JSON。请只输出一个 JSON 对象，不要 markdown 代码围栏。"
                        f"必须满足：{schema_hint}"
                    ),
                ),
            ]
            completion = await self.complete(
                role=role,
                messages=messages,
                max_tokens=max_tokens,
                response_format={"type": "json_object"},
            )
            parsed = extract_json(completion.text)
        return parsed, completion
