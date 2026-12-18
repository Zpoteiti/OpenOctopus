"""Shared detection for the main model's silent ``[NO_REPLY]`` decision."""

from __future__ import annotations

from typing import Any

NO_REPLY_TOKEN = "[NO_REPLY]"
NO_REPLY_CONTENT: list[dict[str, Any]] = [{"type": "text", "text": NO_REPLY_TOKEN}]


def is_no_reply_content(content: object) -> bool:
    """True only when the response is a single text block equal to [NO_REPLY]."""

    if not isinstance(content, (list, tuple)) or not content:
        return False
    texts: list[str] = []
    for block in content:
        if not isinstance(block, dict) or block.get("type") != "text":
            return False
        text = block.get("text")
        if not isinstance(text, str):
            return False
        texts.append(text)
    return "\n".join(texts).strip() == NO_REPLY_TOKEN
