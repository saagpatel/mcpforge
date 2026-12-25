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
from mcpforge.models import NO_FAILED_TEST, ValidationResult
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


async def test_the_user_sees_the_output_and_the_mcp_caller_does_not(stopped: Path) -> None:
    assert await uv_sync(stopped) is None
    result = await validate(str(stopped))
    assert result["errors"] == [NO_FAILED_TEST] and result["lint_errors"]
    assert "test_output" not in result and "hunter2" not in str(result)  # the caller is a model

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
    assert result["valid"] is False and "test_output" not in result
    assert (result.get("errors") == [NO_FAILED_TEST]) is without
    assert run.exit_code == 1 and (output.split("\n")[-1].strip() in run.output) is without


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
    assert "test_output" not in result


def test_only_the_end_of_a_long_output_is_shown() -> None:
    assert ValidationResult(test_output="a" * 5000 + "end").failed_output == "a" * 3997 + "end"
    assert ValidationResult(test_output="1 passed", tests_passed=True).failed_output == ""
