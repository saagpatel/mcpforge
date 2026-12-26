"""Our calls against the real methods of the provider packages. A made-up transport answers.

Other tests replace the whole client, so they don't notice when a new package version
drops an argument that we pass.
"""

import asyncio
import json
from collections.abc import Callable
from typing import Any

import anthropic
import httpx
import openai
import pytest
from pydantic import BaseModel

from mcpforge.api_client import DEFAULT_MODEL, AnthropicClient
from mcpforge.openai_client import OpenAIClient


class Answer(BaseModel):
    name: str


def _message(asked: dict[str, Any], blocks: list[dict[str, Any]], stop: str) -> dict[str, Any]:
    return {
        "id": "msg_1",
        "type": "message",
        "role": "assistant",
        "model": asked["model"],
        "content": blocks,
        "stop_reason": stop,
        "stop_sequence": None,
        "usage": {"input_tokens": 1, "output_tokens": 1},
    }


def _events(message: dict[str, Any]) -> list[dict[str, Any]]:
    """The stream of a message: each block as a start, a delta and a stop."""
    events: list[dict[str, Any]] = [
        {"type": "message_start", "message": {**message, "content": [], "stop_reason": None}}
    ]
    for index, block in enumerate(message["content"]):
        kind = block["type"]
        empty = {"type": kind, kind: "", **({"signature": ""} if kind == "thinking" else {})}
        delta = {"type": f"{kind}_delta", kind: block[kind]}
        events += [
            {"type": "content_block_start", "index": index, "content_block": empty},
            {"type": "content_block_delta", "index": index, "delta": delta},
            {"type": "content_block_stop", "index": index},
        ]
    delta = {"stop_reason": message["stop_reason"], "stop_sequence": None}
    events.append({"type": "message_delta", "delta": delta, "usage": {"output_tokens": 1}})
    return [*events, {"type": "message_stop"}]


def _lines(events: list[dict[str, Any]]) -> str:
    return "".join(f"event: {event['type']}\ndata: {json.dumps(event)}\n\n" for event in events)


def _anthropic(request: httpx.Request) -> httpx.Response:
    asked = json.loads(request.content)
    structured = "output_config" in asked or "output_format" in asked
    blocks = [{"type": "text", "text": '{"name": "ok"}' if structured else "ok"}]
    message = _message(asked, blocks, "end_turn")
    if not asked.get("stream"):
        return httpx.Response(200, json=message)
    return httpx.Response(
        200, headers={"content-type": "text/event-stream"}, text=_lines(_events(message))
    )


def _openai(request: httpx.Request) -> httpx.Response:
    asked = json.loads(request.content)
    text = '{"name": "ok"}' if "text" in asked else "ok"
    part = {"type": "output_text", "text": text, "annotations": []}
    item = {
        "type": "message",
        "id": "m",
        "role": "assistant",
        "status": "completed",
        "content": [part],
    }
    response = {
        "id": "r",
        "object": "response",
        "created_at": 0,
        "model": asked["model"],
        "status": "completed",
        "output": [item],
        "parallel_tool_calls": True,
        "tool_choice": "auto",
        "tools": [],
    }
    return httpx.Response(200, json=response)


@pytest.fixture(params=["anthropic", "openai"])
def provider(request: pytest.FixtureRequest) -> tuple[Any, list[dict[str, Any]]]:
    asked: list[dict[str, Any]] = []

    def transport(answer: Callable[[httpx.Request], httpx.Response]) -> httpx.AsyncClient:
        def handle(received: httpx.Request) -> httpx.Response:
            asked.append(json.loads(received.content))
            return answer(received)

        return httpx.AsyncClient(transport=httpx.MockTransport(handle))

    client: Any
    if request.param == "anthropic":
        client = AnthropicClient(api_key="made-up", model=DEFAULT_MODEL)
        client._client = anthropic.AsyncAnthropic(
            api_key="made-up", http_client=transport(_anthropic)
        )
    else:
        client = OpenAIClient(api_key="made-up")
        client._client = openai.AsyncOpenAI(api_key="made-up", http_client=transport(_openai))
    return client, asked


async def test_every_call_fits_the_installed_package(
    provider: tuple[Any, list[dict[str, Any]]],
) -> None:
    client, asked = provider
    assert await client.generate("system", "user", temperature=0.0) == "ok"
    if isinstance(client, OpenAIClient):
        assert asked[-1]["temperature"] == 0.0
    else:  # the default model rejects it with a 400
        assert "temperature" not in asked[-1]
    assert await client.generate_json("system", "user", Answer) == Answer(name="ok")
    if isinstance(client, AnthropicClient):  # mcpforge offers no streaming with OpenAI
        assert "".join([text async for text in client.generate_stream("system", "user")]) == "ok"
        assert asked[-1]["stream"] is True


def _client(answer: Callable[[httpx.Request], httpx.Response]) -> tuple[AnthropicClient, list]:
    asked: list[dict[str, Any]] = []

    def handle(received: httpx.Request) -> httpx.Response:
        asked.append(json.loads(received.content))
        return answer(received)

    client = AnthropicClient(api_key="made-up")
    http = httpx.AsyncClient(transport=httpx.MockTransport(handle))
    client._client = anthropic.AsyncAnthropic(api_key="made-up", http_client=http)
    return client, asked


async def test_room_for_thinking_pushes_code_past_the_limit_that_needs_a_stream() -> None:
    """The SDK itself raises ValueError for a non-streamed max_tokens above 21,333."""
    client, asked = _client(_anthropic)
    assert await client.generate("system", "user", max_tokens=16384) == "ok"
    assert asked[-1]["max_tokens"] == 16384 + 16000 > 21_333 and asked[-1]["stream"] is True
    assert await client.generate_json("system", "user", Answer, max_tokens=8192) == Answer(
        name="ok"
    )
    assert asked[-1]["max_tokens"] == 8192 + 12000 < 21_333 and "stream" not in asked[-1]


@pytest.mark.parametrize(
    ("stop", "message"),
    [("max_tokens", "ran out of output room"), ("refusal", "declined")],
)
async def test_a_stop_before_the_end_is_an_error_and_no_half_answer(
    stop: str, message: str
) -> None:
    def answer(request: httpx.Request) -> httpx.Response:
        asked = json.loads(request.content)
        reply = _message(asked, [{"type": "text", "text": '{"name": "ha'}], stop)
        if not asked.get("stream"):
            return httpx.Response(200, json=reply)
        return httpx.Response(200, text=_lines(_events(reply)))

    client, _ = _client(answer)
    with pytest.raises(RuntimeError, match=message):
        await client.generate("system", "user")
    with pytest.raises(RuntimeError, match=message):
        await client.generate_json("system", "user", Answer)
    with pytest.raises(RuntimeError, match=message):
        [text async for text in client.generate_stream("system", "user")]


async def test_a_schema_failure_is_tried_once_more_and_json_comes_from_the_last_text() -> None:
    replies = iter(["schema_enforcement_failed", "schema_enforcement_failed", "end_turn"])

    def answer(request: httpx.Request) -> httpx.Response:
        stop = next(replies)
        blocks = [{"type": "text", "text": '{"na'}, {"type": "text", "text": '{"name": "ok"}'}]
        return httpx.Response(200, json=_message(json.loads(request.content), blocks, stop))

    client, asked = _client(answer)
    with pytest.raises(ValueError, match="twice"):
        await client.generate_json("system", "user", Answer)
    assert len(asked) == 2
    assert await client.generate_json("system", "user", Answer) == Answer(name="ok")


async def test_a_long_thinking_pause_is_no_stall() -> None:
    """No text arrives while the model thinks; the events of the stream still count."""

    class Slow(httpx.AsyncByteStream):
        def __init__(self, events: list[dict[str, Any]]) -> None:
            self._events = events

        async def __aiter__(self):
            for event in self._events:
                await asyncio.sleep(0.15)
                yield _lines([event]).encode()

    def answer(request: httpx.Request) -> httpx.Response:
        asked = json.loads(request.content)
        blocks = [{"type": "thinking", "thinking": "hm"}, {"type": "text", "text": "done"}]
        events = _events(_message(asked, blocks, "end_turn"))
        return httpx.Response(
            200, headers={"content-type": "text/event-stream"}, stream=Slow(events)
        )

    client, _ = _client(answer)
    # Two seconds of thinking events, each gap far below the timeout, and no text until the end.
    chunks = [t async for t in client.generate_stream("system", "user", chunk_timeout=0.5)]
    assert "".join(chunks) == "done"
    with pytest.raises(TimeoutError):
        [t async for t in client.generate_stream("system", "user", chunk_timeout=0.05)]
