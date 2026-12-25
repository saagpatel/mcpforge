"""Sandbox: restrict execution of AI-generated code during validation.

Uses macOS sandbox-exec (seatbelt) on macOS when enabled. Other platforms
run generated code without sandboxing. Controlled by environment:
  MCPFORGE_NO_SANDBOX=1  — disable all sandboxing (for CI or non-macOS)
"""

import os
import sys
from pathlib import Path

_SANDBOX_DISABLED = os.environ.get("MCPFORGE_NO_SANDBOX", "") == "1"


# uv wants a cache it can write to even when it installs nothing. The user's own cache is
# no place for generated code to write, and uv can keep it in several folders, so sandboxed
# commands get one inside the project. The project is the working directory of every command.
UV_RUN = ("uv", "run", "--no-sync", "--cache-dir", ".venv/uv-cache")

# macOS seatbelt profile: deny-default, allow only what's needed. Writes go to the project
# and the temp folders. The project is a parameter, so nothing in its path can change the
# rules, and it cannot be moved away: a link in its place would open another folder to the
# next command.
_SEATBELT_PROFILE = """\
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
(deny file-write-unlink (literal (param "OUTPUT_DIR")))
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

    project = f"OUTPUT_DIR={output_dir.resolve()}"
    return ["sandbox-exec", "-p", _SEATBELT_PROFILE, "-D", project, *cmd]


def is_sandbox_enabled() -> bool:
    """Return True if sandboxing is active (macOS + not disabled)."""
    return not _SANDBOX_DISABLED and sys.platform == "darwin"
