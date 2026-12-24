"""Native SearXNG web_search and SSRF-safe web_fetch with trafilatura extraction."""

from __future__ import annotations

import html as html_lib
import re
from urllib.parse import urljoin

import httpx

from ovo_server.services.prompt_guard import wrap_untrusted_content
from ovo_server.services.ssrf import validate_mcp_url

_MAX_REDIRECTS = 5
_WS_RE = re.compile(r"\s+")


def _plain_fallback(html: str) -> str:
    if not html or not html.strip():
        return ""
    try:
        from lxml import html as lxml_html  # type: ignore[import-untyped]

        doc = lxml_html.fromstring(html)
        for bad in doc.xpath("//script|//style|//noscript"):
            parent = bad.getparent()
            if parent is not None:
                parent.remove(bad)
        return _WS_RE.sub(" ", doc.text_content()).strip()
    except Exception:  # noqa: BLE001 — malformed/empty fragment fallback
        return _WS_RE.sub(" ", html_lib.unescape(html)).strip()


async def run_web_search(
    query: str,
    *,
    searxng_url: str,
    max_results: int = 5,
    transport: httpx.AsyncBaseTransport | None = None,
) -> str:
    """Query a SearXNG instance and return prompt-guard-wrapped results."""
    validate_mcp_url(searxng_url, allow_private=True)
    endpoint = f"{searxng_url.rstrip('/')}/search"
    async with httpx.AsyncClient(timeout=8.0, transport=transport) as client:
        resp = await client.get(
            endpoint,
            params={"q": query, "format": "json"},
            headers={"Accept": "application/json"},
        )
        resp.raise_for_status()
        payload = resp.json()

    results = (payload.get("results") or [])[:max_results]
    if not results:
        return wrap_untrusted_content("web_search", f"No results for: {query}")

    lines: list[str] = []
    for idx, item in enumerate(results, start=1):
        title = str(item.get("title") or "").strip()
        url = str(item.get("url") or "").strip()
        snippet = str(item.get("content") or "").strip()[:400]
        lines.append(f"{idx}. {title}\n   URL: {url}\n   {snippet}")
    return wrap_untrusted_content("web_search", "\n\n".join(lines))


async def run_web_fetch(
    url: str,
    *,
    allow_private: bool = False,
    max_chars: int = 12_000,
    transport: httpx.AsyncBaseTransport | None = None,
) -> str:
    """SSRF-safe HTTP fetch with redirect re-validation and trafilatura extraction."""
    current = url.strip()
    max_bytes = 2 * 1024 * 1024
    async with httpx.AsyncClient(
        timeout=20.0,
        follow_redirects=False,
        transport=transport,
        headers={"User-Agent": "OpenOctopus/2.0"},
    ) as client:
        content_type = ""
        raw_bytes = b""
        encoding = "utf-8"
        for attempt in range(_MAX_REDIRECTS + 1):
            validate_mcp_url(current, allow_private=allow_private)
            async with client.stream("GET", current) as resp:
                if resp.status_code in (301, 302, 303, 307, 308):
                    loc = resp.headers.get("location")
                    if not loc or attempt == _MAX_REDIRECTS:
                        resp.raise_for_status()
                    current = urljoin(current, loc)
                    continue
                resp.raise_for_status()
                content_type = resp.headers.get("content-type", "").lower()
                encoding = resp.encoding or "utf-8"
                chunks: list[bytes] = []
                total = 0
                async for chunk in resp.aiter_bytes():
                    remaining = max_bytes - total
                    if remaining <= 0:
                        break
                    piece = chunk[:remaining]
                    chunks.append(piece)
                    total += len(piece)
                    if total >= max_bytes:
                        break
                raw_bytes = b"".join(chunks)
                break
        body_text = raw_bytes.decode(encoding, errors="replace")

    extracted: str | None = None
    if "html" in content_type or "<html" in body_text[:400].lower():
        try:
            import asyncio

            import trafilatura

            extracted = await asyncio.to_thread(
                trafilatura.extract,
                body_text,
                include_tables=True,
                include_links=True,
            )
        except Exception:  # noqa: BLE001 — fall back to plain text
            extracted = None
        if not extracted:
            extracted = _plain_fallback(body_text)
    else:
        extracted = body_text

    if len(extracted) > max_chars:
        extracted = extracted[:max_chars] + f"\n\n... [truncated at {max_chars} chars]"
    return wrap_untrusted_content("web_fetch", extracted or "(empty page)", url=current)
