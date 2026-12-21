"""v2.1 UX upgrade backend regression suite.

Covers:
1. Read-only IM channel mirror guard on ``POST .../messages``.
2. ``default_permission_mode`` preference + per-message ``permission_mode``.
3. ``GET .../context-usage`` (ledger / content-fallback / connection window).
4. Workspaces: lazy default personal workspace + owner/org/category metadata.
5. Per-workspace file CRUD (write/list/read/upload/delete) + ACL viewer 403,
   ``/raw`` headers (nosniff + SVG sandbox CSP) and ``/preview`` for md/xlsx/
   pdf/png.
6. Org permission groups CRUD + member assignment + ``share_org_models`` and
   group model-whitelist filtering on ``GET /api/v2/models/available``.
7. Custom ``model_connections`` metadata round-trip.
8. Recursive skills ``files`` tree (``is_entry`` SKILL.md + references).
9. ``GET /install.sh`` Linux GUI-first detection + systemd user service.
"""

from __future__ import annotations

import io
import struct
import uuid
import zlib
from collections.abc import Callable
from pathlib import Path

import httpx
import openpyxl

from ovo_server.api.v2.skills import read_skill
from ovo_server.core.db import Database
from ovo_server.models import (
    ChannelConnection,
    ChannelSessionBinding,
    LlmUsageLedger,
    Message,
    MessageKind,
    MessageRole,
)
from tests.conftest import auth_header, register_user, unique_name
from tests.fake_model import ScriptedModel, final_message


async def _personal_team_id(client: httpx.AsyncClient, token: str) -> str:
    response = await client.get("/api/v2/teams/me/space", headers=auth_header(token))
    assert response.status_code == 200, response.text
    return str(response.json()["id"])


async def _make_team(client: httpx.AsyncClient, token: str, base: str) -> dict[str, object]:
    response = await client.post(
        "/api/v2/teams", headers=auth_header(token), json={"name": unique_name(base)}
    )
    assert response.status_code == 201, response.text
    return response.json()


async def _make_session(client: httpx.AsyncClient, token: str, team_id: str) -> str:
    response = await client.post(
        f"/api/v2/teams/{team_id}/sessions",
        headers=auth_header(token),
        json={"title": "v2.1 session"},
    )
    assert response.status_code == 201, response.text
    return str(response.json()["id"])


async def _invite_and_join(
    client: httpx.AsyncClient, owner_token: str, org_id: str, member_token: str
) -> None:
    invite = await client.post(
        f"/api/v2/teams/{org_id}/invites",
        json={"role": "member"},
        headers=auth_header(owner_token),
    )
    assert invite.status_code == 201, invite.text
    join = await client.post(
        "/api/v2/teams/join",
        json={"code": invite.json()["code"]},
        headers=auth_header(member_token),
    )
    assert join.status_code == 200, join.text


def _png_1x1() -> bytes:
    """A valid 1x1 red PNG (hand-rolled, no image library needed)."""

    def chunk(tag: bytes, data: bytes) -> bytes:
        return (
            struct.pack(">I", len(data))
            + tag
            + data
            + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
        )

    ihdr = struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0)
    idat = zlib.compress(b"\x00\xff\x00\x00")
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", idat) + chunk(b"IEND", b"")


_MINIMAL_PDF = (
    b"%PDF-1.4\n"
    b"1 0 obj<</Type/Catalog/Pages 2 0 R>>endobj\n"
    b"2 0 obj<</Type/Pages/Kids[3 0 R]/Count 1>>endobj\n"
    b"3 0 obj<</Type/Page/Parent 2 0 R/MediaBox[0 0 200 200]>>endobj\n"
    b"trailer<</Root 1 0 R>>\n%%EOF"
)


# -- 1) read-only IM channel mirror guard -------------------------------------------


async def test_channel_bound_session_rejects_web_messages(
    api_client: httpx.AsyncClient, database: Database
) -> None:
    token, _ = await register_user(api_client, display_name="Mirror User")
    team_id = await _personal_team_id(api_client, token)
    session_id = await _make_session(api_client, token, team_id)

    connection = await api_client.post(
        f"/api/v2/teams/{team_id}/channels/connections",
        headers=auth_header(token),
        json={"kind": "telegram", "name": "TG mirror", "credentials": {}},
    )
    assert connection.status_code == 201, connection.text
    connection_id = uuid.UUID(str(connection.json()["id"]))

    async with database.session() as db:
        row = await db.get(ChannelConnection, connection_id)
        assert row is not None
        db.add(
            ChannelSessionBinding(
                connection_id=row.id,
                external_chat_id="chat-mirror-1",
                session_id=uuid.UUID(session_id),
                is_group=False,
            )
        )
        await db.commit()

    response = await api_client.post(
        f"/api/v2/teams/{team_id}/sessions/{session_id}/messages",
        headers=auth_header(token),
        json={"content": "reply from the web mirror"},
    )
    assert response.status_code == 403, response.text
    detail = response.json()["detail"]
    assert detail["error"] == "channel_session_read_only"
    assert "read-only mirror" in detail["message"]


# -- 2) default_permission_mode preference + per-message override --------------------


async def test_default_permission_mode_and_message_override(
    api_client: httpx.AsyncClient, scripted_factory: Callable[..., None]
) -> None:
    token, _ = await register_user(api_client, display_name="Perm User")

    me = await api_client.get("/api/v2/auth/me", headers=auth_header(token))
    assert me.status_code == 200
    assert me.json()["default_permission_mode"] == "request_review"

    patched = await api_client.patch(
        "/api/v2/auth/me/preferences",
        headers=auth_header(token),
        json={"default_permission_mode": "turbo"},
    )
    assert patched.status_code == 200, patched.text
    assert patched.json()["default_permission_mode"] == "turbo"

    me2 = await api_client.get("/api/v2/auth/me", headers=auth_header(token))
    assert me2.json()["default_permission_mode"] == "turbo"

    bad = await api_client.patch(
        "/api/v2/auth/me/preferences",
        headers=auth_header(token),
        json={"default_permission_mode": "yolo"},
    )
    assert bad.status_code == 422

    team_id = await _personal_team_id(api_client, token)
    config = await api_client.post(
        f"/api/v2/teams/{team_id}/model-connections",
        headers=auth_header(token),
        json={
            "name": "test-openai",
            "provider": "openai",
            "default_model": "gpt-4o",
            "api_key": "sk-test",
            "is_default": True,
        },
    )
    assert config.status_code == 201, config.text

    scripted_factory(lambda config: ScriptedModel(responses=[final_message("done")]))

    session_id = await _make_session(api_client, token, team_id)
    overridden = await api_client.post(
        f"/api/v2/teams/{team_id}/sessions/{session_id}/messages",
        headers=auth_header(token),
        json={"content": "run with read_only", "permission_mode": "read_only"},
    )
    assert overridden.status_code == 201, overridden.text

    inherited = await api_client.post(
        f"/api/v2/teams/{team_id}/sessions/{session_id}/messages",
        headers=auth_header(token),
        json={"content": "uses the user default"},
    )
    assert inherited.status_code == 201, inherited.text


# -- 3) context-usage ------------------------------------------------------------------


async def test_context_usage_endpoint(api_client: httpx.AsyncClient, database: Database) -> None:
    token, user_json = await register_user(api_client, display_name="Context User")
    user_id = uuid.UUID(str(user_json["id"]))
    team_id = await _personal_team_id(api_client, token)
    session_id = await _make_session(api_client, token, team_id)

    # Fresh session: zero usage via the content fallback (no messages, no ledger).
    fresh = await api_client.get(
        f"/api/v2/teams/{team_id}/sessions/{session_id}/context-usage",
        headers=auth_header(token),
    )
    assert fresh.status_code == 200, fresh.text
    body = fresh.json()
    assert set(body) >= {"used_tokens", "max_tokens", "percent", "auto_compact_threshold"}
    assert body["used_tokens"] == 0
    assert body["percent"] == 0.0
    assert body["auto_compact_threshold"] == 0.8
    assert isinstance(body["max_tokens"], int) and body["max_tokens"] > 0

    # Content fallback: 40 chars / 4 = 10 tokens (no ledger row yet).
    async with database.session() as db:
        db.add(
            Message(
                team_id=uuid.UUID(team_id),
                session_id=uuid.UUID(session_id),
                author_id=user_id,
                role=MessageRole.USER,
                kind=MessageKind.MESSAGE,
                content="x" * 40,
            )
        )
        await db.commit()

    fallback = await api_client.get(
        f"/api/v2/teams/{team_id}/sessions/{session_id}/context-usage",
        headers=auth_header(token),
    )
    assert fallback.status_code == 200
    assert fallback.json()["used_tokens"] == 10

    # Active connection context_window wins for max_tokens.
    conn = await api_client.post(
        "/api/v2/me/model-connections",
        headers=auth_header(token),
        json={
            "name": "ctx-window",
            "provider": "openai",
            "api_key": "sk-ctx",
            "default_model": "gpt-4o",
            "context_window": 200_000,
            "is_default": True,
        },
    )
    assert conn.status_code == 201, conn.text

    windowed = await api_client.get(
        f"/api/v2/teams/{team_id}/sessions/{session_id}/context-usage",
        headers=auth_header(token),
    )
    assert windowed.status_code == 200
    assert windowed.json()["max_tokens"] == 200_000

    # Latest ledger row gives used_tokens = input_tokens; percent formula holds.
    async with database.session() as db:
        db.add(
            LlmUsageLedger(
                billed_to=f"user:{user_id}",
                invoker_user_id=user_id,
                session_id=uuid.UUID(session_id),
                provider="openai",
                model_name="gpt-4o",
                input_tokens=1_000,
                output_tokens=10,
                total_tokens=1_010,
            )
        )
        await db.commit()

    metered = await api_client.get(
        f"/api/v2/teams/{team_id}/sessions/{session_id}/context-usage",
        headers=auth_header(token),
    )
    assert metered.status_code == 200
    metered_body = metered.json()
    assert metered_body["used_tokens"] == 1_000
    assert metered_body["max_tokens"] == 200_000
    assert metered_body["percent"] == round(min(100.0, (1_000 / 200_000) * 100.0), 1)


# -- 4) workspace tree metadata ----------------------------------------------------------


async def test_workspaces_lazy_default_and_categories(api_client: httpx.AsyncClient) -> None:
    token, _ = await register_user(api_client, display_name="Alice Workspace")
    personal_team_id = await _personal_team_id(api_client, token)

    listing = await api_client.get("/api/v2/workspaces", headers=auth_header(token))
    assert listing.status_code == 200, listing.text
    body = listing.json()
    assert len(body) == 1, body
    default_ws = body[0]
    assert default_ws["is_default"] is True
    assert default_ws["name"] == "my-work-space"
    assert default_ws["category"] == "personal"
    assert default_ws["owner_name"] == "Alice Workspace"
    assert default_ws["org_id"] is None
    assert default_ws["org_name"] is None
    assert default_ws["s3_prefix"] == f"workspaces/{personal_team_id}"

    # Org workspace: category org + org_name + owner_name.
    team = await _make_team(api_client, token, "Workspace Org")
    team_id = str(team["id"])
    created = await api_client.post(
        "/api/v2/workspaces",
        headers=auth_header(token),
        json={"name": "Org Docs", "org_id": team_id},
    )
    assert created.status_code == 201, created.text
    assert created.json()["category"] == "org"
    assert created.json()["org_name"] == team["name"]
    assert created.json()["owner_name"] == "Alice Workspace"

    # A personal workspace shared to another user: category shared for them.
    viewer_token, viewer_json = await register_user(api_client, display_name="Bob Viewer")
    share = await api_client.post(
        f"/api/v2/workspaces/{default_ws['id']}/shares",
        headers=auth_header(token),
        json={"grantee_type": "user", "grantee_id": str(viewer_json["id"]), "role": "viewer"},
    )
    assert share.status_code == 201, share.text

    bob_listing = await api_client.get("/api/v2/workspaces", headers=auth_header(viewer_token))
    assert bob_listing.status_code == 200
    bob_ws = [w for w in bob_listing.json() if w["id"] == default_ws["id"]]
    assert len(bob_ws) == 1
    assert bob_ws[0]["category"] == "shared"
    assert bob_ws[0]["owner_name"] == "Alice Workspace"
    assert bob_ws[0]["org_name"] is None


# -- 5) per-workspace file CRUD + rich preview -------------------------------------------


async def test_workspace_file_crud_and_preview(api_client: httpx.AsyncClient) -> None:
    token, _ = await register_user(api_client, display_name="File Owner")
    listing = await api_client.get("/api/v2/workspaces", headers=auth_header(token))
    workspace_id = str(listing.json()[0]["id"])

    # Write + list + windowed read.
    written = await api_client.post(
        f"/api/v2/workspaces/{workspace_id}/files",
        headers=auth_header(token),
        json={"path": "notes/hello.md", "content": "# Hello\n\nworld"},
    )
    assert written.status_code == 200, written.text
    assert written.json() == {
        "workspace_id": workspace_id,
        "path": "notes/hello.md",
        "written": True,
    }

    root = await api_client.get(
        f"/api/v2/workspaces/{workspace_id}/files", headers=auth_header(token)
    )
    assert root.status_code == 200
    assert any(e["path"] == "notes" and e["is_dir"] for e in root.json()["entries"])

    notes = await api_client.get(
        f"/api/v2/workspaces/{workspace_id}/files?path=notes", headers=auth_header(token)
    )
    assert notes.status_code == 200
    assert any(e["path"] == "hello.md" and not e["is_dir"] for e in notes.json()["entries"])

    read = await api_client.get(
        f"/api/v2/workspaces/{workspace_id}/files/content?path=notes/hello.md",
        headers=auth_header(token),
    )
    assert read.status_code == 200
    assert read.json()["content"] == "# Hello\n\nworld"
    assert read.json()["total_lines"] == 3

    # Viewer: read yes, write 403.
    viewer_token, viewer_json = await register_user(api_client, display_name="Carol Viewer")
    share = await api_client.post(
        f"/api/v2/workspaces/{workspace_id}/shares",
        headers=auth_header(token),
        json={
            "grantee_type": "user",
            "grantee_id": str(viewer_json["id"]),
            "role": "viewer",
        },
    )
    assert share.status_code == 201, share.text

    viewer_list = await api_client.get(
        f"/api/v2/workspaces/{workspace_id}/files", headers=auth_header(viewer_token)
    )
    assert viewer_list.status_code == 200

    viewer_write = await api_client.post(
        f"/api/v2/workspaces/{workspace_id}/files",
        headers=auth_header(viewer_token),
        json={"path": "notes/forbidden.md", "content": "nope"},
    )
    assert viewer_write.status_code == 403

    viewer_delete = await api_client.delete(
        f"/api/v2/workspaces/{workspace_id}/files?path=notes/hello.md",
        headers=auth_header(viewer_token),
    )
    assert viewer_delete.status_code == 403

    # Upload with a sanitized nested dir.
    upload = await api_client.post(
        f"/api/v2/workspaces/{workspace_id}/files/upload",
        headers=auth_header(token),
        params={"dir": "assets"},
        files={"file": ("logo.png", _png_1x1(), "image/png")},
    )
    assert upload.status_code == 200, upload.text
    assert upload.json()["path"] == "assets/logo.png"

    # Raw: nosniff + inline disposition + PNG media type.
    raw_png = await api_client.get(
        f"/api/v2/workspaces/{workspace_id}/files/raw?path=assets/logo.png",
        headers=auth_header(token),
    )
    assert raw_png.status_code == 200
    assert raw_png.headers["x-content-type-options"] == "nosniff"
    assert 'inline; filename="logo.png"' in raw_png.headers["content-disposition"]
    assert raw_png.headers["content-type"].startswith("image/png")

    # SVG raw additionally carries the sandbox CSP (XSS guard).
    svg = await api_client.post(
        f"/api/v2/workspaces/{workspace_id}/files",
        headers=auth_header(token),
        json={"path": "icon.svg", "content": "<svg xmlns='http://www.w3.org/2000/svg'/>"},
    )
    assert svg.status_code == 200
    raw_svg = await api_client.get(
        f"/api/v2/workspaces/{workspace_id}/files/raw?path=icon.svg",
        headers=auth_header(token),
    )
    assert raw_svg.status_code == 200
    assert raw_svg.headers.get("content-security-policy") == "sandbox"

    # Preview: markdown.
    preview_md = await api_client.get(
        f"/api/v2/workspaces/{workspace_id}/files/preview?path=notes/hello.md",
        headers=auth_header(token),
    )
    assert preview_md.status_code == 200
    preview_md_body = preview_md.json()
    assert preview_md_body["kind"] == "markdown"
    assert preview_md_body["markdown"] == "# Hello\n\nworld"
    assert preview_md_body["raw_text"] == "# Hello\n\nworld"
    assert "raw" in preview_md_body["raw_url"]

    # Preview: real xlsx via openpyxl.
    workbook = openpyxl.Workbook()
    sheet = workbook.active
    sheet.title = "Sales"
    sheet.append(["item", "qty"])
    sheet.append(["widget", 3])
    buffer = io.BytesIO()
    workbook.save(buffer)
    xlsx_upload = await api_client.post(
        f"/api/v2/workspaces/{workspace_id}/files/upload",
        headers=auth_header(token),
        files={
            "file": (
                "quarter.xlsx",
                buffer.getvalue(),
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            )
        },
    )
    assert xlsx_upload.status_code == 200, xlsx_upload.text
    preview_xlsx = await api_client.get(
        f"/api/v2/workspaces/{workspace_id}/files/preview?path=quarter.xlsx",
        headers=auth_header(token),
    )
    assert preview_xlsx.status_code == 200
    preview_xlsx_body = preview_xlsx.json()
    assert preview_xlsx_body["kind"] == "markdown"
    assert "Sales" in (preview_xlsx_body["markdown"] or "")

    # Preview: pdf + png classification.
    pdf_upload = await api_client.post(
        f"/api/v2/workspaces/{workspace_id}/files/upload",
        headers=auth_header(token),
        files={"file": ("doc.pdf", _MINIMAL_PDF, "application/pdf")},
    )
    assert pdf_upload.status_code == 200
    preview_pdf = await api_client.get(
        f"/api/v2/workspaces/{workspace_id}/files/preview?path=doc.pdf",
        headers=auth_header(token),
    )
    assert preview_pdf.status_code == 200
    assert preview_pdf.json()["kind"] == "pdf"
    assert preview_pdf.json()["content_type"] == "application/pdf"

    preview_png = await api_client.get(
        f"/api/v2/workspaces/{workspace_id}/files/preview?path=assets/logo.png",
        headers=auth_header(token),
    )
    assert preview_png.status_code == 200
    assert preview_png.json()["kind"] == "image"

    # Delete (owner) then 404 on read.
    deleted = await api_client.delete(
        f"/api/v2/workspaces/{workspace_id}/files?path=notes/hello.md",
        headers=auth_header(token),
    )
    assert deleted.status_code == 204
    missing = await api_client.get(
        f"/api/v2/workspaces/{workspace_id}/files/content?path=notes/hello.md",
        headers=auth_header(token),
    )
    assert missing.status_code == 404


# -- 6) org groups CRUD + share_org_models + model whitelist -------------------------------


async def test_org_groups_crud_and_members(api_client: httpx.AsyncClient) -> None:
    owner_token, _ = await register_user(api_client, display_name="Group Owner")
    member_token, member_json = await register_user(api_client, display_name="Group Member")
    outsider_token, outsider_json = await register_user(api_client, display_name="Group Outsider")

    team = await _make_team(api_client, owner_token, "Group Corp")
    team_id = str(team["id"])
    await _invite_and_join(api_client, owner_token, team_id, member_token)

    empty = await api_client.get(
        f"/api/v2/teams/{team_id}/groups", headers=auth_header(member_token)
    )
    assert empty.status_code == 200
    assert empty.json() == []

    created = await api_client.post(
        f"/api/v2/teams/{team_id}/groups",
        headers=auth_header(owner_token),
        json={"name": "eng", "device_access": "editor", "workspace_access": "viewer"},
    )
    assert created.status_code == 201, created.text
    group = created.json()
    assert group["name"] == "eng"
    assert group["allowed_model_connection_ids"] is None
    assert group["device_access"] == "editor"
    assert group["workspace_access"] == "viewer"
    assert group["member_user_ids"] == []

    duplicate = await api_client.post(
        f"/api/v2/teams/{team_id}/groups",
        headers=auth_header(owner_token),
        json={"name": "eng"},
    )
    assert duplicate.status_code == 409

    member_create = await api_client.post(
        f"/api/v2/teams/{team_id}/groups",
        headers=auth_header(member_token),
        json={"name": "design"},
    )
    assert member_create.status_code == 403

    renamed = await api_client.patch(
        f"/api/v2/teams/{team_id}/groups/{group['id']}",
        headers=auth_header(owner_token),
        json={"name": "engineering", "device_access": "viewer"},
    )
    assert renamed.status_code == 200, renamed.text
    assert renamed.json()["name"] == "engineering"
    assert renamed.json()["device_access"] == "viewer"

    # Non-members cannot be added.
    non_member = await api_client.put(
        f"/api/v2/teams/{team_id}/groups/{group['id']}/members/{outsider_json['id']}",
        headers=auth_header(owner_token),
    )
    assert non_member.status_code == 404

    added = await api_client.put(
        f"/api/v2/teams/{team_id}/groups/{group['id']}/members/{member_json['id']}",
        headers=auth_header(owner_token),
    )
    assert added.status_code == 200, added.text
    assert added.json()["member_user_ids"] == [str(member_json["id"])]

    removed = await api_client.delete(
        f"/api/v2/teams/{team_id}/groups/{group['id']}/members/{member_json['id']}",
        headers=auth_header(owner_token),
    )
    assert removed.status_code == 204

    after_removal = await api_client.get(
        f"/api/v2/teams/{team_id}/groups", headers=auth_header(owner_token)
    )
    assert after_removal.status_code == 200
    assert after_removal.json()[0]["member_user_ids"] == []

    deleted = await api_client.delete(
        f"/api/v2/teams/{team_id}/groups/{group['id']}", headers=auth_header(owner_token)
    )
    assert deleted.status_code == 204
    gone = await api_client.get(f"/api/v2/teams/{team_id}/groups", headers=auth_header(owner_token))
    assert gone.json() == []


async def test_share_org_models_and_group_model_filtering(api_client: httpx.AsyncClient) -> None:
    owner_token, _ = await register_user(api_client, display_name="Sharing Owner")
    member_token, member_json = await register_user(api_client, display_name="Sharing Member")

    team = await _make_team(api_client, owner_token, "Sharing Corp")
    team_id = str(team["id"])
    assert team.get("share_org_models") is True
    await _invite_and_join(api_client, owner_token, team_id, member_token)

    conn_a = await api_client.post(
        f"/api/v2/teams/{team_id}/model-connections",
        headers=auth_header(owner_token),
        json={
            "name": "primary",
            "provider": "openai",
            "api_key": "sk-a",
            "default_model": "gpt-4o",
            "context_window": 128_000,
        },
    )
    assert conn_a.status_code == 201, conn_a.text
    conn_b = await api_client.post(
        f"/api/v2/teams/{team_id}/model-connections",
        headers=auth_header(owner_token),
        json={
            "name": "secondary",
            "provider": "anthropic",
            "api_key": "sk-b",
            "default_model": "claude",
        },
    )
    assert conn_b.status_code == 201, conn_b.text
    conn_a_id = str(conn_a.json()["id"])
    conn_b_id = str(conn_b.json()["id"])
    assert conn_a.json()["context_window"] == 128_000
    assert conn_a.json()["owner_name"] == team["name"]

    # Default: members see all enabled org connections.
    member_avail = await api_client.get(
        f"/api/v2/models/available?team_id={team_id}", headers=auth_header(member_token)
    )
    assert member_avail.status_code == 200
    assert {c["id"] for c in member_avail.json()["org"]} == {conn_a_id, conn_b_id}

    # share_org_models=False hides org keys from regular members; admins still see them.
    toggled = await api_client.patch(
        f"/api/v2/teams/{team_id}",
        headers=auth_header(owner_token),
        json={"share_org_models": False},
    )
    assert toggled.status_code == 200, toggled.text
    assert toggled.json()["share_org_models"] is False

    hidden = await api_client.get(
        f"/api/v2/models/available?team_id={team_id}", headers=auth_header(member_token)
    )
    assert hidden.status_code == 200
    assert hidden.json()["org"] == []

    visible_admin = await api_client.get(
        f"/api/v2/models/available?team_id={team_id}", headers=auth_header(owner_token)
    )
    assert {c["id"] for c in visible_admin.json()["org"]} == {conn_a_id, conn_b_id}

    # Back on + group whitelist: the member in a restricted group sees only allowed ids.
    restored = await api_client.patch(
        f"/api/v2/teams/{team_id}",
        headers=auth_header(owner_token),
        json={"share_org_models": True},
    )
    assert restored.status_code == 200
    assert restored.json()["share_org_models"] is True

    group = await api_client.post(
        f"/api/v2/teams/{team_id}/groups",
        headers=auth_header(owner_token),
        json={"name": "eng", "allowed_model_connection_ids": [conn_a_id]},
    )
    assert group.status_code == 201, group.text
    assert group.json()["allowed_model_connection_ids"] == [conn_a_id]

    added = await api_client.put(
        f"/api/v2/teams/{team_id}/groups/{group.json()['id']}/members/{member_json['id']}",
        headers=auth_header(owner_token),
    )
    assert added.status_code == 200, added.text

    filtered = await api_client.get(
        f"/api/v2/models/available?team_id={team_id}", headers=auth_header(member_token)
    )
    assert filtered.status_code == 200
    assert [c["id"] for c in filtered.json()["org"]] == [conn_a_id]

    # Explicit empty whitelist [] must stay [] (NOT coerce to None) and block all org keys.
    blocked = await api_client.patch(
        f"/api/v2/teams/{team_id}/groups/{group.json()['id']}",
        headers=auth_header(owner_token),
        json={"allowed_model_connection_ids": []},
    )
    assert blocked.status_code == 200, blocked.text
    assert blocked.json()["allowed_model_connection_ids"] == []
    blocked_avail = await api_client.get(
        f"/api/v2/models/available?team_id={team_id}", headers=auth_header(member_token)
    )
    assert blocked_avail.status_code == 200
    assert blocked_avail.json()["org"] == []

    # Resetting to null restores all org keys; restore [conn_a_id] for unified check below.
    unrestricted = await api_client.patch(
        f"/api/v2/teams/{team_id}/groups/{group.json()['id']}",
        headers=auth_header(owner_token),
        json={"allowed_model_connection_ids": None},
    )
    assert unrestricted.status_code == 200, unrestricted.text
    assert unrestricted.json()["allowed_model_connection_ids"] is None
    re_restricted = await api_client.patch(
        f"/api/v2/teams/{team_id}/groups/{group.json()['id']}",
        headers=auth_header(owner_token),
        json={"allowed_model_connection_ids": [conn_a_id]},
    )
    assert re_restricted.status_code == 200, re_restricted.text

    # Unified listing without team_id: permitted org connections + personal ones.
    personal = await api_client.post(
        "/api/v2/me/model-connections",
        headers=auth_header(member_token),
        json={"name": "my-key", "provider": "openai", "api_key": "sk-m", "default_model": "gpt-4o"},
    )
    assert personal.status_code == 201, personal.text

    unified = await api_client.get("/api/v2/models/available", headers=auth_header(member_token))
    assert unified.status_code == 200
    unified_body = unified.json()
    assert [c["id"] for c in unified_body["org"]] == [conn_a_id]
    assert unified_body["org"][0]["owner_name"] == team["name"]
    assert [c["id"] for c in unified_body["personal"]] == [str(personal.json()["id"])]
    assert unified_body["personal"][0]["owner_name"] == "Personal"


# -- 7) custom model connection metadata -----------------------------------------------------


async def test_custom_model_connection_metadata(api_client: httpx.AsyncClient) -> None:
    token, _ = await register_user(api_client, display_name="Meta User")

    created = await api_client.post(
        "/api/v2/me/model-connections",
        headers=auth_header(token),
        json={
            "name": "custom-llama",
            "provider": "openai_compatible",
            "api_key": "sk-x",
            "default_model": "llama-3",
            "context_window": 65_536,
            "supports_reasoning": True,
            "cost_input_per_1m": 0.5,
            "cost_output_per_1m": 1.5,
        },
    )
    assert created.status_code == 201, created.text
    body = created.json()
    assert body["context_window"] == 65_536
    assert body["supports_reasoning"] is True
    assert body["cost_input_per_1m"] == 0.5
    assert body["cost_output_per_1m"] == 1.5
    assert body["owner_name"] == "Personal"

    patched = await api_client.patch(
        f"/api/v2/me/model-connections/{body['id']}",
        headers=auth_header(token),
        json={
            "context_window": 131_072,
            "supports_reasoning": False,
            "cost_input_per_1m": 1.25,
            "cost_output_per_1m": 2.5,
        },
    )
    assert patched.status_code == 200, patched.text
    updated = patched.json()
    assert updated["context_window"] == 131_072
    assert updated["supports_reasoning"] is False
    assert updated["cost_input_per_1m"] == 1.25
    assert updated["cost_output_per_1m"] == 2.5


# -- 8) recursive skills tree -----------------------------------------------------------------


async def test_skills_recursive_files_tree(api_client: httpx.AsyncClient, tmp_path: Path) -> None:
    token, _ = await register_user(api_client, display_name="Skills Viewer")
    response = await api_client.get("/api/v2/skills", headers=auth_header(token))
    assert response.status_code == 200, response.text
    skills = response.json()
    assert skills
    for skill in skills:
        assert isinstance(skill["files"], list) and skill["files"]
        entries = [f for f in skill["files"] if f["is_entry"]]
        assert len(entries) == 1
        assert entries[0]["relative_path"] == "SKILL.md"
        assert entries[0]["content"] == skill["content"]

    # Unit-level: references/**/*.md are included recursively, sorted.
    skill_dir = tmp_path / "demo-skill"
    (skill_dir / "references" / "nested").mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text("---\ndescription: demo skill\n---\nbody text")
    (skill_dir / "references" / "b.md").write_text("bee")
    (skill_dir / "references" / "a.md").write_text("ay")
    (skill_dir / "references" / "nested" / "c.md").write_text("cee")

    skill = read_skill("demo-skill", root_dir=tmp_path)
    assert skill is not None
    assert skill.content.startswith("---")
    assert [f.relative_path for f in skill.files] == [
        "SKILL.md",
        "references/a.md",
        "references/b.md",
        "references/nested/c.md",
    ]
    assert skill.files[0].is_entry is True
    assert all(f.is_entry is False for f in skill.files[1:])


# -- 9) install.sh Linux GUI-first + systemd ----------------------------------------------------


async def test_install_sh_linux_gui_and_systemd(api_client: httpx.AsyncClient) -> None:
    response = await api_client.get("/install.sh")
    assert response.status_code == 200, response.text
    body = response.text
    assert "DISPLAY" in body
    assert "WAYLAND_DISPLAY" in body
    assert "systemd" in body
    assert "~/.config/systemd/user/ovo-agent.service" in body
    assert "systemctl --user enable --now ovo-agent.service" in body
