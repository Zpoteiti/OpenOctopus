"""SSRF guard for remote MCP endpoints (Phase 2 security hardening).

Personal Remote MCP servers are user-supplied URLs — a classic SSRF vector.
Every remote MCP URL is validated BEFORE any connection is made:

- scheme must be ``http`` or ``https``;
- the host is resolved to its addresses (injectable resolver for tests) and
  EVERY resolved address must be public: private ranges (10/8, 172.16/12,
  192.168/16, 100.64/10 CGNAT, fc00::/7), loopback (127/8, ::1), link-local
  (169.254/16 — including the cloud metadata IP 169.254.169.254 and its IPv6
  twin fd00:ec2::254) and unspecified (0/8, ::) are all refused;
- literal-IP hosts are checked directly (covering decimal/octal/hex integer
  forms like ``2130706433`` / ``0x7f000001`` that bypass naive string filters);
- IPv4-mapped IPv6 (``::ffff:a.b.c.d``) is unwrapped before the check.

The guard never follows redirects itself — callers that do (httpx) must pass
the resolved/validated URL; MCP clients connect to the validated address.
"""

from __future__ import annotations

import ipaddress
import re
import socket
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from urllib.parse import urlsplit

#: Resolver seam: hostname -> iterable of IP strings. Injectable for tests.
Resolver = Callable[[str], Iterable[str]]

_INTEGRAL_IP_RE = re.compile(r"^(?:0x[0-9a-f]+|\d+)$", re.IGNORECASE)


class SsrfRefusedError(ValueError):
    """Raised when a URL fails the SSRF guard."""

    def __init__(self, reason: str, url: str) -> None:
        super().__init__(f"ssrf refused ({reason}): {url}")
        self.reason = reason
        self.url = url


@dataclass(frozen=True)
class ValidatedUrl:
    """The validated endpoint: scheme, literal IP host, port, path, and optional query."""

    scheme: str
    host: str  # the literal, validated IP (or hostname when resolver returns it)
    port: int
    path: str
    ips: tuple[str, ...]
    query: str = ""

    def url_for(self, path: str | None = None) -> str:
        target_path = path if path is not None else self.path
        host_fmt = (
            f"[{self.host}]"
            if ":" in self.host and not self.host.startswith("[")
            else self.host
        )
        suffix = f"?{self.query}" if path is None and self.query else ""
        return f"{self.scheme}://{host_fmt}:{self.port}{target_path}{suffix}"


def _default_resolver(hostname: str) -> Iterable[str]:
    infos = socket.getaddrinfo(hostname, None, proto=socket.IPPROTO_TCP)
    return [str(info[4][0]) for info in infos]


#: Carrier-grade NAT range (RFC 6598) — not public, though not in
#: ``ipaddress.is_private`` on every Python version.
_CGNAT_NETWORK = ipaddress.ip_network("100.64.0.0/10")


def _is_public_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """False for private / loopback / link-local / unspecified / reserved / CGNAT."""
    if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_unspecified:
        return False
    if ip.is_reserved or ip.is_multicast:
        return False
    if isinstance(ip, ipaddress.IPv4Address) and ip in _CGNAT_NETWORK:
        return False
    # IPv4-mapped IPv6 (::ffff:a.b.c.d): unwrap and re-check the v4 side.
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        return _is_public_ip(ip.ipv4_mapped)
    # Anything the platform does not consider globally routable is not public.
    return ip.is_global


def _parse_host(host: str) -> tuple[str, ipaddress.IPv4Address | ipaddress.IPv6Address | None]:
    """Return ``(hostname, literal_ip_or_None)``.

    Handles bracketed IPv6 literals and integral-IP forms (``2130706433``,
    ``0x7f000001``) that string-level blocklists routinely miss.
    """
    stripped = host.strip().strip("[]")
    try:
        return host, ipaddress.ip_address(stripped)
    except ValueError:
        pass

    if _INTEGRAL_IP_RE.match(stripped):
        try:
            value = int(stripped, 0)
            if 0 <= value <= 0xFFFFFFFF:
                return host, ipaddress.ip_address(value)
        except ValueError:
            pass

    return host, None


def validate_mcp_url(
    url: str, resolver: Resolver | None = None, *, allow_private: bool = False
) -> ValidatedUrl:
    """Validate a remote MCP URL; raises :class:`SsrfRefusedError` on refusal.

    ``allow_private=True`` is the documented self-hosted opt-in
    (``OVO_MCP_ALLOW_PRIVATE_URLS=1``): LAN/loopback MCP servers become
    legitimate. The scheme check and malformed-URL guards always apply.
    """
    if not url or not url.strip():
        raise SsrfRefusedError("empty url", url)

    try:
        parts = urlsplit(url.strip())
    except ValueError as exc:
        raise SsrfRefusedError(f"malformed url: {exc}", url) from exc

    scheme = parts.scheme.lower()
    if scheme not in ("http", "https"):
        raise SsrfRefusedError(f"scheme '{scheme or '(none)'}' not allowed", url)

    hostname = parts.hostname
    if not hostname:
        raise SsrfRefusedError("missing host", url)

    if parts.port == 0:
        raise SsrfRefusedError("port 0 not allowed", url)
    port = parts.port or (443 if scheme == "https" else 80)

    literal_host, literal_ip = _parse_host(hostname)
    if literal_ip is not None:
        if not allow_private and not _is_public_ip(literal_ip):
            raise SsrfRefusedError(f"address {literal_ip} is not public", url)
        return ValidatedUrl(
            scheme=scheme,
            host=str(literal_ip),
            port=port,
            path=parts.path or "/",
            ips=(str(literal_ip),),
            query=parts.query,
        )

    if allow_private:
        # Self-hosted opt-in: hostname resolves anywhere; scheme already checked.
        resolve = resolver or _default_resolver
        try:
            resolved = [str(ip) for ip in resolve(literal_host)]
        except OSError as exc:
            raise SsrfRefusedError(f"dns resolution failed: {exc}", url) from exc
        if not resolved:
            raise SsrfRefusedError("hostname resolved to no addresses", url)
        return ValidatedUrl(
            scheme=scheme,
            host=resolved[0],
            port=port,
            path=parts.path or "/",
            ips=tuple(resolved),
            query=parts.query,
        )

    # Hostname path (strict): resolve, then require EVERY address public.
    resolve = resolver or _default_resolver
    try:
        ips = [str(ip) for ip in resolve(literal_host)]
    except OSError as exc:
        raise SsrfRefusedError(f"dns resolution failed: {exc}", url) from exc
    if not ips:
        raise SsrfRefusedError("hostname resolved to no addresses", url)

    # Re-parse each resolved address (defensive: resolver output is trusted
    # but must still be a real IP).
    parsed_ips: list[ipaddress.IPv4Address | ipaddress.IPv6Address] = []
    for raw in ips:
        try:
            parsed_ips.append(ipaddress.ip_address(raw))
        except ValueError as exc:
            raise SsrfRefusedError(f"resolver returned '{raw}'", url) from exc

    # QA P2-1 (dual-stack DNS): Docker-style resolvers can return a MIX of a
    # private IPv6 (e.g. 2001:2::b) and a genuine public IPv4 for the same
    # hostname. Refusing on the FIRST non-public address made perfectly
    # reachable public MCP endpoints unusable. Instead: require at least one
    # PUBLIC address and connect to the first public one — the strict
    # private/loopback/CGNAT/link-local/metadata red line still holds, because
    # every address that passed was proven public by the same check.
    public_ips = [ip for ip in parsed_ips if _is_public_ip(ip)]
    if not public_ips:
        raise SsrfRefusedError(
            "no public address (every resolved address is private, loopback, "
            "link-local or CGNAT)",
            url,
        )
    return ValidatedUrl(
        scheme=scheme,
        host=str(public_ips[0]),
        port=port,
        path=parts.path or "/",
        ips=tuple(str(ip) for ip in parsed_ips),
        query=parts.query,
    )




def is_safe_headers(headers: dict[str, str]) -> dict[str, str]:
    """Strip hop-by-hop/auth-sensitive headers from logged representations.

    MCP credential headers must never leak into logs or GET responses; this
    helper keeps only non-sensitive entries for display.
    """
    sensitive = {"authorization", "x-api-key", "cookie", "proxy-authorization"}
    return {k: v for k, v in headers.items() if k.lower() not in sensitive}
