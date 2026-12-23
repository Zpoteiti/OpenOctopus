"""CompositeBackend end-to-end tests (Phase 2 P2-PR1).

The device WebSocket lives on the session-scoped uvicorn replica (a separate
process); the pytest process acts as a THIRD node that builds the agent and
the CompositeBackend. Routing proof:

- ``/device/<id>/*`` -> DeviceBackend -> NATS RPC -> the WS-holding replica
  -> the simulated device (cross-process, zero in-process state).
- ``/workspace/*``       -> CloudBackend -> the team's durable S3 workspace.
- ``/``              -> aggregated root (cloud entries + device route dirs).
- A full agent turn whose scripted model calls the ``ls`` tool on
  ``/device/<id>/`` completes with the device's file listing in the tool
  result, checkpointed in PostgreSQL.
"""

from __future__ import annotations

import tempfile
import uuid
from pathlib import Path
from typing import Any, cast

import httpx
import pytest
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.runnables import RunnableConfig
from langgraph.graph.state import CompiledStateGraph

from ovo_server.agent.composite import build_composite_backend
from ovo_server.agent.runtime import AgentRuntime, RunRequest
from ovo_server.core.config import Settings
from ovo_server.core.db import Database
from ovo_server.core.nats import NatsBus
from ovo_server.services import cloud_workspace
from tests.conftest import auth_header, register_user
from tests.device_sim import SimulatedDevice


class DeviceProbeModel(BaseChatModel):
    """Scripted model: one ``ls`` tool call on the device route, then done."""

    device_id: str

    @property
    def _llm_type(self) -> str:
        return "device-probe"

    def bind_tools(self, tools: Any, *args: Any, **kwargs: Any) -> Any:
        return self

    async def bind_tools_async(self, tools: Any, *args: Any, **kwargs: Any) -> Any:
        return self

    def _generate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: Any = None,
        **kwargs: Any,
    ) -> Any:
        saw_tool_result = any(isinstance(m, ToolMessage) for m in messages)
        if not saw_tool_result:
            return ChatResult(
                generations=[
                    ChatGeneration(
                        message=AIMessage(
                            content="listing the device",
                            tool_calls=[
                                {
                                    "name": "ls",
                                    "args": {"path": f"/device/{self.device_id}/"},
                                    "id": "probe-ls",
                                }
                            ],
                        )
                    )
                ]
            )
        return ChatResult(
            generations=[ChatGeneration(message=AIMessage(content="done"))]
        )


@pytest.fixture(scope="module")
async def paired_device_env(api_client: httpx.AsyncClient, api_base_url: str) -> dict[str, Any]:
    """Pair a simulated device on the session replica; return identity + root."""
    token, user = await register_user(api_client, display_name="Composite Tester")
    team_response = await api_client.get(
        "/api/v2/teams/me/space", headers=auth_header(token)
    )
    assert team_response.status_code == 200, team_response.text
    team_id = str(team_response.json()["id"])

    code_response = await api_client.post(
        f"/api/v2/teams/{team_id}/devices/pairing-codes",
        headers=auth_header(token),
    )
    assert code_response.status_code == 201, code_response.text

    root = Path(tempfile.mkdtemp(prefix="ovo-composite-"))
    (root / "notes.txt").write_text("composite-notes", encoding="utf-8")
    (root / "scripts").mkdir()
    (root / "scripts" / "run.sh").write_text("echo hi", encoding="utf-8")

    device = SimulatedDevice(api_base_url, root, token)
    paired = await device.connect_and_pair(
        str(code_response.json()["code"]), device_name="composite-probe", platform="linux"
    )
    try:
        yield {
            "token": token,
            "user_id": uuid.UUID(str(user["id"])),
            "team_id": uuid.UUID(team_id),
            "device_id": paired.device_id,
            "root": root,
        }
    finally:
        await device.close()


async def test_device_route_travels_nats(
    database: Database, bus: NatsBus, settings: Settings, paired_device_env: dict[str, Any]
) -> None:
    """This process holds no WebSocket; the device route still answers."""
    composite = await build_composite_backend(
        database, bus, settings, paired_device_env["team_id"]
    )
    assert composite is not None

    device_id = paired_device_env["device_id"]
    ls_result = await composite.als(f"/device/{device_id}/")
    assert ls_result.error is None
    # CompositeBackend remaps device-relative entries onto the full composite
    # path, so the agent sees one unified namespace.
    names = {entry["path"] for entry in ls_result.entries}
    assert names == {f"/device/{device_id}/notes.txt", f"/device/{device_id}/scripts"}

    read_result = await composite.aread(f"/device/{device_id}/notes.txt")
    assert read_result.error is None
    assert read_result.file_data is not None
    assert read_result.file_data["content"] == "composite-notes"


async def test_cloud_route_is_durable_s3(
    database: Database, bus: NatsBus, settings: Settings, paired_device_env: dict[str, Any]
) -> None:
    """``/workspace/*`` writes land in the team's S3 workspace (survives the run)."""
    composite = await build_composite_backend(
        database, bus, settings, paired_device_env["team_id"]
    )
    assert composite is not None

    write_result = await composite.awrite("/workspace/notes.txt", "durable-cloud-note")
    assert write_result.error is None

    read_result = await composite.aread("/workspace/notes.txt")
    assert read_result.file_data is not None
    assert read_result.file_data["content"] == "durable-cloud-note"

    # The object really exists in S3 under the team prefix (durable tier).
    listing = await cloud_workspace.list_directory(
        settings, str(paired_device_env["team_id"]), "."
    )
    assert any(entry.path == "notes.txt" and not entry.is_dir for entry in listing)


async def test_root_aggregation_lists_device_routes(
    database: Database, bus: NatsBus, settings: Settings, paired_device_env: dict[str, Any]
) -> None:
    """``/`` aggregates the cloud default plus every device route directory."""
    composite = await build_composite_backend(
        database, bus, settings, paired_device_env["team_id"]
    )
    assert composite is not None

    root = await composite.als("/")
    assert root.error is None
    route_dirs = [
        entry
        for entry in root.entries
        if entry["is_dir"] and entry["path"].startswith("/device/")
    ]
    expected_route = f"/device/{paired_device_env['device_id']}/"
    assert any(entry["path"] == expected_route for entry in route_dirs)


async def test_agent_turn_lists_device_files(
    database: Database, bus: NatsBus, settings: Settings, paired_device_env: dict[str, Any]
) -> None:
    """A full agent turn routes ``ls /device/<id>/`` through NATS to the device."""
    runtime = AgentRuntime(database, bus, settings)
    session_id = uuid.uuid4()
    request = RunRequest(
        team_id=paired_device_env["team_id"],
        session_id=session_id,
        user_id=paired_device_env["user_id"],
        content="list the device root",
        permission_mode="turbo",
    )

    outcome = await runtime.run(
        request,
        model=DeviceProbeModel(device_id=str(paired_device_env["device_id"])),
        tools=[],
    )
    assert not outcome.interrupted
    assert outcome.final_text == "done"

    # The tool result is checkpointed in PostgreSQL and carries the device listing.
    inspector = AgentRuntime(database, bus, settings)
    agent: CompiledStateGraph[Any, Any, Any, Any] = inspector.build_agent(
        DeviceProbeModel(device_id=str(paired_device_env["device_id"])), "turbo", tools=[]
    )
    state = await agent.aget_state(
        cast(RunnableConfig, {"configurable": {"thread_id": str(session_id)}})
    )
    tool_contents = [
        str(message.content)
        for message in state.values.get("messages", [])
        if isinstance(message, ToolMessage) and message.name == "ls"
    ]
    assert tool_contents, "no ls tool result was checkpointed"
    assert any("notes.txt" in content for content in tool_contents), tool_contents
