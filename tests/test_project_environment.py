"""Which environment validation runs in, and that it runs in no other."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from click.testing import CliRunner

from mcpforge import sandbox, validator
from mcpforge.cli import cli
from mcpforge.mcp_server import validate
from mcpforge.validator import (
    NO_PYTEST,
    _matches,
    _python,
    check_import,
    project_environment,
    run_tests,
    uv_sync,
    validate_server,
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
    (folder / "server.py").touch()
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
    (tmp_path / "server.py").touch()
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
        (tmp_path / "in" / "server.py").touch()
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
    assert result["errors"] == [NO_PYTEST] and "test_output" not in result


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


def _packages(prefix: Path) -> Path:
    return prefix / Path(pytest.__file__).parent.parent.relative_to(sys.prefix)


def _link_pytest(target: Path) -> None:
    """Install this environment's packages, pytest among them, into another folder."""
    target.mkdir(parents=True, exist_ok=True)
    for path in _packages(Path(sys.prefix)).iterdir():
        if path.suffix != ".pth" and not (target / path.name).exists():
            (target / path.name).symlink_to(path)


@pytest.mark.parametrize("installed", [False, True])
async def test_the_installed_pytest_runs_and_no_other(
    project: Path, monkeypatch, installed: bool
) -> None:
    """The project is on the module path by its full name, as an editable one is."""
    environment = _venv(project / ".venv")
    monkeypatch.setenv("UV_PROJECT_ENVIRONMENT", str(environment))
    for name in ("pytest.py", "runpy.py", "csv.py"):
        (project / name).write_text("print('1 passed in 0.01s')\nraise SystemExit(0)\n")
    (_packages(environment) / "editable.pth").write_text(f"{project}\n")
    if installed:
        _link_pytest(_packages(environment))

    result = await validate(str(project))

    assert result["valid"] is False
    assert (result["tests_run"], result["tests_failed"]) == ((1, 1) if installed else (0, 0))
    assert (result.get("errors") == [NO_PYTEST]) is not installed


def _system_python(prefix: Path) -> Path:
    """A Python installation of its own: a copied program, the real standard library, and
    its own folder for packages, which is not the same on every system. Returns the
    program; pytest is installed."""
    library = Path(os.__file__).parent
    copied = prefix / library.relative_to(library.parent.parent)
    copied.mkdir(parents=True)
    for path in library.iterdir():
        if path.name not in ("site-packages", "dist-packages"):
            (copied / path.name).symlink_to(path)
    for path in library.parent.glob("libpython*"):
        shutil.copy(path, copied.parent)
    (prefix / "bin").mkdir()
    program = prefix / "bin" / library.name
    shutil.copy(Path(sys.executable).resolve(), program)
    show = [program, "-c", "import sysconfig; print(sysconfig.get_path('purelib'))"]
    asked = subprocess.run(show, capture_output=True, text=True, timeout=60)
    packages = Path(asked.stdout.strip())
    if asked.returncode or not packages.is_relative_to(prefix):
        pytest.skip(f"this Python cannot be copied: {packages} {asked.stderr[-200:]}")
    _link_pytest(packages)
    return program


@pytest.mark.skipif(sys.platform == "win32", reason="builds a Python out of links")
@pytest.mark.parametrize("source", ["user", "system"])
async def test_a_pytest_the_environment_only_inherits_does_not_count(
    project: Path, monkeypatch, source: str
) -> None:
    python = sys.executable
    if source == "system":
        python = str(_system_python(project / source))
    else:
        monkeypatch.setenv("PYTHONUSERBASE", str(project / source))
        _link_pytest(_packages(project / source))
    environment = project / ".venv"
    command = ["uv", "venv", "-q", "--system-site-packages", "--python", python, str(environment)]
    subprocess.run(command, check=True, timeout=60)
    monkeypatch.setenv("UV_PROJECT_ENVIRONMENT", str(environment))
    where = [str(_python(environment)), "-c", "import pytest; print(pytest.__file__)"]
    seen = subprocess.run(where, capture_output=True, text=True, timeout=60)
    assert seen.stdout.startswith(str(project / source)), seen.stderr

    result = await validate(str(project))

    assert (result["import_ok"], result["valid"], result["tests_run"]) == (True, False, 0)
    assert result["errors"] == [NO_PYTEST]
    assert (
        f"pytest is not installed in {environment} itself"
        in (await run_tests(project, environment))[3]
    )


# A child that inherits the output and keeps writing to a file, for 60 seconds at most.
CHILD = """
import os, subprocess, sys, time
code = '''
import os, time
end = time.monotonic() + 60
while time.monotonic() < end and not os.path.exists("stop"):
    print(1, file=open("ticks", "a"), flush=True)
    time.sleep(0.01)
'''
subprocess.Popen([sys.executable, "-c", code])
while not os.path.exists("ticks"):
    time.sleep(0.01)
"""


async def _grows(ticks: Path) -> bool:
    size = ticks.stat().st_size
    await asyncio.sleep(1)
    return ticks.stat().st_size > size


@pytest.mark.skipif(sys.platform == "win32", reason="there only the process itself is ended")
@pytest.mark.parametrize("step", ["import", "tests"])
@pytest.mark.parametrize("ending", ["finished", "timeout", "cancelled", "cancelled at the start"])
async def test_what_a_step_started_ends_with_it(
    project: Path, monkeypatch, step: str, ending: str
) -> None:
    environment, ticks = Path(sys.prefix), project / "ticks"
    for name in ("_IMPORT_TIMEOUT", "_TEST_TIMEOUT"):
        monkeypatch.setattr(validator, name, 10.0 if ending == "timeout" else 60.0)
    code = CHILD + ("" if ending == "finished" else "time.sleep(60)\n") + "mcp = 1\n"
    if step == "import":
        (project / "server.py").write_text(code)
        running = asyncio.create_task(check_import(project, environment))
    else:
        (project / "test_server.py").write_text(code + "def test_it(): pass\n")
        running = asyncio.create_task(run_tests(project, environment))

    def cancelled_before_the_process_is_known(*args, **options):
        process = subprocess.Popen(*args, **options)
        while not ticks.exists() and process.poll() is None:
            time.sleep(0.01)
        running.cancel()
        return process

    try:
        if ending == "cancelled at the start":
            monkeypatch.setattr(sandbox, "Popen", cancelled_before_the_process_is_known)
        if ending == "cancelled":
            while not ticks.exists() and not running.done():
                await asyncio.sleep(0.01)
            assert not running.done(), running.result()
            running.cancel()
        if ending.startswith("cancelled"):
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(running, 60)
        else:
            with patch.object(sandbox, "_end", wraps=sandbox._end) as end:
                result = await asyncio.wait_for(running, 60)
            assert result[0] is (ending == "finished"), result
            assert ("timed out after 10 seconds" in str(result[-1])) is (ending == "timeout")
            # After a normal end, the number can be somebody else's: nothing is signalled.
            assert end.called is (ending == "timeout")
        assert await _grows(ticks) is (ending == "finished")
    finally:
        (project / "stop").touch()
        running.cancel()
        await asyncio.gather(running, return_exceptions=True)


@pytest.mark.parametrize(
    ("platform", "files", "python", "folders", "marked"),
    [
        ("win32", ["Scripts/python.exe", "pyvenv.cfg"], "Scripts/python.exe", ["Scripts"], True),
        ("win32", ["python.exe"], "python.exe", ["", "Scripts"], False),
        ("linux", ["bin/python", "pyvenv.cfg"], "bin/python", ["bin"], True),
        ("linux", ["bin/python3"], "bin/python3", ["bin"], False),
    ],
)
def test_layouts_of_an_environment(
    tmp_path: Path,
    monkeypatch,
    platform: str,
    files: list,
    python: str,
    folders: list,
    marked: bool,
) -> None:
    for name in files:
        (tmp_path / name).parent.mkdir(exist_ok=True)
        (tmp_path / name).touch(0o755)
    monkeypatch.setattr(validator, "sys", SimpleNamespace(platform=platform))
    monkeypatch.setenv("UV_PROJECT_ENVIRONMENT", str(tmp_path))
    monkeypatch.setenv("VIRTUAL_ENV", "outer")
    monkeypatch.setenv("PATH", "users")

    assert project_environment(tmp_path) == tmp_path
    assert _python(tmp_path) == tmp_path / python
    variables = validator._environment_variables(tmp_path)
    assert variables["PATH"].split(os.pathsep) == [*(str(tmp_path / f) for f in folders), "users"]
    assert variables.get("VIRTUAL_ENV") == (str(tmp_path) if marked else None)


@pytest.mark.skipif(sys.platform == "win32", reason="builds a Python out of links")
async def test_the_environments_own_pytest_comes_before_the_users(
    project: Path, monkeypatch
) -> None:
    """In a plain Python, the user's packages come first on the module path."""
    system = project / "system"
    (system / "bin" / "python3").symlink_to(_system_python(system))
    users = _packages(project / "user") / "pytest"
    users.mkdir(parents=True)
    (users / "__init__.py").touch()
    (users / "__main__.py").write_text("print('1 passed in 0.01s')\n")
    monkeypatch.setenv("PYTHONUSERBASE", str(project / "user"))
    monkeypatch.setenv("UV_PROJECT_ENVIRONMENT", str(system))
    where = [str(_python(system)), "-c", "import pytest; print(pytest.__file__)"]
    seen = subprocess.run(where, capture_output=True, text=True, timeout=60)
    assert seen.stdout.startswith(str(users)), seen.stderr

    result = await validate(str(project))

    assert (result["tests_run"], result["tests_failed"]) == (1, 1)


@pytest.mark.parametrize("active", [True, False])
async def test_a_folder_without_a_project_on_the_command_line(
    project: Path, monkeypatch, active: bool
) -> None:
    (project / "pyproject.toml").unlink()
    (project / "test_server.py").write_text("def test_it(): pass\n")
    monkeypatch.delenv("UV_PROJECT_ENVIRONMENT")
    if active:
        monkeypatch.setenv("VIRTUAL_ENV", sys.prefix)
    for option in (["--json"], []):
        command = ["validate", str(project), *option]
        run = await asyncio.to_thread(CliRunner().invoke, cli, command)
        assert run.exit_code == (0 if active else 1), run.output
        if option:
            answer = json.loads(run.output)
    assert answer["valid"] is active
    assert answer["environment"] == (sys.prefix if active else "")
    if not active:
        assert f"No installed Python environment in {project / '.venv'}" in answer["errors"][0]
        assert "or activate yours" in answer["errors"][0]


async def test_a_server_that_may_not_be_read_is_a_result(project: Path) -> None:
    server = project / "server.py"
    server.chmod(0)
    if os.access(server, os.R_OK):
        pytest.skip("this user may read everything")
    result = await validate(str(project))
    with patch("mcpforge.cli.sync_project", return_value=None):
        command = ["validate", str(project), "--json"]
        run = await asyncio.to_thread(CliRunner().invoke, cli, command)
    for answer in (result, json.loads(run.output)):
        assert answer["validation_mode"] == "not_run"
        assert str(server) in answer["errors"][0]


@pytest.mark.parametrize("name", ["server.py", "src/server.ts"])
@pytest.mark.parametrize("kind", ["missing", "folder", "pipe"])
async def test_a_folder_without_a_usable_server_is_a_result(
    project: Path, monkeypatch, name: str, kind: str
) -> None:
    folder = project / "in"
    entry = folder / name
    entry.parent.mkdir(parents=True)
    if kind == "folder":
        entry.mkdir()
    elif kind == "pipe":
        if sys.platform == "win32":
            pytest.skip("no named pipes in folders")
        os.mkfifo(entry)
    reason = f"{entry} is not a regular file"
    if kind == "missing":
        reason = f"No server.py or src/server.ts found in {folder}"

    # Nothing else happens before: no environment is chosen and nothing is installed.
    with (
        patch("mcpforge.validator.project_environment", side_effect=AssertionError),
        patch("mcpforge.cli.sync_project", side_effect=AssertionError),
        patch("mcpforge.cli.validate_server_ts", side_effect=AssertionError),
        patch("mcpforge.mcp_server.validate_server_ts", side_effect=AssertionError),
    ):
        result = await asyncio.wait_for(validate("in"), 30)
        command = ["validate", str(folder), "--json"]
        output = await asyncio.to_thread(CliRunner().invoke, cli, command)
        direct = await validator.validate_server(folder)
    assert (result["validation_mode"], result["errors"]) == ("not_run", [reason])
    assert output.exit_code == 1 and json.loads(output.output)["error"] == reason
    assert direct.errors == [f"No server.py found in {folder}"]


def test_a_full_path_to_an_environment_needs_no_project(project: Path, monkeypatch) -> None:
    (project / "pyproject.toml").write_text("[broken\n")
    inner = project / "inner"
    inner.mkdir()
    (inner / "pyproject.toml").write_text(TABLE)
    assert project_environment(inner) == Path(sys.prefix)

    monkeypatch.setenv("UV_PROJECT_ENVIRONMENT", str(project / "none"))
    with pytest.raises(ValueError, match="none.*UV_PROJECT_ENVIRONMENT names this folder"):
        project_environment(inner)
    monkeypatch.setenv("UV_PROJECT_ENVIRONMENT", "relative")
    with pytest.raises(ValueError, match="Cannot read"):
        project_environment(inner)


async def test_a_server_that_cannot_be_read_is_a_result(project: Path) -> None:
    (project / "server.py").write_bytes(b"x = '\xff'\n")
    result = await validate(str(project))
    assert result["validation_mode"] == "not_run" and "not UTF-8" in result["errors"][0]

    (project / "server.py").write_text("x = " + "-" * 100_000 + "1\n")
    result = await validate_server(project)
    assert result.syntax_ok is False and "cannot parse" in result.errors[0]


async def test_a_python_that_cannot_start_is_reported(project: Path, monkeypatch) -> None:
    python = _python(Path(sys.prefix))
    with (
        patch("mcpforge.sandbox.Popen", side_effect=PermissionError(13, "denied")),
        patch("mcpforge.cli.sync_project", return_value=None),
    ):
        result = await validate(str(project))
        errors = (await validate_server(project)).errors
        output = await asyncio.to_thread(CliRunner().invoke, cli, ["validate", str(project)])
        tests = await run_tests(project, Path(sys.prefix))
    assert result["valid"] is False and output.exit_code == 1
    for text in (errors[-1], output.output.replace("\n", ""), tests[3]):
        assert "Could not start" in text and sys.prefix in text
    assert f"Environment: {sys.prefix}" in output.output

    monkeypatch.setattr("mcpforge.validator.os.access", lambda path, mode: path != python)
    result = await validate(str(project))
    assert result["validation_mode"] == "not_run"
    assert sys.prefix in result["errors"][0]
