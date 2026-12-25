"""Every command writes into a project through the same checked, atomic path."""

import json
import os
import stat
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from click.testing import CliRunner

from mcpforge.cli import cli
from mcpforge.contracts import FailureContract
from mcpforge.failure.codegen import generate_server
from mcpforge.models import ServerPlan, ToolDef, ValidationNotRunResult
from mcpforge.project_files import write_project_files
from mcpforge.writer import write_server_multi

CONTRACT = FailureContract(retryable=True, partial_result_allowed=True)


def _plan(*names, contract=CONTRACT):
    return ServerPlan(
        name="Probe",
        description="Probe",
        tools=[
            ToolDef(name=name, description="Probe", params=[], failure_contract=contract)
            for name in names
        ],
    )


def _files(folder: Path) -> dict[str, bytes]:
    return {str(p.relative_to(folder)): p.read_bytes() for p in folder.rglob("*") if p.is_file()}


def test_a_hard_linked_file_elsewhere_never_changes_and_modes_stay(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    outside = tmp_path / "outside.py"
    outside.write_text("mine")
    outside.chmod(0o750)
    os.link(outside, project / "server.py")
    write_project_files({"server.py": "new", "tools/a.py": "a"}, project)
    assert outside.read_text() == "mine"
    assert (project / "server.py").read_text() == "new"
    assert stat.S_IMODE((project / "server.py").stat().st_mode) == 0o750
    plain = tmp_path / "plain"
    plain.touch()
    assert (project / "tools/a.py").stat().st_mode == plain.stat().st_mode
    assert set(_files(project)) == {"server.py", "tools/a.py"}


def test_a_link_inside_the_project_is_kept(tmp_path):
    (tmp_path / "real.py").write_text("old")
    (tmp_path / "server.py").symlink_to("real.py")
    write_project_files({"server.py": "new"}, tmp_path)
    assert (tmp_path / "server.py").is_symlink()
    assert (tmp_path / "real.py").read_text() == "new"


@pytest.mark.parametrize(
    "names",
    [
        ("README.md", "server.py"),
        ("tools/Foo.py", "tools/foo.py"),
        ("tools/\u00e9.py", "tools/e\u0301.py"),
        ("tools", "tools/a.py"),
        ("keep.txt/a.py", "server.py"),
        ("folder", "server.py"),
        ("loop", "server.py"),
    ],
)
def test_conflicting_destinations_are_refused_before_writing(tmp_path, names):
    (tmp_path / "server.py").write_text("old")
    (tmp_path / "keep.txt").write_text("old")
    (tmp_path / "README.md").symlink_to("server.py")
    (tmp_path / "loop").symlink_to("loop")
    (tmp_path / "folder").mkdir()
    before = _files(tmp_path)
    with pytest.raises(ValueError):
        write_project_files(dict.fromkeys(names, "new"), tmp_path)
    assert _files(tmp_path) == before
    assert not (tmp_path / "tools").exists()


def test_a_failed_write_leaves_the_old_files(tmp_path):
    (tmp_path / "a.py").write_text("old")
    with pytest.raises(UnicodeEncodeError):
        write_project_files({"a.py": "new", "b.py": "\ud800"}, tmp_path)
    real_open = Path.open
    opened = 0

    def fail_second(self, *args, **kwargs):
        nonlocal opened
        opened += 1
        if opened == 2:
            raise OSError("disk full")
        return real_open(self, *args, **kwargs)

    with patch.object(Path, "open", fail_second), pytest.raises(OSError, match="disk full"):
        write_project_files({"a.py": "new", "b.py": "new"}, tmp_path)
    assert [path.name for path in tmp_path.iterdir()] == ["a.py"]
    assert (tmp_path / "a.py").read_text() == "old"


def test_tool_names_that_differ_only_in_case(tmp_path):
    with pytest.raises(ValueError, match="same destination"):
        generate_server(_plan("Foo", "foo"), tmp_path / "multi", "python-multi")
    assert not (tmp_path / "multi").exists()
    generate_server(_plan("Foo", "foo"), tmp_path / "single", "python-single")
    manifest = json.loads((tmp_path / "single" / "failure_contracts.json").read_text())
    assert set(manifest) == {"Foo", "foo"}


def test_generated_name_variant_cannot_replace_a_project_file(tmp_path):
    files = {"server.py": "code", "Failure_Contracts.json": "{}", "readme.md": "x"}
    write_server_multi(_plan("a"), files, "test", tmp_path)
    written = _files(tmp_path)
    assert list(json.loads(written["failure_contracts.json"])) == ["a"]
    assert written["README.md"] != b"x"
    assert not {"Failure_Contracts.json", "readme.md"} & set(written)


@pytest.mark.parametrize(
    ("args", "linked"),
    [
        (["contracts", "pagination-example", "cursor", "--force", "--output"], "README.md"),
        (["init", "Probe", "--force", "--output"], "server.py"),
        (["contracts", "pagination-docs", "--path"], "README.md"),
    ],
)
def test_commands_refuse_an_escaping_link_with_a_message(tmp_path, args, linked):
    project = tmp_path / "project"
    project.mkdir()
    outside = tmp_path / "outside"
    outside.write_text("mine")
    (project / linked).symlink_to(outside)
    result = CliRunner().invoke(cli, [*args, str(project)])
    assert result.exit_code == 1
    assert isinstance(result.exception, SystemExit), result.exception
    assert "escapes output" in result.output
    assert outside.read_text() == "mine"
    assert [path.name for path in project.iterdir()] == [linked]


def test_failure_docs_refuses_an_escaping_link(tmp_path):
    docs = tmp_path / "docs"
    docs.mkdir()
    outside = tmp_path / "outside.md"
    outside.write_text(Path("docs/FAILURE-SEMANTICS.md").read_text().replace("upstream", "x"))
    before = outside.read_text()
    (docs / "F.md").symlink_to(outside)
    result = CliRunner().invoke(cli, ["contracts", "failure-docs", "--path", str(docs / "F.md")])
    assert result.exit_code == 1
    assert "escapes output" in result.output
    assert outside.read_text() == before


@pytest.mark.parametrize("linked", ["server.py", "test_server.py", "server.py.bak"])
def test_cli_update_refuses_an_escaping_link_before_the_model_call(tmp_path, linked):
    project = tmp_path / "project"
    project.mkdir()
    (project / "server.py").write_text("old")
    outside = tmp_path / "outside"
    outside.write_text("mine")
    (project / linked).unlink(missing_ok=True)
    (project / linked).symlink_to(outside)
    with (
        patch("mcpforge.cli._create_cli_client"),
        patch("mcpforge.cli.update_server", new=AsyncMock(return_value=("a", "b"))) as call,
        patch("mcpforge.cli.uv_sync", new=AsyncMock(return_value="skipped")),
    ):
        result = CliRunner().invoke(cli, ["update", str(project), "change", "--yes"])
    assert result.exit_code == 1
    assert "escapes output" in result.output
    call.assert_not_called()
    assert outside.read_text() == "mine"


async def test_mcp_update_refuses_an_escaping_link_before_the_model_call(tmp_path, monkeypatch):
    from mcpforge import mcp_server

    monkeypatch.setenv("MCPFORGE_WORKSPACE", str(tmp_path))
    project = tmp_path / "project"
    project.mkdir()
    outside = tmp_path / "outside"
    outside.write_text("mine")
    (project / "server.py").symlink_to(outside)
    with (
        patch("mcpforge.mcp_server._get_client"),
        patch("mcpforge.mcp_server.update_server", new=AsyncMock(return_value=("a", "b"))) as call,
        patch("mcpforge.mcp_server.uv_sync", new=AsyncMock(return_value="skipped")),
        pytest.raises(ValueError, match="escapes output"),
    ):
        await mcp_server.update(str(project), "change")
    call.assert_not_called()
    assert outside.read_text() == "mine"


@pytest.mark.parametrize("multi", [False, True])
def test_self_heal_does_not_write_through_a_hard_link(tmp_path, multi):
    """The repair after validation uses the checked path as well."""
    project = tmp_path / "project"
    outside = tmp_path / "outside.py"

    async def link_then_fail(*_args, **_kwargs):
        if not outside.exists():
            os.link(project / "server.py", outside)
        result = ValidationNotRunResult(errors=["broken"])
        return type("Failed", (), {**result.model_dump(), "is_valid": False, "tests_ok": False})()

    args = ["generate", "x", "--yes", "--output", str(project), *(["--multi-file"] * multi)]
    with (
        patch("mcpforge.cli._create_cli_client"),
        patch("mcpforge.cli.extract_plan", new=AsyncMock(return_value=_plan("a"))),
        patch("mcpforge.cli.generate_server", new=AsyncMock(return_value="first")),
        patch(
            "mcpforge.cli.generate_server_multi", new=AsyncMock(return_value={"server.py": "first"})
        ),
        patch("mcpforge.cli.generate_tests", new=AsyncMock(return_value="tests")),
        patch("mcpforge.cli.check_plan_conformance", return_value=[]),
        patch("mcpforge.cli.uv_sync", new=AsyncMock(return_value=None)),
        patch("mcpforge.cli.validate_server", new=link_then_fail),
        patch("mcpforge.cli.attempt_fix", new=AsyncMock(return_value="fixed")),
    ):
        CliRunner().invoke(cli, args)
    assert (project / "server.py").read_text() == "fixed"
    assert outside.read_text() == "first"


@pytest.mark.parametrize("extra", [[], ["--dry-run"]])
def test_cli_refuses_repeated_names_before_generating(tmp_path, extra):
    generate = AsyncMock(return_value="code")
    with (
        patch("mcpforge.cli._create_cli_client"),
        patch("mcpforge.cli.extract_plan", new=AsyncMock(return_value=_plan("a", "a"))),
        patch("mcpforge.cli.generate_server", new=generate),
        patch("mcpforge.cli.generate_tests", new=generate),
    ):
        out = tmp_path / "out"
        result = CliRunner().invoke(cli, ["generate", "x", "--yes", "--output", str(out), *extra])
    assert result.exit_code == 1
    assert "must be unique" in result.output
    generate.assert_not_called()


@pytest.mark.parametrize(
    ("first", "refined", "code"), [(("a", "a"), ("a", "b"), 0), (("a", "b"), ("a", "a"), 1)]
)
def test_cli_checks_names_again_after_refinement(first, refined, code):
    with (
        patch("mcpforge.cli._create_cli_client"),
        patch("mcpforge.cli.extract_plan", new=AsyncMock(return_value=_plan(*first))),
        patch("mcpforge.cli.refine_plan", new=AsyncMock(return_value=_plan(*refined))),
    ):
        result = CliRunner().invoke(
            cli, ["generate", "x", "--dry-run", "--interactive"], input="rename\n\n"
        )
    assert result.exit_code == code
    assert "must be unique" in result.output


@pytest.mark.parametrize("dry_run", [False, True])
async def test_mcp_generate_refuses_repeated_names_before_generating(dry_run):
    from mcpforge import mcp_server

    generate = AsyncMock(return_value="code")
    with (
        patch("mcpforge.mcp_server._get_client"),
        patch("mcpforge.mcp_server.extract_plan", new=AsyncMock(return_value=_plan("a", "a"))),
        patch("mcpforge.mcp_server.generate_server", new=generate),
        pytest.raises(ValueError, match="must be unique"),
    ):
        await mcp_server.generate("x", dry_run=dry_run)
    generate.assert_not_called()


def test_repeated_names_without_failure_contracts_still_plan():
    plan = _plan("a", "a", contract=None)
    with (
        patch("mcpforge.cli._create_cli_client"),
        patch("mcpforge.cli.extract_plan", new=AsyncMock(return_value=plan)),
    ):
        result = CliRunner().invoke(cli, ["generate", "x", "--dry-run"])
    assert result.exit_code == 0, result.output


def test_a_linked_server_file_is_refused_instead_of_dropped(tmp_path):
    (tmp_path / "README.md").write_text("old")
    (tmp_path / "server.py").symlink_to("README.md")
    with pytest.raises(ValueError, match="same destination"):
        write_server_multi(_plan("a"), {"server.py": "code"}, "test", tmp_path, force=True)
    assert (tmp_path / "README.md").read_text() == "old"


def test_output_folder_may_be_a_dangling_link(tmp_path):
    (tmp_path / "link").symlink_to(tmp_path / "real", target_is_directory=True)
    write_project_files({"server.py": "new"}, tmp_path / "link")
    assert (tmp_path / "real/server.py").read_text() == "new"


@pytest.mark.parametrize("language", ["python", "typescript"])
@pytest.mark.parametrize("problem", ["nonempty", "link"])
def test_cli_checks_the_folder_before_generating(tmp_path, language, problem):
    linked = "README.md"
    if problem == "link":
        (tmp_path / linked).symlink_to(tmp_path.parent / "outside.md")
    else:
        (tmp_path / "mine.txt").write_text("mine")
    generate = AsyncMock(return_value="code")
    with (
        patch("mcpforge.cli._create_cli_client"),
        patch("mcpforge.cli.extract_plan", new=AsyncMock(return_value=_plan("a"))),
        patch("mcpforge.cli.generate_server", new=generate),
        patch("mcpforge.cli.generate_server_ts", new=generate),
        patch("mcpforge.cli.generate_tests", new=generate),
        patch("mcpforge.cli.generate_tests_ts", new=generate),
    ):
        args = ["generate", "x", "--yes", "--language", language, "--output", str(tmp_path)]
        result = CliRunner().invoke(cli, args + ["--force"] * (problem == "link"))
    assert result.exit_code == 1
    assert ("escapes output" if problem == "link" else "not empty") in result.output
    generate.assert_not_called()


async def test_mcp_generate_checks_the_folder_before_generating(tmp_path, monkeypatch):
    from mcpforge import mcp_server

    monkeypatch.setenv("MCPFORGE_WORKSPACE", str(tmp_path))
    (tmp_path / "mine.txt").write_text("mine")
    generate = AsyncMock(return_value="code")
    with (
        patch("mcpforge.mcp_server._get_client"),
        patch("mcpforge.mcp_server.extract_plan", new=AsyncMock(return_value=_plan("a"))),
        patch("mcpforge.mcp_server.generate_server", new=generate),
        patch("mcpforge.mcp_server.generate_tests", new=generate),
        pytest.raises(FileExistsError, match="not empty"),
    ):
        await mcp_server.generate("x", output_path=".")
    generate.assert_not_called()


@pytest.mark.parametrize("command", ["generate", "init", "update"])
def test_system_errors_are_messages(tmp_path, command):
    (tmp_path / "server.py").write_text("old")
    args = {
        "generate": ["generate", "x", "--yes", "--force", "--output", str(tmp_path)],
        "init": ["init", "Probe", "--force", "--output", str(tmp_path)],
        "update": ["update", str(tmp_path), "change", "--yes"],
    }[command]
    with (
        patch("mcpforge.cli._create_cli_client"),
        patch("mcpforge.cli.extract_plan", new=AsyncMock(return_value=_plan("a"))),
        patch("mcpforge.cli.generate_server", new=AsyncMock(return_value="code")),
        patch("mcpforge.cli.generate_tests", new=AsyncMock(return_value="code")),
        patch("mcpforge.cli.update_server", new=AsyncMock(return_value=("a", "b"))),
        patch.object(Path, "replace", side_effect=OSError(28, "No space left on device")),
    ):
        result = CliRunner().invoke(cli, args)
    assert result.exit_code == 1
    assert isinstance(result.exception, SystemExit), result.exception
    assert "No space left" in result.output
    assert _files(tmp_path) == {"server.py": b"old"}
