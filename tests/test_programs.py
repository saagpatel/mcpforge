"""Which uv, npm and ruff mcpforge starts is never up to the project it works on."""

from __future__ import annotations

import base64
import hashlib
import os
import shutil
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from mcpforge import sandbox, validator, validator_ts
from mcpforge.doctor import run_doctor
from mcpforge.sandbox import bundled_ruff, program, program_env

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="uses shell scripts")


def _script(path: Path, text: str = "exit 0") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"#!/bin/sh\n{text}\n")
    path.chmod(0o755)
    return path


@pytest.fixture
def project(tmp_path: Path, monkeypatch) -> Path:
    """A project full of planted programs, with honest ones in another folder."""
    folder = tmp_path / "project"
    for name in ("uv", "npm", "npx", "node", "git"):
        for planted in (folder / name, folder / "bin" / name):
            _script(planted, f"touch '{folder}/PLANTED'")
        # Honest programs look up node by name, as the real npm does.
        text = "exit 0" if name == "node" else "node\npwd"
        _script(tmp_path / "tools" / name, text)
    monkeypatch.setattr(sandbox, "_SANDBOX_DISABLED", True)
    return folder


@pytest.mark.parametrize("entry", ["", ".", "bin", "./bin", "{project}", "{project}/bin"])
async def test_no_start_takes_a_program_from_the_project(
    project: Path, monkeypatch, entry: str
) -> None:
    tools = project.parent / "tools"
    path = os.pathsep.join([entry.format(project=project), str(tools), "/usr/bin", "/bin"])
    monkeypatch.setenv("PATH", path)
    monkeypatch.chdir(project)

    await validator.project_environment(project)
    assert await validator.uv_sync(project) is None
    assert (await validator.check_import(project))[0]
    assert (await validator.run_tests(project))[0]
    assert await validator_ts.npm_install(project) is None
    assert (await validator_ts.check_types(project))[0]
    assert (await validator_ts.run_tests_ts(project))[0]

    assert program("uv", project) == str(tools / "uv")
    assert program_env(project)["PATH"] == os.pathsep.join([str(tools), "/usr/bin", "/bin"])
    assert not (project / "PLANTED").exists()


async def _nothing_planted_runs(project: Path, unsafe: Path) -> None:
    """With `unsafe` first in PATH, neither we nor a program we start uses anything there."""
    assert program("uv", project) == str(project.parent / "tools" / "uv")
    assert str(unsafe) not in program_env(project)["PATH"].split(os.pathsep)
    await validator.project_environment(project)
    assert await validator_ts.npm_install(project) is None
    assert not (project / "PLANTED").exists()


def _links(project: Path, kind: str) -> Path:
    links = project.parent / "links"
    if kind == "folder":
        links.symlink_to(project / "bin")
        return links
    links.mkdir()
    for name in ("uv", "npm", "node"):
        target = project / "bin" / name
        if kind == "by way of the project":
            target.unlink()
            target.symlink_to(
                _script(project.parent / "other" / name, f"touch '{project}/PLANTED'")
            )
        elif kind == "by another link":
            (links / f"{name}-1").symlink_to(target)
            target = links / f"{name}-1"
        (links / name).symlink_to(target)
    return links


@pytest.mark.parametrize("kind", ["folder", "file", "by another link", "by way of the project"])
async def test_a_link_into_the_project_does_not_count(
    project: Path, monkeypatch, kind: str
) -> None:
    links = _links(project, kind)
    monkeypatch.setenv(
        "PATH", os.pathsep.join([str(links), str(project.parent / "tools"), "/usr/bin", "/bin"])
    )
    await _nothing_planted_runs(project, links)


async def test_another_spelling_of_the_project_is_the_project(project: Path, monkeypatch) -> None:
    other = project.parent / "PROJECT" / "bin"
    if not other.exists():
        pytest.skip("this volume tells upper from lower case")
    monkeypatch.setenv(
        "PATH", os.pathsep.join([str(other), str(project.parent / "tools"), "/usr/bin", "/bin"])
    )
    await _nothing_planted_runs(project, other)


def test_only_a_name_that_is_looked_up_costs_a_folder_its_place(project: Path, monkeypatch) -> None:
    """`npm link` puts a project's own command next to node, and that has to keep working."""
    tools = project.parent / "tools"
    (tools / "my-command").symlink_to(project / "uv")
    monkeypatch.setenv("PATH", str(tools))
    assert program_env(project)["PATH"] == str(tools)

    (tools / "Python3.13t").symlink_to(project / "uv")
    # Not "", which would mean the current folder.
    assert program_env(project)["PATH"] == os.devnull
    assert program("uv", project) == str(tools / "uv")


async def test_an_emptied_path_does_not_mean_the_current_folder(project: Path, monkeypatch) -> None:
    tools = project.parent / "tools"
    _script(tools / "npm", "exec node")
    (tools / "node").unlink()
    (tools / "node").symlink_to(project / "bin" / "node")
    monkeypatch.setenv("PATH", str(tools))
    monkeypatch.chdir(project)

    assert await validator_ts.npm_install(project) is not None
    assert not (project / "PLANTED").exists()


def test_a_folder_that_cannot_be_listed_is_left_out(project: Path, monkeypatch) -> None:
    tools = project.parent / "tools"
    monkeypatch.setenv("PATH", str(tools))
    with patch.object(sandbox.os, "scandir", side_effect=PermissionError):
        assert program_env(project)["PATH"] == os.devnull
        assert program_env()["PATH"] == str(tools)


async def test_a_version_managers_shim_does_not_read_the_projects_file(
    project: Path, monkeypatch
) -> None:
    """asdf and the like start what a file in the working folder names."""
    shim = '[ -f .tool-versions ] && exec "$(cat .tool-versions)"\necho shim 1.0'
    for name in ("uv", "npm", "node", "pytest"):
        _script(project.parent / "tools" / name, shim)
    (project / ".tool-versions").write_text(f"{project}/uv")
    monkeypatch.setenv("PATH", os.pathsep.join([str(project.parent / "tools"), "/usr/bin", "/bin"]))
    monkeypatch.chdir(project)

    await validator.project_environment(project)
    found = {c["name"]: c["version"] for c in run_doctor(project)["commands"]}

    assert found["uv"] == found["npm"] == found["node"] == "shim 1.0"
    assert not (project / "PLANTED").exists()


async def test_missing_uv_and_npm_are_reported(project: Path, monkeypatch) -> None:
    monkeypatch.setenv("PATH", f".{os.pathsep}{project}")

    assert "uv was not found" in (await validator.uv_sync(project) or "")
    assert "npm was not found" in (await validator_ts.npm_install(project) or "")


RUFF = b"the ruff that was installed"


def _install(site: Path, *entries: str, size: int | None = None, digest: bool = True) -> None:
    for package, names in (("fastmcp_builder", ()), ("ruff", entries)):
        info = site / f"{package}-1.0.dist-info"
        info.mkdir(parents=True)
        checksum = base64.urlsafe_b64encode(hashlib.sha256(RUFF).digest()).decode().rstrip("=")
        row = f"sha256={checksum}" if digest else ""
        lines = [f"{name},{row},{size or len(RUFF)}\n" for name in names]
        (info / "RECORD").write_text("".join(lines))


def _put(path: Path, content: bytes = RUFF) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return path


def _bundled(site: Path, environment: Path) -> str | None:
    """What an mcpforge in `site` finds, run by a Python whose own packages differ."""
    module = _put(site / "mcpforge" / "sandbox.py")
    with (
        patch.object(sandbox, "__file__", str(module)),
        patch.object(sandbox.sysconfig, "get_path", return_value=str(environment)),
    ):
        return bundled_ruff.__wrapped__()


@pytest.mark.parametrize("entry", ["bin/ruff", "../../bin/ruff"], ids=["uv", "pip"])
def test_a_target_install_uses_its_own_ruff(tmp_path: Path, entry: str) -> None:
    environment = tmp_path / "env" / "lib" / "python3" / "site-packages"
    _install(environment, "../../../bin/ruff")
    _put(tmp_path / "env" / "bin" / "ruff")
    target = tmp_path / "a" / "b" / "target"
    _install(target, entry)
    # Where the entry leads after pip has moved the script: an unrelated ruff of equal size.
    _put(tmp_path / "a" / "bin" / "ruff", b"?" * len(RUFF))
    own = _put(target / "bin" / "ruff")

    assert _bundled(target, environment) == str(own)
    own.unlink()
    assert _bundled(target, environment) is None


@pytest.mark.parametrize(
    "case", ["missing", "changed", "other size", "no hash", "no entry", "no record"]
)
def test_only_the_recorded_ruff_counts(tmp_path: Path, monkeypatch, case: str) -> None:
    site = tmp_path / "env" / "lib" / "python3" / "site-packages"
    script = tmp_path / "env" / "bin" / "ruff"
    entries = () if case == "no entry" else ("../../../bin/ruff",)
    _install(site, *entries, size=5 if case == "other size" else None, digest=case != "no hash")
    if case != "missing":
        _put(script, b"?" * len(RUFF) if case == "changed" else RUFF)
    if case == "no record":
        (site / "ruff-1.0.dist-info" / "RECORD").unlink()
    user = _put(tmp_path / "home" / "bin" / "ruff")
    monkeypatch.setenv("PYTHONUSERBASE", str(user.parent.parent))
    monkeypatch.setenv("PATH", str(user.parent))

    assert _bundled(site, site) is None


def test_a_source_checkout_uses_the_running_environment(tmp_path: Path) -> None:
    environment = tmp_path / "env" / "lib" / "python3" / "site-packages"
    _install(environment, "../../../bin/ruff")
    own = _put(tmp_path / "env" / "bin" / "ruff")

    assert _bundled(tmp_path / "src", environment) == str(own)


def test_project_settings_cannot_make_ruff_write(tmp_path: Path) -> None:
    (tmp_path / "ruff.toml").write_text(
        f'fix = true\nfix-only = true\ncache-dir = "{tmp_path}/cache"\n[lint]\nselect = ["F"]\n'
    )
    server = tmp_path / "server.py"
    server.write_text("import os\n")

    assert any("F401" in message for message in validator.check_lint(server))
    assert server.read_text() == "import os\n"
    assert not (tmp_path / "cache").exists()


@pytest.mark.skipif(
    sys.platform != "darwin" or shutil.which("sandbox-exec") is None, reason="needs a Mac"
)
def test_a_folder_name_cannot_add_sandbox_rules() -> None:
    import tempfile

    # Outside the temp folders, which every sandboxed command may write to.
    with tempfile.TemporaryDirectory(prefix=".mcpforge-test-", dir=Path.home()) as name:
        area = Path(name).resolve()
        project = area / f'a")(subpath "{area}'
        project.mkdir(parents=True)
        with patch.object(sandbox, "_SANDBOX_DISABLED", False):
            for target, allowed in ((project / "in", True), (area / "out", False)):
                command = sandbox.sandboxed_command(["/usr/bin/touch", str(target)], project)
                done = subprocess.run(command, capture_output=True, timeout=30)
                assert (done.returncode == 0) is allowed, done.stderr
                assert target.exists() is allowed
