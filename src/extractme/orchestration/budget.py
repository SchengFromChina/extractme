"""Token / cost budgets (DESIGN.md §5.10)."""

from __future__ import annotations

from dataclasses import dataclass

from ..config.schema import AppConfig, BudgetSection
from ..providers.base import Usage


@dataclass(slots=True)
class BudgetState:
    tokens: int
    usd: float
    spent_tokens: int = 0
    spent_usd: float = 0.0
    warn_at: float = 0.8

    @property
    def token_ratio(self) -> float:
        return self.spent_tokens / self.tokens if self.tokens else 0.0

    @property
    def usd_ratio(self) -> float:
        return self.spent_usd / self.usd if self.usd else 0.0

    @property
    def ratio(self) -> float:
        return max(self.token_ratio, self.usd_ratio)

    @property
    def exhausted(self) -> bool:
        return self.spent_tokens >= self.tokens or self.spent_usd >= self.usd

    @property
    def warning(self) -> bool:
        return self.ratio >= self.warn_at

    def add(self, usage: Usage) -> None:
        self.spent_tokens += usage.total_tokens
        self.spent_usd += usage.cost_usd


class BudgetExceeded(RuntimeError):
    def __init__(self, state: BudgetState, message: str = "预算耗尽"):
        super().__init__(message)
        self.state = state


def budget_for(config: AppConfig, tokens: int | None = None, usd: float | None = None) -> BudgetState:
    section: BudgetSection = config.budget
    return BudgetState(
        tokens=tokens or section.default_tokens,
        usd=usd or section.default_usd,
        warn_at=section.warn_at,
    )
