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


def _leads_through(path: Path, folder: Path) -> bool:
    """Whether ``path`` is ``folder`` or passes through it, however it is spelled.

    Folders are compared by identity: ``/tmp/x`` and ``/private/tmp/x`` are the same one,
    and so are two spellings that differ only in case on most Macs."""
    for part in (path, *path.parents):
        try:
            if part.samefile(folder):
                return True
        except OSError:
            continue  # this part, or the folder itself, does not exist
    return False


def _uv_cache_dir(output_dir: Path) -> Path:
    """The one folder besides ``output_dir`` that the sandboxed uv may write to.

    uv's cache is not always ``~/.cache/uv``: uv honors XDG_CACHE_HOME and its own settings,
    and on a Mac it keeps using ``~/Library/Caches/uv`` when that older folder exists. So uv
    is asked, from ``/`` on purpose: a generated project can carry its own ``cache-dir``.

    Generated code must never decide what it may write to. Whenever the project could
    influence the path, this returns ``output_dir``, which is writable already. That holds
    for a relative UV_CACHE_DIR, which uv reads from inside the project and which may be a
    symlink there, and for any path that leads through the project.
    """
    configured = os.environ.get("UV_CACHE_DIR")
    if configured:
        cache = Path(configured)
    else:
        try:
            answer = subprocess.run(
                ["uv", "cache", "dir", "--color", "never"],
                cwd="/",
                capture_output=True,
                timeout=10,
                check=True,
            ).stdout
        except (OSError, subprocess.SubprocessError):
            answer = b""
        # Only the line ending goes: spaces are valid at the end of a folder name.
        cache = Path(os.fsdecode(answer.removesuffix(b"\n")))
        if not cache.is_absolute():
            cache = Path.home() / ".cache" / "uv"
    if not cache.is_absolute() or _leads_through(cache, output_dir):
        return output_dir
    resolved = cache.resolve()
    if Path.home().resolve().is_relative_to(resolved):
        return output_dir  # a setting this wide would open the whole home folder
    return resolved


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
    return [
        "sandbox-exec",
        "-p",
        _SEATBELT_PROFILE,
        "-D",
        f"OUTPUT_DIR={output}",
        "-D",
        f"UV_CACHE={_uv_cache_dir(output)}",
        *cmd,
    ]


def is_sandbox_enabled() -> bool:
    """Return True if sandboxing is active (macOS + not disabled)."""
    return not _SANDBOX_DISABLED and sys.platform == "darwin"
