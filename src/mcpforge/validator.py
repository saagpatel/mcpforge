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
import os
import re
import subprocess
import tomllib
from pathlib import Path

from mcpforge.models import KNOWN_PACKAGES, ServerPlan, ValidationResult
from mcpforge.sandbox import UV_RUN, bundled_ruff, program, program_env, sandboxed_command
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
    unavailable = [
        "ruff unavailable: the copy installed with mcpforge is missing or does not match its "
        "install record. Reinstall mcpforge with uv, pipx or pip."
    ]
    ruff = bundled_ruff()
    if ruff is None:
        return unavailable
    # The project's own ruff settings choose the rules. They must not make ruff write.
    read_only = ["--no-cache", "--no-fix", "--no-fix-only"]
    try:
        result = subprocess.run(
            [ruff, "check", *read_only, "--output-format=json", str(file_path)],
            capture_output=True,
            text=True,
            timeout=30,
        )
    except subprocess.TimeoutExpired:
        return ["Lint check timed out after 30 seconds"]
    except OSError:
        return unavailable
    if result.returncode == 0:
        return []
    try:
        violations = json.loads(result.stdout)
        return [f"{v['code']}: {v['message']} (line {v['location']['row']})" for v in violations]
    except (json.JSONDecodeError, KeyError):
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


async def project_environment(output_dir: Path) -> Path | None:
    """The virtual environment `uv run` would use for this folder, or None if there is none.

    Only `uv workspace dir` is started, which reads pyproject.toml files. `uv python find`
    would name the environment itself, but it runs that environment's Python.
    Raises OSError or ValueError, with a message for the user, when uv cannot tell."""
    folder = output_dir.resolve()
    proc = await asyncio.create_subprocess_exec(
        program("uv", folder),
        "--color=never",
        f"--directory={folder}",
        "workspace",
        "dir",
        # Not in the project: uv can be a version manager's shim, and those run what a
        # .tool-versions or similar file in the working folder names.
        cwd=folder.anchor,
        env=program_env(folder),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=30.0)
    except TimeoutError:
        proc.kill()
        await proc.wait()
        raise ValueError("`uv workspace dir` gave no answer within 30 seconds.") from None
    problem = stderr.decode(errors="replace").strip()
    parents = [folder, *folder.parents]
    projects = [path for path in parents if (path / "pyproject.toml").is_file()]
    root = projects[0] if projects else None
    if proc.returncode == 0 and stdout.strip():
        root = Path(os.fsdecode(stdout.rstrip(b"\r\n")))
    elif root and "is marked as unmanaged" in problem:
        # `uv run` still counts the folder as a project if it has no [project] table.
        if "project" in tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8")):
            root = None
    elif "unrecognized subcommand" in problem:
        if len(projects) > 1:
            raise ValueError(
                "This uv is too old to say whether the project belongs to a workspace in a "
                "parent folder. Update uv, then validate again."
            )
    elif "No `pyproject.toml` found" in problem or "No `project` table found" in problem:
        pass
    else:
        problem = problem or f"no message, exit status {proc.returncode}"
        raise ValueError(f"uv could not read the project: {problem}")
    if root is not None:
        # uv reads a relative UV_PROJECT_ENVIRONMENT from the workspace root, too.
        found = [root / (os.environ.get("UV_PROJECT_ENVIRONMENT") or ".venv")]
    else:
        active = os.environ.get("VIRTUAL_ENV")
        found = [Path(active)] if active else []
        found += [path / ".venv" for path in parents]
    return next((path for path in found if (path / "pyvenv.cfg").is_file()), None)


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
            program("uv", output_dir),
            "sync",
            cwd=output_dir.resolve(),
            env=program_env(output_dir),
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
    base_cmd = [program("uv", output_dir), *UV_RUN, "python", "-c", "from server import mcp"]
    cmd = sandboxed_command(base_cmd, output_dir)
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        cwd=output_dir.resolve(),
        env=program_env(output_dir),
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


async def run_tests(output_dir: Path) -> tuple[bool, int, int, str]:
    """Run pytest on the generated test_server.py.

    The command is wrapped with sandbox-exec on macOS to restrict
    network access and filesystem writes outside the output directory.

    Returns:
        (passed, tests_run, tests_failed, output)
    """
    base_cmd = [program("uv", output_dir), *UV_RUN, "pytest", "test_server.py", "-v", "--tb=short"]
    cmd = sandboxed_command(base_cmd, output_dir)
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        cwd=output_dir.resolve(),
        env=program_env(output_dir),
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
