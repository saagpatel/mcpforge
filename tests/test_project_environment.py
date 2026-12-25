"""Validation works on the requested folder, with the environment `uv run` uses for it."""

from __future__ import annotations

import subprocess
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

import pytest

from mcpforge import sandbox
from mcpforge.mcp_server import validate
from mcpforge.validator import check_import, check_lint, project_environment, run_tests, uv_sync

TABLE = '[project]\nname = "x"\nversion = "0"\n'
UNMANAGED = "[tool.uv]\nmanaged = false\n"
WORKSPACE = '[tool.uv.workspace]\nmembers = ["mid/*"]\n'


@pytest.fixture(autouse=True)
def _no_outer_settings(monkeypatch) -> None:
    for name in ("UV_PROJECT_ENVIRONMENT", "VIRTUAL_ENV", "UV_PROJECT", "UV_WORKING_DIR"):
        monkeypatch.delenv(name, raising=False)


def _venv(path: Path) -> Path:
    subprocess.run(["uv", "venv", "--quiet", str(path)], check=True, timeout=60)
    return path


@pytest.mark.parametrize(
    "setting", [{}, {"VIRTUAL_ENV": "{other}"}, {"UV_PROJECT_ENVIRONMENT": "{other}"}]
)
@pytest.mark.parametrize(
    ("top", "mid", "inner"),
    [
        pytest.param(None, None, None, id="no-project"),
        pytest.param(TABLE, None, None, id="project-above"),
        pytest.param("[tool.ruff]\n", None, None, id="settings-only"),
        pytest.param(TABLE + UNMANAGED, None, None, id="unmanaged"),
        pytest.param(UNMANAGED, None, None, id="unmanaged-without-a-table"),
        pytest.param(WORKSPACE, None, TABLE, id="member"),
        pytest.param(WORKSPACE.replace("mid/*", "**/inner"), None, TABLE, id="member-any-depth"),
        pytest.param(WORKSPACE.replace("mid/*", "./mid/i[mn]*/"), None, TABLE, id="pattern"),
        pytest.param(WORKSPACE.replace("mid/*", "*"), None, TABLE, id="not-a-member"),
        pytest.param(WORKSPACE + 'exclude = ["mid/inner"]\n', None, TABLE, id="excluded"),
        pytest.param(WORKSPACE + 'exclude = ["mid"]\n', None, TABLE, id="parent-excluded"),
        pytest.param(WORKSPACE, TABLE, TABLE, id="project-between"),
        pytest.param(WORKSPACE, None, TABLE + UNMANAGED, id="unmanaged-member"),
        pytest.param(UNMANAGED + WORKSPACE, None, TABLE, id="member-of-unmanaged"),
        pytest.param(TABLE, None, TABLE, id="project-in-a-project"),
    ],
)
def test_the_answer_is_what_uv_run_uses(
    tmp_path: Path, monkeypatch, top: str | None, mid: str | None, inner: str | None, setting: dict
) -> None:
    folder = tmp_path / "mid" / "inner"
    folder.mkdir(parents=True)
    for path, text in ((tmp_path, top), (folder.parent, mid), (folder, inner)):
        if text is not None:
            (path / "pyproject.toml").write_text(text)
    for name in (tmp_path / ".venv", folder.parent / ".venv", folder / ".venv"):
        _venv(name)
    for name, value in setting.items():
        monkeypatch.setenv(name, value.format(other=_venv(tmp_path / "other")))

    command = ["uv", "run", "--no-sync", "python", "-c", "import sys; print(sys.prefix)"]
    run = subprocess.run(command, cwd=folder, capture_output=True, text=True, timeout=60)

    assert run.returncode == 0, run.stderr
    answer = project_environment(folder)
    assert answer is not None and answer.resolve() == Path(run.stdout.strip()).resolve()


async def test_what_does_not_count_as_installed(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("MCPFORGE_WORKSPACE", str(tmp_path))
    (tmp_path / "pyproject.toml").write_text(TABLE)
    (tmp_path / ".venv").mkdir()  # no pyvenv.cfg
    assert project_environment(tmp_path) is None
    monkeypatch.setenv("UV_PROJECT_ENVIRONMENT", "envs/a")  # relative to the root
    assert project_environment(tmp_path) is None
    environment = _venv(tmp_path / "envs" / "a")
    assert project_environment(tmp_path) == environment

    for broken in (
        "[project\n",
        "tool = 1\n",
        "[tool.uv.workspace]\nmembers = [1]\n",
        "[tool.uv.workspace]\nmembers = 'm'\n",
    ):
        (tmp_path / "pyproject.toml").write_text(broken)
        result = await validate(str(tmp_path))
        assert result["validation_mode"] == "not_run"
        assert "Cannot read" in result["errors"][0]


@pytest.mark.parametrize("setting", ["UV_PROJECT", "UV_WORKING_DIR"])
async def test_uv_settings_for_another_project_change_nothing(
    tmp_path: Path, monkeypatch, setting: str
) -> None:
    asked, other = tmp_path / "asked", tmp_path / "other"
    for project, code in ((asked, "raise SystemExit('asked')\n"), (other, "mcp = 1\n")):
        project.mkdir()
        (project / "pyproject.toml").write_text(TABLE)
        (project / "server.py").write_text(code)
        pytest_script = _venv(project / ".venv") / "bin" / "pytest"
        pytest_script.write_text(f"#!/bin/sh\npwd -P\necho {project.name}\n")
        pytest_script.chmod(0o755)
    monkeypatch.setenv(setting, str(other))

    assert await uv_sync(asked) is None
    assert (asked / "uv.lock").exists() and not (other / "uv.lock").exists()
    assert await check_import(asked) == (False, "asked")
    assert (await run_tests(asked))[3].split() == [str(asked.resolve()), "asked"]


def test_ruff_writes_no_cache_and_a_silent_failure_is_reported(tmp_path: Path) -> None:
    (tmp_path / "ruff.toml").write_text(f'cache-dir = "{tmp_path}/cache"\n')
    server = tmp_path / "server.py"
    server.write_text("x = 1\n")
    assert check_lint(server) == []
    assert not (tmp_path / "cache").exists()

    failed = subprocess.CompletedProcess(args=[], returncode=-9, stdout="", stderr="")
    with patch("mcpforge.validator.subprocess.run", return_value=failed):
        assert check_lint(server) == ["ruff exited with status -9"]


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
