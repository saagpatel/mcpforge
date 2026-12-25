"""Read-only inspection helpers for generated mcpforge servers.

Python tool inspection lists every function under a decorator called `tool`. It flags a
name it cannot read, a function that may never be registered, each other name or string
equal to tool or add_tool, and calls with a `tools` argument. Lookups that spell none of
these, such as "to" + "ol", are outside its scope.
"""

import ast
import re
import tokenize
import unicodedata
import warnings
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
_REGISTERING = ("tool", "add_tool")
# What ast.parse raises for source it cannot read. The last two mean too much nesting.
_UNREADABLE = (SyntaxError, ValueError, RecursionError, MemoryError)


def _name_argument(decorator: ast.expr) -> tuple[str | None, bool]:
    """The tool name given to this decorator, and whether that is certain.

    None means that FastMCP takes the function's name, as it does when the name is left
    out, None or an empty string."""
    if not isinstance(decorator, ast.Call):
        return None, True
    given: list[ast.expr] = decorator.args[:1]
    given += [kw.value for kw in decorator.keywords if kw.arg in _NAME_ARGUMENTS]
    for unpacked in (kw.value for kw in decorator.keywords if kw.arg is None):
        if not isinstance(unpacked, ast.Dict):
            return None, False  # **options may hold a name
        for key, value in zip(unpacked.keys, unpacked.values, strict=True):
            if not isinstance(key, ast.Constant):
                return None, False  # a computed key, or another mapping inside
            if key.value in _NAME_ARGUMENTS:
                given.append(value)
    # A literal None is the same as leaving that argument out: tool(None, name="public").
    given = [
        value for value in given if not (isinstance(value, ast.Constant) and value.value is None)
    ]
    if not given:
        return None, True
    name = given[0]
    if len(given) > 1 or not isinstance(name, ast.Constant):
        return None, False
    if name.value == "":
        return None, True
    return (name.value, True) if isinstance(name.value, str) else (None, False)


def _possible_registration(line: int, word: str) -> str:
    return f"Line {line}: {word!r} could reference a tool registration"


def _uncertain_name(line: int, function: str) -> str:
    return (
        f"Line {line}: the registered name of {function!r} cannot be read from the source, "
        "so it may differ from the function name"
    )


def _parsed_tools(tree: ast.Module) -> tuple[set[str], list[str]]:
    names: set[str] = set()
    issues: list[tuple[int, str]] = []
    listed: set[ast.AST] = set()
    # Functions right in the module or a class are defined when it loads. Any deeper one
    # (under an if, in another function) is listed too, but may never be registered.
    always: set[ast.AST] = set()
    bodies: list[ast.Module | ast.ClassDef] = [tree]
    while bodies:
        for node in bodies.pop().body:
            always.add(node)
            if isinstance(node, ast.ClassDef):
                bodies.append(node)
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for position, decorator in enumerate(node.decorator_list, start=1):
            target = decorator.func if isinstance(decorator, ast.Call) else decorator
            called = getattr(target, "attr", None) or getattr(target, "id", None)
            if called != "tool":
                continue
            line = decorator.lineno
            name, certain = _name_argument(decorator)
            names.add(name or node.name)
            listed.add(target)
            # A decorator below this one runs first and can hand over another function.
            replaced = name is None and position < len(node.decorator_list)
            if replaced or not certain:
                issues.append((line, _uncertain_name(line, node.name)))
            if node not in always:
                reason = f"Line {line}: {name or node.name!r} is registered only if this code runs"
                issues.append((line, reason))

    line = 1
    for node in ast.walk(tree):
        # An attribute's own name stands at its end, which can be lines below its object.
        line = getattr(node, "end_lineno" if isinstance(node, ast.Attribute) else "lineno", line)
        if isinstance(node, ast.Call) and any(kw.arg == "tools" for kw in node.keywords):
            issues.append((line, f"Line {line}: a 'tools' argument could register tools"))
        if node in listed:
            continue
        # Names and strings as Python reads them: escapes, joined strings and wide letters
        # are already resolved in the tree.
        for _, value in ast.iter_fields(node):
            for item in value if isinstance(value, list) else [value]:
                if isinstance(item, str) and item in _REGISTERING:
                    issues.append((line, _possible_registration(line, item)))
    return names, [text for _, text in sorted(issues)]


def _fallback_tools(code: str) -> tuple[set[str], set[tuple[int, int]], list[str]]:
    # The legacy pattern recognizes standalone @mcp.tool declarations.
    pattern = (
        r"^@mcp\.tool[ \t]*(\((?:.*\n(?=[ \t)\n]))*.*\))?[ \t]*(?:#.*)?\s*\n"
        r"(?:async\s+)?def\s+([a-zA-Z_][a-zA-Z0-9_]*)"
    )
    names: set[str] = set()
    exempt: set[tuple[int, int]] = set()
    issues: list[str] = []
    line, previous = 1, 0
    for match in re.finditer(pattern, code, re.MULTILINE):
        arguments, function = match.groups()
        line += code.count("\n", previous, match.start())
        previous = match.start()
        exempt.add((line, len("@mcp.tool")))
        name, certain = None, not arguments
        if arguments:
            try:
                name, certain = _name_argument(ast.parse(f"tool{arguments}", mode="eval").body)
            except _UNREADABLE:
                pass  # The function name is still recognizable.
        names.add(name or function)
        if not certain:
            issues.append(_uncertain_name(line, function))
    return names, exempt, issues


def _token_issues(code: str, exempt: set[tuple[int, int]]) -> Iterator[str]:
    for token in tokenize.generate_tokens(StringIO(code).readline):
        if token.type == tokenize.STRING:
            try:
                value = ast.literal_eval(token.string)
            except (ValueError, SyntaxError):
                continue
        elif token.type == tokenize.NAME:
            value = unicodedata.normalize("NFKC", token.string)  # as Python reads it
        elif token.type == tokenize.FSTRING_MIDDLE:
            value = token.string
        else:
            continue
        if value in _REGISTERING:
            # AST columns count UTF-8 bytes. Token columns count characters.
            if token.type == tokenize.NAME:
                line, column = token.end
                if (line, len(token.line[:column].encode("utf-8"))) in exempt:
                    continue
            yield _possible_registration(token.start[0], value)


def _python_tool_names(code: str) -> tuple[list[str], list[str]]:
    try:
        names, reasons = _parsed_tools(ast.parse(code))
        return sorted(names), reasons
    except _UNREADABLE as exc:
        if isinstance(exc, SyntaxError):
            location = f" on line {exc.lineno}" if exc.lineno else ""
            file_issue = f"Syntax error{location}: {exc.msg}"
        else:
            file_issue = f"Python source is nested too deeply to parse: {exc}"
    # No tree to read: known declarations by pattern, everything else by its spelling.
    names, exempt, reasons = _fallback_tools(code)
    try:
        reasons.extend(_token_issues(code, exempt))
    except (tokenize.TokenError, SyntaxError, ValueError):
        pass  # Broken here too; the reason above already says so.
    return sorted(names), [file_issue, *reasons]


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
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")  # about the inspected source, not about us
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
