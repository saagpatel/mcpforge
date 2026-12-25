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

The contract fixtures and the pagination examples preserve the normalized envelope as
structured content. Outcomes with `status: "failed"` set the MCP tool result's `isError`
flag; `incomplete` outcomes remain ordinary results with partial items and failure
details intact. Servers generated from a plan return the same envelope as an ordinary
result: a failure there shows in `status`, not in `isError`.

Only Python servers have this. Generated TypeScript servers don't, and there is no
TypeScript version of the runtime.

Tool names must be unique in a plan with failure contracts, because two tools with one
name would share a retry permission. `mcpforge generate` refuses such a plan before it
generates code, also in a dry run.

## What a call promises

`call_operation` runs the operation in the caller's own task, inside an anyio cancel scope
with a deadline. It adds the outcome envelope and these rules:

- **Deadline.** It covers the operation up to its last item. A value, an item, the end
  of a stream or an error that arrives at or after the deadline is a `timeout`, also when
  the operation held the event loop. No item is requested after the deadline. A stream
  whose items are always ready lets the event loop run about every 10 ms.
- **Kinds.** `json.JSONDecodeError`, `UnicodeDecodeError` and a value that doesn't match
  the schema are `malformed`. `TimeoutError` is `timeout`. Every other `Exception` is
  `upstream_error`, including a client library's own timeout class such as
  `httpx.TimeoutException`.
- **First failure.** The runtime closes a stream with `aclose()` after its last item, and
  the deadline no longer runs then. An error while closing decides the outcome only if
  nothing failed before.
- **Cancellation.** An `Exception` of the operation becomes an outcome. A `CancelledError`
  is passed on, never turned into an outcome, and so is everything else outside
  `Exception`, such as `GeneratorExit`, unless the client or the deadline cuts off the
  closing of the stream after it. When a client cancels a request, the call ends
  with that cancellation, whatever the operation does with it.

What it does not promise:

- **Cleanup that waits can be cut off,** by a client that cancels and by the deadline. Both
  cancel again at every `await`, not only once. So a generator's own `finally`, and
  `aclose()` after an interrupted step, stop at their first real wait. Put cleanup that has
  to finish, such as a rollback or an unlock, into a shield:

  ```python
  from anyio import CancelScope

  finally:
      with CancelScope(shield=True):
          await connection.rollback()
  ```

  anyio is installed with every generated server, because `mcp` needs it. Import it this
  way: the check of generated code asks for a review of every other import from anyio.
- **Cleanup has no time limit.** The call returns when the operation has ended and its
  stream is closed. Cleanup that hangs holds the call; behind a shield not even the client
  can end it. For a limit, use `move_on_after(5, shield=True)` from anyio.
- **A generator's own `finally` is part of its step.** An error it raises replaces the
  generator's earlier error.
- **Blocking code can't be interrupted.** Neither can an operation that ignores
  cancellation.
- **A plain asyncio cancellation can get lost** if the operation swallows it or raises an
  ordinary error instead, as in any asyncio code. MCP requests are not affected.
- **A synchronous generator is not a stream.** It counts as one value.
- **Context variables are not isolated.** What the operation sets stays set in the caller.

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
  "resultType": "complete",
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
  "resultType": "complete",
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
