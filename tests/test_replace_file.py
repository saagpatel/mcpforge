import asyncio
import os
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from click.testing import CliRunner

from mcpforge import mcp_server
from mcpforge.cli import cli
from mcpforge.models import ServerPlan, ToolDef, ValidationResult

PLAN = ServerPlan(name="X", description="x", tools=[ToolDef(name="a", description="a", params=[])])


@pytest.mark.parametrize("command", ["generate", "generate --multi-file", "update"])
def test_self_heal_stays_in_the_project(tmp_path: Path, command: str) -> None:
    project, outside = tmp_path / "project", tmp_path / "outside"
    outside.write_text("private")
    name, *flags = command.split()
    args = [str(project), "change"] if name == "update" else ["x", "--output", str(project)]
    if name == "update":
        project.mkdir()
        (project / "server.py").write_text("old")

    async def validate(folder: Path, **_: object) -> ValidationResult:
        if (project / "server.py").read_text() == "fixed":
            return ValidationResult(syntax_ok=True, import_ok=True)
        (project / "server.py").unlink()
        (project / "server.py").symlink_to(outside)
        return ValidationResult(errors=["broken"])

    with (
        patch("mcpforge.cli.AnthropicClient"),
        patch("mcpforge.cli.extract_plan", new=AsyncMock(return_value=PLAN)),
        patch("mcpforge.cli.generate_server", new=AsyncMock(return_value="x")),
        patch("mcpforge.cli.generate_server_multi", new=AsyncMock(return_value={"server.py": "x"})),
        patch("mcpforge.cli.generate_tests", new=AsyncMock(return_value="y")),
        patch("mcpforge.cli.update_server", new=AsyncMock(return_value=("x", "y"))),
        patch("mcpforge.cli.uv_sync", new=AsyncMock(return_value=None)),
        patch("mcpforge.cli.validate_server", new=validate),
        patch("mcpforge.cli.attempt_fix", new=AsyncMock(return_value="fixed")),
    ):
        result = CliRunner().invoke(cli, [name, *args, *flags, "--yes"])

    assert result.exit_code == 0, result.output
    assert outside.read_text() == "private"
    assert (project / "server.py").is_symlink() is False


@pytest.mark.parametrize("over_mcp", [False, True])
@pytest.mark.parametrize("name", ["server.py", "test_server.py"])
@pytest.mark.parametrize(
    "case",
    ["link", "dangling link", "pipe", "link meanwhile", "dangling link meanwhile"]
    + ["edit meanwhile", "line ends meanwhile", "nothing"],
)
async def test_update_writes_only_over_what_the_model_saw(
    tmp_path, monkeypatch, name, over_mcp, case
) -> None:
    monkeypatch.setenv("MCPFORGE_WORKSPACE", str(tmp_path))
    project, client, outside = tmp_path / "project", AsyncMock(), tmp_path / "outside"
    project.mkdir()
    outside.write_text("made-up text")
    files = [project / "server.py", project / "test_server.py"]
    for file in files:
        file.write_bytes(b"original\n")
        file.chmod(0o640)
        Path(f"{file}.bak").symlink_to(outside)

    def change() -> None:
        if case.startswith("edit"):
            (project / name).write_text("my edit")
        elif case.startswith("line ends"):
            (project / name).write_bytes(b"original\r\n")
        elif case != "nothing":
            (project / name).unlink()
            if case == "pipe":
                os.mkfifo(project / name)
            else:
                (project / name).symlink_to(tmp_path / "missing" if "dangling" in case else outside)

    async def answer(**_: object) -> str:
        if "meanwhile" in case:
            change()
        return '{"server_code": "new", "test_code": "new"}'

    client.generate.side_effect = answer
    if "meanwhile" not in case:
        change()
    module, factory = ("mcp_server", "_get_client") if over_mcp else ("cli", "_create_cli_client")
    with (
        patch(f"mcpforge.{module}.{factory}", return_value=client),
        patch(f"mcpforge.{module}.uv_sync", new=AsyncMock(return_value="stop")),
    ):
        if over_mcp:
            called = await asyncio.gather(
                mcp_server.update("project", "change"), return_exceptions=True
            )
            message = str(called[0])
        else:
            args = ["update", str(project), "change", "--yes"]
            message = (await asyncio.to_thread(CliRunner().invoke, cli, args)).output

    assert outside.read_text() == "made-up text"
    assert "made-up text" not in str(client.mock_calls)
    assert bool(client.mock_calls) == (case == "nothing" or "meanwhile" in case)
    if case == "nothing":
        assert [file.read_text() for file in files] == ["new", "new"]
        assert {file.stat().st_mode & 0o777 for file in files} == {0o640}
        if not over_mcp:
            backups = [Path(f"{file}.bak") for file in files]
            assert [file.read_bytes() for file in backups] == [b"original\n"] * 2
            assert not any(file.is_symlink() for file in backups)
        return
    # Nothing was written: neither the two files nor a backup.
    assert all(Path(f"{file}.bak").is_symlink() for file in files)
    assert next(file for file in files if file.name != name).read_bytes() == b"original\n"
    if case.startswith(("edit", "line ends")):
        assert (project / name).read_bytes() in (b"my edit", b"original\r\n")
    else:
        assert not (project / name).is_file() or (project / name).is_symlink()
    assert not list(project.glob(".*"))
    # The terminal breaks lines anywhere in a long path, so compare without any space.
    expected = f"{name}isalink" if "link" in case else "Nothingwaswritten"
    if case == "pipe":
        expected = f"{name}isnotaregularfile"
    assert expected in "".join(message.split())
