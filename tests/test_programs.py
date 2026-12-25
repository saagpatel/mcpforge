"""Which uv, npm and ruff mcpforge starts is never up to the project it works on."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from mcpforge import sandbox, validator, validator_ts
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
        text = "exit 0" if name == "node" else "node\nexit 0"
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


def test_a_link_into_the_project_does_not_count(project: Path, monkeypatch) -> None:
    link = project.parent / "link"
    link.symlink_to(project / "bin")
    monkeypatch.setenv("PATH", str(link))

    with pytest.raises(FileNotFoundError, match="uv was not found"):
        program("uv", project)


async def test_missing_uv_and_npm_are_reported(project: Path, monkeypatch) -> None:
    monkeypatch.setenv("PATH", f".{os.pathsep}{project}")

    assert "uv was not found" in (await validator.uv_sync(project) or "")
    assert "npm was not found" in (await validator_ts.npm_install(project) or "")


def _install(site: Path, package: str, entry: str | None = None) -> None:
    info = site / f"{package}-1.0.dist-info"
    info.mkdir(parents=True)
    (info / "RECORD").write_text(f"{entry},sha256=x,1\n" if entry else "")


def _bundled(site: Path, environment: Path) -> str | None:
    """What an mcpforge in `site` finds, run by a Python whose own packages differ."""
    module = site / "mcpforge" / "sandbox.py"
    module.parent.mkdir(parents=True, exist_ok=True)
    module.touch()
    with (
        patch.object(sandbox, "__file__", str(module)),
        patch.object(sandbox.sysconfig, "get_path", return_value=str(environment)),
    ):
        return bundled_ruff()


@pytest.mark.parametrize("entry", ["bin/ruff", "../../bin/ruff"], ids=["uv", "pip"])
def test_a_target_install_uses_its_own_ruff(tmp_path: Path, entry: str) -> None:
    environment, target = tmp_path / "env" / "lib" / "python3" / "site-packages", tmp_path / "t"
    _install(environment, "ruff", "../../../bin/ruff")
    _script(tmp_path / "env" / "bin" / "ruff")
    _install(target, "fastmcp_builder")
    _install(target, "ruff", entry)
    own = _script(target / "bin" / "ruff")

    assert _bundled(target, environment) == str(own)
    own.unlink()
    assert _bundled(target, environment) is None


def test_another_ruff_is_no_replacement_for_a_missing_one(tmp_path: Path, monkeypatch) -> None:
    site = tmp_path / "env" / "lib" / "python3" / "site-packages"
    _install(site, "fastmcp_builder")
    user = _script(tmp_path / "home" / "bin" / "ruff")
    monkeypatch.setenv("PYTHONUSERBASE", str(user.parent.parent))
    monkeypatch.setenv("PATH", str(user.parent))
    # A ruff that merely lies in the scripts folder has no record either.
    _script(tmp_path / "env" / "bin" / "ruff")

    assert _bundled(site, site) is None


def test_a_source_checkout_uses_the_running_environment(tmp_path: Path) -> None:
    environment = tmp_path / "env" / "lib" / "python3" / "site-packages"
    _install(environment, "ruff", "../../../bin/ruff")
    own = _script(tmp_path / "env" / "bin" / "ruff")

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
