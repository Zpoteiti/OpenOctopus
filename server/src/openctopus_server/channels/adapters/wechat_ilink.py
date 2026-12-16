"""Personal WeChat (ClawBot / iLink) pure-async HTTP long-polling adapter."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import secrets
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Any, Literal
from uuid import UUID, uuid4

import httpx
from cryptography.hazmat.primitives import padding as crypto_padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from openctopus_server.channels.attachments import AuthenticatedAttachmentStream
from openctopus_server.http_client import get_shared_http_client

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

ILINK_BASE_URL = "https://ilinkai.weixin.qq.com"
ILINK_CDN_BASE_URL = "https://novac2c.cdn.weixin.qq.com/c2c"
ILINK_BOT_TYPE = "3"
WECHAT_TEXT_LIMIT = 2_000
WECHAT_MAX_MEDIA_BYTES = 8 * 1024 * 1024
ILINK_AUTH_EXPIRED_ERRCODES = frozenset({-14, 401, 403})

_REQUEST_REJECTED_CODE = "wechat_request_rejected"
_RATE_LIMITED_CODE = "wechat_rate_limited"
_OUTCOME_UNKNOWN_CODE = "wechat_outcome_unknown"


class ILinkAuthExpiredError(RuntimeError):
    """iLink bot_token is invalid, expired, or revoked."""


class ILinkRequestError(RuntimeError):
    """Non-auth HTTP/protocol failure communicating with iLink."""


@dataclass(frozen=True, slots=True)
class ILinkQRCode:
    qrcode: str
    qrcode_img_content: str


@dataclass(frozen=True, slots=True)
class ILinkQRStatus:
    status: Literal["wait", "scaned", "confirmed", "expired"]
    bot_token: str | None = None
    ilink_bot_id: str | None = None
    ilink_user_id: str | None = None
    base_url: str | None = None


@dataclass(frozen=True, slots=True)
class ILinkMediaItem:
    filename: str
    encrypt_query_param: str
    aes_key: str | None
    content_type: str | None = None


@dataclass(frozen=True, slots=True)
class ILinkInboundMessage:
    message_id: str
    from_user_id: str
    to_user_id: str | None
    context_token: str | None
    text: str
    media_items: tuple[ILinkMediaItem, ...] = ()
    message_type: int = 1


@dataclass(frozen=True, slots=True)
class ILinkUpdatesResult:
    messages: tuple[ILinkInboundMessage, ...]
    get_updates_buf: str
    longpolling_timeout_ms: int | None = None


def _wechat_uin_header() -> str:
    raw = str(secrets.randbits(32)).encode("ascii")
    return base64.b64encode(raw).decode("ascii")


def _ilink_headers(bot_token: str | None = None) -> dict[str, str]:
    headers: dict[str, str] = {
        "Content-Type": "application/json",
        "X-WECHAT-UIN": _wechat_uin_header(),
    }
    if bot_token is not None:
        headers["AuthorizationType"] = "ilink_bot_token"
        headers["Authorization"] = f"Bearer {bot_token}"
    return headers


class ILinkClient:
    """Pure-async client for WeChat ClawBot iLink endpoints."""

    def __init__(
        self,
        *,
        base_url: str = ILINK_BASE_URL,
        cdn_base_url: str = ILINK_CDN_BASE_URL,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self._default_base_url = base_url.rstrip("/")
        self._cdn_base_url = cdn_base_url.rstrip("/")
        self._http_client = http_client

    def _http(self) -> httpx.AsyncClient:
        return self._http_client or get_shared_http_client()

    def _base(self, base_url: str | None) -> str:
        return (base_url or self._default_base_url).rstrip("/")

    async def get_bot_qrcode(self, *, base_url: str | None = None) -> ILinkQRCode:
        resp = await self._http().get(
            f"{self._base(base_url)}/ilink/bot/get_bot_qrcode",
            params={"bot_type": ILINK_BOT_TYPE},
            headers=_ilink_headers(),
            timeout=15.0,
        )
        if not 200 <= resp.status_code < 300:
            raise ILinkRequestError(f"get_bot_qrcode failed ({resp.status_code})")
        data = resp.json()
        qrcode = data.get("qrcode") if isinstance(data, Mapping) else None
        img = data.get("qrcode_img_content") if isinstance(data, Mapping) else None
        if not isinstance(qrcode, str) or not qrcode or not isinstance(img, str) or not img:
            raise ILinkRequestError("get_bot_qrcode returned invalid payload")
        return ILinkQRCode(qrcode=qrcode, qrcode_img_content=img)

    async def get_qrcode_status(
        self,
        qrcode: str,
        *,
        base_url: str | None = None,
    ) -> ILinkQRStatus:
        resp = await self._http().get(
            f"{self._base(base_url)}/ilink/bot/get_qrcode_status",
            params={"qrcode": qrcode},
            headers={**_ilink_headers(), "iLink-App-ClientVersion": "1"},
            timeout=40.0,
        )
        if not 200 <= resp.status_code < 300:
            raise ILinkRequestError(f"get_qrcode_status failed ({resp.status_code})")
        data = resp.json()
        if not isinstance(data, Mapping):
            raise ILinkRequestError("get_qrcode_status returned invalid JSON")
        raw_status = str(data.get("status") or "wait")
        status: Literal["wait", "scaned", "confirmed", "expired"]
        if raw_status in {"wait", "scaned", "confirmed", "expired"}:
            status = raw_status  # type: ignore[assignment]
        else:
            status = "wait"
        return ILinkQRStatus(
            status=status,
            bot_token=_opt_str(data.get("bot_token")),
            ilink_bot_id=_opt_str(data.get("ilink_bot_id")),
            ilink_user_id=_opt_str(data.get("ilink_user_id")),
            base_url=_opt_str(data.get("baseurl")),
        )

    async def get_updates(
        self,
        *,
        bot_token: str,
        get_updates_buf: str,
        base_url: str | None = None,
    ) -> ILinkUpdatesResult:
        resp = await self._http().post(
            f"{self._base(base_url)}/ilink/bot/getupdates",
            headers=_ilink_headers(bot_token),
            json={"get_updates_buf": get_updates_buf, "base_info": {"channel_version": "1.0.0"}},
            timeout=httpx.Timeout(45.0, connect=10.0),
        )
        if resp.status_code in {401, 403}:
            raise ILinkAuthExpiredError(f"WeChat iLink unauthorized ({resp.status_code})")
        if not 200 <= resp.status_code < 300:
            raise ILinkRequestError(f"getupdates failed ({resp.status_code})")
        data = resp.json()
        if not isinstance(data, Mapping):
            raise ILinkRequestError("getupdates returned invalid JSON")
        errcode = data.get("errcode")
        if errcode is None:
            errcode = data.get("ret")
        if isinstance(errcode, int) and errcode != 0:
            if errcode in ILINK_AUTH_EXPIRED_ERRCODES:
                raise ILinkAuthExpiredError(
                    str(data.get("errmsg") or f"WeChat iLink session expired ({errcode})")
                )
            raise ILinkRequestError(str(data.get("errmsg") or f"getupdates error ({errcode})"))
        next_buf = _opt_str(data.get("get_updates_buf"))
        raw_msgs = data.get("msgs")
        parsed: list[ILinkInboundMessage] = []
        if isinstance(raw_msgs, list):
            for item in raw_msgs:
                if isinstance(item, Mapping):
                    msg = _parse_inbound_message(item)
                    if msg is not None:
                        parsed.append(msg)
        poll_ms = data.get("longpolling_timeout_ms")
        return ILinkUpdatesResult(
            messages=tuple(parsed),
            get_updates_buf=next_buf if next_buf is not None else get_updates_buf,
            longpolling_timeout_ms=poll_ms if isinstance(poll_ms, int) else None,
        )

    async def send_message(
        self,
        *,
        bot_token: str,
        to_user_id: str,
        context_token: str,
        text: str,
        client_id: str | None = None,
        base_url: str | None = None,
    ) -> str | None:
        msg_client_id = client_id or f"oo-{uuid4().hex[:16]}"
        payload = {
            "msg": {
                "from_user_id": "",
                "to_user_id": to_user_id,
                "client_id": msg_client_id,
                "message_type": 2,
                "message_state": 2,
                "context_token": context_token,
                "item_list": [
                    {
                        "type": 1,
                        "text_item": {"text": text},
                    }
                ],
            },
            "base_info": {"channel_version": "1.0.0"},
        }
        resp = await self._http().post(
            f"{self._base(base_url)}/ilink/bot/sendmessage",
            headers=_ilink_headers(bot_token),
            json=payload,
            timeout=20.0,
        )
        if resp.status_code in {401, 403}:
            raise ILinkAuthExpiredError(f"WeChat iLink unauthorized ({resp.status_code})")
        if not 200 <= resp.status_code < 300:
            raise ILinkRequestError(f"sendmessage failed ({resp.status_code})")
        data = resp.json() if resp.content else {}
        if isinstance(data, Mapping):
            errcode = data.get("errcode")
            if errcode is None:
                errcode = data.get("ret")
            if isinstance(errcode, int) and errcode != 0:
                if errcode in ILINK_AUTH_EXPIRED_ERRCODES:
                    raise ILinkAuthExpiredError(
                        str(data.get("errmsg") or f"WeChat iLink expired ({errcode})")
                    )
                raise ILinkRequestError(str(data.get("errmsg") or f"sendmessage error ({errcode})"))
            return _opt_str(data.get("message_id")) or msg_client_id
        return msg_client_id

    async def send_typing(
        self,
        *,
        bot_token: str,
        ilink_user_id: str,
        typing_ticket: str,
        status: int = 1,
        base_url: str | None = None,
    ) -> None:
        await self._http().post(
            f"{self._base(base_url)}/ilink/bot/sendtyping",
            headers=_ilink_headers(bot_token),
            json={
                "ilink_user_id": ilink_user_id,
                "typing_ticket": typing_ticket,
                "status": status,
                "base_info": {"channel_version": "1.0.0"},
            },
            timeout=5.0,
        )

    async def download_cdn_media(
        self,
        *,
        encrypt_query_param: str,
        aes_key: str | None = None,
    ) -> bytes:
        resp = await self._http().get(
            f"{self._cdn_base_url}/download",
            params={"encrypted_query_param": encrypt_query_param},
            timeout=30.0,
            follow_redirects=False,
        )
        if not 200 <= resp.status_code < 300:
            raise ILinkRequestError(f"WeChat CDN download failed ({resp.status_code})")
        raw = resp.content
        if len(raw) > WECHAT_MAX_MEDIA_BYTES:
            raise ILinkRequestError("WeChat CDN media exceeds 8 MiB limit")
        if aes_key:
            raw = decrypt_ilink_media(raw, aes_key)
        return raw


class PersonalWeChatAdapter:
    """ChannelAdapter view for delivering outbound replies to a single user's iLink connection."""

    platform: Literal["wechat"] = "wechat"
    capabilities = ChannelCapabilities(history_backfill=False, file_delivery=False)

    def __init__(
        self,
        *,
        client: ILinkClient,
        bot_token: str,
        base_url: str,
        binding_generation: UUID,
        context_token_provider: Callable[[str], Awaitable[str | None]],
    ) -> None:
        self._client = client
        self._bot_token = bot_token
        self._base_url = base_url
        self.binding_generation = binding_generation
        self._context_token_provider = context_token_provider

    async def start(self, sink: ChannelEventSink) -> None:
        del sink

    async def wait_closed(self) -> None:
        return None

    async def stop(self) -> None:
        return None

    async def open_authenticated_attachment(
        self,
        event: ChannelEvent,
        attachment: ExternalAttachmentDescriptor,
    ) -> AuthenticatedAttachmentStream:
        del event, attachment
        raise ValueError("Personal WeChat attachments are resolved eagerly on ingress")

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
        if message.channel != "wechat":
            raise ValueError("WeChat planning requires a WeChat outbound message")
        if message.media:
            raise ValueError("Personal WeChat currently supports text delivery only")
        chunks = split_text_actions(
            message.content,
            max_chars=WECHAT_TEXT_LIMIT,
            max_actions=MAX_DELIVERY_ACTIONS,
        )
        return DeliveryPlan(
            actions=tuple(
                DeliveryAction(
                    kind="text_message",
                    visible=True,
                    content=chunk,
                    chat_id=message.chat_id,
                    idempotency_key=wechat_action_key(message.delivery_key, index),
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
                error_code="wechat_action_invalid",
                error_message="WeChat delivery action is incomplete.",
            )
        context_token = await self._context_token_provider(action.chat_id)
        if not context_token:
            return ActionResult(
                status="failed",
                error_code=_REQUEST_REJECTED_CODE,
                error_message="WeChat context_token is missing; user must send a message first.",
            )
        issue_error: Exception | None = None
        try:
            try:
                await on_issued()
            except Exception as exc:
                issue_error = exc
                raise
            msg_id = await self._client.send_message(
                bot_token=self._bot_token,
                to_user_id=action.chat_id,
                context_token=context_token,
                text=action.content,
                client_id=action.idempotency_key,
                base_url=self._base_url,
            )
            return ActionResult(status="sent", platform_message_id=msg_id)
        except asyncio.CancelledError:
            raise
        except ILinkAuthExpiredError as exc:
            return ActionResult(
                status="failed",
                error_code=_REQUEST_REJECTED_CODE,
                error_message=str(exc),
            )
        except ILinkRequestError as exc:
            return ActionResult(
                status="failed",
                error_code=_REQUEST_REJECTED_CODE,
                error_message=str(exc),
            )
        except Exception:
            if issue_error is not None:
                raise issue_error
            return ActionResult(
                status="unknown",
                error_code=_OUTCOME_UNKNOWN_CODE,
                error_message="WeChat send outcome is unknown.",
            )


def wechat_action_key(delivery_key: str, action_index: int) -> str:
    material = f"wechat\0{delivery_key}\0{action_index}".encode()
    return hashlib.sha256(material).hexdigest()[:32]


def decrypt_ilink_media(ciphertext: bytes, aes_key: str) -> bytes:
    clean = aes_key.strip()
    if len(clean) == 32 and all(ch in "0123456789abcdefABCDEF" for ch in clean):
        key = bytes.fromhex(clean)
    else:
        padded = clean + "=" * (-len(clean) % 4)
        decoded = base64.b64decode(padded)
        if len(decoded) == 16:
            key = decoded
        elif len(decoded) == 32 and decoded.decode("ascii", errors="ignore").isalnum():
            key = bytes.fromhex(decoded.decode("ascii"))
        else:
            raise ValueError("Invalid iLink AES key format")
    cipher = Cipher(algorithms.AES(key), modes.ECB())
    decryptor = cipher.decryptor()
    plain_padded = decryptor.update(ciphertext) + decryptor.finalize()
    unpadder = crypto_padding.PKCS7(128).unpadder()
    return unpadder.update(plain_padded) + unpadder.finalize()


def _parse_inbound_message(raw: Mapping[str, Any]) -> ILinkInboundMessage | None:
    msg_type = raw.get("message_type")
    if isinstance(msg_type, int) and msg_type != 1:
        return None
    from_user_id = _opt_str(raw.get("from_user_id"))
    if not from_user_id:
        return None
    message_id = (
        _opt_str(raw.get("message_id"))
        or _opt_str(raw.get("seq"))
        or _opt_str(raw.get("client_id"))
    )
    if not message_id:
        raw_seq = raw.get("seq")
        message_id = str(raw_seq) if isinstance(raw_seq, int) else None
    if not message_id:
        return None

    texts: list[str] = []
    media_items: list[ILinkMediaItem] = []
    items = raw.get("item_list")
    if isinstance(items, list):
        for item in items:
            if not isinstance(item, Mapping):
                continue
            item_type = item.get("type")
            if item_type == 1:
                text_item = item.get("text_item")
                if isinstance(text_item, Mapping) and isinstance(text_item.get("text"), str):
                    texts.append(text_item["text"])
            elif item_type == 3:
                voice_item = item.get("voice_item")
                if isinstance(voice_item, Mapping) and isinstance(voice_item.get("text"), str):
                    texts.append(voice_item["text"])
            elif item_type == 2:
                img = item.get("image_item")
                media = img.get("media") if isinstance(img, Mapping) else None
                enc = _opt_str(media.get("encrypt_query_param")) if isinstance(media, Mapping) else None
                key = (
                    (_opt_str(img.get("aeskey")) if isinstance(img, Mapping) else None)
                    or (_opt_str(media.get("aes_key")) if isinstance(media, Mapping) else None)
                )
                if enc:
                    media_items.append(
                        ILinkMediaItem(
                            filename=f"wechat_image_{len(media_items)}.jpg",
                            encrypt_query_param=enc,
                            aes_key=key,
                            content_type="image/jpeg",
                        )
                    )
            elif item_type == 4:
                file_obj = item.get("file_item")
                media = file_obj.get("media") if isinstance(file_obj, Mapping) else None
                enc = _opt_str(media.get("encrypt_query_param")) if isinstance(media, Mapping) else None
                key = _opt_str(media.get("aes_key")) if isinstance(media, Mapping) else None
                fname = (
                    (_opt_str(file_obj.get("file_name")) if isinstance(file_obj, Mapping) else None)
                    or f"wechat_file_{len(media_items)}.bin"
                )
                if enc:
                    media_items.append(
                        ILinkMediaItem(
                            filename=fname,
                            encrypt_query_param=enc,
                            aes_key=key,
                        )
                    )

    return ILinkInboundMessage(
        message_id=message_id,
        from_user_id=from_user_id,
        to_user_id=_opt_str(raw.get("to_user_id")),
        context_token=_opt_str(raw.get("context_token")),
        text="\n".join(part for part in texts if part).strip(),
        media_items=tuple(media_items),
        message_type=msg_type if isinstance(msg_type, int) else 1,
    )


def _opt_str(value: object) -> str | None:
    return value if isinstance(value, str) and value else None
