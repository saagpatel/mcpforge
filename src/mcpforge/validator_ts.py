"""TypeScript validator: type-check and test a generated TS MCP server."""

import asyncio
import logging
import re
from pathlib import Path
from typing import Literal

from mcpforge.models import ValidationNotRunResult, ValidationResult
from mcpforge.sandbox import program, program_env

logger = logging.getLogger(__name__)


class TypeScriptWriteOnlyResult(ValidationResult):
    """Generated TypeScript files exist, but no validation was performed."""

    validation_mode: Literal["write_only"] = "write_only"

    @property
    def is_valid(self) -> bool:
        return False


def _parse_vitest_counts(output: str) -> tuple[int, int]:
    """Return (tests_run, tests_failed) from Vitest summary output."""
    tests_line = ""
    for line in output.splitlines():
        if re.match(r"^\s*Tests\s+", line):
            tests_line = line

    if tests_line:
        total_match = re.search(r"\((\d+)\)", tests_line)
        failed_match = re.search(r"(\d+)\s+failed", tests_line)
        if total_match:
            tests_run = int(total_match.group(1))
        else:
            count_matches = re.findall(r"(\d+)\s+(?:passed|failed|skipped|todo)", tests_line)
            tests_run = sum(int(count) for count in count_matches)
        tests_failed = int(failed_match.group(1)) if failed_match else 0
        return tests_run, tests_failed

    passed_match = re.search(r"(\d+)\s+passed", output)
    failed_match = re.search(r"(\d+)\s+failed", output)
    tests_passed_count = int(passed_match.group(1)) if passed_match else 0
    tests_failed_count = int(failed_match.group(1)) if failed_match else 0
    return tests_passed_count + tests_failed_count, tests_failed_count


async def npm_install(output_dir: Path) -> str | None:
    """Run npm install in output_dir.

    Returns an error message when installation fails.
    """
    try:
        proc = await asyncio.create_subprocess_exec(
            program("npm", output_dir),
            "install",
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
            message = stderr.decode(errors="replace").strip()
            if not message:
                message = f"npm install exited with status {proc.returncode}"
            return f"Dependency installation failed: {message}"
        return None
    except TimeoutError:
        proc.kill()
        await proc.wait()
        logger.warning("npm install timed out after 120 seconds in %s", output_dir)
        return "Dependency installation timed out after 120 seconds"


async def check_types(output_dir: Path) -> tuple[bool, list[str]]:
    """Run tsc --noEmit to type-check the TypeScript source.

    Returns (ok, error_lines).
    """
    proc = await asyncio.create_subprocess_exec(
        program("npx", output_dir),
        "tsc",
        "--noEmit",
        cwd=output_dir.resolve(),
        env=program_env(output_dir),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )
    try:
        stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=60.0)
        output = stdout.decode(errors="replace")
        if proc.returncode == 0:
            return True, []
        error_lines = [line for line in output.splitlines() if line.strip()]
        return False, error_lines
    except TimeoutError:
        proc.kill()
        await proc.wait()
        return False, ["tsc --noEmit timed out after 60 seconds"]


async def run_tests_ts(output_dir: Path) -> tuple[bool, int, int, str]:
    """Run vitest in the output directory.

    Returns (all_passed, tests_run, tests_failed, output_text).
    """
    proc = await asyncio.create_subprocess_exec(
        program("npx", output_dir),
        "vitest",
        "run",
        cwd=output_dir.resolve(),
        env=program_env(output_dir),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )
    try:
        stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=120.0)
        output = stdout.decode(errors="replace")
        tests_run, tests_failed_count = _parse_vitest_counts(output)
        return proc.returncode == 0, tests_run, tests_failed_count, output
    except TimeoutError:
        proc.kill()
        await proc.wait()
        return False, 0, 0, "Tests timed out after 120 seconds"


async def validate_server_ts(output_dir: Path, *, skip_execution: bool = False) -> ValidationResult:
    """Orchestrate npm install → tsc → vitest, or record write-only generation."""
    if skip_execution:
        return TypeScriptWriteOnlyResult()

    errors: list[str] = []

    # Step 1: npm install
    install_error = await npm_install(output_dir)
    if install_error:
        return ValidationNotRunResult(errors=[install_error])

    # Step 2: Type check (covers both syntax and type errors)
    type_ok, tsc_errors = await check_types(output_dir)
    errors.extend(tsc_errors)

    if not type_ok:
        return ValidationResult(
            syntax_ok=False,
            import_ok=False,
            lint_errors=tsc_errors,
            errors=errors,
        )

    # Step 3: Tests
    tests_passed, tests_run, tests_failed, test_output = await run_tests_ts(output_dir)

    return ValidationResult(
        syntax_ok=True,
        import_ok=True,
        lint_errors=[],
        tests_passed=tests_passed,
        tests_run=tests_run,
        tests_failed=tests_failed,
        test_output=test_output,
        errors=errors,
    )
