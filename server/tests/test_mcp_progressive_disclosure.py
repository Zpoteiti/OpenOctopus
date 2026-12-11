"""Tests for DBOS-replay-safe MCP progressive disclosure."""

from __future__ import annotations

import json
from collections.abc import Callable
from uuid import UUID, uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from openctopus_server.chat.prompt import inject_mcp_catalog_section
from openctopus_server.db.models import Session, User
from openctopus_server.devices.mcp_catalog import with_catalog_digest
from openctopus_server.devices.mcp_models import (
    PersistedMcpCatalog,
    PersistedMcpCatalogEntry,
    PersistedMcpServerCatalog,
)
from openctopus_server.errors.codes import ErrorCode
from openctopus_server.mcp.models import ServerMcpEnvelope, parse_server_mcp_configs
from openctopus_server.mcp.routes import FrozenServerMcpEntryRoute, build_composite_mcp_snapshot
from openctopus_server.tools.base import ToolContext, ToolResult
from openctopus_server.tools.mcp_discovery import (
    LOAD_MCP_TOOLS_NAME,
    MCP_PROGRESSIVE_DISCLOSURE_THRESHOLD,
    SEARCH_MCP_TOOLS_NAME,
    build_mcp_catalog_summary,
    load_session_mcp_tool_names,
    persist_session_mcp_tool_names,
)
from openctopus_server.tools.registry import ToolRegistry, build_py3_registry


def _decode_tool_json(result: ToolResult) -> dict[str, object]:
    raw = result.content
    if isinstance(raw, list):
        candidates = [
            str(item["text"]) for item in raw if isinstance(item, dict) and "text" in item
        ]
        text = next(
            (item for item in candidates if item.lstrip().startswith("{")),
            candidates[-1],
        )
    else:
        text = str(raw)
    decoded = json.loads(text)
    assert isinstance(decoded, dict)
    return decoded


def _uuid7(n: int) -> UUID:
    return UUID(f"01890f7c-bb80-7000-8000-{n:012x}")


def _make_snapshot(*, count: int) -> tuple[object, dict[str, UUID]]:
    servers: list[PersistedMcpServerCatalog] = []
    configs: list[dict[str, object]] = []
    generations: dict[str, UUID] = {}
    split = count // 2
    for server_idx, (server_name, start, end) in enumerate(
        (
            ("github", 0, split),
            ("linear", split, count),
        ),
        start=1,
    ):
        if start >= end:
            continue
        entries = [
            PersistedMcpCatalogEntry(
                entry_id=_uuid7(100 + idx),
                server=server_name,
                surface="tool",
                raw_name=f"tool_{idx}",
                invocation_identity=f"tool_{idx}",
                final_name=f"mcp_{server_name}_tool_{idx}",
                provider_description=(
                    f"MCP tool from '{server_name}'. {server_name} capability number {idx}."
                ),
                input_schema={
                    "type": "object",
                    "properties": {"item": {"type": "string"}},
                    "required": ["item"],
                    "additionalProperties": False,
                },
                enabled=True,
            )
            for idx in range(start, end)
        ]
        servers.append(PersistedMcpServerCatalog(name=server_name, entries=entries))
        configs.append(
            {
                "name": server_name,
                "transport": "streamable_http",
                "url": f"https://{server_name}.example/mcp",
                "enabled_capabilities": [],
            }
        )
        generations[server_name] = _uuid7(1000 + server_idx)

    catalog = with_catalog_digest(
        PersistedMcpCatalog(version=1, digest="0" * 64, servers=servers)
    )
    envelope = ServerMcpEnvelope(
        version=1,
        config_revision=1,
        mcp_servers=list(parse_server_mcp_configs(configs)),
        mcp_catalog=catalog,
    )
    snapshot = build_composite_mcp_snapshot(envelope, [], runtime_generations=generations)
    return snapshot, generations


class _RecordingDispatcher:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, object]]] = []

    async def dispatch_server_mcp(
        self,
        *,
        route: FrozenServerMcpEntryRoute,
        user_id: UUID,
        session_id: UUID,
        name: str,
        args: dict[str, object],
        on_issued: Callable[[], None] | None = None,
        issue_guard: Callable[[], bool] | None = None,
    ) -> ToolResult:
        del route, user_id, session_id, issue_guard
        if on_issued is not None:
            on_issued()
        self.calls.append((name, args))
        return ToolResult(content=f"ran:{name}")


def test_direct_mode_at_or_below_threshold_exposes_all_mcp_schemas() -> None:
    snapshot, _ = _make_snapshot(count=MCP_PROGRESSIVE_DISCLOSURE_THRESHOLD)
    registry = ToolRegistry(())
    schemas = registry.get_tool_schemas(mcp_snapshot=snapshot)  # type: ignore[arg-type]
    names = [schema["name"] for schema in schemas]
    assert len(names) == MCP_PROGRESSIVE_DISCLOSURE_THRESHOLD
    assert SEARCH_MCP_TOOLS_NAME not in names
    assert LOAD_MCP_TOOLS_NAME not in names
    assert inject_mcp_catalog_section("base", None) == "base"


@pytest.mark.asyncio
async def test_progressive_disclosure_search_load_persist_and_user_isolation(
    pg_engine: AsyncEngine,
) -> None:
    alice_id = uuid4()
    bob_id = uuid4()
    session_id = uuid4()
    async with AsyncSession(pg_engine, expire_on_commit=False) as db:
        db.add_all(
            [
                User(
                    id=alice_id,
                    email=f"alice-{alice_id.hex[:8]}@test.com",
                    password_hash="h",
                    name="Alice",
                ),
                User(
                    id=bob_id,
                    email=f"bob-{bob_id.hex[:8]}@test.com",
                    password_hash="h",
                    name="Bob",
                ),
            ]
        )
        await db.flush()
        db.add(
            Session(
                id=session_id,
                user_id=alice_id,
                session_key=f"web:{session_id.hex}",
                channel="web",
                chat_id="web",
                title="MCP Progressive",
            )
        )
        await db.commit()

    snapshot, _ = _make_snapshot(count=MCP_PROGRESSIVE_DISCLOSURE_THRESHOLD + 2)
    dispatcher = _RecordingDispatcher()
    registry = build_py3_registry(
        engine=pg_engine,
        server_mcp_dispatcher=dispatcher,
    )

    initial_schemas = registry.get_tool_schemas(
        mcp_snapshot=snapshot,  # type: ignore[arg-type]
        loaded_mcp_names=frozenset(),
    )
    initial_names = [schema["name"] for schema in initial_schemas]
    assert SEARCH_MCP_TOOLS_NAME in initial_names
    assert LOAD_MCP_TOOLS_NAME in initial_names
    assert not any(name.startswith("mcp_") for name in initial_names)

    summary = build_mcp_catalog_summary(snapshot, loaded_names=frozenset())  # type: ignore[arg-type]
    prompt = inject_mcp_catalog_section("## SOUL\n\nhi\n\n## Operating Notes\n\nnotes", summary)
    assert "## MCP Tools (Deferred)" in prompt
    assert "[server] github:" in prompt
    assert "[server] linear:" in prompt

    ctx_alice = ToolContext(user_id=alice_id, session_id=session_id)

    # Calling an unloaded MCP tool is blocked with guidance.
    blocked = await registry.execute(
        name="mcp_linear_tool_10",
        args={"item": "x", "openoctopus_device": "server"},
        ctx=ctx_alice,
        mcp_snapshot=snapshot,  # type: ignore[arg-type]
        loaded_mcp_names=frozenset(),
    )
    assert blocked.is_error is True
    assert blocked.code is ErrorCode.TOOL_INVALID_ARGS
    assert LOAD_MCP_TOOLS_NAME in str(blocked.content)
    assert dispatcher.calls == []

    # Search filters by server & query.
    search_result = await registry.execute(
        name=SEARCH_MCP_TOOLS_NAME,
        args={"query": "tool_10", "server": "linear"},
        ctx=ctx_alice,
        mcp_snapshot=snapshot,  # type: ignore[arg-type]
        loaded_mcp_names=frozenset(),
    )
    assert search_result.is_error is False
    search_payload = _decode_tool_json(search_result)
    matches = search_payload["matches"]
    assert isinstance(matches, list)
    assert len(matches) == 1
    assert matches[0]["name"] == "mcp_linear_tool_10"
    assert matches[0]["loaded"] is False

    # Load one valid and one unknown tool; persists to PostgreSQL.
    load_result = await registry.execute(
        name=LOAD_MCP_TOOLS_NAME,
        args={"names": ["mcp_linear_tool_10", "mcp_does_not_exist"]},
        ctx=ctx_alice,
        mcp_snapshot=snapshot,  # type: ignore[arg-type]
        loaded_mcp_names=frozenset(),
    )
    assert load_result.is_error is False
    load_payload = _decode_tool_json(load_result)
    assert load_payload == {
        "loaded": ["mcp_linear_tool_10"],
        "already_loaded": [],
        "unknown": ["mcp_does_not_exist"],
    }

    # Replay / idempotent persist check and invoker isolation check.
    await persist_session_mcp_tool_names(
        pg_engine,
        session_id=session_id,
        invoker_user_id=alice_id,
        names=["mcp_linear_tool_10"],
    )
    async with AsyncSession(pg_engine, expire_on_commit=False) as db:
        alice_loaded = await load_session_mcp_tool_names(
            db, session_id=session_id, invoker_user_id=alice_id
        )
        bob_loaded = await load_session_mcp_tool_names(
            db, session_id=session_id, invoker_user_id=bob_id
        )
    assert alice_loaded == frozenset({"mcp_linear_tool_10"})
    assert bob_loaded == frozenset()

    # Next prepare step exposes the loaded schema and allows execution.
    reloaded_schemas = registry.get_tool_schemas(
        mcp_snapshot=snapshot,  # type: ignore[arg-type]
        loaded_mcp_names=alice_loaded,
    )
    reloaded_names = [schema["name"] for schema in reloaded_schemas]
    assert "mcp_linear_tool_10" in reloaded_names
    assert "mcp_github_tool_0" not in reloaded_names

    executed = await registry.execute(
        name="mcp_linear_tool_10",
        args={"item": "issue-1", "openoctopus_device": "server"},
        ctx=ctx_alice,
        mcp_snapshot=snapshot,  # type: ignore[arg-type]
        loaded_mcp_names=alice_loaded,
    )
    assert executed.is_error is False
    assert executed.content == "ran:mcp_linear_tool_10"
    assert dispatcher.calls == [("mcp_linear_tool_10", {"item": "issue-1"})]
