"""Per-user MCP OAuth storage & PKCE/DCR flow (Step 5 Wave 5B Item 11).

Uses the official ``mcp.client.auth.OAuthClientProvider`` and ``TokenStorage``:
- Runtime MCP calls pass ``auth=OAuthClientProvider(...)`` backed by
  :class:`PostgresOAuthTokenStorage`, strictly scoped to ``(server_id, user_id)``.
- Every stored ``client_info``, ``tokens``, and pending PKCE ``code_verifier``
  is AES-256-GCM encrypted at rest via :func:`ovo_server.core.security.encrypt_secret`.
- Every discovered authorization, token, and registration endpoint passes
  :func:`ovo_server.services.ssrf.validate_mcp_url` before any outbound request.
"""

from __future__ import annotations

import json
import secrets
import time
import uuid
from datetime import UTC
from typing import Any
from urllib.parse import urlencode, urljoin, urlparse

import httpx
from mcp.client.auth.oauth2 import OAuthClientProvider, PKCEParameters, TokenStorage
from mcp.shared.auth import OAuthClientInformationFull, OAuthClientMetadata, OAuthToken
from pydantic import AnyUrl
from sqlalchemy import select

from ovo_server.core.config import Settings
from ovo_server.core.db import Database
from ovo_server.core.security import decrypt_secret, encrypt_secret
from ovo_server.models import McpOAuthToken
from ovo_server.services.ssrf import validate_mcp_url


class McpOAuthError(RuntimeError):
    """Raised when OAuth discovery, registration, or token exchange fails."""


class PostgresOAuthTokenStorage(TokenStorage):
    """PostgreSQL-backed ``TokenStorage`` isolated per ``(server_id, user_id)``."""

    def __init__(
        self,
        database: Database,
        settings: Settings,
        *,
        server_id: uuid.UUID,
        user_id: uuid.UUID,
    ) -> None:
        self._database = database
        self._settings = settings
        self._server_id = server_id
        self._user_id = user_id

    async def _get_or_create_row(self, db: Any) -> McpOAuthToken:
        row: McpOAuthToken | None = (
            await db.execute(
                select(McpOAuthToken).where(
                    McpOAuthToken.server_id == self._server_id,
                    McpOAuthToken.user_id == self._user_id,
                )
            )
        ).scalar_one_or_none()
        if row is None:
            row = McpOAuthToken(server_id=self._server_id, user_id=self._user_id)
            db.add(row)
            await db.flush()
        return row

    async def get_tokens(self) -> OAuthToken | None:
        async with self._database.session() as db:
            row = (
                await db.execute(
                    select(McpOAuthToken).where(
                        McpOAuthToken.server_id == self._server_id,
                        McpOAuthToken.user_id == self._user_id,
                    )
                )
            ).scalar_one_or_none()
            if row is None or not row.tokens:
                return None
            raw = json.loads(decrypt_secret(row.tokens, self._settings))
            return OAuthToken.model_validate(raw)

    async def set_tokens(self, tokens: OAuthToken, *, token_endpoint: str | None = None) -> None:
        payload = tokens.model_dump(mode="json", exclude_none=True)
        if tokens.expires_in is not None:
            payload["_expires_at"] = time.time() + max(0, int(tokens.expires_in))
        encrypted = encrypt_secret(json.dumps(payload), self._settings)
        async with self._database.session() as db:
            row = await self._get_or_create_row(db)
            row.tokens = encrypted
            if token_endpoint:
                row.pending_token_endpoint = token_endpoint
            await db.commit()

    async def get_client_info(self) -> OAuthClientInformationFull | None:
        async with self._database.session() as db:
            row = (
                await db.execute(
                    select(McpOAuthToken).where(
                        McpOAuthToken.server_id == self._server_id,
                        McpOAuthToken.user_id == self._user_id,
                    )
                )
            ).scalar_one_or_none()
            if row is None or not row.client_info:
                return None
            raw = json.loads(decrypt_secret(row.client_info, self._settings))
            return OAuthClientInformationFull.model_validate(raw)

    async def set_client_info(self, client_info: OAuthClientInformationFull) -> None:
        encrypted = encrypt_secret(
            client_info.model_dump_json(exclude_none=True), self._settings
        )
        async with self._database.session() as db:
            row = await self._get_or_create_row(db)
            row.client_info = encrypted
            await db.commit()


def _client_metadata(redirect_uri: str, scope: str | None = None) -> OAuthClientMetadata:
    return OAuthClientMetadata(
        client_name="OpenOctopus",
        redirect_uris=[AnyUrl(redirect_uri)],
        grant_types=["authorization_code", "refresh_token"],
        response_types=["code"],
        token_endpoint_auth_method="none",
        scope=scope,
    )


def build_oauth_provider(
    database: Database,
    settings: Settings,
    *,
    server_id: uuid.UUID,
    user_id: uuid.UUID,
    server_url: str,
    redirect_uri: str,
    scope: str | None = None,
) -> OAuthClientProvider:
    """Build an official ``OAuthClientProvider`` bound to one user's storage."""
    storage = PostgresOAuthTokenStorage(
        database, settings, server_id=server_id, user_id=user_id
    )
    return OAuthClientProvider(
        server_url=server_url,
        client_metadata=_client_metadata(redirect_uri, scope=scope),
        storage=storage,
    )


def _origin(url: str) -> str:
    parsed = urlparse(url)
    return f"{parsed.scheme}://{parsed.netloc}"


async def _discover_oauth_metadata(
    client: httpx.AsyncClient, server_url: str, settings: Settings
) -> dict[str, Any]:
    """Discover authorization/token/registration endpoints (RFC 9728 + RFC 8414)."""
    validate_mcp_url(server_url, allow_private=settings.mcp_allow_private_urls)
    origin = _origin(server_url)
    auth_server_base = origin

    # 1) Try RFC 9728 protected-resource metadata first.
    try:
        pr_resp = await client.get(urljoin(origin, "/.well-known/oauth-protected-resource"))
        if pr_resp.status_code == 200:
            pr_data = pr_resp.json()
            servers = pr_data.get("authorization_servers")
            if isinstance(servers, list) and servers and isinstance(servers[0], str):
                candidate = servers[0].rstrip("/")
                validate_mcp_url(candidate, allow_private=settings.mcp_allow_private_urls)
                auth_server_base = candidate
    except httpx.HTTPError:
        pass

    # 2) Fetch RFC 8414 authorization-server metadata.
    meta: dict[str, Any] = {}
    try:
        as_resp = await client.get(
            f"{auth_server_base}/.well-known/oauth-authorization-server"
        )
        if as_resp.status_code == 200:
            parsed = as_resp.json()
            if isinstance(parsed, dict):
                meta = parsed
    except httpx.HTTPError:
        pass

    auth_endpoint = str(meta.get("authorization_endpoint") or f"{auth_server_base}/authorize")
    token_endpoint = str(meta.get("token_endpoint") or f"{auth_server_base}/token")
    registration_endpoint = (
        str(meta["registration_endpoint"]) if meta.get("registration_endpoint") else None
    )

    validate_mcp_url(auth_endpoint, allow_private=settings.mcp_allow_private_urls)
    validate_mcp_url(token_endpoint, allow_private=settings.mcp_allow_private_urls)
    if registration_endpoint:
        validate_mcp_url(
            registration_endpoint, allow_private=settings.mcp_allow_private_urls
        )

    return {
        "authorization_endpoint": auth_endpoint,
        "token_endpoint": token_endpoint,
        "registration_endpoint": registration_endpoint,
    }


async def start_oauth_flow(
    database: Database,
    settings: Settings,
    *,
    server_id: uuid.UUID,
    user_id: uuid.UUID,
    server_url: str,
    redirect_uri: str,
    scope: str | None = None,
    http_client: httpx.AsyncClient | None = None,
) -> dict[str, str]:
    """Start a stateless per-user OAuth PKCE (+ optional DCR) authorization flow."""
    storage = PostgresOAuthTokenStorage(
        database, settings, server_id=server_id, user_id=user_id
    )
    owns_client = http_client is None
    client = http_client or httpx.AsyncClient(timeout=15.0, follow_redirects=False)
    try:
        meta = await _discover_oauth_metadata(client, server_url, settings)
        client_info = await storage.get_client_info()
        if client_info is None:
            reg_endpoint = meta.get("registration_endpoint")
            if not reg_endpoint:
                raise McpOAuthError("MCP server does not advertise dynamic client registration")
            metadata = _client_metadata(redirect_uri, scope=scope)
            reg_resp = await client.post(
                reg_endpoint,
                json=metadata.model_dump(mode="json", exclude_none=True),
            )
            if reg_resp.status_code not in (200, 201):
                raise McpOAuthError(f"dynamic client registration failed ({reg_resp.status_code})")
            client_info = OAuthClientInformationFull.model_validate(reg_resp.json())
            await storage.set_client_info(client_info)
    finally:
        if owns_client:
            await client.aclose()

    pkce = PKCEParameters.generate()
    state = secrets.token_urlsafe(32)
    encrypted_verifier = encrypt_secret(pkce.code_verifier, settings)

    async with database.session() as db:
        row = (
            await db.execute(
                select(McpOAuthToken).where(
                    McpOAuthToken.server_id == server_id,
                    McpOAuthToken.user_id == user_id,
                )
            )
        ).scalar_one_or_none()
        if row is None:
            row = McpOAuthToken(server_id=server_id, user_id=user_id)
            db.add(row)
        row.pending_state = state
        row.pending_verifier = encrypted_verifier
        row.pending_redirect_uri = redirect_uri
        row.pending_token_endpoint = meta["token_endpoint"]
        await db.commit()

    params: dict[str, str] = {
        "response_type": "code",
        "client_id": client_info.client_id or "",
        "redirect_uri": redirect_uri,
        "state": state,
        "code_challenge": pkce.code_challenge,
        "code_challenge_method": "S256",
    }
    if scope:
        params["scope"] = scope
    sep = "&" if "?" in meta["authorization_endpoint"] else "?"
    return {
        "authorization_url": f"{meta['authorization_endpoint']}{sep}{urlencode(params)}",
        "state": state,
    }


async def complete_oauth_callback(
    database: Database,
    settings: Settings,
    *,
    code: str,
    state: str,
    http_client: httpx.AsyncClient | None = None,
) -> tuple[uuid.UUID, uuid.UUID]:
    """Verify CSRF ``state``, exchange authorization code + PKCE, save encrypted tokens."""
    if not code or not state:
        raise McpOAuthError("missing code or state")

    async with database.session() as db:
        row = (
            await db.execute(
                select(McpOAuthToken).where(McpOAuthToken.pending_state == state)
            )
        ).scalar_one_or_none()
        if row is None or not row.pending_verifier or not row.pending_token_endpoint:
            raise McpOAuthError("invalid or expired oauth state")
        server_id = row.server_id
        user_id = row.user_id
        verifier = decrypt_secret(row.pending_verifier, settings)
        redirect_uri = row.pending_redirect_uri or ""
        token_endpoint = row.pending_token_endpoint
        client_info_raw = (
            json.loads(decrypt_secret(row.client_info, settings)) if row.client_info else None
        )
        # Clear pending state before the network call (single-use CSRF state).
        # Keep pending_token_endpoint so subsequent token refreshes avoid discovery.
        row.pending_state = None
        row.pending_verifier = None
        row.pending_redirect_uri = None
        await db.commit()

    if not isinstance(client_info_raw, dict) or not client_info_raw.get("client_id"):
        raise McpOAuthError("missing oauth client registration")

    validate_mcp_url(token_endpoint, allow_private=settings.mcp_allow_private_urls)
    form_data: dict[str, str] = {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": redirect_uri,
        "client_id": str(client_info_raw["client_id"]),
        "code_verifier": verifier,
    }
    if client_info_raw.get("client_secret"):
        form_data["client_secret"] = str(client_info_raw["client_secret"])

    owns_client = http_client is None
    client = http_client or httpx.AsyncClient(timeout=15.0, follow_redirects=False)
    try:
        resp = await client.post(token_endpoint, data=form_data)
        if resp.status_code != 200:
            raise McpOAuthError(f"oauth token exchange failed ({resp.status_code})")
        tokens = OAuthToken.model_validate(resp.json())
    finally:
        if owns_client:
            await client.aclose()

    storage = PostgresOAuthTokenStorage(
        database, settings, server_id=server_id, user_id=user_id
    )
    await storage.set_tokens(tokens, token_endpoint=token_endpoint)
    return server_id, user_id


async def ensure_fresh_tokens(
    database: Database,
    settings: Settings,
    *,
    server_id: uuid.UUID,
    user_id: uuid.UUID,
    server_url: str,
    http_client: httpx.AsyncClient | None = None,
) -> bool:
    """Ensure ``user_id`` holds a non-expired OAuth token, refreshing if needed.

    Returns ``False`` when no token exists (caller raises ``oauth_required``).
    Raises ``PermissionError("oauth_expired")`` when refresh fails permanently.
    Never holds a DB session open across outbound HTTP requests.
    """
    async with database.session() as db:
        row = (
            await db.execute(
                select(McpOAuthToken).where(
                    McpOAuthToken.server_id == server_id,
                    McpOAuthToken.user_id == user_id,
                )
            )
        ).scalar_one_or_none()
        if row is None or not row.tokens:
            return False
        raw_tokens_enc = row.tokens
        raw_client_enc = row.client_info
        cached_token_endpoint = row.pending_token_endpoint
        updated_at = row.updated_at

    try:
        token_payload = json.loads(decrypt_secret(raw_tokens_enc, settings))
    except Exception:  # noqa: BLE001 — unreadable/rotated key counts as unauth
        return False
    if not isinstance(token_payload, dict) or not token_payload.get("access_token"):
        return False

    expires_at_raw = token_payload.get("_expires_at")
    expires_in_raw = token_payload.get("expires_in")
    expires_at: float | None = None
    if isinstance(expires_at_raw, (int, float)):
        expires_at = float(expires_at_raw)
    elif isinstance(expires_in_raw, (int, float)) and updated_at is not None:
        base_dt = updated_at if updated_at.tzinfo is not None else updated_at.replace(tzinfo=UTC)
        expires_at = base_dt.timestamp() + max(0.0, float(expires_in_raw))

    now = time.time()
    if expires_at is None or now < expires_at - 60.0:
        return True

    refresh_token = token_payload.get("refresh_token")
    if not isinstance(refresh_token, str) or not refresh_token:
        await revoke_oauth_tokens(database, server_id=server_id, user_id=user_id)
        raise PermissionError("oauth_expired")

    try:
        client_info = (
            json.loads(decrypt_secret(raw_client_enc, settings)) if raw_client_enc else None
        )
    except Exception:  # noqa: BLE001
        client_info = None
    if not isinstance(client_info, dict) or not client_info.get("client_id"):
        raise PermissionError("oauth_expired")

    owns_client = http_client is None
    client = http_client or httpx.AsyncClient(timeout=15.0, follow_redirects=False)
    try:
        token_endpoint = cached_token_endpoint
        if not token_endpoint:
            meta = await _discover_oauth_metadata(client, server_url, settings)
            token_endpoint = meta["token_endpoint"]
        validate_mcp_url(token_endpoint, allow_private=settings.mcp_allow_private_urls)
        form_data: dict[str, str] = {
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
            "client_id": str(client_info["client_id"]),
        }
        if client_info.get("client_secret"):
            form_data["client_secret"] = str(client_info["client_secret"])
        resp = await client.post(token_endpoint, data=form_data)
    finally:
        if owns_client:
            await client.aclose()

    if resp.status_code in (400, 401, 403):
        await revoke_oauth_tokens(database, server_id=server_id, user_id=user_id)
        raise PermissionError("oauth_expired")
    if resp.status_code != 200:
        raise McpOAuthError(f"oauth token refresh failed ({resp.status_code})")

    refreshed_raw = resp.json()
    if not isinstance(refreshed_raw, dict) or not refreshed_raw.get("access_token"):
        raise McpOAuthError("oauth token refresh returned empty access_token")
    if not refreshed_raw.get("refresh_token"):
        refreshed_raw["refresh_token"] = refresh_token
    if refreshed_raw.get("scope") is None and token_payload.get("scope"):
        refreshed_raw["scope"] = token_payload["scope"]
    tokens = OAuthToken.model_validate(refreshed_raw)
    storage = PostgresOAuthTokenStorage(
        database, settings, server_id=server_id, user_id=user_id
    )
    await storage.set_tokens(tokens, token_endpoint=token_endpoint)
    return True


async def get_oauth_status(
    database: Database,
    settings: Settings,
    *,
    server_id: uuid.UUID,
    user_id: uuid.UUID | None,
) -> bool:
    """True when ``user_id`` holds encrypted OAuth tokens for ``server_id``."""
    if user_id is None:
        return False
    storage = PostgresOAuthTokenStorage(
        database, settings, server_id=server_id, user_id=user_id
    )
    try:
        tokens = await storage.get_tokens()
    except Exception:  # noqa: BLE001 — corrupt/rotated key counts as unauthorized
        return False
    return tokens is not None and bool(tokens.access_token)


async def revoke_oauth_tokens(
    database: Database,
    *,
    server_id: uuid.UUID,
    user_id: uuid.UUID,
) -> None:
    """Remove the calling user's stored OAuth tokens for ``server_id``."""
    async with database.session() as db:
        row = (
            await db.execute(
                select(McpOAuthToken).where(
                    McpOAuthToken.server_id == server_id,
                    McpOAuthToken.user_id == user_id,
                )
            )
        ).scalar_one_or_none()
        if row is not None:
            row.tokens = None
            row.pending_state = None
            row.pending_verifier = None
            row.pending_redirect_uri = None
            row.pending_token_endpoint = None
            await db.commit()
