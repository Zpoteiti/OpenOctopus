import uuid
from dataclasses import asdict
from typing import Any, cast
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from openctopus_server.channels.types import (
    ChannelName,
    InboundMessage,
    InboundSender,
    SenderClassification,
    SessionScope,
)
from openctopus_server.db.advisory import lock_uuid_identity
from openctopus_server.db.models import User
from openctopus_server.provider.wire_types import Effort


def web_inbound(
    *,
    owner_user_id: UUID,
    session_id: UUID,
    content: list[dict[str, Any]],
    attachment_refs: list[dict[str, Any]] | None,
    effort: Effort | None,
    sender_display_name: str | None = None,
) -> InboundMessage:
    return _inbound(
        owner_user_id=owner_user_id,
        session_id=session_id,
        channel="web",
        content=content,
        attachment_refs=attachment_refs,
        effort=effort,
        sender_display_name=sender_display_name,
    )


def cron_inbound(
    *,
    owner_user_id: UUID,
    job_id: UUID,
    content: list[dict[str, Any]],
    channel_binding_id: UUID | None = None,
) -> InboundMessage:
    return _inbound(
        owner_user_id=owner_user_id,
        session_id=job_id,
        channel="cron",
        content=content,
        session_scope=("channel" if channel_binding_id is not None else "personal"),
        channel_binding_id=channel_binding_id,
    )


def heartbeat_inbound(
    *,
    owner_user_id: UUID,
    content: list[dict[str, Any]],
    channel_binding_id: UUID | None = None,
) -> InboundMessage:
    return _inbound(
        owner_user_id=owner_user_id,
        session_id=(
            channel_binding_id if channel_binding_id is not None else owner_user_id
        ),
        channel="heartbeat",
        content=content,
        session_scope=("channel" if channel_binding_id is not None else "personal"),
        channel_binding_id=channel_binding_id,
    )


async def lock_inbound_identity(
    db: AsyncSession,
    inbound: InboundMessage,
) -> User | None:
    await lock_uuid_identity(db, inbound.session_id)
    result = await db.execute(
        select(User)
        .where(User.id == inbound.owner_user_id)
        .with_for_update(read=True, key_share=True)
    )
    return result.scalar_one_or_none()


def _inbound(
    *,
    owner_user_id: UUID,
    session_id: UUID,
    channel: str,
    content: list[dict[str, Any]],
    attachment_refs: list[dict[str, Any]] | None = None,
    effort: Effort | None = None,
    session_scope: SessionScope = "personal",
    channel_binding_id: UUID | None = None,
    sender_display_name: str | None = None,
) -> InboundMessage:
    route = f"{channel}:{session_id}"
    message_id = uuid.uuid4()
    classification = "internal" if channel in {"cron", "heartbeat"} else "owner"
    return InboundMessage(
        message_id=message_id,
        owner_user_id=owner_user_id,
        session_id=session_id,
        session_key=route,
        channel=cast(ChannelName, channel),
        chat_id=str(session_id),
        source_message_id=str(message_id),
        channel_binding_generation=None,
        sender=InboundSender(
            id=str(owner_user_id),
            display_name=sender_display_name,
            classification=cast(SenderClassification, classification),
        ),
        ingress_tool_profile="owner_full",
        content=tuple(dict(block) for block in content),
        attachment_refs=tuple(dict(ref) for ref in (attachment_refs or [])),
        channel_context=(),
        effort=effort,
        session_scope=session_scope,
        channel_binding_id=channel_binding_id,
    )


def serialize_channel_context(inbound: InboundMessage) -> list[dict[str, object]]:
    entries: list[dict[str, object]] = []
    for item in inbound.channel_context:
        entry = asdict(item)
        if not entry.get("attachments"):
            entry.pop("attachments", None)
        entries.append(entry)
    if inbound.auto_reply:
        entries.append(
            {
                "_openoctopus_auto_reply": True,
                "guidance": inbound.group_reply_guidance,
            }
        )
    return entries
