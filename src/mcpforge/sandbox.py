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


def _uv_cache_dir(output_dir: Path) -> Path:
    """The cache folder uv really uses, so the profile allows writes to the right one.

    It is not always ``~/.cache/uv``: uv honors XDG_CACHE_HOME and its own settings, and on
    a Mac it keeps using ``~/Library/Caches/uv`` when that older folder exists. uv is asked
    from ``/`` on purpose. A generated project can carry its own ``cache-dir`` setting, and
    that must never decide which folder generated code may write to.

    The sandboxed uv runs inside ``output_dir``, so a relative UV_CACHE_DIR means a folder
    there, not one under the folder mcpforge was started from.
    """
    configured = os.environ.get("UV_CACHE_DIR")
    if configured:
        return (output_dir / configured).resolve()
    try:
        answer = subprocess.run(
            ["uv", "cache", "dir"], cwd="/", capture_output=True, text=True, timeout=10, check=True
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        answer = ""
    if not answer or not Path(answer).is_absolute():
        return Path.home() / ".cache" / "uv"
    return Path(answer).resolve()


# macOS seatbelt profile: deny-default, allow only what's needed. The two folders are
# parameters, so a quote or a backslash in a path cannot change what the profile says.
_SEATBELT_PROFILE = """\
(version 1)
(deny default)
(allow file-read*)
(allow file-write*
    (literal "/dev/null")
    (subpath (param "OUTPUT_DIR"))
    (subpath (param "UV_CACHE"))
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

    output = output_dir.resolve()
    cache = _uv_cache_dir(output)
    if Path.home().resolve().is_relative_to(cache):
        # A cache setting this wide would open the whole home folder. Grant nothing extra.
        cache = output
    return [
        "sandbox-exec",
        "-p",
        _SEATBELT_PROFILE,
        "-D",
        f"OUTPUT_DIR={output}",
        "-D",
        f"UV_CACHE={cache}",
        *cmd,
    ]


def is_sandbox_enabled() -> bool:
    """Return True if sandboxing is active (macOS + not disabled)."""
    return not _SANDBOX_DISABLED and sys.platform == "darwin"
