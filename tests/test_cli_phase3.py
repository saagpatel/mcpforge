"""Tests for Phase 3 CLI features: update, --from-openapi, --language, --interactive."""

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from click.testing import CliRunner

from mcpforge.cli import cli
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


class TestUpdateCommand:
    def test_update_exits_0_on_success(self, tmp_path: Path) -> None:
        """update command exits 0 when update_server succeeds."""
        (tmp_path / "server.py").write_text("existing code")
        runner = CliRunner()
        with (
            patch("mcpforge.cli.AnthropicClient"),
            patch(
                "mcpforge.cli.update_server",
                new=AsyncMock(return_value=("new server code", "new test code")),
            ),
            patch("mcpforge.cli.uv_sync", new=AsyncMock(return_value=None)),
            patch("mcpforge.cli.validate_server", new=AsyncMock(return_value=_valid_result())),
        ):
            result = runner.invoke(cli, ["update", str(tmp_path), "add a search tool", "--yes"])
        assert result.exit_code == 0

    def test_update_rewrites_server_py(self, tmp_path: Path) -> None:
        """update command writes new code to server.py."""
        (tmp_path / "server.py").write_text("old code")
        runner = CliRunner()
        with (
            patch("mcpforge.cli.AnthropicClient"),
            patch(
                "mcpforge.cli.update_server",
                new=AsyncMock(return_value=("updated server", "updated tests")),
            ),
            patch("mcpforge.cli.uv_sync", new=AsyncMock(return_value=None)),
            patch("mcpforge.cli.validate_server", new=AsyncMock(return_value=_valid_result())),
        ):
            runner.invoke(cli, ["update", str(tmp_path), "add search", "--yes"])
        assert (tmp_path / "server.py").read_text() == "updated server"

    def test_update_file_not_found_exits_1(self, tmp_path: Path) -> None:
        """update exits 1 when server.py doesn't exist."""
        runner = CliRunner()
        with (
            patch("mcpforge.cli.AnthropicClient"),
            patch(
                "mcpforge.cli.update_server",
                new=AsyncMock(side_effect=FileNotFoundError("no server.py")),
            ),
        ):
            result = runner.invoke(cli, ["update", str(tmp_path), "add search", "--yes"])
        assert result.exit_code != 0

    def test_update_calls_update_server(self, tmp_path: Path) -> None:
        """update command calls update_server with the path and request."""
        (tmp_path / "server.py").write_text("code")
        mock_update = AsyncMock(return_value=("new code", "new tests"))
        runner = CliRunner()
        with (
            patch("mcpforge.cli.AnthropicClient"),
            patch("mcpforge.cli.update_server", new=mock_update),
            patch("mcpforge.cli.uv_sync", new=AsyncMock(return_value=None)),
            patch("mcpforge.cli.validate_server", new=AsyncMock(return_value=_valid_result())),
        ):
            runner.invoke(cli, ["update", str(tmp_path), "add search tool", "--yes"])
        mock_update.assert_called_once()


class TestFromOpenAPI:
    @pytest.mark.parametrize("limit", ["0", "-1"])
    def test_openapi_limit_requires_positive_value(self, limit: str) -> None:
        result = CliRunner().invoke(
            cli,
            [
                "generate",
                "ignored",
                "--from-openapi",
                "tests/fixtures/openapi-auth-tickets.json",
                "--openapi-limit",
                limit,
                "--dry-run",
            ],
        )

        assert result.exit_code == 2
        assert "Invalid value for '--openapi-limit'" in result.output

    def test_from_openapi_skips_extract_plan(self, tmp_path: Path) -> None:
        """--from-openapi skips extract_plan and calls parse_openapi instead."""
        spec_file = tmp_path / "spec.json"
        spec_file.write_text(
            '{"openapi": "3.0.0", "info": {"title": "Test"}, "paths": {'
            '"/x": {"get": {"operationId": "get_x", "summary": "Get X",'
            ' "responses": {"200": {"description": "ok"}}}}}}'
        )

        mock_extract = AsyncMock(return_value=_mock_plan())
        mock_parse = MagicMock(return_value=_mock_plan())
        runner = CliRunner()

        with (
            patch("mcpforge.cli.AnthropicClient"),
            patch("mcpforge.cli.extract_plan", new=mock_extract),
            patch("mcpforge.cli.parse_openapi", new=mock_parse),
            patch("mcpforge.cli.load_spec", return_value={}),
        ):
            runner.invoke(
                cli,
                [
                    "generate",
                    "A test server",
                    "--from-openapi",
                    str(spec_file),
                    "--dry-run",
                    "--yes",
                ],
            )

        mock_extract.assert_not_called()
        mock_parse.assert_called_once()

    def test_from_openapi_dry_run_exits_0(self, tmp_path: Path) -> None:
        """--from-openapi --dry-run exits 0."""
        spec_file = tmp_path / "spec.json"
        spec_file.write_text("{}")
        runner = CliRunner()

        with (
            patch("mcpforge.cli.AnthropicClient"),
            patch("mcpforge.cli.parse_openapi", return_value=_mock_plan()),
            patch("mcpforge.cli.load_spec", return_value={}),
        ):
            result = runner.invoke(
                cli,
                ["generate", "ignored", "--from-openapi", str(spec_file), "--dry-run", "--yes"],
            )
        assert result.exit_code == 0


class TestLanguageFlag:
    def test_language_typescript_calls_generate_server_ts(self, tmp_path: Path) -> None:
        """--language typescript calls generate_server_ts instead of the Python generator."""
        mock_gen_ts = AsyncMock(return_value="ts server code")
        mock_gen_tests_ts = AsyncMock(return_value="ts test code")
        runner = CliRunner()

        with (
            patch("mcpforge.cli.AnthropicClient"),
            patch("mcpforge.cli.extract_plan", new=AsyncMock(return_value=_mock_plan())),
            patch("mcpforge.cli.generate_server_ts", new=mock_gen_ts),
            patch("mcpforge.cli.generate_tests_ts", new=mock_gen_tests_ts),
            patch("mcpforge.cli.write_server_ts", return_value=tmp_path),
            patch("mcpforge.cli.validate_server_ts", new=AsyncMock(return_value=_valid_result())),
        ):
            result = runner.invoke(
                cli,
                [
                    "generate",
                    "A test server",
                    "--language",
                    "typescript",
                    "--yes",
                    "--output",
                    str(tmp_path),
                ],
            )
        assert result.exit_code == 0
        mock_gen_ts.assert_called_once()

    @pytest.mark.parametrize(
        "validation_result",
        [
            ValidationResult(lint_errors=["TypeScript error"], errors=["TypeScript error"]),
            ValidationResult(
                syntax_ok=True,
                import_ok=True,
                tests_run=1,
                tests_failed=1,
                test_output="1 failed",
            ),
        ],
        ids=["typecheck-failure", "generated-test-failure"],
    )
    def test_typescript_generation_exits_1_when_validation_fails(
        self, tmp_path: Path, validation_result: ValidationResult
    ) -> None:
        output = tmp_path / "typescript-server"
        validator = AsyncMock(return_value=validation_result)
        with (
            patch("mcpforge.cli._create_cli_client", return_value=object()),
            patch("mcpforge.cli.extract_plan", new=AsyncMock(return_value=_mock_plan())),
            patch("mcpforge.cli.generate_server_ts", new=AsyncMock(return_value="server code")),
            patch("mcpforge.cli.generate_tests_ts", new=AsyncMock(return_value="test code")),
            patch("mcpforge.cli.validate_server_ts", new=validator),
        ):
            result = CliRunner().invoke(
                cli,
                [
                    "generate",
                    "A test server",
                    "--language",
                    "typescript",
                    "--yes",
                    "--output",
                    str(output),
                ],
            )

        assert result.exit_code == 1, result.output
        assert "Status: INVALID" in result.output
        assert "validation not run" not in result.output
        validator.assert_awaited_once_with(output, show_output=True)
        assert (output / "src" / "server.ts").read_text() == "server code"

    def test_typescript_no_execute_writes_and_reports_skipped_validation(
        self, tmp_path: Path
    ) -> None:
        output = tmp_path / "typescript-server"
        runner = CliRunner()
        with (
            patch("mcpforge.cli._create_cli_client", return_value=object()),
            patch("mcpforge.cli.extract_plan", new=AsyncMock(return_value=_mock_plan())),
            patch(
                "mcpforge.cli.generate_server_ts",
                new=AsyncMock(return_value="not valid TypeScript"),
            ),
            patch(
                "mcpforge.cli.generate_tests_ts",
                new=AsyncMock(return_value="also not valid TypeScript"),
            ),
            patch("mcpforge.sandbox.Popen") as mock_exec,
        ):
            result = runner.invoke(
                cli,
                [
                    "generate",
                    "A test server",
                    "--language",
                    "typescript",
                    "--no-execute",
                    "--strict",
                    "--yes",
                    "--output",
                    str(output),
                ],
            )

        assert result.exit_code == 0, result.output
        mock_exec.assert_not_called()
        assert (output / "src" / "server.ts").read_text() == "not valid TypeScript"
        assert (output / "src" / "server.test.ts").read_text() == "also not valid TypeScript"
        assert "GENERATED; validation not run" in result.output
        assert "TypeScript type check: not run" in result.output
        assert "Generated tests: not run" in result.output
        assert "INVALID" not in result.output

    def test_typescript_no_execute_preserves_writer_refusal(self, tmp_path: Path) -> None:
        output = tmp_path / "typescript-server"
        output.mkdir()
        (output / "existing.txt").write_text("keep")
        runner = CliRunner()
        with (
            patch("mcpforge.cli._create_cli_client", return_value=object()),
            patch("mcpforge.cli.extract_plan", new=AsyncMock(return_value=_mock_plan())),
            patch("mcpforge.cli.generate_server_ts", new=AsyncMock(return_value="code")),
            patch("mcpforge.cli.generate_tests_ts", new=AsyncMock(return_value="tests")),
            patch("mcpforge.sandbox.Popen") as mock_exec,
        ):
            result = runner.invoke(
                cli,
                [
                    "generate",
                    "A test server",
                    "--language",
                    "typescript",
                    "--no-execute",
                    "--yes",
                    "--output",
                    str(output),
                ],
            )

        assert result.exit_code == 1
        assert (output / "existing.txt").read_text() == "keep"
        assert not (output / "src").exists()
        mock_exec.assert_not_called()

    def test_invalid_language_fails(self) -> None:
        """--language with invalid value exits nonzero."""
        runner = CliRunner()
        result = runner.invoke(cli, ["generate", "desc", "--language", "ruby"])
        assert result.exit_code != 0


class TestInteractiveFlag:
    def test_openapi_interactive_feedback_creates_client_before_refinement(
        self, tmp_path: Path
    ) -> None:
        spec_file = tmp_path / "spec.json"
        spec_file.write_text("{}")
        mock_client = object()
        mock_refine = AsyncMock(return_value=_mock_plan())
        runner = CliRunner()

        with (
            patch("mcpforge.cli._create_cli_client", return_value=mock_client) as client_factory,
            patch("mcpforge.cli.parse_openapi", return_value=_mock_plan()),
            patch("mcpforge.cli.load_spec", return_value={}),
            patch("mcpforge.cli.refine_plan", new=mock_refine),
        ):
            result = runner.invoke(
                cli,
                [
                    "generate",
                    "ignored",
                    "--from-openapi",
                    str(spec_file),
                    "--interactive",
                    "--dry-run",
                ],
                input="add a tool\n\n",
            )

        assert result.exit_code == 0, result.output
        client_factory.assert_called_once()
        assert mock_refine.await_args.args[2] is mock_client

    def test_interactive_calls_refine_plan_on_input(self) -> None:
        """--interactive calls refine_plan when user provides feedback."""
        refined_plan = ServerPlan(
            name="Enhanced Todo",
            slug="enhanced-todo",
            description="Enhanced",
            tools=[
                ToolDef(name="create_todo", description="Create", params=[]),
                ToolDef(name="delete_todo", description="Delete", params=[]),
            ],
        )
        mock_refine = AsyncMock(return_value=refined_plan)
        runner = CliRunner()

        with (
            patch("mcpforge.cli.AnthropicClient"),
            patch("mcpforge.cli.extract_plan", new=AsyncMock(return_value=_mock_plan())),
            patch("mcpforge.cli.refine_plan", new=mock_refine),
        ):
            # Provide one feedback line then empty to proceed, then dry-run exits
            runner.invoke(
                cli,
                ["generate", "A todo server", "--interactive", "--dry-run"],
                input="add a delete tool\n\n",
            )

        mock_refine.assert_called_once()

    def test_interactive_empty_input_proceeds_without_refine(self) -> None:
        """--interactive with immediate empty input skips refine_plan."""
        mock_refine = AsyncMock(return_value=_mock_plan())
        runner = CliRunner()

        with (
            patch("mcpforge.cli.AnthropicClient"),
            patch("mcpforge.cli.extract_plan", new=AsyncMock(return_value=_mock_plan())),
            patch("mcpforge.cli.refine_plan", new=mock_refine),
        ):
            runner.invoke(
                cli,
                ["generate", "A todo server", "--interactive", "--dry-run"],
                input="\n",  # immediate empty = proceed
            )

        mock_refine.assert_not_called()


def test_openapi_cli_honors_stdio():
    with patch("mcpforge.cli._display_plan") as display:
        result = CliRunner().invoke(
            cli,
            [
                "generate",
                "example",
                "--from-openapi",
                "tests/fixtures/openapi-auth-tickets.json",
                "--transport",
                "stdio",
                "--dry-run",
            ],
        )
    assert result.exit_code == 0, result.output
    assert display.call_args.args[0].transport == "stdio"


@pytest.mark.parametrize("transport", ["sse", "streamable-http"])
def test_openapi_typescript_rejects_http_transport_before_planning(transport):
    with patch("mcpforge.cli.parse_openapi") as parse:
        result = CliRunner().invoke(
            cli,
            [
                "generate",
                "example",
                "--from-openapi",
                "tests/fixtures/openapi-auth-tickets.json",
                "--language",
                "typescript",
                "--transport",
                transport,
                "--dry-run",
            ],
        )
    assert result.exit_code != 0
    assert "TypeScript supports stdio transport only" in result.output
    parse.assert_not_called()


def test_openapi_typescript_defaults_to_stdio():
    with patch("mcpforge.cli._display_plan") as display:
        result = CliRunner().invoke(
            cli,
            [
                "generate",
                "example",
                "--from-openapi",
                "tests/fixtures/openapi-auth-tickets.json",
                "--language",
                "typescript",
                "--dry-run",
            ],
        )
    assert result.exit_code == 0, result.output
    assert display.call_args.args[0].transport == "stdio"


@pytest.mark.parametrize("options", [["--language", "typescript"], ["--transport", "stdio"]])
def test_provider_plan_uses_stdio(options):
    with (
        patch("mcpforge.cli._display_plan") as display,
        patch("mcpforge.cli._create_cli_client"),
        patch("mcpforge.cli.extract_plan", new=AsyncMock(return_value=_mock_plan())),
    ):
        result = CliRunner().invoke(cli, ["generate", "example", *options, "--dry-run"])
    assert result.exit_code == 0, result.output
    assert display.call_args.args[0].transport == "stdio"


@pytest.mark.parametrize("refined", [False, True])
def test_invalid_provider_transport_uses_default(refined):
    invalid_plan = _mock_plan()
    invalid_plan.transport = "websocket"
    args = ["generate", "example", "--dry-run"]
    if refined:
        args.append("--interactive")
    with (
        patch("mcpforge.cli._display_plan") as display,
        patch("mcpforge.cli._create_cli_client"),
        patch("mcpforge.cli.extract_plan", return_value=_mock_plan() if refined else invalid_plan),
        patch("mcpforge.cli.refine_plan", return_value=invalid_plan),
    ):
        result = CliRunner().invoke(cli, args, input="Add a tool\n\n" if refined else None)
    assert result.exit_code == 0, result.output
    assert display.call_args.args[0].transport == "streamable-http"


@pytest.mark.parametrize("options", [["--language", "typescript"], ["--transport", "stdio"]])
def test_refined_openapi_plan_keeps_stdio(options):
    with (
        patch("mcpforge.cli._display_plan") as display,
        patch("mcpforge.cli._create_cli_client"),
        patch("mcpforge.cli.parse_openapi", return_value=_mock_plan()),
        patch("mcpforge.cli.refine_plan", new=AsyncMock(return_value=_mock_plan())),
    ):
        result = CliRunner().invoke(
            cli,
            [
                "generate",
                "example",
                "--from-openapi",
                "tests/fixtures/openapi-auth-tickets.json",
                *options,
                "--interactive",
                "--dry-run",
            ],
            input="Add a tool\n\n",
        )
    assert result.exit_code == 0, result.output
    assert [call.args[0].transport for call in display.call_args_list] == ["stdio", "stdio"]
