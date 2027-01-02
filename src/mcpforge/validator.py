"""Validator: multi-layer validation of a generated MCP server.

Validation order: AST syntax → ruff lint → import check → pytest.
Stops early on syntax failure (can't lint/import broken AST).
Stops early on import failure (can't run tests if server doesn't import).
Continues through lint errors to import check (lint errors help self-heal prompts).
"""

import ast
import json
import logging
import os
import re
import subprocess
import sys
import tomllib
from fnmatch import fnmatchcase
from pathlib import Path

from mcpforge.fastmcp4_names import check_project_files
from mcpforge.models import (
    KNOWN_PACKAGES,
    NO_FAILED_TEST,
    ServerPlan,
    ValidationNotRunResult,
    ValidationResult,
)
from mcpforge.repair import IMPORT_CHECK, lint_for_repair, split_import_report
from mcpforge.sandbox import (
    RUFF_MISSING,
    ruff_command,
    ruff_env,
    ruff_is_missing,
    run_command,
    sandboxed_command,
    without_output,
)
from mcpforge.security import check_security
from mcpforge.utils import refuse_links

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
    except (ValueError, RecursionError, MemoryError) as e:
        return False, [f"Python cannot parse the code: {type(e).__name__} {e}".rstrip()]


# ruff's rules on banned or required imports, whose message repeats text of its settings.
_TEXT_FROM_SETTINGS = ("TID", "ICN", "I002")


def check_lint(file_path: Path, *, show_output: bool = False) -> list[str]:
    """Run ruff on a file and return lint error messages.

    Findings are always returned. The text of a few, and anything else that ruff prints, such as
    a settings file it cannot read, only with `show_output`."""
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
    raw = result.stdout
    try:
        violations = json.loads(result.stdout)
        for v in violations:
            if not show_output and str(v["code"]).startswith(_TEXT_FROM_SETTINGS):
                v["message"] = "text left out, because it can come from ruff's settings"
        found = [f"{v['code']}: {v['message']} (line {v['location']['row']})" for v in violations]
        if found:
            return found
        raw = ""  # ruff failed without a finding: its answer says nothing
    except (ValueError, KeyError, TypeError):
        pass
    if not show_output:
        folder = file_path.parent
        return [without_output("ruff check", result.returncode, "mcpforge validate", folder)]
    message = raw.strip() or result.stderr.strip()
    return [message or f"ruff exited with status {result.returncode}"]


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


def _tables(folder: Path) -> tuple[bool, dict[str, list[str]] | None]:
    """Of the folder's pyproject.toml: has it a [project], and its [tool.uv.workspace]."""
    path = folder / "pyproject.toml"
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
        workspace = data.get("tool", {}).get("uv", {}).get("workspace")
        lists = [] if workspace is None else [workspace.get(k, []) for k in ("members", "exclude")]
        if not all(isinstance(x, list) and all(isinstance(e, str) for e in x) for x in lists):
            raise ValueError("workspace members and exclude have to be lists of strings")
    except (OSError, ValueError, AttributeError, RecursionError) as exc:
        raise ValueError(f"Cannot read {path}: {exc}") from exc
    return "project" in data, workspace


def _matches(parts: tuple[str, ...], pattern: tuple[str, ...]) -> bool:
    """Glob match by path part, where ** stands for any number of parts, also none."""
    # row[n]: do the first n parts of the pattern match the path read so far?
    row = [True]
    for glob in pattern:
        row.append(row[-1] and glob == "**")
    for part in parts:
        new = [False]
        for n, glob in enumerate(pattern):
            new.append(new[n] or row[n + 1] if glob == "**" else row[n] and fnmatchcase(part, glob))
        row = new
    return row[-1]


def _projects(folder: Path) -> list[Path]:
    return [path for path in (folder, *folder.parents) if (path / "pyproject.toml").is_file()]


def _project_root(folder: Path) -> Path | None:
    """The nearest project, or the uv workspace that lists it as a member."""
    projects = _projects(folder)
    # uv takes only a folder with a [project] and without a workspace of its own as a member.
    if len(projects) > 1 and _tables(projects[0]) == (True, None):
        workspace = _tables(projects[1])[1] or {}
        parts = projects[0].relative_to(projects[1]).parts

        def listed(key: str) -> bool:
            return any(_matches(parts, Path(entry).parts) for entry in workspace.get(key, []))

        if listed("members") and not listed("exclude"):
            return projects[1]
    return projects[0] if projects else None


def entry_point(folder: Path) -> Path:
    """The folder's server.py, else its src/server.ts. Raises ValueError without a usable one."""
    for path in (folder / "server.py", folder / "src" / "server.ts"):
        try:
            if path.is_file():
                return path
            if path.exists():
                raise ValueError(f"{path} is not a regular file")
        except OSError as exc:
            raise ValueError(f"Cannot read {path}: {exc}") from exc
    raise ValueError(f"No server.py or src/server.ts found in {folder}")


def _python(environment: Path) -> Path:
    """The interpreter: of a virtual environment, or else of a plain installation."""
    names = ("bin/python", "bin/python3")
    if sys.platform == "win32":
        names = ("Scripts/python.exe", "python.exe")
    return next(
        (path for name in names if (path := environment / name).is_file()), environment / names[0]
    )


def project_environment(output_dir: Path) -> Path:
    """Choose the environment that the import check and the tests run in.

    This is mcpforge's own rule. The first that applies counts, and nothing else is tried:
    1. UV_PROJECT_ENVIRONMENT, relative to the project or the workspace that lists it.
    2. .venv in the project or in that workspace.
    3. Without any pyproject.toml: the active VIRTUAL_ENV, else .venv in the folder itself.
    Starts nothing. Raises ValueError, saying where it looked, if no environment is there."""
    folder = output_dir.resolve()
    named = os.environ.get("UV_PROJECT_ENVIRONMENT")
    # A full path needs no project, so no pyproject.toml is read for it.
    root = None if named and Path(named).is_absolute() else _project_root(folder)
    active = os.environ.get("VIRTUAL_ENV") if root is None else None
    environment = (root or folder) / (named or active or ".venv")
    python = _python(environment)
    # The setting can also name a plain Python installation, as in a container.
    marked = named or (environment / "pyvenv.cfg").is_file()
    if marked and python.is_file() and os.access(python, os.X_OK):
        return environment
    raise ValueError(
        f"No installed Python environment in {environment}. "
        + (
            "Create one there with the server's dependencies, or activate yours."
            if root is None and not named
            else "Installing can run code from the project: review it, run `uv sync` in its "
            "folder, then validate again. "
            + (
                "UV_PROJECT_ENVIRONMENT names this folder."
                if named
                else "For an environment that is elsewhere, set UV_PROJECT_ENVIRONMENT."
            )
        )
    )


def _environment_variables(environment: Path) -> dict[str, str]:
    """What activating the environment sets. Without PYTHONPATH and PYTHONHOME, which would
    bring in modules that the project does not have."""
    dropped = {"PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV"}
    kept = {k: v for k, v in os.environ.items() if k not in dropped}
    folders = [_python(environment).parent]
    if folders == [environment]:  # a plain installation on Windows
        folders.append(environment / "Scripts")
    kept["PATH"] = os.pathsep.join([*map(str, folders), kept.get("PATH", os.defpath)])
    if (environment / "pyvenv.cfg").is_file():
        kept["VIRTUAL_ENV"] = str(environment)
    return kept


# uv settings that would make `uv sync` install another project than the one it is started in.
_OTHER_PROJECT = {"UV_PROJECT", "UV_WORKING_DIR", "UV_WORKING_DIRECTORY"}


async def uv_sync(
    output_dir: Path, plan: ServerPlan | None = None, *, show_output: bool = False
) -> str | None:
    """Run uv sync in the output directory to install dependencies.

    When a plan is provided, validates all external packages against the allowlist
    before running uv sync. Returns an error message string on failure or None on success.
    What uv printed is in it only with `show_output`.
    """
    if plan is not None:
        pkg_err = check_packages(plan)
        if pkg_err:
            logger.warning("uv sync blocked by package allowlist: %s", pkg_err)
            return pkg_err

    env = {k: v for k, v in os.environ.items() if k not in _OTHER_PROJECT}
    try:
        status, _, stderr = await run_command(
            ["uv", "sync"], output_dir, timeout=120.0, env=env, own_group=False
        )
    except TimeoutError:
        logger.warning("uv sync timed out after 120 seconds in %s", output_dir)
        return "Dependency installation timed out after 120 seconds"
    except OSError as exc:
        return f"Dependency installation failed: {exc}"
    if status != 0:
        if show_output:
            msg = stderr.strip() or f"uv sync exited with status {status}"
        else:
            msg = without_output("uv sync", status, "uv sync --directory", output_dir)
        logger.warning("uv sync failed in %s: %s", output_dir, msg)
        return f"Dependency installation failed: {msg}"
    return None


_IMPORT_TIMEOUT = 30.0
_TEST_TIMEOUT = 120.0


async def check_import(output_dir: Path, environment: Path) -> tuple[bool, str]:
    """Attempt to import the generated server module with the environment's Python.

    The command is wrapped with sandbox-exec on macOS to restrict
    network access and filesystem writes outside the output directory.
    """
    base_cmd = [str(_python(environment)), "-c", IMPORT_CHECK]
    cmd = sandboxed_command(base_cmd, output_dir)
    try:
        status, _, stderr = await run_command(
            cmd, output_dir, timeout=_IMPORT_TIMEOUT, env=_environment_variables(environment)
        )
    except TimeoutError:
        return False, f"Import check timed out after {_IMPORT_TIMEOUT:.0f} seconds"
    except OSError as exc:
        return False, f"Could not start {cmd[0]} for {environment}: {exc}"
    return (True, "") if status == 0 else (False, stderr.strip())


NO_PYTEST = "pytest is not installed in the project's environment, so its tests did not run"


async def sync_project(output_dir: Path, *, show_output: bool = False) -> str | None:
    """uv_sync for a project; without a pyproject.toml there is nothing to install.

    Stops at the links that `update` stops at, and says so like any other failure."""
    if not _projects(output_dir.resolve()):
        return None
    try:
        refuse_links(output_dir)
    except ValueError as exc:
        return str(exc)
    return await uv_sync(output_dir, show_output=show_output)


# Runs the pytest that is installed in the environment itself, not a pytest.py of the project or
# one from the user's or the system's packages. `python -m pytest` looks in the project folder
# first, and an editable project can be on the module path as well. So: no current folder, and
# right after the standard library the folder that pytest is installed in.
# Unlike ruff's, this start is not isolated (-I): the environment, its settings and the user's
# packages are what the project runs with, and its own code runs in this sandbox anyway.
_RUN_PYTEST = """\
import os, sys
sys.path[:] = [p for p in sys.path if p]
import runpy, sysconfig
from importlib import metadata
own = [sysconfig.get_path("purelib"), sysconfig.get_path("platlib")]
found = next(iter(metadata.distributions(name="pytest", path=own)), None)
if found is None:
    sys.exit("No module named pytest")
library = os.path.dirname(os.__file__)
place = sys.path.index(library) + 1 if library in sys.path else 0
sys.path.insert(place, str(found.locate_file("")))
runpy.run_module("pytest", run_name="__main__", alter_sys=True)
"""


async def run_tests(output_dir: Path, environment: Path) -> tuple[bool, int, int, str]:
    """Run pytest on the generated test_server.py.

    The command is wrapped with sandbox-exec on macOS to restrict
    network access and filesystem writes outside the output directory.

    Returns:
        (passed, tests_run, tests_failed, output)
    """
    python = str(_python(environment))
    base_cmd = [python, "-c", _RUN_PYTEST, "test_server.py", "-v", "--tb=short"]
    cmd = sandboxed_command(base_cmd, output_dir)
    try:
        env = _environment_variables(environment)
        status, output, _ = await run_command(
            cmd, output_dir, timeout=_TEST_TIMEOUT, env=env, merge=True
        )
    except TimeoutError:
        return False, 0, 0, f"Tests timed out after {_TEST_TIMEOUT:.0f} seconds"
    except OSError as exc:
        return False, 0, 0, f"Could not start {cmd[0]} for {environment}: {exc}"
    if status and not output.strip():
        output = f"pytest exited with status {status}"
    if status and output.strip().endswith("No module named pytest"):
        output = (
            f"{NO_PYTEST}. pytest is not installed in {environment} itself. "
            "Add it to the project's "
            "development dependencies and run `uv sync` in its folder, or install pytest "
            "into that environment."
        )
    plain_output = re.sub(r"\x1b\[[\d;]*m", "", output)
    summaries = re.findall(r"^(?:=+ )?(\d+ [^\n]+?) in [\d.]+s\b", plain_output, re.MULTILINE)
    summary = summaries[-1] if summaries else ""
    passed_match = re.search(r"(\d+) passed\b", summary)
    failed_match = re.search(r"(\d+) failed\b", summary)
    tests_passed_count = int(passed_match.group(1)) if passed_match else 0
    tests_failed_count = int(failed_match.group(1)) if failed_match else 0
    tests_run = tests_passed_count + tests_failed_count
    return status == 0, tests_run, tests_failed_count, output


def check_plan_conformance(code: str, plan: ServerPlan) -> list[str]:
    """Verify generated code contains components matching the plan.

    Returns a list of warning strings for missing or extra MCP components.
    """
    try:
        tree = ast.parse(code)
    except (SyntaxError, ValueError, RecursionError, MemoryError):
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
    show_output: bool = False,
) -> ValidationResult:
    """Run all validation layers on a generated server directory.

    When skip_execution=True, only runs syntax check, security scan, and lint.
    When strict=True, lint errors halt validation (no import check or tests).
    show_output is for the terminal: see check_lint.
    """
    server_py = output_dir / "server.py"
    if not server_py.is_file():
        return ValidationNotRunResult(errors=[f"No server.py found in {output_dir}"])
    try:
        code = server_py.read_text(encoding="utf-8")
        environment = None if skip_execution else project_environment(output_dir)
    except UnicodeDecodeError as exc:
        return ValidationNotRunResult(errors=[f"{server_py} is not UTF-8 text: {exc}"])
    except (OSError, ValueError, RuntimeError) as exc:
        return ValidationNotRunResult(errors=[str(exc)])
    errors: list[str] = []

    # Layer 1: Syntax
    syntax_ok, syntax_errors = check_syntax(code)
    if not syntax_ok:
        errors.extend(syntax_errors)
        return ValidationResult(syntax_ok=False, errors=errors, repair_errors=syntax_errors)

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
            repair_errors=security_findings,
        )

    # Layer 1.6: names FastMCP 4 removed or changed (stale code would fail at run time). A project
    # that runs on FastMCP 3 is not asked for them.
    removed = [str(finding) for finding in check_project_files(output_dir, environment)]
    if removed:
        errors.extend(removed)
        return ValidationResult(
            syntax_ok=True,
            lint_errors=[],
            import_ok=False,
            errors=errors,
            repair_errors=removed,
            environment=str(environment or ""),
        )

    # Layer 2: Lint (continue to import even with lint errors, unless strict)
    lint_errors = check_lint(server_py, show_output=show_output)
    errors.extend(lint_errors)
    # `errors` is for the user. Only `repair_errors` goes to the model provider.
    repair_errors = [*security_findings, *lint_for_repair(lint_errors)]

    if strict and lint_errors:
        return ValidationResult(
            syntax_ok=True,
            lint_errors=lint_errors,
            import_ok=False,
            errors=errors,
            repair_errors=repair_errors,
        )

    # Early return when execution is disabled (--no-execute)
    if environment is None:
        return ValidationResult(
            syntax_ok=True,
            lint_errors=lint_errors,
            import_ok=False,
            errors=errors,
            repair_errors=repair_errors,
        )

    # Layer 3: Import check
    import_ok, import_error = await check_import(output_dir, environment)
    if not import_ok:
        import_error, import_report = split_import_report(import_error)
        repair_errors.append(import_report)
        if import_error:
            errors.append(import_error)
        return ValidationResult(
            syntax_ok=True,
            lint_errors=lint_errors,
            import_ok=False,
            errors=errors,
            repair_errors=repair_errors,
            environment=str(environment),
        )

    # Layer 4: Tests
    tests_passed, tests_run, tests_failed, test_output = await run_tests(output_dir, environment)
    if not tests_run and NO_PYTEST in test_output:
        errors.append(NO_PYTEST)
    elif not tests_passed and tests_failed == 0:
        # A fixed sentence, so it may go to self-heal too. The output itself may not.
        errors.append(NO_FAILED_TEST)
        repair_errors.append(NO_FAILED_TEST)

    return ValidationResult(
        syntax_ok=True,
        lint_errors=lint_errors,
        import_ok=True,
        tests_passed=tests_passed,
        tests_run=tests_run,
        tests_failed=tests_failed,
        test_output=test_output,
        errors=errors,
        repair_errors=repair_errors,
        environment=str(environment),
    )
