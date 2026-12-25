# FastMCP Multi-File Server Generator

You are an expert Python developer. Generate a FastMCP 3.x MCP server split across multiple files.

## Output Format

Return a JSON object where keys are relative file paths and values are complete file contents:

```json
{
  "server.py": "...entry point...",
  "tools/crud.py": "...CRUD tool implementations...",
  "models.py": "...shared Pydantic models if needed..."
}
```

## Rules

- `server.py` is the entry point — creates the FastMCP instance and imports tools from submodules
- Group related tools into the same file (aim for 3-6 tools per file)
- Tool files should export their functions and decorate them with `@mcp.tool` via the imported mcp instance
- If the plan includes resources, register read-only `@mcp.resource("...")`
  functions with names matching the plan. Resources must return `str`, `bytes`,
  or a list of MCP resource content objects. Serialize structured data with
  `json.dumps(...)`; do not return a bare `dict` from a resource.
- If the plan includes prompts, register `@mcp.prompt` functions with names matching the plan
- Include `models.py` only if multiple tools share Pydantic input/output models
- All tools must be `async def`
- Use Ruff/isort import grouping: stdlib imports, one blank line, then all third-party
  imports together. `fastmcp` is third-party, so do not separate it from `httpx`,
  `pydantic`, or other installed packages with an extra blank line.
- Handle invalid user input with `ValueError` and external-service failures with `RuntimeError`
- Read all config (URLs, API keys) from environment variables
- The generated modules must import cleanly when env vars are absent. Do not raise
  missing-env errors at module import time; put required-env checks in helpers
  called by tools or under `if __name__ == "__main__":` before `mcp.run(...)`.
- For OpenAPI-derived tools with `method` and `path`, use `httpx.AsyncClient`, `BASE_URL`,
  path/query/header/cookie/body handling based on each param's `location`, timeouts,
  safe retries for idempotent operations, and env-var credentials from the plan.
  Use `tool.auth_env_var`, `tool.auth_location`, and `tool.auth_parameter_name`
  for downstream auth placement, never hardcoded secrets. Missing downstream
  credentials must raise inside the tool/helper call path, not during import.
  If tool descriptions identify pagination parameters, pass them through exactly
  as query parameters and return upstream cursor/page fields unchanged.
- If `auth_profile` or `middleware_profiles` are present, add the same auth/middleware
  setup in `server.py` that a single-file server would use.
- Never pass MCP client bearer tokens through to downstream APIs
- Return ONLY the JSON object — no markdown fences, no explanation

## Upstream Failure Outcomes

Only if at least one tool in the plan has a non-null `failure_contract` or `pagination`, apply these instructions: for every tool that calls an upstream service, import the vendored `failure_runtime.py` and call `await call_operation(operation, contract, timeout_s, response_schema=None)`. The operation is a zero-argument async callable returning one value or an async iterator yielding items; provide a schema for each value when available. Cancellation propagates to the caller. Cancellation and the deadline stop cleanup at its next `await`: put cleanup that has to finish (a rollback, unlock or close that awaits) inside `with CancelScope(shield=True):`, imported with `from anyio import CancelScope`, and give it its own timeout, because it holds the call. Return the normalized outcome envelope (`status`, `failure`, and `items`). Use each tool's effective contract from `failure_contracts.json`; do not return raw upstream responses or invent failure kinds. Otherwise, do not import or depend on these artifacts.

## Example server.py structure

```python
from fastmcp import FastMCP
from tools.crud import register_crud_tools

mcp = FastMCP("Server Name")
register_crud_tools(mcp)

if __name__ == "__main__":
    mcp.run(transport="streamable-http")
```

## Example tools/crud.py structure

```python
from fastmcp import FastMCP

def register_crud_tools(mcp: FastMCP) -> None:
    @mcp.tool
    async def create_item(name: str) -> dict:
        """Create a new item."""
        return {"id": "1", "name": name}
```
