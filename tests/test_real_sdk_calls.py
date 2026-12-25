"""Our calls against the real methods of the provider packages. A made-up transport answers.

Other tests replace the whole client, so they don't notice when a new package version
drops an argument that we pass.
"""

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


def _anthropic(request: httpx.Request) -> httpx.Response:
    asked = json.loads(request.content)
    text = '{"name": "ok"}' if "output_config" in asked or "output_format" in asked else "ok"
    message: dict[str, Any] = {
        "id": "msg_1",
        "type": "message",
        "role": "assistant",
        "model": asked["model"],
        "content": [{"type": "text", "text": text}],
        "stop_reason": "end_turn",
        "stop_sequence": None,
        "usage": {"input_tokens": 1, "output_tokens": 1},
    }
    if not asked.get("stream"):
        return httpx.Response(200, json=message)
    events = [
        {"type": "message_start", "message": {**message, "content": [], "stop_reason": None}},
        {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": text}},
        {"type": "content_block_stop", "index": 0},
        {
            "type": "message_delta",
            "delta": {"stop_reason": "end_turn", "stop_sequence": None},
            "usage": {"output_tokens": 1},
        },
        {"type": "message_stop"},
    ]
    lines = "".join(f"event: {event['type']}\ndata: {json.dumps(event)}\n\n" for event in events)
    return httpx.Response(200, headers={"content-type": "text/event-stream"}, text=lines)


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
    assert asked[-1]["temperature"] == 0.0
    assert await client.generate_json("system", "user", Answer) == Answer(name="ok")
    if isinstance(client, AnthropicClient):  # mcpforge offers no streaming with OpenAI
        assert "".join([text async for text in client.generate_stream("system", "user")]) == "ok"
        assert asked[-1]["stream"] is True
