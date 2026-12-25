"""Tests for mcpforge sandbox module."""

import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

import pytest

from mcpforge.sandbox import UV_RUN, is_sandbox_enabled, sandboxed_command


class TestSandboxedCommand:
    def test_prepends_sandbox_exec_on_macos(self, tmp_path: Path):
        with (
            patch("mcpforge.sandbox._SANDBOX_DISABLED", False),
            patch("mcpforge.sandbox.sys") as mock_sys,
        ):
            mock_sys.platform = "darwin"
            cmd = sandboxed_command(["uv", "run", "python"], tmp_path)
            assert cmd[0] == "/usr/bin/sandbox-exec"
            assert cmd[3] == "-p"
            assert "uv" in cmd
            assert "run" in cmd
            assert "python" in cmd

    def test_passthrough_on_linux(self, tmp_path: Path):
        with (
            patch("mcpforge.sandbox._SANDBOX_DISABLED", False),
            patch("mcpforge.sandbox.sys") as mock_sys,
        ):
            mock_sys.platform = "linux"
            cmd = sandboxed_command(["uv", "run", "python"], tmp_path)
            assert cmd == ["uv", "run", "python"]

    def test_disabled_by_env_var(self, tmp_path: Path):
        with patch("mcpforge.sandbox._SANDBOX_DISABLED", True):
            cmd = sandboxed_command(["uv", "run", "python"], tmp_path)
            assert cmd == ["uv", "run", "python"]

    def test_profile_contains_output_dir(self, tmp_path: Path):
        with (
            patch("mcpforge.sandbox._SANDBOX_DISABLED", False),
            patch("mcpforge.sandbox.sys") as mock_sys,
        ):
            mock_sys.platform = "darwin"
            cmd = sandboxed_command(["uv", "run"], tmp_path)
            assert cmd[1:3] == ["-D", f"OUTPUT_DIR={tmp_path.resolve()}"]
            assert '(subpath (param "OUTPUT_DIR"))' in cmd[4]

    def test_profile_denies_network(self, tmp_path: Path):
        with (
            patch("mcpforge.sandbox._SANDBOX_DISABLED", False),
            patch("mcpforge.sandbox.sys") as mock_sys,
        ):
            mock_sys.platform = "darwin"
            cmd = sandboxed_command(["uv", "run"], tmp_path)
            profile = cmd[4]
            assert "(deny network*)" in profile

    def test_profile_allows_dev_null_writes(self, tmp_path: Path):
        with (
            patch("mcpforge.sandbox._SANDBOX_DISABLED", False),
            patch("mcpforge.sandbox.sys") as mock_sys,
        ):
            mock_sys.platform = "darwin"
            cmd = sandboxed_command(["uv", "run"], tmp_path)
            profile = cmd[4]
            assert '(literal "/dev/null")' in profile


@pytest.mark.skipif(
    sys.platform != "darwin" or shutil.which("uv") is None, reason="needs a Mac with uv"
)
def test_uv_runs_in_the_sandbox_wherever_the_users_cache_is():
    # uv settings of whoever runs the tests must not reach uv: one of them could point it at
    # an environment outside this folder.
    clean = {k: v for k, v in os.environ.items() if not k.startswith(("UV_", "VIRTUAL_ENV"))}
    clean["UV_NO_CONFIG"] = "1"
    # Outside the temp folders, which every sandboxed command may write to.
    with tempfile.TemporaryDirectory(prefix=".mcpforge-test-", dir=Path.home()) as name:
        area = Path(name).resolve()
        project, users_cache = area / "project", area / "users-cache"
        project.mkdir()
        users_cache.mkdir()
        (project / "pyproject.toml").write_text(
            '[project]\nname = "probe"\nversion = "0"\nrequires-python = ">=3.12"\n',
            encoding="utf-8",
        )
        setup = ["uv", "venv", "--quiet", str(project / ".venv")]
        subprocess.run(setup, cwd=project, env=clean, check=True, timeout=60)

        def run(*command: str) -> subprocess.CompletedProcess[str]:
            with patch("mcpforge.sandbox._SANDBOX_DISABLED", False):
                sandboxed = sandboxed_command(list(command), project)
            return subprocess.run(
                sandboxed, cwd=project, capture_output=True, text=True, timeout=60
            )

        for setting in ({}, {"UV_CACHE_DIR": str(users_cache)}, {"XDG_CACHE_HOME": str(area)}):
            # The sandbox rules are written under the same settings that uv runs with.
            with patch.dict(os.environ, {**clean, **setting}, clear=True):
                result = run("uv", *UV_RUN, "python", "-c", "print('ran')")
                assert (result.returncode, result.stdout) == (0, "ran\n"), result.stderr
                assert run("touch", str(users_cache / "written")).returncode != 0
        assert list(users_cache.iterdir()) == []


class TestIsSandboxEnabled:
    def test_enabled_on_macos(self):
        with (
            patch("mcpforge.sandbox._SANDBOX_DISABLED", False),
            patch("mcpforge.sandbox.sys") as mock_sys,
        ):
            mock_sys.platform = "darwin"
            assert is_sandbox_enabled() is True

    def test_disabled_on_linux(self):
        with (
            patch("mcpforge.sandbox._SANDBOX_DISABLED", False),
            patch("mcpforge.sandbox.sys") as mock_sys,
        ):
            mock_sys.platform = "linux"
            assert is_sandbox_enabled() is False

    def test_disabled_by_env_var(self):
        with patch("mcpforge.sandbox._SANDBOX_DISABLED", True):
            assert is_sandbox_enabled() is False
