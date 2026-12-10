"""SDK OAuth with explicit interaction and durable issuer-bound token state."""

from __future__ import annotations

import time
from collections.abc import AsyncGenerator, Awaitable, Callable
from typing import Any
from urllib.parse import urlsplit

import httpx2
from mcp.client.auth.oauth2 import OAuthClientProvider
from mcp.shared.auth import (
    AuthorizationCodeResult,
    OAuthClientInformationFull,
    OAuthClientMetadata,
    OAuthMetadata,
    OAuthToken,
    ProtectedResourceMetadata,
)
from pydantic import AnyUrl

from openoctopus_client.mcp.models import McpConnectionOptions


class LoginRequiredError(RuntimeError):
    def __init__(self) -> None:
        super().__init__("Sign in to this connection")


def validate_oauth_url(url: str) -> None:
    parsed = urlsplit(url)
    if (
        parsed.username
        or parsed.password
        or parsed.fragment
        or not parsed.hostname
        or (
            parsed.scheme != "https"
            and not (
                parsed.scheme == "http" and parsed.hostname in {"localhost", "127.0.0.1", "::1"}
            )
        )
    ):
        raise ValueError("OAuth requires HTTPS (HTTP is permitted only on loopback)")


async def no_interaction(url: str) -> None:
    del url
    raise LoginRequiredError


class OAuthState:
    def __init__(self, data: dict[str, Any]) -> None:
        self.data = data
        self.provider: BoundOAuth | None = None
        self.scope_changed = False

    async def get_tokens(self) -> OAuthToken | None:
        value = self.data.get("tokens")
        return OAuthToken.model_validate(value) if value else None

    async def set_tokens(self, tokens: OAuthToken) -> None:
        previous = self.data.get("tokens")
        self.scope_changed = bool(previous and previous.get("scope") != tokens.scope)
        self.data["tokens"] = tokens.model_dump(mode="json")
        self.data["expires_at"] = (
            time.time() + tokens.expires_in if tokens.expires_in is not None else None
        )
        assert self.provider is not None
        context = self.provider.context
        self.data["oauth_metadata"] = (
            context.oauth_metadata.model_dump(mode="json") if context.oauth_metadata else None
        )
        self.data["resource_metadata"] = (
            context.protected_resource_metadata.model_dump(mode="json")
            if context.protected_resource_metadata
            else None
        )
        self.data["issuer"] = context.auth_server_url

    async def get_client_info(self) -> OAuthClientInformationFull | None:
        value = self.data.get("client_info")
        return OAuthClientInformationFull.model_validate(value) if value else None

    async def set_client_info(self, client_info: OAuthClientInformationFull) -> None:
        self.data["client_info"] = client_info.model_dump(mode="json")


class BoundOAuth(OAuthClientProvider):
    def __init__(
        self,
        url: str,
        options: McpConnectionOptions,
        state: OAuthState,
        callback_url: str,
        *,
        client_secret: str | None = None,
        redirect: Callable[[str], Awaitable[None]] = no_interaction,
        callback: Callable[[], Awaitable[AuthorizationCodeResult]] | None = None,
    ) -> None:
        validate_oauth_url(url)
        validate_oauth_url(callback_url)
        metadata = OAuthClientMetadata(
            redirect_uris=[AnyUrl(callback_url)],
            client_name="OpenOctopus",
            grant_types=["authorization_code", "refresh_token"],
            response_types=["code"],
            scope=" ".join(options.scopes) or None,
            token_endpoint_auth_method=options.token_endpoint_auth_method,
        )
        if options.client_id and not state.data.get("client_info"):
            state.data["client_info"] = OAuthClientInformationFull(
                **metadata.model_dump(),
                client_id=options.client_id,
                client_secret=client_secret,
                issuer=options.issuer,
            ).model_dump(mode="json")
        super().__init__(url, metadata, state, redirect, callback)
        self.stored = state
        self.stored.provider = self
        self.expected_issuer = options.issuer

    async def _initialize(self) -> None:
        await super()._initialize()
        data = self.stored.data
        # The SDK's base initializer reloads tokens alone. Restore absolute expiry
        # and the verified issuer endpoints before it can attempt a refresh.
        self.context.token_expiry_time = data.get("expires_at")
        self.context.auth_server_url = data.get("issuer")
        self.context.oauth_metadata = (
            OAuthMetadata.model_validate(data["oauth_metadata"])
            if data.get("oauth_metadata")
            else None
        )
        self.context.protected_resource_metadata = (
            ProtectedResourceMetadata.model_validate(data["resource_metadata"])
            if data.get("resource_metadata")
            else None
        )

    def _select_authorization_server(self, advertised: list[str]) -> str:
        selected = super()._select_authorization_server(advertised)
        if self.expected_issuer and selected.rstrip("/") != self.expected_issuer.rstrip("/"):
            raise LoginRequiredError
        return selected

    async def async_auth_flow(
        self, request: httpx2.Request
    ) -> AsyncGenerator[httpx2.Request, httpx2.Response]:
        flow = super().async_auth_flow(request)
        try:
            outgoing = await anext(flow)
            while True:
                validate_oauth_url(str(outgoing.url))
                response = yield outgoing
                try:
                    outgoing = await flow.asend(response)
                except StopAsyncIteration:
                    return
        finally:
            await flow.aclose()
