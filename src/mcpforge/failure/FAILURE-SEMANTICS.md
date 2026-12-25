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

Both runtimes check the deadline for every streamed item. A stream whose items are
always ready times out like any other: an item that arrives at or after the deadline
is dropped, and items accepted before it follow the partial-result rule. Such a stream
also yields to the event loop about every 10 ms, so the caller can cancel it. Code
that blocks inside one step cannot be interrupted.

The first failure decides the outcome. It is recorded before the stream is closed, so
cleanup that then raises or runs out of time does not change its kind, its retry
permission or the partial items. Only the caller's own cancellation takes precedence.
A cleanup error decides the outcome only when nothing failed before it.

After any failure, both runtimes wait for the stream to close, but only for a limited
time: `RuntimeOptions.cleanupTimeoutMs` in TypeScript (default 1000 ms) and
`CLEANUP_GRACE_S` in Python (1 s). If the time runs out, the failure detail ends in
`cleanup_timed_out`. Cleanup is not cancelled then: it goes on, and its late result or
error is observed. A cancelled call still raises. In TypeScript the wait includes a
factory that has not yet returned its iterable; a late iterable is still closed. The
limit cannot force an uncooperative operation to stop.

Python closes the iterator in the operation's own task and context. When a timeout or
cancellation lands while a stream step is in flight, that step first gets
`CLEANUP_GRACE_S` to settle before it is cancelled, so a generator already running its
own finalizer is not interrupted. A step that is still running after the grace is
cancelled. The limit for the cleanup that follows comes on top, so such a call returns
at most about two graces later. Closing the event loop ends cleanup that is still
running. In both runtimes, a stream that ended without a failure waits for its cleanup
until the deadline, and without a deadline until it is cancelled.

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
