"""Model router unit tests: multimodal normalization, usage dedup, retry.

Pure unit tests — no infrastructure required. They lock the Phase 1 model
layer contract: image normalization shapes, streaming cumulative-usage
correction and tenacity-backed transient-error retry.
"""

from __future__ import annotations

from typing import Any

import pytest
import tenacity

from ovo_server.agent.model_router import (
    StreamingUsageCorrector,
    _is_retryable,
    ainvoke_with_retry,
    merge_usage,
    normalize_message_content,
)

# -- multimodal normalization ---------------------------------------------------


def test_string_content_becomes_text_part() -> None:
    parts = normalize_message_content("hello")
    assert parts == [{"type": "text", "text": "hello"}]


def test_canonical_parts_pass_through() -> None:
    content = [
        {"type": "text", "text": "look:"},
        {"type": "image_url", "image_url": {"url": "https://x.example/i.png"}},
    ]
    assert normalize_message_content(content) == content


def test_image_dict_with_url_is_normalized() -> None:
    parts = normalize_message_content(
        [{"type": "image", "url": "https://x.example/i.png"}]
    )
    assert parts == [{"type": "image_url", "image_url": {"url": "https://x.example/i.png"}}]


def test_image_dict_with_base64_is_normalized() -> None:
    parts = normalize_message_content(
        [{"type": "image", "data": "aGVsbG8=", "mime_type": "image/png"}]
    )
    assert parts == [
        {"type": "image_url", "image_url": {"url": "data:image/png;base64,aGVsbG8="}}
    ]


def test_image_dict_with_bare_data_url_passes_through() -> None:
    url = "data:image/jpeg;base64,/9j/4AAQ"
    parts = normalize_message_content([{"type": "image", "data": url}])
    assert parts == [{"type": "image_url", "image_url": {"url": url}}]


def test_bytes_elements_become_data_urls() -> None:
    parts = normalize_message_content([b"\x89PNG"])
    assert parts[0]["type"] == "image_url"
    assert parts[0]["image_url"]["url"].startswith("data:image/png;base64,")


def test_mixed_content_normalizes_every_shape() -> None:
    parts = normalize_message_content(
        [
            "describe this:",
            {"type": "image", "data": "QUJD", "mime_type": "image/jpeg"},
            {"type": "text", "text": "thanks"},
        ]
    )
    assert parts[0] == {"type": "text", "text": "describe this:"}
    assert parts[1]["type"] == "image_url"
    assert parts[1]["image_url"]["url"] == "data:image/jpeg;base64,QUJD"
    assert parts[2] == {"type": "text", "text": "thanks"}


def test_unknown_dict_shape_is_preserved() -> None:
    exotic = {"type": "video", "video_url": {"url": "https://x/v.mp4"}}
    assert normalize_message_content([exotic]) == [exotic]


# -- streaming usage deduplication -----------------------------------------------


def test_usage_corrector_final_chunk_only() -> None:
    corrector = StreamingUsageCorrector()
    corrector.update(None)
    corrector.update(None)
    corrector.update({"input_tokens": 100, "output_tokens": 50, "total_tokens": 150})
    usage = corrector.final_usage()
    assert usage is not None
    assert usage["input_tokens"] == 100
    assert usage["output_tokens"] == 50
    assert usage["total_tokens"] == 150


def test_usage_corrector_cumulative_repeats_are_deduplicated() -> None:
    """Cumulative reporting in every chunk must NOT be summed."""
    corrector = StreamingUsageCorrector()
    for _ in range(5):
        corrector.update({"input_tokens": 100, "output_tokens": 20})
    corrector.update({"input_tokens": 100, "output_tokens": 80, "total_tokens": 180})
    usage = corrector.final_usage()
    assert usage is not None
    assert usage["input_tokens"] == 100  # not 500
    assert usage["output_tokens"] == 80  # not 280
    assert usage["total_tokens"] == 180


def test_usage_corrector_split_across_events() -> None:
    """Anthropic-style split: input at start, output at end."""
    corrector = StreamingUsageCorrector()
    corrector.update({"input_tokens": 42})
    corrector.update({"output_tokens": 17})
    usage = corrector.final_usage()
    assert usage is not None
    assert usage["input_tokens"] == 42
    assert usage["output_tokens"] == 17
    assert usage["total_tokens"] == 59


def test_usage_corrector_empty_stream_returns_none() -> None:
    corrector = StreamingUsageCorrector()
    corrector.update(None)
    assert corrector.final_usage() is None


def test_merge_usage_deduplicates() -> None:
    merged = merge_usage(
        [
            {"input_tokens": 10, "output_tokens": 5},
            {"input_tokens": 10, "output_tokens": 5},
            {"input_tokens": 10, "output_tokens": 9},
        ]
    )
    assert merged is not None
    assert merged["input_tokens"] == 10
    assert merged["output_tokens"] == 9
    assert merged["total_tokens"] == 19


# -- retry behaviour ---------------------------------------------------------------


class _FakeRateLimitError(Exception):
    """Named like the SDK exception so the classifier recognises it."""


_FakeRateLimitError.__name__ = "RateLimitError"


def test_retryable_classification() -> None:
    assert _is_retryable(_FakeRateLimitError("slow down"))
    assert _is_retryable(TimeoutError())
    assert _is_retryable(ConnectionResetError())
    assert not _is_retryable(ValueError("bad input"))


class _FlakyModel:
    """Duck-typed stand-in: fails ``fail_times`` times, then succeeds."""

    def __init__(self, fail_times: int) -> None:
        self.fail_times = fail_times
        self.calls = 0

    async def ainvoke(self, messages: Any, **kwargs: Any) -> str:
        self.calls += 1
        if self.calls <= self.fail_times:
            raise _FakeRateLimitError("rate limited")
        return "ok"


async def test_ainvoke_retries_transient_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ainvoke_with_retry.retry, "wait", tenacity.wait_none())  # type: ignore[attr-defined]
    model = _FlakyModel(fail_times=2)
    result = await ainvoke_with_retry(model, ["hello"])  # type: ignore[arg-type]
    assert result == "ok"
    assert model.calls == 3


async def test_ainvoke_raises_non_retryable_immediately() -> None:
    class _BadInputModel:
        calls = 0

        async def ainvoke(self, messages: Any, **kwargs: Any) -> str:
            type(self).calls += 1
            raise ValueError("malformed request")

    model = _BadInputModel()
    with pytest.raises(ValueError):
        await ainvoke_with_retry(model, ["hi"])  # type: ignore[arg-type]
    assert model.calls == 1


async def test_ainvoke_gives_up_after_max_attempts(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ainvoke_with_retry.retry, "wait", tenacity.wait_none())  # type: ignore[attr-defined]
    model = _FlakyModel(fail_times=10)
    with pytest.raises(_FakeRateLimitError):
        await ainvoke_with_retry(model, ["hello"])  # type: ignore[arg-type]
    assert model.calls == 4  # _RETRY_MAX_ATTEMPTS


# -- provider alias normalization (QA P0-1) ---------------------------------------


def test_normalize_provider_maps_common_aliases() -> None:
    from ovo_server.agent.model_router import normalize_provider

    assert normalize_provider("gemini") == "google_genai"
    assert normalize_provider("google") == "google_genai"
    assert normalize_provider("Gemini") == "google_genai"
    assert normalize_provider("  GEMINI  ") == "google_genai"
    assert normalize_provider("vertexai") == "google_vertexai"
    assert normalize_provider("claude") == "anthropic"
    # Canonical ids and unknown providers pass through (lowercased).
    assert normalize_provider("openai") == "openai"
    assert normalize_provider("anthropic") == "anthropic"
    assert normalize_provider("ollama") == "ollama"
    assert normalize_provider("Google_GenAI") == "google_genai"


def test_chat_model_from_config_normalizes_gemini_alias() -> None:
    """QA P0-1 regression: provider 'gemini' must build ChatGoogleGenerativeAI,
    never explode on the missing langchain-google-vertexai package."""
    from ovo_server.agent.model_router import chat_model_from_config
    from ovo_server.services.model_resolver import ResolvedModelConfig

    config = ResolvedModelConfig(
        source="team",
        provider="gemini",
        model_name="gemini-flash-latest",
        api_key="fake-key",
        base_url=None,
    )
    model = chat_model_from_config(config)
    assert type(model).__name__ == "ChatGoogleGenerativeAI"


def test_chat_model_from_config_missing_package_is_friendly() -> None:
    """A provider whose integration package is absent raises ModelBuildError
    with an actionable message (never a raw ImportError dead-end)."""
    from ovo_server.agent.model_router import (
        ModelBuildError,
        chat_model_from_config,
    )
    from ovo_server.services.model_resolver import ResolvedModelConfig

    config = ResolvedModelConfig(
        source="team",
        provider="google_vertexai",  # langchain-google-vertexai is NOT installed
        model_name="gemini-2.0-flash",
        api_key="fake-key",
        base_url=None,
    )
    with pytest.raises(ModelBuildError) as excinfo:
        chat_model_from_config(config)
    assert "google_vertexai" in str(excinfo.value)
    assert "install" in str(excinfo.value).lower()


def test_build_chat_model_respects_factory_slot() -> None:
    """The DI factory slot stays in front of the real construction path."""
    from ovo_server.agent.model_router import build_chat_model, set_model_factory
    from ovo_server.services.model_resolver import ResolvedModelConfig

    sentinel = object()
    set_model_factory(lambda config: sentinel)  # type: ignore[return-value]
    try:
        config = ResolvedModelConfig(
            source="team", provider="gemini", model_name="x", api_key=None, base_url=None
        )
        assert build_chat_model(config) is sentinel
    finally:
        set_model_factory(None)


def test_extract_message_text_strips_reasoning_blocks() -> None:
    """Regression: OpenAI Responses API reasoning blocks never leak into chat text."""
    from langchain_core.messages import AIMessage

    from ovo_server.agent.runtime import _chunk_text, extract_message_text

    msg = AIMessage(
        content=[
            {
                "id": "rs_123",
                "summary": [],
                "type": "reasoning",
                "content": [{"text": "Internal chain of thought.", "type": "reasoning_text"}],
                "status": "completed",
            },
            {"type": "text", "text": "创建好啦！", "annotations": [], "id": "msg_123"},
        ]
    )
    assert extract_message_text(msg) == "创建好啦！"
    assert _chunk_text(msg) == "创建好啦！"
    # Reasoning-only block produces empty string rather than Python list repr.
    reasoning_only = AIMessage(
        content=[{"type": "reasoning", "content": [{"type": "reasoning_text", "text": "hmm"}]}]
    )
    assert extract_message_text(reasoning_only) == ""
    assert _chunk_text(reasoning_only) == ""


def test_variant_kwargs_and_expanded_catalog() -> None:
    from ovo_server.agent.model_router import _variant_kwargs
    from ovo_server.services.model_catalog import get_model_catalog

    assert _variant_kwargs("openai_compatible", "xhigh", spec_provider="openai") == {
        "reasoning_effort": "xhigh"
    }
    assert _variant_kwargs("openai_compatible", "none", spec_provider="openai") == {
        "reasoning_effort": "none"
    }
    assert _variant_kwargs("openrouter", "max", spec_provider="openrouter") == {
        "reasoning": {"effort": "max"}
    }
    assert _variant_kwargs("openrouter", "none", spec_provider="openrouter") == {
        "reasoning": {"enabled": False}
    }
    assert _variant_kwargs("anthropic", "ultra", spec_provider="anthropic") == {
        "thinking": {"type": "enabled", "budget_tokens": 49152}
    }
    assert _variant_kwargs("anthropic", "none", spec_provider="anthropic") == {
        "thinking": {"type": "disabled"}
    }
    assert _variant_kwargs("google_genai", "high", spec_provider="google_genai") == {
        "thinking_budget": 16384
    }
    assert _variant_kwargs("google_genai", "none", spec_provider="google_genai") == {
        "thinking_budget": 0
    }

    provider_ids = {p["id"] for p in get_model_catalog().list_providers()}
    assert {
        "openai",
        "anthropic",
        "google_genai",
        "openrouter",
        "deepseek",
        "siliconflow",
        "groq",
        "xai",
        "zhipuai",
        "moonshotai-cn",
        "alibaba-cn",
        "openai_compatible",
    } <= provider_ids


async def test_tool_message_never_streams_or_leaks_into_token_delta() -> None:
    import uuid
    from types import SimpleNamespace

    from langchain_core.messages import AIMessageChunk, HumanMessage, SystemMessage, ToolMessage

    from ovo_server.agent.runtime import AgentRuntime, RunRequest, _chunk_text

    tool_msg = ToolMessage(
        content='<untrusted_data source="web_search">secret tool output</untrusted_data>',
        tool_call_id="call-1",
    )
    assert _chunk_text(tool_msg) == ""
    assert _chunk_text(HumanMessage(content="user prompt")) == ""
    assert _chunk_text(SystemMessage(content="sys prompt")) == ""

    published: list[dict[str, Any]] = []

    class _FakeAgent:
        async def astream(self, _inp: Any, _cfg: Any, **_kwargs: Any) -> Any:
            yield (tool_msg, {})
            yield (HumanMessage(content="echoed"), {})
            yield (AIMessageChunk(content="Hello "), {})
            yield (AIMessageChunk(content="world!"), {})

        async def aget_state(self, _cfg: Any) -> Any:
            return SimpleNamespace(interrupts=[], values={"messages": []})

    class _FakeRuntime(AgentRuntime):
        def __init__(self) -> None:
            pass

        async def _build_run_extras(
            self, _request: Any, *, model: Any = None, backend: Any = None
        ) -> tuple[str | None, list[Any], list[Any]]:
            return None, [], []

        def build_agent(self, *_args: Any, **_kwargs: Any) -> Any:
            return _FakeAgent()

        async def _publish(
            self, _subject: str, event: dict[str, Any], *, flush: bool = True
        ) -> None:
            published.append(event)

    req = RunRequest(
        team_id=uuid.uuid4(),
        session_id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        content="search test",
    )
    outcome = await _FakeRuntime()._run_impl(req, SimpleNamespace(), (), (), None)  # type: ignore[arg-type]

    deltas = [e["text"] for e in published if e["type"] == "token_delta"]
    assert deltas == ["Hello ", "world!"]
    assert outcome.final_text == "Hello world!"
    assert "untrusted_data" not in outcome.final_text


async def test_work_trace_streams_reasoning_and_tools_without_token_leak() -> None:
    import uuid
    from types import SimpleNamespace

    from langchain_core.messages import AIMessage, AIMessageChunk, ToolMessage

    from ovo_server.agent.runtime import (
        AgentRuntime,
        RunRequest,
        extract_reasoning_text,
    )

    assert (
        extract_reasoning_text(
            AIMessage(content="ok", additional_kwargs={"reasoning_content": "step 1"})
        )
        == "step 1"
    )
    assert (
        extract_reasoning_text(
            AIMessage(content=[{"type": "thinking", "thinking": "deep thought"}])
        )
        == "deep thought"
    )
    assert (
        extract_reasoning_text(
            AIMessage(
                content=[
                    {
                        "type": "reasoning",
                        "content": [{"type": "reasoning_text", "text": "plan A"}],
                    }
                ]
            )
        )
        == "plan A"
    )

    published: list[dict[str, Any]] = []

    class _TraceAgent:
        async def astream(self, _inp: Any, _cfg: Any, **_kwargs: Any) -> Any:
            yield (
                AIMessageChunk(
                    content="",
                    additional_kwargs={"reasoning_content": "Let me search."},
                ),
                {},
            )
            yield (
                AIMessageChunk(
                    content="",
                    tool_call_chunks=[
                        {"id": "tc-1", "name": "web_search", "args": '{"q": ', "index": 0}
                    ],
                ),
                {},
            )
            yield (
                AIMessageChunk(
                    content="",
                    tool_call_chunks=[{"id": "", "name": "", "args": '"ovo"}', "index": 0}],
                ),
                {},
            )
            yield (
                ToolMessage(
                    content='<untrusted_data source="web_search">Found OvO</untrusted_data>',
                    tool_call_id="tc-1",
                    name="web_search",
                ),
                {},
            )
            yield (AIMessageChunk(content="Done."), {})

        async def aget_state(self, _cfg: Any) -> Any:
            return SimpleNamespace(interrupts=[], values={"messages": []})

    class _FakeRuntime(AgentRuntime):
        def __init__(self) -> None:
            pass

        async def _build_run_extras(
            self, _request: Any, *, model: Any = None, backend: Any = None
        ) -> tuple[str | None, list[Any], list[Any]]:
            return None, [], []

        def build_agent(self, *_args: Any, **_kwargs: Any) -> Any:
            return _TraceAgent()

        async def _publish(
            self, _subject: str, event: dict[str, Any], *, flush: bool = True
        ) -> None:
            published.append(event)

    req = RunRequest(
        team_id=uuid.uuid4(),
        session_id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        content="search ovo",
    )
    outcome = await _FakeRuntime()._run_impl(req, SimpleNamespace(), (), (), None)  # type: ignore[arg-type]

    assert [e["text"] for e in published if e["type"] == "token_delta"] == ["Done."]
    assert [e["text"] for e in published if e["type"] == "reasoning_delta"] == ["Let me search."]
    assert any(e["type"] == "tool.call" and e["name"] == "web_search" for e in published)
    assert any(
        e["type"] == "tool.result" and e["result"] == "Found OvO" for e in published
    )
    assert outcome.trace == [
        {"kind": "reasoning", "text": "Let me search."},
        {
            "kind": "tool_call",
            "id": "tc-1",
            "name": "web_search",
            "args": {"q": "ovo"},
            "result": "Found OvO",
            "status": "done",
        },
    ]


