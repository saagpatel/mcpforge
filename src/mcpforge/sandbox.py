"""Sandbox: restrict execution of AI-generated code during validation.

Uses macOS sandbox-exec (seatbelt) on macOS when enabled. Other platforms
run generated code without sandboxing. Controlled by environment:
  MCPFORGE_NO_SANDBOX=1  — disable all sandboxing (for CI or non-macOS)
"""

import os
import sys
from pathlib import Path

_SANDBOX_DISABLED = os.environ.get("MCPFORGE_NO_SANDBOX", "") == "1"


# uv needs a cache it can write to even when it installs nothing. Sandboxed commands get one
# inside the project, so the sandbox does not have to open the user's own cache, wherever uv
# keeps it. The project is the working directory of every sandboxed command. Not in .venv:
# that folder can be a link, or belong to another environment setting.
UV_RUN = ("uv", "run", "--no-sync", "--cache-dir", ".uv-cache")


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


# By full path: another program of this name on PATH would run the step without a sandbox.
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


_RUN_RUFF = (
    "import runpy, sys; sys.path.insert(0, sys.argv.pop(1)); "
    "runpy.run_module('ruff', run_name='__main__', alter_sys=True)"
)


def ruff_command(*args: str) -> list[str]:
    """Start the ruff installed with mcpforge; use it with ruff_env().

    A ruff.py or sitecustomize.py in the current folder stays out: -P and no PYTHONPATH. The
    folder mcpforge was imported from is passed on its own, so its ruff module is found
    without PYTHONPATH. Which ruff program that module then picks is its own choice."""
    own_folder = str(Path(__file__).resolve().parent.parent)
    return [sys.executable, "-P", "-c", _RUN_RUFF, own_folder, *args]


def ruff_env() -> dict[str, str]:
    """Without ruff's own variables too: RUFF_OUTPUT_FILE would make it overwrite a file."""
    return {k: v for k, v in os.environ.items() if k != "PYTHONPATH" and not k.startswith("RUFF_")}


def is_sandbox_enabled() -> bool:
    """Return True if sandboxing is active (macOS + not disabled)."""
    return not _SANDBOX_DISABLED and sys.platform == "darwin"
