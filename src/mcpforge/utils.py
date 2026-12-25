"""Shared utilities for mcpforge."""

import json
import os
import re
import stat
from collections.abc import Iterable
from pathlib import Path
from typing import Any


def read_optional_json_object(path: Path, *, validate_mcp_servers: bool = False) -> dict[str, Any]:
    """Read a project config, allowing a missing file but reporting unusable content."""
    try:
        if path.exists() and not path.is_file():  # reading a pipe would wait forever
            raise ValueError("not a regular file")
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (ValueError, OSError, RecursionError) as exc:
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


def refuse_links(
    project: Path,
    names: Iterable[str] = ("server.py", "test_server.py", "server.py.bak", "test_server.py.bak"),
) -> None:
    """Stop if a file that mcpforge is about to use, or a folder on the way to it, is a link.

    A link, also a hard link, can lead to a file outside the project. The project folder
    itself may be one. The default names are the files of `update` and self-heal. This finds
    links that are there; it does not protect against a program that changes the folder at the
    same time, nor against the project's own code during `uv sync`, which already has all the
    user's rights.
    """
    for name in names:
        path = project
        *folders, _file = parts = Path(name).parts
        for depth, part in enumerate(parts, 1):
            path /= part
            if not os.path.lexists(path):
                break
            found = os.lstat(path)
            if depth <= len(folders):
                usable = stat.S_ISDIR(found.st_mode)
            else:
                usable = stat.S_ISREG(found.st_mode) and found.st_nlink == 1
            if not usable:
                raise ValueError(
                    f"{path} is a link or not a regular file. It can lead out of the project, "
                    "so mcpforge does not use it. Put a copy there or remove it."
                )
