"""Text from outside is shown as it is, whatever command prints it."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from unittest.mock import AsyncMock, patch

import click
import pytest
from click.testing import CliRunner
from rich.panel import Panel
from rich.text import Text

import mcpforge.cli as cli_module
from mcpforge.cli import _display_results, cli
from mcpforge.models import ServerPlan, ToolDef, ValidationNotRunResult, ValidationResult
from mcpforge.terminal import Terminal
from tests.fake_process import FakeProcess, started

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
    runs = [FakeProcess(stderr=BAD.encode(), returncode=1) for _ in range(5)]
    with (
        patch("mcpforge.sandbox.Popen", side_effect=started(*runs)),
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
    run = CliRunner().invoke(cli, ["--no-such\x1b]0;t\x07"])
    assert "\\x1b]0;t\\x07" in run.stderr and "\x1b" not in run.stderr


@pytest.mark.parametrize("kind", [ValidationResult, ValidationNotRunResult])
def test_messages_with_brackets_are_shown_as_they_are(tmp_path, kind) -> None:
    message = 'RuntimeError("no match for [/tools/x] in [dev]")'
    (tmp_path / "server.py").touch()
    console = Terminal(width=500, record=True)
    result = kind(errors=[message])
    with (
        patch("mcpforge.cli.console", console),
        patch("mcpforge.cli.uv_sync", new=AsyncMock(return_value=None)),
        patch("mcpforge.cli.validate_server", new=AsyncMock(return_value=result)),
    ):
        _display_results(ServerPlan(name="x", description="", tools=[]), result, tmp_path, False)
        assert message in console.export_text()
        run = CliRunner().invoke(cli, ["validate", str(tmp_path)])
        assert run.exit_code == 1 and isinstance(run.exception, SystemExit)
        assert message in console.export_text()
        CliRunner().invoke(cli, ["validate", str(tmp_path / "my[dev]server")])
        assert "my[dev]server" in console.export_text()
