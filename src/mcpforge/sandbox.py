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
# {output_dir} is replaced at runtime with the actual output directory.
def _build_seatbelt_profile(output_dir: Path) -> str:
    """Build a macOS seatbelt profile for sandboxing generated code execution.

    Allows file writes to: output dir, temp dirs.
    Denies: network access.
    """
    resolved_output = str(output_dir.resolve())

    return f"""\
(version 1)
(deny default)
(allow file-read*)
(allow file-write*
    (literal "/dev/null")
    (subpath "{resolved_output}")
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


def sandboxed_command(cmd: list[str], output_dir: Path) -> list[str]:
    """Wrap a command with macOS sandbox-exec if available.

    On macOS: prepends sandbox-exec with a deny-default seatbelt profile
    that blocks network access and restricts file writes to output_dir.
    On other platforms: returns the command unchanged.
    If MCPFORGE_NO_SANDBOX=1: returns the command unchanged.
    """
    if _SANDBOX_DISABLED or sys.platform != "darwin":
        return cmd

    profile = _build_seatbelt_profile(output_dir)
    return ["sandbox-exec", "-p", profile, *cmd]


def is_sandbox_enabled() -> bool:
    """Return True if sandboxing is active (macOS + not disabled)."""
    return not _SANDBOX_DISABLED and sys.platform == "darwin"
