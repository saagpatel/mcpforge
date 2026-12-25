"""The generation matrix runner: coverage of every profile, live-mode guards, call ceiling."""

from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
from pathlib import Path

import pytest

from mcpforge.profiles import AUTH_PROFILE_ENV_VARS, MIDDLEWARE_PROFILE_ENV_VARS

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "generation_matrix.py"


def _load():
    spec = importlib.util.spec_from_file_location("generation_matrix", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules["generation_matrix"] = module
    spec.loader.exec_module(module)
    return module


matrix = _load()


def _run(*args: str, drop_key: bool = True) -> subprocess.CompletedProcess[str]:
    env = {k: v for k, v in os.environ.items() if not (drop_key and k == "ANTHROPIC_API_KEY")}
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        capture_output=True,
        text=True,
        timeout=120,
        env=env,
        check=False,
    )


def test_every_auth_and_middleware_profile_has_a_kind() -> None:
    auth = {kind.auth_profile for kind in matrix.KINDS} - {"none"}
    middleware = {name for kind in matrix.KINDS for name in kind.middleware}

    assert auth == set(AUTH_PROFILE_ENV_VARS)
    assert middleware == set(MIDDLEWARE_PROFILE_ENV_VARS)
    assert any(kind.multi_file for kind in matrix.KINDS)
    assert any(kind.openapi for kind in matrix.KINDS)
    assert any(not kind.multi_file and not kind.openapi for kind in matrix.KINDS)


def test_every_kind_has_recorded_answers() -> None:
    for kind in matrix.KINDS:
        server, tests = matrix.recorded(kind)
        assert "FastMCP" in server or "files" in server or kind.multi_file, kind.id
        assert (tests is None) == kind.openapi, kind.id
        assert matrix._plan(kind).tools, kind.id


def test_profile_kinds_really_differ_from_the_plain_server() -> None:
    plain, _ = matrix.recorded(matrix.KIND_BY_ID["single-file"])
    for kind_id, marker in [
        ("auth-api-key", "MCPFORGE_SERVER_API_KEY"),
        ("auth-jwt", "JWTVerifier"),
        ("middleware-logging", "LoggingMiddleware"),
        ("middleware-timing", "TimingMiddleware"),
        ("middleware-rate-limit", "RateLimitingMiddleware"),
    ]:
        server, _ = matrix.recorded(matrix.KIND_BY_ID[kind_id])
        assert marker in server and server != plain, kind_id


def test_live_ceilings_cannot_exceed_the_budget() -> None:
    assert matrix.MAX_LIVE_GENERATIONS <= 20
    assert matrix.MAX_LIVE_CALLS <= 60
    assert matrix.MAX_PARALLEL <= 4


def test_live_mode_refuses_without_the_flag() -> None:
    result = _run("--mode", "live")

    assert result.returncode == 2
    assert "needs --live" in result.stderr


def test_live_flag_refuses_without_a_key() -> None:
    result = _run("--live")

    assert result.returncode == 2
    assert "ANTHROPIC_API_KEY" in result.stderr


async def test_counting_client_stops_at_its_limit() -> None:
    class Inner:
        async def generate(self, *args, **kwargs):
            return "ok"

    client = matrix.CountingClient(Inner(), 2)
    assert await client.generate() == "ok"
    assert await client.generate() == "ok"
    with pytest.raises(matrix.LiveBudgetExceeded):
        await client.generate()
    assert client.calls == 2


def test_estimate_makes_no_call_and_counts_calls() -> None:
    result = _run("--estimate")

    assert result.returncode == 0
    assert "Calls with no retries" in result.stdout


def test_table_lists_kind_tests_run_and_passed() -> None:
    rows = [
        matrix.Row("single-file", "single file", "replay", "PASS", 11, 0, "4.2.11"),
        matrix.Row("openapi", "from an OpenAPI spec", "replay", "FAIL", 4, 1, "4.2.11"),
    ]

    table = matrix.render_table(rows)

    assert "| single file | replay | PASS | 11 | 11 | 4.2.11 | 0 |" in table
    assert "| from an OpenAPI spec | replay | FAIL | 4 | 3 | 4.2.11 | 0 |" in table
    assert "1 of 2 kinds pass; 14 of 15 tests passed." in table


def test_replay_runs_one_kind_end_to_end() -> None:
    result = _run("--kind", "single-file")

    assert result.returncode == 0, result.stdout + result.stderr
    assert "| single file | replay | PASS | 11 | 11 |" in result.stdout
