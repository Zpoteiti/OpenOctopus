"""Lightweight sliding-window rate limiting for sensitive endpoints (M4).

Per-replica, in-memory, zero dependencies: every replica enforces the same
window independently, so a deployment behind N replicas admits at most N× the
configured limit — the right trade-off for brute-force/abuse slowing without a
shared store. Buckets are keyed by ``scope`` + client IP for per-IP limits, or
by ``scope`` + a hashed subject (email, user id) for per-subject limits that
hold no matter which IP the requests come from. Safe to call from sync
threadpool handlers and the event loop alike.

Client IP resolution order: ``cf-connecting-ip`` (Cloudflare sets it and strips
client-supplied copies), the first entry of ``x-forwarded-for``, then the
socket peer. Those headers are only trustworthy behind a reverse proxy that
OVERWRITES them; a deployment that exposes the server directly must front it
with one, or clients could rotate the header to sidestep the per-IP buckets.
"""

from __future__ import annotations

import hashlib
import ipaddress
import math
import threading
import time
from collections import deque
from collections.abc import Callable

from fastapi import HTTPException, Request

#: Minimum seconds reported in ``Retry-After`` (never 0 — clients would hot-loop).
_MIN_RETRY_AFTER = 1
#: Longest window any caller may use (bounds what the sweeper must keep alive).
_MAX_WINDOW_SECONDS = 24 * 3600
#: Sweep cadence in seconds; a key is reclaimed within ``window + this`` of its
#: last hit even if nobody touches its scope again.
_SWEEP_INTERVAL_SECONDS = 10.0
#: Hard cap on tracked buckets. Reaching it forces a sweep; if a flood of
#: distinct clients keeps the table full, the oldest buckets are evicted first
#: (fail-open for those clients rather than unbounded memory).
_MAX_TRACKED_KEYS = 100_000
_UNKNOWN_CLIENT = "unknown"

# ``cf-connecting-ip`` is set by Cloudflare (which strips client copies); the
# first ``x-forwarded-for`` entry is the client as seen by the first proxy.
_IP_HEADERS = ("cf-connecting-ip", "x-forwarded-for")
_MAX_IP_LENGTH = 64


def _is_valid_ip_literal(value: str) -> bool:
    """Validate IPv4 / IPv6 literals (optional brackets and IPv6 zone id)."""
    if not value or len(value) > _MAX_IP_LENGTH:
        return False
    cleaned = value[1:-1] if value.startswith("[") and value.endswith("]") else value
    host = cleaned.split("%", 1)[0]
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return False
    return True


class _Bucket:
    """One rate-limited subject: its window and the hit timestamps inside it."""

    __slots__ = ("hits", "window")

    def __init__(self, window: int) -> None:
        self.hits: deque[float] = deque()
        self.window = window


class SlidingWindowRateLimiter:
    """Sliding-window limiter: at most ``limit`` hits per ``window_seconds`` per key."""

    def __init__(self, clock: Callable[[], float] | None = None) -> None:
        """``clock`` is injectable for deterministic tests (defaults to monotonic)."""
        self._clock = clock or time.monotonic
        self._buckets: dict[str, _Bucket] = {}
        self._lock = threading.Lock()
        self._last_sweep = self._clock()

    def check(self, key: str, limit: int, window_seconds: int) -> tuple[bool, int]:
        """Record a hit for ``key``; return ``(allowed, retry_after_seconds)``.

        ``retry_after_seconds`` is ``0`` when allowed, otherwise the whole
        seconds until the oldest hit in the window expires.
        """
        if limit < 1:
            raise ValueError("limit must be >= 1")
        if not 1 <= window_seconds <= _MAX_WINDOW_SECONDS:
            raise ValueError(f"window_seconds must be in 1..{_MAX_WINDOW_SECONDS}")

        now = self._clock()
        with self._lock:
            if (
                now - self._last_sweep >= _SWEEP_INTERVAL_SECONDS
                or len(self._buckets) >= _MAX_TRACKED_KEYS
            ):
                self._sweep_locked(now)

            bucket = self._buckets.get(key)
            if bucket is None:
                bucket = _Bucket(window_seconds)
                self._buckets[key] = bucket
            else:
                bucket.window = window_seconds
            if len(self._buckets) > _MAX_TRACKED_KEYS:
                self._evict_oldest_locked()

            cutoff = now - window_seconds
            hits = bucket.hits
            while hits and hits[0] <= cutoff:
                hits.popleft()
            if len(hits) >= limit:
                oldest = hits[0] if hits else now
                retry_after = max(_MIN_RETRY_AFTER, math.ceil(oldest + window_seconds - now))
                return False, int(retry_after)
            hits.append(now)
            return True, 0

    def reset(self) -> None:
        """Forget every bucket (tests / administrative reset)."""
        with self._lock:
            self._buckets.clear()
            self._last_sweep = self._clock()

    @property
    def tracked_keys(self) -> int:
        """Number of buckets currently tracked (observability / tests)."""
        with self._lock:
            return len(self._buckets)

    def _sweep_locked(self, now: float) -> None:
        """Drop buckets whose last hit has aged out of their own window."""
        self._last_sweep = now
        stale = [
            key
            for key, bucket in self._buckets.items()
            if not bucket.hits or bucket.hits[-1] <= now - bucket.window
        ]
        for key in stale:
            del self._buckets[key]

    def _evict_oldest_locked(self) -> None:
        """Make room at the hard cap by dropping the longest-held buckets.

        ``dict`` preserves insertion order and buckets are never re-inserted on
        a hit, so the first entries are the ones first seen within this window.
        """
        for key in list(self._buckets)[: len(self._buckets) - _MAX_TRACKED_KEYS]:
            del self._buckets[key]


def client_ip(request: Request) -> str:
    """Best-effort client IP: cf-connecting-ip > first x-forwarded-for > peer.

    Header values that are not IP literals are ignored (never used as keys).
    """
    for header in _IP_HEADERS:
        raw = request.headers.get(header)
        if not raw:
            continue
        candidate = raw.split(",", 1)[0].strip()
        if _is_valid_ip_literal(candidate):
            return candidate
    client = request.client
    return client.host if client and client.host else _UNKNOWN_CLIENT


def rate_limit_key(request: Request, scope: str, extra_key: str = "") -> str:
    """Stable bucket key: ``scope:ip`` or, for a subject bucket, ``scope:hash(subject)``.

    A subject bucket (an email, a user id) deliberately does NOT include the
    client IP: its whole purpose is to bound one subject's attempts no matter
    how many IPs they come from. Callers pair it with a separate per-IP scope
    to stop address spraying. The subject is hashed so attacker-controlled
    length cannot inflate memory and no personal data is retained.
    """
    extra = extra_key.strip().lower()
    if extra:
        digest = hashlib.sha256(extra.encode("utf-8")).hexdigest()[:16]
        return f"{scope}:{digest}"
    return f"{scope}:{client_ip(request)}"


def get_rate_limiter() -> SlidingWindowRateLimiter:
    """Process-wide limiter shared by every endpoint (one instance per replica)."""
    return _LIMITER


def reset_rate_limiter() -> None:
    """Forget all buckets (used by tests between cases)."""
    _LIMITER.reset()


def enforce_rate_limit(
    request: Request,
    scope: str,
    limit: int,
    window_seconds: int,
    extra_key: str = "",
) -> None:
    """Raise ``429 rate_limited`` when ``scope`` is over budget for this client.

    No-op when ``rate_limit_enabled`` is false on the app settings (the default
    in tests, so load/concurrency suites never see synthetic 429s).
    """
    settings = getattr(request.app.state, "settings", None)
    if settings is not None and not getattr(settings, "rate_limit_enabled", True):
        return
    allowed, retry_after = _LIMITER.check(
        rate_limit_key(request, scope, extra_key), limit, window_seconds
    )
    if not allowed:
        raise HTTPException(
            status_code=429,
            detail={"error": "rate_limited", "retry_after": retry_after},
            headers={"Retry-After": str(retry_after)},
        )


_LIMITER = SlidingWindowRateLimiter()

__all__ = [
    "SlidingWindowRateLimiter",
    "client_ip",
    "enforce_rate_limit",
    "get_rate_limiter",
    "rate_limit_key",
    "reset_rate_limiter",
]
