"""TypeScript validator: type-check and test a generated TS MCP server."""

import logging
import re
from pathlib import Path
from typing import Literal

from mcpforge.models import NO_FAILED_TEST, ValidationNotRunResult, ValidationResult
from mcpforge.sandbox import run_command, without_output
from mcpforge.utils import refuse_links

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


async def npm_install(output_dir: Path, *, show_output: bool = False) -> str | None:
    """Run npm install in output_dir.

    Returns an error message when installation fails, with npm's own text only if `show_output`.
    """
    try:
        status, _, stderr = await run_command(
            ["npm", "install"], output_dir, timeout=120.0, own_group=False
        )
    except TimeoutError:
        logger.warning("npm install timed out after 120 seconds in %s", output_dir)
        return "Dependency installation timed out after 120 seconds"
    except OSError as exc:
        return f"Dependency installation failed: {exc}"
    if status != 0:
        if show_output:
            message = stderr.strip() or f"npm install exited with status {status}"
        else:
            message = without_output("npm install", status, "npm install --prefix", output_dir)
        return f"Dependency installation failed: {message}"
    return None


_TYPE_ERROR = re.compile(r"(?:(?P<file>\S.*?)\(\d+,\d+\): )?error TS\d+(?=: )")


def _own_type_errors(output_dir: Path, lines: list[str]) -> list[str]:
    """Of tsc's output the type errors, and their text if it is about a file of the project.

    Of a linked file, one outside, or none at all only the place and the number stay."""
    kept: list[str] = []
    own = False
    for line in lines:
        if line[0].isspace():  # more about the error above
            if own:
                kept.append(line)
            continue
        own = False
        if not (found := _TYPE_ERROR.match(line)):
            continue
        if file := found["file"]:
            inside = not Path(file).is_absolute() and ".." not in Path(file).parts
            own = inside and (output_dir / file).is_file()
            try:
                refuse_links(output_dir, [file])
            except ValueError:
                own = False
        kept.append(line if own else found[0])
    return kept


async def check_types(output_dir: Path, *, show_output: bool = False) -> tuple[bool, list[str]]:
    """Run tsc --noEmit to type-check the TypeScript source.

    Returns (ok, error_lines): all that tsc printed with `show_output`, else its type errors.
    """
    try:
        status, output, _ = await run_command(
            ["npx", "tsc", "--noEmit", "--pretty", "false"], output_dir, timeout=60.0, merge=True
        )
    except TimeoutError:
        return False, ["tsc --noEmit timed out after 60 seconds"]
    except OSError as exc:
        return False, [f"Could not start tsc: {exc}"]
    if status == 0:
        return True, []
    lines = [line for line in output.splitlines() if line.strip()]
    if show_output:
        return False, lines
    kept = _own_type_errors(output_dir, lines)
    if kept != lines:
        kept.append(without_output("npx tsc --noEmit", status, "mcpforge validate", output_dir))
    return False, kept


async def run_tests_ts(output_dir: Path) -> tuple[bool, int, int, str]:
    """Run vitest in the output directory.

    Returns (all_passed, tests_run, tests_failed, output_text).
    """
    try:
        status, output, _ = await run_command(
            ["npx", "vitest", "run"], output_dir, timeout=120.0, merge=True
        )
    except TimeoutError:
        return False, 0, 0, "Tests timed out after 120 seconds"
    except OSError as exc:
        return False, 0, 0, f"Could not start vitest: {exc}"
    if status and not output.strip():
        output = f"Vitest exited with status {status}"
    tests_run, tests_failed_count = _parse_vitest_counts(output)
    return status == 0, tests_run, tests_failed_count, output


async def validate_server_ts(
    output_dir: Path, *, skip_execution: bool = False, show_output: bool = False
) -> ValidationResult:
    """Orchestrate npm install → tsc → vitest, or record write-only generation."""
    if skip_execution:
        return TypeScriptWriteOnlyResult()

    errors: list[str] = []

    # Step 1: npm install
    install_error = await npm_install(output_dir, show_output=show_output)
    if install_error:
        return ValidationNotRunResult(errors=[install_error])

    # Step 2: Type check (covers both syntax and type errors)
    type_ok, tsc_errors = await check_types(output_dir, show_output=show_output)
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
    if not tests_passed and tests_failed == 0:
        errors.append(NO_FAILED_TEST)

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
