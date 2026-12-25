"""Deterministic failure semantics for generated tools."""

from collections import Counter

from mcpforge.contracts import default_contract
from mcpforge.models import ServerPlan


def plan_declares_contracts(plan: ServerPlan) -> bool:
    """Whether any tool opts the plan into failure artifacts."""
    return any(
        tool.failure_contract is not None or tool.pagination is not None for tool in plan.tools
    )


def effective_contracts(plan: ServerPlan) -> dict[str, dict[str, bool]]:
    """Return each tool's contract by name, refusing names that would share one."""
    counts = Counter(tool.name for tool in plan.tools)
    repeated = sorted(name for name, count in counts.items() if count > 1)
    if repeated:
        raise ValueError(
            f"tool names must be unique, but several tools are named {', '.join(repeated)}; "
            "they would share one failure contract and its retry permission. Rename one: "
            "with --interactive, or through its operationId in the OpenAPI file"
        )
    return {
        tool.name: (tool.failure_contract or default_contract(tool)).model_dump()
        for tool in plan.tools
    }


def check_tool_names(plan: ServerPlan) -> None:
    """Refuse before the model calls what effective_contracts refuses when writing."""
    if plan_declares_contracts(plan):
        effective_contracts(plan)
