"""Rate limiting (M4): sliding-window semantics, 429 shape, per-endpoint wiring
(login / register / register-code / forgot-password / pairing-code) and the
``rate_limit_enabled=False`` no-op.
"""

from __future__ import annotations

import uuid

import httpx
import pytest
from fastapi import FastAPI, HTTPException

from ovo_server.api.v2.auth import router as auth_router
from ovo_server.api.v2.devices import router as devices_router
from ovo_server.api.v2.teams import router as teams_router
from ovo_server.core.config import Settings
from ovo_server.core.db import Database
from ovo_server.core.nats import NatsBus
from ovo_server.services import rate_limit as rl
from ovo_server.services.rate_limit import (
    SlidingWindowRateLimiter,
    client_ip,
    enforce_rate_limit,
    rate_limit_key,
    reset_rate_limiter,
)

PASSWORD = "TestPass123!"


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture(autouse=True)
def _clean_limiter() -> None:
    """Each test starts from an empty process-wide limiter."""
    reset_rate_limiter()
    yield
    reset_rate_limiter()


# -- SlidingWindowRateLimiter unit semantics ---------------------------------------


def test_allows_up_to_limit_then_denies_with_retry_after() -> None:
    limiter = SlidingWindowRateLimiter(FakeClock())
    for _ in range(3):
        assert limiter.check("k", 3, 60) == (True, 0)
    allowed, retry_after = limiter.check("k", 3, 60)
    assert allowed is False
    assert retry_after == 60  # oldest hit is brand new -> full window


def test_window_slides_and_retry_after_counts_down() -> None:
    clock = FakeClock()
    limiter = SlidingWindowRateLimiter(clock)
    assert limiter.check("k", 2, 60) == (True, 0)  # hit at t=1000
    clock.now += 20
    assert limiter.check("k", 2, 60) == (True, 0)  # hit at t=1020
    assert limiter.check("k", 2, 60) == (False, 40)  # until the t=1000 hit expires
    clock.now += 10  # t=1030
    assert limiter.check("k", 2, 60) == (False, 30)
    clock.now += 29.5  # t=1059.5
    assert limiter.check("k", 2, 60) == (False, 1)  # rounded up, never 0
    clock.now += 1  # t=1060.5: the t=1000 hit has slid out of the window
    assert limiter.check("k", 2, 60) == (True, 0)
    assert limiter.check("k", 2, 60) == (False, 20)  # the t=1020 hit still blocks


def test_window_expiry_frees_the_bucket() -> None:
    clock = FakeClock()
    limiter = SlidingWindowRateLimiter(clock)
    assert limiter.check("k", 1, 10) == (True, 0)
    assert limiter.check("k", 1, 10)[0] is False
    clock.now += 9
    assert limiter.check("k", 1, 10)[0] is False
    clock.now += 1.01
    assert limiter.check("k", 1, 10) == (True, 0)


def test_keys_are_independent() -> None:
    limiter = SlidingWindowRateLimiter(FakeClock())
    assert limiter.check("a", 1, 60) == (True, 0)
    assert limiter.check("a", 1, 60)[0] is False
    assert limiter.check("b", 1, 60) == (True, 0)


def test_rejected_hits_do_not_extend_the_window() -> None:
    clock = FakeClock()
    limiter = SlidingWindowRateLimiter(clock)
    limiter.check("k", 1, 30)
    for _ in range(5):  # hammering while blocked must not push the expiry out
        clock.now += 1
        assert limiter.check("k", 1, 30)[0] is False
    clock.now += 25  # t = 30 since the accepted hit
    assert limiter.check("k", 1, 30) == (True, 0)


def test_sweep_reclaims_expired_buckets_and_bounds_memory() -> None:
    clock = FakeClock()
    limiter = SlidingWindowRateLimiter(clock)
    for index in range(50):
        limiter.check(f"ip-{index}", 5, 30)
    assert limiter.tracked_keys == 50
    clock.now += 31
    limiter.check("fresh", 5, 30)  # a later call triggers the periodic sweep
    assert limiter.tracked_keys <= 50
    clock.now += rl._SWEEP_INTERVAL_SECONDS  # past the sweep cadence
    limiter.check("fresh", 5, 30)
    assert limiter.tracked_keys == 1  # only the still-active bucket survives


def test_hard_cap_evicts_the_oldest_buckets_instead_of_growing() -> None:
    clock = FakeClock()
    limiter = SlidingWindowRateLimiter(clock)
    cap = rl._MAX_TRACKED_KEYS
    for index in range(cap + 25):
        limiter.check(f"flood-{index}", 5, 3600)
    assert limiter.tracked_keys == cap


def test_invalid_arguments_are_rejected() -> None:
    limiter = SlidingWindowRateLimiter(FakeClock())
    with pytest.raises(ValueError, match="limit"):
        limiter.check("k", 0, 60)
    with pytest.raises(ValueError, match="window_seconds"):
        limiter.check("k", 1, 0)
    with pytest.raises(ValueError, match="window_seconds"):
        limiter.check("k", 1, rl._MAX_WINDOW_SECONDS + 1)


def test_reset_forgets_everything() -> None:
    limiter = SlidingWindowRateLimiter(FakeClock())
    limiter.check("k", 1, 60)
    limiter.reset()
    assert limiter.tracked_keys == 0
    assert limiter.check("k", 1, 60) == (True, 0)


# -- key derivation ------------------------------------------------------------------


def test_client_ip_resolution_order() -> None:
    def request(headers: dict[str, str], peer: str | None = "10.9.9.9") -> httpx.Request:
        scope = {
            "type": "http",
            "method": "GET",
            "path": "/",
            "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()],
            "client": (peer, 1234) if peer else None,
        }
        from starlette.requests import Request

        return Request(scope)

    assert client_ip(request({})) == "10.9.9.9"
    assert client_ip(request({}, peer=None)) == "unknown"
    assert client_ip(request({"x-forwarded-for": "203.0.113.7, 10.0.0.1"})) == "203.0.113.7"
    assert client_ip(request({"cf-connecting-ip": "198.51.100.4"})) == "198.51.100.4"
    # Cloudflare wins when both are present.
    both = {"cf-connecting-ip": "198.51.100.4", "x-forwarded-for": "203.0.113.7"}
    assert client_ip(request(both)) == "198.51.100.4"
    # Garbage header values are ignored, never used as bucket keys.
    assert client_ip(request({"x-forwarded-for": "not an ip"})) == "10.9.9.9"
    assert client_ip(request({"x-forwarded-for": ","})) == "10.9.9.9"


def test_rate_limit_key_ips_vs_subject_buckets() -> None:
    from starlette.requests import Request

    def request(ip_address: str) -> Request:
        return Request(
            {
                "type": "http",
                "method": "GET",
                "path": "/",
                "headers": [(b"x-forwarded-for", ip_address.encode())],
                "client": ("10.0.0.1", 1),
            }
        )

    # Per-IP bucket: the client address IS the bucket.
    assert rate_limit_key(request("203.0.113.7"), "scope") == "scope:203.0.113.7"
    assert rate_limit_key(request("203.0.113.7"), "scope", "") == "scope:203.0.113.7"
    assert rate_limit_key(request("203.0.113.8"), "scope") == "scope:203.0.113.8"

    # Subject bucket: same subject -> same bucket from EVERY IP, and the
    # address itself is never retained (only a short hash of it).
    key = rate_limit_key(request("203.0.113.7"), "auth:login:email", "User@Example.COM")
    assert key == rate_limit_key(request("198.51.100.9"), "auth:login:email", "user@example.com")
    assert key.startswith("auth:login:email:")
    assert "user@example.com" not in key
    assert key != rate_limit_key(request("203.0.113.7"), "auth:login:email", "other@example.com")
    assert key != rate_limit_key(
        request("203.0.113.7"), "auth:forgot-password:email", "user@example.com"
    )


# -- FastAPI integration --------------------------------------------------------------


def make_app(database: Database, bus: NatsBus, **overrides: object) -> FastAPI:
    """A bare app with the REAL routers and the rate limiter switched on."""
    values: dict[str, object] = {"rate_limit_enabled": True, **overrides}
    settings = Settings(**values)  # type: ignore[arg-type]
    app = FastAPI()
    app.state.settings = settings
    app.state.database = database
    app.state.bus = bus
    for router in (auth_router, teams_router, devices_router):
        app.include_router(router, prefix="/api/v2")
    return app


def client_for(app: FastAPI) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver")


def ip(n: int) -> dict[str, str]:
    """A distinct client IP per test so buckets never bleed between tests."""
    return {"x-forwarded-for": f"203.0.113.{n}"}


async def _register(client: httpx.AsyncClient, headers: dict[str, str]) -> tuple[str, str]:
    email = f"rl-{uuid.uuid4().hex[:10]}@ovo-test.com"
    response = await client.post(
        "/api/v2/auth/register",
        json={"email": email, "password": PASSWORD, "display_name": "RL"},
        headers=headers,
    )
    assert response.status_code == 201, response.text
    body = response.json()
    return str(body["access_token"]), email


def _assert_429(response: httpx.Response, window: int) -> None:
    assert response.status_code == 429, response.text
    body = response.json()
    assert body["detail"]["error"] == "rate_limited"
    retry_after = body["detail"]["retry_after"]
    assert isinstance(retry_after, int) and 1 <= retry_after <= window
    assert response.headers["Retry-After"] == str(retry_after)


async def test_login_is_limited_per_ip_and_per_email(
    database: Database, bus: NatsBus
) -> None:
    async with client_for(make_app(database, bus)) as client:
        _token, email = await _register(client, ip(1))

        # One IP spraying 20 DIFFERENT addresses (so only the IP bucket moves).
        headers = ip(2)
        for index in range(20):
            response = await client.post(
                "/api/v2/auth/login",
                json={"email": f"missing-{index}@ovo-test.com", "password": "wrong"},
                headers=headers,
            )
            assert response.status_code == 401, response.text
        _assert_429(
            await client.post(
                "/api/v2/auth/login",
                json={"email": "missing-final@ovo-test.com", "password": "wrong"},
                headers=headers,
            ),
            60,
        )

        # Same email from many fresh IPs: the per-email bucket trips at 10.
        for index in range(10):
            response = await client.post(
                "/api/v2/auth/login",
                json={"email": email, "password": "wrong"},
                headers=ip(50 + index),
            )
            assert response.status_code == 401, response.text
        _assert_429(
            await client.post(
                "/api/v2/auth/login",
                json={"email": email, "password": PASSWORD},  # even valid credentials
                headers=ip(80),
            ),
            60,
        )
        # A different email from yet another IP is unaffected.
        other = await client.post(
            "/api/v2/auth/login",
            json={"email": "nobody-else@ovo-test.com", "password": "wrong"},
            headers=ip(81),
        )
        assert other.status_code == 401


async def test_register_is_limited_per_ip(database: Database, bus: NatsBus) -> None:
    async with client_for(make_app(database, bus)) as client:
        headers = ip(3)
        for _ in range(10):
            await _register(client, headers)
        response = await client.post(
            "/api/v2/auth/register",
            json={
                "email": f"rl-{uuid.uuid4().hex[:10]}@ovo-test.com",
                "password": PASSWORD,
                "display_name": "RL",
            },
            headers=headers,
        )
        _assert_429(response, 300)


async def test_register_code_is_limited_per_ip_and_per_email(
    database: Database, bus: NatsBus
) -> None:
    async with client_for(make_app(database, bus)) as client:
        # One IP requesting codes for 5 DIFFERENT addresses (per-email limit 3
        # must not pre-empt the per-IP limit of 5).
        headers = ip(4)
        for index in range(5):
            response = await client.post(
                "/api/v2/auth/register/send-code",
                json={"email": f"rl-{index}-{uuid.uuid4().hex[:8]}@ovo-test.com"},
                headers=headers,
            )
            assert response.status_code == 200, response.text
        _assert_429(
            await client.post(
                "/api/v2/auth/register/send-code",
                json={"email": f"other-{uuid.uuid4().hex[:6]}@ovo-test.com"},
                headers=headers,
            ),
            300,
        )

        # Per-email bucket: 3 requests, each from a fresh IP, then blocked.
        target = f"rl-{uuid.uuid4().hex[:10]}@ovo-test.com"
        for index in range(3):
            response = await client.post(
                "/api/v2/auth/register/send-code", json={"email": target}, headers=ip(100 + index)
            )
            assert response.status_code == 200, response.text
        _assert_429(
            await client.post(
                "/api/v2/auth/register/send-code", json={"email": target}, headers=ip(120)
            ),
            300,
        )


async def test_forgot_password_is_limited_per_ip_and_per_email(
    database: Database, bus: NatsBus
) -> None:
    async with client_for(make_app(database, bus)) as client:
        headers = ip(5)
        for _ in range(5):
            response = await client.post(
                "/api/v2/auth/forgot-password",
                json={"email": f"rl-{uuid.uuid4().hex[:10]}@ovo-test.com"},
                headers=headers,
            )
            assert response.status_code == 202, response.text
        _assert_429(
            await client.post(
                "/api/v2/auth/forgot-password",
                json={"email": "anyone@ovo-test.com"},
                headers=headers,
            ),
            300,
        )

        target = f"rl-{uuid.uuid4().hex[:10]}@ovo-test.com"
        for index in range(3):
            response = await client.post(
                "/api/v2/auth/forgot-password", json={"email": target}, headers=ip(130 + index)
            )
            assert response.status_code == 202, response.text
        _assert_429(
            await client.post(
                "/api/v2/auth/forgot-password", json={"email": target}, headers=ip(140)
            ),
            300,
        )


async def test_pairing_code_is_limited_per_ip_and_per_user(
    database: Database, bus: NatsBus
) -> None:
    async with client_for(make_app(database, bus)) as client:
        token, _ = await _register(client, ip(6))
        auth = {**ip(7), "Authorization": f"Bearer {token}"}
        space = await client.get("/api/v2/teams/me/space", headers=auth)
        assert space.status_code == 200, space.text
        team_id = space.json()["id"]
        url = f"/api/v2/teams/{team_id}/devices/pairing-codes"

        for _ in range(20):
            response = await client.post(url, headers=auth)
            assert response.status_code == 201, response.text
        _assert_429(await client.post(url, headers=auth), 60)

        # Same user from a fresh IP: still blocked by the per-user bucket.
        _assert_429(
            await client.post(url, headers={**auth, "x-forwarded-for": "203.0.113.9"}), 60
        )


async def test_pairing_code_limit_requires_authentication_first(
    database: Database, bus: NatsBus
) -> None:
    async with client_for(make_app(database, bus)) as client:
        headers = ip(61)
        for _ in range(25):  # far past the limit, but never authenticated
            response = await client.post(
                "/api/v2/teams/00000000-0000-0000-0000-000000000000/devices/pairing-codes",
                headers=headers,
            )
            assert response.status_code == 401, response.text


async def test_rate_limit_is_a_noop_when_disabled(database: Database, bus: NatsBus) -> None:
    async with client_for(make_app(database, bus, rate_limit_enabled=False)) as client:
        _token, email = await _register(client, ip(10))
        for _ in range(30):  # > 20 per IP and > 10 per email
            response = await client.post(
                "/api/v2/auth/login", json={"email": email, "password": "wrong"}, headers=ip(11)
            )
            assert response.status_code == 401, response.text
        for _ in range(12):  # > 10 per IP
            await _register(client, ip(12))
        assert rl.get_rate_limiter().tracked_keys == 0  # nothing was even recorded


async def test_enforce_rate_limit_without_app_settings_still_limits() -> None:
    """Apps that never installed ``app.state.settings`` get the default (on)."""
    from starlette.requests import Request

    def request() -> Request:
        return Request(
            {
                "type": "http",
                "method": "GET",
                "path": "/",
                "headers": [],
                "client": ("127.0.0.1", 1),
                "app": FastAPI(),
            }
        )

    enforce_rate_limit(request(), "bare", 2, 60)
    enforce_rate_limit(request(), "bare", 2, 60)
    with pytest.raises(HTTPException) as excinfo:
        enforce_rate_limit(request(), "bare", 2, 60)
    assert excinfo.value.status_code == 429
    assert excinfo.value.headers == {"Retry-After": "60"}
