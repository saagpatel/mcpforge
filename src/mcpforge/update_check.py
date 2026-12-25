"""FastMCP asks pypi.org for a newer version when it shows its start banner. A server that
mcpforge writes should not contact anybody on its own, so `run` is called without the banner
(`FASTMCP_CHECK_FOR_UPDATES=off` switches the check off from outside, for any server). The
change is one keyword in the call, so no import changes and no rule about imports is touched."""

import ast

_KEYWORD = "show_banner=False"
_RUNNERS = ("run", "run_async")


def _server_names(tree: ast.Module) -> set[str]:
    """Module-level names that are assigned a FastMCP(...) call."""
    names: set[str] = set()
    for node in tree.body:
        value = node.value if isinstance(node, ast.Assign | ast.AnnAssign) else None
        call = value if isinstance(value, ast.Call) else None
        if call is None:
            continue
        func = call.func
        if (isinstance(func, ast.Name) and func.id == "FastMCP") or (
            isinstance(func, ast.Attribute) and func.attr == "FastMCP"
        ):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            names.update(target.id for target in targets if isinstance(target, ast.Name))
    return names


def with_update_check_off(code: str) -> str:
    """Add `show_banner=False` to each `<server>.run(...)` call that has no choice about it."""
    try:
        tree = ast.parse(code)
    except (SyntaxError, ValueError):
        return code
    servers = _server_names(tree)
    lines = code.splitlines(keepends=True)
    edits: list[tuple[int, int, str]] = []
    for node in ast.walk(tree):
        if not (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr in _RUNNERS
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id in servers
            and node.end_lineno is not None
            and node.end_col_offset is not None
        ):
            continue
        if any(keyword.arg in ("show_banner", None) for keyword in node.keywords):
            continue
        row, column = node.end_lineno - 1, node.end_col_offset - 1  # the closing parenthesis
        text = lines[row].encode()[:column].decode()
        before = "".join(lines[:row]) + text
        last = before.rstrip()[-1:]
        lead = "" if last == "(" else " " if last == "," else ", "
        edits.append((row, len(text), lead + _KEYWORD))
    for row, column, text in sorted(edits, reverse=True):
        lines[row] = lines[row][:column] + text + lines[row][column:]
    return "".join(lines)
