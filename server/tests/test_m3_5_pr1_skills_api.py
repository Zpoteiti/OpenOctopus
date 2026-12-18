"""M3.5-PR1 tests for the lightweight Skills management REST API."""

from __future__ import annotations

from typing import Any
from urllib.parse import quote

import pytest
from test_workspace_files_api import workspace_storage as workspace_storage

from openctopus_server.workspace.builtin_skills import get_builtin_skill_library
from openctopus_server.workspace.skills import get_skills_cache


@pytest.fixture(autouse=True)
def _fresh_skills_cache():
    """The global SkillsCache must not leak entries across isolated tests."""
    get_skills_cache().clear()
    yield
    get_skills_cache().clear()


@pytest.fixture(autouse=True)
def _in_memory_workspace_storage(workspace_storage):
    """Drive the real WorkspaceFS over the memory MinIO stand-in."""
    return workspace_storage


async def _login(client: Any, email: str = "user@test.com") -> None:
    await client.post(
        "/api/auth/register",
        json={"email": email, "password": "testpassword", "name": "User"},
    )
    response = await client.post(
        "/api/auth/login", json={"email": email, "password": "testpassword"}
    )
    assert response.status_code == 200, response.text


def _save_payload(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "description": "Summarize weekly project status for the team.",
        "body": "# Weekly summary\n\nCollect open issues and draft a short report.",
    }
    payload.update(overrides)
    return payload


async def test_list_skills_returns_builtin_library_for_fresh_user(user_client) -> None:
    await _login(user_client)
    response = await user_client.get("/api/skills")
    assert response.status_code == 200, response.text
    body = response.json()
    items = body["items"]
    builtin_names = {skill.name for skill in get_builtin_skill_library().skills}
    listed_builtin = {item["name"] for item in items if item["origin"] == "builtin"}
    assert listed_builtin == builtin_names
    assert all(item["editable"] is False for item in items if item["origin"] == "builtin")
    assert all(item["origin"] == "builtin" for item in items)


async def test_save_and_read_personal_skill_roundtrip(user_client) -> None:
    await _login(user_client)
    save = await user_client.put(
        "/api/skills/weekly-summary", json=_save_payload(group="reporting")
    )
    assert save.status_code == 200, save.text
    saved = save.json()
    assert saved["item"]["name"] == "weekly-summary"
    assert saved["item"]["origin"] == "personal"
    assert saved["item"]["group"] == "reporting"
    assert saved["item"]["always_on"] is False
    assert saved["item"]["editable"] is True

    listing = await user_client.get("/api/skills")
    assert listing.status_code == 200
    personal = [
        item for item in listing.json()["items"]
        if item["origin"] == "personal"
    ]
    assert [item["name"] for item in personal] == ["weekly-summary"]
    assert personal[0]["path"] == "skills/weekly-summary/SKILL.md"
    assert personal[0]["group"] == "reporting"

    detail = await user_client.get("/api/skills/weekly-summary")
    assert detail.status_code == 200, detail.text
    body = detail.json()
    assert body["origin"] == "personal"
    assert body["content"].startswith("---\n")
    assert "name: weekly-summary" in body["content"]
    assert "group: reporting" in body["content"]
    assert "always_on: false" in body["content"]
    assert "# Weekly summary" in body["content"]

    # The chat runtime reads the very same workspace file path.
    file_read = await user_client.get(
        "/api/workspace/files/skills/weekly-summary/SKILL.md?openoctopus_device=server"
    )
    assert file_read.status_code == 200, file_read.text
    assert file_read.text == body["content"]


async def test_save_skill_with_always_on_and_unicode(user_client) -> None:
    await _login(user_client)
    save = await user_client.put(
        "/api/skills/always-note",
        json=_save_payload(always_on=True, description="始终开启的备注"),
    )
    assert save.status_code == 200, save.text
    detail = await user_client.get("/api/skills/always-note")
    assert detail.status_code == 200, detail.text
    assert detail.json()["always_on"] is True
    assert "always_on: true" in detail.json()["content"]


async def test_save_skill_rejects_invalid_name_and_empty_body(user_client) -> None:
    await _login(user_client)
    bad_name = await user_client.put("/api/skills/bad@name", json=_save_payload())
    assert bad_name.status_code == 400, bad_name.text

    unnormalized = await user_client.put(
        "/api/skills/double  space", json=_save_payload()
    )
    assert unnormalized.status_code == 400, unnormalized.text

    empty_body = await user_client.put(
        "/api/skills/empty-body", json=_save_payload(body="   ")
    )
    assert empty_body.status_code == 400, empty_body.text

    empty_description = await user_client.put(
        "/api/skills/no-desc", json=_save_payload(description="   ")
    )
    assert empty_description.status_code == 400, empty_description.text


async def test_delete_personal_skill_removes_folder(user_client) -> None:
    await _login(user_client)
    save = await user_client.put("/api/skills/temp-skill", json=_save_payload())
    assert save.status_code == 200, save.text

    delete = await user_client.delete("/api/skills/temp-skill")
    assert delete.status_code == 204, delete.text

    listing = await user_client.get("/api/skills")
    assert listing.status_code == 200
    assert all(item["name"] != "temp-skill" for item in listing.json()["items"])

    detail = await user_client.get("/api/skills/temp-skill")
    assert detail.status_code == 404, detail.text


async def test_delete_builtin_skill_is_blocked(user_client) -> None:
    await _login(user_client)
    delete = await user_client.delete("/api/skills/create-skill")
    assert delete.status_code == 400, delete.text
    assert delete.json()["code"] == "workspace_blocked_path"


async def test_shared_workspace_skill_roundtrip(user_client) -> None:
    await _login(user_client)
    create = await user_client.post(
        "/api/workspaces", json={"name": "Team", "quota_bytes": 10_000_000}
    )
    assert create.status_code == 201, create.text
    workspace = create.json()
    workspace_ref = workspace["ref"]

    save = await user_client.put(
        "/api/skills/team-notes",
        json=_save_payload(
            description="Shared notes for the team workspace.",
            body="# Team notes\n\nShared skill body.",
            workspace_ref=workspace_ref,
        ),
    )
    assert save.status_code == 200, save.text
    assert save.json()["item"]["origin"] == "shared"
    assert save.json()["item"]["workspace_ref"] == workspace_ref

    listing = await user_client.get("/api/skills")
    assert listing.status_code == 200
    shared = [item for item in listing.json()["items"] if item["origin"] == "shared"]
    assert [item["name"] for item in shared] == ["team-notes"]
    assert shared[0]["workspace_ref"] == workspace_ref

    detail = await user_client.get(
        f"/api/skills/team-notes?workspace_ref={quote(workspace_ref, safe='')}"
    )
    assert detail.status_code == 200, detail.text
    body = detail.json()
    assert body["origin"] == "shared"
    assert body["workspace_ref"] == workspace_ref
    assert "# Team notes" in body["content"]

    # Personal namespace stays untouched for the same skill name.
    personal_detail = await user_client.get("/api/skills/team-notes")
    assert personal_detail.status_code == 404, personal_detail.text


async def test_get_missing_skill_returns_404(user_client) -> None:
    await _login(user_client)
    response = await user_client.get("/api/skills/does-not-exist")
    assert response.status_code == 404, response.text
    assert response.json()["code"] == "workspace_not_found"


async def test_origin_disambiguates_personal_skill_sharing_builtin_name(user_client) -> None:
    await _login(user_client)
    # A personal skill adapted from the built-in `create-skill` guide.
    save = await user_client.put(
        "/api/skills/create-skill",
        json=_save_payload(
            description="My adapted create-skill guide.",
            body="# My create-skill\n\nPersonal adaptation.",
        ),
    )
    assert save.status_code == 200, save.text

    builtin = await user_client.get("/api/skills/create-skill")
    assert builtin.status_code == 200
    assert builtin.json()["origin"] == "builtin"
    assert "My adapted" not in builtin.json()["content"]

    personal = await user_client.get("/api/skills/create-skill?origin=personal")
    assert personal.status_code == 200, personal.text
    body = personal.json()
    assert body["origin"] == "personal"
    assert "My adapted create-skill guide." in body["content"]

    forced_builtin = await user_client.get("/api/skills/create-skill?origin=builtin")
    assert forced_builtin.status_code == 200
    assert forced_builtin.json()["origin"] == "builtin"

    # Deleting the colliding name removes the personal skill, not the built-in.
    delete = await user_client.delete("/api/skills/create-skill")
    assert delete.status_code == 204, delete.text
    listing = await user_client.get("/api/skills")
    assert listing.status_code == 200
    colliding = [
        item for item in listing.json()["items"] if item["name"] == "create-skill"
    ]
    assert len(colliding) == 1
    assert colliding[0]["origin"] == "builtin"
