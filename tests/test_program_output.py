"""What a started program prints can quote any file, so an MCP client gets our own sentence."""

import asyncio
import json
import shutil
import subprocess
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from click.testing import CliRunner
from fastmcp import Client

from mcpforge import mcp_server
from mcpforge.cli import cli
from mcpforge.models import ServerPlan, ToolDef
from mcpforge.utils import refuse_linked_environment

MARK = "MADEUPVALUE12345"
PLAN = ServerPlan(name="X", description="x", tools=[ToolDef(name="a", description="a", params=[])])
PROJECT = '[project]\nname = "p"\nversion = "1"\nrequires-python = ">=3.12"\ndependencies = [%s]\n'
MISSING = PROJECT % '"no-such-made-up-package"'


@pytest.fixture
def project(tmp_path: Path, monkeypatch) -> Path:
    monkeypatch.setenv("MCPFORGE_WORKSPACE", str(tmp_path))
    monkeypatch.setenv("UV_OFFLINE", "1")
    for name in ("VIRTUAL_ENV", "UV_PROJECT_ENVIRONMENT"):
        monkeypatch.delenv(name, raising=False)
    (tmp_path / "private").write_text(f"API_KEY={MARK}\n")
    folder = tmp_path / "project"
    folder.mkdir()
    (folder / "server.py").write_text("x = 1\n")
    (folder / "test_server.py").write_text("")
    return folder


async def _ask(tool: str, **arguments: object) -> str:
    """The whole answer that a real MCP client gets, an error too."""
    model = AsyncMock()
    model.generate.return_value = '{"server_code": "x = 1", "test_code": "y = 1"}'
    with patch("mcpforge.mcp_server._get_client", return_value=model):
        async with Client(mcp_server.mcp) as client:
            answer = await client.call_tool(tool, arguments, raise_on_error=False)
    return "\n".join(block.text for block in answer.content)


def _environment(folder: Path) -> Path:
    subprocess.run(["uv", "venv", "-q", str(folder)], check=True)
    return next(folder.glob("[Ll]ib/**/site-packages"))


@pytest.mark.parametrize("name", [".python-version", "member/pyproject.toml"])
async def test_update_does_not_repeat_what_uv_quotes(project: Path, name: str) -> None:
    workspace = '[tool.uv.workspace]\nmembers = ["member"]\n' if "/" in name else ""
    (project / "pyproject.toml").write_text(MISSING + workspace)
    (project / name).parent.mkdir(exist_ok=True)
    (project / name).symlink_to(project.parent / "private")
    answer = await _ask("update", server_path=str(project), request="change")
    assert MARK not in answer
    error = json.loads(answer)["errors"][0]
    assert "`uv sync` failed with exit code" in error and str(project) in error


@pytest.mark.parametrize("tool", ["generate", "generate multi_file", "generate typescript"])
async def test_generate_does_not_repeat_what_an_installer_prints(project: Path, tool: str) -> None:
    flags: dict[str, object] = {"multi_file": True} if "multi" in tool else {}
    if "typescript" in tool:
        flags = {"language": "typescript"}
    failed = AsyncMock(return_value=(7, MARK, MARK))
    with (
        patch("mcpforge.mcp_server.extract_plan", new=AsyncMock(return_value=PLAN.model_copy())),
        patch("mcpforge.mcp_server.generate_server_multi", return_value={"server.py": "x = 1"}),
        patch("mcpforge.mcp_server.generate_server_ts", return_value="x"),
        patch("mcpforge.mcp_server.generate_tests_ts", return_value="x"),
        patch("mcpforge.validator.run_command", new=failed),
        patch("mcpforge.validator_ts.run_command", new=failed),
    ):
        answer = await _ask("generate", description="x", output_path="new", **flags)
    assert MARK not in answer
    program = "npm install" if "typescript" in tool else "uv sync"
    assert f"`{program}` failed with exit code 7" in json.loads(answer)["errors"][0]


async def test_validate_does_not_repeat_what_ruff_quotes_of_its_settings(project: Path) -> None:
    _environment(project / ".venv")
    (project / "ruff.toml").symlink_to(project.parent / "private")
    answer = await _ask("validate", server_path=str(project))
    assert MARK not in answer and "failed with exit code 2" in json.loads(answer)["lint_errors"][0]


async def test_validate_still_returns_what_ruff_found(project: Path) -> None:
    _environment(project / ".venv")
    (project / "server.py").write_text("import os\nprint(missing)\n")
    found = json.loads(await _ask("validate", server_path=str(project)))["lint_errors"]
    assert any("F821" in line and "`missing` (line 2)" in line for line in found)


@pytest.mark.parametrize("name", ["server.py", "pyproject.toml", ".venv"])
async def test_validate_over_mcp_stops_at_a_link(project: Path, name: str) -> None:
    target = project.parent / "private"
    if name == ".venv":
        target = project.parent / "elsewhere"
        _environment(target)
    else:
        _environment(project / ".venv")
    (project / name).unlink(missing_ok=True)
    (project / name).symlink_to(target)
    answer = await _ask("validate", server_path=str(project))
    data = json.loads(answer)
    assert MARK not in answer and data["validation_mode"] == "not_run" and not data["valid"]
    assert f"{project / name} is a link" in data["errors"][0]


TSC = f"""\
src/server.ts(3,5): error TS2322: Type 'string' is not assignable to type 'number'.
  The expected type comes from here.
src/linked.ts(1,9): error TS2304: Cannot find name '{MARK}'.
  '{MARK}' again.
../private.ts(1,9): error TS2304: Cannot find name '{MARK}'.
error TS18003: No inputs were found. Specified 'include' paths were '["{MARK}"]'.
npm warn {MARK}
"""


@pytest.mark.parametrize("output", [TSC, f"npm error {MARK}\n"], ids=["types", "npm"])
async def test_validate_repeats_type_errors_of_the_projects_own_files_only(
    project: Path, output: str
) -> None:
    (project / "server.py").unlink()
    (project / "src").mkdir()
    (project / "src" / "server.ts").write_text("x")
    (project / "src" / "linked.ts").symlink_to(project.parent / "private")
    answers = AsyncMock(side_effect=[(0, "", ""), (2, output, "")])
    with patch("mcpforge.validator_ts.run_command", new=answers):
        answer = await _ask("validate", server_path=str(project))
    assert MARK not in answer
    lines = json.loads(answer)["lint_errors"]
    assert "`npx tsc --noEmit` failed with exit code 2" in lines[-1]
    assert lines[:-1] == (
        []
        if output != TSC
        else [
            *TSC.splitlines()[:2],
            "src/linked.ts(1,9): error TS2304",
            "../private.ts(1,9): error TS2304",
            "error TS18003",
        ]
    )


@pytest.mark.parametrize("status", [0, 1])
async def test_doctor_does_not_repeat_what_a_program_prints(project: Path, status: int) -> None:
    done = subprocess.CompletedProcess([], status, stdout="", stderr=f"warning: {MARK}\n{MARK}")
    with patch("mcpforge.doctor.subprocess.run", return_value=done):
        answer = await _ask("doctor", workspace_path=str(project))
    assert MARK not in answer
    commands = [c for c in json.loads(answer)["commands"] if c["path"]]
    assert commands and {c["version"] for c in commands} == {""}
    assert all("mcpforge doctor" in c["detail"] for c in commands) is (status == 1)


async def test_doctor_still_names_the_versions(project: Path) -> None:
    commands = json.loads(await _ask("doctor", workspace_path=str(project)))["commands"]
    versions = {c["name"]: c["version"] for c in commands}
    assert versions["uv"].startswith("uv 0.") and versions["ruff"].startswith("ruff 0.")


# --- the command line


def _validate(project: Path, *flags: str) -> str:
    return CliRunner().invoke(cli, ["validate", str(project), *flags]).output


@pytest.mark.parametrize("flags", [(), ("--json",)])
async def test_the_terminal_still_shows_what_uv_printed(project: Path, flags: tuple) -> None:
    (project / "pyproject.toml").write_text(MISSING)
    assert "no-such-made-up-package" in await asyncio.to_thread(_validate, project, *flags)


@pytest.mark.parametrize("flags", [(), ("--json",)])
async def test_the_terminal_still_shows_what_ruff_printed(project: Path, flags: tuple) -> None:
    _environment(project / ".venv")
    (project / "ruff.toml").write_text(f"made_up_option = {MARK}")
    assert MARK in await asyncio.to_thread(_validate, project, *flags)


@pytest.mark.parametrize("flags", [(), ("--json",)])
@pytest.mark.parametrize("linked", [".venv", "lib", "site-packages", "above"])
async def test_validate_does_not_change_a_linked_environment(
    project: Path, linked: str, flags: tuple
) -> None:
    """`uv sync` would remove the package that the other environment has."""
    (project / "pyproject.toml").write_text(PROJECT % "")
    other = project.parent / "other" / ".venv"
    site = _environment(other)
    record = site / "victim-1.0.dist-info"
    record.mkdir()
    (site / "victim.py").write_text("")
    (record / "METADATA").write_text("Metadata-Version: 2.1\nName: victim\nVersion: 1.0\n")
    (record / "RECORD").write_text("victim.py,,\nvictim-1.0.dist-info/METADATA,,\n")
    own = project / ".venv"
    if linked == "above":
        own = project.parent / ".venv"
        (project.parent / "pyproject.toml").write_text(
            '[tool.uv.workspace]\nmembers = ["project"]\n'
        )
    if linked in (".venv", "above"):
        place, target = own, other
    else:
        place, target = _environment(own), site
        while linked == "lib" and place.name.lower() != "lib":
            place, target = place.parent, target.parent
        shutil.rmtree(place)
    place.symlink_to(target)

    output = await asyncio.to_thread(_validate, project, *flags)

    assert (site / "victim.py").exists()
    assert "isalink" in "".join(output.split())
    if flags:
        assert json.loads(output)["validation_mode"] == "not_run"


async def test_validate_stops_at_a_linked_uv_file(project: Path) -> None:
    (project / "pyproject.toml").symlink_to(project.parent / "private")
    output = await asyncio.to_thread(_validate, project, "--json")
    assert MARK not in output and "is a link" in json.loads(output)["errors"][0]


def test_an_ordinary_environment_passes(project: Path) -> None:
    """Also with the lib64 link that uv makes on Linux, and below a linked folder."""
    _environment(project / ".venv")
    if not (project / ".venv" / "lib64").exists() and (project / ".venv" / "lib").exists():
        (project / ".venv" / "lib64").symlink_to("lib")
    (project.parent / "alias").symlink_to(project)
    refuse_linked_environment(project)
    refuse_linked_environment(project.parent / "alias")
