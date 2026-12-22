"""HITL cross-replica tests: interrupt on replica A, resume on replica B.

Two fully independent ``Database`` connections (fresh engine + fresh saver
pool + fresh saver instance each) prove zero in-process state: replica B
never sees replica A's memory, yet resumes the interrupted run from
PostgreSQL alone via ``Command(resume=...)``.

Also covers the permission-mode matrix (read_only / request_review / turbo).
"""

from __future__ import annotations

import asyncio
import uuid

import pytest
from langchain_core.tools import tool

from ovo_server.agent.runtime import (
    AgentRuntime,
    RunRequest,
    build_interrupt_on,
)
from ovo_server.core.config import Settings
from ovo_server.core.db import Database
from ovo_server.core.nats import NatsBus
from tests.fake_model import ScriptedModel, final_message, tool_call_message


@tool
def execute(command: str) -> str:
    """Run a shell command (gated sensitive tool)."""
    return f"ran:{command}"


def _run_request(session_id: uuid.UUID) -> RunRequest:
    return RunRequest(
        team_id=uuid.uuid4(),
        session_id=session_id,
        user_id=uuid.uuid4(),
        content="please run it",
        permission_mode="request_review",
    )


async def test_interrupt_on_a_resume_on_b(settings: Settings, bus: NatsBus) -> None:
    """The core roadmap gate: A interrupts, B resumes and completes."""
    session_id = uuid.uuid4()

    db_a = await Database.connect(settings)
    db_b = await Database.connect(settings)
    try:
        runtime_a = AgentRuntime(db_a, bus, settings)
        runtime_b = AgentRuntime(db_b, bus, settings)

        # --- Replica A: run turns into a HITL interrupt. ---
        model_a = ScriptedModel(
            responses=[
                tool_call_message("execute", {"command": "ls"}, call_id="call-a"),
                final_message("finished on A"),
            ]
        )
        outcome_a = await runtime_a.run(
            _run_request(session_id), model=model_a, tools=[execute]
        )
        assert outcome_a.interrupted, "replica A should have suspended on HITL"
        assert outcome_a.interrupt_payload.get("action_requests"), "no action request recorded"

        # --- Replica B: sees the pending approval from PostgreSQL only. ---
        pending = await runtime_b.get_pending_approval(session_id)
        assert pending is not None, "replica B cannot see the pending approval"
        assert pending["allowed_decisions"], "allowed decisions missing"

        # --- Replica B: resume with a fresh model instance and complete. ---
        model_b = ScriptedModel(
            responses=[
                tool_call_message("execute", {"command": "ls"}, call_id="call-b"),
                final_message("finished on B"),
            ]
        )
        outcome_b = await runtime_b.resume(
            _run_request(session_id),
            model=model_b,
            decisions=[{"type": "approve"}],
            tools=[execute],
        )
        assert not outcome_b.interrupted, "resume should complete the run"
        assert outcome_b.final_text == "finished on B"
    finally:
        await db_a.close()
        await db_b.close()


async def test_reject_decision_is_honored(settings: Settings, bus: NatsBus) -> None:
    """A reject decision feeds the rejection back to the model, no tool runs."""
    session_id = uuid.uuid4()
    db = await Database.connect(settings)
    try:
        runtime = AgentRuntime(db, bus, settings)
        model = ScriptedModel(
            responses=[
                tool_call_message("execute", {"command": "rm -rf /"}, call_id="call-r"),
                final_message("understood, skipping"),
            ]
        )
        outcome = await runtime.run(_run_request(session_id), model=model, tools=[execute])
        assert outcome.interrupted

        final = await runtime.resume(
            _run_request(session_id),
            model=model,
            decisions=[{"type": "reject", "message": "too risky"}],
            tools=[execute],
        )
        assert not final.interrupted
        assert final.final_text == "understood, skipping"
    finally:
        await db.close()


async def test_no_pending_approval_when_not_interrupted(settings: Settings, bus: NatsBus) -> None:
    """A completed run leaves no pending approval for other replicas."""
    session_id = uuid.uuid4()
    db = await Database.connect(settings)
    try:
        runtime = AgentRuntime(db, bus, settings)
        model = ScriptedModel(responses=[final_message("no tools needed")])
        outcome = await runtime.run(_run_request(session_id), model=model, tools=[])
        assert not outcome.interrupted
        assert outcome.final_text == "no tools needed"

        assert await runtime.get_pending_approval(session_id) is None
    finally:
        await db.close()


# -- permission matrix ---------------------------------------------------------------


def test_interrupt_matrix_read_only() -> None:
    matrix = build_interrupt_on("read_only")
    # Step 3/5B hardening: all mutating cloud, device, and self-mgmt write tools require review.
    assert set(matrix) == {
        "execute",
        "write_file",
        "edit_file",
        "delete",
        "device_exec",
        "device_file_write",
        "device_file_delete",
        "device_browser_action",
        "device_mcp_call",
        "device_input_click",
        "device_input_scroll",
        "device_input_type",
        "device_input_hotkey",
        "device_fast_action",
        "ovo_share_device",
        "ovo_share_workspace",
        "ovo_join_org",
        "ovo_configure_mcp",
        "ovo_manage_mcp",
        "ovo_configure_model",
        "ovo_configure_channel",
        "ovo_manage_channel",
        "ovo_create_skill_draft",
    }
    for config in matrix.values():
        assert config is not None
        assert config["allowed_decisions"] == ["approve", "reject"]


def test_interrupt_matrix_request_review() -> None:
    matrix = build_interrupt_on("request_review")
    for config in matrix.values():
        assert config is not None
        assert config["allowed_decisions"] == ["approve", "edit", "reject", "respond"]


def test_interrupt_matrix_turbo_is_silent() -> None:
    assert build_interrupt_on("turbo") == {}


def test_interrupt_matrix_rejects_unknown_mode() -> None:
    with pytest.raises(ValueError):
        build_interrupt_on("yolo")


async def test_turbo_mode_does_not_interrupt(settings: Settings, bus: NatsBus) -> None:
    """turbo auto-approves: the same scripted run completes without suspension."""
    session_id = uuid.uuid4()
    db = await Database.connect(settings)
    try:
        runtime = AgentRuntime(db, bus, settings)
        request = _run_request(session_id)
        request = RunRequest(
            team_id=request.team_id,
            session_id=session_id,
            user_id=request.user_id,
            content=request.content,
            permission_mode="turbo",
        )
        model = ScriptedModel(
            responses=[
                tool_call_message("execute", {"command": "ls"}, call_id="call-t"),
                final_message("turbo done"),
            ]
        )
        outcome = await asyncio.wait_for(
            runtime.run(request, model=model, tools=[execute]), timeout=30.0
        )
        assert not outcome.interrupted
        assert outcome.final_text == "turbo done"
    finally:
        await db.close()
