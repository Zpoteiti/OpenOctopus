"""M5 L2 conversation permission modes and durable HITL adjudication.

Strict layering: **L1 device capability deny > L2 conversation mode**. The
registry already hard-denies a disabled device capability before dispatch;
this module only decides whether an allowed call additionally needs a human
approval card (``request_review``), runs without one (``turbo``), or is
refused by the session mode (``read_only``).

Unattended trigger sources (Cron, Heartbeat) downgrade every ``ask`` to a
policy denial so no turn can ever hang waiting for a person who is not there.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Literal

from openctopus_server.chat.command_prefix import (
    PrefixSuggestion,
    matches_approved_prefix,
    suggest_prefix,
)
from openctopus_server.tools.file_results import CLIENT_FILE_MUTATIONS

PermissionMode = Literal["read_only", "request_review", "turbo"]

PERMISSION_MODES: frozenset[str] = frozenset({"read_only", "request_review", "turbo"})
DEFAULT_PERMISSION_MODE: PermissionMode = "request_review"

# Tools that suspend for human approval in request_review mode.
APPROVAL_TOOLS: frozenset[str] = frozenset({"exec", "delete_file", "delete_folder"})

# Tools refused outright in read_only mode (exec family + all file mutations).
READ_ONLY_BLOCKED_TOOLS: frozenset[str] = frozenset(
    {"exec", "write_stdin", *CLIENT_FILE_MUTATIONS}
)

# Trigger sources with no person present to answer an approval card.
UNATTENDED_CHANNELS: frozenset[str] = frozenset({"cron", "heartbeat"})

ApprovalVerdict = Literal[
    "auto_allowed",
    "approved_prefix",
    "approved_once",
    "needs_approval",
    "denied_read_only",
    "denied_unattended",
    "denied_by_user",
]


@dataclass(frozen=True)
class SessionToolPolicy:
    """The L2 policy loaded once per adjudication."""

    permission_mode: str = DEFAULT_PERMISSION_MODE
    approved_prefixes: tuple[tuple[str, ...], ...] = ()


@dataclass(frozen=True)
class ToolAdjudication:
    """The product-level decision for one tool call before dispatch."""

    verdict: ApprovalVerdict
    suggestion: PrefixSuggestion | None = None
    detail: str = ""


def load_policy_fields(
    permission_mode: object, approved_prefixes: object
) -> SessionToolPolicy:
    """Project a Session row into a validated L2 policy."""

    mode = permission_mode if isinstance(permission_mode, str) else ""
    if mode not in PERMISSION_MODES:
        mode = DEFAULT_PERMISSION_MODE
    prefixes: tuple[tuple[str, ...], ...] = ()
    if isinstance(approved_prefixes, list):
        collected = []
        for entry in approved_prefixes:
            if isinstance(entry, list) and entry and all(isinstance(t, str) for t in entry):
                collected.append(tuple(entry))
        prefixes = tuple(collected)
    return SessionToolPolicy(permission_mode=mode, approved_prefixes=prefixes)


def adjudicate_tool_call(
    *,
    policy: SessionToolPolicy,
    tool_name: str,
    tool_args: dict[str, Any],
    unattended: bool,
    device_exec_allowed: bool = True,
    judge_escalation: bool = False,
) -> ToolAdjudication:
    """Decide one tool call against the L2 session policy.

    ``device_exec_allowed`` reflects the L1 device switch for exec-family
    calls; when the device already denies execution, the call needs no
    approval card because the registry will hard-deny it (L1 > L2).
    ``judge_escalation`` marks a high-risk semantic verdict from the optional
    ToolCallJudge, which forces an approval card even in Turbo mode.
    """

    if tool_name not in APPROVAL_TOOLS and tool_name not in READ_ONLY_BLOCKED_TOOLS:
        return ToolAdjudication(verdict="auto_allowed")

    if policy.permission_mode == "read_only":
        if tool_name in READ_ONLY_BLOCKED_TOOLS:
            return ToolAdjudication(
                verdict="denied_read_only",
                detail=f"Session permission mode is read_only; '{tool_name}' is refused",
            )
        return ToolAdjudication(verdict="auto_allowed")

    if tool_name not in APPROVAL_TOOLS:
        return ToolAdjudication(verdict="auto_allowed")

    if tool_name in {"exec", "write_stdin"} and not device_exec_allowed:
        # L1 already denies this call; skip the card and let the registry refuse.
        return ToolAdjudication(verdict="auto_allowed")

    if policy.permission_mode == "turbo" and not judge_escalation:
        return ToolAdjudication(verdict="auto_allowed")

    # request_review (or a judge-forced escalation) from here on.
    if unattended:
        return ToolAdjudication(
            verdict="denied_unattended",
            detail=f"Unattended trigger source; approval request downgraded to deny for '{tool_name}'",
        )

    command = tool_args.get("command")
    if tool_name == "exec" and isinstance(command, str) and command.strip():
        suggestion = suggest_prefix(command)
        for approved in policy.approved_prefixes:
            if matches_approved_prefix(command, approved):
                return ToolAdjudication(
                    verdict="approved_prefix",
                    suggestion=suggestion,
                    detail="Command matches a session-approved prefix",
                )
        return ToolAdjudication(verdict="needs_approval", suggestion=suggestion)

    return ToolAdjudication(verdict="needs_approval")


_APPROVE_WORDS = frozenset({"approve", "yes", "y", "allow", "ok", "sure"})
_DENY_WORDS = frozenset({"deny", "no", "n", "reject", "nope"})
_SKIP_WORDS = frozenset({"skip", "0", "none"})


def parse_channel_decision(text: str, *, kind: str, payload: dict[str, Any]) -> dict[str, Any] | None:
    """Parse one inbound IM reply into a stored interaction response.

    Tool approvals accept ``approve``/``deny`` words; AskUser questions accept
    1-based option numbers (comma- or space-separated for multi-select) or
    ``skip``. Anything else returns None so the message flows normally.
    """

    cleaned = text.strip().lower()
    if not cleaned:
        return None

    if kind == "tool_approval":
        if cleaned in _APPROVE_WORDS:
            return {"decision": "approve"}
        if cleaned in _DENY_WORDS:
            return {"decision": "deny"}
        return None

    if cleaned in _SKIP_WORDS:
        return {"cancelled": True}

    questions = payload.get("questions")
    if not isinstance(questions, list):
        return None
    flat_options: list[tuple[str, str, bool]] = []
    for question in questions:
        if not isinstance(question, dict):
            return None
        header = str(question.get("header", ""))
        multi_select = bool(question.get("multi_select", False))
        options = question.get("options")
        if not isinstance(options, list):
            return None
        for option in options:
            if isinstance(option, dict):
                flat_options.append((header, str(option.get("label", "")), multi_select))

    tokens = [token for token in re.split(r"[,\s]+", cleaned) if token]
    if not tokens or not all(token.isdigit() for token in tokens):
        return None
    selected_by_header: dict[str, list[str]] = {}
    for token in tokens:
        index = int(token) - 1
        if index < 0 or index >= len(flat_options):
            return None
        header, label, multi_select = flat_options[index]
        selections = selected_by_header.setdefault(header, [])
        if label not in selections:
            selections.append(label)
    answers: list[dict[str, Any]] = []
    for question in questions:
        if not isinstance(question, dict):
            return None
        header = str(question.get("header", ""))
        picked = selected_by_header.get(header)
        if not picked:
            return None
        answers.append(
            {
                "header": header,
                "selected": picked[:1] if not question.get("multi_select") else picked,
                "custom_answer": None,
            }
        )
    return {"answers": answers}
