"""How mcpforge starts its own tools: sandbox-exec and uv."""

from __future__ import annotations

import asyncio
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

import pytest

from mcpforge import sandbox
from mcpforge.mcp_server import _validation_passed, validate
from mcpforge.models import NO_FAILED_TEST
from mcpforge.validator import _OWN_PYTEST, uv_sync, validate_server

TABLE = '[project]\nname = "x"\nversion = "0"\nrequires-python = ">=3.12"\n'


@pytest.fixture
def project(tmp_path: Path, monkeypatch) -> Path:
    for name in list(os.environ):
        if name.startswith(("UV_", "VIRTUAL_ENV", "CONDA_")) and name != "UV_CACHE_DIR":
            monkeypatch.delenv(name)
    monkeypatch.setenv("MCPFORGE_WORKSPACE", str(tmp_path))
    folder = tmp_path / "project"
    folder.mkdir()
    (folder / "pyproject.toml").write_text(TABLE)
    (folder / "server.py").write_text("mcp = 1\nprint(1, file=open('ran', 'w'))\n")
    return folder


async def test_uv_works_on_the_project_that_was_named(project: Path, monkeypatch) -> None:
    other = project.parent / "other"
    other.mkdir()
    (other / "pyproject.toml").write_text(TABLE)
    for name in ("UV_PROJECT", "UV_WORKING_DIR", "UV_WORKING_DIRECTORY"):
        monkeypatch.setenv(name, str(other))
    (project / "server.py").write_text("import sys\n\nmcp = 1\nraise SystemExit(sys.prefix)\n")

    assert await uv_sync(project) is None
    with patch("mcpforge.validator.check_security", return_value=[]):
        result = await validate_server(project)

    assert [path.parent for path in project.parent.rglob("pyvenv.cfg")] == [project / ".venv"]
    assert result.errors[-1] == str(project / ".venv")

    (project / "server.py").write_text("mcp = 1\n")
    start, launches = asyncio.create_subprocess_exec, []

    async def record(*command: str, **options):
        launches.append((command, options.get("env") or os.environ))
        return await start(*command, **options)

    with patch("asyncio.create_subprocess_exec", record):
        assert (await validate(str(project)))["import_ok"] is True
    assert len(launches) == 2 and _OWN_PYTEST in launches[1][0]
    for _, variables in launches:
        assert not {"UV_PROJECT", "UV_WORKING_DIR", "UV_WORKING_DIRECTORY"} & set(variables)


async def test_a_test_launch_that_is_refused_is_reported(project: Path) -> None:
    """The import check starts as usual, the tests do not."""
    assert await uv_sync(project) is None
    (project / "server.py").write_text("mcp = 1\n")
    refused = [sys.executable, "-c", "raise SystemExit('sandbox_apply: not permitted')"]
    commands = iter([sandbox.sandboxed_command, lambda *_: refused])
    with patch("mcpforge.validator.sandboxed_command", lambda *args: next(commands)(*args)):
        result = await validate(str(project))

    assert (result["import_ok"], result["valid"], result["tests_run"]) == (True, False, 0)
    assert "test_output" not in result
    assert result["errors"] == [NO_FAILED_TEST]


@pytest.mark.skipif(sys.platform != "darwin", reason="needs a Mac")
@pytest.mark.parametrize("launcher", ["/usr/bin/sandbox-exec", "/nonexistent/sandbox-exec"])
async def test_only_the_systems_sandbox_exec_starts(
    project: Path, monkeypatch, launcher: str
) -> None:
    assert await uv_sync(project) is None
    planted = project / ".venv" / "bin" / "sandbox-exec"
    planted.symlink_to(shutil.which("true"))  # with it, every step would seem to succeed
    monkeypatch.setenv("PATH", os.pathsep.join([str(planted.parent), os.environ["PATH"]]))
    monkeypatch.setattr(sandbox, "_SANDBOX_DISABLED", False)
    system = launcher.startswith("/usr")
    if not system:
        monkeypatch.setattr(sandbox, "_SANDBOX_EXEC", launcher)

    with patch("mcpforge.validator.check_security", return_value=[]):
        result = await validate_server(project)

    assert result.import_ok is (project / "ran").exists() is system
    assert _validation_passed(result) is False
    assert any(f"Could not start {launcher}" in error for error in result.errors) is not system


@pytest.mark.skipif(sys.platform != "darwin", reason="needs a Mac")
def test_a_quote_in_a_folder_name_adds_no_sandbox_rule() -> None:
    # Outside the temp folders, which every sandboxed command may write to.
    with tempfile.TemporaryDirectory(prefix=".mcpforge-test-", dir=Path.home()) as name:
        area = Path(name).resolve()
        project = area / f'a")(subpath "{area}'
        project.mkdir(parents=True)
        for target, allowed in ((project / "in", True), (area / "out", False)):
            with patch.object(sandbox, "_SANDBOX_DISABLED", False):
                command = sandbox.sandboxed_command(["touch", str(target)], project)
            subprocess.run(command, capture_output=True, timeout=30)
            assert target.exists() is allowed
