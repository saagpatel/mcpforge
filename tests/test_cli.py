"""Tests for the mcpforge CLI."""

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import yaml
from click.testing import CliRunner
from rich.console import Console

from mcpforge import DEFAULT_MODEL, __version__
from mcpforge.cli import _display_results, cli
from mcpforge.models import ServerPlan, ToolDef, ValidationNotRunResult, ValidationResult


def _mock_plan() -> ServerPlan:
    return ServerPlan(
        name="Todo Manager",
        slug="todo-manager",
        description="A todo server",
        tools=[ToolDef(name="create_todo", description="Create todo", params=[])],
    )


def _valid_result() -> ValidationResult:
    return ValidationResult(syntax_ok=True, import_ok=True)


class TestHelp:
    def test_root_help(self):
        runner = CliRunner()
        result = runner.invoke(cli, ["--help"])
        assert result.exit_code == 0
        assert "Generate FastMCP 3.x MCP servers" in result.output

    def test_generate_help(self):
        runner = CliRunner()
        result = runner.invoke(cli, ["generate", "--help"])
        assert result.exit_code == 0
        assert "--output" in result.output
        assert "--model" in result.output
        assert DEFAULT_MODEL in result.output
        assert "--transport" in result.output
        assert "provider's planned transport" in " ".join(result.output.split())
        assert "--dry-run" in result.output
        assert "--yes" in result.output
        assert "--auth-profile" in result.output
        assert "--middleware-profile" in result.output

    def test_validate_help(self):
        runner = CliRunner()
        result = runner.invoke(cli, ["validate", "--help"])
        assert result.exit_code == 0

    def test_version_help(self):
        runner = CliRunner()
        result = runner.invoke(cli, ["version", "--help"])
        assert result.exit_code == 0


class TestVersion:
    def test_version_command(self):
        runner = CliRunner()
        result = runner.invoke(cli, ["version"])
        assert result.exit_code == 0
        assert __version__ in result.output

    def test_version_flag(self):
        runner = CliRunner()
        result = runner.invoke(cli, ["--version"])
        assert result.exit_code == 0
        assert __version__ in result.output


class TestModelDefaults:
    def test_default_model_is_shared_by_cli_and_client(self):
        import mcpforge.cli as cli_module
        from mcpforge.api_client import AnthropicClient

        assert cli_module.DEFAULT_MODEL == DEFAULT_MODEL
        assert AnthropicClient.__init__.__defaults__[-1] == DEFAULT_MODEL


class TestGenerate:
    def test_generate_runs_with_description(self):
        runner = CliRunner()
        with (
            patch("mcpforge.cli.AnthropicClient"),
            patch("mcpforge.cli.extract_plan", new=AsyncMock(return_value=_mock_plan())),
            patch("mcpforge.cli.generate_server", new=AsyncMock(return_value="code")),
            patch("mcpforge.cli.generate_tests", new=AsyncMock(return_value="tests")),
            patch("mcpforge.cli.write_server", return_value=Path("/tmp/todo-manager")),
            patch("mcpforge.cli.uv_sync", new=AsyncMock(return_value=None)),
            patch("mcpforge.cli.validate_server", new=AsyncMock(return_value=_valid_result())),
        ):
            result = runner.invoke(cli, ["generate", "A todo server", "--yes"])
        assert result.exit_code == 0

    def test_generate_missing_description_fails(self):
        runner = CliRunner()
        result = runner.invoke(cli, ["generate"])
        assert result.exit_code != 0

    def test_generate_with_all_options(self):
        runner = CliRunner()
        with (
            patch("mcpforge.cli.AnthropicClient"),
            patch("mcpforge.cli.extract_plan", new=AsyncMock(return_value=_mock_plan())),
            patch("mcpforge.cli.generate_server", new=AsyncMock(return_value="code")),
            patch("mcpforge.cli.generate_tests", new=AsyncMock(return_value="tests")),
            patch("mcpforge.cli.write_server", return_value=Path("/tmp/test-out")),
            patch("mcpforge.cli.uv_sync", new=AsyncMock(return_value=None)),
            patch("mcpforge.cli.validate_server", new=AsyncMock(return_value=_valid_result())),
        ):
            result = runner.invoke(
                cli,
                [
                    "generate",
                    "A todo server",
                    "--output",
                    "/tmp/test-out",
                    "--model",
                    "claude-haiku-4-5-20251001",
                    "--transport",
                    "stdio",
                    "--dry-run",
                    "--yes",
                ],
            )
        assert result.exit_code == 0

    def test_generate_invalid_transport_fails(self):
        runner = CliRunner()
        result = runner.invoke(cli, ["generate", "desc", "--transport", "invalid"])
        assert result.exit_code != 0

    def test_generate_dry_run_skips_generation(self):
        runner = CliRunner()
        mock_generate = AsyncMock(return_value="code")
        with (
            patch("mcpforge.cli.AnthropicClient"),
            patch("mcpforge.cli.extract_plan", new=AsyncMock(return_value=_mock_plan())),
            patch("mcpforge.cli.generate_server", new=mock_generate),
            patch("mcpforge.cli.generate_tests", new=AsyncMock(return_value="tests")),
        ):
            result = runner.invoke(cli, ["generate", "A todo server", "--dry-run", "--yes"])
        assert result.exit_code == 0
        mock_generate.assert_not_called()

    def test_generate_profiles_apply_to_plan(self, tmp_path):
        runner = CliRunner()
        with (
            patch("mcpforge.cli.AnthropicClient"),
            patch("mcpforge.cli.extract_plan", new=AsyncMock(return_value=_mock_plan())),
            patch("mcpforge.cli.generate_server", new=AsyncMock(return_value="code")),
            patch("mcpforge.cli.generate_tests", new=AsyncMock(return_value="tests")),
            patch("mcpforge.cli.write_server", return_value=tmp_path) as mock_write,
            patch("mcpforge.cli.uv_sync", new=AsyncMock(return_value=None)),
            patch("mcpforge.cli.validate_server", new=AsyncMock(return_value=_valid_result())),
        ):
            result = runner.invoke(
                cli,
                [
                    "generate",
                    "A todo server",
                    "--yes",
                    "--output",
                    str(tmp_path),
                    "--auth-profile",
                    "api-key",
                    "--middleware-profile",
                    "logging",
                ],
            )

        assert result.exit_code == 0
        plan = mock_write.call_args.args[0]
        assert plan.auth_profile == "api-key"
        assert plan.middleware_profiles == ["logging"]
        assert "MCPFORGE_SERVER_API_KEY" in plan.env_vars

    def test_typescript_rejects_python_profiles(self):
        runner = CliRunner()
        with (
            patch("mcpforge.cli.AnthropicClient"),
            patch("mcpforge.cli.extract_plan", new=AsyncMock(return_value=_mock_plan())),
        ):
            result = runner.invoke(
                cli,
                [
                    "generate",
                    "A todo server",
                    "--language",
                    "typescript",
                    "--auth-profile",
                    "api-key",
                    "--yes",
                ],
            )

        assert result.exit_code != 0
        assert "Python-only" in result.output

    def test_generate_self_heal_path(self, tmp_path):
        """When first validate returns invalid, attempt_fix is called and server.py is rewritten."""
        runner = CliRunner()
        invalid_result = ValidationResult(syntax_ok=False, errors=["SyntaxError at line 1"])
        valid_result = _valid_result()
        server_py = tmp_path / "server.py"
        server_py.write_text("broken code")

        mock_validate = AsyncMock(side_effect=[invalid_result, valid_result])
        mock_fix = AsyncMock(return_value="fixed code")

        with (
            patch("mcpforge.cli.AnthropicClient"),
            patch("mcpforge.cli.extract_plan", new=AsyncMock(return_value=_mock_plan())),
            patch("mcpforge.cli.generate_server", new=AsyncMock(return_value="broken code")),
            patch("mcpforge.cli.generate_tests", new=AsyncMock(return_value="tests")),
            patch("mcpforge.cli.write_server", return_value=tmp_path),
            patch("mcpforge.cli.uv_sync", new=AsyncMock(return_value=None)),
            patch("mcpforge.cli.validate_server", new=mock_validate),
            patch("mcpforge.cli.attempt_fix", new=mock_fix),
        ):
            result = runner.invoke(
                cli, ["generate", "A todo server", "--yes", "--output", str(tmp_path)]
            )

        assert result.exit_code == 0
        mock_fix.assert_called_once()
        assert mock_validate.call_count == 2
        assert server_py.read_text() == "fixed code"

    def test_generate_value_error_exits_1(self):
        """ValueError from extract_plan (e.g. no tools) exits with code 1."""
        runner = CliRunner()
        with (
            patch("mcpforge.cli.AnthropicClient"),
            patch(
                "mcpforge.cli.extract_plan",
                new=AsyncMock(side_effect=ValueError("no tools generated")),
            ),
        ):
            result = runner.invoke(cli, ["generate", "A todo server", "--yes"])
        assert result.exit_code != 0

    def test_generate_file_exists_error_exits_1(self):
        """FileExistsError from write_server exits with code 1."""
        runner = CliRunner()
        with (
            patch("mcpforge.cli.AnthropicClient"),
            patch("mcpforge.cli.extract_plan", new=AsyncMock(return_value=_mock_plan())),
            patch("mcpforge.cli.generate_server", new=AsyncMock(return_value="code")),
            patch("mcpforge.cli.generate_tests", new=AsyncMock(return_value="tests")),
            patch(
                "mcpforge.cli.write_server",
                side_effect=FileExistsError("dir not empty"),
            ),
        ):
            result = runner.invoke(cli, ["generate", "A todo server", "--yes"])
        assert result.exit_code != 0

    def test_generate_force_flag_passed_to_writer(self, tmp_path):
        """--force flag is forwarded to write_server."""
        runner = CliRunner()
        mock_write = patch("mcpforge.cli.write_server", return_value=tmp_path)
        with (
            patch("mcpforge.cli.AnthropicClient"),
            patch("mcpforge.cli.extract_plan", new=AsyncMock(return_value=_mock_plan())),
            patch("mcpforge.cli.generate_server", new=AsyncMock(return_value="code")),
            patch("mcpforge.cli.generate_tests", new=AsyncMock(return_value="tests")),
            mock_write as mock_w,
            patch("mcpforge.cli.uv_sync", new=AsyncMock(return_value=None)),
            patch("mcpforge.cli.validate_server", new=AsyncMock(return_value=_valid_result())),
        ):
            result = runner.invoke(
                cli, ["generate", "A todo server", "--yes", "--force", "--output", str(tmp_path)]
            )
        assert result.exit_code == 0
        _, kwargs = mock_w.call_args
        assert kwargs.get("force") is True

    def test_openapi_dry_run_does_not_require_api_key(self, tmp_path):
        spec = {
            "openapi": "3.0.0",
            "info": {"title": "Dry API", "version": "1.0"},
            "paths": {
                "/ping": {
                    "get": {
                        "operationId": "ping",
                        "summary": "Ping",
                        "responses": {"200": {"description": "ok"}},
                    }
                }
            },
        }
        spec_path = tmp_path / "openapi.yaml"
        spec_path.write_text(yaml.safe_dump(spec), encoding="utf-8")
        runner = CliRunner()

        result = runner.invoke(
            cli,
            [
                "generate",
                "ignored",
                "--from-openapi",
                str(spec_path),
                "--dry-run",
            ],
            env={"ANTHROPIC_API_KEY": ""},
        )

        assert result.exit_code == 0
        assert "Dry API" in result.output


class TestValidate:
    def test_rejected_install_stops_before_import_and_reports_not_run(self, tmp_path):
        (tmp_path / "server.py").write_text("from fastmcp import FastMCP\nmcp = FastMCP('Test')")
        runner = CliRunner()
        with (
            patch(
                "mcpforge.cli.sync_project",
                new=AsyncMock(return_value="Package allowlist violation"),
            ),
            patch(
                "mcpforge.cli.validate_server", new=AsyncMock(return_value=None)
            ) as mock_validate,
            patch(
                "mcpforge.validator.check_import", new=AsyncMock(return_value=None)
            ) as mock_import,
        ):
            result = runner.invoke(cli, ["validate", str(tmp_path), "--json"])
        assert result.exit_code == 1
        assert '"validation_mode": "not_run"' in result.output
        assert '"tests_status": "not_run"' in result.output
        assert "Package allowlist violation" in result.output
        mock_validate.assert_not_awaited()
        mock_import.assert_not_awaited()

    def test_validate_runs_with_path(self, tmp_path):
        (tmp_path / "server.py").write_text("from fastmcp import FastMCP\nmcp = FastMCP('Test')")
        runner = CliRunner()
        with (
            patch(
                "mcpforge.cli.validate_server",
                new=AsyncMock(return_value=_valid_result()),
            ),
            patch("mcpforge.cli.uv_sync", new=AsyncMock(return_value=None)),
        ):
            result = runner.invoke(cli, ["validate", str(tmp_path)])
        assert result.exit_code == 0

    def test_validate_missing_path_fails(self):
        runner = CliRunner()
        result = runner.invoke(cli, ["validate"])
        assert result.exit_code != 0

    def test_validate_missing_server_py_fails(self, tmp_path):
        runner = CliRunner()
        result = runner.invoke(cli, ["validate", str(tmp_path)])
        assert result.exit_code != 0

    def test_validate_invalid_result_exits_1(self, tmp_path):
        """validate exits 1 when ValidationResult.is_valid is False."""
        (tmp_path / "server.py").write_text("from fastmcp import FastMCP\nmcp = FastMCP('Test')")
        runner = CliRunner()
        invalid = ValidationResult(syntax_ok=False, errors=["SyntaxError at line 1"])
        with (
            patch("mcpforge.cli.uv_sync", new=AsyncMock(return_value=None)),
            patch("mcpforge.cli.validate_server", new=AsyncMock(return_value=invalid)),
        ):
            result = runner.invoke(cli, ["validate", str(tmp_path)])
        assert result.exit_code != 0

    def test_validate_test_failures_exit_1(self, tmp_path):
        """validate exits 1 when executed tests fail even if structural checks pass."""
        (tmp_path / "server.py").write_text("from fastmcp import FastMCP\nmcp = FastMCP('Test')")
        runner = CliRunner()
        failed_tests = ValidationResult(
            syntax_ok=True,
            import_ok=True,
            tests_passed=False,
            tests_run=3,
            tests_failed=1,
            test_output="1 failed, 2 passed",
        )
        with (
            patch("mcpforge.cli.uv_sync", new=AsyncMock(return_value=None)),
            patch("mcpforge.cli.validate_server", new=AsyncMock(return_value=failed_tests)),
        ):
            result = runner.invoke(cli, ["validate", str(tmp_path)])
        assert result.exit_code != 0


class TestStream:
    def test_stream_flag_in_help(self):
        runner = CliRunner()
        result = runner.invoke(cli, ["generate", "--help"])
        assert "--stream" in result.output

    def test_stream_flag_calls_generate_stream(self):
        """--stream uses client.generate_stream instead of generate_server."""
        runner = CliRunner()

        async def _fake_stream(*args, **kwargs):
            yield "code chunk"

        mock_client_instance = MagicMock()
        mock_client_instance.generate_stream = _fake_stream
        mock_client_class = MagicMock(return_value=mock_client_instance)

        with (
            patch("mcpforge.cli.AnthropicClient", mock_client_class),
            patch("mcpforge.cli.extract_plan", new=AsyncMock(return_value=_mock_plan())),
            patch("mcpforge.cli.generate_tests", new=AsyncMock(return_value="tests")),
            patch("mcpforge.cli.write_server", return_value=Path("/tmp/todo-manager")),
            patch("mcpforge.cli.uv_sync", new=AsyncMock(return_value=None)),
            patch("mcpforge.cli.validate_server", new=AsyncMock(return_value=_valid_result())),
        ):
            result = runner.invoke(cli, ["generate", "A todo server", "--stream", "--yes"])
        assert result.exit_code == 0


class TestInit:
    def test_init_creates_output_directory(self, tmp_path):
        runner = CliRunner()
        out = tmp_path / "my-server"
        result = runner.invoke(cli, ["init", "My Server", "--output", str(out)])
        assert result.exit_code == 0
        assert (out / "server.py").exists()
        assert (out / "test_server.py").exists()

    def test_init_does_not_require_api_key(self, tmp_path):
        """init works without ANTHROPIC_API_KEY set."""
        import os

        runner = CliRunner()
        out = tmp_path / "offline-server"
        env = {k: v for k, v in os.environ.items() if k != "ANTHROPIC_API_KEY"}
        result = runner.invoke(cli, ["init", "Offline Server", "--output", str(out)], env=env)
        assert result.exit_code == 0

    def test_init_server_py_contains_mcp_tool(self, tmp_path):
        runner = CliRunner()
        out = tmp_path / "echo-server"
        runner.invoke(cli, ["init", "Echo Server", "--output", str(out)])
        content = (out / "server.py").read_text()
        assert "@mcp.tool" in content
        assert "echo" in content

    def test_init_existing_dir_fails_without_force(self, tmp_path):
        runner = CliRunner()
        out = tmp_path / "existing"
        out.mkdir()
        (out / "something.py").write_text("# existing")
        result = runner.invoke(cli, ["init", "My Server", "--output", str(out)])
        assert result.exit_code != 0

    def test_init_force_overwrites(self, tmp_path):
        runner = CliRunner()
        out = tmp_path / "existing"
        out.mkdir()
        (out / "old.py").write_text("# old")
        result = runner.invoke(cli, ["init", "My Server", "--output", str(out), "--force"])
        assert result.exit_code == 0

    def test_init_help_shows_in_root(self):
        runner = CliRunner()
        result = runner.invoke(cli, ["--help"])
        assert result.exit_code == 0
        # 'init' command should be listed
        assert "init" in result.output


def test_brackets_in_names_and_messages_are_shown(tmp_path) -> None:
    folder = tmp_path / "my[dev]server"
    folder.mkdir()
    (folder / "server.py").touch()
    result = ValidationResult(errors=[f"cannot read {folder}"], environment=str(folder))
    for outcome in (result, ValidationNotRunResult(errors=[f"nothing in {folder}"])):
        console = Console(width=500, record=True)
        with (
            patch("mcpforge.cli.console", console),
            patch("mcpforge.cli.uv_sync", new=AsyncMock(return_value=None)),
            patch("mcpforge.cli.validate_server", new=AsyncMock(return_value=outcome)),
        ):
            _display_results(_mock_plan(), outcome, folder, False)
            assert console.export_text().count(str(folder)) == 2
            CliRunner().invoke(cli, ["validate", str(folder)])
            shown = console.export_text()
            assert outcome.errors[0] in shown
            assert (f"Environment: {folder}" in shown) == (outcome is result)
            CliRunner().invoke(cli, ["init", "x[dev]", "--output", str(folder), "--force"])
            shown = console.export_text()
            assert shown.count(str(folder)) == 2 and "Scaffolded x[dev] at" in shown


@pytest.mark.parametrize("kind", [ValidationResult, ValidationNotRunResult])
def test_messages_with_brackets_are_shown_as_they_are(tmp_path, kind) -> None:
    message = 'RuntimeError("no match for [/tools/x] in [dev]")'
    (tmp_path / "server.py").touch()
    console = Console(width=500, record=True)
    result = kind(errors=[message])
    with (
        patch("mcpforge.cli.console", console),
        patch("mcpforge.cli.uv_sync", new=AsyncMock(return_value=None)),
        patch("mcpforge.cli.validate_server", new=AsyncMock(return_value=result)),
    ):
        _display_results(_mock_plan(), result, tmp_path, False)
        assert message in console.export_text()
        run = CliRunner().invoke(cli, ["validate", str(tmp_path)])
        assert run.exit_code == 1 and isinstance(run.exception, SystemExit)
        assert message in console.export_text()
        CliRunner().invoke(cli, ["validate", str(tmp_path / "my[dev]server")])
        assert "my[dev]server" in console.export_text()
