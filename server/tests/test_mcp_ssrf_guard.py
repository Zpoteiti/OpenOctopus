from __future__ import annotations

from collections.abc import Awaitable, Callable

import httpx2 as httpx
import pytest

from openctopus_server.errors.codes import ErrorCode
from openctopus_server.errors.exceptions import ConfigError, NetworkError
from openctopus_server.mcp import net_guard
from openctopus_server.network_policy import compile_ssrf_policy

Resolver = Callable[[str, int], Awaitable[list[str]]]

DEFAULT_POLICY = compile_ssrf_policy(None)


@pytest.fixture
def real_policy(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(net_guard, "_POLICY", DEFAULT_POLICY)


def _static_resolver(mapping: dict[str, list[str]]) -> Resolver:
    async def resolve(hostname: str, port: int) -> list[str]:
        del port
        return list(mapping[hostname])

    return resolve


class _RecordingTransport(httpx.AsyncBaseTransport):
    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.closed = False

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return httpx.Response(200, content=b"ok")

    async def aclose(self) -> None:
        self.closed = True


@pytest.mark.asyncio
async def test_config_rejects_insecure_or_private_targets(real_policy: None) -> None:
    for url in (
        "http://localhost:8080/mcp",
        "http://127.0.0.1:8080/mcp",
        "https://127.0.0.1/mcp",
        "https://169.254.169.254/latest/meta-data",
        "https://[::1]/mcp",
        "https://10.0.0.1/mcp",
        "https://[fd00::1]/mcp",
    ):
        with pytest.raises(ConfigError) as blocked:
            await net_guard.enforce_personal_remote_target(url)
        assert blocked.value.code is ErrorCode.NETWORK_SSRF_BLOCKED, url

    with pytest.raises(ConfigError) as embedded_credentials:
        await net_guard.enforce_personal_remote_target("https://user:pass@mcp.example.com/mcp")
    assert embedded_credentials.value.code is ErrorCode.NETWORK_SSRF_BLOCKED


@pytest.mark.asyncio
async def test_config_rejects_dns_that_resolves_to_private(
    real_policy: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        net_guard,
        "_RESOLVER",
        _static_resolver({"mcp.internal.example": ["10.1.2.3", "93.184.216.34"]}),
    )
    with pytest.raises(ConfigError) as blocked:
        await net_guard.enforce_personal_remote_target("https://mcp.internal.example/mcp")
    assert blocked.value.code is ErrorCode.NETWORK_SSRF_BLOCKED


@pytest.mark.asyncio
async def test_config_accepts_public_https_target(
    real_policy: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        net_guard,
        "_RESOLVER",
        _static_resolver({"mcp.public.example": ["93.184.216.34"]}),
    )
    await net_guard.enforce_personal_remote_target(
        "https://mcp.public.example/mcp", label="Personal Remote MCP URL"
    )


@pytest.mark.asyncio
async def test_guard_disabled_keeps_loopback_fixtures_working(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(net_guard, "_POLICY", None)
    await net_guard.enforce_personal_remote_target("http://127.0.0.1:8080/mcp")


@pytest.mark.asyncio
async def test_runtime_transport_blocks_before_reaching_the_network(
    real_policy: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        net_guard,
        "_RESOLVER",
        _static_resolver({"metadata.example.com": ["169.254.169.254"]}),
    )
    inner = _RecordingTransport()
    guarded = net_guard.SsrfGuardedTransport(inner)

    with pytest.raises(NetworkError) as blocked:
        await guarded.handle_async_request(
            httpx.Request("GET", "https://metadata.example.com/latest/meta-data")
        )
    assert blocked.value.code is ErrorCode.NETWORK_SSRF_BLOCKED
    assert inner.requests == []

    monkeypatch.setattr(
        net_guard,
        "_RESOLVER",
        _static_resolver({"mcp.public.example": ["93.184.216.34"]}),
    )
    response = await guarded.handle_async_request(
        httpx.Request("GET", "https://mcp.public.example/mcp")
    )
    assert response.status_code == 200
    assert len(inner.requests) == 1

    await guarded.aclose()
    assert inner.closed is True
