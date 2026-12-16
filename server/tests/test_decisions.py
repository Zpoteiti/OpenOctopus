import json
from typing import Any

import httpx2
import pytest

from openctopus_server.provider.config import ProviderConfig
from openctopus_server.provider.decisions import (
    DECISION_MAX_REQUEST_BYTES,
    DecisionError,
    DecisionQuestion,
    decide_boolean_questions,
    generate_session_title,
)
from openctopus_server.provider.limiter import ProviderLimiter
from openctopus_server.provider.models import build_model


def _question(instructions: str = "Should this run?") -> DecisionQuestion:
    return DecisionQuestion(
        instructions=instructions,
        criteria={"run": "Due now.", "skip": "Not due."},
    )


def _config(protocol: str, model: str = "test-model") -> ProviderConfig:
    return ProviderConfig(
        endpoint="https://gateway.test",
        api_key="test-secret-key",
        model=model,
        max_output_tokens=2048,
        max_concurrent_requests=0,
        max_context_tokens=None,
        protocol=protocol,  # type: ignore[arg-type]
    )


async def test_openai_structured_boolean_decision_omits_thinking_and_ignores_reasoning() -> None:
    captured: list[dict[str, Any]] = []

    def respond(request: httpx2.Request) -> httpx2.Response:
        body = json.loads(request.content)
        captured.append(body)
        return httpx2.Response(
            200,
            json={
                "id": "chatcmpl-1",
                "object": "chat.completion",
                "created": 1,
                "model": "test-model",
                "choices": [
                    {
                        "index": 0,
                        "message": {
                            "role": "assistant",
                            "reasoning_content": "Let me analyze task_1 and task_2 carefully...",
                            "content": '{"task_1": true, "task_2": false}',
                        },
                        "finish_reason": "stop",
                    }
                ],
            },
        )

    config = _config("openai")
    client = httpx2.AsyncClient(transport=httpx2.MockTransport(respond))
    model = build_model(config, http_client=client)
    try:
        result = await decide_boolean_questions(
            model=model,
            config=config,
            limiter=ProviderLimiter(),
            state={"tasks": {"task_1": "check inbox", "task_2": "tomorrow check"}},
            questions={"task_1": _question(), "task_2": _question()},
        )
    finally:
        await client.aclose()

    assert result == {"task_1": True, "task_2": False}
    req = captured[0]
    assert "reasoning_effort" not in req
    assert "reasoning" not in req
    assert req["response_format"]["type"] == "json_schema"
    schema = req["response_format"]["json_schema"]["schema"]
    assert schema["properties"] == {
        "task_1": {"type": "boolean"},
        "task_2": {"type": "boolean"},
    }
    assert schema["required"] == ["task_1", "task_2"]
    assert schema["additionalProperties"] is False


async def test_anthropic_structured_boolean_decision_omits_thinking_and_ignores_thinking_blocks() -> None:
    captured: list[dict[str, Any]] = []

    def respond(request: httpx2.Request) -> httpx2.Response:
        body = json.loads(request.content)
        captured.append(body)
        return httpx2.Response(
            200,
            json={
                "id": "msg-1",
                "type": "message",
                "role": "assistant",
                "model": "test-model",
                "content": [
                    {"type": "thinking", "thinking": "Considering memory update..."},
                    {"type": "text", "text": '{"memory": true}'},
                ],
                "stop_reason": "end_turn",
                "usage": {"input_tokens": 10, "output_tokens": 5},
            },
        )

    config = _config("anthropic", model="claude-sonnet-4-6")
    client = httpx2.AsyncClient(transport=httpx2.MockTransport(respond))
    model = build_model(config, http_client=client)
    try:
        result = await decide_boolean_questions(
            model=model,
            config=config,
            limiter=ProviderLimiter(),
            state={"current_memory": "", "conversations": []},
            questions={"memory": _question("Should memory update?")},
        )
    finally:
        await client.aclose()

    assert result == {"memory": True}
    req = captured[0]
    assert "thinking" not in req
    assert req["output_config"]["format"]["type"] == "json_schema"
    assert req["output_config"]["format"]["schema"]["properties"] == {"memory": {"type": "boolean"}}


async def test_anthropic_custom_model_alias_uses_prompted_json_without_thinking() -> None:
    captured: list[dict[str, Any]] = []

    def respond(request: httpx2.Request) -> httpx2.Response:
        body = json.loads(request.content)
        captured.append(body)
        return httpx2.Response(
            200,
            json={
                "id": "msg-alias",
                "type": "message",
                "role": "assistant",
                "model": "custom-anthropic-alias",
                "content": [{"type": "text", "text": '{"memory": false}'}],
                "stop_reason": "end_turn",
                "usage": {"input_tokens": 10, "output_tokens": 5},
            },
        )

    config = _config("anthropic", model="custom-anthropic-alias")
    client = httpx2.AsyncClient(transport=httpx2.MockTransport(respond))
    model = build_model(config, http_client=client)
    try:
        result = await decide_boolean_questions(
            model=model,
            config=config,
            limiter=ProviderLimiter(),
            state={"current_memory": ""},
            questions={"memory": _question()},
        )
    finally:
        await client.aclose()

    assert result == {"memory": False}
    assert "output_config" not in captured[0]
    assert "thinking" not in captured[0]


async def test_falls_back_to_prompted_json_when_endpoint_rejects_json_schema() -> None:
    captured: list[dict[str, Any]] = []

    def respond(request: httpx2.Request) -> httpx2.Response:
        body = json.loads(request.content)
        captured.append(body)
        if "response_format" in body:
            return httpx2.Response(
                400,
                json={"error": {"message": "response_format json_schema is unsupported"}},
            )
        return httpx2.Response(
            200,
            json={
                "id": "chatcmpl-fallback",
                "object": "chat.completion",
                "created": 1,
                "model": "test-model",
                "choices": [
                    {
                        "index": 0,
                        "message": {
                            "role": "assistant",
                            "content": "```json\n{\"memory\": false}\n```",
                        },
                        "finish_reason": "stop",
                    }
                ],
            },
        )

    config = _config("openai")
    client = httpx2.AsyncClient(transport=httpx2.MockTransport(respond))
    model = build_model(config, http_client=client)
    try:
        result = await decide_boolean_questions(
            model=model,
            config=config,
            limiter=ProviderLimiter(),
            state={"current_memory": ""},
            questions={"memory": _question()},
        )
    finally:
        await client.aclose()

    assert result == {"memory": False}
    assert len(captured) == 2
    assert "response_format" in captured[0]
    assert "response_format" not in captured[1]


@pytest.mark.parametrize(
    "content",
    [
        "not json",
        "{}",
        '{"memory": true, "extra": false}',
        '{"memory": "true"}',
        '{"memory": 1}',
        "",
    ],
)
async def test_rejects_non_boolean_or_mismatched_keys(content: str) -> None:
    def respond(_request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(
            200,
            json={
                "id": "chatcmpl-bad",
                "object": "chat.completion",
                "created": 1,
                "model": "test-model",
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": content},
                        "finish_reason": "stop",
                    }
                ],
            },
        )

    config = _config("openai")
    client = httpx2.AsyncClient(transport=httpx2.MockTransport(respond))
    model = build_model(config, http_client=client)
    try:
        with pytest.raises(DecisionError) as exc:
            await decide_boolean_questions(
                model=model,
                config=config,
                limiter=ProviderLimiter(),
                state="s",
                questions={"memory": _question()},
            )
        assert exc.value.reason == "invalid_response"
    finally:
        await client.aclose()


async def test_rejects_oversized_state_without_calling_provider() -> None:
    def fail(_request: httpx2.Request) -> httpx2.Response:
        raise AssertionError("provider must not be called")

    config = _config("openai")
    client = httpx2.AsyncClient(transport=httpx2.MockTransport(fail))
    model = build_model(config, http_client=client)
    try:
        with pytest.raises(DecisionError) as exc:
            await decide_boolean_questions(
                model=model,
                config=config,
                limiter=ProviderLimiter(),
                state="x" * (DECISION_MAX_REQUEST_BYTES + 1),
                questions={"memory": _question()},
            )
        assert exc.value.reason == "input_limit"
    finally:
        await client.aclose()


async def test_generate_session_title_openai_and_anthropic_with_fallback() -> None:
    captured_openai: list[dict[str, Any]] = []

    def respond_openai(request: httpx2.Request) -> httpx2.Response:
        body = json.loads(request.content)
        captured_openai.append(body)
        return httpx2.Response(
            200,
            json={
                "id": "chatcmpl-title",
                "object": "chat.completion",
                "created": 1,
                "model": "test-model",
                "choices": [
                    {
                        "index": 0,
                        "message": {
                            "role": "assistant",
                            "reasoning_content": "Summarizing...",
                            "content": '{"title": "  检查路由器配置。  "}',
                        },
                        "finish_reason": "stop",
                    }
                ],
            },
        )

    config_oa = _config("openai")
    client_oa = httpx2.AsyncClient(transport=httpx2.MockTransport(respond_openai))
    try:
        title = await generate_session_title(
            model=build_model(config_oa, http_client=client_oa),
            config=config_oa,
            limiter=ProviderLimiter(),
            user_message="帮我检查一下我家路由器的配置吧",
            assistant_message="我先来侦查一下网关地址。",
        )
    finally:
        await client_oa.aclose()

    assert title == "检查路由器配置"
    assert captured_openai[0]["response_format"]["type"] == "json_schema"
    assert "reasoning_effort" not in captured_openai[0]

    captured_anthropic: list[dict[str, Any]] = []

    def respond_anthropic(request: httpx2.Request) -> httpx2.Response:
        body = json.loads(request.content)
        captured_anthropic.append(body)
        return httpx2.Response(
            200,
            json={
                "id": "msg-title",
                "type": "message",
                "role": "assistant",
                "model": "claude-sonnet-4-6",
                "content": [
                    {"type": "thinking", "thinking": "pick concise title"},
                    {"type": "text", "text": '{"title": "Router inspection guide"}'},
                ],
                "stop_reason": "end_turn",
                "usage": {"input_tokens": 10, "output_tokens": 6},
            },
        )

    config_an = _config("anthropic", model="claude-sonnet-4-6")
    client_an = httpx2.AsyncClient(transport=httpx2.MockTransport(respond_anthropic))
    try:
        title_an = await generate_session_title(
            model=build_model(config_an, http_client=client_an),
            config=config_an,
            limiter=ProviderLimiter(),
            user_message="How do I inspect my router config?",
        )
    finally:
        await client_an.aclose()

    assert title_an == "Router inspection guide"
    assert captured_anthropic[0]["output_config"]["format"]["type"] == "json_schema"
