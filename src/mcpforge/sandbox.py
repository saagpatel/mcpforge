"""Sandbox: restrict execution of AI-generated code during validation.

Uses macOS sandbox-exec (seatbelt) on macOS when enabled. Other platforms
run generated code without sandboxing. Controlled by environment:
  MCPFORGE_NO_SANDBOX=1  — disable all sandboxing (for CI or non-macOS)
"""

import os
import subprocess
import sys
from pathlib import Path

_SANDBOX_DISABLED = os.environ.get("MCPFORGE_NO_SANDBOX", "") == "1"


def _uv_cache_dir() -> Path:
    """The cache folder uv really uses, so the profile allows writes to the right one.

    It is not always ``~/.cache/uv``: uv honors XDG_CACHE_HOME and its own settings, and on
    a Mac it keeps using ``~/Library/Caches/uv`` when that older folder exists. uv is asked
    from ``/`` on purpose. A generated project can carry its own ``cache-dir`` setting, and
    that must never decide which folder generated code may write to.
    """
    configured = os.environ.get("UV_CACHE_DIR")
    if configured:
        return Path(configured).expanduser().resolve()
    try:
        answer = subprocess.run(
            ["uv", "cache", "dir"], cwd="/", capture_output=True, text=True, timeout=10, check=True
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        answer = ""
    if not answer or not Path(answer).is_absolute():
        return Path.home() / ".cache" / "uv"
    return Path(answer).resolve()


# macOS seatbelt profile: deny-default, allow only what's needed.
# {output_dir} is replaced at runtime with the actual output directory.
def _build_seatbelt_profile(output_dir: Path) -> str:
    """Build a macOS seatbelt profile for sandboxing generated code execution.

    Allows file writes to: output dir, uv cache, temp dirs.
    Denies: network access.
    """
    uv_cache = str(_uv_cache_dir())
    resolved_output = str(output_dir.resolve())

    return f"""\
(version 1)
(deny default)
(allow file-read*)
(allow file-write*
    (literal "/dev/null")
    (subpath "{resolved_output}")
    (subpath "{uv_cache}")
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
