"""WeCom (Enterprise WeChat) AI Bot WebSocket long-connection adapter."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import re
from collections import OrderedDict
from collections.abc import Mapping
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from typing import Any, Literal, Protocol
from uuid import UUID, uuid4

import httpx
import websockets
from cryptography.hazmat.primitives import padding as crypto_padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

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
    split_text_actions,
)
from ..types import (
    ChannelCapabilities,
    ChannelEvent,
    DeliveryAction,
    DeliveryPlan,
    ExternalAttachmentDescriptor,
    OutboundMessage,
)
from .base import ActionIssueHook, ChannelEventSink, ContextFetchResult

WECOM_WS_URL = "wss://openws.work.weixin.qq.com"
WECOM_TEXT_LIMIT = 4_000
WECOM_PING_INTERVAL_SECONDS = 30.0
WECOM_ACK_TIMEOUT_SECONDS = 15.0
WECOM_MAX_ATTACHMENT_BYTES = 16 * 1024 * 1024

_LOGGER = logging.getLogger(__name__)
_LEADING_MENTION_RE = re.compile(r"^(?:@\S+\s+)+")
_REQUEST_REJECTED_CODE = "wecom_request_rejected"
_RATE_LIMITED_CODE = "wecom_rate_limited"
_OUTCOME_UNKNOWN_CODE = "wecom_outcome_unknown"


class WeComSocketConnection(Protocol):
    async def recv(self) -> str | bytes: ...

    async def send(self, message: str | bytes) -> None: ...

    async def close(self) -> None: ...


class WeComSocketConnector(Protocol):
    def __call__(self, url: str) -> AbstractAsyncContextManager[WeComSocketConnection]: ...


def _default_ws_connector(url: str) -> AbstractAsyncContextManager[WeComSocketConnection]:
    return websockets.connect(url)


class _BytesAttachmentStream:
    def __init__(self, data: bytes) -> None:
        self.size = len(data)
        self._data = data
        self._offset = 0
        self._closed = False

    async def read(self, max_bytes: int) -> bytes:
        if max_bytes <= 0:
            raise ValueError("Attachment read size must be positive")
        if self._closed or self._offset >= len(self._data):
            return b""
        end = min(len(self._data), self._offset + max_bytes)
        chunk = self._data[self._offset : end]
        self._offset = end
        return chunk

    async def aclose(self) -> None:
        self._closed = True


@dataclass(frozen=True, slots=True)
class _WeComMediaRef:
    url: str
    aeskey: str | None


@dataclass(frozen=True, slots=True)
class _WeComPendingReply:
    req_id: str
    stream_id: str | None = None


class WeComCredentialValidator:
    """Validate WeCom AI Bot bot_id + secret via WebSocket subscribe handshake."""

    def __init__(
        self,
        *,
        ws_url: str = WECOM_WS_URL,
        ws_connector: WeComSocketConnector | None = None,
    ) -> None:
        self._ws_url = ws_url
        self._ws_connector = ws_connector or _default_ws_connector

    async def validate_wecom(
        self,
        bot_id: str,
        secret: str,
    ) -> ValidatedBotIdentity:
        clean_id = bot_id.strip()
        clean_secret = secret.strip()
        if not clean_id or not clean_secret:
            raise ChannelCredentialsInvalidError("WeCom bot_id and secret are required")
        req_id = f"sub_{uuid4().hex[:16]}"
        subscribe_frame = {
            "cmd": "aibot_subscribe",
            "headers": {"req_id": req_id},
            "body": {"bot_id": clean_id, "secret": clean_secret},
        }
        try:
            async with asyncio.timeout(15.0):
                async with self._ws_connector(self._ws_url) as ws:
                    await ws.send(json.dumps(subscribe_frame))
                    raw = await ws.recv()
        except asyncio.CancelledError:
            raise
        except (TimeoutError, OSError, ValueError, websockets.WebSocketException) as exc:
            raise ChannelCredentialsUnverifiedError(
                "WeCom AI Bot credentials could not be verified"
            ) from exc

        frame = _parse_frame(raw)
        if frame is None:
            raise ChannelCredentialsUnverifiedError("WeCom handshake returned invalid JSON")
        errcode = frame.get("errcode")
        if isinstance(errcode, int) and errcode != 0:
            raise ChannelCredentialsInvalidError(
                str(frame.get("errmsg") or "WeCom credentials were rejected")
            )
        return ValidatedBotIdentity(
            identity_id=clean_id,
            bot_user_id=clean_id,
            display_name=clean_id,
            avatar_url=None,
        )


class WeComAdapter:
    """Pure-async WeCom AI Bot WebSocket adapter."""

    platform: Literal["wecom"] = "wecom"
    capabilities = ChannelCapabilities(history_backfill=False, file_delivery=False)

    def __init__(
        self,
        *,
        bot_id: str,
        secret: str,
        binding_generation: UUID,
        runtime_generation: UUID,
        ws_url: str = WECOM_WS_URL,
        ws_connector: WeComSocketConnector | None = None,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self._bot_id = bot_id
        self._secret = secret
        self.binding_generation = binding_generation
        self.runtime_generation = runtime_generation
        self._ws_url = ws_url
        self._ws_connector = ws_connector or _default_ws_connector
        self._http_client = http_client

        self._sink: ChannelEventSink | None = None
        self._ws: WeComSocketConnection | None = None
        self._runner_task: asyncio.Task[None] | None = None
        self._stop_task: asyncio.Task[None] | None = None
        self._stop_requested = False
        self._lifecycle_lock = asyncio.Lock()
        self._send_lock = asyncio.Lock()

        self._pending_acks: dict[str, asyncio.Future[dict[str, Any]]] = {}
        self._reply_by_message: OrderedDict[tuple[str, str], _WeComPendingReply] = OrderedDict()
        self._latest_reply_by_chat: OrderedDict[str, tuple[str, str]] = OrderedDict()
        self._media_refs: OrderedDict[tuple[str, str], _WeComMediaRef] = OrderedDict()

    async def start(self, sink: ChannelEventSink) -> None:
        async with self._lifecycle_lock:
            if self._stop_task is not None:
                raise RuntimeError("WeCom adapter is stopping")
            self._sink = sink
            self._stop_requested = False
            ready = asyncio.Event()
            self._runner_task = asyncio.create_task(
                self._run_socket_with_ready(sink, ready)
            )
        ready_task = asyncio.create_task(ready.wait())
        try:
            done, _ = await asyncio.wait(
                (self._runner_task, ready_task),
                return_when=asyncio.FIRST_COMPLETED,
                timeout=30.0,
            )
            if not done:
                ready_task.cancel()
                await asyncio.gather(ready_task, return_exceptions=True)
                await await_future_cancellation_safe(asyncio.create_task(self.stop()))
                raise RuntimeError("WeCom WebSocket did not become ready before timeout")
            if self._runner_task in done:
                ready_task.cancel()
                await asyncio.gather(ready_task, return_exceptions=True)
                await self._runner_task
                raise RuntimeError("WeCom WebSocket closed before becoming ready")
            await ready_task
        except asyncio.CancelledError:
            ready_task.cancel()
            await asyncio.gather(ready_task, return_exceptions=True)
            await await_future_uninterruptible(asyncio.create_task(self.stop()))
            raise

    async def wait_closed(self) -> None:
        task = self._runner_task
        if task is None:
            return
        try:
            await task
        except asyncio.CancelledError:
            raise
        except Exception:
            raise RuntimeError("WeCom WebSocket connection closed unexpectedly") from None

    async def stop(self) -> None:
        async with self._lifecycle_lock:
            if self._stop_task is None:
                self._stop_task = asyncio.create_task(self._stop_once())
            task = self._stop_task
        await await_future_cancellation_safe(task)

    async def _stop_once(self) -> None:
        self._stop_requested = True
        self._sink = None
        for fut in list(self._pending_acks.values()):
            if not fut.done():
                fut.cancel()
        self._pending_acks.clear()
        ws = self._ws
        if ws is not None:
            try:
                await ws.close()
            except Exception:
                pass
        if self._runner_task is not None and self._runner_task is not asyncio.current_task():
            self._runner_task.cancel()
            await asyncio.gather(self._runner_task, return_exceptions=True)

    async def _run_socket_with_ready(
        self,
        sink: ChannelEventSink,
        ready: asyncio.Event,
    ) -> None:
        async with self._ws_connector(self._ws_url) as ws:
            self._ws = ws
            sub_req_id = f"sub_{uuid4().hex[:16]}"
            await ws.send(
                json.dumps(
                    {
                        "cmd": "aibot_subscribe",
                        "headers": {"req_id": sub_req_id},
                        "body": {"bot_id": self._bot_id, "secret": self._secret},
                    }
                )
            )
            sub_raw = await asyncio.wait_for(ws.recv(), timeout=15.0)
            sub_frame = _parse_frame(sub_raw)
            if sub_frame is None or sub_frame.get("errcode", 0) != 0:
                raise RuntimeError("WeCom subscribe failed")
            ready.set()
            ping_task = asyncio.create_task(self._ping_loop(ws))
            try:
                while not self._stop_requested:
                    raw = await ws.recv()
                    frame = _parse_frame(raw)
                    if frame is None:
                        continue
                    cmd = frame.get("cmd")
                    if not isinstance(cmd, str):
                        self._resolve_ack(frame)
                        continue
                    if cmd == "aibot_msg_callback":
                        event = self._handle_msg_callback(frame)
                        if event is not None:
                            await sink(event)
            finally:
                ping_task.cancel()
                await asyncio.gather(ping_task, return_exceptions=True)
                self._ws = None

    async def _ping_loop(self, ws: WeComSocketConnection) -> None:
        while not self._stop_requested:
            await asyncio.sleep(WECOM_PING_INTERVAL_SECONDS)
            if self._stop_requested:
                return
            try:
                async with self._send_lock:
                    await ws.send(
                        json.dumps(
                            {
                                "cmd": "ping",
                                "headers": {"req_id": f"ping_{uuid4().hex[:12]}"},
                            }
                        )
                    )
            except asyncio.CancelledError:
                raise
            except Exception:
                return

    def _resolve_ack(self, frame: Mapping[str, Any]) -> None:
        headers = frame.get("headers")
        if not isinstance(headers, Mapping):
            return
        req_id = headers.get("req_id")
        if not isinstance(req_id, str):
            return
        fut = self._pending_acks.pop(req_id, None)
        if fut is not None and not fut.done():
            fut.set_result(dict(frame))

    def _handle_msg_callback(self, frame: Mapping[str, Any]) -> ChannelEvent | None:
        headers = frame.get("headers")
        body = frame.get("body")
        if not isinstance(headers, Mapping) or not isinstance(body, Mapping):
            return None
        req_id = headers.get("req_id")
        msgid = body.get("msgid")
        sender = body.get("from")
        if not isinstance(req_id, str) or not req_id or not isinstance(msgid, str) or not msgid:
            return None
        sender_id = sender.get("userid") if isinstance(sender, Mapping) else None
        if not isinstance(sender_id, str) or not sender_id:
            return None
        chattype = body.get("chattype")
        conversation_kind: Literal["dm", "group"] = "dm" if chattype == "single" else "group"
        raw_chat_id = body.get("chatid")
        chat_id = (
            raw_chat_id
            if isinstance(raw_chat_id, str) and raw_chat_id
            else sender_id
        )

        text_parts: list[str] = []
        attachments: list[ExternalAttachmentDescriptor] = []
        msgtype = body.get("msgtype")

        if msgtype == "text":
            text_obj = body.get("text")
            if isinstance(text_obj, Mapping) and isinstance(text_obj.get("content"), str):
                text_parts.append(text_obj["content"])
        elif msgtype == "voice":
            voice_obj = body.get("voice")
            if isinstance(voice_obj, Mapping) and isinstance(voice_obj.get("content"), str):
                text_parts.append(voice_obj["content"])
        elif msgtype == "image":
            self._collect_media_item(body.get("image"), msgid=msgid, kind="image", out=attachments)
        elif msgtype == "file":
            self._collect_media_item(body.get("file"), msgid=msgid, kind="file", out=attachments)
        elif msgtype == "mixed":
            mixed = body.get("mixed")
            items = mixed.get("msg_item") if isinstance(mixed, Mapping) else None
            if isinstance(items, list):
                for item in items:
                    if not isinstance(item, Mapping):
                        continue
                    sub_type = item.get("msgtype")
                    if sub_type == "text":
                        sub_text = item.get("text")
                        if isinstance(sub_text, Mapping) and isinstance(sub_text.get("content"), str):
                            text_parts.append(sub_text["content"])
                    elif sub_type == "image":
                        self._collect_media_item(item.get("image"), msgid=msgid, kind="image", out=attachments)
                    elif sub_type == "file":
                        self._collect_media_item(item.get("file"), msgid=msgid, kind="file", out=attachments)

        text = "\n".join(part for part in text_parts if part).strip()
        if conversation_kind == "group":
            text = _LEADING_MENTION_RE.sub("", text).strip()

        reply_key = (chat_id, msgid)
        self._reply_by_message[reply_key] = _WeComPendingReply(req_id=req_id)
        self._reply_by_message.move_to_end(reply_key)
        while len(self._reply_by_message) > 512:
            self._reply_by_message.popitem(last=False)
        self._latest_reply_by_chat[chat_id] = reply_key
        self._latest_reply_by_chat.move_to_end(chat_id)
        while len(self._latest_reply_by_chat) > 512:
            self._latest_reply_by_chat.popitem(last=False)

        return ChannelEvent(
            platform="wecom",
            binding_generation=self.binding_generation,
            runtime_generation=self.runtime_generation,
            source_message_id=msgid,
            chat_id=chat_id,
            conversation_kind=conversation_kind,
            sender_id=sender_id,
            sender_display_name=sender_id,
            sender_kind="human",
            explicitly_mentions_bot=True,
            text=text,
            attachments=tuple(attachments),
            conversation_label=chat_id if conversation_kind == "dm" else f"企微群:{chat_id}",
        )

    def _collect_media_item(
        self,
        item: object,
        *,
        msgid: str,
        kind: Literal["image", "file"],
        out: list[ExternalAttachmentDescriptor],
    ) -> None:
        if not isinstance(item, Mapping):
            return
        url = item.get("url")
        if not isinstance(url, str) or not url.startswith("https://"):
            return
        aeskey = item.get("aeskey")
        source_id = hashlib.sha256(url.encode()).hexdigest()[:24]
        filename = item.get("filename")
        if not isinstance(filename, str) or not filename:
            filename = f"{kind}_{len(out)}.bin"
        self._media_refs[(msgid, source_id)] = _WeComMediaRef(
            url=url,
            aeskey=aeskey if isinstance(aeskey, str) and aeskey else None,
        )
        self._media_refs.move_to_end((msgid, source_id))
        while len(self._media_refs) > 1000:
            self._media_refs.popitem(last=False)
        out.append(
            ExternalAttachmentDescriptor(
                source_id=source_id,
                filename=filename,
                content_type="image/png" if kind == "image" else None,
                size=None,
                source_message_id=msgid,
            )
        )

    async def open_authenticated_attachment(
        self,
        event: ChannelEvent,
        attachment: ExternalAttachmentDescriptor,
    ) -> AuthenticatedAttachmentStream:
        if (
            event.platform != self.platform
            or event.binding_generation != self.binding_generation
            or event.runtime_generation != self.runtime_generation
            or attachment not in event.attachments
        ):
            raise ValueError("WeCom attachment event is not current")
        ref = self._media_refs.get((attachment.source_message_id or event.source_message_id, attachment.source_id))
        if ref is None:
            raise ValueError("WeCom attachment reference is no longer available")
        client = self._http_client or get_shared_http_client()
        resp = await client.get(ref.url, follow_redirects=False, timeout=30.0)
        if not 200 <= resp.status_code < 300:
            raise ValueError(f"WeCom media download failed ({resp.status_code})")
        raw = resp.content
        if len(raw) > WECOM_MAX_ATTACHMENT_BYTES:
            raise ValueError("WeCom media exceeds 16 MiB limit")
        if ref.aeskey:
            raw = _decrypt_wecom_media(raw, ref.aeskey)
        return _BytesAttachmentStream(raw)

    async def add_reaction(self, *, chat_id: str, message_id: str, emoji: str) -> None:
        del emoji
        ws = self._ws
        if ws is None:
            return
        key = (chat_id, message_id)
        pending = self._reply_by_message.get(key)
        if pending is None:
            return
        stream_id = pending.stream_id or f"oo_{uuid4().hex[:16]}"
        self._reply_by_message[key] = _WeComPendingReply(req_id=pending.req_id, stream_id=stream_id)
        try:
            await self._send_and_await_ack(
                {
                    "cmd": "aibot_respond_msg",
                    "headers": {"req_id": pending.req_id},
                    "body": {
                        "msgtype": "stream",
                        "stream": {"id": stream_id, "content": "正在思考…", "finish": False},
                    },
                }
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            _LOGGER.debug("WeCom thinking indicator skipped (%s): %s", chat_id, exc)

    async def remove_reaction(self, *, chat_id: str, message_id: str, emoji: str) -> None:
        del chat_id, message_id, emoji
        return None

    async def fetch_recent_context(
        self,
        *,
        chat_id: str,
        before_message_id: str,
        limit: Literal[100],
    ) -> ContextFetchResult:
        del chat_id, before_message_id, limit
        return ContextFetchResult(status="unsupported")

    def plan_delivery(self, message: OutboundMessage) -> DeliveryPlan:
        if message.channel != "wecom":
            raise ValueError("WeCom planning requires a WeCom outbound message")
        if message.media:
            raise ValueError("WeCom adapter currently supports text/markdown delivery only")
        chunks = split_text_actions(
            message.content,
            max_chars=WECOM_TEXT_LIMIT,
            max_actions=MAX_DELIVERY_ACTIONS,
        )
        return DeliveryPlan(
            actions=tuple(
                DeliveryAction(
                    kind="text_message",
                    visible=True,
                    content=chunk,
                    chat_id=message.chat_id,
                    idempotency_key=wecom_action_key(message.delivery_key, index),
                )
                for index, chunk in enumerate(chunks)
            )
        )

    async def execute_action(
        self,
        action: DeliveryAction,
        *,
        on_issued: ActionIssueHook,
    ) -> ActionResult:
        if action.chat_id is None or not action.content:
            return ActionResult(
                status="failed",
                error_code="wecom_action_invalid",
                error_message="WeCom action is incomplete.",
            )
        if self._ws is None:
            return ActionResult(
                status="failed",
                error_code=_REQUEST_REJECTED_CODE,
                error_message="WeCom WebSocket is disconnected.",
            )
        pending_reply = self._pop_reply_for_chat(action.chat_id)
        if pending_reply is not None:
            stream_id = pending_reply.stream_id or f"oo_{uuid4().hex[:16]}"
            frame: dict[str, Any] = {
                "cmd": "aibot_respond_msg",
                "headers": {"req_id": pending_reply.req_id},
                "body": {
                    "msgtype": "stream",
                    "stream": {"id": stream_id, "content": action.content, "finish": True},
                },
            }
        else:
            req_id = f"send_{uuid4().hex[:16]}"
            frame = {
                "cmd": "aibot_send_msg",
                "headers": {"req_id": req_id},
                "body": {
                    "chatid": action.chat_id,
                    "msgtype": "markdown",
                    "markdown": {"content": action.content},
                },
            }

        issue_error: Exception | None = None
        try:
            try:
                await on_issued()
            except Exception as exc:
                issue_error = exc
                raise
            ack = await self._send_and_await_ack(frame)
        except asyncio.CancelledError:
            raise
        except Exception:
            if issue_error is not None:
                raise issue_error
            return ActionResult(
                status="unknown",
                error_code=_OUTCOME_UNKNOWN_CODE,
                error_message="WeCom send outcome is unknown.",
            )

        errcode = ack.get("errcode", 0)
        if errcode == 0:
            return ActionResult(
                status="sent",
                platform_message_id=str(frame["headers"]["req_id"]),
            )
        if errcode in {45009, 45033}:
            return ActionResult(
                status="failed",
                error_code=_RATE_LIMITED_CODE,
                error_message=str(ack.get("errmsg") or "WeCom rate limited"),
            )
        return ActionResult(
            status="failed",
            error_code=_REQUEST_REJECTED_CODE,
            error_message=str(ack.get("errmsg") or f"WeCom rejected message ({errcode})"),
        )

    def _pop_reply_for_chat(self, chat_id: str) -> _WeComPendingReply | None:
        key = self._latest_reply_by_chat.pop(chat_id, None)
        if key is None:
            return None
        return self._reply_by_message.pop(key, None)

    async def _send_and_await_ack(self, frame: dict[str, Any]) -> dict[str, Any]:
        ws = self._ws
        if ws is None:
            raise RuntimeError("WeCom WebSocket is disconnected")
        req_id = str(frame["headers"]["req_id"])
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[dict[str, Any]] = loop.create_future()
        self._pending_acks[req_id] = fut
        try:
            async with self._send_lock:
                await ws.send(json.dumps(frame))
            return await asyncio.wait_for(fut, timeout=WECOM_ACK_TIMEOUT_SECONDS)
        finally:
            self._pending_acks.pop(req_id, None)


def wecom_action_key(delivery_key: str, action_index: int) -> str:
    material = f"wecom\0{delivery_key}\0{action_index}".encode()
    return hashlib.sha256(material).hexdigest()[:32]


def _parse_frame(raw: str | bytes) -> dict[str, Any] | None:
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8", errors="replace")
    try:
        parsed = json.loads(raw)
    except ValueError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _decrypt_wecom_media(ciphertext: bytes, aeskey_b64: str) -> bytes:
    padded = aeskey_b64.strip()
    padded += "=" * (-len(padded) % 4)
    key = base64.b64decode(padded)
    if len(key) not in {16, 24, 32}:
        raise ValueError("Invalid WeCom AES key length")
    iv = key[:16]
    cipher = Cipher(algorithms.AES(key), modes.CBC(iv))
    decryptor = cipher.decryptor()
    plain_padded = decryptor.update(ciphertext) + decryptor.finalize()
    unpadder = crypto_padding.PKCS7(128).unpadder()
    return unpadder.update(plain_padded) + unpadder.finalize()
