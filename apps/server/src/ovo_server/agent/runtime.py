"""Stateless DeepAgents conversation runtime (Phase 1 core engine).

Design iron laws:

- **Zero in-process session state**: the graph is compiled per run against the
  shared ``AsyncPostgresSaver`` with ``thread_id=session_id``. Any replica can
  start, interrupt or resume a conversation; nothing lives in process memory.
- **Native HITL**: ``interrupt_on`` (langchain agents ``HumanInTheLoopMiddleware``)
  suspends sensitive tool calls; ``Command(resume={"decisions": [...]})`` resumes
  from PostgreSQL state alone.
- **Permission matrix** (per team ``permission_mode``):
  - ``read_only``      — sensitive tools gated with Allow/Deny only.
  - ``request_review`` — full Allow/Ask/Deny/Edit matrix (default).
  - ``turbo``          — no interrupts (auto-approve).
- **Events**: structured events are published to the NATS team-scoped session
  subject; SSE subscribers on any replica receive them (zero polling).
- **Observability**: Langfuse only — the caller supplies the official
  ``CallbackHandler`` (or ``None`` for graceful no-op).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import posixpath
import re
import time
import uuid
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from functools import lru_cache
from typing import Any, cast

from deepagents import create_deep_agent
from langchain.agents.middleware.human_in_the_loop import (
    DecisionType,
    InterruptOnConfig,
)
from langchain.agents.middleware.types import (
    AgentMiddleware,
    ExtendedModelResponse,
    ModelRequest,
    ModelResponse,
    ToolCallRequest,
)
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import (
    AIMessage,
    AIMessageChunk,
    BaseMessage,
    HumanMessage,
    RemoveMessage,
    ToolMessage,
)
from langchain_core.runnables import RunnableConfig
from langgraph.graph.state import CompiledStateGraph
from langgraph.types import Command, interrupt

from ovo_server.core.config import Settings
from ovo_server.core.db import Database
from ovo_server.core.nats import NatsBus, team_session_events_subject
from ovo_server.services.browser_context import (
    extract_screenshot_payload,
    format_browser_context_note,
    images_from_tool_content,
)
from ovo_server.services.timezone_utils import format_message_timestamp_note

logger = logging.getLogger(__name__)

# Tool names gated by the permission matrix. Names not present in a given run
# are inert (the middleware only fires on actual tool calls with those names),
# so the matrix stays stable across sandbox provider swaps (Phase 3).
# QA P2-5: the dead name ``run_python_sandbox`` is replaced by the actual
# exposed tool ``execute`` (the Monty sandbox runs Python via ``execute``).
SENSITIVE_TOOL_NAMES: tuple[str, ...] = (
    "execute",
    "write_file",
    "edit_file",
    "delete",
    "device_exec",
    "device_file_write",
    "device_file_delete",
    "device_browser_action",
    "device_mcp_call",
    "device_input_click",
    "device_input_scroll",
    "device_input_type",
    "device_input_hotkey",
    "device_fast_action",
    "ovo_share_device",
    "ovo_share_workspace",
    "ovo_join_org",
    "ovo_configure_mcp",
    "ovo_manage_mcp",
    "ovo_configure_model",
    "ovo_configure_channel",
    "ovo_manage_channel",
    "ovo_create_skill_draft",
)

PERMISSION_MODE_READ_ONLY = "read_only"
PERMISSION_MODE_REQUEST_REVIEW = "request_review"
PERMISSION_MODE_TURBO = "turbo"

VALID_PERMISSION_MODES = frozenset(
    {PERMISSION_MODE_READ_ONLY, PERMISSION_MODE_REQUEST_REVIEW, PERMISSION_MODE_TURBO}
)

#: Marker attribute set on exceptions whose ``run.failed`` event has already
#: been published by the runtime. The session layer checks it so every failure
#: produces EXACTLY ONE ``run.failed`` (QA P0-1: no silent dead-ends, no
#: duplicates).
_RUN_FAILED_FLAG = "_ovo_run_failed_published"
_PARTIAL_RUN_DETAIL_ATTR = "_ovo_partial_run_detail"


def mark_run_failed_published(exc: BaseException) -> None:
    """Tag ``exc`` as already carrying a published ``run.failed`` event."""
    with contextlib.suppress(AttributeError, TypeError):  # exotic __slots__
        setattr(exc, _RUN_FAILED_FLAG, True)


def run_failed_published(exc: BaseException) -> bool:
    """True when the runtime already published ``run.failed`` for ``exc``."""
    return bool(getattr(exc, _RUN_FAILED_FLAG, False))


def attach_partial_run_detail(exc: BaseException, detail: dict[str, Any]) -> None:
    """Attach accumulated trace/timeline/images to a failed run exception."""
    with contextlib.suppress(AttributeError, TypeError):  # exotic __slots__
        setattr(exc, _PARTIAL_RUN_DETAIL_ATTR, detail)


def extract_partial_run_detail(exc: BaseException) -> dict[str, Any] | None:
    """Return partial work-trace metadata attached by the runtime, if any."""
    raw = getattr(exc, _PARTIAL_RUN_DETAIL_ATTR, None)
    return dict(raw) if isinstance(raw, dict) else None

# Decision vocabularies per mode (Allow / Ask / Deny / Edit semantics).
_DECISIONS_READ_ONLY: tuple[DecisionType, ...] = ("approve", "reject")
_DECISIONS_REQUEST_REVIEW: tuple[DecisionType, ...] = ("approve", "edit", "reject", "respond")


# Tools gated unconditionally in ``request_review`` mode. Routine writes/edits
# inside ``/cloud/`` run freely to eliminate approval fatigue; writes outside
# ``/cloud/`` are gated dynamically by ``RequestReviewPathGuardMiddleware``.
_CLOUD_FREE_WRITE_TOOLS: frozenset[str] = frozenset({"write_file", "edit_file"})
_REQUEST_REVIEW_GATED_TOOLS: tuple[str, ...] = tuple(
    name for name in SENSITIVE_TOOL_NAMES if name not in _CLOUD_FREE_WRITE_TOOLS
)

_STREAM_FLUSH_INTERVAL_SECONDS = 0.04

#: Static guidance for the cloud Monty sandbox.  Appended to the system prompt
#: only when the run's backend supports execution; the text is constant so the
#: prompt-cache prefix stays stable across turns.
CLOUD_EXECUTE_BOUNDARY_GUIDANCE = (
    "<cloud_execute_boundary>\n"
    "The built-in `execute` tool without `target_device` runs restricted Python "
    "(Monty) inside the cloud sandbox — NOT a bash shell. It has NO shell/bash "
    "commands (curl, echo, pwd, pipes), NO network access, and NO `os`, "
    "`subprocess`, `urllib`, or `importlib` modules.\n"
    "- For web access use `web_search` or `web_fetch`.\n"
    "- For shell commands use `device_exec` on a paired device.\n"
    "- `execute` accepts Python code only (print(...), math/json/re); files "
    "live under /workspace or /cloud.\n"
    "If `execute` returns `sandbox error`, `ModuleNotFoundError`, or "
    "`NameError`, do NOT retry bash commands — switch to `web_search`/"
    "`web_fetch` or `device_exec`.\n"
    "</cloud_execute_boundary>"
)


def is_cloud_workspace_path(raw_path: str) -> bool:
    """True only when ``raw_path`` normalizes strictly inside ``/cloud/``."""
    cleaned = raw_path.strip().replace("\\", "/")
    if not cleaned or not cleaned.startswith("/"):
        return False
    normalized = posixpath.normpath(cleaned)
    return normalized == "/cloud" or normalized.startswith("/cloud/")


def _extract_target_path(args: Any) -> str:
    if not isinstance(args, dict):
        return ""
    for key in ("file_path", "path"):
        val = args.get(key)
        if isinstance(val, str) and val.strip():
            return val
    return ""


class RequestReviewPathGuardMiddleware(AgentMiddleware[Any, Any, Any]):
    """In ``request_review`` mode, pause ``write_file``/``edit_file`` outside ``/cloud/``."""

    def _check_interrupt(
        self, request: ToolCallRequest
    ) -> tuple[bool, str, ToolCallRequest, ToolMessage | None]:
        tool_name = str(request.tool_call.get("name") or "")
        if tool_name not in _CLOUD_FREE_WRITE_TOOLS:
            return False, tool_name, request, None
        args = request.tool_call.get("args") or {}
        raw_path = _extract_target_path(args)
        if is_cloud_workspace_path(raw_path):
            return False, tool_name, request, None
        normalized = posixpath.normpath(raw_path.strip()) if raw_path.strip() else "(unspecified)"
        tc_id = str(request.tool_call.get("id") or "")
        payload = {
            "action_requests": [
                {
                    "name": tool_name,
                    "args": dict(args) if isinstance(args, dict) else {},
                    "description": (
                        f"Tool execution requires approval (outside /cloud/)\n\n"
                        f"Tool: {tool_name}\nPath: {normalized}"
                    ),
                }
            ],
            "review_configs": [
                {
                    "action_name": tool_name,
                    "allowed_decisions": list(_DECISIONS_REQUEST_REVIEW),
                }
            ],
        }
        resume = interrupt(payload)
        decisions = resume.get("decisions") if isinstance(resume, dict) else None
        first = decisions[0] if isinstance(decisions, list) and decisions else None
        dtype = str(first.get("type") or "reject") if isinstance(first, dict) else "reject"
        if dtype == "approve":
            return True, tool_name, request, None
        if dtype == "edit" and isinstance(first, dict):
            edited = first.get("edited_action")
            if isinstance(edited, dict) and isinstance(edited.get("args"), dict):
                updated_call = {**request.tool_call, "args": edited["args"]}
                return True, tool_name, request.override(tool_call=cast(Any, updated_call)), None
            return True, tool_name, request, None
        note = str(first.get("message") or "").strip() if isinstance(first, dict) else ""
        msg = f"User {dtype}ed {tool_name} on {normalized}."
        if note:
            msg = f"{msg} Reason: {note}"
        return (
            True,
            tool_name,
            request,
            ToolMessage(content=msg, tool_call_id=tc_id, name=tool_name),
        )

    def wrap_tool_call(
        self,
        request: ToolCallRequest,
        handler: Callable[[ToolCallRequest], ToolMessage | Command[Any]],
    ) -> ToolMessage | Command[Any]:
        _, _, next_req, rejected = self._check_interrupt(request)
        if rejected is not None:
            return rejected
        return handler(next_req)

    async def awrap_tool_call(
        self,
        request: ToolCallRequest,
        handler: Callable[[ToolCallRequest], Awaitable[ToolMessage | Command[Any]]],
    ) -> ToolMessage | Command[Any]:
        _, _, next_req, rejected = self._check_interrupt(request)
        if rejected is not None:
            return rejected
        return await handler(next_req)


def _extract_tool_name(tool_obj: Any) -> str:
    if isinstance(tool_obj, dict):
        return str(tool_obj.get("name") or "")
    return str(getattr(tool_obj, "name", "") or "")


def _unlocked_self_mgmt_tools(messages: Sequence[Any]) -> set[str]:
    from ovo_server.agent.skills_loader import (
        DEFERRED_SELF_MGMT_TOOLS,
        SELF_MGMT_TOOL_GROUPS,
    )

    unlocked: set[str] = set()
    for msg in messages:
        if isinstance(msg, ToolMessage) and getattr(msg, "name", None) == "ovo_load_tool_group":
            raw = msg.content
            if isinstance(raw, str):
                with contextlib.suppress(json.JSONDecodeError, TypeError):
                    parsed = json.loads(raw)
                    if isinstance(parsed, dict):
                        grp = parsed.get("group")
                        if isinstance(grp, str) and grp in SELF_MGMT_TOOL_GROUPS:
                            unlocked.update(SELF_MGMT_TOOL_GROUPS[grp])
                        listed = parsed.get("tools")
                        if isinstance(listed, list):
                            for item in listed:
                                if isinstance(item, str) and item in DEFERRED_SELF_MGMT_TOOLS:
                                    unlocked.add(item)
        elif isinstance(msg, AIMessage):
            for call in getattr(msg, "tool_calls", None) or ():
                if isinstance(call, dict):
                    cname = str(call.get("name") or "")
                    if cname in DEFERRED_SELF_MGMT_TOOLS:
                        unlocked.add(cname)
    return unlocked


class ProgressiveSelfMgmtMiddleware(AgentMiddleware[Any, Any, Any]):
    """Hide deferred self-management tool schemas until their group is loaded."""

    def _filter_request(self, request: ModelRequest[Any]) -> ModelRequest[Any]:
        from ovo_server.agent.skills_loader import DEFERRED_SELF_MGMT_TOOLS

        unlocked = _unlocked_self_mgmt_tools(request.messages)
        filtered = [
            tool_obj
            for tool_obj in request.tools
            if (name := _extract_tool_name(tool_obj)) not in DEFERRED_SELF_MGMT_TOOLS
            or name in unlocked
        ]
        if len(filtered) == len(request.tools):
            return request
        return request.override(tools=filtered)

    def wrap_model_call(
        self,
        request: ModelRequest[Any],
        handler: Callable[[ModelRequest[Any]], ModelResponse[Any]],
    ) -> ModelResponse[Any] | ExtendedModelResponse[Any]:
        return handler(self._filter_request(request))

    async def awrap_model_call(
        self,
        request: ModelRequest[Any],
        handler: Callable[[ModelRequest[Any]], Awaitable[ModelResponse[Any]]],
    ) -> ModelResponse[Any] | ExtendedModelResponse[Any]:
        return await handler(self._filter_request(request))


def _requires_secret_input_interrupt(tool_name: str, args: Any) -> bool:
    if tool_name == "ovo_configure_model":
        return True
    if tool_name == "ovo_configure_mcp" and isinstance(args, dict):
        return str(args.get("auth_mode") or "").strip().lower() == "bearer"
    if tool_name == "ovo_configure_channel" and isinstance(args, dict):
        return str(args.get("kind") or "").strip().lower() in {
            "discord",
            "telegram",
            "slack",
            "wecom",
        }
    return False


class SecretInputHitlMiddleware(AgentMiddleware[Any, Any, Any]):
    """Always pause secret-bearing self-management tools in ``turbo`` mode."""

    def _check_interrupt(
        self, request: ToolCallRequest
    ) -> tuple[bool, str, ToolCallRequest, ToolMessage | None]:
        tool_name = str(request.tool_call.get("name") or "")
        args = request.tool_call.get("args") or {}
        if not _requires_secret_input_interrupt(tool_name, args):
            return False, tool_name, request, None
        tc_id = str(request.tool_call.get("id") or "")
        payload = {
            "action_requests": [
                {
                    "name": tool_name,
                    "args": dict(args) if isinstance(args, dict) else {},
                    "description": (
                        f"Tool execution requires secure credential approval\n\n"
                        f"Tool: {tool_name}"
                    ),
                }
            ],
            "review_configs": [
                {
                    "action_name": tool_name,
                    "allowed_decisions": list(_DECISIONS_REQUEST_REVIEW),
                }
            ],
        }
        resume = interrupt(payload)
        decisions = resume.get("decisions") if isinstance(resume, dict) else None
        first = decisions[0] if isinstance(decisions, list) and decisions else None
        dtype = str(first.get("type") or "reject") if isinstance(first, dict) else "reject"
        if dtype == "approve":
            return True, tool_name, request, None
        if dtype == "edit" and isinstance(first, dict):
            edited = first.get("edited_action")
            if isinstance(edited, dict) and isinstance(edited.get("args"), dict):
                updated_call = {**request.tool_call, "args": edited["args"]}
                return True, tool_name, request.override(tool_call=cast(Any, updated_call)), None
            return True, tool_name, request, None
        note = str(first.get("message") or "").strip() if isinstance(first, dict) else ""
        msg = f"User {dtype}ed {tool_name}."
        if note:
            msg = f"{msg} Reason: {note}"
        return (
            True,
            tool_name,
            request,
            ToolMessage(content=msg, tool_call_id=tc_id, name=tool_name),
        )

    def wrap_tool_call(
        self,
        request: ToolCallRequest,
        handler: Callable[[ToolCallRequest], ToolMessage | Command[Any]],
    ) -> ToolMessage | Command[Any]:
        _, _, next_req, rejected = self._check_interrupt(request)
        if rejected is not None:
            return rejected
        return handler(next_req)

    async def awrap_tool_call(
        self,
        request: ToolCallRequest,
        handler: Callable[[ToolCallRequest], Awaitable[ToolMessage | Command[Any]]],
    ) -> ToolMessage | Command[Any]:
        _, _, next_req, rejected = self._check_interrupt(request)
        if rejected is not None:
            return rejected
        return await handler(next_req)


def build_interrupt_on(
    permission_mode: str,
    tool_names: Sequence[str] | None = None,
) -> dict[str, bool | InterruptOnConfig]:
    """Map a permission mode onto the ``interrupt_on`` contract."""
    if permission_mode not in VALID_PERMISSION_MODES:
        raise ValueError(f"unknown permission_mode: {permission_mode}")
    if permission_mode == PERMISSION_MODE_TURBO:
        return {}
    if permission_mode == PERMISSION_MODE_READ_ONLY:
        decisions = _DECISIONS_READ_ONLY
        effective_tools: Sequence[str] = (
            tool_names if tool_names is not None else SENSITIVE_TOOL_NAMES
        )
    else:
        decisions = _DECISIONS_REQUEST_REVIEW
        effective_tools = (
            tool_names if tool_names is not None else _REQUEST_REVIEW_GATED_TOOLS
        )
    return {
        name: InterruptOnConfig(allowed_decisions=list(decisions))
        for name in effective_tools
    }


class ToolResultPruningMiddleware(AgentMiddleware[Any, Any, Any]):
    """Transparently prune oversized older ToolMessages before LLM invocation.

    DB history and UI rendering stay untouched; only the model's read view sees
    short placeholders for tool outputs older than the last ``keep_recent_tools``.
    """

    def __init__(
        self,
        *,
        keep_recent_tools: int = 4,
        max_chars: int = 2000,
        preview_head: int = 400,
    ) -> None:
        self._keep_recent_tools = keep_recent_tools
        self._max_chars = max_chars
        self._preview_head = preview_head

    def _prune_messages(self, messages: Sequence[Any]) -> tuple[list[Any], bool]:
        tool_indices = [
            idx
            for idx, msg in enumerate(messages)
            if isinstance(msg, ToolMessage) or getattr(msg, "type", None) == "tool"
        ]
        if len(tool_indices) <= self._keep_recent_tools:
            return list(messages), False
        older = set(tool_indices[: -self._keep_recent_tools])
        pruned = list(messages)
        changed = False
        for idx in older:
            msg = messages[idx]
            raw_text = extract_message_text(msg)
            if len(raw_text) <= self._max_chars:
                continue
            tool_name = str(getattr(msg, "name", "") or "tool")
            omitted = len(raw_text) - self._preview_head
            head = raw_text[: self._preview_head]
            summary = (
                f"{head}\n\n"
                f"[... older tool output pruned for context efficiency "
                f"({omitted} chars omitted; re-run `{tool_name}` if needed) ...]"
            )
            pruned[idx] = ToolMessage(
                content=summary,
                tool_call_id=str(getattr(msg, "tool_call_id", "") or ""),
                name=tool_name,
                id=getattr(msg, "id", None),
            )
            changed = True
        return pruned, changed

    def wrap_model_call(
        self,
        request: ModelRequest[Any],
        handler: Callable[[ModelRequest[Any]], ModelResponse[Any]],
    ) -> ModelResponse[Any]:
        pruned, changed = self._prune_messages(request.messages)
        if not changed:
            return handler(request)
        return handler(request.override(messages=pruned))

    async def awrap_model_call(
        self,
        request: ModelRequest[Any],
        handler: Callable[
            [ModelRequest[Any]],
            Awaitable[ModelResponse[Any] | AIMessage | ExtendedModelResponse[Any]],
        ],
    ) -> ModelResponse[Any] | AIMessage | ExtendedModelResponse[Any]:
        pruned, changed = self._prune_messages(request.messages)
        if not changed:
            return await handler(request)
        return await handler(request.override(messages=pruned))


@dataclass(frozen=True)
class RunRequest:
    """Everything needed to execute one agent turn (all durable state)."""

    team_id: uuid.UUID
    session_id: uuid.UUID
    user_id: uuid.UUID
    content: str | list[dict[str, Any]]
    permission_mode: str = PERMISSION_MODE_REQUEST_REVIEW
    thread_id: uuid.UUID | None = None
    extra_system_context: str | None = None
    is_group: bool = False
    #: M4 browser brain: already-sanitized Co-Browser snapshot (see
    #: :mod:`ovo_server.services.browser_context`). It is appended to the
    #: LLM-facing ``HumanMessage`` only — never to the visible message text.
    browser_context: dict[str, Any] | None = None

    @property
    def effective_thread_id(self) -> uuid.UUID:
        return self.thread_id or self.session_id


@dataclass
class RunOutcome:
    """Result of an agent turn: completion or pending HITL approval."""

    interrupted: bool = False
    steer_interrupted: bool = False
    final_text: str = ""
    interrupt_payload: dict[str, Any] = field(default_factory=dict)
    tool_results: list[dict[str, Any]] = field(default_factory=list)
    usage: dict[str, Any] | None = None
    trace: list[dict[str, Any]] = field(default_factory=list)
    timeline: list[dict[str, Any]] = field(default_factory=list)
    pre_checkpoint_id: str | None = None
    #: M4 browser brain: screenshots returned by ``device_browser_action`` as
    #: ``[{"mime", "dataUrl", "title", "url"}]``, persisted separately so the
    #: ``work_trace`` text stays free of base64.
    images: list[dict[str, Any]] = field(default_factory=list)


def human_message_content(
    content: str | list[dict[str, Any]], note: str
) -> str | list[dict[str, Any]]:
    """Append an out-of-band note (e.g. the Co-Browser context) to a human turn.

    Works for both the plain-text and the multimodal (attachments) content
    shapes; an empty ``note`` returns ``content`` unchanged.
    """
    if not note:
        return content
    if isinstance(content, str):
        return f"{content}\n\n{note}" if content else note
    return [*content, {"type": "text", "text": f"\n\n{note}"}]


def _backend_supports_execution(backend: Any) -> bool:
    """True when the backend (or a CompositeBackend default) can execute commands."""
    if backend is None:
        return False
    from deepagents.backends.protocol import SandboxBackendProtocol

    if isinstance(backend, SandboxBackendProtocol):
        return True
    # CompositeBackend: execution capability comes from its DEFAULT backend.
    default = getattr(backend, "default", None)
    return isinstance(default, SandboxBackendProtocol)


def _applicable_permissions(request: RunRequest, backend: Any) -> list[Any] | None:
    """Filesystem permission rules for this run (deepagents 0.7.53 constraint).

    ``FilesystemMiddleware`` rejects permissions on execution-capable backends
    (tool-level execute permissions are not implemented upstream), so the rules
    apply only when the backend cannot execute — ``interrupt_on`` already gates
    the sensitive tools in every mode regardless.
    """
    if request.permission_mode == PERMISSION_MODE_TURBO:
        return None
    if _backend_supports_execution(backend):
        return None
    return default_filesystem_permissions()


def default_filesystem_permissions() -> list[Any]:
    """Native deepagents ``FilesystemPermission`` rules (Phase 2 hardening).

    Writes to device routes pause for human approval — a device is a real
    machine, and writing there deserves the same scrutiny as shell execution.
    Cloud workspace writes proceed freely (durable, per-team, reversible).
    Turbo mode opts out entirely (the caller passes ``None``).
    """
    from deepagents.middleware.filesystem import FilesystemPermission

    return [
        FilesystemPermission(operations=["write"], paths=["/device/**"], mode="interrupt"),
    ]


class AgentRuntime:
    """Per-process runtime facade; all state lives in PostgreSQL + NATS."""

    def __init__(
        self, database: Database, bus: NatsBus, settings: Settings
    ) -> None:
        self._database = database
        self._bus = bus
        self._settings = settings

    # -- graph construction ----------------------------------------------------

    def build_agent(
        self,
        model: BaseChatModel,
        permission_mode: str,
        tools: Sequence[Any] = (),
        backend: Any = None,
        permissions: Sequence[Any] | None = None,
        system_prompt: str | None = None,
        middleware: Sequence[Any] = (),
        skills: Sequence[str] | None = None,
    ) -> CompiledStateGraph[Any, Any, Any, Any]:
        """Compile a fresh DeepAgents graph bound to the shared checkpointer.

        Nothing is cached in-process: every call builds a new graph against the
        same ``AsyncPostgresSaver``, so concurrent replicas behave identically.
        ``backend`` (a ``BaseSandbox``) gives the agent isolated filesystem +
        Python execution tools when a sandbox provider is configured.
        ``permissions`` are native deepagents ``FilesystemPermission`` rules
        (Phase 2: device-route writes pause for human approval).
        ``system_prompt`` (Phase 3) carries the per-turn online device roster;
        deepagents PREPENDS it to its base prompt, so nothing is lost.
        ``middleware`` (Phase 3) carries the multi-device ``DeviceRoutingMiddleware``.
        ``skills`` (Wave 5B) enables progressive disclosure of read-only skills.
        """
        kwargs: dict[str, Any] = {
            "model": model,
            "tools": list(tools),
            "interrupt_on": build_interrupt_on(permission_mode),
            "checkpointer": self._database.saver,
        }
        if backend is not None:
            kwargs["backend"] = backend
        if permissions:
            kwargs["permissions"] = list(permissions)
        if system_prompt:
            kwargs["system_prompt"] = system_prompt
        if middleware:
            kwargs["middleware"] = list(middleware)
        if skills:
            kwargs["skills"] = list(skills)
        return create_deep_agent(**kwargs)

    async def _build_run_extras(
        self,
        request: RunRequest,
        *,
        model: BaseChatModel | None = None,
        backend: Any = None,
    ) -> tuple[str | None, list[Any], list[str] | None]:
        """Per-turn middleware & skill sources (Prompt Cache safe).

        The live device roster is NEVER appended to ``system_prompt`` (that
        invalidates the entire prompt cache on every device online/offline
        flip). Instead, ``DeviceRoutingMiddleware`` appends a Lazy Diff
        ``<system-reminder data-ovo="device-roster">`` block to the latest
        ``HumanMessage`` only on turn 1, after compaction, or when roster state
        actually changes.
        """
        from deepagents.middleware.summarization import create_summarization_tool_middleware
        from deepagents.middleware.unsupported_content import UnsupportedContentMiddleware

        from ovo_server.agent.device_routing import DeviceRoutingMiddleware
        from ovo_server.agent.multidevice import build_device_roster
        from ovo_server.agent.skills_loader import BUILTIN_SKILLS_DIR, BUILTIN_SKILLS_ROUTE
        from ovo_server.services import memory_service
        from ovo_server.services.prompt_guard import PromptInjectionGuardMiddleware

        middleware: list[Any] = [
            UnsupportedContentMiddleware(),
            PromptInjectionGuardMiddleware(),
            ToolResultPruningMiddleware(),
            ProgressiveSelfMgmtMiddleware(),
        ]
        if request.permission_mode == PERMISSION_MODE_REQUEST_REVIEW:
            middleware.append(RequestReviewPathGuardMiddleware())
        elif request.permission_mode == PERMISSION_MODE_TURBO:
            middleware.append(SecretInputHitlMiddleware())
        if model is not None and backend is not None:
            with contextlib.suppress(Exception):
                middleware.append(create_summarization_tool_middleware(model, backend))

        roster = await build_device_roster(self._database, request.team_id, request.user_id)
        if roster:
            middleware.append(
                DeviceRoutingMiddleware(
                    database=self._database,
                    bus=self._bus,
                    settings=self._settings,
                    team_id=request.team_id,
                    user_id=request.user_id,
                )
            )
        memory_ctx = ""
        try:
            async with self._database.session() as db:
                memory_ctx = await memory_service.build_invoker_memory_context(
                    db,
                    user_id=request.user_id,
                    team_id=request.team_id,
                    is_group=request.is_group,
                )
        except Exception as exc:  # noqa: BLE001 — never fail a run on memory load
            logger.debug("memory context load skipped: %s", exc)

        prompt_parts: list[str] = []
        if backend is not None and _backend_supports_execution(backend):
            prompt_parts.append(CLOUD_EXECUTE_BOUNDARY_GUIDANCE)
        if memory_ctx.strip():
            prompt_parts.append(f"<memory>\n{memory_ctx.strip()}\n</memory>")
        if request.extra_system_context and request.extra_system_context.strip():
            prompt_parts.append(request.extra_system_context.strip())
        effective_system_prompt = "\n\n".join(prompt_parts) if prompt_parts else None

        skills: list[str] | None = (
            [BUILTIN_SKILLS_ROUTE]
            if backend is not None and BUILTIN_SKILLS_DIR.is_dir()
            else None
        )
        return effective_system_prompt, middleware, skills

    def _close_backend(self, backend: Any) -> None:
        """Remove the per-run workspace; the shared worker pool stays open."""
        if backend is None:
            return
        close = getattr(backend, "close", None)
        if callable(close):
            try:
                close()
            except Exception as exc:  # noqa: BLE001 — best-effort cleanup
                logger.debug("sandbox close: %s", exc)

    async def _build_backend(self, request: RunRequest) -> Any:
        """Build this run's backend: CompositeBackend (cloud + device routes).

        Phase 2: ``/cloud/*`` maps to the team's S3 workspace + BaseSandbox,
        ``/device/<id>/*`` to the NATS Device RPC bridge. Routes are rebuilt
        from PostgreSQL on every run — zero in-process state. ``None`` when
        the sandbox provider slot is disabled.
        """
        if self._settings.sandbox_provider == "none":
            return None
        from ovo_server.agent.composite import build_composite_backend

        return await build_composite_backend(
            self._database,
            self._bus,
            self._settings,
            request.team_id,
            user_id=request.user_id,
        )

    # -- execution ---------------------------------------------------------------

    async def run(
        self,
        request: RunRequest,
        model: BaseChatModel,
        tools: Sequence[Any] = (),
        callbacks: Sequence[Any] = (),
        interrupt_event: asyncio.Event | None = None,
    ) -> RunOutcome:
        """Execute one turn; publish events to NATS as the run progresses."""
        backend = await self._build_backend(request)
        try:
            return await self._run_impl(
                request, model, tools, callbacks, backend, interrupt_event=interrupt_event
            )
        finally:
            self._close_backend(backend)

    async def _run_impl(
        self,
        request: RunRequest,
        model: BaseChatModel,
        tools: Sequence[Any],
        callbacks: Sequence[Any],
        backend: Any,
        *,
        interrupt_event: asyncio.Event | None = None,
    ) -> RunOutcome:
        system_prompt, middleware, skills = await self._build_run_extras(
            request, model=model, backend=backend
        )
        agent = self.build_agent(
            model,
            request.permission_mode,
            tools,
            backend=backend,
            permissions=_applicable_permissions(request, backend),
            system_prompt=system_prompt,
            middleware=middleware,
            skills=skills,
        )
        config = cast(
            RunnableConfig,
            {
                "configurable": {"thread_id": str(request.effective_thread_id)},
                "run_name": "ovo-agent-turn",
                "metadata": _langfuse_metadata(request),
            },
        )
        if callbacks:
            config["callbacks"] = list(callbacks)

        pre_checkpoint_id: str | None = None
        with contextlib.suppress(Exception):
            pre_state = await agent.aget_state(config)
            pre_values = getattr(pre_state, "values", None) or {}
            if pre_values.get("messages"):
                pre_cfg = getattr(pre_state, "config", None) or {}
                raw_cp = (pre_cfg.get("configurable") or {}).get("checkpoint_id")
                if raw_cp:
                    pre_checkpoint_id = str(raw_cp)

        subject = team_session_events_subject(str(request.team_id), str(request.session_id))
        await self._publish(
            subject,
            {
                "type": "run.started",
                "team_id": str(request.team_id),
                "session_id": str(request.session_id),
            },
        )

        # PR #152: per-message local-time note travels on the HumanMessage only
        # (never the System Prompt — keeps the KV-cache prefix stable across
        # turns — and never mutates the stored Message.content in PostgreSQL).
        # The DB session is closed before any LLM I/O begins.
        user_timezone: str | None = None
        user_id = getattr(request, "user_id", None)
        if user_id is not None:
            with contextlib.suppress(Exception):
                from ovo_server.models import User

                async with self._database.session() as db:
                    user = await db.get(User, user_id)
                    if user is not None:
                        user_timezone = getattr(user, "timezone", None)
        time_note = format_message_timestamp_note(datetime.now(UTC), user_timezone)
        browser_note = format_browser_context_note(request.browser_context)
        skill_note = ""
        if isinstance(request.content, str):
            skill_match = re.match(
                r"^/([a-z0-9][a-z0-9_-]*)(?:\s|$)",
                request.content,
                re.IGNORECASE,
            )
            if skill_match:
                from ovo_server.agent.skills_loader import list_builtin_skill_names

                token = skill_match.group(1).lower()
                if token in {name.lower() for name in list_builtin_skill_names()}:
                    skill_note = (
                        f"<skill-invoke>User explicitly invoked skill '{token}'. "
                        "Load and follow its SKILL.md instructions for this turn."
                        "</skill-invoke>"
                    )
        combined_note = "\n\n".join(
            note for note in (browser_note, time_note, skill_note) if note
        )

        outcome = await self._stream_agent(
            agent=agent,
            graph_input={
                "messages": [
                    HumanMessage(
                        content=cast(
                            Any,
                            human_message_content(request.content, combined_note),
                        )
                    )
                ]
            },
            config=config,
            request=request,
            subject=subject,
            interrupt_event=interrupt_event,
        )
        outcome.pre_checkpoint_id = pre_checkpoint_id
        return outcome

    async def _stream_agent(
        self,
        *,
        agent: CompiledStateGraph[Any, Any, Any, Any],
        graph_input: Any,
        config: RunnableConfig,
        request: RunRequest,
        subject: str,
        interrupt_event: asyncio.Event | None = None,
    ) -> RunOutcome:
        from ovo_server.agent.model_router import StreamingUsageCorrector

        outcome = RunOutcome()
        token_buffer: list[str] = []
        trace: list[dict[str, Any]] = []
        timeline: list[dict[str, Any]] = []
        tool_call_buffers: dict[str, dict[str, Any]] = {}
        index_to_id: dict[int, str] = {}
        usage_corrector = StreamingUsageCorrector()
        in_tool_call_gen = False
        last_flush = time.monotonic()

        async def _emit(payload: dict[str, Any], *, force_flush: bool = False) -> None:
            nonlocal last_flush
            now = time.monotonic()
            should_flush = force_flush or (now - last_flush >= _STREAM_FLUSH_INTERVAL_SECONDS)
            await self._publish(subject, payload, flush=should_flush)
            if should_flush:
                last_flush = now
            await asyncio.sleep(0)

        try:
            async for chunk, _meta in agent.astream(
                graph_input,
                config,
                stream_mode="messages",
            ):
                if isinstance(chunk, ToolMessage) or getattr(chunk, "type", None) == "tool":
                    in_tool_call_gen = False
                    tc_id = str(getattr(chunk, "tool_call_id", "") or "")
                    tool_name = str(getattr(chunk, "name", "") or "")
                    raw_content = getattr(chunk, "content", "")
                    # M4 browser brain: screenshots travel as image blocks (or,
                    # defensively, as a raw JSON payload). Either way the text
                    # preview below never contains base64.
                    screenshot = (
                        extract_screenshot_payload(raw_content)
                        if isinstance(raw_content, str)
                        else None
                    )
                    images = (
                        list(screenshot.images)
                        if screenshot is not None
                        else images_from_tool_content(raw_content)
                    )
                    preview = _clean_tool_result_preview(
                        json.dumps(screenshot.metadata, ensure_ascii=False)
                        if screenshot is not None
                        else raw_content
                    )
                    buf = tool_call_buffers.get(tc_id) if tc_id else None
                    entry: dict[str, Any] | None = buf.get("entry") if buf else None
                    if entry is None:
                        for candidate in reversed(trace):
                            if candidate.get("kind") != "tool_call":
                                continue
                            if candidate.get("status") != "running":
                                continue
                            if tc_id and candidate.get("id") == tc_id:
                                entry = candidate
                                break
                            if tool_name and candidate.get("name") == tool_name:
                                entry = candidate
                                break
                            if not tc_id and not tool_name:
                                entry = candidate
                                break
                    final_args = (
                        _finalize_tool_args(buf)
                        if buf
                        else (entry.get("args", {}) if entry else {})
                    )
                    resolved_name = (
                        tool_name
                        or (str(buf.get("name") or "") if buf else "")
                        or (str(entry.get("name") or "") if entry else "tool")
                    )
                    if entry is not None:
                        entry["args"] = final_args
                        entry["result"] = preview
                        entry["status"] = "done"
                        if images:
                            entry["image_count"] = len(images)
                    else:
                        new_done: dict[str, Any] = {
                            "kind": "tool_call",
                            "id": tc_id,
                            "name": resolved_name,
                            "args": final_args,
                            "result": preview,
                            "status": "done",
                        }
                        if images:
                            new_done["image_count"] = len(images)
                        trace.append(new_done)
                        timeline.append(new_done)
                    outcome.tool_results.append({"tool": resolved_name, "args": final_args})
                    if images:
                        outcome.images.extend(images)
                    tool_result_event: dict[str, Any] = {
                        "type": "tool.result",
                        "team_id": str(request.team_id),
                        "session_id": str(request.session_id),
                        "tool_call_id": tc_id,
                        "name": resolved_name,
                        "args": final_args,
                        "result": preview,
                    }
                    if images:
                        tool_result_event["images"] = images
                    await _emit(tool_result_event, force_flush=True)
                elif getattr(chunk, "tool_call_chunks", None) or getattr(
                    chunk, "tool_calls", None
                ):
                    in_tool_call_gen = True

                is_ai_chunk = isinstance(chunk, (AIMessage, AIMessageChunk, str)) or getattr(
                    chunk, "type", None
                ) in ("ai", "AIMessageChunk")
                if is_ai_chunk:
                    usage_meta = getattr(chunk, "usage_metadata", None)
                    if isinstance(usage_meta, dict):
                        usage_corrector.update(usage_meta)
                    reasoning = extract_reasoning_text(chunk)
                    if reasoning:
                        if trace and trace[-1].get("kind") == "reasoning":
                            trace[-1]["text"] = str(trace[-1].get("text") or "") + reasoning
                        else:
                            trace.append({"kind": "reasoning", "text": reasoning})
                        if timeline and timeline[-1].get("kind") == "reasoning":
                            timeline[-1]["text"] = str(timeline[-1].get("text") or "") + reasoning
                        else:
                            timeline.append({"kind": "reasoning", "text": reasoning})
                        await _emit(
                            {
                                "type": "reasoning_delta",
                                "team_id": str(request.team_id),
                                "session_id": str(request.session_id),
                                "text": reasoning,
                            }
                        )
                    for raw_tc in _iter_chunk_tool_calls(chunk):
                        raw_id = str(raw_tc.get("id") or "")
                        raw_index = raw_tc.get("index")
                        if raw_id and isinstance(raw_index, int):
                            index_to_id[raw_index] = raw_id
                        fallback_idx = (
                            raw_index if raw_index is not None else len(tool_call_buffers)
                        )
                        tc_id = (
                            raw_id
                            or (
                                index_to_id.get(raw_index)
                                if isinstance(raw_index, int)
                                else None
                            )
                            or f"call-{fallback_idx}"
                        )
                        buf = tool_call_buffers.setdefault(
                            tc_id, {"name": "", "args_parts": [], "args_obj": None, "entry": None}
                        )
                        raw_name = raw_tc.get("name")
                        if isinstance(raw_name, str) and raw_name:
                            buf["name"] = raw_name
                        raw_args = raw_tc.get("args")
                        if isinstance(raw_args, str) and raw_args:
                            buf["args_parts"].append(raw_args)
                        elif isinstance(raw_args, dict) and (raw_args or buf["args_obj"] is None):
                            buf["args_obj"] = raw_args
                        if buf["name"] and buf["entry"] is None:
                            parsed_args = _finalize_tool_args(buf)
                            new_entry: dict[str, Any] = {
                                "kind": "tool_call",
                                "id": tc_id,
                                "name": buf["name"],
                                "args": parsed_args,
                                "status": "running",
                            }
                            trace.append(new_entry)
                            timeline.append(new_entry)
                            buf["entry"] = new_entry
                            await _emit(
                                {
                                    "type": "tool.call",
                                    "team_id": str(request.team_id),
                                    "session_id": str(request.session_id),
                                    "tool_call_id": tc_id,
                                    "name": buf["name"],
                                    "args": parsed_args,
                                },
                                force_flush=True,
                            )
                        elif buf["entry"] is not None:
                            buf["entry"]["args"] = _finalize_tool_args(buf)

                    text = _chunk_text(chunk)
                    if text:
                        token_buffer.append(text)
                        if timeline and timeline[-1].get("kind") == "text":
                            timeline[-1]["text"] = str(timeline[-1].get("text") or "") + text
                        else:
                            timeline.append({"kind": "text", "text": text})
                        await _emit(
                            {
                                "type": "token_delta",
                                "team_id": str(request.team_id),
                                "session_id": str(request.session_id),
                                "text": text,
                            }
                        )

                if (
                    interrupt_event is not None
                    and interrupt_event.is_set()
                    and not in_tool_call_gen
                ):
                    _finalize_all_buffers(tool_call_buffers)
                    outcome.steer_interrupted = True
                    outcome.final_text = "".join(token_buffer)
                    outcome.usage = usage_corrector.detailed_usage()
                    outcome.trace = trace
                    outcome.timeline = timeline
                    await self._publish(
                        subject,
                        {
                            "type": "run.interrupted",
                            "team_id": str(request.team_id),
                            "session_id": str(request.session_id),
                        },
                    )
                    return outcome
        except Exception as exc:  # noqa: BLE001 — surfaced as run.failed
            with contextlib.suppress(Exception):
                _finalize_all_buffers(tool_call_buffers)
            for item in trace:
                if item.get("status") == "running":
                    item["status"] = "done"
            for item in timeline:
                if item.get("status") == "running":
                    item["status"] = "done"
            partial: dict[str, Any] = {}
            if trace:
                partial["work_trace"] = trace
            if timeline:
                partial["timeline"] = timeline
            if outcome.images:
                partial["images"] = list(outcome.images)
            if partial:
                attach_partial_run_detail(exc, partial)
            await self._publish(
                subject,
                {
                    "type": "run.failed",
                    "team_id": str(request.team_id),
                    "session_id": str(request.session_id),
                    "error": str(exc),
                },
            )
            mark_run_failed_published(exc)
            raise

        _finalize_all_buffers(tool_call_buffers)
        outcome.usage = usage_corrector.detailed_usage()
        outcome.trace = trace
        outcome.timeline = timeline

        # Determine whether the run suspended on a HITL interrupt.
        state = await agent.aget_state(config)
        if state.interrupts:
            outcome.interrupted = True
            outcome.interrupt_payload = _merge_interrupt_payloads(state.interrupts)
            # Only inspect messages from the CURRENT turn so an approval card
            # never leaks the previous turn's assistant reply.
            outcome.final_text = _current_turn_assistant_text(state) or "".join(token_buffer)
            await self._publish(
                subject,
                {
                    "type": "approval.required",
                    "team_id": str(request.team_id),
                    "session_id": str(request.session_id),
                    "actions": outcome.interrupt_payload.get("action_requests", []),
                    "allowed_decisions": _allowed_decisions(outcome.interrupt_payload),
                },
            )
            return outcome

        # The authoritative final text is the last assistant message in the
        # checkpointed state — never a concatenation of streamed chunks (which
        # also carries tool outputs in turbo mode).
        outcome.final_text = _last_assistant_text(state) or "".join(token_buffer)
        await self._publish(
            subject,
            {
                "type": "run.completed",
                "team_id": str(request.team_id),
                "session_id": str(request.session_id),
            },
        )
        return outcome

    async def resume(
        self,
        request: RunRequest,
        model: BaseChatModel,
        decisions: Sequence[dict[str, Any]],
        tools: Sequence[Any] = (),
        callbacks: Sequence[Any] = (),
        interrupt_event: asyncio.Event | None = None,
    ) -> RunOutcome:
        """Resume an interrupted run from PostgreSQL state (any replica)."""
        backend = await self._build_backend(request)
        try:
            return await self._resume_impl(
                request,
                model,
                decisions,
                tools,
                callbacks,
                backend,
                interrupt_event=interrupt_event,
            )
        finally:
            self._close_backend(backend)

    async def _resume_impl(
        self,
        request: RunRequest,
        model: BaseChatModel,
        decisions: Sequence[dict[str, Any]],
        tools: Sequence[Any],
        callbacks: Sequence[Any],
        backend: Any,
        *,
        interrupt_event: asyncio.Event | None = None,
    ) -> RunOutcome:
        """Resume an interrupted run from PostgreSQL state (any replica)."""
        system_prompt, middleware, skills = await self._build_run_extras(
            request, model=model, backend=backend
        )
        agent = self.build_agent(
            model,
            request.permission_mode,
            tools,
            backend=backend,
            permissions=_applicable_permissions(request, backend),
            system_prompt=system_prompt,
            middleware=middleware,
            skills=skills,
        )
        config = cast(
            RunnableConfig,
            {
                "configurable": {"thread_id": str(request.effective_thread_id)},
                "run_name": "ovo-agent-resume",
                "metadata": _langfuse_metadata(request),
            },
        )
        if callbacks:
            config["callbacks"] = list(callbacks)

        subject = team_session_events_subject(str(request.team_id), str(request.session_id))
        await self._publish(
            subject,
            {
                "type": "approval.resolved",
                "team_id": str(request.team_id),
                "session_id": str(request.session_id),
                "decisions": [d.get("type") for d in decisions],
            },
        )

        pending_state = await agent.aget_state(config)
        pending_interrupts = getattr(pending_state, "interrupts", None) or ()
        return await self._stream_agent(
            agent=agent,
            graph_input=_build_resume_command(pending_interrupts, decisions),
            config=config,
            request=request,
            subject=subject,
            interrupt_event=interrupt_event,
        )

    async def compact_session(
        self,
        request: RunRequest,
        model: BaseChatModel,
        *,
        instructions: str | None = None,
    ) -> dict[str, Any]:
        """Manually compact the session checkpoint using DeepAgents summarization."""
        from deepagents.backends.state import StateBackend
        from deepagents.middleware.summarization import (
            DEEPAGENTS_DEFAULT_SUMMARY_PROMPT,
            create_summarization_middleware,
        )

        backend = await self._build_backend(request)
        try:
            agent = self.build_agent(
                model,
                request.permission_mode,
                tools=(),
                backend=backend,
                permissions=_applicable_permissions(request, backend),
            )
            config = cast(
                RunnableConfig,
                {"configurable": {"thread_id": str(request.effective_thread_id)}},
            )
            state = await agent.aget_state(config)
            values = getattr(state, "values", None) or {}
            messages = list(values.get("messages") or [])
            if len(messages) < 2:
                return {
                    "compacted": False,
                    "reason": "too_few_messages",
                    "messages_before": len(messages),
                    "summary_preview": None,
                }
            summary_prompt = DEEPAGENTS_DEFAULT_SUMMARY_PROMPT
            if instructions and instructions.strip():
                escaped = instructions.strip().replace("{", "{{").replace("}", "}}")
                summary_prompt = (
                    f"{summary_prompt}\n\n"
                    "<user_compaction_instructions>\n"
                    "Prioritize these user instructions when summarizing. Drop or clearly "
                    "mark as discarded any earlier hypotheses or dead ends contradicted "
                    f"by them:\n{escaped}\n"
                    "</user_compaction_instructions>"
                )
            summarizer_mw = create_summarization_middleware(
                model,
                backend or StateBackend(),
                summary_prompt=summary_prompt,
            )
            summary = await summarizer_mw._acreate_summary(messages)
            removals: list[Any] = [
                RemoveMessage(id=str(m.id)) for m in messages if getattr(m, "id", None)
            ]
            summary_msg = HumanMessage(
                content=summary,
                additional_kwargs={"lc_source": "summarization"},
            )
            await agent.aupdate_state(config, {"messages": [*removals, summary_msg]})
            subject = team_session_events_subject(
                str(request.team_id), str(request.session_id)
            )
            await self._publish(
                subject,
                {
                    "type": "session.compacted",
                    "team_id": str(request.team_id),
                    "session_id": str(request.session_id),
                    "messages_before": len(messages),
                },
            )
            return {
                "compacted": True,
                "reason": None,
                "messages_before": len(messages),
                "summary_preview": summary[:300],
            }
        finally:
            self._close_backend(backend)

    # -- inspection & rewind ------------------------------------------------------

    async def get_thread_context_info(self, thread_id: uuid.UUID) -> dict[str, Any]:
        """Read-only checkpoint inspection for idle compaction guards."""
        agent = self.build_agent(
            _inspection_model(), PERMISSION_MODE_REQUEST_REVIEW, tools=()
        )
        state = await agent.aget_state(
            cast(RunnableConfig, {"configurable": {"thread_id": str(thread_id)}})
        )
        values = getattr(state, "values", None) or {}
        messages = list(values.get("messages") or [])
        cfg = getattr(state, "config", None) or {}
        raw_cp = (cfg.get("configurable") or {}).get("checkpoint_id")
        return {
            "checkpoint_id": str(raw_cp) if raw_cp else None,
            "message_count": len(messages),
            "estimated_tokens": estimate_messages_tokens(messages),
            "has_interrupt": bool(getattr(state, "interrupts", None)),
        }

    async def get_current_checkpoint_id(self, thread_id: uuid.UUID) -> str | None:
        """Return the current checkpoint id for ``thread_id`` when messages exist."""
        agent = self.build_agent(
            _inspection_model(), PERMISSION_MODE_REQUEST_REVIEW, tools=()
        )
        state = await agent.aget_state(
            cast(RunnableConfig, {"configurable": {"thread_id": str(thread_id)}})
        )
        values = getattr(state, "values", None) or {}
        if not values.get("messages"):
            return None
        cfg = getattr(state, "config", None) or {}
        raw_cp = (cfg.get("configurable") or {}).get("checkpoint_id")
        return str(raw_cp) if raw_cp else None

    async def rewind_to_checkpoint(
        self,
        *,
        old_thread_id: uuid.UUID | None,
        checkpoint_id: str | None,
        new_thread_id: uuid.UUID,
        fallback_messages: Sequence[tuple[str, str]] = (),
    ) -> None:
        """Seed ``new_thread_id`` with the exact pre-turn checkpoint (or fallback log)."""
        agent = self.build_agent(
            _inspection_model(), PERMISSION_MODE_REQUEST_REVIEW, tools=()
        )
        new_cfg = cast(
            RunnableConfig, {"configurable": {"thread_id": str(new_thread_id)}}
        )
        if old_thread_id is not None and checkpoint_id:
            snap = await agent.aget_state(
                cast(
                    RunnableConfig,
                    {
                        "configurable": {
                            "thread_id": str(old_thread_id),
                            "checkpoint_id": checkpoint_id,
                        }
                    },
                )
            )
            msgs = list((getattr(snap, "values", None) or {}).get("messages") or [])
            if msgs:
                await agent.aupdate_state(new_cfg, {"messages": msgs})
            return
        if checkpoint_id is None and old_thread_id is not None:
            # Target was the very first turn of a clean thread — stay empty.
            return
        if fallback_messages:
            seeded: list[BaseMessage] = [
                HumanMessage(content=text) if role == "user" else AIMessage(content=text)
                for role, text in fallback_messages
            ]
            await agent.aupdate_state(new_cfg, {"messages": seeded})

    async def append_assistant_note(
        self, *, thread_id: uuid.UUID, content: str
    ) -> None:
        """Append a delivered automation summary to the thread for follow-up context."""
        if not content.strip():
            return
        agent = self.build_agent(
            _inspection_model(), PERMISSION_MODE_REQUEST_REVIEW, tools=()
        )
        await agent.aupdate_state(
            cast(RunnableConfig, {"configurable": {"thread_id": str(thread_id)}}),
            {"messages": [AIMessage(content=content)]},
        )

    async def append_history_messages(
        self, *, thread_id: uuid.UUID, items: list[tuple[str, str]]
    ) -> None:
        """Append synthetic user/assistant messages to the LangGraph checkpoint in order."""
        msgs: list[BaseMessage] = []
        for role, text in items:
            if not text.strip():
                continue
            if role == "user":
                msgs.append(HumanMessage(content=text))
            elif role == "assistant":
                msgs.append(AIMessage(content=text))
        if not msgs:
            return
        agent = self.build_agent(
            _inspection_model(), PERMISSION_MODE_REQUEST_REVIEW, tools=()
        )
        await agent.aupdate_state(
            cast(RunnableConfig, {"configurable": {"thread_id": str(thread_id)}}),
            {"messages": msgs},
        )

    async def get_pending_approval(
        self, session_id: uuid.UUID, *, thread_id: uuid.UUID | None = None
    ) -> dict[str, Any] | None:
        """Read the pending HITL interrupt for a session from PostgreSQL.

        Works from any replica: the checkpointer is the single source of truth.
        Returns ``None`` when the thread has no pending interrupt.
        """
        agent = self.build_agent(
            _inspection_model(), PERMISSION_MODE_REQUEST_REVIEW, tools=()
        )
        state = await agent.aget_state(
            cast(
                RunnableConfig,
                {"configurable": {"thread_id": str(thread_id or session_id)}},
            )
        )
        if not state.interrupts:
            return None
        payload = _merge_interrupt_payloads(state.interrupts)
        return {
            "actions": payload.get("action_requests", []),
            "allowed_decisions": _allowed_decisions(payload),
        }

    # -- internals ---------------------------------------------------------------

    async def _publish(
        self, subject: str, payload: dict[str, Any], *, flush: bool = True
    ) -> None:
        await self._bus.publish_event(subject, payload, flush=flush)


@lru_cache(maxsize=1)
def _inspection_model() -> BaseChatModel:
    """Offline-safe model used only for ``aget_state`` inspections.

    Construction never touches the network; the model is never invoked during
    a state read, so a placeholder key is sufficient.
    """
    from langchain.chat_models import init_chat_model

    return init_chat_model("openai:gpt-4o", api_key="ovo-inspection-only")


def _langfuse_metadata(request: RunRequest) -> dict[str, str]:
    """Run metadata carrying the official Langfuse trace-binding contract.

    The langfuse >= 3 LangChain CallbackHandler reads ``langfuse_user_id`` /
    ``langfuse_session_id`` / ``thread_id`` from run metadata and binds them
    to the trace — single observability channel, no second backend.
    """
    return {
        "team_id": str(request.team_id),
        "session_id": str(request.session_id),
        "user_id": str(request.user_id),
        "thread_id": str(request.effective_thread_id),
        "langfuse_user_id": str(request.user_id),
        "langfuse_session_id": str(request.session_id),
    }


_VISIBLE_TEXT_BLOCK_TYPES = frozenset({"", "text", "output_text"})


def estimate_messages_tokens(messages: Sequence[Any]) -> int:
    """Conservative token estimate (~chars/4) over visible text + tool args."""
    chars = 0
    for message in messages:
        chars += len(extract_message_text(message))
        tool_calls = getattr(message, "tool_calls", None)
        if tool_calls:
            with contextlib.suppress(TypeError, ValueError):
                chars += len(json.dumps(tool_calls, ensure_ascii=False, default=str))
    return chars // 4


def extract_message_text(message: Any) -> str:
    """Extract only user-visible text blocks from a LangChain message/chunk.

    Filters out non-text blocks such as OpenAI Responses API ``reasoning`` or
    Anthropic ``thinking`` blocks and never falls back to Python ``str(list)``.
    """
    content = getattr(message, "content", message)
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for part in content:
            if isinstance(part, str):
                parts.append(part)
            elif isinstance(part, dict):
                block_type = str(part.get("type") or "").lower()
                text = part.get("text")
                if block_type in _VISIBLE_TEXT_BLOCK_TYPES and isinstance(text, str):
                    parts.append(text)
        return "".join(parts)
    if content is None:
        return ""
    return str(content)


_extract_message_text = extract_message_text

_UNTRUSTED_TAG_RE = re.compile(r"</?untrusted_data(?:\s+[^>]*)?>", re.IGNORECASE)


def extract_reasoning_text(message: Any) -> str:
    """Extract reasoning/thinking text from provider-specific LangChain shapes."""
    parts: list[str] = []
    add_kwargs = getattr(message, "additional_kwargs", None)
    if isinstance(add_kwargs, dict):
        for key in ("reasoning_content", "reasoning"):
            val = add_kwargs.get(key)
            if isinstance(val, str) and val:
                parts.append(val)
    content = getattr(message, "content", None)
    if isinstance(content, list):
        for block in content:
            if not isinstance(block, dict):
                continue
            btype = str(block.get("type") or "").lower()
            if btype == "thinking":
                val = block.get("thinking") or block.get("text")
                if isinstance(val, str) and val:
                    parts.append(val)
            elif btype == "reasoning":
                for key in ("reasoning", "text"):
                    val = block.get(key)
                    if isinstance(val, str) and val:
                        parts.append(val)
                for nested_key in ("content", "summary"):
                    nested = block.get(nested_key)
                    if isinstance(nested, list):
                        for item in nested:
                            if isinstance(item, dict) and isinstance(item.get("text"), str):
                                parts.append(item["text"])
            elif btype == "reasoning_text" and isinstance(block.get("text"), str):
                parts.append(block["text"])
    return "".join(parts)


def _clean_tool_result_preview(raw: Any, limit: int = 4000) -> str:
    """Convert tool output to a clean bounded string without untrusted XML wrappers."""
    text = extract_message_text(raw) if not isinstance(raw, str) else raw
    text = _UNTRUSTED_TAG_RE.sub("", text).strip()
    if len(text) > limit:
        return text[:limit] + "…"
    return text


def _iter_chunk_tool_calls(chunk: Any) -> list[dict[str, Any]]:
    raw_items = getattr(chunk, "tool_call_chunks", None) or getattr(chunk, "tool_calls", None)
    if not raw_items:
        return []
    out: list[dict[str, Any]] = []
    for item in raw_items:
        if isinstance(item, dict):
            out.append(item)
        else:
            out.append(
                {
                    "id": getattr(item, "id", None),
                    "name": getattr(item, "name", None),
                    "args": getattr(item, "args", None),
                    "index": getattr(item, "index", None),
                }
            )
    return out


def _finalize_tool_args(buf: dict[str, Any]) -> Any:
    if buf.get("args_obj") is not None:
        return buf["args_obj"]
    joined = "".join(buf.get("args_parts") or [])
    if not joined:
        return {}
    try:
        parsed = json.loads(joined)
        if isinstance(parsed, (dict, list)):
            return parsed
    except Exception:  # noqa: BLE001 — keep partial/raw string
        pass
    return joined


def _finalize_all_buffers(tool_call_buffers: dict[str, dict[str, Any]]) -> None:
    for buf in tool_call_buffers.values():
        entry = buf.get("entry")
        if isinstance(entry, dict):
            entry["args"] = _finalize_tool_args(buf)


def _extract_trace_from_messages(messages: Sequence[Any]) -> list[dict[str, Any]]:
    """Build a persisted work trace from messages emitted after the latest HumanMessage."""
    start = 0
    for idx, msg in enumerate(messages):
        if isinstance(msg, HumanMessage):
            start = idx + 1
    trace: list[dict[str, Any]] = []
    by_id: dict[str, dict[str, Any]] = {}
    for msg in messages[start:]:
        if isinstance(msg, AIMessage):
            reasoning = extract_reasoning_text(msg)
            if reasoning:
                trace.append({"kind": "reasoning", "text": reasoning})
            for call in msg.tool_calls or []:
                tc_id = str(call.get("id") or "")
                entry: dict[str, Any] = {
                    "kind": "tool_call",
                    "id": tc_id,
                    "name": str(call.get("name") or "tool"),
                    "args": call.get("args") if call.get("args") is not None else {},
                    "status": "done",
                }
                trace.append(entry)
                if tc_id:
                    by_id[tc_id] = entry
        elif isinstance(msg, ToolMessage) or getattr(msg, "type", None) == "tool":
            tc_id = str(getattr(msg, "tool_call_id", "") or "")
            preview = _clean_tool_result_preview(getattr(msg, "content", ""))
            if tc_id and tc_id in by_id:
                by_id[tc_id]["result"] = preview
                by_id[tc_id]["status"] = "done"
            else:
                trace.append(
                    {
                        "kind": "tool_call",
                        "id": tc_id,
                        "name": str(getattr(msg, "name", "") or "tool"),
                        "args": {},
                        "result": preview,
                        "status": "done",
                    }
                )
    return trace


def _chunk_text(chunk: Any) -> str:
    """Extract visible text from a streamed message chunk (``AIMessageChunk`` or str)."""
    if isinstance(chunk, str):
        return chunk
    if isinstance(chunk, ToolMessage) or getattr(chunk, "type", None) in (
        "tool",
        "human",
        "system",
    ):
        return ""
    if isinstance(getattr(chunk, "content", None), list):
        return extract_message_text(chunk)
    text = getattr(chunk, "text", "")
    if isinstance(text, str):
        return text
    return ""


def _last_assistant_text(state: Any) -> str:
    """The final assistant text from a finished state snapshot."""
    values = getattr(state, "values", None) or {}
    messages = values.get("messages") or []
    for message in reversed(messages):
        if isinstance(message, AIMessage) and message.content:
            return _extract_message_text(message)
    return ""


def _current_turn_assistant_text(state: Any) -> str:
    """Assistant text emitted strictly AFTER the most recent HumanMessage."""
    values = getattr(state, "values", None) or {}
    messages = values.get("messages") or []
    for message in reversed(messages):
        if isinstance(message, HumanMessage):
            return ""
        if isinstance(message, AIMessage) and message.content:
            return _extract_message_text(message)
    return ""


def _coerce_interrupt_payload(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    if isinstance(value, BaseMessage):  # pragma: no cover — defensive
        return {"content": value.content}
    # HITLRequest is a TypedDict at runtime -> plain dict; be defensive anyway.
    try:
        return dict(value)
    except Exception:  # noqa: BLE001
        return {"raw": json.dumps(str(value))}


def _merge_interrupt_payloads(interrupts: Sequence[Any]) -> dict[str, Any]:
    """Merge all pending interrupts into one HITL payload preserving order."""
    if not interrupts:
        return {}
    if len(interrupts) == 1:
        return _coerce_interrupt_payload(interrupts[0].value)

    actions: list[dict[str, Any]] = []
    review_configs: list[dict[str, Any]] = []
    for intr in interrupts:
        payload = _coerce_interrupt_payload(intr.value)
        raw_actions = payload.get("action_requests")
        if isinstance(raw_actions, list):
            actions.extend(item for item in raw_actions if isinstance(item, dict))
        raw_configs = payload.get("review_configs")
        if isinstance(raw_configs, list):
            review_configs.extend(item for item in raw_configs if isinstance(item, dict))
    return {"action_requests": actions, "review_configs": review_configs}


_first_interrupt_payload = _merge_interrupt_payloads


def _build_resume_command(
    pending_interrupts: Sequence[Any], decisions: Sequence[dict[str, Any]]
) -> Command[Any]:
    """Build a LangGraph resume Command compatible with single and parallel interrupts."""
    decision_list = list(decisions)
    if len(pending_interrupts) <= 1:
        return Command(resume={"decisions": decision_list})

    fallback: dict[str, Any] = (
        dict(decision_list[-1]) if decision_list else {"type": "approve"}
    )
    resume_map: dict[str, dict[str, Any]] = {}
    offset = 0
    for intr in pending_interrupts:
        payload = _coerce_interrupt_payload(intr.value)
        raw_actions = payload.get("action_requests")
        action_count = len(raw_actions) if isinstance(raw_actions, list) and raw_actions else 1
        chunk = [dict(item) for item in decision_list[offset : offset + action_count]]
        while len(chunk) < action_count:
            chunk.append(dict(fallback))
        resume_map[str(intr.id)] = {"decisions": chunk}
        offset += action_count
    return Command(resume=resume_map)


def _allowed_decisions(payload: dict[str, Any]) -> list[str]:
    """Extract the allowed decision vocabulary from an interrupt payload."""
    configs = payload.get("review_configs") or []
    if configs and isinstance(configs[0], dict):
        allowed = configs[0].get("allowed_decisions")
        if isinstance(allowed, list):
            return [str(a) for a in allowed]
    return []
