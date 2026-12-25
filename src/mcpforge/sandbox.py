"""Sandbox: restrict execution of AI-generated code during validation.

Uses macOS sandbox-exec (seatbelt) on macOS when enabled. Other platforms
run generated code without sandboxing. Controlled by environment:
  MCPFORGE_NO_SANDBOX=1  — disable all sandboxing (for CI or non-macOS)
"""

import os
import site
import sys
from pathlib import Path, PurePath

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


_RUN_RUFF = (
    "import runpy, sys; sys.path.insert(0, sys.argv.pop(1)); sys.path.append(sys.argv.pop(1)); "
    "runpy.run_module('ruff', run_name='__main__', alter_sys=True)"
)


def ruff_command(*args: str) -> list[str]:
    """Start the ruff installed with mcpforge; use it with ruff_env().

    -I: neither the current folder, nor the user's packages, nor a PYTHON* variable can run
    code first. The folder mcpforge was imported from is passed on its own, so that a ruff
    installed next to it is found. The user's packages come last, for `pip install --user -e`,
    without running their .pth files; not if their path is relative to the current folder.
    Which ruff program the module picks is its own choice."""
    own_folder = str(Path(__file__).resolve().parent.parent)
    users = _users_packages() or own_folder
    return [sys.executable, "-I", "-c", _RUN_RUFF, own_folder, users, *args]


def _users_packages(kind: type[PurePath] = PurePath) -> str:
    """The user's own packages, if there are any and their path is a full one."""
    # os.path.isabs is not enough: on Windows with Python 3.12 it takes a path without a drive.
    users = site.getusersitepackages() if site.ENABLE_USER_SITE else ""
    return users if kind(users).is_absolute() else ""


# What ruff needs to find the user's own configuration, and to start. Everything else stays
# out: Python reads _PYTHON_SYSCONFIGDATA_PATH even with -I and could load code from the
# current folder, and RUFF_OUTPUT_FILE would make ruff overwrite a file.
_RUFF_VARIABLES = frozenset(
    "PATH HOME XDG_CONFIG_HOME XDG_CACHE_HOME TMPDIR LANG NO_COLOR SYSTEMROOT USERPROFILE "
    "APPDATA LOCALAPPDATA TEMP TMP PATHEXT".split()
)


def ruff_env() -> dict[str, str]:
    return {k: v for k, v in os.environ.items() if k in _RUFF_VARIABLES or k.startswith("LC_")}


def is_sandbox_enabled() -> bool:
    """Return True if sandboxing is active (macOS + not disabled)."""
    return not _SANDBOX_DISABLED and sys.platform == "darwin"
