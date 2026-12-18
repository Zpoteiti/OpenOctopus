"""PR2 tests for the isolated cloud browser sidecar capability."""

from __future__ import annotations

import asyncio
import json
from uuid import UUID, uuid4

import pytest
from pydantic import ValidationError
from pydantic_ai.models.function import DeltaToolCall, FunctionModel
from pydantic_ai_harness.playwright import EgressRequest
from sqlalchemy.ext.asyncio import AsyncSession

from openctopus_server.chat.runner import ChatRuntime
from openctopus_server.config import Settings, get_settings
from openctopus_server.db.models import SystemConfig
from openctopus_server.network_policy import compile_ssrf_policy
from openctopus_server.tools.browser import (
    BrowserAdmissionController,
    BrowserBusyError,
    BrowserRunState,
    ServerBrowserEgressPolicy,
    build_browser_egress_policy,
)

REQUIRED_ENV_VARS = {
    "OPENOCTOPUS_DATABASE_URL": "postgresql+asyncpg://u:p@localhost/db",
    "OPENOCTOPUS_DATABASE_POOL_SIZE": "5",
    "OPENOCTOPUS_DATABASE_MAX_OVERFLOW": "10",
    "OPENOCTOPUS_DATABASE_POOL_TIMEOUT": "30",
    "OPENOCTOPUS_DATABASE_POOL_PRE_PING": "true",
    "OPENOCTOPUS_HOST": "127.0.0.1",
    "OPENOCTOPUS_PORT": "8080",
    "OPENOCTOPUS_JWT_SECRET": "secret",
    "OPENOCTOPUS_COOKIE_SECURE": "false",
    "OPENOCTOPUS_ADMIN_TOKEN": "dev-admin-token",
    "OPENOCTOPUS_OBJECT_STORAGE_ENDPOINT": "http://localhost:9000",
    "OPENOCTOPUS_OBJECT_STORAGE_BUCKET": "bucket",
    "OPENOCTOPUS_OBJECT_STORAGE_REGION": "us-east-1",
    "OPENOCTOPUS_OBJECT_STORAGE_ACCESS_KEY": "key",
    "OPENOCTOPUS_OBJECT_STORAGE_SECRET_KEY": "secret",
    "OPENOCTOPUS_OBJECT_STORAGE_MAX_CONNECTIONS": "32",
    "OPENOCTOPUS_REST_UPLOAD_MAX_CONCURRENCY": "8",
    "OPENOCTOPUS_REST_DOWNLOAD_MAX_CONCURRENCY": "16",
    "OPENOCTOPUS_REST_TRANSFER_MAX_CONCURRENCY_PER_USER": "2",
    "OPENOCTOPUS_REST_TRANSFER_QUEUE_TIMEOUT_SECONDS": "5",
    "OPENOCTOPUS_REST_TRANSFER_IDLE_TIMEOUT_SECONDS": "30",
    "OPENOCTOPUS_CONTENT_CONVERSION_TIMEOUT_SECONDS": "20",
    "OPENOCTOPUS_CONTENT_CONVERSION_MAX_CONCURRENCY": "2",
    "OPENOCTOPUS_CONTENT_CONVERSION_QUEUE_TIMEOUT_SECONDS": "5",
    "OPENOCTOPUS_WEB_FETCH_MAX_CONCURRENCY": "16",
    "OPENOCTOPUS_WEB_FETCH_MAX_CONCURRENCY_PER_USER": "2",
    "OPENOCTOPUS_WEB_FETCH_QUEUE_TIMEOUT_SECONDS": "5",
    "OPENOCTOPUS_CHAT_CONTEXT_MAX_CONCURRENCY": "32",
    "OPENOCTOPUS_CHAT_CONTEXT_MAX_CONCURRENCY_PER_USER": "2",
    "OPENOCTOPUS_CHAT_CONTEXT_QUEUE_TIMEOUT_SECONDS": "30",
    "OPENOCTOPUS_DEVICE_PENDING_CALLS_MAX": "4096",
    "OPENOCTOPUS_DEVICE_PENDING_CALLS_MAX_PER_USER": "64",
    "OPENOCTOPUS_DEVICE_PENDING_BYTES_MAX": "268435456",
    "OPENOCTOPUS_DEVICE_PENDING_BYTES_MAX_PER_USER": "33554432",
    "OPENOCTOPUS_DEVICE_TRANSFER_MAX_CONCURRENCY": "32",
    "OPENOCTOPUS_DEVICE_TRANSFER_MAX_CONCURRENCY_PER_USER": "2",
    "OPENOCTOPUS_DEVICE_TRANSFER_QUEUE_TIMEOUT_SECONDS": "5",
    "OPENOCTOPUS_DEVICE_TRANSFER_IDLE_TIMEOUT_SECONDS": "30",
    "OPENOCTOPUS_WORKSPACE_DELETION_PURGE_TIMEOUT_SECONDS": "300",
    "OPENOCTOPUS_WORKSPACE_DELETION_SHUTDOWN_GRACE_SECONDS": "5",
}


@pytest.fixture
def valid_env(monkeypatch):
    for key, value in REQUIRED_ENV_VARS.items():
        monkeypatch.setenv(key, value)


class _Provider:
    def __init__(self, model):
        self.model = model

    def native_model(self, config):
        del config
        return self.model

    async def close(self) -> None:
        pass


async def _configure(engine, **values) -> None:
    data = {
        "llm_endpoint": "http://test.invalid",
        "llm_model": "fixture",
        "llm_api_key": "fixture",
        **values,
    }
    async with AsyncSession(engine) as db:
        for key, value in data.items():
            await db.merge(SystemConfig(key=key, value=value))
        await db.commit()


async def _post(client, session: UUID, text: str) -> list[dict]:
    response = await client.post(
        f"/api/sessions/{session}/messages",
        json={"content": [{"type": "text", "text": text}], "attachments": []},
    )
    assert response.status_code == 200, response.text
    events = [json.loads(line) for line in response.text.splitlines()]
    assert events[-1]["type"] == "turn_finished", events
    assert events[-1]["status"] == "completed", json.dumps(events, ensure_ascii=False)
    return events


def test_browser_settings_defaults_and_validation(monkeypatch, valid_env) -> None:
    settings = Settings(_env_file=None)
    assert settings.browser_cdp_url is None
    assert settings.browser_max_concurrency == 2
    assert settings.browser_max_concurrency_per_user == 1
    assert settings.browser_queue_timeout_seconds == 15.0
    assert settings.browser_action_timeout_ms == 30_000
    assert settings.browser_session_max_seconds == 180

    monkeypatch.setenv("OPENOCTOPUS_BROWSER_CDP_URL", " http://browser:9222/ ")
    assert Settings(_env_file=None).browser_cdp_url == "http://browser:9222"

    monkeypatch.setenv("OPENOCTOPUS_BROWSER_CDP_URL", "ftp://browser:9222")
    with pytest.raises(ValidationError, match="browser_cdp_url"):
        Settings(_env_file=None)

    monkeypatch.setenv("OPENOCTOPUS_BROWSER_CDP_URL", "   ")
    assert Settings(_env_file=None).browser_cdp_url is None


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("OPENOCTOPUS_BROWSER_MAX_CONCURRENCY", "0"),
        ("OPENOCTOPUS_BROWSER_MAX_CONCURRENCY", "17"),
        ("OPENOCTOPUS_BROWSER_MAX_CONCURRENCY_PER_USER", "0"),
        ("OPENOCTOPUS_BROWSER_MAX_CONCURRENCY_PER_USER", "5"),
        ("OPENOCTOPUS_BROWSER_QUEUE_TIMEOUT_SECONDS", "0.4"),
        ("OPENOCTOPUS_BROWSER_QUEUE_TIMEOUT_SECONDS", "61"),
        ("OPENOCTOPUS_BROWSER_ACTION_TIMEOUT_MS", "999"),
        ("OPENOCTOPUS_BROWSER_ACTION_TIMEOUT_MS", "120001"),
        ("OPENOCTOPUS_BROWSER_SESSION_MAX_SECONDS", "14"),
        ("OPENOCTOPUS_BROWSER_SESSION_MAX_SECONDS", "601"),
    ],
)
def test_browser_settings_reject_out_of_range_values(
    monkeypatch, valid_env, name: str, value: str
) -> None:
    monkeypatch.setenv(name, value)
    with pytest.raises(ValidationError):
        Settings(_env_file=None)


def test_browser_settings_require_per_user_cap_within_global(monkeypatch, valid_env) -> None:
    monkeypatch.setenv("OPENOCTOPUS_BROWSER_MAX_CONCURRENCY", "2")
    monkeypatch.setenv("OPENOCTOPUS_BROWSER_MAX_CONCURRENCY_PER_USER", "3")
    with pytest.raises(ValidationError, match="per-user browser"):
        Settings(_env_file=None)


async def test_browser_admission_enforces_global_user_caps_fifo_and_timeout() -> None:
    controller = BrowserAdmissionController(
        max_concurrency=2,
        max_concurrency_per_user=1,
        queue_timeout_seconds=0.2,
    )
    user_a, user_b, user_c = uuid4(), uuid4(), uuid4()
    lease_a = await controller.acquire(user_a)
    assert controller.active_sessions == 1
    assert controller.metrics() == {
        "active_sessions": 1,
        "waiting_sessions": 0,
        "max_concurrency": 2,
    }

    with pytest.raises(BrowserBusyError, match="browser_busy"):
        await controller.acquire(user_a)
    assert controller.active_sessions == 1

    lease_b = await controller.acquire(user_b)
    assert controller.active_sessions == 2
    waiting_c = asyncio.create_task(controller.acquire(user_c))
    for _ in range(50):
        if controller.waiting_sessions == 1:
            break
        await asyncio.sleep(0.01)
    assert controller.waiting_sessions == 1
    await lease_a.release()
    lease_c = await asyncio.wait_for(waiting_c, timeout=1)
    assert controller.active_sessions == 2
    await lease_b.release()
    await lease_c.release()
    await lease_a.release()  # idempotent
    assert controller.active_sessions == 0
    assert controller.waiting_sessions == 0


async def test_browser_admission_cancelled_waiter_does_not_leak() -> None:
    controller = BrowserAdmissionController(
        max_concurrency=1,
        max_concurrency_per_user=1,
        queue_timeout_seconds=1.0,
    )
    user_a, user_b = uuid4(), uuid4()
    lease_a = await controller.acquire(user_a)
    waiter = asyncio.create_task(controller.acquire(user_b))
    for _ in range(50):
        if controller.waiting_sessions == 1:
            break
        await asyncio.sleep(0.01)
    assert controller.waiting_sessions == 1
    waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiter
    assert controller.waiting_sessions == 0
    await lease_a.release()
    assert controller.active_sessions == 0
    lease_b = await controller.acquire(user_b)
    await lease_b.release()
    assert controller.active_sessions == 0


def test_browser_egress_policy_blocks_private_internal_and_denylisted_targets() -> None:
    ssrf = compile_ssrf_policy(["example.com", "93.184.216.0/24"])
    policy = build_browser_egress_policy(ssrf)
    assert isinstance(policy, ServerBrowserEgressPolicy)

    blocked_requests = [
        EgressRequest(url="http://localhost/", kind="navigation"),
        EgressRequest(url="http://127.0.0.1:8080/", kind="navigation"),
        EgressRequest(url="http://10.0.0.5/", kind="navigation"),
        EgressRequest(url="http://192.168.1.10/", kind="navigation"),
        EgressRequest(url="http://169.254.169.254/latest/meta-data", kind="navigation"),
        EgressRequest(url="http://[::1]/", kind="navigation"),
        EgressRequest(url="http://postgres:5432/", kind="navigation"),
        EgressRequest(url="http://rustfs:9000/", kind="navigation"),
        EgressRequest(url="http://browser:9222/", kind="navigation"),
        EgressRequest(url="https://example.com/", kind="navigation"),
        EgressRequest(
            url="https://public.example/",
            kind="navigation",
            resolved_addresses=("93.184.216.34",),
        ),
    ]
    for request in blocked_requests:
        assert policy.refuse(request) is not None, request.url

    allowed = EgressRequest(
        url="https://public.example/page",
        kind="navigation",
        resolved_addresses=("8.8.8.8",),
    )
    assert policy.refuse(allowed) is None
    assert "private/internal addresses blocked" in policy.describe()


class _FakeSession:
    def __init__(self) -> None:
        self.closed = asyncio.Event()
        self.exit_calls = 0
        self.tracer = None

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_: object) -> None:
        self.exit_calls += 1
        self.closed.set()


async def test_browser_run_state_busy_timeout_and_cleanup() -> None:
    controller = BrowserAdmissionController(
        max_concurrency=2,
        max_concurrency_per_user=1,
        queue_timeout_seconds=0.05,
    )
    user_a, user_b = uuid4(), uuid4()
    session_a = _FakeSession()
    state_a = BrowserRunState(
        admission=controller,
        user_id=user_a,
        max_session_seconds=60,
        session=session_a,  # type: ignore[arg-type]
        active=False,
    )
    with pytest.raises(Exception, match="not loaded"):
        await state_a.run_tool(lambda: asyncio.sleep(0))

    state_a.activate()
    assert await state_a.run_tool(lambda: asyncio.sleep(0, result="ok")) == "ok"
    assert controller.active_sessions == 1
    assert state_a.lease_held is True

    session_b = _FakeSession()
    state_b = BrowserRunState(
        admission=controller,
        user_id=user_a,
        max_session_seconds=60,
        session=session_b,  # type: ignore[arg-type]
        active=True,
    )
    with pytest.raises(Exception, match="browser_busy"):
        await state_b.run_tool(lambda: asyncio.sleep(0))
    assert state_b.lease_held is False

    state_c = BrowserRunState(
        admission=controller,
        user_id=user_b,
        max_session_seconds=60,
        session=_FakeSession(),  # type: ignore[arg-type]
        active=True,
    )
    assert await state_c.run_tool(lambda: asyncio.sleep(0, result="b")) == "b"
    assert controller.active_sessions == 2

    await state_a.aclose()
    await state_c.aclose()
    assert controller.active_sessions == 0
    assert state_a.lease_held is False


async def test_browser_run_state_hard_timeout_closes_session_and_releases_slot() -> None:
    controller = BrowserAdmissionController(
        max_concurrency=1,
        max_concurrency_per_user=1,
        queue_timeout_seconds=0.05,
    )
    session = _FakeSession()
    state = BrowserRunState(
        admission=controller,
        user_id=uuid4(),
        max_session_seconds=0.05,
        session=session,  # type: ignore[arg-type]
        active=True,
    )
    assert await state.run_tool(lambda: asyncio.sleep(0, result="ok")) == "ok"
    await asyncio.wait_for(session.closed.wait(), timeout=1)
    assert state.expired is True
    assert controller.active_sessions == 0
    with pytest.raises(Exception, match="browser_timeout"):
        await state.run_tool(lambda: asyncio.sleep(0))
    await state.aclose()
    assert controller.active_sessions == 0


async def test_browser_unconfigured_is_silently_unavailable(
    user_client, test_app, pg_engine
) -> None:
    await _configure(pg_engine)
    captured_tools: list[set[str]] = []

    async def stream(messages, info):
        del messages
        captured_tools.append({tool.name for tool in info.function_tools})
        yield "ok"

    runtime = ChatRuntime(
        pg_engine,
        provider_factory=lambda _: _Provider(FunctionModel(stream_function=stream)),
    )
    test_app.state.chat_runtime = runtime
    assert runtime.browser_admission.active_sessions == 0
    try:
        caps = await user_client.get("/api/capabilities")
        assert caps.status_code == 200
        assert all(item["kind"] != "browser" for item in caps.json())
        await _post(user_client, uuid4(), "hello without browser")
        assert "navigate" not in captured_tools[0]
        assert "load_browser" not in captured_tools[0]
    finally:
        await runtime.close()


async def test_browser_wrap_run_releases_slot_on_error_and_cancellation() -> None:
    from types import SimpleNamespace

    from openctopus_server.tools.browser import BrowserCapability

    controller = BrowserAdmissionController(
        max_concurrency=1,
        max_concurrency_per_user=1,
        queue_timeout_seconds=0.05,
    )
    session = _FakeSession()
    state = BrowserRunState(
        admission=controller,
        user_id=uuid4(),
        max_session_seconds=60,
        session=session,  # type: ignore[arg-type]
        active=True,
    )
    capability = BrowserCapability(
        runtime=SimpleNamespace(),
        admission=controller,
        cdp_url="http://browser:9222",
        action_timeout_ms=30_000,
        session_max_seconds=60,
        browser=SimpleNamespace(_session=session),  # type: ignore[arg-type]
        state=state,
    )

    async def failing_handler():
        await state.run_tool(lambda: asyncio.sleep(0))
        raise RuntimeError("boom")

    with pytest.raises(RuntimeError, match="boom"):
        await capability.wrap_run(
            SimpleNamespace(tracer=None),  # type: ignore[arg-type]
            handler=failing_handler,
        )
    assert controller.active_sessions == 0
    assert session.exit_calls >= 1

    session2 = _FakeSession()
    state2 = BrowserRunState(
        admission=controller,
        user_id=uuid4(),
        max_session_seconds=60,
        session=session2,  # type: ignore[arg-type]
        active=True,
    )
    capability2 = BrowserCapability(
        runtime=SimpleNamespace(),
        admission=controller,
        cdp_url="http://browser:9222",
        action_timeout_ms=30_000,
        session_max_seconds=60,
        browser=SimpleNamespace(_session=session2),  # type: ignore[arg-type]
        state=state2,
    )

    async def cancelled_handler():
        await state2.run_tool(lambda: asyncio.sleep(0))
        raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await capability2.wrap_run(
            SimpleNamespace(tracer=None),  # type: ignore[arg-type]
            handler=cancelled_handler,
        )
    assert controller.active_sessions == 0


async def test_browser_capabilities_lazy_loading_and_admin_toggle(
    user_client, test_app, pg_engine, monkeypatch
) -> None:
    await _configure(pg_engine)
    monkeypatch.setenv("OPENOCTOPUS_BROWSER_CDP_URL", "http://127.0.0.1:19222")
    get_settings.cache_clear()
    captured_tools: list[set[str]] = []
    captured_instructions: list[str] = []
    step = 0

    async def stream(messages, info):
        nonlocal step
        del messages
        names = {tool.name for tool in info.function_tools}
        captured_tools.append(names)
        captured_instructions.append(info.instructions or "")
        step += 1
        if step == 1 and "load_browser" in names:
            yield {
                0: DeltaToolCall(
                    name="load_browser",
                    json_args="{}",
                    tool_call_id="load-browser-1",
                )
            }
        else:
            yield "ok"

    runtime = ChatRuntime(
        pg_engine,
        provider_factory=lambda _: _Provider(FunctionModel(stream_function=stream)),
    )
    test_app.state.chat_runtime = runtime
    try:
        caps = await user_client.get("/api/capabilities")
        browser_items = [item for item in caps.json() if item["kind"] == "browser"]
        assert len(browser_items) == 1
        assert browser_items[0]["handle"] == "browser"

        await _post(user_client, uuid4(), "use a browser")
        assert "load_browser" in captured_tools[0]
        assert "navigate" not in captured_tools[0]
        assert "snapshot" not in captured_tools[0]
        assert "navigate" in captured_tools[1]
        assert "snapshot" in captured_tools[1]
        assert len(captured_tools[1] & {
            "navigate", "snapshot", "click", "type_text", "press_key",
            "select_option", "hover", "screenshot", "get_text", "scroll",
            "go_back", "go_forward", "execute_js", "wait_for", "tabs",
            "handle_next_dialog", "console_messages", "network_requests",
        }) == 18
        assert "real web browser" in captured_instructions[1]
        # load_browser alone must not consume a browser admission slot.
        assert runtime.browser_admission.active_sessions == 0
    finally:
        await runtime.close()

    # Admin toggle disables @browser.
    async with AsyncSession(pg_engine) as db:
        await db.merge(SystemConfig(key="browser_enabled", value=False))
        await db.commit()
    runtime2 = ChatRuntime(
        pg_engine,
        provider_factory=lambda _: _Provider(FunctionModel(stream_function=stream)),
    )
    test_app.state.chat_runtime = runtime2
    try:
        caps = await user_client.get("/api/capabilities")
        assert all(item["kind"] != "browser" for item in caps.json())
        captured_tools.clear()
        captured_instructions.clear()
        step = 0
        await _post(user_client, uuid4(), "Use @browser please")
        assert "load_browser" not in captured_tools[0]
        assert "navigate" not in captured_tools[0]
    finally:
        await runtime2.close()


async def test_browser_mention_preloads_tools_turn_one(
    user_client, test_app, pg_engine, monkeypatch
) -> None:
    await _configure(pg_engine)
    monkeypatch.setenv("OPENOCTOPUS_BROWSER_CDP_URL", "http://127.0.0.1:19222")
    get_settings.cache_clear()
    captured_tools: list[set[str]] = []
    captured_instructions: list[str] = []

    async def stream(messages, info):
        del messages
        captured_tools.append({tool.name for tool in info.function_tools})
        captured_instructions.append(info.instructions or "")
        yield "ok"

    runtime = ChatRuntime(
        pg_engine,
        provider_factory=lambda _: _Provider(FunctionModel(stream_function=stream)),
    )
    test_app.state.chat_runtime = runtime
    try:
        await _post(user_client, uuid4(), "Use @browser to check the page")
        assert "navigate" in captured_tools[0]
        assert "snapshot" in captured_tools[0]
        assert "load_browser" in captured_tools[0]
        assert "real web browser" in captured_instructions[0]
        assert "@browser is preloaded and ready" in captured_instructions[0]
        assert runtime.browser_admission.active_sessions == 0
    finally:
        await runtime.close()


async def test_browser_disabled_for_restricted_message_only_turn(
    pg_engine, monkeypatch
) -> None:
    await _configure(pg_engine)
    monkeypatch.setenv("OPENOCTOPUS_BROWSER_CDP_URL", "http://127.0.0.1:19222")
    get_settings.cache_clear()
    runtime = ChatRuntime(pg_engine)
    try:
        from openctopus_server.chat.types import TurnStart
        from openctopus_server.db.models import Message, Session, TurnRun, User

        user_id, session_id, turn_id, message_id = (uuid4() for _ in range(4))
        async with AsyncSession(pg_engine, expire_on_commit=False) as db:
            db.add(
                User(
                    id=user_id,
                    email=f"browser-restricted-{uuid4().hex[:8]}@test.invalid",
                    name="Restricted",
                    password_hash="hash",
                )
            )
            await db.flush()
            db.add(
                Session(
                    id=session_id,
                    user_id=user_id,
                    session_key=f"web:{session_id}",
                    channel="web",
                    chat_id=str(session_id),
                )
            )
            await db.flush()
            db.add(
                Message(
                    id=message_id,
                    session_id=session_id,
                    message_kind="human",
                    content=[{"type": "text", "text": "@browser hello"}],
                    sender_id="owner",
                    sender_classification="owner",
                    ingress_tool_profile="owner_full",
                )
            )
            await db.flush()
            db.add(
                TurnRun(
                    id=turn_id,
                    session_id=session_id,
                    runner_instance_id=uuid4(),
                    status="running",
                    tool_profile="message_only",
                    workflow_id=str(turn_id),
                    input_message_ids=[str(message_id)],
                )
            )
            await db.commit()
        prepared = await runtime._prepare_turn(
            TurnStart(session_id, turn_id, (message_id,), None, "message_only")
        )
        assert prepared.tools == []
    finally:
        await runtime.close()


async def test_admin_config_exposes_browser_toggle(admin_client, monkeypatch) -> None:
    monkeypatch.setenv("OPENOCTOPUS_BROWSER_CDP_URL", "http://browser:9222")
    get_settings.cache_clear()
    initial = await admin_client.get("/api/admin/config")
    assert initial.status_code == 200
    assert initial.json()["browser_enabled"] is True
    assert initial.json()["browser_configured"] is True

    patched = await admin_client.patch(
        "/api/admin/config", json={"browser_enabled": False}
    )
    assert patched.status_code == 200
    assert patched.json()["browser_enabled"] is False

    rejected = await admin_client.patch(
        "/api/admin/config", json={"browser_enabled": None}
    )
    assert rejected.status_code == 400
