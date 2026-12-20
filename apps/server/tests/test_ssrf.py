"""SSRF guard tests (Phase 2 security hardening).

Every remote MCP URL is validated before any connection: private ranges,
loopback, link-local (incl. the cloud metadata IPs), unspecified, reserved and
IPv4-mapped forms are refused; literal-IP integer forms (decimal/octal/hex)
cannot bypass the filter; public URLs pass.
"""

from __future__ import annotations

import pytest

from ovo_server.services.ssrf import (
    SsrfRefusedError,
    is_safe_headers,
    validate_mcp_url,
)


def _resolver_returning(*ips: str):
    def _resolver(hostname: str) -> list[str]:
        return list(ips)

    return _resolver


# -- scheme ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "url",
    [
        "ftp://files.example.com/mcp",
        "file:///etc/passwd",
        "gopher://evil.example/",
        "",
        "not-a-url",
    ],
)
def test_bad_scheme_or_url_refused(url: str) -> None:
    with pytest.raises(SsrfRefusedError):
        validate_mcp_url(url)


# -- literal IPs -------------------------------------------------------------------------


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1:8080/mcp",  # loopback v4
        "http://10.0.0.5/mcp",  # private 10/8
        "http://172.16.4.7/mcp",  # private 172.16/12
        "http://192.168.1.10/mcp",  # private 192.168/16
        "http://169.254.169.254/latest/meta-data/",  # AWS metadata
        "http://100.64.1.1/mcp",  # CGNAT
        "http://0.0.0.0/mcp",  # unspecified
        "http://[::1]/mcp",  # loopback v6
        "http://[fd00:ec2::254]/mcp",  # AWS metadata v6
        "http://[fe80::1]/mcp",  # link-local v6
        "http://2130706433/mcp",  # decimal loopback (bypass attempt)
        "http://0x7f000001/mcp",  # hex loopback (bypass attempt)
        "http://[::ffff:127.0.0.1]/mcp",  # IPv4-mapped loopback
        "http://[::ffff:10.0.0.1]/mcp",  # IPv4-mapped private
    ],
)
def test_internal_addresses_refused(url: str) -> None:
    with pytest.raises(SsrfRefusedError):
        validate_mcp_url(url)


@pytest.mark.parametrize(
    "url",
    [
        "http://8.8.8.8/mcp",
        "https://93.184.216.34/mcp",
        "https://mcp.example.com/v1",  # resolver seam: public
    ],
)
def test_public_addresses_accepted(url: str) -> None:
    resolver = _resolver_returning("93.184.216.34")
    validated = validate_mcp_url(url, resolver=resolver)
    assert validated.scheme in ("http", "https")


# -- resolved addresses ---------------------------------------------------------------------


def test_private_resolution_refused_even_if_host_is_public() -> None:
    """DNS can point a public hostname at a private address — still refused."""
    with pytest.raises(SsrfRefusedError):
        validate_mcp_url(
            "https://sneaky.example.com/mcp",
            resolver=_resolver_returning("93.184.216.34", "192.168.0.9"),
        )


def test_all_addresses_must_be_public() -> None:
    with pytest.raises(SsrfRefusedError):
        validate_mcp_url(
            "https://mixed.example.com/mcp",
            resolver=_resolver_returning("8.8.8.8", "127.0.0.1"),
        )


def test_empty_resolution_refused() -> None:
    with pytest.raises(SsrfRefusedError):
        validate_mcp_url("https://nx.example.com/mcp", resolver=_resolver_returning())


def test_resolver_failure_refused() -> None:
    def _boom(hostname: str) -> list[str]:
        raise OSError("dns down")

    with pytest.raises(SsrfRefusedError):
        validate_mcp_url("https://down.example.com/mcp", resolver=_boom)


def test_validated_url_shape() -> None:
    validated = validate_mcp_url(
        "https://mcp.example.com:8443/sse", resolver=_resolver_returning("93.184.216.34")
    )
    assert validated.scheme == "https"
    assert validated.port == 8443
    assert validated.path == "/sse"
    assert validated.host == "93.184.216.34"
    assert validated.ips == ("93.184.216.34",)


# -- header hygiene ---------------------------------------------------------------------------


def test_is_safe_headers_strips_sensitive() -> None:
    headers = {
        "Authorization": "Bearer secret",
        "X-API-Key": "key-secret",
        "Cookie": "session=abc",
        "X-Trace": "visible",
    }
    safe = is_safe_headers(headers)
    assert safe == {"X-Trace": "visible"}
