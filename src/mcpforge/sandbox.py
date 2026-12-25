"""Sandbox: restrict execution of AI-generated code during validation.

Uses macOS sandbox-exec (seatbelt) on macOS when enabled. Other platforms
run generated code without sandboxing. Controlled by environment:
  MCPFORGE_NO_SANDBOX=1  — disable all sandboxing (for CI or non-macOS)
"""

import base64
import csv
import functools
import hashlib
import os
import re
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


# What uv, npm and the tools they start look up in PATH by themselves.
_LOOKED_UP = re.compile(
    r"(uvx?|node|npm|npx|(python|pypy|graalpy)[\w.]*|git|ssh|keyring|env|sh|bash|cmd|powershell"
    r"|make|cc|c\+\+|gcc|g\+\+|clang|clang\+\+|ld|ar|xcrun)(\.(exe|com|cmd|bat|ps1))?",
    re.IGNORECASE,
)


def _leads_into(path: str, project: Path | None) -> bool:
    """Whether the way to `path`, links included, passes through the project folder.

    Folders are compared by file identity, so another spelling of a name changes nothing."""
    if project is None:
        return False
    root = os.stat(project)
    todo, seen = [Path(path), Path(os.path.realpath(path))], set()
    while todo:
        step = todo.pop()
        for part in {step, *step.parents} - seen:
            seen.add(part)
            try:
                if os.path.samestat(os.stat(part), root):
                    return True
                if part.is_symlink():
                    todo.append(part.parent / os.readlink(part))
            except OSError:
                continue  # nothing can be started through it either
    return False


def _path_folders() -> list[str]:
    """PATH without relative and empty entries, which mean the current folder."""
    entries = os.environ.get("PATH", os.defpath).split(os.pathsep)
    return [entry for entry in entries if os.path.isabs(entry)]


def program(name: str, project: Path | None = None) -> str:
    """The absolute path of a program that `project` cannot choose, or FileNotFoundError."""
    for folder in _path_folders():
        # With a folder in the name, which() looks there only, on Windows as well.
        found = shutil.which(os.path.join(folder, name))
        if found and not _leads_into(found, project):
            return found
    raise FileNotFoundError(f"{name} was not found in a PATH folder outside the project")


def program_env(project: Path | None = None) -> dict[str, str]:
    """The environment for such a program: its own lookups must not reach the project."""

    def is_safe(folder: str) -> bool:
        try:
            names = [e.name for e in os.scandir(folder) if e.is_symlink()]
        except OSError:
            return project is None  # what cannot be listed cannot be checked
        paths = [os.path.join(folder, name) for name in names if _LOOKED_UP.fullmatch(name)]
        return not any(_leads_into(path, project) for path in [folder, *paths])

    path = os.pathsep.join(filter(is_safe, _path_folders()))
    return {**os.environ, "PATH": path or os.devnull}  # an empty PATH means the current folder


def _recorded_ruff(site: Path) -> str | None:
    """The ruff script that matches the size and SHA-256 in ruff's install record."""
    name = "ruff" + (sysconfig.get_config_var("EXE") or "")
    for record in site.glob("ruff-*.dist-info/RECORD"):
        try:
            with record.open(encoding="utf-8", newline="") as lines:
                rows = [row for row in csv.reader(lines) if len(row) == 3]
        except (OSError, ValueError, csv.Error):
            continue
        for entry, digest, size in rows:
            folder = Path(entry).parent.name
            if Path(entry).name != name or folder not in {"bin", "Scripts"}:
                continue
            # pip install --target moves the script to <target>/bin, but not its entry.
            for script in (site / entry, site / folder / name):
                try:
                    if str(script.stat().st_size) != size:
                        continue
                    found = hashlib.sha256(script.read_bytes()).digest()
                except OSError:
                    continue
                if digest == "sha256=" + base64.urlsafe_b64encode(found).decode().rstrip("="):
                    return os.path.realpath(script)
    return None


@functools.cache
def bundled_ruff() -> str | None:
    """The absolute path of the ruff that was installed with mcpforge, or None.

    The install record next to mcpforge decides, not a folder. Without a matching record,
    as in some distribution packages, there is no telling whose ruff it is: then None.
    Nothing is imported and sys.path is not searched: PYTHONPATH can name the project."""
    site = Path(__file__).resolve().parent.parent
    own = [Path(sysconfig.get_path(kind)).resolve() for kind in ("purelib", "platlib")]
    # A source checkout has no record of its own, so there the running environment counts.
    if site in own or not any(site.glob("fastmcp_builder-*.dist-info")):
        return next(filter(None, map(_recorded_ruff, [site, *own])), None)
    return _recorded_ruff(site)


def is_sandbox_enabled() -> bool:
    """Return True if sandboxing is active (macOS + not disabled)."""
    return not _SANDBOX_DISABLED and sys.platform == "darwin"
