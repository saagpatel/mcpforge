"""What a test run that stops early printed: the user sees it, the model provider does not."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from click.testing import CliRunner
from rich.console import Console

from mcpforge.cli import cli
from mcpforge.mcp_server import validate
from mcpforge.models import TESTS_STOPPED, ValidationResult
from mcpforge.validator import uv_sync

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
    monkeypatch.setattr("mcpforge.validator.check_import", AsyncMock(return_value=(True, "")))
    run_tests = AsyncMock(return_value=(False, 0, 0, OUTPUT))
    monkeypatch.setattr("mcpforge.validator.run_tests", run_tests)
    return tmp_path


async def test_the_caller_sees_the_output(stopped: Path) -> None:
    assert await uv_sync(stopped) is None
    result = await validate(str(stopped))
    assert result["errors"][-1] == TESTS_STOPPED and result["lint_errors"]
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
    assert "F401" in request and TESTS_STOPPED in request
    assert "hunter2" not in request
    assert OUTPUT in console.export_text()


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
    assert (result["valid"], result["errors"]) == (False, [TESTS_STOPPED])
    assert result["test_output"] == OUTPUT


def test_only_the_end_of_a_long_output_is_shown() -> None:
    assert ValidationResult(test_output="a" * 5000 + "end").failed_output == "a" * 3997 + "end"
    assert ValidationResult(test_output="1 passed", tests_passed=True).failed_output == ""
