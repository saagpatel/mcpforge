"""Deterministic failure semantics for generated tools."""

from collections import Counter

from mcpforge.contracts import default_contract
from mcpforge.models import ServerPlan


def _refuse_repeated_names(plan: ServerPlan) -> None:
    counts = Counter(tool.name for tool in plan.tools)
    repeated = sorted(name for name, count in counts.items() if count > 1)
    if repeated:
        raise ValueError(
            f"tool names must be unique, but several tools are named {', '.join(repeated)}; "
            "they would share one failure contract and its retry permission. Rename one: "
            "with --interactive, or through its operationId in the OpenAPI file"
        )


def check_tool_names(plan: ServerPlan) -> None:
    """Refuse early what effective_contracts would refuse after generation."""
    if plan_declares_contracts(plan):
        _refuse_repeated_names(plan)


def effective_contracts(plan: ServerPlan) -> dict[str, dict[str, bool]]:
    """Return each tool's contract by name, refusing names that would share one."""
    _refuse_repeated_names(plan)
    return {
        tool.name: (tool.failure_contract or default_contract(tool)).model_dump()
        for tool in plan.tools
    }


def plan_declares_contracts(plan: ServerPlan) -> bool:
    """Whether any tool opts the plan into failure artifacts."""
    return any(
        tool.failure_contract is not None or tool.pagination is not None for tool in plan.tools
    )
