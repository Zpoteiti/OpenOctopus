"""Pure-async WeChat iLink QR onboarding & long-polling (clean v2).

Reuses the existing ``ChannelConnection(kind="wechat")`` row inside the user's
personal team — zero new database tables or migrations. Credentials are
AES-GCM encrypted JSON carrying ``mode: "ilink"`` plus the iLink bot token,
user/bot IDs, base URL, ``get_updates_buf`` cursor, and last context token.

Iron laws:
- NEVER hold a PostgreSQL session open across any iLink HTTP request
  (``get_bot_qrcode``, ``get_qrcode_status``, ``get_updates``, ``send_message``)
  or LLM turn.
- ``start()`` spawns ZERO tasks and makes ZERO network calls when no enabled
  iLink connections exist (or when ``settings.test_mode`` is True).
- QR polling strictly verifies ``qr_session.user_id == caller_user_id``.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import secrets
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

import httpx
from sqlalchemy import select

from ovo_server.api.schemas import (
    PersonalWeChatQRPollOut,
    PersonalWeChatQRStartOut,
    PersonalWeChatStatusOut,
)
from ovo_server.channels.adapters import ChannelInboundEvent
from ovo_server.channels.ingress import ChannelIngressService
from ovo_server.channels.qr_svg import render_qr_data_uri
from ovo_server.core.config import Settings
from ovo_server.core.db import Database
from ovo_server.core.nats import NatsBus
from ovo_server.core.security import decrypt_secret, encrypt_secret
from ovo_server.models import ChannelConnection
from ovo_server.services.ssrf import validate_mcp_url
from ovo_server.services.team_service import get_personal_team

logger = logging.getLogger(__name__)

ILINK_BASE_URL = "https://ilinkai.weixin.qq.com"
ILINK_BOT_TYPE = "3"
ILINK_AUTH_EXPIRED_ERRCODES = frozenset({-14, 401, 403})
_QR_SESSION_TTL = timedelta(minutes=5)


class ILinkAuthExpiredError(RuntimeError):
    """iLink ``bot_token`` is invalid, expired, or revoked."""


class ILinkRequestError(RuntimeError):
    """Non-auth HTTP/protocol failure communicating with iLink."""


class WeChatQRSessionNotFoundError(Exception):
    """QR login session does not exist or belongs to another user."""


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
class ILinkInboundMessage:
    message_id: str
    from_user_id: str
    to_user_id: str | None
    context_token: str | None
    text: str


@dataclass(frozen=True, slots=True)
class ILinkUpdatesResult:
    messages: tuple[ILinkInboundMessage, ...]
    get_updates_buf: str
    longpolling_timeout_ms: int | None = None


@dataclass(slots=True)
class _QRSession:
    session_id: uuid.UUID
    user_id: uuid.UUID
    qrcode: str
    qrcode_url: str
    qrcode_data_uri: str
    expires_at: datetime


def _opt_str(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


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


def _parse_inbound_message(item: Mapping[str, Any]) -> ILinkInboundMessage | None:
    from_user = _opt_str(item.get("from_user_id"))
    if not from_user:
        return None
    texts: list[str] = []
    raw_items = item.get("item_list")
    if isinstance(raw_items, list):
        for entry in raw_items:
            if not isinstance(entry, Mapping):
                continue
            if entry.get("type") == 1:
                text_item = entry.get("text_item")
                if isinstance(text_item, Mapping):
                    chunk = _opt_str(text_item.get("text"))
                    if chunk:
                        texts.append(chunk)
    text = "\n".join(texts).strip()
    if not text:
        return None
    raw_id = item.get("message_id") or item.get("client_id") or item.get("seq") or ""
    return ILinkInboundMessage(
        message_id=str(raw_id) or uuid.uuid4().hex,
        from_user_id=from_user,
        to_user_id=_opt_str(item.get("to_user_id")),
        context_token=_opt_str(item.get("context_token")),
        text=text,
    )


class ILinkClient:
    """Pure-async HTTP client for WeChat ClawBot iLink endpoints."""

    def __init__(
        self,
        *,
        base_url: str = ILINK_BASE_URL,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self._default_base_url = base_url.rstrip("/")
        self._http_client = http_client

    def _resolve_base(self, base_url: str | None) -> str:
        resolved = (base_url or self._default_base_url).rstrip("/")
        if self._http_client is None and resolved != ILINK_BASE_URL:
            validate_mcp_url(resolved)
        return resolved

    async def _request(
        self,
        method: str,
        url: str,
        *,
        params: Mapping[str, str] | None = None,
        headers: Mapping[str, str] | None = None,
        json_body: Mapping[str, Any] | None = None,
        timeout: float | httpx.Timeout = 20.0,
    ) -> httpx.Response:
        if self._http_client is not None:
            return await self._http_client.request(
                method,
                url,
                params=params,
                headers=headers,
                json=json_body,
                timeout=timeout,
            )
        async with httpx.AsyncClient(timeout=timeout) as client:
            return await client.request(
                method,
                url,
                params=params,
                headers=headers,
                json=json_body,
            )

    async def get_bot_qrcode(self, *, base_url: str | None = None) -> ILinkQRCode:
        base = self._resolve_base(base_url)
        resp = await self._request(
            "GET",
            f"{base}/ilink/bot/get_bot_qrcode",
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
        base = self._resolve_base(base_url)
        resp = await self._request(
            "GET",
            f"{base}/ilink/bot/get_qrcode_status",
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
        if raw_status == "scaned":
            status = "scaned"
        elif raw_status == "confirmed":
            status = "confirmed"
        elif raw_status == "expired":
            status = "expired"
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
        base = self._resolve_base(base_url)
        resp = await self._request(
            "POST",
            f"{base}/ilink/bot/getupdates",
            headers=_ilink_headers(bot_token),
            json_body={
                "get_updates_buf": get_updates_buf,
                "base_info": {"channel_version": "1.0.0"},
            },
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
        base = self._resolve_base(base_url)
        msg_client_id = client_id or f"oo-{uuid.uuid4().hex[:16]}"
        payload = {
            "msg": {
                "from_user_id": "",
                "to_user_id": to_user_id,
                "client_id": msg_client_id,
                "message_type": 2,
                "message_state": 2,
                "context_token": context_token,
                "item_list": [{"type": 1, "text_item": {"text": text}}],
            },
            "base_info": {"channel_version": "1.0.0"},
        }
        resp = await self._request(
            "POST",
            f"{base}/ilink/bot/sendmessage",
            headers=_ilink_headers(bot_token),
            json_body=payload,
            timeout=20.0,
        )
        if resp.status_code in {401, 403}:
            raise ILinkAuthExpiredError(f"WeChat iLink unauthorized ({resp.status_code})")
        if not 200 <= resp.status_code < 300:
            raise ILinkRequestError(f"sendmessage failed ({resp.status_code})")
        try:
            data = resp.json()
        except ValueError:
            return msg_client_id
        if isinstance(data, Mapping):
            errcode = data.get("errcode")
            if errcode is None:
                errcode = data.get("ret")
            if isinstance(errcode, int) and errcode != 0:
                if errcode in ILINK_AUTH_EXPIRED_ERRCODES:
                    raise ILinkAuthExpiredError(
                        str(data.get("errmsg") or f"WeChat iLink session expired ({errcode})")
                    )
                raise ILinkRequestError(
                    str(data.get("errmsg") or f"sendmessage error ({errcode})")
                )
        return msg_client_id


def _decrypt_creds(stored: str, settings: Settings) -> dict[str, Any]:
    try:
        parsed = json.loads(decrypt_secret(stored, settings))
        return parsed if isinstance(parsed, dict) else {}
    except Exception:  # noqa: BLE001 — unreadable secret treated as empty
        return {}


class WeChatILinkManager:
    """Manages per-user WeChat iLink QR login & background long-polling tasks."""

    def __init__(
        self,
        settings: Settings,
        database: Database,
        bus: NatsBus,
        *,
        client: ILinkClient | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._settings = settings
        self._database = database
        self._bus = bus
        self._client = client or ILinkClient()
        self._clock = clock or (lambda: datetime.now(UTC))
        self._qr_sessions: dict[uuid.UUID, _QRSession] = {}
        self._tasks: dict[uuid.UUID, asyncio.Task[None]] = {}
        self._stopping = False

    async def start(self) -> None:
        """Resume polling for enabled iLink connections (0 tasks if none/test_mode)."""
        self._stopping = False
        if self._settings.test_mode:
            return
        to_start: list[tuple[uuid.UUID, uuid.UUID]] = []
        async with self._database.session() as db:
            rows = (
                await db.execute(
                    select(ChannelConnection).where(
                        ChannelConnection.kind == "wechat",
                        ChannelConnection.enabled.is_(True),
                    )
                )
            ).scalars().all()
            for conn in rows:
                creds = _decrypt_creds(conn.credentials, self._settings)
                if creds.get("mode") == "ilink" and _opt_str(creds.get("bot_token")):
                    to_start.append((conn.user_id, conn.id))
            await db.commit()
        for user_id, connection_id in to_start:
            self._ensure_poll_task(user_id, connection_id)

    async def stop(self) -> None:
        """Cancel and await every active polling task cleanly."""
        self._stopping = True
        tasks = list(self._tasks.values())
        self._tasks.clear()
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    def _ensure_poll_task(self, user_id: uuid.UUID, connection_id: uuid.UUID) -> None:
        existing = self._tasks.pop(user_id, None)
        if existing is not None and not existing.done():
            existing.cancel()
        if self._settings.test_mode or self._stopping:
            return
        task = asyncio.create_task(
            self._poll_loop(user_id, connection_id),
            name=f"wechat-ilink-{user_id}",
        )
        self._tasks[user_id] = task

    async def _find_personal_wechat_connection(
        self, user_id: uuid.UUID
    ) -> tuple[ChannelConnection | None, dict[str, Any]]:
        async with self._database.session() as db:
            personal = await get_personal_team(db, user_id=user_id)
            if personal is None:
                return None, {}
            rows = (
                await db.execute(
                    select(ChannelConnection)
                    .where(
                        ChannelConnection.team_id == personal.id,
                        ChannelConnection.kind == "wechat",
                    )
                    .order_by(ChannelConnection.created_at.desc())
                )
            ).scalars().all()
            for conn in rows:
                creds = _decrypt_creds(conn.credentials, self._settings)
                if creds.get("mode") == "ilink":
                    await db.commit()
                    return conn, creds
            await db.commit()
            return None, {}

    def _status_from_row(
        self, conn: ChannelConnection | None, creds: dict[str, Any]
    ) -> PersonalWeChatStatusOut:
        if conn is None or creds.get("mode") != "ilink":
            return PersonalWeChatStatusOut(status="disconnected")
        last_error = _opt_str(creds.get("last_error"))
        has_token = bool(_opt_str(creds.get("bot_token")))
        status: Literal["disconnected", "connected", "expired"]
        if conn.enabled and has_token and not last_error:
            status = "connected"
        elif last_error or not conn.enabled:
            status = "expired"
        else:
            status = "disconnected"
        return PersonalWeChatStatusOut(
            status=status,
            connection_id=conn.id,
            ilink_user_id=_opt_str(creds.get("ilink_user_id")),
            ilink_bot_id=_opt_str(creds.get("ilink_bot_id")),
            last_error=last_error,
            updated_at=conn.last_inbound_at or conn.created_at,
        )

    async def get_status(self, user_id: uuid.UUID) -> PersonalWeChatStatusOut:
        conn, creds = await self._find_personal_wechat_connection(user_id)
        return self._status_from_row(conn, creds)

    async def start_qr(self, user_id: uuid.UUID) -> PersonalWeChatQRStartOut:
        # Pure HTTP call — zero DB session held open.
        qr = await self._client.get_bot_qrcode()
        qrcode_data_uri = render_qr_data_uri(qr.qrcode_img_content)
        now = self._clock()
        expires_at = now + _QR_SESSION_TTL
        session_id = uuid.uuid4()
        self._qr_sessions[session_id] = _QRSession(
            session_id=session_id,
            user_id=user_id,
            qrcode=qr.qrcode,
            qrcode_url=qr.qrcode_img_content,
            qrcode_data_uri=qrcode_data_uri,
            expires_at=expires_at,
        )
        return PersonalWeChatQRStartOut(
            session_id=session_id,
            qrcode_data_uri=qrcode_data_uri,
            qrcode_url=qr.qrcode_img_content,
            expires_at=expires_at,
        )

    async def poll_qr(
        self, user_id: uuid.UUID, session_id: uuid.UUID
    ) -> PersonalWeChatQRPollOut:
        qr_session = self._qr_sessions.get(session_id)
        if qr_session is None or qr_session.user_id != user_id:
            raise WeChatQRSessionNotFoundError("QR session not found")
        if self._clock() >= qr_session.expires_at:
            self._qr_sessions.pop(session_id, None)
            return PersonalWeChatQRPollOut(status="expired", connection=None)

        # Pure HTTP poll — zero DB session held open.
        polled = await self._client.get_qrcode_status(qr_session.qrcode)
        if polled.status == "expired":
            self._qr_sessions.pop(session_id, None)
            return PersonalWeChatQRPollOut(status="expired", connection=None)
        if polled.status != "confirmed" or not polled.bot_token:
            return PersonalWeChatQRPollOut(status=polled.status, connection=None)

        creds: dict[str, Any] = {
            "mode": "ilink",
            "bot_token": polled.bot_token,
            "ilink_bot_id": polled.ilink_bot_id,
            "ilink_user_id": polled.ilink_user_id,
            "base_url": (polled.base_url or ILINK_BASE_URL).rstrip("/"),
            "get_updates_buf": "",
            "last_context_token": None,
            "last_error": None,
        }
        encrypted = encrypt_secret(json.dumps(creds), self._settings)

        async with self._database.session() as db:
            personal = await get_personal_team(db, user_id=user_id)
            if personal is None:
                raise RuntimeError("personal team missing for user")
            existing_rows = (
                await db.execute(
                    select(ChannelConnection)
                    .where(
                        ChannelConnection.team_id == personal.id,
                        ChannelConnection.kind == "wechat",
                    )
                    .order_by(ChannelConnection.created_at.desc())
                )
            ).scalars().all()
            target: ChannelConnection | None = None
            for row in existing_rows:
                row_creds = _decrypt_creds(row.credentials, self._settings)
                if row_creds.get("mode") == "ilink":
                    target = row
                    break
            if target is None:
                target = ChannelConnection(
                    team_id=personal.id,
                    user_id=user_id,
                    kind="wechat",
                    name="Personal WeChat",
                    credentials=encrypted,
                    group_policy="mention",
                    enabled=True,
                )
                db.add(target)
                await db.flush()
            else:
                target.credentials = encrypted
                target.enabled = True
                target.user_id = user_id
            connection_id = target.id
            status_out = self._status_from_row(target, creds)
            await db.commit()

        self._qr_sessions.pop(session_id, None)
        self._ensure_poll_task(user_id, connection_id)
        return PersonalWeChatQRPollOut(status="confirmed", connection=status_out)

    async def disconnect(self, user_id: uuid.UUID) -> None:
        task = self._tasks.pop(user_id, None)
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

        async with self._database.session() as db:
            personal = await get_personal_team(db, user_id=user_id)
            if personal is None:
                return
            rows = (
                await db.execute(
                    select(ChannelConnection).where(
                        ChannelConnection.team_id == personal.id,
                        ChannelConnection.kind == "wechat",
                    )
                )
            ).scalars().all()
            for row in rows:
                creds = _decrypt_creds(row.credentials, self._settings)
                if creds.get("mode") == "ilink":
                    await db.delete(row)
            await db.commit()

    async def _poll_loop(self, user_id: uuid.UUID, connection_id: uuid.UUID) -> None:
        """Long-poll iLink updates without ever holding a PG session across HTTP/LLM."""
        while not self._stopping:
            async with self._database.session() as db:
                conn = await db.get(ChannelConnection, connection_id)
                if conn is None or not conn.enabled:
                    return
                creds = _decrypt_creds(conn.credentials, self._settings)
                await db.commit()

            bot_token = _opt_str(creds.get("bot_token"))
            if creds.get("mode") != "ilink" or not bot_token:
                return
            base_url = _opt_str(creds.get("base_url")) or ILINK_BASE_URL
            cursor = str(creds.get("get_updates_buf") or "")

            try:
                result = await self._client.get_updates(
                    bot_token=bot_token,
                    get_updates_buf=cursor,
                    base_url=base_url,
                )
            except asyncio.CancelledError:
                raise
            except ILinkAuthExpiredError as exc:
                async with self._database.session() as db:
                    conn = await db.get(ChannelConnection, connection_id)
                    if conn is not None:
                        latest = _decrypt_creds(conn.credentials, self._settings)
                        latest["last_error"] = str(exc)
                        conn.credentials = encrypt_secret(json.dumps(latest), self._settings)
                        conn.enabled = False
                        await db.commit()
                logger.warning("wechat iLink auth expired for user=%s: %s", user_id, exc)
                return
            except Exception as exc:  # noqa: BLE001 — transient network hiccup
                logger.warning("wechat iLink poll failed for user=%s: %s", user_id, exc)
                await asyncio.sleep(2.0)
                continue

            if result.get_updates_buf != cursor or result.messages:
                last_ctx = next(
                    (m.context_token for m in reversed(result.messages) if m.context_token),
                    creds.get("last_context_token"),
                )
                async with self._database.session() as db:
                    conn = await db.get(ChannelConnection, connection_id)
                    if conn is None or not conn.enabled:
                        return
                    latest = _decrypt_creds(conn.credentials, self._settings)
                    latest["get_updates_buf"] = result.get_updates_buf
                    if last_ctx:
                        latest["last_context_token"] = last_ctx
                    conn.credentials = encrypt_secret(json.dumps(latest), self._settings)
                    conn.last_inbound_at = self._clock()
                    await db.commit()

            for msg in result.messages:
                async with self._database.session() as db:
                    conn = await db.get(ChannelConnection, connection_id)
                    await db.commit()
                if conn is None or not conn.enabled:
                    return
                event = ChannelInboundEvent(
                    kind="wechat",
                    external_chat_id=msg.from_user_id,
                    is_group=False,
                    external_user_id=msg.from_user_id,
                    display_name=msg.from_user_id,
                    text=msg.text,
                    mentioned_bot=True,
                    platform_message_id=msg.message_id,
                    raw={"context_token": msg.context_token},
                )
                try:
                    service = ChannelIngressService(self._database, self._bus, self._settings)
                    await service.handle(conn, event)
                    if msg.context_token:
                        creds_now = _decrypt_creds(conn.credentials, self._settings)
                        if not creds_now.get("welcome_tip_sent"):
                            await self._client.send_message(
                                base_url=str(creds_now.get("base_url") or ILINK_BASE_URL),
                                bot_token=str(creds_now.get("bot_token") or ""),
                                to_user_id=msg.from_user_id,
                                text=(
                                    "小贴士：发送 /models 切换模型，"
                                    "/perm 切换权限，/help 查看指令。"
                                ),
                                context_token=msg.context_token,
                            )
                            async with self._database.session() as db:
                                row = await db.get(ChannelConnection, connection_id)
                                if row is not None:
                                    updated = _decrypt_creds(row.credentials, self._settings)
                                    updated["welcome_tip_sent"] = True
                                    row.credentials = encrypt_secret(
                                        json.dumps(updated), self._settings
                                    )
                                    await db.commit()
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001 — keep loop alive
                    logger.warning("wechat iLink ingress failed for user=%s: %s", user_id, exc)
