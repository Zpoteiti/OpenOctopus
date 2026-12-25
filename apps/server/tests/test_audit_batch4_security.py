"""Regression tests for Batch 4A audit security & stability fixes."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from fastapi import HTTPException

from ovo_server.agent.device_routing import FrameCache
from ovo_server.api.v2.model_config import _validate_connection_base_url
from ovo_server.api.v2.voice import VoiceConnection, _openai_base_url
from ovo_server.core.config import Settings
from ovo_server.services import cloud_workspace
from ovo_server.services.fast_decision import (
    _extract_json_object,
    _RiskPayload,
)
from ovo_server.services.prompt_guard import _should_wrap_tool


def test_prompt_guard_wraps_untrusted_device_tools() -> None:
    assert _should_wrap_tool("device_web_fetch") is True
    assert _should_wrap_tool("device_browser_action") is True
    assert _should_wrap_tool("device_mcp_call") is True
    assert _should_wrap_tool("web_fetch") is True
    assert _should_wrap_tool("web_search") is True
    # Internal harness-structured device control tools stay unwrapped.
    assert _should_wrap_tool("device_input_click") is False
    assert _should_wrap_tool("device_screen_capture") is False
    assert _should_wrap_tool("device_mcp_list") is False


def test_fast_decision_extract_json_handles_braces_in_prose() -> None:
    # Old greedy regex r"\{[\s\S]*\}" failed on this input with JSONDecodeError.
    raw = (
        'Sure! {"risk": "low", "require_confirmation": false, "reason": "read only"} '
        "Note: do not touch {other_var} here."
    )
    parsed = _extract_json_object(raw)
    assert parsed == {
        "risk": "low",
        "require_confirmation": False,
        "reason": "read only",
    }

    # Pydantic model from with_structured_output is dumped cleanly.
    model_obj = _RiskPayload(risk="medium", require_confirmation=False, reason="ok")
    assert _extract_json_object(model_obj) == {
        "risk": "medium",
        "require_confirmation": False,
        "reason": "ok",
    }


def test_frame_cache_enforces_total_byte_budget() -> None:
    cache = FrameCache(max_entries=16, max_buckets=16, max_total_bytes=4096)
    big_payload = "x" * 1500
    cache.put(device_key="d1", session_key="s1", cache_key="k1", frame={"data": big_payload})
    cache.put(device_key="d1", session_key="s1", cache_key="k2", frame={"data": big_payload})
    cache.put(device_key="d2", session_key="s2", cache_key="k3", frame={"data": big_payload})
    assert cache.total_bytes <= 4096
    # Oldest entry k1 must have been evicted to stay within 4096 bytes.
    assert cache.get(device_key="d1", session_key="s1", cache_key="k1") is None
    assert cache.get(device_key="d2", session_key="s2", cache_key="k3") is not None

    # A single frame larger than the total budget is skipped rather than overflowing.
    cache.put(device_key="d3", session_key="s3", cache_key="huge", frame={"data": "y" * 6000})
    assert cache.get(device_key="d3", session_key="s3", cache_key="huge") is None
    assert cache.total_bytes <= 4096


def test_ssrf_guard_blocks_private_base_urls_in_model_config_and_voice() -> None:
    settings = Settings(mcp_allow_private_urls=False)
    with pytest.raises(HTTPException) as exc_info:
        _validate_connection_base_url("http://169.254.169.254/latest/meta-data", settings)
    assert exc_info.value.status_code == 422

    import uuid

    conn = VoiceConnection(
        id=uuid.uuid4(),
        owner_type="user",
        owner_id=uuid.uuid4(),
        provider="openai_compatible",
        base_url="http://127.0.0.1:8080/v1",
        api_key="test",
        default_model="whisper-1",
        allowed_models=None,
        model_capabilities=["stt"],
        billed_to="user",
        billed_org_id=None,
    )
    with pytest.raises(HTTPException) as voice_exc:
        _openai_base_url(conn, allow_private=False)
    assert voice_exc.value.status_code == 422


def test_presign_client_is_reused() -> None:
    settings = Settings(
        s3_endpoint="http://127.0.0.1:9000",
        s3_access_key="k",
        s3_secret_key="s",
        s3_bucket="b",
    )
    cloud_workspace._holder.reset()
    mock_client = MagicMock()
    mock_client.generate_presigned_url.return_value = "https://example.com/signed"
    with patch(
        "ovo_server.services.cloud_workspace.boto3.client", return_value=mock_client
    ) as factory:
        u1 = cloud_workspace.generate_presigned_url(settings, "t1", "a.txt")
        u2 = cloud_workspace.generate_presigned_url(settings, "t1", "b.txt")
        assert u1 == "https://example.com/signed"
        assert u2 == "https://example.com/signed"
        assert factory.call_count == 1
    cloud_workspace._holder.reset()


@pytest.mark.asyncio
async def test_glob_workspace_exact_500_not_truncated() -> None:
    settings = Settings(
        s3_endpoint="http://127.0.0.1:9000",
        s3_access_key="k",
        s3_secret_key="s",
        s3_bucket="b",
    )
    contents = [{"Key": f"workspaces/t1/file_{i:03d}.txt", "Size": 10} for i in range(500)]
    fake_client = SimpleNamespace(
        list_objects_v2=lambda **_kw: {"Contents": contents, "IsTruncated": False}
    )
    with patch.object(cloud_workspace._holder, "get", return_value=fake_client):
        matches, truncated = await cloud_workspace.glob_workspace(settings, "t1", "*.txt")
    assert len(matches) == 500
    assert truncated is False


def test_browser_context_metadata_extracts_through_untrusted_wrapper() -> None:
    from ovo_server.services.browser_context import _metadata_title_url
    from ovo_server.services.prompt_guard import wrap_untrusted_content

    raw = '{"title": "Some video - YouTube", "url": "https://www.youtube.com/watch?v=abc"}'
    wrapped = wrap_untrusted_content("device_browser_action", raw)
    assert _metadata_title_url(wrapped) == (
        "Some video - YouTube",
        "https://www.youtube.com/watch?v=abc",
    )
    assert _metadata_title_url(raw) == (
        "Some video - YouTube",
        "https://www.youtube.com/watch?v=abc",
    )
