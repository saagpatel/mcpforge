"""Project-level metadata and public-doc smoke tests."""

from __future__ import annotations

import json
import os
import re
import tomllib
from pathlib import Path

from fastmcp import Client

import mcpforge
from mcpforge.mcp_server import mcp


def test_readme_uses_current_mcpaudit_package_and_registry_boundary() -> None:
    readme = Path("README.md").read_text(encoding="utf-8")

    audit_lines = [
        line.strip()
        for line in readme.splitlines()
        if line.strip().startswith("uvx --from mcp-audits mcp-audit")
    ]
    assert audit_lines[0] == "uvx --from mcp-audits mcp-audit check --config ./config.json"
    assert "--connect-all" in audit_lines[1]
    assert "cd weather-server" in readme
    assert "mcp-audit scan" not in readme
    assert "mcp.json" not in readme
    assert "servers listed by URL must already be running" in readme
    assert "mcp-permission-audit" not in readme
    assert "server.json" in readme
    assert "io.github.saagpatel/mcpforge" in readme
    assert "not as proof that generated servers are safe" in readme


def test_registry_metadata_matches_package_version() -> None:
    project = tomllib.loads(Path("pyproject.toml").read_text(encoding="utf-8"))["project"]
    metadata = json.loads(Path("server.json").read_text(encoding="utf-8"))

    assert metadata["name"] == "io.github.saagpatel/mcpforge"
    assert metadata["version"] == project["version"]
    assert metadata["packages"] == [
        {
            "registryType": "pypi",
            "registryBaseUrl": "https://pypi.org",
            "identifier": project["name"],
            "version": project["version"],
            "runtimeHint": "uvx",
            "transport": {"type": "stdio"},
        }
    ]


def test_release_version_agrees_everywhere() -> None:
    """pyproject, __init__, both server.json fields, README and changelog name one version."""
    version = tomllib.loads(Path("pyproject.toml").read_text(encoding="utf-8"))["project"][
        "version"
    ]
    metadata = json.loads(Path("server.json").read_text(encoding="utf-8"))
    readme = Path("README.md").read_text(encoding="utf-8")
    changelog = Path("CHANGELOG.md").read_text(encoding="utf-8")

    assert mcpforge.__version__ == version
    assert metadata["version"] == version
    assert [package["version"] for package in metadata["packages"]] == [version]
    assert f"The current package version is {version}," in readme
    # The publish workflow runs this on the tag, and there the section needs its date.
    waiting = "" if os.environ.get("GITHUB_REF_TYPE") == "tag" else "|Unreleased"
    dated = rf"^## \[{re.escape(version)}\] - (?:\d{{4}}-\d{{2}}-\d{{2}}{waiting})$"
    assert re.search(dated, changelog, re.M)
    assert (
        f"[{version}]: https://github.com/saagpatel/mcpforge/releases/tag/v{version}" in changelog
    )


def test_ruff_ships_with_the_package() -> None:
    """The validator runs `python -m ruff`, so a plain install must include it."""
    project = tomllib.loads(Path("pyproject.toml").read_text(encoding="utf-8"))["project"]

    assert any(dep.startswith("ruff") for dep in project["dependencies"])


async def test_runtime_version_matches_package_version() -> None:
    project = tomllib.loads(Path("pyproject.toml").read_text(encoding="utf-8"))["project"]

    assert mcpforge.__version__ == project["version"]

    async with Client(mcp) as client:
        assert client.server_info.version == mcpforge.__version__


async def test_readme_tool_inventory_matches_registration():
    readme = Path("README.md").read_text(encoding="utf-8")
    section = readme.split("## Use as an MCP server\n", 1)[1].split("\n## ", 1)[0]
    rows = {}
    for line in section.splitlines():
        if line.startswith("| `"):
            columns = [column.strip() for column in line.strip("|").split("|")]
            rows[columns[0].strip("`")] = columns
    async with Client(mcp) as client:
        tools = await client.list_tools()
    assert set(rows) == {tool.name for tool in tools}
    for tool in tools:
        assert set(re.findall(r"`([a-z_]+)`", rows[tool.name][-1])) == set(
            tool.input_schema["properties"]
        ), tool.name
    assert "uv sync" in rows["validate"][2] and "npm install" in rows["validate"][2]
    assert "Vitest" in rows["validate"][1] and "pytest" in rows["validate"][1]
    assert "temporary" in rows["doctor"][2]
    generate, update = rows["generate"][2], rows["update"][2]
    for effects in (generate, update):
        assert "installs dependencies" in effects and "executes generated code" in effects
    assert "dry_run" in generate and "no_execute" in generate
    assert "after replacement" in update
