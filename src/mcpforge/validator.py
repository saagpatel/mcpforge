"""Validator: multi-layer validation of a generated MCP server.

Validation order: AST syntax → ruff lint → import check → pytest.
Stops early on syntax failure (can't lint/import broken AST).
Stops early on import failure (can't run tests if server doesn't import).
Continues through lint errors to import check (lint errors help self-heal prompts).
"""

import ast
import asyncio
import json
import logging
import re
import subprocess
from pathlib import Path

from mcpforge.models import KNOWN_PACKAGES, ServerPlan, ValidationResult
from mcpforge.sandbox import (
    RUFF_MISSING,
    UV_RUN,
    ruff_command,
    ruff_env,
    ruff_is_missing,
    sandboxed_command,
)
from mcpforge.security import check_security

logger = logging.getLogger(__name__)


def _normalize(name: str) -> str:
    """PEP 503 name normalization, so `typing_extensions` and `typing-extensions` match."""
    return re.sub(r"[-_.]+", "-", name).lower()


_KNOWN_NORMALIZED: frozenset[str] = frozenset(_normalize(p) for p in KNOWN_PACKAGES)


def check_syntax(code: str) -> tuple[bool, list[str]]:
    """Check Python source code for syntax errors using ast.parse."""
    try:
        ast.parse(code)
        return True, []
    except SyntaxError as e:
        return False, [f"SyntaxError at line {e.lineno}: {e.msg}"]


def check_lint(file_path: Path) -> list[str]:
    """Run ruff on a file and return lint error messages."""
    # The project's settings choose the rules, but must not make ruff write anything.
    options = ["--no-cache", "--no-fix", "--no-fix-only", "--output-format=json"]
    try:
        result = subprocess.run(
            # An absolute path cannot be read as an option. A link keeps its own name, which
            # the project's rules can refer to.
            ruff_command("check", *options, str(file_path.absolute())),
            env=ruff_env(),
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
        )
    except subprocess.TimeoutExpired:
        return ["Lint check timed out after 30 seconds"]
    except OSError:
        return [RUFF_MISSING]
    if result.returncode == 0:
        return []
    if ruff_is_missing(result.stderr):
        return [RUFF_MISSING]
    try:
        violations = json.loads(result.stdout)
        return [f"{v['code']}: {v['message']} (line {v['location']['row']})" for v in violations]
    except (ValueError, KeyError, TypeError):
        raw = (result.stdout or result.stderr).strip()
        return [raw or f"ruff exited with status {result.returncode}"]


def check_packages(plan: ServerPlan) -> str | None:
    """Validate external packages against reviewed pip distribution names.

    Returns an error message string listing rejected packages, or None if all allowed.
    """
    rejected = [pkg for pkg in plan.external_packages if _normalize(pkg) not in _KNOWN_NORMALIZED]
    if rejected:
        return (
            f"Package allowlist violation — refusing uv sync. "
            f"Rejected packages: {', '.join(rejected)}. "
            f"Add them to KNOWN_PACKAGES in models.py after manual review."
        )
    return None


async def uv_sync(output_dir: Path, plan: ServerPlan | None = None) -> str | None:
    """Run uv sync in the output directory to install dependencies.

    When a plan is provided, validates all external packages against the allowlist
    before running uv sync. Returns an error message string on failure or None on success.
    """
    if plan is not None:
        pkg_err = check_packages(plan)
        if pkg_err:
            logger.warning("uv sync blocked by package allowlist: %s", pkg_err)
            return pkg_err

    try:
        proc = await asyncio.create_subprocess_exec(
            "uv",
            "sync",
            cwd=output_dir.resolve(),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except OSError as exc:
        return f"Dependency installation failed: {exc}"
    try:
        _, stderr = await asyncio.wait_for(proc.communicate(), timeout=120.0)
        if proc.returncode != 0:
            msg = stderr.decode(errors="replace").strip()
            if not msg:
                msg = f"uv sync exited with status {proc.returncode}"
            logger.warning("uv sync failed in %s: %s", output_dir, msg)
            return f"Dependency installation failed: {msg}"
        return None
    except TimeoutError:
        proc.kill()
        await proc.wait()
        logger.warning("uv sync timed out after 120 seconds in %s", output_dir)
        return "Dependency installation timed out after 120 seconds"


async def check_import(output_dir: Path) -> tuple[bool, str]:
    """Attempt to import the generated server module using uv run.

    The command is wrapped with sandbox-exec on macOS to restrict
    network access and filesystem writes outside the output directory.
    """
    base_cmd = [*UV_RUN, "python", "-c", "from server import mcp"]
    cmd = sandboxed_command(base_cmd, output_dir)
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        cwd=output_dir.resolve(),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        _, stderr = await asyncio.wait_for(proc.communicate(), timeout=30.0)
        if proc.returncode == 0:
            return True, ""
        return False, stderr.decode(errors="replace").strip()
    except TimeoutError:
        proc.kill()
        await proc.wait()
        return False, "Import check timed out after 30 seconds"


# What the pytest command does, but only with the pytest of the project's environment. `uv run
# pytest` takes one from PATH if there is none, and `python -m pytest` a pytest.py in the project.
# So only the environment is searched for it. After that the path is the command's own again:
# everything but the empty entry, which `python -c` adds for the current folder. What to call is
# looked up as for the command, because pytest 9.2 renamed it.
_PYTEST = (
    "python",
    "-c",
    """\
import os, sys
path = [folder for folder in sys.path if folder]
own = tuple(os.path.join(prefix, "") for prefix in (sys.prefix, sys.base_prefix))
sys.path = [folder for folder in path if folder.startswith(own) and folder != os.getcwd()]
import importlib.metadata, pytest
commands = importlib.metadata.distribution("pytest").entry_points
start = next(command for command in commands if command.name == "pytest").load()
sys.path = path
sys.exit(start())
""",
)


async def run_tests(output_dir: Path) -> tuple[bool, int, int, str]:
    """Run pytest on the generated test_server.py.

    The command is wrapped with sandbox-exec on macOS to restrict
    network access and filesystem writes outside the output directory.

    Returns:
        (passed, tests_run, tests_failed, output)
    """
    base_cmd = [*UV_RUN, *_PYTEST, "test_server.py", "-v", "--tb=short"]
    cmd = sandboxed_command(base_cmd, output_dir)
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        cwd=output_dir.resolve(),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )
    try:
        stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=120.0)
        output = stdout.decode(errors="replace")
        if proc.returncode and not output.strip():
            output = f"pytest exited with status {proc.returncode}"
        plain_output = re.sub(r"\x1b\[[\d;]*m", "", output)
        summaries = re.findall(r"^(?:=+ )?(\d+ [^\n]+?) in [\d.]+s\b", plain_output, re.MULTILINE)
        summary = summaries[-1] if summaries else ""
        passed_match = re.search(r"(\d+) passed\b", summary)
        failed_match = re.search(r"(\d+) failed\b", summary)
        tests_passed_count = int(passed_match.group(1)) if passed_match else 0
        tests_failed_count = int(failed_match.group(1)) if failed_match else 0
        tests_run = tests_passed_count + tests_failed_count
        return proc.returncode == 0, tests_run, tests_failed_count, output
    except TimeoutError:
        proc.kill()
        await proc.wait()
        return False, 0, 0, "Tests timed out after 120 seconds"


def check_plan_conformance(code: str, plan: ServerPlan) -> list[str]:
    """Verify generated code contains components matching the plan.

    Returns a list of warning strings for missing or extra MCP components.
    """
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return []  # Syntax checking is handled elsewhere

    generated_tools: set[str] = set()
    generated_resources: set[str] = set()
    generated_prompts: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for decorator in node.decorator_list:
            is_mcp_tool = (
                isinstance(decorator, ast.Attribute)
                and isinstance(decorator.value, ast.Name)
                and decorator.value.id == "mcp"
                and decorator.attr == "tool"
            ) or (
                isinstance(decorator, ast.Call)
                and isinstance(decorator.func, ast.Attribute)
                and isinstance(decorator.func.value, ast.Name)
                and decorator.func.value.id == "mcp"
                and decorator.func.attr == "tool"
            )
            if is_mcp_tool:
                generated_tools.add(node.name)
            is_mcp_resource = (
                isinstance(decorator, ast.Call)
                and isinstance(decorator.func, ast.Attribute)
                and isinstance(decorator.func.value, ast.Name)
                and decorator.func.value.id == "mcp"
                and decorator.func.attr == "resource"
            )
            if is_mcp_resource:
                generated_resources.add(node.name)
            is_mcp_prompt = (
                isinstance(decorator, ast.Attribute)
                and isinstance(decorator.value, ast.Name)
                and decorator.value.id == "mcp"
                and decorator.attr == "prompt"
            )
            if is_mcp_prompt:
                generated_prompts.add(node.name)

    planned_tools = {t.name for t in plan.tools}
    planned_resources = {r.name for r in plan.resources}
    planned_prompts = {p.name for p in plan.prompts}
    warnings: list[str] = []

    missing = planned_tools - generated_tools
    if missing:
        warnings.append(f"Plan-to-code: missing tools: {', '.join(sorted(missing))}")

    extra = generated_tools - planned_tools
    if extra:
        warnings.append(f"Plan-to-code: extra tools not in plan: {', '.join(sorted(extra))}")

    missing_resources = planned_resources - generated_resources
    if missing_resources:
        warnings.append(f"Plan-to-code: missing resources: {', '.join(sorted(missing_resources))}")

    missing_prompts = planned_prompts - generated_prompts
    if missing_prompts:
        warnings.append(f"Plan-to-code: missing prompts: {', '.join(sorted(missing_prompts))}")

    return warnings


async def validate_server(
    output_dir: Path,
    *,
    skip_execution: bool = False,
    strict: bool = False,
) -> ValidationResult:
    """Run all validation layers on a generated server directory.

    When skip_execution=True, only runs syntax check, security scan, and lint.
    When strict=True, lint errors halt validation (no import check or tests).
    """
    server_py = output_dir / "server.py"
    code = server_py.read_text(encoding="utf-8")
    errors: list[str] = []

    # Layer 1: Syntax
    syntax_ok, syntax_errors = check_syntax(code)
    if not syntax_ok:
        errors.extend(syntax_errors)
        return ValidationResult(syntax_ok=False, errors=errors)

    # Layer 1.5: Security scan (block execution on dangerous patterns)
    security_findings = check_security(code)
    dangerous = [f for f in security_findings if f.startswith("DANGEROUS:")]
    errors.extend(security_findings)
    if dangerous:
        return ValidationResult(
            syntax_ok=True,
            lint_errors=[],
            import_ok=False,
            errors=errors,
        )

    # Layer 2: Lint (continue to import even with lint errors, unless strict)
    lint_errors = check_lint(server_py)
    errors.extend(lint_errors)

    if strict and lint_errors:
        return ValidationResult(
            syntax_ok=True,
            lint_errors=lint_errors,
            import_ok=False,
            errors=errors,
        )

    # Early return when execution is disabled (--no-execute)
    if skip_execution:
        return ValidationResult(
            syntax_ok=True,
            lint_errors=lint_errors,
            import_ok=False,
            errors=errors,
        )

    # Layer 3: Import check
    import_ok, import_error = await check_import(output_dir)
    if not import_ok:
        if import_error:
            errors.append(import_error)
        return ValidationResult(
            syntax_ok=True,
            lint_errors=lint_errors,
            import_ok=False,
            errors=errors,
        )

    # Layer 4: Tests
    tests_passed, tests_run, tests_failed, test_output = await run_tests(output_dir)

    return ValidationResult(
        syntax_ok=True,
        lint_errors=lint_errors,
        import_ok=True,
        tests_passed=tests_passed,
        tests_run=tests_run,
        tests_failed=tests_failed,
        test_output=test_output,
        errors=errors,
    )
