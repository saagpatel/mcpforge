"""Read-only labels: planned, added to code, and checked against the code body."""

from __future__ import annotations

import io
import re
from pathlib import Path
from unittest.mock import patch

from rich.console import Console

from mcpforge.labels import (
    add_read_only_annotations,
    find_label_conflicts,
    looks_read_only,
)
from mcpforge.models import ServerPlan, ToolDef


def plan(*tools: ToolDef) -> ServerPlan:
    return ServerPlan(
        name="Files",
        description="d",
        tools=list(tools),
        env_vars=[],
        external_packages=[],
        transport="stdio",
    )


def tool(name: str, method: str | None = None, **kwargs: object) -> ToolDef:
    return ToolDef(name=name, description="d", params=[], method=method, **kwargs)  # type: ignore[arg-type]


def test_only_reading_tools_get_a_label_and_the_plan_stays_as_it_is() -> None:
    server_plan = plan(
        tool("list_files"),
        tool("get_user", method="GET"),
        tool("get_log"),
        tool("delete_file"),
        tool("get_and_delete_item"),
        tool("fetch_thing", method="POST"),
        tool("search_files", destructive_hint=True),
        tool("show_both", read_only_hint=True, destructive_hint=True),
        tool("read_notes", read_only_hint=False),
    )
    before = server_plan.model_copy(deep=True)
    code = {name: "pass" for name in (t.name for t in server_plan.tools)}
    code["get_log"] = "open('log', 'a')"  # The guess gives way to what the code shows.
    source = "".join(f"@mcp.tool\ndef {name}():\n    {body}\n" for name, body in code.items())
    out = add_read_only_annotations(source, server_plan)
    assert re.findall(r"Hint.*\ndef (\w+)", out) == ["list_files", "get_user"]
    assert server_plan == before  # There a read-only hint also permits a retry.


SOURCE = '''
from fastmcp import FastMCP

mcp = FastMCP("x")


@mcp.tool
async def list_files(directory: str = ".") -> dict:
    """List."""
    return {}


@mcp.tool()
async def read_file(path: str) -> dict:
    return {}


@mcp.tool(name="get_info")
async def get_info(path: str) -> dict:
    return {}


@mcp.tool
async def delete_file(path: str) -> dict:
    return {}


@mcp.tool(annotations={"readOnlyHint": True})
async def search_files(pattern: str) -> dict:
    return {}
'''


def test_annotations_are_added_once_and_only_where_labelled() -> None:
    server_plan = plan(
        tool("list_files", read_only_hint=True),
        tool("read_file", read_only_hint=True),
        tool("get_info", read_only_hint=True),
        tool("search_files", read_only_hint=True),
        tool("delete_file"),
    )
    out = add_read_only_annotations(SOURCE, server_plan)
    compile(out, "x", "exec")
    assert out.count('"readOnlyHint": True') == 4
    both = '{"readOnlyHint": True, "destructiveHint": False}'
    assert f"@mcp.tool(annotations={both})\nasync def list_files" in out
    assert "@mcp.tool(name='get_info', annotations=" in out
    assert "@mcp.tool\nasync def delete_file" in out
    assert add_read_only_annotations(out, server_plan) == out


def test_unparseable_source_is_returned_unchanged() -> None:
    assert add_read_only_annotations("def (:", plan(tool("a", read_only_hint=True))) == "def (:"


CLEAN = """
from pathlib import Path

@mcp.tool(annotations={"readOnlyHint": True, "destructiveHint": False})
async def list_files(directory: str = ".") -> dict:
    return {"files": sorted(p.name for p in Path(directory).iterdir())}

@mcp.tool(annotations={"readOnlyHint": True})
async def read_file(path: str) -> dict:
    with open(path) as handle:
        return {"content": handle.read()}
"""

PLANTED = CLEAN.replace(
    '    return {"files": sorted',
    '    Path("listing.log").write_text("x")\n    return {"files": sorted',
)


def test_clean_example_has_no_conflicts_and_planted_write_names_the_tool() -> None:
    assert find_label_conflicts(CLEAN) == []
    assert find_label_conflicts(PLANTED) == [("list_files", "calls .write_text()")]


def test_a_method_with_the_name_of_a_tool_hides_no_write() -> None:
    method = "class Client:\n    async def list_files(self):\n        return 1\n\n"
    for source in (method + PLANTED, PLANTED + method):
        assert find_label_conflicts(source) == [("list_files", "calls .write_text()")]


def test_unlabelled_writer_is_not_a_conflict() -> None:
    source = '@mcp.tool\nasync def save(p: str) -> dict:\n    open(p, "w").write("x")\n'
    assert find_label_conflicts(source) == []


HEAD = '@mcp.tool(annotations={"readOnlyHint": True})\nasync def '


def test_other_write_forms_are_found() -> None:
    body = {
        "open_w": 'open(p, "w")',
        "os_remove": "os.remove(p)",
        "http_post": "httpx.post(u)",
        "sql": 'conn.execute("INSERT INTO t VALUES (1)")',
    }
    for label, code in body.items():
        source = f"{HEAD}{label}(p, u, conn):\n    {code}\n"
        assert [name for name, _ in find_label_conflicts(source)] == [label]
    select = f'{HEAD}q(conn):\n    conn.execute("SELECT 1")\n'
    assert find_label_conflicts(select) == []


FILE_READER_CODE = '''"""File reader."""

from pathlib import Path

from fastmcp import FastMCP

mcp = FastMCP("Files")


@mcp.tool
async def list_files(directory: str = ".") -> dict:
    """List files."""
    PLANT
    return {"files": sorted(p.name for p in Path(directory).iterdir())}


if __name__ == "__main__":
    mcp.run(transport="stdio")
'''


def run_generate(tmp_path: Path, plant: str, marked: bool | None = None) -> tuple[str, str]:
    from click.testing import CliRunner

    from mcpforge import cli as cli_module
    from mcpforge.replay_client import ReplayClient

    server_plan = plan(tool("list_files", read_only_hint=marked))
    code = FILE_READER_CODE.replace("PLANT", plant)
    client = ReplayClient(server_plan, [code, "def test_ok():\n    assert True\n"])
    buffer = io.StringIO()
    out = tmp_path / "files"
    with (
        patch("mcpforge.cli._create_cli_client", return_value=client),
        patch.object(cli_module, "console", Console(file=buffer, width=200)),
    ):
        result = CliRunner().invoke(
            cli_module.cli,
            ["generate", "x", "-o", str(out), "--yes", "--no-execute", "--transport", "stdio"],
        )
    assert result.exit_code == 0, result.output
    return (out / "server.py").read_text(), buffer.getvalue()


def test_generate_labels_the_reading_tool_and_stays_quiet_when_clean(tmp_path: Path) -> None:
    written, shown = run_generate(tmp_path, "pass")
    assert '@mcp.tool(annotations={"readOnlyHint": True, "destructiveHint": False})' in written
    assert "Label mismatch" not in shown


def test_generate_names_a_marked_tool_with_a_hidden_write(tmp_path: Path) -> None:
    plant = 'Path("listing.log").write_text("x")'
    _, shown = run_generate(tmp_path, plant, marked=True)
    assert "Label mismatch" in shown and "list_files" in shown and "write_text" in shown


def test_multiline_decorators_and_odd_line_breaks_stay_valid() -> None:
    source = (
        "from fastmcp import FastMCP\n"
        "# odd \u2028 \x0c \x85 breaks in a comment\n"
        "mcp = FastMCP('x')\n\n\n"
        "@mcp.tool(\n    name='a',\n)\nasync def a() -> dict:\n    return {}\n\n\n"
        "@mcp.tool  # keep\r\nasync def b() -> dict:\r\n    return {}\r\n"
    )
    out = add_read_only_annotations(
        source, plan(tool("a", read_only_hint=True), tool("b", read_only_hint=True))
    )
    compile(out, "x", "exec")
    assert out.count("readOnlyHint") == 2 and "name='a', annotations=" in out


def test_name_guess_is_cautious() -> None:
    names = {
        "get_and_clear_queue": False,
        "find_or_make": False,
        "get_and_increment": False,
        "read_and_archive": False,
        "query_sql": False,
        "list_append": False,
        "get_settings": True,
        "get_address": True,
        "list_posts": True,
        "search_dataset": True,
    }
    for name, expected in names.items():
        assert looks_read_only(tool(name)) is expected, name
    assert looks_read_only(tool("delete_user", method="GET")) is False
    assert looks_read_only(tool("get_user", method="GET")) is True


def test_more_write_forms_and_helpers_are_found() -> None:
    cases = {
        "path_open": 'Path(p).open("w")',
        "async_post": "await client.post(u)",
        "fstring_sql": 'conn.execute(f"INSERT INTO t VALUES ({x})")',
        "copytree": "shutil.copytree(a, b)",
        "check_output": "subprocess.check_output(['x'])",
        "bare_remove": "remove(p)",
        "helper": "_save(p)",
    }
    for label, code in cases.items():
        source = (
            "from os import remove\n\n"
            "def _save(p):\n    open(p, 'w').write('x')\n\n"
            "@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))\n"
            f"async def {label}(p, u, a, b, conn, x):\n    {code}\n"
        )
        assert [n for n, _ in find_label_conflicts(source)] == [label], label


def test_writes_behind_imports_and_libraries_are_found() -> None:
    cases = {
        "submodule_import": ("import os.path\n", "os.remove(p)"),
        "aiofiles_variable_path": ("import aiofiles\n", 'aiofiles.open(p, "w")'),
        "gzip_open": ("import gzip\n", 'gzip.open(p, "wt")'),
        "request_method": ("import httpx\n", 'httpx.request("POST", u)'),
        "async_process": ("import asyncio\n", "await asyncio.create_subprocess_exec(p)"),
        "os_popen": ("import os\n", "os.popen(p)"),
    }
    for label, (imports, code) in cases.items():
        source = f"{imports}{HEAD}{label}(p, u):\n    {code}\n"
        assert [n for n, _ in find_label_conflicts(source)] == [label], label


def test_reading_through_a_library_is_not_called_a_write() -> None:
    for code in (
        'aiofiles.open("data/tax.txt")',
        'gzip.open("wax.gz", "rb")',
        'c.request("GET", u)',
    ):
        source = f"import aiofiles, gzip\n{HEAD}read_it(c, u):\n    {code}\n"
        assert find_label_conflicts(source) == [], code
