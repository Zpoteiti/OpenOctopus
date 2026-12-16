"""Native SearXNG web_search tool with fair concurrency, singleflight, and TTL cache."""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from copy import deepcopy
from time import monotonic
from typing import Any, Literal

import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from openctopus_server.admission import AdmissionTimeoutError, KeyedAdmission
from openctopus_server.errors.codes import ErrorCode
from openctopus_server.errors.exceptions import NetworkError
from openctopus_server.http_client import get_shared_http_client
from openctopus_server.tools.base import Tool, ToolContext, ToolResult, ToolRoutingMode
from openctopus_server.tools.truncate import truncate_head

DEFAULT_MAX_RESULTS = 5
MAX_RESULTS_LIMIT = 10
MAX_OUTPUT_CHARS = 16_000
DEFAULT_TIMEOUT_SECONDS = 15.0
DEFAULT_CONNECT_TIMEOUT_SECONDS = 5.0
DEFAULT_CACHE_TTL_SECONDS = 300.0
DEFAULT_CACHE_MAX_ENTRIES = 512

_MAX_QUERY_CHARS = 500
_MAX_TITLE_CHARS = 200
_MAX_URL_CHARS = 500
_MAX_SNIPPET_CHARS = 400
_MAX_DATE_CHARS = 40

type SearchCategory = Literal["general", "news"]
type SearchTimeRange = Literal["day", "week", "month", "year"]
type _CacheKey = tuple[str, int, SearchTimeRange | None, SearchCategory]

WEB_SEARCH_SCHEMA: dict[str, Any] = {
    "name": "web_search",
    "description": (
        "Search public web pages via the configured SearXNG instance and return "
        "titles, URLs, and snippets. Pair with web_fetch to read a full page."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "query": {
                "type": "string",
                "minLength": 1,
                "maxLength": _MAX_QUERY_CHARS,
                "description": "Search query string.",
            },
            "maxResults": {
                "type": "integer",
                "minimum": 1,
                "maximum": MAX_RESULTS_LIMIT,
                "default": DEFAULT_MAX_RESULTS,
                "description": "Maximum number of unique URL results to return (1-10).",
            },
            "timeRange": {
                "type": "string",
                "enum": ["day", "week", "month", "year"],
                "description": "Optional recency filter.",
            },
            "category": {
                "type": "string",
                "enum": ["general", "news"],
                "default": "general",
                "description": "Search category.",
            },
        },
        "required": ["query"],
    },
}


class _WebSearchArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    query: str = Field(min_length=1, max_length=_MAX_QUERY_CHARS)
    max_results: int = Field(
        DEFAULT_MAX_RESULTS,
        alias="maxResults",
        ge=1,
        le=MAX_RESULTS_LIMIT,
    )
    time_range: SearchTimeRange | None = Field(default=None, alias="timeRange")
    category: SearchCategory = Field(default="general")

    @field_validator("query")
    @classmethod
    def _strip_non_blank_query(cls, value: str) -> str:
        stripped = " ".join(value.split())
        if not stripped:
            raise ValueError("query must not be blank")
        return stripped


class WebSearchTool(Tool):
    routing_mode = ToolRoutingMode.PURE_SERVER

    def __init__(
        self,
        *,
        base_url: str,
        admission: KeyedAdmission,
        transport: httpx.AsyncBaseTransport | None = None,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
        cache_ttl_seconds: float = DEFAULT_CACHE_TTL_SECONDS,
        cache_max_entries: int = DEFAULT_CACHE_MAX_ENTRIES,
    ) -> None:
        normalized = base_url.strip().rstrip("/")
        if not normalized:
            raise ValueError("SearXNG base URL must not be empty")
        self._base_url = normalized
        self._admission = admission
        self._transport = transport
        self._timeout_seconds = timeout_seconds
        self._cache_ttl_seconds = cache_ttl_seconds
        self._cache_max_entries = cache_max_entries
        self._cache: OrderedDict[_CacheKey, tuple[float, str]] = OrderedDict()
        self._inflight: dict[_CacheKey, asyncio.Task[str]] = {}

    def name(self) -> str:
        return "web_search"

    def schema(self) -> dict[str, Any]:
        return deepcopy(WEB_SEARCH_SCHEMA)

    def max_output_chars(self) -> int:
        return MAX_OUTPUT_CHARS

    async def execute(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        try:
            parsed = _WebSearchArgs.model_validate(args)
        except ValidationError as exc:
            return _error_result(
                ErrorCode.TOOL_INVALID_ARGS,
                f"Invalid web_search arguments: {exc}",
            )

        key = _cache_key(parsed)
        cached = self._read_cache(key)
        if cached is not None:
            return ToolResult(content=cached)

        task = self._inflight.get(key)
        if task is None:
            task = asyncio.create_task(
                self._fetch_and_cache(key=key, parsed=parsed, ctx=ctx),
                name="oo-web-search",
            )
            self._inflight[key] = task

            def _cleanup(done: asyncio.Task[str], *, cache_key: _CacheKey = key) -> None:
                if self._inflight.get(cache_key) is done:
                    self._inflight.pop(cache_key, None)
                if not done.cancelled():
                    done.exception()

            task.add_done_callback(_cleanup)

        try:
            content = await asyncio.shield(task)
            return ToolResult(content=content)
        except AdmissionTimeoutError:
            return _error_result(ErrorCode.NETWORK_TIMEOUT, "web_search admission timed out")
        except (TimeoutError, httpx.TimeoutException):
            return _error_result(ErrorCode.NETWORK_TIMEOUT, "web_search timed out")
        except NetworkError as exc:
            return _error_result(exc.code, exc.message)
        except httpx.HTTPError:
            return _error_result(
                ErrorCode.NETWORK_HTTP_ERROR,
                "web_search request failed: upstream search service is unavailable",
            )

    def _read_cache(self, key: _CacheKey) -> str | None:
        if self._cache_ttl_seconds <= 0 or self._cache_max_entries <= 0:
            return None
        entry = self._cache.get(key)
        if entry is None:
            return None
        expires_at, content = entry
        if expires_at <= monotonic():
            self._cache.pop(key, None)
            return None
        self._cache.move_to_end(key)
        return content

    def _write_cache(self, key: _CacheKey, content: str) -> None:
        if self._cache_ttl_seconds <= 0 or self._cache_max_entries <= 0:
            return
        self._cache[key] = (monotonic() + self._cache_ttl_seconds, content)
        self._cache.move_to_end(key)
        while len(self._cache) > self._cache_max_entries:
            self._cache.popitem(last=False)

    async def _fetch_and_cache(
        self,
        *,
        key: _CacheKey,
        parsed: _WebSearchArgs,
        ctx: ToolContext,
    ) -> str:
        params: dict[str, str] = {
            "q": parsed.query,
            "format": "json",
            "categories": parsed.category,
        }
        if parsed.time_range is not None:
            params["time_range"] = parsed.time_range

        timeout = httpx.Timeout(self._timeout_seconds, connect=DEFAULT_CONNECT_TIMEOUT_SECONDS)
        async with asyncio.timeout(self._timeout_seconds):
            async with self._admission.slot(ctx.user_id):
                # Re-check cache once inside the slot in case an earlier flight populated it.
                cached = self._read_cache(key)
                if cached is not None:
                    return cached

                if self._transport is not None:
                    async with httpx.AsyncClient(
                        transport=self._transport,
                        timeout=timeout,
                        follow_redirects=False,
                        trust_env=False,
                    ) as client:
                        response = await client.get(f"{self._base_url}/search", params=params)
                else:
                    client = get_shared_http_client()
                    response = await client.get(
                        f"{self._base_url}/search",
                        params=params,
                        timeout=timeout,
                    )

        if response.status_code != 200:
            raise NetworkError(
                ErrorCode.NETWORK_HTTP_ERROR,
                f"web_search received HTTP {response.status_code}",
            )
        try:
            payload = response.json()
        except ValueError as exc:
            raise NetworkError(
                ErrorCode.NETWORK_HTTP_ERROR,
                "web_search received invalid JSON from search service",
            ) from exc

        if not isinstance(payload, dict) or not isinstance(payload.get("results"), list):
            raise NetworkError(
                ErrorCode.NETWORK_HTTP_ERROR,
                "web_search received an unexpected response structure",
            )

        formatted, entry_count = _format_results(
            query=parsed.query,
            raw_results=payload["results"],
            max_results=parsed.max_results,
        )
        if entry_count == 0:
            unresponsive = payload.get("unresponsive_engines")
            if isinstance(unresponsive, list) and len(unresponsive) > 0:
                raise NetworkError(
                    ErrorCode.NETWORK_HTTP_ERROR,
                    "web_search returned no results because upstream search engines were unresponsive",
                )
            return formatted
        self._write_cache(key, formatted)
        return formatted


def _cache_key(args: _WebSearchArgs) -> _CacheKey:
    return (
        args.query.casefold(),
        args.max_results,
        args.time_range,
        args.category,
    )


def _clean_field(value: object, *, limit: int) -> str:
    if not isinstance(value, str):
        return ""
    collapsed = " ".join(value.split())
    if len(collapsed) <= limit:
        return collapsed
    return collapsed[: limit - 1].rstrip() + "…"


def _format_results(
    *,
    query: str,
    raw_results: list[Any],
    max_results: int,
) -> tuple[str, int]:
    seen_urls: set[str] = set()
    entries: list[str] = []

    for item in raw_results:
        if not isinstance(item, dict):
            continue
        url = _clean_field(item.get("url"), limit=_MAX_URL_CHARS)
        if not url or url in seen_urls:
            continue
        seen_urls.add(url)
        title = _clean_field(item.get("title"), limit=_MAX_TITLE_CHARS) or url
        snippet = _clean_field(item.get("content"), limit=_MAX_SNIPPET_CHARS)
        published = _clean_field(
            item.get("publishedDate") or item.get("pubdate"),
            limit=_MAX_DATE_CHARS,
        )

        index = len(entries) + 1
        lines = [f"{index}. **{title}**", f"   URL: {url}"]
        if published:
            lines.append(f"   Published: {published}")
        if snippet:
            lines.append(f"   Snippet: {snippet}")
        entries.append("\n".join(lines))
        if len(entries) >= max_results:
            break

    if not entries:
        return f'No web search results found for "{query}".', 0

    body = f'Search results for "{query}":\n\n' + "\n\n".join(entries)
    return truncate_head(body, MAX_OUTPUT_CHARS), len(entries)


def _error_result(code: ErrorCode, message: str) -> ToolResult:
    return ToolResult(
        content=f"[{code.value}] {message}",
        is_error=True,
        code=code,
    )
