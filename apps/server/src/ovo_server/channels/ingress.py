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

import hashlib
import logging
import secrets
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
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
    ChannelBindToken,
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
from ovo_server.services import pending_queue, session_service
from ovo_server.services.audit import record_audit
from ovo_server.services.idle_compact import idle_compact_manager

logger = logging.getLogger(__name__)

#: The silence token: the model may answer this to stay quiet in a group.
NO_REPLY_TOKEN = "[NO_REPLY]"

#: Friendly IM reply when neither personal nor org models are available.
_NO_MODEL_REPLY = (
    "当前没有可用的模型，请先在 OpenOctopus 网页端「设置 → 模型」配置 API Key，"
    "或加入已配置共享模型的组织。"
)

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

        # -- 1b) strict per-group serial processing lock (A completes before B) ---
        async with pending_queue.advisory_lock(
            self._database, f"channel_session:{session_id}"
        ):
            return await self._handle_locked(
                connection,
                event,
                session_id=session_id,
                model_factory=model_factory,
            )

    async def _handle_locked(
        self,
        connection: ChannelConnection,
        event: ChannelInboundEvent,
        *,
        session_id: uuid.UUID,
        model_factory: Any = None,
    ) -> ChannelOutcome:
        # -- 2) speaker identity (+ ovo user link for personal MCP isolation) ----
        identity_id, speaker_user_id = await self._resolve_identity(connection, event)

        # -- 2b) direct DM bind flow (org bot or explicit /bind) ------------------
        if not event.is_group:
            dm_cmd = event.text.strip().lower()
            if dm_cmd in ("/bind", "bind"):
                if speaker_user_id is not None:
                    return await self._finish(
                        connection,
                        event,
                        session_id,
                        identity_id,
                        "Your account is already connected to OpenOctopus.",
                        reason="already_linked",
                    )
                return await self._send_dm_bind_link(
                    connection, event, session_id=session_id, identity_id=identity_id
                )
            if speaker_user_id is None:
                async with self._database.session() as db:
                    team = await db.get(Team, connection.team_id)
                team_is_personal = bool(team.is_personal) if team is not None else False
                if not team_is_personal:
                    return await self._send_dm_bind_link(
                        connection, event, session_id=session_id, identity_id=identity_id
                    )

        # -- 3) unlinked speaker handling in group chats (Wave 5B Item 8) ---------
        if event.is_group and speaker_user_id is None:
            content = f"[{event.display_name} (unlinked)]: {event.text}"
            message_id = await self._store_user_turn(
                connection,
                session_id,
                content,
                detail={"unlinked": True, "untrusted": True},
            )
            await self._bus.publish_event(
                team_session_events_subject(str(connection.team_id), str(session_id)),
                {
                    "type": "message.created",
                    "team_id": str(connection.team_id),
                    "session_id": str(session_id),
                    "message_id": str(message_id),
                    "role": "user",
                    "channel": connection.kind,
                    "unlinked": True,
                },
            )
            if event.mentioned_bot:
                return await self._invite_unlinked_speaker(
                    connection, event, session_id=session_id, identity_id=identity_id
                )
            gated = await self._group_gate(connection, event)
            if gated is not None:
                return ChannelOutcome(
                    handled=False,
                    reason=gated.reason,
                    session_id=session_id,
                    identity_id=identity_id,
                )
            return ChannelOutcome(
                handled=False,
                reason="unlinked_context_only",
                session_id=session_id,
                identity_id=identity_id,
            )

        # -- 4) group gating (bypassed for interactive callbacks) -------------------
        if not event.callback_data:
            gated = await self._group_gate(connection, event)
            if gated is not None:
                return gated

        # -- 4b) Layer 1 + Layer 2 channel control commands (0-token, per-speaker) --
        from ovo_server.channels.adapters import TelegramAdapter
        from ovo_server.channels.commands import (
            handle_callback_action,
            handle_channel_command,
        )

        cmd_user_id = speaker_user_id or (connection.user_id if not event.is_group else None)
        if cmd_user_id is not None:
            cmd_result = None
            if event.callback_data:
                cmd_result = await handle_callback_action(
                    self._database,
                    session_id=session_id,
                    user_id=cmd_user_id,
                    data=event.callback_data,
                    team_id=connection.team_id,
                    channel_kind=connection.kind,
                )
                adapter = get_adapter(connection.kind)
                if isinstance(adapter, TelegramAdapter) and event.callback_query_id:
                    creds = _decrypt_connection_credentials(connection, self._settings)
                    await adapter.answer_callback_query(
                        creds,
                        event.callback_query_id,
                        cmd_result.callback_toast or cmd_result.reply,
                        transport=self._transport,
                    )
            else:
                cmd_result = await handle_channel_command(
                    self._database,
                    team_id=connection.team_id,
                    session_id=session_id,
                    user_id=cmd_user_id,
                    channel_kind=connection.kind,
                    text=event.text,
                    bus=self._bus,
                    settings=self._settings,
                )
            if cmd_result is not None:
                return await self._finish(
                    connection,
                    event,
                    session_id,
                    identity_id,
                    cmd_result.reply,
                    reply_markup=cmd_result.telegram_markup,
                    reason="command_handled",
                )

        # -- 5) persist the user turn + NATS fan-out ------------------------------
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

        # -- 6) HITL wake-up OR agent turn ----------------------------------------
        runtime = AgentRuntime(self._database, self._bus, self._settings)
        active_thread_id = await self._session_thread_id(session_id)
        pending = await runtime.get_pending_approval(session_id, thread_id=active_thread_id)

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
                    thread_id=active_thread_id,
                )
                return ChannelOutcome(
                    handled=True,
                    reason="approval_resolved",
                    session_id=session_id,
                    identity_id=identity_id,
                    reply=reply,
                )
            # Not an approve/deny reply: inform the sender what is pending,
            # including the one-tap Web approval link (v2.1).
            reply = (
                "There is a pending approval for this conversation. "
                "Reply 'approve' or 'reject' to decide, or open this link to "
                f"approve in one tap: {self._web_approval_link()}"
            )
            return await self._finish(connection, event, session_id, identity_id, reply)

        reply = await self._run_agent_turn(
            runtime,
            connection,
            event,
            session_id,
            speaker_user_id,
            model_factory,
            thread_id=active_thread_id,
        )
        return await self._finish(connection, event, session_id, identity_id, reply)

    async def _invite_unlinked_speaker(
        self,
        connection: ChannelConnection,
        event: ChannelInboundEvent,
        *,
        session_id: uuid.UUID,
        identity_id: uuid.UUID | None,
    ) -> ChannelOutcome:
        """Send a one-time DM registration/bind link to a stranger who @OvO'd."""
        adapter = get_adapter(connection.kind)
        credentials = _decrypt_connection_credentials(connection, self._settings)
        already_sent = False
        raw_token = secrets.token_urlsafe(24)
        token_hash = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()

        async with self._database.session() as db:
            identity = await db.get(ChannelIdentity, identity_id) if identity_id else None
            if identity is not None and identity.invite_dm_sent_at is not None:
                already_sent = True
            elif identity is not None:
                db.add(
                    ChannelBindToken(
                        identity_id=identity.id,
                        team_id=connection.team_id,
                        token_hash=token_hash,
                        expires_at=datetime.now(UTC) + timedelta(minutes=30),
                    )
                )
                await db.commit()

        if already_sent:
            return ChannelOutcome(
                handled=True,
                reason="unlinked_invite_already_sent",
                session_id=session_id,
                identity_id=identity_id,
            )

        bind_url = f"{self._settings.public_base_url.rstrip('/')}/#/channels/bind?token={raw_token}"
        dm_text = (
            f"Hi {event.display_name}! Open this link to connect your OpenOctopus "
            f"account so OvO can reply to you in group chats (expires in 30 min): {bind_url}"
        )
        dm_status: int | None = None
        try:
            dm_status = await adapter.send_dm(
                credentials, event.external_user_id, dm_text, transport=self._transport
            )
        except Exception as exc:  # noqa: BLE001 — fall back to polite group hint
            logger.warning("channel auto-DM failed: %s", exc)
            dm_status = None

        dm_ok = dm_status is not None and 200 <= dm_status < 300
        if identity_id is not None and dm_ok:
            async with self._database.session() as db:
                identity = await db.get(ChannelIdentity, identity_id)
                if identity is not None:
                    identity.invite_dm_sent_at = datetime.now(UTC)
                    await db.commit()

        group_hint = (
            f"Hi {event.display_name}, I sent you a DM with a link to connect your "
            "OpenOctopus account."
            if dm_ok
            else (
                f"Hi {event.display_name}, I couldn't send you a DM. Please link your "
                "account in OpenOctopus Settings -> Channels (or allow DMs from me)."
            )
        )
        sent_status = await adapter.send(
            credentials,
            event.external_chat_id,
            group_hint,
            transport=self._transport,
            reply_to_message_id=event.platform_message_id or None,
        )
        return ChannelOutcome(
            handled=True,
            reason="unlinked_invite_sent",
            session_id=session_id,
            identity_id=identity_id,
            reply=group_hint,
            sent_status=sent_status,
            detail={"dm_sent": dm_ok, "dm_status": dm_status},
        )

    async def _send_dm_bind_link(
        self,
        connection: ChannelConnection,
        event: ChannelInboundEvent,
        *,
        session_id: uuid.UUID,
        identity_id: uuid.UUID | None,
    ) -> ChannelOutcome:
        """Issue a fresh 30-min bind token and reply directly in the DM chat."""
        adapter = get_adapter(connection.kind)
        credentials = _decrypt_connection_credentials(connection, self._settings)
        raw_token = secrets.token_urlsafe(24)
        token_hash = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()

        async with self._database.session() as db:
            if identity_id is not None:
                db.add(
                    ChannelBindToken(
                        identity_id=identity_id,
                        team_id=connection.team_id,
                        token_hash=token_hash,
                        expires_at=datetime.now(UTC) + timedelta(minutes=30),
                    )
                )
                await db.commit()

        bind_url = f"{self._settings.public_base_url.rstrip('/')}/#/channels/bind?token={raw_token}"
        dm_text = (
            f"Hi {event.display_name}! Open this link to connect your OpenOctopus "
            f"account (expires in 30 min): {bind_url}"
        )
        sent_status = await adapter.send(
            credentials,
            event.external_chat_id,
            dm_text,
            transport=self._transport,
            reply_to_message_id=event.platform_message_id or None,
        )
        if identity_id is not None and 200 <= sent_status < 300:
            async with self._database.session() as db:
                identity = await db.get(ChannelIdentity, identity_id)
                if identity is not None:
                    identity.invite_dm_sent_at = datetime.now(UTC)
                    await db.commit()
        return ChannelOutcome(
            handled=True,
            reason="unlinked_dm_bind_sent",
            session_id=session_id,
            identity_id=identity_id,
            reply=dm_text,
            sent_status=sent_status,
        )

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
                kind=session_service.SESSION_KIND_CHANNEL,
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

    async def _session_thread_id(self, session_id: uuid.UUID) -> uuid.UUID:
        async with self._database.session() as db:
            row = await db.get(Session, session_id)
            if row is None:
                return session_id
            return session_service.effective_thread_id(row)

    async def _store_user_turn(
        self,
        connection: ChannelConnection,
        session_id: uuid.UUID,
        content: str,
        *,
        detail: dict[str, object] | None = None,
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
                detail=detail,
            )
            session_row = await db.get(Session, session_id)
            if session_row is not None:
                message.thread_id = session_service.effective_thread_id(session_row)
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
        thread_id: uuid.UUID | None = None,
    ) -> str:
        """Resolve the pending HITL approval from the IM channel."""
        from ovo_server.agent.mcp_tools import build_agent_mcp_package
        from ovo_server.agent.model_router import build_chat_model
        from ovo_server.services.agent_tools import (
            build_builtin_agent_tools,
            resolve_search_settings,
        )
        from ovo_server.services.model_resolver import (
            ModelAccessDeniedError,
            NoModelConfiguredError,
            record_llm_usage,
            resolve_model_config,
        )

        effective_user_id = speaker_user_id or connection.user_id
        await idle_compact_manager.cancel(session_id)
        conn_id, model_name, variant, perm_mode = await self._member_preferences(
            session_id, effective_user_id
        )
        async with self._database.session() as db:
            sess_row = await db.get(Session, session_id)
            session_is_group = bool(sess_row.is_group) if sess_row is not None else False
            try:
                resolved = await resolve_model_config(
                    db,
                    self._settings,
                    team_id=connection.team_id,
                    user_id=effective_user_id,
                    connection_id=conn_id,
                    model_name=model_name,
                    variant=variant,
                    fallback_on_stale_connection=True,
                )
            except (NoModelConfiguredError, ModelAccessDeniedError):
                return _NO_MODEL_REPLY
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
        from ovo_server.agent.skills_loader import build_self_management_tools

        builtin_tools = build_builtin_agent_tools(
            self._database,
            self._bus,
            self._settings,
            team_id=connection.team_id,
            user_id=effective_user_id,
            native_search_enabled=search_on,
            searxng_url=searxng_url,
            channel_transport=self._transport,
            is_group=session_is_group,
        )
        self_mgmt_tools = build_self_management_tools(
            self._database,
            self._settings,
            team_id=connection.team_id,
            user_id=effective_user_id,
        )

        request = RunRequest(
            team_id=connection.team_id,
            session_id=session_id,
            user_id=effective_user_id,
            content="",
            permission_mode=perm_mode,
            thread_id=thread_id,
            is_group=session_is_group,
        )
        outcome = await runtime.resume(
            request,
            model=model,
            decisions=[{"type": decision}],
            tools=[*builtin_tools, *self_mgmt_tools, *mcp_tools],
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
            if resolved.connection_id is not None and resolved.model_name:
                from ovo_server.channels.commands import ensure_session_member
                from ovo_server.models import User

                effective_variant = (
                    variant if resolved.connection_id == conn_id else resolved.variant
                )
                member_row = await ensure_session_member(
                    db, session_id=session_id, user_id=effective_user_id
                )
                if (
                    member_row.model_connection_id is None
                    or member_row.model_connection_id != resolved.connection_id
                ):
                    member_row.model_connection_id = resolved.connection_id
                    member_row.model_name = resolved.model_name
                    member_row.model_variant = effective_variant
                user_row = await db.get(User, effective_user_id)
                if user_row is not None:
                    user_row.last_model_connection_id = resolved.connection_id
                    user_row.last_model_name = resolved.model_name
                    user_row.last_model_variant = effective_variant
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
        *,
        thread_id: uuid.UUID | None = None,
    ) -> str:
        """Run one agent turn with the speaker's three-tier MCP toolset."""
        from ovo_server.agent.mcp_tools import build_agent_mcp_package
        from ovo_server.agent.model_router import build_chat_model
        from ovo_server.services.agent_tools import (
            build_builtin_agent_tools,
            resolve_search_settings,
        )
        from ovo_server.services.attachments import build_multimodal_content, store_attachment
        from ovo_server.services.model_resolver import (
            ModelAccessDeniedError,
            NoModelConfiguredError,
            record_llm_usage,
            resolve_model_config,
        )
        from ovo_server.services.ssrf import validate_mcp_url

        effective_user_id = speaker_user_id or connection.user_id
        await idle_compact_manager.cancel(session_id)
        conn_id, model_name, variant, perm_mode = await self._member_preferences(
            session_id, effective_user_id
        )
        async with self._database.session() as db:
            try:
                resolved = await resolve_model_config(
                    db,
                    self._settings,
                    team_id=connection.team_id,
                    user_id=effective_user_id,
                    connection_id=conn_id,
                    model_name=model_name,
                    variant=variant,
                    fallback_on_stale_connection=True,
                )
            except (NoModelConfiguredError, ModelAccessDeniedError):
                return _NO_MODEL_REPLY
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
            is_group=event.is_group,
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
        from ovo_server.agent.skills_loader import build_self_management_tools

        self_mgmt_tools = build_self_management_tools(
            self._database,
            self._settings,
            team_id=connection.team_id,
            user_id=effective_user_id,
        )
        request = RunRequest(
            team_id=connection.team_id,
            session_id=session_id,
            user_id=effective_user_id,
            content=turn_content,
            permission_mode=perm_mode,
            thread_id=thread_id,
            is_group=event.is_group,
        )
        outcome = await runtime.run(
            request,
            model=model,
            tools=[*builtin_tools, *self_mgmt_tools, *mcp_tools],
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
            if resolved.connection_id is not None and resolved.model_name:
                from ovo_server.channels.commands import ensure_session_member
                from ovo_server.models import User

                effective_variant = (
                    variant if resolved.connection_id == conn_id else resolved.variant
                )
                member_row = await ensure_session_member(
                    db, session_id=session_id, user_id=effective_user_id
                )
                if (
                    member_row.model_connection_id is None
                    or member_row.model_connection_id != resolved.connection_id
                ):
                    member_row.model_connection_id = resolved.connection_id
                    member_row.model_name = resolved.model_name
                    member_row.model_variant = effective_variant
                user_row = await db.get(User, effective_user_id)
                if user_row is not None:
                    user_row.last_model_connection_id = resolved.connection_id
                    user_row.last_model_name = resolved.model_name
                    user_row.last_model_variant = effective_variant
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
            return (
                "Approval required. Reply 'approve' or 'reject' to decide, or open "
                f"this link to approve in one tap: {self._web_approval_link()}"
            )
        return outcome.final_text

    def _web_approval_link(self) -> str:
        """v2.1: one-tap Web approval link appended to every paused-approval notice."""
        base = self._settings.public_base_url.rstrip("/")
        return f"{base}/#/chat"

    async def _member_preferences(
        self, session_id: uuid.UUID, user_id: uuid.UUID
    ) -> tuple[uuid.UUID | None, str | None, str | None, str]:
        from ovo_server.models import SessionMember, User

        async with self._database.session() as db:
            member = await db.get(SessionMember, (session_id, user_id))
            user = await db.get(User, user_id)
            perm = (
                (member.permission_mode if member is not None else None)
                or (user.default_permission_mode if user is not None else None)
                or "request_review"
            )
            if member is not None and member.model_connection_id is not None:
                conn_id = member.model_connection_id
                model_name = member.model_name
                variant = member.model_variant
            elif user is not None and user.last_model_connection_id is not None:
                conn_id = user.last_model_connection_id
                model_name = user.last_model_name
                variant = user.last_model_variant
            else:
                conn_id = None
                model_name = None
                variant = None
            return conn_id, model_name, variant, perm

    async def _user_permission_mode(self, user_id: uuid.UUID) -> str:
        from ovo_server.models import User

        async with self._database.session() as db:
            user = await db.get(User, user_id)
            return (user.default_permission_mode if user else None) or "request_review"

    async def _finish(
        self,
        connection: ChannelConnection,
        event: ChannelInboundEvent,
        session_id: uuid.UUID,
        identity_id: uuid.UUID | None,
        reply: str | None,
        *,
        reply_markup: dict[str, Any] | None = None,
        reason: str = "ok",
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
            credentials,
            event.external_chat_id,
            reply,
            transport=self._transport,
            reply_to_message_id=(event.platform_message_id or None) if event.is_group else None,
            reply_markup=reply_markup,
        )
        return ChannelOutcome(
            handled=True,
            reason=reason,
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
