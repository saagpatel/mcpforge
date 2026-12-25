"""A server that mcpforge writes does not ask pypi.org for a newer FastMCP when it starts."""

from __future__ import annotations

import ast
import json
import subprocess
import sys
from pathlib import Path

import pytest

from mcpforge.update_check import with_update_check_off

HEAD = 'from fastmcp import FastMCP\n\nmcp = FastMCP("x")\n\n\n'
SERVER = HEAD + 'if __name__ == "__main__":\n    mcp.run(transport="stdio")\n'

# Records every attempt to look up a name or to connect, and refuses it.
RUNNER = """
import json, runpy, socket, sys
seen = []

def refuse(name):
    def attempt(*args, **kwargs):
        seen.append(name)
        raise OSError("blocked by the test")
    return attempt

for name in ("getaddrinfo", "gethostbyname", "gethostbyname_ex", "create_connection"):
    setattr(socket, name, refuse(name))
socket.socket.connect = refuse("connect")
socket.socket.connect_ex = refuse("connect_ex")
try:
    runpy.run_path(sys.argv[1], run_name="__main__")
finally:
    open(sys.argv[2], "w").write(json.dumps(seen))
"""


@pytest.mark.parametrize(
    ("call", "expected"),
    [
        ("mcp.run()", "mcp.run(show_banner=False)"),
        ('mcp.run(transport="stdio")', 'mcp.run(transport="stdio", show_banner=False)'),
        ('mcp.run(transport="http",)', 'mcp.run(transport="http", show_banner=False)'),
        ("mcp.run(show_banner=True)", "mcp.run(show_banner=True)"),
        ("mcp.run(**options)", "mcp.run(**options)"),
        ("asyncio.run(mcp.run_async())", "asyncio.run(mcp.run_async(show_banner=False))"),
        ("other.run()", "other.run()"),
        # a comment before the closing parenthesis that ends with a comma or an opening one
        (
            'mcp.run(\n        transport="http"  # http, not stdio,\n    )',
            'mcp.run(\n        transport="http", show_banner=False  # http, not stdio,\n    )',
        ),
        (
            "mcp.run(  # start (\n    )",
            "mcp.run(  # start (\n    show_banner=False)",
        ),
        (
            'mcp.run(\n        transport="http",  # the comma is there\n    )',
            'mcp.run(\n        transport="http", show_banner=False  # the comma is there\n    )',
        ),
        # a character above that str.splitlines counts as a line end, and ast does not
        (
            'x = "a\\u2028b"\nmcp.run()',
            'x = "a\\u2028b"\nmcp.run(show_banner=False)',
        ),
    ],
)
def test_the_call_that_starts_the_server_gets_no_banner(call: str, expected: str) -> None:
    result = with_update_check_off(f"{HEAD}if True:\n    {call}\n")
    assert result == f"{HEAD}if True:\n    {expected}\n"
    ast.parse(result)
    assert with_update_check_off(result) == result


def test_a_call_over_several_lines_and_code_that_does_not_parse() -> None:
    code = HEAD + 'mcp.run(\n    transport="http",\n    port=1,\n)\n'
    result = with_update_check_off(code)
    ast.parse(result)
    assert "show_banner=False" in result
    assert with_update_check_off("def broken(:\n") == "def broken(:\n"


def test_a_started_server_contacts_nobody(tmp_path: Path) -> None:
    (tmp_path / "server.py").write_text(with_update_check_off(SERVER))
    (tmp_path / "run.py").write_text(RUNNER)
    attempts = tmp_path / "attempts.json"
    environment = {
        "PATH": "",
        "HOME": str(tmp_path),
        "FASTMCP_HOME": str(tmp_path / "home"),  # no earlier answer to read from a cache
    }
    run = subprocess.run(
        [sys.executable, str(tmp_path / "run.py"), str(tmp_path / "server.py"), str(attempts)],
        cwd=tmp_path,
        env=environment,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert attempts.exists(), run.stderr
    assert json.loads(attempts.read_text()) == []
