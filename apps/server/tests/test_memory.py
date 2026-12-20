"""Memory tests: versioned documents, hybrid recall, cross-tenant isolation.

Roadmap gates:
- ``pgvector`` hybrid (semantic + keyword) recall works end-to-end.
- SOUL.md / MEMORY.md versioning: exactly one current version, full history.
- Strict cross-tenant isolation: team A queries never return team B rows.
"""

from __future__ import annotations

import httpx

from ovo_server.core.embeddings import HashEmbedder
from tests.conftest import auth_header, register_user, unique_name


async def _make_team(client: httpx.AsyncClient, token: str) -> str:
    response = await client.post(
        "/api/v2/teams", headers=auth_header(token), json={"name": unique_name("Mem Corp")}
    )
    assert response.status_code == 201, response.text
    return str(response.json()["id"])


async def test_document_versioning_roundtrip(api_client: httpx.AsyncClient) -> None:
    """PUT creates versions; GET returns current; history lists all."""
    token, _ = await register_user(api_client, display_name="Author")
    team_id = await _make_team(api_client, token)

    # v1
    first = await api_client.put(
        f"/api/v2/teams/{team_id}/memory/documents/SOUL.md",
        headers=auth_header(token),
        json={"content": "I am the first soul."},
    )
    assert first.status_code == 200, first.text
    assert first.json()["version"] == 1

    # v2 supersedes v1
    second = await api_client.put(
        f"/api/v2/teams/{team_id}/memory/documents/SOUL.md",
        headers=auth_header(token),
        json={"content": "I evolved."},
    )
    assert second.status_code == 200
    assert second.json()["version"] == 2

    current = await api_client.get(
        f"/api/v2/teams/{team_id}/memory/documents/SOUL.md", headers=auth_header(token)
    )
    assert current.status_code == 200
    assert current.json()["content"] == "I evolved."
    assert current.json()["version"] == 2

    history = await api_client.get(
        f"/api/v2/teams/{team_id}/memory/documents/SOUL.md/history",
        headers=auth_header(token),
    )
    assert history.status_code == 200
    versions = history.json()["versions"]
    assert len(versions) == 2
    assert versions[0]["version"] == 2  # newest first
    assert versions[1]["version"] == 1

    # Unknown document key -> 422.
    bad = await api_client.get(
        f"/api/v2/teams/{team_id}/memory/documents/NOTES.md", headers=auth_header(token)
    )
    assert bad.status_code == 422


async def test_hybrid_search_recall(api_client: httpx.AsyncClient) -> None:
    """Keyword channel finds exact content; semantic channel ranks duplicates."""
    token, _ = await register_user(api_client, display_name="Searcher")
    team_id = await _make_team(api_client, token)

    payloads = [
        "the deploy pipeline uses blue-green releases",
        "blue-green releases minimize downtime",
        "completely unrelated: recipes for banana bread",
    ]
    for content in payloads:
        response = await api_client.post(
            f"/api/v2/teams/{team_id}/memory/items",
            headers=auth_header(token),
            json={"content": content},
        )
        assert response.status_code == 201, response.text

    # Keyword query: exact substring must be found.
    search = await api_client.get(
        f"/api/v2/teams/{team_id}/memory/search",
        headers=auth_header(token),
        params={"q": "blue-green releases"},
    )
    assert search.status_code == 200
    hits = search.json()
    assert hits, "hybrid search returned nothing"
    assert any("blue-green" in h["content"] for h in hits)
    # Keyword channel contributed.
    assert any("keyword" in h["channels"] for h in hits)

    # Semantic channel: an exactly-duplicated text must rank via vector recall.
    dup = await api_client.post(
        f"/api/v2/teams/{team_id}/memory/items",
        headers=auth_header(token),
        json={"content": "blue-green releases minimize downtime"},
    )
    assert dup.status_code == 201
    search2 = await api_client.get(
        f"/api/v2/teams/{team_id}/memory/search",
        headers=auth_header(token),
        params={"q": "blue-green releases minimize downtime"},
    )
    hits2 = search2.json()
    assert hits2
    assert any(h["content"] == "blue-green releases minimize downtime" for h in hits2)
    assert any("semantic" in h["channels"] for h in hits2)


async def test_cross_tenant_memory_isolation(api_client: httpx.AsyncClient) -> None:
    """Team A never sees team B's memories, through any endpoint."""
    token_a, _ = await register_user(api_client, display_name="TenantA")
    token_b, _ = await register_user(api_client, display_name="TenantB")

    team_a = await _make_team(api_client, token_a)
    team_b = await _make_team(api_client, token_b)

    await api_client.post(
        f"/api/v2/teams/{team_a}/memory/items",
        headers=auth_header(token_a),
        json={"content": "secret-alpha only in team A"},
    )
    await api_client.post(
        f"/api/v2/teams/{team_b}/memory/items",
        headers=auth_header(token_b),
        json={"content": "secret-beta only in team B"},
    )
    await api_client.put(
        f"/api/v2/teams/{team_a}/memory/documents/SOUL.md",
        headers=auth_header(token_a),
        json={"content": "soul of A"},
    )

    # Team A search for B's content -> no beta hits.
    search_a = await api_client.get(
        f"/api/v2/teams/{team_a}/memory/search",
        headers=auth_header(token_a),
        params={"q": "secret-beta"},
    )
    assert search_a.status_code == 200
    assert all("secret-beta" not in h["content"] for h in search_a.json())

    # Team B document read -> 404 (A's soul is invisible).
    doc_b = await api_client.get(
        f"/api/v2/teams/{team_b}/memory/documents/SOUL.md", headers=auth_header(token_b)
    )
    assert doc_b.status_code == 404

    # Outsider: known team, not a member -> 403 on every memory endpoint.
    outsider_token, _ = await register_user(api_client, display_name="Outsider")
    for url in (
        f"/api/v2/teams/{team_a}/memory/items",
        f"/api/v2/teams/{team_a}/memory/search",
        f"/api/v2/teams/{team_a}/memory/documents/SOUL.md",
    ):
        forbidden = await api_client.get(url, headers=auth_header(outsider_token))
        assert forbidden.status_code == 403, url

    # Team A notes list contains only alpha.
    notes = await api_client.get(
        f"/api/v2/teams/{team_a}/memory/items", headers=auth_header(token_a)
    )
    assert notes.status_code == 200
    assert any("secret-alpha" in n["content"] for n in notes.json())
    assert all("secret-beta" not in n["content"] for n in notes.json())


async def test_memory_item_delete_is_team_scoped(api_client: httpx.AsyncClient) -> None:
    """Deleting by id in the wrong team yields 404 (no cross-tenant delete)."""
    token_a, _ = await register_user(api_client, display_name="DeleterA")
    token_b, _ = await register_user(api_client, display_name="DeleterB")
    team_a = await _make_team(api_client, token_a)
    team_b = await _make_team(api_client, token_b)

    created = await api_client.post(
        f"/api/v2/teams/{team_a}/memory/items",
        headers=auth_header(token_a),
        json={"content": "delete me"},
    )
    item_id = created.json()["id"]

    # Wrong team -> 404.
    wrong = await api_client.delete(
        f"/api/v2/teams/{team_b}/memory/items/{item_id}", headers=auth_header(token_b)
    )
    assert wrong.status_code == 404

    # Right team -> 204.
    right = await api_client.delete(
        f"/api/v2/teams/{team_a}/memory/items/{item_id}", headers=auth_header(token_a)
    )
    assert right.status_code == 204


async def test_hash_embedder_determinism() -> None:
    """The local embedder is deterministic, normalized and dimension-stable."""
    embedder = HashEmbedder()
    v1 = embedder.embed("hello world")
    v2 = embedder.embed("hello world")
    assert v1 == v2
    assert len(v1) == 1536
    norm = sum(x * x for x in v1) ** 0.5
    assert abs(norm - 1.0) < 1e-9

    similar = embedder.embed("hello world again")
    dot = sum(a * b for a, b in zip(v1, similar, strict=True))
    assert dot > 0.3  # shared tokens produce positive similarity

    unrelated = embedder.embed("zebra quantum")
    dot_unrelated = sum(a * b for a, b in zip(v1, unrelated, strict=True))
    assert dot_unrelated < dot
