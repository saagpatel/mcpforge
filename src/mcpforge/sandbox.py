"""Sandbox: restrict execution of AI-generated code during validation.

Uses macOS sandbox-exec (seatbelt) on macOS when enabled. Other platforms
run generated code without sandboxing. Controlled by environment:
  MCPFORGE_NO_SANDBOX=1  — disable all sandboxing (for CI or non-macOS)
"""

import csv
import os
import shutil
import sys
import sysconfig
from pathlib import Path

_SANDBOX_DISABLED = os.environ.get("MCPFORGE_NO_SANDBOX", "") == "1"


# uv needs a cache it can write to even when it installs nothing. Sandboxed commands get one
# inside the project, so the sandbox does not have to open the user's own cache, wherever uv
# keeps it. The project is the working directory of every sandboxed command. Not in .venv:
# that folder can be a link, or belong to another environment setting.
UV_RUN = ("run", "--no-sync", "--cache-dir", ".uv-cache")


# macOS seatbelt profile: deny-default, allow only what's needed.
# The output directory is a parameter: a quote in a folder name must not add rules.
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


def sandboxed_command(cmd: list[str], output_dir: Path) -> list[str]:
    """Wrap a command with macOS sandbox-exec if available.

    On macOS: prepends sandbox-exec with a deny-default seatbelt profile
    that blocks network access and restricts file writes to output_dir.
    On other platforms: returns the command unchanged.
    If MCPFORGE_NO_SANDBOX=1: returns the command unchanged.
    """
    if _SANDBOX_DISABLED or sys.platform != "darwin":
        return cmd

    folder = f"OUTPUT_DIR={output_dir.resolve()}"
    return ["/usr/bin/sandbox-exec", "-D", folder, "-p", _build_seatbelt_profile(), *cmd]


def _program_folders(project: Path | None) -> list[str]:
    """The PATH folders that no project can fill: absolute ones, outside `project`.

    A relative or empty entry means the working folder, which often is the project."""
    root = project.resolve() if project else None
    return [
        entry
        for entry in os.environ.get("PATH", os.defpath).split(os.pathsep)
        if Path(entry).is_absolute() and not (root and Path(entry).resolve().is_relative_to(root))
    ]


def program(name: str, project: Path | None = None) -> str:
    """The absolute path of a program for work in `project`; FileNotFoundError if missing."""
    for folder in _program_folders(project):
        # With a folder in the name, which() looks there only, on Windows as well.
        if found := shutil.which(os.path.join(folder, name)):
            return found
    raise FileNotFoundError(f"{name} was not found in a PATH folder outside the project")


def program_env(project: Path | None = None) -> dict[str, str]:
    """The environment for such a program, because npm and uv look up programs themselves."""
    return {**os.environ, "PATH": os.pathsep.join(_program_folders(project))}


def _recorded_ruff(site: Path) -> str | None:
    name = "ruff" + (sysconfig.get_config_var("EXE") or "")
    for record in site.glob("ruff-*.dist-info/RECORD"):
        with record.open(encoding="utf-8", newline="") as lines:
            entries = [Path(row[0]) for row in csv.reader(lines) if row]
        for entry in entries:
            if entry.name == name and entry.parent.name in {"bin", "Scripts"}:
                # pip install --target moves the script, but not its entry.
                for script in (site / entry, site / entry.parent.name / name):
                    if script.is_file():
                        return os.path.normpath(script)
    return None


def bundled_ruff() -> str | None:
    """The absolute path of the ruff that was installed with mcpforge, or None.

    It comes from the install record in the folder mcpforge was imported from. Nothing is
    imported and sys.path is not searched, because PYTHONPATH can name the current folder."""
    site = Path(__file__).resolve().parent.parent
    own = [Path(sysconfig.get_path(kind)).resolve() for kind in ("purelib", "platlib")]
    installed = any(site.glob("fastmcp_builder-*.dist-info"))
    # A source checkout has no record of its own, so there the running environment counts.
    sites = [site, *own] if site in own or not installed else [site]
    return next((ruff for folder in sites if (ruff := _recorded_ruff(folder))), None)


def is_sandbox_enabled() -> bool:
    """Return True if sandboxing is active (macOS + not disabled)."""
    return not _SANDBOX_DISABLED and sys.platform == "darwin"
