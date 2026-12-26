"""FastMCP asks pypi.org for a newer version when it shows its start banner. A server that
mcpforge writes should not contact anybody on its own, so `run` is called without the banner
(`FASTMCP_CHECK_FOR_UPDATES=off` switches the check off from outside, for any server). The
change is one keyword in the call, so no import changes and no rule about imports is touched."""

import ast
import io
import re
import tokenize

_KEYWORD = "show_banner=False"
_RUNNERS = ("run", "run_async")
# The line ends that `ast` and `tokenize` count. `str.splitlines` splits at more.
_LINES = re.compile(r"[^\r\n]*(?:\r\n|\r|\n)|[^\r\n]+")


def _server_names(tree: ast.Module) -> set[str]:
    """Module-level names that are assigned a FastMCP(...) call."""
    names: set[str] = set()
    for node in tree.body:
        value = node.value if isinstance(node, ast.Assign | ast.AnnAssign) else None
        if not isinstance(value, ast.Call):
            continue
        func = value.func
        if (isinstance(func, ast.Name) and func.id == "FastMCP") or (
            isinstance(func, ast.Attribute) and func.attr == "FastMCP"
        ):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            names.update(target.id for target in targets if isinstance(target, ast.Name))
    return names


def _runs(tree: ast.Module) -> list[ast.Call]:
    servers = _server_names(tree)
    return [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr in _RUNNERS
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id in servers
    ]


def _eligible(call: ast.Call) -> bool:
    return not any(keyword.arg in ("show_banner", None) for keyword in call.keywords)


def _position(lines: list[str], line: int, offset: int) -> tuple[int, int]:
    """An `ast` position (line, UTF-8 byte offset) as (line index, character index)."""
    return line - 1, len(lines[line - 1].encode()[:offset].decode())


def _edit(lines: list[str], tokens: list[tokenize.TokenInfo], call: ast.Call) -> tuple | None:
    """Where the keyword goes, and the text: right after the last argument or its comma."""
    assert call.end_lineno is not None and call.end_col_offset is not None
    closing = _position(lines, call.end_lineno, call.end_col_offset - 1)
    arguments = [*call.args, *call.keywords]
    if not arguments:
        return (*closing, _KEYWORD)
    last = max(arguments, key=lambda node: (node.end_lineno or 0, node.end_col_offset or 0))
    assert last.end_lineno is not None and last.end_col_offset is not None
    end = _position(lines, last.end_lineno, last.end_col_offset)
    for token in tokens:
        start = (token.start[0] - 1, token.start[1])
        if start < end or start >= closing:
            continue
        if token.type in (tokenize.COMMENT, tokenize.NL, tokenize.NEWLINE):
            continue
        if token.type == tokenize.OP and token.string == ",":
            return (token.end[0] - 1, token.end[1], f" {_KEYWORD}")
        break
    return (*end, f", {_KEYWORD}")


def with_update_check_off(code: str) -> str:
    """Add `show_banner=False` to each `<server>.run(...)` call that has no choice about it.

    If the result does not parse, or a call does not end up with exactly one `show_banner`,
    the code is returned as it was.
    """
    try:
        tree = ast.parse(code)
        tokens = list(tokenize.generate_tokens(io.StringIO(code).readline))
    except (SyntaxError, ValueError, tokenize.TokenError):
        return code
    wanted = [call for call in _runs(tree) if _eligible(call)]
    if not wanted:
        return code
    lines = _LINES.findall(code)
    edits = []
    for call in wanted:
        edit = _edit(lines, tokens, call)
        if edit is None:
            return code
        edits.append(edit)
    for row, column, text in sorted(edits, reverse=True):
        lines[row] = lines[row][:column] + text + lines[row][column:]
    result = "".join(lines)
    try:
        after = _runs(ast.parse(result))
    except (SyntaxError, ValueError):
        return code
    before = _runs(tree)
    banner = [sum(keyword.arg == "show_banner" for keyword in call.keywords) for call in after]
    if len(after) != len(before) or any(count > 1 for count in banner):
        return code
    if sum(banner) != len(wanted) + sum(
        any(keyword.arg == "show_banner" for keyword in call.keywords) for call in before
    ):
        return code
    return result
