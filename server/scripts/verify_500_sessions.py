#!/usr/bin/env python3
"""500-concurrent-session full-stack load, soak, and SIGKILL crash-recovery verifier.

Spins up:
  1. An isolated ephemeral PostgreSQL database on the local Postgres instance.
  2. A lightweight async OpenAI-compatible SSE streaming mock LLM server
     (supporting normal streaming turns, real ``list_dir`` tool-call round-trips,
     and slow streaming turns for SIGKILL recovery).
  3. The real production ``openctopus_server.main`` Uvicorn process connected
     to PostgreSQL + RustFS.

Then executes:
  - Wave 1: 500 concurrent streaming sessions (450 text + 50 tool-call turns)
    across 50 users while continuously polling ``GET /api/admin/runtime-metrics``.
  - Wave 2: 500 concurrent streaming sessions (450 normal + 50 mid-stream
    cancellations) to prove flat RSS across waves and zero resource leaks.
  - Phase 3: SIGKILL (``kill -9``) while 10 durable turns are actively streaming,
    restart the server against the same DB, and assert zero stuck ``turn_runs``
    plus clean follow-up turns on the recovered session.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any
from urllib.parse import urlparse
from uuid import UUID, uuid4

import asyncpg
import httpx
import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import StreamingResponse
from sqlalchemy.ext.asyncio import create_async_engine

# Ensure server/src is importable when invoked directly.
_SERVER_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_SERVER_SRC) not in sys.path:
    sys.path.insert(0, str(_SERVER_SRC))

from openctopus_server.db.base import Base  # noqa: E402


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _build_mock_llm_app(slow_enabled: list[bool]) -> FastAPI:
    """Async OpenAI-compatible SSE streaming mock LLM server."""
    app = FastAPI()

    @app.get("/v1/models")
    async def list_models() -> dict[str, Any]:
        return {"object": "list", "data": [{"id": "mock-gpt", "object": "model"}]}

    @app.post("/v1/chat/completions", response_model=None)
    async def chat_completions(request: Request) -> Any:
        body = await request.json()
        messages = body.get("messages", [])
        model = body.get("model", "mock-gpt")
        if not body.get("stream", False):
            return {
                "id": f"chatcmpl-{uuid4().hex[:16]}",
                "object": "chat.completion",
                "created": int(time.time()),
                "model": model,
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "ok"},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7},
            }
        has_tool_result = any(m.get("role") == "tool" for m in messages)
        last_user_text = ""
        for msg in reversed(messages):
            if msg.get("role") == "user":
                content = msg.get("content", "")
                if isinstance(content, str):
                    last_user_text = content
                elif isinstance(content, list):
                    last_user_text = " ".join(
                        p.get("text", "") for p in content if isinstance(p, dict)
                    )
                break

        chat_id = f"chatcmpl-{uuid4().hex[:16]}"
        created = int(time.time())

        def sse(payload: dict[str, Any]) -> bytes:
            return f"data: {json.dumps(payload)}\n\n".encode()

        async def stream_response() -> AsyncIterator[bytes]:
            if "[SLOW]" in last_user_text and slow_enabled[0]:
                # Hold stream open across multiple seconds so SIGKILL hits mid-turn.
                yield sse(
                    {
                        "id": chat_id,
                        "object": "chat.completion.chunk",
                        "created": created,
                        "model": model,
                        "choices": [
                            {
                                "index": 0,
                                "delta": {"role": "assistant", "content": "slow-start "},
                                "finish_reason": None,
                            }
                        ],
                    }
                )
                for idx in range(25):
                    await asyncio.sleep(0.3)
                    yield sse(
                        {
                            "id": chat_id,
                            "object": "chat.completion.chunk",
                            "created": created,
                            "model": model,
                            "choices": [
                                {
                                    "index": 0,
                                    "delta": {"content": f"tick-{idx} "},
                                    "finish_reason": None,
                                }
                            ],
                        }
                    )
                yield sse(
                    {
                        "id": chat_id,
                        "object": "chat.completion.chunk",
                        "created": created,
                        "model": model,
                        "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                        "usage": {"prompt_tokens": 20, "completion_tokens": 30, "total_tokens": 50},
                    }
                )
                yield b"data: [DONE]\n\n"
                return

            if "[TOOL]" in last_user_text and not has_tool_result:
                # Emit a real tool call to built-in workspace tool `list_dir`.
                await asyncio.sleep(0.05)
                tool_call_id = f"call_{uuid4().hex[:12]}"
                yield sse(
                    {
                        "id": chat_id,
                        "object": "chat.completion.chunk",
                        "created": created,
                        "model": model,
                        "choices": [
                            {
                                "index": 0,
                                "delta": {
                                    "role": "assistant",
                                    "content": None,
                                    "tool_calls": [
                                        {
                                            "index": 0,
                                            "id": tool_call_id,
                                            "type": "function",
                                            "function": {
                                                "name": "list_dir",
                                                "arguments": '{"path": "."}',
                                            },
                                        }
                                    ],
                                },
                                "finish_reason": None,
                            }
                        ],
                    }
                )
                yield sse(
                    {
                        "id": chat_id,
                        "object": "chat.completion.chunk",
                        "created": created,
                        "model": model,
                        "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}],
                        "usage": {"prompt_tokens": 25, "completion_tokens": 12, "total_tokens": 37},
                    }
                )
                yield b"data: [DONE]\n\n"
                return

            # Normal streaming response (~0.45s total so all 500 overlap simultaneously!)
            tokens = ["Hello ", "from ", "pure-async ", "OpenOctopus ", "load ", "verifier!"]
            for idx, tok in enumerate(tokens):
                await asyncio.sleep(0.08)
                delta: dict[str, Any] = {"content": tok}
                if idx == 0:
                    delta["role"] = "assistant"
                yield sse(
                    {
                        "id": chat_id,
                        "object": "chat.completion.chunk",
                        "created": created,
                        "model": model,
                        "choices": [{"index": 0, "delta": delta, "finish_reason": None}],
                    }
                )
            yield sse(
                {
                    "id": chat_id,
                    "object": "chat.completion.chunk",
                    "created": created,
                    "model": model,
                    "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 30, "completion_tokens": 18, "total_tokens": 48},
                }
            )
            yield b"data: [DONE]\n\n"

        return StreamingResponse(stream_response(), media_type="text/event-stream")

    return app


async def _start_mock_llm(
    slow_enabled: list[bool],
) -> tuple[uvicorn.Server, asyncio.Task[None], str]:
    port = _free_port()
    config = uvicorn.Config(
        _build_mock_llm_app(slow_enabled),
        host="127.0.0.1",
        port=port,
        log_level="error",
        access_log=False,
        limit_concurrency=2000,
        backlog=2048,
    )
    server = uvicorn.Server(config)
    task = asyncio.create_task(server.serve())
    while not server.started:
        if task.done():
            raise RuntimeError("Mock LLM server exited early")
        await asyncio.sleep(0.02)
    return server, task, f"http://127.0.0.1:{port}"


async def _start_converter_sidecar() -> tuple[uvicorn.Server, asyncio.Task[None], str]:
    """Run the isolated converter sidecar ASGI app on a localhost port (like compose.yaml)."""
    from openoctopus_converter.app import app as converter_app

    port = _free_port()
    config = uvicorn.Config(
        converter_app,
        host="127.0.0.1",
        port=port,
        log_level="error",
        access_log=False,
    )
    server = uvicorn.Server(config)
    task = asyncio.create_task(server.serve())
    while not server.started:
        if task.done():
            raise RuntimeError("Converter sidecar exited early")
        await asyncio.sleep(0.02)
    return server, task, f"http://127.0.0.1:{port}"


def _spawn_openoctopus_server(
    *,
    port: int,
    database_url: str,
    storage_endpoint: str,
    storage_access_key: str,
    storage_secret_key: str,
    converter_url: str,
    admin_token: str,
    jwt_secret: str,
    log_file: Any,
) -> subprocess.Popen[bytes]:
    env = os.environ.copy()
    env.update(
        {
            "UV_THREADPOOL_SIZE": "2",
            "OPENOCTOPUS_DATABASE_URL": database_url,
            "OPENOCTOPUS_DATABASE_POOL_SIZE": "20",
            "OPENOCTOPUS_DATABASE_MAX_OVERFLOW": "30",
            "OPENOCTOPUS_DATABASE_POOL_TIMEOUT": "30",
            "OPENOCTOPUS_DATABASE_POOL_PRE_PING": "true",
            "OPENOCTOPUS_HOST": "127.0.0.1",
            "OPENOCTOPUS_PORT": str(port),
            "OPENOCTOPUS_JWT_SECRET": jwt_secret,
            "OPENOCTOPUS_COOKIE_SECURE": "false",
            "OPENOCTOPUS_ADMIN_TOKEN": admin_token,
            "OPENOCTOPUS_OBJECT_STORAGE_ENDPOINT": storage_endpoint,
            "OPENOCTOPUS_OBJECT_STORAGE_BUCKET": "openoctopus",
            "OPENOCTOPUS_OBJECT_STORAGE_REGION": "us-east-1",
            "OPENOCTOPUS_OBJECT_STORAGE_ACCESS_KEY": storage_access_key,
            "OPENOCTOPUS_OBJECT_STORAGE_SECRET_KEY": storage_secret_key,
            "OPENOCTOPUS_CHAT_CONTEXT_MAX_CONCURRENCY": "512",
            "OPENOCTOPUS_CHAT_CONTEXT_MAX_CONCURRENCY_PER_USER": "32",
            "OPENOCTOPUS_CONVERTER_URL": converter_url,
        }
    )
    server_dir = Path(__file__).resolve().parents[1]
    return subprocess.Popen(
        [sys.executable, "-m", "openctopus_server.main"],
        cwd=str(server_dir),
        env=env,
        stdout=log_file,
        stderr=subprocess.STDOUT,
    )


async def _wait_healthy(
    client: httpx.AsyncClient,
    proc: subprocess.Popen[bytes],
    log_file: Any,
    *,
    timeout: float = 30.0,
) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            log_file.flush()
            log_file.seek(0)
            tail = log_file.read().decode(errors="replace")[-2000:]
            raise RuntimeError(f"Server exited early (rc={proc.returncode}):\n{tail}")
        try:
            r = await client.get("/health", timeout=2.0)
            if r.status_code == 200:
                return
        except httpx.HTTPError:
            pass
        await asyncio.sleep(0.1)
    raise TimeoutError("Server did not become healthy in time")


async def _stop_process(proc: subprocess.Popen[bytes]) -> None:
    if proc.poll() is not None:
        return
    proc.terminate()
    try:
        await asyncio.to_thread(proc.wait, 10)
    except subprocess.TimeoutExpired:
        proc.kill()
        await asyncio.to_thread(proc.wait, 5)


async def _create_ephemeral_db(admin_dsn: str, db_name: str) -> str:
    conn = await asyncpg.connect(admin_dsn)
    try:
        await conn.execute(f'CREATE DATABASE "{db_name}"')
    finally:
        await conn.close()
    parsed = urlparse(admin_dsn)
    async_url = (
        f"postgresql+asyncpg://{parsed.username}:{parsed.password}"
        f"@{parsed.hostname}:{parsed.port or 5432}/{db_name}"
    )
    engine = create_async_engine(async_url)
    try:
        async with engine.begin() as c:
            await c.run_sync(Base.metadata.create_all)
    finally:
        await engine.dispose()
    return async_url


async def _drop_ephemeral_db(admin_dsn: str, db_name: str) -> None:
    conn = await asyncpg.connect(admin_dsn)
    try:
        await conn.execute(
            "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = $1",
            db_name,
        )
        await conn.execute(f'DROP DATABASE IF EXISTS "{db_name}"')
    finally:
        await conn.close()


async def _run_single_session(
    client: httpx.AsyncClient,
    *,
    jwt: str,
    session_id: UUID,
    prompt: str,
    cancel_after_seconds: float | None = None,
) -> tuple[bool, str]:
    headers = {"Authorization": f"Bearer {jwt}"}
    cancel_task: asyncio.Task[None] | None = None

    async def _trigger_cancel() -> None:
        assert cancel_after_seconds is not None
        await asyncio.sleep(cancel_after_seconds)
        with contextlib.suppress(Exception):
            await client.post(f"/api/sessions/{session_id}/cancel", headers=headers)

    if cancel_after_seconds is not None:
        cancel_task = asyncio.create_task(_trigger_cancel())

    try:
        async with client.stream(
            "POST",
            f"/api/sessions/{session_id}/messages",
            headers=headers,
            json={"content": [{"type": "text", "text": prompt}], "attachments": []},
            timeout=60.0,
        ) as response:
            if response.status_code != 200:
                body = await response.aread()
                return False, f"http_{response.status_code}:{body.decode(errors='replace')[:200]}"
            saw_accepted = False
            terminal_status: str | None = None
            async for line in response.aiter_lines():
                if not line:
                    continue
                event = json.loads(line)
                if event.get("type") == "message_accepted":
                    saw_accepted = True
                if event.get("type") == "turn_finished":
                    terminal_status = str(event.get("status"))
            if terminal_status is None:
                if not saw_accepted:
                    return False, "missing_message_accepted"
                # Per ADR-121, best-effort preview streams close cleanly when a
                # turn completes or cancels before subscriber attachment; verify
                # canonical completion via GET /api/sessions/{id}/messages.
                for _ in range(50):
                    hist = await client.get(
                        f"/api/sessions/{session_id}/messages",
                        headers=headers,
                        timeout=30.0,
                    )
                    if hist.status_code == 200:
                        data = hist.json()
                        if data.get("status") == "idle" and data.get("active_turn_id") is None:
                            return True, "reconciled_idle"
                    await asyncio.sleep(0.1)
                return False, "missing_turn_finished"
            if cancel_after_seconds is not None:
                return terminal_status in {"cancelled", "completed"}, terminal_status
            return terminal_status == "completed", terminal_status
    except Exception as exc:
        return False, f"{type(exc).__name__}:{exc}"
    finally:
        if cancel_task is not None:
            cancel_task.cancel()
            await asyncio.gather(cancel_task, return_exceptions=True)


async def run_verification(
    *,
    sessions_per_wave: int = 500,
    num_users: int = 50,
    pg_admin_dsn: str = "postgresql://openoctopus:octopus@127.0.0.1:5432/postgres",
    storage_endpoint: str = "http://127.0.0.1:9000",
    storage_access_key: str = "openoctopus",
    storage_secret_key: str = "change-me-object-storage-secret",
) -> dict[str, Any]:
    db_name = f"openoctopus_load_{uuid4().hex[:10]}"
    admin_token = f"load-admin-{uuid4().hex[:12]}"
    jwt_secret = f"load-jwt-secret-{uuid4().hex}"
    slow_enabled = [True]
    db_url = await _create_ephemeral_db(pg_admin_dsn, db_name)
    llm_server, llm_task, llm_url = await _start_mock_llm(slow_enabled)
    conv_server, conv_task, conv_url = await _start_converter_sidecar()
    server_port = _free_port()
    server_url = f"http://127.0.0.1:{server_port}"
    server_log = tempfile.TemporaryFile()
    proc = _spawn_openoctopus_server(
        port=server_port,
        database_url=db_url,
        storage_endpoint=storage_endpoint,
        storage_access_key=storage_access_key,
        storage_secret_key=storage_secret_key,
        converter_url=conv_url,
        admin_token=admin_token,
        jwt_secret=jwt_secret,
        log_file=server_log,
    )
    proc_restarted: subprocess.Popen[bytes] | None = None

    try:
        async with httpx.AsyncClient(
            base_url=server_url,
            timeout=60.0,
            limits=httpx.Limits(
                max_connections=sessions_per_wave + 100,
                max_keepalive_connections=min(sessions_per_wave + 50, 600),
            ),
            trust_env=False,
        ) as client:
            await _wait_healthy(client, proc, server_log)

            # 1. Bootstrap admin & configure mock OpenAI LLM.
            reg_admin = await client.post(
                "/api/auth/register",
                json={
                    "email": "admin@example.com",
                    "password": "loadpassword123",
                    "name": "Load Admin",
                    "admin_token": admin_token,
                },
            )
            assert reg_admin.status_code == 201, reg_admin.text
            admin_jwt = reg_admin.json()["jwt"]
            admin_headers = {"Authorization": f"Bearer {admin_jwt}"}

            cfg = await client.patch(
                "/api/admin/config",
                headers=admin_headers,
                json={
                    "llm_protocol": "openai",
                    "llm_endpoint": llm_url,
                    "llm_api_key": "sk-mock-load-key",
                    "llm_model": "mock-gpt",
                    "llm_max_concurrent_requests": sessions_per_wave + 100,
                },
            )
            assert cfg.status_code == 200, cfg.text

            # 2. Register users (concurrently in bounded batches to avoid argon2 contention).
            user_sem = asyncio.Semaphore(8)

            async def _reg_user(idx: int) -> str:
                async with user_sem:
                    r = await client.post(
                        "/api/auth/register",
                        json={
                            "email": f"user-{idx}@example.com",
                            "password": "loadpassword123",
                            "name": f"User {idx}",
                        },
                    )
                    assert r.status_code == 201, r.text
                    client.cookies.clear()
                    return str(r.json()["jwt"])

            user_jwts = await asyncio.gather(*(_reg_user(i) for i in range(num_users)))
            client.cookies.clear()

            async def fetch_metrics() -> dict[str, Any]:
                r = await client.get("/api/admin/runtime-metrics", headers=admin_headers)
                assert r.status_code == 200, f"runtime-metrics failed ({r.status_code}): {r.text}"
                return dict(r.json())

            baseline_metrics = await fetch_metrics()
            print(
                f"[load] baseline ready: users={num_users} threads={baseline_metrics['threads']} "
                f"rss_mib={baseline_metrics['memory']['rss_mib']}",
                file=sys.stderr,
                flush=True,
            )

            async def sample_while_running(stop: asyncio.Event) -> list[dict[str, Any]]:
                samples: list[dict[str, Any]] = []
                while not stop.is_set():
                    with contextlib.suppress(Exception):
                        samples.append(await fetch_metrics())
                    await asyncio.sleep(0.1)
                return samples

            # 3. Wave 1: 500 concurrent streaming sessions (450 text + 50 tool calls).
            wave1_sessions = [uuid4() for _ in range(sessions_per_wave)]
            stop1 = asyncio.Event()
            sampler1 = asyncio.create_task(sample_while_running(stop1))
            t1_start = time.perf_counter()
            wave1_results = await asyncio.gather(
                *(
                    _run_single_session(
                        client,
                        jwt=user_jwts[i % num_users],
                        session_id=wave1_sessions[i],
                        prompt="[TOOL] List workspace root" if i % 10 == 0 else f"Hello session {i}",
                    )
                    for i in range(sessions_per_wave)
                )
            )
            wave1_seconds = round(time.perf_counter() - t1_start, 3)
            stop1.set()
            wave1_samples = await sampler1
            await asyncio.sleep(1.0)
            post_wave1_metrics = await fetch_metrics()
            print(
                f"[load] wave1 done in {wave1_seconds}s: ok={sum(ok for ok, _ in wave1_results)}/{sessions_per_wave} "
                f"threads={post_wave1_metrics['threads']} rss_mib={post_wave1_metrics['memory']['rss_mib']}",
                file=sys.stderr,
                flush=True,
            )

            # 4. Wave 2: 500 concurrent streaming sessions (450 normal + 50 mid-stream cancels).
            wave2_sessions = [uuid4() for _ in range(sessions_per_wave)]
            stop2 = asyncio.Event()
            sampler2 = asyncio.create_task(sample_while_running(stop2))
            t2_start = time.perf_counter()
            wave2_results = await asyncio.gather(
                *(
                    _run_single_session(
                        client,
                        jwt=user_jwts[i % num_users],
                        session_id=wave2_sessions[i],
                        prompt=f"Wave2 session {i}",
                        cancel_after_seconds=0.15 if i % 10 == 0 else None,
                    )
                    for i in range(sessions_per_wave)
                )
            )
            wave2_seconds = round(time.perf_counter() - t2_start, 3)
            stop2.set()
            wave2_samples = await sampler2
            await asyncio.sleep(1.5)
            post_wave2_metrics = await fetch_metrics()
            print(
                f"[load] wave2 done in {wave2_seconds}s: ok={sum(ok for ok, _ in wave2_results)}/{sessions_per_wave} "
                f"threads={post_wave2_metrics['threads']} rss_mib={post_wave2_metrics['memory']['rss_mib']}",
                file=sys.stderr,
                flush=True,
            )

            # 5. Phase 3: SIGKILL crash recovery while 10 durable turns are actively streaming.
            crash_sessions = [uuid4() for _ in range(10)]
            crash_tasks = [
                asyncio.create_task(
                    _run_single_session(
                        client,
                        jwt=user_jwts[i % num_users],
                        session_id=crash_sessions[i],
                        prompt=f"[SLOW] Crash test {i}",
                    )
                )
                for i in range(10)
            ]
            # Wait until all 10 turns are active inside the server.
            active_before_kill = 0
            for _ in range(100):
                m = await fetch_metrics()
                active_before_kill = m["chat"]["active_runs"]
                if active_before_kill >= 10:
                    break
                await asyncio.sleep(0.05)

            # Instant SIGKILL (kill -9)!
            proc.kill()
            await asyncio.to_thread(proc.wait, 5)
            for t in crash_tasks:
                t.cancel()
            await asyncio.gather(*crash_tasks, return_exceptions=True)

            # Switch mock LLM out of slow mode so recovered turns finish quickly on restart.
            slow_enabled[0] = False

            # Restart a fresh server process against the exact same database!
            proc_restarted = _spawn_openoctopus_server(
                port=server_port,
                database_url=db_url,
                storage_endpoint=storage_endpoint,
                storage_access_key=storage_access_key,
                storage_secret_key=storage_secret_key,
                converter_url=conv_url,
                admin_token=admin_token,
                jwt_secret=jwt_secret,
                log_file=server_log,
            )
            await _wait_healthy(client, proc_restarted, server_log)

            # Wait up to 10s for DurableHost startup recovery to finish all resumed turns.
            pg_url_direct = db_url.replace("postgresql+asyncpg://", "postgresql://", 1)
            stuck_runs = -1
            recovered_runs = 0
            status_counts: dict[str, int] = {}
            conn = await asyncpg.connect(pg_url_direct)
            try:
                for _ in range(100):
                    stuck_runs = int(
                        await conn.fetchval(
                            "SELECT count(*) FROM turn_runs WHERE status IN ('queued', 'running')"
                        )
                    )
                    if stuck_runs == 0:
                        break
                    await asyncio.sleep(0.1)
                recovered_runs = int(
                    await conn.fetchval(
                        "SELECT count(*) FROM turn_runs WHERE session_id = ANY($1::uuid[])",
                        crash_sessions,
                    )
                )
                rows = await conn.fetch(
                    "SELECT status, count(*) AS cnt FROM turn_runs GROUP BY status"
                )
                status_counts = {str(r["status"]): int(r["cnt"]) for r in rows}
            finally:
                await conn.close()

            # Send a fresh message to one of the SIGKILL-interrupted sessions.
            followup_ok, followup_status = await _run_single_session(
                client,
                jwt=user_jwts[0],
                session_id=crash_sessions[0],
                prompt="Verify session works after SIGKILL recovery",
            )
            post_recovery_metrics = await fetch_metrics()

        all_samples = [baseline_metrics, *wave1_samples, post_wave1_metrics, *wave2_samples, post_wave2_metrics]
        peak_os_threads = max(
            (s["threads"]["os_threads"] for s in all_samples if s["threads"]["os_threads"] is not None),
            default=0,
        )
        peak_python_threads = max(s["threads"]["python_active"] for s in all_samples)
        peak_thread_names = max(
            (s["threads"].get("names", []) for s in all_samples),
            key=len,
            default=[],
        )
        peak_rss_mib = max(
            (s["memory"]["rss_mib"] for s in all_samples if s["memory"]["rss_mib"] is not None),
            default=0.0,
        )
        peak_db_checked_out = max(s["db_pool"]["checked_out"] for s in all_samples)
        peak_db_overflow = max(s["db_pool"]["overflow"] for s in all_samples)
        peak_active_runs = max(s["chat"]["active_runs"] for s in all_samples)
        peak_live_streams = max(s["chat"]["live_web_streams"] for s in all_samples)
        peak_tasks = max(s["asyncio_tasks"] for s in all_samples)
        peak_fds = max((s["open_fds"] for s in all_samples if s["open_fds"] is not None), default=0)

        wave1_ok = sum(1 for ok, _ in wave1_results if ok)
        wave1_failures = [detail for ok, detail in wave1_results if not ok]
        wave2_ok = sum(1 for ok, _ in wave2_results if ok)
        wave2_failures = [detail for ok, detail in wave2_results if not ok]

        rss_w1 = post_wave1_metrics["memory"]["rss_mib"] or 0.0
        rss_w2 = post_wave2_metrics["memory"]["rss_mib"] or 0.0
        rss_growth_mib = round(rss_w2 - rss_w1, 2)

        checks = {
            "wave1_all_500_succeeded": wave1_ok == sessions_per_wave and len(wave1_failures) == 0,
            "wave2_all_500_succeeded": wave2_ok == sessions_per_wave and len(wave2_failures) == 0,
            "os_threads_under_15": 0 < peak_os_threads < 15,
            "python_threads_under_15": 0 < peak_python_threads < 15,
            "true_high_concurrency_observed": peak_live_streams >= int(sessions_per_wave * 0.7),
            "db_pool_clean_after_idle": post_wave2_metrics["db_pool"]["checked_out"] == 0,
            "chat_clean_after_idle": (
                post_wave2_metrics["chat"]["active_runs"] == 0
                and post_wave2_metrics["chat"]["live_web_streams"] == 0
            ),
            "flat_rss_across_waves": rss_growth_mib < 30.0,
            "sigkill_captured_active_runs": active_before_kill >= 10,
            "sigkill_zero_stuck_runs_after_restart": stuck_runs == 0 and recovered_runs >= 10,
            "sigkill_followup_session_ok": followup_ok and followup_status == "completed",
        }
        return {
            "ok": all(checks.values()),
            "checks": checks,
            "config": {"sessions_per_wave": sessions_per_wave, "num_users": num_users},
            "wave1": {
                "succeeded": wave1_ok,
                "failed": len(wave1_failures),
                "sample_failures": wave1_failures[:5],
                "wall_seconds": wave1_seconds,
            },
            "wave2": {
                "succeeded": wave2_ok,
                "failed": len(wave2_failures),
                "sample_failures": wave2_failures[:5],
                "wall_seconds": wave2_seconds,
            },
            "peaks": {
                "os_threads": peak_os_threads,
                "python_threads": peak_python_threads,
                "thread_names_at_peak": peak_thread_names,
                "rss_mib": peak_rss_mib,
                "db_pool_checked_out": peak_db_checked_out,
                "db_pool_overflow": peak_db_overflow,
                "active_runs": peak_active_runs,
                "live_web_streams": peak_live_streams,
                "asyncio_tasks": peak_tasks,
                "open_fds": peak_fds,
            },
            "memory_stability": {
                "baseline_rss_mib": baseline_metrics["memory"]["rss_mib"],
                "post_wave1_rss_mib": rss_w1,
                "post_wave2_rss_mib": rss_w2,
                "wave1_to_wave2_delta_mib": rss_growth_mib,
            },
            "sigkill_recovery": {
                "active_runs_before_kill": active_before_kill,
                "stuck_runs_after_restart": stuck_runs,
                "recovered_runs_seen": recovered_runs,
                "turn_run_status_counts": status_counts,
                "followup_ok": followup_ok,
                "followup_status": followup_status,
                "post_recovery_os_threads": post_recovery_metrics["threads"]["os_threads"],
            },
        }
    finally:
        await _stop_process(proc)
        if proc_restarted is not None:
            await _stop_process(proc_restarted)
        server_log.close()
        llm_server.should_exit = True
        conv_server.should_exit = True
        with contextlib.suppress(Exception):
            await asyncio.wait_for(llm_task, timeout=5.0)
        with contextlib.suppress(Exception):
            await asyncio.wait_for(conv_task, timeout=5.0)
        await _drop_ephemeral_db(pg_admin_dsn, db_name)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sessions", type=int, default=500)
    parser.add_argument("--users", type=int, default=50)
    args = parser.parse_args()
    report = asyncio.run(
        run_verification(sessions_per_wave=args.sessions, num_users=args.users)
    )
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
