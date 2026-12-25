"""Shared utilities for mcpforge."""

import json
import os
import re
import stat
from pathlib import Path
from typing import Any


def read_optional_json_object(path: Path, *, validate_mcp_servers: bool = False) -> dict[str, Any]:
    """Read a project config, allowing a missing file but reporting unusable content."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (ValueError, OSError) as exc:
        raise ValueError(f"Cannot read {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"Invalid {path}: expected a JSON object")
    if validate_mcp_servers and "mcpServers" in data and not isinstance(data["mcpServers"], dict):
        raise ValueError(f"Invalid {path}: expected 'mcpServers' to be a JSON object")
    return data


def strip_code_fences(text: str) -> str:
    """Remove markdown ``` fences from LLM response."""
    text = text.strip()
    text = re.sub(r"^```[a-zA-Z]*\s*\n?", "", text)
    text = re.sub(r"\n?```\s*$", "", text)
    return text.strip()


def _open_in_place(path: Path, access: int) -> int:
    """Open the regular file that is at `path` itself, never one that a link there leads to."""
    linked = (
        f"{path} is a link. mcpforge reads and writes real files only: put a copy there, "
        "or use the folder the file is really in."
    )
    if os.path.islink(path):
        raise ValueError(linked)
    flags = [getattr(os, name, 0) for name in ("O_NOFOLLOW", "O_NONBLOCK", "O_BINARY")]
    try:
        descriptor = os.open(path, access | sum(flags))
    except FileNotFoundError:
        raise
    except OSError as exc:
        reason = linked if os.path.islink(path) else f"Cannot open {path}: {exc.strerror}."
        raise ValueError(reason) from exc
    try:
        opened = os.fstat(descriptor)
        # Windows has no O_NOFOLLOW. So what is there now, links not followed, has to be
        # the file that was opened.
        if not os.path.lexists(path) or not os.path.samestat(os.lstat(path), opened):
            changed = f"{path} changed while it was opened."
            raise ValueError(linked if os.path.islink(path) else changed)
        if not stat.S_ISREG(opened.st_mode):
            raise ValueError(f"{path} is not a regular file.")
        if opened.st_nlink > 1:
            # A hard link: the same file, perhaps outside the project.
            raise ValueError(f"{path} is a file with a second name elsewhere. Put a copy there.")
    except BaseException:
        os.close(descriptor)
        raise
    return descriptor


def read_file(path: Path) -> bytes:
    """Read a regular file, never through a link."""
    with open(_open_in_place(path, os.O_RDONLY), "rb") as file:
        return file.read()


def check_backup(path: Path) -> None:
    """Refuse a backup file that could not be written later: a link, a folder, a protected one."""
    try:
        os.close(_open_in_place(path, os.O_WRONLY))
    except FileNotFoundError:
        pass
    except ValueError as exc:
        raise ValueError(f"{exc} It is a backup: remove it before the update.") from exc


def write_file(
    path: Path, content: str | bytes, *, new_mode: int = 0o600, owner_only: bool = False
) -> None:
    """Write a regular file in place, so that it keeps its owner, group and permissions.

    Never writes through a link. A file that is not there is created with `new_mode`.
    With `owner_only`, only its owner can read it before anything is written.
    """
    if isinstance(content, str):
        content = content.replace("\n", os.linesep).encode("utf-8")
    try:
        try:
            descriptor = _open_in_place(path, os.O_WRONLY)
        except FileNotFoundError:
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
            descriptor = os.open(path, flags, new_mode)
        with open(descriptor, "wb") as file:
            if owner_only and hasattr(os, "fchmod"):
                os.fchmod(descriptor, 0o600)
            file.truncate(0)
            file.write(content)
    except OSError as exc:
        raise ValueError(f"Cannot write {path}: {exc.strerror}") from exc
