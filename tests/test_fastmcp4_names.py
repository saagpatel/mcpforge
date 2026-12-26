"""The FastMCP 4 removed-name check refuses each stale name and passes a clean file."""

from __future__ import annotations

import os
import textwrap
from pathlib import Path

import pytest

from mcpforge.fastmcp4_names import check_project_files, check_removed_names
from mcpforge.validator import validate_server

CLEAN = textwrap.dedent(
    '''
    """A clean FastMCP 4 server."""

    from pathlib import Path

    import httpx
    from fastmcp import Client, FastMCP
    from fastmcp.server import create_proxy

    mcp = FastMCP("Clean")
    child = FastMCP("Child")
    mcp.mount(child, namespace="child")
    proxy = create_proxy(child)


    @mcp.tool
    async def fetch(url: str) -> str:
        """Fetch a page with the server's own httpx client."""
        try:
            async with httpx.AsyncClient() as http:
                return (await http.get(url)).text
        except httpx.HTTPError as exc:
            raise RuntimeError("upstream failed") from exc


    @mcp.tool
    async def confirm(ctx) -> bool:
        result = await ctx.elicit("Proceed?", response_type=bool)
        return bool(result)


    async def use_client() -> None:
        async with Client(Path("server.py")) as client:
            page = await client.list_tools()
            print(page.next_cursor)
        async with Client("https://example.com/mcp"):
            pass
    '''
)

# (source, name fragment the finding must carry, text the advice must carry)
STALE = [
    ("async def t(ctx):\n    return await ctx.sample('hi')\n", "ctx.sample", "own LLM"),
    ("async def t(ctx):\n    return await ctx.sample_step('hi')\n", "sample_step", "own LLM"),
    ("async def t(ctx):\n    return await ctx.list_roots()\n", "list_roots", "arguments"),
    ("mcp.import_server(sub)\n", "import_server", "mount(sub)"),
    ("mcp.mount(sub, prefix='x')\n", "prefix", "namespace="),
    ("mcp.mount(sub, as_proxy=True)\n", "as_proxy", "create_proxy"),
    ("from fastmcp import FastMCP\nproxy = FastMCP.as_proxy(sub)\n", "as_proxy", "create_proxy"),
    (
        "import httpx\nfrom fastmcp import FastMCP\n"
        "api = FastMCP.from_openapi(spec, client=httpx.AsyncClient())\n",
        "from_openapi(client=httpx",
        "httpx2",
    ),
    (
        "import httpx\nOAuth(httpx_client_factory=httpx.AsyncClient)\n",
        "httpx_client_factory",
        "httpx2",
    ),
    (
        "import httpx\n\nasync def t(client):\n    try:\n        await client.call_tool('x', {})\n"
        "    except httpx.HTTPError:\n        pass\n",
        "except httpx",
        "httpx2",
    ),
    (
        "import httpx\nauth = JWTVerifier(http_client=httpx.AsyncClient())\n",
        "http_client= with httpx",
        "httpx2",
    ),
    ("def f(page):\n    return page.nextCursor\n", ".nextCursor", "next_cursor"),
    (
        "def f(page):\n    return page.resourceTemplates\n",
        ".resourceTemplates",
        "resource_templates",
    ),
    (
        "def f(client):\n    return client.initialize_result.serverInfo\n",
        ".serverInfo",
        "server_info",
    ),
    ("from fastmcp import Client\nc = Client('server.py')\n", 'Client("server.py")', "Path("),
    (
        "async def t(ctx):\n    return await ctx.elicit('Proceed?')\n",
        "elicit",
        "response_type",
    ),
    (
        "async def t(ctx):\n    return await ctx.elicit('Proceed?', response_type=None)\n",
        "elicit",
        "response_type",
    ),
    ("from mcp import McpError\n", "McpError", "MCPError"),
    ("from fastmcp.server.proxy import FastMCPProxy\n", "fastmcp.server.proxy", "providers.proxy"),
    ("FastMCP('x', sampling_handler=h)\n", "sampling_handler", "removed"),
    (
        "class M:\n    async def on_initialize(self, ctx, call_next):\n        pass\n",
        "on_initialize",
        "auth",
    ),
    (
        "from fastmcp import Client\n\nasync def t(s):\n    async with Client(s) as session:\n"
        "        await session.ping()\n",
        "session.ping",
        "legacy",
    ),
    (
        "import fastmcp\n\nasync def t(s):\n    c = fastmcp.Client(s)\n    async with c:\n"
        "        await c.ping()\n",
        "c.ping",
        "legacy",
    ),
]


@pytest.mark.parametrize(("source", "name", "advice"), STALE)
def test_each_stale_name_is_refused_with_a_replacement(source: str, name: str, advice: str) -> None:
    findings = check_removed_names(source)

    assert findings, f"expected a finding for: {source!r}"
    text = " ".join(str(finding) for finding in findings)
    assert name in text
    assert advice in text
    assert all(finding.line >= 1 for finding in findings)


def test_clean_file_has_no_findings() -> None:
    assert check_removed_names(CLEAN) == []


def test_server_own_httpx_use_is_not_refused() -> None:
    """The generated server's own upstream calls may keep using httpx."""
    source = (
        "import httpx\n\nasync def t():\n    try:\n        async with httpx.AsyncClient() as c:\n"
        "            await c.get('https://example.com')\n"
        "    except httpx.HTTPError:\n        pass\n"
    )
    assert check_removed_names(source) == []


@pytest.mark.parametrize(
    "source",
    [
        "import redis\n\nclient = redis.Redis()\nclient.ping()\n",
        "import redis\n\ndef up():\n    client = redis.Redis()\n    return client.ping()\n",
        "from acme import Client\n\nc = Client('region-1')\n",
        "from fastmcp import Client\n\nasync def t(s):\n"
        "    async with Client(s, mode='legacy') as client:\n        await client.ping()\n",
        "from fastmcp import Client\nimport redis\n\nasync def t(s):\n"
        "    async with Client(s) as client:\n        await client.list_tools()\n\n"
        "def up(client):\n    return client.ping()\n",
        "import httpx\nfrom openai import AsyncOpenAI\n\n"
        "llm = AsyncOpenAI(http_client=httpx.AsyncClient())\n",
        "import httpx\n\ndef get(url):\n    try:\n        with httpx.Client() as http:\n"
        "            return http.get(url).text\n    except httpx.HTTPError:\n        return ''\n",
        "import httpx\n\nasync def t(client, url):\n    try:\n"
        "        await client.call_tool('x', {'page': httpx.get(url).text})\n"
        "    except httpx.HTTPError:\n        pass\n",
    ],
)
def test_other_clients_and_the_advised_fix_are_not_refused(source: str) -> None:
    assert check_removed_names(source) == []


def test_unparseable_source_is_left_to_the_syntax_check() -> None:
    assert check_removed_names("def broken(:\n") == []


def test_source_the_parser_cannot_read_is_no_crash() -> None:
    assert check_removed_names("x = " + "-" * 100_000 + "1\n") == []


@pytest.mark.parametrize(
    ("version", "refused"), [("3.4.17", False), ("4.2.11", True), ("10.0.0", True), (None, True)]
)
def test_names_are_right_in_a_project_that_has_fastmcp_3(
    tmp_path: Path, version: str | None, refused: bool
) -> None:
    (tmp_path / "server.py").write_text("mcp.import_server(sub)\n")
    packages = tmp_path / ".venv" / "lib" / "python3.12" / "site-packages"
    (packages / "fastmcp_slim-4.2.11.dist-info").mkdir(parents=True)
    if version:
        (packages / f"fastmcp-{version}.dist-info").mkdir()

    assert bool(check_project_files(tmp_path)) is refused


def test_only_the_projects_own_readable_files_are_scanned(tmp_path: Path) -> None:
    for folder in (".uv-cache", "_vendor", "tools"):
        (tmp_path / folder).mkdir()
        (tmp_path / folder / "a.py").write_text("mcp.import_server(sub)\n")
    (tmp_path / "folder.py").mkdir()
    (tmp_path / "gone.py").symlink_to(tmp_path / "missing")
    os.mkfifo(tmp_path / "pipe.py")

    assert [finding.path for finding in check_project_files(tmp_path)] == ["tools/a.py"]


def test_findings_name_the_file_and_line(tmp_path: Path) -> None:
    (tmp_path / "server.py").write_text("x = 1\nmcp.import_server(sub)\n")
    (tmp_path / ".venv").mkdir()
    (tmp_path / ".venv" / "skip.py").write_text("mcp.import_server(sub)\n")

    findings = check_project_files(tmp_path)

    assert [str(f) for f in findings] == [
        "REMOVED IN FASTMCP 4: import_server(...) at server.py:2. Use instead: "
        "mount(sub); it is a live composition, not a frozen copy, and it runs the "
        "child's lifespan and middleware"
    ]


async def test_validation_refuses_stale_names_and_says_what_to_use(tmp_path: Path) -> None:
    (tmp_path / "server.py").write_text(
        "from fastmcp import FastMCP\nmcp = FastMCP('x')\nmcp.mount(FastMCP('y'), prefix='y')\n"
    )

    result = await validate_server(tmp_path, skip_execution=True)

    assert not result.is_valid
    assert any("namespace=" in error for error in result.errors)


async def test_validation_accepts_a_clean_server(tmp_path: Path) -> None:
    (tmp_path / "server.py").write_text(CLEAN)

    result = await validate_server(tmp_path, skip_execution=True)

    assert not [e for e in result.errors if "REMOVED IN FASTMCP 4" in e]


def test_bundled_examples_use_no_removed_names() -> None:
    root = Path(__file__).resolve().parent.parent / "examples"
    findings = [
        str(finding)
        for example in sorted(root.iterdir())
        if example.is_dir() and not example.name.startswith("ts-")
        for finding in check_project_files(example)
    ]

    assert findings == []
