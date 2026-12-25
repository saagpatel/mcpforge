"""Self-heal sends the model provider only what a repair needs."""

import asyncio
import json
import subprocess
import sys
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from click.testing import CliRunner

from mcpforge.cli import cli
from mcpforge.models import ServerPlan, ToolDef
from mcpforge.repair import IMPORT_CHECK, split_import_report
from mcpforge.validator import check_import, validate_server

NOISY = """import atexit
import logging
import sys

logging.basicConfig(level="INFO")
logging.info("connecting with LogPass1")
print("PrintPass1")
print("StderrPass1", file=sys.stderr)
atexit.register(print, "ExitPass1", file=sys.stderr)
try:
    raise ValueError("HandledPass1")
except ValueError:
    logging.exception("ignored")


def connect(password):
    raise RuntimeError(f"cannot log in with {password}")


mcp = connect("Msg" + "Pass1")
"""
PRINTED = ("LogPass1", "StderrPass1", "ExitPass1", "HandledPass1")


@pytest.fixture
def in_this_python(tmp_path):
    """Run the import check in this Python: no sandbox, no installation, no environment."""
    start = asyncio.create_subprocess_exec

    async def run(*command, **options):
        return await start(sys.executable, *command[command.index("-c") :], **options)

    with (
        patch("mcpforge.validator.asyncio.create_subprocess_exec", new=run),
        patch("mcpforge.validator.project_environment", lambda folder: Path(sys.prefix)),
    ):
        yield tmp_path


async def test_a_failed_import_is_split_for_the_user_and_the_model(in_this_python):
    (in_this_python / "server.py").write_text(NOISY)
    result = await validate_server(in_this_python)
    seen, sent = "\n".join(result.errors), "\n".join(result.repair_errors)
    assert all(text in seen for text in (*PRINTED, "Traceback", "RuntimeError", "MsgPass1"))
    assert "mcpforge-import-error" not in seen
    # The message of the exception stays, with whatever the code put into it.
    assert "RuntimeError: cannot log in with MsgPass1" in sent
    assert 'server.py, line 20, in <module>: mcp = connect("Msg" + "Pass1")' in sent
    assert "server.py, line 17, in connect: raise RuntimeError(" in sent
    assert not any(text in sent for text in (*PRINTED, "PrintPass1", "Traceback"))
    assert str(in_this_python) not in sent


@pytest.mark.parametrize(
    ("code", "report"),
    [
        (
            "import missing_module\nmcp = 1\n",
            "ModuleNotFoundError: No module named 'missing_module'",
        ),
        ("import json\nmcp = json.loads('{')\n", "JSONDecodeError: Expecting property name"),
        ("raise SystemExit('SK_TOKEN is not set')\n", "SystemExit: SK_TOKEN is not set"),
        ("import os\nmcp = open(os.path.abspath('data.txt'))\n", "directory: 'data.txt'"),
        ("import os\nopen(os.path.expanduser('~/no-such-file'))\n", "directory: '~/no-such-file'"),
        ("class E(Exception):\n    def __str__(self):\n        1 / 0\nraise E\n", "E: \n"),
        ("raise ValueError('two\\nlines')\n", "ValueError: two\nlines\n"),
    ],
)
async def test_the_report_names_the_exception(in_this_python, code, report):
    (in_this_python / "server.py").write_text(code)
    ok, stderr = await check_import(in_this_python, Path(sys.prefix))
    _, sent = split_import_report(stderr)
    assert not ok
    assert report in sent + "\n"
    # Frames inside json or importlib are left out.
    assert sent.count("line ") == sent.count("  server.py, line ") + ("Expecting" in sent)


async def test_an_exit_without_an_exception_sends_no_output(in_this_python):
    code = "import os\nos.write(2, b'E501: LogPass1 (line 1)')\nos._exit(3)\n"
    (in_this_python / "server.py").write_text(code)
    result = await validate_server(in_this_python)
    assert "LogPass1" in result.errors[-1]
    assert "LogPass1" not in "".join(result.repair_errors)
    assert "without a Python exception" in result.repair_errors[-1]


def test_a_server_that_imports_reports_nothing(tmp_path):
    (tmp_path / "server.py").write_text("import sys\nmcp = sys.argv\nassert mcp == ['-c']\n")
    command = [sys.executable, "-c", IMPORT_CHECK]
    done = subprocess.run(command, cwd=tmp_path, capture_output=True, text=True, check=True)
    assert (done.stdout, done.stderr) == ("", "")


async def test_ruff_output_that_is_no_problem_in_server_py_stays_here(in_this_python):
    (in_this_python / "server.py").write_text("import json\nmcp = undefined\n")
    (in_this_python / "pyproject.toml").write_text("[tool.ruff]\nLintPass1 = 1\n")
    result = await validate_server(in_this_python, skip_execution=True)
    assert "LintPass1" in "".join(result.errors)
    assert result.repair_errors == []
    (in_this_python / "pyproject.toml").unlink()
    result = await validate_server(in_this_python, skip_execution=True)
    assert result.repair_errors == result.errors
    assert any(error.startswith("F821: Undefined name") for error in result.repair_errors)


@pytest.mark.parametrize("command", ["generate", "generate --multi-file", "update"])
def test_the_request_to_the_provider(in_this_python, command):
    """From the command line to the provider's client, with every other step for real."""
    project = in_this_python / "project"
    client = AsyncMock()
    client.generate.return_value = "mcp = 1"
    tools = [ToolDef(name="a", description="a", params=[])]
    plan = ServerPlan(name="X", description="x", tools=tools)
    verb, *flags = command.split()
    args = [str(project), "change"] if verb == "update" else ["x", "--output", str(project)]
    if verb == "update":
        project.mkdir()
        (project / "server.py").write_text("old")
    with (
        patch("mcpforge.cli._create_cli_client", return_value=client),
        patch("mcpforge.cli.extract_plan", new=AsyncMock(return_value=plan)),
        patch("mcpforge.cli.generate_server", new=AsyncMock(return_value=NOISY)),
        patch(
            "mcpforge.cli.generate_server_multi", new=AsyncMock(return_value={"server.py": NOISY})
        ),
        patch("mcpforge.cli.generate_tests", new=AsyncMock(return_value="")),
        patch("mcpforge.cli.update_server", new=AsyncMock(return_value=(NOISY, ""))),
        patch("mcpforge.cli.uv_sync", new=AsyncMock(return_value=None)),
    ):
        CliRunner().invoke(cli, [verb, *args, *flags, "--yes"])
    first = client.generate.await_args_list[0].kwargs["user_message"]
    errors = first.split("<error_output>")[1].split("</error_output>")[0]
    assert "RuntimeError: cannot log in with MsgPass1" in errors
    assert not any(text in errors for text in (*PRINTED, "PrintPass1", str(project)))
    assert json.dumps(str(project)) not in first
