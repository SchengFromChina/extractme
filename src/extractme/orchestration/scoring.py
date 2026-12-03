"""Reviewer rubric (DESIGN.md §5.9)."""

from __future__ import annotations

from .tree import TreeNode


def score(
    *,
    evidence_coverage: float,
    correctness: float,
    reproducibility: float,
    normalized_cost: float,
) -> float:
    value = (
        0.35 * evidence_coverage
        + 0.30 * correctness
        + 0.20 * reproducibility
        + 0.15 * (1 - min(1.0, max(0.0, normalized_cost)))
    )
    return round(max(0.0, min(1.0, value)), 4)


def heuristic_score(node: TreeNode, *, tool_ok: int = 0, tool_fail: int = 0, artifacts: int = 0) -> float:
    coverage = min(1.0, (artifacts + len(node.artifacts) + (1 if node.final_text else 0)) / 4)
    correctness = 1.0 if node.state == "committed" and not node.error else (0.55 if not node.error else 0.15)
    if tool_fail:
        correctness *= max(0.2, 1 - tool_fail / max(1, tool_ok + tool_fail))
    reproducibility = 0.9 if any("script" in (a.get("path") or "") for a in node.artifacts) else 0.65
    cost = (node.spent_tokens / node.budget_tokens) if node.budget_tokens else 0.0
    return score(
        evidence_coverage=coverage,
        correctness=correctness,
        reproducibility=reproducibility,
        normalized_cost=cost,
    )


def choose_winner(scores: dict[str, float], *, margin: float = 0.12) -> str | None:
    if not scores:
        return None
    ranked = sorted(scores.items(), key=lambda item: item[1], reverse=True)
    if len(ranked) == 1:
        return ranked[0][0]
    if ranked[0][1] - ranked[1][1] >= margin:
        return ranked[0][0]
    return None
