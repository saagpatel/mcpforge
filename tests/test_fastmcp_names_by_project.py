"""The removed-names check holds a project to FastMCP 4 only if it runs on FastMCP 4."""

from __future__ import annotations

from pathlib import Path

import pytest

from mcpforge.fastmcp4_names import check_project_files, declared_fastmcp_major
from mcpforge.validator import validate_server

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
    if installed:
        packages = folder / ".venv" / "lib" / "python3.12" / "site-packages"
        (packages / f"fastmcp-{installed}.dist-info").mkdir(parents=True)
    return folder


@pytest.mark.parametrize(
    ("dependencies", "installed", "declared", "checked"),
    [
        (["fastmcp>=3.4.10,<4"], None, 3, False),
        (["fastmcp>=4.2.11,<5"], None, 4, True),
        (["fastmcp>=3.1.0"], None, 4, True),  # no upper limit: FastMCP 4 can come in
        (["fastmcp==3.4.17"], None, 3, False),
        (["FastMCP[cli] >=3,<4.0"], None, 3, False),
        (["httpx", "fastmcp-builder>=1"], None, None, True),
        ([], None, None, True),
        (None, None, None, True),  # no pyproject.toml at all
        (["fastmcp>=3.1.0"], "3.4.17", 4, False),  # the bound allows 4, 3 is what runs
        (["fastmcp>=4.2.11,<5"], "4.2.11", 4, True),
        (None, "3.4.17", None, False),
    ],
)
async def test_the_names_are_checked_only_on_fastmcp_4(
    tmp_path: Path, dependencies, installed, declared, checked
) -> None:
    project = _project(tmp_path / "p", dependencies, installed)
    assert declared_fastmcp_major(project) == declared
    assert bool(check_project_files(project)) is checked
    result = await validate_server(project, skip_execution=True)
    assert any("ctx.sample" in error for error in result.errors) is checked
