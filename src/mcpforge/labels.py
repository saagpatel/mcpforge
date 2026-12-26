"""Read-only labels for generated tools, and a static check that they are honest.

A tool that only reads gets ``readOnlyHint`` so clients and audit tools can tell it apart.
The label is a claim, never a permission. The name-based choice is a guess, and
``find_label_conflicts`` is a partial check: it reads the generated source and names any
labelled tool whose body (or a helper in the same file) shows a write it recognises.
"""

from __future__ import annotations

import ast
import re

from mcpforge.models import ServerPlan, ToolDef

_READ_FIRST = frozenset("get list read search find show describe count stat lookup view".split())
_WRITE_TOKENS = frozenset(
    (
        "create update delete remove write set add send post put patch save run exec execute clear "
        "reset append insert increment decrement archive replace make mark upload push pop drop "
        "move rename copy touch kill start stop trigger submit commit sync import export and or "
        "sql query"
    ).split()
)
_WRITE_ATTRS = frozenset(
    "write_text write_bytes mkdir touch unlink rmdir rename symlink_to hardlink_to chmod truncate "
    "copytree".split()
)
_WRITE_CALLS = frozenset(
    (
        "os.remove os.unlink os.rename os.replace os.makedirs os.mkdir os.rmdir os.chmod os.system "
        "shutil.copy shutil.copy2 shutil.copyfile shutil.copytree shutil.move shutil.rmtree "
        "subprocess.run subprocess.Popen subprocess.call subprocess.check_call "
        "subprocess.check_output subprocess.getoutput tempfile.mkstemp tempfile.mkdtemp "
        "os.popen os.symlink os.link os.truncate os.removedirs os.renames "
        "asyncio.create_subprocess_exec asyncio.create_subprocess_shell"
    ).split()
)
_HTTP_WRITES = frozenset({"post", "put", "patch", "delete"})
_SQL_WRITE = re.compile(r"\b(insert|update|delete|drop|create|alter|replace)\b", re.IGNORECASE)
_OPEN_MODE = re.compile(r"[rwaxbt+]{1,4}")
_HINTS = '{"readOnlyHint": True, "destructiveHint": False}'
_LINE = re.compile(r"[^\r\n]*(?:\r\n|\r|\n)|[^\r\n]+")


def looks_read_only(tool: ToolDef) -> bool:
    """A name-based guess: a read verb first, and no write word anywhere in the name.

    An HTTP method other than GET or HEAD always rules it out.
    """
    if tool.method and tool.method.upper() not in {"GET", "HEAD"}:
        return False
    tokens = tool.name.lower().split("_")
    return tokens[0] in _READ_FIRST and not _WRITE_TOKENS & set(tokens[1:])


def _marked(tool: ToolDef) -> bool:
    return tool.read_only_hint is True and tool.destructive_hint is not True


def _guessed(tool: ToolDef) -> bool:
    """A guess stays out of the plan: there a read-only hint also permits a retry."""
    undecided = tool.read_only_hint is None and tool.destructive_hint is not True
    return undecided and looks_read_only(tool)


def _dotted(node: ast.expr) -> str:
    parts: list[str] = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        parts.append(node.id)
    return ".".join(reversed(parts))


def _tool_decorator(node: ast.expr) -> ast.Call | bool:
    """The Call for ``@mcp.tool(...)``, True for bare ``@mcp.tool``, False for anything else."""
    target = node.func if isinstance(node, ast.Call) else node
    if not (isinstance(target, ast.Attribute) and target.attr == "tool"):
        return False
    return node if isinstance(node, ast.Call) else True


def add_read_only_annotations(source: str, plan: ServerPlan) -> str:
    """Add ``annotations={...}`` to tools that only read, when the code has none.

    These are the ones the plan marks, and those a guess finds unless their code shows a write.

    The decorator is rebuilt from its syntax tree, so multi-line calls and trailing commas
    cannot be corrupted. If the result does not parse, the source is returned unchanged.
    """
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError):
        return source
    writing = _writes(tree)
    wanted = {t.name for t in plan.tools if _marked(t) or (_guessed(t) and t.name not in writing)}
    if not wanted:
        return source
    lines = _LINE.findall(source)
    edits: list[tuple[int, int, str]] = []  # (first line, last line, new text), 0-based
    for node in ast.walk(tree):
        if not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) or node.name not in wanted:
            continue
        for deco in node.decorator_list:
            found = _tool_decorator(deco)
            if found is False or deco.end_lineno is None:
                continue
            if isinstance(found, ast.Call):
                if any(k.arg == "annotations" for k in found.keywords):
                    continue
                head = ast.unparse(found)[:-1]  # the call without its closing parenthesis
                joined = ", " if found.args or found.keywords else ""
                text = f"{head}{joined}annotations={_HINTS})"
            else:
                text = f"{ast.unparse(deco)}(annotations={_HINTS})"
            first = lines[deco.lineno - 1]
            indent = first[: len(first) - len(first.lstrip())]
            ending = "\r\n" if lines[deco.end_lineno - 1].endswith("\r\n") else "\n"
            edits.append((deco.lineno - 1, deco.end_lineno - 1, f"{indent}@{text}{ending}"))
    for first_line, last_line, text in sorted(edits, reverse=True):
        lines[first_line : last_line + 1] = [text]
    result = "".join(lines)
    try:
        ast.parse(result)
    except (SyntaxError, ValueError):
        return source
    return result


def _read_only_declared(func: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    for deco in func.decorator_list:
        if not (isinstance(deco, ast.Call) and _tool_decorator(deco)):
            continue
        for keyword in deco.keywords:
            if keyword.arg != "annotations":
                continue
            value = keyword.value
            if isinstance(value, ast.Dict):
                pairs = zip(value.keys, value.values, strict=False)
                if any(
                    isinstance(k, ast.Constant)
                    and k.value == "readOnlyHint"
                    and isinstance(v, ast.Constant)
                    and v.value is True
                    for k, v in pairs
                ):
                    return True
            if isinstance(value, ast.Call) and any(
                k.arg in {"readOnlyHint", "read_only_hint"}
                and isinstance(k.value, ast.Constant)
                and k.value.value is True
                for k in value.keywords
            ):
                return True
    return False


def _aliases(tree: ast.Module) -> dict[str, str]:
    """Local names for imported modules and functions, so `from os import remove` is seen."""
    found: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                # `import os.path` binds the name `os`, not `os.path`.
                top = alias.name.split(".")[0]
                found[alias.asname or top] = alias.name if alias.asname else top
        elif isinstance(node, ast.ImportFrom) and node.module:
            for alias in node.names:
                found[alias.asname or alias.name] = f"{node.module}.{alias.name}"
    return found


def _sql_text(call: ast.Call) -> str:
    parts: list[str] = []
    for arg in call.args:
        for part in ast.walk(arg):
            if isinstance(part, ast.Constant) and isinstance(part.value, str):
                parts.append(part.value)
    return " ".join(parts)


def _write_reason(call: ast.Call, aliases: dict[str, str]) -> str | None:
    name = _dotted(call.func)
    head, _, rest = name.partition(".")
    resolved = f"{aliases[head]}.{rest}".rstrip(".") if head in aliases else name
    attr = call.func.attr if isinstance(call.func, ast.Attribute) else resolved
    if resolved == "open" or attr == "open":
        # The mode comes first in `path.open(mode)` and second in `open(path, mode)`.
        given = [*call.args[:2], *(k.value for k in call.keywords if k.arg == "mode")]
        for mode in given:
            if (
                isinstance(mode, ast.Constant)
                and isinstance(mode.value, str)
                and _OPEN_MODE.fullmatch(mode.value)
                and set(mode.value) & set("wax+")
            ):
                return f"opens a file for writing ({name})"
    if resolved in _WRITE_CALLS:
        return f"calls {resolved}"
    if isinstance(call.func, ast.Attribute) and attr in _WRITE_ATTRS:
        return f"calls .{attr}()"
    if isinstance(call.func, ast.Attribute) and attr in _HTTP_WRITES:
        return f"sends an HTTP {attr.upper()} ({name})"
    if isinstance(call.func, ast.Attribute) and attr in {"request", "stream"}:
        for arg in [*call.args[:2], *(k.value for k in call.keywords if k.arg == "method")]:
            if isinstance(arg, ast.Constant) and str(arg.value).lower() in _HTTP_WRITES:
                return f"sends an HTTP {str(arg.value).upper()} ({name})"
    if attr in {"execute", "executemany", "executescript"} and _SQL_WRITE.search(_sql_text(call)):
        return "runs a SQL statement that changes data"
    return None


def _functions(tree: ast.Module) -> dict[str, ast.FunctionDef | ast.AsyncFunctionDef]:
    """By name. Of two with the same name the one that is a tool counts."""
    funcs = [n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef)]
    funcs.sort(key=lambda func: any(_tool_decorator(deco) for deco in func.decorator_list))
    return {func.name: func for func in funcs}


def _writes(tree: ast.Module) -> dict[str, str]:
    """Functions that appear to write, themselves or through a same-file helper, with the reason."""
    aliases = _aliases(tree)
    funcs = _functions(tree)

    def reason(func: ast.FunctionDef | ast.AsyncFunctionDef, seen: frozenset[str]) -> str | None:
        for child in ast.walk(func):
            if not isinstance(child, ast.Call):
                continue
            if found := _write_reason(child, aliases):
                return found
            callee = child.func.id if isinstance(child.func, ast.Name) else None
            if callee and callee in funcs and callee not in seen and callee != func.name:
                if inner := reason(funcs[callee], seen | {func.name, callee}):
                    return f"via {callee}(): {inner}"
        return None

    reasons = {name: reason(func, frozenset({name})) for name, func in funcs.items()}
    return {name: why for name, why in reasons.items() if why}


def find_label_conflicts(source: str) -> list[tuple[str, str]]:
    """Tools labelled read-only whose body, or a same-file helper it calls, appears to write.

    Returns (tool name, reason). A partial check: it finds the common forms, not every write.
    """
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError):
        return []
    funcs = _functions(tree)
    return sorted(
        (name, why) for name, why in _writes(tree).items() if _read_only_declared(funcs[name])
    )
