from __future__ import annotations

import asyncio
import json
import logging
from collections import deque
from collections.abc import Hashable, Sequence
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Literal, Protocol, cast
from uuid import UUID, uuid4, uuid5

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession
from sqlalchemy.sql.elements import ColumnElement

from openctopus_server.async_utils import KeyedLockManager, await_future_cancellation_safe
from openctopus_server.chat.interactions import parse_channel_decision
from openctopus_server.chat.runner import wake_interaction
from openctopus_server.chat.types import AcceptedMessage
from openctopus_server.config import resolve_public_base_url
from openctopus_server.db.models import (
    ChannelBinding,
    ChannelMessageReceipt,
    DiscordConfig,
    PendingMessage,
    Session,
    SlackConfig,
    TelegramConfig,
    WeComConfig,
)
from openctopus_server.services.channel_bindings import observe_channel_member
from openctopus_server.services.channels import SINGLETON_BOT_ROW_ID
from openctopus_server.services.identities import (
    issue_claim_link,
    resolve_linked_identity,
)
from openctopus_server.services.inbound import lock_inbound_identity
from openctopus_server.services.interactions import (
    list_pending_for_session,
)
from openctopus_server.services.interactions import (
    resolve as resolve_interaction,
)
from openctopus_server.services.messages import publish_inbound_locked

from .attachments import (
    OwnerAttachmentResolution,
    OwnerAttachmentResolutionResolver,
)
from .group_gate import GroupGate
from .types import (
    ChannelContextMessage,
    ChannelEvent,
    ExternalChannel,
    GroupReplyMode,
    InboundMessage,
    InboundSender,
    SenderClassification,
    SessionScope,
    ToolProfile,
    context_attachments_from_descriptors,
)

type IngressDisposition = Literal[
    "accepted",
    "duplicate",
    "ignored",
    "attachment_rejected",
    "owner_attachment_unsupported",
    "unlinked_rejected",
    "shutting_down",
]

_EXTERNAL_MESSAGE_NAMESPACE = UUID("928482e7-ea9f-4a3d-81e8-3bca8946baa9")
_LOGGER = logging.getLogger(__name__)
_MAX_CONTEXT_MESSAGES = 100
_MAX_CONTEXT_CHARS = 64_000
_MAX_TRIGGER_TEXT_CHARS = 32_000
_ATTACHMENT_REJECTION = (
    "Attachments from this non-owner sender were not accepted."
)
_ATTACHMENT_ONLY_REJECTION = "Attachments from non-owner senders are not accepted."
_OWNER_ATTACHMENT_ONLY_REJECTION = (
    "Your attachments could not be accepted. Send a new message with supported files."
)
_MENTION_ONLY_PROMPT = "请在@OvO后写明问题"
_PASSIVE_CONTEXT_MAX = 20
_GROUP_BATCH_MAX = 20


@dataclass(frozen=True, slots=True)
class ChannelBindingSnapshot:
    platform: ExternalChannel
    bot_identity: str
    binding_generation: UUID
    oauth_configured: bool = False
    group_mode: GroupReplyMode = "mention"
    group_reply_guidance: str | None = None


@dataclass(frozen=True, slots=True)
class PolicyNotice:
    delivery_key: str
    user_id: UUID | None
    channel: ExternalChannel
    chat_id: str
    binding_generation: UUID
    source_message_id: str
    content: str


@dataclass(frozen=True, slots=True)
class ExternalIngressResult:
    disposition: IngressDisposition
    reason: str | None = None
    message_id: UUID | None = None
    session_id: UUID | None = None
    context_included_count: int = 0
    context_omitted_count: int = 0


class IngressRuntime(Protocol):
    runner_instance_id: UUID

    def session_operation(
        self,
        session_id: UUID,
    ) -> AbstractAsyncContextManager[None]: ...

    async def schedule(self, accepted: AcceptedMessage) -> None: ...


class CurrentRuntimeFence(Protocol):
    async def __call__(
        self,
        *,
        platform: ExternalChannel,
        binding_generation: UUID,
        runtime_generation: UUID,
    ) -> bool: ...


class ChannelConfigLoader(Protocol):
    async def __call__(
        self,
        db: AsyncSession,
        *,
        platform: ExternalChannel,
        for_update: bool,
    ) -> ChannelBindingSnapshot | None: ...


class ChannelContextFetcher(Protocol):
    async def __call__(
        self,
        event: ChannelEvent,
        *,
        limit: int,
    ) -> Sequence[ChannelContextMessage]: ...


class PolicyDelivery(Protocol):
    async def __call__(self, notice: PolicyNotice) -> None: ...


class ProcessingReactionHook(Protocol):
    async def __call__(
        self,
        *,
        channel: ExternalChannel,
        chat_id: str,
        source_message_id: str | None,
    ) -> None: ...


@dataclass(frozen=True, slots=True)
class _ContextSelection:
    included: tuple[ChannelContextMessage, ...]
    receipt_dispositions: tuple[tuple[str, Literal["context", "context_omitted"]], ...]
    omitted_count: int


@dataclass(frozen=True, slots=True)
class _PublishOutcome:
    result: ExternalIngressResult
    accepted: AcceptedMessage | None = None


class ChannelIngress:
    def __init__(
        self,
        engine: AsyncEngine,
        runtime: IngressRuntime,
        *,
        is_current_runtime: CurrentRuntimeFence,
        config_loader: ChannelConfigLoader | None = None,
        context_fetcher: ChannelContextFetcher | None = None,
        policy_delivery: PolicyDelivery | None = None,
        owner_attachment_resolver: OwnerAttachmentResolutionResolver | None = None,
        processing_reaction: ProcessingReactionHook | None = None,
        group_gate: GroupGate | None = None,
    ) -> None:
        self._engine = engine
        self._runtime = runtime
        self._is_current_runtime = is_current_runtime
        self._config_loader = config_loader or _load_current_config
        self._context_fetcher = context_fetcher
        self._policy_delivery = policy_delivery
        self._owner_attachment_resolver = owner_attachment_resolver
        self._processing_reaction = processing_reaction
        self._group_gate = group_gate or GroupGate()
        self._passive_context: dict[
            tuple[ExternalChannel, UUID, str], deque[ChannelContextMessage]
        ] = {}
        self._group_batch_tasks: dict[
            tuple[ExternalChannel, UUID, str], asyncio.Task[None]
        ] = {}
        self._group_batches: dict[
            tuple[ExternalChannel, UUID, str], list[ChannelEvent]
        ] = {}
        self._event_locks: KeyedLockManager[Hashable] = KeyedLockManager()
        self._route_locks: KeyedLockManager[Hashable] = KeyedLockManager()
        self._gate_open = True
        self._active_operations = 0
        self._operations_drained = asyncio.Event()
        self._operations_drained.set()

    @property
    def active_operations(self) -> int:
        return self._active_operations

    @property
    def active_event_locks(self) -> int:
        return self._event_locks.size

    @property
    def active_route_locks(self) -> int:
        return self._route_locks.size

    def close_gate(self) -> None:
        self._gate_open = False
        for key, task in list(self._group_batch_tasks.items()):
            if not task.done():
                task.cancel()
            self._group_batch_tasks.pop(key, None)
        self._group_batches.clear()

    async def drain(self, *, timeout: float = 15.0) -> None:
        if self._active_operations == 0:
            return
        waiter = asyncio.create_task(self._operations_drained.wait())
        try:
            async with asyncio.timeout(timeout):
                await await_future_cancellation_safe(waiter)
        except TimeoutError:
            waiter.cancel()
            await asyncio.gather(waiter, return_exceptions=True)
            _LOGGER.warning(
                "Channel ingress drain timed out with %d active operation(s)",
                self._active_operations,
            )

    async def accept_external(
        self,
        *,
        event: ChannelEvent,
        _auto_reply: bool = False,
    ) -> ExternalIngressResult:
        if not self._begin_operation():
            return ExternalIngressResult("shutting_down")
        try:
            return await self._accept_external(event=event, _auto_reply=_auto_reply)
        finally:
            self._finish_operation()

    async def _accept_external(
        self,
        *,
        event: ChannelEvent,
        _auto_reply: bool = False,
    ) -> ExternalIngressResult:
        event = replace(event, text=event.text.strip())
        if event.sender_kind != "human":
            if event.conversation_kind != "dm":
                self._remember_passive_context(event)
            return ExternalIngressResult("ignored", reason="non_human_sender")
        if len(event.text) > _MAX_TRIGGER_TEXT_CHARS:
            return ExternalIngressResult("ignored", reason="text_too_long")
        if not await self._runtime_is_current(event):
            return ExternalIngressResult("ignored", reason="stale_runtime")

        event_key = (
            event.platform,
            event.binding_generation,
            event.chat_id,
            event.source_message_id,
        )
        async with self._event_locks.hold(event_key):
            message_id = external_message_id(event)
            duplicate, binding, linked_user_id = await self._precheck_event(event)
            if duplicate:
                return ExternalIngressResult(
                    "duplicate",
                    reason="already_processed",
                    message_id=message_id,
                )

            binding_reason = _binding_mismatch_reason(binding, event)
            if binding_reason is not None:
                return ExternalIngressResult("ignored", reason=binding_reason)
            assert binding is not None

            group_key = (event.platform, event.binding_generation, event.chat_id)
            if _auto_reply:
                if (
                    event.conversation_kind == "dm"
                    or event.explicitly_mentions_bot
                    or event.reply_to_bot
                    or binding.group_mode != "ai_decides"
                ):
                    return ExternalIngressResult(
                        "ignored", reason="not_auto_candidate", message_id=message_id
                    )
                if not self._group_gate.allow_auto_evaluation(group_key):
                    return ExternalIngressResult(
                        "ignored", reason="group_rate_limited", message_id=message_id
                    )
                self._group_gate.note_bot_activity(group_key)
                return await self._accept_trigger_event(
                    event=event,
                    message_id=message_id,
                    binding=binding,
                    linked_user_id=linked_user_id,
                    auto_reply=True,
                )

            if event.conversation_kind == "dm":
                return await self._accept_trigger_event(
                    event=event,
                    message_id=message_id,
                    binding=binding,
                    linked_user_id=linked_user_id,
                    auto_reply=False,
                )

            decision = self._group_gate.decide(
                event,
                group_mode=binding.group_mode,
                linked=linked_user_id is not None,
                key=group_key,
            )
            if decision.action == "context_only":
                self._remember_passive_context(event)
                return ExternalIngressResult(
                    "ignored", reason=decision.reason, message_id=message_id
                )
            if decision.action == "evaluate":
                self._remember_passive_context(event)
                self._queue_group_candidate(group_key, event)
                return ExternalIngressResult(
                    "ignored", reason="debounce_queued", message_id=message_id
                )
            self._cancel_group_batch(group_key)
            self._group_gate.note_bot_activity(group_key)
            return await self._accept_trigger_event(
                event=event,
                message_id=message_id,
                binding=binding,
                linked_user_id=linked_user_id,
                auto_reply=False,
            )

    async def _accept_trigger_event(
        self,
        *,
        event: ChannelEvent,
        message_id: UUID,
        binding: ChannelBindingSnapshot,
        linked_user_id: UUID | None,
        auto_reply: bool,
    ) -> ExternalIngressResult:
        if linked_user_id is None:
            return await self._reject_unlinked(
                event=event,
                message_id=message_id,
                oauth_configured=binding.oauth_configured,
            )

        user_id = linked_user_id
        classification: SenderClassification = "owner"
        attachment_resolution: OwnerAttachmentResolution | None = None
        if event.attachments:
            if self._owner_attachment_resolver is None:
                return ExternalIngressResult(
                    "owner_attachment_unsupported",
                    reason="owner_attachment_resolver_unavailable",
                    message_id=message_id,
                )
            attachment_resolution = await self._owner_attachment_resolver(
                user_id=user_id,
                event=event,
                message_id=message_id,
            )
        return await self._complete_event(
            user_id=user_id,
            event=event,
            message_id=message_id,
            binding=binding,
            classification=classification,
            attachment_resolution=attachment_resolution,
            auto_reply=auto_reply,
        )

    def _begin_operation(self) -> bool:
        if not self._gate_open:
            return False
        self._active_operations += 1
        if self._active_operations == 1:
            self._operations_drained.clear()
        return True

    def _finish_operation(self) -> None:
        self._active_operations -= 1
        if self._active_operations == 0:
            self._operations_drained.set()

    async def _complete_event(
        self,
        *,
        user_id: UUID,
        event: ChannelEvent,
        message_id: UUID,
        binding: ChannelBindingSnapshot,
        classification: SenderClassification,
        attachment_resolution: OwnerAttachmentResolution | None,
        auto_reply: bool = False,
    ) -> ExternalIngressResult:
        attachments_published = False
        try:
            if attachment_resolution is not None:
                if not await self._runtime_is_current(event):
                    return ExternalIngressResult(
                        "ignored",
                        reason="stale_runtime",
                        message_id=message_id,
                    )
                if (
                    not attachment_resolution.attachment_refs
                    and not event.text.strip()
                ):
                    return await self._reject_attachment_only(
                        user_id=user_id,
                        event=event,
                        message_id=message_id,
                        expected_classification="owner",
                    )

            if (
                not event.text.strip()
                and (
                    attachment_resolution is None
                    or not attachment_resolution.attachment_refs
                )
            ):
                if (
                    event.conversation_kind != "dm"
                    and event.explicitly_mentions_bot
                ):
                    return await self._prompt_mention_only(
                        user_id=user_id,
                        event=event,
                        message_id=message_id,
                        expected_classification=classification,
                    )
                return ExternalIngressResult(
                    "ignored",
                    reason="empty_message",
                    message_id=message_id,
                )

            context = await self._fetch_context(event)
            if not await self._runtime_is_current(event):
                return ExternalIngressResult(
                    "ignored",
                    reason="stale_runtime",
                    message_id=message_id,
                )

            session_scope = _event_session_scope(event)
            route_key: tuple[object, ...] = (
                (
                    "channel",
                    event.platform,
                    binding.bot_identity,
                    event.chat_id,
                )
                if session_scope == "channel"
                else (
                    user_id,
                    event.platform,
                    binding.bot_identity,
                    event.chat_id,
                )
            )
            async with self._route_locks.hold(route_key):
                publishing = asyncio.create_task(
                    self._publish(
                        user_id=user_id,
                        event=event,
                        message_id=message_id,
                        bot_identity=binding.bot_identity,
                        expected_classification=classification,
                        resolved_content=(
                            attachment_resolution.content
                            if attachment_resolution is not None
                            else None
                        ),
                        attachment_refs=(
                            attachment_resolution.attachment_refs
                            if attachment_resolution is not None
                            else ()
                        ),
                        raw_context=context,
                        auto_reply=auto_reply,
                    )
                )
                try:
                    outcome = await await_future_cancellation_safe(publishing)
                except BaseException:
                    attachments_published = _accepted_publish_result(publishing)
                    raise
                if outcome.accepted is None:
                    return outcome.result

                attachments_published = True
                handoff = asyncio.create_task(self._runtime.schedule(outcome.accepted))
                await await_future_cancellation_safe(handoff)
                if self._processing_reaction is not None:
                    try:
                        await self._processing_reaction(
                            channel=event.platform,
                            chat_id=event.chat_id,
                            source_message_id=event.source_message_id,
                        )
                    except asyncio.CancelledError:
                        raise
                    except Exception:
                        pass
                return outcome.result
        finally:
            if not attachments_published:
                await _cleanup_resolution(attachment_resolution)

    async def _precheck_event(
        self,
        event: ChannelEvent,
    ) -> tuple[bool, ChannelBindingSnapshot | None, UUID | None]:
        """Run receipt dedupe, binding check, and linked identity lookup in one DB session."""
        async with AsyncSession(self._engine) as db:
            receipt_id = await db.scalar(
                select(ChannelMessageReceipt.id).where(*_receipt_identity(event))
            )
            if receipt_id is not None:
                await db.rollback()
                return True, None, None
            binding = await self._config_loader(
                db,
                platform=event.platform,
                for_update=False,
            )
            if _binding_mismatch_reason(binding, event) is not None:
                await db.rollback()
                return False, binding, None
            if binding is not None:
                binding = await _hydrate_group_binding(
                    db, binding, platform=event.platform, chat_id=event.chat_id
                )
            identity = await resolve_linked_identity(
                db,
                platform=event.platform,
                platform_user_id=event.sender_id,
            )
            linked_user_id = identity.user_id if identity is not None else None
            await db.rollback()
            return False, binding, linked_user_id

    async def _reject_unlinked(
        self,
        *,
        event: ChannelEvent,
        message_id: UUID,
        oauth_configured: bool,
    ) -> ExternalIngressResult:
        if not await self._runtime_is_current(event):
            return ExternalIngressResult(
                "ignored",
                reason="stale_runtime",
                message_id=message_id,
            )

        issued: tuple[str, object] | None = None
        async with AsyncSession(self._engine) as db:
            try:
                if not await self._runtime_is_current(event):
                    await db.rollback()
                    return ExternalIngressResult(
                        "ignored",
                        reason="stale_runtime",
                        message_id=message_id,
                    )
                binding = await self._config_loader(
                    db,
                    platform=event.platform,
                    for_update=True,
                )
                binding_reason = _binding_mismatch_reason(binding, event)
                if binding_reason is not None:
                    await db.rollback()
                    return ExternalIngressResult(
                        "ignored",
                        reason=binding_reason,
                        message_id=message_id,
                    )
                receipt_id = await db.scalar(
                    select(ChannelMessageReceipt.id).where(*_receipt_identity(event))
                )
                if receipt_id is not None:
                    await db.rollback()
                    return ExternalIngressResult(
                        "duplicate",
                        reason="already_processed",
                        message_id=message_id,
                    )
                oauth_configured = (
                    binding.oauth_configured if binding is not None else oauth_configured
                )
                issued = await issue_claim_link(
                    db,
                    platform=event.platform,
                    platform_user_id=event.sender_id,
                    platform_username=event.sender_display_name,
                    source_chat_id=event.chat_id,
                    dm_chat_id=(
                        event.chat_id if event.conversation_kind == "dm" else None
                    ),
                )
                db.add(
                    _receipt(
                        user_id=None,
                        event=event,
                        session_id=None,
                        disposition="unlinked_rejected",
                    )
                )
                await db.commit()
            except BaseException:
                await db.rollback()
                raise

        if issued is not None and self._policy_delivery is not None:
            raw_token, _ = issued
            target_chat_id, content = _unlinked_notice_target_and_text(
                event=event,
                raw_token=raw_token,
                oauth_configured=oauth_configured,
            )
            notice = PolicyNotice(
                delivery_key=f"unlinked-policy:{message_id}",
                user_id=None,
                channel=event.platform,
                chat_id=target_chat_id,
                binding_generation=event.binding_generation,
                source_message_id=event.source_message_id,
                content=content,
            )
            delivery = asyncio.create_task(self._policy_delivery(notice))
            await await_future_cancellation_safe(delivery)

        return ExternalIngressResult(
            "unlinked_rejected",
            reason="unlinked_sender",
            message_id=message_id,
        )

    async def _reject_attachment_only(
        self,
        *,
        user_id: UUID,
        event: ChannelEvent,
        message_id: UUID,
        expected_classification: SenderClassification,
    ) -> ExternalIngressResult:
        return await self._deliver_policy_only(
            user_id=user_id,
            event=event,
            message_id=message_id,
            expected_classification=expected_classification,
            receipt_disposition="attachment_rejected",
            delivery_key_prefix="attachment-policy",
            content=(
                _OWNER_ATTACHMENT_ONLY_REJECTION
                if expected_classification == "owner"
                else _ATTACHMENT_ONLY_REJECTION
            ),
            disposition="attachment_rejected",
            reason=(
                "owner_attachments_failed"
                if expected_classification == "owner"
                else None
            ),
        )

    async def _prompt_mention_only(
        self,
        *,
        user_id: UUID,
        event: ChannelEvent,
        message_id: UUID,
        expected_classification: SenderClassification,
    ) -> ExternalIngressResult:
        return await self._deliver_policy_only(
            user_id=user_id,
            event=event,
            message_id=message_id,
            expected_classification=expected_classification,
            receipt_disposition="trigger",
            delivery_key_prefix="empty-policy",
            content=_MENTION_ONLY_PROMPT,
            disposition="ignored",
            reason="empty_message_prompted",
        )

    async def _deliver_policy_only(
        self,
        *,
        user_id: UUID,
        event: ChannelEvent,
        message_id: UUID,
        expected_classification: SenderClassification,
        receipt_disposition: Literal["trigger", "attachment_rejected"],
        delivery_key_prefix: str,
        content: str,
        disposition: IngressDisposition,
        reason: str | None,
    ) -> ExternalIngressResult:
        if not await self._runtime_is_current(event):
            return ExternalIngressResult(
                "ignored",
                reason="stale_runtime",
                message_id=message_id,
            )

        async with AsyncSession(self._engine) as db:
            try:
                provisional = _inbound_message(
                    user_id=user_id,
                    event=event,
                    message_id=message_id,
                    session_id=message_id,
                    bot_identity="policy-only",
                    classification=expected_classification,
                    context=(),
                )
                user = await lock_inbound_identity(db, provisional)
                if user is None:
                    await db.rollback()
                    return ExternalIngressResult("ignored", reason="missing_user")
                if not await self._runtime_is_current(event):
                    await db.rollback()
                    return ExternalIngressResult(
                        "ignored",
                        reason="stale_runtime",
                        message_id=message_id,
                    )
                binding = await self._config_loader(
                    db,
                    platform=event.platform,
                    for_update=True,
                )
                binding_reason = _binding_mismatch_reason(binding, event)
                if binding_reason is not None:
                    await db.rollback()
                    return ExternalIngressResult(
                        "ignored",
                        reason=binding_reason,
                        message_id=message_id,
                    )
                identity = await resolve_linked_identity(
                    db,
                    platform=event.platform,
                    platform_user_id=event.sender_id,
                )
                if identity is None or identity.user_id != user_id:
                    await db.rollback()
                    return ExternalIngressResult(
                        "ignored",
                        reason="unauthorized",
                        message_id=message_id,
                    )

                receipt_id = await db.scalar(
                    select(ChannelMessageReceipt.id).where(
                        *_receipt_identity(event),
                    )
                )
                if receipt_id is not None:
                    await db.rollback()
                    return ExternalIngressResult(
                        "duplicate",
                        reason="already_processed",
                        message_id=message_id,
                    )
                db.add(
                    _receipt(
                        user_id=user_id,
                        event=event,
                        session_id=None,
                        disposition=receipt_disposition,
                    )
                )
                await db.commit()
            except BaseException:
                await db.rollback()
                raise

        if self._policy_delivery is not None:
            notice = PolicyNotice(
                delivery_key=f"{delivery_key_prefix}:{message_id}",
                user_id=user_id,
                channel=event.platform,
                chat_id=event.chat_id,
                binding_generation=event.binding_generation,
                source_message_id=event.source_message_id,
                content=content,
            )
            delivery = asyncio.create_task(self._policy_delivery(notice))
            await await_future_cancellation_safe(delivery)
        return ExternalIngressResult(
            disposition,
            reason=reason,
            message_id=message_id,
        )

    def _passive_messages(self, event: ChannelEvent) -> tuple[ChannelContextMessage, ...]:
        key = (event.platform, event.binding_generation, event.chat_id)
        return tuple(self._passive_context.get(key, ()))

    def _remember_passive_context(self, event: ChannelEvent) -> None:
        if event.conversation_kind == "dm":
            return
        text = event.text.strip()
        if not text and not event.attachments:
            return
        key = (event.platform, event.binding_generation, event.chat_id)
        buffer = self._passive_context.get(key)
        if buffer is None:
            buffer = deque(maxlen=_PASSIVE_CONTEXT_MAX)
            self._passive_context[key] = buffer
        if event.source_message_id and any(
            item.source_message_id == event.source_message_id for item in buffer
        ):
            return
        summaries = tuple(
            f"{item.filename} ({item.content_type})"
            if item.content_type
            else item.filename
            for item in event.attachments
        )
        buffer.append(
            ChannelContextMessage(
                source_message_id=event.source_message_id,
                sender_id=event.sender_id,
                sender_display_name=event.sender_display_name,
                sent_at=datetime.now(UTC).isoformat(),
                text=text,
                attachment_summaries=summaries,
                attachments=context_attachments_from_descriptors(event.attachments),
            )
        )

    def _cancel_group_batch(
        self, key: tuple[ExternalChannel, UUID, str], *, clear_events: bool = True
    ) -> None:
        task = self._group_batch_tasks.pop(key, None)
        if task is not None and not task.done():
            task.cancel()
        if clear_events:
            self._group_batches.pop(key, None)

    def _queue_group_candidate(
        self, key: tuple[ExternalChannel, UUID, str], event: ChannelEvent
    ) -> None:
        task = self._group_batch_tasks.pop(key, None)
        if task is not None and not task.done():
            task.cancel()
        batch = self._group_batches.setdefault(key, [])
        batch.append(event)
        if len(batch) > _GROUP_BATCH_MAX:
            del batch[: len(batch) - _GROUP_BATCH_MAX]
        self._group_batch_tasks[key] = asyncio.create_task(
            self._flush_group_batch(key)
        )

    async def _flush_group_batch(
        self, key: tuple[ExternalChannel, UUID, str]
    ) -> None:
        try:
            await asyncio.sleep(self._group_gate.debounce_seconds)
        except asyncio.CancelledError:
            return
        current = asyncio.current_task()
        if self._group_batch_tasks.get(key) is current:
            self._group_batch_tasks.pop(key, None)
        events = self._group_batches.pop(key, [])
        if not events or not self._gate_open:
            return
        trigger = events[-1]
        if not await self._runtime_is_current(trigger):
            return
        await self.accept_external(event=trigger, _auto_reply=True)

    async def _fetch_context(
        self,
        event: ChannelEvent,
    ) -> tuple[ChannelContextMessage, ...]:
        passive = self._passive_messages(event)
        if event.platform == "telegram":
            return _deduplicate_context(
                (*passive, *event.reply_context), event=event
            )
        if event.conversation_kind == "dm":
            return ()
        messages: Sequence[ChannelContextMessage] = ()
        if self._context_fetcher is not None:
            try:
                messages = await self._context_fetcher(
                    event,
                    limit=_MAX_CONTEXT_MESSAGES,
                )
            except Exception:
                _LOGGER.warning(
                    "Channel context fetch failed",
                    extra={
                        "event": "channel_context_fetch_failed",
                        "platform": event.platform,
                        "error_code": "channel_history_fetch_exception",
                        "context_count": 0,
                    },
                )
                messages = ()
        combined = (*messages, *passive, *event.reply_context)
        return _deduplicate_context(combined, event=event)

    async def _publish(
        self,
        *,
        user_id: UUID,
        event: ChannelEvent,
        message_id: UUID,
        bot_identity: str,
        expected_classification: SenderClassification,
        resolved_content: tuple[dict[str, object], ...] | None,
        attachment_refs: tuple[dict[str, object], ...],
        raw_context: tuple[ChannelContextMessage, ...],
        auto_reply: bool = False,
    ) -> _PublishOutcome:
        session_scope = _event_session_scope(event)
        session_key = f"{event.platform}:{bot_identity}:{event.chat_id}"
        existing_session_id = await self._lookup_session_id(
            user_id=user_id,
            session_key=session_key,
            session_scope=session_scope,
        )
        session_id = existing_session_id or uuid4()
        route_was_present = existing_session_id is not None

        while True:
            async with self._runtime.session_operation(session_id):
                current_session_id = await self._lookup_session_id(
                    user_id=user_id,
                    session_key=session_key,
                    session_scope=session_scope,
                )
                if current_session_id != session_id:
                    if current_session_id is not None:
                        session_id = current_session_id
                        route_was_present = True
                        continue
                    if route_was_present:
                        session_id = uuid4()
                        route_was_present = False
                        continue
                return await self._publish_locked(
                    user_id=user_id,
                    event=event,
                    message_id=message_id,
                    session_id=session_id,
                    bot_identity=bot_identity,
                    expected_classification=expected_classification,
                    resolved_content=resolved_content,
                    attachment_refs=attachment_refs,
                    raw_context=raw_context,
                    auto_reply=auto_reply,
                )

    async def _publish_locked(
        self,
        *,
        user_id: UUID,
        event: ChannelEvent,
        message_id: UUID,
        session_id: UUID,
        bot_identity: str,
        expected_classification: SenderClassification,
        resolved_content: tuple[dict[str, object], ...] | None,
        attachment_refs: tuple[dict[str, object], ...],
        raw_context: tuple[ChannelContextMessage, ...],
        auto_reply: bool = False,
    ) -> _PublishOutcome:
        if not await self._runtime_is_current(event):
            return _PublishOutcome(
                ExternalIngressResult(
                    "ignored",
                    reason="stale_runtime",
                    message_id=message_id,
                )
            )
        async with AsyncSession(self._engine, expire_on_commit=False) as db:
            try:
                provisional = _inbound_message(
                    user_id=user_id,
                    event=event,
                    message_id=message_id,
                    session_id=session_id,
                    bot_identity=bot_identity,
                    classification=expected_classification,
                    context=(),
                )
                user = await lock_inbound_identity(db, provisional)
                if user is None:
                    await db.rollback()
                    return _PublishOutcome(
                        ExternalIngressResult(
                            "ignored",
                            reason="missing_user",
                            message_id=message_id,
                        )
                    )
                if not await self._runtime_is_current(event):
                    await db.rollback()
                    return _PublishOutcome(
                        ExternalIngressResult(
                            "ignored",
                            reason="stale_runtime",
                            message_id=message_id,
                        )
                    )

                binding = await self._config_loader(
                    db,
                    platform=event.platform,
                    for_update=True,
                )
                binding_reason = _binding_mismatch_reason(binding, event)
                if binding_reason is not None:
                    await db.rollback()
                    return _PublishOutcome(
                        ExternalIngressResult(
                            "ignored",
                            reason=binding_reason,
                            message_id=message_id,
                        )
                    )
                assert binding is not None
                binding = await _hydrate_group_binding(
                    db, binding, platform=event.platform, chat_id=event.chat_id
                )
                if binding.bot_identity != bot_identity:
                    await db.rollback()
                    return _PublishOutcome(
                        ExternalIngressResult(
                            "ignored",
                            reason="stale_binding",
                            message_id=message_id,
                        )
                    )
                identity = await resolve_linked_identity(
                    db,
                    platform=event.platform,
                    platform_user_id=event.sender_id,
                )
                if identity is None or identity.user_id != user_id:
                    await db.rollback()
                    return _PublishOutcome(
                        ExternalIngressResult(
                            "ignored",
                            reason="unauthorized",
                            message_id=message_id,
                        )
                    )
                if event.sender_display_name is not None:
                    identity.platform_username = event.sender_display_name
                if event.conversation_kind == "dm":
                    identity.dm_chat_id = event.chat_id
                if event.attachments and resolved_content is None:
                    await db.rollback()
                    return _PublishOutcome(
                        ExternalIngressResult(
                            "owner_attachment_unsupported",
                            reason="owner_attachment_resolver_unavailable",
                            message_id=message_id,
                        )
                    )

                receipt_id = await db.scalar(
                    select(ChannelMessageReceipt.id).where(
                        *_receipt_identity(event),
                    )
                )
                if receipt_id is not None:
                    await db.rollback()
                    return _PublishOutcome(
                        ExternalIngressResult(
                            "duplicate",
                            reason="already_processed",
                            message_id=message_id,
                        )
                    )

                consumed = await _consume_pending_interaction_decision(
                    db=db,
                    session_id=session_id,
                    text=event.text,
                    message_id=message_id,
                )
                if consumed is not None:
                    return consumed

                channel_binding_id: UUID | None = None
                session_scope = _event_session_scope(event)
                if session_scope == "channel":
                    channel_binding_id = await observe_channel_member(
                        db,
                        platform=event.platform,
                        chat_id=event.chat_id,
                        user_id=user_id,
                    )

                context = await _select_context(
                    db,
                    event=event,
                    messages=raw_context,
                )
                inbound = _inbound_message(
                    user_id=user_id,
                    event=event,
                    message_id=message_id,
                    session_id=session_id,
                    bot_identity=bot_identity,
                    classification=expected_classification,
                    context=context.included,
                    content=resolved_content,
                    attachment_refs=attachment_refs,
                    session_scope=session_scope,
                    channel_binding_id=channel_binding_id,
                    auto_reply=auto_reply,
                    group_reply_guidance=(
                        binding.group_reply_guidance if auto_reply else None
                    ),
                )
                accepted = await publish_inbound_locked(
                    db,
                    inbound=inbound,
                    title=_conversation_title(event),
                    runner_instance_id=self._runtime.runner_instance_id,
                    queue_if_busy=True,
                )
                assert accepted is not None
                if context.omitted_count:
                    pending = await db.get(PendingMessage, message_id)
                    assert pending is not None
                    pending.channel_context = [
                        *pending.channel_context,
                        {"_openoctopus_omitted_count": context.omitted_count},
                    ]
                for source_message_id, disposition in context.receipt_dispositions:
                    db.add(
                        _receipt(
                            user_id=user_id,
                            event=event,
                            source_message_id=source_message_id,
                            session_id=session_id,
                            disposition=disposition,
                        )
                    )
                db.add(
                    _receipt(
                        user_id=user_id,
                        event=event,
                        session_id=session_id,
                        disposition="trigger",
                    )
                )
                await db.commit()
            except BaseException:
                await db.rollback()
                raise

        return _PublishOutcome(
            ExternalIngressResult(
                "accepted",
                message_id=message_id,
                session_id=session_id,
                context_included_count=len(context.included),
                context_omitted_count=context.omitted_count,
            ),
            accepted=accepted,
        )

    async def _lookup_session_id(
        self,
        *,
        user_id: UUID,
        session_key: str,
        session_scope: SessionScope = "personal",
    ) -> UUID | None:
        async with AsyncSession(self._engine) as db:
            if session_scope == "channel":
                stmt = select(Session.id).where(
                    Session.scope == "channel",
                    Session.user_id.is_(None),
                    Session.session_key == session_key,
                )
            else:
                stmt = select(Session.id).where(
                    Session.user_id == user_id,
                    Session.session_key == session_key,
                )
            session_id = await db.scalar(stmt)
            await db.rollback()
        return session_id

    async def _runtime_is_current(self, event: ChannelEvent) -> bool:
        return await self._is_current_runtime(
            platform=event.platform,
            binding_generation=event.binding_generation,
            runtime_generation=event.runtime_generation,
        )


def _unlinked_notice_target_and_text(
    *,
    event: ChannelEvent,
    raw_token: str,
    oauth_configured: bool,
) -> tuple[str, str]:
    base_url = resolve_public_base_url()
    oauth_url = f"{base_url}/api/channels/{event.platform}/oauth/start"
    claim_url = f"{base_url}/link?token={raw_token}"
    if event.conversation_kind == "dm":
        if oauth_configured:
            return (
                event.chat_id,
                "你好！使用 @OvO 前请先关联或注册 OpenOctopus 账号。\n"
                f"- 一键授权登录/关联：{oauth_url}\n"
                f"- 或使用 5 分钟专属绑定链接：{claim_url}",
            )
        return (
            event.chat_id,
            "你好！使用 @OvO 前请先关联或注册 OpenOctopus 账号。\n"
            f"请打开此 5 分钟专属绑定链接完成关联：{claim_url}",
        )
    # Public group/thread: NEVER post a raw Claim Link token publicly.
    platform_label = {
        "discord": "Discord",
        "telegram": "Telegram",
        "slack": "Slack",
        "wecom": "企业微信",
        "wechat": "微信",
    }[event.platform]
    if oauth_configured:
        return (
            event.chat_id,
            f"请先将您的 {platform_label} 账号关联到 OpenOctopus 再使用 @OvO：\n"
            f"{oauth_url}",
        )
    return (
        event.chat_id,
        "请先私信 @OvO 发送任意消息，获取您的 5 分钟专属账号绑定链接后再在群内使用。",
    )


async def _cleanup_resolution(
    resolution: OwnerAttachmentResolution | None,
) -> None:
    if resolution is None or resolution.cleanup_unpublished is None:
        return
    cleanup = asyncio.create_task(resolution.cleanup_unpublished())
    await await_future_cancellation_safe(cleanup)


def _accepted_publish_result(publishing: asyncio.Task[_PublishOutcome]) -> bool:
    if not publishing.done() or publishing.cancelled():
        return False
    try:
        outcome = publishing.result()
    except BaseException:
        return False
    return outcome.accepted is not None


def _conversation_title(event: ChannelEvent) -> str:
    label = event.conversation_label
    if isinstance(label, str):
        sanitized = " ".join(
            "".join(character if character.isprintable() else " " for character in label)
            .split()
        )
        if sanitized:
            return sanitized[:120]
    return {
        "discord": "Discord chat",
        "telegram": "Telegram chat",
        "slack": "Slack chat",
        "wecom": "WeCom chat",
        "wechat": "微信",
    }[event.platform]


def external_message_id(event: ChannelEvent) -> UUID:
    identity = json.dumps(
        [
            event.platform,
            str(event.binding_generation),
            event.chat_id,
            event.source_message_id,
        ],
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return uuid5(_EXTERNAL_MESSAGE_NAMESPACE, identity)


async def _load_current_config(
    db: AsyncSession,
    *,
    platform: ExternalChannel,
    for_update: bool,
) -> ChannelBindingSnapshot | None:
    if platform == "discord":
        discord_statement = select(DiscordConfig).where(
            DiscordConfig.id == SINGLETON_BOT_ROW_ID
        )
        if for_update:
            discord_statement = discord_statement.with_for_update()
        row = await db.scalar(discord_statement)
        if row is None:
            return None
        return ChannelBindingSnapshot(
            platform="discord",
            bot_identity=row.application_id,
            binding_generation=row.binding_generation,
            oauth_configured=bool(
                row.oauth_client_secret and (row.oauth_client_id or row.application_id)
            ),
        )

    if platform == "telegram":
        telegram_statement = select(TelegramConfig).where(
            TelegramConfig.id == SINGLETON_BOT_ROW_ID
        )
        if for_update:
            telegram_statement = telegram_statement.with_for_update()
        telegram_row = await db.scalar(telegram_statement)
        if telegram_row is None:
            return None
        return ChannelBindingSnapshot(
            platform="telegram",
            bot_identity=telegram_row.bot_user_id,
            binding_generation=telegram_row.binding_generation,
            oauth_configured=False,
        )

    if platform == "slack":
        slack_statement = select(SlackConfig).where(
            SlackConfig.id == SINGLETON_BOT_ROW_ID
        )
        if for_update:
            slack_statement = slack_statement.with_for_update()
        slack_row = await db.scalar(slack_statement)
        if slack_row is None:
            return None
        return ChannelBindingSnapshot(
            platform="slack",
            bot_identity=slack_row.team_id,
            binding_generation=slack_row.binding_generation,
            oauth_configured=bool(slack_row.oauth_client_id and slack_row.oauth_client_secret),
        )

    if platform == "wecom":
        wecom_statement = select(WeComConfig).where(
            WeComConfig.id == SINGLETON_BOT_ROW_ID
        )
        if for_update:
            wecom_statement = wecom_statement.with_for_update()
        wecom_row = await db.scalar(wecom_statement)
        if wecom_row is None:
            return None
        return ChannelBindingSnapshot(
            platform="wecom",
            bot_identity=wecom_row.bot_id,
            binding_generation=wecom_row.binding_generation,
            oauth_configured=False,
        )

    return None


async def _hydrate_group_binding(
    db: AsyncSession,
    binding: ChannelBindingSnapshot,
    *,
    platform: ExternalChannel,
    chat_id: str,
) -> ChannelBindingSnapshot:
    row = (
        await db.execute(
            select(
                ChannelBinding.group_mode,
                ChannelBinding.group_reply_guidance,
            ).where(
                ChannelBinding.platform == platform,
                ChannelBinding.chat_id == chat_id,
            )
        )
    ).one_or_none()
    if row is None:
        return replace(binding, group_mode="mention", group_reply_guidance=None)
    raw_mode, guidance = row
    mode: GroupReplyMode = (
        cast(GroupReplyMode, raw_mode)
        if raw_mode in {"mention", "all", "ai_decides"}
        else "mention"
    )
    return replace(binding, group_mode=mode, group_reply_guidance=guidance)


def _binding_mismatch_reason(
    binding: ChannelBindingSnapshot | None,
    event: ChannelEvent,
) -> str | None:
    if binding is None:
        return "stale_binding"
    if (
        binding.platform != event.platform
        or binding.binding_generation != event.binding_generation
    ):
        return "stale_binding"
    return None


def _deterministic_ignore_reason(event: ChannelEvent) -> str | None:
    if event.sender_kind != "human":
        return "non_human_sender"
    if len(event.text) > _MAX_TRIGGER_TEXT_CHARS:
        return "text_too_long"
    return None


def _receipt_identity(
    event: ChannelEvent,
) -> tuple[ColumnElement[bool], ...]:
    return (
        ChannelMessageReceipt.channel == event.platform,
        ChannelMessageReceipt.binding_generation == event.binding_generation,
        ChannelMessageReceipt.chat_id == event.chat_id,
        ChannelMessageReceipt.source_message_id == event.source_message_id,
    )


def _receipt(
    *,
    user_id: UUID | None,
    event: ChannelEvent,
    session_id: UUID | None,
    disposition: Literal[
        "context",
        "context_omitted",
        "trigger",
        "attachment_rejected",
        "unlinked_rejected",
    ],
    source_message_id: str | None = None,
) -> ChannelMessageReceipt:
    return ChannelMessageReceipt(
        id=uuid4(),
        user_id=user_id,
        session_id=session_id,
        channel=event.platform,
        binding_generation=event.binding_generation,
        chat_id=event.chat_id,
        source_message_id=(
            event.source_message_id
            if source_message_id is None
            else source_message_id
        ),
        disposition=disposition,
    )


def _event_session_scope(event: ChannelEvent) -> SessionScope:
    return "personal" if event.conversation_kind == "dm" else "channel"


def _inbound_message(
    *,
    user_id: UUID,
    event: ChannelEvent,
    message_id: UUID,
    session_id: UUID,
    bot_identity: str,
    classification: SenderClassification,
    context: tuple[ChannelContextMessage, ...],
    content: tuple[dict[str, object], ...] | None = None,
    attachment_refs: tuple[dict[str, object], ...] = (),
    session_scope: SessionScope | None = None,
    channel_binding_id: UUID | None = None,
    auto_reply: bool = False,
    group_reply_guidance: str | None = None,
) -> InboundMessage:
    profile: ToolProfile = (
        "owner_full" if classification == "owner" else "message_only"
    )
    resolved_scope = (
        session_scope if session_scope is not None else _event_session_scope(event)
    )
    if content is None:
        resolved_content: list[dict[str, object]] = []
        if classification == "allowed_non_owner" and event.attachments:
            resolved_content.append({"type": "text", "text": _ATTACHMENT_REJECTION})
        resolved_content.append({"type": "text", "text": event.text})
    else:
        resolved_content = [dict(block) for block in content]
    return InboundMessage(
        message_id=message_id,
        owner_user_id=user_id,
        session_id=session_id,
        session_key=f"{event.platform}:{bot_identity}:{event.chat_id}",
        channel=event.platform,
        chat_id=event.chat_id,
        source_message_id=event.source_message_id,
        channel_binding_generation=event.binding_generation,
        sender=InboundSender(
            id=event.sender_id,
            display_name=event.sender_display_name,
            classification=classification,
        ),
        ingress_tool_profile=profile,
        content=tuple(resolved_content),
        attachment_refs=tuple(dict(ref) for ref in attachment_refs),
        channel_context=context,
        session_scope=resolved_scope,
        channel_binding_id=channel_binding_id,
        auto_reply=auto_reply,
        group_reply_guidance=group_reply_guidance,
    )


def _deduplicate_context(
    messages: Sequence[ChannelContextMessage],
    *,
    event: ChannelEvent,
) -> tuple[ChannelContextMessage, ...]:
    deduplicated_reversed: list[ChannelContextMessage] = []
    seen_ids: set[str] = {event.source_message_id}
    for message in reversed(messages[-_MAX_CONTEXT_MESSAGES:]):
        source_message_id = message.source_message_id
        if source_message_id is not None:
            if source_message_id in seen_ids:
                continue
            seen_ids.add(source_message_id)
        deduplicated_reversed.append(message)
    deduplicated_reversed.reverse()
    return tuple(deduplicated_reversed)


async def _select_context(
    db: AsyncSession,
    *,
    event: ChannelEvent,
    messages: tuple[ChannelContextMessage, ...],
) -> _ContextSelection:
    source_ids = {
        message.source_message_id
        for message in messages
        if message.source_message_id is not None
    }
    existing_ids: set[str] = set()
    if source_ids:
        existing_ids = set(
            (
                await db.scalars(
                    select(ChannelMessageReceipt.source_message_id).where(
                        ChannelMessageReceipt.channel == event.platform,
                        ChannelMessageReceipt.binding_generation
                        == event.binding_generation,
                        ChannelMessageReceipt.chat_id == event.chat_id,
                        ChannelMessageReceipt.source_message_id.in_(source_ids),
                    )
                )
            ).all()
        )

    candidates = tuple(
        message
        for message in messages
        if message.source_message_id is None
        or message.source_message_id not in existing_ids
    )
    included_indices: set[int] = set()
    remaining_chars = _MAX_CONTEXT_CHARS
    for index in range(len(candidates) - 1, -1, -1):
        size = _context_chars(candidates[index])
        if size <= remaining_chars:
            included_indices.add(index)
            remaining_chars -= size

    included = tuple(
        message
        for index, message in enumerate(candidates)
        if index in included_indices
    )
    receipt_dispositions: list[
        tuple[str, Literal["context", "context_omitted"]]
    ] = []
    for index, message in enumerate(candidates):
        if message.source_message_id is None:
            continue
        disposition: Literal["context", "context_omitted"] = (
            "context" if index in included_indices else "context_omitted"
        )
        receipt_dispositions.append((message.source_message_id, disposition))
    return _ContextSelection(
        included=included,
        receipt_dispositions=tuple(receipt_dispositions),
        omitted_count=len(candidates) - len(included),
    )


def _context_chars(message: ChannelContextMessage) -> int:
    return len(message.text) + sum(len(summary) for summary in message.attachment_summaries)


async def _consume_pending_interaction_decision(
    *,
    db: AsyncSession,
    session_id: UUID,
    text: str,
    message_id: UUID,
) -> _PublishOutcome | None:
    """Resolve a pending durable interaction when an IM reply carries its decision.

    Returns None when no pending interaction exists or the reply does not
    parse, so the message flows through the normal turn path.
    """

    rows = await list_pending_for_session(db, session_id=session_id)
    if not rows:
        return None
    for interaction in rows:
        payload = interaction.payload if isinstance(interaction.payload, dict) else {}
        parsed = parse_channel_decision(
            text, kind=str(interaction.kind), payload=payload
        )
        if parsed is None:
            continue
        await resolve_interaction(db, interaction=interaction, response=parsed)
        wake_interaction(interaction.id)
        return _PublishOutcome(
            ExternalIngressResult(
                "ignored",
                reason="interaction_decision_consumed",
                message_id=message_id,
                session_id=session_id,
            )
        )
    return None
