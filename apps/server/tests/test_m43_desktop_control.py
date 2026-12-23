"""M4.3a desktop control tests: capabilities, gating, tools, cache, dual-speed.

Covers:
- ``Device.allow_screen`` / ``allow_input`` default False + PATCH persistence.
- ``device.mcp_call`` non-native tools require ``allow_exec`` (no silent bypass)
  and desktop native tools are gated on ``allow_screen`` / ``allow_input``.
- All 7 desktop agent tools ride frozen v4 ``device.mcp_call`` with exact args.
- Mutating desktop tools are in ``SENSITIVE_TOOL_NAMES``.
- Bounded LRU ``cache://sha256`` frame hydration hit/miss.
- ``dual_speed`` shared immutable prefix + ``allow_speculative_mutating=False``.
- Built-in ``desktop`` skill discoverable through ``/api/v2/skills``.
"""

from __future__ import annotations

import json
import uuid
from typing import Any

import httpx
import pytest

from ovo_server.agent.device_routing import (
    FRAME_CACHE,
    HARNESS_DEVICE_TOOL_NAMES,
    MAX_FRAME_CACHE_ENTRIES,
    FrameCache,
    build_routable_device_tools,
    hydrate_screen_capture_result,
    promote_browser_screenshot,
)
from ovo_server.agent.dual_speed import (
    ALLOW_SPECULATIVE_MUTATING,
    SLOW_MODE,
    build_shared_prefix,
    can_auto_mutate,
    choose_reasoning_effort,
    classify_speed_mode,
    plan_dual_speed,
)
from ovo_server.agent.multidevice import OnlineDevice, render_roster_prompt
from ovo_server.agent.runtime import SENSITIVE_TOOL_NAMES
from ovo_server.agent.skills_loader import BUILTIN_SKILLS_DIR
from ovo_server.core.config import Settings
from ovo_server.core.db import Database
from ovo_server.core.nats import NatsBus
from ovo_server.models import AuditLog, Device
from ovo_server.services.browser_context import extract_screenshot_payload
from ovo_server.services.device_rpc import DeviceRpcService
from tests.conftest import auth_header, register_user

MUTATING_DESKTOP_TOOLS = (
    "device_input_click",
    "device_input_scroll",
    "device_input_type",
    "device_input_hotkey",
    "device_fast_action",
)
READ_ONLY_DESKTOP_TOOLS = ("device_screen_capture", "device_input_elements")
DESKTOP_TOOLS = (*READ_ONLY_DESKTOP_TOOLS, *MUTATING_DESKTOP_TOOLS)


def _online_device(
    name: str = "desktop-box",
    *,
    allow_screen: bool = True,
    allow_input: bool = True,
) -> OnlineDevice:
    return OnlineDevice(
        device_id=uuid.uuid4(),
        name=name,
        platform="darwin",
        allow_exec=True,
        allow_file_write=True,
        allow_web_fetch=True,
        allow_browser=True,
        online=True,
        allow_screen=allow_screen,
        allow_input=allow_input,
    )


# ---------------------------------------------------------------------------
# Capability defaults + PATCH persistence
# ---------------------------------------------------------------------------


async def test_device_allow_screen_and_input_default_false_and_patch_persists(
    api_client: httpx.AsyncClient, database: Database
) -> None:
    token, user = await register_user(api_client, display_name="Desktop Caps")
    team_response = await api_client.get(
        "/api/v2/teams/me/space", headers=auth_header(token)
    )
    assert team_response.status_code == 200, team_response.text
    team_id = uuid.UUID(str(team_response.json()["id"]))
    user_id = uuid.UUID(str(user["id"]))

    async with database.session() as db:
        device = Device(
            team_id=team_id,
            user_id=user_id,
            name="desktop-cap-box",
            platform="darwin",
        )
        db.add(device)
        await db.commit()
        device_id = device.id
        assert device.allow_screen is False
        assert device.allow_input is False

    listed = await api_client.get(
        f"/api/v2/teams/{team_id}/devices", headers=auth_header(token)
    )
    assert listed.status_code == 200, listed.text
    row = next(d for d in listed.json() if d["id"] == str(device_id))
    assert row["allow_screen"] is False
    assert row["allow_input"] is False

    patched = await api_client.patch(
        f"/api/v2/teams/{team_id}/devices/{device_id}",
        headers=auth_header(token),
        json={"allow_screen": True, "allow_input": True},
    )
    assert patched.status_code == 200, patched.text
    body = patched.json()
    assert body["allow_screen"] is True
    assert body["allow_input"] is True

    # Persisted across a fresh read.
    listed_after = await api_client.get(
        f"/api/v2/teams/{team_id}/devices", headers=auth_header(token)
    )
    row_after = next(d for d in listed_after.json() if d["id"] == str(device_id))
    assert row_after["allow_screen"] is True
    assert row_after["allow_input"] is True


# ---------------------------------------------------------------------------
# device.mcp_call capability gate (no bypass for unknown tools)
# ---------------------------------------------------------------------------


async def test_device_mcp_call_blocks_unknown_and_desktop_tools_by_capability(
    api_client: httpx.AsyncClient,
    database: Database,
    bus: NatsBus,
    settings: Settings,
) -> None:
    token, user = await register_user(api_client, display_name="Gate Tester")
    team_response = await api_client.get(
        "/api/v2/teams/me/space", headers=auth_header(token)
    )
    assert team_response.status_code == 200, team_response.text
    team_id = uuid.UUID(str(team_response.json()["id"]))
    user_id = uuid.UUID(str(user["id"]))

    async with database.session() as db:
        device = Device(
            team_id=team_id,
            user_id=user_id,
            name="locked-desktop",
            platform="darwin",
            allow_exec=False,
            allow_screen=False,
            allow_input=False,
        )
        db.add(device)
        await db.commit()
        device_id = device.id

    rpc = DeviceRpcService(database, bus, settings)

    # Non-native tool with allow_exec=False -> capability denied (no bypass).
    unknown = await rpc.call(
        team_id=team_id,
        device_id=device_id,
        op="device.mcp_call",
        payload={"tool": "some_unknown_mcp_tool", "arguments": {}},
        user_id=user_id,
    )
    assert not unknown.ok and unknown.error is not None
    assert unknown.error.code == "device_capability_disabled"
    assert "allow_exec" in unknown.error.message

    # Desktop observe tool gated on allow_screen.
    screen = await rpc.call(
        team_id=team_id,
        device_id=device_id,
        op="device.mcp_call",
        payload={"tool": "desktop_screen_capture", "arguments": {}},
        user_id=user_id,
    )
    assert not screen.ok and screen.error is not None
    assert screen.error.code == "device_capability_disabled"
    assert "allow_screen" in screen.error.message

    # Desktop input tool gated on allow_input.
    click = await rpc.call(
        team_id=team_id,
        device_id=device_id,
        op="device.mcp_call",
        payload={"tool": "desktop_input_click", "arguments": {"x": 1, "y": 2}},
        user_id=user_id,
    )
    assert not click.ok and click.error is not None
    assert click.error.code == "device_capability_disabled"
    assert "allow_input" in click.error.message

    # Enable allow_exec -> unknown tool passes the capability gate and gets
    # structured audit metadata; with no WS holder the RPC reports offline.
    async with database.session() as db:
        row = await db.get(Device, device_id)
        assert row is not None
        row.allow_exec = True
        row.allow_screen = True
        row.allow_input = True
        await db.commit()

    allowed = await rpc.call(
        team_id=team_id,
        device_id=device_id,
        op="device.mcp_call",
        payload={"tool": "local__echo_text", "arguments": {"text": "hi"}},
        user_id=user_id,
    )
    assert not allowed.ok and allowed.error is not None
    assert allowed.error.code == "device_offline"

    async with database.session() as db:
        from sqlalchemy import select

        audits = (
            await db.execute(
                select(AuditLog).where(
                    AuditLog.action == "devices.mcp_call",
                    AuditLog.team_id == team_id,
                )
            )
        ).scalars().all()
        assert len(audits) == 1
        detail = audits[0].detail or {}
        assert detail["tool"] == "local__echo_text"
        assert detail["device_id"] == str(device_id)
        assert detail["team_id"] == str(team_id)
        await db.commit()

    # Native desktop tool now passes the gate too (offline, not denied).
    screen_allowed = await rpc.call(
        team_id=team_id,
        device_id=device_id,
        op="device.mcp_call",
        payload={"tool": "desktop_screen_capture", "arguments": {}},
        user_id=user_id,
    )
    assert not screen_allowed.ok and screen_allowed.error is not None
    assert screen_allowed.error.code == "device_offline"


# ---------------------------------------------------------------------------
# 7 native desktop agent tools -> device.mcp_call exact arg names
# ---------------------------------------------------------------------------


class _RpcProbe:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def __call__(self, **kwargs: Any) -> Any:
        from ovo_server.services.device_rpc import RpcCallResult

        self.calls.append((str(kwargs["op"]), dict(kwargs["payload"])))
        return RpcCallResult(ok=True, result={"ok": True})


@pytest.fixture()
def desktop_tools_env(
    monkeypatch: pytest.MonkeyPatch,
    database: Database,
    bus: NatsBus,
    settings: Settings,
) -> dict[str, Any]:
    probe = _RpcProbe()

    async def _roster() -> list[OnlineDevice]:
        return [_online_device()]

    monkeypatch.setattr(
        "ovo_server.agent.device_routing.build_device_roster",
        lambda *_a, **_k: _roster(),
    )
    monkeypatch.setattr("ovo_server.services.device_rpc.DeviceRpcService.call", probe)
    tools = build_routable_device_tools(
        database=database,
        bus=bus,
        settings=settings,
        team_id=uuid.uuid4(),
        session_id=uuid.uuid4(),
    )
    return {"tools": {tool.name: tool for tool in tools}, "probe": probe}


async def test_all_seven_desktop_tools_route_via_device_mcp_call_exact_args(
    desktop_tools_env: dict[str, Any],
) -> None:
    tools: dict[str, Any] = desktop_tools_env["tools"]
    probe: _RpcProbe = desktop_tools_env["probe"]

    for name in DESKTOP_TOOLS:
        assert name in tools, f"missing desktop tool {name}"
        assert name in HARNESS_DEVICE_TOOL_NAMES

    cases: list[tuple[str, dict[str, Any], str, dict[str, Any]]] = [
        (
            "device_screen_capture",
            {
                "max_dim": 1024,
                "quality": 80,
                "diff_threshold": 0.1,
                "force_full": True,
                "region": {"x": 0, "y": 0, "w": 100, "h": 100},
                "target_device": "desktop-box",
            },
            "desktop_screen_capture",
            {
                "max_dim": 1024,
                "quality": 80,
                "diff_threshold": 0.1,
                "force_full": True,
                "region": {"x": 0, "y": 0, "w": 100, "h": 100},
            },
        ),
        (
            "device_input_elements",
            {"max_depth": 3, "max_elements": 50, "target_device": "desktop-box"},
            "desktop_input_elements",
            {"max_depth": 3, "max_elements": 50},
        ),
        (
            "device_input_click",
            {
                "x": 10,
                "y": 20,
                "button": "left",
                "double": True,
                "modifiers": ["ctrl", "shift"],
                "label": "OK",
                "target_device": "desktop-box",
            },
            "desktop_input_click",
            {
                "x": 10,
                "y": 20,
                "button": "left",
                "double": True,
                "modifiers": ["ctrl", "shift"],
                "label": "OK",
            },
        ),
        (
            "device_input_scroll",
            {"x": 10, "y": 20, "delta_x": 0, "delta_y": -120, "target_device": "desktop-box"},
            "desktop_input_scroll",
            {"x": 10, "y": 20, "delta_x": 0, "delta_y": -120},
        ),
        (
            "device_input_type",
            {"text": "hello", "submit": True, "target_device": "desktop-box"},
            "desktop_input_type",
            {"text": "hello", "submit": True},
        ),
        (
            "device_input_hotkey",
            {"keys": ["ctrl", "c"], "confirmed": True, "target_device": "desktop-box"},
            "desktop_input_hotkey",
            {"keys": ["ctrl", "c"], "confirmed": True},
        ),
        (
            "device_fast_action",
            {
                "action": "open_app",
                "target": "Notes",
                "confirmed": False,
                "target_device": "desktop-box",
            },
            "desktop_fast_action",
            {"action": "open_app", "target": "Notes", "confirmed": False},
        ),
    ]

    for tool_name, args, expected_mcp_tool, expected_arguments in cases:
        probe.calls.clear()
        raw = await tools[tool_name].ainvoke(args)
        assert json.loads(str(raw)) == {"ok": True}, tool_name
        assert len(probe.calls) == 1, tool_name
        op, payload = probe.calls[0]
        assert op == "device.mcp_call", tool_name
        assert payload["tool"] == expected_mcp_tool, tool_name
        assert payload["arguments"] == expected_arguments, tool_name
        assert "target_device" not in json.dumps(payload), tool_name


def test_sensitive_tool_names_contains_mutating_desktop_tools_only() -> None:
    for name in MUTATING_DESKTOP_TOOLS:
        assert name in SENSITIVE_TOOL_NAMES, name
    for name in READ_ONLY_DESKTOP_TOOLS:
        assert name not in SENSITIVE_TOOL_NAMES, name


# ---------------------------------------------------------------------------
# cache://sha256 LRU frame hydration
# ---------------------------------------------------------------------------


def test_frame_cache_is_bounded_lru() -> None:
    cache = FrameCache(max_entries=2)
    cache.put(device_key="dev", session_key="s1", cache_key="k1", frame={"n": 1})
    cache.put(device_key="dev", session_key="s1", cache_key="k2", frame={"n": 2})
    assert cache.get(device_key="dev", session_key="s1", cache_key="k1") == {"n": 1}
    # Accessing k1 refreshed it; inserting k3 evicts the LRU k2.
    cache.put(device_key="dev", session_key="s1", cache_key="k3", frame={"n": 3})
    assert len(cache) == 2
    assert cache.get(device_key="dev", session_key="s1", cache_key="k2") is None
    assert cache.get(device_key="dev", session_key="s1", cache_key="k1") == {"n": 1}
    assert cache.get(device_key="dev", session_key="s1", cache_key="k3") == {"n": 3}

    # Default cache cap is 64 per device/session bucket.
    big = FrameCache()
    for index in range(MAX_FRAME_CACHE_ENTRIES + 5):
        big.put(
            device_key="dev",
            session_key="s1",
            cache_key=f"k{index}",
            frame={"i": index},
        )
    assert len(big) == MAX_FRAME_CACHE_ENTRIES
    assert big.get(device_key="dev", session_key="s1", cache_key="k0") is None
    assert big.get(
        device_key="dev", session_key="s1", cache_key=f"k{MAX_FRAME_CACHE_ENTRIES + 4}"
    ) is not None


def test_cache_sha256_hydration_hit_and_miss() -> None:
    FRAME_CACHE.clear()
    cache = FrameCache()
    full = {
        "ok": True,
        "image_base64": "QUJDRA==",
        "width": 1280,
        "height": 800,
        "mime": "image/jpeg",
    }
    stored = hydrate_screen_capture_result(
        full, device_key="dev-1", session_key="sess-1", cache=cache
    )
    cache_key = stored["cache_key"]
    assert cache_key.startswith("cache://sha256:")
    assert stored["image_base64"] == "QUJDRA=="

    # Unchanged -> hydrate cached frame metadata.
    hit = hydrate_screen_capture_result(
        {"ok": True, "unchanged": True, "cache_key": cache_key},
        device_key="dev-1",
        session_key="sess-1",
        cache=cache,
    )
    assert hit["image_base64"] == "QUJDRA=="
    assert hit["width"] == 1280
    assert hit["hydrated_from_cache"] is True
    assert hit["unchanged"] is True
    assert "error" not in hit

    # Different device/session -> miss with retry guidance.
    miss = hydrate_screen_capture_result(
        {"ok": True, "unchanged": True, "cache_key": cache_key},
        device_key="dev-2",
        session_key="sess-1",
        cache=cache,
    )
    assert miss["error"] == "cache_miss"
    assert "force_full=true" in miss["message"]

    # Unknown cache key -> miss.
    missing = hydrate_screen_capture_result(
        {"ok": True, "unchanged": True, "cache_key": "cache://sha256:deadbeef"},
        device_key="dev-1",
        session_key="sess-1",
        cache=cache,
    )
    assert missing["error"] == "cache_miss"
    assert "force_full=true" in missing["message"]


def test_desktop_screenshot_image_base64_promotes_to_multimodal() -> None:
    payload = {
        "ok": True,
        "image_base64": "QUJDRA==",
        "mime": "image/jpeg",
        "cache_key": "cache://sha256:abc",
    }
    extracted = extract_screenshot_payload(json.dumps(payload))
    assert extracted is not None
    assert extracted.metadata["image_attached"] is True
    assert "image_base64" not in extracted.metadata
    assert "data" not in extracted.metadata
    assert extracted.images[0]["dataUrl"] == "data:image/jpeg;base64,QUJDRA=="

    from langchain_core.messages import ToolMessage

    promoted = promote_browser_screenshot(
        ToolMessage(
            content=json.dumps(payload),
            tool_call_id="c1",
            name="device_screen_capture",
        )
    )
    assert isinstance(promoted.content, list)
    types = [block["type"] for block in promoted.content]
    assert types == ["text", "image_url"]


def test_roster_hint_for_desktop_control_only_when_online_capability() -> None:
    with_desktop = render_roster_prompt([_online_device(allow_screen=True, allow_input=False)])
    assert "Desktop control" in with_desktop
    assert "/ovo-skills/desktop/SKILL.md" in with_desktop
    assert "screen:on" in with_desktop and "input:off" in with_desktop
    assert "paused_for_fullscreen_game" in with_desktop

    no_desktop = render_roster_prompt(
        [_online_device(allow_screen=False, allow_input=False)]
    )
    assert "Desktop control" not in no_desktop

    offline_desktop = render_roster_prompt(
        [
            OnlineDevice(
                device_id=uuid.uuid4(),
                name="sleepy",
                platform="darwin",
                allow_exec=False,
                allow_file_write=False,
                allow_web_fetch=False,
                allow_browser=False,
                online=False,
                allow_screen=True,
                allow_input=True,
            )
        ]
    )
    assert "Desktop control" not in offline_desktop


# ---------------------------------------------------------------------------
# dual_speed helper
# ---------------------------------------------------------------------------


def test_dual_speed_effort_selection_and_shared_immutable_prefix() -> None:
    assert classify_speed_mode("observe") == "fast"
    assert classify_speed_mode("verify") == SLOW_MODE
    assert classify_speed_mode("risky-confirmation") == SLOW_MODE

    levels = ["none", "low", "high"]
    prefix = build_shared_prefix(system="SYSTEM", history=[{"role": "user", "text": "hi"}])
    fast = plan_dual_speed(
        intent="gui_step",
        reasoning_effort_levels=levels,
        prefix=prefix,
    )
    slow = plan_dual_speed(
        intent="verification",
        reasoning_effort_levels=levels,
        prefix=prefix,
    )
    assert fast.mode == "fast"
    assert fast.reasoning_effort == "none"
    assert slow.mode == "slow"
    assert slow.reasoning_effort == "low"
    # Both speeds reuse the SAME immutable system+history prefix.
    assert fast.shared_prefix is slow.shared_prefix
    assert fast.shared_prefix.system == ("SYSTEM",)
    assert fast.shared_prefix.history == ({"role": "user", "text": "hi"},)
    assert fast.shared_prefix.as_messages() == (
        "SYSTEM",
        {"role": "user", "text": "hi"},
    )

    # Fast falls back when the connection does not support "none".
    assert choose_reasoning_effort("fast", ["low", "high"]) == "low"
    assert choose_reasoning_effort("fast", None) is None
    assert choose_reasoning_effort("slow", ["none", "low"]) == "low"

    # Iron law: never auto-mutate on partial/speculative input.
    assert ALLOW_SPECULATIVE_MUTATING is False
    risky = plan_dual_speed(
        intent="risky_confirmation",
        reasoning_effort_levels=levels,
        prefix=prefix,
        speculative=True,
        mutating=True,
    )
    assert risky.allow_speculative_mutating is False
    assert risky.requires_confirmation is True
    assert can_auto_mutate(speculative=True, mutating=True) is False
    assert can_auto_mutate(speculative=False, mutating=True) is False
    assert can_auto_mutate(speculative=False, mutating=False) is False


# ---------------------------------------------------------------------------
# Built-in desktop skill
# ---------------------------------------------------------------------------


def test_desktop_skill_frontmatter_and_priority_order() -> None:
    skill_path = BUILTIN_SKILLS_DIR / "desktop" / "SKILL.md"
    assert skill_path.is_file()
    text = skill_path.read_text(encoding="utf-8")
    assert text.startswith("---\n")
    _, frontmatter, body = text.split("---\n", 2)
    assert "name: desktop" in frontmatter
    assert "description:" in frontmatter
    # Priority order + stop conditions are all documented.
    for needle in (
        "device_input_elements",
        "device_screen_capture",
        "device_input_click",
        "device_browser_action",
        "Co-Browser",
        "`execute` with `target_device`",
        "paused_for_fullscreen_game",
        "paused_by_human",
        "force_full=true",
    ):
        assert needle in body, needle
    assert body.index("File / shell / MCP") < body.index("Co-Browser")
    assert body.index("Co-Browser") < body.index("Accessibility (AX)")
    assert body.index("Accessibility (AX)") < body.index("Visual click")


async def test_desktop_skill_discoverable_via_skills_api(
    api_client: httpx.AsyncClient,
) -> None:
    token, _ = await register_user(api_client, display_name="Desktop Skill Reader")
    response = await api_client.get("/api/v2/skills", headers=auth_header(token))
    assert response.status_code == 200, response.text
    skills = {skill["name"]: skill for skill in response.json()}
    assert "desktop" in skills
    desktop = skills["desktop"]
    assert desktop["read_only"] is True
    assert desktop["path"].endswith("/desktop/SKILL.md")
    assert desktop["description"]
    assert "paused_for_fullscreen_game" in desktop["content"]
