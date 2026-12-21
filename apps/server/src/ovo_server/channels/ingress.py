"""Channel ingress service — the stateless heart of the IM layer (Phase 2).

Every inbound webhook from any of the five platforms funnels through
:meth:`ChannelIngressService.handle`, which is platform-agnostic:

1. **Binding** — the platform chat maps to a durable OpenOctopus session
   (``channel_session_bindings``): group chats share ONE session (the team
   conversation), DMs bind 1:1. Any replica reads the same binding from PG.
2. **Identity** — the speaker is recorded (``channel_identities``) and, once
   linked to an OpenOctopus user, drives **per-speaker Personal Remote MCP
   isolation** (a group message from A mounts only A's personal servers).
3. **Group gating** — ``mention`` (answer only when mentioned), ``all`` (always),
   ``ai_decides`` (the model decides, answering ``[NO_REPLY]`` to stay silent).
4. **HITL wake-up** — when the session has a pending approval, a text reply of
   ``approve``/``deny`` (or 通过/拒绝/yes/no) resolves it and resumes the run
   from PostgreSQL state — the IM channel becomes an approval surface.
5. **Durable fan-out** — the user turn is persisted and ``message.created``
   is published to the NATS team-scoped session subject; the agent turn
   streams token deltas the same way, so Web/Desktop subscribers see everything
   with ZERO polling (blueprint §2.1).
6. **Silence** — a final text of ``[NO_REPLY]`` sends nothing outbound.

State lives only in PostgreSQL + NATS: the service holds no per-chat state.
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select

from ovo_server.agent.runtime import AgentRuntime, RunRequest
from ovo_server.channels.adapters import (
    ChannelInboundEvent,
    SendTransport,
    get_adapter,
)
from ovo_server.core.config import Settings
from ovo_server.core.db import Database
from ovo_server.core.nats import NatsBus, team_session_events_subject
from ovo_server.models import (
    ChannelConnection,
    ChannelIdentity,
    ChannelSessionBinding,
    GroupPolicy,
    MemberRole,
    MessageKind,
    MessageRole,
    Session,
    Team,
)
from ovo_server.services import session_service
from ovo_server.services.audit import record_audit

logger = logging.getLogger(__name__)

#: The silence token: the model may answer this to stay quiet in a group.
NO_REPLY_TOKEN = "[NO_REPLY]"

#: Text replies that resolve a pending HITL approval from any IM channel.
_APPROVE_WORDS = frozenset({"approve", "yes", "通过", "同意"})
_DENY_WORDS = frozenset({"deny", "reject", "no", "拒绝", "不"})


@dataclass(frozen=True)
class ChannelOutcome:
    """What the ingress service decided and (optionally) sent back."""

    handled: bool
    reason: str
    session_id: uuid.UUID | None = None
    identity_id: uuid.UUID | None = None
    reply: str | None = None
    sent_status: int | None = None
    detail: dict[str, Any] | None = None


class ChannelIngressService:
    """Stateless handler for normalized inbound channel events."""

    def __init__(
        self,
        database: Database,
        bus: NatsBus,
        settings: Settings,
        *,
        transport: SendTransport | None = None,
    ) -> None:
        self._database = database
        self._bus = bus
        self._settings = settings
        self._transport = transport  # test seam; None -> httpx default

    # -- public entrypoint -------------------------------------------------------

    async def handle(
        self,
        connection: ChannelConnection,
        event: ChannelInboundEvent,
        *,
        model_factory: Any = None,
    ) -> ChannelOutcome:
        """Process one normalized inbound event end to end."""
        # -- 1) durable binding + session ----------------------------------------
        session_id, binding_created = await self._resolve_binding(
            connection, event
        )

        # -- 2) speaker identity (+ ovo user link for personal MCP isolation) ----
        identity_id, speaker_user_id = await self._resolve_identity(connection, event)

        # -- 3) group gating -------------------------------------------------------
        gated = await self._group_gate(connection, event)
        if gated is not None:
            return gated

        # -- 4) persist the user turn + NATS fan-out ------------------------------
        speaker_prefix = f"[{event.display_name}]: " if event.is_group else ""
        content = f"{speaker_prefix}{event.text}"

        message_id = await self._store_user_turn(connection, session_id, content)

        await self._bus.publish_event(
            team_session_events_subject(str(connection.team_id), str(session_id)),
            {
                "type": "message.created",
                "team_id": str(connection.team_id),
                "session_id": str(session_id),
                "message_id": str(message_id),
                "role": "user",
                "channel": connection.kind,
            },
        )

        # -- 5) HITL wake-up OR agent turn ----------------------------------------
        runtime = AgentRuntime(self._database, self._bus, self._settings)
        pending = await runtime.get_pending_approval(session_id)

        if pending is not None:
            decision = _approval_decision(event.text)
            if decision is not None:
                is_authorized = False
                if speaker_user_id is not None:
                    from ovo_server.services.team_service import get_membership

                    async with self._database.session() as db:
                        membership = await get_membership(
                            db, team_id=connection.team_id, user_id=speaker_user_id
                        )
                    is_authorized = membership is not None
                if not is_authorized:
                    reply = "Only linked team members can approve or deny actions."
                    return await self._finish(connection, event, session_id, identity_id, reply)
                reply = await self._resolve_approval(
                    runtime,
                    connection,
                    session_id,
                    decision,
                    speaker_user_id=speaker_user_id,
                    model_factory=model_factory,
                )
                return ChannelOutcome(
                    handled=True,
                    reason="approval_resolved",
                    session_id=session_id,
                    identity_id=identity_id,
                    reply=reply,
                )
            # Not an approve/deny reply: inform the sender what is pending.
            reply = (
                "There is a pending approval for this conversation. "
                "Reply 'approve' or 'deny' to decide."
            )
            return await self._finish(connection, event, session_id, identity_id, reply)

        reply = await self._run_agent_turn(
            runtime, connection, event, session_id, speaker_user_id, model_factory
        )
        return await self._finish(connection, event, session_id, identity_id, reply)

    # -- internals ------------------------------------------------------------------

    async def _resolve_binding(
        self, connection: ChannelConnection, event: ChannelInboundEvent
    ) -> tuple[uuid.UUID, bool]:
        """Find or create the session bound to this platform chat."""
        async with self._database.session() as db:
            binding = (
                await db.execute(
                    select(ChannelSessionBinding).where(
                        ChannelSessionBinding.connection_id == connection.id,
                        ChannelSessionBinding.external_chat_id == event.external_chat_id,
                    )
                )
            ).scalar_one_or_none()
            if binding is not None:
                return binding.session_id, False

            title = (
                f"{connection.name}: {'group ' if event.is_group else ''}{event.external_chat_id}"
            )
            session_row = Session(
                title=title[:255],
                team_id=connection.team_id,
                created_by=connection.user_id,
                is_group=event.is_group,
            )
            db.add(session_row)
            await db.flush()
            await session_service.add_session_member(
                db,
                session_id=session_row.id,
                user_id=connection.user_id,
                role=MemberRole.OWNER,
            )
            db.add(
                ChannelSessionBinding(
                    connection_id=connection.id,
                    external_chat_id=event.external_chat_id,
                    session_id=session_row.id,
                    is_group=event.is_group,
                )
            )
            await record_audit(
                db,
                action="channels.binding.create",
                resource=f"channel_session_bindings/{connection.id}",
                user_id=connection.user_id,
                team_id=connection.team_id,
                session_id=session_row.id,
                detail={"chat_id": event.external_chat_id, "is_group": event.is_group},
            )
            await db.commit()
            return session_row.id, True

    async def _resolve_identity(
        self, connection: ChannelConnection, event: ChannelInboundEvent
    ) -> tuple[uuid.UUID | None, uuid.UUID | None]:
        """Upsert the speaker identity; return (identity_id, linked ovo user)."""
        async with self._database.session() as db:
            identity = (
                await db.execute(
                    select(ChannelIdentity).where(
                        ChannelIdentity.connection_id == connection.id,
                        ChannelIdentity.external_id == event.external_user_id,
                    )
                )
            ).scalar_one_or_none()
            now = datetime.now(UTC)
            if identity is None:
                identity = ChannelIdentity(
                    connection_id=connection.id,
                    external_id=event.external_user_id,
                    display_name=event.display_name[:255],
                    is_group=event.is_group,
                    last_seen_at=now,
                )
                db.add(identity)
            else:
                identity.display_name = event.display_name[:255]
                identity.last_seen_at = now
            await db.flush()
            identity_id = identity.id
            ovo_user_id = identity.ovo_user_id
            await db.commit()
            return identity_id, ovo_user_id

    async def _group_gate(
        self, connection: ChannelConnection, event: ChannelInboundEvent
    ) -> ChannelOutcome | None:
        """Apply the group policy; None = proceed, outcome = gated."""
        if not event.is_group:
            return None

        policy = connection.group_policy
        if policy == GroupPolicy.ALL.value:
            return None
        if policy == GroupPolicy.MENTION.value:
            if event.mentioned_bot:
                return None
            return ChannelOutcome(handled=False, reason="gated_not_mentioned")
        # ai_decides: the model decides via [NO_REPLY] — proceed.
        return None

    async def _store_user_turn(
        self,
        connection: ChannelConnection,
        session_id: uuid.UUID,
        content: str,
    ) -> uuid.UUID:
        async with self._database.session() as db:
            message = await session_service.store_message(
                db,
                team_id=connection.team_id,
                session_id=session_id,
                author_id=None,
                role=MessageRole.USER,
                kind=MessageKind.MESSAGE,
                content=content,
            )
            await db.commit()
            return message.id

    async def _resolve_approval(
        self,
        runtime: AgentRuntime,
        connection: ChannelConnection,
        session_id: uuid.UUID,
        decision: str,
        speaker_user_id: uuid.UUID | None = None,
        model_factory: Any = None,
    ) -> str:
        """Resolve the pending HITL approval from the IM channel."""
        from ovo_server.agent.mcp_tools import build_agent_mcp_package
        from ovo_server.agent.model_router import build_chat_model
        from ovo_server.services.agent_tools import (
            build_builtin_agent_tools,
            resolve_search_settings,
        )
        from ovo_server.services.model_resolver import record_llm_usage, resolve_model_config

        effective_user_id = speaker_user_id or connection.user_id
        async with self._database.session() as db:
            resolved = await resolve_model_config(
                db, self._settings, team_id=connection.team_id, user_id=effective_user_id
            )
            search_on, searxng_url = await resolve_search_settings(
                db, self._settings, team_id=connection.team_id, user_id=effective_user_id
            )
        model = model_factory(resolved) if model_factory else build_chat_model(resolved)

        mcp_tools = await build_agent_mcp_package(
            self._database,
            self._bus,
            self._settings,
            team_id=connection.team_id,
            speaker_user_id=speaker_user_id,
        )
        builtin_tools = build_builtin_agent_tools(
            self._database,
            self._bus,
            self._settings,
            team_id=connection.team_id,
            user_id=effective_user_id,
            native_search_enabled=search_on,
            searxng_url=searxng_url,
            channel_transport=self._transport,
        )

        request = RunRequest(
            team_id=connection.team_id,
            session_id=session_id,
            user_id=effective_user_id,
            content="",
            permission_mode=await self._team_permission_mode(connection.team_id),
        )
        outcome = await runtime.resume(
            request,
            model=model,
            decisions=[{"type": decision}],
            tools=[*builtin_tools, *mcp_tools],
        )

        # Persist the resumed assistant turn (durable; fans out via NATS).
        async with self._database.session() as db:
            if outcome.interrupted:
                await session_service.store_message(
                    db,
                    team_id=connection.team_id,
                    session_id=session_id,
                    author_id=None,
                    role=MessageRole.ASSISTANT,
                    kind=MessageKind.APPROVAL_REQUEST,
                    content=outcome.final_text or "Approval required",
                    detail={"actions": outcome.interrupt_payload.get("action_requests", [])},
                )
            else:
                await session_service.store_message(
                    db,
                    team_id=connection.team_id,
                    session_id=session_id,
                    author_id=None,
                    role=MessageRole.ASSISTANT,
                    kind=MessageKind.MESSAGE,
                    content=outcome.final_text,
                )
            await record_llm_usage(
                db,
                resolved=resolved,
                invoker_user_id=effective_user_id,
                session_id=session_id,
                **(outcome.usage or {}),
            )
            await db.commit()

        await self._bus.publish_event(
            team_session_events_subject(str(connection.team_id), str(session_id)),
            {
                "type": "message.created",
                "team_id": str(connection.team_id),
                "session_id": str(session_id),
                "role": "approval" if outcome.interrupted else "assistant",
                "channel": connection.kind,
            },
        )
        return outcome.final_text or ("Approved." if decision == "approve" else "Denied.")

    async def _run_agent_turn(
        self,
        runtime: AgentRuntime,
        connection: ChannelConnection,
        event: ChannelInboundEvent,
        session_id: uuid.UUID,
        speaker_user_id: uuid.UUID | None,
        model_factory: Any,
    ) -> str:
        """Run one agent turn with the speaker's three-tier MCP toolset."""
        from ovo_server.agent.mcp_tools import build_agent_mcp_package
        from ovo_server.agent.model_router import build_chat_model
        from ovo_server.services.agent_tools import (
            build_builtin_agent_tools,
            resolve_search_settings,
        )
        from ovo_server.services.attachments import build_multimodal_content, store_attachment
        from ovo_server.services.model_resolver import record_llm_usage, resolve_model_config
        from ovo_server.services.ssrf import validate_mcp_url

        effective_user_id = speaker_user_id or connection.user_id
        async with self._database.session() as db:
            resolved = await resolve_model_config(
                db, self._settings, team_id=connection.team_id, user_id=effective_user_id
            )
            search_on, searxng_url = await resolve_search_settings(
                db, self._settings, team_id=connection.team_id, user_id=effective_user_id
            )
        model = model_factory(resolved) if model_factory else build_chat_model(resolved)

        # Three-tier MCP assembly for THIS speaker (personal tier is isolated).
        mcp_tools = await build_agent_mcp_package(
            self._database,
            self._bus,
            self._settings,
            team_id=connection.team_id,
            speaker_user_id=speaker_user_id,
        )
        builtin_tools = build_builtin_agent_tools(
            self._database,
            self._bus,
            self._settings,
            team_id=connection.team_id,
            user_id=effective_user_id,
            native_search_enabled=search_on,
            searxng_url=searxng_url,
            channel_transport=self._transport,
        )

        # Download & persist any IM attachments into /cloud/attachments/...
        stored_paths: list[str] = []
        for att in event.attachments or []:
            att_url = str(att.get("url") or "")
            if not att_url:
                continue
            try:
                validate_mcp_url(att_url, allow_private=self._settings.mcp_allow_private_urls)
                import httpx

                async with httpx.AsyncClient(timeout=15.0, follow_redirects=False) as client:
                    resp = await client.get(att_url)
                    resp.raise_for_status()
                stored = await store_attachment(
                    self._settings,
                    team_id=connection.team_id,
                    filename=str(att.get("filename") or "attachment"),
                    data=resp.content,
                    content_type=str(att.get("content_type") or "") or None,
                )
                stored_paths.append(stored.path)
            except Exception as exc:  # noqa: BLE001 — never fail text turn on attachment error
                logger.warning("IM attachment ingest skipped: %s", exc)

        speaker_prefix = f"[{event.display_name}]: " if event.is_group else ""
        turn_content = await build_multimodal_content(
            f"{speaker_prefix}{event.text}",
            stored_paths,
            self._settings,
            connection.team_id,
        )
        request = RunRequest(
            team_id=connection.team_id,
            session_id=session_id,
            user_id=effective_user_id,
            content=turn_content,
            permission_mode=await self._team_permission_mode(connection.team_id),
        )
        outcome = await runtime.run(
            request, model=model, tools=[*builtin_tools, *mcp_tools]
        )

        # Persist the assistant turn (durable; fans out via NATS events).
        # An interrupted turn persists as an approval request — the chat then
        # becomes the HITL approval surface (approve/deny replies).
        async with self._database.session() as db:
            if outcome.interrupted:
                await session_service.store_message(
                    db,
                    team_id=connection.team_id,
                    session_id=session_id,
                    author_id=None,
                    role=MessageRole.ASSISTANT,
                    kind=MessageKind.APPROVAL_REQUEST,
                    content=outcome.final_text or "Approval required",
                    detail={"actions": outcome.interrupt_payload.get("action_requests", [])},
                )
            else:
                await session_service.store_message(
                    db,
                    team_id=connection.team_id,
                    session_id=session_id,
                    author_id=None,
                    role=MessageRole.ASSISTANT,
                    kind=MessageKind.MESSAGE,
                    content=outcome.final_text,
                )
            await record_llm_usage(
                db,
                resolved=resolved,
                invoker_user_id=effective_user_id,
                session_id=session_id,
                **(outcome.usage or {}),
            )
            await db.commit()

        await self._bus.publish_event(
            team_session_events_subject(str(connection.team_id), str(session_id)),
            {
                "type": "message.created",
                "team_id": str(connection.team_id),
                "session_id": str(session_id),
                "role": "approval" if outcome.interrupted else "assistant",
                "channel": connection.kind,
            },
        )
        if outcome.interrupted:
            return "Approval required. Reply 'approve' or 'deny' to decide."
        return outcome.final_text

    async def _team_permission_mode(self, team_id: uuid.UUID) -> str:
        async with self._database.session() as db:
            team = await db.get(Team, team_id)
            return team.permission_mode if team else "request_review"

    async def _finish(
        self,
        connection: ChannelConnection,
        event: ChannelInboundEvent,
        session_id: uuid.UUID,
        identity_id: uuid.UUID | None,
        reply: str | None,
    ) -> ChannelOutcome:
        """Apply the [NO_REPLY] silence rule and deliver the outbound message."""
        if reply is None or reply.strip() == NO_REPLY_TOKEN:
            return ChannelOutcome(
                handled=True,
                reason="silenced",
                session_id=session_id,
                identity_id=identity_id,
                reply=None,
            )

        adapter = get_adapter(connection.kind)
        credentials = _decrypt_connection_credentials(connection, self._settings)
        sent_status = await adapter.send(
            credentials, event.external_chat_id, reply, transport=self._transport
        )
        return ChannelOutcome(
            handled=True,
            reason="ok",
            session_id=session_id,
            identity_id=identity_id,
            reply=reply,
            sent_status=sent_status,
        )


def _approval_decision(text: str) -> str | None:
    """Map an IM text reply onto an approval decision; None when unrelated."""
    normalized = (text or "").strip().lower()
    if normalized in _APPROVE_WORDS:
        return "approve"
    if normalized in _DENY_WORDS:
        return "reject"
    return None


def _decrypt_connection_credentials(
    connection: ChannelConnection, settings: Settings
) -> dict[str, Any]:
    """Decrypt the connection's credential blob (in memory only)."""
    import json

    from ovo_server.core.security import decrypt_secret

    try:
        parsed = json.loads(decrypt_secret(connection.credentials, settings))
        return parsed if isinstance(parsed, dict) else {}
    except Exception:  # noqa: BLE001 — legacy/unparseable
        return {}
