from types import SimpleNamespace

from pydantic_ai import RunContext
from pydantic_ai.messages import (
    ModelRequest,
    ModelResponse,
    TextPart,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)
from pydantic_ai.models.function import FunctionModel
from pydantic_ai.tools import ToolDefinition
from pydantic_ai.usage import RunUsage
from pydantic_ai_harness.compaction import TieredCompaction
from pydantic_ai_harness.repair_tool_arguments import RepairToolArguments

from openctopus_server.chat.compaction_capability import ConfiguredCompaction, _file_read_key
from openctopus_server.provider.config import ProviderConfig


def _run_context() -> RunContext[str]:
    return RunContext(
        deps="run-1",
        model=FunctionModel(lambda _msgs, _info: "ok"),
        usage=RunUsage(),
    )


async def test_configured_compaction_builds_clean_tiered_capability() -> None:
    config = ProviderConfig(
        endpoint="https://provider.test",
        api_key="secret",
        model="m",
        max_output_tokens=4096,
        max_concurrent_requests=0,
        max_context_tokens=100_000,
        compaction_threshold_tokens=20_000,
        protocol="openai",
    )
    runtime = SimpleNamespace(
        _agent_runs={"run-1": SimpleNamespace(model_revision="rev-1")},
        _model_configurations={"rev-1": config},
    )
    capability = ConfiguredCompaction(runtime)  # type: ignore[arg-type]
    resolved = await capability.for_run(_run_context())

    assert isinstance(resolved, TieredCompaction)
    assert resolved.target_tokens == 80_000
    assert resolved.target_fraction is None
    assert len(resolved.tiers) == 4


def test_file_read_key_differentiates_ranges_and_locations() -> None:
    same_a = ToolCallPart("read_file", {"path": "a.py", "offset": 1, "limit": 50}, tool_call_id="1")
    same_b = ToolCallPart("read_file", {"path": "a.py", "offset": 1, "limit": 50}, tool_call_id="2")
    diff_slice = ToolCallPart("read_file", {"path": "a.py", "offset": 51, "limit": 50}, tool_call_id="3")
    diff_device = ToolCallPart("read_file", {"path": "a.py", "offset": 1, "limit": 50, "device": "laptop"}, tool_call_id="4")
    non_read = ToolCallPart("write_file", {"path": "a.py", "content": "hi"}, tool_call_id="5")
    malformed = ToolCallPart("read_file", "{bad json", tool_call_id="6")

    assert _file_read_key(same_a) is not None
    assert _file_read_key(same_a) == _file_read_key(same_b)
    assert _file_read_key(same_a) != _file_read_key(diff_slice)
    assert _file_read_key(same_a) != _file_read_key(diff_device)
    assert _file_read_key(non_read) is None
    assert _file_read_key(malformed) is None


async def test_tiered_compaction_dedupes_reads_without_calling_summarizer() -> None:
    config = ProviderConfig(
        endpoint="https://provider.test",
        api_key="secret",
        model="m",
        max_output_tokens=512,
        max_concurrent_requests=0,
        max_context_tokens=1_000,
        compaction_threshold_tokens=900,
        protocol="openai",
    )
    runtime = SimpleNamespace(
        _agent_runs={"run-1": SimpleNamespace(model_revision="rev-1")},
        _model_configurations={"rev-1": config},
    )
    resolved = await ConfiguredCompaction(runtime).for_run(_run_context())  # type: ignore[arg-type]

    large_file_body = "line\n" * 400
    messages = [
        ModelRequest([UserPromptPart("read file twice")]),
        ModelResponse([ToolCallPart("read_file", {"path": "foo.py"}, tool_call_id="call-1")]),
        ModelRequest([ToolReturnPart("read_file", large_file_body, tool_call_id="call-1")]),
        ModelResponse([ToolCallPart("read_file", {"path": "foo.py"}, tool_call_id="call-2")]),
        ModelRequest([ToolReturnPart("read_file", "latest version", tool_call_id="call-2")]),
        ModelResponse([TextPart("done")]),
    ]

    compacted = await resolved.compact(messages, _run_context())
    tool_returns = [
        part
        for msg in compacted
        if isinstance(msg, ModelRequest)
        for part in msg.parts
        if isinstance(part, ToolReturnPart)
    ]
    assert tool_returns[0].content == "[superseded file read]"
    assert tool_returns[1].content == "latest version"


async def test_repair_tool_arguments_fixes_malformed_json() -> None:
    repair = RepairToolArguments[str]()
    ctx = _run_context()
    call = ToolCallPart("read_file", '{"path": "a.py", trailing: }', tool_call_id="c1")
    tool_def = ToolDefinition(name="read_file", parameters_json_schema={"type": "object"})

    repaired = await repair.before_tool_validate(
        ctx,
        call=call,
        tool_def=tool_def,
        args='{"path": "a.py", ',
    )
    assert repaired == '{"path": "a.py"}'
