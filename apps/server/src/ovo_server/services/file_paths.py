"""File path normalization — the single fix for v1's classic empty-path 500.

v1's device file API blew up with a 500 whenever the client sent an empty
path ``""`` (or ``None``) for a directory listing. Every file surface in v2
(device RPC, cloud workspace, REST browsing, DeepAgents backends) funnels
user-supplied paths through :func:`normalize_relative_path` first:

- ``None`` / ``""`` / ``"   "`` / ``"/"`` / ``"."``  ->  ``"."`` (the root).
- ``"./a/./b"`` -> ``"a/b"`` (redundant segments collapsed).
- ``"../x"`` from the root -> ``PathEscapeError`` (mapped to 4xx / a protocol
  error result — never a 500).

The returned value is always a clean relative path with no leading ``/``,
no ``..`` segments and no empty segments, safe to join onto a workspace root
or an S3 key prefix.
"""

from __future__ import annotations


class PathEscapeError(ValueError):
    """A path tried to escape its root via ``..`` segments."""

    def __init__(self, path: str) -> None:
        super().__init__(f"path escapes the root: {path!r}")
        self.path = path


def normalize_relative_path(path: str | None) -> str:
    """Normalize a user/agent-supplied path to a safe relative path.

    ``None``, empty/whitespace-only strings and ``"/"`` all normalize to
    ``"."`` (the root) — the exact case that produced v1's 500. Redundant
    ``./`` and duplicate ``/`` segments are collapsed; ``..`` segments pop
    the accumulated stack and a ``..`` at the root raises :class:`PathEscapeError`.
    """
    if path is None:
        return "."
    if "\x00" in path:
        raise PathEscapeError(path)
    cleaned = path.strip().replace("\\", "/")
    if not cleaned:
        return "."

    cleaned = cleaned.lstrip("/")
    if not cleaned:
        return "."

    parts = cleaned.split("/")
    stack: list[str] = []
    for part in parts:
        if part in ("", "."):
            continue
        if part == "..":
            if not stack:
                raise PathEscapeError(path)
            stack.pop()
            continue
        stack.append(part)

    return "/".join(stack) if stack else "."


def join_relative(root: str, relative: str) -> str:
    """Join a normalized relative path onto a root (workspace dir or S3 prefix).

    ``relative == "."`` returns ``root`` unchanged.
    """
    normalized = normalize_relative_path(relative)
    if normalized == ".":
        return root
    return f"{root.rstrip('/')}/{normalized}"
