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


# `uv sync` reads these and quotes them in its errors.
_UV_FILES = ("pyproject.toml", "uv.lock", "uv.toml")
_UPDATE_FILES = ("server.py", "test_server.py", "server.py.bak", "test_server.py.bak", *_UV_FILES)


def refuse_linked_environment(folder: Path) -> None:
    """Stop at an environment that is not a real folder: `uv sync` removes packages from it.

    A link, or a `.venv` file that names another folder, leads it elsewhere. An absolute
    UV_PROJECT_ENVIRONMENT is the way to name a shared environment on purpose.
    """
    setting = os.environ.get("UV_PROJECT_ENVIRONMENT") or ".venv"
    if os.path.isabs(setting):
        return
    path = folder
    for part in Path(setting).parts:
        path /= part
        if not os.path.lexists(path):
            return
        if path.is_symlink() or os.path.isjunction(path) or not path.is_dir():
            raise ValueError(
                f"{path} is a link or not a folder, so `uv sync` could change an environment "
                "elsewhere. Remove it, or name a shared one with an absolute "
                "UV_PROJECT_ENVIRONMENT."
            )
    # Packages and programs are removed from these folders in it.
    for inner in "bin Scripts [Ll]ib [Ll]ib/py* lib/py*/site-packages Lib/site-packages".split():
        for found in path.glob(inner):
            if found.is_symlink() or os.path.isjunction(found):
                raise ValueError(
                    f"{found} is a link, so `uv sync` could change an environment elsewhere. "
                    f"Remove {path}; `uv sync` makes a new one."
                )


def refuse_links_above(project: Path) -> None:
    """The same checks for the uv files and environment of projects above this folder."""
    for above in project.resolve().parents:
        if os.path.lexists(above / "uv.toml"):  # uv reads it without a project beside it
            refuse_links(above, ("uv.toml",))
        if os.path.lexists(above / "pyproject.toml"):
            refuse_links(above, _UV_FILES)
            refuse_linked_environment(above)


def refuse_links(project: Path, names: Iterable[str] | None = None) -> None:
    """Stop if a file that mcpforge is about to use, or a folder on the way to it, is a link.

    A link, also a hard link, can lead to a file outside the project. The project folder
    itself may be one. The default names are the files of `update` and self-heal. This finds
    links that are there; it does not protect against a program that changes the folder at the
    same time, nor against the project's own code during `uv sync`, which already has all the
    user's rights. Without names it also checks the projects above this folder, because `uv sync`
    reads the one it finds there, such as the root of a workspace.
    """
    if names is None:
        refuse_links_above(project)
        refuse_linked_environment(project)
        names = _UPDATE_FILES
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
