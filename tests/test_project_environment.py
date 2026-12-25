"""MCP validate finds the environment uv uses, and starts nothing of the project for it."""

from __future__ import annotations

import subprocess
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from mcpforge.validator import project_environment

PROJECT = '[project]\nname = "member"\nversion = "0"\nrequires-python = ">=3.12"\n'


@pytest.fixture(autouse=True)
def _no_outer_environment(monkeypatch) -> None:
    for name in ("UV_PROJECT_ENVIRONMENT", "VIRTUAL_ENV", "UV_PROJECT"):
        monkeypatch.delenv(name, raising=False)


def _environment(path: Path) -> Path:
    """An environment whose Python leaves a file behind when anything starts it."""
    (path / "bin").mkdir(parents=True)
    (path / "pyvenv.cfg").write_text("home = /usr/bin\n")
    python = path / "bin" / "python"
    python.write_text(f"#!/bin/sh\ntouch '{path}/started'\n")
    python.chmod(0o755)
    return path


def _workspace(root: Path) -> Path:
    member = root / "member"
    member.mkdir()
    (member / "pyproject.toml").write_text(PROJECT)
    (root / "pyproject.toml").write_text('[tool.uv.workspace]\nmembers = ["member"]\n')
    return member


async def test_environment_in_the_workspace_root(tmp_path: Path) -> None:
    member = _workspace(tmp_path)
    assert await project_environment(member) is None

    environment = _environment(tmp_path / ".venv")

    assert await project_environment(member) == environment
    assert not (environment / "started").exists()


@pytest.mark.parametrize("relative", [True, False])
async def test_configured_environment(tmp_path: Path, monkeypatch, relative: bool) -> None:
    member = _workspace(tmp_path)
    _environment(member / ".venv")
    monkeypatch.setenv("UV_PROJECT_ENVIRONMENT", "envs/a" if relative else str(tmp_path / "envs/a"))
    # uv would use the configured one, so another .venv does not count.
    assert await project_environment(member) is None

    environment = _environment(tmp_path / "envs" / "a")

    assert await project_environment(member) == environment
    assert not (environment / "started").exists()


async def test_an_empty_setting_and_an_empty_folder(tmp_path: Path, monkeypatch) -> None:
    (tmp_path / "pyproject.toml").write_text(PROJECT)
    (tmp_path / ".venv").mkdir()
    monkeypatch.setenv("UV_PROJECT_ENVIRONMENT", "")
    assert await project_environment(tmp_path) is None

    (tmp_path / ".venv" / "pyvenv.cfg").touch()
    assert await project_environment(tmp_path) == tmp_path / ".venv"


async def test_a_folder_without_a_project(tmp_path: Path, monkeypatch) -> None:
    server = tmp_path / "server"
    server.mkdir()
    assert await project_environment(server) is None
    environment = _environment(server / ".venv")
    assert await project_environment(server) == environment
    active = _environment(tmp_path / "active")
    monkeypatch.setenv("VIRTUAL_ENV", str(active))
    assert await project_environment(server) == active


def _uv_answers(stderr: bytes = b"", *, returncode: int = 2, timeout: bool = False):
    answer = AsyncMock(returncode=returncode, kill=MagicMock())
    answer.communicate.return_value = (b"", stderr)
    if timeout:
        answer.communicate.side_effect = TimeoutError
    return patch("asyncio.create_subprocess_exec", return_value=answer)


async def test_an_old_uv_in_a_standalone_project(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text(PROJECT)
    environment = _environment(tmp_path / ".venv")
    with _uv_answers(b"error: unrecognized subcommand 'dir'"):
        assert await project_environment(tmp_path) == environment


async def test_no_uv(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("PATH", "")
    with pytest.raises(FileNotFoundError, match="uv was not found"):
        await project_environment(tmp_path)


@pytest.mark.parametrize(
    ("answer", "message"),
    [
        ({"stderr": b"error: unrecognized subcommand 'dir'"}, "Update uv"),
        ({"stderr": b"error: some other trouble"}, "some other trouble"),
        ({"returncode": 0}, "exit status 0"),
        ({"timeout": True}, "within 30 seconds"),
    ],
)
async def test_uv_trouble_is_reported_as_it_is(
    tmp_path: Path, monkeypatch, answer: dict, message: str
) -> None:
    from mcpforge.mcp_server import validate

    member = _workspace(tmp_path)
    for folder in (tmp_path, member):  # a guess would find one of these
        _environment(folder / ".venv")
    monkeypatch.setenv("MCPFORGE_WORKSPACE", str(tmp_path))
    with _uv_answers(**answer):
        result = await validate("member")

    assert result["validation_mode"] == "not_run"
    assert message in result["errors"][0] and "uv sync" not in result["errors"][0]


async def test_a_broken_workspace_with_the_real_uv(tmp_path: Path) -> None:
    member = _workspace(tmp_path)
    _environment(member / ".venv")
    (tmp_path / "pyproject.toml").write_text("[tool.uv.workspace\n")
    with pytest.raises(ValueError, match="TOML parse error"):
        await project_environment(member)


TABLE, UNMANAGED = '[project]\nname = "x"\nversion = "0"\n', "[tool.uv]\nmanaged = false\n"
MEMBERS = '[tool.uv.workspace]\nmembers = ["inner"]\n'


@pytest.mark.parametrize("setting", [None, "VIRTUAL_ENV", "UV_PROJECT_ENVIRONMENT"])
@pytest.mark.parametrize(
    ("outer", "inner"),
    [
        pytest.param(None, None, id="no-project"),
        pytest.param(TABLE, None, id="project-above"),
        pytest.param("[tool.ruff]\n", None, id="settings-only"),
        pytest.param(TABLE + UNMANAGED, None, id="unmanaged"),
        pytest.param(UNMANAGED, None, id="unmanaged-without-a-table"),
        pytest.param(MEMBERS, TABLE, id="member"),
        pytest.param(MEMBERS, TABLE + UNMANAGED, id="unmanaged-member"),
        pytest.param(UNMANAGED + MEMBERS, TABLE, id="member-of-unmanaged"),
    ],
)
async def test_the_answer_is_what_uv_run_uses(
    tmp_path: Path, monkeypatch, outer: str | None, inner: str | None, setting: str | None
) -> None:
    folder = tmp_path / "outer" / "inner"
    folder.mkdir(parents=True)
    for path, text in ((folder.parent, outer), (folder, inner)):
        if text is not None:
            (path / "pyproject.toml").write_text(text)
    other = tmp_path / "other"
    for environment in (folder.parent / ".venv", other):
        subprocess.run(["uv", "venv", "--quiet", str(environment)], check=True, timeout=60)
    if setting:
        monkeypatch.setenv(setting, str(other))

    answer = await project_environment(folder)
    # `uv run` makes a missing environment, so it comes second.
    run = subprocess.run(
        ["uv", "run", "--no-sync", "python", "-c", "import sys; print(sys.prefix)"],
        cwd=folder,
        capture_output=True,
        text=True,
        timeout=60,
        check=True,
    )
    used = Path(run.stdout.strip())

    assert answer is not None and answer.resolve() == used.resolve()


async def test_validate_really_uses_an_environment_elsewhere(tmp_path: Path, monkeypatch) -> None:
    from mcpforge.mcp_server import validate

    project = tmp_path / "project"
    project.mkdir()
    (project / "pyproject.toml").write_text(PROJECT)
    (project / "server.py").write_text("mcp = 1\n")
    elsewhere = tmp_path / "elsewhere"
    subprocess.run(["uv", "venv", "--quiet", str(elsewhere)], check=True, timeout=60)
    monkeypatch.setenv("MCPFORGE_WORKSPACE", str(tmp_path))
    monkeypatch.setenv("UV_PROJECT_ENVIRONMENT", str(elsewhere))

    tests = AsyncMock(return_value=(True, 1, 0, "1 passed"))
    sync = AsyncMock()
    with (
        patch("mcpforge.validator.run_tests", new=tests),
        patch("mcpforge.mcp_server.uv_sync", new=sync),
    ):
        result = await validate("project")

    sync.assert_not_awaited()
    assert "validation_mode" not in result
    assert result["import_ok"] and result["valid"] is True
    assert not (project / ".venv").exists()
