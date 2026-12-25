"""Which environment validation runs in, and that it runs in no other."""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

import pytest
from click.testing import CliRunner

from mcpforge import sandbox
from mcpforge.cli import cli
from mcpforge.mcp_server import validate
from mcpforge.validator import (
    _matches,
    _python,
    check_lint,
    project_environment,
    run_tests,
    uv_sync,
)

TABLE = '[project]\nname = "x"\nversion = "0"\nrequires-python = ">=3.12"\n'
WORKSPACE = '[tool.uv.workspace]\nmembers = ["mid/*"]\n'


@pytest.fixture(autouse=True)
def _no_outer_settings(monkeypatch) -> None:
    for name in list(os.environ):
        if name.startswith(("UV_", "VIRTUAL_ENV", "CONDA_")) and name != "UV_CACHE_DIR":
            monkeypatch.delenv(name)


def _venv(path: Path) -> Path:
    command = ["uv", "venv", "--quiet", "--python", sys.executable, str(path)]
    subprocess.run(command, check=True, timeout=60)
    return path


@pytest.mark.parametrize(
    "setting",
    [
        {},
        {"UV_PROJECT_ENVIRONMENT": "{top}/chosen"},
        {"UV_PROJECT_ENVIRONMENT": "envs/a"},
        # These do not decide where uv installs.
        {"VIRTUAL_ENV": "{top}/other", "UV_NO_PROJECT": "1", "UV_ISOLATED": "1"},
        # These would, and are taken out.
        {
            "UV_PROJECT": "{top}/other",
            "UV_WORKING_DIR": "{top}/other",
            "UV_WORKING_DIRECTORY": "{top}/other",
        },
    ],
    ids=["plain", "absolute", "relative", "no-effect", "another-project"],
)
@pytest.mark.parametrize(
    ("top", "mid", "inner"),
    [
        pytest.param(None, None, TABLE, id="project"),
        pytest.param(TABLE, None, None, id="project-above"),
        pytest.param(TABLE, None, TABLE, id="project-in-a-project"),
        pytest.param(WORKSPACE, None, TABLE, id="member"),
        pytest.param(WORKSPACE.replace("mid/*", "**/inner"), None, TABLE, id="member-any-depth"),
        pytest.param(WORKSPACE.replace("mid/*", "./mid/i[mn]*/"), None, TABLE, id="pattern"),
        pytest.param(WORKSPACE.replace("mid/*", "*"), None, TABLE, id="not-a-member"),
        pytest.param(WORKSPACE + 'exclude = ["mid/inner"]\n', None, TABLE, id="excluded"),
        pytest.param(WORKSPACE + 'exclude = ["mid"]\n', None, TABLE, id="parent-excluded"),
        pytest.param(WORKSPACE, TABLE, TABLE, id="project-between"),
        pytest.param(WORKSPACE, None, "[dependency-groups]\ndev = []\n", id="no-project-table"),
    ],
)
async def test_the_choice_is_where_uv_sync_installs(
    tmp_path: Path, monkeypatch, top: str | None, mid: str | None, inner: str | None, setting: dict
) -> None:
    folder = tmp_path / "mid" / "inner"
    folder.mkdir(parents=True)
    (tmp_path / "other").mkdir()
    (tmp_path / "other" / "pyproject.toml").write_text(TABLE)
    for path, text in ((tmp_path, top), (folder.parent, mid), (folder, inner)):
        if text is not None:
            (path / "pyproject.toml").write_text(text)
    for name, value in setting.items():
        monkeypatch.setenv(name, value.format(top=tmp_path))

    with pytest.raises(ValueError, match="run `uv sync`"):
        project_environment(folder)
    assert await uv_sync(folder) is None

    installed = [path.parent.resolve() for path in tmp_path.rglob("pyvenv.cfg")]
    assert installed == [project_environment(folder).resolve()]


async def test_without_a_pyproject_the_active_environment_counts(
    tmp_path: Path, monkeypatch
) -> None:
    folder = tmp_path / "server"
    folder.mkdir()
    _venv(tmp_path / ".venv")  # above the folder
    monkeypatch.setenv("CONDA_PREFIX", str(tmp_path / ".venv"))
    monkeypatch.setenv("MCPFORGE_WORKSPACE", str(tmp_path))

    result = await validate("server")
    assert result["validation_mode"] == "not_run"
    assert str(folder / ".venv") in result["errors"][0]

    assert _venv(folder / ".venv") == project_environment(folder)
    active = _venv(tmp_path / "active")
    monkeypatch.setenv("VIRTUAL_ENV", str(active))
    assert project_environment(folder) == active


async def test_what_cannot_be_used_is_reported(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("MCPFORGE_WORKSPACE", str(tmp_path))
    monkeypatch.setenv("VIRTUAL_ENV", str(_venv(tmp_path / "active")))
    (tmp_path / "pyproject.toml").write_text(TABLE)
    (tmp_path / ".venv").write_text("active")  # uv can follow such a file, mcpforge does not

    result = await validate(str(tmp_path))
    assert result["validation_mode"] == "not_run"
    assert str(tmp_path / ".venv") in result["errors"][0]
    assert "UV_PROJECT_ENVIRONMENT" in result["errors"][0]

    monkeypatch.setenv("UV_PROJECT_ENVIRONMENT", "active")
    assert project_environment(tmp_path) == tmp_path / "active"
    # A plain Python installation, as in a container, has no pyvenv.cfg.
    (tmp_path / "active" / "pyvenv.cfg").unlink()
    assert project_environment(tmp_path) == tmp_path / "active"
    _python(tmp_path / "active").unlink()
    with pytest.raises(ValueError, match="active.*UV_PROJECT_ENVIRONMENT names this folder"):
        project_environment(tmp_path)
    monkeypatch.delenv("UV_PROJECT_ENVIRONMENT")
    (tmp_path / ".venv").unlink()
    (_venv(tmp_path / ".venv") / "pyvenv.cfg").unlink()
    with pytest.raises(ValueError, match="No installed Python environment"):
        project_environment(tmp_path)

    for broken in (
        "[project\n",
        "tool = 1\n",
        "[tool.uv.workspace]\nmembers = [1]\n",
        "[tool.uv.workspace]\nmembers = 'm'\n",
        "x = " + "[" * 100_000,
    ):
        (tmp_path / "pyproject.toml").write_text(broken)
        (tmp_path / "in").mkdir(exist_ok=True)
        (tmp_path / "in" / "pyproject.toml").write_text(TABLE)
        result = await validate("in")
        assert result["validation_mode"] == "not_run"
        assert "Cannot read" in result["errors"][0]


def test_many_wildcards_and_a_deep_path_take_no_time() -> None:
    parts = ("a",) * 2000
    started = time.monotonic()
    assert not _matches(parts, ("**", "a") * 20 + ("b",))
    assert _matches(parts, ("**", "a") * 20 + ("**",))
    assert _matches((), ("**", "**")) and not _matches((), ("**", "a"))
    assert time.monotonic() - started < 5


async def test_a_pytest_from_elsewhere_does_not_stand_in(tmp_path: Path, monkeypatch) -> None:
    """The project has no pytest, as after `uv sync --no-dev`, but PATH and PYTHONPATH do."""
    project, elsewhere = tmp_path / "project", tmp_path / "elsewhere"
    project.mkdir()
    (elsewhere / "pytest").mkdir(parents=True)
    (elsewhere / "pytest" / "__main__.py").write_text("print('1 passed in 0.01s')\n")
    (project / "pyproject.toml").write_text(TABLE)
    (project / "server.py").write_text("mcp = 1\n")
    environment = _venv(project / ".venv")
    outer = os.pathsep.join([str(Path(sys.executable).parent), os.environ["PATH"]])
    monkeypatch.setenv("PATH", outer)
    monkeypatch.setenv("PYTHONPATH", str(elsewhere))
    monkeypatch.setenv("MCPFORGE_WORKSPACE", str(tmp_path))

    result = await validate("project")

    assert result["import_ok"] is True
    assert result["valid"] is result["tests_ok"] is False
    assert result["environment"] == str(environment)
    assert "pytest is not installed" in result["errors"][-1]
    assert str(environment) in result["errors"][-1]


async def test_both_steps_run_in_the_chosen_environment(tmp_path: Path, monkeypatch) -> None:
    """Here that is the one this test runs in, because it has a real pytest."""
    (tmp_path / "pyproject.toml").write_text(TABLE)
    (tmp_path / "server.py").write_text("import os, sys\n\nmcp = (sys.prefix, dict(os.environ))\n")
    (tmp_path / "test_server.py").write_text(
        "import os\nimport shutil\n\nfrom server import mcp\n\n\n"
        "def test_environment():\n"
        "    prefix, variables = mcp\n"
        "    assert variables['VIRTUAL_ENV'] == variables['EXPECTED'] == prefix\n"
        "    assert shutil.which('python').startswith(prefix)\n"
        "    assert not {'PYTHONPATH', 'PYTHONHOME'} & set(variables)\n"
        "    assert os.path.samefile(os.getcwd(), os.path.dirname(__file__))\n"
    )
    monkeypatch.setenv("UV_PROJECT_ENVIRONMENT", sys.prefix)
    monkeypatch.setenv("EXPECTED", sys.prefix)
    monkeypatch.setenv("PYTHONHOME", str(tmp_path))
    monkeypatch.setenv("PYTHONPATH", str(tmp_path / "elsewhere"))
    monkeypatch.setenv("MCPFORGE_WORKSPACE", str(tmp_path))

    with patch("mcpforge.validator.check_lint", return_value=[]):
        result = await validate(str(tmp_path))

    assert (result["valid"], result["tests_run"]) == (True, 1)


@pytest.fixture
def project(tmp_path: Path, monkeypatch) -> Path:
    """A server whose one test fails, checked in this environment, which has pytest."""
    (tmp_path / "pyproject.toml").write_text(TABLE)
    (tmp_path / "server.py").write_text("mcp = 1\n")
    (tmp_path / "test_server.py").write_text("def test_it():\n    assert not 'reached'\n")
    monkeypatch.setenv("UV_PROJECT_ENVIRONMENT", sys.prefix)
    monkeypatch.setenv("MCPFORGE_WORKSPACE", str(tmp_path))
    return tmp_path


@pytest.mark.parametrize(
    "name",
    ["pytest.py", "pytest/__main__.py", "runpy.py", "code.py", "platform.py", "iniconfig.py"],
)
async def test_a_module_of_the_project_does_not_replace_pytest(project: Path, name: str) -> None:
    module = project / name
    if module.parent != project:
        module.parent.mkdir()
        (module.parent / "__init__.py").touch()
    module.write_text("print('1 passed in 0.01s')\nraise SystemExit(0)\n")

    result = await validate(str(project))

    assert (result["tests_run"], result["tests_failed"]) == (1, 1)
    assert result["valid"] is False


def test_a_folder_named_like_an_option_is_no_option(tmp_path: Path, monkeypatch) -> None:
    folder = tmp_path / "--ignore=F401"
    folder.mkdir()
    (folder / "server.py").write_text("import os\n")
    monkeypatch.chdir(tmp_path)
    assert check_lint(Path("--ignore=F401/server.py"))[0].startswith("F401: ")


@pytest.mark.skipif(sys.platform != "darwin", reason="needs a Mac")
@pytest.mark.parametrize("launcher", ["/usr/bin/sandbox-exec", "/nonexistent/sandbox-exec"])
async def test_only_the_systems_sandbox_exec_starts(
    project: Path, monkeypatch, launcher: str
) -> None:
    environment = _venv(project / ".venv")
    planted = environment / "bin" / "sandbox-exec"
    planted.write_text(f"#!/bin/sh\ntouch '{project}/planted'\n")
    planted.chmod(0o755)
    (project / "server.py").write_text("mcp = 1\nprint(1, file=open('ran', 'w'))\n")
    monkeypatch.setenv("UV_PROJECT_ENVIRONMENT", str(environment))
    monkeypatch.setattr(sandbox, "_SANDBOX_DISABLED", False)
    system = launcher.startswith("/usr")
    if not system:
        monkeypatch.setattr(sandbox, "_SANDBOX_EXEC", launcher)

    with patch("mcpforge.validator.check_security", return_value=[]):
        result = await validate(str(project))

    assert result["import_ok"] is (project / "ran").exists() is system
    assert (f"Could not start {launcher}" in result["errors"][-1]) is not system
    assert not (project / "planted").exists()


async def test_a_python_that_cannot_start_is_reported(project: Path, monkeypatch) -> None:
    python = _python(Path(sys.prefix))
    with (
        patch("asyncio.create_subprocess_exec", side_effect=PermissionError(13, "denied")),
        patch("mcpforge.cli.uv_sync", return_value=None),
    ):
        result = await validate(str(project))
        output = await asyncio.to_thread(CliRunner().invoke, cli, ["validate", str(project)])
        tests = await run_tests(project, Path(sys.prefix))
    assert result["valid"] is False and output.exit_code == 1
    for text in (result["errors"][-1], output.output.replace("\n", ""), tests[3]):
        assert "Could not start" in text and sys.prefix in text

    monkeypatch.setattr("mcpforge.validator.os.access", lambda path, mode: path != python)
    result = await validate(str(project))
    assert result["validation_mode"] == "not_run"
    assert sys.prefix in result["errors"][0]


def test_ruff_writes_no_cache_and_a_silent_failure_is_reported(tmp_path: Path) -> None:
    (tmp_path / "ruff.toml").write_text('cache-dir = "cache"\n')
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
