"""Phase 4 CLI integration tests: list, init, stream."""

import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from click.testing import CliRunner

from mcpforge.cli import cli
from mcpforge.discovery import ServerInfo
from mcpforge.models import ServerPlan, ToolDef, ValidationResult


def _mock_plan() -> ServerPlan:
    return ServerPlan(
        name="Todo Manager",
        slug="todo-manager",
        description="A todo server",
        tools=[ToolDef(name="create_todo", description="Create todo", params=[])],
    )


def _valid_result() -> ValidationResult:
    return ValidationResult(syntax_ok=True, import_ok=True)


class TestListCommand:
    def test_list_shows_servers(self, tmp_path):
        """list command displays found servers in a table."""
        mock_servers = [
            ServerInfo(
                path=tmp_path / "server-a",
                name="server-a",
                tool_count=3,
                has_tests=True,
                language="python",
            ),
        ]
        runner = CliRunner()
        with patch("mcpforge.cli.find_servers", return_value=mock_servers):
            result = runner.invoke(cli, ["list", str(tmp_path)])
        assert result.exit_code == 0
        assert "server-a" in result.output

    def test_list_no_servers_message(self, tmp_path):
        """list outputs a message when no servers found."""
        runner = CliRunner()
        with patch("mcpforge.cli.find_servers", return_value=[]):
            result = runner.invoke(cli, ["list", str(tmp_path)])
        assert result.exit_code == 0
        assert "No mcpforge servers found" in result.output

    def test_list_recursive_flag_passed(self, tmp_path):
        """--recursive flag is forwarded to find_servers."""
        mock_find = MagicMock(return_value=[])
        runner = CliRunner()
        with patch("mcpforge.cli.find_servers", mock_find):
            runner.invoke(cli, ["list", str(tmp_path), "--recursive"])
        _, kwargs = mock_find.call_args
        assert kwargs.get("recursive") is True

    def test_list_default_path_is_cwd(self):
        """list with no path argument uses current directory."""
        mock_find = MagicMock(return_value=[])
        runner = CliRunner()
        with patch("mcpforge.cli.find_servers", mock_find):
            result = runner.invoke(cli, ["list"])
        assert result.exit_code == 0
        mock_find.assert_called_once()

    def test_list_help(self):
        runner = CliRunner()
        result = runner.invoke(cli, ["list", "--help"])
        assert result.exit_code == 0
        assert "--recursive" in result.output

    def test_list_json_outputs_servers(self, tmp_path):
        mock_servers = [
            ServerInfo(
                path=tmp_path / "server-a",
                name="server-a",
                tool_count=3,
                has_tests=True,
                language="python",
            ),
        ]
        runner = CliRunner()
        with patch("mcpforge.cli.find_servers", return_value=mock_servers):
            result = runner.invoke(cli, ["list", str(tmp_path), "--json"])
        assert result.exit_code == 0
        payload = json.loads(result.output)
        assert payload["servers"][0]["name"] == "server-a"


class TestInitCommand:
    def test_init_exits_0(self, tmp_path):
        runner = CliRunner()
        result = runner.invoke(cli, ["init", "Test Server", "--output", str(tmp_path / "out")])
        assert result.exit_code == 0

    def test_init_creates_server_py(self, tmp_path):
        out = tmp_path / "out"
        runner = CliRunner()
        runner.invoke(cli, ["init", "My API Server", "--output", str(out)])
        assert (out / "server.py").exists()

    def test_init_no_api_key_needed(self, tmp_path):
        import os

        env = {k: v for k, v in os.environ.items() if k != "ANTHROPIC_API_KEY"}
        out = tmp_path / "out"
        runner = CliRunner()
        result = runner.invoke(cli, ["init", "Offline", "--output", str(out)], env=env)
        assert result.exit_code == 0

    def test_init_profiles_write_env_example(self, tmp_path):
        out = tmp_path / "out"
        runner = CliRunner()
        result = runner.invoke(
            cli,
            [
                "init",
                "Profiled",
                "--output",
                str(out),
                "--auth-profile",
                "jwt",
                "--middleware-profile",
                "rate-limit",
            ],
        )

        assert result.exit_code == 0
        env_example = (out / ".env.example").read_text(encoding="utf-8")
        assert "JWT_JWKS_URI=" in env_example
        assert "RATE_LIMIT_RPS=" in env_example


class TestInspectAndDoctorCommands:
    def test_inspect_json(self, tmp_path):
        (tmp_path / "config.json").write_text(
            json.dumps({"mcpServers": {"demo": {"command": "uv"}}}), encoding="utf-8"
        )
        (tmp_path / "server.py").write_text(
            "\n".join(
                [
                    "from fastmcp import FastMCP",
                    "mcp = FastMCP('Demo')",
                    "@mcp.tool",
                    "async def ping(): return {}",
                ]
            ),
            encoding="utf-8",
        )
        (tmp_path / "test_server.py").write_text("def test_ok(): pass", encoding="utf-8")
        (tmp_path / "pyproject.toml").write_text("[project]\nname='demo'\n", encoding="utf-8")
        (tmp_path / "README.md").write_text("# Demo", encoding="utf-8")

        runner = CliRunner()
        result = runner.invoke(cli, ["inspect", str(tmp_path), "--json"])

        assert result.exit_code == 0
        payload = json.loads(result.output)
        assert payload["tools"]["names"] == ["ping"]

    def test_inspect_reports_syntax_error(self, tmp_path):
        (tmp_path / "server.py").write_text("@mcp.tool\ndef ping(): pass\nif (")
        runner = CliRunner()

        result = runner.invoke(cli, ["inspect", str(tmp_path), "--json"])
        assert result.exit_code == 0
        payload = json.loads(result.output)
        assert payload["tools"] == {"names": ["ping"], "count": 1}
        (issue,) = payload["uncertain"]
        assert issue["file"] == "server.py"
        assert "syntax" in issue["reason"].lower()

        result = runner.invoke(cli, ["inspect", str(tmp_path)])
        assert result.exit_code == 0
        assert "Uncertain" in result.output
        assert "server.py" in result.output

    @pytest.mark.parametrize("ok, expected_exit_code", [(True, 0), (False, 1)])
    def test_doctor_json(self, tmp_path, ok, expected_exit_code):
        report = {
            "ok": ok,
            "python": {"ok": True, "version": "3.12.13", "detail": "requires Python 3.12+"},
            "commands": [
                {"name": "uv", "ok": True, "path": "/tools/uv", "version": "uv", "detail": ""},
                {"name": "node", "ok": False, "path": "", "version": "", "detail": "not found"},
            ],
            "packages": {"fastmcp": "3.4.2", "mcpforge": "0.3.4"},
            "anthropic_api_key": {"ok": False, "detail": "not set"},
            "openai_api_key": {"ok": False, "detail": "not set"},
            "workspace": {
                "ok": ok,
                "path": str(tmp_path),
                "detail": "" if ok else "Permission denied",
            },
            "provider": {
                "default_provider": "anthropic",
                "default_model": "example-model",
                "capabilities": [{"provider": "anthropic", "enabled": True}],
            },
        }
        runner = CliRunner()
        with patch("mcpforge.cli.run_doctor", return_value=report) as mock_doctor:
            result = runner.invoke(cli, ["doctor", "--path", str(tmp_path), "--json"])

        mock_doctor.assert_called_once_with(tmp_path)
        assert json.loads(result.output) == report
        assert result.stderr == ""
        assert result.exit_code == expected_exit_code

    def test_version_json(self):
        runner = CliRunner()
        result = runner.invoke(cli, ["version", "--json"])

        assert result.exit_code == 0
        assert "version" in json.loads(result.output)


class TestMultiFileFlag:
    def test_multi_file_flag_present_in_generate_help(self):
        runner = CliRunner()
        result = runner.invoke(cli, ["generate", "--help"])
        assert "--multi-file" in result.output

    def test_multi_file_calls_generate_server_multi(self):
        """--multi-file calls generate_server_multi and write_server_multi."""
        runner = CliRunner()
        mock_files = {"server.py": "# generated", "tools/crud.py": "# tools"}

        with (
            patch("mcpforge.cli.AnthropicClient"),
            patch("mcpforge.cli.extract_plan", new=AsyncMock(return_value=_mock_plan())),
            patch(
                "mcpforge.cli.generate_server_multi",
                new=AsyncMock(return_value=mock_files),
            ),
            patch("mcpforge.cli.generate_tests", new=AsyncMock(return_value="tests")),
            patch("mcpforge.cli.write_server_multi", return_value=Path("/tmp/todo")),
            patch("mcpforge.cli.uv_sync", new=AsyncMock(return_value=None)),
            patch("mcpforge.cli.validate_server", new=AsyncMock(return_value=_valid_result())),
        ):
            result = runner.invoke(cli, ["generate", "A server", "--multi-file", "--yes"])

        assert result.exit_code == 0

    def test_multi_file_does_not_call_generate_server(self):
        """--multi-file does NOT call the single-file generate_server."""
        runner = CliRunner()
        mock_files = {"server.py": "# generated"}
        mock_single = AsyncMock()

        with (
            patch("mcpforge.cli.AnthropicClient"),
            patch("mcpforge.cli.extract_plan", new=AsyncMock(return_value=_mock_plan())),
            patch("mcpforge.cli.generate_server", mock_single),
            patch(
                "mcpforge.cli.generate_server_multi",
                new=AsyncMock(return_value=mock_files),
            ),
            patch("mcpforge.cli.generate_tests", new=AsyncMock(return_value="tests")),
            patch("mcpforge.cli.write_server_multi", return_value=Path("/tmp/todo")),
            patch("mcpforge.cli.uv_sync", new=AsyncMock(return_value=None)),
            patch("mcpforge.cli.validate_server", new=AsyncMock(return_value=_valid_result())),
        ):
            runner.invoke(cli, ["generate", "A server", "--multi-file", "--yes"])

        mock_single.assert_not_called()


class TestStreamFlag:
    def test_stream_flag_present_in_generate_help(self):
        runner = CliRunner()
        result = runner.invoke(cli, ["generate", "--help"])
        assert "--stream" in result.output

    def test_stream_uses_generate_stream_not_generate_server(self):
        """With --stream, generate_stream is called instead of generate_server."""
        runner = CliRunner()

        async def _fake_stream(*args, **kwargs):
            yield "server code here"

        mock_client_instance = MagicMock()
        mock_client_instance.generate_stream = _fake_stream
        mock_client_class = MagicMock(return_value=mock_client_instance)

        with (
            patch("mcpforge.cli.AnthropicClient", mock_client_class),
            patch("mcpforge.cli.extract_plan", new=AsyncMock(return_value=_mock_plan())),
            patch("mcpforge.cli.generate_tests", new=AsyncMock(return_value="tests")),
            patch("mcpforge.cli.write_server", return_value=Path("/tmp/todo")),
            patch("mcpforge.cli.uv_sync", new=AsyncMock(return_value=None)),
            patch("mcpforge.cli.validate_server", new=AsyncMock(return_value=_valid_result())),
        ):
            result = runner.invoke(cli, ["generate", "A server", "--stream", "--yes"])

        assert result.exit_code == 0
