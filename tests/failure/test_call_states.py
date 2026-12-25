"""Both runtimes follow the state table in docs/FAILURE-SEMANTICS.md.

Seeded random cases run on a fake clock, so thousands take seconds and every time is
exact. The operation logs when things happen; `check` derives the only right result.
"""

import asyncio
import gc
import json
import random
import shutil
import subprocess
import weakref
from pathlib import Path

import pytest

from mcpforge.failure import runtime_py

ROOT = Path(__file__).parents[2]
BUDGET = 1000
KINDS = {
    "invalid": "malformed",
    "decode": "malformed",
    "own_timeout": "timeout",
    "error": "upstream_error",
}
DETAILS = {
    "malformed": "upstream returned malformed data",
    "timeout": "upstream timed out",
    "upstream_error": "upstream failed",
}


def make_case(rng, **fixed):
    def pause(scale):
        # "block" holds the event loop, so that no timer can run in the meantime.
        return [rng.choice(["wait", "wait", "block"]), rng.random() * rng.choice([1, scale])]

    timeout = rng.choice([None, rng.uniform(1, 2000), rng.uniform(1, 2000)])
    cancels = [rng.uniform(0, 3000) for _ in range(rng.choice([0, 0, 0, 1, 2]))]
    case = {
        "shape": rng.choice(["stream", "stream", "stream", "scalar"]),
        "timeout": timeout,
        "partial": rng.random() < 0.6,
        "factory": pause(rng.choice([10, 3000])),
        "steps": [pause(1000) for _ in range(rng.randint(1, 5))],
        "last": rng.choice(["end", "end", "hang", *KINDS]),
        "cleanup": pause(rng.choice([100, 2500])),
        "closes": rng.choice(["ok", "ok", "hang", "error", "decode", "own_timeout"]),
        "cancels": cancels,
    } | fixed
    if case["shape"] == "scalar" and case["last"] == "hang":
        case["last"] = "end"
    if case["timeout"] is None and not case["cancels"] and "hang" in (case["last"], case["closes"]):
        case["timeout"] = 500.5
    return case


def check(case, log):
    """Compare one log with the rules of the table."""
    deadline = float("inf") if case["timeout"] is None else case["timeout"]
    kind, accepted, decided = "timeout", 0, deadline
    for name, at in log["events"]:
        failure = KINDS.get(name.removeprefix("closed:"))
        if at >= deadline:
            break
        if failure:
            kind, decided = failure, at
            break
        accepted += name == "item"
        if name == "closed:ok" or (case["shape"] == "scalar" and name == "item"):
            kind, decided = None, at
            break
    closed = [at for name, at in log["events"] if name.startswith("closed")]
    # A hanging cleanup is let go only after the call has returned.
    late = case["closes"] == "hang" or bool(closed) and closed[0] > log["returned"]
    outcome = log["outcome"]
    if log["cancelled"] is not None:
        assert outcome == "cancelled"
        decided = min(decided, log["cancelled"])
    elif kind is None:
        assert (outcome["status"], outcome["failure"]) == ("complete", None)
        assert outcome["items"] == accepted
    else:
        partial = case["partial"] and accepted > 0
        assert outcome["status"] == ("incomplete" if partial else "failed")
        assert outcome["failure"]["kind"] == kind
        assert outcome["failure"]["retryable"] is (kind != "malformed")
        detail = outcome["failure"]["detail"]
        assert detail.removesuffix("; cleanup_timed_out") == DETAILS[kind]
        if closed:
            assert detail.endswith("; cleanup_timed_out") is late
        assert outcome["items"] == (accepted if partial else 0)
    # Released after at most a grace and a budget, plus the time the loop was held.
    held = sum(ms for mode, ms in [case["factory"], *case["steps"], case["cleanup"]])
    assert log["returned"] <= decided + 2 * BUDGET + held + 1
    assert not log["interrupted"], "cleanup was interrupted"
    assert log["kept"] == 0, "a released call keeps items alive"
    acquired = [name for name, _ in log["events"] if name == "closing"]
    assert len(closed) == len(acquired) <= 1, "cleanup did not run to its end once"


class ClockLoop(asyncio.SelectorEventLoop):
    """Jumps to the next timer instead of sleeping."""

    now = 0.0

    def __init__(self):
        super().__init__()
        select = self._selector.select

        def jump(timeout):
            assert timeout is not None, "nothing left that could wake the loop"
            self.now += timeout
            return select(0)

        self._selector.select = jump

    def time(self):
        return self.now


class Item(dict):
    """A dict that can be weakly referenced."""


async def run_case(case, call=runtime_py.call_operation):
    loop = asyncio.get_running_loop()
    loop.now = 0.0
    log = {"events": [], "cancelled": None, "interrupted": False, "kept": 0}
    refs, gate = [], asyncio.Event()

    def note(name):
        log["events"].append((name, loop.now * 1000))

    def deliver(name):
        note(name)
        if name == "invalid":
            return name
        item = Item(value=len(refs))
        refs.append(weakref.ref(item))
        return item

    async def pause(delay):
        mode, ms = delay
        if mode == "block":
            loop.now += ms / 1000
        else:
            await asyncio.sleep(ms / 1000)

    def fail(what):
        if what == "error":
            raise RuntimeError("private")
        if what == "decode":
            json.loads("{bad")
        if what == "own_timeout":
            raise TimeoutError("private")

    class Stream:
        step = 0

        def __aiter__(self):
            return self

        async def __anext__(self):
            self.step += 1
            await pause(case["steps"][self.step - 1])
            if self.step < len(case["steps"]):
                return deliver("item")
            if case["last"] == "hang":
                await asyncio.Event().wait()
            if case["last"] == "invalid":
                return deliver("invalid")
            note(case["last"])
            fail(case["last"])
            raise StopAsyncIteration

        async def aclose(self):
            note("closing")
            try:
                await pause(case["cleanup"])
                if case["closes"] == "hang":
                    await gate.wait()
            except asyncio.CancelledError:
                log["interrupted"] = True
                raise
            note(f"closed:{case['closes']}")
            fail(case["closes"])

    async def operation():
        await pause(case["factory"])
        if case["shape"] == "stream":
            return Stream()
        if case["last"] in ("end", "invalid"):
            return deliver("item" if case["last"] == "end" else "invalid")
        note(case["last"])
        fail(case["last"])

    contract = {"retryable": True, "partial_result_allowed": case["partial"]}
    timeout = None if case["timeout"] is None else case["timeout"] / 1000
    task = asyncio.create_task(call(operation, contract, timeout, {"type": "object"}))

    def cancel():
        if task.cancel() and log["cancelled"] is None:
            log["cancelled"] = loop.now * 1000

    handles = [loop.call_later(at / 1000, cancel) for at in case["cancels"]]
    await asyncio.wait({task})
    log["returned"] = loop.now * 1000
    for handle in handles:
        handle.cancel()
    # Only count the items, so that nothing here keeps them alive.
    log["outcome"] = (
        "cancelled" if task.cancelled() else {**task.result(), "items": len(task.result()["items"])}
    )
    task = None
    if runtime_py._LATE_CLEANUPS:
        gc.collect()
        log["kept"] = sum(ref() is not None for ref in refs)
    gate.set()
    await asyncio.sleep(10)
    assert not runtime_py._LATE_CLEANUPS
    assert asyncio.all_tasks() == {asyncio.current_task()}
    return log


def run_python(cases):
    errors = []
    loop = ClockLoop()
    loop.set_exception_handler(lambda _loop, context: errors.append(context))
    gc.collect()
    gc.freeze()
    try:
        logs = [loop.run_until_complete(run_case(case)) for case in cases]
    finally:
        gc.unfreeze()
        loop.close()
    assert errors == []
    return logs


def run_typescript(cases):
    node = shutil.which("node")
    assert node is not None, "Node.js 22.6+ is required for this check"
    runner = ROOT / "tests/failure/call_states.ts"
    runtime = ROOT / "src/mcpforge/failure/runtime_ts.ts"
    completed = subprocess.run(
        [node, "--expose-gc", str(runner), runtime.as_uri()],
        input=json.dumps(cases),
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    result = json.loads(completed.stdout)
    assert result["errors"] == []
    return result["logs"]


def check_all(cases, run):
    logs = run(cases)
    assert len(logs) == len(cases)
    for case, log in zip(cases, logs, strict=True):
        try:
            check(case, log)
        except (AssertionError, KeyError, TypeError) as error:
            pytest.fail(f"{error}\ncase: {json.dumps(case)}\nlog: {json.dumps(log)}")


@pytest.mark.parametrize("run", [run_python, run_typescript])
def test_random_calls_follow_the_state_table(run):
    rng = random.Random(20261225)
    check_all([make_case(rng) for _ in range(1500)], run)


@pytest.mark.parametrize("run", [run_python, run_typescript])
def test_every_failure_with_every_cleanup(run):
    rng = random.Random(1)
    check_all(
        [
            make_case(
                rng,
                shape="stream",
                timeout=timeout,
                factory=["wait", 1],
                steps=[["wait", 1], [mode, 30]],
                last=last,
                cleanup=[mode, 40],
                closes=closes,
                cancels=cancels,
            )
            for timeout in (None, 20, 50, 5000)
            for mode in ("wait", "block")
            for last in ("end", "hang", *KINDS)
            for closes in ("ok", "hang", "error", "decode", "own_timeout")
            for cancels in ([], [10], [45], [45, 46])
        ],
        run,
    )
