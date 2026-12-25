"""What a test run that stops early printed: the user sees it, the model provider does not."""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from unittest.mock import AsyncMock, patch

import click
import pytest
from click.testing import CliRunner
from rich.console import Console
from rich.panel import Panel
from rich.text import Text

import mcpforge.cli as cli_module
from mcpforge.cli import _display_results, cli
from mcpforge.mcp_server import validate
from mcpforge.models import NO_FAILED_TEST, ServerPlan, ToolDef, ValidationResult
from mcpforge.terminal import Terminal
from mcpforge.validator import uv_sync
from mcpforge.validator_ts import run_tests_ts

OUTPUT = "ERROR test_server.py - RuntimeError: login failed for [/tools/x], password hunter2"


@pytest.fixture
def stopped(tmp_path: Path, monkeypatch) -> Path:
    """A server with a lint error, whose tests stop while pytest collects them."""
    monkeypatch.delenv("UV_PROJECT_ENVIRONMENT", raising=False)
    monkeypatch.setenv("MCPFORGE_WORKSPACE", str(tmp_path))
    project = '[project]\nname = "x"\nversion = "0"\nrequires-python = ">=3.12"\n'
    (tmp_path / "pyproject.toml").write_text(project)
    (tmp_path / "server.py").write_text("import os\n\nmcp = 1\n")
    (tmp_path / "test_server.py").write_text("")
    (tmp_path / "ruff.toml").write_text('lint.select = ["F401"]\n')
    monkeypatch.setattr("mcpforge.validator.check_import", AsyncMock(return_value=(True, "")))
    run_tests = AsyncMock(return_value=(False, 0, 0, OUTPUT))
    monkeypatch.setattr("mcpforge.validator.run_tests", run_tests)
    return tmp_path


async def test_the_caller_sees_the_output(stopped: Path) -> None:
    assert await uv_sync(stopped) is None
    result = await validate(str(stopped))
    assert result["errors"][-1] == NO_FAILED_TEST and result["lint_errors"]
    assert result["test_output"] == OUTPUT

    for option in (["--json"], []):
        console = Console(width=500, record=True)
        with patch("mcpforge.cli.console", console):
            command = ["validate", str(stopped), *option]
            run = await asyncio.to_thread(CliRunner().invoke, cli, command)
        assert run.exit_code == 1
        if option:
            assert json.loads(run.output)["test_output"] == OUTPUT
        else:
            assert OUTPUT in console.export_text()


def test_self_heal_does_not_send_the_output(stopped: Path) -> None:
    client = AsyncMock()
    client.generate.return_value = "import os\n\nmcp = 2\n"
    console = Console(width=500, record=True)
    files = AsyncMock(return_value=("import os\n\nmcp = 1\n", ""))
    with (
        patch("mcpforge.cli.console", console),
        patch("mcpforge.cli._create_cli_client", return_value=client),
        patch("mcpforge.cli.update_server", new=files),
    ):
        CliRunner().invoke(cli, ["update", str(stopped), "change it", "--yes"])

    request = str(client.generate.call_args)
    assert "F401" in request and NO_FAILED_TEST in request
    assert "hunter2" not in request
    assert OUTPUT in console.export_text()


async def test_the_terminal_gets_no_control_characters(stopped: Path, monkeypatch) -> None:
    raw = "a\tb\r\n\x1b]0;title\x07\x9b2J\rend"
    monkeypatch.setattr("mcpforge.validator.run_tests", AsyncMock(return_value=(False, 0, 0, raw)))
    monkeypatch.setattr("mcpforge.validator.check_security", lambda code: ["WARNING: \x1b[2J"])
    assert await uv_sync(stopped) is None
    result = await validate(str(stopped))
    assert result["test_output"] == raw

    console = Console(width=500, record=True)
    with patch("mcpforge.cli.console", console):
        await asyncio.to_thread(CliRunner().invoke, cli, ["validate", str(stopped)])
        plan = ServerPlan(name="x", description="", tools=[])
        _display_results(plan, _result(result), stopped, False)
    shown = console.export_text()
    for text in (r"\x1b]0;title\x07\x9b2J\rend", r"WARNING: \x1b[2J"):
        assert shown.count(text) == 2
    assert not set(shown) & {"\x1b", "\x07", "\x9b", "\r"}


@pytest.mark.parametrize(
    ("module", "function", "status", "output"),
    [
        ("validator", "run_tests", 1, "=== 2 passed, 1 error in 0.1s ==="),
        ("validator", "run_tests", 5, "=== no tests ran in 0.1s ==="),
        ("validator", "run_tests", 5, "=== 2 skipped in 0.1s ==="),
        ("validator_ts", "run_tests_ts", 1, "      Tests  2 skipped (2)\n Unhandled error"),
        ("validator_ts", "run_tests_ts", 1, "      Tests  1 passed | 1 todo (2)\n Unhandled error"),
        ("validator_ts", "run_tests_ts", 1, "      Tests  1 failed | 1 passed (2)"),
    ],
)
async def test_a_run_that_fails_without_a_failed_test(
    tmp_path: Path, monkeypatch, module: str, function: str, status: int, output: str
) -> None:
    monkeypatch.setenv("MCPFORGE_WORKSPACE", str(tmp_path))
    (tmp_path / "pyproject.toml").write_text("")
    typescript = module == "validator_ts"
    server = tmp_path / ("src/server.ts" if typescript else "server.py")
    server.parent.mkdir(exist_ok=True)
    server.write_text("mcp = 1\n")
    step = "check_types" if typescript else "check_import"
    monkeypatch.setattr(f"mcpforge.{module}.{step}", AsyncMock(return_value=(True, [])))
    monkeypatch.setattr("mcpforge.validator_ts.npm_install", AsyncMock(return_value=None))
    monkeypatch.setattr("mcpforge.cli.sync_project", AsyncMock(return_value=None))
    monkeypatch.setattr("mcpforge.validator.project_environment", lambda folder: tmp_path)
    process = AsyncMock(returncode=status)
    process.communicate.return_value = (output.encode(), b"")
    with patch("asyncio.create_subprocess_exec", return_value=process):
        result = await validate(str(tmp_path))
        run = await asyncio.to_thread(CliRunner().invoke, cli, ["validate", str(tmp_path)])
    without = "failed" not in output
    assert result["valid"] is False and result["test_output"] == output
    assert (NO_FAILED_TEST in result["errors"]) is without
    assert run.exit_code == 1 and (output.split("\n")[-1].strip() in run.output) is without


def _result(answer: dict) -> ValidationResult:
    return ValidationResult(errors=answer["errors"], test_output=answer["test_output"])


BAD = "\x1b]0;title\x07 \x9b2J [/x]"
SHOWN = r"\x1b]0;title\x07 \x9b2J [/x]"


@pytest.mark.skipif(sys.platform == "win32", reason="no such folder names there")
@pytest.mark.parametrize(
    "command",
    ["validate", "validate missing", "update", "generate", "inspect", "list", "init", "doctor"],
)
def test_no_command_prints_control_characters(tmp_path: Path, monkeypatch, command: str) -> None:
    """Folder, plan, request and the message of a failed installation all hold some."""
    folder = tmp_path / BAD.replace("/", "|")
    folder.mkdir()
    monkeypatch.setenv("COLUMNS", "1000")
    name, *rest = command.split()
    typescript = name == "generate"
    if not rest and not typescript:
        (folder / "server.py").write_text("mcp = 1\n")
        servers = {"mcpServers": {BAD: {"command": "x"}}}
        (folder / "config.json").write_text(json.dumps(servers))
        (folder / "pyproject.toml").write_text(f"[project]\nname = {json.dumps(BAD)}\n")
    arguments = {
        "validate": [str(folder)],
        "update": [str(folder), BAD, "--yes"],
        "generate": ["x", "--language", "typescript", "--yes", "--output", str(folder)],
        "inspect": [str(folder)],
        "list": [str(tmp_path), "--recursive"],
        "init": [BAD, "--output", str(folder / "new")],
        "doctor": ["--path", str(folder)],
    }[name]
    plan = ServerPlan(
        name=BAD, slug="x", description="", tools=[ToolDef(name=BAD, description="", params=[])]
    )
    process = AsyncMock(returncode=1)
    process.communicate.return_value = (b"", BAD.encode())
    with (
        patch("asyncio.create_subprocess_exec", return_value=process),
        patch("mcpforge.cli._create_cli_client", return_value=AsyncMock()),
        patch("mcpforge.cli.extract_plan", new=AsyncMock(return_value=plan)),
        patch("mcpforge.cli.generate_server_ts", new=AsyncMock(return_value="")),
        patch("mcpforge.cli.generate_tests_ts", new=AsyncMock(return_value="")),
        patch("mcpforge.cli.update_server", new=AsyncMock(return_value=("mcp = 1\n", ""))),
    ):
        run = CliRunner().invoke(cli, [name, *arguments])
    assert run.exception is None or isinstance(run.exception, SystemExit), run.exception
    printed = run.stdout + run.stderr
    assert not set(printed) & {"\x1b", "\x07", "\x9b"}
    if name != "doctor":  # it prints no text from outside
        assert SHOWN.replace("/", "|") in printed or SHOWN in printed
    if name in ("validate", "update") and not rest:
        assert SHOWN in run.stderr  # the warning about uv sync


def test_what_goes_around_the_helper_is_caught(monkeypatch) -> None:
    console = cli_module.console
    assert type(console) is Terminal
    with console.capture() as captured:
        console.print(Panel(Text(BAD)), BAD.replace("[/x]", ""), markup=False)
    assert not set(captured.get()) & {"\x1b", "\x07", "\x9b"}

    @click.command("broken")
    def broken() -> None:
        raise click.ClickException(BAD)

    monkeypatch.setitem(cli.commands, "broken", broken)
    run = CliRunner().invoke(cli, ["broken"])
    assert SHOWN in run.stderr and "\x1b" not in run.stderr
    run = CliRunner().invoke(cli, ["validate", "x", BAD])
    assert SHOWN in run.stderr and "\x1b" not in run.stderr


async def test_a_silent_vitest_is_no_success(tmp_path: Path, monkeypatch) -> None:
    process = AsyncMock(returncode=3)
    process.communicate.return_value = (b"", b"")
    with patch("asyncio.create_subprocess_exec", return_value=process):
        outcome = await run_tests_ts(tmp_path)
    assert outcome == (False, 0, 0, "Vitest exited with status 3")
    assert not ValidationResult(test_output=outcome[3]).tests_ok


async def test_vitest_that_stops_early_is_reported(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("MCPFORGE_WORKSPACE", str(tmp_path))
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "server.ts").touch()
    with (
        patch("mcpforge.validator_ts.npm_install", new=AsyncMock(return_value=None)),
        patch("mcpforge.validator_ts.check_types", new=AsyncMock(return_value=(True, []))),
        patch(
            "mcpforge.validator_ts.run_tests_ts", new=AsyncMock(return_value=(False, 0, 0, OUTPUT))
        ),
    ):
        result = await validate(str(tmp_path))
    assert (result["valid"], result["errors"]) == (False, [NO_FAILED_TEST])
    assert result["test_output"] == OUTPUT


def test_only_the_end_of_a_long_output_is_shown() -> None:
    assert ValidationResult(test_output="a" * 5000 + "end").failed_output == "a" * 3997 + "end"
    assert ValidationResult(test_output="1 passed", tests_passed=True).failed_output == ""
