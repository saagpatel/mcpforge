"""Shared utilities for mcpforge."""

import json
import os
import re
import stat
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


def replace_text(path: Path, text: str) -> None:
    """Put a new file at `path`. A link there is replaced, whenever it appeared, not followed."""
    with tempfile.TemporaryDirectory(dir=path.parent, prefix=".mcpforge-") as temporary:
        new = Path(temporary, path.name)
        new.write_text(text, encoding="utf-8")
        mode = os.lstat(path).st_mode if os.path.lexists(path) else 0
        if stat.S_ISREG(mode):
            new.chmod(mode & 0o777)
        os.replace(new, path)
