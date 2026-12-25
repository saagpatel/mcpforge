"""Install each example in a fresh venv and exercise real stdio JSON-RPC."""

import json
import os
import subprocess
import sys
import tomllib
from contextlib import asynccontextmanager
from pathlib import Path

import anyio
import pytest

from mcpforge.pagination.examples_gen import COMMITTED_EXAMPLE_PATTERNS

pytestmark = pytest.mark.examples_install
EXAMPLES_DIR = Path(__file__).parents[2] / "examples" / "pagination"


def run_uv(*arguments):
    return subprocess.run(
        ["uv", *map(str, arguments)], capture_output=True, text=True, timeout=120, check=False
    )


@pytest.fixture(params=COMMITTED_EXAMPLE_PATTERNS)
def installed_example(request, tmp_path):
    example = EXAMPLES_DIR / f"{request.param}-server"
    environment = tmp_path / "venv"
    created = run_uv("venv", "--python", sys.executable, environment)
    assert created.returncode == 0, created.stderr
    python = environment / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    # Match the locked runtime versions instead of resolving newer releases.
    lock = tomllib.loads((Path(__file__).parents[2] / "uv.lock").read_text())
    constraints = tmp_path / "constraints.txt"
    locked: dict[str, list[str]] = {}
    for package in lock["package"]:
        if "registry" in package["source"]:
            locked.setdefault(package["name"], []).append(package["version"])
    # A package locked at several versions (one per Python or platform marker) has no
    # single pin, so leave it to the resolver.
    constraints.write_text(
        "\n".join(
            f"{name}=={versions[0]}" for name, versions in locked.items() if len(versions) == 1
        )
        + "\n"
    )
    arguments = ["pip", "install", "--constraint", constraints, "--python", python, example]
    installed = run_uv(*arguments, "--offline")
    if installed.returncode:
        # A fresh cache can lack resolver metadata even when locked wheels exist.
        installed = run_uv(*arguments)
    assert installed.returncode == 0, installed.stderr
    package = f"pagination_{request.param}"
    probe = subprocess.run(
        [
            str(python),
            "-I",
            "-c",
            "import importlib.util; "
            "assert importlib.util.find_spec('mcpforge') is None; "
            f"import {package}.server as s; print(s.__file__)",
        ],
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert probe.returncode == 0, probe.stderr
    assert str(environment) in probe.stdout
    suffix = ".exe" if os.name == "nt" else ""
    executable = python.parent / f"pagination-{request.param.replace('_', '-')}-server{suffix}"
    return executable, package, python, tmp_path


class WireError(Exception):
    """A JSON-RPC error response."""

    def __init__(self, error):
        super().__init__(error["message"])
        self.error = error


class RawSession:
    """Speak line-delimited JSON-RPC to a stdio server and record every response.

    Raw envelopes keep the check independent of any client library's result models.
    """

    def __init__(self, process, responses):
        self.process = process
        self.responses = responses
        self._next_id = 0

    async def request(self, method, params):
        self._next_id += 1
        message = {"jsonrpc": "2.0", "id": self._next_id, "method": method, "params": params}
        await self.process.stdin.send((json.dumps(message) + "\n").encode())
        with anyio.fail_after(20):
            while True:
                line = await self._readline()
                response = json.loads(line)
                if response.get("id") == self._next_id:
                    break
        self.responses.append(response)
        if "error" in response:
            raise WireError(response["error"])
        return response["result"]

    async def notify(self, method):
        message = {"jsonrpc": "2.0", "method": method}
        await self.process.stdin.send((json.dumps(message) + "\n").encode())

    async def _readline(self):
        buffer = getattr(self, "_buffer", b"")
        while b"\n" not in buffer:
            buffer += await self.process.stdout.receive()
        line, _, self._buffer = buffer.partition(b"\n")
        return line

    async def call_tool(self, name, arguments):
        return await self.request("tools/call", {"name": name, "arguments": arguments})

    async def list_resources(self, cursor=None):
        return await self.request(
            "resources/list", {"cursor": cursor} if cursor is not None else {}
        )

    async def read_resource(self, uri):
        return await self.request("resources/read", {"uri": uri})


@asynccontextmanager
async def recorded_session(command, args, cwd):
    """Start the server over stdio, run the handshake and record raw responses."""
    responses = []
    async with await anyio.open_process([str(command), *args], cwd=cwd) as process:
        session = RawSession(process, responses)
        try:
            await session.request(
                "initialize",
                {
                    "protocolVersion": "2025-11-25",
                    "capabilities": {},
                    "clientInfo": {"name": "pagination-test", "version": "0"},
                },
            )
            await session.notify("notifications/initialized")
            yield session, responses
        finally:
            process.terminate()


def tamper(cursor):
    body, signature = cursor.split(".")
    return body + "." + ("A" if signature[0] != "A" else "B") + signature[1:]


def tool_response(responses):
    return next(
        response["result"]
        for response in reversed(responses)
        if "content" in response.get("result", {})
    )


async def assert_invalid(session, responses, *, method, cursor):
    with pytest.raises(WireError) as raised:
        if method == "resources/list":
            await session.list_resources(cursor=cursor)
        else:
            await session.call_tool("list_records", {"cursor": cursor})
    assert raised.value.error["code"] == -32602
    assert responses[-1]["error"]["code"] == -32602
    assert "result" not in responses[-1]


async def test_installed_stdio_pagination_and_invalid_cursors(installed_example):
    executable, package, _, directory = installed_example
    dataset = json.loads(
        (EXAMPLES_DIR / f"{package.removeprefix('pagination_')}-server")
        .joinpath("src", package, "dataset.json")
        .read_text()
    )
    async with recorded_session(executable, [], directory) as (session, responses):
        items = []
        cursor = None
        tool_cursor = None
        for _ in range(len(dataset["items"]) + 1):
            result = await session.call_tool("list_records", {"cursor": cursor})
            wire = tool_response(responses)
            assert wire.get("isError", False) is False
            assert "structuredContent" in wire, wire
            page = wire["structuredContent"]
            assert json.loads(result["content"][0]["text"]) == page
            assert page["outcome"] == {"status": "complete", "failure": None}
            assert len(page["items"]) <= dataset["page_size"]
            items.extend(page["items"])
            if "nextCursor" not in page:
                break
            cursor = page["nextCursor"]
            tool_cursor = tool_cursor or cursor
        else:
            pytest.fail("tool pagination never terminated")
        assert items == dataset["items"]
        assert len({item["id"] for item in items}) == len(items)

        # Replaying a consumed tool continuation is a failed page_shifted outcome.
        replay = await session.call_tool("list_records", {"cursor": tool_cursor})
        wire = tool_response(responses)
        assert replay["isError"]
        assert wire["isError"] is True
        assert wire["structuredContent"]["items"] == []
        assert wire["structuredContent"]["outcome"]["status"] == "failed"
        assert wire["structuredContent"]["outcome"]["failure"]["kind"] == "page_shifted"

        uris = []
        cursor = None
        resource_cursor = None
        for _ in range(len(dataset["items"]) + 1):
            await session.list_resources(cursor=cursor)
            page = responses[-1]["result"]
            assert len(page["resources"]) <= dataset["page_size"]
            uris.extend(resource["uri"] for resource in page["resources"])
            if "nextCursor" not in page:
                break
            cursor = page["nextCursor"]
            resource_cursor = resource_cursor or cursor
        else:
            pytest.fail("resource pagination never terminated")
        assert len(uris) == len(set(uris)) == len(items)
        assert set(uris) == {f"record://records/{item['id']}" for item in items}
        for uri in uris:
            result = await session.read_resource(uri)
            assert json.loads(result["contents"][0]["text"]) in items

        assert tool_cursor and resource_cursor
        for method, valid, other in (
            ("tools/call", tool_cursor, resource_cursor),
            ("resources/list", resource_cursor, tool_cursor),
        ):
            for invalid in (tamper(valid), "", "not-a-cursor", other):
                await assert_invalid(session, responses, method=method, cursor=invalid)

    # A fresh process key invalidates cursors issued by the prior process.
    async with recorded_session(executable, [], directory) as (session, responses):
        await assert_invalid(session, responses, method="tools/call", cursor=tool_cursor)
        await assert_invalid(session, responses, method="resources/list", cursor=resource_cursor)


async def test_installed_failed_and_incomplete_tool_signalling(installed_example):
    _, package, python, directory = installed_example
    script = f"""
import {package}.server as s
from {package}._vendor.pagination import traverse
from {package}._vendor.pagination.harness import MutatingUpstream

s.SOURCE = MutatingUpstream([{{'id': 1, 'order': 1}}, {{'id': 1, 'order': 2}}])
foreign_source = MutatingUpstream(s.DATASET['items'])
foreign_adapter = foreign_source.adapter(s.PATTERN, s.PAGE_SIZE, codec=s.TOOL_CODEC)
open('foreign.cursor', 'w').write(foreign_adapter.encode_state({{}}))

@s.mcp.tool
def partial_records():
    source = MutatingUpstream(s.DATASET['items'])
    result = traverse(source.adapter(s.PATTERN, s.PAGE_SIZE), s.CONTRACT, 1)
    return s.page_result({{'items': result.items, 'outcome': result.outcome.model_dump()}})

s.main()
"""
    async with recorded_session(python, ["-I", "-c", script], directory) as (session, responses):
        failed = await session.call_tool("list_records", {})
        assert failed["isError"]
        wire = tool_response(responses)
        assert wire["isError"] is True
        envelope = wire["structuredContent"]
        assert envelope["items"] == []
        assert envelope["outcome"]["status"] == "failed"
        assert envelope["outcome"]["failure"]["kind"] == "page_shifted"

        await assert_invalid(
            session,
            responses,
            method="tools/call",
            cursor=(directory / "foreign.cursor").read_text(),
        )

        incomplete = await session.call_tool("partial_records", {})
        assert not incomplete.get("isError", False)
        wire = tool_response(responses)
        assert wire.get("isError", False) is False
        envelope = wire["structuredContent"]
        assert envelope["items"]
        assert envelope["outcome"]["status"] == "incomplete"
        assert envelope["outcome"]["failure"]["partial_result"] is True
