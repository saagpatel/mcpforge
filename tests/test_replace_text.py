import asyncio
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from click.testing import CliRunner

from mcpforge import mcp_server
from mcpforge.cli import cli
from mcpforge.models import ServerPlan, ToolDef, ValidationResult

PLAN = ServerPlan(name="X", description="x", tools=[ToolDef(name="a", description="a", params=[])])


@pytest.mark.parametrize("swap", ["file", "folder"])
@pytest.mark.parametrize("command", ["generate", "generate --multi-file", "update"])
def test_self_heal_stays_in_the_project(tmp_path: Path, command: str, swap: str) -> None:
    project, outside = tmp_path / "project", tmp_path / "outside"
    outside.mkdir()
    (outside / "server.py").write_text("private")
    name, *flags = command.split()
    args = [str(project), "change"] if name == "update" else ["x", "--output", str(project)]
    if name == "update":
        project.mkdir()
        (project / "server.py").write_text("old")

    async def validate(folder: Path, **_: object) -> ValidationResult:
        if (project / "server.py").read_text() == "fixed":
            return ValidationResult(syntax_ok=True, import_ok=True)
        swapped = project if swap == "folder" else project / "server.py"
        swapped.rename(tmp_path / "moved")
        swapped.symlink_to(outside / swapped.relative_to(project))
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

    assert [(p.name, p.read_text()) for p in outside.iterdir()] == [("server.py", "private")]
    assert result.exit_code == (swap == "folder"), result.output
    # rich breaks lines anywhere in a long path, so compare without any space.
    assert ("isnolongerthesame" in "".join(result.output.split())) == (swap == "folder")
    assert (project / "server.py").is_symlink() is False


async def test_update_over_mcp_replaces_links_and_keeps_the_mode(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("MCPFORGE_WORKSPACE", str(tmp_path))
    (tmp_path / "server.py").touch(0o640)
    (tmp_path / "test_server.py").symlink_to(tmp_path / "private")
    with (
        patch.object(mcp_server, "_get_client"),
        patch.object(mcp_server, "update_server", new=AsyncMock(return_value=("x", "y"))),
        patch.object(mcp_server, "uv_sync", new=AsyncMock(return_value="stop")),
    ):
        await mcp_server.update(".", "change")
    assert {path.name for path in tmp_path.iterdir()} == {"server.py", "test_server.py"}
    assert (tmp_path / "server.py").stat().st_mode & 0o777 == 0o640


@pytest.mark.parametrize("linked", ["server.py", "test_server.py"])
@pytest.mark.parametrize("over_mcp", [False, True])
async def test_update_does_not_read_outside(tmp_path, monkeypatch, linked, over_mcp) -> None:
    monkeypatch.setenv("MCPFORGE_WORKSPACE", str(tmp_path))
    project, client = tmp_path / "project", AsyncMock()
    project.mkdir()
    (project / "server.py").write_text("x")
    (tmp_path / "outside").write_text("made-up text")
    (project / linked).unlink(missing_ok=True)
    (project / linked).symlink_to(tmp_path / "outside")
    before = sorted(project.iterdir())
    if over_mcp:
        with (
            patch.object(mcp_server, "_get_client", return_value=client),
            pytest.raises(ValueError, match=f"{linked} leads out of the project folder"),
        ):
            await mcp_server.update("project", "change")
    else:
        with patch("mcpforge.cli._create_cli_client", return_value=client):
            args = ["update", str(project), "change", "--yes"]
            result = await asyncio.to_thread(CliRunner().invoke, cli, args)
        assert result.exit_code == 1
        assert f"{linked}leadsoutof" in "".join(result.output.split())
    assert client.mock_calls == []
    assert sorted(project.iterdir()) == before
