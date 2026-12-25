"""Read-only inspection helpers for generated mcpforge servers."""

import ast
import re
import warnings
from pathlib import Path
from typing import Any

from mcpforge.utils import read_optional_json_object


def _read_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8-sig")
    except OSError:
        return ""


def _match_names(pattern: str, text: str) -> list[str]:
    return sorted(set(re.findall(pattern, text, flags=re.MULTILINE)))


# What ast.parse raises for source it cannot read. The last two mean too much nesting.
_UNREADABLE = (SyntaxError, ValueError, RecursionError, MemoryError)


def _given_name(decorator: ast.expr) -> tuple[str | None, bool]:
    """The tool name written in this decorator, and whether that settles the name.

    It does for no name at all and for one non-empty string. Any other form is not settled,
    and FastMCP may use another name than the one listed."""
    if not isinstance(decorator, ast.Call):
        return None, True
    names = [kw.value for kw in decorator.keywords if kw.arg in {"name", "name_or_fn"}]
    names += decorator.args
    unpacked = any(kw.arg is None for kw in decorator.keywords)
    if names and isinstance(names[0], ast.Constant) and isinstance(names[0].value, str):
        # FastMCP falls back to the function's name for an empty string, as it does for no name.
        name = names[0].value or None
        return name, name is not None and len(names) == 1 and not unpacked
    return None, not names and not unpacked


def _tool_name(arguments: str, function: str) -> str:
    try:
        return _given_name(ast.parse(f"tool{arguments}", mode="eval").body)[0] or function
    except _UNREADABLE:
        return function


def _python_tool_names(code: str) -> list[str]:
    # A called decorator may continue over indented lines before its closing parenthesis.
    pattern = (
        r"^@mcp\.tool[ \t]*(\((?:.*\n(?=[ \t)\n]))*.*\))?[ \t]*(?:#.*)?\s*\n"
        r"(?:async\s+)?def\s+([a-zA-Z_][a-zA-Z0-9_]*)"
    )
    matches = re.findall(pattern, code, re.MULTILINE)
    return sorted({_tool_name(args, function) if args else function for args, function in matches})


def _python_tools(code: str) -> dict[str, Any]:
    """Every function under a decorator called `tool`; `unsure` holds the names to check."""
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")  # about the inspected source, not about us
        try:
            nodes = list(ast.walk(ast.parse(code)))
        except _UNREADABLE as exc:
            found = _python_tool_names(code)
            return {"count": len(found), "names": found, "unsure": found, "parse_error": str(exc)}
    names: set[str] = set()
    unsure: set[str] = set()
    for node in nodes:
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for decorator in node.decorator_list:
            called, calls = decorator, 0
            while isinstance(called, ast.Call):  # @mcp.tool()() is one too
                called, calls = called.func, calls + 1
            if (getattr(called, "attr", None) or getattr(called, "id", None)) != "tool":
                continue
            given, settled = _given_name(decorator)
            names.add(given or node.name)
            # Without a name of its own, a decorator below can hand over another function.
            if (
                not settled
                or calls > 1
                or (given is None and decorator is not node.decorator_list[-1])
            ):
                unsure.add(given or node.name)
    return {"count": len(names), "names": sorted(names), "unsure": sorted(unsure)}


def _env_vars_from_text(text: str) -> list[str]:
    patterns = [
        r"os\.environ\.get\([\"']([A-Z_][A-Z0-9_]*)[\"']",
        r"os\.environ\[[\"']([A-Z_][A-Z0-9_]*)[\"']\]",
        r"process\.env\.([A-Z_][A-Z0-9_]*)",
        r"process\.env\[[\"']([A-Z_][A-Z0-9_]*)[\"']\]",
    ]
    found: set[str] = set()
    for pattern in patterns:
        found.update(re.findall(pattern, text))
    return sorted(found)


def _env_vars_from_env_example(path: Path) -> list[str]:
    text = _read_text(path)
    vars_: list[str] = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key = stripped.split("=", 1)[0].strip()
        if re.match(r"^[A-Z_][A-Z0-9_]*$", key):
            vars_.append(key)
    return sorted(set(vars_))


def inspect_server(path: Path) -> dict[str, Any]:
    """Return a read-only summary of a generated server directory."""
    root = path.resolve()
    config = read_optional_json_object(root / "config.json", validate_mcp_servers=True)
    fastmcp_path = root / "fastmcp.json"
    fastmcp_config = read_optional_json_object(fastmcp_path)
    server_py = root / "server.py"
    server_ts = root / "src" / "server.ts"
    package_json = root / "package.json"
    pyproject = root / "pyproject.toml"
    language = "unknown"
    code = ""

    if server_py.exists():
        language = "python"
        code = _read_text(server_py)
        required_files = [
            "server.py",
            "test_server.py",
            "pyproject.toml",
            "README.md",
            "config.json",
        ]
        test_path = root / "test_server.py"
    elif server_ts.exists():
        language = "typescript"
        code = _read_text(server_ts)
        required_files = [
            "src/server.ts",
            "src/server.test.ts",
            "package.json",
            "tsconfig.json",
            "config.json",
        ]
        test_path = root / "src" / "server.test.ts"
    else:
        required_files = ["server.py or src/server.ts", "config.json"]
        test_path = root / "test_server.py"

    missing_files = [
        rel
        for rel in required_files
        if rel == "server.py or src/server.ts" or not (root / rel).exists()
    ]
    if server_py.exists() or server_ts.exists():
        missing_files = [rel for rel in missing_files if rel != "server.py or src/server.ts"]

    if language == "python":
        tools = _python_tools(code)
        resources = _match_names(
            r"^@mcp\.resource\([^\n]*\)\s*\n(?:async\s+)?def\s+([a-zA-Z_][a-zA-Z0-9_]*)",
            code,
        )
        prompts = _match_names(
            r"^@mcp\.prompt\s*\n(?:async\s+)?def\s+([a-zA-Z_][a-zA-Z0-9_]*)", code
        )
    elif language == "typescript":
        found = _match_names(r"server\.tool\(\s*[\"']([^\"']+)[\"']", code)
        tools = {"count": len(found), "names": found}
        resources = _match_names(r"server\.resource\(\s*[\"']([^\"']+)[\"']", code)
        prompts = _match_names(r"server\.prompt\(\s*[\"']([^\"']+)[\"']", code)
    else:
        tools = {"count": 0, "names": []}
        resources = []
        prompts = []

    server_names = config.get("mcpServers", {})
    name = (
        next(iter(server_names.keys()), root.name) if isinstance(server_names, dict) else root.name
    )
    env_vars = _env_vars_from_env_example(root / ".env.example") or _env_vars_from_text(code)
    readme = _read_text(root / "README.md")
    deployment = fastmcp_config.get("deployment", {})
    has_http_config = False
    if isinstance(deployment, dict):
        transport = deployment.get("transport")
        if transport is not None and not isinstance(transport, str):
            raise ValueError(
                f"Invalid {fastmcp_path}: expected 'deployment.transport' to be a string or null"
            )
        has_http_config = bool(
            transport in {"http", "streamable-http", "sse"} and deployment.get("path")
        )
    has_security_notes = "## Security Notes" in readme
    has_remote_checklist = "## Remote MCP Readiness" in readme
    has_auth_boundary = bool(
        "MCPFORGE_SERVER_API_KEY" in env_vars
        or "JWT_JWKS_URI" in env_vars
        or "deployment boundary" in readme
        or "gateway" in readme
    )
    remote_config_complete = bool(
        language == "python"
        and fastmcp_config
        and has_http_config
        and has_security_notes
        and has_remote_checklist
    )

    return {
        "path": str(root),
        "exists": root.exists(),
        "name": name,
        "language": language,
        "tools": tools,
        "resources": {"count": len(resources), "names": resources},
        "prompts": {"count": len(prompts), "names": prompts},
        "tests": {
            "present": test_path.exists(),
            "path": str(test_path) if test_path.exists() else "",
        },
        "env_vars": env_vars,
        "config": {
            "has_config_json": bool(config),
            "has_fastmcp_json": bool(fastmcp_config),
            "has_pyproject": pyproject.exists(),
            "has_package_json": package_json.exists(),
        },
        "remote_mcp": {
            "ready": remote_config_complete,
            "meaning": (
                "configuration completeness only; deployment and operational readiness "
                "are not verified"
            ),
            "has_http_config": has_http_config,
            "has_security_notes": has_security_notes,
            "has_remote_checklist": has_remote_checklist,
            "has_auth_boundary": has_auth_boundary,
        },
        "missing_files": missing_files,
        "validation_ready": bool(root.exists() and language != "unknown" and not missing_files),
    }
