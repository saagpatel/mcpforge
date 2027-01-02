"""How mcpforge starts ruff: which one, with which settings, and that it writes nothing."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest
import ruff

from mcpforge import sandbox
from mcpforge.doctor import _bundled_ruff
from mcpforge.validator import check_lint

# The user's own configuration could leave it out.
SELECT = 'lint.select = ["F401"]\n'


@pytest.mark.parametrize(
    "settings",
    ["fix = true", "fix-only = true", "fix = true\nunsafe-fixes = true", 'extend = "other.toml"'],
)
def test_the_projects_ruff_settings_change_no_file(
    tmp_path: Path, monkeypatch, settings: str
) -> None:
    (tmp_path / "ruff.toml").write_text(settings + "\n" + SELECT)
    (tmp_path / "other.toml").write_text(
        "fix = true\nfix-only = true\nunsafe-fixes = true\n" + SELECT
    )
    server = tmp_path / "server.py"
    server.write_bytes(b"import os\n\nx = 1\n")
    monkeypatch.chdir(tmp_path)  # ruff takes these settings from the current folder

    assert check_lint(server)[0].startswith("F401: ")
    assert server.read_bytes() == b"import os\n\nx = 1\n"


def test_only_the_named_variables_reach_ruff(tmp_path: Path, monkeypatch) -> None:
    server, sentinel, planted = (tmp_path / n for n in ("server.py", "sentinel", "planted"))
    server.write_text("import os\n")
    (tmp_path / "ruff.toml").write_text(SELECT)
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


@pytest.mark.skipif(sys.platform == "win32", reason="the other list")
def test_the_variables_that_reach_ruff(monkeypatch) -> None:
    names = ["PATH", "HOME", "XDG_CONFIG_HOME", "XDG_CACHE_HOME", "TMPDIR", "LANG", "NO_COLOR"]
    windows = ["SYSTEMROOT", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "TEMP", "TMP", "PATHEXT"]
    monkeypatch.setattr(os, "environ", dict.fromkeys([*names, *windows, "LC_ALL", "LCD"], "x"))
    assert sorted(sandbox.ruff_env()) == sorted([*names, "LC_ALL"])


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
    (tmp_path / "ruff.toml").write_text(SELECT)
    server = tmp_path / "server.py"
    server.write_text("import os\n")

    installed = Path(pytest.__file__).parent.parent / "mcpforge" / "sandbox.py"
    with patch.object(sandbox, "__file__", str(installed)), patch.object(sys, "executable", python):
        assert check_lint(server)[0].startswith("F401: ")
    assert not (tmp_path / "ran").exists()
    assert sandbox.ruff_command()[1] == "-I"


@pytest.fixture
def bare(tmp_path: Path, monkeypatch) -> Path:
    """mcpforge in a folder of its own, with a Python that has no ruff. Returns that folder."""
    command = ["uv", "venv", "-q", "--python", sys.executable, str(tmp_path / "bare")]
    subprocess.run(command, check=True, timeout=60)
    program = "Scripts/python.exe" if sys.platform == "win32" else "bin/python"
    monkeypatch.setattr(sys, "executable", str(tmp_path / "bare" / program))
    folder = tmp_path / "installed"
    folder.mkdir()
    monkeypatch.setattr(sandbox, "__file__", str(folder / "mcpforge" / "sandbox.py"))
    return folder


def _stand_in(packages: Path, name: str) -> None:
    (packages / "ruff").mkdir(parents=True)
    (packages / "ruff" / "__init__.py").touch()
    (packages / "ruff" / "__main__.py").write_text(f"raise SystemExit('{name}')\n")


def test_ruff_is_taken_from_beside_mcpforge_and_not_from_the_home_folder(
    tmp_path: Path, bare: Path, monkeypatch
) -> None:
    """Beside it, as after `pip install --user` and `--target`; HOME can be in a project."""
    home, server = tmp_path / "project", tmp_path / "server.py"
    server.write_text("import os\n")
    for name in ("HOME", "USERPROFILE", "APPDATA", "PYTHONUSERBASE"):
        monkeypatch.setenv(name, str(home))
    monkeypatch.chdir(tmp_path)
    show = [sys.executable, "-c", "import site; print(site.getusersitepackages())"]
    for without in (None, "PYTHONUSERBASE"):
        if without:
            monkeypatch.delenv(without)
        packages = Path(subprocess.check_output(show, text=True, timeout=60).strip())
        assert packages.is_relative_to(home)
        _stand_in(packages, "planted")

    assert check_lint(server) == [sandbox.RUFF_MISSING]
    assert _bundled_ruff() == {
        "name": "ruff",
        "ok": False,
        "path": sys.executable,
        "version": "",
        "detail": sandbox.RUFF_MISSING,
    }
    _stand_in(bare, "beside")
    assert check_lint(server, show_output=True) == ["beside"]


@pytest.mark.skipif(sys.platform == "win32", reason="the user's programs are elsewhere there")
def test_a_ruff_program_in_the_home_folder_is_not_started(
    tmp_path: Path, bare: Path, monkeypatch
) -> None:
    """ruff's module is there, but its program is not."""
    if (Path(sys.base_prefix) / "bin" / "ruff").exists():
        pytest.skip("the Python in use has a ruff of its own, which is a trusted place")
    module = Path(ruff.__file__).parent
    shutil.copytree(module, bare / "ruff", ignore=shutil.ignore_patterns("__pycache__"))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    for name in ("PYTHONUSERBASE", "PYTHONPATH"):
        monkeypatch.delenv(name, raising=False)

    def ask(code: str) -> str:
        command = [sys.executable, "-c", code]
        return subprocess.check_output(command, cwd=bare, text=True, timeout=60).strip()

    user = "sysconfig.get_path('scripts', scheme=sysconfig.get_preferred_scheme('user'))"
    planted = Path(ask(f"import sysconfig; print({user})")) / "ruff"
    planted.parent.mkdir(parents=True)
    planted.symlink_to(shutil.which("true"))  # it would find no error
    unchanged = ask("import ruff; print(ruff.find_ruff_bin())")
    if Path(unchanged) != planted:
        pytest.skip(f"this Python has a ruff of its own: {unchanged}")
    (tmp_path / "server.py").write_text("import os\n")
    assert check_lint(tmp_path / "server.py") == [sandbox.RUFF_MISSING]
    assert _bundled_ruff()["detail"] == sandbox.RUFF_MISSING


@pytest.mark.parametrize(("platform", "usual"), [("win32", "nt"), ("linux", "posix_prefix")])
def test_the_users_folder_is_never_searched_for_ruff(
    tmp_path: Path, platform: str, usual: str
) -> None:
    """ruff's module asks sysconfig for the user's scheme; HOME or APPDATA would choose it."""
    (tmp_path / "ruff").mkdir()
    (tmp_path / "ruff" / "__init__.py").touch()
    (tmp_path / "ruff" / "__main__.py").write_text(
        "import sysconfig\nprint(sysconfig.get_preferred_scheme('user'))\n"
    )
    imports, rest = sandbox._RUN_RUFF.split("\n", 1)
    code = f"{imports}\nsys.platform = {platform!r}\n{rest}"
    run = subprocess.run(
        [sys.executable, "-I", "-B", "-c", code, str(tmp_path)],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert run.stdout.strip() == usual, run.stderr


def test_a_link_keeps_its_name_for_the_projects_rules(tmp_path: Path) -> None:
    (tmp_path / "ruff.toml").write_text(
        SELECT + 'lint.per-file-ignores = { "server.py" = ["F401"] }\n'
    )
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
    (tmp_path / "ruff.toml").write_text(SELECT)
    monkeypatch.chdir(tmp_path)
    assert check_lint(Path("--ignore=F401/server.py"))[0].startswith("F401: ")


def test_ruff_writes_no_cache_and_a_silent_failure_is_reported(tmp_path: Path) -> None:
    (tmp_path / "ruff.toml").write_text('cache-dir = "cache"\n')
    server = tmp_path / "server.py"
    server.write_text("x = 1\n")
    assert check_lint(server) == []
    assert not (tmp_path / "cache").exists()

    for status, output, error, message in (
        (-9, "", "", "ruff exited with status -9"),
        (2, "[]", "ruff failed\n", "ruff failed"),
        (2, "[]", "", "ruff exited with status 2"),
    ):
        failed = subprocess.CompletedProcess([], status, stdout=output, stderr=error)
        with patch("mcpforge.validator.subprocess.run", return_value=failed):
            assert check_lint(server, show_output=True) == [message]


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
