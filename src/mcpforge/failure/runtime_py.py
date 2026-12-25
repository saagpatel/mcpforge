"""Vendable stdlib runtime: type, required, properties, items, enum schema keywords.

A cancellation directive precedes the steps it counts; a hang counts as a step.
The descriptor receives ``_released`` and, on cancellation, ``_cancelled_outcome``.
Cancellation is always re-raised.
"""

import asyncio
import inspect
import json
import math

_TRANSIENT = {"timeout", "upstream_error", "cursor_expired", "page_shifted"}
_DETAILS = {
    "timeout": "upstream timed out",
    "malformed": "upstream returned malformed data",
    "upstream_error": "upstream failed",
}
# How long a stopped stream's in-flight step may settle before it is cancelled, so a
# generator already running its own finalizer is not interrupted. The same budget then
# bounds the wait for cleanup (TypeScript's cleanupTimeoutMs default).
CLEANUP_GRACE_S = 1.0
# A stream whose items are always ready never yields to the event loop by itself.
_YIELD_EVERY_S = 0.01
# Strong references to operations that outlived the cleanup budget.
_LATE_CLEANUPS = set()


def _failure_kind(error):
    """Keep decoding failures and the operation's own timeouts distinguishable."""
    if isinstance(error, (json.JSONDecodeError, UnicodeDecodeError)):
        return "malformed"
    if isinstance(error, TimeoutError):
        return "timeout"
    return "cancelled" if isinstance(error, asyncio.CancelledError) else "upstream_error"


def _observe(task):
    _LATE_CLEANUPS.discard(task)
    if not task.cancelled():
        task.exception()


def resolve_failure(contract, kind, have_partial, detail):
    """Mirror the shared resolver; pagination cursors are outside this runtime."""
    partial = bool(contract["partial_result_allowed"] and have_partial and kind != "cancelled")
    return {
        "status": "incomplete" if partial else "failed",
        "failure": {
            "kind": kind,
            "retryable": bool(contract["retryable"] and kind in _TRANSIENT),
            "partial_result": partial,
            "detail": detail,
        },
    }


def _valid(value, schema):
    def json_equal(left, right):
        if isinstance(left, bool) or isinstance(right, bool):
            return type(left) is type(right) and left == right
        if isinstance(left, dict) and isinstance(right, dict):
            return left.keys() == right.keys() and all(
                json_equal(left[key], right[key]) for key in left
            )
        if isinstance(left, list) and isinstance(right, list):
            return len(left) == len(right) and all(
                map(lambda pair: json_equal(*pair), zip(left, right))
            )
        return left == right

    if "enum" in schema and not any(json_equal(value, option) for option in schema["enum"]):
        return False
    types = {
        "object": lambda v: isinstance(v, dict),
        "array": lambda v: isinstance(v, list),
        "string": lambda v: isinstance(v, str),
        "number": lambda v: (
            isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)
        ),
        "integer": lambda v: (
            isinstance(v, (int, float))
            and not isinstance(v, bool)
            and math.isfinite(v)
            and v == int(v)
        ),
        "boolean": lambda v: isinstance(v, bool),
        "null": lambda v: v is None,
    }
    if "type" in schema and (schema["type"] not in types or not types[schema["type"]](value)):
        return False
    if isinstance(value, dict):
        if any(key not in value for key in schema.get("required", [])):
            return False
        if any(
            key in value and not _valid(value[key], child)
            for key, child in schema.get("properties", {}).items()
        ):
            return False
    if isinstance(value, list) and "items" in schema:
        if any(not _valid(item, schema["items"]) for item in value):
            return False
    return True


class _Call:
    """The state of one call. docs/FAILURE-SEMANTICS.md has the table it follows.

    Only accept(), finish(), fail() and cancel() change the result, and only while
    the call is open. fail() and cancel() close it and let go of the item buffer.
    """

    def __init__(self, contract, schema, timeout):
        self.loop = asyncio.get_running_loop()
        self.contract = contract
        self.schema = schema
        self.deadline = None if timeout is None else self.loop.time() + timeout
        self.closed = self.loop.create_future()
        self.items = []
        self.outcome = None
        self.control = None
        self.cancelled = False
        self.stepping = False
        self.cleaning = False

    def late(self):
        # Work that never suspends can starve the timer that watches the deadline.
        return self.deadline is not None and self.loop.time() >= self.deadline

    def accept(self, value):
        """Take a value that arrived in time; return whether the call is still open."""
        if self.finish():
            if self.schema is not None and not _valid(value, self.schema):
                self.fail("malformed")
            else:
                self.items.append(value)
        return not self.closed.done()

    def finish(self):
        """Take the end of the stream or of its cleanup, if it is in time."""
        if self.late():
            self.fail("timeout")
        return not self.closed.done()

    def fail(self, kind):
        """Record the first failure. After the deadline that is always the timeout."""
        if self.closed.done():
            return
        kind = "timeout" if self.late() else kind
        if kind == "cancelled":
            self.cancel()
            return
        self.outcome = resolve_failure(self.contract, kind, bool(self.items), _DETAILS[kind])
        partial = self.outcome["failure"]["partial_result"]
        self.outcome["items"] = self.items if partial else []
        self.items = None
        self.closed.set_result(None)

    def fail_with(self, error):
        if isinstance(error, (Exception, asyncio.CancelledError)):
            self.fail(_failure_kind(error))
        else:
            # GeneratorExit and the like unwind the caller; they are no outcome.
            self.control = self.control or error
            self.discard()

    def cancel(self):
        """Cancellation replaces an earlier failure and never returns items."""
        self.cancelled = True
        self.discard()

    def discard(self):
        self.items = self.outcome = None
        if not self.closed.done():
            self.closed.set_result(None)


async def _run_operation(operation, call):
    try:
        value = operation() if callable(operation) else operation
        if inspect.isawaitable(value):
            value = await value
        if not hasattr(value, "__aiter__"):
            call.accept(value)
            return
        iterator = value.__aiter__()
        try:
            yielded_at = call.loop.time()
            while not call.closed.done():
                call.stepping = True
                try:
                    item = await anext(iterator)
                except StopAsyncIteration:
                    call.finish()
                    break
                finally:
                    call.stepping = False
                call.accept(item)
                # This frame lives as long as the cleanup; it must not keep an item.
                item = None
                if call.loop.time() - yielded_at >= _YIELD_EVERY_S:
                    # Let the timer and caller cancellation run.
                    await asyncio.sleep(0)
                    yielded_at = call.loop.time()
        except BaseException as error:
            call.fail_with(error)
            raise
        finally:
            call.cleaning = True
            close = getattr(iterator, "aclose", None)
            if close is not None:
                # Consume and close in the same task/Context so generator
                # finalizers can reset ContextVar tokens created on entry.
                await close()
        call.finish()
    except BaseException as error:
        call.fail_with(error)
        raise


async def call_operation(operation, contract, timeout_s, response_schema=None):
    """Run an async callable or iterator; cancellation propagates after cleanup."""
    timeout = None if timeout_s is None else max(0, timeout_s)
    call = _Call(contract, response_schema, timeout)
    # Own the task separately: wait_for can replace caller cancellation with an
    # exception raised by the operation's finalizer, or accept a late result if
    # the operation suppresses cancellation.
    task = asyncio.create_task(_run_operation(operation, call))

    async def settle():
        """Wait for the task within the budget, remembering caller cancellation."""
        waiter = asyncio.ensure_future(asyncio.wait({task}, timeout=CLEANUP_GRACE_S))
        while not waiter.done():
            try:
                await asyncio.shield(waiter)
            except asyncio.CancelledError:
                call.cancel()

    try:
        await asyncio.wait(
            {task, call.closed}, timeout=timeout, return_when=asyncio.FIRST_COMPLETED
        )
        if not task.done():
            call.fail("timeout")
    except asyncio.CancelledError:
        call.cancel()
    if call.stepping and not task.done():
        # A generator step may already be running its own finalizer (natural
        # exhaustion or an error inside anext); cancelling now would interrupt
        # that cleanup. Give the step a bounded grace to settle first.
        await settle()
    if not task.done():
        # An active finalizer finishes in its owning task: never cancel it.
        if not call.cleaning:
            task.cancel()
        await settle()

    released_early = not task.done()
    if released_early:
        # Cleanup outlived its budget. Release the caller, but keep the task alive
        # so it can finish, and observe its eventual result.
        _LATE_CLEANUPS.add(task)
        task.add_done_callback(_observe)
    else:
        _observe(task)
    # A late task still refers to the call, so take the results away from it.
    outcome, control = call.outcome, call.control
    call.outcome = call.control = None
    if call.cancelled:
        raise asyncio.CancelledError
    if control is not None:
        raise control
    if outcome is None:
        return {"status": "complete", "failure": None, "items": call.items}
    if released_early:
        outcome["failure"]["detail"] += "; cleanup_timed_out"
    return outcome


async def call_upstream(upstream, contract, timeout_s, response_schema=None):
    """Run a descriptor or real operation and return a normalized outcome."""
    if callable(upstream) or hasattr(upstream, "__aiter__"):
        return await call_operation(upstream, contract, timeout_s, response_schema)
    items = []

    def outcome(kind, detail):
        result = resolve_failure(contract, kind, bool(items), detail)
        result["items"] = list(items) if result["failure"]["partial_result"] else []
        return result

    async def run():
        remaining = None
        for step in upstream["script"]:
            if "cancel_after_steps" in step:
                remaining = step["cancel_after_steps"]
                if remaining == 0:
                    raise asyncio.CancelledError
                continue
            if "hang" in step and step["hang"]:
                if remaining == 1:
                    asyncio.get_running_loop().call_soon(asyncio.current_task().cancel)
                await asyncio.Event().wait()
            elif "emit" in step or "emit_raw" in step:
                try:

                    def reject_constant(value):
                        raise ValueError(f"invalid JSON constant: {value}")

                    value = (
                        step["emit"]
                        if "emit" in step
                        else json.loads(step["emit_raw"], parse_constant=reject_constant)
                    )
                except (ValueError, TypeError):
                    return outcome("malformed", "upstream returned malformed data")
                if not _valid(value, upstream["response_schema"]):
                    return outcome("malformed", "upstream returned malformed data")
                items.append(value)
            if remaining is not None:
                remaining -= 1
                if remaining == 0:
                    raise asyncio.CancelledError
        return {"status": "complete", "failure": None, "items": items}

    try:
        try:
            return await asyncio.wait_for(run(), timeout=timeout_s)
        except TimeoutError:
            return outcome("timeout", "upstream timed out")
        except asyncio.CancelledError:
            upstream["_cancelled_outcome"] = outcome("cancelled", "upstream cancelled")
            raise
    finally:
        upstream["_released"] = True
