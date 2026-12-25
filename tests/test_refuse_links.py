import asyncio
import os
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from click.testing import CliRunner

from mcpforge import mcp_server
from mcpforge.cli import cli
from mcpforge.models import ServerPlan, ToolDef, ValidationResult
from mcpforge.utils import folder_id, refuse_links

PLAN = ServerPlan(name="X", description="x", tools=[ToolDef(name="a", description="a", params=[])])
PLACES = {"link": Path.symlink_to, "hard link": Path.hardlink_to}


def _put(kind: str, path: Path, outside: Path) -> None:
    path.unlink(missing_ok=True)
    PLACES[kind](path, outside)


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="no named pipes here")
def test_a_pipe_is_refused_without_opening_it(tmp_path: Path) -> None:
    os.mkfifo(tmp_path / "test_server.py")
    with patch("builtins.open", side_effect=OSError), patch("os.open", side_effect=OSError):
        with pytest.raises(ValueError, match="test_server.py is a link or not a regular file"):
            refuse_links(tmp_path, folder_id(tmp_path))


@pytest.mark.parametrize("when", ["validation", "repair"])
@pytest.mark.parametrize("kind", ["link", "hard link"])
@pytest.mark.parametrize("name", ["server.py", "test_server.py"])
@pytest.mark.parametrize("command", ["generate", "generate --multi-file", "update"])
def test_self_heal_stops_at_a_link(
    tmp_path: Path, command: str, name: str, kind: str, when: str
) -> None:
    project, outside = tmp_path / "project", tmp_path / "outside"
    outside.write_text("private")
    verb, *flags = command.split()
    args = [str(project), "change"] if verb == "update" else ["x", "--output", str(project)]
    if verb == "update":
        project.mkdir()
        (project / "server.py").write_text("old")
    validated = []

    async def validate(*_: object, **__: object) -> ValidationResult:
        validated.append(True)
        if when == "validation":
            _put(kind, project / name, outside)
        return ValidationResult(errors=["broken: a line of what the link leads to"])

    async def repair(*_: object) -> str:
        _put(kind, project / name, outside)
        return "fixed"

    attempt_fix = AsyncMock(side_effect=repair)

    with (
        patch("mcpforge.cli.AnthropicClient"),
        patch("mcpforge.cli.extract_plan", new=AsyncMock(return_value=PLAN)),
        patch("mcpforge.cli.generate_server", new=AsyncMock(return_value="x")),
        patch("mcpforge.cli.generate_server_multi", new=AsyncMock(return_value={"server.py": "x"})),
        patch("mcpforge.cli.generate_tests", new=AsyncMock(return_value="y")),
        patch("mcpforge.cli.update_server", new=AsyncMock(return_value=("x", "y"))),
        patch("mcpforge.cli.uv_sync", new=AsyncMock(return_value=None)),
        patch("mcpforge.cli.validate_server", new=validate),
        patch("mcpforge.cli.attempt_fix", new=attempt_fix),
    ):
        result = CliRunner().invoke(cli, [verb, *args, *flags, "--yes"])

    assert result.exit_code == 1 and f"{name}isalink" in "".join(result.output.split())
    assert outside.read_text() == "private" and len(validated) == 1
    # Error text can quote the linked file, so it must not reach the model.
    assert attempt_fix.await_count == (when == "repair")


@pytest.mark.parametrize("over_mcp", [False, True])
@pytest.mark.parametrize("during_the_call", [False, True])
@pytest.mark.parametrize("kind", ["link", "hard link"])
@pytest.mark.parametrize(
    "name", ["server.py", "test_server.py", "server.py.bak", "test_server.py.bak"]
)
async def test_update_stops_at_a_link(
    tmp_path, monkeypatch, name, kind, during_the_call, over_mcp
) -> None:
    monkeypatch.setenv("MCPFORGE_WORKSPACE", str(tmp_path))
    # Brackets, because the terminal would take them for markup.
    project, client, outside = tmp_path / "my [dev]", AsyncMock(), tmp_path / "outside"
    project.mkdir()
    outside.write_text("made-up text")
    for file in ("server.py", "test_server.py"):
        (project / file).write_text("original")

    async def answer(**_: object) -> str:
        if during_the_call:
            _put(kind, project / name, outside)
        return '{"server_code": "new", "test_code": "new"}'

    client.generate.side_effect = answer
    if not during_the_call:
        _put(kind, project / name, outside)
    module, factory = ("mcp_server", "_get_client") if over_mcp else ("cli", "_create_cli_client")
    with patch(f"mcpforge.{module}.{factory}", return_value=client):
        if over_mcp:
            called = await asyncio.gather(
                mcp_server.update("my [dev]", "change"), return_exceptions=True
            )
            message = str(called[0])
        else:
            args = ["update", str(project), "change", "--yes"]
            message = (await asyncio.to_thread(CliRunner().invoke, cli, args)).output

    # The terminal breaks lines anywhere in a long path, so compare without any space.
    assert f"my[dev]/{name}isalink" in "".join(message.split())
    assert bool(client.mock_calls) == during_the_call
    assert "made-up text" not in str(client.mock_calls)
    assert outside.read_text() == "made-up text"
    others = {"server.py", "test_server.py"} - {name}
    assert {(project / file).read_text() for file in others} == {"original"}


@pytest.mark.parametrize("kind", ["link", "folder"])
@pytest.mark.parametrize("over_mcp", [False, True])
async def test_update_stops_if_the_project_was_replaced(
    tmp_path, monkeypatch, over_mcp, kind
) -> None:
    monkeypatch.setenv("MCPFORGE_WORKSPACE", str(tmp_path))
    project, client, outside = tmp_path / "project", AsyncMock(), tmp_path / "outside"
    for folder in (project, outside):
        folder.mkdir()
        (folder / "server.py").write_text("original")

    async def answer(**_: object) -> str:
        project.rename(tmp_path / "away")
        project.symlink_to(outside) if kind == "link" else outside.rename(project)
        return '{"server_code": "new", "test_code": "new"}'

    client.generate.side_effect = answer
    module, factory = ("mcp_server", "_get_client") if over_mcp else ("cli", "_create_cli_client")
    with patch(f"mcpforge.{module}.{factory}", return_value=client):
        if over_mcp:
            with pytest.raises(ValueError, match="replaced by another folder"):
                await mcp_server.update("project", "change")
        else:
            args = ["update", str(project), "change", "--yes"]
            result = await asyncio.to_thread(CliRunner().invoke, cli, args)
            assert result.exit_code == 1
            assert "replacedbyanotherfolder" in "".join(result.output.split())
    assert sorted(p.name for p in project.iterdir()) == ["server.py"]
    assert (project / "server.py").read_text() == "original"
