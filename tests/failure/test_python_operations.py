"""Real asynchronous operations run inside the failure boundary."""

import asyncio
import gc
import json

import pytest

from mcpforge.failure import runtime_py
from mcpforge.failure.runtime_py import call_operation

CONTRACT = {"retryable": True, "partial_result_allowed": True}
SCHEMA = {"type": "object", "required": ["value"]}


@pytest.mark.asyncio
async def test_operation_success_and_malformed():
    async def operation():
        return {"value": 1}

    assert await call_operation(operation, CONTRACT, 1, SCHEMA) == {
        "status": "complete",
        "failure": None,
        "items": [{"value": 1}],
    }
    result = await call_operation(operation, CONTRACT, 1, {"required": ["missing"]})
    assert result["failure"]["kind"] == "malformed"
    assert result["items"] == []


@pytest.mark.asyncio
async def test_iterator_timeout_preserves_partial_and_closes():
    closed = False

    async def operation():
        nonlocal closed
        try:
            yield {"value": 1}
            await asyncio.Event().wait()
        finally:
            closed = True

    result = await call_operation(operation(), CONTRACT, 0.01, SCHEMA)
    assert result["status"] == "incomplete"
    assert result["failure"]["kind"] == "timeout"
    assert result["items"] == [{"value": 1}]
    assert closed


@pytest.mark.asyncio
async def test_operation_cancellation_propagates_and_cleans_up():
    started = asyncio.Event()
    closed = asyncio.Event()

    async def operation():
        try:
            started.set()
            await asyncio.Event().wait()
        finally:
            closed.set()

    task = asyncio.create_task(call_operation(operation, CONTRACT, 10, SCHEMA))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert closed.is_set()


@pytest.mark.asyncio
async def test_operation_exception_is_normalized():
    async def operation():
        raise RuntimeError("private upstream detail")

    result = await call_operation(operation, CONTRACT, 1)
    assert result["failure"]["kind"] == "upstream_error"
    assert result["failure"]["detail"] == "upstream failed"


@pytest.mark.asyncio
async def test_generator_cleanup_error_cannot_replace_caller_cancellation():
    started = asyncio.Event()
    finalized = 0

    async def stream():
        nonlocal finalized
        try:
            yield {"value": 1}
            started.set()
            await asyncio.Event().wait()
        finally:
            finalized += 1
            raise RuntimeError("cleanup failed")

    task = asyncio.create_task(call_operation(stream(), CONTRACT, 10, SCHEMA))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert finalized == 1


def _finalizing_stream(events, context):
    """Yield once, then run an awaiting finalizer on natural exhaustion."""

    async def stream():
        token = context.set("inside")
        try:
            yield {"value": 1}
            events["finalizing"].set()
        finally:
            await asyncio.sleep(0.03)
            context.reset(token)
            events["cleaned"] = True

    return stream()


@pytest.mark.asyncio
async def test_timeout_does_not_interrupt_a_natural_exhaustion_finalizer():
    import contextvars

    context = contextvars.ContextVar("finalizer_context", default="outside")
    events = {"finalizing": asyncio.Event(), "cleaned": False}
    result = await call_operation(_finalizing_stream(events, context), CONTRACT, 0.01, SCHEMA)
    assert events["finalizing"].is_set()
    assert events["cleaned"], "the generator's own finalizer was interrupted"
    assert result["failure"]["kind"] == "timeout"
    assert result["items"] == [{"value": 1}]


@pytest.mark.asyncio
async def test_cancellation_does_not_interrupt_a_natural_exhaustion_finalizer():
    import contextvars

    context = contextvars.ContextVar("finalizer_context", default="outside")
    events = {"finalizing": asyncio.Event(), "cleaned": False}
    task = asyncio.create_task(
        call_operation(_finalizing_stream(events, context), CONTRACT, 10, SCHEMA)
    )
    await events["finalizing"].wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert events["cleaned"], "the generator's own finalizer was interrupted"


def _own_timeout():
    raise TimeoutError("private")


@pytest.mark.parametrize(
    ("fail", "kind", "retryable"),
    [
        (lambda: json.loads("{bad"), "malformed", False),
        (lambda: json.loads(b'"\xff"'), "malformed", False),
        (_own_timeout, "timeout", True),
        (lambda: int("not JSON"), "upstream_error", True),
    ],
)
@pytest.mark.parametrize("streamed", [False, True])
def test_operation_errors_keep_their_kind(fail, kind, retryable, streamed):
    async def stream():
        yield {"value": 1}
        fail()

    async def value():
        fail()

    operation = stream if streamed else value
    result = asyncio.run(call_operation(operation, CONTRACT, 1, SCHEMA))
    assert result["failure"]["kind"] == kind
    assert result["failure"]["retryable"] is retryable
    assert "private" not in result["failure"]["detail"]
    assert result["items"] == ([{"value": 1}] if streamed else [])


@pytest.mark.parametrize("allowed", [True, False])
def test_always_ready_stream_stops_at_the_deadline(allowed):
    produced = 0
    closed = False

    async def ready():
        nonlocal produced, closed
        try:
            while produced < 5_000_000:
                produced += 1
                yield {"value": produced}
        finally:
            closed = True

    contract = {"retryable": True, "partial_result_allowed": allowed}
    result = asyncio.run(call_operation(ready(), contract, 0.05, SCHEMA))
    assert result["failure"]["kind"] == "timeout"
    assert result["failure"]["detail"] == "upstream timed out"
    assert result["status"] == ("incomplete" if allowed else "failed")
    assert bool(result["items"]) is allowed
    assert produced < 5_000_000
    assert closed


@pytest.mark.asyncio
async def test_always_ready_stream_without_a_deadline_can_be_cancelled():
    produced = 0

    async def ready():
        nonlocal produced
        while produced < 5_000_000:
            produced += 1
            yield produced

    task = asyncio.create_task(call_operation(ready(), CONTRACT, None))
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert 0 < produced < 5_000_000


@pytest.mark.parametrize("cancel", [False, True])
@pytest.mark.parametrize("late_error", [False, True])
def test_unfinished_finalizer_is_bounded_but_not_interrupted(monkeypatch, cancel, late_error):
    monkeypatch.setattr(runtime_py, "CLEANUP_GRACE_S", 0.02)
    unobserved = []
    events = []

    async def probe():
        loop = asyncio.get_running_loop()
        loop.set_exception_handler(lambda _loop, context: unobserved.append(context))
        gate = asyncio.Event()
        closing = asyncio.Event()

        class Stream:
            def __aiter__(self):
                return self

            async def __anext__(self):
                if events:
                    raise StopAsyncIteration
                events.append("item")
                return {"value": 1}

            async def aclose(self):
                closing.set()
                try:
                    await gate.wait()
                except asyncio.CancelledError:
                    events.append("interrupted")
                    raise
                events.append("finished")
                if late_error:
                    raise RuntimeError("late cleanup failure")

        timeout = 10 if cancel else 0.05
        task = asyncio.create_task(call_operation(Stream(), CONTRACT, timeout, SCHEMA))
        await closing.wait()
        if cancel:
            task.cancel()
            await asyncio.sleep(0)
            task.cancel()
        done, _ = await asyncio.wait({task}, timeout=5)
        assert done, "unfinished cleanup held the call"
        assert events == ["item"]
        assert len(runtime_py._LATE_CLEANUPS) == 1
        # Only the runtime's own reference keeps the late cleanup alive.
        gc.collect()
        gate.set()
        await asyncio.sleep(0.01)
        assert events == ["item", "finished"]
        assert not runtime_py._LATE_CLEANUPS
        return None if task.cancelled() else task.result()

    result = asyncio.run(probe())
    gc.collect()
    assert unobserved == []
    if cancel:
        assert result is None
    else:
        assert result["failure"]["kind"] == "timeout"
        assert result["failure"]["detail"] == "upstream timed out; cleanup_timed_out"
        assert result["items"] == [{"value": 1}]


@pytest.mark.asyncio
async def test_operation_that_ignores_cancellation_is_bounded(monkeypatch):
    monkeypatch.setattr(runtime_py, "CLEANUP_GRACE_S", 0.02)
    gate = asyncio.Event()

    async def stubborn():
        while not gate.is_set():
            try:
                await gate.wait()
            except asyncio.CancelledError:
                pass
        return {"value": "late"}

    call = asyncio.create_task(call_operation(stubborn, CONTRACT, 0.01, SCHEMA))
    done, _ = await asyncio.wait({call}, timeout=5)
    gate.set()
    assert done, "an operation that ignores cancellation held the call"
    assert call.result()["failure"]["detail"] == "upstream timed out; cleanup_timed_out"
    assert call.result()["items"] == []
