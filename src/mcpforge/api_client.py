"""Anthropic API client wrapper with retry logic.

MODEL POLICY: the default model thinks before it answers, and that counts toward
`max_tokens`. So every call gets room for thinking on top of what the caller asks for, and
anything above 21,333 `max_tokens` has to be streamed (the SDK refuses it otherwise).
Models from Claude 4.7 on reject `temperature`/`top_p`/`top_k` with a 400, so `temperature`
goes only to models that are known to accept it (see `_model_rejects_sampling`).
"""

import asyncio
import os
import random
import re
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any, TypeVar

import anthropic
import httpx
from pydantic import BaseModel, ValidationError

DEFAULT_MODEL = "claude-sonnet-5-6"

_T = TypeVar("_T")


class ModelError(ValueError):
    """A problem with the model's answer or the connection, worded for the person who runs it.

    A ValueError, so the command line shows its message instead of a traceback; the MCP tools
    turn it into a ToolError."""


# Error events that arrive inside a stream (HTTP 200) and are worth another try.
_RETRY_TYPES = ("overloaded_error", "api_error", "rate_limit_error")


def _error_type(exc: anthropic.APIStatusError) -> str:
    body = exc.body if isinstance(exc.body, dict) else {}
    inner = body.get("error")
    return str((inner if isinstance(inner, dict) else body).get("type", ""))


# Room for thinking, added to the caller's `max_tokens`. Thinking is billed as output and
# counts toward the limit; the migration guide says about 16,000 more for code and about
# twice the expected answer for structured output. A JSON answer stays under 21,333.
THINKING_ROOM_TEXT = 16000
THINKING_ROOM_JSON = 12000

# The only models that accept `temperature`: Claude 3.x, and Opus, Sonnet and Haiku 4 up to
# 4.6. Everything newer or unknown gets none, because a 400 stops the whole run.
_MODEL_RE = re.compile(
    r"claude-(?:(?P<old>\d)(?:-\d)?-(?:opus|sonnet|haiku)"
    r"|(?:opus|sonnet|haiku)-(?P<major>\d+)(?:-(?P<minor>\d{1,2})(?!\d))?)"
)
_SAMPLING_CEILING = (4, 6)


def _model_rejects_sampling(model: str) -> bool:
    """True unless the model is known to accept temperature/top_p/top_k."""
    match = _MODEL_RE.search(model.lower())
    if match is None:
        return True
    if match["old"]:
        return False
    return (int(match["major"]), int(match["minor"] or 0)) > _SAMPLING_CEILING


_STREAM_FAILED = (
    "The answer from Anthropic broke off three times in a row ({what}). Nothing was used. "
    "Try again in a moment."
)


# Text is already out when a stream breaks, so there is no retry; but it is said plainly.
_STREAM_STOPPED = "The answer from Anthropic stopped with an error ({what}). Try again in a moment."


def _stop_problem(response: Any) -> str | None:
    """Say what is wrong if the model did not simply finish. Read before the content."""
    reason = getattr(response, "stop_reason", None)
    if reason == "max_tokens":
        used = getattr(getattr(response, "usage", None), "output_tokens", "?")
        return (
            f"The model ran out of output room ({used} tokens, thinking included) before it "
            "finished, so nothing was used. Try a shorter request or another model (--model)."
        )
    if reason == "refusal":
        details = getattr(response, "stop_details", None)
        category = getattr(details, "category", None)
        return (
            "The model declined this request"
            + (f" (category: {category})" if category else "")
            + ". Rephrase it, or choose another model (--model)."
        )
    return None


def _text(response: Any) -> str:
    """All text blocks, joined: thinking blocks come first and text can come in several."""
    texts = [b.text for b in response.content if getattr(b, "text", None) is not None]
    if not texts:
        raise RuntimeError("Anthropic response contained no text block")
    return "".join(texts)


class AnthropicClient:
    """Async wrapper around anthropic.AsyncAnthropic with exponential-backoff retry."""

    def __init__(
        self,
        api_key: str | None = None,
        model: str = DEFAULT_MODEL,
    ) -> None:
        resolved_key = api_key or os.environ.get("ANTHROPIC_API_KEY")
        if not resolved_key:
            raise ValueError(
                "Anthropic API key is required. "
                "Set the ANTHROPIC_API_KEY environment variable or pass api_key= explicitly."
            )
        self._model = model
        self._client = anthropic.AsyncAnthropic(api_key=resolved_key)
        self.input_tokens = 0  # totals of what the provider reported, for cost checks
        self.output_tokens = 0

    def __repr__(self) -> str:
        return f"AnthropicClient(model={self._model!r})"

    def _sampling_params(self, temperature: float) -> dict[str, float]:
        """``{"temperature": t}`` for models that accept it, else ``{}`` (avoids a 400)."""
        if _model_rejects_sampling(self._model):
            return {}
        return {"temperature": temperature}

    def _status_sentence(self, exc: anthropic.APIStatusError) -> ModelError | None:
        """A sentence for the two answers a person can fix; other statuses stay as they are."""
        if isinstance(exc, anthropic.AuthenticationError):
            return ModelError("Anthropic did not accept the API key. Check ANTHROPIC_API_KEY.")
        if isinstance(exc, anthropic.NotFoundError):
            return ModelError(
                f"This model isn't available: {self._model}. Choose another with --model."
            )
        return None

    async def _with_retry(self, operation: Callable[[], Awaitable[_T]]) -> _T:
        """Run an async provider call with exponential-backoff retry (3 attempts).

        Also retried: a connection that breaks in the middle of a streamed answer, and an
        overload or API error that arrives as an event inside the stream. Nothing of such an
        answer has been used, so another try is safe. They end in a sentence, not a raw error."""
        last_exc: Exception | None = None
        for attempt in range(3):
            try:
                return await operation()
            except (anthropic.RateLimitError, anthropic.APIConnectionError) as exc:
                last_exc = exc
                if attempt == 2:
                    raise
                await asyncio.sleep((2**attempt) + random.uniform(0.0, 1.0))
            except anthropic.APIStatusError as exc:
                last_exc = exc
                inside_stream = exc.status_code < 400 and _error_type(exc) in _RETRY_TYPES
                if (exc.status_code >= 500 or inside_stream) and attempt < 2:
                    await asyncio.sleep((2**attempt) + random.uniform(0.0, 1.0))
                    continue
                if inside_stream:
                    raise ModelError(_STREAM_FAILED.format(what=_error_type(exc))) from exc
                if sentence := self._status_sentence(exc):
                    raise sentence from exc
                raise
            except httpx.TransportError as exc:
                last_exc = exc
                if attempt == 2:
                    raise ModelError(_STREAM_FAILED.format(what=type(exc).__name__)) from exc
                await asyncio.sleep((2**attempt) + random.uniform(0.0, 1.0))
        raise RuntimeError("retry loop exited unexpectedly") from last_exc

    def _note_usage(self, response: Any) -> None:
        """Add up what the provider reports; thinking is part of the output tokens."""
        usage = getattr(response, "usage", None)
        self.input_tokens += getattr(usage, "input_tokens", 0) or 0
        self.output_tokens += getattr(usage, "output_tokens", 0) or 0

    async def generate(
        self,
        system_prompt: str,
        user_message: str,
        max_tokens: int = 8192,
        temperature: float = 0.0,
    ) -> str:
        """Send a message and return the text response.

        ``temperature`` goes only to models that accept it. The call has room for thinking
        on top of ``max_tokens``, so it is streamed (the SDK refuses a long one otherwise).
        Retries up to 3 times on transient provider errors.
        """

        async def ask() -> Any:
            async with self._client.messages.stream(
                model=self._model,
                max_tokens=max_tokens + THINKING_ROOM_TEXT,
                system=system_prompt,
                messages=[{"role": "user", "content": user_message}],
                **self._sampling_params(temperature),
            ) as stream:
                return await stream.get_final_message()

        response = await self._with_retry(ask)
        self._note_usage(response)
        if problem := _stop_problem(response):
            raise ModelError(problem)
        return _text(response)

    async def generate_json(
        self,
        system_prompt: str,
        user_message: str,
        response_model: type[BaseModel],
        max_tokens: int = 8192,
    ) -> BaseModel:
        """Generate a structured response validated against a Pydantic model.

        The schema is enforced provider-side. The stop reason is read before the JSON, which
        comes from the last text block. A rare `schema_enforcement_failed` is tried once more.
        """
        for attempt in range(2):
            response = await self._with_retry(
                lambda: self._client.messages.create(
                    model=self._model,
                    max_tokens=max_tokens + THINKING_ROOM_JSON,
                    system=system_prompt,
                    messages=[{"role": "user", "content": user_message}],
                    output_config={
                        "format": {
                            "type": "json_schema",
                            "schema": anthropic.transform_schema(response_model),
                        }
                    },
                )
            )
            self._note_usage(response)
            if problem := _stop_problem(response):
                raise ModelError(problem)
            if response.stop_reason == "schema_enforcement_failed" and attempt == 0:
                continue
            break
        if response.stop_reason == "schema_enforcement_failed":
            raise ModelError(
                f"Anthropic could not match the schema for {response_model.__name__} twice. "
                "Try again."
            )
        texts = [b.text for b in response.content if getattr(b, "text", None) is not None]
        try:
            return response_model.model_validate_json(texts[-1] if texts else "")
        except ValidationError as exc:
            raise ValueError(
                f"Anthropic returned no parseable structured output for {response_model.__name__}."
            ) from exc

    async def generate_stream(
        self,
        system_prompt: str,
        user_message: str,
        max_tokens: int = 16384,
        temperature: float = 0.2,
        chunk_timeout: float = 120.0,
    ) -> AsyncIterator[str]:
        """Stream text chunks as they arrive from the API.

        Yields str chunks. No retry — streaming connections are not retryable. While the
        model thinks no text arrives, so any event of the stream counts as a sign of life;
        TimeoutError if none comes within chunk_timeout seconds (the API can pause 30 s).
        """
        try:
            async with self._client.messages.stream(
                model=self._model,
                max_tokens=max_tokens + THINKING_ROOM_TEXT,
                system=system_prompt,
                messages=[{"role": "user", "content": user_message}],
                **self._sampling_params(temperature),
            ) as stream:
                events = stream.__aiter__()
                while True:
                    try:
                        event = await asyncio.wait_for(events.__anext__(), timeout=chunk_timeout)
                    except StopAsyncIteration:
                        break
                    except TimeoutError:
                        raise TimeoutError(
                            f"Streaming generation stalled — no data received for {chunk_timeout}s"
                        ) from None
                    if event.type == "text":
                        yield event.text
                final = await stream.get_final_message()
        except anthropic.APIStatusError as exc:
            if exc.status_code >= 400:  # a real status, as in generate
                if sentence := self._status_sentence(exc):
                    raise sentence from exc
                raise
            raise ModelError(_STREAM_STOPPED.format(what=_error_type(exc) or "error")) from exc
        except (httpx.TransportError, anthropic.APIError) as exc:
            raise ModelError(_STREAM_STOPPED.format(what=type(exc).__name__)) from exc
        self._note_usage(final)
        if problem := _stop_problem(final):
            raise ModelError(problem)
