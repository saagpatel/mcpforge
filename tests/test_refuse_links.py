import asyncio
import os
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from click.testing import CliRunner

from mcpforge import mcp_server
from mcpforge.cli import cli
from mcpforge.models import ServerPlan, ToolDef, ValidationResult
from mcpforge.utils import refuse_links
from mcpforge.writer import check_output_dir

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
            refuse_links(tmp_path)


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
    "name",
    [
        "server.py",
        "test_server.py",
        "server.py.bak",
        "test_server.py.bak",
        "pyproject.toml",
        "uv.lock",
    ],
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
    path = "".join(str(Path("my [dev]") / name).split())
    assert f"{path}isalink" in "".join(message.split())
    assert bool(client.mock_calls) == during_the_call
    assert "made-up text" not in str(client.mock_calls)
    assert outside.read_text() == "made-up text"
    others = {"server.py", "test_server.py"} - {name}
    assert {(project / file).read_text() for file in others} == {"original"}


@pytest.mark.parametrize("kind", ["link", "hard link"])
@pytest.mark.parametrize(
    "name",
    ["server.py", "test_server.py", "pyproject.toml", "uv.lock", ".env.example", "SERVER.PY"],
)
def test_a_forced_write_stops_at_a_link(tmp_path: Path, name: str, kind: str) -> None:
    """Close relatives of the first fault: any file that generate or uv then writes."""
    project, outside = tmp_path / "project", tmp_path / "outside"
    project.mkdir()
    outside.write_text("made-up text")
    PLACES[kind](project / name, outside)
    if not (project / name.lower()).exists():
        pytest.skip("this disk tells upper and lower case apart")
    with pytest.raises(ValueError, match="is a link or not a regular file"):
        check_output_dir(PLAN, project, force=True)
    assert outside.read_text() == "made-up text"


@pytest.mark.parametrize(
    "language,folder,extra", [("python", "tools", ["tools/crud.py"]), ("typescript", "src", [])]
)
def test_a_forced_write_stops_at_a_linked_folder(
    tmp_path: Path, language: str, folder: str, extra: list[str]
) -> None:
    project, outside = tmp_path / "project", tmp_path / "outside"
    project.mkdir()
    outside.mkdir()
    (project / folder).symlink_to(outside)
    with pytest.raises(ValueError, match="is a link or not a regular file"):
        check_output_dir(PLAN, project, force=True, language=language, extra=extra)


@pytest.mark.parametrize("name", ["pyproject.toml", "uv.lock"])
def test_a_link_in_a_project_above_is_refused(tmp_path: Path, name: str) -> None:
    server, outside = tmp_path / "workspace" / "member", tmp_path / "outside"
    server.mkdir(parents=True)
    outside.write_text("made-up text")
    (tmp_path / "workspace" / "pyproject.toml").write_text("[tool.uv.workspace]")
    (tmp_path / "workspace" / name).unlink(missing_ok=True)
    (tmp_path / "workspace" / name).symlink_to(outside)
    with pytest.raises(ValueError, match="is a link or not a regular file"):
        refuse_links(server)


@pytest.mark.parametrize("over_mcp", [False, True])
async def test_update_reads_nothing_before_it_refuses_a_link(
    tmp_path, monkeypatch, over_mcp
) -> None:
    monkeypatch.setenv("MCPFORGE_WORKSPACE", str(tmp_path))
    project, outside = tmp_path / "project", tmp_path / "outside"
    project.mkdir()
    outside.write_text("made-up text")
    (project / "server.py").write_text("original")
    (project / "pyproject.toml").symlink_to(outside)
    module = "mcp_server" if over_mcp else "cli"
    with patch(f"mcpforge.{module}.refuse_fastmcp3") as read:
        if over_mcp:
            await asyncio.gather(mcp_server.update("project", "change"), return_exceptions=True)
        else:
            args = ["update", str(project), "change", "--yes"]
            await asyncio.to_thread(CliRunner().invoke, cli, args)
    assert read.call_count == 0


@pytest.mark.parametrize("name", ["pyproject.toml", "uv.lock"])
def test_a_forced_write_stops_at_a_link_in_a_project_above(tmp_path: Path, name: str) -> None:
    server, outside = tmp_path / "workspace" / "member", tmp_path / "outside"
    server.mkdir(parents=True)
    outside.write_text("made-up text")
    (tmp_path / "workspace" / "pyproject.toml").write_text("[tool.uv.workspace]")
    (tmp_path / "workspace" / name).unlink(missing_ok=True)
    (tmp_path / "workspace" / name).symlink_to(outside)
    with pytest.raises(ValueError, match="is a link or not a regular file"):
        check_output_dir(PLAN, server, force=True)


@pytest.mark.parametrize("where", ["project", "above"])
@pytest.mark.parametrize("check", ["update", "generate"])
def test_a_linked_environment_is_refused(
    tmp_path: Path, monkeypatch, check: str, where: str
) -> None:
    monkeypatch.delenv("UV_PROJECT_ENVIRONMENT", raising=False)
    server, shared = tmp_path / "workspace" / "member", tmp_path / "shared"
    server.mkdir(parents=True)
    shared.mkdir()
    (tmp_path / "workspace" / "pyproject.toml").write_text("[tool.uv.workspace]")
    folder = server if where == "project" else server.parent
    (folder / ".venv").symlink_to(shared)
    run = (
        (lambda: refuse_links(server))
        if check == "update"
        else (lambda: check_output_dir(PLAN, server, force=True))
    )
    with pytest.raises(ValueError, match="UV_PROJECT_ENVIRONMENT"):
        run()
    monkeypatch.setenv("UV_PROJECT_ENVIRONMENT", str(shared))
    run()  # uv then leaves .venv alone


@pytest.mark.parametrize("setting", [None, ".venv", "./.venv", "envs/shared"])
def test_a_linked_environment_named_from_the_project_is_refused(
    tmp_path: Path, monkeypatch, setting: str | None
) -> None:
    monkeypatch.delenv("UV_PROJECT_ENVIRONMENT", raising=False)
    if setting:
        monkeypatch.setenv("UV_PROJECT_ENVIRONMENT", setting)
    server, shared = tmp_path / "server", tmp_path / "shared"
    linked = server / (setting or ".venv")
    linked.parent.mkdir(parents=True, exist_ok=True)
    shared.mkdir()
    linked.symlink_to(shared)
    with pytest.raises(ValueError, match="UV_PROJECT_ENVIRONMENT"):
        refuse_links(server)


def test_an_environment_file_naming_another_folder_is_refused(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("UV_PROJECT_ENVIRONMENT", raising=False)
    (tmp_path / ".venv").write_text(str(tmp_path / "elsewhere"))
    with pytest.raises(ValueError, match="UV_PROJECT_ENVIRONMENT"):
        refuse_links(tmp_path)


@pytest.mark.parametrize("where", ["project", "above"])
def test_a_linked_uv_settings_file_is_refused(tmp_path: Path, where: str) -> None:
    server = tmp_path / "server"
    server.mkdir()
    (tmp_path / "private.toml").write_text("made-up")
    folder = server if where == "project" else tmp_path
    (folder / "uv.toml").symlink_to(tmp_path / "private.toml")
    with pytest.raises(ValueError, match="uv.toml"):
        refuse_links(server)
    with pytest.raises(ValueError, match="uv.toml"):
        check_output_dir(PLAN, server, force=True)
