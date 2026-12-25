"""A .env in the current folder must not steer mcpforge's own MCP server."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

PROBE = """
import json, os
import mcpforge.mcp_server
import fastmcp
settings = fastmcp.settings
print(json.dumps([settings.transport, settings.host, os.environ.get("FASTMCP_ENV_FILE")]))
"""


def _settings(folder: Path, **variables: str) -> list[str | None]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("FASTMCP_")}
    result = subprocess.run(
        [sys.executable, "-P", "-c", PROBE],
        cwd=folder,
        env={**env, **variables},
        capture_output=True,
        text=True,
        timeout=60,
        check=True,
    )
    return json.loads(result.stdout)


@pytest.fixture
def folder(tmp_path: Path) -> Path:
    (tmp_path / ".env").write_text("FASTMCP_TRANSPORT=http\nFASTMCP_HOST=0.0.0.0\n")
    return tmp_path


def test_env_file_in_the_current_folder_is_ignored(folder: Path) -> None:
    # The variable is gone again, so programs started from the server see no change.
    assert _settings(folder) == ["stdio", "127.0.0.1", None]


def test_an_empty_env_file_variable_does_not_bring_it_back(folder: Path) -> None:
    assert _settings(folder, FASTMCP_ENV_FILE="") == ["stdio", "127.0.0.1", os.devnull]


def test_real_variables_and_a_named_file_still_count(folder: Path) -> None:
    assert _settings(folder, FASTMCP_TRANSPORT="sse")[0] == "sse"
    assert _settings(folder, FASTMCP_ENV_FILE=".env") == ["http", "0.0.0.0", ".env"]
