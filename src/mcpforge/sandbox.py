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


# ruff's module looks for its program below the user's home folder too, if it is nowhere else.
# HOME and APPDATA can point into a project, so that search gets the usual folder instead.
_RUN_RUFF = """\
import runpy, sys, sysconfig
sys.path.insert(0, sys.argv.pop(1))
usual = "nt" if sys.platform == "win32" else "posix_prefix"
sysconfig.get_preferred_scheme = lambda key: usual
runpy.run_module("ruff", run_name="__main__", alter_sys=True)
"""

RUFF_MISSING = (
    "ruff was not found beside mcpforge. Install mcpforge in an environment of its own, "
    "with `uv tool install`, pipx or in a venv."
)


def ruff_is_missing(message: str) -> bool:
    """Whether Python found no ruff module, or the module found no program."""
    return "No module named ruff" in message or "Could not find the ruff binary" in message


def ruff_command(*args: str) -> list[str]:
    """Start the ruff installed with mcpforge; use it with ruff_env().

    -I: neither the current folder, nor the user's packages, nor a PYTHON* variable can run
    code first; -B writes no __pycache__. ruff comes from the environment that mcpforge runs
    in, or from the folder that mcpforge was imported from, which is passed on."""
    own_folder = str(Path(__file__).resolve().parent.parent)
    return [sys.executable, "-I", "-B", "-c", _RUN_RUFF, own_folder, *args]


# What ruff needs to find the user's own configuration, and to start. Everything else stays
# out: Python reads _PYTHON_SYSCONFIGDATA_PATH even with -I and could load code from the
# current folder, and RUFF_OUTPUT_FILE would make ruff overwrite a file.
_RUFF_VARIABLES = set("PATH HOME XDG_CONFIG_HOME XDG_CACHE_HOME TMPDIR LANG NO_COLOR".split())
if sys.platform == "win32":
    _RUFF_VARIABLES |= set("SYSTEMROOT USERPROFILE APPDATA LOCALAPPDATA TEMP TMP PATHEXT".split())


def ruff_env() -> dict[str, str]:
    return {k: v for k, v in os.environ.items() if k in _RUFF_VARIABLES or k.startswith("LC_")}


def is_sandbox_enabled() -> bool:
    """Return True if sandboxing is active (macOS + not disabled)."""
    return not _SANDBOX_DISABLED and sys.platform == "darwin"
