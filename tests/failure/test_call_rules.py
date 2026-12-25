"""call_operation keeps the rules under "What a call promises" in the docs.

Seeded random cases run on a fake clock, so thousands take seconds and every time is
exact. The operation logs what happens; `check` derives the only right outcome.
"""

import asyncio
import contextvars
import importlib.metadata
import json
import random
import time

import anyio
import pytest

from mcpforge.failure.runtime_py import call_operation
from mcpforge.security import check_security

KINDS = {
    "invalid": "malformed",
    "decode": "malformed",
    "encoding": "malformed",
    "own_timeout": "timeout",
    "error": "upstream_error",
}
DETAILS = {
    "malformed": "upstream returned malformed data",
    "timeout": "upstream timed out",
    "upstream_error": "upstream failed",
}
CONTRACT = {"retryable": True, "partial_result_allowed": True}


class Unwind(BaseException):
    """Control flow outside Exception."""


def fail(what):
    if what == "error":
        raise RuntimeError("private")
    if what == "decode":
        json.loads("{bad")
    if what == "encoding":
        json.loads(b'"\xff"')
    if what == "own_timeout":
        raise TimeoutError("private")
    if what == "own_cancel":
        raise asyncio.CancelledError
    if what == "unwind":
        raise Unwind


def make_case(rng, **fixed):
    def pause(scale=300):
        # "block" holds the event loop, so that no timer can run in the meantime.
        # "ignore" swallows a cancellation and goes on.
        mode = rng.choice(["wait", "wait", "wait", "block", "ignore"])
        return [mode, rng.random() * rng.choice([1, scale])]

    case = {
        "shape": rng.choice(["iterator", "iterator", "generator", "value"]),
        "timeout": rng.choice([None, rng.uniform(1, 800), rng.uniform(1, 800)]),
        "partial": rng.random() < 0.6,
        "factory": pause(),
        "steps": [pause() for _ in range(rng.randint(1, 5))],
        "last": rng.choice(["end", "end", "end", "hang", "own_cancel", "unwind", *KINDS]),
        "cleanup": pause(),
        "closes": rng.choice(["ok", "ok", "hang", "unwind", *KINDS]),
        "cancels": sorted(rng.uniform(0, 1500) for _ in range(rng.choice([0, 0, 1, 2]))),
    } | fixed
    if case["closes"] == "invalid":
        case["closes"] = "ok"
    # Only the caller ends a cleanup that hangs, or a step that ignored the deadline.
    hangs = (case["last"], case["closes"]).count("hang")
    case["cancels"] = [*case["cancels"], *[9_000, 9_500][:hangs]]
    return case


def check(case, log):
    # The loop may fire a timer up to its clock resolution early.
    deadline = float("inf") if case["timeout"] is None else case["timeout"] - 1e-5
    # Nothing decided by the deadline means a timeout.
    kind, items, open_ = "timeout", 0, True
    for name, at in log["events"]:
        if name == "read":
            assert at < deadline, "an item was requested after the deadline"
        elif name.startswith("closed:") and kind is None:
            kind = KINDS.get(name.removeprefix("closed:"))
        elif open_ and name in ("item", "end", *KINDS):
            if at >= deadline:
                open_ = False
            elif name == "item":
                items += 1
                if case["shape"] == "value":
                    kind, open_ = None, False
            else:
                kind, open_ = KINDS.get(name), False
    names = [name for name, _ in log["events"]]
    if log["cancelled"] is not None:
        assert all(at <= log["cancelled"] for name, at in log["events"] if name == "read")
    own_cancel = [at for name, at in log["events"] if name == "own_cancel"]
    if "unwind" in names or "closed:unwind" in names:
        # A cancellation that arrives later, while closing, replaces it.
        assert log["outcome"] == "unwind" or (log["cancelled"] and log["outcome"] == "cancelled")
    elif log["cancelled"] is not None or (own_cancel and own_cancel[0] < deadline):
        assert log["outcome"] == "cancelled"
    elif own_cancel and log["outcome"] == "cancelled":
        pass  # Raised by blocking code after the deadline, before the timer could run.
    elif kind is None:
        assert log["outcome"] == {"status": "complete", "failure": None, "items": items}
    else:
        partial = case["partial"] and items > 0
        assert log["outcome"] == {
            "status": "incomplete" if partial else "failed",
            "failure": {
                "kind": kind,
                "retryable": kind != "malformed",
                "partial_result": partial,
                "detail": DETAILS[kind],
            },
            "items": items if partial else 0,
        }
    if all(mode == "wait" for mode, _ in [case["factory"], *case["steps"]]):
        reading_ended = [at for name, at in log["events"] if name == "closing"]
        assert min([log["returned"], *reading_ended]) <= deadline + 1e-4, "ran past the deadline"
    # Every stream is closed once, before the call returns, and only the caller's
    # cancellation interrupts that.
    assert names.count("closing") == names.count("acquired")
    ends = [name for name in names if name.startswith(("closed", "interrupted"))]
    assert len(ends) == names.count("closing")
    assert "interrupted" not in ends or log["cancelled"] is not None
    assert log["events_after_return"] == 0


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


async def run_case(case):
    loop = asyncio.get_running_loop()
    loop.now = 0.0
    log = {"events": [], "cancelled": None}

    def note(name):
        log["events"].append((name, loop.now * 1000))

    async def pause(delay):
        mode, ms = delay
        if mode == "block":
            loop.now += ms / 1000
            return
        try:
            await asyncio.sleep(ms / 1000)
        except asyncio.CancelledError:
            if mode != "ignore":
                raise

    async def last_step():
        if case["last"] == "hang":
            await asyncio.Event().wait()
        if case["last"] == "own_cancel":
            note("own_cancel")
        fail(case["last"])

    async def generator():
        for index, delay in enumerate(case["steps"], 1):
            await pause(delay)
            if index < len(case["steps"]):
                yield {"value": index}
        await last_step()
        if case["last"] == "invalid":
            yield "invalid"

    class Stream:
        def __init__(self):
            note("acquired")
            self.source = generator()
            self.step = 0

        def __aiter__(self):
            return self

        async def read(self):
            if case["shape"] == "generator":
                return await anext(self.source)
            self.step += 1
            await pause(case["steps"][self.step - 1])
            if self.step < len(case["steps"]):
                return {"value": self.step}
            await last_step()
            if case["last"] == "invalid":
                return "invalid"
            raise StopAsyncIteration

        async def __anext__(self):
            note("read")
            try:
                item = await self.read()
            except StopAsyncIteration:
                note("end")
                raise
            except asyncio.CancelledError:
                raise
            except BaseException:
                note(case["last"])
                raise
            note("item" if item != "invalid" else "invalid")
            return item

        async def aclose(self):
            note("closing")
            try:
                await self.source.aclose()
                await pause(case["cleanup"])
                if case["closes"] == "hang":
                    await asyncio.Event().wait()
            except asyncio.CancelledError:
                note("interrupted")
                raise
            note(f"closed:{case['closes']}")
            fail(case["closes"])

    async def operation():
        await pause(case["factory"])
        if case["shape"] != "value":
            return Stream()
        note("invalid" if case["last"] == "invalid" else "item")
        if case["last"] not in ("end", "hang", "invalid"):
            log["events"].pop()
            note(case["last"])
            fail(case["last"])
        return "invalid" if case["last"] == "invalid" else {"value": 1}

    contract = {"retryable": True, "partial_result_allowed": case["partial"]}
    timeout = None if case["timeout"] is None else case["timeout"] / 1000
    task = asyncio.create_task(call_operation(operation, contract, timeout, {"type": "object"}))

    def cancel():
        if task.cancel() and log["cancelled"] is None:
            log["cancelled"] = loop.now * 1000

    handles = [loop.call_later(at / 1000, cancel) for at in case["cancels"]]
    await asyncio.wait({task})
    log["returned"] = loop.now * 1000
    for handle in handles:
        handle.cancel()
    if task.cancelled():
        log["outcome"] = "cancelled"
    elif isinstance(task.exception(), Unwind):
        log["outcome"] = "unwind"
    else:
        log["outcome"] = task.result() | {"items": len(task.result()["items"])}
    count = len(log["events"])
    await asyncio.sleep(10)
    log["events_after_return"] = len(log["events"]) - count
    assert asyncio.all_tasks() == {asyncio.current_task()}
    return log


def check_all(cases):
    loop = ClockLoop()
    try:
        for case in cases:
            log = loop.run_until_complete(run_case(case))
            try:
                check(case, log)
            except AssertionError as error:
                pytest.fail(f"{error}\ncase: {json.dumps(case)}\nlog: {json.dumps(log)}")
    finally:
        loop.close()


def test_random_calls_keep_the_rules():
    rng = random.Random(20261225)
    check_all(make_case(rng) for _ in range(2000))


def test_blocked_factory_on_the_real_clock_reads_nothing_and_closes_once():
    reads = closed = 0

    class Stream:
        def __aiter__(self):
            return self

        async def __anext__(self):
            nonlocal reads
            reads += 1
            return {"value": 1}

        async def aclose(self):
            nonlocal closed
            closed += 1

    async def operation():
        time.sleep(0.03)
        return Stream()

    result = asyncio.run(call_operation(operation, CONTRACT, 0.005))
    assert (result["failure"]["kind"], reads, closed) == ("timeout", 0, 1)


@pytest.mark.parametrize("timeout_s", [0.05, None])
def test_always_ready_stream_on_the_real_clock_stops(timeout_s):
    produced = 0

    async def ready():
        nonlocal produced
        while produced < 20_000_000:
            produced += 1
            yield produced

    async def call():
        task = asyncio.create_task(call_operation(ready(), CONTRACT, timeout_s))
        if timeout_s is None:
            await asyncio.sleep(0)
            task.cancel()
        await asyncio.wait({task})
        return "cancelled" if task.cancelled() else task.result()["failure"]["kind"]

    assert asyncio.run(call()) == ("timeout" if timeout_s else "cancelled")
    assert 0 < produced < 20_000_000


def test_operation_runs_in_the_callers_task_and_context():
    seen = contextvars.ContextVar("seen", default=None)

    async def operation():
        seen.set(asyncio.current_task())
        await asyncio.sleep(60)

    async def call():
        with pytest.raises(TimeoutError):
            async with asyncio.timeout(0.01):
                await call_operation(operation, CONTRACT, 30)
        assert seen.get() is asyncio.current_task()
        assert asyncio.current_task().cancelling() == 0

    asyncio.run(call())


def _cancel_in_scope(operation):
    """Cancel the way MCP cancels a request; return whether the scope took it."""

    async def request():
        with anyio.CancelScope() as scope:
            asyncio.get_running_loop().call_later(0.01, scope.cancel)
            await call_operation(operation, CONTRACT, 30)
        return scope.cancelled_caught

    return asyncio.run(request())


@pytest.mark.parametrize("shield", [False, True])
@pytest.mark.parametrize("closed_by", ["generator", "runtime"])
def test_client_cancellation_cuts_off_cleanup_without_a_shield(shield, closed_by):
    steps = []

    async def cleanup():
        with anyio.CancelScope(shield=shield):
            steps.append("sent")
            await asyncio.sleep(0.02)
            steps.append("confirmed")

    async def generator():
        try:
            yield {"value": 1}
            await asyncio.sleep(60)
        finally:
            await cleanup()

    class Stream:
        def __aiter__(self):
            return self

        async def __anext__(self):
            await asyncio.sleep(60)

        async def aclose(self):
            await cleanup()

    assert _cancel_in_scope(generator() if closed_by == "generator" else Stream())
    assert steps == (["sent", "confirmed"] if shield else ["sent"])


@pytest.mark.parametrize("instead", ["raise", "return", "yield"])
def test_scope_gets_its_own_cancellation_back(instead):
    """Also when the operation raises or returns something else instead."""

    async def value():
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            if instead == "raise":
                raise RuntimeError("cleanup failed") from None
            return {"value": 1}

    async def stream():
        while True:
            yield await value()

    assert _cancel_in_scope(stream() if instead == "yield" else value)


def test_generated_servers_have_anyio_and_may_import_it_and_the_runtime():
    assert any(name.startswith("anyio") for name in importlib.metadata.requires("mcp"))
    assert check_security("import anyio\nfrom failure_runtime import call_operation\n") == []
