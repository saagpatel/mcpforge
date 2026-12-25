"""The schema that goes to a model provider asks for no SafeForge field."""

from __future__ import annotations

import json

import pytest
from anthropic import transform_schema
from openai.lib._pydantic import to_strict_json_schema

from mcpforge.models import SAFEFORGE_FIELDS, ServerPlan, ToolDef


def _names(node: object) -> set[str]:
    """Every property name anywhere in a schema."""
    if isinstance(node, dict):
        found = (
            set(node.get("properties", {})) if isinstance(node.get("properties"), dict) else set()
        )
        return found.union(*(_names(value) for value in node.values()))
    if isinstance(node, list):
        return set().union(*(_names(value) for value in node))
    return set()


@pytest.mark.parametrize(
    "schema",
    [
        lambda: ServerPlan.model_json_schema(),  # the default, as OpenRouter's client sends it
        lambda: to_strict_json_schema(ServerPlan),  # OpenAI and OpenRouter parse
        lambda: transform_schema(ServerPlan.model_json_schema()),  # Anthropic parse
    ],
    ids=["pydantic", "openai-strict", "anthropic"],
)
def test_the_plan_schema_has_no_safeforge_field(schema) -> None:
    names = _names(schema())
    assert "retry_safe" in names and "failure_contract" in names
    assert not names & set(SAFEFORGE_FIELDS)


def test_a_plan_with_the_fields_still_keeps_them() -> None:
    tool = ToolDef(
        name="t", description="d", params=[], permissions=["network"], open_world_hint=True
    )
    again = ToolDef.model_validate(json.loads(tool.model_dump_json()))
    assert again.permissions == ["network"] and again.open_world_hint is True
