"""Deterministic runners for the packaged upstream failure scenarios."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import sys
import tempfile
from pathlib import Path
from typing import Any

from mcpforge.failure.codegen import generate_server
from mcpforge.failure.runtime_py import call_upstream
from mcpforge.models import ServerPlan, ToolDef

UPSTREAMS_DIR = Path(__file__).with_name("upstreams")
SERVER_TYPES = ("python-single", "python-multi")


def load_upstreams() -> list[dict[str, Any]]:
    """Load the sorted, packaged fixture descriptors."""
    upstreams = [
        json.loads(path.read_text(encoding="utf-8")) for path in UPSTREAMS_DIR.glob("*.json")
    ]
    return sorted(upstreams, key=lambda upstream: upstream["name"])


def normalize_result(result: dict[str, Any]) -> dict[str, Any]:
    """Keep only the stable MCP outcome envelope fields."""
    failure = result.get("failure")
    normalized_failure = None
    if failure is not None:
        normalized_failure = {
            "kind": failure["kind"],
            "retryable": failure["retryable"],
            "partial_result": failure["partial_result"],
            "detail": failure["detail"],
        }
    return {
        "status": result["status"],
        "failure": normalized_failure,
        "items": result.get("items", []),
    }


async def _run_python(upstream: dict[str, Any]) -> dict[str, Any]:
    descriptor = json.loads(json.dumps(upstream))
    try:
        result = await call_upstream(
            descriptor,
            descriptor["contract"],
            timeout_s=0.025,
        )
    except asyncio.CancelledError:
        # MCP cancellation has no response. The fixture runner observes the
        # runtime's recorded envelope so that its semantics stay testable.
        result = descriptor.get("_cancelled_outcome")
        if result is None:
            raise AssertionError(
                "runtime re-raised cancellation without recording its fixture outcome"
            )
    return normalize_result(result)


def run_python_fixture(upstream: dict[str, Any]) -> dict[str, Any]:
    """Run one descriptor against the self-contained Python runtime."""
    return asyncio.run(_run_python(upstream))


def run_fixture(
    server_type: str,
    upstream: dict[str, Any],
) -> dict[str, Any]:
    """Run one upstream fixture for a generated server type.

    The server is generated into a temporary folder and runs the exact vendored
    runtime in-process.
    """
    if server_type not in SERVER_TYPES:
        raise ValueError(f"unsupported server type: {server_type}")
    tool_name = "fixture_tool"
    plan = ServerPlan(
        name="Failure Fixture",
        description="Synthetic upstream failure semantics fixture.",
        tools=[
            ToolDef(
                name=tool_name,
                description="Run one synthetic upstream descriptor.",
                params=[],
                failure_contract=upstream["contract"],
            )
        ],
    )
    with tempfile.TemporaryDirectory(prefix="mcpforge-fixture-") as temp:
        out = generate_server(plan, temp, server_type)
        return normalize_result(_run_generated_python(out, server_type, tool_name, upstream))


def _run_generated_python(
    generated_dir: Path,
    server_type: str,
    tool_name: str,
    upstream: dict[str, Any],
) -> dict[str, Any]:
    module_name = f"mcpforge_fixture_{server_type.replace('-', '_')}"
    sys.path.insert(0, str(generated_dir))
    try:
        if server_type == "python-single":
            module_path = generated_dir / "server.py"
            spec = importlib.util.spec_from_file_location(module_name, module_path)
            if spec is None or spec.loader is None:
                raise ImportError(f"could not load generated Python server: {module_path}")
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            handler = module.TOOL_HANDLERS[tool_name]
        else:
            module_path = generated_dir / "tools" / f"{tool_name}.py"
            spec = importlib.util.spec_from_file_location(f"{module_name}_tool", module_path)
            if spec is None or spec.loader is None:
                raise ImportError(f"could not load generated Python tool: {module_path}")
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            handler = getattr(module, f"_tool_{tool_name}")
        descriptor = json.loads(json.dumps(upstream))
        try:
            result = asyncio.run(handler(descriptor, timeout_s=0.025))
        except asyncio.CancelledError:
            result = descriptor.get("_cancelled_outcome")
            if result is None:
                raise AssertionError(
                    "generated handler re-raised cancellation without recording its outcome"
                )
        return result
    finally:
        sys.path.remove(str(generated_dir))


def run_all_fixtures(server_type: str) -> dict[str, dict[str, Any]]:
    """Run every upstream descriptor and return outcomes keyed by name."""
    return {upstream["name"]: run_fixture(server_type, upstream) for upstream in load_upstreams()}


def assert_expected(upstream: dict[str, Any], actual: dict[str, Any]) -> None:
    """Raise an assertion with fixture context when an expectation differs."""
    expected = normalize_result(upstream["expect"])
    normalized = normalize_result(actual)
    if normalized != expected:
        raise AssertionError(
            f"{upstream['name']} expected {json.dumps(expected, sort_keys=True)}, "
            f"got {json.dumps(normalized, sort_keys=True)}"
        )
