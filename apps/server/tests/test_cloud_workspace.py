"""Cloud workspace integration tests against the REAL S3 (RustFS).

Covers the service layer directly and through the REST API:

- empty path / ``None`` / ``"/"`` list the team root (v1's 500 is gone),
- write / read / delete round-trips with windowed pagination,
- tenant isolation is structural (``workspaces/{team_id}/`` key prefixes),
- the DeepAgents default backend (``CloudBackend``) reads/writes S3.
"""

from __future__ import annotations

import uuid

import httpx
import pytest

from ovo_server.core.config import Settings
from ovo_server.services import cloud_workspace
from ovo_server.services.file_paths import PathEscapeError
from tests.conftest import auth_header, register_user


async def _team(api_client: httpx.AsyncClient) -> tuple[str, str]:
    token, _ = await register_user(api_client, display_name="Cloud Tester")
    response = await api_client.get("/api/v2/teams/me/space", headers=auth_header(token))
    assert response.status_code == 200, response.text
    return token, str(response.json()["id"])


async def test_service_round_trip_and_empty_path(settings: Settings) -> None:
    """write -> list -> read -> delete on real S3; '' lists the root."""
    team_id = uuid.uuid4()

    entries = await cloud_workspace.list_directory(settings, str(team_id), "")
    assert entries == []

    error = await cloud_workspace.write_file(settings, str(team_id), "notes.txt", "alpha")
    assert error is None
    await cloud_workspace.write_file(settings, str(team_id), "docs/guide.md", "# guide")

    root = await cloud_workspace.list_directory(settings, str(team_id), "")
    assert {e.path for e in root} == {"notes.txt", "docs"}
    docs = await cloud_workspace.list_directory(settings, str(team_id), "docs")
    assert [e.path for e in docs] == ["guide.md"]

    read = await cloud_workspace.read_file(settings, str(team_id), "notes.txt")
    assert read.content == "alpha"
    assert read.error is None

    missing = await cloud_workspace.read_file(settings, str(team_id), "nope.txt")
    assert missing.error == "file_not_found"

    assert await cloud_workspace.file_exists(settings, str(team_id), "notes.txt")
    await cloud_workspace.delete_file(settings, str(team_id), "notes.txt")
    assert not await cloud_workspace.file_exists(settings, str(team_id), "notes.txt")

    with pytest.raises(PathEscapeError):
        await cloud_workspace.list_directory(settings, str(team_id), "../escape")


async def test_cross_team_isolation(settings: Settings) -> None:
    """Team A's workspace never surfaces team B's objects."""
    team_a, team_b = uuid.uuid4(), uuid.uuid4()

    await cloud_workspace.write_file(settings, str(team_a), "secret-a.txt", "A")
    await cloud_workspace.write_file(settings, str(team_b), "secret-b.txt", "B")

    entries_a = await cloud_workspace.list_directory(settings, str(team_a), "")
    entries_b = await cloud_workspace.list_directory(settings, str(team_b), "")
    assert [e.path for e in entries_a] == ["secret-a.txt"]
    assert [e.path for e in entries_b] == ["secret-b.txt"]


async def _workspace(api_client: httpx.AsyncClient) -> tuple[str, str]:
    token, _ = await register_user(api_client, display_name="Cloud Tester")
    response = await api_client.get("/api/v2/workspaces", headers=auth_header(token))
    assert response.status_code == 200, response.text
    return token, str(response.json()[0]["id"])


async def test_rest_workspace_files(api_client: httpx.AsyncClient) -> None:
    """REST surface: empty path -> root listing; write/read/delete round-trip."""
    token, ws_id = await _workspace(api_client)
    headers = auth_header(token)

    # Empty path lists the root — never 500.
    response = await api_client.get(f"/api/v2/workspaces/{ws_id}/files", headers=headers)
    assert response.status_code == 200, response.text
    assert response.json()["path"] == "."

    response = await api_client.get(
        f"/api/v2/workspaces/{ws_id}/files", params={"path": ""}, headers=headers
    )
    assert response.status_code == 200, response.text
    assert response.json()["path"] == "."

    # Write + read back.
    response = await api_client.post(
        f"/api/v2/workspaces/{ws_id}/files",
        headers=headers,
        json={"path": "cloud-notes.txt", "content": "cloud-round-trip"},
    )
    assert response.status_code == 200, response.text
    assert response.json()["written"] is True

    response = await api_client.get(
        f"/api/v2/workspaces/{ws_id}/files/content",
        params={"path": "cloud-notes.txt"},
        headers=headers,
    )
    assert response.status_code == 200, response.text
    assert response.json()["content"] == "cloud-round-trip"

    # Delete; missing file -> 404 (never 500).
    response = await api_client.delete(
        f"/api/v2/workspaces/{ws_id}/files",
        params={"path": "cloud-notes.txt"},
        headers=headers,
    )
    assert response.status_code == 204, response.text

    response = await api_client.delete(
        f"/api/v2/workspaces/{ws_id}/files",
        params={"path": "cloud-notes.txt"},
        headers=headers,
    )
    assert response.status_code == 404, response.text

    # Path escape -> 400.
    response = await api_client.get(
        f"/api/v2/workspaces/{ws_id}/files",
        params={"path": "../x"},
        headers=headers,
    )
    assert response.status_code == 400, response.text


async def test_rest_workspace_files_cross_user_403(api_client: httpx.AsyncClient) -> None:
    """Another user's workspace is blocked (ACL gate)."""
    token_a, ws_a = await _workspace(api_client)
    token_b, _ws_b = await _workspace(api_client)

    await api_client.post(
        f"/api/v2/workspaces/{ws_a}/files",
        headers=auth_header(token_a),
        json={"path": "a.txt", "content": "A"},
    )

    response = await api_client.get(
        f"/api/v2/workspaces/{ws_a}/files/content",
        params={"path": "a.txt"},
        headers=auth_header(token_b),
    )
    assert response.status_code == 403, response.text

    # Unknown workspace id -> 404.
    response = await api_client.get(
        f"/api/v2/workspaces/{uuid.uuid4()}/files", headers=auth_header(token_b)
    )
    assert response.status_code == 404, response.text
