"""OpenCode-style lexical prefix suggestions for device ``exec`` approvals.

The parser extracts a safe, human-meaningful prefix only from clear, single
static commands (``git status``, ``docker ps``, ``ls -la``).  Anything that
hides the true command behind shell machinery is marked ``opaque`` and never
offers an "allow this prefix for the session" button:

- pipes ``|`` and chained commands ``&&`` / ``||`` / ``;`` / ``&``
- redirects ``>`` / ``<`` and heredocs ``<<``
- command substitution ``$(...)`` and backticks
- inline interpreter execution anywhere in the command line
  (``python -c``, ``python3 -c``, ``node -e``, ``bash -c``, ``sh -c``,
  ``zsh -c``, ``pwsh -c``, ``sudo python -c``, ``xargs bash -c``, ``eval``, …)

Prefix matching for session-wide approvals compares the leading token run of
a command against the approved prefix tokens, stopping at the first argument
that starts with ``-`` (so ``git status`` covers ``git status --short``).
"""

from __future__ import annotations

import re
import shlex
from dataclasses import dataclass
from typing import Literal

_OPAQUE_MARKERS = ("|", "&&", "||", ";", ">", "<", "$(", "`", "<<", "&")

_INLINE_INTERPRETERS = frozenset(
    {
        "python",
        "python2",
        "python3",
        "node",
        "deno",
        "bun",
        "bash",
        "sh",
        "zsh",
        "fish",
        "pwsh",
        "powershell",
    }
)

_INLINE_FLAGS = frozenset({"-c", "-e", "-ec", "-lc", "-ic"})

_BARE_EVALUATORS = frozenset({"eval", "exec"})

_COMMAND_SUBSTITUTION = re.compile(r"\$\(")


@dataclass(frozen=True)
class PrefixSuggestion:
    """The approval card's prefix affordance for one command."""

    kind: Literal["safe", "opaque"]
    prefix: str | None = None
    tokens: tuple[str, ...] = ()


def _basename(program: str) -> str:
    return program.rsplit("/", 1)[-1].lower()


def _tokenize(command: str) -> list[str] | None:
    try:
        return shlex.split(command)
    except ValueError:
        return None


def _is_opaque_structure(stripped: str) -> bool:
    if any(marker in stripped for marker in _OPAQUE_MARKERS):
        return True
    return _COMMAND_SUBSTITUTION.search(stripped) is not None


def suggest_prefix(command: str) -> PrefixSuggestion:
    """Return the prefix suggestion for one raw ``exec`` command string."""

    stripped = command.strip()
    if not stripped or _is_opaque_structure(stripped):
        return PrefixSuggestion(kind="opaque")

    tokens = _tokenize(stripped)
    if not tokens:
        return PrefixSuggestion(kind="opaque")

    # Any inline interpreter execution hides the real command in its argument.
    for index, token in enumerate(tokens):
        following = tokens[index + 1].lower() if index + 1 < len(tokens) else ""
        if _basename(token) in _INLINE_INTERPRETERS and following in _INLINE_FLAGS:
            return PrefixSuggestion(kind="opaque")

    program = _basename(tokens[0])
    if program in _BARE_EVALUATORS:
        return PrefixSuggestion(kind="opaque")

    prefix_tokens = [program]
    for token in tokens[1:]:
        if token.startswith("-"):
            break
        prefix_tokens.append(token)
        break

    return PrefixSuggestion(
        kind="safe",
        prefix=" ".join(prefix_tokens),
        tokens=tuple(prefix_tokens),
    )


def matches_approved_prefix(command: str, approved_tokens: tuple[str, ...]) -> bool:
    """True when ``command``'s leading token run starts with the approved prefix."""

    if not approved_tokens:
        return False
    stripped = command.strip()
    if _is_opaque_structure(stripped):
        return False
    tokens = _tokenize(stripped)
    if tokens is None or len(tokens) < len(approved_tokens):
        return False
    candidate = (_basename(tokens[0]), *tokens[1:])
    return candidate[: len(approved_tokens)] == approved_tokens
