"""M5-PR1: per-device hard capability switches and full device execution audit.

Covers the server-side hard gate (L1), the wire compatibility for old Protocol
v3 clients, the L3 ``device.exec`` audit trail, and the audit category filter.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any
from uuid import UUID, uuid4

from openctopus_server.devices.protocol import (
    DeviceConfigFrame,
    ToolResultFrame,
    _device_config_wire_dict,
    new_uuid7,
)
from openctopus_server.errors.codes import ErrorCode
from openctopus_server.tools.base import Tool, ToolContext, ToolResult
from openctopus_server.tools.device_field import DEVICE_FIELD_NAME
from openctopus_server.tools.registry import (
    _EXEC_SCHEMA,
    DeviceExecAuditRecord,
    ResolvedDeviceTarget,
    ToolRegistry,
    _ClientOnlyTool,
    _device_exec_audit_summary,
)

_EXEC_REPORT = "\n".join(
    [
        f"session_id={new_uuid7()}",
        "status=exited",
        "tty=false",
        "shell=bash",
        "login=false",
        "exit_code=0",
        "signal=null",
        "reason=",
        "elapsed_ms=123",
        "cwd=/home/user/openoctopus/workspace",
        "stdout=",
        "stderr=",
        "output=",
    ]
)


@dataclass
class _Dispatcher:
    content: str = _EXEC_REPORT
    code: str | None = None
    calls: list[dict[str, object]] = field(default_factory=list)

    async def dispatch_tool(self, **kwargs: object) -> ToolResultFrame:
        self.calls.append(kwargs)
        return ToolResultFrame(
            id=new_uuid7(),
            content=self.content,
            is_error=self.code is not None,
            code=self.code,
        )


class _RoutedTool(Tool):
    """A ROUTING_ONLY tool with a caller-chosen name (write_file, web_fetch…)."""

    def __init__(self, name: str) -> None:
        self._name = name

    def name(self) -> str:
        return self._name

    def schema(self) -> dict[str, Any]:
        return {
            "name": self._name,
            "description": f"Test tool {self._name}",
            "input_schema": {
                "type": "object",
                "properties": {"path": {"type": "string"}},
                "required": ["path"],
                "additionalProperties": False,
            },
        }

    async def execute(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        del args, ctx
        return ToolResult(content="device ok")


def _target(
    *,
    allow_exec: bool = True,
    allow_file_write: bool = True,
    allow_web_fetch: bool = True,
) -> ResolvedDeviceTarget:
    return ResolvedDeviceTarget(
        device_id=uuid4(),
        owner_id=uuid4(),
        canonical_name="laptop",
        role="owner",
        workspace_path="~/openoctopus/workspace",
        allow_exec=allow_exec,
        allow_file_write=allow_file_write,
        allow_web_fetch=allow_web_fetch,
    )


def _registry(
    *,
    target: ResolvedDeviceTarget,
    tools: tuple[Tool, ...],
    audit: list[DeviceExecAuditRecord],
) -> ToolRegistry:
    async def resolve(_user_id: UUID, _name: str) -> ResolvedDeviceTarget:
        return target

    async def sink(record: DeviceExecAuditRecord) -> None:
        audit.append(record)

    return ToolRegistry(
        tools,
        device_resolver=resolve,
        device_exec_audit=sink,
    )


def test_config_frame_omits_default_capabilities_on_the_wire() -> None:
    """Old Protocol v3 clients forbid unknown fields; default-True keys stay off the wire."""

    frame = DeviceConfigFrame(
        workspace_path="~/work",
        restrict_to_workspace=True,
        ssrf_denylist=[],
    )
    config = _device_config_wire_dict(frame, exclude_none=True)
    assert "allow_exec" not in config
    assert "allow_file_write" not in config
    assert "allow_web_fetch" not in config
    assert config["restrict_to_workspace"] is True


def test_config_frame_keeps_disabled_capabilities_on_the_wire() -> None:
    frame = DeviceConfigFrame(
        workspace_path="~/work",
        restrict_to_workspace=True,
        allow_exec=False,
        allow_file_write=False,
        allow_web_fetch=False,
        ssrf_denylist=[],
    )
    config = _device_config_wire_dict(frame, exclude_none=True)
    assert config["allow_exec"] is False
    assert config["allow_file_write"] is False
    assert config["allow_web_fetch"] is False


async def test_disabled_exec_hard_denies_and_audits_the_denial() -> None:
    audit: list[DeviceExecAuditRecord] = []
    target = _target(allow_exec=False)
    registry = _registry(
        target=target,
        tools=(_ClientOnlyTool("exec", _EXEC_SCHEMA),),
        audit=audit,
    )
    dispatcher = _Dispatcher()

    result = await registry.execute(
        name="exec",
        args={"command": "rm -rf /", DEVICE_FIELD_NAME: "laptop"},
        ctx=ToolContext(user_id=target.owner_id, session_id=uuid4()),
        device_targets={"laptop": target.device_id},
        device_registry=dispatcher,
    )

    assert result.is_error is True
    assert result.code is ErrorCode.DEVICE_CAPABILITY_DISABLED
    assert dispatcher.calls == []
    assert len(audit) == 1
    record = audit[0]
    assert record.verdict == "denied_by_policy"
    assert record.succeeded is False
    assert record.device_id == target.device_id
    assert record.command == "rm -rf /"


async def test_disabled_file_write_hard_denies_mutations_but_not_reads() -> None:
    audit: list[DeviceExecAuditRecord] = []
    target = _target(allow_file_write=False)
    registry = _registry(
        target=target,
        tools=(_RoutedTool("write_file"), _RoutedTool("read_file")),
        audit=audit,
    )
    dispatcher = _Dispatcher()
    ctx = ToolContext(user_id=target.owner_id, session_id=uuid4())

    denied = await registry.execute(
        name="write_file",
        args={"path": "notes.txt", DEVICE_FIELD_NAME: "laptop"},
        ctx=ctx,
        device_targets={"laptop": target.device_id},
        device_registry=dispatcher,
    )
    allowed = await registry.execute(
        name="read_file",
        args={"path": "notes.txt", DEVICE_FIELD_NAME: "laptop"},
        ctx=ctx,
        device_targets={"laptop": target.device_id},
        device_registry=dispatcher,
    )

    assert denied.is_error is True
    assert denied.code is ErrorCode.DEVICE_CAPABILITY_DISABLED
    assert allowed.is_error is False
    assert len(dispatcher.calls) == 1


async def test_disabled_web_fetch_hard_denies_device_site_only() -> None:
    audit: list[DeviceExecAuditRecord] = []
    target = _target(allow_web_fetch=False)
    registry = _registry(
        target=target,
        tools=(_RoutedTool("web_fetch"),),
        audit=audit,
    )
    dispatcher = _Dispatcher()
    ctx = ToolContext(user_id=target.owner_id, session_id=uuid4())

    denied = await registry.execute(
        name="web_fetch",
        args={"url": "https://example.com", DEVICE_FIELD_NAME: "laptop"},
        ctx=ctx,
        device_targets={"laptop": target.device_id},
        device_registry=dispatcher,
    )

    assert denied.is_error is True
    assert denied.code is ErrorCode.DEVICE_CAPABILITY_DISABLED
    assert dispatcher.calls == []


async def test_allowed_exec_runs_and_audits_exit_code_cwd_and_duration() -> None:
    audit: list[DeviceExecAuditRecord] = []
    target = _target()
    registry = _registry(
        target=target,
        tools=(_ClientOnlyTool("exec", _EXEC_SCHEMA),),
        audit=audit,
    )
    dispatcher = _Dispatcher()

    result = await registry.execute(
        name="exec",
        args={"command": "git status", DEVICE_FIELD_NAME: "laptop"},
        ctx=ToolContext(user_id=target.owner_id, session_id=uuid4()),
        device_targets={"laptop": target.device_id},
        device_registry=dispatcher,
    )

    assert result.is_error is False
    assert len(dispatcher.calls) == 1
    assert len(audit) == 1
    record = audit[0]
    assert record.verdict == "auto_allowed"
    assert record.succeeded is True
    assert record.exit_code == 0
    assert record.elapsed_ms == 123
    assert record.cwd == "/home/user/openoctopus/workspace"
    assert record.command == "git status"


async def test_failed_exec_is_audited_as_failed() -> None:
    audit: list[DeviceExecAuditRecord] = []
    target = _target()
    registry = _registry(
        target=target,
        tools=(_ClientOnlyTool("exec", _EXEC_SCHEMA),),
        audit=audit,
    )
    dispatcher = _Dispatcher(
        content="\n".join(
            [
                f"session_id={new_uuid7()}",
                "status=exited",
                "exit_code=1",
                "elapsed_ms=7",
                "cwd=/home/user",
            ]
        ),
        code="tool_exec_failed",
    )

    result = await registry.execute(
        name="exec",
        args={"command": "false", DEVICE_FIELD_NAME: "laptop"},
        ctx=ToolContext(user_id=target.owner_id, session_id=uuid4()),
        device_targets={"laptop": target.device_id},
        device_registry=dispatcher,
    )

    assert result.is_error is True
    assert len(audit) == 1
    assert audit[0].verdict == "auto_allowed"
    assert audit[0].succeeded is False
    assert audit[0].exit_code == 1


def test_audit_summary_is_secret_free_and_bounded() -> None:
    record = DeviceExecAuditRecord(
        user_id=uuid4(),
        session_id=uuid4(),
        device_id=uuid4(),
        device_name="laptop",
        command="x" * 2_000,
        cwd="/home/user",
        verdict="auto_allowed",
        exit_code=0,
        elapsed_ms=5,
        succeeded=True,
    )
    summary = _device_exec_audit_summary(record)
    assert "verdict=auto_allowed" in summary
    assert "exit_code=0" in summary
    assert "elapsed_ms=5" in summary
    assert "cwd=/home/user" in summary
    assert "..." in summary
    assert "OPENOCTOPUS_" not in summary


async def test_device_exec_audit_sink_persists_rows(pg_engine: Any) -> None:
    """The engine-backed sink writes ``device.exec`` rows into the audit trail."""

    from sqlalchemy import select, text
    from sqlalchemy.ext.asyncio import AsyncSession

    from openctopus_server.db.models import AgentSelfAuditLog
    from openctopus_server.tools.registry import _device_exec_audit_sink

    async with pg_engine.begin() as conn:
        rows_user = (
            await conn.execute(
                text(
                    "INSERT INTO users (email, password_hash, name) "
                    "VALUES ('audit-sink@test.com', 'hash', 'Sink') RETURNING id"
                )
            )
        ).scalar_one()

    sink = _device_exec_audit_sink(pg_engine)
    device_id = uuid4()
    await sink(
        DeviceExecAuditRecord(
            user_id=rows_user,
            session_id=None,
            device_id=device_id,
            device_name="laptop",
            command="git status",
            cwd="/home/user",
            verdict="auto_allowed",
            exit_code=0,
            elapsed_ms=42,
            succeeded=True,
        )
    )
    await sink(
        DeviceExecAuditRecord(
            user_id=rows_user,
            session_id=None,
            device_id=device_id,
            device_name="laptop",
            command="rm -rf /",
            cwd=None,
            verdict="denied_by_policy",
            exit_code=None,
            elapsed_ms=None,
            succeeded=False,
        )
    )

    async with AsyncSession(pg_engine, expire_on_commit=False) as db:
        rows = (
            (
                await db.execute(
                    select(AgentSelfAuditLog)
                    .where(AgentSelfAuditLog.user_id == rows_user)
                    .order_by(AgentSelfAuditLog.created_at)
                )
            )
            .scalars()
            .all()
        )

    assert len(rows) == 2
    assert {row.action for row in rows} == {"device.exec"}
    assert {row.target_type for row in rows} == {"device"}
    assert {row.target_id for row in rows} == {str(device_id)}
    assert {row.status for row in rows} == {"ok", "denied"}
    assert {row.actor_kind for row in rows} == {"agent"}
    summaries = [row.summary for row in rows]
    assert any("verdict=auto_allowed" in summary and "exit_code=0" in summary for summary in summaries)
    assert any("verdict=denied_by_policy" in summary for summary in summaries)
    assert not any("OPENOCTOPUS_" in summary for summary in summaries)


async def test_device_capabilities_rest_contract(user_client: Any) -> None:
    register = await user_client.post(
        "/api/auth/register",
        json={"email": "caps@test.com", "password": "testpassword", "name": "Caps"},
    )
    assert register.status_code == 201
    jwt = register.json()["jwt"]
    headers = {"Authorization": f"Bearer {jwt}"}

    created = await user_client.post(
        "/api/devices",
        headers=headers,
        json={"name": "caps-laptop", "allow_exec": False, "allow_file_write": False},
    )
    assert created.status_code == 201, created.text
    device = created.json()["device"]
    assert device["allow_exec"] is False
    assert device["allow_file_write"] is False
    assert device["allow_web_fetch"] is True

    listed = await user_client.get("/api/devices", headers=headers)
    assert listed.status_code == 200
    assert listed.json()[0]["allow_exec"] is False

    patched = await user_client.patch(
        "/api/devices/caps-laptop/config",
        headers=headers,
        json={
            "base_config_revision": device["config_revision"],
            "allow_exec": True,
            "allow_file_write": True,
            "allow_web_fetch": False,
        },
    )
    assert patched.status_code == 200, patched.text

    listed_after = await user_client.get("/api/devices", headers=headers)
    after = listed_after.json()[0]
    assert after["allow_exec"] is True
    assert after["allow_file_write"] is True
    assert after["allow_web_fetch"] is False
    assert after["config_revision"] == device["config_revision"] + 1


async def test_audit_category_filter_separates_device_execution(
    user_client: Any,
    pg_engine: Any,
) -> None:
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import AsyncSession

    from openctopus_server.db.models import AgentSelfAuditLog
    from openctopus_server.services import self_audit

    register = await user_client.post(
        "/api/auth/register",
        json={"email": "audit-filter@test.com", "password": "testpassword", "name": "Audit"},
    )
    assert register.status_code == 201
    identity = register.json()
    headers = {"Authorization": f"Bearer {identity['jwt']}"}
    user_id = UUID(identity["user"]["id"])

    async with AsyncSession(pg_engine, expire_on_commit=False) as db:
        other_id = (
            await db.execute(
                text(
                    "INSERT INTO users (email, password_hash, name) "
                    "VALUES ('other-filter@test.com', 'hash', 'Other') RETURNING id"
                )
            )
        ).scalar_one()
        await self_audit.record(
            db,
            user_id=user_id,
            session_id=None,
            actor_kind="agent",
            action="device.exec",
            target_type="device",
            target_id=str(uuid4()),
            summary="device=laptop verdict=auto_allowed",
            status="ok",
        )
        await self_audit.record(
            db,
            user_id=user_id,
            session_id=None,
            actor_kind="agent",
            action="ovo.create_skill",
            target_type="skill",
            target_id="skill-1",
            summary="created skill",
            status="ok",
        )
        await db.execute(
            AgentSelfAuditLog.__table__.insert().values(
                user_id=other_id,
                actor_kind="agent",
                action="device.exec",
                target_type="device",
                target_id="other-device",
                summary="other user",
                status="ok",
            )
        )
        await db.commit()

    all_rows = await user_client.get("/api/audit/self", headers=headers)
    assert all_rows.status_code == 200
    assert len(all_rows.json()["items"]) == 2

    device_only = await user_client.get("/api/audit/self?category=device_exec", headers=headers)
    assert device_only.status_code == 200
    items = device_only.json()["items"]
    assert len(items) == 1
    assert items[0]["action"] == "device.exec"

    self_only = await user_client.get("/api/audit/self?category=self_manage", headers=headers)
    assert self_only.status_code == 200
    items = self_only.json()["items"]
    assert len(items) == 1
    assert items[0]["action"] == "ovo.create_skill"
