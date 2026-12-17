"""Lifecycle, QR login sessions, and per-user pure-async polling for Personal WeChat (iLink)."""

from __future__ import annotations

import asyncio
import json
import logging
import re
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import PurePosixPath
from typing import Literal, Protocol, cast
from uuid import UUID, uuid4, uuid5

from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from openctopus_server.async_utils import KeyedLockManager, await_future_cancellation_safe
from openctopus_server.chat.attachments import expand_server_workspace_attachments
from openctopus_server.chat.types import AcceptedMessage
from openctopus_server.db.models import (
    ChannelMessageReceipt,
    Session,
    User,
    UserWeChatConnection,
)
from openctopus_server.services.inbound import lock_inbound_identity
from openctopus_server.services.messages import publish_inbound_locked
from openctopus_server.workspace.service import WorkspaceService

from .adapters.base import ChannelAdapter
from .adapters.wechat_ilink import (
    ILINK_BASE_URL,
    ILinkAuthExpiredError,
    ILinkClient,
    ILinkInboundMessage,
    PersonalWeChatAdapter,
)
from .qr_svg import render_qr_data_uri
from .types import InboundMessage, InboundSender

_LOGGER = logging.getLogger(__name__)
_WECHAT_MESSAGE_NAMESPACE = UUID("1c4fb6d9-48a9-4a13-96a8-c5812961e8fa")
_QR_SESSION_TTL = timedelta(minutes=5)
_SAFE_NAME_RE = re.compile(r"[^A-Za-z0-9._-]+")


class WeChatRuntimeProtocol(Protocol):
    runner_instance_id: UUID

    def session_operation(self, session_id: UUID) -> AbstractAsyncContextManager[None]: ...

    async def schedule(self, accepted: AcceptedMessage) -> None: ...


class WeChatQRSessionNotFoundError(Exception):
    pass


@dataclass(slots=True)
class _QRSession:
    session_id: UUID
    user_id: UUID
    qrcode: str
    qrcode_url: str
    qrcode_data_uri: str
    expires_at: datetime
    status: Literal["wait", "scaned", "confirmed", "expired"] = "wait"


@dataclass(frozen=True, slots=True)
class WeChatQRStartView:
    session_id: UUID
    qrcode_data_uri: str
    qrcode_url: str
    expires_at: datetime


@dataclass(frozen=True, slots=True)
class WeChatConnectionView:
    status: Literal["disconnected", "connected", "expired"]
    ilink_user_id: str | None = None
    ilink_bot_id: str | None = None
    last_error: str | None = None
    updated_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class WeChatQRPollView:
    status: Literal["wait", "scaned", "confirmed", "expired"]
    connection: WeChatConnectionView | None = None


@dataclass(slots=True)
class _UserWeChatRuntime:
    user_id: UUID
    binding_generation: UUID
    bot_token: str
    base_url: str
    ilink_bot_id: str
    ilink_user_id: str
    get_updates_buf: str
    last_context_token: str | None
    adapter: PersonalWeChatAdapter | None = None
    task: asyncio.Task[None] | None = None
    stop_requested: bool = False


@dataclass(frozen=True, slots=True)
class _AttachmentRefSpec:
    path: str
    openoctopus_device: str = "server"


def _wechat_message_id(binding_generation: UUID, chat_id: str, source_message_id: str) -> UUID:
    material = json.dumps(
        ["wechat", str(binding_generation), chat_id, source_message_id],
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return uuid5(_WECHAT_MESSAGE_NAMESPACE, material)


def _safe_filename(raw: str) -> str:
    leaf = PurePosixPath(raw).name or "attachment.bin"
    cleaned = _SAFE_NAME_RE.sub("_", leaf).strip("._")
    return (cleaned or "attachment")[:120]


class WeChatManager:
    """Manages per-user WeChat iLink QR onboarding, polling tasks, and adapter lookup."""

    def __init__(
        self,
        engine: AsyncEngine,
        *,
        runtime: WeChatRuntimeProtocol | None,
        workspace_service: WorkspaceService | None = None,
        client: ILinkClient | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._engine = engine
        self._runtime = runtime
        self._workspace_service = workspace_service
        self._client = client or ILinkClient()
        self._clock = clock or (lambda: datetime.now(UTC))
        self._qr_sessions: dict[UUID, _QRSession] = {}
        self._runtimes: dict[UUID, _UserWeChatRuntime] = {}
        self._user_locks: KeyedLockManager[UUID] = KeyedLockManager()
        self._route_locks: KeyedLockManager[tuple[UUID, str]] = KeyedLockManager()
        self._closing = False

    async def start(self) -> None:
        self._closing = False
        async with AsyncSession(self._engine, expire_on_commit=False) as db:
            rows = (
                await db.scalars(
                    select(UserWeChatConnection).where(
                        UserWeChatConnection.status == "connected"
                    )
                )
            ).all()
        for row in rows:
            async with self._user_locks.hold(row.user_id):
                await self._start_runtime_locked(row)

    async def stop(self) -> None:
        self._closing = True
        runtimes = list(self._runtimes.values())
        self._runtimes.clear()
        for entry in runtimes:
            entry.stop_requested = True
            if entry.task is not None and not entry.task.done():
                entry.task.cancel()
        tasks = [entry.task for entry in runtimes if entry.task is not None]
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    def is_user_online(self, user_id: UUID) -> bool:
        entry = self._runtimes.get(user_id)
        return bool(
            entry is not None
            and not entry.stop_requested
            and entry.task is not None
            and not entry.task.done()
        )

    def adapter_for_user(
        self,
        user_id: UUID,
        binding_generation: UUID,
    ) -> ChannelAdapter | None:
        entry = self._runtimes.get(user_id)
        if (
            entry is None
            or entry.stop_requested
            or entry.binding_generation != binding_generation
            or entry.adapter is None
        ):
            return None
        # Return the adapter cached for this runtime so the delivery router's
        # issue-boundary identity check detects real runtime replacements.
        return cast(ChannelAdapter, entry.adapter)

    def _build_adapter(self, entry: _UserWeChatRuntime) -> PersonalWeChatAdapter:
        async def _load_context_token(chat_id: str) -> str | None:
            del chat_id
            if entry.last_context_token:
                return entry.last_context_token
            async with AsyncSession(self._engine, expire_on_commit=False) as db:
                row = await db.get(UserWeChatConnection, entry.user_id)
                if row is None or row.binding_generation != entry.binding_generation:
                    return None
                return row.last_context_token

        return PersonalWeChatAdapter(
            client=self._client,
            bot_token=entry.bot_token,
            base_url=entry.base_url,
            binding_generation=entry.binding_generation,
            context_token_provider=_load_context_token,
        )

    async def get_status(self, user_id: UUID) -> WeChatConnectionView:
        async with AsyncSession(self._engine, expire_on_commit=False) as db:
            row = await db.get(UserWeChatConnection, user_id)
            if row is None or row.status == "disconnected":
                return WeChatConnectionView(status="disconnected")
            status: Literal["disconnected", "connected", "expired"] = (
                "expired" if row.status == "expired" else "connected"
            )
            return WeChatConnectionView(
                status=status,
                ilink_user_id=row.ilink_user_id,
                ilink_bot_id=row.ilink_bot_id,
                last_error=row.last_error,
                updated_at=row.updated_at,
            )

    async def start_qr_login(self, user_id: UUID) -> WeChatQRStartView:
        self._prune_qr_sessions()
        qr = await self._client.get_bot_qrcode()
        data_uri = render_qr_data_uri(qr.qrcode_img_content)
        now = self._clock()
        session = _QRSession(
            session_id=uuid4(),
            user_id=user_id,
            qrcode=qr.qrcode,
            qrcode_url=qr.qrcode_img_content,
            qrcode_data_uri=data_uri,
            expires_at=now + _QR_SESSION_TTL,
        )
        self._qr_sessions[session.session_id] = session
        return WeChatQRStartView(
            session_id=session.session_id,
            qrcode_data_uri=session.qrcode_data_uri,
            qrcode_url=session.qrcode_url,
            expires_at=session.expires_at,
        )

    async def poll_qr_status(self, user_id: UUID, session_id: UUID) -> WeChatQRPollView:
        self._prune_qr_sessions()
        session = self._qr_sessions.get(session_id)
        if session is None or session.user_id != user_id:
            raise WeChatQRSessionNotFoundError("WeChat QR login session not found")
        if self._clock() >= session.expires_at:
            self._qr_sessions.pop(session_id, None)
            return WeChatQRPollView(status="expired")

        qr_status = await self._client.get_qrcode_status(session.qrcode)
        session.status = qr_status.status
        if qr_status.status == "expired":
            self._qr_sessions.pop(session_id, None)
            return WeChatQRPollView(status="expired")
        if qr_status.status != "confirmed":
            return WeChatQRPollView(status=qr_status.status)

        if (
            not qr_status.bot_token
            or not qr_status.ilink_bot_id
            or not qr_status.ilink_user_id
        ):
            raise RuntimeError("WeChat QR confirmation is missing required credentials")

        now = self._clock()
        new_generation = uuid4()
        base_url = qr_status.base_url or ILINK_BASE_URL
        async with self._user_locks.hold(user_id):
            async with AsyncSession(self._engine, expire_on_commit=False) as db:
                stmt = (
                    pg_insert(UserWeChatConnection)
                    .values(
                        user_id=user_id,
                        ilink_bot_id=qr_status.ilink_bot_id,
                        ilink_user_id=qr_status.ilink_user_id,
                        bot_token=qr_status.bot_token,
                        base_url=base_url,
                        get_updates_buf="",
                        last_context_token=None,
                        binding_generation=new_generation,
                        status="connected",
                        last_error=None,
                        created_at=now,
                        updated_at=now,
                    )
                    .on_conflict_do_update(
                        index_elements=[UserWeChatConnection.user_id],
                        set_={
                            "ilink_bot_id": qr_status.ilink_bot_id,
                            "ilink_user_id": qr_status.ilink_user_id,
                            "bot_token": qr_status.bot_token,
                            "base_url": base_url,
                            "get_updates_buf": "",
                            "last_context_token": None,
                            "binding_generation": new_generation,
                            "status": "connected",
                            "last_error": None,
                            "updated_at": now,
                        },
                    )
                )
                await db.execute(stmt)
                await db.commit()
                row = await db.get(UserWeChatConnection, user_id)
                assert row is not None
                await self._start_runtime_locked(row)

        self._qr_sessions.pop(session_id, None)
        return WeChatQRPollView(
            status="confirmed",
            connection=WeChatConnectionView(
                status="connected",
                ilink_user_id=qr_status.ilink_user_id,
                ilink_bot_id=qr_status.ilink_bot_id,
                last_error=None,
                updated_at=now,
            ),
        )

    async def disconnect(self, user_id: UUID) -> None:
        async with self._user_locks.hold(user_id):
            await self._stop_runtime_locked(user_id)
            async with AsyncSession(self._engine, expire_on_commit=False) as db:
                await db.execute(
                    delete(UserWeChatConnection).where(
                        UserWeChatConnection.user_id == user_id
                    )
                )
                await db.commit()

    async def _start_runtime_locked(self, row: UserWeChatConnection) -> None:
        await self._stop_runtime_locked(row.user_id)
        if self._closing:
            return
        entry = _UserWeChatRuntime(
            user_id=row.user_id,
            binding_generation=row.binding_generation,
            bot_token=row.bot_token,
            base_url=row.base_url,
            ilink_bot_id=row.ilink_bot_id,
            ilink_user_id=row.ilink_user_id,
            get_updates_buf=row.get_updates_buf,
            last_context_token=row.last_context_token,
        )
        entry.adapter = self._build_adapter(entry)
        entry.task = asyncio.create_task(
            self._poll_user_loop(entry),
            name=f"wechat-ilink-{row.user_id}",
        )
        self._runtimes[row.user_id] = entry

    async def _stop_runtime_locked(self, user_id: UUID) -> None:
        existing = self._runtimes.pop(user_id, None)
        if existing is None:
            return
        existing.stop_requested = True
        if existing.task is not None and existing.task is not asyncio.current_task():
            existing.task.cancel()
            await await_future_cancellation_safe(existing.task)

    async def _poll_user_loop(self, entry: _UserWeChatRuntime) -> None:
        backoff = 1.0
        while not entry.stop_requested and not self._closing:
            started = asyncio.get_running_loop().time()
            try:
                result = await self._client.get_updates(
                    bot_token=entry.bot_token,
                    get_updates_buf=entry.get_updates_buf,
                    base_url=entry.base_url,
                )
                backoff = 1.0
                if result.get_updates_buf != entry.get_updates_buf:
                    entry.get_updates_buf = result.get_updates_buf
                    await self._persist_cursor(
                        entry.user_id,
                        entry.binding_generation,
                        get_updates_buf=entry.get_updates_buf,
                        context_token=None,
                    )
                for msg in result.messages:
                    if entry.stop_requested or self._closing:
                        return
                    await self.process_inbound_message(entry, msg)
                if not result.messages and (asyncio.get_running_loop().time() - started) < 0.25:
                    await asyncio.sleep(0.25)
            except asyncio.CancelledError:
                return
            except ILinkAuthExpiredError as exc:
                await self._mark_expired(entry, str(exc))
                return
            except Exception as exc:
                _LOGGER.debug("WeChat iLink poll retry for %s: %s", entry.user_id, exc)
                try:
                    await asyncio.sleep(backoff)
                except asyncio.CancelledError:
                    return
                backoff = min(30.0, backoff * 2.0)

    async def process_inbound_message(
        self,
        entry: _UserWeChatRuntime,
        msg: ILinkInboundMessage,
    ) -> bool:
        """Persist and schedule one inbound iLink message for the owning user."""
        if msg.context_token:
            entry.last_context_token = msg.context_token
            await self._persist_cursor(
                entry.user_id,
                entry.binding_generation,
                get_updates_buf=entry.get_updates_buf,
                context_token=msg.context_token,
            )

        if self._runtime is None:
            return False

        message_id = _wechat_message_id(
            entry.binding_generation,
            msg.from_user_id,
            msg.message_id,
        )
        content_blocks, attachment_refs = await self._prepare_content(
            entry,
            message_id=message_id,
            msg=msg,
        )
        if not content_blocks:
            return False

        session_key = f"wechat:{entry.ilink_bot_id}:{msg.from_user_id}"
        async with self._route_locks.hold((entry.user_id, session_key)):
            session_id = await self._lookup_session_id(
                user_id=entry.user_id,
                session_key=session_key,
            ) or uuid4()

            while True:
                async with self._runtime.session_operation(session_id):
                    current_id = await self._lookup_session_id(
                        user_id=entry.user_id,
                        session_key=session_key,
                    )
                    if current_id is not None and current_id != session_id:
                        session_id = current_id
                        continue
                    accepted = await self._publish_message(
                        entry=entry,
                        message_id=message_id,
                        session_id=session_id,
                        session_key=session_key,
                        msg=msg,
                        content_blocks=content_blocks,
                        attachment_refs=attachment_refs,
                    )
                    if accepted is None:
                        return False
                    handoff = asyncio.create_task(self._runtime.schedule(accepted))
                    await await_future_cancellation_safe(handoff)
                    if msg.context_token:
                        try:
                            await self._client.send_typing(
                                bot_token=entry.bot_token,
                                ilink_user_id=msg.from_user_id,
                                typing_ticket=msg.context_token,
                                status=1,
                                base_url=entry.base_url,
                            )
                        except asyncio.CancelledError:
                            raise
                        except Exception:
                            pass
                    return True

    async def _prepare_content(
        self,
        entry: _UserWeChatRuntime,
        *,
        message_id: UUID,
        msg: ILinkInboundMessage,
    ) -> tuple[tuple[dict[str, object], ...], tuple[dict[str, object], ...]]:
        base_blocks: list[dict[str, object]] = []
        if msg.text.strip():
            base_blocks.append({"type": "text", "text": msg.text.strip()})

        if not msg.media_items or self._workspace_service is None:
            return tuple(base_blocks), ()

        refs: list[_AttachmentRefSpec] = []
        for idx, item in enumerate(msg.media_items):
            try:
                raw = await self._client.download_cdn_media(
                    encrypt_query_param=item.encrypt_query_param,
                    aes_key=item.aes_key,
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                _LOGGER.warning("WeChat media download failed (%s): %s", entry.user_id, exc)
                continue
            path = f".attachments/channels/{message_id}/{idx}-{_safe_filename(item.filename)}"
            async with AsyncSession(self._engine, expire_on_commit=False) as db:
                await self._workspace_service.write(
                    db,
                    user_id=entry.user_id,
                    path=path,
                    data=raw,
                )
                await db.commit()
            refs.append(_AttachmentRefSpec(path=path))

        if not refs:
            return tuple(base_blocks), ()

        async with AsyncSession(self._engine, expire_on_commit=False) as db:
            expanded = await expand_server_workspace_attachments(
                db,
                workspace_service=self._workspace_service,
                user_id=entry.user_id,
                content=base_blocks,
                attachments=refs,
            )
            await db.rollback()
        persisted_refs: tuple[dict[str, object], ...] = tuple(
            {"openoctopus_device": "server", "path": ref.path} for ref in refs
        )
        return tuple(expanded), persisted_refs

    async def _lookup_session_id(self, *, user_id: UUID, session_key: str) -> UUID | None:
        async with AsyncSession(self._engine, expire_on_commit=False) as db:
            return cast(
                UUID | None,
                await db.scalar(
                    select(Session.id).where(
                        Session.user_id == user_id,
                        Session.session_key == session_key,
                    )
                ),
            )

    async def _publish_message(
        self,
        *,
        entry: _UserWeChatRuntime,
        message_id: UUID,
        session_id: UUID,
        session_key: str,
        msg: ILinkInboundMessage,
        content_blocks: tuple[dict[str, object], ...],
        attachment_refs: tuple[dict[str, object], ...],
    ) -> AcceptedMessage | None:
        async with AsyncSession(self._engine, expire_on_commit=False) as db:
            try:
                existing = await db.scalar(
                    select(ChannelMessageReceipt.id).where(
                        ChannelMessageReceipt.channel == "wechat",
                        ChannelMessageReceipt.binding_generation == entry.binding_generation,
                        ChannelMessageReceipt.chat_id == msg.from_user_id,
                        ChannelMessageReceipt.source_message_id == msg.message_id,
                    )
                )
                if existing is not None:
                    await db.rollback()
                    return None
                conn = await db.get(UserWeChatConnection, entry.user_id)
                if (
                    conn is None
                    or conn.status != "connected"
                    or conn.binding_generation != entry.binding_generation
                ):
                    await db.rollback()
                    return None
                user = await db.get(User, entry.user_id)
                if user is None:
                    await db.rollback()
                    return None

                inbound = InboundMessage(
                    message_id=message_id,
                    owner_user_id=entry.user_id,
                    session_id=session_id,
                    session_key=session_key,
                    channel="wechat",
                    chat_id=msg.from_user_id,
                    source_message_id=msg.message_id,
                    channel_binding_generation=entry.binding_generation,
                    sender=InboundSender(
                        id=msg.from_user_id,
                        display_name=user.name,
                        classification="owner",
                    ),
                    ingress_tool_profile="owner_full",
                    content=content_blocks,
                    attachment_refs=attachment_refs,
                    session_scope="personal",
                )
                await lock_inbound_identity(db, inbound)
                assert self._runtime is not None
                accepted = await publish_inbound_locked(
                    db,
                    inbound=inbound,
                    title="微信",
                    runner_instance_id=self._runtime.runner_instance_id,
                    queue_if_busy=True,
                )
                assert accepted is not None
                db.add(
                    ChannelMessageReceipt(
                        id=uuid4(),
                        user_id=entry.user_id,
                        session_id=session_id,
                        channel="wechat",
                        binding_generation=entry.binding_generation,
                        chat_id=msg.from_user_id,
                        source_message_id=msg.message_id,
                        disposition="trigger",
                    )
                )
                await db.commit()
                return accepted
            except BaseException:
                await db.rollback()
                raise

    async def _persist_cursor(
        self,
        user_id: UUID,
        binding_generation: UUID,
        *,
        get_updates_buf: str,
        context_token: str | None,
    ) -> None:
        async with AsyncSession(self._engine, expire_on_commit=False) as db:
            row = await db.get(UserWeChatConnection, user_id)
            if row is None or row.binding_generation != binding_generation:
                return
            row.get_updates_buf = get_updates_buf
            if context_token is not None:
                row.last_context_token = context_token
            row.updated_at = self._clock()
            await db.commit()

    async def _mark_expired(self, entry: _UserWeChatRuntime, reason: str) -> None:
        entry.stop_requested = True
        self._runtimes.pop(entry.user_id, None)
        if (
            entry.task is not None
            and entry.task is not asyncio.current_task()
            and not entry.task.done()
        ):
            entry.task.cancel()
        async with AsyncSession(self._engine, expire_on_commit=False) as db:
            row = await db.get(UserWeChatConnection, entry.user_id)
            if row is not None and row.binding_generation == entry.binding_generation:
                row.status = "expired"
                row.last_error = reason[:512]
                row.updated_at = self._clock()
                await db.commit()

    def _prune_qr_sessions(self) -> None:
        now = self._clock()
        expired_ids = [
            sid for sid, sess in self._qr_sessions.items() if now >= sess.expires_at
        ]
        for sid in expired_ids:
            self._qr_sessions.pop(sid, None)
