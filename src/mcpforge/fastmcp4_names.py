"""Static check: refuse names that FastMCP 4 removed or changed in generated code.

Each rule comes from the official FastMCP 3 to 4 upgrade guide
(https://gofastmcp.com/getting-started/upgrading/from-fastmcp-3). A finding says
what was found, where, and what to use instead, so the message can go straight
to a person or to the self-heal prompt.
"""

from __future__ import annotations

import ast
import os
import re
import tomllib
from dataclasses import dataclass
from pathlib import Path

CONTEXT_NAMES = frozenset({"ctx", "context"})
FASTMCP_CALL_ATTRS = frozenset(
    {"call_tool", "read_resource", "get_prompt", "list_tools", "list_resources", "list_prompts"}
)

# Removed or renamed imports: module -> replacement text.
REMOVED_MODULES: dict[str, str] = {
    "fastmcp.server.proxy": "fastmcp.server.providers.proxy (or call create_proxy)",
    "fastmcp.server.openapi": "FastMCP with OpenAPIProvider from fastmcp.server.providers.openapi",
    "fastmcp.experimental.server.openapi": "fastmcp.server.providers.openapi",
    "fastmcp.experimental.utilities.openapi": "fastmcp.utilities.openapi",
    "fastmcp.server.sampling": "your own LLM client; server-side sampling was removed",
    "fastmcp.tools.tool": "fastmcp.tools",
    "fastmcp.resources.resource": "fastmcp.resources",
    "fastmcp.prompts.prompt": "fastmcp.prompts",
}

# Removed or renamed attribute names -> replacement text.
RENAMED_ATTRIBUTES: dict[str, str] = {
    "nextCursor": "next_cursor (MCP SDK 2 uses snake_case result fields)",
    "hasMore": "has_more (MCP SDK 2 uses snake_case result fields)",
    "resourceTemplates": "resource_templates (MCP SDK 2 uses snake_case result fields)",
    "serverInfo": "server_info (MCP SDK 2 uses snake_case result fields)",
}


@dataclass(frozen=True)
class Finding:
    """One removed or changed FastMCP name in a source file."""

    name: str
    line: int
    instead: str
    path: str = ""

    def __str__(self) -> str:
        where = f"{self.path}:{self.line}" if self.path else f"line {self.line}"
        return f"REMOVED IN FASTMCP 4: {self.name} at {where}. Use instead: {self.instead}"


def _dotted(node: ast.expr) -> str:
    parts: list[str] = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        parts.append(node.id)
    return ".".join(reversed(parts))


def _mentions_httpx(node: ast.AST) -> bool:
    return any(isinstance(child, ast.Name) and child.id == "httpx" for child in ast.walk(node))


def _call_name(node: ast.Call) -> str:
    func = node.func
    if isinstance(func, ast.Attribute):
        return func.attr
    if isinstance(func, ast.Name):
        return func.id
    return ""


def _fastmcp_client_names(tree: ast.AST) -> set[str]:
    """How this file spells FastMCP's Client. Other libraries have a Client too."""
    names = {"fastmcp.Client"}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and (node.module or "").split(".")[0] == "fastmcp":
            names.update(a.asname or a.name for a in node.names if a.name == "Client")
    return names


def _is_modern_client(node: ast.expr | None, clients: set[str]) -> bool:
    """True for ``Client(...)`` from FastMCP that is not pinned to ``mode="legacy"``."""
    if not isinstance(node, ast.Call) or _dotted(node.func) not in clients:
        return False
    return not any(
        kw.arg == "mode" and isinstance(kw.value, ast.Constant) and kw.value.value == "legacy"
        for kw in node.keywords
    )


def _modern_client_variables(scope: ast.AST, clients: set[str]) -> set[str]:
    """Names that visibly hold a modern FastMCP client: bound by this ``with``, or
    assigned once in this function."""
    if isinstance(scope, (ast.With, ast.AsyncWith)):
        return {
            item.optional_vars.id
            for item in scope.items
            if isinstance(item.optional_vars, ast.Name)
            and _is_modern_client(item.context_expr, clients)
        }
    if not isinstance(scope, (ast.FunctionDef, ast.AsyncFunctionDef)):
        return set()
    assigned: dict[str, list[ast.expr]] = {}
    for child in ast.walk(scope):
        if isinstance(child, ast.Assign):
            for target in child.targets:
                if isinstance(target, ast.Name):
                    assigned.setdefault(target.id, []).append(child.value)
    return {
        name
        for name, values in assigned.items()
        if len(values) == 1 and _is_modern_client(values[0], clients)
    }


def _modern_pings(tree: ast.AST, clients: set[str]) -> list[tuple[int, str]]:
    """``X.ping()`` on a modern FastMCP client. Anything else that happens to be called
    ``client``, such as a Redis connection, is left alone."""
    found: set[tuple[int, str]] = set()
    for scope in ast.walk(tree):
        variables = _modern_client_variables(scope, clients)
        for child in ast.walk(scope) if variables else ():
            if isinstance(child, ast.Call) and isinstance(child.func, ast.Attribute):
                owner = child.func.value
                if child.func.attr == "ping" and isinstance(owner, ast.Name):
                    if owner.id in variables:
                        found.add((child.lineno, owner.id))
    return sorted(found)


def _elicit_without_response_type(node: ast.Call) -> bool:
    for keyword in node.keywords:
        if keyword.arg == "response_type":
            value = keyword.value
            return isinstance(value, ast.Constant) and value.value is None
    # response_type is the third parameter: elicit(message, response_type, ...)
    if len(node.args) >= 2:
        value = node.args[1]
        return isinstance(value, ast.Constant) and value.value is None
    return True


def _check_call(node: ast.Call, clients: set[str]) -> list[tuple[str, str]]:
    found: list[tuple[str, str]] = []
    func = node.func
    name = _call_name(node)
    keywords = {kw.arg: kw.value for kw in node.keywords if kw.arg}

    if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name):
        owner = func.value.id
        if owner in CONTEXT_NAMES and name in {"sample", "sample_step", "list_roots"}:
            found.append(
                (
                    f"{owner}.{name}(...)",
                    "call your own LLM client with your own key, or take paths as tool "
                    "arguments; Context.sample, sample_step and list_roots were removed",
                )
            )
        if owner in CONTEXT_NAMES and name == "elicit" and _elicit_without_response_type(node):
            found.append(
                (
                    f"{owner}.elicit(...) without response_type",
                    "pass response_type (for example response_type=bool for a confirmation); "
                    "also note ctx.elicit raises on 2026-07-28 connections, so prefer a guard "
                    "tool or have the test client use mode='legacy'",
                )
            )

    if name == "import_server":
        found.append(
            (
                "import_server(...)",
                "mount(sub); it is a live composition, not a frozen copy, and it runs the "
                "child's lifespan and middleware",
            )
        )
    if name == "as_proxy":
        found.append(("as_proxy(...)", "create_proxy(target), target as the first argument"))
    if name == "mount":
        if "prefix" in keywords:
            found.append(("mount(..., prefix=...)", "mount(sub, namespace=...)"))
        if "as_proxy" in keywords:
            found.append(("mount(..., as_proxy=...)", "create_proxy(sub), then mount the proxy"))
    if name in {"add_tool_transformation", "remove_tool_transformation"}:
        found.append(
            (
                f"{name}(...)",
                "add_transform(ToolTransform({...})), or mcp.disable(keys={...}) to remove",
            )
        )
    if name == "FastMCP" and (
        "sampling_handler" in keywords or "sampling_handler_behavior" in keywords
    ):
        found.append(
            (
                "FastMCP(sampling_handler=...)",
                "remove it; server-side sampling was removed "
                "(Client(sampling_handler=...) is fine)",
            )
        )
    for keyword in ("serializer", "exclude_args"):
        if name in {"tool", "from_function", "from_tool"} and keyword in keywords:
            found.append(
                (
                    f"tool({keyword}=...)",
                    "return a ToolResult, or inject the parameter with a Depends(factory) default"
                    if keyword == "exclude_args"
                    else "return a ToolResult",
                )
            )
    if _dotted(func) in clients and node.args:
        first = node.args[0]
        if (
            isinstance(first, ast.Constant)
            and isinstance(first.value, str)
            and "://" not in first.value
        ):
            found.append(
                (
                    f'Client("{first.value}")',
                    f'Client(Path("{first.value}")); a bare string path is deprecated and '
                    "a string will only mean a URL in FastMCP 5",
                )
            )
    # Other libraries take http_client=httpx... too, such as the OpenAI and Anthropic clients.
    takes_http_client = name == "streamable_http_client" or name.endswith("TokenVerifier")
    takes_http_client = takes_http_client or name == "JWTVerifier"
    for factory_keyword in ("httpx_client_factory", "http_client"):
        if factory_keyword == "http_client" and not takes_http_client:
            continue
        if factory_keyword in keywords and _mentions_httpx(keywords[factory_keyword]):
            found.append(
                (
                    f"{factory_keyword}= with httpx",
                    "import httpx2 and build the client with httpx2; FastMCP no longer uses httpx",
                )
            )
    if name in {"from_openapi", "OpenAPIProvider", "OAuth"}:
        for keyword in ("client", "auth", "httpx_client_factory"):
            if keyword in keywords and _mentions_httpx(keywords[keyword]):
                found.append(
                    (
                        f"{name}({keyword}=httpx...)",
                        "use an httpx2 client or auth object; passing httpx only works by "
                        "duck typing, warns and will be rejected",
                    )
                )
    return found


def _check_try(node: ast.Try, clients: set[str]) -> list[tuple[int, str, str]]:
    """`except httpx.X` around FastMCP calls never matches: FastMCP raises httpx2 errors.

    A body that uses httpx itself is left alone, because there the handler can match."""
    if any(_mentions_httpx(statement) for statement in node.body):
        return []
    calls_fastmcp = any(
        isinstance(child, ast.Call)
        and (
            (isinstance(child.func, ast.Attribute) and child.func.attr in FASTMCP_CALL_ATTRS)
            or _dotted(child.func) in clients
        )
        for statement in node.body
        for child in ast.walk(statement)
    )
    if not calls_fastmcp:
        return []
    found = []
    for handler in node.handlers:
        if handler.type is not None and _dotted_starts_with_httpx(handler.type):
            found.append(
                (
                    handler.lineno,
                    "except httpx.<Error> around FastMCP calls",
                    "catch the httpx2 exception; FastMCP raises httpx2 errors",
                )
            )
    return found


def _dotted_starts_with_httpx(node: ast.expr) -> bool:
    if isinstance(node, ast.Tuple):
        return any(_dotted_starts_with_httpx(element) for element in node.elts)
    return _dotted(node).split(".")[0] == "httpx"


def check_removed_names(code: str, *, path: str = "") -> list[Finding]:
    """Return every removed or changed FastMCP name found in Python source.

    A file that does not parse returns no findings; the syntax check reports it.
    """
    try:
        tree = ast.parse(code)
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return []
    results: list[Finding] = []

    def add(name: str, line: int, instead: str) -> None:
        results.append(Finding(name=name, line=line, instead=instead, path=path))

    clients = _fastmcp_client_names(tree)
    for line, client in _modern_pings(tree, clients):
        add(
            f"{client}.ping()",
            line,
            "drop the call, or open the client with mode='legacy'; ping raises "
            "'Method not found' on 2026-07-28 connections",
        )

    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            replacement = REMOVED_MODULES.get(node.module)
            if replacement:
                add(f"from {node.module} import ...", node.lineno, replacement)
            if node.module == "mcp" and any(alias.name == "McpError" for alias in node.names):
                add("McpError", node.lineno, "MCPError(code=..., message=...) from mcp")
            if node.module.startswith("fastmcp") and any(
                alias.name in {"as_proxy", "FastMCPOpenAPI", "SkillsProvider"}
                for alias in node.names
            ):
                add("removed FastMCP import", node.lineno, "see the FastMCP 4 upgrade guide")
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name in REMOVED_MODULES:
                    add(f"import {alias.name}", node.lineno, REMOVED_MODULES[alias.name])
        elif isinstance(node, ast.Call):
            for name, instead in _check_call(node, clients):
                add(name, node.lineno, instead)
            if _call_name(node) == "McpError" and node.args:
                add(
                    "McpError(ErrorData(...))",
                    node.lineno,
                    "MCPError(code=..., message=...); positional ErrorData raises TypeError",
                )
        elif isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Load):
            if node.attr in RENAMED_ATTRIBUTES:
                add(f".{node.attr}", node.lineno, RENAMED_ATTRIBUTES[node.attr])
        elif isinstance(node, ast.Try):
            for line, name, instead in _check_try(node, clients):
                add(name, line, instead)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if node.name == "on_initialize":
                add(
                    "on_initialize middleware hook",
                    node.lineno,
                    "per-request auth checks; on_initialize never runs on 2026-07-28 connections",
                )
    return sorted(results, key=lambda finding: (finding.line, finding.name))


def installed_fastmcp_major(root: Path, environment: Path | None = None) -> int | None:
    """The FastMCP major version in an environment (the project's .venv unless one is named),
    read from folder names only.

    Nothing from the project's environment is started: its own code can have changed it."""
    for pattern in ("lib/python*/site-packages", "Lib/site-packages"):
        for info in sorted((environment or root / ".venv").glob(f"{pattern}/fastmcp-*.dist-info")):
            major = info.name.removeprefix("fastmcp-").split(".")[0]
            if major.isdecimal():
                return int(major)
    return None


_BELOW_FOUR = re.compile(r"<\s*4(\.0+)*\s*(,|$)|<=\s*3|==\s*3\.|~=\s*3\.")


def declared_fastmcp_major(root: Path) -> int | None:
    """3 if the project's pyproject.toml asks for a FastMCP below 4, 4 if it allows 4, and
    None if it says nothing about FastMCP. Only the file is read."""
    try:
        data = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
        requirements = data["project"]["dependencies"]
    except (OSError, ValueError, KeyError, TypeError):
        return None
    for requirement in requirements:
        match = re.match(r"\s*fastmcp\s*(?![\w.-])(.*)", str(requirement), re.IGNORECASE)
        if match:
            return 3 if _BELOW_FOUR.search(match.group(1).split(";")[0]) else 4
    return None


def fastmcp_major(root: Path, environment: Path | None = None) -> int | None:
    """What the project runs on: the installed version if there is one, else what it asks for."""
    major = installed_fastmcp_major(root, environment)
    return major if major is not None else declared_fastmcp_major(root)


def refuse_fastmcp3(root: Path) -> None:
    """Stop before a model is asked to change a project that runs on FastMCP 3.

    mcpforge writes FastMCP 4 code now, and `update` does not change `pyproject.toml`."""
    majors = (declared_fastmcp_major(root), installed_fastmcp_major(root))
    older = [major for major in majors if major is not None and major < 4]
    if older:
        major = older[0]
        raise ValueError(
            f"{root} runs on FastMCP {major}, and mcpforge now writes FastMCP 4 code. Move it "
            "first: ask for `fastmcp>=4.2.11,<5` and `mcp>=2.3.0,<3` in pyproject.toml and "
            "fastmcp.json, run `uv sync`, then `mcpforge validate`."
        )


def check_project_files(root: Path, environment: Path | None = None) -> list[Finding]:
    """Scan the project's own Python files under root.

    A project that runs on an older FastMCP has no findings: there the names are right."""
    major = fastmcp_major(root, environment)
    if major is not None and major < 4:
        return []
    skip = {"__pycache__", "node_modules", "_vendor", "site-packages"}
    findings: list[Finding] = []
    for folder, subfolders, names in os.walk(root):
        # Hidden folders hold no project code: .venv, .git and the .uv-cache of validation. Nor
        # does a virtual environment of any name (`uv venv venv`): it has a pyvenv.cfg.
        subfolders[:] = sorted(
            n
            for n in subfolders
            if n not in skip
            and not n.startswith(".")
            and not Path(folder, n, "pyvenv.cfg").exists()
        )
        for name in sorted(names):
            file = Path(folder, name)
            if file.suffix != ".py" or not file.is_file():
                continue
            try:
                code = file.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            relative = file.relative_to(root).as_posix()
            findings.extend(check_removed_names(code, path=relative))
    return findings
