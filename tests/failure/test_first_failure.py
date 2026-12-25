"""The first failure decides the outcome, whatever the stream's cleanup does next."""

import asyncio
import json
import shutil
import subprocess
from pathlib import Path

import pytest

from mcpforge.failure import runtime_py

RUNTIME = Path(__file__).parents[2] / "src" / "mcpforge" / "failure" / "runtime_ts.ts"
CONTRACT = {"retryable": True, "partial_result_allowed": True}
SCHEMA = {"type": "object", "required": ["value"]}
DETAILS = {
    "malformed": "upstream returned malformed data",
    "timeout": "upstream timed out",
    "upstream_error": "upstream failed",
}
FAILURES = {
    "invalid": "malformed",
    "decode": "malformed",
    "own_timeout": "timeout",
    "error": "upstream_error",
    "deadline": "timeout",
}
CLEANUPS = ("ok", "error", "decode", "own_timeout", "hang")


def _expected(failure, cleanup):
    kind = FAILURES[failure]
    return {
        "status": "incomplete",
        "failure": {
            "kind": kind,
            "retryable": kind != "malformed",
            "partial_result": True,
            "detail": DETAILS[kind] + ("; cleanup_timed_out" if cleanup == "hang" else ""),
        },
        "items": [{"value": 1}],
    }


def _raise(what):
    if what == "error":
        raise RuntimeError("private")
    if what == "decode":
        json.loads("{bad")
    if what == "own_timeout":
        raise TimeoutError("private")
    if what == "cancelled":
        raise asyncio.CancelledError


class Stream:
    """One good item, then the failure; cleanup behaves as told."""

    def __init__(self, failure, cleanup):
        self.failure, self.cleanup = failure, cleanup
        self.reads = 0
        self.closing = asyncio.Event()
        self.gate = asyncio.Event()
        self.closed = None

    def __aiter__(self):
        return self

    async def __anext__(self):
        self.reads += 1
        if self.reads == 1:
            return {"value": 1}
        if self.failure == "invalid":
            return "invalid"
        if self.failure == "deadline":
            await asyncio.Event().wait()
        _raise(self.failure)
        raise StopAsyncIteration

    async def aclose(self):
        self.closing.set()
        try:
            if self.cleanup == "hang":
                await self.gate.wait()
            await asyncio.sleep(0)
            _raise(self.cleanup)
        except asyncio.CancelledError:
            self.closed = "interrupted"
            raise
        self.closed = "finished"


async def _python(failure, cleanup, timeout_s):
    stream = Stream(failure, cleanup)
    task = asyncio.create_task(
        runtime_py.call_operation(stream, CONTRACT, timeout_s, SCHEMA),
    )
    done, _ = await asyncio.wait({task}, timeout=5)
    held = not done
    stream.gate.set()
    await asyncio.sleep(0.01)
    assert not held, "cleanup held the call"
    assert stream.closed != "interrupted"
    return await task


@pytest.mark.parametrize("cleanup", CLEANUPS)
@pytest.mark.parametrize("failure", FAILURES)
def test_python_first_failure_decides(monkeypatch, failure, cleanup):
    monkeypatch.setattr(runtime_py, "CLEANUP_GRACE_S", 0.02)
    # Without a deadline nothing else could end a cleanup that hangs.
    timeouts = (0.05,) if failure == "deadline" else (None, 0.05)
    for timeout_s in timeouts:
        result = asyncio.run(_python(failure, cleanup, timeout_s))
        assert result == _expected(failure, cleanup)
    assert not runtime_py._LATE_CLEANUPS


@pytest.mark.parametrize("cleanup", CLEANUPS)
def test_python_operation_that_cancels_itself_stays_cancelled(monkeypatch, cleanup):
    monkeypatch.setattr(runtime_py, "CLEANUP_GRACE_S", 0.02)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(_python("cancelled", cleanup, 5))


@pytest.mark.parametrize("cleanup", ("error", "hang"))
def test_python_caller_cancellation_wins_over_an_earlier_failure(monkeypatch, cleanup):
    monkeypatch.setattr(runtime_py, "CLEANUP_GRACE_S", 0.02)

    async def probe():
        stream = Stream("invalid", cleanup)
        task = asyncio.create_task(runtime_py.call_operation(stream, CONTRACT, 5, SCHEMA))
        await stream.closing.wait()
        task.cancel()
        done, _ = await asyncio.wait({task}, timeout=2)
        stream.gate.set()
        await asyncio.sleep(0.01)
        assert done, "cleanup held the call"
        return task.cancelled()

    assert asyncio.run(probe())


@pytest.mark.parametrize(
    ("cleanup", "kind"),
    [("error", "upstream_error"), ("decode", "malformed"), ("own_timeout", "timeout")],
)
def test_cleanup_error_decides_only_when_nothing_failed_before(cleanup, kind):
    python = asyncio.run(_python("none", cleanup, 5))
    assert python["failure"]["kind"] == kind
    assert python["items"] == [{"value": 1}]
    assert _typescript([["none", cleanup, 5000]]) == [python]


def _typescript(cases, cancel=False):
    node = shutil.which("node")
    assert node is not None, "Node.js 22.6+ is required for this check"
    program = (
        f"import {{ callOperation }} from {json.dumps(RUNTIME.as_uri())};\n"
        f"const cases = {json.dumps(cases)}; const cancel = {json.dumps(cancel)};\n"
        """
const unhandled = [];
process.on('unhandledRejection', (error) => unhandled.push(String(error)));
const fail = (what) => {
  if (what === 'error') throw new Error('private');
  if (what === 'decode') JSON.parse('{bad');
  if (what === 'own_timeout') throw new DOMException('private', 'TimeoutError');
};
const one = async ([failure, cleanup, timeoutMs]) => {
  const caller = new AbortController();
  let reads = 0; let release; let recorded;
  const gate = new Promise((resolve) => { release = resolve; });
  const stream = { [Symbol.asyncIterator]: () => ({
    async next() {
      reads += 1;
      if (reads === 1) return { done: false, value: { value: 1 } };
      if (failure === 'invalid') return { done: false, value: 'invalid' };
      if (failure === 'deadline') await new Promise(() => {});
      fail(failure);
      return { done: true, value: undefined };
    },
    async return() {
      if (cancel) caller.abort();
      if (cleanup === 'hang') await gate;
      await null;
      fail(cleanup);
      return { done: true, value: undefined };
    },
  }) };
  const call = callOperation(stream, { retryable: true, partial_result_allowed: true }, timeoutMs,
    { type: 'object', required: ['value'] }, { signal: caller.signal, cleanupTimeoutMs: 40,
      onCancelled: (outcome) => { recorded = outcome; } }).catch((error) => {
        if (error.message !== 'cancelled') throw error;
        return recorded;
      });
  let limit;
  const held = new Promise((resolve) => { limit = setTimeout(() => resolve('held'), 1500); });
  const result = await Promise.race([call, held]);
  clearTimeout(limit); release(); await call;
  return result;
};
const results = await Promise.all(cases.map(one));
await new Promise((resolve) => setTimeout(resolve, 5));
process.stdout.write(JSON.stringify({ results, unhandled }));
"""
    )
    completed = subprocess.run(
        [node, "--input-type=module", "-e", program],
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    output = json.loads(completed.stdout)
    assert output["unhandled"] == []
    return output["results"]


@pytest.mark.parametrize("failure", FAILURES)
def test_typescript_first_failure_decides(failure):
    # A deadline far away shows that cleanup is limited from the failure on.
    timeout_ms = 50 if failure == "deadline" else 60_000
    results = _typescript([[failure, cleanup, timeout_ms] for cleanup in CLEANUPS])
    assert results == [_expected(failure, cleanup) for cleanup in CLEANUPS]


def test_typescript_caller_cancellation_wins_over_an_earlier_failure():
    results = _typescript([["invalid", "error", 5000], ["invalid", "hang", 5000]], cancel=True)
    assert [result["failure"]["kind"] for result in results] == ["cancelled", "cancelled"]
    assert [result["items"] for result in results] == [[], []]
