"""Click CLI entrypoint for mcpforge."""

import asyncio
import importlib.resources
import json
from collections.abc import Iterable
from pathlib import Path
from typing import Any

import click
from rich.console import Console
from rich.live import Live
from rich.markup import escape
from rich.panel import Panel
from rich.progress import Progress, SpinnerColumn, TextColumn
from rich.table import Table
from rich.text import Text

from mcpforge import __version__
from mcpforge.api_client import DEFAULT_MODEL, AnthropicClient
from mcpforge.contracts import FailureContract
from mcpforge.demo import WEATHER_DEMO_DESCRIPTION, load_demo_client
from mcpforge.discovery import find_servers
from mcpforge.doctor import run_doctor
from mcpforge.generator import generate_server, generate_server_multi
from mcpforge.generator_ts import generate_server_ts, generate_tests_ts
from mcpforge.inspection import inspect_server
from mcpforge.labels import add_read_only_annotations, find_label_conflicts, label_plan
from mcpforge.models import ServerPlan, ToolDef, ValidationNotRunResult, ValidationResult
from mcpforge.openapi import load_spec, parse_openapi
from mcpforge.openrouter_client import OPENROUTER_DISCLAIMER
from mcpforge.planner import extract_plan, refine_plan
from mcpforge.profiles import (
    AUTH_PROFILES,
    LANGUAGES,
    MIDDLEWARE_PROFILE_ENV_VARS,
    TRANSPORTS,
    apply_generation_profiles,
)
from mcpforge.prompts import load_prompt
from mcpforge.providers import DEFAULT_PROVIDER, create_provider_client
from mcpforge.replay_client import ReplayClient
from mcpforge.self_heal import attempt_fix
from mcpforge.template_hints import TEMPLATE_HINTS
from mcpforge.test_generator import generate_tests
from mcpforge.updater import update_server
from mcpforge.utils import strip_code_fences
from mcpforge.validator import check_plan_conformance, uv_sync, validate_server
from mcpforge.validator_ts import TypeScriptWriteOnlyResult, validate_server_ts
from mcpforge.watch import run_watch
from mcpforge.writer import (
    resolve_default_output_dir,
    resolve_output_dir,
    write_server,
    write_server_multi,
    write_server_ts,
)

console = Console()


def _create_cli_client(provider: str, model: str):
    """Create a generation client while preserving existing Anthropic test seams."""
    if provider.lower() == "anthropic":
        return AnthropicClient(model=model)
    if provider.lower() == "demo":
        return load_demo_client()
    if provider.lower() == "openrouter":
        # Build first so a missing key fails before the disclaimer prints.
        client = create_provider_client(provider, model=model)
        click.echo(OPENROUTER_DISCLAIMER, err=True)
        return client
    return create_provider_client(provider, model=model)


def _print_json(data: Any) -> None:
    """Print stable JSON for machine-readable CLI output."""
    click.echo(json.dumps(data, indent=2, sort_keys=True))


def _validation_result_dict(result: ValidationResult) -> dict[str, Any]:
    """Serialize validation state for CLI and MCP output."""
    return {
        "valid": _validation_passed(result),
        "structurally_valid": result.is_valid,
        "tests_ok": result.tests_ok,
        "syntax_ok": result.syntax_ok,
        "import_ok": result.import_ok,
        "lint_errors": result.lint_errors,
        "tests_run": result.tests_run,
        "tests_failed": result.tests_failed,
        "errors": result.errors,
        **(
            {"validation_mode": result.validation_mode, "tests_status": "not_run"}
            if isinstance(result, ValidationNotRunResult)
            else {}
        ),
    }


def _load_init_template(name: str) -> str:
    """Load an init template from the mcpforge templates directory."""
    return (
        importlib.resources.files("mcpforge")
        .joinpath("templates", name)
        .read_text(encoding="utf-8")
    )


def _display_plan(plan: ServerPlan) -> None:
    """Display a ServerPlan as a Rich table."""
    table = Table(title=f"[bold]{plan.name}[/bold] ({plan.slug})", show_header=True)
    table.add_column("Tool", style="cyan")
    table.add_column("Params")
    table.add_column("Returns", style="green")
    for tool in plan.tools:
        params = ", ".join(
            f"{p.name}: {p.type}" + ("?" if not p.required else "") for p in tool.params
        )
        table.add_row(tool.name, params or "—", tool.return_type)
    console.print(table)


def _display_results(
    plan: ServerPlan,
    result: ValidationResult,
    output_path: Path,
    heal_attempted: bool,
) -> None:
    """Display final validation results as a Rich panel."""
    if isinstance(result, ValidationNotRunResult):
        details = "\n".join(result.errors)
        console.print(
            Panel(
                f"Status: [red]INVALID[/red]; validation not run\n"
                f"Output: {output_path}\n"
                f"Tests: not run\n\n{details}",
                title="mcpforge result",
            )
        )
        return
    if isinstance(result, TypeScriptWriteOnlyResult):
        console.print(
            Panel(
                f"Status: [green]GENERATED[/green]; validation not run\n"
                f"Output: {output_path}\n"
                "TypeScript type check: not run\n"
                "Generated tests: not run",
                title="mcpforge result",
            )
        )
        return

    status = "[green]VALID[/green]" if _validation_passed(result) else "[red]INVALID[/red]"
    tests_line = (
        "not run"
        if isinstance(result, ValidationNotRunResult)
        else f"{result.tests_run} run, {result.tests_failed} failed"
    )
    lines = [
        f"Status: {status}",
        f"Output: {output_path}",
        f"Syntax: {'✓' if result.syntax_ok else '✗'}",
        f"Lint: {'✓' if not result.lint_errors else f'✗ ({len(result.lint_errors)} errors)'}",
        f"Import: {'✓' if result.import_ok else '✗'}",
        f"Tests: {tests_line}",
    ]
    if heal_attempted:
        lines.append("[yellow]Self-heal was attempted.[/yellow]")
    if result.errors:
        lines.append("")
        lines.append("[red]Errors:[/red]")
        for err in result.errors[:5]:
            lines.append(f"  {err}")
    console.print(Panel("\n".join(lines), title="mcpforge result"))


def _validation_passed(result: ValidationResult) -> bool:
    """Return True when structural checks and executed tests are healthy."""
    return result.is_valid and result.tests_ok


def _warn_label_conflicts(sources: Iterable[str]) -> None:
    """Name every tool that is labelled read only but whose code appears to write."""
    for source in sources:
        for tool_name, reason in find_label_conflicts(source):
            console.print(
                f"[yellow]Label mismatch:[/yellow] {tool_name} is labelled read only but {reason}. "
                "Fix the code or remove the label."
            )


def _watch(output_path: Path, plan: ServerPlan, language: str) -> None:
    """Save a trust card for the finished server. Problems are printed, never raised."""
    console.print("[dim]Watching the new server in a sealed container (a few minutes)...[/dim]")
    try:
        outcome = run_watch(output_path, plan, language)
    except Exception as exc:  # noqa: BLE001 - generation already succeeded; report and carry on
        console.print(f"[yellow]No card was made: {escape(type(exc).__name__)}.[/yellow]")
        return
    colour = {"no_mismatches_observed": "green", "do_not_install": "red"}.get(
        outcome.verdict or "", "yellow"
    )
    console.print(f"[{colour}]{escape(outcome.message)}[/{colour}]", highlight=False)
    if outcome.verdict:
        console.print(f"  verdict: {escape(outcome.verdict)}", highlight=False)
    for line in outcome.mismatches:
        console.print(f"  [yellow]mismatch:[/yellow] {escape(line)}", highlight=False)


async def _run_generate(
    description: str,
    output: str | None,
    model: str,
    provider: str,
    transport: str | None,
    dry_run: bool,
    yes: bool,
    force: bool,
    template_hint: str = "",
    openapi_path: str | None = None,
    language: str = "python",
    interactive: bool = False,
    stream: bool = False,
    multi_file: bool = False,
    no_execute: bool = False,
    strict: bool = False,
    openapi_include_tags: tuple[str, ...] = (),
    openapi_exclude_tags: tuple[str, ...] = (),
    openapi_operations: tuple[str, ...] = (),
    openapi_limit: int | None = None,
    auth_profile: str = "none",
    middleware_profiles: tuple[str, ...] = (),
) -> tuple[Path, ServerPlan] | None:
    """Async orchestration for the generate command. Returns where the server was written."""
    keep_transport = transport is not None or language == "typescript"
    if transport is None:
        transport = "stdio" if language == "typescript" else "streamable-http"
    if language == "typescript" and transport != "stdio":
        raise ValueError("TypeScript supports stdio transport only.")
    client = None

    # Stage 1: Plan
    if openapi_path:
        plan = parse_openapi(
            load_spec(Path(openapi_path)),
            include_tags=set(openapi_include_tags) or None,
            exclude_tags=set(openapi_exclude_tags) or None,
            operations=set(openapi_operations) or None,
            operation_limit=openapi_limit,
        )
    else:
        client = _create_cli_client(provider, model)
        with Progress(
            SpinnerColumn(), TextColumn("{task.description}"), console=console
        ) as progress:
            task = progress.add_task("Planning server structure...", total=None)
            plan = await extract_plan(description, client, transport)
            progress.remove_task(task)
    if openapi_path or keep_transport or plan.transport not in TRANSPORTS:
        plan.transport = transport

    if language == "typescript" and (auth_profile != "none" or middleware_profiles):
        raise ValueError("Auth and middleware generation profiles are Python-only for now.")
    if language == "python":
        plan = apply_generation_profiles(
            plan,
            auth_profile=auth_profile,
            middleware_profiles=middleware_profiles,
        )

    if language == "python":
        label_plan(plan)
    _display_plan(plan)

    # Interactive refinement loop
    if interactive:
        while True:
            feedback = click.prompt("Changes (Enter to proceed)", default="", show_default=False)
            if not feedback.strip():
                break
            if client is None:
                client = _create_cli_client(provider, model)
            with Progress(
                SpinnerColumn(), TextColumn("{task.description}"), console=console
            ) as progress:
                task = progress.add_task("Refining plan...", total=None)
                plan = await refine_plan(plan, feedback, client)
                progress.remove_task(task)
            if language == "python":
                label_plan(plan)
            if keep_transport or plan.transport not in TRANSPORTS:
                plan.transport = transport
            _display_plan(plan)

    if dry_run:
        return None

    if client is None:
        client = _create_cli_client(provider, model)

    if not yes:
        click.confirm("Generate server?", abort=True)

    output_root = None if output else Path.cwd().resolve()
    output_path = Path(output) if output else resolve_default_output_dir(plan, output_root)

    # Stage 2: Generate code
    if language == "typescript":
        with Progress(
            SpinnerColumn(), TextColumn("{task.description}"), console=console
        ) as progress:
            task = progress.add_task("Generating TypeScript server code...", total=None)
            server_code = await generate_server_ts(plan, client)
            progress.update(task, description="Generating TypeScript test suite...")
            test_code = await generate_tests_ts(plan, server_code, client)
            progress.remove_task(task)

        # Stage 3: Write files
        output_path = resolve_output_dir(output_path, root=output_root, allow_root=False)
        write_server_ts(plan, server_code, test_code, output_path, force=force)
        console.print(f"[dim]Written to {output_path}[/dim]")

        # Stage 4: Validate only when execution is allowed (no self-heal for TS).
        if no_execute:
            result = await validate_server_ts(output_path, skip_execution=True)
        else:
            with Progress(
                SpinnerColumn(), TextColumn("{task.description}"), console=console
            ) as progress:
                task = progress.add_task("Validating TypeScript server...", total=None)
                result = await validate_server_ts(output_path)
                progress.remove_task(task)

        _display_results(plan, result, output_path, heal_attempted=False)
        if not no_execute and not _validation_passed(result):
            raise SystemExit(1)
        return output_path, plan

    else:
        # Python path
        if multi_file:
            with Progress(
                SpinnerColumn(), TextColumn("{task.description}"), console=console
            ) as progress:
                task = progress.add_task("Generating multi-file server code...", total=None)
                files = await generate_server_multi(plan, client, template_hint=template_hint)
                progress.update(task, description="Generating test suite...")
                test_code = await generate_tests(plan, files.get("server.py", ""), client)
                progress.remove_task(task)

            files = {
                name: add_read_only_annotations(text, plan) if name.endswith(".py") else text
                for name, text in files.items()
            }
            output_path = resolve_output_dir(output_path, root=output_root, allow_root=False)
            write_server_multi(plan, files, test_code, output_path, force=force)
            console.print(f"[dim]Written to {output_path} ({len(files)} files)[/dim]")

            # Plan-to-code conformance check
            main_code = files.get("server.py", "")
            conformance_warnings = check_plan_conformance(main_code, plan)
            for warning in conformance_warnings:
                console.print(f"[yellow]Warning:[/yellow] {warning}")
            _warn_label_conflicts(files.values())

            with Progress(
                SpinnerColumn(), TextColumn("{task.description}"), console=console
            ) as progress:
                task = progress.add_task("Installing dependencies (uv sync)...", total=None)
                if not no_execute:
                    sync_err = await uv_sync(output_path, plan=plan)
                    if sync_err:
                        result = ValidationNotRunResult(errors=[sync_err])
                    else:
                        result = await validate_server(output_path, strict=strict)
                else:
                    result = await validate_server(output_path, skip_execution=True, strict=strict)
                progress.remove_task(task)

            heal_attempted = False
            if (
                not result.is_valid
                and not no_execute
                and not isinstance(result, ValidationNotRunResult)
            ):
                heal_attempted = True
                main_code = files.get("server.py", "")
                with Progress(
                    SpinnerColumn(), TextColumn("{task.description}"), console=console
                ) as progress:
                    task = progress.add_task("Attempting self-heal...", total=None)
                    fixed = await attempt_fix(main_code, result.errors, client)
                    if fixed:
                        fixed = add_read_only_annotations(fixed, plan)
                        _warn_label_conflicts([fixed])
                        (output_path / "server.py").write_text(fixed, encoding="utf-8")
                        progress.update(task, description="Re-validating after self-heal...")
                        result = await validate_server(
                            output_path, skip_execution=no_execute, strict=strict
                        )
                    progress.remove_task(task)

            _display_results(plan, result, output_path, heal_attempted)
            if not _validation_passed(result) and not no_execute:
                raise SystemExit(1)
            return output_path, plan

        if stream:
            # Streaming generation for Python
            buf: list[str] = []
            live_text = Text()
            sys_prompt = load_prompt("generator")
            if template_hint:
                sys_prompt = f"{sys_prompt}\n\n## Template Guidance\n\n{template_hint}"
            user_msg = plan.model_dump_json(indent=2)
            with Live(live_text, console=console, refresh_per_second=10):
                async for chunk in client.generate_stream(
                    sys_prompt, user_msg, max_tokens=16384, temperature=0.2
                ):
                    buf.append(chunk)
                    live_text.plain = f"Generating server... {sum(len(c) for c in buf):,} chars"
            server_code = strip_code_fences("".join(buf))
            with Progress(
                SpinnerColumn(), TextColumn("{task.description}"), console=console
            ) as progress:
                task = progress.add_task("Generating test suite...", total=None)
                test_code = await generate_tests(plan, server_code, client)
                progress.remove_task(task)
        else:
            with Progress(
                SpinnerColumn(), TextColumn("{task.description}"), console=console
            ) as progress:
                task = progress.add_task("Generating server code...", total=None)
                server_code = await generate_server(plan, client, template_hint=template_hint)
                progress.update(task, description="Generating test suite...")
                test_code = await generate_tests(plan, server_code, client)
                progress.remove_task(task)

        # Stage 3: Write files
        server_code = add_read_only_annotations(server_code, plan)
        output_path = resolve_output_dir(output_path, root=output_root, allow_root=False)
        write_server(plan, server_code, test_code, output_path, force=force)
        console.print(f"[dim]Written to {output_path}[/dim]")

        # Plan-to-code conformance check
        conformance_warnings = check_plan_conformance(server_code, plan)
        for warning in conformance_warnings:
            console.print(f"[yellow]Warning:[/yellow] {warning}")
        _warn_label_conflicts([server_code])

        # Stage 4: Sync + Validate
        with Progress(
            SpinnerColumn(), TextColumn("{task.description}"), console=console
        ) as progress:
            task = progress.add_task("Installing dependencies (uv sync)...", total=None)
            if not no_execute:
                sync_err = await uv_sync(output_path, plan=plan)
                if sync_err:
                    result = ValidationNotRunResult(errors=[sync_err])
                else:
                    result = await validate_server(output_path, strict=strict)
            else:
                result = await validate_server(output_path, skip_execution=True, strict=strict)
            progress.remove_task(task)

        # Stage 5: Self-heal (1 retry if invalid). Skip for the replay client —
        # a recorded cassette has no further responses to regenerate from.
        heal_attempted = False
        if (
            not result.is_valid
            and not no_execute
            and not isinstance(result, ValidationNotRunResult)
            and not isinstance(client, ReplayClient)
        ):
            heal_attempted = True
            with Progress(
                SpinnerColumn(), TextColumn("{task.description}"), console=console
            ) as progress:
                task = progress.add_task("Attempting self-heal...", total=None)
                fixed = await attempt_fix(server_code, result.errors, client)
                if fixed:
                    fixed = add_read_only_annotations(fixed, plan)
                    _warn_label_conflicts([fixed])
                    (output_path / "server.py").write_text(fixed, encoding="utf-8")
                    progress.update(task, description="Re-validating after self-heal...")
                    result = await validate_server(
                        output_path, skip_execution=no_execute, strict=strict
                    )
                progress.remove_task(task)

        # Stage 6: Summary
        _display_results(plan, result, output_path, heal_attempted)
        if not _validation_passed(result) and not no_execute:
            raise SystemExit(1)
        return output_path, plan


async def _run_update(
    path: str,
    request: str,
    model: str,
    provider: str,
    yes: bool,
) -> None:
    """Async orchestration for the update command."""
    output_dir = Path(path)
    client = _create_cli_client(provider, model)

    console.print(Panel(request, title="Update request"))

    if not yes:
        click.confirm("Apply update?", abort=True)

    with Progress(SpinnerColumn(), TextColumn("{task.description}"), console=console) as progress:
        task = progress.add_task("Applying update...", total=None)
        server_code, test_code = await update_server(output_dir, request, client)
        progress.remove_task(task)

    # Backup existing files before overwriting
    server_py = output_dir / "server.py"
    test_py = output_dir / "test_server.py"
    if server_py.exists():
        bak = server_py.read_text(encoding="utf-8")
        (output_dir / "server.py.bak").write_text(bak, encoding="utf-8")
    if test_py.exists():
        bak = test_py.read_text(encoding="utf-8")
        (output_dir / "test_server.py.bak").write_text(bak, encoding="utf-8")
    console.print("[dim]Backed up existing files (.bak)[/dim]")

    (output_dir / "server.py").write_text(server_code, encoding="utf-8")
    (output_dir / "test_server.py").write_text(test_code, encoding="utf-8")
    console.print(f"[dim]Updated {output_dir / 'server.py'}[/dim]")

    with Progress(SpinnerColumn(), TextColumn("{task.description}"), console=console) as progress:
        task = progress.add_task("Installing dependencies (uv sync)...", total=None)
        sync_err = await uv_sync(output_dir)
        if sync_err:
            result = ValidationNotRunResult(errors=[sync_err])
        else:
            result = await validate_server(output_dir)
        progress.remove_task(task)

    # Self-heal (1 retry if invalid)
    heal_attempted = False
    if not result.is_valid and not isinstance(result, ValidationNotRunResult):
        heal_attempted = True
        with Progress(
            SpinnerColumn(), TextColumn("{task.description}"), console=console
        ) as progress:
            task = progress.add_task("Attempting self-heal...", total=None)
            fixed = await attempt_fix(server_code, result.errors, client)
            if fixed:
                (output_dir / "server.py").write_text(fixed, encoding="utf-8")
                progress.update(task, description="Re-validating after self-heal...")
                result = await validate_server(output_dir)
            progress.remove_task(task)

    # Reuse _display_results — build a minimal plan for display
    dummy_plan = ServerPlan(
        name=output_dir.name,
        description="",
        tools=[],
    )
    _display_results(dummy_plan, result, output_dir, heal_attempted)

    if not _validation_passed(result):
        raise SystemExit(1)


async def _validate_command(path: str, json_output: bool = False) -> None:
    """Async logic for the validate command."""
    output_dir = Path(path)
    server_py = output_dir / "server.py"
    server_ts = output_dir / "src" / "server.ts"
    if not server_py.exists() and not server_ts.exists():
        if json_output:
            _print_json(
                {
                    "path": str(output_dir.resolve()),
                    "valid": False,
                    "error": "No server.py or src/server.ts found",
                }
            )
        else:
            console.print(f"[red]Error:[/red] No server.py or src/server.ts found in {output_dir}")
        raise SystemExit(1)

    if json_output:
        if server_ts.exists() and not server_py.exists():
            result = await validate_server_ts(output_dir)
        else:
            sync_err = await uv_sync(output_dir)
            result = (
                ValidationNotRunResult(errors=[sync_err])
                if sync_err
                else await validate_server(output_dir)
            )
        payload = {"path": str(output_dir.resolve()), **_validation_result_dict(result)}
        _print_json(payload)
        if not _validation_passed(result):
            raise SystemExit(1)
        return

    with Progress(SpinnerColumn(), TextColumn("{task.description}"), console=console) as progress:
        if server_ts.exists() and not server_py.exists():
            task = progress.add_task("Validating TypeScript server...", total=None)
            result = await validate_server_ts(output_dir)
        else:
            task = progress.add_task("Installing dependencies (uv sync)...", total=None)
            sync_err = await uv_sync(output_dir)
            if sync_err:
                result = ValidationNotRunResult(errors=[sync_err])
            else:
                result = await validate_server(output_dir)
        progress.remove_task(task)

    if isinstance(result, ValidationNotRunResult):
        console.print(f"[red]Validation not run:[/red] {result.errors[0]}")
        raise SystemExit(1)

    table = Table(title="Validation Results")
    table.add_column("Check", style="cyan")
    table.add_column("Result")
    table.add_row("Syntax", "✓ OK" if result.syntax_ok else "[red]✗ FAIL[/red]")
    table.add_row(
        "Lint",
        "✓ OK" if not result.lint_errors else f"[red]✗ {len(result.lint_errors)} errors[/red]",
    )
    table.add_row("Import", "✓ OK" if result.import_ok else "[red]✗ FAIL[/red]")
    table.add_row(
        "Tests",
        "not run"
        if isinstance(result, ValidationNotRunResult)
        else f"{result.tests_run} run, {result.tests_failed} failed",
    )
    console.print(table)

    if result.errors:
        for err in result.errors:
            console.print(f"  [yellow]{err}[/yellow]")

    if not _validation_passed(result):
        raise SystemExit(1)


@click.group()
@click.version_option(version=__version__, prog_name="mcpforge")
def cli() -> None:
    """mcpforge — Generate FastMCP 4 MCP servers from plain-English descriptions."""


@cli.group("contracts")
def contracts_cli() -> None:
    """Generate and verify shared pagination and failure contracts."""


@contracts_cli.command("pagination-example")
@click.argument("pattern", type=click.Choice(["cursor", "offset", "page_token"]))
@click.option(
    "--output", "output_dir", required=True, type=click.Path(path_type=Path, file_okay=False)
)
@click.option("--force", is_flag=True, help="Allow writing into a non-empty directory.")
def pagination_example_command(pattern: str, output_dir: Path, force: bool) -> None:
    """Generate an installable pagination example."""
    from mcpforge.pagination.examples_gen import generate_example

    if output_dir.exists() and any(output_dir.iterdir()) and not force:
        raise click.ClickException(f"output directory is not empty: {output_dir}; use --force")
    generate_example(pattern, output_dir)
    click.echo(f"wrote {pattern} pagination example to {output_dir}")


@contracts_cli.command("pagination-docs")
@click.option(
    "--path",
    "output_dir",
    type=click.Path(path_type=Path),
    default=Path("docs/pagination"),
    show_default=True,
)
@click.option("--check", "check_only", is_flag=True, help="Check committed docs without writing.")
def pagination_docs_command(output_dir: Path, check_only: bool) -> None:
    """Generate or check pagination documentation."""
    from mcpforge.pagination.docs_gen import render_docs, write_docs

    out = output_dir
    expected = render_docs()
    if check_only:
        mismatches = [
            name
            for name, content in expected.items()
            if not (out / name).is_file() or (out / name).read_text(encoding="utf-8") != content
        ]
        if mismatches:
            raise click.ClickException(f"pagination docs differ: {', '.join(mismatches)}")
        click.echo(f"pagination docs match ({len(expected)} files)")
        return
    write_docs(out)
    click.echo(f"wrote pagination docs to {out}")


@contracts_cli.command("failure-docs")
@click.option(
    "--path",
    "target",
    type=click.Path(path_type=Path),
    default=Path("docs/FAILURE-SEMANTICS.md"),
    show_default=True,
)
@click.option("--check", "check_only", is_flag=True, help="Check committed docs without writing.")
def failure_docs_command(target: Path, check_only: bool) -> None:
    """Generate or check the failure semantics documentation examples."""
    from mcpforge.failure.docs import failure_docs_template, replace_marked_examples

    if check_only and not target.is_file():
        raise click.ClickException(f"failure docs not found: {target}")
    current = target.read_text(encoding="utf-8") if target.exists() else failure_docs_template()
    expected = replace_marked_examples(current)
    if check_only:
        if current != expected:
            raise click.ClickException("failure docs differ; run mcpforge contracts failure-docs")
        click.echo("failure docs match")
        return
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(expected, encoding="utf-8")
    click.echo(f"wrote failure docs to {target}")


@contracts_cli.command("fixtures")
@click.option("--json", "json_output", is_flag=True, help="Print machine-readable summary.")
def contracts_fixtures_command(json_output: bool) -> None:
    """Run every pagination and upstream failure fixture across runtimes."""
    import tempfile

    from mcpforge.failure.fixtures import SERVER_TYPES, assert_expected, load_upstreams, run_fixture
    from mcpforge.pagination.datasets import load_datasets
    from mcpforge.pagination.harness import MutatingUpstream
    from mcpforge.pagination.traverse import traverse

    pagination_ok = 0
    pagination_errors: list[str] = []
    for dataset in load_datasets():
        try:
            source = MutatingUpstream(dataset.items, dataset.mutations)
            result = traverse(
                source.adapter(dataset.pattern, dataset.page_size),
                FailureContract(retryable=True, partial_result_allowed=True),
                100,
            )
            actual = result.outcome
            ids = [item["id"] for item in result.items]
            keys = [(item["order"], item["id"]) for item in result.items]
            if len(ids) != len(set(ids)) or keys != sorted(keys):
                raise AssertionError("accepted items are not ordered and unique")
            if dataset.expect == "complete":
                if actual.status != "complete" or actual.failure is not None:
                    raise AssertionError(f"expected complete, got {actual.model_dump(mode='json')}")
                required_ids = {item["id"] for item in dataset.items} & {
                    item["id"] for item in source.items
                }
                if not required_ids <= set(ids):
                    missing_ids = sorted(required_ids - set(ids))
                    raise AssertionError(f"stable traversal omitted ids {missing_ids}")
            elif (
                actual.status != dataset.expect.status or actual.failure.kind != dataset.expect.kind
            ):
                raise AssertionError(
                    f"expected {dataset.expect}, got {actual.model_dump(mode='json')}"
                )
            pagination_ok += 1
        except Exception as exc:
            pagination_errors.append(f"{dataset.id}: {exc}")

    upstreams = load_upstreams()
    failure_total = len(upstreams) * len(SERVER_TYPES)
    failure_ok = 0
    failure_errors: list[str] = []
    with tempfile.TemporaryDirectory(prefix="mcpforge-contract-fixtures-") as temp:
        for server_type in SERVER_TYPES:
            for upstream in upstreams:
                try:
                    actual = run_fixture(server_type, upstream, Path(temp) / server_type)
                    assert_expected(upstream, actual)
                    failure_ok += 1
                except Exception as exc:
                    failure_errors.append(f"{upstream['name']} ({server_type}): {exc}")

    summary = {
        "pagination": {"matched": pagination_ok, "total": len(load_datasets())},
        "failure": {
            "matched": failure_ok,
            "total": failure_total,
            "server_types": list(SERVER_TYPES),
        },
    }
    if json_output:
        _print_json(summary)
    else:
        click.echo(f"pagination: {pagination_ok}/{summary['pagination']['total']} match")
        click.echo(
            f"failure: {len(upstreams)}/{len(upstreams)} x {len(SERVER_TYPES)} server types match"
            if failure_ok == failure_total
            else f"failure: {failure_ok}/{failure_total} match"
        )
    errors = pagination_errors + failure_errors
    if errors:
        for error in errors:
            click.echo(error, err=True)
        raise click.exceptions.Exit(1)


@cli.command()
@click.argument("description")
@click.option(
    "--output",
    "-o",
    default=None,
    metavar="PATH",
    help="Output directory (default: ./<slug>)",
)
@click.option(
    "--model",
    "-m",
    default=DEFAULT_MODEL,
    show_default=True,
    help="Override the LLM model used for generation.",
)
@click.option(
    "--provider",
    default=DEFAULT_PROVIDER,
    show_default=True,
    type=click.Choice(["anthropic", "openai", "openrouter"], case_sensitive=False),
    help=(
        "Generation provider. 'openrouter' runs any model via an OpenRouter key "
        "(--model sets the slug); OpenAI is gated until structured-output smokes land."
    ),
)
@click.option(
    "--transport",
    "-t",
    default=None,
    type=click.Choice(TRANSPORTS, case_sensitive=False),
    help=(
        "TypeScript requires stdio. If omitted for Python, use the provider's planned transport "
        "or fall back to streamable-http. Python OpenAPI defaults to streamable-http."
    ),
)
@click.option(
    "--dry-run",
    is_flag=True,
    default=False,
    help="Extract and display the server plan without generating code.",
)
@click.option(
    "--yes",
    "-y",
    is_flag=True,
    default=False,
    help="Skip confirmation prompts.",
)
@click.option(
    "--force",
    "-f",
    is_flag=True,
    default=False,
    help="Overwrite existing output directory.",
)
@click.option(
    "--template",
    "-T",
    default=None,
    type=click.Choice(list(TEMPLATE_HINTS.keys()), case_sensitive=False),
    help="Apply a template hint to guide code generation style.",
)
@click.option(
    "--from-openapi",
    "openapi_path",
    default=None,
    metavar="FILE",
    help="Generate from an OpenAPI 3.x spec (JSON or YAML). Skips the planning stage.",
)
@click.option(
    "--openapi-include-tag",
    "openapi_include_tags",
    multiple=True,
    help="Only include OpenAPI operations with this tag. Repeatable.",
)
@click.option(
    "--openapi-exclude-tag",
    "openapi_exclude_tags",
    multiple=True,
    help="Exclude OpenAPI operations with this tag. Repeatable.",
)
@click.option(
    "--openapi-operation",
    "openapi_operations",
    multiple=True,
    help="Only include this OpenAPI operationId. Repeatable.",
)
@click.option(
    "--openapi-limit",
    type=click.IntRange(min=1),
    default=None,
    help="Maximum number of OpenAPI operations to convert.",
)
@click.option(
    "--language",
    "-l",
    default="python",
    show_default=True,
    type=click.Choice(LANGUAGES, case_sensitive=False),
    help="Target language for generated server.",
)
@click.option(
    "--interactive",
    "-i",
    is_flag=True,
    default=False,
    help="Interactively refine the plan before generating.",
)
@click.option(
    "--stream",
    is_flag=True,
    default=False,
    help="Stream code generation output in real-time.",
)
@click.option(
    "--multi-file",
    "multi_file",
    is_flag=True,
    default=False,
    help="Generate server split across multiple files (Python only).",
)
@click.option(
    "--no-execute",
    "no_execute",
    is_flag=True,
    default=False,
    help=(
        "Write files without dependency installation or generated-code execution; "
        "skip TypeScript type checking."
    ),
)
@click.option(
    "--strict",
    is_flag=True,
    default=False,
    help="Treat Python lint errors as validation failures (halt on lint issues).",
)
@click.option(
    "--auth-profile",
    default="none",
    show_default=True,
    type=click.Choice(AUTH_PROFILES, case_sensitive=False),
    help="Add optional Python auth profile metadata and env docs.",
)
@click.option(
    "--middleware-profile",
    "middleware_profiles",
    multiple=True,
    type=click.Choice(MIDDLEWARE_PROFILE_ENV_VARS, case_sensitive=False),
    help="Add optional Python middleware profile. Repeatable.",
)
@click.option(
    "--watch",
    is_flag=True,
    default=False,
    help="After generating, save trust-card.json and trust-card.html from a sealed run "
    "(needs MCPAudit 4.1.0 or newer and a container app). Never blocks generation.",
)
def generate(
    description: str,
    output: str | None,
    model: str,
    provider: str,
    transport: str | None,
    dry_run: bool,
    yes: bool,
    force: bool,
    template: str | None,
    openapi_path: str | None,
    openapi_include_tags: tuple[str, ...],
    openapi_exclude_tags: tuple[str, ...],
    openapi_operations: tuple[str, ...],
    openapi_limit: int | None,
    language: str,
    interactive: bool,
    stream: bool,
    multi_file: bool,
    no_execute: bool,
    strict: bool,
    auth_profile: str,
    middleware_profiles: tuple[str, ...],
    watch: bool,
) -> None:
    """Generate a complete MCP server from a plain-English DESCRIPTION."""
    try:
        template_hint = TEMPLATE_HINTS.get(template or "", "")
        finished = asyncio.run(
            _run_generate(
                description,
                output,
                model,
                provider,
                transport,
                dry_run,
                yes,
                force,
                template_hint=template_hint,
                openapi_path=openapi_path,
                language=language,
                interactive=interactive,
                stream=stream,
                multi_file=multi_file,
                no_execute=no_execute,
                strict=strict,
                openapi_include_tags=openapi_include_tags,
                openapi_exclude_tags=openapi_exclude_tags,
                openapi_operations=openapi_operations,
                openapi_limit=openapi_limit,
                auth_profile=auth_profile,
                middleware_profiles=middleware_profiles,
            )
        )
        if watch and no_execute:
            console.print(
                "[yellow]--watch was skipped: it runs the generated server, and --no-execute "
                "asks for no execution.[/yellow]"
            )
        elif watch and isinstance(finished, tuple):
            _watch(*finished, language)
    except click.exceptions.Abort:
        console.print("[yellow]Aborted.[/yellow]")
    except ValueError as exc:
        console.print(f"[red]Error:[/red] {exc}")
        raise SystemExit(1)
    except FileExistsError as exc:
        console.print(f"[red]Error:[/red] {exc}")
        raise SystemExit(1)


@cli.command()
@click.option(
    "--output",
    "-o",
    default="weather-server",
    show_default=True,
    metavar="PATH",
    help="Output directory for the demo server.",
)
@click.option(
    "--force",
    is_flag=True,
    default=False,
    help="Overwrite the output directory if it already exists.",
)
def demo(output: str, force: bool) -> None:
    """Generate a runnable weather MCP server from a built-in recording — no API key needed.

    Runs the real plan -> generate -> validate pipeline against a recorded
    cassette, so you can see exactly what mcpforge produces before setting up a
    provider key.
    """
    console.print(
        "[bold]mcpforge demo[/bold] — generating a weather server from a built-in "
        "recording (no API key, no spend)."
    )
    try:
        asyncio.run(
            _run_generate(
                WEATHER_DEMO_DESCRIPTION,
                output,
                DEFAULT_MODEL,
                "demo",
                "streamable-http",
                False,  # dry_run
                True,  # yes (skip confirmation)
                force,
            )
        )
    except click.exceptions.Abort:
        console.print("[yellow]Aborted.[/yellow]")
    except ValueError as exc:
        console.print(f"[red]Error:[/red] {exc}")
        raise SystemExit(1)
    except FileExistsError as exc:
        console.print(f"[red]Error:[/red] {exc}")
        raise SystemExit(1)


@cli.command()
@click.argument("path")
@click.argument("request")
@click.option(
    "--model",
    "-m",
    default=DEFAULT_MODEL,
    show_default=True,
    help="Override the LLM model used for generation.",
)
@click.option(
    "--provider",
    default=DEFAULT_PROVIDER,
    show_default=True,
    type=click.Choice(["anthropic", "openai", "openrouter"], case_sensitive=False),
    help=(
        "Generation provider. 'openrouter' runs any model via an OpenRouter key "
        "(--model sets the slug); OpenAI is gated until structured-output smokes land."
    ),
)
@click.option(
    "--yes",
    "-y",
    is_flag=True,
    default=False,
    help="Skip confirmation prompts.",
)
def update(path: str, request: str, model: str, provider: str, yes: bool) -> None:
    """Apply a modification REQUEST to an existing MCP server at PATH."""
    try:
        asyncio.run(_run_update(path, request, model, provider, yes))
    except click.exceptions.Abort:
        console.print("[yellow]Aborted.[/yellow]")
    except FileNotFoundError as exc:
        console.print(f"[red]Error:[/red] {exc}")
        raise SystemExit(1)
    except ValueError as exc:
        console.print(f"[red]Error:[/red] {exc}")
        raise SystemExit(1)


@cli.command()
@click.argument("path")
@click.option("--json", "json_output", is_flag=True, help="Print machine-readable JSON.")
def validate(path: str, json_output: bool) -> None:
    """Validate an existing MCP server at PATH."""
    asyncio.run(_validate_command(path, json_output=json_output))


@cli.command("version")
@click.option("--json", "json_output", is_flag=True, help="Print machine-readable JSON.")
def version_cmd(json_output: bool) -> None:
    """Print the mcpforge version."""
    if json_output:
        _print_json({"version": __version__})
        return
    console.print(f"mcpforge {__version__}")


@cli.command("list")
@click.argument("path", default=".", required=False)
@click.option(
    "--recursive",
    "-r",
    is_flag=True,
    default=False,
    help="Search subdirectories recursively.",
)
@click.option("--json", "json_output", is_flag=True, help="Print machine-readable JSON.")
def list_servers(path: str, recursive: bool, json_output: bool) -> None:
    """List mcpforge-generated servers found at PATH (default: current directory)."""
    root = Path(path).resolve()
    try:
        servers = find_servers(root, recursive=recursive)
    except ValueError as exc:
        raise click.ClickException(str(exc)) from exc
    if json_output:
        _print_json(
            {
                "root": str(root),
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
        )
        return
    if not servers:
        console.print("[dim]No mcpforge servers found.[/dim]")
        return
    table = Table(title=f"mcpforge servers in {root}")
    table.add_column("Name", style="cyan")
    table.add_column("Language")
    table.add_column("Tools", justify="right")
    table.add_column("Tests")
    table.add_column("Path", style="dim")
    for server in servers:
        table.add_row(
            server.name,
            server.language,
            str(server.tool_count),
            "✓" if server.has_tests else "—",
            str(server.path),
        )
    console.print(table)


@cli.command("inspect")
@click.argument("path")
@click.option("--json", "json_output", is_flag=True, help="Print machine-readable JSON.")
def inspect_cmd(path: str, json_output: bool) -> None:
    """Inspect a generated MCP server without running it."""
    try:
        info = inspect_server(Path(path))
    except ValueError as exc:
        raise click.ClickException(str(exc)) from exc
    if json_output:
        _print_json(info)
        return

    table = Table(title=f"mcpforge inspect: {info['name']}")
    table.add_column("Field", style="cyan")
    table.add_column("Value")
    table.add_row("Path", info["path"])
    table.add_row("Language", info["language"])
    table.add_row(
        "Known tools" if info.get("uncertain") else "Tools",
        f"{info['tools']['count']} ({', '.join(info['tools']['names']) or 'none'})",
    )
    for issue in info.get("uncertain", []):
        table.add_row("Uncertain", Text(f"{issue['file']}: {issue['reason']}"))
    table.add_row(
        "Resources",
        f"{info['resources']['count']} ({', '.join(info['resources']['names']) or 'none'})",
    )
    table.add_row(
        "Prompts", f"{info['prompts']['count']} ({', '.join(info['prompts']['names']) or 'none'})"
    )
    table.add_row("Tests", "present" if info["tests"]["present"] else "missing")
    table.add_row("Env Vars", ", ".join(info["env_vars"]) or "none")
    table.add_row("Remote MCP Config Complete", "yes" if info["remote_mcp"]["ready"] else "no")
    table.add_row("Validation Ready", "yes" if info["validation_ready"] else "no")
    if info["missing_files"]:
        table.add_row("Missing", ", ".join(info["missing_files"]))
    console.print(table)


@cli.command("doctor")
@click.option("--path", "workspace", default=".", help="Workspace path to check for writability.")
@click.option("--json", "json_output", is_flag=True, help="Print machine-readable JSON.")
def doctor_cmd(workspace: str, json_output: bool) -> None:
    """Check local mcpforge prerequisites and provider readiness."""
    report = run_doctor(Path(workspace))
    if json_output:
        _print_json(report)
    else:
        table = Table(title="mcpforge doctor")
        table.add_column("Check", style="cyan")
        table.add_column("Result")
        table.add_row(
            "Python", f"{'OK' if report['python']['ok'] else 'FAIL'} {report['python']['version']}"
        )
        for command in report["commands"]:
            table.add_row(command["name"], "OK" if command["ok"] else "missing")
        table.add_row("FastMCP", report["packages"]["fastmcp"] or "not installed")
        table.add_row("Anthropic key", "set" if report["anthropic_api_key"]["ok"] else "not set")
        table.add_row("OpenAI key", "set" if report["openai_api_key"]["ok"] else "not set")
        table.add_row("Workspace writable", "yes" if report["workspace"]["ok"] else "no")
        table.add_row("Default provider", report["provider"]["default_provider"])
        table.add_row("Default model", report["provider"]["default_model"])
        console.print(table)
    if not report["ok"]:
        raise SystemExit(1)


@cli.command()
@click.argument("name")
@click.option(
    "--output",
    "-o",
    default=None,
    metavar="PATH",
    help="Output directory (default: ./<slug>)",
)
@click.option(
    "--transport",
    "-t",
    default="streamable-http",
    show_default=True,
    type=click.Choice(TRANSPORTS, case_sensitive=False),
)
@click.option(
    "--force",
    "-f",
    is_flag=True,
    default=False,
    help="Overwrite existing output directory.",
)
@click.option(
    "--auth-profile",
    default="none",
    show_default=True,
    type=click.Choice(AUTH_PROFILES, case_sensitive=False),
    help="Add optional Python auth profile metadata and env docs.",
)
@click.option(
    "--middleware-profile",
    "middleware_profiles",
    multiple=True,
    type=click.Choice(MIDDLEWARE_PROFILE_ENV_VARS, case_sensitive=False),
    help="Add optional Python middleware profile. Repeatable.",
)
def init(
    name: str,
    output: str | None,
    transport: str,
    force: bool,
    auth_profile: str,
    middleware_profiles: tuple[str, ...],
) -> None:
    """Scaffold a minimal FastMCP server named NAME without LLM generation."""
    from jinja2 import BaseLoader
    from jinja2.sandbox import SandboxedEnvironment

    # Build a minimal plan for template rendering
    plan = ServerPlan(
        name=name,
        description=f"A FastMCP server named {name}",
        tools=[ToolDef(name="echo", description="Echo a message", params=[])],
        transport=transport,
    )
    plan = apply_generation_profiles(
        plan,
        auth_profile=auth_profile,
        middleware_profiles=middleware_profiles,
    )
    output_path = Path(output) if output else resolve_default_output_dir(plan, Path.cwd().resolve())

    env = SandboxedEnvironment(loader=BaseLoader(), autoescape=False)
    context = {"plan": plan}

    server_tmpl = _load_init_template("init_server.py.j2")
    test_tmpl = _load_init_template("init_test.py.j2")
    server_code = env.from_string(server_tmpl).render(**context)
    test_code = env.from_string(test_tmpl).render(**context)

    try:
        write_server(plan, server_code, test_code, output_path, force=force)
    except FileExistsError as exc:
        console.print(f"[red]Error:[/red] {exc}")
        raise SystemExit(1)

    console.print(f"[green]✓[/green] Scaffolded [bold]{name}[/bold] at {output_path}")
    console.print(f"[dim]cd {output_path} && uv sync && uv run pytest[/dim]")
