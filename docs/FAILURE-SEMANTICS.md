# Failure semantics

Python generation opts into these semantics when at least one tool declares a
non-null `failure_contract` or `pagination`. The writer then includes
`failure_runtime.py` and `failure_contracts.json`, with an explicit or derived
default contract for every tool. Plans without either field retain the legacy
artifact set. OpenAPI-derived pagination opts in automatically.

mcpforge uses the vocabulary in `mcpforge.contracts`: `timeout`, `malformed`,
`cancelled`, `upstream_error`, `cursor_expired`, and `page_shifted`. A
`FailureContract` records whether the tool may be retried and whether partial
results may be returned. Every failure is resolved by the same outcome rules.

| Condition | `retryable` | `partial_result` | `status` |
|---|---|---|---|
| Failure kind is transient and contract allows retry | true | determined below | determined below |
| `have_partial` and contract allows partial results, except cancellation | contract and kind | true | `incomplete` |
| All other failures | contract and kind | false | `failed` |
| No failure occurred | — | — | `complete` |

Only `timeout`, `upstream_error`, `cursor_expired`, and `page_shifted` are
transient. `malformed` and `cancelled` are never retryable. Cancellation never
returns partial data: the cancelled request has no MCP response. Pagination's
`cursor_expired` and `page_shifted` are failure kinds governed by the same
contract and resolver.

The contract fixtures, the pagination examples and the TypeScript `MCP_TOOL_HANDLERS`
adapter preserve the normalized envelope as structured content. Outcomes with
`status: "failed"` set the MCP tool result's `isError` flag; `incomplete` outcomes
remain ordinary results with partial items and failure details intact. Servers
generated from a plan return the same envelope as an ordinary result: a failure
there shows in `status`, not in `isError`. The
lower-level `TOOL_HANDLERS` continue to return normalized envelopes for fixture
comparison and custom MCP wiring.

Tool names must be unique in a plan with failure contracts. Two tools that share a
name, for example the OpenAPI operations `listItems` and `list_items`, would share one
contract, and with it a retry permission. `mcpforge generate` refuses such a plan
before it generates code, also in a dry run. With `--interactive` you can rename one
first.

An operation's own errors keep their kind when the runtime can recognize it:

| The operation raises | `kind` |
|---|---|
| Python `json.JSONDecodeError` or `UnicodeDecodeError`; TypeScript error named `SyntaxError` (`JSON.parse`, `response.json()`), or the error of a fatal `TextDecoder` in Node.js | `malformed` |
| Python `TimeoutError`; TypeScript error named `TimeoutError` (`AbortSignal.timeout()`) | `timeout` |
| Anything else, including a client library's own timeout class such as `httpx.TimeoutException` | `upstream_error` |

### The states of one call

Both runtimes follow this table:

| State | Deadline | Items | Operation |
|---|---|---|---|
| Open: a value, an item or the end is awaited | Running | Added to the call's buffer when they arrive in time | Owned by the call. The deadline or the caller's cancellation interrupts a step in flight |
| Closing after a good end: the stream's cleanup runs | Still running. Passing it is a failure | Kept in the buffer | Not interrupted |
| Failed: the first failure is recorded | Stopped. The cleanup budget runs instead | Moved to the outcome if the contract allows it, otherwise dropped | Its cleanup is not interrupted |
| Released: the caller has the outcome, but cleanup outlived its budget | None | None are kept by the runtime | Goes on by itself. Its late result or error is observed and ignored |
| Settled: the operation and its cleanup have ended | None | None are kept by the runtime | Finished. TypeScript now aborts the operation's signal with the reason `released` |

**Deadline.** Values, items, the end of the stream and the end of its cleanup count only
if they arrive before the deadline. The clock is checked each time, so work that holds
the event loop past the deadline still ends in `timeout`. A failure after the deadline is
a `timeout` too. A stream whose items are always ready yields to the event loop about
every 10 ms, so the caller can cancel it. Code that blocks inside one step cannot be
interrupted. For no deadline, pass `None` in Python or `Infinity` in TypeScript.

**First failure.** What happens after the first failure does not change its kind, its
retry permission or its items. There are two exceptions. The caller's cancellation
replaces it. In Python, exceptions outside `Exception`, such as `GeneratorExit`, are not
outcomes and propagate to the caller.

This rule covers the cleanup that the runtime starts itself: `aclose()` in Python and
`return()` in TypeScript. A `finally` or `async with` block that a generator runs because
of its own error is part of that generator's step. If it raises, the runtime sees only
the error that leaves the generator.

**Cleanup budget.** It is `CLEANUP_GRACE_S` in Python (1 s) and
`RuntimeOptions.cleanupTimeoutMs` in TypeScript (default 1000 ms). If it runs out, the
failure detail ends in `cleanup_timed_out`. The budget cannot stop an uncooperative
operation. A stream that ended without a failure and without a deadline waits for its
cleanup until the caller cancels.

**Interrupting a step.** Python first gives a stream step in flight `CLEANUP_GRACE_S` to
settle, because the generator may already be running its own finalizer, and then cancels
it. The cleanup budget comes on top. TypeScript aborts the operation's signal at once and
goes on to `return()`. A cleanup that needs a signal of its own should not use the
operation's signal, which stays aborted after such an interruption. In TypeScript a
factory that returns its iterable late still gets it closed. In Python, closing the event
loop ends cleanup that is still running.

The examples below are generated from the packaged synthetic upstream fixtures
and the Python runtime. Regenerate them with
`python -c 'from mcpforge.failure.docs import regenerate_failure_docs; regenerate_failure_docs()'`.

## Generated MCP tool results

These examples show FastMCP's tool result serialization in the contract fixtures and
pagination examples. Failed outcomes set
`isError: true`; incomplete outcomes carry partial items in an ordinary result.

### Failed outcome

<!-- failure-example:failed_tool_result:start -->
```json
{
  "content": [
    {
      "text": "{\"failure\":{\"detail\":\"upstream returned malformed data\",\"kind\":\"malformed\",\"partial_result\":false,\"retryable\":false},\"items\":[],\"status\":\"failed\"}",
      "type": "text"
    }
  ],
  "isError": true,
  "structuredContent": {
    "failure": {
      "detail": "upstream returned malformed data",
      "kind": "malformed",
      "partial_result": false,
      "retryable": false
    },
    "items": [],
    "status": "failed"
  }
}
```
<!-- failure-example:failed_tool_result:end -->

### Incomplete outcome

<!-- failure-example:incomplete_tool_result:start -->
```json
{
  "content": [
    {
      "text": "{\"failure\":{\"detail\":\"upstream timed out\",\"kind\":\"timeout\",\"partial_result\":true,\"retryable\":true},\"items\":[{\"id\":1,\"value\":\"ok\"}],\"status\":\"incomplete\"}",
      "type": "text"
    }
  ],
  "isError": false,
  "structuredContent": {
    "failure": {
      "detail": "upstream timed out",
      "kind": "timeout",
      "partial_result": true,
      "retryable": true
    },
    "items": [
      {
        "id": 1,
        "value": "ok"
      }
    ],
    "status": "incomplete"
  }
}
```
<!-- failure-example:incomplete_tool_result:end -->

## Timeout before the first item

<!-- failure-example:timeout_before_first:start -->
```json
{
  "failure": {
    "detail": "upstream timed out",
    "kind": "timeout",
    "partial_result": false,
    "retryable": true
  },
  "items": [],
  "status": "failed"
}
```
<!-- failure-example:timeout_before_first:end -->

## Malformed upstream response

<!-- failure-example:malformed_invalid_json:start -->
```json
{
  "failure": {
    "detail": "upstream returned malformed data",
    "kind": "malformed",
    "partial_result": false,
    "retryable": false
  },
  "items": [],
  "status": "failed"
}
```
<!-- failure-example:malformed_invalid_json:end -->

## Cancellation before data

<!-- failure-example:cancellation_before_data:start -->
```json
{
  "failure": {
    "detail": "upstream cancelled",
    "kind": "cancelled",
    "partial_result": false,
    "retryable": false
  },
  "items": [],
  "status": "failed"
}
```
<!-- failure-example:cancellation_before_data:end -->

## Partial result followed by timeout

<!-- failure-example:timeout_after_partial:start -->
```json
{
  "failure": {
    "detail": "upstream timed out",
    "kind": "timeout",
    "partial_result": true,
    "retryable": true
  },
  "items": [
    {
      "id": 1,
      "value": "ok"
    }
  ],
  "status": "incomplete"
}
```
<!-- failure-example:timeout_after_partial:end -->
