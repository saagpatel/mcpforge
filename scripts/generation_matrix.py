#!/usr/bin/env python3
"""Generation matrix: one fresh server per kind, each run through the real pipeline.

Kinds: single file, multi file, from an OpenAPI spec, each auth profile, each
middleware profile. For every kind the runner drives `mcpforge generate` itself
(plan, write, uv sync, static checks, the server's own tests) and records the
kind, how many tests ran and how many passed, and the FastMCP version installed.

Modes
-----
replay (default)
    Answers come from recorded fixtures through the existing replay client. No
    network and no key. This proves the pipeline, the validator and the recorded
    servers on the installed FastMCP. It does NOT test prompts, because no model
    writes anything.
live (needs --live)
    A real model writes each server. This spends money. It refuses to start
    without --live and without ANTHROPIC_API_KEY, prints the plan first, and
    stops by itself at MAX_LIVE_GENERATIONS generations (one generation is one
    kind run) or MAX_LIVE_CALLS model calls, whichever comes first.
estimate
    Prints the number of calls and a rough cost from measured prompt sizes. It
    makes no call.

Usage
-----
    python scripts/generation_matrix.py                       # replay, 4 at a time
    python scripts/generation_matrix.py --table-out table.md  # also write the table
    python scripts/generation_matrix.py --estimate
    python scripts/generation_matrix.py --live                # spends money
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
from dataclasses import asdict, dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FIXTURES = Path(__file__).resolve().parent / "matrix" / "fixtures"
SPEC = ROOT / "tests" / "fixtures" / "openapi-auth-tickets.json"

# Hard ceilings for live mode. They cannot be raised from the command line.
MAX_LIVE_GENERATIONS = 20
MAX_LIVE_CALLS = 60
MAX_PARALLEL = 4

TODO_DESCRIPTION = (
    "A server that manages TODO items. "
    "Users can create todos with a title and optional description, "
    "list all todos (with optional completion filter), "
    "get a single todo by ID, update a todo's title or completion status, "
    "and delete todos."
)


@dataclass(frozen=True)
class Kind:
    id: str
    label: str
    description: str
    multi_file: bool = False
    openapi: bool = False
    auth_profile: str = "none"
    middleware: tuple[str, ...] = ()


KINDS: tuple[Kind, ...] = (
    Kind("single-file", "single file", TODO_DESCRIPTION),
    Kind("multi-file", "multi file", TODO_DESCRIPTION, multi_file=True),
    Kind("openapi", "from an OpenAPI spec", "", openapi=True),
    Kind("auth-api-key", "auth profile api-key", TODO_DESCRIPTION, auth_profile="api-key"),
    Kind("auth-jwt", "auth profile jwt", TODO_DESCRIPTION, auth_profile="jwt"),
    Kind(
        "middleware-logging",
        "middleware profile logging",
        TODO_DESCRIPTION,
        middleware=("logging",),
    ),
    Kind(
        "middleware-timing",
        "middleware profile timing",
        TODO_DESCRIPTION,
        middleware=("timing",),
    ),
    Kind(
        "middleware-rate-limit",
        "middleware profile rate-limit",
        TODO_DESCRIPTION,
        middleware=("rate-limit",),
    ),
)
KIND_BY_ID = {kind.id: kind for kind in KINDS}


@dataclass
class Row:
    kind: str
    label: str
    mode: str
    status: str = "NOT RUN"
    tests_run: int = 0
    tests_failed: int = 0
    fastmcp: str = ""
    model_calls: int = 0
    detail: str = ""
    errors: list[str] = field(default_factory=list)

    @property
    def tests_passed(self) -> int:
        return max(self.tests_run - self.tests_failed, 0)

    @property
    def ok(self) -> bool:
        return self.status == "PASS"


class LiveBudgetExceeded(RuntimeError):
    """The live run reached its call ceiling."""


class CountingClient:
    """Wrap a client and count every model call; stop at the ceiling."""

    def __init__(self, inner: object, limit: int) -> None:
        self._inner = inner
        self._limit = limit
        self.calls = 0

    def _count(self) -> None:
        if self.calls >= self._limit:
            raise LiveBudgetExceeded(f"model call ceiling of {self._limit} reached")
        self.calls += 1

    async def generate(self, *args, **kwargs):
        self._count()
        return await self._inner.generate(*args, **kwargs)  # type: ignore[attr-defined]

    async def generate_json(self, *args, **kwargs):
        self._count()
        return await self._inner.generate_json(*args, **kwargs)  # type: ignore[attr-defined]

    async def generate_stream(self, *args, **kwargs):
        self._count()
        async for chunk in self._inner.generate_stream(*args, **kwargs):  # type: ignore[attr-defined]
            yield chunk


EXAMPLES = ROOT / "examples"
# The recorded answers build on the committed todo and OpenAPI examples. Profile kinds
# swap only the server header (imports, auth, middleware) held in fixtures/<kind>/.
TODO_HEADER = 'from fastmcp import FastMCP\n\nmcp = FastMCP("Todo Manager")'
TODO_TEST_HEADER = (
    "import pytest\nimport server\nfrom fastmcp import Client\nfrom server import mcp"
)


def recorded(kind: Kind) -> tuple[str, str | None]:
    """Return the recorded server answer and, where a model writes them, the tests.

    A multi-file answer is the JSON text of its files. OpenAPI tests are deterministic,
    so that kind has no recorded tests.
    """
    folder = FIXTURES / kind.id
    todo_server = (EXAMPLES / "todo-server" / "server.py").read_text()
    todo_test = (EXAMPLES / "todo-server" / "test_server.py").read_text()
    if kind.openapi:
        return (EXAMPLES / "v03-authenticated-openapi-server" / "server.py").read_text(), None
    if kind.multi_file:
        tests = (
            todo_test.replace("import server\n", "from tools import todos\n")
            .replace("server._todos.clear()", "todos._todos.clear()")
            .replace("server._next_id = 1", "todos._next_id = 1")
            .replace("server._todos", "todos._todos")
        )
        return (folder / "files.json").read_text(), tests
    header = folder / "header.txt"
    server = todo_server
    if header.exists():
        assert TODO_HEADER in todo_server
        server = todo_server.replace(TODO_HEADER, header.read_text().rstrip("\n"))
    tests = todo_test
    test_header = folder / "test_header.txt"
    if test_header.exists():
        assert TODO_TEST_HEADER in todo_test
        tests = todo_test.replace(TODO_TEST_HEADER, test_header.read_text().rstrip("\n"))
    return server, tests


def _plan(kind: Kind):
    from mcpforge.models import ServerPlan
    from mcpforge.openapi import load_spec, parse_openapi

    if kind.openapi:
        return parse_openapi(load_spec(SPEC))
    return ServerPlan.model_validate_json((FIXTURES / "_shared" / "plan.json").read_text())


def _replay_client(kind: Kind):
    from mcpforge.replay_client import ReplayClient

    server, tests = recorded(kind)
    return ReplayClient(_plan(kind), [server] if tests is None else [server, tests])


def _installed_fastmcp(output: Path) -> str:
    python = output / ".venv" / "bin" / "python"
    if not python.exists():
        return ""
    probe = subprocess.run(
        [str(python), "-c", "import importlib.metadata as m; print(m.version('fastmcp'))"],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    return probe.stdout.strip()


async def run_kind(kind: Kind, mode: str, output: Path, live_calls: int) -> Row:
    """Generate one kind into `output` and report. Runs in its own process."""
    from mcpforge import cli

    row = Row(kind=kind.id, label=kind.label, mode=mode)
    captured: dict[str, object] = {}
    counting: CountingClient | None = None

    if mode == "replay":
        client = _replay_client(kind)
        cli._create_cli_client = lambda provider, model: client  # type: ignore[assignment]
    else:
        original = cli._create_cli_client

        def make_counted(provider: str, model: str):
            nonlocal counting
            counting = CountingClient(original(provider, model), live_calls)
            return counting

        cli._create_cli_client = make_counted  # type: ignore[assignment]

    def capture(plan, result, output_path, heal_attempted) -> None:
        captured["result"] = result

    cli._display_results = capture  # type: ignore[assignment]

    sink = io.StringIO()
    try:
        with contextlib.redirect_stdout(sink):
            await cli._run_generate(
                kind.description,
                str(output),
                cli.DEFAULT_MODEL,
                "anthropic" if mode == "live" else "demo",
                "streamable-http",
                False,
                True,
                True,
                openapi_path=str(SPEC) if kind.openapi else None,
                multi_file=kind.multi_file,
                auth_profile=kind.auth_profile,
                middleware_profiles=kind.middleware,
            )
    except SystemExit:
        pass  # a failed validation exits 1; the captured result says why
    except LiveBudgetExceeded as exc:
        row.status = "STOPPED"
        row.detail = str(exc)
    except Exception as exc:  # noqa: BLE001 - report any failure as a row, not a crash
        row.status = "ERROR"
        row.detail = f"{type(exc).__name__}: {exc}"

    if counting is not None:
        row.model_calls = counting.calls
    result = captured.get("result")
    if result is not None:
        row.tests_run = int(getattr(result, "tests_run", 0))
        row.tests_failed = int(getattr(result, "tests_failed", 0))
        row.errors = list(getattr(result, "errors", []))[:5]
        valid = bool(getattr(result, "is_valid", False))
        tests_ok = row.tests_run > 0 and row.tests_failed == 0
        row.status = "PASS" if valid and tests_ok else "FAIL"
    elif row.status == "NOT RUN":
        row.status = "ERROR"
        row.detail = row.detail or "validation never ran"
    row.fastmcp = _installed_fastmcp(output)
    return row


def render_table(rows: list[Row]) -> str:
    lines = [
        "| Kind | Mode | Status | Tests run | Tests passed | FastMCP | Model calls |",
        "|---|---|---|---|---|---|---|",
    ]
    for row in rows:
        lines.append(
            f"| {row.label} | {row.mode} | {row.status} | {row.tests_run} | "
            f"{row.tests_passed} | {row.fastmcp or '-'} | {row.model_calls} |"
        )
    total_run = sum(row.tests_run for row in rows)
    total_passed = sum(row.tests_passed for row in rows)
    passed_kinds = sum(row.ok for row in rows)
    lines.append("")
    lines.append(
        f"{passed_kinds} of {len(rows)} kinds pass; {total_passed} of {total_run} tests passed."
    )
    return "\n".join(lines)


def _spawn(kind: Kind, mode: str, output: Path, live_calls: int) -> asyncio.Future:
    command = [
        sys.executable,
        str(Path(__file__).resolve()),
        "--run-one",
        kind.id,
        "--mode",
        mode,
        "--output",
        str(output),
        "--live-calls",
        str(live_calls),
    ]

    async def runner() -> Row:
        process = await asyncio.create_subprocess_exec(
            *command,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=ROOT,
        )
        out, err = await process.communicate()
        for line in reversed(out.decode(errors="replace").splitlines()):
            if line.startswith("MATRIX_ROW "):
                return Row(**json.loads(line[len("MATRIX_ROW ") :]))
        return Row(
            kind=kind.id,
            label=kind.label,
            mode=mode,
            status="ERROR",
            detail=(err.decode(errors="replace")[-300:] or "no result from child process"),
        )

    return asyncio.ensure_future(runner())


async def run_matrix(mode: str, work: Path, parallel: int, kinds: tuple[Kind, ...]) -> list[Row]:
    semaphore = asyncio.Semaphore(parallel)
    rows: dict[str, Row] = {}
    calls_used = 0
    runs_started = 0

    async def one(kind: Kind) -> None:
        nonlocal calls_used, runs_started
        async with semaphore:
            if mode == "live":
                if runs_started >= MAX_LIVE_GENERATIONS or calls_used >= MAX_LIVE_CALLS:
                    rows[kind.id] = Row(kind.id, kind.label, mode, "STOPPED", detail="ceiling")
                    return
                runs_started += 1
            row = await _spawn(kind, mode, work / kind.id, max(MAX_LIVE_CALLS - calls_used, 0))
            calls_used += row.model_calls
            rows[kind.id] = row

    await asyncio.gather(*(one(kind) for kind in kinds))
    return [rows[kind.id] for kind in kinds]


# USD per million tokens (input, output), from the official pricing page read on
# 2026-12-24 (https://platform.claude.com/docs/en/about-claude/pricing). Prices change:
# recheck before a live run. A model missing here prints "price unknown".
PRICES = {"claude-sonnet-4-6": (3.0, 15.0)}
CHARS_PER_TOKEN = 3.5  # code and JSON; a deliberately cautious figure
MAX_OUTPUT_TOKENS = 16384  # the generator's own max_tokens per call


def _tokens(text: str) -> int:
    return round(len(text) / CHARS_PER_TOKEN)


def estimate() -> str:
    """Count live calls and a rough cost from measured prompt and fixture sizes."""
    from mcpforge.api_client import DEFAULT_MODEL
    from mcpforge.profiles import apply_generation_profiles
    from mcpforge.prompts import load_prompt

    system = {
        name: load_prompt(name)
        for name in ("planner", "generator", "generator_multi", "test_gen", "self_heal")
    }
    rows = []
    total_in = total_out = calls = 0
    heal_in = heal_out = 0
    for kind in KINDS:
        plan = apply_generation_profiles(
            _plan(kind), auth_profile=kind.auth_profile, middleware_profiles=kind.middleware
        )
        plan_json = plan.model_dump_json(indent=2)
        server_text, tests_text = recorded(kind)
        calls_here = []
        if not kind.openapi:
            planner_user = (
                f"Description:\n<user_input>\n{kind.description}\n</user_input>\nTransport: x"
            )
            calls_here.append(
                (_tokens(system["planner"] + planner_user), _tokens(plan.model_dump_json()))
            )
        generator = system["generator_multi" if kind.multi_file else "generator"]
        calls_here.append((_tokens(generator + plan_json), _tokens(server_text)))
        if not kind.openapi:
            tests_user = json.dumps({"plan": json.loads(plan_json), "server_code": server_text})
            calls_here.append((_tokens(system["test_gen"] + tests_user), _tokens(tests_text)))
        kind_in = sum(c[0] for c in calls_here)
        kind_out = sum(c[1] for c in calls_here)
        rows.append((kind, len(calls_here), kind_in, kind_out))
        calls += len(calls_here)
        total_in += kind_in
        total_out += kind_out
        # One self-heal rewrite: the server and its errors in, a full server out.
        heal_in += _tokens(system["self_heal"] + server_text) + 400
        heal_out += _tokens(server_text)

    lines = [f"Default model: {DEFAULT_MODEL}", ""]
    lines.append("Per kind (calls, input tokens, output tokens), measured from the real prompts")
    lines.append("and the recorded fixtures at 3.5 characters per token:")
    for kind, count, kin, kout in rows:
        lines.append(f"  {kind.id:24} {count} calls  in {kin:6}  out {kout:6}")
    lines.append("")
    lines.append(f"Calls with no retries: {calls}")
    lines.append(f"Hard ceilings: {MAX_LIVE_GENERATIONS} generations, {MAX_LIVE_CALLS} model calls")
    price = PRICES.get(DEFAULT_MODEL)
    if price is None:
        lines.append("Price unknown for this model; add it to PRICES from the official page.")
        return "\n".join(lines)
    in_price, out_price = price

    def cost(tokens_in: int, tokens_out: int) -> float:
        return tokens_in / 1e6 * in_price + tokens_out / 1e6 * out_price

    expected = cost(total_in, total_out)
    worst = cost(total_in + heal_in, total_out + heal_out)
    cap = cost(MAX_LIVE_CALLS * max(total_in // calls, 1), MAX_LIVE_CALLS * MAX_OUTPUT_TOKENS)
    lines.append(f"Price: ${in_price}/MTok input, ${out_price}/MTok output")
    lines.append(f"Expected cost, one pass over all kinds: about ${expected:.2f}")
    lines.append(f"With one self-heal per kind: about ${worst:.2f}")
    lines.append(f"Absolute ceiling (60 calls at the full output limit): about ${cap:.2f}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawTextHelpFormatter
    )
    parser.add_argument("--mode", choices=["replay", "live"], default="replay")
    parser.add_argument("--live", action="store_true", help="allow real model calls (spends money)")
    parser.add_argument(
        "--estimate", action="store_true", help="print call count and size; no calls"
    )
    parser.add_argument("--kind", action="append", help="run only these kinds (repeatable)")
    parser.add_argument("--parallel", type=int, default=MAX_PARALLEL)
    parser.add_argument("--table-out", type=Path)
    parser.add_argument("--keep", action="store_true", help="keep the generated servers")
    parser.add_argument("--run-one", help=argparse.SUPPRESS)
    parser.add_argument("--output", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--live-calls", type=int, default=MAX_LIVE_CALLS, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)

    if args.run_one:
        row = asyncio.run(
            run_kind(KIND_BY_ID[args.run_one], args.mode, args.output, args.live_calls)
        )
        print("MATRIX_ROW " + json.dumps(asdict(row)))
        return 0

    if args.estimate:
        print(estimate())
        return 0

    mode = args.mode
    if args.live:
        mode = "live"
    if mode == "live":
        if not args.live:
            print("Refusing to start: live mode spends money and needs --live.", file=sys.stderr)
            return 2
        if not os.environ.get("ANTHROPIC_API_KEY"):
            print("Refusing to start: ANTHROPIC_API_KEY is not set.", file=sys.stderr)
            return 2
        print(estimate())
        print(f"\nStarting live run: at most {MAX_LIVE_GENERATIONS} generations.\n")

    kinds = tuple(KIND_BY_ID[name] for name in args.kind) if args.kind else KINDS
    parallel = 1 if mode == "live" else max(1, min(args.parallel, MAX_PARALLEL))
    work = Path(tempfile.mkdtemp(prefix="mcpforge-matrix-"))
    try:
        rows = asyncio.run(run_matrix(mode, work, parallel, kinds))
    finally:
        if not args.keep:
            shutil.rmtree(work, ignore_errors=True)
    table = render_table(rows)
    print(table)
    for row in rows:
        if not row.ok:
            print(f"\n{row.kind}: {row.status} {row.detail}")
            for error in row.errors:
                print(f"  {error}")
    if args.table_out:
        args.table_out.write_text(table + "\n")
    return 0 if all(row.ok for row in rows) else 1


if __name__ == "__main__":
    raise SystemExit(main())
