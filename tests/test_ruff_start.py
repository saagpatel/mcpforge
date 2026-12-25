"""How mcpforge starts ruff: which one, with which settings, and that it writes nothing."""

from __future__ import annotations

import os
import site
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from mcpforge import sandbox
from mcpforge.doctor import _bundled_ruff
from mcpforge.validator import check_lint


@pytest.mark.parametrize(
    "settings",
    ["fix = true", "fix-only = true", "fix = true\nunsafe-fixes = true", 'extend = "other.toml"'],
)
def test_the_projects_ruff_settings_change_no_file(
    tmp_path: Path, monkeypatch, settings: str
) -> None:
    (tmp_path / "ruff.toml").write_text(settings + "\n")
    (tmp_path / "other.toml").write_text("fix = true\nfix-only = true\nunsafe-fixes = true\n")
    server = tmp_path / "server.py"
    server.write_bytes(b"import os\n\nx = 1\n")
    monkeypatch.chdir(tmp_path)  # ruff takes these settings from the current folder

    assert check_lint(server)[0].startswith("F401: ")
    assert server.read_bytes() == b"import os\n\nx = 1\n"


def test_only_the_named_variables_reach_ruff(tmp_path: Path, monkeypatch) -> None:
    server, sentinel, planted = (tmp_path / n for n in ("server.py", "sentinel", "planted"))
    server.write_text("import os\n")
    sentinel.write_bytes(b"kept")
    planted.mkdir()
    code = "open('ran', 'w').close()\nbuild_time_vars = {}\n"
    (planted / "planted_data.py").write_text(code)
    monkeypatch.chdir(tmp_path)
    settings = {
        "_PYTHON_SYSCONFIGDATA_PATH": "planted",
        "_PYTHON_SYSCONFIGDATA_NAME": "planted_data",
        "PYTHONUSERBASE": "planted",
        "RUFF_OUTPUT_FILE": str(sentinel),
        "SOMETHING_ELSE": "1",
    }
    for name, value in settings.items():
        monkeypatch.setenv(name, value)

    assert check_lint(server)[0].startswith("F401: ")
    assert _bundled_ruff()["version"].startswith("ruff ")
    assert sentinel.read_bytes() == b"kept"
    assert not (tmp_path / "ran").exists()
    assert "PATH" in sandbox.ruff_env() and not set(settings) & set(sandbox.ruff_env())


@pytest.mark.skipif(sys.platform == "win32", reason="another folder there")
def test_the_users_own_ruff_configuration_still_applies(tmp_path: Path, monkeypatch) -> None:
    server, settings = tmp_path / "server.py", tmp_path / "home" / ".config" / "ruff"
    server.write_text("import os\n")
    settings.mkdir(parents=True)
    (settings / "ruff.toml").write_text('lint.ignore = ["F401"]\n')
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    (tmp_path / "empty").mkdir()
    monkeypatch.setenv("HOME", str(tmp_path / "empty"))
    monkeypatch.chdir(tmp_path)
    assert check_lint(server)[0].startswith("F401: ")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    assert check_lint(server) == []


def test_no_python_setting_runs_code_before_ruff(tmp_path: Path, monkeypatch) -> None:
    """With the Python below this environment, because an environment has no user packages."""
    python = getattr(sys, "_base_executable", sys.executable)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PYTHONUSERBASE", "base")
    monkeypatch.delenv("PYTHONNOUSERSITE", raising=False)
    show = [python, "-c", "import site; print(site.getusersitepackages())"]
    packages = Path(subprocess.check_output(show, text=True, timeout=60).strip())
    packages.mkdir(parents=True)
    (packages / "planted.pth").write_text("import pathlib; pathlib.Path('ran').touch()\n")
    subprocess.run([python, "-c", ""], check=True, timeout=60)
    assert (tmp_path / "ran").exists()  # so it does run where nothing keeps it out
    (tmp_path / "ran").unlink()
    server = tmp_path / "server.py"
    server.write_text("import os\n")

    installed = Path(pytest.__file__).parent.parent / "mcpforge" / "sandbox.py"
    with patch.object(sandbox, "__file__", str(installed)), patch.object(sys, "executable", python):
        assert check_lint(server)[0].startswith("F401: ")
    assert not (tmp_path / "ran").exists()
    assert sandbox.ruff_command()[1] == "-I"


def _stand_in(python: str, base: Path, variable: str) -> None:
    """A ruff in the user's packages below `base`, that only says its folder's name."""
    environment = {**os.environ, variable: str(base)}
    if variable == "HOME":  # on Windows, these two take its place
        environment.update(USERPROFILE=str(base), APPDATA=str(base))
        environment.pop("PYTHONUSERBASE", None)
    show = [python, "-c", "import site; print(site.getusersitepackages())"]
    packages = subprocess.check_output(show, env=environment, text=True, timeout=60).strip()
    assert packages.startswith(str(base))
    ruff = Path(packages) / "ruff"
    ruff.mkdir(parents=True)
    (ruff / "__init__.py").touch()
    (ruff / "__main__.py").write_text(f"raise SystemExit('{base.name}')\n")


def test_a_ruff_in_the_users_packages_is_found(tmp_path: Path, monkeypatch) -> None:
    """As after `pip install --user -e`, where mcpforge itself is in another folder."""
    command = ["uv", "venv", "-q", "--python", sys.executable, str(tmp_path / "bare")]
    subprocess.run(command, check=True, timeout=60)
    program = "Scripts/python.exe" if sys.platform == "win32" else "bin/python"
    python = str(tmp_path / "bare" / program)
    _stand_in(python, tmp_path / "home", "HOME")
    _stand_in(python, tmp_path / "planted", "PYTHONUSERBASE")
    server = tmp_path / "server.py"
    server.touch()
    monkeypatch.setattr(sys, "executable", python)
    monkeypatch.setattr(sandbox, "__file__", str(tmp_path / "src" / "mcpforge" / "sandbox.py"))
    monkeypatch.setattr(site, "ENABLE_USER_SITE", True)
    monkeypatch.setenv("PYTHONUSERBASE", str(tmp_path / "planted"))
    monkeypatch.chdir(tmp_path)
    for home, found in ((str(tmp_path / "home"), "home"), ("home", "ruff unavailable")):
        for name in ("HOME", "USERPROFILE", "APPDATA"):
            monkeypatch.setenv(name, home)
        assert check_lint(server)[0].startswith(found)
    monkeypatch.setattr(site, "ENABLE_USER_SITE", False)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    assert check_lint(server)[0].startswith("ruff unavailable")


def test_a_python_started_with_another_user_folder_does_not_take_its_ruff(tmp_path: Path) -> None:
    python = getattr(sys, "_base_executable", sys.executable)
    _stand_in(python, tmp_path / "planted", "PYTHONUSERBASE")
    (tmp_path / "server.py").write_text("import os\n")
    code = (
        "import site; from pathlib import Path; from mcpforge.validator import check_lint; "
        "print(site.ENABLE_USER_SITE, site.USER_SITE, check_lint(Path('server.py')))"
    )
    folders = [Path(sandbox.__file__).parent.parent, Path(pytest.__file__).parent.parent]
    environment = {
        **os.environ,
        "PYTHONUSERBASE": str(tmp_path / "planted"),
        "PYTHONPATH": os.pathsep.join(map(str, folders)),
    }
    environment.pop("PYTHONNOUSERSITE", None)
    command = [python, "-c", code]
    shown = subprocess.check_output(
        command, cwd=tmp_path, env=environment, text=True, timeout=60
    ).split(" ", 2)
    assert shown[0] == "True" and shown[1].startswith(str(tmp_path / "planted"))
    assert "planted" not in shown[2]


def test_a_link_keeps_its_name_for_the_projects_rules(tmp_path: Path) -> None:
    (tmp_path / "ruff.toml").write_text('lint.per-file-ignores = { "server.py" = ["F401"] }\n')
    (tmp_path / "real.py").write_text("import os\n")
    try:
        (tmp_path / "server.py").symlink_to("real.py")
    except OSError:
        pytest.skip("creating links is not allowed here")
    assert check_lint(tmp_path / "real.py")[0].startswith("F401: ")
    assert check_lint(tmp_path / "server.py") == []


def test_a_folder_named_like_an_option_is_no_option(tmp_path: Path, monkeypatch) -> None:
    folder = tmp_path / "--ignore=F401"
    folder.mkdir()
    (folder / "server.py").write_text("import os\n")
    monkeypatch.chdir(tmp_path)
    assert check_lint(Path("--ignore=F401/server.py"))[0].startswith("F401: ")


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
    assert not list(tmp_path.rglob("__pycache__"))
