"""Read-only inspection helpers for generated mcpforge servers."""

import ast
import re
import tokenize
from collections.abc import Iterator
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


def _tool_name(decorator: ast.expr, function: str) -> str:
    """Read a literal positional or keyword tool name from this decorator."""
    if isinstance(decorator, ast.Call):
        name = next(
            (kw.value for kw in decorator.keywords if kw.arg in {"name", "name_or_fn"}), None
        )
        if name is None and decorator.args:
            name = decorator.args[0]
        # FastMCP falls back to the function's name for an empty string, as it does for no name.
        if isinstance(name, ast.Constant) and isinstance(name.value, str) and name.value:
            return name.value
    return function


def _lookup_issues(call: ast.Call) -> Iterator[str]:
    match call.func:
        case ast.Name(id="getattr") | ast.Attribute(value=ast.Name(id="builtins"), attr="getattr"):
            lookup = "getattr"
            if len(call.args) >= 2 and not isinstance(call.args[1], ast.Constant):
                yield f"Line {call.lineno}: getattr with a dynamic name could reference a tool"
        case (
            ast.Name(id="attrgetter")
            | ast.Attribute(value=ast.Name(id="operator"), attr="attrgetter")
        ):
            lookup = "attrgetter"
        case _:
            return

    for arg in call.args:
        if isinstance(arg, ast.Constant) and arg.value in ("tool", "add_tool"):
            yield f"Line {arg.lineno}: {arg.value!r} passed to {lookup}"


def _python_tool_names(tree: ast.Module) -> tuple[list[str], list[str]]:
    names: set[str] = set()
    recognized: set[ast.Attribute] = set()
    statements = tree.body.copy()
    while statements:
        node = statements.pop()
        if isinstance(node, ast.ClassDef):
            statements.extend(node.body)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for decorator in node.decorator_list:
                target = decorator.func if isinstance(decorator, ast.Call) else decorator
                if isinstance(target, ast.Attribute) and target.attr == "tool":
                    names.add(_tool_name(decorator, node.name))
                    recognized.add(target)

    # Account for references outside the supported decorators, including nested
    # definitions, aliases and calls such as server.tool()(fn).
    reasons: list[str] = []
    for expr in ast.walk(tree):
        if isinstance(expr, ast.Call):
            reasons.extend(_lookup_issues(expr))
        if not isinstance(expr, ast.Attribute) or not isinstance(expr.ctx, ast.Load):
            continue
        if expr.attr == "tool" and expr not in recognized:
            reasons.append(
                f"Line {expr.lineno}: .tool outside a module or class function decorator"
            )
        elif expr.attr == "add_tool":
            reasons.append(f"Line {expr.lineno}: dynamic .add_tool registration")
    return sorted(names), reasons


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
    tool_issues: list[str] = []

    if server_py.exists():
        language = "python"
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

    tools: list[str]
    if language == "python":
        try:
            with tokenize.open(server_py) as source:
                code = source.read()
            tree = ast.parse(code, filename=server_py.name)
        except SyntaxError as exc:
            tools = []
            location = f" on line {exc.lineno}" if exc.lineno else ""
            tool_issues = [f"Syntax error{location}: {exc.msg}"]
        except (OSError, UnicodeError, LookupError) as exc:
            tools = []
            tool_issues = [f"Cannot read Python source: {exc}"]
        else:
            tools, tool_issues = _python_tool_names(tree)
        resources = _match_names(
            r"^@mcp\.resource\([^\n]*\)\s*\n(?:async\s+)?def\s+([a-zA-Z_][a-zA-Z0-9_]*)",
            code,
        )
        prompts = _match_names(
            r"^@mcp\.prompt\s*\n(?:async\s+)?def\s+([a-zA-Z_][a-zA-Z0-9_]*)", code
        )
    elif language == "typescript":
        tools = _match_names(r"server\.tool\(\s*[\"']([^\"']+)[\"']", code)
        resources = _match_names(r"server\.resource\(\s*[\"']([^\"']+)[\"']", code)
        prompts = _match_names(r"server\.prompt\(\s*[\"']([^\"']+)[\"']", code)
    else:
        tools = []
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

    result = {
        "path": str(root),
        "exists": root.exists(),
        "name": name,
        "language": language,
        "tools": {"count": len(tools), "names": tools},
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
    if language == "python":
        result["uncertain"] = [{"file": server_py.name, "reason": reason} for reason in tool_issues]
    return result
