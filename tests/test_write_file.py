import asyncio
import json
import os
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from click.testing import CliRunner

from mcpforge import mcp_server
from mcpforge.cli import cli
from mcpforge.models import ServerPlan, ToolDef, ValidationResult
from mcpforge.updater import read_project
from mcpforge.utils import write_file

PLAN = ServerPlan(name="X", description="x", tools=[ToolDef(name="a", description="a", params=[])])


def _protect(monkeypatch, file: Path) -> None:
    """Write-protected also for root, who may write everywhere."""
    real = os.access
    monkeypatch.setattr(os, "access", lambda path, mode: Path(path) != file and real(path, mode))


@pytest.mark.parametrize("hard", [False, True])
@pytest.mark.parametrize("command", ["generate", "generate --multi-file", "update"])
def test_self_heal_stays_in_the_project(tmp_path: Path, command: str, hard: bool) -> None:
    project, outside = tmp_path / "project", tmp_path / "outside"
    outside.write_text("private")
    name, *flags = command.split()
    args = [str(project), "change"] if name == "update" else ["x", "--output", str(project)]
    if name == "update":
        project.mkdir()
        (project / "server.py").write_text("old")

    async def validate(folder: Path, **_: object) -> ValidationResult:
        (project / "server.py").unlink()
        if hard:
            os.link(outside, project / "server.py")
        else:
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

    assert result.exit_code == 1
    expected = "server.pyisafilewithasecondname" if hard else "server.pyisalink"
    assert expected in "".join(result.output.split())
    assert outside.read_text() == "private"


@pytest.mark.parametrize("over_mcp", [False, True])
@pytest.mark.parametrize("name", ["server.py", "test_server.py"])
@pytest.mark.parametrize(
    "case",
    ["link", "dangling link", "hard", "pipe", "protected", "not text"]
    + ["backup link", "backup hard link", "backup folder"]
    + ["link meanwhile", "dangling link meanwhile", "hard meanwhile", "gone meanwhile"]
    + ["edit meanwhile", "line ends meanwhile", "nothing"],
)
async def test_update_writes_only_over_what_the_model_saw(
    tmp_path, monkeypatch, name, over_mcp, case
) -> None:
    monkeypatch.setenv("MCPFORGE_WORKSPACE", str(tmp_path))
    # Brackets, because the terminal would take them for markup.
    project, client, outside = tmp_path / "my [dev]", AsyncMock(), tmp_path / "outside"
    project.mkdir()
    outside.write_text("made-up text")
    files = [project / "server.py", project / "test_server.py"]
    for file in files:
        file.write_bytes(b"original\r\n")
        file.chmod(0o640)

    def change() -> None:
        if case == "protected":
            _protect(monkeypatch, project / name)
        elif case == "not text":
            (project / name).write_bytes(b"original\xe9")
        elif case == "backup link":
            (project / f"{name}.bak").symlink_to(outside)
        elif case == "backup hard link":
            os.link(outside, project / f"{name}.bak")
        elif case == "backup folder":
            (project / f"{name}.bak").mkdir()
        elif case.startswith("edit"):
            (project / name).write_text("my edit")
        elif case.startswith("line ends"):
            (project / name).write_bytes(b"original\n")
        elif case != "nothing":
            (project / name).unlink()
            if case == "pipe":
                os.mkfifo(project / name)
            elif case.startswith("hard"):
                os.link(outside, project / name)
            elif not case.startswith("gone"):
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
                mcp_server.update("my [dev]", "change"), return_exceptions=True
            )
            message = str(called[0])
        else:
            args = ["update", str(project), "change", "--yes"]
            message = (await asyncio.to_thread(CliRunner().invoke, cli, args)).output

    assert outside.read_text() == "made-up text"
    assert "made-up text" not in str(client.mock_calls)
    works = case == "nothing" or (case.startswith("backup") and over_mcp)  # MCP has no backups
    assert bool(client.mock_calls) == (works or "meanwhile" in case)
    if works:
        assert [file.read_text() for file in files] == ["new", "new"]
        sent = json.loads(client.generate.call_args.kwargs["user_message"])
        assert (sent["server_code"], sent["test_code"]) == ("original\n", "original\n")
        assert {file.stat().st_mode & 0o777 for file in files} == {0o640}
        if not over_mcp:
            backups = [Path(f"{file}.bak") for file in files]
            assert [file.read_bytes() for file in backups] == [b"original\r\n"] * 2
            assert {file.stat().st_mode & 0o777 for file in backups} == {0o600}
        return
    # Nothing was written: neither the two files nor a backup.
    assert len(list(project.glob("*.bak"))) == case.startswith("backup")
    assert next(file for file in files if file.name != name).read_bytes() == b"original\r\n"
    if case.startswith(("edit", "line ends", "protected", "backup", "not text")):
        assert (project / name).read_bytes().startswith((b"my edit", b"original"))
    elif not case.startswith("hard"):
        assert not (project / name).is_file() or (project / name).is_symlink()
    # The terminal breaks lines anywhere in a long path, so compare without any space.
    said = {
        "hard": "isafilewithasecondname",
        "pipe": "isnotaregularfile",
        "protected": "iswrite-protected",
        "not text": "isnotUTF-8text",
        "backup link": ".bakisalink",
        "backup hard link": ".bakisafilewithasecondname",
        "backup folder": ".bak:Isadirectory",
    }
    expected = name + said.get(case.removesuffix(" meanwhile"), "isalink")
    if case.startswith(("edit", "line ends", "gone")):
        expected = "Nothingwaswritten"
    if case.startswith("backup"):
        assert "removeitbeforetheupdate" in "".join(message.split())
    if case == "backup folder":
        assert expected in "".join(message.split())
        return
    assert expected in "".join(message.split())
    if not expected.startswith("Nothing"):
        assert f"my[dev]/{expected}" in "".join(message.split())


@pytest.mark.parametrize("writing", [True, False])
@pytest.mark.parametrize("flag", [True, False])
def test_a_link_that_appears_just_before_opening_is_not_used(
    tmp_path, monkeypatch, flag, writing
) -> None:
    (tmp_path / "outside").write_text("made-up text")
    path = tmp_path / "server.py"
    path.symlink_to(tmp_path / "outside")
    looks, opened, real_look, real_open = [], [], os.path.islink, os.open

    def look(candidate) -> bool:
        looks.append(candidate)
        return len(looks) > 1 and real_look(candidate)  # the first look finds no link yet

    def record(*args) -> int:
        opened.append("tried")
        descriptor = real_open(*args)
        opened.append("open")
        return descriptor

    monkeypatch.setattr(os.path, "islink", look)
    monkeypatch.setattr(os, "open", record)
    if not flag:
        monkeypatch.delattr(os, "O_NOFOLLOW", raising=False)  # as on Windows
    with pytest.raises(ValueError, match="server.py is a link"):
        write_file(path, "new") if writing else read_project(tmp_path)
    # With the flag the system refuses; without it the check after opening does.
    assert opened == (["tried"] if flag else ["tried", "open"])
    assert (tmp_path / "outside").read_text() == "made-up text"


@pytest.mark.parametrize("over_mcp", [False, True])
async def test_a_new_test_file_gets_the_usual_permissions(tmp_path, monkeypatch, over_mcp) -> None:
    monkeypatch.setenv("MCPFORGE_WORKSPACE", str(tmp_path))
    (tmp_path / "server.py").write_text("old")
    (tmp_path / "usual").touch()
    module, factory = ("mcp_server", "_get_client") if over_mcp else ("cli", "_create_cli_client")
    with (
        patch(f"mcpforge.{module}.{factory}"),
        patch(f"mcpforge.{module}.update_server", new=AsyncMock(return_value=("new", "tests"))),
        patch(f"mcpforge.{module}.uv_sync", new=AsyncMock(return_value="stop")),
    ):
        if over_mcp:
            await mcp_server.update(".", "change")
        else:
            args = ["update", str(tmp_path), "change", "--yes"]
            await asyncio.to_thread(CliRunner().invoke, cli, args)
    assert (tmp_path / "test_server.py").read_text() == "tests"
    usual = (tmp_path / "usual").stat().st_mode
    assert (tmp_path / "test_server.py").stat().st_mode == usual


def test_a_refusal_leaves_no_file_open_and_a_failed_write_is_named(tmp_path, monkeypatch) -> None:
    path = tmp_path / "server.py"
    path.write_text("old")
    os.link(path, tmp_path / "second")
    closed, real = [], os.close
    monkeypatch.setattr(os, "close", lambda descriptor: closed.append(real(descriptor)))
    with pytest.raises(ValueError, match="second name"):
        write_file(path, "new")
    assert len(closed) == 1
    (tmp_path / "second").unlink()
    with patch("os.fchmod", side_effect=OSError(28, "No space left on device")):
        with pytest.raises(ValueError, match="Cannot write .*server.py: No space left"):
            write_file(path, "new", owner_only=True)
    # Limited to the owner first, written after that.
    assert path.read_text() == "old"


def test_a_file_is_written_in_place(tmp_path) -> None:
    path = tmp_path / "server.py"
    path.write_text("a longer old text")
    path.chmod(0o640)
    before = path.stat()
    write_file(path, "new")
    after = path.stat()
    # The same file, so owner, group, permissions and access lists stay.
    assert (after.st_ino, after.st_mode, after.st_gid) == (
        before.st_ino,
        before.st_mode,
        before.st_gid,
    )
    assert path.read_text() == "new"


def test_backups_and_unexpectedly_new_files_are_for_the_owner_only(tmp_path) -> None:
    backup = tmp_path / "server.py.bak"
    backup.write_text("from an earlier version")
    backup.chmod(0o644)
    write_file(backup, "old", owner_only=True)
    write_file(tmp_path / "server.py", "it was gone")
    assert {path.stat().st_mode & 0o777 for path in tmp_path.iterdir()} == {0o600}


@pytest.mark.parametrize("what", ["folder", "pipe", "protected"])
def test_what_cannot_be_written_is_named(tmp_path, what) -> None:
    path = tmp_path / "server.py"
    if what == "folder":
        path.mkdir()
    elif what == "pipe":
        os.mkfifo(path)
    else:
        path.write_text("old")
        path.chmod(0o440)
        if os.access(path, os.W_OK):
            pytest.skip("this user may write everywhere")
    with pytest.raises(ValueError, match="Cannot open .*server.py: "):
        write_file(path, "new")
