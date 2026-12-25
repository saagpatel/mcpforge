"""The vendored Python resolver must stay aligned with the shared contract."""

import asyncio

import pytest

from mcpforge.contracts import FailureContract, resolve_outcome
from mcpforge.failure.runtime_py import resolve_failure


@pytest.mark.parametrize(
    "kind",
    ["timeout", "malformed", "cancelled", "upstream_error", "cursor_expired", "page_shifted"],
)
@pytest.mark.parametrize("retryable", [False, True])
@pytest.mark.parametrize("partial_result_allowed", [False, True])
@pytest.mark.parametrize("have_partial", [False, True])
def test_contract_resolver_parity(kind, retryable, partial_result_allowed, have_partial):
    contract = FailureContract(retryable=retryable, partial_result_allowed=partial_result_allowed)
    detail = "fixture detail"
    expected = resolve_outcome(contract, kind, have_partial, detail).model_dump(exclude_none=True)
    actual = resolve_failure(contract.model_dump(), kind, have_partial, detail)
    assert actual == expected


@pytest.mark.asyncio
async def test_runtime_caller_cancellation_records_releases_and_reraises():
    contract = {"retryable": True, "partial_result_allowed": True}
    upstream = {
        "response_schema": {"type": "object"},
        "script": [{"hang": True}],
    }
    task = asyncio.create_task(resolve_call(upstream, contract))
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert upstream["_released"] is True
    assert upstream["_cancelled_outcome"] == {
        "status": "failed",
        "failure": {
            "kind": "cancelled",
            "retryable": False,
            "partial_result": False,
            "detail": "upstream cancelled",
        },
        "items": [],
    }


async def resolve_call(upstream, contract):
    from mcpforge.failure.runtime_py import call_upstream

    return await call_upstream(upstream, contract, 0.05)


@pytest.mark.asyncio
async def test_runtime_timeout_is_deterministic_and_releases_upstream():
    from mcpforge.failure.runtime_py import call_upstream

    upstream = {"response_schema": {}, "script": [{"hang": True}]}
    result = await call_upstream(
        upstream,
        {"retryable": True, "partial_result_allowed": False},
        0.001,
    )
    assert result["failure"]["kind"] == "timeout"
    assert result["failure"]["retryable"] is True
    assert upstream["_released"] is True


@pytest.mark.asyncio
async def test_runtime_schema_subset_checks_nested_required_items_and_enum():
    from mcpforge.failure.runtime_py import call_upstream

    upstream = {
        "response_schema": {
            "type": "object",
            "required": ["records"],
            "properties": {
                "records": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "required": ["state"],
                        "properties": {"state": {"enum": ["ok", "done"]}},
                    },
                }
            },
        },
        "script": [{"emit": {"records": [{"state": "bad"}]}}],
    }
    result = await call_upstream(
        upstream,
        {"retryable": False, "partial_result_allowed": False},
        0.05,
    )
    assert result["failure"]["kind"] == "malformed"
    assert result["items"] == []
