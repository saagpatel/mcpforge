"""Nothing is generated or written when the output folder or the tool names won't do."""

import json
import os
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from click.testing import CliRunner

from mcpforge import mcp_server
from mcpforge.cli import cli
from mcpforge.contracts import FailureContract, default_contract
from mcpforge.failure.codegen import generate_server
from mcpforge.models import ServerPlan, ToolDef
from mcpforge.openapi import parse_openapi
from mcpforge.writer import write_server, write_server_multi, write_server_ts

CONTRACT = FailureContract(retryable=True, partial_result_allowed=True)
WRITERS = {
    "single": lambda plan, out: write_server(plan, "new", "new", out, force=True),
    "multi": lambda plan, out: write_server_multi(
        plan, {"server.py": "new", "tools/a.py": "new"}, "new", out, force=True
    ),
    "typescript": lambda plan, out: write_server_ts(plan, "new", "new", out, force=True),
}


def _plan(*names, contract=CONTRACT):
    tools = [ToolDef(name=n, description="x", params=[], failure_contract=contract) for n in names]
    return ServerPlan(name="Probe", description="x", tools=tools)


def _models(module, plan):
    """Replace every model call; the returned mock counts the paid generation calls."""
    generate = AsyncMock(return_value="code")
    factory = "_get_client" if module == "mcp_server" else "_create_cli_client"
    replaced = {
        factory: lambda *_: object(),
        "extract_plan": AsyncMock(return_value=plan),
        "generate_server": generate,
        "generate_server_ts": generate,
        "generate_server_multi": generate,
        "generate_tests": generate,
        "generate_tests_ts": generate,
    }
    return generate, patch.multiple(f"mcpforge.{module}", **replaced)


@pytest.mark.parametrize("place", [Path.symlink_to, Path.hardlink_to])
@pytest.mark.parametrize(
    ("kind", "linked"),
    [
        *[("single", n) for n in ("server.py", ".env.example", "failure_runtime.py")],
        *[("multi", n) for n in ("tools/a.py", "README.md", "failure_contracts.json")],
        *[("typescript", n) for n in ("src/server.ts", "package.json", ".gitignore")],
    ],
)
def test_forced_writers_stop_at_a_link_before_writing(tmp_path, kind, linked, place):
    project, outside = tmp_path / "project", tmp_path / "outside"
    outside.write_text("mine")
    (project / linked).parent.mkdir(parents=True)
    place(project / linked, outside)
    with pytest.raises(ValueError, match="is a link|escapes output directory"):
        WRITERS[kind](_plan("a"), project)
    assert outside.read_text() == "mine"
    assert [p for p in project.rglob("*") if p.is_file()] == [project / linked]


@pytest.mark.parametrize(("kind", "folder"), [("multi", "tools"), ("typescript", "src")])
def test_forced_writers_stop_at_a_linked_folder(tmp_path, kind, folder):
    project, outside = tmp_path / "project", tmp_path / "outside"
    project.mkdir()
    outside.mkdir()
    (project / folder).symlink_to(outside, target_is_directory=True)
    with pytest.raises(ValueError, match="link|escapes"):
        WRITERS[kind](_plan("a"), project)
    assert list(outside.iterdir()) == []
    assert [p.name for p in project.iterdir()] == [folder]


def test_the_project_folder_itself_may_be_a_link(tmp_path):
    (tmp_path / "real").mkdir()
    (tmp_path / "link").symlink_to(tmp_path / "real", target_is_directory=True)
    WRITERS["single"](_plan("a"), tmp_path / "link")
    assert (tmp_path / "real/server.py").read_text() == "new"


@pytest.mark.parametrize(
    "command", [["contracts", "pagination-example", "cursor"], ["init", "Probe"]]
)
def test_forced_commands_report_a_link(tmp_path, command):
    outside, project = tmp_path / "outside", tmp_path / "project"
    outside.write_text("mine")
    project.mkdir()
    (project / "README.md").symlink_to(outside)
    result = CliRunner().invoke(cli, [*command, "--force", "--output", str(project)])
    assert result.exit_code == 1 and isinstance(result.exception, SystemExit)
    assert "README.mdisalink" in "".join(result.output.split())
    assert outside.read_text() == "mine"
    assert [p.name for p in project.iterdir()] == ["README.md"]


@pytest.mark.parametrize("language", ["python", "typescript"])
@pytest.mark.parametrize("problem", ["not empty", "is a link"])
def test_generate_checks_the_folder_before_the_paid_calls(tmp_path, language, problem):
    (tmp_path / "README.md").symlink_to(tmp_path.parent / "outside")
    generate, models = _models("cli", _plan("a"))
    args = ["generate", "x", "--yes", "--language", language, "--output", str(tmp_path)]
    with models:
        result = CliRunner().invoke(cli, args + ["--force"] * (problem == "is a link"))
    assert result.exit_code == 1
    assert "".join(problem.split()) in "".join(result.output.split())
    generate.assert_not_called()


async def test_mcp_generate_checks_the_folder_before_the_paid_calls(tmp_path, monkeypatch):
    monkeypatch.setenv("MCPFORGE_WORKSPACE", str(tmp_path))
    (tmp_path / "mine.txt").touch()
    generate, models = _models("mcp_server", _plan("a"))
    with models, pytest.raises(FileExistsError, match="not empty"):
        await mcp_server.generate("x", output_path=".")
    generate.assert_not_called()


@pytest.mark.parametrize("extra", [[], ["--dry-run"]])
def test_generate_refuses_repeated_names_before_the_paid_calls(tmp_path, extra):
    generate, models = _models("cli", _plan("a", "a"))
    with models:
        args = ["generate", "x", "--yes", "--output", str(tmp_path / "out"), *extra]
        result = CliRunner().invoke(cli, args)
    assert result.exit_code == 1 and "must be unique" in result.output
    generate.assert_not_called()


@pytest.mark.parametrize("dry_run", [False, True])
async def test_mcp_generate_refuses_repeated_names_before_the_paid_calls(dry_run):
    generate, models = _models("mcp_server", _plan("a", "a"))
    with models, pytest.raises(ValueError, match="must be unique"):
        await mcp_server.generate("x", dry_run=dry_run)
    generate.assert_not_called()


@pytest.mark.parametrize(
    ("first", "refined", "code"), [(("a", "a"), ("a", "b"), 0), (("a", "b"), ("a", "a"), 1)]
)
def test_interactive_refinement_can_rename_and_is_checked(first, refined, code):
    _, models = _models("cli", _plan(*first))
    refine = patch("mcpforge.cli.refine_plan", new=AsyncMock(return_value=_plan(*refined)))
    with models, refine:
        args = ["generate", "x", "--dry-run", "--interactive"]
        result = CliRunner().invoke(cli, args, input="rename\n\n")
    assert result.exit_code == code
    assert "must be unique" in result.output


def test_repeated_names_without_contracts_still_plan():
    _, models = _models("cli", _plan("a", "a", contract=None))
    with models:
        assert CliRunner().invoke(cli, ["generate", "x", "--dry-run"]).exit_code == 0


@pytest.mark.parametrize("kind", ["single", "multi"])
def test_openapi_names_that_normalize_to_one_never_share_a_contract(tmp_path, kind):
    ok = {"responses": {"200": {"description": "ok"}}}
    cursor = {"name": "cursor", "in": "query", "schema": {"type": "string"}}
    spec = {"openapi": "3.0.0", "info": {"title": "X", "version": "1"}}
    spec["paths"] = {
        "/a": {"post": {"operationId": "listItems", **ok}},
        "/b": {"get": {"operationId": "list_items", "parameters": [cursor], **ok}},
    }
    plan = parse_openapi(spec)
    assert [default_contract(tool).retryable for tool in plan.tools] == [False, True]
    with pytest.raises(ValueError, match="must be unique"):
        WRITERS[kind](plan, tmp_path / "out")
    assert not (tmp_path / "out").exists()


@pytest.mark.parametrize("server_type", ["python-single", "python-multi"])
def test_fixture_generator_needs_an_empty_folder(tmp_path, server_type):
    out = generate_server(_plan("a"), tmp_path / "new", server_type)
    assert list(json.loads((out / "failure_contracts.json").read_text())) == ["a"]
    (tmp_path / "server.py").write_text("mine")
    with pytest.raises(FileExistsError, match="not empty"):
        generate_server(_plan("a"), tmp_path, server_type)
    assert (tmp_path / "server.py").read_text() == "mine"


@pytest.mark.skipif(os.geteuid() == 0, reason="root may write anywhere")
def test_a_read_only_file_is_a_message(tmp_path):
    (tmp_path / "server.py").touch(mode=0o400)
    result = CliRunner().invoke(cli, ["init", "Probe", "--force", "--output", str(tmp_path)])
    assert result.exit_code == 1 and isinstance(result.exception, SystemExit)
    assert "Permission denied" in result.output
