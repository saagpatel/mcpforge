"""Updater: applies natural-language modification requests to existing MCP servers."""

import json
import os
from pathlib import Path

from mcpforge.api_client import AnthropicClient
from mcpforge.prompts import load_prompt
from mcpforge.utils import read_file, strip_code_fences


def _read(path: Path) -> bytes | None:
    try:
        content = read_file(path)
    except FileNotFoundError:
        return None
    if not os.access(path, os.W_OK):
        raise ValueError(f"{path} is write-protected. Make it writable to update it.")
    return content


def read_project(output_dir: Path) -> tuple[bytes, bytes | None]:
    """Return the bytes of server.py and, if there is one, of test_server.py."""
    server_code = _read(output_dir / "server.py")
    if server_code is None:
        raise FileNotFoundError(f"No server.py found in {output_dir}")
    return server_code, _read(output_dir / "test_server.py")


def _text(path: Path, data: bytes) -> str:
    """What the model sees: line ends as Python reads them in text files."""
    try:
        return data.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")
    except UnicodeDecodeError as exc:
        raise ValueError(f"{path} is not UTF-8 text: {exc}") from exc


def _unchanged(output_dir: Path, before: tuple[bytes, bytes | None]) -> bool:
    try:
        return read_project(output_dir) == before
    except FileNotFoundError:
        return False


async def update_server(
    output_dir: Path,
    request: str,
    client: AnthropicClient,
    current: tuple[bytes, bytes | None] | None = None,
) -> tuple[str, str]:
    """Apply a natural-language modification request to an existing server.

    Reads server.py (raises FileNotFoundError if missing), reads test_server.py
    if it exists, sends both to LLM with the modification request.
    Returns (updated_server_code, updated_test_code) — both with fences stripped.
    """
    current = current or read_project(output_dir)
    server_code = _text(output_dir / "server.py", current[0])
    test_code = _text(output_dir / "test_server.py", current[1] or b"")

    system_prompt = load_prompt("updater")
    user_message = json.dumps(
        {
            "request": request,
            "server_code": server_code,
            "test_code": test_code,
        }
    )

    raw = await client.generate(
        system_prompt=system_prompt,
        user_message=user_message,
        max_tokens=16384,
        temperature=0.1,
    )

    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError("Invalid provider response: expected a JSON object") from exc
    if not isinstance(data, dict) or not all(
        isinstance(data.get(key), str) for key in ("server_code", "test_code")
    ):
        raise ValueError("Invalid provider response: server_code and test_code must be strings")

    updated_server = strip_code_fences(data["server_code"])
    updated_tests = strip_code_fences(data["test_code"])
    if not updated_server:
        raise ValueError("Invalid provider response: server_code is empty")
    if test_code and not updated_tests:
        raise ValueError("Invalid provider response: empty test_code would erase existing tests")
    try:
        updated_server.encode("utf-8")
        updated_tests.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ValueError("Invalid provider response: code must be valid UTF-8") from exc
    if not _unchanged(output_dir, current):
        raise ValueError(
            "server.py or test_server.py changed while the model was answering. "
            "Nothing was written. Run the update again."
        )
    return updated_server, updated_tests
