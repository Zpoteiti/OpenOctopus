from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from openctopus_server.api.channels import (
    get_channel_credential_validator,
    get_channel_runtime,
)
from openctopus_server.channels.adapters.dingtalk import DingTalkCredentialValidator
from openctopus_server.channels.types import ExternalChannel
from openctopus_server.db.models import DingTalkConfig, DiscordConfig
from openctopus_server.errors.exceptions import ConfigError
from openctopus_server.services import channels
from openctopus_server.services.channels import (
    SINGLETON_BOT_ROW_ID,
    ChannelConfigPatch,
    ChannelCredentialsInvalidError,
    ChannelCredentialsUnverifiedError,
    ChannelRuntimeSnapshot,
    SanitizedChannelError,
    ValidatedBotIdentity,
)


class _Validator:
    def __init__(self) -> None:
        self.discord: dict[str, ValidatedBotIdentity | Exception] = {}
        self.dingtalk: dict[tuple[str, str], ValidatedBotIdentity | Exception] = {}
        self.calls: list[tuple[object, ...]] = []
        self.transaction_probe: Any = None

    async def validate_discord(self, bot_token: str) -> ValidatedBotIdentity:
        self.calls.append(("discord", bot_token))
        if self.transaction_probe is not None:
            self.transaction_probe()
        result = self.discord[bot_token]
        if isinstance(result, Exception):
            raise result
        return result

    async def validate_dingtalk(
        self,
        client_id: str,
        client_secret: str,
    ) -> ValidatedBotIdentity:
        self.calls.append(("dingtalk", client_id, client_secret))
        if self.transaction_probe is not None:
            self.transaction_probe()
        result = self.dingtalk[(client_id, client_secret)]
        if isinstance(result, Exception):
            raise result
        return result


class _Runtime:
    def __init__(self, engine: AsyncEngine) -> None:
        self.engine = engine
        self.apply_calls: list[ExternalChannel] = []
        self.remove_calls: list[ExternalChannel] = []
        self.statuses: dict[ExternalChannel, ChannelRuntimeSnapshot] = {}
        self.fail_apply = False
        self.fail_remove = False

    def status(self, channel: ExternalChannel) -> ChannelRuntimeSnapshot | None:
        return self.statuses.get(channel)

    async def apply(self, channel: ExternalChannel) -> None:
        async with AsyncSession(self.engine, expire_on_commit=False) as db:
            if channel == "discord":
                row = await db.get(DiscordConfig, SINGLETON_BOT_ROW_ID)
            else:
                row = await db.get(DingTalkConfig, SINGLETON_BOT_ROW_ID)
            assert row is not None, "runtime apply must observe the committed config"
        self.apply_calls.append(channel)
        if self.fail_apply:
            raise RuntimeError("raw secret must not escape")
        self.statuses[channel] = ChannelRuntimeSnapshot(state="ready")

    async def remove(self, channel: ExternalChannel) -> None:
        model = DiscordConfig if channel == "discord" else DingTalkConfig
        async with AsyncSession(self.engine, expire_on_commit=False) as db:
            row = await db.get(model, SINGLETON_BOT_ROW_ID)
        assert row is None, "runtime remove must run after the delete commit"
        self.remove_calls.append(channel)
        if self.fail_remove:
            raise RuntimeError("stop failed")
        self.statuses.pop(channel, None)


class _BlockingRuntime(_Runtime):
    def __init__(self, engine: AsyncEngine) -> None:
        super().__init__(engine)
        self.apply_entered = asyncio.Event()
        self.release_apply = asyncio.Event()
        self.apply_completed = asyncio.Event()
        self.remove_entered = asyncio.Event()
        self.release_remove = asyncio.Event()
        self.remove_completed = asyncio.Event()

    async def apply(self, channel: ExternalChannel) -> None:
        self.apply_entered.set()
        await self.release_apply.wait()
        await super().apply(channel)
        self.apply_completed.set()

    async def remove(self, channel: ExternalChannel) -> None:
        self.remove_entered.set()
        await self.release_remove.wait()
        await super().remove(channel)
        self.remove_completed.set()


class _ConcurrentDingTalkValidator:
    def __init__(self, engine: AsyncEngine) -> None:
        self.engine = engine
        self.calls: list[tuple[str, str]] = []
        self.mutated = False

    async def validate_discord(self, bot_token: str) -> ValidatedBotIdentity:
        raise AssertionError(f"unexpected Discord validation: {bot_token}")

    async def validate_dingtalk(
        self,
        client_id: str,
        client_secret: str,
    ) -> ValidatedBotIdentity:
        self.calls.append((client_id, client_secret))
        if not self.mutated:
            self.mutated = True
            async with AsyncSession(self.engine) as db:
                row = await db.get(DingTalkConfig, SINGLETON_BOT_ROW_ID)
                assert row is not None
                row.client_secret = "secret-2"
                row.revision += 1
                await db.commit()
        return _identity(client_id)


def _identity(identity_id: str, *, name: str = "Bob") -> ValidatedBotIdentity:
    return ValidatedBotIdentity(
        identity_id=identity_id,
        bot_user_id=f"user-{identity_id}",
        display_name=name,
        avatar_url=f"https://cdn.example/{identity_id}.png",
    )


def _install(test_app: FastAPI, validator: _Validator, runtime: _Runtime) -> None:
    test_app.dependency_overrides[get_channel_credential_validator] = lambda: validator
    test_app.dependency_overrides[get_channel_runtime] = lambda: runtime


def _assert_no_transaction(db: AsyncSession) -> None:
    assert db.in_transaction() is False


async def test_get_is_fixed_shape_and_patch_is_strict_and_admin_only(
    user_client: AsyncClient,
    admin_client: AsyncClient,
    test_app: FastAPI,
    pg_engine: AsyncEngine,
) -> None:
    del user_client
    _install(test_app, _Validator(), _Runtime(pg_engine))

    # admin_client is logged in most recently via the fixture, check manage flag
    admin_get = await admin_client.get("/api/channels")
    assert admin_get.status_code == 200
    assert admin_get.json() == [
        {
            "channel": "discord",
            "configured": False,
            "state": "stopped",
            "can_manage": True,
            "bot": None,
            "oauth_configured": False,
            "credential_hint": None,
            "last_error": None,
        },
        {
            "channel": "dingtalk",
            "configured": False,
            "state": "stopped",
            "can_manage": True,
            "bot": None,
            "oauth_configured": False,
            "credential_hint": None,
            "last_error": None,
        },
    ]

    assert (
        await admin_client.patch(
            "/api/channels/discord",
            json={"bot_token": "token", "unknown": True},
        )
    ).status_code == 400
    assert (
        await admin_client.patch(
            "/api/channels/discord",
            json={"clear_oauth": True, "oauth_client_secret": "s"},
        )
    ).status_code == 400
    assert (
        await admin_client.patch(
            "/api/channels/dingtalk",
            json={"client_id": "client-only"},
        )
    ).status_code == 400

    # Non-admin user sees can_manage=False and gets 403 on mutations
    await admin_client.post(
        "/api/auth/login",
        json={"email": "user@test.com", "password": "testpassword"},
    )
    user_get = await admin_client.get("/api/channels")
    assert user_get.status_code == 200
    assert [row["can_manage"] for row in user_get.json()] == [False, False]
    assert (
        await admin_client.patch(
            "/api/channels/discord",
            json={"bot_token": "token"},
        )
    ).status_code == 403
    assert (await admin_client.delete("/api/channels/discord")).status_code == 403


async def test_discord_create_never_returns_secret_and_applies_org_runtime(
    admin_client: AsyncClient,
    test_app: FastAPI,
    pg_engine: AsyncEngine,
) -> None:
    validator = _Validator()
    validator.discord["super-secret-token"] = _identity("application-1")
    runtime = _Runtime(pg_engine)
    _install(test_app, validator, runtime)

    created = await admin_client.patch(
        "/api/channels/discord",
        json={
            "bot_token": "super-secret-token",
            "oauth_client_secret": "oauth-super-secret",
        },
    )

    assert created.status_code == 200
    body = created.json()
    assert body["state"] == "ready"
    assert body["can_manage"] is True
    assert body["oauth_configured"] is True
    assert body["bot"] == {
        "id": "application-1",
        "name": "Bob",
        "avatar_url": "https://cdn.example/application-1.png",
    }
    assert body["credential_hint"] == "Configured"
    assert "super-secret-token" not in created.text
    assert "oauth-super-secret" not in created.text
    assert "suffix" not in created.text
    assert "hash" not in created.text

    async with AsyncSession(pg_engine) as db:
        row = await db.get(DiscordConfig, SINGLETON_BOT_ROW_ID)
    assert row is not None
    assert row.bot_token == "super-secret-token"
    assert row.oauth_client_id == "application-1"
    assert row.oauth_client_secret == "oauth-super-secret"
    assert runtime.apply_calls == ["discord"]

    listed = await admin_client.get("/api/channels")
    discord = listed.json()[0]
    assert discord["configured"] is True
    assert discord["oauth_configured"] is True
    assert "super-secret-token" not in listed.text
    assert "oauth-super-secret" not in listed.text


async def test_validation_is_outside_transaction_and_failures_preserve_old_value(
    pg_engine: AsyncEngine,
) -> None:
    async with AsyncSession(pg_engine, expire_on_commit=False) as db:
        validator = _Validator()
        validator.discord["old-token"] = _identity("application-1")
        validator.transaction_probe = lambda: _assert_no_transaction(db)
        runtime = _Runtime(pg_engine)
        await channels.patch_config(
            db,
            channel="discord",
            patch=ChannelConfigPatch(bot_token="old-token"),
            validator=validator,
            runtime=runtime,
        )

        validator.discord["bad-token"] = ChannelCredentialsInvalidError()
        try:
            await channels.patch_config(
                db,
                channel="discord",
                patch=ChannelConfigPatch(bot_token="bad-token"),
                validator=validator,
                runtime=runtime,
            )
        except ConfigError as exc:
            assert exc.code.value == "channel_credentials_invalid"
        else:
            raise AssertionError("invalid credentials must fail")

        validator.discord["offline-token"] = ChannelCredentialsUnverifiedError()
        try:
            await channels.patch_config(
                db,
                channel="discord",
                patch=ChannelConfigPatch(bot_token="offline-token"),
                validator=validator,
                runtime=runtime,
            )
        except ConfigError as exc:
            assert exc.code.value == "channel_credentials_unverified"
        else:
            raise AssertionError("unverified credentials must fail")

    async with AsyncSession(pg_engine) as db:
        row = await db.get(DiscordConfig, SINGLETON_BOT_ROW_ID)
    assert row is not None
    assert row.bot_token == "old-token"
    assert len(runtime.apply_calls) == 1


async def test_credential_failures_have_stable_http_statuses(
    admin_client: AsyncClient,
    test_app: FastAPI,
    pg_engine: AsyncEngine,
) -> None:
    validator = _Validator()
    validator.discord["bad-token"] = ChannelCredentialsInvalidError()
    validator.discord["offline-token"] = TimeoutError()
    _install(test_app, validator, _Runtime(pg_engine))

    invalid = await admin_client.patch(
        "/api/channels/discord",
        json={"bot_token": "bad-token"},
    )
    unavailable = await admin_client.patch(
        "/api/channels/discord",
        json={"bot_token": "offline-token"},
    )

    assert invalid.status_code == 400
    assert invalid.json()["code"] == "channel_credentials_invalid"
    assert unavailable.status_code == 503
    assert unavailable.json()["code"] == "channel_credentials_unverified"


async def test_same_identity_rotation_preserves_binding_generation_and_replacement_rotates_it(
    admin_client: AsyncClient,
    test_app: FastAPI,
    pg_engine: AsyncEngine,
) -> None:
    validator = _Validator()
    validator.discord["token-1"] = _identity("application-1")
    validator.discord["token-2"] = _identity("application-1", name="Bob 2")
    validator.discord["token-new-bot"] = _identity("application-2")
    runtime = _Runtime(pg_engine)
    _install(test_app, validator, runtime)
    await admin_client.patch(
        "/api/channels/discord",
        json={"bot_token": "token-1"},
    )
    async with AsyncSession(pg_engine, expire_on_commit=False) as db:
        row = await db.get(DiscordConfig, SINGLETON_BOT_ROW_ID)
        assert row is not None
        old_generation = row.binding_generation

    rotated = await admin_client.patch(
        "/api/channels/discord",
        json={"bot_token": "token-2"},
    )
    assert rotated.status_code == 200
    assert rotated.json()["bot"]["name"] == "Bob 2"
    async with AsyncSession(pg_engine) as db:
        same = await db.get(DiscordConfig, SINGLETON_BOT_ROW_ID)
    assert same is not None
    assert same.binding_generation == old_generation

    replaced = await admin_client.patch(
        "/api/channels/discord",
        json={"bot_token": "token-new-bot"},
    )
    assert replaced.status_code == 200
    async with AsyncSession(pg_engine) as db:
        changed = await db.get(DiscordConfig, SINGLETON_BOT_ROW_ID)
    assert changed is not None
    assert changed.binding_generation != old_generation


async def test_dingtalk_partial_rotation_and_oauth_update_without_revalidation(
    admin_client: AsyncClient,
    test_app: FastAPI,
    pg_engine: AsyncEngine,
) -> None:
    validator = _Validator()
    validator.dingtalk[("client-1", "secret-1")] = _identity("client-1")
    validator.dingtalk[("client-1", "secret-2")] = _identity("client-1")
    runtime = _Runtime(pg_engine)
    _install(test_app, validator, runtime)
    await admin_client.patch(
        "/api/channels/dingtalk",
        json={"client_id": "client-1", "client_secret": "secret-1"},
    )

    rotated = await admin_client.patch(
        "/api/channels/dingtalk",
        json={"client_secret": "secret-2"},
    )
    oauth_only = await admin_client.patch(
        "/api/channels/dingtalk",
        json={"oauth_client_id": "oauth-dt", "oauth_client_secret": "oauth-secret"},
    )
    cleared = await admin_client.patch(
        "/api/channels/dingtalk",
        json={"clear_oauth": True},
    )

    assert rotated.status_code == 200
    assert oauth_only.status_code == 200
    assert oauth_only.json()["oauth_configured"] is True
    assert cleared.status_code == 200
    assert cleared.json()["oauth_configured"] is False
    assert validator.calls == [
        ("dingtalk", "client-1", "secret-1"),
        ("dingtalk", "client-1", "secret-2"),
    ]


async def test_dingtalk_validator_profile_without_name_is_saved_and_returned(
    admin_client: AsyncClient,
    test_app: FastAPI,
    pg_engine: AsyncEngine,
) -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"accessToken": "temporary", "expireIn": 7200},
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        validator = DingTalkCredentialValidator(http_client=client)
        test_app.dependency_overrides[get_channel_credential_validator] = (
            lambda: validator
        )
        test_app.dependency_overrides[get_channel_runtime] = lambda: _Runtime(
            pg_engine
        )

        created = await admin_client.patch(
            "/api/channels/dingtalk",
            json={"client_id": "client-1", "client_secret": "secret-1"},
        )

    assert created.status_code == 200
    assert created.json()["bot"] == {
        "id": "client-1",
        "name": None,
        "avatar_url": None,
    }
    async with AsyncSession(pg_engine) as db:
        row = await db.get(DingTalkConfig, SINGLETON_BOT_ROW_ID)
    assert row is not None
    assert row.client_id == "client-1"
    assert row.bot_user_id == "client-1"
    assert row.bot_display_name is None


async def test_partial_credential_update_revalidates_after_revision_change(
    pg_engine: AsyncEngine,
) -> None:
    initial_validator = _Validator()
    initial_validator.dingtalk[("client-1", "secret-1")] = _identity("client-1")
    runtime = _Runtime(pg_engine)
    async with AsyncSession(pg_engine) as db:
        await channels.patch_config(
            db,
            channel="dingtalk",
            patch=ChannelConfigPatch(client_id="client-1", client_secret="secret-1"),
            validator=initial_validator,
            runtime=runtime,
        )

    validator = _ConcurrentDingTalkValidator(pg_engine)
    async with AsyncSession(pg_engine) as db:
        await channels.patch_config(
            db,
            channel="dingtalk",
            patch=ChannelConfigPatch(client_id="client-2"),
            validator=validator,
            runtime=runtime,
        )

    async with AsyncSession(pg_engine) as db:
        row = await db.get(DingTalkConfig, SINGLETON_BOT_ROW_ID)
    assert row is not None
    assert (row.client_id, row.client_secret) == ("client-2", "secret-2")
    assert validator.calls == [
        ("client-2", "secret-1"),
        ("client-2", "secret-2"),
    ]


async def test_runtime_failure_is_degraded_and_delete_still_commits(
    admin_client: AsyncClient,
    test_app: FastAPI,
    pg_engine: AsyncEngine,
) -> None:
    validator = _Validator()
    validator.discord["token"] = _identity("application-1")
    runtime = _Runtime(pg_engine)
    runtime.fail_apply = True
    _install(test_app, validator, runtime)

    response = await admin_client.patch(
        "/api/channels/discord",
        json={"bot_token": "token"},
    )

    assert response.status_code == 200
    assert response.json()["state"] == "degraded"
    assert response.json()["last_error"]["code"] == "channel_runtime_unavailable"
    assert "raw secret" not in response.text
    async with AsyncSession(pg_engine) as db:
        assert await db.get(DiscordConfig, SINGLETON_BOT_ROW_ID) is not None

    runtime.fail_remove = True
    deleted = await admin_client.delete("/api/channels/discord")
    assert deleted.status_code == 204
    async with AsyncSession(pg_engine) as db:
        assert await db.get(DiscordConfig, SINGLETON_BOT_ROW_ID) is None
    assert runtime.remove_calls == ["discord"]


async def test_committed_patch_finishes_runtime_apply_before_cancellation(
    pg_engine: AsyncEngine,
) -> None:
    validator = _Validator()
    validator.discord["token"] = _identity("application-1")
    runtime = _BlockingRuntime(pg_engine)
    async with AsyncSession(pg_engine) as db:
        task = asyncio.create_task(
            channels.patch_config(
                db,
                channel="discord",
                patch=ChannelConfigPatch(bot_token="token"),
                validator=validator,
                runtime=runtime,
            )
        )
        await runtime.apply_entered.wait()
        async with AsyncSession(pg_engine) as probe:
            assert await probe.get(DiscordConfig, SINGLETON_BOT_ROW_ID) is not None

        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
        runtime.release_apply.set()
        with pytest.raises(asyncio.CancelledError):
            await task

    assert runtime.apply_completed.is_set()
    assert runtime.apply_calls == ["discord"]


async def test_committed_delete_finishes_runtime_remove_before_cancellation(
    pg_engine: AsyncEngine,
) -> None:
    validator = _Validator()
    validator.discord["token"] = _identity("application-1")
    setup_runtime = _Runtime(pg_engine)
    async with AsyncSession(pg_engine) as db:
        await channels.patch_config(
            db,
            channel="discord",
            patch=ChannelConfigPatch(bot_token="token"),
            validator=validator,
            runtime=setup_runtime,
        )

    runtime = _BlockingRuntime(pg_engine)
    async with AsyncSession(pg_engine) as db:
        task = asyncio.create_task(
            channels.delete_config(
                db,
                channel="discord",
                runtime=runtime,
            )
        )
        await runtime.remove_entered.wait()
        async with AsyncSession(pg_engine) as probe:
            assert await probe.get(DiscordConfig, SINGLETON_BOT_ROW_ID) is None

        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
        runtime.release_remove.set()
        with pytest.raises(asyncio.CancelledError):
            await task

    assert runtime.remove_completed.is_set()
    assert runtime.remove_calls == ["discord"]


def test_runtime_error_contract_is_bounded() -> None:
    error = SanitizedChannelError(
        code="channel_error",
        message="safe",
        at=datetime.now(UTC),
    )
    snapshot = ChannelRuntimeSnapshot(state="degraded", last_error=error)
    assert snapshot.last_error == error
