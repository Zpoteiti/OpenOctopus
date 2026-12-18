from __future__ import annotations

import asyncio
import hashlib
import logging
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal, Protocol
from urllib.parse import quote
from uuid import UUID

import httpx

from openctopus_server.async_utils import (
    await_future_cancellation_safe,
    await_future_uninterruptible,
)
from openctopus_server.channels.attachments import AuthenticatedAttachmentStream
from openctopus_server.http_client import get_shared_http_client
from openctopus_server.services.channels import (
    ChannelCredentialsInvalidError,
    ChannelCredentialsUnverifiedError,
    ValidatedBotIdentity,
)

from ..delivery import (
    MAX_DELIVERY_ACTIONS,
    ActionResult,
    DeliveryPlanTooLargeError,
    split_text_actions,
)
from ..types import (
    ChannelCapabilities,
    ChannelContextMessage,
    ChannelEvent,
    DeliveryAction,
    DeliveryPlan,
    ExternalAttachmentDescriptor,
    OutboundMessage,
    ResolvedDeliveryFile,
    context_attachments_from_descriptors,
)
from .base import ActionIssueHook, ChannelEventSink, ContextFetchResult
from .http_attachment import open_http_attachment

TELEGRAM_TEXT_LIMIT = 4_096
TELEGRAM_MAX_FILE_BYTES = 50 * 1024 * 1024
TELEGRAM_PHOTO_LIMIT_BYTES = 10 * 1024 * 1024
TELEGRAM_POLL_TIMEOUT_SECONDS = 25
TELEGRAM_API_BASE_URL = "https://api.telegram.org"

_LOGGER = logging.getLogger(__name__)

_TOKEN_FORMAT_RE = re.compile(r"^\d+:[A-Za-z0-9_-]{20,}$")
_REQUEST_REJECTED_CODE = "telegram_request_rejected"
_RATE_LIMITED_CODE = "telegram_rate_limited"
_OUTCOME_UNKNOWN_CODE = "telegram_outcome_unknown"
_REQUEST_TOO_LARGE_CODE = "telegram_request_too_large"
_MEDIA_SIZE_UNKNOWN_CODE = "tool_channel_media_size_unknown"


class TelegramFatalAuthError(Exception):
    """Telegram rejected the configured bot token."""


class TelegramOutcomeUnknownError(Exception):
    """A Telegram send request was issued but its result could not be observed."""


class TelegramRequestNotIssuedError(Exception):
    """A local prerequisite failed before any Telegram send request was issued."""


@dataclass(frozen=True, slots=True)
class TelegramApiResponse:
    status_code: int
    ok: bool
    result: Any = None
    description: str | None = None
    message_id: str | None = None


class TelegramMediaStream(Protocol):
    async def read(self) -> bytes: ...

    async def aclose(self) -> None: ...


class TelegramMediaOpener(Protocol):
    async def __call__(self, media: ResolvedDeliveryFile) -> TelegramMediaStream: ...


class TelegramApi(Protocol):
    async def get_me(self, bot_token: str) -> TelegramApiResponse: ...

    async def get_updates(
        self,
        bot_token: str,
        *,
        offset: int | None,
        timeout: int,
    ) -> TelegramApiResponse: ...

    async def get_file(self, bot_token: str, *, file_id: str) -> TelegramApiResponse: ...

    async def open_file_download(
        self,
        bot_token: str,
        *,
        file_path: str,
        size: int,
    ) -> AuthenticatedAttachmentStream: ...

    async def send_message(
        self,
        bot_token: str,
        *,
        chat_id: str,
        text: str,
    ) -> TelegramApiResponse: ...

    async def send_media(
        self,
        bot_token: str,
        *,
        chat_id: str,
        method: Literal["sendPhoto", "sendDocument"],
        field_name: Literal["photo", "document"],
        filename: str,
        mime: str,
        data: bytes,
    ) -> TelegramApiResponse: ...

    async def close(self) -> None: ...


class TelegramHttpApi:
    """Pure-async Telegram Bot API client over shared httpx."""

    def __init__(
        self,
        *,
        api_base_url: str = TELEGRAM_API_BASE_URL,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self._base = api_base_url.rstrip("/")
        self._client = http_client

    def _http(self) -> httpx.AsyncClient:
        return self._client or get_shared_http_client()

    async def get_me(self, bot_token: str) -> TelegramApiResponse:
        resp = await self._http().get(
            f"{self._base}/bot{bot_token}/getMe",
            timeout=15.0,
        )
        return _parse_telegram_response(resp)

    async def get_updates(
        self,
        bot_token: str,
        *,
        offset: int | None,
        timeout: int,
    ) -> TelegramApiResponse:
        params: dict[str, Any] = {
            "timeout": timeout,
            "allowed_updates": '["message"]',
        }
        if offset is not None:
            params["offset"] = offset
        resp = await self._http().get(
            f"{self._base}/bot{bot_token}/getUpdates",
            params=params,
            timeout=float(timeout) + 15.0,
        )
        return _parse_telegram_response(resp)

    async def get_file(self, bot_token: str, *, file_id: str) -> TelegramApiResponse:
        resp = await self._http().get(
            f"{self._base}/bot{bot_token}/getFile",
            params={"file_id": file_id},
            timeout=15.0,
        )
        return _parse_telegram_response(resp)

    async def open_file_download(
        self,
        bot_token: str,
        *,
        file_path: str,
        size: int,
    ) -> AuthenticatedAttachmentStream:
        clean_path = file_path.lstrip("/")
        url = f"{self._base}/file/bot{bot_token}/{quote(clean_path, safe='/')}"
        return await open_http_attachment(
            self._http(),
            url,
            size=size,
            allow_size_mismatch=True,
        )

    async def send_message(
        self,
        bot_token: str,
        *,
        chat_id: str,
        text: str,
    ) -> TelegramApiResponse:
        resp = await self._http().post(
            f"{self._base}/bot{bot_token}/sendMessage",
            json={"chat_id": chat_id, "text": text},
            timeout=20.0,
        )
        return _parse_telegram_response(resp)

    async def send_media(
        self,
        bot_token: str,
        *,
        chat_id: str,
        method: Literal["sendPhoto", "sendDocument"],
        field_name: Literal["photo", "document"],
        filename: str,
        mime: str,
        data: bytes,
    ) -> TelegramApiResponse:
        resp = await self._http().post(
            f"{self._base}/bot{bot_token}/{method}",
            data={"chat_id": chat_id},
            files={field_name: (filename, data, mime)},
            timeout=60.0,
        )
        return _parse_telegram_response(resp)

    async def set_message_reaction(
        self,
        bot_token: str,
        *,
        chat_id: str,
        message_id: str,
        emoji: str | None,
    ) -> TelegramApiResponse:
        try:
            numeric_message_id = int(message_id)
        except ValueError:
            return TelegramApiResponse(status_code=400, ok=False, description="invalid message_id")
        payload: dict[str, Any] = {
            "chat_id": chat_id,
            "message_id": numeric_message_id,
            "reaction": [{"type": "emoji", "emoji": emoji}] if emoji else [],
        }
        resp = await self._http().post(
            f"{self._base}/bot{bot_token}/setMessageReaction",
            json=payload,
            timeout=5.0,
        )
        return _parse_telegram_response(resp)

    async def close(self) -> None:
        return None


class TelegramCredentialValidator:
    """Validate Telegram Bot Token via Bot API getMe."""

    def __init__(self, *, api: TelegramApi | None = None) -> None:
        self._api: TelegramApi = api or TelegramHttpApi()

    async def validate_telegram(self, bot_token: str) -> ValidatedBotIdentity:
        stripped = bot_token.strip()
        if not _TOKEN_FORMAT_RE.match(stripped):
            raise ChannelCredentialsInvalidError("Telegram bot token format is invalid")
        try:
            response = await self._api.get_me(stripped)
        except (httpx.HTTPError, TimeoutError, OSError, ValueError) as exc:
            raise ChannelCredentialsUnverifiedError(
                "Telegram bot token could not be verified"
            ) from exc

        if response.status_code in {401, 403, 404}:
            raise ChannelCredentialsInvalidError("Telegram bot token is invalid")
        if not 200 <= response.status_code < 300 or not response.ok:
            if 400 <= response.status_code < 500:
                raise ChannelCredentialsInvalidError("Telegram bot token was rejected")
            raise ChannelCredentialsUnverifiedError(
                "Telegram bot token could not be verified"
            )
        return _validated_telegram_identity(response.result)


class TelegramAdapter:
    """Pure-async Telegram Bot API adapter using HTTP Long Polling."""

    platform: Literal["telegram"] = "telegram"
    capabilities = ChannelCapabilities(history_backfill=False, file_delivery=True)

    def __init__(
        self,
        *,
        bot_token: str,
        bot_user_id: str,
        bot_username: str | None = None,
        binding_generation: UUID,
        runtime_generation: UUID,
        api: TelegramApi | None = None,
        media_opener: TelegramMediaOpener | None = None,
        poll_timeout_seconds: int = TELEGRAM_POLL_TIMEOUT_SECONDS,
    ) -> None:
        self._bot_token = bot_token
        self._bot_user_id = bot_user_id
        self._bot_username = bot_username.lstrip("@") if bot_username else None
        self._binding_generation = binding_generation
        self._runtime_generation = runtime_generation
        self._api: TelegramApi = api or TelegramHttpApi()
        self._media_opener = media_opener
        self._poll_timeout = poll_timeout_seconds
        self._poll_task: asyncio.Task[None] | None = None
        self._stop_requested = False

    async def start(self, sink: ChannelEventSink) -> None:
        self._stop_requested = False
        me = await self._api.get_me(self._bot_token)
        if me.status_code in {401, 403, 404} or (
            200 <= me.status_code < 300 and not me.ok
        ):
            raise TelegramFatalAuthError("Telegram bot token was rejected on startup")
        if not 200 <= me.status_code < 300:
            raise RuntimeError(f"Telegram startup failed with HTTP {me.status_code}")
        identity = _validated_telegram_identity(me.result)
        if identity.username:
            self._bot_username = identity.username
        self._poll_task = asyncio.create_task(
            self._poll_loop(sink),
            name="telegram-polling",
        )

    async def wait_closed(self) -> None:
        task = self._poll_task
        if task is None:
            return
        await await_future_cancellation_safe(task)

    async def stop(self) -> None:
        self._stop_requested = True
        task = self._poll_task
        if task is not None and not task.done():
            task.cancel()
            await await_future_uninterruptible(
                asyncio.ensure_future(asyncio.gather(task, return_exceptions=True))
            )
        await await_future_uninterruptible(asyncio.create_task(self._api.close()))

    async def open_authenticated_attachment(
        self,
        event: ChannelEvent,
        attachment: ExternalAttachmentDescriptor,
    ) -> AuthenticatedAttachmentStream:
        del event
        if attachment.size is None or attachment.size < 0:
            raise ValueError("Telegram attachment size is unknown")
        file_resp = await self._api.get_file(
            self._bot_token,
            file_id=attachment.source_id,
        )
        if (
            not 200 <= file_resp.status_code < 300
            or not file_resp.ok
            or not isinstance(file_resp.result, Mapping)
        ):
            raise ValueError("Telegram file lookup failed")
        file_path = file_resp.result.get("file_path")
        if not isinstance(file_path, str) or not file_path:
            raise ValueError("Telegram file path is unavailable")
        declared_size = file_resp.result.get("file_size")
        size = (
            declared_size
            if isinstance(declared_size, int)
            and not isinstance(declared_size, bool)
            and declared_size >= 0
            else attachment.size
        )
        return await self._api.open_file_download(
            self._bot_token,
            file_path=file_path,
            size=size,
        )

    async def fetch_recent_context(
        self,
        *,
        chat_id: str,
        before_message_id: str,
        limit: Literal[100],
    ) -> ContextFetchResult:
        del chat_id, before_message_id, limit
        return ContextFetchResult(status="unsupported")

    async def add_reaction(self, *, chat_id: str, message_id: str, emoji: str) -> None:
        method = getattr(self._api, "set_message_reaction", None)
        if method is None:
            return
        try:
            await method(
                self._bot_token,
                chat_id=chat_id,
                message_id=message_id,
                emoji=emoji,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            _LOGGER.debug("Telegram add_reaction skipped (%s): %s", chat_id, exc)

    async def remove_reaction(self, *, chat_id: str, message_id: str, emoji: str) -> None:
        del emoji
        method = getattr(self._api, "set_message_reaction", None)
        if method is None:
            return
        try:
            await method(
                self._bot_token,
                chat_id=chat_id,
                message_id=message_id,
                emoji=None,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            _LOGGER.debug("Telegram remove_reaction skipped (%s): %s", chat_id, exc)

    def plan_delivery(self, message: OutboundMessage) -> DeliveryPlan:
        chunks = (
            split_text_actions(
                message.content,
                max_chars=TELEGRAM_TEXT_LIMIT,
                max_actions=MAX_DELIVERY_ACTIONS,
            )
            if message.content
            else ()
        )
        if len(chunks) + len(message.media) > MAX_DELIVERY_ACTIONS:
            raise DeliveryPlanTooLargeError(
                f"Delivery plan exceeds the {MAX_DELIVERY_ACTIONS}-action limit"
            )
        actions: list[DeliveryAction] = [
            DeliveryAction(
                kind="text_message",
                visible=True,
                content=chunk,
                chat_id=message.chat_id,
                idempotency_key=telegram_action_key(message.delivery_key, index),
            )
            for index, chunk in enumerate(chunks)
        ]
        for media_index, media in enumerate(message.media):
            actions.append(
                DeliveryAction(
                    kind="file_message",
                    visible=True,
                    media_index=media_index,
                    chat_id=message.chat_id,
                    idempotency_key=telegram_action_key(
                        message.delivery_key,
                        len(actions),
                    ),
                    media=media,
                )
            )
        return DeliveryPlan(actions=tuple(actions))

    async def execute_action(
        self,
        action: DeliveryAction,
        *,
        on_issued: ActionIssueHook,
    ) -> ActionResult:
        if action.chat_id is None:
            return ActionResult(
                status="failed",
                error_code="telegram_action_invalid",
                error_message="Telegram target chat_id is missing.",
            )

        issue_error: Exception | None = None

        async def report_issued() -> None:
            nonlocal issue_error
            try:
                await on_issued()
            except Exception as exc:
                issue_error = exc
                raise

        if action.kind == "text_message":
            if not action.content or len(action.content) > TELEGRAM_TEXT_LIMIT:
                return ActionResult(
                    status="failed",
                    error_code="telegram_action_invalid",
                    error_message="Telegram text action is invalid.",
                )
            try:
                await report_issued()
                response = await self._api.send_message(
                    self._bot_token,
                    chat_id=action.chat_id,
                    text=action.content,
                )
            except asyncio.CancelledError:
                raise
            except (httpx.TransportError, TimeoutError, OSError, TelegramOutcomeUnknownError):
                if issue_error is not None:
                    raise issue_error
                return _unknown_result()
            except Exception:
                if issue_error is not None:
                    raise issue_error
                return _unknown_result()
            return _map_delivery_response(response)

        if action.kind == "file_message":
            media = action.media
            if media is None or not media.filename:
                return ActionResult(
                    status="failed",
                    error_code="telegram_action_invalid",
                    error_message="Telegram media action is invalid.",
                )
            if media.size is None:
                return ActionResult(
                    status="failed",
                    error_code=_MEDIA_SIZE_UNKNOWN_CODE,
                    error_message="Telegram requires a known media size before sending.",
                )
            if media.size < 0 or media.size > TELEGRAM_MAX_FILE_BYTES:
                return ActionResult(
                    status="failed",
                    error_code=_REQUEST_TOO_LARGE_CODE,
                    error_message="Telegram media exceeds 50 MiB limit.",
                )
            if self._media_opener is None:
                return ActionResult(
                    status="failed",
                    error_code="telegram_media_unavailable",
                    error_message="Telegram media opener is unavailable.",
                )
            try:
                payload = await _read_bounded_media(self._media_opener, media)
            except asyncio.CancelledError:
                raise
            except Exception:
                return ActionResult(
                    status="failed",
                    error_code="telegram_media_unavailable",
                    error_message="Telegram media could not be opened before sending.",
                )
            is_photo = (
                media.mime.startswith("image/")
                and not media.mime.endswith("svg+xml")
                and len(payload) <= TELEGRAM_PHOTO_LIMIT_BYTES
            )
            method: Literal["sendPhoto", "sendDocument"] = (
                "sendPhoto" if is_photo else "sendDocument"
            )
            field_name: Literal["photo", "document"] = "photo" if is_photo else "document"
            try:
                await report_issued()
                response = await self._api.send_media(
                    self._bot_token,
                    chat_id=action.chat_id,
                    method=method,
                    field_name=field_name,
                    filename=media.filename,
                    mime=media.mime or "application/octet-stream",
                    data=payload,
                )
            except asyncio.CancelledError:
                raise
            except (httpx.TransportError, TimeoutError, OSError, TelegramOutcomeUnknownError):
                if issue_error is not None:
                    raise issue_error
                return _unknown_result()
            except Exception:
                if issue_error is not None:
                    raise issue_error
                return _unknown_result()
            return _map_delivery_response(response)

        return ActionResult(
            status="failed",
            error_code="telegram_action_invalid",
            error_message="Telegram action kind is unsupported.",
        )

    async def _poll_loop(self, sink: ChannelEventSink) -> None:
        offset: int | None = None
        while not self._stop_requested:
            try:
                response = await self._api.get_updates(
                    self._bot_token,
                    offset=offset,
                    timeout=self._poll_timeout,
                )
            except asyncio.CancelledError:
                raise
            except (httpx.HTTPError, TimeoutError, OSError) as exc:
                _LOGGER.warning(
                    "Telegram getUpdates transport error",
                    extra={"event": "telegram_poll_transport_error", "error": str(exc)},
                )
                raise

            if response.status_code in {401, 403, 404}:
                raise TelegramFatalAuthError("Telegram bot token was rejected")
            if response.status_code == 409:
                raise RuntimeError(
                    "Telegram getUpdates conflict (webhook active or duplicate poller)"
                )
            if not 200 <= response.status_code < 300 or not response.ok:
                raise RuntimeError(f"Telegram getUpdates failed with HTTP {response.status_code}")

            updates = response.result if isinstance(response.result, list) else []
            for item in updates:
                if not isinstance(item, Mapping):
                    continue
                update_id = item.get("update_id")
                if isinstance(update_id, int) and not isinstance(update_id, bool):
                    offset = update_id + 1
                message = item.get("message")
                if not isinstance(message, Mapping):
                    continue
                event = _normalize_telegram_message(
                    message,
                    bot_user_id=self._bot_user_id,
                    bot_username=self._bot_username,
                    binding_generation=self._binding_generation,
                    runtime_generation=self._runtime_generation,
                )
                if event is not None:
                    await sink(event)


def telegram_action_key(delivery_key: str, action_index: int) -> str:
    material = f"telegram\0{delivery_key}\0{action_index}".encode()
    return hashlib.sha256(material).hexdigest()[:32]


async def _read_bounded_media(
    opener: TelegramMediaOpener,
    media: ResolvedDeliveryFile,
) -> bytes:
    stream = await opener(media)
    chunks: list[bytes] = []
    observed = 0
    try:
        while True:
            chunk = await stream.read()
            if not isinstance(chunk, bytes):
                raise TypeError("Telegram media stream returned non-bytes")
            if not chunk:
                break
            observed += len(chunk)
            if observed > TELEGRAM_MAX_FILE_BYTES:
                raise ValueError("Telegram media stream exceeded maximum size")
            chunks.append(chunk)
    finally:
        await await_future_uninterruptible(asyncio.create_task(stream.aclose()))
    return b"".join(chunks)


def _normalize_telegram_message(
    message: Mapping[str, Any],
    *,
    bot_user_id: str,
    bot_username: str | None,
    binding_generation: UUID,
    runtime_generation: UUID,
) -> ChannelEvent | None:
    sender = message.get("from")
    chat = message.get("chat")
    if not isinstance(sender, Mapping) or not isinstance(chat, Mapping):
        return None
    if sender.get("is_bot") is True:
        return None
    sender_id_raw = sender.get("id")
    chat_id_raw = chat.get("id")
    message_id_raw = message.get("message_id")
    if sender_id_raw is None or chat_id_raw is None or message_id_raw is None:
        return None
    sender_id = str(sender_id_raw)
    if sender_id == bot_user_id:
        return None
    chat_id = str(chat_id_raw)
    source_message_id = str(message_id_raw)

    chat_type = chat.get("type")
    conversation_kind: Literal["dm", "group"] = "dm" if chat_type == "private" else "group"
    raw_text = message.get("text")
    if not isinstance(raw_text, str):
        raw_text = message.get("caption")
    text = raw_text if isinstance(raw_text, str) else ""

    explicitly_mentions_bot = conversation_kind == "dm"
    reply_msg = message.get("reply_to_message")
    reply_to_bot = False
    if not explicitly_mentions_bot and bot_username:
        mention_token = f"@{bot_username.casefold()}"
        if mention_token in text.casefold():
            explicitly_mentions_bot = True
    if isinstance(reply_msg, Mapping):
        reply_from = reply_msg.get("from")
        if isinstance(reply_from, Mapping) and str(reply_from.get("id")) == bot_user_id:
            reply_to_bot = True
    if not explicitly_mentions_bot and reply_to_bot:
        explicitly_mentions_bot = True

    mentions_other_users = _telegram_mentions_other(
        message, bot_username=bot_username, bot_user_id=bot_user_id
    )

    cleaned_text = text
    if bot_username:
        cleaned_text = re.sub(
            rf"@{re.escape(bot_username)}\b",
            "",
            cleaned_text,
            flags=re.IGNORECASE,
        ).strip()

    attachments = list(_telegram_attachments(message))
    reply_context: tuple[ChannelContextMessage, ...] = ()
    if isinstance(reply_msg, Mapping):
        seen_ids = {item.source_id for item in attachments}
        for ref_att in _telegram_attachments(reply_msg):
            if len(attachments) >= 10:
                break
            if ref_att.source_id not in seen_ids:
                seen_ids.add(ref_att.source_id)
                attachments.append(ref_att)
        ctx_msg = _telegram_reply_context(reply_msg)
        if ctx_msg is not None:
            reply_context = (ctx_msg,)

    return ChannelEvent(
        platform="telegram",
        binding_generation=binding_generation,
        runtime_generation=runtime_generation,
        source_message_id=source_message_id,
        chat_id=chat_id,
        conversation_kind=conversation_kind,
        sender_id=sender_id,
        sender_display_name=_telegram_sender_name(sender),
        sender_kind="human",
        explicitly_mentions_bot=explicitly_mentions_bot,
        text=cleaned_text,
        attachments=tuple(attachments),
        reply_context=reply_context,
        conversation_label=_telegram_conversation_label(chat, sender, conversation_kind),
        reply_to_bot=reply_to_bot,
        mentions_other_users=mentions_other_users,
    )


def _telegram_mentions_other(
    message: Mapping[str, Any],
    *,
    bot_username: str | None,
    bot_user_id: str,
) -> bool:
    raw_text = message.get("text")
    if not isinstance(raw_text, str):
        raw_text = message.get("caption")
    if isinstance(raw_text, str):
        for token in re.findall(r"@([A-Za-z0-9_]{3,})", raw_text):
            if bot_username is None or token.casefold() != bot_username.casefold():
                return True
    entities = message.get("entities")
    if isinstance(entities, list):
        for entity in entities:
            if not isinstance(entity, Mapping) or entity.get("type") != "text_mention":
                continue
            user = entity.get("user")
            if isinstance(user, Mapping) and str(user.get("id")) != bot_user_id:
                return True
    return False


def _telegram_reply_context(reply_msg: Mapping[str, Any]) -> ChannelContextMessage | None:
    reply_from = reply_msg.get("from")
    sender_id = (
        str(reply_from.get("id"))
        if isinstance(reply_from, Mapping) and reply_from.get("id") is not None
        else None
    )
    sender_name = (
        _telegram_sender_name(reply_from) if isinstance(reply_from, Mapping) else None
    )
    text = reply_msg.get("text")
    if not isinstance(text, str):
        text = reply_msg.get("caption")
    if not isinstance(text, str):
        text = ""
    date_ts = reply_msg.get("date")
    sent_at = (
        datetime.fromtimestamp(date_ts, tz=UTC).isoformat()
        if isinstance(date_ts, int) and not isinstance(date_ts, bool)
        else None
    )
    msg_id = reply_msg.get("message_id")
    attachments = _telegram_attachments(reply_msg)
    return ChannelContextMessage(
        source_message_id=str(msg_id) if msg_id is not None else None,
        sender_id=sender_id,
        sender_display_name=sender_name,
        sent_at=sent_at,
        text=text,
        attachment_summaries=tuple(item.filename for item in attachments),
        attachments=context_attachments_from_descriptors(attachments),
    )


def _telegram_attachments(message: Mapping[str, Any]) -> tuple[ExternalAttachmentDescriptor, ...]:
    descriptors: list[ExternalAttachmentDescriptor] = []
    photos = message.get("photo")
    if isinstance(photos, list) and photos:
        best_photo = max(
            (item for item in photos if isinstance(item, Mapping) and isinstance(item.get("file_id"), str)),
            key=lambda item: int(item.get("file_size") or 0),
            default=None,
        )
        if best_photo is not None:
            size = best_photo.get("file_size")
            descriptors.append(
                ExternalAttachmentDescriptor(
                    source_id=str(best_photo["file_id"]),
                    filename=f"photo_{message.get('message_id', 'img')}.jpg",
                    content_type="image/jpeg",
                    size=size if isinstance(size, int) and not isinstance(size, bool) and size >= 0 else None,
                )
            )
    for key, fallback_name, fallback_mime in (
        ("document", "document", None),
        ("audio", "audio.mp3", "audio/mpeg"),
        ("voice", "voice.ogg", "audio/ogg"),
        ("video", "video.mp4", "video/mp4"),
    ):
        obj = message.get(key)
        if not isinstance(obj, Mapping):
            continue
        file_id = obj.get("file_id")
        if not isinstance(file_id, str) or not file_id:
            continue
        filename = obj.get("file_name")
        mime = obj.get("mime_type")
        size = obj.get("file_size")
        descriptors.append(
            ExternalAttachmentDescriptor(
                source_id=file_id,
                filename=filename if isinstance(filename, str) and filename else fallback_name,
                content_type=mime if isinstance(mime, str) and mime else fallback_mime,
                size=size if isinstance(size, int) and not isinstance(size, bool) and size >= 0 else None,
            )
        )
    return tuple(descriptors)


def _telegram_sender_name(sender: Mapping[str, Any]) -> str | None:
    username = sender.get("username")
    if isinstance(username, str) and username:
        return username
    first = sender.get("first_name")
    last = sender.get("last_name")
    parts = [p.strip() for p in (first, last) if isinstance(p, str) and p.strip()]
    return " ".join(parts) if parts else None


def _telegram_conversation_label(
    chat: Mapping[str, Any],
    sender: Mapping[str, Any],
    kind: Literal["dm", "group"],
) -> str | None:
    raw = (
        _telegram_sender_name(sender)
        if kind == "dm"
        else chat.get("title") or chat.get("username")
    )
    if not isinstance(raw, str):
        return None
    collapsed = " ".join(raw.split())
    return collapsed[:120] if collapsed else None


def _validated_telegram_identity(result: object) -> ValidatedBotIdentity:
    if not isinstance(result, Mapping):
        raise ChannelCredentialsUnverifiedError("Telegram getMe response is invalid")
    user_id = result.get("id")
    if not isinstance(user_id, int) or isinstance(user_id, bool) or result.get("is_bot") is not True:
        raise ChannelCredentialsUnverifiedError("Telegram getMe identity is invalid")
    username = result.get("username")
    first_name = result.get("first_name")
    clean_username = username if isinstance(username, str) and username else None
    display_name = (
        f"@{clean_username}"
        if clean_username
        else first_name
        if isinstance(first_name, str) and first_name
        else str(user_id)
    )
    return ValidatedBotIdentity(
        identity_id=str(user_id),
        bot_user_id=str(user_id),
        display_name=display_name,
        avatar_url=None,
        username=clean_username,
    )


def _parse_telegram_response(response: httpx.Response) -> TelegramApiResponse:
    try:
        body = response.json()
    except ValueError:
        body = None
    if not isinstance(body, Mapping):
        return TelegramApiResponse(status_code=response.status_code, ok=False)
    result = body.get("result")
    msg_id: str | None = None
    if isinstance(result, Mapping) and result.get("message_id") is not None:
        msg_id = str(result["message_id"])
    description = body.get("description")
    return TelegramApiResponse(
        status_code=response.status_code,
        ok=body.get("ok") is True,
        result=result,
        description=description if isinstance(description, str) else None,
        message_id=msg_id,
    )


def _map_delivery_response(response: TelegramApiResponse) -> ActionResult:
    if 200 <= response.status_code < 300 and response.ok:
        return ActionResult(status="sent", platform_message_id=response.message_id)
    if response.status_code == 429:
        return ActionResult(
            status="failed",
            error_code=_RATE_LIMITED_CODE,
            error_message="Telegram rate limited the delivery.",
        )
    if 400 <= response.status_code < 500:
        return ActionResult(
            status="failed",
            error_code=_REQUEST_REJECTED_CODE,
            error_message=response.description or "Telegram rejected the action.",
        )
    return _unknown_result()


def _unknown_result() -> ActionResult:
    return ActionResult(
        status="unknown",
        error_code=_OUTCOME_UNKNOWN_CODE,
        error_message="Telegram action outcome is unknown after issue.",
    )
