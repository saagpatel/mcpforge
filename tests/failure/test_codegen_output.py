"""Shell generation keeps existing files, distinct contracts and async callers safe."""

import asyncio
import json

import pytest

from mcpforge.contracts import FailureContract
from mcpforge.failure.codegen import generate_server
from mcpforge.failure.docs import EXAMPLE_NAMES, marked_example, render_examples
from mcpforge.failure.fixtures import SERVER_TYPES, load_upstreams, run_fixture
from mcpforge.models import ServerPlan, ToolDef


def _plan(*names, contracts=None):
    contracts = contracts or [None] * len(names)
    return ServerPlan(
        name="Output",
        description="Output probes",
        tools=[
            ToolDef(name=name, description="Probe", params=[], failure_contract=contract)
            for name, contract in zip(names, contracts, strict=True)
        ],
    )


@pytest.mark.parametrize("server_type", SERVER_TYPES)
def test_nonempty_destination_is_refused_unchanged(tmp_path, server_type):
    (tmp_path / "server.py").write_text("mine")
    with pytest.raises(FileExistsError, match="not empty"):
        generate_server(_plan("probe"), tmp_path, server_type)
    assert [path.name for path in tmp_path.iterdir()] == ["server.py"]
    assert (tmp_path / "server.py").read_text() == "mine"


@pytest.mark.parametrize("server_type", SERVER_TYPES)
def test_repeated_tool_names_are_refused_before_writing(tmp_path, server_type):
    plan = _plan(
        "list_items",
        "list_items",
        contracts=[
            FailureContract(retryable=False, partial_result_allowed=False),
            FailureContract(retryable=True, partial_result_allowed=True),
        ],
    )
    with pytest.raises(ValueError, match="unique.*list_items"):
        generate_server(plan, tmp_path / "out", server_type)
    assert not (tmp_path / "out").exists()


@pytest.mark.parametrize("server_type", SERVER_TYPES)
def test_generation_works_inside_a_running_event_loop(tmp_path, server_type):
    async def generate():
        return generate_server(_plan("probe"), tmp_path / "async", server_type)

    from_async = asyncio.run(generate())
    from_sync = generate_server(_plan("probe"), tmp_path / "sync", server_type)
    names = {path.relative_to(from_sync) for path in from_sync.rglob("*") if path.is_file()}
    assert names == {
        path.relative_to(from_async) for path in from_async.rglob("*") if path.is_file()
    }
    assert all((from_async / n).read_bytes() == (from_sync / n).read_bytes() for n in names)
    readme = (from_async / "README.md").read_text()
    examples = render_examples()
    assert set(examples) == set(EXAMPLE_NAMES)
    assert all(marked_example(name, text) in readme for name, text in examples.items())


def test_fixture_runs_share_a_parent_folder_without_replacing_files(tmp_path):
    upstream = load_upstreams()[0]
    (tmp_path / "server.py").write_text("mine")
    for _ in range(2):
        assert run_fixture("python-single", upstream, tmp_path) == upstream["expect"]
    assert (tmp_path / "server.py").read_text() == "mine"
    manifests = list(tmp_path.glob("*/failure_contracts.json"))
    assert len(manifests) == 2
    assert json.loads(manifests[0].read_text()) == {"fixture_tool": upstream["contract"]}
