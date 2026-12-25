"""What a test run that stops early printed: the user sees it, the model provider does not."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from click.testing import CliRunner
from rich.console import Console

from mcpforge.cli import _display_results, cli
from mcpforge.mcp_server import validate
from mcpforge.models import NO_TEST_RESULT, ServerPlan, ValidationResult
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
    assert result["errors"][-1] == NO_TEST_RESULT and result["lint_errors"]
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
    assert "F401" in request and NO_TEST_RESULT in request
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


def _result(answer: dict) -> ValidationResult:
    return ValidationResult(errors=answer["errors"], test_output=answer["test_output"])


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
    assert (result["valid"], result["errors"]) == (False, [NO_TEST_RESULT])
    assert result["test_output"] == OUTPUT


def test_only_the_end_of_a_long_output_is_shown() -> None:
    assert ValidationResult(test_output="a" * 5000 + "end").failed_output == "a" * 3997 + "end"
    assert ValidationResult(test_output="1 passed", tests_passed=True).failed_output == ""
