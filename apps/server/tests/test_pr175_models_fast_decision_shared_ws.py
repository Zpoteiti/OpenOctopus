"""Unit tests for PR #175: models, Dream, fast_decision hook, and shared workspaces."""

from __future__ import annotations

import json
import uuid
from contextlib import asynccontextmanager
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from deepagents.backends.protocol import ExecuteResponse, FileDownloadResponse

from ovo_server.agent.composite import CloudBackend
from ovo_server.agent.device_routing import build_routable_device_tools
from ovo_server.agent.multidevice import OnlineDevice
from ovo_server.agent.sandbox import (
    SharedWorkspaceMount,
    build_workspace_volumes,
)
from ovo_server.core.config import Settings
from ovo_server.services.dream import build_consolidation_prompt
from ovo_server.services.fast_decision import RiskDecision
from ovo_server.services.model_catalog import infer_model_capabilities
from ovo_server.services.model_resolver import _default_model_for_connection


def test_litellm_chat_and_responses_modes_preserved_without_name_filtering() -> None:
    assert "chat" in infer_model_capabilities("chat", "deep-research-max-preview-04-2026")
    assert "chat" in infer_model_capabilities("responses", "o3-deep-research")
    assert "chat" in infer_model_capabilities("chat", "gemini-2.5-flash")


def test_default_model_for_connection_respects_explicit_default() -> None:
    conn = MagicMock()
    conn.provider = "google_genai"
    conn.default_model = "gemini-2.5-flash"
    conn.allowed_models = None
    assert _default_model_for_connection(conn, required_capability="chat") == "gemini-2.5-flash"


def test_dream_consolidation_prompt_has_structured_sections() -> None:
    prompt = build_consolidation_prompt("# Existing\n- Likes Vim")
    for heading in (
        "## Profile",
        "## Preferences",
        "## Areas & Projects",
        "## People",
        "## Topics & Decisions",
    ):
        assert heading in prompt


def test_build_workspace_volumes_mounts_shared_workspaces_with_posix_readonly() -> None:
    settings = Settings(opensandbox_workspace_root="/srv/ovo-workspaces")
    mounts = [
        SharedWorkspaceMount(
            slug="team-docs",
            workspace_id="ws-ro-1",
            s3_prefix="workspaces/ws-ro-1",
            read_only=True,
        ),
        SharedWorkspaceMount(
            slug="project-alpha",
            workspace_id="ws-rw-2",
            s3_prefix="workspaces/ws-rw-2",
            read_only=False,
        ),
    ]
    volumes = build_workspace_volumes("tenant-1", settings, mounts)
    assert volumes is not None
    assert len(volumes) == 3
    assert volumes[0].mount_path == "/workspace"
    assert volumes[0].read_only is False
    assert volumes[1].mount_path == "/workspace/shared/team-docs"
    assert volumes[1].read_only is True
    assert volumes[2].mount_path == "/workspace/shared/project-alpha"
    assert volumes[2].read_only is False


@pytest.mark.asyncio
async def test_shared_workspace_sync_isolates_viewer_vs_editor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    written_primary: list[tuple[str, str, bytes]] = []
    written_prefix: list[tuple[str, str, bytes]] = []

    async def fake_write_bytes(_settings: Any, team_id: str, rel: str, data: bytes) -> None:
        written_primary.append((team_id, rel, data))

    async def fake_write_prefix_bytes(_settings: Any, prefix: str, rel: str, data: bytes) -> None:
        written_prefix.append((prefix, rel, data))

    monkeypatch.setattr("ovo_server.services.cloud_workspace.write_bytes", fake_write_bytes)
    monkeypatch.setattr(
        "ovo_server.services.cloud_workspace.write_prefix_bytes", fake_write_prefix_bytes
    )

    fake_sandbox = MagicMock()
    fake_sandbox.aexecute = AsyncMock(
        return_value=ExecuteResponse(
            output=json.dumps(
                [
                    "own.txt",
                    "shared/ro-ws/secret.txt",
                    "shared/rw-ws/notes.md",
                ]
            ),
            exit_code=0,
            truncated=False,
        )
    )
    fake_sandbox.adownload_files = AsyncMock(
        return_value=[
            FileDownloadResponse(path="/workspace/own.txt", content=b"mine", error=None),
            FileDownloadResponse(
                path="/workspace/shared/ro-ws/secret.txt", content=b"tampered", error=None
            ),
            FileDownloadResponse(
                path="/workspace/shared/rw-ws/notes.md", content=b"updated", error=None
            ),
        ]
    )

    team_id = uuid.uuid4()
    backend = CloudBackend(
        team_id=team_id,
        settings=Settings(),
        sandbox=fake_sandbox,
        shared_workspaces=[
            SharedWorkspaceMount(
                slug="ro-ws",
                workspace_id="ws-ro",
                s3_prefix="workspaces/ws-ro",
                read_only=True,
            ),
            SharedWorkspaceMount(
                slug="rw-ws",
                workspace_id="ws-rw",
                s3_prefix="workspaces/ws-rw",
                read_only=False,
            ),
        ],
    )
    await backend._sync_remote_sandbox_to_s3(fake_sandbox, initial_hashes={})

    assert written_primary == [(str(team_id), "own.txt", b"mine")]
    assert written_prefix == [("workspaces/ws-rw", "notes.md", b"updated")]


@pytest.mark.asyncio
async def test_desktop_input_click_runs_fast_decision_guard(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    device = OnlineDevice(
        device_id=uuid.uuid4(),
        name="desktop-box",
        platform="linux",
        allow_exec=True,
        allow_file_write=True,
        allow_web_fetch=True,
        allow_browser=True,
        online=True,
        allow_screen=True,
        allow_input=True,
        effective_role="owner",
    )

    async def fake_roster(*_a: Any, **_k: Any) -> list[OnlineDevice]:
        return [device]

    rpc_calls: list[dict[str, Any]] = []

    async def fake_rpc_call(self: Any, **kwargs: Any) -> Any:
        rpc_calls.append(kwargs)
        res = MagicMock()
        res.ok = True
        res.result = {"ok": True}
        return res

    @asynccontextmanager
    async def fake_session() -> Any:
        yield MagicMock()

    fake_db = MagicMock()
    fake_db.session = fake_session

    monkeypatch.setattr("ovo_server.agent.device_routing.build_device_roster", fake_roster)
    monkeypatch.setattr("ovo_server.services.device_rpc.DeviceRpcService.call", fake_rpc_call)

    async def fake_decide_risk(*_a: Any, **kwargs: Any) -> RiskDecision:
        label = str(kwargs.get("target_label") or "")
        if "Delete" in label:
            return RiskDecision(
                risk="high",
                require_confirmation=True,
                reason="risky_control_hard_floor:Delete",
                model_used="deterministic_floor",
            )
        return RiskDecision(
            risk="low",
            require_confirmation=False,
            reason="safe_click",
            model_used="fast-model",
        )

    monkeypatch.setattr("ovo_server.services.fast_decision.decide_risk", fake_decide_risk)

    tools = build_routable_device_tools(
        database=fake_db,
        bus=MagicMock(),
        settings=Settings(),
        team_id=uuid.uuid4(),
        user_id=uuid.uuid4(),
    )
    click_tool = {t.name: t for t in tools}["device_input_click"]

    blocked = json.loads(
        await click_tool.ainvoke(
            {"x": 100, "y": 200, "label": "Delete Account", "target_device": "desktop-box"}
        )
    )
    assert blocked["error"] == "confirmation_required"
    assert blocked["require_confirmation"] is True
    assert len(rpc_calls) == 0

    allowed = json.loads(
        await click_tool.ainvoke(
            {"x": 100, "y": 200, "label": "Search", "target_device": "desktop-box"}
        )
    )
    assert allowed == {"ok": True}
    assert len(rpc_calls) == 1

    confirmed = json.loads(
        await click_tool.ainvoke(
            {
                "x": 100,
                "y": 200,
                "label": "Delete Account",
                "confirmed": True,
                "target_device": "desktop-box",
            }
        )
    )
    assert confirmed == {"ok": True}
    assert len(rpc_calls) == 2
