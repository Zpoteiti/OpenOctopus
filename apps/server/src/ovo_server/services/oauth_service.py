"""OAuth login service (Step 7): provider registry, state JWTs, profile exchange.

Design rules:

- Only providers with BOTH client id and secret configured are offered.
- The ``state`` parameter is a 10-minute HS256 JWT binding
  ``{"type": "oauth_state", "provider": ..., "nonce": ...}`` — stateless CSRF
  protection any replica can validate.
- The provider HTTP token+userinfo exchange is isolated behind the
  module-level ``fetch_oauth_profile`` seam (plus ``set_profile_fetcher``),
  so tests monkeypatch it cleanly without touching the network.
"""

from __future__ import annotations

import secrets
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlencode

import httpx

from ovo_server.core.config import Settings
from ovo_server.core.security import create_signed_token, decode_signed_token

SUPPORTED_OAUTH_PROVIDERS: tuple[str, ...] = ("google", "discord")

# OAuth state JWT lifetime: 10 minutes.
STATE_TTL_SECONDS = 600

GOOGLE_AUTHORIZE_ENDPOINT = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_ENDPOINT = "https://oauth2.googleapis.com/token"
GOOGLE_USERINFO_ENDPOINT = "https://openidconnect.googleapis.com/v1/userinfo"

DISCORD_AUTHORIZE_ENDPOINT = "https://discord.com/oauth2/authorize"
DISCORD_TOKEN_ENDPOINT = "https://discord.com/api/oauth2/token"
DISCORD_USER_ENDPOINT = "https://discord.com/api/users/@me"


@dataclass(frozen=True)
class OAuthProfile:
    """Normalized profile returned by every provider exchange."""

    provider: str
    provider_user_id: str
    email: str
    email_verified: bool
    display_name: str


class OAuthExchangeError(Exception):
    """Raised when the token/userinfo exchange fails."""


class InvalidOAuthStateError(Exception):
    """Raised when the state JWT is invalid, expired, or provider-mismatched."""


def list_configured_oauth_providers(settings: Settings) -> list[str]:
    """Providers with BOTH client id and client secret non-empty."""
    return [
        provider
        for provider in SUPPORTED_OAUTH_PROVIDERS
        if _is_configured(provider, settings)
    ]


def _is_configured(provider: str, settings: Settings) -> bool:
    client_id, client_secret = _provider_credentials(provider, settings)
    return bool(client_id and client_secret)


def _provider_credentials(provider: str, settings: Settings) -> tuple[str, str]:
    if provider == "google":
        return settings.google_oauth_client_id, settings.google_oauth_client_secret
    if provider == "discord":
        return settings.discord_oauth_client_id, settings.discord_oauth_client_secret
    raise KeyError(provider)


def provider_redirect_uri(provider: str, settings: Settings) -> str:
    base = settings.public_base_url.rstrip("/")
    return f"{base}/api/v2/auth/oauth/{provider}/callback"


def create_oauth_state(provider: str, settings: Settings) -> str:
    """Mint the 10-minute HS256 state JWT for an OAuth flow."""
    payload: dict[str, Any] = {
        "type": "oauth_state",
        "provider": provider,
        "nonce": secrets.token_urlsafe(16),
    }
    return create_signed_token(payload, settings, STATE_TTL_SECONDS)


def validate_oauth_state(token: str, settings: Settings, provider: str) -> dict[str, Any]:
    """Validate the state JWT; raises ``InvalidOAuthStateError`` on mismatch."""
    try:
        claims = decode_signed_token(token, settings)
    except Exception as exc:  # noqa: BLE001 — expired/tampered/malformed
        raise InvalidOAuthStateError(str(exc)) from exc
    if claims.get("type") != "oauth_state" or claims.get("provider") != provider:
        raise InvalidOAuthStateError("state does not match the OAuth flow")
    return claims


def build_authorize_url(provider: str, state: str, redirect_uri: str, settings: Settings) -> str:
    """Build the provider authorize URL for the given state + redirect URI."""
    client_id, _secret = _provider_credentials(provider, settings)
    if provider == "google":
        params = {
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "scope": "openid email profile",
            "state": state,
            "access_type": "online",
            "prompt": "select_account",
        }
        return f"{GOOGLE_AUTHORIZE_ENDPOINT}?{urlencode(params)}"
    if provider == "discord":
        params = {
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "scope": "identify email",
            "state": state,
            "prompt": "consent",
        }
        return f"{DISCORD_AUTHORIZE_ENDPOINT}?{urlencode(params)}"
    raise KeyError(provider)


# -- token + userinfo exchange (module-level seam for tests) ------------------------


ProfileFetcher = Callable[[str, str, str, Settings], Awaitable[OAuthProfile]]

_PROFILE_FETCHER: ProfileFetcher | None = None


def set_profile_fetcher(fetcher: ProfileFetcher | None) -> None:
    """Install/clear the profile-fetch seam (None restores the HTTP exchange)."""
    global _PROFILE_FETCHER
    _PROFILE_FETCHER = fetcher


async def fetch_oauth_profile(
    provider: str, code: str, redirect_uri: str, settings: Settings
) -> OAuthProfile:
    """Exchange an authorization code for a normalized provider profile.

    Module-level seam: tests monkeypatch ``fetch_oauth_profile`` (or install
    ``set_profile_fetcher``) to avoid the external network entirely.
    """
    if _PROFILE_FETCHER is not None:
        return await _PROFILE_FETCHER(provider, code, redirect_uri, settings)
    client_id, client_secret = _provider_credentials(provider, settings)
    if provider == "google":
        return await _exchange_google(client_id, client_secret, code, redirect_uri)
    if provider == "discord":
        return await _exchange_discord(client_id, client_secret, code, redirect_uri)
    raise KeyError(provider)


async def _exchange_google(
    client_id: str, client_secret: str, code: str, redirect_uri: str
) -> OAuthProfile:
    async with httpx.AsyncClient(timeout=15.0) as client:
        token_response = await client.post(
            GOOGLE_TOKEN_ENDPOINT,
            data={
                "client_id": client_id,
                "client_secret": client_secret,
                "redirect_uri": redirect_uri,
                "grant_type": "authorization_code",
                "code": code,
            },
        )
        token_response.raise_for_status()
        access_token = str(token_response.json().get("access_token") or "")
        if not access_token:
            raise OAuthExchangeError("google returned no access_token")

        user_response = await client.get(
            GOOGLE_USERINFO_ENDPOINT,
            headers={"Authorization": f"Bearer {access_token}"},
        )
        user_response.raise_for_status()
        info = user_response.json()
        return OAuthProfile(
            provider="google",
            provider_user_id=str(info.get("sub") or ""),
            email=str(info.get("email") or ""),
            email_verified=bool(info.get("email_verified", False)),
            display_name=str(info.get("name") or ""),
        )


async def _exchange_discord(
    client_id: str, client_secret: str, code: str, redirect_uri: str
) -> OAuthProfile:
    async with httpx.AsyncClient(timeout=15.0) as client:
        token_response = await client.post(
            DISCORD_TOKEN_ENDPOINT,
            data={
                "client_id": client_id,
                "client_secret": client_secret,
                "redirect_uri": redirect_uri,
                "grant_type": "authorization_code",
                "code": code,
                "scope": "identify email",
            },
        )
        token_response.raise_for_status()
        access_token = str(token_response.json().get("access_token") or "")
        if not access_token:
            raise OAuthExchangeError("discord returned no access_token")

        user_response = await client.get(
            DISCORD_USER_ENDPOINT,
            headers={"Authorization": f"Bearer {access_token}"},
        )
        user_response.raise_for_status()
        info = user_response.json()
        return OAuthProfile(
            provider="discord",
            provider_user_id=str(info.get("id") or ""),
            email=str(info.get("email") or ""),
            # Discord marks the account email as verified via "verified".
            email_verified=bool(info.get("verified", False)),
            display_name=str(info.get("global_name") or info.get("username") or ""),
        )
