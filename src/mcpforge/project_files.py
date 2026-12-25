"""The one way to write files into a generated project."""

import os
import secrets
import stat
import unicodedata
from collections.abc import Iterable, Mapping
from pathlib import Path


def name_key(path: str | Path) -> str:
    """Return a key that is equal for names a file system may treat as one file."""
    return unicodedata.normalize("NFC", unicodedata.normalize("NFC", str(path)).casefold())


def confined_path(rel_path: str, output_dir: Path) -> Path:
    """Resolve a destination, links included, and require it to stay in output_dir."""
    root = output_dir.resolve()
    try:
        dest = (root / rel_path).resolve()
    except (OSError, RuntimeError) as exc:
        raise ValueError(f"Unsafe path rejected (cannot be resolved): {rel_path!r}") from exc
    if not dest.is_relative_to(root):
        raise ValueError(
            f"Unsafe path rejected (escapes output directory): {rel_path!r}. "
            "If it is a link, run the command on the real folder it points to."
        )
    return dest


def check_project_files(names: Iterable[str], output_dir: Path) -> dict[str, Path]:
    """Return each file's real destination, or refuse the whole set.

    Refused are destinations outside output_dir, two files that would share one
    destination (through a link, or because their names differ only in case), and
    anything in the way that is not a writable regular file.
    """
    root = output_dir.resolve()
    destinations: dict[str, Path] = {}
    owners: dict[str, str] = {}
    for name in names:
        dest = confined_path(name, root)
        other = owners.setdefault(name_key(dest), name)
        if other != name:
            raise ValueError(f"Files {other!r} and {name!r} have the same destination")
        if dest == root or dest.is_symlink() or (dest.exists() and not dest.is_file()):
            raise ValueError(f"Destination is not a regular file: {name!r}")
        if dest.exists() and not os.access(dest, os.W_OK):
            raise PermissionError(f"File is not writable: {dest}")
        destinations[name] = dest
    for name, dest in destinations.items():
        for parent in dest.relative_to(root).parents:
            if name_key(root / parent) in owners or (
                (root / parent).exists() and not (root / parent).is_dir()
            ):
                raise ValueError(f"A folder of {name!r} is a file: {str(parent)!r}")
    return destinations


def write_project_files(files: Mapping[str, str | bytes], output_dir: Path) -> Path:
    """Write files into output_dir, replacing existing ones, after checking them all.

    Every file is first written next to its destination and then renamed over it.
    A failure before the renames leaves the old files as they were, and a file
    that is hard-linked from elsewhere keeps its old content there. Existing files
    keep their mode.
    """
    contents = {
        name: text if isinstance(text, bytes) else text.encode("utf-8")
        for name, text in files.items()
    }
    root = output_dir.resolve()
    destinations = check_project_files(contents, root)
    root.mkdir(parents=True, exist_ok=True)
    staged: list[tuple[Path, Path]] = []
    try:
        for name, dest in destinations.items():
            dest.parent.mkdir(parents=True, exist_ok=True)
            temporary = dest.with_name(f".mcpforge-{secrets.token_hex(8)}.tmp")
            with temporary.open("xb") as handle:
                staged.append((temporary, dest))
                handle.write(contents[name])
            if dest.exists():
                temporary.chmod(stat.S_IMODE(dest.stat().st_mode))
        for temporary, dest in staged:
            temporary.replace(dest)
    finally:
        for temporary, _dest in staged:
            temporary.unlink(missing_ok=True)
    return output_dir
