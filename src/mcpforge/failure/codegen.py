"""Deterministic writers for failure-aware generated server shells."""

from __future__ import annotations

import json
import keyword
import re
from pathlib import Path
from typing import Literal

from mcpforge.failure import effective_contracts
from mcpforge.models import ServerPlan

ServerType = Literal["python-single", "python-multi", "typescript"]


def _identifier(name: str) -> str:
    value = re.sub(r"\W+", "_", name, flags=re.ASCII).strip("_") or "tool"
    if value[0].isdigit():
        value = f"tool_{value}"
    if keyword.iskeyword(value):
        value += "_tool"
    return value


def _tool_identifiers(plan: ServerPlan) -> dict[str, str]:
    identifiers = {tool.name: _identifier(tool.name) for tool in plan.tools}
    if len(set(identifiers.values())) != len(identifiers):
        raise ValueError("tool names collide after conversion to Python identifiers")
    return identifiers


def _runtime_source(name: str) -> str:
    path = Path(__file__).with_name(name)
    if not path.is_file():
        raise FileNotFoundError(f"failure runtime not found: {path}")
    return path.read_text(encoding="utf-8")


def _python_handlers(plan: ServerPlan) -> str:
    contracts = effective_contracts(plan)
    identifiers = _tool_identifiers(plan)
    contract_json = json.dumps(contracts, sort_keys=True, separators=(",", ":"))
    lines = [
        "\n# Generated per-tool failure contracts.",
        f"FAILURE_CONTRACTS = __import__('json').loads({contract_json!r})",
        f"mcp = FastMCP({plan.name!r})",
        "",
        "async def _failure_handle_upstream(",
        "    operation, contract=None, timeout_s=0.05, response_schema=None",
        "):",
        '    """Run one upstream operation or descriptor under its failure contract."""',
        "    selected = contract or next(iter(FAILURE_CONTRACTS.values()), {",
        "        'retryable': False, 'partial_result_allowed': False})",
        "    return await call_upstream(operation, selected, timeout_s, response_schema)",
        "",
        "def mcp_tool_result(outcome):",
        '    """Preserve the outcome envelope and signal failed tool calls."""',
        "    from fastmcp.tools import ToolResult",
        "    return ToolResult(",
        "        content=outcome,",
        "        structured_content=outcome,",
        "        is_error=outcome['status'] == 'failed',",
        "    )",
        "",
        "def mcp_tool_handler(handler):",
        "    async def invoke(operation, timeout_s=0.05, response_schema=None):",
        "        outcome = await handler(operation, timeout_s, response_schema)",
        "        return mcp_tool_result(outcome)",
        "    return invoke",
        "",
        "TOOL_HANDLERS = {}",
    ]
    for tool in plan.tools:
        ident = f"_tool_{identifiers[tool.name]}"
        lines.extend(
            [
                f"async def {ident}(operation, timeout_s=0.05, response_schema=None):",
                '    """Run this tool operation and return its outcome envelope."""',
                "    return await _failure_handle_upstream(",
                f"        operation, FAILURE_CONTRACTS[{tool.name!r}], timeout_s,",
                "        response_schema",
                "    )",
                f"mcp.tool(name={tool.name!r})(mcp_tool_handler({ident}))",
                f"TOOL_HANDLERS[{tool.name!r}] = {ident}",
                "",
            ]
        )
    return "\n".join(lines)


def _python_single(plan: ServerPlan) -> dict[str, str]:
    runtime = _runtime_source("runtime_py.py")
    source = (
        runtime.rstrip()
        + "\n\nfrom fastmcp import FastMCP\n"
        + _python_handlers(plan)
        + "\nif __name__ == '__main__':\n    mcp.run(transport='streamable-http')\n"
    )
    return {"server.py": source}


def _python_multi(plan: ServerPlan) -> dict[str, str]:
    files = {"failure_runtime.py": _runtime_source("runtime_py.py")}
    identifiers = _tool_identifiers(plan)
    imports = "\n".join(
        f"from tools.{identifiers[tool.name]} import _tool_{identifiers[tool.name]}"
        for tool in plan.tools
    )
    encoded_contracts = json.dumps(
        json.dumps(effective_contracts(plan), sort_keys=True, separators=(",", ":"))
    )
    files["server.py"] = (
        '"""Generated failure-aware Python server shell."""\n\n'
        "from fastmcp import FastMCP\n"
        "from failure_runtime import call_upstream\n\n"
        "import json\n\n"
        f"{imports}\n\n"
        "FAILURE_CONTRACTS = "
        f"json.loads({encoded_contracts})\n"
        f"mcp = FastMCP({plan.name!r})\n\n"
        "async def _failure_handle_upstream(\n"
        "    operation, contract=None, timeout_s=0.05, response_schema=None\n"
        "):\n"
        "    selected = contract or next(iter(FAILURE_CONTRACTS.values()), {\n"
        "        'retryable': False, 'partial_result_allowed': False})\n"
        "    return await call_upstream(\n"
        "        operation, selected, timeout_s, response_schema\n"
        "    )\n\n"
        "def mcp_tool_result(outcome):\n"
        "    from fastmcp.tools import ToolResult\n"
        "    return ToolResult(\n"
        "        content=outcome, structured_content=outcome,\n"
        "        is_error=outcome['status'] == 'failed'\n"
        "    )\n\n"
        "def mcp_tool_handler(handler):\n"
        "    async def invoke(operation, timeout_s=0.05, response_schema=None):\n"
        "        outcome = await handler(operation, timeout_s, response_schema)\n"
        "        return mcp_tool_result(outcome)\n"
        "    return invoke\n\n"
        + "\n".join(
            f"mcp.tool(name={tool.name!r})(mcp_tool_handler(_tool_{identifiers[tool.name]}))"
            for tool in plan.tools
        )
        + "\n\n"
        "if __name__ == '__main__':\n"
        "    mcp.run(transport='streamable-http')\n"
    )
    files["tools/__init__.py"] = '"""Generated tool handlers."""\n'
    for tool in plan.tools:
        ident = f"_tool_{identifiers[tool.name]}"
        contract = effective_contracts(plan)[tool.name]
        encoded_contract = json.dumps(json.dumps(contract, sort_keys=True, separators=(",", ":")))
        files[f"tools/{identifiers[tool.name]}.py"] = (
            "from failure_runtime import call_upstream\n\n"
            "import json\n\n"
            f"FAILURE_CONTRACT = json.loads({encoded_contract})\n\n"
            f"async def {ident}(operation, timeout_s=0.05, response_schema=None):\n"
            "    return await call_upstream(\n"
            "        operation, FAILURE_CONTRACT, timeout_s, response_schema\n"
            "    )\n"
        )
    return files


def _typescript(plan: ServerPlan) -> dict[str, str]:
    files = {"failureRuntime.ts": _runtime_source("runtime_ts.ts")}
    contracts = effective_contracts(plan)
    files["server.ts"] = (
        "// Generated handler shell; MCP SDK wiring may import these handlers.\n"
        "import { callOperation, callUpstream, type Operation, type Upstream, "
        "type FailureContract, type Outcome, type RuntimeOptions } "
        "from './failureRuntime.ts';\n\n"
        "export const FAILURE_CONTRACTS = Object.fromEntries([\n"
        + "\n".join(
            f"  [{json.dumps(tool.name)}, {json.dumps(contracts[tool.name], sort_keys=True)}],"
            for tool in plan.tools
        )
        + "\n]) as Record<string, FailureContract>;\n"
        "export type McpToolResult = {\n"
        "  content: Array<{ type: 'text'; text: string }>;\n"
        "  structuredContent: Outcome;\n"
        "  isError: boolean;\n"
        "};\n\n"
        "export function mcpToolResult(outcome: Outcome): McpToolResult {\n"
        "  return {\n"
        "    content: [{ type: 'text', text: JSON.stringify(outcome) }],\n"
        "    structuredContent: outcome,\n"
        "    isError: outcome.status === 'failed',\n"
        "  };\n"
        "}\n\n"
        "const isOperation = (value: Upstream | Operation): value is Operation =>\n"
        "  typeof value === 'function' || (typeof value === 'object' &&\n"
        "    Symbol.asyncIterator in value);\n\n"
        "type ToolHandler = (operation: Upstream | Operation, timeoutMs?: number,\n"
        "  responseSchema?: Record<string, unknown>, options?: RuntimeOptions) "
        "=> Promise<Outcome>;\n\n"
        "export const TOOL_HANDLERS = Object.fromEntries([\n"
        + "\n".join(
            f"  [{json.dumps(tool.name)}, (\n"
            "    operation: Upstream | Operation,\n"
            "    timeoutMs = 50,\n"
            "    responseSchema: Record<string, unknown> = {},\n"
            "    options: RuntimeOptions = {},\n"
            "  ) => isOperation(operation)\n"
            "    ? callOperation(operation, "
            f"FAILURE_CONTRACTS[{json.dumps(tool.name)}] "
            "as FailureContract, timeoutMs, responseSchema, options)\n"
            "    : callUpstream(operation as Upstream, "
            f"FAILURE_CONTRACTS[{json.dumps(tool.name)}] "
            "as FailureContract, timeoutMs, options)],"
            for tool in plan.tools
        )
        + "\n]) as Record<string, ToolHandler>;\n"
        "export const MCP_TOOL_HANDLERS = Object.fromEntries([\n"
        + "\n".join(
            f"  [{json.dumps(tool.name)}, async (operation: Upstream | Operation, "
            "timeoutMs = 50, responseSchema: Record<string, unknown> = {}, "
            "options: RuntimeOptions = {}) => mcpToolResult(await "
            f"TOOL_HANDLERS[{json.dumps(tool.name)}](operation, timeoutMs, "
            "responseSchema, options))],"
            for tool in plan.tools
        )
        + "\n]) as Record<string, (operation: Upstream | Operation, timeoutMs?: number, "
        "responseSchema?: Record<string, unknown>, options?: RuntimeOptions) "
        "=> Promise<McpToolResult>>;\n"
    )
    files["run_fixture.ts"] = """import { readFile } from 'node:fs/promises';
import { TOOL_HANDLERS, FAILURE_CONTRACTS } from './server.ts';

const path = process.argv[2];
if (!path) throw new Error('usage: node run_fixture.ts <descriptor.json>');
const upstream = JSON.parse(await readFile(path, 'utf8'));
const toolName = Object.keys(FAILURE_CONTRACTS)[0];
let cancellationOutcome;
let result;
try {
    result = await TOOL_HANDLERS[toolName](upstream, 50, {}, {
    onCancelled: (outcome) => { cancellationOutcome = outcome; },
  });
} catch (error) {
  if (!cancellationOutcome) throw error;
  result = cancellationOutcome;
}
process.stdout.write(JSON.stringify(result) + '\\n');
"""
    return files


def _readme(plan: ServerPlan) -> str:
    from mcpforge.failure.docs import failure_readme_section

    return f"# {plan.name}\n\n" + failure_readme_section().rstrip() + "\n"


def generate_server(plan: ServerPlan, output_dir: str | Path, server_type: ServerType) -> Path:
    """Emit one deterministic failure-aware server shell and its contract manifest.

    The destination must be new or empty. Everything is rendered before the first
    file is written, so a plan that cannot be rendered leaves nothing behind.
    """
    render = {
        "python-single": _python_single,
        "python-multi": _python_multi,
        "typescript": _typescript,
    }.get(server_type)
    if render is None:
        raise ValueError(f"unsupported server type: {server_type}")
    manifest = effective_contracts(plan)
    _tool_identifiers(plan)
    files = {
        "failure_contracts.json": json.dumps(manifest, sort_keys=True, indent=2) + "\n",
        **render(plan),
        "README.md": _readme(plan),
    }
    out = Path(output_dir)
    if out.exists() and any(out.iterdir()):
        raise FileExistsError(f"{out} already exists and is not empty")
    for name, content in files.items():
        target = out / name
        target.parent.mkdir(parents=True, exist_ok=True)
        # Exclusive creation: never replace a file that appeared after the check.
        with target.open("x", encoding="utf-8", newline="\n") as handle:
            handle.write(content)
    return out
