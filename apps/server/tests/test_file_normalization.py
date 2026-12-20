"""Path normalization unit tests — the structural fix for v1's empty-path 500.

Every file surface in v2 (device RPC, cloud workspace, REST browsing,
DeepAgents backends) funnels user-supplied paths through
``normalize_relative_path``; these tests pin its exact contract.
"""

from __future__ import annotations

import pytest

from ovo_server.services.file_paths import (
    PathEscapeError,
    join_relative,
    normalize_relative_path,
)


@pytest.mark.parametrize(
    "raw",
    [None, "", "   ", "/", "//", "./", "."],
)
def test_empty_and_root_paths_normalize_to_dot(raw: str | None) -> None:
    """The v1 500 cases: '' / None / '/' all become '.' (the root)."""
    assert normalize_relative_path(raw) == "."


def test_leading_slash_and_dot_segments_are_collapsed() -> None:
    assert normalize_relative_path("/docs/notes.txt") == "docs/notes.txt"
    assert normalize_relative_path("./docs/./notes.txt") == "docs/notes.txt"
    assert normalize_relative_path("docs//notes.txt") == "docs/notes.txt"


def test_internal_dot_dot_segments_pop_the_stack() -> None:
    assert normalize_relative_path("docs/../notes.txt") == "notes.txt"
    assert normalize_relative_path("a/b/../../c.txt") == "c.txt"


def test_escape_above_root_raises() -> None:
    with pytest.raises(PathEscapeError):
        normalize_relative_path("../secrets.txt")
    with pytest.raises(PathEscapeError):
        normalize_relative_path("a/../../out")


def test_whitespace_is_stripped() -> None:
    assert normalize_relative_path("  docs/notes.txt  ") == "docs/notes.txt"


def test_join_relative_root_and_nested() -> None:
    assert join_relative("/workspace", ".") == "/workspace"
    assert join_relative("/workspace", "docs/notes.txt") == "/workspace/docs/notes.txt"
    assert join_relative("workspaces/t1/", "./x.txt") == "workspaces/t1/x.txt"
    with pytest.raises(PathEscapeError):
        join_relative("/workspace", "../etc/passwd")
