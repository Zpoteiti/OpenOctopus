from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from collections import deque
from collections.abc import Mapping
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from typing import Any, Literal, Protocol
from uuid import UUID

import httpx
import websockets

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

SLACK_TEXT_LIMIT = 4_000
SLACK_MAX_FILE_BYTES = 50 * 1024 * 1024
SLACK_API_BASE_URL = "https://slack.com/api"

_LOGGER = logging.getLogger(__name__)

_REQUEST_REJECTED_CODE = "slack_request_rejected"
_RATE_LIMITED_CODE = "slack_rate_limited"
_OUTCOME_UNKNOWN_CODE = "slack_outcome_unknown"
_REQUEST_TOO_LARGE_CODE = "slack_request_too_large"
_MEDIA_SIZE_UNKNOWN_CODE = "tool_channel_media_size_unknown"
_INVALID_AUTH_ERRORS = frozenset(
    {
        "invalid_auth",
        "not_authed",
        "token_revoked",
        "token_expired",
        "account_inactive",
        "missing_scope",
        "ekm_access_denied",
    }
)


class SlackFatalAuthError(Exception):
    """Slack rejected bot_token or app_token."""


class SlackOutcomeUnknownError(Exception):
    """A Slack send call was issued but its outcome could not be observed."""


@dataclass(frozen=True, slots=True)
class SlackApiResponse:
    status_code: int
    ok: bool
    data: dict[str, Any]
    error: str | None = None


class SlackSocketConnection(Protocol):
    async def recv(self) -> str | bytes: ...

    async def send(self, message: str | bytes) -> None: ...

    async def close(self) -> None: ...


class SlackSocketConnector(Protocol):
    def __call__(self, url: str) -> AbstractAsyncContextManager[SlackSocketConnection]: ...


class SlackMediaStream(Protocol):
    async def read(self) -> bytes: ...

    async def aclose(self) -> None: ...


class SlackMediaOpener(Protocol):
    async def __call__(self, media: ResolvedDeliveryFile) -> SlackMediaStream: ...


class SlackApi(Protocol):
    async def auth_test(self, bot_token: str) -> SlackApiResponse: ...

    async def open_socket_url(self, app_token: str) -> SlackApiResponse: ...

    async def post_message(
        self,
        bot_token: str,
        *,
        channel: str,
        text: str,
    ) -> SlackApiResponse: ...

    async def upload_file(
        self,
        bot_token: str,
        *,
        channel: str,
        filename: str,
        data: bytes,
        on_issued: ActionIssueHook,
    ) -> SlackApiResponse: ...

    async def conversations_history(
        self,
        bot_token: str,
        *,
        channel: str,
        latest: str,
        limit: int,
    ) -> SlackApiResponse: ...

    async def open_private_file(
        self,
        bot_token: str,
        *,
        url: str,
        size: int,
    ) -> AuthenticatedAttachmentStream: ...

    async def close(self) -> None: ...


_SLACK_EMOJI_MAP = {
    "👀": "eyes",
}


def _slack_reaction_name(emoji: str) -> str:
    if emoji in _SLACK_EMOJI_MAP:
        return _SLACK_EMOJI_MAP[emoji]
    return emoji.strip(":") or "eyes"


class SlackHttpApi:
    """Pure-async Slack Web API client over shared httpx."""

    def __init__(
        self,
        *,
        api_base_url: str = SLACK_API_BASE_URL,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self._base = api_base_url.rstrip("/")
        self._client = http_client

    def _http(self) -> httpx.AsyncClient:
        return self._client or get_shared_http_client()

    async def auth_test(self, bot_token: str) -> SlackApiResponse:
        resp = await self._http().post(
            f"{self._base}/auth.test",
            headers={"Authorization": f"Bearer {bot_token}"},
            timeout=15.0,
        )
        return _parse_slack_response(resp)

    async def open_socket_url(self, app_token: str) -> SlackApiResponse:
        resp = await self._http().post(
            f"{self._base}/apps.connections.open",
            headers={"Authorization": f"Bearer {app_token}"},
            timeout=15.0,
        )
        return _parse_slack_response(resp)

    async def post_message(
        self,
        bot_token: str,
        *,
        channel: str,
        text: str,
    ) -> SlackApiResponse:
        resp = await self._http().post(
            f"{self._base}/chat.postMessage",
            headers={"Authorization": f"Bearer {bot_token}"},
            json={"channel": channel, "text": text},
            timeout=20.0,
        )
        return _parse_slack_response(resp)

    async def add_reaction(
        self,
        bot_token: str,
        *,
        channel: str,
        timestamp: str,
        name: str,
    ) -> SlackApiResponse:
        resp = await self._http().post(
            f"{self._base}/reactions.add",
            headers={"Authorization": f"Bearer {bot_token}"},
            json={"channel": channel, "timestamp": timestamp, "name": name},
            timeout=5.0,
        )
        return _parse_slack_response(resp)

    async def remove_reaction(
        self,
        bot_token: str,
        *,
        channel: str,
        timestamp: str,
        name: str,
    ) -> SlackApiResponse:
        resp = await self._http().post(
            f"{self._base}/reactions.remove",
            headers={"Authorization": f"Bearer {bot_token}"},
            json={"channel": channel, "timestamp": timestamp, "name": name},
            timeout=5.0,
        )
        return _parse_slack_response(resp)

    async def upload_file(
        self,
        bot_token: str,
        *,
        channel: str,
        filename: str,
        data: bytes,
        on_issued: ActionIssueHook,
    ) -> SlackApiResponse:
        url_resp = _parse_slack_response(
            await self._http().post(
                f"{self._base}/files.getUploadURLExternal",
                headers={"Authorization": f"Bearer {bot_token}"},
                data={"filename": filename, "length": str(len(data))},
                timeout=20.0,
            )
        )
        if not url_resp.ok:
            return url_resp
        upload_url = url_resp.data.get("upload_url")
        file_id = url_resp.data.get("file_id")
        if not isinstance(upload_url, str) or not isinstance(file_id, str):
            return SlackApiResponse(
                status_code=200,
                ok=False,
                data={},
                error="slack_upload_url_missing",
            )
        put_resp = await self._http().post(
            upload_url,
            content=data,
            headers={"Content-Type": "application/octet-stream"},
            timeout=60.0,
        )
        if not 200 <= put_resp.status_code < 300:
            return SlackApiResponse(
                status_code=put_resp.status_code,
                ok=False,
                data={},
                error="slack_upload_transfer_failed",
            )
        await on_issued()
        complete_resp = await self._http().post(
            f"{self._base}/files.completeUploadExternal",
            headers={"Authorization": f"Bearer {bot_token}"},
            json={"files": [{"id": file_id, "title": filename}], "channel_id": channel},
            timeout=20.0,
        )
        return _parse_slack_response(complete_resp)

    async def conversations_history(
        self,
        bot_token: str,
        *,
        channel: str,
        latest: str,
        limit: int,
    ) -> SlackApiResponse:
        resp = await self._http().get(
            f"{self._base}/conversations.history",
            headers={"Authorization": f"Bearer {bot_token}"},
            params={
                "channel": channel,
                "latest": latest,
                "inclusive": "false",
                "limit": limit,
            },
            timeout=15.0,
        )
        return _parse_slack_response(resp)

    async def fetch_message(
        self,
        bot_token: str,
        *,
        channel: str,
        ts: str,
    ) -> SlackApiResponse:
        resp = await self._http().get(
            f"{self._base}/conversations.history",
            headers={"Authorization": f"Bearer {bot_token}"},
            params={
                "channel": channel,
                "latest": ts,
                "oldest": ts,
                "inclusive": "true",
                "limit": 1,
            },
            timeout=15.0,
        )
        parsed = _parse_slack_response(resp)
        messages = parsed.data.get("messages") if parsed.ok else None
        if isinstance(messages, list) and messages:
            return parsed
        replies_resp = await self._http().get(
            f"{self._base}/conversations.replies",
            headers={"Authorization": f"Bearer {bot_token}"},
            params={
                "channel": channel,
                "ts": ts,
                "inclusive": "true",
                "limit": 1,
            },
            timeout=15.0,
        )
        return _parse_slack_response(replies_resp)

    async def open_private_file(
        self,
        bot_token: str,
        *,
        url: str,
        size: int,
    ) -> AuthenticatedAttachmentStream:
        if not _valid_slack_file_url(url):
            raise ValueError("Slack attachment URL is invalid")
        return await open_http_attachment(
            self._http(),
            url,
            size=size,
            headers={"Authorization": f"Bearer {bot_token}"},
            allow_size_mismatch=True,
        )

    async def close(self) -> None:
        return None


def _default_ws_connector(url: str) -> AbstractAsyncContextManager[SlackSocketConnection]:
    return websockets.connect(url)


class SlackCredentialValidator:
    """Validate Slack bot_token (xoxb) + Socket Mode app_token (xapp)."""

    def __init__(self, *, api: SlackApi | None = None) -> None:
        self._api: SlackApi = api or SlackHttpApi()

    async def validate_slack(
        self,
        bot_token: str,
        app_token: str,
    ) -> ValidatedBotIdentity:
        bot = bot_token.strip()
        app = app_token.strip()
        if not bot or not app:
            raise ChannelCredentialsInvalidError("Slack tokens must not be empty")
        try:
            auth = await self._api.auth_test(bot)
        except (httpx.HTTPError, TimeoutError, OSError, ValueError) as exc:
            raise ChannelCredentialsUnverifiedError(
                "Slack bot token could not be verified"
            ) from exc
        _check_slack_credential_response(auth, label="Slack bot token")

        team_id = auth.data.get("team_id")
        user_id = auth.data.get("user_id")
        bot_name = auth.data.get("user") or auth.data.get("team")
        if not isinstance(team_id, str) or not team_id or not isinstance(user_id, str) or not user_id:
            raise ChannelCredentialsUnverifiedError("Slack auth.test response is incomplete")

        try:
            sock = await self._api.open_socket_url(app)
        except (httpx.HTTPError, TimeoutError, OSError, ValueError) as exc:
            raise ChannelCredentialsUnverifiedError(
                "Slack app token could not be verified"
            ) from exc
        _check_slack_credential_response(sock, label="Slack app token")
        ws_url = sock.data.get("url")
        if not isinstance(ws_url, str) or not ws_url.startswith("wss://"):
            raise ChannelCredentialsUnverifiedError(
                "Slack Socket Mode did not return a wss URL"
            )
        return ValidatedBotIdentity(
            identity_id=team_id,
            bot_user_id=user_id,
            display_name=bot_name if isinstance(bot_name, str) and bot_name else user_id,
            avatar_url=None,
        )


class SlackAdapter:
    """Pure-async Slack Socket Mode adapter."""

    platform: Literal["slack"] = "slack"
    capabilities = ChannelCapabilities(history_backfill=True, file_delivery=True)

    def __init__(
        self,
        *,
        bot_token: str,
        app_token: str,
        bot_user_id: str,
        binding_generation: UUID,
        runtime_generation: UUID,
        api: SlackApi | None = None,
        ws_connector: SlackSocketConnector | None = None,
        media_opener: SlackMediaOpener | None = None,
    ) -> None:
        self._bot_token = bot_token
        self._app_token = app_token
        self._bot_user_id = bot_user_id
        self._binding_generation = binding_generation
        self._runtime_generation = runtime_generation
        self._api: SlackApi = api or SlackHttpApi()
        self._ws_connector = ws_connector or _default_ws_connector
        self._media_opener = media_opener
        self._socket_task: asyncio.Task[None] | None = None
        self._stop_requested = False
        self._seen_events: deque[tuple[str, str]] = deque(maxlen=512)

    async def start(self, sink: ChannelEventSink) -> None:
        self._stop_requested = False
        sock = await self._api.open_socket_url(self._app_token)
        if not sock.ok or not isinstance(sock.data.get("url"), str):
            if sock.error in _INVALID_AUTH_ERRORS or sock.status_code in {401, 403}:
                raise SlackFatalAuthError("Slack app token rejected")
            raise RuntimeError(f"Slack apps.connections.open failed: {sock.error}")
        ws_url = str(sock.data["url"])
        ready = asyncio.Event()
        self._socket_task = asyncio.create_task(
            self._socket_loop(ws_url, sink, ready),
            name="slack-socket-mode",
        )
        ready_task = asyncio.create_task(ready.wait(), name="slack-socket-ready")
        try:
            await asyncio.wait(
                {self._socket_task, ready_task},
                return_when=asyncio.FIRST_COMPLETED,
                timeout=15.0,
            )
        finally:
            if not ready_task.done():
                ready_task.cancel()
                await asyncio.gather(ready_task, return_exceptions=True)
        if self._socket_task.done():
            await self._socket_task

    async def wait_closed(self) -> None:
        task = self._socket_task
        if task is None:
            return
        await await_future_cancellation_safe(task)

    async def stop(self) -> None:
        self._stop_requested = True
        task = self._socket_task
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
            raise ValueError("Slack attachment size is unknown")
        return await self._api.open_private_file(
            self._bot_token,
            url=attachment.source_id,
            size=attachment.size,
        )

    async def fetch_message_attachment(
        self,
        *,
        chat_id: str,
        message_id: str,
        attachment_index: int,
    ) -> tuple[ExternalAttachmentDescriptor, AuthenticatedAttachmentStream]:
        if attachment_index < 0:
            raise ValueError("Slack attachment index must be non-negative")
        fetch_fn = getattr(self._api, "fetch_message", None)
        if fetch_fn is None:
            raise ValueError("Slack attachment fetch is unavailable")
        resp = await fetch_fn(self._bot_token, channel=chat_id, ts=message_id)
        if not 200 <= resp.status_code < 300 or not resp.ok:
            raise ValueError(resp.error or "Slack message lookup failed")
        messages = resp.data.get("messages")
        if not isinstance(messages, list):
            raise ValueError("Slack message lookup returned no messages")
        target_msg = next(
            (
                item
                for item in messages
                if isinstance(item, Mapping) and str(item.get("ts") or "") == message_id
            ),
            messages[0] if messages and isinstance(messages[0], Mapping) else None,
        )
        if target_msg is None:
            raise ValueError("Slack message not found")
        attachments = _slack_attachments(target_msg)
        if attachment_index >= len(attachments):
            raise ValueError(
                f"Attachment index {attachment_index} out of range (message has {len(attachments)} attachments)"
            )
        descriptor = attachments[attachment_index]
        if descriptor.size is None:
            raise ValueError("Slack attachment size is unknown")
        stream = await self._api.open_private_file(
            self._bot_token,
            url=descriptor.source_id,
            size=descriptor.size,
        )
        return descriptor, stream

    async def add_reaction(self, *, chat_id: str, message_id: str, emoji: str) -> None:
        method = getattr(self._api, "add_reaction", None)
        if method is None:
            return
        try:
            await method(
                self._bot_token,
                channel=chat_id,
                timestamp=message_id,
                name=_slack_reaction_name(emoji),
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            _LOGGER.debug("Slack add_reaction skipped (%s): %s", chat_id, exc)

    async def remove_reaction(self, *, chat_id: str, message_id: str, emoji: str) -> None:
        method = getattr(self._api, "remove_reaction", None)
        if method is None:
            return
        try:
            await method(
                self._bot_token,
                channel=chat_id,
                timestamp=message_id,
                name=_slack_reaction_name(emoji),
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            _LOGGER.debug("Slack remove_reaction skipped (%s): %s", chat_id, exc)

    async def fetch_recent_context(
        self,
        *,
        chat_id: str,
        before_message_id: str,
        limit: Literal[100],
    ) -> ContextFetchResult:
        try:
            resp = await self._api.conversations_history(
                self._bot_token,
                channel=chat_id,
                latest=before_message_id,
                limit=limit,
            )
        except Exception:
            return ContextFetchResult(
                status="failed",
                error_code="slack_history_unavailable",
                error_message="Slack conversation history is unavailable.",
            )
        if not 200 <= resp.status_code < 300 or not resp.ok:
            return ContextFetchResult(
                status="failed",
                error_code="slack_history_unavailable",
                error_message=resp.error or "Slack conversation history is unavailable.",
            )
        raw_messages = resp.data.get("messages")
        if not isinstance(raw_messages, list):
            return ContextFetchResult(status="available", messages=())
        normalized: list[ChannelContextMessage] = []
        for item in reversed(raw_messages):
            if not isinstance(item, Mapping):
                continue
            ctx_msg = _slack_context_message(item, self._bot_user_id)
            if ctx_msg is not None:
                normalized.append(ctx_msg)
        return ContextFetchResult(status="available", messages=tuple(normalized))

    def plan_delivery(self, message: OutboundMessage) -> DeliveryPlan:
        chunks = (
            split_text_actions(
                message.content,
                max_chars=SLACK_TEXT_LIMIT,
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
                idempotency_key=slack_action_key(message.delivery_key, index),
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
                    idempotency_key=slack_action_key(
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
                error_code="slack_action_invalid",
                error_message="Slack channel id is missing.",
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
            if not action.content or len(action.content) > SLACK_TEXT_LIMIT:
                return ActionResult(
                    status="failed",
                    error_code="slack_action_invalid",
                    error_message="Slack text action is invalid.",
                )
            try:
                await report_issued()
                response = await self._api.post_message(
                    self._bot_token,
                    channel=action.chat_id,
                    text=action.content,
                )
            except asyncio.CancelledError:
                raise
            except (httpx.TransportError, TimeoutError, OSError, SlackOutcomeUnknownError):
                if issue_error is not None:
                    raise issue_error
                return _unknown_result()
            except Exception:
                if issue_error is not None:
                    raise issue_error
                return _unknown_result()
            return _map_slack_delivery_response(response)

        if action.kind == "file_message":
            media = action.media
            if media is None or not media.filename:
                return ActionResult(
                    status="failed",
                    error_code="slack_action_invalid",
                    error_message="Slack media action is invalid.",
                )
            if media.size is None:
                return ActionResult(
                    status="failed",
                    error_code=_MEDIA_SIZE_UNKNOWN_CODE,
                    error_message="Slack requires a known media size before sending.",
                )
            if media.size < 0 or media.size > SLACK_MAX_FILE_BYTES:
                return ActionResult(
                    status="failed",
                    error_code=_REQUEST_TOO_LARGE_CODE,
                    error_message="Slack media exceeds 50 MiB limit.",
                )
            if self._media_opener is None:
                return ActionResult(
                    status="failed",
                    error_code="slack_media_unavailable",
                    error_message="Slack media opener is unavailable.",
                )
            try:
                payload = await _read_bounded_media(self._media_opener, media)
            except asyncio.CancelledError:
                raise
            except Exception:
                return ActionResult(
                    status="failed",
                    error_code="slack_media_unavailable",
                    error_message="Slack media could not be opened before sending.",
                )
            try:
                response = await self._api.upload_file(
                    self._bot_token,
                    channel=action.chat_id,
                    filename=media.filename,
                    data=payload,
                    on_issued=report_issued,
                )
            except asyncio.CancelledError:
                raise
            except (httpx.TransportError, TimeoutError, OSError, SlackOutcomeUnknownError):
                if issue_error is not None:
                    raise issue_error
                return _unknown_result()
            except Exception:
                if issue_error is not None:
                    raise issue_error
                return _unknown_result()
            return _map_slack_delivery_response(response)

        return ActionResult(
            status="failed",
            error_code="slack_action_invalid",
            error_message="Slack action kind is unsupported.",
        )

    async def _socket_loop(
        self,
        ws_url: str,
        sink: ChannelEventSink,
        ready: asyncio.Event,
    ) -> None:
        async with self._ws_connector(ws_url) as ws:
            ready.set()
            while not self._stop_requested:
                raw = await ws.recv()
                if isinstance(raw, bytes):
                    raw = raw.decode("utf-8", errors="replace")
                try:
                    frame = json.loads(raw)
                except ValueError:
                    continue
                if not isinstance(frame, Mapping):
                    continue
                envelope_id = frame.get("envelope_id")
                if isinstance(envelope_id, str) and envelope_id:
                    await ws.send(json.dumps({"envelope_id": envelope_id}))
                frame_type = frame.get("type")
                if frame_type == "disconnect":
                    return
                if frame_type != "events_api":
                    continue
                payload = frame.get("payload")
                if not isinstance(payload, Mapping):
                    continue
                slack_event = payload.get("event")
                if not isinstance(slack_event, Mapping):
                    continue
                normalized = _normalize_slack_event(
                    slack_event,
                    bot_user_id=self._bot_user_id,
                    binding_generation=self._binding_generation,
                    runtime_generation=self._runtime_generation,
                    seen=self._seen_events,
                )
                if normalized is not None:
                    await sink(normalized)


def slack_action_key(delivery_key: str, action_index: int) -> str:
    material = f"slack\0{delivery_key}\0{action_index}".encode()
    return hashlib.sha256(material).hexdigest()[:32]


async def _read_bounded_media(
    opener: SlackMediaOpener,
    media: ResolvedDeliveryFile,
) -> bytes:
    stream = await opener(media)
    chunks: list[bytes] = []
    observed = 0
    try:
        while True:
            chunk = await stream.read()
            if not isinstance(chunk, bytes):
                raise TypeError("Slack media stream returned non-bytes")
            if not chunk:
                break
            observed += len(chunk)
            if observed > SLACK_MAX_FILE_BYTES:
                raise ValueError("Slack media stream exceeded maximum size")
            chunks.append(chunk)
    finally:
        await await_future_uninterruptible(asyncio.create_task(stream.aclose()))
    return b"".join(chunks)


def _normalize_slack_event(
    event: Mapping[str, Any],
    *,
    bot_user_id: str,
    binding_generation: UUID,
    runtime_generation: UUID,
    seen: deque[tuple[str, str]],
) -> ChannelEvent | None:
    event_type = event.get("type")
    if event_type not in {"message", "app_mention"}:
        return None
    if event.get("bot_id") is not None:
        return None
    subtype = event.get("subtype")
    if subtype in {
        "bot_message",
        "message_changed",
        "message_deleted",
        "channel_join",
        "channel_leave",
    }:
        return None
    sender_id = event.get("user")
    chat_id = event.get("channel")
    ts = event.get("ts")
    if (
        not isinstance(sender_id, str)
        or not sender_id
        or sender_id == bot_user_id
        or not isinstance(chat_id, str)
        or not chat_id
        or not isinstance(ts, str)
        or not ts
    ):
        return None

    dedupe_key = (chat_id, ts)
    if dedupe_key in seen:
        return None
    seen.append(dedupe_key)

    channel_type = event.get("channel_type")
    conversation_kind: Literal["dm", "group"] = (
        "dm" if channel_type == "im" or chat_id.startswith("D") else "group"
    )
    raw_text = event.get("text")
    text = raw_text if isinstance(raw_text, str) else ""
    mention_tag = f"<@{bot_user_id}>"
    mentions_bot = mention_tag in text
    explicitly_mentions_bot = (
        conversation_kind == "dm"
        or event_type == "app_mention"
        or mentions_bot
    )
    parent_user_id = event.get("parent_user_id")
    reply_to_bot = (
        conversation_kind != "dm"
        and isinstance(parent_user_id, str)
        and parent_user_id == bot_user_id
    )
    mentions_other_users = "<@" in text.replace(mention_tag, "")

    cleaned_text = text.replace(mention_tag, "").strip()
    return ChannelEvent(
        platform="slack",
        binding_generation=binding_generation,
        runtime_generation=runtime_generation,
        source_message_id=ts,
        chat_id=chat_id,
        conversation_kind=conversation_kind,
        sender_id=sender_id,
        sender_display_name=sender_id,
        sender_kind="human",
        explicitly_mentions_bot=explicitly_mentions_bot,
        text=cleaned_text,
        attachments=_slack_attachments(event),
        reply_to_bot=reply_to_bot,
        mentions_other_users=mentions_other_users,
    )


def _slack_context_message(
    item: Mapping[str, Any],
    bot_user_id: str,
) -> ChannelContextMessage | None:
    if item.get("bot_id") is not None:
        return None
    sender_id = item.get("user")
    text = item.get("text")
    ts = item.get("ts")
    if not isinstance(sender_id, str) and not isinstance(text, str):
        return None
    descriptors = _slack_attachments(item)
    return ChannelContextMessage(
        source_message_id=ts if isinstance(ts, str) else None,
        sender_id=sender_id if isinstance(sender_id, str) else None,
        sender_display_name=sender_id if isinstance(sender_id, str) else None,
        sent_at=ts if isinstance(ts, str) else None,
        text=(text if isinstance(text, str) else "").replace(f"<@{bot_user_id}>", "").strip(),
        attachment_summaries=tuple(att.filename for att in descriptors),
        attachments=context_attachments_from_descriptors(descriptors),
    )


def _slack_attachments(event: Mapping[str, Any]) -> tuple[ExternalAttachmentDescriptor, ...]:
    raw_files = event.get("files")
    if not isinstance(raw_files, list):
        return ()
    descriptors: list[ExternalAttachmentDescriptor] = []
    for item in raw_files:
        if not isinstance(item, Mapping):
            continue
        url = item.get("url_private_download") or item.get("url_private")
        filename = item.get("name") or item.get("title") or "file"
        if not isinstance(url, str) or not _valid_slack_file_url(url):
            continue
        mime = item.get("mimetype")
        size = item.get("size")
        descriptors.append(
            ExternalAttachmentDescriptor(
                source_id=url,
                filename=str(filename),
                content_type=mime if isinstance(mime, str) and mime else None,
                size=size if isinstance(size, int) and not isinstance(size, bool) and size >= 0 else None,
            )
        )
    return tuple(descriptors)


def _valid_slack_file_url(value: str) -> bool:
    try:
        url = httpx.URL(value)
    except ValueError:
        return False
    return (
        url.scheme == "https"
        and url.port in {None, 443}
        and url.userinfo == b""
        and (url.host == "slack.com" or url.host.endswith(".slack.com"))
    )


def _parse_slack_response(response: httpx.Response) -> SlackApiResponse:
    try:
        body = response.json()
    except ValueError:
        body = None
    if not isinstance(body, Mapping):
        return SlackApiResponse(status_code=response.status_code, ok=False, data={})
    error = body.get("error")
    return SlackApiResponse(
        status_code=response.status_code,
        ok=body.get("ok") is True,
        data=dict(body),
        error=error if isinstance(error, str) else None,
    )


def _check_slack_credential_response(response: SlackApiResponse, *, label: str) -> None:
    if 200 <= response.status_code < 300 and response.ok:
        return
    if response.status_code in {401, 403} or response.error in _INVALID_AUTH_ERRORS:
        raise ChannelCredentialsInvalidError(f"{label} is invalid")
    if 400 <= response.status_code < 500:
        raise ChannelCredentialsInvalidError(f"{label} was rejected")
    raise ChannelCredentialsUnverifiedError(f"{label} could not be verified")


def _map_slack_delivery_response(response: SlackApiResponse) -> ActionResult:
    if 200 <= response.status_code < 300 and response.ok:
        ts = response.data.get("ts")
        if not isinstance(ts, str):
            files = response.data.get("files")
            if isinstance(files, list) and files and isinstance(files[0], Mapping):
                ts = str(files[0].get("id")) if files[0].get("id") is not None else None
        return ActionResult(status="sent", platform_message_id=ts if isinstance(ts, str) else None)
    if response.status_code == 429 or response.error == "ratelimited":
        return ActionResult(
            status="failed",
            error_code=_RATE_LIMITED_CODE,
            error_message="Slack rate limited the delivery.",
        )
    if 400 <= response.status_code < 500 or response.error is not None:
        return ActionResult(
            status="failed",
            error_code=_REQUEST_REJECTED_CODE,
            error_message=response.error or "Slack rejected the action.",
        )
    return _unknown_result()


def _unknown_result() -> ActionResult:
    return ActionResult(
        status="unknown",
        error_code=_OUTCOME_UNKNOWN_CODE,
        error_message="Slack action outcome is unknown after issue.",
    )
