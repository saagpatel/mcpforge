"""Read-only labels for generated tools, and a static check that they are honest.

A tool that only reads gets ``readOnlyHint`` so clients and audit tools can tell
it apart. The label is a claim, never a permission: ``find_label_conflicts``
reads the generated source and names any labelled tool whose body writes.
"""

from __future__ import annotations

import ast
import re

from mcpforge.models import ServerPlan, ToolDef

_READ_VERBS = re.compile(
    r"^(get|list|read|search|find|show|describe|count|stat|lookup|view|query)_"
)
_WRITE_VERBS = re.compile(
    r"(create|update|delete|remove|write|set|add|send|post|put|patch|save|run|exec)"
)
_WRITE_ATTRS = frozenset(
    "write_text write_bytes mkdir touch unlink rmdir rename symlink_to hardlink_to chmod truncate".split()  # noqa: E501
)
_WRITE_CALLS = frozenset(
    (
        "os.remove os.unlink os.rename os.replace os.makedirs os.mkdir os.rmdir os.chmod os.system "
        "shutil.copy shutil.copy2 shutil.copyfile shutil.move shutil.rmtree "
        "subprocess.run subprocess.Popen subprocess.call tempfile.mkstemp tempfile.mkdtemp"
    ).split()
)
_HTTP_WRITES = frozenset({"post", "put", "patch", "delete"})
_SQL_WRITE = re.compile(r"\b(insert|update|delete|drop|create|alter|replace)\b", re.IGNORECASE)
_HINTS = {"readOnlyHint": True, "destructiveHint": False}


def looks_read_only(tool: ToolDef) -> bool:
    """A tool only reads when its HTTP method (if any) is GET/HEAD and its name is a read verb."""
    if tool.method:
        return tool.method.upper() in {"GET", "HEAD"}
    name = tool.name.lower()
    return bool(_READ_VERBS.match(name)) and not _WRITE_VERBS.search(name.split("_", 1)[1])


def label_plan(plan: ServerPlan) -> list[str]:
    """Set ``read_only_hint`` on tools that only read and have no label yet. Returns their names."""
    labelled: list[str] = []
    for tool in plan.tools:
        if (
            tool.read_only_hint is None
            and tool.destructive_hint is not True
            and looks_read_only(tool)
        ):
            tool.read_only_hint = True
            tool.destructive_hint = False
            labelled.append(tool.name)
    return labelled


def _dotted(node: ast.expr) -> str:
    parts: list[str] = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        parts.append(node.id)
    return ".".join(reversed(parts))


def _is_tool_decorator(node: ast.expr) -> ast.Call | bool:
    """True for bare ``@mcp.tool``, the Call for ``@mcp.tool(...)``, False for anything else."""
    target = node.func if isinstance(node, ast.Call) else node
    if not (isinstance(target, ast.Attribute) and target.attr == "tool"):
        return False
    return node if isinstance(node, ast.Call) else True


def add_read_only_annotations(source: str, plan: ServerPlan) -> str:
    """Add ``annotations={...}`` to tools the plan labels read-only, when the code has none."""
    wanted = {t.name for t in plan.tools if t.read_only_hint is True}
    if not wanted:
        return source
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return source
    lines = source.splitlines(keepends=True)
    edits: list[tuple[int, int, str]] = []  # (line index, end column, text) applied bottom-up
    for node in ast.walk(tree):
        if not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) or node.name not in wanted:
            continue
        for deco in node.decorator_list:
            found = _is_tool_decorator(deco)
            if found is False:
                continue
            literal = ", ".join(f'"{k}": {v}' for k, v in _HINTS.items())
            if found is True:
                assert isinstance(deco, ast.Attribute) and deco.end_lineno
                edits.append(
                    (deco.end_lineno - 1, deco.end_col_offset or 0, f"(annotations={{{literal}}})")
                )
            elif isinstance(found, ast.Call) and not any(
                k.arg == "annotations" for k in found.keywords
            ):
                if found.end_lineno is None:
                    continue
                inner = bool(found.args or found.keywords)
                edits.append(
                    (
                        found.end_lineno - 1,
                        (found.end_col_offset or 1) - 1,
                        (", " if inner else "") + f"annotations={{{literal}}}",
                    )
                )
    for index, column, text in sorted(edits, reverse=True):
        encoded = lines[index].encode()
        lines[index] = (encoded[:column] + text.encode() + encoded[column:]).decode()
    return "".join(lines)


def _declares_read_only(func: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    for deco in func.decorator_list:
        if isinstance(deco, ast.Call) and _is_tool_decorator(deco):
            for keyword in deco.keywords:
                if keyword.arg == "annotations" and isinstance(keyword.value, ast.Dict):
                    for key, value in zip(keyword.value.keys, keyword.value.values, strict=False):
                        if (
                            isinstance(key, ast.Constant)
                            and key.value == "readOnlyHint"
                            and isinstance(value, ast.Constant)
                            and value.value is True
                        ):
                            return True
    return False


def _write_reason(call: ast.Call) -> str | None:
    name = _dotted(call.func)
    if name == "open" or name.endswith(".open"):
        mode = (
            call.args[1]
            if len(call.args) > 1
            else next((k.value for k in call.keywords if k.arg == "mode"), None)
        )
        if (
            isinstance(mode, ast.Constant)
            and isinstance(mode.value, str)
            and set(mode.value) & set("wax+")
        ):
            return f"opens a file for writing ({name})"
    if name in _WRITE_CALLS:
        return f"calls {name}"
    attr = call.func.attr if isinstance(call.func, ast.Attribute) else name
    if isinstance(call.func, ast.Attribute) and attr in _WRITE_ATTRS:
        return f"calls .{attr}()"
    if (
        "." in name
        and attr in _HTTP_WRITES
        and name.split(".")[0] in {"requests", "httpx", "client", "session"}
    ):
        return f"sends an HTTP {attr.upper()} ({name})"
    if attr in {"execute", "executemany", "executescript"}:
        text = " ".join(
            a.value for a in call.args if isinstance(a, ast.Constant) and isinstance(a.value, str)
        )
        if _SQL_WRITE.search(text):
            return "runs a SQL statement that changes data"
    return None


def find_label_conflicts(source: str) -> list[tuple[str, str]]:
    """Tools labelled read-only whose body appears to write. Returns (tool name, reason)."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return []
    found: list[tuple[str, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) and _declares_read_only(node):
            for child in ast.walk(node):
                if isinstance(child, ast.Call) and (reason := _write_reason(child)):
                    found.append((node.name, reason))
                    break
    return sorted(found)
