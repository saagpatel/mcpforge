"""Tests for mcpforge sandbox module."""

import os
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Iterator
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
            assert cmd[0] == "sandbox-exec"
            assert cmd[1] == "-p"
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
            assert '(subpath (param "OUTPUT_DIR"))' in cmd[2]  # The -p argument
            assert cmd[3:5] == ["-D", f"OUTPUT_DIR={tmp_path.resolve()}"]

    def test_profile_denies_network(self, tmp_path: Path):
        with (
            patch("mcpforge.sandbox._SANDBOX_DISABLED", False),
            patch("mcpforge.sandbox.sys") as mock_sys,
        ):
            mock_sys.platform = "darwin"
            cmd = sandboxed_command(["uv", "run"], tmp_path)
            profile = cmd[2]
            assert "(deny network*)" in profile

    def test_profile_allows_dev_null_writes(self, tmp_path: Path):
        with (
            patch("mcpforge.sandbox._SANDBOX_DISABLED", False),
            patch("mcpforge.sandbox.sys") as mock_sys,
        ):
            mock_sys.platform = "darwin"
            cmd = sandboxed_command(["uv", "run"], tmp_path)
            profile = cmd[2]
            assert '(literal "/dev/null")' in profile


@pytest.mark.skipif(
    sys.platform != "darwin" or shutil.which("uv") is None, reason="needs a Mac with uv"
)
class TestRealSandbox:
    """What sandboxed commands can and cannot do, run for real."""

    @pytest.fixture
    def area(self) -> Iterator[Path]:
        # Outside the temp folders, which every sandboxed command may write to.
        folder = Path(tempfile.mkdtemp(prefix=".mcpforge-sandbox-test-", dir=Path.home()))
        try:
            yield folder.resolve()
        finally:
            shutil.rmtree(folder)

    @pytest.fixture
    def project(self, area: Path) -> Path:
        project = area / "project"
        project.mkdir()
        (project / "pyproject.toml").write_text(
            '[project]\nname = "probe"\nversion = "0"\nrequires-python = ">=3.12"\n',
            encoding="utf-8",
        )
        subprocess.run(["uv", "venv", "--quiet"], cwd=project, check=True, timeout=60)
        return project

    @staticmethod
    def _run(project: Path, *command: str, **env: str) -> subprocess.CompletedProcess[str]:
        with patch("mcpforge.sandbox._SANDBOX_DISABLED", False):
            sandboxed = sandboxed_command(list(command), project)
        return subprocess.run(
            sandboxed,
            cwd=project,
            env={**os.environ, **env},
            capture_output=True,
            text=True,
            timeout=60,
        )

    def test_uv_runs_wherever_the_users_cache_is(self, area: Path, project: Path):
        users_cache = area / "users-cache"
        users_cache.mkdir()
        (project / "uv.toml").write_text(f'cache-dir = "{area / "chosen"}"\n', encoding="utf-8")
        for env in ({}, {"UV_CACHE_DIR": str(users_cache)}, {"XDG_CACHE_HOME": str(area)}):
            result = self._run(project, *UV_RUN, "python", "-c", "print('ran')", **env)
            assert (result.returncode, result.stdout) == (0, "ran\n"), result.stderr
        assert list(users_cache.iterdir()) == []  # generated code never writes to it
        assert not (area / "chosen").exists()

    def test_only_the_project_is_writable(self, area: Path):
        project, other = area / 'pro"ject\\n', area / "other"
        project.mkdir()
        other.mkdir()
        assert self._run(project, "touch", str(project / "written")).returncode == 0
        assert self._run(project, "touch", str(other / "written")).returncode != 0
        assert list(other.iterdir()) == []

    def test_a_link_does_not_open_its_target(self, area: Path, project: Path):
        private = area / "private"
        private.mkdir()
        assert self._run(project, "ln", "-s", str(private), "door").returncode == 0
        assert self._run(project, "touch", "door/written").returncode != 0
        shutil.rmtree(project / ".venv" / "uv-cache", ignore_errors=True)
        (project / ".venv" / "uv-cache").symlink_to(private)
        self._run(project, *UV_RUN, "python", "-c", "pass")
        assert list(private.iterdir()) == []

    def test_the_project_cannot_be_swapped_for_a_link(self, area: Path, project: Path):
        private = area / "private"
        private.mkdir()
        with tempfile.TemporaryDirectory() as writable:
            swap = f'mv "{project}" "{writable}/moved"; ln -s "{private}" "{project}"'
            self._run(project, "sh", "-c", swap)
            assert project.is_dir() and not project.is_symlink()
        assert self._run(project, "touch", str(project / "written")).returncode == 0
        assert list(private.iterdir()) == []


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
