"""Shared utilities for mcpforge."""

import json
import os
import re
import tempfile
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


def folder_id(folder: Path) -> tuple[int, int] | None:
    """Identify a folder, to notice later that something else has taken its place."""
    return (os.stat(folder).st_dev, os.stat(folder).st_ino) if folder.is_dir() else None


def replace_text(path: Path, text: str, project: tuple[int, int] | None) -> None:
    """Put a new file in the folder that folder_id() identified, never writing through a link."""
    if project is None or folder_id(path.parent) != project:
        raise ValueError(f"{path.parent} is no longer the same folder; not writing {path.name}")
    with tempfile.TemporaryDirectory(dir=path.parent, prefix=".mcpforge-") as temporary:
        new = Path(temporary, path.name)
        new.write_text(text, encoding="utf-8")
        if path.is_file() and not path.is_symlink():
            new.chmod(path.stat().st_mode & 0o777)
        os.replace(new, path)
