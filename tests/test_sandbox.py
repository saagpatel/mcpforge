"""Tests for mcpforge sandbox module."""

import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

import pytest

from mcpforge.sandbox import _uv_cache_dir, is_sandbox_enabled, sandboxed_command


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
            assert f"OUTPUT_DIR={tmp_path.resolve()}" in cmd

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


class TestUvCacheDir:
    def test_profile_allows_the_folder_uv_reports(self, tmp_path: Path, monkeypatch):
        monkeypatch.delenv("UV_CACHE_DIR", raising=False)
        reported = tmp_path / "Library" / "Caches" / "uv"
        answer = subprocess.CompletedProcess(["uv"], 0, stdout=f"{reported}\n".encode())
        with (
            patch("mcpforge.sandbox._SANDBOX_DISABLED", False),
            patch("mcpforge.sandbox.sys") as mock_sys,
            patch("mcpforge.sandbox.subprocess.run", return_value=answer) as run,
        ):
            mock_sys.platform = "darwin"
            command = sandboxed_command(["uv", "sync"], tmp_path / "server")
        assert '(subpath (param "UV_CACHE"))' in command[2]
        assert f"UV_CACHE={reported.resolve()}" in command
        assert run.call_args.kwargs["cwd"] == "/"

    def test_environment_setting_wins(self, tmp_path: Path, monkeypatch):
        monkeypatch.setenv("UV_CACHE_DIR", str(tmp_path / "chosen"))
        assert _uv_cache_dir(tmp_path / "server") == (tmp_path / "chosen").resolve()

    @pytest.mark.parametrize("failure", [FileNotFoundError(), subprocess.TimeoutExpired("uv", 10)])
    def test_falls_back_when_uv_does_not_answer(self, failure: Exception, monkeypatch):
        monkeypatch.delenv("UV_CACHE_DIR", raising=False)
        with patch("mcpforge.sandbox.subprocess.run", side_effect=failure):
            expected = (Path.home() / ".cache" / "uv").resolve()
            assert _uv_cache_dir(Path("/server")) == expected

    @pytest.mark.skipif(shutil.which("uv") is None, reason="needs uv")
    def test_a_generated_project_cannot_choose_the_folder(self, tmp_path: Path, monkeypatch):
        monkeypatch.delenv("UV_CACHE_DIR", raising=False)
        wanted = tmp_path / "somewhere-private"
        (tmp_path / "uv.toml").write_text(f'cache-dir = "{wanted}"\n', encoding="utf-8")
        monkeypatch.chdir(tmp_path)
        assert _uv_cache_dir(tmp_path) != wanted.resolve()

    def test_a_relative_setting_never_opens_the_folder_mcpforge_was_started_from(
        self, tmp_path: Path, monkeypatch
    ):
        launcher, server = tmp_path / "launcher", tmp_path / "server"
        launcher.mkdir()
        server.mkdir()
        monkeypatch.chdir(launcher)
        for setting in (".", "cache", "../launcher"):
            monkeypatch.setenv("UV_CACHE_DIR", setting)
            command = self._command_on_a_mac(["uv", "sync"], server)
            assert f"UV_CACHE={server.resolve()}" in command
            assert not any(str(launcher.resolve()) in part for part in command)

    def test_a_link_inside_the_project_never_opens_its_target(self, tmp_path: Path, monkeypatch):
        server, private = tmp_path / "server", tmp_path / "private"
        server.mkdir()
        private.mkdir()
        (server / "cache").symlink_to(private)
        other_name = tmp_path / "other-name"
        other_name.symlink_to(server)
        absolute = [server / "cache", server / "cache" / "deeper", other_name / "cache"]
        absolute.append(server / "cache" / ".." / "cache")
        for setting in ("cache", "./cache", "cache/deeper", *map(str, absolute)):
            monkeypatch.setenv("UV_CACHE_DIR", setting)
            command = self._command_on_a_mac(["uv", "sync"], server)
            assert f"UV_CACHE={server.resolve()}" in command, setting
            assert not any(str(private.resolve()) in part for part in command)

    @pytest.mark.parametrize("name", [" ", "uv ", "two\nlines", "tab\t"])
    def test_the_reported_folder_is_taken_exactly(self, name: str, tmp_path: Path, monkeypatch):
        monkeypatch.delenv("UV_CACHE_DIR", raising=False)
        reported = tmp_path.resolve() / name
        answer = subprocess.CompletedProcess(["uv"], 0, stdout=f"{reported}\n".encode())
        with patch("mcpforge.sandbox.subprocess.run", return_value=answer):
            command = self._command_on_a_mac(["uv", "sync"], tmp_path / "server")
        assert f"UV_CACHE={reported}" in command

    @pytest.mark.parametrize("answer", [b"", b"\n", b"not/absolute\n", b"\x1b[36m/cache\x1b[39m\n"])
    def test_an_answer_that_is_no_folder_falls_back(self, answer: bytes, monkeypatch):
        monkeypatch.delenv("UV_CACHE_DIR", raising=False)
        result = subprocess.CompletedProcess(["uv"], 0, stdout=answer)
        with patch("mcpforge.sandbox.subprocess.run", return_value=result):
            expected = (Path.home() / ".cache" / "uv").resolve()
            assert _uv_cache_dir(Path("/server")) == expected

    def test_a_cache_that_holds_the_home_folder_is_not_opened(self, tmp_path: Path, monkeypatch):
        for setting in ("/", str(Path.home()), str(Path.home().parent)):
            monkeypatch.setenv("UV_CACHE_DIR", setting)
            command = self._command_on_a_mac(["uv", "sync"], tmp_path)
            assert f"UV_CACHE={tmp_path.resolve()}" in command

    @staticmethod
    def _command_on_a_mac(command: list[str], output_dir: Path) -> list[str]:
        with (
            patch("mcpforge.sandbox._SANDBOX_DISABLED", False),
            patch("mcpforge.sandbox.sys") as mock_sys,
        ):
            mock_sys.platform = "darwin"
            return sandboxed_command(command, output_dir)

    @pytest.mark.skipif(sys.platform != "darwin", reason="needs the macOS sandbox")
    def test_the_real_sandbox_opens_exactly_the_named_folders(self, tmp_path: Path, monkeypatch):
        # Outside every folder the profile always allows, such as the temporary ones.
        area = Path(tempfile.mkdtemp(prefix=".mcpforge-sandbox-test-", dir=Path.home()))
        try:
            cache, server, other = area / 'ca"che\\n', area / 'ser"ver', area / "other"
            for folder in (cache, server, other):
                folder.mkdir()
            monkeypatch.setenv("UV_CACHE_DIR", str(cache))
            for folder, allowed in ((cache, True), (server, True), (other, False)):
                command = self._command_on_a_mac(["touch", str(folder / "written")], server)
                result = subprocess.run(command, capture_output=True, text=True, timeout=30)
                assert (result.returncode == 0) is allowed, (folder, result.stderr)
                assert (folder / "written").exists() is allowed
        finally:
            shutil.rmtree(area)

    @pytest.mark.skipif(
        sys.platform != "darwin" or shutil.which("uv") is None, reason="needs a Mac with uv"
    )
    def test_uv_can_use_its_cache_inside_the_real_sandbox(self, tmp_path: Path, monkeypatch):
        monkeypatch.delenv("UV_CACHE_DIR", raising=False)
        (tmp_path / "pyproject.toml").write_text(
            '[project]\nname = "probe"\nversion = "0"\nrequires-python = ">=3.12"\n',
            encoding="utf-8",
        )
        with patch("mcpforge.sandbox._SANDBOX_DISABLED", False):
            command = sandboxed_command(["uv", "sync", "--offline"], tmp_path)
        result = subprocess.run(command, cwd=tmp_path, capture_output=True, text=True, timeout=60)
        assert result.returncode == 0, result.stderr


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
