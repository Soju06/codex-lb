"""Operator-calibrated budgets in the enclosing limit's units."""

from typing import Annotated

from pydantic import ConfigDict, Field, StringConstraints

from app.modules.shared.schemas import DashboardModel

PlanName = Annotated[str, StringConstraints(min_length=1, max_length=128, pattern=r"^\S+$")]
Capacity = Annotated[int, Field(strict=True, gt=0, le=2**63 - 1)]


class PoolShare(DashboardModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    percent: int = Field(strict=True, ge=1, le=100)
    capacity_by_plan: dict[PlanName, Capacity] = Field(min_length=1, max_length=128)

    def ceiling(self, counts: dict[str, int], maximum: int) -> int:
        total = sum(self.capacity_by_plan.get(plan, 0) * count for plan, count in counts.items())
        return min(maximum, total * self.percent // 100)
