"""Validation works on the requested folder, with the environment `uv run` uses for it."""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

import pytest

from mcpforge import sandbox
from mcpforge.mcp_server import validate
from mcpforge.sandbox import uv_env
from mcpforge.validator import (
    _matches,
    check_import,
    check_lint,
    project_environment,
    run_tests,
    uv_sync,
)

TABLE = '[project]\nname = "x"\nversion = "0"\n'
UNMANAGED = "[tool.uv]\nmanaged = false\n"
WORKSPACE = '[tool.uv.workspace]\nmembers = ["mid/*"]\n'


@pytest.fixture(autouse=True)
def _no_outer_settings(monkeypatch) -> None:
    for name in list(os.environ):
        if name.startswith(("UV_", "VIRTUAL_ENV", "CONDA_")) and name != "UV_CACHE_DIR":
            monkeypatch.delenv(name)


def _venv(path: Path) -> Path:
    subprocess.run(
        ["uv", "venv", "--quiet", "--python", sys.executable, str(path)], check=True, timeout=60
    )
    return path


def _used_by_uv(folder: Path) -> Path:
    command = ["uv", "run", "--no-sync", "python", "-c", "import sys; print(sys.prefix)"]
    run = subprocess.run(
        command, cwd=folder, env=uv_env(), capture_output=True, text=True, timeout=60
    )
    assert run.returncode == 0, run.stderr
    return Path(run.stdout.splitlines()[-1]).resolve()


@pytest.mark.parametrize(
    "setting",
    [
        {},
        {"VIRTUAL_ENV": "{other}"},
        {"UV_PROJECT_ENVIRONMENT": "{other}"},
        {"UV_NO_PROJECT": "1", "VIRTUAL_ENV": "{other}"},
    ],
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
    other = _venv(tmp_path / "other")
    for name, value in setting.items():
        monkeypatch.setenv(name, value.format(other=other))

    answer = project_environment(folder)
    assert answer is not None and answer.resolve() == _used_by_uv(folder)


@pytest.mark.parametrize("spelling", ["1", "t", "TRUE", "y", "Yes", "on", "0", "false", "no"])
def test_uv_no_project_is_spelled_as_in_uv(tmp_path: Path, monkeypatch, spelling: str) -> None:
    project, active = tmp_path / "project", _venv(tmp_path / "active")
    project.mkdir()
    (project / "pyproject.toml").write_text(TABLE)
    monkeypatch.setenv("VIRTUAL_ENV", str(active))
    monkeypatch.setenv("UV_NO_PROJECT", spelling)

    # The project has no environment of its own; `uv run` would make one, so it comes second.
    answer = project_environment(project)
    assert (_used_by_uv(project) == active.resolve()) is (answer == active)
    assert answer in (active, None)


@pytest.mark.parametrize("table", ["", TABLE], ids=["no-project", "project"])
@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("UV_PROJECT", "{other}"),
        ("UV_WORKING_DIR", "{other}"),
        ("UV_WORKING_DIRECTORY", "{other}"),
        ("UV_ISOLATED", "1"),
        ("UV_PYTHON", "{other}"),
        ("UV_PYTHON_PREFERENCE", "only-system"),
        ("UV_MANAGED_PYTHON", "1"),
        ("UV_NO_MANAGED_PYTHON", "1"),
        ("UV_FROZEN", "1"),
        ("UV_LOCKED", "1"),
        ("UV_NO_CONFIG", "1"),
        ("UV_NO_SYNC", "0"),
    ],
)
def test_no_other_uv_setting_changes_the_environment(
    tmp_path: Path, monkeypatch, name: str, value: str, table: str
) -> None:
    folder = tmp_path / "folder"
    folder.mkdir()
    if table:
        (folder / "pyproject.toml").write_text(table)
    environment, other = _venv(folder / ".venv"), _venv(tmp_path / "other")
    monkeypatch.setenv(name, value.format(other=other))

    assert project_environment(folder) == environment
    assert _used_by_uv(folder) == environment.resolve()


def test_many_wildcards_and_a_deep_path_take_no_time() -> None:
    parts = ("a",) * 2000
    started = time.monotonic()
    assert not _matches(parts, ("**", "a") * 20 + ("b",))
    assert _matches(parts, ("**", "a") * 20 + ("**",))
    assert _matches((), ("**", "**")) and not _matches((), ("**", "a"))
    assert time.monotonic() - started < 5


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
        _venv(project / ".venv")
    monkeypatch.setenv(setting, str(other))

    assert await uv_sync(asked) is None
    assert (asked / "uv.lock").exists() and not (other / "uv.lock").exists()
    assert await check_import(asked) == (False, "asked")

    def show_folder(command: list[str], _: Path) -> list[str]:
        """In place of pytest, which is not installed here: say where it would have run."""
        code = "import os, sys; print(os.getcwd()); print(sys.prefix)"
        return [*command[: command.index("pytest")], "python", "-c", code]

    with patch("mcpforge.validator.sandboxed_command", new=show_folder):
        output = (await run_tests(asked))[3].splitlines()
    assert [Path(line).resolve() for line in output] == [
        asked.resolve(),
        (asked / ".venv").resolve(),
    ]


def test_ruff_writes_no_cache_and_a_silent_failure_is_reported(tmp_path: Path) -> None:
    (tmp_path / "ruff.toml").write_text(f'cache-dir = "{tmp_path}/cache"\n')
    server = tmp_path / "server.py"
    server.write_text("x = 1\n")
    assert check_lint(server) == []
    assert not (tmp_path / "cache").exists()

    failed = subprocess.CompletedProcess(args=[], returncode=-9, stdout="", stderr="")
    with patch("mcpforge.validator.subprocess.run", return_value=failed):
        assert check_lint(server) == ["ruff exited with status -9"]


def test_ruff_starts_from_a_folder_with_a_path_separator_in_its_name(
    tmp_path: Path, monkeypatch
) -> None:
    target = tmp_path / f"a{os.pathsep}b"
    (target / "ruff").mkdir(parents=True)
    (target / "ruff" / "__main__.py").write_text("import sys; print('own', sys.argv[1:])\n")
    (target / "ruff" / "__init__.py").touch()
    # "b" on its own would be this folder, next to where mcpforge was started.
    (tmp_path / "b" / "ruff").mkdir(parents=True)
    (tmp_path / "b" / "ruff" / "__init__.py").touch()
    (tmp_path / "b" / "ruff" / "__main__.py").write_text("print('planted')\n")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PYTHONPATH", "b")
    with patch.object(sandbox, "__file__", str(target / "mcpforge" / "sandbox.py")):
        command = sandbox.ruff_command("check", "x.py")

    run = subprocess.run(
        command, env=sandbox.ruff_env(), capture_output=True, text=True, timeout=60
    )
    assert run.stdout.splitlines() == ["own ['check', 'x.py']"], run.stderr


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
