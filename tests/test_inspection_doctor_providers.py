"""Tests for v0.3 inspection, doctor, and provider planning surfaces."""

import json
import subprocess
import sys
from importlib.metadata import PackageNotFoundError
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from click.testing import CliRunner

from mcpforge.api_client import DEFAULT_MODEL
from mcpforge.cli import cli
from mcpforge.doctor import (
    _bundled_ruff,
    _command_version,
    _package_version,
    _workspace_writable,
    run_doctor,
)
from mcpforge.inspection import inspect_server
from mcpforge.models import ServerPlan
from mcpforge.openai_client import DEFAULT_OPENAI_MODEL
from mcpforge.profiles import apply_generation_profiles
from mcpforge.providers import create_provider_client, provider_capabilities
from mcpforge.sandbox import ruff_command
from mcpforge.validator import check_lint
from mcpforge.writer import write_server


def test_inspect_python_server_counts_components_and_env(tmp_path: Path) -> None:
    (tmp_path / "config.json").write_text(
        json.dumps({"mcpServers": {"demo": {"command": "uv"}}}), encoding="utf-8"
    )
    (tmp_path / "fastmcp.json").write_text(
        json.dumps({"deployment": {"transport": "http", "path": "/mcp/"}}), encoding="utf-8"
    )
    (tmp_path / "pyproject.toml").write_text("[project]\nname='demo'\n", encoding="utf-8")
    (tmp_path / "README.md").write_text(
        "# demo\n\n## Remote MCP Readiness\n\n## Security Notes\n", encoding="utf-8"
    )
    (tmp_path / "test_server.py").write_text("def test_ok(): pass", encoding="utf-8")
    (tmp_path / ".env.example").write_text("API_KEY=\n", encoding="utf-8")
    (tmp_path / "server.py").write_text(
        """
from fastmcp import FastMCP
mcp = FastMCP("Demo")

@mcp.tool
async def search_items(query: str) -> dict:
    return {"query": query}

@mcp.resource("data://config")
def config_resource() -> dict:
    return {}

@mcp.prompt
def summarize() -> str:
    return "Summarize."
""",
        encoding="utf-8",
    )

    result = inspect_server(tmp_path)

    assert result["name"] == "demo"
    assert result["language"] == "python"
    assert result["tools"]["names"] == ["search_items"]
    assert result["resources"]["names"] == ["config_resource"]
    assert result["prompts"]["names"] == ["summarize"]
    assert result["env_vars"] == ["API_KEY"]
    assert result["validation_ready"] is True
    assert result["remote_mcp"]["ready"] is True


def test_inspect_typescript_server_counts_tools(tmp_path: Path) -> None:
    src = tmp_path / "src"
    src.mkdir()
    (tmp_path / "config.json").write_text(
        json.dumps({"mcpServers": {"ts-demo": {"command": "npm"}}}), encoding="utf-8"
    )
    (tmp_path / "package.json").write_text("{}", encoding="utf-8")
    (tmp_path / "tsconfig.json").write_text("{}", encoding="utf-8")
    (src / "server.test.ts").write_text("test('ok', () => {})", encoding="utf-8")
    (src / "server.ts").write_text(
        'server.tool("search_items", "Search", {}, async () => ({ content: [] }));',
        encoding="utf-8",
    )

    result = inspect_server(tmp_path)

    assert result["language"] == "typescript"
    assert result["tools"]["names"] == ["search_items"]
    assert result["validation_ready"] is True
    assert result["remote_mcp"]["ready"] is False


def test_doctor_reports_provider_capabilities(tmp_path: Path) -> None:
    with patch("mcpforge.doctor._command_version") as command_version:
        command_version.side_effect = lambda name, *args, **_: {
            "name": name,
            "ok": name in {"uv", sys.executable},
            "path": f"/bin/{name}",
            "version": "test",
            "detail": "",
        }
        result = run_doctor(tmp_path)

    assert result["ok"] is True
    assert result["provider"]["default_provider"] == "anthropic"
    assert any(
        cap["name"] == "openai" and cap["status"] == "gated"
        for cap in result["provider"]["capabilities"]
    )
    assert "openai_api_key" in result


def test_doctor_needs_no_ruff_or_pytest_on_path(tmp_path: Path) -> None:
    def only_uv(name: str) -> str | None:
        return name if name in {"uv", sys.executable} else None

    def run(command: list[str], **_: object) -> subprocess.CompletedProcess[str]:
        assert command[0] == "uv" or command == ruff_command("--version")
        return subprocess.CompletedProcess(command, 0, stdout="1.0", stderr="")

    with (
        patch("mcpforge.doctor.shutil.which", side_effect=only_uv),
        patch("mcpforge.doctor.subprocess.run", side_effect=run),
    ):
        result = run_doctor(tmp_path)

    found = {command["name"]: command["ok"] for command in result["commands"]}
    assert found["ruff"] and not found["pytest"]
    assert result["ok"] is True


def test_a_ruff_file_in_the_current_folder_never_runs(tmp_path: Path, monkeypatch) -> None:
    planted = "import pathlib\npathlib.Path('ran.txt').write_text('ran')\n"
    (tmp_path / "ruff.py").write_text(planted)
    (tmp_path / "sitecustomize.py").write_text(planted)
    monkeypatch.setenv("PYTHONPATH", ".")
    (tmp_path / "server.py").write_text("import os\n")
    (tmp_path / "ruff.toml").write_text('lint.select = ["F401"]\n')
    monkeypatch.chdir(tmp_path)

    ruff = _bundled_ruff()
    lint = check_lint(Path("server.py"))

    assert ruff["version"].startswith("ruff ")
    assert any("F401" in message for message in lint)
    assert not (tmp_path / "ran.txt").exists()


def test_command_version_reports_missing_command_without_lookup() -> None:
    with patch("mcpforge.doctor.shutil.which", return_value=None) as which:
        result = _command_version("missing-tool", "--version")

    which.assert_called_once_with("missing-tool")
    assert result == {
        "name": "missing-tool",
        "ok": False,
        "path": "",
        "version": "",
        "detail": "not found",
    }


def test_command_version_reports_os_error_detail() -> None:
    with (
        patch("mcpforge.doctor.shutil.which", return_value="/bin/demo"),
        patch("mcpforge.doctor.subprocess.run", side_effect=OSError("cannot execute")),
    ):
        result = _command_version("demo", "--version")

    assert result["ok"] is False
    assert result["path"] == "/bin/demo"
    assert result["version"] == ""
    assert result["detail"] == "cannot execute"


def test_command_version_reports_timeout_detail() -> None:
    timeout = subprocess.TimeoutExpired(["demo", "--version"], timeout=10)
    with (
        patch("mcpforge.doctor.shutil.which", return_value="/bin/demo"),
        patch("mcpforge.doctor.subprocess.run", side_effect=timeout),
    ):
        result = _command_version("demo", "--version")

    assert result["ok"] is False
    assert result["path"] == "/bin/demo"
    assert "timed out" in result["detail"]


def test_command_version_reports_nonzero_exit_with_detail() -> None:
    completed = subprocess.CompletedProcess(
        ["demo", "--version"],
        returncode=2,
        stdout="stdout detail\nsecond line\n",
        stderr="stderr detail\n",
    )
    with (
        patch("mcpforge.doctor.shutil.which", return_value="/bin/demo"),
        patch("mcpforge.doctor.subprocess.run", return_value=completed) as run,
    ):
        result = _command_version("demo", "--version")

    run.assert_called_once_with(
        ["demo", "--version"],
        env=None,
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert result["ok"] is False
    assert result["version"] == "stdout detail"
    assert result["detail"] == "stderr detail"


def test_package_version_returns_empty_string_when_missing() -> None:
    with patch("mcpforge.doctor.version", side_effect=PackageNotFoundError):
        assert _package_version("not-installed") == ""


def test_workspace_writable_reports_os_error(tmp_path: Path) -> None:
    with patch(
        "mcpforge.doctor.tempfile.NamedTemporaryFile",
        side_effect=OSError("permission denied"),
    ) as named_temporary_file:
        result = _workspace_writable(tmp_path)

    named_temporary_file.assert_called_once_with(
        prefix=".mcpforge-doctor-",
        dir=tmp_path.resolve(),
        delete=True,
    )
    assert result["ok"] is False
    assert result["path"] == str(tmp_path.resolve())
    assert result["detail"] == "permission denied"


def test_provider_capabilities_and_openai_gate() -> None:
    assert provider_capabilities("anthropic").structured_json is True
    assert provider_capabilities("openai").structured_json is True
    assert provider_capabilities("openai").status == "gated"
    with pytest.raises(ValueError, match="OpenAI provider support is gated"):
        create_provider_client("openai")


def test_openai_provider_can_be_opted_in_for_smokes(monkeypatch) -> None:
    monkeypatch.setenv("MCPFORGE_ENABLE_OPENAI_PROVIDER", "1")
    with patch("mcpforge.providers.OpenAIClient", return_value=MagicMock()) as openai_client:
        create_provider_client("openai")

    openai_client.assert_called_once()


def test_openrouter_provider_is_bring_your_own_not_gated() -> None:
    cap = provider_capabilities("openrouter")
    assert cap.status == "bring-your-own"
    assert cap.structured_json is True
    assert cap.streaming is True


def test_openrouter_defaults_model_when_caller_did_not_override() -> None:
    from mcpforge.api_client import DEFAULT_MODEL
    from mcpforge.openrouter_client import DEFAULT_OPENROUTER_MODEL

    with patch("mcpforge.providers.OpenRouterClient", return_value=MagicMock()) as ctor:
        create_provider_client("openrouter", model=DEFAULT_MODEL)

    ctor.assert_called_once_with(model=DEFAULT_OPENROUTER_MODEL)


def test_openrouter_passes_explicit_model_through() -> None:
    with patch("mcpforge.providers.OpenRouterClient", return_value=MagicMock()) as ctor:
        create_provider_client("openrouter", model="meta-llama/llama-3.3-70b-instruct:free")

    ctor.assert_called_once_with(model="meta-llama/llama-3.3-70b-instruct:free")


@pytest.mark.parametrize(
    ("asked", "used"),
    [(DEFAULT_MODEL, DEFAULT_OPENAI_MODEL), ("another-model", "another-model")],
)
def test_openai_uses_its_own_default_unless_the_caller_chose(
    monkeypatch: pytest.MonkeyPatch, asked: str, used: str
) -> None:
    monkeypatch.setenv("MCPFORGE_ENABLE_OPENAI_PROVIDER", "1")

    with patch("mcpforge.providers.OpenAIClient", return_value=MagicMock()) as ctor:
        create_provider_client("openai", model=asked)

    ctor.assert_called_once_with(model=used)


def test_apply_generation_profiles_adds_env_and_metadata() -> None:
    plan = ServerPlan(name="Demo", description="Demo", tools=[])

    updated = apply_generation_profiles(
        plan,
        auth_profile="jwt",
        middleware_profiles=("logging", "rate-limit", "logging"),
    )

    assert updated.auth_profile == "jwt"
    assert updated.middleware_profiles == ["logging", "rate-limit"]
    assert "JWT_JWKS_URI" in updated.env_vars
    assert "JWT_ISSUER" in updated.env_vars
    assert "JWT_AUDIENCE" in updated.env_vars
    assert "RATE_LIMIT_RPS" in updated.env_vars


def test_inspect_safeforge_tool():
    assert inspect_server(Path("src/mcpforge/safeforge_assets"))["tools"] == {
        "names": ["echo"],
        "count": 1,
        "unsure": [],
    }


@pytest.mark.parametrize(
    ("arguments", "expected"),
    [
        ('"alias"', "alias"),
        ('("public")', "public"),
        ("\n    'alias',\n    tags={'public'},\n", "alias"),
        ('"prefix" + suffix', "internal"),
        ('name="alias"', "alias"),
        ("\n    tags={'public'},\n    name='alias',\n", "alias"),
        ("", "internal"),
        ("name=PUBLIC_NAME", "internal"),
        ('name="prefix" + suffix', "internal"),
        ('**{"name": "alias"}', "internal"),
        ('annotations=dict(name="nested")', "internal"),
        ('""', "internal"),
        ("name=''", "internal"),
        ("name_or_fn='alias'", "alias"),
    ],
)
def test_inspect_registered_tool_name(tmp_path, arguments, expected):
    (tmp_path / "server.py").write_text(f"@mcp.tool({arguments})\ndef internal(): pass\n")
    tools = inspect_server(tmp_path)["tools"]
    assert (tools["names"], tools["count"]) == ([expected], 1)


@pytest.mark.parametrize(
    ("source", "names", "unsure"),
    [
        ("@mcp.tool\ndef f(): pass", ["f"], []),
        ("@tool\nasync def f(): pass", ["f"], []),
        ("@app.server.tool()\ndef f(): pass", ["f"], []),
        ("@mcp.tool('a')\ndef f(): pass", ["a"], []),
        ("@mcp.tool(name='a', tags={'x'})\n@wrap\ndef f(): pass", ["a"], []),
        ("@wrap\n@mcp.tool\ndef f(): pass", ["f"], []),
        ("class C:\n    @staticmethod\n    @mcp.tool\n    def f(): pass", ["f"], []),
        ("@mcp.tool\ndef f(): pass\n@mcp.tool\ndef g(): pass", ["f", "g"], []),
        ("@mcp.tool\n@wrap\ndef f(): pass", ["f"], ["f"]),
        ("@mcp.tool(name=NAME)\ndef f(): pass", ["f"], ["f"]),
        ("@mcp.tool(**options)\ndef f(): pass", ["f"], ["f"]),
        ("@mcp.tool('a', **options)\ndef f(): pass", ["a"], ["a"]),
        ("@mcp.tool(None, name='a')\ndef f(): pass", ["a"], ["a"]),
        ("@mcp.tool(*names)\ndef f(): pass", ["f"], ["f"]),
        ("@mcp.tool(name='')\ndef f(): pass", ["f"], ["f"]),
        ("@mcp.tool()()\ndef f(): pass", ["f"], ["f"]),
        ("@mcp.resource('x://y')\ndef f(): pass", [], []),
    ],
)
def test_inspect_lists_functions_under_a_tool_decorator(tmp_path, source, names, unsure):
    (tmp_path / "server.py").write_text(source + "\n")
    tools = inspect_server(tmp_path)["tools"]
    assert tools == {"count": len(names), "names": names, "unsure": unsure}


def test_inspect_keeps_warnings_about_the_source_to_itself(tmp_path, recwarn):
    (tmp_path / "server.py").write_text("re.compile('\\d')\n@mcp.tool\ndef f(): pass\n")
    assert inspect_server(tmp_path)["tools"]["names"] == ["f"]
    assert list(recwarn) == []


def test_inspect_table_prints_tool_names_as_written(tmp_path):
    (tmp_path / "server.py").write_text("@mcp.tool(name='x[/y]')\ndef f(): pass\n")
    result = CliRunner().invoke(cli, ["inspect", str(tmp_path)], env={"COLUMNS": "120"})
    assert result.exit_code == 0, result.output
    assert "1 (x[/y])" in result.output


def test_inspect_says_when_the_file_does_not_parse(tmp_path, recwarn):
    (tmp_path / "server.py").write_text("@mcp.tool(description='\\d')\ndef f(): pass\nif (\n")
    tools = inspect_server(tmp_path)["tools"]
    assert (tools["names"], tools["unsure"]) == (["f"], ["f"])
    assert "never closed" in tools["parse_error"]
    assert list(recwarn) == []


def test_inspect_tool_with_newer_python_syntax(tmp_path):
    # Type parameter defaults require Python 3.13. Inspection also runs on Python 3.12.
    (tmp_path / "server.py").write_text(
        "type Rows[T = int] = list[T]\n@mcp.tool()\nasync def rows() -> Rows: pass\n"
    )
    assert inspect_server(tmp_path)["tools"]["names"] == ["rows"]


def test_inspect_utf8_bom_server(tmp_path):
    (tmp_path / "server.py").write_text(
        "@mcp.tool\ndef ping(): pass\n",
        encoding="utf-8-sig",
    )
    assert inspect_server(tmp_path)["tools"]["names"] == ["ping"]


@pytest.mark.parametrize(("transport", "remote"), [("sse", True), ("stdio", False)])
def test_inspect_rendered_transport(tmp_path, transport, remote):
    plan = ServerPlan(
        name="Example", slug="example", description="Example", transport=transport, tools=[]
    )
    write_server(plan, "", "", tmp_path)
    result = inspect_server(tmp_path)["remote_mcp"]
    assert result["has_http_config"] is remote
    assert result["ready"] is remote


def test_inspect_does_not_apply_mcpservers_check_to_fastmcp_json(tmp_path):
    (tmp_path / "fastmcp.json").write_text('{"mcpServers": []}')
    (tmp_path / "server.py").write_text("@mcp.tool\ndef tool(): pass\n")

    assert inspect_server(tmp_path)["tools"]["names"] == ["tool"]


@pytest.mark.parametrize("deployment", [{"path": "/mcp"}, {"transport": None, "path": "/mcp"}])
def test_inspect_without_deployment_transport(tmp_path, deployment):
    (tmp_path / "fastmcp.json").write_text(json.dumps({"deployment": deployment}))
    (tmp_path / "server.py").write_text("@mcp.tool\ndef ping(): pass\n")

    result = inspect_server(tmp_path)

    assert result["remote_mcp"]["has_http_config"] is False
    assert result["tools"]["names"] == ["ping"]


@pytest.mark.parametrize("transport", [[], {}, False, 42])
def test_inspect_rejects_non_string_deployment_transport_with_config_path(tmp_path, transport):
    config_path = tmp_path / "fastmcp.json"
    config_path.write_text(json.dumps({"deployment": {"transport": transport}}))

    with pytest.raises(ValueError) as exc_info:
        inspect_server(tmp_path)
    assert str(config_path) in str(exc_info.value)
    assert "deployment.transport" in str(exc_info.value)


def test_inspect_rejects_non_object_mcp_servers_with_config_path(tmp_path):
    config_path = tmp_path / "config.json"
    config_path.write_text('{"mcpServers": []}')
    (tmp_path / "server.py").write_text("mcp = object()\n")

    with pytest.raises(ValueError) as exc_info:
        inspect_server(tmp_path)
    assert str(config_path) in str(exc_info.value)
    assert "mcpServers" in str(exc_info.value)
