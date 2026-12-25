"""call_operation keeps the rules under "What a call promises" in the docs.

Seeded random cases run on a fake clock, so thousands take seconds and every time is
exact. The operation logs what happens; `check` derives the only right outcome.
"""

import asyncio
import contextvars
import importlib.metadata
import json
import math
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
    "asyncio group": "upstream_error",
    "anyio group": "upstream_error",
}
DETAILS = {
    "malformed": "upstream returned malformed data",
    "timeout": "upstream timed out",
    "upstream_error": "upstream failed",
}
CONTRACT = {"retryable": True, "partial_result_allowed": True}
SCHEMA = {"type": "object"}


class Unwind(BaseException):
    """Control flow outside Exception."""


async def group_with_a_failing_child(kind, seconds):
    async def child():
        await asyncio.sleep(seconds)
        raise OSError("private")

    if kind == "asyncio group":
        async with asyncio.TaskGroup() as group:
            group.create_task(child())
    else:
        async with anyio.create_task_group() as group:
            group.start_soon(child)


async def fail(what):
    if what in ("asyncio group", "anyio group"):
        await group_with_a_failing_child(what, 0)
    if what == "error":
        raise RuntimeError("private")
    if what == "decode":
        json.loads("{bad")
    if what == "encoding":
        json.loads(b'"\xff"')
    if what == "own_timeout":
        raise TimeoutError("private")
    if what == "own_cancel":
        future = asyncio.get_running_loop().create_future()
        future.cancel()
        await future
    if what == "unwind":
        raise Unwind


def make_case(rng, **fixed):
    def pause(scale=300):
        # "block" holds the event loop, so that no timer can run in the meantime.
        # "ignore" swallows a cancellation and goes on. The groups wait for a child that
        # fails, and handle that; on Python 3.12 this can leave Task.cancelling() raised.
        mode = rng.choice(["wait", "wait", "block", "ignore", "asyncio group", "anyio group"])
        return [mode, rng.random() * rng.choice([1, scale])]

    case = {
        "shape": rng.choice(["iterator", "iterator", "generator", "value"]),
        # What the generator has open around its yields.
        "inside": rng.choice([None, "scope", "asyncio group", "anyio group"]),
        "timeout": rng.choice([None, rng.uniform(1, 800), rng.uniform(1, 800)]),
        "partial": rng.random() < 0.6,
        "factory": pause(),
        "steps": [pause() for _ in range(rng.randint(1, 5))],
        "last": rng.choice(["end", "end", "end", "hang", "own_cancel", "unwind", *KINDS]),
        "cleanup": pause(),
        "closes": rng.choice(["ok", "ok", "hang", "unwind", *KINDS]),
        "request": rng.random() < 0.6,  # cancelled as MCP does it, or by Task.cancel()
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
    used = [m for m, _ in [case["factory"], *case["steps"], case["cleanup"]]]
    used += [case["last"], case["closes"]]
    used += [case["inside"] or ""] if case["shape"] == "generator" else []
    if "unwind" in names or "closed:unwind" in names:
        # A client or a deadline that cuts off the closing after it replaces it.
        replaced = "interrupted" in names or (log["cancelled"] and log["outcome"] == "cancelled")
        assert log["outcome"] == "unwind" or replaced
    elif log["cancelled"] is not None and case["request"]:
        assert log["outcome"] == "cancelled" and log["caught"], "the scope must get its own back"
    elif log["cancelled"] is not None and any("ignore" in m or "group" in m for m in used):
        pass  # A plain cancellation is lost if the operation swallows or replaces it.
    elif log["cancelled"] is not None or dict(log["events"]).get("own_cancel", math.inf) < deadline:
        assert log["outcome"] == "cancelled"
    elif "own_cancel" in names and log["outcome"] == "cancelled":
        pass  # After the deadline, either one may win.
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
    if all(mode not in ("block", "ignore") for mode, _ in [case["factory"], *case["steps"]]):
        reading_ended = [at for name, at in log["events"] if name == "closing"]
        assert min([log["returned"], *reading_ended]) <= deadline + 1e-4, "ran past the deadline"
    # Every stream is closed once, before the call returns, and only the caller's
    # cancellation or a deadline that interrupted a step cuts that off.
    assert names.count("closing") == names.count("acquired")
    ends = [name for name in names if name.startswith(("closed", "interrupted"))]
    assert len(ends) == names.count("closing")
    closed_at = [at for name, at in log["events"] if name == "closing"]
    assert "interrupted" not in ends or log["cancelled"] is not None or closed_at[0] >= deadline
    assert log["deadline_after"] == math.inf, "the caller keeps a deadline of ours"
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
        if mode in ("asyncio group", "anyio group"):
            try:
                await group_with_a_failing_child(mode, ms / 1000)
            except* OSError:
                pass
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
        await fail(case["last"])

    async def generator():
        if case["inside"] == "scope":
            with anyio.CancelScope():
                async for item in body():
                    yield item
        elif case["inside"] == "asyncio group":
            async with asyncio.TaskGroup() as group:
                group.create_task(asyncio.sleep(0.005))
                async for item in body():
                    yield item
        elif case["inside"] == "anyio group":
            async with anyio.create_task_group() as group:
                group.start_soon(asyncio.sleep, 0.005)
                async for item in body():
                    yield item
        else:
            async for item in body():
                yield item

    async def body():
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
            except BaseException as error:
                note("error" if isinstance(error, ExceptionGroup) else case["last"])
                raise
            note("item" if item != "invalid" else "invalid")
            return item

        async def aclose(self):
            note("closing")
            wrapped = None
            try:
                try:
                    await self.source.aclose()
                except BaseExceptionGroup as group:
                    wrapped = group
                await pause(case["cleanup"])
                if case["closes"] == "hang":
                    await asyncio.Event().wait()
            except asyncio.CancelledError:
                note("interrupted")
                raise
            if wrapped is not None:
                note("closed:ok")
                raise wrapped
            note(f"closed:{case['closes']}")
            await fail(case["closes"])

    async def operation():
        await pause(case["factory"])
        if case["shape"] != "value":
            return Stream()
        note("invalid" if case["last"] == "invalid" else "item")
        if case["last"] not in ("end", "hang", "invalid"):
            log["events"].pop()
            note(case["last"])
            await fail(case["last"])
        return "invalid" if case["last"] == "invalid" else {"value": 1}

    contract = {"retryable": True, "partial_result_allowed": case["partial"]}
    timeout = None if case["timeout"] is None else case["timeout"] / 1000
    scope = anyio.CancelScope()

    async def request():
        try:
            with scope:
                return await call_operation(operation, contract, timeout, {"type": "object"})
        finally:
            log["deadline_after"] = anyio.current_effective_deadline()

    task = asyncio.create_task(request())

    def cancel():
        if not task.done() and log["cancelled"] is None:
            log["cancelled"] = loop.now * 1000
        scope.cancel() if case["request"] else task.cancel()

    handles = [loop.call_later(at / 1000, cancel) for at in case["cancels"]]
    await asyncio.wait({task})
    log["returned"] = loop.now * 1000
    for handle in handles:
        handle.cancel()
    log["caught"] = scope.cancelled_caught
    if task.cancelled() or scope.cancelled_caught:
        log["outcome"] = "cancelled"
    elif isinstance(task.exception(), Unwind | BaseExceptionGroup):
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


@pytest.mark.parametrize(
    "instead", ["raise", "return", "yield", "uncancel", "cancelled future", "failing group"]
)
def test_scope_gets_its_own_cancellation_back(instead):
    """Also when the operation raises or returns something else instead."""

    async def value():
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            if instead == "raise":
                raise RuntimeError("cleanup failed") from None
            if instead == "uncancel":
                asyncio.current_task().uncancel()
        if instead == "cancelled future":
            await fail("own_cancel")
        if instead == "failing group":
            await fail("asyncio group")
        return {"value": 1}

    async def stream():
        while True:
            yield await value()

    assert _cancel_in_scope(stream() if instead == "yield" else value)


def test_generated_servers_have_anyio_and_may_import_the_shield():
    assert any(name.startswith("anyio") for name in importlib.metadata.requires("mcp"))
    assert check_security("from anyio import CancelScope\n") == []


@pytest.mark.parametrize("kind", ["asyncio group", "anyio group"])
@pytest.mark.parametrize("then_wait", [False, True])
def test_a_failing_group_is_no_cancellation(kind, then_wait):
    """Python 3.12 can leave Task.cancelling() raised after such a group."""

    async def operation():
        try:
            await group_with_a_failing_child(kind, 0.01)
        except* OSError:
            if not then_wait:
                raise
        await asyncio.sleep(60)

    result = asyncio.run(call_operation(operation, CONTRACT, 0.1))
    assert result["failure"]["kind"] == ("timeout" if then_wait else "upstream_error")


@pytest.mark.parametrize("name", ["aclose", "__aiter__"])
def test_a_property_that_raises_is_an_error_of_the_operation(name):
    class Stream:
        def __aiter__(self):
            return self

        async def __anext__(self):
            json.loads("{bad")

    setattr(Stream, name, property(lambda self: fail_now()))

    def fail_now():
        raise RuntimeError("private")

    result = asyncio.run(call_operation(Stream(), CONTRACT, 5))
    # The first failure decides: the malformed read, or the stream that never started.
    assert result["failure"]["kind"] == ("malformed" if name == "aclose" else "upstream_error")


@pytest.mark.parametrize("inside", ["scope", "asyncio group", "anyio group"])
@pytest.mark.parametrize("ends", ["invalid", "late", "hang", "cancel", "bad schema"])
def test_generator_that_yields_inside_a_scope_of_its_own(inside, ends):
    """Its scope has to end before ours, whichever way the call ends."""
    left = []

    async def items():
        yield {"value": 1}
        if ends == "late":
            time.sleep(0.06)
        if ends in ("hang", "cancel"):
            await asyncio.sleep(60)
        yield "invalid" if ends == "invalid" else {"value": 2}

    async def generator():
        try:
            if inside == "scope":
                with anyio.CancelScope():
                    async for item in items():
                        yield item
            elif inside == "asyncio group":
                async with asyncio.TaskGroup() as group:
                    group.create_task(asyncio.sleep(0.001))
                    async for item in items():
                        yield item
            else:
                async with anyio.create_task_group() as group:
                    group.start_soon(asyncio.sleep, 0.001)
                    async for item in items():
                        yield item
        finally:
            left.append(inside)

    async def request():
        with anyio.CancelScope() as outer:
            if ends == "cancel":
                asyncio.get_running_loop().call_later(0.01, outer.cancel)
            schema = {"properties": 5, "type": "object"} if ends == "bad schema" else SCHEMA
            result = await call_operation(
                generator(), CONTRACT, 0.05 if ends in ("late", "hang") else 5, schema
            )
            assert anyio.current_effective_deadline() == math.inf
            await asyncio.sleep(0.06)
            return result["failure"]["kind"]
        return "cancelled"

    kinds = {"invalid": "malformed", "cancel": "cancelled", "bad schema": "upstream_error"}
    assert asyncio.run(request()) == kinds.get(ends, "timeout")
    assert left == [inside]


def test_a_stream_that_stops_early_can_close_a_generator_inside_a_task_group():
    """The group wraps the GeneratorExit of that close; it is not a failure."""

    async def pages():
        async with anyio.create_task_group():
            while True:
                yield {"value": 1}

    class FirstOnly:
        source, done = pages(), False

        def __aiter__(self):
            return self

        async def __anext__(self):
            if self.done:
                raise StopAsyncIteration
            self.done = True
            return await anext(self.source)

        async def aclose(self):
            await self.source.aclose()

    result = asyncio.run(call_operation(FirstOnly(), CONTRACT, 5, SCHEMA))
    assert result == {"status": "complete", "failure": None, "items": [{"value": 1}]}
