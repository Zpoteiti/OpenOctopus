"""Five stateless IM channel adapters (Phase 2).

Design iron laws:

- **Stateless inbound verification**: every adapter's ``verify_inbound`` is a
  PURE function (signature verification + payload normalization) — no network,
  no in-process state. Any replica can verify any channel's webhook.
- **Uniform event**: every platform normalizes into one ``ChannelInboundEvent``
  so ``ChannelIngressService`` is platform-agnostic.
- **Outbound via injectable transport**: ``send`` posts through a small
  transport seam (default: httpx); tests inject a recording transport — the
  provider APIs themselves need no mocks of OUR infrastructure.
- **Secrets stay encrypted**: callers pass the DECRYPTED credentials dict;
  adapters never log secrets.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, ClassVar, Protocol

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey


@dataclass(frozen=True)
class ChannelInboundEvent:
    """Normalized inbound message from any platform."""

    kind: str
    external_chat_id: str
    is_group: bool
    external_user_id: str
    display_name: str
    text: str
    mentioned_bot: bool = False
    platform_message_id: str = ""
    attachments: list[dict[str, Any]] = field(default_factory=list)
    callback_data: str | None = None
    callback_query_id: str | None = None
    raw: dict[str, Any] = field(default_factory=dict)


class SendTransport(Protocol):
    """Outbound HTTP seam: POST json -> status code."""

    async def post(
        self, url: str, *, json_body: dict[str, Any], headers: dict[str, str]
    ) -> int: ...


class HttpxSendTransport:
    """Default transport: real httpx POST."""

    def __init__(self, timeout: float = 10.0) -> None:
        self._timeout = timeout

    async def post(self, url: str, *, json_body: dict[str, Any], headers: dict[str, str]) -> int:
        import httpx

        async with httpx.AsyncClient(timeout=self._timeout) as client:
            response = await client.post(url, json=json_body, headers=headers)
            return response.status_code


class ChannelAdapter(ABC):
    """One IM platform: pure inbound verification + async outbound send."""

    kind: ClassVar[str]

    @abstractmethod
    def verify_inbound(
        self, credentials: dict[str, Any], headers: dict[str, str], body: bytes
    ) -> ChannelInboundEvent | None:
        """Verify signature + normalize; None = ignore (challenge/ping/other)."""

    def is_ping(self, body: bytes) -> bool:
        """True when the payload is a platform keepalive/ping (default False)."""
        return False

    @abstractmethod
    async def send(
        self,
        credentials: dict[str, Any],
        chat_id: str,
        text: str,
        *,
        transport: SendTransport | None = None,
        reply_to_message_id: str | None = None,
        reply_markup: dict[str, Any] | None = None,
    ) -> int:
        """Deliver an outbound message; returns the provider status code."""

    async def send_dm(
        self,
        credentials: dict[str, Any],
        external_user_id: str,
        text: str,
        *,
        transport: SendTransport | None = None,
    ) -> int | None:
        """Attempt a direct message to ``external_user_id``; None = unsupported."""
        return None

    @staticmethod
    def _hmac_sha256_hex(secret: str, data: bytes) -> str:
        return hmac.new(secret.encode("utf-8"), data, hashlib.sha256).hexdigest()


# ---------------------------------------------------------------------------
# Telegram
# ---------------------------------------------------------------------------


class TelegramAdapter(ChannelAdapter):
    """Telegram Bot API webhook.

    Inbound: optional shared-secret header check (``X-Telegram-Bot-Api-Secret-Token``),
    then Update normalization (message -> event; callback queries are ignored).
    Outbound: ``bot<token>/sendMessage``.
    """

    kind = "telegram"

    def verify_inbound(
        self, credentials: dict[str, Any], headers: dict[str, str], body: bytes
    ) -> ChannelInboundEvent | None:
        secret_token = str(credentials.get("secret_token") or "")
        if not secret_token:
            raise ValueError("telegram secret_token not configured")
        provided = headers.get("x-telegram-bot-api-secret-token", "")
        if not provided or not hmac.compare_digest(secret_token, provided):
            raise ValueError("telegram secret token mismatch")

        update = json.loads(body.decode("utf-8"))
        callback = update.get("callback_query")
        if isinstance(callback, dict):
            cb_data = str(callback.get("data") or "")
            cb_id = str(callback.get("id") or "")
            if not cb_data and not cb_id:
                return None
            cb_msg = callback.get("message") or {}
            cb_chat = cb_msg.get("chat") or {}
            cb_from = callback.get("from") or {}
            return ChannelInboundEvent(
                kind=self.kind,
                external_chat_id=str(cb_chat.get("id", "")),
                is_group=str(cb_chat.get("type", "private")) != "private",
                external_user_id=str(cb_from.get("id", "")),
                display_name=str(
                    cb_from.get("first_name") or cb_from.get("username") or "user"
                ),
                text="",
                mentioned_bot=True,
                platform_message_id=str(cb_msg.get("message_id", "")),
                callback_data=cb_data,
                callback_query_id=cb_id,
                raw=update,
            )

        message = update.get("message") or update.get("channel_post")
        if not message:
            return None  # edits, etc.

        chat = message.get("chat") or {}
        from_user = message.get("from") or {}
        chat_id = str(chat.get("id", ""))
        is_group = str(chat.get("type", "private")) != "private"

        entities = message.get("entities") or []
        mentioned_bot = any(
            entity.get("type") in ("mention", "text_mention") for entity in entities
        )

        tg_attachments: list[dict[str, Any]] = []
        photos = message.get("photo")
        if isinstance(photos, list) and photos:
            best = photos[-1]
            if isinstance(best, dict) and best.get("file_id"):
                tg_attachments.append(
                    {
                        "kind": "image",
                        "file_id": str(best["file_id"]),
                        "filename": f"photo_{best['file_id']}.jpg",
                        "content_type": "image/jpeg",
                    }
                )
        doc = message.get("document")
        if isinstance(doc, dict) and doc.get("file_id"):
            tg_attachments.append(
                {
                    "kind": "file",
                    "file_id": str(doc["file_id"]),
                    "filename": str(doc.get("file_name") or f"doc_{doc['file_id']}"),
                    "content_type": str(doc.get("mime_type") or "application/octet-stream"),
                }
            )

        return ChannelInboundEvent(
            kind=self.kind,
            external_chat_id=chat_id,
            is_group=is_group,
            external_user_id=str(from_user.get("id", "")),
            display_name=str(
                from_user.get("first_name") or from_user.get("username") or "user"
            ),
            text=str(message.get("text") or message.get("caption") or ""),
            mentioned_bot=mentioned_bot,
            platform_message_id=str(message.get("message_id", "")),
            attachments=tg_attachments,
            raw=update,
        )

    async def send(
        self,
        credentials: dict[str, Any],
        chat_id: str,
        text: str,
        *,
        transport: SendTransport | None = None,
        reply_to_message_id: str | None = None,
        reply_markup: dict[str, Any] | None = None,
    ) -> int:
        token = str(credentials.get("bot_token") or "")
        transport = transport or HttpxSendTransport()
        body: dict[str, Any] = {"chat_id": chat_id, "text": text}
        if reply_to_message_id:
            try:
                body["reply_to_message_id"] = int(reply_to_message_id)
            except ValueError:
                body["reply_to_message_id"] = reply_to_message_id
            body["allow_sending_without_reply"] = True
        if reply_markup is not None:
            body["reply_markup"] = reply_markup
        return await transport.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            json_body=body,
            headers={},
        )

    async def answer_callback_query(
        self,
        credentials: dict[str, Any],
        callback_query_id: str,
        text: str,
        *,
        transport: SendTransport | None = None,
    ) -> int | None:
        token = str(credentials.get("bot_token") or "")
        if not token or not callback_query_id:
            return None
        transport = transport or HttpxSendTransport()
        return await transport.post(
            f"https://api.telegram.org/bot{token}/answerCallbackQuery",
            json_body={"callback_query_id": callback_query_id, "text": text[:190]},
            headers={},
        )

    async def send_dm(
        self,
        credentials: dict[str, Any],
        external_user_id: str,
        text: str,
        *,
        transport: SendTransport | None = None,
    ) -> int | None:
        if not external_user_id:
            return None
        return await self.send(
            credentials, external_user_id, text, transport=transport
        )


# ---------------------------------------------------------------------------
# Discord
# ---------------------------------------------------------------------------


class DiscordAdapter(ChannelAdapter):
    """Discord interactions endpoint.

    Inbound: Ed25519 signature over ``timestamp + body`` (public key from
    credentials); MESSAGE_CREATE normalization; interaction PING is signalled
    via ``is_ping`` so the HTTP layer can answer PONG.
    Outbound: ``channels/{id}/messages`` with ``Authorization: Bot <token>``.
    """

    kind = "discord"

    def is_ping(self, body: bytes) -> bool:
        try:
            payload = json.loads(body.decode("utf-8"))
            event_type: object = payload.get("type")
            # Discord Interactions PING is type 1 (response PONG is also type 1).
            return event_type == 1
        except json.JSONDecodeError:
            return False

    def verify_signature(
        self, credentials: dict[str, Any], headers: dict[str, str], body: bytes
    ) -> bool:
        signature = headers.get("x-signature-ed25519", "")
        timestamp = headers.get("x-signature-timestamp", "")
        public_key = str(credentials.get("public_key") or "")
        if not signature or not timestamp or not public_key:
            return False
        try:
            ts = int(timestamp)
            if abs(time.time() - ts) > 300:
                return False
            verify_key = Ed25519PublicKey.from_public_bytes(
                bytes.fromhex(public_key)
            )
            verify_key.verify(bytes.fromhex(signature), bytes(timestamp, "utf-8") + body)
            return True
        except Exception:  # noqa: BLE001 — malformed key/signature
            return False

    def verify_inbound(
        self, credentials: dict[str, Any], headers: dict[str, str], body: bytes
    ) -> ChannelInboundEvent | None:
        if not self.verify_signature(credentials, headers, body):
            raise ValueError("discord signature invalid")

        payload = json.loads(body.decode("utf-8"))
        if payload.get("type") == 1:  # PING (handled by is_ping in the router)
            return None

        data = payload.get("data") or {}
        message = data.get("resolved") or {}
        # Modern interactions carry the message inside data.resolved; legacy
        # MESSAGE_CREATE carries it at the top level.
        if not message:
            message = payload
        channel = message.get("channel") or {}
        author = message.get("author") or message.get("user") or {}
        chat_id = str(channel.get("id") or message.get("channel_id") or "")
        channel_type = int(channel.get("type", message.get("type", 0)) or 0)
        # Discord DM is channel type 1; guild text (0), group DM (3),
        # threads (11/12), etc. are treated as groups.
        is_group = channel_type != 1

        bot_user_id = str(credentials.get("bot_user_id") or "")
        mentions = message.get("mentions") or []
        mentioned_bot = any(str(m.get("id", "")) == bot_user_id for m in mentions)

        dc_attachments: list[dict[str, Any]] = []
        for att in message.get("attachments") or []:
            if isinstance(att, dict) and att.get("url"):
                dc_attachments.append(
                    {
                        "url": str(att["url"]),
                        "filename": str(att.get("filename") or "attachment"),
                        "content_type": str(att.get("content_type") or "application/octet-stream"),
                    }
                )

        return ChannelInboundEvent(
            kind=self.kind,
            external_chat_id=chat_id,
            is_group=is_group,
            external_user_id=str(author.get("id", "")),
            display_name=str(author.get("username") or author.get("global_name") or "user"),
            text=str(message.get("content") or ""),
            mentioned_bot=mentioned_bot,
            platform_message_id=str(message.get("id", "")),
            attachments=dc_attachments,
            raw=payload,
        )

    async def send(
        self,
        credentials: dict[str, Any],
        chat_id: str,
        text: str,
        *,
        transport: SendTransport | None = None,
        reply_to_message_id: str | None = None,
        reply_markup: dict[str, Any] | None = None,
    ) -> int:
        token = str(credentials.get("bot_token") or "")
        transport = transport or HttpxSendTransport()
        body: dict[str, Any] = {"content": text}
        if reply_to_message_id:
            body["message_reference"] = {"message_id": reply_to_message_id}
        return await transport.post(
            f"https://discord.com/api/v10/channels/{chat_id}/messages",
            json_body=body,
            headers={"Authorization": f"Bot {token}"},
        )

    async def send_dm(
        self,
        credentials: dict[str, Any],
        external_user_id: str,
        text: str,
        *,
        transport: SendTransport | None = None,
    ) -> int | None:
        token = str(credentials.get("bot_token") or "")
        if not token or not external_user_id:
            return None
        headers = {"Authorization": f"Bot {token}"}
        if transport is not None:
            status = await transport.post(
                "https://discord.com/api/v10/users/@me/channels",
                json_body={"recipient_id": external_user_id},
                headers=headers,
            )
            if status >= 300:
                return status
            return await self.send(
                credentials, external_user_id, text, transport=transport
            )
        import httpx

        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.post(
                "https://discord.com/api/v10/users/@me/channels",
                json={"recipient_id": external_user_id},
                headers=headers,
            )
            if resp.status_code >= 300:
                return resp.status_code
            dm_channel_id = str(resp.json().get("id") or "")
            if not dm_channel_id:
                return None
            msg_resp = await client.post(
                f"https://discord.com/api/v10/channels/{dm_channel_id}/messages",
                json={"content": text},
                headers=headers,
            )
            return msg_resp.status_code


# ---------------------------------------------------------------------------
# Slack
# ---------------------------------------------------------------------------


class SlackAdapter(ChannelAdapter):
    """Slack Events API.

    Inbound: HMAC-SHA256 over ``v0:{timestamp}:{body}`` compared with
    ``X-Slack-Signature``; ``url_verification`` challenges and non-message
    events are ignored; message normalization detects bot mentions.
    Outbound: ``chat.postMessage`` with ``Authorization: Bearer <token>``.
    """

    kind = "slack"

    def verify_signature(
        self, credentials: dict[str, Any], headers: dict[str, str], body: bytes
    ) -> bool:
        import time

        signing_secret = str(credentials.get("signing_secret") or "")
        timestamp = headers.get("x-slack-request-timestamp", "")
        provided = headers.get("x-slack-signature", "")
        if not signing_secret or not timestamp or not provided:
            return False
        try:
            ts_int = int(timestamp)
        except ValueError:
            return False
        if abs(time.time() - ts_int) > 300:
            return False
        base = f"v0:{timestamp}:".encode() + body
        expected = "v0=" + self._hmac_sha256_hex(signing_secret, base)
        return hmac.compare_digest(expected, provided)

    def verify_inbound(
        self, credentials: dict[str, Any], headers: dict[str, str], body: bytes
    ) -> ChannelInboundEvent | None:
        if not self.verify_signature(credentials, headers, body):
            raise ValueError("slack signature invalid")

        payload = json.loads(body.decode("utf-8"))
        if payload.get("type") == "url_verification":
            return None  # the router answers the challenge
        event = payload.get("event") or {}
        if event.get("type") != "message" or event.get("subtype"):
            return None  # edits, joins, bot_message, etc.

        bot_id = str(credentials.get("bot_id") or "")
        mentions = event.get("mentions") or []
        mentioned_bot = any(str(m.get("id", "")) == bot_id for m in mentions)
        # Slack strips the <@BOTID> mention from text; presence of <@ is the
        # practical signal even when the bot id is not configured.
        if not mentioned_bot and "<@" in str(event.get("text", "")):
            mentioned_bot = True

        sl_attachments: list[dict[str, Any]] = []
        for f in event.get("files") or []:
            if isinstance(f, dict) and (f.get("url_private_download") or f.get("url_private")):
                sl_attachments.append(
                    {
                        "url": str(f.get("url_private_download") or f.get("url_private")),
                        "filename": str(f.get("name") or "file"),
                        "content_type": str(f.get("mimetype") or "application/octet-stream"),
                    }
                )

        channel_type = str(event.get("channel_type", ""))
        return ChannelInboundEvent(
            kind=self.kind,
            external_chat_id=str(event.get("channel", "")),
            is_group=channel_type != "im",
            external_user_id=str(event.get("user", "")),
            display_name=str(event.get("user_name") or event.get("user", "user")),
            text=str(event.get("text") or ""),
            mentioned_bot=mentioned_bot,
            platform_message_id=str(event.get("ts", "")),
            attachments=sl_attachments,
            raw=payload,
        )

    async def send(
        self,
        credentials: dict[str, Any],
        chat_id: str,
        text: str,
        *,
        transport: SendTransport | None = None,
        reply_to_message_id: str | None = None,
        reply_markup: dict[str, Any] | None = None,
    ) -> int:
        token = str(credentials.get("bot_token") or "")
        transport = transport or HttpxSendTransport()
        body: dict[str, Any] = {"channel": chat_id, "text": text}
        if reply_to_message_id:
            body["thread_ts"] = reply_to_message_id
        return await transport.post(
            "https://slack.com/api/chat.postMessage",
            json_body=body,
            headers={"Authorization": f"Bearer {token}"},
        )

    async def send_dm(
        self,
        credentials: dict[str, Any],
        external_user_id: str,
        text: str,
        *,
        transport: SendTransport | None = None,
    ) -> int | None:
        if not external_user_id:
            return None
        return await self.send(
            credentials, external_user_id, text, transport=transport
        )


# ---------------------------------------------------------------------------
# WeCom (企业微信)
# ---------------------------------------------------------------------------


class WeComAdapter(ChannelAdapter):
    """WeCom callback + group-robot webhook.

    Inbound: WeCom callback encryption — ``msg_signature`` (SHA1 over
    token+timestamp+nonce+encrypt) and AES-256-CBC decryption of the
    ``encrypt`` field (base64; 16-byte random prefix + 4-byte length + msg +
    corpid). Supports both the JSON envelope (smart-bot) and XML bodies.
    Outbound: group-robot webhook URL POST (``msgtype: text``).
    """

    kind = "wecom"

    @staticmethod
    def callback_signature(token: str, timestamp: str, nonce: str, encrypt: str) -> str:
        digest_inputs = sorted([token, timestamp, nonce, encrypt])
        joined = "".join(digest_inputs)
        return hashlib.sha1(joined.encode("utf-8")).hexdigest()

    @staticmethod
    def decrypt_aes(encoding_aeskey: str, encrypted_b64: str) -> str:
        from base64 import b64decode

        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

        key = b64decode(encoding_aeskey + "=")  # 43-char base64 -> 32 bytes
        iv = key[:16]
        cipher = Cipher(algorithms.AES(key), modes.CBC(iv))
        decryptor = cipher.decryptor()
        padded = decryptor.update(b64decode(encrypted_b64)) + decryptor.finalize()
        if not padded:
            raise ValueError("wecom empty decrypted payload")
        # strip and validate PKCS#7 padding (WeCom uses 32-byte block padding)
        pad_len = padded[-1]
        if pad_len < 1 or pad_len > 32 or pad_len > len(padded):
            raise ValueError("wecom invalid pkcs7 padding")
        if any(b != pad_len for b in padded[-pad_len:]):
            raise ValueError("wecom corrupt pkcs7 padding")
        content = padded[:-pad_len]
        if len(content) < 20:
            raise ValueError("wecom truncated decrypted payload")
        # content = random(16) + msg_len(4, big-endian) + msg + corpid
        msg_len = int.from_bytes(content[16:20], "big")
        if 20 + msg_len > len(content):
            raise ValueError("wecom invalid msg_len")
        return content[20 : 20 + msg_len].decode("utf-8")

    def verify_inbound(
        self, credentials: dict[str, Any], headers: dict[str, str], body: bytes
    ) -> ChannelInboundEvent | None:
        token = str(credentials.get("callback_token") or "")
        # Query-string parameters arrive via headers mapping in the router.
        timestamp = str(headers.get("x-wecom-timestamp") or "")
        nonce = str(headers.get("x-wecom-nonce") or "")
        msg_signature = str(headers.get("x-wecom-msg-signature") or "")

        payload = json.loads(body.decode("utf-8")) if body else {}
        encrypt = str(payload.get("encrypt") or "")
        if not encrypt:
            return None

        if not token:
            raise ValueError("wecom callback_token not configured")
        if not msg_signature:
            raise ValueError("wecom msg_signature missing")
        expected = self.callback_signature(token, timestamp, nonce, encrypt)
        if not hmac.compare_digest(expected, msg_signature):
            raise ValueError("wecom msg_signature mismatch")

        aeskey = str(credentials.get("encoding_aeskey") or "")
        decoded = json.loads(self.decrypt_aes(aeskey, encrypt))
        msg_type = str(decoded.get("MsgType", ""))
        if msg_type != "text":
            return None

        chat_id = str(decoded.get("ChatId") or decoded.get("FromUserName") or "")
        is_group = bool(decoded.get("ChatId"))
        return ChannelInboundEvent(
            kind=self.kind,
            external_chat_id=chat_id,
            is_group=is_group,
            external_user_id=str(decoded.get("FromUserName") or ""),
            display_name=str(decoded.get("FromUserName") or "user"),
            text=str(decoded.get("Content") or ""),
            mentioned_bot=bool(decoded.get("MentionedList")),
            platform_message_id=str(decoded.get("MsgId") or ""),
            raw=decoded,
        )

    async def send(
        self,
        credentials: dict[str, Any],
        chat_id: str,
        text: str,
        *,
        transport: SendTransport | None = None,
        reply_to_message_id: str | None = None,
        reply_markup: dict[str, Any] | None = None,
    ) -> int:
        webhook_url = str(credentials.get("webhook_url") or "")
        if not webhook_url:
            raise ValueError("wecom connection without webhook_url")
        if transport is None:
            from ovo_server.services.ssrf import validate_mcp_url

            validate_mcp_url(webhook_url)
        transport = transport or HttpxSendTransport()
        return await transport.post(
            webhook_url,
            json_body={"msgtype": "text", "text": {"content": text}},
            headers={},
        )


# ---------------------------------------------------------------------------
# WeChat (iLink protocol)
# ---------------------------------------------------------------------------


class WeChatAdapter(ChannelAdapter):
    """WeChat personal-account bridge speaking the iLink protocol.

    Inbound: ``X-ILink-Signature`` = HMAC-SHA256(secret, raw body); JSON
    payload {chat_id, user_id, display_name, text, is_group, message_id}.
    Outbound: iLink gateway POST {chat_id, text} with the shared secret header.
    """

    kind = "wechat"

    def verify_inbound(
        self, credentials: dict[str, Any], headers: dict[str, str], body: bytes
    ) -> ChannelInboundEvent | None:
        secret = str(credentials.get("secret") or "")
        if not secret:
            raise ValueError("wechat secret not configured")
        provided = headers.get("x-ilink-signature", "")
        expected = self._hmac_sha256_hex(secret, body)
        if not provided or not hmac.compare_digest(expected, provided):
            raise ValueError("wechat signature invalid")

        payload = json.loads(body.decode("utf-8")) if body else {}
        text = str(payload.get("text") or "")
        if not text:
            return None

        return ChannelInboundEvent(
            kind=self.kind,
            external_chat_id=str(payload.get("chat_id") or ""),
            is_group=bool(payload.get("is_group", False)),
            external_user_id=str(payload.get("user_id") or ""),
            display_name=str(payload.get("display_name") or "user"),
            text=text,
            mentioned_bot=bool(payload.get("mentioned_bot", False)),
            platform_message_id=str(payload.get("message_id") or ""),
            raw=payload,
        )

    async def send(
        self,
        credentials: dict[str, Any],
        chat_id: str,
        text: str,
        *,
        transport: SendTransport | None = None,
        reply_to_message_id: str | None = None,
        reply_markup: dict[str, Any] | None = None,
    ) -> int:
        if credentials.get("mode") == "ilink":
            bot_token = str(credentials.get("bot_token") or "")
            if not bot_token:
                raise ValueError("wechat iLink connection without bot_token")
            base_url = str(credentials.get("base_url") or "") or None
            context_token = str(credentials.get("last_context_token") or "")
            from ovo_server.channels.wechat_ilink import ILINK_BASE_URL, ILinkClient

            if transport is not None:
                # Test seam: route through injected SendTransport without real HTTP.
                base = (base_url or ILINK_BASE_URL).rstrip("/")
                payload = {
                    "msg": {
                        "from_user_id": "",
                        "to_user_id": chat_id,
                        "client_id": f"oo-{reply_to_message_id or 'msg'}",
                        "message_type": 2,
                        "message_state": 2,
                        "context_token": context_token,
                        "item_list": [{"type": 1, "text_item": {"text": text}}],
                    },
                    "base_info": {"channel_version": "1.0.0"},
                }
                return await transport.post(
                    f"{base}/ilink/bot/sendmessage",
                    json_body=payload,
                    headers={
                        "Content-Type": "application/json",
                        "AuthorizationType": "ilink_bot_token",
                        "Authorization": f"Bearer {bot_token}",
                    },
                )
            client = ILinkClient()
            await client.send_message(
                bot_token=bot_token,
                to_user_id=chat_id,
                context_token=context_token,
                text=text,
                base_url=base_url,
            )
            return 200

        gateway = str(credentials.get("gateway_url") or "")
        if not gateway:
            raise ValueError("wechat connection without gateway_url")
        if transport is None:
            from ovo_server.services.ssrf import validate_mcp_url

            validate_mcp_url(gateway)
        secret = str(credentials.get("secret") or "")
        transport = transport or HttpxSendTransport()
        json_body = {"chat_id": chat_id, "text": text}
        body_bytes = json.dumps(json_body, separators=(",", ":")).encode("utf-8")
        headers = {"X-ILink-Signature": self._hmac_sha256_hex(secret, body_bytes)}
        return await transport.post(
            gateway,
            json_body=json_body,
            headers=headers,
        )


# ---------------------------------------------------------------------------
# Registry
# ---------------------------------------------------------------------------

_ADAPTERS: dict[str, ChannelAdapter] = {
    adapter.kind: adapter
    for adapter in (
        TelegramAdapter(),
        DiscordAdapter(),
        SlackAdapter(),
        WeComAdapter(),
        WeChatAdapter(),
    )
}


def get_adapter(kind: str) -> ChannelAdapter:
    adapter = _ADAPTERS.get(kind)
    if adapter is None:
        raise KeyError(f"unknown channel kind: {kind}")
    return adapter


def supported_kinds() -> list[str]:
    return sorted(_ADAPTERS.keys())


_SLASH_COMMAND_SPECS: list[dict[str, str]] = [
    {"name": "models", "description": "Switch your model for this conversation"},
    {"name": "permissions", "description": "Switch your permission mode for this conversation"},
    {"name": "effort", "description": "Adjust reasoning effort for this conversation"},
    {"name": "new", "description": "Start a new topic with a clean context window"},
    {"name": "compact", "description": "Compact conversation history, optionally with guidance"},
    {"name": "undo", "description": "Rewind the last turn"},
    {"name": "status", "description": "Show your current model and permission mode"},
    {"name": "help", "description": "List available OpenOctopus commands"},
]


async def register_telegram_commands(bot_token: str) -> bool:
    """Best-effort Telegram ``setMyCommands`` registration (never raises)."""
    if not bot_token:
        return False
    import httpx

    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.post(
                f"https://api.telegram.org/bot{bot_token}/setMyCommands",
                json={
                    "commands": [
                        {"command": s["name"], "description": s["description"]}
                        for s in _SLASH_COMMAND_SPECS
                    ]
                },
            )
            return resp.status_code < 300
    except Exception:  # noqa: BLE001 — best-effort registration
        return False


async def register_discord_commands(bot_token: str) -> bool:
    """Best-effort Discord global slash command registration (auto-fetches app id)."""
    if not bot_token:
        return False
    import httpx

    headers = {"Authorization": f"Bot {bot_token}"}
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            me_resp = await client.get(
                "https://discord.com/api/v10/oauth2/applications/@me",
                headers=headers,
            )
            if me_resp.status_code >= 300:
                return False
            app_id = str((me_resp.json() or {}).get("id") or "")
            if not app_id:
                return False
            put_resp = await client.put(
                f"https://discord.com/api/v10/applications/{app_id}/commands",
                json=[
                    {"name": s["name"], "description": s["description"], "type": 1}
                    for s in _SLASH_COMMAND_SPECS
                ],
                headers=headers,
            )
            return put_resp.status_code < 300
    except Exception:  # noqa: BLE001 — best-effort registration
        return False
