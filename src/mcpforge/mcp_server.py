"""mcpforge MCP server — expose generation capabilities as MCP tools."""

import functools
import os
import re
from collections.abc import Awaitable, Callable, Collection
from pathlib import Path

from mcpforge import __version__
from mcpforge.api_client import DEFAULT_MODEL, AnthropicClient, ModelError
from mcpforge.discovery import find_servers
from mcpforge.doctor import NOT_FOUND, run_doctor
from mcpforge.failure import check_tool_names
from mcpforge.fastmcp4_names import refuse_fastmcp3
from mcpforge.generator import generate_server, generate_server_multi
from mcpforge.generator_ts import generate_server_ts, generate_tests_ts
from mcpforge.inspection import inspect_server
from mcpforge.models import NO_FAILED_TEST, ValidationNotRunResult
from mcpforge.openapi import load_spec, parse_openapi
from mcpforge.planner import extract_plan
from mcpforge.profiles import (
    AUTH_PROFILES,
    LANGUAGES,
    MIDDLEWARE_PROFILE_ENV_VARS,
    TRANSPORTS,
    apply_generation_profiles,
)
from mcpforge.providers import DEFAULT_PROVIDER, create_provider_client
from mcpforge.sandbox import RUFF_MISSING
from mcpforge.template_hints import TEMPLATE_HINTS
from mcpforge.test_generator import generate_tests
from mcpforge.updater import update_server
from mcpforge.utils import refuse_links
from mcpforge.validator import NO_PYTEST, entry_point, sync_project, uv_sync, validate_server
from mcpforge.validator_ts import TypeScriptWriteOnlyResult, validate_server_ts
from mcpforge.writer import (
    check_output_dir,
    resolve_default_output_dir,
    resolve_output_dir,
    write_server,
    write_server_multi,
    write_server_ts,
)

# FastMCP reads its options from a .env in the current folder while it is imported. That
# file can belong to any project, and FASTMCP_TRANSPORT and FASTMCP_HOST in it would open
# this server to the network. Real environment variables, FASTMCP_ENV_FILE too, still count.
_chosen_env_file = os.environ.get("FASTMCP_ENV_FILE")
os.environ["FASTMCP_ENV_FILE"] = _chosen_env_file or os.devnull

try:
    from fastmcp import FastMCP
    from fastmcp.exceptions import ToolError
finally:
    # Programs started from here, such as a generated server's tests, keep reading their own. If
    # the variable was set but empty, os.devnull stays: Windows can't hand on an empty variable,
    # and without one they would read the project's .env after all.
    if _chosen_env_file is None:
        del os.environ["FASTMCP_ENV_FILE"]


def _sentence(tool: Callable[..., Awaitable[dict]]) -> Callable[..., Awaitable[dict]]:
    """Answer with the sentence of a model problem instead of only "internal error"."""

    @functools.wraps(tool)
    async def wrapper(*args, **kwargs):
        try:
            return await tool(*args, **kwargs)
        except ModelError as exc:
            raise ToolError(str(exc)) from exc

    return wrapper


mcp = FastMCP(
    "mcpforge",
    version=__version__,
    instructions=(
        "Generate, update, and validate FastMCP 4 MCP servers. "
        "Use generate() to create a new server from a description, "
        "update() to modify an existing server, validate() to check it, "
        "or plan() to preview the tool plan without generating code."
    ),
)

_DEFAULT_MODEL = DEFAULT_MODEL
_VERSION = re.compile(r"(?:\w+ )?v?\d[\w.+-]*(?: \([\w .-]+\))?")


def _resolve_workspace_path(raw_path: str, *, must_exist: bool = False) -> Path:
    """Resolve a path and validate it falls within the configured workspace.

    Reads MCPFORGE_WORKSPACE env var (defaults to cwd). Raises ToolError if the
    resolved path escapes the workspace boundary.
    """
    workspace = Path(os.environ.get("MCPFORGE_WORKSPACE", ".")).resolve()
    resolved = (workspace / raw_path).resolve()
    if not resolved.is_relative_to(workspace):
        raise ToolError(
            f"Path '{raw_path}' resolves outside workspace '{workspace}'. "
            "Set MCPFORGE_WORKSPACE to expand the allowed directory."
        )
    if must_exist and not resolved.exists():
        raise ToolError(f"Path does not exist: {resolved}")
    return resolved


def _get_client(model: str = _DEFAULT_MODEL, provider: str = DEFAULT_PROVIDER):
    """Create a provider client, raising ToolError if required configuration is missing."""
    provider = provider.lower()
    if provider == "anthropic" and not os.environ.get("ANTHROPIC_API_KEY"):
        raise ToolError("ANTHROPIC_API_KEY environment variable is not set")
    try:
        if provider == "anthropic":
            return AnthropicClient(model=model)
        return create_provider_client(provider, model=model)
    except ValueError as exc:
        raise ToolError(str(exc)) from exc


def _validation_passed(result) -> bool:
    """Return True when structural checks and executed tests are healthy."""
    return result.is_valid and result.tests_ok


def _choice(option: str, value: str, choices: Collection[str]) -> str:
    normalized = value.lower()
    if normalized not in choices:
        raise ToolError(f"Invalid {option} {value!r}. Choose from {', '.join(choices)}.")
    return normalized


def _plan_transport(offered: str, fallback: str, *, keep_requested: bool) -> str:
    return fallback if keep_requested or offered not in TRANSPORTS else offered


@mcp.tool
@_sentence
async def generate(
    description: str,
    transport: str | None = None,
    output_path: str = "",
    model: str = _DEFAULT_MODEL,
    provider: str = DEFAULT_PROVIDER,
    language: str = "python",
    template: str = "",
    from_openapi: str = "",
    multi_file: bool = False,
    no_execute: bool = False,
    strict: bool = False,
    dry_run: bool = False,
    auth_profile: str = "none",
    middleware_profiles: list[str] | None = None,
) -> dict:
    """Generate a complete FastMCP 4 server from a plain-English description.

    A dry run returns only plan (dict) and dry_run (true).
    Generation returns path, plan, valid, structurally_valid, tests_ok, and tests_run.
    TypeScript no_execute also reports write-only generation and checks not run.
    """
    language = _choice("language", language, LANGUAGES)
    keep_transport = transport is not None or language == "typescript"
    if transport is None:
        transport = "stdio" if language == "typescript" else "streamable-http"
    transport = _choice("transport", transport, TRANSPORTS)
    if language == "typescript" and transport != "stdio":
        raise ToolError("TypeScript supports stdio transport only.")
    if template:
        template = _choice("template", template, TEMPLATE_HINTS)
    auth_profile = _choice("auth_profile", auth_profile, AUTH_PROFILES)
    middleware_tuple = tuple(
        _choice("middleware_profiles", profile, MIDDLEWARE_PROFILE_ENV_VARS)
        for profile in middleware_profiles or ()
    )
    if language == "typescript" and (auth_profile != "none" or middleware_tuple):
        raise ToolError("Auth and middleware generation profiles are Python-only for now.")
    if from_openapi:
        spec_path = _resolve_workspace_path(from_openapi, must_exist=True)
        server_plan = parse_openapi(load_spec(spec_path))
    else:
        client = _get_client(model, provider)
        server_plan = await extract_plan(description, client, transport)
    server_plan.transport = _plan_transport(
        server_plan.transport, transport, keep_requested=bool(from_openapi) or keep_transport
    )

    if language == "python":
        server_plan = apply_generation_profiles(
            server_plan,
            auth_profile=auth_profile,
            middleware_profiles=middleware_tuple,
        )
        check_tool_names(server_plan)

    if dry_run:
        return {"plan": server_plan.model_dump(), "dry_run": True}

    if from_openapi:
        client = _get_client(model, provider)

    workspace = Path(os.environ.get("MCPFORGE_WORKSPACE", ".")).resolve()
    if output_path:
        out_dir = _resolve_workspace_path(output_path)
    else:
        out_dir = resolve_default_output_dir(server_plan, workspace)

    check_output_dir(server_plan, out_dir, force=False, language=language)
    template_hint = TEMPLATE_HINTS.get(template, "")
    if language == "typescript":
        server_code = await generate_server_ts(server_plan, client)
        test_code = await generate_tests_ts(server_plan, server_code, client)
        out_dir = resolve_output_dir(out_dir, root=workspace, allow_root=bool(output_path))
        write_server_ts(server_plan, server_code, test_code, out_dir)
        result = await validate_server_ts(out_dir, skip_execution=no_execute)
    elif multi_file:
        files = await generate_server_multi(server_plan, client, template_hint=template_hint)
        test_code = await generate_tests(server_plan, files.get("server.py", ""), client)
        out_dir = resolve_output_dir(out_dir, root=workspace, allow_root=bool(output_path))
        write_server_multi(server_plan, files, test_code, out_dir)
        if not no_execute:
            sync_err = await uv_sync(out_dir, plan=server_plan)
            result = (
                ValidationNotRunResult(errors=[sync_err])
                if sync_err
                else await validate_server(out_dir, strict=strict)
            )
        else:
            result = await validate_server(out_dir, skip_execution=True, strict=strict)
    else:
        server_code = await generate_server(server_plan, client, template_hint=template_hint)
        test_code = await generate_tests(server_plan, server_code, client)
        out_dir = resolve_output_dir(out_dir, root=workspace, allow_root=bool(output_path))
        write_server(server_plan, server_code, test_code, out_dir)
        if not no_execute:
            sync_err = await uv_sync(out_dir, plan=server_plan)
            result = (
                ValidationNotRunResult(errors=[sync_err])
                if sync_err
                else await validate_server(out_dir, strict=strict)
            )
        else:
            result = await validate_server(out_dir, skip_execution=True, strict=strict)

    response = {
        "path": str(out_dir.resolve()),
        "plan": server_plan.model_dump(),
        "valid": _validation_passed(result),
        "structurally_valid": result.is_valid,
        "tests_ok": result.tests_ok,
        "tests_run": result.tests_run,
    }
    if isinstance(result, ValidationNotRunResult):
        response.update(validation_mode="not_run", tests_status="not_run", errors=result.errors)
    elif NO_PYTEST in result.errors:
        response["errors"] = [NO_PYTEST]
    if isinstance(result, TypeScriptWriteOnlyResult):
        response.update(
            generation_completed=True,
            validation_mode="write_only",
            checks_not_run=["typescript_typecheck", "generated_tests"],
            tests_status="not_run",
        )
    return response


@mcp.tool
@_sentence
async def update(
    server_path: str,
    request: str,
    model: str = _DEFAULT_MODEL,
    provider: str = DEFAULT_PROVIDER,
) -> dict:
    """Apply a natural-language modification request to an existing MCP server.

    Returns a dict with keys: path, valid (bool), tests_run (int).
    """
    out_dir = _resolve_workspace_path(server_path, must_exist=True)
    refuse_links(out_dir)  # before anything of the project is read
    refuse_fastmcp3(out_dir)
    client = _get_client(model, provider)
    refuse_links(out_dir)
    server_code, test_code = await update_server(out_dir, request, client)
    refuse_links(out_dir)
    (out_dir / "server.py").write_text(server_code, encoding="utf-8")
    (out_dir / "test_server.py").write_text(test_code, encoding="utf-8")
    sync_err = await sync_project(out_dir)
    result = (
        ValidationNotRunResult(errors=[sync_err]) if sync_err else await validate_server(out_dir)
    )
    response = {
        "path": str(out_dir.resolve()),
        "valid": _validation_passed(result),
        "structurally_valid": result.is_valid,
        "tests_ok": result.tests_ok,
        "tests_run": result.tests_run,
    }
    if isinstance(result, ValidationNotRunResult):
        response.update(validation_mode="not_run", tests_status="not_run", errors=result.errors)
    elif NO_PYTEST in result.errors:
        response["errors"] = [NO_PYTEST]
    return response


@mcp.tool
async def validate(server_path: str) -> dict:
    """Validate an existing MCP server. Returns detailed validation results.

    A Python project needs its dependencies installed first (`uv sync` in its folder).
    """
    out_dir = _resolve_workspace_path(server_path, must_exist=True)
    try:
        typescript = entry_point(out_dir).suffix == ".ts"
        if not typescript:
            refuse_links(out_dir)  # ruff's findings quote server.py, for one
    except ValueError as exc:
        result = ValidationNotRunResult(errors=[str(exc)])
    else:
        # No install: that runs the project's build code outside the sandbox.
        result = await (validate_server_ts if typescript else validate_server)(out_dir)
    response = {
        "valid": _validation_passed(result),
        "structurally_valid": result.is_valid,
        "tests_ok": result.tests_ok,
        "syntax_ok": result.syntax_ok,
        "import_ok": result.import_ok,
        "lint_errors": result.lint_errors,
        "tests_run": result.tests_run,
        "tests_failed": result.tests_failed,
        "environment": result.environment,
    }
    # Raw output of programs stays out of here: the caller is usually a model.
    if isinstance(result, ValidationNotRunResult):
        response.update(validation_mode="not_run", tests_status="not_run", errors=result.errors)
    elif NO_PYTEST in result.errors:
        response["errors"] = [NO_PYTEST]
    elif NO_FAILED_TEST in result.errors:
        response["errors"] = [NO_FAILED_TEST]
    return response


@mcp.tool
@_sentence
async def plan(
    description: str,
    transport: str | None = None,
    model: str = _DEFAULT_MODEL,
    provider: str = DEFAULT_PROVIDER,
) -> dict:
    """Extract the structured server plan without generating code.

    Returns a dict with keys: name, slug, description, tools (list), transport.
    """
    if transport is not None:
        transport = _choice("transport", transport, TRANSPORTS)
    client = _get_client(model, provider)
    fallback = transport or "streamable-http"
    server_plan = await extract_plan(description, client, fallback)
    server_plan.transport = _plan_transport(
        server_plan.transport, fallback, keep_requested=transport is not None
    )
    return server_plan.model_dump()


@mcp.tool
async def inspect(server_path: str) -> dict:
    """Inspect a generated server without executing it."""
    out_dir = _resolve_workspace_path(server_path, must_exist=True)
    return inspect_server(out_dir)


@mcp.tool
async def doctor(workspace_path: str = "") -> dict:
    """Check local mcpforge prerequisites and provider readiness."""
    if workspace_path:
        workspace = _resolve_workspace_path(workspace_path, must_exist=True)
    else:
        workspace = Path(os.environ.get("MCPFORGE_WORKSPACE", ".")).resolve()
    checks = run_doctor(workspace)
    # What a program prints can quote a settings file of the folder this server runs in.
    for command in checks["commands"]:
        if not _VERSION.fullmatch(command["version"]):
            command["version"] = ""
        if command["detail"] not in ("", NOT_FOUND, RUFF_MISSING):
            command["detail"] = "It could not be started, or failed. See `mcpforge doctor --json`."
    return checks


@mcp.tool
async def list_generated_servers(workspace_path: str = "", recursive: bool = True) -> dict:
    """List generated mcpforge servers in a workspace.

    `skipped` names folders that could not be read, with the reason.
    """
    workspace = _resolve_workspace_path(workspace_path, must_exist=True)
    if not workspace.is_dir():
        raise ToolError(f"Discovery workspace must be a directory: {workspace}")
    skipped: list[str] = []
    servers = find_servers(workspace, recursive=recursive, skipped=skipped)
    return {
        "root": str(workspace),
        "skipped": skipped,
        "servers": [
            {
                "path": str(server.path),
                "name": server.name,
                "language": server.language,
                "tool_count": server.tool_count,
                "has_tests": server.has_tests,
            }
            for server in servers
        ],
    }


if __name__ == "__main__":
    mcp.run()
