from __future__ import annotations

import asyncio
from unittest.mock import Mock
from uuid import uuid4

import httpx

from openctopus_server.admission import KeyedAdmission
from openctopus_server.errors.codes import ErrorCode
from openctopus_server.tools.base import ToolContext
from openctopus_server.tools.registry import build_py4_registry
from openctopus_server.tools.result import UNTRUSTED_TOOL_RESULT_WARNING
from openctopus_server.tools.web_search import WebSearchTool
from openctopus_server.workspace.fs import WorkspaceFS
from openctopus_server.workspace.service import WorkspaceService


def _ctx(*, user_id=None) -> ToolContext:
    return ToolContext(user_id=user_id or uuid4(), session_id=uuid4())


def _admission(*, global_limit: int = 8, per_key_limit: int = 2, timeout_seconds: float = 2.0) -> KeyedAdmission:
    return KeyedAdmission(
        global_limit=global_limit,
        per_key_limit=per_key_limit,
        timeout_seconds=timeout_seconds,
    )


async def test_web_search_validates_arguments() -> None:
    tool = WebSearchTool(
        base_url="http://searxng.internal:8080",
        admission=_admission(),
        transport=httpx.MockTransport(lambda req: httpx.Response(200, json={"results": []})),
    )

    for bad_args in (
        {"query": "   "},
        {"query": "test", "maxResults": 11},
        {"query": "test", "timeRange": "decade"},
        {"query": "test", "category": "images"},
        {"query": "test", "unexpected": 1},
    ):
        result = await tool.execute(bad_args, _ctx())
        assert result.is_error is True
        assert result.code == ErrorCode.TOOL_INVALID_ARGS


async def test_web_search_formats_dedups_and_handles_empty_results() -> None:
    captured_params: list[dict[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured_params.append(dict(request.url.params))
        if request.url.params.get("q") == "empty":
            return httpx.Response(200, json={"results": []})
        return httpx.Response(
            200,
            json={
                "results": [
                    {
                        "title": "A" * 250,
                        "url": "https://example.com/a",
                        "content": "S" * 450,
                        "publishedDate": "2026-12-15T10:00:00",
                    },
                    {
                        "title": "Duplicate URL",
                        "url": "https://example.com/a",
                        "content": "Should be skipped",
                    },
                    {
                        "title": "Second Result",
                        "url": "https://example.com/b",
                        "content": "Useful snippet",
                    },
                    {
                        "title": "Third Result",
                        "url": "https://example.com/c",
                        "content": "Over maxResults=2",
                    },
                ]
            },
        )

    tool = WebSearchTool(
        base_url="http://searxng.internal:8080/",
        admission=_admission(),
        transport=httpx.MockTransport(handler),
    )

    result = await tool.execute(
        {"query": "OpenOctopus   docs", "maxResults": 2, "timeRange": "week", "category": "news"},
        _ctx(),
    )
    assert result.is_error is False
    text = str(result.content)
    assert "https://example.com/a" in text
    assert "https://example.com/b" in text
    assert "https://example.com/c" not in text
    assert "Duplicate URL" not in text
    assert "Published: 2026-12-15T10:00:00" in text
    assert "A" * 250 not in text
    assert "S" * 450 not in text
    assert captured_params[0] == {
        "q": "OpenOctopus docs",
        "format": "json",
        "categories": "news",
        "time_range": "week",
    }

    empty_result = await tool.execute({"query": "empty"}, _ctx())
    assert empty_result.is_error is False
    assert 'No web search results found for "empty".' in str(empty_result.content)


async def test_web_search_ttl_cache_and_singleflight_coalesce_requests() -> None:
    calls = 0
    started = asyncio.Event()
    release = asyncio.Event()

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        del request
        calls += 1
        started.set()
        await release.wait()
        return httpx.Response(
            200,
            json={
                "results": [
                    {
                        "title": "Coalesced",
                        "url": "https://example.com/coalesced",
                        "content": "Shared result",
                    }
                ]
            },
        )

    tool = WebSearchTool(
        base_url="http://searxng.internal:8080",
        admission=_admission(global_limit=2, per_key_limit=1),
        transport=httpx.MockTransport(handler),
        cache_ttl_seconds=60.0,
    )

    tasks = [
        asyncio.create_task(
            tool.execute({"query": "  Concurrent   Query " if idx % 2 == 0 else "concurrent query"}, _ctx())
        )
        for idx in range(5)
    ]
    await started.wait()
    release.set()
    results = await asyncio.gather(*tasks)

    assert calls == 1
    assert all(not r.is_error and "https://example.com/coalesced" in str(r.content) for r in results)

    # Subsequent hit uses TTL cache without hitting upstream again.
    cached = await tool.execute({"query": "CONCURRENT QUERY"}, _ctx())
    assert not cached.is_error
    assert calls == 1


async def test_web_search_errors_never_leak_internal_endpoint() -> None:
    secret_endpoint = "http://internal-searxng-secret.local:8888"

    failing_http = WebSearchTool(
        base_url=secret_endpoint,
        admission=_admission(),
        transport=httpx.MockTransport(lambda req: httpx.Response(503, text="blocked")),
    )
    http_res = await failing_http.execute({"query": "status"}, _ctx())
    assert http_res.is_error is True
    assert http_res.code == ErrorCode.NETWORK_HTTP_ERROR
    assert secret_endpoint not in str(http_res.content)

    bad_json = WebSearchTool(
        base_url=secret_endpoint,
        admission=_admission(),
        transport=httpx.MockTransport(lambda req: httpx.Response(200, text="<html>nope</html>")),
    )
    json_res = await bad_json.execute({"query": "badjson"}, _ctx())
    assert json_res.is_error is True
    assert json_res.code == ErrorCode.NETWORK_HTTP_ERROR
    assert secret_endpoint not in str(json_res.content)

    async def slow_handler(request: httpx.Request) -> httpx.Response:
        del request
        await asyncio.sleep(5)
        return httpx.Response(200, json={"results": []})

    busy_tool = WebSearchTool(
        base_url=secret_endpoint,
        admission=_admission(global_limit=2, per_key_limit=1, timeout_seconds=0.05),
        transport=httpx.MockTransport(slow_handler),
        timeout_seconds=1.0,
    )
    shared_user = uuid4()
    first = asyncio.create_task(busy_tool.execute({"query": "q1"}, _ctx(user_id=shared_user)))
    await asyncio.sleep(0.01)
    second = await busy_tool.execute({"query": "q2"}, _ctx(user_id=shared_user))
    first.cancel()
    await asyncio.gather(first, return_exceptions=True)

    assert second.is_error is True
    assert second.code == ErrorCode.NETWORK_TIMEOUT
    assert secret_endpoint not in str(second.content)


async def test_registry_dynamically_exposes_and_gates_web_search(pg_engine) -> None:
    registry = build_py4_registry(
        pg_engine,
        Mock(spec=WorkspaceService),
        Mock(spec=WorkspaceFS),
        searxng_url="http://searxng.internal:8080",
        transport=httpx.MockTransport(
            lambda req: httpx.Response(
                200,
                json={"results": [{"title": "Hit", "url": "https://example.org", "content": "ok"}]},
            )
        ),
    )

    enabled_schemas = registry.get_tool_schemas()
    enabled_names = [schema["name"] for schema in enabled_schemas]
    assert "web_search" in enabled_names
    web_search_schema = next(s for s in enabled_schemas if s["name"] == "web_search")
    assert "openoctopus_device" not in web_search_schema["input_schema"]["properties"]

    disabled_names = [
        schema["name"] for schema in registry.get_tool_schemas(disabled_tools=("web_search",))
    ]
    assert "web_search" not in disabled_names
    assert "web_fetch" in disabled_names

    allowed_result = await registry.execute(
        name="web_search",
        args={"query": "hello"},
        ctx=_ctx(),
    )
    assert allowed_result.is_error is False
    assert isinstance(allowed_result.content, list)
    assert allowed_result.content[0]["text"] == UNTRUSTED_TOOL_RESULT_WARNING
    assert "https://example.org" in allowed_result.content[1]["text"]

    blocked_result = await registry.execute(
        name="web_search",
        args={"query": "hello"},
        ctx=_ctx(),
        disabled_tools=("web_search",),
    )
    assert blocked_result.is_error is True
    assert blocked_result.code == ErrorCode.TOOL_NOT_ALLOWED


async def test_web_search_errors_and_skips_cache_when_engines_unresponsive() -> None:
    secret_endpoint = "http://internal-searxng-secret.local:8888"
    responses = iter(
        [
            httpx.Response(
                200,
                json={
                    "results": [],
                    "unresponsive_engines": [["duckduckgo", "access denied"]],
                },
            ),
            httpx.Response(
                200,
                json={
                    "results": [
                        {
                            "title": "Recovered Hit",
                            "url": "https://example.com/recovered",
                            "content": "Recovered snippet",
                        }
                    ]
                },
            ),
        ]
    )
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        del request
        calls += 1
        return next(responses)

    tool = WebSearchTool(
        base_url=secret_endpoint,
        admission=_admission(),
        transport=httpx.MockTransport(handler),
        cache_ttl_seconds=60.0,
    )

    first = await tool.execute({"query": "status check"}, _ctx())
    assert first.is_error is True
    assert first.code == ErrorCode.NETWORK_HTTP_ERROR
    assert "unresponsive" in str(first.content)
    assert secret_endpoint not in str(first.content)

    second = await tool.execute({"query": "status check"}, _ctx())
    assert calls == 2
    assert second.is_error is False
    assert "https://example.com/recovered" in str(second.content)


async def test_web_search_does_not_cache_empty_results() -> None:
    responses = iter(
        [
            httpx.Response(200, json={"results": []}),
            httpx.Response(
                200,
                json={
                    "results": [
                        {
                            "title": "Found Later",
                            "url": "https://example.com/later",
                            "content": "Later snippet",
                        }
                    ]
                },
            ),
        ]
    )
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        del request
        calls += 1
        return next(responses)

    tool = WebSearchTool(
        base_url="http://searxng.internal:8080",
        admission=_admission(),
        transport=httpx.MockTransport(handler),
        cache_ttl_seconds=60.0,
    )

    first = await tool.execute({"query": "ephemeral"}, _ctx())
    assert first.is_error is False
    assert 'No web search results found for "ephemeral".' in str(first.content)

    second = await tool.execute({"query": "ephemeral"}, _ctx())
    assert calls == 2
    assert second.is_error is False
    assert "https://example.com/later" in str(second.content)
