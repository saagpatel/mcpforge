"""What self-heal may send to the model provider about a failed validation.

`ValidationResult.errors` is for the user and can hold anything a server logs while it is
imported. This module builds `repair_errors`, which holds only what a repair needs.
"""

import json
import re

_MARK = "@@mcpforge-import-error:"
# As validator.check_lint formats a problem that ruff found in server.py.
_LINT = re.compile(r"(?:[A-Z]+\d+|None|invalid-syntax): .+ \(line \d+\)")

# Runs in the project's own Python. The exception is reported apart from everything the
# server prints, because text that looks like a traceback can also come from a log.
IMPORT_CHECK = f"""\
import json, os, traceback
project = os.path.realpath(os.getcwd())
try:
    from server import mcp
except BaseException as error:
    try:
        message = str(error)
    except Exception:
        message = ""
    for folder, shown in ((project + os.sep, ""), (os.path.expanduser("~"), "~")):
        message = message.replace(folder, shown)
    server = os.path.join(project, "server.py")
    report = {{
        "type": type(error).__qualname__,
        "message": message[:2000],
        "frames": [
            [frame.lineno, frame.name, frame.line]
            for frame in traceback.extract_tb(error.__traceback__)
            if os.path.realpath(frame.filename) == server
        ],
    }}
    os.write(2, ({_MARK!r} + json.dumps(report) + "\\n").encode())
    raise
"""


def split_import_report(stderr: str) -> tuple[str, str]:
    """Return the import check's own output for the user, and the report for a repair."""
    shown, mark, rest = stderr.rpartition(_MARK)
    if not mark:
        return stderr, "The import check failed without a Python exception from server.py."
    line, _, after = rest.partition("\n")
    try:
        report = json.loads(line)
        lines = [f"{report['type']}: {report['message']}"]
        lines += [f"  server.py, line {n}, in {name}: {code}" for n, name, code in report["frames"]]
    except (ValueError, KeyError, TypeError):
        lines = ["The import check failed; its report could not be read."]
    return (shown + after).strip(), "\n".join(lines)


def lint_for_repair(lint_errors: list[str]) -> list[str]:
    """Keep the problems ruff found in server.py, not its other output."""
    return [error for error in lint_errors if _LINT.fullmatch(error)]
