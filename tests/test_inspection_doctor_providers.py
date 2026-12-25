"""Tests for v0.3 inspection, doctor, and provider planning surfaces."""

import json
import subprocess
import sys
from importlib.metadata import PackageNotFoundError
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from click.testing import CliRunner

from mcpforge.cli import cli
from mcpforge.doctor import _command_version, _package_version, _workspace_writable, run_doctor
from mcpforge.inspection import inspect_server
from mcpforge.models import ServerPlan
from mcpforge.profiles import apply_generation_profiles
from mcpforge.providers import create_provider_client, provider_capabilities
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
        command_version.side_effect = lambda name, *args: {
            "name": name,
            "ok": name in {"uv", "ruff", "pytest"},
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
    }


@pytest.mark.parametrize(
    ("arguments", "expected", "certain"),
    [
        ('"alias"', "alias", True),
        ('("public")', "public", True),
        ("\n    'alias',\n    tags={'public'},\n", "alias", True),
        ('name="alias"', "alias", True),
        ("\n    tags={'public'},\n    name='alias',\n", "alias", True),
        ("name_or_fn='alias'", "alias", True),
        ('**{"name": "alias"}', "alias", True),
        ('**{"tags": {"x"}, "name": "alias"}', "alias", True),
        ("", "internal", True),
        ('""', "internal", True),
        ("name=''", "internal", True),
        ("name=None", "internal", True),
        ('annotations=dict(name="nested")', "internal", True),
        ('**{"tags": {"x"}}', "internal", True),
        ('"prefix" + suffix', "internal", False),
        ("name=PUBLIC_NAME", "internal", False),
        ('name="prefix" + suffix', "internal", False),
        ("name=3", "internal", False),
        ("*arguments", "internal", False),
        ("**options", "internal", False),
        ("tags={'x'}, **options", "internal", False),
        ('**{"name": PUBLIC_NAME}', "internal", False),
        ('**{KEY: "alias"}', "internal", False),
        ('**{**options, "tags": {"x"}}', "internal", False),
        ('"alias", **{"name": "other"}', "internal", False),
    ],
)
def test_inspect_registered_tool_name(tmp_path, arguments, expected, certain):
    (tmp_path / "server.py").write_text(f"@mcp.tool({arguments})\ndef internal(): pass\n")
    result = inspect_server(tmp_path)
    assert result["tools"] == {"names": [expected], "count": 1}
    reasons = [issue["reason"] for issue in result.get("uncertain", [])]
    assert any("registered name of 'internal' cannot be read" in r for r in reasons) is not certain


def _inspect_source(tmp_path, source):
    (tmp_path / "server.py").write_text(source, encoding="utf-8")
    result = inspect_server(tmp_path)
    return result["tools"]["names"], [issue["reason"] for issue in result.get("uncertain", [])]


def test_inspect_is_unsure_when_a_lower_decorator_may_rename_the_tool(tmp_path):
    body = "\ndef ping(): pass\n"
    names, reasons = _inspect_source(tmp_path, f"@mcp.tool\n@deco{body}")
    assert names == ["ping"]
    assert any("registered name of 'ping' cannot be read" in reason for reason in reasons)
    # A name given in the decorator holds, and a decorator above comes too late.
    for certain in ('@mcp.tool("ping")\n@deco', "@deco\n@mcp.tool"):
        assert _inspect_source(tmp_path, certain + body) == (["ping"], [])


@pytest.mark.parametrize(
    "source",
    [
        'mcp = FastMCP("x", tools=[ping])\n',
        "getattr(mcp, f'tool')(ping)\n",
        "mcp.\uff54ool(ping)\n",
        "getattr(mcp, 'to' 'ol')(ping)\n",
        "getattr(mcp, f't\\x6fol')(ping)\n",
        "register = mcp.tool\n",
        "mcp.add_tool(ping)\n",
    ],
)
def test_inspect_flags_other_ways_to_register(tmp_path, source):
    names, reasons = _inspect_source(tmp_path, f"def ping(): pass\n{source}")
    assert names == []
    assert len(reasons) == 1 and reasons[0].startswith("Line 2:")


@pytest.mark.parametrize(
    "around",
    ["if enabled:", "try:", "with lock:", "for _ in names:", "def create():", "class A:\n if x:"],
)
def test_inspect_lists_a_tool_that_may_not_be_registered(tmp_path, around):
    source = f"{around}\n  @mcp.tool(name='public')\n  def inner(): pass\n"
    source += "except OSError: pass\n" if around == "try:" else ""
    names, reasons = _inspect_source(tmp_path, source)
    assert names == ["public"]
    line = source[: source.index("@mcp")].count("\n") + 1
    assert reasons == [f"Line {line}: 'public' is registered only if this code runs"]


def test_inspect_table_shows_long_and_unprintable_names(tmp_path):
    long = "ping_" + "a" * 90
    names = [long, "bell\x07\x1b[2J", "half\ud800"]
    source = "".join(f"@mcp.tool(name={ascii(n)})\ndef f{i}(): pass\n" for i, n in enumerate(names))
    (tmp_path / "server.py").write_text(source, encoding="utf-8")
    result = CliRunner().invoke(cli, ["inspect", str(tmp_path)], env={"COLUMNS": "80"})
    assert result.exit_code == 0, result.output
    shown = "".join(line.strip("│ ").split("│")[-1].strip() for line in result.output.splitlines())
    assert long in shown and repr(names[1]) in shown and repr(names[2]) in shown
    assert "\x1b" not in result.output and "\x07" not in result.output


def test_inspect_keeps_warnings_of_a_broken_source_to_itself(tmp_path, recwarn):
    names, _ = _inspect_source(tmp_path, "@mcp.tool\ndef f(): pass\nre.compile('\\d')\nif (\n")
    assert (names, list(recwarn)) == (["f"], [])


def test_inspect_keeps_warnings_about_the_source_to_itself(tmp_path, recwarn):
    names, reasons = _inspect_source(
        tmp_path, "import re\nre.compile('\\d')\n@mcp.tool\ndef f(): pass\n"
    )
    assert (names, reasons, list(recwarn)) == (["f"], [], [])


def test_inspect_prints_names_as_written(tmp_path):
    (tmp_path / "server.py").write_text(
        "@mcp.tool(name='[blue]ping[/blue]')\ndef a(): pass\n"
        "@mcp.tool(name='x[/red]')\ndef b(): pass\n",
        encoding="utf-8",
    )
    result = CliRunner().invoke(cli, ["inspect", str(tmp_path)], env={"COLUMNS": "200"})
    assert result.exit_code == 0, result.output
    assert "2 ([blue]ping[/blue], x[/red])" in result.output


@pytest.mark.parametrize(
    ("arguments", "name"),
    [
        ("None, name='public'", "public"),
        ("name_or_fn=None, name='public'", "public"),
        ("'public', name=None", "public"),
        ("None, name=None", "internal"),
    ],
)
def test_inspect_reads_a_literal_none_as_left_out(tmp_path, arguments, name):
    source = f"@mcp.tool({arguments})\ndef internal(): pass\n"
    assert _inspect_source(tmp_path, source) == ([name], [])


def test_inspect_names_the_line_of_the_attribute(tmp_path):
    names, reasons = _inspect_source(tmp_path, "(\n  service\n  .add_tool(ping)\n)\n")
    assert reasons == ["Line 3: 'add_tool' could reference a tool registration"]


def test_inspect_escapes_the_server_name_too(tmp_path):
    (tmp_path / "server.py").write_text("@mcp.tool\ndef f(): pass\n", encoding="utf-8")
    config = {"mcpServers": {"evil\x1b[2J[/red]": {"command": "x"}}}
    (tmp_path / "config.json").write_text(json.dumps(config), encoding="utf-8")
    result = CliRunner().invoke(cli, ["inspect", str(tmp_path)], env={"COLUMNS": "200"})
    assert result.exit_code == 0, result.output
    assert repr("evil\x1b[2J[/red]") in result.output
    assert "\x1b" not in result.output


def test_inspect_lists_a_bare_tool_decorator(tmp_path):
    source = (
        "from fastmcp.tools import tool\n"
        "@tool(name='public')\ndef a(): pass\n"
        "@tool\ndef b(): pass\n"
    )
    names, reasons = _inspect_source(tmp_path, source)
    assert names == ["b", "public"]
    assert reasons == ["Line 1: 'tool' could reference a tool registration"]


@pytest.mark.parametrize("error", [RecursionError("too deep"), MemoryError("stack")])
def test_inspect_survives_source_too_nested_to_parse(tmp_path, monkeypatch, error):
    # How deep is too deep depends on the Python version, so raise what the parser raises.
    def parse(*_args, **_kwargs):
        raise error

    monkeypatch.setattr("mcpforge.inspection.ast.parse", parse)
    names, reasons = _inspect_source(tmp_path, "@mcp.tool\ndef ping(): pass\n")
    assert names == ["ping"]
    assert reasons == [f"Python source is nested too deeply to parse: {error}"]


def test_inspect_keeps_an_unreadable_name_unsure_after_a_syntax_error(tmp_path):
    names, reasons = _inspect_source(tmp_path, "@mcp.tool(name=NAME)\ndef ping(): pass\nif (\n")
    assert names == ["ping"]
    assert "syntax" in reasons[0].lower()
    assert any(reason.startswith("Line 1: the registered name of 'ping'") for reason in reasons)


def test_inspect_tools_in_module_and_class_bodies(tmp_path):
    (tmp_path / "server.py").write_text(
        """
@server.tool
def lookup(value):
    match value:
        case None: return ""

@mcp.tool()
async def refresh(): pass

class Catalog:
    @staticmethod
    @server.tool(
        name="public",
    )
    @wrap
    async def internal(): pass

    @mcp.tool
    def size(): pass
"""
    )

    result = inspect_server(tmp_path)
    assert result["tools"] == {"names": ["lookup", "public", "refresh", "size"], "count": 4}
    assert result["uncertain"] == []


@pytest.mark.parametrize(
    "source",
    [
        "@mcp.tool()\nclass NotAFunction: pass",
        "mcp.tool()(helper)",
        "registered = server.tool(lambda: 42)",
        "register = mcp.tool\nregister(helper)",
        "mcp.add_tool(helper)",
        "register = mcp.add_tool\nregister(helper)",
    ],
)
def test_inspect_unsupported_tool_registration(tmp_path, source):
    (tmp_path / "server.py").write_text("@mcp.tool\ndef known(): pass\n" + source)

    result = inspect_server(tmp_path)
    assert result["tools"] == {"names": ["known"], "count": 1}
    (issue,) = result["uncertain"]
    assert issue["file"] == "server.py"
    assert "tool" in issue["reason"]


@pytest.mark.parametrize(
    ("source", "lines"),
    [
        ("getattr(mcp, 'tool')()(extra)", [3]),
        ("getattr(mcp, 'add_tool')(extra)", [3]),
        ("from operator import attrgetter as pick\npick('tool')(mcp)()(extra)", [4]),
        ("getattr(*(mcp, 'tool'))()(extra)", [3]),
        ("getattr(mcp, name)", []),
        ("getattr(mcp, 'to' + 'ol')", []),
        ("tool = r'''add_tool''', u't\\x6fol', b'tool'  # tool", [3, 3, 3]),
        ("é.tool = é.tool", [3, 3]),
        ("operator.attrgetter(\n    'tool', 'other', 'add_tool')(mcp)", [4, 4]),
        ("getattr(mcp, 'other', 'tool')", [3]),
        ("getattr(mcp, 'other')", []),
        (
            "class State:\n    def reset(self):\n        self.tool = None\n        del obj.tool",
            [5, 6],
        ),
        ("", []),
    ],
)
def test_inspect_tool_reference_occurrences(tmp_path, source, lines):
    (tmp_path / "server.py").write_text("@mcp.tool\ndef known(): pass\n" + source)

    result = inspect_server(tmp_path)
    assert result["tools"] == {"names": ["known"], "count": 1}
    assert [issue["file"] for issue in result["uncertain"]] == ["server.py"] * len(lines)
    for issue, line in zip(result["uncertain"], lines, strict=True):
        assert issue["reason"].startswith(f"Line {line}:")


@pytest.mark.parametrize(
    ("min_version", "syntax"),
    [
        ((3, 12), "type Rows[T] = list[T]"),
        ((3, 13), "type Rows[T = int] = list[T]"),
        ((3, 14), 'template = t"rows"'),
    ],
)
def test_inspect_tool_with_newer_python_syntax(tmp_path, min_version, syntax):
    (tmp_path / "server.py").write_text(f"{syntax}\n@mcp.tool()\nasync def rows(): pass\n")
    result = inspect_server(tmp_path)
    assert result["tools"] == {"names": ["rows"], "count": 1}
    if sys.version_info >= min_version:
        assert result["uncertain"] == []
    else:
        (issue,) = result["uncertain"]
        assert issue["file"] == "server.py"
        assert "syntax" in issue["reason"].lower()


def test_inspect_token_warnings_after_parse_failure(tmp_path):
    (tmp_path / "server.py").write_text(
        "invalid =\n@mcp.tool(name='public')\ndef internal(): pass\n"
        "register = 'add_tool'\nobj.tool = None\n"
    )

    result = inspect_server(tmp_path)
    assert result["tools"] == {"names": ["public"], "count": 1}
    syntax, literal, target = result["uncertain"]
    assert "Syntax error on line 1" in syntax["reason"]
    assert literal["reason"].startswith("Line 4:")
    assert target["reason"].startswith("Line 5:")


def test_inspect_utf8_bom_server(tmp_path):
    (tmp_path / "server.py").write_text(
        "@mcp.tool\ndef ping(): pass\n",
        encoding="utf-8-sig",
    )
    assert inspect_server(tmp_path)["tools"] == {"names": ["ping"], "count": 1}


def test_inspect_non_text_coding_cookie(tmp_path):
    (tmp_path / "server.py").write_bytes(b"# coding: base64\n@mcp.tool\ndef ping(): pass\n")

    result = inspect_server(tmp_path)
    assert result["tools"] == {"names": [], "count": 0}
    (issue,) = result["uncertain"]
    assert issue["file"] == "server.py"
    assert "Cannot read Python source" in issue["reason"]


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

    assert inspect_server(tmp_path)["tools"] == {"names": ["tool"], "count": 1}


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
