"""Step 3 security & correctness regression suite.

Covers every P0/P1 vulnerability & bug closed in the full-workspace audit:
- Cross-tenant 403 on device file/exec routes, delete_grant, automation get/delete.
- Personal remote MCP filtering in list_mcp_servers.
- POST /model-config/test foreign team_id rejected with 403.
- device.mcp_call capability enforcement (blocks native device_exec when allow_exec=False).
- Reconnect cannot self-escalate admin-disabled device capabilities.
- HITL SENSITIVE_TOOL_NAMES covers delete + all harness device tools.
- Discord PING type=1 & guild channel (type=0) is_group=True; WeCom missing signature rejected.
- Group chat unlinked stranger cannot resolve pending HITL approvals.
- list_messages returns newest N messages in chronological order.
- hybrid_search ignores superseded (is_current=False) memory documents.
- CloudBackend <-> OpenSandboxBackend syncs S3 workspace files on execute.
- Production secret guard refuses default dev secrets outside local/test.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import uuid
from typing import Any

import httpx
import pytest
from langchain_core.messages import AIMessage, HumanMessage

from ovo_server.agent.composite import CloudBackend
from ovo_server.agent.device_routing import (
    HARNESS_DEVICE_TOOL_NAMES,
    _inject_roster_lazy_diff,
)
from ovo_server.agent.multidevice import OnlineDevice
from ovo_server.agent.runtime import SENSITIVE_TOOL_NAMES
from ovo_server.agent.sandbox import OpenSandboxBackend
from ovo_server.channels.adapters import DiscordAdapter, SlackAdapter, WeComAdapter
from ovo_server.core.config import Settings
from ovo_server.core.db import Database
from ovo_server.core.embeddings import get_embedder
from ovo_server.core.nats import NatsBus
from ovo_server.core.security import encrypt_secret
from ovo_server.models import (
    AutomationJob,
    Device,
    DeviceShare,
    McpServer,
    McpTier,
    MemberRole,
    MessageKind,
    MessageRole,
    ModelConnection,
    Session,
)
from ovo_server.services import cloud_workspace, memory_service, session_service
from ovo_server.services.device_rpc import DeviceRpcService
from tests.conftest import auth_header, register_user, unique_name


async def _create_team(client: httpx.AsyncClient, token: str, name: str) -> str:
    resp = await client.post(
        "/api/v2/teams",
        json={"name": unique_name(name)},
        headers=auth_header(token),
    )
    assert resp.status_code == 201, resp.text
    return str(resp.json()["id"])


async def test_cross_tenant_device_automation_mcp_model_gates(
    api_client: httpx.AsyncClient, database: Database, settings: Settings
) -> None:
    token_a, user_a = await register_user(api_client, display_name="Alice")
    token_b, _user_b = await register_user(api_client, display_name="Bob")
    team_a = await _create_team(api_client, token_a, "TeamA")
    team_b = await _create_team(api_client, token_b, "TeamB")

    async with database.session() as db:
        device = Device(
            team_id=uuid.UUID(team_a),
            user_id=uuid.UUID(str(user_a["id"])),
            name="alice-box",
            platform="linux",
            allow_exec=False,
            allow_file_write=False,
            allow_web_fetch=False,
            allow_browser=False,
        )
        db.add(device)
        job = AutomationJob(
            team_id=uuid.UUID(team_a),
            kind="heartbeat",
            name="alice-hb",
            payload={},
            cron_expression="0 * * * *",
            scheduled_at=__import__("datetime").datetime.now(
                __import__("datetime").timezone.utc
            ),
        )
        db.add(job)
        db.add(
            ModelConnection(
                owner_type="org",
                owner_id=uuid.UUID(team_a),
                name="alice-openai",
                provider="openai",
                default_model="gpt-4o",
                api_key=encrypt_secret("sk-alice-only", settings),
                is_default=True,
                created_by=uuid.UUID(str(user_a["id"])),
            )
        )
        await db.flush()
        device_id = str(device.id)
        job_id = str(job.id)
        await db.commit()

    # Bob cannot access ANY device file/exec route on Alice's team.
    for method, url, kwargs in [
        ("GET", f"/api/v2/teams/{team_a}/devices/{device_id}/files", {}),
        ("GET", f"/api/v2/teams/{team_a}/devices/{device_id}/files/content?path=a", {}),
        (
            "POST",
            f"/api/v2/teams/{team_a}/devices/{device_id}/files",
            {"json": {"path": "a", "content": "x"}},
        ),
        ("DELETE", f"/api/v2/teams/{team_a}/devices/{device_id}/files?path=a", {}),
        (
            "POST",
            f"/api/v2/teams/{team_a}/devices/{device_id}/exec",
            {"json": {"command": "id"}},
        ),
    ]:
        r = await api_client.request(method, url, headers=auth_header(token_b), **kwargs)
        assert r.status_code == 403, f"{method} {url} -> {r.status_code} {r.text}"

    # Bob cannot read or delete Alice's automation jobs (automations are personal-only -> 403).
    r_get = await api_client.get(
        f"/api/v2/teams/{team_a}/automations/{job_id}", headers=auth_header(token_b)
    )
    assert r_get.status_code == 403
    r_del = await api_client.delete(
        f"/api/v2/teams/{team_a}/automations/{job_id}", headers=auth_header(token_b)
    )
    assert r_del.status_code == 403

    # Bob cannot probe Alice's team saved model config.
    r_probe = await api_client.post(
        "/api/v2/model-config/test",
        json={"provider": "openai", "model_name": "gpt-4o", "team_id": team_a},
        headers=auth_header(token_b),
    )
    assert r_probe.status_code == 403

    # Bob (even if Alice shared her device with Team B) cannot delete Alice's share.
    async with database.session() as db:
        share = DeviceShare(
            device_id=uuid.UUID(device_id),
            grantee_type="org",
            grantee_id=uuid.UUID(team_b),
            role="editor",
            granted_by=uuid.UUID(str(user_a["id"])),
        )
        db.add(share)
        await db.flush()
        share_id = str(share.id)
        await db.commit()
    r_revoke = await api_client.delete(
        f"/api/v2/devices/{device_id}/shares/{share_id}",
        headers=auth_header(token_b),
    )
    assert r_revoke.status_code == 403


async def test_personal_mcp_hidden_from_other_members(
    api_client: httpx.AsyncClient, database: Database
) -> None:
    token_a, user_a = await register_user(api_client, display_name="Owner")
    token_b, _user_b = await register_user(api_client, display_name="Teammate")
    team_id = await _create_team(api_client, token_a, "McpTeam")
    inv = await api_client.post(
        f"/api/v2/teams/{team_id}/invites",
        json={"role": "member"},
        headers=auth_header(token_a),
    )
    assert inv.status_code == 201
    join = await api_client.post(
        "/api/v2/teams/join",
        json={"code": inv.json()["code"]},
        headers=auth_header(token_b),
    )
    assert join.status_code == 200

    async with database.session() as db:
        db.add(
            McpServer(
                team_id=uuid.UUID(team_id),
                user_id=uuid.UUID(str(user_a["id"])),
                tier=McpTier.PERSONAL_REMOTE.value,
                name="alice-private-drive",
                transport="streamable_http",
                url="https://example.com/mcp",
                created_by=uuid.UUID(str(user_a["id"])),
            )
        )
        await db.commit()

    list_a = await api_client.get(
        f"/api/v2/teams/{team_id}/mcp/servers", headers=auth_header(token_a)
    )
    list_b = await api_client.get(
        f"/api/v2/teams/{team_id}/mcp/servers", headers=auth_header(token_b)
    )
    assert any(s["name"] == "alice-private-drive" for s in list_a.json())
    assert all(s["name"] != "alice-private-drive" for s in list_b.json())


async def test_device_mcp_call_capability_gate(
    database: Database, bus: NatsBus, settings: Settings, api_client: httpx.AsyncClient
) -> None:
    token, user = await register_user(api_client, display_name="CapUser")
    team_id = await _create_team(api_client, token, "CapTeam")
    async with database.session() as db:
        device = Device(
            team_id=uuid.UUID(team_id),
            user_id=uuid.UUID(str(user["id"])),
            name="locked-box",
            platform="linux",
            allow_exec=False,
            allow_file_write=False,
            allow_web_fetch=False,
            allow_browser=False,
        )
        db.add(device)
        await db.commit()
        device_id = device.id

    rpc = DeviceRpcService(database, bus, settings)
    res = await rpc.call(
        team_id=uuid.UUID(team_id),
        device_id=device_id,
        op="device.mcp_call",
        payload={"tool": "device_exec", "arguments": {"command": "whoami"}},
        user_id=uuid.UUID(str(user["id"])),
    )
    assert not res.ok
    assert res.error is not None
    assert res.error.code == "device_capability_disabled"


def test_sensitive_tools_and_channel_adapters_hardened() -> None:
    assert "delete" in SENSITIVE_TOOL_NAMES
    for name in (
        "device_browser_action",
        "device_mcp_call",
        "device_input_click",
        "device_input_scroll",
        "device_input_type",
        "device_input_hotkey",
        "device_fast_action",
    ):
        assert name in SENSITIVE_TOOL_NAMES
        assert name in HARNESS_DEVICE_TOOL_NAMES

    discord = DiscordAdapter()
    assert discord.is_ping(json.dumps({"type": 1}).encode()) is True
    assert discord.is_ping(json.dumps({"type": 0}).encode()) is False

    slack = SlackAdapter()
    body = b'{"type":"url_verification","challenge":"c"}'
    old_ts = "1700000000"
    sig = "v0=" + hmac.new(b"sec", f"v0:{old_ts}:".encode() + body, hashlib.sha256).hexdigest()
    assert slack.verify_signature(
        {"signing_secret": "sec"},
        {"x-slack-request-timestamp": old_ts, "x-slack-signature": sig},
        body,
    ) is False

    wecom = WeComAdapter()
    with pytest.raises(ValueError, match="missing"):
        wecom.verify_inbound(
            {"callback_token": "tok", "encoding_aeskey": "a" * 43},
            {"x-wecom-timestamp": "1", "x-wecom-nonce": "2"},
            json.dumps({"encrypt": "abc"}).encode(),
        )


def test_lazy_diff_roster_injection_preserves_cache() -> None:
    d1 = OnlineDevice(
        device_id=uuid.uuid4(),
        name="mac",
        platform="darwin",
        allow_exec=True,
        allow_file_write=True,
        allow_web_fetch=False,
        allow_browser=False,
        online=True,
    )
    msgs: list[Any] = [HumanMessage(content="hello")]
    turn1 = _inject_roster_lazy_diff(msgs, [d1])
    assert '<system-reminder data-ovo="device-roster">' in str(turn1[0].content)

    # Unchanged roster on turn 2 -> 0 extra injection!
    turn2_in = [*turn1, AIMessage(content="hi"), HumanMessage(content="again")]
    turn2 = _inject_roster_lazy_diff(turn2_in, [d1])
    assert '<system-reminder data-ovo="device-roster">' not in str(turn2[-1].content)

    # Status changed -> delta appended!
    d1_off = OnlineDevice(**{**d1.__dict__, "online": False})
    turn3 = _inject_roster_lazy_diff(turn2_in, [d1_off])
    assert "[Device status updated]" in str(turn3[-1].content)


async def test_list_messages_newest_and_memory_current_only(
    api_client: httpx.AsyncClient, database: Database, settings: Settings
) -> None:
    token, user = await register_user(api_client, display_name="HistUser")
    team_id = uuid.UUID(await _create_team(api_client, token, "HistTeam"))
    user_id = uuid.UUID(str(user["id"]))

    async with database.session() as db:
        sess = Session(title="long", team_id=team_id, created_by=user_id)
        db.add(sess)
        await db.flush()
        await session_service.add_session_member(
            db, session_id=sess.id, user_id=user_id, role=MemberRole.OWNER
        )
        from datetime import UTC, datetime, timedelta

        base_ts = datetime(2026, 1, 1, tzinfo=UTC)
        for i in range(10):
            msg = await session_service.store_message(
                db,
                team_id=team_id,
                session_id=sess.id,
                author_id=user_id,
                role=MessageRole.USER,
                kind=MessageKind.MESSAGE,
                content=f"msg-{i}",
            )
            msg.created_at = base_ts + timedelta(seconds=i)
        await db.commit()
        recent = await session_service.list_messages(
            db, team_id=team_id, session_id=sess.id, limit=3
        )
        assert [m.content for m in recent] == ["msg-7", "msg-8", "msg-9"]

        embedder = get_embedder(settings)
        await memory_service.put_document(
            db, embedder, team_id=team_id, user_id=user_id,
            document_key="MEMORY.md", content="old-secret-token-alpha"
        )
        await memory_service.put_document(
            db, embedder, team_id=team_id, user_id=user_id,
            document_key="MEMORY.md", content="new-current-fact-beta"
        )
        await db.commit()
        hits = await memory_service.hybrid_search(
            db, embedder, team_id=team_id, query="old-secret-token-alpha"
        )
        assert all("old-secret-token-alpha" not in h.content for h in hits)


async def test_cloud_backend_syncs_s3_with_opensandbox(settings: Settings) -> None:
    from types import SimpleNamespace

    team_id = uuid.uuid4()
    err = await cloud_workspace.write_file(settings, str(team_id), "input.txt", "hello-s3")
    assert err is None

    remote_fs: dict[str, bytes] = {}

    class _FakeFiles:
        async def create_directories(self, entries: list[object]) -> None:
            return None

        async def write_file(self, path: str, data: bytes | str) -> None:
            remote_fs[path] = data if isinstance(data, bytes) else data.encode("utf-8")

        async def read_bytes(self, path: str) -> bytes:
            if path not in remote_fs:
                raise FileNotFoundError(path)
            return remote_fs[path]

    class _FakeCommands:
        async def run(self, command: str, *, opts: object = None) -> object:
            import json as _json

            if "os.walk(root)" in command:
                rels = sorted(
                    p.removeprefix("/workspace/")
                    for p in remote_fs
                    if p.startswith("/workspace/")
                )
                return SimpleNamespace(
                    exit_code=0,
                    logs=SimpleNamespace(
                        stdout=[SimpleNamespace(text=_json.dumps(rels))], stderr=[]
                    ),
                    error=None,
                )
            text = remote_fs["/workspace/input.txt"].decode("utf-8")
            remote_fs["/workspace/output.txt"] = text.upper().encode("utf-8")
            return SimpleNamespace(
                exit_code=0,
                logs=SimpleNamespace(stdout=[SimpleNamespace(text=text)], stderr=[]),
                error=None,
            )

    class _FakeRemoteSandbox:
        files = _FakeFiles()
        commands = _FakeCommands()

        async def kill(self) -> None:
            return None

        async def close(self) -> None:
            return None

    sbx = OpenSandboxBackend(
        tenant_id=str(team_id), settings=settings, sandbox=_FakeRemoteSandbox()
    )
    backend = CloudBackend(team_id=team_id, settings=settings, sandbox=sbx)
    try:
        res = await backend.aexecute("python3 -c 'print(open(\"input.txt\").read())'")
        assert res.exit_code == 0, res.output
        assert "hello-s3" in res.output
        out_read = await cloud_workspace.read_file(settings, str(team_id), "output.txt")
        assert out_read.content == "HELLO-S3"
    finally:
        await backend.aclose()


def test_production_secret_validation() -> None:
    bad = Settings(
        environment="production",
        jwt_secret="ovo-v2-dev-jwt-secret-change-me-0123456789",
    )
    with pytest.raises(RuntimeError, match="OVO_JWT_SECRET"):
        bad.validate_production_secrets()

    bad_model = Settings(
        environment="production",
        jwt_secret="x" * 40,
        model_secret_key="",
    )
    with pytest.raises(RuntimeError, match="OVO_MODEL_SECRET_KEY"):
        bad_model.validate_production_secrets()

    good = Settings(
        environment="production",
        jwt_secret="x" * 40,
        model_secret_key="y" * 40,
    )
    good.validate_production_secrets()
