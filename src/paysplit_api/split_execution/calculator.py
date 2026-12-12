from dataclasses import dataclass
from datetime import datetime
from decimal import ROUND_DOWN, Decimal
from typing import Literal
from uuid import UUID

from paysplit_api.split_rules.models import AllocationMethod, DestinationType

PreviewStatus = Literal[
    "planned",
    "skipped_insufficient_funds",
    "skipped_destination_unavailable",
    "skipped_rounded_to_zero",
    "skipped_provider_unavailable",
    "skipped_financial_eligibility",
]
ExecutionBlockReason = Literal["provider_unavailable", "financial_eligibility_required"]


@dataclass(frozen=True)
class AllocationRuleInput:
    id: UUID
    name: str
    destination_type: DestinationType
    destination_id: UUID
    destination_name: str
    destination_category: str
    allocation_method: AllocationMethod
    amount_minor: int | None
    percentage: Decimal | None
    priority: int
    created_at: datetime
    destination_available: bool
    execution_block_reason: ExecutionBlockReason | None = None


@dataclass(frozen=True)
class PlannedAllocation:
    rule_id: UUID
    rule_name: str
    destination_type: DestinationType
    destination_id: UUID
    destination_name: str
    destination_category: str
    priority: int
    requested_amount_minor: int
    available_before_minor: int
    planned_amount_minor: int
    status: PreviewStatus


@dataclass(frozen=True)
class SplitAllocationPreview:
    salary_amount_minor: int
    total_planned_amount_minor: int
    remaining_amount_minor: int
    allocations: tuple[PlannedAllocation, ...]


def _requested_amount(rule: AllocationRuleInput, salary_amount_minor: int) -> int:
    if rule.allocation_method == "fixed_amount":
        if rule.amount_minor is None:
            raise RuntimeError("Fixed-amount split rule is missing its amount")
        return rule.amount_minor
    if rule.allocation_method == "percentage":
        if rule.percentage is None:
            raise RuntimeError("Percentage split rule is missing its percentage")
        exact_amount = Decimal(salary_amount_minor) * rule.percentage / Decimal(100)
        return int(exact_amount.to_integral_value(rounding=ROUND_DOWN))
    raise RuntimeError(f"Unsupported split-rule allocation method: {rule.allocation_method}")


def calculate_split_preview(
    salary_amount_minor: int,
    rules: list[AllocationRuleInput],
    *,
    available_amount_minor: int | None = None,
) -> SplitAllocationPreview:
    """Plan priority-ordered allocations without changing financial records."""
    if salary_amount_minor <= 0:
        raise ValueError("Salary amount must be positive")

    remaining_amount_minor = (
        salary_amount_minor
        if available_amount_minor is None
        else available_amount_minor
    )
    if remaining_amount_minor < 0:
        raise ValueError("Available amount cannot be negative")
    planned_amount_minor = 0
    allocations: list[PlannedAllocation] = []
    for rule in sorted(rules, key=lambda item: (item.priority, item.created_at, str(item.id))):
        requested_amount_minor = _requested_amount(rule, salary_amount_minor)
        available_before_minor = remaining_amount_minor

        if rule.execution_block_reason == "financial_eligibility_required":
            status: PreviewStatus = "skipped_financial_eligibility"
            planned_for_rule = 0
        elif not rule.destination_available:
            status: PreviewStatus = "skipped_destination_unavailable"
            planned_for_rule = 0
        elif requested_amount_minor == 0:
            status = "skipped_rounded_to_zero"
            planned_for_rule = 0
        elif requested_amount_minor > available_before_minor:
            status = "skipped_insufficient_funds"
            planned_for_rule = 0
        elif rule.execution_block_reason == "provider_unavailable":
            status = "skipped_provider_unavailable"
            planned_for_rule = 0
        else:
            status = "planned"
            planned_for_rule = requested_amount_minor
            remaining_amount_minor -= planned_for_rule
            planned_amount_minor += planned_for_rule

        allocations.append(
            PlannedAllocation(
                rule_id=rule.id,
                rule_name=rule.name,
                destination_type=rule.destination_type,
                destination_id=rule.destination_id,
                destination_name=rule.destination_name,
                destination_category=rule.destination_category,
                priority=rule.priority,
                requested_amount_minor=requested_amount_minor,
                available_before_minor=available_before_minor,
                planned_amount_minor=planned_for_rule,
                status=status,
            )
        )

    return SplitAllocationPreview(
        salary_amount_minor=salary_amount_minor,
        total_planned_amount_minor=planned_amount_minor,
        remaining_amount_minor=remaining_amount_minor,
        allocations=tuple(allocations),
    )
