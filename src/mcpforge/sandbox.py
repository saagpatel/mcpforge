"""Sandbox: restrict execution of AI-generated code during validation.

Uses macOS sandbox-exec (seatbelt) on macOS when enabled. Other platforms
run generated code without sandboxing. Controlled by environment:
  MCPFORGE_NO_SANDBOX=1  — disable all sandboxing (for CI or non-macOS)
"""

import asyncio
import os
import signal
import sys
import tempfile
from contextlib import suppress
from pathlib import Path

_SANDBOX_DISABLED = os.environ.get("MCPFORGE_NO_SANDBOX", "") == "1"


# macOS seatbelt profile: deny-default, allow only what's needed.
# The output directory is a parameter, so a quote in its name cannot add rules.
def _build_seatbelt_profile() -> str:
    """Build a macOS seatbelt profile for sandboxing generated code execution.

    Allows file writes to: output dir, temp dirs.
    Denies: network access.
    """
    return """\
(version 1)
(deny default)
(allow file-read*)
(allow file-write*
    (literal "/dev/null")
    (subpath (param "OUTPUT_DIR"))
    (subpath "/private/var/folders")
    (subpath "/var/folders")
    (subpath "/tmp")
)
(allow process-exec)
(allow process-fork)
(allow sysctl-read)
(allow mach-lookup)
(allow mach-register)
(allow signal)
(allow ipc-posix-shm-read-data)
(allow ipc-posix-shm-write-data)
(allow ipc-posix-shm-write-create)
(deny network*)
"""


# By full path: the PATH of the sandboxed step begins with the project environment's folder.
_SANDBOX_EXEC = "/usr/bin/sandbox-exec"


def sandboxed_command(cmd: list[str], output_dir: Path) -> list[str]:
    """Wrap a command with macOS sandbox-exec.

    On macOS: prepends sandbox-exec with a deny-default seatbelt profile
    that blocks network access and restricts file writes to output_dir.
    If sandbox-exec cannot start, the command does not run either.
    On other platforms: returns the command unchanged.
    If MCPFORGE_NO_SANDBOX=1: returns the command unchanged.
    """
    if _SANDBOX_DISABLED or sys.platform != "darwin":
        return cmd

    folder = f"OUTPUT_DIR={output_dir.resolve()}"
    return [_SANDBOX_EXEC, "-D", folder, "-p", _build_seatbelt_profile(), *cmd]


def _end(proc: asyncio.subprocess.Process, own_group: bool) -> None:
    """End a process; with its own group, also everything it started and left in the group."""
    with suppress(ProcessLookupError, PermissionError):
        if own_group and sys.platform != "win32":
            os.killpg(proc.pid, signal.SIGKILL)
        elif proc.returncode is None:
            proc.kill()


async def run_command(
    command: list[str],
    folder: Path,
    *,
    timeout: float,
    env: dict[str, str] | None = None,
    own_group: bool = True,
    merge: bool = False,
) -> tuple[int, str, str]:
    """Run a command and return its exit status, standard output and standard error.

    With `merge`, both outputs are in the first. Raises TimeoutError, and OSError if the
    command cannot start. However this ends, also by cancellation, the command is ended, and
    with `own_group` what it started as well. Output goes to files, because a child that
    keeps a pipe open would hold up the answer.
    Without `own_group` the command keeps the user's terminal, for a password prompt."""
    with tempfile.TemporaryFile() as output, tempfile.TemporaryFile() as errors:
        proc = await asyncio.create_subprocess_exec(
            *command,
            cwd=folder.resolve(),
            env=env,
            stdin=asyncio.subprocess.DEVNULL if own_group else None,
            stdout=output,
            stderr=asyncio.subprocess.STDOUT if merge else errors,
            start_new_session=own_group,
        )
        try:
            status = await asyncio.wait_for(proc.wait(), timeout)
        finally:
            _end(proc, own_group)
            with suppress(TimeoutError):
                await asyncio.wait_for(proc.wait(), 5.0)
        texts = []
        for file in (output, errors):
            file.seek(0)
            texts.append(file.read().decode(errors="replace"))
        return status, texts[0], texts[1]


_RUN_RUFF = (
    "import runpy, sys; sys.path.insert(0, sys.argv.pop(1)); "
    "runpy.run_module('ruff', run_name='__main__', alter_sys=True)"
)


def ruff_command(*args: str) -> list[str]:
    """Start the ruff installed with mcpforge; use it with ruff_env().

    A ruff.py or sitecustomize.py in the current folder stays out: -P and no PYTHONPATH. The
    folder mcpforge was imported from is passed on its own, for `pip install --target`."""
    own_folder = str(Path(__file__).resolve().parent.parent)
    return [sys.executable, "-P", "-c", _RUN_RUFF, own_folder, *args]


def ruff_env() -> dict[str, str]:
    return {name: value for name, value in os.environ.items() if name != "PYTHONPATH"}


def is_sandbox_enabled() -> bool:
    """Return True if sandboxing is active (macOS + not disabled)."""
    return not _SANDBOX_DISABLED and sys.platform == "darwin"
