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


_RUN_RUFF = """\
import runpy, sys, sysconfig
sys.path.insert(0, sys.argv.pop(1))
scheme = sys.argv.pop(1)
sysconfig.get_preferred_scheme = lambda key: scheme
runpy.run_module("ruff", run_name="__main__", alter_sys=True)
"""


def _last_scheme(platform: str, own_folder: str, appdata: str) -> str:
    """Where ruff's module looks for its program if it is nowhere else.

    By itself it takes the user's folder, from HOME or APPDATA. Both can point into a project,
    so it gets the usual folder instead. Only on Windows, `pip install --user` needs the
    user's folder; there it counts if mcpforge itself is installed below APPDATA.
    """
    if platform != "win32":
        return "posix_prefix"
    inside = appdata and own_folder.lower().startswith(appdata.lower().rstrip("\\/") + "\\")
    return "nt_user" if inside else "nt"


RUFF_MISSING = (
    "ruff was not found beside mcpforge. Install mcpforge in an environment of its own, "
    "with `uv tool install`, pipx or in a venv."
)


def ruff_command(*args: str) -> list[str]:
    """Start the ruff installed with mcpforge; use it with ruff_env().

    -I: neither the current folder, nor the user's packages, nor a PYTHON* variable can run
    code first; -B writes no __pycache__. ruff comes from the environment that mcpforge runs
    in, or from the folder that mcpforge was imported from, which is passed on."""
    own_folder = str(Path(__file__).resolve().parent.parent)
    scheme = _last_scheme(sys.platform, own_folder, os.environ.get("APPDATA", ""))
    return [sys.executable, "-I", "-B", "-c", _RUN_RUFF, own_folder, scheme, *args]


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
