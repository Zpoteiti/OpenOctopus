"""SSRF guard for user-owned (personal) Remote MCP endpoints.

A personal Remote MCP connection is owned by one user and executed inside the
Server process, so it must only reach public HTTPS endpoints. The guard is
applied twice:

* when a personal connection is saved, the endpoint URL and any OAuth issuer
  are rejected when they are plain HTTP, embed credentials, or resolve to a
  denylisted address (loopback, RFC1918, link-local/metadata, CGNAT, IPv6 ULA,
  documentation/test ranges, and the other ranges in ``DEFAULT_SSRF_DENYLIST``);
* at runtime every HTTP request the MCP client makes (transport connect, OAuth
  metadata discovery, dynamic client registration, token exchange/refresh, and
  revocation) is resolved and checked again immediately before the socket
  opens, which closes the DNS-rebinding window between save and first use.

Admin-managed organization Server connections and Device connections are out
of scope: they may intentionally target private networks.
"""

from __future__ import annotations

import ipaddress
from collections.abc import Awaitable, Callable
from urllib.parse import urlsplit

import httpx2 as httpx

from openctopus_server.cpu_pool import resolve_dns_async
from openctopus_server.errors.codes import ErrorCode
from openctopus_server.errors.exceptions import ConfigError, NetworkError
from openctopus_server.network_policy import SsrfPolicy, compile_ssrf_policy

Resolver = Callable[[str, int], Awaitable[list[str]]]

# ``None`` disables the guard. Production always runs with the default policy;
# the test suite overrides this module attribute so loopback fixtures keep
# working, while dedicated guard tests restore the real policy.
_POLICY: SsrfPolicy | None = compile_ssrf_policy(None)
_RESOLVER: Resolver = resolve_dns_async


async def enforce_personal_remote_target(
    url: str, *, label: str = "Personal Remote MCP endpoint"
) -> None:
    """Reject a personal MCP target that could reach a private network."""
    await _validate(url, runtime=False, label=label)


async def validate_personal_runtime_request(url: str) -> None:
    """Re-check one runtime HTTP request before it is sent to the network."""
    await _validate(url, runtime=True, label="Personal Remote MCP request")


def _error(runtime: bool, code: ErrorCode, message: str) -> ConfigError | NetworkError:
    return NetworkError(code, message) if runtime else ConfigError(code, message)


async def _validate(url: str, *, runtime: bool, label: str) -> None:
    policy = _POLICY
    if policy is None:
        return

    parsed = urlsplit(url)
    if (
        parsed.scheme != "https"
        or parsed.username is not None
        or parsed.password is not None
        or parsed.fragment
        or not parsed.hostname
    ):
        raise _error(
            runtime,
            ErrorCode.NETWORK_SSRF_BLOCKED,
            f"{label} must be a public HTTPS endpoint",
        )
    try:
        hostname = parsed.hostname.encode("idna").decode("ascii").rstrip(".").lower()
        port = parsed.port or 443
    except (UnicodeError, ValueError):
        raise _error(
            runtime,
            ErrorCode.NETWORK_SSRF_BLOCKED,
            f"{label} contains an invalid hostname or port",
        ) from None
    if not hostname:
        raise _error(
            runtime,
            ErrorCode.NETWORK_SSRF_BLOCKED,
            f"{label} must be a public HTTPS endpoint",
        )

    if policy.denies_host(hostname, port):
        raise _error(
            runtime,
            ErrorCode.NETWORK_SSRF_BLOCKED,
            f"{label} targets a blocked host",
        )

    try:
        literal_address = ipaddress.ip_address(hostname)
    except ValueError:
        literal_address = None

    if literal_address is not None:
        addresses = [str(literal_address)]
    else:
        try:
            addresses = await _RESOLVER(hostname, port)
        except (OSError, UnicodeError):
            raise _error(
                runtime,
                ErrorCode.NETWORK_DNS_FAILED
                if runtime
                else ErrorCode.CONFIG_VALIDATION_FAILED,
                f"{label} host could not be resolved",
            ) from None
        if not addresses:
            raise _error(
                runtime,
                ErrorCode.NETWORK_DNS_FAILED
                if runtime
                else ErrorCode.CONFIG_VALIDATION_FAILED,
                f"{label} host could not be resolved",
            )

    for address in addresses:
        try:
            parsed_address = ipaddress.ip_address(address)
        except ValueError:
            raise _error(
                runtime,
                ErrorCode.NETWORK_SSRF_BLOCKED,
                f"{label} resolved to an invalid address",
            ) from None
        if policy.denies_address(parsed_address, port):
            raise _error(
                runtime,
                ErrorCode.NETWORK_SSRF_BLOCKED,
                f"{label} resolves to a blocked address",
            )


class SsrfGuardedTransport(httpx.AsyncBaseTransport):
    """Validate every outgoing request of a personal Remote MCP client."""

    def __init__(self, inner: httpx.AsyncBaseTransport) -> None:
        self._inner = inner

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        await validate_personal_runtime_request(str(request.url))
        return await self._inner.handle_async_request(request)

    async def aclose(self) -> None:
        await self._inner.aclose()
