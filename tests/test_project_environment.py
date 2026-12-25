"""MCP validate finds the environment uv uses, and starts nothing of the project for it."""

from __future__ import annotations

import subprocess
from pathlib import Path
from unittest.mock import AsyncMock, patch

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


async def test_a_uv_without_the_command_and_no_uv(tmp_path: Path, monkeypatch) -> None:
    (tmp_path / "pyproject.toml").write_text(PROJECT)
    environment = _environment(tmp_path / ".venv")
    old = AsyncMock(returncode=2)
    old.communicate.return_value = (b"", b"unrecognized subcommand")
    with patch("asyncio.create_subprocess_exec", return_value=old):
        assert await project_environment(tmp_path) == environment
    monkeypatch.setenv("PATH", "")
    with pytest.raises(FileNotFoundError, match="uv was not found"):
        await project_environment(tmp_path)


async def test_an_old_uv_does_not_blame_a_member_for_the_missing_environment(
    tmp_path: Path, monkeypatch
) -> None:
    from mcpforge.mcp_server import validate

    member = _workspace(tmp_path)
    _environment(tmp_path / ".venv")
    monkeypatch.setenv("MCPFORGE_WORKSPACE", str(tmp_path))
    old = AsyncMock(returncode=2)
    old.communicate.return_value = (b"", b"unrecognized subcommand")
    with patch("asyncio.create_subprocess_exec", return_value=old):
        result = await validate("member")

    assert member.is_dir() and result["validation_mode"] == "not_run"
    assert "Update uv" in result["errors"][0] and "uv sync" not in result["errors"][0]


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
