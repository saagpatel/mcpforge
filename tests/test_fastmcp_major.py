"""A project that runs on FastMCP 3 is not changed to FastMCP 4 code, and not held to its names."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from click.testing import CliRunner

from mcpforge.cli import cli
from mcpforge.fastmcp4_names import refuse_fastmcp3
from mcpforge.mcp_server import update
from mcpforge.updater import update_server

OLD_CODE = (
    "from fastmcp import FastMCP\n\nmcp = FastMCP('x')\n\n\n"
    "async def tool(ctx):\n    return await ctx.sample('hi')\n"
)


def _project(folder: Path, dependencies: list[str] | None, installed: str | None = None) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    if dependencies is not None:
        text = "[project]\nname = 'x'\nversion = '0'\ndependencies = " + repr(dependencies) + "\n"
        (folder / "pyproject.toml").write_text(text)
    (folder / "server.py").write_text(OLD_CODE)
    (folder / "test_server.py").write_text("")
    if installed:
        info = folder / ".venv" / "lib" / "python3.12" / "site-packages"
        (info / f"fastmcp-{installed}.dist-info").mkdir(parents=True)
    return folder


@pytest.mark.parametrize(
    ("dependencies", "installed", "refused"),
    [
        (["fastmcp>=3.4.10,<4"], None, True),
        (["fastmcp>=4.2.11,<5"], None, False),
        (["fastmcp>=3.1.0"], None, False),  # no upper limit: FastMCP 4 can come in
        (["fastmcp==3.4.17"], None, True),
        (["FastMCP[cli] >=3,<4.0"], None, True),
        (["httpx"], None, False),
        (None, None, False),  # no pyproject.toml at all
        (["fastmcp>=3.1.0"], "3.4.17", True),  # the bound allows 4, 3 is what is installed
        (["fastmcp>=4.2.11,<5"], "4.2.11", False),
        (None, "3.4.17", True),
    ],
)
def test_update_is_refused_if_either_says_fastmcp_3(
    tmp_path: Path, dependencies, installed, refused
) -> None:
    project = _project(tmp_path / "p", dependencies, installed)
    if refused:
        with pytest.raises(ValueError, match="FastMCP 3"):
            refuse_fastmcp3(project)
    else:
        refuse_fastmcp3(project)


async def test_update_stops_before_the_model_is_asked(tmp_path: Path, monkeypatch) -> None:
    project = _project(tmp_path / "old", ["fastmcp>=3.4.10,<4"])
    client = AsyncMock()
    with pytest.raises(ValueError, match="uv sync"):
        await update_server(project, "add a tool", client)
    assert not client.mock_calls

    monkeypatch.setenv("MCPFORGE_WORKSPACE", str(tmp_path))
    created = AsyncMock()
    monkeypatch.setattr("mcpforge.mcp_server._get_client", created)
    with pytest.raises(ValueError, match="FastMCP 3"):
        await update("old", "add a tool")
    created.assert_not_called()


def test_the_command_line_stops_too(tmp_path: Path, monkeypatch) -> None:
    project = _project(tmp_path / "old", ["fastmcp>=3.4.10,<4"])
    created = AsyncMock()
    monkeypatch.setattr("mcpforge.cli._create_cli_client", created)
    run = CliRunner().invoke(cli, ["update", str(project), "add a tool", "--yes"])
    assert run.exit_code != 0 and "FastMCP 3" in (run.output + str(run.exception))
    created.assert_not_called()
