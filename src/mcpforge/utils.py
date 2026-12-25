"""Shared utilities for mcpforge."""

import json
import os
import re
import stat
from pathlib import Path
from typing import Any


def read_optional_json_object(path: Path, *, validate_mcp_servers: bool = False) -> dict[str, Any]:
    """Read a project config, allowing a missing file but reporting unusable content."""
    if path.exists() and not path.is_file():  # reading a pipe would wait forever
        raise ValueError(f"Invalid {path}: not a regular file")
    try:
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


def refuse_links(project: Path) -> None:
    """Stop if a file that `update` or self-heal is about to use is a link.

    A link, also a hard link, can lead to a file outside the project. This finds links that are
    there; it does not protect against a program that changes the folder at the same time, nor
    against the project's own code during `uv sync`, which already has all the user's rights.
    """
    for name in ("server.py", "test_server.py", "server.py.bak", "test_server.py.bak"):
        path = project / name
        if os.path.lexists(path):
            found = os.lstat(path)
            if not stat.S_ISREG(found.st_mode) or found.st_nlink > 1:
                raise ValueError(
                    f"{path} is a link or not a regular file. It can lead out of the project, "
                    "so mcpforge does not use it. Put a copy there or remove it."
                )
