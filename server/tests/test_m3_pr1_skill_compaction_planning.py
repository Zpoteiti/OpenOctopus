"""PR1 acceptance tests for compact skills, search_skills, and persistent Planning."""

from __future__ import annotations

import json
from uuid import UUID, uuid4

from pydantic_ai.messages import ModelMessagesTypeAdapter, ToolReturnPart
from pydantic_ai.models.function import DeltaToolCall, FunctionModel
from sqlalchemy.ext.asyncio import AsyncSession

from openctopus_server.chat.planning import PlanningDatabase
from openctopus_server.chat.runner import ChatRuntime
from openctopus_server.chat.skills import (
    SkillCatalog,
    build_skill_run_state,
    personal_skill_id,
)
from openctopus_server.db.models import SystemConfig
from openctopus_server.tools.skill_discovery import (
    load_session_skill_ids,
    search_skill_catalog,
)
from openctopus_server.workspace.skills import (
    SkillCatalogEntry,
    assign_skill_groups,
    parse_skill_manifest,
)


def _tool_json(part: ToolReturnPart) -> dict:
    raw = part.model_response_str()
    start = raw.find("{")
    assert start >= 0, raw
    return json.loads(raw[start:])


class _FixtureProvider:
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


def _skill_files(count: int, *, prefix: str = "cloudflare") -> dict[str, bytes]:
    files: dict[str, bytes] = {}
    for index in range(1, count + 1):
        name = f"{prefix}-{index:02d}"
        files[f"skills/{name}/SKILL.md"] = (
            f"---\n"
            f"name: {name}\n"
            f"description: {prefix.title()} skill number {index}\n"
            f"---\n"
            f"{prefix.upper()}-{index:02d}-BODY\n"
        ).encode()
    return files


async def test_ten_skills_remain_fully_listed_while_thirty_five_compact(
    user_client, test_app, pg_engine
) -> None:
    from test_workspace_prompt import _PromptWorkspace

    await _configure(pg_engine)
    captured_instructions: list[str] = []
    captured_tools: list[set[str]] = []

    async def stream(messages, info):
        del messages
        captured_instructions.append(info.instructions or "")
        captured_tools.append({tool.name for tool in info.function_tools})
        yield "ok"

    runtime = ChatRuntime(
        pg_engine,
        provider_factory=lambda _: _FixtureProvider(
            FunctionModel(stream_function=stream)
        ),
        workspace_service=_PromptWorkspace(_skill_files(10)),  # type: ignore[arg-type]
    )
    test_app.state.chat_runtime = runtime
    try:
        await _post(user_client, uuid4(), "list my skills")
        ten_instructions = captured_instructions[-1]
        assert "search_skills" not in captured_tools[-1]
        for index in range(1, 11):
            name = f"cloudflare-{index:02d}"
            assert personal_skill_id(name) in ten_instructions
            assert f"Cloudflare skill number {index}" in ten_instructions

        runtime.workspace_service = _PromptWorkspace(_skill_files(35))  # type: ignore[attr-defined]
        runtime.skills_cache = runtime.skills_cache.__class__()
        await _post(user_client, uuid4(), "list my huge skills")
        thirty_five_instructions = captured_instructions[-1]
        assert "search_skills" in captured_tools[-1]
        assert "search_skills" in thirty_five_instructions
        assert "cloudflare (35 skills)" in thirty_five_instructions
        assert "@cloudflare" in thirty_five_instructions
        for index in range(1, 36):
            name = f"cloudflare-{index:02d}"
            assert personal_skill_id(name) not in thirty_five_instructions
        # Bounded summary: does not grow linearly with every skill description.
        assert len(thirty_five_instructions) < len(ten_instructions) + 4000
        assert "Cloudflare skill number 35" not in thirty_five_instructions
    finally:
        await runtime.close()


async def test_skill_search_recalls_keyword_and_group_and_unlocks_next_turn(
    user_client, test_app, pg_engine
) -> None:
    from test_workspace_prompt import _PromptWorkspace

    await _configure(pg_engine)
    files = _skill_files(35)
    files["skills/database-backup/SKILL.md"] = (
        b"---\n"
        b"name: database-backup\n"
        b"description: Back up PostgreSQL safely with verification\n"
        b"---\n"
        b"DATABASE-BACKUP-BODY\n"
    )
    captured_instructions: list[str] = []
    tool_results: list[str] = []
    step = 0
    unlock_target = personal_skill_id("cloudflare-17")
    keyword_target = personal_skill_id("database-backup")

    async def stream(messages, info):
        nonlocal step
        captured_instructions.append(info.instructions or "")
        returns = [
            part
            for message in messages
            if hasattr(message, "parts")
            for part in message.parts
            if isinstance(part, ToolReturnPart)
        ]
        step += 1
        if step == 1:
            assert "search_skills" in {tool.name for tool in info.function_tools}
            yield {
                0: DeltaToolCall(
                    name="search_skills",
                    json_args=json.dumps({"query": "PostgreSQL backup"}),
                    tool_call_id="search-keyword",
                )
            }
        elif step == 2:
            value = returns[-1].model_response_str()
            tool_results.append(value)
            payload = _tool_json(returns[-1])
            assert [m["skill_id"] for m in payload["matches"]] == [keyword_target]
            assert payload["matches"][0]["name"] == "database-backup"
            yield {
                0: DeltaToolCall(
                    name="search_skills",
                    json_args=json.dumps({"group": "cloudflare", "limit": 5}),
                    tool_call_id="search-group",
                )
            }
        elif step == 3:
            payload = _tool_json(returns[-1])
            assert len(payload["matches"]) == 5
            assert all(m["group"] == "cloudflare" for m in payload["matches"])
            # limit=5 returned 01..05 alphabetically; unlock 17 explicitly next.
            yield {
                0: DeltaToolCall(
                    name="search_skills",
                    json_args=json.dumps({"query": "skill number 17"}),
                    tool_call_id="search-unlock",
                )
            }
        elif step == 4:
            payload = _tool_json(returns[-1])
            assert payload["matches"][0]["skill_id"] == unlock_target
            yield "found"
        elif step == 5:
            # Next top-level turn: unlocked skill must now be in the deferred catalog
            # and loadable with load_capability.
            assert unlock_target in (info.instructions or "")
            yield {
                0: DeltaToolCall(
                    name="load_capability",
                    json_args=json.dumps({"id": unlock_target}),
                    tool_call_id="load-unlocked",
                )
            }
        else:
            value = returns[-1].model_response_str()
            assert "CLOUDFLARE-17-BODY" in value
            yield "loaded unlocked skill"

    runtime = ChatRuntime(
        pg_engine,
        provider_factory=lambda _: _FixtureProvider(
            FunctionModel(stream_function=stream)
        ),
        workspace_service=_PromptWorkspace(files),  # type: ignore[arg-type]
    )
    test_app.state.chat_runtime = runtime
    session = uuid4()
    try:
        await _post(user_client, session, "find skills I need")
        await _post(user_client, session, "use the unlocked skill")
        assert len(tool_results) == 1
        assert keyword_target not in captured_instructions[0]
        # Both the keyword hit and the group hit are persisted for the next turn.
        async with AsyncSession(pg_engine) as db:
            owner = (await user_client.get("/api/me")).json()
            persisted = await load_session_skill_ids(
                db,
                session_id=session,
                invoker_user_id=UUID(owner["id"]),
            )
        assert keyword_target in persisted
        assert unlock_target in persisted
    finally:
        await runtime.close()


async def test_mention_group_preloads_skills_turn_one(
    user_client, test_app, pg_engine
) -> None:
    from test_workspace_prompt import _PromptWorkspace

    await _configure(pg_engine)
    instructions: list[str] = []
    step = 0
    preloaded_id = personal_skill_id("cloudflare-01")
    hidden_id = personal_skill_id("cloudflare-35")

    async def stream(messages, info):
        nonlocal step
        instructions.append(info.instructions or "")
        returns = [
            part
            for message in messages
            if hasattr(message, "parts")
            for part in message.parts
            if isinstance(part, ToolReturnPart)
        ]
        step += 1
        if step == 1:
            assert preloaded_id in (info.instructions or "")
            assert hidden_id not in (info.instructions or "")
            assert "@cloudflare" in (info.instructions or "")
            yield {
                0: DeltaToolCall(
                    name="load_capability",
                    json_args=json.dumps({"id": preloaded_id}),
                    tool_call_id="load-preloaded",
                )
            }
        else:
            assert "CLOUDFLARE-01-BODY" in returns[-1].model_response_str()
            yield "preloaded skill loaded"

    runtime = ChatRuntime(
        pg_engine,
        provider_factory=lambda _: _FixtureProvider(
            FunctionModel(stream_function=stream)
        ),
        workspace_service=_PromptWorkspace(_skill_files(35)),  # type: ignore[arg-type]
    )
    test_app.state.chat_runtime = runtime
    try:
        await _post(user_client, uuid4(), "Use @cloudflare to inspect the setup")
        assert step == 2
    finally:
        await runtime.close()


async def test_capabilities_endpoint_exposes_skill_groups(
    user_client, test_app, pg_engine
) -> None:
    from test_workspace_prompt import _PromptWorkspace

    runtime = ChatRuntime(
        pg_engine,
        workspace_service=_PromptWorkspace(_skill_files(2)),  # type: ignore[arg-type]
    )
    test_app.state.chat_runtime = runtime
    try:
        response = await user_client.get("/api/capabilities")
        assert response.status_code == 200, response.text
        items = response.json()
        groups = {
            item["handle"]: item
            for item in items
            if item["kind"] == "skill_group"
        }
        assert "cloudflare" in groups
        assert groups["cloudflare"]["title"] == "cloudflare"
        assert "2 skills" in groups["cloudflare"]["description"]
        assert "cloudflare-01" in groups["cloudflare"]["description"]
    finally:
        await runtime.close()


async def test_skill_metadata_parsing_group_alias_and_prefix_grouping() -> None:
    grouped = parse_skill_manifest(
        "skills/cloudflare-d1/SKILL.md",
        b"---\nname: cloudflare-d1\ndescription: D1\nplugin: cloudflare\n---\nbody",
    )
    assert grouped.group == "cloudflare"
    assert grouped.plugin == "cloudflare"

    explicit = parse_skill_manifest(
        "skills/custom/SKILL.md",
        b"---\nname: custom\ndescription: Custom\ngroup: infra\n---\nbody",
    )
    assert explicit.group == "infra"

    skills = assign_skill_groups(
        (
            parse_skill_manifest(
                "skills/cloudflare-a/SKILL.md",
                b"---\nname: cloudflare-a\ndescription: A\n---\nbody",
            ),
            parse_skill_manifest(
                "skills/cloudflare-b/SKILL.md",
                b"---\nname: cloudflare-b\ndescription: B\n---\nbody",
            ),
            parse_skill_manifest(
                "skills/solo/SKILL.md",
                b"---\nname: solo\ndescription: S\n---\nbody",
            ),
        )
    )
    assert [skill.group for skill in skills] == ["cloudflare", "cloudflare", "general"]


async def test_skill_search_unit_recall_and_run_state_unlock() -> None:
    entries = tuple(
        SkillCatalogEntry(
            skill_id=personal_skill_id(f"cloudflare-{i:02d}"),
            name=f"cloudflare-{i:02d}",
            description=f"Cloudflare service {i}",
            group="cloudflare",
            path=f"skills/cloudflare-{i:02d}/SKILL.md",
        )
        for i in range(1, 8)
    )
    matches = search_skill_catalog(entries, query="service 3")
    assert [match["skill_id"] for match in matches] == [entries[2].skill_id]
    group_matches = search_skill_catalog(entries, group="cloudflare", limit=20)
    assert len(group_matches) == 7
    catalog = SkillCatalog(entries=entries, files={})
    state = build_skill_run_state(
        catalog,
        loaded_ids=frozenset({entries[0].skill_id}),
        mentions=("cloudflare",),
    )
    assert state.compact is False
    assert state.include is None
    assert entries[1].skill_id in state.preloaded_ids
    assert len(state.preloaded_ids) == 7


async def test_planning_adapter_persists_same_session_and_isolates_sessions(
    pg_engine,
) -> None:
    from pydantic_ai_harness.planning import PlanItem, TaskStatus

    database = PlanningDatabase(pg_engine)
    session_a, session_b = uuid4(), uuid4()
    store_a = database.store_for_session(session_a)
    await store_a.set_items(
        [
            PlanItem(
                id="step-1",
                content="Implement planning",
                status=TaskStatus.in_progress,
                active_form="Implementing planning",
            ),
            PlanItem(
                id="step-2",
                content="Verify persistence",
                status=TaskStatus.pending,
                active_form="Verifying persistence",
            ),
        ]
    )

    reloaded = database.store_for_session(session_a)
    items = await reloaded.get_items()
    assert [(item.id, item.content, item.status) for item in items] == [
        ("step-1", "Implement planning", TaskStatus.in_progress),
        ("step-2", "Verify persistence", TaskStatus.pending),
    ]

    await reloaded.update_item("step-1", status=TaskStatus.completed)
    updated = await database.store_for_session(session_a).get_item("step-1")
    assert updated is not None and updated.status is TaskStatus.completed

    other_store = database.store_for_session(session_b)
    assert await other_store.get_items() == []
    await other_store.add_item(PlanItem(id="other-1", content="Other session work"))
    assert [item.id for item in await store_a.get_items()] == ["step-1", "step-2"]
    assert [item.id for item in await other_store.get_items()] == ["other-1"]


async def test_planning_tools_persist_and_remind_only_in_same_session(
    user_client, test_app, pg_engine
) -> None:
    await _configure(pg_engine)
    session_a, session_b = uuid4(), uuid4()
    captured: list[str] = []
    step = 0

    async def stream(messages, info):
        nonlocal step
        serialized = ModelMessagesTypeAdapter.dump_json(messages).decode()
        captured.append(serialized)
        returns = [
            part
            for message in messages
            if hasattr(message, "parts")
            for part in message.parts
            if isinstance(part, ToolReturnPart)
        ]
        step += 1
        if step == 1:
            assert "write_plan" in {tool.name for tool in info.function_tools}
            assert "read_plan" in {tool.name for tool in info.function_tools}
            yield {
                0: DeltaToolCall(
                    name="write_plan",
                    json_args=json.dumps(
                        {
                            "items": [
                                {
                                    "id": "step-1",
                                    "content": "Ship PR1",
                                    "status": "in_progress",
                                    "active_form": "Shipping PR1",
                                }
                            ]
                        }
                    ),
                    tool_call_id="write-plan-1",
                )
            }
        elif step == 2:
            assert "Plan updated" in returns[-1].model_response_str()
            yield "plan written"
        elif step == 3:
            # Same session next turn sees an ephemeral plan reminder.
            assert "<plan-reminder>" in serialized
            assert "Ship PR1" in serialized
            yield "plan still visible"
        elif step == 4:
            # Different session never sees session A's plan.
            assert "<plan-reminder>" not in serialized
            assert "Ship PR1" not in serialized
            yield {
                0: DeltaToolCall(
                    name="read_plan",
                    json_args="{}",
                    tool_call_id="read-plan-b",
                )
            }
        else:
            assert "No plan yet" in returns[-1].model_response_str()
            yield "session b isolated"

    runtime = ChatRuntime(
        pg_engine,
        provider_factory=lambda _: _FixtureProvider(
            FunctionModel(stream_function=stream)
        ),
    )
    test_app.state.chat_runtime = runtime
    try:
        await _post(user_client, session_a, "make a plan for PR1")
        await _post(user_client, session_a, "what is my plan?")
        await _post(user_client, session_b, "show my plan")
        assert step == 5
        assert any("<plan-reminder>" in message for message in captured)
    finally:
        await runtime.close()


async def test_planning_store_is_not_mounted_on_restricted_agent(pg_engine) -> None:
    await _configure(pg_engine)
    runtime = ChatRuntime(pg_engine)
    try:
        # Restricted agent cannot expose planning tools on a message_only turn.
        from openctopus_server.db.models import Session, TurnRun, User

        user_id, session_id, turn_id, message_id = (uuid4() for _ in range(4))
        async with AsyncSession(pg_engine, expire_on_commit=False) as db:
            db.add(
                User(
                    id=user_id,
                    email=f"restricted-plan-{uuid4().hex[:8]}@test.invalid",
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
            from openctopus_server.db.models import Message

            db.add(
                Message(
                    id=message_id,
                    session_id=session_id,
                    message_kind="human",
                    content=[{"type": "text", "text": "hello"}],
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
        from openctopus_server.chat.types import TurnStart

        prepared = await runtime._prepare_turn(
            TurnStart(session_id, turn_id, (message_id,), None, "message_only")
        )
        assert prepared.tools == []
        assert prepared.skill_catalog == ()
    finally:
        await runtime.close()
