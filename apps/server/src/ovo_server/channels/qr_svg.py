"""QR code to SVG data URI encoder backed by ``segno``."""

from __future__ import annotations

import io
from urllib.parse import quote

import segno


def render_qr_data_uri(content: str) -> str:
    """Encode content as an SVG data URI QR code (or pass through an existing data URI)."""
    if content.startswith("data:image/"):
        return content
    qr = segno.make(content, error="l")
    buf = io.BytesIO()
    qr.save(
        buf,
        kind="svg",
        xmldecl=False,
        scale=1,
        border=4,
        dark="#111111",
        light="#ffffff",
    )
    svg = buf.getvalue().decode("utf-8")
    return "data:image/svg+xml;utf8," + quote(svg, safe="")
