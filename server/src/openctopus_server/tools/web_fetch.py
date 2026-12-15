import asyncio
import ipaddress
from collections.abc import Awaitable, Callable
from copy import deepcopy
from typing import Any, Literal, Protocol
from urllib.parse import SplitResult, urljoin, urlsplit, urlunsplit
from uuid import UUID

import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from openctopus_server.admission import AdmissionTimeoutError, KeyedAdmission
from openctopus_server.cpu_pool import resolve_dns_async
from openctopus_server.errors.codes import ErrorCode
from openctopus_server.errors.exceptions import NetworkError, ToolError
from openctopus_server.http_client import get_shared_http_client
from openctopus_server.network_policy import SsrfPolicy, compile_ssrf_policy
from openctopus_server.tools.base import Tool, ToolContext, ToolResult
from openctopus_server.tools.truncate import truncate_head

Resolver = Callable[[str, int], Awaitable[list[str]]]
PolicyLoader = Callable[[], Awaitable[SsrfPolicy]]

DEFAULT_MAX_CHARS = 50_000
MAX_RESPONSE_BYTES = 5_000_000
MAX_REDIRECTS = 10
CONNECT_TIMEOUT_SECONDS = 10.0
TOTAL_TIMEOUT_SECONDS = 30.0


class HtmlContentConverter(Protocol):
    async def parse_html(
        self,
        data: bytes,
        *,
        user_id: UUID,
        charset: str,
        base_url: str,
        mode: str,
        max_chars: int,
    ) -> str: ...


WEB_FETCH_SCHEMA: dict[str, Any] = {
    "name": "web_fetch",
    "description": (
        "Fetch a URL and extract readable content (HTML → markdown/text). "
        "Output is capped at maxChars (default 50 000). Works for most web pages "
        "and docs; may fail on login-walled or JS-heavy sites."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "url": {"type": "string", "description": "URL to fetch"},
            "extractMode": {
                "type": "string",
                "enum": ["markdown", "text"],
                "default": "markdown",
            },
            "maxChars": {
                "type": "integer",
                "minimum": 100,
                "maximum": DEFAULT_MAX_CHARS,
            },
        },
        "required": ["url"],
    },
}


class _WebFetchArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    url: str
    extract_mode: Literal["markdown", "text"] = Field("markdown", alias="extractMode")
    max_chars: int = Field(
        DEFAULT_MAX_CHARS,
        alias="maxChars",
        ge=100,
        le=DEFAULT_MAX_CHARS,
    )


class WebFetchTool(Tool):
    def __init__(
        self,
        *,
        web_admission: KeyedAdmission,
        content_converter: HtmlContentConverter,
        resolver: Resolver | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        policy_loader: PolicyLoader | None = None,
    ) -> None:
        self._web_admission = web_admission
        self._content_converter = content_converter
        self._resolver = resolver or _resolve_dns
        self._transport = transport
        self._policy_loader = policy_loader or _load_default_policy

    def name(self) -> str:
        return "web_fetch"

    def schema(self) -> dict[str, Any]:
        return deepcopy(WEB_FETCH_SCHEMA)

    def max_output_chars(self) -> int:
        return DEFAULT_MAX_CHARS

    async def execute(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        try:
            parsed_args = _WebFetchArgs.model_validate(args)
            _parse_target(parsed_args.url)
        except (ValidationError, ValueError) as exc:
            return _error_result(ErrorCode.TOOL_INVALID_ARGS, f"Invalid web_fetch arguments: {exc}")

        max_chars = parsed_args.max_chars
        timeout = httpx.Timeout(TOTAL_TIMEOUT_SECONDS, connect=CONNECT_TIMEOUT_SECONDS)
        try:
            async with asyncio.timeout(TOTAL_TIMEOUT_SECONDS):
                async with self._web_admission.slot(ctx.user_id):
                    policy = await self._policy_loader()
                    if self._transport is None:
                        text = await self._fetch(
                            get_shared_http_client(),
                            user_id=ctx.user_id,
                            url=parsed_args.url,
                            extract_mode=parsed_args.extract_mode,
                            max_chars=max_chars,
                            policy=policy,
                            timeout=timeout,
                        )
                    else:
                        async with httpx.AsyncClient(
                            transport=self._transport,
                            timeout=timeout,
                            follow_redirects=False,
                            trust_env=False,
                        ) as client:
                            text = await self._fetch(
                                client,
                                user_id=ctx.user_id,
                                url=parsed_args.url,
                                extract_mode=parsed_args.extract_mode,
                                max_chars=max_chars,
                                policy=policy,
                                timeout=timeout,
                            )
                    return ToolResult(content=truncate_head(text, max_chars))
        except AdmissionTimeoutError:
            return _error_result(ErrorCode.NETWORK_TIMEOUT, "web_fetch admission timed out")
        except ToolError as exc:
            return _error_result(exc.code, exc.message)
        except NetworkError as exc:
            return _error_result(exc.code, exc.message)
        except httpx.TimeoutException:
            return _error_result(ErrorCode.NETWORK_TIMEOUT, "web_fetch timed out")
        except TimeoutError:
            return _error_result(ErrorCode.NETWORK_TIMEOUT, "web_fetch timed out")
        except httpx.RequestError as exc:
            return _error_result(
                ErrorCode.NETWORK_HTTP_ERROR,
                f"web_fetch request failed: {exc}",
            )

    async def _fetch(
        self,
        client: httpx.AsyncClient,
        *,
        user_id: UUID,
        url: str,
        extract_mode: Literal["markdown", "text"],
        max_chars: int,
        policy: SsrfPolicy,
        timeout: httpx.Timeout,
    ) -> str:
        current_url = url
        for redirect_count in range(MAX_REDIRECTS + 1):
            response = await self._request_once(client, current_url, policy, timeout=timeout)
            if response.status_code in {301, 302, 303, 307, 308}:
                location = response.headers.get("location")
                await response.aclose()
                if location is None:
                    raise NetworkError(
                        ErrorCode.NETWORK_HTTP_ERROR,
                        "web_fetch redirect omitted the Location header",
                    )
                if redirect_count == MAX_REDIRECTS:
                    raise NetworkError(
                        ErrorCode.NETWORK_HTTP_ERROR,
                        "web_fetch exceeded the redirect limit",
                    )
                current_url = urljoin(current_url, location)
                continue

            if response.status_code >= 400:
                status = response.status_code
                await response.aclose()
                raise NetworkError(
                    ErrorCode.NETWORK_HTTP_ERROR,
                    f"web_fetch received HTTP {status}",
                )

            content_type = response.headers.get("content-type", "").lower()
            encoding = response.encoding or "utf-8"
            try:
                body = await _read_limited(response)
            finally:
                await response.aclose()
            if "text/html" in content_type or "application/xhtml+xml" in content_type:
                return await self._content_converter.parse_html(
                    body,
                    user_id=user_id,
                    charset=encoding,
                    base_url=current_url,
                    mode=extract_mode,
                    max_chars=max_chars,
                )
            return _decode(body, encoding)

        raise AssertionError("redirect loop terminated unexpectedly")

    async def _request_once(
        self,
        client: httpx.AsyncClient,
        url: str,
        policy: SsrfPolicy,
        *,
        timeout: httpx.Timeout,
    ) -> httpx.Response:
        target = _parse_target(url)
        if policy.denies_host(target.hostname, target.port):
            raise NetworkError(
                ErrorCode.NETWORK_SSRF_BLOCKED,
                f"Blocked target {target.hostname}",
            )
        connect_addresses = await self._resolve_and_validate(
            target.hostname,
            target.port,
            policy,
        )
        connect_address = connect_addresses[0]
        pinned_url = _pinned_url(target.parsed, connect_address, target.port)
        request = client.build_request(
            "GET",
            pinned_url,
            headers={
                "host": _host_header(target.hostname, target.port, target.parsed.scheme),
                "user-agent": "OpenOctopus/0.0.1 web_fetch",
                "accept": "text/html,text/plain,application/json,*/*",
                "accept-encoding": "identity",
            },
            timeout=timeout,
            extensions={"sni_hostname": target.hostname},
        )
        return await client.send(request, stream=True, follow_redirects=False)

    async def _resolve_and_validate(
        self,
        hostname: str,
        port: int,
        policy: SsrfPolicy,
    ) -> list[str]:
        try:
            addresses = await self._resolver(hostname, port)
        except (OSError, UnicodeError) as exc:
            raise NetworkError(
                ErrorCode.NETWORK_DNS_FAILED,
                f"Could not resolve {hostname}",
            ) from exc
        if not addresses:
            raise NetworkError(
                ErrorCode.NETWORK_DNS_FAILED,
                f"Could not resolve {hostname}",
            )

        parsed_addresses: list[str] = []
        for address in addresses:
            try:
                parsed = ipaddress.ip_address(address)
            except ValueError as exc:
                raise NetworkError(
                    ErrorCode.NETWORK_DNS_FAILED,
                    f"Resolver returned an invalid address for {hostname}",
                ) from exc
            if policy.denies_address(parsed, port):
                raise NetworkError(
                    ErrorCode.NETWORK_SSRF_BLOCKED,
                    f"Blocked address for {hostname}",
                )
            normalized = str(parsed)
            if normalized not in parsed_addresses:
                parsed_addresses.append(normalized)
        return parsed_addresses


class _Target:
    def __init__(self, parsed: SplitResult, hostname: str, port: int) -> None:
        self.parsed = parsed
        self.hostname = hostname
        self.port = port


def _parse_target(url: str) -> _Target:
    parsed = urlsplit(url)
    if parsed.scheme not in {"http", "https"}:
        raise ValueError("url must use http or https")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("url credentials are not supported")
    if parsed.hostname is None:
        raise ValueError("url must include a hostname")
    if "%" in parsed.hostname:
        raise ValueError("IPv6 zone identifiers are not supported")
    try:
        hostname = parsed.hostname.encode("idna").decode("ascii").rstrip(".").lower()
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
    except (UnicodeError, ValueError) as exc:
        raise ValueError("url hostname or port is invalid") from exc
    if not hostname:
        raise ValueError("url must include a hostname")
    return _Target(parsed, hostname, port)


async def _resolve_dns(hostname: str, port: int) -> list[str]:
    try:
        parsed = ipaddress.ip_address(hostname)
    except ValueError:
        return await resolve_dns_async(hostname, port)
    return [str(parsed)]


async def _load_default_policy() -> SsrfPolicy:
    return compile_ssrf_policy(None)


def _pinned_url(parsed: SplitResult, address: str, port: int) -> str:
    ip = ipaddress.ip_address(address)
    host = f"[{ip}]" if ip.version == 6 else str(ip)
    default_port = 443 if parsed.scheme == "https" else 80
    netloc = host if port == default_port else f"{host}:{port}"
    return urlunsplit((parsed.scheme, netloc, parsed.path or "/", parsed.query, ""))


def _host_header(hostname: str, port: int, scheme: str) -> str:
    try:
        parsed = ipaddress.ip_address(hostname)
    except ValueError:
        host = hostname
    else:
        host = f"[{parsed}]" if parsed.version == 6 else str(parsed)
    default_port = 443 if scheme == "https" else 80
    return host if port == default_port else f"{host}:{port}"


async def _read_limited(response: httpx.Response) -> bytes:
    content_encoding = response.headers.get("content-encoding", "").strip().lower()
    if content_encoding not in {"", "identity"}:
        raise NetworkError(
            ErrorCode.NETWORK_HTTP_ERROR,
            f"web_fetch does not support Content-Encoding: {content_encoding}",
        )

    body = bytearray()
    async for chunk in response.aiter_raw():
        remaining = MAX_RESPONSE_BYTES - len(body)
        if remaining <= 0:
            break
        body.extend(chunk[:remaining])
        if len(chunk) >= remaining:
            break
    return bytes(body)


def _decode(body: bytes, encoding: str) -> str:
    try:
        return body.decode(encoding, errors="replace")
    except LookupError:
        return body.decode("utf-8", errors="replace")


def _error_result(code: ErrorCode, message: str) -> ToolResult:
    return ToolResult(
        content=f"[{code.value}] {message}",
        is_error=True,
        code=code,
    )
