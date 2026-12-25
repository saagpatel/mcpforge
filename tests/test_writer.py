"""Tests for mcpforge writer module."""

import json

import pytest

from mcpforge.contracts import FailureContract, default_contract
from mcpforge.models import PromptDef, ResourceDef, ServerPlan, ToolDef, ToolParam
from mcpforge.openapi import parse_openapi
from mcpforge.writer import _validate_rel_path, write_server, write_server_multi, write_server_ts


def _sample_plan(**kwargs) -> ServerPlan:
    defaults = {
        "name": "Todo Manager",
        "slug": "todo-manager",
        "description": "A server for managing TODO items",
        "version": "0.1.0",
        "tools": [
            ToolDef(
                name="create_todo",
                description="Create a todo",
                params=[ToolParam(name="title", type="str", description="Title")],
            )
        ],
        "env_vars": [],
        "external_packages": [],
    }
    return ServerPlan(**{**defaults, **kwargs})


@pytest.mark.parametrize("multi", [False, True])
def test_failure_artifacts_are_opt_in(tmp_path, multi):
    def write(plan, out):
        if multi:
            write_server_multi(plan, {"server.py": "server code"}, "test code", out)
        else:
            write_server(plan, "server code", "test code", out)

    legacy = tmp_path / "legacy"
    write(_sample_plan(), legacy)
    assert {path.name for path in legacy.iterdir()} == {
        "server.py",
        "test_server.py",
        "pyproject.toml",
        "README.md",
        "config.json",
        ".env.example",
        "fastmcp.json",
    }

    explicit = ToolDef(
        name="explicit",
        description="Explicit",
        params=[],
        failure_contract=FailureContract(retryable=True, partial_result_allowed=False),
    )
    derived = ToolDef(name="derived", description="Derived", params=[], read_only_hint=True)
    opted_in = tmp_path / "opted-in"
    write(_sample_plan(tools=[explicit, derived]), opted_in)
    assert (opted_in / "failure_runtime.py").is_file()
    assert json.loads((opted_in / "failure_contracts.json").read_text()) == {
        "explicit": explicit.failure_contract.model_dump(),
        "derived": default_contract(derived).model_dump(),
    }


@pytest.mark.parametrize("multi", [False, True])
def test_openapi_pagination_opts_into_failure_artifacts(tmp_path, multi):
    plan = parse_openapi(
        {
            "openapi": "3.0.0",
            "info": {"title": "Paged API", "version": "1.0"},
            "paths": {
                "/items": {
                    "get": {
                        "operationId": "list_items",
                        "parameters": [
                            {"name": "cursor", "in": "query", "schema": {"type": "string"}}
                        ],
                        "responses": {"200": {"description": "ok"}},
                    }
                }
            },
        }
    )
    assert plan.tools[0].pagination is not None
    if multi:
        write_server_multi(plan, {"server.py": "server code"}, "test code", tmp_path)
    else:
        write_server(plan, "server code", "test code", tmp_path)
    assert (tmp_path / "failure_runtime.py").is_file()
    assert json.loads((tmp_path / "failure_contracts.json").read_text()) == {
        plan.tools[0].name: default_contract(plan.tools[0]).model_dump()
    }


class TestWriteServer:
    def test_creates_all_five_files(self, tmp_path):
        plan = _sample_plan()
        out = tmp_path / "output"
        write_server(plan, "server code", "test code", out)
        assert (out / "server.py").exists()
        assert (out / "test_server.py").exists()
        assert (out / "pyproject.toml").exists()
        assert (out / "README.md").exists()
        assert (out / "config.json").exists()

    def test_server_py_contains_provided_code(self, tmp_path):
        plan = _sample_plan()
        out = tmp_path / "output"
        write_server(plan, "MY UNIQUE SERVER CODE", "test code", out)
        assert "MY UNIQUE SERVER CODE" in (out / "server.py").read_text()

    def test_test_server_py_contains_provided_code(self, tmp_path):
        plan = _sample_plan()
        out = tmp_path / "output"
        write_server(plan, "server code", "MY UNIQUE TEST CODE", out)
        assert "MY UNIQUE TEST CODE" in (out / "test_server.py").read_text()

    def test_pyproject_toml_contains_slug(self, tmp_path):
        plan = _sample_plan()
        out = tmp_path / "output"
        write_server(plan, "s", "t", out)
        content = (out / "pyproject.toml").read_text()
        assert "todo-manager" in content

    def test_pyproject_toml_contains_version(self, tmp_path):
        plan = _sample_plan()
        out = tmp_path / "output"
        write_server(plan, "s", "t", out)
        content = (out / "pyproject.toml").read_text()
        assert "0.1.0" in content

    def test_pyproject_toml_contains_fastmcp_dependency(self, tmp_path):
        plan = _sample_plan()
        out = tmp_path / "output"
        write_server(plan, "s", "t", out)
        content = (out / "pyproject.toml").read_text()
        assert "fastmcp>=3.4.10,<4" in content
        assert "mcp>=1.30.0" in content

    def test_pyproject_toml_testpaths_is_dot(self, tmp_path):
        plan = _sample_plan()
        out = tmp_path / "output"
        write_server(plan, "s", "t", out)
        content = (out / "pyproject.toml").read_text()
        assert 'testpaths = ["."]' in content

    def test_readme_contains_plan_name(self, tmp_path):
        plan = _sample_plan()
        out = tmp_path / "output"
        write_server(plan, "s", "t", out)
        content = (out / "README.md").read_text()
        assert "Todo Manager" in content

    def test_config_json_is_valid_json(self, tmp_path):
        plan = _sample_plan()
        out = tmp_path / "output"
        write_server(plan, "s", "t", out)
        content = (out / "config.json").read_text()
        parsed = json.loads(content)
        assert isinstance(parsed, dict)

    def test_raises_file_exists_error_on_non_empty_dir(self, tmp_path):
        plan = _sample_plan()
        out = tmp_path / "output"
        out.mkdir()
        (out / "existing.txt").write_text("existing")
        with pytest.raises(FileExistsError):
            write_server(plan, "s", "t", out)

    def test_force_overwrites_non_empty_dir(self, tmp_path):
        plan = _sample_plan()
        out = tmp_path / "output"
        out.mkdir()
        (out / "existing.txt").write_text("existing")
        write_server(plan, "new server code", "new test code", out, force=True)
        assert "new server code" in (out / "server.py").read_text()

    def test_external_packages_in_pyproject(self, tmp_path):
        plan = _sample_plan(external_packages=["httpx", "pydantic"])
        out = tmp_path / "output"
        write_server(plan, "s", "t", out)
        content = (out / "pyproject.toml").read_text()
        assert "httpx" in content
        assert "pydantic" in content

    def test_env_vars_in_readme(self, tmp_path):
        plan = _sample_plan(env_vars=["API_KEY", "DATABASE_URL"])
        out = tmp_path / "output"
        write_server(plan, "s", "t", out)
        content = (out / "README.md").read_text()
        assert "API_KEY" in content

    def test_readme_lists_openapi_locations_and_profiles(self, tmp_path):
        plan = _sample_plan(
            tools=[
                ToolDef(
                    name="get_item",
                    description="Get item",
                    params=[
                        ToolParam(
                            name="item_id",
                            type="str",
                            description="Item ID",
                            location="path",
                        )
                    ],
                    auth="api_key",
                    auth_env_var="ITEMS_API_KEY",
                )
            ],
            auth_profile="api-key",
            middleware_profiles=["logging", "timing"],
            env_vars=["ITEMS_API_KEY", "MCPFORGE_SERVER_API_KEY"],
        )
        out = tmp_path / "output"
        write_server(plan, "s", "t", out)
        content = (out / "README.md").read_text()
        assert "`item_id` (`str`, path)" in content
        assert "Auth credential env var: `ITEMS_API_KEY`" in content
        assert "Auth profile: `api-key`" in content
        assert "`logging`" in content

    def test_writes_env_example_and_fastmcp_config(self, tmp_path):
        plan = _sample_plan(env_vars=["API_KEY"], external_packages=["httpx"])
        out = tmp_path / "output"
        write_server(plan, "s", "t", out)

        assert (out / ".env.example").read_text() == "API_KEY=\n"
        config = json.loads((out / "fastmcp.json").read_text())
        assert config["source"]["entrypoint"] == "mcp"
        assert "httpx" in config["environment"]["dependencies"]
        assert "mcp>=1.30.0" in config["environment"]["dependencies"]
        assert config["deployment"]["profiles"]["local_http"]["url"] == "http://127.0.0.1:8000/mcp"
        assert config["deployment"]["profiles"]["production_http"]["requires_auth"] is False
        assert "env" not in config["deployment"]

    def test_readme_includes_remote_mcp_readiness(self, tmp_path):
        plan = _sample_plan(auth_profile="api-key", env_vars=["MCPFORGE_SERVER_API_KEY"])
        out = tmp_path / "output"
        write_server(plan, "s", "t", out)

        content = (out / "README.md").read_text()
        assert "## Remote MCP Readiness" in content
        assert "Production HTTP" in content
        assert "MCPFORGE_SERVER_API_KEY" in content

    @pytest.mark.parametrize("transport", ["stdio", "sse", "streamable-http"])
    def test_readme_uses_configured_transport(self, tmp_path, transport):
        plan = _sample_plan(transport=transport)
        out = tmp_path / "output"
        write_server(plan, "s", "t", out)
        deployment = json.loads((out / "fastmcp.json").read_text())["deployment"]
        readme = (out / "README.md").read_text()
        assert "fastmcp run fastmcp.json\n" in readme
        config = json.loads(readme.split("```json\n")[1].split("```")[0])["mcpServers"][plan.slug]
        if transport == "stdio":
            assert config["command"] == "uv"
            assert "server.py" in config["args"]
        else:
            path = deployment["path"]
            assert config == {"transport": transport, "url": f"http://localhost:8000{path}"}
            assert f"`{path}`" in readme
            if transport == "sse":
                assert "`/messages/`" in readme
                assert "/mcp/" not in readme

    def test_readme_lists_resources_and_prompts(self, tmp_path):
        plan = _sample_plan(
            resources=[
                ResourceDef(
                    uri_pattern="data://config",
                    name="config_resource",
                    description="Read config",
                )
            ],
            prompts=[PromptDef(name="summarize", description="Summarize items")],
        )
        out = tmp_path / "output"
        write_server(plan, "s", "t", out)
        content = (out / "README.md").read_text()
        assert "data://config" in content
        assert "summarize" in content

    def test_creates_nested_output_dir(self, tmp_path):
        plan = _sample_plan()
        out = tmp_path / "nested" / "deep" / "output"
        write_server(plan, "s", "t", out)
        assert out.exists()
        assert (out / "server.py").exists()

    def test_returns_resolved_path(self, tmp_path):
        plan = _sample_plan()
        out = tmp_path / "output"
        returned = write_server(plan, "s", "t", out)
        assert returned == out.resolve()


class TestWriteServerTs:
    def test_creates_typescript_project_files(self, tmp_path):
        plan = _sample_plan()
        out = tmp_path / "output"
        write_server_ts(plan, "server code", "test code", out)

        assert (out / "src" / "server.ts").exists()
        assert (out / "src" / "server.test.ts").exists()
        assert (out / "package.json").exists()
        assert (out / "tsconfig.json").exists()
        assert (out / "config.json").exists()

    def test_typescript_config_points_to_npm_start(self, tmp_path):
        plan = _sample_plan()
        out = tmp_path / "output"
        write_server_ts(plan, "server code", "test code", out)

        parsed = json.loads((out / "config.json").read_text())
        server_config = parsed["mcpServers"]["todo-manager"]
        assert server_config["command"] == "npm"
        assert server_config["args"] == ["--prefix", ".", "run", "start"]

    def test_typescript_package_start_runs_source_with_tsx(self, tmp_path):
        plan = _sample_plan()
        out = tmp_path / "output"
        write_server_ts(plan, "server code", "test code", out)

        parsed = json.loads((out / "package.json").read_text())
        assert parsed["scripts"]["start"] == "tsx src/server.ts"
        assert "tsx" in parsed["devDependencies"]
        assert parsed["dependencies"]["@modelcontextprotocol/sdk"] == "^1.32.0"

    def test_typescript_writes_readme_and_env_example(self, tmp_path):
        plan = _sample_plan(env_vars=["API_KEY"])
        out = tmp_path / "output"
        write_server_ts(plan, "server code", "test code", out)

        assert (out / "README.md").exists()
        assert (out / ".env.example").read_text() == "API_KEY=\n"


class TestPathTraversal:
    """Tests for _validate_rel_path and path traversal prevention in write_server_multi."""

    def test_rejects_dotdot_path(self, tmp_path):
        with pytest.raises(ValueError, match="directory traversal"):
            _validate_rel_path("../../etc/passwd", tmp_path)

    def test_rejects_absolute_path(self, tmp_path):
        with pytest.raises(ValueError, match="absolute"):
            _validate_rel_path("/tmp/evil.py", tmp_path)

    def test_rejects_null_byte(self, tmp_path):
        with pytest.raises(ValueError, match="null byte"):
            _validate_rel_path("server\x00.py", tmp_path)

    def test_rejects_hidden_directory(self, tmp_path):
        with pytest.raises(ValueError, match="hidden"):
            _validate_rel_path(".ssh/authorized_keys", tmp_path)

    def test_rejects_dotfile(self, tmp_path):
        with pytest.raises(ValueError, match="hidden"):
            _validate_rel_path(".bashrc", tmp_path)

    def test_allows_nested_relative(self, tmp_path):
        dest = _validate_rel_path("tools/crud.py", tmp_path)
        assert dest.is_relative_to(tmp_path.resolve())

    def test_allows_simple_filename(self, tmp_path):
        dest = _validate_rel_path("server.py", tmp_path)
        assert dest.name == "server.py"

    def test_write_server_multi_rejects_traversal(self, tmp_path):
        plan = _sample_plan()
        out = tmp_path / "output"
        files = {"../../evil.py": "malicious code"}
        with pytest.raises(ValueError, match="directory traversal"):
            write_server_multi(plan, files, "test code", out)

    def test_write_server_multi_allows_safe_paths(self, tmp_path):
        plan = _sample_plan()
        out = tmp_path / "output"
        files = {"server.py": "# server", "tools/utils.py": "# utils"}
        write_server_multi(plan, files, "test code", out)
        assert (out / "server.py").exists()
        assert (out / "tools" / "utils.py").exists()


class TestTemplateInjection:
    """Tests for Jinja2 template injection prevention."""

    def test_rejects_jinja_syntax_in_plan_name(self, tmp_path):
        plan = _sample_plan(name="{{ 7*7 }}")
        out = tmp_path / "output"
        with pytest.raises(ValueError, match="Jinja2 template syntax"):
            write_server(plan, "s", "t", out)

    def test_rejects_jinja_block_in_description(self, tmp_path):
        plan = _sample_plan(description="{% import os %}")
        out = tmp_path / "output"
        with pytest.raises(ValueError, match="Jinja2 template syntax"):
            write_server(plan, "s", "t", out)

    def test_rejects_jinja_syntax_in_nested_tool_param(self, tmp_path):
        plan = _sample_plan(
            tools=[
                ToolDef(
                    name="create_todo",
                    description="Create a todo",
                    params=[ToolParam(name="title", type="str", description="{{ bad }}")],
                )
            ]
        )
        out = tmp_path / "output"
        with pytest.raises(ValueError, match="Jinja2 template syntax"):
            write_server(plan, "s", "t", out)

    def test_allows_normal_plan_fields(self, tmp_path):
        plan = _sample_plan(name="Todo Manager", description="A todo server")
        out = tmp_path / "output"
        write_server(plan, "s", "t", out)
        assert (out / "server.py").exists()


_WRITERS = {
    "single": lambda plan, out, **kw: write_server(plan, "new", "new", out, **kw),
    "multi": lambda plan, out, **kw: write_server_multi(
        plan, {"server.py": "new", "tools/a.py": "new"}, "new", out, **kw
    ),
    "typescript": lambda plan, out, **kw: write_server_ts(plan, "new", "new", out, **kw),
}


def _contract_plan(*names):
    return _sample_plan(
        tools=[
            ToolDef(
                name=name,
                description="Probe",
                params=[],
                failure_contract=FailureContract(retryable=True, partial_result_allowed=True),
            )
            for name in names
        ]
    )


@pytest.mark.parametrize(
    ("kind", "linked"),
    [
        ("single", "failure_contracts.json"),
        ("single", "failure_runtime.py"),
        ("single", "server.py"),
        ("single", ".env.example"),
        ("multi", "failure_contracts.json"),
        ("multi", "failure_runtime.py"),
        ("multi", "README.md"),
        ("typescript", "package.json"),
    ],
)
@pytest.mark.parametrize("dangling", [False, True])
def test_forced_run_never_writes_through_an_escaping_link(tmp_path, kind, linked, dangling):
    out = tmp_path / "out"
    out.mkdir()
    (out / "keep.txt").write_text("old")
    outside = tmp_path / "outside.txt"
    if not dangling:
        outside.write_text("mine")
    (out / linked).symlink_to(outside)
    with pytest.raises(ValueError, match="escapes output directory"):
        _WRITERS[kind](_contract_plan("a"), out, force=True)
    assert outside.exists() is not dangling
    assert dangling or outside.read_text() == "mine"
    assert {path.name for path in out.iterdir()} == {"keep.txt", linked}


@pytest.mark.parametrize(("kind", "folder"), [("multi", "tools"), ("typescript", "src")])
def test_forced_run_never_writes_through_an_escaping_folder(tmp_path, kind, folder):
    out = tmp_path / "out"
    out.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (out / folder).symlink_to(outside, target_is_directory=True)
    with pytest.raises(ValueError, match="escapes output directory"):
        _WRITERS[kind](_contract_plan("a"), out, force=True)
    assert list(outside.iterdir()) == []


@pytest.mark.parametrize("kind", ["single", "multi"])
def test_tools_with_one_normalized_name_cannot_share_a_retry_permission(tmp_path, kind):
    ok = {"responses": {"200": {"description": "ok"}}}
    cursor = {"name": "cursor", "in": "query", "schema": {"type": "string"}}
    plan = parse_openapi(
        {
            "openapi": "3.0.0",
            "info": {"title": "Colliding API", "version": "1.0"},
            "paths": {
                "/a": {"post": {"operationId": "listItems", **ok}},
                "/b": {"get": {"operationId": "list_items", "parameters": [cursor], **ok}},
            },
        }
    )
    assert [default_contract(tool).retryable for tool in plan.tools] == [False, True]
    with pytest.raises(ValueError, match="unique.*list_items"):
        _WRITERS[kind](plan, tmp_path / "out")
    assert not (tmp_path / "out").exists()


def test_generated_file_cannot_replace_the_contract_manifest(tmp_path):
    files = {"failure_contracts.json": "{}", "./failure_contracts.json": "{}"}
    write_server_multi(_contract_plan("a"), files, "new", tmp_path)
    assert list(json.loads((tmp_path / "failure_contracts.json").read_text())) == ["a"]
