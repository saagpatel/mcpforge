"""Shared utilities for mcpforge."""

import errno
import json
import os
import re
import secrets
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


def replace_file(path: Path, content: str | bytes) -> None:
    """Put a new file at `path`. A link there is replaced, whenever it appeared, not followed.

    Raises ValueError if that fails or if the file is write-protected. The old one stays then.
    """
    if isinstance(content, str):
        content = content.replace("\n", os.linesep).encode("utf-8")
    new = path.with_name(f".{path.name}-{secrets.token_hex(8)}")
    try:
        old = os.lstat(path).st_mode if os.path.lexists(path) else 0
        if stat.S_ISREG(old) and not os.access(path, os.W_OK):
            raise PermissionError(errno.EACCES, "it is write-protected")
        # O_EXCL: created here and written through its descriptor, so no link can redirect it.
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
        descriptor = os.open(new, flags, 0o666)
        try:
            with open(descriptor, "wb") as file:
                if stat.S_ISREG(old) and hasattr(os, "fchmod"):
                    os.fchmod(descriptor, old & 0o777)
                file.write(content)
            os.replace(new, path)
        except BaseException:
            new.unlink(missing_ok=True)
            raise
    except OSError as exc:
        raise ValueError(f"Cannot write {path}: {exc.strerror}") from exc
