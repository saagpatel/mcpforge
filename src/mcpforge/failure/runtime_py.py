"""Vendable runtime; needs anyio, which comes with mcp.

Schema keywords: type, required, properties, items, enum.

A cancellation directive precedes the steps it counts; a hang counts as a step.
The descriptor receives ``_released`` and, on cancellation, ``_cancelled_outcome``.
Cancellation is always re-raised.
"""

import asyncio
import inspect
import json
import math

from anyio import CancelScope
from anyio.lowlevel import checkpoint_if_cancelled

_TRANSIENT = {"timeout", "upstream_error", "cursor_expired", "page_shifted"}
_DETAILS = {
    "timeout": "upstream timed out",
    "malformed": "upstream returned malformed data",
    "upstream_error": "upstream failed",
}
# A stream whose items are always ready never yields to the event loop by itself.
_YIELD_EVERY_S = 0.01


class _Malformed(ValueError):
    """A value that does not match the response schema."""


def _failure_kind(error):
    if isinstance(error, (_Malformed, json.JSONDecodeError, UnicodeDecodeError)):
        return "malformed"
    return "timeout" if isinstance(error, TimeoutError) else "upstream_error"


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


async def call_operation(operation, contract, timeout_s, response_schema=None):
    """Run an async callable or iterator under a deadline and return its outcome.

    The operation runs in the caller's task. An ``Exception`` becomes an outcome; a
    ``CancelledError`` and everything else outside ``Exception`` is passed on. The
    deadline covers the operation up to its last item; closing a stream comes after that.
    """
    try:
        outcome = await _run_operation(operation, contract, timeout_s, response_schema)
    except asyncio.CancelledError:
        # MCP cancels a request through an anyio scope, which takes back only its own
        # CancelledError. If such a scope is cancelled, this raises that one instead.
        await checkpoint_if_cancelled()
        raise
    await checkpoint_if_cancelled()
    return outcome


async def _run_operation(operation, contract, timeout_s, response_schema):
    loop = asyncio.get_running_loop()
    deadline = math.inf if timeout_s is None else loop.time() + max(0, timeout_s)
    items = []
    kind = iterator = None

    def check():
        # Also without the scope: work that never suspends keeps its timer from firing.
        if scope.cancel_called or loop.time() >= deadline:
            raise TimeoutError

    def accept(value):
        check()
        if response_schema is not None and not _valid(value, response_schema):
            raise _Malformed
        items.append(value)

    with CancelScope(deadline=deadline) as scope:
        try:
            value = operation() if callable(operation) else operation
            if inspect.isawaitable(value):
                value = await value
            if hasattr(value, "__aiter__"):
                iterator = value.__aiter__()
                yielded_at = loop.time()
                while True:
                    if loop.time() - yielded_at >= _YIELD_EVERY_S:
                        await asyncio.sleep(0)
                        yielded_at = loop.time()
                    check()
                    try:
                        item = await anext(iterator)
                    except StopAsyncIteration:
                        break
                    accept(item)
            else:
                accept(value)
            check()
        except Exception as error:
            late = scope.cancel_called or loop.time() >= deadline
            kind = "timeout" if late else _failure_kind(error)
        finally:
            if scope.cancel_called:
                kind = kind or "timeout"
            # Close inside the scope, but without its deadline: a generator can yield inside
            # a scope or task group of its own, and that has to end before this one.
            scope.deadline = math.inf
            await _absorb_extra_cancel()
            closing = await _close(iterator)
            await _absorb_extra_cancel()
            # The first failure decides.
            kind = kind or closing
    if kind is None:
        return {"status": "complete", "failure": None, "items": items}
    outcome = resolve_failure(contract, kind, bool(items), _DETAILS[kind])
    outcome["items"] = items if outcome["failure"]["partial_result"] else []
    return outcome


async def _absorb_extra_cancel():
    """Take the second cancel that Python 3.13 and later adds for a failed task group.

    A task group that fails while a scope cancels the task cancels it once more, without
    anyio's marker. Inside a cancelled scope that one is ours to take; the scope still
    gets its own.
    """
    try:
        await checkpoint_if_cancelled()
    except asyncio.CancelledError:
        try:
            with CancelScope(shield=True):
                await asyncio.sleep(0)
        except asyncio.CancelledError:
            pass


async def _close(iterator):
    """Close a stream and return the kind of the failure that this caused, if any."""
    try:
        close = getattr(iterator, "aclose", None)
        if close is not None:
            await close()
    except Exception as error:
        return _failure_kind(error)
    except BaseExceptionGroup as group:
        # A task group around a yield wraps the GeneratorExit that aclose() throws in.
        rest = group.split(GeneratorExit)[1]
        if isinstance(rest, Exception):
            return _failure_kind(rest)
        if rest is not None:
            raise
    return None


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
