"""The published examples are regenerated from the runtime."""

import json
from pathlib import Path

from mcpforge.failure.docs import (
    failure_docs_template,
    marked_example,
    render_examples,
    replace_marked_examples,
)

ROOT = Path(__file__).resolve().parents[2]


def test_docs_examples_match_runtime_output_byte_for_byte():
    docs = ROOT / "docs" / "FAILURE-SEMANTICS.md"
    actual = docs.read_text(encoding="utf-8")
    assert replace_marked_examples(actual) == actual
    examples = render_examples()
    assert examples
    assert all(marked_example(name, output) in actual for name, output in examples.items())
    assert failure_docs_template() == actual


def test_documented_mcp_results_report_failure_signalling():
    examples = render_examples()
    failed = json.loads(examples["failed_tool_result"])
    incomplete = json.loads(examples["incomplete_tool_result"])
    assert failed["isError"] is True
    assert failed["structuredContent"]["status"] == "failed"
    assert incomplete.get("isError", False) is False
    assert incomplete["structuredContent"]["status"] == "incomplete"
