"""Read-only inspection helpers for generated mcpforge servers.

Python tool inspection flags each name or string literal equal to tool or add_tool,
except enumerated decorator attributes and AST attribute targets being stored or deleted.
Lookups built without either token, such as "to" + "ol", are outside its scope.
"""

import ast
import re
import tokenize
from collections.abc import Iterator
from io import StringIO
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


_NAME_ARGUMENTS = ("name", "name_or_fn")


def _registered_name(decorator: ast.expr, function: str) -> tuple[str, bool]:
    """The tool name this decorator registers, and whether that is certain.

    FastMCP uses the function's name when no name, None or an empty string is given."""
    if not isinstance(decorator, ast.Call):
        return function, True
    given: list[ast.expr] = decorator.args[:1]
    given += [kw.value for kw in decorator.keywords if kw.arg in _NAME_ARGUMENTS]
    for unpacked in (kw.value for kw in decorator.keywords if kw.arg is None):
        if not isinstance(unpacked, ast.Dict):
            return function, False  # **options may hold a name
        for key, value in zip(unpacked.keys, unpacked.values, strict=True):
            if not isinstance(key, ast.Constant):
                return function, False  # a computed key, or another mapping inside
            if key.value in _NAME_ARGUMENTS:
                given.append(value)
    if not given:
        return function, True
    name = given[0]
    if len(given) > 1 or not isinstance(name, ast.Constant):
        return function, False
    if name.value is None or name.value == "":
        return function, True
    return (name.value, True) if isinstance(name.value, str) else (function, False)


def _decorated_tools(
    tree: ast.Module,
) -> tuple[set[str], set[tuple[int, int]], list[str]]:
    names: set[str] = set()
    dynamic: list[str] = []
    exempt_attributes = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Attribute) and isinstance(node.ctx, (ast.Store, ast.Del))
    ]
    statements = tree.body.copy()
    while statements:
        node = statements.pop()
        if isinstance(node, ast.ClassDef):
            statements.extend(node.body)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for decorator in node.decorator_list:
                target = decorator.func if isinstance(decorator, ast.Call) else decorator
                if isinstance(target, ast.Attribute) and target.attr == "tool":
                    name, certain = _registered_name(decorator, node.name)
                    names.add(name)
                    exempt_attributes.append(target)
                    if not certain:
                        dynamic.append(
                            f"Line {decorator.lineno}: the registered name of {node.name!r} cannot "
                            "be read from the source, so it may differ from the function name"
                        )

    return (
        names,
        {
            (attr.end_lineno, attr.end_col_offset)
            for attr in exempt_attributes
            if attr.end_lineno is not None and attr.end_col_offset is not None
        },
        sorted(dynamic),
    )


def _fallback_tools(code: str) -> tuple[set[str], set[tuple[int, int]]]:
    # The legacy pattern recognizes standalone @mcp.tool declarations.
    pattern = (
        r"^@mcp\.tool[ \t]*(\((?:.*\n(?=[ \t)\n]))*.*\))?[ \t]*(?:#.*)?\s*\n"
        r"(?:async\s+)?def\s+([a-zA-Z_][a-zA-Z0-9_]*)"
    )
    names: set[str] = set()
    exempt: set[tuple[int, int]] = set()
    line, previous = 1, 0
    for match in re.finditer(pattern, code, re.MULTILINE):
        arguments, name = match.groups()
        if arguments:
            try:
                decorator = ast.parse(f"tool{arguments}", mode="eval").body
            except (SyntaxError, ValueError):
                pass  # The function name is still recognizable.
            else:
                name, _ = _registered_name(decorator, name)
        names.add(name)
        line += code.count("\n", previous, match.start())
        previous = match.start()
        exempt.add((line, len("@mcp.tool")))
    return names, exempt


def _token_issues(code: str, exempt: set[tuple[int, int]]) -> Iterator[str]:
    for token in tokenize.generate_tokens(StringIO(code).readline):
        if token.type == tokenize.STRING:
            try:
                value = ast.literal_eval(token.string)
            except (ValueError, SyntaxError):
                continue
        elif token.type == tokenize.NAME:
            value = token.string
        else:
            continue
        if value in ("tool", "add_tool"):
            # AST columns count UTF-8 bytes. Token columns count characters.
            if token.type == tokenize.NAME:
                line, column = token.end
                if (line, len(token.line[:column].encode("utf-8"))) in exempt:
                    continue
            yield f"Line {token.start[0]}: {value!r} could reference a tool registration"


def _python_tool_names(code: str) -> tuple[list[str], list[str]]:
    file_issue = None
    try:
        tree = ast.parse(code)
    except SyntaxError as exc:
        location = f" on line {exc.lineno}" if exc.lineno else ""
        file_issue = f"Syntax error{location}: {exc.msg}"
        names, exempt = _fallback_tools(code)
        dynamic: list[str] = []
    else:
        names, exempt, dynamic = _decorated_tools(tree)

    reasons: list[str] = list(dynamic)
    try:
        reasons.extend(_token_issues(code, exempt))
    except (tokenize.TokenError, SyntaxError) as exc:
        file_issue = file_issue or f"Cannot tokenize Python source: {exc}"
    if file_issue:
        reasons.insert(0, file_issue)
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
        except (OSError, UnicodeError, LookupError, SyntaxError) as exc:
            tools = []
            tool_issues = [f"Cannot read Python source: {exc}"]
        else:
            tools, tool_issues = _python_tool_names(code)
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
