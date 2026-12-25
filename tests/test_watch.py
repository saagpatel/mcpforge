"""generate --watch: trust card beside the code, tested with fixtures and a replay client."""

from __future__ import annotations

import io
import json
import shutil
import subprocess
from functools import partial
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from click.testing import CliRunner
from rich.console import Console

from mcpforge import cli as cli_module
from mcpforge.models import ServerPlan, ToolDef, ValidationResult
from mcpforge.replay_client import ReplayClient
from mcpforge.watch import MIN_TEXT, check_mcp_audit, needs_real_keys, parse_version, run_watch

CARDS = Path(__file__).parent / "fixtures" / "trust_cards"


def plan(env: list[str] | None = None) -> ServerPlan:
    return ServerPlan(
        name="Files",
        description="d",
        tools=[ToolDef(name="list_files", description="d", params=[], read_only_hint=True)],
        env_vars=env or [],
        external_packages=[],
        transport="stdio",
    )


class FakeRun:
    """Stands in for subprocess.run: answers version, docker info and the trust call."""

    def __init__(
        self,
        version: str = "mcp-audit, version 4.1.0",
        docker_ok: bool = True,
        card: str | None = None,
    ):
        self.version, self.docker_ok, self.card = version, docker_ok, card
        self.calls: list[list[str]] = []

    def __call__(self, argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        self.calls.append(argv)
        if "--version" in argv:
            return subprocess.CompletedProcess(argv, 0, self.version + "\n", "")
        if argv[1:] == ["info"]:
            return subprocess.CompletedProcess(argv, 0 if self.docker_ok else 1, "", "")
        out = Path(argv[argv.index("--out") + 1])
        if self.card:
            (out / "card.json").write_text((CARDS / self.card).read_text())
            (out / "card.html").write_text("<html>card</html>")
        return subprocess.CompletedProcess(argv, 1, "", "")


def which(name: str) -> str | None:
    return f"/bin/{name}"


def test_versions() -> None:
    assert parse_version("mcp-audit, version 4.1.0") == (4, 1, 0)
    assert parse_version("nothing") is None


def test_missing_and_old_mcp_audit_say_so_clearly() -> None:
    with pytest.raises(ValueError, match=f"{MIN_TEXT} or newer.*not found"):
        check_mcp_audit(lambda name: None)
    with pytest.raises(ValueError, match="found 3.0.0"):
        check_mcp_audit(which, FakeRun("mcp-audit, version 3.0.0"))
    assert check_mcp_audit(which, FakeRun("mcp-audit, version 4.10.1")) == "/bin/mcp-audit"


def test_keys_mean_no_run_and_no_process(tmp_path: Path) -> None:
    run = FakeRun()
    outcome = run_watch(tmp_path, plan(["OPENWEATHER_API_KEY", "REGION"]), run=run, which=which)
    assert outcome.status == "not_run" and "OPENWEATHER_API_KEY" in outcome.message
    assert "REGION" not in outcome.message and run.calls == []
    assert needs_real_keys(plan(["FILES_ROOT"])) == []


def test_no_container_app_means_no_card(tmp_path: Path) -> None:
    outcome = run_watch(tmp_path, plan(), run=FakeRun(docker_ok=False), which=which)
    assert outcome.status == "no_card" and "no container app is running" in outcome.message
    assert not (tmp_path / "trust-card.json").exists()


def test_old_audit_means_no_card_and_no_trust_call(tmp_path: Path) -> None:
    run = FakeRun("mcp-audit, version 4.0.0")
    outcome = run_watch(tmp_path, plan(), run=run, which=which)
    assert outcome.status == "no_card" and "4.1.0 or newer" in outcome.message
    assert all("trust" not in call for call in run.calls)


def test_clean_card_is_saved_beside_the_code(tmp_path: Path) -> None:
    outcome = run_watch(tmp_path, plan(), run=FakeRun(card="clean.json"), which=which)
    assert outcome.status == "card" and outcome.verdict == "no_mismatches_observed"
    assert json.loads((tmp_path / "trust-card.json").read_text())["schema"].startswith(
        "mcp-audit.trust-card"
    )
    assert (tmp_path / "trust-card.html").read_text() == "<html>card</html>"
    assert "not proof of safety" in outcome.message
    assert outcome.mismatches == []


def test_planted_write_in_a_read_only_tool_names_the_tool(tmp_path: Path) -> None:
    outcome = run_watch(tmp_path, plan(), run=FakeRun(card="planted-write.json"), which=which)
    assert outcome.status == "card" and outcome.verdict == "do_not_install"
    assert any("[list_files]" in line for line in outcome.mismatches)


def test_run_without_a_card_is_reported(tmp_path: Path) -> None:
    outcome = run_watch(tmp_path, plan(), run=FakeRun(card=None), which=which)
    assert outcome.status == "no_card" and "mcp-audit reported" in outcome.message


SERVER = '''"""Files."""

from fastmcp import FastMCP

mcp = FastMCP("Files")


@mcp.tool
async def list_files(directory: str = ".") -> dict:
    """List."""
    return {}
'''


def passing() -> ValidationResult:
    return ValidationResult(syntax_ok=True, import_ok=True, tests_passed=True, tests_run=1)


def generate(tmp_path: Path, *extra: str, execute: bool = False) -> tuple[Any, str]:
    client = ReplayClient(plan(), [SERVER, "def test_ok():\n    assert True\n"])
    buffer = io.StringIO()
    args = ["generate", "x", "-o", str(tmp_path / "out"), "--yes", "-t", "stdio", *extra]
    with (
        patch("mcpforge.cli._create_cli_client", return_value=client),
        patch.object(cli_module, "console", Console(file=buffer, width=200)),
        patch("mcpforge.cli.uv_sync", AsyncMock(return_value=None)),
        patch("mcpforge.cli.validate_server", AsyncMock(return_value=passing())),
    ):
        result = CliRunner().invoke(cli_module.cli, args if execute else [*args, "--no-execute"])
    return result, buffer.getvalue()


def test_generate_without_watch_does_nothing_extra(tmp_path: Path) -> None:
    with patch("mcpforge.cli.run_watch") as watch:
        result, _ = generate(tmp_path, execute=True)
    assert result.exit_code == 0 and not watch.called


def test_watch_is_skipped_with_no_execute(tmp_path: Path) -> None:
    with patch("mcpforge.cli.run_watch") as watch:
        result, shown = generate(tmp_path, "--watch")
    assert result.exit_code == 0 and not watch.called and "--watch was skipped" in shown


def test_generate_watch_with_missing_audit_still_finishes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(shutil, "which", lambda name: None)
    result, shown = generate(tmp_path, "--watch", execute=True)
    assert result.exit_code == 0, result.output
    assert (tmp_path / "out" / "server.py").is_file()
    assert not (tmp_path / "out" / "trust-card.json").exists()
    assert "No card was made" in shown and f"{MIN_TEXT} or newer" in shown


def test_generate_watch_saves_card_from_the_replay_run(tmp_path: Path) -> None:
    fake = partial(run_watch, run=FakeRun(card="planted-write.json"), which=which)
    with patch("mcpforge.cli.run_watch", fake):
        result, shown = generate(tmp_path, "--watch", execute=True)
    out = tmp_path / "out"
    assert result.exit_code == 0, result.output
    assert (out / "trust-card.json").is_file() and (out / "trust-card.html").is_file()
    assert "TBC-READONLY-WRITE [list_files]" in shown


def test_an_unexpected_error_in_watch_never_fails_generation(tmp_path: Path) -> None:
    with patch("mcpforge.cli.run_watch", side_effect=RuntimeError("boom")):
        result, shown = generate(tmp_path, "--watch", execute=True)
    assert result.exit_code == 0 and "No card was made: RuntimeError" in shown


def test_bad_card_output_is_not_saved(tmp_path: Path) -> None:
    class Garbage(FakeRun):
        def __call__(self, argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            if argv[1:2] == ["trust"]:
                out = Path(argv[argv.index("--out") + 1])
                (out / "card.json").write_bytes(b"\xff\xfe not json")
                (out / "card.html").write_text("<html>")
                return subprocess.CompletedProcess(argv, 0, "", "")
            return FakeRun.__call__(self, argv, **kwargs)

    outcome = run_watch(tmp_path, plan(), run=Garbage(), which=which)
    assert outcome.status == "no_card" and not (tmp_path / "trust-card.json").exists()
    bad_code = FakeRun(card="clean.json")
    original = bad_code.__call__

    def exit_two(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        done = original(argv, **kwargs)
        if argv[1:2] == ["trust"]:
            return subprocess.CompletedProcess(argv, 2, "", "boom")
        return done

    outcome = run_watch(tmp_path, plan(), run=exit_two, which=which)
    assert outcome.status == "no_card" and "boom" in outcome.message


def test_an_older_card_is_removed_before_a_new_run(tmp_path: Path) -> None:
    (tmp_path / "trust-card.json").write_text("{}")
    (tmp_path / "trust-card.html").write_text("old")
    outcome = run_watch(tmp_path, plan(), run=FakeRun(docker_ok=False), which=which)
    assert outcome.status == "no_card"
    assert (
        not (tmp_path / "trust-card.json").exists() and not (tmp_path / "trust-card.html").exists()
    )


def test_more_credential_names_count_as_keys() -> None:
    names = ["DATABASE_URL", "SLACK_WEBHOOK_URL", "GITHUB_PAT", "FILES_ROOT"]
    assert needs_real_keys(plan(names)) == ["DATABASE_URL", "GITHUB_PAT", "SLACK_WEBHOOK_URL"]
